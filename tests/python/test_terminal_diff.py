"""A change in the terminal is drawn as the app draws it (app.js diff(), app.css .diff)."""

import re

import pytest

from gearfifth.terminal_diff import DARK, LIGHT, _xterm, draw, read_change, step_title

SGR = re.compile(r"\x1b\[[0-9;]*m")
SMALL = (
    "Edit src/parser.py\n--- src/parser.py\n+++ src/parser.py\n@@ -12,7 +12,7 @@\n"
    "     if not value:\n         return None\n"
    "     # Spaces around a name are not part of it.\n"
    "-    return value.strip()\n+    return value.strip().lower()\n"
    " \n \n def parse_all(values):\n"
)


@pytest.fixture(autouse=True)
def dark_terminal(monkeypatch):
    monkeypatch.delenv("COLORFGBG", raising=False)
    monkeypatch.delenv("COLORTERM", raising=False)


def plain(line):
    return SGR.sub("", line)


def background(color):
    from gearfifth.terminal_diff import BANDS

    return f"48;5;{BANDS.get(color, _xterm(color))}"


def foreground(color):
    return f"38;5;{_xterm(color)}"


def test_rows_have_two_number_columns_a_sign_an_edge_and_a_band():
    (file,) = read_change(SMALL)
    rows = draw(file, 60, True, header=True)
    assert [plain(row) for row in rows] == [
        " parser.py src/                                       +1 −1 ",
        "       ⋯ 11 unchanged lines                                 ",
        " 12 12       if not value:                                  ",
        " 13 13           return None                                ",
        " 14 14       # Spaces around a name are not part of it.     ",
        "▎15    −     return value.strip()                           ",
        "▎   15 +     return value.strip().lower()                   ",
        " 16 16                                                      ",
        " 17 17                                                      ",
        " 18 18   def parse_all(values):                             ",
    ]
    removed, added = rows[5], rows[6]
    # The band runs across the whole row, the edge in the change's colour.
    assert removed.count(background(DARK["removed-bg"])) >= 3
    assert foreground(DARK["removed"]) + "m▎" in removed or foreground(DARK["removed"]) in removed
    # The changed words on the stronger band; the code in its syntax colours.
    assert background(DARK["added-word"]) + "mlower" in added
    assert foreground(DARK["keyword"]) in added
    # Numbers dim, the zero count dim in a header, as the app's.
    assert foreground(DARK["dim"]) in rows[2]


def test_a_long_line_wraps_under_the_code_column():
    text = "x = " + ", ".join(f"value_{n}" for n in range(12))
    summary = f"Edit a.py\n--- a.py\n+++ a.py\n@@ -1 +1 @@\n-x = 1\n+{text}\n"
    (file,) = read_change(summary)
    rows = [plain(row) for row in draw(file, 40, True)]
    added = [row for row in rows if not row.startswith("▎ 1")]
    assert rows[1].startswith("▎    1 + x = value_0") and all(len(row) == 40 for row in rows)
    # Continuation rows keep the edge and start in the code column.
    assert added and all(row.startswith("▎        ") for row in added[1:]), rows


def test_plain_rows_keep_plain_markers_and_no_colour():
    (file,) = read_change(SMALL)
    rows = draw(file, None, False, header=True)
    assert rows[:2] == ["parser.py src/  +1 −1", "      ⋯ 11 unchanged lines"]
    assert "15    -     return value.strip()" in rows
    assert "   15 +     return value.strip().lower()" in rows
    assert not any("\x1b" in row for row in rows)


def test_the_header_marks_a_new_or_deleted_file_and_dims_a_count_of_nothing():
    new = (
        "Write docs/NOTES.md\n--- docs/NOTES.md\n+++ docs/NOTES.md\n@@ -0,0 +1,2 @@\n+# Notes\n+\n"
    )
    (file,) = read_change(new)
    head = draw(file, 50, True, header=True)[0]
    assert plain(head).rstrip().endswith("New +2 −0") and plain(head).startswith(" NOTES.md docs/")
    assert re.search(foreground(DARK["dim"]) + r"(;48;5;\d+)?m−0", head)
    gone = "--- before/old.py\n+++ /dev/null\n@@ -1,2 +0,0 @@\n-a = 1\n-b = 2\n"
    (file,) = read_change(gone)
    assert plain(draw(file, 50, True, header=True)[0]).rstrip().endswith("Deleted +0 −2")


def test_a_light_terminal_gets_the_apps_light_colours_and_24_bit_where_it_can(monkeypatch):
    (file,) = read_change(SMALL)
    monkeypatch.setenv("COLORFGBG", "0;15")
    assert background(LIGHT["removed-bg"]) in draw(file, 60, True)[4]
    monkeypatch.setenv("COLORTERM", "truecolor")
    assert "48;2;253;240;238" in draw(file, 60, True)[4]


def test_the_step_row_says_the_verb_the_path_and_the_counts():
    (file,) = read_change(SMALL)
    title = step_title("Edited", file, 60, True)
    assert plain(title) == "Edited src/parser.py +1 −1"
    # The folder dim, the name bold.
    assert foreground(DARK["dim"]) + "msrc/" in title and ";1mparser.py" in title
    assert step_title("Edited", file, 60, False) == "Edited src/parser.py +1 −1"
