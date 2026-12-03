"""Guided setup and model listing talk only to local ports or the configured endpoint."""

import os
import stat
import tomllib

import pytest
from loopback_models import ModelServer, reply

from gearfifth import credentials
from gearfifth.config import load_config
from gearfifth.model_setup import (
    ModelInfo,
    Server,
    choose_session_model,
    default_local_candidates,
    find_local_servers,
    first_start_text,
    hosted_services,
    list_configured_models,
    list_models,
    model_question,
    plan_choice,
    save_choice,
    server_from_value,
    server_question,
)
from gearfifth.protocol import GearFifthError
from gearfifth.providers import create_provider

OLLAMA = {
    ("GET", "/api/version"): reply(200, {"version": "0.12.0"}),
    ("GET", "/api/tags"): reply(
        200, {"models": [{"name": "qwen3:8b"}, {"name": "gemma:2b"}, {"name": "phi:3"}]}
    ),
    ("GET", "/api/ps"): reply(200, {"models": [{"name": "qwen3:8b", "context_length": 16384}]}),
    ("POST", "/api/show"): lambda seen: (
        200,
        {
            "capabilities": ["completion", "tools"]
            if seen.body["model"] == "qwen3:8b"
            else ["completion"],
            "model_info": {"general.architecture": "x", "x.context_length": 40960},
        },
    ),
}
LLAMACPP = {
    ("GET", "/props"): reply(200, {"default_generation_settings": {"n_ctx": 8192}}),
    ("GET", "/v1/models"): reply(
        200, {"data": [{"id": "model.gguf", "meta": {"n_ctx_train": 131072}}]}
    ),
}
MLX = {("GET", "/v1/models"): reply(200, {"object": "list", "data": [{"id": "mlx-community/m"}]})}
LMSTUDIO = {
    ("GET", "/api/v1/models"): reply(
        200,
        {
            "models": [
                {
                    "type": "llm",
                    "key": "google/gemma",
                    "max_context_length": 262144,
                    "loaded_instances": [{"id": "g", "config": {"context_length": 4096}}],
                    "capabilities": {"trained_for_tool_use": True, "vision": False},
                },
                {"type": "embedding", "key": "embed"},
                {"type": "llm", "key": "plain", "loaded_instances": []},
            ]
        },
    )
}
VLLM = {
    ("GET", "/v1/models"): reply(
        200, {"object": "list", "data": [{"id": "Qwen/Qwen3-8B", "max_model_len": 32768}]}
    )
}


async def test_find_local_servers_identifies_each_runtime_by_its_own_endpoints():
    async with (
        ModelServer(OLLAMA) as ollama,
        ModelServer(LLAMACPP) as llamacpp,
        ModelServer(MLX) as mlx,
        ModelServer(LMSTUDIO) as lmstudio,
        ModelServer(VLLM) as vllm,
        ModelServer({}) as silent,
    ):
        found = await find_local_servers(
            [
                ("ollama", ollama.url + "/v1"),
                ("llamacpp", llamacpp.url + "/v1"),
                ("llamacpp", mlx.url + "/v1"),
                ("lmstudio", lmstudio.url + "/v1"),
                ("vllm", vllm.url + "/v1"),
                ("sglang", silent.url + "/v1"),
            ]
        )
    assert [server.preset for server in found] == ["ollama", "llamacpp", "mlx", "lmstudio", "vllm"]
    assert found[2].label.startswith("mlx-lm server")
    assert all(server.local and not server.key_env for server in found)
    # Probes are reads of documented status and list endpoints only.
    assert all(path.startswith("GET ") for path in ollama.paths() + mlx.paths())


def test_llama_cpp_is_looked_for_at_its_default_port_and_then_at_8080():
    """llama-server's default port is 9931; earlier builds and its Docker images use
    8080, where mlx-lm also listens, so one probe there tells the two apart."""
    assert default_local_candidates() == [
        ("ollama", "http://localhost:11434/v1"),
        ("lmstudio", "http://127.0.0.1:1234/v1"),
        ("llamacpp", "http://127.0.0.1:9931/v1"),
        ("llamacpp", "http://127.0.0.1:8080/v1"),
        ("vllm", "http://127.0.0.1:8000/v1"),
        ("sglang", "http://127.0.0.1:30000/v1"),
    ]


async def test_only_loopback_addresses_are_probed():
    with pytest.raises(GearFifthError, match="only local ports are probed"):
        await find_local_servers([("vllm", "https://models.example.test/v1")])
    # A port with nothing listening is simply not found.
    async with ModelServer({}) as server:
        port = server.port
    assert await find_local_servers([("vllm", f"http://127.0.0.1:{port}/v1")]) == []


def test_hosted_services_report_key_variables_by_name_only():
    services = hosted_services({"GROQ_API_KEY": "secret-value", "HF_TOKEN": " "})
    groq = next(server for server in services if server.preset == "groq")
    assert groq.key_set and groq.key_env == "GROQ_API_KEY"
    assert not next(server for server in services if server.preset == "huggingface").key_set
    assert "secret-value" not in repr(services)


def test_server_question_offers_what_was_found_with_a_default():
    local = [Server("ollama", "Ollama", "http://localhost:11434/v1", True)]
    hosted = hosted_services({"OPENROUTER_API_KEY": "k"})
    question = server_question(local, hosted)
    assert question.default == "ollama http://localhost:11434/v1"
    assert [label for _, label in question.options] == [
        "Ollama at http://localhost:11434/v1",
        "OpenRouter (key in OPENROUTER_API_KEY)",
    ]
    empty = server_question([], hosted_services({}))
    assert empty.default is None and "No running local server" in empty.note
    assert any("set GROQ_API_KEY first" in label for _, label in empty.options)
    chosen = server_from_value(question.options[1][0], {"OPENROUTER_API_KEY": "k"})
    assert chosen.preset == "openrouter" and chosen.key_set
    typed = server_from_value("http://127.0.0.1:9000/v1")
    assert typed.preset is None and typed.local


async def test_list_models_reads_each_runtimes_limits_from_its_own_endpoint():
    async with ModelServer(OLLAMA) as server:
        models = await list_models(Server("ollama", "Ollama", server.url + "/v1", True))
    assert models[0] == ModelInfo("qwen3:8b", 16384, True, True, "trained for 40960 tokens")
    gemma = next(model for model in models if model.id == "gemma:2b")
    assert gemma.context_window is None and gemma.tools is False
    assert "OLLAMA_CONTEXT_LENGTH" in gemma.note
    async with ModelServer(LLAMACPP) as server:
        models = await list_models(Server("llamacpp", "llama.cpp", server.url + "/v1", True))
    assert models == [ModelInfo("model.gguf", 8192, None, True)]
    async with ModelServer(LMSTUDIO) as server:
        models = await list_models(Server("lmstudio", "LM Studio", server.url + "/v1", True))
    assert [model.id for model in models] == ["google/gemma", "plain"]
    assert models[0].context_window == 4096 and models[0].tools is True
    assert models[1].tools is None
    async with ModelServer(VLLM) as server:
        models = await list_models(Server("vllm", "vLLM", server.url + "/v1", True))
    assert models == [ModelInfo("Qwen/Qwen3-8B", 32768)]


async def test_a_server_that_fails_to_list_is_a_failure_not_an_empty_list():
    async with ModelServer({("GET", "/v1/models"): reply(500, {"error": "down"})}) as server:
        with pytest.raises(GearFifthError) as raised:
            await list_models(Server("vllm", "vLLM", server.url + "/v1", True))
    assert "HTTP 500" in raised.value.message


async def test_hosted_listing_sends_the_key_only_to_the_configured_endpoint():
    listing = {
        "data": [
            {
                "id": "qwen/qwen3-coder",
                "context_length": 262144,
                "supported_parameters": ["tools", "temperature"],
                "top_provider": {"max_completion_tokens": 65536},
            },
            {"id": "plain/chat", "context_length": 8192, "supported_parameters": []},
        ]
    }
    async with ModelServer({("GET", "/api/v1/models"): reply(200, listing)}) as server:
        hosted = Server("openrouter", "OpenRouter", server.url + "/api/v1", False, "ROUTER_KEY")
        models = await list_models(hosted, {"ROUTER_KEY": "router-secret"})
    assert server.requests[0].headers["authorization"] == "Bearer router-secret"
    assert models == [
        ModelInfo("plain/chat", 8192, False),
        ModelInfo("qwen/qwen3-coder", 262144, True),
    ]
    async with ModelServer({("GET", "/v1/models"): reply(401, {"error": "no"})}) as server:
        with pytest.raises(GearFifthError, match="check the key in GROQ_API_KEY"):
            await list_models(
                Server("groq", "Groq", server.url + "/v1", False, "GROQ_API_KEY"),
                {"GROQ_API_KEY": "wrong"},
            )
    redirecting = {("GET", "/v1/models"): reply(307, {})}
    async with ModelServer(redirecting) as server:
        assert await list_models(Server(None, "x", server.url + "/v1", True)) == []
        port = server.port
    with pytest.raises(GearFifthError, match="is the model server running"):
        await list_models(Server("vllm", "vLLM", f"http://127.0.0.1:{port}/v1", True))


def test_model_question_defaults_to_a_loaded_model_then_one_with_tool_calls():
    question = model_question(
        [ModelInfo("a", None, False), ModelInfo("b", 8192, True), ModelInfo("c", loaded=True)]
    )
    assert question.default == "c"
    assert dict(question.options)["a"] == "a (no tool calls: chat only)"
    assert model_question([ModelInfo("a", None, False), ModelInfo("b", None, True)]).default == "b"
    # A loaded chat-only model is not suggested while another model may call tools.
    chat = ModelInfo("a", None, False, loaded=True)
    assert model_question([chat, ModelInfo("b")]).default == "b"
    assert model_question([chat, ModelInfo("c", None, False)]).default == "a"
    assert model_question([]).default is None


def test_save_choice_writes_a_private_file_that_loads(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    server = Server("llamacpp", "llama.cpp server", "http://127.0.0.1:9931/v1", True)
    result = save_choice(home, server, ModelInfo("model.gguf", 8192, None, True), {})
    path = home / ".gearfifth/config.toml"
    assert result.path == path and result.reference == "llamacpp/model.gguf"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
    assert tomllib.loads(path.read_text()) == {
        "model": "llamacpp/model.gguf",
        "providers": {
            "llamacpp": {
                "preset": "llamacpp",
                "models": {"model.gguf": {"context_window": 8192}},
            }
        },
    }
    config = load_config(tmp_path, home=home)
    assert create_provider(config, env=lambda _name: None).capabilities()["context_window"] == 8192


def test_save_choice_keeps_every_existing_line_and_never_writes_a_key(tmp_path):
    home = tmp_path / "home"
    (home / ".gearfifth").mkdir(parents=True)
    original = (
        "# my settings\n"
        'provider = "openai-compatible"\n'
        'model = "old"\n'
        'endpoint = "http://127.0.0.1:9000/v1"\n'
        'mode = "plan"\n'
        "\n[limits]\nmax_turns = 20\n"
    )
    (home / ".gearfifth/config.toml").write_text(original)
    hosted = Server("groq", "Groq", "https://api.groq.com/openai/v1", False, "GROQ_API_KEY")
    result = save_choice(
        home, hosted, ModelInfo("llama-3.3", 131072, True), {"GROQ_API_KEY": "groq-secret"}
    )
    text = (home / ".gearfifth/config.toml").read_text()
    assert "groq-secret" not in text
    assert text.replace('model = "groq/llama-3.3"', 'model = "old"').startswith(original)
    assert not result.notes
    config = load_config(tmp_path, home=home)
    assert config["mode"] == "plan" and config["limits"]["max_turns"] == 20
    assert config["api_key_env"] == "GROQ_API_KEY"
    # Choosing another model on the same server reuses the declared provider.
    again = save_choice(home, hosted, ModelInfo("other", None, None), {})
    assert again.reference == "groq/other" and not again.added_provider
    assert again.notes == [
        "Set GROQ_API_KEY to your Groq key before you start, or save the key with: "
        "gearfifth connect groq."
    ]
    # With a key saved for the service, nothing remains to be done before a start.
    credentials.save_key("groq", "made-up-saved-key", home)
    assert save_choice(home, hosted, ModelInfo("other", None, None), {}).notes == []
    assert "made-up-saved-key" not in (home / ".gearfifth/config.toml").read_text()
    assert (home / ".gearfifth/config.toml").read_text().count("[providers.groq]") == 1


def test_save_choice_names_a_second_server_of_one_kind_apart():
    first = 'model = "vllm/a"\n[providers.vllm]\nendpoint = "http://127.0.0.1:8000/v1"\n'
    other = Server("vllm", "vLLM", "http://127.0.0.1:8001/v1", True)
    text, reference, added, _ = plan_choice(first, other, ModelInfo("b", None, False))
    assert reference == "vllm-2/b" and added
    parsed = tomllib.loads(text)
    assert parsed["providers"]["vllm-2"] == {
        "preset": "vllm",
        "endpoint": "http://127.0.0.1:8001/v1",
        "models": {"b": {"tools": False}},
    }


def test_save_choice_refuses_a_damaged_file_or_a_link(tmp_path):
    home = tmp_path / "home"
    (home / ".gearfifth").mkdir(parents=True)
    path = home / ".gearfifth/config.toml"
    path.write_text("mode = \n")
    server = Server("vllm", "vLLM", "http://127.0.0.1:8000/v1", True)
    with pytest.raises(GearFifthError, match="Invalid TOML"):
        save_choice(home, server, ModelInfo("m"), {})
    assert path.read_text() == "mode = \n"
    path.unlink()
    target = tmp_path / "elsewhere.toml"
    target.write_text("")
    path.symlink_to(target)
    with pytest.raises(GearFifthError, match="symbolic link"):
        save_choice(home, server, ModelInfo("m"), {})


@pytest.mark.skipif(os.geteuid() == 0, reason="file permissions do not limit root")
@pytest.mark.parametrize(("protected", "mode"), [("file", 0o400), ("folder", 0o500)])
def test_save_choice_leaves_a_read_only_file_or_folder_as_it_is(tmp_path, protected, mode):
    home = tmp_path / "home"
    (home / ".gearfifth").mkdir(parents=True)
    path = home / ".gearfifth/config.toml"
    path.write_text('model = "vllm/old"\n')
    target = path if protected == "file" else path.parent
    target.chmod(mode)
    server = Server("vllm", "vLLM", "http://127.0.0.1:8000/v1", True)
    try:
        with pytest.raises(GearFifthError) as caught:
            save_choice(home, server, ModelInfo("m"), {})
        assert caught.value.message == (
            f"{target} is read-only, so Gear Fifth leaves it unchanged; make it writable "
            "(chmod u+w) and try again"
        )
        assert stat.S_IMODE(target.stat().st_mode) == mode
        assert path.read_text() == 'model = "vllm/old"\n'
    finally:
        target.chmod(0o600 if protected == "file" else 0o700)


async def test_listing_combines_declared_and_served_models(tmp_path):
    home = tmp_path / "home"
    (home / ".gearfifth").mkdir(parents=True)
    async with ModelServer(VLLM) as server:
        (home / ".gearfifth/config.toml").write_text(
            'model = "local/coder"\n[providers.local]\npreset = "vllm"\n'
            f'endpoint = "{server.url}/v1"\n[providers.local.models.coder]\n'
            'id = "Qwen/Qwen3-8B"\ncontext_window = 16384\n'
        )
        config = load_config(tmp_path, home=home)
        rows = await list_configured_models(config, {})
    assert rows == [
        {
            "reference": "local/coder",
            "provider": "local",
            "model": "Qwen/Qwen3-8B",
            "source": "declared",
            "context_window": 16384,
        }
    ]
    rows = await list_configured_models(config, {})
    assert rows[-1]["provider"] == "local" and "could not list models" in rows[-1]["error"]


async def test_the_key_and_headers_a_model_list_sends_are_kept_out_of_records(
    tmp_path, monkeypatch
):
    """/model lists every configured server, also ones the session does not use."""
    from gearfifth.providers import common

    monkeypatch.setattr(common, "_recent", ())
    monkeypatch.setattr(common, "_hidden", ())
    key, header = "lk7-ListingKey4Qm-Zr8Vn", "lh7-ListingHeader-Wx2Lk"
    home = tmp_path / "home"
    (home / ".gearfifth").mkdir(parents=True)
    async with ModelServer(VLLM) as server:
        (home / ".gearfifth/config.toml").write_text(
            'model = "local/coder"\n[providers.local]\npreset = "vllm"\n'
            f'endpoint = "{server.url}/v1"\napi_key_env = "LISTING_KEY"\n'
            'headers_env = { "X-Gateway-Token" = "LISTING_HEADER" }\n'
        )
        config = load_config(tmp_path, home=home)
        await list_configured_models(config, {"LISTING_KEY": key, "LISTING_HEADER": header})
    [seen] = server.requests
    assert seen.headers["authorization"] == f"Bearer {key}"
    assert seen.headers["x-gateway-token"] == header
    assert common.redact_records(f"{key} {header}") == "<redacted> <redacted>"


def test_session_model_switch_follows_references_and_clears_roles(tmp_path):
    home = tmp_path / "home"
    (home / ".gearfifth").mkdir(parents=True)
    (home / ".gearfifth/config.toml").write_text(
        'model = "local/a"\n[providers.local]\npreset = "vllm"\n[providers.groq]\n'
        '[model_roles.subagent]\nmodel = "small"\n'
    )
    config = load_config(tmp_path, home=home)
    switched = choose_session_model(config, "groq/llama-3.3")
    assert switched["model"] == {
        "provider": "groq",
        "model": "llama-3.3",
        "endpoint": "https://api.groq.com/openai/v1",
    }
    assert switched["api_key_env"] == "GROQ_API_KEY" and switched["model_roles"] == {}
    same = choose_session_model(config, "b")
    assert same["model"]["provider"] == "local" and same["model"]["model"] == "b"
    with pytest.raises(GearFifthError, match="name a model"):
        choose_session_model(config, " ")


def test_first_start_text_offers_gearfifth_connect():
    lines = first_start_text().splitlines()
    assert lines[0] == "No model is set. Run: gearfifth connect"
    assert len(lines) <= 5 and "gearfifth --provider PROVIDER --model MODEL" in lines[2]


@pytest.mark.parametrize(
    "text, removable",
    [
        (
            '[model_roles."subagent"]\r\nmodel = "a"\r\n# note\r\neffort = "low"\r\n'
            "\r\n# kept\r\n[limits]\r\nmax_turns = 9\r\n",
            True,
        ),
        ('[model_roles]\n[ model_roles . subagent ]  # old\nmodel = "a"\n', True),
        # The role's name in Gear Fifth 0.3.0, still read: its table is that role's.
        ('[model_roles.helper]\nmodel = "a"\n', True),
        ('model_roles.subagent.model = "a"\n', False),
        ('[model_roles]\nsubagent = { model = "a" }\n', False),
        ('model_roles = { subagent = { model = "a" } }\n', False),
    ],
)
def test_removing_a_role_changes_nothing_else_or_nothing_at_all(text, removable):
    from gearfifth.model_setup import _drop_roles

    result = _drop_roles(text, ["subagent"])
    if not removable:
        assert result is None
        return
    expected = tomllib.loads(text)
    for name in ("subagent", "helper"):
        expected.get("model_roles", {}).pop(name, None)
    if expected.get("model_roles") == {} and "model_roles" not in tomllib.loads(result):
        expected.pop("model_roles")
    assert tomllib.loads(result) == expected
    if "[limits]" in text:
        # A comment before the next table belongs to that table and stays.
        assert result.endswith("\r\n# kept\r\n[limits]\r\nmax_turns = 9\r\n")


def test_this_computer_has_one_address_for_each_port_and_path():
    from gearfifth.providers.registry import same_address

    assert same_address("http://127.0.0.1:11434/v1", "http://localhost:11434/v1")
    assert same_address("http://[::1]:8080/v1", "http://localhost:8080/v1/")
    assert not same_address("http://127.0.0.1:11434/v1", "http://localhost:11435/v1")
    assert not same_address("http://127.0.0.1:11434/v1", "https://localhost:11434/v1")
    assert not same_address("http://localhost:8000/v1", "http://localhost:8000/v2")
    assert not same_address("https://models.example.test/v1", "https://other.example.test/v1")


async def test_listing_refuses_header_values_by_name_and_never_raises_a_codec_error(tmp_path):
    home = tmp_path / "home"
    (home / ".gearfifth").mkdir(parents=True)
    listed = {("GET", "/v1/models"): reply(200, {"data": [{"id": "m"}]})}
    async with ModelServer(listed) as server:
        (home / ".gearfifth/config.toml").write_text(
            f'model = "local/m"\n[providers.local]\nendpoint = "{server.url}/v1"\n'
            'headers_env = { X-Tenant = "TENANT" }\n'
        )
        config = load_config(tmp_path, home=home)
        rows = await list_configured_models(config, {"TENANT": "t\u00e9nant"})
        assert rows == [
            {
                "provider": "local",
                "error": 'provider "local" reads the header X-Tenant from the environment '
                "variable TENANT, which holds characters an HTTP header cannot carry; use "
                "printable ASCII only",
            }
        ]
        rows = await list_configured_models(config, {"TENANT": "tenant\r\n"})
        assert [row["model"] for row in rows] == ["m"]
        assert server.requests[-1].headers["x-tenant"] == "tenant"
        hosted = Server("groq", "Groq", server.url + "/v1", False, "GROQ_API_KEY")
        with pytest.raises(GearFifthError, match="variable GROQ_API_KEY, which holds"):
            await list_models(hosted, {"GROQ_API_KEY": "gsk_\u00e9"})
        with pytest.raises(GearFifthError, match="the header X-Title holds characters"):
            await list_models(hosted, {}, headers={"X-Title": "Caf\u00e9"})
        assert len(server.requests) == 1


def test_a_configuration_nested_too_deeply_is_refused_in_plain_words():
    """tomllib raises RecursionError, not ValueError, for an array nested about 500 deep."""
    from gearfifth.model_setup import _drop_roles

    deep = "x = " + "[" * 1000 + "]" * 1000 + "\n"
    server = Server("vllm", "vLLM", "http://127.0.0.1:8001/v1", True)
    with pytest.raises(GearFifthError, match="not valid TOML .*nested too deeply"):
        plan_choice(deep, server, ModelInfo("b", None, False))
    assert _drop_roles(deep + '[model_roles.subagent]\nmodel = "a"\n', ["subagent"]) is None


async def test_model_in_a_session_warns_about_a_name_close_to_a_declared_server(tmp_path):
    """V7-11: /model says what --model and model = say: the text is a model ID on the
    session's own server, and the declared servers are named."""
    from test_runtime_server import factories

    from gearfifth.config import default_config
    from gearfifth.providers.registry import validate_providers
    from gearfifth.runtime import open_runtime

    home, workspace = tmp_path / "home", tmp_path / "work"
    workspace.mkdir()
    (home / ".gearfifth").mkdir(parents=True)
    config = default_config()
    config.update(
        model={"provider": "local", "model": "big"},
        providers=validate_providers(
            {"local": {"endpoint": "http://127.0.0.1:8001/v1", "api": "chat"}}
        ),
    )
    runtime = await open_runtime(
        config=config, workspace=workspace, home=home, factories=factories([])
    )
    try:
        selected = await runtime.set_model("lcoal/small")
        assert (selected["provider"], selected["model"]) == ("local", "lcoal/small")
        assert selected["warning"] == (
            '/model = "lcoal/small" is a model ID on the session\'s own server: "lcoal" is '
            "not the name of a declared server (declared: local)"
        )
        assert "warning" not in await runtime.set_model("local/small")
        # A model ID whose first part resembles no declared server gets no warning.
        assert "warning" not in await runtime.set_model("meta-llama/Llama-3.1-8B")
    finally:
        await runtime.close()
