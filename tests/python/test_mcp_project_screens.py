"""/mcp and the MCP questions on a real terminal: real keys, rendered screens.

The terminal runs in a pty with a scripted model, a temporary home and project, and
imitation servers that log each start and call (test_mcp_policy). Each screen is the
rows prompt_toolkit rendered. With GEARFIFTH_MCP_SCREENS set to a folder, the screens
are saved there as text, for review.
"""

import json
import os
import time
from pathlib import Path

import pytest
from test_core import project_python
from test_mcp_policy import RECORDING_SERVER, logged
from test_terminal_interactive import PtyClient


@pytest.fixture(autouse=True)
def python3_on_path(tmp_path, monkeypatch):
    """The imitation servers start as python3: one on PATH runs this suite's Python."""
    project_python(tmp_path, monkeypatch)


DRIVER = r"""
import json
import os
import sys
from pathlib import Path

setup = json.loads(SETUP)
config = Path(os.environ["HOME"]) / ".gearfifth" / "config.toml"
config.parent.mkdir(exist_ok=True)
config.write_text(setup["config"])
Path(".mcp.json").write_text(setup["mcp_json"])
# The imitation servers live in the project, so that the screens show short commands.
Path("tools").mkdir()
Path("logs").mkdir()
for name in ("alpha", "fresh", "quiet", "tracker"):
    Path("tools", name + ".py").write_text(setup["server"])

import gearfifth.cli as cli
from gearfifth.providers.scripted import ScriptedProvider, text_reply, tool_reply

replies = [tool_reply(*reply) if isinstance(reply, list) else text_reply(reply)
           for reply in setup["replies"]]
cli.create_provider = lambda *a, **kw: ScriptedProvider(replies)
sys.argv = ["gearfifth", "--mode", "build", "--model", "fixture"] + json.loads(
    os.environ.get("TEST_GEARFIFTH_ARGS", "[]")
)
cli.main()
"""


def lab(tmp_path, replies=()):
    """The user's servers and the project's, as test_mcp_project_view declares them.

    Commands are relative to the project, where servers start; each logs to logs/.
    """
    logs = {
        name: tmp_path / "project/logs" / f"{name}.log"
        for name in ("alpha", "fresh", "quiet", "tracker")
    }
    config = ""
    for name in ("alpha", "fresh", "quiet"):
        config += (
            f'[mcp_servers.{name}]\ncommand = "python3"\n'
            f'args = ["tools/{name}.py", "logs/{name}.log"]\n'
        )
    config += '[mcp_servers.broken]\ncommand = "/nonexistent/mcp-server"\n'
    config += '[mcp_servers.keyed]\ncommand = "/bin/cat"\nenv = ["SCREEN_TEST_UNSET"]\n'
    mcp_json = {
        "mcpServers": {
            "tracker": {
                "command": "python3",
                "args": ["tools/tracker.py", "logs/tracker.log"],
                "env": {"TRACKER_MODE": "fast"},
            },
            "tokened": {"command": "server", "alwaysAllow": ["write"]},
            "declined": {"command": "/bin/cat"},
        }
    }
    setup = {
        "config": config,
        "mcp_json": json.dumps(mcp_json),
        "replies": list(replies),
        "server": RECORDING_SERVER,
    }
    return DRIVER.replace("SETUP", repr(json.dumps(setup))), logs


def save(client, name):
    """The screen as plain text, kept when GEARFIFTH_MCP_SCREENS names a folder."""
    rows = [row.rstrip() for row in client.screen()]
    folder = os.environ.get("GEARFIFTH_MCP_SCREENS")
    if folder:
        Path(folder).mkdir(parents=True, exist_ok=True)
        (Path(folder) / f"{name}.txt").write_text("\n".join(rows) + "\n")
    return "\n".join(rows)


# Texts that only the open list, or a server's menu, shows.
LIST = "type part of a name"
MENU = "a key, or Enter"


def shown(client):
    return "\n".join(client.screen())


def wait_for(client, *texts):
    client.until_condition(lambda: all(text in shown(client) for text in texts))


def test_the_mcp_list_shows_every_state_and_acts_with_single_keys(tmp_path):
    driver, logs = lab(tmp_path)
    client = PtyClient(tmp_path, driver=driver)
    client.resize(80, 36)
    try:
        wait_for(client, "Tab mode", "stay off until you allow them")
        save(client, "01-session-start-notice")
        client.send("/mcp\r")
        wait_for(client, LIST, "Add a server…")
        save(client, "02-list-first")
        client.send("alpha\r")
        wait_for(client, MENU, "Not started yet.", "Connect now")
        save(client, "03-server-menu")
        client.send("c")
        wait_for(client, "alpha: connected · 2 tools.")
        client.send("/mcp\r")
        wait_for(client, LIST)
        client.send("broken\r")
        wait_for(client, MENU, "Connect now")
        client.send("c")
        wait_for(client, "broken: failed: could not start")
        client.send("/mcp\r")
        wait_for(client, LIST)
        client.send("quiet\r")
        wait_for(client, MENU, "Turn it off for this session")
        client.send("o")
        wait_for(client, "quiet is off for this session")
        client.send("/mcp\r")
        wait_for(client, LIST)
        client.send("declined\r")
        wait_for(client, "Allow declined from .mcp.json?")
        client.send("n")
        wait_for(client, "declined stays off in this project")
        client.send("/mcp\r")
        wait_for(client, LIST, "off in this project")
        screen = save(client, "04-list-every-state")
        for state in (
            "connected · 2 tools",
            "failed: could not start",
            "not started yet",
            "off for this session",
            "off in this project",
            "needs SCREEN_TEST_UNSET set",
            "waiting for your yes",
            "refused: it sets alwaysAllow",
        ):
            assert state in screen.replace("\n", " ") or state[:30] in screen, state
        client.send("tracker\r")
        wait_for(client, "Allow tracker from .mcp.json?", "y  Yes, allow it in this project")
        save(client, "05-project-question")
        # The project's own value, in full, before the yes.
        assert "Sets for it: TRACKER_MODE=fast" in shown(client)
        assert logged(logs["tracker"]) == []
        client.send("y")
        wait_for(client, "tracker is allowed in this project")
        client.send("/mcp\r")
        wait_for(client, LIST)
        client.send("Add\r")
        wait_for(client, "Add an MCP server", "Name:")
        save(client, "06-add-name")
        client.send("\x1b")
        wait_for(client, "Tab mode")
        assert logged(logs["fresh"]) == [] and logged(logs["quiet"]) == []
        assert logged(logs["alpha"]) == ["started"]
        assert logged(logs["tracker"]) == []
        client.send("/quit\r")
        client.until("Saved.")
        assert client.wait() == 0
    finally:
        client.close()


def test_on_auto_an_mcp_call_is_a_question_with_single_key_answers(tmp_path):
    call = {"server": "alpha", "operation": "call", "tool": "search", "arguments": {"q": "x"}}
    driver, logs = lab(tmp_path, [["m1", "mcp", call], "ANSWERED_AFTER_NO"])
    client = PtyClient(tmp_path, driver=driver, args=["--auto"])
    client.resize(80, 36)
    try:
        wait_for(client, "Tab mode")
        client.send("Search the docs\r")
        wait_for(client, "Use a tool of alpha", "Use search?")
        screen = save(client, "07-auto-mcp-question")
        assert "MCP docs" not in screen and "MCP alpha · call search (external service)" in screen
        # The three answers in the words of the app, numbered and with single keys.
        assert "1. Yes" in screen and "3. No" in screen
        assert "2. Yes, allow search of alpha for this session" in screen
        assert "y s n answer" in screen
        assert "Auto asks before each MCP use, because the rules cannot check what" in screen
        assert logged(logs["alpha"]) == []
        time.sleep(0.45)  # A key pressed sooner is ignored (terminal_approval.AnswerGuard).
        client.send("n")
        wait_for(client, "Say what to do instead")
        client.send("\r")
        wait_for(client, "ANSWERED_AFTER_NO")
        save(client, "08-auto-mcp-declined")
        assert logged(logs["alpha"]) == []
        client.send("/quit\r")
        client.until("Saved.")
        assert client.wait() == 0
    finally:
        client.close()
