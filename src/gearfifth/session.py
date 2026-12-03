"""Append-only, locked session logs and content-addressed file checkpoints."""

from __future__ import annotations

import copy
import datetime as dt
import errno
import fcntl
import hashlib
import json
import os
import re
import secrets
import shutil
import stat
import sys
import time
from itertools import chain
from pathlib import Path

from . import session_prefix
from .execution.storage import create_private_directories
from .model_roles import FORMER_ROLES, ROLES
from .modes import FORMER_MODES, MODES
from .protocol import TEAM_STATES, GearFifthError

MAX_BLOB_BYTES = 16 << 20
MAX_LOG_BYTES = 512 << 20
TRANSIENT = {
    "assistant_delta",
    "tool_output_delta",
    "helper_activity",
    "helper_tool_progress",
    "model_request_started",
    "model_retry",
}
KNOWN_EVENTS = set(
    "session_started session_forked session_resumed user_message user_steering steering_applied assistant_delta "
    "assistant_message tool_call_requested project_memory_changed tdd_progress "
    "tool_call_rejected approval_requested approval_resolved tool_started "
    "tool_output_delta helper_activity helper_finished helper_tool_finished tool_finished result_shortened "
    "checkpoint_saved files_restored conversation_rewound conversation_compacted "
    "plan_updated instructions_loaded action_outcome_unknown mode_changed model_changed "
    "policy_changed turn_ended compaction_failed thinking_dropped warning error model_usage "
    "automatic_memory_changed memory_recalled hook_started hook_finished teams_changed team_updated "
    "team_message team_message_applied task_held task_resumed hold_rules_changed "
    "timeline_checkpoint_requested".split()
)
REQUIRED_FIELDS = {
    "session_started": {
        "workspace",
        "model",
        "mode",
        "approval",
        "enforcement",
        "limits",
        "instructions",
        "gearfifth_version",
    },
    "session_forked": {"from", "after_task", "parent_seq"},
    "session_resumed": {"last_seq", "partial_tail", "uncertain"},
    "user_message": {"text"},
    "model_usage": {"role", "model", "effort", "usage"},
    "user_steering": {"task", "text", "by"},
    "steering_applied": {"messages"},
    "assistant_message": {"content", "stop"},
    "tool_call_requested": {"call"},
    "project_memory_changed": {"message"},
    "automatic_memory_changed": {"enabled", "cleared_through"},
    "memory_recalled": {"query", "source_ids", "partial"},
    "teams_changed": {"enabled"},
    "team_updated": {"team_id", "state", "manifest", "sha256"},
    "team_message": {"team", "workers", "text", "by"},
    "team_message_applied": {"team", "worker", "message"},
    "hook_started": {"hook_id", "name", "event", "call_id", "summary"},
    "hook_finished": {"hook_id", "name", "event", "status", "message"},
    "tdd_progress": {"message"},
    "tool_call_rejected": {"call_id", "error"},
    "approval_requested": {"request"},
    "approval_resolved": {"request_id", "fingerprint", "policy_revision", "response", "by"},
    "tool_started": {"call_id", "tool", "fingerprint", "effects", "summary"},
    "helper_finished": {"call_id", "requests", "steps"},
    "helper_tool_finished": {"parent_call_id", "call", "result"},
    "tool_finished": {"result"},
    "result_shortened": {"call_id", "text"},
    "checkpoint_saved": {"call_id", "files"},
    "files_restored": {"task", "files"},
    "conversation_rewound": {"task"},
    "conversation_compacted": {"summary", "by"},
    "plan_updated": {"call_id", "steps"},
    "instructions_loaded": {"call_id", "sources"},
    "action_outcome_unknown": {"action"},
    "mode_changed": {"from", "to", "by"},
    "model_changed": {"from", "to", "by"},
    "policy_changed": {"revision", "by", "summary"},
    "turn_ended": {"stop"},
    "compaction_failed": {"error"},
    "thinking_dropped": {"error"},
    "warning": {"message"},
    "error": {"error"},
    "assistant_delta": {"text"},
    "tool_output_delta": {"call_id", "stream", "chunk"},
    "helper_activity": {"text"},
    "task_held": {"point", "by"},
    "task_resumed": {"how"},
    "hold_rules_changed": {"rules", "revision"},
    "timeline_checkpoint_requested": {"label"},
}
# Builds made before the app was renamed wrote session_started's version under
# this field. Reading accepts it; new events are written with gearfifth_version.
LEGACY_VERSION_FIELD = "gear5_version"


def valid_checkpoint_label(label) -> bool:
    return (
        isinstance(label, str)
        and 0 < len(label) <= 90
        and label == label.strip()
        and label.isprintable()
    )


def _read_legacy_fields(event) -> None:
    kind = event.get("kind") if isinstance(event, dict) else None
    if (
        isinstance(kind, dict)
        and kind.get("type") == "session_started"
        and LEGACY_VERSION_FIELD in kind
        and "gearfifth_version" not in kind
    ):
        kind["gearfifth_version"] = kind.pop(LEGACY_VERSION_FIELD)
    if (
        isinstance(kind, dict)
        and kind.get("type") == "model_usage"
        and kind.get("role") in FORMER_ROLES
    ):
        # Written before the roles of subagents were renamed: read under the new name.
        kind["role"] = FORMER_ROLES[kind["role"]]


def _validate_event_shape(event: dict) -> None:
    if not isinstance(event, dict) or not {"v", "session", "seq", "ts_ms", "kind"} <= event.keys():
        raise ValueError("invalid event envelope")
    if any(type(event[key]) is not int or event[key] < 0 for key in ("v", "seq", "ts_ms")):
        raise ValueError("event counters must be nonnegative integers")
    if not isinstance(event["session"], str) or not isinstance(event["kind"], dict):
        raise ValueError("invalid event envelope")
    kind = event["kind"]
    if kind.get("type") not in KNOWN_EVENTS:
        raise ValueError(f"newer Gear Fifth event {kind.get('type')}; update Gear Fifth")
    missing = REQUIRED_FIELDS[kind["type"]] - kind.keys()
    if missing:
        raise ValueError(f"event is missing required fields: {', '.join(sorted(missing))}")
    if (
        kind["type"] == "plan_updated"
        and "version" in kind
        and (
            not isinstance(kind["version"], str)
            or not re.fullmatch(r"[0-9a-f]{24}", kind["version"])
        )
    ):
        raise ValueError("invalid plan version")
    if kind["type"] == "timeline_checkpoint_requested" and not valid_checkpoint_label(
        kind["label"]
    ):
        raise ValueError("invalid manual checkpoint name")
    if kind["type"] == "helper_tool_finished" and (
        not isinstance(kind["parent_call_id"], str)
        or not isinstance(kind["call"], dict)
        or not isinstance(kind["result"], dict)
        or not isinstance(kind["call"].get("id"), str)
        or kind["call"].get("id") != kind["result"].get("call_id")
        or not isinstance(kind["result"].get("output"), str)
        or "model_output" in kind
        and not isinstance(kind["model_output"], str)
        or "refers_to" in kind
        and not isinstance(kind["refers_to"], str)
    ):
        raise ValueError("invalid subagent observation")
    if kind["type"] == "model_usage" and (
        kind["role"] not in ROLES
        or not isinstance(kind["model"], dict)
        or not all(isinstance(kind["model"].get(key), str) for key in ("provider", "model"))
        or not isinstance(kind["usage"], dict)
        or kind["effort"] is not None
        and not isinstance(kind["effort"], str)
    ):
        raise ValueError("invalid model usage attribution")
    if kind["type"] == "user_steering" and (
        kind["by"] != "user"
        or type(kind["task"]) is not int
        or not 0 < kind["task"] < event["seq"]
        or not isinstance(kind["text"], str)
        or not kind["text"].strip()
        or "\0" in kind["text"]
        or len(kind["text"].encode()) > 8192
    ):
        raise ValueError("invalid user correction")
    if kind["type"] == "steering_applied" and (
        not isinstance(kind["messages"], list)
        or not 1 <= len(kind["messages"]) <= 16
        or any(type(seq) is not int or not 0 < seq < event["seq"] for seq in kind["messages"])
        or len(set(kind["messages"])) != len(kind["messages"])
    ):
        raise ValueError("invalid correction delivery")
    if kind["type"] in {"hook_started", "hook_finished"}:
        if (
            not isinstance(kind["hook_id"], str)
            or not re.fullmatch(r"hook-[0-9a-f]{32}", kind["hook_id"])
            or not isinstance(kind["name"], str)
            or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", kind["name"])
            or kind["event"] not in {"before_tool", "after_tool"}
        ):
            raise ValueError("invalid hook event")
        if kind["type"] == "hook_started" and (
            not isinstance(kind["call_id"], str) or not isinstance(kind["summary"], str)
        ):
            raise ValueError("invalid hook start")
        if kind["type"] == "hook_finished" and (
            kind["status"] not in {"success", "failed"} or not isinstance(kind["message"], str)
        ):
            raise ValueError("invalid hook result")
    if kind["type"] == "teams_changed" and type(kind["enabled"]) is not bool:
        raise ValueError("invalid team setting")
    if kind["type"] == "team_updated" and (
        not isinstance(kind["team_id"], str)
        or not re.fullmatch(r"[0-9a-f]{24}", kind["team_id"])
        or kind["manifest"] != kind["team_id"]
        or kind["state"] not in TEAM_STATES
        or not isinstance(kind["sha256"], str)
        or not re.fullmatch(r"[0-9a-f]{64}", kind["sha256"])
    ):
        raise ValueError("invalid team lifecycle record")
    if kind["type"] == "team_message" or kind["type"] == "user_steering" and "team" in kind:
        if (
            not isinstance(kind.get("team"), str)
            or not re.fullmatch(r"[0-9a-f]{24}", kind["team"])
            or not isinstance(kind.get("workers"), list)
            or not 1 <= len(kind["workers"]) <= 8
            or any(
                not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,32}", name)
                for name in kind["workers"]
            )
            or len(set(kind["workers"])) != len(kind["workers"])
            or kind.get("by") != "user"
            or not isinstance(kind.get("text"), str)
            or not kind["text"].strip()
            or "\0" in kind["text"]
            or len(kind["text"].encode()) > 8192
        ):
            raise ValueError("invalid team correction")
    if kind["type"] == "team_message_applied" and (
        not isinstance(kind["team"], str)
        or not re.fullmatch(r"[0-9a-f]{24}", kind["team"])
        or not isinstance(kind["worker"], str)
        or not re.fullmatch(r"[A-Za-z0-9_-]{1,32}", kind["worker"])
        or type(kind["message"]) is not int
        or not 0 < kind["message"] < event["seq"]
    ):
        raise ValueError("invalid team correction receipt")
    if kind["type"] == "automatic_memory_changed" and (
        type(kind["enabled"]) is not bool
        or type(kind["cleared_through"]) is not int
        or not 0 <= kind["cleared_through"] < event["seq"]
    ):
        raise ValueError("invalid automatic-memory state")
    if kind["type"] == "memory_recalled" and (
        not isinstance(kind["query"], str)
        or len(kind["query"].encode()) > 4096
        or not isinstance(kind["source_ids"], list)
        or len(kind["source_ids"]) > 64
        or any(
            not isinstance(value, str) or not re.fullmatch(r"[ur][0-9]{1,20}", value)
            for value in kind["source_ids"]
        )
        or type(kind["partial"]) is not bool
    ):
        raise ValueError("invalid memory-recall record")
    # A session saved in Ask mode, which is part of Plan now, resumes in Plan.
    modes = {*MODES, *FORMER_MODES}
    if kind["type"] == "session_started" and kind["mode"] not in modes:
        raise ValueError("newer Gear Fifth mode; update Gear Fifth")
    if kind["type"] == "mode_changed" and (kind["from"] not in modes or kind["to"] not in modes):
        raise ValueError("newer Gear Fifth mode; update Gear Fifth")
    if kind["type"] == "model_changed" and (
        kind["by"] != "user"
        or any(
            not isinstance(kind[side], dict)
            or not all(isinstance(kind[side].get(key), str) for key in ("provider", "model"))
            or not isinstance(kind[side].get("endpoint", ""), str)
            for side in ("from", "to")
        )
    ):
        raise ValueError("invalid model change")
    if (
        kind["type"] == "session_resumed"
        and "stopped_task" in kind
        and (type(kind["stopped_task"]) is not int or not 0 < kind["stopped_task"] < event["seq"])
    ):
        raise ValueError("invalid record of a stopped task")
    if kind["type"] == "turn_ended" and kind["stop"] not in {
        "completed",
        "cancelled",
        "turn_limit",
        "time_limit",
        "spend_limit",
        "output_limit",
        "refused",
        "declined",
        "provider_error",
        "repeated_failure",
        "error",
    }:
        raise ValueError("newer Gear Fifth stop reason; update Gear Fifth")
    if kind["type"] == "assistant_message":
        if not isinstance(kind["content"], list) or not isinstance(kind["stop"], dict):
            raise ValueError("invalid assistant message")
        if kind["stop"].get("kind") not in {
            "end_turn",
            "tool_use",
            "max_tokens",
            "refusal",
            "other",
        }:
            raise ValueError("newer Gear Fifth model stop; update Gear Fifth")
    if kind["type"] in {"tool_finished", "helper_tool_finished"}:
        outcome = kind["result"]
        if not isinstance(outcome, dict) or not {"call_id", "status", "output"} <= outcome.keys():
            raise ValueError("invalid tool result")
        if outcome["status"] not in {"success", "failed"}:
            raise ValueError("newer Gear Fifth tool status; update Gear Fifth")


def new_session_id() -> str:
    return dt.datetime.now(dt.UTC).strftime("%Y%m%dT%H%M%SZ-") + secrets.token_hex(4)


def validate_session_id(session_id: str) -> str:
    if not isinstance(session_id, str) or not re.fullmatch(
        r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}", session_id
    ):
        raise GearFifthError("session_io", "Invalid session id")
    return session_id


def _open_regular(path: Path, flags: int) -> int:
    fd = os.open(path, flags | getattr(os, "O_NOFOLLOW", 0) | os.O_NONBLOCK, 0o600)
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        os.close(fd)
        raise GearFifthError("session_io", f"Not a regular session file: {path}")
    return fd


def _lock_writer(fd: int, session_id: str) -> None:
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        raise GearFifthError(
            "busy",
            f"Session {session_id} is open in another Gear Fifth process; close it there first",
        ) from None


def _private_dir(path: Path) -> None:
    create_private_directories(path)
    if path.is_symlink() or not path.is_dir():
        raise GearFifthError("session_io", f"Not a private directory: {path}")
    if path.stat().st_uid != os.getuid() or path.stat().st_mode & 0o022:
        raise GearFifthError("session_io", f"Session directory is writable by others: {path}")


def _sync_directory(path: Path) -> None:
    """Persist directory entries where supported; file fsync remains mandatory."""
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
    except OSError:
        pass


def parse_log(data: bytes, path: Path | str = "session") -> dict:
    boundary = data.rfind(b"\n") + 1
    lines = data[:boundary].splitlines()
    last = data.rfind(b"\n", 0, max(0, boundary - 1)) + 1
    logical = lines
    length = len(lines)
    if length >= 2 and lines[1].startswith(session_prefix.MARKER):
        try:
            first = json.loads(lines[0])
            workspace = first["kind"]["workspace"]
        except (KeyError, ValueError, TypeError, RecursionError) as error:
            raise GearFifthError(
                "session_corrupt", f"Invalid checkpoint start in {path}"
            ) from error
        descriptor = session_prefix.descriptor(
            lines[1], first, path, MAX_LOG_BYTES - len(data) + len(lines[1])
        )
        logical = chain(lines[:1], session_prefix.inherited(descriptor, path, workspace), lines[2:])
        length += descriptor["through"] - 2
    events, started, running = [], set(), set()
    hooks_started, hooks_running = set(), set()
    for index, line in enumerate(logical, 1):
        try:
            event = line if isinstance(line, dict) else json.loads(line)
        except (ValueError, RecursionError) as error:
            # A crash while appending can leave a whole but unreadable last line. It is
            # set aside like a partial tail; a readable line is never dropped. A line
            # nested deeper than json reads (RecursionError) is unreadable too.
            if index == length and data[last : boundary - 1] == line:
                return {"events": events, "partial_tail": data[last:], "valid_len": last}
            reason = "nested too deeply to read" if isinstance(error, RecursionError) else error
            raise GearFifthError("session_corrupt", f"{path}:{index}: {reason}") from None
        try:
            _read_legacy_fields(event)
            _validate_event_shape(event)
            if event["v"] != 1 or event["seq"] != index:
                raise ValueError("unsupported schema or nonsequential event")
            if not isinstance(event["session"], str) or not isinstance(event["ts_ms"], int):
                raise ValueError("invalid event envelope")
            if events and events[0]["session"] != event["session"]:
                raise ValueError("mixed session identities")
            kind = event["kind"]
            if kind["type"] not in KNOWN_EVENTS:
                raise ValueError(f"newer Gear Fifth event {kind['type']}; update Gear Fifth")
            if kind["type"] == "tool_started":
                call_id = kind["call_id"]
                if call_id in started:
                    raise ValueError("tool call started twice")
                started.add(call_id)
                running.add(call_id)
            elif kind["type"] == "tool_finished":
                running.remove(kind["result"]["call_id"])
            elif kind["type"] == "hook_started":
                if kind["hook_id"] in hooks_started:
                    raise ValueError("hook started twice")
                hooks_started.add(kind["hook_id"])
                hooks_running.add(kind["hook_id"])
            elif kind["type"] == "hook_finished":
                hooks_running.remove(kind["hook_id"])
            events.append(event)
        except (ValueError, KeyError, TypeError) as error:
            raise GearFifthError("session_corrupt", f"{path}:{index}: {error}") from error
    return {"events": events, "partial_tail": data[boundary:] or None, "valid_len": boundary}


def load(path: Path | str) -> dict:
    try:
        fd = _open_regular(Path(path), os.O_RDONLY)
        with os.fdopen(fd, "rb") as stream:
            data = stream.read(MAX_LOG_BYTES + 1)
        if len(data) > MAX_LOG_BYTES:
            raise GearFifthError("session_io", "Session log exceeds 512 MiB read limit")
        return parse_log(data, path)
    except OSError as error:
        raise GearFifthError("session_io", f"Cannot read {path}: {_reason(error)}") from error


def _reason(error: OSError) -> str:
    """The operating system's words for an error, without its number or repeated path."""
    return error.strerror or str(error)


# The hidden name a new log has until it is held and published as ID.jsonl.
STARTING = ".starting-"


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except OSError:
        return True  # it exists, under another user
    return True


def remove_stale_starts(directory: Path | str, older_than_ms: float) -> int:
    """Remove hidden logs that a process left while starting a session, then stopped.

    Such a file holds nothing (it is published before its first write) and is never
    listed. Its name holds the starting process's ID: a file whose process still runs,
    or that is held, is left alone, so a session that is starting is never removed.
    """
    removed = 0
    for path in Path(directory).glob(f".*{STARTING}*"):
        pid = path.name.rpartition(STARTING)[2].partition("-")[0]
        if not pid.isdigit() or _alive(int(pid)):
            continue
        try:
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        except OSError:
            continue
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_mtime_ns // 1_000_000 >= older_than_ms:
                continue
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            path.unlink()
            removed += 1
        except OSError:
            continue
        finally:
            os.close(fd)
    for pending in Path(directory).glob(".*" + session_prefix.PENDING):
        name = pending.name[1 : -len(session_prefix.PENDING)]
        root = None
        try:
            validate_session_id(name)
            if pending.lstat().st_mtime_ns // 1_000_000 >= older_than_ms:
                continue
            root = _open_delete_directory(Path(directory))
            fcntl.flock(root, fcntl.LOCK_EX)
            removed += session_prefix.recover_publication(root, name)
        except (OSError, GearFifthError):
            continue
        finally:
            if root is not None:
                os.close(root)
    return removed


def nothing_saved(session_id: str) -> GearFifthError:
    """The refusal for a log whose first line was never completely written."""
    return GearFifthError(
        "session_corrupt",
        f"Session {session_id} holds no saved events: Gear Fifth stopped while writing its "
        "first line, so there is nothing to resume. Remove it with: "
        f"gearfifth sessions --delete {session_id}",
    )


def resolve_session_id(directory: Path | str, text: str) -> str:
    """Return the saved session that ``text`` names in full or by a unique ID prefix.

    Only file names are compared, exactly and in their case, also where the file
    system ignores case; no log is opened, so a damaged or unsafe entry is still
    refused later by the operation that reads it.
    """
    text = validate_session_id(text)
    directory = Path(directory)
    try:
        with os.scandir(directory) as entries:
            matches = sorted(
                entry.name.removesuffix(".jsonl")
                for entry in entries
                if entry.name.endswith(".jsonl") and entry.name.startswith(text)
            )
    except FileNotFoundError:
        matches = []
    except OSError as error:
        raise GearFifthError(
            "session_io", f"Cannot list saved sessions in {directory}: {_reason(error)}"
        ) from error
    if text in matches:
        return text
    if len(matches) == 1:
        return matches[0]
    if not matches:
        raise GearFifthError(
            "session_io", f'No saved session "{text}"; gearfifth sessions lists them'
        )
    named = ", ".join(matches[:5]) + (f" and {len(matches) - 5} more" if len(matches) > 5 else "")
    raise GearFifthError(
        "invalid_arguments",
        f'"{text}" matches {len(matches)} saved sessions ({named}); type more of the ID',
    )


def task_overview(path: Path | str) -> tuple[int, str | None]:
    """Count a saved log's tasks and return the first task's text.

    For listing many sessions: only lines that can hold a task are decoded, so
    this costs a small part of a full ``load``. It does not validate the log.
    """
    count, first = 0, None
    try:
        with os.fdopen(_open_regular(Path(path), os.O_RDONLY), "rb") as stream:
            data = stream.read(MAX_LOG_BYTES)
    except (OSError, GearFifthError):
        return 0, None
    lines = data.splitlines()
    if len(lines) >= 2 and lines[1].startswith(session_prefix.MARKER):
        try:
            start = json.loads(lines[0])
            prefix = session_prefix.descriptor(lines[1], start, path, MAX_LOG_BYTES)
            count = prefix["tasks"]
            if count:
                first = next(
                    e["kind"]["text"]
                    for e in session_prefix.inherited(prefix, path, start["kind"]["workspace"])
                    if e["kind"]["type"] == "user_message"
                )
            lines = lines[2:]
        except (GearFifthError, ValueError, TypeError, KeyError, StopIteration, RecursionError):
            return 0, None
    for line in lines:
        if b'"user_message"' not in line:
            continue
        try:
            kind = json.loads(line)["kind"]
        except (ValueError, KeyError, TypeError, RecursionError):
            continue
        if isinstance(kind, dict) and kind.get("type") == "user_message":
            count += 1
            if first is None and isinstance(kind.get("text"), str):
                first = kind["text"]
    return count, first


def read_start(path: Path | str) -> dict | None:
    """Return the session_started event on a log's first line, or None when it is unreadable.

    This names the workspace of a log that cannot be loaded as a whole.
    """
    try:
        fd = _open_regular(Path(path), os.O_RDONLY)
        with os.fdopen(fd, "rb") as stream:
            event = json.loads(stream.readline(1 << 20))
        kind = event["kind"]
        if (
            kind["type"] == "session_started"
            and isinstance(kind["workspace"], str)
            and type(event["ts_ms"]) is int
        ):
            return event
    except (OSError, GearFifthError, ValueError, KeyError, TypeError, RecursionError):
        pass
    return None


def unfinished_task(events: list[dict]) -> int | None:
    """The last task when it never ended, because Gear Fifth stopped during it.

    Its user_message number, or None. A start (session_resumed) after it has
    recorded it already, and a fork copies only finished tasks.
    """
    task = None
    for event in events:
        name = event["kind"]["type"]
        if name == "user_message":
            task = event["seq"]
        elif name in {"turn_ended", "session_resumed", "session_forked"}:
            task = None
    return task


def stopped_tasks(events: list[dict]) -> set[int]:
    """The tasks (their user_message numbers) that stopped before they finished:
    those the person stopped, also by closing the window (cancelled), and those
    left when Gear Fifth stopped, which the next start recorded (stopped_task)."""
    stopped, task = set(), None
    for event in events:
        kind = event["kind"]
        if kind["type"] == "user_message":
            task = event["seq"]
        elif kind["type"] == "turn_ended":
            if task is not None and kind["stop"] == "cancelled":
                stopped.add(task)
            task = None
        elif kind["type"] == "session_resumed" and "stopped_task" in kind:
            stopped.add(kind["stopped_task"])
    return stopped


def last_task_stopped(events: list[dict]) -> bool:
    """Whether the session's last task stopped before it finished."""
    tasks = [event["seq"] for event in events if event["kind"]["type"] == "user_message"]
    return bool(tasks) and tasks[-1] in stopped_tasks(events)


def uncertain_actions(events: list[dict]) -> list[dict]:
    pending = {}
    for event in events:
        kind = event["kind"]
        if kind["type"] == "tool_started":
            key = ("tool", kind["call_id"])
            pending[key] = {key: value for key, value in kind.items() if key != "type"}
            pending[key]["started_seq"] = event["seq"]
        elif kind["type"] == "tool_finished":
            pending.pop(("tool", kind["result"]["call_id"]), None)
        elif kind["type"] == "hook_started":
            pending[("hook", kind["hook_id"])] = {
                "call_id": kind["hook_id"],
                "hook_id": kind["hook_id"],
                "tool": "hook:" + kind["name"],
                "effects": ["execute"],
                "summary": kind["summary"],
                "started_seq": event["seq"],
            }
        elif kind["type"] == "hook_finished":
            pending.pop(("hook", kind["hook_id"]), None)
        elif kind["type"] == "action_outcome_unknown":
            # A client recorded this after showing the user that the outcome is
            # unknown. A resume alone (session_resumed) does not count as shown.
            action = kind["action"]
            pending.pop(("hook" if "hook_id" in action else "tool", action["call_id"]), None)
    return sorted(pending.values(), key=lambda action: action["started_seq"])


class Session:
    """One writer; fsync before side effects, closed to writes after any failed append."""

    def __init__(
        self, directory: Path | str, session_id: str | None = None, *, resume: bool = False
    ) -> None:
        self.directory = Path(directory)
        self.id = validate_session_id(session_id or new_session_id())
        self.path = self.directory / f"{self.id}.jsonl"
        self.events: list[dict] = []
        self.last_seq = 0
        self.partial_tail_saved_to: Path | None = None
        self.uncertain: list[dict] = []
        # The task this start found unfinished and recorded, by its event number.
        self.stopped_task: int | None = None
        self._poisoned = False
        # The first failed write, in words, for every later refusal to write.
        self.write_error: str | None = None
        self._file = None
        if os.path.lexists(self.directory / ("." + self.id + session_prefix.PENDING)):
            root = _open_delete_directory(self.directory)
            try:
                fcntl.flock(root, fcntl.LOCK_EX)
                session_prefix.recover_publication(root, self.id)
            finally:
                os.close(root)
        try:
            _private_dir(self.directory)
            if resume:
                fd = _open_regular(self.path, os.O_RDWR | os.O_APPEND)
                self._file = os.fdopen(fd, "r+b", buffering=0)
                _lock_writer(fd, self.id)
            else:
                # Created under a name that no listing or prune reads, and held before
                # it is published: a new session is never in the folder unlocked.
                starting = (
                    self.directory / f".{self.id}{STARTING}{os.getpid()}-{secrets.token_hex(4)}"
                )
                fd = _open_regular(starting, os.O_RDWR | os.O_APPEND | os.O_CREAT | os.O_EXCL)
                self._file = os.fdopen(fd, "r+b", buffering=0)
                try:
                    _lock_writer(fd, self.id)
                    os.link(starting, self.path, follow_symlinks=False)
                finally:
                    starting.unlink(missing_ok=True)
                _sync_directory(self.directory)
            if resume:
                data = self._file.read(MAX_LOG_BYTES + 1)
                if len(data) > MAX_LOG_BYTES:
                    raise GearFifthError("session_io", "Session log exceeds read limit")
                loaded = parse_log(data, self.path)
                self.events = loaded["events"]
                if not self.events:
                    raise nothing_saved(self.id)
                if self.events[0]["session"] != self.id:
                    raise GearFifthError("session_corrupt", "Empty or mismatched session")
                self.last_seq = self.events[-1]["seq"]
                self.uncertain = uncertain_actions(self.events)
                self.stopped_task = unfinished_task(self.events)
                if loaded["partial_tail"]:
                    self.partial_tail_saved_to = (
                        self.directory / f"{self.id}.partial-{secrets.token_hex(4)}"
                    )
                    with os.fdopen(
                        _open_regular(
                            self.partial_tail_saved_to, os.O_WRONLY | os.O_CREAT | os.O_EXCL
                        ),
                        "wb",
                    ) as out:
                        out.write(loaded["partial_tail"])
                        out.flush()
                        os.fsync(out.fileno())
                    self._file.truncate(loaded["valid_len"])
                    os.fsync(fd)
                self.append(
                    {
                        "type": "session_resumed",
                        "last_seq": self.last_seq,
                        "partial_tail": bool(loaded["partial_tail"]),
                        "uncertain": self.uncertain,
                        # The history then tells that this task never finished.
                        **(
                            {"stopped_task": self.stopped_task}
                            if self.stopped_task is not None
                            else {}
                        ),
                    }
                )
        except (OSError, GearFifthError) as error:
            self.close()
            if isinstance(error, GearFifthError):
                raise
            raise GearFifthError(
                "session_io", f"Cannot open the session log {self.path}: {_reason(error)}"
            ) from error

    def append(self, kind: dict) -> dict:
        if self._poisoned or self._file is None:
            raise GearFifthError(
                "session_io",
                f"{self.write_error}; resume to recover"
                if self.write_error
                else "Session is closed after a write error; resume to recover",
            )
        if kind.get("type") in TRANSIENT:
            raise GearFifthError("session_io", "Transient UI events do not belong in a durable log")
        # The journal never holds the key a connection sends: see hide_in_records.
        from .providers.common import redact_records

        try:
            event = {
                "v": 1,
                "session": self.id,
                "seq": self.last_seq + 1,
                "ts_ms": time.time_ns() // 1_000_000,
                "kind": copy.deepcopy(kind),
            }
            _validate_event_shape(event)
            kept = redact_records(event)
            data = (
                json.dumps(kept, ensure_ascii=False, separators=(",", ":"), allow_nan=False) + "\n"
            ).encode()
        except (ValueError, TypeError) as error:
            raise GearFifthError("session_io", f"Cannot encode event: {error}") from error
        except RecursionError:
            # Copying and encoding go by recursion; a line too deep for them is never
            # saved, so every saved line is one json can read back.
            raise GearFifthError(
                "session_io", "Cannot encode event: its values are nested too deeply"
            ) from None
        try:
            view = memoryview(data)
            while view:
                written = self._file.write(view)
                if not written:
                    raise OSError(errno.EIO, "the system wrote only part of the line")
                view = view[written:]
            if kind.get("type") in {"hook_started", "timeline_checkpoint_requested"} or (
                kind.get("type") == "tool_started"
                and any(effect != "read" for effect in kind.get("effects", []))
            ):
                os.fsync(self._file.fileno())
        except OSError as error:
            self._poisoned = True
            self.write_error = f"Cannot write the session log {self.path}: {_reason(error)}"
            raise GearFifthError("session_io", self.write_error) from error
        self.events.append(event)
        self.last_seq += 1
        return copy.deepcopy(event)

    def put_blob(self, data: bytes) -> str:
        if len(data) > MAX_BLOB_BYTES:
            raise GearFifthError("session_io", "Files over 16 MiB cannot be saved for undo")
        digest = hashlib.sha256(data).hexdigest()
        folder = self.path.with_suffix(".checkpoints")
        _private_dir(folder)
        try:
            if self.get_blob(digest) == data:
                return digest
        except GearFifthError:
            pass
        temporary = folder / f".{digest}-{secrets.token_hex(4)}"
        try:
            with os.fdopen(
                _open_regular(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL), "wb"
            ) as out:
                out.write(data)
                out.flush()
                os.fsync(out.fileno())
            os.replace(temporary, folder / digest)
            _sync_directory(folder)
        except OSError as error:
            # Without its undo copy the change is not made; the reason is in words.
            raise GearFifthError(
                "session_io", f"Cannot save the undo copy in {folder}: {_reason(error)}"
            ) from error
        finally:
            temporary.unlink(missing_ok=True)
        return digest

    def get_blob(self, digest: str, *, max_bytes: int = MAX_BLOB_BYTES) -> bytes:
        return read_blob(self.path, digest, max_bytes=max_bytes)

    def close(self) -> None:
        if self._file is not None:
            self._file.close()
            self._file = None

    def __enter__(self) -> Session:
        return self

    def __exit__(self, *args: object) -> None:
        self.close()


def read_blob(session_path: Path, digest: str, *, max_bytes: int = MAX_BLOB_BYTES) -> bytes:
    """Read one immutable checkpoint without a live session or file handle."""
    if type(max_bytes) is not int or not 0 <= max_bytes <= MAX_BLOB_BYTES:
        raise GearFifthError("invalid_arguments", "Invalid checkpoint read limit")
    if not re.fullmatch(r"[0-9a-f]{64}", digest):
        raise GearFifthError("session_corrupt", "Invalid checkpoint content hash")
    path = session_path.with_suffix(".checkpoints") / digest
    if path.parent.is_symlink():
        raise GearFifthError("session_io", "Checkpoint directory must not be a symlink")
    try:
        with os.fdopen(_open_regular(path, os.O_RDONLY), "rb") as source:
            data = source.read(max_bytes + 1)
    except FileNotFoundError:
        try:
            # The immutable link belongs to this timeline even after deletion of its source.
            data = session_prefix.read_backup(session_path, digest, max_bytes, MAX_BLOB_BYTES)
        except OSError as error:
            raise GearFifthError(
                "session_io", f"Cannot read the undo copy {path}: {_reason(error)}"
            ) from error
    except OSError as error:
        raise GearFifthError(
            "session_io", f"Cannot read the undo copy {path}: {_reason(error)}"
        ) from error
    if len(data) > max_bytes and max_bytes < MAX_BLOB_BYTES:
        raise GearFifthError("output_limit", "Checkpoint exceeds the inspection read limit")
    if len(data) > MAX_BLOB_BYTES or hashlib.sha256(data).hexdigest() != digest:
        raise GearFifthError("session_corrupt", "Saved file content is damaged")
    return data


def has_blob(session_path: Path, digest: str) -> bool:
    """Check both private and inherited stores without loading large files in undo preflight."""
    try:
        read_blob(session_path, digest, max_bytes=0)
    except GearFifthError as error:
        return error.code == "output_limit"  # A nonempty copy was found.
    return True  # A valid empty copy was found.


SessionLog = Session


def fork_session(directory: Path | str, parent: str, after_task: int | None = None) -> dict:
    return fork_into(directory, parent, after_task, new_session_id())


class CheckpointBoundary:
    """Track pending work from ordered journal events, including unstarted batch siblings."""

    def __init__(self):
        self.task = False
        self.calls: set[str] = set()
        self.running: set[str] = set()
        self.hooks: set[str] = set()
        self.approvals: set[str] = set()

    @property
    def idle(self):
        return not (self.task or self.calls or self.running or self.hooks or self.approvals)

    def observe(self, kind: dict, seq: int) -> bool:
        """Apply one event and return whether a fork can safely end at this event."""
        name = kind["type"]
        if name == "user_message":
            self.task = True
        elif name == "assistant_message":
            self.calls.update(b["id"] for b in kind["content"] if b.get("type") == "tool_use")
        elif name == "tool_call_requested":
            self.calls.add(kind["call"]["id"])
        elif name == "tool_started":
            self.running.add(kind["call_id"])
        elif name == "tool_finished":
            call = kind["result"]["call_id"]
            self.running.discard(call)
            self.calls.discard(call)
        elif name in {"tool_call_rejected", "plan_updated"}:
            self.calls.discard(kind["call_id"])
        elif name == "hook_started":
            self.hooks.add(kind["hook_id"])
        elif name == "hook_finished":
            self.hooks.discard(kind["hook_id"])
        elif name == "approval_requested":
            self.approvals.add(kind["request"]["id"])
        elif name == "approval_resolved":
            self.approvals.discard(kind["request_id"])
        elif name == "action_outcome_unknown":
            action = kind["action"]
            if "hook_id" in action:
                self.hooks.discard(action["hook_id"])
            else:
                self.running.discard(action["call_id"])
                self.calls.discard(action["call_id"])
        elif name in {"turn_ended", "session_resumed", "session_forked"}:
            self.task = False
            self.calls.clear()  # Unstarted calls were abandoned with the original task.
            self.approvals.clear()
        if self.running or self.hooks or self.calls or self.approvals:
            return False
        if name in {
            "tool_finished",
            "tool_call_rejected",
            "plan_updated",
            "hook_finished",
            "result_shortened",
            "task_held",
            "turn_ended",
        }:
            return True
        return not self.task and (
            (name == "session_started" and seq == 1)
            or name
            in {
                "session_forked",
                "session_resumed",
                "policy_changed",
                "hold_rules_changed",
                "model_changed",
                "mode_changed",
                "teams_changed",
                "automatic_memory_changed",
                "action_outcome_unknown",
                "files_restored",
                "conversation_rewound",
                "timeline_checkpoint_requested",
            }
        )


def safe_checkpoint(events: list[dict], seq: int) -> bool:
    """Replay the same pending-work checks used by the live timeline recorder."""
    if type(seq) is not int or not 1 <= seq <= len(events) or events[seq - 1]["seq"] != seq:
        return False
    boundary = CheckpointBoundary()
    for index in range(seq):
        event = events[index]
        safe = boundary.observe(event["kind"], event["seq"])
    return safe


def _fork_policy(prefix, *sources):
    from .runtime_settings import APPROVAL_RANKS, recorded_policy, stricter_isolation

    def strict(events):
        return next(
            (
                e["kind"]["strict"]
                for e in reversed(events)
                if e["kind"]["type"] in {"session_started", "policy_changed"}
                and isinstance(e["kind"].get("strict"), bool)
            ),
            False,
        )

    def effective_outer(current, prior):
        setting = prior if current["enforcement"].get("kind") == "os" else current
        return {k: setting[k] for k in ("approval", "enforcement")} if setting else None

    def intersect(left, right):
        return {
            "approval": min(left["approval"], right["approval"], key=APPROVAL_RANKS.__getitem__),
            "enforcement": stricter_isolation(left["enforcement"], right["enforcement"]),
        }

    then, previous_outer = recorded_policy(prefix)
    permissions = {k: then[k] for k in ("approval", "enforcement")}
    previous_outer = effective_outer(then, previous_outer)
    outer = previous_outer
    earlier = strict(prefix)
    required = earlier
    revision = 0
    for source in sources:
        now, fallback = recorded_policy(source)
        permissions = intersect(permissions, now)
        current_outer = effective_outer(now, fallback)
        outer = (
            intersect(outer, current_outer)
            if outer is not None and current_outer is not None
            else None
        )
        required = required or strict(source)
        revision = max(
            revision,
            max(
                (
                    e["kind"]["revision"]
                    for e in source
                    if e["kind"]["type"] == "policy_changed" and type(e["kind"]["revision"]) is int
                ),
                default=0,
            ),
        )
    fallback = {}
    if permissions["enforcement"].get("kind") == "os" and previous_outer != outer:
        fallback["checkpoint_fallback"] = outer
    if (
        not fallback
        and required == earlier
        and permissions["approval"] == then["approval"]
        and permissions["enforcement"] == then["enforcement"]
    ):
        return None
    return {
        "type": "policy_changed",
        "revision": revision + 1,
        "by": "system",
        **permissions,
        "summary": "Inherited checkpoint permissions",
        **({"strict": True} if required else {}),
        **fallback,
    }


def fork_checkpoint(
    directory: Path | str,
    parent: str,
    seq: int,
    child: str,
    *,
    workspace: Path | str | None = None,
    requested_from: str | None = None,
) -> dict:
    """Publish an exact, independent fork. Old files, messages and tool results are shared."""
    directory = Path(directory)
    source = directory / f"{validate_session_id(parent)}.jsonl"
    destination = directory / f"{validate_session_id(child)}.jsonl"
    history = destination.with_suffix(".history")
    temporary = directory / ("." + child + session_prefix.PENDING)
    root = None
    staged = created = published = False
    try:
        root = _open_delete_directory(directory)
        fcntl.flock(root, fcntl.LOCK_EX)
        session_prefix.recover_publication(root, child)
        if any(
            os.path.lexists(p)
            for p in (destination, history, destination.with_suffix(".checkpoints"))
        ):
            raise GearFifthError("session_io", "Fork destination already exists")
        events = load(source)["events"]
        if (
            not events
            or events[0]["session"] != parent
            or events[0]["kind"]["type"] != "session_started"
        ):
            raise GearFifthError(
                "session_corrupt", "Parent log is empty or belongs to another session"
            )
        if not safe_checkpoint(events, seq):
            raise GearFifthError(
                "invalid_arguments", "Checkpoint must be at a completed action or idle boundary"
            )
        prefix = events[:seq]
        sources = [events]
        if requested_from is not None and requested_from != parent:
            requester = load(directory / f"{validate_session_id(requested_from)}.jsonl")["events"]
            if (
                not requester
                or requester[0]["session"] != requested_from
                or requester[0]["kind"]["type"] != "session_started"
            ):
                raise GearFifthError("session_corrupt", "Requesting session has no valid start")
            sources.append(requester)
        policy = _fork_policy(prefix, *sources)
        source_workspace = prefix[0]["kind"]["workspace"]
        start = {**prefix[0], "session": child, "kind": {**prefix[0]["kind"]}}
        if workspace is not None:
            start["kind"]["workspace"] = str(Path(workspace).resolve(strict=False))
        task = next(
            (e["seq"] for e in reversed(prefix) if e["kind"]["type"] == "user_message"), None
        )
        kinds = []
        if unfinished_task(prefix) is not None:
            kinds.append({"type": "turn_ended", "stop": "cancelled"})
        kinds.append(
            {"type": "session_forked", "from": parent, "after_task": task, "parent_seq": seq}
        )
        if policy is not None:
            kinds.append(policy)
        missing = []

        def backups():
            hashes = {
                f["before"]
                for event in prefix
                if event["kind"]["type"] == "checkpoint_saved"
                for f in event["kind"]["files"]
                if f.get("before")
                and session_prefix.workspace_relative(f["path"], source_workspace) is not None
            }
            for digest in sorted(hashes):
                try:
                    data = read_blob(source, digest)
                except GearFifthError:
                    missing.append(digest)
                else:
                    yield digest, data

        os.close(_open_regular(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL))
        staged = True
        history.mkdir(mode=0o700)
        created = True
        marker = session_prefix.write_prefix(history, prefix, source_workspace, child, backups())
        now = time.time_ns() // 1_000_000
        with os.fdopen(_open_regular(temporary, os.O_WRONLY), "wb") as output:
            output.write(session_prefix.encode(start) + b"\n" + marker)
            for number, kind in enumerate(kinds, seq + 1):
                event = {"v": 1, "session": child, "seq": number, "ts_ms": now, "kind": kind}
                _validate_event_shape(event)
                output.write(session_prefix.encode(event) + b"\n")
            output.flush()
            os.fsync(output.fileno())
        _sync_directory(history)
        _sync_directory(directory / session_prefix.STORE)
        os.link(temporary, destination, follow_symlinks=False)
        published = True
        _sync_directory(directory)
        return {"id": child, "after_task": task, "parent_seq": seq, "missing_blobs": missing}
    except OSError as error:
        raise GearFifthError(
            "session_io", f"Cannot fork session {parent} into {destination}: {_reason(error)}"
        ) from error
    except (ValueError, TypeError, KeyError, RecursionError) as error:
        raise GearFifthError(
            "session_corrupt", f"Invalid checkpoint records in session {parent}"
        ) from error
    finally:
        try:
            if created and not published:
                names = session_prefix.inspect_links(root, child)
                session_prefix.remove_links(root, child, names)
            if staged:
                temporary.unlink(missing_ok=True)
        finally:
            if root is not None:
                os.close(root)


def fork_into(directory: Path | str, parent: str, after_task: int | None, child: str) -> dict:
    """Publish a complete log with a no-overwrite hard link after saving its blobs."""
    directory = Path(directory)
    source = directory / f"{validate_session_id(parent)}.jsonl"
    events = load(source)["events"]
    if not events or events[0]["session"] != parent:
        raise GearFifthError("session_corrupt", "Parent log is empty or belongs to another session")
    destination = directory / f"{validate_session_id(child)}.jsonl"
    blob_dir = destination.with_suffix(".checkpoints")
    if (
        destination.exists()
        or destination.is_symlink()
        or blob_dir.exists()
        or blob_dir.is_symlink()
    ):
        raise GearFifthError("session_io", "Fork destination already exists")
    task, choices = None, []
    for event in events:
        if event["kind"]["type"] == "user_message":
            task = event["seq"]
        elif event["kind"]["type"] == "turn_ended" and task is not None:
            choices.append((task, event["seq"]))
    eligible = [choice for choice in choices if after_task is None or choice[0] == after_task]
    if not eligible:
        raise GearFifthError("invalid_arguments", "No finished task to fork")
    task, end = eligible[-1]
    copied = [{**event, "session": child} for event in events[:end]]
    copied.append(
        {
            "v": 1,
            "session": child,
            "seq": end + 1,
            "ts_ms": time.time_ns() // 1_000_000,
            "kind": {
                "type": "session_forked",
                "from": parent,
                "after_task": task,
                "parent_seq": end,
            },
        }
    )
    encoded = b"".join(
        json.dumps(event, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode()
        + b"\n"
        for event in copied
    )
    parse_log(encoded, destination)
    hashes = {
        checkpoint["before"]
        for event in copied
        if event["kind"]["type"] == "checkpoint_saved"
        for checkpoint in event["kind"]["files"]
        if checkpoint.get("before")
    }
    temporary = directory / f".{child}.forking-{secrets.token_hex(4)}"
    created_blobs, linked, missing = False, False, []
    written_blobs: list[Path] = []
    try:
        _private_dir(directory)
        with os.fdopen(
            _open_regular(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL), "wb"
        ) as output:
            output.write(encoded)
            output.flush()
            os.fsync(output.fileno())
        if hashes:
            blob_dir.mkdir(mode=0o700)
            created_blobs = True
        for digest in sorted(hashes):
            try:
                data = read_blob(source, digest)
            except (OSError, GearFifthError):
                missing.append(digest)
                continue
            target = blob_dir / digest
            with os.fdopen(
                _open_regular(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL), "wb"
            ) as output:
                written_blobs.append(target)
                output.write(data)
                output.flush()
                os.fsync(output.fileno())
        if hashes:
            _sync_directory(blob_dir)
        os.link(temporary, destination, follow_symlinks=False)
        linked = True
        _sync_directory(directory)
        return {"id": child, "after_task": task, "parent_seq": end, "missing_blobs": missing}
    except OSError as error:
        raise GearFifthError(
            "session_io", f"Cannot fork session {parent} into {destination}: {_reason(error)}"
        ) from error
    finally:
        temporary.unlink(missing_ok=True)
        if not linked and created_blobs:
            for blob in written_blobs:
                blob.unlink(missing_ok=True)
            blob_dir.rmdir()


def _open_delete_directory(path: Path) -> int:
    """Pin storage directories, allowing only macOS's root-owned system aliases."""
    path = path.absolute()
    if ".." in path.parts:
        raise GearFifthError("session_io", "Session deletion requires a direct storage path")
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    fd = os.open(path.anchor, flags)
    try:
        components = list(path.parts[1:])
        if sys.platform == "darwin" and components and components[0] in {"var", "tmp"}:
            alias = components[0]
            info = os.stat(alias, dir_fd=fd, follow_symlinks=False)
            if (
                stat.S_ISLNK(info.st_mode)
                and info.st_uid == 0
                and os.readlink(alias, dir_fd=fd) in {f"private/{alias}", f"/private/{alias}"}
            ):
                # tempfile and HOME commonly retain /var or /tmp on macOS.
                # Canonicalize only these fixed OS aliases; every user storage
                # component still opens with O_NOFOLLOW, including .gearfifth.
                components[:1] = ["private", alias]
        for component in components:
            following = os.open(component, flags, dir_fd=fd)
            os.close(fd)
            fd = following
        info = os.fstat(fd)
        if info.st_uid != os.getuid() or info.st_mode & 0o022:
            raise GearFifthError(
                "session_io", "Session storage must be owned and not writable by others"
            )
        return fd
    except BaseException:
        os.close(fd)
        raise


def _inspect_session_tree(parent: int, name: str, counts: list[int], depth=0) -> bool:
    """Reject unsafe entries before removing any log, checkpoint or team data."""
    try:
        info = os.stat(name, dir_fd=parent, follow_symlinks=False)
    except FileNotFoundError:
        return False
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o022:
        raise GearFifthError("session_io", "Refusing an unsafe or symlink session data directory")
    if depth > 128 or counts[2] >= 100_000:
        raise GearFifthError("session_io", "Session data exceeds deletion traversal limits")
    fd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
    try:
        actual = os.fstat(fd)
        if (actual.st_dev, actual.st_ino) != (info.st_dev, info.st_ino):
            raise GearFifthError("session_io", "Session data changed during deletion inspection")
        for child in os.listdir(fd):
            counts[2] += 1
            if counts[2] > 100_000:
                raise GearFifthError("session_io", "Session data exceeds deletion traversal limits")
            entry = os.stat(child, dir_fd=fd, follow_symlinks=False)
            if stat.S_ISDIR(entry.st_mode):
                _inspect_session_tree(fd, child, counts, depth + 1)
            elif (
                stat.S_ISREG(entry.st_mode) and entry.st_uid == os.getuid() and entry.st_nlink == 1
            ):
                counts[0] += 1
                counts[1] += entry.st_size
            else:
                raise GearFifthError(
                    "session_io", "Refusing a linked or nonregular session data entry"
                )
        return True
    finally:
        os.close(fd)


def delete_session(directory: Path | str, session_id: str) -> dict:
    """Remove an idle session's log, checkpoints and private team copies together."""
    directory = Path(directory)
    result = _delete_session(directory, session_id)
    # The timeline database has its own transaction. It must acquire its locks
    # after releasing the journal, as it may inspect other surviving sessions.
    if (directory / "timelines" / "index.sqlite3").is_file():
        from .timelines import prune_deleted_session

        prune_deleted_session(directory, session_id)
    return result


def _delete_session(directory: Path, session_id: str) -> dict:
    identifier = validate_session_id(session_id)
    root = fd = teams = None
    try:
        if not shutil.rmtree.avoids_symlink_attacks:
            raise GearFifthError("session_io", "Safe session tree deletion is unavailable")
        root = _open_delete_directory(Path(directory))
        fcntl.flock(root, fcntl.LOCK_EX)
        session_prefix.recover_publication(root, identifier)
        name = f"{identifier}.jsonl"
        fd = os.open(name, os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=root)
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1:
            raise GearFifthError("session_io", "Refusing an unsafe session file")
        _lock_writer(fd, identifier)
        counts = [1, info.st_size, 0]
        checkpoints = _inspect_session_tree(root, f"{identifier}.checkpoints", counts)
        sdk_output = _inspect_session_tree(root, f"{identifier}.sdk-output", counts)
        history = session_prefix.inspect_links(root, identifier)
        try:
            teams = os.open("teams", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=root)
        except FileNotFoundError:
            pass
        if teams is not None:
            authority = os.fstat(teams)
            if authority.st_uid != os.getuid() or authority.st_mode & 0o022:
                raise GearFifthError("session_io", "Refusing unsafe team storage")
        team_state = teams is not None and _inspect_session_tree(teams, identifier, counts)
        # Both trees are checked while holding the original session writer lock.
        # fd-based rmtree never follows an entry replaced by an outside symlink.
        if checkpoints:
            shutil.rmtree(f"{identifier}.checkpoints", dir_fd=root)
        if sdk_output:
            shutil.rmtree(f"{identifier}.sdk-output", dir_fd=root)
        if history is not None:
            files, size = session_prefix.remove_links(root, identifier, history)
            counts[0] += files
            counts[1] += size
        if team_state:
            shutil.rmtree(identifier, dir_fd=teams)
            os.fsync(teams)
        current = os.stat(name, dir_fd=root, follow_symlinks=False)
        if (current.st_dev, current.st_ino) != (info.st_dev, info.st_ino):
            raise GearFifthError("session_io", "Session file changed during deletion")
        os.unlink(name, dir_fd=root)
        os.fsync(root)
        return {"files": counts[0], "bytes": counts[1]}
    except FileNotFoundError as error:
        raise GearFifthError(
            "session_io", f'No saved session "{identifier}"; gearfifth sessions lists them'
        ) from error
    except OSError as error:
        raise GearFifthError(
            "session_io", f"Cannot delete session {identifier}: {_reason(error)}"
        ) from error
    finally:
        for descriptor in (teams, fd, root):
            if descriptor is not None:
                os.close(descriptor)
