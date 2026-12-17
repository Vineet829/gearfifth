"""What passes between the app's page and Python. No Qt here.

Python sends the page plain data: the whole state when the page is ready, then
small changes (one conversation item, the status, the controls). Text from the
model, a command or a file always travels as a string the page puts in as text;
Markdown, code colours and diffs travel already parsed, as lists and fields, so
the page builds elements and never reads markup.

The page sends intents: what the person did. ``parse_intent`` takes only the kinds
and fields listed in ``INTENTS``, with their types and sizes; anything else is
refused and never reaches the controller.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass

from ..modes import current_mode
from ..presentation import commands_note, session_answer
from ..work_panel import ACTIVITY_PAGES, QUIET, WORK_DESTINATIONS, WORK_TABS, work_tab
from .activity import valid_activity_fields
from .diffs import first_rows, fold, gaps, preview, review_files
from .jobs import job_output_data
from .markdown import Block, Span, parse, plain_text
from .syntax import highlight
from .timelines import valid_timeline_fields
from .view_model import (
    ApprovalCard,
    AssistantMessage,
    CommandResult,
    DocsOffer,
    Item,
    Notice,
    Problem,
    StepGroup,
    ToolStep,
    UserMessage,
    ViewModel,
    Welcome,
    duration_text,
)

# Intents: kind -> {field: (type, limit)}. A string limit is its most characters.
TEXT = 200_000
INTENTS: dict[str, dict[str, tuple[type, int | None]]] = {
    "ready": {},
    "send": {"text": (str, TEXT)},
    "draft": {"text": (str, TEXT)},
    "stop": {},
    "answer": {"id": (int, None), "choice": (str, 16), "by": (str, 16), "key": (str, 16)},
    "seen": {"id": (int, None), "visible": (bool, None)},
    "mode": {"mode": (str, 16)},
    "approval": {"mode": (str, 16)},
    "models": {},
    "close_models": {},
    "model": {"name": (str, 400), "in_use": (bool, None)},
    "fold": {"id": (int, None)},
    "steps": {},
    "details": {"id": (int, None), "next": (bool, None)},
    "link": {"href": (str, 8192)},
    "copy": {"text": (str, 2_000_000)},
    "older": {"text": (str, TEXT)},
    "clear_draft": {"text": (str, TEXT)},
    "newer": {},
    "new_session": {},
    "open_session": {"id": (str, 200)},
    "restart": {},
    "choose_folder": {},
    "attach_files": {},
    "work": {"view": (str, 16), "job": (str, 16)},
    "move": {},
    "setting": {"name": (str, 32), "text": (str, 32)},
    "setting_on": {"name": (str, 32), "on": (bool, None)},
    "sidebar": {"open": (bool, None)},
    "work_close": {},
    "work_refresh": {},
    "job_output": {"id": (str, 16), "stream": (str, 6), "next": (bool, None)},
    "job_stop": {"id": (str, 16)},
    "change": {"path": (str, 4096)},
    "context_detail": {},
    "fork": {"id": (str, 200)},
    "strict": {"on": (bool, None)},
    "undo": {"list": (bool, None)},
    "open_file": {"path": (str, 4096), "reveal": (bool, None)},
    "edit": {"action": (str, 16)},
    "work_width": {"width": (int, None)},
    "refresh_sessions": {},
    "leave_docs": {},
    "docs": {"answer": (str, 16)},
    "zoom": {"to": (str, 8)},
}
SETTINGS_TEXT = {
    "appearance": {"system", "light", "dark"},
    "motion": {"system", "on", "off"},
    "default_mode": {"", "plan", "build", "tdd"},
    "default_approval": {"", "auto", "sandbox"},
    "title_bar": {"merged", "standard"},
}
SETTINGS_ON = {"default_strict"}
OPTIONAL = {
    ("answer", "key"),
    ("details", "next"),
    ("job_output", "next"),
    ("work", "job"),
    ("model", "in_use"),
    ("open_file", "reveal"),
}
ZOOM_TO = {"in", "out", "reset"}
APPROVAL_MODES = {"ask", "auto", "sandbox"}
EDIT_ACTIONS = {"cut", "copy", "paste", "select_all", "undo", "redo"}
CHOICES = {"once", "session", "deny"}
ANSWER_BY = {"key", "mouse", "activation"}
ANSWER_KEYS = {"y", "s", "n", "enter", "space"}
WORK_VIEWS = {*WORK_DESTINATIONS, ""}
MESSAGE_BYTES = 4_000_000
OUTPUT_SHOWN = 24_000  # the end of a step's output the page shows


@dataclass(frozen=True)
class Intent:
    kind: str
    fields: dict


def parse_intent(raw: str) -> Intent | None:
    """An intent from the page, or None when it is not one the app takes."""
    if not isinstance(raw, str) or len(raw) > MESSAGE_BYTES:
        return None
    try:
        data = json.loads(raw)
    except ValueError:
        return None
    if not isinstance(data, dict) or not isinstance(data.get("type"), str):
        return None
    kind = data["type"]
    if kind in {"activity", "timeline"}:
        fields = {key: value for key, value in data.items() if key != "type"}
        valid = valid_activity_fields if kind == "activity" else valid_timeline_fields
        return Intent(kind, fields) if valid(fields) else None
    spec = INTENTS.get(kind)
    if spec is None:
        return None
    fields = {}
    for name, value in data.items():
        if name == "type":
            continue
        if name not in spec:
            return None
        wanted, limit = spec[name]
        # bool is an int in Python; neither stands in for the other here.
        if type(value) is not wanted:
            return None
        if wanted is str and limit is not None and len(value) > limit:
            return None
        fields[name] = value
    for name in spec:
        if name not in fields and (kind, name) not in OPTIONAL:
            return None
    if kind == "answer" and (
        fields["choice"] not in CHOICES
        or fields["by"] not in ANSWER_BY
        or (fields["by"] == "key" and fields.get("key") not in ANSWER_KEYS)
    ):
        return None
    if kind == "work" and fields["view"] not in WORK_VIEWS:
        return None
    if (
        kind == "work"
        and "job" in fields
        and (fields["view"] != "jobs" or not re.fullmatch(r"job-[A-Za-z0-9_-]{12}", fields["job"]))
    ):
        return None
    if kind in {"job_output", "job_stop"} and (
        re.fullmatch(r"job-[A-Za-z0-9_-]{12}", fields["id"]) is None
        or fields.get("stream", "") not in {"stdout", "stderr", ""}
    ):
        return None
    if kind == "approval" and fields["mode"] not in APPROVAL_MODES:
        return None
    if kind == "setting" and fields["text"] not in SETTINGS_TEXT.get(fields["name"], ()):
        return None
    if kind == "setting_on" and fields["name"] not in SETTINGS_ON:
        return None
    if kind == "link" and not fields["href"].strip():
        return None
    if kind == "edit" and fields["action"] not in EDIT_ACTIONS:
        return None
    if kind == "docs" and fields["answer"] not in {"yes", "no"}:
        return None
    if kind == "zoom" and fields["to"] not in ZOOM_TO:
        return None
    if kind == "open_file" and not fields["path"].strip():
        return None
    return Intent(kind, fields)


LINK_SCHEMES = {"http", "https", "mailto"}


def link_allowed(href: str) -> bool:
    """Only web and mail addresses open, in the person's browser."""
    match = re.match(r"^([A-Za-z][A-Za-z0-9+.-]*):", href.strip())
    return bool(match) and match.group(1).lower() in LINK_SCHEMES


# ---------------------------------------------------------------------- outgoing


def spans(items: list[Span]) -> list[dict]:
    result = []
    for span in items:
        entry = {"text": span.text}
        for name in ("bold", "italic", "code", "strike"):
            if getattr(span, name):
                entry[name] = True
        if span.href:
            entry["href"] = span.href
        result.append(entry)
    return result


NUMBER = re.compile(r"^[\s$€£¥+\-−]*[\d.,]+\s*(%|ms|s|kb|mb|gb|k|m)?\s*$", re.IGNORECASE)


def blocks(items: list[Block]) -> list[dict]:
    result = []
    for block in items:
        entry: dict = {"kind": block.kind}
        if block.kind in {"paragraph", "heading"}:
            entry["spans"] = spans(block.spans)
            if block.kind == "heading":
                entry["level"] = block.level
        elif block.kind == "code":
            lines = highlight(block.text, block.language)
            entry.update(
                language=block.language,
                closed=block.closed,
                text=block.text,
                lines=[[[text, role or ""] for text, role in line] for line in lines],
            )
        elif block.kind == "list":
            entry.update(
                ordered=block.ordered,
                start=block.start,
                items=[blocks(item) for item in block.items],
            )
        elif block.kind == "quote":
            entry["children"] = blocks(block.children)
        elif block.kind == "table":
            columns = max((len(row) for row in block.rows), default=0)
            rows = [row + [[]] * (columns - len(row)) for row in block.rows]
            numeric = []
            for column in range(columns):
                values = [
                    plain_text([Block("paragraph", spans=row[column])]).strip() for row in rows[1:]
                ]
                values = [value for value in values if value]
                numeric.append(bool(values) and all(NUMBER.match(value) for value in values))
            entry.update(rows=[[spans(cell) for cell in row] for row in rows], numeric=numeric)
        result.append(entry)
    return result


CODE_ROWS = {"context", "added", "removed"}


def row_tokens(rows, language: str) -> list[list | None]:
    """Each code row's text in coloured pieces, as a code block's lines are; None
    for a row that is not code. The rows are coloured as one block, in order."""
    code = [row for row in rows if row.kind in CODE_ROWS]
    if not language or not code:
        return [None] * len(rows)
    lines = highlight("\n".join(row.text for row in code), language)
    pieces = iter(lines + [[]] * max(0, len(code) - len(lines)))
    return [
        [[text, role or ""] for text, role in next(pieces)] if row.kind in CODE_ROWS else None
        for row in rows
    ]


def diff_files(summary: str, limit: int = 80) -> list[dict]:
    from .syntax import language_for

    files = []
    for item in review_files(summary):
        rows = first_rows(gaps(fold(item.rows)), limit)
        # What a folded edit shows, counted against all of the diff's lines.
        start, end, more = preview(
            rows, sum(row.kind in {"context", "added", "removed"} for row in item.rows)
        )
        path = item.path or item.title
        language = language_for(path) if item.path else ""
        tokens = row_tokens(rows, language)
        files.append(
            {
                "path": path,
                "added": item.added,
                "removed": item.removed,
                "new_file": item.new_file,
                "deleted": item.deleted,
                "preview": [start, end, more],
                "language": language,
                "text": summary,
                "rows": [
                    {
                        "kind": row.kind,
                        "old": row.old,
                        "new": row.new,
                        "text": row.text,
                        "marks": [list(mark) for mark in row.marks],
                        "hidden": row.hidden,
                        **({"tokens": pieces} if pieces is not None else {}),
                    }
                    for row, pieces in zip(rows, tokens, strict=True)
                ],
            }
        )
    return files


_COUNTS = re.compile(r"\s*\(\+\d+ −\d+\)$")


def step(entry: ToolStep) -> dict:
    verb, subject, code, after = entry.sentence
    seconds = entry.seconds
    files = diff_files(entry.summary) if "\n@@ " in entry.summary else []
    counts = None
    if files:
        # The counts the terminal adds to an edit's line, apart, to be drawn as counts.
        subject = _COUNTS.sub("", subject)
        counts = [sum(file["added"] for file in files), sum(file["removed"] for file in files)]
    output = entry.output[-OUTPUT_SHOWN:]
    return {
        "id": entry.id,
        "kind": "tool",
        "call": entry.call_id,
        "icon": entry.icon,
        "verb": verb,
        "subject": subject,
        "code": code,
        # Words after the subject, such as " in the background".
        "after": after,
        "state": entry.state,
        "note": entry.note,
        "duration": duration_text(seconds) if seconds is not None else "",
        "diffs": files,
        "counts": counts,
        "action": entry.summary if not files else "",
        "action_shortened": bool(entry.summary and entry.summary != entry.line),
        "output": output,
        "sandbox": entry.sandbox,
        "cut": len(entry.output) > len(output),
        "capture_truncated": entry.capture_truncated,
        "recorded": entry.seq is not None,
        "result_seq": entry.seq,
        "loading": entry.loading,
        "more": entry.next_offset is not None,
    }


# An edit's or a write's line as the runtime gives it: "Edit a.py (+1 −1)".
_ACTION_LINE = re.compile(r"(Edit|Write) (.+?)(?: \(\+(\d+) −(\d+)\))?")


def question(card: ApprovalCard, gate: dict | None = None) -> dict:
    gate = gate or {}
    command = ""
    if not card.change:
        command = card.summary[len("Run: ") :] if card.summary.startswith("Run: ") else card.summary
    # What this action can do, said for this action: "Changes 1 file", "Creates 1
    # file", "Runs a program in the project folder".
    files = [value for label, value in card.facts if label == "File"]
    created = [value for label, value in card.facts if label == "New file"]
    effects = [value for label, value in card.facts if label == "Effect"]
    places = [value for label, value in card.facts if label == "In"]
    diffs = diff_files(card.summary, 24) if card.change else []
    # One file shown with its diff: its header names it, says New and gives its counts,
    # so neither "Changes 1 file" nor a line that says only that is repeated above it.
    single = len(diffs) == 1 and len(files) + len(created) <= 1
    stated = _ACTION_LINE.fullmatch(card.line) if single else None
    line_in_diff = bool(
        stated
        and stated.group(2) == diffs[0]["path"]
        and (
            stated.group(3) is None
            or (int(stated.group(3)), int(stated.group(4)))
            == (diffs[0]["added"], diffs[0]["removed"])
        )
    )
    parts = []
    if created and not single:
        parts.append(f"Creates {len(created)} file{'s' if len(created) != 1 else ''}")
    if files and not single:
        parts.append(f"Changes {len(files)} file{'s' if len(files) != 1 else ''}")
    for effect in effects:
        if effect == "Changes files" and (files or created):
            continue
        parts.append(effect + (f" in {places[0]}" if places and effect == "Runs a program" else ""))
    if places and "Runs a program" not in effects:
        parts.append(f"in {places[0]}")
    for label, value in card.facts:
        if label not in {"File", "New file", "Effect", "In"}:
            parts.append(f"{label.lower()} {value}")
    return {
        "id": card.id,
        "kind": "approval",
        "call": card.call_id,
        "state": card.state,
        "title": card.title,
        "line": card.line,
        "line_in_diff": line_in_diff,
        "tool": card.tool,
        "facts": parts,
        "label": card.label,
        "label_tone": card.label_tone,
        "strict": card.strict,
        "confirm": card.confirm,
        "notes": card.notes,
        "reason": card.reason,
        "diffs": diffs,
        "command": command,
        "command_kind": "Command" if card.tool in {"shell", "background"} else "Exact action",
        "details": (f"Why it is asked: {card.reason}\n\n" if card.reason else "")
        + "The exact prepared action, as escaped JSON:\n"
        + card.details,
        "scopes": card.scopes,
        # The terminal's words: "Yes, for this session", or for a grant what it allows.
        "session_label": session_answer(card.summary),
        "confirm_yes": card.confirm_yes,
        "covers": card.session_covers if "session" in card.scopes else "",
        "answer": card.answer,
        "ready": bool(gate.get("ready")),
        "early": bool(gate.get("early")),
    }


def group(item: StepGroup, gates: dict | None = None) -> dict:
    gates = gates or {}
    seconds = item.seconds()
    state = item.state()
    if state == "running":
        title, rest = "Working", item.summary()
    elif state == "waiting":
        title, rest = "Waiting for your answer", item.summary() if item.steps else ""
    elif seconds is not None and item.done:
        took = "less than a second" if seconds < 1 else duration_text(seconds)
        title, rest = f"Worked for {took}", item.summary()
    else:
        title, rest = item.summary(), ""
    starts = [entry.started_ms for entry in item.steps if entry.started_ms is not None]
    return {
        "id": item.id,
        "kind": "steps",
        "started_ms": min(starts) if starts else None,
        "seconds": seconds,
        "folded": item.folded,
        "outputs_open": item.outputs_open,
        "done": item.done,
        "state": state,
        "title": title,
        "summary": rest if rest != title else "",
        "details": item.details(),
        "icons": [entry.icon for entry in item.steps][:8],
        "entries": [
            step(entry) if isinstance(entry, ToolStep) else question(entry, gates.get(entry.id))
            for entry in item.entries
        ],
    }


def item_data(item: Item, gates: dict | None = None) -> dict:
    if isinstance(item, UserMessage):
        return {
            "id": item.id,
            "kind": "user",
            "text": item.text,
            "update": item.update,
            "time": item.time_ms,
        }
    if isinstance(item, AssistantMessage):
        return {
            "id": item.id,
            "kind": "assistant",
            "text": item.text,
            "blocks": blocks(parse(item.text)),
            "streaming": item.streaming,
            "time": item.time_ms,
            **({"sources": item.sources} if item.sources else {}),
        }
    if isinstance(item, StepGroup):
        return group(item, gates)
    if isinstance(item, Notice):
        return {
            "id": item.id,
            "kind": "notice",
            "text": item.text,
            "tone": item.tone,
            "state": item.state,
            "parts": item.parts,
            "files": item.files,
        }
    if isinstance(item, CommandResult):
        return {"id": item.id, "kind": "command", "command": item.command, "text": item.text}
    if isinstance(item, Problem):
        found = re.search(r"Run: (gearfifth [a-z][a-z-]*)", item.text)
        return {
            "id": item.id,
            "kind": "problem",
            "title": item.title,
            "text": item.text,
            "details": item.details,
            "actions": item.actions,
            "command": found.group(1) if found else "",
        }
    if isinstance(item, DocsOffer):
        return {
            "id": item.id,
            "kind": "docs",
            "folder": item.folder,
            "intro": item.intro,
            "facts": item.facts,
            "question": item.question,
            "choices": item.choices,
            "note": item.note,
            "state": item.state,
            "progress": item.progress,
            "result": item.result,
        }
    if isinstance(item, Welcome):
        return {
            "id": item.id,
            "kind": "welcome",
            "folder": item.folder,
            "notes": [
                {"text": note["text"], "tone": "warning" if note["tone"] == "warning" else "quiet"}
                for note in item.notes
            ],
        }
    return {"id": item.id, "kind": item.kind}


def status_data(view: ViewModel) -> dict:
    status = view.status
    return {
        "folder": status.folder,
        "folder_path": status.folder_path,
        "model": status.model,
        "provider": status.provider,
        "mode": status.mode,
        "approval": status.approval,
        "strict": status.strict,
        "context": status.context,
        "context_tokens": status.context_tokens,
        "context_window": status.context_window,
        "activity": status.activity,
        "waiting": status.waiting,
        "waiting_long": status.waiting_long,
    }


def controls_data(view: ViewModel) -> dict:
    controls = view.controls
    return {
        "ready": controls.ready,
        "busy": controls.busy,
        "task_running": controls.task_running,
        "question_open": controls.question_open,
        "can_send": controls.can_send,
        "send_label": controls.send_label,
        "placeholder": controls.placeholder,
        "modes": controls.modes,
        "can_switch": controls.can_switch,
        "starting": controls.starting,
        "queued": controls.queued,
    }


def sessions_data(view: ViewModel) -> dict:
    """The folder's sessions. One without a task is listed only while it is open,
    under its first message once there is one. The open session is always listed:
    until the folder's list has it (the list is read while the runtime opens it, or
    could not be read), it is listed first, as used now."""
    import time

    from .text import task_title

    first = next((item.text for item in view.items if isinstance(item, UserMessage)), "")
    opened = task_title(first) if first else "New session"
    rows = []
    for row in view.sessions:
        title = row.title
        if not row.tasks:
            if row.id != view.current_session:
                continue
            title = opened
        rows.append(
            {
                "id": row.id,
                "title": title,
                "when": row.when,
                "tasks": row.tasks,
                "modified": row.modified_ms,
            }
        )
    current = view.current_session
    if current and not any(row["id"] == current for row in rows):
        now = int(time.time() * 1000)
        rows.insert(0, {"id": current, "title": opened, "when": "now", "tasks": 0, "modified": now})
    open_row = next((row for row in rows if row["id"] == current), None)
    # The open session's title, as its row says it, for the top bar and the window;
    # none while it has no message yet.
    title = open_row["title"] if open_row and (first or open_row["tasks"]) else ""
    return {
        "rows": rows,
        "current": view.current_session,
        "title": title,
        "message": view.sessions_message,
        "state": view.session_state,
        "loading": view.sessions_loading,
    }


def models_data(view: ViewModel) -> dict:
    """The model chooser: the runtime's /model list as ``picker.menu_view`` keeps it."""
    from .picker import menu_view

    models = view.models
    return {
        "open": models.open,
        "loading": models.loading,
        "failed": models.failed,
        "message": models.message,
        **(models.menu or menu_view({})),
    }


def snapshot(view: ViewModel, gates: dict | None = None, **extra) -> dict:
    """The whole state, for a page that has just loaded."""
    return {
        "type": "state",
        "items": [item_data(item, gates) for item in view.items],
        "status": status_data(view),
        "controls": controls_data(view),
        "sessions": sessions_data(view),
        "models": models_data(view),
        "draft": view.draft,
        **extra,
    }


def diff_note(selected) -> str:
    """One line under a changed file's diff: why it is not shown, or that it is cut."""
    if selected is None:
        return ""
    if not selected.diff:
        if selected.message:
            return selected.message
        if selected.area:
            return "No difference to show." if not selected.omitted else "Reading this diff…"
        # A file put back by undo, or one that changed and changed back, has no
        # difference to show; only a diff that was left out is too large.
        if selected.state == "restored":
            return "Put back as it was before the task: no difference to show."
        if not selected.truncated:
            return "No difference to show: the file is as it was."
        return "This diff is too large to show here."
    if selected.truncated:
        return " ".join(
            part
            for part in (selected.message, "The diff is shortened; the file holds the rest.")
            if part
        )
    return selected.message


CHANGE_LETTERS = {"restored": "R", "diverged": "!", "unknown": "?", "unavailable": "?"}


def change_letter(item) -> str:
    """One letter for a changed file, as a review list shows it: A added, D deleted,
    M changed, R put back as it was, ! changed again since, ? not known."""
    if item.state in CHANGE_LETTERS:
        return CHANGE_LETTERS[item.state]
    if "\n+++ /dev/null" in item.diff:
        return "D"
    if "\n--- /dev/null" in item.diff or item.diff.startswith("--- /dev/null"):
        return "A"
    return "M"


def work_data(view: ViewModel) -> dict:
    """The work panel: the plan, the changed files and the selected one's diff,
    background commands and usage."""
    from .text import shown

    work = view.work
    tree = work.git
    selected = next(
        (item for item in [*work.changes, *tree.files] if item.key == work.selected), None
    )
    return {
        "open": work.open,
        "tabs": list(WORK_TABS.items()),
        "tab": work_tab(work.view),
        "activity_pages": ACTIVITY_PAGES,
        "quiet": QUIET,
        "view": work.view,
        "timelines": dict(work.timelines),
        "loading": work.loading,
        "message": work.message,
        "failed": work.failed,
        "failed_detail": work.failed_detail,
        "plan": [
            {
                "text": step.get("text", ""),
                "status": step.get("status", ""),
                "owner": step.get("owner") or "",
                **({"id": step["id"]} if step.get("id") else {}),
            }
            for step in work.plan
        ],
        "plan_notice": work.plan_notice,
        "changes": [
            {
                "key": item.key,
                "path": item.path,
                "state": item.state,
                "letter": change_letter(item),
                "added": item.added,
                "removed": item.removed,
            }
            for item in work.changes
        ],
        # The working tree as git reports it; absent outside a git repository.
        "git": {
            "branch": tree.branch,
            "detached": tree.detached,
            "commit": tree.commit,
            "staged": tree.staged,
            "unstaged": tree.unstaged,
            "total": tree.total,
            "truncated": tree.truncated,
            "failed": tree.failed,
            "files": [
                {
                    "key": item.key,
                    "path": item.path,
                    "area": item.area,
                    "letter": item.letter,
                    "status": item.state,
                    "kind": item.kind,
                    "added": item.added,
                    "removed": item.removed,
                }
                for item in tree.files
            ],
        }
        if tree.repository or tree.failed
        else None,
        "selected": work.selected,
        "selected_path": selected.path if selected is not None else "",
        "diff": diff_files(selected.diff, 400) if selected is not None and selected.diff else [],
        "too_large": bool(selected is not None and (selected.truncated or not selected.diff)),
        "diff_note": diff_note(selected),
        "commands": work.commands,
        # What the commands changed is not in the list of the files Gear Fifth edited.
        "commands_note": commands_note(work.commands, git=tree.repository),
        "jobs": [
            {
                "id": job.id,
                "command": job.command,
                "text": job.text or job.command,
                "state": job.state,
                "active": job.active,
                "exit_code": job.exit_code,
                "started": job.started_ms or job.created_ms,
                "ended": job.ended_ms,
                "ran": job.started_ms is not None,
                "error": job.error,
                "has_output": job.has_output,
                "stopping": job.stopping or work.job_stops.get(job.id) == "",
                "refused": work.job_stops.get(job.id) or "",
            }
            for job in work.job_rows or []
        ],
        "jobs_truncated": work.jobs_truncated,
        "jobs_unreadable": work.jobs_unreadable,
        "job_output": job_output_data(work.job_output),
        "usage": {
            "tasks": work.usage.tasks,
            "calls": work.usage.model_calls,
            "input": work.usage.input_tokens,
            "output": work.usage.output_tokens,
            "partial": work.usage.incomplete,
        },
        "context": {
            "message": shown(work.context_message),
            "detail": shown(work.context_detail) if work.context_detail else "",
        },
    }


# Commands that need the full-screen terminal: the app does not offer them (typed,
# each says so in one line).
TERMINAL_ONLY = {"/connect"}


def commands_data() -> list[dict]:
    """The terminal's slash commands with what each does, for the / menu and the
    command palette; those that need the full-screen terminal are left out."""
    from ..commands import COMMANDS, USAGE

    return [
        {"name": name, "usage": USAGE.get(name, ""), "description": description}
        for name, description in COMMANDS.items()
        if name not in TERMINAL_ONLY
    ]


def settings_data(settings) -> dict:
    return {
        "appearance": settings.appearance,
        "zoom": getattr(settings, "zoom", 100),
        "motion": settings.motion,
        # Ask mode, saved by 0.3.0, is part of Plan now.
        "default_mode": current_mode(settings.default_mode),
        "default_approval": settings.default_approval,
        "default_strict": getattr(settings, "default_strict", False),
        "title_bar": getattr(settings, "title_bar", "merged"),
        "work_width": getattr(settings, "work_width", 0),
    }
