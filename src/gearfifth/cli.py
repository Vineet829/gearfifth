"""Gear Fifth's local CLI; execution and conversation policy live in the reusable core."""

from __future__ import annotations

# Before any other import, so that no file opened as Gear Fifth starts takes the number
# of a standard stream that was closed at start.
from gearfifth import standard_streams  # noqa: F401

# isort: split
import argparse
import asyncio
import json
import os
import shlex
import signal
import sys
import time
from contextlib import nullcontext
from functools import partial
from pathlib import Path

from gearfifth import platform_check  # noqa: F401 - stops on native Windows first

from . import export
from .cli_arguments import (
    LOCAL_COMMANDS,
    MCP_ACTIONS,
    NEEDS_AN_ID,
    RENAMED_COMMANDS,
    SESSION_COMMANDS,
    WORKSPACE_EXAMPLE,
    command_help,
    guess_command,
    help_request,
    moved_session_command,
    parser,
    reject_mistyped_command,
    reject_slash_command,
    renamed_line,
    split_command,
    validate_command,
)
from .config import HELPERS_FLAG, load_config
from .crash import record_crash
from .instructions import load_instructions
from .mcp import McpTool
from .memory import MemoryStore
from .model_roles import selected_model
from .modes import say_once
from .policy import approval_mode
from .presentation import Presenter, approval_line, sanitize, show_welcome
from .presentation import show_status as show_status
from .protocol import STOPPED_TASK, GearFifthError
from .providers import create_provider, no_model_message
from .runtime import RuntimeFactories, open_runtime
from .runtime_settings import (
    TimelineTransport,
    check_workspace_scope,
    existing_workspace,
    fork_prefix,
    new_session_config,
    refused_scope,
    selected_session,
    sessions,
)
from .runtime_settings import resumed_config as restore_config
from .session import (
    Session,
    delete_session,
    last_task_stopped,
    load,
    nothing_saved,
    remove_stale_starts,
    resolve_session_id,
    task_overview,
)
from .session_recap import fork_origin, recap, task_title
from .skills import load_skills
from .terminal import Terminal, command_during_task, whole_write_streams
from .terminal_style import conversation_columns, terminal_columns
from .tools import ToolRegistry


def invalid(message: str) -> GearFifthError:
    return GearFifthError("invalid_arguments", message)


def resumed_config(args, workspace: Path, events: list[dict], **options) -> dict:
    return restore_config(args, workspace, events, loader=load_config, **options)


def launcher() -> list[str]:
    """The words that start Gear Fifth again, for the commands shown at exit."""
    try:
        prefix = json.loads(os.environ.get("GEARFIFTH_RESUME_PREFIX", '["gearfifth"]'))
        if (
            not isinstance(prefix, list)
            or not prefix
            or not all(isinstance(x, str) and x for x in prefix)
        ):
            raise ValueError
    except (ValueError, TypeError):
        prefix = ["gearfifth"]
    return prefix


def resume_command(session_id: str) -> str:
    return sanitize(shlex.join([*launcher(), "--resume", session_id]), exact=True)


def running_jobs(home: Path, workspace: Path) -> list[str]:
    """One line for each background job of this workspace that is still running,
    with the command that stops it."""
    from .execution.jobs import JobStore

    try:
        jobs = JobStore(home, workspace).active()
        here = Path.cwd().resolve() == workspace.resolve()
    except (GearFifthError, OSError):
        return []
    lines = []
    for job in jobs:
        words = [*launcher(), "jobs", job["id"], "--stop"]
        if not here:
            words += ["--workspace", str(workspace)]
        command = " ".join(str(job.get("command") or "").split())
        if len(command) > 60:
            command = command[:59] + "…"
        lines.append(
            f"Background job {job['id']} is still running: {sanitize(command, exact=True)} · "
            f"stop it with: {sanitize(shlex.join(words), exact=True)}"
        )
    return lines


def skipped_notice(line: str) -> None:
    print(f"Gear Fifth: {line}", file=sys.stderr)


def key_store_notices() -> None:
    """Say, once each, what the file of saved keys changed while a command read it,
    such as access it removed. A session that opens says them itself."""
    from .credentials import take_notices

    for notice in take_notices():
        skipped_notice(sanitize(notice))


async def start_folder(args, workspace: Path, home: Path, task, config) -> Path | None:
    """The folder a new session works in, or None when the user says no.

    A home, root, wider or protected start folder is refused, as open_runtime
    refuses it. In a terminal Gear Fifth says what working there means and asks
    whether to work there; yes counts as choosing the folder with --workspace, so
    the session starts with the same warning. Elsewhere a missing model is still
    reported first.
    """
    home = home.resolve()
    try:
        check_workspace_scope(workspace, home, explicit=args.workspace is not None)
        return workspace
    except GearFifthError as error:
        if args.json or task or not (sys.stdin.isatty() and sys.stdout.isatty()):
            if not config["model"]["model"].strip():
                return workspace
            raise invalid(f"{error.message}. For example: {WORKSPACE_EXAMPLE}") from None
    from .first_start import say_line
    from .terminal import yes_or_no

    protected = refused_scope(workspace, home)[1]
    here = short_path(str(workspace), home)
    if protected is not None:
        where = (
            "a protected folder"
            if protected == workspace
            else f"inside the protected folder {short_path(str(protected), home)}"
        )
        say_line(f"You are in {here}, {where}.")
        say_line("Gear Fifth's file tools and commands refuse every path in it.")
    else:
        if workspace == home:
            where = "your home folder"
        elif workspace == Path(workspace.anchor):
            where = "the top folder, /"
        else:
            where = f"{here}, above your home folder"
        say_line(f"You are in {where}. Gear Fifth can read the files in it without asking.")
        sandbox = getattr(args, "sandbox", None)
        mode = approval_mode(
            config.get("approval", "remember"), config.get("enforcement", {"kind": "host"})
        )
        if sandbox not in {None, "off"}:
            mode = "sandbox"
        elif args.auto or sandbox == "off" and mode == "sandbox":
            mode = "auto" if args.auto or config.get("approval") == "auto" else "ask"
        say_line(
            {
                "auto": "Auto asks about destructive or unknown actions. Builds and tests "
                "can reach any file you can.",
                "sandbox": "On Sandbox, commands run without asking inside the sandbox; "
                "keys and credentials stay closed.",
                "ask": "Changes and commands still ask first; keys and credentials stay closed.",
            }[mode]
        )
    if not await yes_or_no("Work in this folder? [Y/n] "):
        say_line("Not started. cd into a folder first, or run: gearfifth --workspace FOLDER")
        return None
    args.workspace = workspace
    return workspace


def short_path(path: str, home: Path) -> str:
    try:
        inside = Path(path).relative_to(home)
    except ValueError:
        return sanitize(path, exact=True)
    return sanitize("~" if inside == Path() else f"~/{inside}", exact=True)


def session_list(entries: list[dict], damaged: list[dict], workspace: Path, home: Path) -> str:
    """Saved sessions grouped by folder, this folder's first; each group newest first."""
    if not entries and not damaged:
        return "No saved sessions."
    # Fit a terminal; a file or pipe gets a fixed width so titles stay readable.
    width = terminal_columns(sys.stdout) if sys.stdout.isatty() else 120
    folders: dict[str, list[dict]] = {str(workspace): []}
    for row in entries:
        folders.setdefault(row["workspace"], []).append(row)
    identifier = max((len(row["id"]) for row in entries), default=0)
    counts = {
        row["id"]: f"{row['tasks']} task{'s' if row['tasks'] != 1 else ''}" for row in entries
    }
    count = max((len(text) for text in counts.values()), default=0)
    lines = []
    for folder, rows in folders.items():
        here = folder == str(workspace)
        if not rows and not here:
            continue
        if lines:
            lines.append("")
        label = short_path(folder, home)
        lines.append(f"{label} (this folder)" if here else label)
        if not rows:
            lines.append("  No saved sessions for this folder.")
        for row in rows:
            active = time.strftime("%Y-%m-%d %H:%M", time.localtime(row["modified_ms"] / 1000))
            prefix = f"  {row['id']:<{identifier}}  {active}  {counts[row['id']]:<{count}}  "
            title = (
                task_title(row["first_task"], width - len(prefix))
                if row["first_task"] is not None
                else "(no tasks yet)"
            )
            lines.append(sanitize(prefix, exact=True) + title)
    if damaged:
        lines += ["", "Sessions that cannot be loaded"]
        lines += [
            sanitize(f"  {row['id']}  damaged: {row['error']}", exact=True) for row in damaged
        ]
    if entries:
        lines += [
            "",
            # Each line fits 80 columns.
            "The session active last is listed first; times of last activity are local.",
            "Continue one with: gearfifth --resume ID (its first characters are enough)",
        ]
    return "\n".join(lines)


def write_export(path: Path, text: str) -> None:
    """Write an export to a new private file; an existing file is never replaced."""
    shown = sanitize(str(path), exact=True)
    try:
        export.create_file(path, text)
    except FileExistsError:
        raise GearFifthError(
            "invalid_arguments",
            f"{shown} already exists; choose a new file name (export never replaces a file)",
        ) from None
    except OSError as error:
        raise GearFifthError("io", f"Cannot write {shown}: {error.strerror or error}") from error


async def local_command(args, command: str, words: list[str], workspace: Path, home: Path) -> int:
    directory = home / ".gearfifth/sessions"
    if command == "connect":
        from .connect_command import run_connect

        try:
            return await run_connect(args, words, workspace, home)
        finally:
            key_store_notices()
    if command == "models":
        from .models_command import models_report, models_text

        report = await models_report(load_config(workspace, home=home))
        print(json.dumps(report, ensure_ascii=True) if args.json else sanitize(models_text(report)))
        key_store_notices()
        return 0
    if command == "plugins":
        from .plugin_commands import run_plugin_command
        from .plugins import PluginStore

        result = run_plugin_command(PluginStore(home, workspace), words)
        print(
            json.dumps(result, ensure_ascii=True)
            if args.json
            else sanitize(json.dumps(result, indent=2))
        )
        return 0
    if command == "sessions":
        if args.usage is not None:
            from .project_usage import project_usage, usage_text

            report = project_usage(directory, workspace, args.usage)
            print(json.dumps(report) if args.json else sanitize(usage_text(report)))
            return 0
        listed = sessions(directory, include_damaged=True)
        entries = [row for row in listed if "error" not in row]
        damaged = [row for row in listed if "error" in row]
        if args.delete or args.prune is not None:
            if args.prune is not None and not args.yes:
                raise invalid("Session removal needs --yes after reviewing the session list")
            if args.prune is not None and args.prune < 0:
                raise invalid("--prune must be a nonnegative number of days")
            identifiers = (
                [resolve_session_id(directory, args.delete)]
                if args.delete
                else [
                    row["id"]
                    # A log with no saved event holds nothing to keep.
                    for row in entries + [row for row in damaged if row.get("empty")]
                    if row["modified_ms"] < (time.time() - args.prune * 86400) * 1000
                ]
            )
            for identifier in identifiers:
                delete_session(directory, identifier)
            if args.prune is not None:
                remove_stale_starts(directory, (time.time() - args.prune * 86400) * 1000)
            print(
                json.dumps({"deleted": identifiers})
                if args.json
                else f"Removed {len(identifiers)} session(s)."
            )
        else:
            for row in entries:
                row["tasks"], row["first_task"] = task_overview(directory / f"{row['id']}.jsonl")
            print(
                json.dumps({"sessions": entries, **({"damaged": damaged} if damaged else {})})
                if args.json
                else session_list(entries, damaged, workspace, home)
            )
        return 0
    if command == "export":
        identifier = selected_session(
            directory,
            workspace,
            resolve_session_id(directory, words[0]) if words else None,
            skipped_notice,
        )
        loaded = load(directory / f"{identifier}.jsonl")
        events = loaded["events"]
        if loaded["partial_tail"]:
            print(
                "Gear Fifth: the last line of this session log is incomplete or damaged; "
                "exporting the events before it",
                file=sys.stderr,
            )
        if args.tool_step is not None or args.format == "trace":
            text = export.tool_trace(identifier, events, args.tool_step)
        else:
            text = export.jsonl(events) if args.format == "jsonl" else export.markdown(events)
        if args.output:
            write_export(args.output, text)
            print(
                f"Exported session {identifier} to {sanitize(str(args.output), exact=True)}",
                file=sys.stderr,
            )
        else:
            print(text, end="")
        return 0
    if command == "jobs":
        from .execution.jobs import JobStore

        store = JobStore(home, workspace)
        if not words:
            packet = {"jobs": store.list()}
        elif args.forget:
            store.forget(words[0])
            packet = {"forgotten": words[0]}
        else:
            job = store.stop(words[0]) if args.stop else store.get(words[0])
            packet = {"job": job}
            try:
                packet["output"] = store.read_output(
                    words[0], args.stream or "stdout", args.offset or 0
                )
            except GearFifthError as error:
                packet["output_error"] = error.message
        print(
            json.dumps(packet, ensure_ascii=True)
            if args.json
            else sanitize(json.dumps(packet, indent=2))
        )
        return 0
    raise invalid("Unknown local command")


def current_folder() -> Path:
    try:
        return Path.cwd()
    except FileNotFoundError:
        raise invalid(
            "The current folder no longer exists: it was deleted or moved. "
            "cd into a folder, or start with --workspace FOLDER."
        ) from None
    except PermissionError:
        raise invalid(
            "The current folder cannot be read. cd into a folder you can read, "
            "or start with --workspace FOLDER."
        ) from None


def home_folder() -> Path:
    """The home folder, with the state folder Gear Fifth keeps there, checked."""
    value = os.environ.get("HOME")
    if value is not None and not os.path.isabs(value):
        raise invalid(f"HOME is {value!r}, not a folder. Set HOME to your home folder.")
    home = Path.home()
    if not home.is_dir():
        raise invalid(f"The home folder {home} does not exist. Set HOME to your home folder.")
    state = home / ".gearfifth"
    for folder in (state, state / "sessions"):
        if os.path.lexists(folder) and not folder.is_dir():
            raise invalid(
                f"{folder} is not a folder. Move it away, and Gear Fifth makes the folder again."
            )
    if not state.is_dir() and not os.access(home, os.W_OK | os.X_OK):
        raise invalid(
            f"Gear Fifth cannot create its folder {state}: {home} cannot be written. "
            "Make it writable, or set HOME to a folder you can write."
        )
    for path, mode in (
        (state, os.R_OK | os.W_OK | os.X_OK),
        (state / "sessions", os.W_OK | os.X_OK),
        (state / "config.toml", os.R_OK),
    ):
        if path.exists() and not os.access(path, mode):
            raise invalid(
                f"Gear Fifth cannot use {path}: permission denied. Give it back to your "
                f"user, for example: chmod {700 if path.is_dir() else 600} {shlex.quote(str(path))}"
            )
    return home


def plain_os_error(error: OSError) -> str:
    """What an operating system error says, and where, without its number."""
    text = error.strerror or str(error)
    names = [name for name in (error.filename, error.filename2) if name is not None]
    return text + "".join(f": {os.fsdecode(name)}" for name in names)


def flush_standard_streams() -> None:
    """Flush standard output and error before the interpreter does as it exits. One that
    cannot take what is left, such as a closed pipe or a descriptor that cannot be
    written, is pointed at /dev/null, so that exiting neither fails nor shows a Python
    error after Gear Fifth's own line."""
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.flush()
        except OSError:
            try:
                with open(os.devnull, "w") as sink:
                    os.dup2(sink.fileno(), stream.fileno())
            except (OSError, ValueError):
                pass
        except (AttributeError, ValueError):
            pass  # None, or already closed: the interpreter does not flush it either


def keyboard_stops(args) -> None:
    """Ctrl-C works at the keyboard however Gear Fifth was started.

    A program started from a script or as a background job of one inherits Ctrl-C's
    signal as ignored, and Python then never sees the key. A session or the questions
    of connect on a terminal are answered at the keyboard, so Ctrl-C is
    taken back for them. A task given on the command line keeps what its starter
    chose, so that one started in the background goes on.
    """
    words = list(args.words)
    asks = not words and not args.task_after_separator or words[:1] in (["setup"], ["connect"])
    if (
        asks
        and not args.json
        and sys.stdin.isatty()
        and sys.stdout.isatty()
        and signal.getsignal(signal.SIGINT) == signal.SIG_IGN
    ):
        signal.signal(signal.SIGINT, signal.default_int_handler)


def saved_session(
    args,
    directory: Path,
    workspace: Path,
    command: str,
    identifier,
    *,
    saved_fork_settings=False,
    timeline_transport=None,
):
    """The session that --resume, --continue or /resume opens: its ID, its saved folder,
    the task a fork copies up to, and its settings. ``identifier`` is an ID or the start
    of one; without it, the newest session for ``workspace`` (--continue)."""
    if identifier:
        identifier = resolve_session_id(directory, identifier)
    identifier = selected_session(
        directory, workspace, identifier, skipped_notice, closed=command == "resume"
    )
    history = load(directory / f"{identifier}.jsonl")["events"]
    if not history:
        raise nothing_saved(identifier)
    if history[0]["kind"].get("type") != "session_started":
        raise invalid("Session does not start with saved settings")
    from .timelines import saved_timeline_workspace

    saved = Path(history[0]["kind"]["workspace"])
    managed = saved_timeline_workspace(directory, identifier, saved)
    saved = managed or saved
    try:
        workspace = saved.resolve(strict=True)
    except FileNotFoundError:
        raise invalid(f"The folder of this session no longer exists: {saved}") from None
    if not workspace.is_dir():
        raise invalid("Saved workspace must be an existing directory")
    after = None
    if command == "fork":
        history, after = fork_prefix(history, args.after)
    settings = args
    if sandbox_switch(args):
        # --sandbox: the session opens with its own settings and then switches into
        # Sandbox mode, as /sandbox does (run).
        settings = argparse.Namespace(**{**vars(args), "sandbox": None})
    if managed and saved_fork_settings:
        settings = parser().parse_args([])
        config = resumed_config(settings, workspace, history, timeline_transport=timeline_transport)
    else:
        config = resumed_config(settings, workspace, history)
    return identifier, workspace, after, config


def sandbox_switch(args) -> bool:
    """Whether --sandbox (or its old form --sandbox workspace) was given: a saved session
    opened with it switches into Sandbox mode. --approval auto, which meant the sandbox
    before, still cannot change a saved session's isolation."""
    return args.sandbox == "workspace" and args.approval is None


async def finish_config(args, config: dict, home: Path, workspace: Path) -> None:
    """What every session of this run takes from the command line."""
    subagents = args.subagents or args.helpers
    if getattr(args, "deny_unapproved", False):
        config["deny_unapproved"] = True
    config.update(
        home=str(home),
        workspace=str(workspace),
        helpers=subagents,
        helper_requests=12 if subagents else 0,
        effort=args.effort,
    )
    if args.helpers:
        say_once(config.setdefault("notices", []), HELPERS_FLAG)
    if getattr(args, "model", None):
        from .model_setup import start_named_ollama

        # --model ollama/NAME names Ollama: it is started when installed and not running.
        await start_named_ollama(config, lambda line: print(line, file=sys.stderr, flush=True))


async def run(args) -> int:
    from .commands import SessionCommands, command_text, timeline_text_input
    from .core import Agent

    workspace = existing_workspace(args.workspace or current_folder())
    if not os.access(workspace, os.R_OK | os.X_OK):
        raise invalid(
            f"Cannot open workspace {workspace}: permission denied. Start in a folder you can read."
        )
    home = home_folder()
    leading_task, command, words = split_command(args.words)
    if command in RENAMED_COMMANDS:
        print(renamed_line(command), file=sys.stderr, flush=True)
        command = RENAMED_COMMANDS[command]
    if command == "mcp":
        if words[:1] and words[0] not in MCP_ACTIONS:
            # Not an mcp action: words of a task that starts with mcp.
            raise invalid(
                "To send a task that starts with mcp, put it after --, as in: "
                + shlex.join(["gearfifth", "--", "mcp", *words])
            )
        raise invalid("Put mcp first, with nothing before it, as in: gearfifth mcp list")
    task_words = getattr(args, "task_after_separator", None)
    opens_saved = args.resume is not None or args.continue_session
    if command is None:
        # After --resume or --continue, words are a task, as after --.
        reject_mistyped_command(words, not leading_task and not task_words and not opens_saved)
    validate_command(args, command, words)
    if command in LOCAL_COMMANDS:
        return await local_command(args, command, words, workspace, home)
    identifier, picker = None, None
    if opens_saved:
        command = "fork" if args.fork_session else "resume"
        identifier = args.resume or None
    task_sources = [leading_task, " ".join(words), " ".join(task_words or [])]
    tasks = [source for source in task_sources if source and source.strip()]
    if len(tasks) > 1:
        raise invalid("give the task once, before the command or after --")
    task = tasks[0] if tasks else None
    reject_slash_command(task)
    directory = home / ".gearfifth/sessions"
    if args.resume == "":
        # --resume without an ID: a list of this folder's sessions, in the terminal.
        if args.json or not (sys.stdin.isatty() and sys.stdout.isatty()):
            raise invalid(NEEDS_AN_ID)
        if os.environ.get("TERM") == "dumb":
            raise invalid(NEEDS_AN_ID)
        from .commands import session_picker

        picker = session_picker(directory, workspace)
        if picker is None:
            raise invalid("No saved session for this folder")
    if args.json and not task:
        raise invalid("--json requires a task")
    after = None
    config = None
    if command in {"resume", "fork"}:
        if picker is None:
            identifier, workspace, after, config = await asyncio.to_thread(
                saved_session, args, directory, workspace, command, identifier
            )
    else:
        config = new_session_config(args, workspace, loader=load_config)
        if await start_folder(args, workspace, home, task, config) is None:
            return 1
        if not config["model"]["model"].strip():
            # The first start saves a server of its own; a server named on the command line
            # needs --model.
            named = args.provider or args.endpoint or args.api_key_env
            if named or args.json or not (sys.stdin.isatty() and sys.stdout.isatty()):
                raise invalid(no_model_message())
            from .connect_command import first_start as connect_first
            from .first_start import first_start, say_line, terminal_ask
            from .terminal import InputReader

            # A folder the session would refuse is refused before any question.
            check_workspace_scope(workspace, home, explicit=args.workspace is not None)
            started = await first_start(
                home,
                terminal_ask(InputReader()),
                say_line,
                # Nothing found here: the ways to connect a model instead of a stop.
                connect=lambda: connect_first(home, config),
            )
            if started is None:
                key_store_notices()
                return 1
            config = new_session_config(args, workspace, loader=load_config)
    if config is not None:
        await finish_config(args, config, home, workspace)
    # A one-shot task whose standard output is not a terminal keeps it for the
    # answer alone, so that it can be piped or saved; the status block, progress,
    # approvals, errors and the outcome line go to standard error.
    split = bool(task) and not args.json and not sys.stdout.isatty()
    output = Presenter(args.json, output=sys.stderr if split else None)
    # A task given on the command line runs once: no /details can be typed after it.
    output.typing = not task
    answer = Presenter(output=sys.stdout, asks_questions=False) if split else None
    # With the list of --resume, the session's mode is known once one is chosen.
    terminal = Terminal(
        home, config["mode"] if config else "build", json_mode=args.json, output=output
    )
    from .timeline_runs import TimelineRuns

    factories = RuntimeFactories(
        provider=create_provider,
        registry=ToolRegistry,
        session=Session,
        agent=Agent,
        instructions=load_instructions,
        skills=load_skills,
        mcp=McpTool,
    )

    async def open_branch(target, expected, sink, approve, *, transport=None):
        # A launch from another session always resumes the fork's recorded settings.
        branch_args = parser().parse_args([])
        _, folder, _, settings = await asyncio.to_thread(
            saved_session,
            branch_args,
            directory,
            expected,
            "resume",
            target,
            saved_fork_settings=True,
            timeline_transport=transport,
        )
        if folder != expected:
            raise invalid("The saved session does not belong to the requested fork workspace.")
        await finish_config(branch_args, settings, home, folder)
        return await open_runtime(
            settings,
            folder,
            home=home,
            session_id=target,
            action="resume",
            startup_mode=settings["mode"],
            event_sink=sink,
            approver=approve,
            factories=factories,
            explicit_workspace=True,
        )

    def opener_for(source):
        if runtime is None or runtime.session.id != source:
            raise invalid("The session that requested the agent is no longer open.")
        return partial(open_branch, transport=TimelineTransport.from_session(args, runtime))

    terminal.timeline_runs = TimelineRuns(
        open_branch, terminal.approve, output.note, opener_for=opener_for
    )
    terminal.on_stop = output.stopping if not args.json else None
    output.on_closed = lambda: terminal.active_cancel.set() if terminal.active_cancel else None

    def event_sink(event: dict) -> None:
        kind = event.get("kind", event)
        if answer is not None and kind.get("type") in {"assistant_delta", "assistant_message"}:
            # Each streamed message ends with its assistant_message, which ends
            # the line, so the answer stream needs no other event.
            answer.event(event)
        else:
            output.event(event)

    if answer is not None:
        answer.on_closed = output.on_closed
    runtime = None
    commands = None
    resume_hint = None
    try:
        installed = False
        if picker is not None:
            # --resume without an ID: the list opens first, in the full-screen terminal.
            terminal.install_signals()
            installed = True
            await terminal.enter_screen()
            chosen = await terminal.choose(picker)
            if chosen is None:
                return 0
            if task:
                await terminal.leave_screen()
            identifier, workspace, after, config = await asyncio.to_thread(
                saved_session, args, directory, workspace, command, chosen
            )
            await finish_config(args, config, home, workspace)
        # /resume: the session chosen opens in place of this one (switch_session); if it
        # cannot open, the one before it opens again, with the reason.
        chosen_sessions, previous, problem, first = [], None, None, True
        previous_transport = None

        async def switch_session(chosen: str) -> None:
            chosen_sessions.append(
                await asyncio.to_thread(
                    saved_session,
                    args,
                    directory,
                    workspace,
                    "resume",
                    chosen,
                    saved_fork_settings=True,
                    timeline_transport=TimelineTransport.from_session(args, runtime),
                )
            )

        while True:
            try:
                runtime = await open_runtime(
                    config,
                    workspace,
                    home=home,
                    session_id=identifier,
                    action=command if command in {"resume", "fork"} else "new",
                    after=after,
                    # --mode is for the session the run opens; /resume opens one as saved.
                    startup_mode=(args.mode if first else None) or config["mode"],
                    event_sink=event_sink,
                    approver=terminal.approve,
                    factories=factories,
                    # A saved session keeps the workspace that was chosen when it started.
                    explicit_workspace=args.workspace is not None or command in {"resume", "fork"},
                )
            except GearFifthError as error:
                if previous is None:
                    raise
                # The session chosen with /resume did not open: the one before opens again.
                problem = f"Could not open session {identifier}: {error.message}"
                identifier, workspace, after, config = await asyncio.to_thread(
                    saved_session,
                    args,
                    directory,
                    workspace,
                    "resume",
                    previous,
                    saved_fork_settings=True,
                    timeline_transport=previous_transport,
                )
                await finish_config(args, config, home, workspace)
                previous = None
                continue
            config, agent, tools, session = (
                runtime.config,
                runtime.agent,
                runtime.tools,
                runtime.session,
            )
            terminal.mode = agent.mode
            terminal.approval = approval_mode(config["approval"], config["enforcement"])
            terminal.strict = bool(getattr(agent.policy, "strict", False))
            terminal.context_report = agent.report()
            terminal.new_session = command not in {"resume", "fork"}
            # The status line names the model in use, also after /model switches it.
            terminal.model_label = lambda: selected_model(config)["model"]
            if not installed:
                terminal.install_signals()
                installed = True
            if not task:
                await terminal.enter_screen()
            if terminal.screen is not None:
                from .mcp_elicitation import install

                # Only where the user can be asked do servers learn that they may ask.
                install(tools, terminal, output.note)
                # The Activity panel's model reads the job store (still-open commands).
                terminal.job_rows = tools.jobs.list
                terminal.screen.restore_activity(
                    session.id,
                    session.events,
                    {
                        "workspace": str(agent.workspace),
                        "model": selected_model(config),
                        "mode": agent.mode,
                        "approval": config["approval"],
                        "enforcement": config["enforcement"],
                    },
                )
            commands = SessionCommands(
                agent,
                config,
                tools,
                session,
                output,
                terminal,
                MemoryStore(home, workspace),
                inspect_view=runtime.inspect_async,
                artifact_view=runtime.artifact,
                activity=terminal.running,
                switch_model=runtime.set_model,
                switch_session=switch_session,
            )
            panel = getattr(terminal.screen, "panel", None)
            if panel is not None:
                from .panel_controls import PanelControls

                # The Activity panel's way to the runtime (hold, rules, notes…).
                panel.controls = PanelControls(runtime, commands)
            # --auto switches before the header, so the header shows what this run does;
            # the line that says how the switch went follows the header. It is the same
            # switch as /auto: Auto runs commands on this computer, so it needs no sandbox.
            switched = None
            approval = approval_mode(config["approval"], config["enforcement"])
            if first and args.auto and approval != "auto":
                switched = await commands.switch_approval("auto")
            elif first and command in {"resume", "fork"} and sandbox_switch(args):
                # --sandbox opens a saved session in Sandbox mode, as /sandbox switches.
                if approval != "sandbox":
                    switched = await commands.switch_approval("sandbox")
            if not args.json:
                # A task given on the command line runs once; session hints would not apply.
                show_welcome(
                    output,
                    config,
                    session.id,
                    args.effort,
                    hints=not task,
                    intro=command not in {"resume", "fork"},
                )
                if command in {"resume", "fork"}:
                    # The recap's lines sit in the conversation: its width, which is
                    # narrower than the terminal beside the activity panel.
                    columns = conversation_columns(output.output, terminal_columns)
                    width = columns - (4 if output.decorated else 2)
                    if not task:
                        for number, line in enumerate(recap(session.events, width=width)):
                            output.note(line, role=None if number else "label")
                    output.note(
                        f"{'Forked' if command == 'fork' else 'Resumed'} session {session.id}"
                    )
                    origin = next(
                        (
                            event["kind"]
                            for event in reversed(session.events)
                            if event["kind"]["type"] == "session_forked"
                        ),
                        None,
                    )
                    if origin:
                        output.note(fork_origin(session.events, origin, width=width))
                    if last_task_stopped(session.events):
                        # Where the conversation ended: the last task stopped before it finished.
                        output.note(STOPPED_TASK, role="warning")
                    if command == "fork":
                        output.note(
                            f"Files are not forked; this conversation uses the same workspace: {workspace}"
                        )
                    resumed = approval_mode(config["approval"], config["enforcement"])
                    if resumed != "ask" and switched is None:
                        # A session that was on Auto or in Sandbox mode says what that
                        # allows, as a switch does.
                        switch = {
                            "approval": config["approval"],
                            "enforcement": config["enforcement"],
                        }
                        output.note(
                            approval_line({**switch, "previous": switch}),
                            role="warning" if resumed == "auto" else None,
                        )
                for action in session.uncertain:
                    output.warning(
                        f"Action outcome unknown; not run again: {action.get('summary', action['call_id'])}"
                    )
                    # Shown: recorded as the server records what a client reports shown
                    # (acknowledge), so the next resume does not say it again.
                    await agent._record({"type": "action_outcome_unknown", "action": action})
                session.uncertain = []
                if session.partial_tail_saved_to:
                    output.warning(
                        "The last line of the session log was incomplete or damaged; loaded the "
                        f"session up to it and saved its bytes to {session.partial_tail_saved_to}"
                    )
                for notice in runtime.notices:
                    output.note(notice)
                for warning in runtime.warnings:
                    output.warning(warning)
                if switched is not None:
                    output.note(switched, role="warning")
                if problem is not None:
                    output.warning(problem)
                    problem = None
            else:
                # The same warnings for a program reading the events: one transient each.
                # An unknown outcome sent this way is not recorded as shown: the program may
                # show it to no one and cannot report back, as a client of the server does
                # with acknowledge, so the next resume lists it again.
                for text in [
                    *([STOPPED_TASK] if last_task_stopped(session.events) else []),
                    *(
                        "Action outcome unknown; not run again: "
                        + action.get("summary", action["call_id"])
                        for action in session.uncertain
                    ),
                    *(
                        [
                            "The last line of the session log was incomplete or damaged; loaded the "
                            f"session up to it and saved its bytes to {session.partial_tail_saved_to}"
                        ]
                        if session.partial_tail_saved_to
                        else []
                    ),
                    *runtime.warnings,
                    # In the events, as every line a session opens with.
                    *runtime.notices,
                ]:
                    output.event({"type": "warning", "message": text})

            async def steer(text):
                if (
                    text.lstrip().startswith("/timelines ")
                    and command_during_task(text)[0] == "now"
                ):
                    return await commands.run(command_text(text))
                return await runtime.steer(text)

            async def execute(prompt):
                if agent.mode == "docs" and not await commands.docs.before_question():
                    terminal.draft = prompt
                    return 1
                if agent.mode == "docs":
                    await commands.docs.before_session_question()
                started = time.monotonic()
                cancel = asyncio.Event()
                terminal.active_cancel = cancel
                if output.closed or answer is not None and answer.closed:
                    cancel.set()
                output.details.clear()
                recorder = getattr(agent, "timelines", None)
                preparing = bool(
                    recorder
                    and recorder.requested
                    and recorder.refresh_on_open
                    and not recorder.error
                )
                try:
                    async with (
                        # Docs mode's background embedding waits while the question is answered.
                        commands.docs.paused() if agent.mode == "docs" else nullcontext(),
                        output.working(terminal.mode, preparing=preparing),
                        terminal.running(cancel, steer=steer),
                    ):
                        report = await runtime.send(prompt, cancel=cancel)
                    terminal.context_report = report
                    commands.session_usage.record(report)
                    if panel is not None and panel.view.work:
                        panel.view.work.task_finished()
                    if answer is not None:
                        answer.flush_stream()
                    if agent.mode == "docs":
                        # Gear Fifth's own list of what the answer cites, from what was sent.
                        commands.docs.show_sources(report)
                    output.finish_task(report, time.monotonic() - started)
                    return 0 if report.get("stop") == "completed" else 1
                finally:
                    terminal.active_cancel = None
                    # A task has run: a missing count is now unknown, not "none yet".
                    terminal.new_session = False
                    if answer is not None:
                        answer.flush_stream()

            if task:
                result = await execute(task)
                if output.closed or answer is not None and answer.closed:
                    return 141
                return 128 + terminal.exit_signal if terminal.exit_signal else result
            while not terminal.exit_signal:
                text = await terminal.prompt()
                if text is None:
                    break
                if terminal.approval_wanted is not None:
                    # Shift-Tab returned an empty entry; the draft stays in the composer.
                    wanted, terminal.approval_wanted = terminal.approval_wanted, None
                    await commands.run("/" + wanted)
                if terminal.mode != config["mode"]:
                    try:
                        await agent.set_mode(terminal.mode)
                        config["mode"] = terminal.mode
                    except GearFifthError as error:
                        terminal.mode = agent.mode
                        terminal.draft = text
                        output.write(error.message)
                        continue
                if not text.strip():
                    continue
                if timeline_text_input(text) or "\n" not in text and text.strip().startswith("/"):
                    if not await commands.run(command_text(text)):
                        break
                    # A prompt chosen and confirmed with /mcp prompts: the user's message.
                    chosen = getattr(commands, "message_to_send", None)
                    if chosen is not None:
                        commands.message_to_send = None
                        await execute(chosen)
                else:
                    await execute(text)
            if not chosen_sessions or terminal.exit_signal:
                break
            identifier, workspace, after, config = chosen_sessions.pop()
            await finish_config(args, config, home, workspace)
            previous, command, first = session.id, "resume", False
            previous_transport = TimelineTransport.from_session(args, runtime)
            closing, runtime, commands = (runtime, commands), None, None
            if closing[1].docs_started:
                await closing[1].docs.close()
            await closing[0].close()
        if not args.json:
            resume_hint = f"Saved. Continue with: {resume_command(session.id)}"
        return 128 + terminal.exit_signal if terminal.exit_signal else 0
    finally:
        try:
            try:
                await terminal.timeline_runs.close()
            finally:
                if commands is not None and commands.docs_started:
                    # Background embedding stops; the batches it finished stay in the index.
                    await commands.docs.close()
                if runtime:
                    await runtime.close()
        finally:
            await terminal.close()
            if resume_hint:
                output.write(resume_hint)
            if runtime and not args.json:
                for line in running_jobs(home, workspace):
                    output.write(line)


def main() -> None:
    try:
        start()
    finally:
        flush_standard_streams()


def start() -> None:
    whole_write_streams()
    raw = sys.argv[1:]
    given = list(raw)
    if raw[:1] == ["mcp"]:
        from .mcp_commands import main as mcp_main

        raise SystemExit(mcp_main(raw[1:]))
    task_words = None
    if "--" in raw:
        separator = raw.index("--")
        raw, task_words = raw[:separator], raw[separator + 1 :]
    args = parser(guess_command(raw)).parse_intermixed_args(raw)
    args.task_after_separator = task_words
    try:
        named = split_command(args.words)[1]
        if named in SESSION_COMMANDS:
            # resume and fork of 0.3.0: one line with what to type now; nothing runs.
            raise GearFifthError("invalid_arguments", moved_session_command(named, given))
        wanted, topic = help_request(args)
        if wanted:
            print(command_help(topic), end="")
            raise SystemExit(0)
        keyboard_stops(args)
        code = asyncio.run(run(args))
    except BrokenPipeError:
        # Avoid a second exception while CPython flushes stdout during shutdown.
        with open(os.devnull, "w") as sink:
            os.dup2(sink.fileno(), sys.stdout.fileno())
        code = 141
    except (GearFifthError, OSError, ValueError) as error:
        message = (
            error.message
            if isinstance(error, GearFifthError)
            else plain_os_error(error)
            if isinstance(error, OSError)
            else str(error)
        )
        if args.json:
            print(
                json.dumps(
                    {
                        "error": error.to_dict()
                        if isinstance(error, GearFifthError)
                        else {"message": message}
                    }
                ),
                file=sys.stderr,
            )
        else:
            from .cli_arguments import task_hint

            # Words a command does not take may be a task typed without quotes.
            print("Gear Fifth: " + sanitize(message + task_hint(args, message)), file=sys.stderr)
        code = 2
    except KeyboardInterrupt:
        code = 130
    except Exception as error:
        message = record_crash(error, "gearfifth")
        if args.json:
            print(json.dumps({"error": {"code": "internal", "message": message}}), file=sys.stderr)
        else:
            print("Gear Fifth: " + sanitize(message), file=sys.stderr)
        code = 2
    raise SystemExit(code)
