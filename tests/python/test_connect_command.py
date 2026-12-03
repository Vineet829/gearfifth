"""gearfifth connect and /connect: choose a service, paste its key, check it, choose a model.

Every service here is a loopback imitation from loopback_models, which refuses
any request without the right key. A hosted service is reached at its own
address, as users connect it: hosted_reroute answers that address from a
loopback server, and refuses every other address, so no request leaves this
machine. A server declared under [providers] is declared at a loopback address.
What the next session does with a saved key is checked with the real key lookup
and the real model adapters. Keys are made-up strings. A test that types a key
looks for it afterwards in what was shown and in every file the run left behind:
only the saved-keys file may hold it.
"""

import asyncio
import dataclasses
import fcntl
import inspect
import io
import json
import os
import pty
import re
import select
import shutil
import signal
import socket
import stat
import struct
import subprocess
import sys
import tempfile
import termios
import threading
import time
from pathlib import Path

import pytest
from hosted_reroute import reroute
from loopback_models import ModelServer, chat_chunks, held, model_list, reply, served_in_thread
from test_terminal_screen import APPROVAL_DRIVER

from gearfifth import credentials
from gearfifth.commands import COMMANDS, SessionCommands, help_text
from gearfifth.config import load_config
from gearfifth.connect_command import (
    BUSY_LINE,
    HOSTED_ORDER,
    PLAIN_LINE,
    Flow,
    Lines,
    final_lines,
    forget_text,
    list_text,
    services,
)
from gearfifth.model_setup import choose_session_model
from gearfifth.presentation import Presenter
from gearfifth.protocol import GearFifthError
from gearfifth.providers import create_provider
from gearfifth.providers.common import check_base_url
from gearfifth.providers.presets import PRESETS
from gearfifth.providers.registry import describe_selection
from gearfifth.terminal_picker import Field, Picker

KEY = "sk-test-made-up-4f7a1c9e0b2d"
WRONG = "sk-test-wrong-key-00000000"
FEW = ["vendor-a/large-coder", "vendor-a/small-coder", "vendor-b/chat-model"]
MANY = [f"vendor-{index // 50}/model-{index:03d}" for index in range(400)]
REFUSING = {("GET", "/v1/models"): reply(401, {"error": {"message": "invalid key"}})}
SGR = re.compile(rb"\x1b\[[0-9;:?]*[A-Za-z]")
# Set to a folder to save the rendered screens of the session flow there.
SCREENS = os.environ.get("GEARFIFTH_CONNECT_SCREENS")
HELPERS = str(Path(__file__).resolve().parent)


def carries(seen, key) -> bool:
    """Whether a request carries ``key``, as a bearer token or in a key header."""
    headers = seen.headers
    return headers.get("authorization") == f"Bearer {key}" or key in (
        headers.get("x-api-key"),
        headers.get("x-api-token"),
    )


def authorized(names, key=KEY):
    """A model list, and chat replies that name the model, for requests that carry
    ``key``; 401 for any other."""

    def listing(seen):
        if not carries(seen, key):
            return 401, {"error": {"message": "invalid key"}}
        return 200, {"object": "list", "data": [{"id": name} for name in names]}

    def chat(seen):
        if not carries(seen, key):
            return 401, {"error": {"message": "invalid key"}}
        return 200, chat_chunks(text=f"ANSWERED_BY {seen.body['model']}\n")

    return {("GET", "/v1/models"): listing, ("POST", "/v1/chat/completions"): chat}


def hosted_address(name: str) -> str:
    return check_base_url(PRESETS[name].endpoint)


@pytest.fixture
def hosted(monkeypatch):
    """``hosted(name, url)`` answers the hosted service ``name``'s own address from the
    loopback server at ``url``; every other address but this computer is refused."""
    for variable in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy", "ALL_PROXY"):
        monkeypatch.delenv(variable, raising=False)
    routes = {}
    undo = reroute(routes)

    def route(name, url):
        routes[hosted_address(name)] = url + "/v1"

    try:
        yield route
    finally:
        undo()


async def next_session(home, environ=None, **overrides) -> str:
    """What the model of the next start answers to one message, with the real key
    lookup and adapter; a server that refuses the key raises ``GearFifthError``."""
    config = load_config(home, overrides, home=home)
    config["home"] = str(home)
    provider = create_provider(config, env=(environ or {}).get)
    request = {
        "model": config["model"]["model"],
        "system": "be brief",
        "messages": [{"role": "user", "content": [{"type": "text", "text": "hi"}]}],
        "tools": [],
    }
    events = [event async for event in provider.stream(request)]
    return "".join(event.get("text", "") for event in events if event["type"] == "text_delta")


def closed_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def make_home(tmp_path, providers, extra=""):
    """A home whose configuration declares each (name, url) at a loopback address."""
    home = tmp_path / "home"
    (home / ".gearfifth").mkdir(parents=True, exist_ok=True)
    # Private, as Gear Fifth creates it: a wider folder is tightened and said so once.
    (home / ".gearfifth").chmod(0o700)
    text = extra + "".join(
        f'[providers.{name}]\nendpoint = "{url}/v1"\n' for name, url in providers.items()
    )
    (home / ".gearfifth/config.toml").write_text(text)
    return home


def config_of(home):
    return load_config(home, home=home)


def leaks(root: Path, key: str = KEY) -> list[Path]:
    """Every file under ``root`` that holds ``key``, except the saved-keys file."""
    allowed = {path for path in root.rglob("credentials.json")}
    return [
        path
        for path in root.rglob("*")
        if path.is_file() and path not in allowed and key.encode() in path.read_bytes()
    ]


class Script:
    """Scripted answers for ``Lines``; ``secret`` marks the prompts read without echo."""

    def __init__(self, *answers):
        self.answers, self.prompts, self.said = list(answers), [], []

    async def ask(self, prompt):
        self.prompts.append(prompt)
        return self.answers.pop(0)

    async def secret(self, prompt):
        self.prompts.append("(hidden) " + prompt)
        return self.answers.pop(0)

    def say(self, line):
        self.said.append(line)

    def ui(self):
        return Lines(self.ask, self.secret, self.say)

    def text(self):
        return "\n".join(self.said + self.prompts)


async def connect(home, script, *, service=None, **options):
    flow = Flow(script.ui(), home, config_of(home), environ={}, **options)
    return await flow.run(service)


# ------------------------------------------------------------- the saved keys


def test_saved_keys_live_in_one_private_file_and_can_be_replaced_and_forgotten(tmp_path):
    assert (
        credentials.saved_services(tmp_path) == [] and credentials.saved_key("a", tmp_path) is None
    )
    path = credentials.save_key("openrouter", "first-made-up", tmp_path)
    credentials.save_key("groq", "second-made-up", tmp_path)
    assert credentials.save_key("openrouter", "third-made-up", tmp_path) == path
    assert path.parent == tmp_path / ".gearfifth"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
    assert credentials.saved_key("openrouter", tmp_path) == "third-made-up"
    assert credentials.saved_services(tmp_path) == ["groq", "openrouter"]
    assert credentials.forget_key("groq", tmp_path) is True
    assert credentials.forget_key("groq", tmp_path) is False
    assert credentials.saved_services(tmp_path) == ["openrouter"]
    assert not list(path.parent.glob(".*.tmp"))


# ------------------------------------------------------------ the shell's flow


async def test_a_pasted_key_is_checked_once_saved_privately_and_the_model_choice_kept(
    tmp_path, hosted
):
    async with ModelServer(authorized(FEW)) as server:
        hosted("openrouter", server.url)
        home = make_home(tmp_path, {"lab": "http://127.0.0.1:9"})
        before = (home / ".gearfifth/config.toml").read_text()
        # Surrounding whitespace is dropped; Enter takes the suggested model.
        script = Script("3", f"  {KEY}\t ", "")
        result = await connect(home, script)
        assert [seen.path for seen in server.requests] == ["/v1/models"]
        # The next start sends the saved key to OpenRouter's own address.
        assert await next_session(home) == "ANSWERED_BY vendor-a/large-coder\n"
    assert server.requests[0].headers["authorization"] == f"Bearer {KEY}"
    assert carries(server.requests[1], KEY) and server.requests[1].path == "/v1/chat/completions"
    assert script.prompts[1] == "(hidden) Key (Enter stops): "
    assert result.reference == "openrouter/vendor-a/large-coder"
    assert result.endpoint == hosted_address("openrouter")
    assert credentials.saved_key("openrouter", home) == KEY
    config = config_of(home)
    assert config["model"]["provider"] == "openrouter"
    assert config["model"]["model"] == "vendor-a/large-coder"
    after = (home / ".gearfifth/config.toml").read_text()
    assert after.startswith('model = "openrouter/vendor-a/large-coder"\n') and before in after
    lines = final_lines(result, home)
    assert lines == [
        "Connected to OpenRouter. Model in use: openrouter/vendor-a/large-coder",
        "The key is kept in ~/.gearfifth/credentials.json; "
        "gearfifth connect --forget openrouter removes it.",
    ]
    assert KEY not in script.text() + "\n".join(lines)
    assert leaks(tmp_path) == []


async def test_the_list_names_the_services_the_most_used_first_and_marks_connected_ones(
    tmp_path,
):
    home = make_home(tmp_path, {})
    credentials.save_key("openrouter", KEY, home)
    rows = services(config_of(home), {"OPENAI_API_KEY": "made-up", "GROQ_API_KEY": "  "}, home)
    assert [row.name for row in rows] == list(HOSTED_ORDER)
    assert [row.label for row in rows][:3] == ["Anthropic", "OpenAI", "OpenRouter"]
    marked = {row.name: row.how() for row in rows if row.connected}
    # A variable that holds only spaces is not set.
    assert marked == {"openai": "OPENAI_API_KEY", "openrouter": "saved key"}
    script = Script("")
    flow = Flow(script.ui(), home, config_of(home), environ={"OPENAI_API_KEY": "made-up"})
    assert await flow.run() is None
    listed = "\n".join(script.said)
    assert "   2. OpenAI" in listed and "connected · OPENAI_API_KEY" in listed
    assert "connected · saved key" in listed and "made-up" not in listed
    assert listed.index("Hugging Face") < listed.index("   9. A model on this computer")
    assert "  10. Another address" in listed


async def test_a_refused_key_is_said_in_one_line_and_asked_again_and_nothing_is_saved(
    tmp_path, hosted
):
    async with ModelServer(REFUSING) as server:
        hosted("groq", server.url)
        home = make_home(tmp_path, {})
        before = (home / ".gearfifth/config.toml").read_text()
        script = Script("groq", WRONG, KEY, "")
        assert await connect(home, script) is None
    assert len(server.requests) == 2
    assert script.said.count("Groq did not accept this key.") == 2
    assert script.prompts.count("(hidden) Key (Enter stops): ") == 3
    assert not (home / ".gearfifth/credentials.json").exists()
    assert (home / ".gearfifth/config.toml").read_text() == before
    assert leaks(tmp_path) == [] and leaks(tmp_path, WRONG) == []


async def test_an_unreachable_service_offers_to_save_the_key_without_the_check(tmp_path, hosted):
    hosted("deepseek", f"http://127.0.0.1:{closed_port()}")
    home = make_home(tmp_path, {})
    script = Script("deepseek", KEY, "n", KEY, "y", "deepseek-chat")
    result = await connect(home, script)
    text = "\n".join(script.said)
    assert f"Could not check the key: could not list models at {hosted_address('deepseek')}" in text
    assert script.prompts.count("Save the key without checking it? [y/N]: ") == 2
    assert "Type the model's name as DeepSeek knows it." in text
    assert result.reference == "deepseek/deepseek-chat"
    assert credentials.saved_key("deepseek", home) == KEY
    assert leaks(tmp_path) == []


async def test_a_service_that_does_not_answer_is_given_up_on_at_the_deadline(tmp_path, hosted):
    release = threading.Event()
    async with ModelServer({("GET", "/v1/models"): held(200, {"data": []}, release)}) as server:
        hosted("together", server.url)
        home = make_home(tmp_path, {})
        script = Script("together", KEY, "", "")
        try:
            assert await connect(home, script, timeout=0.3) is None
        finally:
            release.set()
    assert "Could not check the key" in "\n".join(script.said)
    assert not (home / ".gearfifth/credentials.json").exists()


async def test_hundreds_of_models_narrow_as_you_type_and_a_number_picks_from_them(tmp_path, hosted):
    async with ModelServer(authorized(MANY)) as server:
        hosted("together", server.url)
        home = make_home(tmp_path, {})
        script = Script("Together AI", KEY, "model-37", "2")
        result = await connect(home, script)
    text = "\n".join(script.said)
    assert "  … and 380 more; type part of a name to narrow." in text
    assert 'Choose a model on Together AI: 10 match "model-37"' in text
    assert result.reference == "together/vendor-7/model-371"


async def test_a_model_name_nothing_lists_is_taken_only_when_confirmed(tmp_path, hosted):
    async with ModelServer(authorized(FEW)) as server:
        hosted("openrouter", server.url)
        home = make_home(tmp_path, {})
        script = Script("openrouter", KEY, "vendor-z/unlisted", "n", "vendor-z/unlisted", "y")
        result = await connect(home, script)
    assert (
        script.prompts.count(
            'No listed model matches "vendor-z/unlisted". Use it as the exact name? [y/N]: '
        )
        == 2
    )
    assert result.reference == "openrouter/vendor-z/unlisted"


@pytest.mark.parametrize(
    "answers",
    [[""], [None], ["3", ""], ["3", None], ["3", KEY, None], ["3", KEY, "model-x", None]],
    ids=["service-enter", "service-end", "key-enter", "key-end", "model-end", "confirm-end"],
)
async def test_stopping_at_any_step_saves_nothing(tmp_path, hosted, answers):
    async with ModelServer(authorized(FEW)) as server:
        hosted("openrouter", server.url)
        home = make_home(tmp_path, {"lab": "http://127.0.0.1:9"})
        before = (home / ".gearfifth/config.toml").read_text()
        assert await connect(home, Script(*answers)) is None
    assert not (home / ".gearfifth/credentials.json").exists()
    assert (home / ".gearfifth/config.toml").read_text() == before


async def test_a_key_with_spaces_or_other_characters_is_refused_before_any_request(
    tmp_path, hosted
):
    async with ModelServer(authorized(FEW)) as server:
        hosted("openrouter", server.url)
        home = make_home(tmp_path, {})
        script = Script("3", "Bearer " + KEY, KEY + "é", KEY, "")
        assert (await connect(home, script)).reference == "openrouter/vendor-a/large-coder"
    assert len(server.requests) == 1
    assert (
        script.said.count("A key is one word of letters, digits and signs; paste the key alone.")
        == 2
    )


async def test_a_failed_save_keeps_the_earlier_key(tmp_path, hosted, monkeypatch):
    def full(*args, **kwargs):
        raise OSError(28, "No space left on device")

    async with ModelServer(authorized(FEW)) as server:
        hosted("openrouter", server.url)
        home = make_home(tmp_path, {"lab": "http://127.0.0.1:9"})
        credentials.save_key("openrouter", "earlier-made-up", home)
        # The configuration cannot be written once the new key is saved.
        monkeypatch.setattr("gearfifth.connect_command.save_choice", full)
        with pytest.raises(OSError, match="No space left"):
            await connect(home, Script("3", "2", KEY, ""))
    assert credentials.saved_key("openrouter", home) == "earlier-made-up"
    assert leaks(tmp_path) == []


async def test_model_roles_left_on_the_earlier_server_are_removed_on_enter(tmp_path, hosted):
    earlier = (
        'model = "start/m-old"\n[model_roles.helper]\nmodel = "m-old"\n'
        '[providers.start]\nendpoint = "http://127.0.0.1:9/v1"\n'
    )
    async with ModelServer(authorized(FEW)) as server:
        hosted("openrouter", server.url)
        home = make_home(tmp_path, {}, earlier)
        script = Script("openrouter", KEY, "", "")
        result = await connect(home, script)
    text = "\n".join(script.said)
    # The file names the role by its Gear Fifth 0.3.0 name; it is told by its name now.
    assert "Your model role subagent was set for your earlier server" in text
    assert "If kept, it would not use vendor-a/large-coder." in text
    assert "   1. Remove it\n   2. Keep it" in text and script.prompts[-1] == "Answer [1]: "
    assert config_of(home)["model_roles"] == {}
    lines = final_lines(result, home)
    assert len(lines) == 3
    assert lines[2] == "Removed the model role subagent, which was set for your earlier server."


async def test_a_model_on_this_computer_and_another_address_need_no_key(tmp_path):
    routes = {("GET", "/v1/models"): model_list(["local-a", "local-b"], max_model_len=32768)}
    async with ModelServer(routes) as local:
        home = make_home(tmp_path, {})
        endpoint = local.url + "/v1"
        script = Script("9", "", "2")
        result = await connect(home, script, candidates=[("vllm", endpoint)])
        assert result.reference == "vllm/local-b" and result.key_file is None
        assert f"1. vLLM {endpoint}" in " ".join("\n".join(script.said).split())
        assert final_lines(result, home) == [
            f"Connected to vLLM at {endpoint}. Model in use: vllm/local-b"
        ]
        script = Script("Another address", "ftp://nowhere", endpoint, "")
        result = await connect(home, script)
        assert result.reference.endswith("/local-a") and result.key_file is None
        assert "The endpoint must start with https://, or http:// for a local server" in script.said
    assert not (home / ".gearfifth/credentials.json").exists()
    assert all("authorization" not in seen.headers for seen in local.requests)


async def test_connect_names_a_service_directly_and_a_declared_server_by_its_name(tmp_path):
    async with ModelServer(authorized(FEW)) as server:
        home = make_home(tmp_path, {"lab": server.url})
        script = Script(KEY, "2")
        result = await connect(home, script, service="lab")
        assert f"Paste your lab API key for {server.url}/v1." in script.said[1]
        # The next start sends it: a declared server's saved key goes to its address.
        assert await next_session(home) == "ANSWERED_BY vendor-a/small-coder\n"
    assert result.reference == "lab/vendor-a/small-coder"
    assert credentials.saved_key("lab", home) == KEY
    assert [carries(seen, KEY) for seen in server.requests] == [True, True]


# ------------------------------- what gearfifth setup did, which connect does now

VARIABLE_NOTE = (
    "OPENROUTER_API_KEY is set, so Gear Fifth uses that key and saves none. To save a "
    "key instead, unset OPENROUTER_API_KEY and connect again."
)


async def test_a_service_whose_key_variable_is_set_connects_with_it_and_saves_no_key(
    tmp_path, hosted
):
    async with ModelServer(authorized(FEW, OLD)) as server:
        hosted("openrouter", server.url)
        home = make_home(tmp_path, {"lab": "http://127.0.0.1:9"})
        before = (home / ".gearfifth/config.toml").read_text()
        environ = {"OPENROUTER_API_KEY": OLD}
        script = Script("3", "")
        result = await Flow(script.ui(), home, config_of(home), environ=environ).run()
        assert await next_session(home, environ) == "ANSWERED_BY vendor-a/large-coder\n"
        # Named on the command line, it does the same.
        named = Script("")
        again = await Flow(named.ui(), home, config_of(home), environ=environ).run("openrouter")
    assert script.prompts == ["Provider (a number or a name; Enter stops): ", "Model [1]: "]
    assert VARIABLE_NOTE in script.said and named.prompts == ["Model [1]: "]
    assert result.reference == again.reference == "openrouter/vendor-a/large-coder"
    assert carries(server.requests[0], OLD)
    assert not (home / ".gearfifth/credentials.json").exists()
    assert before in (home / ".gearfifth/config.toml").read_text()
    assert final_lines(result, home) == [
        "Connected to OpenRouter. Model in use: openrouter/vendor-a/large-coder",
        "The key comes from OPENROUTER_API_KEY; none is saved.",
    ]


async def test_a_saved_key_is_used_without_pasting_or_replaced_on_request(tmp_path, hosted):
    async with ModelServer(authorized(FEW)) as server:
        hosted("openrouter", server.url)
        home = make_home(tmp_path, {})
        credentials.save_key("openrouter", WRONG, home)
        # The saved key is refused: the list says so, and nothing is saved.
        refused = Script("3", "", "")
        assert await connect(home, refused) is None
        assert (
            "OpenRouter did not accept the saved key; connect again and choose Paste a new key."
            in refused.said
        )
        replaced = Script("3", "2", KEY, "")
        result = await connect(home, replaced)
        assert credentials.saved_key("openrouter", home) == KEY
        used = Script("3", "", "2")
        result = await connect(home, used)
    assert "A key is saved for OpenRouter" in used.said
    assert "   1. Use the saved key\n   2. Paste a new key" in "\n".join(used.said)
    assert used.prompts == [
        "Provider (a number or a name; Enter stops): ",
        "Key [1]: ",
        "Model [1]: ",
    ]
    assert replaced.prompts[2] == "(hidden) Key (Enter stops): "
    assert result.reference == "openrouter/vendor-a/small-coder"
    assert credentials.saved_key("openrouter", home) == KEY
    assert carries(server.requests[-1], KEY) and leaks(tmp_path) == []
    assert leaks(tmp_path, WRONG) == []


@pytest.mark.parametrize("state", ["link", "dangling", "damaged"])
async def test_connect_says_before_any_question_that_it_cannot_save(tmp_path, state):
    """The checks of the save come first, so no answer is asked for in vain."""
    home = make_home(tmp_path, {})
    path = home / ".gearfifth/config.toml"
    path.unlink()
    if state == "link":
        (tmp_path / "dotfiles.toml").write_text('model = "x"\n')
        path.symlink_to(tmp_path / "dotfiles.toml")
    elif state == "dangling":
        path.symlink_to(tmp_path / "moved-away.toml")
    else:
        path.write_text("model = [\n")
    script = Script("9", "", "")
    with pytest.raises(GearFifthError) as refused:
        await Flow(script.ui(), home, {}, environ={}, candidates=[]).run()
    assert script.prompts == [] and str(path) in refused.value.message


def programs(folder, *names):
    """Fake programs in ``folder``, found on a search path and never run."""
    folder.mkdir(exist_ok=True)
    for name in names:
        (folder / name).write_bytes(b'#!/bin/sh\ntouch "$0.ran"\n')
        (folder / name).chmod(0o755)
    return str(folder)


async def test_a_model_on_this_computer_names_installed_runtimes_and_looks_again(tmp_path):
    routes = {("GET", "/v1/models"): model_list(["local-a", "local-b"])}
    candidates = [("vllm", f"http://127.0.0.1:{closed_port()}/v1")]
    async with ModelServer(routes) as local:
        home = make_home(tmp_path, {})

        class Started(Script):
            """The server starts while the list without servers is shown."""

            async def ask(self, prompt):
                if self.said[-1:] == ["   1. Look again"]:
                    candidates[:] = [("vllm", local.url + "/v1")]
                return await super().ask(prompt)

        script = Started("9", "", "", "")
        flow = Flow(
            script.ui(),
            home,
            config_of(home),
            environ={},
            candidates=candidates,
            search_path=programs(tmp_path / "bin", "ollama"),
        )
        result = await flow.run()
    assert (
        "No model server answered on this computer. Ollama is installed here but not running; "
        "start it with: ollama serve. Then choose Look again." in script.said
    )
    assert script.prompts == [
        "Provider (a number or a name; Enter stops): ",
        "Server [1]: ",
        "Server [1]: ",
        "Model [1]: ",
    ]
    assert result.reference == "vllm/local-a"
    assert not list((tmp_path / "bin").glob("*.ran"))


async def test_a_server_without_models_names_the_runtimes_command_for_one(tmp_path):
    routes = {
        ("GET", "/api/version"): reply(200, {"version": "0.12.0"}),
        ("GET", "/api/tags"): reply(200, {"models": []}),
        ("GET", "/api/ps"): reply(200, {"models": []}),
    }
    async with ModelServer(routes) as ollama:
        home = make_home(tmp_path, {})
        script = Script("9", "", "")
        candidates = [("ollama", ollama.url + "/v1")]
        assert await connect(home, script, candidates=candidates) is None
    assert (
        "Ollama has no models yet. Download one with: ollama pull MODEL; or type the "
        "model's name." in script.said
    )


async def test_another_address_also_takes_the_name_of_a_server_that_runs_here(
    tmp_path, monkeypatch
):
    """A server that is not running yet is set up at its usual address by its name."""
    routes = {("GET", "/v1/models"): model_list(["local-a"])}
    async with ModelServer(routes) as local:
        vllm = dataclasses.replace(PRESETS["vllm"], endpoint=local.url + "/v1")
        monkeypatch.setitem(PRESETS, "vllm", vllm)
        home = make_home(tmp_path, {})
        script = Script("10", "vllm", "")
        result = await connect(home, script)
    assert result.reference == "vllm/local-a"
    assert config_of(home)["providers"]["vllm"]["preset"] == "vllm"


# ------------------------------------------- a key that the next start would not send

OLD = "sk-test-made-up-from-the-shell-9a8b7c"
CONFIG_FILE = "~/.gearfifth/config.toml"
# How the configuration keeps a saved key from being sent, what the flow says
# instead of asking for a key, and the environment the next start then has.
UNUSED = {
    "a named variable": (
        "gw",
        '[providers.gw]\nendpoint = "URL/v1"\napi_key_env = "MINE"\n',
        {},
        f"gw reads its key from the variable MINE (api_key_env in [providers.gw] in "
        f"{CONFIG_FILE}), so a saved key would not be used. Set MINE, or remove api_key_env "
        "from [providers.gw] and connect again.",
        {"MINE": OLD},
    ),
    "a credential header": (
        "gw",
        '[providers.gw]\nendpoint = "URL/v1"\nheaders_env = { "X-Api-Token" = "TOK" }\n',
        {},
        f"gw sends its key in the header X-Api-Token, from the variable TOK (headers_env in "
        f"[providers.gw] in {CONFIG_FILE}), so a saved key would not be used. Set that "
        "variable, or remove the header from [providers.gw] and connect again.",
        {"TOK": OLD},
    ),
    "a built-in name at another address": (
        "openrouter",
        '[providers.openrouter]\nendpoint = "URL/v1"\n',
        {},
        f"[providers.openrouter] in {CONFIG_FILE} points at URL/v1, not at OpenRouter's own "
        "address, and a key saved for openrouter is sent only to OpenRouter itself. Declare "
        "that server under a name of your own, such as [providers.gateway] with the same "
        "endpoint, and connect that name.",
        {},
    ),
}


@pytest.mark.parametrize("case", list(UNUSED))
async def test_a_key_the_next_start_would_not_send_is_never_asked_for(tmp_path, hosted, case):
    name, table, environ, line, later = UNUSED[case]
    # The servers accept only OLD: a request with the key typed here is refused.
    async with ModelServer(authorized(FEW, OLD)) as server:
        hosted("openrouter", server.url)
        home = make_home(tmp_path, {}, table.replace("URL", server.url))
        before = (home / ".gearfifth/config.toml").read_text()
        script = Script()
        flow = Flow(script.ui(), home, config_of(home), environ=environ)
        with pytest.raises(GearFifthError) as caught:
            await flow.run(name)
        assert caught.value.message == line.replace("URL", server.url)
        assert script.prompts == [] and not server.requests
        assert not (home / ".gearfifth/credentials.json").exists()
        assert (home / ".gearfifth/config.toml").read_text() == before
        # The real lookup agrees: with a key saved for the name all the same, the next
        # start sends what the line names, or no key, and never the saved one.
        credentials.save_key(name, KEY, home)
        try:
            answer = await next_session(home, later, provider=name, model="vendor-a/large-coder")
        except GearFifthError as error:
            answer = error.code
        assert answer == ("ANSWERED_BY vendor-a/large-coder\n" if later else "provider_auth")
        assert server.requests and not any(carries(seen, KEY) for seen in server.requests)


async def test_in_a_session_a_key_that_would_not_be_sent_is_never_asked_for(tmp_path):
    table = '[providers.gw]\nendpoint = "http://127.0.0.1:9/v1"\napi_key_env = "MINE"\n'
    terminal = ModalTerminal()
    commands, output, switched = session(make_home(tmp_path, {}, table), terminal)
    await commands.run("/connect gw")
    assert output.getvalue().strip() == UNUSED["a named variable"][3]
    assert not terminal.opened and not switched
    assert not (tmp_path / "home/.gearfifth/credentials.json").exists()


async def test_the_way_out_that_the_line_names_connects_and_the_key_is_sent(tmp_path, hosted):
    async with ModelServer(authorized(FEW)) as server:
        hosted("openrouter", server.url)
        # A gateway under a name of its own, beside the built-in name at its address.
        gateway = f'[providers.gateway]\nendpoint = "{server.url}/v1"\n'
        home = make_home(tmp_path, {}, gateway)
        result = await connect(home, Script(KEY, ""), service="gateway")
        assert result.reference == "gateway/vendor-a/large-coder"
        assert await next_session(home) == "ANSWERED_BY vendor-a/large-coder\n"
        # With its variable unset, OpenRouter itself connects, and the key is sent.
        result = await connect(home, Script(KEY, ""), service="openrouter")
        assert result.reference == "openrouter/vendor-a/large-coder"
        assert await next_session(home) == "ANSWERED_BY vendor-a/large-coder\n"
    assert all(carries(seen, KEY) for seen in server.requests) and len(server.requests) == 4


async def test_a_hosted_service_set_up_under_another_name_says_which_name_its_key_has(
    tmp_path, hosted
):
    async with ModelServer(authorized(FEW)) as server:
        hosted("openrouter", server.url)
        home = make_home(tmp_path, {}, '[providers.work]\npreset = "openrouter"\n')
        script = Script("3", KEY, "")
        result = await connect(home, script)
        note = (
            "OpenRouter is set up in your configuration as work, so the key is saved for "
            "work: sessions use it with the model work/MODEL or --provider work, not with "
            "--provider openrouter."
        )
        assert script.said[script.said.index(note) + 1].startswith("Paste your OpenRouter API key")
        assert result.reference == "work/vendor-a/large-coder"
        assert credentials.saved_services(home) == ["work"]
        # What the note says, with the real lookup: work/MODEL and --provider work send
        # the key; --provider openrouter does not.
        assert await next_session(home) == "ANSWERED_BY vendor-a/large-coder\n"
        assert await next_session(home, provider="work", model="m") == "ANSWERED_BY m\n"
        with pytest.raises(GearFifthError, match="no key is saved for openrouter"):
            await next_session(home, provider="openrouter", model="m")
    assert [carries(seen, KEY) for seen in server.requests] == [True] * 3


# ------------------------------------------------- a key typed on a command line

KEYISH = "sk-test-made-up-1a2b3c4d5e6f7a8b"


def key_line(command):
    return (
        f"A key is never given on the command line: run {command}, and it asks for the key; "
        "to send a task that starts with connect, put it after --"
    )


@pytest.mark.parametrize(
    ("arguments", "code", "said"),
    [
        (("connect", "openrouter", KEYISH), 2, key_line("gearfifth connect openrouter")),
        (("connect", "gw", KEYISH), 2, key_line("gearfifth connect gw")),
        (("connect", "gw", "sesame"), 2, key_line("gearfifth connect gw")),
        (("connect", "groq", "--", KEYISH), 2, key_line("gearfifth connect groq")),
        (("--mode", "plan", "connect", "groq", KEYISH), 2, key_line("gearfifth connect groq")),
        ((f"connect openrouter {KEYISH}",), 2, key_line("gearfifth connect openrouter")),
        (("conect", "openrouter", KEYISH), 2, key_line("gearfifth connect openrouter")),
        (("connect", "to", "openrouter", f"key={KEYISH}"), 2, key_line("gearfifth connect")),
        (
            ("connect", KEYISH),
            2,
            "No provider has that name, and a key is never typed after connect: connect asks "
            "for the key once the provider is chosen; gearfifth connect --list names the providers",
        ),
        (
            ("connect", "--forget", KEYISH),
            0,
            "No key is saved under that name; nothing was removed.",
        ),
        (("setup", "openrouter", KEYISH), 2, key_line("gearfifth connect openrouter")),
        (("models", KEYISH), 2, "Unexpected arguments; use gearfifth models"),
    ],
)
def test_a_key_on_the_command_line_is_refused_before_it_is_sent_or_kept(
    tmp_path, arguments, code, said
):
    with served_in_thread(authorized(FEW)) as (server,):
        home = make_home(
            tmp_path, {}, f'model = "gw/m"\n[providers.gw]\nendpoint = "{server.url}/v1"\n'
        )
        (tmp_path / "project").mkdir()
        result = subprocess.run(
            [sys.executable, "-m", "gearfifth", *arguments],
            cwd=tmp_path / "project",
            env={**os.environ, "HOME": str(home), "TERM": "dumb", "PYTHONDONTWRITEBYTECODE": "1"},
            input="",
            capture_output=True,
            text=True,
            timeout=30,
        )
    assert result.returncode == code, result.stderr
    shown = result.stdout if code == 0 else result.stderr
    # gearfifth setup is gearfifth connect now, and says so first.
    renamed = "gearfifth setup is now gearfifth connect.\n" if arguments[0] == "setup" else ""
    assert shown == renamed + (said if code == 0 else f"Gear Fifth: {said}") + "\n"
    assert not server.requests  # Nothing reached the model, so no session was started.
    assert not (home / ".gearfifth/sessions").exists()
    assert "sesame" not in result.stdout + result.stderr
    assert KEYISH not in result.stdout + result.stderr and leaks(tmp_path, KEYISH) == []


def test_words_after_connect_that_hold_no_key_are_still_a_task(tmp_path):
    done = {("POST", "/v1/chat/completions"): reply(200, chat_chunks(text="Done."))}
    with served_in_thread(done) as (server,):
        home = make_home(
            tmp_path, {}, f'model = "gw/m"\n[providers.gw]\nendpoint = "{server.url}/v1"\n'
        )
        (tmp_path / "project").mkdir()
        result = subprocess.run(
            [sys.executable, "-m", "gearfifth", "connect", "the", "database", "to", "the", "api"],
            cwd=tmp_path / "project",
            env={**os.environ, "HOME": str(home), "TERM": "dumb", "PYTHONDONTWRITEBYTECODE": "1"},
            input="",
            capture_output=True,
            text=True,
            timeout=60,
        )
    assert result.returncode == 0, result.stderr
    assert [seen.path for seen in server.requests] == ["/v1/chat/completions"]
    assert "connect the database to the api" in json.dumps(server.requests[0].body)


# --------------------------------------------------------------- the masked field


def drawn(modal, width=80, height=24):
    lines, _ = modal.render(width, height)
    return "\n".join("".join(part[1] for part in line) for line in lines)


def test_a_secret_field_shows_dots_never_its_text_and_drops_it_when_closed():
    field = Field("OpenRouter key", "Key: ", secret=True, hint="paste the key")
    assert "paste the key" in drawn(field)
    field.type(KEY + "\nsecond line")
    assert field.text == KEY and KEY not in drawn(field)
    assert "•" * len(KEY) in drawn(field) and "Enter continue · Esc cancel" in drawn(field)
    field.backspace()
    assert drawn(field).splitlines()[1] == "  Key: " + "•" * (len(KEY) - 1)
    field.type("x" * 500)
    assert len(drawn(field, 40).splitlines()[1]) <= 40
    closed = []
    field.on_close = closed.append
    field.busy = True
    field.type("more")
    field.submit()
    assert not closed and "Enter" not in drawn(field)
    field.cancel()
    assert closed == [None] and field.text == ""


def test_a_field_submits_trimmed_text_and_an_empty_one_closes_it():
    field, closed = Field("Address", "Address: "), []
    field.on_close = closed.append
    field.type("  http://127.0.0.1:8000/v1  ")
    assert "http://127.0.0.1:8000/v1" in drawn(field)
    field.submit()
    assert closed == ["http://127.0.0.1:8000/v1"]
    field, closed = Field("Key", "Key: ", secret=True), []
    field.on_close = closed.append
    field.type("   ")
    field.submit()
    assert closed == [None]


# --------------------------------------------------------- the session's flow


class ModalTerminal:
    """The full-screen terminal's choose(), driven by one step per list or field opened.

    A step is a function of the opened modal; an awaitable it returns is awaited.
    Every modal is kept in ``opened`` and drawn after each step into ``drawn``.
    """

    def __init__(self, *steps):
        self.screen, self.active_cancel, self.context_report = object(), None, {"x": 1}
        self.steps, self.opened, self.drawn = list(steps), [], []

    async def choose(self, modal):
        closed = asyncio.get_running_loop().create_future()
        modal.on_close = lambda value: None if closed.done() else closed.set_result(value)
        self.opened.append(modal)
        outcome = self.steps.pop(0)(modal)
        if inspect.isawaitable(outcome):
            await outcome
        self.drawn.append(drawn(modal, 100, 30))
        return await asyncio.wait_for(closed, 5)


def until(condition):
    async def wait(modal):
        async with asyncio.timeout(5):
            while not condition(modal):
                await asyncio.sleep(0.01)

    return wait


def steps(*actions):
    """One step made of several actions, each a function of the modal, in order."""

    async def run(modal):
        for action in actions:
            outcome = action(modal)
            if inspect.isawaitable(outcome):
                await outcome

    return run


def pick(text):
    return steps(lambda picker: picker.type(text), lambda picker: picker.choose())


def paste(key):
    return lambda field: (field.type(key), field.submit())


def status(modal):
    return " ".join(text for _, text in modal.status)


def session(home, terminal):
    config = config_of(home)
    config["home"] = str(home)
    output, switched = io.StringIO(), []

    async def switch(name):
        switched.append(name)
        chosen = choose_session_model(config, name)
        return {**describe_selection(chosen), "roles_cleared": False}

    commands = SessionCommands(
        None, config, None, None, Presenter(output=output), terminal, None, switch_model=switch
    )
    return commands, output, switched


async def test_in_a_session_a_refused_key_asks_again_and_the_session_switches_after(
    tmp_path, hosted
):
    async with ModelServer(authorized(FEW)) as server:
        hosted("openrouter", server.url)
        home = make_home(tmp_path, {})
        terminal = ModalTerminal(
            pick("openr"),
            steps(
                paste(WRONG),
                until(lambda field: "did not accept" in status(field)),
                lambda field: field.text == "" and not field.busy or pytest.fail("kept"),
                paste(KEY),
            ),
            steps(until(lambda picker: picker.rows), lambda picker: picker.move(1), Picker.choose),
        )
        commands, output, switched = session(home, terminal)
        await commands.run("/connect")
        endpoint = hosted_address("openrouter")
        # The next start sends the saved key, with the real key lookup and adapter.
        assert await next_session(home) == "ANSWERED_BY vendor-a/small-coder\n"
    service_list, field, models = terminal.opened
    assert isinstance(service_list, Picker) and isinstance(field, Field) and field.secret
    assert [choice.label for choice in service_list.choices][-2:] == [
        "A model on this computer",
        "Another address",
    ]
    assert switched == ["openrouter/vendor-a/small-coder"]
    assert commands.config["providers"]["openrouter"]["endpoint"] == endpoint
    assert terminal.context_report == {}
    shown = output.getvalue()
    assert "Connected to OpenRouter. Model in use: openrouter/vendor-a/small-coder" in shown
    assert "gearfifth connect --forget openrouter removes it." in shown
    assert KEY not in shown + "\n".join(terminal.drawn) and WRONG not in shown
    assert credentials.saved_key("openrouter", home) == KEY
    assert leaks(tmp_path) == []


async def test_in_a_session_an_unreachable_service_saves_the_key_on_a_second_enter(
    tmp_path, hosted
):
    hosted("deepseek", f"http://127.0.0.1:{closed_port()}")
    home = make_home(tmp_path, {})
    terminal = ModalTerminal(
        steps(
            paste(KEY),
            until(lambda field: field.enter == "save without checking"),
            lambda field: field.type("x"),  # An edit asks for a check again ...
            lambda field: field.enter == "check" or pytest.fail(field.enter),
            lambda field: field.backspace(),
            lambda field: field.submit(),
            until(lambda field: field.enter == "save without checking"),
            lambda field: field.submit(),  # ... and Enter on the same key saves it.
        ),
        steps(
            lambda picker: "Type the model's name" in status(picker) or pytest.fail(),
            pick("deepseek-chat"),
        ),
    )
    commands, output, switched = session(home, terminal)
    await commands.run("/connect deepseek")
    assert "Could not check the key" in terminal.drawn[0]
    assert switched == ["deepseek/deepseek-chat"]
    assert credentials.saved_key("deepseek", home) == KEY


@pytest.mark.parametrize("step", ["service", "key", "checking", "model"])
async def test_in_a_session_esc_at_any_step_changes_nothing(tmp_path, hosted, step):
    release = threading.Event()
    slow = {("GET", "/v1/models"): held(200, {"data": [{"id": "late"}]}, release)}
    async with ModelServer(authorized(FEW)) as fast, ModelServer(slow) as late:
        hosted("openrouter", fast.url)
        hosted("groq", late.url)
        home = make_home(tmp_path, {"lab": "http://127.0.0.1:9"})
        before = (home / ".gearfifth/config.toml").read_text()
        actions = {
            "service": [Picker.cancel],
            "key": [pick("openrouter"), Field.cancel],
            "checking": [
                pick("groq"),
                steps(paste(KEY), until(lambda field: field.busy), Field.cancel),
            ],
            "model": [
                pick("openrouter"),
                paste(KEY),
                steps(until(lambda p: p.rows), Picker.cancel),
            ],
        }[step]
        commands, output, switched = session(home, ModalTerminal(*actions))
        try:
            await commands.run("/connect")
        finally:
            release.set()
    assert output.getvalue().strip() == "Connect stopped; nothing changed."
    assert not switched and not (home / ".gearfifth/credentials.json").exists()
    assert (home / ".gearfifth/config.toml").read_text() == before


async def test_connect_without_the_full_screen_or_during_a_task_answers_in_one_line(tmp_path):
    home = make_home(tmp_path, {})

    class Plain:
        screen = None

    for terminal, line in [(Plain(), PLAIN_LINE), (None, PLAIN_LINE)]:
        commands, output, _ = session(home, terminal)
        await commands.run("/connect")
        assert output.getvalue().strip() == line
    busy = ModalTerminal()
    busy.active_cancel = asyncio.Event()
    commands, output, _ = session(home, busy)
    await commands.run("/connect")
    assert output.getvalue().strip() == BUSY_LINE and not busy.opened


def test_help_and_the_menu_know_connect():
    assert COMMANDS["/connect"] == "Connect a provider and keep its model for every start"
    text = help_text(keys=False, working_hint=False)
    assert "/connect [PROVIDER]" in text and text.index("/model") < text.index("/connect")


async def test_a_mistyped_slash_command_suggests_connect(tmp_path):
    commands, output, _ = session(make_home(tmp_path, {}), ModalTerminal())
    await commands.run("/conect")
    assert "Did you mean /connect?" in output.getvalue()


# ---------------------------------------------------------- --list and --forget


def test_list_names_how_each_service_is_connected_and_never_a_key(tmp_path):
    home = make_home(tmp_path, {"lab": "http://127.0.0.1:9"})
    config = config_of(home)
    assert list_text(config, {}, home).startswith("No provider is connected yet.\nNot connected:")
    credentials.save_key("openrouter", KEY, home)
    credentials.save_key("lab", KEY, home)
    credentials.save_key("gone", KEY, home)
    text = list_text(config, {"GROQ_API_KEY": "made-up-variable"}, home)
    assert text.splitlines()[:4] == [
        "Connected:",
        "  OpenRouter (openrouter)  saved key",
        "  Groq (groq)              GROQ_API_KEY",
        "  lab                      saved key",
    ]
    assert "  gone  saved key; no provider of this name is set up" in text
    assert KEY not in text and "made-up-variable" not in text


def test_forget_removes_the_key_and_says_what_still_names_the_service(tmp_path):
    home = make_home(tmp_path, {"openrouter": "http://127.0.0.1:9"})
    text = (home / ".gearfifth/config.toml").read_text()
    (home / ".gearfifth/config.toml").write_text(
        'model = "openrouter/vendor-a/large-coder"\n' + text
    )
    credentials.save_key("openrouter", KEY, home)
    shown = forget_text("openrouter", config_of(home), {}, home)
    assert shown.splitlines() == [
        "Removed the key saved for openrouter.",
        "Still in your configuration: the model openrouter/vendor-a/large-coder, "
        "[providers.openrouter].",
        "To use openrouter again: gearfifth connect openrouter",
    ]
    assert credentials.saved_services(home) == []
    again = forget_text("openroutr", config_of(home), {}, home)
    assert again.startswith("No key is saved for openroutr; nothing was removed.")


# ------------------------------------------------------------- in a real pty


CAPTURE = r"""
import json
import os
import sys
from pathlib import Path
from prompt_toolkit.renderer import Renderer

# Hosted addresses are answered by loopback imitations; no other address is reached.
sys.path.insert(0, os.environ["TEST_HELPERS"])
from hosted_reroute import reroute
reroute(json.loads(os.environ["TEST_REROUTE"]))

# Each screen drawn, the last one alone and all of them in order.
render = Renderer.render
def capture(self, *args, **kwargs):
    render(self, *args, **kwargs)
    screen = self._last_screen
    if screen:
        size = self.output.get_size()
        rows = ["".join(screen.data_buffer[y][x].char for x in range(size.columns))
                for y in range(size.rows)]
        Path("screen.partial").write_text(json.dumps(rows))
        Path("screen.partial").replace("screen.json")
        with open("screens.log", "a") as log:
            log.write(json.dumps(rows) + "\n")
Renderer.render = capture
"""
CONNECT_DRIVER = (
    CAPTURE
    + r"""
import os
import sys

config = Path(os.environ["HOME"]) / ".gearfifth" / "config.toml"
config.parent.mkdir(exist_ok=True)
config.write_text(os.environ["TEST_CONFIG"])

import gearfifth.cli as cli

class OfflineProvider:
    def __init__(self, config):
        self.model = config["model"]["model"]
    def info(self):
        return {"provider": "offline", "model": self.model}
    def capabilities(self):
        return {"streaming": True, "tool_calls": True, "context_window": 100000}
    async def stream(self, request, cancel=None):
        if "slow" in str(request["messages"][-1]):
            yield {"type": "text_delta", "text": "STREAM_READY\n"}
            await cancel.wait()
        yield {"type": "text_delta", "text": f"ANSWERED_BY {self.model}\n"}
        yield {"type": "done", "stop": {"kind": "end_turn"}}

cli.create_provider = lambda config, **options: OfflineProvider(config)
sys.argv = ["gearfifth"] + json.loads(os.environ["TEST_ARGS"])
cli.main()
"""
)
# Gear Fifth as it runs: the real key lookup and model adapters, against loopback servers.
REAL_DRIVER = (
    CAPTURE
    + r"""
config = Path(os.environ["HOME"]) / ".gearfifth" / "config.toml"
config.parent.mkdir(exist_ok=True)
config.write_text(os.environ["TEST_CONFIG"])

import gearfifth.cli as cli

sys.argv = ["gearfifth"] + json.loads(os.environ["TEST_ARGS"])
cli.main()
"""
)


class Pty:
    """One run of Gear Fifth on a real pty of ``size``; the shell around it records the
    terminal settings after it exits, in ``after.txt``."""

    def __init__(
        self,
        root,
        config,
        args,
        *,
        size=(80, 24),
        term="xterm-256color",
        driver=None,
        hosted=None,
    ):
        self.root, self.home, self.project = root, root / "home", root / "project"
        self.home.mkdir(exist_ok=True)
        self.project.mkdir(exist_ok=True)
        self.master, self.slave = pty.openpty()
        columns, rows = size
        fcntl.ioctl(self.slave, termios.TIOCSWINSZ, struct.pack("HHHH", rows, columns, 0, 0))
        self.output = bytearray()
        script = Path(root / "driver.py")
        script.write_text(driver or CONNECT_DRIVER)

        def controlling_terminal():
            os.setsid()
            fcntl.ioctl(0, termios.TIOCSCTTY, 0)
            # A test run started in the background or under nohup inherits some of
            # these as ignored; a terminal starts Gear Fifth with none ignored.
            for number in (signal.SIGINT, signal.SIGQUIT, signal.SIGHUP, signal.SIGTERM):
                signal.signal(number, signal.SIG_DFL)

        self.process = subprocess.Popen(
            [
                "/bin/sh",
                "-c",
                # A trap, not an ignored signal: Gear Fifth still gets Ctrl-C, and the
                # shell records the terminal settings once it has exited.
                'trap true INT QUIT; "$0" "$1"; code=$?; stty -a > ../after.txt; exit $code',
                sys.executable,
                str(script),
            ],
            cwd=self.project,
            env={
                "HOME": str(self.home),
                "PATH": os.environ["PATH"],
                "TERM": term,
                "PYTHONUNBUFFERED": "1",
                "PYTHONDONTWRITEBYTECODE": "1",
                "TEST_CONFIG": config,
                "TEST_ARGS": json.dumps(args),
                "TEST_HELPERS": HELPERS,
                # Hosted service name -> the loopback server that answers its address.
                "TEST_REROUTE": json.dumps(
                    {hosted_address(name): url + "/v1" for name, url in (hosted or {}).items()}
                ),
            },
            stdin=self.slave,
            stdout=self.slave,
            stderr=self.slave,
            preexec_fn=controlling_terminal,
        )

    def send(self, data):
        os.write(self.master, data.encode() if isinstance(data, str) else data)

    def screen(self):
        try:
            return json.loads((self.project / "screen.json").read_text())
        except (OSError, ValueError):
            return []

    def text(self):
        return SGR.sub(b"", bytes(self.output)).decode(errors="replace")

    def until(self, predicate, timeout=8):
        if isinstance(predicate, str):
            wanted = predicate
            predicate = lambda: wanted in self.text() or wanted in "\n".join(self.screen())  # noqa: E731
        deadline = time.monotonic() + timeout
        while not predicate():
            assert time.monotonic() < deadline, (
                self.text()[-3000:] + "\n" + "\n".join(self.screen())
            )
            if select.select([self.master], [], [], 0.05)[0]:
                try:
                    data = os.read(self.master, 65536)
                except OSError:
                    data = b""
                self.output.extend(data)

    def on_screen(self, *texts):
        self.until(lambda: all(text in "\n".join(self.screen()) for text in texts))
        return self.screen()

    def echo(self) -> bool:
        return bool(termios.tcgetattr(self.slave)[3] & termios.ECHO)

    def wait(self, timeout=10):
        deadline = time.monotonic() + timeout
        while self.process.poll() is None:
            assert time.monotonic() < deadline, self.text()[-2000:]
            if select.select([self.master], [], [], 0.05)[0]:
                try:
                    self.output.extend(os.read(self.master, 65536))
                except OSError:
                    break
        return self.process.wait(timeout=5)

    def close(self):
        (self.root / "terminal.out").write_bytes(self.output)
        try:
            if self.process.poll() is None:
                os.killpg(self.process.pid, signal.SIGKILL)
                self.wait(5)
        finally:
            os.close(self.master)
            os.close(self.slave)


@pytest.fixture
def root():
    """A folder for pty runs whose path names no account, as the session's header shows it."""
    folder = Path(tempfile.mkdtemp(prefix="gearfifth-connect-", dir="/tmp")).resolve()
    try:
        yield folder
    finally:
        shutil.rmtree(folder, ignore_errors=True)


def save_screen(rows, name):
    assert KEY not in "\n".join(rows)
    if SCREENS:
        folder = Path(SCREENS)
        folder.mkdir(parents=True, exist_ok=True)
        (folder / f"{name}.txt").write_text("\n".join(row.rstrip() for row in rows) + "\n")


def drawn_screens(client):
    log = client.project / "screens.log"
    return log.read_text() if log.exists() else ""


def session_config(servers):
    text = 'model = "start/offline-start"\n[providers.start]\nendpoint = "http://127.0.0.1:9/v1"\n'
    return text + "".join(
        f'[providers.{name}]\nendpoint = "{url}/v1"\n' for name, url in servers.items()
    )


def composer(client):
    """The message line, as it reads without the frame: its mark names the mode."""
    from test_terminal_interactive import message_text

    return message_text(client.screen())


@pytest.mark.parametrize("size", [(80, 24), (160, 45)], ids=["80x24", "160x45"])
def test_connect_in_a_session_with_real_keys_on_a_pty(root, size):
    name = f"{size[0]}x{size[1]}"
    with served_in_thread(authorized(MANY), REFUSING) as (many, refusing):
        # OpenRouter and Groq at their own addresses, answered by loopback servers; the
        # session's model is reached with the real key lookup and adapter.
        hosted = {"openrouter": many.url, "groq": refusing.url}
        client = Pty(
            root,
            session_config({}),
            ["--mode", "build"],
            size=size,
            driver=REAL_DRIVER,
            hosted=hosted,
        )
        try:
            client.on_screen("Tab mode")
            client.send("/connect\r")
            rows = client.on_screen("Connect a provider", "Another address", "Esc close")
            save_screen(rows, f"01-services-{name}")
            # Keys that would change the mode, Ask or Auto, or the draft go nowhere.
            client.send("\t\x1b[Z")
            client.send("Groq")
            client.on_screen("Filter: Groq", "❯ Groq")
            client.send("\r")
            client.on_screen("Groq key", "Key: ")
            client.send("\t\x1b[Z" + WRONG)
            rows = client.on_screen("Key: " + "•" * len(WRONG))
            save_screen(rows, f"02-key-field-{name}")
            client.send("\r")
            rows = client.on_screen("Groq did not accept this key.")
            save_screen(rows, f"03-rejected-{name}")
            client.send("\x1b")
            client.on_screen("Connect stopped; nothing changed.", "Tab mode")
            client.send("/connect openrouter\r")
            client.on_screen("OpenRouter key")
            client.send("\x1b[200~" + KEY + "\n\x1b[201~")
            client.on_screen("Key: " + "•" * len(KEY))
            client.send("\r")
            rows = client.on_screen("Choose a model on OpenRouter", "400 models")
            save_screen(rows, f"04-models-{name}")
            client.send("model-37")
            rows = client.on_screen("10 of 400", "vendor-7/model-379")
            save_screen(rows, f"05-models-narrowed-{name}")
            client.send("\x1b[B\r")
            rows = client.on_screen("Connected to OpenRouter", "openrouter removes it.")
            save_screen(rows, f"06-final-{name}")
            assert "Model in use: openrouter/vendor-7/model-371" in " ".join(
                row.strip() for row in rows
            )
            status = client.screen()[-1]
            assert status.startswith("  ask · "), status
            assert composer(client).startswith("  build › ") and KEY[:8] not in composer(client)
            client.send("first task\r")
            client.on_screen("ANSWERED_BY vendor-7/model-371")
            client.until(lambda: "Tab mode" in (client.screen() or [""])[-1])
            client.send("/quit\r")
            client.until("Saved.")
            assert client.wait() == 0
        finally:
            client.close()
    assert credentials.saved_key("openrouter", client.home) == KEY
    assert credentials.saved_services(client.home) == ["openrouter"]
    assert [seen.headers["authorization"] for seen in refusing.requests] == [f"Bearer {WRONG}"]
    # The key was checked once, then sent with the first task by the real adapter.
    assert [seen.path for seen in many.requests] == ["/v1/models", "/v1/chat/completions"]
    assert all(carries(seen, KEY) for seen in many.requests)
    config = load_config(client.project, home=client.home)
    assert config["model"]["model"] == "vendor-7/model-371"
    assert KEY not in client.text() and WRONG not in client.text()
    assert drawn_screens(client) and KEY not in drawn_screens(client)
    assert (client.home / ".gearfifth/history").read_text().count("/connect") == 2
    assert leaks(root) == [] and leaks(root, WRONG) == []


def test_esc_while_the_key_is_checked_stops_the_check_and_saves_nothing(tmp_path):
    release = threading.Event()
    slow = {("GET", "/v1/models"): held(200, {"data": [{"id": "late"}]}, release)}
    with served_in_thread(slow) as (late,):
        client = Pty(
            tmp_path, session_config({}), ["--mode", "build"], hosted={"together": late.url}
        )
        try:
            client.on_screen("Tab mode")
            client.send("/connect together\r")
            client.on_screen("Together AI key")
            client.send(KEY + "\r")
            client.on_screen("Checking the key with Together AI…", "Esc cancel")
            client.send("more keys")  # Typing does nothing while the check runs.
            client.send("\x1b")
            client.on_screen("Connect stopped; nothing changed.", "Tab mode")
            assert not release.is_set() and "more keys" not in composer(client)
            client.send("/quit\r")
            client.until("Saved.")
            assert client.wait() == 0
        finally:
            release.set()
            client.close()
    assert not (client.home / ".gearfifth/credentials.json").exists()
    assert leaks(tmp_path) == []


def test_connect_during_a_task_or_at_a_question_or_in_plain_output_says_one_line(tmp_path):
    (tmp_path / "busy").mkdir()
    client = Pty(tmp_path / "busy", session_config({}), ["--mode", "build"], size=(100, 30))
    try:
        client.on_screen("Tab mode")
        client.send("slow task\r")
        client.until("STREAM_READY")
        client.send("/connect\r")
        client.on_screen("/connect cannot be used now: a task is running")
        assert "Connect a provider" not in "\n".join(client.screen())
        client.send("\x15\x1b")
        client.until(lambda: "Tab mode" in (client.screen() or [""])[-1])
        client.send("/quit\r")
        client.until("Saved.")
    finally:
        client.close()
    folder = tmp_path / "question"
    folder.mkdir()
    client = Pty(folder, "", [], driver=QUESTION_DRIVER, size=(100, 30))
    try:
        client.on_screen("Tab mode")
        client.send("Write the file\r")
        client.until("PREPARING_APPROVAL")
        client.send("/connect")
        (client.project / "ask").touch()
        client.until(lambda: "Create result.txt?" in "\n".join(client.screen() or []))
        time.sleep(0.45)  # A key pressed sooner is ignored (terminal_approval.AnswerGuard).
        client.send("n")
        client.until(lambda: "Say what to do instead" in "\n".join(client.screen()))
        client.send("/connect\r")
        client.until(lambda: "answer the question first" in client.screen()[-1])
        client.send("\x15\r")  # an empty Enter declines
        client.until("APPROVAL_TASK_FINISHED")
        client.send("\x15/quit\r")
        client.until("Saved.")
    finally:
        client.close()
    folder = tmp_path / "plain"
    folder.mkdir()
    client = Pty(folder, session_config({}), ["--mode", "build"], term="dumb")
    try:
        client.until("build › ")
        client.send("/connect\r")
        client.until("/connect needs the full-screen terminal.")
        client.send("slow task\r")
        client.until("STREAM_READY")
        client.send("/connect\r")
        client.until("/connect cannot be used now: a task is running")
        client.send("\x1b")
        mark = len(client.output)
        client.until(lambda: "build › ".encode() in SGR.sub(b"", bytes(client.output[mark:])))
        client.send("\x15/quit\r")
        client.until("Saved.")
    finally:
        client.close()
    sessions = list((folder / "home/.gearfifth/sessions").glob("*.jsonl"))
    kinds = [json.loads(line)["kind"]["type"] for line in sessions[0].read_text().splitlines()]
    assert "user_steering" not in kinds  # /connect was never sent as a task update.


QUESTION_DRIVER = CAPTURE + APPROVAL_DRIVER
OTHER = "sk-test-made-up-second-line-77aa"


def everything(client) -> str:
    """All a session showed and kept: the pty output, every screen drawn and the
    input history."""
    history = client.home / ".gearfifth/history"
    return client.text() + drawn_screens(client) + (history.read_text() if history.exists() else "")


def on_screen_count(client, text, count):
    def visible_conversation():
        # The 120-column terminal wraps long notices beside the Activity panel.
        rows = (row.partition("│")[0] for row in client.screen())
        return " ".join(" ".join(rows).split())

    client.until(lambda: visible_conversation().count(text) >= count)


def test_words_after_connect_in_a_session_are_refused_never_sent_kept_or_shown(root):
    refused = "A key is never given after /connect: type /connect gw, and it asks for the key."
    with served_in_thread(authorized(FEW)) as (gw,):
        config = session_config({"gw": gw.url})
        client = Pty(root, config, ["--mode", "build"], driver=REAL_DRIVER, size=(120, 30))
        try:
            client.on_screen("Tab mode")
            # The line and its Enter in one write, as a pasted line arrives.
            client.send(f"/connect gw {KEY}\r")
            on_screen_count(client, refused, 1)
            # Pasted on two lines, it is not sent as a task either.
            client.send(f"\x1b[200~/connect gw\n{KEY}\x1b[201~\r")
            on_screen_count(client, refused, 2)
            # A key in place of the service's name is not repeated.
            client.send(f"/connect {KEY}\r")
            client.on_screen("› /connect …", "No provider has that name")
            client.send("/connect gw\r")
            client.on_screen("gw key")
            client.send(f"\x1b[200~{KEY}\x1b[201~")
            client.on_screen("Key: " + "•" * len(KEY))
            client.send("\r")
            client.on_screen("Choose a model on gw")
            client.send("\r")
            client.on_screen("Connected to gw", "gw removes it.")
            client.send("/quit\r")
            client.until("Saved.")
            assert client.wait() == 0
        finally:
            client.close()
    # One request: the check of the key pasted in the field. Nothing was a task.
    assert [seen.path for seen in gw.requests] == ["/v1/models"]
    assert carries(gw.requests[0], KEY)
    assert KEY not in everything(client) and leaks(root) == []
    history = (client.home / ".gearfifth/history").read_text()
    assert "/connect gw" in history and history.count("/connect") == 1


def test_only_the_first_line_of_a_paste_is_the_key_in_a_session(root):
    with served_in_thread(authorized(FEW)) as (gw,):
        config = session_config({"gw": gw.url})
        client = Pty(root, config, ["--mode", "build"], driver=REAL_DRIVER)
        try:
            client.on_screen("Tab mode")
            client.send("/connect gw\r")
            client.on_screen("gw key")
            # Refused, the first line is cleared; the second was never another key.
            client.send(f"\x1b[200~{WRONG}\n{KEY}\x1b[201~")
            client.on_screen("Key: " + "•" * len(WRONG))
            client.send("\r")
            client.on_screen("gw did not accept this key.")
            client.send(f"\x1b[200~{KEY}\n{OTHER}\n\x1b[201~")
            rows = client.on_screen("Key: " + "•" * len(KEY))
            assert "•" * (len(KEY) + 1) not in "\n".join(rows)
            client.send("\r")
            client.on_screen("Choose a model on gw")
            client.send("\r")
            client.on_screen("Connected to gw", "gw removes it.")
            client.send("/quit\r")
            client.until("Saved.")
            assert client.wait() == 0
        finally:
            client.close()
    assert [carries(seen, key) for seen, key in zip(gw.requests, [WRONG, KEY])] == [True, True]
    assert len(gw.requests) == 2
    for key in (KEY, WRONG, OTHER):
        assert key not in everything(client) and leaks(root, key) == []
    assert credentials.saved_key("gw", client.home) == KEY


def test_a_key_pasted_with_the_enter_of_connect_never_lands_in_the_composer(root):
    with served_in_thread(authorized(FEW)) as (gw,):
        config = session_config({"gw": gw.url})
        client = Pty(root, config, ["--mode", "build"], driver=REAL_DRIVER, hosted={"groq": gw.url})
        try:
            client.on_screen("Tab mode")
            # The paste arrives in the same read as the Enter that sends /connect.
            client.send(f"/connect gw\r\x1b[200~{KEY}\x1b[201~")
            rows = client.on_screen("gw key", "Key: paste the key; it is not shown")
            assert "•" not in "\n".join(rows)
            client.send("\x1b")
            client.on_screen("Connect stopped; nothing changed.", "Tab mode")
            assert KEY[:8] not in composer(client)
            # The same with the Enter that chooses the service from the list.
            client.send("/connect\r")
            client.on_screen("Connect a provider")
            client.send(f"Groq\r\x1b[200~{KEY}\x1b[201~")
            rows = client.on_screen("Groq key", "Key: paste the key; it is not shown")
            assert "•" not in "\n".join(rows)
            client.send("\x1b")
            on_screen_count(client, "Connect stopped; nothing changed.", 2)
            assert KEY[:8] not in composer(client)
            # Once the flow has ended, the composer takes typing again.
            client.send("hello")
            client.until(lambda: composer(client).startswith("  build › hello"))
            client.send("\x15/quit\r")
            client.until("Saved.")
            assert client.wait() == 0
        finally:
            client.close()
    assert not gw.requests
    assert KEY not in everything(client) and leaks(root) == []


def shell_lines(output: bytes, columns: int) -> list[str]:
    """The lines of a line-by-line run as a terminal of ``columns`` shows them."""
    text = SGR.sub(b"", output).decode(errors="replace").replace("\r\n", "\n").replace("\r", "")
    rows = []
    for line in text.split("\n"):
        rows += [line[i : i + columns] for i in range(0, max(1, len(line)), columns)]
    return rows


def test_connect_in_the_shell_reads_the_key_without_echo_and_keeps_the_choice(tmp_path):
    with served_in_thread(authorized(FEW), REFUSING) as (few, refusing):
        config, hosted = session_config({}), {"openrouter": few.url, "groq": refusing.url}
        client = Pty(tmp_path, config, ["connect"], term="xterm-256color", hosted=hosted)
        try:
            client.until("Provider (a number or a name; Enter stops): ")
            assert client.echo()
            client.send("groq\r")
            client.until("Key (Enter stops): ")
            client.until(lambda: not client.echo())
            client.send(WRONG + "\r")
            client.until("Groq did not accept this key.")
            # Keys typed before a question is shown answer nothing: wait for it.
            client.until(lambda: client.text().count("Key (Enter stops): ") == 2)
            client.send("\r")
            client.until("Stopped; nothing was saved.")
            assert client.wait() == 1
        finally:
            client.close()
        assert not (client.home / ".gearfifth/credentials.json").exists()
        rejected = shell_lines(client.output, 80)
        folder = tmp_path / "second"
        folder.mkdir()
        client = Pty(folder, config, ["connect", "openrouter"], term="dumb", hosted=hosted)
        try:
            client.until("Key (Enter stops): ")
            client.send(f"  {KEY}  \r")
            client.until("Model [1]: ")
            assert client.echo()
            client.send("2\r")
            client.until("openrouter removes it.")
            assert client.wait() == 0
        finally:
            client.close()
    assert "echo" in (folder / "after.txt").read_text().split()
    assert credentials.saved_key("openrouter", client.home) == KEY
    assert load_config(client.project, home=client.home)["model"]["model"] == "vendor-a/small-coder"
    text = client.text()
    assert "Connected to OpenRouter. Model in use: openrouter/vendor-a/small-coder" in text
    # A long line wraps between words at the terminal's width.
    assert "gearfifth connect --forget\r\n  openrouter removes it." in text
    assert KEY not in text and WRONG not in "\n".join(rejected)
    for columns, rows in [(80, 24), (160, 45)]:
        save_screen(shell_lines(client.output, columns)[-rows:], f"shell-connect-{columns}x{rows}")
        save_screen(rejected[-rows:], f"shell-rejected-{columns}x{rows}")
    assert leaks(tmp_path) == [] and leaks(tmp_path, WRONG) == []


def test_a_long_key_is_read_whole_and_backspace_and_ctrl_u_edit_it(tmp_path):
    # Longer than the 1024 bytes a macOS terminal keeps of a line it edits itself.
    long_key = "sk-test-made-up-" + "0123456789abcdef" * 100
    with served_in_thread(authorized(FEW, long_key)) as (few,):
        client = Pty(
            tmp_path,
            session_config({}),
            ["connect", "openrouter"],
            hosted={"openrouter": few.url},
        )
        try:
            client.until("Key (Enter stops): ")
            client.send("typo\x15")  # Ctrl-U clears what was typed so far.
            for start in range(0, len(long_key), 256):
                client.send(long_key[start : start + 256])
            client.send("xy\x7f\x08\r")  # Backspace twice.
            client.until("Model [1]: ")
            client.send("\r")
            client.until("openrouter removes it.")
            assert client.wait() == 0
        finally:
            client.close()
    assert [seen.headers["authorization"] for seen in few.requests] == [f"Bearer {long_key}"]
    assert credentials.saved_key("openrouter", client.home) == long_key
    assert long_key[:40] not in client.text() and "typo" not in client.text()
    assert leaks(tmp_path, long_key) == []


def test_ctrl_c_at_the_key_prompt_restores_echo_and_saves_nothing(tmp_path):
    with served_in_thread(authorized(FEW)) as (few,):
        client = Pty(tmp_path, session_config({}), ["connect"], hosted={"openrouter": few.url})
        try:
            client.until("Provider (a number or a name; Enter stops): ")
            client.send("3\r")
            client.until("Key (Enter stops): ")
            client.until(lambda: not client.echo())
            client.send(KEY[:12])
            time.sleep(0.2)
            client.send("\x03")
            assert client.wait() == 130
            assert "Key (Enter stops): \r\nStopped; nothing was saved." in client.text()
        finally:
            client.close()
    settings = (tmp_path / "after.txt").read_text().split()
    assert "echo" in settings and "-echo" not in settings
    assert KEY[:12] not in client.text()
    assert not (client.home / ".gearfifth/credentials.json").exists()
    assert not few.requests


class Shell(Pty):
    """An interactive shell with job control on a real pty, whose prompt is SHELL>."""

    def __init__(self, root, config, shell):
        self.root, self.home, self.project = root, root / "home", root / "project"
        (self.home / ".gearfifth").mkdir(parents=True)
        (self.home / ".gearfifth/config.toml").write_text(config)
        self.project.mkdir()
        self.master, self.slave = pty.openpty()
        fcntl.ioctl(self.slave, termios.TIOCSWINSZ, struct.pack("HHHH", 24, 80, 0, 0))
        self.output = bytearray()

        def controlling_terminal():
            os.setsid()
            fcntl.ioctl(0, termios.TIOCSCTTY, 0)
            for number in (signal.SIGINT, signal.SIGQUIT, signal.SIGHUP, signal.SIGTERM):
                signal.signal(number, signal.SIG_DFL)

        self.process = subprocess.Popen(
            shell,
            cwd=self.project,
            env={
                "HOME": str(self.home),
                "PATH": os.environ["PATH"],
                "TERM": "xterm-256color",
                "PS1": "SHELL> ",
                "PYTHONDONTWRITEBYTECODE": "1",
            },
            stdin=self.slave,
            stdout=self.slave,
            stderr=self.slave,
            preexec_fn=controlling_terminal,
        )

    def at_prompt(self) -> bool:
        return self.text().rstrip().endswith("SHELL>")


# bash leaves the terminal as the stopped command left it; zsh puts back what the
# command had when it stopped.
SHELLS = {"bash": ["--norc", "--noprofile", "-i"], "zsh": ["-f", "-i"]}


@pytest.mark.parametrize("name", list(SHELLS))
def test_ctrl_z_then_fg_at_the_key_prompt_keeps_the_key_unseen(tmp_path, name):
    program = shutil.which(name)
    if program is None:
        pytest.skip(f"{name} is not installed")
    with served_in_thread(authorized(FEW)) as (gw,):
        client = Shell(tmp_path, session_config({"gw": gw.url}), [program, *SHELLS[name]])
        try:
            client.until(client.at_prompt)
            client.send(f"{sys.executable} -m gearfifth connect gw\r")
            client.until("Key (Enter stops): ")
            client.until(lambda: not client.echo())
            # Part of the key, then Ctrl-Z: what was typed before it is dropped.
            client.send(KEY[:6])
            client.send("\x1a")
            stopped = "Stopped" if name == "bash" else "suspended"
            client.until(lambda: stopped in client.text() and client.at_prompt())
            client.send("fg\r")
            # Back in the foreground, the prompt is shown again, without echo.
            client.until(lambda: client.text().count("Key (Enter stops): ") == 2)
            client.until(lambda: not client.echo())
            client.send(KEY + "\r")
            client.until("Model [1]: ")
            client.send("\r")
            client.until("removes it.")
            client.until(client.at_prompt)
            client.send("exit\r")
            assert client.wait() == 0
        finally:
            client.close()
    assert KEY not in client.text() and KEY[:6] not in client.text()
    assert credentials.saved_key("gw", client.home) == KEY
    assert [carries(seen, KEY) for seen in gw.requests] == [True]
    assert leaks(tmp_path) == []


@pytest.mark.parametrize("how", ["SIGTERM", "SIGHUP", "Ctrl-\\"])
def test_a_signal_at_the_key_prompt_puts_the_terminal_back(tmp_path, how):
    with served_in_thread(authorized(FEW)) as (gw,):
        config = session_config({"gw": gw.url})
        client = Pty(tmp_path, config, ["connect", "gw"], driver=REAL_DRIVER)
        try:
            client.until("Key (Enter stops): ")
            client.until(lambda: not client.echo())
            client.send(KEY[:12])
            if how == "Ctrl-\\":
                client.send("\x1c")
            else:
                # Gear Fifth is the one child of the shell this test started.
                child = subprocess.run(
                    ["pgrep", "-P", str(client.process.pid)], capture_output=True, text=True
                ).stdout.split()
                assert len(child) == 1, child
                os.kill(int(child[0]), getattr(signal, how))
            number = signal.SIGQUIT if how == "Ctrl-\\" else getattr(signal, how)
            assert client.wait() == 128 + number
        finally:
            client.close()
    settings = (tmp_path / "after.txt").read_text().split()
    assert "echo" in settings and "icanon" in settings
    assert "-echo" not in settings and "-icanon" not in settings
    assert KEY[:12] not in client.text()
    assert not (client.home / ".gearfifth/credentials.json").exists() and not gw.requests


def test_only_the_first_line_of_a_paste_is_the_key_in_the_shell(tmp_path):
    with served_in_thread(authorized(FEW)) as (gw,):
        config = session_config({"gw": gw.url})
        # Refused, the first line is asked again; the second is not sent as another key.
        client = Pty(tmp_path, config, ["connect", "gw"], driver=REAL_DRIVER, term="dumb")
        try:
            client.until("Key (Enter stops): ")
            client.until(lambda: not client.echo())
            client.send(f"{WRONG}\n{KEY}\r")
            client.until("gw did not accept this key.")
            client.until(lambda: client.text().count("Key (Enter stops): ") == 2)
            client.send("\r")
            client.until("Stopped; nothing was saved.")
            assert client.wait() == 1
        finally:
            client.close()
        refused = client.text()
        assert [seen.headers["authorization"] for seen in gw.requests] == [f"Bearer {WRONG}"]
        # Accepted, the first line is the key; the rest of the paste, even when it
        # arrives a moment later, is neither shown nor the answer to the next question.
        folder = tmp_path / "marked"
        folder.mkdir()
        client = Pty(folder, config, ["connect", "gw"], driver=REAL_DRIVER)
        try:
            client.until("Key (Enter stops): ")
            client.until(lambda: not client.echo())
            client.send(f"\x1b[200~{KEY}\r{OTHER[:12]}")
            time.sleep(0.2)  # The terminal sends the rest of the paste in a second write.
            client.send(f"{OTHER[12:]}\r\x1b[201~")
            client.until("Model [1]: ")
            client.send("\r")
            client.until("removes it.")
            assert client.wait() == 0
        finally:
            client.close()
    assert "No listed model" not in client.text()
    assert "Model in use: gw/vendor-a/large-coder" in client.text()
    assert [seen.headers["authorization"] for seen in gw.requests[1:]] == [f"Bearer {KEY}"]
    assert credentials.saved_key("gw", client.home) == KEY
    for key in (KEY, WRONG, OTHER, OTHER[12:]):
        assert key not in refused + client.text() and leaks(tmp_path, key) == []


FIRST_START_DRIVER = r"""
import asyncio
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, os.environ["TEST_HELPERS"])
from hosted_reroute import reroute
reroute(json.loads(os.environ["TEST_REROUTE"]))

home = Path(os.environ["HOME"])
(home / ".gearfifth").mkdir(exist_ok=True)
(home / ".gearfifth" / "config.toml").write_text(os.environ["TEST_CONFIG"])

from gearfifth.config import load_config
from gearfifth.connect_command import first_start

result = asyncio.run(first_start(home, load_config(Path.cwd(), home=home)))
sys.exit(0 if result is not None else 1)
"""


def test_the_first_start_shows_the_three_ways_and_runs_the_flow(tmp_path):
    with served_in_thread(authorized(FEW)) as (few,):
        hosted = {"openrouter": few.url}
        client = Pty(tmp_path, "", [], driver=FIRST_START_DRIVER, hosted=hosted)
        try:
            client.until("Provider (a number or a name; Enter stops): ")
            client.send("3\r")
            client.until("Key (Enter stops): ")
            client.send(KEY + "\r")
            client.until("Model [1]: ")
            client.send("\r")
            client.until("openrouter removes it.")
            assert client.wait() == 0
        finally:
            client.close()
    lines = shell_lines(client.output, 80)
    assert lines[:3] == [
        "No model is set yet. Connect one, and Gear Fifth keeps it for every start:",
        "a hosted service with its key, a model on this computer, or another address.",
        "",
    ]
    save_screen(lines[:24], "first-start-80x24")
    assert load_config(client.project, home=client.home)["model"]["provider"] == "openrouter"
    assert credentials.saved_key("openrouter", client.home) == KEY
    assert leaks(tmp_path) == []


def test_list_and_forget_from_the_shell_never_print_a_key(tmp_path):
    home = make_home(tmp_path, {})
    credentials.save_key("openrouter", KEY, home)
    run = [sys.executable, "-m", "gearfifth", "connect"]
    environment = {**os.environ, "HOME": str(home), "TERM": "dumb"}
    listed = subprocess.run(
        [*run, "--list"], cwd=tmp_path, env=environment, capture_output=True, text=True, timeout=20
    )
    assert listed.returncode == 0 and "  OpenRouter (openrouter)  saved key" in listed.stdout
    forgot = subprocess.run(
        [*run, "--forget", "openrouter"],
        cwd=tmp_path,
        env=environment,
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert forgot.stdout == "Removed the key saved for openrouter.\n"
    assert KEY not in listed.stdout + listed.stderr + forgot.stdout + forgot.stderr
    assert credentials.saved_services(home) == []
