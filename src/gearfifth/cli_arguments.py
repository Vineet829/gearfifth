"""CLI syntax and validation, before configuration or persistent state is opened."""

from __future__ import annotations

import argparse
import difflib
import os
import re
import shlex
import sys
from pathlib import Path

from . import __version__
from .modes import ASK_IS_PERMISSION, NAMES, ModeChoices
from .protocol import GearFifthError
from .providers.common import EFFORT_LEVELS

COMMANDS = (
    "connect",
    "models",
    "sessions",
    "export",
    "jobs",
    "plugins",
    "mcp",
)
LOCAL_COMMANDS = ("models", "connect", "sessions", "export", "jobs", "plugins")
# Commands given under an earlier name: it still works, and says the new one first.
RENAMED_COMMANDS = {"setup": "connect"}
# The commands of Gear Fifth 0.3.0 that saved sessions are opened with now: they run
# nothing, and say in one line what to type instead (moved_session_command).
SESSION_COMMANDS = ("resume", "fork")
# --resume without an ID where no list can be shown: a pipe, --json, a plain terminal.
NEEDS_AN_ID = (
    "--resume without an ID opens a list in a terminal; here give an ID, as in "
    "gearfifth --resume ID, or use --continue for the newest session."
)
FORK_ALONE = (
    "--fork-session copies a saved session into a new one; use it with --resume ID or "
    "--continue, as in: gearfifth --resume ID --fork-session"
)
# What --subagents does, in the words of gearfifth and gearfifth-app alike.
SUBAGENTS_HELP = (
    "let read-only subagents search the files for Gear Fifth and report back; they cannot "
    "change files or run commands"
)
# The actions of gearfifth mcp; "help" shows its help.
MCP_ACTIONS = ("add", "list", "test", "remove", "login", "logout", "help")

# One usage line per command; errors print the line of the command being used.
USAGE = {
    None: "gearfifth [options] [TASK]",
    "models": "gearfifth models [--json]",
    "connect": "gearfifth connect [PROVIDER | --forget PROVIDER | --list]",
    "sessions": "gearfifth sessions [--usage PERIOD | --delete SESSION | --prune DAYS --yes] [--json]",
    "export": "gearfifth export [SESSION] [--format md|jsonl|trace] [--tool-step N] [--output FILE]",
    "jobs": "gearfifth jobs [JOB] [--stop | --forget] [--stream stdout|stderr] [--offset BYTES]",
    "plugins": "gearfifth plugins [ACTION ...] [--json]",
    "mcp": "gearfifth mcp add|list|test|remove|login|logout ...",
}

_SESSION_HINT = """gearfifth sessions --help says how to name a SESSION."""

DESCRIPTIONS = {
    None: """Gear Fifth — a terminal agent with explicit permissions. Start it in the
folder it should work in. With a TASK it does that task and exits; without one
it opens an interactive session.

commands:
  connect [PROVIDER]          choose a provider and its model, kept for every start
  models                      list the models of your providers and of those found
  sessions                    list saved sessions
  export [SESSION]            write a saved session as Markdown or JSONL
  jobs [JOB]                  list background commands or show one
  plugins [ACTION ...]        review and manage local plugins
  mcp ACTION ...              add, list, test, remove or sign in to MCP servers
  help [COMMAND]              show the help of one command""",
    "models": """List the model in use, the models your providers offer, and model servers
running on this computer that are not set up yet. It asks each provider for its
list; a hosted service that is not set up is named only when its key variable
is set or its key is saved.""",
    "connect": """Choose the provider and model Gear Fifth works with: a hosted service, a model
server on this computer or another address. Paste a hosted service's key when
asked; it is kept in ~/.gearfifth/credentials.json, a file only you can read.
The choice is saved in ~/.gearfifth/config.toml for every start.""",
    "sessions": """List saved sessions by folder, this folder's first. In each folder the
newest session, the one active last, comes first; export without SESSION uses
this folder's newest, and --continue the newest that is not open in another
Gear Fifth process. Each line shows when the session was last active, its
number of tasks and its first task. --delete removes one session and --prune
removes old ones; neither changes files in your folders. SESSION can be the
first characters of an ID.""",
    "export": f"""Write a saved session as Markdown, JSONL or a tool trace to standard output
or a new file. A trace lists tool names and outcomes by step number.
Without SESSION, exports the newest
session for this folder.
{_SESSION_HINT}
An export keeps secrets that a command printed or a file held; review it first.""",
    "jobs": """List the background commands started in this folder, or show one command's
state and output.""",
    "plugins": """Review and manage local plugins. Actions: list (the default), inspect PATH,
install PATH SHA256, show NAME, read NAME FILE [BYTE_OFFSET],
enable NAME SHA256, disable NAME, upgrade PATH SHA256 and remove NAME.
SHA256 is the digest that inspect PATH prints.""",
    "mcp": """Set up the MCP servers whose tools Gear Fifth can use. They are saved in
~/.gearfifth/config.toml; other settings in that file stay as they are. A token
or key is never saved there: name the environment variable that holds it, and
set it before you start Gear Fifth, or sign in with login, which keeps the
tokens in a file only you can read. Sessions read the servers when they start.
A project's own servers, in its .mcp.json or .gearfifth/config.toml, stay off
until you allow each one in a session's /mcp. Each call asks you first, also
on Auto.

  add NAME [--env VARIABLE ...] -- COMMAND [ARGS ...]
                       a server Gear Fifth starts; --env passes a variable to it
  add NAME --url URL [--token-env VARIABLE]
                       a server at an address; the token in VARIABLE is sent
  list                 show the servers, also this project's, and their states
  test NAME            start or connect to one and list its tools; changes nothing
  remove NAME          remove a server
  login NAME           sign in to a server that asks for it, in the browser
  logout NAME          sign out of a server and remove its tokens

examples:
  gearfifth mcp add files -- npx -y @modelcontextprotocol/server-filesystem ~/notes
  gearfifth mcp add docs --url https://docs.example.com/mcp --token-env DOCS_TOKEN
  gearfifth mcp test files""",
}

EPILOG = """examples:
  gearfifth --mode plan "Summarise what this folder contains"
  gearfifth --continue                   continue the newest session here
  gearfifth --resume                     choose a saved session from a list
  gearfifth --resume 20261122T1530 --fork-session
                                         start a new session from a copy of that one
  gearfifth export --output transcript.md

Inside a session, /help lists its commands, Tab changes the mode (Plan, Build
or TDD) and Shift-Tab switches between Ask and Auto."""


# A copyable start in a project folder, for messages about choosing one.
WORKSPACE_EXAMPLE = 'gearfifth --workspace ~/projects/site "your task"'


# The values --sandbox took before it became a plain switch.
SANDBOX_CHOICES = ("off", "read-only", "workspace")
# Options that the three modes replaced (nothing for Ask, --auto, --sandbox). Given
# anyway, as by a script, a launcher or an app's saved settings, each keeps what it
# meant, never more, and the session says once what to use now.
OLD_OPTION_LINES = {
    ("sandbox", "workspace"): "--sandbox takes no value now; use --sandbox.",
    ("sandbox", "off"): "--sandbox off is no longer needed: Ask is the default.",
    ("approval", "remember"): "--approval remember is no longer needed: Ask is the default.",
    ("approval", "always"): (
        "--approval always is no longer needed: this session is on Ask without the answer "
        'that allows an action for the whole session; approval = "always" in your settings '
        "does the same."
    ),
    ("approval", "auto"): (
        "--approval auto now starts on Sandbox; use --sandbox, or --auto for Auto on this computer."
    ),
}
READ_ONLY_REFUSAL = (
    "--sandbox read-only is no longer available; use --mode plan for a session that changes "
    "nothing."
)
AUTO_WITHOUT_SANDBOX = (
    "--approval auto and --sandbox off cannot be combined; use --auto for Auto on this computer."
)


def old_sandbox_words(args):
    """``--sandbox VALUE``, as it was given before, as ``--sandbox-was=VALUE``; a plain
    ``--sandbox``, also before a task, stays the switch."""
    result = list(args)
    index = 0
    while index < len(result):
        word = result[index]
        value = word.removeprefix("--sandbox=") if word.startswith("--sandbox=") else None
        if word == "--sandbox" and index + 1 < len(result) and result[index + 1] in SANDBOX_CHOICES:
            value = result.pop(index + 1)
        if value is not None:
            result[index] = f"--sandbox-was={value}"
        index += 1
    return result


def settle_old_options(namespace, exit) -> None:
    """Give old --sandbox VALUE and --approval VALUE what they meant, and their lines.

    Sets ``sandbox`` (None, "off" or "workspace") and ``approval`` as the session
    settings read them, and ``old_option_lines``. ``exit(message)`` stops with code 2
    where an old form cannot keep what it meant (--sandbox read-only).
    """
    if getattr(namespace, "old_settled", False):
        return
    namespace.old_settled = True
    lines = []
    was = getattr(namespace, "sandbox_was", None)
    if was is not None:
        if was == "read-only":
            exit(READ_ONLY_REFUSAL)
        lines.append(OLD_OPTION_LINES["sandbox", was])
        namespace.sandbox = was
    approval = getattr(namespace, "approval", None)
    if approval is not None:
        lines.append(OLD_OPTION_LINES["approval", approval])
        if approval == "auto":
            if getattr(namespace, "sandbox", None) == "off":
                exit(AUTO_WITHOUT_SANDBOX)
            # Auto inside the sandbox, as it was: Sandbox mode.
            namespace.sandbox = "workspace"
    # Ask is a permission, not a mode: --mode ask changes nothing and says so.
    if getattr(namespace, "mode", None) == "ask":
        namespace.mode = None
        lines.append(ASK_IS_PERMISSION)
    namespace.old_option_lines = lines


class OldOptionsParser(argparse.ArgumentParser):
    """A parser that takes the options the three modes replaced, as they were given."""

    def parse_known_args(self, args=None, namespace=None):
        args = old_sandbox_words(sys.argv[1:] if args is None else args)
        namespace, rest = super().parse_known_args(args, namespace)
        settle_old_options(namespace, self.refuse)
        return namespace, rest

    def parse_known_intermixed_args(self, args=None, namespace=None):
        args = old_sandbox_words(sys.argv[1:] if args is None else args)
        namespace, rest = super().parse_known_intermixed_args(args, namespace)
        settle_old_options(namespace, self.refuse)
        return namespace, rest

    def refuse(self, message: str):
        self.exit(2, f"Gear Fifth: {message}\n")


def add_mode_options(parser, sandbox_help: str) -> None:
    """--sandbox, and the old forms that the modes replaced, hidden from the help."""
    parser.add_argument(
        "--sandbox", action="store_const", const="workspace", default=None, help=sandbox_help
    )
    parser.add_argument("--sandbox-was", choices=SANDBOX_CHOICES, help=argparse.SUPPRESS)
    parser.add_argument(
        "--approval", choices=("always", "remember", "auto"), help=argparse.SUPPRESS
    )
    # No longer needed: Sandbox mode has the network on. Accepted, with one line.
    parser.add_argument(
        "--sandbox-network", action="store_true", default=None, help=argparse.SUPPRESS
    )


class FrontendParser(OldOptionsParser):
    """gearfifth-app: --auto is sent to the runtime as the approval
    it chooses, Auto on this computer."""

    def parse_known_args(self, args=None, namespace=None):
        namespace, rest = super().parse_known_args(args, namespace)
        if getattr(namespace, "auto", None) and not getattr(namespace, "auto_settled", False):
            namespace.auto_settled = True
            if namespace.approval is not None:
                self.refuse("--auto already chooses Auto; leave out --approval")
            if namespace.sandbox not in (None, "off"):
                self.refuse("--auto and --sandbox are different permissions; choose one")
            namespace.approval = "auto"
        return namespace, rest


class Parser(OldOptionsParser):
    """Errors print one short usage line and, for a mistyped option, a suggestion."""

    command: str | None = None

    def parse_intermixed_args(self, args=None, namespace=None):
        namespace, rest = self.parse_known_intermixed_args(args, namespace)
        if rest:
            # Early Python 3.12 also leaves positional words after an unknown option
            # in rest. Use argparse's own option rules before joining the arguments.
            options = [word for word in rest if self._parse_optional(word) is not None]
            message = "unrecognized arguments: " + " ".join(options or rest)
            if not self.exit_on_error:
                raise argparse.ArgumentError(None, message)
            self.error(message)
        return namespace

    def error(self, message: str):
        if message == "argument --workspace: expected one argument":
            self.exit(
                2, f"Gear Fifth: --workspace needs a folder after it, as in: {WORKSPACE_EXAMPLE}\n"
            )
        suggestion = ""
        unknown = re.fullmatch(r"unrecognized arguments: (.*)", message)
        # Only an option of the command being run is suggested: this parser takes the
        # options of every command, and one of another command would not work here.
        own = argparse.ArgumentParser(add_help=False)
        _options(own, self.command, every=False)
        options = [
            option
            for action in own._actions
            for option in action.option_strings
            if option.startswith("--") and action.help is not argparse.SUPPRESS
        ]
        for word in unknown.group(1).split() if unknown else []:
            if word.startswith("--"):
                close = difflib.get_close_matches(word.split("=")[0], options, n=1, cutoff=0.6)
                if close:
                    suggestion = f"; did you mean {close[0]}?"
                    break
        command = f"gearfifth {self.command}" if self.command else "gearfifth"
        self.exit(
            2,
            f"Gear Fifth: {message}{suggestion}\n"
            f"Usage: {USAGE[self.command]} ({command} --help lists the options)\n",
        )


def _options(target: argparse.ArgumentParser, command: str | None, *, every: bool) -> None:
    """Add the options of one command, or with ``every`` all of them, as the parser needs."""

    def applies(*owners) -> bool:
        return every or command in owners

    task = (None,)
    target.add_argument("-h", "--help", action="store_true", help="show this help and exit")
    if applies(None):
        target.add_argument("--version", action="version", version=f"gearfifth {__version__}")
    if every or command not in ("models", "connect", "mcp"):
        target.add_argument(
            "--workspace",
            type=Path,
            metavar="PATH",
            help="use this folder instead of the current one",
        )
    if applies(*task, "sessions", "jobs", "plugins", "models"):
        target.add_argument(
            "--json",
            action="store_true",
            help="print the task's events as JSON lines (needs a TASK)"
            if command in task
            else "print the result as JSON",
        )

    session = target.add_argument_group("session settings")
    if applies(*task):
        session.add_argument(
            "--mode",
            # Ask is a permission: --mode ask changes nothing and says so. Docs mode is
            # turned on with /docs in the session: --mode docs opens the usual mode and
            # says so.
            choices=ModeChoices(NAMES),
            help="what the agent may do: plan only reads; build (the default) also "
            "edits files and runs commands; tdd is build behind a test-first gate. /docs in "
            "the session turns docs mode on (experimental): answers from the folder's "
            "documents, with sources",
        )
        session.add_argument(
            "--auto",
            action="store_true",
            help="start with Auto permissions: run on this computer without asking, except "
            "before what cannot be undone, changes outside this folder or to protected files, "
            "unrecognized commands, and what reaches other computers. Builds and tests "
            "can run project code with your permissions. Shift-Tab switches "
            "between Ask and Auto",
        )
        session.add_argument(
            "--deny-unapproved",
            action="store_true",
            help="refuse tool actions that would need an approval prompt under the current permissions",
        )
        session.add_argument(
            "--strict",
            action="store_true",
            help="ask twice before an action that cannot be undone; /strict in the "
            "session turns it on or off",
        )
    if applies(None):
        add_mode_options(
            session,
            "start with Sandbox permissions: run without asking, every command in the OS "
            "sandbox (macOS Seatbelt or Linux bubblewrap), which lets commands change only this "
            "folder and has the network on. Without --auto or --sandbox, permissions are Ask: "
            "Gear Fifth asks before every change or command",
        )
    if applies(*task):
        session.add_argument(
            "--provider",
            metavar="NAME",
            help="the provider to use: a model server on this computer, such as ollama, "
            "lmstudio, llamacpp or vllm, or a hosted service, such as openrouter, groq or "
            "anthropic (used when --model comes alone); openai-compatible with --endpoint for "
            "any other",
        )
        session.add_argument(
            "--model",
            metavar="NAME",
            help="the model's name at the provider, or PROVIDER/MODEL for a provider you set up",
        )
        session.add_argument("--endpoint", metavar="URL", help="the provider's address")
        session.add_argument(
            "--api-key-env",
            metavar="NAME",
            help="the variable that holds the provider's key",
        )
        session.add_argument(
            "--effort",
            metavar="LEVEL",
            help="reasoning effort, when the model supports it: " + ", ".join(EFFORT_LEVELS),
        )
        session.add_argument("--subagents", action="store_true", help=SUBAGENTS_HELP)
        # Its name in Gear Fifth 0.3.0: still taken, not listed; the session says so.
        session.add_argument("--helpers", action="store_true", help=argparse.SUPPRESS)
        session.add_argument(
            "--trust-project",
            action="store_true",
            help="load this folder's .gearfifth/config.toml",
        )

    recovery = target.add_argument_group("saved sessions")
    if applies(None):
        recovery.add_argument(
            "-c",
            "--continue",
            dest="continue_session",
            action="store_true",
            help="open this folder's newest saved session that is not open in another "
            "Gear Fifth process",
        )
        recovery.add_argument(
            "-r",
            "--resume",
            nargs="?",
            const="",
            metavar="SESSION",
            help="open the saved session SESSION names (its first characters are enough); "
            "without SESSION, choose one from a list of this folder's sessions",
        )
        recovery.add_argument(
            "--fork-session",
            action="store_true",
            help="with --resume or --continue: start a new session from a copy of that one, "
            "up to its last finished task; files are not copied",
        )
        recovery.add_argument(
            "--after",
            type=int,
            metavar="TASK_NUMBER",
            help="with --fork-session: copy up to this finished task (tasks are numbered from 1)",
        )
    removal = recovery.add_mutually_exclusive_group()
    if applies("sessions"):
        removal.add_argument(
            "--usage",
            metavar="PERIOD",
            help="show this folder's observed tokens for all saved time (all), "
            "a UTC month (YYYY-MM), or a UTC day (YYYY-MM-DD)",
        )
        removal.add_argument("--delete", metavar="SESSION", help="remove one saved session")
        removal.add_argument(
            "--prune",
            type=int,
            metavar="DAYS",
            help="remove sessions idle for this many days (needs --yes)",
        )
        recovery.add_argument("--yes", action="store_true", help="confirm --prune")
    if applies("export"):
        recovery.add_argument(
            "--format",
            choices=("md", "jsonl", "trace"),
            help="md: a readable transcript (the default); jsonl: every saved event; "
            "trace: recorded tool outcomes without prompts, arguments or output",
        )
        recovery.add_argument(
            "--tool-step",
            metavar="N",
            type=int,
            action="append",
            help="export a completed tool step from /details by event number; "
            "repeat to select more. Implies --format trace",
        )
        recovery.add_argument(
            "--output",
            type=Path,
            metavar="FILE",
            help="write to this new file instead of standard output; "
            "an existing file is never replaced",
        )

    keys = target.add_argument_group("saved keys")
    if applies("connect"):
        keys.add_argument(
            "--list", action="store_true", help="show the providers that are connected, and how"
        )
        if not every:  # The full parser has --forget from jobs; it takes no value either.
            keys.add_argument(
                "--forget", action="store_true", help="remove the key saved for PROVIDER"
            )

    jobs = target.add_argument_group("background commands")
    action = jobs.add_mutually_exclusive_group()
    if applies("jobs"):
        action.add_argument("--stop", action="store_true", help="stop the command JOB names")
        action.add_argument(
            "--forget", action="store_true", help="remove a finished command's saved record"
        )
        jobs.add_argument(
            "--stream", choices=("stdout", "stderr"), help="output stream (default: stdout)"
        )
        jobs.add_argument(
            "--offset", type=int, metavar="BYTES", help="output byte offset (default: 0)"
        )


def parser(command: str | None = None) -> Parser:
    """The parser for every command line; ``command`` only selects the usage line of errors."""
    result = Parser(prog="gearfifth", usage=USAGE[None], add_help=False, allow_abbrev=False)
    result.command = command
    result.add_argument("words", nargs="*", metavar="TASK")
    _options(result, None, every=True)
    return result


class HelpFormatter(argparse.RawDescriptionHelpFormatter):
    """Help that names an option's value once, as "-r, --resume [SESSION]", on every
    Python: 3.12 writes it after each form ("-r [SESSION], --resume [SESSION]")."""

    def _format_action_invocation(self, action):
        if not action.option_strings or action.nargs == 0:
            return super()._format_action_invocation(action)
        value = self._format_args(action, self._get_default_metavar_for_optional(action))
        return ", ".join(action.option_strings) + " " + value


def command_help(command: str | None) -> str:
    """Help that lists only the options that apply to one command."""
    result = argparse.ArgumentParser(
        prog="gearfifth",
        usage=USAGE[command],
        description=DESCRIPTIONS[command],
        epilog=EPILOG if command is None else None,
        add_help=False,
        formatter_class=HelpFormatter,
    )
    words = {
        None: [("TASK", "what to do, in your own words; quote it or put it after --")],
        "models": [],
        "connect": [("PROVIDER", "the provider to connect, such as openrouter (default: a list)")],
        "sessions": [],
        "export": [("SESSION", "the session to export (default: the newest for this folder)")],
        "jobs": [("JOB", "the ID of the background command to show (default: list them)")],
        "plugins": [("ACTION", "what to do; see the list above")],
        "mcp": [("ACTION", "add, list, test, remove, login or logout; see above")],
    }[command]
    for name, text in words:
        result.add_argument(name.lower(), nargs="?", metavar=name, help=text)
    _options(result, command, every=False)
    return result.format_help()


def split_command(words: list[str]) -> tuple[str | None, str | None, list[str]]:
    """Return the task given before ``resume`` or ``fork``, the command word and the rest.

    A task before the command is one quoted argument of several words, as in
    ``gearfifth "fix the tests" resume``; plain words such as ``update resume`` are
    a task of their own.
    """
    words = list(words)
    leading = (
        words.pop(0)
        if len(words) > 1 and words[1] in {"resume", "fork"} and len(words[0].split()) > 1
        else None
    )
    command = (
        words.pop(0)
        if words and words[0] in (*COMMANDS, *RENAMED_COMMANDS, *SESSION_COMMANDS)
        else None
    )
    if command_name(command) == "connect" and len(words) > 1:
        from .connect_command import connect_refusal

        # connect takes one service name. More words are a task that starts with
        # connect, unless they may hold a key: then validate_command refuses them.
        if connect_refusal(words) is None:
            words.insert(0, command)
            command = None
    return leading, command, words


def command_name(command: str | None) -> str | None:
    """The command that ``command`` names: itself, or the one it was renamed to."""
    return RENAMED_COMMANDS.get(command or "", command)


def renamed_line(command: str) -> str:
    """The line a command given under its earlier name says first."""
    return f"gearfifth {command} is now gearfifth {RENAMED_COMMANDS[command]}."


def session_options(command: str, identifier: str | None) -> list[str]:
    """What ``gearfifth resume [ID]`` or ``gearfifth fork [ID]`` of 0.3.0 is now."""
    chosen = ["--resume", identifier] if identifier else ["--continue"]
    return chosen + (["--fork-session"] if command == "fork" else [])


def _valued_options() -> set[str]:
    """The options that take a value as the next word."""
    return {
        option
        for action in parser()._actions
        if action.option_strings and action.nargs != 0
        for option in action.option_strings
    }


def moved_session_command(command: str, raw: list[str]) -> str:
    """The one line that ``gearfifth resume`` or ``gearfifth fork`` of 0.3.0 says now:
    the command to type instead, made from the words given, or how to send them as a
    task when they are not an ID. It runs nothing."""
    separator = raw.index("--") if "--" in raw else len(raw)
    before, task = raw[:separator], raw[separator:]
    valued, positions, skip = _valued_options(), [], False
    for index, token in enumerate(before):
        if skip:
            skip = False
        elif token.startswith("-") and token != "-":
            skip = token in valued
        else:
            positions.append(index)
    words = [before[index] for index in positions]
    at = words.index(command) if words[:1] == [command] else 1
    rest = positions[at + 1 :]
    leading = at == 1
    identifier = rest[0] if len(rest) == 1 else None
    if rest and (
        len(rest) > 1
        or not (leading or task or any(character.isdigit() for character in before[rest[0]]))
    ):
        # Not one ID: words of a task, perhaps, typed without quotes.
        others = session_options(command, "ID")
        newest = session_options(command, None)
        return (
            f"gearfifth {command} is now gearfifth {' '.join(others)} (or "
            f"{' '.join(newest)} for the newest). To send these words as a task, use: "
            + shlex.join(["gearfifth", "--", command, *(before[index] for index in rest)])
        )
    dropped = {positions[at], *([identifier] if identifier is not None else [])}
    kept = [token for index, token in enumerate(before) if index not in dropped]
    flags = session_options(command, before[identifier] if identifier is not None else None)
    return (
        f"gearfifth {command} is now {shlex.join(['gearfifth', *flags, *kept, *task])}: "
        "run that instead."
    )


def moved_session_help(command: str) -> str:
    """``gearfifth help resume`` or ``help fork``: what the command of 0.3.0 is now."""
    others = " ".join(session_options(command, "ID" if command == "fork" else "[ID]"))
    newest = " ".join(session_options(command, None))
    return (
        f"gearfifth {command} is now gearfifth {others} (or {newest}"
        f"{' for the newest' if command == 'resume' else ''}); gearfifth --help describes it."
    )


def guess_command(raw: list[str]) -> str | None:
    """The command a command line names, read before parsing, for help and error usage."""
    valued = {
        option
        for action in parser()._actions
        if action.option_strings and action.nargs != 0
        for option in action.option_strings
    }
    words, skip = [], False
    for token in raw:
        if skip:
            skip = False
        elif token.startswith("-"):
            skip = token in valued
        else:
            words.append(token)
    if words[:1] == ["help"]:
        return command_name(words[1]) if len(words) == 2 and _named(words[1]) else None
    named = command_name(split_command(words)[1])
    # resume and fork of 0.3.0 run nothing now; their words are read as the main command's.
    return None if named in SESSION_COMMANDS else named


def _named(word: str) -> bool:
    """Whether ``word`` names a command, also under its earlier name."""
    return word in COMMANDS or word in RENAMED_COMMANDS


def _edits(a: str, b: str) -> int:
    """Letters missing, extra or changed, or neighbours swapped, between two words."""
    before, previous = [], list(range(len(b) + 1))
    for i, x in enumerate(a, 1):
        row = [i]
        for j, y in enumerate(b, 1):
            cost = min(previous[j] + 1, row[j - 1] + 1, previous[j - 1] + (x != y))
            if i > 1 and j > 1 and x == b[j - 2] and a[i - 2] == y:
                cost = min(cost, before[j - 2] + 1)
            row.append(cost)
        before, previous = previous, row
    return previous[-1]


def close_command(word: str) -> str | None:
    """The command (or ``help``) that ``word`` misspells, or None.

    A misspelling keeps the name's first letter and has one letter wrong (two
    in names of seven letters or more): missing, extra, changed or swapped with
    its neighbour. Case and a leading ``/`` are ignored, so ``Export`` and
    ``/export`` name ``export``. Ordinary words such as ``work`` or ``report``
    are not misspellings of ``fork`` or ``export``.
    """
    word = word.lower().removeprefix("/")
    found = [
        (_edits(word, name), name)
        for name in (*COMMANDS, *SESSION_COMMANDS, "help")
        # connect is two letters from ordinary words such as contact, content and convert.
        if word[:1] == name[:1]
        and _edits(word, name) <= (2 if len(name) >= 7 and name != "connect" else 1)
    ]
    return min(found)[1] if found else None


def is_slash_command(word: str) -> bool:
    """Whether a task's first word is a slash command (``/review``), not a path such as ``/tmp``."""
    return re.fullmatch(r"/[A-Za-z]+", word) is not None and not os.path.lexists(word)


def reject_slash_command(task: str | None) -> None:
    """Refuse a task that starts with a slash command; they work only inside a session."""
    first = (task or "").split()[:1]
    if not first or not is_slash_command(first[0]):
        return
    match = close_command(first[0])
    raise GearFifthError(
        "invalid_arguments",
        "Use slash commands inside an interactive session; do not pass a slash command as a task"
        + (f'. Did you mean "{_command_line(match, [])}"?' if match else ""),
    )


def _command_line(command: str, rest: list[str]) -> str:
    if command == "help" and not rest:
        return "gearfifth --help"
    if command in SESSION_COMMANDS:
        # resume and fork of 0.3.0 are options now: the line names those.
        return shlex.join(["gearfifth", *session_options(command, rest[0] if rest else None)])
    return shlex.join(["gearfifth", command, *rest])


def help_request(args: argparse.Namespace) -> tuple[bool, str | None]:
    """Whether the command line asks for help, and the command whose help it wants.

    ``gearfifth help`` and ``gearfifth help COMMAND`` ask for help, as does ``--help``
    with any command, ``gearfifth help help`` and ``gearfifth help mcp ACTION [NAME]``;
    ``gearfifth help`` with other words is a task.
    """
    words = list(args.words)
    if words[:1] == ["help"] and len(words) == 2 and words[1] in SESSION_COMMANDS:
        raise GearFifthError("invalid_arguments", moved_session_help(words[1]))
    if getattr(args, "help", False):
        if words[:1] == ["help"]:
            return True, command_name(words[1]) if len(words) == 2 and _named(words[1]) else None
        return True, command_name(split_command(words)[1])
    if getattr(args, "task_after_separator", None) or words[:1] != ["help"]:
        return False, None
    if len(words) == 1 or words[1:] == ["help"]:
        return True, None
    if len(words) == 2 and _named(words[1]):
        return True, command_name(words[1])
    # gearfifth help mcp add [NAME]: the help of mcp, which names its actions.
    if len(words) in (3, 4) and words[1] == "mcp" and words[2] in MCP_ACTIONS:
        return True, "mcp"
    if len(words) == 2 and close_command(words[1]) in COMMANDS:
        raise GearFifthError(
            "invalid_arguments",
            f'Unknown command "{words[1]}". Did you mean "gearfifth help '
            f'{close_command(words[1])}"?',
        )
    return False, None


# Commands whose argument is an ID; the IDs Gear Fifth makes have digits in them.
_ID_COMMANDS = ("resume", "fork", "export", "jobs")


def _mcp_words(rest: list[str]) -> bool:
    """Whether words after mcp are what gearfifth mcp takes: list or help, or ACTION NAME."""
    return rest in (["list"], ["help"]) or (
        len(rest) == 2 and rest[0] in {"add", "test", "remove", "login", "logout"}
    )


def reject_mistyped_command(words: list[str], from_words: bool) -> None:
    """Stop words that look like a mistyped command instead of sending them as a task.

    They do when the first word misspells a command (``close_command``) and the
    rest is what that command takes: nothing; one ID, a word with a digit in it,
    for resume, fork, export and jobs; one command name for help; list, help or
    an action and a name for mcp. Other words are a task, and so is everything
    after ``--``. A first word that starts with ``/`` is left to
    ``reject_slash_command``.
    """
    parts = " ".join(words).split()
    if not from_words or not parts or parts[0].startswith("/"):
        return
    match, rest = close_command(parts[0]), parts[1:]
    if match is None:
        return
    if match == "connect":
        from .connect_command import connect_refusal

        # As after the command word itself: a key is never sent as a task.
        if (refusal := connect_refusal(rest)) is not None:
            raise GearFifthError("invalid_arguments", refusal)
    if rest and not (
        len(rest) == 1
        and (
            match == "help"
            and rest[0] in COMMANDS
            or match in _ID_COMMANDS
            and any(character.isdigit() for character in rest[0])
        )
        or match == "mcp"
        and _mcp_words(rest)
    ):
        return
    kind = "a one-word task" if not rest else "these words as a task"
    raise GearFifthError(
        "invalid_arguments",
        f'Did you mean "{_command_line(match, rest)}"? To send {kind}, use: '
        + shlex.join(["gearfifth", "--", *words]),
    )


# Options that belong to one command.
COMMAND_OPTIONS = {
    "usage": "sessions",
    "delete": "sessions",
    "prune": "sessions",
    "yes": "sessions",
    "format": "export",
    "tool_step": "export",
    "output": "export",
    "stop": "jobs",
    "forget": ("jobs", "connect"),
    "list": "connect",
    "stream": "jobs",
    "offset": "jobs",
}

# The starts of refusals that say the words after a command word are not what that
# command takes. Such words may be a task typed without quotes; see task_hint.
_NOT_TAKEN = (
    "Unexpected arguments",
    'No saved session "',
    "Invalid session id",
    "Invalid job id",
    'Unknown provider "',
)


def task_hint(args: argparse.Namespace, message: str) -> str:
    """How to send the words of a refused command line as a task, or "".

    Only for a refusal that the words are not what their command takes (and the
    plugins usage), and only when they could be a task: nothing came after --, no
    option of that command and no task before the command was given, and they
    are not one ID (a word with a digit in it). Words after mcp have their own line.
    """
    from .connect_command import key_shaped
    from .plugin_commands import HELP as PLUGINS_USAGE

    leading, command, words = split_command(args.words)
    if (
        command in (None, "mcp")
        # The hint repeats the words, and a word that may be a key is never repeated.
        or any(key_shaped(part) for word in words for part in word.split())
        or leading
        or not words
        or getattr(args, "task_after_separator", None) is not None
        or any(getattr(args, option) not in (None, False) for option in COMMAND_OPTIONS)
        or len(words) == 1
        and any(character.isdigit() for character in words[0])
        or not message.startswith((*_NOT_TAKEN, PLUGINS_USAGE))
    ):
        return ""
    return ". To send these words as a task, use: " + shlex.join(
        ["gearfifth", "--", command, *words]
    )


def validate_command(args: argparse.Namespace, command: str | None, words: list[str]) -> None:
    """Reject misplaced options rather than silently ignoring an intended action."""

    def reject(message: str) -> None:
        raise GearFifthError("invalid_arguments", message)

    for option, owner in COMMAND_OPTIONS.items():
        value = getattr(args, option)
        owners = (owner,) if isinstance(owner, str) else owner
        if value is not None and value is not False and command not in owners:
            reject(
                f"--{option.replace('_', '-')} is only valid with "
                + " or ".join(f"gearfifth {o}" for o in owners)
            )

    opened = [
        name
        for name, given in (
            ("--resume", args.resume is not None),
            ("--continue", args.continue_session),
            ("--fork-session", args.fork_session),
        )
        if given
    ]
    if opened and command is not None:
        reject(f"{opened[0]} opens a saved session; it does not apply to gearfifth {command}")
    if args.resume is not None and args.continue_session:
        reject("use --resume or --continue, not both")
    if args.fork_session and args.resume is None and not args.continue_session:
        reject(FORK_ALONE)
    if args.after is not None and not args.fork_session:
        reject("--after is only valid with --fork-session")
    if args.after is not None and args.after < 1:
        reject("--after must be a completed task number starting at 1")
    if args.prune is not None and args.prune < 0:
        reject("--prune must be a nonnegative number of days")
    if args.yes and args.prune is None:
        reject("--yes requires sessions --prune DAYS")
    if args.offset is not None and args.offset < 0:
        reject("--offset must be a nonnegative byte offset")
    if args.auto:
        if args.approval is not None:
            reject("--auto already chooses Auto; leave out --approval")
        if args.sandbox not in {None, "off"}:
            reject("--auto and --sandbox are different permissions; choose one")

    if command not in LOCAL_COMMANDS:
        return
    if command == "connect" and words:
        from .connect_command import connect_refusal

        refusal = connect_refusal([*words, *(getattr(args, "task_after_separator", None) or [])])
        if refusal is not None:
            reject(refusal)
    maximum = 0 if command in {"sessions", "models"} else 4 if command == "plugins" else 1
    if len(words) > maximum or getattr(args, "task_after_separator", None):
        syntax = {
            "models": "models",
            "connect": "connect [PROVIDER]",
            "sessions": "sessions",
            "export": "export [SESSION]",
            "jobs": "jobs [JOB]",
            "plugins": "plugins [ACTION ...]",
        }
        reject(f"Unexpected arguments; use gearfifth {syntax[command]}")
    for option in (
        "mode",
        "auto",
        "deny_unapproved",
        "approval",
        "strict",
        "sandbox",
        "sandbox_network",
        "provider",
        "model",
        "endpoint",
        "api_key_env",
        "effort",
        "subagents",
        "helpers",
        "trust_project",
    ):
        value = getattr(args, option)
        if value is not None and value is not False:
            reject(
                f"--{option.replace('_', '-')} sets up a model session; it does not apply to {command}"
            )
    if command in ("models", "connect") and args.workspace is not None:
        reject(f"--workspace does not apply to {command}; it uses only your own settings")
    if command == "connect" and args.json:
        reject(f"gearfifth {command} asks questions; gearfifth models --json lists models")
    if args.tool_step is not None:
        if any(step < 1 for step in args.tool_step):
            reject("--tool-step requires a positive event number from /details")
        if args.format not in (None, "trace"):
            reject("--tool-step selects a trace; use --format trace or omit --format")
    if command == "export" and args.json:
        reject("Use export --format jsonl for a JSONL transcript")
    if command == "jobs":
        if not words and any(
            value is not None and value is not False
            for value in (args.stop, args.forget, args.stream, args.offset)
        ):
            reject("A job ID is required; gearfifth jobs lists the background commands")
        if args.forget and (args.stream is not None or args.offset is not None):
            reject("--forget removes a command's record; omit --stream and --offset")
