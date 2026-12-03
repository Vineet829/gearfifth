"""Bounded POSIX subprocess execution with process-group cancellation."""

from __future__ import annotations

import asyncio
import codecs
import contextlib
import os
import signal
import sys
import threading
import time
from collections.abc import Iterable, Mapping
from pathlib import Path

from ..protocol import GearFifthError
from ..providers.presets import PRESET_KEY_VARIABLES
from ..tasks import wait_for_task
from . import leftovers
from .sandbox import in_use, remove_command_folder

ENVIRONMENT = ("PATH", "HOME", "TMPDIR", "LANG", "LC_ALL", "LC_CTYPE", "TERM", "USER", "LOGNAME")
# Key variables of the built-in providers and of every model server preset, whichever
# model is configured; a configured api_key_env joins them.
PROVIDER_KEY_VARIABLES = frozenset({"ANTHROPIC_API_KEY", "OPENAI_API_KEY"}) | PRESET_KEY_VARIABLES


def default_backend() -> str | None:
    """Return the platform candidate; Executor.probe verifies actual availability."""
    return {"darwin": "seatbelt", "linux": "bubblewrap"}.get(sys.platform)


def sandbox_isolation(enforcement: dict) -> dict:
    """The isolation that Sandbox mode runs commands in, given the one it starts from.

    OS isolation is kept as it is: the sandbox that --sandbox or the user's
    configuration chose, read-only or workspace writes, with its network setting.
    Otherwise it is workspace isolation on this platform's backend with the network
    on. Executor.probe still decides whether this computer can provide it.
    """
    if enforcement.get("kind") == "os":
        return dict(enforcement)
    backend = default_backend()
    if backend is None:
        raise GearFifthError(
            "isolation_unavailable",
            "this system has no supported sandbox (macOS Seatbelt or Linux bubblewrap)",
        )
    return {"kind": "os", "backend": backend, "fs": "workspace_write", "network": True}


def passed_variables(config: Mapping) -> tuple[str, ...]:
    """Names from the user's ``[shell] pass_env``, never a model provider credential.

    Configuration refuses such names already; this check also covers an
    ``api_key_env`` chosen later on the command line and embedders that build
    the configuration themselves.
    """
    from ..providers.registry import credential_variables

    blocked = PROVIDER_KEY_VARIABLES | {config.get("api_key_env")}
    if isinstance(config.get("model"), Mapping):
        blocked |= credential_variables(config)
    names = (config.get("shell") or {}).get("pass_env") or ()
    return tuple(name for name in names if name not in blocked)


def credential_names(variables: str | Iterable[str] | None) -> frozenset[str]:
    """One model credential variable, or several, as a set of names."""
    if variables is None:
        return frozenset()
    if isinstance(variables, str):
        return frozenset({variables})
    return frozenset(name for name in variables if name)


def environment(pass_env: Iterable[str] = ()) -> dict[str, str]:
    """The allowlisted environment for commands, hooks and language servers."""
    result = {key: os.environ[key] for key in (*ENVIRONMENT, *pass_env) if key in os.environ}
    result.setdefault("PATH", "/usr/bin:/bin")
    return result


def own_environment() -> Path | None:
    """Gear Fifth's own virtual environment, made for Gear Fifth alone, if it runs from one.

    That is the ``.venv`` of the checkout it runs from, or the environment that uv
    made for it: ``uv tool install`` writes its receipt there, and ``uvx`` keeps
    its environments in uv's cache. ``uvx`` and ``uv tool run`` put that
    environment's bin folder first on PATH. It holds Gear Fifth's Python and
    packages. Gear Fifth that runs from another environment, such as a project's
    own, has none.
    """
    if sys.prefix == sys.base_prefix:
        return None
    prefix = Path(os.path.realpath(sys.prefix))
    source = Path(__file__).resolve().parents[2]  # CHECKOUT/src
    if source.name == "src" and prefix.parent == source.parent:
        return prefix
    if (prefix / "uv-receipt.toml").is_file():
        return prefix
    if prefix.parent.name == "archive-v0" and (prefix.parent.parent / "CACHEDIR.TAG").is_file():
        return prefix
    return None


def without_own_environment(
    env: Mapping[str, str], workspace: Path | str, own: Path | None = None
) -> dict[str, str]:
    """The environment for a process started for the workspace, without Gear Fifth's own.

    Activating Gear Fifth's environment (``own``), or adding its bin folder to
    PATH, puts Gear Fifth's Python and its test and lint tools ahead of the
    user's. Commands, hooks, language and MCP servers started for the workspace
    must find the tools the workspace uses instead, so that folder is left out
    of PATH and a VIRTUAL_ENV that names it is dropped. In the folder that holds
    the environment (Gear Fifth's checkout) and in its subfolders, the
    environment is unchanged.
    """
    own = own if own is not None else own_environment()
    if own is None:
        return dict(env)
    scripts = Path(os.path.realpath(Path(own) / "bin"))
    own = Path(os.path.realpath(own))
    if Path(os.path.realpath(workspace)).is_relative_to(own.parent):
        return dict(env)

    def is_own(entry: str, folder: Path) -> bool:
        return os.path.isabs(entry) and Path(os.path.realpath(entry)) == folder

    result = dict(env)
    if "PATH" in result:
        entries = result["PATH"].split(os.pathsep)
        kept = [entry for entry in entries if not is_own(entry, scripts)]
        if len(kept) != len(entries):
            result["PATH"] = os.pathsep.join(kept) or "/usr/bin:/bin"
    if is_own(result.get("VIRTUAL_ENV", ""), own):
        del result["VIRTUAL_ENV"]
    return result


def withheld_count(pass_env: Iterable[str] = ()) -> int:
    """How many of Gear Fifth's own environment variables commands do not receive."""
    return len(set(os.environ) - set(environment(pass_env)))


class Preview:
    def __init__(self, limit: int):
        self.limit, self.total = limit, 0
        self.head, self.tail = bytearray(), bytearray()

    def append(self, data: bytes) -> None:
        self.total += len(data)
        count = min(len(data), max(0, (self.limit + 1) // 2 - len(self.head)))
        self.head.extend(data[:count])
        self.tail.extend(data[count:])
        excess = len(self.tail) - self.limit // 2
        if excess > 0:
            del self.tail[:excess]

    def text(self) -> str:
        omitted = self.total - len(self.head) - len(self.tail)
        middle = b"\n[output truncated]\n" if omitted else b""
        return (self.head + middle + self.tail).decode("utf-8", errors="replace")


def kill_group(pid: int) -> None:
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(pid, signal.SIGKILL)


# Process groups of commands that run now or are being cleaned up, each with the
# marker of its run. A forced quit skips the normal stop, so it stops these itself,
# with whatever they left running, before Gear Fifth exits.
_running_groups: dict[int, leftovers.Marker] = {}


def stop_running_commands() -> list[int]:
    """Kill every command group this process still runs, and every process those
    commands left running; for a forced quit. Returns the IDs of processes that
    could not be stopped."""
    running = []
    for pid, marker in list(_running_groups.items()):
        kill_group(pid)
        _running_groups.pop(pid, None)
        running += leftovers.stop(marker, pid, timeout=0.5).running
    return running


async def run(
    command: dict,
    limits: dict,
    cancel: asyncio.Event | None = None,
    emit=None,
    recording=None,
    *,
    marker: leftovers.Marker | None = None,
    started=None,
) -> dict:
    """Run a command to its end; ``marker`` is the run's own, which run closes, and
    ``started`` is called with the command's process ID as soon as it exists."""
    if os.name != "posix":
        raise GearFifthError(
            "isolation_unavailable", "Command execution currently requires POSIX process groups"
        )
    cancel = cancel or asyncio.Event()
    if cancel.is_set():
        raise GearFifthError("cancelled", "Cancelled before command execution")
    start = time.monotonic()
    # Everything the command starts inherits this marker, so that what it leaves
    # running can be found and stopped when it ends; see leftovers.py.
    try:
        marker = marker or leftovers.Marker()
    except OSError as error:
        raise GearFifthError("io", f"Cannot launch command: {error}") from error
    # A command in a PID namespace of its own gets the variable only: inside a
    # sandbox, it could hand the descriptor to a process outside, which the stop
    # would then end. Others also get the descriptors of the runs this Gear Fifth
    # is inside, so that they end with those runs too.
    descriptor = (
        () if command.get("_own_pid_namespace") else (marker.descriptor, *leftovers.inherited()[1])
    )
    try:
        process = await asyncio.create_subprocess_exec(
            command["program"],
            *command["args"],
            cwd=command["cwd"],
            env=marker.environment(command["env"], descriptor),
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            start_new_session=True,
            pass_fds=(*command.get("_pass_fds", ()), *descriptor),
        )
    except BaseException as error:
        marker.close()
        if isinstance(error, OSError):
            raise GearFifthError("io", f"Cannot launch command: {error}") from error
        raise
    marker.launched()
    _running_groups[process.pid] = marker
    if started is not None:
        started(process.pid)

    def stop_group():
        kill_group(process.pid)

    maximum = limits["max_output_bytes"]
    previews = {name: Preview(maximum // 2) for name in ("stdout", "stderr")}
    emitted = {"stdout": 0, "stderr": 0}
    event_count = {"stdout": 0, "stderr": 0}
    live_budget = min(maximum, 16 * 1024)
    # Whether the live preview ends at the start of a line.
    line_start = [True]

    async def pump(name, pipe):
        decoder = codecs.getincrementaldecoder("utf-8")("replace")
        while data := await pipe.read(8192):
            previews[name].append(data)
            if recording is not None:
                recording.append(name, data)
            if emit is not None and emitted[name] < live_budget and event_count[name] < 256:
                text = decoder.decode(data[: live_budget - emitted[name]])
                emitted[name] += len(data)
                if text:
                    event_count[name] += 1
                    line_start[0] = text.endswith("\n")
                    await emit({"type": "tool_output_delta", "stream": name, "chunk": text})
                if emitted[name] >= live_budget or event_count[name] >= 256:
                    await emit(
                        {
                            "type": "tool_output_delta",
                            "stream": name,
                            "chunk": "\n[live preview limited; final output is in /details]\n",
                        }
                    )
                    line_start[0] = True

    readers = [asyncio.create_task(pump(name, getattr(process, name))) for name in previews]

    async def process_exited():
        # asyncio's process.wait() may wait for inherited pipe handles as well.
        # Observe the child exit separately, then kill descendants and drain pipes.
        while process.returncode is None:
            await asyncio.sleep(0.005)
        return process.returncode

    waiter = asyncio.create_task(process_exited())
    stopper = asyncio.create_task(cancel.wait())
    timed_out = cancelled = False
    capture_complete = True
    left = leftovers.Leftovers()
    try:
        done, _ = await asyncio.wait(
            [waiter, stopper],
            timeout=limits["timeout_ms"] / 1000,
            return_when=asyncio.FIRST_COMPLETED,
        )
        cancelled = stopper in done
        timed_out = not done
        # Always kill remaining descendants, including children retaining pipe handles.
        stop_group()
        await asyncio.wait_for(waiter, 3)
        # Then whatever left the group but still carries this run's marker.
        left = await asyncio.to_thread(leftovers.stop, marker, process.pid)
        try:
            await asyncio.wait_for(asyncio.gather(*readers), 2)
        except asyncio.TimeoutError:
            capture_complete = False
    except BaseException:
        stop_group()
        # Stop what the command left running before anything is awaited: another
        # cancellation that arrives during the wait below must not skip this.
        leftovers.stop(marker, process.pid, timeout=0.5)
        with contextlib.suppress(Exception, asyncio.CancelledError):
            await asyncio.wait_for(process.wait(), 3)
        raise
    finally:
        _running_groups.pop(process.pid, None)
        marker.close()
        # The command's own temporary folder in the sandbox goes with it, unless a
        # process of a background job still holds the job's anchor: it may still
        # write there. That folder goes with the sandbox folder (cleanup_scratch).
        if not (command.get("_anchor") and in_use(Path(command["_anchor"]))):
            remove_command_folder(command.get("_temporary"))
        stopper.cancel()
        for task in readers:
            if not task.done():
                task.cancel()
        await asyncio.gather(stopper, *readers, return_exceptions=True)
    stderr = previews["stderr"].text()
    if left:
        stderr += ("\n" if stderr and not stderr.endswith("\n") else "") + left.note() + "\n"
    if left.running and emit is not None:
        line = ("" if line_start[0] else "\n") + left.warning() + "\n"
        await emit({"type": "tool_output_delta", "stream": "stderr", "chunk": line})
    code = process.returncode
    return {
        "exit_code": code if code is not None and code >= 0 else None,
        "signal": -code if code is not None and code < 0 else None,
        "stdout": previews["stdout"].text(),
        "stderr": stderr,
        "left_running": left.as_dict(),
        "truncated": any(p.total > p.limit for p in previews.values()) or not capture_complete,
        "stdout_discarded_bytes": max(0, previews["stdout"].total - previews["stdout"].limit),
        "stderr_discarded_bytes": max(0, previews["stderr"].total - previews["stderr"].limit),
        "timed_out": timed_out,
        "cancelled": cancelled,
        "duration_ms": int((time.monotonic() - start) * 1000),
        "capture_complete": capture_complete,
    }


class Executor:
    def __init__(self, workspace: Path, enforcement: dict | None = None):
        self.workspace = Path(workspace).resolve(strict=True)
        self.enforcement = enforcement or {"kind": "host"}
        self.sandbox = None
        if self.enforcement.get("kind") == "os":
            backend = self.enforcement.get("backend")
            if backend == "seatbelt":
                from .seatbelt import Seatbelt

                self.sandbox = Seatbelt(self.workspace, self.enforcement)
            elif backend == "bubblewrap":
                from .bubblewrap import Bubblewrap

                self.sandbox = Bubblewrap(self.workspace, self.enforcement)
            else:
                raise GearFifthError(
                    "isolation_unavailable", "Requested OS isolation backend is unavailable"
                )

    def prepare_command(self, command: dict) -> dict:
        if "env" in command:
            command = {**command, "env": without_own_environment(command["env"], self.workspace)}
        return self.sandbox.prepare(command) if self.sandbox else command

    def detach(self, command: dict, cancel=None) -> dict:
        """Internal synchronous wrapping; callers must release owned descriptors."""
        if self.enforcement.get("backend") == "bubblewrap" and self.sandbox:
            return self.sandbox.wrap(command, cancel)
        return self.sandbox.wrap(command) if self.sandbox else command

    @staticmethod
    def release(command: dict) -> None:
        for fd in command.pop("_owned_fds", ()):
            os.close(fd)

    @contextlib.asynccontextmanager
    async def launch(self, command: dict, cancel=None):
        """Keep mount descriptors alive until the subprocess inherits them.

        Namespace preparation is bounded and runs off the event loop. Cancelling
        the caller joins preparation and closes its descriptors before returning.
        """
        stop = threading.Event()

        class Cancellation:
            def is_set(self):
                return stop.is_set() or (cancel is not None and cancel.is_set())

        worker = asyncio.create_task(asyncio.to_thread(self.detach, command, Cancellation()))
        wrapped = None
        started = False
        try:
            try:
                wrapped = await wait_for_task(worker)
            except asyncio.CancelledError:
                stop.set()
                with contextlib.suppress(Exception):
                    wrapped = await worker
                raise
            except OSError as error:
                raise GearFifthError(
                    "isolation_unavailable", f"Cannot prepare command isolation: {error}"
                ) from error
            yield wrapped
            started = True
        finally:
            if wrapped is not None:
                self.release(wrapped)
                # Nothing started with this sandboxed run, so nothing else removes
                # its temporary folder; one that started is removed by execution.run.
                if not started:
                    remove_command_folder(wrapped.get("_temporary"))

    def close(self) -> None:
        if self.sandbox:
            self.sandbox.close()

    def adopt(self, other: Executor) -> None:
        """Run every command prepared from now on with other's isolation; other is used up.

        This object stays the same, so hooks and language servers that hold it
        follow the change. Commands prepared before it carry the old enforcement,
        which policy no longer accepts. Background jobs keep the isolation they
        started with: each holds its own lease on its sandbox's scratch folder, so
        closing the old sandbox here leaves that folder until the job ends.
        """
        if other.workspace != self.workspace:
            raise GearFifthError("invalid_arguments", "Isolation belongs to another workspace")
        previous = self.sandbox
        self.enforcement, self.sandbox = other.enforcement, other.sandbox
        other.sandbox = None
        if previous is not None:
            previous.close()

    async def probe(self) -> None:
        if self.sandbox:
            command = self.prepare_command(
                {"program": "/usr/bin/true", "args": [], "cwd": str(self.workspace), "env": {}}
            )
            outcome = await self.run(command, {"timeout_ms": 3000, "max_output_bytes": 4096})
            if outcome["exit_code"] != 0:
                raise GearFifthError(
                    "isolation_unavailable",
                    f"{self.enforcement['backend']} self-check failed: {outcome['stderr']}",
                )

    async def run(
        self, command: dict, limits: dict, cancel=None, emit=None, recording=None
    ) -> dict:
        async with self.launch(command, cancel) as wrapped:
            return await run(wrapped, limits, cancel, emit, recording)
