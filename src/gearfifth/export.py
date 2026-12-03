"""Readable transcripts and byte-faithful, terminal-safe JSONL exports."""

from __future__ import annotations

import errno
import json
import os
import re
import tempfile
from pathlib import Path

from .approval_review import display_path
from .presentation import SESSION_SCOPE, sandbox_place, sanitize, session_answer
from .protocol import STOPPED_TASK, GearFifthError

PREVIEW_LINES = 40
PREVIEW_BYTES = 16 * 1024


def create_file(path: Path, text: str) -> None:
    """Publish a complete private export without replacing another writer's file."""
    if os.path.lexists(path):
        raise FileExistsError(errno.EEXIST, os.strerror(errno.EEXIST), path)
    with tempfile.NamedTemporaryFile(
        mode="w", encoding="utf-8", dir=path.parent, prefix=".gearfifth-export-"
    ) as pending:
        pending.write(text)
        pending.flush()
        try:
            os.link(pending.name, path, follow_symlinks=False)
            return
        except OSError as error:
            if error.errno not in {errno.ENOSYS, errno.EOPNOTSUPP, errno.EPERM, errno.ENOTSUP}:
                raise
    # Filesystems such as FAT cannot publish a hard link. Keep exclusive creation
    # there, with the same file permissions as the staged export.
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as file:
        file.write(text)


def _hidden(events: list[dict]) -> list[dict]:
    """The events without the saved keys and MCP sign-ins, or a key this process sends,
    as ``<redacted>``; a journal written before one was saved can hold it."""
    from .credentials import hide_saved_keys
    from .mcp_auth import hide_sign_ins
    from .providers.common import redact_records

    hide_saved_keys()
    hide_sign_ins()
    return redact_records(events)


def jsonl(events: list[dict]) -> str:
    events = _hidden(events)
    return "".join(json.dumps(event, ensure_ascii=True, allow_nan=False) + "\n" for event in events)


def tool_trace(identifier: str, events: list[dict], steps: list[int] | None = None) -> str:
    """Export numbered tool outcomes without copying prompt, arguments or result text."""
    from .activity_timeline import _result
    from .details import EVENTS

    wanted = set(steps or ())
    missing = wanted.copy()
    names = {}
    task = 0
    rows = []
    for event in events:
        kind = event["kind"]
        name = kind["type"]
        if name == "user_message":
            task += 1
        elif name == "tool_call_requested":
            call = kind.get("call")
            if isinstance(call, dict) and isinstance(call.get("id"), str):
                names[call["id"]] = (task, call.get("name"))
        elif name == "tool_started":
            call_id = kind["call_id"]
            started_task, requested = names.get(call_id, (task, None))
            names[call_id] = (started_task, kind.get("tool") or requested)
        elif name in EVENTS:
            result = kind["result"]
            helper = name == "helper_tool_finished"
            if helper:
                number = names.get(kind["parent_call_id"], (task, None))[0]
                tool = kind["call"].get("name")
            else:
                number, tool = names.pop(result["call_id"], (task, None))
            seq = event["seq"]
            if wanted and seq not in wanted:
                continue
            missing.discard(seq)
            mark, description, _ = _result(result)
            status = "timed out" if description == "timed out" else mark or result["status"]
            code = result.get("exit_code")
            rows.append(
                {
                    "seq": seq,
                    "task": number or "unknown",
                    "scope": "helper" if helper else "main",
                    "tool": tool or "unknown",
                    "status": status,
                    "exit": code if type(code) is int else None,
                }
            )
    if missing:
        numbers = ", ".join(str(seq) for seq in sorted(missing))
        raise GearFifthError("invalid_arguments", f"No recorded tool result at step {numbers}")
    # Register and redact secrets on the projected metadata only. Raw payloads can be large.
    record = _hidden([{"session": identifier, "rows": rows}])[0]
    lines = [f"# Tool trace for {_label(record['session'], 128)}", ""]
    for row in record["rows"]:
        line = (
            f"- Step {row['seq']} · task {row['task']} · {row['scope']} · "
            f"{_label(row['tool'], 64)} · {row['status']}"
        )
        if row["exit"] is not None:
            line += f" · exit {row['exit']}"
        lines.append(line)
    if not rows:
        lines.append("No completed tool steps were recorded.")
    return "\n".join(lines) + "\n"


def _code(text: str) -> str:
    text = sanitize(text)
    longest = max((len(match[0]) for match in re.finditer(r"`+", text)), default=2)
    fence = "`" * max(3, longest + 1)
    return f"{fence}\n{text}\n{fence}"


def _label(value, limit: int = 256) -> str:
    """Keep untrusted metadata bounded and literal within one Markdown line."""
    text = value if isinstance(value, str) else str(value) if type(value) is int else "unknown"
    text = text[:limit] + ("…" if len(text) > limit else "")
    text = sanitize(text, exact=True).replace("\n", "\\n").replace("\t", "\\t")
    return re.sub(r"([\\`*_{}\[\]()#+.!|<>~])", r"\\\1", text)


def _preview(text: str) -> tuple[str, bool]:
    """Bound escaped preview text without splitting or copying the entire result."""
    chunks, used, lines, consumed = [], 0, 0, 0
    for char in text:
        shown = sanitize(char, exact=True)
        size = len(shown.encode("utf-8"))
        if used + size > PREVIEW_BYTES or lines >= PREVIEW_LINES:
            break
        chunks.append(shown)
        used += size
        consumed += 1
        lines += char == "\n"
    return "".join(chunks), consumed < len(text)


def _evidence(event: dict, requests: dict, summaries: dict) -> list[str]:
    kind, result = event["kind"], event["kind"]["result"]
    identifier = result["call_id"]
    request = requests.get(identifier, {}) if isinstance(identifier, str) else {}
    helper = kind["type"] == "helper_tool_finished"
    call = kind.get("call") if helper else request.get("call")
    call = call if isinstance(call, dict) else {}
    workflow = request.get("workflow")
    scope = "Parent"
    if helper:
        scope = "Subagent of call " + _label(kind.get("parent_call_id"), 64)
    elif isinstance(workflow, dict):
        parent, step = workflow.get("call_id"), workflow.get("step")
        if isinstance(parent, str) and workflow.get("kind") == "tdd":
            scope = "TDD run after call " + _label(parent, 64)
        elif isinstance(parent, str) and isinstance(step, str):
            scope = "Workflow " + _label(parent, 64) + " · step " + _label(step, 64)
    title = (
        f"### {scope} · tool {_label(call.get('name', 'tool'), 64)}"
        f" · call {_label(identifier, 64)} · event {_label(event.get('seq'), 24)}"
    )
    summary = summaries.get(identifier) if isinstance(identifier, str) else None
    parts = [title, f"Status: {_label(result['status'], 32)}"]
    if summary:
        # A summary's first line names the action; the lines after it, such as a
        # write's diff, are shown as recorded, in a block of their own.
        first, _, rest = summary.partition("\n") if isinstance(summary, str) else (summary, "", "")
        parts.append("Action: " + _label(first))
        # The line of what s allows belonged to the question: it is named in the words
        # of the answer that offered it.
        lines = rest.split("\n")
        rest = "\n".join(line for line in lines if not line.startswith(SESSION_SCOPE))
        for line in lines:
            if line.startswith(SESSION_SCOPE):
                parts.append("Offered: " + _label(session_answer(line)))
        if rest.strip():
            parts.append(_code(_preview(rest)[0]))
    if helper and isinstance(kind.get("model_output"), str):
        reference = kind.get("refers_to")
        parts.append(
            "The subagent's context used shortened text"
            + (" referring to call " + _label(reference, 64) if isinstance(reference, str) else "")
            + ". The saved tool output is shown below."
        )
    if result.get("truncated"):
        parts.append(
            "Tool capture was truncated; omitted source content is not present in this record."
        )
    text = result.get("output", "")
    if not isinstance(text, str):
        parts.append("Recorded output has an unsupported legacy format; inspect the JSONL record.")
        return parts
    preview, clipped = _preview(text)
    parts.append(_code(preview) if preview else "[Empty recorded output]")
    if clipped:
        parts.append(
            f"Export preview clipped at {PREVIEW_LINES} lines or {PREVIEW_BYTES} UTF-8 bytes. "
            "Complete recorded output remains in JSONL"
            + (f" or /details {event['seq']}" if type(event.get("seq")) is int else "")
            + "."
        )
    return parts


def _approval(kind: dict) -> str:
    """The permissions, Ask, Auto or Sandbox, with where commands run, as a session start
    or switch recorded them, in the words of /status. Any approval in the OS sandbox is
    Sandbox."""
    approval = kind.get("approval")
    isolation = kind.get("enforcement") if isinstance(kind.get("enforcement"), dict) else {}
    words = {"auto": "Auto", "remember": "Ask", "always": "Ask, every time"}
    if isolation.get("kind") == "os":
        network = "on" if isolation.get("network") else "off"
        return f"Sandbox ({sandbox_place(isolation)}, network {network})"
    return f"{words.get(approval, _label(approval, 32))} (commands run on this machine)"


# Stands for a resume marker until the transcript is joined; see markdown().
_RESUMED = object()


def markdown(events: list[dict]) -> str:
    """Render scoped evidence previews; the complete transcript size is not capped."""
    events = _hidden(events)
    parts, task, summaries, requests = [], 0, {}, {}
    workspace = None
    for event in events:
        kind = event["kind"]
        name = kind["type"]
        if name == "session_started":
            model = kind.get("model", {})
            if isinstance(kind.get("workspace"), str) and kind["workspace"]:
                workspace = Path(kind["workspace"])
            parts.extend(
                [
                    f"# Gear Fifth session {event['session']}",
                    f"Folder: {sanitize(str(kind.get('workspace', '')))}\n\n"
                    f"Model: {model.get('provider', '')}/{model.get('model', '')}\n\n"
                    f"Mode: {kind.get('mode', '')}\n\n"
                    f"Permissions: {_approval(kind)}",
                ]
            )
        elif name == "user_message":
            task += 1
            text = kind.get("text", "").strip()
            parts.append(f"## Task {task}: {sanitize(text.splitlines()[0] if text else '')}")
            if "\n" in text:
                parts.append(_code(text))
            for attachment in kind.get("attachments", []):
                parts.append(f"Attached: {sanitize(str(attachment.get('path', attachment)))}")
        elif name == "user_steering":
            parts.append("### User correction\n\n" + _code(kind["text"]))
        elif name == "team_message":
            parts.append(
                "### User correction to "
                + ", ".join(kind["workers"])
                + "\n\n"
                + _code(kind["text"])
            )
        elif name == "assistant_message":
            parts.extend(
                sanitize(block["text"])
                for block in kind.get("content", [])
                if block.get("type") == "text" and block.get("text", "").strip()
            )
        elif name == "tool_call_requested":
            call = kind.get("call")
            if isinstance(call, dict) and isinstance(call.get("id"), str):
                requests[call["id"]] = {
                    "call": {"name": call.get("name")},
                    "workflow": kind.get("workflow"),
                }
        elif name == "tool_started":
            if isinstance(kind.get("call_id"), str):
                summaries[kind["call_id"]] = kind.get("summary", kind.get("tool", "tool"))
        elif name in {"tool_finished", "helper_tool_finished"}:
            parts.extend(_evidence(event, requests, summaries))
        elif name == "mode_changed":
            parts.append(f"_Mode changed to {kind.get('to')}._")
        elif name == "policy_changed" and "approval" in kind:
            # Which commands ran without a question: those after a switch to Auto.
            changed = "Switched to" if kind.get("by", "user") == "user" else "Continued on"
            parts.append(f"_{changed} {_approval(kind)}._")
        elif name == "model_changed":
            chosen = kind.get("to") or {}
            parts.append(
                f"_Model changed to {_label(chosen.get('provider'))}/"
                f"{_label(chosen.get('model'))}._"
            )
        elif name == "session_resumed":
            if "stopped_task" in kind:
                # The task before it never ended: Gear Fifth stopped during it.
                parts.append(f"_{STOPPED_TASK}._")
            parts.append(_RESUMED)
            for action in kind.get("uncertain", []):
                parts.append(
                    f"- Outcome unknown, not run again: {sanitize(action.get('summary', ''))}"
                )
        elif name == "session_forked":
            # The copied conversation ends with the task the fork was made after.
            parts.append(f"_Forked from {kind.get('from')} after task {task}._")
        elif name == "turn_ended":
            parts.append(f"_Task {kind.get('stop', 'ended')}._")
        elif name == "files_restored":
            files = kind.get("files") if isinstance(kind.get("files"), list) else []
            shown = (_label(display_path(path, workspace)) for path in files)
            parts.append("_Files restored: " + ", ".join(shown) + "._")
        elif name == "conversation_rewound":
            parts.append("_Conversation rewound; files were not changed._")
        elif name == "conversation_compacted":
            parts.append("_Conversation compacted._")
    # A resume marker is written only when something follows it before the next
    # one: resuming and leaving without a task adds nothing to the transcript.
    shown = [
        "_Resumed session._" if part is _RESUMED else part
        for index, part in enumerate(parts)
        if part is not _RESUMED or (index + 1 < len(parts) and parts[index + 1] is not _RESUMED)
    ]
    return "\n\n".join(shown) + "\n"
