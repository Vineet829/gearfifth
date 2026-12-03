"""The app's plain helpers added for the window: diffs, code colours, the message box's
history and ``/`` menu, settings, and the grouped session list."""

import json
import time

import pytest

from gearfifth.app.diffs import first_rows, fold, parse_diff
from gearfifth.app.inputs import InputHistory, slash_matches
from gearfifth.app.sessions import SessionRow, group_sessions, session_commands
from gearfifth.app.settings import REPLACED_DEFAULT_AUTO, AppSettings, load, open_defaults, save
from gearfifth.app.syntax import highlight

EDIT = (
    "Edit parser.py\n--- parser.py\n+++ parser.py\n@@ -2,6 +2,6 @@\n \n \n def parse(text):\n"
    "-    if not text:\n+    if not text or not text.strip():\n         return []\n"
    "     return [word.lower() for word in text.split()]\n"
)


def test_a_diff_has_its_file_counts_line_numbers_and_changed_words():
    (item,) = parse_diff(EDIT)
    assert (item.title, item.path, item.added, item.removed) == (
        "Edit parser.py",
        "parser.py",
        1,
        1,
    )
    kinds = [row.kind for row in item.rows]
    assert kinds == [
        "hunk",
        "context",
        "context",
        "context",
        "removed",
        "added",
        "context",
        "context",
    ]
    removed, added = item.rows[4], item.rows[5]
    assert (removed.old, removed.new, added.old, added.new) == (5, None, None, 5)
    assert removed.marks == ((11, 11),) or removed.marks == ()
    changed = [added.text[start:end] for start, end in added.marks]
    assert "".join(changed).strip() == "or not text.strip()"
    assert item.rows[6].old == 6 and item.rows[6].new == 6


def test_a_new_file_and_the_changes_view_headers():
    text = "--- before/a.txt\n+++ current/a.txt\n@@ -0,0 +1,2 @@\n+one\n+two\n"
    (item,) = parse_diff(text)
    assert item.path == "a.txt" and item.new_file and item.added == 2
    rows = parse_diff("Write t.py\n--- t.py\n+++ t.py\n@@ -0,0 +1 @@\n+---- a line\n")[0].rows
    assert [row.kind for row in rows] == ["hunk", "added"] and rows[1].text == "---- a line"


def test_long_unchanged_runs_and_long_files_fold():
    lines = "".join(f" line {number}\n" for number in range(20))
    text = f"--- a\n+++ a\n@@ -1,21 +1,21 @@\n-old\n+new\n{lines}"
    rows = fold(parse_diff(text)[0].rows)
    folded = [row for row in rows if row.kind == "fold"]
    assert folded == [] or folded[0].hidden == 17
    middle = "".join(f" line {number}\n" for number in range(20))
    text = f"--- a\n+++ a\n@@ -1,22 +1,22 @@\n-old\n+new\n{middle}-end\n+END\n"
    rows = fold(parse_diff(text)[0].rows)
    (marker,) = [row for row in rows if row.kind == "fold"]
    assert marker.hidden == 14 and marker.text == "14 unchanged lines"
    many = parse_diff("--- a\n+++ a\n@@ -0,0 +1,200 @@\n" + "+x\n" * 200)[0].rows
    shown = first_rows(many)
    assert len(shown) == 81 and shown[-1].text == "121 more lines"


def test_code_is_coloured_by_role_and_unknown_languages_stay_plain():
    lines = highlight("def parse(text):\n    return 'x'  # done\n", "python")
    roles = {role for line in lines for _text, role in line}
    assert {"keyword", "function", "string", "comment"} <= roles
    assert "".join(text for text, _ in lines[1]) == "    return 'x'  # done"
    assert highlight("a\n\nb", "no-such-language") == [[("a", None)], [], [("b", None)]]
    assert highlight("x = 1", "") == [[("x = 1", None)]]


def test_input_history_moves_through_earlier_inputs_and_keeps_the_draft():
    history = InputHistory()
    history.seed(["first", "second", "second"])
    history.add("third")
    assert history.older("half-written") == "third"
    assert history.older("third") == "second"
    assert history.older("second") == "first"
    assert history.older("first") is None
    assert history.newer() == "second"
    assert history.newer() == "third"
    assert history.newer() == "half-written"
    assert history.newer() is None


def test_the_slash_menu_lists_matching_commands_with_their_descriptions():
    found = slash_matches("/mo")
    assert [item.name for item in found][:2] == ["/mode", "/model"]
    assert found[0].description == "Choose plan, build or tdd"
    assert found[0].usage == "plan|build|tdd"
    assert slash_matches("/model gpt") == [] and slash_matches("hello") == []
    assert "/compact" in [item.name for item in slash_matches("/")]


@pytest.mark.parametrize(
    "saved,zoom",
    [
        ({"text_size": "small"}, 90),
        ({"text_size": "large"}, 110),
        ({"text_size": "normal"}, 100),
        ({"text_size": "large", "zoom": 125}, 125),
        ({"text_size": "large", "zoom": 100}, 110),
    ],
)
def test_a_saved_text_size_becomes_the_zoom_once(tmp_path, saved, zoom):
    """Settings has one size control, Zoom: a text size saved by an earlier version
    becomes the zoom, unless a zoom other than the usual size was saved too."""
    path = tmp_path / "home/.gearfifth/app.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps(saved))
    settings = load(path)
    assert settings.zoom == zoom and not hasattr(settings, "text_size")
    assert save(path, settings)
    assert "text_size" not in json.loads(path.read_text())
    assert load(path).zoom == zoom


def test_settings_are_saved_privately_and_damaged_values_fall_back(tmp_path):
    path = tmp_path / "home/.gearfifth/app.json"
    settings = AppSettings(appearance="dark", zoom=110, default_mode="plan")
    settings.default_approval = "auto"
    settings.geometry = [10, 20, 1200, 800]
    assert save(path, settings)
    assert path.stat().st_mode & 0o777 == 0o600
    again = load(path)
    assert (again.appearance, again.zoom, again.geometry) == (
        "dark",
        110,
        [10, 20, 1200, 800],
    )
    assert open_defaults(again) == {"mode": "plan", "approval": "auto"}
    assert not again.replaced
    again.default_approval = "sandbox"
    assert open_defaults(again) == {"mode": "plan", "sandbox": "workspace"}
    # "Start in Auto", saved before the three modes, was Auto inside the sandbox.
    path.write_text(json.dumps({"default_auto": True}))
    old = load(path)
    assert old.default_approval == "sandbox" and old.replaced == REPLACED_DEFAULT_AUTO
    assert open_defaults(old) == {"sandbox": "workspace"}
    path.write_text(json.dumps({"default_approval": "always"}))
    assert load(path).default_approval == ""
    path.write_text(json.dumps({"appearance": "neon", "zoom": [1], "geometry": "x"}))
    damaged = load(path)
    assert (damaged.appearance, damaged.geometry) == ("system", [])
    path.write_text("{not json")
    assert load(path) == AppSettings()
    assert open_defaults(AppSettings()) == {}


def test_a_default_mode_of_ask_is_sent_as_it_is_and_shown_as_plan(tmp_path):
    """Ask mode, of 0.3.0, is part of Plan: the session the app opens with it selects
    Plan and says so, and Settings shows Plan."""
    from gearfifth.app.webstate import settings_data

    path = tmp_path / "home/.gearfifth/app.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"default_mode": "ask"}))
    settings = load(path)
    assert open_defaults(settings) == {"mode": "ask"}
    assert settings_data(settings)["default_mode"] == "plan"


def test_sessions_are_grouped_by_day_and_searched():
    now = time.time()
    day = 86400 * 1000
    rows = [
        SessionRow("a", "Fix the parser", "", 1, int(now * 1000) - 1000),
        SessionRow("b", "Write release notes", "", 1, int(now * 1000) - day),
        SessionRow("c", "Rename the loader", "", 1, int(now * 1000) - 9 * day),
    ]
    groups = group_sessions(rows, now)
    labels = [label for label, _ in groups]
    assert labels[0] == "Today" and labels[-1] == "Earlier" and len(groups) >= 2
    assert [row.id for _, items in group_sessions(rows, now, "PARSER") for row in items] == ["a"]
    assert session_commands("abc")["delete"] == "gearfifth sessions --delete abc"
