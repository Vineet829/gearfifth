"""/mcp in the full-screen terminal: every server state, and each thing it can do.

The list is driven by steps on its pickers, as the model list's tests drive theirs
(test_model_picker); test_mcp_project_screens drives the same view with real keys.
Servers are imitations that log each start and call (test_mcp_policy), so a test
can prove what started and what did not.
"""

import asyncio
import inspect
import io
import json
import sys

import pytest
from test_mcp_policy import RECORDING_SERVER, User, logged, mcp_call

from gearfifth.commands import SessionCommands
from gearfifth.config import load_config
from gearfifth.mcp_sources import ProjectAnswers
from gearfifth.presentation import Presenter
from gearfifth.providers.scripted import ScriptedProvider, text_reply
from gearfifth.runtime import RuntimeFactories, open_runtime
from gearfifth.terminal_mcp import ADD


class StepTerminal:
    """The full-screen terminal's choose(): each list or field opened takes the next
    steps, functions of it; the lists and fields are kept as they were at the end."""

    def __init__(self, *rounds, size=(120, 40)):
        self.screen, self.mode = object(), "build"
        self.rounds, self.opened = list(rounds), []
        # The screen draws each list or field as it opens, at this size (columns, rows).
        self.size = size

    async def choose(self, picker):
        closed = asyncio.get_running_loop().create_future()
        picker.on_close = lambda value: None if closed.done() else closed.set_result(value)
        self.opened.append(picker)
        if self.size is not None:
            picker.render(*self.size)
        for step in self.rounds.pop(0) if self.rounds else [lambda p: p.cancel()]:
            outcome = step(picker)
            if inspect.isawaitable(outcome):
                await outcome
            if closed.done():
                break
        return await asyncio.wait_for(closed, 10)


def pick(name):
    """Narrow the list to ``name`` and choose it, as typing part of a name and Enter do."""

    def step(picker):
        picker.type(name)
        picker.choose()

    return step


def key(letter):
    return lambda picker: picker.key(letter)


def answer(text):
    def step(field):
        field.type(text)
        field.submit()

    return step


def rows(picker):
    return {item.value: item for kind, item in picker.rows if kind == "choice"}


def lines(picker, width=120, height=40):
    return ["".join(part[1] for part in line).rstrip() for line in picker.render(width, height)[0]]


@pytest.fixture
def lab(tmp_path):
    home, project, outside = tmp_path / "home", tmp_path / "project", tmp_path / "outside"
    for folder in (home, project, outside):
        folder.mkdir()
    (home / ".gearfifth").mkdir(mode=0o700)
    logs = {}
    servers = ""
    for name in ("alpha", "fresh", "quiet"):
        script = outside / f"{name}.py"
        script.write_text(RECORDING_SERVER)
        logs[name] = outside / f"{name}.log"
        servers += (
            f"[mcp_servers.{name}]\ncommand = {json.dumps(sys.executable)}\n"
            f"args = {json.dumps([str(script), str(logs[name])])}\n"
        )
    servers += '[mcp_servers.broken]\ncommand = "/nonexistent/mcp-server"\n'
    servers += '[mcp_servers.keyed]\ncommand = "/bin/cat"\nenv = ["VIEW_TEST_UNSET"]\n'
    (home / ".gearfifth/config.toml").write_text(servers)
    script = outside / "tracker.py"
    script.write_text(RECORDING_SERVER)
    logs["tracker"] = outside / "tracker.log"
    (project / ".mcp.json").write_text(
        json.dumps(
            {
                "mcpServers": {
                    "tracker": {
                        "command": sys.executable,
                        "args": [str(script), str(logs["tracker"])],
                        "env": {"TRACKER_MODE": "fast"},
                    },
                    "tokened": {"command": "server", "alwaysAllow": ["write"]},
                    "later": {"command": "${VIEW_TEST_LATER}/server"},
                    "declined": {"command": "/bin/cat"},
                }
            }
        )
    )
    return home, project.resolve(), logs


async def session(lab, terminal, replies=(), user=None):
    home, project, _ = lab
    config = load_config(project, home=home)
    provider = ScriptedProvider(list(replies))
    runtime = await open_runtime(
        config,
        project,
        home=home,
        factories=RuntimeFactories(provider=lambda *_a, **_k: provider),
        approver=user,
    )
    output = io.StringIO()
    commands = SessionCommands(
        runtime.agent,
        runtime.config,
        runtime.tools,
        runtime.session,
        Presenter(output=output),
        terminal,
        None,
    )
    return runtime, commands, output


async def test_every_state_is_shown_where_each_server_is_declared(lab, monkeypatch):
    home, project, logs = lab
    monkeypatch.delenv("VIEW_TEST_UNSET", raising=False)
    monkeypatch.delenv("VIEW_TEST_LATER", raising=False)
    terminal = StepTerminal(
        [pick("alpha")],
        [key("c")],
        [pick("quiet")],
        [key("o")],
        [pick("declined")],
        [key("n")],
        [lambda p: p.cancel()],
    )
    replies = [mcp_call("m1", server="broken"), text_reply("It did not start")]
    runtime, commands, output = await session(lab, terminal, replies, User("y"))
    try:
        await runtime.send("Use the broken server")
        for _ in range(4):
            await commands.run("/mcp")
        listing = terminal.opened[-1]
        states = {
            name: row.label[len(name) :].strip()
            for name, row in rows(listing).items()
            if name != ADD
        }
        # The model's use of broken failed; the journal says so (SessionServers.read_journal).
        assert states.pop("broken").startswith("failed: could not start: /nonexistent/mcp-server")
        assert states == {
            "alpha": "connected · 2 tools",
            "declined": "off in this project (you said no)",
            "fresh": "not started yet",
            "keyed": "needs VIEW_TEST_UNSET set before Gear Fifth starts",
            "later": "needs VIEW_TEST_LATER set before Gear Fifth starts",
            "quiet": "off for this session",
            "tokened": "refused: it sets alwaysAllow; a project file cannot let tools run "
            "without a question",
            "tracker": "waiting for your yes",
        }
        shown = "\n".join(lines(listing))
        assert "Your configuration · ~/.gearfifth/config.toml" in shown
        assert "This project" in shown and "Add a server…" in shown
        assert logged(logs["alpha"]) == ["started"]
        for name in ("fresh", "quiet", "tracker"):
            assert logged(logs[name]) == [], name
        said = output.getvalue()
        assert "alpha: connected · 2 tools." in said
        assert "quiet is off for this session; the model is not offered it." in said
        # A server turned off is not offered; the others are.
        names = runtime.tools.integrations["mcp"].server_names()
        assert {"alpha", "fresh", "broken", "keyed"} <= names
        assert not {"quiet", "tracker", "declined", "tokened", "later"} & names
    finally:
        await runtime.close()


async def test_the_project_question_shows_what_starts_and_y_allows_it(lab):
    home, project, logs = lab
    terminal = StepTerminal(
        [pick("tracker")], [key("y")], [pick("tracker")], [lambda p: p.cancel()]
    )
    runtime, commands, output = await session(lab, terminal)
    try:
        await commands.run("/mcp")
        question = terminal.opened[1]
        assert question.title == "Allow tracker from .mcp.json?"
        shown = lines(question, width=600)
        script, log = str(logs["tracker"].with_suffix(".py")), str(logs["tracker"])
        # The program as the start finds it (a link is said to be one), then as written.
        from gearfifth.mcp import program_line

        assert f"  Starts: {program_line(sys.executable)} {script} {log}" in shown
        assert f"  As .mcp.json writes it: {sys.executable} {script} {log}" in shown
        # The project's own value is shown in full before the yes.
        assert "  Sets for it: TRACKER_MODE=fast" in shown
        assert any(
            "a changed declaration, or another program found for it, asks again" in line
            for line in shown
        )
        assert "  ❯ n  No, keep it off" in shown and "    y  Yes, allow it in this project" in shown
        assert output.getvalue().startswith("tracker is allowed in this project;")
        assert logged(logs["tracker"]) == []
        assert ProjectAnswers(home, project).load()["tracker"]["answer"] == "yes"
        # Allowed, it is an ordinary server: the next /mcp offers to connect it.
        await commands.run("/mcp")
        menu = terminal.opened[3]
        assert list(rows(menu)) == ["connect", "prompts", "off", "no"]
        assert "tracker" in runtime.tools.integrations["mcp"].server_names()
    finally:
        await runtime.close()


async def test_closing_the_question_keeps_the_server_waiting(lab):
    home, project, logs = lab
    terminal = StepTerminal([pick("tracker")], [lambda p: p.cancel()])
    runtime, commands, output = await session(lab, terminal)
    try:
        await commands.run("/mcp")
        assert output.getvalue() == "tracker still waits for your yes.\n"
        assert ProjectAnswers(home, project).load() == {}
    finally:
        await runtime.close()


async def test_add_asks_what_gearfifth_mcp_add_asks_and_works_at_once(lab, tmp_path):
    home, project, _ = lab
    script = tmp_path / "added.py"
    script.write_text(RECORDING_SERVER)
    log = tmp_path / "added.log"
    terminal = StepTerminal(
        [pick("Add a server")],
        [answer("alpha"), lambda f: f.clear(), answer("added")],
        [key("p")],
        [answer(f"{sys.executable} {script} {log}")],
        [answer("")],
    )
    replies = [mcp_call("a1", server="added"), text_reply("Done")]
    user = User("y")
    runtime, commands, output = await session(lab, terminal, replies, user)
    try:
        await commands.run("/mcp")
        name_field = terminal.opened[1]
        assert name_field.closed
        said = output.getvalue()
        assert said.startswith("Added MCP server added to ~/.gearfifth/config.toml.")
        assert said.rstrip().endswith(
            "It is ready in this session; it starts when first used, and each call asks you first."
        )
        text = (home / ".gearfifth/config.toml").read_text()
        assert "[mcp_servers.added]" in text and str(script) in text
        await runtime.send("Use the added server")
        assert len(user.asked) == 1 and logged(log) == ["started", "called search"]
    finally:
        await runtime.close()


async def test_a_name_in_use_is_refused_in_the_field(lab):
    terminal = StepTerminal([pick("Add a server")], [answer("alpha"), lambda f: f.cancel()])
    runtime, commands, output = await session(lab, terminal)
    try:
        await commands.run("/mcp")
        assert terminal.opened[1].status == [("warning", "A server named alpha is already set up.")]
        assert output.getvalue() == ""
    finally:
        await runtime.close()


async def test_outside_the_full_screen_terminal_mcp_prints_the_same_states(lab, monkeypatch):
    monkeypatch.delenv("VIEW_TEST_UNSET", raising=False)
    monkeypatch.delenv("VIEW_TEST_LATER", raising=False)

    class Plain:
        screen, mode = None, "build"

    runtime, commands, output = await session(lab, Plain())
    try:
        await commands.run("/mcp")
        shown = output.getvalue().splitlines()
        assert shown[0] == (
            f"alpha: {sys.executable} {lab[2]['alpha'].with_suffix('.py')} {lab[2]['alpha']} "
            "· ~/.gearfifth/config.toml · not started yet"
        )
        assert "tracker: " in output.getvalue()
        assert any(
            line.startswith("tracker: ")
            and line.endswith(" · .mcp.json in this project · waiting for your yes")
            for line in shown
        )
        assert shown[-3:] == [
            "Available in Build mode; each call asks you first, also on Auto.",
            "/mcp in the full-screen terminal shows a project's server and asks.",
            "Add another in a terminal with gearfifth mcp add; see gearfifth help mcp.",
        ]
    finally:
        await runtime.close()


async def test_status_counts_the_usable_servers_and_the_ones_that_wait(lab):
    class Plain:
        screen, mode = None, "build"

    runtime, commands, output = await session(lab, Plain())
    try:
        await commands.run("/status")
        assert (
            "MCP servers: 5 usable; 2 of this project's wait for your yes · /mcp shows them"
        ) in output.getvalue().splitlines()
    finally:
        await runtime.close()
