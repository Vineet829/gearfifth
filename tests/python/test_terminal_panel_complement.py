"""The chat presents the task, while the sidebar records its progress and history."""

import re

from test_terminal_copy import click
from test_terminal_interactive import PtyClient

from gearfifth.terminal_panel import PANEL_COLUMNS

PROMPT = (
    "Build a moonlight platformer for the terminal. Use the existing level notes, "
    "give the runner a ledge to jump over, and include a little flag at the finish."
)
REPLY = "The moonlit finish flag is ready."
QUESTION = "Create platformer_game/platformer.py?"
GAME_DRIVER = r"""
import asyncio
import sys
from pathlib import Path
import gearfifth.cli as cli
from gearfifth.providers.scripted import ScriptedProvider, text_reply, tool_reply

class Provider(ScriptedProvider):
    async def stream(self, request, cancel=None):
        if not self.requests():
            while not Path("release-model").exists():
                await asyncio.sleep(0.01)
        async for event in super().stream(request, cancel=cancel):
            yield event

Path("platformer_game").mkdir()
Path("level-notes.txt").write_text("A ledge near the finish flag.")
game = "import sys\n\n# Simple text-based platformer\nplayer = 'P'\nplatform = 'X'\n\n"
game += "".join(f"# level line {n}\n" for n in range(7, 44))
def plan(identifier, written):
    return tool_reply(identifier, "update_plan", {"steps": [
        {"text": "Read the level notes", "status": "done"},
        {"text": "Write the platformer", "status": "done" if written else "in_progress"},
        {"text": "Summarize the result", "status": "in_progress" if written else "pending"},
    ]})

cli.create_provider = lambda *a, **kw: Provider([
    tool_reply("read", "read", {"path": "level-notes.txt"}),
    plan("prepare", False),
    tool_reply("game", "write", {"path": "platformer_game/platformer.py", "content": game}),
    plan("review", True),
    text_reply(REPLY),
])
sys.argv = ["gearfifth", "--mode", "build", "--model", "fixture"]
cli.main()
""".replace("text_reply(REPLY)", f"text_reply({REPLY!r})")


def panes(rows):
    """Read the rendered cells; the approval box and composer use the full terminal."""
    chat, sidebar = [], []
    for row in rows:
        boundary = len(row) - PANEL_COLUMNS - 1
        if row[boundary : boundary + 1] in {"│", "┃", "|", "#"}:
            chat.append(row[:boundary].rstrip())
            sidebar.append(row[boundary + 1 :].rstrip())
        else:
            chat.append(row.rstrip())
    return "\n".join(chat), "\n".join(sidebar)


def panel_cell(client, text):
    for y, row in enumerate(client.screen()):
        boundary = len(row) - PANEL_COLUMNS - 1
        if row[boundary : boundary + 1] in {"│", "┃", "|", "#"} and text in row[boundary + 1 :]:
            return row.index(text, boundary + 1), y
    return None


def test_chat_content_and_agent_timeline_have_distinct_roles_in_the_terminal(tmp_path):
    client = PtyClient(tmp_path, driver=GAME_DRIVER)
    try:
        client.resize(154, 36)
        client.until("Tab mode")
        client.send(PROMPT + "\r")

        def wait_for(chat_text, sidebar_text):
            def ready():
                chat, sidebar = panes(client.screen())
                return chat_text in chat and sidebar_text in sidebar

            client.until_condition(ready)
            return panes(client.screen())

        chat, sidebar = wait_for("Waiting for the model", "Task started")
        assert PROMPT in " ".join(chat.split())
        assert sidebar.count("moonlight platformer") == 1 and PROMPT not in sidebar
        assert "Waiting for the model" not in sidebar
        assert not re.search(r"\d+ of \d+ done", sidebar)

        # Leave both the full 43-line approval and its sidebar visible.
        client.resize(154, 82)
        (client.project / "release-model").touch()
        chat, sidebar = wait_for(QUESTION, "1 of 3 done")
        first_bar = next(line for line in sidebar.splitlines() if "1 of 3 done" in line)
        assert "Approval wait" in sidebar
        assert QUESTION not in " ".join(sidebar.split()) and "1. Yes" not in sidebar
        assert "1. Yes" in chat
        assert "import sys" in chat and "import sys" not in sidebar
        client.send("y")
        client.resize(154, 36)

        chat, sidebar = wait_for(REPLY, "2 of 3 done")
        client.until_condition(lambda: panel_cell(client, "Model replied"))
        chat, sidebar = panes(client.screen())
        later_bar = next(line for line in sidebar.splitlines() if "2 of 3 done" in line)
        # Progress changes color without shifting the meter or the count.
        assert first_bar.replace("1 of 3", "2 of 3") == later_bar
        assert re.findall("▀+", later_bar) == ["▀" * 5] * 3
        assert REPLY not in sidebar
        assert sidebar.count("moonlight platformer") == 1 and PROMPT not in sidebar
        assert "1 file edited" in chat and "1 file edited" not in sidebar
        assert not re.search(r"\d+:\d\d · (?:Approval · )?platformer\.py\s+approved", sidebar)
        history = [line for line in sidebar.splitlines() if re.search(r"\b\d+:\d\d\b", line)]
        actions = ["Read level-notes.txt", "Wrote", "Model replied"]
        order = [next(i for i, line in enumerate(history) if action in line) for action in actions]
        assert order == sorted(order)
        assert "platformer.py" in history[order[1]]

        client.send(click(*panel_cell(client, "Model replied")))
        client.until_condition(
            lambda: re.search(r"\d+:\d\d\.\d{3}\s+Response received", panes(client.screen())[1])
        )
        chat, sidebar = panes(client.screen())
        assert REPLY in chat and REPLY not in " ".join(sidebar.split())
        # A recorded operation still opens its own detail and the original write in chat.
        client.send(click(*panel_cell(client, "Wrote")))
        client.until_condition(lambda: panel_cell(client, "Show in chat"))
        assert panel_cell(client, "Approved")
        client.send(click(*panel_cell(client, "Show in chat")))
        client.until_condition(lambda: "20 + # level line 20" in panes(client.screen())[0])
        client.send("\x1b[6~")
        client.until_condition(lambda: "43 + # level line 43" in panes(client.screen())[0])
        client.send("/quit\r")
        client.until("Saved.")
        assert client.wait() == 0
    finally:
        client.close()


def test_narrow_overlay_keeps_streamed_prose_and_code_in_chat(tmp_path):
    client = PtyClient(tmp_path)
    try:
        client.resize(92, 28)
        client.until("Tab mode")
        client.send("Examine the moonlight scene slowly\r")
        client.until_condition(lambda: "STREAM_READY" in panes(client.screen())[0])
        client.send("\x07")  # Ctrl-G opens and focuses the narrow overlay.
        client.until_condition(lambda: panel_cell(client, "Writing a response"))
        chat, sidebar = panes(client.screen())
        assert "STREAM_READY" in chat and "def greet()" in chat
        assert sidebar.count("moonlight scene") == 1
        assert "STREAM_READY" not in sidebar and "greet()" not in sidebar
        assert re.search(r"\b\d+:\d\d\b.*Writing a response", sidebar)
        client.send("\x1bOQ")  # F2 closes the overlay.
        client.until_condition(lambda: not panel_cell(client, "Timeline"))
        client.send("\x03")
        client.until("cancelled")
        client.send("/quit\r")
        client.until("Saved.")
        assert client.wait() == 0
    finally:
        client.close()
