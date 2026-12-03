"""``gearfifth mcp``: add, list, test and remove MCP servers without editing TOML.

The servers are saved in the user's ``~/.gearfifth/config.toml``, the only place
that may declare them. Other settings and comments in that file stay as they are,
and every change is checked as the loader would check it before the file is
replaced. Only the names of variables are saved, never their values.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import re
import shlex
import shutil
import signal
import sys
import textwrap
import time
import tomllib
from pathlib import Path

from . import DOCS_URL
from .execution import without_own_environment
from .mcp import McpTool, _Connection, _server_text
from .modes import MODES
from .protocol import GearFifthError

NAME = re.compile(r"[A-Za-z0-9_-]{1,64}\Z")
# A table header as this command writes it and as people usually do: [mcp_servers.NAME].
_HEADER = re.compile(
    r"""\s*\[\s*mcp_servers\s*\.\s*(?:"([^"]*)"|'([^']*)'|([A-Za-z0-9_-]+))\s*\]\s*(?:\#.*)?\Z"""
)
ADD_HINT = (
    "  gearfifth mcp add NAME -- COMMAND [ARGS ...]   a server Gear Fifth starts\n"
    "  gearfifth mcp add NAME --url URL               a server at an address"
)


def invalid(message: str) -> GearFifthError:
    return GearFifthError("invalid_arguments", message)


def config_path(home: Path) -> Path:
    return Path(home) / ".gearfifth" / "config.toml"


def _shown(path: Path, home: Path) -> str:
    try:
        return "~/" + str(path.relative_to(home))
    except ValueError:
        return str(path)


def _read(home: Path) -> tuple[Path, str, dict]:
    """The user configuration: its path, its text and its checked settings.

    A symbolic link is read through, as sessions read it; only a missing file means
    no configuration, as for every session.
    """
    from .config import check_user_config, default_config, read_settings_text

    path = config_path(home)
    text = read_settings_text(path)
    return path, text, check_user_config(text, path) if text.strip() else default_config()


def _write(path: Path, home: Path, text: str, by_hand: str) -> None:
    """Replace the configuration with ``text``; ``by_hand`` says what to do instead.

    A symbolic link is refused, because replacing the file would replace the link.
    """
    from .model_setup import _write_private

    if path.is_symlink():
        raise invalid(
            f"{_shown(path, home)} is a symbolic link, so Gear Fifth does not rewrite it. "
            f"{by_hand} the file it points to by hand; {DOCS_URL}MCP.md shows the settings"
        )
    _write_private(path, text)


def _where(server: dict, environ=None) -> str:
    """What a server starts, as the start finds the program, or its address."""
    from .mcp_sources import started

    environ = os.environ if environ is None else environ
    return started(server, {"PATH": environ.get("PATH", "/usr/bin:/bin")}, Path.cwd())


_VARIABLE_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,127}\Z")
# The starts of tokens that services issue, which fit the form of a variable name;
# such a text is a token typed in place of the name of the variable that holds it.
_TOKEN_PREFIXES = (
    "ghp_",
    "gho_",
    "ghu_",
    "ghs_",
    "ghr_",
    "github_pat_",
    "glpat_",
    "xoxb_",
    "npm_",
    "pypi_",
    "hf_",
    "sk_live_",
    "sk_test_",
    "rk_live_",
    "AKIA",
    "ASIA",
    "AIza",
)


def variable_problem(word: str) -> str | None:
    """Why ``word`` cannot be the name of a variable, or None. The word itself is never
    repeated in the answer: it may be a token typed in place of a name."""
    if not _VARIABLE_NAME.fullmatch(word):
        return (
            "That is not the name of a variable (letters, digits and _, not starting with "
            "a digit). Put the token in a variable, such as export DOCS_TOKEN=..., and give "
            "the variable's name."
        )
    letters = [char for char in word if char.isalpha()]
    mixed = any(char.islower() for char in letters) and any(char.isupper() for char in letters)
    if word.startswith(_TOKEN_PREFIXES) or (
        len(word) >= 24 and mixed and sum(char.isdigit() for char in word) >= 3
    ):
        return (
            "That looks like a token, not the name of a variable; nothing was saved. Put the "
            "token in a variable, such as export DOCS_TOKEN=..., and give the variable's name."
        )
    return None


def _variables(server: dict) -> list[str]:
    return [
        *server.get("env", []),
        *([server["bearer_token_env"]] if server.get("bearer_token_env") else []),
    ]


# ---------------------------------------------------------------- add / remove


def plan_add(text: str, name: str, server: dict) -> str:
    """``text`` with a ``[mcp_servers.NAME]`` table added at its end; no I/O."""
    from .model_setup import _toml_key, _toml_string

    def array(values: list[str]) -> str:
        return "[" + ", ".join(_toml_string(value) for value in values) + "]"

    lines = [f"[mcp_servers.{_toml_key(name)}]"]
    if server.get("url"):
        lines.append(f"url = {_toml_string(server['url'])}")
        if server.get("bearer_token_env"):
            lines.append(f"bearer_token_env = {_toml_string(server['bearer_token_env'])}")
    else:
        lines.append(f"command = {_toml_string(server['command'])}")
        if server.get("args"):
            lines.append(f"args = {array(server['args'])}")
        if server.get("env"):
            lines.append(f"env = {array(server['env'])}")
    updated = text
    if updated and not updated.endswith("\n"):
        updated += "\n"
    if updated.strip():
        updated += "\n"
    updated += "\n".join(lines) + "\n"
    expected = tomllib.loads(text) if text.strip() else {}
    servers = expected.setdefault("mcp_servers", {})
    if not isinstance(servers, dict):
        raise invalid("mcp_servers in your configuration is not a table; fix it first")
    servers[name] = server
    try:
        same = tomllib.loads(updated) == expected
    except ValueError:
        same = False
    if not same:
        raise invalid(
            "Your configuration declares mcp_servers in a form this command cannot extend; "
            f"add a [mcp_servers.{name}] table by hand ({DOCS_URL}MCP.md shows how)"
        )
    return updated


def plan_remove(text: str, name: str) -> str:
    """``text`` without the ``[mcp_servers.NAME]`` table; no I/O.

    Comments and blank lines before the next table stay with it. A server written
    in another form (an inline table, dotted keys) cannot be removed this way.
    """
    kept: list[str] = []
    trailing: list[str] = []
    dropping = False
    for line in text.splitlines(keepends=True):
        stripped = line.strip()
        if stripped.startswith("["):
            kept.extend(trailing)
            trailing = []
            match = _HEADER.match(line.rstrip("\r\n"))
            dropping = (
                bool(match) and next(group for group in match.groups() if group is not None) == name
            )
            if dropping:
                while kept and not kept[-1].strip():
                    kept.pop()
                continue
        elif dropping:
            if not stripped or stripped.startswith("#"):
                trailing.append(line)
            else:
                trailing = []
            continue
        kept.append(line)
    kept.extend(trailing)
    result = "".join(kept)
    expected = tomllib.loads(text)
    del expected["mcp_servers"][name]
    try:
        parsed = tomllib.loads(result)
    except ValueError:
        parsed = None
    if parsed is not None and not expected["mcp_servers"] and "mcp_servers" not in parsed:
        del expected["mcp_servers"]
    if parsed != expected:
        raise invalid(
            f"{name} is written in a form this command cannot change; remove its settings "
            "from your configuration by hand"
        )
    return result


def add(home: Path, name: str, server: dict, environ=None) -> list[str]:
    """Save a server; return what to tell the user."""
    from .config import check_user_config

    environ = os.environ if environ is None else environ
    if not NAME.fullmatch(name):
        raise invalid("Name the server with up to 64 letters, digits, - or _")
    path, text, current = _read(home)
    if name in current["mcp_servers"]:
        raise invalid(
            f"An MCP server named {name} already exists; to replace it, first run: "
            f"gearfifth mcp remove {name}"
        )
    updated = plan_add(text, name, server)
    check_user_config(updated, path)
    _write(path, home, updated, f"Add a [mcp_servers.{name}] table to")
    lines = [f"Added MCP server {name} to {_shown(path, home)}."]
    command = server.get("command")
    if command and "/" not in command:
        reach = without_own_environment({"PATH": environ.get("PATH", "")}, Path.cwd())["PATH"]
        if shutil.which(command, path=reach) is None:
            lines.append(
                f"Note: {command} is not on your PATH now; Gear Fifth looks for it there "
                "when the server starts."
            )
    unset = [variable for variable in _variables(server) if not environ.get(variable)]
    if unset:
        lines.append(f"Set {', '.join(unset)} before you start Gear Fifth.")
    lines.append(f"Check it with: gearfifth mcp test {name}")
    return lines


def remove(home: Path, name: str) -> list[str]:
    """Remove a server from the configuration; its sign-in goes with remove_sign_in."""
    from .config import check_user_config

    path, text, current = _read(home)
    if name not in current["mcp_servers"]:
        raise invalid(f"No MCP server is named {name}; gearfifth mcp list shows them")
    updated = plan_remove(text, name)
    check_user_config(updated, path)
    _write(path, home, updated, f"Remove the [mcp_servers.{name}] table from")
    lines = [f"Removed MCP server {name} from {_shown(path, home)}."]
    trusted = current.get("mcp_trusted_tools", {}).get(name)
    if trusted:
        # They were in its table; a server added later under this name does not get them.
        lines.append(f"Its trusted_tools ({', '.join(trusted)}) were removed with it.")
    return lines


async def remove_sign_in(home: Path, name: str, server: dict, say) -> None:
    """After a server was removed: sign out of it, as gearfifth mcp logout does,
    revoking the tokens where the server offers that.

    Kept when another of the user's servers has the same address, as sign-ins are
    kept by address; nothing is said when there was no sign-in.
    """
    from . import mcp_auth

    if not server.get("url") or server.get("bearer_token_env"):
        return
    _, _, current = _read(home)
    if any(other.get("url") == server["url"] for other in current["mcp_servers"].values()):
        return
    if mcp_auth.status(server["url"], home) is None:
        return
    await mcp_auth.sign_out(name, server, say=say, home=home)


# ------------------------------------------------------------------ list / test


def list_lines(home: Path, environ=None, workspace: Path | None = None) -> list[str]:
    """The user's servers and the servers the project in ``workspace`` declares.

    A project server is listed with the file that declares it and its state: waiting
    for the user's yes, allowed or off in this project, not used or refused. Listing
    starts nothing and changes nothing.
    """
    from .mcp_sources import SessionServers, written_command

    environ = os.environ if environ is None else environ
    path, _, config = _read(home)
    servers = config["mcp_servers"]
    trusted = config.get("mcp_trusted_tools", {})
    project, unused = {}, []
    if workspace is not None:
        try:
            sources = SessionServers(config, Path(workspace), home, environ=environ)
            project, unused = sources.project, sources.unused
        except (GearFifthError, OSError) as error:
            reason = error.message if isinstance(error, GearFifthError) else str(error)
            print(f"Gear Fifth: this project's servers were not read: {reason}", file=sys.stderr)
    if not servers and not project and not unused:
        return ["No MCP servers are set up. Add one with:", ADD_HINT]
    names = [*servers, *project, *(declaration["name"] for declaration in unused)]
    width = max(len(name) for name in names)
    lines = []
    for name, server in sorted(servers.items()):
        lines.append(
            f"{name.ljust(width)}  {'http ' if server.get('url') else 'stdio'}  "
            f"{_where(server, environ)}"
        )
        for variable in _variables(server):
            state = "set" if environ.get(variable) else "not set here"
            lines.append(f"{' ' * width}  uses {variable} ({state})")
        if (signed := sign_in_state(home, name, server)) is not None:
            lines.append(f"{' ' * width}  {signed}")
        if trusted.get(name):
            lines.append(f"{' ' * width}  runs without asking: {', '.join(trusted[name])}")
    for declaration in [*sorted(project.values(), key=lambda d: d["name"]), *unused]:
        name, written = declaration["name"], declaration.get("written")
        kind = "http " if isinstance(written, dict) and "url" in written else "stdio"
        lines.append(f"{name.ljust(width)}  {kind}  {written_command(declaration)}")
        lines.append(
            f"{' ' * width}  in {declaration['source']} · {_project_state(declaration, sources)}"
        )
    count = len(servers)
    where = f"{count} server{'s' if count != 1 else ''} in {_shown(path, home)}"
    if project or unused:
        where += f" and {len(project) + len(unused)} in this project"
    lines.append(f"{where}. Check one with: gearfifth mcp test NAME")
    return lines


def _project_state(declaration: dict, sources) -> str:
    if declaration.get("unused"):
        return "not used: " + declaration["unused"]
    if declaration["refused"]:
        return "refused: " + declaration["refused"]
    if declaration["missing"]:
        return f"needs {', '.join(declaration['missing'])} set before Gear Fifth starts"
    answer = sources.answer(declaration["name"])
    if answer is None:
        return "waiting for your yes (/mcp in a session asks)"
    if answer == "no":
        return "off in this project (you said no)"
    return "allowed in this project"


async def test(home: Path, name: str, workspace: Path, say=print, environ=None) -> int:
    """Start or connect to one server, list its tools, and stop it. Changes no setting."""
    from .providers.registry import credential_variables

    environ = os.environ if environ is None else environ
    _, _, config = _read(home)
    server = config["mcp_servers"].get(name)
    if server is None:
        from .mcp_sources import SessionServers

        declaration = SessionServers(config, workspace, home, environ=environ).project.get(name)
        if declaration is not None:
            # A project's server starts only after the user's yes, which /mcp asks for.
            raise invalid(
                f"{name} is declared in {declaration['source']} of this project; /mcp in a "
                "session shows it and asks before it can start"
            )
        raise invalid(f"No MCP server is named {name}; gearfifth mcp list shows them")
    tool = McpTool({name: server}, env=environ, provider_key_env=credential_variables(config))
    settings, env, bearer, _, missing = tool.servers[name]
    if missing:
        raise invalid(
            f"MCP server {name} needs {', '.join(missing)}; set it in this shell, then test again"
        )
    say(f"Testing {name}: {_where(server, environ)}")
    seconds = server.get("timeout_ms", 30_000) / 1000
    connection = _Connection(settings, env, bearer, workspace, name)
    started = time.monotonic()
    names: list[str] = []
    try:
        try:
            await asyncio.wait_for(connection.start(), seconds)
        except asyncio.TimeoutError:
            raise GearFifthError(
                "timeout",
                f"MCP server {name} did not start within {seconds:g} s. A server that npx or "
                "uvx downloads first can take longer; run the test again, or raise its "
                "timeout_ms",
            ) from None
        cursor = None
        from .mcp import listed_items

        for _ in range(50):
            page = await asyncio.wait_for(
                connection.request("tools/list", {"cursor": cursor} if cursor else {}), seconds
            )
            names += [
                _server_text(tool.get("name"), 128)
                for tool in listed_items(connection, page, "tools", "tools list")
                if isinstance(tool, dict)
            ]
            cursor = page.get("nextCursor")
            if not cursor:
                break
    except asyncio.TimeoutError:
        raise GearFifthError(
            "timeout", f"MCP server {name} did not list its tools within {seconds:g} s"
        ) from None
    finally:
        await connection.close()
    took = time.monotonic() - started
    count = len(names)
    say(f"It answered in {took:.1f} s and offers {count} tool{'s' if count != 1 else ''}:")
    for line in textwrap.wrap(", ".join(names) or "(none)", 76):
        say("  " + line)
    permitted = server.get("allowed_tools")
    if permitted is not None:
        say(f"allowed_tools limits sessions to: {', '.join(permitted) or '(none)'}")
    if sign_in_state(home, name, server) == "signed in":
        say(f"Signed in; gearfifth mcp logout {name} signs out.")
    say(_session_use(config, name))
    return 0


def _session_use(config: dict, name: str | None = None) -> str:
    """Whether sessions started with the user's settings can use a server, and how."""
    if "mcp" in config["denied_tools"]:
        return (
            'denied_tools in your configuration includes "mcp", so sessions do not offer MCP '
            "tools; remove it from that list to use this server."
        )
    trusted = config.get("mcp_trusted_tools", {}).get(name)
    if (config.get("enforcement") or {}).get("kind") == "os":
        # [isolation] starts sessions in Sandbox mode, which asks nothing.
        return (
            "Sessions you start now begin on Sandbox ([isolation]), which asks nothing, "
            + (f"so only {', '.join(trusted)} run there" if trusted else "so none of its tools run")
            + "; on Ask or Auto (Shift-Tab) each call asks you first."
        )
    line = "Sessions you start now can use it in Build mode; " + ASKS
    return line + (
        f"; {', '.join(trusted)} run without asking (trusted_tools)." if trusted else "."
    )


# How a session uses MCP servers, in every isolation and approval; see policy.MCP_TOOL.
ASKS = "each call asks you first, also on Auto"


# ------------------------------------------------------------- session status


def mode_line(mode: str, settings: dict | None = None) -> str:
    """Whether the session's mode offers MCP tools, and how they are asked.

    Only Build mode offers them: Plan only reads, and TDD keeps every change
    in its test cycle, while Gear Fifth cannot see what an external tool changes.
    """
    settings = settings or {}
    if "mcp" in settings.get("denied_tools", []):
        return 'denied_tools includes "mcp", so this session offers no MCP tools.'
    if mode in MODES and (MODES[mode].read_only or not MODES[mode].external):
        return f"Unavailable in {MODES[mode].title} mode; /mode build switches to Build mode."
    trusted = any(settings.get("mcp_trusted_tools", {}).values())
    if (settings.get("enforcement") or {}).get("kind") == "os":
        # Sandbox mode asks nothing: it refuses what it would have to ask.
        return (
            "Available in Build mode; Sandbox asks nothing, so only tools in "
            "trusted_tools run. Switch to Ask or Auto (Shift-Tab) to be asked about the others."
        )
    return f"Available in Build mode; {ASKS}." + (
        " Tools in trusted_tools run without asking." if trusted else ""
    )


def server_line(name: str, tool: McpTool, sources) -> str:
    """One server for /mcp: its command or address, where it is declared, its state."""
    from .mcp_sources import connected, started, written_command

    if sources is not None:
        declaration = sources.project.get(name)
        entry = tool.servers.get(name) if tool is not None else None
        shown = (
            written_command(declaration)
            if declaration
            else started(entry[0], entry[1], Path.cwd())
            if entry
            else ""
        )
        return f"{name}: {shown} · {sources.origin(name)} · {sources.state(name, tool)}"
    config, env, _, _, missing = tool.servers[name]
    if missing:
        state = f"needs {', '.join(missing)} set before Gear Fifth starts"
    else:
        state = "connected" if connected(tool, name) else "not started yet"
    return f"{name}: {started(config, env, Path.cwd())} · {state}"


def session_status(
    tool: McpTool | None,
    mode: str,
    enforcement: dict | None = None,
    isolation_after_ask: dict | None = None,
    settings: dict | None = None,
    events=(),
) -> str:
    """What ``/mcp`` shows outside the full-screen terminal: each server, where it is
    declared and its state, whether the mode offers them, and how to add one.

    ``events`` are the session's journal, from which a server that failed to start is
    known (SessionServers.read_journal). The isolation and where /ask leads change
    nothing here: MCP calls are asked in every one (policy.MCP_TOOL).
    """
    sources = getattr(tool, "sources", None)
    if sources is not None:
        sources.read_journal(events)
        names = sources.names()
    else:
        names = sorted(tool.server_names()) if tool is not None else []
    if not names:
        return (
            "No MCP servers are set up. Add one in a terminal with:\n"
            + ADD_HINT
            + "\nthen start a new session."
        )
    lines = [server_line(name, tool, sources) for name in names]
    lines.append(mode_line(mode, settings))
    if sources is not None and any(
        sources.state(name, tool) == "waiting for your yes" for name in sources.project
    ):
        lines.append("/mcp in the full-screen terminal shows a project's server and asks.")
    lines.append("Add another in a terminal with gearfifth mcp add; see gearfifth help mcp.")
    return "\n".join(lines)


# ------------------------------------------------------------------- sign-in


def sign_in_state(home: Path, name: str, server: dict) -> str | None:
    """What ``list`` says about a server's sign-in, or None when there is nothing to say.

    "signed in", or "sign-in needed" / "sign-in expired" with the command that signs
    in. Only a server at an address without a fixed token signs in.
    """
    from . import mcp_auth

    if not server.get("url") or server.get("bearer_token_env"):
        return None
    try:
        state = mcp_auth.status(server["url"], home)
    except GearFifthError as error:
        return f"sign-in unknown: {error.message}"
    if state in ("sign-in needed", "sign-in expired"):
        return f"{state}: gearfifth mcp login {name}"
    return state


def _say(line: str) -> None:
    _print([line])


def _line_question(lines):
    """A yes-or-no question answered with a line read by ``lines``, or None."""
    if lines is None:
        return None

    async def ask(question: str) -> bool:
        sys.stdout.write(f"{question} [y/N] ")
        sys.stdout.flush()
        answer = await lines()
        return answer is not None and answer.strip().lower() in ("y", "yes")

    return ask


def _terminal_lines():
    """Read lines typed at the terminal, or None when standard input is not one."""
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        return None
    from .terminal import InputReader

    return InputReader().line


def sign_in_command(home: Path, action: str, name: str) -> int:
    """``gearfifth mcp login NAME`` and ``gearfifth mcp logout NAME``."""
    from . import mcp_auth

    _, _, config = _read(home)
    server = config["mcp_servers"].get(name)
    if server is None:
        raise invalid(f"No MCP server is named {name}; gearfifth mcp list shows them")
    if action == "logout":
        asyncio.run(mcp_auth.sign_out(name, server, say=_say, home=home))
        return 0
    lines = _terminal_lines()
    flow = mcp_auth.sign_in(
        name,
        server,
        say=_say,
        pasted=lines,
        ask=_line_question(lines),
        home=home,
        workspace=Path.cwd(),
    )
    status = asyncio.run(_until_signal(flow))
    return status if isinstance(status, int) and not isinstance(status, bool) else 0


async def offer_sign_in(
    home: Path, name: str, server: dict, ask, *, say=_say, opener=None, workspace=None
) -> int:
    """After ``add``: when the server asks for sign-in, offer it at once.

    ``ask`` reads the answer to a question, as a line; it also reads an address
    pasted during the sign-in.
    """
    from . import mcp_auth

    try:
        challenge = await mcp_auth.probe(
            name, server, workspace, min(10, server.get("timeout_ms", 30_000) / 1000)
        )
    except GearFifthError:
        return 0  # gearfifth mcp test says what is wrong
    if challenge is None:
        return 0
    mcp_auth.remember_needed(server["url"], home)
    say(f"{name} needs you to sign in.")
    sys.stdout.write("Sign in now? [Y/n] ")
    sys.stdout.flush()
    answer = await ask()
    if answer is None or answer.strip().lower() not in ("", "y", "yes"):
        say(f"Sign in later with: gearfifth mcp login {name}")
        return 0
    await mcp_auth.sign_in(
        name,
        server,
        say=say,
        opener=opener,
        pasted=ask,
        ask=_line_question(ask),
        home=home,
        workspace=workspace,
    )
    return 0


def _offer_after_add(home: Path, name: str, server: dict) -> int:
    lines = _terminal_lines()
    if not server.get("url") or server.get("bearer_token_env") or lines is None:
        return 0
    return asyncio.run(_until_signal(offer_sign_in(home, name, server, lines)))


async def session_sign_in(commands, argument: str) -> None:
    """``/mcp login NAME`` in a session: the sign-in in the browser, as the command runs it."""

    words = argument.split()
    if len(words) != 2:
        raise ValueError("Use /mcp login NAME; /mcp shows the servers")
    await sign_in_flow(commands, words[1])


async def sign_in_flow(commands, name: str) -> None:
    """The sign-in of /mcp login NAME and of /mcp's Sign in, one flow for both.

    A server that is off now, such as a project's server that waits for the user's
    yes, is not contacted: the yes comes first, then the sign-in. After a sign-in
    the server's connection starts afresh, with the new token.
    """
    from . import mcp_auth

    tool = (getattr(commands.tools, "integrations", None) or {}).get("mcp")
    server = tool.servers.get(name) if tool is not None else None
    sources = getattr(tool, "sources", None)
    reason = sources.why_off(name) if sources is not None else None
    if reason is not None:
        raise ValueError(f"{reason}; allow it or turn it on in /mcp first, then sign in")
    if server is None:
        raise ValueError(f"No MCP server is named {name} in this session; /mcp shows them")
    terminal = commands.terminal
    if getattr(terminal, "screen", None) is None:
        commands.show(f"Sign in from a terminal with: gearfifth mcp login {name}")
        return
    if getattr(terminal, "active_cancel", None) is not None:
        commands.show("Something is running; sign in once it is done.")
        return

    async def ask(question: str) -> bool:
        from .terminal_picker import Choice, Picker

        picker = Picker(
            question,
            [Choice("no", "n  No, do not sign in"), Choice("yes", "y  Yes, sign in for it")],
            current="no",
            hint="y or n",
            shortcuts={"y": "yes", "n": "no"},
        )
        return await terminal.choose(picker) == "yes"

    async def flow(cancel):
        return await mcp_auth.sign_in(
            name, server[0], say=commands.show, ask=ask, cancel=cancel, session=True
        )

    if await commands.run_cancellable(flow):
        await tool.disconnect([name])
        if sources is not None:
            sources.failures.pop(name, None)


async def sign_out_flow(commands, name: str) -> None:
    """/mcp's Sign out: gearfifth mcp logout NAME, without leaving the session."""
    from . import mcp_auth

    tool = (getattr(commands.tools, "integrations", None) or {}).get("mcp")
    server = tool.servers.get(name) if tool is not None else None
    if server is None:
        raise ValueError(f"No MCP server is named {name} in this session; /mcp shows them")
    await tool.disconnect([name])
    await mcp_auth.sign_out(name, server[0], say=commands.show)


# ----------------------------------------------------------------- command line


class _Parser(argparse.ArgumentParser):
    def error(self, message: str):
        raise invalid(f"{message}. Usage: {self.usage}")


def _add_server(words: list[str], command: list[str] | None) -> tuple[str, dict]:
    parser = _Parser(
        prog="gearfifth mcp add",
        usage="gearfifth mcp add NAME -- COMMAND [ARGS ...] | gearfifth mcp add NAME --url URL",
        add_help=False,
        allow_abbrev=False,
    )
    parser.add_argument("name")
    parser.add_argument("--url")
    parser.add_argument("--token-env", metavar="VARIABLE")
    parser.add_argument("--env", action="append", default=[], metavar="VARIABLE")
    for value in [*words, *(command or [])]:
        try:
            value.encode("utf-8")
        except UnicodeEncodeError:
            # Bytes that are not UTF-8 arrive as surrogates; the file holds only UTF-8.
            shown = os.fsencode(value).decode("utf-8", "backslashreplace")
            raise invalid(
                f"The argument {shown} is not valid UTF-8, and config.toml can only hold "
                "UTF-8 text; use a name or path that is valid UTF-8"
            ) from None
    args = parser.parse_args(words)
    for variable in [*args.env, *([args.token_env] if args.token_env else [])]:
        problem = variable_problem(variable)
        if problem:
            raise invalid(problem)
    if command is not None and not command:
        raise invalid("Give the command that starts the server after --")
    if (command is not None) == (args.url is not None):
        raise invalid(
            "Give either -- COMMAND [ARGS ...] for a server Gear Fifth starts, or --url URL "
            "for a server that runs at an address"
        )
    if args.url is not None:
        if args.env:
            raise invalid("--env is for servers Gear Fifth starts; use --token-env with --url")
        server = {"url": args.url}
        if args.token_env:
            server["bearer_token_env"] = args.token_env
        return args.name, server
    if args.token_env:
        raise invalid("--token-env is for --url servers; use --env VARIABLE to pass a variable")
    server = {"command": command[0]}
    if command[1:]:
        server["args"] = command[1:]
    if args.env:
        server["env"] = list(dict.fromkeys(args.env))
    return args.name, server


async def _until_signal(work) -> int:
    """Await ``work``; SIGTERM or SIGHUP (a closed terminal) cancels it.

    The cancellation runs ``test``'s ``finally``, which stops the server it started.
    The status is then 128 plus the signal's number, as elsewhere in the CLI. A signal
    Gear Fifth was started with ignored, as nohup does for SIGHUP, stays ignored.
    """
    loop = asyncio.get_running_loop()
    task = asyncio.ensure_future(work)
    received: list[int] = []

    def stop(number: int) -> None:
        if not received:
            task.cancel()
        received.append(number)

    earlier = {
        number: handler
        for number in (signal.SIGTERM, signal.SIGHUP)
        if (handler := signal.getsignal(number)) != signal.SIG_IGN
    }
    for number in earlier:
        loop.add_signal_handler(number, stop, number)
    try:
        return await task
    except asyncio.CancelledError:
        if not received:
            raise
        return 128 + received[0]
    finally:
        for number, handler in earlier.items():
            loop.remove_signal_handler(number)
            signal.signal(number, handler)


def _print(lines) -> None:
    from .presentation import sanitize

    for line in lines:
        print(sanitize(line), flush=True)


def main(argv: list[str], home: Path | None = None) -> int:
    """Run ``gearfifth mcp ARGV``; return the exit status."""
    from . import mcp_auth
    from .cli_arguments import MCP_ACTIONS, command_help
    from .presentation import sanitize

    home = Path.home() if home is None else home
    words, command = list(argv), None
    if "--" in words:
        separator = words.index("--")
        words, command = words[:separator], words[separator + 1 :]
    try:
        if {"-h", "--help"} & set(words) or words[:1] == ["help"]:
            print(command_help("mcp"), end="")
            return 0
        action, rest = (words[0], words[1:]) if words else ("list", [])
        if action != "add" and command is not None:
            raise invalid("Only gearfifth mcp add takes a command after --")
        if action == "add":
            name, server = _add_server(rest, command)
            _print(add(home, name, server))
            return _offer_after_add(home, name, server)
        elif action == "list" and not rest:
            _print(list_lines(home, workspace=Path.cwd()))
        elif action in {"test", "remove"} and len(rest) == 1:
            if action == "remove":
                _, _, current = _read(home)
                server = current["mcp_servers"].get(rest[0], {})
                _print(remove(home, rest[0]))
                asyncio.run(remove_sign_in(home, rest[0], server, _say))
            else:
                testing = test(home, rest[0], Path.cwd(), lambda line: _print([line]))
                return asyncio.run(_until_signal(testing))
        elif action in {"login", "logout"} and len(rest) == 1:
            return sign_in_command(home, action, rest[0])
        else:
            usage = (
                "Use gearfifth mcp add, list, test NAME, remove NAME, login NAME or logout NAME; "
                "gearfifth help mcp "
            )
            if action in MCP_ACTIONS or command is not None:
                raise invalid(usage + "explains them")
            # Not an action: perhaps a task that starts with the word mcp.
            raise invalid(
                usage
                + "explains them. To send these words as a task, use: "
                + shlex.join(["gearfifth", "--", "mcp", *words])
            )
        return 0
    except mcp_auth.SignInNeeded as error:
        if error.reason == "needed":
            try:
                mcp_auth.remember_needed(error.url, home)
            except (GearFifthError, OSError):
                pass
        print("Gear Fifth: " + sanitize(error.text(session=False)), file=sys.stderr)
        return 1
    except GearFifthError as error:
        print("Gear Fifth: " + sanitize(error.message), file=sys.stderr)
        return 1 if error.code in {"io", "timeout"} else 2
    except OSError as error:
        # The configuration file or its folder could not be read or written.
        print("Gear Fifth: " + sanitize(str(error)), file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130
