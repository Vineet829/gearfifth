"""Local session commands never masquerade as user requests to the model."""

from __future__ import annotations

import asyncio
import copy
import difflib
import inspect
import json
import re
import shlex
from contextlib import nullcontext
from pathlib import Path

from .modes import ASK_IS_PERMISSION, MODES, NAMES, mode_list, requested_mode
from .policy import MODE_NAMES, approval_mode
from .presentation import (
    approval_line,
    compact_number,
    sandbox_refusal,
    sanitize,
    show_status,
    task_report,
    token_words,
)
from .protocol import GearFifthError
from .session_usage import Usage
from .terminal_style import MODE_DESCRIPTIONS

# One description per command, shared by /help and the terminal's command menu.
COMMANDS = {
    "/help": "Show commands and keys",
    "/status": "Model, permissions, sandbox, limits and what is set up",
    "/mode": f"Choose {mode_list()}",
    "/plan": "Switch to Plan mode, as /mode plan does",
    "/docs": "Turn docs mode on or off: answers from this folder's documents, with sources",
    "/ask": "Ask before every change or command",
    "/auto": "Run locally, asking about destructive or unknown actions",
    "/sandbox": "Run without asking, inside the OS sandbox",
    "/strict": "Ask twice before what cannot be undone; again: once",
    "/model": "Choose the model for this session",
    "/connect": "Connect a provider and keep its model for every start",
    "/resume": "Open another saved session of this folder in place of this one",
    "/checkpoint": "Save the current files and conversation as a timeline checkpoint",
    "/timelines": "Browse checkpoints and try tasks on separate branches",
    "/agents": "Subagents you define, and their saved notes",
    "/plugins": "Review and manage local plugins",
    "/mcp": "MCP servers: connect, sign in, prompts, allow, add",
    "/team": "Subagents that prepare changes in private copies; you apply them",
    "/to": "Send a message to one of /team's subagents while they work",
    "/details": "What happened: the last task, a step, file changes, logs",
    "/jobs": "Background commands",
    "/memory": "Notes saved for this project, and search in earlier sessions",
    "/review": "Read-only model review of recent work",
    "/artifacts": "Files Gear Fifth recorded; PATH previews one",
    "/compact": "Shorten the conversation to a summary",
    "/undo": "Undo the last task, or go back to before an earlier one",
    "/quit": "Save and exit",
}
# Commands that went, and the one line each says about where its job is now.
MOVED = {
    "/rewind": "/rewind is now part of /undo: /undo list, then a number and 'conversation'.",
    "/normal": "/normal is now part of /strict: /strict turns strict checks on or off.",
    "/lsp": "/lsp is now part of /status: it lists the language servers.",
    "/hooks": "/hooks is now part of /status: it lists the hooks.",
    "/browser": (
        "/browser is now part of /status: it shows the browser; /artifacts lists its saved "
        "evidence."
    ),
    "/skills": "/skills is now part of /status: it lists the skills.",
    "/context": (
        "/context is now part of /status: it shows the context estimate; /details context "
        "shows what fills it."
    ),
    "/logs": "/logs is now part of /details: /details logs lists saved command output.",
    "/artifact": "/artifact is now part of /artifacts: /artifacts PATH previews a file.",
    "/report": "/report is now /details: it shows what the last task did.",
    "/changes": "/changes is now /details changes.",
}
# /resume where no session can be switched in place: the desktop app and the editors.
RESUME_ELSEWHERE = (
    "/resume works in the terminal; here, open another session from the list of sessions."
)
# The newest steps /details lists of the last task; /details before N pages back.
STEPS_SHOWN = 20
# /plan with words after it: the plan's old inspection lives on in the conversation.
PLAN_TEXT = (
    "/plan switches to Plan mode and takes no arguments. Follow the task plan in the "
    "conversation or open its checklist in Activity."
)
# Arguments shown in /help next to a command's name.
USAGE = {
    "/mode": "|".join(NAMES),
    "/docs": "[status|sources|refresh|meaning|forget]",
    "/model": "[NAME]",
    "/connect": "[PROVIDER]",
    "/resume": "[ID]",
    "/checkpoint": "[--whole-workspace] [name]",
    "/timelines": "[list | turns | fork-after PROMPT_OR_#N | start CHECKPOINT_ID TASK | fork ID | rewind ID | run SESSION_ID TASK | review SESSION_ID | status SESSION_ID]",
    "/review": "[focus]",
    "/details": "[N | changes | logs | context]",
    "/artifacts": "[PATH]",
    "/to": "NAME MESSAGE",
    "/compact": "[focus]",
    "/mcp": "[login NAME | prompts [SERVER]]",
    "/undo": "[list | N [files|conversation|both] | N file PATH]",
}
# What a command typed while a task runs does (terminal.command_during_task); it is
# never sent to the model. "now": /to goes to its worker at once. "switch": Ask, Auto,
# Sandbox, strict checks and the model change only between tasks, and /connect, /mcp and
# /docs open screens or a question of their own, so nothing switches and the draft stays.
# "refuse": it would act on the task that is running, so it says to press Esc first.
# Every other command waits and runs when the task ends.
DURING_TASK = {
    "/to": "now",
    "/timelines run": "now",
    "/timelines start": "now",
    "/timelines status": "now",
    "/timelines turns": "now",
    "/timelines fork-after": "now",
    "/ask": "switch",
    "/auto": "switch",
    "/sandbox": "switch",
    "/strict": "switch",
    "/model": "switch",
    "/connect": "switch",
    "/mcp": "switch",  # its list, prompts and sign-in each open a screen of their own
    "/docs": "switch",  # it asks its own question before it makes an index
    "/undo": "refuse",
    "/undo list": "after",  # only shows the list
    "/resume": "refuse",  # it would leave the session whose task is running
    "/checkpoint": "refuse",
}
HELP_GROUPS = [
    (
        "Session",
        [
            "/help",
            "/status",
            "/mode",
            "/plan",
            "/docs",
            "/model",
            "/connect",
            "/resume",
            "/checkpoint",
            "/timelines",
            "/quit",
        ],
    ),
    ("Permissions", ["/ask", "/auto", "/sandbox", "/strict"]),
    ("Review", ["/review", "/details"]),
    ("Files and output", ["/artifacts", "/jobs", "/memory"]),
    ("Integrations", ["/mcp", "/team", "/to", "/agents", "/plugins"]),
    ("Recovery", ["/compact", "/undo"]),
]
# Keys of the full-screen terminal, as /help lists them.
KEYS = [
    ("Enter", "Send"),
    ("Ctrl-J or Alt-Enter", "New line"),
    ("Tab", "Switch mode: " + ", ".join(name for name, mode in MODES.items() if mode.tab)),
    ("Shift-Tab", "Switch between Ask and Auto"),
    ("/", "Menu; Tab completes, Enter runs the highlighted one"),
    ("Up / Down", "Earlier messages you sent"),
    ("Ctrl-R", "Search earlier messages"),
    ("PgUp / PgDn", "Scroll back; Ctrl-End returns to the latest"),
    ("Ctrl-O", "Expand or fold all step output (Control + letter O)"),
    ("F2", "Show or hide the activity panel"),
    ("Ctrl-\\ or F4", "Open Timelines from your draft"),
    ("Ctrl-G or F3", "Focus the panel or return to the draft"),
    ("/ in Activity", "Find steps by file, action or outcome"),
    ("Home / End", "First or latest timeline step (also Ctrl-A / Ctrl-E)"),
    ("Drag with the mouse", "Copy text; double-click a word, triple-click a line"),
    ("Esc or Ctrl-C in chat", "Stop the current task and keep the session open"),
    ("Ctrl-C", "Clear the draft when no task runs; Up brings it back"),
    ("Ctrl-D or /quit", "Save and exit"),
]


def help_text(*, keys: bool, working_hint: bool, extensions=(), mode: str | None = None) -> str:
    """Every command with its description, grouped, and the keys when the screen has them.
    The descriptions of the commands and of the keys start in one column."""
    names = {
        command: f"{command} {USAGE[command]}" if command in USAGE else command
        for command in COMMANDS
    }
    column = max(len(name) for name in names.values() if len(name) <= 24) + 2
    if keys:
        column = max(column, max(len(key) for key, _ in KEYS) + 2)
    lines = []
    for group, commands in HELP_GROUPS:
        lines.append(group)
        for command in commands:
            name = names[command]
            if len(name) < column:
                lines.append(f"  {name.ljust(column)}{COMMANDS[command]}")
            else:
                lines.append(f"  {name}")
                lines.append(f"  {'':{column}}{COMMANDS[command]}")
    if extensions:
        lines.append("Extensions")
        lines.append("  " + "  ".join(sorted(extensions)))
    if keys:
        lines.append("Keys")
        lines.extend(
            f"  {key.ljust(column)}"
            + (
                "Leave docs mode (/docs turns it off too)"
                if key == "Tab" and mode == "docs"
                else description
            )
            for key, description in KEYS
        )
    elif working_hint:
        lines.append("While working")
        lines.append("  Esc or Ctrl-C stops the current task; the session stays open.")
    return "\n".join(lines)


# How often an open /model list looks again for a runtime installed here that was
# not running.
WATCH_SECONDS = 2.0


def context_words(tokens: int) -> str:
    """A context window in a few characters: 32768 is "32K context"."""
    from .model_setup import context_words as words

    return words(tokens)


def number(value: str, usage: str) -> int:
    """A whole number from a command argument, or the command's usage line."""
    try:
        return int(value)
    except ValueError:
        raise ValueError(usage) from None


def session_picker(directory: Path, workspace: Path, *, current: str | None = None):
    """The list that --resume and /resume open: this folder's saved sessions, newest
    first, each with its title (the first sentence of its first task, as the app shows
    it) and when it was last used. A session open in another Gear Fifth process and a
    damaged one are listed below, with the reason, and cannot be chosen, as --continue
    skips them; ``current``, the session open here, is left out. None when there is no
    session to list."""
    from .app.text import relative_time, task_title
    from .runtime_settings import session_open_elsewhere, sessions
    from .session import task_overview
    from .terminal_picker import Choice, Picker

    choices, blocked = [], []
    for row in sessions(directory, workspace, include_damaged=True):
        if row["id"] == current:
            continue
        when = relative_time(row["modified_ms"])
        if "error" in row:
            blocked.append(f"{row['id']} · damaged: {row['error']}")
            continue
        path = directory / f"{row['id']}.jsonl"
        title = task_title(task_overview(path)[1])
        if session_open_elsewhere(path):
            blocked.append(f"{title} · {when} · open in another Gear Fifth process")
        else:
            choices.append(Choice(row["id"], title, (when,)))
    if not choices and not blocked:
        return None
    picker = Picker(
        "Open a saved session",
        choices,
        hint="type part of a title",
        noun=("session", "sessions"),
        numbered=True,
    )
    if blocked:
        picker.set_sections([("Cannot be opened here", blocked)])
    return picker


def step_call(call) -> str:
    """A step's tool and its main argument, short, as /details lists the steps."""
    call = call if isinstance(call, dict) else {}
    arguments = call.get("arguments") if isinstance(call.get("arguments"), dict) else {}
    value = next(
        (
            arguments[key]
            for key in ("path", "pattern", "query", "command", "prompt", "url")
            if isinstance(arguments.get(key), str) and arguments[key].strip()
        ),
        "",
    )
    return f"{call.get('name') or 'tool'} {value.strip()}".strip()


def estimated_tokens(context: dict) -> int:
    """Estimate request tokens from the request's bytes, at 4 bytes per token."""
    size = sum(context[key] for key in ("system_bytes", "conversation_bytes", "tools_bytes"))
    return (size + 3) // 4


def timeline_run_input(text: str) -> bool:
    return text.lstrip().startswith(("/timelines run ", "/timelines start "))


def timeline_text_input(text: str) -> bool:
    """Keep pasted multi-line branch tasks and prompt selectors inside their command."""
    return timeline_run_input(text) or text.lstrip().startswith("/timelines fork-after ")


def command_text(text: str) -> str:
    return text.lstrip() if timeline_text_input(text) else text.strip()


class SessionCommands:
    def __init__(
        self,
        agent,
        config,
        tools,
        session,
        output,
        terminal,
        memory,
        *,
        inspect_view=None,
        artifact_view=None,
        activity=None,
        switch_model=None,
        switch_session=None,
        model_choices: dict[str, str] | None = None,
        model_memory=None,
    ):
        self.agent, self.config, self.tools = agent, config, tools
        self.session, self.output, self.terminal, self.memory = session, output, terminal, memory
        self.inspect_view = inspect_view
        self.artifact_view = artifact_view
        self._inspection_reader = None
        self.activity = activity
        self.session_usage = Usage()
        # Runtime.set_model; a frontend without it can show the model but not switch.
        self.switch_model = switch_model
        # The terminal's: takes the ID /resume chose and readies that session, which
        # opens in place of this one when run returns False. Other frontends have none.
        self.switch_session = switch_session
        # What the model lists keep in this session (model_setup.ModelMemory): the
        # numbers of the last /model list, so that /model NUMBER picks from it; the
        # source of each model name listed, so that /model NAME also reaches a server
        # that is not set up yet (model_setup.declare_source); the lists the servers
        # gave and the servers found running here, shown at once and asked again
        # behind them; and each server this session used that the configuration does
        # not declare, with the models used on it, so the list keeps a way back to it.
        # A frontend that builds these commands for each line passes one shared memory.
        from .model_setup import ModelMemory

        self._models = model_memory if model_memory is not None else ModelMemory()
        if model_choices is not None:
            self._models.choices = model_choices
        self._model_choices = self._models.choices
        self._model_sources = self._models.sources
        self._model_lists = self._models.lists
        self._session_sources = self._models.session_sources
        self._names_task: asyncio.Task | None = None
        self._names_at = None
        self._remember_session_server()
        if switch_model is not None and hasattr(terminal, "wants_model_names"):
            # The full-screen terminal offers the model names as /model NAME is typed.
            terminal.wants_model_names = self._refresh_model_names
        self._docs = None

    @property
    def _found(self) -> list:
        return self._models.found

    @_found.setter
    def _found(self, value) -> None:
        self._models.found = list(value)

    @property
    def _searched(self) -> bool:
        return self._models.searched

    @_searched.setter
    def _searched(self, value: bool) -> None:
        self._models.searched = value

    def show(self, value):
        self.output.note(
            value if isinstance(value, str) else json.dumps(value, indent=2, ensure_ascii=False)
        )

    async def run(self, text: str) -> bool:
        command, _, argument = text.partition(" ")
        if command != "/timelines" or not argument.startswith(("run ", "start ")):
            argument = argument.strip()
        try:
            if command in {"/quit", "/exit"}:
                return False
            if command == "/resume":
                return await self.resume_command(argument)
            if command == "/checkpoint":
                option, _, name = argument.partition(" ")
                whole = option == "--whole-workspace"
                if option.startswith("--") and not whole:
                    self.show("Use /checkpoint [name] or /checkpoint --whole-workspace [name].")
                    return True
                point = await self.agent.save_timeline_checkpoint(
                    name if whole else argument, whole_workspace=whole
                )
                self.show(f"Saved checkpoint {point}.")
                return True
            if command == "/timelines":
                return await self.timelines_command(argument)
            if command == "/help":
                self.show(
                    help_text(
                        keys=getattr(self.terminal, "screen", None) is not None,
                        working_hint=self.activity is not None,
                        extensions=getattr(self.agent, "extension_commands", {}),
                        mode=getattr(self.agent, "mode", None),
                    )
                )
            elif command == "/status":
                show_status(
                    self.output,
                    self.config,
                    self.session.id,
                    self.config.get("effort"),
                    window=getattr(self.agent, "window_status", lambda: None)(),
                )
                if getattr(self.agent, "mode", None) == "docs":
                    await self.docs.status_line()
                else:
                    self.mcp_status()
                self.setup_status()
                usage = self.session_usage
                if usage.tasks:
                    self.output.note(
                        f"Since opening this session · Tasks {usage.tasks:,} · "
                        f"Model calls {usage.model_calls:,} · Tokens in {usage.input_tokens:,} · "
                        f"Tokens out {usage.output_tokens:,}"
                        + (" (partial counts)" if usage.incomplete else "")
                    )
            elif command == "/mode":
                current = getattr(self.agent, "mode", None) or self.config["mode"]
                choices = f"Choose with {mode_list(prefix='/mode ')}."
                if not argument:
                    self.show(f"Current mode: {current} ({MODE_DESCRIPTIONS[current]}). {choices}")
                    return True
                # Ask is a permission, not a mode: /mode ask changes nothing. /mode docs
                # selects nothing, as /docs alone turns docs mode on. Each says so in one line.
                if argument == "ask":
                    self.show(ASK_IS_PERMISSION)
                    return True
                said: list[str] = []
                argument = requested_mode(argument, said)
                for line in said:
                    self.show(line)
                if argument is None:
                    return True
                if argument not in NAMES:
                    raise ValueError(f'Unknown mode "{argument}". {choices}')
                await self.switch_mode(argument)
            elif command == "/plan":
                if argument:
                    raise ValueError(PLAN_TEXT)
                await self.switch_mode("plan")
            elif command == "/docs":
                await self.docs.command(argument)
            elif command in {"/ask", "/auto", "/sandbox"}:
                if argument:
                    raise ValueError(
                        f"Use {command} with nothing after it"
                        + (
                            "; /mode plan selects Plan mode, which only reads"
                            if command == "/ask"
                            else ""
                        )
                    )
                try:
                    line = await self.switch_approval(command[1:])
                except GearFifthError as error:
                    if error.code != "isolation_unavailable":
                        raise
                    self.output.note(error.message, role="warning")
                else:
                    # Only Auto, which asks least on this computer, stands out.
                    auto = approval_mode(self.config["approval"], self.config["enforcement"])
                    self.output.note(line, role="warning" if auto == "auto" else None)
            elif command == "/strict":
                if argument:
                    raise ValueError("Use /strict with nothing after it")
                policy = getattr(self.agent, "policy", None)
                strict = bool(getattr(policy, "strict", self.config.get("strict")))
                self.show(await self.switch_strict(not strict))
            elif command == "/model":
                await self.model_command(argument)
            elif command == "/connect":
                from .connect_command import session_connect

                await session_connect(self, argument)
            elif command == "/details":
                await self.details_command(argument)
            elif command == "/review":
                async with self.output.working("review"):
                    report = await self.run_cancellable(self.agent.review, focus=argument)
                self.show(task_report(report, self.workspace()))
            elif command == "/artifacts" and not argument:
                result = await self.run_cancellable(self.inspect_command, view="artifacts")
                self.show(result["data"])
            elif command == "/artifacts":
                values = shlex.split(argument)
                if not 1 <= len(values) <= 3:
                    raise ValueError(
                        "Use /artifacts PATH [BYTE_OFFSET [SHA256]]; quote paths containing spaces"
                    )
                offset = (
                    number(
                        values[1],
                        "Use /artifacts PATH [BYTE_OFFSET [SHA256]]; the offset is a number",
                    )
                    if len(values) >= 2
                    else 0
                )
                result = await self.run_cancellable(
                    self.artifact_command,
                    path=values[0],
                    offset=offset,
                    sha256=values[2] if len(values) == 3 else None,
                )
                self.show(f"{result['path']} · {result['bytes']} bytes · {result['sha256'][:12]}")
                self.show(result.get("message") or result["text"])
                if result["next_offset"] is not None:
                    self.show(
                        f"Next page: /artifacts {shlex.quote(result['path'])} {result['next_offset']} {result['sha256']}"
                    )
            elif command == "/agents":
                await self.agents_command(argument)
            elif command == "/plugins":
                await self.plugins_command(argument)
            elif command == "/mcp" and argument.split()[:1] == ["login"]:
                from .mcp_commands import session_sign_in

                await session_sign_in(self, argument)
            elif command == "/mcp" and argument.split()[:1] == ["prompts"]:
                from .mcp_content import session_prompts

                # The text of a prompt the user chose and confirmed, or None. The session
                # loop sends it as the user's message, never reading it as a command.
                self.message_to_send = await session_prompts(self, argument.split()[1:])
            elif command == "/mcp":
                await self.mcp_command()
            elif command == "/memory":
                await self.memory_command(argument)
            elif command == "/team":
                await self.team_command(argument)
            elif command == "/to":
                raise ValueError(
                    "Send /to NAME MESSAGE while a team is running; /team lists its subagents"
                )
            elif command == "/jobs":
                self.jobs_command(argument)
            elif command in {"/compact", "/undo"}:
                if command == "/compact":
                    before = estimated_tokens(self.agent.context())
                    await self.run_cancellable(self.agent.compact, focus=argument)
                    after = estimated_tokens(self.agent.context())
                    self.show(
                        f"Conversation compacted: about {compact_number(before)} → "
                        f"{compact_number(after)} tokens (estimate)."
                    )
                else:
                    from .undo_commands import undo_command

                    await undo_command(self, argument)
            elif command in MOVED:
                self.show(MOVED[command])
            elif command in getattr(self.agent, "extension_commands", {}):
                self.show(
                    await self.run_cancellable(
                        self.extension_command, command=command, argument=argument
                    )
                )
            else:
                known = [*COMMANDS, *getattr(self.agent, "extension_commands", {})]
                close = difflib.get_close_matches(command, known, n=1, cutoff=0.6)
                self.show(
                    f"Unknown command {command}."
                    + (f" Did you mean {close[0]}?" if close else "")
                    + " /help lists every command."
                )
        except (GearFifthError, ValueError, OSError) as error:
            self.show(error.message if isinstance(error, GearFifthError) else str(error))
        return True

    def setup_status(self) -> None:
        """/status's lines for what else is set up, each left out when nothing is: the
        language servers, hooks, the browser and why the sandbox keeps it off, skills;
        and the context estimate, made here without a model request."""
        specs = getattr(self.agent, "tool_specs", lambda: [])()
        if specs:
            self.output.note("Tools · " + ", ".join(spec["name"] for spec in specs))
        for source in getattr(self.agent, "instruction_sources", ()):
            self.output.note(f"Instructions · {source['path']}")
        integrations = getattr(self.tools, "integrations", None) or {}
        lsp = integrations.get("lsp")
        servers = lsp.status() if lsp is not None else []
        if servers:
            self.output.note(
                "language servers: "
                + "; ".join(
                    f"{server['name']} ({', '.join(server['languages'])}"
                    + ("" if server["available"] else ", not found")
                    + (", running" if server["running"] else "")
                    + ")"
                    for server in servers
                )
            )
        hooks = getattr(self.agent, "hooks", None)
        hooks = hooks.status() if hooks else []
        if hooks:
            self.output.note(
                "hooks: "
                + "; ".join(
                    f"{hook['name']} ({hook['event']}"
                    + (f" on {', '.join(hook['tools'])}" if hook["tools"] else "")
                    + (", required" if hook["required"] else "")
                    + ")"
                    for hook in hooks
                )
            )
        browser = integrations.get("browser")
        if browser is not None:
            state = browser.status()
            self.output.note(
                f"browser: {state['server']} · "
                + ("connected" if state["connected"] else "connects when first used")
                + " · needs Build mode and your yes for each action"
            )
            policy = getattr(self.agent, "policy", None)
            enforcement = getattr(policy, "enforcement", self.config.get("enforcement"))
            if (enforcement or {"kind": "host"}) != {"kind": "host"}:
                from .mcp import sandboxed

                after_ask = self.isolation_after_ask()
                self.output.note(sandboxed(after_ask, "The browser is", "it", self.config) + ".")
        skills = getattr(self.agent, "available_skills", lambda: [])()
        if skills:
            names = [skill["name"] for skill in skills]
            self.output.note(
                "skills: "
                + ", ".join(names[:8])
                + (f" and {len(names) - 8} more" if len(names) > 8 else "")
            )
        ambiguous = self.config.get("ambiguous_skills", [])
        if ambiguous:
            shown = ", ".join(ambiguous[:3]) + (", …" if len(ambiguous) > 3 else "")
            self.output.note(f"ambiguous skill names (unavailable): {shown}")
        if self.config.get("omitted_skills_notice"):
            self.output.note(self.config["omitted_skills_notice"])
        context = getattr(self.agent, "context", None)
        if context is not None:
            measured = context()
            reported = measured.get("context_tokens")
            # The status line's count, explained once.
            self.output.note(
                f"context: about {estimated_tokens(measured):,} tokens by local estimate "
                "(instructions, tools and the conversation so far)"
                + (
                    "; the status line shows the last reply's count, "
                    + token_words(reported, measured.get("context_window"))
                    if reported is not None
                    else ""
                )
                + " · /details context shows what fills it"
            )

    def mcp_status(self) -> None:
        """One /status line: how many MCP servers the session may use, and how many wait."""
        tool = self.tools.integrations.get("mcp") if self.tools is not None else None
        sources = getattr(tool, "sources", None)
        if sources is None or not sources.names():
            return
        usable = len(tool.server_names())
        waiting = sum(
            sources.state(name, tool) == "waiting for your yes" for name in sources.project
        )
        line = f"MCP servers: {usable} usable"
        if waiting:
            line += f"; {waiting} of this project's wait{'s' if waiting == 1 else ''} for your yes"
        self.output.note(line + " · /mcp shows them")

    async def mcp_command(self) -> None:
        """/mcp: each server with where it is declared and its state.

        In the full-screen terminal it is a list: Enter on a server reconnects it,
        turns it off or on for this session, or asks whether a project's server may be
        used; the last row adds a server (terminal_mcp). Elsewhere it prints the same.
        """
        choose = getattr(self.terminal, "choose", None)
        if choose is not None and getattr(self.terminal, "screen", None) is not None:
            from .terminal_mcp import mcp_view

            await mcp_view(self, choose)
            return
        from .mcp_commands import session_status

        policy = getattr(self.agent, "policy", None)
        self.show(
            session_status(
                self.tools.integrations.get("mcp"),
                getattr(self.agent, "mode", self.config.get("mode", "build")),
                getattr(policy, "enforcement", self.config.get("enforcement")),
                self.isolation_after_ask(),
                self.config,
                getattr(self.session, "events", ()),
            )
        )

    @property
    def docs_started(self) -> bool:
        """Whether docs mode's steps were used in this session (they may hold work)."""
        return self._docs is not None

    @property
    def docs(self):
        """Docs mode's steps in this session, made on first use."""
        if self._docs is None:
            from .docs_mode import DocsFlow

            self._docs = DocsFlow(self)
        return self._docs

    async def switch_mode(self, mode: str) -> None:
        """Switch modes as /mode does, and say so in one line."""
        current = getattr(self.agent, "mode", None) or self.config["mode"]
        await self.agent.set_mode(mode)
        if mode == "docs" and current != "docs":
            # Tab in docs mode returns here.
            self.terminal.docs_return = current
        self.config["mode"] = self.terminal.mode = mode
        self.show(
            f"Already in {mode} mode."
            if mode == current
            else f"Switched to {mode} mode ({MODE_DESCRIPTIONS[mode]})."
        )

    async def switch_approval(self, target: str) -> str:
        """Switch to Ask, Auto or Sandbox mode ("ask", "auto" or "sandbox") and return the
        line that explains it.

        A refused Sandbox mode raises isolation_unavailable whose message is the line
        that says why. Afterwards the configuration, the footer and the session header
        show the agent's policy, whether or not the switch happened.
        """
        set_approval = getattr(self.agent, "set_approval", None)
        if set_approval is None:
            raise GearFifthError("unavailable", "This session cannot change permissions")
        policy = getattr(self.agent, "policy", None)
        before = approval_mode(policy.approval, policy.enforcement) if policy is not None else "ask"
        try:
            switch = await set_approval(target)
        except GearFifthError as error:
            if error.code == "isolation_unavailable":
                raise GearFifthError(error.code, sandbox_refusal(error.message, before)) from error
            raise
        finally:
            self.sync_approval()
        if not switch["changed"]:
            return f"Already on {MODE_NAMES[target]}."
        return approval_line(switch)

    async def switch_strict(self, strict: bool) -> str:
        """Turn strict mode on or off and return the one line that says so."""
        set_strict = getattr(self.agent, "set_strict", None)
        if set_strict is None:
            raise GearFifthError("unavailable", "This session cannot turn strict checks on or off")
        changed = await set_strict(strict)
        self.sync_approval()
        policy = getattr(self.agent, "policy", None)
        # Sandbox mode asks nothing, so strict checks change nothing until Ask or Auto.
        sandbox = (
            policy is not None and approval_mode(policy.approval, policy.enforcement) == "sandbox"
        )
        line = ""
        if not changed:
            line = "Strict checks are already on." if strict else "Strict checks are already off."
        elif strict:
            line = "Strict checks on: what cannot be undone is asked twice. /strict asks once."
        else:
            line = "Strict checks off: what cannot be undone is asked once. /strict asks twice."
        if sandbox:
            line += " Sandbox asks nothing; this applies on Ask and Auto."
        return line

    def isolation_after_ask(self) -> dict | None:
        """Where /ask leads, from the agent; None when this agent cannot say."""
        after_ask = getattr(self.agent, "isolation_after_ask", None)
        return after_ask() if after_ask is not None else None

    def sync_approval(self) -> None:
        """Show the agent's approval and isolation in the configuration, footer and header."""
        policy = getattr(self.agent, "policy", None)
        if policy is None:
            return
        self.config["approval"] = policy.approval
        self.config["enforcement"] = copy.deepcopy(policy.enforcement)
        self.config["strict"] = self.terminal.strict = bool(getattr(policy, "strict", False))
        self.terminal.approval = approval_mode(policy.approval, policy.enforcement)
        if hasattr(self.output, "permissions_changed"):
            self.output.permissions_changed(self.config)

    async def model_command(self, argument: str) -> None:
        """Show the model and what the configured servers offer, or switch models.

        In the full-screen terminal, /model alone opens a list to choose from;
        everywhere else it prints the models with numbers for /model NUMBER.
        """
        from .model_setup import list_configured_models
        from .presentation import connection_label
        from .providers.registry import describe_selection

        if argument:
            if self.switch_model is None:
                raise ValueError("This client cannot switch models; start a session with --model")
            if argument.isdigit() and argument not in self._model_choices:
                raise ValueError("/model lists the models with their numbers; or use /model NAME")
            name = self._model_choices.get(argument, argument)
            if await self._start_server(name):
                await self._switch_model(name, self._reach(name))
            return
        choose = getattr(self.terminal, "choose", None)
        if (
            self.switch_model is not None
            and choose is not None
            and getattr(self.terminal, "screen", None) is not None
        ):
            await self._model_picker(choose)
            return
        current = describe_selection(self.config)
        self.show(
            f"Model: {current.get('provider')}/{current.get('model')} · "
            f"{connection_label(self.config)}"
        )
        rows = await self.run_cancellable(self._listing, listing=list_configured_models)
        self._model_choices.clear()
        lines = []
        for row in rows:
            if "error" in row:
                lines.append(f"  {row['provider']}: could not list models: {row['error']}")
                continue
            if len(self._model_choices) >= 30:
                continue
            number = str(len(self._model_choices) + 1)
            self._model_choices[number] = row["reference"]
            details = [f"{row['context_window']} tokens"] if row.get("context_window") else []
            details += ["chat only"] if row.get("tools") is False else []
            if row["provider"] == current.get("provider") and row["model"] == current.get("model"):
                details.append("in use")
            lines.append(
                f"  {number}. {row['reference']}" + (f" ({', '.join(details)})" if details else "")
            )
        listed = sum("error" not in row for row in rows)
        if listed > len(self._model_choices):
            lines.append(f"  … and {listed - len(self._model_choices)} more; /model NAME uses any.")
        self.show("\n".join(lines) or "  Your providers listed no models.")
        # As the full-screen list pins it: a runtime installed here but not running.
        from .model_setup import configured_servers, more_models_entries, not_running

        failed = {row["provider"] for row in rows if "error" in row}
        servers = configured_servers(self.config)
        answered = {server.preset for name, server in servers.items() if name not in failed}
        try:
            missing = await not_running(answered)
        except (GearFifthError, OSError):
            missing = []
        startable = self._list_downloaded(missing, servers)
        for line, _command in more_models_entries(missing, (), startable):
            self.show(line)
        if self.switch_model is not None:
            self.show("Switch with /model NUMBER or /model NAME.")

    def _list_downloaded(self, missing, servers) -> set[str]:
        """Under the plain-text list: the models Ollama downloaded here while it is
        installed and does not answer, numbered and marked as not running; choosing
        one starts it. The runtimes so listed."""
        from .model_setup import (
            ModelSource,
            downloaded_ollama_models,
            downloaded_rows,
            ollama_startable,
            stopped_ollama_source,
        )

        if not any(item.preset == "ollama" for item in missing) or not ollama_startable():
            return set()
        downloaded = downloaded_ollama_models()
        if not downloaded:
            return set()
        known = [ModelSource(name, "configured", server) for name, server in servers.items()]
        source = stopped_ollama_source(self.config, known)
        lines = [f"  {source.name} · Ollama, installed here, not running:"]
        for row in downloaded_rows(self.config, source, downloaded):
            self._model_sources[row["reference"]] = source
            self._models.not_running.add(row["reference"])
            if len(self._model_choices) >= 30:
                continue
            number = str(len(self._model_choices) + 1)
            self._model_choices[number] = row["reference"]
            lines.append(f"  {number}. {row['reference']} (not running)")
        self.show("\n".join(lines))
        return {"ollama"}

    def _answered(self) -> bool:
        """Whether the model in use has answered in this session since it was chosen:
        the last task's report, which a switch clears, says so."""
        report = getattr(self.terminal, "context_report", None) or {}
        return report.get("stop") == "completed" or report.get("context_tokens") is not None

    def _reach(self, name: str) -> str:
        """Declare the server of model ``name`` for this session when it is not set up
        yet, as a listing found it; the words that say how to keep it, or ""."""
        from .model_setup import declare_source

        source = self._model_sources.get(name)
        if source is None or source.kind == "configured":
            return ""
        declare_source(self.config, source)
        # A server the session started with is reached as it was given.
        return "" if source.kind == "session" else " gearfifth connect saves it for new sessions."

    def _remember_session_server(self) -> None:
        """Keep the server in use, with the model, when the configuration does not
        declare it, such as one given with --provider and --endpoint."""
        from .model_setup import session_source

        try:
            source = session_source(self.config)
        except Exception:
            return  # Nothing to keep: the list shows the configured servers.
        if source is not None:
            _, used = self._session_sources.setdefault(source.name, (source, set()))
            used.add(self.config["model"]["model"])

    def _all_sources(self) -> list:
        """Every source /model lists: the configured servers and hosted services, then
        the servers this session used and the ones found running here before."""
        from .model_setup import model_sources

        sources = model_sources(self.config)
        names = {source.name for source in sources}
        endpoints = {source.server.endpoint for source in sources if source.server is not None}
        kept = [source for source, _ in self._session_sources.values()] + list(self._found)
        for source in kept:
            endpoint = source.server.endpoint if source.server is not None else None
            if source.name in names or endpoint in endpoints:
                continue
            names.add(source.name)
            endpoints.add(endpoint)
            sources.append(source)
        return sources

    def _base_rows(self, source) -> list[dict]:
        """The rows of ``source`` known without asking it: the models the configuration
        declares, or the models this session used on it."""
        from .model_setup import declared_models

        if source.kind == "configured":
            return declared_models(self.config, source.name)
        _, used = self._session_sources.get(source.name, (None, set()))
        return [
            {"reference": f"{source.name}/{model}", "provider": source.name, "model": model}
            for model in sorted(used)
        ]

    def _remember_models(self, entries) -> None:
        """Keep each listed model's source, and give the terminal the names to offer.

        ``entries`` holds ``(source, row)`` pairs in the order they are listed.
        """
        from .providers.registry import describe_selection

        current = describe_selection(self.config)
        names = []
        for source, row in entries:
            self._model_sources[row["reference"]] = source
            details = [source.name]
            if row.get("context_window"):
                details.append(context_words(row["context_window"]))
            if row.get("tools") is False:
                details.append("chat only")
            if (row["provider"], row["model"]) == (current.get("provider"), current.get("model")):
                details.append("in use")
            names.append((row["reference"], " · ".join(details)))
        if hasattr(self.terminal, "model_names"):
            self.terminal.model_names = list(dict(names).items())
            changed = getattr(self.terminal, "model_names_changed", None)
            if changed is not None:
                changed()

    def _refresh_model_names(self) -> None:
        """Ask every source for its models in the background, at most once a minute;
        until they answer, the terminal offers the models the configuration declares."""
        loop = asyncio.get_running_loop()
        if self._names_task is not None and not self._names_task.done():
            return
        if self._names_at is not None and loop.time() - self._names_at < 60:
            return
        self._names_at = loop.time()
        self._names_task = loop.create_task(self._collect_model_names())

    async def _collect_model_names(self) -> None:
        try:
            await self._collect_model_names_now()
        except Exception:
            pass  # The names are a help while typing; /model NAME works without them.

    async def _collect_model_names_now(self) -> None:
        from .model_setup import found_sources, source_models

        sources = self._all_sources()
        self._remember_models(
            (source, row)
            for source in sources
            for row in [*self._base_rows(source), *self._model_lists.get(source.name, [])]
        )
        try:
            sources += await found_sources(self.config, sources)
        except Exception:
            pass  # Names from the other sources are still offered.
        listed = await asyncio.gather(
            *(source_models(self.config, source) for source in sources), return_exceptions=True
        )
        entries = []
        for source, served in zip(sources, listed, strict=True):
            entries += [(source, row) for row in self._base_rows(source)]
            if not isinstance(served, BaseException):
                self._model_lists[source.name] = served
                entries += [(source, row) for row in served]
        self._remember_models(entries)

    async def _switch_model(self, name: str, note: str = "") -> None:
        """Switch to the model ``name`` names, and say so in one line, ending with ``note``."""
        selected = await self.switch_model(name)
        self._remember_session_server()
        if hasattr(self.terminal, "context_report"):
            # The context shown for the earlier model does not describe this one.
            self.terminal.context_report = {}
        self.show(
            f"Switched to {selected['provider']}/{selected['model']}. "
            "The session keeps this model when you resume it."
            + (
                " Model roles from your configuration are off for this session."
                if selected.get("roles_cleared")
                else ""
            )
            + note
            + (f"\nWarning: {selected['warning']}" if selected.get("warning") else "")
        )

    def model_menu(self, on_change=None):
        """The /model list for this session (``model_setup.ModelMenu``), not started:
        every source /model lists, the rows known without asking, and what this
        session's earlier lists kept."""
        from .model_setup import ModelMenu

        sources = self._all_sources()
        return ModelMenu(
            self.config,
            sources,
            {source.name: self._base_rows(source) for source in sources},
            self._models,
            answered=self._answered,
            watch_seconds=WATCH_SECONDS,
            on_change=on_change,
        )

    def menu_closed(self, menu) -> None:
        """Keep what an open list found, so that /model NAME offers it and reaches
        its servers; a server not set up yet is declared when one of its models is
        chosen (``_reach``)."""
        self._remember_models(menu.entries())
        for _source, row in menu.entries():
            if row.get("not_running"):
                self._models.not_running.add(row["reference"])
            else:
                self._models.not_running.discard(row["reference"])

    async def _start_server(self, name: str) -> bool:
        """Start Ollama when ``name`` is one of the models a list read from its folder
        while it did not run, and it still does not answer: the user chose it. One
        line says it starts, and one line why it did not; False then."""
        from .model_setup import ollama_answers, start_ollama

        if name not in self._models.not_running:
            return True
        if not await ollama_answers():
            self.show("Starting Ollama…")
            from .credentials import default_home

            problem = await start_ollama(Path(self.config.get("home") or default_home()))
            if problem:
                self.show(problem)
                return False
        source = self._model_sources.get(name)
        self._models.not_running = {
            reference
            for reference in self._models.not_running
            if self._model_sources.get(reference) is not source
        }
        return True

    async def _model_picker(self, choose) -> None:
        """/model in the full-screen terminal: choose from a list, then switch as /model NAME.

        The list is ``model_setup.ModelMenu``, as every frontend shows it: it opens
        at once with the models the configuration declares and the one in use, and
        fills in as each source answers: every configured server, every hosted
        service with a key, and every model server running on this computer that is
        not set up yet, all asked side by side, as ``gearfifth models`` asks them. A
        source that cannot be read gets one line. The configured model roles are
        listed below the models. What to do to see more models, such as starting a
        runtime installed here, is pinned under the filter, and such a runtime is
        looked for again every few seconds while the list is open. Closing the list
        stops the requests.
        """
        from .model_setup import choose_session_model
        from .providers.registry import describe_selection
        from .terminal_picker import Choice, Picker

        menu = self.model_menu()
        provider, model = menu.provider, menu.model
        in_use_name = menu.in_use_name
        picker = Picker(
            "Choose a model",
            current=menu.in_use,
            typed='Use "{}" as the exact model name',
            typed_hint="Type a model name to use one not listed",
            hint="type part of a name, or a whole model name",
            noun=("model", "models"),
            numbered=True,
        )
        if menu.roles:
            picker.set_sections([(menu.state()["roles_heading"], menu.role_lines())])

        def show(_menu=None) -> None:
            state = menu.state()
            picker.groups = {group["name"]: group["heading"] for group in state["groups"]}
            picker.set_choices(
                Choice(row["reference"], row["reference"], tuple(row["details"]), group["name"])
                for group in state["groups"]
                for row in group["rows"]
            )
            picker.set_pinned(entry["text"] for entry in state["pinned"])
            picker.set_status((line["tone"], line["text"]) for line in state["status"])
            picker.set_filling(state["filling"])

        show()
        menu.on_change = show
        menu.start()
        try:
            chosen = await choose(picker)
        finally:
            await menu.stop()
        # /model NAME offers what the list found, and reaches its servers.
        self.menu_closed(menu)
        if chosen is None:
            self.show(f"Model unchanged: {in_use_name}.")
            return
        # A server not set up yet is declared for this session only.
        note = self._reach(chosen)
        try:
            target = describe_selection(choose_session_model(self.config, chosen))
        except GearFifthError:
            target = {}  # The switch below says what is wrong with the name.
        if provider is not None and (target.get("provider"), target.get("model")) == (
            provider,
            model,
        ):
            self.show(f"Already using {in_use_name}; nothing changed.")
            return
        if await self._start_server(chosen):
            await self._switch_model(chosen, note)

    async def _listing(self, listing, cancel: asyncio.Event) -> list[dict]:
        task = asyncio.create_task(listing(self.config))
        stop = asyncio.create_task(cancel.wait())
        try:
            await asyncio.wait({task, stop}, return_when=asyncio.FIRST_COMPLETED)
            if cancel.is_set():
                raise GearFifthError("cancelled", "Stopped listing the models")
            return await task
        finally:
            task.cancel()
            stop.cancel()
            await asyncio.gather(task, stop, return_exceptions=True)

    def workspace(self) -> Path | None:
        """The session's workspace, for showing paths inside it relative to it."""
        folder = self.config.get("workspace") or getattr(self.agent, "workspace", None)
        return Path(folder) if folder else None

    async def extension_command(self, command, argument, cancel):
        from .sdk import Context, invoke, text_result

        definition = self.agent.extension_commands[command]
        context = Context(self.agent.workspace, self.agent.mode, self.session.id, cancel)
        result = text_result(
            await invoke(
                definition.execute,
                argument,
                context,
                cancel=cancel,
                timeout_ms=definition.timeout_ms,
            )
        )
        if len(result.encode()) > 64 * 1024:
            raise GearFifthError("extension_error", "Extension command output exceeds 64 KiB")
        return result

    async def run_cancellable(self, operation, **arguments):
        cancel = asyncio.Event()
        self.terminal.active_cancel = cancel
        try:
            async with self.activity(cancel) if self.activity is not None else nullcontext():
                return await operation(**arguments, cancel=cancel)
        finally:
            self.terminal.active_cancel = None

    def inspection_reader(self):
        if self._inspection_reader is None:
            from .inspection import InspectionReader

            self._inspection_reader = InspectionReader(self.agent)
        return self._inspection_reader

    async def inspect_command(self, view: str, cancel: asyncio.Event, **options) -> dict:
        operation = self.inspect_view or self.inspection_reader().inspect
        return await self.await_inspection(operation(view, **options), cancel)

    async def details_command(self, argument: str) -> None:
        from .details import details_text

        values = argument.split()
        if not values:
            self.overview()
            return
        if values[:1] == ["logs"]:
            self.logs_command(" ".join(values[1:]))
            return
        if values == ["context"]:
            self.context_command()
            return
        if values == ["changes"]:
            from .presentation import change_rows
            from .terminal_style import conversation_columns

            result = await self.run_cancellable(self.inspect_command, view="changes")
            # A readable list: each file, its counts and its diff, as the app draws them,
            # for the conversation's width (narrower beside the activity panel).
            decorated = getattr(self.output, "decorated", False)
            columns = conversation_columns(self.output.output) if decorated else 0
            width = max(20, columns - 4) if decorated else None
            color = bool(getattr(self.output, "color", False))
            self.output.block(change_rows(result["data"], width, color))
            return
        options = {}
        usage = (
            "Use /details, /details N [BYTE_OFFSET], /details before N, /details changes, "
            "/details logs or /details context; N is a step number from /details"
        )
        if values:
            if len(values) == 2 and values[0] == "before":
                options["before_seq"] = number(values[1], usage)
            elif 1 <= len(values) <= 2:
                options["event_seq"] = number(values[0], usage)
                if len(values) == 2:
                    options["offset"] = number(values[1], usage)
            else:
                raise ValueError(usage)
        result = await self.run_cancellable(self.inspect_command, view="details", **options)
        self.show(details_text(result["data"]))

    async def artifact_command(
        self, path: str, offset: int, sha256: str | None, cancel: asyncio.Event
    ) -> dict:
        operation = self.artifact_view or self.inspection_reader().artifact
        return await self.await_inspection(operation(path, offset, sha256), cancel)

    async def await_inspection(self, operation, cancel: asyncio.Event) -> dict:
        request = asyncio.create_task(operation)
        cancelled = asyncio.create_task(cancel.wait())
        try:
            await asyncio.wait({request, cancelled}, return_when=asyncio.FIRST_COMPLETED)
            if cancel.is_set():
                raise GearFifthError("cancelled", "Inspection cancelled")
            return await request
        finally:
            # The shared reader keeps its detached worker reserved if this waiter leaves.
            request.cancel()
            cancelled.cancel()
            await asyncio.gather(request, cancelled, return_exceptions=True)

    async def timelines_command(self, argument: str) -> bool:
        from .timelines import TIMELINE_ERRORS

        recorder = getattr(self.agent, "timelines", None)
        if recorder is None:
            self.show("Timeline storage is unavailable in this session.")
            return True
        if argument in ("list", "graph"):
            argument = ""
        panel = getattr(getattr(self.terminal, "screen", None), "panel", None)
        if not argument and panel is not None and panel.enter():
            panel.open_page("timelines")
            return True
        action, _, point = argument.partition(" ")
        if action in {"start", "run", "review", "status"}:
            runs = getattr(self.terminal, "timeline_runs", None)
            if runs is None:
                self.show("Run and review timeline tasks from the terminal.")
                return True
            if action in {"review", "status"} and len(point.split()) != 1:
                self.show(f"Use /timelines {action} SESSION_ID.")
                return True
            if action in {"run", "start"}:
                match = re.fullmatch(r"(\S+)\s(.*)", point, re.DOTALL)
                if not match or not match[2].strip():
                    owner = "CHECKPOINT_ID" if action == "start" else "SESSION_ID"
                    self.show(f"Use /timelines {action} {owner} TASK.")
                    return True
                source = self.session.id
                if action == "start":
                    child, result = await runs.start(recorder.index, source, match[1], match[2])
                    self.show(result)
                    current_panel = getattr(getattr(self.terminal, "screen", None), "panel", None)
                    follow = getattr(current_panel, "follow_timeline_agent", None)
                    if callable(follow):
                        follow(source, match[1], child)
                    return True
                result = await runs.launch(recorder.index, source, match[1], match[2])
            elif action == "review":
                result = await runs.review(recorder.index, self.session.id, point.strip())
            else:
                result = await runs.status(recorder.index, self.session.id, point.strip())
            self.show(result)
            return True
        if action in {"turns", "fork-after"}:
            if (action == "turns" and point.strip()) or (
                action == "fork-after" and not point.strip()
            ):
                self.show("Use /timelines turns or /timelines fork-after PROMPT_OR_#N.")
                return True
            return await self.fork_after_prompt(recorder, point.strip())
        if argument and (action not in {"fork", "rewind"} or not point.strip()):
            self.show("Use /timelines " + USAGE["/timelines"] + ".")
            return True
        try:
            await recorder.start(idle=not self.agent._busy)
            if not action:
                graph = await asyncio.to_thread(recorder.index.graph, self.session.id)
                lines = [
                    f"{sanitize(head.get('display_name') or head['name'])}  {head['status']}  {head['session']}"
                    for head in graph["heads"]
                ]
                lines.extend(f"{n['id']}  {sanitize(n['label'])}" for n in graph["nodes"])
                self.show("\n".join(lines) or "Waiting for the first completed step.")
                return True
            if action == "rewind" and self.agent._busy:
                self.show("Finish or stop the current task before rewinding.")
                return True
            child = await asyncio.to_thread(recorder.index.fork, self.session.id, point.strip())
        except TIMELINE_ERRORS as error:
            self.show(f"Could not open the timeline. {error}")
            return True
        if action == "rewind" and self.switch_session is not None:
            return await self.resume_command(child)
        self.show(f"Created timeline {child}. Open it with gearfifth --resume {child}.")
        return True

    async def fork_after_prompt(self, recorder, query: str) -> bool:
        from .timeline_steps import prompt_checkpoints
        from .timelines import TIMELINE_ERRORS

        source = self.session.id
        try:
            # Capture one view of the journal at submission. A later completed turn
            # must not turn an ambiguous or unfinished request into a different fork.
            events = tuple(self.session.events)
            graph = await asyncio.to_thread(recorder.index.graph, source)
            prompts = await asyncio.to_thread(prompt_checkpoints, graph, events)
            numbered = enumerate(prompts, 1)
            if re.fullmatch(r"#[0-9]+", query):
                number = query[1:].lstrip("0") or "0"
                matches = [(n, row) for n, row in numbered if str(n) == number]
            else:
                term = " ".join(query.split()).casefold()
                matches = [(n, row) for n, row in numbered if term in row[0].casefold()]
            if not matches:
                self.show("No matching user turn." if query else "No user turns in this session.")
            elif not query or len(matches) > 1:
                lines = [
                    f"  #{n}  {label[:100] or '(empty prompt)'}"
                    + ("" if checkpoint else "  [no saved turn end]")
                    for n, (label, checkpoint) in matches
                ]
                self.show("\n".join([*lines, "Choose a turn with /timelines fork-after #N."]))
            elif checkpoint := matches[0][1][1]:
                child = await asyncio.to_thread(recorder.index.fork, source, checkpoint)
                self.show(f"Created timeline {child}. Open it with gearfifth --resume {child}.")
            else:
                self.show(f"No saved checkpoint at the end of turn #{matches[0][0]}.")
        except TIMELINE_ERRORS as error:
            self.show(f"Could not open the timeline. {error}")
        return True

    async def resume_command(self, argument: str) -> bool:
        """/resume: choose another saved session of this folder from the list --resume
        shows, or name one, and open it in place of this one; False when it is ready."""
        from .session import resolve_session_id

        if self.switch_session is None:
            self.show(RESUME_ELSEWHERE)
            return True
        directory = Path(self.config["home"]) / ".gearfifth/sessions"
        current = self.session.id
        if argument:
            chosen = resolve_session_id(directory, argument)
            if chosen == current:
                self.show("That is the session open now.")
                return True
        else:
            picker = session_picker(directory, Path(self.config["workspace"]), current=current)
            if picker is None:
                self.show("No other saved session for this folder.")
                return True
            if getattr(self.terminal, "screen", None) is None:
                # Plain output: the list, and the command that opens one.
                rows = [
                    f"  {choice.value}  {' · '.join((choice.label, *choice.details))}"
                    for choice in picker.choices
                ]
                rows += [f"  {line}" for _, lines in picker.sections for line in lines]
                self.show("\n".join([*rows, "Open one with /resume ID."]))
                return True
            chosen = await self.terminal.choose(picker)
            if chosen is None:
                self.show("Session unchanged.")
                return True
        ready = self.switch_session(chosen)
        if inspect.isawaitable(ready):
            await ready
        return False

    def overview(self) -> None:
        """/details: what the last task did, as its report says it (result, checks and
        changed files), then its steps by number, short; /details N shows one in full.
        Read from the session's own records; no model request."""
        report = self.agent.report()
        lines = [task_report(report, self.workspace()) if report.get("stop") else "No task yet."]
        events = list(getattr(self.session, "events", []) or [])
        start = next(
            (
                index
                for index in range(len(events) - 1, -1, -1)
                if events[index]["kind"]["type"] == "user_message"
            ),
            None,
        )
        summaries, calls, steps = {}, {}, []
        for event in events[start:] if start is not None else []:
            kind = event["kind"]
            if kind["type"] == "tool_call_requested" and isinstance(kind.get("call"), dict):
                calls[kind["call"].get("id")] = kind["call"]
            elif kind["type"] == "tool_started" and isinstance(kind.get("call_id"), str):
                summaries[kind["call_id"]] = str(kind.get("summary") or "")
            elif kind["type"] in {"tool_finished", "helper_tool_finished"}:
                result = kind["result"] if isinstance(kind.get("result"), dict) else {}
                if kind["type"] == "helper_tool_finished":
                    label = "subagent " + step_call(kind.get("call"))
                else:
                    identifier = result.get("call_id")
                    call, label = calls.get(identifier), summaries.get(identifier)
                    if not label or label == (call or {}).get("name"):
                        label = step_call(call)  # a summary that only names the tool
                label = label.split("\n")[0]
                label = label if len(label) <= 72 else label[:71] + "…"
                code = result.get("exit_code")
                outcome = f"exit {code}" if code is not None else str(result.get("status", ""))
                steps.append(sanitize(f"  {event['seq']}  {label} · {outcome}", exact=True))
        if steps:
            lines.append("Steps · /details N shows one in full")
            lines.extend(steps[-STEPS_SHOWN:])
            if len(steps) > STEPS_SHOWN:
                first = steps[-STEPS_SHOWN].split()[0]
                lines.append(f"Earlier steps of this task: /details before {first}")
        if start is not None and any(
            event["kind"]["type"] in {"tool_finished", "helper_tool_finished"}
            for event in events[:start]
        ):
            lines.append(f"Steps of earlier tasks: /details before {events[start]['seq']}")
        self.show("\n".join(lines))

    def context_command(self):
        """/details context: what fills the context, measured locally."""
        self.show(self.context_detail())

    def context_detail(self) -> str:
        context = self.agent.context()
        lines = [
            "Context · local inspection; no model request",
            "Each request sends the model its instructions, the tools and the conversation so "
            "far; this counts them in tokens, as the status line does.",
            f"estimated {estimated_tokens(context):,} tokens at 4 bytes per token; parts are estimates",
        ]
        if context.get("context_tokens") is not None:
            lines.append(f"last reply reported {context['context_tokens']:,} context tokens")
        lines.extend(
            f"  {key.replace('_', ' ')}: {value if value is not None else 'unknown'}"
            for key, value in context.items()
        )
        calls, results, repeated = {}, {}, set()
        for event in self.session.events:
            kind = event["kind"]
            if kind["type"] == "tool_started":
                calls[kind["call_id"]] = kind["tool"]
            elif kind["type"] == "tool_finished":
                result = kind["result"]
                results[result["call_id"]] = result.get("output", "")
            elif kind["type"] == "result_shortened":
                if kind.get("refers_to"):
                    repeated.add(kind["call_id"])
                else:
                    repeated.discard(kind["call_id"])
        lines.append(f"tool results: {len(results)} saved · {len(repeated)} repeated results")
        for identifier, text in sorted(
            results.items(), key=lambda item: len(item[1]), reverse=True
        )[:10]:
            lines.append(
                f"  {calls.get(identifier, 'tool')} {identifier}: {len(text.encode()):,} saved bytes"
            )
        return "\n".join(lines)

    async def memory_command(self, argument: str):
        action, _, rest = argument.partition(" ")
        if action == "auto":
            if rest not in {"on", "off"}:
                raise ValueError("Use /memory auto on or /memory auto off")
            self.show(await self.agent.set_automatic_memory(rest == "on"))
        elif action == "status":
            self.show(self.agent.memory_status())
        elif action == "recall":
            if not rest.strip():
                raise ValueError("Use /memory recall <query>")
            self.show(await self.run_cancellable(self.agent.memory_recall, query=rest))
        elif action == "browse":
            parts = rest.split()
            if len(parts) > 2:
                raise ValueError("Use /memory browse [source-id] [cursor]")
            source_ids, cursor = None, None
            if len(parts) == 1 and ":" in parts[0]:
                cursor = parts[0]
            elif parts:
                source_ids = [parts[0]]
                cursor = parts[1] if len(parts) == 2 else None
            self.show(
                await self.run_cancellable(
                    self.agent.memory_recall,
                    view="catalogue",
                    source_ids=source_ids,
                    cursor=cursor,
                )
            )
        elif action == "clear":
            self.show(await self.agent.clear_automatic_memory())
            self.show(
                "Earlier events are excluded from automatic recall. Saved session logs remain."
            )
        elif action in {"", "search", "find", "add", "set", "forget", "show"}:
            await self.saved_memory_command(self.memory, argument, "/memory")
            if action in {"add", "set", "forget"}:
                await self.agent.project_memory_changed()
        else:
            raise ValueError(
                "Notes: /memory, /memory add <note>, /memory show <id>, /memory set <id> <note>, /memory forget <id>\n"
                "Session recall: /memory status, /memory auto on|off, /memory recall <query>, "
                "/memory browse [source-id] [cursor], /memory clear"
            )

    async def saved_memory_command(self, store, argument: str, prefix: str):
        action, _, rest = argument.partition(" ")
        if action == "add":
            entry = await asyncio.to_thread(store.remember, rest)
            self.show(f"Saved memory #{entry['id']}")
        elif action in {"set", "forget"}:
            identifier, _, text = rest.partition(" ")
            if action == "forget" and text:
                raise ValueError(f"Use {prefix} forget ID, with only the note's number")
            entry = store.get(
                number(identifier, f"Use {prefix} {action} ID, with a number from {prefix}")
            )
            if action == "set":
                await asyncio.to_thread(store.replace, entry["id"], entry["revision"], text)
                self.show(f"Updated memory #{entry['id']}")
            else:
                await asyncio.to_thread(store.forget, entry["id"], entry["revision"])
                self.show(f"Forgot memory #{entry['id']}")
        elif action == "show":
            self.show(store.get(number(rest, f"Use {prefix} show ID, with a number from {prefix}")))
        elif action in {"", "search", "find"}:
            self.show(store.page(rest if action else "") or "No saved memory.")
        else:
            raise ValueError("Use add NOTE, set ID NOTE, show ID, forget ID, or search WORDS")

    async def agents_command(self, argument: str):
        action, _, rest = argument.partition(" ")
        catalogue = self.agent.profiles
        if not action:
            self.show(catalogue.status())
            self.show(
                "Ask Gear Fifth to use a custom subagent. Read-only ones need --subagents; team "
                "ones need /team on in Build mode. Both share this task's request budget."
            )
        elif action == "show" and rest:
            selected = catalogue.select(rest)
            self.show(
                {
                    **selected.metadata(),
                    **selected.provenance(),
                    "instructions": selected.instructions,
                }
            )
        elif action in {"reload", "memory"}:
            if self.agent._busy:
                raise GearFifthError(
                    "busy", "Change profiles or their notes while no task is running"
                )
            if action == "reload" and not rest:
                self.show(catalogue.reload())
            elif action == "memory" and rest:
                name, _, command = rest.partition(" ")
                await self.saved_memory_command(
                    catalogue.memory(name), command, f"/agents memory {name}"
                )
            else:
                raise ValueError(
                    "Use /agents reload or /agents memory NAME [add|set|show|forget|search] ..."
                )
        else:
            raise ValueError(
                "Use /agents, /agents show NAME, /agents reload, or /agents memory NAME [COMMAND]"
            )

    async def plugins_command(self, argument: str):
        from .plugin_commands import run_plugin_command
        from .plugins import PluginStore

        if self.agent._busy:
            raise GearFifthError("busy", "Manage plugins while no task is running")
        words = shlex.split(argument)
        store = PluginStore(Path(self.config.get("home", Path.home())), self.agent.workspace)
        result = run_plugin_command(store, words)
        if words and words[0] in {"disable", "remove", "upgrade"} and self.agent.plugins:
            mcp = self.tools.integrations.get("mcp")
            if mcp is not None:
                await mcp.disconnect(
                    [
                        server
                        for server, owner in self.agent.plugins.server_owners.items()
                        if owner == result["name"]
                    ]
                )
        self.show(result)

    async def team_command(self, argument: str):
        action, _, rest = argument.partition(" ")
        if action in {"on", "off"} and not rest:
            self.show(await self.agent.set_teams_enabled(action == "on"))
        elif action in {"", "status"}:
            self.show(self.agent.team_status(rest or None))
        elif action == "integrate" and rest:
            self.show(await self.run_cancellable(self.agent.integrate_team, team_id=rest))
        else:
            raise ValueError("Use /team, /team on|off, /team status [id], or /team integrate <id>")

    def logs_command(self, argument: str):
        """/details logs: saved command output, listed, read a page at a time, or forgotten."""
        parts = argument.split()
        if not parts:
            self.show(self.tools.logs.list())
        elif parts[0] == "forget" and len(parts) == 2:
            self.tools.logs.forget(parts[1])
            self.show(f"Forgot log {parts[1]}")
        else:
            self.show(
                self.tools.logs.read(
                    parts[0],
                    parts[1] if len(parts) > 1 else "stdout",
                    number(parts[2], "Use /details logs ID [stdout|stderr [BYTE_OFFSET]]")
                    if len(parts) > 2
                    else 0,
                )
            )

    def jobs_command(self, argument: str):
        parts = argument.split()
        if not parts:
            self.show(self.tools.jobs.list())
        elif parts[0] == "stop" and len(parts) == 2:
            self.show(self.tools.jobs.stop(parts[1]))
        elif parts[0] == "forget" and len(parts) == 2:
            self.tools.jobs.forget(parts[1])
            self.show(f"Forgot job {parts[1]}")
        else:
            self.show(self.tools.jobs.get(parts[0]))
            self.show(
                self.tools.jobs.read_output(
                    parts[0],
                    parts[1] if len(parts) > 1 else "stdout",
                    number(parts[2], "Use /jobs ID [stdout|stderr [BYTE_OFFSET]]")
                    if len(parts) > 2
                    else 0,
                )
            )
