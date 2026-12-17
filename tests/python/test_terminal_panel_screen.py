"""The Activity panel in the real full-screen terminal: where it shows, its keys, and
the conversation beside it."""

from __future__ import annotations

import re
import time

import pytest
from test_terminal_interactive import PtyClient, message_box
from test_terminal_screen import displayed

F2, F3, DOWN, ESC = "\x1bOQ", "\x1bOR", "\x1b[B", "\x1b"
PANEL = 42  # the panel's width, after its one-column rule

PANEL_DRIVER = r"""
import os
import sys
from pathlib import Path
import gearfifth.cli as cli
from gearfifth.providers.scripted import ScriptedProvider, text_reply, tool_reply
Path("value.txt").write_text("broken")
words = " ".join(f"word{n:03d}" for n in range(int(os.environ.get("TEST_WORDS", "300"))))
cli.create_provider = lambda *a, **kw: ScriptedProvider([
    tool_reply("r", "read", {"path": "value.txt"}),
    tool_reply("e", "edit", {"path": "value.txt", "old": "broken", "new": "fixed"}),
    text_reply("PANEL_START " + words + " PANEL_TASK_FINISHED"),
])
sys.argv = ["gearfifth", "--mode", "build", "--model", "fixture", "--auto"]
cli.main()
"""


def started(tmp_path, columns, rows=36, words=300):
    driver = f"import os\nos.environ['TEST_WORDS'] = '{words}'\n" + PANEL_DRIVER
    client = PtyClient(tmp_path, driver=driver)
    client.resize(columns, rows)
    client.until_condition(lambda: client.screen() and len(client.screen()[0]) == columns)
    client.until("Tab mode")
    return client


def finished(client):
    client.send("Fix the value\r")
    client.until_condition(lambda: "PANEL_TASK_FINISHED" in displayed(client), timeout=15)
    client.until_condition(
        lambda: "Task completed" in displayed(client) or "✓ done" in displayed(client).lower()
    )


def conversation_rows(rows):
    """The conversation's rows, and the panel's beside them: above the empty row and the
    activity line over the message box."""
    box = message_box(rows)
    assert box is not None, rows
    return rows[: box.top - 2]


# The panel's bottom row: its keys, with and without the keyboard.
FOOTER_KEYS = (
    "Ctrl-G browse · F2 hide",
    "Ctrl-G browse · F2 close",
    "Esc back",
    "h go on",
    "Enter send",
    "Enter apply",
)


def panel_part(rows, columns):
    """The panel's rows, its last 43 columns down to its bottom row of keys; [] while it
    is hidden."""
    right = [row[columns - PANEL - 1 :] for row in rows if len(row) == columns]
    ends = [index for index, row in enumerate(right) if any(key in row for key in FOOTER_KEYS)]
    return right[: ends[-1] + 1] if ends else []


def first_word(rows, width):
    """The first word at the top of the conversation (its first row with text)."""
    return next(row[:width].split()[0] for row in rows if row[:width].strip())


def top_text(rows, width):
    """The conversation's top row, or the next one when the top row is empty."""
    return next(row[:width] for row in rows[:2] if row[:width].strip())


def pause(client, seconds):
    """Wait while reading what the terminal writes: a terminal whose output is not read
    stops drawing (its pseudo-terminal fills)."""
    end = time.monotonic() + seconds
    client.until_condition(lambda: time.monotonic() >= end, timeout=seconds + 5)


def quit_cleanly(client):
    client.send("/quit\r")
    client.until("Saved.")
    assert client.wait() == 0


# Only locally drawn meters can contain pixel blocks.
BLOCKS = {chr(code) for code in range(0x2580, 0x25A0)} | set("■□▰▱")


@pytest.mark.parametrize("columns", [100, 120, 160, 200])
def test_the_panel_shows_beside_the_conversation_from_120_columns(tmp_path, columns):
    client = started(tmp_path, columns, words=60)
    try:
        finished(client)
        pause(client, 0.6)
        rows = client.screen()
        above = conversation_rows(rows)
        if columns < 120:
            assert panel_part(rows, columns) == []
        else:
            # The panel runs down the conversation's height (its last row is empty); a
            # thin rule stands left of it, and the conversation's text stays left of that.
            part = panel_part(rows, columns)
            assert len(part) == len(above) - 1, above
            assert all(row[columns - PANEL - 1] == "│" for row in above)
            right = "\n".join(part)
            assert (
                right.count("Fix the value") == 1
                and "2 tool calls" in right
                and "Task completed" in right
            )
            for name in ("Steps ", "Timelines ", "Rules"):
                assert name in right
            assert part[-1].strip("│ ") == "Scroll steps · Ctrl-G browse · F2 hide"
            assert part[0].strip("│ ").split() == ["Activity", "Changes"]
            assert part[1].strip("│ ") == "━" * 18 + " " + "─" * 19
            assert not BLOCKS.intersection(part[0])
            # The time breakdown has a band of lower pixels, separate from text.
            assert all(not BLOCKS & set(row) or set(row.strip("│ ")) == {"▄"} for row in part)
            left = "\n".join(row[: columns - PANEL - 1] for row in above)
            assert "● Edited value.txt +1 −1" in " ".join(left.split())
            assert "PANEL_START" in left and "word" not in right
        # The message box and the status line keep the whole width.
        box = message_box(rows)
        assert len(rows[box.top].rstrip()) == columns - 2
        assert "Tab mode" in rows[-1] or "Ctrl-O" in rows[-1]
        quit_cleanly(client)
    finally:
        client.close()


def test_f2_hides_and_shows_it_and_the_conversation_rewraps_on_the_same_top_row(tmp_path):
    columns = 160
    client = started(tmp_path, columns)
    try:
        finished(client)
        # Read from earlier text: the top row stays the same through the toggles.
        client.send("\x1b[5~")
        client.until_condition(lambda: "Reading earlier messages" in displayed(client))
        pause(client, 0.4)
        before = client.screen()
        assert panel_part(before, columns)
        word = first_word(before, columns - PANEL - 1)
        client.send(F2)
        client.until_condition(lambda: not panel_part(client.screen(), columns))
        pause(client, 0.4)
        hidden = client.screen()
        # The text read at the top is still at the top, laid out for the whole width:
        # a row now runs past where the rule was.
        assert word in top_text(hidden, columns), (word, hidden[:3])
        assert any(len(row.rstrip()) > columns - PANEL for row in conversation_rows(hidden))
        client.send(F2)
        client.until_condition(lambda: panel_part(client.screen(), columns))
        pause(client, 0.4)
        assert word in top_text(client.screen(), columns - PANEL - 1)
        quit_cleanly(client)
    finally:
        client.close()


def test_on_a_narrow_terminal_f2_opens_it_over_the_conversation_and_esc_closes_it(tmp_path):
    columns = 100
    client = started(tmp_path, columns)
    try:
        finished(client)
        client.send(F2)
        client.until_condition(
            lambda: any("Steps " in row for row in panel_part(client.screen(), columns))
        )
        rows = client.screen()
        assert len(panel_part(rows, columns)) == len(conversation_rows(rows)) - 1
        assert "Ctrl-G browse · F2 close" in "\n".join(panel_part(rows, columns))
        # The message box keeps the whole width under it.
        assert len(rows[message_box(rows).top].rstrip()) == columns - 2
        client.send(ESC)
        client.until_condition(lambda: not panel_part(client.screen(), columns))
        client.send(F2)
        client.until_condition(lambda: panel_part(client.screen(), columns))
        client.send(F2)
        client.until_condition(lambda: not panel_part(client.screen(), columns))
        quit_cleanly(client)
    finally:
        client.close()


MANY_DRIVER = r"""
import sys
import gearfifth.cli as cli
from gearfifth.providers.scripted import ScriptedProvider, text_reply, tool_reply
replies = [tool_reply(f"w{n}", "write", {"path": f"file_{n:02d}.txt", "content": "x\n"}) for n in range(24)]
cli.create_provider = lambda *a, **kw: ScriptedProvider(replies + [text_reply("MANY_DONE")])
sys.argv = ["gearfifth", "--mode", "build", "--model", "fixture", "--auto"]
cli.main()
"""


def wheel(client, columns, row, up):
    """The mouse wheel over the panel (an SGR report, 1-based cells)."""
    client.send(f"\x1b[<{64 if up else 65};{columns - 10};{row + 1}M")


def click(client, x, y):
    """A press and a release of the left button at cell (x, y), as SGR reports."""
    client.send(f"\x1b[<0;{x + 1};{y + 1}M")
    client.send(f"\x1b[<0;{x + 1};{y + 1}m")


def panel_text(client, columns):
    return "\n".join(panel_part(client.screen(), columns))


def row_of(client, columns, needle):
    """The screen row where the panel shows ``needle``."""
    rows = client.screen()
    return next(
        y
        for y, row in enumerate(rows)
        if len(row) == columns and needle in row[columns - PANEL - 1 :]
    )


def conversation_text(client, columns):
    return [row[: columns - PANEL - 1] for row in conversation_rows(client.screen())]


def test_f3_and_the_digits_open_the_pages_and_enter_goes_to_a_step(tmp_path):
    columns = 160
    client = PtyClient(tmp_path, driver=MANY_DRIVER)
    try:
        client.resize(columns, 36)
        client.until("Tab mode")
        client.send("Write the files\r")
        client.until_condition(lambda: "MANY_DONE" in displayed(client), timeout=20)
        client.until_condition(lambda: "Task completed" in panel_text(client, columns))
        client.send(F3)
        client.until_condition(lambda: "Esc back" in panel_text(client, columns))
        for digit, heading in (
            ("3", "Stops and watches"),
            ("v", "Chapters "),
        ):
            client.send(digit)
            client.until_condition(
                lambda heading=heading: any(
                    row.strip("┃ ").startswith(heading.strip()) and "›" not in row
                    for row in panel_part(client.screen(), columns)
                )
            )
        # v shows the edits only: every write, each a step that Enter goes to.
        client.send("v")
        client.until_condition(lambda: "1 chapter · edits" in panel_text(client, columns))
        client.until_condition(lambda: "Wrote file_00.txt" in panel_text(client, columns))
        # From the first chapter, three rows down: the third write, chosen (› at its start).
        for _ in range(3):
            client.send(DOWN)
            pause(client, 0.05)
        client.until_condition(
            lambda: any(
                row.strip("┃ ").startswith("›") and "Wrote file_02.txt" in row
                for row in panel_part(client.screen(), columns)
            )
        )
        client.send("\r")
        client.until_condition(lambda: "Reading earlier messages" in displayed(client))
        assert "Wrote file_02.txt" in " ".join(conversation_text(client, columns)[:2])
        # Esc goes back a page, then gives the keys back; a typed letter lands in the
        # message box.
        client.send(ESC)
        client.until_condition(
            lambda: "Steps Timelines Rules" in " ".join(panel_text(client, columns).split())
        )
        pause(client, 1.2)
        client.send(ESC)
        client.until_condition(lambda: "Ctrl-G browse" in panel_text(client, columns))
        client.send(F3)
        client.until_condition(lambda: "Esc back" in panel_text(client, columns))
        client.send("y")
        client.until_condition(lambda: "build › y" in displayed(client))
        assert "Ctrl-G browse" in panel_text(client, columns)
        client.send("\x03")  # Ctrl-C clears the draft
        client.until_condition(lambda: "build › y" not in displayed(client))
        quit_cleanly(client)
    finally:
        client.close()


def test_a_click_opens_a_page_on_release_and_the_wheel_moves_through_it(tmp_path):
    columns = 160
    client = PtyClient(tmp_path, driver=MANY_DRIVER)
    try:
        client.resize(columns, 36)
        client.until("Tab mode")
        client.send("Write the files\r")
        client.until_condition(lambda: "MANY_DONE" in displayed(client), timeout=20)
        client.until_condition(lambda: "Timelines" in panel_text(client, columns))
        y = row_of(client, columns, "Steps  Timelines  Rules")
        x = client.screen()[y].rindex("Steps") + 2
        other = client.screen()[y].rindex("Rules") + 2
        # A press on Steps and a release on Rules does nothing.
        client.send(f"\x1b[<0;{x + 1};{y + 1}M")
        client.send(f"\x1b[<0;{other + 1};{y + 1}m")
        pause(client, 0.5)
        assert "Esc back" not in panel_text(client, columns)
        click(client, x, y)
        client.until_condition(lambda: "Esc back" in panel_text(client, columns))
        client.send("v")
        client.until_condition(lambda: "1 chapter" in panel_text(client, columns))
        client.send("v")
        client.until_condition(lambda: "Wrote file_00.txt" in panel_text(client, columns))
        for _ in range(4):
            wheel(client, columns, 10, up=False)
        client.until_condition(
            lambda: "more" in panel_text(client, columns) or "above" in panel_text(client, columns)
        )
        y = row_of(client, columns, "Esc back")
        x = columns - PANEL + 2
        click(client, x, y)
        client.until_condition(
            lambda: "Steps Timelines Rules" in " ".join(panel_text(client, columns).split())
        )
        client.send("\x07")  # Return to the draft before issuing a chat command.
        quit_cleanly(client)
    finally:
        client.close()


SLOW_DRIVER = r"""
import sys
import gearfifth.cli as cli
from gearfifth.providers.scripted import ScriptedProvider, text_reply, tool_reply
cli.create_provider = lambda *a, **kw: ScriptedProvider([
    tool_reply("s", "shell", {"command": "sleep 2; echo SLEPT"}),
    text_reply("SLOW_DONE"),
])
sys.argv = ["gearfifth", "--mode", "build", "--model", "fixture", "--auto"]
cli.main()
"""


def test_fence_can_be_added_disabled_and_removed_in_the_live_panel(tmp_path):
    columns = 160
    client = started(tmp_path, columns)

    def see(words):
        client.until_condition(lambda: words in panel_text(client, columns), timeout=6)

    try:
        finished(client)
        client.send(F3)
        see("Esc back")
        client.send("3")
        see("Add a stop point")
        client.send("p")
        see("Fence · pause")
        # One file-specific stop for value.txt, then the six general stops.
        client.send(DOWN * 7)
        see("› File edits")
        client.send("\r")
        see("1 on")
        client.send("\x1b[A")
        see("d remove")
        client.send("\r")
        see("1 off")
        client.send("d")
        see("Remove this rule?")
        client.send(DOWN)
        see("› Remove")
        client.send("\r")
        see("none set")
        assert "before file edits" not in panel_text(client, columns).split("Add a stop point")[0]
        client.send(ESC)
        see("Esc back")
        client.send(ESC)
        see("Ctrl-G browse")
        quit_cleanly(client)
    finally:
        client.close()


def test_custom_rule_uses_the_panel_keyboard_and_saves_in_the_running_session(tmp_path):
    columns = 160
    client = started(tmp_path, columns)

    def see(words):
        client.until_condition(lambda: words in panel_text(client, columns), timeout=6)

    try:
        finished(client)
        client.send(F3)
        see("Esc back")
        client.send("3")
        see("Create custom rule")
        client.send(DOWN + "\r")
        see("File changes")
        client.send(DOWN + "\r")
        see("Exact path")
        client.send("src/w13.py")
        see("src/w13.py")
        client.send("\r")
        see("Pause the agent")
        client.send(DOWN * 2)
        see("Enter save")
        client.send("\r")
        see("1 on")
        see("w13.py")
        client.send(ESC)
        see("Esc back")
        client.send(ESC)
        see("Ctrl-G browse")
        quit_cleanly(client)
    finally:
        client.close()


def test_esc_in_the_panel_never_stops_the_task(tmp_path):
    columns = 160
    client = PtyClient(tmp_path, driver=SLOW_DRIVER)
    try:
        client.resize(columns, 36)
        client.until("Tab mode")
        client.send("Run it\r")
        client.until_condition(lambda: "Command started" in panel_text(client, columns), timeout=10)
        client.send(F3)
        client.until_condition(lambda: "Esc back" in panel_text(client, columns))
        client.send("3")
        client.until_condition(lambda: "Add a stop point" in panel_text(client, columns))
        # Esc back to the calm view, Esc out of the panel, and a third Esc at once: the
        # one just after leaving is dropped.
        client.send(ESC)
        client.until_condition(
            lambda: "Steps Timelines Rules" in " ".join(panel_text(client, columns).split())
        )
        client.send(ESC)
        client.until_condition(lambda: "Ctrl-G browse" in panel_text(client, columns))
        client.send(ESC)
        client.until_condition(lambda: "SLOW_DONE" in displayed(client), timeout=15)
        assert "Stopped" not in displayed(client)
        quit_cleanly(client)
    finally:
        client.close()


ASK_DRIVER = r"""
import sys
from pathlib import Path
import gearfifth.cli as cli
from gearfifth.providers.scripted import ScriptedProvider, text_reply, tool_reply
Path("value.txt").write_text("broken")
cli.create_provider = lambda *a, **kw: ScriptedProvider([
    tool_reply("r", "read", {"path": "value.txt"}),
    tool_reply("p", "update_plan", {"steps": [
        {"text": "Read the value", "status": "done"},
        {"text": "Fix the value", "status": "in_progress"},
    ]}),
    tool_reply("e", "edit", {"path": "value.txt", "old": "broken", "new": "fixed"}),
    text_reply("ASK_DONE"),
])
sys.argv = ["gearfifth", "--mode", "build", "--model", "fixture"]
cli.main()
"""


def test_while_a_question_waits_the_panel_takes_no_key(tmp_path):
    from test_terminal_screen import box_open, decline

    columns = 160
    client = PtyClient(tmp_path, driver=ASK_DRIVER)
    try:
        client.resize(columns, 36)
        client.until("Tab mode")
        client.send("Fix the value\r")
        box_open(client, "Make this change to value.txt?")
        client.until_condition(lambda: "Approval wait" in panel_text(client, columns))
        plan = next(row for row in panel_part(client.screen(), columns) if "1 of 2 done" in row)
        assert "▀▀▀▀▀▀▀▀▀ ▀▀▀▀▀▀▀▀▀" in plan
        client.send(F3)
        pause(client, 0.5)
        assert "Esc back" not in panel_text(client, columns)
        assert client.screen()[0][columns - PANEL - 1] == "│"
        y = row_of(client, columns, "Steps ")
        click(client, columns - 20, y)
        pause(client, 0.5)
        assert "Esc back" not in panel_text(client, columns)
        decline(client)
        client.until_condition(lambda: "ASK_DONE" in displayed(client), timeout=10)
        client.until_condition(lambda: "Task completed" in panel_text(client, columns))
        assert plan in panel_part(client.screen(), columns)  # the declined item is still open
        assert (client.project / "value.txt").read_text() == "broken"
        quit_cleanly(client)
    finally:
        client.close()


@pytest.mark.parametrize("columns, focus", [(160, "Ready"), (90, "empty"), (160, "F3")])
def test_steps_widens_on_first_focus_before_any_task(tmp_path, columns, focus):
    client = started(tmp_path, columns)
    try:
        if columns < 120:
            client.send(F2)
        client.until_condition(lambda: "F3 then w Widen" in displayed(client))
        if focus == "F3":
            client.send(F3)
        else:
            y = row_of(client, columns, "Ready")
            x = client.screen()[y].rindex("Ready") if focus == "Ready" else columns - 10
            click(client, x, y)
        client.send("w")
        width = (columns - 1) // 2 if columns >= 120 else columns - 1
        client.until_condition(
            lambda: any(
                row[columns - width - 1] == "┃" and "w Narrow" in row
                for row in client.screen()
                if len(row) == columns
            ),
        )
        client.send("w")
        client.until_condition(lambda: "w Widen" in panel_text(client, columns))
        client.send(F3 + "what changed?")
        client.until_condition(lambda: "build › what changed?" in displayed(client))
    finally:
        client.close()


def test_the_message_box_keeps_the_keys_when_the_panel_shows_from_the_start(tmp_path):
    # A terminal already wide when Gear Fifth starts: what is typed is the message.
    client = PtyClient(tmp_path, driver=SLOW_DRIVER)
    try:
        client.resize(160, 36)
        client.until("Tab mode")
        client.until_condition(lambda: "Ctrl-G browse · F2 hide" in displayed(client))
        client.send("Run it\r")
        client.until_condition(lambda: "SLOW_DONE" in displayed(client), timeout=15)
        quit_cleanly(client)
    finally:
        client.close()


JOB_DRIVER = r"""
import sys
import gearfifth.cli as cli
from gearfifth.providers.scripted import ScriptedProvider, text_reply, tool_reply
cli.create_provider = lambda *a, **kw: ScriptedProvider([
    tool_reply("b", "background", {"command": "sleep 30 # panel-job"}),
    text_reply("JOB_STARTED"),
])
sys.argv = ["gearfifth", "--mode", "build", "--model", "fixture", "--auto"]
cli.main()
"""


def test_a_background_command_still_running_is_still_open_after_the_task(tmp_path):
    columns = 160
    client = PtyClient(tmp_path, driver=JOB_DRIVER)
    try:
        client.resize(columns, 36)
        client.until("Tab mode")
        client.send("Start it\r")
        client.until_condition(lambda: "JOB_STARTED" in displayed(client), timeout=15)
        client.until_condition(lambda: "Still open" in panel_text(client, columns), timeout=10)
        shown = panel_text(client, columns)
        assert "Still open  1 · sleep 30 #" in shown, shown
        client.send("/jobs\r")
        client.until_condition(lambda: "job-" in displayed(client))
        job = re.search(r"job-[0-9A-Za-z_-]+", displayed(client)).group(0)
        client.send(f"/jobs stop {job}\r")
        client.until_condition(lambda: "Still open" not in panel_text(client, columns), timeout=10)
        quit_cleanly(client)
    finally:
        client.close()


def test_while_the_panel_is_hidden_the_status_line_says_what_is_new(tmp_path):
    columns = 100
    client = started(tmp_path, columns, words=20)
    try:
        finished(client)
        client.until_condition(lambda: "F2 activity · " in client.screen()[-1])
        assert "2 new" in client.screen()[-1]
        # A key pressed: the person has looked, and the item goes.
        client.send("x")
        client.until_condition(lambda: "F2 activity" not in client.screen()[-1])
        client.send("\x03")
        quit_cleanly(client)
    finally:
        client.close()


def test_without_colour_the_panel_keeps_its_rule_step_count_and_outcome(tmp_path):
    columns = 160
    client = PtyClient(tmp_path, plain="no_color", driver=PANEL_DRIVER)
    try:
        client.resize(columns, 36)
        client.until("Tab mode")
        finished(client)
        pause(client, 0.6)
        rows = client.screen()
        above = conversation_rows(rows)
        assert all(row[columns - PANEL - 1] == "│" for row in above), above
        right = "\n".join(panel_part(rows, columns))
        assert (
            "2 tool calls" in right
            and "Task completed" in right
            and "Ctrl-G browse · F2 hide" in right
        )
        assert not BLOCKS & set(right)
        client.send(F3)
        border = columns - PANEL - 1
        client.until_condition(lambda: client.screen()[0][border] == "┃")
        client.send("/value")
        client.until_condition(
            lambda: any("Find  value" in row[border:] for row in client.screen())
        )
        assert client.screen()[0][border] == "┃"
        client.send("\x07")
        client.until_condition(lambda: client.screen()[0][border] == "│")
        quit_cleanly(client)
    finally:
        client.close()


CELLS = r"""
import json, os
from pathlib import Path
from prompt_toolkit.renderer import Renderer
_draw = Renderer.render
def _cells(self, app, layout, is_done=False):
    _draw(self, app, layout, is_done)
    screen = self._last_screen
    if screen is None:
        return
    size = self.output.get_size()
    rows = []
    for y in range(size.rows):
        row = []
        for x in range(size.columns - 43, size.columns):
            char = screen.data_buffer[y][x]
            attrs = self.style.get_attrs_for_style_str(char.style)
            row.append([char.char, attrs.color or "", attrs.bgcolor or "", bool(attrs.bold),
                        bool(attrs.underline), bool(attrs.reverse)])
        rows.append(row)
    Path("cells.partial").write_text(json.dumps(rows))
    Path("cells.partial").replace("cells.json")
Renderer.render = _cells
"""


@pytest.mark.parametrize("light", [False, True])
def test_the_panels_colours_and_weight_on_a_dark_and_a_light_terminal(tmp_path, light):
    import json

    from gearfifth.terminal_style import PANEL_HUES, xterm_hex

    theme = 'import os\nos.environ["COLORFGBG"] = "0;15"\n' if light else ""
    client = PtyClient(tmp_path, driver=CELLS + theme + PANEL_DRIVER)
    columns = 160
    try:
        client.resize(columns, 36)
        client.until("Tab mode")
        finished(client)
        pause(client, 0.6)
        cells = json.loads((client.project / "cells.json").read_text())
        box = message_box(client.screen())
        panel = [row for row in cells[: box.top - 2]]
        hues = {xterm_hex(cell)[1:] for _value, cell in PANEL_HUES[light].values()}
        used = {color for row in panel for _c, color, *_ in row if color}
        # Only the panel's own hues for this background (the rule, dim, accent, green).
        assert used <= hues, (used, hues)
        assert xterm_hex(PANEL_HUES[light]["accent"][1])[1:] in used
        # No background, no underline, no reverse; bold only on the selected tab, its active view and expanded prompt.
        assert not any(
            back or under or reverse for row in panel for _c, _f, back, _b, under, reverse in row
        )
        bold = {y for y, row in enumerate(panel) if any(cell[3] for cell in row)}
        heading = next(
            y for y, row in enumerate(panel) if "Activity" in "".join(cell[0] for cell in row)
        )
        subnav = next(
            y
            for y, row in enumerate(panel)
            if "Steps  Timelines  Rules" in "".join(cell[0] for cell in row)
        )
        prompt = next(
            y for y, row in enumerate(panel) if "Fix the value" in "".join(cell[0] for cell in row)
        )
        assert bold == {heading, subnav, prompt}, bold
        quit_cleanly(client)
    finally:
        client.close()


def test_on_a_narrow_status_line_the_panels_item_goes_before_the_context(tmp_path):
    client = started(tmp_path, 100, words=5)
    try:
        finished(client)
        client.until_condition(lambda: "F2 activity · " in client.screen()[-1])
        client.resize(40, 36)
        client.until_condition(lambda: len(client.screen()[0]) == 40)
        # The permissions and the context stay; the panel's item gives way.
        client.until_condition(lambda: client.screen()[-1].startswith("  auto · context"))
        assert "F2 activity" not in client.screen()[-1]
        client.resize(100, 36)
        client.until_condition(lambda: "F2 activity · " in client.screen()[-1])
        quit_cleanly(client)
    finally:
        client.close()


FACTS = r"""
import dataclasses, json
from pathlib import Path
import gearfifth.terminal_panel as panel_module
_drawn = panel_module.ActivityPanel.drawn
def _facts(self, width, height):
    drawn = _drawn(self, width, height)
    footer = dataclasses.asdict(self.snapshot().footer)
    facts = {"workspace": getattr(self.model, "workspace", ""), "footer": footer}
    Path("facts.partial").write_text(json.dumps(facts))
    Path("facts.partial").replace("facts.json")
    return drawn
panel_module.ActivityPanel.drawn = _facts
"""


@pytest.mark.parametrize("args", [[], ["--auto"]])
def test_before_the_first_task_the_panel_knows_the_folder_model_and_permissions(tmp_path, args):
    import json

    driver = FACTS + PANEL_DRIVER.replace(
        'sys.argv = ["gearfifth", "--mode", "build", "--model", "fixture", "--auto"]',
        f'sys.argv = ["gearfifth", "--mode", "build", "--model", "fixture", *{args!r}]',
    )
    client = PtyClient(tmp_path, driver=driver)
    try:
        client.resize(160, 36)
        client.until("Tab mode")
        client.until_condition(lambda: (client.project / "facts.json").exists())
        pause(client, 0.6)
        facts = json.loads((client.project / "facts.json").read_text())
        assert facts["workspace"] == str(client.project.resolve()) or facts["workspace"] == str(
            client.project
        ), facts
        assert facts["footer"]["model"] == "fixture", facts
        assert facts["footer"]["mode"] == "Build"
        assert facts["footer"]["permissions"] == ("Auto" if args else "Ask"), facts
        quit_cleanly(client)
    finally:
        client.close()


def test_usage_totals_are_in_status_and_leave_activity_alone(tmp_path):
    client = started(tmp_path, 160, words=10)
    try:
        finished(client)
        client.send("/status\r")
        client.until_condition(lambda: "Since opening this session" in displayed(client))
        totals = " ".join(conversation_text(client, 160))
        assert "Tasks 1" in totals and "Model calls 3" in totals
        assert "Tokens in" in totals and "Tokens out" in totals
        assert "Since opening this session" not in panel_text(client, 160)
        quit_cleanly(client)
    finally:
        client.close()


@pytest.mark.parametrize("columns", [90, 160])
def test_changes_width_toggle_reflows_open_diff_and_restores_draft(tmp_path, columns):
    client = started(tmp_path, columns, words=5)
    try:
        finished(client)
        client.send("kept draft" + F3 + "\x1b[C")
        client.until_condition(
            lambda: (
                "w Widen" in displayed(client)
                and "Enter diff" in panel_text(client, columns)
                and "value.txt" in panel_text(client, columns)
            )
        )
        client.send("\r")
        client.until_condition(lambda: "+fixed" in displayed(client))
        y = row_of(client, columns, "w Widen")
        click(client, client.screen()[y].index("Widen") + 1, y)
        width = (columns - 1) // 2 if columns >= 120 else columns - 1

        def at_size(width, label):
            return any(
                row[columns - width - 1] == "┃" and label in row
                for row in client.screen()
                if len(row) == columns
            )

        client.until_condition(lambda: at_size(width, "w Narrow"))
        assert "+fixed" in displayed(client)
        client.send("w")
        client.until_condition(lambda: at_size(PANEL, "w Widen"))
        assert "+fixed" in displayed(client)
        client.send(F3)
        client.until_condition(lambda: "build › kept draft" in displayed(client))
    finally:
        client.close()


def test_arrow_back_from_changes_restores_chapter_and_selected_step(tmp_path):
    client = started(tmp_path, 160, words=5)
    try:
        finished(client)
        client.send("unsent draft" + F3 + "v\r" + DOWN)
        client.until_condition(lambda: "Enter details" in displayed(client))
        selected = next(row for row in client.screen() if "Read value.txt" in row[-PANEL:])
        client.send("\x1b[C")
        client.until_condition(lambda: "j/k files" in displayed(client))
        client.send("\x1b[D")
        client.until_condition(lambda: "Enter details" in displayed(client))
        assert "Chapters" in displayed(client) and selected in client.screen()
        client.send(F3)
        client.until_condition(lambda: "build › unsent draft" in displayed(client))
    finally:
        client.close()


def test_greeting_completes_after_switching_and_widening_while_waiting(tmp_path):
    from test_terminal_interactive import DRIVER

    driver = DRIVER.replace(
        '        slow = "slow"',
        '        while not Path("reply").exists():\n            await asyncio.sleep(0.02)\n        slow = "slow"',
    )
    client = PtyClient(tmp_path, driver=driver)
    try:
        client.resize(160, 36)
        client.until("Tab mode")
        client.send("hi\r")
        client.until_condition(lambda: "Waiting for the model" in displayed(client))
        client.send(F3 + "\x1b[C")
        client.until_condition(
            lambda: "w Widen" in displayed(client) and "j/k files" in displayed(client)
        )
        client.send("w")
        client.until_condition(lambda: "w Narrow" in displayed(client))
        (client.project / "reply").touch()
        client.until_condition(
            lambda: (
                "NEXT_TASK_COMPLETED" in displayed(client)
                and "Waiting for the model" not in displayed(client)
            )
        )
        assert "w Narrow" in displayed(client)
        client.send(F3)
        client.until_condition(lambda: "plan ›" in displayed(client))
        quit_cleanly(client)
    finally:
        client.close()


@pytest.mark.parametrize("columns", [90, 160])
def test_activity_width_controls_work_by_click_and_key_without_losing_draft(tmp_path, columns):
    client = started(tmp_path, columns, words=5)
    try:
        finished(client)
        client.send("width draft" + F3)
        width = (columns - 1) // 2 if columns >= 120 else columns - 1

        def check(size, label):
            client.until_condition(
                lambda: any(
                    row[columns - size - 1] == "┃" and label in row
                    for row in client.screen()
                    if len(row) == columns
                )
            )

        check(PANEL, "w Widen")
        y = row_of(client, columns, "w Widen")
        click(client, client.screen()[y].index("Widen") + 1, y)
        check(width, "w Narrow")
        client.send("3")
        check(PANEL, "w Widen")
        client.send("w")
        check(width, "w Narrow")
        client.send("2")
        client.until_condition(lambda: "Checkpoints" in displayed(client))
        client.send("w")
        check(PANEL, "w Widen")
        client.send("1")
        check(width, "w Narrow")
        client.send("w")
        check(PANEL, "w Widen")
        client.send("w")
        check(width, "w Narrow")
        client.send(F3)
        client.until_condition(lambda: "build › width draft" in displayed(client))
    finally:
        client.close()
