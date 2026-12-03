"""The approval box of the full-screen terminal, without a terminal: what it says for
each kind of action, its keys, the stray-key rule and its layout at several sizes.

The same box on a real terminal, with real keys, is in test_terminal_screen.py and
scripts/approval_cli.py.
"""

from pathlib import Path

import pytest
from prompt_toolkit.data_structures import Point
from prompt_toolkit.mouse_events import MouseButton, MouseEvent, MouseEventType
from prompt_toolkit.utils import get_cwidth

from gearfifth.terminal_approval import (
    IGNORED,
    AnswerGuard,
    ApprovalBox,
    ApprovalControl,
    approval_keys,
)

WORKSPACE = Path("/work/project")
LONG = (
    "echo '<!DOCTYPE html><html><body><div style=\"background:red; width:10px; height:10px; "
    "border-radius:50%\"></div></body></html>' > index.html"
)


def cells(row):
    return get_cwidth(row)


class Clock:
    def __init__(self):
        self.now = 100.0

    def __call__(self):
        return self.now


def shell(command, *, label=None, effect="", part=None, scopes=("once",), notes=()):
    request = {
        "action": {
            "call": {"name": "shell", "arguments": {"command": command}},
            "cwd": str(WORKSPACE),
            "summary": f"Run: {command}",
            "effects": ["execute"],
            "targets": [],
        },
        "scopes": list(scopes),
        "notes": list(notes),
    }
    if label:
        part = command if part is None else part
        reason = f"{effect}: {part}"
        request["classification"] = {
            "label": label,
            "reason": reason,
            "part": part,
            "effect": effect,
        }
    return request


def write(path, content, *, access="create", summary=None):
    target = str(WORKSPACE / path)
    return {
        "action": {
            "call": {"name": "write", "arguments": {"path": target, "content": content}},
            "cwd": str(WORKSPACE),
            "summary": summary or f"Write {path}",
            "effects": ["write"],
            "targets": [{"path": target, "access": access}],
        },
        "scopes": ["once", "session"],
    }


@pytest.fixture(autouse=True)
def dark_256_colour_terminal(monkeypatch):
    """A change's colours depend on what the terminal says it draws."""
    for name in ("COLORFGBG", "COLORTERM", "NO_COLOR"):
        monkeypatch.delenv(name, raising=False)


def text(box, columns=80, rows=24):
    return ["".join(part for _style, part in line) for line in box.render(columns, rows)]


def opened(request, clock=None, **options):
    """A box shown on screen long enough ago that a key may answer."""
    clock = clock or Clock()
    chosen = []
    box = ApprovalBox(request, WORKSPACE, on_choose=chosen.append, clock=clock, **options)
    box.render(80, 24)
    clock.now += 1
    return box, chosen, clock


DESTRUCTIVE = shell(LONG, label="destructive", effect="replaces the contents of an existing file")


def test_a_command_that_cannot_be_undone_names_its_kind_shows_it_whole_and_starts_on_no():
    box, chosen, _ = opened(DESTRUCTIVE)
    rows = text(box)
    # Between the message box's quiet lines, with no sides: the bulleted title at the
    # margin, the action two columns in, and the line of the checks at the question's.
    assert rows[0] == "  " + "─" * 76 and rows[-2] == "  " + "─" * 76
    assert rows[1].rstrip() == "  ● Run a command"
    assert rows[3].startswith("    echo '<!DOCTYPE html>")
    assert "  ✖ Cannot be undone: replaces the contents of an existing file" in "\n".join(rows)
    assert "│" not in "\n".join(rows) and "╭" not in "\n".join(rows)
    shown = " ".join(" ".join(row.strip(" │") for row in rows).split())
    assert LONG.replace(" ", "") in shown.replace(" ", "")  # every character, wrapped
    assert "Run this command?" in shown
    # There is no answer that remembers it, and a stray Enter declines.
    assert [row.strip(" │") for row in rows if ". " in row and ("Yes" in row or "No" in row)] == [
        "1. Yes",
        "❯ 2. No",
    ]
    assert all(cells(row) == 78 for row in rows[:-1]), rows
    # The key line is dim, under the lower line, at the margin where the text starts.
    assert rows[-1].startswith("  ↑↓ move · Enter choose") and cells(rows[-1]) <= 78
    box.press("enter")
    assert chosen == ["n"]


def test_an_ordinary_action_starts_on_yes_and_offers_the_same_scope_as_s():
    box, chosen, _ = opened(shell("ls -la", scopes=("once", "session")))
    rows = "\n".join(text(box))
    assert "❯ 1. Yes" in rows
    # The app's answers, in the same words, chosen with the same letters.
    assert "2. Yes, for this session" in rows and "\n    3. No" in rows
    assert "y s n answer" in rows
    box.press("enter")
    assert chosen == ["y"]


def test_up_and_down_stop_at_the_ends_and_numbers_and_letters_choose_at_once():
    request = shell("ls", scopes=("once", "session"))
    box, chosen, _ = opened(request)
    box.move(-1)
    assert box.cursor == 0
    for _ in range(5):
        box.move(1)
    assert box.cursor == 2
    box.move(-1)
    box.press("enter")
    assert chosen == ["s"]
    for key, expected in (("1", "y"), ("2", "s"), ("3", "n"), ("y", "y"), ("s", "s"), ("n", "n")):
        box, chosen, _ = opened(request)
        box.press(key)
        assert chosen == [expected], key
    # Without a remembered answer s and 3 choose nothing.
    box, chosen, clock = opened(shell("rm -rf build", label="destructive", effect="deletes files"))
    box.press("s")
    clock.now += 1
    box.press("3")
    assert chosen == [] and not box.notice


def test_a_key_pressed_as_the_box_appears_is_ignored_and_says_so_once():
    clock = Clock()
    chosen = []
    box = ApprovalBox(shell("ls"), WORKSPACE, on_choose=chosen.append, clock=clock)
    box.press("enter")  # before the box was drawn
    assert chosen == [] and box.notice
    assert IGNORED in " ".join(" ".join(row.strip(" │") for row in text(box)).split())
    clock.now += 0.2  # drawn 0.2 s ago
    box.press("1")
    clock.now += 0.2  # 0.4 s after it was drawn, but within 0.15 s of nothing: allowed
    box.press("1")
    assert chosen == ["y"]


def test_a_held_key_a_burst_and_a_paste_never_answer():
    clock = Clock()
    chosen = []
    box = ApprovalBox(shell("ls"), WORKSPACE, on_choose=chosen.append, clock=clock)
    box.render(80, 24)
    for _ in range(40):  # held down as the box appeared, it repeats every 30 ms
        box.press("enter")
        clock.now += 0.03
    assert chosen == []
    clock.now += 0.5
    box.guard.ignore()  # a paste
    clock.now += 0.1
    box.press("y")
    assert chosen == []
    clock.now += 0.2
    box.press("y")
    assert chosen == ["y"]


def reader(keys, clock):
    """``read(*keys, pause=0)``: keys read together and handled by the bindings ``keys``,
    each with the rest still waiting behind it, as prompt_toolkit does before the loop
    goes on; ``pause`` passes while each is handled."""
    import asyncio
    from collections import deque
    from types import SimpleNamespace

    from prompt_toolkit.key_binding.key_processor import KeyPress

    waiting = deque()

    async def read(*typed, pause=0.0):
        waiting.extend(KeyPress(key) for key in typed)
        while waiting:
            press = waiting.popleft()
            binding = [b for b in keys.get_bindings_for_keys((press.key,)) if b.filter()][-1]
            processor = SimpleNamespace(input_queue=waiting)
            event = SimpleNamespace(key_sequence=[press], data=press.data, key_processor=processor)
            binding.handler(event)
            clock.now += pause
        await asyncio.sleep(0)

    return read


async def test_a_held_key_read_together_after_a_pause_never_answers():
    """While Gear Fifth is busy, a held key's repeats wait and are then read together:
    they continue the repeats it ignored, and none of them answers, also when Gear
    Fifth pauses between them. A key on its own after the quiet time answers."""
    clock = Clock()
    chosen = []
    box = ApprovalBox(shell("ls"), WORKSPACE, on_choose=chosen.append, clock=clock)
    box.render(80, 24)
    read = reader(approval_keys(box), clock)
    for _ in range(20):  # held down as the box appeared, it repeats every 30 ms
        await read("1")
        clock.now += 0.03
    clock.now += 0.3  # busy for 0.3 s
    await read("1", "1", "1", "1", "1")
    clock.now += 0.03
    await read("1", "1", pause=0.2)  # paused while handling them
    assert chosen == [] and box.notice
    clock.now += 0.2
    await read("1")
    assert chosen == ["y"]


async def test_a_quick_double_press_read_together_answers_with_its_first_key():
    """Read together after a quiet time, the first key answers; the box closes with it,
    so the second goes to the composer (test_answer_words)."""
    box, chosen, clock = opened(shell("ls"))
    await reader(approval_keys(box), clock)("y", "y")
    assert chosen == ["y"]


async def test_a_letter_answers_a_one_key_question_of_the_full_screen(tmp_path):
    """Terminal.ask_key on the full screen, as docs mode's index question: n answers it
    (prompt_toolkit hands a Keys.Any binding the key that was typed); a paste does not."""
    import asyncio

    from prompt_toolkit.keys import Keys

    from gearfifth.terminal import AnswerGate, Terminal

    clock = Clock()
    ui = Terminal(tmp_path, "build")
    ui._answer_gate = AnswerGate(clock)
    answered = asyncio.get_running_loop().create_future()
    ui._screen_question = answered, {"enter": "yes", "n": "no"}, []
    clock.now += 1
    read = reader(ui._keys(), clock)
    await read(Keys.BracketedPaste)
    assert not answered.done()
    clock.now += 1
    await read("n")
    assert answered.result() == "no"


async def test_the_terminal_s_other_one_key_questions_keep_the_same_rule(tmp_path):
    """A one-key question of the full-screen view (Terminal.ask_key): a held key read
    together after a pause answers nothing; a key on its own after the quiet time does."""
    import asyncio

    from gearfifth.terminal import AnswerGate, Terminal

    clock = Clock()
    ui = Terminal(tmp_path, "build")
    ui._answer_gate = AnswerGate(clock)
    answered = asyncio.get_running_loop().create_future()
    ui._screen_question = answered, {"y": "yes", "n": "no"}, []
    read = reader(ui._keys(), clock)
    for _ in range(20):  # held down as the question appeared
        await read("y")
        clock.now += 0.03
    clock.now += 0.3  # busy for 0.3 s
    await read("y", "y", "y", "y", "y")
    clock.now += 0.03
    await read("y", "y", pause=0.2)
    assert not answered.done()
    clock.now += 0.2
    await read("y")
    assert answered.result() == "yes"


async def test_a_list_that_a_key_chooses_from_keeps_the_same_rule():
    """The /model list, whose digits choose, and lists with a key for each answer: a held
    key read together after a pause chooses nothing; a key on its own after the quiet
    time does, and so does Enter."""
    from prompt_toolkit.keys import Keys

    from gearfifth.terminal_picker import Choice, Picker, picker_keys

    for typed, value in (("2", "b"), ("n", "no")):
        clock = Clock()
        if typed == "2":
            picker = Picker("Models", [Choice("a", "a"), Choice("b", "b")], numbered=True)
        else:
            choices = [Choice("no", "n  No"), Choice("yes", "y  Yes")]
            picker = Picker("Sign in?", choices, shortcuts={"y": "yes", "n": "no"})
        chosen = []
        picker.on_close = chosen.append
        picker.guard = AnswerGuard(clock)  # as Terminal.choose opens it
        picker.guard.shown()
        read = reader(picker_keys(picker), clock)
        for _ in range(20):  # held down as the list opened
            await read(typed)
            clock.now += 0.03
        clock.now += 0.3  # busy for 0.3 s
        await read(typed, typed, typed, typed, typed)
        clock.now += 0.03
        await read(typed, typed, pause=0.2)
        assert chosen == [] and picker.text == "", typed
        clock.now += 0.2
        await read(typed)
        assert chosen == [value], typed
    # Enter, as the list opens and a moment later.
    clock, chosen = Clock(), []
    picker = Picker("Models", [Choice("a", "a"), Choice("b", "b")], numbered=True)
    picker.on_close = chosen.append
    picker.guard = AnswerGuard(clock)
    picker.guard.shown()
    read = reader(picker_keys(picker), clock)
    await read(Keys.ControlM)
    assert chosen == []
    clock.now += 1
    await read(Keys.ControlM)
    assert chosen == ["a"]


async def test_the_plain_view_reads_keys_by_the_same_rule():
    """The plain view's one-key questions and the home-folder question read keys with
    read_keys: a held key whose repeats come in together after a pause answers
    nothing, also when Gear Fifth pauses between them."""
    from gearfifth.terminal import AnswerGate, read_keys

    clock = Clock()
    gate = AnswerGate(clock)
    reads = [(0.03, b"y")] * 20 + [(0.3, b"yyyyy"), (0.03, b"yy"), (0.2, b"y")]
    answered, paused = [], []

    class Reader:
        async def read(self):
            if not reads:
                return b""
            wait, data = reads.pop(0)
            clock.now += wait
            return data

    def keypress(key):
        if len(reads) == 1 and not paused:  # handling the read of two keys
            paused.append(True)
            clock.now += 0.2
        if gate.allows():
            answered.append(len(reads))
            return True
        answered.append(None)
        return False

    assert await read_keys(Reader(), keypress, gate)
    assert answered[-1] == 0 and answered.count(None) == len(answered) - 1


def test_the_rest_of_a_word_typed_at_the_question_before_answers_nothing():
    """yes typed at the question before: its y answered that one, and its s and Enter
    reach this box once it has been read. They choose nothing; a key after them does."""
    from types import SimpleNamespace

    from prompt_toolkit.key_binding.key_processor import KeyPress
    from prompt_toolkit.keys import Keys

    from gearfifth.terminal_approval import approval_keys

    box, chosen, _ = opened(shell("ls", scopes=("once", "session")))
    rest = ["s", "\r"]
    box.drops = lambda key: bool(rest) and key == rest[0] and bool(rest.pop(0))
    keys = approval_keys(box)

    def press(key):
        binding = [b for b in keys.get_bindings_for_keys((key,)) if b.filter()][-1]
        processor = SimpleNamespace(input_queue=())  # read on its own
        binding.handler(SimpleNamespace(key_sequence=[KeyPress(key)], key_processor=processor))

    press("s")
    press(Keys.ControlM)
    assert chosen == [] and not box.notice and not rest
    press("n")
    assert chosen == ["n"]


def test_the_guard_on_its_own():
    clock = Clock()
    guard = AnswerGuard(clock)
    assert not guard.accept()
    guard.shown()
    clock.now += AnswerGuard.SETTLE - 0.01
    assert not guard.accept()
    clock.now += 0.1
    assert not guard.accept()  # within QUIET of the press just ignored
    clock.now += AnswerGuard.QUIET + 0.01
    assert guard.accept()


def test_strict_mode_asks_again_in_a_second_box_that_starts_on_no():
    request = {**DESTRUCTIVE, "confirm": True}
    request["reason"] = "Are you sure? rm -rf build deletes files, and Gear Fifth cannot undo it."
    box, chosen, _ = opened(request)
    rows = text(box)
    assert rows[0].startswith("  ──")
    assert rows[1].rstrip() == "  ● Run a command · strict checks"
    joined = "\n".join(rows)
    words = " ".join(" ".join(row.strip(" │") for row in rows).split())
    assert "Are you sure? rm -rf build deletes files, and Gear Fifth cannot undo it." in words
    assert "❯ 1. No" in joined and "  2. Yes, run it" in joined
    box.press("enter")
    assert chosen == ["n"]
    box, chosen, _ = opened(request)
    box.press("2")
    assert chosen == ["y"]


def test_a_command_the_rules_cannot_read_is_neutral_and_starts_on_no():
    request = shell(
        "./deploy.sh",
        label="unknown",
        effect="runs a shell script the rules cannot read",
        notes=["Could not be checked: runs a shell script the rules cannot read: ./deploy.sh"],
    )
    box, _, _ = opened(request)
    rows = "\n".join(text(box))
    assert "? Could not be checked: runs a shell script the rules cannot read" in rows
    assert (
        "Could not be checked: runs a shell script the rules cannot read: ./deploy.sh" not in rows
    )
    assert "❯ 2. No" in rows


def test_a_deletion_undo_can_put_back_is_calm_and_starts_on_yes():
    request = shell(
        "rm notes.txt",
        label="change",
        effect="deletes files that /undo can put back",
        notes=["Deletes files that /undo can put back: rm notes.txt"],
        scopes=("once", "session"),
    )
    rows = "\n".join(text(opened(request)[0]))
    assert "↺ Can be put back with /undo: deletes files" in rows
    assert "Deletes files that /undo" not in rows and "❯ 1. Yes" in rows


def test_a_file_change_is_a_numbered_diff_and_a_new_file_its_first_lines():
    diff = (
        "Edit index.html\n--- index.html\n+++ index.html\n@@ -9,3 +9,3 @@\n <head>\n"
        '-<body>\n+<body class="page">\n </html>\n'
    )
    box, _, _ = opened(write("index.html", "", access="modify", summary=diff))
    rows = [row.strip(" │").rstrip() for row in text(box)]
    assert rows[0].startswith("──") and rows[1] == "● Change a file"
    # The diff's header row, then two number columns, the sign and the code.
    head = next(i for i, row in enumerate(rows) if row.strip().startswith("index.html"))
    assert rows[head].strip().endswith("+1 −1")
    assert [row.strip() for row in rows[head + 1 : head + 6]] == [
        "⋯ 8 unchanged lines",
        "9  9   <head>",
        "▎10    − <body>",
        '▎   10 + <body class="page">',
        "11 11   </html>",
    ]
    assert "Make this change to index.html?" in "\n".join(rows)
    content = "".join(f"line {n}\n" for n in range(1, 31))
    summary = "Write red-ball.html\n--- red-ball.html\n+++ red-ball.html\n@@ -0,0 +1,30 @@\n"
    summary += "".join(f"+line {n}\n" for n in range(1, 31))
    box, _, _ = opened(write("red-ball.html", content, summary=summary))
    rows = [row.strip(" │") for row in text(box, 200, 50)]
    rows = [row.strip() for row in rows]
    assert rows[0].startswith("──") and rows[1] == "● Create a file"
    # A new file's rows, every one of them: the box scrolls.
    assert any(row.startswith("red-ball.html") and row.endswith("New +30 −0") for row in rows)
    assert "▎    1 + line 1" in rows and "▎   30 + line 30" in rows
    assert "Create red-ball.html?" in "\n".join(rows)


@pytest.mark.parametrize("columns,rows", [(80, 24), (200, 50), (50, 14), (60, 13), (40, 10)])
def test_the_question_and_its_answers_always_fit(columns, rows):
    command = "\n".join(f"echo line {n}" for n in range(200))
    box, _, _ = opened(shell(command, label="destructive", effect="deletes files", part="rm x"))
    lines = text(box, columns, rows)
    assert len(lines) <= box.limit(rows)
    joined = "\n".join(lines)
    assert "Run this command?" in joined and "❯ 2. No" in joined
    assert "Esc" in lines[-1]
    framed = columns >= 60 and rows >= 14
    assert set(lines[0].strip()) == {"─"} if framed else "─" not in lines[0]
    if framed:
        assert lines[1].strip(" │").startswith("● Run a command")
    assert all(cells(line) <= columns for line in lines)
    if framed:
        assert "↓ " in joined and "more lines · PgDn" in joined


def test_a_long_command_scrolls_inside_the_box_and_d_shows_the_exact_action():
    command = "\n".join(f"echo line {n}" for n in range(60))
    box, chosen, _ = opened(shell(command))
    first = "\n".join(text(box))
    assert "echo line 0" in first and "echo line 59" not in first
    for _ in range(20):
        box.page(1)
    last = "\n".join(text(box))
    assert "echo line 59" in last and "↑ " in last and "PgUp" in last
    box.toggle_details()
    details = "\n".join(text(box))
    assert '"call": {' in details and "d action" in details
    box.toggle_details()
    assert "d details" in "\n".join(text(box))
    assert chosen == []


def test_a_click_never_chooses_and_the_wheel_scrolls():
    command = "\n".join(f"echo line {n}" for n in range(60))
    box, chosen, _ = opened(shell(command))
    control = ApprovalControl(box, lambda: (80, 24))
    for kind in (MouseEventType.MOUSE_DOWN, MouseEventType.MOUSE_UP):
        event = MouseEvent(Point(x=6, y=20), kind, MouseButton.LEFT, frozenset())
        assert control.mouse_handler(event) is None
    wheel = MouseEvent(Point(x=6, y=5), MouseEventType.SCROLL_DOWN, MouseButton.NONE, frozenset())
    control.mouse_handler(wheel)
    assert box.scroll > 0 and chosen == []


@pytest.mark.parametrize(
    "request_, title, question",
    [
        (
            {
                "action": {
                    "call": {"name": "web_fetch", "arguments": {"url": "https://a.test/x"}},
                    "summary": "Fetch https://a.test/x\nGET only.\ns allows any page on https://a.test until exit.",
                },
                "scopes": ["once", "session"],
            },
            "Fetch from the web",
            "Fetch this page?",
        ),
        (
            {
                "action": {
                    "call": {
                        "name": "mcp",
                        "arguments": {"server": "docs", "operation": "call", "tool": "search"},
                    },
                    "summary": "MCP docs · call search (external service)\n{}",
                }
            },
            "Use a tool of docs",
            "Use search?",
        ),
        (
            {
                "action": {
                    "call": {"name": "background", "arguments": {"command": "npm run dev"}},
                    "summary": "Background · continues after you leave · stop with /jobs\nRun: npm run dev",
                }
            },
            "Run a command in the background",
            "Run this command in the background?",
        ),
        (
            {
                "action": {
                    "call": {"name": "job_stop", "arguments": {"id": "j1"}},
                    "summary": "Stop background command",
                }
            },
            "Stop a background command",
            "Stop it?",
        ),
        (
            {
                "action": {
                    "call": {"name": "hook:format", "arguments": {}},
                    "summary": "Hook format (after_tool) for edit: ruff",
                }
            },
            "Run a hook",
            "Run this hook?",
        ),
    ],
)
def test_each_kind_has_its_title_and_question(request_, title, question):
    joined = "\n".join(text(opened(request_)[0]))
    assert f"\n  ● {title}" in joined and question in joined
    if "web_fetch" in str(request_):
        assert "2. Yes, allow any page on https://a.test for this session" in joined


def test_the_bullet_is_red_only_for_what_cannot_be_undone_and_the_strict_second_box():
    def bullet(request):
        box = opened(request)[0]
        title = box.render(80, 24)[1]
        return next(style for style, part in title if part == "● ")

    assert bullet(DESTRUCTIVE) == "class:approval-danger"
    assert bullet({**DESTRUCTIVE, "confirm": True}) == "class:approval-danger"
    assert bullet(shell("ls")) == "class:approval-title"


def test_the_box_sits_between_the_message_box_lines_with_its_dim_key_line_under_them():
    box = opened(shell("ls -la", scopes=("once", "session")))[0]
    lines = box.render(120, 40)
    rows = ["".join(part for _style, part in line) for line in lines]
    assert rows[0] == "  " + "─" * 116 and rows[-2] == "  " + "─" * 116
    # No sides: the title and the question at the margin, the action two columns in.
    assert rows[1].startswith("  ● Run a command") and rows[3].startswith("    ls -la ")
    answers = [row for row in rows if ". " in row and ("Yes" in row or "No" in row)]
    assert answers[0].startswith("  ❯ 1. Yes") and answers[-1].rstrip() == "    3. No"
    assert rows[-1].startswith("  ↑↓ move") and all(
        style == "class:approval-keys" for style, part in lines[-1] if part.strip()
    )
    # Every framed row spans the frame; the key line is the only one outside it.
    assert all(get_cwidth(row) == 118 for row in rows[:-1])


def test_a_changed_line_marks_its_changed_words_as_the_steps_do():
    diff = "Edit calc.py\n--- calc.py\n+++ calc.py\n@@ -1 +1 @@\n-total = a - b\n+total = a + b\n"
    box, _, _ = opened(write("calc.py", "", access="modify", summary=diff))
    lines = box.render(80, 24)
    texts = ["".join(p[1] for p in line).strip(" │") for line in lines]
    # The diff's header row, then the rows as an edit step draws them.
    assert any(text.startswith("calc.py") and text.endswith("+1 −1") for text in texts), texts

    def cells(text):
        for line in lines:
            row = [(style, character) for style, part in line for character in part]
            if text in "".join(character for _, character in row):
                return row
        raise AssertionError(text)

    def ground(row, text, offset=0):
        at = "".join(character for _, character in row).index(text) + offset
        return next((word for word in row[at][0].split() if word.startswith("bg:")), "")

    removed, added = cells("1    − total = a - b"), cells("1 + total = a + b")
    # The row on its band, the word that changed on a stronger one.
    assert ground(added, "total") and ground(added, "total") != ground(added, "+ b")
    assert ground(removed, "total") != ground(removed, "- b")
