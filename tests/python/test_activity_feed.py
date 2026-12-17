"""The packets of a session's activity: rows, the words beside them and their bounds."""

import json
from types import SimpleNamespace

import pytest
from activity_fixtures import (
    HISTORY,
    T0,
    Recorder,
    example_events,
    held_events,
    helper_events,
    long_events,
    slipping_events,
    stopped_events,
)

from gearfifth.activity_feed import (
    COMMAND_CHARACTERS,
    EARLIER_BYTES,
    PACKET_BYTES,
    ROWS,
    ActivityFeed,
    View,
    encoded_bytes,
    shown,
    words,
)
from gearfifth.providers import common

FACTS = {"holding": False, "can_control": True}
JOURNALS = (
    example_events,
    stopped_events,
    long_events,
    helper_events,
    held_events,
    slipping_events,
)


def task(recorder, steps, *, start=0.0, end=True):
    """A task of ``steps`` reads, edits and runs, every tenth run a failure."""
    now = start
    recorder.ask(now, f"Work through {steps} steps")
    for number in range(steps):
        call, now = f"c{recorder.seq}", now + 1
        tool = ("read", "edit", "shell")[number % 3]
        path = f"src/module_{number % 40}.py"
        arguments = {"command": f"pytest -q {path}"} if tool == "shell" else {"path": path}
        recorder.model(now, [(call, tool, arguments)])
        summary = f"Run: pytest -q {path}" if tool == "shell" else f"{tool.title()} {path}"
        recorder.started(now + 0.1, call, tool, summary, ["execute" if tool == "shell" else "read"])
        failed = tool == "shell" and number % 30 == 2
        status = "failed" if failed else "success"
        code = int(failed) if tool == "shell" else None
        recorder.finished(now + 0.5, call, status, exit_code=code)
    if end:
        recorder.add(now + 2, {"type": "turn_ended", "stop": "completed"})
    return now + 3


def recorded(steps=3, **options):
    recorder = Recorder()
    recorder.session_started()
    task(recorder, steps, **options)
    return recorder


def feed_of(events, session=None):
    session = session or events[0]["session"]
    feed = ActivityFeed(SimpleNamespace(id=session, events=list(events)))
    while not feed.replay(0.004):
        pass
    return feed


def stream(feed, event):
    """One event as the runtime's sink gives it: saved first, when it is one that is saved."""
    feed.session.events.append(event)
    feed.event(event, event["ts_ms"])


class Page:
    def __init__(self):
        self.rows, self.count, self.state = {}, 0, {}

    def take(self, packet):
        assert encoded_bytes({"activity": packet}) < PACKET_BYTES
        assert len(packet.get("rows", ())) <= ROWS
        if packet.get("reset"):
            self.rows = {}
        self.rows.update(dict(packet.get("rows", [])))
        self.rows = {i: row for i, row in self.rows.items() if i < packet["count"]}
        self.state.update(packet)

    def listed(self):
        return [self.rows[index] for index in sorted(self.rows)]


def rows_of(feed):
    return [feed._row(step)[0] for step in feed.timelines[-1].snapshot()]


@pytest.mark.parametrize("events", JOURNALS, ids=lambda make: make.__name__)
def test_a_page_that_only_takes_packets_has_every_row_after_every_event(events):
    saved = events()
    feed, view, page = feed_of([], saved[0]["session"]), View(1), Page()
    page.take(feed.packet(view, FACTS, T0, first=True))
    for event in saved:
        stream(feed, event)
        if (packet := feed.packet(view, FACTS, event["ts_ms"])) is not None:
            page.take(packet)
        assert feed.packet(view, FACTS, event["ts_ms"]) is None or not view.more
        if feed.timelines:
            assert page.listed() == rows_of(feed)
    assert page.listed() == rows_of(feed_of(saved))


@pytest.mark.parametrize("events", JOURNALS, ids=lambda make: make.__name__)
def test_the_parts_beside_the_rows_are_those_of_the_full_snapshot(events):
    feed = feed_of([], events()[0]["session"])
    feed.history(HISTORY)
    feed.context_window(10_000)
    for event in events():
        stream(feed, event)
        for wait in (0, 130_000):
            moment = event["ts_ms"] + wait
            full, part = feed.model.snapshot_for_terminal(moment), feed._snapshot(moment)
            assert (part["level"], part["mark"]) == (full.now.level, full.now.mark)
            assert part["since_ms"] == full.now.since_ms
            assert part["headline"] == words(full.now.headline)
            lines = [words(line) for line in full.now.lines if not line.startswith("⎿")]
            assert part["lines"] == lines
            assert part["you"] == (words(full.you.words) if full.you.low_ms is not None else "")
            assert (part["usual"] or {}).get("runs") == (full.usual.runs if full.usual else None)
            watched = full.now.level == "keep_an_eye"
            eye = full.sign.lines if watched and full.sign and full.sign.lines else full.now.lines
            assert part["eye"] == ([words(line) for line in eye] if watched else [])
            left = full.still_open if watched or full.task_ended_ms is not None else ()
            assert part["still_open"] == [words(line.removeprefix("! ")) for line in left]
            assert (part["hold"] or {}).get("seq") == (full.hold.seq if full.hold else None)
            assert (part["plan"] or {}).get("done", 0) == full.plan_done
            assert (part["time"] is None) == (full.time_split is None)


def test_a_long_reply_and_a_commands_output_take_no_snapshot(monkeypatch):
    recorder = recorded(3, end=False)
    feed, view = feed_of(recorder.events), View(1)
    feed.packet(view, FACTS, T0, first=True)
    taken = []
    snapshot = ActivityFeed._snapshot
    monkeypatch.setattr(ActivityFeed, "_snapshot", lambda *args: taken.append(1) or snapshot(*args))
    for number in range(500):
        feed.event({"type": "assistant_delta", "text": "word "}, T0 + 4_000 + number)
        feed.next_snapshot = 0
        feed.packet(view, FACTS, T0 + 4_000 + number)
    assert taken == [1]  # "Writing the reply", once
    for number in range(500):
        feed.event({"type": "tool_output_delta", "call_id": "c1", "chunk": "line\n"}, T0 + 5_000)
        feed.packet(view, FACTS, T0 + 5_000)
    assert taken == [1]


def test_the_snapshot_part_waits_for_its_turn_unless_the_level_can_be_another():
    recorder = recorded(3, end=False)
    feed, view = feed_of(recorder.events), View(1)
    feed.packet(view, FACTS, T0 + 4_000, first=True)
    assert feed.next_snapshot > feed.taken_at
    feed.next_snapshot = float("inf")
    call = ("long", "shell", {"command": "pytest -q"})
    recorder.model(5, [call])
    recorder.started(5.1, "long", "shell", "Run: pytest -q", ["execute"])
    for event in recorder.events[-3:]:
        stream(feed, event)
    packet = feed.packet(view, {**FACTS, "holding": True}, T0 + 5_200)
    # The rows and the two facts are exact; the headline is the one before.
    assert packet["now"]["holding"] and packet["now"]["headline"] != "Running pytest -q"
    assert packet["rows"][-1][1]["command"] == "pytest -q"
    recorder.ended(6)
    stream(feed, recorder.events[-1])
    assert feed.packet(view, FACTS, T0 + 6_000)["now"]["level"] == "done"


def test_a_row_is_made_once_and_a_view_that_opens_again_costs_none(monkeypatch):
    recorder = recorded(30)
    feed = feed_of(recorder.events)
    made = []
    convert = ActivityFeed._convert
    monkeypatch.setattr(
        ActivityFeed, "_convert", lambda feed, step: made.append(step) or convert(feed, step)
    )
    first = feed.packet(View(1), FACTS, T0, first=True)
    assert len(made) == first["count"]
    assert feed.packet(View(2), FACTS, T0, first=True)["rows"] == first["rows"]
    assert len(made) == first["count"]


def test_followup_offsets_match_the_sent_rows_for_live_and_archived_prompts():
    recorder = Recorder()
    recorder.ask(0, "Check")
    recorder.add(
        2, {"type": "user_steering", "task": 1, "by": "user", "text": "Test first\nprivate details"}
    )
    recorder.add(2, {"type": "user_steering", "task": 1, "by": "user", "text": "Test first"})
    recorder.add(2, {"type": "steering_applied", "messages": [2, 3]})
    feed = feed_of(recorder.events)
    view = View(1)
    packet = feed.packet(view, FACTS, T0 + 2000, first=True)
    offsets = [[1, "Test first"], [2, "Test first"]]
    assert packet["task"]["followups"] == offsets
    assert "private details" not in json.dumps(packet)
    assert feed.model.prompt_text(dict(packet["rows"])[1]["key"]) == "Test first\nprivate details"
    for i, _ in offsets:
        assert dict(packet["rows"])[i]["text"] == "You sent guidance"
    recorder.ended(3)
    recorder.ask(4, "Next")
    for event in recorder.events[-2:]:
        stream(feed, event)
    packet = feed.packet(view, FACTS, T0 + 4000)
    assert packet["earlier"][0]["followups"] == offsets
    assert feed.packet(View(2, 0), FACTS, T0 + 4000, first=True)["task"]["followups"] == offsets


def test_a_new_task_resets_the_view_and_the_task_before_is_earlier():
    recorder = recorded(6)
    feed, view, page = feed_of(recorder.events), View(1), Page()
    page.take(feed.packet(view, FACTS, T0, first=True))
    recorder.ask(60, "Another task")
    stream(feed, recorder.events[-1])
    packet = feed.packet(view, FACTS, T0 + 60_000)
    assert packet["reset"] and packet["task"]["number"] == 1 and packet["count"] == 1
    assert packet["earlier"] == [
        {
            "number": 0,
            "title": "Work through 6 steps",
            "duration_ms": 8_000,
            "steps": 6,
            "outcome": "done",
            "files": 2,
            "added": 0,
            "removed": 0,
        }
    ]
    page.take(packet)
    assert page.listed() == rows_of(feed)
    archived = View(2, 0)
    before = feed.packet(archived, FACTS, T0, first=True)
    assert before["latest"] == packet["task"]
    recorder.ended(61)
    stream(feed, recorder.events[-1])
    update = feed.packet(archived, FACTS, T0 + 61_000)
    assert update["latest"]["ended_ms"] is not None
    assert "reset" not in update and "rows" not in update
    assert before["now"] is None and before["task"]["steps"] == 6
    assert before["task"]["ended_ms"] - before["task"]["started_ms"] == 8_000
    commands = [row["command"] for _, row in before["rows"] if "command" in row]
    assert commands == ["pytest -q src/module_2.py", "pytest -q src/module_5.py"]


def test_packets_stay_within_their_bounds_whatever_the_rows_hold():
    recorder = Recorder()
    recorder.session_started()
    recorder.ask(0, "Long names")
    for number in range(900):
        call = f"c{number}"
        path = f"{number}/" + "名" * 1_000
        recorder.model(number + 1, [(call, "read", {"path": path})])
        recorder.started(number + 1.1, call, "read", f"Read {path}")
        recorder.finished(number + 1.2, call)
    feed, view, page = feed_of(recorder.events), View(1), Page()
    page.take(feed.packet(view, FACTS, T0, first=True))
    assert view.more and max(page.rows) == page.state["count"] - 1
    packets = 1
    while view.more:
        before = min(page.rows)
        page.take(feed.older(view))
        assert max(i for i, _ in page.state["rows"]) == before - 1
        packets += 1
    assert packets > 4 and page.listed() == rows_of(feed)
    assert feed.packet(view, FACTS, T0 + 1_000_000) is None or not view.more


def test_rows_that_change_while_older_ones_follow_are_not_lost():
    recorder = recorded(700, end=False)
    feed, view, page = feed_of(recorder.events), View(1), Page()
    page.take(feed.packet(view, FACTS, T0, first=True))
    while view.more:
        page.take(feed.older(view))
        recorder.model(recorder.seq, [(f"c{recorder.seq}", "read", {"path": "a.py"})])
        for event in recorder.events[-2:]:
            stream(feed, event)
        if (packet := feed.packet(view, FACTS, T0)) is not None:
            page.take(packet)
    assert page.listed() == rows_of(feed)


def test_many_earlier_tasks_keep_the_newest_within_the_bound():
    recorder = Recorder()
    recorder.session_started()
    for number in range(2_000):
        recorder.ask(number, f"{number} " + "题" * 110)
    feed = feed_of(recorder.events)
    packet = feed.packet(View(1), FACTS, T0, first=True)
    Page().take(packet)
    assert encoded_bytes(packet["earlier"]) <= EARLIER_BYTES
    assert packet["earlier"][-1]["number"] == 1_998 and len(packet["earlier"]) > 200


def test_each_event_is_fed_once_in_the_journals_order():
    recorder = recorded(4)
    feed, fed = feed_of(recorder.events[:6]), []
    take = feed._take
    feed._take = lambda event: fed.append(event["seq"]) or take(event)
    later = recorder.events[6:10]
    feed.session.events.extend(later)
    feed.event(later[1], T0)  # an event saved before it is on its way still
    feed.event(later[0], T0)
    feed.event(later[1], T0)
    feed.event({**later[2], "session": "another"}, T0)
    feed.event({"type": "timeline_changed"}, T0)
    assert fed == [later[0]["seq"], later[1]["seq"]]
    feed.event(later[3], T0)
    assert fed == [event["seq"] for event in later]


def test_events_that_stream_during_the_replay_come_after_what_was_saved_before_them():
    recorder = recorded(2, end=False)
    feed = ActivityFeed(SimpleNamespace(id=recorder.session, events=list(recorder.events)))
    assert not feed.replay(0)
    feed.event({"type": "assistant_delta", "text": "Now"}, T0 + 9_000)
    recorder.model(10, text="Now I know")
    stream(feed, recorder.events[-1])
    while not feed.replay(0):
        pass
    reply = rows_of(feed)[-1]
    assert reply["text"] == "Model replied"
    assert [label for label, _ in reply["phases"]] == ["First response text", "Response received"]


def test_words_and_text_are_made_safe_to_show(monkeypatch):
    assert words("✗ pytest: no pass since 0:08") == "pytest: no pass since 0:08"
    assert words("▓ names.py untested") == "names.py untested"
    assert words("Done in 0:09 · the failed command now passes ✓").endswith("now passes")
    assert shown("a\x1b]0;b\x07") == "a\\x1b]0;b\\x07" and shown("文 · −1") == "文 · −1"
    secret = "a-private-value-7730021"
    monkeypatch.setattr(common, "_recent", ())
    monkeypatch.setattr(common, "_hidden", ())
    common.hide_in_records(secret)
    assert shown(f"key {secret}") == "key <redacted>"
    assert shown(secret[:8] + "\x1b[0m" + secret[8:]) == "<redacted>"
    recorder = Recorder()
    recorder.session_started()
    recorder.ask(0, "Commands")
    command = "printf x" + "y" * 225 + secret + "\nsecond line"
    call = ("c", "shell", {"command": command})
    recorder.model(1, [call])
    feed = feed_of(recorder.events[:-1])
    assert rows_of(feed)[-1]["right"] == "proposed"
    line = rows_of(feed)[-1]["command"]
    assert line == command.replace(secret, "<redacted>")[:COMMAND_CHARACTERS]
    recorder.started(1.2, "c", "shell", "Run: " + command, ["execute"])
    error = {"code": "timeout", "message": f"{secret} took too long"}
    recorder.finished(2, "c", "failed", error=error)
    feed = feed_of(recorder.events)
    row = rows_of(feed)[-1]
    assert row["right"] == "timed out" and row["command"] == line
    assert secret not in json.dumps(feed.packet(View(1), FACTS, T0, first=True))


def test_a_compaction_and_a_recovery_have_their_rows_in_their_own_task():
    recorder = recorded(3, end=False)
    recorder.add(5, {"type": "conversation_compacted", "by": "system"})
    recorder.add(6, {"type": "compaction_failed", "error": {"code": "provider_error"}})
    recorder.ended(7)
    first = next(e["seq"] for e in recorder.events if e["kind"]["type"] == "user_message")
    feed, view = feed_of(recorder.events), View(1)
    texts = [row["text"] for row in rows_of(feed)]
    assert texts[-3:] == [
        "Summarized earlier conversation",
        "Conversation summary failed",
        "Task completed",
    ]
    feed.packet(view, FACTS, T0, first=True)
    recorder.ask(60, "Another task")
    recorder.add(61, {"type": "files_restored", "task": first, "files": ["a.py"], "complete": True})
    for event in recorder.events[-2:]:
        stream(feed, event)
    packet = feed.packet(view, FACTS, T0)
    assert [row["text"] for _, row in packet["rows"]] == ["Task started"]
    before = feed.packet(View(2, 0), FACTS, T0, first=True)
    assert before["rows"][-1][1]["text"] == "Restored files"


def test_a_step_ends_with_its_ending_phase_and_not_with_what_is_noted_later():
    recorder = Recorder()
    recorder.session_started()
    recorder.ask(0, "Commands")
    recorder.model(1, [("c", "shell", {"command": "pytest -q"})])
    recorder.started(1.1, "c", "shell", "Run: pytest -q", ["execute"])
    recorder.finished(3.1, "c", exit_code=0)
    recorder.add(603, {"type": "result_shortened", "call_id": "c", "text": "…"})
    recorder.model(604, [("b", "background", {"command": "make watch"})])
    recorder.started(605, "b", "background", "Run: make watch", ["execute", "background"])
    job = {"id": "job-aaaaaaaaaaaa", "state": "running"}
    recorder.finished(606, "b", output=json.dumps(job))
    recorder.model(607, [("m", "shell", {"command": "make"})])
    recorder.started(608, "m", "shell", "Run: make", ["execute"])
    task, begun = recorder.events[1], recorder.events[-1]
    recorder.add(86_400, {"type": "session_resumed", "stopped_task": task["seq"]})
    action = {"call_id": "m", "started_seq": begun["seq"]}
    recorder.add(86_401, {"type": "action_outcome_unknown", "action": action})
    feed = feed_of(recorder.events)
    record = {"call_id": "b", "command": "make watch", "active": False, "ended_ms": None}
    record |= {"created_ms": T0 + 605_100, "started_ms": T0 + 605_200, "state": "unknown"}
    assert feed.jobs([{**job, **record}], frozenset([job["id"]]))
    listed = [row for _, row in feed.packet(View(1), FACTS, T0, first=True)["rows"]]
    rows = {row.get("command", "") + ("&" if "job" in row else ""): row for row in listed}
    assert rows["pytest -q"]["phases"][-1] == ["Shortened result for model", 603_000]
    assert rows["pytest -q"]["ended"] == 3_100 and rows["make watch"]["ended"] == 606_000
    assert rows["make"]["phases"][-1][0] == "Outcome unconfirmed on resume"
    assert rows["make watch&"]["phases"][-1][0] == "Process started"
    assert listed[-1]["text"] == "Task interrupted"
    for row in (rows["make"], rows["make watch&"], listed[-1]):
        assert "ended" not in row and "running" not in row


def test_the_words_beside_the_rows_stay_short():
    recorder = Recorder()
    recorder.session_started()
    recorder.ask(0, "Write a file")
    rule = {"id": "r", "kind": "command_again", "subject": "x" * 4_000, "action": "hold"}
    recorder.add(0.5, {"type": "hold_rules_changed", "rules": [rule], "revision": 1})
    for number in range(80):
        command = f"printf {number} " + "QUFB" * 25_000
        recorder.model(number + 1, [(f"c{number}", "shell", {"command": command})])
        recorder.started(number + 1.1, f"c{number}", "shell", "Run: " + command, ["execute"])
        recorder.finished(number + 1.2, f"c{number}", "failed", exit_code=1)
    recorder.model(90, [("last", "shell", {"command": command})])
    recorder.started(90.1, "last", "shell", "Run: " + command, ["execute"])
    feed, view = feed_of(recorder.events), View(1)
    for moment in (T0 + 91_000, T0 + 300_000):
        feed.next_snapshot = 0
        packet = feed.packet(view, FACTS, moment, first=not view.begun, refresh=True)
        now = packet["now"]
        assert encoded_bytes(now) < 64 * 1024 and now["still_open"] and now["eye"]
        sentences = [now["headline"], *now["lines"], *now["eye"], *now["still_open"]]
        sentences += [now["rules"][0]["subject"], now["rules"][0]["words"]]
        assert max(map(len, sentences)) == 240 and sentences[-1].endswith("…")


def test_a_job_never_displays_a_later_proposal_with_the_same_call_id():
    recorder = Recorder()
    recorder.session_started()
    recorder.ask(0, "Run commands")
    recorder.model(1, [("same", "background", {"command": "make watch"})])
    recorder.started(2, "same", "background", "Run: make watch", ["execute", "background"])
    job = {"id": "job-aaaaaaaaaaaa", "state": "running"}
    recorder.finished(3, "same", output=json.dumps(job))
    recorder.model(4, [("same", "shell", {"command": "make clean"})])
    feed = feed_of(recorder.events)
    record = {**job, "call_id": "same", "created_ms": T0 + 2000, "active": True}
    assert feed.jobs([record], frozenset([job["id"]]))
    rows = feed.packet(View(1), FACTS, T0, first=True)["rows"]
    process = next(row for _, row in rows if row.get("job") == job["id"])
    assert process["command"] == "make watch"
