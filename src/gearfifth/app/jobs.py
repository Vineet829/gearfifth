"""Background commands for the folder, read with the runtime's ``jobs`` method.

They are read while a task runs too, and only while the list is open in a window that can
be seen: after what can start, end or change one, and every two seconds while one runs (ten
once it has run for five minutes). One reading is in flight at a time. None of it touches
the message box.
"""

from __future__ import annotations

import time

from .text import shown
from .view_model import JobRow, job_rows

POLL_SECONDS = 2.0
# Once every command that runs has run for five minutes.
SLOW_POLL_SECONDS = 10.0
SETTLED_MS = 5 * 60 * 1000
# What the panel keeps of one command's output; past it, a typed /jobs reads on.
OUTPUT_CHARACTERS = 256 * 1024
JOB_TOOLS = {"background", "jobs", "job_stop"}
STREAMS = {"stdout", "stderr"}


def initial_stream(job: JobRow) -> str:
    """Open the error stream first for a failed command in either client."""
    failed = job.state in ("failed", "timed_out") or (job.state == "exited" and job.exit_code)
    return "stderr" if failed else "stdout"


def job_output_data(output: dict) -> dict:
    """The opened row's output for the page: the parts read of one stream, as one text."""
    if not output:
        return {}
    parts = output.get("parts") or []
    return {
        "id": output["id"],
        "stream": output["stream"],
        "loading": bool(output.get("loading")),
        "text": "".join(text for _, text in parts) if parts else None,
        "more": output.get("next") is not None,
        "note": output.get("note", ""),
    }


def apply_output(output: dict, offset: int, result: dict, words: str = "") -> None:
    """Validate a stream page and merge it into the opened job in either panel."""
    output["loading"], output["note"] = False, ""
    job, page = result.get("job"), result.get("output")
    if (
        words
        or not isinstance(job, dict)
        or not isinstance(page, dict)
        or job.get("id") != output["id"]
        or job.get("log_id") != page.get("id")
        or page.get("stream") != output["stream"]
        or not isinstance(page.get("text"), str)
    ):
        output["note"] = words or "Recorded output is unavailable."
    else:
        # A part read again, as its command runs, only grows.
        parts = [part for part in output.get("parts") or [] if part[0] < offset]
        parts.append((offset, shown(page["text"])))
        following = page.get("next_offset")
        output["parts"] = parts
        output["next"] = following if type(following) is int else None
        # A part that another one follows cannot change: it is not read again.
        output["closed"] = output["next"] is not None
        running = job.get("state") in {"starting", "running"}
        if page.get("stored_bytes") != page.get("observed_bytes") or (
            page.get("capture_complete") is False and not running
        ):
            output["note"] = "The runtime captured only part of this stream."
        if output["next"] is not None and (
            sum(len(text) for _, text in parts) >= OUTPUT_CHARACTERS
        ):
            output["note"] = (
                f"Continue with /jobs {output['id']} {output['stream']} {output['next']}"
            )
            output["next"] = None


class DesktopJobs:
    def __init__(self, app):
        self.app = app
        self.timer = None
        self.reading: tuple | None = None  # the reading in flight: the output and its offset
        self.due = False  # the list is to be read
        self.missed = False  # something changed while the window was hidden
        self.outdated = False  # the list in flight was asked for before a stop's reply
        self.window_shown = lambda: True  # the window's own answer (webapp)

    @property
    def work(self):
        return self.app.view.work

    @property
    def visible(self) -> bool:
        return self.work.open and self.work.view == "jobs"

    def reset(self) -> None:
        """The connection or the session is gone, and what was asked of it with it. The
        rows stay as they were last read: background commands outlive the runtime."""
        self.reading, self.due, self.outdated, self.missed = None, False, False, False
        if self.timer is not None:
            self.timer.cancel()
            self.timer = None
        output = dict(self.work.job_output)
        if output.get("loading"):
            output.update(due=None, loading=False, note="Not connected.")
        fields = {"job_output": output, "job_stops": {}}
        if self.visible:
            fields.update(loading=False, message="Not connected.")
        if any(getattr(self.work, name) != value for name, value in fields.items()):
            self.app.view.set_work(**fields)

    def row(self, identifier: str) -> JobRow | None:
        return next((row for row in self.work.job_rows or [] if row.id == identifier), None)

    # ------------------------------------------------------------------ the list

    def read(self) -> None:
        """Read the list, now or after the reading in flight. Nothing is asked for while
        the window is hidden: then it is read once the window is shown again."""
        self.missed = not self.window_shown()
        if self.missed:
            self._later()
            return
        self.due = True
        if self.visible and self.work.job_rows is None and self.app.ready:
            self.app.view.set_work(loading=True, message="", failed="", failed_detail="")
        self._next()

    def event(self, name: str, kind: dict) -> None:
        """An event of the session that can have started, ended or changed a command."""
        if not self.visible:
            return
        result = kind.get("result") if isinstance(kind.get("result"), dict) else {}
        step = self.app.steps.get(str(result.get("call_id") or ""))
        if name == "turn_ended" or (
            name == "tool_finished" and step is not None and step.tool in JOB_TOOLS
        ):
            self.read()

    def shown_again(self) -> None:
        """The window may be shown again."""
        if self.missed:
            self.read()

    def _next(self) -> None:
        """Send what waits, one reading at a time: the output asked for, then the list."""
        if self.reading is not None or not self.app.ready or self.app.closing:
            return
        output = self.work.job_output
        offset = output.get("due") if self.visible else None
        if offset is not None:
            output["due"] = None
            self.reading = (output, offset)
            params = {"action": "output", "id": output["id"], "stream": output["stream"]}
            params["offset"] = offset
        elif self.due:
            self.due = False
            self.reading = ()
            params = {"action": "list"}
        else:
            return
        if self.app._request("jobs", params, purpose="jobs") is None:
            self.reading = None
            if offset is not None:
                output.update(loading=False, note="Not connected.")
                self.app.view.set_work(job_output=output)
            else:
                self._list({}, "Could not send the request to the runtime.")
            self._later()

    def _later(self) -> None:
        """Look again in a moment, while the list is open and a command runs."""
        if self.timer is not None or not self.visible:
            return
        now = time.time() * 1000
        started = [
            row.started_ms or row.created_ms or now
            for row in self.work.job_rows or []
            if row.running
        ]
        if started or self.missed:
            young = self.missed or now - max(started) < SETTLED_MS
            self.timer = self.app.schedule(POLL_SECONDS if young else SLOW_POLL_SECONDS, self._tick)

    def _tick(self) -> None:
        self.timer = None
        # A stop or an event-driven refresh may have settled the last running row.
        if self.visible and (self.missed or any(row.running for row in self.work.job_rows or [])):
            self.read()

    def reply(self, pending, result: dict, error: dict | None = None) -> None:
        words = shown(error.get("message") or "The request failed").strip() if error else ""
        if pending.purpose == "job_stop":
            self._stopped(pending.command, result, words)
            return
        reading, self.reading = self.reading, None
        if reading:
            self._output(*reading, result, words)
        elif self.outdated:
            self.outdated, self.due = False, True
        else:
            self._list(result, words)
        self._next()
        self._later()

    def _list(self, result: dict, words: str) -> None:
        failed = "Gear Fifth could not read the background commands."
        if not words:
            self._show(job_rows(result.get("jobs")), result)
        elif not self.visible:
            pass  # The command list is no longer visible.
        elif self.work.job_rows is None:
            self.app.view.set_work(loading=False, message="", failed=failed, failed_detail=words)
        else:
            # What was read stays; the next reading tries again.
            self.app.view.set_work(loading=False, message=failed)

    def _show(self, rows: list[JobRow], result: dict) -> None:
        work = self.work
        before = {row.id: row for row in work.job_rows or []}
        output = work.job_output
        row = next((row for row in rows if row.id == output.get("id")), None)
        if row is None:
            output = {}
        elif row.has_output and not output["stream"]:
            # It was opened before it had a log.
            output = self._opened(row.id, initial_stream(row))
        elif (
            output["stream"]
            and (output.pop("final_read", False) or row.running or before.get(row.id) != row)
            and not (output.get("loading") or output.get("closed"))
        ):
            # All of it was read: what it printed since comes after its last part.
            output["due"] = output["parts"][-1][0] if output.get("parts") else 0
        running = {row.id for row in rows if row.running}
        fields = {
            "job_rows": rows,
            "jobs_truncated": result.get("truncated") is True,
            "jobs_unreadable": result["unreadable"] if type(result.get("unreadable")) is int else 0,
            "job_output": output,
            "job_stops": {key: why for key, why in work.job_stops.items() if key in running},
        }
        if self.visible:
            fields.update(loading=False, message="", failed="", failed_detail="")
        if any(getattr(work, name) != value for name, value in fields.items()):
            self.app.view.set_work(**fields)

    # ------------------------------------------------------------------ one command

    @staticmethod
    def _opened(identifier: str, stream: str) -> dict:
        return {"id": identifier, "stream": stream, "due": 0, "loading": True}

    def open(self, identifier: str, stream: str, *, more: bool = False) -> None:
        """Open a row on one of its streams, read its next part, or close it (no stream)."""
        row = self.row(identifier)
        if not self.visible or row is None or stream not in {"", *STREAMS}:
            return
        output = self.work.job_output
        if more:
            if (
                (output.get("id"), output.get("stream")) != (identifier, stream)
                or output.get("next") is None
                or output.get("loading")
            ):
                return
            output.update(due=output["next"], loading=True, note="")
        elif not stream:
            output = {}
        elif not row.has_output:
            output = {"id": identifier, "stream": ""}
        else:
            output = self._opened(identifier, stream)
        if output.get("loading") and not self.app.ready:
            output.update(due=None, loading=False, note="Not connected.")
        self.app.view.set_work(job_output=output)
        self._next()

    def _output(self, output: dict, offset: int, result: dict, words: str) -> None:
        if self.work.job_output is not output:
            return  # another row or stream was opened meanwhile
        before = job_output_data(output)
        apply_output(output, offset, result, words)
        if job_output_data(output) != before:
            self.app.view.set_work(job_output=output)

    def stop(self, identifier: str) -> None:
        """Stop a running command, as /jobs stop does."""
        row = self.row(identifier)
        if row is None or not row.running or row.stopping:
            return
        if self.work.job_stops.get(identifier) == "":
            return  # asked already
        params = {"action": "stop", "id": identifier}
        sent = self.app._request("jobs", params, purpose="job_stop", command=identifier)
        why = "" if sent is not None else "Not connected."
        self.app.view.set_work(job_stops={**self.work.job_stops, identifier: why})

    def _stopped(self, identifier: str, result: dict, words: str) -> None:
        stops = {key: why for key, why in self.work.job_stops.items() if key != identifier}
        if words:
            stops[identifier] = words
        told = {row.id: row for row in job_rows([result.get("job")])}
        rows = [told.get(row.id, row) for row in self.work.job_rows or []]
        self.outdated = self.reading == ()
        output = self.work.job_output
        if output.get("id") == identifier and identifier in told and not told[identifier].running:
            # The next list can match this stop reply exactly, even though the
            # last output read started before the command wrote its final lines.
            output["final_read"] = True
        self.app.view.set_work(job_rows=rows, job_stops=stops)
        if self.visible:
            self.read()
