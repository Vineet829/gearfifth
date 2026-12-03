"""Local, acknowledged controls for another live runtime in the same timeline family."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import os
import secrets
import socket
import stat
from pathlib import Path

from .protocol import GearFifthError
from .session import validate_session_id

_LIMIT = 2048
_TIMEOUT = 2.0
_ACTIONS = {"hold", "resume", "step", "stop"}


def _unavailable():
    return GearFifthError("busy", "That timeline's runtime is unavailable. Refresh the graph.")


def _packet(data):
    return json.dumps(data, separators=(",", ":"), ensure_ascii=True).encode() + b"\n"


def _folder(create):
    # UNIX socket names are limited to 104 bytes on macOS. Runtime homes and session
    # names can each be longer. The only entries here are private, disposable sockets.
    folder = Path("/tmp") / f"gearfifth-live-{os.getuid()}"
    if create:
        folder.mkdir(mode=0o700, exist_ok=True)
    info = folder.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise OSError("Timeline controls require a private, user-owned socket directory")
    return folder


def _check_socket(path):
    info = path.lstat()
    if not stat.S_ISSOCK(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise OSError("Unexpected entry at the timeline control socket")
    return info.st_dev, info.st_ino


class TimelineControl:
    def __init__(self, runtime, recorder):
        self.runtime, self.recorder = runtime, recorder
        self.source = runtime.session.id
        self.storage = os.fsencode(recorder.index.sessions.resolve())
        self.instance = secrets.token_hex(16)
        self.server = None
        self.bound = None
        self.clients = set()
        self.closed = False
        self.lock = asyncio.Lock()

    def _path(self, session, *, create=False):
        digest = hashlib.sha256(
            self.storage + b"\0" + validate_session_id(session).encode()
        ).hexdigest()
        return _folder(create) / digest[:40]

    async def listen(self):
        if (
            self.server is not None
            or self.closed
            or self.runtime._closed
            or self.recorder.branch is None
        ):
            return
        async with self.lock:
            if self.server is not None or self.closed or self.runtime._closed:
                return
            try:
                path = self._path(self.source, create=True)
                try:
                    _check_socket(path)
                except FileNotFoundError:
                    pass
                else:
                    # This runtime owns the exclusive journal-writer lock. A socket
                    # left by its predecessor can only have belonged to this session.
                    path.unlink()
                sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                try:
                    sock.bind(str(path))
                    path.chmod(0o600)
                    self.bound = _check_socket(path)
                    sock.listen(16)
                    sock.setblocking(False)
                    self.server = await asyncio.start_unix_server(
                        self._serve, sock=sock, limit=_LIMIT
                    )
                except BaseException:
                    sock.close()
                    self._unlink()
                    raise
            except (OSError, NotImplementedError):
                # Saving a checkpoint remains available when local controls cannot listen.
                return

    def _unlink(self):
        if self.bound is not None:
            with contextlib.suppress(OSError):
                path = self._path(self.source)
                if _check_socket(path) == self.bound:
                    path.unlink()
            self.bound = None

    async def close(self):
        self.closed = True
        async with self.lock:
            if self.server is not None:
                self.server.close()
                for task in tuple(self.clients):
                    task.cancel()
                if self.clients:
                    await asyncio.gather(*tuple(self.clients), return_exceptions=True)
                await self.server.wait_closed()
                self.server = None
            self._unlink()

    def _state(self):
        runtime = self.runtime
        if self.closed or runtime._closed:
            raise _unavailable()
        agent = runtime.agent
        seq = runtime.current_task_seq()
        if runtime.question_open() or agent.policy.pending:
            state = "waiting"
        elif agent._busy and agent._task_cancel is not None and agent._task_cancel.is_set():
            state, seq = "stopping", agent.steering.task
        elif seq is None:
            state = "idle"
        elif agent.holds.waiting_for_release:
            state = "held"
        elif agent.holds.requested:
            state = "holding"
        else:
            state = "running"
        return {"state": state, "task_seq": seq, "instance": self.instance}

    def _act(self, action, task_seq, instance):
        current = self._state()
        if (
            instance != self.instance
            or type(task_seq) is not int
            or task_seq <= 0
            or current["task_seq"] != task_seq
        ):
            raise GearFifthError("busy", "That task or runtime has changed. Refresh the graph.")
        state = current["state"]
        if state == "waiting":
            raise GearFifthError("busy", "Answer the open approval in that timeline first.")
        if action == "hold" and state == "running":
            self.runtime.hold()
            message = "Hold requested at the next step."
        elif action == "resume" and state in {"holding", "held"}:
            self.runtime.resume()
            message = "The task is resuming."
        elif action == "step" and state == "held":
            self.runtime.step()
            message = "One step will run before the next hold."
        elif action == "stop" and state in {"running", "holding", "held"}:
            self.runtime.stop_task(task_seq)
            message = "The task is stopping."
        else:
            raise GearFifthError("busy", "That control is unavailable in the task's current state.")
        return {**self._state(), "message": message}

    async def _serve(self, reader, writer):
        task = asyncio.current_task()
        self.clients.add(task)
        response = None
        try:
            async with asyncio.timeout(_TIMEOUT):
                request = json.loads(await reader.readline())
                if not isinstance(request, dict) or set(request) != {
                    "v",
                    "source",
                    "target",
                    "family",
                    "action",
                    "task_seq",
                    "instance",
                }:
                    raise ValueError("Invalid control request")
                if (
                    type(request["v"]) is not int
                    or request["v"] != 1
                    or request["target"] != self.source
                    or request["family"] != self.recorder.branch["family"]
                ):
                    raise ValueError("This control belongs to another timeline")
                source = validate_session_id(request["source"])
                branch = await asyncio.to_thread(self.recorder.index.branch, source)
                if (
                    not branch
                    or branch["family"] != request["family"]
                    or self.closed
                    or self.runtime._closed
                ):
                    raise ValueError("This control belongs to another timeline")
                action = request["action"]
                # State and action run on the owning event loop without yielding between them.
                if action == "status":
                    result = self._state()
                elif action in _ACTIONS:
                    result = self._act(action, request["task_seq"], request["instance"])
                else:
                    raise ValueError("Unknown timeline control")
            response = {"ok": True, "result": result}
        except GearFifthError as error:
            response = {"ok": False, "error": error.message}
        except (ValueError, TypeError, KeyError, RecursionError, OSError, TimeoutError):
            response = {"ok": False, "error": "Invalid or expired timeline control request."}
        finally:
            try:
                if response is not None:
                    writer.write(_packet(response))
                    await asyncio.wait_for(writer.drain(), _TIMEOUT)
            except (OSError, TimeoutError):
                pass
            finally:
                writer.close()
                self.clients.discard(task)

    async def _request(self, target, action, task_seq=None, instance=None):
        if self.closed or self.runtime._closed or not self.recorder.branch:
            raise _unavailable()
        if target == self.source:
            return self._state() if action == "status" else self._act(action, task_seq, instance)
        validate_session_id(target)
        family = self.recorder.branch["family"]
        # Probes already originate in a graph's head list. Its target still verifies
        # family membership on every request. Mutations check membership at both ends.
        if action != "status":
            branch = await asyncio.to_thread(self.recorder.index.branch, target)
            if not branch or branch["family"] != family:
                raise GearFifthError(
                    "invalid_arguments", "Choose a branch from this timeline graph."
                )
        outgoing = {
            "v": 1,
            "source": self.source,
            "target": target,
            "family": family,
            "action": action,
            "task_seq": task_seq,
            "instance": instance,
        }
        writer = None
        sent = False
        try:
            async with asyncio.timeout(_TIMEOUT):
                path = self._path(target)
                _check_socket(path)
                reader, writer = await asyncio.open_unix_connection(str(path), limit=_LIMIT)
                writer.write(_packet(outgoing))
                sent = True
                await writer.drain()
                reply = json.loads(await reader.readline())
                if reply["ok"] is not True:
                    raise GearFifthError("busy", str(reply["error"]))
                return reply["result"]
        except (OSError, ValueError, TypeError, KeyError, RecursionError, TimeoutError) as error:
            if sent and action != "status":
                raise GearFifthError(
                    "timeout",
                    "The runtime did not acknowledge the command. Refresh its state.",
                    side_effect="possible",
                ) from error
            raise _unavailable() from error
        finally:
            if writer is not None:
                writer.close()

    async def enrich(self, graph):
        limit = asyncio.Semaphore(16)
        heads = [{k: v for k, v in row.items() if k != "live"} for row in graph["heads"]]

        async def observe(row):
            async with limit:
                try:
                    row["live"] = await self._request(row["session"], "status")
                except GearFifthError:
                    pass  # An open journal can also belong to a client without live controls.

        await asyncio.gather(
            *(observe(row) for row in heads if row["status"] in {"open", "current"})
        )
        return {**graph, "heads": heads}

    async def control(self, target, action, task_seq, instance):
        if (
            not isinstance(action, str)
            or action not in _ACTIONS
            or type(task_seq) is not int
            or task_seq <= 0
            or not isinstance(instance, str)
            or len(instance) != 32
        ):
            raise GearFifthError(
                "invalid_arguments", "Choose a live task and an available control."
            )
        return await self._request(target, action, task_seq, instance)
