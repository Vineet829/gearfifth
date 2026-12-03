"""Known model servers: default addresses, key variables and quirk settings.

A preset never guesses a model's limits. It holds what is fixed for a server
kind: the wire API, the default address, the key variable a hosted service
documents, the settings that server needs, and the server setting to name when
a model writes tool calls as text. Limits are read from the server itself, and
only when the user asks (connect or listing); see ``gearfifth.model_setup``.

No preset turns on ``replay_reasoning``: how the hosted services that may need it
(DeepSeek with tools, OpenRouter) answer with and without it is not yet checked
against the live services, so it stays a per-model setting the user chooses. A
refusal that mentions reasoning names that setting. Local presets send back
the reasoning of the current turn only, in the field the server used (see
``providers.openai.current_turn``), unless the model sets ``replay_reasoning``.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from urllib.parse import urlsplit


@dataclass(frozen=True)
class Preset:
    name: str
    label: str
    api: str  # chat | responses | anthropic
    endpoint: str
    key_env: str | None = None
    local: bool = False
    # Default settings for every model of this server; a declared value wins.
    settings: dict = field(default_factory=dict)
    # Default provider-level switches, such as the max-tokens field name.
    switches: dict = field(default_factory=dict)
    tool_hint: str = ""
    # The API used at the preset's own address when the user sets no api, endpoint
    # or Chat Completions switch: Ollama's own route, which can set the window.
    own_api: str | None = None


GENERIC_TOOL_HINT = (
    "the server did not turn the model's tool calls into tool_calls; enable tool-call "
    "parsing on the server, or choose a model that supports tool calls"
)

PRESETS: dict[str, Preset] = {
    preset.name: preset
    for preset in (
        Preset(
            "ollama",
            "Ollama",
            "chat",
            # The same address as the single-provider "ollama", so saved sessions match.
            "http://localhost:11434/v1",
            local=True,
            tool_hint="use a model whose Ollama template supports tools "
            '(`ollama show MODEL` lists "tools" under Capabilities)',
            own_api="ollama",
        ),
        Preset(
            "llamacpp",
            "llama.cpp server",
            "chat",
            # llama-server's default port. Earlier builds and llama.cpp's Docker images
            # use 8080, which the search for local servers also asks
            # (model_setup.EARLIER_ADDRESSES).
            "http://127.0.0.1:9931/v1",
            local=True,
            tool_hint="start llama-server with --jinja and a chat template that supports tool calls",
        ),
        Preset(
            "lmstudio",
            "LM Studio",
            "chat",
            "http://127.0.0.1:1234/v1",
            local=True,
            tool_hint="in LM Studio, load a model that supports tool use",
        ),
        Preset(
            "vllm",
            "vLLM",
            "chat",
            "http://127.0.0.1:8000/v1",
            local=True,
            tool_hint="start vLLM with --enable-auto-tool-choice and the --tool-call-parser "
            "that matches this model",
        ),
        Preset(
            "mlx",
            "mlx-lm server",
            "chat",
            "http://127.0.0.1:8080/v1",
            local=True,
            # mlx-lm stops every reply at 512 tokens unless the request names a limit.
            settings={"max_output_tokens": 8192},
            tool_hint="the mlx-lm server documents no tool calls; use a server with "
            "tool-call parsing for tasks that need tools",
        ),
        Preset(
            "sglang",
            "SGLang",
            "chat",
            "http://127.0.0.1:30000/v1",
            local=True,
            tool_hint="start SGLang with the --tool-call-parser that matches this model",
        ),
        Preset(
            "openrouter",
            "OpenRouter",
            "chat",
            "https://openrouter.ai/api/v1",
            "OPENROUTER_API_KEY",
            tool_hint="choose a model whose supported parameters include tools",
        ),
        Preset(
            "deepseek",
            "DeepSeek",
            "chat",
            "https://api.deepseek.com",
            "DEEPSEEK_API_KEY",
        ),
        Preset("groq", "Groq", "chat", "https://api.groq.com/openai/v1", "GROQ_API_KEY"),
        Preset("together", "Together AI", "chat", "https://api.together.ai/v1", "TOGETHER_API_KEY"),
        Preset(
            "fireworks",
            "Fireworks AI",
            "chat",
            "https://api.fireworks.ai/inference/v1",
            "FIREWORKS_API_KEY",
        ),
        Preset(
            "huggingface",
            "Hugging Face Inference Providers",
            "chat",
            "https://router.huggingface.co/v1",
            "HF_TOKEN",
        ),
        Preset(
            "openai",
            "OpenAI",
            "chat",
            "https://api.openai.com/v1",
            "OPENAI_API_KEY",
            switches={"max_tokens_field": "max_completion_tokens"},
        ),
        Preset(
            "anthropic",
            "Anthropic",
            "anthropic",
            "https://api.anthropic.com",
            "ANTHROPIC_API_KEY",
        ),
    )
}

# Key variables of the services above; none of them may reach commands or tools
# (execution.PROVIDER_KEY_VARIABLES holds them all).
PRESET_KEY_VARIABLES = frozenset(preset.key_env for preset in PRESETS.values() if preset.key_env)


def preset_for_endpoint(endpoint: str | None) -> str | None:
    """The hosted preset whose address this endpoint uses, if any.

    Only hosted services are matched, by host name. Local servers share common
    ports, so a local preset is never inferred from an address.
    """
    if not endpoint:
        return None
    try:
        host = (urlsplit(endpoint).hostname or "").lower()
    except ValueError:
        return None
    for preset in PRESETS.values():
        if not preset.local and urlsplit(preset.endpoint).hostname == host:
            return preset.name
    return None
