"""Short accounts of a saved session's tasks, read from its events without side effects."""

from __future__ import annotations

import re

from .presentation import STOP_LABELS, compaction_failure_notice, sanitize
from .terminal_style import fit_text

RECAP_TASKS = 3


def task_title(text: str, width: int) -> str:
    """The first nonblank line of a task, on one line and at most width cells."""
    line = next((line for line in str(text).splitlines() if line.strip()), "")
    line = re.sub(r"\s+", " ", sanitize(line, exact=True)).strip()
    return fit_text(line, max(1, width)) if line else "(empty task)"


def saved_tasks(events: list[dict]) -> list[dict]:
    """Each task in order: its number (as ``--fork-session --after`` counts it), event number,
    text, how it ended (None while unfinished), the files it changed, and whether
    its files were restored or it was removed from the conversation (/undo)."""
    tasks: list[dict] = []
    by_seq: dict[int, dict] = {}
    for event in events:
        kind = event["kind"]
        name = kind["type"]
        if name == "user_message":
            task = {
                "number": len(tasks) + 1,
                "seq": event["seq"],
                "text": kind.get("text", ""),
                "stop": None,
                "changed": set(),
                "undone": False,
                "rewound": False,
            }
            tasks.append(task)
            by_seq[event["seq"]] = task
        elif not tasks:
            continue
        elif name == "turn_ended" and tasks[-1]["stop"] is None:
            tasks[-1]["stop"] = kind.get("stop")
        elif name == "tool_finished" and tasks[-1]["stop"] is None:
            changed = kind["result"].get("changed_paths")
            if isinstance(changed, list):
                tasks[-1]["changed"].update(path for path in changed if isinstance(path, str))
        elif name == "files_restored" and kind.get("task") in by_seq:
            by_seq[kind["task"]]["undone"] = True
        elif name == "conversation_rewound" and isinstance(kind.get("task"), int):
            # As when the conversation is rebuilt: the task and any after it leave it.
            for task in tasks:
                task["rewound"] |= task["seq"] >= kind["task"]
    return tasks


def outcome(task: dict) -> str:
    """How a task ended, in the words of the task's status line."""
    stop = task["stop"]
    parts = [
        "not finished" if stop is None else STOP_LABELS.get(stop, sanitize(str(stop), exact=True))
    ]
    count = len(task["changed"])
    if count:
        parts.append(f"{count} file{'s' if count != 1 else ''} edited")
    if task["undone"]:
        parts.append("undone")
    if task["rewound"]:
        parts.append("rewound")
    return " · ".join(parts)


def latest_compaction_failure(events: list[dict]) -> str:
    """The last unsuccessful summary of this conversation, until it changes or is shortened."""
    for event in reversed(events):
        kind = event["kind"]
        if kind["type"] == "compaction_failed":
            return compaction_failure_notice(kind)
        if kind["type"] in {"conversation_compacted", "conversation_rewound", "session_forked"}:
            break
    return ""


def recap(events: list[dict], *, width: int = 80, limit: int = RECAP_TASKS) -> list[str]:
    """Lines that remind the user of the last few tasks before a resumed session continues.

    Returns no lines for a session without tasks.
    """
    tasks = saved_tasks(events)
    if not tasks:
        return []
    shown = tasks[-limit:]
    count = len(tasks)
    if count == 1:
        heading = "Earlier in this session (1 task):"
    elif len(shown) == count:
        heading = f"Earlier in this session ({count} tasks):"
    else:
        heading = f"Earlier in this session ({count} tasks; the last {len(shown)}):"
    lines = [heading]
    for task in shown:
        label = outcome(task)
        prefix = f"  {task['number']}. "
        room = width - len(prefix) - len(label) - 3
        lines.append(f"{prefix}{task_title(task['text'], max(12, room))} · {label}")
    if notice := latest_compaction_failure(events):
        lines.append(notice)
    return lines


def fork_origin(events: list[dict], origin: dict, *, width: int = 80) -> str:
    """Name the session and task a fork continues from; ``origin`` is its session_forked event."""
    after = origin.get("after_task")
    task = next((task for task in saved_tasks(events) if task["seq"] == after), None)
    source = sanitize(str(origin.get("from", "")), exact=True)
    if task is None:
        return f"Forked from session {source}."
    prefix = f"Forked from session {source} after task {task['number']} ("
    title = task_title(task["text"], max(12, width - len(prefix) - 4))
    return f'{prefix}"{title}").'
