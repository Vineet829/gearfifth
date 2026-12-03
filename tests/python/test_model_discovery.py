"""Finding local model runtimes: current and earlier default addresses, router mode,
loading models, models partly outside video memory, servers without models and
runtimes installed but not running. Everything runs against loopback imitation
servers and fake programs on a temporary PATH; no runtime is started and no
default port of this computer is asked."""

import asyncio
import socket
import threading
import time

import httpx
import pytest
from loopback_models import (
    ModelServer,
    chat_chunks,
    llamacpp_loading,
    llamacpp_router,
    lmstudio_routes,
    ollama_routes,
    reply,
    stalled,
)

from gearfifth.connect_command import Flow, Lines
from gearfifth.first_start import first_start
from gearfifth.model_setup import (
    ModelInfo,
    Server,
    automatic_model,
    default_local_candidates,
    empty_server_hint,
    find_installed,
    find_local_servers,
    list_models,
    model_question,
    plan_choice,
)
from gearfifth.models_command import models_report, models_text
from gearfifth.protocol import GearFifthError
from gearfifth.providers.common import RetryPolicy
from gearfifth.providers.openai import OpenAiCompatProvider
from gearfifth.providers.presets import PRESETS


def closed_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


class Answers:
    def __init__(self, *answers):
        self.answers, self.prompts = list(answers), []

    async def __call__(self, prompt):
        self.prompts.append(prompt)
        return self.answers.pop(0)


def programs(folder, *names, content=b'#!/bin/sh\ntouch "$0.ran"\n'):
    """Fake programs in ``folder``; each would leave a marker file if it ever ran."""
    folder.mkdir(exist_ok=True)
    for name in names:
        path = folder / name
        path.write_bytes(content)
        path.chmod(0o755)
    return str(folder)


# ------------------------------------------------------------ addresses


def test_llamacpp_is_asked_at_its_current_and_its_earlier_default_address():
    # llama-server's default port is 9931 since build b11521; 8080 before, and in
    # its Docker images. mlx-lm also uses 8080, so that address is asked once and
    # told apart by /props.
    assert PRESETS["llamacpp"].endpoint == "http://127.0.0.1:9931/v1"
    assert default_local_candidates() == [
        ("ollama", "http://localhost:11434/v1"),
        ("lmstudio", "http://127.0.0.1:1234/v1"),
        ("llamacpp", "http://127.0.0.1:9931/v1"),
        ("llamacpp", "http://127.0.0.1:8080/v1"),
        ("vllm", "http://127.0.0.1:8000/v1"),
        ("sglang", "http://127.0.0.1:30000/v1"),
    ]


def test_a_server_found_at_an_earlier_default_address_is_saved_with_that_address():
    label = PRESETS["llamacpp"].label
    current = Server("llamacpp", label, "http://127.0.0.1:9931/v1", True)
    earlier = Server("llamacpp", label, "http://127.0.0.1:8080/v1", True)
    text, *_ = plan_choice("", current, ModelInfo("m.gguf"))
    assert "endpoint" not in text and 'preset = "llamacpp"' in text
    text, *_ = plan_choice("", earlier, ModelInfo("m.gguf"))
    assert 'endpoint = "http://127.0.0.1:8080/v1"' in text


async def test_router_mode_and_a_loading_server_are_llamacpp_not_another_server():
    plain = {
        ("GET", "/props"): reply(200, {"default_generation_settings": {"n_ctx": 8192}}),
        ("GET", "/v1/models"): reply(200, {"data": [{"id": "m.gguf"}]}),
    }
    mlx = {("GET", "/v1/models"): reply(200, {"object": "list", "data": [{"id": "mlx/m"}]})}
    async with (
        ModelServer(llamacpp_router({"org/a:Q4": "loaded"})) as router,
        ModelServer(llamacpp_loading()) as loading,
        ModelServer(plain) as earlier,
        ModelServer(mlx) as other,
    ):
        found = await find_local_servers(
            [
                ("llamacpp", router.url + "/v1"),
                ("llamacpp", loading.url + "/v1"),
                ("llamacpp", earlier.url + "/v1"),
                ("llamacpp", other.url + "/v1"),
            ]
        )
    assert [(server.preset, server.loading) for server in found] == [
        ("llamacpp", False),
        ("llamacpp", True),
        ("llamacpp", False),
        ("mlx", False),
    ]
    assert found[1].label == "llama.cpp server"
    # Discovery only reads; nothing asks a runtime to load or download a model.
    assert all(path.startswith("GET ") for path in router.paths() + loading.paths())


async def test_all_probes_together_end_within_twice_the_timeout():
    release = threading.Event()
    routes = {(method, path): stalled(release) for method, path in llamacpp_loading()}
    async with (
        ModelServer({("GET", "/api/version"): stalled(release)}) as ollama,
        ModelServer(routes) as llamacpp,
        ModelServer({("GET", "/v1/models"): stalled(release)}) as vllm,
    ):
        started = time.monotonic()
        try:
            found = await find_local_servers(
                [
                    ("ollama", ollama.url + "/v1"),
                    ("llamacpp", llamacpp.url + "/v1"),
                    ("vllm", vllm.url + "/v1"),
                    ("sglang", f"http://127.0.0.1:{closed_port()}/v1"),
                ],
                timeout=0.25,
            )
            elapsed = time.monotonic() - started
        finally:
            # The servers close only once their stalled replies are let go.
            release.set()
    assert found == []
    # A stalled reply ends at the first request's read timeout; all are asked at once.
    assert 0.25 <= elapsed < 1.0, elapsed
    started = time.monotonic()
    assert await find_local_servers([("vllm", f"http://127.0.0.1:{closed_port()}/v1")]) == []
    assert time.monotonic() - started < 0.5


async def test_a_server_that_trickles_its_reply_is_given_up_on_at_the_deadline():
    # Each byte comes within the read timeout, so only the overall limit of twice
    # the timeout per address ends the probe.
    async def trickle(reader, writer):
        try:
            await reader.readuntil(b"\r\n\r\n")
            writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 1000000\r\n\r\n{")
            while True:
                await writer.drain()
                await asyncio.sleep(0.05)
                writer.write(b" ")
        except (ConnectionError, asyncio.CancelledError):
            pass
        finally:
            writer.close()

    server = await asyncio.start_server(trickle, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    try:
        started = time.monotonic()
        found = await find_local_servers(
            [("ollama", f"http://127.0.0.1:{port}/v1"), ("vllm", f"http://127.0.0.1:{port}/v1")],
            timeout=0.25,
        )
        elapsed = time.monotonic() - started
    finally:
        server.close()
    assert found == []
    assert 0.5 <= elapsed < 1.2, elapsed


# ------------------------------------------------------- installed programs


def test_installed_runtimes_are_found_on_the_path_without_running_them(tmp_path):
    folder = programs(tmp_path / "bin", "ollama", "llama-server", "vllm")
    found = find_installed((), folder)
    assert [(item.preset, item.program, item.start) for item in found] == [
        ("ollama", "ollama", "ollama serve"),
        ("llamacpp", "llama-server", "llama-server -m MODEL.gguf"),
        ("vllm", "vllm", "vllm serve MODEL"),
    ]
    # A runtime that answers is not named again.
    assert [item.preset for item in find_installed({"ollama", "vllm"}, folder)] == ["llamacpp"]
    assert find_installed((), "") == []
    assert not list((tmp_path / "bin").glob("*.ran"))


def test_only_an_executable_program_counts_and_a_llama_script_is_not_llamacpp(tmp_path):
    folder = tmp_path / "bin"
    programs(folder, "llama")  # a script of that name, from another package
    (folder / "lms").write_text("not executable")
    assert find_installed((), str(folder)) == []
    native = programs(tmp_path / "native", "llama", content=b"\x7fELF\x02\x01\x01")
    found = find_installed((), native)
    assert [(item.program, item.start) for item in found] == [
        ("llama", "llama serve -hf USER/MODEL")
    ]


# ------------------------------------------------------------ model state


async def test_ollama_reports_models_partly_or_wholly_outside_video_memory():
    running = [("half:8b", 8192, 1000, 520), ("cpu:8b", 4096, 1000, 0), ("gpu:8b", 4096, 900, 900)]
    routes = ollama_routes(["half:8b", "cpu:8b", "gpu:8b", "idle:8b"], running=running)
    async with ModelServer(routes) as server:
        models = await list_models(Server("ollama", "Ollama", server.url + "/v1", True))
    shares = {model.id: (model.loaded, model.cpu_share) for model in models}
    assert shares == {
        "cpu:8b": (True, 100),
        "gpu:8b": (True, None),
        "half:8b": (True, 48),
        "idle:8b": (False, None),
    }
    labels = dict(model_question(models).options)
    assert labels["half:8b"] == "half:8b (8192 tokens, loaded, 48% on the CPU)"
    assert labels["cpu:8b"] == "cpu:8b (4096 tokens, loaded, on the CPU)"
    assert labels["gpu:8b"] == "gpu:8b (4096 tokens, loaded)"


async def test_router_mode_lists_each_model_with_its_own_status_and_loads_none():
    statuses = {
        "org/ready:Q4": "loaded",
        "org/coming:Q4": "loading",
        "org/idle:Q4": "unloaded",
        "org/asleep:Q4": "sleeping",
        "org/fetching:Q4": "downloading",
    }
    routes = llamacpp_router(statuses, {"org/ready:Q4": 32768})
    async with ModelServer(routes) as server:
        models = await list_models(Server("llamacpp", "llama.cpp", server.url + "/v1", True))
        seen = server.requests
    by_id = {model.id: model for model in models}
    assert by_id["org/ready:Q4"] == ModelInfo("org/ready:Q4", 32768, None, True)
    assert by_id["org/coming:Q4"].loading and not by_id["org/coming:Q4"].loaded
    assert not by_id["org/idle:Q4"].loaded and by_id["org/idle:Q4"].note == ""
    assert by_id["org/asleep:Q4"].note == "asleep; loads again when used"
    assert by_id["org/fetching:Q4"].note == "still downloading"
    # Loaded and loading models come first; the window is read for loaded ones only,
    # and never in a way that would load a model.
    assert [model.id for model in models][:2] == ["org/coming:Q4", "org/ready:Q4"]
    asked = [item.query for item in seen if item.path == "/props" and item.query]
    assert asked == ["model=org%2Fready%3AQ4&autoload=false"]
    assert all(item.method == "GET" for item in seen)
    labels = dict(model_question(models).options)
    assert labels["org/coming:Q4"] == "org/coming:Q4 (loading)"


def test_a_model_that_is_loading_counts_as_the_one_in_memory():
    models = [ModelInfo("a", loading=True), ModelInfo("b")]
    assert automatic_model(models) == models[0]
    assert model_question(models).default == "a"


async def test_a_llamacpp_server_that_is_loading_says_so_instead_of_failing():
    async with ModelServer(llamacpp_loading()) as server:
        endpoint = server.url + "/v1"
        with pytest.raises(GearFifthError) as caught:
            await list_models(Server("llamacpp", "llama.cpp server", endpoint, True))
    assert caught.value.code == "model_loading"
    assert caught.value.message == f"llama.cpp at {endpoint} is still loading its model."


def test_servers_without_models_name_their_own_command_and_no_model():
    assert empty_server_hint("ollama") == (
        "Ollama has no models yet. Download one with: ollama pull MODEL"
    )
    assert empty_server_hint("lmstudio") == (
        "LM Studio has no models yet. Download one with: lms get MODEL"
    )
    assert empty_server_hint("llamacpp") == (
        "llama.cpp server has no models yet. Stop it and start it with one: "
        "llama-server -hf USER/MODEL:TAG"
    )
    assert empty_server_hint("vllm") == "" and empty_server_hint(None) == ""


# ---------------------------------------------------- what the user is told


async def test_connect_names_installed_runtimes_with_their_start_lines(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    folder = programs(tmp_path / "bin", "ollama", "lms")
    said, answers = [], ["A model on this computer", None]

    async def ask(prompt):
        return answers.pop(0)

    flow = Flow(
        Lines(ask, ask, said.append),
        home,
        {},
        environ={},
        candidates=[("ollama", f"http://127.0.0.1:{closed_port()}/v1")],
        search_path=folder,
    )
    assert await flow.run() is None
    assert (
        "No model server answered on this computer. Ollama is installed here but not running; "
        "start it with: ollama serve. LM Studio is installed here but not running; start it "
        "with: lms server start. Then choose Look again." in said
    )
    assert not list((tmp_path / "bin").glob("*.ran"))


async def test_a_first_start_that_finds_an_installed_runtime_names_its_start_line(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    lines = []
    saved = await first_start(
        home,
        Answers(),
        lines.append,
        environ={},
        candidates=[("ollama", f"http://127.0.0.1:{closed_port()}/v1")],
        search_path=programs(tmp_path / "bin", "ollama"),
    )
    assert saved is None
    assert lines == [
        "Ollama is installed here but not running. Start it with: ollama serve",
        "",
        # B4-5: the same line also ends steps that checked a key, so it says "set up".
        "Gear Fifth needs a model, and none is set up yet. Either:",
        "  start Ollama, installed here: ollama serve",
        "  or connect a provider, such as a hosted service: gearfifth connect",
        "Then run gearfifth again.",
    ]


async def test_a_first_start_on_a_server_without_models_names_its_download_command(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    lines, ask = [], Answers(None)
    async with ModelServer(ollama_routes()) as server:
        saved = await first_start(
            home,
            ask,
            lines.append,
            environ={},
            candidates=[("ollama", server.url + "/v1")],
            search_path="",
        )
    assert saved is None and ask.prompts == ["Model [ask again]: "]
    assert lines[1:4] == [
        "Ollama has no models yet. Download one with: ollama pull MODEL",
        "Which model should Gear Fifth use?",
        "Type the model's name as the server knows it, or press Enter to ask again.",
    ]
    async with ModelServer(lmstudio_routes()) as server:
        lines = []
        await first_start(
            home,
            Answers(None),
            lines.append,
            environ={},
            candidates=[("lmstudio", server.url + "/v1")],
            search_path="",
        )
    assert "LM Studio has no models yet. Download one with: lms get MODEL" in lines


async def test_a_first_start_waits_for_a_loading_llamacpp_on_enter(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    routes = llamacpp_loading()
    ready = {
        ("GET", "/props"): reply(200, {"default_generation_settings": {"n_ctx": 16384}}),
        ("GET", "/v1/models"): reply(200, {"data": [{"id": "m.gguf"}]}),
    }

    class Ready(Answers):
        async def __call__(self, prompt):
            routes.update(ready)  # the model finished loading while the user waited
            return await super().__call__(prompt)

    lines = []
    async with ModelServer(routes) as server:
        endpoint = server.url + "/v1"
        saved = await first_start(
            home,
            Ready("", ""),
            lines.append,
            environ={},
            candidates=[("llamacpp", endpoint)],
            search_path="",
        )
    assert lines[:4] == [
        f"Found llama.cpp server at {endpoint} (loading its model).",
        f"llama.cpp at {endpoint} is still loading its model.",
        "Which model should Gear Fifth use?",
        "Type the model's name as the server knows it, or press Enter to ask again.",
    ]
    assert saved.reference == "llamacpp/m.gguf"
    assert "Using llamacpp/m.gguf (saved)." in lines


async def test_a_first_start_says_when_its_model_is_loading_or_outside_video_memory(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    lines = []
    routes = ollama_routes(["big:27b"], running=[("big:27b", 8192, 1000, 520)])
    async with ModelServer(routes) as server:
        await first_start(
            home,
            Answers(),
            lines.append,
            environ={},
            candidates=[("ollama", server.url + "/v1")],
            search_path="",
        )
    assert lines[-1] == "Ollama holds 48% of it outside video memory, so replies are slower."
    (home / ".gearfifth/config.toml").unlink()
    lines = []
    async with ModelServer(llamacpp_router({"org/m:Q4": "loading"})) as server:
        await first_start(
            home,
            Answers(),
            lines.append,
            environ={},
            candidates=[("llamacpp", server.url + "/v1")],
            search_path="",
        )
    assert lines[-1] == (
        "llama.cpp server is still loading it; the first reply waits until it is ready."
    )


async def test_the_model_list_reports_each_new_situation(tmp_path):
    from gearfifth.config import load_config

    (tmp_path / "home").mkdir()
    config = load_config(tmp_path, home=tmp_path / "home")
    routes = ollama_routes(["half:8b"], running=[("half:8b", 8192, 1000, 520)])
    async with (
        ModelServer(routes) as ollama,
        ModelServer(lmstudio_routes()) as lmstudio,
        ModelServer(llamacpp_loading()) as llamacpp,
    ):
        report = await models_report(
            config,
            environ={},
            candidates=[
                ("ollama", ollama.url + "/v1"),
                ("lmstudio", lmstudio.url + "/v1"),
                ("llamacpp", llamacpp.url + "/v1"),
            ],
            search_path=programs(tmp_path / "bin", "ollama", "vllm"),
        )
        text = models_text(report)
        urls = ollama.url, lmstudio.url, llamacpp.url
    assert report["installed"] == [
        {"server": "vllm", "label": "vLLM", "program": "vllm", "start": "vllm serve MODEL"}
    ]
    assert f"Ollama at {urls[0]}/v1: running, not set up yet\n  half:8b  (loaded, 48% on " in (text)
    assert (
        f"LM Studio at {urls[1]}/v1: running, not set up yet\n"
        "  LM Studio has no models yet. Download one with: lms get MODEL\n"
    ) in text
    assert f"at {urls[2]}/v1: running, still loading its model, not set up yet\n" in text
    assert "Installed here but not running; start one with its line:\n  vLLM: vllm serve MODEL" in (
        text
    )
    empty = await models_report(
        config, environ={}, candidates=[], search_path=programs(tmp_path / "bin", "ollama")
    )
    assert models_text(empty) == (
        "No model is set, and no model server answered on this computer.\n"
        "Installed here but not running; start one with its line:\n"
        "  Ollama: ollama serve\n"
        "  vLLM: vllm serve MODEL\n"
        "Run gearfifth connect to choose a provider: a hosted service, a model server here or "
        "another address."
    )


# ------------------------------------------------------------ waiting

HELLO = {
    "model": "m",
    "system": "",
    "messages": [{"role": "user", "content": [{"type": "text", "text": "hi"}]}],
}


async def test_local_servers_may_take_long_for_a_first_reply_and_others_do_not():
    seen = []

    async def respond(request):
        seen.append((request.url.host, request.extensions["timeout"]))
        return httpx.Response(200, content=b"data: [DONE]\n\n")

    for base in (
        "http://127.0.0.1:9931/v1",
        "http://localhost:11434/v1",
        "https://x.example.test/v1",
    ):
        provider = OpenAiCompatProvider(
            "openai-compatible", base, None, "m", transport=httpx.MockTransport(respond)
        )
        [_ async for _ in provider.stream(HELLO)]
    reads = {host: timeout["read"] for host, timeout in seen}
    assert reads == {"127.0.0.1": 1800, "localhost": 1800, "x.example.test": 300}
    # Connecting keeps its short limit everywhere.
    assert {timeout["connect"] for _, timeout in seen} == {30}


async def test_a_local_server_that_is_not_there_is_noticed_at_once():
    provider = OpenAiCompatProvider(
        "openai-compatible",
        f"http://127.0.0.1:{closed_port()}/v1",
        None,
        "m",
        retry=RetryPolicy(max_attempts=1),
    )
    started = time.monotonic()
    with pytest.raises(GearFifthError) as caught:
        [_ async for _ in provider.stream(HELLO)]
    assert caught.value.code == "provider_network"
    assert time.monotonic() - started < 2


async def test_a_slow_first_reply_from_a_local_server_is_still_taken():
    async def slow(_seen):
        await asyncio.sleep(0.3)
        return 200, chat_chunks(text="after a cold start")

    async with ModelServer({("POST", "/v1/chat/completions"): slow}) as server:
        provider = OpenAiCompatProvider("openai-compatible", server.url + "/v1", None, "m")
        events = [event async for event in provider.stream(HELLO)]
    assert {"type": "text_delta", "text": "after a cold start"} in events, events


def test_by_default_the_path_of_this_process_is_searched(tmp_path, monkeypatch):
    monkeypatch.setenv("PATH", programs(tmp_path / "bin", "sglang"))
    assert [item.start for item in find_installed()] == ["sglang serve --model-path MODEL"]
    assert not list((tmp_path / "bin").glob("*.ran"))
