"""Bounded subprocess transport for local frontends; no agent policy lives here."""

from __future__ import annotations

import io
import json
import os
import signal
import subprocess
import sys
import threading
from collections import deque
from collections.abc import Callable

MAX_MESSAGE_BYTES = 20 * 1024 * 1024
MAX_REQUEST_BYTES = 1024 * 1024
MAX_QUEUED_BYTES = 2 * MAX_REQUEST_BYTES
MAX_QUEUED_REQUESTS = 32


class BackendClient:
    """Messages arrive on a reader thread; a UI must dispatch to its own loop.

    request() accepts a bounded frame into a writer queue, not a delivery receipt.
    Pipe I/O never holds the state lock or blocks the caller. Each client owns its
    backend process group. stderr is drained privately into a bounded tail.
    """

    def __init__(
        self,
        receive: Callable[[dict], None],
        *,
        command: list[str] | None = None,
        env: dict[str, str] | None = None,
    ):
        self.receive = receive
        self._condition = threading.Condition()
        self._next_id = 0
        self._closed = self._failed = False
        self._outbound = deque()
        self._pending_bytes = self._pending_frames = 0
        self._stderr = bytearray()
        # The last exception of the frontend's message handler, for its error message.
        self.handler_error: str | None = None
        self.process = subprocess.Popen(
            command or [sys.executable, "-I", "-m", "gearfifth.server"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            bufsize=0,
            start_new_session=True,
            env=env,
        )
        self._reader = threading.Thread(target=self._read, name="gearfifth-client", daemon=True)
        self._writer = threading.Thread(target=self._write, name="gearfifth-writer", daemon=True)
        self._diagnostics = threading.Thread(
            target=self._drain_stderr, name="gearfifth-diagnostics", daemon=True
        )
        self._reader.start()
        self._writer.start()
        self._diagnostics.start()

    def request(self, method: str, params: dict | None = None) -> int:
        with self._condition:
            if self._closed or self._failed or self.process.poll() is not None:
                raise RuntimeError("Gear Fifth backend is closed")
            identifier = self._next_id + 1
            data = self._frame(identifier, method, params)
            if len(data) > MAX_REQUEST_BYTES:
                raise ValueError("Request exceeds the local protocol limit")
            if (
                self._pending_bytes + len(data) > MAX_QUEUED_BYTES
                or self._pending_frames >= MAX_QUEUED_REQUESTS
            ):
                raise RuntimeError("Backend is busy receiving requests; try again shortly")
            self._next_id = identifier
            self._enqueue(data)
            return identifier

    @staticmethod
    def _frame(identifier, method, params=None):
        return (
            json.dumps(
                {"id": identifier, "method": method, "params": params or {}},
                ensure_ascii=True,
                allow_nan=False,
                separators=(",", ":"),
            )
            + "\n"
        ).encode()

    def _enqueue(self, data):
        self._outbound.append(data)
        self._pending_bytes += len(data)
        self._pending_frames += 1
        self._condition.notify()

    def _discard_queued(self):
        for data in self._outbound:
            self._pending_bytes -= len(data)
            self._pending_frames -= 1
        self._outbound.clear()

    def _transport_failure(self, message):
        with self._condition:
            notify = not self._closed and not self._failed
            self._failed = True
            self._discard_queued()
            self._condition.notify_all()
        self._terminate()
        if notify:
            self._deliver({"transport_error": message})

    def _deliver(self, item) -> bool:
        """Hand one message to the frontend; False when its handler failed.

        A failing handler must not end the reader thread with a traceback.
        """
        try:
            self.receive(item)
        except Exception as error:  # noqa: BLE001 - the handler belongs to the embedding frontend
            self.handler_error = f"{type(error).__name__}: {error}"[:500]
            return False
        return True

    def _write(self):
        try:
            while True:
                with self._condition:
                    self._condition.wait_for(lambda: self._outbound or self._closed or self._failed)
                    if not self._outbound:
                        return
                    data = self._outbound.popleft()
                try:
                    remaining = memoryview(data)
                    while remaining:
                        written = self.process.stdin.write(remaining)
                        if not written:
                            raise BrokenPipeError("Backend stopped accepting requests")
                        remaining = remaining[written:]
                finally:
                    # Keep the in-flight frame charged while its write blocks.
                    with self._condition:
                        self._pending_bytes -= len(data)
                        self._pending_frames -= 1
        except OSError:
            self._transport_failure(
                "Connection to Gear Fifth closed before a request was delivered"
            )
        finally:
            self.process.stdin.close()

    def _read(self):
        try:
            with io.BufferedReader(self.process.stdout) as source:
                while raw := source.readline(MAX_MESSAGE_BYTES + 1):
                    if len(raw) > MAX_MESSAGE_BYTES or not raw.endswith(b"\n"):
                        raise ValueError("Backend returned an oversized or incomplete message")
                    try:
                        item = json.loads(raw)
                    except RecursionError:
                        raise ValueError("Backend returned a message nested too deeply") from None
                    if not isinstance(item, dict):
                        raise ValueError("Backend returned a non-object message")
                    if not self._deliver(item):
                        raise ValueError(
                            f"The frontend's message handler failed: {self.handler_error}"
                        )
        except (OSError, ValueError) as error:
            self._transport_failure(str(error))
        finally:
            with self._condition:
                self._failed = True
                self._discard_queued()
                self._condition.notify_all()
            self._deliver({"transport_closed": True})

    def _drain_stderr(self):
        with self.process.stderr as source:
            while chunk := source.read(4096):
                self._stderr.extend(chunk)
                del self._stderr[:-8192]

    def _terminate(self, *, force=False):
        try:
            if os.name == "posix":
                # The leader may already have exited while a child holds a pipe.
                os.killpg(self.process.pid, signal.SIGKILL if force else signal.SIGTERM)
            elif self.process.poll() is None:
                (self.process.kill if force else self.process.terminate)()
        except ProcessLookupError:
            pass
        except PermissionError:
            # Some hosts report EPERM for an already-reaped process group.
            # If its leader still exists, at least terminate our direct child.
            if self.process.poll() is None:
                try:
                    (self.process.kill if force else self.process.terminate)()
                except ProcessLookupError:
                    pass

    def close(self, timeout: float = 3) -> None:
        with self._condition:
            if self._closed:
                return
            self._closed = True
            self._discard_queued()
            if not self._failed and self.process.poll() is None:
                self._next_id += 1
                self._enqueue(self._frame(self._next_id, "close"))
            self._condition.notify_all()
        try:
            self.process.wait(timeout=max(0, timeout))
        except subprocess.TimeoutExpired:
            self._terminate()
            try:
                self.process.wait(timeout=1)
            except subprocess.TimeoutExpired:
                self._terminate(force=True)
                self.process.wait(timeout=1)
        threads = (self._writer, self._reader, self._diagnostics)
        if any(thread.is_alive() for thread in threads):
            self._terminate()
        for thread in threads:
            if thread is not threading.current_thread():
                thread.join(timeout=0.2)
        if any(thread.is_alive() for thread in threads):
            self._terminate(force=True)
            for thread in threads:
                if thread is not threading.current_thread():
                    thread.join(timeout=0.2)
