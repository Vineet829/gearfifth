"""Work views beside Activity and Timelines. Share the desktop's data and the runtime's readers."""

from __future__ import annotations

import asyncio
import re
from collections import Counter
from dataclasses import replace
from unicodedata import normalize

from .app.jobs import POLL_SECONDS, STREAMS, apply_output, initial_stream, job_output_data
from .app.view_model import Work, job_rows
from .app.webstate import change_letter, diff_note
from .app.work import git_moves, plan_rows, session_files, unavailable_diff, working_tree
from .inspection import read_in_worker
from .presentation import commands_note
from .protocol import GearFifthError
from .providers.common import redact_records
from .terminal_style import clock, wrap_fragments
from .work_panel import WORK_DESTINATIONS

PAGES = frozenset(WORK_DESTINATIONS) - {"activity", "timelines"}


class TerminalWork:
    """One session's work. An old request can never select a tab or replace a newer result."""

    def __init__(self, panel, controls):
        self.panel, self.controls = panel, controls
        self.data = Work()
        self.lock = asyncio.Lock()
        self.pending = None
        self.next_poll = 0
        self.confirm = None
        self.stopping = {}  # confirmed requests, independent of the currently displayed read
        self.pixels = False
        self.shared_edits = {}
        self.reveal_path = self.missing_path = None

    def changed(self):
        panel = self.panel
        if panel.view.work is self:
            panel._drawn_key = None
            panel.app.invalidate()

    def task_finished(self):
        self.next_poll = 0
        self.changed()

    def enter(self, page):
        self.confirm = self.pending = None
        self.reveal_path = self.missing_path = None
        self.data.job_output = {}
        self.data.failed = ""
        self.data.loading = False
        if page in PAGES:
            self.data.view = page
            self.request()

    def poll(self):
        # A failed read waits for an explicit refresh or a new task/job event.
        if self.pending or (
            self.next_poll and (self.data.failed or self.panel.clock() < self.next_poll)
        ):
            return
        if (
            self.panel.view.page == "jobs"
            and (self.next_poll == 0 or any(row.running for row in self.data.job_rows or []))
        ) or (
            self.panel.view.page in ("plan", "changes")
            and (self.next_poll == 0 or self.controls.runtime.task_running())
        ):
            self.request()

    def request(self, action="read", *args):
        page = self.panel.view.page
        if page not in PAGES or self.panel.view.work is not self:
            return
        if action in ("stream", "more"):
            identifier, stream = args
            if (
                page != "jobs"
                or self.panel.view.opened != "job:" + identifier
                or stream not in STREAMS
                or not any(j.id == identifier and j.has_output for j in self.data.job_rows or [])
            ):
                return
            # Invalidate the previous stream's paging controls synchronously.
            # A click from the last frame can arrive before the worker starts.
            if action == "stream":
                self.data.job_output = {"id": identifier, "stream": stream, "loading": True}
            else:
                output = self.data.job_output
                if (output.get("id"), output.get("stream")) != (identifier, stream) or output.get(
                    "next"
                ) is None:
                    return
        # A task or job can finish while this request is awaiting a worker.
        # Consume the refresh here so a later invalidation remains due.
        if action == "read":
            self.next_poll = self.panel.clock() + POLL_SECONDS
        elif self.pending:
            # A detail request superseding a list read still owes the list a refresh.
            self.next_poll = 0
        self.data.loading = True
        self.data.failed = ""
        self.pending = asyncio.create_task(self._load(page, action, args))
        if action == "stop":
            self.stopping[args[0]] = self.pending
        self.changed()

    async def _load(self, page, action, args):
        panel = self.panel

        def current():
            return (
                panel.view.work is self
                and self.pending is asyncio.current_task()
                and panel.view.page == page
            )

        try:
            # Only reads supersede each other. A confirmed stop goes directly to
            # the original job store without waiting behind a slow output read.
            if action == "stop":
                if panel.view.work is not self:
                    return
                stop_error = await self._stop_job(args[0])
            async with self.lock:
                if action == "stop" and panel.view.work is self:
                    if stop_error:
                        self.data.job_stops[args[0]] = stop_error
                    else:
                        self.data.job_stops.pop(args[0], None)
                if not current():
                    return
                data = replace(self.data, job_output=dict(self.data.job_output))
                await self.read(data, page, action, *args)
                if current():
                    if page == "changes":
                        self._refresh_selection(data)
                    self.data = data
                    if (
                        page == "jobs"
                        and panel.view.opened
                        and not any(
                            panel.view.opened == "job:" + row.id for row in data.job_rows or []
                        )
                    ):
                        panel.view.opened = None
                    if (
                        page == "jobs"
                        and self.confirm
                        and not any(
                            row.id == self.confirm and row.running and not row.stopping
                            for row in data.job_rows or []
                        )
                    ):
                        # The job finished while its stop confirmation was open.
                        self.confirm = None
                        panel.view.chosen = panel.view.opened
        except Exception as exc:
            if current():
                self.data.failed = str(exc) or "Could not load this view"
        finally:
            if action == "stop":
                self.stopping.pop(args[0], None)
                if not current() and panel.view.work is self:
                    self.next_poll = 0
                    self.changed()
            if current():
                self.pending = None
                self.data.loading = False
                self.changed()

    def _refresh_selection(self, data):
        """Keep an open diff attached to its source when identical rows merge or split."""
        view = self.panel.view
        shared = _shared_edits(data.changes, data.git.files)
        present = {"file:" + f.key for f in [*data.changes, *data.git.files]}
        moves = {
            "file:" + old: "file:" + new for old, new in git_moves(self.data.git, data.git).items()
        }
        for item in data.changes:
            session = "file:" + item.key
            if item.path in shared:
                moves[session] = shared[item.path]
            elif (old := self.shared_edits.get(item.path)) and old not in present:
                moves.setdefault(old, session)

        def updated(chosen, opened, *place):
            if opened in moves and (chosen or "").startswith(opened + "/diff:"):
                chosen = moves[opened] + chosen[len(opened) :]
            else:
                chosen = moves.get(chosen, chosen)
            opened = moves.get(opened, opened)
            return chosen, opened if opened in present else None, *place

        view.restore_position(updated(*view.position()))
        if view.before_search is not None:
            view.before_search = updated(*view.before_search)
        # A step points at a session file, never an arbitrary staged or unstaged copy.
        path, self.reveal_path = self.reveal_path, None
        if path and not (view.opened or view.search_editing or view.search_query):
            matches = [item for item in data.changes if item.source_path == path]
            if len(matches) == 1:
                key = shared.get(matches[0].path, "file:" + matches[0].key)
                view.restore_position((key, key, 0, False, None))
            else:
                self.missing_path = path
        elif self.missing_path and any(f.source_path == self.missing_path for f in data.changes):
            self.missing_path = None
        self.shared_edits = shared

    async def read(self, data, page, action, *args):
        runtime = self.controls.runtime
        if page == "plan":
            plan = (await runtime.inspect_async("plan"))["data"]
            data.plan = plan_rows(plan.get("steps"))
            data.plan_notice = plan.get("notice") or ""
        elif page == "changes":
            if action == "file":
                await self.read_diff(data, args[0])
                return
            changes = (await runtime.inspect_async("changes"))["data"]
            data.changes = session_files(changes)
            data.commands = changes.get("commands", 0)
            try:
                data.git = working_tree(await runtime.git_changes())
            except Exception:
                data.git = replace(
                    unavailable_diff(data.git), failed="Could not read the working tree."
                )
                return
            # Large lists omit some diffs. Re-read the open file from the same
            # refresh instead of leaving a permanent "Reading this diff…" line.
            opened = self.panel.view.opened
            if self.panel.view.before_search is not None:
                opened = self.panel.view.before_search[1]
            if opened and opened.startswith("file:git:"):
                key = opened.removeprefix("file:")
                opened = "file:" + git_moves(self.data.git, data.git).get(key, key)
            for item in data.git.files:
                if item.omitted and "file:" + item.key == opened:
                    await self.read_diff(data, item.source_path)
                    break
        elif page == "jobs":
            await self.read_jobs(runtime.tools.jobs, data, action, *args)

    async def read_diff(self, data, path):
        try:
            result = await self.controls.runtime.git_changes(path)
        except (GearFifthError, OSError):
            data.git = unavailable_diff(data.git, path)
            return
        data.git = working_tree(result, data.git, path)

    async def _stop_job(self, identifier):
        try:
            await asyncio.to_thread(self.controls.runtime.tools.jobs.stop, identifier)
        except (GearFifthError, OSError) as exc:
            return str(exc) or "Could not stop this command."
        return ""

    async def read_jobs(self, store, data, action, *args):
        from .server_jobs import job_output, listed_jobs

        if action not in ("stream", "more"):
            try:
                listing = redact_records(await read_in_worker(lambda: listed_jobs(store)))
            except (GearFifthError, OSError):
                if data.job_rows is None:
                    raise
                data.message = "Refresh failed. Showing the last job list."
                return
            data.message = ""
            data.job_rows = job_rows(listing["jobs"])
            data.job_stops = {
                row.id: data.job_stops[row.id]
                for row in data.job_rows
                if row.running and not row.stopping and row.id in data.job_stops
            }
            data.jobs_truncated, data.jobs_unreadable = listing["truncated"], listing["unreadable"]
        # A job can be opened before the supervisor has created its log.
        # Start following output as soon as the same open row obtains one.
        if not data.job_output:
            opened = self.panel.view.opened
            job = next((row for row in data.job_rows or [] if "job:" + row.id == opened), None)
            if not job or not job.has_output:
                return
            data.job_output = {"id": job.id, "stream": initial_stream(job)}
        output = data.job_output
        identifier, stream = output["id"], output["stream"]
        if not any(job.id == identifier for job in data.job_rows or []):
            data.job_output = {}
            return
        if action == "more":
            offset = output.get("next")
            if offset is None:
                return
        elif output.get("closed"):
            return
        else:
            offset = output["parts"][-1][0] if output.get("parts") else 0
        try:
            reply = await read_in_worker(lambda: job_output(store, identifier, stream, offset))
        except (GearFifthError, OSError):
            # A missing recording should never hide the other jobs or the stop action.
            apply_output(output, offset, {}, "Recorded output is unavailable.")
        else:
            apply_output(output, offset, redact_records(reply))

    def act(self, action, *args):
        view = self.panel.view
        if action == "jump" and view.page == "changes":
            group, direction = args
            rows = self.panel._navigation_rows()
            if direction < 0:
                rows = reversed(rows)
            current = (view.opened or view.chosen) if group == "file" else view.chosen
            # Start at the cursor, even on a wrapped line between two hunks.
            first = target = None
            passed = False
            for row in rows:
                if row.kind == group:
                    first = first or row.key
                    if passed:
                        target = row.key
                        break
                if row.key == current:
                    passed = True
            if first is None:
                return
            view.chosen = target or first
            if group == "file" and view.opened != view.chosen:
                self.act("fold", view.chosen)
        elif action == "fold":
            key = args[0]
            view.chosen = key
            view.opened = None if view.opened == key else key
            self.confirm = None
            if view.page == "changes" and view.opened:
                file = next((f for f in self.data.git.files if "file:" + f.key == key), None)
                if file and file.omitted:
                    self.request("file", file.source_path)
            if view.page == "jobs":
                self.data.job_output = {}
                if self.pending:
                    self.next_poll = 0
                self.pending, self.data.loading = None, False
                job = next(
                    (j for j in self.data.job_rows or [] if "job:" + j.id == view.opened), None
                )
                if job and job.has_output:
                    self.request("stream", job.id, initial_stream(job))
        elif action in ("review", "stop", "keep"):
            job = next((j for j in self.data.job_rows or [] if j.id == args[0]), None)
            previous, self.confirm = self.confirm, None
            if (
                job
                and job.running
                and not job.stopping
                and job.id not in self.stopping
                and view.opened == "job:" + job.id
            ):
                if action == "review":
                    self.confirm = job.id
                    view.chosen = "keep:" + job.id
                elif action == "stop" and previous == job.id:
                    self.request("stop", job.id)
        else:
            self.request(action, *args)
        self.changed()


def _diff_lines(diff):
    """Keep patch contents verbatim, apart from the redundant single-file preamble."""
    lines = diff.removesuffix("\n").split("\n") if diff else []
    start = next((i for i, line in enumerate(lines) if line.startswith("@@ ")), None)
    if (
        start is not None
        and start >= 2
        and lines[start - 2].startswith("--- ")
        and lines[start - 1].startswith("+++ ")
        and all(line.startswith(("diff --git ", "index ")) for line in lines[: start - 2])
    ):
        return lines[start:]
    return lines


def _shared_edits(changes, files):
    """Only merge complete, identical patches. Keep both sides of a partially staged file."""
    counts = Counter(item.path for item in files)
    git = {item.path: item for item in files if counts[item.path] == 1}
    shared = {}
    for item in changes:
        other = git.get(item.path)
        if (
            other
            and other.kind == "text"
            and other.letter in ("A", "M", "D")
            and other.letter == change_letter(item)
            and item.diff
            and other.diff
            and not (
                item.truncated or other.truncated or item.message or other.message or other.omitted
            )
        ):
            lines = _diff_lines(item.diff)
            if lines and lines[0].startswith("@@ ") and lines == _diff_lines(other.diff):
                shared[item.path] = "file:" + other.key
    return shared


def _matches_path(path, terms):
    folded = normalize("NFC", path).casefold()
    return all(term in folded for term in terms)


def work_rows(p):
    """Each expanded text line participates in keyboard scrolling, including long diffs."""
    from .terminal_panel import ACCENT, DIM, FAILED, PASSED, RULE, _path_caption

    view, work = p.view, p.view.work
    data = work.data
    rows = []

    def action(label, key, command, verb="open", style="", right=()):
        choice = p.choice(
            key, ("work", *command), verb, "file" if key.startswith("file:") else "row"
        )
        row = p.row([(style, p.say(label))], right, choice=choice, lead=True)
        rows.append(row)
        return "".join(text for _, text in row.parts)

    def detail(text, key, style=DIM, *, hunk=False, number="", line_id=None):
        for line in str(text).splitlines():
            parts = wrap_fragments(
                [(style, p.say(line, preserve=True))],
                max(1, p.inner - 2 - len(number)),
                hang=0,
                min_width=1,
            ) or [[]]
            for offset, part in enumerate(parts):
                # Rewrapping a previous line must not move the selected hunk.
                ident = (
                    f"{key}/{len(rows)}" if line_id is None else f"{key}/diff:{line_id}:{offset}"
                )
                choice = p.choice(
                    ident,
                    ("work", "fold", key),
                    "fold",
                    "hunk" if hunk else "detail",
                )
                hunk = False
                rows.append(p.row([(DIM, number), *part], choice=choice, lead=True, chevron=False))
                number = " " * len(number)

    def note(text):
        for part in wrap_fragments([(DIM, p.say(text))], p.inner, hang=0, min_width=1):
            rows.append(p.row(part))

    def meter(value, total):
        n = max(0, min(p.inner, round(p.inner * value / max(1, total))))
        done, rest = ("▄", "▄") if work.pixels and not p.plain else (p.m["heavy"], p.m["thin"])
        rows.append(p.row([(ACCENT, done * n), (RULE, rest * (p.inner - n))]))

    if data.failed:
        note(data.failed)
        action("Try again", "retry", ("read",), "retry")
        return rows
    if view.page == "plan":
        items = data.plan
        done = sum(item["status"] == "done" for item in items)
        if items:
            meter(done, len(items))
        elif not data.loading:
            note("No plan yet")
        for i, item in enumerate(items):
            key = "plan:" + str(i)
            style, mark = {"done": (PASSED, "passed"), "in_progress": (ACCENT, "active")}.get(
                item["status"], (DIM, "watch")
            )
            visible = action(
                p.m[mark] + " " + item["text"],
                key,
                ("fold", key),
                "fold" if view.opened == key else "details",
                style,
            )
            if view.opened == key:
                if p.say(item["text"]) not in visible:
                    detail(item["text"], key, "")
                detail(
                    " · ".join(filter(None, [item["status"].replace("_", " "), item["owner"]])), key
                )
        if items and data.plan_notice:
            note(data.plan_notice)
    elif view.page == "changes":
        tree = data.git
        if work.missing_path:
            note(f"No unique session change for {work.missing_path}.")
        query = normalize("NFC", view.search_query).casefold().split()
        shared = work.shared_edits
        # Keep the Git key stable even when its lazy-loaded patch matches the session.
        groups = [("This session", [f for f in data.changes if f.path not in shared])]
        if tree.repository:
            groups.extend(
                (label, [f for f in tree.files if f.area == area])
                for label, area in (("Staged", "staged"), ("Not staged", "unstaged"))
            )
        branch = tree.branch or tree.commit or ""
        for label, files in groups:
            if query:
                files = [item for item in files if _matches_path(item.path, query)]
            if not files:
                continue
            if rows:
                rows.append(p.blank())
            if label != "This session" and branch is not None:
                rows.append(p.heading("Working tree", p.say(branch)))
                if tree.failed:
                    note(tree.failed + " Showing the last successful read.")
                branch = None
            added = sum(f.added for f in files)
            removed = sum(f.removed for f in files)
            right = []
            if work.pixels and not p.plain and p.inner >= 30 and added + removed:
                green = max(
                    int(added > 0), min(6 - int(removed > 0), round(6 * added / (added + removed)))
                )
                right = [(PASSED, "▄" * green), (FAILED, "▄" * (6 - green)), ("", "  ")]
            rows.append(p.row([(ACCENT, label)], [*right, (DIM, str(len(files)))]))
            for item in files:
                key = "file:" + item.key
                path = p.say(item.path)
                counts = [(PASSED, f"+{item.added}"), (FAILED, f" -{item.removed}")]
                if item.kind and item.kind != "text":
                    counts = [(DIM, item.kind.capitalize())]
                elif not (item.added or item.removed):
                    counts = []
                if item.path in shared:
                    counts.insert(0, (DIM, "Session " if counts else "Session"))
                room = max(1, p.inner - 5 - sum(len(s) for _, s in counts))
                letter = item.letter or change_letter(item)
                visible = action(
                    _path_caption(letter + " " + path, path, room),
                    key,
                    ("fold", key),
                    "fold" if view.opened == key else "diff",
                    right=counts,
                )
                if view.opened != key:
                    continue
                if path not in visible:
                    detail(item.path, key, line_id="path")
                old = new = None
                for line_id, line in enumerate(_diff_lines(item.diff)):
                    hunk = re.match(r"@@ -(\d{1,12})(?:,\d+)? \+(\d{1,12})(?:,\d+)? @@", line)
                    number = ""
                    style = DIM
                    if hunk:
                        old, new = map(int, hunk.groups())
                        style = ACCENT
                    elif line.startswith(("+", "-", " ")):
                        style = {"+": PASSED, "-": FAILED, " ": ""}[line[0]]
                        if old is not None:
                            if p.inner >= 28:
                                number = f"{old if line[0] == '-' else new:>4} "
                            old += line[0] != "+"
                            new += line[0] != "-"
                    detail(line or " ", key, style, hunk=bool(hunk), number=number, line_id=line_id)
                detail(diff_note(item), key, line_id="note")
        if not rows and not data.loading and not tree.failed:
            note("No matching files" if query else "No changes")
        if data.commands and not query:
            note(commands_note(data.commands, git=tree.repository))
        if tree.failed and branch is not None:
            note(tree.failed)
        if tree.truncated and tree.total > len(tree.files):
            note(f"Showing {len(tree.files)} of {tree.total} Git files")
    elif view.page == "jobs":
        jobs = data.job_rows or []
        if data.message:
            note(data.message)
        if not jobs and not data.loading:
            note("No background commands")
        for job in sorted(
            jobs,
            key=lambda j: (
                not j.running,
                (j.started_ms or 0) if j.running else -(j.ended_ms or j.started_ms or 0),
            ),
        ):
            key = "job:" + job.id
            stopping = job.stopping or job.id in work.stopping
            state = "Stopping" if stopping else job.state.replace("_", " ").capitalize()
            style = DIM
            if job.running:
                style = ACCENT
                if job.started_ms:
                    state += " " + clock(max(0, p.now - job.started_ms))
            elif job.state == "cancelled":
                state = "Stopped"
            elif job.state == "unknown" or job.state == "exited" and job.exit_code is None:
                state = "Outcome unknown"
            elif job.state == "exited" and job.exit_code == 0:
                style, state = PASSED, "Finished"
            elif job.exit_code or job.state in ("failed", "timed_out"):
                style = FAILED
                if job.exit_code:
                    state = f"Exit {job.exit_code}"
            visible = action(
                job.command,
                key,
                ("fold", key),
                "fold" if view.opened == key else "details",
                right=[(style, state)],
            )
            if view.opened != key:
                continue
            if p.say(job.text, preserve=True) not in visible:
                detail(job.text, key, "")
            detail(job.error, key, FAILED)
            if job.id in data.job_stops:
                detail(data.job_stops[job.id], key, FAILED)
            if job.running and not stopping:
                if work.confirm == job.id:
                    action("Keep running", "keep:" + job.id, ("keep", job.id), "keep")
                    action("Confirm stop", "confirm:" + job.id, ("stop", job.id), "stop", FAILED)
                else:
                    action("Stop command", "stop:" + job.id, ("review", job.id), "review")
            if job.has_output:
                out = job_output_data(data.job_output)
                for stream, caption in (
                    ("stdout", "Standard output"),
                    ("stderr", "Standard error"),
                ):
                    action(
                        caption,
                        stream + job.id,
                        ("stream", job.id, stream),
                        "read",
                        ACCENT if stream == out.get("stream") else "",
                    )
                if out.get("id") == job.id:
                    if not out["loading"] and (out["text"] or not out["note"]):
                        detail(out["text"] or "No output yet", key, "")
                    detail(out["note"], key)
                    if out["more"]:
                        action(
                            "Show more", "more:" + job.id, ("more", job.id, out["stream"]), "more"
                        )
        if data.jobs_truncated or data.jobs_unreadable:
            note("Some older or unreadable commands were left out.")
    if not data.loading:
        rows.append(p.blank())
        action("Refresh", "refresh", ("read",), "refresh", ACCENT)
    return rows
