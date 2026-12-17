"""The Activity tab's side of the runtime's record and of its controls. No Qt here.

The runtime keeps the record of the session's tasks and tells it in packets; the page
keeps the rows and draws them. This side asks for the record when a session is ready,
so it begins with the session, follows it only while the tab is shown, drops a packet
of another session or of an earlier request, and sends the tab's controls, whose words
the page shows in place.
"""

from __future__ import annotations

import re

from ..work_panel import ACTIVITY_SECTIONS
from .text import bounded_tail, one_line, shown

_FIELDS = {
    "section": (("page",), ("key",)),
    "rule_option": (("option",), ("key",)),
    "custom_rule": (("condition", "effect"), ("target", "amount", "note_id")),
    "toggle_rule": (("rule",), ()),
    "remove_rule": (("rule",), ()),
    "unwatch": (("rule",), ()),
    "export_task": (("task_seq",), ()),
    "history": ((), ("task",)),
    "hold": (("task_seq",), ()),
    "stop_task": (("task_seq", "confirmed"), ()),
    "step": (("task_seq",), ("hold_seq",)),
    "resume": (("task_seq",), ("hold_seq",)),
    "note": (("task_seq", "about", "text"), ("note_id",)),
    "stop_job": (("job", "call"), ()),
    "output": (("result",), ("next", "preview")),
}
# The runtime's words about a hold, which the app calls a pause.
_PAUSE = {
    "A hold is already active or requested": "The task is already paused or pausing",
    "That hold has already ended": "The task already went on",
    "The task is not waiting at a hold": "The task is not paused",
    "Nothing is held": "The task is not paused",
    "Holds once the running step ends.": "Pauses once the running step ends.",
}
OLD_RUNTIME = "This Gear Fifth runtime cannot show the activity. Update Gear Fifth."
UNREADABLE = "Gear Fifth could not read the activity."
UNREAD_OUTPUT = "The output could not be read."


def _text(value, limit):
    return isinstance(value, str) and bool(value.strip()) and len(value) <= limit


def valid_activity_fields(fields) -> bool:
    """Whether the page may ask for this: only these actions, each with its own fields."""
    if not isinstance(fields, dict) or type(fields.get("action")) is not str:
        return False
    if fields["action"] not in _FIELDS:
        return False
    if fields.get("preview") and fields.get("next"):
        return False
    required, optional = _FIELDS[fields["action"]]
    required = ("action", "session", *required)
    if set(required) - fields.keys() or fields.keys() - {*required, *optional}:
        return False
    for key, value in fields.items():
        if key in ("task_seq", "hold_seq", "result", "note_id"):
            valid = type(value) is int and 0 < value < 2**53
        elif key in ("option", "task"):
            valid = type(value) is int and 0 <= value < 2**53
        elif key == "page":
            valid = value in ACTIVITY_SECTIONS
        elif key == "confirmed":
            valid = value is True
        elif key in ("next", "preview"):
            valid = type(value) is bool
        elif key == "job":
            valid = _text(value, 16) and bool(re.fullmatch(r"job-[A-Za-z0-9_-]{12}", value))
        else:
            valid = _text(value, {"about": 400, "text": 4000}.get(key, 256))
        if not valid:
            return False
    return True


class DesktopActivity:
    def __init__(self, app):
        self.app = app
        self.output: dict = {}  # the saved result that a row shows
        self.reset()

    def reset(self) -> None:
        self._unanswered()
        self.following = False  # what the runtime was last asked to do
        self.asked = None  # that request, until it is answered
        self.section_request = None
        self.number: int | None = None  # its view: packets of another one are dropped
        self.failed = False  # the last request was refused
        self.output = {}

    @property
    def visible(self) -> bool:
        work = self.app.view.work
        return work.open and work.view == "activity"

    def tell(self, **message) -> None:
        self.app.view.emit("activity", message)

    # ------------------------------------------------------------------ the record

    def start(self) -> None:
        """The session is ready: its record begins now, shown or not."""
        self._ask(self.visible)

    def sync(self) -> None:
        """Follow the record while the tab shows it. While it does not, nothing is sent."""
        if self.app.ready and (self.visible != self.following or self.visible and self.failed):
            self._ask(self.visible)

    def _ask(self, follow: bool, task=None) -> None:
        self._unanswered()
        self.section_request = None
        self.following, self.number, self.failed, self.output = follow, None, False, {}
        request = {"open": follow}
        if task is not None:
            request["task"] = task
        identifier = self.app._request("activity", request, purpose="activity")
        self.asked = self.app.pending.get(identifier)
        if self.asked is None:
            self._unread(UNREADABLE)

    def _unread(self, words: str, detail: str = "") -> None:
        self.failed = True
        if self.following:
            self.tell(failed=words, detail=detail)

    def packet(self, data) -> None:
        if (
            isinstance(data, dict)
            and self.number is not None
            and data.get("view") == self.number
            and data.get("session") == self.app.session_id
        ):
            if data.get("reset"):
                self.section_request = None
            self.failed = data.get("failed") is True  # the record stopped
            self.tell(packet=data)

    def _current_section(self, pending) -> bool:
        # A reply or failure for a previous page must not replace the new page.
        if pending is not self.section_request:
            return False
        self.section_request = None
        return self.visible

    def reply(self, pending, result: dict) -> None:
        if pending.method == "control" and pending.command == "section":
            if not self._current_section(pending):
                return
            if result.get("ok"):
                self.tell(section=result)
            else:
                self._said(False, result.get("words") or "", pending.command)
        elif pending.method == "control":
            self._said(
                result.get("ok") is True,
                result.get("words") or "",
                pending.command,
                pending.note_id,
            )
        elif pending is self.asked:
            self.asked = None
            if self.following and result.get("session") == self.app.session_id:
                self.number = result.get("view")
                self.failed = result.get("failed") is True
                self.tell(packet=result, first=True)

    def refused(self, pending, error: dict) -> None:
        message = shown(error.get("message") or "The request failed").strip()
        old = error.get("code") == "method_not_found"
        if pending.method == "control":
            if pending.command == "section" and not self._current_section(pending):
                return
            self._said(False, OLD_RUNTIME if old else message, pending.command, pending.note_id)
        elif pending is self.asked:
            self.asked = None
            self._unread(OLD_RUNTIME if old else UNREADABLE, "" if old else message)

    # ------------------------------------------------------------------ the person's actions

    def submit(self, fields: dict) -> bool:
        app = self.app
        if not valid_activity_fields(fields):
            return False
        action = fields["action"]
        # Match replies to drafts locally. The runtime only needs the note itself.
        note_id = fields.get("note_id")
        if note_id is not None:
            fields = fields.copy()
            del fields["note_id"]
        if fields["session"] != app.session_id or not app.ready or not self.visible:
            if action == "output":
                self._no_output(fields["result"])
            elif note_id is not None and fields["session"] == app.session_id:
                self._said(False, "Gear Fifth could not take the request.", action, note_id)
            return False
        if action == "history":
            self._ask(True, fields.get("task"))
        elif action == "output":
            self._read(fields["result"], fields.get("next", False), fields.get("preview", False))
        else:
            identifier = app._request(
                "control", fields, purpose="activity", command=action, note_id=note_id
            )
            if action == "section":
                self.section_request = app.pending.get(identifier)
            if identifier is None:
                self._said(False, "Gear Fifth could not take the request.", action, note_id)
                return False
        return True

    def _said(self, ok: bool, words: str, action: str, note_id: int | None = None) -> None:
        words = one_line(_PAUSE.get(words, words))
        said = {"ok": ok, "words": words, "action": action}
        if note_id is not None:
            said["note_id"] = note_id
        self.tell(said=said)

    # ------------------------------------------------------------------ a saved result

    def _no_output(self, result: int) -> None:
        self.tell(output={"result": result, "note": UNREAD_OUTPUT})

    def _unanswered(self) -> None:
        """A read that is still out will not be answered: its row says so."""
        if self.output.get("wanted") or self.output.get("asked"):
            self._no_output(self.output["result"])

    def _read(self, result: int, following_page: bool, preview: bool = False) -> None:
        """Inspect a saved result by sequence, even if the conversation has moved on."""
        if following_page and self.output.get("result") == result:
            if self.output["next"] is None:
                return
        else:
            self.output = {"result": result, "text": "", "next": None, "preview": preview}
        self.output["wanted"] = True
        self.read_next()

    def read_next(self) -> None:
        """Ask for the wanted page; the runtime runs one inspection at a time."""
        output = self.output
        if not output.get("wanted") or self.app._holds("inspect", "git_changes"):
            return
        params = {"view": "details", "event_seq": output["result"]}
        if output["next"] is not None:
            params["offset"] = output["next"]
        output["wanted"] = False
        output["asked"] = self.app.pending.get(
            self.app._request("inspect", params, purpose="activity_output")
        )
        if output["asked"] is None:
            self._shown(UNREAD_OUTPUT)

    def output_reply(self, pending, result: dict, failure: str = "") -> None:
        output = self.output
        if output.get("asked") is not pending:
            return
        data = result.get("data") if isinstance(result.get("data"), dict) else {}
        output["asked"] = None
        if output.get("preview"):
            # Opening a failure sends just the excerpt to the page. Full output
            # stays behind the explicit output action and its paging controls.
            record = data.get("record")
            if isinstance(record, dict) and record.get("event_seq") == output["result"]:
                excerpt = data.get("failure_excerpt")
                if isinstance(excerpt, str) and excerpt:
                    self.tell(
                        output={
                            "result": output["result"],
                            "preview": shown(excerpt),
                            "truncated": bool(record.get("capture_truncated")),
                        }
                    )
            return
        if failure:
            # Keep the text and the offset so the same page can be requested again.
            self._shown(failure)
            return
        output["text"] = bounded_tail(output["text"] + shown(data.get("text") or ""))
        output["next"] = data.get("next_offset") if type(data.get("next_offset")) is int else None
        self._shown("")

    def _shown(self, note: str) -> None:
        output = self.output
        self.tell(
            output={
                "result": output["result"],
                "text": output["text"],
                "more": output["next"] is not None,
                "note": note,
            }
        )
