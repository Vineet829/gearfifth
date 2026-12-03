"""Named providers, per-model settings and ``provider/model`` references.

User configuration may declare model servers under ``[providers.NAME]`` and
models under ``[providers.NAME.models.KEY]``. A model is then chosen as
``NAME/KEY``. The older single-provider keys (``provider``, ``model``,
``endpoint``, ``api_key_env``) keep working unchanged.

Every setting has one place. Server settings sit in the provider table, model
settings in the model table, and a preset supplies defaults for both. Values a
user declares win over a preset; a preset never claims a limit it has not been
told. Credentials are read only from the variables named here, or from the key
the user saved for the server (``saved_key_service``), and only when an adapter is
created.
"""

from __future__ import annotations

import copy
import difflib
import json
import math
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

from gearfifth.protocol import GearFifthError
from gearfifth.providers.common import EFFORT_LEVELS, check_base_url
from gearfifth.providers.presets import PRESETS, preset_for_endpoint

API_KINDS = ("chat", "responses", "anthropic", "ollama")
# The single-provider form: provider name -> wire API.
LEGACY_KINDS = {
    "anthropic": "anthropic",
    "openai": "chat",
    "openai-responses": "responses",
    "ollama": "chat",
    "openai-compatible": "chat",
}
LEGACY_ENDPOINTS = {
    "anthropic": "https://api.anthropic.com",
    "openai": "https://api.openai.com/v1",
    "openai-responses": "https://api.openai.com/v1",
    "ollama": "http://localhost:11434/v1",
}
# The key variable a single-provider name reads when no api_key_env is set.
DEFAULT_KEYS = {
    "anthropic": "ANTHROPIC_API_KEY",
    "openai": "OPENAI_API_KEY",
    "openai-responses": "OPENAI_API_KEY",
}
PROVIDER_FIELDS = frozenset(
    {
        "preset",
        "api",
        "endpoint",
        "api_key_env",
        "headers",
        "headers_env",
        "auth",
        "stream_usage",
        "max_tokens_field",
        "keep_alive",
        "models",
    }
)
MODEL_FIELDS = frozenset(
    {
        "id",
        "context_window",
        "max_output_tokens",
        "temperature",
        "effort",
        "tools",
        "replay_reasoning",
        "send_effort",
        "parallel_tool_calls",
    }
)
SWITCHES = ("auth", "stream_usage", "max_tokens_field", "keep_alive")
MAX_TOKENS = 2**32 - 1
MAX_PROVIDERS = 64
MAX_MODELS = 256
MAX_HEADERS = 16
ENV_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\Z")
PROVIDER_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}\Z")
HEADER_NAME = re.compile(r"[!#$%&'*+.^_`|~0-9A-Za-z-]{1,128}\Z")
# Set by the HTTP layer or by the adapter; a configured value would conflict.
RESERVED_HEADERS = frozenset(
    {
        "host",
        "content-length",
        "content-type",
        "transfer-encoding",
        "connection",
        "accept-encoding",
        "anthropic-version",
    }
)
# Credentials belong in headers_env, so they never sit in the file as text.
SECRET_HEADERS = frozenset(
    {"authorization", "proxy-authorization", "x-api-key", "api-key", "cookie"}
)


def credential_header(name: str) -> bool:
    """Whether a header's name says that it carries a credential.

    The headers above, and a gateway's own key header such as X-Portkey-Api-Key or
    Helicone-Auth; X-Title or HTTP-Referer is not one. Used only to word messages.
    """
    lowered = name.lower()
    return lowered in SECRET_HEADERS or any(
        word in lowered for word in ("key", "token", "auth", "secret")
    )


def invalid(message: str) -> GearFifthError:
    return GearFifthError("invalid_arguments", message)


def _key(key: str) -> str:
    """A table key as TOML writes it: bare when it can be, quoted otherwise."""
    return key if re.fullmatch(r"[A-Za-z0-9_-]+", key) else json.dumps(key, ensure_ascii=False)


def _where(source: Path | None) -> str:
    return f" in {source}" if source is not None else ""


def _distance(first: str, second: str) -> int:
    """Edits between two names, counting a swap of neighbouring letters as one."""
    rows = [list(range(len(second) + 1))]
    for i, a in enumerate(first, 1):
        row = [i]
        for j, b in enumerate(second, 1):
            cost = min(rows[-1][j] + 1, row[j - 1] + 1, rows[-1][j - 1] + (a != b))
            if i > 1 and j > 1 and a == second[j - 2] and first[i - 2] == b:
                cost = min(cost, rows[-2][j - 2] + 1)
            row.append(cost)
        rows.append(row)
    return rows[-1][-1]


def closest_name(name: str, known) -> str | None:
    """The known name a typo most likely meant, or None when none is close."""
    if not isinstance(name, str) or len(name) > 64:
        return None
    scored = []
    for candidate in known:
        distance = _distance(name.lower(), candidate.lower())
        if distance <= max(1, len(candidate) // 3):
            ratio = difflib.SequenceMatcher(None, name, candidate).ratio()
            scored.append((distance, abs(len(name) - len(candidate)), -ratio, candidate))
    return min(scored)[-1] if scored else None


def unknown_fields(
    value: object, allowed: set | frozenset, table: str = "", source: Path | None = None
) -> None:
    """Name each unknown field with its table and file, and the closest known name."""
    if not isinstance(value, dict):
        raise invalid(f"{table.rstrip('.') or 'configuration'} must be a table{_where(source)}")
    extra = sorted(set(value) - set(allowed))
    if not extra:
        return
    names = []
    for name in extra:
        close = closest_name(name, sorted(allowed))
        names.append(f'"{table}{name}"' + (f' (did you mean "{table}{close}"?)' if close else ""))
    raise invalid(
        f"Unknown field{'s' if len(extra) > 1 else ''} {', '.join(names)}{_where(source)}; "
        f"known fields: {', '.join(sorted(allowed))}"
    )


def value_error(path: str, value: object, source: Path | None, expected: str) -> GearFifthError:
    """``path = value in FILE: expected`` with the value as TOML would show it."""
    try:
        shown = json.dumps(value, ensure_ascii=False)
    except (TypeError, ValueError):
        shown = repr(value)
    if len(shown) > 80:
        shown = shown[:77] + "..."
    return invalid(f"{path} = {shown}{_where(source)}: {expected}")


def header_text(value: str) -> bool:
    """Text an HTTP header can carry: printable ASCII and tabs, with no space or tab
    at either end (RFC 9110 field values)."""
    return value == value.strip(" \t") and all(char == "\t" or " " <= char <= "~" for char in value)


def _text(value: object, path: str, source: Path | None, limit: int = 256) -> str:
    if (
        not isinstance(value, str)
        or not value.strip()
        or len(value.encode()) > limit
        or any(ord(char) < 32 or ord(char) == 127 for char in value)
    ):
        raise value_error(path, value, source, f"use nonempty text of up to {limit} bytes")
    return value


def _flag(value: object, path: str, source: Path | None) -> bool:
    if type(value) is not bool:
        raise value_error(path, value, source, "use true or false")
    return value


def _tokens(value: object, path: str, source: Path | None) -> int:
    if type(value) is not int or not 1 <= value <= MAX_TOKENS:
        raise value_error(
            path, value, source, f"use a whole number of tokens from 1 to {MAX_TOKENS}"
        )
    return value


def model_settings(value: dict, path: str, source: Path | None = None) -> dict:
    """Validate one ``[providers.NAME.models.KEY]`` table."""
    unknown_fields(value, MODEL_FIELDS, path + ".", source)
    result = {}
    for key, item in value.items():
        where = f"{path}.{key}"
        if key == "id":
            result[key] = _text(item, where, source)
        elif key in ("context_window", "max_output_tokens"):
            result[key] = _tokens(item, where, source)
        elif key == "temperature":
            if type(item) not in (int, float) or not math.isfinite(item) or not 0 <= item <= 2:
                raise value_error(where, item, source, "use a number from 0 to 2")
            result[key] = item
        elif key == "effort":
            if item not in EFFORT_LEVELS:
                raise value_error(where, item, source, f"use one of {', '.join(EFFORT_LEVELS)}")
            result[key] = item
        else:
            result[key] = _flag(item, where, source)
    if result.get("max_output_tokens", 0) > result.get("context_window", MAX_TOKENS):
        raise value_error(
            f"{path}.max_output_tokens",
            result["max_output_tokens"],
            source,
            f"use at most the model's context_window ({result['context_window']})",
        )
    return result


def _headers(value: object, path: str, source: Path | None, from_env: bool) -> dict:
    if not isinstance(value, dict) or len(value) > MAX_HEADERS:
        raise value_error(path, value, source, f"use a table of up to {MAX_HEADERS} headers")
    result = {}
    for name, item in value.items():
        where = f'{path}."{name}"'
        if not isinstance(name, str) or not HEADER_NAME.fullmatch(name):
            raise invalid(f"{where}{_where(source)}: not a valid HTTP header name")
        lowered = name.lower()
        if lowered in RESERVED_HEADERS:
            raise invalid(f"{where}{_where(source)}: Gear Fifth sets this header itself")
        if lowered in {existing.lower() for existing in result}:
            raise invalid(f"{where}{_where(source)}: the header is listed twice")
        if from_env:
            if not isinstance(item, str) or not ENV_NAME.fullmatch(item):
                raise value_error(
                    where, item, source, "use the name of an environment variable, not its value"
                )
        else:
            if lowered in SECRET_HEADERS:
                raise invalid(
                    f"{where}{_where(source)}: a credential header must name a variable in "
                    "headers_env, so that the value is not stored in the file"
                )
            if not isinstance(item, str) or len(item.encode()) > 1024 or not header_text(item):
                # The value is not shown: it may be meant to stay out of logs.
                raise invalid(
                    f"{where}{_where(source)}: use printable ASCII text and tabs, up to 1024 "
                    "bytes, without spaces or tabs at either end; an HTTP header cannot carry "
                    "other characters"
                )
        result[name] = item
    return result


def own_api(preset, endpoint: str | None, table: dict | None = None) -> str | None:
    """The preset's own API, used at its built-in address only.

    That is Ollama's own route for the ``ollama`` server at
    ``http://localhost:11434/v1``. Another address, or a Chat Completions switch
    (``stream_usage``, ``max_tokens_field``) in the server's table, keeps the
    OpenAI-compatible route; ``api`` chooses either.
    """
    if preset is None or preset.own_api is None or endpoint != check_base_url(preset.endpoint):
        return None
    if any(key in (table or {}) for key in ("stream_usage", "max_tokens_field")):
        return None
    return preset.own_api


# Ollama's keep_alive: a Go duration such as "10m" or "1h30m", "0", or whole seconds;
# a negative value keeps the model loaded.
KEEP_ALIVE = re.compile(r"0|-?(?:[0-9]+(?:\.[0-9]+)?(?:ns|us|µs|ms|s|m|h))+")


def _keep_alive(value: object, path: str, source: Path | None) -> int | str:
    if type(value) is int and -1 <= value <= 2**31 - 1:
        return value
    if isinstance(value, str) and KEEP_ALIVE.fullmatch(value):
        return value
    raise value_error(
        path,
        value,
        source,
        'use a duration such as "10m", or whole seconds (-1 keeps the model loaded)',
    )


def _declaration(name: str, value: object, source: Path | None) -> dict:
    path = f"providers.{name}"
    unknown_fields(value, PROVIDER_FIELDS, path + ".", source)
    preset_name = value.get("preset")
    if preset_name is not None and preset_name not in PRESETS:
        raise value_error(f"{path}.preset", preset_name, source, f"use one of {', '.join(PRESETS)}")
    endpoint = value.get("endpoint")
    if endpoint is not None:
        if not isinstance(endpoint, str):
            raise value_error(f"{path}.endpoint", endpoint, source, "use a URL")
        try:
            endpoint = check_base_url(endpoint)
        except GearFifthError as error:
            raise invalid(f"{path}.endpoint{_where(source)}: {error.message}") from None
    # A provider named after a preset uses it, as does a hosted service's address.
    preset_name = preset_name or (name if name in PRESETS else preset_for_endpoint(endpoint))
    preset = PRESETS.get(preset_name)
    if endpoint is None:
        if preset is None:
            raise invalid(
                f"{path}{_where(source)} needs an endpoint, or a preset: {', '.join(PRESETS)}"
            )
        endpoint = check_base_url(preset.endpoint)
    api = value.get("api", own_api(preset, endpoint, value) or (preset.api if preset else "chat"))
    if api not in API_KINDS:
        raise value_error(f"{path}.api", api, source, f"use one of {', '.join(API_KINDS)}")
    result = {"api": api, "endpoint": endpoint, "preset": preset_name}
    key_env = value.get("api_key_env")
    if key_env is not None and (not isinstance(key_env, str) or not ENV_NAME.fullmatch(key_env)):
        raise value_error(
            f"{path}.api_key_env", key_env, source, "use the name of an environment variable"
        )
    # A preset's key variable is sent only to that service's own address.
    if key_env is None and preset is not None and preset.key_env:
        if endpoint == check_base_url(preset.endpoint):
            key_env = preset.key_env
    if key_env is not None:
        result["api_key_env"] = key_env
    result["headers"] = _headers(value.get("headers", {}), f"{path}.headers", source, False)
    result["headers_env"] = _headers(
        value.get("headers_env", {}), f"{path}.headers_env", source, True
    )
    sent = {header.lower() for header in result["headers"]}
    for header in result["headers_env"]:
        if header.lower() in sent:
            raise invalid(
                f'{path}.headers_env."{header}"{_where(source)}: also set in {path}.headers'
            )
    switches = dict(preset.switches) if preset else {}
    # Settings the selected API never sends are refused, as auth is below.
    for key in ("stream_usage", "max_tokens_field"):
        if key in value and api != "chat":
            raise invalid(f'{path}.{key}{_where(source)}: only api = "chat" uses this setting')
    if "auth" in value:
        if api != "anthropic" or value["auth"] not in ("x-api-key", "bearer"):
            raise value_error(
                f"{path}.auth",
                value["auth"],
                source,
                'use "x-api-key" or "bearer", with api = "anthropic"',
            )
        switches["auth"] = value["auth"]
    if "stream_usage" in value:
        switches["stream_usage"] = _flag(value["stream_usage"], f"{path}.stream_usage", source)
    if "max_tokens_field" in value:
        if value["max_tokens_field"] not in ("max_tokens", "max_completion_tokens"):
            raise value_error(
                f"{path}.max_tokens_field",
                value["max_tokens_field"],
                source,
                'use "max_tokens" or "max_completion_tokens"',
            )
        switches["max_tokens_field"] = value["max_tokens_field"]
    if "keep_alive" in value:
        if api != "ollama":
            raise invalid(
                f'{path}.keep_alive{_where(source)}: only api = "ollama" uses this setting'
            )
        switches["keep_alive"] = _keep_alive(value["keep_alive"], f"{path}.keep_alive", source)
    result["switches"] = switches
    models = value.get("models", {})
    if not isinstance(models, dict) or len(models) > MAX_MODELS:
        raise value_error(f"{path}.models", models, source, f"use up to {MAX_MODELS} model tables")
    result["models"] = {}
    for key, settings in models.items():
        _text(key, f"{path}.models", source)
        result["models"][key] = model_settings(settings, f"{path}.models.{_key(key)}", source)
        if api == "anthropic" and "parallel_tool_calls" in result["models"][key]:
            raise invalid(
                f"{path}.models.{_key(key)}.parallel_tool_calls{_where(source)}: "
                'api = "anthropic" does not send this setting'
            )
    return result


def validate_providers(value: object, source: Path | None = None) -> dict:
    """Validate ``[providers]`` without reading any variable or contacting a server."""
    if not isinstance(value, dict):
        raise invalid(f"providers must be a table{_where(source)}")
    if len(value) > MAX_PROVIDERS:
        raise invalid(f"providers{_where(source)}: declare at most {MAX_PROVIDERS} providers")
    result = {}
    for name, declaration in value.items():
        if not isinstance(name, str) or not PROVIDER_NAME.fullmatch(name) or name == "scripted":
            raise invalid(
                f'providers."{name}"{_where(source)}: a provider name uses letters, digits, '
                "dots, dashes and underscores (up to 64), and is not scripted"
            )
        result[name] = _declaration(name, declaration, source)
    return result


def split_reference(text: str, providers: dict) -> tuple[str, str] | None:
    """``NAME/MODEL`` when NAME is a declared provider; otherwise a plain model ID.

    Model IDs often contain slashes, so only a declared name makes a reference.
    """
    name, slash, model = text.partition("/")
    if slash and model.strip() and name in providers:
        return name, model
    return None


def choose_model(config: dict, text: str) -> None:
    """Select ``text`` as the session model, following a reference to its provider.

    A plain model ID keeps the current provider, as before. A reference also
    selects the declared provider; its endpoint and key variable then come from
    the declaration, never from an earlier layer.
    """
    reference = split_reference(text, config.get("providers", {}))
    if reference is None:
        config["model"]["model"] = text
        return
    name, model = reference
    if name != config["model"]["provider"]:
        config["model_roles"] = {}
    config["model"] = {"provider": name, "model": model}
    config.pop("api_key_env", None)


def known_server(config: dict) -> str | None:
    """The preset a selected provider names without a ``[providers.NAME]`` table.

    ``--provider lmstudio`` then works like an empty ``[providers.lmstudio]``
    table. The older single-provider names keep their own rules.
    """
    name = config["model"]["provider"]
    if name in config.get("providers", {}) or name in LEGACY_KINDS or name not in PRESETS:
        return None
    return name


def finish_selection(config: dict) -> None:
    """Fill a declared provider's endpoint and key variable; refuse conflicting values.

    Runs after every configuration layer and again on resume, so it accepts values
    it filled in itself.
    """
    name = config["model"]["provider"]
    declaration = config.get("providers", {}).get(name)
    preset = PRESETS.get(known_server(config) or "")
    if preset is not None:
        endpoint = check_base_url(config["model"].get("endpoint") or preset.endpoint)
        config["model"]["endpoint"] = endpoint
        # As for a declared server: the key variable goes only to the service's own address.
        if preset.key_env and not config.get("api_key_env"):
            if endpoint == check_base_url(preset.endpoint):
                config["api_key_env"] = preset.key_env
        return
    if declaration is None:
        return
    endpoint = config["model"].get("endpoint")
    if endpoint is not None and check_base_url(endpoint) != declaration["endpoint"]:
        raise invalid(
            f'provider "{name}" is declared under [providers.{name}] with the endpoint '
            f"{declaration['endpoint']}; set a different endpoint there, not at the top level "
            "or on the command line"
        )
    key = config.get("api_key_env")
    if key is not None and key != declaration.get("api_key_env"):
        raise invalid(
            f'provider "{name}" is declared under [providers.{name}]; set its api_key_env '
            "there, not at the top level or on the command line"
        )
    config["model"]["endpoint"] = declaration["endpoint"]
    if declaration.get("api_key_env"):
        config["api_key_env"] = declaration["api_key_env"]


def same_address(first: str, second: str) -> bool:
    """Two base URLs of one server: equal, or this computer at the same port and path.

    ``localhost``, ``127.0.0.1`` and ``::1`` are spellings of this computer, so
    ``http://localhost:11434/v1`` and ``http://127.0.0.1:11434/v1`` match.
    """
    if first == second:
        return True
    try:
        a, b = urlsplit(first), urlsplit(second)
        ports = [
            part.port or {"http": 80, "https": 443}.get(part.scheme.lower()) for part in (a, b)
        ]
    except ValueError:
        return False
    loopback = {"localhost", "127.0.0.1", "::1"}
    return (
        (a.hostname or "").lower() in loopback
        and (b.hostname or "").lower() in loopback
        and a.scheme.lower() == b.scheme.lower()
        and ports[0] == ports[1]
        and a.path.rstrip("/") == b.path.rstrip("/")
    )


def credential_variables(config: dict) -> set[str]:
    """Every variable that holds a model credential in this configuration.

    That is the selected connection's key variable, including the default one of
    the single-provider form (``ANTHROPIC_API_KEY``, ``OPENAI_API_KEY``) when no
    ``api_key_env`` is set, and the key and header variables of every declared
    provider. Roles and ``/model`` can only reach those.
    """
    names = {config["api_key_env"]} if config.get("api_key_env") else set()
    if isinstance(config.get("model"), dict):
        try:
            selected = resolve_connection(config).key_variable
        except GearFifthError:
            # Refused when the adapter is built; until then keep the default key away too.
            selected = DEFAULT_KEYS.get(config["model"].get("provider"))
        if selected:
            names.add(selected)
    for declaration in config.get("providers", {}).values():
        if declaration.get("api_key_env"):
            names.add(declaration["api_key_env"])
        names.update(declaration.get("headers_env", {}).values())
    return names


@dataclass(frozen=True)
class Connection:
    """Everything needed to build one adapter; holds variable names, never values."""

    provider: str
    api: str
    endpoint: str | None
    model: str
    key_variable: str | None
    key_required: bool
    preset: str | None = None
    declared: bool = False
    settings: dict = field(default_factory=dict)
    switches: dict = field(default_factory=dict)
    headers: dict = field(default_factory=dict)
    headers_env: dict = field(default_factory=dict)


def _declared_model(declaration: dict, model: str) -> tuple[str, dict]:
    """The server-side ID and settings for a model key or ID."""
    models = declaration.get("models", {})
    if model in models:
        return models[model].get("id", model), models[model]
    for key, settings in models.items():
        if settings.get("id", key) == model:
            return model, settings
    return model, {}


def resolve_connection(config: dict) -> Connection:
    """Turn the selected provider and model into one connection, without any I/O."""
    info = config["model"]
    name, model = info["provider"], info["model"]
    declaration = config.get("providers", {}).get(name)
    if declaration is None and known_server(config):
        selected = copy.deepcopy(config)
        finish_selection(selected)
        table = {"endpoint": selected["model"]["endpoint"]}
        if selected.get("api_key_env"):
            table["api_key_env"] = selected["api_key_env"]
        declaration = _declaration(name, table, None)
    if declaration is not None:
        finish_selection(copy.deepcopy(config))
        preset = PRESETS.get(declaration.get("preset"))
        model_id, settings = _declared_model(declaration, model)
        key = declaration.get("api_key_env")
        return Connection(
            provider=name,
            api=declaration["api"],
            endpoint=declaration["endpoint"],
            model=model_id,
            key_variable=key,
            key_required=key is not None,
            preset=declaration.get("preset"),
            declared=True,
            settings={**(preset.settings if preset else {}), **settings},
            switches=dict(declaration.get("switches", {})),
            headers=dict(declaration.get("headers", {})),
            headers_env=dict(declaration.get("headers_env", {})),
        )
    if name not in LEGACY_KINDS:
        known = sorted({*PRESETS, *LEGACY_KINDS})
        close = closest_name(name, [*known, *config.get("providers", {})])
        raise invalid(
            f"unknown provider {name!r}"
            + (f' (did you mean "{close}"?)' if close else "")
            + f": use a known server name ({', '.join(known)}), or declare it under [providers]"
        )
    endpoint = info.get("endpoint") or LEGACY_ENDPOINTS.get(name)
    endpoint = check_base_url(endpoint) if endpoint is not None else None
    if endpoint is None:
        raise invalid("provider openai-compatible needs an endpoint URL")
    configured_key = config.get("api_key_env")
    default_key = DEFAULT_KEYS.get(name)
    if name == "openai-responses":
        required = configured_key is not None or endpoint == LEGACY_ENDPOINTS[name]
    else:
        required = default_key is not None or configured_key is not None
    # Quirk defaults only: a preset found from a hosted address never changes the key.
    preset_name = "ollama" if name == "ollama" else preset_for_endpoint(endpoint)
    preset = PRESETS.get(preset_name)
    switches = dict(preset.switches) if preset else {}
    if name == "openai":
        switches["max_tokens_field"] = "max_completion_tokens"
    elif name == "openai-compatible":
        switches.pop("max_tokens_field", None)
    return Connection(
        provider=name,
        api=own_api(preset, endpoint) or LEGACY_KINDS[name],
        endpoint=endpoint,
        model=model,
        key_variable=(configured_key or default_key) if required else None,
        key_required=required,
        preset=preset_name,
        settings=dict(preset.settings) if preset else {},
        switches=switches,
    )


# The service whose saved key a single-provider name uses; the others use none.
LEGACY_SERVICES = {
    "anthropic": "anthropic",
    "openai": "openai",
    "openai-responses": "openai",
    "ollama": "ollama",
}


def saved_key_service(connection: Connection) -> str | None:
    """The service whose saved key (``gearfifth.credentials``) this connection may send.

    A key variable that is set always comes first; this names the fallback, or
    None when there is none:

    - A variable the user named, rather than the service's own default one, is the
      only source: ``--api-key-env NAME`` or ``api_key_env`` keeps using it alone,
      and so does a credential header in ``headers_env``.
    - A built-in hosted service's key goes only to that service's own address, as
      its variable does.
    - A server declared under ``[providers.NAME]`` uses the key saved for NAME at
      the address declared for it. The single-provider names use their service's.
    """
    name = connection.provider if connection.declared else LEGACY_SERVICES.get(connection.provider)
    if name is None or any(credential_header(header) for header in connection.headers_env):
        return None
    builtin = PRESETS.get(name)
    if builtin is not None and not builtin.local:
        own = connection.endpoint == check_base_url(builtin.endpoint)
        return name if own and connection.key_variable in (None, builtin.key_env) else None
    preset = PRESETS.get(connection.preset or "")
    default = (
        preset.key_env
        if preset is not None and connection.endpoint == check_base_url(preset.endpoint)
        else None
    )
    return name if connection.key_variable in (None, default) else None


def describe_selection(config: dict) -> dict:
    """The selected provider, model and default effort, for status lines; no I/O."""
    try:
        connection = resolve_connection(config)
    except GearFifthError:
        return {}
    result = {"provider": connection.provider, "model": connection.model}
    if connection.settings.get("effort"):
        result["effort"] = connection.settings["effort"]
    return result


def read_secret(variable: str, env: Callable[[str], str | None], purpose: str) -> str:
    """The variable's value without surrounding whitespace, checked as header text.

    A line ending left by a file with Windows line endings is removed. Other
    characters an HTTP header cannot carry are refused by the variable's name;
    the value never appears in the message.
    """
    value = (env(variable) or "").strip()
    if not value:
        raise invalid(f"{purpose} from the environment variable {variable}, which is not set")
    if not header_text(value):
        raise invalid(
            f"{purpose} from the environment variable {variable}, which holds characters "
            "an HTTP header cannot carry; use printable ASCII only"
        )
    return value
