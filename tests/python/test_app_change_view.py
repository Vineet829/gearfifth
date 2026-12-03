"""How the app shows a change, without Qt: a deleted file named by its own path, the
unchanged lines between changes said in words, and the start of an edit that the
conversation shows before it is opened."""

from gearfifth.app.diffs import PREVIEW_ROWS, gaps, parse_diff, preview, review_files
from gearfifth.app.view_model import ToolStep
from gearfifth.app.webstate import diff_files, step

SMALL = (
    "Edit src/parser.py\n--- src/parser.py\n+++ src/parser.py\n@@ -12,7 +12,7 @@\n"
    "     if not value:\n         return None\n     # Spaces are not part of it.\n"
    "-    return value.strip()\n+    return value.strip().lower()\n \n \n def parse_all(values):\n"
)
TWO_HUNKS = (
    "--- before/a.py\n+++ current/a.py\n@@ -40,4 +40,5 @@\n"
    " one\n-two\n+TWO\n+two and a half\n three\n four\n"
    "@@ -90,3 +91,3 @@\n ninety\n-old\n+new\n ninety-two\n"
)
DELETED = "--- before/src/old_helpers.py\n+++ /dev/null\n@@ -1,2 +0,0 @@\n-def a():\n-    pass\n"
NEW = "--- /dev/null\n+++ current/docs/NOTES.md\n@@ -0,0 +1,6 @@\n" + "".join(
    f"+line {n}\n" for n in range(6)
)


def test_a_deleted_file_is_named_by_its_own_path_and_marked_deleted():
    (item,) = review_files(DELETED)
    assert (item.path, item.deleted, item.removed, item.new_file) == (
        "src/old_helpers.py",
        True,
        2,
        False,
    )
    # parse_diff itself is unchanged: the terminal reads diffs with it.
    assert parse_diff(DELETED)[0].path == "/dev/null"
    (created,) = review_files(NEW)
    assert (created.path, created.deleted, created.new_file) == ("docs/NOTES.md", False, True)
    # A removed line that looks like a header stays a line of its hunk.
    tricky = "--- a.txt\n+++ a.txt\n@@ -1,2 +1,1 @@\n--- x\n+++ /dev/null\n"
    (only,) = review_files(tricky)
    assert (only.path, only.deleted) == ("a.txt", False)


def test_the_lines_between_changes_are_said_in_words_as_a_fold_says_them():
    rows = gaps(parse_diff(TWO_HUNKS)[0].rows)
    hunks = [row for row in rows if row.kind == "hunk"]
    assert [(row.text, row.hidden) for row in hunks] == [
        ("39 unchanged lines", 39),
        ("46 unchanged lines", 46),
    ]
    # The hunks keep their line numbers, for the keys that go from change to change.
    assert (hunks[1].old, hunks[1].new) == (90, 91)
    assert [row.text for row in gaps(parse_diff(SMALL)[0].rows) if row.kind == "hunk"] == [
        "11 unchanged lines"
    ]
    # A change at the first line, a new file, and a line added after line 5.
    assert gaps(parse_diff(NEW)[0].rows)[0].text == ""
    assert gaps(parse_diff(DELETED)[0].rows)[0].text == ""
    inserted = "--- a\n+++ a\n@@ -5,0 +6,1 @@\n+six\n"
    assert gaps(parse_diff(inserted)[0].rows)[0].text == "5 unchanged lines"
    one = "--- a\n+++ a\n@@ -2,1 +2,1 @@\n-b\n+B\n"
    assert gaps(parse_diff(one)[0].rows)[0].text == "1 unchanged line"


def test_a_folded_edit_shows_six_rows_from_one_line_before_its_first_change():
    # The terminal's rule: at most one unchanged line before the first change, the
    # changed lines, one unchanged line after when there is room; "… +N lines" for
    # the rest of the diff's lines.
    assert PREVIEW_ROWS == 6
    rows = parse_diff(SMALL)[0].rows
    start, end, more = preview(rows)
    assert [rows[index].kind for index in range(start, end)] == [
        "context",
        "removed",
        "added",
        "context",
    ]
    assert (rows[start].new, more) == (14, 4)
    rows = parse_diff(TWO_HUNKS)[0].rows
    start, end, more = preview(rows)
    assert [row.text for row in rows[start:end]] == [
        "one",
        "two",
        "TWO",
        "two and a half",
        "three",
    ]
    assert more == 5
    rows = parse_diff(NEW)[0].rows
    assert preview(rows) == (1, 7, 0)
    many = parse_diff("--- a\n+++ a\n@@ -1,9 +1,9 @@\n top\n" + "-x\n" * 4 + "+y\n" * 4)[0].rows
    start, end, more = preview(many)
    assert [row.kind for row in many[start:end]] == ["context"] + ["removed"] * 4 + ["added"]
    assert more == 3
    # The count can be the whole file's, when the rows shown are a part of it.
    assert preview(rows, total=40) == (1, 7, 34)
    assert preview(parse_diff("--- a\n+++ a\n@@ -1 +1 @@\n same\n")[0].rows) == (0, 0, 0)


def test_the_page_gets_the_preview_the_gaps_and_the_deleted_mark():
    (small,) = diff_files(SMALL)
    assert small["preview"] == [3, 7, 4] and small["deleted"] is False
    assert small["rows"][0]["kind"] == "hunk" and small["rows"][0]["text"] == "11 unchanged lines"
    (deleted,) = diff_files(DELETED, 400)
    assert (deleted["path"], deleted["deleted"]) == ("src/old_helpers.py", True)
    (two,) = diff_files(TWO_HUNKS, 400)
    assert [row["text"] for row in two["rows"] if row["kind"] == "hunk"] == [
        "39 unchanged lines",
        "46 unchanged lines",
    ]
    assert two["preview"] == [1, 6, 5]


def test_an_edit_step_names_its_file_and_gives_its_counts_apart():
    entry = ToolStep(tool="edit", line="Edit src/parser.py (+1 −1)", state="done", summary=SMALL)
    data = step(entry)
    assert data["subject"] == "src/parser.py" and data["counts"] == [1, 1]
    plain = step(ToolStep(tool="read", line="Read a.py", state="done"))
    assert plain["subject"] == "a.py" and plain["counts"] is None
