"""Bounded local session views; inspecting evidence never replays its actions."""

from __future__ import annotations

import asyncio
import copy
import difflib
import json
import os
import re
import threading
from dataclasses import dataclass
from pathlib import Path

from .core.checkpoints import UNKNOWN
from .core.team_storage import TeamStore
from .core.teams import TeamCoordinator
from .policy import PolicyState, prepared
from .protocol import GearFifthError
from .session import read_blob
from .tasks import wait_for_task
from .tools import filesystem as fs

MAX_FILES = 50
MAX_FILE_BYTES = 256 * 1024
MAX_DIFF_INPUT = 64 * 1024
MAX_DIFF_LINES = 4000
MAX_DIFF_BYTES = 8192
TOTAL_DIFF_BYTES = 64 * 1024
MAX_VIEW_BYTES = 256 * 1024
VIEWS = frozenset({"plan", "changes", "teams", "artifacts", "details"})
ARTIFACT_PAGE_BYTES = 16 * 1024


async def read_in_worker(read):
    """Await a detached, read-only daemon worker without joining stuck filesystem I/O.

    Runtime owns the single-worker reservation and shields this await from callers.
    A default-executor thread would be joined during process shutdown even after close.
    """
    loop = asyncio.get_running_loop()
    future = loop.create_future()

    def deliver(value, error):
        if not future.done():
            if error is None:
                future.set_result(value)
            else:
                future.set_exception(error)

    def run():
        try:
            value, error = read(), None
        except BaseException as caught:
            value, error = None, caught
        try:
            loop.call_soon_threadsafe(deliver, value, error)
        except RuntimeError:
            pass  # The loop has closed; detached reads own no cleanup or durable mutation.

    threading.Thread(target=run, name="gearfifth-inspection", daemon=True).start()
    return await future


def bounded_view(data: dict, collection: str) -> dict:
    """Bound the complete JSON view, including escaping and metadata."""
    result = copy.deepcopy(data)
    entries = result[collection]
    result.setdefault("truncated", False)
    # Preserve recent teams if a large legacy manifest fills the response.
    while len(json.dumps(result, ensure_ascii=False).encode()) > MAX_VIEW_BYTES - 512:
        if not entries:
            raise GearFifthError("output_limit", "Inspection metadata exceeds its display limit")
        entries.pop(0 if collection == "teams" else -1)
        result["truncated"] = True
    return result


def _diff(
    before: bytes | None,
    current: bytes | None,
    path: str,
    limit: int,
    *,
    from_label: str = "before",
    to_label: str = "current",
) -> dict:
    if before == current:
        return {"diff": "", "truncated": False}
    old, new = before or b"", current or b""
    if len(old) > MAX_DIFF_INPUT or len(new) > MAX_DIFF_INPUT:
        return {"diff": "", "truncated": True, "message": "File is too large for a diff preview."}
    try:
        if b"\0" in old or b"\0" in new:
            raise UnicodeError()
        # Lines end at "\n" only, as in git and diff -u; a form feed or a lone
        # carriage return stays inside its line.
        old_lines, new_lines = (
            re.findall(r"[^\n]*\n|[^\n]+", old.decode()),
            re.findall(r"[^\n]*\n|[^\n]+", new.decode()),
        )
    except UnicodeError:
        return {"diff": "", "truncated": False, "message": "Binary file; text diff unavailable."}
    if len(old_lines) + len(new_lines) > MAX_DIFF_LINES:
        return {
            "diff": "",
            "truncated": True,
            "message": "File has too many lines for a diff preview.",
        }
    parts, used, truncated = [], 0, False
    for line in difflib.unified_diff(
        old_lines,
        new_lines,
        fromfile=f"{from_label}/{path}" if before is not None else "/dev/null",
        tofile=f"{to_label}/{path}" if current is not None else "/dev/null",
    ):
        # Keep missing final newlines explicit instead of joining +/- lines.
        if not line.endswith("\n"):
            line += "\n\\ No newline at end of file\n"
        raw = line.encode()
        remaining = max(0, limit - used)
        parts.append(raw[:remaining].decode(errors="ignore"))
        used += min(len(raw), remaining)
        if len(raw) > remaining:
            truncated = True
            break
    return {"diff": "".join(parts), "truncated": truncated}


@dataclass(frozen=True)
class ChangeSnapshot:
    workspace: Path
    session_path: Path
    policy: PolicyState
    read_spec: dict
    read_limit: int
    files: tuple[dict, ...]
    total_files: int
    commands: int
    browser_directory: str | None = None


def capture_changes(agent) -> ChangeSnapshot:
    """Copy bounded metadata on the owning event loop, before any blocking I/O."""
    seen, files = set(), []
    for task in reversed(agent.checkpoints.tasks):
        for change in reversed(task["files"].values()):
            if change["after"] == change["before"] or change["path"] in seen:
                continue
            seen.add(change["path"])
            if len(files) < MAX_FILES:
                # Copy primitives explicitly: deepcopy would replace UNKNOWN's identity.
                files.append(
                    {
                        **change,
                        "task": task["seq"],
                        "restored": change["path"] in task["restored"],
                    }
                )
    policy = copy.copy(agent.policy)
    policy.denied_tools = set(agent.policy.denied_tools)
    policy.enforcement = copy.deepcopy(agent.policy.enforcement)
    policy.grants, policy.pending = set(), {}
    browser = agent.config.get("browser", {})
    return ChangeSnapshot(
        agent.workspace,
        agent.session.path,
        policy,
        copy.deepcopy(agent.tools.spec("read")),
        min(MAX_FILE_BYTES, agent.limits["file_read_max_bytes"]),
        tuple(files),
        len(seen),
        sum(task["commands"] for task in agent.checkpoints.tasks),
        browser.get("artifacts") if browser.get("server") else None,
    )


def _read_action(workspace: Path, path: Path) -> dict:
    return prepared(
        {"id": "inspect-change", "name": "read", "arguments": {"path": str(path)}},
        ["read"],
        workspace,
        [{"path": str(path), "access": "read", "precondition": {"kind": "none"}}],
    )


def _file_view(snapshot: ChangeSnapshot, change: dict, budget: int) -> dict:
    original = Path(change["path"])
    row = {
        "path": original.relative_to(snapshot.workspace).as_posix()
        if original.is_relative_to(snapshot.workspace)
        else "[outside workspace]",
        "task": change["task"],
        "state": "unavailable",
        "before": change["before"],
        "after": None if change["after"] is UNKNOWN else change["after"],
        "current": None,
        "diff": "",
        "truncated": False,
    }
    try:
        path = fs.resolve(snapshot.workspace, snapshot.workspace, str(original), True)
        snapshot.policy.check(_read_action(snapshot.workspace, path), snapshot.read_spec)
        try:
            current = fs.read(path, snapshot.read_limit)
        except FileNotFoundError:
            current = None
        digest = fs.sha256(current) if current is not None else None
        row["current"] = digest
        if change["after"] is UNKNOWN:
            row.update(
                state="unknown",
                message="Recorded action outcome is unknown; this preview cannot establish what ran.",
            )
        elif digest == change["before"]:
            row["state"] = "restored"
        elif digest != change["after"] or change["restored"]:
            row.update(
                state="diverged", message="The file differs from the recorded Gear Fifth result."
            )
        else:
            row["state"] = "changed"
        before = (
            read_blob(snapshot.session_path, change["before"], max_bytes=snapshot.read_limit)
            if change["before"] is not None
            else None
        )
        preview = _diff(before, current, row["path"], min(MAX_DIFF_BYTES, budget))
        if row["state"] == "unknown" and "message" in preview:
            preview["message"] = row["message"] + " " + preview["message"]
        row.update(preview)
    except (GearFifthError, OSError) as error:
        row.update(state="unavailable", diff="", message=str(error))
    return row


def read_changes(snapshot: ChangeSnapshot) -> dict:
    """Only detached state enters this read-only worker; no session lock is needed."""
    rows, budget = [], TOTAL_DIFF_BYTES
    for change in snapshot.files:
        row = _file_view(snapshot, change, budget)
        budget -= len(row["diff"].encode())
        rows.append(row)
    return {
        "files": rows,
        "total_files": snapshot.total_files,
        "commands": snapshot.commands,
        "truncated": snapshot.total_files > len(rows) or any(row["truncated"] for row in rows),
        "notice": "Latest recorded Gear Fifth checkpoint per path compared with current files. "
        "Command side effects and other workspace edits are not a complete part of this view. "
        "Inspection does not restore files or run checks.",
    }


def recheck_changes(agent, data: dict) -> dict:
    """Apply current read policy before publishing a completed asynchronous preview."""
    spec = agent.tools.spec("read")
    for row in data["files"]:
        if row["state"] == "unavailable":
            continue
        try:
            agent.policy.check(_read_action(agent.workspace, agent.workspace / row["path"]), spec)
        except GearFifthError as error:
            row.update(state="unavailable", diff="", current=None, message=str(error))
    return data


def changes(agent) -> dict:
    """Synchronous embedder view sharing the same snapshot and secure read path."""
    return recheck_changes(agent, read_changes(capture_changes(agent)))


def _artifact_row(snapshot: ChangeSnapshot, original: Path) -> dict:
    row = {
        "path": original.relative_to(snapshot.workspace).as_posix()
        if original.is_relative_to(snapshot.workspace)
        else "[outside workspace]",
        "state": "unavailable",
    }
    try:
        path = fs.resolve(snapshot.workspace, snapshot.workspace, str(original), True)
        snapshot.policy.check(_read_action(snapshot.workspace, path), snapshot.read_spec)
        metadata = path.stat()
        row.update(state="available" if path.is_file() else "unavailable", bytes=metadata.st_size)
    except (GearFifthError, OSError) as error:
        row["message"] = str(error)
    return row


def _browser_artifacts(snapshot: ChangeSnapshot) -> tuple[list[Path], bool, str]:
    """Scan only the selected output directory: 200 entries, four levels, no links."""
    if not snapshot.browser_directory:
        return [], False, ""
    pending = [(snapshot.workspace / snapshot.browser_directory, 0)]
    found, remaining, truncated, notice = [], 200, False, ""
    while pending and remaining:
        directory, depth = pending.pop()
        try:
            directory = fs.resolve(snapshot.workspace, snapshot.workspace, str(directory), True)
            snapshot.policy.check(_read_action(snapshot.workspace, directory), snapshot.read_spec)
            if not directory.exists():
                continue
            with os.scandir(directory) as entries:
                for entry in entries:
                    remaining -= 1
                    try:
                        entry.name.encode("utf-8")
                        path = fs.resolve(snapshot.workspace, snapshot.workspace, entry.path, False)
                        snapshot.policy.check(
                            _read_action(snapshot.workspace, path), snapshot.read_spec
                        )
                        if entry.is_dir(follow_symlinks=False):
                            if depth < 3:
                                pending.append((path, depth + 1))
                            else:
                                truncated = True
                        elif entry.is_file(follow_symlinks=False):
                            found.append((path, entry.stat(follow_symlinks=False).st_mtime_ns))
                    except (GearFifthError, OSError, UnicodeError):
                        pass
                    if not remaining:
                        truncated = True
                        break
        except (GearFifthError, OSError) as error:
            notice = f"Browser evidence is unavailable: {error}"
    found.sort(key=lambda item: (-item[1], item[0].as_posix()))
    return [path for path, _ in found], truncated or bool(pending), notice


def read_artifacts(snapshot: ChangeSnapshot) -> dict:
    browser, partial, warning = _browser_artifacts(snapshot)
    candidates = list(dict.fromkeys([*browser, *(Path(file["path"]) for file in snapshot.files)]))
    rows = [_artifact_row(snapshot, path) for path in candidates[:MAX_FILES]]
    total = max(snapshot.total_files, len(candidates))
    truncated = partial or total > len(rows)
    notice = "Files created or changed by Gear Fifth's file tools. Preview reads current bytes locally; it makes no model request. Command-created files may be absent; use /artifacts PATH to inspect one."
    if snapshot.browser_directory:
        notice += " Includes the configured browser output folder, newest files first. These files are observed evidence, not proof that a browser task succeeded. Browser scans are bounded; totals can be lower bounds."
    if warning:
        notice += " " + warning
    return {
        "files": rows,
        "total_files": total,
        "truncated": truncated,
        "notice": notice,
        **({"total_files_at_least": truncated} if snapshot.browser_directory else {}),
    }


def read_artifact(snapshot: ChangeSnapshot, value: str, offset: int, expected: str | None) -> dict:
    path = fs.resolve(snapshot.workspace, snapshot.workspace, value, False)
    snapshot.policy.check(_read_action(snapshot.workspace, path), snapshot.read_spec)
    raw = fs.read(path, snapshot.read_limit)
    digest = fs.sha256(raw)
    if expected is not None and digest != expected:
        raise GearFifthError("stale_read", "Artifact changed between pages; reopen its first page")
    if offset > len(raw):
        raise GearFifthError("invalid_arguments", "Artifact offset is beyond the file")
    result = {
        "path": path.relative_to(snapshot.workspace).as_posix(),
        "bytes": len(raw),
        "sha256": digest,
        "offset": offset,
        "next_offset": None,
    }
    try:
        raw.decode("utf-8")
        if b"\0" in raw:
            raise UnicodeError()
    except UnicodeError:
        return {
            **result,
            "kind": "binary",
            "text": "",
            "message": "Binary file; text preview is unavailable.",
        }
    try:
        raw[:offset].decode("utf-8")
    except UnicodeError:
        raise GearFifthError(
            "invalid_arguments", "Artifact offset splits a UTF-8 character"
        ) from None
    text = raw[offset : offset + ARTIFACT_PAGE_BYTES].decode("utf-8", errors="ignore")
    end = offset + len(text.encode())
    return {
        **result,
        "kind": "text",
        "text": text,
        "line": raw[:offset].count(b"\n") + 1,
        "next_offset": end if end < len(raw) else None,
    }


@dataclass(frozen=True)
class TeamSessionSnapshot:
    directory: Path
    id: str
    events: tuple[dict, ...]


@dataclass(frozen=True)
class TeamSnapshot:
    session: TeamSessionSnapshot
    workspace: Path
    options: dict
    busy: bool
    access: ChangeSnapshot


def capture_teams(agent) -> TeamSnapshot:
    # Preserve creation order and only the latest journal binding for each team.
    # The stored snapshot carries at most 20 records, not the live event list.
    identifiers, latest = set(), {}
    for event in agent.session.events:
        kind = event["kind"]
        if kind["type"] != "team_updated":
            continue
        identifier = kind["team_id"]
        if identifier not in identifiers:
            identifiers.add(identifier)
            if len(latest) == 20:
                latest.pop(next(iter(latest)))
            latest[identifier] = kind
        elif identifier in latest:
            latest[identifier] = kind
    options = copy.deepcopy(agent.teams.options)
    options["older_teams"] = max(0, len(identifiers) - 20)
    receipts = []
    for event in reversed(agent.session.events):
        kind = event["kind"]
        if kind.get("team") in latest and kind["type"] in {
            "user_steering",
            "team_message",
            "team_message_applied",
        }:
            # At most 20 teams × 16 messages × (8 recipients + acceptance).
            if len(receipts) == 2880:
                break
            receipts.append(
                {
                    "seq": event["seq"],
                    "kind": {
                        key: copy.deepcopy(kind[key])
                        for key in ("type", "team", "workers", "worker", "message")
                        if key in kind
                    },
                }
            )
    return TeamSnapshot(
        TeamSessionSnapshot(
            agent.session.directory,
            agent.session.id,
            tuple({"kind": copy.deepcopy(kind)} for kind in latest.values())
            + tuple(reversed(receipts)),
        ),
        agent.workspace,
        options,
        agent._busy,
        capture_changes(agent),
    )


def read_teams(snapshot: TeamSnapshot) -> dict:
    # Construct a detached store: its read method uses only immutable paths and
    # captured journal digests; no live session, callback or coordinator crosses threads.
    store = TeamStore(snapshot.session, snapshot.workspace, None)
    result = TeamCoordinator.status_from_store(store, snapshot.options, snapshot.busy)
    result["older_teams"] = snapshot.options["older_teams"]
    budget, count = TOTAL_DIFF_BYTES, 0
    for team in reversed(result["teams"]):
        for proposal in team.get("changes", []):
            if count >= MAX_FILES or budget <= 0:
                proposal.update(diff="", preview_state="omitted", truncated=True)
                continue
            count += 1
            _proposal_view(snapshot.access, proposal, budget)
            budget -= len(proposal["diff"].encode())
    result["notice"] = (
        "Staged proposals are unverified. Diffs compare current workspace files with "
        "proposed contents. Applying a team uses normal approvals and rejects changed baselines."
    )
    return result


def _proposal_view(access: ChangeSnapshot, proposal: dict, budget: int) -> None:
    proposal.update(diff="", preview_state="unavailable", truncated=False)
    try:
        path = fs.resolve(access.workspace, access.workspace, proposal["path"], True)
        access.policy.check(_read_action(access.workspace, path), access.read_spec)
        try:
            current = fs.read(path, access.read_limit)
        except FileNotFoundError:
            current = None
        digest = fs.sha256(current) if current is not None else None
        staged = read_blob(access.session_path, proposal["after"], max_bytes=access.read_limit)
        proposal["preview_state"] = (
            "applied"
            if digest == proposal["after"]
            else "ready"
            if digest == proposal["base"]
            else "diverged"
        )
        proposal.update(
            _diff(
                current,
                staged,
                proposal["path"],
                min(MAX_DIFF_BYTES, budget),
                from_label="workspace",
                to_label="proposal",
            )
        )
    except (GearFifthError, OSError) as error:
        proposal.update(diff="", preview_state="unavailable", message=str(error))


def recheck_teams(agent, data: dict) -> dict:
    spec = agent.tools.spec("read")
    for team in data["teams"]:
        for proposal in team.get("changes", []):
            try:
                agent.policy.check(
                    _read_action(agent.workspace, agent.workspace / proposal["path"]), spec
                )
            except GearFifthError as error:
                proposal.update(diff="", preview_state="unavailable", message=str(error))
    return data


class InspectionReader:
    """One detached read worker shared by API views and local slash commands."""

    def __init__(self, agent, *, closed=lambda: False):
        self.agent, self.closed = agent, closed
        self.task: asyncio.Task | None = None

    def _check(self, view: str) -> None:
        if self.closed():
            raise GearFifthError("session_closed", "Session is not open")
        if not isinstance(view, str) or view not in VIEWS:
            raise GearFifthError(
                "invalid_arguments",
                "Inspection view must be plan, changes, teams, artifacts or details",
            )

    async def inspect(self, view: str, **options) -> dict:
        self._check(view)
        if view == "details":
            from .details import capture_details, inspect_details

            if self.task is not None:
                raise GearFifthError("busy", "An inspection is already running")
            snapshot = capture_details(self.agent.session)

            async def read():
                data = await read_in_worker(lambda: inspect_details(snapshot, **options))
                self._check(view)
                return {"view": view, "data": data}

            task = asyncio.create_task(read())
            self.task = task
            task.add_done_callback(self._finished)
            return await wait_for_task(task)
        if options:
            raise GearFifthError("invalid_arguments", "Only Details accepts paging options")
        if view == "plan":
            return {"view": view, "data": bounded_view(self.agent.plan_status(), "steps")}
        if self.task is not None:
            raise GearFifthError("busy", "An inspection is already running")
        snapshot = capture_teams(self.agent) if view == "teams" else capture_changes(self.agent)
        task = asyncio.create_task(self._read(view, snapshot))
        self.task = task
        task.add_done_callback(self._finished)
        # A cancelled waiter must keep the worker reserved until the read really ends.
        return await wait_for_task(task)

    async def artifact(self, path: str, offset: int = 0, sha256: str | None = None) -> dict:
        self._check("artifacts")
        if not isinstance(path, str) or not path or "\0" in path or len(path.encode()) > 4096:
            raise GearFifthError("invalid_arguments", "Artifact path must be 1–4096 UTF-8 bytes")
        if type(offset) is not int or not 0 <= offset <= MAX_FILE_BYTES:
            raise GearFifthError("invalid_arguments", "Invalid artifact byte offset")
        if sha256 is not None and (
            not isinstance(sha256, str)
            or len(sha256) != 64
            or any(char not in "0123456789abcdef" for char in sha256)
        ):
            raise GearFifthError("invalid_arguments", "Invalid artifact revision")
        if self.task is not None:
            raise GearFifthError("busy", "An inspection is already running")
        snapshot = capture_changes(self.agent)

        async def read():
            result = await read_in_worker(lambda: read_artifact(snapshot, path, offset, sha256))
            self._check("artifacts")
            self.agent.policy.check(
                _read_action(self.agent.workspace, self.agent.workspace / result["path"]),
                self.agent.tools.spec("read"),
            )
            return result

        task = asyncio.create_task(read())
        self.task = task
        task.add_done_callback(self._finished)
        return await wait_for_task(task)

    async def git_changes(self, path: str | None = None) -> dict:
        """The working tree's changes as git reports them (see git_changes.py), read
        in the same single detached worker as the other file views."""
        from .git_changes import read_git_changes, recheck

        if self.closed():
            raise GearFifthError("session_closed", "Session is not open")
        if path is not None and (
            not isinstance(path, str) or not path or "\0" in path or len(path.encode()) > 4096
        ):
            raise GearFifthError("invalid_arguments", "path must be 1–4096 UTF-8 bytes")
        if self.task is not None:
            raise GearFifthError("busy", "An inspection is already running")
        snapshot = capture_changes(self.agent)

        async def read():
            data = await read_in_worker(
                lambda: read_git_changes(
                    snapshot.workspace, snapshot.policy, snapshot.read_spec, path=path
                )
            )
            if self.closed():
                raise GearFifthError("session_closed", "Session is not open")
            return recheck(
                self.agent.policy, self.agent.tools.spec("read"), self.agent.workspace, data
            )

        task = asyncio.create_task(read())
        self.task = task
        task.add_done_callback(self._finished)
        return await wait_for_task(task)

    def _finished(self, task: asyncio.Task) -> None:
        if self.task is task:
            self.task = None
        if not task.cancelled():
            task.exception()  # Retrieve errors even after every caller has disconnected.

    async def _read(self, view: str, snapshot) -> dict:
        def read():
            data = (
                read_teams(snapshot)
                if view == "teams"
                else read_artifacts(snapshot)
                if view == "artifacts"
                else read_changes(snapshot)
            )
            return bounded_view(data, "teams" if view == "teams" else "files")

        data = await read_in_worker(read)
        self._check(view)
        if view == "changes":
            data = recheck_changes(self.agent, data)
        elif view == "teams":
            data = recheck_teams(self.agent, data)
        elif view == "artifacts":
            data = recheck_changes(self.agent, data)
        return {"view": view, "data": data}
