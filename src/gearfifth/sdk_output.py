"""Private, bounded, opt-in snapshots of clipped SDK tool results."""

from __future__ import annotations

import hashlib
import json
import os
import re
from pathlib import Path

from .execution.logs import match_page
from .execution.storage import (
    load_json,
    lock_file,
    open_private,
    private_directory,
    save_bytes,
    save_json,
)
from .protocol import GearFifthError
from .providers.common import redact_records

LIMIT = 1024 * 1024
KEEP = 8
ID = re.compile(r"ext-[0-9a-f]{24}\Z")


def unavailable() -> GearFifthError:
    return GearFifthError("invalid_arguments", "Extension output is unavailable or expired")


def _scope(context: dict) -> tuple[Path, bytes]:
    session = context.get("session")
    path = getattr(session, "path", None)
    if not isinstance(path, Path) or path.is_symlink() or not path.is_file():
        raise unavailable()
    workspace = hashlib.sha256(os.fsencode(context["workspace"])).hexdigest()
    return path.with_suffix(".sdk-output"), f"{session.id}\n{workspace}\n".encode()


def _id(raw: bytes) -> str:
    return "ext-" + hashlib.sha256(raw).hexdigest()[:24]


def _committed(folder: Path) -> list[str]:
    try:
        ids = load_json(folder / "index.json", 1024).get("ids")
    except FileNotFoundError:
        return []
    if (
        not isinstance(ids, list)
        or len(ids) > KEEP
        or not all(isinstance(key, str) and ID.fullmatch(key) for key in ids)
        or len(set(ids)) != len(ids)
    ):
        raise unavailable()
    return ids


def _prune(folder: Path, keep: list[str]) -> None:
    for path in folder.glob("ext-*"):
        if path.name not in keep:
            path.unlink()


def save(context: dict, name: str, binding: str, text: str) -> str:
    folder, scope = _scope(context)
    raw = scope + f"{name}\n{binding}\n".encode() + text.encode()
    identifier = _id(raw)
    private_directory(folder.parent, create=False)
    private_directory(folder)
    with lock_file(folder / "lock"):
        committed = _committed(folder)
        # Clear a killed writer's temporary or unpublished body before reserving space.
        for pending in folder.glob(".pending-*"):
            pending.unlink()
        _prune(folder, committed)
        save_bytes(folder / identifier, raw)
        newest = [identifier, *(key for key in committed if key != identifier)][:KEEP]
        # This atomic rename publishes the new handle and expires the oldest together.
        save_json(folder / "index.json", {"ids": newest})
        _prune(folder, newest)
    return identifier


def _page(raw: bytes, start: int, query: bytes | None, budget: int) -> dict:
    """Begin a query page at its hit, even when there are only 64 bytes for the reply."""
    page = {}
    if query is not None:
        found = raw.find(query, start)
        page["query_found"] = found >= 0
        start = found if found >= 0 else len(raw)
    start = min(start, len(raw))
    while start < len(raw) and raw[start] & 0xC0 == 0x80:
        start += 1
    text = raw[start : start + budget].decode("utf-8", errors="ignore")
    while True:
        end = start + len(text.encode())
        page.update(text=text, next_offset=end if end < len(raw) else None)
        excess = len(json.dumps(page, ensure_ascii=False, separators=(",", ":")).encode()) - budget
        if excess <= 0:
            return page
        if not text:
            raise GearFifthError("invalid_arguments", "Output budget is too small for a page")
        # An escaped control character can take six serialized bytes.
        text = text[: max(0, len(text) - max(1, excess // 6))]


def read(args: dict, context: dict, integrations: dict, budget: int) -> tuple[dict, bool]:
    identifier = args["id"]
    if not context or not context.get("session") or not ID.fullmatch(identifier):
        raise unavailable()
    policy = context["policy"]
    if context["mode"] != "build" or policy.enforcement.get("kind") != "host":
        raise unavailable()
    folder, scope = _scope(context)
    if not private_directory(folder, create=False):
        raise unavailable()
    try:
        with lock_file(folder / "lock", shared=True):
            if identifier not in _committed(folder):
                raise unavailable()
            with os.fdopen(open_private(folder / identifier), "rb") as stream:
                raw = stream.read(LIMIT + 1025)
    except OSError as error:
        raise unavailable() from error
    if len(raw) > LIMIT + 1024 or _id(raw) != identifier or not raw.startswith(scope):
        raise unavailable()
    try:
        source, binding, text = raw[len(scope) :].split(b"\n", 2)
        name = source.decode("ascii")
        captured = text.decode()
    except (ValueError, UnicodeError) as error:
        raise unavailable() from error
    tool = integrations.get(name)
    if (
        not getattr(tool, "retain_output", False)
        or tool.binding.encode() != binding
        or name in policy.denied_tools
    ):
        raise unavailable()
    if args.get("stream") not in (None, "stdout"):
        raise GearFifthError("invalid_arguments", "An extension result has one text stream")
    # A credential may have become known since the snapshot was first written.
    data = redact_records(captured).encode()
    start = args.get("offset") or 0
    needle = (args.get("query") or "").encode() or None
    matches = args.get("max_matches")
    if matches is not None:
        if needle is None:
            raise GearFifthError("invalid_arguments", "max_matches requires a literal query")
        page = match_page(data, needle, start, matches, budget, {})
        return page, page["next_match_offset"] is not None
    page = _page(data, start, needle, budget)
    return page, page["next_offset"] is not None
