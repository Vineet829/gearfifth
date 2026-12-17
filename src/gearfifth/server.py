"""Bounded local JSONL transport for the shared Gear Fifth runtime.

This is a child-process interface, not a network service. Standard output is
reserved for protocol packets; a frontend must forward explicit user approvals.
"""

from __future__ import annotations

import argparse
import asyncio
import io
import json
import signal
import sys
from collections.abc import Awaitable, Callable
from pathlib import Path

from gearfifth import platform_check  # noqa: F401 - stops on native Windows first

from .config import RENAMED_LINES
from .crash import record_crash
from .memory import MemoryStore
from .modes import ASK_IN_PLAN, DOCS_BY_COMMAND, MODES, mode_before_docs, requested_mode
from .policy import approval_mode
from .presentation import Presenter, approval_line, confirm_answer, sanitize
from .protocol import STOPPED_TASK, GearFifthError, resume_notices
from .runtime import Runtime, open_runtime
from .runtime_settings import SANDBOX_NETWORK_NOTE, resolve_open
from .session_recap import latest_compaction_failure
from .tasks import wait_for_task

MAX_REQUEST = 1024 * 1024
MAX_RESPONSE = 20 * 1024 * 1024
MAX_PENDING = 32
MAX_REQUEST_IDS = 100_000
HISTORY_BYTES = 256 * 1024


class BoundedText(io.StringIO):
    """Command presentation must not grow an unbounded retained output buffer."""

    def __init__(self):
        super().__init__()
        self.size = 0
        self.truncated = False

    def write(self, text: str) -> int:
        raw = text.encode()
        available = max(0, HISTORY_BYTES - self.size)
        kept = raw[:available].decode(errors="ignore")
        self.size += len(kept.encode())
        self.truncated |= len(raw) > available
        super().write(kept)
        return len(text)


class CommandContext:
    """SessionCommands' input state, with cancellation owned by the server."""

    def __init__(self, server):
        self.server = server
        self.mode = server.runtime.agent.mode

    @property
    def active_cancel(self):
        return self.server.cancel_event

    def request_stop(self):
        """PanelControls has already checked the current task and session."""
        if self.active_cancel is not None:
            self.active_cancel.set()

    @active_cancel.setter
    def active_cancel(self, value):
        if value is not None and self.server.cancel_event and self.server.cancel_event.is_set():
            value.set()
        self.server.cancel_event = value


class OutputProtocol(asyncio.streams.FlowControlMixin):
    """Wait for the final pipe buffer to flush before closing the event loop."""

    def __init__(self, loop):
        super().__init__(loop=loop)
        self.closed = loop.create_future()

    def connection_lost(self, error):
        super().connection_lost(error)
        if not self.closed.done():
            if error:
                self.closed.set_exception(error)
            else:
                self.closed.set_result(None)

    def _get_close_waiter(self, stream):
        return self.closed


def invalid(message: str) -> GearFifthError:
    return GearFifthError("invalid_arguments", message)


# What the terminal says above an exact action whose text needed escapes (Presenter.approval).
ESCAPED_NOTICE = "Control characters are shown as escapes in this exact action."


def approval_display(request: dict, workspace: Path | None = None) -> dict:
    """The text that every client shows for one approval question, as the terminal does.

    It is the terminal's text (Presenter.approval): the overview lines (tool and
    effects, a working directory other than the workspace, the file targets), each
    escaped and shortened past 240 characters as the terminal shortens it, then the
    exact action, where ``sanitize(..., exact=True)`` shows control and invisible
    formatting characters, a lone carriage return included, as escapes, and each
    note as one escaped line. The VS Code panel and ACP editors show these strings
    and nothing else.
    """
    from .approval_review import action_overview

    action = request.get("action") if isinstance(request.get("action"), dict) else {}
    original = str(action.get("summary", ""))
    summary = sanitize(original, exact=True)
    notes = request.get("notes") if isinstance(request.get("notes"), list) else []
    overview = []
    try:
        lines = action_overview(action, Path(workspace) if workspace else None)
    except (TypeError, ValueError, AttributeError):
        lines = []
    for line in lines:
        visible = sanitize(line, exact=True)
        if len(visible) > 240:
            visible = visible[:200] + "… [full value in details]"
        overview.append(visible)
    return {
        "overview": overview,
        "summary": summary,
        "notice": ESCAPED_NOTICE if summary != original else None,
        "notes": [sanitize(str(note), exact=True).replace("\n", "\\n") for note in notes[:4]],
        "reason": sanitize(str(request.get("reason", "")), exact=True),
        # The words of the Yes: strict checks' second one says what it does, as the
        # terminal's box does.
        "yes": confirm_answer(request) if request.get("confirm") else "Yes",
    }


class AnswerRefused(GearFifthError):
    """A malformed answer to a question that is still open; the reply says so."""

    def __init__(self, message: str, request_id: str):
        super().__init__(
            "invalid_arguments", f"{message}. The question is still open; answer it again."
        )
        self.request_id = request_id

    def to_dict(self) -> dict:
        return {**super().to_dict(), "request_id": self.request_id, "question_open": True}


def invalid_constant(value: str) -> None:
    raise ValueError(f"Invalid JSON constant: {value}")


def fields(params: dict, allowed: set[str], required: set[str] = frozenset()) -> None:
    if not isinstance(params, dict) or set(params) - allowed or required - set(params):
        raise invalid("Missing or unknown method parameters")


def approval_response(request: dict, response: dict) -> dict:
    fields(response, {"decision", "scope"}, {"decision"})
    decision, scope = response["decision"], response.get("scope", "once")
    if decision not in ("approve", "deny"):
        raise invalid("Approval decision must be approve or deny")
    if decision == "approve" and scope not in request.get("scopes", ["once"]):
        raise invalid("Approval scope is not offered by this request")
    if decision == "deny" and scope not in ("once", "session"):
        raise invalid("Approval scope must be once or session")
    return (
        {"decision": "approve", "scope": scope}
        if decision == "approve"
        else {"decision": "reject", "scope": "once"}
    )


def string(params: dict, key: str, *, default=None, maximum=MAX_REQUEST, nonempty=True):
    value = params.get(key, default)
    if (
        not isinstance(value, str)
        or "\0" in value
        or nonempty
        and not value.strip()
        or len(value.encode()) > maximum
    ):
        raise invalid(f"{key} must be a bounded {'nonempty ' if nonempty else ''}string")
    return value


def integer(params: dict, key: str, default: int, low: int, high: int) -> int:
    value = params.get(key, default)
    if type(value) is not int or not low <= value <= high:
        raise invalid(f"{key} must be between {low} and {high}")
    return value


def visible_history(runtime: Runtime, limit: int, max_bytes: int) -> dict:
    """Bound visible transcript content; never expose saved config or approvals.

    The last item of a task that stopped before it finished carries ``stopped``,
    the line a client shows after it.
    """
    items, total, used, truncated = [], 0, 0, False
    # Read from the end: whether the task whose last item comes next was stopped,
    # cancelled or found unfinished by a later start (session.stopped_tasks).
    stopped = False
    events = runtime.session.events
    through_seq = events[-1]["seq"] if events else 0
    for event in reversed(events):
        kind, seq = event["kind"], event["seq"]
        tag = kind["type"]
        if tag == "turn_ended":
            stopped = kind["stop"] == "cancelled"
            continue
        if tag == "session_resumed" and "stopped_task" in kind:
            stopped = True
            continue
        if tag in {"user_message", "user_steering", "team_message"}:
            text = kind["text"]
            if tag == "team_message":
                text = "[To subagents: " + ", ".join(kind["workers"]) + "]\n" + text
            row = {"seq": seq, "role": "user", "text": text}
        elif tag == "assistant_message":
            text = "\n".join(block["text"] for block in kind["content"] if block["type"] == "text")
            if not text:
                continue
            row = {"seq": seq, "role": "assistant", "text": text}
        elif tag == "tool_finished":
            result = kind["result"]
            row = {
                "seq": seq,
                "role": "tool",
                "text": f"Tool {result['call_id']}: {result['status']}",
            }
        else:
            continue
        if stopped:
            row["stopped"], stopped = STOPPED_TASK, False
        total += 1
        if len(items) >= limit:
            truncated = True
            continue
        raw = row["text"].encode()
        if len(raw) > 16 * 1024:
            row["text"] = raw[: 16 * 1024].decode(errors="ignore")
            row["truncated"] = truncated = True
        size = len(json.dumps(row, ensure_ascii=False).encode()) + 2
        if used + size > max_bytes - 128:
            truncated = True
            continue
        items.append(row)
        used += size
    return {
        "items": list(reversed(items)),
        "truncated": truncated,
        "total_visible": total,
        "through_seq": through_seq,
    }


class JsonServer:
    """At most one session and one state-changing operation per connection."""

    def __init__(
        self,
        emit: Callable[[dict], Awaitable[None]],
        *,
        home: Path | None = None,
        factory: Callable = open_runtime,
        resolver: Callable = resolve_open,
    ):
        self.emit = emit
        self.home = Path(home or Path.home())
        self.factory, self.resolver = factory, resolver
        self.runtime: Runtime | None = None
        self.operation: asyncio.Task | None = None
        self.cancel_event: asyncio.Event | None = None
        self.approvals: dict[str, tuple[dict, asyncio.Future]] = {}
        self.closed = False
        self.closing = False
        self.opened = False
        self.jobs_service = None
        # What the model lists keep for this connection (the numbers of the last
        # /model list, the sources of the models listed); each command line gets
        # new commands that share it.
        self.reset_model_memory()
        # The open model list of the ``models`` method, and what stops it.
        # ``listing`` is set when it has ended.
        self.listing: asyncio.Event | None = None
        self.listing_stop: asyncio.Event | None = None
        self.timeline_service = None
        # The record the ``activity`` method follows, from its first request on.
        self.activity_service = None
        self.timeline_route = dict.fromkeys(("provider", "endpoint", "api_key_env"))
        self.foreground = object()

    def reset_model_memory(self):
        from .model_setup import ModelMemory

        self.model_memory = ModelMemory()
        self.model_choices = self.model_memory.choices

    async def _event(self, event: dict) -> None:
        kind = event.get("kind")
        if isinstance(kind, dict) and kind.get("type") in {
            "tool_call_requested",
            "tool_started",
            "tool_finished",
        }:
            from .providers.common import redact_records

            event = redact_records(event)
        await self.emit({"event": event})

    def foreground_callbacks(self, owner):
        # A runtime can emit during startup or release an extension after it closes.
        # Only the current owner can publish on this connection's foreground stream.
        async def event(data):
            if self.foreground is owner:
                await self._event(data)
                if self.activity_service is not None:
                    self.activity_service.event(data)

        async def approve(request):
            if self.foreground is owner:
                return await self._approval(request)
            return {"decision": "reject"}

        return event, approve

    async def _approval(self, request: dict) -> dict:
        if self.closing:
            return {"decision": "reject"}
        identifier = request["id"]
        future = asyncio.get_running_loop().create_future()
        self.approvals[identifier] = (request, future)
        self._activity_changed()
        shown = False
        try:
            await self.emit(
                {
                    "approval": {
                        **request,
                        "request_id": identifier,
                        "display": approval_display(
                            request, self.runtime.workspace if self.runtime else None
                        ),
                    }
                }
            )
            shown = True
            return await future
        finally:
            self.approvals.pop(identifier, None)
            self._activity_changed()
            # Answered, withdrawn or stopped: the question is no longer open. This
            # covers questions that leave no approval_resolved on this session's
            # stream, such as a team worker's, which its own log records.
            if shown:
                try:
                    await self.emit(
                        {"event": {"type": "approval_closed", "request_id": identifier}}
                    )
                except Exception:
                    pass  # the client is gone; nothing shows the question any more

    def _answer(self, params: dict) -> dict:
        """Resolve one open question with the user's explicit choice.

        An unknown, expired or already answered question is refused as such. A
        malformed answer to an open question is refused with ``question_open`` and
        the question's ``request_id``, so the client asks again rather than hiding it.
        """
        identifier = params.get("request_id") if isinstance(params, dict) else None
        pending = self.approvals.get(identifier) if isinstance(identifier, str) else None
        if pending is None or pending[1].done():
            raise GearFifthError("approval_rejected", "Approval is expired or unknown")
        try:
            fields(params, {"request_id", "response"}, {"request_id", "response"})
            response = approval_response(pending[0], params["response"])
        except GearFifthError as error:
            raise AnswerRefused(error.message, identifier) from None
        pending[1].set_result(response)
        return {"accepted": True}

    async def _acknowledge(self, params: dict) -> dict:
        """Record that the client has shown the user these unknown outcomes.

        Until then every resume lists them again (``uncertain`` in the open reply).
        """
        fields(params, {"uncertain"}, {"uncertain"})
        shown = params["uncertain"]
        if (
            not isinstance(shown, list)
            or len(shown) > 1000
            or not all(isinstance(item, str) and len(item) <= 256 for item in shown)
        ):
            raise invalid("uncertain must be a list of call IDs from the open reply")
        runtime = self._require_runtime()
        recorded, remaining = [], []
        for action in list(runtime.session.uncertain):
            if action["call_id"] in shown and action["call_id"] not in recorded:
                await runtime.agent._record({"type": "action_outcome_unknown", "action": action})
                recorded.append(action["call_id"])
            else:
                remaining.append(action)
        runtime.session.uncertain = remaining
        return {
            "acknowledged": recorded,
            "uncertain": [action["call_id"] for action in remaining],
        }

    def _memory_store(self, runtime: Runtime) -> MemoryStore:
        """One project-notes store per open session, as the terminal keeps one.

        The store remembers which revision of each note it showed, so a client's
        /memory set or forget never replaces a newer correction unseen.
        """
        held = getattr(self, "_held_memory", None)
        if held is None or held[0] is not runtime:
            held = (runtime, MemoryStore(runtime.home, runtime.workspace))
            self._held_memory = held
        return held[1]

    def _require_runtime(self) -> Runtime:
        if self.runtime is None or self.closed or self.closing:
            raise GearFifthError("session_closed", "Open a session first")
        return self.runtime

    async def _timelines(self, params: dict) -> dict:
        from .server_timelines import ServerTimelines

        runtime = self._require_runtime()
        if self.timeline_service is None:
            self.timeline_service = ServerTimelines(self)
        return await self.timeline_service.dispatch(runtime, params)

    def _activity(self):
        from .server_activity import ServerActivity

        self._require_runtime()
        if self.activity_service is None:
            self.activity_service = ServerActivity(self)
        return self.activity_service

    def _activity_changed(self) -> None:
        if self.activity_service is not None:
            self.activity_service.changed()

    def open_status(self, runtime: Runtime) -> dict:
        if getattr(runtime, "workspace", None) is not None:
            self._memory_store(runtime)
        status = runtime.status()
        session = getattr(runtime, "session", None)
        if session is not None and (notice := latest_compaction_failure(session.events)):
            status["warnings"].append(notice)
        # Opening notices appear once. The status copy keeps them for this reply.
        notices = getattr(runtime, "notices", [])
        for line in (ASK_IN_PLAN, DOCS_BY_COMMAND, SANDBOX_NETWORK_NOTE, *RENAMED_LINES):
            if line in notices:
                notices.remove(line)
        mode = approval_mode(status.get("approval"), status.get("enforcement") or {})
        if mode != "ask":
            switch = {"approval": status["approval"], "enforcement": status["enforcement"]}
            status["warnings" if mode == "auto" else "notices"].append(
                approval_line({**switch, "previous": switch})
            )
        return {**status, "busy": False, "resume_notices": resume_notices(status)}

    async def dispatch(self, method: str, params: dict) -> dict:
        if self.closed or self.closing:
            raise GearFifthError("session_closed", "Connection is closed")
        if (
            self.timeline_service
            and self.timeline_service.switching
            and method not in {"close", "cancel"}
        ):
            raise GearFifthError("busy", "A timeline is opening. Wait for it to finish.")
        if method == "approve":
            return self._answer(params)
        if method == "acknowledge":
            return await self._acknowledge(params)
        if method == "cancel":
            fields(params, set())
            active = self.operation is not None and not self.operation.done()
            if self.listing_stop is not None and not self.listing_stop.is_set():
                self.listing_stop.set()
                active = True
            if self.cancel_event:
                self.cancel_event.set()
            if self.operation and self.runtime is None:
                self.operation.cancel()
            self._activity_changed()
            return {"cancelled": active}
        if method == "close":
            fields(params, set())
            await self.close()
            return {"closed": True}
        if method == "status":
            fields(params, set())
            return {**self._require_runtime().status(), "busy": self.operation is not None}
        if method == "history":
            fields(params, {"limit", "max_bytes"})
            return visible_history(
                self._require_runtime(),
                integer(params, "limit", 100, 1, 100),
                integer(params, "max_bytes", HISTORY_BYTES, 512, HISTORY_BYTES),
            )
        if method == "inspect":
            fields(params, {"view", "event_seq", "offset", "before_seq"}, {"view"})
            options = {key: value for key, value in params.items() if key != "view"}
            return await self._require_runtime().inspect_async(
                string(params, "view", maximum=16), **options
            )
        if method == "artifact":
            fields(params, {"path", "offset", "sha256"}, {"path"})
            return await self._require_runtime().artifact(
                string(params, "path", maximum=4096),
                integer(params, "offset", 0, 0, 256 * 1024),
                params.get("sha256"),
            )
        if method == "git_changes":
            fields(params, {"path"})
            return await self._require_runtime().git_changes(
                string(params, "path", maximum=4096) if "path" in params else None
            )
        if method == "jobs":
            return await self._jobs(params)
        if method == "timelines" and (
            not isinstance(params, dict) or params.get("action") not in ("open", "save")
        ):
            # A supervisor can steer its other agents while the foreground agent is busy.
            return await self._timelines(params)
        if method == "activity":
            return await self._activity().request(params)
        if method == "control":
            return await self._activity().control(params)
        if method == "steer":
            # subagent names one subagent of the running team; worker, its name in Gear
            # Fifth 0.3.0, is still read.
            fields(params, {"text", "subagent", "worker"}, {"text"})
            name = next((key for key in ("subagent", "worker") if key in params), None)
            return await self._require_runtime().steer(
                string(params, "text", maximum=8192),
                worker=string(params, name, maximum=32) if name else None,
            )
        if method == "models":
            fields(params, {"watch"})
            watch = params.get("watch", False)
            if type(watch) is not bool:
                raise invalid("watch must be a boolean")
            runtime = self._require_runtime()
            if self.operation is not None:
                raise GearFifthError("busy", "Wait for the active operation or cancel it")
            await self._stop_listing()
            if self.operation is not None or self.listing is not None:
                raise GearFifthError("busy", "Wait for the active operation or cancel it")
            ended = self.listing = asyncio.Event()
            self.listing_stop = asyncio.Event()
            try:
                return await self._models(runtime, watch, self.listing_stop)
            finally:
                self.listing = None
                ended.set()
        if method not in {
            "open",
            "send",
            "mode",
            "docs",
            "memory",
            "team",
            "compact",
            "undo",
            "rewind",
            "command",
            "timelines",
        }:
            raise GearFifthError("method_not_found", "Unknown Gear Fifth method")
        # An open model list closes when the session is used, as the terminal's does.
        await self._stop_listing()
        if self.operation is not None:
            raise GearFifthError("busy", "Wait for the active operation or cancel it")
        self.operation = asyncio.current_task()
        self.cancel_event = asyncio.Event()
        try:
            if method == "open":
                if self.opened:
                    raise invalid("This connection already opened a session")
                request = (
                    await asyncio.to_thread(resolve_open, params, home=self.home)
                    if self.resolver is resolve_open
                    else self.resolver(params, home=self.home)
                )
                sink, approve = self.foreground_callbacks(self.foreground)
                self.runtime = await self.factory(**request, event_sink=sink, approver=approve)
                self.opened = True
                self.timeline_route = {name: params.get(name) for name in self.timeline_route}
                return self.open_status(self.runtime)
            if method == "timelines":
                return await self._timelines(params)
            runtime = self._require_runtime()
            if method == "send":
                fields(params, {"text"}, {"text"})
                report = await runtime.send(string(params, "text"), cancel=self.cancel_event)
                if runtime.agent.mode == "docs":
                    from .docs_mode import answer_sources, sources_fields

                    answered = answer_sources(report, runtime.session.events)
                    if answered is not None:
                        report = {**report, "docs_sources": sources_fields(*answered)}
                return report
            if method == "docs":
                return await self._docs(runtime, params)
            if method == "command":
                fields(params, {"text"}, {"text"})
                text = string(params, "text", maximum=8192).strip()
                if not text.startswith("/") or "\n" in text or "\r" in text:
                    raise invalid("command requires one local slash command")
                output = BoundedText()
                commands = self._commands(runtime, output)
                keep_running = await commands.run(text)
                return {
                    "text": output.getvalue(),
                    "continue": keep_running,
                    "truncated": output.truncated,
                }
            if method == "mode":
                fields(params, {"mode"}, {"mode"})
                # ask selects Plan, which Ask mode is part of now; docs selects nothing, as
                # the docs method turns docs mode on. This reply's notices say so, once.
                said: list[str] = []
                mode = requested_mode(string(params, "mode", maximum=16), said)
                if mode is not None and mode not in MODES:
                    raise invalid("Unknown mode")
                if mode is not None:
                    await runtime.agent.set_mode(mode)
                    runtime.config["mode"] = mode
                status = runtime.status()
                return {**status, "notices": [*status["notices"], *said], "busy": False}
            if method == "compact":
                fields(params, {"focus"})
                focus = string(params, "focus", default="", nonempty=False, maximum=8192)
                return await runtime.agent.compact(cancel=self.cancel_event, focus=focus)
            if method in {"undo", "rewind"}:
                fields(params, set())
                return await getattr(runtime.agent, method)(cancel=self.cancel_event)
            if method == "memory":
                return await self._memory(runtime, params)
            return await self._team(runtime, params)
        finally:
            self.operation = None
            self.cancel_event = None

    async def _jobs(self, params: dict) -> dict:
        from .server_jobs import ServerJobs

        if self.jobs_service is None:
            self.jobs_service = ServerJobs(self)
        return await self.jobs_service.dispatch(params)

    def _docs_ready(self, runtime: Runtime) -> None:
        """Docs mode needs the folder's index; the ``docs`` method makes it."""
        from . import docstore
        from .core.docs import folder_label

        if not docstore.index_path(runtime.workspace, runtime.home).is_file():
            label = folder_label(runtime.workspace, runtime.home)
            raise GearFifthError(
                "docs_index_missing",
                f"{label} has no index yet; the docs method shows what one would hold and makes it",
            )

    async def _docs(self, runtime: Runtime, params: dict) -> dict:
        """Docs mode for a client, as /docs in the terminal: ``preview`` says what an
        index of the folder would hold and asks the terminal's one question as fields;
        ``build`` makes the index (``docs_progress`` events while it reads; ``cancel``
        stops it and keeps nothing) and switches to docs mode; ``on`` switches to it
        when the folder has an index; ``off`` leaves it for the mode it came from. Only
        this computer is used: the folder is read here and no model is asked."""
        from . import docstore
        from .core.docs import folder_label
        from .docs_mode import contents, index_folder_label, left_out_line, offer_fields

        fields(params, {"action"}, {"action"})
        action = string(params, "action", maximum=16)
        folder, home = Path(runtime.workspace), Path(runtime.home)
        label = folder_label(folder, home)
        if action == "preview":
            docstore.check_fts5()
            if docstore.index_path(folder, home).is_file():

                def counts():
                    index = docstore.open_index(folder, home)
                    try:
                        return index.documents, index.passages
                    finally:
                        index.close()

                documents, count = await asyncio.to_thread(counts)
                return {
                    "folder": label,
                    "indexed": True,
                    "documents": documents,
                    "passages": count,
                    "line": f"{label} · {contents(documents, count)}",
                }
            found = await asyncio.to_thread(docstore.survey, folder)
            # Search by meaning is offered in the terminal, which asks this
            # computer's model servers for an embedding model; here keywords.
            return {
                "indexed": False,
                **offer_fields(label, found, None, index_folder_label(folder, home)),
            }
        if action in {"on", "off"}:
            if action == "on":
                self._docs_ready(runtime)
                await runtime.agent.set_mode("docs")
            elif runtime.agent.mode == "docs":
                await runtime.agent.set_mode(mode_before_docs(runtime.session.events))
            runtime.config["mode"] = runtime.agent.mode
            return {**runtime.status(), "busy": False}
        if action != "build":
            raise invalid("Unknown docs action; use preview, build, on or off")
        import threading
        import time

        loop = asyncio.get_running_loop()
        stop, last = threading.Event(), [0.0]
        follow = asyncio.create_task(self.cancel_event.wait())
        follow.add_done_callback(lambda _task: stop.set())

        def progress(done: int, total: int, current: str) -> None:
            now = time.monotonic()
            if total and (now - last[0] >= 0.2 or done == total):
                last[0] = now
                event = {"type": "docs_progress", "done": done, "total": total, "current": current}
                loop.call_soon_threadsafe(lambda: asyncio.ensure_future(self._event(event)))

        def work():
            index = docstore.build(folder, home, progress=progress, cancel=stop)
            try:
                return index.last_report
            finally:
                index.close()

        started = time.monotonic()
        try:
            report = await asyncio.to_thread(work)
        except GearFifthError as error:
            if error.code != "busy":  # "busy": another Gear Fifth is making this index
                await asyncio.to_thread(docstore.forget, folder, home)
            raise
        except OSError:
            await asyncio.to_thread(docstore.forget, folder, home)
            raise
        finally:
            follow.cancel()
        if stop.is_set():
            await asyncio.to_thread(docstore.forget, folder, home)
            raise GearFifthError("cancelled", "Stopped; no index was made.")
        seconds = max(0.1, time.monotonic() - started)
        await runtime.agent.set_mode("docs")
        runtime.config["mode"] = "docs"
        return {
            **runtime.status(),
            "busy": False,
            "documents": report.documents,
            "passages": report.passages,
            "seconds": round(seconds, 1),
            "line": f"Read {contents(report.documents, report.passages)} in {seconds:.1f} s"
            " · you can ask now",
            "left_out_line": left_out_line(report.left_out) if report.left_out else "",
        }

    def _commands(self, runtime: Runtime, output):
        """The terminal's local commands for one request, sharing this connection's
        model lists."""
        from .commands import SessionCommands

        return SessionCommands(
            runtime.agent,
            runtime.config,
            runtime.tools,
            runtime.session,
            Presenter(output=output, asks_questions=False),
            CommandContext(self),
            self._memory_store(runtime),
            inspect_view=runtime.inspect_async,
            artifact_view=runtime.artifact,
            switch_model=runtime.set_model,
            model_memory=self.model_memory,
        )

    async def _models(self, runtime: Runtime, watch: bool, stop: asyncio.Event) -> dict:
        """The /model list as data: a ``model_menu`` event with the whole list each
        time it changes, until every source answered (or, with ``watch``, until
        ``cancel``, ``close`` or another operation ends it). The result is the last
        list and whether it was stopped. No model request is made."""
        commands = self._commands(runtime, BoundedText())
        menu = commands.model_menu()
        sent = None
        menu.start(watch=watch)
        try:
            while True:
                menu.changed.clear()
                state = menu.state()
                if state != sent:
                    await self._event({"type": "model_menu", "menu": state})
                    sent = state
                if stop.is_set() or not watch and menu.settled():
                    break
                waiters = [
                    asyncio.create_task(menu.changed.wait()),
                    asyncio.create_task(stop.wait()),
                ]
                try:
                    await asyncio.wait(waiters, return_when=asyncio.FIRST_COMPLETED)
                finally:
                    for waiter in waiters:
                        waiter.cancel()
                    await asyncio.gather(*waiters, return_exceptions=True)
        finally:
            await menu.stop()
            # /model NAME then reaches what the list found, also a server not set up.
            commands.menu_closed(menu)
        return {"menu": menu.state(), "stopped": stop.is_set()}

    async def _stop_listing(self) -> None:
        """Close an open model list and wait until it has ended."""
        ended = self.listing
        if ended is None:
            return
        if self.listing_stop is not None:
            self.listing_stop.set()
        try:
            await asyncio.wait_for(ended.wait(), 5)
        except TimeoutError:
            pass

    async def _memory(self, runtime: Runtime, params: dict):
        fields(
            params,
            {
                "action",
                "query",
                "view",
                "source_ids",
                "offset",
                "cursor",
                "enabled",
                "id",
                "revision",
                "text",
            },
        )
        action = string(params, "action", default="status", maximum=32)
        allowed = {
            "status": {"action"},
            "recall": {"action", "query", "view", "source_ids", "offset", "cursor"},
            "auto": {"action", "enabled"},
            "clear": {"action"},
            "list": {"action", "query"},
            "show": {"action", "id"},
            "add": {"action", "text"},
            "set": {"action", "id", "revision", "text"},
            "forget": {"action", "id", "revision"},
        }
        if action not in allowed or set(params) - allowed[action]:
            raise invalid("Unknown memory action or parameters")
        agent = runtime.agent
        if action == "status":
            return agent.memory_status()
        if action == "auto":
            if type(params.get("enabled")) is not bool:
                raise invalid("enabled must be a boolean")
            return await agent.set_automatic_memory(params["enabled"])
        if action == "clear":
            return await agent.clear_automatic_memory()
        if action == "recall":
            return await agent.memory_recall(
                string(params, "query", default="", nonempty=False, maximum=4096),
                source_ids=params.get("source_ids"),
                offset=params.get("offset", 0),
                view=params.get("view", "evidence"),
                cursor=params.get("cursor"),
                cancel=self.cancel_event,
            )
        store = self._memory_store(runtime)
        if action == "list":
            return {
                "items": store.page(
                    string(params, "query", default="", nonempty=False, maximum=8192)
                )
            }
        if action == "add":
            result = await asyncio.to_thread(store.remember, string(params, "text", maximum=8192))
        else:
            identifier = integer(params, "id", 0, 1, 2**63 - 1)
            if action == "show":
                return store.get(identifier)
            revision = integer(params, "revision", 0, 1, 2**63 - 1)
            if action == "set":
                result = await asyncio.to_thread(
                    store.replace, identifier, revision, string(params, "text", maximum=8192)
                )
            else:
                await asyncio.to_thread(store.forget, identifier, revision)
                result = {"forgotten": identifier}
        await agent.project_memory_changed()
        return result

    async def _team(self, runtime: Runtime, params: dict):
        fields(params, {"action", "enabled", "id"})
        action = string(params, "action", default="status", maximum=32)
        allowed = {
            "status": {"action", "id"},
            "enable": {"action", "enabled"},
            "integrate": {"action", "id"},
        }
        if action not in allowed or set(params) - allowed[action]:
            raise invalid("Unknown team action or parameters")
        if action == "enable":
            if type(params.get("enabled")) is not bool:
                raise invalid("enabled must be a boolean")
            return await runtime.agent.set_teams_enabled(params["enabled"])
        if action == "status":
            identifier = string(params, "id", maximum=128) if "id" in params else None
            return runtime.agent.team_status(identifier)
        return await runtime.agent.integrate_team(
            string(params, "id", maximum=128), cancel=self.cancel_event
        )

    async def close(self) -> None:
        if self.closed or self.closing:
            return
        self.closing = True
        supervisor = (
            asyncio.create_task(self.timeline_service.close()) if self.timeline_service else None
        )
        try:
            if self.listing_stop is not None:
                self.listing_stop.set()
            if self.cancel_event:
                self.cancel_event.set()
            for _, future in self.approvals.values():
                if not future.done():
                    future.set_result({"decision": "reject"})
            if self.activity_service is not None:
                self.activity_service.stop()
            operation = self.operation
            if operation and operation is not asyncio.current_task():
                if self.runtime is None:
                    operation.cancel()
                try:
                    await wait_for_task(operation, 5)
                except (TimeoutError, asyncio.CancelledError):
                    operation.cancel()
                    await asyncio.gather(operation, return_exceptions=True)
                except Exception:
                    pass
            try:
                if self.activity_service is not None:
                    await self.activity_service.close()
                if supervisor:
                    await supervisor
            finally:
                if self.runtime:
                    await self.runtime.close()
        finally:
            self.closed = True
            self.closing = False


def error_record(error: BaseException) -> dict:
    if isinstance(error, GearFifthError):
        return error.to_dict()
    if isinstance(error, asyncio.CancelledError):
        return GearFifthError("cancelled", "Operation cancelled").to_dict()
    if isinstance(error, (OSError, ValueError, TypeError, UnicodeError)):
        # Untrusted paths/config and exception reprs may contain credential values.
        return GearFifthError(
            "invalid_arguments", "Invalid request or unavailable local resource"
        ).to_dict()
    return GearFifthError(
        "internal", "The operation failed; review the saved session before retrying"
    ).to_dict()


def encode_packet(packet: dict) -> bytes:
    value = (
        json.dumps(packet, ensure_ascii=False, allow_nan=False, separators=(",", ":")) + "\n"
    ).encode(errors="backslashreplace")
    if len(value) > MAX_RESPONSE:
        raise GearFifthError(
            "output_limit",
            "Protocol response exceeds its byte limit; inspect the saved session",
            side_effect="possible",
        )
    return value


def packet_emitter(writer, disconnected: asyncio.Event):
    """Shared bounded, serialized writes for local frontend protocols."""
    lock = asyncio.Lock()

    async def emit(packet: dict) -> None:
        encoded = encode_packet(packet)
        try:
            async with asyncio.timeout(5):
                async with lock:
                    writer.write(encoded)
                    await writer.drain()
        except (OSError, TimeoutError, ConnectionError):
            disconnected.set()
            raise GearFifthError(
                "connection_closed", "Frontend disconnected or stopped reading"
            ) from None

    return emit


async def serve(
    reader: asyncio.StreamReader, writer, *, home=None, factory=open_runtime, resolver=resolve_open
) -> None:
    """Serve one frontend over Gear Fifth's JSONL protocol until it disconnects.

    Each request is one line ``{"id", "method", "params"}`` of at most 1 MiB,
    with a new nonnegative integer ``id``; each reply is one line with that
    ``id`` and ``result`` or ``error``. Events and approval requests arrive as
    lines without an ``id``. A connection holds one session (see
    :class:`JsonServer`). ``factory`` is called like ``open_runtime``; embedders
    pass one that adds extensions. ``resolver`` turns open parameters into saved
    settings under ``home``. A malformed request ends the connection, and the
    session is closed before this returns. ``stdio(serve)`` runs it on the
    process's standard streams.
    """
    pending: dict[asyncio.Task, str] = {}
    identifiers: set[int] = set()
    disconnected = asyncio.Event()
    emit = packet_emitter(writer, disconnected)
    server = JsonServer(emit, home=home, factory=factory, resolver=resolver)

    async def handle(identifier: int, method: str, params: dict):
        try:
            result = await server.dispatch(method, params)
            packet = {"id": identifier, "result": result}
        except (Exception, asyncio.CancelledError) as error:
            packet = {"id": identifier, "error": error_record(error)}
        try:
            await emit(packet)
        except GearFifthError as error:
            if error.code == "output_limit":
                try:
                    await emit({"id": identifier, "error": error.to_dict()})
                except (Exception, asyncio.CancelledError):
                    disconnected.set()
            else:
                disconnected.set()
        except (Exception, asyncio.CancelledError):
            disconnected.set()
        if server.closed:
            disconnected.set()

    reading = stopping = None
    try:
        while not server.closed and not disconnected.is_set():
            reading = asyncio.create_task(reader.readline())
            stopping = asyncio.create_task(disconnected.wait())
            done, _ = await asyncio.wait({reading, stopping}, return_when=asyncio.FIRST_COMPLETED)
            if stopping in done:
                break
            stopping.cancel()
            await asyncio.gather(stopping, return_exceptions=True)
            try:
                raw = reading.result()
                if not raw:
                    break
                if len(raw) > MAX_REQUEST or not raw.endswith(b"\n"):
                    raise invalid("Request exceeds byte limit or is not newline terminated")
                packet = json.loads(raw.decode("utf-8"), parse_constant=invalid_constant)
                if not isinstance(packet, dict) or set(packet) != {"id", "method", "params"}:
                    raise invalid("Request must contain id, method and params")
                identifier = packet["id"]
                if type(identifier) is not int or not 0 <= identifier <= 2**53 - 1:
                    raise invalid("Request id must be a nonnegative safe integer")
                if identifier in identifiers:
                    raise invalid("Request id has already been used")
                if len(identifiers) >= MAX_REQUEST_IDS:
                    raise invalid("Connection request limit reached; reopen the frontend")
                if (
                    not isinstance(packet["method"], str)
                    or len(packet["method"]) > 32
                    or not isinstance(packet["params"], dict)
                ):
                    raise invalid("Invalid method or parameters")
            except (ValueError, TypeError, UnicodeError, RecursionError, GearFifthError) as error:
                await emit({"id": None, "error": error_record(error)})
                break
            identifiers.add(identifier)
            if len(pending) >= MAX_PENDING:
                await emit(
                    {
                        "id": identifier,
                        "error": GearFifthError("busy", "Too many pending requests").to_dict(),
                    }
                )
                continue
            task = asyncio.create_task(handle(identifier, packet["method"], packet["params"]))
            pending[task] = packet["method"]
            task.add_done_callback(lambda finished: pending.pop(finished, None))
    finally:
        for task in (reading, stopping):
            if task and not task.done():
                task.cancel()
        await asyncio.gather(
            *[task for task in (reading, stopping) if task], return_exceptions=True
        )
        try:
            await server.close()
        finally:
            # Detached inspection owns no session resources. Settle its waiters
            # even on failed close, preserving the close response and task cleanup.
            inspections = [
                task
                for task, method in pending.items()
                if method in {"inspect", "artifact", "git_changes", "jobs"}
            ]
            for task in inspections:
                task.cancel()
            await asyncio.gather(*inspections, return_exceptions=True)
        await asyncio.gather(*pending, return_exceptions=True)


async def stdio(handler=serve) -> None:
    if sys.platform == "win32":
        raise GearFifthError(
            "unavailable", "Gear Fifth's stdio frontend currently requires POSIX pipes"
        )
    loop = asyncio.get_running_loop()
    reader = asyncio.StreamReader(limit=MAX_REQUEST + 1)
    read_transport, _ = await loop.connect_read_pipe(
        lambda: asyncio.StreamReaderProtocol(reader), sys.stdin.buffer
    )
    write_transport, protocol = await loop.connect_write_pipe(
        lambda: OutputProtocol(loop), sys.stdout.buffer
    )
    writer = asyncio.StreamWriter(write_transport, protocol, None, loop)
    task = asyncio.current_task()
    installed = []
    for signum in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(signum, task.cancel)
        installed.append(signum)
    try:
        await handler(reader, writer)
    finally:
        for signum in installed:
            loop.remove_signal_handler(signum)
        read_transport.close()
        writer.close()
        try:
            await asyncio.wait_for(writer.wait_closed(), 1)
        except (OSError, TimeoutError):
            write_transport.abort()


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Gear Fifth local JSONL backend for trusted frontends", allow_abbrev=False
    )
    parser.parse_args()
    try:
        asyncio.run(stdio())
    except (GearFifthError, OSError, asyncio.CancelledError, KeyboardInterrupt) as error:
        if not isinstance(error, (asyncio.CancelledError, KeyboardInterrupt)):
            print("Gear Fifth server: " + error_record(error)["message"], file=sys.stderr)
        raise SystemExit(1) from None
    except Exception as error:
        print("Gear Fifth server: " + record_crash(error, "gearfifth-server"), file=sys.stderr)
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
