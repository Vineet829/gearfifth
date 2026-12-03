import asyncio
import io
import json
import re
from types import SimpleNamespace

import pytest
from prompt_toolkit.utils import get_cwidth

from gearfifth.presentation import Presenter
from gearfifth.terminal import Terminal
from gearfifth.terminal_style import (
    MarkdownStream,
    TranscriptMarkdown,
    loading_frames,
    wrap_fragments,
)

SGR = re.compile(r"\x1b\[[0-9;:]*m")


class TtyOutput(io.StringIO):
    def isatty(self):
        return True


def test_streamed_markdown_and_code_keep_exact_text_and_distinct_syntax_colors():
    stream = MarkdownStream()
    parts = [
        "# Results\nUse ",
        "`file.py`\n```py",
        "thon\n",
        "def greet():\n",
        '    return "hello", 42',
        "\n```\nDone.",
    ]
    rendered = [stream.render(part) for part in parts]
    assert SGR.sub("", "".join(rendered)) == "".join(parts)
    assert rendered[1], "Ordinary text must stream before the next newline"
    code_styles = set(SGR.findall(rendered[4] + rendered[5])) - {"\x1b[39m", "\x1b[39;00m"}
    assert len(code_styles) >= 3, rendered
    assert "\x1b" in rendered[0] and "\x1b" in rendered[1]


def test_unknown_language_and_long_stream_stay_lossless_and_bounded():
    stream = MarkdownStream()
    text = "```unknown-gearfifth-language\n" + "x" * 50000 + "\n```\n"
    rendered = "".join(stream.render(text[index : index + 31]) for index in range(0, len(text), 31))
    assert SGR.sub("", rendered) == text
    assert stream.retained_characters <= stream.MAX_CONTEXT * 2
    assert SGR.sub("", stream.render("next")) == "next"


@pytest.mark.parametrize("chunk_size", [1, 2, 7, 4096])
def test_transcript_layout_keeps_code_and_text_across_network_chunk_boundaries(chunk_size):
    stream = TranscriptMarkdown(lambda: 60)
    source = (
        "## Result\nOrdinary words and `inline code`.\n"
        "````python\ndef greet():\n    return 'café', 42\n```\n````\n"
        "#not-a-heading\n### A heading\n```text\nFinal code block\n```"
    )
    output = "".join(
        stream.render(source[i : i + chunk_size]) for i in range(0, len(source), chunk_size)
    )
    output += stream.flush()
    text = SGR.sub("", output)
    assert text.startswith("Result\nOrdinary words and `inline code`.\n")
    assert "│ def greet():\n│     return 'café', 42\n│ ```\n" in text
    assert "#not-a-heading\nA heading\n" in text
    assert "│ Final code block\n╰" in text
    assert text.count("╭") == text.count("╰") == 2
    assert "````python" not in text


def test_code_block_edges_are_their_own_pieces_and_redraw_for_another_width(monkeypatch):
    from gearfifth.terminal_screen import Conversation
    from gearfifth.terminal_style import Edge

    stream = TranscriptMarkdown(lambda: 80)
    parts = stream.render_parts("Intro\n```python\nx = 1\n```\n")
    edges = [part for part in parts if isinstance(part, Edge)]
    assert [SGR.sub("", edge) for edge in edges] == [
        "╭─ python " + "─" * 66 + "\n",
        "╰" + "─" * 75 + "\n",
    ]
    assert SGR.sub("", edges[0].at(300)) == "╭─ python " + "─" * 286
    assert SGR.sub("", edges[1].at(40)) == "╰" + "─" * 35
    # The full-screen view draws both edges again after a resize.
    monkeypatch.setenv("TERM", "xterm-256color")
    monkeypatch.delenv("NO_COLOR", raising=False)
    monkeypatch.setattr("gearfifth.presentation.terminal_columns", lambda output: 80)
    presenter = Presenter(output=TtyOutput())
    conversation = Conversation(lambda: None)
    presenter.screen = conversation
    presenter.screen.set_activity = lambda text: None
    presenter.event({"type": "assistant_delta", "text": "```python\nx = 1\n```\nDone.\n"})
    presenter.flush_stream()
    from gearfifth.terminal_screen import prose_columns

    for width in (300, 60):
        content = conversation.create_content(width, 20)
        rows = [
            SGR.sub("", "".join(part[1] for part in content.get_line(index)))
            for index in range(content.line_count)
        ]
        # A finished block's top edge ends with the "copy" that copies its code; the
        # edges span the prose measure, which is the whole width on a narrow screen,
        # after the bullet that starts the reply.
        columns = prose_columns(width)
        assert "  ● ╭─ python " + "─" * (columns - 21) + " copy" in rows, rows
        assert "    ╰" + "─" * (columns - 7) in rows, rows


def test_transcript_streams_normal_text_and_flushes_incomplete_fences_without_loss():
    stream = TranscriptMarkdown(lambda: 40)
    assert SGR.sub("", stream.render("stream now")) == "stream now"
    assert SGR.sub("", stream.render("\n`")) == "\n"
    assert SGR.sub("", stream.flush()) == "`"
    stream.reset()
    long_prefix = "```" + "x" * 1000
    output = "".join(stream.render(char) for char in long_prefix) + stream.flush()
    assert SGR.sub("", output) == long_prefix
    assert not stream.pending


def test_colored_presenter_sanitizes_model_controls_and_never_duplicates_stream(monkeypatch):
    monkeypatch.setenv("TERM", "xterm-256color")
    monkeypatch.delenv("NO_COLOR", raising=False)
    output = TtyOutput()
    presenter = Presenter(output=output)
    chunks = ["# Safe\n```python\n", 'print("hello")\n', "```\n\x1b", "[2Jbad\u202e\n"]
    for chunk in chunks:
        presenter.event({"type": "assistant_delta", "text": chunk})
    presenter.event(
        {"type": "assistant_message", "content": [{"type": "text", "text": "DUPLICATE"}]}
    )
    text = output.getvalue()
    plain = SGR.sub("", text)
    assert "\x1b" in text and "\x1b" not in plain
    assert "\\x1b[2Jbad\\u{202e}" in plain and "DUPLICATE" not in plain
    assert plain.count('print("hello")') == 1


@pytest.mark.parametrize("plain", [False, True], ids=["color", "no-color"])
async def test_a_task_shows_tools_and_replies_without_a_heading_one_line_apart(monkeypatch, plain):
    monkeypatch.setenv("TERM", "xterm-256color")
    monkeypatch.delenv("NO_COLOR", raising=False)
    if plain:
        monkeypatch.setenv("NO_COLOR", "1")
    output = TtyOutput()
    presenter = Presenter(output=output)
    for mode in ("plan", "build"):
        async with presenter.working(mode):
            for index in range(2):
                presenter.event({"type": "tool_started", "tool": "read", "summary": "Read app.py"})
                presenter.event(
                    {"type": "tool_finished", "result": {"output": "exact tool output"}}
                )
                text = f"{mode} reply {index}\n"
                presenter.event({"type": "assistant_delta", "text": text})
                presenter.event(
                    {"type": "assistant_message", "content": [{"type": "text", "text": text}]}
                )
            presenter.event({"type": "assistant_delta", "text": "`"})
        presenter.finish_task({"stop": "completed"}, 0.2)
    shown = SGR.sub("", output.getvalue())
    # No heading per task: the activity line says that Gear Fifth works.
    assert "⚙ Gear Fifth" not in shown and "Esc or Ctrl-C to stop" not in shown
    assert shown.count("Read app.py") == 4
    assert shown.count("`") == 2, "Finishing a task lost the buffered Markdown tail"
    for mode in ("plan", "build"):
        for index in range(2):
            assert shown.count(f"{mode} reply {index}") == 1
    # One empty line between the parts of a turn: steps, the reply, the next step.
    assert "↳ Read app.py\n\n  plan reply 0\n\n  ↳ Read app.py\n\n  plan reply 1" in shown
    assert "\n\n\n" not in shown.replace("✓ done · 0s\n\n", "")


@pytest.mark.parametrize("plain", [False, True], ids=["color", "no-color"])
def test_long_tool_preview_fits_but_details_and_approval_keep_the_action(monkeypatch, plain):
    monkeypatch.setenv("TERM", "xterm-256color")
    monkeypatch.delenv("NO_COLOR", raising=False)
    if plain:
        monkeypatch.setenv("NO_COLOR", "1")
    monkeypatch.setattr("gearfifth.presentation.terminal_columns", lambda output: 40)
    action = "Run checks\n" + "文書/" * 30 + "final-command\t--check"
    output = TtyOutput()
    presenter = Presenter(output=output)
    presenter.event({"type": "tool_started", "tool": "shell", "summary": action})
    preview = SGR.sub("", output.getvalue()).splitlines()
    # The first line stands for the action; … says more follows in the full action.
    assert preview == ["  ↳ Run checks …"]
    assert presenter.details == ["Action: " + action]
    presenter.approval({"action": {"summary": action}}, interactive=True)
    shown = SGR.sub("", output.getvalue())
    assert action.replace("\n", "\n  ") in shown


def test_long_file_preview_preserves_the_filename_and_full_details(monkeypatch):
    monkeypatch.setenv("TERM", "xterm-256color")
    monkeypatch.setattr("gearfifth.presentation.terminal_columns", lambda output: 40)
    action = "Read " + "nested-folder/" * 15 + "settings.toml"
    output = TtyOutput()
    presenter = Presenter(output=output)
    presenter.event({"type": "tool_started", "tool": "read", "summary": action})
    shown = SGR.sub("", output.getvalue()).strip()
    assert shown.startswith("↳ Read …") and shown.endswith("settings.toml")
    assert get_cwidth(shown) <= 36
    assert presenter.details == ["Action: " + action]


async def test_activity_clears_before_exact_approval_and_does_not_redraw_over_it(monkeypatch):
    monkeypatch.setenv("TERM", "xterm-256color")
    monkeypatch.delenv("NO_COLOR", raising=False)
    ready = asyncio.Event()

    class ActivityOutput(TtyOutput):
        def write(self, text):
            if "Waiting for the model" in text:
                ready.set()
            return super().write(text)

    output = ActivityOutput()
    presenter = Presenter(output=output)
    async with presenter.working():
        await asyncio.wait_for(ready.wait(), 2)
        presenter.approval(
            {"action": {"summary": "Run exact command\nline two\x1b[2J"}}, interactive=True
        )
        snapshot = output.getvalue()
        assert "\r\x1b[2K" in snapshot
        assert "Approval required" in snapshot and "line two\\x1b[2J" in snapshot
        # Give two animation ticks a chance to overwrite the question.
        await asyncio.sleep(0.25)
        assert output.getvalue() == snapshot
    assert output.getvalue() == snapshot


@pytest.mark.parametrize("plain", [False, True], ids=["color", "no-color"])
async def test_raw_activity_pulses_on_one_line_and_keeps_the_label_in_place(monkeypatch, plain):
    monkeypatch.setenv("TERM", "xterm-256color")
    monkeypatch.delenv("NO_COLOR", raising=False)
    if plain:
        monkeypatch.setenv("NO_COLOR", "1")
    monkeypatch.setattr("gearfifth.presentation.terminal_columns", lambda output: 40)
    ready, frames, seen = asyncio.Event(), [], set()

    class ActivityOutput(TtyOutput):
        def write(self, text):
            if "Waiting" in text:
                frames.append(text)
                seen.add(SGR.sub("", text).split("Waiting")[0].strip())
                if len(seen) >= 2:
                    ready.set()
            return super().write(text)

    output = ActivityOutput()
    presenter = Presenter(output=output)
    async with presenter.working():
        await asyncio.wait_for(ready.wait(), 2)
    visible = [SGR.sub("", frame) for frame in frames]
    assert seen <= set(loading_frames())
    assert all("\n" not in frame and "\r" not in frame for frame in visible)
    assert len({get_cwidth(frame.split("Waiting")[0]) for frame in visible}) == 1
    assert len({get_cwidth(frame.split("Esc stop")[0]) for frame in visible}) == 1
    assert all(
        frame.rstrip().endswith("s · Esc stop") and get_cwidth(frame) <= 38 for frame in visible
    )
    if plain:
        assert not any(SGR.search(frame) for frame in frames)
    else:
        assert any(len(set(re.findall(r"\x1b\[[0-9;]+m(?=[·∙•])", frame))) == 3 for frame in frames)
    presenter.write("Ready for next task")
    assert output.getvalue().endswith("\r\x1b[2KReady for next task\n")


def test_loading_dots_keep_three_columns_and_support_ascii(monkeypatch):
    frames = loading_frames("utf-8")
    assert [frame.index("•") for frame in frames if "•" in frame] == [0, 1, 2]
    assert "···" in frames
    assert all(get_cwidth(frame) == 3 for frame in frames)
    fallback = loading_frames("ascii")
    assert fallback == ("o..", ".o.", "..o", "...")
    monkeypatch.setattr("gearfifth.terminal_style.get_cwidth", lambda _: 2)
    assert loading_frames("utf_8") == fallback


async def test_ascii_tty_can_encode_the_entire_clipped_working_line(monkeypatch):
    monkeypatch.setenv("TERM", "xterm")
    monkeypatch.setattr("gearfifth.presentation.terminal_columns", lambda output: 32)
    ready = asyncio.Event()
    poses = set()

    class AsciiOutput(TtyOutput):
        encoding = "ascii"

        def write(self, text):
            text.encode("ascii")
            plain = SGR.sub("", text)
            if "Esc stop" in plain:
                poses.add(plain[2:5])
                if len(poses) == len(loading_frames("ascii")):
                    ready.set()
            return super().write(text)

    async with Presenter(output=AsciiOutput()).working():
        await asyncio.wait_for(ready.wait(), 3)
    assert poses == set(loading_frames("ascii"))


async def test_holds_and_questions_keep_one_still_label_until_work_resumes(monkeypatch):
    from gearfifth import presentation

    presenter = Presenter(output=TtyOutput())
    output = []
    asking = False
    ticks = 0

    def set_activity(text, graphic=""):
        output.append((SGR.sub("", text).strip(), graphic))

    presenter.screen = SimpleNamespace(asking=lambda: asking, set_activity=set_activity)

    async def tick(_delay):
        nonlocal ticks, asking
        ticks += 1
        if ticks == 1:
            presenter.event({"type": "task_held"})
        elif ticks == 4:
            presenter.event({"type": "task_resumed"})
            asking = True
        elif ticks == 7:
            asking = False
        elif ticks == 8:
            presenter.closed = True

    monkeypatch.setattr(presentation, "asyncio", SimpleNamespace(sleep=tick))
    await presenter._animate()
    assert len(output) == 4
    assert output[1:3] == [("Task held", ""), ("Waiting for your answer", "")]
    assert all(output[i][0][:3] in loading_frames() and "\n" not in output[i][0] for i in (0, 3))


def _rendered_pulse(rows):
    for y, row in enumerate(rows):
        mark = row[2:5]
        if mark in loading_frames() and row.startswith(f"  {mark}  "):
            return mark, y
    return None


def _assert_pulse_cleared(rows):
    assert _rendered_pulse(rows) is None


@pytest.mark.parametrize("plain", ["", "no_color"])
def test_main_pulse_stays_in_place_resizes_and_gives_way_to_scrollback(tmp_path, plain):
    from test_terminal_interactive import PtyClient, message_box, message_line, status_line
    from test_terminal_screen import LONG_DRIVER, displayed

    geometry = """
from pathlib import Path
from gearfifth.terminal_screen import TerminalScreen
start = TerminalScreen.__init__
def capture_layout(self, *args, **kwargs):
    start(self, *args, **kwargs)
    def remember(app):
        info = self.conversation.window.render_info
        if info:
            temp = Path("height.partial")
            temp.write_text(str(info.window_height))
            temp.replace("conversation-height")
    self.app.after_render += remember
TerminalScreen.__init__ = capture_layout
"""
    client = PtyClient(tmp_path, plain=plain, driver=geometry + LONG_DRIVER)
    try:
        client.resize(144, 28)
        client.until("Tab mode")
        _assert_pulse_cleared(client.screen())
        height_file = client.project / "conversation-height"
        client.until_condition(lambda: height_file.exists() and height_file.read_text())
        resting_height = int(height_file.read_text())
        client.send("slow\r")
        client.until("STREAM_READY")
        seen, positions = set(), set()

        def pulsing():
            rows = client.screen()
            hit = _rendered_pulse(rows)
            if hit:
                mark, y = hit
                row = rows[y]
                assert "Esc" not in row and "Esc stop" in status_line(rows)
                assert re.search(r" · \d+s\s*$", row)
                positions.add((y, row.index(row[7:].lstrip()), message_box(rows).message))
                seen.add(mark)
            return len(seen) == len(loading_frames())

        client.until_condition(pulsing)
        assert len(positions) == 1
        assert int(height_file.read_text()) == resting_height
        assert "Timeline" in displayed(client)
        if plain:
            assert not SGR.search(client.output.decode(errors="replace"))

        def compact(columns, height):
            rows = client.screen()
            if len(rows) != height or len(rows[0]) != columns:
                return False
            return _rendered_pulse(rows) and "Esc stop" in status_line(rows)

        for columns, height in [(39, 24), (80, 19)]:
            client.resize(columns, height)
            client.until_condition(lambda: compact(columns, height))
            assert _rendered_pulse(client.screen())[1] < message_box(client.screen()).top
        client.resize(40, 20)
        client.until_condition(lambda: _rendered_pulse(client.screen()))

        client.send("\x1b[5~")
        client.until_condition(lambda: "Reading earlier messages" in displayed(client))
        _assert_pulse_cleared(client.screen())
        client.send("\x1b[1;5F")
        client.until_condition(lambda: _rendered_pulse(client.screen()))
        client.send("\x03")
        client.until("cancelled")
        client.until_condition(lambda: "plan ›" in message_line(client.screen()))
        _assert_pulse_cleared(client.screen())
        client.send("/quit\r")
        client.until("Saved.")
        assert client.wait() == 0
    finally:
        client.close()


def test_main_working_line_pauses_at_an_approval(tmp_path):
    from test_terminal_interactive import PtyClient
    from test_terminal_screen import APPROVAL_DRIVER, box_open, decline, displayed

    client = PtyClient(tmp_path, driver=APPROVAL_DRIVER)
    try:
        client.resize(96, 25)
        client.until("Tab mode")
        client.send("Write the result\r")
        client.until("PREPARING_APPROVAL")
        client.until_condition(lambda: _rendered_pulse(client.screen()))
        (client.project / "ask").touch()
        box_open(client, "Create result.txt?")
        assert any(row.strip() == "Awaiting approval" for row in client.screen())
        _assert_pulse_cleared(client.screen())
        client.send("d")
        box_open(client, '"call": {', "d action")
        _assert_pulse_cleared(client.screen())
        decline(client)
        client.until("APPROVAL_TASK_FINISHED")
        client.until_condition(lambda: "build ›" in displayed(client))
        _assert_pulse_cleared(client.screen())
        assert not (client.project / "result.txt").exists()
    finally:
        client.close()


@pytest.mark.parametrize(
    "program,term",
    [("ghostty", "xterm-ghostty"), ("kitty", "xterm-kitty"), ("vscode", "xterm-256color")],
)
def test_busy_animation_is_only_terminal_text_even_when_images_are_supported(
    tmp_path, program, term
):
    from test_terminal_interactive import DRIVER, PtyClient, message_box, message_line

    driver = (
        f"import os\nos.environ.update(TERM_PROGRAM={program!r}, TERM={term!r}, COLORTERM='truecolor')\n"
        + DRIVER.replace(
            "        slow = ",
            '        while not Path("release-model").exists():\n'
            "            await asyncio.sleep(0.01)\n"
            "        slow = ",
        )
    )
    client = PtyClient(tmp_path, driver=driver)
    try:
        client.resize(92, 25)
        client.until("Tab mode")
        client.send("Read the sample\r")
        client.until("Waiting for the model")
        poses, positions = set(), set()

        def pulsing():
            rows = client.screen()
            hit = _rendered_pulse(rows)
            if hit:
                mark, y = hit
                assert re.fullmatch(r"Waiting for the model · \d+s", rows[y][7:].rstrip())
                poses.add(mark)
                positions.add((y, message_box(rows).message))
            return len(poses) == len(loading_frames())

        client.until_condition(pulsing)
        assert len(positions) == 1
        client.resize(39, 16)
        client.until_condition(
            lambda: len(client.screen()) == 16 and _rendered_pulse(client.screen())
        )
        client.send("Keep this draft")
        client.until_condition(lambda: "Keep this draft" in message_line(client.screen()))
        (client.project / "release-model").touch()
        client.until("NEXT_TASK_COMPLETED")
        client.until_condition(lambda: "plan › Keep this draft" in message_line(client.screen()))
        _assert_pulse_cleared(client.screen())
        client.send("\x03/quit\r")
        client.until("Saved.")
        assert client.wait() == 0
        wire = bytes(client.output)
        for protocol in (b"\x1b_G", b"\x1b]1337;File=", b"\x1bPq", "\U0010eeee".encode()):
            assert protocol not in wire
        journal = next((client.home / ".gearfifth/sessions").glob("*.jsonl")).read_text()
        assert not any(mark in journal for mark in loading_frames())
    finally:
        client.close()


@pytest.mark.parametrize("plain_mode", ["redirected", "no_color", "dumb", "json"])
def test_color_never_enters_plain_or_json_output(monkeypatch, plain_mode):
    monkeypatch.setenv("TERM", "dumb" if plain_mode == "dumb" else "xterm-256color")
    monkeypatch.delenv("NO_COLOR", raising=False)
    if plain_mode == "no_color":
        monkeypatch.setenv("NO_COLOR", "")
    output = io.StringIO() if plain_mode == "redirected" else TtyOutput()
    presenter = Presenter(json_mode=plain_mode == "json", output=output)
    presenter.event({"type": "assistant_delta", "text": '# Heading\n```python\nx = "yes"\n```'})
    presenter.flush_stream()
    assert "\x1b" not in output.getvalue()
    if plain_mode == "json":
        assert all(isinstance(json.loads(line), dict) for line in output.getvalue().splitlines())


def test_json_terminal_never_creates_interactive_controls(monkeypatch, tmp_path):
    monkeypatch.setattr("sys.stdin", TtyOutput())
    output = TtyOutput()
    monkeypatch.setattr("sys.stdout", output)
    terminal = Terminal(tmp_path, "plan", json_mode=True)
    assert not terminal.interactive and terminal.session is None
    assert output.getvalue() == ""


def rows_text(rows):
    return ["".join(part[1] for part in row) for row in rows]


def test_wrapping_breaks_between_words_with_a_hanging_indent_and_keeps_styles():
    line = [("class:a", "  commands receive 4 environment variables; "), ("class:b", "3 withheld")]
    starts = []
    rows = wrap_fragments(line, 30, starts=starts)
    assert rows_text(rows) == [
        "  commands receive 4",
        "    environment variables; 3",
        "    withheld",
    ]
    assert all(get_cwidth(text) <= 30 for text in rows_text(rows))
    assert rows[-1][-1] == ("class:b", "withheld")
    assert starts == [0, 21, 46]
    text = "".join(part[1] for part in line)
    assert [text[start:].split()[0] for start in starts] == ["commands", "environment", "withheld"]


def test_wrapping_breaks_long_paths_after_a_slash_and_wide_text_by_cells():
    path = "workspace /private/var/folders/xy/abcdefghijklmnop/T/project-folder"
    assert rows_text(wrap_fragments([("", path)], 40)) == [
        "workspace /private/var/folders/xy/",
        "  abcdefghijklmnop/T/project-folder",
    ]
    wide = wrap_fragments([("", "文書" * 30)], 21)
    assert all(get_cwidth(text) <= 21 for text in rows_text(wide))
    assert "".join(rows_text(wide)).replace(" ", "") == "文書" * 30
    assert wrap_fragments([("", "short")], 40) == [[("", "short")]]


# ------------------------------------------------------------------ light terminals

# A light terminal's background: white, or a near-white such as a paper theme's.
LIGHT_GROUNDS = ("#ffffff", "#f6f5f2")
STEPS = (0, 95, 135, 175, 215, 255)


def luminance(color):
    channels = [int(color[i : i + 2], 16) / 255 for i in (1, 3, 5)]
    linear = [c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4 for c in channels]
    return 0.2126 * linear[0] + 0.7152 * linear[1] + 0.0722 * linear[2]


def contrast(first, second):
    high, low = sorted((luminance(first), luminance(second)), reverse=True)
    return (high + 0.05) / (low + 0.05)


def xterm(index):
    if index >= 232:
        value = 8 + 10 * (index - 232)
        return f"#{value:02x}{value:02x}{value:02x}"
    index -= 16
    return "#" + "".join(f"{STEPS[part]:02x}" for part in (index // 36, index // 6 % 6, index % 6))


def foreground(style):
    """The text colour of an SGR role ("38;5;N") or a prompt_toolkit style, or None."""
    found = re.search(r"38;5;(\d+)", style)
    if found:
        return xterm(int(found.group(1)))
    words = [word for word in style.split() if word.startswith("#")]
    return words[0] if words else None


def background(style):
    words = [word[3:] for word in style.split() if word.startswith("bg:#")]
    return words[0] if words else None


def test_every_colour_of_the_light_palette_reads_on_white_and_near_white():
    from gearfifth.terminal_style import (
        DECORATIVE,
        DIM,
        LIGHT_COLORS,
        screen_styles,
        syntax_colors,
    )

    checked = []
    roles = {f"role {name}": code for name, code in LIGHT_COLORS.items()}
    roles |= {f"class {name}": style for name, style in screen_styles(light=True).items()}
    roles |= {f"code {name}": style for name, style in syntax_colors(light=True).items()}
    for name, style in roles.items():
        color = foreground(style)
        if color is None or name.split()[1] in DECORATIVE:
            continue  # bold, the terminal's own text colour, or a line that is only a shape
        need = 3.0 if name.split()[1] in DIM else 4.5
        grounds = [background(style)] if background(style) else LIGHT_GROUNDS
        for ground in grounds:
            assert contrast(color, ground) >= need, (name, color, ground, contrast(color, ground))
        checked.append(name)
    assert len(checked) > 40, checked


def test_the_dark_palette_and_no_colour_stay_as_they_were(monkeypatch):
    from gearfifth.terminal_style import COLORS, palette, screen_styles, styled

    monkeypatch.delenv("COLORFGBG", raising=False)
    assert palette() is COLORS
    assert COLORS["muted"] == "38;5;245" and COLORS["title"] == "1;38;5;153"
    dark = screen_styles(light=False)
    assert dark["approval-current"] == "bold #ffffff" and dark["composer"] == "#d6dde8"
    monkeypatch.setenv("COLORFGBG", "0;15")
    assert styled("x", "muted", False) == "x"


def test_a_light_terminal_gets_the_light_palette_everywhere_by_one_detection(monkeypatch):
    from gearfifth import terminal_diff, terminal_style

    monkeypatch.setenv("COLORFGBG", "0;15")
    assert terminal_diff.light_terminal is terminal_style.light_terminal
    assert (
        terminal_style.light_terminal() and terminal_style.palette() is terminal_style.LIGHT_COLORS
    )
    assert (
        terminal_style.styled("x", "muted", True)
        == f"\x1b[{terminal_style.LIGHT_COLORS['muted']}mx\x1b[0m"
    )
    monkeypatch.setenv("COLORFGBG", "15;0")
    assert not terminal_style.light_terminal()
