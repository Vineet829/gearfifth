"""Provider factory with endpoint-scoped credential resolution."""

from __future__ import annotations

import os
from collections.abc import Callable
from pathlib import Path

from gearfifth.protocol import GearFifthError
from gearfifth.providers.anthropic import DEFAULT_BASE_URL, AnthropicProvider
from gearfifth.providers.common import (
    EFFORT_LEVELS,
    ModelOptions,
    Provider,
    RetryPolicy,
    check_base_url,
    check_effort,
    hide_in_records,
)
from gearfifth.providers.ollama import OllamaProvider
from gearfifth.providers.openai import OLLAMA_BASE_URL, OPENAI_BASE_URL, OpenAiCompatProvider
from gearfifth.providers.presets import PRESETS
from gearfifth.providers.registry import (
    credential_header,
    read_secret,
    resolve_connection,
    saved_key_service,
)
from gearfifth.providers.responses import ResponsesProvider
from gearfifth.providers.scripted import ScriptedProvider, text_reply, tool_reply

__all__ = [
    "Provider",
    "RetryPolicy",
    "ModelOptions",
    "AnthropicProvider",
    "OpenAiCompatProvider",
    "OllamaProvider",
    "ResponsesProvider",
    "ScriptedProvider",
    "create_provider",
    "default_endpoint",
    "effective_endpoint",
    "check_base_url",
    "check_effort",
    "no_model_message",
    "EFFORT_LEVELS",
    "text_reply",
    "tool_reply",
]


def default_endpoint(provider: str) -> str | None:
    legacy = {
        "anthropic": DEFAULT_BASE_URL,
        "openai": OPENAI_BASE_URL,
        "openai-responses": OPENAI_BASE_URL,
        "ollama": OLLAMA_BASE_URL,
    }.get(provider)
    preset = PRESETS.get(provider)
    return legacy or (preset.endpoint if preset else None)


def effective_endpoint(model: dict) -> str | None:
    endpoint = model.get("endpoint") or default_endpoint(model["provider"])
    return check_base_url(endpoint) if endpoint is not None else None


def no_model_message() -> str:
    """What to do when no model is set: gearfifth connect first, then one-run choices.

    Contacts no server and reads no variable.
    """
    local = ", ".join(name for name, preset in PRESETS.items() if preset.local)
    return "\n".join(
        [
            "No model is set. Run: gearfifth connect",
            "It finds the model servers on this computer and the services you have keys "
            "for, asks which model to use and saves your choice.",
            "For one run instead: gearfifth --provider PROVIDER --model MODEL",
            f"  PROVIDER is {local} on this computer,",
            "  or a hosted service such as openrouter, groq or anthropic, with its key "
            "variable set.",
        ]
    )


def _key_purpose(connection) -> str:
    if connection.declared:
        return f'provider "{connection.provider}" reads its API key'
    if connection.provider == "anthropic":
        return (
            'the provider "anthropic" (used when --model comes without --provider) reads its '
            "API key"
        )
    return f'the provider "{connection.provider}" reads its API key'


def create_provider(
    config: dict, *, env: Callable[[str], str | None] = os.environ.get, effort: str | None = None
) -> Provider:
    """Read only the selected provider's key variables; never serialize credentials.

    The key is the connection's key variable when it is set and not empty,
    otherwise the key the user saved for the server (``registry.saved_key_service``)
    in the state folder of ``config["home"]``. A saved key is handed to the
    adapter only; it never enters the environment or the configuration.
    """
    info = config["model"]
    if not info["model"].strip():
        raise GearFifthError("invalid_arguments", no_model_message())
    if info["provider"] == "scripted" and "replies" in config:
        return ScriptedProvider(config["replies"])
    connection = resolve_connection(config)
    key = None
    service = saved_key_service(connection)
    key_env = connection.key_variable
    # Read once: the variable decides, and a saved key is only the fallback.
    value = env(key_env) if key_env else None
    unread = None  # why the saved keys could not be read, when the key is needed
    if service is not None and not (value or "").strip():
        from gearfifth.credentials import saved_key

        # When the saved keys cannot be read, a connection that needs no key starts
        # without them, with a notice.
        try:
            key = saved_key(
                service,
                Path(config["home"]) if config.get("home") else None,
                needed=connection.key_required,
            )
        except GearFifthError as error:
            if error.code != "io":
                raise
            unread = error.message
    saved = service if key else None
    if connection.key_required and key is None:
        try:
            key = read_secret(key_env, lambda _name: value, _key_purpose(connection))
        except GearFifthError as error:
            if unread is not None:
                error.message += f", and the saved keys could not be read: {unread}"
            elif service is not None and not (value or "").strip():
                error.message += (
                    f", and no key is saved for {service}; set the variable, or save the "
                    f"key with: gearfifth connect {service}"
                )
            elif service is None and not (value or "").strip():
                # A variable the person named is the only source of the key.
                error.message += "; set it to the provider's key"
            if (
                service is not None
                and not connection.declared
                and connection.provider == "anthropic"
            ):
                error.message += (
                    "; to use a model server on this computer instead, run gearfifth connect"
                )
            raise
    # A reply that quotes the key keeps it out of the journal, exports and crash records,
    # and so does one that quotes a header value read from headers_env.
    hide_in_records(key)
    headers = dict(connection.headers)
    for header, variable in connection.headers_env.items():
        headers[header] = read_secret(
            variable, env, f'provider "{connection.provider}" reads the header {header}'
        )
        hide_in_records(headers[header])
    settings, switches = connection.settings, connection.switches
    if effort is None:
        effort = settings.get("effort")
    replay = settings.get("replay_reasoning")
    local = connection.preset in PRESETS and PRESETS[connection.preset].local
    options = ModelOptions(
        context_window=settings.get("context_window"),
        max_output_tokens=settings.get("max_output_tokens"),
        temperature=settings.get("temperature"),
        tools=settings.get("tools", True),
        send_effort=settings.get("send_effort", True),
        parallel_tool_calls=settings.get("parallel_tool_calls"),
        replay_reasoning=replay is True,
        # A local server gets back the reasoning of the current turn, unless the
        # model's replay_reasoning says otherwise.
        replay_task_reasoning=replay is None and local,
        keep_alive=switches.get("keep_alive"),
        stream_usage=switches.get("stream_usage", True),
        max_tokens_field=switches.get("max_tokens_field"),
        auth=switches.get("auth"),
        key_variable=key_env if key and not saved else None,
        key_service=saved,
        preset=connection.preset,
        tool_hint=PRESETS[connection.preset].tool_hint if connection.preset in PRESETS else "",
        headers=tuple(headers.items()),
        secrets=tuple(headers[name] for name in connection.headers_env),
        secret_variables=tuple(
            variable
            for header, variable in connection.headers_env.items()
            if credential_header(header)
        ),
    )
    if connection.api == "anthropic":
        return AnthropicProvider(
            key,
            connection.model,
            base_url=connection.endpoint,
            effort=effort,
            options=options,
            provider_name=connection.provider,
        )
    if connection.api == "ollama":
        return OllamaProvider(
            connection.provider,
            connection.endpoint,
            key,
            connection.model,
            effort=effort,
            options=options,
        )
    adapter = OpenAiCompatProvider if connection.api == "chat" else ResponsesProvider
    return adapter(
        connection.provider,
        connection.endpoint,
        key,
        connection.model,
        effort=effort,
        options=options,
    )
