"""The line protocol's ``models`` method: the /model list as data, from the same
collector the full-screen terminal draws (``model_setup.ModelMenu``).

The lists come from loopback imitation servers; the chat model is scripted, so no
test sends a request beyond this machine.
"""

import asyncio

import pytest
from loopback_models import ModelServer, model_list, reply

from gearfifth import model_setup
from gearfifth.config import load_config
from gearfifth.protocol import GearFifthError
from gearfifth.providers.presets import PRESET_KEY_VARIABLES
from gearfifth.providers.scripted import ScriptedProvider, text_reply
from gearfifth.runtime import RuntimeFactories, open_runtime
from gearfifth.server import JsonServer


@pytest.fixture(autouse=True)
def _only_the_tests_own_servers(monkeypatch, tmp_path):
    for variable in PRESET_KEY_VARIABLES:
        monkeypatch.delenv(variable, raising=False)
    monkeypatch.setattr(model_setup, "default_local_candidates", lambda: [])
    monkeypatch.setattr(model_setup, "default_program_path", lambda: "")


class Capture:
    def __init__(self):
        self.packets = []
        self.changed = asyncio.Event()

    async def emit(self, packet):
        self.packets.append(packet)
        self.changed.set()

    def menus(self):
        return [
            packet["event"]["menu"]
            for packet in self.packets
            if packet.get("event", {}).get("type") == "model_menu"
        ]

    async def until(self, predicate, seconds=8):
        async with asyncio.timeout(seconds):
            while True:
                self.changed.clear()
                found = [menu for menu in self.menus() if predicate(menu)]
                if found:
                    return found[-1]
                await self.changed.wait()


def programs(tmp_path, *names):
    folder = tmp_path / "programs"
    folder.mkdir(exist_ok=True)
    for name in names:
        (folder / name).write_text("#!/bin/sh\nexit 1\n")
        (folder / name).chmod(0o755)
    return folder


async def server_for(tmp_path, text, replies=()):
    home, workspace = tmp_path / "home", tmp_path / "workspace"
    (home / ".gearfifth").mkdir(parents=True)
    workspace.mkdir()
    (home / ".gearfifth/config.toml").write_text(text)
    config = load_config(workspace, home=home)
    capture = Capture()
    factories = RuntimeFactories(provider=lambda config, **_: ScriptedProvider(list(replies)))

    async def factory(**kwargs):
        return await open_runtime(**kwargs, factories=factories)

    def resolver(params, *, home):
        return {"config": config, "workspace": workspace, "home": home}

    server = JsonServer(capture.emit, home=home, factory=factory, resolver=resolver)
    await server.dispatch("open", {"workspace": str(workspace)})
    return server, capture


def config_text(*servers, current="local/coder-small", roles=""):
    text = f'model = "{current}"\n'
    for name, url in servers:
        text += f'[providers.{name}]\npreset = "vllm"\nendpoint = "{url}/v1"\n'
    return text + roles


def group(menu, name):
    return next(entry for entry in menu["groups"] if entry["name"] == name)


async def test_models_lists_each_server_with_states_failures_and_roles(tmp_path, monkeypatch):
    monkeypatch.setattr(
        model_setup, "default_program_path", lambda: str(programs(tmp_path, "ollama"))
    )
    listing = {
        ("GET", "/v1/models"): model_list(["coder-small", "coder-large"], max_model_len=32768)
    }
    roles = '[model_roles.helper]\nmodel = "local/coder-small"\neffort = "low"\n'
    async with ModelServer(listing) as local:
        server, capture = await server_for(
            tmp_path,
            config_text(("local", local.url), ("other", "http://127.0.0.1:9"), roles=roles),
        )
        try:
            result = await server.dispatch("models", {})
            menu = result["menu"]
            assert result["stopped"] is False
            # The first event comes at once, before any server answered.
            first = capture.menus()[0]
            assert group(first, "local")["state"] == "asking"
            assert [row["reference"] for row in group(first, "local")["rows"]] == [
                "local/coder-small"
            ]
            assert [entry["name"] for entry in menu["groups"]] == ["local", "other"]
            rows = group(menu, "local")["rows"]
            assert [row["reference"] for row in rows] == ["local/coder-small", "local/coder-large"]
            assert rows[0]["in_use"] and "in use" in rows[0]["details"]
            assert "32K context" in rows[1]["details"]
            assert group(menu, "local")["address"] == local.url + "/v1"
            failed = group(menu, "other")
            assert failed["state"] == "failed" and failed["tone"] == "warning"
            assert failed["line"].startswith("other: ")
            # Each role with where its requests go, as the terminal's /model lists it.
            assert menu["roles"] == [
                {
                    "role": "subagent",
                    "model": "local/coder-small",
                    "effort": "low",
                    "where": f"local at {local.url}/v1",
                }
            ]
            assert menu["roles_heading"].startswith("Roles")
            assert menu["pinned"] == [
                {
                    "text": "Ollama is installed but not running. Start it with: ollama serve",
                    "command": "ollama serve",
                }
            ]
            assert menu["current"] == "local/coder-small" and not menu["filling"]
        finally:
            await server.close()


async def test_the_list_shows_what_the_terminal_list_shows(tmp_path):
    """The terminal's picker and the protocol read one collector: the same rows,
    details, headings and lines."""
    from gearfifth.commands import SessionCommands
    from gearfifth.presentation import Presenter

    listing = {("GET", "/v1/models"): model_list([f"m-{n}" for n in range(24)])}
    async with ModelServer(listing) as one, ModelServer(listing) as two:
        server, _capture = await server_for(
            tmp_path, config_text(("local", one.url), ("spare", two.url))
        )
        try:
            menu = (await server.dispatch("models", {}))["menu"]
            runtime = server.runtime
            import io

            commands = SessionCommands(
                runtime.agent,
                runtime.config,
                runtime.tools,
                runtime.session,
                Presenter(output=io.StringIO()),
                None,
                None,
            )
            terminal = commands.model_menu()
            terminal.start(watch=False)
            async with asyncio.timeout(8):
                while not terminal.settled():
                    await asyncio.sleep(0.02)
            await terminal.stop()
            assert terminal.state()["groups"] == menu["groups"]
            assert sum(len(entry["rows"]) for entry in menu["groups"]) == 49
        finally:
            await server.close()


async def test_a_runtime_that_starts_while_the_list_is_open_appears_by_itself(
    tmp_path, monkeypatch
):
    import threading

    started = threading.Event()
    ollama = {
        ("GET", "/api/version"): lambda _seen: (
            (200, {"version": "0.9"}) if started.is_set() else (404, {"error": "not yet"})
        ),
        ("GET", "/api/tags"): reply(200, {"models": [{"name": "qwen3:8b"}]}),
        ("GET", "/api/ps"): reply(200, {"models": []}),
        ("POST", "/api/show"): reply(200, {"capabilities": ["completion", "tools"]}),
    }
    listing = {("GET", "/v1/models"): model_list(["coder-small"])}
    monkeypatch.setattr(
        model_setup, "default_program_path", lambda: str(programs(tmp_path, "ollama"))
    )
    monkeypatch.setattr("gearfifth.commands.WATCH_SECONDS", 0.2)
    async with ModelServer(listing) as local, ModelServer(ollama) as runtime_here:
        monkeypatch.setattr(
            model_setup, "default_local_candidates", lambda: [("ollama", runtime_here.url + "/v1")]
        )
        server, capture = await server_for(
            tmp_path, config_text(("local", local.url)), [text_reply("ok")]
        )
        try:
            pending = asyncio.create_task(server.dispatch("models", {"watch": True}))
            line = "Ollama is installed but not running. Start it with: ollama serve"
            await capture.until(lambda menu: [entry["text"] for entry in menu["pinned"]] == [line])
            started.set()
            menu = await capture.until(
                lambda menu: any(
                    entry["name"] == "ollama" and entry["rows"] for entry in menu["groups"]
                )
            )
            found = group(menu, "ollama")
            assert found["kind"] == "found" and found["heading"].endswith("not set up yet")
            assert found["rows"][0]["reference"] == "ollama/qwen3:8b"
            assert not menu["pinned"]
            # Choosing it closes the list and reaches the server that is not set up yet.
            result = await server.dispatch("command", {"text": "/model ollama/qwen3:8b"})
            assert "Switched to ollama/qwen3:8b" in result["text"]
            closed = await asyncio.wait_for(pending, 5)
            assert closed["stopped"] is True
            status = await server.dispatch("status", {})
            assert status["model"]["model"] == "qwen3:8b"
        finally:
            await server.close()


async def test_cancel_closes_the_list_and_models_waits_for_a_task(tmp_path):
    listing = {("GET", "/v1/models"): model_list(["coder-small"])}
    async with ModelServer(listing) as local:
        server, capture = await server_for(tmp_path, config_text(("local", local.url)))
        try:
            pending = asyncio.create_task(server.dispatch("models", {"watch": True}))
            await capture.until(lambda menu: not menu["filling"])
            assert (await server.dispatch("cancel", {}))["cancelled"] is True
            result = await asyncio.wait_for(pending, 5)
            assert result["stopped"] is True
            with pytest.raises(GearFifthError, match="watch"):
                await server.dispatch("models", {"watch": "yes"})
            server.operation = asyncio.current_task()
            with pytest.raises(GearFifthError) as error:
                await server.dispatch("models", {})
            assert error.value.code == "busy"
            server.operation = None
        finally:
            await server.close()
