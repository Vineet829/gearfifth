"""Local session commands answer in plain words, without a model request."""

import io
import re
from types import SimpleNamespace

import pytest
from prompt_toolkit.utils import get_cwidth

from gearfifth.commands import COMMANDS, SessionCommands, help_text
from gearfifth.modes import ASK_IS_PERMISSION, DOCS_BY_COMMAND, NAMES, mode_list
from gearfifth.presentation import Presenter


class Agent:
    def __init__(self, workspace):
        self.workspace = workspace
        self.mode = "build"
        self.extension_commands = {}
        self.conversation_bytes = 40000
        self.restored = []

    async def set_mode(self, mode):
        self.mode = mode

    def context(self):
        return {
            "context_tokens": None,
            "system_bytes": 4000,
            "conversation_bytes": self.conversation_bytes,
            "tools_bytes": 4000,
        }

    async def compact(self, cancel, focus=""):
        self.conversation_bytes = 2000
        return {"before": None, "usage": {}}

    async def undo(self, cancel):
        return {"restored": self.restored}


def unused(*_arguments):
    raise AssertionError("A note was looked up without a valid number")


def commands(tmp_path, *, screen=None):
    output = io.StringIO()
    agent = Agent(tmp_path)
    config = {"workspace": str(tmp_path), "mode": "build"}
    terminal = SimpleNamespace(mode="build", screen=screen, active_cancel=None)
    notes = SimpleNamespace(get=unused)
    runner = SessionCommands(agent, config, None, None, Presenter(output=output), terminal, notes)
    return runner, output, agent


async def test_help_describes_every_command_with_the_menu_text_and_lists_keys(tmp_path):
    runner, output, _ = commands(tmp_path, screen=object())
    await runner.run("/help")
    shown = output.getvalue()
    lines = shown.splitlines()
    for command, description in COMMANDS.items():
        index = next(i for i, line in enumerate(lines) if line.split()[:1] == [command])
        # A long usage puts its description on the next line.
        assert description in lines[index] or description in lines[index + 1]
    assert "Keys" in shown and "Ctrl-R" in shown and "PgUp / PgDn" in shown
    # Every mode of the mode table, in its order.
    assert "/mode " + "|".join(NAMES) in shown and "/mode plan|build|tdd" in shown


def test_help_without_a_screen_names_only_the_stop_keys():
    text = help_text(keys=False, working_hint=True)
    assert "Keys" not in text and "Esc or Ctrl-C stops the current task" in text
    assert "While working" not in help_text(keys=False, working_hint=False)


async def test_mode_shows_the_current_mode_and_names_the_choices(tmp_path):
    runner, output, agent = commands(tmp_path)
    await runner.run("/mode")
    assert "Current mode: build (Edit & execute)." in output.getvalue()
    assert mode_list(prefix="/mode ") in output.getvalue()
    assert "/mode plan, /mode build or /mode tdd." in output.getvalue()
    await runner.run("/mode plann")
    assert 'Unknown mode "plann".' in output.getvalue()
    await runner.run("/mode plan")
    assert "Switched to plan mode (Explore & plan)." in output.getvalue()
    assert agent.mode == runner.terminal.mode == "plan"


async def test_mode_docs_stays_in_the_mode_and_says_that_docs_turns_it_on(tmp_path):
    runner, output, agent = commands(tmp_path)
    await runner.run("/mode docs")
    assert output.getvalue().splitlines() == [DOCS_BY_COMMAND]
    assert agent.mode == runner.terminal.mode == runner.config["mode"] == "build"


async def test_mode_ask_changes_nothing_and_says_that_ask_is_a_permission(tmp_path):
    runner, output, agent = commands(tmp_path)
    await runner.run("/mode ask")
    assert output.getvalue().splitlines() == [
        "Ask is a permission setting: /ask (or Shift-Tab) turns it on; Plan only reads."
    ]
    assert output.getvalue().strip() == ASK_IS_PERMISSION
    assert agent.mode == runner.terminal.mode == runner.config["mode"] == "build"


async def test_unknown_command_suggests_the_closest_one(tmp_path):
    runner, output, _ = commands(tmp_path)
    await runner.run("/stauts")
    assert output.getvalue() == (
        "Unknown command /stauts. Did you mean /status? /help lists every command.\n"
    )
    await runner.run("/zzzz")
    assert "Unknown command /zzzz. /help lists every command." in output.getvalue()


@pytest.mark.parametrize(
    "command,usage",
    [
        (
            "/details abc",
            "Use /details, /details N [BYTE_OFFSET], /details before N, /details changes, "
            "/details logs or /details context",
        ),
        ("/details before x", "N is a step number from /details"),
        ("/memory show x", "Use /memory show ID, with a number from /memory"),
        ("/memory forget x", "Use /memory forget ID, with a number from /memory"),
    ],
)
async def test_a_word_where_a_number_belongs_shows_the_usage(tmp_path, command, usage):
    runner, output, _ = commands(tmp_path)
    await runner.run(command)
    assert usage in output.getvalue() and "invalid literal" not in output.getvalue()


async def test_compact_says_how_much_smaller_the_conversation_became(tmp_path):
    runner, output, _ = commands(tmp_path)
    await runner.run("/compact")
    assert output.getvalue() == "Conversation compacted: about 12k → 2.5k tokens (estimate).\n"


async def test_undo_names_restored_files_relative_to_the_workspace(tmp_path):
    runner, output, agent = commands(tmp_path)
    agent.restored = [str(tmp_path / "src/value.txt")]
    await runner.run("/undo")
    agent.restored = []
    await runner.run("/undo")
    assert output.getvalue() == "Restored files: src/value.txt\nNo files needed restoring.\n"


async def test_undo_says_in_one_line_when_a_command_ran_without_a_save(tmp_path):
    runner, output, agent = commands(tmp_path)
    results = iter(
        [
            {"restored": [str(tmp_path / "a.txt")], "unsaved": 2},
            {"restored": [], "unsaved": 1},
        ]
    )

    async def undo(cancel):
        return next(results)

    agent.undo = undo
    await runner.run("/undo")
    await runner.run("/undo")
    assert output.getvalue().splitlines() == [
        "Restored files: a.txt",
        "2 commands ran without a saved workspace, so what they changed stays.",
        "No files needed restoring.",
        "1 command ran without a saved workspace, so what they changed stays.",
    ]


def undo_session(tmp_path, replies):
    from test_core import setup

    agent, _, session, workspace, _ = setup(tmp_path, replies)
    output = io.StringIO()
    config = {"workspace": str(workspace), "mode": "build"}
    terminal = SimpleNamespace(mode="build", screen=None, active_cancel=None)
    notes = SimpleNamespace(get=unused)
    runner = SessionCommands(
        agent, config, session, None, Presenter(output=output), terminal, notes
    )
    return runner, output, agent, workspace


async def test_undo_puts_back_a_file_a_command_deleted(tmp_path):
    from test_core import answer, call

    replies = [call("shell", {"command": "rm notes.txt"}, "c"), answer()]
    runner, output, agent, workspace = undo_session(tmp_path, replies)
    (workspace / "notes.txt").write_text("notes\n")
    try:
        await agent.run_task("remove the notes")
        assert not (workspace / "notes.txt").exists()
        await runner.run("/undo")
    finally:
        agent.close()
    assert (workspace / "notes.txt").read_text() == "notes\n"
    assert output.getvalue() == "Restored files: notes.txt\n"


async def test_undo_with_nothing_to_undo_and_no_commands_keeps_its_one_line(tmp_path):
    from test_core import answer, call

    replies = [call("read", {"path": "notes.txt"}, "r"), answer()]
    runner, output, agent, workspace = undo_session(tmp_path, replies)
    (workspace / "notes.txt").write_text("notes\n")
    try:
        await agent.run_task("read the notes")
        await runner.run("/undo")
    finally:
        agent.close()
    assert output.getvalue() == "No file changes to undo\n"


async def test_model_lists_numbered_choices_and_switches_by_number_or_name(tmp_path, monkeypatch):
    import gearfifth.model_setup as model_setup

    async def listing(config):
        return [
            {"reference": "local/a", "provider": "local", "model": "a", "context_window": 8192},
            {"reference": "local/b", "provider": "local", "model": "b"},
            {"provider": "hosted", "error": "could not list models at https://h.example.test"},
        ]

    switched = []

    async def switch(name):
        switched.append(name)
        selected = {"provider": "local", "model": name.split("/")[-1], "roles_cleared": True}
        if name.startswith("lcoal/"):  # as Runtime.set_model reports it (V7-11)
            selected["model"], selected["warning"] = name, "/model = ... (declared: local)"
        return selected

    monkeypatch.setattr(model_setup, "list_configured_models", listing)
    output = io.StringIO()
    config = {
        "workspace": str(tmp_path),
        "mode": "build",
        "model": {"provider": "local", "model": "a", "endpoint": "http://127.0.0.1:8000/v1"},
        "providers": {"local": {"api": "chat", "endpoint": "http://127.0.0.1:8000/v1"}},
    }
    terminal = SimpleNamespace(mode="build", screen=None, active_cancel=None, context_report={})
    runner = SessionCommands(
        Agent(tmp_path),
        config,
        None,
        None,
        Presenter(output=output),
        terminal,
        None,
        switch_model=switch,
    )
    await runner.run("/model 2")
    assert "/model lists the models with their numbers" in output.getvalue() and not switched
    await runner.run("/model")
    shown = output.getvalue()
    assert "Model: local/a · local at 127.0.0.1:8000" in shown
    assert "  1. local/a (8192 tokens, in use)\n  2. local/b\n" in shown
    assert "hosted: could not list models" in shown
    assert "Switch with /model NUMBER or /model NAME." in shown
    await runner.run("/model 2")
    await runner.run("/model local/c")
    assert switched == ["local/b", "local/c"]
    assert "Switched to local/b. The session keeps this model when you resume it." in (
        output.getvalue()
    )
    assert "Model roles from your configuration are off for this session." in output.getvalue()
    assert "Warning:" not in output.getvalue()
    await runner.run("/model lcoal/c")
    assert output.getvalue().endswith(
        "Model roles from your configuration are off for this session.\n"
        "Warning: /model = ... (declared: local)\n"
    )


SANDBOX = {"kind": "os", "backend": "seatbelt", "fs": "workspace_write", "network": True}
HOST = {"kind": "host"}


class SwitchingAgent(Agent):
    """Agent.set_approval's contract, with its policy as the source of truth."""

    def __init__(self, workspace, refusal=None):
        super().__init__(workspace)
        self.policy = SimpleNamespace(approval="remember", enforcement=HOST, strict=False)
        self.refusal = refusal

    async def set_approval(self, approval):
        from gearfifth.policy import approval_mode
        from gearfifth.protocol import GearFifthError

        current = {"approval": self.policy.approval, "enforcement": self.policy.enforcement}
        if approval == approval_mode(current["approval"], current["enforcement"]):
            return {**current, "previous": current, "changed": False}
        if self.refusal and approval == "sandbox":
            raise GearFifthError("isolation_unavailable", self.refusal)
        target = {
            "ask": {"approval": "remember", "enforcement": HOST},
            "auto": {"approval": "auto", "enforcement": HOST},
            "sandbox": {"approval": current["approval"], "enforcement": SANDBOX},
        }[approval]
        self.policy.approval, self.policy.enforcement = target["approval"], target["enforcement"]
        return {**target, "previous": current, "changed": True}

    async def set_strict(self, strict):
        changed = strict != self.policy.strict
        self.policy.strict = strict
        return changed


def switching(tmp_path, refusal=None):
    output = io.StringIO()
    agent = SwitchingAgent(tmp_path, refusal)
    config = {"workspace": str(tmp_path), "mode": "build", "approval": "remember"}
    config["enforcement"] = HOST
    terminal = SimpleNamespace(mode="build", screen=None, active_cancel=None, approval="ask")
    runner = SessionCommands(agent, config, None, None, Presenter(output=output), terminal, None)
    return runner, output, config, terminal


AUTO_LINE = (
    "Auto: runs on this computer without asking, except before what cannot be undone, "
    "changes outside this folder or to protected files, and what reaches other computers. "
    "It also asks about unrecognized commands. Builds and tests can run project code "
    "with your permissions."
)
SANDBOX_LINE = (
    "Sandbox: runs without asking inside the folder's sandbox, with the network on. This "
    "includes deleting files in this folder; protected files and .git stay closed."
)


async def test_ask_auto_and_sandbox_switch_and_explain_themselves_in_one_line(tmp_path):
    runner, output, config, terminal = switching(tmp_path)
    await runner.run("/auto")
    assert output.getvalue() == AUTO_LINE + "\n"
    assert config["approval"] == "auto" and terminal.approval == "auto"
    assert config["enforcement"] == HOST
    await runner.run("/auto")
    await runner.run("/sandbox")
    assert config["enforcement"] == SANDBOX and terminal.approval == "sandbox"
    await runner.run("/sandbox")
    await runner.run("/ask")
    await runner.run("/ask")
    assert output.getvalue().splitlines()[1:] == [
        "Already on Auto.",
        SANDBOX_LINE,
        "Already on Sandbox.",
        "Ask: asks before every change or command. "
        "Commands run on this computer again, without the sandbox.",
        "Already on Ask.",
    ]
    assert config["approval"] == "remember" and terminal.approval == "ask"
    assert config["enforcement"] == HOST


async def test_a_refused_sandbox_mode_says_why_and_stays_where_it_was(tmp_path):
    runner, output, config, terminal = switching(tmp_path, refusal="macOS Seatbelt is unavailable")
    await runner.run("/sandbox")
    await runner.run("/auto")
    await runner.run("/sandbox")
    assert output.getvalue().splitlines() == [
        "Sandbox is not available: macOS Seatbelt is unavailable. Still on Ask.",
        AUTO_LINE,
        "Sandbox is not available: macOS Seatbelt is unavailable. Still on Auto.",
    ]
    assert config["approval"] == "auto" and terminal.approval == "auto"


async def test_strict_says_that_sandbox_mode_asks_nothing(tmp_path):
    runner, output, config, terminal = switching(tmp_path)
    terminal.strict = False
    await runner.run("/sandbox")
    output.seek(0)
    output.truncate()
    await runner.run("/strict")
    assert output.getvalue() == (
        "Strict checks on: what cannot be undone is asked twice. /strict asks once. "
        "Sandbox asks nothing; this applies on Ask and Auto.\n"
    )


async def test_ask_and_auto_take_no_argument_and_ask_names_plan_mode(tmp_path):
    runner, output, config, _ = switching(tmp_path)
    await runner.run("/ask what is in this folder?")
    await runner.run("/auto please")
    assert output.getvalue().splitlines() == [
        "Use /ask with nothing after it; /mode plan selects Plan mode, which only reads",
        "Use /auto with nothing after it",
    ]
    assert config["approval"] == "remember"


async def test_mcp_and_browser_say_what_makes_them_usable_in_sandbox_mode(tmp_path):
    from gearfifth.browser import BrowserTool
    from gearfifth.mcp import McpTool

    runner, output, _, _ = switching(tmp_path)
    mcp = McpTool({"files": {"command": "/bin/cat"}, "web": {"command": "/bin/cat"}}, env={})
    browser = BrowserTool(mcp, {"server": "web"})
    runner.tools = SimpleNamespace(integrations={"mcp": mcp, "browser": browser})
    # Agent.isolation_after_ask: /ask runs commands on this computer.
    runner.agent.isolation_after_ask = lambda: {"kind": "host"}
    # /status's browser part (SessionCommands.setup_status).
    for approval in ("/ask", "/auto"):
        await runner.run(approval)
        output.seek(0)
        output.truncate()
        await runner.run("/mcp")
        runner.setup_status()
        shown = output.getvalue()
        assert "Available in Build mode; each call asks you first, also on Auto." in shown
        assert "off" not in shown
    await runner.run("/sandbox")
    output.seek(0)
    output.truncate()
    await runner.run("/mcp")
    runner.setup_status()
    lines = output.getvalue().splitlines()
    # Sandbox mode asks nothing: only trusted tools run, and the browser stays off.
    assert (
        "Available in Build mode; Sandbox asks nothing, so only tools in trusted_tools "
        "run. Switch to Ask or Auto (Shift-Tab) to be asked about the others."
    ) in lines
    browser = next(i for i, line in enumerate(lines) if line.startswith("browser: web"))
    assert lines[browser + 1] == (
        "The browser is off under Sandbox, because its sandbox cannot limit what an external "
        "server does; switch to Ask or Auto (Shift-Tab, /ask or /auto) to use it."
    )


def test_help_lists_ask_auto_sandbox_and_the_shift_tab_key():
    text = help_text(keys=True, working_hint=False)
    assert "/ask" in text and "/auto" in text and "/sandbox" in text
    assert "Run locally, asking about destructive or unknown actions" in text
    assert "Run without asking, inside the OS sandbox" in text
    assert "Shift-Tab" in text and "Switch between Ask and Auto" in text
    # Ask, Auto and Sandbox are permissions: /help lists them under that name.
    assert "\nPermissions\n  /ask " in text


def test_help_says_what_enter_does_in_the_command_menu_and_keys_fit_80_columns():
    text = help_text(keys=True, working_hint=False)
    keys = text[text.index("Keys") :].splitlines()[1:]
    assert any("Tab completes, Enter runs the highlighted one" in line for line in keys)
    assert not any("Tab or Enter completes" in line for line in keys)
    # The terminal indents /help by two more columns; each key fits on one row.
    assert all(len("  " + line) <= 80 for line in keys)
    # Ctrl-O expands or folds the long output of steps; each step has its own line.
    ctrl_o = next(line for line in keys if line.split()[:1] == ["Ctrl-O"])
    assert ctrl_o.split(None, 1)[1] == "Expand or fold all step output (Control + letter O)"


def test_help_is_one_two_column_panel_commands_and_keys_alike():
    text = help_text(keys=True, working_hint=False)
    rows = [line for line in text.splitlines() if line.startswith("  ") and line[2:3] != " "]
    # Each description starts in the same column, after at least two spaces.
    starts = {len(re.match(r"  \S.*?  +", line)[0]) for line in rows if "  " in line[2:]}
    assert len(starts) == 1, starts
    assert any(line.startswith("  /status ") for line in rows)
    assert any(line.startswith("  Ctrl-J or Alt-Enter ") for line in rows)


# The commands that went, and where their jobs are now.
MOVED = [
    ("/rewind", "/rewind is now part of /undo: /undo list, then a number and 'conversation'."),
    ("/normal", "/normal is now part of /strict: /strict turns strict checks on or off."),
    ("/lsp", "/lsp is now part of /status: it lists the language servers."),
    ("/hooks", "/hooks is now part of /status: it lists the hooks."),
    (
        "/browser",
        "/browser is now part of /status: it shows the browser; /artifacts lists its saved "
        "evidence.",
    ),
    ("/skills", "/skills is now part of /status: it lists the skills."),
    (
        "/context",
        "/context is now part of /status: it shows the context estimate; /details context "
        "shows what fills it.",
    ),
    ("/logs", "/logs is now part of /details: /details logs lists saved command output."),
    ("/artifact", "/artifact is now part of /artifacts: /artifacts PATH previews a file."),
    ("/report", "/report is now /details: it shows what the last task did."),
    ("/changes", "/changes is now /details changes."),
]


@pytest.mark.parametrize("typed,line", MOVED, ids=[typed for typed, _ in MOVED])
async def test_a_removed_command_says_in_one_line_where_its_job_went(tmp_path, typed, line):
    runner, output, agent = commands(tmp_path)
    await runner.run(typed)
    await runner.run(typed + " anything 2")
    assert output.getvalue().splitlines() == [line, line]
    assert typed not in COMMANDS
    shown = help_text(keys=True, working_hint=False)
    assert not re.search(rf"^\s*{re.escape(typed)}(\s|$)", shown, re.M), typed


def test_help_lists_the_commands_in_their_groups():
    text = help_text(keys=False, working_hint=False)
    groups, current = {}, None
    for line in text.splitlines():
        if not line.startswith(" "):
            current = groups.setdefault(line, [])
        elif line.split()[0].startswith("/"):
            current.append(line.split()[0])
    assert groups == {
        "Session": ["/help", "/status", "/mode", "/plan", "/docs", "/model", "/connect", "/resume", "/checkpoint", "/timelines", "/quit"],
        "Permissions": ["/ask", "/auto", "/sandbox", "/strict"],
        "Review": ["/review", "/details"],
        "Files and output": ["/artifacts", "/jobs", "/memory"],
        "Integrations": ["/mcp", "/team", "/to", "/agents", "/plugins"],
        "Recovery": ["/compact", "/undo"],
    }  # fmt: skip


PLAN_TEXT = (
    "/plan switches to Plan mode and takes no arguments. Follow the task plan in the "
    "conversation or open its checklist in Activity."
)


async def test_plan_switches_to_plan_mode_and_takes_nothing_after_it(tmp_path):
    runner, output, agent = commands(tmp_path)
    await runner.run("/plan the next steps")
    assert agent.mode == "build"
    await runner.run("/plan")
    assert agent.mode == runner.terminal.mode == runner.config["mode"] == "plan"
    assert output.getvalue().splitlines() == [PLAN_TEXT, "Switched to plan mode (Explore & plan)."]


class Logs:
    def __init__(self):
        self.calls = []

    def list(self):
        self.calls.append(("list",))
        return "cmd-1 · 12 bytes"

    def read(self, identifier, stream, offset):
        self.calls.append(("read", identifier, stream, offset))
        return "output"

    def forget(self, identifier):
        self.calls.append(("forget", identifier))


async def test_details_logs_lists_pages_and_forgets_saved_command_output(tmp_path):
    runner, output, _ = commands(tmp_path)
    logs = Logs()
    runner.tools = SimpleNamespace(logs=logs)
    for typed in (
        "/details logs",
        "/details logs cmd-1",
        "/details logs cmd-1 stderr 8192",
        "/details logs forget cmd-1",
        "/details logs cmd-1 stderr many",
    ):
        await runner.run(typed)
    assert logs.calls == [
        ("list",),
        ("read", "cmd-1", "stdout", 0),
        ("read", "cmd-1", "stderr", 8192),
        ("forget", "cmd-1"),
    ]
    assert output.getvalue().splitlines() == [
        "cmd-1 · 12 bytes",
        "output",
        "output",
        "Forgot log cmd-1",
        "Use /details logs ID [stdout|stderr [BYTE_OFFSET]]",
    ]


async def test_details_context_shows_what_fills_the_context_without_a_model_request(tmp_path):
    runner, output, _ = commands(tmp_path)
    runner.session = SimpleNamespace(id="s1", events=[])
    await runner.run("/details context")
    lines = output.getvalue().splitlines()
    assert lines[:3] == [
        "Context · local inspection; no model request",
        "Each request sends the model its instructions, the tools and the conversation so "
        "far; this counts them in tokens, as the status line does.",
        "estimated 12,000 tokens at 4 bytes per token; parts are estimates",
    ]


class Lsp:
    def status(self):
        return [
            {"name": "pyright", "languages": ["python"], "available": True, "running": False},
            {"name": "gopls", "languages": ["go"], "available": False, "running": False},
        ]


class Hooks:
    def status(self):
        return [{"name": "lint", "event": "after_tool", "tools": ["edit"], "required": True}]


class Browser:
    def status(self):
        return {"server": "web", "connected": False, "artifacts": None, "requires": "x"}


def status_runner(tmp_path, *, integrations=None, hooks=None, skills=(), sandbox=False):
    from gearfifth.config import default_config

    output = io.StringIO()
    agent = Agent(tmp_path)
    agent.hooks = hooks
    agent.available_skills = lambda: [{"name": name, "description": "d"} for name in skills]
    agent.window_status = lambda: None
    enforcement = (
        {"kind": "os", "backend": "seatbelt", "fs": "workspace_write", "network": False}
        if sandbox
        else {"kind": "host"}
    )
    agent.policy = SimpleNamespace(enforcement=enforcement)
    agent.isolation_after_ask = lambda: enforcement
    config = default_config()
    config.update(workspace=str(tmp_path), home=str(tmp_path), enforcement=enforcement)
    config["model"] = {"provider": "openai-compatible", "model": "m"}
    terminal = SimpleNamespace(mode="build", screen=None, active_cancel=None)
    runner = SessionCommands(
        agent,
        config,
        SimpleNamespace(integrations=integrations or {}),
        SimpleNamespace(id="s1", events=[]),
        Presenter(output=output),
        terminal,
        None,
    )
    return runner, output


async def test_status_preserves_task_usage_outside_the_panel(tmp_path):
    runner, output = status_runner(tmp_path)
    runner.session_usage.record(
        {"model_calls": 2, "usage": {"input_tokens": 1200, "output_tokens": 50}}
    )
    await runner.run("/status")
    assert output.getvalue().splitlines()[-1] == (
        "Since opening this session · Tasks 1 · Model calls 2 · Tokens in 1,200 · Tokens out 50"
    )
    runner.session_usage.record({"model_calls": 1, "usage": {"output_tokens": 8}})
    await runner.run("/status")
    assert (
        output.getvalue()
        .splitlines()[-1]
        .endswith("Tasks 2 · Model calls 3 · Tokens in 1,200 · Tokens out 58 (partial counts)")
    )
    other, fresh = status_runner(tmp_path)
    await other.run("/status")
    assert "Since opening this session" not in fresh.getvalue()


async def test_status_shows_available_tools_and_instruction_paths(tmp_path):
    runner, output = status_runner(tmp_path)
    runner.agent.tool_specs = lambda: [{"name": "read"}, {"name": "edit"}]
    runner.agent.instruction_sources = [{"path": str(tmp_path / "AGENTS.md")}]
    await runner.run("/status")
    assert "Tools · read, edit" in output.getvalue()
    assert f"Instructions · {tmp_path / 'AGENTS.md'}" in output.getvalue()


async def test_status_names_language_servers_hooks_browser_skills_and_the_context(tmp_path):
    runner, output = status_runner(
        tmp_path,
        integrations={"lsp": Lsp(), "browser": Browser()},
        hooks=Hooks(),
        skills=["release-notes", "triage"],
    )
    await runner.run("/status")
    lines = output.getvalue().splitlines()
    assert lines[-5:] == [
        "language servers: pyright (python); gopls (go, not found)",
        "hooks: lint (after_tool on edit, required)",
        "browser: web · connects when first used · needs Build mode and your yes for each action",
        "skills: release-notes, triage",
        "context: about 12,000 tokens by local estimate (instructions, tools and the "
        "conversation so far) · /details context shows what fills it",
    ]


async def test_status_leaves_out_what_is_not_set_up_and_says_why_the_browser_is_off(tmp_path):
    runner, output = status_runner(tmp_path)
    await runner.run("/status")
    lines = output.getvalue().splitlines()
    assert not [
        line
        for line in lines
        if line.startswith(("language servers", "hooks", "browser", "skills"))
    ]
    assert lines[-1].startswith("context: about ")
    runner, output = status_runner(tmp_path, integrations={"browser": Browser()}, sandbox=True)
    await runner.run("/status")
    lines = output.getvalue().splitlines()
    browser = next(i for i, line in enumerate(lines) if line.startswith("browser: web"))
    assert lines[browser + 1].startswith("The browser is off while commands run in the OS sandbox")


async def test_status_explains_the_status_lines_token_count_in_one_sentence(tmp_path):
    runner, output = status_runner(tmp_path)
    runner.agent.context = lambda: {
        "context_tokens": 3400,
        "context_window": 1_000_000,
        "system_bytes": 4000,
        "conversation_bytes": 40000,
        "tools_bytes": 4000,
    }
    await runner.run("/status")
    assert output.getvalue().splitlines()[-1] == (
        "context: about 12,000 tokens by local estimate (instructions, tools and the "
        "conversation so far); the status line shows the last reply's count, 3.4k of 1M "
        "tokens · /details context shows what fills it"
    )


def task_events(first_seq, prompt, steps):
    """A task as the session records it: the request, then each step's start and end."""
    events = [{"seq": first_seq, "kind": {"type": "user_message", "text": prompt}}]
    for index in range(steps):
        identifier, seq = f"{first_seq}-{index}", first_seq + 1 + 2 * index
        events += [
            {
                "seq": seq,
                "kind": {
                    "type": "tool_started",
                    "call_id": identifier,
                    "summary": f"Run: echo {index}\nmore lines",
                },
            },
            {
                "seq": seq + 1,
                "kind": {
                    "type": "tool_finished",
                    "result": {
                        "call_id": identifier,
                        "status": "success",
                        "output": f"{index}\nexit 0",
                        "exit_code": 0,
                    },
                },
            },
        ]
    return events


async def test_details_lists_the_newest_steps_and_says_where_the_others_are(tmp_path):
    runner, output, agent = commands(tmp_path)
    agent.report = lambda: {"stop": "completed", "changed_files": [], "commands": []}
    earlier = task_events(1, "First", 2)
    last = task_events(10, "Second", 25)
    last[-2]["kind"]["summary"] = "Run: " + "x" * 200  # a long step is cut short
    runner.session = SimpleNamespace(events=earlier + last)
    await runner.run("/details")
    lines = output.getvalue().splitlines()
    steps = lines[lines.index("Steps · /details N shows one in full") + 1 :]
    # The newest 20 steps of the last task, one short line each, then where the rest are.
    assert steps[0] == "  22  Run: echo 5 · exit 0" and steps[18] == "  58  Run: echo 23 · exit 0"
    assert steps[19] == "  60  Run: " + "x" * 66 + "… · exit 0"
    assert steps[20:] == [
        "Earlier steps of this task: /details before 22",
        "Steps of earlier tasks: /details before 10",
    ]


def saved_sessions(tmp_path):
    """Four sessions of one folder: one to open, one open in another process, one
    damaged and the one open here."""
    from test_cli_recovery import _release_log

    home, project = tmp_path / "home", tmp_path / "project"
    (home / ".gearfifth").mkdir(parents=True)
    project.mkdir()
    (home / ".gearfifth/config.toml").write_text('endpoint="http://127.0.0.1:9/v1"\n')
    stamp = 1_793_000_000_000
    logs = {
        name: _release_log(home, project, f"2026110{day}T100000Z-{name * 8}", stamp, task)
        for day, name, task in [
            (1, "a", "Fix the parser. Then the tests"),
            (2, "b", "Task open elsewhere"),
            (3, "c", "Damaged task"),
            (4, "d", "Task open here"),
        ]
    }
    lines = logs["c"].read_text().splitlines(True)
    logs["c"].write_text("".join([lines[0], "not json\n", *lines[2:]]))  # a damaged line
    return home / ".gearfifth/sessions", project.resolve(), logs


def test_the_session_list_shows_titles_and_why_some_cannot_be_opened(tmp_path):
    import fcntl
    import os

    from gearfifth.commands import session_picker

    directory, project, logs = saved_sessions(tmp_path)
    holder = os.open(logs["b"], os.O_RDONLY)
    fcntl.flock(holder, fcntl.LOCK_EX)
    try:
        picker = session_picker(directory, project, current=logs["d"].stem)
    finally:
        os.close(holder)
    assert [(c.value, c.label) for c in picker.choices] == [(logs["a"].stem, "Fix the parser")]
    assert picker.choices[0].details[-1]  # when it was last used
    ((heading, lines),) = picker.sections
    assert heading == "Cannot be opened here"
    assert lines[0].startswith("Task open elsewhere · ") and lines[0].endswith(
        " · open in another Gear Fifth process"
    )
    assert lines[1].startswith(f"{logs['c'].stem} · damaged: ")
    assert "Task open here" not in " ".join(lines)
    assert picker.numbered  # the key rule of /model: a digit chooses


def test_resume_outside_the_terminal_says_where_sessions_are_switched(tmp_path):
    runner, output, _ = commands(tmp_path)
    assert await_run(runner, "/resume")
    assert output.getvalue() == (
        "/resume works in the terminal; here, open another session from the list of sessions.\n"
    )


def await_run(runner, text):
    import asyncio

    return asyncio.run(runner.run(text))


CHANGES = {
    "files": [
        {
            "path": "calc.py",
            "state": "changed",
            "before": "a" * 64,
            "current": "b" * 64,
            "diff": "--- before/calc.py\n+++ current/calc.py\n@@ -1,2 +1,3 @@\n import math\n"
            "-x = 1\n+x = 2\n+y = 3\n",
            "truncated": False,
        },
        {
            "path": "notes.md",
            "state": "changed",
            "before": None,
            "current": "c" * 64,
            "diff": "--- /dev/null\n+++ current/notes.md\n@@ -0,0 +1 @@\n+hello\n",
            "truncated": False,
        },
        {
            "path": "old.txt",
            "state": "changed",
            "before": "d" * 64,
            "current": None,
            "diff": "--- before/old.txt\n+++ /dev/null\n@@ -1 +0,0 @@\n-gone\n",
            "truncated": False,
        },
        {
            "path": "big.csv",
            "state": "changed",
            "diff": "",
            "truncated": True,
            "message": "File has too many lines for a diff preview.",
        },
        {
            "path": "secret.env",
            "state": "unavailable",
            "diff": "",
            "truncated": False,
            "message": "Reading secret.env is not allowed",
        },
    ],
    "total_files": 5,
    "commands": 2,
    "truncated": True,
    "notice": "Latest recorded Gear Fifth checkpoint per path compared with current files.",
}
CHANGES_TEXT = [
    "5 files edited +3 −2",
    "",
    "calc.py  +2 −1",
    " 1  1   import math",
    " 2    - x = 1",
    "    2 + x = 2",
    "    3 + y = 3",
    "",
    "notes.md  New · +1 −0",
    "    1 + hello",
    "",
    "old.txt  Deleted · +0 −1",
    " 1    - gone",
    "",
    "big.csv  too large to show here: File has too many lines for a diff preview.",
    "",
    "secret.env  could not be read: Reading secret.env is not allowed",
    "",
    "2 commands ran too; what they changed is not listed here.",
]


async def test_details_changes_fit_the_conversation_beside_the_activity_panel(
    tmp_path, monkeypatch
):
    """Drawn in the conversation: its width, not the terminal's (terminal_style
    .conversation_columns), so the screen never wraps the rows a second time."""
    from gearfifth.terminal_style import set_conversation_columns

    class Tty(io.StringIO):
        def isatty(self):
            return True

    async def inspect(view, **_options):
        return {"data": CHANGES}

    monkeypatch.setenv("TERM", "xterm-256color")
    for name in ("NO_COLOR", "COLORFGBG", "COLORTERM"):
        monkeypatch.delenv(name, raising=False)
    output = Tty()
    terminal = SimpleNamespace(mode="build", screen=None, active_cancel=None)
    runner = SessionCommands(
        Agent(tmp_path),
        {"workspace": str(tmp_path), "mode": "build"},
        None,
        None,
        Presenter(output=output),
        terminal,
        None,
        inspect_view=inspect,
    )
    set_conversation_columns(lambda: 40)
    try:
        await runner.run("/details changes")
    finally:
        set_conversation_columns(None)
    plain = re.sub(r"\x1b\[[0-9;]*m", "", output.getvalue()).splitlines()
    # The rows drawn ahead (each file's header and its diff); a sentence, such as why a
    # file is not shown, is wrapped where it is drawn, as any note is.
    drawn = [line for line in plain if re.match(r"  (▎|  ? ?[0-9]| calc\.py)", line)]
    assert len(drawn) > 6 and max(get_cwidth(line) for line in drawn) <= 40, drawn


@pytest.mark.parametrize("color", [False, True])
async def test_details_changes_lists_each_file_with_its_numbered_diff(tmp_path, color, monkeypatch):
    class Tty(io.StringIO):
        def isatty(self):
            return color

    async def inspect(view, **_options):
        assert view == "changes"
        return {"data": CHANGES}

    monkeypatch.setenv("TERM", "xterm-256color")
    for name in ("NO_COLOR", "COLORFGBG", "COLORTERM"):
        monkeypatch.delenv(name, raising=False)
    output = Tty()
    agent = Agent(tmp_path)
    terminal = SimpleNamespace(mode="build", screen=None, active_cancel=None)
    runner = SessionCommands(
        agent,
        {"workspace": str(tmp_path), "mode": "build"},
        None,
        None,
        Presenter(output=output),
        terminal,
        None,
        inspect_view=inspect,
    )
    await runner.run("/details changes")
    shown = output.getvalue()
    plain = [line.rstrip() for line in re.sub(r"\x1b\[[0-9;]*m", "", shown).splitlines()]
    assert ("\x1b[" in shown) is color and "a" * 64 not in shown and "{" not in shown
    if not color:
        assert plain == CHANGES_TEXT
        return
    from gearfifth.terminal_diff import BANDS, DARK

    # In a terminal, at the conversation's margin: each file's header row and its rows
    # as the steps and the approval box draw them, with the edge and the bands.
    assert plain[0] == "  5 files edited +3 −2"
    heads = [line.strip() for line in plain if line.strip().startswith("calc.py")]
    assert heads and heads[0].endswith("+2 −1")
    assert "  ▎ 2    − x = 1" in plain and "  ▎    2 + x = 2" in plain
    assert "  ▎    1 + hello" in plain and "  big.csv  too large to show here" in "\n".join(plain)
    lines = dict(zip(plain, shown.splitlines(), strict=True))
    assert f"48;5;{BANDS[DARK['removed-bg']]}" in lines["  ▎ 2    − x = 1"]
    assert f"48;5;{BANDS[DARK['added-bg']]}" in lines["  ▎    2 + x = 2"]
