"""A private crash record for an entry point that stops on an unexpected exception.

A record holds the time, Gear Fifth version, entry point, Python version, platform,
and the traceback: frames, source lines and exception types. Exception messages
and local values are left out, because either can carry prompt text, file
contents or environment values. Source lines come from Gear Fifth and its libraries.
"""

from __future__ import annotations

import os
import platform
import sys
import traceback
from datetime import datetime, timezone
from pathlib import Path

from . import __version__
from .execution.storage import open_private, private_directory
from .protocol import GearFifthError

MAX_RECORDS = 20  # Older records are removed, so a crash loop cannot fill the disk.
_MAX_NESTED = 8


def _chain(error: BaseException, seen: set[int], depth: int = 0) -> list[str]:
    errors = []
    while error is not None and id(error) not in seen:
        seen.add(id(error))
        errors.append(error)
        cause = error.__cause__
        error = cause if cause is not None or error.__suppress_context__ else error.__context__
    lines = []
    for index, item in enumerate(reversed(errors)):
        if index:
            lines.append(
                "\nThe above exception was the direct cause of the following exception:\n"
                if item.__cause__ is not None
                else "\nDuring handling of the above exception, another exception occurred:\n"
            )
        frames = traceback.format_list(traceback.extract_tb(item.__traceback__))
        if frames:
            lines.append("Traceback (most recent call last):\n")
            lines.extend(frames)
        lines.append(f"{type(item).__module__}.{type(item).__qualname__} (message left out)\n")
        if isinstance(item, BaseExceptionGroup) and depth < 2:
            for number, nested in enumerate(item.exceptions[:_MAX_NESTED], 1):
                lines.append(f"\n  Grouped exception {number} of {len(item.exceptions)}:\n")
                lines.extend(
                    "  " + line
                    for line in "".join(_chain(nested, seen, depth + 1)).splitlines(True)
                )
    return lines


def render(error: BaseException, entry: str, now: datetime) -> str:
    header = [
        "Gear Fifth crash record\n",
        f"time: {now.isoformat(timespec='seconds')}\n",
        f"gearfifth: {__version__}\n",
        f"entry point: {entry}\n",
        f"python: {platform.python_version()} ({sys.implementation.name})\n",
        f"platform: {platform.platform()} ({platform.machine()})\n",
        "Exception messages and local values are left out, so this record holds no "
        "prompt text, file contents or environment values.\n\n",
    ]
    return "".join(header + _chain(error, set()))


def write_record(error: BaseException, entry: str, home: Path | None = None) -> Path:
    folder = Path(Path.home() if home is None else home) / ".gearfifth/crash"
    private_directory(folder)
    now = datetime.now(timezone.utc)
    path = folder / f"{now.strftime('%Y%m%dT%H%M%SZ')}-{os.getpid()}-{entry}.txt"
    text = render(error, entry, now)
    # A key in use can be hidden only when the provider modules are loaded; nothing
    # more is imported while a crash is being recorded.
    common = sys.modules.get("gearfifth.providers.common")
    if common is not None:
        text = common.redact_records(text)
    fd = open_private(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL)
    with os.fdopen(fd, "w", encoding="utf-8") as stream:
        stream.write(text)
    records = sorted(item for item in folder.glob("*.txt") if item.is_file())
    for old in records[:-MAX_RECORDS]:
        try:
            old.unlink()
        except OSError:
            pass
    return path


def record_crash(error: BaseException, entry: str, home: Path | None = None) -> str:
    """Save a crash record and return one line for the user.

    When the record cannot be saved, the full traceback goes to stderr so the
    stack is not lost.
    """
    kind = type(error).__name__
    try:
        path = write_record(error, entry, home)
    except (OSError, GearFifthError) as failure:
        reason = (
            failure.message
            if isinstance(failure, GearFifthError)
            else failure.strerror or type(failure).__name__
        )
        traceback.print_exception(error, file=sys.stderr)
        return f"unexpected internal error ({kind}); no crash record was saved ({reason}), so the traceback is above"
    return f"unexpected internal error ({kind}); crash record saved to {path}"
