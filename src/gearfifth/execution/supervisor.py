"""Internal detached Python process entry point, never a model-visible tool.

The start hands its supervisor the request (command, environment, limits) through
a pipe, so that it never rests in a file, and confirms through a second pipe once
the supervisor is ready. The supervisor records "running" and runs the command
only after that confirmation: a start that stops before it, or a supervisor that
cannot prepare, leaves the record "starting" or "failed", and nothing ran.
"""

import asyncio
import contextlib
import dataclasses
import fcntl
import json
import os
import secrets
import select
import sys
import time
from pathlib import Path

from ..protocol import GearFifthError
from ..runner_reports import reported_counts
from . import leftovers, run
from .jobs import REQUEST_LIMIT, JobStore
from .sandbox import in_use, remove_command_folder
from .storage import load_json, lock_file, save_json

# How long a ready supervisor waits for the start's confirmation. A start waits at
# most jobs.READY_WAIT for it to be ready and closes the pipe when it gives up.
CONFIRM_WAIT = 10.0


def read_request(fd: int) -> dict:
    """The start's request, read to the end of its pipe, at most REQUEST_LIMIT bytes."""
    data = bytearray()
    try:
        while len(data) <= REQUEST_LIMIT:
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            data += chunk
    finally:
        os.close(fd)
    if len(data) > REQUEST_LIMIT:
        raise RuntimeError("The job's request is too large")
    return json.loads(data)


def confirmed(fd: int) -> bool:
    """Whether the start confirmed the job: one byte, not the end of the pipe that a
    start leaves when it gave up or stopped."""
    try:
        ready, _, _ = select.select([fd], [], [], CONFIRM_WAIT)
        return bool(ready) and os.read(fd, 1) == b"\x01"
    finally:
        os.close(fd)


async def supervise(folder: Path, inherited_fd: int, request_fd: int, confirm_fd: int) -> None:
    request = read_request(request_fd)
    store = JobStore(Path(request["home"]), Path(request["workspace"]))
    identifier = request["id"]
    if store.path(identifier) != folder:
        raise RuntimeError("The request is for another job")
    meta = folder / "meta.json"
    try:
        with lock_file(folder / "worker"):
            info = load_json(meta)
            if info["state"] != "starting":
                raise RuntimeError("A saved job cannot be replayed")
            expected_lease = (store.root / "mode").stat()
            actual_lease = os.fstat(inherited_fd)
            if (expected_lease.st_dev, expected_lease.st_ino) != (
                actual_lease.st_dev,
                actual_lease.st_ino,
            ):
                raise RuntimeError("Invalid inherited launch authority")
            await supervise_job(store, folder, request, info, confirm_fd)
    finally:
        # The command's own temporary folder: run() removed it if the command ran
        # and nothing of it still holds the anchor; a supervisor that stopped before
        # it ran removes it here, under the same rule.
        if not in_use(folder / "anchor"):
            remove_command_folder(request["command"].get("_temporary"))
        os.close(inherited_fd)
        for fd in request["command"].get("_owned_fds", ()):
            os.close(fd)
        if request.get("scratch_fd") is not None:
            os.close(request["scratch_fd"])
            from .sandbox import cleanup_scratch

            cleanup_scratch(Path(request["scratch"]))


async def supervise_job(store: JobStore, folder: Path, request: dict, info: dict, confirm_fd):
    meta = folder / "meta.json"

    def record(**fields) -> bool:
        if fields.get("active") is False:
            # A refusal or cancellation before launch also ends the job.
            fields.setdefault("ended_ms", time.time_ns() // 1_000_000)
        info.update(fields)
        try:
            save_json(meta, info)
            return True
        except (OSError, GearFifthError):
            return False

    # What finds the job's processes if this supervisor is stopped (see
    # leftovers.Owner), recorded before the command starts: its marker, and the
    # anchor that its processes inherit, unless they live in a PID namespace of
    # their own, which ends with this supervisor.
    command, marker = dict(request["command"]), leftovers.Marker()
    anchor, anchor_fd = None, None
    if not command.get("_own_pid_namespace"):
        anchor_fd = os.open(
            folder / "anchor",
            os.O_RDONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
            0o600,
        )
        # The offset belongs to this open file, which the command's processes
        # share; a process that opens the file by name gets its own, at 0.
        offset = os.lseek(anchor_fd, secrets.randbelow(2**31 - 1) + 1, os.SEEK_SET)
        held = os.fstat(anchor_fd)
        anchor = (anchor_fd, held.st_dev, held.st_ino, offset)
        # A shared lock on this open file, kept by every process that inherits it:
        # while one lives, a look knows that something of the job still runs
        # (sandbox.in_use), and nothing of the job's is removed.
        fcntl.flock(anchor_fd, fcntl.LOCK_SH)
        command["_pass_fds"] = [*command.get("_pass_fds", ()), anchor_fd]
        # Its temporary folder goes only once nothing holds the anchor (run()).
        command["_anchor"] = str(folder / "anchor")
    # The sandbox folder, held for the job's own processes as well: a session that
    # ends removes it only once nothing holds its lease (sandbox.cleanup_scratch).
    # In a PID namespace of its own the command's processes end with this
    # supervisor, which holds it until then; bubblewrap passes the session's.
    scratch_fd = None
    if request.get("scratch") and not command.get("_own_pid_namespace"):
        scratch_fd = os.open(
            Path(request["scratch"]) / "lease", os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC
        )
        fcntl.flock(scratch_fd, fcntl.LOCK_SH)
        command["_pass_fds"] = [*command["_pass_fds"], scratch_fd]
    kept = [fd for fd in (anchor_fd, scratch_fd) if fd is not None]

    def let_go() -> None:
        # The command holds them once it started; until then only this process does.
        while kept:
            os.close(kept.pop())

    try:
        await _supervise_command(
            store, folder, request, info, confirm_fd, command, marker, anchor, let_go, record
        )
    finally:
        let_go()


async def _supervise_command(
    store, folder, request, info, confirm_fd, command, marker, anchor, let_go, record
):
    """supervise_job from its record of the owner on; let_go gives up this process's
    hold on the anchor and the sandbox folder once the command holds them."""
    identifier = request["id"]
    owner = leftovers.Owner(token=marker.token, anchor=anchor)
    # The sandbox folder too, which is removed once the job is found ended.
    # A PID namespace of its own (bubblewrap) ends with this supervisor, and every
    # process of the command with it: a look that finds the supervisor gone knows so.
    ends = bool(command.get("_own_pid_namespace"))
    if not record(
        owner=owner.as_dict(),
        scratch=request.get("scratch"),
        ends_with_supervisor=ends,
        prepared=True,
    ):
        os.close(confirm_fd)  # The start waits for "prepared" in vain and gives up.
        return
    if not confirmed(confirm_fd):
        record(
            state="failed",
            active=False,
            error="The command did not run: the start of this job was not confirmed",
        )
        return
    if (folder / "stop").exists():
        record(
            state="cancelled",
            active=False,
            stop_requested=True,
            error="Stopped before its command ran; the command did not run",
        )
        return
    try:
        capture = store.logs.begin(identifier)
    except (OSError, GearFifthError) as error:
        message = getattr(error, "message", None) or str(error)
        record(state="failed", active=False, error=f"The command did not run: {message}")
        return
    # "running" is recorded before the command runs, so that a record still
    # "starting" proves it never ran; a job that cannot record it does not run.
    if not record(state="running", log_id=capture.id):
        with contextlib.suppress(OSError, GearFifthError):
            capture.finish(None)
        return
    cancel = asyncio.Event()

    def started(pid: int) -> None:
        # The command's own process, told apart from a later one with its ID.
        # This must not raise: the command runs already, and run() supervises it.
        scanner, start, boot = leftovers.default_scanner(), None, None
        if scanner is not None:
            with contextlib.suppress(Exception):
                start, boot = scanner.started(pid), scanner.boot()
        known = dataclasses.replace(owner, pid=pid, start=start, boot=boot)
        record(owner=known.as_dict(), started_ms=time.time_ns() // 1_000_000)
        let_go()

    async def monitor():
        while True:
            if (folder / "stop").exists():
                info["stop_requested"] = True
                cancel.set()
            # A full or unwritable disk must not end the watch for a stop: the
            # log says what it could not keep (Recording.append).
            with contextlib.suppress(OSError, GearFifthError):
                capture.publish()
            await asyncio.sleep(0.2)

    watcher = asyncio.create_task(monitor())
    outcome = None
    try:
        outcome = await run(
            command,
            request["limits"],
            cancel,
            recording=capture,
            marker=marker,
            started=started,
        )
        info.update(
            state="cancelled"
            if outcome["cancelled"]
            else "timed_out"
            if outcome["timed_out"]
            else "exited",
            exit_code=outcome["exit_code"],
            active=False,
        )
        counts = reported_counts(request.get("test_runner"), outcome)
        if counts:
            info["test_counts"] = counts
    except BaseException as error:
        info.update(state="failed", active=False, error=str(error))
    finally:
        # Timestamp the command outcome before finishing its output log.
        info["ended_ms"] = time.time_ns() // 1_000_000
        watcher.cancel()
        await asyncio.gather(watcher, return_exceptions=True)
        # Closing the log ends with a prune under the lock that every command's
        # log in this workspace shares, so it fails while another command opens
        # or closes its own. The job's outcome is recorded all the same:
        # unrecorded, it would read as unknown. A log left unfinished says so.
        with contextlib.suppress(OSError, GearFifthError):
            capture.finish(outcome)
        # On a full disk the record stays "running", which a look then reports as
        # ended with an unknown outcome; the clean-up after it still happens.
        record()


if __name__ == "__main__":
    asyncio.run(supervise(Path(sys.argv[1]), *(int(word) for word in sys.argv[2:5])))
