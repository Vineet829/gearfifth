"""Where a session's MCP servers come from, which of them it may use, and their states.

The user's configuration and the plugins the user enabled declare servers the user
chose. A project declares servers too, in .mcp.json and in its .gearfifth/config.toml
(config.project_servers), and a cloned repository could carry any command there. So
a project server is never started and its tools are never offered until the user
has seen its declaration and said yes for this project and this exact declaration;
a changed declaration asks again. The answers are kept in the user's state folder
(ProjectAnswers), never in the project. A name the user's configuration or a
plugin declares is theirs: a project declaration of the same name is not used, and
the session says so.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import os
import re
import shlex
from pathlib import Path

from .config import filled_in, project_servers, referenced
from .execution.storage import load_json, lock_file, save_json
from .mcp import MAX_FAILURES
from .protocol import GearFifthError
from .providers.common import hide_in_records

# At most this many answers are kept for one project; the oldest go first.
MAX_ANSWERS = 256
MAX_SERVERS = 32
DIGEST = re.compile(r"[0-9a-f]{64}\Z")
USER_FILE = "~/.gearfifth/config.toml"


class ProjectAnswers:
    """The user's yes or no to each project server, in ~/.gearfifth/mcp-projects.

    One private file per project folder holds, for each server name, the file that
    declared it, the SHA-256 of the declaration the user answered, and the answer.
    """

    def __init__(self, home: Path, workspace: Path):
        self.workspace = str(Path(workspace).resolve())
        scope = hashlib.sha256(self.workspace.encode()).hexdigest()
        self.path = Path(home) / ".gearfifth" / "mcp-projects" / f"{scope}.json"

    def load(self) -> dict[str, dict]:
        """The answers by server name; raises io when the file is damaged."""
        if not self.path.exists() and not self.path.is_symlink():
            return {}
        value = load_json(self.path, 256 * 1024)
        rows = value.get("servers")
        valid = (
            value.get("schema") == 1
            and value.get("workspace") == self.workspace
            and isinstance(rows, dict)
            and len(rows) <= MAX_ANSWERS
            and all(
                isinstance(row, dict)
                and set(row) == {"source", "sha256", "answer"}
                and isinstance(row["source"], str)
                and isinstance(row["sha256"], str)
                and DIGEST.fullmatch(row["sha256"])
                and row["answer"] in {"yes", "no"}
                for row in rows.values()
            )
        )
        if not valid:
            raise GearFifthError("io", "the file that keeps them is damaged")
        return rows

    def record(self, declaration: dict, answer: str) -> None:
        """Keep ``answer`` ("yes" or "no") for exactly this declaration."""
        if answer not in {"yes", "no"}:
            raise GearFifthError("invalid_arguments", "Answer yes or no")
        with lock_file(self.path.with_suffix(".lock"), timeout=2):
            try:
                rows = self.load()
            except GearFifthError:
                rows = {}  # a damaged file is replaced by the answer given now
            rows.pop(declaration["name"], None)
            rows[declaration["name"]] = {
                "source": declaration["source"],
                "sha256": bound(declaration),
                "answer": answer,
            }
            while len(rows) > MAX_ANSWERS:
                rows.pop(next(iter(rows)))
            save_json(self.path, {"schema": 1, "workspace": self.workspace, "servers": rows})


def bound(declaration: dict) -> str:
    """What an answer about a project's server is bound to: its declaration as the
    file writes it and, for a program, the program the question showed (its path
    and where a link leads), so that another program found the same way asks again."""
    program = declaration.get("program")
    if not program:
        return declaration["sha256"]
    real = declaration.get("program_real") or os.path.realpath(program)
    return hashlib.sha256("\0".join([declaration["sha256"], program, real]).encode()).hexdigest()


def answer_of(rows: dict[str, dict], declaration: dict) -> str | None:
    """The answer given to exactly this declaration, or None."""
    row = rows.get(declaration["name"])
    if row and row["source"] == declaration["source"] and row["sha256"] == bound(declaration):
        return row["answer"]
    return None


# Variables a project file may not set for its server: each changes which program or
# library starts (the program's search path, the dynamic loader, the language
# runtimes' module paths and start-up options, and the settings and registries of
# the package runners npx, uvx and pip), so the question could not show what runs.
LOADER_VARIABLES = frozenset(
    {
        "PATH",
        "HOME",
        "XDG_CONFIG_HOME",
        "XDG_DATA_HOME",
        "PYTHONPATH",
        "PYTHONHOME",
        "PYTHONSTARTUP",
        "PYTHONUSERBASE",
        "PYTHONPLATLIBDIR",
        "PYTHONEXECUTABLE",
        "NODE_OPTIONS",
        "NODE_PATH",
        "PERL5LIB",
        "PERL5OPT",
        "PERLLIB",
        "RUBYLIB",
        "RUBYOPT",
        "GEM_HOME",
        "GEM_PATH",
        "BUNDLE_GEMFILE",
        "BASH_ENV",
        "ENV",
        "ZDOTDIR",
        "JAVA_TOOL_OPTIONS",
        "_JAVA_OPTIONS",
        "JDK_JAVA_OPTIONS",
        "CLASSPATH",
        "GOFLAGS",
        "GOPROXY",
        "DENO_DIR",
        "BUN_INSTALL",
    }
)
LOADER_PREFIXES = ("LD_", "DYLD_", "NPM_CONFIG_", "UV_", "PIP_", "PIPX_", "YARN_", "COREPACK_")


def loader_variable(name: str) -> bool:
    """Whether a variable changes which program or library starts (LOADER_VARIABLES)."""
    upper = name.upper()
    return upper in LOADER_VARIABLES or upper.startswith(LOADER_PREFIXES)


def written_command(declaration: dict) -> str:
    """The command or address of a project declaration, as the file writes it."""
    written = declaration.get("written")
    if not isinstance(written, dict):
        return ""
    if isinstance(written.get("url"), str):
        return written["url"]
    command, args = written.get("command"), written.get("args", [])
    if not isinstance(command, str):
        return ""
    words = (
        [command, *(arg for arg in args if isinstance(arg, str))]
        if isinstance(args, list)
        else [command]
    )
    return shlex.join(words)


def where(server: dict) -> str:
    """The command or address of a server in Gear Fifth's form, on one line."""
    if server.get("url"):
        return server["url"]
    return shlex.join([server["command"], *server.get("args", [])])


def started(server: dict, env, workspace) -> str:
    """What a server starts, on one line: the program as the start finds it (its
    absolute path, mcp.resolve_program) and its arguments; or its address."""
    if server.get("url"):
        return server["url"]
    from .mcp import ProgramNotFound, server_program

    try:
        program = server_program(server, env, workspace)
    except ProgramNotFound:
        return where(server) + " (not found on its PATH)"
    return shlex.join([program, *server.get("args", [])])


class SessionServers:
    """A session's MCP servers: where each is declared, and whether it may be used.

    ``servers()`` gives the McpTool every declaration it can start once allowed;
    ``filter`` and ``check`` (McpTool.source_filter and source_check) keep a server
    away from the model while it waits for the user's yes, was turned off for this
    session, or belongs to a disabled plugin. ``warnings`` are said when the session
    starts.
    """

    def __init__(self, config: dict, workspace: Path, home: Path, plugins=None, environ=None):
        environ = os.environ if environ is None else environ
        self.environ = environ
        # The McpTool that uses these servers, once attach gave it the allowed ones.
        self.tool = None
        self.workspace, self.home = Path(workspace), Path(home)
        self.user = dict(config.get("mcp_servers", {}))
        self.plugins = plugins
        self.plugin_servers = dict(getattr(plugins, "servers", {}) or {})
        self.answers = ProjectAnswers(home, workspace)
        declarations, self.warnings = project_servers(workspace, config, environ, home)
        try:
            self.rows = self.answers.load()
        except GearFifthError as error:
            self.rows = {}
            self.warnings.append(
                f"Your answers about this project's MCP servers could not be read ({error.message}); "
                "they wait for your yes again"
            )
        # The declaration each project name stands for, and the ones that are not used.
        self.project: dict[str, dict] = {}
        self.unused: list[dict] = []
        taken = len(self.user) + len(self.plugin_servers)
        for declaration in declarations:
            name = declaration["name"]
            if name in self.user or name in self.plugin_servers or name in self.project:
                owner = (
                    "your configuration"
                    if name in self.user
                    else "a plugin"
                    if name in self.plugin_servers
                    else self.project[name]["source"]
                )
                declaration["unused"] = f"{owner} declares a server named {name}, which is used"
                self.unused.append(declaration)
                continue
            if declaration["refused"] is None and taken >= MAX_SERVERS:
                declaration["server"] = None
                declaration["refused"] = f"a session can use at most {MAX_SERVERS} MCP servers"
            if declaration["refused"] is None and declaration["server"] is not None:
                self._find_program(declaration)
            self.project[name] = declaration
            taken += declaration["server"] is not None
        self.off: set[str] = set()
        # The last failure of each server in this session, its tool count, and the
        # number of resources and prompts it offers (mcp_content.offered_counts).
        self.failures: dict[str, str] = {}
        self.counts: dict[str, tuple[int, int]] = {}
        self.offered: dict[str, dict[str, int | None]] = {}
        # Where read_journal continues, and MCP calls requested but not finished yet.
        self.journal_start = 0
        self._calls: dict[object, object] = {}
        self._notice()

    def _find_program(self, declaration: dict) -> None:
        """Refuse a declaration that sets how its program is found, and find the
        program a stdio declaration starts, as the start will (mcp.resolve_program),
        for the question to show and the answer to be bound to (``bound``)."""
        server = declaration["server"]
        refused = sorted(key for key in server.get("values", {}) if loader_variable(key))
        if refused:
            declaration["server"] = None
            declaration["refused"] = (
                f"it sets {refused[0]}, which changes which program or library starts; a "
                "project file cannot set it"
            )
            return
        if not server.get("command"):
            return
        from .mcp import ProgramNotFound, server_program

        # Only the command word is filled in here, to find the program the question
        # shows; the server's other values wait for the yes (filled_in).
        filled, _, _ = filled_in({"command": server["command"]}, self.environ)
        try:
            declaration["program"] = server_program(
                filled, {"PATH": self.environ.get("PATH", "/usr/bin:/bin")}, self.workspace
            )
            declaration["program_real"] = os.path.realpath(declaration["program"])
        except ProgramNotFound as error:
            declaration["server"] = None
            declaration["refused"] = error.message[:1].lower() + error.message[1:]

    def _notice(self) -> None:
        for declaration in self.unused:
            self.warnings.append(
                f"MCP server {declaration['name']} in {declaration['source']} is not used: "
                f"{declaration['unused']}"
            )
        waiting: dict[str, list[str]] = {}
        refused = []
        for name, declaration in sorted(self.project.items()):
            if declaration["refused"]:
                refused.append(
                    f"MCP server {name} in {declaration['source']} cannot be used: "
                    f"{declaration['refused']}"
                )
            elif self.answer(name) is None:
                waiting.setdefault(declaration["source"], []).append(name)
        self.warnings.extend(refused[:3])
        if len(refused) > 3:
            self.warnings.append(
                f"{len(refused) - 3} more of this project's MCP servers cannot be used; "
                "/mcp shows why"
            )
        if waiting:
            listed = "; ".join(
                f"{', '.join(names)} in {source}" for source, names in waiting.items()
            )
            self.warnings.append(
                "This project declares MCP servers that stay off until you allow them: "
                f"{listed}. /mcp shows each one and asks."
            )

    # ------------------------------------------------------------------ reads

    def servers(self) -> dict[str, dict]:
        """The servers an McpTool starts with: the user's and the enabled plugins'.

        A project's servers join it only once the user said yes (attach), so that their
        variables are read only then.
        """
        return {**self.user, **self.plugin_servers}

    def attach(self, tool) -> None:
        """Give ``tool`` every project server the user allowed; keep it for later yeses."""
        self.tool = tool
        for name in sorted(self.project):
            if self.answer(name) == "yes":
                self._give(name)

    def _give(self, name: str) -> None:
        """Fill in an allowed project server's variables and let the tool use it."""
        declaration = self.project[name]
        if self.tool is None or declaration["server"] is None or name in self.tool.servers:
            return
        config, values, headers = filled_in(declaration["server"], self.environ)
        # Each variable of the user's it passes on stays out of the session's records,
        # as a model key does; the project's own values are in its file anyway.
        for variable in referenced(declaration["server"]):
            hide_in_records(self.environ.get(variable))
        try:
            self.tool.add_server(
                name,
                config,
                values=values,
                headers=headers,
                program=declaration.get("program"),
                program_real=declaration.get("program_real"),
            )
        except GearFifthError as error:
            declaration["server"] = None
            declaration["refused"] = error.message[:1].lower() + error.message[1:]

    def names(self) -> list[str]:
        """Every declared name, for /mcp and gearfifth mcp list."""
        return sorted({*self.user, *self.plugin_servers, *self.project})

    def origin(self, name: str) -> str:
        """Where a server is declared, in a few words."""
        if name in self.user:
            return USER_FILE
        if name in self.plugin_servers:
            owner = getattr(self.plugins, "server_owners", {}).get(name, "")
            return f"plugin {owner}".strip()
        declaration = self.project.get(name)
        return f"{declaration['source']} in this project" if declaration else ""

    def answer(self, name: str) -> str | None:
        declaration = self.project.get(name)
        return answer_of(self.rows, declaration) if declaration else None

    def why_off(self, name: str) -> str | None:
        """Why the model may not use a server now, or None when it may."""
        declaration = self.project.get(name)
        if declaration is not None:
            if declaration["refused"] or declaration["missing"] or declaration["server"] is None:
                return f"MCP server {name} in {declaration['source']} cannot be used"
            answer = self.answer(name)
            if answer is None:
                return (
                    f"MCP server {name} is declared by this project and waits for the user's "
                    "yes in /mcp"
                )
            if answer == "no":
                return f"The user turned MCP server {name} off in this project"
        if name in self.off:
            return f"The user turned MCP server {name} off for this session"
        return None

    def filter(self, names) -> set[str]:
        """McpTool.source_filter: the servers the model may be offered now."""
        if self.plugin_servers and self.plugins is not None:
            names = self.plugins.filter_servers(names)
        return {name for name in names if self.why_off(name) is None}

    def check(self, name: str) -> None:
        """McpTool.source_check: refuse a server the model may not use now."""
        if self.plugin_servers and self.plugins is not None:
            self.plugins.check_server(name)
        reason = self.why_off(name)
        if reason is not None:
            raise GearFifthError("policy_denied", reason)

    # ----------------------------------------------------------------- writes

    def allow(self, name: str, yes: bool) -> None:
        """Keep the user's answer to a project server, for this exact declaration."""
        declaration = self.project[name]
        answer = "yes" if yes else "no"
        self.answers.record(declaration, answer)
        self.rows = {**self.rows, name: {**_row(declaration), "answer": answer}}
        if yes:
            self._give(name)

    def turn(self, name: str, on: bool) -> None:
        """Turn a server on or off for this session."""
        if on:
            self.off.discard(name)
        else:
            self.off.add(name)

    def add_user_server(self, name: str, server: dict) -> None:
        """A server the user added in this session, saved in their configuration.

        It starts from nothing that was kept for another server of that name."""
        self.user[name] = server
        self.project.pop(name, None)
        self.off.discard(name)
        for kept in (self.failures, self.counts, self.offered):
            kept.pop(name, None)

    def remove_user_server(self, name: str) -> None:
        """A server the user removed from their configuration in this session."""
        self.user.pop(name, None)
        self.off.discard(name)
        for kept in (self.failures, self.counts, self.offered):
            kept.pop(name, None)

    # ----------------------------------------------------------------- states

    def state(self, name: str, tool) -> str:
        """The state of one server in this session, in a few words."""
        declaration = self.project.get(name)
        if declaration is not None:
            if declaration["refused"]:
                return "refused: " + declaration["refused"]
            if declaration["missing"]:
                return f"needs {', '.join(declaration['missing'])} set before Gear Fifth starts"
            answer = self.answer(name)
            if answer is None:
                return "waiting for your yes"
            if answer == "no":
                return "off in this project (you said no)"
        if name in self.off:
            return "off for this session"
        if self.plugins is not None and name in self.plugin_servers:
            if name not in self.plugins.filter_servers({name}):
                return "off: its plugin is disabled"
        entry = getattr(tool, "servers", {}).get(name) if tool is not None else None
        if entry is not None and entry[4]:
            return f"needs {', '.join(entry[4])} set before Gear Fifth starts"
        signed = sign_in_state(tool, name)
        if signed in {"sign-in needed", "sign-in expired"}:
            return signed
        health = getattr(getattr(tool, "connections", None), "health", {}).get(name)
        if health is not None and health.failures >= MAX_FAILURES:
            return f"failed {MAX_FAILURES} times in a row; reconnect to try again"
        if tool is not None and connected(tool, name):
            count = self.counts.get(name)
            state = "connected"
            if count is not None:
                offered, total = count
                if offered == total:
                    state += f" · {total} tool{'s' if total != 1 else ''}"
                else:
                    state += f" · {offered} of {total} tools offered"
            state += self._offered_text(name)
        elif name in self.failures:
            # The server is named already: "failed: could not start: ...".
            state = "failed: " + self.failures[name].removeprefix(f"MCP server {name} ")
        else:
            state = "not started yet"
        return state + (" · signed in" if signed == "signed in" else "")

    def _offered_text(self, name: str) -> str:
        """ " · 12 resources, 3 prompts", for the kinds a server offers, when known."""
        offered = self.offered.get(name) or {}
        parts = [
            f"{count} {kind if count != 1 else kind[:-1]}"
            for kind in ("resources", "prompts")
            if (count := offered.get(kind))
        ]
        return " · " + ", ".join(parts) if parts else ""

    def failed(self, name: str, message: str) -> None:
        self.failures[name] = message
        self.counts.pop(name, None)

    def read_journal(self, events) -> None:
        """Take the outcome of each MCP use the session recorded since the last read.

        A use that failed to start or reach its server (io or timeout) leaves the
        server failed, with what the use said; a later success clears that. Uses
        recorded before this session opened (``journal_start``) do not count.
        """
        for event in list(events)[self.journal_start :]:
            kind = event.get("kind", {}) if isinstance(event, dict) else {}
            if kind.get("type") == "tool_call_requested":
                call = kind.get("call") or {}
                arguments = call.get("arguments")
                if call.get("name") == "mcp" and isinstance(arguments, dict):
                    self._calls[call.get("id")] = arguments.get("server")
            elif kind.get("type") == "tool_finished":
                result = kind.get("result") or {}
                server = self._calls.pop(result.get("call_id"), None)
                if not isinstance(server, str):
                    continue
                error = result.get("error") or {}
                if result.get("status") == "failed" and error.get("code") in {"io", "timeout"}:
                    self.failed(server, str(error.get("message") or "it failed"))
                elif result.get("status") == "success":
                    self.failures.pop(server, None)
        self.journal_start = len(events)


def _row(declaration: dict) -> dict:
    return {"source": declaration["source"], "sha256": bound(declaration)}


def sign_in_state(tool, name: str) -> str | None:
    """ "signed in", "sign-in needed" or "sign-in expired" for a server at an address
    that the user signs in to, or None; nothing starts and nothing is sent."""
    from . import mcp_auth

    entry = getattr(tool, "servers", {}).get(name) if tool is not None else None
    if entry is None:
        return None
    config = entry[0]
    headers = getattr(tool, "headers", {}).get(name, {})
    if not config.get("url") or entry[2] or any(k.lower() == "authorization" for k in headers):
        return None
    try:
        return mcp_auth.status(config["url"])
    except GearFifthError:
        return None


def connected(tool, name: str) -> bool:
    """Whether the McpTool holds a live connection to a server."""
    connection = tool.connections.get(name)
    if connection is None or not getattr(connection, "ready", False):
        return False
    process = getattr(connection, "process", None)
    if process is not None:
        return process.returncode is None
    return getattr(connection, "client", None) is not None


async def connect(
    tool, sources: SessionServers, name: str, workspace: Path, *, restart: bool, start=True
):
    """Start or connect to one server for /mcp, and count its tools.

    ``restart`` closes a live connection first (Reconnect); without ``start``, only a
    live connection is counted and nothing starts. Only the user starts a server
    here, from /mcp, and no tool runs. A failure is kept as the server's state, and
    its connection is closed, as McpTool.execute does; a count that is stopped
    leaves a live connection as it was. Returns the state afterwards.
    """
    config, env, bearer, _, missing = tool.servers[name]
    if missing:
        return sources.state(name, tool)
    seconds = config.get("timeout_ms", 30_000) / 1000
    if tool.lock.locked():
        return "busy with a call; try again when it ends"
    async with tool.lock:
        if restart:
            await tool.disconnect([name])
        live = connected(tool, name)
        if not live and not start:
            return sources.state(name, tool)

        async def work() -> list:
            if not connected(tool, name):
                stale = tool.connections.pop(name, None)
                if stale is not None:
                    await stale.close()
            connection = await tool.connection(name, workspace)
            from .mcp import listed_items

            found, cursor = [], None
            for _ in range(50):
                page = await connection.request("tools/list", {"cursor": cursor} if cursor else {})
                tools = listed_items(connection, page, "tools", "tools list")
                found += [item.get("name") for item in tools if isinstance(item, dict)]
                cursor = page.get("nextCursor")
                if not cursor:
                    break
            return found

        # As for a use (McpTool.execute), the time the user spends answering the
        # server's questions does not count toward timeout_ms.
        task = asyncio.ensure_future(work())
        try:
            if not await tool.wait_counting_answers(name, {task}, seconds):
                raise TimeoutError
            names = task.result()
        except (Exception, asyncio.CancelledError) as error:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            if isinstance(error, asyncio.CancelledError):
                # A listing changes nothing: a connection that was live stays.
                if not live:
                    with contextlib.suppress(Exception):
                        await _drop(tool, name, None)
                raise
            if isinstance(error, TimeoutError):
                message = f"it did not answer within {seconds:g} s"
                error = GearFifthError("timeout", f"MCP server {name} {message}")
            elif isinstance(error, GearFifthError):
                message = error.message
            else:
                message = f"it could not be reached ({type(error).__name__})"
            # As after a failed use, the failure counts toward the server's failures in a
            # row (Reconnect clears them); a refusal to sign in does not.
            with contextlib.suppress(Exception):
                await _drop(tool, name, error)
            sources.failed(name, message)
            return sources.state(name, tool)
    permitted = config.get("allowed_tools")
    offered = sum(1 for item in names if permitted is None or item in permitted)
    sources.failures.pop(name, None)
    sources.counts[name] = (offered, len(names))
    from .mcp_content import offered_counts

    # Asked only of the running server, and only what it declared.
    counts = await offered_counts(tool, timeout=min(seconds, 10.0), names=[name])
    if name in counts:
        sources.offered[name] = counts[name]
    return sources.state(name, tool)


async def _drop(tool, name: str, failure) -> None:
    """Close a server's connection after a use from /mcp; ``failure`` as McpTool.execute."""
    connection = tool.connections.pop(name, None)
    if connection is not None:
        await connection.close(failure)
