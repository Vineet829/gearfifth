"""Tasks explicitly dispatched to parked timeline workspaces by one operator terminal."""

from __future__ import annotations

import asyncio
import secrets
from dataclasses import dataclass, field
from pathlib import Path

from .presentation import sanitize, summary
from .protocol import GearFifthError
from .providers.common import redact_records
from .runtime_settings import session_open_elsewhere
from .session import validate_session_id


def _error(message):
    return GearFifthError("invalid_arguments", message)


def _line(text):
    return " ".join(sanitize(str(redact_records(str(text)))).split())[:400]


@dataclass(eq=False)
class _Approval:
    request: dict
    answer: asyncio.Future
    token: str = field(default_factory=lambda: secrets.token_hex(16))


@dataclass
class _Run:
    session: str
    name: str
    workspace: Path
    index: object
    assigned: asyncio.Event = field(default_factory=asyncio.Event)
    task: str = ""
    state: str = "starting"
    detail: str = ""
    pending: list[_Approval] = field(default_factory=list)
    cancel: asyncio.Event = field(default_factory=asyncio.Event)
    worker: asyncio.Task | None = None
    runtime: object | None = None
    new_agent: bool = False


@dataclass(frozen=True)
class BranchApproval:
    """One exact delivery to a supervised agent. A later question cannot receive its answer."""

    identity: dict
    request: dict
    workspace: Path
    _answer: asyncio.Future

    def resolve(self, identity, response):
        if identity != self.identity or self._answer.done():
            raise GearFifthError("approval_rejected", "That branch approval has expired.")
        self._answer.set_result(response)


class TimelineRuns:
    def __init__(self, open_branch, approve, notify, *, opener_for=None):
        self.open_branch, self.approve, self.notify = open_branch, approve, notify
        self.opener_for = opener_for
        self.runs: dict[str, _Run] = {}
        self.creating: set[asyncio.Task] = set()
        self.reviewing = False
        self.closed = False

    @staticmethod
    def _target(index, source, target):
        validate_session_id(target)
        owner, branch = index.branch(source), index.branch(target)
        if not owner or not branch or owner["family"] != branch["family"] or not branch["base"]:
            raise _error("Choose a fork from this timeline family, using the ID shown in Branches.")
        expected = index.root / "workspaces" / target / "workspace"
        if (
            Path(branch["workspace"]) != expected
            or not (index.sessions / (target + ".jsonl")).is_file()
        ):
            raise _error("The saved workspace for this fork is unavailable.")
        return branch, expected

    @classmethod
    def _prepare(cls, index, source, target):
        if source == target:
            raise _error("Choose a parked fork. This timeline is already open here.")
        branch, expected = cls._target(index, source, target)
        if session_open_elsewhere(index.sessions / (target + ".jsonl")):
            raise _error("This timeline is already open. Choose a parked fork.")
        return _Run(target, _line(branch["name"]), expected, index)

    def _schedule(self, run, task, open_branch):
        if self.closed:
            raise _error("This terminal is closing.")
        if self.active(run.session):
            raise _error("This terminal already has a task running on that timeline.")
        preview = _line(task)
        run.task = preview if len(preview) <= 120 else preview[:119] + "…"
        run.worker = asyncio.create_task(self._work(run, task, open_branch))
        self.runs[run.session] = run

    async def _assign(self, index, run, task, open_branch):
        self._schedule(run, task, open_branch)
        naming = asyncio.create_task(asyncio.to_thread(index.name_assignment, run.session, task))
        self.creating.add(naming)
        naming.add_done_callback(self.creating.discard)
        try:
            run.name = await asyncio.shield(naming) or run.name
        except asyncio.CancelledError:
            run.cancel.set()
            naming.add_done_callback(lambda done: None if done.cancelled() else done.exception())
            raise
        except (OSError, ValueError, GearFifthError):
            # Dispatch has succeeded. A later graph can recover its title from the journal.
            pass
        finally:
            run.assigned.set()

    async def _refresh_name(self, run):
        try:
            name = await asyncio.to_thread(run.index.branch_display_name, run.session)
            if name:
                run.name = name
        except (OSError, ValueError, GearFifthError):
            pass  # Use the name the supervisor last saw.

    async def launch(self, index, source, target, task):
        if not isinstance(task, str) or not task.strip():
            raise _error("Use /timelines run SESSION_ID TASK.")
        open_branch = self.opener_for(source) if self.opener_for else self.open_branch
        run = await asyncio.to_thread(self._prepare, index, source, target)
        await self._assign(index, run, task, open_branch)
        return f"Starting task · {run.name} ({target}). Follow it in Branches or /timelines status {target}."

    @staticmethod
    def _retained(name, reason):
        return f"{name} was saved. Its agent could not start ({_line(reason).rstrip('.')}). You can assign it a task in Branches."

    def _fork_for_start(self, index, source, checkpoint):
        child = index.fork(source, checkpoint)
        try:
            run = self._prepare(index, source, child)
        except Exception as error:
            # The fork's journal and checkpoint now exist even if its workspace is unavailable.
            try:
                name = _line((index.branch(child) or {})["name"])
            except (GearFifthError, OSError, KeyError, ValueError):
                name = child
            raise _error(self._retained(name, error)) from error
        run.new_agent = True
        return run

    async def start(self, index, source, checkpoint, task):
        """Create and dispatch from one checkpoint without rebinding the originating runtime."""
        if not isinstance(task, str) or not task.strip():
            raise _error("Use /timelines start CHECKPOINT_ID TASK.")
        if self.closed:
            raise _error("This terminal is closing.")
        open_branch = self.opener_for(source) if self.opener_for else self.open_branch
        creating = asyncio.create_task(
            asyncio.to_thread(self._fork_for_start, index, source, checkpoint)
        )
        self.creating.add(creating)
        creating.add_done_callback(self.creating.discard)
        try:
            run = await asyncio.shield(creating)
        except asyncio.CancelledError:
            # A disk transaction already in flight may publish after the input was withdrawn.
            # Complete the transaction and name its retained branch without sending the task.
            def report(done):
                if not done.cancelled():
                    if (issue := done.exception()) is not None:
                        self.notify(_line(issue))
                    else:
                        self.notify(self._retained(done.result().name, "The start was cancelled."))

            creating.add_done_callback(report)
            raise
        try:
            await self._assign(index, run, task, open_branch)
        except Exception as error:
            raise _error(self._retained(run.name, error)) from error
        return run.session, f"Starting agent · {run.name}"

    def active(self, session):
        run = self.runs.get(session)
        return run is not None and not run.worker.done()

    def describe(self, session):
        run = self.runs.get(session)
        if run is None:
            return None
        unresolved = any(not item.answer.done() for item in run.pending)
        return {
            "run_state": "approval" if unresolved else run.state,
            "run_task": run.task,
            "run_detail": run.detail,
            "can_review": unresolved and not self.reviewing and not self.closed,
        }

    async def status(self, index, source, session):
        await asyncio.to_thread(self._target, index, source, session)
        run = self.runs.get(session)
        if not run:
            return "This terminal has no task record for that fork."
        await self._refresh_name(run)
        info = self.describe(session)
        text = f"{self.runs[session].name} ({session}) · {info['run_state']}"
        if info["run_detail"]:
            text += "\n" + info["run_detail"]
        if info["can_review"]:
            text += f"\n/timelines review {session}"
        return text

    async def _work(self, run, task, open_branch):
        started = False

        def event_sink(event):
            kind = event.get("kind", event)
            if kind.get("type") == "assistant_message":
                text = " ".join(
                    b.get("text", "") for b in kind.get("content", ()) if b.get("type") == "text"
                )
                if text.strip():
                    run.detail = _line(text)
            elif kind.get("type") == "error":
                issue = kind.get("error") or {}
                run.detail = _line(issue.get("message") or kind.get("message") or "Task failed")

        async def ask(request):
            if self.closed or run.cancel.is_set():
                return {"decision": "reject", "note": "Timeline task stopped"}
            approval = _Approval(request, asyncio.get_running_loop().create_future())
            run.pending.append(approval)
            try:
                await self._refresh_name(run)
                if approval.answer.done():
                    return await approval.answer
                if run.new_agent:
                    self.notify(
                        f"{run.name} needs approval. Select it in Branches and choose Review."
                    )
                else:
                    self.notify(f"{run.name} needs approval. Use /timelines review {run.session}.")
                return await approval.answer
            finally:
                run.pending.remove(approval)

        try:
            await run.assigned.wait()
            if self.closed or run.cancel.is_set():
                run.state = "stopped"
                return
            run.runtime = await open_branch(run.session, run.workspace, event_sink, ask)
            if Path(run.runtime.workspace) != run.workspace:
                raise _error("The runtime did not open the fork's saved workspace.")
            if self.closed:
                run.state = "stopped"
                return
            run.state = "running"
            started = True
            report = await run.runtime.send(task, cancel=run.cancel)
            stop = report.get("stop")
            run.state = (
                "completed"
                if stop == "completed"
                else (
                    "failed"
                    if stop in {"error", "provider_error", "repeated_failure"}
                    else "stopped"
                )
            )
            result = summary(report, context=False).strip()
            run.detail = _line(f"{result} · {run.detail}" if run.detail else result)
        except asyncio.CancelledError:
            run.state = "stopped"
            raise
        except Exception as exc:
            run.state, run.detail = "failed", _line(str(exc) or type(exc).__name__)
        finally:
            for item in list(run.pending):
                if not item.answer.done():
                    item.answer.set_result({"decision": "reject", "note": "Timeline task ended"})
            if run.runtime is not None:
                try:
                    await run.runtime.close()
                except Exception as exc:
                    run.state, run.detail = "failed", _line(exc)
                run.runtime = None
            if not self.closed:
                await self._refresh_name(run)
                if run.new_agent and run.state == "failed":
                    message = (
                        f"{run.name} is saved. Its task failed ({run.detail.rstrip('.')}). You can assign it another task in Branches."
                        if started
                        else self._retained(run.name, run.detail)
                    )
                else:
                    title = run.name if run.new_agent else f"{run.name} ({run.session})"
                    message = f"{title} · {run.state}. {run.detail}"
                if not self.closed:
                    self.notify(message)

    async def _pending_approval(self, index, source, target):
        await asyncio.to_thread(self._target, index, source, target)
        run = self.runs.get(target)
        pending = (
            next((item for item in run.pending if not item.answer.done()), None) if run else None
        )
        return run, pending if not self.closed else None

    async def branch_approval(self, index, source, target):
        run, pending = await self._pending_approval(index, source, target)
        if pending is None or self.reviewing or run.runtime is None:
            return None
        seq = run.runtime.current_task_seq()
        if seq is None:
            return None
        control = run.runtime.agent.timelines.control
        return BranchApproval(
            {
                "request_id": pending.request["id"],
                "token": pending.token,
                "task_seq": seq,
                "instance": control.instance if control else pending.token,
            },
            pending.request,
            run.workspace,
            pending.answer,
        )

    async def review(self, index, source, target):
        run, pending = await self._pending_approval(index, source, target)
        if not pending:
            raise _error("This fork has no pending approval in this terminal.")
        if self.reviewing:
            raise _error("Finish the current approval first.")
        self.reviewing = True
        request = {
            **pending.request,
            "timeline_context": f"{run.name} ({target})",
            "timeline_workspace": str(run.workspace),
        }
        dialog = asyncio.create_task(self.approve(request))
        try:
            await asyncio.wait({dialog, pending.answer}, return_when=asyncio.FIRST_COMPLETED)
            if pending.answer.done() or self.closed or self.runs.get(target) is not run:
                return "That approval is no longer pending."
            decision = dialog.result()
            pending.answer.set_result(decision)
            return f"Approval answer sent to {run.name}."
        finally:
            self.reviewing = False
            dialog.cancel()
            await asyncio.gather(dialog, return_exceptions=True)

    async def close(self):
        from .runtime import SHUTDOWN_GRACE_SECONDS

        self.closed = True
        active = [run for run in self.runs.values() if not run.worker.done()]
        for run in active:
            run.cancel.set()
            for item in list(run.pending):
                if not item.answer.done():
                    item.answer.set_result(
                        {"decision": "reject", "note": "Operator terminal closed"}
                    )
        if active:
            tasks = [run.worker for run in active]
            _, pending = await asyncio.wait(tasks, timeout=SHUTDOWN_GRACE_SECONDS)
            for task in pending:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
        if self.creating:
            await asyncio.gather(*tuple(self.creating), return_exceptions=True)
