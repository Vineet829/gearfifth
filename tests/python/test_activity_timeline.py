"""The panel keeps one navigable timeline through live updates, replay and task changes."""

import json
import time
from dataclasses import replace

import pytest
from activity_fixtures import Recorder, at, example_events

from gearfifth.activity import ActivityModel


def replay(events):
    model = ActivityModel()
    for event in events:
        model.feed(event)
    return model


def test_each_read_approval_model_response_and_result_survives_replay():
    events = example_events()
    shot = replay(events).snapshot(at(95))
    rows = shot.timeline
    assert rows[0].text == "Task started" and rows[-1].text == "Task completed"
    assert [row.at_ms for row in rows] == sorted(row.at_ms for row in rows)
    assert len({row.key for row in rows}) == len(rows)
    assert [(r.text, r.step_ids) for r in rows if r.kind == "read"][:3] == [
        ("Read src/parser/names.py", ("r1",)),
        ("Read src/parser/core.py", ("r2",)),
        ("Read src/parser/util.py", ("r3",)),
    ]
    assert shot.steps[0].step_ids == ("r1", "r2", "r3")
    assert [r.text for r in rows if ":model:" in r.key][:2] == [
        "Model requested 3 file reads",
        "Model requested a text search",
    ]
    assert sum(":model:" in r.key for r in rows) == shot.footer.model_calls
    approvals = [r for r in rows if ":approval:" in r.key]
    assert len(approvals) == 5 and all(r.right == "approved" for r in approvals)
    assert [r.right for r in rows if r.text == "Updated plan"] == ["2/3 done", "3/3 done"]
    results = [r for r in rows if r.text == "Ran pytest"]
    assert [(r.mark, r.right) for r in results] == [("failed", "exit 1"), ("passed", "8s")]
    for row in results:
        assert events[row.seq - 1]["kind"]["result"]["call_id"] == row.step_ids[0]
    assert all(
        events[row.result_seq - 1]["kind"]["type"] == "tool_finished"
        for row in rows
        if row.result_seq is not None
    )
    assert all(row.result_seq is None for row in approvals)


def test_one_call_keeps_its_identity_when_queued_approved_run_and_finished():
    record = Recorder()
    record.ask(0, "Run the tests")
    call = {"id": "s", "name": "shell", "arguments": {"command": "pytest -q"}}
    record.model(1, [("s", "shell", call["arguments"])])
    model = replay(record.events)
    queued = model.snapshot(at(1)).timeline[-1]
    assert (queued.at_ms, queued.running, queued.right) == (1_000, True, "queued")
    prior = len(record.events)
    record.question(2, "approval", call, "Run: pytest -q", "fp")
    record.answer(3, "approval", "fp", scope="session")
    record.started(3, "s", "shell", "Run: pytest -q")
    for event in record.events[prior:]:
        model.feed(event)
    question, started = model.snapshot(at(4)).timeline[-2:]
    assert (question.at_ms, question.right, question.step_ids) == (
        2_000,
        "approved for session",
        ("s",),
    )
    assert (started.key, started.at_ms, started.text) == (
        queued.key,
        3_000,
        "Command started · pytest",
    )
    assert started.running and started.seq == record.events[-1]["seq"]
    prior = len(record.events)
    record.finished(5, "s", exit_code=1, output="unpublished full output")
    model.feed(record.events[prior])
    done = model.snapshot(at(5)).timeline[-1]
    assert done.key == started.key and done.at_ms == started.at_ms
    assert (done.running, done.mark, done.right, done.detail) == (
        False,
        "failed",
        "exit 1",
        ("Took 2s", "Exit code 1"),
    )
    assert done.seq == record.events[-1]["seq"] and "unpublished" not in repr(done)
    assert queued.text == "Command queued · pytest" and started.running


def test_parallel_file_requests_stay_distinguishable_before_they_start():
    record = Recorder()
    record.ask(0, "Inspect the project")
    record.model(
        1,
        [
            ("a", "read", {"path": "src/a.py"}),
            ("b", "read", {"path": "src/b.py"}),
        ],
    )
    rows = replay(record.events).snapshot(at(1)).timeline
    assert [row.text for row in rows if row.running] == ["Queued read · a.py", "Queued read · b.py"]
    assert [row.operation.subject for row in rows if row.running] == ["src/a.py", "src/b.py"]


def test_model_stream_retries_and_private_blocks():
    record = Recorder()
    record.ask(0, "Look at both files")
    record.add(1, {"type": "model_retry", "attempt": 2, "of": 3, "reason": "retry"})
    record.add(2, {"type": "assistant_delta", "text": "partial response"})
    record.add(3, {"type": "assistant_delta", "text": "more words"})
    model = replay(record.events)
    streaming = model.snapshot(at(3)).timeline
    assert len(streaming) == 3
    assert (streaming[1].mark, streaming[1].right) == ("retry", "2/3")
    assert streaming[2].running and streaming[2].text == "Writing a response"
    event = record.add(
        4,
        {
            "type": "assistant_message",
            "content": [
                {"type": "thinking", "thinking": "private reasoning"},
                {"type": "text", "text": "I’ll compare the two files."},
                {"type": "tool_use", "name": "read", "input": {"path": "a.py"}},
                {"type": "tool_use", "name": "grep", "input": {"pattern": "needle", "path": "src"}},
            ],
        },
    )
    model.feed(event)
    rows = model.snapshot(at(4)).timeline
    assert rows[-1].key == streaming[-1].key and not rows[-1].running
    assert rows[-1].text == "Model requested a file read and a text search"
    assert rows[-1].detail == ()
    assert all(text not in repr(rows[-1]) for text in ("I’ll compare", "a.py", "needle"))
    assert "private reasoning" not in repr(rows) and "partial response" not in repr(rows)
    saved = [
        e for e in record.events if e["kind"]["type"] not in {"assistant_delta", "model_retry"}
    ]
    assert [(p.label, p.at_ms, p.seq) for p in rows[-1].phases] == [
        ("First response text", 2000, None),
        ("Response received", 4000, event["seq"]),
    ]
    saved_phases = tuple(p for p in rows[-1].phases if p.seq is not None)
    assert replay(saved).snapshot(at(4)).timeline == (
        rows[0],
        replace(rows[-1], phases=saved_phases),
    )


def test_subagent_evidence_hooks_and_older_helper_summaries():
    record = Recorder()
    record.ask(0, "Inspect the files")
    record.add(1, {"type": "hook_started", "hook_id": "h", "name": "format", "call_id": "parent"})
    record.add(2, {"type": "hook_finished", "hook_id": "h", "name": "format", "status": "failed"})
    event = record.add(
        3,
        {
            "type": "helper_tool_finished",
            "parent_call_id": "parent",
            "call": {"id": "child", "name": "read", "arguments": {"path": "src/x.py"}},
            "result": {"call_id": "child", "status": "success", "output": "output body"},
        },
    )
    record.add(4, {"type": "helper_finished", "call_id": "parent", "steps": ["Read src/x.py"]})
    record.add(
        5, {"type": "helper_finished", "call_id": "old", "steps": ["Read src/y.py", "List src"]}
    )
    rows = replay(record.events).snapshot(at(6)).timeline
    assert [(r.text, r.at_ms) for r in rows[1:]] == [
        ("Ran hook format", 1_000),
        ("Subagent · Read src/x.py", 3_000),
        ("Subagent · Read src/y.py", 5_000),
        ("Subagent · List src", 5_000),
    ]
    assert rows[1].mark == "failed" and rows[1].step_ids == ("parent",)
    assert (rows[2].seq, rows[2].step_ids) == (event["seq"], ("child",))
    assert rows[2].result_seq == event["seq"] and rows[3].result_seq is None
    assert "output body" not in repr(rows)


def child_notice(model, parent, child, phase, seconds, *, tool="read", **extra):
    model.feed(
        {
            "ts_ms": at(seconds + 0.1),
            "kind": {
                "type": "helper_tool_progress",
                "parent_call_id": parent,
                "call_id": child,
                "tool": tool,
                "phase": phase,
                "at_ms": at(seconds),
                **extra,
            },
        }
    )


def child_result(log, parent, child, *, timing=None, status="success", error=None, tool="read"):
    result = {"call_id": child, "status": status, "output": "private result body"}
    if error:
        result["error"] = {"code": error, "message": "private error text"}
    event = {
        "type": "helper_tool_finished",
        "parent_call_id": parent,
        "call": {"id": child, "name": tool, "arguments": {"path": "src/level.py"}},
        "result": result,
    }
    if timing is not None:
        event["activity"] = timing
    return log.add(8, event)


@pytest.mark.parametrize(("tool", "past"), [("edit", "Edited"), ("write", "Wrote")])
@pytest.mark.parametrize(
    ("result", "outcome"),
    [
        ({"status": "success"}, "1s"),
        ({"status": "failed"}, "failed"),
        ({"error": {"code": "cancelled"}}, "stopped"),
        ({"status": None}, "outcome unknown"),
    ],
)
def test_file_action_only_claims_a_change_on_confirmed_success(tool, past, result, outcome):
    log = Recorder()
    log.ask(0, "Update the file")
    log.model(1, [("file", tool, {"path": "src/level.py"})])
    log.started(2, "file", tool, "Update src/level.py", effects=("write",))
    log.finished(3, "file", **result)
    verb = past if result == {"status": "success"} else tool.capitalize()
    for events in (log.events, [log.events[0], *reversed(log.events[1:])]):
        row = replay(events).snapshot(at(4)).timeline[-1]
        assert (row.text, row.right) == (f"{verb} src/level.py", outcome)


def test_cancelled_helper_write_does_not_claim_a_change():
    log = Recorder()
    log.ask(0, "Update the file")
    timing = {"queued_ms": at(1), "started_ms": at(2), "ended_ms": at(3), "cancelled": True}
    child_result(log, "parent", "child", timing=timing, tool="write")
    row = replay(log.events).snapshot(at(9)).timeline[-1]
    assert (row.text, row.right) == ("Subagent · Write src/level.py", "stopped")


def test_nested_actions_keep_the_same_parent_child_identity_from_live_queue_through_replay():
    log = Recorder()
    log.ask(0, "Read the level")
    for parent in ("group:one", "group:two"):
        log.started(1, parent, "task", "task")
    model = replay(log.events)
    child_notice(model, "group:one", "read/1", "queued", 2, path="src/level.py")
    child_notice(model, "group:two", "read/1", "queued", 2.1, path="src/level.py")
    children = [r for r in model.snapshot(at(3)).timeline if r.parent_call_id]
    one, two = children
    assert one.key != two.key and len(children) == 2
    assert one.key == "task:1:helper:group%3Aone:read%2F1"
    assert one.parent_call_id == "group:one" and two.parent_call_id == "group:two"
    assert one.text == "Subagent · Queued read · level.py" and one.right == "queued"
    assert one.step_ids == ("read/1",) and one.result_seq is None and one.seq is None
    child_notice(model, "group:one", "read/1", "started", 3.020)
    child_notice(model, "group:one", "read/1", "started", 3.021)
    child_notice(model, "group:one", "read/1", "queued", 2)
    started = next(row for row in model.snapshot(at(4)).timeline if row.key == one.key)
    assert started.running and started.right == "running"
    assert started.text == "Subagent · Reading src/level.py" and started.at_ms == 3020
    assert [(p.label, p.at_ms, p.seq) for p in started.phases] == [
        ("Queued", 2000, None),
        ("Started", 3020, None),
    ]
    timing = {"queued_ms": at(2), "started_ms": at(3.020), "ended_ms": at(3.029)}
    saved = child_result(log, "group:one", "read/1", timing=timing)
    model.feed(saved)
    model.feed(
        child_result(
            log,
            "group:two",
            "read/1",
            timing={"queued_ms": at(2.1), "ended_ms": at(4)},
            status="failed",
        )
    )
    child_notice(model, "group:one", "read/1", "started", 9)
    view = model.snapshot(at(10)).timeline
    assert view == replay(log.events).snapshot(at(10)).timeline
    done = next(row for row in view if row.key == one.key)
    assert (done.text, done.right, done.running) == ("Subagent · Read src/level.py", "9 ms", False)
    assert done.result_seq == saved["seq"] and done.operation.subject == "src/level.py"
    assert [(p.label, p.at_ms, p.seq) for p in done.phases] == [
        ("Queued", 2000, saved["seq"]),
        ("Started", 3020, saved["seq"]),
        ("Finished", 3029, saved["seq"]),
    ]
    assert "private" not in repr(view)


@pytest.mark.parametrize(
    ("entered", "cancelled", "error", "right", "mark", "last_phase"),
    [
        (False, False, None, "not run", "refused", "Rejected"),
        (False, True, None, "stopped", "stopped", "Stopped"),
        (True, False, None, "failed", "failed", "Failed"),
        (True, False, "timeout", "timed out", "failed", "Failed"),
        (True, False, "cancelled", "stopped", "stopped", "Stopped"),
        (True, True, None, "stopped", "stopped", "Stopped"),
    ],
)
def test_helper_guards_failures_and_cancellations_report_only_observed_execution(
    entered, cancelled, error, right, mark, last_phase
):
    log = Recorder()
    log.ask(0, "Check")
    timing = {"queued_ms": at(1), "ended_ms": at(3)}
    if entered:
        timing["started_ms"] = at(2)
    if cancelled:
        timing["cancelled"] = True
    saved = child_result(log, "parent", "child", timing=timing, status="failed", error=error)
    row = replay(log.events).snapshot(at(9)).timeline[-1]
    assert row.parent_call_id == "parent" and row.result_seq == saved["seq"]
    assert (row.right, row.mark, row.running) == (right, mark, False)
    assert [p.label for p in row.phases] == [
        "Queued",
        *(["Started"] if entered else []),
        last_phase,
    ]
    assert ("Did not run read" in row.text) == (not entered)
    assert (any(line.startswith("Took ") for line in row.detail)) == entered
    assert "private" not in repr(row)


def test_interrupted_helper_keeps_observed_progress_and_late_or_legacy_notices_do_not_reopen_it():
    log = Recorder()
    log.ask(0, "Inspect")
    log.started(1, "parent", "task", "task")
    model = replay(log.events)
    child_notice(model, "parent", "child", "started", 3, tool="web_search", path="private query")
    child_notice(model, "parent", "child", "queued", 2, tool="web_search", path="private query")
    child = next(r for r in model.snapshot(at(4)).timeline if r.parent_call_id)
    assert [p.label for p in child.phases] == ["Queued", "Started"]
    assert "private" not in repr(child)
    returned = log.add(
        6, {"type": "helper_finished", "call_id": "parent", "requests": 1, "steps": []}
    )
    model.feed(returned)
    child_notice(model, "parent", "child", "started", 7, tool="web_search")
    child_notice(model, "parent", "late", "queued", 7)
    (closed,) = (r for r in model.snapshot(at(8)).timeline if r.parent_call_id)
    assert closed.key == child.key and closed.right == "outcome unknown"
    assert not closed.running and closed.result_seq is None
    assert closed.phases[-1].label == "Subagent returned without a tool result"
    assert closed.phases[-1].seq == returned["seq"]

    broken = {"queued_ms": at(1), "started_ms": "missing", "ended_ms": at(5)}
    legacy = child_result(log, "other", "old", timing=broken)
    model.feed(legacy)
    child_notice(model, "other", "old", "started", 9)
    (old,) = (r for r in model.snapshot(at(10)).timeline if r.parent_call_id == "other")
    assert old.key == f"task:1:event:{legacy['seq']}" and old.at_ms == 8000
    assert old.text == "Subagent · Read src/level.py" and not old.phases
    assert not old.running and old.result_seq == legacy["seq"]


def test_parallel_children_with_the_same_clock_keep_journal_order_after_replay():
    log = Recorder()
    log.ask(0, "Inspect")
    model = replay(log.events)
    for parent in ("first", "second"):
        child_notice(model, parent, "read", "queued", 1)
        child_notice(model, parent, "read", "started", 1)
    timing = {"queued_ms": at(1), "started_ms": at(1), "ended_ms": at(2)}
    for parent in ("second", "first"):
        model.feed(child_result(log, parent, "read", timing=timing))
    rows = model.snapshot(at(9)).timeline
    assert rows == replay(log.events).snapshot(at(9)).timeline
    assert [row.parent_call_id for row in rows if row.parent_call_id] == ["second", "first"]


def test_typed_helper_preparation_and_child_notices_converge_with_the_owned_receipts():
    log = Recorder()
    log.ask(0, "Inspect")
    for parent in ("one", "two"):
        log.started(1, parent, "task", "task")
    model = replay(log.events)

    def notice(parent, **fields):
        model.feed(
            {
                "ts_ms": at(5),
                "kind": {
                    "type": "helper_activity",
                    "parent_call_id": parent,
                    "text": "Team private: working in a private copy",
                    **fields,
                },
            }
        )

    notice("one", request_number=1, prepared_ms=at(2))
    notice("one", request_number=1, prepared_ms=at(2.1))
    notice("two", request_number=1, prepared_ms=at(2.2))
    notice("one", request_number=2, prepared_ms=at(3))
    notice("one", child_call_id="read")
    child_notice(model, "one", "read", "queued", 4, path="src/level.py")
    notice("one", child_call_id="read")
    before = model.snapshot(at(5)).timeline
    parents = {
        row.step_ids[0]: row for row in before if row.operation and row.operation.name == "task"
    }
    assert [(p.label, p.at_ms, p.seq) for p in parents["one"].phases if "Preparing" in p.label] == [
        ("Preparing model request 1", 2000, None),
        ("Preparing model request 2", 3000, None),
    ]
    assert [(p.label, p.at_ms) for p in parents["two"].phases if "Preparing" in p.label] == [
        ("Preparing model request 1", 2200)
    ]
    assert "private" not in repr(before) and "Subagent activity" not in repr(before)
    model.feed(
        child_result(
            log,
            "one",
            "read",
            timing={"queued_ms": at(4), "started_ms": at(4.1), "ended_ms": at(4.2)},
        )
    )
    receipts = {}
    for parent, moments, dispatched in (("two", [2.2], 0), ("one", [2, 3], 1)):
        returned = log.add(
            9,
            {
                "type": "helper_finished",
                "call_id": parent,
                "steps": [],
                "requests": dispatched,
                "activity": {"request_preparations_ms": [at(value) for value in moments]},
            },
        )
        receipts[parent] = returned["seq"]
        model.feed(returned)
        notice(parent, request_number=3, prepared_ms=at(9))
        log.finished(10, parent)
        model.feed(log.events[-1])
    rows = model.snapshot(at(11)).timeline
    assert rows == replay(log.events).snapshot(at(11)).timeline
    assert len(rows) == 4 and len([r for r in rows if r.parent_call_id]) == 1
    for row in rows:
        if row.step_ids and row.step_ids[0] in receipts:
            assert all(
                p.seq == receipts[row.step_ids[0]] for p in row.phases if "Preparing" in p.label
            )
    assert "Subagent returned · 0 requests" in repr(rows)
    assert "private" not in repr(rows) and "Subagent activity" not in repr(rows)


def test_partial_helper_receipts_preserve_valid_preparations_and_ignore_invalid_optional_fields():
    log = Recorder()
    log.ask(0, "Inspect")
    model = replay(log.events)
    for number, when in [(1, False), (False, at(1)), (3, at(-1)), (2, at(2))]:
        model.feed(
            {
                "ts_ms": at(5),
                "kind": {
                    "type": "helper_activity",
                    "parent_call_id": "orphan",
                    "request_number": number,
                    "prepared_ms": when,
                },
            }
        )
    (seen,) = (r for r in model.snapshot(at(6)).timeline if r.step_ids)
    assert [(p.label, p.at_ms, p.seq) for p in seen.phases] == [
        ("Preparing model request 2", 2000, None)
    ]
    returned = log.add(
        7,
        {
            "type": "helper_finished",
            "call_id": "orphan",
            "requests": 0,
            "steps": [],
            "activity": {"request_preparations_ms": [None, at(2), at(-1), True, at(8)]},
        },
    )
    model.feed(returned)
    rows = model.snapshot(at(8)).timeline
    assert rows == replay(log.events).snapshot(at(8)).timeline
    assert rows[-1].key == seen.key and not rows[-1].running
    assert [(p.label, p.at_ms, p.seq) for p in rows[-1].phases] == [
        ("Preparing model request 2", 2000, returned["seq"]),
        ("Subagent returned · 0 requests", 7000, returned["seq"]),
    ]


@pytest.mark.parametrize("boundary", ["parent_result", "task_stopped"])
def test_a_child_with_no_saved_result_has_an_unknown_outcome_at_its_parent_boundary(boundary):
    log = Recorder()
    log.ask(0, "Inspect")
    log.started(1, "parent", "task", "task")
    model = replay(log.events)
    child_notice(model, "parent", "r", "started", 2, path="level.py")
    if boundary == "parent_result":
        log.finished(4, "parent")
    else:
        log.ended(4, "cancelled")
    model.feed(log.events[-1])
    (child,) = (r for r in model.snapshot(at(5)).timeline if r.parent_call_id)
    assert (child.running, child.right, child.result_seq) == (False, "outcome unknown", None)
    assert child.text == "Subagent · Started read · level.py"
    assert child.mark == ("stopped" if boundary == "task_stopped" else "")


@pytest.mark.parametrize(
    ("code", "right", "mark", "phase"),
    [
        ("path_not_found", "path not found", "failed", "Rejected"),
        ("invalid_arguments", "invalid arguments", "failed", "Rejected"),
        ("policy_denied", "refused", "refused", "Rejected"),
        ("path_outside_workspace", "refused", "refused", "Rejected"),
        ("approval_rejected", "refused", "refused", "Rejected"),
        ("cancelled", "cancelled", "stopped", "Cancelled"),
    ],
)
def test_rejected_reads_keep_their_actual_failure_denial_or_cancellation(code, right, mark, phase):
    from gearfifth.terminal_panel import matched_steps

    log = Recorder()
    log.ask(0, "Inspect")
    log.read(1, 2, "good", "inputs/stage-18.txt")
    log.model(3, [("read19", "read", {"path": "inputs/stage-19.txt"})])
    if code == "approval_rejected":
        call = {"id": "read19", "name": "read", "arguments": {"path": "inputs/stage-19.txt"}}
        log.question(3.1, "q", call, "Read inputs/stage-19.txt", "fingerprint")
        log.answer(3.2, "q", "fingerprint", decision="deny")
    model = replay(log.events)
    queued = next(
        row
        for row in model.snapshot(at(3.5)).timeline
        if row.operation and row.step_ids == ("read19",) and row.kind == "read"
    )
    failed = log.add(
        4,
        {
            "type": "tool_call_rejected",
            "call_id": "read19",
            "error": {"code": code, "message": "private note with numbers and credentials"},
        },
    )
    model.feed(failed)
    shot = model.snapshot_for_terminal(at(5))
    assert shot.timeline == replay(log.events).snapshot_for_terminal(at(5)).timeline
    row = next(item for item in shot.timeline if item.key == queued.key)
    assert (row.mark, row.right, row.detail, row.seq, row.result_seq, row.running) == (
        mark,
        right,
        (code,),
        failed["seq"],
        None,
        False,
    )
    assert [p.label for p in row.phases] == ["Proposed", "Queued", phase]
    assert row.phases[-1].at_ms == 4000 and "private" not in repr(row)
    assert (row in matched_steps(shot.timeline, "read failure")) is (mark == "failed")
    assert (row in matched_steps(shot.timeline, "read declined")) is (mark == "refused")
    if mark == "failed":
        assert matched_steps(shot.timeline, "stage-19 " + right) == (row,)
        assert matched_steps(shot.timeline, "stage-19 " + code) == (row,)
        prior, rejected = shot.steps
        assert prior.step_ids == ("good",) and "stage-18.txt" in prior.text
        assert (
            rejected.text,
            rejected.right,
            rejected.mark,
            rejected.duration_ms,
            rejected.detail,
        ) == (row.text, right, mark, None, (code,))
        assert [s.step_ids for s in shot.steps if s.mark == "failed"] == [("read19",)]
        fact = next(f for f in model.step_facts(model.task, at(5)) if f.id == "read19")
        assert fact.state == "failed"


def test_a_command_rejected_during_validation_never_becomes_an_earlier_execution():
    log = Recorder()
    log.ask(0, "Check")
    args = {"command": "printf 'private command argument'"}
    log.model(1, [("bad", "shell", args)])
    log.add(
        2, {"type": "tool_call_rejected", "call_id": "bad", "error": {"code": "invalid_arguments"}}
    )
    log.model(3, [("good", "shell", args)])
    log.started(4, "good", "shell", "Run: " + args["command"], ("execute",))
    log.finished(5, "good", exit_code=0)
    shot = replay(log.events).snapshot(at(6))
    failed, ran = shot.steps
    assert failed.mark == "failed" and failed.right == "invalid arguments"
    assert "printf" in failed.text and "private" not in repr(failed)
    assert "again" not in ran.text
    assert not any("Earlier runs" in line for line in ran.detail)


def test_track_reuses_the_exact_rejection_receipt_when_imported_tool_ids_repeat():
    from gearfifth.terminal_panel import matched_steps

    log = Recorder()
    log.ask(0, "Inspect")
    for n, (path, code) in enumerate(
        (("gone.py", "path_not_found"), ("folder", "invalid_arguments")), 1
    ):
        log.model(n, [("same", "read", {"path": path})])
        log.add(n, {"type": "tool_call_rejected", "call_id": "same", "error": {"code": code}})
    log.model(3, [("same", "read", {"path": "actual.py"})])
    log.read(4, 5, "same", "actual.py")
    shot = replay(log.events).snapshot_for_terminal(at(6))
    first, second, succeeded = shot.steps
    assert [(s.text, s.right, s.mark, s.duration_ms, s.detail) for s in (first, second)] == [
        ("Did not run read · gone.py", "path not found", "failed", None, ("path_not_found",)),
        ("Did not run read · folder", "invalid arguments", "failed", None, ("invalid_arguments",)),
    ]
    assert (
        succeeded.step_ids == ("same",)
        and succeeded.mark != "failed"
        and "actual.py" in succeeded.text
    )
    failed = matched_steps(shot.timeline, "read failure")
    assert [(item.text, item.right) for item in failed] == [
        (s.text, s.right) for s in (first, second)
    ]
    assert len({r.key for r in shot.timeline if r.step_ids == ("same",)}) == 3


def test_declined_calls_and_interrupted_tasks_have_truthful_endpoints_and_survive_next_task():
    record = Recorder()
    record.ask(0, "Check status")
    task_seq = record.events[0]["seq"]
    call = {"id": "a", "name": "shell", "arguments": {"command": "git status"}}
    record.model(1, [("a", "shell", call["arguments"])])
    record.question(2, "approval", call, "Run: git status", "fp")
    record.answer(3, "approval", "fp", decision="deny")
    record.add(3, {"type": "tool_call_rejected", "call_id": "a", "error": {"code": "not_approved"}})
    record.started(4, "b", "read", "Read src/x.py")
    record.add(8_000, {"type": "session_resumed", "stopped_task": task_seq})
    model = replay(record.events)
    shot = model.snapshot(at(8_001))
    rows = shot.timeline
    assert shot.task_ended_ms == at(4) and rows[-1].text == "Task interrupted"
    assert rows[-1].at_ms == 4_000 and not any(r.running for r in rows)
    assert [(r.text, r.right) for r in rows[2:-1]] == [
        ("Approval · git status", "declined"),
        ("Command skipped · git status", "refused"),
        ("Started read · src/x.py", "outcome unknown"),
    ]
    prior = len(record.events)
    record.ask(8_002, "Try again")
    record.read(8_003, 8_004, "b", "src/x.py")
    for event in record.events[prior:]:
        model.feed(event)
    later = model.snapshot(at(8_005))
    assert later.earlier[0].timeline == rows and later.timeline[0].at_ms == 0
    assert {r.key for r in later.timeline}.isdisjoint(r.key for r in rows)


def test_long_timeline_keeps_every_read_and_shares_unchanged_snapshots():
    record = Recorder()
    record.ask(0, "Read the files")
    for i in range(300):
        record.read(i + 1, i + 1, f"read-{i}", f"files/{i}.py")
    model = replay(record.events)
    shot = model.snapshot(at(305))
    assert len(shot.timeline) == 301 and len(shot.steps) == 1
    assert (
        shot.timeline[1].text == "Read files/0.py" and shot.timeline[-1].text == "Read files/299.py"
    )
    assert model.snapshot(at(310)).timeline is shot.timeline


def test_plan_preserves_its_saved_result_when_events_arrive_in_either_order():
    for finish_first in (True, False):
        record = Recorder()
        record.ask(0, "Plan it")
        record.model(1, [("p", "update_plan", {})])
        record.started(1, "p", "update_plan", "update_plan", effects=())
        result = {"type": "tool_finished", "result": {"call_id": "p", "status": "success"}}
        plan = {
            "type": "plan_updated",
            "call_id": "p",
            "steps": [{"text": "Check", "status": "done"}],
        }
        for kind in (result, plan) if finish_first else (plan, result):
            event = record.add(2, kind)
            if kind is result:
                result_seq = event["seq"]
        step = replay(record.events).snapshot(at(3)).timeline[-1]
        assert step.text == "Updated plan" and step.right == "1/1 done"
        assert step.seq == step.result_seq == result_seq


def test_timeline_names_the_executable_and_keeps_chat_content_in_chat():
    request = "Build a small platformer game in React and then open it"
    command = "API_TOKEN='example value' /usr/bin/npx create-react-app platformer-game"
    record = Recorder()
    record.ask(0, request)
    record.add(
        1,
        {
            "type": "error",
            "error": {"code": "provider_auth", "message": "Private account details."},
        },
    )
    record.ended(1, "provider_error")
    record.ask(2, request)
    call = {"id": "c", "name": "shell", "arguments": {"command": command}}
    record.model(3, [("c", "shell", call["arguments"])], text="I’ll scaffold the project.")
    record.question(3, "q", call, f"Run: {command}", "fingerprint")
    waiting = replay(record.events).snapshot(at(4))
    assert [(row.text, row.right) for row in waiting.timeline[-2:]] == [
        ("Command queued · npx", "queued"),
        ("Approval · npx", "waiting"),
    ]
    record.answer(4, "q", "fingerprint")
    record.started(5, "c", "shell", f"Run: {command}", effects=("execute",))
    record.output(6, "c", "Build output visible in the conversation")
    active = replay(record.events).snapshot(at(7))
    assert active.timeline[-1].text == "Command started · npx"
    record.finished(8, "c", exit_code=1)
    end = replay(record.events).snapshot(at(9))
    failed = end.timeline[-1]
    assert (failed.text, failed.mark, failed.right) == ("Ran npx", "failed", "exit 1")
    assert failed.key == active.timeline[-1].key and failed.result_seq == record.events[-1]["seq"]
    assert end.earlier[0].timeline[1].text == "Provider authentication failed"
    assert len(end.earlier) == 1 and end.earlier[0].title == end.title == request
    for rows in (end.earlier[0].timeline, waiting.timeline, active.timeline, end.timeline):
        assert all(
            value not in repr(rows)
            for value in (
                request,
                command,
                "example value",
                "create-react-app",
                "Build output",
                "Private account details",
                "I’ll scaffold",
            )
        )


@pytest.mark.parametrize(
    ("command", "name"),
    [
        ("python3 -m unittest discover -q", "python3 -m unittest"),
        (".venv/bin/python -X dev -m pytest -q", "python -m pytest"),
        ("npm run test:unit -- --watch=SECRET", "npm run test:unit"),
        ("cd SECRET && npm test", "npm test"),
        ("cd SECRET\nnpm run build", "npm run build"),
        ("env KEY=SECRET timeout 60 cargo test SECRET", "cargo test"),
        ("uv run pytest SECRET.py", "uv run pytest"),
        ("git -C /SECRET commit -m 'SECRET words'", "git commit"),
        ("docker compose -f SECRET.yml up -d", "docker compose up"),
        ("make -C SECRET build", "make build"),
        ("./gradlew :SECRET:test", "gradlew"),
        ("pip install SECRET", "pip install"),
        # A path, an address, an option's value, quoted text and an expansion stay out.
        ("python3 SECRET.py", "python3"),
        ("python3 -c 'import SECRET'", "python3"),
        ("python3 -m 'SECRET'", "python3"),
        ("kubectl --token SECRET get pods", "kubectl"),
        ("kubectl --token secret get pods", "kubectl"),
        ("kubectl -s secret:8080 get pods", "kubectl"),
        ("npm run 'SECRET'", "npm run"),
        ("npm run $SECRET", "npm run"),
        ("npm https://SECRET", "npm"),
        ("make SECRET=1", "make"),
        ("docker run SECRET/image", "docker run"),
        ("npx SECRET", "npx"),
        ("sudo npm test SECRET", "sudo"),
        ("bash -c 'SECRET'", "bash"),
    ],
)
def test_a_command_is_named_with_the_public_words_that_tell_it_apart(command, name):
    record = Recorder()
    record.ask(0, "Run it")
    call = {"id": "c", "name": "shell", "arguments": {"command": command}}
    record.model(1, [("c", "shell", call["arguments"])])
    record.question(2, "q", call, f"Run: {command}", "fp")
    waiting = replay(record.events).snapshot(at(3)).timeline
    assert [row.text for row in waiting[-2:]] == [f"Command queued · {name}", f"Approval · {name}"]
    record.answer(3, "q", "fp")
    record.started(4, "c", "shell", f"Run: {command}", effects=("execute",))
    started = replay(record.events).snapshot(at(4)).timeline
    assert started[-1].text == f"Command started · {name}"
    record.finished(5, "c", exit_code=0)
    done = replay(record.events).snapshot(at(5)).timeline
    assert done[-1].text == f"Ran {name}" and done[-1].operation.subject == name
    for rows in (waiting, started, done):
        assert "secret" not in repr(rows).lower()


@pytest.mark.parametrize(
    "command",
    [
        # A line that is only an assignment, or begins with one.
        "AWS_SECRET_ACCESS_KEY=first/K7MDENG/secret",
        "PASSWORD='first/secret'",
        'PASSWORD="first/secret"',
        "URL=https://example.com/reset/secret | cat",
        "URL=https://example.com/reset/secret || true",
        "A=1 B=first/secret",
        "A=first/secret; B=first/secret",
        "(A=first/secret)",
        "A[0]=first/secret",
        "A[key]+=first/secret",
        "PATH+=/first/secret",
        "A=(first/secret other/secret)",
        # Quoted words, expansions and addresses that stand first.
        "'first/secret'",
        '"first/secret" --flag',
        "first'/secret'",
        "\\secret",
        "$HOME/secret",
        "${HOME}/secret",
        "${A:-first/secret}",
        "$(cat first/secret)",
        "`cat first/secret`",
        "https://example.com/reset/secret",
        # Redirections and here-strings.
        "> first/secret",
        "2> first/secret",
        "< first/secret",
        "&> first/secret",
        "{fd}> first/secret",
        "<<< first/secret",
        "<<secret\nfirst/secret\nsecret",
        "<(cat first/secret)",
        # The values of a wrapper's options.
        "env --chdir /first/secret",
        "env -C /first/secret",
        "env -P /first/secret",
        "env A=first/secret",
        "env 'A=first/secret'",
        "env A[0]=first/secret",
        "time -o /first/secret",
        "time -f secret",
        "timeout --signal secret 5 x",
        "exec -a secret x",
        # What follows a program.
        "python3 -c '-1' -m secret",
        "kubectl -n secret get",
        "gradle -g secret build",
        "rake -r secret test",
        "docker -l secret ps",
        "npm --token secret install",
        "npm run -x secret",
        "make A=first/secret",
    ],
)
def test_a_name_never_comes_from_a_value(command):
    record = Recorder()
    record.ask(0, "Run it")
    call = {"id": "c", "name": "shell", "arguments": {"command": command}}
    record.model(1, [("c", "shell", call["arguments"])])
    record.question(2, "q", call, f"Run: {command}", "fp")
    model = replay(record.events)
    waiting = model.snapshot(at(3))
    record.answer(3, "q", "fp")
    record.started(4, "c", "shell", f"Run: {command}", effects=("execute",))
    record.finished(5, "c", exit_code=0)
    done = replay(record.events).snapshot(at(6))
    assert "secret" not in repr((waiting.timeline, waiting.now, done.timeline))


@pytest.mark.parametrize(
    ("command", "name"),
    [
        ('"$VENV/bin/pytest" -q', "pytest"),
        ("'/usr/bin/python3' -m pytest", "python3 -m pytest"),
        ("env -u HOME -i A=1 pytest", "pytest"),
        ("env -C /srv npm test", "npm test"),
        ("env --unset HOME ls && pwd", "env"),
        ("command -v npm && npm test", "command"),
        ("time -p make build", "make build"),
        ("timeout --signal=KILL 5 npm test", "npm test"),
        ("> out.txt npm test", "npm test"),
        ("2>/dev/null ls", "ls"),
        ("python3 -Bu -X dev -m unittest", "python3 -m unittest"),
        ("./scripts/deploy.sh now", "deploy.sh"),
        ("~/bin/tool x", "tool"),
        ("/opt/g++ a.cc", "g++"),
    ],
)
def test_a_program_s_own_word_still_names_it(command, name):
    record = Recorder()
    record.ask(0, "Run it")
    record.model(1, [("c", "shell", {"command": command})])
    record.started(4, "c", "shell", f"Run: {command}", effects=("execute",))
    assert replay(record.events).snapshot(at(5)).timeline[-1].text == f"Command started · {name}"


def test_proposals_precede_dispatch_and_cancelled_undispatched_calls_keep_their_identity():
    log = Recorder()
    log.ask(0, "Do the work")
    proposal = log.add(
        1,
        {
            "type": "assistant_message",
            "content": [
                {"type": "tool_use", "id": "a", "name": "read", "arguments": {"path": "src/a.py"}},
                {
                    "type": "tool_use",
                    "id": "b",
                    "name": "shell",
                    "arguments": {"command": "TOKEN=private /bin/echo sensitive-argument"},
                },
            ],
        },
    )
    model = replay(log.events)
    a, b = model.snapshot(at(1)).timeline[-2:]
    assert (a.text, b.text) == ("Proposed read · a.py", "Command proposed · echo")
    assert a.running and b.running and a.key != b.key
    queued = log.add(
        2,
        {
            "type": "tool_call_requested",
            "call": {"id": "a", "name": "read", "arguments": {"path": "src/a.py"}},
        },
    )
    log.started(3, "a", "read", "Read src/a.py")
    start = log.events[-1]
    log.finished(4, "a")
    finish = log.events[-1]
    rejected = log.add(
        5, {"type": "tool_call_rejected", "call_id": "b", "error": {"code": "cancelled"}}
    )
    for event in log.events[2:]:
        model.feed(event)
        model.feed(event)  # The retry of a saved notification has the same seq.
    rows = {row.key: row for row in model.snapshot(at(5)).timeline}
    assert [(p.label, p.at_ms, p.seq) for p in rows[a.key].phases] == [
        ("Proposed", 1000, proposal["seq"]),
        ("Queued", 2000, queued["seq"]),
        ("Started", 3000, start["seq"]),
        ("Finished", 4000, finish["seq"]),
    ]
    assert rows[b.key].text == "Command skipped · echo" and rows[b.key].mark == "stopped"
    assert [p.seq for p in rows[b.key].phases] == [proposal["seq"], rejected["seq"]]
    assert "private" not in repr(rows) and "sensitive-argument" not in repr(rows)
    assert model.snapshot(at(5)).timeline == replay(log.events).snapshot(at(5)).timeline


def test_reused_call_ids_and_a_delayed_execution_record_do_not_overwrite_an_outcome():
    log = Recorder()
    log.ask(0, "Run checks")
    for offset, command in [(0, "pytest -q"), (4, "ruff check .")]:
        log.model(offset + 1, [("shared", "shell", {"command": command})])
        log.started(offset + 2, "shared", "shell", f"Run: {command}", effects=("execute",))
        log.finished(offset + 3, "shared", exit_code=1 if not offset else 0)
    expected = replay(log.events).snapshot(at(10)).timeline
    by_key = {r.key: r for r in expected if r.step_ids == ("shared",)}
    assert [(r.text, r.right) for r in by_key.values()] == [
        ("Ran pytest", "exit 1"),
        ("Ran ruff", "1s"),
    ]
    late = next(e for e in log.events if e["kind"]["type"] == "tool_started")
    model = replay([e for e in log.events if e is not late])
    model.feed(late)
    rows = {r.key: r for r in model.snapshot(at(10)).timeline if r.step_ids == ("shared",)}
    assert rows == by_key


def test_delayed_approval_request_recovers_its_own_timestamps_and_result_without_double_counting():
    log = Recorder()
    log.ask(0, "Read")
    call = {"id": "c", "name": "read", "arguments": {"path": "src/a.py"}}
    log.question(1, "q", call, "Read src/a.py", "fp")
    log.answer(4, "q", "fp")
    expected = replay(log.events).snapshot(at(5)).timeline[1]
    model = replay([log.events[0], log.events[2], log.events[1], log.events[2]])
    received = model.snapshot(at(5)).timeline[1]
    assert received == expected
    assert [(p.label, p.at_ms) for p in received.phases] == [
        ("Requested", 1000),
        ("Approved", 4000),
    ]


def test_steering_can_withdraw_an_approval_without_treating_it_as_a_user_decline():
    from gearfifth.policy import WITHDRAWN

    log = Recorder()
    log.ask(0, "Try it")
    call = {"id": "c", "name": "shell", "arguments": {"command": "make"}}
    log.model(1, [("c", "shell", call["arguments"])])
    log.question(2, "q", call, "Run: make", "fp")
    steer = log.add(
        3, {"type": "user_steering", "task": 1, "by": "user", "text": "private steering"}
    )
    log.answer(3, "q", "fp", decision="reject")
    log.add(
        4,
        {
            "type": "tool_call_rejected",
            "call_id": "c",
            "error": {"code": "approval_rejected", "message": WITHDRAWN},
        },
    )
    log.add(5, {"type": "steering_applied", "messages": [steer["seq"]]})
    rows = replay(log.events).snapshot(at(6)).timeline
    approval = next(r for r in rows if ":approval:" in r.key)
    assert (approval.right, approval.phases[-1].label) == ("withdrawn", "Withdrawn")
    assert next(r for r in rows if ":call:" in r.key).right == "withdrawn"
    assert next(r for r in rows if r.text == "Applied your guidance").right == "1 update"
    assert "private steering" not in repr(rows)


def test_exact_source_sequences_recover_an_earlier_interrupted_action_and_undo():
    log = Recorder()
    log.ask(0, "First")
    log.started(2, "same", "read", "Read first.py")
    started_first = log.events[-1]["seq"]
    log.add(100, {"type": "session_resumed", "stopped_task": 1})
    log.ask(101, "Second")
    log.started(102, "same", "read", "Read second.py")
    log.add(
        103,
        {
            "type": "action_outcome_unknown",
            "action": {"call_id": "same", "started_seq": started_first},
        },
    )
    log.add(104, {"type": "files_restored", "task": 1, "files": ["first.py"], "complete": True})
    shot = replay(log.events).snapshot(at(105))
    first, second = shot.earlier[0].timeline, shot.timeline
    first_read = next(row for row in first if row.step_ids == ("same",))
    assert [p.label for p in first_read.phases] == ["Started", "Outcome unconfirmed on resume"]
    assert first_read.phases[-1].at_ms == 103_000 and first_read.result_seq is None
    assert first[-1].text == "Restored files" and first[-1].at_ms == 104_000
    assert shot.earlier[0].duration_ms == 2000
    assert second[-1].running and [p.label for p in second[-1].phases] == ["Started"]


def test_only_the_launch_receipts_background_job_gets_attached_even_after_the_next_task():
    log = Recorder()
    log.ask(0, "Launch the worker")
    log.model(1, [("c", "background", {"command": "python worker.py --private"})])
    log.started(
        2, "c", "background", "Run: python worker.py --private", effects=("execute", "background")
    )
    log.events[-1]["kind"]["permission_source"] = "auto"
    log.events[-1]["kind"]["working_directory"] = "packages/backend"
    job_id = "job-0123456789ab"
    log.finished(3, "c", output=json.dumps({"id": job_id, "state": "starting"}))
    log.ended(4, "completed")
    log.ask(5, "Next task")
    model = replay(log.events)
    owned = {
        "id": job_id,
        "call_id": "c",
        "command": "python worker.py --private",
        "created_ms": at(2.1),
        "started_ms": at(2.2),
        "state": "running",
        "active": True,
    }
    foreign = {**owned, "id": "job-ffffffffffff"}
    assert model.jobs([]) is False
    assert model.jobs([foreign, {**owned, "call_id": "different"}]) is True
    assert all(":job:" not in r.key for r in model.snapshot(at(7)).earlier[0].timeline)
    assert model.jobs([owned, foreign]) is True  # same displayed jobs, new timeline owner
    assert model.jobs([owned, foreign]) is False
    shot = model.snapshot(at(8))
    running = next(r for r in shot.earlier[0].timeline if ":job:" in r.key)
    assert running.text == "Background job · worker.py" and running.running
    assert running.detail.count("Permission · Auto") == 1
    assert next(r for r in shot.earlier[0].timeline if ":call:" in r.key).right == "accepted"
    assert "Directory · packages/backend" in running.detail
    assert not any(line.startswith("Passed ·") for line in running.detail)
    ended = {
        **owned,
        "state": "exited",
        "active": False,
        "exit_code": 1,
        "test_counts": {"passed": 47, "failed": 3, "skipped": 2},
    }
    assert model.jobs([ended]) is True
    again = model.snapshot(at(9))
    job = next(r for r in again.earlier[0].timeline if r.key == running.key)
    assert (job.right, job.mark, job.running, job.result_seq) == ("exit 1", "failed", False, None)
    assert [(p.label, p.at_ms) for p in job.phases] == [
        ("Job created", 2100),
        ("Process started", 2200),
    ]
    assert "The job store gives no end time." in job.detail
    for line in (
        "Permission · Auto",
        "Directory · packages/backend",
        "Passed · 47",
        "Failed · 3",
        "Skipped · 2",
    ):
        assert job.detail.count(line) == 1
    assert model.jobs([ended]) is False
    assert model.snapshot(at(9)).earlier[0].timeline is again.earlier[0].timeline
    assert not any(":job:" in r.key for r in again.timeline) and "--private" not in repr(job)
    assert model.jobs([{**ended, "ended_ms": at(9)}]) is True
    archived = model.snapshot(at(9)).earlier[0].timeline
    job = next(row for row in archived if row.key == running.key)
    assert (job.phases[-1].label, job.phases[-1].at_ms) == ("Job ended", 9000)
    assert model.jobs([{**ended, "ended_ms": at(9), "log_bytes": 1234}]) is False
    assert model.jobs([]) is True
    assert model.jobs([]) is False


def test_auxiliary_work_has_public_metadata_and_keeps_private_payloads_out_of_the_timeline():
    log = Recorder()
    log.ask(0, "Private prompt")
    secret = "private source and account text"
    call = {"name": "task", "arguments": {"prompt": secret, "description": secret}}
    log.model(1, [("parent", call["name"], call["arguments"])])
    log.started(2, "parent", "task", "Task: " + secret)
    log.add(3, {"type": "helper_activity", "text": secret})
    log.add(
        4,
        {
            "type": "model_usage",
            "role": "subagent",
            "model": {"model": "test"},
            "usage": {"input_tokens": 100, "coverage": {"attempts": 2}},
        },
    )
    child = log.add(
        5,
        {
            "type": "helper_tool_finished",
            "parent_call_id": "parent",
            "call": {
                "id": "child",
                "name": "web_fetch",
                "arguments": {"url": "https://user:pass@example.org/path?private=secret"},
            },
            "result": {"call_id": "child", "status": "success", "output": secret},
        },
    )
    log.add(6, {"type": "helper_finished", "call_id": "parent", "requests": 2, "steps": [secret]})
    log.finished(7, "parent", output=secret)
    log.add(7, {"type": "result_shortened", "call_id": "parent", "text": secret})
    log.add(
        8,
        {
            "type": "model_usage",
            "role": "editor",
            "usage": {"output_tokens": 20, "coverage": {"attempts": 1}},
        },
    )
    log.model(8, text=secret, tokens=100)
    log.add(9, {"type": "warning", "message": secret})
    log.add(
        10, {"type": "compaction_failed", "error": {"code": "provider_timeout", "message": secret}}
    )
    log.ended(11, "completed")
    rows = replay(log.events).snapshot(at(12)).timeline
    assert all(
        value not in repr(rows)
        for value in (secret, "user:pass", "private=secret", "Private prompt")
    )
    parent = next(r for r in rows if r.step_ids == ("parent",))
    assert parent.text == "Ran subagent"
    assert [p.label for p in parent.phases] == [
        "Proposed",
        "Queued",
        "Started",
        "Subagent activity",
        "Subagent returned · 2 requests",
        "Finished",
        "Shortened result for model",
    ]
    assert parent.phases[3].seq is None
    nested = next(r for r in rows if r.result_seq == child["seq"])
    assert nested.text == "Subagent · Fetched example.org"
    assert next(r for r in rows if r.text == "Subagent request").detail == (
        "Model role · subagent",
        "100 input tokens",
        "2 provider attempts",
    )
    response = next(r for r in rows if r.text == "Model replied")
    assert [p.label for p in response.phases] == ["Usage recorded", "Response received"]
    assert {r.text for r in rows}.isdisjoint({"Editor request", "Reported a tool step"})
    assert next(r for r in rows if r.text == "Conversation summary failed").mark == "failed"


def test_team_changes_preserve_distinct_states_and_each_intermediate_record_and_worker_receipt():
    log = Recorder()
    log.ask(0, "Build together")
    team = "a" * 24
    for sec, state in [(1, "preparing"), (2, "running"), (3, "running"), (6, "partial")]:
        log.add(
            sec,
            {
                "type": "team_updated",
                "team_id": team,
                "state": state,
                "manifest": team,
                "sha256": str(sec) * 64,
            },
        )
    log.add(
        7,
        {
            "type": "team_message",
            "team": team,
            "workers": ["reader", "checker"],
            "text": "private team request",
            "by": "user",
        },
    )
    log.add(8, {"type": "team_message_applied", "team": team, "worker": "reader", "message": 5})
    log.add(9, {"type": "helper_activity", "text": "Team checker: working in a private copy"})
    log.add(10, {"type": "helper_activity", "text": "Team checker: not run (private reason)"})
    rows = replay(log.events).snapshot(at(12)).timeline
    states = [r for r in rows if r.text == "Team update"]
    assert [r.right for r in states] == ["preparing", "running", "partial"]
    assert [p.at_ms for p in states[1].phases] == [2000, 3000]
    assert next(r for r in rows if r.text == "Sent a team message").detail == (
        "Workers · reader, checker",
    )
    assert next(r for r in rows if r.text == "Worker approval · checker").right == "not run"
    assert "private team request" not in repr(rows) and "private reason" not in repr(rows)


def test_legacy_helper_summaries_and_search_arguments_retain_just_the_public_action():
    log = Recorder()
    log.ask(0, "Private search")
    for i, name in enumerate(("grep", "glob", "docs", "web_search")):
        args = {"path": "src", "pattern": "secret search", "query": "secret search"}
        log.model(i + 1, [(name, name, args)])
        log.add(
            i + 1,
            {"type": "tool_call_rejected", "call_id": name, "error": {"code": "invalid_arguments"}},
        )
    log.add(
        9,
        {
            "type": "helper_finished",
            "call_id": "old",
            "steps": [
                "Run: /bin/echo secret argument",
                "Search secret search",
                "Unrecognized secret source",
                "Read src/a.py",
            ],
        },
    )
    rows = replay(log.events).snapshot(at(10)).timeline
    assert [r.text for r in rows if r.text.startswith("Subagent ·")] == [
        "Subagent · Ran echo",
        "Subagent · Searched files",
        "Subagent · Reported a tool step",
        "Subagent · Read src/a.py",
    ]
    assert "secret" not in repr(rows)


def test_dispatched_model_requests_and_retries_keep_their_live_keys_times_and_sources_on_replay():
    log = Recorder()
    log.ask(0, "Report")
    model = replay(log.events)

    def live(seconds, event):
        model.feed({"kind": event, "ts_ms": at(seconds)})

    live(1.001, {"type": "model_request_started", "number": 1, "requested_ms": at(1)})
    waiting = model.snapshot(at(1.1)).timeline[-1]
    assert waiting.running and waiting.right == "waiting" and waiting.at_ms == 1000
    live(2.02, {"type": "model_retry", "attempt": 2, "of": 4, "reason": "private provider failure"})
    first_retry = model.snapshot(at(2.1)).timeline[-1]
    live(2.53, {"type": "model_retry", "attempt": 3, "of": 4, "reason": "private provider failure"})
    live(3.03, {"type": "assistant_delta", "text": "private streamed text"})
    assert (
        next(r for r in model.snapshot(at(3.2)).timeline if r.key == waiting.key).right == "writing"
    )
    timing = {
        "number": 1,
        "requested_ms": at(1),
        "first_text_ms": at(3),
        "ended_ms": at(4),
        "state": "received",
        "retries": [
            {"at_ms": at(2), "attempt": 2, "of": 4},
            {"at_ms": at(2.5), "attempt": 3, "of": 4},
        ],
    }
    usage = log.add(
        4.01, {"type": "model_usage", "role": "planner", "usage": {"coverage": {"attempts": 3}}}
    )
    result = log.add(
        4.02,
        {
            "type": "assistant_message",
            "content": [{"type": "text", "text": "private final"}],
            "activity": timing,
        },
    )
    model.feed(usage)
    model.feed(result)
    model.feed(result)
    rows = model.snapshot(at(5)).timeline
    assert rows == replay(log.events).snapshot(at(5)).timeline
    assert [(r.text, r.at_ms) for r in rows] == [
        ("Task started", 0),
        ("Retrying model request", 2000),
        ("Retrying model request", 2500),
        ("Model replied", 4000),
    ]
    assert rows[1].key == first_retry.key and rows[-1].key == waiting.key
    assert [r.right for r in rows[1:3]] == ["2/4", "3/4"]
    assert rows[1].seq == rows[2].seq == result["seq"]
    assert sorted((p.label, p.at_ms, p.seq) for p in rows[-1].phases) == sorted(
        [
            ("Request sent", 1000, result["seq"]),
            ("First response text", 3000, result["seq"]),
            ("Response received", 4000, result["seq"]),
            ("Usage recorded", 4010, usage["seq"]),
        ]
    )
    assert "private" not in repr(rows)


@pytest.mark.parametrize(
    ("first", "usage", "end", "expected"),
    [
        (1, 1, 1, ["Request sent", "First response text", "Usage recorded", "Response received"]),
        (2, 1, 2, ["Request sent", "Usage recorded", "First response text", "Response received"]),
        (1, 2, 1, ["Request sent", "First response text", "Response received", "Usage recorded"]),
    ],
)
def test_tied_model_times_keep_lifecycle_order_and_distinct_times_take_precedence(
    first, usage, end, expected
):
    log = Recorder()
    log.ask(0, "Inspect")
    model = replay(log.events)
    model.feed(
        {
            "ts_ms": at(1),
            "kind": {"type": "model_request_started", "number": 1, "requested_ms": at(1)},
        }
    )
    model.feed({"ts_ms": at(first), "kind": {"type": "assistant_delta", "text": "private text"}})
    model.feed(
        log.add(usage, {"type": "model_usage", "role": "editor", "usage": {"input_tokens": 8}})
    )
    model.feed(
        log.add(
            3,
            {
                "type": "assistant_message",
                "content": [{"type": "text", "text": "private result"}],
                "activity": {
                    "number": 1,
                    "requested_ms": at(1),
                    "ended_ms": at(end),
                    "first_text_ms": at(first),
                    "state": "received",
                },
            },
        )
    )
    rows = model.snapshot(at(4)).timeline
    assert rows == replay(log.events).snapshot(at(4)).timeline
    assert [p.label for p in rows[-1].phases] == expected
    assert [p.at_ms for p in rows[-1].phases] == sorted(
        [1000, first * 1000, usage * 1000, end * 1000]
    )


@pytest.mark.parametrize("timed", [False, True])
@pytest.mark.parametrize(
    ("role_usage", "expected"),
    [
        ({"input_tokens": 400, "output_tokens": 110}, {"400 input tokens", "110 output tokens"}),
        ({"input_tokens": 400}, {"400 input tokens", "30 output tokens"}),
        ({"input_tokens": None, "output_tokens": 0}, {"100 input tokens", "0 output tokens"}),
        ({}, {"100 input tokens", "30 output tokens"}),
        (None, {"100 input tokens", "30 output tokens"}),
    ],
)
def test_request_token_totals_use_the_native_response_only_for_missing_fields(
    timed, role_usage, expected
):
    log = Recorder()
    log.ask(0, "Report")
    if role_usage is not None:
        log.add(
            3,
            {
                "type": "model_usage",
                "role": "editor",
                "usage": {**role_usage, "coverage": {"attempts": 2}},
            },
        )
    response = {
        "type": "assistant_message",
        "content": [{"type": "text", "text": "Done"}],
        "usage": {"input_tokens": 100, "output_tokens": 30},
    }
    if timed:
        response["activity"] = {
            "number": 1,
            "requested_ms": at(1),
            "ended_ms": at(3),
            "state": "received",
        }
    log.add(3, response)
    log.add(4, {**response, "activity": None, "usage": {"input_tokens": 7, "output_tokens": 2}})
    first, second = (
        row for row in replay(log.events).snapshot(at(5)).timeline if row.text == "Model replied"
    )
    assert set(first.detail) == expected | (
        {"Model role · editor", "2 provider attempts"} if role_usage is not None else set()
    )
    assert len(first.detail) == len(set(first.detail))
    assert second.detail == ("7 input tokens", "2 output tokens")


def test_failed_stopped_and_recovered_requests_have_distinct_rows_without_inventing_a_reply():
    log = Recorder()
    log.ask(0, "Try")

    def timing(number, start, end, state):
        return {"number": number, "requested_ms": at(start), "ended_ms": at(end), "state": state}

    first = timing(1, 1, 2, "failed")
    auth = log.add(
        2.1,
        {
            "type": "error",
            "error": {"code": "provider_auth", "message": "private credentials"},
            "activity": first,
        },
    )
    ended = log.add(
        8,
        {
            "type": "turn_ended",
            "stop": "cancelled",
            "activity": {
                "model_requests": [first, timing(2, 3, 4, "failed"), timing(3, 5, 7, "stopped")]
            },
        },
    )
    rows = replay(log.events).snapshot(at(9)).timeline
    models = [r for r in rows if ":model:request:" in r.key]
    assert [(r.text, r.mark, r.at_ms, r.seq) for r in models] == [
        ("Provider authentication failed", "failed", 2000, auth["seq"]),
        ("Model request failed", "failed", 4000, ended["seq"]),
        ("Model request stopped", "stopped", 7000, ended["seq"]),
    ]
    assert [tuple(p.label for p in r.phases) for r in models] == [
        ("Request sent", "Request failed"),
        ("Request sent", "Request failed"),
        ("Request sent", "Request stopped"),
    ]
    assert not any(r.running for r in rows) and "private credentials" not in repr(rows)


def test_unrecognized_or_incomplete_timing_keeps_a_legacy_response_visible():
    log = Recorder()
    log.ask(0, "Try")
    log.add(1, {"type": "model_request_started", "number": True, "requested_ms": at(1)})
    log.add(
        2,
        {
            "type": "assistant_message",
            "content": [],
            "activity": {"number": 1, "state": [], "requested_ms": 0, "ended_ms": -1},
        },
    )
    clock = {
        "number": 7,
        "state": "received",
        "requested_ms": at(3),
        "ended_ms": at(4),
        "first_text_ms": "incorrect",
        "retries": [
            None,
            {"at_ms": at(2), "attempt": 2, "of": 4},
            {"attempt": True, "of": 4, "at_ms": at(3.5)},
        ],
    }
    log.add(5, {"type": "assistant_message", "content": [], "activity": clock})
    log.add(
        6,
        {
            "type": "turn_ended",
            "stop": "completed",
            "activity": {"model_requests": [None, {"number": {}, "state": []}]},
        },
    )
    rows = replay(log.events).snapshot(at(7)).timeline
    assert [r.key for r in rows if ":model:" in r.key] == [
        "task:1:model:1",
        "task:1:model:request:7",
    ]
    assert not any(r.mark == "retry" for r in rows)
    assert [p.label for p in rows[2].phases] == ["Request sent", "Response received"]


def test_fast_tools_and_approvals_report_the_actual_journal_resolution():
    log = Recorder()
    log.ask(0, "Edit")
    call = {"id": "w", "name": "write", "arguments": {"path": "level.py"}}
    log.model(1, [("w", "write", call["arguments"])])
    log.question(1.010, "q", call, "Write level.py", "fp")
    log.answer(1.010, "q", "fp")
    log.started(1.038, "w", "write", "Write level.py", effects=("write",))
    log.finished(1.048, "w")
    log.started(1.100, "s", "shell", "Run: true", effects=("execute",))
    log.finished(1.100, "s", exit_code=0)
    rows = replay(log.events).snapshot(at(2)).timeline
    assert "Waited <1 ms" in next(r for r in rows if ":approval:" in r.key).detail
    assert "Took 10 ms" in next(r for r in rows if r.key.endswith("call:w")).detail
    assert next(r for r in rows if r.key.endswith("call:s")).right == "<1 ms"


async def test_a_real_scripted_agent_and_reopened_session_produce_the_same_public_timeline(
    tmp_path,
):
    from test_core import answer, call, setup

    from gearfifth.session import Session

    retry = {"type": "retrying", "attempt": 2, "of": 3, "reason": "private provider notice"}
    agent, _, session, project, _ = setup(
        tmp_path,
        [[retry, *call("read", {"path": "a.txt"}, "read-a")], answer("private final response")],
    )
    (project / "a.txt").write_text("private file contents")
    model = ActivityModel()
    running_keys = []

    def observe(event):
        now = time.time_ns() // 1_000_000
        model.feed(event if "kind" in event else {"ts_ms": now, "kind": event})
        if event.get("type") == "model_request_started":
            running_keys.append(
                next(r.key for r in reversed(model.snapshot(now).timeline) if r.running)
            )

    agent.event_sink = observe
    try:
        report = await agent.run_task("Private task prompt")
        assert report["stop"] == "completed"
        now = session.events[-1]["ts_ms"]
        live = model.snapshot(now).timeline
    finally:
        agent.close()
        await agent.tools.close()
        session.close()
    reopened = Session(session.directory, session.id, resume=True)
    try:
        saved = replay(reopened.events).snapshot(now).timeline
        assert saved == live
        assert [r.key for r in saved if ":model:request:" in r.key] == running_keys
        assert len(running_keys) == 2 and sum(r.mark == "retry" for r in saved) == 1
        read = next(r for r in saved if r.step_ids == ("read-a",))
        assert [p.label for p in read.phases] == ["Proposed", "Queued", "Started", "Finished"]
        assert all(
            value not in repr(saved)
            for value in (
                "private final response",
                "private provider notice",
                "Private task prompt",
                "private file contents",
            )
        )
    finally:
        reopened.close()


@pytest.mark.parametrize(
    ("usage", "qualifier"),
    [
        (
            {"input_tokens": 12, "coverage": {"attempts": 2, "incomplete_attempts": 1}},
            "Token counts are partial",
        ),
        (
            {"input_tokens": 0, "coverage": {"attempts": 1, "incomplete_attempts": 1}},
            "Token counts are partial",
        ),
        ({"coverage": {"attempts": 1, "incomplete_attempts": 1}}, "Total token usage unknown"),
        (
            {
                "input_tokens": 0,
                "output_tokens": 0,
                "coverage": {"attempts": 1, "incomplete_attempts": 0},
            },
            None,
        ),
        ({"input_tokens": 12}, None),
        ({"input_tokens": 12, "coverage": {"attempts": 1}}, None),
        ({"input_tokens": 12, "coverage": {"attempts": 1, "incomplete_attempts": True}}, None),
        ({"input_tokens": 12, "coverage": {"attempts": 1, "incomplete_attempts": 5}}, None),
    ],
)
def test_request_and_task_details_distinguish_partial_observations(usage, qualifier):
    log = Recorder()
    log.ask(0, "Review")
    log.add(1, {"type": "model_usage", "role": "editor", "usage": usage})
    log.add(2, {"type": "assistant_message", "content": [{"type": "text", "text": "Done"}]})
    log.add(3, {"type": "turn_ended", "stop": "completed", "usage": usage})
    model = replay(log.events)
    model.feed(log.events[-1])
    observed = [
        r for r in model.snapshot(at(4)).timeline if r.text in {"Model replied", "Task completed"}
    ]
    assert len(observed) == 2
    for row in observed:
        assert set(row.detail) & {"Token counts are partial", "Total token usage unknown"} == (
            {qualifier} if qualifier else set()
        )
        if "input_tokens" in usage:
            assert f"{usage['input_tokens']} input tokens" in row.detail
        if "output_tokens" in usage:
            assert f"{usage['output_tokens']} output tokens" in row.detail


@pytest.mark.parametrize(
    "source, note",
    [
        ("auto", "Permission · Auto"),
        ("sandbox", "Permission · Sandbox"),
        ("session", "Permission · Reused session approval"),
        ("approved_once", "Permission · Approved once"),
        ("approved_session", "Permission · Approved for this session"),
        ("trusted_tools", "Permission · Trusted MCP tools"),
        ("unexpected private text", None),
        (None, None),
    ],
)
def test_steps_keep_only_recorded_permission_sources_after_replay(source, note):
    log = Recorder()
    log.ask(0, "Run the tests")
    log.model(1, [("s", "shell", {"command": "pytest"})])
    log.started(2, "s", "shell", "Run: pytest", effects=("execute",))
    if source:
        log.events[-1]["kind"]["permission_source"] = source
    model = replay(log.events)
    started = model.snapshot(at(2)).timeline[-1]
    log.finished(4, "s", exit_code=1, output="private failure body")
    model.feed(log.events[-1])
    done = model.snapshot(at(5)).timeline[-1]
    assert done.mark == "failed"
    assert done == replay(log.events).snapshot(at(5)).timeline[-1]
    for step in (started, done):
        assert "private" not in repr(step)
        assert [line for line in step.detail if line.startswith("Permission")] == (
            [note] if note else []
        )


@pytest.mark.parametrize("folder", ["", ".", "..", "/tmp/backend", "app/../sub", "a\nb", "a//b"])
def test_step_hides_invalid_directory_and_incomplete_counts(folder):
    log = Recorder()
    log.ask(0, "Check tests")
    log.model(1, [("s", "shell", {"command": "pytest"})])
    log.started(2, "s", "shell", "Run: pytest", effects=("execute",))
    log.events[-1]["kind"].update(working_directory=folder, permission_source="auto")
    log.finished(
        3, "s", exit_code=0, truncated=True, test_counts={"passed": 2, "failed": 0, "skipped": 0}
    )
    row = replay(log.events).snapshot(at(4)).timeline[-1]
    assert "Permission · Auto" in row.detail
    assert not any(
        line.startswith(("Directory ·", "Passed ·", "Failed ·", "Skipped ·")) for line in row.detail
    )


def test_step_uses_the_test_exit_code_for_a_successful_undo_check():
    log = Recorder()
    log.ask(0, "Check the change")
    log.started(
        1, "s", "tdd_change_check", "Undo edit, then run: pytest", effects=("write", "execute")
    )
    log.events[-1]["kind"]["working_directory"] = "packages/backend"
    log.finished(2, "s", test_exit_code=1, test_counts={"passed": 1, "failed": 1, "skipped": 0})
    row = replay(log.events).snapshot(at(3)).timeline[-1]
    assert row.mark != "failed"
    assert "Directory · packages/backend" in row.detail
    assert "Failed · 1" in row.detail


def test_steps_fold_only_the_launch_receipt_of_the_matching_job():
    from gearfifth.work_panel import activity_steps

    log = Recorder()
    log.ask(0, "Run two background commands")
    job = "job-0123456789ab"
    for offset, command in [(0, "python worker.py"), (4, "python other.py")]:
        log.model(offset + 1, [("same", "background", {"command": command})])
        log.started(
            offset + 2, "same", "background", f"Run: {command}", effects=("execute", "background")
        )
        if offset:
            log.finished(offset + 3, "same", status="failed")
        else:
            log.finished(offset + 3, "same", output=json.dumps({"id": job}))
    model = replay(log.events)
    model.jobs(
        [{"id": job, "call_id": "same", "state": "running", "active": True, "created_ms": at(2)}]
    )
    rows = model.snapshot(at(8)).timeline
    calls = [r for r in rows if ":call:" in r.key]
    assert len(calls) == 2 and calls[1].mark == "failed"
    steps = activity_steps(rows)
    assert calls[0] not in steps and calls[1] in steps
    assert [r.job_id for r in steps if r.job_id] == [job]
