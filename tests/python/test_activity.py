"""The Activity panel's model, fed recorded event lists: what it says at each moment of
the spec's example task, its tape, and the edge cases (no plan, a refusal, a model
retry, a stop, a long task, steps at the same time, a second task, helpers, jobs)."""

import dataclasses

import pytest
from activity_fixtures import (
    EDIT_NAMES,
    EXAMPLE_KEYS,
    T0,
    TITLE,
    WINDOW,
    Recorder,
    at,
    diff,
    example_events,
    snapshots,
)

from gearfifth.activity import (
    Activity,
    ActivityModel,
    Away,
    Footer,
    JobRow,
    Now,
    SubagentRow,
    TaskRow,
    TimeSplit,
)

# SPEC-2's fields on Activity (phase 0 added them with defaults).
SPEC_2_FIELDS = {
    "line",
    "you",
    "usual",
    "sign",
    "reach",
    "chapters",
    "still_open",
    "board",
    "rules",
    "hold",
    "budgets",
    "scores",
    "then_ms",
    "then_now",
}
GLYPHS = {"think": "·", "read": "░", "edit": "▓", "run": "█", "you": "?", "none": " "}


def fed(events, seconds, keys=EXAMPLE_KEYS, window=None) -> ActivityModel:
    model = ActivityModel(context_window=window)
    pending = sorted(at(key) for key in keys)
    for event in events:
        if event["ts_ms"] > at(seconds):
            break
        while pending and pending[0] <= event["ts_ms"]:
            model.key_pressed(pending.pop(0))
        model.feed(event)
    for key in pending:
        if key <= at(seconds):
            model.key_pressed(key)
    model.tick(at(seconds))
    return model


def moment(seconds, events=None, keys=EXAMPLE_KEYS, window=None) -> Activity:
    return fed(events or example_events(), seconds, keys, window).snapshot(at(seconds))


def tape(activity: Activity) -> str:
    return "".join(
        {"failed": "✗", "passed": "✓"}.get(cell.mark, GLYPHS[cell.kind]) for cell in activity.tape
    ).rstrip()


def lines(activity: Activity) -> list[tuple]:
    return [(line.at_ms // 1000, line.text, line.right, line.mark) for line in activity.steps]


def test_mid_work_says_what_runs_now_with_its_last_output_line():
    now = moment(43)
    assert now.title == TITLE and now.task_started_ms == T0 and now.task_ended_ms is None
    assert now.elapsed_ms == 43_000
    assert now.now == Now("working", "Running pytest -q", ("⎿ ..F.....  [ 70%]",), at(38))
    assert lines(now) == [
        (4, "Read 3 files: names.py, core.py, util.py", "", ""),
        (12, 'Searched "upper("', "", ""),
        (22, "Edited names.py", "+14 −9", ""),
        (31, "Wrote parser.md", "+18", ""),
        (38, "Running pytest -q", "5s", ""),
    ]
    assert [line.kind for line in now.steps] == ["read", "read", "edit", "edit", "run"]
    assert [line.running for line in now.steps] == [False] * 4 + [True]
    assert now.steps[0].step_ids == ("r1", "r2", "r3")
    # Peek tracks the step: its answer, its time, its exit code. What the
    # conversation shows (output, diffs, file lists) is not repeated.
    assert now.steps[0].detail == ("Took 3s",)
    assert now.steps[1].detail == ("Took 1s",)
    # Under Ask the edits were asked too: a quick yes is part of its step.
    assert now.steps[2].detail == ("You said yes after 1s", "Took 1s")
    # The answer is part of its step: no line of its own once it is given.
    assert now.steps[-1].detail == ("You said yes after 4s", "Running for 5s")
    assert [(item.text, item.status) for item in now.plan] == [
        ("Lower the names in the parser", "done"),
        ("Add notes", "done"),
        ("Update the tests", "in_progress"),
    ]
    assert now.plan_done == 2
    files = [(row.path, row.added, row.removed, row.kind) for row in now.changes.files]
    assert files == [("docs/parser.md", 18, 0, "new"), ("src/parser/names.py", 14, 9, "edited")]
    assert (now.changes.added, now.changes.removed, now.changes.can_undo) == (32, 9, True)
    assert not any(row.active or row.asked for row in now.changes.files)
    assert (now.footer.mode, now.footer.permissions, now.footer.model_calls) == ("Build", "Ask", 6)
    assert now.footer.context_percent is None and now.time_split is None and now.away is None
    assert not now.needs_you and now.unseen == 0


def test_command_rows_and_the_away_recap_keep_tied_and_late_runs_in_their_recorded_order():
    record = Recorder()
    record.ask(0, "Try the command")
    for ident, started, code in (("a", 9, 1), ("b", 9, 1), ("c", 4, 0), ("d", 13, 0)):
        record.started(started, ident, "shell", "Run: pytest -q", effects=("execute",))
        record.finished(started + 1, ident, exit_code=code)
    record.ended(15)
    shot = moment(90, record.events, keys=(0,))
    rows = {row.step_ids[0]: row for row in shot.steps}
    for ident in ("a", "b"):
        assert rows[ident].detail[-1] == "Earlier runs: 0:04 passed ✓"
    assert rows["d"].text == "Ran pytest -q again: passed ✓ (failed at 0:09)"
    assert rows["d"].detail[-1] == "Earlier runs: 0:04 passed ✓, 0:09 failed ✗, 0:09 failed ✗"
    assert any(cell.step_id == "d" and cell.mark == "passed" for cell in shot.tape)
    assert shot.away.summary == "2 runs failed ✗ · done"


def test_two_approvals_for_one_call_keep_the_first_grant_with_the_step():
    record = Recorder()
    record.ask(0, "Try the command")
    call = {"id": "c", "name": "shell", "arguments": {"command": "pytest -q"}}
    record.question(1, "first", call, "Run: pytest -q", "one")
    record.answer(2, "first", "one")
    record.question(3, "second", call, "Run: pytest -q", "two")
    record.answer(5, "second", "two", scope="session")
    record.started(6, "c", "shell", "Run: pytest -q", effects=("execute",))
    record.finished(7, "c", exit_code=0)
    model = fed(record.events, 8, keys=(0,))
    first = model.snapshot(at(8))
    assert first.steps[0].detail[:3] == ("You said yes after 1s", "Took 1s", "Exit code 0")
    record.started(9, "again", "shell", "Run: pytest -q", effects=("execute",))
    model.feed(record.events[-1])
    second = model.snapshot(at(10))
    assert second.now.headline == "Running pytest -q again"
    assert second.steps[-1].detail == ("Running for 1s", "Earlier runs: 0:06 passed ✓")
    assert first.steps[0].detail == second.steps[0].detail


def test_terminal_snapshots_keep_each_command_and_the_full_model_keeps_its_folded_history():
    model = ActivityModel()
    assert model.snapshot_for_terminal(at(0)) == model.snapshot(at(0))
    record = Recorder()
    record.ask(0, "Run the checks")
    for index, code in enumerate((1, 0, 0)):
        ident = f"run-{index}"
        record.started(1 + index * 2, ident, "shell", "Run: pytest -q", effects=("execute",))
        record.finished(2 + index * 2, ident, exit_code=code)
    for event in record.events:
        model.feed(event)
    for stop in (False, True):
        if stop:
            model.feed(record.add(9, {"type": "turn_ended", "stop": "completed"}))
        terminal = model.snapshot_for_terminal(at(10))
        full = model.snapshot(at(10))
        assert full.timeline is terminal.timeline
        commands = [step for step in terminal.timeline if step.step_ids]
        assert [step.mark for step in commands] == ["failed", "passed", "passed"]
        assert all(step.result_seq for step in commands)
        assert full.steps[-1].detail[-1] == "Earlier runs: 0:01 failed ✗, 0:03 passed ✓"
        expected = tuple(
            dataclasses.replace(
                row,
                detail=tuple(line for line in row.detail if not line.startswith("Earlier runs: ")),
            )
            for row in full.steps
        )
        assert terminal == dataclasses.replace(full, steps=expected)
        assert model.snapshot_for_terminal(at(10)) == terminal
        assert model.snapshot(at(10)) == full


def test_the_tape_is_two_second_cells_until_the_task_no_longer_fits():
    now = moment(43)
    assert now.cell_ms == 2000 and len(now.tape) == 36 and now.head == 21
    # A cell shows the most important thing that happened in it: ✗ ✓ ? edit run read think.
    # The questions before the edits (0:21, 0:30) win their cells: ? beats an edit.
    assert tape(now) == "··░░··░···?▓···?·??███"
    assert [cell.start_ms for cell in now.tape[:3]] == [0, 2000, 4000]
    assert now.tape[2].step_id == "r1" and now.tape[11].step_id == "e1"
    assert now.tape[17].kind == "you" and now.tape[17].step_id == "s1"
    assert all(cell.kind == "none" for cell in now.tape[22:])
    failed = moment(50)
    assert failed.tape[22].mark == "failed" and failed.tape[22].step_id == "s1"
    done = moment(90)
    # 90 s no longer fits 36 cells of 2 s: the cells are 4 s, and the tape ends there.
    assert done.cell_ms == 4000 and done.head is None and len(done.tape) == 36
    # At 4 s every edit and every search is still on the tape, and the marks win theirs.
    assert tape(done) == "·░·░·?·???█✗·?·????█✓··"
    assert done.tape[20].mark == "passed" and done.tape[20].step_id == "s2"
    assert all(cell.kind == "none" for cell in done.tape[23:])


def test_a_failed_run_says_keep_an_eye_until_it_is_run_again():
    now = moment(50)
    assert now.now == Now(
        "keep_an_eye",
        "Keep an eye",
        ("The test run failed 0:04 ago.", "Still working, nothing to answer."),
        at(46),
    )
    assert lines(now)[-1] == (38, "Ran pytest -q: failed ✗", "8s", "failed")
    assert now.steps[-1].detail == ("You said yes after 4s", "Took 8s", "Exit code 1")


def test_a_question_needs_you_with_the_answer_and_result_it_had_before():
    now = moment(70)
    assert now.now == Now(
        "needs_you",
        "Needs you",
        # The approval box shows the action; the panel keeps only its history.
        ("You said yes to this at 0:38", "Last run took 8s and failed ✗"),
        at(60),
    )
    assert now.needs_you
    assert lines(now)[-2:] == [
        (55, "Edited names.py", "+2 −1", ""),
        (60, "Asked to run pytest -q", "10s", ""),
    ]
    assert now.steps[-1].kind == "you" and now.steps[-1].running
    files = [(row.path, row.added, row.removed) for row in now.changes.files]
    assert files == [("src/parser/names.py", 16, 10), ("docs/parser.md", 18, 0)]
    assert now.tape[30].kind == "you" and now.head == 35


def test_while_you_were_away_says_what_happened_and_marks_the_new_lines():
    soon = moment(55)
    # 15 s since the last key: not away yet, but the status line can count new lines.
    assert soon.away is None and soon.unseen == 2 and not any(line.new for line in soon.steps)
    now = moment(65)
    assert now.away == Away(at(40), "pytest -q failed ✗ · 1 file edited · 2 questions")
    assert [line.text for line in now.steps if line.new] == [
        "Ran pytest -q: failed ✗",
        "Edited names.py",
        "Asked to run pytest -q",
    ]
    assert now.unseen == 3
    model = fed(example_events(), 65)
    model.key_pressed(at(66))
    back = model.snapshot(at(66))
    assert back.away is None and back.unseen == 0 and not any(line.new for line in back.steps)


def test_done_says_how_long_where_the_time_went_and_what_passed():
    now = moment(95)
    assert now.now == Now(
        "done",
        "Done in 1:30 · last test run passed",
        ("Time: steps 23s · you 23s · unassigned 44s",),
        at(90),
    )
    assert now.time_split == TimeSplit(0, 23_000, 23_000, 44_000)
    assert now.task_ended_ms == at(90) and now.elapsed_ms == 90_000
    assert lines(now)[-2:] == [
        (55, "Edited names.py", "+2 −1", ""),
        (76, "Ran pytest -q again: passed ✓ (failed at 0:38)", "8s", "passed"),
    ]
    assert now.steps[-1].detail == (
        "You said yes after 16s",
        "Took 8s",
        "Exit code 0",
        "Earlier runs: 0:38 failed ✗",
    )
    assert now.now.mark == ""
    assert now.plan_done == 3 and now.footer.model_calls == 10
    assert now.head is None and now.cell_ms == 4000


def test_a_task_without_a_plan_has_no_plan():
    record = Recorder()
    record.session_started()
    record.ask(0, "Read the notes")
    record.model(2, [("r1", "read", {"path": "notes.md"})])
    record.read(2, 3, "r1", "notes.md")
    now = moment(4, record.events)
    assert now.plan == () and now.plan_done == 0
    assert lines(now) == [(2, "Read notes.md", "", "")]
    assert now.now == Now("working", "Waiting for the model", (), at(3))
    assert now.changes.files == () and now.changes.can_undo is None


def refused_events() -> Recorder:
    record = Recorder()
    record.session_started()
    record.ask(0, "Clean the build folder")
    call = {"id": "s1", "name": "shell", "arguments": {"command": "rm -rf build"}}
    record.model(2, [("s1", "shell", {"command": "rm -rf build"})])
    record.question(2, "approval-1", call, "Run: rm -rf build", "fp-rm")
    record.answer(5, "approval-1", "fp-rm", decision="reject")
    record.add(
        5,
        {
            "type": "tool_call_rejected",
            "call_id": "s1",
            "error": {"code": "approval_rejected", "message": "The user declined"},
        },
    )
    return record


def test_a_refused_step_says_you_said_no_once():
    now = moment(6, refused_events().events)
    assert lines(now) == [(2, "You said no to rm -rf build", "", "refused")]
    assert now.steps[0].kind == "you" and not now.needs_you
    assert now.now.level == "working" and now.now.headline == "Waiting for the model"


def test_a_model_retry_is_a_line_and_keep_an_eye_until_the_model_answers():
    record = Recorder()
    record.session_started()
    record.ask(0, "Read the notes")
    record.add(6, {"type": "model_retry", "attempt": 2, "of": 3, "reason": "HTTP 503"})
    now = moment(8, record.events)
    assert lines(now) == [(6, "The model tried again", "", "retry")]
    assert now.now == Now(
        "keep_an_eye",
        "Keep an eye",
        ("The model is trying again (2 of 3).", "Still working, nothing to answer."),
        at(6),
    )
    record.model(9, text="Here are the notes.")
    later = moment(10, record.events)
    assert later.now.level == "working"


def test_a_task_stopped_by_the_person_says_so_and_splits_its_time():
    record = Recorder()
    record.session_started()
    record.ask(0, "Run the slow tests")
    record.model(2, [("s1", "shell", {"command": "pytest -q --slow"})])
    record.started(2, "s1", "shell", "Run: pytest -q --slow", effects=("execute",))
    record.finished(
        10,
        "s1",
        status="failed",
        error={"code": "cancelled", "message": "Task stopped"},
    )
    record.ended(10, stop="cancelled")
    now = moment(12, record.events)
    assert now.now == Now("stopped", "Stopped by you", ("Time: steps 8s · unassigned 2s",), at(10))
    assert lines(now) == [(2, "Ran pytest -q --slow: stopped", "8s", "")]
    assert now.time_split == TimeSplit(0, 8_000, 0, 2_000) and now.head is None
    other = Recorder()
    other.session_started()
    other.ask(0, "Go on")
    other.ended(3, stop="turn_limit")
    assert moment(4, other.events).now.headline == "Stopped: turn limit"


def test_a_long_task_doubles_its_cells_and_a_long_or_silent_command_says_keep_an_eye():
    record = Recorder()
    record.session_started()
    record.ask(0, "Run everything")
    record.model(1, [("s1", "shell", {"command": "make check"})])
    record.started(1, "s1", "shell", "Run: make check", effects=("execute",))
    record.output(5, "s1", "building\n")
    early = moment(65, record.events)
    assert early.now == Now(
        "keep_an_eye",
        "Keep an eye",
        ("make check has printed nothing for 1:00.", "Still working, nothing to answer."),
        at(5),
    )
    late = moment(600, record.events)
    assert late.cell_ms == 32_000 and late.head == 18 and late.elapsed_ms == 600_000
    assert late.now.lines == (
        "make check has run for 9:59.",
        "make check has printed nothing for 9:55.",
        "Still working, nothing to answer.",
    )
    assert lines(late) == [(1, "Running make check", "9:59", "")]


def test_steps_at_the_same_time_fold_and_count_their_time_once():
    record = Recorder()
    record.session_started()
    record.ask(0, "Look around")
    record.model(1, [("r1", "read", {"path": "a.py"}), ("r2", "read", {"path": "b.py"})])
    record.started(1, "r1", "read", "Read a.py")
    record.started(1.5, "r2", "read", "Read b.py")
    now = moment(2, record.events)
    assert now.now.headline == "Reading b.py" and now.now.lines == ("and 1 more step",)
    assert lines(now) == [(1, "Read 2 files: a.py, b.py", "", "")] and now.steps[0].running
    record.finished(4, "r1")
    record.finished(5, "r2")
    record.ended(6)
    done = moment(6, record.events)
    assert done.time_split == TimeSplit(0, 4_000, 0, 2_000)


def test_a_second_task_starts_its_own_steps_and_remembers_the_first():
    events = example_events()
    record = Recorder()
    record.seq = len(events)
    record.events = events
    record.ask(120, "Run the tests once more")
    call = {"id": "s3", "name": "shell", "arguments": {"command": "pytest -q"}}
    record.model(122, [("s3", "shell", {"command": "pytest -q"})])
    record.question(122, "approval-3", call, "Run: pytest -q", "fp-pytest")
    now = moment(125, record.events, keys=(0.0, 40.0, 120.0))
    assert now.title == "Run the tests once more" and now.task_started_ms == at(120)
    assert now.elapsed_ms == 5_000
    assert lines(now) == [(2, "Asked to run pytest -q", "3s", "")]
    assert now.now.lines == (
        "You said yes to this in an earlier task",
        "Last run took 8s and passed ✓",
    )
    # The session's edited files stay; the plan belonged to the first task.
    assert len(now.changes.files) == 2 and now.plan == () and now.footer.model_calls == 1


def test_the_same_command_failing_three_times_says_so():
    # The sign (signs.sign_of) says it: going in circles, in its own words.
    record = Recorder()
    record.session_started(approval="auto")
    record.ask(0, "Fix the tests")
    for number, start in enumerate((2, 12, 22), 1):
        record.model(start, [(f"s{number}", "shell", {"command": "pytest -q"})])
        record.run(start, start + 4, f"s{number}", "pytest -q", exit_code=1, save=number)
    now = moment(30, record.events)
    assert now.now.level == "keep_an_eye" and now.sign.kind == "circles"
    assert now.now.lines == (
        "The test run failed 0:04 ago.",
        f"{now.sign.lines[0]}.",
        "Still working, nothing to answer.",
    )
    assert now.sign.lines[0] == "pytest -q 3 times in a row, the same each time"
    assert [line.text for line in now.steps] == [
        "Ran pytest -q: failed ✗",
        "Ran pytest -q again: failed ✗",
        "Ran pytest -q again: failed ✗",
    ]
    assert now.footer.permissions == "Auto"


def test_a_full_context_says_keep_an_eye():
    record = Recorder()
    record.session_started()
    record.ask(0, "Summarise everything")
    record.model(3, text="Reading.", tokens=85_700)
    now = moment(4, record.events, window=100_000)
    assert now.footer.context_percent == 86
    assert now.now.lines == ("86% of the context is used.", "Still working, nothing to answer.")


def test_subagents_show_while_they_run_and_ten_seconds_after():
    record = Recorder()
    record.session_started()
    record.ask(0, "Find who calls upper")
    record.model(1, [("t1", "task", {"prompt": "Find callers", "description": "find callers"})])
    record.started(1, "t1", "task", "task", effects=("read",))
    record.add(2, {"type": "helper_activity", "text": "find callers"})
    record.add(3, {"type": "helper_activity", "text": "Grep upper( src"})
    for number, at_s in enumerate((3, 4), 1):
        record.add(
            at_s,
            {
                "type": "helper_tool_finished",
                "parent_call_id": "t1",
                "call": {"id": f"h{number}", "name": "grep"},
                "result": {"call_id": f"h{number}", "status": "success", "output": ""},
            },
        )
    running = moment(5, record.events)
    assert running.subagents == (
        SubagentRow("find callers", "running", at(1), "Grep upper( src", 2),
    )
    assert lines(running) == [(1, "Running a subagent: find callers", "4s", "")]
    record.add(6, {"type": "helper_finished", "call_id": "t1", "requests": 2, "steps": ["a", "b"]})
    record.finished(6, "t1", output="Found 3 callers.")
    assert moment(10, record.events).subagents == (
        SubagentRow("find callers", "done", at(1), "Grep upper( src", 2),
    )
    assert moment(17, record.events).subagents == ()


def test_background_commands_come_from_the_job_store():
    model = fed(example_events(), 43)
    model.jobs(
        [
            {
                "id": "j1",
                "command": "npm run dev",
                "state": "running",
                "active": True,
                "created_ms": at(-100),
            },
            {
                "id": "j2",
                "command": "make serve",
                "state": "exited",
                "active": False,
                "exit_code": 2,
                "created_ms": at(-50),
            },
            {
                "id": "j3",
                "command": "make docs",
                "state": "exited",
                "active": False,
                "exit_code": 0,
                "created_ms": None,
            },
        ]
    )
    assert model.snapshot(at(43)).background == (
        JobRow("npm run dev", "running", at(-100), None),
        JobRow("make serve", "failed", at(-50), 2),
        JobRow("make docs", "done", None, 0),
    )


def test_files_put_back_by_undo_leave_the_changes():
    events = example_events()
    record = Recorder()
    record.seq, record.events = len(events), events
    record.add(
        100,
        {
            "type": "files_restored",
            "task": 2,
            "files": ["/work/project/src/parser/names.py", "/work/project/docs/parser.md"],
            "count": 2,
            "complete": True,
        },
    )
    now = moment(101, record.events)
    assert now.changes.files == () and now.changes.can_undo is None


def test_an_edit_running_or_asked_marks_its_file():
    record = Recorder()
    record.session_started()
    record.ask(0, "Change names")
    record.model(1, [("e1", "edit", {"path": "src/parser/names.py"})])
    record.add(
        1,
        {
            "type": "checkpoint_saved",
            "call_id": "e1",
            "files": [{"path": "/work/project/src/parser/names.py", "before": "sha"}],
        },
    )
    record.started(1, "e1", "edit", EDIT_NAMES, effects=("write",))
    now = moment(1.5, record.events)
    assert now.now.headline == "Editing names.py"
    record.finished(
        2,
        "e1",
        changed_paths=["/work/project/src/parser/names.py"],
        observed=[{"path": "/work/project/src/parser/names.py", "sha256": "x"}],
    )
    call = {"id": "e2", "name": "edit", "arguments": {"path": "src/parser/names.py"}}
    record.model(3, [("e2", "edit", {"path": "src/parser/names.py"})])
    record.question(3, "approval-1", call, EDIT_NAMES, "fp-e2", effects=("write",))
    asked = moment(4, record.events)
    assert [(row.path, row.asked) for row in asked.changes.files] == [("src/parser/names.py", True)]
    # No history for this action: one short line on what is asked.
    assert asked.now.lines == ("An edit: names.py",)
    assert lines(asked)[-1] == (3, "Asked to edit names.py", "1s", "")


def test_odd_events_are_passed_over():
    model = ActivityModel()
    for event in (
        {},
        {"kind": "text"},
        {"ts_ms": at(1), "kind": {"type": "no_such_event"}},
        {"ts_ms": at(1), "kind": {"type": "tool_finished", "result": {"call_id": "x"}}},
        {"ts_ms": "soon", "kind": {"type": "user_message", "text": 3}},
    ):
        model.feed(event)
    assert isinstance(model.snapshot(at(2)), Activity)


def test_the_fixtures_are_the_model_s_own_snapshots():
    shots = snapshots()
    assert set(shots) == {
        "idle",
        "mid_work",
        "keep_an_eye",
        "needs_you",
        "away",
        "done",
        "stopped",
        "long_task",
        "helpers",
        "held",
        "slipping",
        "no_history",
        "watch_fired",
    }
    # The fields of the first spec are the model's own; SPEC-2's are set by the
    # fixtures until phase 1 fills them.
    first = [
        field.name for field in dataclasses.fields(Activity) if field.name not in SPEC_2_FIELDS
    ]

    def same(name, other):
        return all(getattr(shots[name], key) == getattr(other, key) for key in first)

    for name, seconds in (
        ("mid_work", 43),
        ("keep_an_eye", 50),
        ("needs_you", 70),
        ("away", 65),
        ("done", 95),
    ):
        assert same(name, moment(seconds, window=WINDOW)), name
    assert shots["idle"] == ActivityModel(context_window=WINDOW).snapshot(at(0))
    assert shots["mid_work"].footer.context_percent == 12
    assert shots["stopped"].now.headline == "Stopped by you"
    assert shots["long_task"].cell_ms == 8000 and shots["long_task"].head is not None
    helpers = shots["helpers"]
    assert [(row.name, row.state, row.steps) for row in helpers.subagents] == [
        ("check the docs", "done", 3),
        ("find callers of upper", "running", 4),
    ]
    assert [(row.command, row.state) for row in helpers.background] == [
        ("npm run dev", "running"),
        ("python -m http.server", "failed"),
    ]


def finished_with(*runs) -> Activity:
    """A task that ran these commands, (command, exit code) each, then ended."""
    record = Recorder()
    record.session_started(approval="auto")
    record.ask(0, "Build it")
    for number, (command, code) in enumerate(runs, 1):
        start = number * 3
        record.model(start, [(f"s{number}", "shell", {"command": command})])
        record.run(start, start + 2, f"s{number}", command, exit_code=code, save=number)
    record.ended(len(runs) * 3 + 4)
    return moment(len(runs) * 3 + 5, record.events)


def test_done_tells_the_truth_about_the_last_command():
    failed = finished_with(("make build", 2))
    assert failed.now.headline == "Done in 0:07 · last command failed ✗"
    assert failed.now.level == "done" and failed.now.mark == "failed"
    test_failed = finished_with(("pytest -q", 0), ("pytest -q", 1))
    assert test_failed.now.headline == "Done in 0:10 · last command failed ✗"
    assert test_failed.now.mark == "failed"
    fixed = finished_with(("make build", 2), ("make build", 0))
    assert fixed.now.headline == "Done in 0:10 · the failed command now passes ✓"
    assert fixed.now.mark == ""
    tests = finished_with(("pytest -q", 0))
    assert tests.now.headline == "Done in 0:07 · last test run passed" and tests.now.mark == ""
    plain = finished_with(("ls", 0))
    assert plain.now.headline == "Done in 0:07" and plain.now.mark == ""
    record = Recorder()
    record.session_started()
    record.ask(0, "Explain the parser")
    record.model(3, text="It splits names.")
    record.ended(4)
    quiet = moment(5, record.events)
    assert quiet.now.headline == "Done in 0:04" and quiet.now.mark == ""


def test_an_answer_is_part_of_its_step_and_only_a_no_or_an_open_question_has_a_line():
    record = Recorder()
    record.session_started()
    record.ask(0, "Lower the names")
    call = {"id": "e1", "name": "edit", "arguments": {"path": "src/parser/names.py"}}
    record.model(1, [("e1", "edit", {"path": "src/parser/names.py"})])
    record.question(1, "approval-1", call, EDIT_NAMES, "fp-e1", effects=("write",))
    asking = moment(2, record.events)
    assert lines(asking) == [(1, "Asked to edit names.py", "1s", "")]
    record.answer(4, "approval-1", "fp-e1", scope="session")
    record.edit(4, 5, "e1", "src/parser/names.py", EDIT_NAMES)
    now = moment(6, record.events)
    assert lines(now) == [(4, "Edited names.py", "+14 −9", "")]
    assert now.steps[0].detail == ("You said yes for this session after 3s", "Took 1s")
    # The time spent waiting for the answer stays on the tape.
    assert [cell.kind for cell in now.tape[:3]] == ["you", "you", "edit"]
    assert lines(moment(6, refused_events().events)) == [
        (2, "You said no to rm -rf build", "", "refused")
    ]


def test_a_subagent_s_activity_never_repeats_its_own_task():
    record = Recorder()
    record.session_started()
    record.ask(0, "Find who calls parse")
    task = {"prompt": "Find the callers of parse", "description": "Find the callers of parse"}
    record.model(1, [("t1", "task", task)])
    record.started(1, "t1", "task", "task", effects=("read",))
    record.add(2, {"type": "helper_activity", "text": "Find the callers of parse"})
    record.add(2.5, {"type": "helper_activity", "text": "Explorer: Find the callers of parse"})
    first = moment(3, record.events)
    assert first.subagents[0].name == "Find the callers of parse"
    assert first.subagents[0].activity == ""
    assert first.now.headline == "Running a subagent: Find the callers of parse"
    assert first.now.lines == ()
    record.add(4, {"type": "helper_activity", "text": "Read src/parser.py"})
    later = moment(5, record.events)
    assert later.subagents[0].activity == "Read src/parser.py"
    assert later.now.lines == ("⎿ Read src/parser.py",)


def test_simultaneous_helpers_keep_their_own_result_and_omit_the_model_prompt():
    record = Recorder()
    record.ask(0, "Review two files")
    record.model(1, [(name, "task", {"prompt": name}) for name in ("first", "second")])
    for name in ("first", "second"):
        record.started(2, name, "task", name)
    record.add(
        3,
        {
            "type": "helper_activity",
            "parent_call_id": "first",
            "child_call_id": "child-a",
            "text": "Read a.py",
        },
    )
    record.add(
        4, {"type": "helper_activity", "parent_call_id": "missing", "text": "Unrelated file"}
    )
    record.add(
        5,
        {
            "type": "helper_activity",
            "parent_call_id": "second",
            "request_number": 1,
            "text": "A private helper request",
        },
    )
    assert [helper.activity for helper in moment(6, record.events).subagents] == ["Read a.py", ""]


def test_a_background_start_keeps_its_command_in_view():
    record = Recorder()
    record.session_started(approval="auto")
    record.ask(0, "Start the server")
    record.model(1, [("b1", "background", {"command": "python3 dev_server.py"})])
    record.started(
        1,
        "b1",
        "background",
        "Background · continues after you leave · stop with /jobs\nRun: python3 dev_server.py",
        effects=("execute", "background"),
    )
    record.finished(2, "b1", output="Started job j1")
    assert lines(moment(3, record.events)) == [
        (1, "Started in background: python3 dev_server.py", "", "")
    ]


def test_tape_cells_weigh_how_much_happened_in_them():
    now = moment(43)
    # Steps started, edits made, questions asked and lines of output, up to 4.
    assert [cell.weight for cell in now.tape[:22]] == [
        0, 0, 2, 1, 0, 0, 1, 0, 0, 0, 1, 2, 0, 0, 0, 3, 0, 1, 0, 1, 2, 0,
    ]  # fmt: skip
    assert all(cell.weight == 0 for cell in now.tape[22:])
    assert moment(50).tape[22].weight == 3
    record = Recorder()
    record.session_started(approval="auto")
    record.ask(0, "Run it")
    record.model(1, [("s1", "shell", {"command": "make"})])
    record.run(1, 3, "s1", "make", ((1.5, "line\n" * 30),))
    burst = moment(4, record.events)
    assert burst.tape[0].weight == 4 and all(0 <= cell.weight <= 4 for cell in burst.tape)


def test_step_lines_carry_their_duration_for_a_bar():
    now = moment(43)
    # A folded run's time is the time its steps covered; a running step's, so far.
    assert [line.duration_ms for line in now.steps] == [3000, 1000, 1000, 1000, 5000]
    assert now.longest_ms == 5000
    assert moment(70).steps[-1].duration_ms == 10_000
    done = moment(95)
    assert done.longest_ms == 8000 and done.steps[-1].duration_ms == 8000
    assert ActivityModel().snapshot(at(0)).longest_ms == 0


def test_the_footer_names_the_model_and_the_context_in_tokens():
    assert moment(43, window=80_000).footer == Footer("Build", "Ask", 12, 6, "coder", 9_300, 80_000)
    assert moment(43).footer == Footer("Build", "Ask", None, 6, "coder", 9_300, None)
    record = Recorder()
    record.session_started()
    record.add(
        1,
        {
            "type": "model_changed",
            "from": {"provider": "openai-compatible", "model": "coder"},
            "to": {"provider": "ollama", "model": "qwen3-coder:30b"},
            "by": "user",
        },
    )
    assert ActivityModel().snapshot(at(0)).footer.model == ""
    model = ActivityModel()
    for event in record.events:
        model.feed(event)
    assert model.snapshot(at(2)).footer.model == "qwen3-coder:30b"


def second_task(first_events, keys=(0.0, 40.0, 120.0)) -> Activity:
    record = Recorder()
    record.seq, record.events = len(first_events), first_events
    record.ask(120, "Run the tests once more")
    record.model(121, [("r9", "read", {"path": "notes.md"})])
    record.read(121, 122, "r9", "notes.md")
    return moment(125, record.events, keys=keys)


def test_the_session_s_earlier_tasks_are_one_row_each():
    now = second_task(example_events())
    assert now.earlier == (TaskRow(TITLE, 90_000, 2, 34, 10, "done", 9),)
    assert moment(43).earlier == ()
    record = Recorder()
    record.session_started(approval="auto")
    record.ask(0, "Build it")
    record.model(1, [("s1", "shell", {"command": "make build"})])
    record.run(1, 3, "s1", "make build", exit_code=2)
    record.ended(4)
    record.ask(10, "Try once more")
    record.ended(12, stop="cancelled")
    record.ask(20, "And again")
    record.ended(25, stop="provider_error")
    record.ask(30, "Last one")
    now = moment(31, record.events, keys=(0.0, 10.0, 20.0, 30.0))
    assert [(row.title, row.duration_ms, row.outcome, row.steps) for row in now.earlier] == [
        ("Build it", 4_000, "failed", 1),
        ("Try once more", 2_000, "stopped", 0),
        ("And again", 5_000, "failed", 0),
    ]


def test_flags_come_only_from_what_the_events_say():
    record = Recorder()
    record.session_started()
    record.ask(0, "Fetch and run")
    record.model(1, [("f1", "web_fetch", {"url": "https://a.test/"})])
    record.started(1, "f1", "web_fetch", "Fetch https://a.test/", effects=("network",))
    record.finished(2, "f1", output="ok")
    record.model(3, [("s1", "shell", {"command": "frobnicate --all"})])
    record.add(
        3,
        {
            "type": "tool_started",
            "call_id": "s1",
            "tool": "shell",
            "summary": "Run: frobnicate --all",
            "effects": ["execute"],
            "classification": {"label": "unknown", "reason": "a command the rules do not know"},
        },
    )
    record.finished(4, "s1", exit_code=0)
    call = {"id": "s2", "name": "shell", "arguments": {"command": "cp a /etc/a"}}
    record.model(5, [("s2", "shell", {"command": "cp a /etc/a"})])
    record.question(5, "approval-1", call, "Run: cp a /etc/a", "fp-cp")
    record.events[-1]["kind"]["request"]["classification"] = {
        "label": "destructive",
        "effect": "changes files outside the workspace",
        "reason": "changes files outside the workspace: cp a /etc/a",
    }
    asking = moment(6, record.events)
    assert asking.steps[-1].flags == ("outside",)
    record.answer(7, "approval-1", "fp-cp")
    record.run(7, 8, "s2", "cp a /etc/a")
    record.model(9, [("r1", "read", {"path": "a.py"})])
    record.read(9, 10, "r1", "a.py")
    now = moment(11, record.events)
    assert [(line.text, line.flags) for line in now.steps] == [
        ("Fetched https://a.test/", ("network",)),
        ("Ran frobnicate --all", ("unknown",)),
        ("Ran cp a /etc/a", ("outside",)),
        ("Read a.py", ()),
    ]


def test_files_count_their_reads_and_edits_and_the_read_only_ones_are_listed():
    now = moment(43)
    # names.py was read, found in the search and edited; parser.md only written.
    assert {row.path: (row.reads, row.edits) for row in now.changes.files} == {
        "src/parser/names.py": (2, 1),
        "docs/parser.md": (0, 1),
    }
    assert [(row.path, row.reads, row.kind) for row in now.changes.read_only] == [
        ("src/parser/cli.py", 1, "read"),
        ("src/parser/util.py", 1, "read"),
        ("src/parser/core.py", 1, "read"),
    ]
    assert {row.path: row.edits for row in moment(70).changes.files}["src/parser/names.py"] == 2
    record = Recorder()
    record.session_started()
    record.ask(0, "Read everything")
    for number in range(15):
        record.model(number + 1, [(f"r{number}", "read", {"path": f"f{number}.py"})])
        record.read(number + 1, number + 1.5, f"r{number}", f"f{number}.py")
    many = moment(20, record.events).changes.read_only
    assert len(many) == 12 and many[0].path == "f14.py"


def test_a_question_with_no_history_says_in_a_few_words_what_is_asked():
    record = Recorder()
    record.session_started()
    record.ask(0, "Run the tests")
    call = {"id": "s1", "name": "shell", "arguments": {"command": "pytest -q tests/test_parser.py"}}
    record.model(1, [("s1", "shell", call["arguments"])])
    record.question(1, "approval-1", call, "Run: pytest -q tests/test_parser.py", "fp-x")
    now = moment(2, record.events)
    assert now.now.lines == ("A command: pytest",) and len(now.now.lines[0].split()) <= 5


def test_peek_says_the_reach_in_words_and_never_repeats_the_conversation():
    record = Recorder()
    record.session_started()
    record.ask(0, "Fetch it")
    record.model(1, [("f1", "web_fetch", {"url": "https://a.test/"})])
    record.started(1, "f1", "web_fetch", "Fetch https://a.test/", effects=("network",))
    record.finished(3, "f1", output="<html>a page</html>")
    record.model(4, [("s1", "shell", {"command": "frobnicate"})])
    record.add(
        4,
        {
            "type": "tool_started",
            "call_id": "s1",
            "tool": "shell",
            "summary": "Run: frobnicate",
            "effects": ["execute"],
            "classification": {"label": "unknown"},
        },
    )
    record.output(5, "s1", "lots of output\n")
    record.finished(6, "s1", exit_code=0, output="lots of output\n")
    now = moment(7, record.events)
    assert now.steps[0].detail == ("Took 2s", "Reaches other computers")
    assert now.steps[1].detail == ("Took 2s", "Exit code 0", "A command the rules did not know")
    assert not any("output" in line for step in now.steps for line in step.detail)


# Test runs --------------------------------------------------------------------------


def after_running(command, *, exit_code=0, tool="shell", output=""):
    """An edit, then ``command``: what the panel says right after it."""
    record = Recorder()
    record.session_started()
    record.ask(0, "Fix it")
    record.edit(1, 2, "e1", "src/a.py", diff("src/a.py", 1, 1, 1, 1))
    record.model(3, [("t1", tool, {"command": command})])
    record.started(4, "t1", tool, f"Run: {command}", effects=("execute",))
    status = "failed" if exit_code else "success"
    record.finished(9, "t1", status=status, exit_code=exit_code, output=output)
    model = ActivityModel()
    for event in record.events:
        model.feed(event)
    return model, model.snapshot(at(10))


@pytest.mark.parametrize(
    "command", ["python3 -m unittest -q", "cd web && npm test", "cd web\nnpm test", "CI=1 pytest"]
)
def test_files_are_tested_by_a_passing_run_however_its_command_is_written(command):
    model, shot = after_running(command)
    assert shot.still_open == () and shot.board.checked == ("a.py",)
    assert model.task.outcome == ("test_passed", command.split("\n")[0])
    failed = after_running(command, exit_code=1)[1]
    assert failed.now.lines[0] == "The test run failed 0:01 ago."
    assert failed.board.changed == ("✗ a.py",)


@pytest.mark.parametrize("command", ["pytest | tail -5", "pytest; echo done", "pytest || true"])
def test_a_status_that_says_nothing_of_the_tests_claims_nothing(command):
    model, shot = after_running(command)
    assert shot.still_open == ("▓ a.py untested since 0:01",) and shot.board.changed == ("a.py",)
    assert model.task.outcome == ("run", command) and not model.task.test_passed_after_edit
    failed = after_running(command, exit_code=1)[1]
    assert failed.now.lines[0] == f"{command} failed 0:01 ago."
    done = model.task
    model.feed({"seq": 99, "ts_ms": at(11), "kind": {"type": "turn_ended", "stop": "completed"}})
    assert done.ended and "test run passed" not in model.snapshot(at(12)).now.headline


def test_a_background_launch_of_the_tests_is_no_passing_run():
    model, shot = after_running("npm test", tool="background", exit_code=None)
    assert shot.still_open == ("▓ a.py untested since 0:01",)
    assert model.task.outcome[0] == "run"
