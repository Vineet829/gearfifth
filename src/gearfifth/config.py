"""Layered configuration; project settings cannot widen user permissions or credentials."""

from __future__ import annotations

import copy
import hashlib
import json
import math
import os
import re
import tomllib
from pathlib import Path

from gearfifth.browser import browser_settings
from gearfifth.classifier import literal_command
from gearfifth.execution import PROVIDER_KEY_VARIABLES, default_backend
from gearfifth.feature_settings import (
    automatic_memory_settings,
    team_settings,
    text_tool_call_settings,
    tolerant_edit_settings,
    workflow_settings,
)
from gearfifth.hooks import validate_hooks
from gearfifth.instructions import open_regular_file
from gearfifth.model_roles import model_roles
from gearfifth.modes import MODES, mode_list, requested_mode, say_once
from gearfifth.protocol import GearFifthError
from gearfifth.providers.registry import (
    choose_model,
    closest_name,
    credential_variables,
    finish_selection,
    split_reference,
    unknown_fields,
    validate_providers,
    value_error,
)

DEFAULT_LIMITS = {
    "max_turns": 50,
    "max_task_duration_ms": 1_800_000,
    "command_timeout_ms": 120_000,
    "max_command_timeout_ms": 600_000,
    "tool_output_max_bytes": 30 * 1024,
    "file_read_max_lines": 2000,
    "file_read_max_bytes": 256 * 1024,
    "instructions_max_bytes": 32 * 1024,
    "compact_for": "window",
    # Summarize between tool rounds when the next request would not fit the window.
    "compact_within_task": True,
}
_FEATURE_VALIDATORS = {
    "browser": browser_settings,
    "automatic_memory": automatic_memory_settings,
    "teams": team_settings,
    "model_roles": model_roles,
    "workflows": workflow_settings,
    "text_tool_calls": text_tool_call_settings,
    "tolerant_edits": tolerant_edit_settings,
}
# Settings that Gear Fifth 0.3.0 named otherwise: the former name is still read, and
# the session says so once (RENAMED_LINES; the server says it in its open reply only).
FORMER_SETTINGS = {
    ("teams", "max_workers"): "max_subagents",
    ("model_roles", "helper"): "subagent",
    ("model_roles", "worker"): "team",
}
# --helpers on the command line and in the app, and helpers in a protocol open.
HELPERS_FLAG = "--helpers is now --subagents."
HELPERS_FIELD = "helpers is now subagents."


def renamed_setting(table: str, old: str, new: str) -> str:
    return f"{table}.{old} is now {table}.{new}."


RENAMED_LINES = (
    HELPERS_FLAG,
    HELPERS_FIELD,
    *(renamed_setting(table, old, new) for (table, old), new in FORMER_SETTINGS.items()),
)
_PATCH_FIELDS = {
    "provider",
    "providers",
    "model",
    "endpoint",
    "api_key_env",
    "mode",
    "approval",
    "strict",
    "isolation",
    "limits",
    "denied_tools",
    "command_rules",
    "mcp_servers",
    "lsp_servers",
    "hooks",
    "shell",
    "sandbox",
} | set(_FEATURE_VALIDATORS)
# What a project file may not set: anything that widens what is allowed, or that moves
# the user's code, keys or data to another place (the model and its server among them).
_USER_ONLY_FIELDS = {
    "model",
    "provider",
    "providers",
    "endpoint",
    "api_key_env",
    "isolation",
    "mcp_servers",
    "lsp_servers",
    "automatic_memory",
    "teams",
    "hooks",
    "model_roles",
    "browser",
    "workflows",
    "text_tool_calls",
    "shell",
    "sandbox",
}
_LIMIT_FIELDS = set(DEFAULT_LIMITS) | {"max_spend_usd", "prices"}
# Allowed ranges of whole-number limits. The command timeout must also stay
# within max_command_timeout_ms, which ``validate`` checks on the merged result.
_LIMIT_RANGES = {
    "max_turns": (1, 10_000),
    "max_task_duration_ms": (1, 86_400_000),
    "command_timeout_ms": (1, 600_000),
    "max_command_timeout_ms": (1, 600_000),
    "tool_output_max_bytes": (64, 16 * 1024 * 1024),
    "file_read_max_lines": (1, 100_000),
    "file_read_max_bytes": (1, 16 * 1024 * 1024),
    "instructions_max_bytes": (1, 1024 * 1024),
}
_ENV_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\Z")


def default_config() -> dict:
    return {
        "model": {"provider": "anthropic", "model": ""},
        "providers": {},
        "mode": "build",
        # Ask: before every change or command, with "s" for the same action until exit.
        "approval": "remember",
        # Strict mode asks twice before an action that cannot be undone.
        "strict": False,
        "enforcement": {"kind": "host"},
        "limits": copy.deepcopy(DEFAULT_LIMITS),
        "denied_tools": [],
        "command_rules": {"allow": [], "ask": [], "deny": []},
        "mcp_servers": {},
        "lsp_servers": {},
        "hooks": {},
        "shell": {"pass_env": []},
        "sandbox": {"toolchains": []},
        **{name: validator({}) for name, validator in _FEATURE_VALIDATORS.items()},
    }


def sandbox_network(isolation, configured: dict) -> dict:
    """``isolation`` with the network setting filled in when it leaves it out.

    Sandbox mode has the network on. A sandbox that the user's configuration turns on
    with ``network = false`` keeps it off, also when --sandbox chooses another one.
    """
    isolation = copy.deepcopy(isolation)
    if isinstance(isolation, dict) and isolation.get("kind") == "os":
        if "network" not in isolation:
            isolation["network"] = configured.get("kind") != "os" or configured.get("network", True)
    return isolation


def _invalid(message: str) -> GearFifthError:
    return GearFifthError("invalid_arguments", message)


def _unknown(value: dict, allowed: set[str], table: str = "", source: Path | None = None) -> None:
    """Name each unknown field with its table, the file when one is known, and the
    closest known field."""
    unknown_fields(value, allowed, table, source)


def _os_reason(error: OSError) -> str:
    return (error.strerror or str(error)).lower()


def _settings_file(path: Path) -> Path | None:
    """The configuration file at ``path``, resolved, or None when there is none.

    Only a name that does not exist means "no configuration". A file that is there
    but cannot be read stops Gear Fifth with one line naming it: its settings can
    restrict as well as choose, so skipping it would drop approval, denied_tools or
    isolation without a word.
    """
    folder = path.parent
    try:
        os.lstat(path)
    except FileNotFoundError:
        if os.path.islink(folder) and not folder.exists():
            raise _invalid(
                f"{folder} is a link to {os.readlink(folder)}, which does not exist; restore it "
                "or remove the link"
            ) from None
        return None
    except NotADirectoryError:
        raise _invalid(f"Cannot read {path}: {folder} is not a folder") from None
    except OSError as error:
        raise _invalid(f"Cannot read {path}: {_os_reason(error)}") from None
    try:
        return path.resolve(strict=True)
    except FileNotFoundError:
        raise _invalid(
            f"{path} is a link to {os.readlink(path)}, which does not exist; restore it or "
            "remove the link"
        ) from None
    except (OSError, RuntimeError) as error:
        reason = _os_reason(error) if isinstance(error, OSError) else "the link loops"
        raise _invalid(f"Cannot read {path}: {reason}") from None


def _same(first: Path, second: Path) -> bool:
    try:
        return os.path.samefile(first, second)
    except OSError:
        return False


def read_settings_text(path: Path) -> str:
    """The text of the configuration file at ``path``, "" when there is none.

    The same rule as every session's (``_settings_file``): only a missing name means
    no configuration; a broken link, a folder or a file that cannot be read is one
    line naming it. A link is read through, as sessions read it.
    """
    resolved = _settings_file(path)
    return "" if resolved is None else _read_text(resolved)


def _read_patch(path: Path) -> dict:
    return _parse_toml(_read_text(path), path)


def _read_text(path: Path) -> str:
    try:
        with open_regular_file(path) as source:
            raw = source.read(1024 * 1024 + 1)
    except OSError as error:
        raise _invalid(f"Cannot read {path}: {_os_reason(error)}") from None
    except GearFifthError as error:
        # The opener reports its own OSError as text with the file's last name only.
        if isinstance(error.__cause__, OSError):
            raise _invalid(f"Cannot read {path}: {_os_reason(error.__cause__)}") from None
        if error.code == "invalid_arguments" and "regular file" in error.message:
            raise _invalid(f"Cannot read {path}: it is not a regular file") from None
        raise
    if len(raw) > 1024 * 1024:
        raise _invalid(f"{path} exceeds 1 MiB")
    try:
        return raw.decode("utf-8")
    except UnicodeError:
        raise _invalid(f"{path} is not UTF-8 text") from None


# No setting nests this deep; a deeper value is refused before anything walks it.
MAX_DEPTH = 32


def _parse_toml(text: str, path: Path) -> dict:
    """Parse one configuration file; any failure is one line naming the file."""
    # Some editors start UTF-8 files with a byte-order mark; it is not part of the TOML.
    text = text.removeprefix("\ufeff")
    try:
        patch = tomllib.loads(text)
    except ValueError as error:
        # tomllib names the line and column of the first error.
        raise _invalid(f"Invalid TOML in {path}: {error}") from None
    except RecursionError:
        raise _invalid(f"Invalid TOML in {path}: values nest too deeply") from None
    stack = [(patch, 1)]
    while stack:
        value, depth = stack.pop()
        if isinstance(value, (dict, list)):
            if depth > MAX_DEPTH:
                raise _invalid(
                    f"Invalid TOML in {path}: values nest more than {MAX_DEPTH} levels deep"
                )
            stack.extend(
                (child, depth + 1)
                for child in (value.values() if isinstance(value, dict) else value)
            )
    return patch


def _apply(
    config: dict, patch: dict, project: bool, source: Path | None = None, *, cli: bool = False
) -> None:
    """Apply one layer. Every value error names the file it came from, when there is one."""
    try:
        _apply_layer(config, patch, project, source, cli)
    except GearFifthError as error:
        if (
            source is not None
            and error.code == "invalid_arguments"
            and str(source) not in (error.message)
        ):
            error.message = f"{error.message} (in {source})"
            error.args = (error.message,)
        raise


def _apply_layer(config: dict, patch: dict, project: bool, source: Path | None, cli: bool) -> None:
    _unknown(patch, _PATCH_FIELDS, source=source)
    if project and "mcp_servers" in patch:
        # Not settings: project_servers reads them, and each waits for the user's yes.
        patch = {key: value for key, value in patch.items() if key != "mcp_servers"}
    refused = sorted(_USER_ONLY_FIELDS.intersection(patch))
    if project and refused:
        them = "it" if len(refused) == 1 else "them"
        raise _invalid(
            f"Project config cannot set {', '.join(refused)}: a project cannot select the model, "
            "provider credentials, endpoint, isolation, the sandbox's toolchains, integrations, "
            "hooks, the browser, automatic memory, teams, workflows, text tool calls, model roles, "
            "or the shell environment; remove "
            f"{them} from this file and set {them} in ~/.gearfifth/config.toml or with "
            "command-line options"
        )
    if project and "instructions_max_bytes" in (patch.get("limits") or {}):
        # The budget also holds the user's own ~/.gearfifth/AGENTS.md, which may be the
        # user's own restrictions: a project must not be able to cut it away.
        raise _invalid(
            "Project config cannot set limits.instructions_max_bytes: that budget also holds "
            "your own ~/.gearfifth/AGENTS.md; remove it from this file"
        )
    for field in ("provider", "model", "endpoint", "api_key_env", "mode", "approval"):
        if field in patch and not isinstance(patch[field], str):
            raise value_error(field, patch[field], source, "use text")
    if "providers" in patch:
        config["providers"] = validate_providers(patch["providers"], source)
    reference = split_reference(patch["model"], config["providers"]) if "model" in patch else None
    if cli and reference and {"provider", "endpoint", "api_key_env"}.intersection(patch):
        raise _invalid(
            f'--model {patch["model"]} selects provider "{reference[0]}" with the endpoint and '
            "key variable declared for it; do not combine it with --provider, --endpoint or "
            "--api-key-env"
        )
    if "provider" in patch:
        if patch["provider"] != config["model"]["provider"]:
            config["model"].pop("endpoint", None)
            config.pop("api_key_env", None)
            config["model_roles"] = {}
        config["model"]["provider"] = patch["provider"]
    if "endpoint" in patch:
        if patch["endpoint"] != config["model"].get("endpoint"):
            config["model_roles"] = {}
        config["model"]["endpoint"] = patch["endpoint"]
    if "api_key_env" in patch:
        config["api_key_env"] = patch["api_key_env"]
    if "model" in patch:
        if reference is None:
            check_server_name(patch["model"], config["providers"], "model", source, config)
        # A provider/model reference replaces the single-provider connection above.
        choose_model(config, patch["model"])
    if "mode" in patch:
        said: list[str] = []
        # ask selects Plan; docs, which /docs alone turns on, selects nothing, so the
        # mode stays as it was. load_config's caller shows the line when the session opens.
        mode = requested_mode(patch["mode"], said)
        for line in said:
            say_once(config.setdefault("notices", []), line)
        if mode is None:
            mode = config["mode"]
        if mode not in MODES:
            raise value_error("mode", mode, source, f"use {mode_list()}")
        if project and MODES[config["mode"]].read_only and not MODES[mode].read_only:
            raise _invalid(
                "Project config cannot enable Build or TDD over the user's read-only mode"
            )
        if project and config["mode"] == "tdd" and mode == "build":
            raise _invalid("Project config cannot remove the user's TDD workflow")
        config["mode"] = mode
    if "approval" in patch:
        ranks = {"always": 0, "remember": 1, "auto": 2}
        if patch["approval"] not in ranks:
            raise value_error("approval", patch["approval"], source, "use always, remember or auto")
        if project and ranks[patch["approval"]] > ranks[config["approval"]]:
            raise _invalid("Project config cannot weaken the user's approval policy")
        config["approval"] = patch["approval"]
        if not cli:
            # Written in a configuration file, not the built-in default or an option:
            # a resumed or forked session never asks less often than this, and /ask in
            # a session opened on Auto asks this way. Absent when no file writes it.
            config["approval_written"] = patch["approval"]
    if "isolation" in patch:
        config["enforcement"] = sandbox_network(patch["isolation"], config["enforcement"])
        if not cli:
            # The sandbox a configuration file turns on, apart from --sandbox: a refused
            # MCP call or web page then says that leaving out --sandbox does not help.
            config["isolation_written"] = copy.deepcopy(config["enforcement"])
    if "strict" in patch:
        if not isinstance(patch["strict"], bool):
            raise value_error("strict", patch["strict"], source, "use true or false")
        # A project file can turn strict mode on, never off.
        config["strict"] = (config["strict"] or patch["strict"]) if project else patch["strict"]
    if "command_rules" in patch:
        rules = patch["command_rules"]
        if not isinstance(rules, dict):
            raise _invalid("command_rules must be a table")
        _unknown(rules, {"allow", "ask", "deny"}, "command_rules", source)
        if project and "allow" in rules:
            raise _invalid("Project config cannot set command_rules.allow")
        for effect, entries in rules.items():
            if not isinstance(entries, list):
                raise _invalid(f"command_rules.{effect} must be a list of commands")
            for entry in entries:
                if not literal_command(entry):
                    raise _invalid(
                        f"command_rules.{effect} requires literal words separated by single spaces"
                    )
            existing = config["command_rules"][effect]
            config["command_rules"][effect] = sorted(set(existing).union(entries))
    if "denied_tools" in patch:
        tools = patch["denied_tools"]
        if not isinstance(tools, (list, set)) or not all(isinstance(tool, str) for tool in tools):
            raise _invalid("denied_tools must be a list of tool names")
        check_tool_names(tools, source)
        config["denied_tools"] = sorted(set(config["denied_tools"]) | set(tools))
    if "mcp_servers" in patch:
        servers = copy.deepcopy(patch["mcp_servers"])
        # Kept apart: the policy reads them, the MCP client never does (PolicyState.trusted_tools).
        config["mcp_trusted_tools"] = _trusted_tools(servers)
        config["mcp_servers"] = validate_servers(servers)
    if "lsp_servers" in patch:
        from .lsp import validate_servers as validate_lsp_servers

        config["lsp_servers"] = validate_lsp_servers(copy.deepcopy(patch["lsp_servers"]))
    if "hooks" in patch:
        config["hooks"] = validate_hooks(patch["hooks"])
        for name, hook in config["hooks"].items():
            # A guard hook whose tools name nothing would never run.
            check_tool_names(
                [tool for tool in hook["tools"] if tool != "*"], source, f"hooks.{name}.tools"
            )
    if "shell" in patch:
        shell = patch["shell"]
        _unknown(shell, {"pass_env"}, "shell.", source)
        names = shell.get("pass_env", [])
        if (
            not isinstance(names, list)
            or len(names) > 64
            or not all(isinstance(name, str) and _ENV_NAME.fullmatch(name) for name in names)
        ):
            raise _invalid("shell.pass_env must be a list of up to 64 environment variable names")
        config["shell"] = {"pass_env": list(dict.fromkeys(names))}
    if "sandbox" in patch:
        config["sandbox"] = _sandbox_settings(patch["sandbox"], source)
    for (table, old), new in FORMER_SETTINGS.items():
        if isinstance(patch.get(table), dict) and old in patch[table]:
            # The validator reads the former name; load_config's caller shows the line.
            say_once(config.setdefault("notices", []), renamed_setting(table, old, new))
    for name, validator in _FEATURE_VALIDATORS.items():
        if name in patch:
            config[name] = validator(patch[name])
    for role, options in patch.get("model_roles", {}).items() if "model_roles" in patch else ():
        check_server_name(
            options["model"], config["providers"], f"model_roles.{role}.model", source, config
        )
    if "limits" not in patch:
        return
    limits = patch["limits"]
    _unknown(limits, _LIMIT_FIELDS, "limits.", source)
    for field, value in limits.items():
        if field in _LIMIT_RANGES:
            low, high = _LIMIT_RANGES[field]
            if type(value) is not int or not low <= value <= high:
                raise value_error(
                    f"limits.{field}", value, source, f"use a whole number from {low} to {high}"
                )
            config["limits"][field] = min(config["limits"][field], value) if project else value
        elif field == "max_spend_usd":
            # Refused here rather than at session start, so the message names the file.
            raise _invalid(
                "limits.max_spend_usd is not supported: Gear Fifth has no price data yet, so it "
                f"cannot enforce a spending limit; remove it from {source or 'the settings'}"
            )
        elif field == "compact_for":
            if value not in ("window", "tokens", "cost"):
                raise value_error("limits.compact_for", value, source, "use window, tokens or cost")
            config["limits"][field] = value
        elif field == "compact_within_task":
            if type(value) is not bool:
                raise value_error(f"limits.{field}", value, source, "use true or false")
            config["limits"][field] = value
        elif field == "prices":
            _unknown(value, {"cache_read", "cache_write", "output"}, "limits.prices.", source)
            if set(value) != {"cache_read", "cache_write", "output"} or any(
                type(number) not in (int, float)
                or not math.isfinite(number)
                or not 0 <= number <= 1000
                for number in value.values()
            ):
                raise _invalid(
                    "limits.prices: cache_read, cache_write and output must be numbers from 0 to 1000"
                )
            config["limits"][field] = {
                key: math.floor(number * 1000 + 0.5) for key, number in value.items()
            }


def tool_names() -> frozenset[str]:
    """Every name a session can offer the model or ask about: what denied_tools may name.

    Tools that an embedding application adds through the SDK are named
    ``EXTENSION__TOOL`` and are not known here; such names are accepted.
    """
    from gearfifth.agent_profiles import CATALOGUE_SPEC
    from gearfifth.browser import BrowserTool
    from gearfifth.core.memory import SPEC as MEMORY_SPEC
    from gearfifth.core.prompt import HELPER_SPEC, PLAN_SPEC, SKILL_SPEC
    from gearfifth.core.tdd import tool_spec
    from gearfifth.core.teams import SPEC as TEAM_SPEC
    from gearfifth.core.workflows import SPEC as WORKFLOW_SPEC
    from gearfifth.mcp import McpTool
    from gearfifth.tools.specs import BUILTINS
    from gearfifth.tools.web import NAME as WEB_FETCH

    specs = (CATALOGUE_SPEC, MEMORY_SPEC, HELPER_SPEC, PLAN_SPEC, SKILL_SPEC, TEAM_SPEC)
    return frozenset(
        {
            *BUILTINS,
            *(spec["name"] for spec in (*specs, WORKFLOW_SPEC, tool_spec())),
            McpTool.name,
            BrowserTool.name,
            WEB_FETCH,
            # Project notes, language servers, deferred-tool search and the TDD change
            # check's approval, which have no module-level spec.
            "memory",
            "lsp",
            "tool_search",
            "tdd_change_check",
        }
    )


def check_tool_names(
    names, source: Path | None, setting: str = "denied_tools", registered=None
) -> None:
    """A restriction naming no tool restricts nothing: refuse such a name, listing the tools.

    When the configuration is read, ``registered`` is None and an ``EXTENSION__TOOL``
    name is left for the check when the session opens, where the tools that SDK
    extensions add are known (``check_names_at_open``). Letter case counts.
    """
    known = tool_names() | set(registered or ())
    unknown = [
        name
        for name in names
        if name not in known and (registered is not None or "__" not in name.strip("_"))
    ]
    if not unknown:
        return
    shown = []
    for name in unknown:
        close = closest_name(name, sorted(known))
        shown.append(f'"{name}"' + (f' (did you mean "{close}"?)' if close else ""))
    where = f" in {source}" if source else ""
    mcp = (
        "; an MCP server's own tools are limited with mcp_servers.NAME.allowed_tools, and "
        '"mcp" covers every MCP server'
        if any("__" in name for name in unknown)
        else ""
    )
    raise _invalid(
        f"{setting} names {', '.join(shown)}{where}, which "
        f"{'is not a tool' if len(unknown) == 1 else 'are not tools'} of this session{mcp}; "
        "tools: " + ", ".join(sorted(known))
    )


def _restricting_names(config: dict):
    """Each setting that restricts by tool name, with its names."""
    yield "denied_tools", list(config.get("denied_tools", []))
    for name, hook in config.get("hooks", {}).items():
        yield f"hooks.{name}.tools", [tool for tool in hook.get("tools", []) if tool != "*"]


def check_names_at_open(config: dict, registered) -> None:
    """When a session opens, every name in a restricting setting must be a tool it has.

    ``registered`` holds the tools registered for this session: integrations such as
    the MCP route, the browser and language servers, and the tools SDK extensions
    add. An MCP server's tools are reached through the "mcp" route, never by name.
    """
    for setting, names in _restricting_names(config):
        check_tool_names(names, None, setting, registered)


def check_server_name(
    text: str, providers: dict, field: str, source: Path | None, config: dict | None = None
) -> str | None:
    """A warning when ``NAME/MODEL`` has a NAME close to a declared server's name.

    Only a declared name, written exactly, selects another server; any other text is a
    model ID on the session's server, as many IDs are (``Qwen/Qwen2.5-Coder``). Near a
    declared name it may be a typo, so the warning says where the requests go and
    names the declared servers, without proposing one. It is added to
    ``config["warnings"]`` when ``config`` is given.
    """
    name, slash, model = text.partition("/")
    if not slash or not model.strip() or not providers or name in providers:
        return None
    if closest_name(name, sorted(providers)) is None:
        return None
    warning = (
        f'{field} = "{text}"{" in " + str(source) if source else ""} is a model ID on the '
        f'session\'s own server: "{name}" is not the name of a declared server (declared: '
        + ", ".join(sorted(providers))
        + ")"
    )
    if config is not None and warning not in config.setdefault("warnings", []):
        config["warnings"].append(warning)
    return warning


def _sandbox_settings(table, source: Path | None) -> dict:
    """``[sandbox] toolchains``: folders whose toolchains sandboxed commands may read and run.

    User configuration only. Each entry is an absolute path or starts with ``~/``;
    the sandbox refuses one that is, or holds, the home folder or a protected folder.
    """
    if not isinstance(table, dict):
        raise _invalid("sandbox must be a table")
    _unknown(table, {"toolchains"}, "sandbox.", source)
    entries = table.get("toolchains", [])
    if (
        not isinstance(entries, list)
        or len(entries) > 64
        or not all(
            isinstance(entry, str)
            and 1 < len(entry) <= 4096
            and "\0" not in entry
            and (entry.startswith("/") or entry.startswith("~/"))
            for entry in entries
        )
    ):
        raise _invalid(
            "sandbox.toolchains must be a list of up to 64 folders, each an absolute path "
            'or one that starts with "~/", such as "~/tools/zig"'
        )
    home_like = [entry for entry in entries if entry.rstrip("/") in {"", "~"}]
    if home_like:
        raise _invalid("sandbox.toolchains cannot list the root or home folder")
    return {"toolchains": list(dict.fromkeys(entries))}


def sandbox_toolchains(home: Path) -> list[str]:
    """``[sandbox] toolchains`` from the user's configuration file in home, never a project's."""
    path = Path(home) / ".gearfifth/config.toml"
    try:
        if not path.exists():
            return []
        resolved = path.resolve(strict=True)
        return _sandbox_settings(_read_patch(resolved).get("sandbox", {}), resolved)["toolchains"]
    except OSError as error:
        raise GearFifthError("io", str(error)) from error


def validate_servers(servers: dict) -> dict:
    """Validate and normalize MCP declarations without starting a server."""
    from gearfifth.mcp import check_own_command
    from gearfifth.mcp import validate_servers as validate_mcp_servers
    from gearfifth.providers.common import check_base_url

    if not isinstance(servers, dict):
        raise _invalid("mcp_servers must be a table")
    validate_mcp_servers(servers)
    for name, server in servers.items():
        check_own_command(name, server)
    for server in servers.values():
        server.setdefault("args", [])
        server.setdefault("env", [])
        server.setdefault("timeout_ms", 30_000)
        if server.get("url") is not None:
            check_base_url(server["url"])
    return servers


def _trusted_tools(servers) -> dict[str, list[str]]:
    """Take each server's trusted_tools out of ``servers``: the tools that run without a
    question. Only the user's own configuration has them; see policy.MCP_TOOL."""
    trusted = {}
    for name, server in servers.items() if isinstance(servers, dict) else ():
        if not isinstance(server, dict) or "trusted_tools" not in server:
            continue
        tools = server.pop("trusted_tools")
        if not isinstance(tools, list) or not all(
            isinstance(tool, str) and 0 < len(tool) <= 128 for tool in tools
        ):
            raise _invalid(f"mcp_servers.{name}.trusted_tools must be a list of tool names")
        trusted[name] = list(dict.fromkeys(tools))
    return trusted


# ------------------------------------------------------------ project servers

# The project file of MCP servers that many MCP clients read, at the project's root.
MCP_JSON = ".mcp.json"
PROJECT_CONFIG = ".gearfifth/config.toml"
# A larger .mcp.json is not read; the session says so and goes on without it.
MCP_JSON_LIMIT = 1024 * 1024
# A project's declarations after this many are not read, and the session says so.
MAX_DECLARATIONS = 64
# Settings that let tools run without a question, in Gear Fifth's form and others'.
_ALLOWANCES = {"trusted_tools", "alwaysAllow", "autoApprove"}
_MCP_JSON_FIELDS = {"type", "command", "args", "env", "url", "headers", "timeout"}
# A loading hint of other clients; it changes nothing here.
_IGNORED_FIELDS = {"alwaysLoad"}
_VARIABLE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?::-([^}]*))?\}")
_BEARER = re.compile(r"Bearer \$\{([A-Za-z_][A-Za-z0-9_]*)\}\Z")
_ENV_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,127}\Z")
_HEADER_NAME = re.compile(r"[!#$%&'*+\-.^_`|~0-9A-Za-z]{1,128}\Z")
# Headers Gear Fifth or HTTP itself sets; a project cannot set them.
_RESERVED_HEADERS = {
    "accept",
    "connection",
    "content-length",
    "content-type",
    "host",
    "last-event-id",
    "mcp-protocol-version",
    "mcp-session-id",
    "transfer-encoding",
}


def _json_object(pairs):
    """A JSON object; a name given twice is refused, so that one cannot hide another."""
    value = dict(pairs)
    if len(value) != len(pairs):
        seen: set = set()
        twice = next(key for key, _ in pairs if key in seen or seen.add(key))
        raise ValueError(f"the name {json.dumps(twice)[:80]} is given twice in one object")
    return value


def _read_project_file(root: Path, relative: str) -> tuple[bytes | None, str | None]:
    """The bytes of a project file, or None and why it was not read; (None, None) when
    there is no such file."""
    path = root / relative
    if not path.exists() and not path.is_symlink():
        return None, None
    try:
        resolved = path.resolve(strict=True)
        if not resolved.is_relative_to(root):
            return None, f"{relative} was not read: it leads outside the project"
        with open_regular_file(resolved) as source:
            raw = source.read(MCP_JSON_LIMIT + 1)
    except (OSError, GearFifthError) as error:
        reason = error.message if isinstance(error, GearFifthError) else error.strerror or error
        return None, f"{relative} was not read: {reason}"
    if len(raw) > MCP_JSON_LIMIT:
        return None, f"{relative} was not read: it is larger than 1 MiB"
    return raw, None


def _project_toml(root: Path) -> tuple[dict | None, str | None]:
    """The project's .gearfifth/config.toml, parsed, or None and why it was not read."""
    raw, problem = _read_project_file(root, PROJECT_CONFIG)
    if raw is None:
        return None, problem
    try:
        return tomllib.loads(raw.decode("utf-8")), None
    except (UnicodeError, ValueError) as error:
        return None, f"{PROJECT_CONFIG} was not read: it is not valid TOML ({error})"
    except RecursionError:
        # tomllib reads nested arrays by recursion; any folder's file comes here.
        return None, f"{PROJECT_CONFIG} was not read: its values nest too deeply"


def _project_patch(root: Path) -> dict | None:
    return _project_toml(root)[0]


def _from_mcp_json(name: str, entry) -> tuple[dict | None, str | None]:
    """An .mcp.json entry in Gear Fifth's form, or None and why it is refused.

    The form keeps the file's ${VAR} references as they are written: they are filled
    in from the user's environment only after the user's yes (filled_in). Besides the
    settings, it has ``values`` (environment values the server receives) and
    ``headers`` (headers sent to it), as the project wrote them; both are shown in
    full in the question before the yes. A project can never allow a tool.
    """
    if not isinstance(entry, dict):
        return None, "its declaration is not an object"
    fields = set(entry) - _IGNORED_FIELDS
    allowance = sorted(fields & _ALLOWANCES)
    if allowance:
        return (
            None,
            f"it sets {allowance[0]}; a project file cannot let tools run without a question",
        )
    unknown = sorted(fields - _MCP_JSON_FIELDS)
    if unknown:
        return None, f"it uses {unknown[0]}, which Gear Fifth does not support"
    kind = entry.get("type", "stdio")
    server: dict = {"values": {}, "headers": {}}
    if kind == "stdio" and "url" not in entry and "headers" not in entry:
        if not isinstance(entry.get("command"), str) or not entry["command"]:
            return None, "it has no command"
        server["command"] = entry["command"]
        args = entry.get("args", [])
        if not isinstance(args, list) or not all(isinstance(arg, str) for arg in args):
            return None, "its args are not a list of text"
        server["args"] = list(args)
        env = entry.get("env", {})
        if not isinstance(env, dict):
            return None, "its env is not an object"
        for key, value in env.items():
            if not _ENV_NAME.fullmatch(key) or not isinstance(value, str):
                return None, f"its env entry {json.dumps(key)[:80]} is not a variable and its text"
        server["values"] = dict(env)
    elif (
        kind in {"http", "streamable-http", "sse"} and "command" not in entry and "env" not in entry
    ):
        if not isinstance(entry.get("url"), str):
            return None, "it has no url"
        server["url"] = entry["url"]
        if kind == "sse":
            server["transport"] = "sse"
        headers = entry.get("headers", {})
        if not isinstance(headers, dict):
            return None, "its headers are not an object"
        for header, value in headers.items():
            if not _HEADER_NAME.fullmatch(header) or not isinstance(value, str):
                return None, f"its header {json.dumps(header)[:80]} is not a header and its text"
            if header.lower() in _RESERVED_HEADERS:
                return None, f"it sets the header {header}, which Gear Fifth sets itself"
            bearer = _BEARER.fullmatch(value)
            if header.lower() == "authorization" and bearer is not None:
                # The token in one of the user's variables, as bearer_token_env sends it.
                server["bearer_token_env"] = bearer.group(1)
            else:
                server["headers"][header] = value
    elif kind in {"stdio", "http", "streamable-http", "sse"}:
        return None, "it mixes a command with a url"
    else:
        return None, (
            f"it uses the {kind} transport; Gear Fifth needs stdio, Streamable HTTP (type http) "
            "or the older HTTP+SSE transport (type sse)"
        )
    if "timeout" in entry:
        server["timeout_ms"] = entry["timeout"]
    return server, None


def _texts(server: dict) -> list[str]:
    """Every text of a declaration in which ${VAR} is filled in."""
    return [
        *(server[key] for key in ("command", "url") if isinstance(server.get(key), str)),
        *server.get("args", []),
        *server.get("values", {}).values(),
        *server.get("headers", {}).values(),
    ]


def referenced(server: dict) -> list[str]:
    """The user's variables a declaration passes on, by ${VAR}, and bearer_token_env."""
    names = [match.group(1) for text in _texts(server) for match in _VARIABLE.finditer(text)]
    if server.get("bearer_token_env"):
        names.append(server["bearer_token_env"])
    names += server.get("env", [])
    return list(dict.fromkeys(names))


def filled_in(server: dict, environ) -> tuple[dict, dict[str, str], dict[str, str]]:
    """A declaration with each ${VAR} and ${VAR:-default} filled in from ``environ``.

    Called only after the user's yes. Returns the settings, the environment values
    and the headers; a variable that is not set and has no default is left as written,
    which project_servers reports as missing before the yes.
    """

    def fill(text: str) -> str:
        def one(match: re.Match) -> str:
            variable, default = match.group(1), match.group(2)
            if variable in environ:
                return environ[variable]
            return default if default is not None else match.group(0)

        return _VARIABLE.sub(one, text)

    result = {key: value for key, value in server.items() if key not in {"values", "headers"}}
    for key in ("command", "url"):
        if isinstance(result.get(key), str):
            result[key] = fill(result[key])
    result["args"] = [fill(arg) for arg in result.get("args", [])]
    values = {key: fill(value) for key, value in server.get("values", {}).items()}
    headers = {key: fill(value) for key, value in server.get("headers", {}).items()}
    return result, values, headers


def _placeholders(server: dict) -> dict:
    """The settings with each ${VAR} replaced by its default or by x, to check their form."""

    def fill(text: str) -> str:
        return _VARIABLE.sub(lambda match: match.group(2) or "x", text)

    result = {key: value for key, value in server.items() if key not in {"values", "headers"}}
    for key in ("command", "url"):
        if isinstance(result.get(key), str):
            result[key] = fill(result[key])
    result["args"] = [fill(arg) for arg in result.get("args", [])]
    return result


def _unusable(server: dict, environ, credentials: set[str]) -> tuple[list[str], str | None]:
    """The variables a declaration needs that are not set, and why it is refused when it
    would pass on a variable that holds a model provider credential. Only whether a
    variable is set is looked at here; its value is read after the user's yes."""
    names = referenced(server)
    refused = [name for name in names if name in credentials]
    reason = f"it uses {refused[0]}, which holds a model provider credential" if refused else None
    without_default = {
        match.group(1)
        for text in _texts(server)
        for match in _VARIABLE.finditer(text)
        if match.group(2) is None
    }
    # As in .mcp.json, a variable set to nothing counts as set where ${VAR} names it; a
    # passed variable or a token variable needs a value, as for the user's own servers.
    named = {
        *server.get("env", []),
        *([server["bearer_token_env"]] if server.get("bearer_token_env") else []),
    }
    missing = [
        name
        for name in names
        if name in without_default
        and name not in environ
        or name in named
        and not environ.get(name)
    ]
    return list(dict.fromkeys(missing)), reason


def project_servers(
    root: Path, config: dict, environ, home: Path | None = None
) -> tuple[list[dict], list[str]]:
    """The MCP servers a project declares, each to be allowed by the user, and warnings.

    They come from the ``mcp_servers`` tables of the project's .gearfifth/config.toml
    and from .mcp.json at its root, in any project, trusted or not: the user's yes
    for each declaration decides, not trust (a file that is also the user's own
    configuration, in ``home``, is not read again). Nothing here starts a server.

    Each declaration is a dictionary: ``name``, ``source`` (the file, relative to
    the project), ``written`` (as written), ``sha256`` (of the three, which the
    user's yes is bound to), ``server`` (in Gear Fifth's form with its ``values``
    and ``headers``, ${VAR} still as written, or None), ``variables`` (the user's
    variables it passes on), ``missing`` (variables not set) and ``refused`` (why it
    cannot be used, or None). Variables are filled in only after the yes (filled_in). A name declared in .gearfifth/config.toml wins over the same
    name in .mcp.json; the other declaration says so in ``refused``. At most
    MAX_DECLARATIONS are read.
    """
    from gearfifth.mcp import validate_servers as validate_mcp_servers
    from gearfifth.providers.common import check_base_url

    root = Path(root).resolve(strict=True)
    credentials = set(PROVIDER_KEY_VARIABLES) | credential_variables(config)
    found: list[tuple[str, str, object]] = []
    warnings: list[str] = []
    user = Path(home or Path.home()) / PROJECT_CONFIG
    own = root / PROJECT_CONFIG
    same = user.exists() and own.exists() and user.samefile(own)
    patch, problem = (None, None) if same else _project_toml(root)
    if problem:
        warnings.append(problem)
    declared = (patch or {}).get("mcp_servers")
    if declared is not None:
        if isinstance(declared, dict):
            found += [(PROJECT_CONFIG, name, entry) for name, entry in declared.items()]
        else:
            warnings.append(f"mcp_servers in {PROJECT_CONFIG} is not a table; it was not read")
    raw, problem = _read_project_file(root, MCP_JSON)
    if problem:
        warnings.append(problem)
    elif raw is not None:
        try:
            value = json.loads(raw.decode("utf-8"), object_pairs_hook=_json_object)
        except (UnicodeError, ValueError, RecursionError) as error:
            value = None
            why = (
                f"it is not valid JSON ({error})"
                if isinstance(error, (json.JSONDecodeError, RecursionError))
                else "it is not UTF-8 text"
                if isinstance(error, UnicodeError)
                else str(error)
            )
            warnings.append(f"{MCP_JSON} was not read: {why}")
        if value is not None:
            servers = value.get("mcpServers") if isinstance(value, dict) else None
            if not isinstance(servers, dict):
                warnings.append(f'{MCP_JSON} was not read: it has no "mcpServers" object')
            else:
                found += [(MCP_JSON, name, entry) for name, entry in servers.items()]
    if len(found) > MAX_DECLARATIONS:
        warnings.append(
            f"This project declares {len(found)} MCP servers; only the first "
            f"{MAX_DECLARATIONS} were read"
        )
        found = found[:MAX_DECLARATIONS]
    result, names = [], set()
    for source, name, entry in found:
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", name):
            # Shown in lines and lists: a name that cannot be used is shortened.
            name = name[:64] + ("…" if len(name) > 64 else "")
            invalid = True
        else:
            invalid = False
        written = copy.deepcopy(entry)
        digest = hashlib.sha256(
            json.dumps(
                {"name": name, "source": source, "written": written},
                sort_keys=True,
                ensure_ascii=False,
                default=str,
            ).encode()
        ).hexdigest()
        item = {
            "name": name,
            "source": source,
            "written": written,
            "sha256": digest,
            "server": None,
            "missing": [],
            "refused": None,
        }
        result.append(item)
        if invalid:
            item["refused"] = "its name is not up to 64 letters, digits, - and _"
            continue
        if name in names:
            item["refused"] = f"{PROJECT_CONFIG} declares a server with this name, which is used"
            continue
        names.add(name)
        if source == MCP_JSON:
            server, item["refused"] = _from_mcp_json(name, entry)
        elif not isinstance(entry, dict):
            server, item["refused"] = None, "its declaration is not a table"
        elif _ALLOWANCES.intersection(entry):
            server = None
            item["refused"] = (
                "it sets trusted_tools; a project file cannot let tools run without a question"
            )
        else:
            server = copy.deepcopy(entry)
        if server is None:
            continue
        if source != MCP_JSON:
            if {"values", "headers"} & set(server):
                item["refused"] = "unknown MCP configuration field"
                continue
            server.update(values={}, headers={})
        item["variables"] = referenced(server)
        item["missing"], item["refused"] = _unusable(server, environ, credentials)
        if item["refused"] is not None or item["missing"]:
            continue
        try:
            # The form is checked with placeholders: the values are read after the yes.
            shape = _placeholders(server)
            validate_mcp_servers({name: shape})
            if shape.get("url") is not None:
                check_base_url(shape["url"])
        except GearFifthError as error:
            item["refused"] = error.message[:1].lower() + error.message[1:]
            continue
        server.setdefault("args", [])
        server.setdefault("env", [])
        server.setdefault("timeout_ms", 30_000)
        item["server"] = server
    return result, warnings


def validate(config: dict) -> None:
    from gearfifth.providers.common import check_base_url

    for name, validator in _FEATURE_VALIDATORS.items():
        config[name] = validator(config.get(name, {}))
    if config["browser"]["server"] is not None and config["browser"]["server"] not in config.get(
        "mcp_servers", {}
    ):
        raise _invalid("browser.server must also be configured in mcp_servers")
    config["hooks"] = validate_hooks(config.get("hooks", {}))
    limits = config["limits"]
    for key, (low, high) in _LIMIT_RANGES.items():
        if type(limits[key]) is not int or not low <= limits[key] <= high:
            raise value_error(
                f"limits.{key}", limits[key], None, f"use a whole number from {low} to {high}"
            )
    if limits["command_timeout_ms"] > limits["max_command_timeout_ms"]:
        raise value_error(
            "limits.command_timeout_ms",
            limits["command_timeout_ms"],
            None,
            f"use at most limits.max_command_timeout_ms ({limits['max_command_timeout_ms']})",
        )
    if limits.get("compact_for") == "cost" and not limits.get("prices"):
        raise _invalid('limits.compact_for = "cost" needs [limits.prices]')
    enforcement = config["enforcement"]
    if not isinstance(enforcement, dict):
        raise _invalid("isolation must explicitly name host or os enforcement")
    _unknown(enforcement, {"kind", "backend", "fs", "network"}, "isolation.")
    host = enforcement == {"kind": "host"}
    isolated = (
        enforcement.get("kind") == "os"
        and enforcement.get("backend") == default_backend()
        and enforcement.get("backend") is not None
        and enforcement.get("fs") in {"read_only", "workspace_write"}
        and type(enforcement.get("network")) is bool
    )
    if not (host or isolated):
        raise GearFifthError(
            "isolation_unavailable",
            "OS isolation requires macOS Seatbelt or Linux bubblewrap with read_only or workspace_write; unsupported requests cannot fall back to host execution",
        )
    if "api_key_env" in config and not _ENV_NAME.fullmatch(config["api_key_env"]):
        raise _invalid("api_key_env must be an environment variable name, not a credential")
    config.setdefault("providers", {})
    finish_selection(config)
    credentials = PROVIDER_KEY_VARIABLES | credential_variables(config)
    listed = [name for name in config.get("shell", {}).get("pass_env", []) if name in credentials]
    if listed:
        raise _invalid(
            f"shell.pass_env cannot name {', '.join(listed)}: model provider credentials "
            "never reach commands, hooks or language servers"
        )
    _check_integration_variables(config, credentials)
    if config["model"].get("endpoint") is not None:
        check_base_url(config["model"]["endpoint"])


def _check_integration_variables(config: dict, credentials: set[str]) -> None:
    """MCP and language servers never receive a variable that holds a model credential."""
    for table in ("mcp_servers", "lsp_servers"):
        for name, server in config.get(table, {}).items():
            if not isinstance(server, dict):
                continue
            env = server.get("env") or []
            names = [
                *(env if isinstance(env, list) else env.keys() if isinstance(env, dict) else [])
            ]
            if server.get("bearer_token_env"):
                names.append(server["bearer_token_env"])
            listed = sorted({variable for variable in names if variable in credentials})
            if listed:
                raise _invalid(
                    f"{table}.{name} cannot use {', '.join(listed)}: that variable holds a "
                    "model provider credential; give the server its own variable"
                )


def check_user_config(text: str, path: Path) -> dict:
    """Validate user configuration text as ``load_config`` would, before it is saved.

    Returns the resulting settings; raises the same errors, naming ``path``.
    """
    if len(text.encode()) > 1024 * 1024:
        raise _invalid(f"{path} exceeds 1 MiB")
    patch = _parse_toml(text, path)
    config = default_config()
    _apply(config, patch, False, path)
    validate(config)
    return config


def load_config(
    workspace: Path,
    overrides: dict | None = None,
    trust_project: bool = False,
    *,
    home: Path | None = None,
) -> dict:
    """Built-ins < user config < trusted project config < explicit CLI overrides.

    The returned JSON dictionary contains model, mode, approval, enforcement,
    limits, denied_tools, mcp_servers, plus sources and warnings for presentation.
    Credential values are never read here.
    """
    try:
        root = Path(workspace).resolve(strict=True)
        user_path = Path(home or Path.home()) / ".gearfifth/config.toml"
        project_path = root / ".gearfifth/config.toml"
        config = default_config()
        sources, warnings = [], []
        user_file = _settings_file(user_path)
        if user_file is not None:
            _apply(config, _read_patch(user_file), False, user_file)
            sources.append(str(user_path))
        # The workspace is the home folder: its project file is the user file.
        same = user_path == project_path or (
            user_file is not None and _same(user_file, project_path)
        )
        if trust_project and not same:
            project_file = _settings_file(project_path)
            if project_file is not None:
                if not project_file.is_relative_to(root):
                    raise _invalid("Project config resolves outside the workspace")
                _apply(config, _read_patch(project_file), True, project_file)
                sources.append(str(project_file))
        elif not same and (os.path.lexists(project_path) or os.path.islink(project_path.parent)):
            # A file of only MCP servers is not ignored: project_servers reads it.
            if set(_project_patch(root) or {"": None}) - {"mcp_servers"}:
                warnings.append(
                    "Project configuration was ignored because this folder is not trusted"
                )
        _apply(
            config,
            {key: value for key, value in (overrides or {}).items() if value is not None},
            False,
            cli=True,
        )
        validate(config)
        config.update(sources=sources, warnings=warnings + config.get("warnings", []))
        return config
    except OSError as error:
        where = f"{error.filename}: " if error.filename else ""
        raise GearFifthError(
            "io", f"Cannot read the configuration: {where}{_os_reason(error)}"
        ) from error
