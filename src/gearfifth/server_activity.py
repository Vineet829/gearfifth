"""The ``activity`` and ``control`` methods: a frontend's record of the session and its
control over the running task, beside the events of the conversation."""

from __future__ import annotations

import asyncio
import contextlib
import time
from types import SimpleNamespace

from .activity_feed import ActivityFeed, View, shown
from .activity_history import read_in_background
from .execution.jobs import LOOK_WAIT
from .execution.leftovers import Window
from .model_roles import selected_model
from .panel_controls import QUESTION_OPEN, PanelControls, Result
from .protocol import GearFifthError
from .server import CommandContext, fields, integer, invalid, string

EVERY = 0.25  # seconds between two packets, at least
OLDER = 0.05  # between packets of older rows only
GATHER = 0.03  # an event's companions travel in its packet
SLICE = 0.004  # of the replay, before the loop has its turn
TICK = 1.0  # while a task or a job runs: words that tell time, and a look at the job store
FIRST_LOOK = 0.2  # how long a reply waits for the job store
PAUSED = "The task is paused: press Resume to go on"

_CONTROLS = {
    "hold": ({"task_seq"}, set()),
    "step": ({"task_seq", "hold_seq"}, set()),
    "resume": ({"task_seq"}, {"hold_seq"}),
    "note": ({"task_seq", "text"}, {"about"}),
    "stop_job": ({"job", "call"}, set()),
}


def now_ms() -> int:
    return time.time_ns() // 1_000_000


def job_records(store) -> list[dict]:
    """The folder's background commands. A record that cannot be read hides no other one:
    when it fails the listing, each record is read by itself."""
    try:
        return store.list([])
    except Exception:
        found, window = [], Window(LOOK_WAIT)
        for path in store.root.glob("job-*"):
            with contextlib.suppress(Exception):
                found.append(store.get(path.name, window))
        return found


def _text(params, key, characters):
    value = string(params, key, default="", nonempty=False)
    if len(value) > characters:
        raise invalid(f"{key} must be at most {characters} characters")
    return value


class ServerActivity:
    """One connection's record. It starts with the first ``activity`` request, and starts
    again when another session becomes the foreground. Nothing in it reaches the task: a
    record that fails is dropped, the frontend is told once, and its next request starts
    it again from the journal (no more than once, as the same journal can fail again)."""

    def __init__(self, server):
        self.server = server
        self.runtime = self.feed = self.controls = None
        self.view: View | None = None
        self.views = self.failures = 0
        self.wake = asyncio.Event()
        self.loading = self.pushing = self.looking = None
        self.history_read = self.closed = False
        self.sent_at = self.looked_at = 0.0

    # ------------------------------------------------------------ the record

    def event(self, event: dict) -> None:
        """One event of the foreground session, as its sink receives it."""
        feed = self.feed
        if feed is not None and self.runtime is self.server.runtime:
            try:
                feed.event(event, now_ms())
            except Exception:
                self._failed(feed)
            self.changed()

    def changed(self) -> None:
        if self.view is not None:
            self.wake.set()

    def session_changed(self) -> None:
        """Another session is the foreground: the record is its own from here on."""
        feed = self.feed
        if feed is not None:
            try:
                self._start()
            except Exception:
                self._failed(feed)

    def _start(self) -> None:
        runtime = self.server.runtime
        if self.runtime is not runtime:
            self.failures = 0
        elif self.feed is not None or self.failures > 1:
            return
        self._stop()
        self.runtime, self.feed = runtime, ActivityFeed(runtime.session)
        self.looking, self.looked_at, self.history_read = None, 0.0, False
        if self.view is not None:
            self.view = View(self.view.number)
        self.loading = asyncio.create_task(self._load(runtime, self.feed))

    def _stop(self) -> None:
        for task in (self.loading, self.looking):
            if task is not None and task is not asyncio.current_task():
                task.cancel()

    def _failed(self, feed) -> None:
        if feed is self.feed:
            self.feed = None
            self.failures += 1
            self._stop()
            self.wake.set()

    async def _load(self, runtime, feed) -> None:
        try:
            while not feed.replay(SLICE):
                await asyncio.sleep(0)
            agent, config = runtime.agent, runtime.config
            feed.configure(
                {
                    "workspace": str(agent.workspace),
                    "model": selected_model(config),
                    "mode": agent.mode,
                    "approval": config["approval"],
                    "enforcement": config["enforcement"],
                }
            )
        except Exception:
            self._failed(feed)
        self.changed()

    def _beside(self, feed, work, *values) -> None:
        feed.ready = False
        self.loading = asyncio.create_task(self._work(feed, work, *values))

    async def _work(self, feed, work, *values) -> None:
        """Long work on the record, in a thread: it stands still meanwhile, and what came
        since is fed after it."""
        try:
            await asyncio.to_thread(work, *values)
            while not feed.replay(SLICE):
                await asyncio.sleep(0)
        except Exception:
            self._failed(feed)
        self.changed()

    def _look(self) -> None:
        """Read the job store, in a thread, as a look at it can wait on another Gear Fifth."""
        self.looked_at = time.monotonic()
        if self.looking is None or self.looking.done():
            self.looking = asyncio.create_task(self._read_jobs(self.runtime, self.feed))

    async def _read_jobs(self, runtime, feed) -> None:
        feed.new_job, asked = False, frozenset(feed.launched)
        try:
            rows = await asyncio.to_thread(job_records, runtime.tools.jobs)
            if not feed.ready:
                await asyncio.wait({self.loading})
            if feed is self.feed and feed.jobs(rows, asked):
                self.changed()
        except Exception:
            return  # only this look; the next one reads them again

    def _read_history(self) -> None:
        if self.history_read:
            return
        self.history_read = True
        loop, feed = asyncio.get_running_loop(), self.feed

        def received(rows):
            if feed is not self.feed or self.closed:
                return
            if feed.ready:
                self._beside(feed, feed.history, rows)
            else:
                self.loading.add_done_callback(lambda _: received(rows))

        with contextlib.suppress(RuntimeError):  # no thread to be had: no usual times
            read_in_background(
                self.runtime.home,
                feed.session.id,
                lambda rows: loop.call_soon_threadsafe(received, rows),
            )

    async def request(self, params: dict) -> dict:
        fields(params, {"open", "task"}, {"open"})
        if type(params["open"]) is not bool:
            raise invalid("open must be a boolean")
        task = integer(params, "task", 0, 0, 2**53 - 1) if "task" in params else None
        self._start()
        runtime, feed = self.runtime, self.feed
        self.views += 1
        view = View(self.views, task)
        reply = {"session": runtime.session.id, "view": view.number}
        if not params["open"]:
            self.view = None
            return reply
        await self._settle(runtime, feed)
        if feed is not None and feed is self.feed:
            self._read_history()
            self._look()
            await asyncio.wait({self.looking}, timeout=FIRST_LOOK)
            await self._settle(runtime, feed, snapshot=task is None)
        if feed is None or feed is not self.feed:
            return {**reply, "failed": True}
        if task is not None and task >= len(feed.model.earlier):
            raise invalid("Choose an earlier task of this session")
        try:
            packet = self._packet(view, first=True)
        except Exception:
            self._failed(feed)
            return {**reply, "failed": True}
        if view.number == self.views:
            # Nothing is awaited until this reply is on its way: no packet precedes it.
            self.view, self.sent_at = view, time.monotonic()
            self.wake.set()
            if self.pushing is None or self.pushing.done():
                self.pushing = asyncio.create_task(self._push())
        return packet

    async def _settle(self, runtime, feed, *, snapshot=False) -> None:
        """Wait until the record stands, and for a long task's snapshot when it is due."""
        self._require(runtime)
        while feed is not None and feed is self.feed:
            if feed.ready:
                if not (snapshot and feed.long and feed.due()):
                    return
                snapshot = False
                self._beside(feed, feed.refresh, now_ms(), True)
            await asyncio.wait({self.loading})
            self._require(runtime)

    def _require(self, runtime) -> None:
        if self.server._require_runtime() is not runtime:
            raise GearFifthError("session_closed", "Another session was opened")

    # ------------------------------------------------------------ packets

    def _question_open(self) -> bool:
        # A team subagent's question is open here only.
        return any(not future.done() for _, future in self.server.approvals.values())

    def _facts(self) -> dict:
        task, session = self.feed.model.task, self.feed.session.id
        seq, controls = task.seq if task is not None else 0, self._panel_controls(self.runtime)
        return {
            "holding": controls.hold_requested(seq, session),
            "can_control": controls.can_control_task(seq, session) and not self._question_open(),
        }

    def _packet(self, view, **how) -> dict | None:
        self.feed.context_window(self.runtime.agent._caps().get("context_window"))
        return self.feed.packet(view, self._facts(), now_ms(), **how)

    def _look_at(self) -> float | None:
        """When the job store is read again: at once for a new job, and each second while
        a task or a job runs."""
        looking = self.looking is not None and not self.looking.done()
        if self.feed.new_job and not looking:
            return 0.0
        if not self.looked_at or self.feed.running or self.feed.job_running:
            return self.looked_at + TICK
        return None

    def _due(self) -> float | None:
        """Seconds until something other than an event can change the view; None: never."""
        view, feed = self.view, self.feed
        if view is None or feed is None or not feed.ready:
            return None
        if view.more:
            return 0
        times = [look] if (look := self._look_at()) is not None else []
        if view.task is None:
            if feed.running:
                times.append(max(feed.taken_at + TICK, feed.next_snapshot))
            if feed.dirty:
                times.append(feed.next_snapshot)
        return max(0, min(times) - time.monotonic()) if times else None

    def _older(self) -> bool:
        return self.view is not None and self.feed is not None and self.view.more

    async def _push(self) -> None:
        """Send what changed, at most every EVERY seconds, and older rows between."""
        try:
            while True:
                with contextlib.suppress(TimeoutError):
                    async with asyncio.timeout(self._due()):
                        await self.wake.wait()
                await asyncio.sleep(GATHER)
                while (rest := self.sent_at + EVERY - time.monotonic()) > 0:
                    await asyncio.sleep(min(rest, OLDER) if self._older() else rest)
                    if self._older() and time.monotonic() < self.sent_at + EVERY:
                        await self._send(older=True)
                self.wake.clear()
                await self._send()
        except Exception:
            self.view = None  # the frontend is gone

    async def _send(self, *, older=False) -> None:
        view, feed = self.view, self.feed
        if view is None or feed is not None and not feed.ready:
            return
        try:
            if feed is None:
                self.view = None
                packet = {"session": self.runtime.session.id, "view": view.number, "failed": True}
            elif older:
                packet = feed.older(view)
            else:
                now = time.monotonic()
                self._read_history()
                if (look := self._look_at()) is not None and now >= look:
                    self._look()
                ticked = feed.running and now - feed.taken_at >= TICK
                packet = self._packet(view, refresh=ticked)
                if view.task is None and feed.long and feed.due(ticked):
                    # Its words follow in the next packet.
                    self._beside(feed, feed.refresh, now_ms(), True)
        except Exception:
            self._failed(feed)
            return
        if packet is not None:
            if not older:
                self.sent_at = time.monotonic()
            try:
                await self.server.emit({"activity": packet})
            except GearFifthError as error:
                if error.code != "output_limit":
                    raise
                self._failed(feed)  # too large to send, and the frontend is still there

    # ------------------------------------------------------------ control

    def _panel_controls(self, runtime) -> PanelControls:
        if self.controls is None or self.controls.runtime is not runtime:
            commands = SimpleNamespace(terminal=CommandContext(self.server))
            self.controls = PanelControls(runtime, commands)
        return self.controls

    async def control(self, params: dict) -> dict:
        action = params.get("action") if isinstance(params, dict) else None
        if not isinstance(action, str) or action not in _CONTROLS:
            raise invalid("Unknown control action")
        required, optional = _CONTROLS[action]
        fields(
            params, {"action", "session", *required, *optional}, {"action", "session", *required}
        )
        session = string(params, "session", maximum=128)
        for key in ("task_seq", "hold_seq"):
            if key in params:
                integer(params, key, 0, 1, 2**53 - 1)
        runtime = self.server._require_runtime()
        controls = self._panel_controls(runtime)
        if action == "stop_job":
            job, call = (string(params, key, maximum=256) for key in ("job", "call"))
            result = await controls.stop_job(job, call, session)
            self.looked_at = 0.0  # the job's row says how it ended without a wait
        else:
            about, text = _text(params, "about", 400), _text(params, "text", 4000)
            seq = params["task_seq"]
            if self._question_open():
                result = Result(False, QUESTION_OPEN)
            elif action == "note":
                result = await controls.note_step(seq, session, about, text)
            elif (
                action == "resume"
                and "hold_seq" not in params
                and runtime.agent.holds.held is not None
                and controls.can_control_task(seq, session)
            ):
                # Taking back a hold that was asked for never ends one that was reached.
                result = Result(False, PAUSED)
            else:
                result = controls.control_step(action, seq, session, params.get("hold_seq"))
        self.changed()
        return {"ok": result.ok, "words": shown(result.words)}

    def stop(self) -> None:
        self.closed, self.view, self.feed = True, None, None
        for task in self._tasks():
            task.cancel()

    async def close(self) -> None:
        self.stop()
        await asyncio.gather(*self._tasks(), return_exceptions=True)

    def _tasks(self) -> list[asyncio.Task]:
        tasks = (self.loading, self.pushing, self.looking)
        return [task for task in tasks if task is not None]
