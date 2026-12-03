"""Guided model setup and model listing, as plain functions for any frontend.

Nothing here runs on start. A frontend calls these functions when the user asks
for setup or for a model list:

1. ``find_local_servers`` asks the default loopback ports of known local
   runtimes whether they answer, also ports a runtime used by default before.
   ``find_installed`` names runtimes whose program is on the PATH but that do
   not answer, with the line that starts them; nothing is run. ``hosted_services``
   names the hosted services whose key variable is set or whose key is saved
   (``gearfifth.credentials``), by name only; no value is read out or stored.
2. ``server_question`` and ``model_question`` turn what was found into one
   plain question each, with a detected default.
3. ``list_models`` asks only the chosen server's own endpoint for its models
   and the limits it reports.
4. ``save_choice`` writes ``~/.gearfifth/config.toml``: it adds a provider table
   and a model table when needed and sets ``model``; every other line stays as
   it was, except model roles left on the earlier server when the user agrees
   to remove them (``roles_on_another_server``). The file never holds a key
   value.

``model_sources`` and ``found_sources`` name every place models can come from
now: the configured servers, the hosted services with a key, and the model
servers running on this computer that are not set up yet. ``source_models`` asks
one of them for its list, within ``LIST_SECONDS``. ``gearfifth models``, the
``/model`` list and ``list_configured_models`` all collect models this way, and
``choose_session_model`` validates an in-session model switch.
"""

from __future__ import annotations

import asyncio
import copy
import json
import os
import re
import shutil
import stat
import tomllib
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlencode, urlsplit

import httpx

from .model_roles import FORMER_ROLES, role_servers
from .network import client_options
from .protocol import GearFifthError
from .providers.common import check_base_url, hide_in_records
from .providers.http import check_headers
from .providers.presets import PRESETS, Preset
from .providers.registry import (
    PROVIDER_NAME,
    choose_model,
    finish_selection,
    own_api,
    read_secret,
    resolve_connection,
    same_address,
    saved_key_service,
)

MAX_LISTING_BYTES = 8 * 1024 * 1024
MAX_MODELS = 2000
MAX_DETAILED = 32
CONFIG_LIMIT = 1024 * 1024
# How long a model list waits for one server's answer before it says it got none.
LIST_SECONDS = 8.0
# Local runtimes, in the order a server question lists them.
LOCAL_ORDER = ("ollama", "lmstudio", "llamacpp", "vllm", "sglang", "mlx")
# Addresses a runtime listened on by default before, asked after its preset's own:
# earlier llama-server builds and llama.cpp's Docker images use port 8080.
EARLIER_ADDRESSES = {"llamacpp": ("http://127.0.0.1:8080/v1",)}


def invalid(message: str) -> GearFifthError:
    return GearFifthError("invalid_arguments", message)


@dataclass(frozen=True)
class Server:
    """A model server the user can choose; holds a key variable's name, never its value."""

    preset: str | None
    label: str
    endpoint: str
    local: bool
    key_env: str | None = None
    key_set: bool = False
    # A key saved with gearfifth connect, used when the variable is not set.
    key_saved: bool = False
    # The server answers but is still loading its model (llama-server's 503 reply).
    loading: bool = False


@dataclass(frozen=True)
class ModelInfo:
    """One model a server offers. ``None`` means the server did not say."""

    id: str
    context_window: int | None = None
    tools: bool | None = None
    loaded: bool = False
    note: str = ""
    # The runtime reports the model as being loaded into memory now.
    loading: bool = False
    # Percent of a loaded model held in system memory instead of video memory, as
    # Ollama reports it; None when all of it is in video memory or nothing is known.
    cpu_share: int | None = None


@dataclass(frozen=True)
class Installed:
    """A local runtime whose program is on the PATH and that did not answer."""

    preset: str
    label: str
    program: str
    start: str  # the line from the runtime's documentation that starts its server


@dataclass(frozen=True)
class Runtime:
    """How a local runtime's own documentation starts it and gives it a model.

    ``programs`` pairs each program name with the line that starts its server, in
    the order they are looked for on the PATH. ``get_model`` is the runtime's
    command for getting a model; MODEL and the like are left for the user to fill
    in, because Gear Fifth names no model. Sources, read on 2026-11-21: Ollama's CLI
    reference (docs.ollama.com/cli); LM Studio's lms reference
    (lmstudio.ai/docs/cli); llama.cpp's README and tools/server/README.md; vLLM's
    quickstart; SGLang's sglang/cli/serve.py; mlx-lm's SERVER.md.
    """

    programs: tuple[tuple[str, str], ...]
    get_model: str = ""


RUNTIMES = {
    "ollama": Runtime((("ollama", "ollama serve"),), "Download one with: ollama pull MODEL"),
    "lmstudio": Runtime((("lms", "lms server start"),), "Download one with: lms get MODEL"),
    "llamacpp": Runtime(
        (
            ("llama-server", "llama-server -m MODEL.gguf"),
            # The launcher that llama.cpp's install script puts on the PATH.
            ("llama", "llama serve -hf USER/MODEL"),
        ),
        "Stop it and start it with one: llama-server -hf USER/MODEL:TAG",
    ),
    "vllm": Runtime((("vllm", "vllm serve MODEL"),)),
    "sglang": Runtime((("sglang", "sglang serve --model-path MODEL"),)),
    "mlx": Runtime((("mlx_lm.server", "mlx_lm.server --model MODEL"),)),
}


@dataclass(frozen=True)
class Question:
    text: str
    options: list[tuple[str, str]]  # (value, label shown to the user)
    default: str | None
    note: str = ""


@dataclass(frozen=True)
class SavedChoice:
    path: Path
    reference: str
    provider: str
    added_provider: bool
    added_model: bool
    notes: list[str] = field(default_factory=list)
    removed_roles: list[str] = field(default_factory=list)


# ---------------------------------------------------------------- HTTP reads


def _root(endpoint: str) -> str:
    return endpoint[:-3] if endpoint.endswith("/v1") else endpoint


def _positive(value: object) -> int | None:
    return value if type(value) is int and 0 < value <= 2**32 - 1 else None


async def _read(
    client: httpx.AsyncClient,
    method: str,
    url: str,
    *,
    headers: Mapping[str, str] | None = None,
    body: dict | None = None,
    errors: bool = False,
) -> tuple[int, object]:
    """One bounded request without redirects; ``(status, parsed JSON or None)``.

    The body of an error reply is parsed only with ``errors``.
    """
    request = client.build_request(method, url, headers=dict(headers or {}), json=body)
    response = await client.send(request, stream=True)
    try:
        if response.is_redirect or not (response.is_success or errors):
            return response.status_code, None
        content = bytearray()
        async for chunk in response.aiter_bytes():
            content.extend(chunk)
            if len(content) > MAX_LISTING_BYTES:
                return response.status_code, None
        try:
            return response.status_code, json.loads(content.decode("utf-8"))
        except (UnicodeError, ValueError, RecursionError):
            return response.status_code, None
    finally:
        await response.aclose()


def _client(url: str, transport, timeout: float) -> httpx.AsyncClient:
    options = client_options(url) if transport is None else {"trust_env": False}
    return httpx.AsyncClient(
        timeout=timeout, follow_redirects=False, transport=transport, **options
    )


# ---------------------------------------------------------- finding servers


def default_local_candidates() -> list[tuple[str, str]]:
    """``(preset, endpoint)`` for each known local runtime's default loopback address,
    then the addresses it used by default before (``EARLIER_ADDRESSES``).

    Each address is asked once; ``_identify`` tells llama.cpp and mlx-lm apart at
    the port they share. The order is the order of the server question, so a
    runtime at its preset's own address is offered before one at an earlier port.
    """
    seen, result = set(), []
    for name in LOCAL_ORDER:
        for endpoint in (PRESETS[name].endpoint, *EARLIER_ADDRESSES.get(name, ())):
            if endpoint not in seen:
                seen.add(endpoint)
                result.append((name, endpoint))
    return result


def _loading_reply(status: int, data: object) -> bool:
    """llama-server's reply to every route while it loads a model (server-http.cpp):
    503 with ``{"error": {"code": 503, "message": "Loading model", ...}}``."""
    error = data.get("error") if isinstance(data, dict) else None
    return status == 503 and isinstance(error, dict) and error.get("message") == "Loading model"


async def _identify(preset: str, endpoint: str, transport, timeout: float) -> Server | None:
    root = _root(endpoint)
    loading = False
    try:
        async with _client(endpoint, transport, timeout) as client:
            if preset == "ollama":
                _, data = await _read(client, "GET", root + "/api/version")
                found = isinstance(data, dict) and "version" in data
            elif preset in ("llamacpp", "mlx"):
                # Both runtimes have used port 8080; only llama-server has /props. It
                # answers with its settings, with "role": "router" in router mode, or
                # with 503 "Loading model" while it loads one.
                status, data = await _read(client, "GET", root + "/props", errors=True)
                if _loading_reply(status, data):
                    preset, found, loading = "llamacpp", True, True
                elif (
                    status == 200
                    and isinstance(data, dict)
                    and ("default_generation_settings" in data or data.get("role") == "router")
                ):
                    preset, found = "llamacpp", True
                else:
                    _, data = await _read(client, "GET", endpoint + "/models")
                    preset, found = "mlx", isinstance(data, dict) and "data" in data
            elif preset == "lmstudio":
                _, data = await _read(client, "GET", root + "/api/v1/models")
                found = isinstance(data, dict) and "models" in data
                if not found:
                    _, data = await _read(client, "GET", endpoint + "/models")
                    found = isinstance(data, dict) and "data" in data
            else:
                _, data = await _read(client, "GET", endpoint + "/models")
                found = isinstance(data, dict) and "data" in data
    except (httpx.HTTPError, OSError, GearFifthError):
        return None
    if not found:
        return None
    label = PRESETS[preset].label
    if preset == "mlx":
        label = "mlx-lm server, or another compatible server"
    return Server(preset, label, endpoint, True, loading=loading)


async def _probe(preset: str, endpoint: str, transport, timeout: float) -> Server | None:
    # At most two requests per address; a server that accepts and then stalls, or
    # sends its reply slowly, is given up on after twice the per-request timeout.
    try:
        return await asyncio.wait_for(_identify(preset, endpoint, transport, timeout), 2 * timeout)
    except TimeoutError:
        return None


async def find_local_servers(
    candidates: list[tuple[str, str]] | None = None,
    *,
    transport: httpx.AsyncBaseTransport | None = None,
    timeout: float = 1.0,
) -> list[Server]:
    """The known local runtimes that answer on their default loopback address.

    Only loopback addresses are asked; a candidate on any other host is refused.
    All addresses are asked at once, and the whole search takes at most twice
    ``timeout`` (2 seconds by default); a closed port is noticed at once.
    """
    candidates = default_local_candidates() if candidates is None else candidates
    checked = []
    for preset, endpoint in candidates:
        endpoint = check_base_url(endpoint)
        host = urlsplit(endpoint).hostname or ""
        if host not in ("127.0.0.1", "localhost", "::1"):
            raise invalid(f"{endpoint} is not a loopback address; only local ports are probed")
        checked.append((preset, endpoint))
    found = await asyncio.gather(
        *(_probe(preset, endpoint, transport, timeout) for preset, endpoint in checked)
    )
    return [server for server in found if server is not None]


def default_program_path() -> str:
    """The folders ``find_installed`` looks in: the PATH of this process."""
    return os.environ.get("PATH", "")


def _native_program(path: str) -> bool:
    """Whether ``path`` is a regular file that is not a script.

    llama.cpp's launcher is a native program named ``llama``; other packages put a
    Python script of that name on the PATH. Only the first two bytes are read.
    """
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_CLOEXEC)
    except OSError:
        return False
    try:
        return stat.S_ISREG(os.fstat(descriptor).st_mode) and os.read(descriptor, 2) != b"#!"
    except OSError:
        return False
    finally:
        os.close(descriptor)


def find_installed(running: Iterable[str] = (), search_path: str | None = None) -> list[Installed]:
    """Local runtimes whose program is on the PATH, except the presets in ``running``.

    Each comes with the line that starts it. Programs are looked up by name only:
    nothing is run, and ``search_path`` (the PATH by default) is the only place
    looked in.
    """
    search_path = default_program_path() if search_path is None else search_path
    running = set(running)
    result = []
    for name in LOCAL_ORDER:
        if name in running:
            continue
        for program, start in RUNTIMES[name].programs:
            found = shutil.which(program, path=search_path) if search_path else None
            if found and (program != "llama" or _native_program(found)):
                result.append(Installed(name, PRESETS[name].label, program, start))
                break
    return result


def not_running_line(item: Installed, startable: bool = False) -> str:
    """One plain sentence for a runtime installed here that does not answer;
    ``startable`` when its downloaded models are listed and choosing one starts it."""
    if startable:
        return f"{item.label} is installed but not running; choosing one of its models starts it."
    return f"{item.label} is installed but not running. Start it with: {item.start}"


# ------------------------------------------------- Ollama installed, not running

# Where a server started with `ollama serve` keeps its models: the folder in
# OLLAMA_MODELS, or else .ollama/models in the home folder, on every platform
# (envconfig.Models in Ollama's envconfig/config.go; docs.ollama.com/faq, "Where
# are models stored?"). Each downloaded model is one small JSON manifest at
# manifests/HOST/NAMESPACE/MODEL/TAG (server/manifest.go, Manifests), named as
# `ollama list` names it by types/model/name.go (ParseNameFromFilepath and
# DisplayShortest). Read on 2026-11-22. The Linux service's own folder,
# /usr/share/ollama/.ollama/models, is not read: a server started here does not use it.
OLLAMA_START_SECONDS = 15.0
MAX_MANIFEST_BYTES = 64 * 1024
# At most this many folder entries are looked at in the manifests folder.
MAX_STORE_ENTRIES = 10000
_OLLAMA_PART = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,79}\Z")
_OLLAMA_HOST = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.:-]{0,349}\Z")
# OLLAMA_HOST values that keep Ollama on its default address on this computer.
_DEFAULT_HOSTS = {
    "",
    *(
        f"{scheme}{host}{port}"
        for scheme in ("", "http://")
        for host in ("127.0.0.1", "localhost", "0.0.0.0")
        for port in ("", ":11434")
    ),
}


def _ollama_variable(environ: Mapping[str, str], name: str) -> str:
    # As Ollama reads its variables: spaces and surrounding quotes are dropped.
    return environ.get(name, "").strip().strip("\"'")


def ollama_models_folder(environ: Mapping[str, str] | None = None) -> Path:
    """The folder ``ollama serve`` started by this process would keep its models in."""
    environ = os.environ if environ is None else environ
    folder = _ollama_variable(environ, "OLLAMA_MODELS")
    return Path(folder) if folder else Path.home() / ".ollama" / "models"


def ollama_endpoint() -> str:
    """Ollama's default address, as the Ollama preset reaches it."""
    return check_base_url(PRESETS["ollama"].endpoint)


def ollama_startable(environ: Mapping[str, str] | None = None) -> bool:
    """Whether a started ``ollama serve`` listens on the default address."""
    environ = os.environ if environ is None else environ
    return _ollama_variable(environ, "OLLAMA_HOST").rstrip("/").lower() in _DEFAULT_HOSTS


class _StoreLimit(Exception):
    pass


def _entries(path: str, budget: list[int]) -> list[os.DirEntry]:
    result = []
    with os.scandir(path) as listing:
        for entry in listing:
            budget[0] -= 1
            if budget[0] < 0:
                raise _StoreLimit
            result.append(entry)
    return sorted(result, key=lambda entry: entry.name)


def _manifest(path: str) -> bool:
    """Whether ``path`` is a small regular file holding an Ollama manifest."""
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NONBLOCK | getattr(os, "O_CLOEXEC", 0))
    except OSError:
        return False
    try:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_MANIFEST_BYTES:
            return False
        data = json.loads(os.read(descriptor, MAX_MANIFEST_BYTES + 1).decode("utf-8"))
    except (OSError, UnicodeError, ValueError, RecursionError):
        return False
    finally:
        os.close(descriptor)
    return isinstance(data, dict) and isinstance(data.get("layers"), list)


def _ollama_name(host: str, namespace: str, model: str, tag: str) -> str:
    if host.lower() != "registry.ollama.ai":
        return f"{host}/{namespace}/{model}:{tag}"
    if namespace.lower() != "library":
        return f"{namespace}/{model}:{tag}"
    return f"{model}:{tag}"


def downloaded_ollama_models(environ: Mapping[str, str] | None = None) -> list[str] | None:
    """The models Ollama has downloaded here, named as ``ollama list`` names them,
    such as ``qwen3:4b``; None when its manifests folder cannot be read.

    Nothing is started. Only manifest files are read, each at most 64 KiB, at most
    ``MAX_MODELS`` of them, and at most ``MAX_STORE_ENTRIES`` folder entries are
    looked at; a larger store gives None.
    """
    root = ollama_models_folder(environ) / "manifests"
    budget = [MAX_STORE_ENTRIES]
    names: set[str] = set()
    try:
        if not root.is_dir():
            return None
        for host in _entries(str(root), budget):
            if not _OLLAMA_HOST.match(host.name) or not host.is_dir():
                continue
            for namespace in _entries(host.path, budget):
                if not _OLLAMA_PART.match(namespace.name) or not namespace.is_dir():
                    continue
                for model in _entries(namespace.path, budget):
                    if not _OLLAMA_PART.match(model.name) or not model.is_dir():
                        continue
                    for tag in _entries(model.path, budget):
                        if not _OLLAMA_PART.match(tag.name) or len(names) >= MAX_MODELS:
                            continue
                        if _manifest(tag.path):
                            names.add(_ollama_name(host.name, namespace.name, model.name, tag.name))
    except (OSError, _StoreLimit):
        return None
    return sorted(names)


def ollama_log_path(home: Path) -> Path:
    """Where the output of an ``ollama serve`` that Gear Fifth started goes."""
    return Path(home) / ".gearfifth" / "ollama.log"


async def ollama_answers(*, transport: httpx.AsyncBaseTransport | None = None) -> bool:
    """Whether Ollama answers at its default address, within about two seconds."""
    return await _probe("ollama", ollama_endpoint(), transport, 1.0) is not None


async def start_ollama(
    home: Path,
    *,
    environ: Mapping[str, str] | None = None,
    seconds: float | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
) -> str:
    """Start ``ollama serve`` in the background and wait until it answers.

    It runs in its own session, reads nothing, and writes to ``ollama_log_path``,
    readable only by the user. Gear Fifth never stops it: it keeps running as when
    the user starts it. Returns "" once Ollama answers at its default address
    within ``seconds`` (``OLLAMA_START_SECONDS``), or else one plain line that says
    why not, with the log's path.
    """
    import subprocess

    search_path = default_program_path() if environ is None else environ.get("PATH", "")
    environ = os.environ if environ is None else environ
    log = ollama_log_path(home)
    program = shutil.which("ollama", path=search_path) if search_path else None
    if program is None:
        return "Ollama is not installed here: no ollama program is on the PATH."
    try:
        log.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0)
        descriptor = os.open(log, flags, 0o600)
    except OSError as error:
        return f"Could not start Ollama: {log} cannot be written ({type(error).__name__})."
    try:
        if os.name != "nt":
            os.fchmod(descriptor, 0o600)
        options: dict = {"start_new_session": True}
        if os.name == "nt":
            options = {
                "creationflags": subprocess.CREATE_NEW_PROCESS_GROUP
                | subprocess.DETACHED_PROCESS
                | subprocess.CREATE_NO_WINDOW
            }
        process = subprocess.Popen(
            [program, "serve"],
            stdin=subprocess.DEVNULL,
            stdout=descriptor,
            stderr=subprocess.STDOUT,
            cwd=str(home),
            env=dict(environ),
            close_fds=True,
            **options,
        )
    except OSError as error:
        return f"Could not start Ollama ({type(error).__name__}); its log is {log}."
    finally:
        os.close(descriptor)
    seconds = OLLAMA_START_SECONDS if seconds is None else seconds
    loop = asyncio.get_running_loop()
    deadline = loop.time() + seconds
    while True:
        if await ollama_answers(transport=transport):
            return ""
        code = process.poll()
        if code is not None:
            return f"Ollama stopped as it started (exit status {code}); its log is {log}."
        if loop.time() >= deadline:
            return f"Ollama did not answer within {seconds:g} seconds; its log is {log}."
        await asyncio.sleep(0.25)


async def start_named_ollama(
    config: dict, say, *, environ: Mapping[str, str] | None = None
) -> None:
    """For a start with ``--model`` naming a model Ollama downloaded here, on Ollama
    at its default address: start Ollama when it is installed and does not answer,
    saying so in one line, and one line more when it does not come up. The session
    starts either way."""
    given, environ = environ, os.environ if environ is None else environ
    try:
        connection = resolve_connection(config)
    except GearFifthError:
        return
    if connection.preset != "ollama" or not connection.endpoint:
        return
    if not same_address(connection.endpoint, ollama_endpoint()) or not ollama_startable(environ):
        return
    model = config["model"]["model"].strip()
    downloaded = downloaded_ollama_models(environ) or []
    if model not in downloaded and f"{model}:latest" not in downloaded:
        return
    if not find_installed((), given["PATH"] if given else None) or await ollama_answers():
        return
    say("Starting Ollama…")
    problem = await start_ollama(Path(config.get("home") or Path.home()), environ=given)
    if problem:
        say(problem)


def more_models_entries(
    installed: Iterable[Installed],
    empty: Iterable[str | tuple[str, str]] = (),
    startable: Iterable[str] = (),
) -> list[tuple[str, str]]:
    """``more_models_lines`` with the command each line names: ``(line, command)``,
    where command is the start line of a runtime installed here, the runtime's own
    command for getting a model, or "" for the line that sums several up.

    ``empty`` holds ``empty_server_hint`` lines, or ``(line, command)`` pairs.
    ``startable`` names the runtimes whose downloaded models are listed."""
    installed = list(installed)
    startable = set(startable)
    hints = [entry if isinstance(entry, tuple) else (entry, "") for entry in empty]
    entries = [(not_running_line(item, item.preset in startable), item.start) for item in installed]
    entries += [(line, command) for line, command in hints if line]
    if len(entries) <= 2:
        return entries
    if len(installed) == len(entries) and not startable & {item.preset for item in installed}:
        labels = [item.label for item in installed]
        names = ", ".join(labels[:-1]) + " and " + labels[-1]
        return [(f"{names} are installed but not running; see gearfifth models.", "")]
    return [
        (
            f"{len(entries)} model servers here need a step before they list models;"
            " see gearfifth models.",
            "",
        )
    ]


def more_models_lines(installed: Iterable[Installed], empty: Iterable[str] = ()) -> list[str]:
    """What to do to see more models, in at most two lines: one sentence per runtime
    installed here but not running, and the ``empty_server_hint`` of each running
    server without models. More than two become one line that names them."""
    return [line for line, _command in more_models_entries(installed, empty)]


async def not_running(
    answered: Iterable[str],
    *,
    search_path: str | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
) -> list[Installed]:
    """The runtimes installed here that answer nowhere, except the presets in
    ``answered``: only their own loopback addresses are asked."""
    installed = find_installed(answered, search_path)
    if not installed:
        return []
    presets = {item.preset for item in installed}
    candidates = [pair for pair in default_local_candidates() if pair[0] in presets]
    running = {
        server.preset for server in await find_local_servers(candidates, transport=transport)
    }
    return [item for item in installed if item.preset not in running]


def empty_server_hint(preset: str | None) -> str:
    """What to say about a server that answers and lists no models: the runtime's
    own command for getting one, or "" when Gear Fifth knows none."""
    runtime = RUNTIMES.get(preset or "")
    if runtime is None or not runtime.get_model:
        return ""
    return f"{PRESETS[preset].label} has no models yet. {runtime.get_model}"


def empty_server_command(preset: str | None) -> str:
    """The command in ``empty_server_hint``: what gets the runtime a model, or ""."""
    runtime = RUNTIMES.get(preset or "")
    if runtime is None or not runtime.get_model:
        return ""
    return runtime.get_model.rpartition(": ")[2]


def hosted_services(
    environ: Mapping[str, str] | None = None, home: Path | None = None
) -> list[Server]:
    """Every hosted service with a preset; ``key_set`` tells whether its variable is
    set, and ``key_saved`` whether a key is saved for it in ``home``."""
    from .credentials import saved_services

    environ = os.environ if environ is None else environ
    try:
        saved = set(saved_services(home))
    except (GearFifthError, OSError):
        # A store that cannot be read is said where a key from it would be sent;
        # finding servers that need no key goes on without it.
        saved = set()
    result = []
    for preset in PRESETS.values():
        if preset.local:
            continue
        value = environ.get(preset.key_env or "", "")
        result.append(
            Server(
                preset.name,
                preset.label,
                check_base_url(preset.endpoint),
                False,
                preset.key_env,
                bool(value.strip()),
                preset.name in saved,
            )
        )
    return result


def server_question(local: list[Server], hosted: list[Server]) -> Question:
    """Running local servers first, then hosted services whose key is set or saved."""
    ready = [*local, *(server for server in hosted if server.key_set or server.key_saved)]
    options = [(_server_value(server), server_label(server)) for server in ready]
    if ready:
        return Question(
            "Which provider should Gear Fifth use?",
            options,
            options[0][0],
            "Found on this computer or by its key; another address works too.",
        )
    choices = [
        *(
            Server(name, PRESETS[name].label, check_base_url(PRESETS[name].endpoint), True)
            for name in LOCAL_ORDER
        ),
        *hosted,
    ]
    return Question(
        "Which provider should Gear Fifth use?",
        [(_server_value(server), server_label(server)) for server in choices],
        None,
        "No running local server and no key variable were found; start a server or set a "
        "key first, or choose one now and do that before you start.",
    )


def _server_value(server: Server) -> str:
    return f"{server.preset or 'compatible'} {server.endpoint}"


def server_label(server: Server) -> str:
    if server.local:
        loading = " (loading its model)" if server.loading else ""
        return f"{server.label} at {server.endpoint}{loading}"
    if server.key_set:
        return f"{server.label} (key in {server.key_env})"
    if server.key_saved:
        return f"{server.label} (saved key)"
    return f"{server.label} (set {server.key_env} first)"


def server_from_value(value: str, environ: Mapping[str, str] | None = None) -> Server:
    """The ``Server`` for an option value of ``server_question``, or a typed endpoint URL."""
    preset_name, _, endpoint = value.partition(" ")
    if not endpoint and "://" in preset_name:
        preset_name, endpoint = "compatible", preset_name
    preset = PRESETS.get(preset_name)
    endpoint = check_base_url(endpoint or (preset.endpoint if preset else ""))
    if preset is None:
        host = urlsplit(endpoint).hostname or ""
        local = host in ("127.0.0.1", "localhost", "::1")
        return Server(None, "OpenAI-compatible server", endpoint, local)
    environ = os.environ if environ is None else environ
    key = preset.key_env if endpoint == check_base_url(preset.endpoint) else None
    return Server(
        preset.name,
        preset.label,
        endpoint,
        preset.local,
        key,
        bool(key and environ.get(key, "").strip()),
    )


# ------------------------------------------------------------ listing models


def _openai_list(data: object) -> list[ModelInfo]:
    rows = data.get("data") if isinstance(data, dict) else data
    if not isinstance(rows, list):
        return []
    result = []
    for row in rows[:MAX_MODELS]:
        if not isinstance(row, dict) or not isinstance(row.get("id"), str) or not row["id"]:
            continue
        top = row.get("top_provider") if isinstance(row.get("top_provider"), dict) else {}
        window = next(
            (
                number
                for number in (
                    _positive(row.get("max_model_len")),
                    _positive(row.get("context_length")),
                    _positive(row.get("context_window")),
                    _positive(top.get("context_length")),
                )
                if number is not None
            ),
            None,
        )
        tools = None
        if isinstance(row.get("supported_parameters"), list):
            tools = "tools" in row["supported_parameters"]
        result.append(ModelInfo(row["id"], window, tools))
    return result


async def _ollama_models(client, endpoint: str) -> list[ModelInfo]:
    root = _root(endpoint)
    _, tags = await _read(client, "GET", root + "/api/tags")
    _, running = await _read(client, "GET", root + "/api/ps")
    loaded, outside = {}, {}
    for row in (running or {}).get("models", []) if isinstance(running, dict) else []:
        if isinstance(row, dict):
            # /api/ps: size is the loaded model's bytes, size_vram the part in video
            # memory; the rest is in system memory, as `ollama ps` shows "48%/52% CPU/GPU".
            size, vram = row.get("size"), row.get("size_vram")
            share = None
            if type(size) is int and type(vram) is int and 0 <= vram < size:
                share = (size - vram) * 100 // size or None
            for key in ("name", "model"):
                if isinstance(row.get(key), str):
                    loaded[row[key]] = _positive(row.get("context_length"))
                    outside[row[key]] = share
    names = [
        row["name"]
        for row in ((tags or {}).get("models", []) if isinstance(tags, dict) else [])
        if isinstance(row, dict) and isinstance(row.get("name"), str)
    ][:MAX_MODELS]
    result = []
    for position, name in enumerate(names):
        tools, note = None, ""
        if position < MAX_DETAILED:
            _, shown = await _read(client, "POST", root + "/api/show", body={"model": name})
            if isinstance(shown, dict):
                if isinstance(shown.get("capabilities"), list):
                    tools = "tools" in shown["capabilities"]
                info = shown.get("model_info") if isinstance(shown.get("model_info"), dict) else {}
                trained = next(
                    (
                        _positive(value)
                        for key, value in info.items()
                        if isinstance(key, str) and key.endswith(".context_length")
                    ),
                    None,
                )
                if trained:
                    note = f"trained for {trained} tokens"
        window = loaded.get(name)
        if name not in loaded:
            note = (note + "; " if note else "") + (
                "Ollama sets the window when it loads the model (OLLAMA_CONTEXT_LENGTH)"
            )
        result.append(
            ModelInfo(name, window, tools, name in loaded, note, cpu_share=outside.get(name))
        )
    return result


def _window(props: object) -> int | None:
    settings = props.get("default_generation_settings") if isinstance(props, dict) else None
    return _positive(settings.get("n_ctx")) if isinstance(settings, dict) else None


# llama-server router mode: what a model's status.value means (tools/server/README.md).
_ROUTER_NOTES = {
    "sleeping": "asleep; loads again when used",
    "downloading": "still downloading",
    "incomplete": "download not finished",
}


async def _llamacpp_models(client, endpoint: str) -> list[ModelInfo]:
    root = _root(endpoint)
    status, props = await _read(client, "GET", root + "/props", errors=True)
    if _loading_reply(status, props):
        raise GearFifthError(
            "model_loading", f"llama.cpp at {endpoint} is still loading its model."
        )
    _, listed = await _read(client, "GET", endpoint + "/models")
    if status == 200 and isinstance(props, dict) and props.get("role") == "router":
        return await _router_models(client, root, listed)
    window = _window(props) if status == 200 else None
    result = []
    for model in _openai_list(listed):
        result.append(ModelInfo(model.id, window or model.context_window, None, True))
    return result


async def _router_models(client, root: str, listed: object) -> list[ModelInfo]:
    """The models of llama-server in router mode, each with its own status.

    Only a loaded model's window is read, from its instance's /props, and with
    autoload=false, so that listing never loads a model.
    """
    rows = listed.get("data") if isinstance(listed, dict) else None
    result, detailed = [], 0
    for row in rows[:MAX_MODELS] if isinstance(rows, list) else []:
        if not isinstance(row, dict) or not isinstance(row.get("id"), str) or not row["id"]:
            continue
        state = row.get("status") if isinstance(row.get("status"), dict) else {}
        value = state.get("value")
        window = None
        if value == "loaded" and detailed < MAX_DETAILED:
            detailed += 1
            query = urlencode({"model": row["id"], "autoload": "false"})
            status, props = await _read(client, "GET", f"{root}/props?{query}")
            window = _window(props) if status == 200 else None
        note = "failed to load" if state.get("failed") is True else _ROUTER_NOTES.get(value, "")
        result.append(
            ModelInfo(row["id"], window, None, value == "loaded", note, loading=value == "loading")
        )
    return result


async def _lmstudio_models(client, endpoint: str) -> list[ModelInfo]:
    _, data = await _read(client, "GET", _root(endpoint) + "/api/v1/models")
    rows = data.get("models") if isinstance(data, dict) else None
    if not isinstance(rows, list):
        _, listed = await _read(client, "GET", endpoint + "/models")
        return _openai_list(listed)
    result = []
    for row in rows[:MAX_MODELS]:
        if not isinstance(row, dict) or row.get("type") != "llm" or not row.get("key"):
            continue
        instances = [item for item in row.get("loaded_instances") or [] if isinstance(item, dict)]
        window = next(
            (
                _positive((item.get("config") or {}).get("context_length"))
                for item in instances
                if isinstance(item.get("config"), dict)
            ),
            None,
        )
        capabilities = row.get("capabilities") if isinstance(row.get("capabilities"), dict) else {}
        # LM Studio can run tools for other models through a prompt format, so only
        # a positive answer is recorded.
        tools = True if capabilities.get("trained_for_tool_use") is True else None
        maximum = _positive(row.get("max_context_length"))
        note = f"supports up to {maximum} tokens when loaded with that length" if maximum else ""
        result.append(ModelInfo(str(row["key"]), window, tools, bool(instances), note))
    return result


async def list_models(
    server: Server,
    environ: Mapping[str, str] | None = None,
    *,
    transport: httpx.AsyncBaseTransport | None = None,
    timeout: float = 10.0,
    headers: Mapping[str, str] | None = None,
    service: str | None = None,
    home: Path | None = None,
) -> list[ModelInfo]:
    """Ask the chosen server's own endpoint for its models and their limits.

    A hosted service gets its key from the named variable when it is set, or
    else the key saved in ``home`` for ``service``; only at the server's own
    address and without redirects. ``service`` is by default a built-in hosted
    service's own name at its own address, and ``""`` sends no saved key. Loaded
    models come first.
    """
    environ = os.environ if environ is None else environ
    endpoint = check_base_url(server.endpoint)
    sent = dict(headers or {})
    key = ""
    if server.key_env and environ.get(server.key_env, "").strip():
        key = read_secret(server.key_env, environ.get, f"{server.label} reads its API key")
        service = None
    else:
        from .credentials import saved_key

        service = _hosted_service(server) if service is None else service
        # A server without a key variable still lists its models when the saved
        # keys cannot be read.
        needed = server.key_env is not None
        key = (saved_key(service, home, needed=needed) or "") if service else ""
        service = service if key else None
    anthropic = server.preset == "anthropic"
    if key:
        hide_in_records(key)  # as a session's own key: see providers.create_provider
        sent.update({"x-api-key": key} if anthropic else {"Authorization": f"Bearer {key}"})
    if anthropic:
        sent["anthropic-version"] = "2023-06-01"
    check_headers(sent, key, None if service else server.key_env)
    try:
        async with _client(endpoint, transport, timeout) as client:
            if server.preset == "ollama":
                models = await _ollama_models(client, endpoint)
            elif server.preset == "llamacpp":
                models = await _llamacpp_models(client, endpoint)
            elif server.preset == "lmstudio":
                models = await _lmstudio_models(client, endpoint)
            else:
                path = "/v1/models" if anthropic else "/models"
                status, data = await _read(client, "GET", endpoint + path, headers=sent)
                if status in (401, 403):
                    variable = server.key_env or "its key variable"
                    raise GearFifthError(
                        "provider_auth",
                        f"{endpoint} refused the model list (HTTP {status}); "
                        + (
                            f"it did not accept the saved key for {service}; run "
                            f"gearfifth connect {service} to replace it"
                            if service
                            else f"check the key in {variable}"
                        ),
                    )
                if status >= 500:
                    # A server that fails is not a server with no other models.
                    raise GearFifthError(
                        "provider_network",
                        f"{endpoint} could not give its model list (HTTP {status})",
                    )
                models = _openai_list(data)
    except ValueError as error:
        raise GearFifthError(
            "provider_protocol",
            f"could not read the model list from {endpoint} ({type(error).__name__})",
        ) from None
    except (httpx.HTTPError, OSError) as error:
        advice = "is the model server running?" if server.local else "check your network"
        raise GearFifthError(
            "provider_network",
            f"could not list models at {endpoint} ({type(error).__name__}); {advice}",
        ) from None
    return sorted(models, key=lambda model: (not (model.loaded or model.loading), model.id))


def memory_state(loaded: bool, loading: bool, cpu_share: int | None) -> str:
    """A model's state in memory: ``loading``, ``loaded``, ``loaded, 48% on the CPU``,
    or empty when it is not loaded."""
    if loading:
        return "loading"
    if not loaded:
        return ""
    if cpu_share == 100:
        return "loaded, on the CPU"
    return f"loaded, {cpu_share}% on the CPU" if cpu_share else "loaded"


def model_question(models: list[ModelInfo]) -> Question:
    """One question with a default: a loaded model, else one known to make tool calls.

    A model known to make no tool calls is suggested only when every model is one.
    A model that is loading counts as loaded.
    """
    options = []
    for model in models:
        details = []
        if model.context_window:
            details.append(f"{model.context_window} tokens")
        if model.tools is False:
            details.append("no tool calls: chat only")
        state = memory_state(model.loaded, model.loading, model.cpu_share)
        if state:
            details.append(state)
        options.append((model.id, model.id + (f" ({', '.join(details)})" if details else "")))
    # Enter must not take a chat-only model when another may call tools.
    able = [model for model in models if model.tools is not False] or models
    default = next((model.id for model in able if model.loaded or model.loading), None)
    default = default or next((model.id for model in able if model.tools), None)
    default = default or (able[0].id if able else None)
    note = "Gear Fifth works through tool calls; a model without them can only chat."
    if not models:
        note = "The server listed no models; type the model name it uses."
    return Question("Which model should Gear Fifth use?", options, default, note)


def automatic_model(models: list[ModelInfo]) -> ModelInfo | None:
    """The model a first start takes without asking, or None when it must ask.

    That is the server's only model, or its only loaded one; one that is loading
    counts as loaded. A model known to make no tool calls is not taken while
    another model of the server may make them.
    """
    if len(models) == 1:
        return models[0]
    loaded = [model for model in models if model.loaded or model.loading]
    if len(loaded) == 1 and (
        loaded[0].tools is not False or all(model.tools is False for model in models)
    ):
        return loaded[0]
    return None


# ------------------------------------------------------------ saving a choice


def _toml_key(key: str) -> str:
    return key if re.fullmatch(r"[A-Za-z0-9_-]+", key) else json.dumps(key, ensure_ascii=False)


def _toml_string(value: str) -> str:
    # JSON string escapes are valid TOML basic-string escapes.
    return json.dumps(value, ensure_ascii=False)


def _provider_name(server: Server, providers: dict) -> tuple[str, bool]:
    """Reuse a declared provider at the same address; else pick a free name."""
    for name, declaration in providers.items():
        endpoint = declaration.get("endpoint")
        preset = PRESETS.get(declaration.get("preset") or name)
        endpoint = endpoint or (preset.endpoint if preset else None)
        try:
            same = endpoint is not None and check_base_url(endpoint) == server.endpoint
        except GearFifthError:
            same = False
        if same:
            return name, False
    base = server.preset or "local"
    name, number = base, 2
    while name in providers:
        name, number = f"{base}-{number}", number + 1
    if not PROVIDER_NAME.fullmatch(name):
        raise invalid(f"cannot name a provider {name!r}")
    return name, True


def _provider_table(name: str, server: Server) -> list[str]:
    lines = [f"[providers.{_toml_key(name)}]"]
    preset: Preset | None = PRESETS.get(server.preset or "")
    if preset is not None:
        lines.append(f"preset = {_toml_string(preset.name)}")
    if preset is None or check_base_url(preset.endpoint) != server.endpoint:
        lines.append(f"endpoint = {_toml_string(server.endpoint)}")
    return lines


def _model_table(name: str, model: ModelInfo) -> list[str]:
    lines = []
    if model.context_window:
        lines.append(f"context_window = {model.context_window}")
    if model.tools is False:
        lines.append("tools = false")
    if not lines:
        return []
    return [f"[providers.{_toml_key(name)}.models.{_toml_key(model.id)}]", *lines]


def _set_model_line(text: str, reference: str) -> str:
    """Replace the top-level ``model`` line, or add one before the first table."""
    lines = text.splitlines(keepends=True)
    entry = f"model = {_toml_string(reference)}\n"
    first_table = next(
        (i for i, line in enumerate(lines) if line.lstrip().startswith("[")), len(lines)
    )
    for i in range(first_table):
        if re.match(r"\s*model\s*=", lines[i]):
            lines[i] = entry
            return "".join(lines)
    # After leading comments, so a file's header comment stays first.
    position = 0
    while position < first_table and lines[position].lstrip().startswith("#"):
        position += 1
    lines.insert(position, entry)
    return "".join(lines)


def _read_existing(path: Path, *, links: bool = False) -> str:
    """The configuration's text, "" when there is none.

    With ``links`` a symbolic link is read through, as sessions read it; a caller
    that will replace the file leaves it off, because that would replace the link.
    """
    if path.is_symlink() and not links:
        raise invalid(
            f"{path} is a symbolic link; Gear Fifth does not rewrite it. "
            "Add the setting to the file it points to by hand."
        )
    if not path.exists():
        return ""
    with open(path, "rb") as source:
        raw = source.read(CONFIG_LIMIT + 1)
    if len(raw) > CONFIG_LIMIT:
        raise invalid(f"{path} exceeds 1 MiB")
    try:
        return raw.decode("utf-8")
    except UnicodeError:
        raise invalid(f"{path} is not UTF-8 text") from None


def plan_choice(text: str, server: Server, model: ModelInfo) -> tuple[str, str, bool, bool]:
    """The new file text, the model reference, and what was added; no I/O."""
    try:
        current = tomllib.loads(text)
    except ValueError as error:
        raise invalid(f"the configuration is not valid TOML ({error}); fix it first") from None
    except RecursionError:
        # tomllib reads nested arrays and tables by recursion, about 500 levels deep.
        raise invalid(
            "the configuration is not valid TOML (its values are nested too deeply); fix it first"
        ) from None
    providers = current.get("providers", {})
    if not isinstance(providers, dict):
        raise invalid("providers in the configuration is not a table; fix it first")
    name, new_provider = _provider_name(server, providers)
    declared = providers.get(name, {}) if not new_provider else {}
    models = declared.get("models", {}) if isinstance(declared, dict) else {}
    known = isinstance(models, dict) and (
        model.id in models
        or any(isinstance(item, dict) and item.get("id") == model.id for item in models.values())
    )
    blocks = []
    if new_provider:
        blocks.append(_provider_table(name, server))
    added_model = False
    if not known:
        # On Ollama's own route Gear Fifth sets the window; saving the one Ollama has
        # loaded now, often its 4,096 default, would hold it there.
        if own_api(PRESETS.get(server.preset or ""), server.endpoint):
            model = ModelInfo(model.id, None, model.tools, model.loaded, model.note)
        table = _model_table(name, model)
        if table:
            blocks.append(table)
            added_model = True
    reference = f"{name}/{model.id}"
    updated = _set_model_line(text, reference)
    if blocks:
        if updated and not updated.endswith("\n"):
            updated += "\n"
        for block in blocks:
            updated += ("\n" if updated else "") + "\n".join(block) + "\n"
    return updated, reference, new_provider, added_model


# A role table as written by hand or by the documentation: [model_roles.NAME].
_ROLE_TABLE = re.compile(r'\s*\[\s*model_roles\s*\.\s*(?:"(\w+)"|(\w+))\s*\]\s*(?:#.*)?\Z')


def _role_endpoint(config: dict, role: str) -> str | None:
    """The address a role's requests go to; None when the role does not resolve."""
    chosen = copy.deepcopy(config)
    try:
        choose_model(chosen, config["model_roles"][role]["model"])
        finish_selection(chosen)
        return resolve_connection(chosen).endpoint
    except (GearFifthError, KeyError, TypeError):
        return None


def _moved_roles(before: dict, after: dict) -> list[str]:
    """Roles whose requests went to one server before a choice and to another after it.

    A role with a plain model ID runs on the session's server, so a new server
    would receive the earlier server's model ID. A role that names a declared
    server keeps that server and is not listed.
    """
    moved = []
    for role in before.get("model_roles", {}):
        earlier = _role_endpoint(before, role)
        if earlier is None:
            continue
        now = _role_endpoint(after, role)
        if now is None or not same_address(earlier, now):
            moved.append(role)
    return moved


def _drop_roles(text: str, roles: list[str]) -> str | None:
    """``text`` without the ``[model_roles.NAME]`` tables of ``roles``; None if not possible.

    Comments and blank lines before the next table stay. The result must parse to
    the same settings minus those roles, so a role written in another form (an
    inline table, dotted keys) leaves the text unchanged and gives None. A role's table
    under its former name (FORMER_ROLES) is that role's.
    """
    names = {name for name in [*roles, *FORMER_ROLES] if FORMER_ROLES.get(name, name) in roles}
    kept: list[str] = []
    trailing: list[str] = []
    dropping = False
    for line in text.splitlines(keepends=True):
        stripped = line.strip()
        if stripped.startswith("["):
            kept.extend(trailing)
            trailing = []
            match = _ROLE_TABLE.match(line.rstrip("\r\n"))
            dropping = bool(match) and (match.group(1) or match.group(2)) in names
            if dropping:
                while kept and not kept[-1].strip():
                    kept.pop()
                continue
        elif dropping:
            if not stripped or stripped.startswith("#"):
                trailing.append(line)
            else:
                trailing = []
            continue
        kept.append(line)
    kept.extend(trailing)
    result = "".join(kept)
    try:
        expected, parsed = tomllib.loads(text), tomllib.loads(result)
    except (ValueError, RecursionError):
        return None
    left = expected.get("model_roles", {})
    written = [name for name in left if name in names] if isinstance(left, dict) else []
    if {FORMER_ROLES.get(name, name) for name in written} != set(roles):
        return None
    for name in written:
        del left[name]
    if not left and "model_roles" not in parsed:
        expected.pop("model_roles", None)
    return result if parsed == expected else None


def role_words(roles: list[str]) -> tuple[str, str, str]:
    """``model role subagent``/``model roles subagent and editor``, its verb and pronoun."""
    if len(roles) == 1:
        return f"model role {roles[0]}", "was", "it"
    return f"model roles {', '.join(roles[:-1])} and {roles[-1]}", "were", "them"


def roles_on_another_server(home: Path, server: Server, model: ModelInfo) -> tuple[list[str], bool]:
    """Model roles this choice would leave on the earlier server, and whether they can be removed.

    Reads the user's file and writes nothing. A file that does not load gives no
    roles; ``save_choice`` then reports the problem.
    """
    from .config import check_user_config

    path = Path(home) / ".gearfifth" / "config.toml"
    try:
        text = _read_existing(path)
        if not text.strip():
            return [], False
        before = check_user_config(text, path)
        updated = plan_choice(text, server, model)[0]
        roles = _moved_roles(before, check_user_config(updated, path))
    except GearFifthError:
        return [], False
    return roles, bool(roles) and _drop_roles(updated, roles) is not None


def _write_private(path: Path, text: str) -> None:
    """Replace ``path`` with ``text``, readable only by the user, in a private folder.

    A file or folder the user made read-only is refused, never made writable.
    """
    folder = path.parent
    for target in (path, folder):
        if target.exists() and not os.access(target, os.W_OK):
            raise invalid(
                f"{target} is read-only, so Gear Fifth leaves it unchanged; make it "
                "writable (chmod u+w) and try again"
            )
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(folder, 0o700)
    temporary = folder / f".config.toml.{os.getpid()}.tmp"
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as target:
            target.write(text)
            target.flush()
            os.fsync(target.fileno())
        os.replace(temporary, path)
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise
    os.chmod(path, 0o600)


def chat_only_note(model_id: str) -> str:
    """The note ``save_choice`` adds for a model that makes no tool calls."""
    return (
        f"{model_id} makes no tool calls, so it can only chat; choose another model "
        "for tasks that read or change things."
    )


def save_choice(
    home: Path,
    server: Server,
    model: ModelInfo,
    environ: Mapping[str, str] | None = None,
    *,
    remove_roles: bool = False,
) -> SavedChoice:
    """Record the chosen server and model in the user's configuration.

    Existing settings are kept as they are; only the top-level ``model`` line
    changes, and provider and model tables are added when missing. Model roles
    that this choice moves to another server are removed with ``remove_roles``,
    and otherwise named in a note. The result is checked like a normal start
    before it replaces the file.
    """
    from .config import check_user_config

    environ = os.environ if environ is None else environ
    path = Path(home) / ".gearfifth" / "config.toml"
    text = _read_existing(path)
    before = check_user_config(text, path) if text.strip() else None
    updated, reference, added_provider, added_model = plan_choice(text, server, model)
    after = check_user_config(updated, path)
    moved = _moved_roles(before, after) if before is not None else []
    removed = []
    if moved and remove_roles:
        trimmed = _drop_roles(updated, moved)
        if trimmed is not None:
            check_user_config(trimmed, path)
            updated, removed = trimmed, moved
    _write_private(path, updated)
    notes = []
    if moved:
        words, verb, pronoun = role_words(moved)
        notes.append(
            f"Removed the {words}, which {verb} set for your earlier server."
            if removed
            else f"The {words} {verb} set for your earlier server and now "
            f"{'runs' if len(moved) == 1 else 'run'} on {reference.split('/', 1)[0]}; "
            f"change or remove {pronoun} under [model_roles]."
        )
    if server.key_env and not environ.get(server.key_env, "").strip():
        from .credentials import saved_key

        service = _hosted_service(server)
        try:
            saved = service is not None and saved_key(service, home) is not None
        except (GearFifthError, OSError):
            saved = False
        if not saved:
            notes.append(
                f"Set {server.key_env} to your {server.label} key before you start"
                + (f", or save the key with: gearfifth connect {service}." if service else ".")
            )
    if model.tools is False:
        notes.append(chat_only_note(model.id))
    return SavedChoice(
        path, reference, reference.split("/", 1)[0], added_provider, added_model, notes, removed
    )


# ------------------------------------------------------- listing and switching


def _hosted_service(server: Server) -> str | None:
    """A built-in hosted service's name, when ``server`` is that service at its own
    address with its own key variable: the name its saved key has."""
    preset = PRESETS.get(server.preset or "")
    if preset is None or preset.local or server.key_env not in (None, preset.key_env):
        return None
    return preset.name if server.endpoint == check_base_url(preset.endpoint) else None


def _listing(config: dict, name: str) -> dict:
    """The configuration that reaches server ``name`` for a model listing."""
    selection = copy.deepcopy(config)
    selection["model"] = {"provider": name, "model": "listing"}
    if name in config.get("providers", {}):
        selection.pop("api_key_env", None)
    elif config["model"].get("endpoint"):
        selection["model"]["endpoint"] = config["model"]["endpoint"]
    return selection


def _server_for(config: dict, name: str) -> Server:
    connection = resolve_connection(_listing(config, name))
    preset = PRESETS.get(connection.preset or "")
    if preset is None:
        # A built-in service at another address, such as --provider anthropic with
        # --endpoint of a local gateway, or a server declared with api = "anthropic",
        # is still that kind of server: its list is asked for the way its chat is.
        kind = PRESETS.get(name)
        if kind is None and connection.api == "anthropic":
            kind = PRESETS["anthropic"]
        if kind is not None and kind.api == connection.api:
            preset = kind
    host = urlsplit(connection.endpoint or "").hostname or ""
    return Server(
        preset.name if preset else None,
        preset.label if preset else name,
        connection.endpoint,
        host in ("127.0.0.1", "localhost", "::1"),
        connection.key_variable,
    )


def configured_names(config: dict) -> list[str]:
    """Declared servers, and the session's server first when a model is chosen on it."""
    names = list(config.get("providers", {}))
    current = config["model"]["provider"]
    if current not in names and config["model"]["model"].strip():
        names.insert(0, current)
    return names


def configured_servers(config: dict) -> dict[str, Server]:
    """The address of each configured server, by name; servers that do not resolve are left out."""
    result = {}
    for name in configured_names(config):
        try:
            result[name] = _server_for(config, name)
        except GearFifthError:
            continue
    return result


def model_reference(config: dict, name: str, model: str) -> str:
    """What ``/model`` takes for ``model`` on server ``name``: ``NAME/MODEL`` for a
    declared server, the model alone on a server that is not declared."""
    return f"{name}/{model}" if config.get("providers", {}).get(name) else model


def declared_models(config: dict, name: str) -> list[dict]:
    """The models the configuration declares for server ``name``, as listing rows; no I/O."""
    rows = []
    for key, settings in config.get("providers", {}).get(name, {}).get("models", {}).items():
        rows.append(
            {
                "reference": model_reference(config, name, key),
                "provider": name,
                "model": settings.get("id", key),
                "source": "declared",
                **{k: settings[k] for k in ("context_window", "tools") if k in settings},
            }
        )
    return rows


async def served_models(
    config: dict,
    name: str,
    environ: Mapping[str, str] | None = None,
    *,
    transport: httpx.AsyncBaseTransport | None = None,
    timeout: float = 10.0,
) -> list[dict]:
    """What server ``name`` lists, as listing rows, without the models it declares.

    Raises ``GearFifthError`` when the server cannot be read.
    """
    environ = os.environ if environ is None else environ
    declaration = config.get("providers", {}).get(name, {})
    seen = set()
    for key, settings in declaration.get("models", {}).items():
        seen.update({key, settings.get("id", key)})
    server = _server_for(config, name)
    headers = {
        header: read_secret(variable, environ.get, f'provider "{name}" reads the header {header}')
        for header, variable in declaration.get("headers_env", {}).items()
        if environ.get(variable, "").strip()
    }
    for value in headers.values():
        hide_in_records(value)
    headers.update(declaration.get("headers", {}))
    # The key saved for this server, where a session on it would send one.
    service = saved_key_service(resolve_connection(_listing(config, name)))
    listed = await list_models(
        server,
        environ,
        transport=transport,
        headers=headers,
        service=service or "",
        home=Path(config["home"]) if config.get("home") else None,
        timeout=timeout,
    )
    return [
        _row(model_reference(config, name, model.id), name, model)
        for model in listed
        if model.id not in seen
    ]


def _row(reference: str, name: str, model: ModelInfo) -> dict:
    """One listing row for ``model`` of server ``name``."""
    return {
        "reference": reference,
        "provider": name,
        "model": model.id,
        "source": "server",
        **({"context_window": model.context_window} if model.context_window else {}),
        **({"tools": model.tools} if model.tools is not None else {}),
        **({"loaded": True} if model.loaded else {}),
        **({"loading": True} if model.loading else {}),
        **({"cpu_share": model.cpu_share} if model.cpu_share else {}),
    }


async def list_configured_models(
    config: dict,
    environ: Mapping[str, str] | None = None,
    *,
    transport: httpx.AsyncBaseTransport | None = None,
) -> list[dict]:
    """Declared models plus what each configured server lists, one row per model.

    Each row has ``reference``, ``provider``, ``model``, ``source`` (``declared``
    or ``server``), and ``context_window``/``tools`` where known. A server that
    cannot be read gives one row with ``error``.
    """
    sources = [source for source in model_sources(config, environ) if source.kind == "configured"]
    listed = await asyncio.gather(
        *(source_models(config, source, environ, transport=transport) for source in sources),
        return_exceptions=True,
    )
    rows = []
    for source, served in zip(sources, listed, strict=True):
        rows.extend(declared_models(config, source.name))
        if isinstance(served, GearFifthError):
            rows.append({"provider": source.name, "error": served.message})
        elif isinstance(served, BaseException):
            raise served
        else:
            rows.extend(served)
    return rows


@dataclass(frozen=True)
class ModelSource:
    """One place whose models can be used now.

    ``kind`` is "configured" for a server the configuration declares or selects,
    "connected" for a hosted service whose key variable is set or whose key is
    saved, "found" for a model server running on this computer that is not set
    up yet, and "session" for a server the session used, as its command line gave
    it, that the configuration does not declare (``session_source``). ``name`` is
    what ``NAME/MODEL`` names it by; a source that is not configured is declared
    for the session (``declare_source``) when one of its models is chosen.
    ``server`` is None for a configured server whose address does not resolve.
    ``table`` is the declaration that reaches a "session" source as it was used.
    """

    name: str
    kind: str
    server: Server | None
    table: dict | None = None


def session_source(config: dict) -> ModelSource | None:
    """The server in use as a source of its own, when the configuration does not
    declare it: as the command line or the environment gave it, with its address,
    its API and its key variable, so that a switch away and back reaches it again.
    None for a declared server, which stays listed anyway."""
    name = config["model"]["provider"]
    if name in config.get("providers", {}) or not config["model"]["model"].strip():
        return None
    try:
        connection = resolve_connection(config)
        server = _server_for(config, name)
    except GearFifthError:
        return None
    if connection.endpoint is None or not PROVIDER_NAME.fullmatch(name) or name == "scripted":
        return None
    table = {"api": connection.api, "endpoint": connection.endpoint}
    if server.preset:
        table["preset"] = server.preset
    if connection.key_variable:
        table["api_key_env"] = connection.key_variable
    return ModelSource(name, "session", server, table)


def model_sources(config: dict, environ: Mapping[str, str] | None = None) -> list[ModelSource]:
    """The configured servers, the one in use first, then the hosted services with a key.

    Reads which keys are saved; contacts no server.
    """
    environ = os.environ if environ is None else environ
    servers = configured_servers(config)
    names = configured_names(config)
    current = config["model"]["provider"]
    names.sort(key=lambda name: name != current)
    sources = [ModelSource(name, "configured", servers.get(name)) for name in names]
    known = {server.endpoint for server in servers.values()}
    home = Path(config["home"]) if config.get("home") else None
    for server in hosted_services(environ, home):
        if (server.key_set or server.key_saved) and server.preset not in servers:
            if server.endpoint not in known:
                sources.append(ModelSource(server.preset, "connected", server))
    return sources


async def found_sources(
    config: dict,
    known: list[ModelSource],
    candidates: list[tuple[str, str]] | None = None,
    *,
    transport: httpx.AsyncBaseTransport | None = None,
    running: list[Server] | None = None,
) -> list[ModelSource]:
    """The model servers running on this computer that no source in ``known`` reaches.

    ``running`` is what ``find_local_servers`` found already; without it, this asks.
    """
    endpoints = {source.server.endpoint for source in known if source.server is not None}
    taken = {*config.get("providers", {}), *(source.name for source in known)}
    found = []
    if running is None:
        running = await find_local_servers(candidates, transport=transport)
    for server in running:
        if server.endpoint in endpoints:
            continue
        base = server.preset or "local"
        name, number = base, 2
        while name in taken:
            name, number = f"{base}-{number}", number + 1
        taken.add(name)
        found.append(ModelSource(name, "found", server))
    return found


async def source_models(
    config: dict,
    source: ModelSource,
    environ: Mapping[str, str] | None = None,
    *,
    transport: httpx.AsyncBaseTransport | None = None,
    seconds: float = LIST_SECONDS,
) -> list[dict]:
    """What ``source`` lists, as listing rows; a configured server's own declared
    models are left out, as ``served_models`` does.

    Raises ``GearFifthError`` when the source cannot be read or does not answer
    within ``seconds``.
    """

    async def listing() -> list[dict]:
        if source.kind == "configured":
            return await served_models(
                config, source.name, environ, transport=transport, timeout=seconds
            )
        home = Path(config["home"]) if config.get("home") else None
        listed = await list_models(
            source.server, environ, transport=transport, timeout=seconds, home=home
        )
        return [_row(f"{source.name}/{model.id}", source.name, model) for model in listed]

    try:
        return await asyncio.wait_for(listing(), seconds)
    except TimeoutError:
        raise GearFifthError(
            "provider_network", f"did not answer within {seconds:g} seconds"
        ) from None


def declare_source(config: dict, source: ModelSource) -> None:
    """Declare ``source`` in ``config`` for this session only, so that ``NAME/MODEL``
    selects it; nothing is written to a file. A configured source is left as it is."""
    from .providers.registry import validate_providers

    if source.kind == "configured" or source.server is None:
        return
    providers = config.setdefault("providers", {})
    if source.table is not None:
        providers[source.name] = validate_providers({source.name: source.table})[source.name]
        return
    table = {"preset": source.server.preset} if source.server.preset else {}
    preset = PRESETS.get(source.server.preset or "")
    if preset is None or check_base_url(preset.endpoint) != source.server.endpoint:
        table["endpoint"] = source.server.endpoint
    providers[source.name] = validate_providers({source.name: table})[source.name]


def choose_session_model(config: dict, text: str) -> dict:
    """The configuration a session would use after switching to ``text``.

    ``text`` is a ``provider/model`` reference or a model ID on the current
    provider. Model roles are cleared, as on any provider change. Nothing is
    read from the environment and no server is contacted.
    """
    if not isinstance(text, str) or not text.strip() or any(ord(c) < 32 for c in text):
        raise invalid("name a model, for example PROVIDER/MODEL")
    chosen = copy.deepcopy(config)
    choose_model(chosen, text.strip())
    finish_selection(chosen)
    chosen["model_roles"] = {}
    resolve_connection(chosen)
    return chosen


def first_start_text() -> str:
    """The message for a start without a model where no question can be asked."""
    from .providers import no_model_message

    return no_model_message()


# ------------------------------------------------------------ the /model list


def context_words(tokens: int) -> str:
    """A context window in a few characters: 32768 is "32K context"."""
    if tokens >= 1024 and tokens % 1024 == 0:
        return f"{tokens // 1024}K context"
    if tokens >= 1000:
        return f"{round(tokens / 1000)}K context"
    return f"{tokens} tokens of context"


ROLE_ORDER = ("planner", "editor", "subagent", "team", "reviewer")
ROLES_HEADING = "Roles · choosing a model ends them for this session"


@dataclass
class ModelMemory:
    """What a session's model lists keep between openings: the numbers of the last
    plain list (``choices``), the source of each model name listed (``sources``),
    each source's last list (``lists``), the servers found running here
    (``found``, ``searched``), and the servers this session used that the
    configuration does not declare, with the models used on them
    (``session_sources``), and the models listed while their server did not run
    (``not_running``)."""

    choices: dict[str, str] = field(default_factory=dict)
    sources: dict[str, ModelSource] = field(default_factory=dict)
    lists: dict[str, list[dict]] = field(default_factory=dict)
    found: list[ModelSource] = field(default_factory=list)
    searched: bool = False
    session_sources: dict[str, tuple[ModelSource, set[str]]] = field(default_factory=dict)
    # The models last listed from Ollama's folder while it did not run; choosing
    # one starts it (``start_ollama``).
    not_running: set[str] = field(default_factory=set)


def stopped_ollama_source(config: dict, sources: list[ModelSource]) -> ModelSource:
    """The source for Ollama's downloaded models while it does not run: the one in
    ``sources`` that reaches its default address, or a new "stopped" source."""
    endpoint = ollama_endpoint()
    for source in sources:
        server = source.server
        if server is not None and server.preset == "ollama" and source.kind != "found":
            if same_address(server.endpoint, endpoint):
                return source
    taken = {*config.get("providers", {}), *(source.name for source in sources)}
    name, number = "ollama", 2
    while name in taken:
        name, number = f"ollama-{number}", number + 1
    return ModelSource(name, "stopped", Server("ollama", PRESETS["ollama"].label, endpoint, True))


def downloaded_rows(config: dict, source: ModelSource, models: list[str]) -> list[dict]:
    """Listing rows for Ollama's downloaded ``models``, each marked ``not_running``."""
    return [
        {
            "reference": model_reference(config, source.name, model)
            if source.kind == "configured"
            else f"{source.name}/{model}",
            "provider": source.name,
            "model": model,
            "source": "downloaded",
            "not_running": True,
        }
        for model in models
    ]


class ModelMenu:
    """What the ``/model`` list shows, collected for any frontend.

    It opens at once with the rows known without asking (``base``: the models the
    configuration declares, the one in use) and each source's last list from
    ``memory``, then asks every source side by side (``source_models``), looks for
    model servers running on this computer (``find_local_servers``,
    ``found_sources``) and, while it stays open, looks again every
    ``watch_seconds`` for the runtimes installed here that did not answer, so that
    one that starts appears by itself. ``state()`` is the whole list as plain data;
    ``on_change`` is called and ``changed`` set after each change. ``stop()``
    cancels every request; ``entries()`` gives the ``(source, row)`` pairs listed,
    for a later ``/model NAME``.

    The full-screen terminal draws it as its picker, and the line protocol's
    ``models`` method sends it to a client, so both show the same list.
    """

    def __init__(
        self,
        config: dict,
        sources: list[ModelSource],
        base: dict[str, list[dict]],
        memory: ModelMemory,
        *,
        environ: Mapping[str, str] | None = None,
        answered: object = None,
        watch_seconds: float = 2.0,
        on_change: object = None,
    ):
        from .providers.registry import describe_selection

        self.config = config
        self.sources = list(sources)
        self.memory = memory
        self.environ = environ
        self.answered = answered or (lambda: False)
        self.watch_seconds = watch_seconds
        self.on_change = on_change
        self.changed = asyncio.Event()
        current = describe_selection(config)
        self.provider, self.model = current.get("provider"), current.get("model")
        self.in_use_name = f"{self.provider}/{self.model}" if self.provider else "the current model"
        self.base = {source.name: list(base.get(source.name, [])) for source in self.sources}
        self.served = {
            source.name: list(memory.lists.get(source.name, [])) for source in self.sources
        }
        self.cached = {source.name for source in self.sources if source.name in memory.lists}
        self.in_use: str | None = None
        if self.provider is not None:
            self.in_use = next(
                (
                    row["reference"]
                    for row in self.base.get(self.provider, [])
                    if row["model"] == self.model
                ),
                None,
            )
            if self.in_use is None:
                # The model in use is listed first on its server until the server answers.
                self.in_use = model_reference(config, self.provider, self.model)
                self.base.setdefault(self.provider, []).insert(
                    0, {"reference": self.in_use, "provider": self.provider, "model": self.model}
                )
        self.roles = []
        roles = config.get("model_roles", {})
        # Where each role's requests go, resolved as the session resolves them.
        reach = role_servers(config)["roles"] if roles else {}
        for role in sorted(roles, key=lambda role: ([*ROLE_ORDER, role]).index(role)):
            settings = roles[role]
            found = reach.get(role, {})
            self.roles.append(
                {
                    "role": role,
                    "model": str(settings.get("model", "")),
                    "effort": str(settings.get("effort") or ""),
                    "where": f"{found['server']} at {found['endpoint']}"
                    if found.get("server")
                    else str(found.get("problem") or ""),
                }
            )
        self.rows: dict[str, list[dict]] = {}
        self.pending = {source.name for source in self.sources}
        self.failures: dict[str, str] = {}
        self.listed = {name: len(self.served[name]) for name in self.cached}
        self.loading: set[str] = set()
        self.unlisted: set[str] = set()
        self.searching = True
        # The presets of the servers that answered the search, for find_installed.
        self.answered_presets: set[str] = set()
        # The runtimes installed here that answer nowhere, as gearfifth models says.
        self.missing: list[Installed] = []
        self.pinned: list[tuple[str, str]] = []
        # The sources whose rows are the models Ollama downloaded here, read from its
        # folder while it does not run (``downloaded_ollama_models``); read once.
        self.stopped: set[str] = set()
        self.downloaded: list[str] | None = None
        self.status: list[dict] = []
        self.filling = True
        self.tasks: list[asyncio.Task] = []
        self.refresh()

    # ------------------------------------------------------------ the list

    def role_lines(self) -> list[str]:
        """The roles as the terminal lists them under the models, each with the server
        and address its requests go to, or why they cannot go anywhere."""
        return [
            f"{entry['role'].ljust(9)} {entry['model']}"
            + (f" · effort {entry['effort']}" if entry["effort"] else "")
            + (f" · {entry['where']}" if entry["where"] else "")
            for entry in self.roles
        ]

    def merged(self, name: str) -> list[dict]:
        """The rows known without asking, with what the server says about them, then
        the other models it lists."""
        result = [dict(row) for row in self.base.get(name, [])]
        by_model = {row["model"]: row for row in result}
        for row in self.served.get(name, []):
            if row["model"] in by_model:
                known = by_model[row["model"]]
                known.update({**row, "reference": known["reference"]})
            else:
                by_model[row["model"]] = row
                result.append(row)
        return result

    def empty(self, source: ModelSource) -> str:
        """A running server's own line when it lists no models yet, else ""."""
        server = source.server
        if server is None or not server.local or self.listed.get(source.name) != 0:
            return ""
        if source.name in self.failures or source.name in self.loading:
            return ""
        if self.rows.get(source.name):
            return ""
        return empty_server_hint(server.preset)

    def _running(self) -> set[str]:
        running = set(self.answered_presets)
        for source in self.sources:
            if source.kind == "configured" and source.server is not None:
                if source.name not in self.failures:
                    running.add(source.server.preset)
        return running

    def installed(self) -> None:
        try:
            self.missing[:] = find_installed(self._running())
        except OSError:
            self.missing[:] = []
        hints = []
        for source in self.sources:
            line = self.empty(source)
            hints.append((line, empty_server_command(source.server.preset) if line else ""))
        startable = {"ollama"} if self.stopped else set()
        self.pinned = more_models_entries(self.missing, hints, startable)

    def _ollama_stopped(self) -> bool:
        """List the models Ollama downloaded here while it is installed and does not
        answer, each marked as not running, in the group that reaches its default
        address, or in a group of its own; True when the list changed."""
        try:
            missing = any(item.preset == "ollama" for item in find_installed(self._running()))
        except OSError:
            missing = False
        endpoint = ollama_endpoint()
        reaching = [
            source
            for source in self.sources
            if source.server is not None
            and source.server.preset == "ollama"
            and same_address(source.server.endpoint, endpoint)
        ]
        if not missing or not ollama_startable(self.environ):
            if not self.stopped:
                return False
            for source in reaching:
                if source.name in self.stopped and source.kind == "configured":
                    self.served[source.name] = []
                    self.pending.add(source.name)
                    self.tasks.append(asyncio.create_task(self.fetch(source)))
            self.sources = [source for source in self.sources if source.kind != "stopped"]
            self.stopped.clear()
            return True
        if self.stopped:
            return False
        if self.downloaded is None:
            self.downloaded = downloaded_ollama_models(self.environ) or []
        if not self.downloaded:
            return False
        source = stopped_ollama_source(self.config, self.sources)
        if source not in self.sources:
            self.sources.append(source)
            self.base[source.name] = []
        self.served[source.name] = downloaded_rows(self.config, source, self.downloaded)
        self.stopped.add(source.name)
        return True

    def heading(self, source: ModelSource) -> str:
        server = source.server
        if server is None:
            return source.name
        if source.kind == "connected":
            return f"{source.name} · {server_label(server)}"
        where = f"{source.name} · {server.label} at {server.endpoint}"
        if source.kind == "stopped":
            return where + " · installed here, not running"
        return where + (" · running here, not set up yet" if source.kind == "found" else "")

    def source_state(self, source: ModelSource) -> tuple[str, str, str]:
        """``(state, tone, line)`` of one source, as the status lines say it."""
        name = source.name
        if name in self.stopped:
            return "stopped", "muted", ""  # the pinned line says choosing one starts it
        if name in self.pending and name not in self.cached:
            return "asking", "muted", f"Asking {name} for its models…"
        if name in self.unlisted:
            return (
                "unlisted",
                "muted",
                f"{name} does not give a list of its models; the model in use works.",
            )
        if name in self.loading:
            return (
                "loading",
                "muted",
                f"{name} is still loading its model; /model lists it when ready.",
            )
        if name in self.failures:
            return "failed", "warning", f"{name}: {self.failures[name]}"
        if self.listed.get(name) == 1 and len(self.rows.get(name, [])) == 1:
            return "listed", "muted", f"{name} offers only this model."
        if self.listed.get(name) == 0 and self.rows.get(name):
            return "listed", "muted", f"{name} lists no other models."
        if self.empty(source):
            return "empty", "", ""  # its own line is pinned
        return ("asking" if name in self.pending else "listed"), "", ""

    def refresh(self) -> None:
        if not self.searching:
            self._ollama_stopped()
        self.rows = {source.name: self.merged(source.name) for source in self.sources}
        status = []
        for source in self.sources:
            _state, tone, line = self.source_state(source)
            if line:
                status.append({"tone": tone, "text": line, "source": source.name})
        if self.searching and not self.memory.searched:
            status.append(
                {
                    "tone": "muted",
                    "text": "Looking for model servers running on this computer…",
                    "source": "",
                }
            )
        elif not self.searching:
            self.installed()
        self.status = status
        # Until every list is in, Enter on a name no row has yet waits for them.
        self.filling = bool(self.pending - self.cached) or (
            self.searching and not self.memory.searched
        )
        self.changed.set()
        if self.on_change is not None:
            self.on_change(self)

    def state(self) -> dict:
        """The whole list as plain data: the sources with their rows and state, the
        status lines, the pinned lines with their commands, the roles."""
        single = len([source for source in self.sources if self.rows.get(source.name)]) <= 1
        groups = []
        for source in self.sources:
            server = source.server
            state, tone, line = self.source_state(source)
            rows = []
            for row in self.rows.get(source.name, []):
                memory = memory_state(
                    bool(row.get("loaded")), bool(row.get("loading")), row.get("cpu_share")
                )
                details = []
                if single and server is not None:
                    details.append(server.label)
                if row.get("context_window"):
                    details.append(context_words(row["context_window"]))
                if memory:
                    details.append(memory)
                if row.get("tools") is False:
                    details.append("chat only")
                if row.get("not_running"):
                    details.append("not running")
                in_use = row["reference"] == self.in_use
                if in_use:
                    details.append("in use")
                rows.append(
                    {
                        "reference": row["reference"],
                        "model": row["model"],
                        "details": details,
                        "context_window": row.get("context_window"),
                        "memory": memory,
                        "loaded": bool(row.get("loaded")),
                        "loading": bool(row.get("loading")),
                        "cpu_share": row.get("cpu_share"),
                        "chat_only": row.get("tools") is False,
                        "not_running": bool(row.get("not_running")),
                        "in_use": in_use,
                    }
                )
            groups.append(
                {
                    "name": source.name,
                    "heading": self.heading(source),
                    "kind": source.kind,
                    "label": server.label if server is not None else source.name,
                    "address": server.endpoint if server is not None and server.local else "",
                    "state": state,
                    "tone": tone,
                    "line": line,
                    "rows": rows,
                }
            )
        return {
            "current": self.in_use,
            "in_use_name": self.in_use_name,
            "groups": groups,
            "status": [dict(line) for line in self.status],
            "pinned": [{"text": text, "command": command} for text, command in self.pinned],
            "roles": [dict(entry) for entry in self.roles],
            "roles_heading": ROLES_HEADING if self.roles else "",
            "searching": self.searching and not self.memory.searched,
            "filling": self.filling,
        }

    def entries(self) -> list[tuple[ModelSource, dict]]:
        """Every ``(source, row)`` listed, in order."""
        return [(source, row) for source in self.sources for row in self.rows.get(source.name, [])]

    # ------------------------------------------------------------ asking

    async def fetch(self, source: ModelSource) -> None:
        name = source.name
        try:
            answer = await source_models(self.config, source, self.environ)
        except GearFifthError as error:
            if error.code == "model_loading":
                self.loading.add(name)  # It answers, and lists its models once loaded.
            elif error.code == "provider_auth" and name == self.provider and self.answered():
                # The key works for chat in this session: the server keeps its list.
                self.unlisted.add(name)
            else:
                self.failures[name] = error.message
            # Asked again at the next opening; the rows shown now stay.
            self.memory.lists.pop(name, None)
            answer = None
        except Exception as error:
            # Any other failure is still one line, never a list stuck on asking.
            self.failures[name] = f"could not list models ({type(error).__name__})"
            self.memory.lists.pop(name, None)
            answer = None
        finally:
            self.pending.discard(name)
        if answer is not None:
            self.served[name] = self.memory.lists[name] = answer
            self.listed[name] = len(answer)
            self.failures.pop(name, None)
        elif name not in self.cached:
            self.listed[name] = 0
        self.cached.discard(name)
        self.refresh()

    def _listed_sources(self) -> list[ModelSource]:
        """The sources asked for their lists: all but a group of models read from disk."""
        return [source for source in self.sources if source.kind != "stopped"]

    def _add_found(self, found: list[ModelSource]) -> None:
        for source in found:
            self.sources.append(source)
            self.base[source.name], self.served[source.name] = [], []
            self.pending.add(source.name)
            self.tasks.append(asyncio.create_task(self.fetch(source)))

    async def search(self) -> None:
        try:
            local = await find_local_servers()
        except Exception:
            local = None  # The search adds what it finds; finding nothing says nothing.
        found = []
        if local is not None:
            self.answered_presets.update(server.preset for server in local)
            running = {server.endpoint for server in local}
            # A server found before that stopped leaves the list.
            for source in [source for source in self.sources if source.kind == "found"]:
                if source.server.endpoint not in running:
                    self.sources.remove(source)
                    self.pending.discard(source.name)
            try:
                found = await found_sources(self.config, self._listed_sources(), running=local)
            except Exception:
                found = []
        self.searching = False
        self.memory.searched = self.memory.searched or local is not None
        self._add_found(found)
        if local is not None:
            self.memory.found = [source for source in self.sources if source.kind == "found"]
        self.refresh()

    async def watch(self) -> None:
        """Look again for the runtimes named in the pinned lines, every few seconds,
        and list one that starts answering; only their loopback addresses."""
        while True:
            await asyncio.sleep(self.watch_seconds)
            if self.searching or not self.missing:
                continue
            presets = {item.preset for item in self.missing}
            candidates = [pair for pair in default_local_candidates() if pair[0] in presets]
            try:
                local = await find_local_servers(candidates)
                found = await found_sources(self.config, self._listed_sources(), running=local)
            except Exception:
                continue
            if not local:
                continue
            self.answered_presets.update(server.preset for server in local)
            self._add_found(found)
            self.memory.found = [source for source in self.sources if source.kind == "found"]
            self.refresh()

    def start(self, *, watch: bool = True) -> None:
        """Ask every source, search this computer, and watch while open."""
        self.tasks = [asyncio.create_task(self.fetch(source)) for source in self.sources]
        self.tasks.append(asyncio.create_task(self.search()))
        if watch:
            self.tasks.append(asyncio.create_task(self.watch()))

    def settled(self) -> bool:
        """Every source answered and the search is over."""
        return not self.pending and not self.searching

    async def stop(self) -> None:
        """Stop every request; what was listed stays."""
        while self.tasks:
            running = list(self.tasks)
            self.tasks.clear()
            for task in running:
                task.cancel()
            await asyncio.gather(*running, return_exceptions=True)
