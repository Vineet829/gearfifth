"""A local frontend's timeline graph, supervised agents and explicit approval answers."""

from __future__ import annotations

import asyncio
import json
import os
import re
from pathlib import Path
from types import SimpleNamespace

from .presentation import sanitize
from .protocol import GearFifthError
from .providers.common import redact_records
from .runtime_settings import TimelineTransport, resolve_open, session_open_elsewhere
from .server import approval_display, approval_response, fields, integer, invalid, string
from .session import read_start, validate_session_id
from .timeline_runs import TimelineRuns
from .timeline_steps import completed_steps, step_checkpoints, step_range
from .timelines import TIMELINE_ERRORS

_FIELDS = {
    "graph": ((), ()),
    "save": ((), ("label",)),
    "fork": (("checkpoint",), ()),
    "start": (("checkpoint", "task"), ()),
    "run": (("branch", "task"), ()),
    "open": (("branch",), ("activate",)),
    "steps": (("checkpoint",), ("grouped",)),
    "compare": (("before", "after"), ("path",)),
    "control": (("branch", "command", "task_seq", "instance"), ()),
    "step_checkpoint": (("result_seq",), ("task_seq",)),
    "review": (("branch",), ()),
}
_APPROVAL = ("request_id", "token", "task_seq", "instance")


def _parameters(params, source):
    if not isinstance(params, dict):
        raise invalid("Timeline requests require an action")
    action = string(params, "action", maximum=32)
    if action not in _FIELDS:
        raise invalid("Unknown timeline action")
    required, optional = _FIELDS[action]
    if action == "review" and "decision" in params:
        required, optional = (*required, "decision", *_APPROVAL), ("scope",)
    fields(params, {"action", "source_session", *required, *optional}, {"action", *required})
    if "source_session" in params and string(params, "source_session", maximum=128) != source:
        raise invalid("This request belongs to another foreground session. Refresh Timelines.")
    if "branch" in params:
        validate_session_id(string(params, "branch", maximum=128))
    for key in ("checkpoint", "before", "after"):
        if key in params and not re.fullmatch(
            r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}:[1-9][0-9]{0,18}", string(params, key, maximum=148)
        ):
            raise invalid("Choose a saved checkpoint from this timeline graph")
    for key in ("task_seq", "result_seq"):
        if key in params:
            integer(params, key, 0, 1, 2**53 - 1)
    for key in ("instance", "token"):
        if key in params and not re.fullmatch("[0-9a-f]{32}", string(params, key, maximum=32)):
            raise invalid(f"Invalid {key} for the selected branch")
    if "task" in params:
        string(params, "task")
    if "label" in params:
        string(params, "label", maximum=360, nonempty=False)
    if "grouped" in params and type(params["grouped"]) is not bool:
        raise invalid("grouped must be a boolean")
    if "activate" in params and type(params["activate"]) is not bool:
        raise invalid("activate must be a boolean")
    if "command" in params and params["command"] not in ("hold", "resume", "step", "stop"):
        raise invalid("Choose a live timeline control")
    if "request_id" in params:
        string(params, "request_id", maximum=256)
    if "path" in params:
        path = params["path"]
        try:
            valid = (
                isinstance(path, str)
                and 0 < len(os.fsencode(path)) <= 16_384
                and "\0" not in path
                and (path == "." or not any(s in ("", ".", "..") for s in path.split("/")))
            )
        except UnicodeEncodeError:
            valid = False
        if not valid:
            raise invalid("Choose a relative path from the saved comparison")
    return action


def _steps(index, source, checkpoint, grouped=False):
    group = index.checkpoint_steps(source, checkpoint, grouped=grouped)
    return {
        "node": group["node"],
        "steps": [
            {
                "key": redact_records(step.key),
                "kind": step.kind,
                "text": sanitize(redact_records(step.text)),
                "at_ms": step.at_ms,
                "seq": step.seq,
                "result_seq": step.result_seq,
                "right": sanitize(redact_records(step.right)),
                "mark": step.mark,
                "detail": [sanitize(redact_records(line)) for line in step.detail],
                "phases": [{"label": p.label, "at_ms": p.at_ms, "seq": p.seq} for p in step.phases],
            }
            for step in group["steps"]
        ],
    }


def _step_points(index, session, seq, expected_task):
    events = session.events
    if seq > len(events):
        raise invalid("Choose a saved step from the current transcript")
    if expected_task is not None and expected_task != next(
        (i + 1 for i in range(seq - 1, -1, -1) if events[i]["kind"]["type"] == "user_message"),
        None,
    ):
        raise invalid("The selected step belongs to another task")
    for step in completed_steps(events, seq - 1, seq):
        if step.result_seq == seq and (span := step_range(step)):
            return step_checkpoints(index.graph(session.id), *span)
    raise invalid("Choose a completed tool step from the current transcript")


def _workspace(index, source, target):
    owner, branch = index.branch(source), index.branch(target)
    if not owner or not branch or owner["family"] != branch["family"]:
        raise invalid("Choose a branch from this timeline graph")
    journal = index.sessions / (target + ".jsonl")
    start = read_start(journal)
    if not start or start["kind"].get("workspace") != branch["workspace"]:
        raise invalid("The saved workspace for this branch is unavailable")
    if source != target and session_open_elsewhere(journal):
        raise GearFifthError("busy", "This branch is already open.")
    folder = index.ensure_workspace(target) or Path(branch["workspace"])
    if not folder.is_dir():
        raise invalid("The saved workspace for this branch is unavailable")
    return folder


class ServerTimelines:
    """One connection supervises its background branches across foreground switches."""

    def __init__(self, server):
        self.server = server
        self.switching = False
        self.requests = set()
        self.changing = set()
        self.notification = None
        self.runs = TimelineRuns(None, None, self.changed, opener_for=self.opener)

    def changed(self, _words=None):
        runtime = self.server.runtime
        if not runtime or self.server.closing or self.server.closed:
            return
        if self.notification is None or self.notification.done():
            self.notification = asyncio.create_task(
                self.server._event({"type": "timelines_changed", "session": runtime.session.id})
            )
            self.notification.add_done_callback(lambda t: None if t.cancelled() else t.exception())

    def opener(self, source):
        foreground = self.server._require_runtime()
        if foreground.session.id != source:
            raise invalid("The session that requested this branch is no longer open.")
        route = SimpleNamespace(**self.server.timeline_route)
        transport = TimelineTransport.from_session(route, foreground)

        async def open_branch(target, workspace, sink, approve):
            options = await asyncio.to_thread(
                resolve_open,
                {"workspace": str(workspace), "session_id": target},
                home=self.server.home,
                timeline_transport=transport,
            )
            if options["workspace"] != workspace:
                raise invalid("The requested timeline belongs to a different workspace")
            return await self.server.factory(**options, event_sink=sink, approver=approve)

        return open_branch

    async def graph(self, runtime, recorder):
        issue = recorder.scope_issue
        if not issue:
            try:
                await recorder.start(idle=not runtime.agent._busy and not runtime.task_running())
            except TIMELINE_ERRORS as error:
                recorder.failed(error)
            if recorder.error:
                issue = f"Could not save the workspace. {recorder.error}"
        graph = await recorder.live_heads(
            await asyncio.to_thread(recorder.index.graph, runtime.session.id)
        )
        return {
            **graph,
            "nodes": [{**p, "label": redact_records(p["label"])} for p in graph["nodes"]],
            "heads": [{**h, **(self.runs.describe(h["session"]) or {})} for h in graph["heads"]],
            **(
                {"issue": redact_records(issue), "scope_blocked": bool(recorder.scope_issue)}
                if issue
                else {}
            ),
        }

    async def dispatch(self, runtime, params):
        source = runtime.session.id
        action = _parameters(params, source)
        recorder = runtime.agent.timelines
        if recorder is None:
            raise GearFifthError("session_io", "Timeline storage is unavailable in this session.")
        if action == "open" and params.get("activate") and self.changing:
            raise GearFifthError("busy", "Finish the pending timeline action before switching.")
        done = asyncio.get_running_loop().create_future()
        self.requests.add(done)
        if (
            action in ("start", "run", "fork", "control")
            or action == "review"
            and "decision" in params
        ):
            self.changing.add(done)
        try:
            result = await self._action(action, params, runtime, source, recorder)
            if action != "open" and self.server.runtime is not runtime:
                raise invalid("The foreground session changed. Refresh Timelines.")
            return result
        finally:
            self.requests.discard(done)
            self.changing.discard(done)
            done.set_result(None)

    async def _action(self, action, params, runtime, source, recorder):
        index = recorder.index
        branch = params.get("branch")
        point = params.get("checkpoint")
        if action == "graph":
            return await self.graph(runtime, recorder)
        if action == "steps":
            return await asyncio.to_thread(
                _steps, index, source, point, params.get("grouped", False)
            )
        if action == "step_checkpoint":
            return await asyncio.to_thread(
                _step_points, index, runtime.session, params["result_seq"], params.get("task_seq")
            )
        if action == "compare":
            if "path" in params and redact_records(params["path"]) != params["path"]:
                raise invalid("This filename is protected.")
            result = await asyncio.to_thread(
                index.timeline_changes,
                source,
                params["before"],
                params["after"],
                params.get("path"),
            )
            # A name containing a known credential must not be disclosed as a selectable path.
            if "files" in result:
                visible = [r for r in result["files"] if redact_records(r["path"]) == r["path"]]
                if len(visible) != len(result["files"]):
                    return {
                        **result,
                        "files": visible,
                        "notice": "A protected filename was omitted.",
                    }
            return result
        if action == "open":
            return await self.open(runtime, index, branch, params.get("activate", False))
        if action == "review":
            return await self.review(index, source, branch, params)
        if action == "control":
            reply = await recorder.control_timeline(
                branch, params["command"], params["task_seq"], params["instance"]
            )
        elif action == "save":
            point = await runtime.agent.save_timeline_checkpoint(params.get("label"))
            reply = {"checkpoint": point, "message": "Checkpoint saved."}
        elif action == "fork":
            branch = await asyncio.to_thread(index.fork, source, point)
            reply = {"branch": branch, "message": "Branch saved."}
        elif action == "start":
            branch, message = await self.runs.start(index, source, point, params["task"])
            reply = {"branch": branch, "message": message}
        else:
            await self.runs.launch(index, source, branch, params["task"])
            reply = {"branch": branch, "message": "Starting the branch task."}
        self.changed()
        return reply

    async def review(self, index, source, branch, params):
        item = await self.runs.branch_approval(index, source, branch)
        self.server._require_runtime()
        if "decision" not in params:
            if item is None:
                return {"branch": branch, "approval": None}
            return {
                "branch": branch,
                "approval": {
                    **item.identity,
                    "display": {
                        **redact_records(approval_display(item.request, item.workspace)),
                        "details": json.dumps(
                            redact_records(item.request["action"]), ensure_ascii=True, indent=2
                        ),
                    },
                    "scopes": list(item.request.get("scopes", ["once"])),
                    "strict": bool(item.request.get("strict")),
                    "confirm": bool(item.request.get("confirm")),
                },
            }
        identity = {key: params[key] for key in _APPROVAL}
        if item is None or item.identity != identity:
            raise GearFifthError("approval_rejected", "That branch approval has expired.")
        item.resolve(
            identity,
            approval_response(
                item.request, {k: params[k] for k in ("decision", "scope") if k in params}
            ),
        )
        self.changed()
        return {"branch": branch, "accepted": True, "message": "Approval answer sent."}

    async def open(self, foreground, index, target, activate):
        source = foreground.session.id
        self.switching = activate
        try:
            if activate and target != source:
                self.require_idle(foreground)
            if self.runs.active(target):
                raise GearFifthError("busy", "This branch is already open for a supervised task.")
            workspace = await asyncio.to_thread(_workspace, index, source, target)
            result = {"branch": target, "workspace": str(workspace), "message": "Branch ready."}
            if not activate:
                return result
            if target == source:
                return {**result, "status": self.server.open_status(foreground)}
            if self.server.cancel_event.is_set():
                raise GearFifthError("cancelled", "Opening the branch was cancelled.")
            owner = object()
            event, approve = self.server.foreground_callbacks(owner)
            candidate = await self.opener(source)(target, workspace, event, approve)
            try:
                if (
                    self.server._require_runtime() is not foreground
                    or self.server.cancel_event.is_set()
                ):
                    raise GearFifthError("cancelled", "Opening the branch was cancelled.")
                self.require_idle(foreground)
                status = self.server.open_status(candidate)
                self.server.reset_model_memory()
                self.server.foreground = owner
                self.server.runtime = candidate
                if self.server.activity_service is not None:
                    self.server.activity_service.session_changed()
            finally:
                if self.server.runtime is not candidate:
                    await candidate.close()
            try:
                await foreground.close()
            except GearFifthError as error:
                status["warnings"].append(
                    f"Previous session cleanup: {redact_records(error.message)}"
                )
            return {**result, "message": "Branch opened.", "status": status}
        finally:
            self.switching = False

    def require_idle(self, runtime):
        if (
            runtime.agent._busy
            or runtime.task_running()
            or runtime.question_open()
            or any(not future.done() for _, future in self.server.approvals.values())
        ):
            raise GearFifthError(
                "busy", "Finish the foreground task and answer its open question before switching."
            )

    async def close(self):
        try:
            await self.runs.close()
        finally:
            if self.requests:
                await asyncio.wait(tuple(self.requests))
            if self.notification:
                await asyncio.gather(self.notification, return_exceptions=True)
