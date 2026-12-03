"""Selecting and copying with the mouse, on real rendered screens in a pseudo-terminal.

What is copied is read twice, without the real clipboard: from a stand-in clipboard
program first on PATH, and from the terminal clipboard sequence (OSC 52) the program
writes to the terminal.
"""

import base64
import json
import re
import sys
import time
import unicodedata

import pytest
from conftest import fake_clipboard
from test_terminal_interactive import DRIVER, HomeClient, PtyClient, start_driver
from test_terminal_screen import APPROVAL_DRIVER

from gearfifth.clipboard import (
    OSC52_LIMIT,
    clean,
    copy_text,
    osc52,
    programs,
    run_program,
    selection_key,
)

PARAGRAPH = "Alpha " + " ".join(f"word{n:02d}" for n in range(30)) + " omega."
CODE = 'def greet():\n    return "hello", 42\n\n    # indented comment'
REPLY = (
    "# Result\n\n" + PARAGRAPH + "\n\n```python\n" + CODE + "\n```\n\nThen run `make`.\n"
    "\n```sh\nmake test\n```\nCOPY_READY\n"
)

# A model that answers each message once, and a long reply for "long".
COPY_DRIVER = r"""
import asyncio
import json
import os
import sys
from pathlib import Path
import gearfifth.cli as cli
from prompt_toolkit.renderer import Renderer

os.environ["PATH"] = BIN + os.pathsep + os.environ["PATH"]
if sys.platform.startswith("linux"):
    os.environ["DISPLAY"] = ":0"  # The stand-in xclip is used, as on a desktop.

# Which cells are drawn as selected.
draw = Renderer.render
def selected(self, *args, **kwargs):
    draw(self, *args, **kwargs)
    screen = self._last_screen
    if screen:
        size = self.output.get_size()
        cells = [[x for x in range(size.columns) if "class:selected" in screen.data_buffer[y][x].style.split()]
                 for y in range(size.rows)]
        partial = Path.home() / "selected.partial"
        partial.write_text(json.dumps(cells))
        partial.replace(Path.home() / "selected.json")
Renderer.render = selected

class Provider:
    def info(self):
        return {"provider": "offline", "model": "copy-test"}
    def capabilities(self):
        return {"streaming": True, "tool_calls": True, "context_window": 100000}
    async def stream(self, request, cancel=None):
        last = str(request["messages"][-1])
        if "long" in last:
            text = "".join(f"History {i:03d}\n" for i in range(120)) + "LONG_READY\n"
        else:
            text = REPLY
        yield {"type": "text_delta", "text": text}
        yield {"type": "done", "stop": {"kind": "end_turn"}}

cli.create_provider = lambda *args, **kwargs: Provider()
sys.argv = ["gearfifth", "--mode", "plan", "--model", "copy-test"] + json.loads(
    os.environ.get("TEST_GEARFIFTH_ARGS", "[]")
)
cli.main()
"""


def driver(tmp_path, body=COPY_DRIVER):
    """``body`` with a stand-in clipboard in ``tmp_path``, first on PATH."""
    folder = fake_clipboard(tmp_path / "bin", tmp_path / "copied")
    head = f"BIN = {str(folder)!r}\nREPLY = {REPLY!r}\n"
    if body is COPY_DRIVER:
        return head + body
    prefix = (
        "import os, sys\nos.environ['PATH'] = BIN + os.pathsep + os.environ['PATH']\n"
        "if sys.platform.startswith('linux'):\n    os.environ['DISPLAY'] = ':0'\n"
    )
    return head + prefix + body


def press(x, y):
    return f"\x1b[<0;{x + 1};{y + 1}M".encode()


def move(x, y):
    return f"\x1b[<32;{x + 1};{y + 1}M".encode()


def release(x, y):
    return f"\x1b[<0;{x + 1};{y + 1}m".encode()


def click(x, y, times=1):
    return (press(x, y) + release(x, y)) * times


def copies(tmp_path):
    """What the stand-in clipboard program was given, one entry per copy."""
    try:
        data = (tmp_path / "copied").read_bytes().decode()
    except OSError:
        return []
    return data.split("\x1e")[:-1]


def sequences(client):
    """What the program asked the terminal to put on its clipboard, in order."""
    found = re.findall(rb"\x1b\]52;c;([A-Za-z0-9+/=]*)\x07", bytes(client.output))
    return [base64.b64decode(data).decode() for data in found]


def selected_cells(client):
    try:
        return json.loads((client.home / "selected.json").read_text())
    except (OSError, ValueError):
        return []


def find(client, text):
    """(column, row) of the first place ``text`` is shown."""
    for row, line in enumerate(client.screen()):
        if text in line:
            return line.index(text), row
    raise AssertionError((text, client.screen()))


def copied(client, tmp_path, count):
    """Wait for the copy number ``count`` and return its text, after checking that the
    terminal sequence held the same text."""
    client.until_condition(
        lambda: len(copies(tmp_path)) >= count and len(sequences(client)) >= count
    )
    text = copies(tmp_path)[count - 1]
    assert sequences(client)[count - 1] == text
    return text


def displayed(client):
    return "\n".join(client.screen())


def start(tmp_path, *, body=COPY_DRIVER, args=()):
    # A repaint while recording a checkpoint must not modify the project's files.
    capture = start_driver(folder="Path.cwd()").removesuffix(DRIVER)
    client = HomeClient(tmp_path, args=args, driver=capture + driver(tmp_path, body))
    client.until("Tab mode")
    return client


def quit_client(client):
    client.send("\x03/quit\r")
    client.until("Saved.")
    assert client.wait() == 0


def test_a_drag_copies_a_wrapped_paragraph_as_one_line_and_code_exactly(tmp_path):
    client = start(tmp_path)
    try:
        client.send("show\r")
        client.until_condition(lambda: "COPY_READY" in displayed(client))
        rows = client.screen()
        x, y = find(client, "Alpha ")
        # A reply's paragraph wraps within the margins, its rows under one another.
        # The reply's text hangs two cells in from the margin, under its bullet.
        assert rows[y].startswith("    Alpha ")
        assert any(row.startswith("  ● Result") for row in rows[:y])
        assert rows[y + 1].startswith("    word") and not rows[y + 1].startswith("     ")
        end = len(rows[y + 1].rstrip()) - 1
        # Press on "Alpha", drag down to the end of the second row, release.
        client.send(press(x, y) + move(x + 5, y) + move(end, y + 1))
        client.until_condition(lambda: selected_cells(client)[y + 1 : y + 2] != [[]])
        cells = selected_cells(client)
        # The highlight follows the paragraph's own text, not the margin or the indent.
        assert cells[y][0] == x and cells[y + 1][0] == 4 and cells[y + 1][-1] == end, cells
        client.send(release(end, y + 1))
        expected = rows[y].strip() + " " + rows[y + 1].strip()
        assert copied(client, tmp_path, 1) == expected
        assert PARAGRAPH.startswith(expected) and "\n" not in expected
        client.until_condition(lambda: "Copied 1" in client.screen()[-1])
        assert client.screen()[-1].strip() == f"Copied {len(expected)} characters"

        # From the code block's top edge to its bottom edge: the code, exactly.
        top = next(i for i, row in enumerate(rows) if row.startswith("    ╭─ python"))
        bottom = next(i for i in range(top, len(rows)) if rows[i].startswith("    ╰"))
        client.send(press(2, top) + move(10, top + 1) + move(60, bottom) + release(60, bottom))
        assert copied(client, tmp_path, 2) == CODE

        # A double click copies a word; a triple click the whole paragraph.
        x, y = find(client, "omega.")
        client.send(click(x + 2, y, 2))
        assert copied(client, tmp_path, 3) == "omega"
        time.sleep(0.6)
        client.send(click(6, y, 3))
        assert copied(client, tmp_path, 4) == PARAGRAPH
        client.until_condition(lambda: any(selected_cells(client)))
        # A plain click clears the selection and copies nothing.
        time.sleep(0.6)
        client.send(click(30, 2))
        client.until_condition(lambda: not any(selected_cells(client)))
        time.sleep(0.3)
        assert len(copies(tmp_path)) == 4 and len(sequences(client)) == 4
        quit_client(client)
    finally:
        client.close()


def test_a_drag_past_the_bottom_edge_scrolls_and_extends_and_the_wheel_still_scrolls(tmp_path):
    client = start(tmp_path)
    try:
        client.send("long\r")
        client.until_condition(lambda: "LONG_READY" in displayed(client))
        client.send(b"\x1b[5~\x1b[5~")  # Page Up twice: reading earlier lines.
        client.until_condition(lambda: "Reading earlier messages" in displayed(client))
        time.sleep(0.2)
        client.until_condition(lambda: "History" in displayed(client))
        rows = client.screen()
        numbers = [int(row.split()[-1]) for row in rows if row.lstrip(" ●").startswith("History ")]
        first, last = numbers[0], numbers[-1]
        x, y = find(client, f"History {first:03d}")
        bottom = len(rows) - 1  # The footer, below the conversation.
        client.send(press(x, y) + move(x + 3, y + 1) + move(10, bottom))
        # Held below the conversation, the drag scrolls it, and the selection follows.
        client.until_condition(
            lambda: any(f"History {n:03d}" in displayed(client) for n in range(last + 6, 121))
        )
        client.send(release(10, bottom))
        text = copied(client, tmp_path, 1)
        lines = text.split("\n")
        assert lines[0] == f"History {first:03d}"
        reached = int(lines[-1].split()[1])
        assert reached > last + 5, (last, lines[-1])
        assert lines == [f"History {n:03d}" for n in range(first, reached + 1)]
        # The wheel still scrolls the conversation.
        top = client.screen()[0]
        client.send(b"\x1b[<64;10;5M" * 3)
        client.until_condition(lambda: client.screen()[0] != top)
        quit_client(client)
    finally:
        client.close()


def test_a_click_on_an_approval_question_changes_nothing(tmp_path):
    client = start(tmp_path, body=APPROVAL_DRIVER)
    try:
        client.send("Write the file\r")
        client.until("PREPARING_APPROVAL")
        (client.project / "ask").touch()
        client.until_condition(lambda: "Create result.txt?" in displayed(client))
        x, y = find(client, "1. Yes")
        before = client.screen()
        client.send(click(x + 1, y))
        time.sleep(0.6)
        client.send(click(x + 1, y, 2))  # A double click on an answer chooses nothing either.
        time.sleep(0.6)
        client.send(click(x + 1, y) + click(2, y + 1) + click(4, len(before) - 1))
        time.sleep(0.5)
        shown = displayed(client)
        assert "Create result.txt?" in shown and "→ " not in shown, shown
        assert "Enter choose" in shown
        assert not (client.project / "result.txt").exists()
        client.send("y")
        client.until_condition(lambda: "APPROVAL_TASK_FINISHED" in displayed(client))
        assert "→ Yes" in displayed(client)
        assert (client.project / "result.txt").read_text() == "approved only"
        client.send("/quit\r")
        client.until("Saved.")
        assert client.wait() == 0
    finally:
        client.close()


def test_the_message_box_and_an_open_list_copy_a_selection_and_choose_nothing(tmp_path):
    client = start(tmp_path)
    try:
        client.send("draft words here")
        client.until_condition(lambda: "› draft words here" in displayed(client))
        x, y = find(client, "words here")
        client.send(press(x, y) + move(x + 4, y) + move(x + 10, y) + release(x + 10, y))
        assert copied(client, tmp_path, 1) == "words here"
        assert "› draft words here" in displayed(client)
        client.send("\x03")
        client.until_condition(lambda: "› draft words here" not in displayed(client))
        client.send("/connect\r")
        client.until_condition(lambda: "Connect a provider" in displayed(client))
        x, y = find(client, "A model on this computer")
        end = x + len("A model on this computer") - 1
        client.send(press(x, y) + move(x + 3, y) + move(end, y) + release(end, y))
        assert copied(client, tmp_path, 2) == "A model on this computer"
        time.sleep(0.6)
        # A triple click copies the row, its details two spaces after the label.
        client.send(click(x + 2, y, 3))
        assert copied(client, tmp_path, 3) == "A model on this computer  no key needed"
        time.sleep(0.6)
        x, y = find(client, "Another address")
        client.send(click(x + 2, y))
        time.sleep(0.5)
        assert "Connect a provider" in displayed(client), "A click chose a row"
        client.send("\x1b")
        client.until_condition(lambda: "Connect a provider" not in displayed(client))
        assert not list((client.home / ".gearfifth").glob("credentials*"))
        quit_client(client)
    finally:
        client.close()


def label_column(row):
    """The column of the "copy" at the right end of a row, or None."""
    return row.rstrip().rindex("copy") if row.rstrip().endswith(" copy") else None


def test_a_click_on_copy_copies_a_code_block_or_the_answer_and_a_drag_never_does(tmp_path):
    client = start(tmp_path)
    try:
        client.send("show\r")
        client.until_condition(lambda: "✓ done" in displayed(client))
        rows = client.screen()
        top = next(i for i, row in enumerate(rows) if row.lstrip().startswith("╭─ python"))
        done = next(i for i, row in enumerate(rows) if "✓ done" in row)
        # Dim labels at the right margin, as wide as the rules end; none elsewhere.
        assert rows[top].rstrip().endswith("─ copy") and len(rows[top].rstrip()) == 98
        assert rows[done].rstrip().endswith(" copy") and len(rows[done].rstrip()) == 98
        labelled = [i for i, row in enumerate(rows) if label_column(row) is not None]
        sh = next(i for i, row in enumerate(rows) if row.lstrip().startswith("╭─ sh"))
        assert labelled == [top, sh, done], labelled
        x = label_column(rows[top])
        client.send(click(x + 1, top))
        assert copied(client, tmp_path, 1) == CODE
        client.until_condition(lambda: f"Copied {len(CODE)} characters" in client.screen()[-1])
        time.sleep(0.6)
        client.send(click(label_column(rows[done]) + 3, done))
        assert copied(client, tmp_path, 2) == REPLY.strip()  # The answer as written.
        time.sleep(0.6)
        # A press on the label that moves is a drag: it selects text, from the edge.
        client.send(press(x + 1, top) + move(x, top + 1) + move(10, top + 1) + release(10, top + 1))
        assert copied(client, tmp_path, 3) == "def g"
        time.sleep(0.6)
        # A triple click on the last line copies its own text; the label is never in it.
        client.send(click(5, done, 3))
        assert copied(client, tmp_path, 4) == rows[done][: label_column(rows[done])].strip()
        assert "copy" not in copies(tmp_path)[3] and "✓ done" in copies(tmp_path)[3]
        time.sleep(0.6)
        # A narrow conversation leaves the labels out, and a click there copies nothing.
        client.resize(59)
        client.until_condition(lambda: len(client.screen()[0]) == 59)
        client.until_condition(lambda: "✓ done" in displayed(client))
        rows = client.screen()
        assert not [row for row in rows if label_column(row) is not None], rows
        done = next(i for i, row in enumerate(rows) if "✓ done" in row)
        client.send(click(54, done))
        client.resize(100)
        client.until_condition(lambda: len(client.screen()[0]) == 100)
        # /copy is no command: it answers like any unknown one.
        client.send("/copy\r")
        client.until_condition(lambda: "Unknown command /copy." in displayed(client))
        time.sleep(0.3)
        assert len(copies(tmp_path)) == 4 and len(sequences(client)) == 4
        quit_client(client)
    finally:
        client.close()


def test_with_no_color_a_selection_still_shows_in_reverse_video(tmp_path):
    client = PtyClient(tmp_path, "no_color", driver=driver(tmp_path))
    try:
        client.until("Tab mode")
        client.send("show\r")
        client.until_condition(lambda: "COPY_READY" in displayed(client))
        assert b"\x1b[7m" not in client.output
        x, y = find(client, "Alpha ")
        start = len(client.output)
        client.send(press(x, y) + move(x + 8, y))
        client.until_condition(lambda: b"\x1b[7m" in client.output[start:])
        client.send(release(x + 8, y))
        assert copied(client, tmp_path, 1) == "Alpha wor"
        quit_client(client)
        # Reverse video only: still no colors.
        assert not re.search(rb"\x1b\[[0-9;]*(?:3[0-9]|4[0-9]|9[0-7])[;m]", bytes(client.output))
    finally:
        client.close()


# ------------------------------------------------------------------ unit tests


def test_osc52_is_base64_bounded_and_wrapped_for_tmux_and_screen():
    text = "naïve → 文書\n\tend"
    data = base64.b64encode(text.encode()).decode()
    assert osc52(text, {}) == f"\x1b]52;c;{data}\x07"
    tmux = osc52(text, {"TMUX": "/tmp/tmux-1/default,1,0"})
    # The plain sequence for set-clipboard, then the same wrapped for passthrough,
    # with each escape doubled.
    assert tmux == f"\x1b]52;c;{data}\x07\x1bPtmux;\x1b\x1b]52;c;{data}\x07\x1b\\"
    assert osc52(text, {"TERM": "tmux-256color"}) == tmux
    long = "x" * 3000
    screen = osc52(long, {"STY": "1234.pts-0.host"})
    encoded = base64.b64encode(long.encode()).decode()
    parts = screen.removeprefix("\x1bP\x1b]52;c;").removesuffix("\x07\x1b\\").split("\x1b\\\x1bP")
    assert "".join(parts) == encoded and max(len(part) for part in parts) == 76
    # The whole sequence stays within the bound terminals keep; longer text is not sent.
    limit = (OSC52_LIMIT - len("\x1b]52;c;\x07")) // 4 * 3
    assert len(osc52("a" * limit, {})) <= OSC52_LIMIT
    assert osc52("a" * (limit + 3), {}) is None


def test_clean_removes_styling_and_control_characters_but_keeps_lines_and_tabs():
    raw = "\x1b[31mred\x1b[0m \x1b]8;;http://x\x07link\x1b]8;;\x07 bell\x07 nul\x00 del\x7f c1\x85"
    assert clean(raw) == "red link bell nul del c1"
    assert clean("a\r\nb\rc\td‮é‍") == "a\nb\nc\td" + "é‍"
    assert clean("ESC alone \x1b and \x1bc reset") == "ESC alone and  reset"
    every = clean("".join(map(chr, range(256))))
    assert all(char in "\n\t" or unicodedata.category(char) != "Cc" for char in every)


def test_programs_follow_the_platform_and_skip_ssh_without_a_display():
    assert programs({}, "darwin") == [["pbcopy"]]
    assert programs({"SSH_CONNECTION": "1 2 3 4"}, "darwin") == []
    assert programs({}, "linux", "6.1.0") == []
    assert programs({"WAYLAND_DISPLAY": "wayland-0"}, "linux", "6.1.0") == [["wl-copy"]]
    assert programs({"DISPLAY": ":0"}, "linux", "6.1.0") == [
        ["xclip", "-selection", "clipboard"],
        ["xsel", "--clipboard", "--input"],
    ]
    # Over SSH with a display forwarded, xclip reaches the computer in front of you.
    assert programs({"DISPLAY": "localhost:10.0", "SSH_TTY": "/dev/pts/1"}, "linux", "6.1")[0][
        0
    ] == ("xclip")
    assert programs({}, "linux", "5.15.90.1-microsoft-standard-WSL2") == [["clip.exe"]]


def test_run_program_uses_the_first_program_found_and_sends_utf16_to_clip_exe(tmp_path):
    folder = tmp_path / "bin"
    folder.mkdir()
    calls = []

    def run(command, **options):
        calls.append((command, options["input"]))
        return type("Done", (), {"returncode": 1 if "xclip" in command[0] else 0})()

    for name in ("xclip", "xsel", "clip.exe"):
        (folder / name).write_text("#!/bin/sh\n")
        (folder / name).chmod(0o755)
    environ = {"PATH": str(folder), "DISPLAY": ":0"}
    if sys.platform != "darwin":
        assert run_program("text", environ, run=run)
        assert [call[0][0].rsplit("/", 1)[-1] for call in calls] == ["xclip", "xsel"]
        assert calls[0][0][1:] == ["-selection", "clipboard"] and calls[0][1] == b"text"
        calls.clear()
        assert run_program("é", {"PATH": str(folder), "WSL_DISTRO_NAME": "Ubuntu"}, run=run)
        assert calls[0][1] == "﻿é".encode("utf-16-le")
    assert not run_program("text", {"PATH": str(tmp_path / "none"), "DISPLAY": ":0"}, run=run)


async def test_copy_text_says_what_happened_and_how_to_select_without_a_clipboard(tmp_path):
    sent = []
    nowhere = {"PATH": str(tmp_path / "none"), "SSH_TTY": "/dev/pts/1"}
    assert await copy_text("hello", sent.append, nowhere) == (True, "Copied 5 characters")
    assert sent == [osc52("hello", nowhere)]
    # A terminal known to ignore the sequence, and no program: say how to select instead.
    apple = {**nowhere, "TERM_PROGRAM": "Apple_Terminal"}
    copied, line = await copy_text("hello", sent.append, apple)
    assert not copied and line == "Not copied: no clipboard here; hold Fn and drag to select"
    vte = {**nowhere, "VTE_VERSION": "7600"}
    assert (await copy_text("x", sent.append, vte))[1].endswith(
        "no clipboard here; hold Shift and drag to select"
    )
    copied, line = await copy_text("y" * 80_000, sent.append, nowhere)
    assert (
        not copied
        and line == "Not copied: too long for the terminal; hold Shift and drag to select"
    )
    assert await copy_text(" \n", sent.append, nowhere) == (False, "Nothing to copy")
    assert selection_key({"TERM_PROGRAM": "iTerm.app"}) == "Option"


def test_the_removed_terminal_setting_is_refused_like_any_unknown_key(tmp_path):
    from gearfifth.commands import help_text
    from gearfifth.config import check_user_config
    from gearfifth.protocol import GearFifthError

    with pytest.raises(GearFifthError, match='Unknown field "terminal"'):
        check_user_config("[terminal]\nmouse = false\n", tmp_path / "config.toml")
    assert "Drag with the mouse" in help_text(keys=True, working_hint=False)
    assert "/copy" not in help_text(keys=True, working_hint=False)
