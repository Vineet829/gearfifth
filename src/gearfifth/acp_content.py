"""ACP v1 content and event adaptation; execution stays in the shared runtime."""

from __future__ import annotations

import json
import re
from pathlib import Path
from urllib.parse import unquote, urlsplit

from .approval_review import display_path
from .modes import current_mode, protocol_modes
from .presentation import (
    MID_TASK_SUMMARY,
    approval_answer,
    asked_action,
    attachment_note,
    compaction_failure_notice,
    failure_line,
    note_text,
    retry_notice,
    sandbox_lines,
    sanitize,
)
from .protocol import STOPPED_TASK, GearFifthError
from .server import MAX_REQUEST, string
from .terminal_style import fit_text

# The modes an ACP client may choose, from the mode table.
MODES = [
    {"id": mode.name, "name": mode.title, "description": mode.summary} for mode in protocol_modes()
]


def prompt_text(blocks) -> str:
    """Resource links remain references. Their contents need normal tool reads."""
    if not isinstance(blocks, list) or not 1 <= len(blocks) <= 100:
        raise GearFifthError("invalid_arguments", "A prompt needs 1–100 content blocks")
    parts = []
    for block in blocks:
        if not isinstance(block, dict):
            raise GearFifthError("invalid_arguments", "Invalid prompt content")
        kind = block.get("type")
        if kind == "text":
            parts.append(string(block, "text", nonempty=False))
        elif kind == "resource_link":
            uri = string(block, "uri", maximum=8192)
            name = string(block, "name", maximum=4096)
            parsed = urlsplit(uri)
            reference = (
                unquote(parsed.path) if parsed.scheme == "file" and not parsed.netloc else uri
            )
            parts.append(
                "Referenced resource (read through normal tools if needed):\n"
                + json.dumps({"name": name, "reference": reference}, ensure_ascii=False)
            )
        else:
            raise GearFifthError(
                "invalid_arguments",
                "Gear Fifth ACP accepts text and resource links; embedded, image and audio content are not negotiated",
            )
    text = "\n\n".join(parts)
    if not text.strip() or len(text.encode()) > MAX_REQUEST:
        raise GearFifthError("invalid_arguments", "Prompt is empty or exceeds 1 MiB")
    return text


def shown_text(text: str) -> str:
    """Gear Fifth's own lines and the exact action text: the terminal's escapes.

    Control and invisible formatting characters, a lone carriage return included,
    become visible escapes (``sanitize(..., exact=True)``), so an editor shows
    what will run and cannot be steered by escape sequences or reordering marks.
    """
    return sanitize(str(text), exact=True)


def model_text(text: str) -> str:
    """The model's reply and the user's own messages, as the terminal shows them:
    colour codes removed, a lone carriage return as a line break and other control
    characters as escapes. They stay Markdown: ACP Content, "Text content", says
    clients should render text as Markdown, and a reply is written to be rendered."""
    return sanitize(str(text))


_MARKDOWN = re.compile(r"([\\`*_\[\]<>~&|])")


def markdown_text(text: str) -> str:
    """Text holding data (a path, a command, a reason) for a field an editor renders
    as Markdown (ACP Content, "Text content": clients should render text as
    Markdown). Controls are escaped as the terminal escapes them, then everything
    that can start Markdown is backslash-escaped, which CommonMark allows for any
    ASCII punctuation: code spans, emphasis, links and images, HTML, strikethrough,
    tables and entities anywhere; headings, lists, quotes and rules at a line's
    start; and web addresses, which GitHub-style Markdown links without brackets."""
    text = _MARKDOWN.sub(r"\\\1", shown_text(text))
    text = text.replace("://", "\\://").replace("www.", "www\\.").replace("@", "\\@")
    lines = []
    for line in text.split("\n"):
        line = re.sub(r"^(\s*)([#+=-])", r"\1\\\2", line)
        line = re.sub(r"^(\s*\d+)([.)])", r"\1\\\2", line)
        lines.append(line)
    return "\n".join(lines)


def one_line(text: str) -> str:
    return text.replace("\n", "\\n").replace("\t", "\\t")


def literal(text: str, *, exact: bool = False) -> str:
    """Tool output, command output or an exact action as literal text: escaped,
    inside a code fence longer than any backtick run in it, so an editor that
    renders Markdown shows the characters as they are. ``exact`` keeps the
    terminal's exact escapes (a lone carriage return as ``\\x0d``)."""
    text = shown_text(text) if exact else sanitize(str(text))
    longest = max((len(run) for run in re.findall(r"`+", text)), default=0)
    fence = "`" * max(3, longest + 1)
    return f"{fence}\n{text}\n{fence}" if text else ""


def text_update(text: str, *, user=False, message_id=None) -> dict:
    return {
        "sessionUpdate": "user_message_chunk" if user else "agent_message_chunk",
        "content": {"type": "text", "text": text},
        **({"messageId": message_id} if message_id else {}),
    }


def text_content(text: str) -> list[dict]:
    return [{"type": "content", "content": {"type": "text", "text": text}}] if text else []


def tool_kind(name: str) -> str:
    if not isinstance(name, str):
        return "other"
    if name in {"read", "list", "glob", "grep", "map", "session_memory", "memory"}:
        return "read" if name == "read" else "search"
    if name in {"write", "edit"}:
        return "edit"
    if name in {"shell", "background", "job_stop"}:
        return "execute"
    return "other"


_TITLES = {
    "write": "Write",
    "edit": "Edit",
    "read": "Read",
    "list": "List",
    "glob": "Find files",
    "grep": "Search",
    "map": "Map the repository",
    "shell": "Run a command",
    "background": "Start a background command",
    "job_stop": "Stop a background job",
}


def tool_title(name, arguments, workspace=None) -> str:
    """A tool call's title (ACP Tool Calls, "Creating": "A human-readable title
    describing what the tool is doing"): one plain line naming the action and its
    file. It never holds file content or a command; those go in the call's content.
    Editors may render a title as Markdown, so the file name is escaped for it."""
    name = name if isinstance(name, str) else "a tool"
    label = _TITLES.get(name) or f"Use {name}"
    path = arguments.get("path") if isinstance(arguments, dict) else None
    if isinstance(path, str) and path and name not in {"shell", "background", "job_stop"}:
        label = f"{label} {display_path(path, Path(workspace) if workspace else None)}"
    return one_line(markdown_text(label))


UNKNOWN_TEXT = "Action outcome unknown; not run again."
NOT_RUN_TEXT = "Not run: the session ended before this action ran."


class EventAdapter:
    """Journal events as ACP updates; every tool call ends in a truthful state.

    A call is pending until it starts and in progress until it finishes or is
    refused. One that is still open when a task ends or the session is resumed
    has no result in the log: started, its outcome is unknown; never started, it
    did not run. Both are reported as failed with that reason, never as running.
    An update for a call the editor was never given creates it (``tool_call``):
    ACP Tool Calls, "Updating", updates a call the agent created.
    """

    def __init__(self):
        self.streamed = False
        self.message = 0
        self.calls: dict[str, str] = {}  # open call ID -> "pending" or "in_progress"
        self.created: dict[str, str] = {}  # call ID -> title, for every call sent
        self.workspace = None  # titles name files relative to it, as the terminal does
        self.retries = 0  # requests tried again, each told in a message of its own
        self.notes = 0  # the terminal's other quiet lines, each a message of its own
        self.asked: dict = {}  # open questions: call ID, action and grant, for the answer

    def note(self, text: str) -> dict:
        """One of the terminal's quiet lines, as agent text in a message of its own."""
        self.notes += 1
        return text_update("Gear Fifth: " + markdown_text(text), message_id=f"note-{self.notes}")

    def call(self, call_id: str, fields: dict, *, name=None, arguments=None) -> dict:
        """A ``tool_call`` for a call the editor does not know yet, else an update."""
        if call_id in self.created:
            return {"sessionUpdate": "tool_call_update", "toolCallId": call_id, **fields}
        title = fields.pop("title", None) or tool_title(name, arguments, self.workspace)
        self.created[call_id] = title
        return {
            "sessionUpdate": "tool_call",
            "toolCallId": call_id,
            "title": title,
            "kind": tool_kind(name),
            **fields,
        }

    def settle(self):
        for call_id, state in list(self.calls.items()):
            text = UNKNOWN_TEXT if state == "in_progress" else NOT_RUN_TEXT
            yield self.call(call_id, {"status": "failed", "content": text_content(text)})
        self.calls.clear()

    def updates(self, event: dict, *, replay=False):
        kind = event.get("kind", event)
        tag = kind["type"]
        if tag == "assistant_delta" and not replay:
            self.streamed = True
            yield text_update(model_text(kind.get("text", "")), message_id=f"live-{self.message}")
        elif tag == "assistant_message":
            if replay or not self.streamed:
                for block in kind.get("content", []):
                    if block.get("type") == "text":
                        yield text_update(
                            model_text(block["text"]),
                            message_id=f"saved-{event.get('seq', self.message)}",
                        )
            self.streamed = False
            self.message += 1
        elif tag in {"user_message", "user_steering", "team_message"}:
            if replay:
                text = kind["text"]
                if tag == "team_message":
                    text = "[To subagents: " + ", ".join(kind["workers"]) + "]\n" + text
                yield text_update(model_text(text), user=True, message_id=f"user-{event['seq']}")
            # Which @files were attached, and which were not found.
            workspace = Path(self.workspace) if self.workspace else None
            note = attachment_note(kind, workspace) if tag == "user_message" else ""
            if note:
                yield self.note(note)
        elif tag == "approval_requested":
            request = kind.get("request") or {}
            self.asked[request.get("id")] = asked_action(request)
        elif tag in {"approval_resolved", "approval_closed"}:
            asked = self.asked.pop(kind.get("request_id"), None)
            if tag == "approval_resolved" and asked is not None:
                # The terminal's answer line under the question.
                _, action, grant = asked
                response = kind.get("response") or {}
                yield self.note(approval_answer(response, fit_text(action, 120), grant=grant))
        elif tag == "tool_call_requested":
            call = kind["call"]
            name = call["name"] if isinstance(call["name"], str) else None
            self.calls[call["id"]] = "pending"
            self.created.pop(call["id"], None)
            yield {
                **self.call(
                    call["id"], {"status": "pending"}, name=name, arguments=call["arguments"]
                ),
                "name": shown_text(name) if name else "Invalid tool",
                "rawInput": call["arguments"],
            }
        elif tag == "tool_started":
            if kind["call_id"] in self.calls:
                self.calls[kind["call_id"]] = "in_progress"
            # The exact action that runs, as literal text; the title stays one line.
            yield self.call(
                kind["call_id"],
                {
                    "status": "in_progress",
                    "content": text_content(literal(kind.get("summary", ""), exact=True)),
                },
                name=kind.get("tool"),
            )
        elif tag in {"tool_finished", "tool_call_rejected"}:
            result = (
                kind["result"]
                if tag == "tool_finished"
                else {
                    "call_id": kind["call_id"],
                    "status": "failed",
                    "output": kind["error"]["message"],
                }
            )
            self.calls.pop(result["call_id"], None)
            content = text_content(literal(result.get("output", "")))
            if tag == "tool_finished" and result.get("error"):
                # Why it failed, as the terminal says it. Its output, streamed in the
                # terminal, comes here at the end: an update replaces a call's content.
                content += text_content(markdown_text(failure_line(result, result["error"])[0]))
            if tag == "tool_finished":
                # What the sandbox refused and what to do, as the terminal shows it.
                for line in sandbox_lines(result):
                    content += text_content(markdown_text(line))
            yield self.call(
                result["call_id"],
                {
                    "status": "completed" if result["status"] == "success" else "failed",
                    "content": content,
                },
            )
        elif tag == "action_outcome_unknown":
            # A client showed that this outcome is unknown; close the call if open.
            call_id = (kind.get("action") or {}).get("call_id")
            if self.calls.pop(call_id, None) is not None:
                yield self.call(
                    call_id, {"status": "failed", "content": text_content(UNKNOWN_TEXT)}
                )
        elif tag in {"session_resumed", "turn_ended"}:
            # Nothing more will be recorded for calls still open here.
            yield from self.settle()
            if replay and ("stopped_task" in kind or kind.get("stop") == "cancelled"):
                # Where a saved task stopped before it finished (server.visible_history).
                yield text_update(
                    f"Gear Fifth: {STOPPED_TASK}", message_id=f"stopped-{event['seq']}"
                )
        elif tag == "plan_updated":
            yield {
                "sessionUpdate": "plan",
                "entries": [
                    {
                        "content": one_line(markdown_text(step["text"])),
                        "priority": "medium",
                        "status": {
                            "done": "completed",
                            "completed": "completed",
                            "in_progress": "in_progress",
                        }.get(step["status"], "pending"),
                    }
                    for step in kind["steps"]
                ],
            }
        elif tag == "mode_changed":
            # A switch to Ask mode, saved by 0.3.0, shows as Plan, which Ask is part of now.
            yield {
                "sessionUpdate": "current_mode_update",
                "currentModeId": current_mode(kind["to"]),
            }
        elif tag == "conversation_compacted" and kind.get("mid_task"):
            # The terminal's line, as a message of its own so that the model's next
            # words do not run on from it; a summary asked for with /compact has its reply.
            yield text_update(
                f"Gear Fifth: {MID_TASK_SUMMARY}",
                message_id=f"summary-{event.get('seq', self.message)}",
            )
        elif tag == "compaction_failed" and not replay and kind.get("by") == "system":
            # A loaded session receives the latest outcome among its opening notices.
            if notice := compaction_failure_notice(kind):
                yield self.note(notice)
        elif tag in {"tdd_progress", "helper_activity"}:
            yield self.note(note_text(kind))
        elif tag == "model_retry":
            # The terminal's line, before any reply; never saved, so live only.
            self.retries += 1
            yield text_update(
                "Gear Fifth: " + markdown_text(retry_notice(kind)),
                message_id=f"retry-{self.retries}",
            )
        elif tag in {"warning", "error"}:
            text = kind.get("message") or kind.get("error", {}).get("message", "Action failed")
            yield text_update("Gear Fifth: " + markdown_text(text))


def stop_reason(report: dict) -> str:
    stop = report.get("stop")
    if stop in {"completed", "declined", "repeated_failure"}:
        # A task that stopped after declined questions or the same failure repeated
        # ended normally; its notice says why.
        return "end_turn"
    if stop == "refused":
        return "refusal"
    if stop == "turn_limit":
        return "max_turn_requests"
    if stop in {"cancelled", "time_limit"}:
        return "cancelled"
    if stop in {"output_limit", "token_limit"}:
        return "max_tokens"
    raise GearFifthError("task_failed", "Task did not complete: " + str(stop))
