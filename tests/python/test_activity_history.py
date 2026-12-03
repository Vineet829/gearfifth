"""The folder's saved sessions as rows for the Activity panel's forecasts
(activity_history.py): recorded session files in a temporary home in, exact rows out."""

import json
import os
import threading

import pytest

from gearfifth import activity_history
from gearfifth.activity_history import RowMaker, folder_rows, read_in_background, rows_from_events
from gearfifth.session import parse_log

T0 = 1_800_000_000_000
WORKSPACE = "/work/project"
SESSION = "20261101T090000Z-0000000a"


def at(seconds: float) -> int:
    return T0 + round(seconds * 1000)


class Log:
    """A session's events as Gear Fifth records them; times are seconds since T0."""

    def __init__(
        self, session=SESSION, start=0.0, workspace=WORKSPACE, approval="ask", os_box=False
    ):
        self.session, self.start, self.events = session, start, []
        self.add(
            -5,
            {
                "type": "session_started",
                "workspace": workspace,
                "model": {"provider": "local", "model": "qwen3-coder"},
                "mode": "build",
                "approval": approval,
                "enforcement": {"kind": "os", "fs": "workspace_write"}
                if os_box
                else {"kind": "host"},
                "limits": {},
                "instructions": [],
                "gearfifth_version": "0.3.0",
            },
        )

    def add(self, at_s, kind):
        self.events.append(
            {
                "v": 1,
                "session": self.session,
                "seq": len(self.events) + 1,
                "ts_ms": at(self.start + at_s),
                "kind": kind,
            }
        )
        return self.events[-1]["seq"]

    def reply(self, at_s, stop="tool_use"):
        self.add(at_s, {"type": "assistant_message", "content": [], "stop": {"kind": stop}})

    def call(self, at_s, call_id, tool, arguments):
        self.add(
            at_s,
            {
                "type": "tool_call_requested",
                "call": {"id": call_id, "name": tool, "arguments": arguments},
            },
        )

    def question(self, at_s, request_id, call_id, tool, summary):
        action = {"call": {"id": call_id, "name": tool}, "summary": summary, "effects": ["execute"]}
        self.add(
            at_s, {"type": "approval_requested", "request": {"id": request_id, "action": action}}
        )

    def answer(self, at_s, request_id, decision="approve", scope="once"):
        self.add(
            at_s,
            {
                "type": "approval_resolved",
                "request_id": request_id,
                "fingerprint": "f",
                "policy_revision": 1,
                "response": {"decision": decision, "scope": scope},
                "by": "user",
            },
        )

    def started(self, at_s, call_id, tool, summary, effects=("execute",)):
        self.add(
            at_s,
            {
                "type": "tool_started",
                "call_id": call_id,
                "tool": tool,
                "fingerprint": "f",
                "effects": list(effects),
                "summary": summary,
            },
        )

    def finished(self, at_s, call_id, exit_code=None, error=None, output=""):
        result = {"call_id": call_id, "status": "failed" if error else "success", "output": output}
        if exit_code is not None:
            result["exit_code"] = exit_code
        if error:
            result["error"] = {"code": error, "message": error}
        self.add(at_s, {"type": "tool_finished", "result": result})

    def write(self, home):
        folder = home / ".gearfifth/sessions"
        folder.mkdir(parents=True, exist_ok=True)
        data = b"".join(json.dumps(event).encode() + b"\n" for event in self.events)
        assert parse_log(data)["partial_tail"] is None  # a log the session module reads
        path = folder / f"{self.session}.jsonl"
        path.write_bytes(data)
        return path


EDIT = "Edit src/names.py\n--- src/names.py\n+++ src/names.py\n@@ -1 +1 @@\n-a\n+b\n"


def task(log, test_command="pytest -q", read_output=""):
    """The model reads, asks to run the tests (yes), they fail, it edits, they pass, it
    answers. Returns the task's id."""
    seq = log.add(0, {"type": "user_message", "text": "Lower the names in the parser"})
    log.reply(1.5)
    log.call(1.5, "c1", "read", {"path": "src/names.py"})
    log.started(1.6, "c1", "read", "Read src/names.py", ("read",))
    log.finished(1.9, "c1", output=read_output)
    log.reply(3.9)
    log.call(3.9, "c2", "shell", {"command": test_command})
    log.question(4.0, "q1", "c2", "shell", f"Run: {test_command}")
    log.answer(7.0, "q1")
    log.started(7.0, "c2", "shell", f"Run: {test_command}")
    log.finished(11.0, "c2", exit_code=1, error="command_failed")
    log.reply(13.0)
    log.call(13.0, "c3", "edit", {"path": "src/names.py"})
    log.started(13.1, "c3", "edit", EDIT, ("write",))
    log.finished(13.3, "c3")
    log.reply(14.0)
    log.call(14.0, "c4", "shell", {"command": test_command})
    log.started(14.1, "c4", "shell", f"Run: {test_command}")
    log.finished(17.1, "c4", exit_code=0)
    log.reply(19.0, "end_turn")
    log.add(19.0, {"type": "turn_ended", "stop": "completed"})
    return f"{log.session}:{seq}"


def step(
    task_id, ts, tool, subject, kind, ms, after, *, asked=False, answer="", code=None, failed=False
):
    return {
        "type": "step",
        "task": task_id,
        "ts_ms": ts,
        "tool": tool,
        "subject": subject,
        "kind": kind,
        "duration_ms": ms,
        "asked": asked,
        "answer": answer,
        "exit_code": code,
        "failed": failed,
        "after": after,
        "permission": "ask",
    }


def model(task_id, ts, ms, name="qwen3-coder"):
    return {"type": "model", "task": task_id, "ts_ms": ts, "model": name, "duration_ms": ms}


def test_a_recorded_task_becomes_exact_rows():
    log = Log()
    task_id = task(log)
    assert task_id == f"{SESSION}:2"
    assert rows_from_events(log.events) == [
        model(task_id, at(0), 1_500),
        step(task_id, at(1.6), "read", "src/names.py", "read", 300, "start"),
        model(task_id, at(1.9), 2_000),
        # From the request to the question.
        {
            "type": "stretch",
            "task": task_id,
            "ts_ms": at(0),
            "permission": "ask",
            "duration_ms": 4_000,
            "ended_by": "question",
        },
        # Asked before it started: its time leaves the wait out, and it follows the read.
        step(
            task_id,
            at(7),
            "shell",
            "pytest -q",
            "run",
            4_000,
            "read",
            asked=True,
            answer="yes",
            code=1,
            failed=True,
        ),
        model(task_id, at(11), 2_000),
        step(task_id, at(13.1), "edit", "src/names.py", "edit", 200, "test_failed"),
        model(task_id, at(13.3), 700),
        step(task_id, at(14.1), "shell", "pytest -q", "run", 3_000, "edit", code=0),
        model(task_id, at(17.1), 1_900),
        # From the answer to the end.
        {
            "type": "stretch",
            "task": task_id,
            "ts_ms": at(7),
            "permission": "ask",
            "duration_ms": 12_000,
            "ended_by": "end",
        },
        {
            "type": "end",
            "task": task_id,
            "ts_ms": at(19),
            "after": "test_passed",
            "stop": "completed",
            "permission": "ask",
        },
    ]


def test_the_rows_are_plain_data_and_the_live_maker_gives_them_as_they_happen():
    log = Log()
    task(log)
    maker, live = RowMaker(), []
    for event in log.events:
        made = maker.feed(event)
        live.extend(made)
        if event["kind"]["type"] == "tool_finished" and event["kind"]["result"]["call_id"] == "c1":
            assert [row["type"] for row in made] == ["step"]  # at once, not at the task's end
    assert live == rows_from_events(log.events)
    assert json.loads(json.dumps(live)) == live
    assert maker.feed({"kind": "not an event"}) == [] and maker.feed(None) == []


def test_a_no_is_a_step_that_never_ran_and_the_next_step_follows_the_answer():
    log = Log()
    seq = log.add(0, {"type": "user_message", "text": "Clean up"})
    task_id = f"{SESSION}:{seq}"
    log.reply(1)
    log.call(1, "c1", "shell", {"command": "rm -r build"})
    log.question(1.1, "q1", "c1", "shell", "Run: rm -r build")
    log.answer(5, "q1", decision="reject")
    log.add(
        5,
        {
            "type": "tool_call_rejected",
            "call_id": "c1",
            "error": {"code": "approval_denied", "message": "no"},
        },
    )
    log.reply(6)
    log.call(6, "c2", "list", {"path": "build"})
    log.started(6.1, "c2", "list", "List build", ("read",))
    log.finished(6.2, "c2")
    log.reply(7, "end_turn")
    log.add(7, {"type": "turn_ended", "stop": "completed"})
    rows = rows_from_events(log.events)
    steps = [row for row in rows if row["type"] == "step"]
    assert steps == [
        step(task_id, at(1.1), "shell", "rm -r build", "run", 0, "start", asked=True, answer="no"),
        step(task_id, at(6.1), "list", "build", "read", 100, "answer"),
    ]
    assert [row["duration_ms"] for row in rows if row["type"] == "model"] == [1_000, 1_000, 800]


def test_a_stopped_task_ends_with_its_stop_and_its_stopped_step_is_left_out():
    # Your stop is your own turn, not a need: the stretch it cuts short is no sample.
    log = Log()
    seq = log.add(0, {"type": "user_message", "text": "Run the tests"})
    task_id = f"{SESSION}:{seq}"
    log.reply(1)
    log.call(1, "c1", "shell", {"command": "pytest"})
    log.started(1.1, "c1", "shell", "Run: pytest")
    log.finished(9, "c1", error="cancelled")
    log.add(9, {"type": "turn_ended", "stop": "cancelled"})
    assert rows_from_events(log.events) == [
        model(task_id, at(0), 1_000),
        {
            "type": "end",
            "task": task_id,
            "ts_ms": at(9),
            "after": "start",
            "stop": "cancelled",
            "permission": "ask",
        },
    ]


def test_an_unfinished_task_gives_no_saved_rows():
    log = Log()
    log.add(0, {"type": "user_message", "text": "Read the notes"})
    log.reply(1)
    log.call(1, "c0", "read", {"path": "notes.md"})
    log.started(1.1, "c0", "read", "Read notes.md", ("read",))
    log.finished(1.2, "c0")
    assert rows_from_events(log.events) == []  # Gear Fifth stopped before the task ended
    log.add(30, {"type": "session_resumed", "last_seq": 6, "partial_tail": None, "uncertain": []})
    log.start = 40
    later = task(log)
    assert {row["task"] for row in rows_from_events(log.events)} == {later}


def test_a_note_starts_a_new_stretch():
    log = Log()
    seq = log.add(0, {"type": "user_message", "text": "Tidy the notes"})
    log.reply(2)
    log.add(3, {"type": "user_steering", "task": seq, "text": "Keep the headings", "by": "user"})
    log.reply(5, "end_turn")
    log.add(5, {"type": "turn_ended", "stop": "completed"})
    stretches = [row for row in rows_from_events(log.events) if row["type"] == "stretch"]
    assert [(row["ts_ms"], row["duration_ms"], row["ended_by"]) for row in stretches] == [
        (at(3), 2_000, "end")
    ]
    # Held by a rule, then going on: the hold lies between two stretches.
    maker = RowMaker()
    rows = []
    for event in log.events[:3]:
        rows += maker.feed(event)
    for seconds, kind in (
        (2.5, {"type": "task_held", "point": "call", "by": "rule", "rule": "r1"}),
        (9, {"type": "task_resumed", "how": "go_on"}),
        (
            10,
            {"type": "user_note", "task": seq, "step": "c1", "text": "Keep it short", "at": "next"},
        ),
        (12, {"type": "turn_ended", "stop": "completed"}),
    ):
        rows += maker.feed(
            {"v": 1, "session": SESSION, "seq": 9, "ts_ms": at(seconds), "kind": kind}
        )
    stretches = [row for row in rows if row["type"] == "stretch"]
    assert [(row["ts_ms"], row["duration_ms"], row["ended_by"]) for row in stretches] == [
        (at(0), 2_500, "hold"),
        (at(10), 2_000, "end"),
    ]


def test_a_hold_by_you_cuts_a_stretch_short_and_leaves_no_sample():
    log = Log()
    log.add(0, {"type": "user_message", "text": "Tidy the notes"})
    log.reply(2)
    for seconds, kind in (
        (3, {"type": "task_held", "point": "turn", "by": "you", "rule": ""}),
        (8, {"type": "task_resumed", "how": "go_on"}),
        (11, {"type": "turn_ended", "stop": "completed"}),
    ):
        log.add(seconds, kind)
    stretches = [row for row in rows_from_events(log.events) if row["type"] == "stretch"]
    assert [(row["ts_ms"], row["duration_ms"], row["ended_by"]) for row in stretches] == [
        (at(8), 3_000, "end")
    ]


def test_permissions_and_models_follow_the_session():
    log = Log()
    log.add(
        -1,
        {
            "type": "policy_changed",
            "revision": 2,
            "by": "user",
            "summary": "Switched to Auto",
            "approval": "auto",
            "enforcement": {"kind": "host"},
        },
    )
    log.add(
        -1,
        {
            "type": "model_changed",
            "from": {},
            "to": {"provider": "local", "model": "big  coder"},
            "by": "user",
        },
    )
    task(log)
    rows = rows_from_events(log.events)
    assert {row["permission"] for row in rows if "permission" in row} == {"auto"}
    assert {row["model"] for row in rows if row["type"] == "model"} == {"big coder"}
    boxed = Log(approval="auto", os_box=True)
    task(boxed)
    assert {row["permission"] for row in rows_from_events(boxed.events) if "permission" in row} == {
        "sandbox"
    }


def test_a_forked_session_leaves_out_the_tasks_it_copied():
    log = Log()
    task(log)
    log.add(
        20,
        {
            "type": "session_forked",
            "from": "20261031T090000Z-0000000f",
            "after_task": 2,
            "parent_seq": 21,
        },
    )
    second = task(log)
    assert {row["task"] for row in rows_from_events(log.events)} == {second}


@pytest.mark.parametrize(
    ("command", "after"),
    [
        ("python -m pytest -k names", "test_passed"),
        ("npm test", "test_passed"),
        ("cd web && npm test", "test_passed"),
        ("cd web\nnpm test", "test_passed"),
        # Its status says nothing of the tests: it ran, and that is all.
        ("pytest -q | tail -5", "run"),
        ("pytest -q; echo done", "run"),
        ("grep -rn pytest .", "run"),
    ],
)
def test_a_test_run_is_named_by_signs(command, after):
    log = Log()
    task(log, test_command=command)
    rows = rows_from_events(log.events)
    assert [row["after"] for row in rows if row["type"] in {"step", "end"}][-2:] == ["edit", after]


def test_paths_inside_the_folder_are_named_as_the_panel_names_them():
    log = Log()
    seq = log.add(0, {"type": "user_message", "text": "Read it"})
    log.reply(1)
    log.call(1, "c1", "read", {"path": f"{WORKSPACE}/src/names.py"})
    log.started(1.1, "c1", "read", f"Read {WORKSPACE}/src/names.py", ("read",))
    log.finished(1.2, "c1")
    log.reply(2, "end_turn")
    log.add(2, {"type": "turn_ended", "stop": "completed"})
    rows = rows_from_events(log.events)
    assert [row["subject"] for row in rows if row["type"] == "step"] == ["src/names.py"]
    assert rows[0]["task"] == f"{SESSION}:{seq}"


# ------------------------------------------------------------------ the folder's sessions


def test_this_folders_sessions_are_read_oldest_task_first_without_the_open_one(tmp_path):
    home = tmp_path / "home"
    older, newer, open_one = (f"20261101T09000{n}Z-0000000{n}" for n in range(3))
    task_older = task(log := Log(older, start=0))
    older_path = log.write(home)
    task_newer = task(log := Log(newer, start=100))
    newer_path = log.write(home)
    task(log := Log("20261101T090009Z-00000009", start=200, workspace="/work/other"))
    log.write(home)
    task(log := Log(open_one, start=300))
    log.write(home)
    os.utime(older_path, (1_000, 1_000))
    os.utime(newer_path, (2_000, 2_000))
    rows = folder_rows(home, WORKSPACE, open_session=open_one)
    assert list(dict.fromkeys(row["task"] for row in rows)) == [task_older, task_newer]
    assert rows == _rows(older, 0) + _rows(newer, 100)
    # Deleting a session forgets it.
    older_path.unlink()
    assert {row["task"] for row in folder_rows(home, WORKSPACE, open_session=open_one)} == {
        task_newer
    }


def _rows(session, start):
    log = Log(session, start=start)
    task(log)
    return rows_from_events(log.events)


def test_only_the_newest_tasks_are_kept(tmp_path, monkeypatch):
    home = tmp_path / "home"
    ids = []
    for index in range(3):
        log = Log(f"20261101T09000{index}Z-0000000{index}", start=index * 100)
        ids.append(task(log))
        path = log.write(home)
        os.utime(path, (1_000 + index, 1_000 + index))
    monkeypatch.setattr(activity_history, "MAX_TASKS", 2)
    assert list(dict.fromkeys(row["task"] for row in folder_rows(home, WORKSPACE))) == ids[1:]


def test_a_huge_and_a_damaged_session_file_are_passed_over(tmp_path, monkeypatch):
    home = tmp_path / "home"
    good = Log("20261101T090000Z-0000000a")
    kept = task(good)
    good_path = good.write(home)
    huge = Log("20261101T090001Z-0000000b", start=100)
    task(huge, read_output="x" * 200_000)
    huge.write(home)
    monkeypatch.setattr(activity_history, "MAX_FILE_BYTES", good_path.stat().st_size + 1_000)
    damaged = Log("20261101T090002Z-0000000c", start=200)
    task(damaged)
    path = damaged.write(home)
    lines = path.read_bytes().splitlines(keepends=True)
    path.write_bytes(b"".join(lines[:5]) + b'{"v": 1, "seq": 6, "not json\n' + b"".join(lines[6:]))
    cut = Log("20261101T090003Z-0000000d", start=300)
    task(cut)
    path = cut.write(home)
    path.write_bytes(path.read_bytes()[:-20])  # a crash while appending: its last task is open
    assert {row["task"] for row in folder_rows(home, WORKSPACE)} == {kept}


def test_the_reading_stops_at_its_time_bound(tmp_path, monkeypatch):
    home = tmp_path / "home"
    newest = None
    for index in range(3):
        log = Log(f"20261101T09000{index}Z-0000000{index}", start=index * 100)
        newest = task(log)
        os.utime(log.write(home), (1_000 + index, 1_000 + index))
    monkeypatch.setattr(activity_history, "MAX_SECONDS", -1.0)
    assert {row["task"] for row in folder_rows(home, WORKSPACE)} == {
        newest
    }  # one file, then out of time


def test_the_reading_stops_at_its_byte_bound(tmp_path, monkeypatch):
    home = tmp_path / "home"
    sizes = []
    for index in range(3):
        log = Log(f"20261101T09000{index}Z-0000000{index}", start=index * 100)
        task(log)
        path = log.write(home)
        os.utime(path, (1_000 + index, 1_000 + index))
        sizes.append(path.stat().st_size)
    monkeypatch.setattr(activity_history, "MAX_TOTAL_BYTES", sizes[2] + sizes[1] + 10)
    assert len({row["task"] for row in folder_rows(home, WORKSPACE)}) == 2


def test_no_sessions_folder_gives_no_rows(tmp_path):
    assert folder_rows(tmp_path / "home", WORKSPACE) == []


def test_the_background_read_delivers_once_and_never_raises(tmp_path, monkeypatch):
    home = tmp_path / "home"
    open_one = Log("20261101T090009Z-00000009", start=300)
    task(open_one)
    open_one.write(home)
    earlier = Log("20261101T090000Z-0000000a")
    kept = task(earlier)
    earlier.write(home)
    delivered, faults = [], []
    monkeypatch.setattr(threading, "excepthook", faults.append)
    thread = read_in_background(home, open_one.session, delivered.append)
    thread.join(10)
    assert thread.daemon and not thread.is_alive()
    assert [{row["task"] for row in rows} for rows in delivered] == [{kept}]

    def broken(*_args):
        raise RuntimeError("a fault while reading")

    monkeypatch.setattr(activity_history, "folder_rows", broken)
    delivered.clear()
    read_in_background(home, open_one.session, delivered.append).join(10)
    read_in_background(home, "../outside", delivered.append).join(10)
    read_in_background(home, "20261101T090008Z-00000008", delivered.append).join(10)  # no such log
    monkeypatch.setattr(activity_history, "folder_rows", lambda *_args: [])
    read_in_background(home, open_one.session, broken).join(10)  # the screen's loop has closed
    assert delivered == [] and faults == []


# ------------------------------------------------------------------ in the full screen

HISTORY_LOG = r"""
from gearfifth.activity import ActivityModel as _Model
_history = _Model.history
def _logged(self, rows):
    with Path("history.jsonl").open("a") as log:
        log.write(json.dumps(sorted({row["task"] for row in rows})) + "\n")
    return _history(self, rows)
_Model.history = _logged
"""


def test_the_full_screen_gives_the_panel_this_folders_history(tmp_path):
    from test_terminal_interactive import DRIVER, PtyClient

    client = PtyClient(tmp_path, driver=DRIVER.replace("cli.main()", HISTORY_LOG + "cli.main()"))
    try:
        earlier = Log(workspace=str(client.project.resolve()))
        kept = task(earlier)
        earlier.write(client.home)
        client.until("plan › ")
        client.send("quick\r")
        client.until("NEXT_TASK_COMPLETED")
        log = client.project / "history.jsonl"
        client.until_condition(log.exists)
        client.send("/quit\r")
        client.until("Saved.")
        assert client.wait(timeout=10) == 0
    finally:
        client.close()
    assert [json.loads(line) for line in log.read_text().splitlines()] == [[kept]]


def test_a_session_seen_without_a_running_loop_starts_no_reading(tmp_path, monkeypatch):
    """The screen's model learns the folder's history from the first event that names
    its session; with no loop to hand the rows to, nothing is read and nothing raised."""
    import io

    from prompt_toolkit import PromptSession
    from prompt_toolkit.data_structures import Size
    from prompt_toolkit.input import create_pipe_input
    from prompt_toolkit.output.vt100 import Vt100_Output

    from gearfifth.terminal_screen import TerminalScreen

    started = []
    monkeypatch.setattr(activity_history, "read_in_background", lambda *args: started.append(args))
    output = Vt100_Output(io.StringIO(), lambda: Size(rows=24, columns=80), term="xterm-256color")
    with create_pipe_input() as keys:
        screen = TerminalScreen(PromptSession(input=keys, output=output), lambda: None)
        screen.observe(Log().events[0])
        screen.observe(
            {**Log().events[0], "seq": 2, "kind": {"type": "user_message", "text": "Hi"}}
        )
    assert started == []
