"""Undo: save the workspace before commands, then put files back on request.

Every task and every restore is an entry in a timeline. Going back to before an
entry puts each file that entry or a later one changed back to its state before
its first recorded change, as long as Gear Fifth knows that state:

- edit tools record each file's content before and after (``checkpoint_saved``);
- before a command that can change files, the workspace is saved, and saved
  again when the command has finished (``workspace_saves``); the difference is
  what the command changed, including deletions, new files, folders, links and
  permissions;
- a restore records what it overwrote, so a restore can itself be undone.

A restore never silently overwrites a change made after the point it goes back
to: when a file differs from what Gear Fifth last left there, or a later entry
changed it, the user is asked once, with the list of what would be lost.
"""

from __future__ import annotations

import asyncio
import errno
import hashlib
import inspect
import os
import stat
import threading
import uuid
from bisect import bisect_right
from dataclasses import dataclass
from pathlib import Path

from ..policy import prepared, protected_path
from ..protocol import GearFifthError
from ..session import has_blob
from ..tools.filesystem import ChangedSinceProposed, FileTooLarge
from .checkpoints import UNKNOWN, Checkpoints
from .history import undo_note
from .workspace_saves import CHUNK, SaveStopped, WorkspaceSaves, key, state_of

LISTED = 9  # One key per choice: the list holds at most nine entries.
NOTE_FILES = 20  # Paths named in the note the model sees after a restore.
SHOWN_LOST = 12  # Paths named in the question before discarding later changes.
KEEP_BYTES = 256 << 20  # Largest unsaved file a restore reads into memory to keep it.
# Events that may follow a command before its hooks are done; the save after the
# command waits for them, so what a hook changes counts with the command.
HOOK_EVENTS = frozenset(
    {"hook_started", "hook_finished", "approval_requested", "approval_resolved", "warning"}
)
REASONS = {
    "outside": "changed outside Gear Fifth",
    "later": "a later task changed it",
    "unknown": "the outcome of its last change is unknown",
    "intervening": "the file changed between Gear Fifth edits",
}


@dataclass(frozen=True)
class UndoCoverage:
    """Whether undo will cover a prepared action.

    ``covered`` is True when nothing would need undoing (a read), or when undo can
    put back every effect: files an edit tool changes, or a command whose
    workspace save succeeded and whose effects stay inside the workspace.
    ``saved`` says whether the workspace files a command changes can be put back,
    even when ``covered`` is False because the command can reach further.
    ``reason`` says in plain words why an action is not covered.
    """

    covered: bool
    reason: str = ""
    saved: bool = False


async def undo_coverage(agent, action: dict) -> UndoCoverage:
    """Answer for the approval policy: will undo cover this prepared action?

    It may save the workspace first (bounded by the save time limit), so call it
    after the action is prepared and before asking the user.
    """
    return await agent.checkpoints.coverage(agent, action)


def _same(first, second) -> bool:
    """Whether two states match; a file state without a mode matches any mode."""
    if first is UNKNOWN or second is UNKNOWN:
        return False
    if first is None or second is None:
        return first is None and second is None
    if first[0] != second[0]:
        return False
    if first[0] == "f":
        return first[2] == second[2] and (
            first[1] is None or second[1] is None or first[1] == second[1]
        )
    return tuple(first) == tuple(second)


def _observed(entry) -> tuple | None:
    """What a restore checks, just before changing a path, to see it is still as planned."""
    if entry is None:
        return None
    if entry[0] == "f":
        return ("f", entry[1], *entry[3:])
    return tuple(entry)


@dataclass
class _Record:
    path: str
    start: int
    end: int
    before: object
    after: object
    entry: int
    edit_gaps: tuple = ()


def _file_state(digest):
    if digest is None or digest is UNKNOWN:
        return digest
    return ("f", None, digest)


def _unaccounted_edit(records: list[_Record]) -> bool:
    """Whether a change between direct edits lacks a matching chain of command snapshots."""
    for record in records:
        for start, end, previous, following in record.edit_gaps:
            state = _file_state(previous)
            first = bisect_right(records, start, key=lambda item: item.start)
            for i in range(first, len(records)):
                command = records[i]
                if command.start >= end:
                    break
                if command.end >= end or not _same(state, command.before):
                    return True
                state = command.after
            if not _same(state, _file_state(following)):
                return True
    return False


class Undo:
    """Undo for one agent. Saves run in worker threads; one at a time."""

    def __init__(self, agent, checkpoints: Checkpoints):
        self.agent, self.checkpoints = agent, checkpoints
        path = getattr(agent.session, "path", None)
        self.store = (
            WorkspaceSaves(Path(path).with_suffix(".checkpoints") / "workspace", agent.workspace)
            if path is not None
            else None
        )
        self.thread: threading.Thread | None = None
        self.due: str | None = None
        self.saved_calls: set[str] = set()
        self.warned = False

    # Saves around commands ---------------------------------------------------------

    def changes_files(self, action: dict) -> bool:
        """A command that can change workspace files, run now and not in the background."""
        effects = action.get("effects", [])
        if "execute" not in effects or "background" in effects or action.get("read_only"):
            return False
        if self.agent.config.get("model_role") == "team":
            # A subagent in a team changes a private copy; its work reaches the workspace
            # only through integration, which edit checkpoints cover.
            return False
        enforcement = self.agent.policy.enforcement
        return not (enforcement.get("kind") == "os" and enforcement.get("fs") == "read_only")

    async def before_command(self, action: dict) -> None:
        if self.store is None:
            return
        if not self.changes_files(action):
            if "write" in action.get("effects", ()):
                # A previous command's after-image must precede this write.
                await self._wait()
            return
        await self._wait()
        call = action["call"]["id"]
        try:
            number = await self._save("before", call)
        except SaveStopped as stopped:
            await self._warn(stopped)
            number = None
        else:
            self.saved_calls.add(call)
        await self.agent._record(
            {"type": "checkpoint_saved", "call_id": call, "files": [], "workspace": number}
        )

    def observe(self, event: dict) -> None:
        """Save again once a saved command and its hooks are done; finish before a task ends."""
        kind = event["kind"]
        name = kind["type"]
        if name == "tool_finished" and kind["result"]["call_id"] in self.saved_calls:
            call = kind["result"]["call_id"]
            self.saved_calls.discard(call)
            if self.due is not None:
                self._start_after(self.due)
            self.due = call
            if self.agent.hooks is None:
                self._start_after(call)
        elif self.due is not None and name not in HOOK_EVENTS:
            self._start_after(self.due)
        if name == "turn_ended":
            # The user gets control back only after the last save, so an edit the
            # user makes next can never be counted as the task's.
            self._join()

    def _start_after(self, call: str) -> None:
        self.due = None
        self._join()
        store = self.store

        def run():
            try:
                store.save("after", call)
            except (SaveStopped, OSError):
                # The changes then show as unknown, and a restore asks first.
                pass

        self.thread = threading.Thread(target=run, name="gearfifth-undo-save", daemon=True)
        self.thread.start()

    def _join(self) -> None:
        if self.thread is not None:
            self.thread.join()
            self.thread = None

    async def _wait(self) -> None:
        if self.due is not None:
            self._start_after(self.due)
        if self.thread is not None:
            await asyncio.to_thread(self.thread.join)
            self.thread = None

    async def _save(self, kind: str, call: str | None = None, cancel=None) -> int:
        """Save in a worker thread; Stop ends the save and the command does not run."""
        if cancel is None:
            cancel = getattr(self.agent, "_task_cancel", None)
        stop = threading.Event()
        work = asyncio.ensure_future(asyncio.to_thread(self.store.save, kind, call, stop))
        waiter = asyncio.ensure_future(cancel.wait()) if cancel is not None else None
        try:
            if waiter is not None:
                await asyncio.wait({work, waiter}, return_when=asyncio.FIRST_COMPLETED)
                if not work.done():
                    stop.set()
            return await work
        except SaveStopped:
            if cancel is not None and cancel.is_set():
                raise GearFifthError("cancelled", "Task stopped before the command ran") from None
            raise
        finally:
            if not work.done():
                # This coroutine was cancelled; the worker thread stops at its next check.
                stop.set()
            if waiter is not None:
                waiter.cancel()

    async def _warn(self, stopped: SaveStopped) -> None:
        """One warning when a copy for undo could not be made: what /undo can no longer
        put back (what commands change, from now on or this once), that Gear Fifth's own
        edits are still covered, why, and what to do. Every client shows it as recorded."""
        if stopped.lasting:
            if self.warned:
                return
            self.warned = True
            what = "From now on, /undo cannot put back what commands change in this session"
        else:
            what = "/undo cannot put back what this command changes"
        text = (
            f"{what}, because {stopped.message}. Gear Fifth's own file edits can still be undone."
        )
        if stopped.advice:
            text += " " + stopped.advice
        await self.agent._record({"type": "warning", "message": text})

    async def coverage(self, action: dict) -> UndoCoverage:
        effects = set(action.get("effects", []))
        if effects <= {"read"}:
            return UndoCoverage(True)
        if "background" in effects:
            return UndoCoverage(
                False, "it keeps running in the background, so undo cannot follow what it changes"
            )
        if "external" in effects:
            return UndoCoverage(False, "it runs in an outside tool, so undo cannot see its effects")
        if "network" in effects:
            return UndoCoverage(False, "it uses the network, and what it changes there stays")
        if "execute" not in effects:
            return UndoCoverage(True, saved=True)
        if not self.changes_files(action):
            return UndoCoverage(True, saved=True)
        if self.store is None:
            return UndoCoverage(False, "this session cannot save the workspace")
        await self._wait()
        try:
            await self._save("check")
        except SaveStopped as stopped:
            return UndoCoverage(False, stopped.message)
        enforcement = self.agent.policy.enforcement
        if enforcement.get("kind") != "os" or enforcement.get("fs") != "workspace_write":
            return UndoCoverage(
                False,
                "it runs without isolation, so what it changes outside the workspace "
                "or over the network cannot be undone",
                saved=True,
            )
        if enforcement.get("network") is not False:
            return UndoCoverage(
                False, "it can use the network, and what it changes there stays", saved=True
            )
        return UndoCoverage(True, saved=True)

    async def restorable_for(self, action: dict):
        """Save the workspace now and return a check of which paths undo can put back.

        The check, ``restorable(path)``, is for the classifier: deleting or replacing
        only such paths can be undone. None when this command gets no save.
        """
        if self.store is None or not self.changes_files(action):
            return None
        await self._wait()
        try:
            await self._save("check")
        except SaveStopped:
            return None
        return self.restorable

    def restorable(self, path: str) -> bool:
        """Whether the latest save holds ``path`` (a real path, or a glob pattern of
        real paths) and everything below it, so undo can put it back as it is now."""
        if any(ch in path for ch in "*?["):
            import glob

            return all(self.restorable(match) for match in glob.glob(path))
        workspace = os.path.realpath(self.agent.workspace)
        real = os.path.realpath(path)
        if real != workspace and not real.startswith(workspace.rstrip(os.sep) + os.sep):
            return False
        relative = "" if real == workspace else os.path.relpath(real, workspace)
        relative = relative.replace(os.sep, "/")
        if ".git" in relative.split("/"):
            return False
        store = self.store
        for item in store.left_out:
            if not relative or item == relative or item.startswith(relative + "/"):
                return False
            if relative.startswith(item + "/"):
                return False
        if not os.path.lexists(real):
            return True
        return not relative or relative in store.cache

    # The timeline --------------------------------------------------------------------

    def _relative(self, path: str) -> str | None:
        try:
            relative = Path(path).relative_to(self.agent.workspace)
        except ValueError:
            return None
        return relative.as_posix() if relative.parts else None

    def _records(self, index: int, now: int | None) -> tuple[list[_Record], int]:
        """What one entry changed, and how many of its commands ran without a save."""
        entry = self.checkpoints.entries[index]
        records, unsaved, store = [], 0, self.store
        if entry["kind"] == "restore":
            saved = (
                store.saves.get(entry["save"])
                if store is not None and entry["save"] is not None
                else None
            )
            for path, (before, after) in (saved or {}).get("records", {}).items():
                records.append(
                    _Record(
                        path, entry["seq"], entry["seq"], state_of(before), state_of(after), index
                    )
                )
            return records, unsaved
        for change in entry["files"].values():
            path = self._relative(change["path"])
            if path is None:
                continue
            if change["after"] == change["before"]:
                continue
            start = change.get("first", entry["seq"])
            records.append(
                _Record(
                    path,
                    start,
                    change.get("last", start),
                    _file_state(change["before"]),
                    _file_state(change["after"]),
                    index,
                    tuple(change.get("edit_gaps", ())),
                )
            )
        unsaved += entry.get("background", 0)
        for call, save in entry["saves"].items():
            first = save["save"]
            if first is None or store is None or first not in store.saves:
                unsaved += 1
                continue
            last = store.find("after", call, first)
            unknown = last is None
            if unknown:
                # No save after the command: compare with the next save of any kind.
                last = first + 1 if first < store.last else now
                if last is None:
                    unsaved += 1
                    continue
            end = save["finished"] or save["seq"]
            for path in sorted(store.changed_between(first, last)):
                before = state_of(store.state_at(first, path))
                after = UNKNOWN if unknown else state_of(store.state_at(last, path))
                if not _same(before, after):
                    records.append(_Record(path, save["seq"], end, before, after, index))
        return records, unsaved

    def _undone(self, index: int) -> bool:
        """Whether a later, complete restore went back to before this entry and still stands."""
        entries = self.checkpoints.entries
        entry = entries[index]
        if (
            entry["kind"] == "task"
            and not entry["saves"]
            and not any(item["kind"] == "restore" for item in entries[index + 1 :])
        ):
            return not Checkpoints.remaining(entry)
        for later in range(len(entries) - 1, index, -1):
            item = entries[later]
            if (
                item["kind"] == "restore"
                and item.get("complete", True)
                and item["target"] <= entry["seq"]
                and not self._undone(later)
            ):
                return True
        return False

    def _title(self, entry: dict) -> str:
        if entry["kind"] == "task":
            return entry["title"] or "(empty message)"
        if entry.get("selected_file"):
            return f"Restore {entry['selected_file']}"
        target = next(
            (item for item in self.checkpoints.entries if item["seq"] == entry["target"]), None
        )
        if target is not None and target["kind"] == "task":
            return f'Undo back to before "{target["title"]}"'
        return "Undo that put back an earlier undo"

    def _load(self) -> None:
        if self.store is not None:
            self.store.load()

    async def choices(self) -> list[dict]:
        """The numbered list: newest first, at most nine entries."""
        await self._wait()
        await asyncio.to_thread(self._load)
        entries = self.checkpoints.entries
        marks = {mark["task"] for mark in self.agent.conversation.marks}
        shown = []
        for index in range(len(entries) - 1, max(-1, len(entries) - 1 - LISTED), -1):
            entry = entries[index]
            records, unsaved = self._records(index, None)
            paths = {}
            for record in sorted(records, key=lambda item: item.start):
                first = paths.setdefault(record.path, [record.before, record.after])
                first[1] = record.after
            changed = sum(1 for before, after in paths.values() if not _same(before, after))
            shown.append(
                {
                    "number": len(shown) + 1,
                    "kind": entry["kind"],
                    "seq": entry["seq"],
                    "title": self._title(entry),
                    "files": changed,
                    "unsaved": unsaved,
                    "undone": self._undone(index),
                    "conversation": entry["kind"] == "task" and entry["seq"] in marks,
                }
            )
        return shown

    # Planning a restore ---------------------------------------------------------------

    def _current(self, path: str, now: int | None):
        """A path's state now and what to check before changing it."""
        if now is not None and path in self.store.cache:
            entry = self.store.cache[path]
            return state_of(entry), _observed(entry)
        return Writer(self.agent.workspace).look(path)

    def _plan(self, index: int, now: int | None, selected_file: str | None = None) -> dict:
        records, unsaved = [], 0
        for position in range(index, len(self.checkpoints.entries)):
            entry = self.checkpoints.entries[position]
            if selected_file is not None and entry["kind"] == "task" and entry["commands"]:
                # Workspace snapshots around commands can include other writers' work.
                # Only direct file checkpoints identify the exact preimage and postimage.
                raise GearFifthError(
                    "invalid_arguments",
                    "A workspace command ran since this task; use whole-task undo",
                )
            found, missing = self._records(position, now)
            records.extend(found)
            unsaved += missing
        by_path: dict[str, list[_Record]] = {}
        for record in records:
            by_path.setdefault(record.path, []).append(record)
        if selected_file is not None:
            items = by_path.get(selected_file, [])
            direct = self.checkpoints.entries[index]["files"].get(
                str(self.agent.workspace / selected_file), {}
            )
            if not direct or not items:
                raise GearFifthError(
                    "invalid_arguments", "That file has no saved change in this task"
                )
            if direct.get("edit_gaps") or any(item.entry != index for item in items):
                raise GearFifthError(
                    "stale_read", "Later work intervened between edits; nothing was restored"
                )
            if (
                direct.get("grouped")
                or not direct["before"]
                or not isinstance(direct["after"], str)
            ):
                raise GearFifthError(
                    "invalid_arguments",
                    "A grouped, structural or unknown change needs whole-task undo",
                )
            if protected_path(self.agent.workspace, self.agent.workspace / selected_file):
                raise GearFifthError("policy_denied", "This path cannot be restored")
            by_path = {selected_file: items}
        steps, lost, already = [], [], []
        workspace = self.agent.workspace
        for path, items in sorted(by_path.items()):
            if protected_path(workspace, workspace / path):
                continue
            items.sort(key=lambda item: (item.start, item.end))
            target = items[0].before
            latest = max(items, key=lambda item: item.end)
            own = [item for item in items if item.entry == index]
            current, observed = self._current(path, now)
            if _same(current, target):
                if not _same(target, latest.after):
                    already.append(path)
                continue
            if latest.after is UNKNOWN or own and max(own, key=lambda i: i.end).after is UNKNOWN:
                reason = "unknown"
            elif not _same(current, latest.after):
                reason = "outside"
            elif _unaccounted_edit(items):
                reason = "intervening"
            elif own and _same(current, max(own, key=lambda i: i.end).after):
                reason = None
            else:
                reason = "later"
            steps.append({"path": path, "target": target, "current": current, "check": observed})
            if reason:
                lost.append((path, reason))
        return {
            "index": index,
            "steps": steps,
            "lost": lost,
            "already": already,
            "unsaved": unsaved,
        }

    async def _now(self, cancel: asyncio.Event) -> int | None:
        """Save the current state, so the plan compares with it and a restore can be undone."""
        if self.store is None:
            return None
        try:
            return await self._save("now", cancel=cancel)
        except SaveStopped:
            return None

    def _latest(self) -> int | None:
        """The latest task with recorded changes that no standing restore went back past."""
        entries = self.checkpoints.entries
        for index in range(len(entries) - 1, -1, -1):
            entry = entries[index]
            if entry["kind"] != "task" or self._undone(index):
                continue
            if self._records(index, None)[0]:
                return index
        return None

    def _index(self, choice: int) -> int:
        entries = self.checkpoints.entries
        if type(choice) is not int or not 1 <= choice <= min(LISTED, len(entries)):
            raise GearFifthError(
                "invalid_arguments",
                f"Choose a number from 1 to {min(LISTED, len(entries))}; /undo list shows them"
                if entries
                else "Nothing to undo yet",
            )
        return len(entries) - choice

    # Restoring -----------------------------------------------------------------------

    async def undo(
        self, cancel: asyncio.Event, choice: int | None, restore: str, rewind_to, selected_file=None
    ):
        await self._wait()
        await asyncio.to_thread(self._load)
        if choice is None:
            index = self._latest()
            if index is None:
                raise GearFifthError("invalid_arguments", "No file changes to undo")
        else:
            index = self._index(choice)
        entry = self.checkpoints.entries[index]
        if selected_file is not None and entry["kind"] != "task":
            raise GearFifthError("invalid_arguments", "Choose a task to restore one of its files")
        report = {"restored": [], "commands": 0, "title": self._title(entry), "conversation": False}
        if restore in {"conversation", "both"}:
            marks = {mark["task"] for mark in self.agent.conversation.marks}
            if entry["kind"] != "task" or entry["seq"] not in marks:
                raise GearFifthError(
                    "invalid_arguments",
                    "That entry has no place in the conversation now: it is an undo, or the "
                    "conversation was shortened or rewound past it",
                )
        if restore in {"files", "both"}:
            report.update(await self._restore(index, cancel, selected_file))
        if restore in {"conversation", "both"}:
            if cancel.is_set():
                raise GearFifthError("cancelled", "Undo stopped before changing the conversation")
            await rewind_to(entry["seq"])
            report["conversation"] = True
        return report

    async def _ask(self, plan: dict, entry: dict, cancel: asyncio.Event) -> bool:
        approver = self.agent.approver
        if approver is None:
            return False
        lines = [f"Going back to before {self._quoted(entry)} would discard these later changes:"]
        for path, reason in plan["lost"][:SHOWN_LOST]:
            lines.append(f"  {path} · {REASONS[reason]}")
        if len(plan["lost"]) > SHOWN_LOST:
            lines.append(f"  and {len(plan['lost']) - SHOWN_LOST} more")
        lines.append("Restore anyway?")
        action = prepared(
            {"id": f"undo-{entry['seq']}", "name": "undo", "arguments": {"entry": entry["seq"]}},
            ["write"],
            self.agent.workspace,
            summary="\n".join(lines),
        )
        request = {
            "id": f"undo-{uuid.uuid4().hex}",
            "action": action,
            "policy_revision": self.agent.policy.revision,
            "reason": "Undo would discard changes made after the point it goes back to",
            "scopes": ["once"],
        }
        answer = approver(request)
        if not inspect.isawaitable(answer):
            response = answer
        else:
            question = asyncio.ensure_future(answer)
            stopped = asyncio.ensure_future(cancel.wait())
            try:
                await asyncio.wait({question, stopped}, return_when=asyncio.FIRST_COMPLETED)
                response = question.result() if question.done() else {"decision": "reject"}
            finally:
                question.cancel()
                stopped.cancel()
                await asyncio.gather(question, stopped, return_exceptions=True)
        if isinstance(response, bool):
            return response
        return isinstance(response, dict) and response.get("decision") == "approve"

    def _quoted(self, entry: dict) -> str:
        if entry["kind"] == "task":
            return f'"{entry["title"]}"' if entry["title"] else "that task"
        return "that undo"

    def _content(self, digest: str):
        """Saved content by hash: a saved workspace state, or an edit checkpoint."""
        if self.store is not None and self.store.has(digest):
            yield from self.store.open_blob(digest)
        else:
            yield self.agent.session.get_blob(digest)

    def _available(self, digest: str) -> bool:
        if self.store is not None and self.store.has(digest):
            return True
        path = getattr(self.agent.session, "path", None)
        return path is not None and has_blob(Path(path), digest)

    async def _restore(
        self, index: int, cancel: asyncio.Event, selected_file: str | None = None
    ) -> dict:
        async def checkpoint(*, changed=False):
            # Let the frontend receive Stop between individual file operations.
            await asyncio.sleep(0)
            if cancel.is_set():
                raise GearFifthError(
                    "cancelled",
                    "Undo stopped; any restored files remain recorded",
                    side_effect="possible" if changed else "none",
                )

        await checkpoint()
        now = None if selected_file is not None else await self._now(cancel)
        plan = await asyncio.to_thread(self._plan, index, now, selected_file)
        entry = self.checkpoints.entries[index]
        if selected_file is not None and plan["lost"]:
            raise GearFifthError(
                "stale_read", "This file changed since the task; nothing was restored"
            )
        if selected_file is not None and not plan["steps"]:
            return {"restored": [], "kept": [], "commands": 0, "unsaved": 0}
        missing = [
            step["path"]
            for step in plan["steps"]
            if step["target"] is not None
            and step["target"][0] == "f"
            and not self._available(step["target"][2])
        ]
        if missing:
            raise GearFifthError(
                "session_io",
                f"The saved copy of {missing[0]} is missing, so nothing was restored",
            )
        if plan["lost"] and not await self._ask(plan, entry, cancel):
            await checkpoint()
            raise GearFifthError(
                "approval_rejected",
                "Undo stopped: nothing was restored, and the later changes were kept",
            )
        await asyncio.to_thread(self._keep_current, plan)
        writer = Writer(self.agent.workspace)
        workspace = self.agent.workspace
        restored, records, kept = [], {}, []
        complete = False
        try:
            for step in _ordered(plan["steps"]):
                await checkpoint(changed=bool(restored))
                result = await self._apply(writer, step)
                if result == "kept":
                    kept.append(step["path"])
                    continue
                restored.append(step["path"])
                records[step["path"]] = (step["current"], step["target"])
            complete = True
        finally:
            shown = [str(workspace / path) for path in restored + plan["already"]]
            if shown or complete:
                saved = None
                if self.store is not None and records:
                    try:
                        saved = await asyncio.to_thread(self.store.keep, {}, records)
                    except (SaveStopped, OSError):
                        # The files are restored; only undoing this restore is lost.
                        saved = None
                event = {
                    "type": "files_restored",
                    "task": entry["seq"],
                    "files": shown[:NOTE_FILES],
                    "count": len(shown),
                    # Older journal readers interpret complete as a rewind of every file.
                    "complete": complete and selected_file is None,
                }
                if selected_file is not None:
                    event["selected_file"] = selected_file
                if saved is not None:
                    event["saved"] = saved
                await self.agent._record(event)
                if shown:
                    self.agent.conversation.add_note(
                        undo_note(event["files"], str(self.agent.workspace))
                    )
        return {
            "restored": shown,
            "kept": kept,
            "commands": plan["unsaved"],
            "unsaved": plan["unsaved"],
        }

    def _keep_current(self, plan: dict) -> None:
        """Save what the restore overwrites that no save holds yet, before writing anything."""
        contents = {}
        for step in plan["steps"]:
            current = step["current"]
            if current is None or current[0] != "f" or self._available(current[2]):
                continue
            if step["check"][2] > KEEP_BYTES:
                raise GearFifthError(
                    "session_io",
                    f"{step['path']} is too large to save before overwriting it, "
                    "so nothing was restored",
                )
            data = Writer(self.agent.workspace).read(step["path"])
            if hashlib.sha256(data).hexdigest() != current[2]:
                raise GearFifthError(
                    "stale_read", f"{step['path']} changed while undo was preparing"
                )
            contents[current[2]] = data
        if not contents:
            return
        if self.store is None:
            raise GearFifthError(
                "session_io", "The current files could not be saved first, so nothing was restored"
            )
        try:
            self.store.keep(contents, {}, kind="blobs")
        except (SaveStopped, OSError) as error:
            raise GearFifthError(
                "session_io",
                "The current files could not be saved first, so nothing was restored "
                f"({getattr(error, 'message', None) or error})",
            ) from error

    async def _apply(self, writer: Writer, step: dict):
        target, current = step["target"], step["current"]
        path = step["path"]
        tools = self.agent.tools
        limit = getattr(tools, "limits", {}).get("file_read_max_bytes", 256 * 1024)
        # Content an edit tool changed goes back through the tool boundary, as it always
        # has; everything else, and anything large, goes through the writer below.
        if (
            hasattr(tools, "checkpoint_restore")
            and target is not None
            and target[0] == "f"
            and target[1] is None
            and (current is None or current[0] == "f" and step["check"][2] <= limit)
        ):
            data = b"".join(self._content(target[2]))
            if len(data) <= limit:
                try:
                    await _call(
                        tools.checkpoint_restore,
                        writer.workspace / path,
                        data,
                        current[2] if current is not None else None,
                    )
                except (ChangedSinceProposed, FileTooLarge):
                    # Changed (or grown past the limit) after the plan: as Writer says it.
                    raise GearFifthError(
                        "stale_read", f"{path} changed while undo was running; it was left as it is"
                    ) from None
                return "restored"
        return await asyncio.to_thread(writer.apply, step, self._content)


async def _call(function, *arguments):
    result = function(*arguments)
    if inspect.isawaitable(result):
        await result


def _ordered(steps: list[dict]) -> list[dict]:
    """Each step once: removals (folders deepest first), new folders (shallowest first), the rest.

    A step whose path changes kind (a file where a folder was) runs where its
    removal belongs; it then makes its target at once.
    """

    def kind(state):
        return None if state is None else state[0]

    def depth(step):
        return step["path"].count("/")

    phases = ([], [], [], [])
    for step in steps:
        current, target = kind(step["current"]), kind(step["target"])
        if current is not None and current != target:
            phases[1 if current == "d" else 0].append(step)
        elif target == "d":
            phases[2].append(step)
        else:
            phases[3].append(step)
    phases[1].sort(key=depth, reverse=True)
    phases[2].sort(key=depth)
    return [step for phase in phases for step in phase]


class Writer:
    """Changes paths inside the workspace through no-follow folder handles.

    A link or file that a command put where a folder belongs is never followed:
    the restore stops instead of writing outside the workspace.
    """

    FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC

    def __init__(self, workspace: Path):
        self.workspace = Path(workspace)

    def _folder(self, path: str, *, create: bool = False) -> tuple[int, str]:
        parts = path.split("/")
        fd = os.open(self.workspace, self.FLAGS)
        try:
            for part in parts[:-1]:
                try:
                    following = os.open(part, self.FLAGS, dir_fd=fd)
                except FileNotFoundError:
                    if not create:
                        raise
                    os.mkdir(part, 0o755, dir_fd=fd)
                    following = os.open(part, self.FLAGS, dir_fd=fd)
                os.close(fd)
                fd = following
        except OSError:
            os.close(fd)
            raise
        return fd, parts[-1]

    def look(self, path: str):
        """The state of a path and what a restore checks before changing it."""
        try:
            fd, name = self._folder(path)
        except OSError as error:
            if isinstance(error, FileNotFoundError) or error.errno in {errno.ENOTDIR, errno.ELOOP}:
                # Links are never followed: below a file or a link, the path does not exist.
                return None, None
            return ("x",), ("x",)
        try:
            try:
                info = os.stat(name, dir_fd=fd, follow_symlinks=False)
            except FileNotFoundError:
                return None, None
            mode = stat.S_IMODE(info.st_mode)
            if stat.S_ISDIR(info.st_mode):
                return ("d", mode), ("d", mode)
            if stat.S_ISLNK(info.st_mode):
                target = os.fsdecode(os.readlink(name, dir_fd=fd))
                return ("l", target), ("l", target)
            if not stat.S_ISREG(info.st_mode):
                return ("x",), ("x",)
            hasher = hashlib.sha256()
            file = os.open(
                name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=fd
            )
            try:
                while chunk := os.read(file, CHUNK):
                    hasher.update(chunk)
            finally:
                os.close(file)
            return ("f", mode, hasher.hexdigest()), ("f", mode, *key(info))
        finally:
            os.close(fd)

    def _read_at(self, fd: int, name: str) -> bytes:
        file = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=fd)
        with os.fdopen(file, "rb") as stream:
            return stream.read()

    def read(self, path: str) -> bytes:
        fd, name = self._folder(path)
        try:
            return self._read_at(fd, name)
        finally:
            os.close(fd)

    def _check(self, fd: int, name: str, path: str, expected) -> None:
        try:
            info = os.stat(name, dir_fd=fd, follow_symlinks=False)
        except FileNotFoundError:
            found = None
        else:
            mode = stat.S_IMODE(info.st_mode)
            if stat.S_ISDIR(info.st_mode):
                found = ("d", mode)
            elif stat.S_ISLNK(info.st_mode):
                found = ("l", os.fsdecode(os.readlink(name, dir_fd=fd)))
            elif stat.S_ISREG(info.st_mode):
                found = ("f", mode, *key(info))
            else:
                found = ("x",)
        if found != (tuple(expected) if expected is not None else None):
            raise GearFifthError(
                "stale_read", f"{path} changed while undo was running; it was left as it is"
            )

    def apply(self, step: dict, content) -> str:
        """Put one path into its planned state, after checking it is still as planned."""
        path, target = step["path"], step["target"]
        current, check = step["current"], step["check"]
        try:
            fd, name = self._folder(path, create=target is not None)
        except OSError as error:
            raise GearFifthError(
                "stale_read",
                f"A folder on the way to {path} is missing or is no longer a folder; "
                "nothing more was restored",
            ) from error
        try:
            if current is not None and (target is None or current[0] != target[0]):
                self._check(fd, name, path, check)
                if current[0] == "d":
                    try:
                        os.rmdir(name, dir_fd=fd)
                    except OSError as error:
                        if error.errno in {errno.ENOTEMPTY, errno.EEXIST}:
                            # It holds files undo does not save; leave it in place.
                            return "kept"
                        raise
                else:
                    os.unlink(name, dir_fd=fd)
                current = check = None
                if target is None:
                    return "restored"
            if target[0] == "d":
                if current is None:
                    os.mkdir(name, 0o700, dir_fd=fd)
                else:
                    self._check(fd, name, path, check)
                os.chmod(name, target[1], dir_fd=fd, follow_symlinks=False)
            elif target[0] == "l":
                self._check(fd, name, path, check)
                temporary = f".gearfifth-undo-{uuid.uuid4().hex}"
                os.symlink(target[1], temporary, dir_fd=fd)
                try:
                    os.replace(temporary, name, src_dir_fd=fd, dst_dir_fd=fd)
                finally:
                    _remove(temporary, fd)
            else:
                mode = target[1]
                if mode is None:
                    mode = current[1] if current is not None and current[1] is not None else 0o644
                self._write(fd, name, path, target[2], mode, check, content)
            try:
                os.fsync(fd)
            except OSError:
                pass
            return "restored"
        except OSError as error:
            raise GearFifthError(
                "io",
                f"{path} could not be restored ({error.strerror or error})",
                side_effect="possible",
            ) from error
        finally:
            os.close(fd)

    def _write(self, fd, name, path, digest, mode, check, content) -> None:
        temporary = f".gearfifth-undo-{uuid.uuid4().hex}"
        file = os.open(
            temporary,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
            0o600,
            dir_fd=fd,
        )
        try:
            hasher = hashlib.sha256()
            for chunk in content(digest):
                hasher.update(chunk)
                view = memoryview(chunk)
                while view:
                    view = view[os.write(file, view[:CHUNK]) :]
            if hasher.hexdigest() != digest:
                raise OSError("the saved copy is damaged")
            os.fchmod(file, mode)
            os.fsync(file)
            os.close(file)
            file = None
            self._check(fd, name, path, check)
            os.replace(temporary, name, src_dir_fd=fd, dst_dir_fd=fd)
        finally:
            if file is not None:
                os.close(file)
            _remove(temporary, fd)


def _remove(name: str, fd: int) -> None:
    try:
        os.unlink(name, dir_fd=fd)
    except FileNotFoundError:
        pass
