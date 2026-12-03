"""/mcp in the full-screen terminal: the session's MCP servers in a list to act on.

Each row is one server, under where it is declared, with its command or address
and its state (mcp_sources.SessionServers.state): connected, its sign-in, the
resources and prompts it offers when it is running. Enter on a server offers what
can be done with it: connect now or reconnect, sign in or out, its prompts, turn
it off or on for this session, remove it from the user's configuration, and, for
a server a project declares, the question that allows it in this project, which
first shows exactly what it starts; its sign-in comes after that yes. The last row
adds a server with the questions gearfifth mcp add asks. Answers are single keys
where they can be. Nothing here starts a server the user did not choose in the list.
"""

from __future__ import annotations

import asyncio
import contextlib
import re
import shlex
from pathlib import Path

from prompt_toolkit.data_structures import Point
from prompt_toolkit.utils import get_cwidth

from .mcp_sources import USER_FILE, connect, connected, started, written_command
from .presentation import sanitize
from .protocol import GearFifthError
from .terminal_picker import Choice, Field, Picker
from .terminal_style import fit_text, wrap_fragments

ADD = "\0add"
NAME = re.compile(r"[A-Za-z0-9_-]{1,64}\Z")
VARIABLE = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,127}\Z")
GROUPS = {
    "user": f"Your configuration · {USER_FILE}",
    "plugin": "Plugins",
    "project": "This project",
}
# A command or address longer than this is shortened in the list; the menu shows it whole.
SHOWN = 40


def _short(text: str) -> str:
    return text if len(text) <= SHOWN else text[: SHOWN - 1] + "…"


def _escaped(text: str) -> str:
    """A declaration's text as the question shows it: every character visible, control
    and format characters as escapes, line breaks and tabs as \\n and \\t."""
    return sanitize(str(text), exact=True).replace("\n", "\\n").replace("\t", "\\t")


# The rows a declaration question needs besides the declaration: its title, the
# filter, the line that says where in the declaration the screen is, the two answers
# and the key line. With less room than this and one row, nothing of it can be read.
QUESTION_ROWS = 6
# Narrower than this, a row of the declaration cannot be wrapped readably.
QUESTION_COLUMNS = 24


class DeclarationQuestion(Picker):
    """The question that allows a project's server: its whole declaration, then y or n.

    The declaration is wrapped to the width, never cut; when it does not fit, PgDn
    and PgUp scroll it, and a line says which part is on the screen. y (or Enter on
    Yes) is accepted only once the last part has been drawn on the screen; before,
    it says to read on. A screen too small to show any of it says so, and only n or
    Esc answer it there.
    """

    def __init__(self, title: str, declaration: list[tuple[str, str]], **options):
        super().__init__(title, **options)
        self.declaration = [(role, _escaped(text)) for role, text in declaration]
        self.offset = 0
        self.seen_end = False
        self.too_small = False
        self.read_on = False
        self._room = 1

    def height(self, width: int) -> int:
        # As many rows as the screen gives a list: the rest of the declaration scrolls.
        return 10_000

    def _rows(self, width: int) -> list[list[tuple[str, str]]]:
        rows = []
        for role, text in self.declaration:
            style = "class:notice" if role == "warning" else "class:muted"
            rows += wrap_fragments([(style, "  " + text)], max(1, width - 2))
        return rows

    def page(self, direction: int) -> None:
        self.offset = max(0, self.offset + direction * max(1, self._room - 1))
        self._changed()

    def last(self) -> None:
        self.offset = 10**9
        super().last()

    def key(self, key: str) -> None:
        if not self.text and self.shortcuts.get(key) == "yes" and not self.seen_end:
            self.read_on = True
            self._changed()
            return
        super().key(key)

    def choose(self) -> None:
        if self.chosen() == "yes" and not self.seen_end:
            self.read_on = True
            self._changed()
            return
        super().choose()

    def render(self, width: int, height: int):
        inner = max(1, width - 4)
        keys = self._key_line(inner)
        room = height - QUESTION_ROWS
        if room < 1 or width < QUESTION_COLUMNS:
            self.too_small = True
            notes = [
                "This screen is too small to show what this server starts, so it cannot be "
                "allowed here: make the window larger, or n keeps it off.",
                "Too small to show what this server starts: enlarge the window, or n keeps it off.",
                "Too small to show it: enlarge the window; n keeps it off.",
                "Too small to show it.",
            ]
            note = next((text for text in notes if get_cwidth(text) <= inner), notes[-1])
            fitted = [[("", "  "), ("class:notice", fit_text(note, inner))]]
            lines = [*fitted, *self._list_lines(inner, max(1, min(2, height - 2))), keys]
            return lines[: max(1, height)], Point(0, 0)
        self.too_small = False
        rows = self._rows(width)
        self._room = room
        self.offset = max(0, min(self.offset, max(0, len(rows) - room)))
        shown = rows[self.offset : self.offset + room]
        end = self.offset + len(shown)
        if end >= len(rows):
            self.seen_end = True
        span = f"Lines {self.offset + 1}-{end} of {len(rows)}"
        if len(rows) <= room:
            wheres = ["The whole declaration is shown."]
        elif end >= len(rows):
            wheres = [f"{span}, the end; PgUp goes back.", f"{span}, the end."]
        else:
            wheres = [
                f"{span}; PgDn shows more. y is taken once you have seen the end.",
                f"{span}; PgDn shows more; y after the end.",
                f"{span}; PgDn: more.",
            ]
        role = "class:muted"
        if self.read_on and not self.seen_end:
            wheres = [
                "Read to the end first: PgDn shows the rest, then y allows it.",
                "Read to the end first: PgDn shows the rest.",
                "Read to the end first: PgDn.",
            ]
            role = "class:notice"
        where = next((text for text in wheres if get_cwidth(text) <= inner), wheres[-1])
        position = [[("", "  "), (role, fit_text(where, inner))]]
        title = [self._title_line(inner)]
        filter_line, cursor_column = self._filter_line(inner)
        self.page_size = 2
        body = self._list_lines(inner, 2)
        lines = [*title, filter_line, *shown, *position, *body, keys]
        return lines, Point(cursor_column, len(title))


class McpView:
    """One /mcp: the list, then at most one action, said in one line afterwards."""

    def __init__(self, commands, choose):
        self.commands, self.choose = commands, choose
        self.tool = commands.tools.integrations.get("mcp") if commands.tools else None
        # A session without servers has them too, for the first one added here.
        self.sources = getattr(self.tool, "sources", None) or getattr(
            commands.tools, "mcp_sources", None
        )
        self.config = commands.config

    # ------------------------------------------------------------------- list

    def _group(self, name: str) -> str:
        if self.sources is None or name in self.sources.user:
            return "user"
        return "plugin" if name in self.sources.plugin_servers else "project"

    def _shown(self, name: str) -> str:
        declaration = self.sources.project.get(name)
        if declaration is not None:
            return written_command(declaration)
        config, env, _, _, _ = self.tool.servers[name]
        return started(config, env, self._workspace())

    def choices(self) -> list[Choice]:
        """A row per server: its name and state, which a narrow screen shortens at the
        end; the command or address follows when there is room."""
        rows = []
        names = self.sources.names() if self.sources is not None else []
        width = max((len(name) for name in names), default=0)
        for name in names:
            state = self.sources.state(name, self.tool)
            label = f"{name.ljust(width)}  {state}"
            rows.append(Choice(name, label, (_short(self._shown(name)),), self._group(name)))
        rows.append(Choice(ADD, "Add a server…", (), "user"))
        return rows

    async def run(self) -> None:
        from .mcp_commands import mode_line

        if self.sources is not None:
            self.sources.read_journal(getattr(self.commands.session, "events", ()))
        picker = Picker(
            "MCP servers",
            self.choices(),
            groups=GROUPS,
            hint="type part of a name",
            noun=("row", "rows"),
        )
        mode = getattr(self.commands.agent, "mode", None) or self.config.get("mode", "build")
        status = [("muted", mode_line(mode, self.config))]
        if self.sources is not None and self.sources.names():
            status.append(("muted", "Enter on a server shows what you can do with it."))
        picker.set_status(status)
        counting = [
            asyncio.create_task(self._count(picker, name))
            for name in (self.sources.names() if self.sources else [])
            if connected(self.tool, name) and name not in self.sources.counts
        ]
        try:
            chosen = await self.choose(picker)
        finally:
            for task in counting:
                task.cancel()
            await asyncio.gather(*counting, return_exceptions=True)
        if chosen == ADD:
            await self.add()
        elif chosen is not None:
            await self.server(chosen)

    async def _count(self, picker: Picker, name: str) -> None:
        """Count the tools of a server that is connected already; starts nothing."""
        await connect(self.tool, self.sources, name, self._workspace(), restart=False, start=False)
        picker.set_choices(self.choices())

    def _workspace(self) -> Path:
        return Path(self.config.get("workspace") or Path.cwd())

    # ----------------------------------------------------------------- server

    async def server(self, name: str) -> None:
        sources, tool = self.sources, self.tool
        declaration = sources.project.get(name)
        state = sources.state(name, tool)
        if declaration is not None and (declaration["refused"] or declaration["missing"]):
            self.say(f"{name} in {declaration['source']}: {state}.")
            return
        if declaration is not None and sources.answer(name) != "yes":
            await self.project_question(name, declaration)
            return
        if state.startswith("off: "):
            self.say(f"{name} is {state}; gearfifth plugins enables it.")
            return
        from .mcp import MAX_FAILURES
        from .mcp_sources import sign_in_state

        choices, keys = [], {}
        if name in sources.off:
            choices.append(Choice("on", "o  Turn it on for this session"))
            keys["o"] = "on"
        else:
            health = tool.connections.health.get(name)
            again = (
                connected(tool, name)
                or name in sources.failures
                or (health is not None and health.failures >= MAX_FAILURES)
            )
            choices.append(Choice("connect", "r  Reconnect" if again else "c  Connect now"))
            keys["r" if again else "c"] = "connect"
            signed = sign_in_state(tool, name)
            if signed is not None or self._signs_in(name):
                if signed == "signed in":
                    choices.append(Choice("logout", "s  Sign out"))
                else:
                    choices.append(Choice("login", "s  Sign in"))
                keys["s"] = "logout" if signed == "signed in" else "login"
            if (sources.offered.get(name) or {}).get("prompts") != 0:
                choices.append(Choice("prompts", "p  Its prompts…"))
                keys["p"] = "prompts"
            choices.append(Choice("off", "o  Turn it off for this session"))
            keys["o"] = "off"
        if declaration is not None:
            choices.append(Choice("no", "n  Turn it off in this project"))
            keys["n"] = "no"
        elif name in sources.user:
            choices.append(Choice("remove", "x  Remove it from your configuration"))
            keys["x"] = "remove"
        picker = Picker(name, choices, hint="a key, or Enter", shortcuts=keys)
        picker.set_status(
            [
                (
                    "warning" if state.startswith("failed") else "muted",
                    state[:1].upper() + state[1:] + ".",
                ),
                ("muted", self._shown(name)),
                ("muted", f"Declared in {sources.origin(name)}."),
            ]
        )
        chosen = await self.choose(picker)
        if chosen == "connect":
            if not connected(tool, name) and name not in sources.failures:
                self.say(f"Connecting to {name}…")
            state = await connect(tool, sources, name, self._workspace(), restart=True)
            self.say(f"{name}: {state}.")
        elif chosen == "login":
            from .mcp_commands import sign_in_flow

            await sign_in_flow(self.commands, name)
        elif chosen == "logout":
            from .mcp_commands import sign_out_flow

            await sign_out_flow(self.commands, name)
        elif chosen == "prompts":
            from .mcp_content import session_prompts

            # The same flow as /mcp prompts NAME; a confirmed prompt is sent next.
            self.commands.message_to_send = await session_prompts(self.commands, [name])
        elif chosen == "remove":
            await self.remove(name)
        elif chosen in {"on", "off"}:
            sources.turn(name, chosen == "on")
            if chosen == "off":
                await tool.disconnect([name])
                self.say(f"{name} is off for this session; the model is not offered it.")
            else:
                self.say(f"{name} is on again; each call asks you first.")
        elif chosen == "no":
            sources.allow(name, False)
            await tool.disconnect([name])
            self.say(f"{name} is off in this project; /mcp can allow it again.")

    def _signs_in(self, name: str) -> bool:
        """Whether a server could ask the user to sign in: at an address, no fixed token."""
        entry = self.tool.servers.get(name) if self.tool is not None else None
        if entry is None or not entry[0].get("url") or entry[2]:
            return False
        headers = getattr(self.tool, "headers", {}).get(name, {})
        return not any(key.lower() == "authorization" for key in headers)

    async def remove(self, name: str) -> None:
        """Remove one of the user's servers, as gearfifth mcp remove does, sign-in included."""
        from .mcp_commands import remove, remove_sign_in

        server = dict(self.sources.user.get(name) or {})
        picker = Picker(
            f"Remove {name}?",
            [Choice("yes", "y  Yes, remove it"), Choice("no", "n  No, keep it")],
            current="no",
            hint="y or n",
            shortcuts={"y": "yes", "n": "no"},
        )
        picker.set_status(
            [
                ("muted", f"It is removed from {USER_FILE}; this session stops using it."),
                ("muted", "A sign-in to it is signed out, as gearfifth mcp logout does."),
            ]
        )
        if await self.choose(picker) != "yes":
            self.say(f"{name} stays.")
            return
        home = self.sources.home
        try:
            lines = remove(home, name)
        except GearFifthError as error:
            self.say(error.message)
            return
        await self.tool.remove_server(name)
        self.sources.remove_user_server(name)
        self.config.get("mcp_servers", {}).pop(name, None)
        self.config.get("mcp_trusted_tools", {}).pop(name, None)
        # Its answers for this session and its trusted_tools go with it: a server added
        # later under this name is asked about afresh.
        policy = getattr(self.commands.agent, "policy", None)
        if policy is not None and hasattr(policy, "forget_mcp_server"):
            policy.forget_mcp_server(name, trusted=True)
        self.say("\n".join(lines))
        try:
            await remove_sign_in(home, name, server, self.say)
        except GearFifthError as error:
            self.say(f"Its sign-in was not removed: {error.message}")

    async def project_question(self, name: str, declaration: dict) -> None:
        """Show exactly what a project's server starts, and ask once for this project.

        The whole declaration is shown, scrolled where it does not fit, and y counts
        only after its end was on the screen (DeclarationQuestion).
        """
        server = declaration["server"]
        lines = []
        if "url" in server:
            lines.append(("muted", f"Connects to: {written_command(declaration)}"))
        else:
            from .mcp import program_line

            program = declaration.get("program") or server["command"]
            arguments = shlex.join(server.get("args", []))
            lines.append(
                (
                    "muted",
                    f"Starts: {program_line(program)}" + (f" {arguments}" if arguments else ""),
                )
            )
            lines.append(
                ("muted", f"As {declaration['source']} writes it: {written_command(declaration)}")
            )
        variables = declaration.get("variables", [])
        if variables:
            lines.append(
                ("muted", f"Passes these of your variables to it: {', '.join(variables)}.")
            )
        # The project's own values and headers, in full, as the file writes them.
        for key, value in server.get("values", {}).items():
            lines.append(("muted", f"Sets for it: {key}={value}"))
        for key, value in server.get("headers", {}).items():
            lines.append(("muted", f"Sends the header: {key}: {value}"))
        if server.get("bearer_token_env"):
            lines.append(
                ("muted", f"Sends the token in your variable {server['bearer_token_env']}.")
            )
        lines.append(
            (
                "muted",
                f"Declared in {declaration['source']} in this project. Your answer is kept in "
                "your Gear Fifth folder, not in the project; a changed declaration, or another "
                "program found for it, asks again. Each call still asks you first.",
            )
        )
        picker = DeclarationQuestion(
            f"Allow {name} from {declaration['source']}?",
            lines,
            choices=[
                Choice("yes", "y  Yes, allow it in this project"),
                Choice("no", "n  No, keep it off"),
            ],
            current="no",
            hint="y or n",
            shortcuts={"y": "yes", "n": "no"},
        )
        chosen = await self.choose(picker)
        if chosen is None:
            self.say(f"{name} still waits for your yes.")
            return
        self.sources.allow(name, chosen == "yes")
        if chosen == "yes":
            self.sources.turn(name, True)
            later = (
                " If it asks you to sign in, Sign in is in its row of /mcp."
                if self._signs_in(name)
                else ""
            )
            if declaration["refused"]:
                self.say(f"{name} cannot be used: {declaration['refused']}.")
                return
            self.say(
                f"{name} is allowed in this project; it starts when first used, and each call "
                "asks you first." + later
            )
        else:
            self.say(f"{name} stays off in this project; /mcp can allow it later.")

    # -------------------------------------------------------------------- add

    async def field(self, title: str, prompt: str, hint: str, check, *, optional=False):
        """One answer typed in place of the composer; ``check`` says what is wrong."""
        # Enter on an empty optional field skips it with ""; Esc still gives None.
        field = Field(title, prompt, hint=hint, allow_empty=optional)

        def submit(text: str):
            if not text and optional:
                field.close("")
                return
            problem = check(text)
            if problem:
                field.set_status([("warning", problem)])
            else:
                field.close(text)

        field.on_submit = submit
        return await self.choose(field)

    async def add(self) -> None:
        """Add a server with the questions of gearfifth mcp add, then use it at once."""
        from .mcp_commands import _add_server
        from .mcp_commands import add as save

        taken = set(self.sources.names()) if self.sources is not None else set()

        def name_problem(text: str) -> str | None:
            if not NAME.fullmatch(text):
                return "Use up to 64 letters, digits, - or _."
            if text in taken or text in self.config.get("mcp_servers", {}):
                return f"A server named {text} is already set up."
            return None

        def names_problem(text: str) -> str | None:
            from .mcp_commands import variable_problem

            # The refused text is never repeated: it may be a token typed by mistake.
            for word in text.replace(",", " ").split():
                problem = variable_problem(word)
                if problem:
                    return problem
            return None

        name = await self.field(
            "Add an MCP server", "Name: ", "a short name, such as files", name_problem
        )
        if name is None:
            return
        kind = await self.choose(
            Picker(
                f"How does {name} run?",
                [
                    Choice("command", "p  A program Gear Fifth starts"),
                    Choice("url", "a  A server at an address"),
                ],
                hint="p or a",
                shortcuts={"p": "command", "a": "url"},
            )
        )
        if kind is None:
            return
        words, command = [name], None
        if kind == "command":

            def command_problem(text: str) -> str | None:
                try:
                    return None if shlex.split(text) else "Give the command."
                except ValueError as error:
                    return f"The command cannot be read: {error}."

            text = await self.field(
                f"Add {name}",
                "Command: ",
                "the command and its arguments, as its documentation gives them",
                command_problem,
            )
            if text is None:
                return
            command = shlex.split(text)
            variables = await self.field(
                f"Add {name}",
                "Variables: ",
                "names of variables it needs; Enter for none",
                names_problem,
                optional=True,
            )
            if variables is None:
                return
            for variable in variables.replace(",", " ").split():
                words += ["--env", variable]
        else:
            address = await self.field(
                f"Add {name}", "Address: ", "https://…/mcp", lambda text: None
            )
            if address is None:
                return
            token = await self.field(
                f"Add {name}",
                "Token variable: ",
                "the variable that holds its token; Enter for none",
                names_problem,
                optional=True,
            )
            if token is None:
                return
            words += ["--url", address] + (["--token-env", token] if token.strip() else [])
        home = self.sources.home
        try:
            name, server = _add_server(words, command)
            lines = save(home, name, server)
        except GearFifthError as error:
            self.say(error.message)
            return
        lines = [line for line in lines if not line.startswith("Check it with:")]
        kept = await self._leftover_trusted(name)
        lines.append(self._use_now(name, server))
        if kept:
            lines.append(kept)
        self.say("\n".join(lines))

    async def _leftover_trusted(self, name: str) -> str | None:
        """When this session still holds trusted_tools under the name of a server just
        added, ask whether they apply to the new server; they do only after a yes."""
        policy = getattr(self.commands.agent, "policy", None)
        entries = policy.trusted_for(name) if hasattr(policy, "trusted_for") else []
        if not entries:
            return None
        listed = ", ".join(entries)
        picker = Picker(
            f"Let {listed} of the new {name} run without asking?",
            [
                Choice("no", "n  No, ask before each use, as for any new server"),
                Choice("yes", "y  Yes, apply those trusted_tools to the new server"),
            ],
            current="no",
            hint="y or n",
            shortcuts={"y": "yes", "n": "no"},
        )
        picker.set_status(
            [
                (
                    "muted",
                    f"This session still holds trusted_tools for an earlier server named "
                    f"{name}: {listed}.",
                ),
                ("muted", "They would let those tools of the new server run without asking."),
            ]
        )
        if await self.choose(picker) == "yes":
            return (
                f"{listed} of {name} run without asking in this session; add trusted_tools to "
                f"its table in {USER_FILE} to keep that."
            )
        policy.forget_mcp_server(name, trusted=True)
        return f"The earlier trusted_tools of {name} ({listed}) do not apply to it; each use asks."

    def _use_now(self, name: str, server: dict) -> str:
        """Give this session the server just saved, as a new session would read it."""
        from .config import validate_servers

        opener = getattr(self.commands.tools, "open_mcp", None)
        if self.sources is None or (self.tool is None and opener is None):
            return "Start a new session to use it; each call asks you first."
        saved = validate_servers({name: dict(server)})[name]
        if self.tool is not None and len(self.tool.servers) >= 32:
            return "This session has 32 servers already; start a new session to use it."
        with contextlib.suppress(GearFifthError):
            if self.tool is None:
                # The first server of this session: its MCP tool starts now.
                self.tool = opener({name: saved})
            else:
                self.tool.add_server(name, saved)
            self.sources.add_user_server(name, saved)
            self.config.setdefault("mcp_servers", {})[name] = saved
            return "It is ready in this session; it starts when first used, and each call asks you first."
        return "Start a new session to use it; each call asks you first."

    def say(self, text: str) -> None:
        self.commands.show(text)


async def mcp_view(commands, choose) -> None:
    await McpView(commands, choose).run()
