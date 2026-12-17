"""Detached supervisors hold project leases; completed jobs never execute on recall."""

from __future__ import annotations

import asyncio
import contextlib
import fcntl
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import uuid
from contextlib import contextmanager
from pathlib import Path

from ..command_lines import report_runner
from ..protocol import GearFifthError
from . import leftovers
from .logs import LogStore
from .sandbox import cleanup_scratch, in_use, remove_command_folder
from .storage import (
    load_json,
    lock_file,
    lock_file_waiting,
    open_private,
    private_directory,
    save_json,
)

MAX_ACTIVE = 4
RETAINED_JOBS = 32
# How long a start waits for this folder's job lock, which every Gear Fifth that
# starts a job here takes while it checks the count, makes the record and starts
# the supervisor. With four Gear Fifth processes starting jobs in one folder on a
# busy machine, a holder kept it for 53 ms at most, so this covers a queue of
# holders many times over; the wait does not block the event loop. After it, the
# start is refused and nothing runs. A holder that ends in any way releases it.
LOCK_WAIT = 2.0
# How long forgetting a finished job waits for its leases: then only a look at the
# job, which holds each for a moment, or its supervisor as it exits can hold them.
# Also the most that one look waits, in all, for other Gear Fifths' recovery of jobs.
LOOK_WAIT = 0.5
# How long a stop waits for a supervisor to end the command and record it.
STOP_WAIT = 1.0
# What a look tells of a job whose supervisor is gone (see _without_supervisor).
UNAVAILABLE = "Supervisor unavailable; command outcome is unknown. Do not automatically retry."
GONE = (
    "Its supervisor is gone, and its command is no longer running; how it ended is "
    "unknown. Do not automatically retry."
)
ENDED_WITH_SUPERVISOR = (
    "Its supervisor is gone, and the Linux sandbox ended its command with it: the command "
    "is no longer running, and its folder was removed. How far it got and its exit status "
    "are unknown; check before running it again."
)
STILL_RUNNING = (
    "Its supervisor is gone, and its command is still running ({}). It can still be "
    "stopped, and its time limit is applied when the job is next looked at."
)
TIMED_OUT = (
    "Its supervisor was gone; Gear Fifth stopped the command and what it started when "
    "the job was next looked at, {} s after its time limit. Its exit status is unknown."
)
STOPPED = (
    "Its supervisor was gone; Gear Fifth stopped the command and what it started. "
    "Its exit status is unknown."
)
NOT_STOPPED = "Its supervisor is gone, and Gear Fifth could not stop {}; still running."
HIDDEN = (
    "Its supervisor is gone; a process of its command still runs but cannot be told "
    "apart from others, so Gear Fifth cannot stop it. Its folder is kept until it ends."
)
BUSY = "Another Gear Fifth is looking after this job right now; look again in a moment"
NOT_STARTED = (
    "The job did not start, and its command did not run: the Gear Fifth that started "
    "it, or its supervisor, stopped first. It can be started again."
)
NOT_FOUND = "No background job with this ID in this folder"
# The start's request (command, environment, limits) travels to the supervisor
# through a pipe and never rests in a file; this bounds it.
REQUEST_LIMIT = 1024 * 1024
# How long a start waits for its supervisor to be ready, and then to report that
# the command runs; without the start's confirmation it never runs.
READY_WAIT = 5.0
# What the supervisor needs to start Python and import Gear Fifth; LC_* variables
# are kept too. It starts the job's command with that command's own environment,
# so it gets no model key or other credential of Gear Fifth's, and no process
# marker of a command that started this Gear Fifth (leftovers.py): with that
# marker, the end of that command would stop the supervisor and leave the job
# running unsupervised. The marker's descriptor is not inherited either: the
# supervisor gets only the descriptors in pass_fds.
SUPERVISOR_ENVIRONMENT = (
    "PATH",
    "HOME",
    "TMPDIR",
    "LANG",
    "PYTHONHOME",
    "PYTHONPATH",
    "PYTHONUSERBASE",
    "PYTHONNOUSERSITE",
    "LD_LIBRARY_PATH",
    "DYLD_LIBRARY_PATH",
)


def pids(numbers) -> str:
    return ("PID " if len(numbers) == 1 else "PIDs ") + ", ".join(str(n) for n in numbers)


def held(path: Path) -> bool:
    """Whether a process holds the lease at path. Every holder holds it exclusively
    (the start's launch lease, the supervisor's worker lease, a removal), and a look
    takes it shared: two looks never take each other for a holder. A look creates
    nothing, so that it never changes what a removal of the job sees: a lease file
    that is missing, as in a folder being removed, is not held."""
    try:
        fd = open_private(path, os.O_RDWR)
    except FileNotFoundError:
        return False
    try:
        fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
    except BlockingIOError:
        return True
    finally:
        os.close(fd)  # This also lets go of the lock that this look took.
    return False


def sync_folder(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def remove_scratch(info: dict) -> None:
    """Remove what a job whose processes are gone kept in its sandbox: its own
    temporary folder, then the sandbox folder unless a session, another job or a
    process of one still holds its lease (see sandbox.cleanup_scratch). Callers
    have proven that nothing of the job runs: no process found and the anchor free."""
    remove_command_folder(info.get("temporary"))
    scratch = info.get("scratch")
    if isinstance(scratch, str) and Path(scratch).name.startswith("gearfifth-sandbox-"):
        cleanup_scratch(Path(scratch))


def supervisor_environment() -> dict[str, str]:
    """The environment of a background job's supervisor process."""
    env = {
        key: value
        for key, value in os.environ.items()
        if key in SUPERVISOR_ENVIRONMENT or key.startswith("LC_")
    }
    source_root = str(Path(__file__).resolve().parents[2])
    # The supervisor runs outside any sandbox, in the folder Gear Fifth runs in, which
    # is usually the workspace; a file there such as signal.py must not be imported.
    # So the folder is not put first on the module path, and no empty entry, which
    # would name it, is added to PYTHONPATH.
    env["PYTHONPATH"] = os.pathsep.join(filter(None, (source_root, env.get("PYTHONPATH"))))
    env["PYTHONSAFEPATH"] = "1"
    return env


def check_record(info: dict) -> None:
    """Raise when what a frontend shows of a job is missing or of another type."""
    for names, kinds in (
        (("state", "command"), (str,)),
        (("created_ms", "timeout_ms"), (int,)),
        (("started_ms", "ended_ms", "exit_code"), (int, type(None))),
        (("error", "log_id", "call_id"), (str, type(None))),
    ):
        for name in names:
            if type(info.get(name)) not in kinds:
                raise ValueError(f"The job's record has no valid {name}")


class JobStore:
    def __init__(self, home: Path, workspace: Path):
        self.home, self.workspace = (
            Path(home).resolve(strict=True),
            Path(workspace).resolve(strict=True),
        )
        self.scope = hashlib.sha256(str(self.workspace).encode()).hexdigest()
        self.root = self.home / ".gearfifth" / "jobs" / self.scope
        self.logs = LogStore(home, workspace)

    @contextmanager
    def mode_lease(self, tdd: bool = True):
        lease = lock_file(self.root / "mode", shared=not tdd)
        try:
            fd = lease.__enter__()
        except GearFifthError as error:
            message = (
                "Stop this project's background jobs with /jobs before starting TDD; another TDD turn may also hold the project"
                if tdd
                else "A TDD turn holds this project; background commands cannot start yet"
            )
            raise GearFifthError("invalid_arguments", message) from error
        try:
            # A job whose supervisor is gone holds no lease, but its command may run.
            if tdd and self.active():
                raise GearFifthError(
                    "invalid_arguments",
                    "Stop this project's background jobs with /jobs before starting TDD",
                )
            yield fd
        finally:
            lease.__exit__(None, None, None)

    def path(self, identifier: str) -> Path:
        if not re.fullmatch(r"job-[a-zA-Z0-9_-]{12}", identifier):
            raise GearFifthError("invalid_arguments", "Invalid job id")
        return self.root / identifier

    def _record(self, path: Path, identifier: str) -> dict:
        info = load_json(path / "meta.json", 8192)
        if (
            info.get("schema") != 1
            or info.get("id") != identifier
            or info.get("workspace") != self.scope
        ):
            raise GearFifthError("io", "Background job scope mismatch")
        return info

    def _record_of(self, path: Path, identifier: str) -> dict:
        try:
            return self._record(path, identifier)
        except FileNotFoundError as error:
            # Removed since it was named; a folder is made and removed in one step.
            raise GearFifthError("invalid_arguments", NOT_FOUND) from error

    def get(self, identifier: str, window: leftovers.Window | None = None) -> dict:
        """The job's record and what a look finds. ``window`` is what one look waits
        for, shared by every job of a listing (see leftovers.Window)."""
        path = self.path(identifier)
        if not private_directory(path, create=False):
            raise GearFifthError("invalid_arguments", NOT_FOUND)
        info = self._record_of(path, identifier)
        supervised = self._supervised(path)
        if info["state"] in {"starting", "running"} and not supervised:
            # The job may have ended after the read above. Its supervisor records
            # how it ended before it lets its lease go, so this read shows that.
            info = self._record_of(path, identifier)
        info["supervisor"] = supervised
        info["active"] = supervised
        info["stop_requested"] = bool(info.get("stop_requested")) or (path / "stop").exists()
        if info["state"] == "starting" and not supervised:
            # A supervisor records "running" before it runs the command, and only
            # once the start confirmed it: without either, nothing ran.
            info.update(state="failed", error=NOT_STARTED)
        elif info["state"] == "running" and not supervised:
            info = self._without_supervisor(path, info, window)
        info.pop("owner", None)
        info.pop("prepared", None)
        return info

    @staticmethod
    def _supervised(path: Path) -> bool:
        # One held lease is enough. While the launch lease is held, the supervisor
        # is about to take its worker lease without waiting; a look does not probe
        # it then.
        return any(held(path / name) for name in ("launch", "worker"))

    @staticmethod
    @contextmanager
    def _recovering(path: Path, window: leftovers.Window | None = None):
        """The lock under which one Gear Fifth at a time stops, records or removes a
        job whose supervisor is gone. It is not one of the supervisor's leases, so
        that a look never takes this work for a supervisor. Yields False when another
        Gear Fifth holds it past LOOK_WAIT, or past the end of the look's ``window``.
        A folder that is gone is not made again."""
        wait = LOOK_WAIT if window is None else min(LOOK_WAIT, window.until - time.monotonic())
        try:
            fd = open_private(path / "recover", os.O_RDWR | os.O_CREAT)
        except FileNotFoundError as error:
            raise GearFifthError("invalid_arguments", NOT_FOUND) from error
        try:
            until = time.monotonic() + max(0.0, wait)
            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= until:
                        yield False
                        return
                    time.sleep(0.005)
            yield True
        finally:
            os.close(fd)

    @staticmethod
    def _owner(info: dict) -> leftovers.Owner | None:
        try:
            return leftovers.Owner.from_dict(info["owner"]) if info.get("owner") else None
        except (TypeError, ValueError):
            return None

    def _without_supervisor(self, path: Path, info: dict, window=None) -> dict:
        """A job whose supervisor is gone: whether its command still runs, found by
        what the supervisor recorded (leftovers.Owner), a stop asked of it (which
        its supervisor would have acted on), and its time limit."""
        owner = self._owner(info)
        if owner is None:
            info.update(state="unknown", processes=[], error=UNAVAILABLE)
            return info
        window = window if window is not None else leftovers.Window(LOOK_WAIT)
        processes = sorted(leftovers.owned(owner, window=window))
        if not processes:
            return self._end_without_supervisor(path, info, "unknown", window)
        if (path / "stop").exists():
            return self._end_without_supervisor(path, info, "cancelled", window)
        if time.time_ns() // 1_000_000 >= self._limit(info):
            return self._end_without_supervisor(path, info, "timed_out", window)
        info.update(active=True, processes=processes, error=STILL_RUNNING.format(pids(processes)))
        return info

    @staticmethod
    def _limit(info: dict) -> int:
        return info.get("started_ms", info["created_ms"]) + info["timeout_ms"]

    def _end_without_supervisor(self, path: Path, info: dict, state: str, window=None) -> dict:
        """Stop what is proven to be the job's, if anything, and record how it ended:
        ``unknown`` when it was found ended, ``timed_out`` at a look after its time
        limit, ``cancelled`` for a stop. It is recorded only once nothing of the job
        runs: no process found, and none holding its anchor. One Gear Fifth at a
        time does this (see _recovering)."""
        with self._recovering(path, window) as mine:
            if not mine:
                info.update(active=True, error=BUSY)
                return info
            current = self._record_of(path, info["id"])
            if current["state"] != "running" or self._supervised(path):
                current = None  # Recorded by another Gear Fifth meanwhile.
            else:
                current = self._recorded_end(path, info, current, state, window)
        if current is None:
            return self.get(info["id"], window)
        if current.get("active"):
            return current
        current.update(supervisor=False, active=False, processes=[])
        current["stop_requested"] = current["stop_requested"] or (path / "stop").exists()
        current.pop("owner", None)
        current.pop("prepared", None)
        return current

    def _recorded_end(self, path, info, current, state, window) -> dict:
        """_end_without_supervisor's work, under its lock: the record it saved, or
        what the look reports when nothing could be recorded (``active`` true)."""
        owner = self._owner(current)
        left = leftovers.stop_owned(owner, window=window) if owner and state != "unknown" else []
        if left:
            info.update(active=True, processes=left, error=NOT_STOPPED.format(pids(left)))
            return info
        if in_use(path / "anchor"):
            info.update(active=True, processes=[], error=HIDDEN)
            return info
        ended = time.time_ns() // 1_000_000
        note = {
            "unknown": ENDED_WITH_SUPERVISOR if current.get("ends_with_supervisor") else GONE,
            "timed_out": TIMED_OUT.format(f"{max(0, ended - self._limit(current)) / 1000:.1f}"),
            "cancelled": STOPPED,
        }[state]
        current.update(
            state=state,
            active=False,
            exit_code=None,
            error=note,
            ended_ms=ended,
            stop_requested=info["stop_requested"] or state == "cancelled",
        )
        save_json(path / "meta.json", current)
        remove_scratch(current)
        return current

    def list(self, unreadable: list[str] | None = None) -> list[dict]:
        """Every job of this workspace, newest first. A record that cannot be read fails
        the listing, or is named in ``unreadable`` when the caller gives that list."""
        if not self.root.exists():
            return []
        entries, window = [], leftovers.Window(LOOK_WAIT)
        for path in self.root.glob("job-*"):
            try:
                if path.is_dir():
                    info = self.get(path.name, window)
                    if unreadable is not None:
                        check_record(info)
                    entries.append(info)
            except (GearFifthError, OSError):
                if not (path / "meta.json").exists():
                    continue  # Removed while it was read, not a damaged record.
                if unreadable is None:
                    raise
                unreadable.append(path.name)
            except (AttributeError, KeyError, RecursionError, TypeError, ValueError):
                # A record that parses and is not one.
                if unreadable is None:
                    raise
                unreadable.append(path.name)
        return sorted(entries, key=lambda item: item["created_ms"], reverse=True)

    def _create(self, identifier: str, info: dict):
        """Make the job's folder with its record and the start's launch lease under
        a hidden name, then give it its name in one step, so that no listing or
        start ever sees a job half made. Returns the entered launch lease."""
        staging = self.root / f".new-{identifier}"
        private_directory(staging)
        lease = lock_file(staging / "launch")
        lease.__enter__()
        try:
            for name in ("worker", "recover"):
                os.close(open_private(staging / name, os.O_RDWR | os.O_CREAT))
            save_json(staging / "meta.json", info)
            os.rename(staging, self.path(identifier))
            sync_folder(self.root)
        except BaseException:
            lease.__exit__(None, None, None)
            shutil.rmtree(staging, ignore_errors=True)
            raise
        return lease

    def _remove_unfinished(self) -> None:
        """Remove what a start or a removal left because its Gear Fifth stopped
        midway: a hidden folder being made or removed, or a job folder without a
        record. Only one whose maker or remover is gone holds neither lease."""
        for folder in [*self.root.glob(".new-job-*"), *self.root.glob(".gone-job-*")] + [
            path for path in self.root.glob("job-*") if not (path / "meta.json").exists()
        ]:
            if folder.is_symlink() or not folder.is_dir():
                continue
            with contextlib.suppress(GearFifthError, OSError):
                with (
                    self._recovering(folder) as mine,
                    lock_file(folder / "launch"),
                    lock_file(folder / "worker"),
                ):
                    if mine and not in_use(folder / "anchor"):
                        shutil.rmtree(folder)

    def active(self) -> list[dict]:
        """This workspace's jobs that are still running, oldest first; a damaged
        record is left out instead of failing the whole list."""
        if not self.root.exists():
            return []
        entries, window = [], leftovers.Window(LOOK_WAIT)
        for path in self.root.glob("job-*"):
            try:
                info = self.get(path.name, window) if path.is_dir() else None
            except (GearFifthError, OSError, ValueError):
                continue
            if info is not None and info["active"]:
                entries.append(info)
        return sorted(entries, key=lambda item: item.get("created_ms", 0))

    def stop(self, identifier: str) -> dict:
        """Stop a job, and answer how it ended: ``cancelled`` (or ``unknown``, when it
        had ended by itself), or still active with an ``error`` that says why it was
        not stopped, which every later look tries again. A supervisor that holds the
        job ends the command; one that takes longer than STOP_WAIT still holds the
        request, so the answer is then ``stop_requested`` with the job active."""
        path = self.path(identifier)
        info = self.get(identifier)
        if info["state"] in {"starting", "running"}:
            # The request is there for whoever acts on it next: the supervisor within
            # a moment, or, once it is gone, the next look, which is the one below
            # if it went before the request was seen.
            fd = open_private(path / "stop", os.O_WRONLY | os.O_CREAT)
            os.fsync(fd)
            os.close(fd)
            until = time.monotonic() + STOP_WAIT
            while self._supervised(path):
                if time.monotonic() >= until:
                    info.update(supervisor=True, active=True, stop_requested=True)
                    return info
                time.sleep(0.02)
            info = self.get(identifier)
        elif info["state"] == "unknown" and not self._owner(self._record(path, identifier)):
            raise GearFifthError(
                "invalid_arguments",
                "Supervisor unavailable; cannot confirm cancellation. Command was never replayed.",
            )
        return info

    def forget(self, identifier: str) -> None:
        path = self.path(identifier)
        if self.get(identifier)["state"] in {"starting", "running"}:
            raise GearFifthError(
                "invalid_arguments", "This job is still running; stop it before forgetting it"
            )
        # A finished job's supervisor recorded how it ended before it let its lease
        # go: only a look at the job, or that supervisor as it exits, holds one now.
        with (
            lock_file(path / "recover", timeout=LOOK_WAIT),
            lock_file(path / "launch", timeout=LOOK_WAIT),
            lock_file(path / "worker", timeout=LOOK_WAIT),
        ):
            # Out of every listing in one step; a later start removes what is left
            # if this Gear Fifth stops before the folder is gone.
            gone = self.root / f".gone-{identifier}"
            os.rename(path, gone)
            shutil.rmtree(gone)

    def read_output(
        self,
        identifier: str,
        stream: str = "stdout",
        offset: int = 0,
        query: str | None = None,
        max_bytes: int = 4096,
        *,
        redact: bool = False,
    ) -> dict:
        info = self.get(identifier)
        if not info.get("log_id"):
            raise GearFifthError("invalid_arguments", "Job output is not available yet")
        return self.logs.read(info["log_id"], stream, offset, query, max_bytes, redact=redact)

    async def start(self, action: dict, executor, cancel: asyncio.Event | None = None) -> dict:
        """Start a job: its supervisor gets the request through a pipe, prepares,
        and runs the command only after this start confirms it, as its last step.
        A failure before that confirmation leaves nothing run."""
        from ..providers.common import redact_records

        if cancel and cancel.is_set():
            raise GearFifthError("cancelled", "Cancelled before background execution")
        private_directory(self.root)
        identifier = "job-" + uuid.uuid4().hex[:12]
        path = self.path(identifier)
        # Shared lease crosses exec and closes the launch/TDD race.
        lease = self.mode_lease(False)
        lease_fd = lease.__enter__()
        launch_lease = process = request_w = accept_w = command = None
        confirmed = False
        try:
            async with executor.launch(action["exec"]["command"], cancel) as command:
                # The block below does not await: the lock stays held until the
                # record and its supervisor exist, even if this start is cancelled.
                async with lock_file_waiting(self.root / "lock", LOCK_WAIT):
                    self._remove_unfinished()
                    entries = self.list()
                    # A job counts while its command may run (a look reports such a
                    # job as starting or running): one whose supervisor recorded how
                    # it ended is only cleaning up and exiting.
                    if sum(e["state"] in {"starting", "running"} for e in entries) >= MAX_ACTIVE:
                        raise GearFifthError(
                            "invalid_arguments",
                            "Four jobs are already active; stop one before starting another",
                        )
                    for info in entries[RETAINED_JOBS - 1 :]:
                        if not info["active"]:
                            # Housekeeping: a record that cannot be removed now is
                            # removed by a later start.
                            with contextlib.suppress(GearFifthError, OSError):
                                self.forget(info["id"])
                    request = {
                        "home": str(self.home),
                        "workspace": str(self.workspace),
                        "id": identifier,
                        "command": command,
                        "limits": action["exec"]["limits"],
                    }
                    runner = report_runner(action["call"]["arguments"]["command"])
                    if runner:
                        request["test_runner"] = runner
                    inherited = [lease_fd, *command.get("_pass_fds", ())]
                    if executor.sandbox:
                        request["scratch"] = str(executor.sandbox.scratch_root)
                        request["scratch_fd"] = executor.sandbox.lease_fd
                        if executor.sandbox.lease_fd not in inherited:
                            inherited.append(executor.sandbox.lease_fd)
                    data = json.dumps(request, separators=(",", ":")).encode()
                    if len(data) > REQUEST_LIMIT:
                        raise GearFifthError(
                            "invalid_arguments",
                            "The command and its environment are too large for a background job",
                        )
                    launch_lease = self._create(
                        identifier,
                        {
                            "schema": 1,
                            "id": identifier,
                            "workspace": self.scope,
                            "call_id": action["call"]["id"][:128],
                            "fingerprint": action["fingerprint"],
                            "state": "starting",
                            "active": True,
                            "stop_requested": False,
                            "exit_code": None,
                            "error": None,
                            # Hidden values first: a cut one is no longer recognized.
                            "command": redact_records(action["call"]["arguments"]["command"])[:512],
                            "log_id": None,
                            "enforcement": action["exec"]["enforcement"],
                            "timeout_ms": action["exec"]["limits"]["timeout_ms"],
                            "created_ms": time.time_ns() // 1_000_000,
                            # The command's own temporary folder in the sandbox, if any.
                            "temporary": command.get("_temporary"),
                        },
                    )
                    request_r, request_w = os.pipe()
                    try:
                        accept_r, accept_w = os.pipe()
                    except OSError:
                        os.close(request_r)
                        raise
                    try:
                        process = subprocess.Popen(
                            [
                                sys.executable,
                                "-m",
                                "gearfifth.execution.supervisor",
                                str(path),
                                str(lease_fd),
                                str(request_r),
                                str(accept_r),
                            ],
                            stdin=subprocess.DEVNULL,
                            stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL,
                            start_new_session=True,
                            pass_fds=(*inherited, request_r, accept_r),
                            env=supervisor_environment(),
                        )
                    except OSError as error:
                        raise GearFifthError(
                            "io",
                            f"Cannot start the job's supervisor ({error}); the command did not run",
                        ) from error
                    finally:
                        os.close(request_r)
                        os.close(accept_r)
                    # Detached jobs outlive the event loop, but exited supervisors
                    # must still be reaped while this parent remains alive. A
                    # daemon waiter neither blocks shutdown nor abandons Popen.
                    threading.Thread(
                        target=process.wait,
                        name=f"gearfifth-reap-{identifier}",
                        daemon=True,
                    ).start()
            deadline = time.monotonic() + READY_WAIT
            # _send owns the descriptor from here and closes it, whatever happens.
            fd, request_w = request_w, None
            await self._send(fd, data, process, deadline, cancel)
            await self._prepared(path, identifier, process, deadline, cancel)
            try:
                os.write(accept_w, b"\x01")
                confirmed = True
            except OSError as error:
                raise GearFifthError("io", NOT_STARTED) from error
            finally:
                os.close(accept_w)
                accept_w = None
            return await self._confirmed(path, identifier, process, cancel)
        finally:
            # Unconfirmed, the supervisor sees end of file here and runs nothing.
            for fd in (request_w, accept_w):
                if fd is not None:
                    os.close(fd)
            if not confirmed and command is not None:
                # So nothing uses the command's own temporary folder.
                remove_command_folder(command.get("_temporary"))
            if launch_lease:
                launch_lease.__exit__(None, None, None)
            lease.__exit__(None, None, None)

    @staticmethod
    def _before_start(process, cancel, deadline: float, waiting: str) -> None:
        """Raise when a start cannot go on before it confirmed the command, which
        has then not run."""
        if process.poll() is not None:
            raise GearFifthError("io", NOT_STARTED)
        if cancel and cancel.is_set():
            raise GearFifthError(
                "cancelled", "Background launch cancelled; the command did not run"
            )
        if time.monotonic() >= deadline:
            raise GearFifthError(
                "timeout", f"The supervisor did not {waiting} in time; the command did not run"
            )

    async def _send(self, fd: int, data: bytes, process, deadline: float, cancel) -> None:
        os.set_blocking(fd, False)
        view = memoryview(data)
        try:
            while view:
                try:
                    view = view[os.write(fd, view) :]
                except BlockingIOError:
                    self._before_start(process, cancel, deadline, "read the job")
                    await asyncio.sleep(0.005)
                except BrokenPipeError as error:
                    raise GearFifthError("io", NOT_STARTED) from error
        finally:
            os.close(fd)

    async def _prepared(self, path: Path, identifier: str, process, deadline, cancel) -> None:
        while True:
            current = self._record(path, identifier)
            if current["state"] == "failed":
                raise GearFifthError("io", current["error"] or NOT_STARTED)
            if current.get("prepared"):
                return
            self._before_start(process, cancel, deadline, "get ready")
            await asyncio.sleep(0.02)

    async def _confirmed(self, path: Path, identifier: str, process, cancel) -> dict:
        """After the confirmation: the command runs, ran or was refused."""
        deadline = time.monotonic() + READY_WAIT
        while True:
            current = self._record(path, identifier)
            never_ran = current["state"] == "starting" and process.poll() is not None
            if current["state"] == "starting" and process.poll() is not None:
                # It may have recorded more just before it exited.
                current = self._record(path, identifier)
                never_ran = current["state"] == "starting"
            if never_ran or (current["state"] == "failed" and "started_ms" not in current):
                raise GearFifthError("io", current.get("error") or NOT_STARTED)
            if current["state"] != "starting":
                return self.get(identifier)
            if cancel and cancel.is_set():
                self.stop(identifier)
                raise GearFifthError(
                    "cancelled", "Background launch cancelled; inspect jobs", side_effect="possible"
                )
            if time.monotonic() >= deadline:
                self.stop(identifier)
                raise GearFifthError(
                    "timeout",
                    "Supervisor did not report that the command started; stop requested",
                    side_effect="possible",
                )
            await asyncio.sleep(0.02)
