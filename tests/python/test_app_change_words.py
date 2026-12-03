"""What the lines about a task's changes count, in the same words in the terminal and
the app: the files Gear Fifth edited (never what a command changed), the commands'
own note only when it is true, and an approval card that says each fact once."""

from gearfifth.app.view_model import ApprovalCard, StepGroup, ToolStep, ViewModel, WorkingTree
from gearfifth.app.webstate import question, work_data
from gearfifth.presentation import change_rows, commands_note, edited_counts, summary

EDIT = (
    "Edit src/parser.py\n--- src/parser.py\n+++ src/parser.py\n@@ -1,2 +1,2 @@\n"
    " def parse(value):\n-    return value.strip()\n+    return value.strip().lower()\n"
)
WRITE = "Write docs/NOTES.md\n--- docs/NOTES.md\n+++ docs/NOTES.md\n@@ -0,0 +1,2 @@\n+# Notes\n+\n"


def test_a_task_line_counts_the_files_its_edits_changed():
    group = StepGroup(
        entries=[
            ToolStep(tool="read", line="Read src/parser.py", state="done"),
            ToolStep(tool="edit", line="Edit src/parser.py (+1 −1)", state="done", summary=EDIT),
            ToolStep(tool="edit", line="Edit src/parser.py (+1 −1)", state="done", summary=EDIT),
            ToolStep(tool="edit", line="Edit src/other.py (+1 −1)", state="failed"),
            ToolStep(tool="write", line="Write docs/NOTES.md (+2 −0)", state="done", summary=WRITE),
            ToolStep(tool="shell", line="Run: git rm -q src/old_helpers.py", state="done"),
        ]
    )
    # Two edits of one file are one file; an edit that failed changed nothing.
    assert group.summary() == "Read 1 file, edited 2 files and ran 1 command"


def test_the_end_of_a_task_says_files_edited_with_their_lines_in_both_clients():
    report = {"stop": "completed", "changed_files": ["/w/a.py", "/w/b.py", "/w/c.md"]}
    text = summary(report, context=False).strip()
    assert text == "done · 3 files edited"
    # The terminal's end line and the app's facts add the lines the edits changed.
    assert edited_counts(text, 8, 5, True) == "done · 3 files edited +8 −5"
    assert edited_counts(text, 8, 5, False) == text
    assert edited_counts("done", 8, 5, True) == "done"
    assert (
        summary({"stop": "completed", "changed_files": ["/w/a.py"]})
        .strip()
        .startswith("done · 1 file edited")
    )


def test_what_commands_changed_is_said_only_when_a_command_ran():
    assert commands_note(0) == commands_note(0, git=True) == ""
    alone = "1 command ran too; what it changed is not listed here."
    assert commands_note(1) == alone
    assert commands_note(2, git=True) == (
        "2 commands ran too; what they changed is not listed here, "
        "but Working tree below shows every change Git sees."
    )
    data = {
        "files": [{"path": "a.py", "state": "changed", "diff": EDIT.split("\n", 1)[1]}],
        "commands": 0,
    }
    # /details changes: lines of text, the app's words for the total, then each file.
    rows = change_rows(data)
    assert rows[0] == "1 file edited +1 −1"
    assert not any("command" in row for row in rows)
    rows = change_rows({**data, "commands": 1})
    assert rows[-1] == alone
    # The app's panel says the same, and with Git where else to look.
    view = ViewModel()
    view.work.commands = 1
    assert work_data(view)["commands_note"] == alone
    view.work.git = WorkingTree(repository=True, branch="main")
    assert work_data(view)["commands_note"] == commands_note(1, git=True)
    view.work.commands = 0
    assert work_data(view)["commands_note"] == ""


def test_an_approval_card_says_each_fact_once():
    edit = ApprovalCard(
        line="Edit src/parser.py (+1 −1)",
        summary=EDIT,
        facts=[("File", "src/parser.py"), ("Effect", "Changes files")],
        change=True,
    )
    data = question(edit)
    # The diff's header names the file and its counts: no "Changes 1 file", no line.
    assert data["facts"] == [] and data["line_in_diff"] is True
    write = ApprovalCard(
        line="Write docs/NOTES.md (+2 −0)",
        summary=WRITE,
        facts=[("New file", "docs/NOTES.md"), ("Effect", "Changes files")],
        change=True,
    )
    data = question(write)
    assert data["facts"] == [] and data["line_in_diff"] is True
    # A line that says more than the header stays.
    other = ApprovalCard(
        line="Edit src/parser.py (+3 −1)",
        summary=EDIT,
        facts=[("File", "src/parser.py")],
        change=True,
    )
    assert question(other)["line_in_diff"] is False
    command = ApprovalCard(
        tool="shell",
        summary="Run: ls",
        line="Run: ls",
        facts=[("In", "the project folder"), ("Effect", "Runs a program")],
    )
    data = question(command)
    assert data["facts"] == ["Runs a program in the project folder"]
    assert data["line_in_diff"] is False
