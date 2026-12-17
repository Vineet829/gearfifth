"""The desktop's checkpoint graph, branch operations and scoped protocol replies."""

from __future__ import annotations

import re
from dataclasses import dataclass

from ..protocol import GearFifthError
from ..session import valid_checkpoint_label, validate_session_id
from .text import shown

# The web page can request an approval for display. Only the native input gate
# can answer it. In particular, an answer is never a valid page timeline intent.
_FIELDS = {
    "graph": ((), ()),
    "save": ((), ("label",)),
    "fork": (("checkpoint",), ("switch",)),
    "start": (("checkpoint", "task"), ()),
    "run": (("branch", "task"), ()),
    "open": (("branch",), ()),
    "steps": (("checkpoint",), ("grouped",)),
    "compare": (("before", "after"), ("path",)),
    "control": (("branch", "command", "task_seq", "instance"), ()),
    "review": (("branch",), ()),
    "step_checkpoint": (("result_seq",), ("task_seq",)),
}
_READS = {"graph", "steps", "compare", "step_checkpoint", "review"}
_APPROVAL_ID = ("request_id", "token", "task_seq", "instance")
_ACTIVE = {"starting", "running", "approval"}
POLL_SECONDS = 2.0


def _session(value):
    try:
        return bool(validate_session_id(value))
    except GearFifthError:
        return False


def _checkpoint(value):
    if not isinstance(value, str) or len(value) > 150:
        return False
    session, _, seq = value.partition(":")
    return _session(session) and bool(re.fullmatch(r"[1-9][0-9]{0,18}", seq))


def valid_timeline_fields(fields, *, native=False):
    if not isinstance(fields, dict) or type(fields.get("action")) is not str:
        return False
    action = fields["action"]
    if action not in _FIELDS:
        return False
    required, optional = _FIELDS[action]
    if native and action == "review" and "decision" in fields:
        required = ("branch", *_APPROVAL_ID, "decision")
        optional = ("scope",)
    if set(required) - fields.keys() or fields.keys() - {
        "action",
        "source_session",
        *required,
        *optional,
    }:
        return False
    for key, value in fields.items():
        if key in ("source_session", "branch") and not _session(value):
            return False
        if key in ("checkpoint", "before", "after") and not _checkpoint(value):
            return False
        if key in ("task_seq", "result_seq") and not (type(value) is int and 0 < value < 2**53):
            return False
        if key in ("token", "instance") and not (
            isinstance(value, str) and re.fullmatch(r"[0-9a-f]{32}", value)
        ):
            return False
        if key == "request_id" and not (
            isinstance(value, str) and 0 < len(value) <= 256 and value.isprintable()
        ):
            return False
        if key == "grouped" and type(value) is not bool:
            return False
        if key == "label" and not valid_checkpoint_label(value):
            return False
        if key == "task" and not (
            isinstance(value, str) and 0 < len(value) <= 200_000 and value.strip()
        ):
            return False
        if key == "path" and not (
            isinstance(value, str)
            and 0 < len(value) <= 4096
            and "\0" not in value
            and (value == "." or all(part not in ("", ".", "..") for part in value.split("/")))
        ):
            return False
        if key == "switch" and type(value) is not bool:
            return False
        if key == "command" and value not in ("hold", "step", "resume", "stop"):
            return False
        if key == "decision" and value not in ("approve", "deny"):
            return False
        if key == "scope" and value not in ("once", "session"):
            return False
    return True


def empty_timelines():
    return {
        "current": "",
        "heads": [],
        "nodes": [],
        "issue": "",
        "scope_blocked": False,
        "pending": "",
        "busy": False,
        "notice": "",
        "receipt": None,
        "steps": None,
        "comparison": None,
        "review": None,
        "step_checkpoint": None,
        "navigation": None,
    }


@dataclass(eq=False)
class TimelineRequest:
    source: str
    fields: dict
    revision: int
    wanted: bool = True
    command: str | None = None
    strict_confirmation: bool = False

    @property
    def action(self):
        return self.fields["action"]


class DesktopTimelines:
    def __init__(self, app):
        self.app = app
        self.reads: dict[str, TimelineRequest] = {}
        self.queued: dict[str, TimelineRequest] = {}
        self.receipt_serial = 0
        self.mutation: TimelineRequest | None = None
        self.owned: set[str] = set()
        self.timer = None
        self.timer_soon = False
        self.again = False
        self.revision = 0
        self.navigation_serial = 0
        self.step_serial = 0
        self.review_changed = False
        self.next_confirmation: str | None = None
        self.deferred_command: tuple[str, str, dict] | None = None

    @property
    def state(self):
        return self.app.view.work.timelines

    @property
    def visible(self):
        work = self.app.view.work
        return work.open and work.view == "timelines"

    def update(self, **values):
        if any(self.state[key] != value for key, value in values.items()):
            self.app.view.set_work(timelines={**self.state, **values})

    def close_panel(self):
        # A response to a closed detail/review cannot resurrect its selection.
        self.queued.clear()
        self.deferred_command = None
        self.review_changed = False
        self.next_confirmation = None
        for request in self.reads.values():
            if request.action != "graph":
                request.wanted = False
        self.update(review=None)
        self.activity()
        if self.owned:
            self.poll_later(soon=True)
        else:
            self.stop_timer()

    def reset(self, *, keep_workers=False):
        self.stop_timer()
        self.reads.clear()
        self.queued.clear()
        self.mutation = None
        self.again = False
        self.revision += 1
        self.review_changed = False
        self.next_confirmation = None
        self.deferred_command = None
        if not keep_workers:
            self.owned.clear()
        self.app.view.set_work(timelines=empty_timelines())

    def stop_timer(self):
        if self.timer is not None:
            self.timer.cancel()
            self.timer = None
        self.timer_soon = False

    def poll_later(self, *, soon=False):
        if not self.app.ready or self.app.closing or not (self.visible or self.owned):
            return
        if self.timer is not None:
            if not soon or self.timer_soon:
                return
            self.stop_timer()
        if "graph" in self.reads:
            self.again |= soon
            return
        self.timer_soon = soon
        self.timer = self.app.schedule(0.15 if soon else POLL_SECONDS, self.refresh)

    def refresh(self):
        self.stop_timer()
        if (
            self.app.ready
            and not self.switching()
            and (self.visible or self.owned)
            and "graph" not in self.reads
        ):
            self.send({"action": "graph"})

    def changed(self, session):
        if session == self.app.session_id:
            self.review_changed |= bool(self.visible and self.state["review"])
            self.poll_later(soon=True)

    def running(self):
        return bool(self.owned or self.mutation and self.mutation.action in ("start", "run"))

    def switching(self):
        return self.mutation is not None and self.mutation.action == "open"

    def holds_foreground(self):
        return bool(
            self.mutation
            and (self.mutation.action in ("open", "save") or self.mutation.fields.get("switch"))
        )

    def activity(self):
        first_graph = self.visible and not self.state["current"] and "graph" in self.reads
        reading = next(
            (key for key, req in reversed(self.reads.items()) if key != "graph" and req.wanted),
            "graph" if first_graph else "",
        )
        self.update(
            pending=self.mutation.action if self.mutation else reading,
            busy=bool(self.mutation or first_graph),
        )

    def receipt(self, fields, result, *, ok, message):
        self.receipt_serial += 1
        self.update(
            receipt={
                **{k: fields[k] for k in ("branch", "checkpoint") if k in fields},
                **{k: v for k, v in result.items() if k != "status"},
                "action": fields["action"],
                "ok": ok,
                "message": message,
                "serial": self.receipt_serial,
            },
            notice=message,
        )

    def _reject(self, fields, message):
        if fields["action"] == "compare":
            endpoints = {key: fields[key] for key in ("before", "after", "path") if key in fields}
            self.update(comparison={**endpoints, "error": message}, notice="")
        elif fields["action"] not in _READS or "decision" in fields:
            self.receipt(fields, {}, ok=False, message=message)
        else:
            self.update(notice=message)
        return False

    def navigate(self, branch, view="branches"):
        self.navigation_serial += 1
        self.update(navigation={"serial": self.navigation_serial, "branch": branch, "view": view})

    def composer(self, raw):
        """Take a desktop /timelines command. None leaves ordinary input to the composer."""
        from ..commands import command_text, timeline_text_input

        text = command_text(raw)
        if ("\n" in text and not timeline_text_input(text)) or text.partition(" ")[
            0
        ] != "/timelines":
            return None
        _, _, argument = text.partition(" ")
        if not argument.startswith(("run ", "start ")):
            argument = argument.strip()
        if argument in ("", "list", "graph"):
            self.deferred_command = None
            self.app.open_work("timelines")
            self.consume(raw)
            return True
        action, _, rest = argument.partition(" ")
        if action in ("start", "run"):
            match = re.fullmatch(r"(\S+)\s(.*)", rest, re.DOTALL)
            key = "checkpoint" if action == "start" else "branch"
            fields = {"action": action, key: match[1], "task": match[2]} if match else {}
            usage = (
                f"/timelines {action} {'CHECKPOINT_ID' if action == 'start' else 'SESSION_ID'} TASK"
            )
        elif action in ("fork", "rewind"):
            fields = {"action": "fork", "checkpoint": rest.strip(), "switch": action == "rewind"}
            usage = f"/timelines {action} CHECKPOINT_ID"
        elif action in ("review", "status"):
            fields = {"action": action, "branch": rest.strip()}
            usage = f"/timelines {action} SESSION_ID"
        else:
            fields = {}
            usage = "/timelines, or /timelines start CHECKPOINT_ID TASK"
        if not self.visible:
            self.app.open_work("timelines")
        valid = (
            _session(fields.get("branch")) if action == "status" else valid_timeline_fields(fields)
        )
        if not valid:
            self.deferred_command = None
            self.update(notice=f"Use {usage}.")
            return False
        if self.state["current"] != self.app.session_id:
            # The first graph binds all targets to this foreground family. A changed
            # draft, a closed panel or a switch cancels the queued command before dispatch.
            self.deferred_command = self.app.session_id, raw, fields
            self.refresh()
            return False
        return self.run_command(raw, fields)

    def consume(self, raw):
        self.app.history.add(raw)
        self.app.view.set_draft("")

    def run_command(self, raw, fields):
        if fields["action"] == "status":
            target = fields["branch"]
            if not any(h.get("session") == target for h in self.state["heads"]):
                return self._reject(fields, "This branch is no longer in the current timeline.")
            self.navigate(target)
            self.refresh()
        elif not self.submit(fields, command=raw):
            return False
        elif fields["action"] == "review":
            self.navigate(fields["branch"], "review")
        self.consume(raw)
        return True

    def submit(self, fields, *, command=None):
        app = self.app
        if not valid_timeline_fields(fields, native=True) or not app.ready or not app.session_id:
            return False
        source = fields.get("source_session", app.session_id)
        if source != app.session_id:
            return False
        action = fields["action"]
        if action == "graph":
            self.refresh()
            return True
        if action == "step_checkpoint":
            if not any(step.seq == fields["result_seq"] for step in app.view.steps()):
                return self._reject(fields, "This step is no longer in the current conversation.")
            if not self.visible:
                app.open_work("timelines")
        elif not self.visible or self.state["current"] != source:
            return False
        if self.state["scope_blocked"] and action in ("save", "start", "fork", "run"):
            return self._reject(
                fields, self.state["issue"] or "Choose a project folder to use checkpoints."
            )
        target = fields.get("branch")
        if target:
            head = next((h for h in self.state["heads"] if h.get("session") == target), None)
            if not head:
                return self._reject(fields, "This branch is no longer in the current timeline.")
            if action == "control":
                live = head.get("live") or {}
                if any(fields[key] != live.get(key) for key in ("task_seq", "instance")):
                    return self._reject(
                        fields, "This branch task has changed. Refresh to see its controls."
                    )
        if action in ("fork", "start", "steps", "compare"):
            nodes = {n.get("id") for n in self.state["nodes"]}
            if any(
                fields[k] not in nodes for k in ("checkpoint", "before", "after") if k in fields
            ):
                return self._reject(fields, "This checkpoint is no longer in the current timeline.")
        if action == "review" and "decision" in fields:
            review = self.state["review"] or {}
            approval = review.get("approval") or {}
            if review.get("branch") != target or any(
                approval.get(k) != fields[k] for k in _APPROVAL_ID
            ):
                return self._reject(
                    fields, "This approval has changed. Open Review for the current request."
                )
            if fields["decision"] == "approve":
                if fields.get("scope", "once") not in approval.get("scopes", ()):
                    return self._reject(fields, "This approval does not offer that choice.")
        if (action in ("open", "save") or fields.get("switch")) and (app.busy or app.approval):
            return self._reject(
                fields, "Finish the current task before switching branches or saving a checkpoint."
            )
        return self.send(fields, command=command)

    def send(self, fields, *, command=None, keep_review=False):
        app = self.app
        action = fields["action"]
        read = action in _READS and "decision" not in fields
        if self.mutation and self.mutation.fields == fields:
            return False  # a duplicate click cannot turn an accepted launch into a failure
        if self.switching() or not read and self.mutation:
            return self._reject(fields, "Wait for the current timeline operation to finish.")
        if action == "graph" and action in self.reads:
            return True
        request = TimelineRequest(app.session_id, dict(fields), self.revision, command=command)
        if action == "review" and not keep_review:
            approval = (self.state["review"] or {}).get("approval") or {}
            request.strict_confirmation = bool(
                fields.get("decision") == "approve"
                and approval.get("strict")
                and not approval.get("confirm")
            )
            self.next_confirmation = None
            self.update(review=None)
        if read and (previous := self.reads.get(action)):
            # At most one in flight plus the most recent selection for each detail.
            # The obsolete result can never replace the selected file, step or question.
            previous.wanted = True
            if previous.fields == request.fields:
                self.queued.pop(action, None)
            else:
                self.queued[action] = request
            self.activity()
            return True
        if read:
            self.reads[action] = request
        else:
            self.mutation = request
        if action != "graph":
            self.update(notice="")
        self.activity()
        params = {**fields, "source_session": app.session_id}
        params.pop("switch", None)
        if action == "open":
            params["activate"] = True
        if app._request("timelines", params, purpose="timeline", timeline=request) is None:
            self.reply(request, {}, "Gear Fifth could not send the timeline request.")
            return False
        return True

    def reply(self, request, result, error=""):
        if request is None or request.source != self.app.session_id:
            return
        action = request.action
        mutation = request is self.mutation
        if mutation:
            self.revision += 1
            self.mutation = None
        elif self.reads.get(action) is request:
            del self.reads[action]
            if queued := self.queued.pop(action, None):
                self.send(queued.fields, command=queued.command)
                return
        else:
            return
        self.activity()
        if not request.wanted:
            return
        if action == "graph":
            if request.revision != self.revision:
                self.again = True
            elif error:
                self.deferred_command = None  # the original draft is still in the box
                self.update(issue=error)
            elif result.get("current") == request.source:
                self.graph(result)
            soon, self.again = self.again, False
            self.poll_later(soon=soon)
            return
        if error:
            self._reject(request.fields, error)
            if request.command and not self.app.view.draft:
                self.app.view.set_draft(request.command)
            if mutation:
                self.poll_later(soon=True)
            return
        if not mutation:
            self.detail(request, result)
            return
        fields = request.fields
        branch = result.get("branch", fields.get("branch", ""))
        if action in ("start", "run") and branch:
            self.owned.add(branch)
        message = shown(result.get("message") or "")
        if action == "open":
            status = result.get("status")
            if (
                not isinstance(status, dict)
                or status.get("session_id") != fields["branch"]
                or not isinstance(status.get("workspace"), str)
                or not status["workspace"]
            ):
                self._reject(fields, "Gear Fifth could not confirm which timeline opened.")
                return
            self.app._timeline_opened(status)
        if request.strict_confirmation and result.get("accepted") and self.visible:
            self.next_confirmation = branch
            result = {**result, "awaiting_confirmation": True}
        self.receipt(fields, result, ok=True, message=message)
        if request.command and action in ("start", "run", "fork") and _session(branch):
            self.navigate(branch)
        if action == "fork" and fields.get("switch") and _session(branch):
            self.send({"action": "open", "branch": branch})
            return
        self.poll_later(soon=True)

    def graph(self, result):
        nodes = [row for row in result.get("nodes", ()) if isinstance(row, dict)]
        heads = [row for row in result.get("heads", ()) if isinstance(row, dict)]
        for head in heads:
            session = head.get("session")
            if not _session(session):
                continue
            # run_state belongs to this server's supervisor; live can also be
            # populated by an unrelated process. Only the former implies ownership.
            if head.get("run_state") in _ACTIVE:
                self.owned.add(session)
            elif head.get("run_state") in ("completed", "stopped", "failed"):
                self.owned.discard(session)
        review = self.state["review"]
        if review and review.get("approval"):
            head = next((h for h in heads if h.get("session") == review["branch"]), {})
            live, approval = head.get("live") or {}, review["approval"]
            if not head.get("can_review") or any(
                key in live and live[key] != approval[key] for key in ("task_seq", "instance")
            ):
                review = None
        self.update(
            current=result["current"],
            nodes=nodes,
            heads=heads,
            review=review,
            issue=shown(result.get("issue") or ""),
            scope_blocked=bool(result.get("scope_blocked")),
        )
        target = self.next_confirmation
        if target:
            head = next((h for h in heads if h.get("session") == target), {})
            if not head or head.get("run_state") in ("completed", "stopped", "failed"):
                self.next_confirmation = None
            if not head.get("can_review"):
                target = None
        if not target and self.review_changed and review and review.get("approval"):
            target = review["branch"]
        self.review_changed = False
        if target and self.visible and "review" not in self.reads and not self.mutation:
            # Keep the gate for an unchanged identity. The next strict stage gets
            # its own card and requires a fresh physical confirmation.
            self.send({"action": "review", "branch": target}, keep_review=True)
        if self.deferred_command:
            source, raw, fields = self.deferred_command
            self.deferred_command = None
            if self.visible and self.app.session_id == source and self.app.view.draft == raw:
                self.run_command(raw, fields)

    def detail(self, request, result):
        action, fields = request.action, request.fields
        if action == "steps" and result.get("node") == fields["checkpoint"]:
            self.update(steps={**result, "grouped": True} if fields.get("grouped") else result)
        elif action == "compare" and all(
            result.get(k) == fields.get(k) for k in ("before", "after", "path")
        ):
            self.update(comparison=result)
        elif action == "review" and result.get("branch") == fields["branch"]:
            approval = result.get("approval")
            if approval is None:
                notice = (
                    "Waiting for the branch confirmation."
                    if self.next_confirmation == fields["branch"]
                    else "This branch has no pending approval."
                )
                self.update(review=result, notice=notice)
            elif (
                isinstance(approval, dict)
                and isinstance(approval.get("display"), dict)
                and isinstance(approval.get("scopes"), list)
                and valid_timeline_fields(
                    {
                        "action": "review",
                        "branch": fields["branch"],
                        "decision": "deny",
                        **{key: approval.get(key) for key in _APPROVAL_ID},
                    },
                    native=True,
                )
            ):
                if self.next_confirmation == fields["branch"]:
                    self.next_confirmation = None
                self.update(review=result, notice="")
            else:
                self.update(notice="Gear Fifth could not read this branch approval.")
        elif action == "step_checkpoint":
            self.step_serial += 1
            self.update(
                step_checkpoint={
                    **fields,
                    **result,
                    "source_session": request.source,
                    "serial": self.step_serial,
                }
            )
