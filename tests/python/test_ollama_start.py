"""Ollama installed but not running: its downloaded models are listed from its
folder, and choosing one starts it.

The store is a temporary folder (OLLAMA_MODELS), and the ``ollama`` on the PATH
is a stand-in that imitates ``ollama serve`` on a free loopback port; the real
Ollama is never read, started or asked. The chat model is scripted.
"""

import asyncio
import json
import os
import signal
import socket
import stat
import sys

import pytest
from loopback_models import ModelServer, model_list

from gearfifth import model_setup
from gearfifth.config import load_config
from gearfifth.models_command import models_report, models_text
from gearfifth.providers.presets import PRESET_KEY_VARIABLES
from gearfifth.providers.scripted import ScriptedProvider, text_reply
from gearfifth.runtime import RuntimeFactories, open_runtime
from gearfifth.server import JsonServer

STAND_IN = """#!{python} -S
import os, sys, time
with open(os.environ["TEST_OLLAMA_CALLS"], "a") as calls:
    calls.write(" ".join(sys.argv[1:]) + "\\n")
with open(os.environ["TEST_OLLAMA_PIDS"], "a") as pids:
    pids.write(f"{{os.getpid()}}\\n")
behaviour = os.environ.get("TEST_OLLAMA_BEHAVIOUR", "serve")
if behaviour == "exit":
    print("Error: listen tcp: address already in use", flush=True)
    sys.exit(3)
if behaviour == "hang":
    time.sleep(30)
    sys.exit(0)
import json
from http.server import BaseHTTPRequestHandler, HTTPServer

replies = {{
    "/api/version": {{"version": "0.0.0"}},
    "/api/tags": {{"models": []}},
    "/api/ps": {{"models": []}},
    "/api/show": {{"capabilities": ["completion", "tools"], "model_info": {{}}}},
}}
class Handler(BaseHTTPRequestHandler):
    def answer(self):
        body = json.dumps(replies.get(self.path.split("?")[0], {{}})).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)
    do_GET = do_POST = answer
    def log_message(self, *args):
        pass
print("Listening on 127.0.0.1:" + os.environ["TEST_OLLAMA_PORT"], flush=True)
server = HTTPServer(("127.0.0.1", int(os.environ["TEST_OLLAMA_PORT"])), Handler)
server.timeout = 0.2
deadline = time.monotonic() + 30
while time.monotonic() < deadline:
    server.handle_request()
"""


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def manifest(path, body=None):
    path.parent.mkdir(parents=True, exist_ok=True)
    data = {"schemaVersion": 2, "config": {"digest": "sha256:0"}, "layers": []}
    path.write_text(json.dumps(data) if body is None else body)


def make_store(folder):
    manifests = folder / "manifests"
    manifest(manifests / "registry.ollama.ai/library/qwen3/4b")
    manifest(manifests / "registry.ollama.ai/library/qwen2.5-coder/7b-instruct-q4_K_M")
    manifest(manifests / "registry.ollama.ai/someone/helper/latest")
    manifest(manifests / "hf.co/org/repo/Q4_K_M")
    # Not models: a broken manifest, one too large to be one, a hidden file, a folder.
    manifest(manifests / "registry.ollama.ai/library/broken/1b", "not json")
    manifest(manifests / "registry.ollama.ai/library/huge/1b", " " * (70 * 1024) + "{}")
    manifest(manifests / "registry.ollama.ai/library/.DS_Store/x")
    (manifests / "registry.ollama.ai/library/qwen3/folder").mkdir()
    (folder / "blobs").mkdir()
    (folder / "blobs/sha256-0").write_bytes(b"model data, never read")
    return folder


STORED = [
    "hf.co/org/repo:Q4_K_M",
    "qwen2.5-coder:7b-instruct-q4_K_M",
    "qwen3:4b",
    "someone/helper:latest",
]


@pytest.fixture
def ollama(tmp_path, monkeypatch):
    """A store, a stand-in ``ollama`` on the PATH, and Ollama's address moved to a
    free port that only the stand-in listens on; every stand-in is stopped after."""
    for variable in PRESET_KEY_VARIABLES:
        monkeypatch.delenv(variable, raising=False)
    store = make_store(tmp_path / "store")
    monkeypatch.setenv("OLLAMA_MODELS", str(store))
    monkeypatch.delenv("OLLAMA_HOST", raising=False)
    folder = tmp_path / "programs"
    folder.mkdir()
    program = folder / "ollama"
    program.write_text(STAND_IN.format(python=sys.executable))
    program.chmod(0o755)
    port = free_port()
    calls, pids = tmp_path / "calls", tmp_path / "pids"
    monkeypatch.setenv("TEST_OLLAMA_PORT", str(port))
    monkeypatch.setenv("TEST_OLLAMA_CALLS", str(calls))
    monkeypatch.setenv("TEST_OLLAMA_PIDS", str(pids))
    monkeypatch.setenv("PATH", f"{folder}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setattr(model_setup, "default_program_path", lambda: str(folder))
    monkeypatch.setattr(model_setup, "default_local_candidates", lambda: [])
    monkeypatch.setattr(model_setup, "ollama_endpoint", lambda: f"http://127.0.0.1:{port}/v1")
    monkeypatch.setattr(model_setup, "OLLAMA_START_SECONDS", 8.0)
    state = {"port": port, "calls": calls, "store": store}
    yield state
    for line in pids.read_text().split() if pids.exists() else []:
        try:
            os.kill(int(line), signal.SIGTERM)
        except ProcessLookupError:
            pass


def started(state) -> list[str]:
    return state["calls"].read_text().splitlines() if state["calls"].exists() else []


async def server_for(tmp_path, text, replies=()):
    home, workspace = tmp_path / "home", tmp_path / "workspace"
    (home / ".gearfifth").mkdir(parents=True)
    workspace.mkdir()
    (home / ".gearfifth/config.toml").write_text(text)
    config = load_config(workspace, home=home)
    factories = RuntimeFactories(provider=lambda config, **_: ScriptedProvider(list(replies)))
    menus = []

    async def emit(packet):
        if packet.get("event", {}).get("type") == "model_menu":
            menus.append(packet["event"]["menu"])

    async def factory(**kwargs):
        return await open_runtime(**kwargs, factories=factories)

    def resolver(params, *, home):
        return {"config": config, "workspace": workspace, "home": home}

    server = JsonServer(emit, home=home, factory=factory, resolver=resolver)
    await server.dispatch("open", {"workspace": str(workspace)})
    return server, home, menus


def config_text(url):
    return (
        f'model = "local/coder-small"\n[providers.local]\npreset = "vllm"\nendpoint = "{url}/v1"\n'
    )


def test_the_downloaded_models_are_read_from_the_manifests(tmp_path, monkeypatch):
    store = make_store(tmp_path / "store")
    assert model_setup.downloaded_ollama_models({"OLLAMA_MODELS": f' "{store}" '}) == STORED
    # Without OLLAMA_MODELS: .ollama/models in the home folder, as Ollama reads it.
    monkeypatch.setenv("HOME", str(tmp_path / "person"))
    make_store(tmp_path / "person/.ollama/models")
    assert model_setup.downloaded_ollama_models({}) == STORED
    # A folder without manifests, or a store too large to read, gives None.
    assert model_setup.downloaded_ollama_models({"OLLAMA_MODELS": str(tmp_path / "none")}) is None
    monkeypatch.setattr(model_setup, "MAX_STORE_ENTRIES", 3)
    assert model_setup.downloaded_ollama_models({"OLLAMA_MODELS": str(store)}) is None
    # Ollama listening elsewhere is not one Gear Fifth starts.
    assert model_setup.ollama_startable({"OLLAMA_HOST": "127.0.0.1:11434"})
    assert not model_setup.ollama_startable({"OLLAMA_HOST": "127.0.0.1:9999"})


async def test_the_list_shows_them_not_running_and_choosing_one_starts_ollama(tmp_path, ollama):
    listing = {("GET", "/v1/models"): model_list(["coder-small"])}
    async with ModelServer(listing) as local:
        server, home, _menus = await server_for(
            tmp_path, config_text(local.url), [text_reply("ok")]
        )
        try:
            menu = (await server.dispatch("models", {}))["menu"]
            group = next(entry for entry in menu["groups"] if entry["name"] == "ollama")
            assert group["kind"] == "stopped" and group["state"] == "stopped"
            assert group["heading"].endswith("· installed here, not running")
            assert [row["reference"] for row in group["rows"]] == [f"ollama/{m}" for m in STORED]
            assert all(
                row["not_running"] and "not running" in row["details"] for row in group["rows"]
            )
            assert menu["pinned"] == [
                {
                    "text": "Ollama is installed but not running; choosing one of its models "
                    "starts it.",
                    "command": "ollama serve",
                }
            ]
            # Listing starts nothing.
            assert started(ollama) == []
            result = await server.dispatch("command", {"text": "/model ollama/qwen3:4b"})
            assert "Starting Ollama…" in result["text"]
            assert "Switched to ollama/qwen3:4b" in result["text"]
            assert started(ollama) == ["serve"]
            status = await server.dispatch("status", {})
            assert status["model"]["model"] == "qwen3:4b"
            log = home / ".gearfifth/ollama.log"
            assert "Listening on" in log.read_text()
            assert stat.S_IMODE(log.stat().st_mode) == 0o600
            # Once it answers, choosing again starts nothing.
            again = await server.dispatch("command", {"text": "/model ollama/qwen3:4b"})
            assert "Starting Ollama" not in again["text"]
            assert started(ollama) == ["serve"]
        finally:
            await server.close()


@pytest.mark.parametrize(
    ("behaviour", "line"),
    [
        ("exit", "Ollama stopped as it started (exit status 3); its log is "),
        ("hang", "Ollama did not answer within 1 seconds; its log is "),
    ],
)
async def test_a_server_that_does_not_come_up_is_one_line_with_its_log(
    tmp_path, ollama, monkeypatch, behaviour, line
):
    monkeypatch.setenv("TEST_OLLAMA_BEHAVIOUR", behaviour)
    monkeypatch.setattr(model_setup, "OLLAMA_START_SECONDS", 1.0)
    listing = {("GET", "/v1/models"): model_list(["coder-small"])}
    async with ModelServer(listing) as local:
        server, home, _menus = await server_for(tmp_path, config_text(local.url))
        try:
            await server.dispatch("models", {})
            loop = asyncio.get_running_loop()
            begun = loop.time()
            result = await server.dispatch("command", {"text": "/model ollama/qwen3:4b"})
            assert loop.time() - begun < 5
            log = home / ".gearfifth/ollama.log"
            assert "Starting Ollama…" in result["text"]
            assert line + str(log) + "." in result["text"]
            assert "Switched" not in result["text"]
            status = await server.dispatch("status", {})
            assert status["model"]["model"] == "coder-small"
            assert started(ollama) == ["serve"]
        finally:
            await server.close()


async def test_gearfifth_models_lists_them_and_starts_nothing(tmp_path, ollama):
    config = load_config(tmp_path, home=tmp_path / "home")
    report = await models_report(config, candidates=[], search_path=str(tmp_path / "programs"))
    entry = next(item for item in report["installed"] if item["server"] == "ollama")
    assert entry["models"] == STORED and entry["state"] == "not running"
    text = models_text(report)
    assert "Ollama: installed here, not running; choosing one of its models starts it" in text
    assert "  qwen3:4b  (not running)" in text
    assert "  Use one with: gearfifth --provider ollama --model MODEL" in text
    assert started(ollama) == []


async def test_a_start_with_model_naming_a_downloaded_model_starts_ollama(tmp_path, ollama):
    home = tmp_path / "home"
    (home / ".gearfifth").mkdir(parents=True)
    said = []

    def named(model):
        # As gearfifth --model ollama/MODEL selects it, Ollama declared at its address.
        (home / ".gearfifth/config.toml").write_text(
            f'model = "ollama/{model}"\n[providers.ollama]\npreset = "ollama"\n'
            f'endpoint = "{model_setup.ollama_endpoint()}"\n'
        )
        config = load_config(tmp_path, home=home)
        config["home"] = str(home)
        return config

    await model_setup.start_named_ollama(named("not-downloaded:1b"), said.append)
    assert said == [] and started(ollama) == []
    await model_setup.start_named_ollama(named("qwen3:4b"), said.append)
    assert said == ["Starting Ollama…"]
    assert started(ollama) == ["serve"]
    assert await model_setup.ollama_answers()
    # Once it answers, nothing more is started.
    await model_setup.start_named_ollama(named("qwen3"), said.append)
    assert started(ollama) == ["serve"]


async def test_the_plain_list_numbers_them_and_a_number_starts_ollama(tmp_path, ollama):
    listing = {("GET", "/v1/models"): model_list(["coder-small"])}
    async with ModelServer(listing) as local:
        server, _home, _menus = await server_for(
            tmp_path, config_text(local.url), [text_reply("ok")]
        )
        try:
            shown = (await server.dispatch("command", {"text": "/model"}))["text"]
            assert "  ollama · Ollama, installed here, not running:" in shown
            assert "  4. ollama/qwen3:4b (not running)" in shown
            assert "Ollama is installed but not running; choosing one of its models" in shown
            assert started(ollama) == []
            result = await server.dispatch("command", {"text": "/model 4"})
            assert "Starting Ollama…" in result["text"]
            assert "Switched to ollama/qwen3:4b" in result["text"]
            assert started(ollama) == ["serve"]
        finally:
            await server.close()


async def test_a_configured_ollama_that_does_not_answer_lists_them_in_its_own_group(
    tmp_path, ollama
):
    endpoint = model_setup.ollama_endpoint()
    text = (
        'model = "ollama/qwen3:4b"\n[providers.ollama]\npreset = "ollama"\n'
        f'endpoint = "{endpoint}"\n'
    )
    server, _home, _menus = await server_for(tmp_path, text, [text_reply("ok")])
    try:
        menu = (await server.dispatch("models", {}))["menu"]
        group = next(entry for entry in menu["groups"] if entry["name"] == "ollama")
        assert group["kind"] == "configured" and group["state"] == "stopped"
        assert group["line"] == ""
        rows = {row["reference"]: row for row in group["rows"]}
        assert rows["ollama/qwen3:4b"]["in_use"] and rows["ollama/qwen3:4b"]["not_running"]
        assert set(rows) == {f"ollama/{name}" for name in STORED}
        assert started(ollama) == []
        result = await server.dispatch("command", {"text": "/model ollama/someone/helper:latest"})
        assert "Starting Ollama…" in result["text"]
        assert "Switched to ollama/someone/helper:latest" in result["text"]
        assert started(ollama) == ["serve"]
    finally:
        await server.close()
