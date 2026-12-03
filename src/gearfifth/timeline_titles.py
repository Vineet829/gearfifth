"""First-task titles for branches, including journals created by earlier releases."""

from __future__ import annotations

import json
import os
import stat
from collections import defaultdict

from .protocol import GearFifthError
from .providers.common import redact_records
from .session import MAX_LOG_BYTES, _open_regular
from .session_recap import task_title


def branch_title(text):
    if not isinstance(text, str) or not text.strip():
        return ""
    safe = redact_records(text).encode("utf-8", errors="backslashreplace").decode("utf-8")
    title = redact_records(task_title(safe, 64))
    # Combining characters can take no display cells. Bound the stored string as well.
    return title if len(title) <= 128 else title[:127] + "…"


def first_assignment(events, base, through):
    """Ordinary and compact forks keep the exact sequence numbers of their inherited prefix."""
    for pos in range(int(base.rsplit(":", 1)[-1]), through):
        event = events[pos]
        kind = event["kind"]
        if kind["type"] == "user_message" and (title := branch_title(kind["text"])):
            return title
    return ""


def file_version(info):
    return f"{info.st_dev}:{info.st_ino}", f"{info.st_size}:{info.st_mtime_ns}"


def _first_local(stream, end, session, cutoff):
    offset = stream.tell()
    while offset < end:
        line = stream.readline(end - offset)
        if not line.endswith(b"\n"):
            break
        offset += len(line)
        if b'"user_message"' not in line:
            continue
        try:
            event = json.loads(line)
        except (ValueError, RecursionError):
            # A last line can be recovered on resume. Remember the last complete prefix.
            return "", offset - len(line)
        if not isinstance(event, dict):
            return "", offset - len(line)
        kind = event.get("kind")
        if (
            isinstance(kind, dict)
            and kind.get("type") == "user_message"
            and event.get("session") == session
            and type(event.get("seq")) is int
            and event["seq"] > cutoff
            and (title := branch_title(kind.get("text")))
        ):
            return title, offset
    return "", offset


def scan_title(path, row, info):
    """Scan newly appended physical bytes only. A compact fork keeps all inherited messages elsewhere."""
    key, stamp = file_version(info)
    if key == row["file_key"] and stamp == row["stamp"]:
        return None
    offset = row["offset"] or 0
    if (
        key != row["file_key"]
        or info.st_size <= int(row["stamp"].split(":")[0])
        or offset > info.st_size
    ):
        offset = 0
    if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_LOG_BYTES:
        return None
    try:
        cutoff = int(row["base"].rsplit(":", 1)[-1])
        with os.fdopen(_open_regular(path, os.O_RDONLY), "rb") as stream:
            opened = os.fstat(stream.fileno())
            if (opened.st_dev, opened.st_ino) != (info.st_dev, info.st_ino):
                return None
            stream.seek(offset)
            title, offset = _first_local(stream, info.st_size, row["session"], cutoff)
    except (OSError, ValueError, TypeError, AttributeError, RecursionError, GearFifthError):
        return None
    return title, key, stamp, offset


def display_names(heads):
    """Disambiguate branches on the whole board before either interface shortens a name."""
    named = defaultdict(list)
    stable = {head["name"].casefold() for head in heads}
    for head in heads:
        head["display_name"] = head.get("title") or head["name"]
        named[head["display_name"].casefold()].append(head)
    pending = [
        head
        for key, group in named.items()
        for head in group
        if head.get("title")
        and (len(group) > 1 or key in stable and key != head["name"].casefold())
    ]
    while pending:
        head = pending.pop()
        if head["display_name"] != head["title"]:
            continue
        head["display_name"] = f"{head['name']} · {head['title']}"
        # A person's literal task can itself be another branch's qualified name.
        pending.extend(named.get(head["display_name"].casefold(), ()))
