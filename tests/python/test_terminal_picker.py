"""The list a terminal command opens to choose one row: keys, filter, groups and layout."""

import pytest
from prompt_toolkit.utils import get_cwidth

from gearfifth.terminal_picker import MAX_FILTER, Choice, Picker


def models(*names, group=""):
    return [Choice(name, name, group=group) for name in names]


def text(line):
    return "".join(part[1] for part in line)


def shown(picker, width=80, height=24):
    lines, _cursor = picker.render(width, height)
    return [text(line).rstrip() for line in lines]


def chosen_after(picker, action):
    results = []
    picker.on_close = results.append
    action()
    return results


def test_the_cursor_starts_on_the_current_row_and_up_and_down_wrap_at_the_ends():
    picker = Picker("Choose", models("a", "b", "c"), current="b")
    assert picker.chosen() == "b"
    picker.move(1)
    picker.move(1)
    assert picker.chosen() == "a"  # Down from the last row wraps to the first.
    picker.move(-1)
    assert picker.chosen() == "c"  # Up from the first row wraps to the last.
    picker.first()
    assert picker.chosen() == "a"
    picker.last()
    assert picker.chosen() == "c"
    assert chosen_after(picker, picker.choose) == ["c"]
    assert picker.closed


def test_page_keys_move_by_the_rows_drawn_and_stop_at_the_ends():
    picker = Picker("Choose", models(*[f"m{i:02d}" for i in range(50)]))
    shown(picker, 80, 13)  # 10 rows of the list, after the title, filter and key lines.
    assert picker.page_size == 10
    picker.page(1)
    assert picker.chosen() == "m09"
    picker.page(1)
    picker.page(1)
    picker.page(1)
    picker.page(1)
    picker.page(1)
    assert picker.chosen() == "m49"  # No wrap: the last row.
    picker.page(-1)
    assert picker.chosen() == "m40"
    for _ in range(10):
        picker.page(-1)
    assert picker.chosen() == "m00"
    # The cursor's row is always among the rows drawn.
    for step in (7, 19, 33, 49):
        picker.first()
        picker.move(step)
        assert any(line.startswith("  ❯ " + picker.chosen()) for line in shown(picker, 80, 13))


def test_typing_narrows_by_any_part_of_the_name_and_backspace_widens_again():
    picker = Picker(
        "Choose",
        models("vendor/Alpha-7b", "vendor/beta-70b", "other/alpha-1"),
        current="other/alpha-1",
    )
    picker.type("ALPHA")
    assert [row[1].value for row in picker.rows] == ["vendor/Alpha-7b", "other/alpha-1"]
    assert picker.chosen() == "vendor/Alpha-7b"  # The first match.
    picker.type("-7")
    assert [row[1].value for row in picker.rows] == ["vendor/Alpha-7b"]
    assert "1 of 3" in shown(picker)[0]
    for _ in "ALPHA-7":
        picker.backspace()
    assert picker.text == "" and len(picker.rows) == 3
    assert picker.chosen() == "other/alpha-1"  # Back on the current row.
    picker.backspace()  # Nothing left to remove.
    assert picker.text == ""


def test_with_nothing_matching_enter_takes_the_typed_name_only_when_offered():
    offered = Picker("Choose", models("a"), typed='Use "{}" as the exact name')
    offered.type("  custom/model-x ")
    assert shown(offered)[2].startswith('  ❯ Use "custom/model-x" as the exact name')
    assert chosen_after(offered, offered.choose) == ["custom/model-x"]

    plain = Picker("Choose", models("a"))
    plain.type("zzz")
    assert 'Nothing matches "zzz".' in "\n".join(shown(plain))
    assert chosen_after(plain, plain.choose) == [] and not plain.closed
    assert chosen_after(plain, plain.cancel) == [None]


def test_the_filter_takes_one_line_of_printable_text_up_to_its_limit():
    picker = Picker("Choose", models("a"))
    picker.type("ab\x1b[2Jc\x07")
    assert picker.text == "ab[2Jc"
    picker.backspace()
    picker.type("first line\nsecond line")
    assert picker.text == "ab[2Jfirst line"
    picker.type("x" * 1000)
    assert len(picker.text) == MAX_FILTER


def test_groups_get_headings_only_when_rows_of_more_than_one_exist():
    one = Picker("Choose", models("a", "b", group="local"), groups={"local": "local server"})
    assert "local server" not in "\n".join(shown(one))
    picker = Picker(
        "Choose",
        models("hosted/x", group="hosted") + models("local/a", "local/b", group="local"),
        groups={"local": "local · at 127.0.0.1", "hosted": "hosted · at a service"},
        current="local/b",
    )
    lines = [line.rstrip(" ─") for line in shown(picker)]
    # Groups are listed in the order given, each under its heading and a thin rule.
    assert shown(picker)[2].endswith("127.0.0.1 " + "─" * 55)
    assert lines[2:7] == [
        "  local · at 127.0.0.1",
        "    local/a",
        "  ❯ local/b",
        "  hosted · at a service",
        "    hosted/x",
    ]
    picker.move(1)
    assert picker.chosen() == "hosted/x"  # A heading is never the cursor's row.
    picker.move(1)
    assert picker.chosen() == "local/a"
    picker.type("host")
    assert [kind for kind, _ in picker.rows] == ["heading", "choice"]


def test_new_rows_keep_the_cursor_on_its_row_and_a_value_is_listed_once():
    picker = Picker("Choose", models("b"), current="b")
    picker.set_choices(models("a", "b", "b", "c"))
    assert [row[1].value for row in picker.rows] == ["a", "b", "c"]
    assert picker.chosen() == "b"
    picker.move(1)
    picker.set_choices(models("c", "d"))
    assert picker.chosen() == "c"
    picker.set_choices(models("d"))
    assert picker.chosen() == "d"  # The row went: the first row.


def test_text_from_a_server_is_shown_as_one_line_without_control_characters():
    picker = Picker("Choose", [Choice("x\x1b[31m", "odd\x1b[2J\nname" + chr(0x202E), ("ctx\x07",))])
    line = shown(picker)[2]
    assert "\x1b" not in line and "\n" not in line and chr(0x202E) not in line
    assert "odd\\x1b[2J name\\u{202e}" in line and "ctx\\x07" in line
    assert chosen_after(picker, picker.choose) == ["x\x1b[31m"]  # The value is kept as given.


@pytest.mark.parametrize("width", [40, 80, 120, 220])
@pytest.mark.parametrize("height", [3, 5, 8, 16, 40])
def test_every_line_fits_and_the_key_line_is_always_the_last(width, height):
    names = [f"provider-{i}/" + "long-model-name-" * (i % 6) + f"{i}" for i in range(300)]
    picker = Picker(
        "Choose a model",
        [Choice(name, name, ("131072 tokens", "loaded", "chat only"), "a") for name in names],
        current=names[150],
    )
    picker.set_status(
        [("muted", "Fetching the model list from hosted…"), ("warning", "local: " + "word " * 40)]
    )
    for action in (lambda: None, lambda: picker.type("name-"), lambda: picker.move(37)):
        action()
        lines, cursor = picker.render(width, height)
        rendered = [text(line) for line in lines]
        assert len(rendered) <= max(height, 3)
        assert all(get_cwidth(line) <= width - 2 for line in rendered), rendered
        assert "Enter choose" in rendered[-1] and "Esc close" in rendered[-1]
        assert any(line.startswith("  Filter: ") for line in rendered)
        assert any(line.startswith("  ❯ ") for line in rendered), rendered
        assert rendered[cursor.y].startswith("  Filter: ")


def test_details_drop_from_the_least_important_and_current_stays():
    picker = Picker(
        "Choose",
        [Choice("m", "local/a-fairly-long-model", ("131072 tokens", "loaded", "current"))],
    )
    wide, narrow = shown(picker, 120)[2], shown(picker, 50)[2]
    assert wide == "  ❯ local/a-fairly-long-model   131072 tokens · loaded · current"
    assert "tokens" not in narrow and narrow.rstrip().endswith("loaded · current")
    assert shown(picker, 36)[2].rstrip().endswith("current")


def test_a_numbered_list_chooses_a_row_by_its_digit_while_the_filter_is_empty():
    picker = Picker("Choose", models(*[f"m{i:02d}" for i in range(12)]), numbered=True)
    lines = shown(picker, 80, 30)
    # "❯" marks the current row and a number with a dot each row a digit chooses.
    assert lines[2] == "  ❯ 1. m00" and lines[10] == "    9. m08" and lines[11] == "       m09"
    assert "1-9 pick" in lines[-1] and "type to narrow" in lines[-1]
    few = Picker("Choose", models("a", "b"), numbered=True)
    assert chosen_after(few, lambda: few.key("7")) == [] and few.text == ""  # No row 7.
    assert chosen_after(picker, lambda: picker.key("3")) == ["m02"]
    typed = Picker("Choose", models("model-1", "model-37", "model-370"), numbered=True)
    typed.key("-")
    typed.key("3")  # With text typed, a digit narrows the list.
    assert typed.text == "-3" and [row[1].value for row in typed.rows] == ["model-37", "model-370"]
    assert "1-9" not in shown(typed)[-1] and shown(typed)[2] == "  ❯    model-37"


def test_a_typed_hint_keeps_the_typed_name_as_the_last_row_always():
    picker = Picker(
        "Choose",
        models("gpt-4o-mini", "other"),
        typed='Use "{}" as the exact name',
        typed_hint="Type a model name to use one not listed",
    )
    picker.last()
    assert shown(picker)[-2].startswith("  ❯ Type a model name to use one not listed")
    assert chosen_after(picker, picker.choose) == [] and not picker.closed
    picker.type("gpt-4o")
    # A row matches, and the exact name typed can still be chosen.
    assert [kind for kind, _ in picker.rows] == ["choice", "typed"]
    assert picker.chosen() == "gpt-4o-mini"
    picker.last()
    assert chosen_after(picker, picker.choose) == ["gpt-4o"]


def test_sections_below_the_rows_cannot_be_chosen_and_hidden_rows_are_counted():
    picker = Picker("Choose", models(*[f"m{i:02d}" for i in range(40)]))
    picker.set_sections([("Roles", ["planner   local/big", "reviewer  local/small"])])
    lines = shown(picker, 80, 12)
    assert lines[-1].endswith("↓ 33 more")  # 31 rows and the section's 2 lines.
    picker.last()
    picker.move(1)
    assert picker.chosen() == "m00"  # The section's lines are never the cursor's row.
    picker.last()
    # On the last row, the section below it comes into view.
    lines = shown(picker, 80, 12)
    assert lines[-5].startswith("  ❯ m39") and lines[-4].startswith("  Roles ─")
    assert lines[-3:-1] == ["    planner   local/big", "    reviewer  local/small"]
    assert lines[-1].endswith("↑ 34 more")
    picker.type("m3")
    assert "Roles" not in "\n".join(shown(picker, 80, 30))


def test_rows_that_arrive_or_go_keep_the_cursor_s_row_where_it_is_on_screen():
    picker = Picker("Choose", models(*[f"m{i:02d}" for i in range(30)]))
    picker.first()
    picker.move(12)
    before = shown(picker, 80, 12)
    row = next(index for index, line in enumerate(before) if line.startswith("  ❯ "))
    # Three rows arrive above the cursor's and one below it goes.
    picker.set_choices(models("a0", "a1", "a2", *[f"m{i:02d}" for i in range(29)]))
    after = shown(picker, 80, 12)
    assert picker.chosen() == "m12" and after[row].startswith("  ❯ m12")


def test_pinned_lines_stay_under_the_filter_while_the_rows_scroll():
    from gearfifth.model_setup import Installed, more_models_lines

    picker = Picker("Choose", models(*[f"m{i:02d}" for i in range(40)]))
    one = [Installed("ollama", "Ollama", "ollama", "ollama serve")]
    picker.set_pinned(more_models_lines(one))
    picker.last()
    lines = shown(picker, 80, 16)
    assert lines[2] == "  Ollama is installed but not running. Start it with: ollama serve"
    assert lines[-2].startswith("  ❯ m39") and len(lines) == 16
    three = one + [
        Installed("lmstudio", "LM Studio", "lms", "lms server start"),
        Installed("vllm", "vLLM", "vllm", "vllm serve MODEL"),
    ]
    assert more_models_lines(three) == [
        "Ollama, LM Studio and vLLM are installed but not running; see gearfifth models."
    ]
    assert len(more_models_lines(three[:2])) == 2
    # Never more than two pinned rows; the list keeps at least one row.
    picker.set_pinned(["a", "b", "c"])
    assert picker.pinned == ["a", "b"]
    lines = shown(picker, 80, 5)
    assert lines[-1].startswith("  ↑↓") and any(line.startswith("  ❯ ") for line in lines)


def test_a_key_that_comes_as_the_list_opens_chooses_nothing(monkeypatch):
    """Keys typed ahead into the /model menu, or held or doubled, do not choose a row: the
    stray-key rule of a question (terminal_approval.AnswerGuard), set by Terminal.choose."""
    from gearfifth.terminal_approval import AnswerGuard
    from gearfifth.terminal_picker import Choice, Picker

    now = [100.0]
    chosen = []
    picker = Picker("Models", [Choice("a", "a"), Choice("b", "b")], numbered=True)
    assert picker.answers_on_key and not Picker("Plain", [Choice("a", "a")]).answers_on_key
    picker.on_close = chosen.append
    picker.guard = AnswerGuard(lambda: now[0])
    picker.guard.shown()
    picker.key("2")
    picker.choose()
    assert chosen == [] and picker.text == ""  # ignored, and not typed into the filter
    now[0] += 1
    picker.key("2")
    assert chosen == ["b"]


def test_rows_mark_the_current_one_and_keep_names_plain_and_details_dim():
    picker = Picker(
        "Choose",
        [Choice("a", "local/a", ("32K context", "in use")), Choice("b", "local/b", ("chat only",))],
        numbered=True,
    )
    lines = picker.render(80, 12)[0]
    rows = ["".join(part for _style, part in line) for line in lines]
    current = next(i for i, row in enumerate(rows) if row.startswith("  ❯ 1. local/a"))
    assert rows[current + 1].startswith("    2. local/b")
    # The current row's name is highlighted; every row's details are dim, and the
    # names of the other rows keep the text colour.
    styles = {part.strip(): style for style, part in lines[current] if part.strip()}
    assert styles["❯ 1. local/a"] == "class:picker-current"
    assert styles["32K context · in use"] == "class:muted"
    other = {part.strip(): style for style, part in lines[current + 1] if part.strip()}
    assert other["2. local/b"] == "" and other["chat only"] == "class:muted"
    # The key line is dim throughout.
    assert {style for style, part in lines[-1] if part.strip()} <= {"class:muted", "class:rule"}
