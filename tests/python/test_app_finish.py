"""The app's finishing touches that Python decides: what a dropped file becomes,
the review pane's letters, coloured diffs and notes, a failed reading in plain
words, and the fields the page needs for live times. No Qt here."""

from test_app_controller import App

from gearfifth.app.inputs import MAX_DROPPED, drop_verdict
from gearfifth.app.view_model import ChangedFile, StepGroup, ToolStep, ViewModel
from gearfifth.app.webstate import change_letter, diff_files, diff_note, item_data, work_data

EDIT = (
    "Edit parser.py\n--- parser.py\n+++ parser.py\n@@ -1,3 +1,3 @@\n def parse(text):\n"
    "-    if not text:\n+    if not text or not text.strip():\n         return []\n"
)


def test_dropped_files_inside_the_folder_become_at_paths(tmp_path):
    (tmp_path / "src").mkdir()
    (tmp_path / "src/parser.py").write_text("x")
    (tmp_path / "notes.md").write_text("x")
    ok = drop_verdict([str(tmp_path / "src/parser.py"), str(tmp_path / "notes.md")], tmp_path)
    assert ok.ok and ok.text == "@src/parser.py @notes.md " and ok.line == "Drop to attach 2 files"
    one = drop_verdict([str(tmp_path / "notes.md")], tmp_path)
    assert one.line == "Drop to attach notes.md"


def test_what_cannot_be_attached_is_refused_with_one_plain_line(tmp_path):
    (tmp_path / "a folder").mkdir()
    (tmp_path / "with space.txt").write_text("x")
    (tmp_path / "f.txt").write_text("x")
    outside = tmp_path.parent / "elsewhere.txt"
    cases = {
        "Folders cannot be attached": [str(tmp_path / "a folder")],
        "has a space": [str(tmp_path / "with space.txt")],
        f"Only files inside {tmp_path.name}": [str(outside)],
        "Only files that exist": [str(tmp_path / "gone.txt")],
        f"At most {MAX_DROPPED} files": [str(tmp_path / "f.txt")] * (MAX_DROPPED + 1),
    }
    for words, paths in cases.items():
        verdict = drop_verdict(paths, tmp_path)
        assert not verdict.ok and words in verdict.line and verdict.text == "", words
    web = drop_verdict([], tmp_path, outside=1)
    assert not web.ok and web.line == "Only files from this computer can be attached."


def test_the_review_pane_has_letters_coloured_rows_and_plain_notes():
    assert change_letter(ChangedFile("a.py", "changed", EDIT)) == "M"
    assert (
        change_letter(
            ChangedFile("a.py", "changed", "--- /dev/null\n+++ a.py\n@@ -0,0 +1 @@\n+x\n")
        )
        == "A"
    )
    assert (
        change_letter(
            ChangedFile("a.py", "changed", "--- a.py\n+++ /dev/null\n@@ -1 +0,0 @@\n-x\n")
        )
        == "D"
    )
    assert change_letter(ChangedFile("a.py", "restored", EDIT)) == "R"
    assert change_letter(ChangedFile("a.py", "unknown", "")) == "?"
    (file,) = diff_files(EDIT)
    assert file["language"] == "python"
    rows = {row["kind"]: row for row in reversed(file["rows"])}
    assert ["def", "keyword"] in rows["context"]["tokens"]
    assert "".join(text for text, _ in rows["added"]["tokens"]) == rows["added"]["text"]
    assert rows["added"]["marks"] and "tokens" not in rows["hunk"]
    big = ChangedFile(
        "data.json", "changed", "", truncated=True, message="The file is larger than 256 KB."
    )
    assert diff_note(big) == "The file is larger than 256 KB."
    cut = ChangedFile("a.py", "changed", EDIT, truncated=True)
    assert diff_note(cut) == "The diff is shortened; the file holds the rest."
    view = ViewModel()
    view.set_work(changes=[big], selected="data.json")
    data = work_data(view)
    assert data["too_large"] and data["changes"][0]["letter"] == "M" and data["diff"] == []


def test_a_failed_reading_is_said_in_plain_words_with_the_runtime_s_line_kept_apart():
    app = App("edit_approved")
    app.start()
    app.controller.open_work("changes")
    app.loop.run()
    work = app.view.work
    assert work.failed == "Gear Fifth could not read the changed files."
    assert "recording" in work.failed_detail and work.message == ""
    shown = work_data(app.view)
    assert shown["failed"] == work.failed and "recording" not in shown["message"]
    app.controller.open_work("plan")
    assert app.view.work.failed in {"", "Gear Fifth could not read the plan."}


def test_a_running_group_carries_its_start_for_a_live_clock():
    group = StepGroup(
        entries=[ToolStep(started_ms=1000, ended_ms=2500, state="done"), ToolStep(started_ms=900)]
    )
    data = item_data(group)
    assert data["started_ms"] == 900 and data["kind"] == "steps"
