"""Prepared repository tools with stale-read checks and bounded external output."""

from __future__ import annotations

import asyncio
import copy
import difflib
import fnmatch
import itertools
import json
import math
from pathlib import Path

import regex

from .. import repomap
from ..command_lines import report_runner
from ..execution import Executor, environment, passed_variables
from ..execution.jobs import JobStore
from ..execution.logs import LogStore
from ..modes import MODES
from ..policy import PolicyState, fingerprint, prepared
from ..protocol import GearFifthError
from ..runner_reports import reported_counts
from . import documents, python_syntax, regex_cost
from . import filesystem as fs
from .search import Walker
from .specs import BUILTINS

DEFAULT_LIMITS = {
    "command_timeout_ms": 120000,
    "max_command_timeout_ms": 600000,
    "tool_output_max_bytes": 30 * 1024,
    "file_read_max_lines": 2000,
    "file_read_max_bytes": 256 * 1024,
}


def _size(count: int) -> str:
    """A file size as refusals give it: bytes, KiB or MiB."""
    if count < 1024:
        return f"{count} bytes"
    if count < 1024 * 1024:
        return f"{round(count / 1024)} KiB"
    return f"{count / (1024 * 1024):.1f} MiB"


def field(context, name, default=None):
    return (
        context.get(name, default) if isinstance(context, dict) else getattr(context, name, default)
    )


def success(identifier, output, **extra):
    return {
        "call_id": identifier,
        "status": "success",
        "output": output,
        "truncated": False,
        **extra,
    }


def failure(identifier, error):
    return {
        "call_id": identifier,
        "status": "failed",
        "output": error.message,
        "truncated": False,
        "error": error.to_dict(),
    }


def bound(result: dict, limit: int) -> dict:
    raw = result["output"].encode()
    if len(raw) > limit:
        marker = b"\n[output truncated]\n"
        available = max(0, limit - len(marker))
        result["output"] = (
            (
                raw[: (available + 1) // 2].decode("utf-8", errors="ignore")
                + marker.decode()
                + raw[len(raw) - available // 2 :].decode("utf-8", errors="ignore")
            )
            if limit >= len(marker)
            else ""
        )
        result["truncated"] = True
    return result


def text_lines(text: str) -> list[str]:
    """A file's lines as the file tools number them: each ends at a line feed, and a
    carriage return before it is dropped, as for a file over the whole-file limit
    (filesystem.TextLines) and in the approval diff. Other separators that
    str.splitlines knows, such as a form feed or U+2028, stay inside their line."""
    lines = text.split("\n")
    if lines[-1] == "":
        lines.pop()
    return [line.removesuffix("\r") for line in lines]


def compact_repeated_lines(text: str) -> str | None:
    if len(text.encode()) < 128 or "[gearfifth:" in text:
        return None
    output = "[gearfifth: identical consecutive lines are counted]\n"
    # split on newline alone preserves Unicode separators and CRLF byte for byte.
    parts = text.split("\n")
    lines = [line + "\n" for line in parts[:-1]]
    if parts[-1]:
        lines.append(parts[-1])
    for line, run in itertools.groupby(lines):
        count = sum(1 for _ in run)
        record = (
            "[gearfifth: exact line run; count includes every occurrence]\n"
            + json.dumps({"count": count, "line": line}, ensure_ascii=False, separators=(",", ":"))
            + "\n"
        )
        if (
            count > 1
            and any(char.isalnum() or ord(char) > 127 for char in line)
            and len(record.encode()) < len(line.encode()) * count
        ):
            output += record
        else:
            output += line * count
    return output if len(output.encode()) + 128 <= len(text.encode()) else None


def _bounds_message(name: str, kind: str, measured, rule: dict, optional: bool) -> str:
    """Name the violated bound, so a model can correct its own call."""
    keys = {"string": ("minLength", "maxLength"), "array": ("minItems", "maxItems")}
    lower, upper = keys.get(kind, ("minimum", "maximum"))
    limits = ", ".join(
        f"{word} {rule[key]}"
        for word, key in (("at least", lower), ("at most", upper))
        if key in rule
    )
    subject = {"string": f"{name} length", "array": f"{name} item count"}.get(kind, name)
    message = f"{subject} {measured} is outside its bounds ({limits})"
    if optional and "default" in rule:
        message += f"; omit {name} to use its default {rule['default']}"
    return message + ". The call did not run."


# Each message below names the exact problem and what is valid, so that a model
# can correct its own call; each stays one or two short sentences.
_KINDS = {
    "string": "a string",
    "integer": "an integer",
    "number": "a number",
    "boolean": "true or false",
    "array": "an array",
    "object": "an object",
    "null": "null",
}
_MAX_NAMES = 40


def _shown(name) -> str:
    text = name if isinstance(name, str) else str(name)
    return json.dumps(text[:64] + ("…" if len(text) > 64 else ""), ensure_ascii=False)


def _kind_of(value) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "true or false"
    if isinstance(value, int):
        return "an integer"
    if isinstance(value, float):
        return "a number" if math.isfinite(value) else "a number that is not finite"
    if isinstance(value, str):
        return "a string"
    return "an array" if isinstance(value, list) else "an object"


def _names(names: list[str]) -> str:
    listed = ", ".join(names[:_MAX_NAMES])
    return listed + (f" and {len(names) - _MAX_NAMES} more" if len(names) > _MAX_NAMES else "")


def _did_you_mean(name, known) -> str:
    from ..providers.registry import closest_name

    close = closest_name(name, known)
    return f" (did you mean {_shown(close)}?)" if close else ""


def unknown_tool_message(name, available: list[str]) -> str:
    """Name the unknown tool, the closest offered one and the tools offered."""
    names = sorted(set(available))
    text = f"Unknown tool {_shown(name)}" + _did_you_mean(name, names)
    return text + (f". Available tools: {_names(names)}" if names else ". No tools are available")


def _no_constant(name: str):
    raise ValueError(f"{name} is not a JSON value")


def _not_an_object(arguments) -> str:
    """Why arguments that are not an object were refused. Providers pass argument
    text that is not valid JSON on as text, so a string is usually that text."""
    send = ". Send the arguments as one JSON object"
    if isinstance(arguments, str):
        try:
            value = json.loads(arguments, parse_constant=_no_constant)
        except json.JSONDecodeError as error:
            near = json.dumps(
                arguments[max(0, error.pos - 20) : error.pos + 20], ensure_ascii=False
            )
            return (
                f"Arguments are not valid JSON: {error.msg} at line {error.lineno} column "
                f"{error.colno}, near {near}{send}"
            )
        except ValueError as error:
            return f"Arguments are not valid JSON: {error}{send}"
        except RecursionError:
            return "Arguments are nested too deeply" + send
        if isinstance(value, (dict, list)):
            # Valid JSON passed on as text: the providers do that only past the depth limit.
            return "Arguments are nested too deeply" + send
    return f"Arguments must be one JSON object, not {_kind_of(arguments)}"


def _expected_kind(kind) -> str:
    if isinstance(kind, str):
        return _KINDS.get(kind, kind)
    if isinstance(kind, list):
        return " or ".join(_KINDS.get(item, str(item)) for item in kind)
    return str(kind)


def _fields_message(name, schema: dict, extra: list, missing: list) -> str:
    properties = list(schema["properties"])
    parts = []
    if extra:
        word = "argument" if len(extra) == 1 else "arguments"
        shown = ", ".join(_shown(key) + _did_you_mean(key, properties) for key in extra[:8])
        parts.append(f"Unknown {word} {shown}")
    if missing:
        word = "argument" if len(missing) == 1 else "arguments"
        shown = ", ".join(_shown(key) for key in missing)
        parts.append(("m" if parts else "M") + f"issing required {word} {shown}")
    required = set(schema.get("required", []))
    expected = _names([key + (" (required)" if key in required else "") for key in properties])
    expected = f"Arguments for {name}: {expected}" if expected else f"{name} takes no arguments"
    return " and ".join(parts) + ". " + expected


def validate_arguments(call: dict, spec: dict) -> dict:
    """Validate declared top-level fields; each tool checks its domain details."""
    arguments = call.get("arguments")
    if not isinstance(arguments, dict):
        raise GearFifthError("invalid_arguments", _not_an_object(arguments))
    schema = spec["input_schema"]
    extra = [name for name in arguments if name not in schema["properties"]]
    missing = [name for name in schema.get("required", []) if name not in arguments]
    if extra or missing:
        tool = spec.get("name") or call.get("name") or "this tool"
        raise GearFifthError("invalid_arguments", _fields_message(tool, schema, extra, missing))
    for name, value in arguments.items():
        rule = schema["properties"][name]
        if value is None and name not in schema.get("required", []):
            continue
        kind = rule.get("type")
        valid = (
            kind is None
            or kind == "string"
            and isinstance(value, str)
            or kind == "integer"
            and type(value) is int
            or kind == "number"
            and (type(value) is int or type(value) is float and math.isfinite(value))
            or kind == "null"
            and value is None
            or kind == "boolean"
            and type(value) is bool
            or kind == "array"
            and isinstance(value, list)
            or kind == "object"
            and isinstance(value, dict)
        )
        if not valid:
            raise GearFifthError(
                "invalid_arguments",
                f"Argument {_shown(name)} must be {_expected_kind(kind)}, not {_kind_of(value)}",
            )
        if kind in {"integer", "number"}:
            measured, lower, upper = value, "minimum", "maximum"
        elif kind == "string":
            measured, lower, upper = len(value), "minLength", "maxLength"
        elif kind == "array":
            measured, lower, upper = len(value), "minItems", "maxItems"
        else:
            measured, lower, upper = None, None, None
        if measured is not None:
            try:
                bounded = (lower not in rule or measured >= rule[lower]) and (
                    upper not in rule or measured <= rule[upper]
                )
            except TypeError:
                bounded = False
            if not bounded:
                optional = name not in schema.get("required", [])
                raise GearFifthError(
                    "invalid_arguments", _bounds_message(name, kind, measured, rule, optional)
                )
        if "enum" in rule and value not in rule["enum"]:
            allowed = ", ".join(
                json.dumps(item, ensure_ascii=False, default=str) for item in rule["enum"][:16]
            )
            raise GearFifthError(
                "invalid_arguments", f"Argument {_shown(name)} must be one of {allowed}"
            )
        if isinstance(value, str) and "\0" in value:
            raise GearFifthError("invalid_arguments", "Arguments must not contain NUL")
    if _too_deep(arguments, MAX_ARGUMENT_DEPTH):
        # Copying, fingerprinting and journaling nest as deep as the value does.
        raise GearFifthError(
            "invalid_arguments",
            f"Arguments are nested more than {MAX_ARGUMENT_DEPTH} levels deep. The call did not run.",
        )
    return copy.deepcopy(arguments)


# Tool arguments nest at most this deep; no tool's schema comes close.
MAX_ARGUMENT_DEPTH = 64


def _too_deep(value, limit: int) -> bool:
    """Whether lists and objects in value nest deeper than limit, found without recursion."""
    pending = [(value, 1)]
    while pending:
        item, depth = pending.pop()
        if isinstance(item, (dict, list, tuple)):
            if depth > limit:
                return True
            children = item.values() if isinstance(item, dict) else item
            pending.extend((child, depth + 1) for child in children)
    return False


async def checked_executor(workspace: Path, enforcement: dict) -> Executor:
    """An executor for ``enforcement`` in ``workspace`` that passed its self-check.

    The caller uses or closes it. Raises isolation_unavailable when this computer
    cannot provide that isolation. Switching to Sandbox mode and resuming a session
    that was in it both check isolation this way.
    """
    try:
        candidate = Executor(workspace, enforcement)
    except OSError as error:
        raise GearFifthError(
            "isolation_unavailable", f"the sandbox cannot be prepared: {error}"
        ) from error
    try:
        await candidate.probe()
    except GearFifthError as error:
        candidate.close()
        if error.code != "io":
            raise
        # The sandbox program itself did not start.
        raise GearFifthError("isolation_unavailable", error.message) from error
    except BaseException:
        candidate.close()
        raise
    return candidate


class ToolRegistry:
    def __init__(self, workspace: Path | str, config: dict | None = None):
        self.workspace = Path(workspace).resolve(strict=True)
        self.config = config or {}
        self.cwd = Path(field(self.config, "cwd", self.workspace)).resolve(strict=True)
        if not self.cwd.is_relative_to(self.workspace):
            raise GearFifthError(
                "path_outside_workspace", "Working directory must be inside workspace"
            )
        self.limits = {**DEFAULT_LIMITS, **field(self.config, "limits", {})}
        self.reads: dict[str, str] = {}
        enforcement = field(self.config, "enforcement", {"kind": "host"})
        self.executor = Executor(self.workspace, enforcement)
        self._reader: Executor | None = None  # read-only commands, created on first use
        self.policy = PolicyState(
            self.workspace,
            field(self.config, "mode", "plan"),
            field(self.config, "approval", "always"),
            enforcement,
            command_rules=field(self.config, "command_rules", {}),
            deny_unapproved=field(self.config, "deny_unapproved", False),
        )
        self.policy.denied_tools = set(field(self.config, "denied_tools", []))
        self.pass_env = passed_variables(self.config)
        home = Path(field(self.config, "home", Path.home()))
        self.logs = LogStore(home, self.workspace)
        # The text of PDF, Word and other documents that read and grep open.
        self.document_text = documents.TextCache(home)
        self.jobs = JobStore(home, self.workspace)
        self.integrations = {}
        self._discovery = None
        self.allowed_tools = None
        self._owns_executor = True
        from .docs import DocsTool
        from .memory import MemoryTool
        from .web import WebFetchTool

        self.register(MemoryTool(home, self.workspace))
        self.register(WebFetchTool(self.workspace, enforcement))
        # Offered in docs mode only, once the workspace has a docs index.
        self.register(DocsTool(home, self.workspace))

    async def probe(self) -> None:
        await self.executor.probe()

    async def close(self) -> None:
        self.document_text.close()  # a document read that a grep left going
        if self._owns_executor:
            self.executor.close()
            if self._reader is not None:
                self._reader.close()

    async def check_isolation(self, enforcement: dict) -> Executor:
        """Build and self-check other isolation without using it yet.

        Pass the result to use_isolation, or close it. Raises isolation_unavailable
        when this computer cannot provide that isolation; nothing changes then.
        """
        return await checked_executor(self.workspace, enforcement)

    def use_isolation(self, approval: str, candidate: Executor | None = None) -> None:
        """Apply a switch between Ask, Auto and Sandbox to the commands prepared from now on.

        ``candidate`` comes from check_isolation, or is None when the isolation
        stays. Running background jobs keep theirs; see Executor.adopt. A revision
        change drops remembered answers and open questions, as a mode change does.
        """
        if candidate is not None:
            self.executor.adopt(candidate)
            if self._reader is not None:
                self._reader.close()
                self._reader = None
            self.policy.enforcement = copy.deepcopy(self.executor.enforcement)
            web = self.integrations.get("web_fetch")
            if web is not None:
                web.enforcement = copy.deepcopy(self.executor.enforcement)
        self.policy.set_approval(approval)

    def read_only(self, action: dict) -> dict | None:
        """Prepare a shell action to run with read-only file access, when OS isolation exists."""
        enforcement = self.executor.enforcement
        if action["call"]["name"] != "shell" or enforcement.get("kind") != "os":
            return None
        if self._reader is None:
            self._reader = Executor(self.workspace, {**enforcement, "fs": "read_only"})
        command = self._reader.prepare_command(
            {
                "program": "/bin/sh",
                "args": ["-c", action["call"]["arguments"]["command"]],
                "cwd": action["cwd"],
                "env": environment(self.pass_env),
            }
        )
        execution = {**action["exec"], "command": command, "enforcement": self._reader.enforcement}
        explored = {**action, "exec": execution, "read_only": True}
        explored["fingerprint"] = fingerprint(explored)
        return explored

    @staticmethod
    def model_text(call: dict, output: str) -> str | None:
        return compact_repeated_lines(output) if call["name"] == "shell" else None

    def fork_read_only(self):
        """A helper observes its own files; it cannot grant the parent edit authority."""
        child = copy.copy(self)
        child.reads = {}
        child.integrations = {}
        child._discovery = None
        child.allowed_tools = {"read", "list", "glob", "grep", "map"}
        child._owns_executor = False
        child.policy = PolicyState(self.workspace, "plan", "always", self.executor.enforcement)
        child.policy.denied_tools = set(self.policy.denied_tools)
        return child

    def register(self, tool) -> None:
        name = tool.spec()["name"]
        if name in BUILTINS or name in self.integrations:
            raise GearFifthError("invalid_arguments", "Duplicate tool name")
        if getattr(tool, "defer_loading", False) and self._discovery is None:
            from .discovery import ToolDiscovery

            if name == "tool_search" or "tool_search" in self.integrations:
                raise GearFifthError("invalid_arguments", "tool_search is reserved for discovery")
            self._discovery = ToolDiscovery(self)
            self.integrations["tool_search"] = self._discovery
        self.integrations[name] = tool

    def begin_task(self) -> None:
        if self._discovery is not None:
            self._discovery.reset()

    def spec(self, name: str) -> dict:
        if self.allowed_tools is not None and name not in self.allowed_tools:
            raise GearFifthError("mode_forbidden", "Tool is outside this subagent's allowed tools")
        if name in self.integrations:
            return self.integrations[name].spec()
        if name not in BUILTINS:
            raise GearFifthError("unknown_tool", "Unknown tool")
        result = copy.deepcopy(BUILTINS[name])
        if name in {"shell", "background"}:
            result["input_schema"]["properties"]["timeout_ms"].update(
                maximum=self.limits["max_command_timeout_ms"],
                default=self.limits["command_timeout_ms"],
            )
        return result

    def definitions(self, mode: str) -> list[dict]:
        def allowed(name: str) -> bool:
            return self.allowed_tools is None or name in self.allowed_tools

        specs = []
        for name in sorted([*BUILTINS, *self.integrations]):
            if not allowed(name):
                continue
            # Log and job tools come with the tools that create logs and jobs, not with the
            # first log or job: a tool list that changes mid-task invalidates the cached request.
            if name == "output" and not allowed("shell"):
                continue
            if name in {"jobs", "job_stop"} and not allowed("background"):
                continue
            if name in self.integrations and (
                not self._supports_mode(self.integrations[name], mode)
                or not getattr(self.integrations[name], "available", lambda: True)()
                or getattr(self.integrations[name], "defer_loading", False)
                and name not in self._discovery.loaded
            ):
                continue
            spec = self.spec(name)
            effects = spec["effects"]
            # What the mode may call comes from its row in the mode table.
            rules = MODES.get(mode)
            if rules is not None and (
                rules.tools is not None
                and name not in rules.tools
                or rules.read_only
                and any(effect != "read" for effect in effects)
                or not rules.background
                and "background" in effects
                or not rules.external
                and "external" in effects
            ):
                continue
            if name == "read":
                properties = spec["input_schema"]["properties"]
                # start_line shares the built-in integer rule, but only the page size is capped.
                properties["max_lines"] = {
                    **properties["max_lines"],
                    "maximum": self.limits["file_read_max_lines"],
                }
            specs.append(spec)
        return specs

    specs = definitions

    @staticmethod
    def _supports_mode(tool, mode: str) -> bool:
        modes = getattr(tool, "modes", None)
        return modes is None or mode in modes

    def restore(self, events) -> None:
        # Only direct parent outcomes establish read-before-edit authority.
        # Child evidence and dictionaries inside tool arguments are not parent reads.
        for event in events:
            kind = event.get("kind", event)
            if kind.get("type") not in {"tool_finished", "tool_completed"}:
                continue
            result = kind["result"]
            if result.get("status") == "success":
                for observation in result.get("observed", []):
                    self.reads[observation["path"]] = observation["sha256"]

    def tdd_lease(self):
        return self.jobs.mode_lease(True)

    def checkpoint_read(self, path: str | Path) -> bytes | None:
        target = fs.resolve(self.workspace, self.cwd, str(path), True)
        try:
            return fs.read(target, self.limits["file_read_max_bytes"]) if target.exists() else None
        except fs.FileTooLarge:
            raise self._grew(target) from None
        except OSError as error:
            # Such as a file made unreadable after the question: the action does not run.
            raise GearFifthError(
                "io", f"Cannot save the file's current content before changing it: {error}"
            ) from error

    def checkpoint_restore(
        self, path: str | Path, contents: bytes | None, expected_sha256: str | None
    ) -> None:
        target = fs.resolve(self.workspace, self.cwd, str(path), True)
        condition = (
            {"kind": "unchanged", "sha256": expected_sha256}
            if expected_sha256 is not None
            else {"kind": "must_not_exist"}
        )
        fs.write_atomic(target, contents, condition, self.limits["file_read_max_bytes"])

    async def prepare(self, call: dict, context=None) -> dict:
        try:
            if call.get("name") in self.integrations:
                tool = self.integrations[call["name"]]
                self.spec(call["name"])
                mode = field(context, "mode", self.policy.mode)
                if not self._supports_mode(tool, mode):
                    raise GearFifthError(
                        "mode_forbidden", f"Tool {call['name']} is unavailable in {mode}"
                    )
                return await tool.prepare(call, context)
            arguments = call.get("arguments")
            if (
                call.get("name") == "grep"
                and isinstance(arguments, dict)
                and arguments.get("literal") is False
                and isinstance(arguments.get("pattern"), str)
                and len(arguments["pattern"].encode("utf-8", "surrogatepass")) <= 4096
            ):
                # The trial compile waits on another process; keep the event loop free.
                await asyncio.to_thread(regex_cost.check, arguments["pattern"])
            return self._prepare(call, context)
        except GearFifthError:
            raise
        except (OSError, UnicodeError, ValueError, TypeError) as error:
            raise GearFifthError("invalid_arguments", str(error)) from error
        except Exception as error:
            # Any other failure fails this one call, never the session; nothing ran.
            raise GearFifthError(
                "internal", f"Preparing the call failed: {type(error).__name__}: {error}"
            ) from error

    def _prepare(self, call: dict, context=None) -> dict:
        name = call.get("name")
        spec = self.spec(name)
        args = validate_arguments(call, spec)
        cwd = Path(field(context, "cwd", self.cwd))
        targets, execution, bindings = [], None, None
        if name in {"shell", "background"}:
            command = args["command"]
            if not command.strip() or len(command.encode()) > 128 * 1024:
                raise GearFifthError(
                    "invalid_arguments", "Command must be nonempty and at most 128 KiB"
                )
            hint = "Omit cwd for the current directory, or choose an existing relative directory inside the workspace."
            try:
                cwd = fs.resolve(self.workspace, cwd, args.get("cwd") or ".")
            except GearFifthError as error:
                raise GearFifthError(error.code, f"Invalid cwd: {error.message}. {hint}") from error
            if not cwd.is_dir():
                raise GearFifthError("invalid_arguments", f"cwd must be a directory. {hint}")
            timeout = args.get("timeout_ms") or self.limits["command_timeout_ms"]
            if not 1 <= timeout <= self.limits["max_command_timeout_ms"]:
                raise GearFifthError(
                    "invalid_arguments",
                    f"timeout_ms {timeout} is outside 1..={self.limits['max_command_timeout_ms']}; retry with a value in that range, or omit timeout_ms to use {self.limits['command_timeout_ms']} ms. The command did not run.",
                )
            args.update(cwd=str(cwd), timeout_ms=timeout)
            command_spec = self.executor.prepare_command(
                {
                    "program": "/bin/sh",
                    "args": ["-c", command],
                    "cwd": str(cwd),
                    "env": environment(self.pass_env),
                }
            )
            execution = {
                "command": command_spec,
                "enforcement": self.executor.enforcement,
                "limits": {
                    "timeout_ms": timeout,
                    "max_output_bytes": self.limits["tool_output_max_bytes"],
                },
            }
            summary = (
                "Background · continues after you leave · stop with /jobs\n"
                if name == "background"
                else ""
            ) + f"Run: {command}"
        elif name in {"output", "jobs", "job_stop"}:
            if args.get("query") is not None and (
                not args["query"] or len(args["query"].encode()) > 256
            ):
                raise GearFifthError("invalid_arguments", "Output query must contain 1–256 bytes")
            if (
                name == "jobs"
                and not args.get("id")
                and any(args.get(key) for key in ("offset", "stream", "query"))
            ):
                raise GearFifthError("invalid_arguments", "Output options require a job id")
            if name == "output":
                if args["id"].startswith("ext-"):
                    from .. import sdk_output

                    if not sdk_output.ID.fullmatch(args["id"]):
                        raise sdk_output.unavailable()
                else:
                    self.logs.get(args["id"])
            elif args.get("id"):
                job = self.jobs.get(args["id"])
                if name == "job_stop":
                    # Where the job runs, so that policy can tell a job outside the sandbox.
                    bindings = {"job_enforcement": job.get("enforcement")}
            summary = (
                "Recall saved command output"
                if name == "output"
                else "Inspect background jobs"
                if name == "jobs"
                else "Stop background command"
            )
            if name == "output" and args["id"].startswith("ext-"):
                summary = "Recall saved extension output"
            cwd = self.workspace
        else:
            path = fs.resolve(self.workspace, cwd, args.get("path", "."), name == "write")
            args["path"] = str(path)
            access, condition = "read", {"kind": "none"}
            summary = f"{name.title()} {path.relative_to(self.workspace)}"
            if name == "read":
                args.setdefault("start_line", 1)
                args.setdefault("max_lines", None)
                max_lines = args["max_lines"]
                if args["start_line"] < 1 or (max_lines is not None and max_lines < 1):
                    raise GearFifthError("invalid_arguments", "Invalid line range")
                limit = self.limits["file_read_max_lines"]
                if max_lines is not None and max_lines > limit:
                    raise GearFifthError(
                        "invalid_arguments",
                        f"max_lines exceeds this workspace's limit of {limit} lines. "
                        f"Use 1 through {limit}.",
                    )
            elif name in {"list", "glob", "grep"}:
                if name == "list" and not path.is_dir():
                    raise GearFifthError("invalid_arguments", "list requires a directory")
                args.setdefault("max_results", None)
                if args["max_results"] is not None and not 1 <= args["max_results"] <= 500:
                    raise GearFifthError(
                        "invalid_arguments", "max_results must be between 1 and 500"
                    )
                if name != "list":
                    args.setdefault("literal", True)
                    if len(args["pattern"].encode()) > 4096:
                        raise GearFifthError("invalid_arguments", "Search pattern is too long")
                    if name == "grep" and not args["literal"]:
                        # Tried in a separate process first: see regex_cost.
                        refused = regex_cost.check(args["pattern"])
                        if refused is not None:
                            raise GearFifthError("invalid_arguments", refused)
                        try:
                            regex.compile(args["pattern"])
                        except (regex.error, RecursionError) as error:
                            raise GearFifthError(
                                "invalid_arguments",
                                "Invalid regular expression"
                                + (
                                    ": groups nest too deeply"
                                    if isinstance(error, RecursionError)
                                    else ""
                                ),
                            ) from error
            elif name == "map":
                if not path.is_dir():
                    raise GearFifthError("invalid_arguments", "map requires a directory")
                args.setdefault("focus", [])
                if isinstance(args["focus"], str):
                    args["focus"] = [args["focus"]]
                if (
                    not isinstance(args["focus"], list)
                    or len(args["focus"]) > 16
                    or any(
                        not isinstance(value, str) or len(value.encode()) > 256
                        for value in args["focus"]
                    )
                ):
                    raise GearFifthError(
                        "invalid_arguments", "focus accepts at most 16 strings of at most 256 bytes"
                    )
                args.setdefault("max_tokens", None)
                if args["max_tokens"] is not None and not 128 <= args["max_tokens"] <= 4096:
                    raise GearFifthError(
                        "invalid_arguments", "max_tokens must be between 128 and 4096"
                    )
            elif name in {"write", "edit"}:
                exists = path.exists()
                if exists:
                    # read gives a document's text, not its bytes: it is never edited as text.
                    documents.refuse_edit(path, path.relative_to(self.workspace).as_posix())
                try:
                    current = fs.read(path, self.limits["file_read_max_bytes"]) if exists else None
                except fs.FileTooLarge:
                    raise self._too_large(name, path) from None
                if current is not None:
                    observed = self.reads.get(str(path))
                    if observed is None or observed != fs.sha256(current):
                        raise self._unread(name, path, observed is None)
                    access, condition = "modify", {"kind": "unchanged", "sha256": observed}
                else:
                    access, condition = "create", {"kind": "must_not_exist"}
                before = current.decode("utf-8") if current is not None else ""
                after = args["content"] if name == "write" else self._replace(before, args)
                if len(after.encode()) > self.limits["file_read_max_bytes"]:
                    raise self._too_large(name, path, len(after.encode()))
                # Lines end at "\n" only, as in git and diff -u. A last line without
                # one is marked as diff -u marks it, so the removed and the added
                # line are never shown joined into one.
                delta = "".join(
                    line if line.endswith("\n") else line + "\n\\ No newline at end of file\n"
                    for line in difflib.unified_diff(
                        regex.findall(r"[^\n]*\n|[^\n]+", before),
                        regex.findall(r"[^\n]*\n|[^\n]+", after),
                        fromfile=str(path.relative_to(self.workspace)),
                        tofile=str(path.relative_to(self.workspace)),
                    )
                )
                summary += (
                    "\n"
                    + delta[:1500]
                    + (
                        "\n[preview shortened; full change is in action arguments]"
                        if len(delta) > 1500
                        else ""
                    )
                )
            targets = [{"path": str(path), "access": access, "precondition": condition}]
        return prepared(
            {"id": call["id"], "name": name, "arguments": args},
            spec["effects"],
            cwd,
            targets,
            execution,
            summary,
            bindings=bindings,
        )

    def _unread(self, name: str, path: Path, never: bool) -> GearFifthError:
        """Why write or edit refuses an existing file the model has not read as it is now."""
        shown = path.relative_to(self.workspace).as_posix()
        if not never:
            text = (
                f"{shown} has changed since it was last read; read it again before you change it."
            )
        elif name == "write":
            text = (
                f"{shown} already exists, and it has not been read in this session. Read it "
                "first if you mean to change it; to create a new file, write it under another "
                "file name."
            )
        else:
            text = f"{shown} has not been read in this session; read it before you edit it."
        return GearFifthError("stale_read", text)

    def _changed_since_proposed(self, path: Path, created: bool = False) -> GearFifthError:
        """Why a write or edit that was proposed is not made: the file changed, or was
        created, since."""
        shown = path.relative_to(self.workspace).as_posix()
        if created:
            text = "was created after this change was proposed, so nothing was changed; read it"
        else:
            text = "changed after this change was proposed, so nothing was changed; read it again"
        return GearFifthError("stale_read", f"{shown} {text} before you change it.")

    def _grew(self, path: Path) -> GearFifthError:
        """Why a write or edit that was proposed is not made: the file grew past the
        whole-file limit since, as the undo copy or the last check before the write found."""
        shown = path.relative_to(self.workspace).as_posix()
        limit = _size(self.limits["file_read_max_bytes"])
        try:
            size = f"grew to {_size(path.stat().st_size)}"
        except OSError:
            size = "grew"
        return GearFifthError(
            "invalid_arguments",
            f"{shown} {size} after this change was proposed, more than the {limit} Gear Fifth "
            f"changes in one file\nNothing was changed. write and edit cannot change a file "
            f"larger than {limit}, so this call would fail the same way again: do not repeat "
            "it. If the change can go into a new file, write it under another file name; "
            f"otherwise ask the user how they want {shown} changed.",
        )

    def _too_large(self, name: str, path: Path, new: int | None = None) -> GearFifthError:
        """Why write or edit refuses a file over the whole-file limit: the file at
        ``path``, or its ``new`` content of that many bytes. The first line is the
        person's; the rest tells the model what to do instead."""
        shown = path.relative_to(self.workspace).as_posix()
        limit = _size(self.limits["file_read_max_bytes"])
        if new is not None:
            if name == "write":
                first = f"The new content for {shown} ({_size(new)}) is more than"
                instead = f"Split the content into files of at most {limit} each."
            else:
                first = f"After this edit {shown} would be {_size(new)}, more than"
                instead = (
                    f"Keep the file within {limit}, for example by putting the new part "
                    "in another file."
                )
            return GearFifthError(
                "invalid_arguments",
                f"{first} the {limit} Gear Fifth writes to one file\nNothing was changed, "
                f"and this call would fail the same way again: do not repeat it. {instead}",
            )
        size = _size(path.stat().st_size)
        if name == "write":
            first = f"{shown} already exists ({size}) and is too large for Gear Fifth to replace"
            instead = (
                "If the task is to create something new, write it under another file name. "
                f"If replacing the existing {shown} may really be what the user wants, ask "
                "them first."
            )
        else:
            first = f"{shown} ({size}) is too large for Gear Fifth to edit"
            instead = (
                "read can still show the file as a line range. If the change can go into a "
                "new file, write it under another file name; otherwise ask the user how they "
                f"want {shown} changed."
            )
        return GearFifthError(
            "invalid_arguments",
            f"{first}\nNothing was changed. write and edit cannot change a file larger than "
            f"{limit}, so this call would fail the same way again: do not repeat it. {instead}",
        )

    def _replace(self, text: str, args: dict) -> str:
        # The same text, old, new and setting give the same result at preparation
        # and at execution, so the approved diff is the change that is written.
        if "at_line" in args and args["at_line"] is None:
            raise GearFifthError("invalid_arguments", "at_line must be a positive integer.")
        tolerant = field(self.config, "tolerant_edits", {}).get("enabled", True)
        return fs.replace_once(
            text, args["old"], args["new"], tolerant=tolerant, at_line=args.get("at_line")
        )

    async def execute(self, action: dict, context=None) -> dict:
        identifier = action.get("call", action).get("id", "unknown")
        try:
            if "call" not in action:
                action = await self.prepare(action, context)
            mode = field(context, "mode", self.policy.mode)
            self.policy.mode = mode
            rule = self.policy.check(action, self.spec(action["call"]["name"]))
            if action["effects"] != ["read"] and (self.policy.approval != "auto" or rule == "ask"):
                if (
                    not field(context, "approved", False)
                    or field(
                        context,
                        "approval_fingerprint",
                        None if rule == "ask" else action["fingerprint"],
                    )
                    != action["fingerprint"]
                ):
                    raise GearFifthError(
                        "approval_rejected", "An exact prepared action requires user approval"
                    )
            cancel = field(context, "cancel")
            if cancel and cancel.is_set():
                raise GearFifthError("cancelled", "Cancelled before tool execution")
            name = action["call"]["name"]
            if name in self.integrations:
                return await self.integrations[name].execute(action, context)
            verified = self._prepare(action["call"], context)
            if action.get("read_only"):
                verified = self.read_only(verified) or verified
            if verified["fingerprint"] != action["fingerprint"]:
                raise GearFifthError(
                    "stale_read",
                    "What this call acts on changed after it was proposed, so it did not run; "
                    "make the call again.",
                )
            if name in {"shell", "background"}:
                result = await self._command(action, context)
            elif name in {"output", "jobs", "job_stop"}:
                result = self._recall(action, context)
            else:
                result = await asyncio.to_thread(self._file, action, cancel, mode)
            if result["status"] == "success":
                for item in result.get("observed", []):
                    self.reads[item["path"]] = item["sha256"]
            return bound(result, self.limits["tool_output_max_bytes"])
        except GearFifthError as error:
            return failure(identifier, error)
        except (OSError, UnicodeError, ValueError, TypeError, KeyError, TimeoutError) as error:
            return failure(identifier, GearFifthError("io", str(error)))

    def _file(self, action: dict, cancel, mode: str) -> dict:
        name, args = action["call"]["name"], action["call"]["arguments"]
        target = action["targets"][0]
        path = Path(target["path"])
        if fs.resolve(self.workspace, Path(action["cwd"]), str(path), True) != path:
            raise GearFifthError(
                "stale_read",
                f"{path.relative_to(self.workspace).as_posix()} leads to another place than "
                "when this call was proposed (a folder or link on its path changed), so "
                "nothing was done.",
            )
        result = success(action["call"]["id"], "")
        if name == "read":
            # A PDF, Word or other document: its text through the reader process.
            opened = documents.read(
                self.workspace, path, args, self.limits, result, self.document_text, cancel
            )
            if opened is not None:
                return opened
        if name in {"read", "edit", "write"}:
            try:
                content = (
                    fs.read(path, self.limits["file_read_max_bytes"]) if name != "write" else None
                )
            except fs.FileTooLarge:
                if name != "read":
                    raise self._too_large(name, path) from None
                return self._read_range(path, args, result, cancel)
            if name == "read":
                text = content.decode("utf-8")
                lines = text_lines(text)
                start, count = (
                    args["start_line"],
                    args.get("max_lines") or min(200, self.limits["file_read_max_lines"]),
                )
                result["output"] = f"{path.relative_to(self.workspace)} ({len(lines)} lines)\n"
                budget = max(0, self.limits["tool_output_max_bytes"] - 100)
                next_line = start
                for index in range(start - 1, min(len(lines), start - 1 + count)):
                    line = f"{index + 1}: {lines[index]}\n"
                    if len((result["output"] + line).encode()) > budget:
                        if next_line == start:
                            remaining = max(0, budget - len(result["output"].encode()))
                            result["output"] += (
                                line.encode()[:remaining].decode("utf-8", errors="ignore")
                                + "\n[line shortened]\n"
                            )
                            next_line = index + 2
                        result["truncated"] = True
                        break
                    result["output"] += line
                    next_line = index + 2
                declaration = repomap.enclosing(str(path), text, start) if start > 1 else None
                if declaration is not None and declaration.line < start:
                    hint = f"[earlier declaration; heuristic context]\n{declaration.line}: {declaration.signature}\n"
                    if len((result["output"] + hint).encode()) <= budget:
                        header, separator, body = result["output"].partition("\n")
                        result["output"] = header + separator + hint + body
                if next_line <= len(lines):
                    result["output"] += (
                        f"[continue at start_line={next_line}; {len(lines)} lines total]"
                    )
                    result["truncated"] = True
                elif start > len(lines):
                    result["output"] += "[start_line is beyond end of file]"
                result["observed"] = [{"path": str(path), "sha256": fs.sha256(content)}]
            else:
                if name == "edit" and fs.sha256(content) != target["precondition"].get("sha256"):
                    raise self._changed_since_proposed(path)
                text = args["content"] if name == "write" else self._replace(content.decode(), args)
                data = text.encode()
                if cancel and cancel.is_set():
                    raise GearFifthError("cancelled", "Cancelled before file change")
                try:
                    fs.write_atomic(
                        path,
                        data,
                        target["precondition"],
                        self.limits["file_read_max_bytes"],
                    )
                except fs.FileTooLarge:
                    raise self._grew(path) from None
                except fs.ChangedSinceProposed as error:
                    raise self._changed_since_proposed(path, error.created) from None
                result.update(
                    output=f"Updated {path.relative_to(self.workspace)}",
                    changed_paths=[str(path)],
                    observed=[{"path": str(path), "sha256": fs.sha256(data)}],
                )
                if (
                    mode == "build"
                    and target["precondition"]["kind"] == "must_not_exist"
                    and path.suffix == ".py"
                ):
                    result["output"] += python_syntax.note(data)
            return result
        return self._search(action, cancel)

    def _read_range(self, path: Path, args: dict, result: dict, cancel) -> dict:
        """Stream a line range of a file over the whole-file limit.

        Output matches a small file's read except the header and the last line,
        which cannot give a total before the end is reached. Nothing is recorded
        as observed, because only part of the file was read; such a file cannot
        be edited anyway.
        """
        start = args["start_line"]
        count = args.get("max_lines") or min(200, self.limits["file_read_max_lines"])
        limit = self.limits["file_read_max_bytes"]
        result["output"] = (
            f"{path.relative_to(self.workspace)} (over the {limit}-byte whole-file limit; "
            "reading a line range)\n"
        )
        budget = max(0, self.limits["tool_output_max_bytes"] - 100)
        lines = fs.TextLines(path, fs.MAX_SCAN_BYTES, first=start, cancel=cancel)
        next_line, more = start, False
        for number, text in lines:
            if number >= start + count:
                more = True
                break
            line = f"{number}: {text}\n"
            if len((result["output"] + line).encode()) > budget:
                if next_line == start:
                    remaining = max(0, budget - len(result["output"].encode()))
                    result["output"] += (
                        line.encode()[:remaining].decode("utf-8", errors="ignore")
                        + "\n[line shortened]\n"
                    )
                    next_line = number + 1
                more = True
                break
            result["output"] += line
            next_line = number + 1
        if more:
            result["output"] += f"[continue at start_line={next_line}]"
            result["truncated"] = True
        elif not lines.complete:
            result["output"] += (
                f"[stopped after the first {fs.MAX_SCAN_BYTES >> 20} MiB; lines past that "
                "cannot be read with this tool]"
            )
            result["truncated"] = True
        elif start > lines.lines:
            result["output"] += f"[start_line is beyond end of file; {lines.lines} lines total]"
        return result

    def _search(self, action: dict, cancel) -> dict:
        name, args = action["call"]["name"], action["call"]["arguments"]
        path = Path(args["path"])
        walker = Walker(self.workspace, cancel)
        lines, files, used, attempted = [], [], 0, 0
        maximum = args.get("max_results") or 100
        matcher = (
            regex.compile(args["pattern"])
            if name == "grep" and not args.get("literal", True)
            else None
        )
        limited = False
        large_budget = fs.MAX_SCAN_BYTES  # shared by every file over the whole-file limit
        # Documents (PDF, Word…) grep searches through their extracted text.
        opener = None
        for found, directory in walker.walk(path, 1 if name == "list" else 64):
            relative = found.relative_to(self.workspace).as_posix()
            # A name with a line break is quoted, so it cannot read as further lines.
            shown = repomap.shown_path(relative)
            if name == "list":
                lines.append(shown + ("/" if directory else documents.label(found.name)))
            elif not directory and name == "glob":
                subpath = found.relative_to(path).as_posix() if path.is_dir() else found.name
                if (
                    fnmatch.fnmatchcase(subpath, args["pattern"])
                    or args["pattern"].startswith("**/")
                    and fnmatch.fnmatchcase(subpath, args["pattern"][3:])
                ):
                    lines.append(shown + documents.label(found.name))
            elif not directory and name in {"grep", "map"}:
                if name == "map" and not repomap.supported(relative):
                    continue
                if name == "grep" and documents.is_document(found):
                    opener = opener or documents.Opener(self.document_text, cancel)
                    opener.grep(
                        found,
                        shown,  # quoted when the name holds a line break, as below
                        lambda line: (
                            matcher.search(line, timeout=0.05)
                            if matcher is not None
                            else args["pattern"] in line
                        ),
                        lines,
                        maximum,
                    )
                    if len(lines) > maximum:
                        limited = True
                        break
                    continue
                limit = self.limits["file_read_max_bytes"]
                if name == "map":
                    if attempted >= 512 or used >= 4 * 1024 * 1024 - 1:
                        limited = True
                        break
                    attempted += 1
                    limit = min(limit, 4 * 1024 * 1024 - used - 1)
                large = None
                try:
                    content = fs.read(found, limit)
                    used += len(content)
                    text = content.decode("utf-8")
                    if "\0" in text:
                        raise ValueError("Binary file")
                    numbered = enumerate(text_lines(text), 1)
                except fs.FileTooLarge:
                    if name != "grep" or large_budget <= 0:
                        walker.skipped += 1
                        used += limit + 1
                        continue
                    numbered = large = fs.TextLines(found, large_budget, cancel=cancel)
                except (OSError, GearFifthError, UnicodeError, ValueError):
                    walker.skipped += 1
                    used += limit + 1
                    continue
                if name == "map":
                    files.append((relative, text))
                    continue
                try:
                    for number, line in numbered:
                        if number % 128 == 1 and cancel is not None and cancel.is_set():
                            raise GearFifthError("cancelled", "Search cancelled")
                        if large is not None and "\0" in line:
                            raise ValueError("Binary file")
                        matches = (
                            matcher.search(line, timeout=0.05)
                            if matcher is not None
                            else args["pattern"] in line
                        )
                        if matches:
                            lines.append((shown, number, line[:1500]))
                        if len(lines) > maximum:
                            break
                except (OSError, GearFifthError, UnicodeError, ValueError) as error:
                    # A streamed file that turns out unreadable or binary is skipped like a
                    # small one; its earlier matches stay listed. Timeouts still fail the search.
                    if (
                        large is None
                        or isinstance(error, TimeoutError)
                        or getattr(error, "code", None) == "cancelled"
                    ):
                        raise
                    walker.skipped += 1
                if large is not None:
                    if large.read_bytes >= large_budget and not large.complete:
                        limited = True  # The shared byte budget ran out inside this file.
                    large_budget -= large.read_bytes
            if len(lines) > maximum:
                limited = True
                break
        limited |= walker.truncated
        if name == "map":

            def check_cancel():
                if cancel is not None and cancel.is_set():
                    raise GearFifthError("cancelled", "Map cancelled")

            header = f"Ranked map: {len(files)} files indexed, {walker.skipped} skipped. Heuristic signatures; read files before editing. Budget estimate: 4 bytes/token.\n"
            if limited:
                header += "[Index limit reached; narrow path.]\n"
            budget = min((args.get("max_tokens") or 1024) * 4, self.limits["tool_output_max_bytes"])
            text = repomap.render(
                sorted(files),
                args["focus"],
                max(0, (budget - len(header.encode())) // 4),
                check_cancel=check_cancel if cancel is not None else None,
            )
            return success(
                action["call"]["id"],
                header + (text or "No definitions fit this map.\n"),
                truncated=limited,
            )
        listed = sorted(lines[:maximum])
        if name == "grep":
            # Hits are (file, line number, text): by file, then 9 before 10, whatever
            # the file's name holds.
            listed = [f"{file}:{number}:{text}" for file, number, text in listed]
        output = "\n".join(listed) or "No matches"
        if limited:
            output += "\n[search limit reached; narrow the path or pattern]"
        if walker.skipped:
            output += (
                f"\n[{walker.skipped} unreadable, oversized, binary, or excluded entries skipped]"
            )
        notice = None
        if opener is not None:
            output += opener.summary()
            notice = opener.notice()
            opener.close()
        result = success(action["call"]["id"], output, truncated=limited)
        if notice:
            result["notice"] = notice  # for the person, once a session (Agent._notice_once)
        return result

    async def _command(self, action: dict, context) -> dict:
        identifier, name = action["call"]["id"], action["call"]["name"]
        cancel, emit = field(context, "cancel"), field(context, "emit")
        if name == "background":
            job = await self.jobs.start(action, self.executor, cancel)
            value = {key: job.get(key) for key in ("id", "state", "log_id", "timeout_ms")}
            value["message"] = (
                "Accepted. Use jobs to check output and final exit status; job_stop to cancel. This is not evidence of a successful command."
            )
            return success(identifier, json.dumps(value, separators=(",", ":")))
        recording, log_warning = None, False
        try:
            recording = self.logs.begin(identifier)
        except (OSError, GearFifthError):
            log_warning = True
        outcome = None
        try:

            async def event(value):
                if emit:
                    await emit({**value, "call_id": identifier})

            executor = self._reader if action.get("read_only") else self.executor
            outcome = await executor.run(
                action["exec"]["command"], action["exec"]["limits"], cancel, event, recording
            )
        finally:
            if recording:
                try:
                    recording.finish(outcome)
                except (OSError, GearFifthError):
                    log_warning = True
        text = ""
        for label, stream in (("", "stdout"), ("stderr:\n", "stderr")):
            if outcome[stream]:
                text += label + outcome[stream] + ("" if outcome[stream].endswith("\n") else "\n")
        # A failed command in the sandbox: one or two lines on what it was refused.
        explain = getattr(executor.sandbox, "explain", None)
        note = explain(outcome, action["exec"]["command"], context) if explain else ""
        if note:
            text += note + "\n"
        text += (
            f"exit {outcome['exit_code']}" if outcome["exit_code"] is not None else "exit unknown"
        )
        result = success(identifier, text, truncated=outcome["truncated"])
        if note:
            # The same lines for the person, apart from the output a command can print.
            result["sandbox_note"] = "\n".join(
                line.strip().removeprefix("[").removesuffix("]").strip()
                for line in note.split("\n")
            )
        if outcome["exit_code"] is not None:
            result["exit_code"] = outcome["exit_code"]
        if outcome["cancelled"] or outcome["timed_out"] or outcome["exit_code"] != 0:
            code = (
                "cancelled" if outcome["cancelled"] else "timeout" if outcome["timed_out"] else "io"
            )
            error = GearFifthError(
                code,
                "Command stopped; partial side effects may remain"
                if code != "io"
                else "Command exited unsuccessfully",
                side_effect="possible",
            )
            result.update(status="failed", error=error.to_dict())
        budget = self.limits["tool_output_max_bytes"]
        hint = ""
        if log_warning:
            hint = "\n[command log unavailable; only the displayed output was retained]"
        elif recording and (
            result["truncated"]
            or len(text.encode()) > budget
            or any(recording.info[name]["issue"] for name in ("stdout", "stderr"))
        ):
            complete = all(
                recording.info[name]["eof"]
                and recording.info[name]["bytes"] == recording.info[name]["observed_bytes"]
                and recording.info[name]["issue"] is None
                for name in ("stdout", "stderr")
            )
            hint = f"\n[saved output id={recording.id}; {'capture complete' if complete else 'capture incomplete: inspect retained/observed bytes'}; use output with id and query/offset, or /details logs {recording.id}]"
        if hint and len(hint.encode()) < budget:
            result = bound(result, budget - len(hint.encode()))
            result["output"] += hint
        if not result["truncated"] and len(result["output"].encode()) <= budget:
            counts = reported_counts(report_runner(action["call"]["arguments"]["command"]), outcome)
            if counts:
                result["test_counts"] = counts
        return result

    def _recall(self, action: dict, context=None) -> dict:
        args, name = action["call"]["arguments"], action["call"]["name"]
        budget = min(4096, self.limits["tool_output_max_bytes"])
        options = {
            key: args[key] for key in ("stream", "offset", "query") if args.get(key) is not None
        }
        if name == "output" and args["id"].startswith("ext-"):
            from .. import sdk_output

            value, truncated = sdk_output.read(args, context, self.integrations, budget)
        elif name == "output":
            if args.get("max_matches") is not None:
                options["max_matches"] = args["max_matches"]
            value = self.logs.read(args["id"], **options, max_bytes=budget)
            cursor = "next_match_offset" if "max_matches" in options else "next_offset"
            truncated = value[cursor] is not None or not value["capture_complete"]
        elif args.get("id"):
            info = self.jobs.stop(args["id"]) if name == "job_stop" else self.jobs.get(args["id"])
            value = {
                "job": {
                    key: info.get(key)
                    for key in (
                        "id",
                        "state",
                        "active",
                        "stop_requested",
                        "exit_code",
                        "log_id",
                        "error",
                    )
                }
            }
            if name == "jobs" and info.get("log_id"):
                try:
                    value["output"] = self.jobs.read_output(
                        args["id"],
                        **options,
                        max_bytes=max(512, budget - len(json.dumps(value).encode()) - 32),
                    )
                except GearFifthError as error:
                    value["output_error"] = error.message
            truncated = False
        else:
            entries = self.jobs.list()
            value = {"jobs": [], "total": len(entries), "omitted": 0}
            for info in entries:
                item = {
                    key: info.get(key)
                    for key in ("id", "state", "active", "stop_requested", "exit_code")
                }
                item["command"] = info["command"][:120]
                if len(json.dumps(value).encode()) + len(json.dumps(item).encode()) + 32 > budget:
                    break
                value["jobs"].append(item)
            value["omitted"] = len(entries) - len(value["jobs"])
            truncated = value["omitted"] > 0
        return success(
            action["call"]["id"],
            json.dumps(value, ensure_ascii=False, separators=(",", ":")),
            truncated=truncated,
        )
