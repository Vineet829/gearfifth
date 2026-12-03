"""A stand-in for the Gear Fifth runtime that replays recorded protocol conversations.

``ReplayClient`` has the parts of ``BackendClient`` the app uses: ``request``,
``close``, ``process`` and the error output tail. Each request is matched to the
first unused recorded step with the same method (and, for text requests, the same
text) and answered with that step's recorded packets; ``"$self"`` and
``"$METHOD"`` in a reply become this client's request numbers. A request the
recording does not hold is noted in ``unexpected`` and answered with an error, so
a test sees it. The recordings come from ``app_record.py``, which runs the real
``gearfifth.server`` against a scripted model on loopback.

``Loop`` stands in for the window's thread: ``post`` queues a callable and
``run`` drains the queue; ``schedule`` keeps timers on a clock the test moves.
"""

from __future__ import annotations

import copy
import json
from pathlib import Path

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "app"
PROJECT = "/work/project"
READINGS = {"plan", "changes"}
OWN_READINGS = {"git_changes", "activity"}


def recording(name: str) -> list[dict]:
    return json.loads((FIXTURES / f"{name}.json").read_text())


class FakeProcess:
    def __init__(self):
        self.returncode = None
        self.pid = 0

    def poll(self):
        return self.returncode


class ReplayClient:
    def __init__(self, receive, steps, *, silent=False):
        self.receive = receive
        # A silent runtime never answers what the recording does not hold, as a
        # runtime that hangs.
        self.silent = silent
        self.steps = [dict(step, used=False) for step in copy.deepcopy(steps)]
        self.requests: list[tuple[int, str, dict]] = []
        self.unexpected: list[tuple[str, dict]] = []
        self.closed = False
        self.process = FakeProcess()
        self._stderr = bytearray()
        self._ids: dict[str, int] = {}
        self._next = 0
        self._last_status: dict | None = None

    def surprises(self) -> list[tuple[str, dict]]:
        """Requests the recording does not hold, less the panel's readings of the plan,
        the changes and the background commands, which the app makes whenever they may
        have changed: the recordings hold them only where a test looks at them. Nor the
        activity's, which is asked for once in every session."""
        return [
            (method, params)
            for method, params in self.unexpected
            if not (method == "inspect" and params.get("view") in READINGS)
            and method not in OWN_READINGS
            and not (method == "jobs" and params == {"action": "list"})
        ]

    def methods(self) -> list[str]:
        """The methods asked, less the working tree's readings (``git_changes``), which
        the app makes for every folder after it opens and after each task, and the
        activity's, which it asks for in every session; ``sent`` lists them."""
        return [method for _, method, _ in self.requests if method not in OWN_READINGS]

    def sent(self, method: str) -> list[dict]:
        return [params for _, name, params in self.requests if name == method]

    def request(self, method, params=None):
        if self.closed or self.process.returncode is not None:
            raise RuntimeError("Gear Fifth backend is closed")
        params = params or {}
        self._next += 1
        identifier = self._next
        self.requests.append((identifier, method, params))
        self._ids[method] = identifier
        step = self._match(method, params)
        if step is None:
            self.unexpected.append((method, params))
            packets = [] if self.silent else [self._default(identifier, method)]
        else:
            step["used"] = True
            packets = [self._resolve(packet, identifier) for packet in step["packets"]]
        for packet in packets:
            result = packet.get("result") if isinstance(packet.get("result"), dict) else {}
            if "protocol_version" in result:
                self._last_status = result
            self.receive(packet)
        return identifier

    def _match(self, method, params):
        for step in self.steps:
            request = step["request"]
            # Readings change nothing, so the runtime may answer them again.
            reading = (
                method == "inspect"
                and request["params"].get("view") in READINGS
                or method == "git_changes"
                or (method == "jobs" and params.get("action") == "list")
            )
            if step["used"] and not reading or request["method"] != method:
                continue
            keys = ("text", "event_seq", "offset", "view", "path") + (
                {"mode": ("mode",), "jobs": ("action", "id", "stream")}.get(method, ())
            )
            if any(
                key in request["params"] and request["params"][key] != params.get(key)
                for key in keys
            ):
                continue
            return step
        return None

    def _resolve(self, packet, identifier):
        packet = copy.deepcopy(packet)
        reference = packet.get("id")
        if reference == "$self":
            packet["id"] = identifier
        elif isinstance(reference, str) and reference.startswith("$"):
            packet["id"] = self._ids.get(reference[1:], -1)
        return packet

    def _default(self, identifier, method):
        if method == "status" and self._last_status is not None:
            return {"id": identifier, "result": {**self._last_status, "busy": False}}
        if method == "cancel":
            return {"id": identifier, "result": {"cancelled": False}}
        if method == "git_changes":
            # Recordings were made in folders outside git: no working-tree group.
            return {"id": identifier, "result": {"repository": False, "files": []}}
        if method == "jobs" and self.requests[-1][2] == {"action": "list"}:
            # And without background commands.
            return {"id": identifier, "result": {"jobs": [], "truncated": False, "unreadable": 0}}
        return {
            "id": identifier,
            "error": {"code": "not_recorded", "message": f"{method} is not in the recording"},
        }

    def stop(self, status=1, printed=b""):
        """The runtime exits on its own, as after a crash."""
        self.process.returncode = status
        self._stderr.extend(printed)
        self.receive({"transport_closed": True})

    def close(self, timeout=3):
        self.closed = True
        if self.process.returncode is None:
            self.process.returncode = 0


class Handle:
    def __init__(self, loop, due, callback):
        self.loop, self.due, self.callback = loop, due, callback
        self.cancelled = False

    def cancel(self):
        self.cancelled = True


class Loop:
    """The window's thread, run by hand: queued callables and a clock the test moves."""

    def __init__(self):
        self.queue = []
        self.timers: list[Handle] = []
        self.now = 1000.0

    def post(self, callback):
        self.queue.append(callback)

    def run(self):
        while self.queue:
            self.queue.pop(0)()

    def schedule(self, seconds, callback):
        handle = Handle(self, self.now + seconds, callback)
        self.timers.append(handle)
        return handle

    def clock(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds
        for handle in sorted(self.timers, key=lambda handle: handle.due):
            if handle.due <= self.now and not handle.cancelled:
                handle.cancelled = True
                handle.callback()
        self.timers = [handle for handle in self.timers if not handle.cancelled]
        self.run()
