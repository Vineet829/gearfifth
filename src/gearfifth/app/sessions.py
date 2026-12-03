"""This folder's saved sessions, for the sidebar. No Qt here.

The protocol has no session list yet, so the app runs the terminal's own read-only
``gearfifth sessions --json`` in a child process, as a person would in a terminal,
and keeps the rows of this folder. It reads the saved logs and changes nothing.
"""

from __future__ import annotations

import json
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

from .text import one_line, relative_time, task_title

LIST_SECONDS = 20
LIST_BYTES = 8 * 1024 * 1024


@dataclass(frozen=True)
class SessionRow:
    id: str
    title: str
    when: str
    tasks: int
    modified_ms: int


class SessionListError(Exception):
    pass


def session_rows(data: dict, workspace: Path, now: float | None = None) -> list[SessionRow]:
    """This folder's sessions from the listing, newest first."""
    folder = str(Path(workspace))
    rows = []
    for entry in data.get("sessions", []) if isinstance(data, dict) else []:
        if not isinstance(entry, dict) or entry.get("workspace") != folder:
            continue
        identifier, modified = entry.get("id"), entry.get("modified_ms")
        if not isinstance(identifier, str) or type(modified) is not int:
            continue
        tasks = entry.get("tasks") if type(entry.get("tasks")) is int else 0
        rows.append(
            SessionRow(
                identifier,
                task_title(entry.get("first_task")),
                relative_time(modified, now),
                tasks,
                modified,
            )
        )
    rows.sort(key=lambda row: (row.modified_ms, row.id), reverse=True)
    return rows


def list_sessions(workspace: Path, *, env: dict | None = None) -> list[SessionRow]:
    """Run the terminal's session list for ``workspace``; blocking, so call it off
    the window's thread. Raises SessionListError with a short reason."""
    try:
        done = subprocess.run(
            [sys.executable, "-I", "-m", "gearfifth", "sessions", "--json"],
            cwd=workspace,
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=LIST_SECONDS,
            start_new_session=True,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        raise SessionListError(f"Could not list sessions ({type(error).__name__})") from None
    if done.returncode != 0 or len(done.stdout) > LIST_BYTES:
        reason = done.stderr.decode(errors="replace").strip().split("\n")[-1:] or [""]
        raise SessionListError(one_line("Could not list sessions: " + reason[0])[:300])
    try:
        data = json.loads(done.stdout)
    except ValueError:
        raise SessionListError("Could not read the session list") from None
    return session_rows(data, workspace)


def group_sessions(
    rows: list[SessionRow], now: float | None = None, query: str = ""
) -> list[tuple[str, list[SessionRow]]]:
    """Sessions by day of last use (Today, Yesterday, Earlier), filtered by ``query``."""
    import time

    now = time.time() if now is None else now
    today = time.localtime(now)
    midnight = time.mktime((today.tm_year, today.tm_mon, today.tm_mday, 0, 0, 0, 0, 0, -1))
    needle = query.strip().lower()
    groups: dict[str, list[SessionRow]] = {"Today": [], "Yesterday": [], "Earlier": []}
    for row in rows:
        if needle and needle not in row.title.lower() and not row.id.lower().startswith(needle):
            continue
        seconds = row.modified_ms / 1000
        label = (
            "Today"
            if seconds >= midnight
            else "Yesterday"
            if seconds >= midnight - 86400
            else "Earlier"
        )
        groups[label].append(row)
    return [(label, items) for label, items in groups.items() if items]


def session_commands(session_id: str) -> dict[str, str]:
    """The terminal commands for what the protocol cannot do to a session yet."""
    return {
        "export": f"gearfifth export {session_id} --output conversation.md",
        "delete": f"gearfifth sessions --delete {session_id}",
    }
