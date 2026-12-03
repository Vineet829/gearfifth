"""/model in the full-screen terminal: a list to choose from, driven by real keys.

The model lists come from loopback imitation servers; the chat model is an
offline provider, so no test sends a request beyond this machine.
"""

import asyncio
import inspect
import io
import json
import re
import threading
import time

import pytest
from loopback_models import ModelServer, chat_chunks, held, model_list, reply, served_in_thread
from test_terminal_interactive import SGR, PtyClient
from test_terminal_screen import APPROVAL_DRIVER

from gearfifth import model_setup
from gearfifth.commands import SessionCommands
from gearfifth.config import load_config
from gearfifth.model_setup import choose_session_model
from gearfifth.presentation import Presenter
from gearfifth.providers.presets import PRESET_KEY_VARIABLES
from gearfifth.providers.registry import describe_selection


@pytest.fixture(autouse=True)
def _only_the_tests_own_servers(monkeypatch):
    """No hosted service key from the environment, and no search of this computer's
    ports: the lists come from the test's loopback servers only."""
    for variable in PRESET_KEY_VARIABLES:
        monkeypatch.delenv(variable, raising=False)
    monkeypatch.setattr(model_setup, "default_local_candidates", lambda: [])
    monkeypatch.setattr(model_setup, "default_program_path", lambda: "")


PICKER_DRIVER = r"""
import json
import os
import sys
from pathlib import Path

config = Path(os.environ["HOME"]) / ".gearfifth" / "config.toml"
config.parent.mkdir(exist_ok=True)
config.write_text(CONFIG_TEXT)

import gearfifth.cli as cli
import gearfifth.model_setup as model_setup

# The search for servers running on this computer asks only the test's own servers.
model_setup.default_local_candidates = lambda: LOCAL_SERVERS
# Runtimes installed here are looked up only in the test's own folder, if any.
model_setup.default_program_path = lambda: PROGRAM_PATH

class OfflineProvider:
    def __init__(self, config):
        self.model = config["model"]["model"]
        self.provider = config["model"]["provider"]
    def info(self):
        return {"provider": self.provider, "model": self.model}
    def capabilities(self):
        return {"streaming": True, "tool_calls": True, "context_window": 100000}
    async def stream(self, request, cancel=None):
        with Path("requests.jsonl").open("a") as log:
            log.write(json.dumps({"model": self.model}) + "\n")
        if "slow" in str(request["messages"][-1]):
            yield {"type": "text_delta", "text": "STREAM_READY\n"}
            await cancel.wait()
        yield {"type": "text_delta", "text": f"ANSWERED_BY {self.model}\n"}
        yield {"type": "done", "stop": {"kind": "end_turn"}}

cli.create_provider = lambda config, **options: OfflineProvider(config)
sys.argv = ["gearfifth", "--mode", "build"] + json.loads(os.environ.get("TEST_GEARFIFTH_ARGS", "[]"))
cli.main()
"""


def picker_client(tmp_path, config, plain="", *, args=(), size=(100, 36), local=(), programs=""):
    """A terminal session whose user configuration is ``config``; the search for model
    servers on this computer asks only the ``(preset, endpoint)`` pairs in ``local``,
    and installed runtimes are looked for only in the folder ``programs``."""
    driver = PICKER_DRIVER.replace("CONFIG_TEXT", repr(config))
    driver = driver.replace("LOCAL_SERVERS", repr([tuple(pair) for pair in local]))
    driver = driver.replace("PROGRAM_PATH", repr(str(programs)))
    client = PtyClient(tmp_path, plain, args=args, driver=driver)
    client.resize(*size)
    return client


def servers_config(*servers, current="local/coder-small"):
    """A user configuration with one declared server per ``(name, url)``."""
    text = f'model = "{current}"\n'
    for name, url in servers:
        text += f'[providers.{name}]\npreset = "vllm"\nendpoint = "{url}/v1"\n'
    return text


# ------------------------------------------------- the command, with picker keys


class ListTerminal:
    """The full-screen terminal's choose(), with the keys given as steps on the picker.

    A step is a function of the picker; one that returns an awaitable is awaited.
    The picker is kept, as it was when it closed, in ``pickers``.
    """

    def __init__(self, *steps):
        self.screen, self.mode, self.active_cancel = object(), "build", None
        self.context_report = {"context_tokens": 5}
        self.steps, self.pickers = steps, []

    async def choose(self, picker):
        closed = asyncio.get_running_loop().create_future()
        picker.on_close = lambda value: None if closed.done() else closed.set_result(value)
        self.pickers.append(picker)
        for step in self.steps:
            outcome = step(picker)
            if inspect.isawaitable(outcome):
                await outcome
            if closed.done():
                break
        return await asyncio.wait_for(closed, 5)


def until(condition):
    async def wait(picker):
        async with asyncio.timeout(5):
            while not condition(picker):
                await asyncio.sleep(0.01)

    return wait


def values(picker):
    return [item.value for kind, item in picker.rows if kind == "choice"]


def lines(picker, width=100, height=30):
    return ["".join(part[1] for part in line).rstrip() for line in picker.render(width, height)[0]]


def session_commands(tmp_path, config_text, terminal):
    home = tmp_path / "home"
    (home / ".gearfifth").mkdir(parents=True)
    (home / ".gearfifth/config.toml").write_text(config_text)
    config = load_config(tmp_path, home=home)
    output = io.StringIO()
    switched = []

    async def switch(name):
        switched.append(name)
        chosen = choose_session_model(config, name)
        return {**describe_selection(chosen), "roles_cleared": False}

    commands = SessionCommands(
        None, config, None, None, Presenter(output=output), terminal, None, switch_model=switch
    )
    return commands, output, switched


SHORT = {("GET", "/v1/models"): model_list(["coder-small", "coder-large"], max_model_len=32768)}


async def test_the_list_starts_on_the_model_in_use_and_enter_switches_as_model_name(tmp_path):
    async with ModelServer(SHORT) as local:
        terminal = ListTerminal(
            until(lambda p: "local/coder-large" in values(p)),
            lambda p: p.move(1),
            lambda p: p.choose(),
        )
        commands, output, switched = session_commands(
            tmp_path, servers_config(("local", local.url)), terminal
        )
        await commands.run("/model")
    picker = terminal.pickers[0]
    assert picker.title == "Choose a model" and picker.current == "local/coder-small"
    assert switched == ["local/coder-large"]
    assert terminal.context_report == {}
    line = "Switched to local/coder-large. The session keeps this model when you resume it.\n"
    assert output.getvalue() == line
    # /model NAME prints the very same line.
    named, named_output, _ = session_commands(
        tmp_path / "named", servers_config(("local", "http://127.0.0.1:9")), ListTerminal()
    )
    await named.run("/model local/coder-large")
    assert named_output.getvalue() == line


async def test_the_current_model_is_marked_and_choosing_it_changes_nothing(tmp_path):
    async with ModelServer(SHORT) as local:
        terminal = ListTerminal(until(lambda p: len(values(p)) == 2), lambda p: p.choose())
        commands, output, switched = session_commands(
            tmp_path, servers_config(("local", local.url)), terminal
        )
        await commands.run("/model")
    shown = lines(terminal.pickers[0])
    assert "  ❯ 1. local/coder-small   vLLM · 32K context · in use" in shown
    assert "    2. local/coder-large   vLLM · 32K context" in shown
    assert switched == []
    assert output.getvalue() == "Already using local/coder-small; nothing changed.\n"
    assert terminal.context_report == {"context_tokens": 5}


@pytest.mark.parametrize("key", ["cancel", "escape-after-typing"])
async def test_closing_the_list_changes_nothing_and_says_so(tmp_path, key):
    steps = [lambda p: p.cancel()]
    if key == "escape-after-typing":
        steps = [lambda p: p.move(1), lambda p: p.type("large"), lambda p: p.cancel()]
    async with ModelServer(SHORT) as local:
        terminal = ListTerminal(*steps)
        commands, output, switched = session_commands(
            tmp_path, servers_config(("local", local.url)), terminal
        )
        await commands.run("/model")
    assert switched == []
    assert output.getvalue() == "Model unchanged: local/coder-small.\n"


async def test_several_servers_are_grouped_under_their_name_and_address(tmp_path):
    hosted_routes = {
        ("GET", "/v1/models"): reply(
            200,
            {
                "data": [
                    {"id": "vendor/tools-model", "context_length": 131072},
                    {"id": "vendor/chat-model", "supported_parameters": ["temperature"]},
                ]
            },
        )
    }
    async with ModelServer(SHORT) as local, ModelServer(hosted_routes) as hosted:
        terminal = ListTerminal(
            until(lambda p: len(values(p)) == 4), lambda p: p.type("chat"), lambda p: p.choose()
        )
        commands, output, switched = session_commands(
            tmp_path, servers_config(("local", local.url), ("hosted", hosted.url)), terminal
        )
        picker_rows = []
        first, *rest = terminal.steps
        terminal.steps = (first, lambda p: picker_rows.extend(lines(p)), *rest)
        expected = [
            f"  local · vLLM at {local.url}/v1",
            "  ❯ 1. local/coder-small           32K context · in use",
            "    2. local/coder-large           32K context",
            f"  hosted · vLLM at {hosted.url}/v1",
            "    3. hosted/vendor/chat-model    chat only",
            "    4. hosted/vendor/tools-model   128K context",
            "       Type a model name to use one not listed",
            "  ↑↓ move · PgUp PgDn page · Enter choose · 1-9 pick · type to narrow · Esc close",
        ]
        await commands.run("/model")
    # The server in use comes first; each heading is followed by a thin rule.
    assert [row.rstrip(" ─") for row in picker_rows[2:10]] == expected
    assert switched == ["hosted/vendor/chat-model"]


async def test_hundreds_of_models_are_all_listed_and_typing_finds_one(tmp_path):
    names = [f"vendor-{index // 50}/model-{index:03d}" for index in range(400)]
    routes = {("GET", "/v1/models"): model_list(names)}
    async with ModelServer(SHORT) as local, ModelServer(routes) as hosted:
        terminal = ListTerminal(
            until(lambda p: len(values(p)) == 402),
            lambda p: p.type("MODEL-37"),
            # The last row offers the name as typed; the last match is just above it.
            lambda p: p.last(),
            lambda p: p.move(-1),
            lambda p: p.choose(),
        )
        commands, output, switched = session_commands(
            tmp_path, servers_config(("local", local.url), ("hosted", hosted.url)), terminal
        )
        await commands.run("/model")
    picker = terminal.pickers[0]
    assert values(picker) == [f"hosted/vendor-7/model-37{digit}" for digit in range(10)]
    assert "10 of 402" in lines(picker)[0]
    assert switched == ["hosted/vendor-7/model-379"]


async def test_a_name_no_server_lists_is_used_as_typed(tmp_path):
    async with ModelServer(SHORT) as local:
        terminal = ListTerminal(
            until(lambda p: len(values(p)) == 2),
            lambda p: p.type("local/unlisted-7b"),
            lambda p: p.choose(),
        )
        commands, output, switched = session_commands(
            tmp_path, servers_config(("local", local.url)), terminal
        )
        await commands.run("/model")
    assert 'Use "local/unlisted-7b" as the exact model name' in "\n".join(
        lines(terminal.pickers[0])
    )
    assert switched == ["local/unlisted-7b"]
    assert "Switched to local/unlisted-7b." in output.getvalue()


async def test_a_slow_server_shows_it_is_fetching_and_closing_stops_waiting(tmp_path):
    release = threading.Event()
    slow_routes = {("GET", "/v1/models"): held(200, {"data": [{"id": "late"}]}, release)}
    try:
        async with ModelServer(SHORT) as local, ModelServer(slow_routes) as slow:
            seen = []
            terminal = ListTerminal(
                until(lambda p: "local/coder-large" in values(p)),
                lambda p: seen.extend(lines(p)),
                lambda p: p.move(1),
                lambda p: p.choose(),
            )
            commands, output, switched = session_commands(
                tmp_path, servers_config(("local", local.url), ("slow", slow.url)), terminal
            )
            started = asyncio.get_running_loop().time()
            await commands.run("/model")
            assert asyncio.get_running_loop().time() - started < 3
            assert slow.paths() == ["GET /v1/models"]  # Asked, and never answered.
            release.set()
    finally:
        release.set()
    assert "  Asking slow for its models…" in seen
    assert switched == ["local/coder-large"]


async def test_a_server_that_fails_gets_one_line_and_the_declared_models_stay(tmp_path):
    config = servers_config(("local", "http://127.0.0.1:9"), current="local/declared")
    config += "[providers.local.models.declared]\ncontext_window = 8192\n"
    config += '[providers.local.models.other]\nid = "other-id"\n'
    terminal = ListTerminal(
        until(lambda p: not any("Asking" in text for _, text in p.status)),
        lambda p: p.move(1),
        lambda p: p.choose(),
    )
    commands, output, switched = session_commands(tmp_path, config, terminal)
    await commands.run("/model")
    picker = terminal.pickers[0]
    assert values(picker) == ["local/declared", "local/other"]
    ((role, text),) = picker.status
    assert role == "warning" and text.startswith(
        "local: could not list models at http://127.0.0.1:9/v1"
    )
    assert switched == ["local/other"]


async def test_a_digit_chooses_its_row_at_once(tmp_path):
    async with ModelServer(SHORT) as local:
        terminal = ListTerminal(until(lambda p: len(values(p)) == 2), lambda p: p.key("2"))
        commands, output, switched = session_commands(
            tmp_path, servers_config(("local", local.url)), terminal
        )
        await commands.run("/model")
    assert switched == ["local/coder-large"]


@pytest.mark.parametrize("roles", [True, False])
async def test_the_configured_roles_are_listed_below_the_models_and_cannot_be_chosen(
    tmp_path, roles
):
    config = servers_config(("local", "http://127.0.0.1:9"), current="local/declared")
    config += "[providers.local.models.declared]\n"
    if roles:
        config += '[model_roles.reviewer]\nmodel = "local/reviewer-7b"\n'
        config += '[model_roles.planner]\nmodel = "local/planner-32b"\neffort = "low"\n'
    terminal = ListTerminal(
        until(lambda p: not any("Asking" in text for _, text in p.status)),
        lambda p: p.last(),
        lambda p: p.cancel(),
    )
    commands, output, switched = session_commands(tmp_path, config, terminal)
    await commands.run("/model")
    picker = terminal.pickers[0]
    shown = [line.rstrip(" ─") for line in lines(picker)]
    if roles:
        heading = shown.index("  Roles · choosing a model ends them for this session")
        assert shown[heading + 1 : heading + 3] == [
            # Each with the server its requests go to (B7-12).
            "    planner   local/planner-32b · effort low · local at http://127.0.0.1:9/v1",
            "    reviewer  local/reviewer-7b · local at http://127.0.0.1:9/v1",
        ]
    else:
        assert not any("Roles" in line for line in shown)
    # The last row that can be chosen is the one that offers a typed name.
    assert picker.rows[picker.cursor][0] == "hint"
    assert output.getvalue() == "Model unchanged: local/declared.\n"


NO_LIST = {("GET", "/v1/models"): reply(404, {"error": "not found"})}
ONE = {("GET", "/v1/models"): model_list(["bridge-model"])}


@pytest.mark.parametrize(
    "routes,line",
    [(NO_LIST, "local lists no other models."), (ONE, "local offers only this model.")],
)
async def test_a_server_with_no_list_or_one_model_still_offers_a_useful_list(
    tmp_path, routes, line
):
    async with ModelServer(routes) as local:
        terminal = ListTerminal(
            until(lambda p: not any("Asking" in text for _, text in p.status)),
            lambda p: p.type("other-model"),
            lambda p: p.choose(),
        )
        commands, output, switched = session_commands(
            tmp_path, servers_config(("local", local.url), current="local/bridge-model"), terminal
        )
        seen = []
        first, *rest = terminal.steps
        terminal.steps = (first, lambda p: seen.extend(lines(p)), *rest)
        await commands.run("/model")
    assert seen[1:6] == [
        "  Filter: type part of a name, or a whole model name",
        f"  {line}",
        "  ❯ 1. local/bridge-model   vLLM · in use",
        "       Type a model name to use one not listed",
        "  ↑↓ move · PgUp PgDn page · Enter choose · 1-9 pick · type to narrow · Esc close",
    ]
    assert switched == ["other-model"]


async def test_hosted_services_with_a_key_and_servers_running_here_are_listed_too(
    tmp_path, monkeypatch
):
    from hosted_reroute import reroute

    from gearfifth import credentials
    from gearfifth.providers.common import check_base_url
    from gearfifth.providers.presets import PRESETS

    for variable in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy", "ALL_PROXY"):
        monkeypatch.delenv(variable, raising=False)
    hosted_routes = {("GET", "/v1/models"): model_list(["deepseek-chat", "deepseek-coder"])}
    running = {("GET", "/v1/models"): model_list(["found-model"])}
    async with (
        ModelServer(SHORT) as local,
        ModelServer(hosted_routes) as hosted,
        ModelServer(running) as here,
    ):
        undo = reroute({check_base_url(PRESETS["deepseek"].endpoint): hosted.url + "/v1"})
        monkeypatch.setattr(
            model_setup, "default_local_candidates", lambda: [("sglang", here.url + "/v1")]
        )
        try:
            for choice, name in [(5, "found"), (3, "deepseek")]:
                terminal = ListTerminal(
                    until(
                        lambda p: (
                            len(values(p)) == 5
                            and not any(text.endswith("…") for _, text in p.status)
                        )
                    ),
                    lambda p, choice=choice: p.key(str(choice)),
                )
                commands, output, switched = session_commands(
                    tmp_path / name, servers_config(("local", local.url)), terminal
                )
                commands.config["home"] = str(tmp_path / name / "home")
                credentials.save_key("deepseek", "made-up-key", tmp_path / name / "home")
                seen = []
                first, *rest = terminal.steps
                terminal.steps = (first, lambda p: seen.extend(lines(p, 120)), *rest)
                await commands.run("/model")
                shown = [line.rstrip(" ─") for line in seen]
                assert "  sglang offers only this model." in shown
                assert "  deepseek · DeepSeek (saved key)" in shown
                assert f"  sglang · SGLang at {here.url}/v1 · running here, not set up yet" in shown
                assert "    5. sglang/found-model" in shown, shown
                assert "Choose a model" in shown[0] and "5 models" in shown[0]
                if name == "found":
                    assert switched == ["sglang/found-model"]
                    assert commands.config["providers"]["sglang"]["endpoint"] == here.url + "/v1"
                else:
                    assert switched == ["deepseek/deepseek-chat"]
                    assert "deepseek" in commands.config["providers"]
                assert output.getvalue().endswith(
                    "resume it. gearfifth connect saves it for new sessions.\n"
                )
        finally:
            undo()
    # The hosted service was asked with its saved key, at its own address only.
    assert hosted.requests[0].headers["authorization"] == "Bearer made-up-key"


OLLAMA_STATES = {
    ("GET", "/api/tags"): reply(200, {"models": [{"name": "coder:8b"}, {"name": "chat:3b"}]}),
    ("GET", "/api/ps"): reply(
        200,
        {"models": [{"name": "coder:8b", "context_length": 32768, "size": 100, "size_vram": 52}]},
    ),
    ("POST", "/api/show"): reply(200, {"capabilities": ["completion", "tools"]}),
}


async def test_a_model_s_state_and_runtimes_installed_but_not_running_are_shown(
    tmp_path, monkeypatch
):
    programs = tmp_path / "programs"
    programs.mkdir()
    # Looked up by name only, never run.
    (programs / "lms").write_text("#!/bin/sh\nexit 1\n")
    (programs / "lms").chmod(0o755)
    monkeypatch.setattr(model_setup, "default_program_path", lambda: str(programs))
    async with ModelServer(OLLAMA_STATES) as local:
        config = 'model = "local/coder:8b"\n[providers.local]\npreset = "ollama"\n'
        config += f'endpoint = "{local.url}/v1"\n'
        terminal = ListTerminal(
            until(lambda p: len(values(p)) == 2 and not p.status and p.pinned),
            lambda p: p.cancel(),
        )
        commands, output, switched = session_commands(tmp_path, config, terminal)
        seen = []
        first, *rest = terminal.steps
        terminal.steps = (first, lambda p: seen.extend(lines(p)), *rest)
        await commands.run("/model")
    shown = [line.rstrip(" ─") for line in seen]
    assert "  ❯ 1. local/coder:8b   Ollama · 32K context · loaded, 48% on the CPU · in use" in shown
    # Pinned directly under the filter, above the rows, as one plain sentence.
    assert shown[2] == "  LM Studio is installed but not running. Start it with: lms server start"
    assert output.getvalue() == "Model unchanged: local/coder:8b.\n"


def gateway_commands(tmp_path, terminal, url):
    """Commands of a session started with --provider anthropic --endpoint URL
    --api-key-env GW_KEY: an Anthropic kind of server at another address."""
    home = tmp_path / "home"
    (home / ".gearfifth").mkdir(parents=True)
    overrides = {
        "provider": "anthropic",
        "model": "claude-gateway",
        "endpoint": url,
        "api_key_env": "GW_KEY",
    }
    config = load_config(tmp_path, overrides, home=home)
    output = io.StringIO()

    async def switch(name):
        return {**describe_selection(choose_session_model(config, name)), "roles_cleared": False}

    commands = SessionCommands(
        None, config, None, None, Presenter(output=output), terminal, None, switch_model=switch
    )
    return commands, output


GATEWAY_LIST = {("GET", "/v1/models"): model_list(["claude-gateway", "claude-other"])}
GATEWAY_NO_LIST = {("GET", "/v1/models"): reply(404, {"error": "not found"})}
GATEWAY_REFUSES = {("GET", "/v1/models"): reply(401, {"error": "no list for this key"})}


def settled(picker):
    return not any(text.endswith("…") for _, text in picker.status)


@pytest.mark.parametrize("routes", [GATEWAY_LIST, GATEWAY_NO_LIST], ids=["list", "no-list"])
async def test_an_anthropic_server_at_another_address_is_asked_the_anthropic_way(
    tmp_path, monkeypatch, routes
):
    monkeypatch.setenv("GW_KEY", "made-up-key")
    async with ModelServer(routes) as gateway:
        terminal = ListTerminal(until(settled), lambda p: p.cancel())
        commands, output = gateway_commands(tmp_path, terminal, gateway.url)
        seen = []
        first, *rest = terminal.steps
        terminal.steps = (first, lambda p: seen.extend(lines(p)), *rest)
        await commands.run("/model")
    # As the chat requests are: the key in x-api-key, with the API version, at /v1/models.
    (request,) = gateway.requests
    assert request.path == "/v1/models"
    assert request.headers["x-api-key"] == "made-up-key"
    assert request.headers["anthropic-version"] == "2023-06-01"
    assert "authorization" not in request.headers
    shown = [line.rstrip(" ─") for line in seen]
    assert "  ❯ 1. claude-gateway   Anthropic · in use" in shown, shown
    if routes is GATEWAY_LIST:
        assert "    2. claude-other     Anthropic" in shown
        assert not terminal.pickers[0].status
    else:
        # No list at all: the model in use, and one dim line, never a warning.
        assert terminal.pickers[0].status == [("muted", "anthropic lists no other models.")]


@pytest.mark.parametrize("answered", [True, False])
async def test_a_refused_list_does_not_blame_a_key_that_already_works(
    tmp_path, monkeypatch, answered
):
    monkeypatch.setenv("GW_KEY", "made-up-key")
    async with ModelServer(GATEWAY_REFUSES) as gateway:
        terminal = ListTerminal(until(settled), lambda p: p.cancel())
        # The last task's report: a reply came, or nothing was asked yet.
        terminal.context_report = {"stop": "completed"} if answered else {}
        commands, output = gateway_commands(tmp_path, terminal, gateway.url)
        await commands.run("/model")
    ((role, text),) = terminal.pickers[0].status
    if answered:
        assert (role, text) == (
            "muted",
            "anthropic does not give a list of its models; the model in use works.",
        )
    else:
        assert role == "warning" and "check the key in GW_KEY" in text


@pytest.mark.parametrize("answer", ["listed", "not-listed"])
async def test_enter_on_a_name_waits_while_a_server_is_still_being_asked(tmp_path, answer):
    release = threading.Event()
    body = {"data": [{"id": "slow-only-model"}]} if answer == "listed" else {"data": []}
    slow_routes = {("GET", "/v1/models"): held(200, body, release)}
    key_lines = []
    try:
        async with ModelServer(SHORT) as local, ModelServer(slow_routes) as slow:

            def type_and_enter(p):
                p.type("slow-only")
                key_lines.append(lines(p)[-1])
                p.choose()  # Nothing matches yet: Enter waits for the list.
                key_lines.append(lines(p)[-1])
                assert not p.closed and p.deferred

            terminal = ListTerminal(
                until(lambda p: "local/coder-large" in values(p)),
                type_and_enter,
                lambda p: release.set(),
            )
            commands, output, switched = session_commands(
                tmp_path, servers_config(("local", local.url), ("slow", slow.url)), terminal
            )
            try:
                await commands.run("/model")
            finally:
                release.set()  # Before the servers close: a held answer would keep them.
    finally:
        release.set()
    assert "Enter waits: the list is still filling" in key_lines[0]
    assert "Enter chooses once the list is in" in key_lines[1]
    # Once the answer is in, the Enter that waited chooses: the match, or the name.
    assert switched == (["slow/slow-only-model"] if answer == "listed" else ["slow-only"])


async def test_reopening_shows_the_lists_at_once_and_asks_a_failed_server_again(tmp_path):
    flaky = {("GET", "/v1/models"): reply(401, {"error": "no"})}
    async with ModelServer(SHORT) as local, ModelServer(flaky) as down:
        firsts = []
        terminal = ListTerminal(
            lambda p: firsts.append(values(p)),
            until(lambda p: not any(text.endswith("…") for _, text in p.status)),
            lambda p: p.cancel(),
        )
        commands, output, switched = session_commands(
            tmp_path, servers_config(("local", local.url), ("down", down.url)), terminal
        )
        await commands.run("/model")
        await commands.run("/model")
    # The first opening waits for the list; the second shows it before anything is asked.
    assert firsts[0] == ["local/coder-small"]
    assert firsts[1] == ["local/coder-small", "local/coder-large"]
    assert not any("Asking local" in text for _, text in terminal.pickers[1].status)
    # Both lists are asked again behind the shown rows; the failed one each time.
    assert local.paths() == ["GET /v1/models"] * 2 and down.paths() == ["GET /v1/models"] * 2


@pytest.mark.parametrize("installed", [True, False])
async def test_the_plain_list_says_how_to_start_a_runtime_installed_here(
    tmp_path, monkeypatch, installed
):
    programs = tmp_path / "programs"
    programs.mkdir()
    if installed:
        (programs / "ollama").write_text("#!/bin/sh\nexit 1\n")  # never run
        (programs / "ollama").chmod(0o755)
    monkeypatch.setattr(model_setup, "default_program_path", lambda: str(programs))
    async with ModelServer(SHORT) as local:
        terminal = ListTerminal()
        terminal.screen = None
        commands, output, switched = session_commands(
            tmp_path, servers_config(("local", local.url)), terminal
        )
        await commands.run("/model")
    line = "Ollama is installed but not running. Start it with: ollama serve\n"
    assert (line in output.getvalue()) is installed


async def test_without_the_full_screen_model_still_numbers_the_list(tmp_path):
    async with ModelServer(SHORT) as local:
        terminal = ListTerminal()
        terminal.screen = None
        commands, output, switched = session_commands(
            tmp_path, servers_config(("local", local.url)), terminal
        )
        await commands.run("/model")
        await commands.run("/model 2")
    assert not terminal.pickers
    shown = output.getvalue()
    assert (
        "  1. local/coder-large (32768 tokens)\n  2. local/coder-small (32768 tokens, in use)"
        in shown
    )
    assert "Switch with /model NUMBER or /model NAME." in shown
    assert switched == ["local/coder-small"]


# ------------------------------------------------------- real keys in a real pty


def screen_text(client):
    return "\n".join(client.screen())


def journal(client):
    events = []
    for log in (client.home / ".gearfifth/sessions").glob("*.jsonl"):
        events += [json.loads(line)["kind"] for line in log.read_text().splitlines()]
    return events


def cursor_row(client):
    """The list row the cursor is on, as drawn, without the digit that chooses it."""
    rows = client.screen()
    # The list starts at its title; a message sent earlier also starts with "› ".
    top = next((i for i, row in enumerate(rows) if "── Choose a model" in row), 0)
    row = next((row.strip() for row in rows[top:] if row.startswith("  ❯ ")), "")
    return re.sub(r"^❯ (\d\. )? *", "❯ ", row)


def composer_row(client):
    """The draft's first row, while idle or while a task runs, as it reads without the
    message box's frame."""
    from test_terminal_interactive import message_text

    return message_text(client.screen())


def quit_session(client):
    """Clear the draft and quit, once no task runs.

    The idle footer is read from the screen capture, which is saved just after
    each redraw's bytes are sent. A caller that ran a task waits for the task's
    last text on the screen, not in the output: the output can show it while the
    capture is still the idle screen from before the task.
    """
    client.until_condition(lambda: re.match(r"  (?:ask|plan|build|tdd) › ", composer_row(client)))
    client.send("\x03/quit\r")
    client.until("Saved.")
    assert client.wait(10) == 0


@pytest.mark.parametrize("plain", ["", "no_color"])
def test_arrow_keys_and_enter_switch_the_model_and_the_next_task_uses_it(tmp_path, plain):
    with served_in_thread(SHORT) as (local,):
        client = picker_client(tmp_path, servers_config(("local", local.url)), plain)
        try:
            client.until("Tab mode")
            client.send("/model\r")
            client.until_condition(lambda: "local/coder-large" in screen_text(client))
            mark = len(client.output)
            assert cursor_row(client).startswith("❯ local/coder-small")
            assert "32K context · in use" in cursor_row(client)
            assert "Esc close" in client.screen()[-1] and "Enter choose" in client.screen()[-1]
            client.send("\x1b[B")
            client.until_condition(lambda: cursor_row(client).startswith("❯ local/coder-large"))
            client.send("\x1b[B")  # The last row: a name can be typed instead.
            client.until_condition(lambda: cursor_row(client).startswith("❯ Type a model name"))
            client.send("\x1b[B")  # Down from the last row wraps to the first.
            client.until_condition(lambda: cursor_row(client).startswith("❯ local/coder-small"))
            client.send("\x1b[A\x1b[A")  # Up from the first row wraps to the last.
            client.until_condition(lambda: cursor_row(client).startswith("❯ local/coder-large"))
            client.send("\r")
            client.until("Switched to local/coder-large. The session keeps this model")
            client.until_condition(lambda: "Tab mode" in client.screen()[-1])
            if plain:
                assert not SGR.search(bytes(client.output[mark:])), "Color escaped NO_COLOR"
            client.send("first task\r")
            # On the screen, so the idle check in quit_session reads a later screen.
            client.until_condition(lambda: "ANSWERED_BY coder-large" in screen_text(client))
            quit_session(client)
        finally:
            client.close()
    changes = [event for event in journal(client) if event["type"] == "model_changed"]
    assert [change["to"]["model"] for change in changes] == ["coder-large"]


def test_model_typed_key_by_key_and_enter_opens_the_list(tmp_path):
    with served_in_thread(SHORT) as (local,):
        client = picker_client(tmp_path, servers_config(("local", local.url)), size=(100, 30))
        try:
            client.until("Tab mode")
            for end in range(1, 7):
                # Each key is drawn before the next one comes, as a person types.
                client.send("/model"[end - 1])
                client.until_condition(lambda: composer_row(client).endswith("› " + "/model"[:end]))
            client.send("\r")
            client.until_condition(lambda: "local/coder-large" in screen_text(client))
            assert "Choose a model" in screen_text(client)
            client.send("\x1b")
            client.until("Model unchanged: local/coder-small.")
            quit_session(client)
        finally:
            client.close()


def test_a_digit_switches_and_model_names_drop_down_after_model_and_a_space(tmp_path):
    with served_in_thread(SHORT) as (local,):
        client = picker_client(tmp_path, servers_config(("local", local.url)), size=(100, 30))
        try:
            client.until("Tab mode")
            client.send("/model\r")
            client.until_condition(lambda: "2. local/coder-large" in screen_text(client))
            assert "1-9 pick" in client.screen()[-1]
            client.send("2")
            client.until("Switched to local/coder-large.")
            client.until_condition(lambda: "Tab mode" in client.screen()[-1])
            # After /model and a space, the names that contain the typed word drop down.
            client.send("/model SMALL")
            client.until_condition(
                lambda: (
                    composer_row(client).endswith("› /model SMALL")
                    and "local/coder-small" in screen_text(client)
                )
            )
            assert "local/coder-large" not in "\n".join(client.screen()[-6:])
            client.send("\x1b[B")  # Down highlights the name, and Enter takes it.
            client.until_condition(
                lambda: composer_row(client).endswith("/model local/coder-small")
            )
            client.send("\r")
            client.until("Switched to local/coder-small.")
            # A name no server lists, with no row highlighted, is sent as typed.
            client.send("/model local/unlisted-1b")
            client.until_condition(lambda: composer_row(client).endswith("unlisted-1b"))
            client.send("\r")
            client.until("Switched to local/unlisted-1b.")
            quit_session(client)
        finally:
            client.close()
    changes = [event for event in journal(client) if event["type"] == "model_changed"]
    assert [change["to"]["model"] for change in changes] == [
        "coder-large",
        "coder-small",
        "unlisted-1b",
    ]


# The real adapters, without an offline provider: requests reach the loopback
# servers as a session sends them. The key variable is set inside the session only.
REAL_DRIVER = PICKER_DRIVER.replace(
    "cli.create_provider = lambda config, **options: OfflineProvider(config)\n",
    'os.environ["GW_KEY"] = "made-up-key"\n',
)
GATEWAY_TEXT = [
    {"type": "message_start", "message": {"usage": {"input_tokens": 10, "output_tokens": 1}}},
    {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}},
    {
        "type": "content_block_delta",
        "index": 0,
        "delta": {"type": "text_delta", "text": "ANSWER_FROM_GATEWAY"},
    },
    {"type": "content_block_stop", "index": 0},
    {"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": {"output_tokens": 3}},
    {"type": "message_stop"},
]


def test_the_server_the_session_started_with_stays_in_the_list_after_a_switch(tmp_path):
    gateway_routes = {
        ("GET", "/v1/models"): reply(404, {"error": "not found"}),
        ("POST", "/v1/messages"): reply(200, GATEWAY_TEXT),
    }
    lab_routes = {
        ("GET", "/v1/models"): model_list(["beta-chat", "alpha"]),
        ("POST", "/v1/chat/completions"): reply(200, chat_chunks(text="ANSWER_FROM_LAB")),
    }
    with served_in_thread(gateway_routes, lab_routes) as (gateway, lab):
        config = f'[providers.lab]\npreset = "vllm"\nendpoint = "{lab.url}/v1"\n'
        args = ["--provider", "anthropic", "--model", "claude-gw", "--endpoint", gateway.url]
        client = PtyClient(
            tmp_path,
            args=[*args, "--api-key-env", "GW_KEY"],
            driver=REAL_DRIVER.replace("CONFIG_TEXT", repr(config))
            .replace("LOCAL_SERVERS", "[]")
            .replace("PROGRAM_PATH", repr("")),
        )
        client.resize(100, 30)
        try:
            client.until("Tab mode")
            client.send("first\r")
            client.until_condition(lambda: "ANSWER_FROM_GATEWAY" in screen_text(client))
            client.until_condition(lambda: "Tab mode" in client.screen()[-1])
            client.send("/model\r")
            client.until_condition(
                lambda: "lab/alpha" in screen_text(client) and "Asking" not in screen_text(client)
            )
            client.send("beta-chat\r")
            client.until("Switched to lab/beta-chat.")
            client.send("second\r")
            client.until_condition(lambda: "ANSWER_FROM_LAB" in screen_text(client))
            client.until_condition(lambda: "Tab mode" in client.screen()[-1])
            client.send("/model\r")
            client.until_condition(lambda: "Choose a model" in screen_text(client))
            # The lab list of this session shows at once, and the first server stays.
            assert "lab/alpha" in screen_text(client) and "Asking lab" not in screen_text(client)
            client.until_condition(
                lambda: (
                    "anthropic/claude-gw" in screen_text(client)
                    and "Asking" not in screen_text(client)
                )
            )
            assert f"anthropic · Anthropic at {gateway.url}" in screen_text(client)
            client.send("claude-gw\r")
            client.until("Switched to anthropic/claude-gw.")
            client.until_condition(lambda: "Tab mode" in client.screen()[-1])
            client.send("third\r")
            # The answer after the third task's own line: before that line is drawn, the
            # screen still shows the first answer, and quitting then can stop the task.
            client.until_condition(
                lambda: "ANSWER_FROM_GATEWAY" in screen_text(client).partition("› third")[2]
            )
            quit_session(client)
        finally:
            client.close()
        sent = [seen for seen in gateway.requests if seen.path == "/v1/messages"]
        # Back on the first server, with its key, as the session started.
        assert len(sent) == 2 and sent[-1].headers["x-api-key"] == "made-up-key"
        assert [seen.path for seen in lab.requests].count("/v1/chat/completions") == 1


FIFTEEN = {("GET", "/v1/models"): model_list([f"vendor/model-{i:02d}" for i in range(15)])}


def installed_programs(tmp_path, *names):
    """A folder with programs of these names on it; they are looked up, never run."""
    folder = tmp_path / "programs"
    folder.mkdir(exist_ok=True)
    for name in names:
        (folder / name).write_text("#!/bin/sh\nexit 1\n")
        (folder / name).chmod(0o755)
    return folder


@pytest.mark.parametrize("size", [(100, 30), (80, 24)], ids=["100x30", "80x24"])
def test_the_line_that_says_how_to_see_more_models_is_never_below_the_fold(tmp_path, size):
    with served_in_thread(FIFTEEN) as (hosted,):
        config = servers_config(("hosted", hosted.url), current="hosted/vendor/model-00")
        client = picker_client(
            tmp_path, config, size=size, programs=installed_programs(tmp_path, "ollama")
        )
        try:
            client.until("Tab mode")
            client.send("/model\r")
            client.until_condition(
                lambda: "15 models" in screen_text(client) and "Asking" not in screen_text(client)
            )
            line = "  Ollama is installed but not running. Start it with: ollama serve"
            client.until_condition(lambda: line in [row.rstrip() for row in client.screen()])
            rows = client.screen()
            top = next(i for i, row in enumerate(rows) if row.startswith("  ── Choose a model"))
            # Directly under the filter, with the rows of models scrolling beneath it.
            assert rows[top + 1].startswith("  Filter:") and rows[top + 2].rstrip() == line
            assert "↓" in rows[-1] and size[1] - top <= size[1] * 2 // 3
            client.send("\x1b[6~\x1b[6~")
            client.until_condition(lambda: "↑" in client.screen()[-1])
            assert client.screen()[top + 2].rstrip() == line
            client.send("\x1b")
            client.until("Model unchanged")
            quit_session(client)
        finally:
            client.close()


def test_a_runtime_that_starts_while_the_list_is_open_is_added_and_its_line_goes(tmp_path):
    started = threading.Event()
    runtime = {
        ("GET", "/api/version"): lambda _seen: (
            (200, {"version": "0.9"}) if started.is_set() else (404, {"error": "not yet"})
        ),
        ("GET", "/api/tags"): reply(200, {"models": [{"name": "qwen3:8b"}]}),
        ("GET", "/api/ps"): reply(200, {"models": []}),
        ("POST", "/api/show"): reply(200, {"capabilities": ["completion", "tools"]}),
    }
    with served_in_thread(SHORT, runtime) as (local, ollama):
        client = picker_client(
            tmp_path,
            servers_config(("local", local.url)),
            size=(100, 30),
            local=[("ollama", ollama.url + "/v1")],
            programs=installed_programs(tmp_path, "ollama"),
        )
        try:
            client.until("Tab mode")
            client.send("/model\r")
            line = "Ollama is installed but not running. Start it with: ollama serve"
            client.until_condition(lambda: line in screen_text(client))
            started.set()  # As if the user ran ollama serve in another terminal.
            client.until_condition(lambda: "ollama/qwen3:8b" in screen_text(client))
            client.until_condition(lambda: line not in screen_text(client))
            assert "running here, not set up yet" in screen_text(client)
            client.send("qwen3\r")
            client.until("Switched to ollama/qwen3:8b.")
            quit_session(client)
        finally:
            client.close()


def test_keys_go_only_to_the_list_and_the_draft_comes_back_as_it_was(tmp_path):
    with served_in_thread(SHORT) as (local,):
        client = picker_client(tmp_path, servers_config(("local", local.url)))
        try:
            client.until("Tab mode")
            # Typed ahead: these keys reach the composer before the list opens.
            client.send("/model\rkeep this draft")
            client.until_condition(lambda: "local/coder-large" in screen_text(client))
            assert "keep this draft" not in screen_text(client)
            # Keys that would change the mode, Ask or Auto, the draft, the history or
            # the scroll position if they reached the composer.
            for key in ("\t", "\x1b[Z", "\x04", "\x0a", "\x1b[5~", "\x15", "\x0b", "\x17"):
                client.send(key)
            for key in ("\x19", "\x01", "\x05", "\x1b[D", "\x1b[C", "\x11x", "\x1b[3~", "\x12"):
                client.send(key)
            client.send("\x1b[200~pasted\nsecond line\x1b[201~")
            client.until_condition(lambda: "Filter: xpasted" in screen_text(client))
            assert 'Use "xpasted" as the exact model name' in screen_text(client)
            client.send("\x1b")
            client.until("Model unchanged: local/coder-small.")
            client.until_condition(lambda: composer_row(client).endswith("keep this draft"))
            status = client.screen()[-1]
            assert "build ›" in composer_row(client) and status.startswith("  ask · "), status
            # An interrupt from outside closes the list as Ctrl-C does.
            client.send("\x03/model\r")
            client.until_condition(lambda: "Choose a model" in screen_text(client))
            client.process.send_signal(2)
            client.until_condition(lambda: screen_text(client).count("Model unchanged") == 2)
            client.send("/model\r")
            client.until_condition(lambda: "Choose a model" in screen_text(client))
            client.send("\x03")  # Ctrl-C closes it too.
            client.until_condition(lambda: screen_text(client).count("Model unchanged") == 3)
            quit_session(client)
        finally:
            client.close()
    assert not (client.project / "requests.jsonl").exists()
    kinds = [event["type"] for event in journal(client)]
    assert "model_changed" not in kinds and "policy_changed" not in kinds
    assert "mode_changed" not in kinds


def test_model_during_a_task_says_it_cannot_switch_now_and_keeps_the_draft(tmp_path):
    with served_in_thread(SHORT) as (local,):
        client = picker_client(tmp_path, servers_config(("local", local.url)))
        try:
            client.until("Tab mode")
            client.send("slow task\r")
            client.until("STREAM_READY")
            for command in ("/model", "/model local/coder-large"):
                client.send(command + "\r")
                client.until_condition(
                    lambda: (
                        "Not switched: a task is running" in client.screen()[-1]
                        and composer_row(client).endswith(command)
                    )
                )
                assert "Choose a model" not in screen_text(client)
                client.send("\x15")
                client.until_condition(lambda: "Add a correction" in composer_row(client))
            client.send("/model\x1b")
            client.until("cancelled")
            client.until_condition(lambda: composer_row(client).endswith("/model"))
            assert "Choose a model" not in screen_text(client)
            quit_session(client)
        finally:
            client.close()
    kinds = [event["type"] for event in journal(client)]
    assert "user_steering" not in kinds and "model_changed" not in kinds
    assert not local.paths()  # The list was never asked for.


def test_a_slow_server_shows_fetching_and_esc_closes_at_once(tmp_path):
    release = threading.Event()
    slow = {("GET", "/v1/models"): held(200, {"data": [{"id": "late"}]}, release)}
    try:
        with served_in_thread(SHORT, slow) as (local, late):
            config = servers_config(("local", local.url), ("slow", late.url))
            client = picker_client(tmp_path, config)
            try:
                client.until("Tab mode")
                client.send("/model\r")
                client.until_condition(
                    lambda: (
                        "Asking slow for its models…" in screen_text(client)
                        and "local/coder-large" in screen_text(client)
                    )
                )
                client.send("\x1b")
                client.until("Model unchanged: local/coder-small.")
                assert not release.is_set() and late.paths() == ["GET /v1/models"]
                release.set()
                quit_session(client)
            finally:
                client.close()
    finally:
        release.set()


def test_a_failing_server_gets_one_line_and_the_configured_models_stay_selectable(tmp_path):
    config = servers_config(("local", "http://127.0.0.1:9"), current="local/declared")
    config += "[providers.local.models.declared]\ncontext_window = 8192\n"
    config += '[providers.local.models.other]\nid = "other-id"\n'
    client = picker_client(tmp_path, config)
    try:
        client.until("Tab mode")
        client.send("/model\r")
        client.until_condition(lambda: "local: could not list models at" in screen_text(client))
        assert cursor_row(client).startswith("❯ local/declared")
        client.send("\x1b[B\r")
        client.until("Switched to local/other-id.")
        quit_session(client)
    finally:
        client.close()


def test_hundreds_of_models_narrow_as_you_type(tmp_path):
    names = [f"vendor-{index // 50}/model-{index:03d}" for index in range(400)]
    with served_in_thread(SHORT, {("GET", "/v1/models"): model_list(names)}) as (local, hosted):
        config = servers_config(("local", local.url), ("hosted", hosted.url))
        client = picker_client(tmp_path, config)
        try:
            client.until("Tab mode")
            client.send("/model\r")
            client.until_condition(lambda: "402 models" in screen_text(client))
            client.send("MODEL-37")
            client.until_condition(lambda: "10 of 402" in screen_text(client))
            assert cursor_row(client).startswith("❯ hosted/vendor-7/model-370")
            client.send("\x7f\x7f\x7f")
            client.until_condition(lambda: "Filter: MODEL" in screen_text(client))
            client.until_condition(lambda: "400 of 402" in screen_text(client))
            client.send("-379\r")
            client.until("Switched to hosted/vendor-7/model-379.")
            quit_session(client)
        finally:
            client.close()


SIZES = [(columns, rows) for columns in (40, 80, 120, 220) for rows in (12, 24, 60)]


def test_the_list_follows_every_size_and_keeps_its_key_line(tmp_path):
    names = [f"vendor/model-{index:03d}" for index in range(120)]
    with served_in_thread(SHORT, {("GET", "/v1/models"): model_list(names)}) as (local, hosted):
        config = servers_config(("local", local.url), ("hosted", hosted.url))
        client = picker_client(tmp_path, config)
        try:
            client.until("Tab mode")
            client.send("/model\r")
            client.until_condition(lambda: "122 models" in screen_text(client))
            client.send("\x1b[6~")  # A page down, so the list is scrolled.
            for columns, rows in SIZES:
                client.resize(columns, rows)
                client.process.send_signal(28)  # SIGWINCH

                def laid_out():
                    screen = client.screen()
                    return (
                        len(screen) == rows
                        and all(len(row) == columns for row in screen)
                        and "Esc close" in screen[-1]
                    )

                client.until_condition(laid_out)
                screen = client.screen()
                picker = [row for row in screen if row.startswith("  ── Choose a model")]
                assert len(picker) == 1, screen
                top = screen.index(picker[0])
                # Two thirds of the rows at most, and the cursor's row in view.
                assert rows - top <= rows * 2 // 3, screen
                assert cursor_row(client).startswith("❯ ")
                assert all(row.rstrip() == row[: len(row.rstrip())] for row in screen)
            client.send("\x1b")
            client.until("Model unchanged")
            quit_session(client)
        finally:
            client.close()


def test_plain_terminals_keep_the_numbered_list(tmp_path):
    with served_in_thread(SHORT) as (local,):
        client = picker_client(tmp_path, servers_config(("local", local.url)), "dumb")
        try:
            client.until("build › ")
            client.send("/model\r")
            client.until("Switch with /model NUMBER or /model NAME.")
            shown = SGR.sub(b"", client.output).decode(errors="replace")
            assert "1. local/coder-large (32768 tokens)" in shown
            assert "Choose a model" not in shown
            client.send("/model 1\r")
            client.until("Switched to local/coder-large.")
            client.send("/quit\r")
            client.until("Saved.")
            assert client.wait(10) == 0
        finally:
            client.close()


def test_a_stop_signal_while_the_list_is_open_saves_and_exits_with_the_signal(tmp_path):
    with served_in_thread(SHORT) as (local,):
        client = picker_client(tmp_path, servers_config(("local", local.url)))
        try:
            client.until("Tab mode")
            client.send("/model\r")
            client.until_condition(lambda: "local/coder-large" in screen_text(client))
            client.process.send_signal(15)
            assert client.wait(10) == 128 + 15
            output = SGR.sub(b"", client.output).decode(errors="replace")
            assert "Saved. Continue with:" in output
            assert "\x1b[?1049l" in output  # The alternate screen was left.
        finally:
            client.close()
    assert "model_changed" not in [event["type"] for event in journal(client)]


def test_model_at_an_open_question_says_to_answer_first_and_keeps_the_draft(tmp_path):
    client = PtyClient(tmp_path, driver=APPROVAL_DRIVER)
    try:
        client.until("Tab mode")
        client.send("Write the file\r")
        client.until("PREPARING_APPROVAL")
        client.send("/model")
        client.until_condition(lambda: composer_row(client).endswith("/model"))
        (client.project / "ask").touch()
        # The box takes the composer's place; the draft waits behind it, unchanged.
        client.until_condition(lambda: "Create result.txt?" in screen_text(client))
        time.sleep(0.45)  # A key pressed sooner is ignored (terminal_approval.AnswerGuard).
        client.send("n")
        client.until_condition(lambda: "Say what to do instead" in screen_text(client))
        client.send("/model\r")
        client.until_condition(
            lambda: "Not switched: answer the question first." in client.screen()[-1]
        )
        assert "Choose a model" not in screen_text(client)
        assert not (client.project / "result.txt").exists()
        client.send("\x15\r")  # an empty Enter declines
        client.until("APPROVAL_TASK_FINISHED")
        client.until_condition(lambda: composer_row(client).endswith("/model"))
        quit_session(client)
    finally:
        client.close()
    assert "model_changed" not in [event["type"] for event in journal(client)]


def test_a_plain_terminal_does_not_send_model_as_a_task_update(tmp_path):
    with served_in_thread(SHORT) as (local,):
        client = picker_client(tmp_path, servers_config(("local", local.url)), "dumb")
        try:
            client.until("build › ")
            client.send("slow task\r")
            client.until("STREAM_READY")
            client.send("/model local/coder-large\r")
            client.until("Not switched: a task is running.")
            client.send("\x1b")
            client.until("build › ", after=len(client.output))
            client.send("\x15/quit\r")
            client.until("Saved.")
            assert client.wait(10) == 0
        finally:
            client.close()
    kinds = [event["type"] for event in journal(client)]
    assert "user_steering" not in kinds and "model_changed" not in kinds


def test_a_digit_typed_ahead_of_the_menu_chooses_nothing(tmp_path):
    """The digit arrives with the Enter of /model: it was typed before the list
    could be read, so it chooses nothing; as other typed-ahead text, it is the draft."""
    with served_in_thread(SHORT) as (local,):
        client = picker_client(tmp_path, servers_config(("local", local.url)), size=(100, 30))
        try:
            client.until("Tab mode")
            client.send("/model\r2")
            client.until_condition(lambda: "2. local/coder-large" in screen_text(client))
            time.sleep(0.5)
            assert "Switched to" not in screen_text(client)
            client.send("2")  # read, then pressed
            client.until("Switched to local/coder-large.")
            client.until_condition(lambda: composer_row(client) == "  build › 2")
            client.send("\x15")
            quit_session(client)
        finally:
            client.close()
