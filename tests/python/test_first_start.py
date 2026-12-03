"""The first start and the model list, driven offline against loopback model servers."""

import asyncio
import dataclasses
import json
import os
import pty
import select
import socket
import subprocess
import sys
import time
import tomllib

import pytest
from hosted_reroute import reroute
from loopback_models import ModelServer, chat_chunks, model_list, reply, served_in_thread

from gearfifth import credentials, model_setup
from gearfifth.config import load_config
from gearfifth.first_start import first_start
from gearfifth.model_setup import ModelInfo, automatic_model, save_choice, server_from_value
from gearfifth.models_command import models_report, models_text
from gearfifth.providers.common import check_base_url
from gearfifth.providers.presets import PRESET_KEY_VARIABLES, PRESETS

VLLM = {
    ("GET", "/v1/models"): reply(
        200, {"object": "list", "data": [{"id": "m-two"}, {"id": "m-one", "max_model_len": 32768}]}
    )
}
EMPTY = {("GET", "/v1/models"): reply(200, {"object": "list", "data": []})}
MANY = {
    ("GET", "/v1/models"): reply(200, {"data": [{"id": f"model-{n:02d}"} for n in range(1, 26)]})
}


@pytest.fixture(autouse=True)
def no_installed_runtimes(monkeypatch):
    """Runtimes installed on this computer's PATH are not part of these tests."""
    monkeypatch.setattr("gearfifth.model_setup.default_program_path", lambda: "")


def folders(tmp_path):
    home, workspace = tmp_path / "home", tmp_path / "work"
    home.mkdir()
    workspace.mkdir()
    return home, workspace


def closed_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


class Answers:
    """Scripted answers; records each prompt, and None ends the input like Ctrl-D."""

    def __init__(self, *answers):
        self.answers, self.prompts = list(answers), []

    async def __call__(self, prompt):
        self.prompts.append(prompt)
        return self.answers.pop(0)


async def test_a_server_without_a_list_takes_a_typed_name_and_ctrl_d_saves_nothing(tmp_path):
    home, workspace = folders(tmp_path)
    async with ModelServer(EMPTY) as server:
        candidates = [("vllm", server.url + "/v1")]
        ask = Answers("", "my-model")
        saved = await first_start(home, ask, [].append, environ={}, candidates=candidates)
        assert ask.prompts == ["Model [ask again]: ", "Model [ask again]: "]
        assert saved.reference == "vllm/my-model"
        assert load_config(workspace, home=home)["model"]["model"] == "my-model"
        (home / ".gearfifth/config.toml").unlink()
        lines = []
        stopped = await first_start(
            home, Answers(None), lines.append, environ={}, candidates=candidates
        )
    assert stopped is None and lines[-1] == "Stopped; nothing was saved."
    assert not (home / ".gearfifth/config.toml").exists()


async def test_a_number_that_is_not_shown_is_asked_again_not_saved_as_a_name(tmp_path):
    home, _ = folders(tmp_path)
    lines = []
    async with ModelServer(MANY) as server:
        ask = Answers("21", "2")
        saved = await first_start(
            home, ask, lines.append, environ={}, candidates=[("vllm", server.url + "/v1")]
        )
    assert ask.prompts == ["Model [1]: ", "Model [1]: "]
    assert '"21" is not one of the choices; type a number from 1 to 20, or a model name.' in lines
    assert saved.reference == "vllm/model-02"


# Digits and numbers that are not ASCII: decimal digits of other scripts count as
# numbers; a superscript, a fraction, a roman or circled number is not a choice.
NUMBER_LIKE = ["²", "1²", "½", "Ⅻ", "⑤", "٢١", "２１"]


@pytest.mark.parametrize("typed", NUMBER_LIKE)
async def test_any_typed_number_is_a_choice_or_not_one_never_an_error(tmp_path, typed):
    home, _ = folders(tmp_path)
    lines = []
    async with ModelServer(MANY) as server, ModelServer(VLLM) as other:
        ask = Answers(typed, "", typed, "２")
        candidates = [("vllm", server.url + "/v1"), ("sglang", other.url + "/v1")]
        saved = await first_start(home, ask, lines.append, environ={}, candidates=candidates)
    assert ask.prompts == ["Provider [1]: ", "Provider [1]: ", "Model [1]: ", "Model [1]: "]
    assert f'"{typed}" is not one of the choices.' in lines
    assert (
        f'"{typed}" is not one of the choices; type a number from 1 to 20, or a model name.'
        in lines
    )
    # A fullwidth two is the number two, as int() reads it.
    assert saved.reference == "vllm/model-02"


@pytest.fixture
def hosted(monkeypatch):
    """``hosted(name, url)`` answers the hosted service ``name``'s own address from the
    loopback server at ``url``; every other address but this computer is refused."""
    for variable in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy", "ALL_PROXY"):
        monkeypatch.delenv(variable, raising=False)
    routes = {}
    undo = reroute(routes)

    def route(name, url):
        routes[check_base_url(PRESETS[name].endpoint)] = url + "/v1"

    try:
        yield route
    finally:
        undo()


async def test_model_list_names_the_model_in_use_and_servers_not_set_up(tmp_path, hosted):
    home, workspace = folders(tmp_path)
    sglang = {("GET", "/v1/models"): reply(200, {"data": [{"id": "s-1"}]})}
    groq = {("GET", "/v1/models"): reply(200, {"data": [{"id": "groq-model"}]})}
    async with ModelServer(VLLM) as vllm, ModelServer(sglang) as other, ModelServer(groq) as g:
        hosted("groq", g.url)
        candidates = [("vllm", vllm.url + "/v1"), ("sglang", other.url + "/v1")]
        found = other.url + "/v1"
        server = server_from_value(f"vllm {vllm.url}/v1", {})
        save_choice(home, server, ModelInfo("m-one", 32768), {})
        config = load_config(workspace, home=home)
        report = await models_report(
            config, environ={"GROQ_API_KEY": "secret-value"}, candidates=candidates
        )
    # The hosted service with a key was asked for its own list, with that key.
    assert g.requests[0].headers["authorization"] == "Bearer secret-value"
    assert (
        "Groq: GROQ_API_KEY is set; use it with: gearfifth --provider groq --model MODEL\n  groq-model"
        in models_text(report)
    )
    text = models_text(report)
    assert text.startswith("In use: vllm/m-one\n")
    assert "  vllm/m-one  (32768 tokens, in use)\n  vllm/m-two" in text
    assert f"SGLang at {found}: running, not set up yet\n  s-1" in text
    # SGLang answered away from its built-in address, so the command names the address.
    assert f"gearfifth --provider sglang --endpoint {found} --model MODEL" in text
    assert "Groq: GROQ_API_KEY is set" in text and "secret-value" not in json.dumps(report)
    assert [row["model"] for row in report["models"] if row["in_use"]] == ["m-one"]
    assert text.endswith("\ngearfifth connect saves a choice.")
    empty = await models_report(load_config(tmp_path, home=tmp_path / "work"), candidates=[])
    assert models_text(empty) == (
        "No model is set, and no model server answered on this computer.\n"
        "Run gearfifth connect to choose a provider: a hosted service, a model server here or "
        "another address."
    )


async def test_model_list_asks_an_anthropic_server_at_another_address_its_own_way(tmp_path):
    home, workspace = folders(tmp_path)
    routes = {("GET", "/v1/models"): model_list(["claude-gateway"])}
    async with ModelServer(routes) as gateway:
        (home / ".gearfifth").mkdir(exist_ok=True)
        (home / ".gearfifth/config.toml").write_text(
            'model = "gw/claude-gateway"\n[providers.gw]\napi = "anthropic"\n'
            f'endpoint = "{gateway.url}"\napi_key_env = "GW_KEY"\n'
        )
        config = load_config(workspace, home=home)
        report = await models_report(config, environ={"GW_KEY": "made-up-key"}, candidates=[])
        address = gateway.url
    (request,) = gateway.requests
    assert request.path == "/v1/models" and request.headers["x-api-key"] == "made-up-key"
    text = models_text(report)
    assert f"gw · Anthropic at {address}\n  gw/claude-gateway  (in use)" in text


async def test_model_list_names_a_hosted_service_whose_key_is_saved(tmp_path, hosted):
    home = tmp_path / "home"
    home.mkdir()
    credentials.save_key("deepseek", "made-up-saved-key", home)
    config = load_config(tmp_path, home=home)
    config["home"] = str(home)
    async with ModelServer({("GET", "/v1/models"): model_list(["deepseek-chat"])}) as server:
        hosted("deepseek", server.url)
        report = await models_report(config, environ={}, candidates=[])
    assert report["keys"] == [
        {
            "service": "deepseek",
            "label": "DeepSeek",
            "variable": "DEEPSEEK_API_KEY",
            "saved": True,
            "models": ["deepseek-chat"],
        }
    ]
    assert (
        "DeepSeek: a key is saved; use it with: gearfifth --provider deepseek --model MODEL"
        in models_text(report)
    )
    assert "made-up-saved-key" not in json.dumps(report) + models_text(report)


ROLES_BEFORE = (
    "# earlier server\n"
    'model = "claude-sonnet-4-5"\n'
    "\n[providers.hosted]\n"
    'endpoint = "https://models.example.test/v1"\n'
    "\n[model_roles.subagent]\n"
    'model = "claude-haiku-4-5"\n'
    "\n# review on the hosted server\n"
    "[model_roles.reviewer]\n"
    'model = "hosted/reviewer-model"\n'
    "\n[model_roles.editor]\n"
    'model = "claude-opus-4-5"\n'
    'effort = "high"\n'
    "\n[limits]\nmax_turns = 20\n"
)


async def first_start_with_roles(tmp_path, *answers, before=ROLES_BEFORE):
    tmp_path.mkdir(exist_ok=True)
    home, workspace = folders(tmp_path)
    (home / ".gearfifth").mkdir()
    (home / ".gearfifth/config.toml").write_text(before)
    lines, ask = [], Answers(*answers)
    async with ModelServer(VLLM) as server:
        saved = await first_start(
            home, ask, lines.append, environ={}, candidates=[("vllm", server.url + "/v1")]
        )
    config = load_config(workspace, home=home) if saved else None
    return saved, config, ask.prompts, lines, home


async def test_the_first_start_removes_roles_left_on_the_earlier_server_on_enter(tmp_path):
    from gearfifth.model_roles import selected_model

    saved, config, prompts, lines, home = await first_start_with_roles(tmp_path, "", "")
    assert prompts == ["Model [1]: ", "Remove them? [Y/n]: "]
    assert (
        "Your model roles subagent and editor were set for your earlier server, "
        "so they would not use this model." in lines
    )
    assert (
        "Removed the model roles subagent and editor, which were set for your earlier server."
        in lines
    )
    assert saved.removed_roles == ["subagent", "editor"]
    # The role on a declared server, the comments and every other line stay.
    assert set(config["model_roles"]) == {"reviewer"}
    assert selected_model(config, "editor") == {"provider": "vllm", "model": "m-one"}
    assert selected_model(config, "reviewer")["provider"] == "hosted"
    assert config["limits"]["max_turns"] == 20
    written = (home / ".gearfifth/config.toml").read_text()
    assert written.startswith("# earlier server\n")
    assert "# review on the hosted server\n[model_roles.reviewer]" in written


async def test_the_first_start_keeps_roles_on_no_and_names_them(tmp_path):
    saved, config, prompts, lines, _home = await first_start_with_roles(tmp_path, "", "n")
    assert prompts == ["Model [1]: ", "Remove them? [Y/n]: "]
    note = (
        "The model roles subagent and editor were set for your earlier server and now run on "
        "vllm; change or remove them under [model_roles]."
    )
    assert lines.count(note) == 1 and saved.removed_roles == []
    assert set(config["model_roles"]) == {"subagent", "reviewer", "editor"}


async def test_the_first_start_asks_nothing_about_roles_that_keep_their_server(tmp_path):
    same = (
        'model = "vllm/m-two"\n[providers.vllm]\nendpoint = "{}"\n'
        '[model_roles.subagent]\nmodel = "m-two"\n'
    )
    home, workspace = folders(tmp_path)
    (home / ".gearfifth").mkdir()
    async with ModelServer(VLLM) as server:
        (home / ".gearfifth/config.toml").write_text(same.format(server.url + "/v1"))
        ask, lines = Answers(""), []
        await first_start(
            home, ask, lines.append, environ={}, candidates=[("vllm", server.url + "/v1")]
        )
    assert ask.prompts == ["Model [1]: "] and "model role" not in "\n".join(lines)
    assert load_config(workspace, home=home)["model_roles"] == {"subagent": {"model": "m-two"}}


async def test_the_first_start_names_roles_it_cannot_remove_and_ctrl_d_saves_nothing(tmp_path):
    inline = (
        'model = "claude-sonnet-4-5"\nmodel_roles = { subagent = { model = "claude-haiku-4-5" } }\n'
    )
    saved, config, prompts, lines, _home = await first_start_with_roles(
        tmp_path / "inline", "", before=inline
    )
    assert prompts == ["Model [1]: "]
    assert (
        "The model role subagent was set for your earlier server and now runs on vllm; "
        "change or remove it under [model_roles]." in lines
    )
    assert config["model_roles"] == {"subagent": {"model": "claude-haiku-4-5"}}
    saved, _config, prompts, lines, home = await first_start_with_roles(tmp_path / "stop", "", None)
    assert saved is None and prompts[-1] == "Remove them? [Y/n]: "
    assert lines[-1] == "Stopped; nothing was saved."
    assert (home / ".gearfifth/config.toml").read_text() == ROLES_BEFORE


def test_without_a_terminal_the_first_line_is_the_connect_command(tmp_path):
    environment = {**os.environ, "HOME": str(tmp_path), "TERM": "dumb"}
    run = [sys.executable, "-m", "gearfifth"]
    result = subprocess.run(
        [*run, "Summarise notes.txt"],
        cwd=tmp_path,
        env=environment,
        input="",
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert result.returncode == 2
    lines = result.stderr.splitlines()
    assert lines[0] == "Gear Fifth: No model is set. Run: gearfifth connect"
    assert len(lines) <= 5 and not (tmp_path / ".gearfifth").exists()
    # gearfifth setup is gearfifth connect now: it says so, then runs connect.
    result = subprocess.run(
        [*run, "setup"], cwd=tmp_path, env=environment, input="", capture_output=True, text=True
    )
    assert result.returncode == 2
    assert result.stderr.splitlines() == [
        "gearfifth setup is now gearfifth connect.",
        "Gear Fifth: gearfifth connect reads the key from the keyboard, so run it in a "
        "terminal, or set the provider's key variable instead, such as OPENROUTER_API_KEY",
    ]
    listed = subprocess.run(
        [*run, "setup", "--list"],
        cwd=tmp_path,
        env=environment,
        input="",
        capture_output=True,
        text=True,
    )
    assert listed.returncode == 0 and listed.stdout.startswith("No provider is connected yet.")
    assert listed.stderr == "gearfifth setup is now gearfifth connect.\n"


def read_until(master, text, seen, timeout=20):
    deadline = time.monotonic() + timeout
    while text not in seen.decode(errors="replace"):
        assert time.monotonic() < deadline, seen.decode(errors="replace")
        if select.select([master], [], [], 0.1)[0]:
            try:
                seen.extend(os.read(master, 65536))
            except OSError:
                break
    return seen.decode(errors="replace")


HELLO = {("POST", "/v1/chat/completions"): reply(200, chat_chunks(text="Hello from the fixture."))}


def ollama(models, *, loaded=(), chat_only=()):
    """An Ollama imitation with ``models``; ``loaded`` ones are in memory."""
    return {
        ("GET", "/api/version"): reply(200, {"version": "0.12.0"}),
        ("GET", "/api/tags"): reply(200, {"models": [{"name": name} for name in models]}),
        ("GET", "/api/ps"): reply(
            200, {"models": [{"name": name, "context_length": 8192} for name in loaded]}
        ),
        ("POST", "/api/show"): lambda seen: (
            200,
            {
                "capabilities": ["completion"]
                + ([] if seen.body["model"] in chat_only else ["tools"])
            },
        ),
        **HELLO,
    }


def vllm(*names):
    return {("GET", "/v1/models"): model_list(names), **HELLO}


class FirstStart:
    """``gearfifth`` in a pseudo-terminal with no model set, a temporary home, and
    the given loopback servers in place of the default local ports; hosted services
    named in ``hosted`` answer at a loopback server too. ``moved`` instead gives a
    local runtime's built-in address and its earlier ones, by name, as loopback
    addresses; the search then asks only those, as ``default_local_candidates``
    lists them. ``again`` starts ``gearfifth`` once more in the same home."""

    def __init__(self, tmp_path, local=(), hosted=None, keys=None, args=None, moved=None):
        self.home, self.workspace = folders(tmp_path)
        hook = tmp_path / "hook"
        hook.mkdir()
        search = f"setup.default_local_candidates = lambda: {list(local)!r}\n"
        if moved is not None:
            search = (
                "import gearfifth.providers.presets as presets\n"
                f"moved = {dict(moved)!r}\n"
                "setup.LOCAL_ORDER = tuple(moved)\n"
                "for name, (endpoint, *rest) in moved.items():\n"
                "    preset = dataclasses.replace(presets.PRESETS[name], endpoint=endpoint)\n"
                "    presets.PRESETS[name], setup.EARLIER_ADDRESSES[name] = preset, tuple(rest)\n"
            )
        (hook / "sitecustomize.py").write_text(
            "import dataclasses\n"
            "import gearfifth.model_setup as setup\n"
            "import gearfifth.first_start as command\n"
            + search
            # Installed runtimes are looked for on an empty PATH, not this computer's.
            + "setup.default_program_path = lambda: ''\n"
            + f"addresses = {dict(hosted or {})!r}\n"
            "real = command.hosted_services\n"
            "command.hosted_services = lambda environ=None, home=None: [\n"
            "    dataclasses.replace(service, endpoint=addresses.get(service.preset, service.endpoint))\n"
            "    for service in real(environ, home)\n"
            "]\n"
        )
        environment = {
            name: value for name, value in os.environ.items() if name not in PRESET_KEY_VARIABLES
        }
        environment.update(HOME=str(self.home), TERM="dumb", PYTHONPATH=str(hook), **(keys or {}))
        self.environment = environment
        self.words = ["--workspace", str(self.workspace), "Say hello"] if args is None else args
        self.again()

    def again(self):
        master, slave = pty.openpty()
        self.master, self.seen = master, bytearray()
        self.process = subprocess.Popen(
            [sys.executable, "-m", "gearfifth", *self.words],
            cwd=self.workspace,
            env=self.environment,
            stdin=slave,
            stdout=slave,
            stderr=slave,
        )
        os.close(slave)

    def until(self, text):
        return read_until(self.master, text, self.seen)

    def send(self, text):
        os.write(self.master, text.encode())

    def finish(self):
        """The exit status and the whole screen, once the process has ended."""
        try:
            deadline = time.monotonic() + 20
            while time.monotonic() < deadline:
                if not select.select([self.master], [], [], 0.1)[0]:
                    if self.process.poll() is not None:
                        break
                    continue
                try:
                    chunk = os.read(self.master, 65536)
                except OSError:
                    break
                if not chunk:
                    break
                self.seen.extend(chunk)
            status = self.process.wait(timeout=20)
        finally:
            if self.process.poll() is None:
                self.process.kill()
                self.process.wait()
            os.close(self.master)
        return status, self.seen.decode(errors="replace").replace("\r\n", "\n")

    def model(self):
        return load_config(self.workspace, home=self.home)["model"]["model"]


CHANGE = "Change it with gearfifth connect, or /model for one session."


def test_a_first_start_with_one_server_and_one_model_asks_nothing(tmp_path):
    with served_in_thread(vllm("only-model")) as (server,):
        endpoint = server.url + "/v1"
        start = FirstStart(tmp_path, local=[("vllm", endpoint)])
        start.until("Hello from the fixture.")
        status, screen = start.finish()
    assert status == 0, screen
    assert screen.startswith(
        f"Found vLLM at {endpoint}.\nUsing vllm/only-model (saved).\n{CHANGE}\n"
    ), screen
    assert "[" not in screen.split("Using", 1)[0] and "No model is set yet" not in screen
    assert start.model() == "only-model"


def test_a_first_start_takes_the_one_loaded_model_of_several(tmp_path):
    with served_in_thread(ollama(["big:70b", "small:8b"], loaded=["small:8b"])) as (server,):
        start = FirstStart(tmp_path, local=[("ollama", server.url + "/v1")])
        start.until("Hello from the fixture.")
        status, screen = start.finish()
    assert status == 0, screen
    assert f"Using ollama/small:8b (saved).\n{CHANGE}" in screen and "Model [" not in screen
    assert start.model() == "small:8b"


def test_a_first_start_asks_one_question_when_no_model_of_several_is_loaded(tmp_path):
    with served_in_thread(vllm("m-one", "m-two")) as (server,):
        endpoint = server.url + "/v1"
        start = FirstStart(tmp_path, local=[("vllm", endpoint)])
        start.until("Model [1]: ")
        start.send("2\r")
        start.until("Hello from the fixture.")
        status, screen = start.finish()
    assert status == 0, screen
    assert screen.startswith(
        f"Found vLLM at {endpoint}.\n"
        "Which model should Gear Fifth use?\n"
        "  1. m-one\n"
        "  2. m-two\n"
        "Model [1]: 2\n"
        f"Using vllm/m-two (saved).\n{CHANGE}\n"
    ), screen
    assert "Provider [" not in screen and start.model() == "m-two"


def test_a_first_start_with_several_servers_asks_for_the_server_only(tmp_path):
    with served_in_thread(vllm("v-model"), vllm("s-model")) as (first, second):
        one, two = first.url + "/v1", second.url + "/v1"
        start = FirstStart(tmp_path, local=[("vllm", one), ("sglang", two)])
        start.until("Provider [1]: ")
        start.send("2\r")
        start.until("Hello from the fixture.")
        status, screen = start.finish()
    assert status == 0, screen
    assert screen.startswith(
        "Which provider should Gear Fifth use?\n"
        f"  1. vLLM at {one}\n"
        f"  2. SGLang at {two}\n"
        "Provider [1]: 2\n"
        f"Using sglang/s-model (saved).\n{CHANGE}\n"
    ), screen
    assert "Model [" not in screen and start.model() == "s-model"


LLAMA_PROPS = {"default_generation_settings": {"n_ctx": 8192}}


def llama_server(props=reply(200, LLAMA_PROPS)):
    """A llama-server imitation with one model."""
    return {("GET", "/props"): props, ("GET", "/v1/models"): model_list(["model.gguf"]), **HELLO}


@pytest.mark.parametrize("port", ["default", "earlier"])
def test_a_llama_server_found_at_either_port_is_reached_there_by_the_next_start(tmp_path, port):
    """At llama.cpp's built-in address (port 9931) the choice needs no address line;
    at its earlier port (8080) the address is saved. Either way the next start sends
    its request to the server that was found, and asks nothing."""
    with served_in_thread(llama_server()) as (server,):
        found = server.url + "/v1"
        closed = f"http://127.0.0.1:{closed_port()}/v1"
        default, earlier = (found, closed) if port == "default" else (closed, found)
        start = FirstStart(tmp_path, moved={"llamacpp": (default, earlier)})
        start.until("Hello from the fixture.")
        status, screen = start.finish()
        assert status == 0, screen
        assert screen.startswith(
            f"Found llama.cpp server at {found}.\nUsing llamacpp/model.gguf (saved).\n{CHANGE}\n"
        ), screen
        table = {"preset": "llamacpp", "models": {"model.gguf": {"context_window": 8192}}}
        if port == "earlier":
            table["endpoint"] = found
        assert tomllib.loads((start.home / ".gearfifth/config.toml").read_text()) == {
            "model": "llamacpp/model.gguf",
            "providers": {"llamacpp": table},
        }
        before = len(server.requests)
        start.again()
        start.until("Hello from the fixture.")
        status, screen = start.finish()
        assert status == 0, screen
        assert server.paths()[before:] == ["POST /v1/chat/completions"]
    assert "Found" not in screen and "Provider [" not in screen and "Model [" not in screen, screen


async def test_with_llama_servers_on_both_ports_the_one_at_its_default_comes_first(
    tmp_path, monkeypatch
):
    """A current llama-server and an earlier build or a Docker image can run side by
    side. The search lists a runtime's built-in address before its earlier ones and
    keeps that order however fast each answers, so Enter takes the server on 9931,
    whose choice needs no address line."""
    home, _ = folders(tmp_path)

    async def late(_seen):
        await asyncio.sleep(0.3)
        return 200, LLAMA_PROPS

    async with ModelServer(llama_server(late)) as current, ModelServer(llama_server()) as older:
        default, earlier = current.url + "/v1", older.url + "/v1"
        preset = dataclasses.replace(PRESETS["llamacpp"], endpoint=default)
        monkeypatch.setitem(PRESETS, "llamacpp", preset)
        monkeypatch.setattr(model_setup, "EARLIER_ADDRESSES", {"llamacpp": (earlier,)})
        monkeypatch.setattr(model_setup, "LOCAL_ORDER", ("llamacpp",))
        lines, ask = [], Answers("")
        saved = await first_start(home, ask, lines.append, environ={})
    assert ask.prompts == ["Provider [1]: "] and saved.reference == "llamacpp/model.gguf"
    assert lines[:3] == [
        "Which provider should Gear Fifth use?",
        f"  1. llama.cpp server at {default}",
        f"  2. llama.cpp server at {earlier}",
    ]
    table = tomllib.loads((home / ".gearfifth/config.toml").read_text())["providers"]["llamacpp"]
    assert "endpoint" not in table


def test_a_first_start_does_not_take_a_loaded_chat_only_model_silently(tmp_path):
    routes = ollama(["chat:1b", "tools:8b"], loaded=["chat:1b"], chat_only=["chat:1b"])
    with served_in_thread(routes) as (server,):
        start = FirstStart(tmp_path, local=[("ollama", server.url + "/v1")])
        text = start.until("Model [2]: ")
        assert "  1. chat:1b (8192 tokens, no tool calls: chat only, loaded)\n" in text.replace(
            "\r\n", "\n"
        )
        start.send("\r")
        start.until("Hello from the fixture.")
        status, screen = start.finish()
    assert status == 0, screen
    assert f"Using ollama/tools:8b (saved).\n{CHANGE}" in screen and start.model() == "tools:8b"


def test_a_first_start_with_one_hosted_key_and_no_local_server(tmp_path):
    with served_in_thread(vllm("hosted/model")) as (service,):
        start = FirstStart(
            tmp_path,
            hosted={"openrouter": service.url + "/v1"},
            keys={"OPENROUTER_API_KEY": "fixture-key"},
        )
        start.until("Hello from the fixture.")
        status, screen = start.finish()
        listing = [seen for seen in service.requests if seen.path == "/v1/models"]
    assert status == 0, screen
    assert screen.startswith(
        "Found OpenRouter (key in OPENROUTER_API_KEY).\n"
        f"Using openrouter/hosted/model (saved).\n{CHANGE}\n"
    ), screen
    # The key goes with the model list; the session then uses the saved choice.
    assert [seen.headers.get("authorization") for seen in listing] == ["Bearer fixture-key"]
    assert "fixture-key" not in (start.home / ".gearfifth/config.toml").read_text()


def test_a_first_start_that_finds_nothing_offers_the_ways_to_connect(tmp_path):
    start = FirstStart(tmp_path, local=[("vllm", f"http://127.0.0.1:{closed_port()}/v1")])
    start.until("Provider (a number or a name; Enter stops): ")
    start.send("\r")
    status, screen = start.finish()
    assert status == 1
    assert screen.startswith(
        "No model is set yet. Connect one, and Gear Fifth keeps it for every start:\n"
        "a hosted service with its key, a model on this computer, or another address.\n"
        "\nConnect a provider\n"
    ), screen
    # Stopped there, it says so in one line: the lead named the ways to connect.
    assert screen.endswith(
        "Stopped; nothing was saved. Run gearfifth connect when you are ready.\n"
    ), screen
    assert "Gear Fifth needs a model" not in screen
    assert not (start.home / ".gearfifth/config.toml").exists()


async def test_a_first_start_without_a_way_to_connect_says_how_to_get_a_model(tmp_path):
    home, _ = folders(tmp_path)
    lines, ask = [], Answers()
    saved = await first_start(
        home,
        ask,
        lines.append,
        environ={},
        candidates=[("vllm", f"http://127.0.0.1:{closed_port()}/v1")],
    )
    assert saved is None and ask.prompts == []
    assert lines[0] == "Gear Fifth needs a model, and none is set up yet. Either:"
    assert len(lines) == 4


async def test_a_first_start_takes_a_hosted_service_whose_key_is_saved(tmp_path, monkeypatch):
    home, _ = folders(tmp_path)
    credentials.save_key("groq", "made-up-saved-key", home)
    lines, ask = [], Answers()
    routes = {
        ("GET", "/models"): lambda seen: (
            200 if seen.headers.get("authorization") == "Bearer made-up-saved-key" else 401,
            {"object": "list", "data": [{"id": "only-model"}]},
        )
    }
    async with ModelServer(routes) as server:
        # Groq at a loopback address; the saved key goes only to the service's own address.
        monkeypatch.setitem(
            PRESETS, "groq", dataclasses.replace(PRESETS["groq"], endpoint=server.url)
        )
        saved = await first_start(
            home,
            ask,
            lines.append,
            environ={},
            candidates=[("vllm", f"http://127.0.0.1:{closed_port()}/v1")],
        )
    assert (
        server.requests and "made-up-saved-key" not in (home / ".gearfifth/config.toml").read_text()
    )
    assert ask.prompts == [] and saved.reference == "groq/only-model"
    assert lines == ["Found Groq (saved key).", "Using groq/only-model (saved).", CHANGE]


def test_gearfifth_setup_says_it_is_now_connect_and_runs_it(tmp_path):
    with served_in_thread(vllm("only-model")) as (server,):
        endpoint = server.url + "/v1"
        start = FirstStart(tmp_path, local=[("vllm", endpoint)], args=["setup"])
        start.until("Provider (a number or a name; Enter stops): ")
        start.send("9\r")
        start.until("Server [1]: ")
        start.send("\r")
        start.until("Model [1]: ")
        start.send("\r")
        start.until("Model in use: vllm/only-model")
        status, screen = start.finish()
    assert status == 0, screen
    assert screen.startswith("gearfifth setup is now gearfifth connect.\n\nConnect a provider\n"), (
        screen
    )
    assert f"Connected to vLLM at {endpoint}. Model in use: vllm/only-model" in screen
    assert start.model() == "only-model"


async def test_a_first_start_says_when_the_only_model_can_only_chat(tmp_path):
    home, workspace = folders(tmp_path)
    routes = ollama(["chat:1b"], chat_only=["chat:1b"])
    lines, ask = [], Answers()
    async with ModelServer(routes) as server:
        endpoint = server.url + "/v1"
        saved = await first_start(
            home, ask, lines.append, environ={}, candidates=[("ollama", endpoint)]
        )
    assert ask.prompts == [] and saved.reference == "ollama/chat:1b"
    assert lines == [
        f"Found Ollama at {endpoint}.",
        "Using ollama/chat:1b (saved). It makes no tool calls, so it can only chat.",
        CHANGE,
    ]


async def test_ctrl_d_at_a_first_start_question_saves_nothing(tmp_path):
    home, _ = folders(tmp_path)
    lines = []
    async with ModelServer(vllm("m-one", "m-two")) as server:
        saved = await first_start(
            home, Answers(None), lines.append, environ={}, candidates=[("vllm", server.url + "/v1")]
        )
    assert saved is None and lines[-1] == "Stopped; nothing was saved."
    assert not (home / ".gearfifth/config.toml").exists()


def test_the_automatic_choice_takes_only_a_sole_or_sole_loaded_model():
    chat = ModelInfo("chat", tools=False, loaded=True)
    able = ModelInfo("able", tools=True)
    assert automatic_model([chat]) is chat
    assert automatic_model([able, ModelInfo("other")]) is None
    assert automatic_model([chat, able]) is None
    assert automatic_model([ModelInfo("a", loaded=True), able]).id == "a"
    assert automatic_model([chat, ModelInfo("b", tools=False)]) is chat
    assert automatic_model([]) is None
