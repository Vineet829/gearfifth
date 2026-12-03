"""Trusted, bounded tool hooks that use the normal approval and execution paths."""

from __future__ import annotations

import copy
import hashlib
import json
import os
import re
import shlex
import shutil
import signal
import tempfile
import uuid
from pathlib import Path

from .execution import Executor, default_backend, environment
from .execution.programs import find_program
from .policy import NOT_ASKED, fingerprint, prepared
from .protocol import GearFifthError

# Up to this size the hook input travels in GEARFIFTH_HOOK_INPUT itself. Linux limits
# one environment string to 128 KiB (MAX_ARG_STRLEN, name and terminator included), so
# a larger input goes to a private file named in GEARFIFTH_HOOK_INPUT_FILE instead.
MAX_INPUT_BYTES = 128_000
MAX_FILE_INPUT_BYTES = 64 * 1024 * 1024
READ_TOOLS = ("read", "list", "glob", "grep", "map")
MAX_OUTPUT_BYTES = 8192
EVENTS = {"before_tool", "after_tool"}
# Every tool that runs a command or changes a file, when a hook names no tools.
DEFAULT_TOOLS = ("write", "edit", "shell", "background")
# Refusals that mean the hook cannot run where it is, rather than a failed check.
_CANNOT_RUN = {"mode_forbidden", "policy_denied", "isolation_unavailable"}


def validate_hooks(settings: dict) -> dict:
    if not isinstance(settings, dict) or len(settings) > 16:
        raise GearFifthError("invalid_arguments", "hooks must be a table of at most 16 hooks")
    result = copy.deepcopy(settings)
    for name, hook in result.items():
        if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", name):
            raise GearFifthError("invalid_arguments", "Invalid hook name")
        allowed = {"event", "command", "args", "tools", "required", "timeout_ms"}
        if not isinstance(hook, dict) or set(hook) - allowed:
            raise GearFifthError("invalid_arguments", f"Invalid settings for hook {name}")
        hook.setdefault("event", "before_tool")
        hook.setdefault("args", [])
        hook.setdefault("tools", list(DEFAULT_TOOLS))
        hook.setdefault("required", hook["event"] == "before_tool")
        hook.setdefault("timeout_ms", 5000)
        if (
            not isinstance(hook["event"], str)
            or hook["event"] not in EVENTS
            or not isinstance(hook.get("command"), str)
            or not hook["command"].strip()
            or "\0" in hook["command"]
            or len(hook["command"]) > 4096
            or not isinstance(hook["args"], list)
            or len(hook["args"]) > 64
            or any(not isinstance(arg, str) or "\0" in arg for arg in hook["args"])
        ):
            raise GearFifthError("invalid_arguments", f"Invalid event or command for hook {name}")
        if hook["command"].startswith("~"):
            raise GearFifthError(
                "invalid_arguments",
                f"Hook {name} command {hook['command']} starts with ~, which Gear Fifth does "
                "not expand; write the full path",
            )
        if "/" in hook["command"] and not Path(hook["command"]).is_absolute():
            # A relative path runs from the workspace: a project's own file would run.
            raise GearFifthError(
                "invalid_arguments",
                f"Hook {name} command must be an absolute path or a program name on PATH, "
                f"not the relative path {hook['command']}; to run a script of the project "
                "you are in, name an interpreter and give the script as an argument, such as "
                'command = "/bin/sh" with args = ["ci/check.sh"]',
            )
        if sum(len(arg.encode()) for arg in hook["args"]) > 64 * 1024:
            raise GearFifthError("invalid_arguments", f"Hook {name} arguments exceed 64 KiB")
        if (
            not isinstance(hook["tools"], list)
            or not 1 <= len(hook["tools"]) <= 64
            or any(
                not isinstance(tool, str) or not re.fullmatch(r"\*|[A-Za-z0-9_.:-]{1,128}", tool)
                for tool in hook["tools"]
            )
            or type(hook["required"]) is not bool
            or type(hook["timeout_ms"]) is not int
            or not 1 <= hook["timeout_ms"] <= 60000
        ):
            raise GearFifthError("invalid_arguments", f"Invalid filter or limits for hook {name}")
        if hook["event"] == "after_tool" and hook["required"]:
            raise GearFifthError(
                "invalid_arguments", "after_tool hooks must be optional: the action already ran"
            )
    return result


def _program(name: str, hook: dict, env: dict) -> str:
    """The hook's program as an absolute path.

    A program name is looked up only in the absolute folders on PATH: a relative
    entry, such as ``bin`` or an empty one, would find a file in the project.
    """
    command = hook["command"]
    if Path(command).is_absolute():
        if not (os.path.isfile(command) and os.access(command, os.X_OK)):
            raise GearFifthError(
                "hook_failed", f"Hook {name}: program {command} does not exist or cannot be run"
            )
        return command
    found = find_program(command, env.get("PATH", ""))
    if found is None:
        raise GearFifthError(
            "hook_failed",
            f"Hook {name}: program {command} is not in an absolute folder on PATH; "
            "give the hook's command as an absolute path",
        )
    return found


class WorkerHooks(dict):
    """A team worker's hooks: the parent's read checks, for the files the worker copied.

    ``origin`` is the parent workspace: a worker's read of its private copy is
    checked as a read of the original file.
    """

    origin: Path


# The name tdd_check gives a file's replacement while it puts the file back; a forced
# quit can leave one behind, a copy of the file it stands for.
_REPLACEMENT = re.compile(r"\.(.+)\.gearfifth-[0-9a-f]{8}")


def _originals(value):
    """Paths of Gear Fifth's own replacement copies, as the files they copy."""
    if isinstance(value, str):
        path = Path(value)
        found = _REPLACEMENT.fullmatch(path.name) if path.is_absolute() else None
        return str(path.with_name(found[1])) if found else value
    if isinstance(value, list):
        return [_originals(item) for item in value]
    if isinstance(value, dict):
        return {key: _originals(item) for key, item in value.items()}
    return value


def _remap(value, old: str, new: str):
    """Paths under a worker's copy, as the paths of the original files."""
    if isinstance(value, str):
        return new + value[len(old) :] if value == old or value.startswith(old + "/") else value
    if isinstance(value, list):
        return [_remap(item, old, new) for item in value]
    if isinstance(value, dict):
        return {key: _remap(item, old, new) for key, item in value.items()}
    return value


def _encode(payload: dict) -> bytes:
    try:
        text = json.dumps(payload, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
        return text.encode("utf-8")
    except UnicodeEncodeError:
        # Text that is not valid Unicode, such as a lone surrogate, stays escaped.
        return json.dumps(
            payload, ensure_ascii=True, separators=(",", ":"), allow_nan=False
        ).encode()


def _failure(outcome: dict) -> str:
    preview = (outcome.get("stderr") or outcome.get("stdout") or "")[:2048]
    if preview.strip():
        return preview
    number = outcome.get("signal")
    if number:
        try:
            label = signal.Signals(number).name
        except ValueError:
            label = f"signal {number}"
        return f"stopped by {label}, with no output"
    if outcome.get("exit_code") is not None:
        return f"exit status {outcome['exit_code']}, with no output"
    return "no output"


class HookRunner:
    def __init__(self, workspace: Path, settings: dict, executor, *, pass_env=()):
        self.workspace = Path(workspace).resolve(strict=True)
        origin = getattr(settings, "origin", None)
        self.origin = Path(origin) if origin is not None else None
        self.settings = validate_hooks(settings)
        self.executor = executor
        self.pass_env = tuple(pass_env)

    def for_worker(self) -> WorkerHooks:
        """The hooks a team worker runs: the read checks, for its copies of files.

        A worker reads private copies of the parent's files; a hook that guards a
        read guards the content wherever its copy lies. Its edits reach the
        workspace only through integration, which runs the parent's hooks.
        """
        hooks = WorkerHooks()
        for name, hook in self.settings.items():
            tools = (
                READ_TOOLS
                if "*" in hook["tools"]
                else [tool for tool in hook["tools"] if tool in READ_TOOLS]
            )
            if tools:
                hooks[name] = {**copy.deepcopy(hook), "tools": list(tools)}
        hooks.origin = self.origin or self.workspace
        return hooks

    def status(self) -> list[dict]:
        return [
            {
                "name": name,
                "event": hook["event"],
                "tools": hook["tools"][:],
                "required": hook["required"],
            }
            for name, hook in self.settings.items()
        ]

    async def run(self, event, action, context, *, approve, record, result=None) -> None:
        """A required pre-hook failure prevents the original action.

        Hook output never changes arguments or approvals. Post-hooks report
        failures without claiming that already completed effects were undone.
        The caller revalidates its action and TDD evidence after this returns.
        """
        if event not in EVENTS:
            raise GearFifthError("invalid_arguments", "Unknown hook event")
        tool = action["call"]["name"]
        for name, hook in self.settings.items():
            if hook["event"] != event or not ("*" in hook["tools"] or tool in hook["tools"]):
                continue
            if context["cancel"].is_set():
                raise GearFifthError("cancelled", "Task stopped before hook execution")
            try:
                await self._execute(name, hook, event, action, context, approve, record, result)
            except GearFifthError as error:
                if error.code == "cancelled":
                    raise
                if not hook["required"]:
                    await record(
                        {"type": "warning", "message": f"Optional hook {name}: {error.message}"}
                    )
                    continue
                if error.code == "approval_rejected" and error.message.startswith(NOT_ASKED):
                    reason = error.message[len(NOT_ASKED) :].lstrip(":. ").rstrip(".")
                    raise GearFifthError(
                        "approval_rejected",
                        f"Required hook {name} must be approved before {tool} runs, and no one "
                        f"could be asked{': ' + reason if reason else ''}. Run Gear Fifth where "
                        "you can answer, use --auto (hooks then run in its sandbox without a "
                        f"question), or set required = false for hook {name}",
                    ) from None
                if error.code in _CANNOT_RUN:
                    raise GearFifthError(
                        error.code,
                        f"Required hook {name} cannot run: {error.message.rstrip('.')}. "
                        f"So {tool} was not run; to use {tool} here, remove it from the "
                        f"hook's tools or set required = false for hook {name}",
                        side_effect=error.side_effect,
                    ) from None
                raise

    def _isolation(self, mode: str | None):
        """The executor a hook runs with, and the enforcement the check must see.

        In TDD only the registered test commands change files, so a hook runs
        read-only: in the session's sandbox with read-only files, or, on this
        machine, in this platform's sandbox with read-only files and the network on.
        """
        base = self.executor.enforcement
        if mode != "tdd":
            return self.executor, None, False
        if base.get("kind") == "os":
            if base.get("fs") == "read_only":
                return self.executor, None, False
            return Executor(self.workspace, {**base, "fs": "read_only"}), None, True
        backend = default_backend()
        if backend is None:
            raise GearFifthError(
                "isolation_unavailable",
                "in TDD a hook runs without write access to the workspace, which needs OS "
                "isolation (macOS Seatbelt or Linux bubblewrap), and this system has none",
            )
        enforcement = {"kind": "os", "backend": backend, "fs": "read_only", "network": True}
        return Executor(self.workspace, enforcement), enforcement, False

    @staticmethod
    def _sandbox_note(enforcement: dict, context: dict) -> str:
        """Where a failed hook ran, when a sandbox may have stopped it, said first."""
        if enforcement.get("kind") != "os":
            return ""
        files = (
            "no file changes"
            if enforcement.get("fs") == "read_only"
            else "writes only in this folder"
        )
        network = "the network on" if enforcement.get("network") else "the network off"
        if context.get("policy") is not None and context["policy"].mode == "tdd":
            where, then = "TDD's read-only sandbox", "in Build mode hooks can change files"
        elif context.get("isolation_after_ask") == {"kind": "host"}:
            where, then = (
                "the OS sandbox that Sandbox uses",
                "on Ask or Auto (Shift-Tab, /ask or /auto) hooks run on this machine",
            )
        else:
            where, then = "the OS sandbox", "a session without --sandbox runs hooks on this machine"
        return f" in {where}, with {network} and {files}, which may have stopped it ({then})"

    async def _execute(self, name, hook, event, action, context, approve, record, result):
        workspace = str(self.origin or self.workspace)
        payload = {
            "version": 1,
            "event": event,
            "workspace": workspace,
            "call_id": action["call"]["id"],
            "tool": action["call"]["name"],
            "arguments": action["call"]["arguments"],
            "effects": action["effects"],
            "targets": action["targets"],
        }
        if self.origin is not None:
            # A team worker's copy: the hook checks the original file.
            payload = _remap(payload, str(self.workspace), workspace)
        payload["arguments"] = _originals(payload["arguments"])
        payload["targets"] = _originals(payload["targets"])
        if result is not None:
            # Large output remains in the normal tool log. Hooks receive status
            # metadata and an explicitly bounded preview rather than another copy.
            output = result.get("output", "").encode()
            payload["result"] = {
                "status": result["status"],
                "exit_code": result.get("exit_code"),
                "output": output[:MAX_OUTPUT_BYTES].decode("utf-8", errors="ignore"),
                "output_truncated": len(output) > MAX_OUTPUT_BYTES
                or result.get("truncated", False),
            }
        data = _encode(payload)
        if len(data) > MAX_FILE_INPUT_BYTES:
            raise GearFifthError(
                "hook_failed",
                f"Hook {name} input is {len(data):,} bytes, over the {MAX_FILE_INPUT_BYTES:,}-byte "
                f"limit for hook input; {action['call']['name']} was not run. Make the change in "
                f"smaller parts, or set required = false for hook {name}",
            )
        policy = context.get("policy")
        executor, enforcement, owned = self._isolation(
            policy.mode if policy else context.get("mode")
        )
        folder = None
        try:
            env = environment(self.pass_env)
            program = _program(name, hook, env)
            env["GEARFIFTH_HOOK_INPUT"] = data.decode("utf-8")
            if len(data) > MAX_INPUT_BYTES:
                # Too large for one environment variable on Linux: a private file, in
                # the sandbox's own temporary folder when there is one.
                scratch = getattr(getattr(executor, "sandbox", None), "scratch", None)
                folder = Path(tempfile.mkdtemp(prefix="gearfifth-hook-", dir=scratch))
                path = folder / "input.json"
                env["GEARFIFTH_HOOK_INPUT_FILE"] = str(path)
                env["GEARFIFTH_HOOK_INPUT"] = json.dumps(
                    {"version": 1, "input_file": str(path), "input_bytes": len(data)},
                    separators=(",", ":"),
                )
            command = executor.prepare_command(
                {
                    "program": program,
                    "args": hook["args"][:],
                    "cwd": str(self.workspace),
                    "env": env,
                }
            )
            limits = {
                "timeout_ms": min(hook["timeout_ms"], context["limits"]["max_command_timeout_ms"]),
                "max_output_bytes": MAX_OUTPUT_BYTES,
            }
            await self._approved_run(
                name,
                hook,
                event,
                action,
                context,
                approve,
                record,
                data,
                program,
                env,
                command,
                limits,
                executor,
                enforcement,
                owned,
                folder,
            )
        finally:
            if folder is not None:
                shutil.rmtree(folder, ignore_errors=True)
            if owned or enforcement is not None:
                executor.close()

    async def _approved_run(
        self,
        name,
        hook,
        event,
        action,
        context,
        approve,
        record,
        data,
        program,
        env,
        command,
        limits,
        executor,
        enforcement,
        read_only,
        folder,
    ):
        tool_name = "hook:" + name
        hook_id = "hook-" + uuid.uuid4().hex
        text = shlex.join([program, *hook["args"]])
        # "s" covers this exact hook command, whatever the input of each run, while
        # every workspace file it names keeps its content (policy.script_files).
        grant = (
            "hook:"
            + hashlib.sha256(
                json.dumps(
                    {
                        "name": name,
                        "event": event,
                        "program": program,
                        "args": hook["args"],
                        "cwd": str(self.workspace),
                        "env": sorted(
                            (key, value)
                            for key, value in env.items()
                            if key not in {"GEARFIFTH_HOOK_INPUT", "GEARFIFTH_HOOK_INPUT_FILE"}
                        ),
                        "enforcement": executor.enforcement,
                        "limits": limits,
                    },
                    sort_keys=True,
                ).encode()
            ).hexdigest()
        )
        tdd = executor is not self.executor or enforcement is not None
        hook_action = prepared(
            {
                "id": hook_id,
                "name": tool_name,
                "arguments": {
                    "event": event,
                    "command": text,
                    "input_sha256": hashlib.sha256(data).hexdigest(),
                },
            },
            ["execute"],
            self.workspace,
            execution={
                "command": command,
                "enforcement": executor.enforcement,
                "limits": limits,
            },
            summary=f"Hook {name} ({event}) for {action['call']['name']}"
            + (" (read-only, in TDD)" if tdd else "")
            + f": {text}",
            grant=grant,
            # A hook run: it may run in Plan, and in TDD's read-only sandbox on
            # this machine; see PolicyState.check.
            hook=True,
        )
        if read_only:
            # The session's sandbox with read-only files, as TDD runs other commands.
            hook_action["read_only"] = True
        hook_context = {**context, "approved": False}
        policy = context.get("policy")
        spec = {"name": tool_name, "effects": ["execute"]}
        await approve(hook_action, spec, hook_context)
        if context["cancel"].is_set():
            raise GearFifthError("cancelled", "Task stopped before hook execution")
        if (
            not hook_context.get("approved")
            or hook_context.get("approval_fingerprint") != hook_action["fingerprint"]
            or hook_action["fingerprint"] != fingerprint(hook_action)
        ):
            raise GearFifthError("approval_rejected", "Hook lacks approval for this exact action")
        if policy is not None:
            policy.check(hook_action, spec)
        await record(
            {
                "type": "hook_started",
                "hook_id": hook_id,
                "name": name,
                "event": event,
                "call_id": action["call"]["id"],
                "summary": hook_action["summary"],
            }
        )
        try:
            if folder is not None:
                path = Path(env["GEARFIFTH_HOOK_INPUT_FILE"])
                with open(
                    path, "xb", opener=lambda file, flags: os.open(file, flags, 0o600)
                ) as out:
                    out.write(data)
            outcome = await executor.run(command, limits, context["cancel"])
            if outcome["cancelled"]:
                raise GearFifthError("cancelled", f"Hook {name} cancelled")
            if outcome["timed_out"] or outcome["exit_code"] != 0 or not outcome["capture_complete"]:
                detail = (
                    f"timed out after {limits['timeout_ms']} ms"
                    if outcome["timed_out"]
                    else "failed"
                )
                raise GearFifthError(
                    "hook_failed",
                    f"Hook {name} {detail}{self._sandbox_note(executor.enforcement, context)}: "
                    + _failure(outcome),
                    side_effect="possible",
                )
        except GearFifthError as error:
            await record(
                {
                    "type": "hook_finished",
                    "hook_id": hook_id,
                    "name": name,
                    "event": event,
                    "status": "failed",
                    "message": error.message,
                }
            )
            raise
        await record(
            {
                "type": "hook_finished",
                "hook_id": hook_id,
                "name": name,
                "event": event,
                "status": "success",
                "message": "Hook completed",
            }
        )
