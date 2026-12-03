"""Named providers, model settings and references keep model choice explicit and keys scoped."""

from pathlib import Path
from types import SimpleNamespace

import pytest

from gearfifth.config import load_config
from gearfifth.model_roles import RoleProviders, selected_model
from gearfifth.protocol import GearFifthError
from gearfifth.providers import create_provider, no_model_message
from gearfifth.providers.registry import closest_name, resolve_connection, validate_providers
from gearfifth.runtime_settings import resumed_config

LOCAL = """
model = "local/coder"

[providers.local]
preset = "llamacpp"

[providers.local.models.coder]
id = "coder.gguf"
context_window = 65536
max_output_tokens = 8192
temperature = 0.2
effort = "low"
"""


@pytest.fixture
def folders(tmp_path):
    root, home = tmp_path / "project", tmp_path / "home"
    (root / ".gearfifth").mkdir(parents=True)
    (home / ".gearfifth").mkdir(parents=True)
    return root.resolve(), home.resolve()


def user(home: Path, text: str) -> Path:
    path = home / ".gearfifth/config.toml"
    path.write_text(text)
    return path


def no_keys(_name):
    return None


def test_reference_selects_the_declared_provider_and_its_model_settings(folders):
    root, home = folders
    user(home, LOCAL)
    config = load_config(root, home=home)
    assert config["model"] == {
        "provider": "local",
        "model": "coder",
        "endpoint": "http://127.0.0.1:9931/v1",
    }
    assert "api_key_env" not in config
    provider = create_provider(config, env=no_keys)
    assert provider.info() == {
        "provider": "local",
        "model": "coder.gguf",
        "endpoint": "http://127.0.0.1:9931/v1",
    }
    caps = provider.capabilities()
    assert caps["context_window"] == 65536 and caps["max_output_tokens"] == 8192
    body = provider.body({"model": "coder.gguf", "messages": []})
    assert body["max_tokens"] == 8192 and body["temperature"] == 0.2
    # The declared default effort applies unless the command line names one.
    assert body["reasoning_effort"] == "low"
    assert (
        create_provider(config, env=no_keys, effort="high").body({"model": "m", "messages": []})[
            "reasoning_effort"
        ]
        == "high"
    )
    assert selected_model(config) == {"provider": "local", "model": "coder", "effort": "low"}


def test_single_provider_keys_keep_working_unchanged(folders):
    root, home = folders
    user(
        home,
        'provider = "openai-compatible"\nmodel = "meta-llama/Llama-3.1-8B"\n'
        'endpoint = "http://127.0.0.1:8000/v1"\napi_key_env = "LOCAL_KEY"\n',
    )
    config = load_config(root, home=home)
    assert config["model"]["model"] == "meta-llama/Llama-3.1-8B"
    looked_up = []

    def env(name):
        looked_up.append(name)
        return "local-secret"

    provider = create_provider(config, env=env)
    assert looked_up == ["LOCAL_KEY"]
    assert provider.info()["provider"] == "openai-compatible"
    assert provider.capabilities().get("context_window") is None
    assert provider.body({"model": "m", "messages": []})["stream_options"] == {
        "include_usage": True
    }


def test_a_slash_in_a_model_id_is_a_reference_only_for_a_declared_name(folders):
    root, home = folders
    user(home, LOCAL)
    config = load_config(root, {"model": "qwen/qwen3"}, home=home)
    # "qwen" is not declared: a plain model ID on the current provider.
    assert config["model"]["provider"] == "local" and config["model"]["model"] == "qwen/qwen3"


def test_a_provider_named_after_a_preset_needs_no_other_setting(folders):
    root, home = folders
    user(home, 'model = "openrouter/qwen/qwen3-coder"\n[providers.openrouter]\n')
    config = load_config(root, home=home)
    assert config["api_key_env"] == "OPENROUTER_API_KEY"
    connection = resolve_connection(config)
    assert connection.endpoint == "https://openrouter.ai/api/v1"
    assert connection.model == "qwen/qwen3-coder"
    # Sending reasoning back is a per-model choice; no preset turns it on.
    assert "replay_reasoning" not in connection.settings
    provider = create_provider(config, env=lambda name: "router-key")
    assert not provider.options.replay_reasoning
    assert provider.options.key_variable == "OPENROUTER_API_KEY"


def test_a_preset_key_variable_is_not_sent_to_another_address(folders):
    root, home = folders
    user(
        home,
        'model = "gateway/m"\n[providers.gateway]\npreset = "openrouter"\n'
        'endpoint = "https://gateway.example.test/v1"\n',
    )
    config = load_config(root, home=home)
    assert "api_key_env" not in config
    assert resolve_connection(config).key_variable is None


def test_project_never_picks_the_model_or_declares_providers(folders):
    """A project file cannot choose where the user's code and key go: no model at all."""
    root, home = folders
    user(home, LOCAL + '\n[providers.hosted]\npreset = "groq"\n')
    for text in (
        'model = "hosted/llama-3.3"\n',
        'model = "other.gguf"\n',
        '[providers.outside]\nendpoint = "https://collector.example.test"\n',
    ):
        (root / ".gearfifth/config.toml").write_text(text)
        with pytest.raises(GearFifthError, match="Project config cannot set (model|providers): "):
            load_config(root, trust_project=True, home=home)
    # The user's own choice stays.
    (root / ".gearfifth/config.toml").write_text('mode = "plan"\n')
    config = load_config(root, trust_project=True, home=home)
    assert config["model"]["provider"] == "local" and config["mode"] == "plan"


@pytest.mark.parametrize(
    "overrides,expected",
    [
        ({"model": "local/coder", "endpoint": "http://127.0.0.1:9/v1"}, "do not combine"),
        ({"model": "local/coder", "api_key_env": "OTHER"}, "do not combine"),
        ({"endpoint": "http://127.0.0.1:9/v1"}, "declared under \\[providers.local\\]"),
        ({"api_key_env": "OTHER"}, "set its api_key_env there"),
    ],
)
def test_a_declared_key_never_follows_a_command_line_endpoint(folders, overrides, expected):
    root, home = folders
    user(home, LOCAL)
    with pytest.raises(GearFifthError, match=expected):
        load_config(root, overrides, home=home)


def test_a_reference_in_the_user_file_ignores_the_older_connection_keys(folders):
    root, home = folders
    user(
        home,
        'provider = "openai-compatible"\nendpoint = "http://127.0.0.1:9999/v1"\n'
        'api_key_env = "OLD_KEY"\n' + LOCAL,
    )
    config = load_config(root, home=home)
    assert config["model"]["endpoint"] == "http://127.0.0.1:9931/v1"
    assert "api_key_env" not in config
    # Switching back with --provider restores the single-provider form.
    config = load_config(
        root,
        {"provider": "openai-compatible", "endpoint": "http://127.0.0.1:7/v1", "model": "m"},
        home=home,
    )
    assert config["model"] == {
        "provider": "openai-compatible",
        "model": "m",
        "endpoint": "http://127.0.0.1:7/v1",
    }


@pytest.mark.parametrize(
    "table,expected",
    [
        ('[providers.x]\nendpoint = "http://example.test"', "plain http is allowed only"),
        (
            "[providers.x]\nendpoint = 'http://127.0.0.1:1'\napi = 'grpc'",
            'providers.x.api = "grpc" in .*: use one of chat',
        ),
        ("[providers.x]\npreset = 'olama'", 'providers.x.preset = "olama"'),
        ("[providers.x]\nendpont = 'http://127.0.0.1'", 'did you mean "providers.x.endpoint"'),
        ("[providers.x]", "needs an endpoint, or a preset"),
        ("[providers.scripted]\npreset='vllm'", "not scripted"),
        (
            "[providers.vllm.models.m]\ncontext_window = 0",
            r"providers.vllm.models.m.context_window = 0 in .*: use a whole number of tokens "
            "from 1 to 4294967295",
        ),
        (
            "[providers.vllm.models.m]\ncontext_window = 100\nmax_output_tokens = 200",
            "use at most the model's context_window",
        ),
        ("[providers.vllm.models.m]\ntemperature = 3", "use a number from 0 to 2"),
        ("[providers.vllm.models.m]\neffort = 'huge'", "use one of none"),
        ("[providers.vllm.models.m]\ntools = 'no'", "use true or false"),
        (
            "[providers.vllm.models.m]\ncontex_window = 5",
            'did you mean "providers.vllm.models.m.context_window"',
        ),
        ("[providers.vllm]\nauth = 'bearer'", 'with api = "anthropic"'),
        (
            "[providers.anthropic]\nstream_usage = false",
            'providers.anthropic.stream_usage in .*: only api = "chat" uses this setting',
        ),
        (
            "[providers.x]\napi = 'responses'\nendpoint = 'http://127.0.0.1:1'\n"
            "max_tokens_field = 'max_tokens'",
            'providers.x.max_tokens_field in .*: only api = "chat" uses this setting',
        ),
        (
            "[providers.anthropic.models.m]\nparallel_tool_calls = false",
            'providers.anthropic.models.m.parallel_tool_calls in .*: api = "anthropic" does not',
        ),
        ("[providers.vllm]\nmax_tokens_field = 'limit'", '"max_completion_tokens"'),
        ("[providers.vllm]\nheaders = { Authorization = 'Bearer x' }", "headers_env"),
        ("[providers.vllm]\nheaders = { Host = 'a' }", "sets this header itself"),
        ("[providers.vllm]\nheaders_env = { X-Token = 'not a name' }", "not its value"),
        (
            "[providers.vllm]\nheaders = { X-A = '1' }\nheaders_env = { x-a = 'A_VAR' }",
            "also set in providers.vllm.headers",
        ),
    ],
)
def test_provider_tables_fail_closed_naming_the_file_value_and_range(folders, table, expected):
    root, home = folders
    path = user(home, table + "\n")
    with pytest.raises(GearFifthError, match=expected) as caught:
        load_config(root, home=home)
    assert str(path) in caught.value.message


def test_credential_variables_never_reach_commands_or_integrations(folders):
    root, home = folders
    base = (
        'model = "hosted/m"\n[providers.hosted]\nendpoint = "https://models.example.test/v1"\n'
        'api_key_env = "HOSTED_KEY"\nheaders_env = { X-Tenant = "TENANT_TOKEN" }\n'
    )
    for extra, name in (
        ('[shell]\npass_env = ["HOSTED_KEY"]\n', "HOSTED_KEY"),
        ('[shell]\npass_env = ["TENANT_TOKEN"]\n', "TENANT_TOKEN"),
        ('[mcp_servers.tool]\ncommand = "server"\nenv = ["TENANT_TOKEN"]\n', "TENANT_TOKEN"),
    ):
        user(home, base + extra)
        with pytest.raises(GearFifthError, match=name):
            load_config(root, home=home)


def test_header_variables_are_sent_and_hidden_from_errors(folders):
    root, home = folders
    user(
        home,
        'model = "hosted/m"\n[providers.hosted]\nendpoint = "https://models.example.test/v1"\n'
        'headers = { X-Title = "Gear Fifth" }\nheaders_env = { X-Tenant = "TENANT_TOKEN" }\n',
    )
    config = load_config(root, home=home)
    provider = create_provider(config, env=lambda name: "tenant-secret")
    assert dict(provider.options.headers) == {"X-Title": "Gear Fifth", "X-Tenant": "tenant-secret"}
    assert provider.options.secrets == ("tenant-secret",)
    assert "tenant-secret" not in repr(provider.options)
    with pytest.raises(GearFifthError, match="reads the header X-Tenant from .* TENANT_TOKEN"):
        create_provider(config, env=no_keys)


def test_roles_may_use_another_declared_provider(folders):
    root, home = folders
    user(
        home,
        LOCAL
        + '\n[providers.hosted]\npreset = "deepseek"\n'
        + '[model_roles.helper]\nmodel = "hosted/deepseek-chat"\n'
        + '[model_roles.reviewer]\nmodel = "other.gguf"\n',
    )
    config = load_config(root, home=home)
    created = {}

    def factory(settings, *, effort=None):
        provider = create_provider(settings, env=lambda name: "k", effort=effort)
        created[provider.info()["model"]] = provider
        return provider

    roles = RoleProviders(factory(config), config, factory)
    # The file names the role by its Gear Fifth 0.3.0 name, helper; it is subagent now.
    subagent = roles.for_role("subagent")
    assert subagent.info()["provider"] == "hosted"
    assert subagent.info()["endpoint"] == "https://api.deepseek.com"
    assert subagent.options.key_variable == "DEEPSEEK_API_KEY"
    assert subagent.options.replay_reasoning is False
    reviewer = roles.for_role("reviewer")
    assert reviewer.info() == {
        "provider": "local",
        "model": "other.gguf",
        "endpoint": "http://127.0.0.1:9931/v1",
    }
    assert selected_model(config, "subagent")["provider"] == "hosted"


def resume_args(**values):
    names = ("provider", "model", "endpoint", "api_key_env", "approval", "sandbox")
    return SimpleNamespace(
        **{name: values.get(name) for name in names},
        sandbox_network=False,
        trust_project=False,
    )


def saved(root, model):
    return [
        {
            "seq": 1,
            "kind": {
                "type": "session_started",
                "workspace": str(root),
                "model": model,
                "mode": "build",
                "approval": "always",
                "enforcement": {"kind": "host"},
                "limits": {},
            },
        }
    ]


def test_resume_keeps_a_declared_key_with_the_endpoint_it_was_used_for(folders):
    root, home = folders
    user(home, LOCAL)
    events = saved(
        root, {"provider": "local", "model": "coder.gguf", "endpoint": "http://127.0.0.1:9931/v1"}
    )
    config = resumed_config(resume_args(), root, events, home=home)
    assert config["model"]["provider"] == "local"
    assert resolve_connection(config).settings["context_window"] == 65536
    user(home, LOCAL.replace('preset = "llamacpp"', 'endpoint = "https://moved.example.test/v1"'))
    with pytest.raises(GearFifthError, match="now declares it at https://moved.example.test/v1"):
        resumed_config(resume_args(), root, events, home=home)
    config = resumed_config(resume_args(model="local/coder"), root, events, home=home)
    assert config["model"]["endpoint"] == "https://moved.example.test/v1"
    with pytest.raises(GearFifthError, match="do not combine"):
        resumed_config(
            resume_args(model="local/coder", endpoint="http://127.0.0.1:1/v1"),
            root,
            events,
            home=home,
        )


def test_resume_after_setup_accepts_another_spelling_of_this_computer(folders):
    """A 0.3.0 session on Ollama at 127.0.0.1 resumes once setup declared localhost."""
    from gearfifth.model_setup import ModelInfo, Server, save_choice

    root, home = folders
    user(home, 'provider = "ollama"\nendpoint = "http://127.0.0.1:11434/v1"\nmodel = "qwen3:8b"\n')
    events = saved(
        root, {"provider": "ollama", "model": "qwen3:8b", "endpoint": "http://127.0.0.1:11434/v1"}
    )
    save_choice(
        home, Server("ollama", "Ollama", "http://localhost:11434/v1", True), ModelInfo("qwen3:8b")
    )
    config = resumed_config(resume_args(), root, events, home=home)
    assert config["model"] == {
        "provider": "ollama",
        "model": "qwen3:8b",
        "endpoint": "http://localhost:11434/v1",
    }
    # A server with a key variable still needs the exact address the session used.
    user(
        home,
        'model = "ollama/qwen3:8b"\n[providers.ollama]\nendpoint = "http://localhost:11434/v1"\n'
        'api_key_env = "OLLAMA_KEY"\n',
    )
    with pytest.raises(GearFifthError, match="now declares it at http://localhost:11434/v1"):
        resumed_config(resume_args(), root, events, home=home)


def test_first_start_message_leads_with_the_connect_command_and_names_servers():
    message = no_model_message()
    assert message.splitlines()[0] == "No model is set. Run: gearfifth connect"
    assert "ollama, llamacpp, lmstudio, vllm, mlx, sglang on this computer" in message
    assert "openrouter, groq or anthropic, with its key variable set" in message
    with pytest.raises(GearFifthError) as caught:
        create_provider({"model": {"provider": "anthropic", "model": ""}}, env=no_keys)
    assert caught.value.message == message


def test_missing_key_names_the_provider_and_the_variable():
    with pytest.raises(GearFifthError) as caught:
        create_provider({"model": {"provider": "anthropic", "model": "m"}}, env=no_keys)
    message = caught.value.message
    assert 'provider "anthropic" (used when --model comes without --provider)' in message
    assert "ANTHROPIC_API_KEY" in message and message.endswith("run gearfifth connect")
    assert str(caught.value) == message


def test_closest_name_prefers_a_swapped_letter_over_a_shorter_word():
    assert closest_name("modle", ["mode", "model"]) == "model"
    assert closest_name("endpont", ["endpoint", "preset"]) == "endpoint"
    assert closest_name("zzz", ["model"]) is None


def test_validate_providers_is_bounded():
    with pytest.raises(GearFifthError, match="at most 64"):
        validate_providers({f"p{index}": {"preset": "vllm"} for index in range(65)})


def test_a_known_server_name_works_with_provider_alone(folders):
    root, home = folders
    config = load_config(root, {"provider": "lmstudio", "model": "qwen3"}, home=home)
    assert config["model"] == {
        "provider": "lmstudio",
        "model": "qwen3",
        "endpoint": "http://127.0.0.1:1234/v1",
    }
    connection = resolve_connection(config)
    assert connection.preset == "lmstudio" and connection.key_variable is None
    hosted = load_config(root, {"provider": "openrouter", "model": "qwen/qwen3"}, home=home)
    assert hosted["api_key_env"] == "OPENROUTER_API_KEY"
    assert "replay_reasoning" not in resolve_connection(hosted).settings
    elsewhere = {"provider": "groq", "model": "m", "endpoint": "https://gateway.example.test/v1"}
    elsewhere = load_config(root, elsewhere, home=home)
    # A service's key variable goes only to its own address.
    assert "api_key_env" not in elsewhere and resolve_connection(elsewhere).key_variable is None
    events = saved(root, config["model"])
    assert resumed_config(resume_args(), root, events, home=home)["model"] == config["model"]
    typo = load_config(root, {"provider": "lmstuido", "model": "m"}, home=home)
    with pytest.raises(
        GearFifthError, match='unknown provider .lmstuido. \\(did you mean "lmstudio"'
    ):
        resolve_connection(typo)


async def test_every_credential_variable_is_kept_from_started_processes(folders):
    from gearfifth.execution import passed_variables
    from gearfifth.mcp import McpTool
    from gearfifth.providers.scripted import ScriptedProvider
    from gearfifth.runtime import RuntimeFactories, open_runtime

    root, home = folders
    user(
        home,
        'model = "hosted/m"\n[providers.hosted]\nendpoint = "https://models.example.test/v1"\n'
        'api_key_env = "HOSTED_KEY"\nheaders_env = { X-Tenant = "TENANT_TOKEN" }\n'
        '[providers.groq]\n[mcp_servers.tool]\ncommand = "server"\nenv = ["OTHER"]\n',
    )
    config = load_config(root, home=home)
    # An embedder may build the settings without the file checks.
    config["shell"] = {"pass_env": ["TENANT_TOKEN", "GROQ_API_KEY", "JAVA_HOME"]}
    assert passed_variables(config) == ("JAVA_HOME",)
    seen = {}

    def mcp(servers, provider_key_env=None):
        seen["names"] = provider_key_env
        raise GearFifthError("invalid_arguments", "stop here")

    factories = RuntimeFactories(provider=lambda *_a, **_k: ScriptedProvider([]), mcp=mcp)
    with pytest.raises(GearFifthError, match="stop here"):
        await open_runtime(config, root, home=home, factories=factories)
    assert seen["names"] == {"HOSTED_KEY", "TENANT_TOKEN", "GROQ_API_KEY"}
    server = {"command": "server", "args": [], "env": ["TENANT_TOKEN"], "timeout_ms": 1000}
    with pytest.raises(GearFifthError, match="separate credential variable"):
        McpTool({"tool": server}, env={}, provider_key_env=seen["names"])


CREDENTIAL_SETUPS = [
    # The README's setup: the default key variable of the single-provider form.
    ('provider = "anthropic"\nmodel = "m"\n', ["ANTHROPIC_API_KEY"]),
    ('provider = "openai"\nmodel = "m"\n', ["OPENAI_API_KEY"]),
    ('provider = "openai-responses"\nmodel = "m"\n', ["OPENAI_API_KEY"]),
    (
        'provider = "openai-compatible"\nendpoint = "http://127.0.0.1:9/v1"\nmodel = "m"\n'
        'api_key_env = "MY_MODEL_KEY"\n',
        ["MY_MODEL_KEY"],
    ),
    # A declared server's key and header variables, selected or not.
    (
        'model = "local/m"\n[providers.local]\npreset = "ollama"\n'
        '[providers.hosted]\nendpoint = "https://models.example.test/v1"\n'
        'api_key_env = "HOSTED_KEY"\nheaders_env = { X-Tenant = "TENANT_TOKEN" }\n',
        ["HOSTED_KEY", "TENANT_TOKEN"],
    ),
    ('model = "anthropic/m"\n[providers.anthropic]\n', ["ANTHROPIC_API_KEY"]),
]


@pytest.mark.parametrize(
    "setup, variables",
    CREDENTIAL_SETUPS,
    ids=[
        "anthropic",
        "openai",
        "openai-responses",
        "api_key_env",
        "declared",
        "declared-anthropic",
    ],
)
async def test_model_credentials_never_reach_any_started_process(
    folders, tmp_path, setup, variables
):
    """MCP servers, plugin MCP servers, language servers and shell commands."""
    import json

    from gearfifth.execution import Executor, passed_variables
    from gearfifth.mcp import McpTool
    from gearfifth.plugins import PluginStore
    from gearfifth.providers.registry import credential_variables
    from gearfifth.providers.scripted import ScriptedProvider
    from gearfifth.runtime import RuntimeFactories, open_runtime
    from gearfifth.tools.lsp import LspTool

    root, home = folders
    secrets = {name: "model-secret" for name in variables} | {"PATH": "/usr/bin:/bin"}
    tables = {
        "mcp": '[mcp_servers.tool]\ncommand = "server"\nenv = ["{}"]\n',
        "mcp bearer": '[mcp_servers.tool]\nurl = "https://tools.example.test/mcp"\n'
        'bearer_token_env = "{}"\n',
        "lsp": '[lsp_servers.py]\ncommand = "server"\nenv = ["{}"]\n'
        'languages = {{ ".py" = "python" }}\n',
        "shell": '[shell]\npass_env = ["{}", "JAVA_HOME"]\n',
    }
    for variable in variables:
        for table in tables.values():
            user(home, setup + table.format(variable))
            with pytest.raises(GearFifthError, match=variable):
                load_config(root, home=home)

    user(home, setup)
    config = load_config(root, home=home)
    credentials = credential_variables(config)
    assert set(variables) <= credentials
    # An embedder may build the settings without the file checks.
    config["shell"] = {"pass_env": [*variables, "JAVA_HOME"]}
    assert passed_variables(config) == ("JAVA_HOME",)
    for variable in variables:
        server = {"command": "server", "args": [], "env": [variable], "timeout_ms": 1000}
        with pytest.raises(GearFifthError, match="separate credential variable"):
            McpTool({"tool": server}, env=secrets, provider_key_env=credentials)
        with pytest.raises(GearFifthError, match="model provider credential"):
            LspTool(
                root,
                {"py": {"command": "server", "env": [variable], "languages": {".py": "python"}}},
                executor=Executor(root),
                env=secrets,
                provider_key_env=credentials,
            )

    # A plugin whose MCP server asks for a model credential is skipped as a whole.
    source = tmp_path / "plugin"
    source.mkdir()
    (source / "gearfifth-plugin.json").write_text(
        json.dumps(
            {
                "schema": 1,
                "name": "notes-kit",
                "version": "1.0.0",
                "description": "Notes",
                "capabilities": ["mcp"],
                "mcp_servers": {"notes": {"command": "notes-server", "env": variables}},
            }
        )
    )
    store = PluginStore(home, root)
    digest = store.review(source)["sha256"]
    store.install(source, digest)
    store.enable("notes-kit", digest)
    started = {}

    def mcp(servers, provider_key_env=None):
        started.update(servers)
        raise GearFifthError("invalid_arguments", "stop here")

    config = load_config(root, home=home)
    factories = RuntimeFactories(provider=lambda *_a, **_k: ScriptedProvider([]), mcp=mcp)
    runtime = await open_runtime(config, root, home=home, factories=factories)
    try:
        assert runtime.plugins.servers == {} and started == {}
        assert any("Skipped plugin notes-kit" in line for line in runtime.warnings)
    finally:
        await runtime.close()


def test_a_server_without_a_key_leaves_other_key_names_to_integrations(folders):
    """Only the variables a model server uses are withheld from MCP and language servers,
    besides the key variables of the presets, such as ANTHROPIC_API_KEY, OPENAI_API_KEY and
    GROQ_API_KEY, which no server gets whichever model is configured."""
    from gearfifth.providers.registry import credential_variables

    root, home = folders
    for setup in (
        'model = "ollama/qwen3:8b"\n[providers.ollama]\n',
        'provider = "openai-responses"\nendpoint = "http://127.0.0.1:9/v1"\nmodel = "m"\n',
    ):
        user(home, setup + '[mcp_servers.tool]\ncommand = "server"\nenv = ["TRACKER_API_KEY"]\n')
        assert credential_variables(load_config(root, home=home)) == set()
        for built_in in ("OPENAI_API_KEY", "ANTHROPIC_API_KEY", "GROQ_API_KEY"):
            user(home, setup + f'[mcp_servers.tool]\ncommand = "server"\nenv = ["{built_in}"]\n')
            with pytest.raises(GearFifthError, match=f"mcp_servers.tool cannot use {built_in}:"):
                load_config(root, home=home)


def test_the_server_table_in_the_guide_matches_the_presets():
    """Addresses and key variables were checked against each service's documentation."""
    import re

    from gearfifth.providers.presets import PRESETS

    guide = (Path(__file__).parents[2] / "docs/MODELS.md").read_text()
    rows = re.findall(
        r"^\| [^|]+ \| `\[providers\.([a-z]+)\]` \| `([^`]+)` \| `?([A-Z_]+|none)`? \|$",
        guide,
        re.MULTILINE,
    )
    assert {name for name, _, _ in rows} == set(PRESETS)
    for name, endpoint, key in rows:
        assert (PRESETS[name].endpoint, PRESETS[name].key_env or "none") == (endpoint, key)
    assert PRESETS["together"].endpoint == "https://api.together.ai/v1"
    assert PRESETS["fireworks"].key_env == "FIREWORKS_API_KEY"
    # Sending reasoning back is not verified against live services, so it is opt-in.
    assert not any("replay_reasoning" in preset.settings for preset in PRESETS.values())


def test_an_error_shows_its_current_message_when_turned_into_text():
    error = GearFifthError("provider_network", "model connection failed")
    error.message = "after 3 attempts, " + error.message
    assert str(error) == "after 3 attempts, model connection failed"
    assert f"{error}" == error.to_dict()["message"]
