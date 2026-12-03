"""``gearfifth connect`` and ``/connect``: connect a provider, with its key when it needs one.

One flow serves three places: the shell command, the session command and the
first start. Its steps:

1. Choose a provider: the hosted services Gear Fifth knows, the most used first,
   then "A model on this computer" and "Another address". A service whose
   key is saved or whose key variable is set is marked as connected. "A model on
   this computer" lists the model servers running here and suggests the first;
   when none answers, it names the runtimes installed here with their start lines
   and offers to look again. "Another address" takes an address, or the
   name of a runtime such as ollama for its usual address.
2. Paste the key. It is never shown, echoed, kept in a draft or written to the
   input history; surrounding whitespace is dropped, and an empty answer stops.
   A service whose key variable is set uses that key and nothing is asked; one
   with a saved key asks whether to use it or paste a new one.
3. Check it with one request for the service's model list. A refused key is said
   in one line and asked for again; when the service cannot be reached, that is
   said, with an offer to save the key without the check.
4. Choose a model from that list; typing narrows it.
5. Save the key (``credentials.save_key``) and the choice
   (``model_setup.save_choice``), so the next start needs nothing. Other settings
   stay as they are, and no key is written to the configuration.

Nothing is saved before a model is chosen, so stopping at any step changes
nothing. Before any question, the flow checks that the configuration can be
saved (``Flow.check_saving``). Before the key is asked, the flow checks with the key lookup of the next
start (``registry.saved_key_service``) that a key saved for the service would be
sent at all; when the configuration or a set key variable is in the way, it says
so and asks for nothing. ``Lines`` asks in the shell, one answer per line, with the
key read while the terminal does not echo. ``Screen`` asks in the full-screen
session with the lists of ``terminal_picker`` and its masked ``Field``, and keeps
one of them open while a request runs, so that no key press reaches the composer
meanwhile.

A key is never taken from a command line: words after the service's name are
refused before anything runs (``connect_refusal``, ``session_refusal``), and such
a line is never kept in the input history or shown again (``private_line``).
"""

from __future__ import annotations

import asyncio
import dataclasses
import os
import select
import shutil
import sys
import textwrap
import tomllib
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

import httpx

from . import credentials
from .model_setup import (
    ModelInfo,
    Server,
    _read_existing,
    empty_server_hint,
    find_installed,
    find_local_servers,
    list_models,
    model_question,
    plan_choice,
    role_words,
    roles_on_another_server,
    save_choice,
    server_from_value,
)
from .presentation import sanitize
from .protocol import GearFifthError
from .providers.common import check_base_url
from .providers.presets import PRESETS, Preset
from .providers.registry import (
    PROVIDER_NAME,
    closest_name,
    credential_header,
    header_text,
    resolve_connection,
    saved_key_service,
)
from .terminal_picker import Choice, Field, Picker

# Hosted services, the most used first; a hosted preset not named here follows them.
HOSTED_ORDER = (
    "anthropic",
    "openai",
    "openrouter",
    "groq",
    "deepseek",
    "together",
    "fireworks",
    "huggingface",
)
# The values of the two rows after the hosted services; no server name starts with ":".
ON_THIS_COMPUTER = ":local"
OTHER_ADDRESS = ":address"
# The row that asks this computer's model servers again, when none answered.
LOOK_AGAIN = ":again"
# The name the pasted key goes by in the one-entry mapping given to list_models.
# It names no environment variable: the key is never put in the environment.
KEY_SLOT = "GEARFIFTH_PASTED_KEY"
MAX_KEY = 4096
MAX_MODEL_NAME = 256
CHECK_SECONDS = 10.0
# Rows of a list the shell prints at once; typing part of a name narrows it.
SHOWN = 20
# What /connect answers where it cannot open its lists.
PLAIN_LINE = (
    "/connect needs the full-screen terminal. To connect a provider, run gearfifth "
    "connect in a terminal."
)
BUSY_LINE = "/connect cannot be used now: a task is running; use it when the task ends."
# What a stopped first start says, in one line: the lead above it named the ways.
FIRST_START_STOPPED = "Stopped; nothing was saved. Run gearfifth connect when you are ready."
FIRST_START_LEAD = [
    "No model is set yet. Connect one, and Gear Fifth keeps it for every start:",
    "a hosted service with its key, a model on this computer, or another address.",
]

Ask = Callable[[str], Awaitable[str | None]]
Say = Callable[[str], None]


def invalid(message: str) -> GearFifthError:
    return GearFifthError("invalid_arguments", message)


def _plain(text: str) -> str:
    return sanitize(str(text), exact=True).replace("\n", " ")


def _loopback(endpoint: str) -> bool:
    return (urlsplit(endpoint).hostname or "") in ("127.0.0.1", "localhost", "::1")


def shown_path(path: Path, home: Path) -> str:
    try:
        return "~/" + str(Path(path).relative_to(home))
    except ValueError:
        return str(path)


# ------------------------------------------------------ words that may be a key


def key_shaped(word: str) -> bool:
    """Whether ``word`` may be a key: one run of twenty characters or more with both
    letters and digits, as keys are and names and words of a task rarely are."""
    return (
        len(word) >= 20
        and not any(char.isspace() for char in word)
        and any(char.isalpha() for char in word)
        and any(char.isdigit() for char in word)
    )


def plain_name(word: str) -> bool:
    """Whether a word typed where a service's name goes may be shown again: a name
    that is not shaped like a key."""
    return PROVIDER_NAME.fullmatch(word) is not None and not key_shaped(word)


def _declared_names(home: Path | None) -> set[str]:
    """The servers named under [providers] in the user's configuration.

    Read only to tell a service's name from the first word of a task, so a file
    that cannot be read or parsed names none; the start reports its problems.
    """
    try:
        path = Path(home or Path.home()) / ".gearfifth" / "config.toml"
        providers = tomllib.loads(path.read_text(encoding="utf-8")).get("providers", {})
    except (OSError, ValueError, RuntimeError):
        return set()
    return set(providers) if isinstance(providers, dict) else set()


def connect_refusal(words: list[str], home: Path | None = None) -> str | None:
    """The line that refuses the words after ``gearfifth connect``, or None.

    Several words are refused when the first names a service (a hosted one Gear
    Fifth knows, or a server declared under [providers]) or any of them is shaped
    like a key: run as a task, they would be sent to the model in use and kept in
    the session. One word is a service's name, which the command looks up, and
    other words are a task that starts with connect. The line never repeats a word
    that may be a key.
    """
    parts = [part for word in words for part in word.split()]
    if len(parts) < 2:
        return None
    first = parts[0]
    hosted = first in PRESETS and not PRESETS[first].local
    named = hosted or (
        PROVIDER_NAME.fullmatch(first) is not None and first in _declared_names(home)
    )
    if not named and not any(key_shaped(part) for part in parts):
        return None
    command = f"gearfifth connect {first}" if named and plain_name(first) else "gearfifth connect"
    return (
        f"A key is never given on the command line: run {command}, and it asks for the key; "
        "to send a task that starts with connect, put it after --"
    )


def session_refusal(text: str) -> str | None:
    """The line that refuses a sent ``/connect`` line with more than a service's name.

    /connect takes at most one word, so more words, or a second line, may be a key:
    such a line is refused before it runs (a line of several lines would otherwise
    be sent as a task) and is never kept or shown again. None for any other line.
    """
    words = text.split()
    if words[:1] != ["/connect"] or len(words) < 3 and "\n" not in text.strip():
        return None
    command = f"/connect {words[1]}" if len(words) > 1 and plain_name(words[1]) else "/connect"
    return f"A key is never given after /connect: type {command}, and it asks for the key."


def private_line(text: str) -> bool:
    """Whether a sent line is a ``/connect`` line that may hold a key: refused by
    ``session_refusal``, or one word that is not a plain name. It is never written
    to the input history or shown in the conversation."""
    words = text.split()
    if words[:1] != ["/connect"]:
        return False
    return session_refusal(text) is not None or len(words) == 2 and not plain_name(words[1])


def shown_line(text: str) -> str:
    """A sent line as the conversation shows it: a ``private_line`` without its words."""
    return "/connect …" if private_line(text) else text


# ------------------------------------------------------------------ services


@dataclass(frozen=True)
class Service:
    """A service to connect: its name in Gear Fifth, its display name, where its
    model list is asked, and how it is connected now (a key variable by name only)."""

    name: str
    label: str
    server: Server
    saved: bool = False
    variable: str | None = None  # its key variable, when that is set
    # Whether the requests go to the address its preset documents.
    own_address: bool = True

    @property
    def connected(self) -> bool:
        return self.saved or self.variable is not None

    def how(self) -> str:
        ways = (["saved key"] if self.saved else []) + ([self.variable] if self.variable else [])
        return " and ".join(ways)


def _declared(preset: Preset, providers: Mapping) -> tuple[str, dict | None]:
    """The server that serves ``preset`` here: one named after it, else one at its address."""
    if preset.name in providers:
        return preset.name, providers[preset.name]
    address = check_base_url(preset.endpoint)
    for name, declaration in providers.items():
        if declaration.get("preset") == preset.name and declaration.get("endpoint") == address:
            return name, declaration
    return preset.name, None


def _service(
    name: str,
    label: str,
    declaration: dict | None,
    preset: Preset | None,
    environ: Mapping[str, str],
    saved: set[str],
) -> Service:
    if declaration is not None:
        endpoint, variable = declaration["endpoint"], declaration.get("api_key_env")
        kind = declaration.get("preset")
        if kind is None and declaration.get("api") == "anthropic":
            kind = "anthropic"  # list_models asks such a server as it asks Anthropic
    else:
        endpoint, variable, kind = check_base_url(preset.endpoint), preset.key_env, preset.name
    own = preset is not None and endpoint == check_base_url(preset.endpoint)
    is_set = bool(variable and environ.get(variable, "").strip())
    return Service(
        name,
        label,
        Server(kind, label, endpoint, _loopback(endpoint), variable),
        name in saved,
        variable if is_set else None,
        own,
    )


def _hosted() -> list[str]:
    names = [name for name in HOSTED_ORDER if name in PRESETS and not PRESETS[name].local]
    return names + [n for n, p in PRESETS.items() if not p.local and n not in names]


def services(
    config: dict, environ: Mapping[str, str] | None = None, home: Path | None = None
) -> list[Service]:
    """The hosted services, in the order the list shows them.

    A service declared under ``[providers]`` (by its name, or a server of its
    preset at its address) is asked at the declared address, under that name.
    """
    environ = os.environ if environ is None else environ
    providers = config.get("providers", {})
    saved = set(credentials.saved_services(home))
    rows = []
    for preset_name in _hosted():
        preset = PRESETS[preset_name]
        name, declaration = _declared(preset, providers)
        rows.append(_service(name, preset.label, declaration, preset, environ, saved))
    return rows


def find_service(
    name: str, config: dict, environ: Mapping[str, str] | None = None, home: Path | None = None
) -> Service:
    """The service ``name`` names: a hosted service, or a server declared under [providers]."""
    environ = os.environ if environ is None else environ
    rows = services(config, environ, home)
    for row in rows:
        if row.name == name:
            return row
    for row in rows:
        if row.server.preset == name:
            return row
    declaration = config.get("providers", {}).get(name)
    if declaration is not None:
        preset = PRESETS.get(declaration.get("preset") or "")
        saved = set(credentials.saved_services(home))
        return _service(name, name, declaration, preset, environ, saved)
    preset = PRESETS.get(name)
    if preset is not None and preset.local:
        raise invalid(
            f"{preset.label} runs on this computer and needs no key: run gearfifth connect "
            'and choose "A model on this computer"'
        )
    if not plain_name(name):
        # It may be a key typed in place of the name: it is not repeated.
        raise invalid(
            "No provider has that name, and a key is never typed after connect: connect asks "
            "for the key once the provider is chosen; gearfifth connect --list names the "
            "providers"
        )
    known = [*(row.name for row in rows), *config.get("providers", {})]
    close = closest_name(name, known)
    raise invalid(
        f'Unknown provider "{_plain(name)}"'
        + (f' (did you mean "{close}"?)' if close else "")
        + "; gearfifth connect --list names the providers"
    )


# --------------------------------------------------------------- the key check


@dataclass(frozen=True)
class Check:
    """What one model-list request said about a key."""

    accepted: bool
    models: list[ModelInfo] = field(default_factory=list)
    problem: str = ""  # one line when the key was refused or could not be checked
    refused: bool = False


def key_problem(key: str) -> str | None:
    """Why ``key`` (without surrounding whitespace) cannot be a key, or None."""
    if len(key) > MAX_KEY:
        return f"That is longer than a key ({MAX_KEY} characters at most); paste the key alone."
    if not header_text(key) or any(char.isspace() for char in key):
        return "A key is one word of letters, digits and signs; paste the key alone."
    return None


async def check_key(
    service: Service,
    key: str,
    *,
    transport: httpx.AsyncBaseTransport | None = None,
    timeout: float = CHECK_SECONDS,
) -> Check:
    """Ask ``service`` for its model list with ``key``: one request, nothing saved."""
    server = dataclasses.replace(service.server, key_env=KEY_SLOT)
    try:
        models = await list_models(server, {KEY_SLOT: key}, transport=transport, timeout=timeout)
    except GearFifthError as error:
        if error.code == "provider_auth":
            return Check(False, problem=f"{service.label} did not accept this key.", refused=True)
        return Check(False, problem=f"Could not check the key: {_plain(error.message)}.")
    if not models:
        return Check(
            False, problem=f"{service.label} sent no model list, so the key could not be checked."
        )
    return Check(True, models)


def model_problem(name: str) -> str | None:
    if len(name) > MAX_MODEL_NAME or any(ord(char) < 32 or ord(char) == 127 for char in name):
        return f"A model name is one line of up to {MAX_MODEL_NAME} characters."
    return None


def model_choices(models: list[ModelInfo]) -> tuple[list[Choice], str | None]:
    """One row per model, and the one to suggest: loaded, else known to make tool calls."""
    rows = []
    for model in models:
        details = []
        if model.context_window:
            details.append(f"{model.context_window} tokens")
        if model.loaded:
            details.append("loaded")
        if model.tools is False:
            details.append("chat only")
        rows.append(Choice(model.id, model.id, tuple(details)))
    return rows, model_question(models).default


# ------------------------------------------------------------------- the steps


@dataclass
class ListStep:
    """One list to choose from, for either way of asking.

    ``notes`` are shown before the rows. ``load``, when given, finds the rows
    while the list is open, saying ``waiting`` meanwhile; it returns the rows, the
    row to suggest and a problem line ("" when none). ``typed`` offers the typed
    text itself when nothing matches, as in ``terminal_picker.Picker``.
    ``word`` names one answer in the shell's prompt; with a ``current`` row,
    Enter there takes it, and otherwise Enter stops.
    """

    title: str
    word: str
    choices: list[Choice] = field(default_factory=list)
    current: str | None = None
    groups: dict[str, str] = field(default_factory=dict)
    typed: str | None = None
    hint: str = "type to narrow the list"
    noun: tuple[str, str] = ("choice", "choices")
    notes: list[str] = field(default_factory=list)
    waiting: str = ""
    load: Callable[[], Awaitable[tuple[list[Choice], str | None, str]]] | None = None


@dataclass
class TextStep:
    """One line to type, such as an address; ``check`` says what is wrong with it, or None."""

    title: str
    prompt: str
    check: Callable[[str], str | None]
    hint: str = ""
    notes: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class Connected:
    """What a finished flow saved; ``variable`` names the key variable it used instead
    of a saved key."""

    service: str
    label: str
    reference: str
    endpoint: str
    key_file: Path | None
    notes: tuple[str, ...] = ()
    variable: str | None = None


def final_lines(
    result: Connected, home: Path, *, extra: str | None = None, unswitched: str | None = None
) -> list[str]:
    """At most three lines: the service and the model, where the key is kept and how
    to remove it, and one note when saving had one."""
    where = "" if result.key_file or result.variable else f" at {result.endpoint}"
    first = f"Connected to {_plain(result.label)}{where}. Model in use: {_plain(result.reference)}"
    if unswitched is not None:
        first = (
            f"Connected to {_plain(result.label)}{where}; {_plain(result.reference)} is saved for "
            f"the next start, but this session could not switch: {_plain(unswitched)}"
        )
    lines = [first]
    if result.key_file is not None:
        lines.append(
            f"The key is kept in {shown_path(result.key_file, home)}; "
            f"gearfifth connect --forget {result.service} removes it."
        )
    elif result.variable is not None:
        lines.append(f"The key comes from {result.variable}; none is saved.")
    notes = [note for note in (extra, *result.notes) if note]
    if notes:
        lines.append(_plain(notes[0]))
    return lines


def _restore_key(name: str, previous: str | None, home: Path) -> None:
    if previous is None:
        credentials.forget_key(name, home)
    else:
        credentials.save_key(name, previous, home)


class Flow:
    """The steps of connecting, asked through ``ui`` (``Lines`` or ``Screen``)."""

    def __init__(
        self,
        ui,
        home: Path,
        config: dict,
        *,
        environ: Mapping[str, str] | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        candidates: list[tuple[str, str]] | None = None,
        timeout: float = CHECK_SECONDS,
        search_path: str | None = None,
    ):
        """``candidates`` and ``transport`` replace the probed addresses in tests, and
        ``search_path`` the PATH where installed runtimes are looked for."""
        self.ui, self.home, self.config = ui, Path(home), config
        self.environ = os.environ if environ is None else environ
        self.transport, self.candidates, self.timeout = transport, candidates, timeout
        self.search_path = search_path

    def check_saving(self) -> None:
        """What the save checks, before any question: a linked, unreadable or damaged
        configuration would waste the answers."""
        from .config import check_user_config

        path = self.home / ".gearfifth" / "config.toml"
        text = _read_existing(path)
        if text.strip():
            check_user_config(text, path)

    async def run(self, service: str | None = None, *, lead: list[str] = ()) -> Connected | None:
        """Connect ``service``, or the one chosen from the list; None when stopped."""
        self.check_saving()
        if service is None:
            value = await self.ui.choose(self.service_step(lead))
            if value is None:
                return None
        else:
            value = service
        if value == ON_THIS_COMPUTER:
            return await self.on_this_computer()
        if value == OTHER_ADDRESS:
            return await self.other_address()
        chosen = find_service(value, self.config, self.environ, self.home)
        if chosen.variable is not None:
            return await self.with_variable(chosen)
        obstacle = self.key_obstacle(chosen)
        if obstacle is None and chosen.saved:
            use = await self.ui.choose(
                ListStep(
                    f"A key is saved for {chosen.label}",
                    "Key",
                    [Choice("saved", "Use the saved key"), Choice("new", "Paste a new key")],
                    current="saved",
                )
            )
            if use is None:
                return None
            if use == "saved":
                return await self.with_saved_key(chosen)
        if obstacle is not None:
            raise invalid(obstacle)
        answer = await self.ui.key(
            chosen,
            lambda key: check_key(chosen, key, transport=self.transport, timeout=self.timeout),
            note=self.other_name(chosen),
        )
        if answer is None:
            return None
        key, models = answer
        model = await self.model(chosen.label, ModelStep.listed(chosen.label, models))
        if model is None:
            return None
        return await self.save(chosen.name, chosen.label, chosen.server, model, key)

    async def with_variable(self, chosen: Service) -> Connected | None:
        """Connect ``chosen`` with the key in its variable, which is set: the model list
        is asked with it, and no key is saved."""
        variable = chosen.variable
        step = ModelStep.loaded(
            self, chosen.server, refused=f"{chosen.label} did not accept the key in {variable}."
        )
        step.notes = [
            f"{variable} is set, so Gear Fifth uses that key and saves none. To save a key "
            f"instead, unset {variable} and connect again."
        ]
        model = await self.model(chosen.label, step)
        if model is None:
            return None
        return await self.save(chosen.name, chosen.label, chosen.server, model, None, variable)

    async def with_saved_key(self, chosen: Service) -> Connected | None:
        """Connect ``chosen`` with the key saved for it; the saved key stays as it is."""
        step = ModelStep.loaded(
            self,
            chosen.server,
            service=chosen.name,
            refused=(
                f"{chosen.label} did not accept the saved key; connect again and choose "
                "Paste a new key."
            ),
        )
        model = await self.model(chosen.label, step)
        if model is None:
            return None
        saved = await self.save(chosen.name, chosen.label, chosen.server, model, None)
        if saved is None:
            return None
        return dataclasses.replace(saved, key_file=credentials.credentials_path(self.home))

    def key_obstacle(self, chosen: Service) -> str | None:
        """What keeps the next start from sending a key saved for ``chosen``, or None.

        The configuration that saving would write is built as ``save`` builds it and
        read back as a start reads it; ``registry.saved_key_service`` then names the
        saved key its connection may send. A service whose key variable is set is
        connected with that variable instead (``with_variable``).
        """
        from .config import check_user_config

        path = self.home / ".gearfifth" / "config.toml"
        plain = dataclasses.replace(chosen.server, key_env=None)
        updated, reference, _, _ = plan_choice(
            _read_existing(path, links=True), plain, ModelInfo("model")
        )
        name = reference.split("/", 1)[0]
        connection = resolve_connection(check_user_config(updated, path))
        variable = connection.key_variable
        where = f"[providers.{name}] in {shown_path(path, self.home)}"
        if saved_key_service(connection) == name:
            return None
        headers = [header for header in connection.headers_env if credential_header(header)]
        builtin = PRESETS.get(name)
        if headers:
            return (
                f"{name} sends its key in the header {headers[0]}, from the variable "
                f"{connection.headers_env[headers[0]]} (headers_env in {where}), so a saved key "
                f"would not be used. Set that variable, or remove the header from "
                f"[providers.{name}] and connect again."
            )
        if (
            builtin is not None
            and not builtin.local
            and connection.endpoint != check_base_url(builtin.endpoint)
        ):
            return (
                f"{where} points at {connection.endpoint}, not at {builtin.label}'s own address, "
                f"and a key saved for {name} is sent only to {builtin.label} itself. Declare "
                "that server under a name of your own, such as [providers.gateway] with the "
                "same endpoint, and connect that name."
            )
        return (
            f"{name} reads its key from the variable {variable} (api_key_env in {where}), so "
            f"a saved key would not be used. Set {variable}, or remove api_key_env from "
            f"[providers.{name}] and connect again."
        )

    @staticmethod
    def other_name(chosen: Service) -> str | None:
        """A note when a hosted service is set up under another name, which its saved key
        then has; ``--provider`` with the service's own name does not use that key."""
        preset = chosen.server.preset
        if not chosen.own_address or preset not in PRESETS or chosen.name == preset:
            return None
        return (
            f"{chosen.label} is set up in your configuration as {chosen.name}, so the key is "
            f"saved for {chosen.name}: sessions use it with the model {chosen.name}/MODEL or "
            f"--provider {chosen.name}, not with --provider {preset}."
        )

    def service_step(self, lead: list[str] = ()) -> ListStep:
        rows = services(self.config, self.environ, self.home)
        choices = [
            Choice(row.name, row.label, ("connected", row.how()) if row.connected else (), "hosted")
            for row in rows
        ]
        choices += [
            Choice(ON_THIS_COMPUTER, "A model on this computer", ("no key needed",), "other"),
            Choice(OTHER_ADDRESS, "Another address", (), "other"),
        ]
        return ListStep(
            "Connect a provider",
            "Provider",
            choices,
            groups={
                "hosted": "Hosted services (a key from your account)",
                "other": "On this computer or at another address",
            },
            notes=list(lead),
        )

    async def model(self, label: str, step: ListStep) -> ModelInfo | None:
        """The model chosen in ``step``; a typed name not listed is taken as it is."""
        while True:
            value = await self.ui.choose(step)
            if value is None:
                return None
            problem = model_problem(value)
            if problem is None:
                return step.models.get(value) or ModelInfo(value)
            step.notes = [problem]

    async def on_this_computer(self) -> Connected | None:
        found: dict[str, Server] = {}

        async def load():
            servers = await find_local_servers(self.candidates, transport=self.transport)
            found.clear()
            for server in servers:
                found[f"{server.preset} {server.endpoint}"] = server
            if not servers:
                # The runtimes installed here that did not answer, with their start lines.
                installed = find_installed((), self.search_path)
                start = " ".join(
                    f"{item.label} is installed here but not running; start it with: {item.start}."
                    for item in installed
                )
                start = start or "Start one, for example with: ollama serve."
                return (
                    [Choice(LOOK_AGAIN, "Look again")],
                    LOOK_AGAIN,
                    f"No model server answered on this computer. {start} Then choose Look again.",
                )
            rows = [
                Choice(value, server.label, (server.endpoint,)) for value, server in found.items()
            ]
            return rows, rows[0].value, ""

        step = ListStep(
            "Choose a model server on this computer",
            "Server",
            noun=("server", "servers"),
            waiting="Looking for model servers on this computer…",
            load=load,
        )
        value = LOOK_AGAIN
        while value == LOOK_AGAIN:
            value = await self.ui.choose(step)
        if value is None:
            return None
        server = found[value]
        model = await self.model(server.label, ModelStep.loaded(self, server))
        if model is None:
            return None
        return await self.save(None, server.label, server, model, None)

    async def other_address(self) -> Connected | None:
        runtimes = [name for name, preset in PRESETS.items() if preset.local]

        def check(text: str) -> str | None:
            if text.strip().lower() in runtimes:
                return None
            try:
                server_from_value(text.strip(), self.environ)
            except GearFifthError as error:
                message = _plain(error.message)
                return message[:1].upper() + message[1:]
            if "://" in text:
                return None
            return (
                "Type the whole address, starting with http://, or the name of a server "
                f"that runs here: {', '.join(runtimes)}"
            )

        address = await self.ui.text(
            TextStep(
                "Another address",
                "Address: ",
                check,
                hint="such as http://127.0.0.1:8000/v1, or ollama",
                notes=[
                    "The address of an OpenAI-compatible model server, or the name of one "
                    "that runs here, such as ollama, for its usual address; no key is asked."
                ],
            )
        )
        if address is None:
            return None
        answer = address.strip()
        server = server_from_value(
            answer.lower() if answer.lower() in runtimes else answer, self.environ
        )
        model = await self.model(server.label, ModelStep.loaded(self, server))
        if model is None:
            return None
        return await self.save(None, server.label, server, model, None)

    async def save(
        self,
        name: str | None,
        label: str,
        server: Server,
        model: ModelInfo,
        key: str | None,
        variable: str | None = None,
    ) -> Connected | None:
        """Save the key, then the choice; a failure leaves the saved keys as they were.
        ``variable`` names the key variable used instead of a key."""
        # The key is saved here, not as a variable; no note may say to set one.
        plain = dataclasses.replace(server, key_env=None)
        roles, removable = roles_on_another_server(self.home, plain, model)
        remove = False
        if roles and removable:
            words, verb, pronoun = role_words(roles)
            answer = await self.ui.choose(
                ListStep(
                    f"Your {words} {verb} set for your earlier server",
                    "Answer",
                    [Choice("remove", f"Remove {pronoun}"), Choice("keep", f"Keep {pronoun}")],
                    current="remove",
                    notes=[
                        f"If kept, {'it' if len(roles) == 1 else 'they'} would not use {model.id}."
                    ],
                )
            )
            if answer is None:
                return None
            remove = answer == "remove"
        key_file = previous = None
        if key is not None:
            previous = credentials.saved_key(name, self.home)
            key_file = credentials.save_key(name, key, self.home)
        try:
            saved = save_choice(self.home, plain, model, {}, remove_roles=remove)
            if key is not None and saved.provider != name:
                # The configuration knows this server by another name; keep the key under it.
                key_file = credentials.save_key(saved.provider, key, self.home)
                _restore_key(name, previous, self.home)
        except BaseException:
            if key is not None:
                _restore_key(name, previous, self.home)
            raise
        return Connected(
            saved.provider,
            label,
            saved.reference,
            server.endpoint,
            key_file,
            tuple(saved.notes),
            variable,
        )


class ModelStep(ListStep):
    """The model list of one server, with the ``ModelInfo`` of each row by name."""

    models: dict[str, ModelInfo]

    @classmethod
    def listed(cls, label: str, models: list[ModelInfo]) -> ModelStep:
        choices, current = model_choices(models)
        step = cls._new(label, choices, current)
        step.models = {model.id: model for model in models}
        if not models:
            step.notes = [f"Type the model's name as {label} knows it."]
        return step

    @classmethod
    def loaded(
        cls, flow: Flow, server: Server, *, service: str | None = None, refused: str | None = None
    ) -> ModelStep:
        """The models ``server`` lists when the step opens. ``service`` names the saved
        key to send, and ``refused`` is said when the server refuses the key."""
        step = cls._new(server.label, [], None)
        step.models = {}
        step.waiting = f"Asking {server.label} for its models…"

        async def load():
            try:
                models = await list_models(
                    server, flow.environ, transport=flow.transport, service=service, home=flow.home
                )
            except GearFifthError as error:
                problem = _plain(error.message)
                if error.code == "provider_auth":
                    problem = refused or (
                        f"{server.endpoint} asks for a key: declare it as [providers.NAME] in "
                        "~/.gearfifth/config.toml, then run gearfifth connect NAME."
                    )
                return [], None, problem
            step.models.update({model.id: model for model in models})
            choices, current = model_choices(models)
            hint = empty_server_hint(server.preset)
            problem = (
                ""
                if models
                else f"{hint}; or type the model's name."
                if hint
                else "The server listed no models; type the model's name."
            )
            return choices, current, problem

        step.load = load
        return step

    @classmethod
    def _new(cls, label: str, choices: list[Choice], current: str | None) -> ModelStep:
        return cls(
            f"Choose a model on {label}",
            "Model",
            choices,
            current=current,
            typed='Use "{}" as the exact model name',
            hint="type part of a name, or a whole model name",
            noun=("model", "models"),
        )


# ------------------------------------------------------------ asking in a shell


class Lines:
    """The questions on standard output, one answer per line.

    ``ask`` reads an answer after showing its prompt, ``secret`` reads one that the
    terminal does not echo; both return None when the input ends.
    """

    def __init__(self, ask: Ask, secret: Ask, say: Say):
        self.ask, self.secret, self.say = ask, secret, say

    def _list(self, step: ListStep, matches: list[Choice], needle: str) -> list[Choice]:
        shown = matches[:SHOWN]
        self.say("")
        heading = step.title if not needle else f'{step.title}: {len(matches)} match "{needle}"'
        self.say(_plain(heading))
        width = min(32, max((len(choice.label) for choice in shown), default=0))
        groups = {choice.group for choice in step.choices}
        group = None
        for number, choice in enumerate(shown, 1):
            if len(groups) > 1 and choice.group != group:
                group = choice.group
                self.say(_plain(step.groups.get(group, group)))
            details = " · ".join(detail for detail in choice.details if detail)
            line = f"  {number:>2}. {choice.label}"
            if details:
                line = f"{line:<{width + 6}}  {details}"
            self.say(_plain(line))
        if len(matches) > len(shown):
            self.say(f"  … and {len(matches) - len(shown)} more; type part of a name to narrow.")
        return shown

    async def choose(self, step: ListStep) -> str | None:
        for note in step.notes:
            self.say(_plain(note))
        if step.load is not None:
            self.say(_plain(step.waiting))
            step.choices, step.current, problem = await step.load()
            if problem:
                self.say(_plain(problem))
        needle = ""
        shown = self._list(step, step.choices, needle) if step.choices else []
        while True:
            default = None
            if step.current is not None:
                default = step.current if not needle else shown[0].value if shown else None
            number = next((i for i, choice in enumerate(shown, 1) if choice.value == default), None)
            if number is not None:
                prompt = f"{step.word} [{number}]: "
            elif default is not None:
                # Suggested, but not among the rows shown.
                prompt = f"{step.word} [{_plain(default)}]: "
            elif step.choices:
                prompt = f"{step.word} (a number or a name; Enter stops): "
            else:
                prompt = f"{step.word} (Enter stops): "
            answer = await self.ask(prompt)
            if answer is None:
                return None
            answer = answer.strip()
            if not answer:
                return default
            if answer.isdecimal() and shown:
                if 1 <= int(answer) <= len(shown):
                    return shown[int(answer) - 1].value
                self.say(f'"{answer}" is not one of the numbers; type 1 to {len(shown)}.')
                continue
            folded = answer.casefold()
            exact = [
                choice
                for choice in step.choices
                if folded in (choice.value.casefold(), choice.label.casefold())
            ]
            if exact:
                return exact[0].value
            matches = [choice for choice in step.choices if folded in choice.label.casefold()]
            if matches:
                needle = answer
                shown = self._list(step, matches, needle)
                continue
            if step.typed is not None:
                if not step.choices:
                    return answer
                confirm = await self.ask(
                    f'No listed {step.noun[0]} matches "{_plain(answer)}". '
                    "Use it as the exact name? [y/N]: "
                )
                if confirm is None:
                    return None
                if confirm.strip().lower() in ("y", "yes"):
                    return answer
                continue
            self.say(f'Nothing matches "{_plain(answer)}".')

    async def key(
        self, service: Service, check, note: str | None = None
    ) -> tuple[str, list[ModelInfo]] | None:
        where = "" if service.own_address else f" for {service.server.endpoint}"
        self.say("")
        if note:
            self.say(_plain(note))
        self.say(
            _plain(f"Paste your {service.label} API key{where}. It is not shown as you paste it.")
        )
        while True:
            text = await self.secret("Key (Enter stops): ")
            if text is None or not text.strip():
                return None
            key = text.strip()
            problem = key_problem(key)
            if problem:
                self.say(problem)
                continue
            self.say(_plain(f"Checking the key with {service.label}…"))
            outcome = await check(key)
            if outcome.accepted:
                return key, outcome.models
            self.say(outcome.problem)
            if not outcome.refused:
                answer = await self.ask("Save the key without checking it? [y/N]: ")
                if answer is None:
                    return None
                if answer.strip().lower() in ("y", "yes"):
                    return key, []
            self.say("Paste the key again, or press Enter to stop.")

    async def text(self, step: TextStep) -> str | None:
        self.say("")
        for note in step.notes:
            self.say(_plain(note))
        word = step.prompt.rstrip(": ")
        prompt = f"{word} ({step.hint}; Enter stops): " if step.hint else f"{word} (Enter stops): "
        while True:
            answer = await self.ask(prompt)
            if answer is None or not answer.strip():
                return None
            problem = step.check(answer.strip())
            if problem is None:
                return answer.strip()
            self.say(problem)


def _line_ask(reader) -> Ask:
    from .terminal import TYPED_BEFORE, drop_typed_ahead, interrupt_wakes_the_loop

    async def ask(prompt: str) -> str | None:
        # Lines typed before the question, and the rest of a pasted answer, answer nothing.
        sys.stdout.write((TYPED_BEFORE + "\n" if drop_typed_ahead(reader) else "") + prompt)
        sys.stdout.flush()
        with interrupt_wakes_the_loop():
            line = await reader.line()
        drop_typed_ahead(reader)
        if line is None:
            sys.stdout.write("\n")
        elif line.strip() and not line.strip().strip("\x1b"):
            return None  # Esc and Enter stop, as Ctrl-D does.
        return line

    return ask


# Bracketed paste: once asked to, a terminal marks pasted text with these.
PASTE_START, PASTE_END = b"\x1b[200~", b"\x1b[201~"
# How long the rest of a paste may take to arrive once its first line has ended.
PASTE_REST_SECONDS = 1.0
# What one hidden answer reads at most; a key is far shorter (MAX_KEY).
MAX_READ = 64 * 1024


def _scan(data: bytes) -> tuple[bytearray, int | None, bool, bool]:
    """Typed and pasted bytes as the hidden prompt edits them.

    Returns the answer so far, the index of its line end (None before one), whether
    Ctrl-D ended the input, and whether a paste is still open there. Backspace and
    Ctrl-U edit what was typed; inside a paste only printable bytes count, so its
    control bytes edit nothing.
    """
    typed, pasting, index = bytearray(), False, 0
    while index < len(data):
        if data.startswith(PASTE_START, index):
            pasting, index = True, index + len(PASTE_START)
            continue
        if data.startswith(PASTE_END, index):
            pasting, index = False, index + len(PASTE_END)
            continue
        byte = data[index]
        if byte in b"\r\n":
            return typed, index, False, pasting
        if pasting:
            if byte >= 32 and byte != 127:
                typed.append(byte)
        elif byte in (8, 127):
            del typed[-1:]
        elif byte == 0x15:
            typed.clear()
        elif byte == 4 and not typed:
            return typed, None, True, False
        elif byte >= 32 or byte == 27:
            typed.append(byte)
        index += 1
    return typed, None, False, pasting


def _waiting(fd: int) -> int:
    """The bytes the terminal at ``fd`` holds for reading now."""
    import fcntl
    import struct
    import termios

    return struct.unpack("i", fcntl.ioctl(fd, termios.FIONREAD, b"\0\0\0\0"))[0]


async def _terminal_read(fd: int) -> bytes:
    """The bytes typed at the terminal ``fd`` once there are some; b"" when its input ended.

    It never waits inside the read: Ctrl-C, Ctrl-\\ and Ctrl-Z make the terminal drop
    typed input that it has already said is ready, and a read that then waited would
    keep the signal's handler from running.
    """
    from .terminal import terminal_closed

    loop = asyncio.get_running_loop()
    while True:
        ready = loop.create_future()
        loop.add_reader(fd, lambda: ready.done() or ready.set_result(None))
        try:
            await ready
        finally:
            loop.remove_reader(fd)
        count = _waiting(fd)
        if not count:
            await asyncio.sleep(0)  # A signal's handler runs first.
            if not select.select([fd], [], [], 0)[0] or _waiting(fd):
                continue  # The input was dropped, or more has come since.
        try:
            # Ready with nothing waiting is the end of the input: the read returns at once.
            return os.read(fd, count or 65536)
        except OSError as error:
            if terminal_closed(error):
                return b""
            raise


async def _drop_paste_rest(fd: int) -> None:
    """Read and drop what is left of a paste after its first line, up to the terminal's
    end mark, or for ``PASTE_REST_SECONDS`` when no mark comes."""
    tail = b""
    try:
        async with asyncio.timeout(PASTE_REST_SECONDS):
            while PASTE_END not in tail:
                chunk = await _terminal_read(fd)
                if not chunk:
                    return
                tail = tail[-len(PASTE_END) :] + chunk
    except TimeoutError:
        pass


def _hidden_ask(reader) -> Ask:
    """Read one line that the terminal does not echo; the line end is shown after it.

    The terminal's own line editing is off as well, because it drops what is typed
    past its line limit (1024 bytes on macOS); Backspace and Ctrl-U are handled
    here. Ctrl-C still interrupts, and Ctrl-D on an empty line ends the input.

    Only the first line of a paste is the answer. The rest is read without echo and
    dropped, with anything typed ahead, so it is never shown and never answers the
    next question; the terminal is asked to mark pasted text, so a rest that arrives
    late is still recognised. Ctrl-Z gives the shell the terminal as it was, and
    after fg echo is off again and the prompt is shown again, whatever the shell did
    meanwhile. SIGTERM, SIGHUP and SIGQUIT (Ctrl-\\) put the settings back, and Gear
    Fifth exits with 128 plus the signal's number.
    """
    import signal
    import termios
    import threading

    from .terminal import flush_typed_input, terminal_closed

    async def ask(prompt: str) -> str | None:
        fd = reader.fd
        saved = termios.tcgetattr(fd)
        quiet = list(saved)
        quiet[3] &= ~(termios.ECHO | termios.ICANON)
        quiet[6] = list(saved[6])
        quiet[6][termios.VMIN], quiet[6][termios.VTIME] = 1, 0
        marked = os.environ.get("TERM") != "dumb"
        loop = asyncio.get_running_loop()

        def write(text: str) -> None:
            try:
                sys.stdout.write(text)
                sys.stdout.flush()
            except OSError:
                pass  # The terminal has closed; there is no one to show it to.

        def apply(settings) -> None:
            try:
                termios.tcsetattr(fd, termios.TCSANOW, settings)
            except termios.error as error:
                if not terminal_closed(error):
                    raise
            write(("\x1b[?2004h" if settings is quiet else "\x1b[?2004l") if marked else "")

        def suspend() -> None:
            # Ctrl-Z: the shell gets the terminal as it was. Sent to this thread, the
            # stop takes effect before the call returns; fg or bg continues here.
            apply(saved)
            loop.remove_signal_handler(signal.SIGTSTP)
            signal.pthread_kill(threading.get_ident(), signal.SIGTSTP)
            loop.add_signal_handler(signal.SIGTSTP, suspend)
            apply(quiet)

        def resumed() -> None:
            # A shell may have put its own settings back while this was stopped. The
            # terminal drops unread input at Ctrl-Z, so what was typed before it is
            # dropped too, and the key is pasted again whole.
            apply(quiet)
            data.clear()
            write(prompt)

        def ended(number: int) -> None:
            # Nothing is saved before a model is chosen: the terminal is put back, and
            # Gear Fifth exits at once with 128 plus the signal's number, as elsewhere.
            apply(saved)
            write("\n")
            os._exit(128 + number)

        wanted = {
            signal.SIGTSTP: (suspend,),
            signal.SIGCONT: (resumed,),
            signal.SIGTERM: (ended, signal.SIGTERM),
            signal.SIGHUP: (ended, signal.SIGHUP),
            signal.SIGQUIT: (ended, signal.SIGQUIT),
        }
        installed = []
        # What was typed before the question answers nothing, as at every question.
        pending = b""
        reader.buffer.clear()
        reader.unread = b""
        data, typed, end, ended_input, pasting = bytearray(), bytearray(), None, False, False
        apply(quiet)
        flush_typed_input(fd)
        try:
            for number, (callback, *arguments) in wanted.items():
                # Only where nothing else handles the signal; elsewhere it stays as it is.
                if signal.getsignal(number) == signal.SIG_DFL:
                    loop.add_signal_handler(number, callback, *arguments)
                    installed.append(number)
            # Only now that the terminal does not echo: a key pasted the moment the
            # prompt shows is never written back.
            write(prompt)
            while end is None and not ended_input and len(data) <= MAX_READ:
                chunk = pending or await _terminal_read(fd)
                pending = b""
                if not chunk:
                    ended_input = True
                    break
                data += chunk
                typed, end, ended_input, pasting = _scan(data)
            if end is not None and pasting and PASTE_END not in data[end:]:
                await _drop_paste_rest(fd)
            # The rest of the paste, and anything typed ahead, is dropped unseen.
            flush_typed_input(fd)
        finally:
            for number in installed:
                loop.remove_signal_handler(number)
            # Also after Ctrl-C, which cancels the read: the terminal echoes again.
            apply(saved)
        write("\n")
        if ended_input:
            return None
        return typed.decode("utf-8", errors="replace")

    return ask


def _say(text: str) -> None:
    """One line on standard output; a long one wraps between words, as wide as the terminal."""
    width = max(20, shutil.get_terminal_size().columns - 1)
    indent = " " * (len(text) - len(text.lstrip(" ")))
    lines = [text]
    if len(text) > width:
        lines = textwrap.wrap(
            text, width, subsequent_indent=indent + "  ", break_long_words=False
        ) or [text]
    print("\n".join(lines), flush=True)


# ------------------------------------------------------- asking in the session


class Screen:
    """The questions in the full-screen session: ``terminal.choose`` opens each list or
    field in place of the composer, which holds every key while it is open."""

    def __init__(self, terminal):
        self.terminal = terminal

    async def choose(self, step: ListStep) -> str | None:
        picker = Picker(
            step.title,
            step.choices,
            groups=step.groups,
            current=step.current,
            typed=step.typed,
            hint=step.hint,
            noun=step.noun,
        )
        notes = [("muted", note) for note in step.notes]
        picker.set_status(notes + ([("muted", step.waiting)] if step.load else []))
        task = None
        if step.load is not None:

            async def fill():
                try:
                    choices, current, problem = await step.load()
                except Exception as error:
                    # Any other failure is one line too, never a list left waiting.
                    choices, current = [], None
                    problem = f"Could not finish the list ({type(error).__name__})."
                picker.current = current
                picker.set_choices(choices)
                picker.set_status(notes + ([("warning", problem)] if problem else []))

            task = asyncio.create_task(fill())
        try:
            return await self.terminal.choose(picker)
        finally:
            if task is not None:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)

    async def key(
        self, service: Service, check, note: str | None = None
    ) -> tuple[str, list[ModelInfo]] | None:
        where = "" if service.own_address else f" for {service.server.endpoint}"
        intro = [("muted", note)] if note else []
        intro.append(
            (
                "muted",
                f"Paste your {service.label} API key{where}. It is not shown, and it is "
                "kept only on this computer.",
            )
        )
        field = Field(
            f"{service.label} key", "Key: ", secret=True, hint="paste the key; it is not shown"
        )
        field.enter = "check"
        field.set_status(intro)
        answer: list[tuple[str, list[ModelInfo]]] = []
        unchecked: list[str] = []  # a key that could not be checked; Enter saves it as it is
        tasks: list[asyncio.Task] = []

        def edited():
            if unchecked:
                unchecked.clear()
                field.enter = "check"
                field.set_status(intro)

        async def checking(key: str):
            try:
                outcome = await check(key)
            except Exception as error:
                outcome = Check(False, problem=f"Could not check the key ({type(error).__name__}).")
            if field.closed:
                return
            if outcome.accepted:
                answer.append((key, outcome.models))
                field.close("checked")
            elif outcome.refused:
                field.clear()
                field.set_status(
                    [("warning", f"{outcome.problem} Paste another key, or Esc to cancel.")],
                    busy=False,
                )
            else:
                # Until the key is edited; an edit asks for a check again.
                unchecked.append(key)
                field.enter = "save without checking"
                field.set_status(
                    [
                        ("warning", outcome.problem),
                        ("muted", "Enter saves the key without checking it; Esc cancels."),
                    ],
                    busy=False,
                )

        def submit(key: str):
            problem = key_problem(key)
            if problem:
                field.clear()
                field.set_status([("warning", problem)])
            elif unchecked and unchecked[0] == key:
                answer.append((key, []))
                field.close("unchecked")
            else:
                field.set_status([("muted", f"Checking the key with {service.label}…")], busy=True)
                tasks.append(asyncio.create_task(checking(key)))

        field.on_submit = submit
        field.on_edit = edited
        try:
            closed = await self.terminal.choose(field)
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
        return answer[0] if closed is not None and answer else None

    async def text(self, step: TextStep) -> str | None:
        field = Field(step.title, step.prompt, hint=step.hint)
        notes = [("muted", note) for note in step.notes]
        field.set_status(notes)

        def submit(text: str):
            problem = step.check(text)
            if problem:
                field.set_status([*notes, ("warning", problem)])
            else:
                field.close(text)

        field.on_submit = submit
        return await self.terminal.choose(field)


# ------------------------------------------------------------- entry points


def _declare_in_session(config: dict, name: str, home: Path) -> None:
    """Give the session the server a choice saved, when the session does not know it yet.

    The table is read back from the saved file and checked as a start checks it,
    so the session switches to what the next start will use.
    """
    if name in config.get("providers", {}):
        return
    from .config import check_user_config

    path = Path(home) / ".gearfifth" / "config.toml"
    declared = check_user_config(path.read_text(encoding="utf-8"), path).get("providers", {})
    if name in declared:
        config.setdefault("providers", {})[name] = declared[name]


async def session_connect(commands, argument: str) -> None:
    """/connect [PROVIDER] in a session: the flow, then a switch as /model switches."""
    terminal = commands.terminal
    words = argument.split()
    if len(words) > 1:
        # The full-screen composer refuses such a line before it is sent; this is
        # the answer everywhere else.
        raise ValueError(session_refusal(f"/connect {argument}"))
    if (
        getattr(terminal, "screen", None) is None
        or not hasattr(terminal, "choose")
        or commands.switch_model is None
    ):
        commands.show(PLAIN_LINE)
        return
    if getattr(terminal, "active_cancel", None) is not None:
        commands.show(BUSY_LINE)
        return
    home = Path(commands.config.get("home") or Path.home())
    flow = Flow(Screen(terminal), home, commands.config)
    result = await flow.run(words[0] if words else None)
    if result is None:
        commands.show("Connect stopped; nothing changed.")
        return
    try:
        _declare_in_session(commands.config, result.reference.split("/", 1)[0], home)
        selected = await commands.switch_model(result.reference)
    except (GearFifthError, OSError) as error:
        problem = error.message if isinstance(error, GearFifthError) else str(error)
        commands.show("\n".join(final_lines(result, home, unswitched=problem)))
        return
    if hasattr(terminal, "context_report"):
        # The context shown for the earlier model does not describe this one.
        terminal.context_report = {}
    extra = None
    if selected.get("roles_cleared"):
        extra = "Model roles from your configuration are off for this session."
    commands.show("\n".join(final_lines(result, home, extra=extra)))


def _terminal_only(service: Service | None) -> GearFifthError:
    variable = service.server.key_env if service else None
    instead = (
        f"set {variable} instead"
        if variable
        else "set the provider's key variable instead, such as OPENROUTER_API_KEY"
    )
    return invalid(
        f"gearfifth connect reads the key from the keyboard, so run it in a terminal, or {instead}"
    )


def references(config: dict, name: str) -> list[str]:
    """What in a configuration names the server ``name``: the model, its table, model roles."""
    found = []
    model = config.get("model", {})
    if model.get("provider") == name and str(model.get("model", "")).strip():
        found.append(f"the model {name}/{model['model']}")
    if name in config.get("providers", {}):
        found.append(f"[providers.{name}]")
    for role, settings in config.get("model_roles", {}).items():
        if isinstance(settings, dict) and str(settings.get("model", "")).startswith(name + "/"):
            found.append(f"the model role {role}")
    return found


def list_text(config: dict, environ: Mapping[str, str], home: Path) -> str:
    """``gearfifth connect --list``: each connected provider and how, never a key."""
    hosted = services(config, environ, home)
    rows = list(hosted)
    names = {row.name for row in rows}
    saved = set(credentials.saved_services(home))
    for name in config.get("providers", {}):
        if name not in names:
            rows.append(find_service(name, config, environ, home))
            names.add(name)
    connected = [row for row in rows if row.connected]
    lines = []
    if connected:
        lines.append("Connected:")
        titles = [
            row.label if row.label == row.name else f"{row.label} ({row.name})" for row in connected
        ]
        width = max(len(title) for title in titles)
        for title, row in zip(titles, connected):
            lines.append(_plain(f"  {title:<{width}}  {row.how()}"))
    for name in sorted(saved - names):
        lines.append(_plain(f"  {name}  saved key; no provider of this name is set up"))
    if not connected and not saved - names:
        lines.append("No provider is connected yet.")
    others = [row.label for row in hosted if not row.connected]
    if others:
        lines += textwrap.wrap(
            "Not connected: " + ", ".join(others) + ".", width=79, subsequent_indent="  "
        )
    lines.append("Connect one with: gearfifth connect")
    return "\n".join(lines)


def forget_text(name: str, config: dict | None, environ: Mapping[str, str], home: Path) -> str:
    """``gearfifth connect --forget NAME``: remove the saved key, and say what still names it."""
    if not PROVIDER_NAME.fullmatch(name):
        # It may be a key typed in place of the name: it is not repeated.
        raise invalid("That is not a provider name; gearfifth connect --list names them")
    removed = credentials.forget_key(name, home)
    if removed:
        lines = [f"Removed the key saved for {name}."]
    elif not plain_name(name):
        lines = ["No key is saved under that name; nothing was removed."]
    else:
        close = closest_name(name, credentials.saved_services(home))
        hint = f' (did you mean "{close}"?)' if close else ""
        lines = [f"No key is saved for {name}{hint}; nothing was removed."]
    if config is None:
        return "\n".join(lines)
    found = references(config, name)
    if found:
        lines.append(f"Still in your configuration: {', '.join(found)}.")
    variable = None
    try:
        variable = find_service(name, config, environ, home).variable
    except GearFifthError:
        pass
    if variable:
        lines.append(f"{variable} is still set, so Gear Fifth can still reach {name} with it.")
    elif found:
        lines.append(f"To use {name} again: gearfifth connect {name}")
    return "\n".join(lines)


async def run_connect(args, words: list[str], workspace: Path, home: Path) -> int:
    """``gearfifth connect [PROVIDER] | --forget PROVIDER | --list``."""
    from .config import load_config

    service = words[0] if words else None
    if args.list and args.forget:
        raise invalid(
            "Use gearfifth connect --list or gearfifth connect --forget PROVIDER, not both"
        )
    if args.list:
        if service is not None:
            raise invalid("Use gearfifth connect --list with nothing after it")
        print(list_text(load_config(workspace, home=home), os.environ, home))
        return 0
    if args.forget:
        if service is None:
            raise invalid("Name the provider: gearfifth connect --forget PROVIDER")
        try:
            config = load_config(workspace, home=home)
        except GearFifthError:
            config = None  # The key is still removed; what names it is not listed.
        print(forget_text(service, config, os.environ, home))
        return 0
    config = load_config(workspace, home=home)
    chosen = find_service(service, config, os.environ, home) if service else None
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        raise _terminal_only(chosen)
    result = await _in_the_shell(home, config, chosen.name if chosen else None)
    if result is None:
        return 1
    for line in final_lines(result, home):
        _say(line)
    return 0


async def _in_the_shell(
    home: Path,
    config: dict,
    service: str | None,
    lead: list[str] = (),
    stopped: str = "Stopped; nothing was saved.",
) -> Connected | None:
    from .terminal import InputReader

    reader = InputReader()
    flow = Flow(Lines(_line_ask(reader), _hidden_ask(reader), _say), home, config)
    try:
        result = await flow.run(service, lead=lead)
    except (KeyboardInterrupt, asyncio.CancelledError):
        # Ctrl-C: the prompt's line ends here, as the terminal did not echo it.
        _say("\n" + stopped)
        raise
    _say("")
    if result is None:
        _say(stopped)
    return result


async def first_start(home: Path, config: dict) -> Connected | None:
    """The first start, when no model is set and nothing usable was found on this computer.

    Shows the three ways to connect (a hosted service with its key, a model on
    this computer, another server address) and runs the flow in the terminal.
    Returns what was saved, or None when the user stopped; either way it has said
    so, a stop in one line (FIRST_START_STOPPED). The caller opens the session after
    it with a freshly loaded configuration.
    """
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        raise _terminal_only(None)
    result = await _in_the_shell(home, config, None, FIRST_START_LEAD, FIRST_START_STOPPED)
    if result is not None:
        for line in final_lines(result, home):
            _say(line)
    return result
