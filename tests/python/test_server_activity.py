"""A frontend follows the session's activity and controls the running task, on the real
runtime. The page below keeps what it is sent as docs/FRONTEND_PROTOCOL.md says."""

import asyncio
import json
import os
import sys
import threading

import pytest
from activity_fixtures import Recorder
from loopback_models import ModelServer, chat_chunks
from test_activity_feed import task
from test_runtime_server import Writer
from test_server_timelines import GatedProvider, Harness, start, write

from gearfifth import server as server_module
from gearfifth.activity import TOLD_MS, ActivityModel
from gearfifth.activity_feed import PACKET_BYTES, ROWS, ActivityFeed
from gearfifth.protocol import GearFifthError
from gearfifth.providers import common
from gearfifth.providers.scripted import ScriptedProvider, tool_reply
from gearfifth.server import MAX_REQUEST, encode_packet, serve
from gearfifth.server_activity import EVERY, now_ms


@pytest.fixture
async def app(tmp_path, monkeypatch):
    home, project = tmp_path / "home", tmp_path / "project"
    home.mkdir()
    project.mkdir()
    monkeypatch.setenv("HOME", str(home))
    (project / "value.txt").write_text("original\n")
    harness = Harness(home)
    try:
        yield harness, project
    finally:
        await harness.server.close()


class Page:
    """One frontend view: packets of another view are dropped, each field replaces the
    one before it, and rows at or past ``count`` are gone."""

    def __init__(self, harness):
        self.harness, self.state, self.rows, self.read = harness, {}, {}, 0
        self.taken = []

    async def open(self, **params):
        self.read = len(self.harness.packets)
        self.state, self.rows, self.taken = {}, {}, []
        self.take(await self.harness.server.dispatch("activity", {"open": True, **params}))
        return self

    def take(self, packet):
        packet = json.loads(encode_packet(packet))
        if self.state and packet["view"] != self.state["view"]:
            return
        self.taken.append(packet)
        if packet.get("reset"):
            self.rows = {}
        self.state.update(packet)
        rows = packet.get("rows", [])
        assert [index for index, _ in rows] == sorted(index for index, _ in rows)
        self.rows.update(dict(rows))
        self.rows = {i: row for i, row in self.rows.items() if i < self.state.get("count", 0)}

    def update(self):
        for packet in self.harness.packets[self.read :]:
            if "activity" in packet:
                self.take(packet["activity"])
        self.read = len(self.harness.packets)
        return self

    def listed(self):
        return [self.rows[index] for index in sorted(self.rows)]

    def texts(self):
        return [row["text"] for row in self.listed()]

    async def until(self, predicate):
        async with asyncio.timeout(15):
            while not predicate(self.update()):
                await asyncio.sleep(0.01)
        return self

    async def done(self):
        return await self.until(lambda p: p.state["now"]["level"] in ("done", "stopped"))

    async def control(self, action, **params):
        fields = {"action": action, "session": self.state["session"], **params}
        return await self.harness.server.dispatch("control", fields)


def send(harness, text="Do the work"):
    return asyncio.create_task(harness.server.dispatch("send", {"text": text}))


def gated(harness, *replies):
    provider = GatedProvider(list(replies))
    harness.providers.append(provider)
    return provider


async def question(harness):
    async with asyncio.timeout(10):
        while not harness.server.approvals:
            await asyncio.sleep(0.005)
    return next(iter(harness.server.approvals))


async def answer(harness, decision="approve"):
    await harness.server.dispatch(
        "approve", {"request_id": await question(harness), "response": {"decision": decision}}
    )


def saved_task(harness, steps, **options):
    """A task in the journal that this runtime did not run."""
    session = harness.server.runtime.session
    recorder = Recorder(session=session.id)
    recorder.seq = session.last_seq
    task(recorder, steps, **options)
    session.events.extend(recorder.events)
    session.last_seq = recorder.seq


async def replayed(harness):
    """The rows a record made from the journal alone has."""
    feed = ActivityFeed(harness.server.runtime.session)
    while not feed.replay(0.004):
        await asyncio.sleep(0)
    return [feed._row(step)[0] for step in feed.timelines[-1].snapshot()]


async def test_a_task_arrives_as_it_runs_and_ends_as_the_journal_has_it(app):
    harness, project = app
    replies = [tool_reply("r", "read", {"path": "value.txt"}), write("w", "new.txt", "x\n"), "Done"]
    harness.providers.append(ScriptedProvider(replies))
    session = await start(harness, project)
    page = await Page(harness).open()
    assert page.state["session"] == session and page.state["view"] == 1
    assert page.state["task"] is None and page.state["now"]["level"] == "idle"
    assert (page.state["count"], page.rows, page.state["earlier"]) == (0, {}, [])
    await harness.server.dispatch("send", {"text": "Read and write"})
    await page.done()
    assert page.taken[1]["reset"] is True and all("reset" not in p for p in page.taken[2:])
    shown = page.state["task"]
    assert (shown["number"], shown["title"], shown["steps"]) == (0, "Read and write", 2)
    texts = page.texts()
    assert texts[0] == "Task started" and texts[-1] == "Task completed"
    assert "Read value.txt" in texts and "Wrote new.txt" in texts
    assert not any(row.get("running") for row in page.listed())
    edit = next(row for row in page.listed() if row["text"] == "Wrote new.txt")
    assert edit["right"] == "+1" and edit["tool"] == "write" and edit["target"] == "new.txt"
    assert edit["calls"] == ["w"] and edit["result"] == edit["seq"] and edit["ended"] >= edit["at"]
    # Streamed phases of a request are live only; the rest is what a restart would show.
    rows = await replayed(harness)
    assert [row["key"] for row in page.listed()] == [row["key"] for row in rows]
    assert [row["text"] for row in rows] == texts


async def test_packets_are_at_most_one_in_250_ms_and_carry_only_what_changed(app, monkeypatch):
    harness, project = app
    harness.providers.append(
        ScriptedProvider(
            [
                *(write(f"w{n}", f"f{n}.txt", "x\n") for n in range(6)),
                tool_reply("s", "shell", {"command": "sleep 0.6"}),
                "Done",
            ]
        )
    )
    await start(harness, project)
    sent = []
    emit = harness.server.emit

    async def timed(packet):
        if "activity" in packet:
            sent.append(harness.server.activity_service.sent_at)
        await emit(packet)

    harness.server.emit = timed
    page = await Page(harness).open()
    await harness.server.dispatch("send", {"text": "Write"})
    await page.done()
    assert len(sent) >= 2 and all(b - a >= EVERY for a, b in zip(sent, sent[1:]))
    seen = {}
    for packet in page.taken:
        seen = {} if packet.get("reset") else seen
        for index, row in packet.get("rows", []):
            assert seen.get(index) != row
            seen[index] = row
        if packet is not page.taken[0] and not packet.get("reset"):
            assert packet.keys() & {"rows", "task", "now", "earlier"}
    # Nothing happens now: the follower sleeps, and nothing more is sent.
    async with asyncio.timeout(15):
        while harness.server.activity_service._due() is not None:
            await asyncio.sleep(0.01)
    last = page.update().taken[-1]
    harness.server.activity_service.changed()
    await asyncio.sleep(EVERY * 2)
    assert page.update().taken[-1] is last


async def test_a_client_that_never_asks_costs_nothing(app):
    harness, project = app
    harness.providers.append(ScriptedProvider([write("w", "new.txt", "x\n"), "Done"]))
    await start(harness, project)
    await harness.server.dispatch("send", {"text": "Write"})
    assert harness.server.activity_service is None
    assert not any("activity" in packet for packet in harness.packets)


async def test_the_first_request_may_come_while_a_task_runs(app):
    harness, project = app
    waiting = gated(harness, write("w", "new.txt", "x\n"), "Done")
    await start(harness, project)
    running = send(harness)
    await asyncio.wait_for(waiting.entered.wait(), 5)
    page = await Page(harness).open()
    assert page.texts()[0] == "Task started" and page.state["task"]["ended_ms"] is None
    assert page.state["now"]["level"] == "working" and page.state["now"]["can_control"]
    waiting.release.set()
    await asyncio.wait_for(running, 10)
    await page.done()
    assert "Wrote new.txt" in page.texts()
    assert [row["key"] for row in page.listed()] == [row["key"] for row in await replayed(harness)]
    keys = [row["key"] for row in page.listed()]
    assert len(keys) == len(set(keys))


async def test_a_closed_view_gets_no_packets_and_loses_nothing(app):
    harness, project = app
    replies = [write("w", "new.txt", "x\n"), "Done"]
    harness.providers.append(ScriptedProvider(replies))
    session = await start(harness, project)
    reply = await harness.server.dispatch("activity", {"open": False})
    assert reply == {"session": session, "view": 1}
    await harness.server.dispatch("send", {"text": "Write"})
    assert not any("activity" in packet for packet in harness.packets)
    page = await Page(harness).open()
    assert page.state["view"] == 2 and page.state["now"]["level"] == "done"
    assert "Wrote new.txt" in page.texts() and page.texts()[-1] == "Task completed"
    phases = {label for row in page.listed() for label, _at in row.get("phases", [])}
    assert "First response text" in phases  # a streamed notice that only a live record has
    assert (await harness.server.dispatch("activity", {"open": False}))["view"] == 3
    harness.server.activity_service.changed()
    await asyncio.sleep(EVERY * 2)
    assert page.update().state["view"] == 2 and len(page.taken) == 1


async def test_of_two_quick_requests_only_the_newest_gets_packets(app):
    harness, project = app
    waiting = gated(harness, write("w", "new.txt", "x\n"), "Done")
    await start(harness, project)
    saved_task(harness, 60)
    first, second = await asyncio.gather(
        *(harness.server.dispatch("activity", {"open": True}) for _ in range(2))
    )
    assert (first["view"], second["view"]) == (1, 2) and first["rows"] == second["rows"]
    running = send(harness)
    waiting.release.set()
    await asyncio.wait_for(running, 10)
    page = Page(harness)
    page.take(second)
    await page.until(lambda p: p.state["task"]["title"] == "Do the work")
    await page.done()
    views = {packet["activity"]["view"] for packet in harness.packets if "activity" in packet}
    assert views == {2}


async def test_a_close_that_comes_after_a_slow_open_wins(app):
    harness, project = app
    await start(harness, project)
    saved_task(harness, 300)
    opening = asyncio.create_task(harness.server.dispatch("activity", {"open": True}))
    await asyncio.sleep(0)
    closed = await harness.server.dispatch("activity", {"open": False})
    assert (await opening)["view"] < closed["view"]
    assert harness.server.activity_service.view is None


async def test_a_question_is_shown_and_controls_are_refused_in_words(app):
    harness, project = app
    harness.providers.append(ScriptedProvider([write("w", "new.txt", "x\n"), "Done"]))
    await start(harness, project, approval="always")
    running = send(harness)
    await question(harness)
    page = await Page(harness).open()
    await page.until(lambda p: not p.state["now"]["can_control"])
    assert page.state["now"]["level"] == "needs_you"
    asked = page.listed()[-1]
    assert asked["kind"] == "you" and asked["running"] and asked["right"] == "waiting"
    seq = page.state["task"]["seq"]
    words = "A question is open: answer it first"
    assert await page.control("hold", task_seq=seq) == {"ok": False, "words": words}
    note = await page.control("note", task_seq=seq, about="0:01, Wrote", text="Go on")
    assert note == {"ok": False, "words": words}
    await answer(harness)
    await asyncio.wait_for(running, 10)
    await page.done()
    approved = next(row for row in page.listed() if row["key"] == asked["key"])
    assert approved["right"] == "approved"
    assert [label for label, _at in approved["phases"]] == ["Requested", "Approved"]
    # The approval stands before the edit it was for.
    texts = page.texts()
    assert texts.index(approved["text"]) < texts.index("Wrote new.txt")


async def test_a_team_subagents_question_takes_the_controls_too(app):
    harness, project = app
    waiting = gated(harness, "Done")
    await start(harness, project)
    running = send(harness)
    await asyncio.wait_for(waiting.entered.wait(), 5)
    page = await Page(harness).open()
    assert page.state["now"]["can_control"]
    request = {"id": "team-question", "action": {"summary": "Write a.txt"}, "scopes": ["once"]}
    asked = asyncio.create_task(harness.server._approval(request))
    await page.until(lambda p: not p.state["now"]["can_control"])
    refused = await page.control("hold", task_seq=page.state["task"]["seq"])
    assert refused == {"ok": False, "words": "A question is open: answer it first"}
    await answer(harness, "deny")
    await asked
    await page.until(lambda p: p.state["now"]["can_control"])
    waiting.release.set()
    await asyncio.wait_for(running, 10)


async def test_hold_step_and_resume_need_the_receipt_that_was_shown(app):
    harness, project = app
    waiting = gated(harness, write("a", "a.txt", "a"), write("b", "b.txt", "b"), "Done")
    session = await start(harness, project)
    running = send(harness)
    await asyncio.wait_for(waiting.entered.wait(), 5)
    page = await Page(harness).open()
    seq = page.state["task"]["seq"]
    assert (await page.control("hold", task_seq=seq, session="another")) == {
        "ok": False,
        "words": "This task is no longer running",
    }
    assert not (await page.control("hold", task_seq=seq + 1))["ok"]
    assert (await page.control("hold", task_seq=seq))["ok"]
    await page.until(lambda p: p.state["now"]["holding"])
    assert not (await page.control("hold", task_seq=seq))["ok"]
    waiting.release.set()
    await page.until(lambda p: p.state["now"]["hold"])
    first = page.state["now"]["hold"]
    assert first["state"] == "held" and first["by"] == "you" and first["words"] == ""
    assert page.state["now"]["level"] == "held" and not page.state["now"]["holding"]
    stale = {"ok": False, "words": "That hold has already ended"}
    assert await page.control("step", task_seq=seq, hold_seq=first["seq"] + 1) == stale
    assert await page.control("resume", task_seq=seq, hold_seq=1) == stale
    assert (await page.control("step", task_seq=seq, hold_seq=first["seq"]))["ok"]
    await page.until(
        lambda p: (
            (hold := p.state["now"]["hold"])
            and hold["state"] == "held"
            and hold["seq"] != first["seq"]
        )
    )
    assert (project / "a.txt").exists() and not (project / "b.txt").exists()
    assert await page.control("step", task_seq=seq, hold_seq=first["seq"]) == stale
    held = page.state["now"]["hold"]["seq"]
    assert (await page.control("resume", task_seq=seq, hold_seq=held))["ok"]
    assert (await asyncio.wait_for(running, 10))["stop"] == "completed"
    await page.done()
    assert page.state["session"] == session and not page.state["now"]["can_control"]
    over = {"ok": False, "words": "This task is no longer running"}
    assert await page.control("hold", task_seq=seq) == over
    assert await page.control("resume", task_seq=seq, hold_seq=held) == over


async def test_a_resume_without_a_receipt_never_ends_a_hold_that_was_reached(app):
    harness, project = app
    waiting = gated(harness, write("a", "a.txt", "a"), write("b", "b.txt", "b"), "Done")
    await start(harness, project)
    running = send(harness)
    await asyncio.wait_for(waiting.entered.wait(), 5)
    rule = {"id": "r", "kind": "change_file", "subject": "b.txt", "action": "hold", "on": True}
    harness.server.runtime.apply_rules([rule])
    page = await Page(harness).open()
    seq = page.state["task"]["seq"]
    waiting.release.set()
    await page.until(lambda p: p.state["now"]["hold"])
    hold = page.state["now"]["hold"]
    assert hold["by"] == "rule" and hold["words"] == "before any change to b.txt"
    refused = await page.control("resume", task_seq=seq)
    assert refused == {"ok": False, "words": "The task is paused: press Resume to go on"}
    over = {"ok": False, "words": "This task is no longer running"}
    assert await page.control("resume", task_seq=seq, session="another") == over
    assert await page.control("resume", task_seq=seq + 1) == over
    holds = harness.server.runtime.agent.holds
    assert holds.waiting_for_release and not (project / "b.txt").exists()
    assert (await page.control("resume", task_seq=seq, hold_seq=hold["seq"]))["ok"]
    assert (await asyncio.wait_for(running, 10))["stop"] == "completed"
    assert (project / "b.txt").read_text() == "b"


async def test_a_hold_that_waits_is_cancelled_and_a_note_reaches_the_agent(app):
    harness, project = app
    waiting = gated(harness, write("a", "a.txt", "a"), "Done")
    await start(harness, project)
    running = send(harness)
    await asyncio.wait_for(waiting.entered.wait(), 5)
    page = await Page(harness).open()
    seq = page.state["task"]["seq"]
    assert (await page.control("hold", task_seq=seq))["ok"]
    await page.until(lambda p: p.state["now"]["holding"])
    assert (await page.control("resume", task_seq=seq))["ok"]
    await page.until(lambda p: not p.state["now"]["holding"])
    sent = await page.control("note", task_seq=seq, about="0:22, Edited a.txt +1", text="Keep it")
    assert sent["ok"]
    assert not (await page.control("note", task_seq=seq, about="", text="  "))["ok"]
    waiting.release.set()
    assert (await asyncio.wait_for(running, 10))["stop"] == "completed"
    events = harness.server.runtime.session.events
    (note,) = [e["kind"]["text"] for e in events if e["kind"]["type"] == "user_steering"]
    assert note == "[Note from you about 0:22, Edited a.txt +1] Keep it"
    await page.done()
    assert "You sent guidance" in page.texts()
    index = page.state["task"]["followups"][0][0]
    detail = await page.control("section", page="prompt", key=page.rows[index]["key"])
    assert detail["data"]["text"] == note


async def test_stopping_takes_the_controls_at_once(app):
    harness, project = app
    harness.providers.append(
        ScriptedProvider([tool_reply("s", "shell", {"command": "sleep 60"}), "Done"])
    )
    await start(harness, project)
    page = await Page(harness).open()
    running = send(harness)
    await page.until(lambda p: p.listed() and p.listed()[-1]["text"] == "Command started · sleep")
    assert page.listed()[-1]["command"] == "sleep 60" and page.state["now"]["can_control"]
    await harness.server.dispatch("cancel", {})
    seq = page.state["task"]["seq"]
    assert not (await page.control("hold", task_seq=seq))["ok"]
    assert (await asyncio.wait_for(running, 10))["stop"] == "cancelled"
    await page.done()
    assert page.state["now"]["headline"] == "Stopped by you"
    stopped = next(row for row in page.listed() if row.get("command"))
    assert stopped["mark"] == "stopped" and not stopped.get("running")


async def test_prompt_section_only_reads_instructions_from_the_open_task(app):
    harness, project = app
    harness.providers.append(ScriptedProvider(["One", "Two"]))
    await start(harness, project)
    body = "Review " * 25 + "\nLast line of prompt"
    await harness.server.dispatch("send", {"text": body})
    page = await Page(harness).open()
    key = page.listed()[0]["key"]
    assert "Last line of prompt" not in str(page.state)
    assert (await page.control("section", page="prompt", key=key))["data"]["text"] == body
    assert not (await page.control("section", page="prompt", key=page.listed()[-1]["key"]))["ok"]
    await harness.server.dispatch("send", {"text": "Next task"})
    await page.open()
    assert not (await page.control("section", page="prompt", key=key))["ok"]
    await page.open(task=0)
    assert (await page.control("section", page="prompt", key=key))["data"]["text"] == body


async def test_an_earlier_task_stays_open_while_a_new_one_starts(app):
    harness, project = app
    replies = [write("a", "a.txt", "a"), "One", write("b", "b.txt", "b"), "Two", "Three"]
    harness.providers.append(ScriptedProvider(replies))
    await start(harness, project)
    for text in ("First", "Second"):
        await harness.server.dispatch("send", {"text": text})
    page = await Page(harness).open(task=0)
    assert page.state["now"] is None and page.state["task"]["title"] == "First"
    assert page.state["task"]["ended_ms"] >= page.state["task"]["started_ms"]
    assert [item["title"] for item in page.state["earlier"]] == ["First"]
    rows = page.listed()
    assert "Wrote a.txt" in page.texts() and "Wrote b.txt" not in page.texts()
    await harness.server.dispatch("send", {"text": "Third"})
    await page.until(lambda p: len(p.state["earlier"]) == 2)
    assert page.listed() == rows and page.state["task"]["number"] == 0
    assert not any(packet.get("reset") for packet in page.taken)
    for number in (2, 9):
        with pytest.raises(GearFifthError, match="earlier task"):
            await harness.server.dispatch("activity", {"open": True, "task": number})
    await page.open()
    assert page.state["task"]["title"] == "Third" and page.state["task"]["number"] == 2
    assert page.state["earlier"][1]["files"] == 1 and page.state["earlier"][1]["outcome"] == "done"


async def test_undo_and_rewind_reach_the_task_they_are_about(app):
    harness, project = app
    harness.providers.append(ScriptedProvider([write("a", "new.txt", "new\n"), "Done"]))
    await start(harness, project)
    await harness.server.dispatch("send", {"text": "Write"})
    page = await Page(harness).open()
    await harness.server.dispatch("undo", {})
    assert not (project / "new.txt").exists()
    await page.until(lambda p: p.texts()[-1] == "Restored files")
    await harness.server.dispatch("rewind", {})
    await page.until(lambda p: "Rewound conversation" in p.texts())
    assert [row["key"] for row in page.listed()] == [row["key"] for row in await replayed(harness)]


async def test_a_branch_opened_in_place_starts_its_own_record(app):
    harness, project = app
    harness.providers.append(ScriptedProvider([write("a", "main.txt", "new\n"), "Done"]))
    main = await start(harness, project)
    before = (await harness.timeline("save"))["checkpoint"]
    await harness.server.dispatch("send", {"text": "Write"})
    page = await Page(harness).open()
    seq = page.state["task"]["seq"]
    branch = (await harness.timeline("fork", checkpoint=before))["branch"]
    harness.providers.append(ScriptedProvider([write("b", "other.txt", "b\n"), "Done"]))
    await harness.timeline("open", branch=branch, activate=True, source_session=main)
    await page.until(lambda p: p.state["session"] == branch)
    assert page.taken[-1]["reset"] and page.state["task"] is None and page.rows == {}
    assert page.state["now"]["level"] == "idle" and page.state["earlier"] == []
    refused = await page.control("hold", task_seq=seq, session=main)
    assert not refused["ok"]
    await harness.server.dispatch("send", {"text": "Write elsewhere"})
    await page.done()
    assert "Wrote other.txt" in page.texts() and "Wrote main.txt" not in page.texts()
    # Back on the first branch, its record is made again from its journal.
    await harness.timeline("open", branch=main, activate=True)
    await page.until(lambda p: p.state["session"] == main and p.rows)
    assert "Wrote main.txt" in page.texts() and page.state["task"]["title"] == "Write"


async def test_a_fork_and_a_restart_show_the_task_they_continue(app):
    harness, project = app
    harness.providers.append(ScriptedProvider([write("a", "new.txt", "new\n"), "Done"]))
    main = await start(harness, project)
    await harness.server.dispatch("send", {"text": "Write"})
    page = await Page(harness).open()
    rows = [(row["key"], row["text"], row["at"]) for row in page.listed()]
    await harness.server.close()
    for options in ({"fork": True}, {}):
        again = Harness(harness.server.home)
        try:
            await again.server.dispatch(
                "open", {"workspace": str(project), "session_id": main, **options}
            )
            other = await Page(again).open()
            assert [(row["key"], row["text"], row["at"]) for row in other.listed()] == rows
            assert other.state["now"]["level"] == "done" and other.state["task"]["title"] == "Write"
        finally:
            await again.server.close()


async def test_ten_thousand_calls_are_restored_while_the_loop_goes_on(app):
    harness, project = app
    await start(harness, project)
    saved_task(harness, 10_000)
    turns = 0

    async def others():
        nonlocal turns
        while True:
            turns += 1
            await asyncio.sleep(0)

    beside = asyncio.create_task(others())
    page = await Page(harness).open()
    beside.cancel()
    # The replay takes far longer than its slices; each slice gives every task a turn.
    assert turns > 50
    assert page.state["task"]["steps"] == 10_000 and len(page.rows) == ROWS
    assert min(page.rows) == page.state["count"] - ROWS


async def test_a_long_tasks_snapshot_is_made_beside_the_loop_and_loses_no_event(app, monkeypatch):
    harness, project = app
    waiting = gated(harness, write("w", "new.txt", "x\n"), "Done")
    await start(harness, project)
    running = send(harness)
    await asyncio.wait_for(waiting.entered.wait(), 5)
    session = harness.server.runtime.session
    recorder = Recorder(session.events[-1]["ts_ms"], session.id)
    recorder.seq = session.last_seq
    for number in range(600):
        recorder.model(0, [(f"c{number}", "read", {"path": "value.txt"})])
        recorder.started(0, f"c{number}", "read", "Read value.txt")
        recorder.finished(0, f"c{number}")
    session.events.extend(recorder.events)
    session.last_seq = recorder.seq
    snapshot, threads, go = ActivityFeed._snapshot, [], threading.Event()

    def slow(feed, moment):
        threads.append(threading.get_ident())
        assert go.wait(20)
        return snapshot(feed, moment)

    monkeypatch.setattr(ActivityFeed, "_snapshot", slow)
    page = Page(harness)
    opening = asyncio.create_task(page.open())
    async with asyncio.timeout(15):
        while not threads:
            await asyncio.sleep(0.005)
    # The task goes on while the snapshot is made; what it does is fed after it.
    waiting.release.set()
    assert (await asyncio.wait_for(running, 10))["stop"] == "completed"
    assert not opening.done()
    go.set()
    await asyncio.wait_for(opening, 10)
    await page.done()
    await page.until(lambda p: len(p.rows) == p.state["count"])
    assert "Wrote new.txt" in page.texts() and page.texts()[-1] == "Task completed"
    assert page.listed() == await replayed(harness)
    assert threading.get_ident() not in threads and len(threads) >= 2


async def test_older_rows_follow_newest_first_within_the_bounds(app):
    harness, project = app
    await start(harness, project)
    saved_task(harness, 700)
    page = await Page(harness).open()
    total = page.state["count"]
    assert total > 2 * ROWS and len(page.rows) == ROWS
    await page.until(lambda p: len(p.rows) == total)
    last = total
    for packet in page.taken:
        indexes = [index for index, _ in packet["rows"]]
        assert len(indexes) <= ROWS and indexes[-1] == last - 1
        assert len(encode_packet({"activity": packet})) <= PACKET_BYTES
        last = indexes[0]
    assert last == 0 and page.listed() == await replayed(harness)


async def test_secrets_are_hidden_as_in_the_conversation(app, monkeypatch):
    harness, project = app
    secret = "private-fixture-value-5541209"
    monkeypatch.setattr(common, "_recent", ())
    monkeypatch.setattr(common, "_hidden", ())
    common.hide_in_records(secret)
    split = "echo " + "x" * 225 + secret + f" ; echo two  spaces {secret}"
    harness.providers.append(
        ScriptedProvider(
            [
                write("w", f"{secret}/a.txt", "a"),
                tool_reply("r", "read", {"path": f"missing/{secret}.txt"}),
                tool_reply("s", "shell", {"command": split}),
                tool_reply("f", "shell", {"command": f"printf '%s' {secret} >&2; exit 3"}),
                f"Wrote {secret}",
            ]
        )
    )
    await start(harness, project)
    page = await Page(harness).open()
    await harness.server.dispatch("send", {"text": "Work"})
    await page.done()
    text = json.dumps(page.taken)
    assert secret not in text and secret[:9] not in text and "<redacted>" in text
    failed = next(row for row in page.listed() if row.get("right") == "exit 3")
    assert failed["command"] == "printf '%s' <redacted> >&2; exit 3" and failed["mark"] == "failed"


async def test_a_background_job_has_its_row_and_is_stopped_by_its_receipt(app):
    harness, project = app
    harness.providers.append(
        ScriptedProvider([tool_reply("b", "background", {"command": "sleep 60"}), "Done"])
    )
    await start(harness, project)
    jobs = harness.server.runtime.tools.jobs
    try:
        page = await Page(harness).open()
        await harness.server.dispatch("send", {"text": "Start it"})
        await page.until(lambda p: any(row.get("job") and row.get("running") for row in p.listed()))
        row = next(row for row in page.listed() if row.get("job"))
        assert row["text"] == "Background job · sleep" and row["command"] == "sleep 60"
        assert row["launch"] and row["calls"] == ["b"]
        await page.until(
            lambda p: "sleep 60 runs in the background" in p.state["now"]["still_open"]
        )
        wrong = await page.control("stop_job", job=row["job"], call="another")
        assert wrong == {"ok": False, "words": "This session did not launch that background job"}
        assert not (await page.control("stop_job", job=row["job"], call="b", session="other"))["ok"]
        stopped = await page.control("stop_job", job=row["job"], call="b")
        assert stopped["ok"], stopped
        await page.until(
            lambda p: (
                not next(r for r in p.listed() if r.get("job")).get("running")
                and not p.state["now"]["still_open"]
            )
        )
        assert next(r for r in page.listed() if r.get("job"))["mark"] == "stopped"
        assert not (await page.control("stop_job", job=row["job"], call="b"))["ok"]
    finally:
        for job in jobs.active():
            jobs.stop(job["id"])


@pytest.mark.parametrize("field", ["", '"state": "exited"'], ids=["damaged", "incomplete"])
async def test_an_odd_record_in_the_job_store_hides_no_other_job(app, field):
    harness, project = app
    harness.providers.append(
        ScriptedProvider([tool_reply("b", "background", {"command": "sleep 60"}), "Done", "Again"])
    )
    await start(harness, project)
    page = await Page(harness).open()
    jobs = harness.server.runtime.tools.jobs
    try:
        await harness.server.dispatch("send", {"text": "Start it"})
        await page.until(lambda p: any(r.get("job") and r.get("running") for r in p.listed()))
        row = next(row for row in page.listed() if row.get("job"))
        odd = jobs.root / "job-aaaaaaaaaaaa"
        odd.mkdir(mode=0o700)
        (odd / "meta.json").touch(mode=0o600)
        known = f'"schema": 1, "id": "{odd.name}", "workspace": "{jobs.scope}", {field}'
        (odd / "meta.json").write_text("{%s}" % known if field else "{not json")
        assert (await page.control("stop_job", job=row["job"], call="b"))["ok"]
        await page.until(lambda p: "failed" in p.state or not p.rows[row_index(p)].get("running"))
        assert page.rows[row_index(page)]["mark"] == "stopped" and "failed" not in page.state
        await harness.server.dispatch("send", {"text": "Go on"})
        await page.until(lambda p: p.state["task"]["title"] == "Go on")
        assert (await page.open()).state["count"] and "failed" not in page.state
    finally:
        (odd / "meta.json").unlink()
        for job in jobs.active():
            jobs.stop(job["id"])


def row_index(page):
    return next(index for index, row in page.rows.items() if row.get("job"))


async def test_usual_times_come_from_the_folders_earlier_sessions(app):
    harness, project = app
    go = project / "go"
    go.write_text("")
    runs = [tool_reply(f"s{n}", "shell", {"command": "cat go"}) for n in range(3)]
    harness.providers.append(ScriptedProvider([*runs, "Done"]))
    await start(harness, project)
    await harness.server.dispatch("send", {"text": "Run"})
    await harness.server.close()
    go.unlink()
    os.mkfifo(go)  # the same command waits now, until something is written
    again = Harness(harness.server.home)
    again.providers.append(
        ScriptedProvider([tool_reply("s", "shell", {"command": "cat go"}), "Done"])
    )
    try:
        await start(again, project)
        page = await Page(again).open()
        running = send(again, "Run")
        await page.until(lambda p: p.state["now"]["usual"])
        assert page.state["now"]["usual"]["runs"] == 3
        os.close(os.open(go, os.O_WRONLY | os.O_NONBLOCK))
        await asyncio.wait_for(running, 10)
    finally:
        await again.server.close()


async def test_a_record_that_fails_never_reaches_the_task(app, monkeypatch):
    harness, project = app
    replies = [write("a", "a.txt", "a"), write("b", "b.txt", "b"), "Done"]
    harness.providers.append(ScriptedProvider(replies))
    await start(harness, project)
    problems = []
    asyncio.get_running_loop().set_exception_handler(lambda _loop, what: problems.append(what))
    feed, failing = ActivityModel.feed, [1]

    def once(model, event):
        if event["kind"].get("type") == "tool_finished" and failing:
            failing.pop()
            raise RuntimeError("a fault in the record")
        feed(model, event)

    monkeypatch.setattr(ActivityModel, "feed", once)
    page = await Page(harness).open()
    report = await harness.server.dispatch("send", {"text": "Write two"})
    assert report["stop"] == "completed" and (project / "b.txt").read_text() == "b"
    kinds = [p["event"]["kind"]["type"] for p in harness.packets if "kind" in p.get("event", {})]
    journal = [event["kind"]["type"] for event in harness.server.runtime.session.events]
    assert kinds == journal
    await page.until(lambda p: p.state.get("failed"))
    assert page.taken[-1] == {"session": page.state["session"], "view": 1, "failed": True}
    await asyncio.sleep(EVERY * 2)
    assert [packet.get("failed") for packet in page.update().taken].count(True) == 1
    await page.open()
    assert "failed" not in page.state and page.state["view"] == 2
    assert page.texts()[-1] == "Task completed" and "Wrote b.txt" in page.texts()
    await harness.server.close()
    assert not problems


async def test_a_journal_that_fails_again_is_not_read_forever(app, monkeypatch):
    harness, project = app
    harness.providers.append(ScriptedProvider(["Done"]))
    await start(harness, project)
    reads = []

    def always(_model, event):
        reads.append(event)
        raise RuntimeError("a fault in the record")

    monkeypatch.setattr(ActivityModel, "feed", always)
    for number in (1, 2, 3, 4):
        reply = await harness.server.dispatch("activity", {"open": True})
        assert reply == {"session": reply["session"], "view": number, "failed": True}
    assert len(reads) == 2
    assert (await harness.server.dispatch("send", {"text": "Go"}))["stop"] == "completed"
    assert not any("activity" in packet for packet in harness.packets)


async def test_a_follower_that_meets_a_fault_says_so_and_starts_again(app, monkeypatch):
    harness, project = app
    harness.providers.append(ScriptedProvider(["One", "Two"]))
    await start(harness, project)
    problems = []
    asyncio.get_running_loop().set_exception_handler(lambda _loop, what: problems.append(what))
    page = await Page(harness).open()
    with monkeypatch.context() as patch:
        patch.setattr(ActivityFeed, "_snapshot", lambda *_: 1 / 0)
        await harness.server.dispatch("send", {"text": "First"})
        await page.until(lambda p: p.state.get("failed"))
    await page.open()
    await harness.server.dispatch("send", {"text": "Second"})
    await page.until(lambda p: p.state["task"]["title"] == "Second")
    await page.done()
    await harness.server.close()
    assert not problems


async def test_a_packet_too_large_to_send_is_told_and_is_no_lost_connection(app):
    harness, project = app
    harness.providers.append(ScriptedProvider(["One", "Two"]))
    await start(harness, project)
    page = await Page(harness).open()
    emit, large = harness.server.emit, [1]

    async def bounded(packet):
        if "rows" in packet.get("activity", {}) and large:
            large.pop()
            raise GearFifthError("output_limit", "Protocol response exceeds its byte limit")
        await emit(packet)

    harness.server.emit = bounded
    assert (await harness.server.dispatch("send", {"text": "First"}))["stop"] == "completed"
    await page.until(lambda p: p.state.get("failed"))
    await page.open()
    assert page.state["task"]["title"] == "First" and "failed" not in page.state
    await harness.server.dispatch("send", {"text": "Second"})
    await page.until(lambda p: p.state["task"]["title"] == "Second")


async def test_a_client_that_stops_reading_ends_the_connection_not_the_runtime(app, monkeypatch):
    harness, project = app
    waits = asyncio.timeout
    monkeypatch.setattr(
        server_module.asyncio, "timeout", lambda delay: waits(0.3 if delay == 5 else delay)
    )
    harness.providers.append(ScriptedProvider(["Done"]))
    read, written = asyncio.StreamReader(limit=MAX_REQUEST + 1), Writer()
    serving = asyncio.create_task(
        serve(read, written, home=harness.server.home, factory=harness.open)
    )
    read.feed_data(
        encode_packet(
            {
                "id": 1,
                "method": "open",
                "params": {"workspace": str(project), "model": "fixture", "approval": "auto"},
            }
        )
    )
    await written.until(lambda p: p.get("id") == 1)
    read.feed_data(encode_packet({"id": 2, "method": "activity", "params": {"open": True}}))
    await written.until(lambda p: p.get("id") == 2)
    stuck = asyncio.Event()

    async def drain():
        if any("activity" in packet for packet in written.packets):
            await stuck.wait()

    written.drain = drain
    read.feed_data(encode_packet({"id": 3, "method": "send", "params": {"text": "Go"}}))
    await asyncio.wait_for(serving, 10)
    assert any("activity" in packet for packet in written.packets)


@pytest.mark.parametrize("moment", ["push", "restore", "look"])
async def test_close_ends_whatever_the_record_is_doing(app, monkeypatch, moment):
    harness, project = app
    waiting = gated(harness, "Done")
    await start(harness, project)
    service, pending = harness.server, None
    entered = asyncio.Event()
    if moment == "push":
        emit = service.emit

        async def stuck(packet):
            if "activity" in packet:
                entered.set()
                await asyncio.Event().wait()
            await emit(packet)

        service.emit = stuck
        await Page(harness).open()
        running = send(harness)
        await asyncio.wait_for(entered.wait(), 10)
    else:
        if moment == "restore":
            monkeypatch.setattr(
                ActivityFeed, "replay", lambda *_: entered.set()
            )  # a journal that never ends
        else:

            async def look(*_):
                entered.set()
                await asyncio.Event().wait()

            monkeypatch.setattr("gearfifth.server_activity.FIRST_LOOK", 30)
            monkeypatch.setattr("gearfifth.server_activity.ServerActivity._read_jobs", look)
        pending = asyncio.create_task(service.dispatch("activity", {"open": True}))
        await asyncio.wait_for(entered.wait(), 10)
        running = None
    waiting.release.set()
    record = service.activity_service
    await asyncio.wait_for(service.close(), 10)
    tasks = [task for task in (record.loading, record.pushing, record.looking) if task]
    assert tasks and all(task.done() for task in tasks)
    if pending is not None:
        with pytest.raises(GearFifthError) as ended:
            await asyncio.wait_for(pending, 5)
        assert ended.value.code == "session_closed"
    if running is not None:
        await asyncio.wait_for(asyncio.gather(running, return_exceptions=True), 5)


async def test_a_request_that_waits_ends_when_another_session_opens(app, monkeypatch):
    harness, project = app
    main = await start(harness, project)
    point = (await harness.timeline("save"))["checkpoint"]
    branch = (await harness.timeline("fork", checkpoint=point))["branch"]
    replay, go = ActivityFeed.replay, []
    monkeypatch.setattr(
        ActivityFeed, "replay", lambda feed, seconds: bool(go) and replay(feed, seconds)
    )
    pending = asyncio.create_task(harness.server.dispatch("activity", {"open": True}))
    await asyncio.sleep(0)
    assert not harness.server.activity_service.loading.done()
    await harness.timeline("open", branch=branch, activate=True, source_session=main)
    with pytest.raises(GearFifthError) as ended:
        await asyncio.wait_for(pending, 10)
    assert ended.value.code == "session_closed"
    go.append(True)
    page = await Page(harness).open()
    assert page.state["session"] == branch


async def test_the_real_child_process_sends_its_packets_over_stdio(app):
    harness, project = app
    (project / "notes.md").write_text("one line\n")
    calls = [("read", json.dumps({"path": "notes.md"}))]
    queue = [chat_chunks(calls=calls), chat_chunks(text="It has one line.")]
    routes = {("POST", "/v1/chat/completions"): lambda _seen: (200, queue.pop(0))}
    async with ModelServer(routes) as models:
        process = await asyncio.create_subprocess_exec(
            *(sys.executable, "-I", "-m", "gearfifth.server"),
            cwd=project,
            env={**os.environ, "HOME": str(harness.server.home)},
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            limit=MAX_REQUEST,
        )
        page, serial = Page(harness), 0

        async def packet():
            raw = await asyncio.wait_for(process.stdout.readline(), 20)
            assert raw, await process.stderr.read()
            return json.loads(raw)

        async def request(method, **params):
            nonlocal serial
            serial += 1
            process.stdin.write(encode_packet({"id": serial, "method": method, "params": params}))
            while True:
                reply = await packet()
                if reply.get("id") == serial:
                    assert "error" not in reply, reply
                    return reply["result"]
                if "activity" in reply:
                    page.take(reply["activity"])

        try:
            opened = await request(
                "open",
                workspace=str(project),
                provider="openai-compatible",
                model="offline-fixture",
                endpoint=models.url + "/v1",
                mode="plan",
            )
            page.take(await request("activity", open=True))
            assert page.state["session"] == opened["session_id"] and page.rows == {}
            assert (await request("send", text="Read it"))["stop"] == "completed"
            while page.state["now"]["level"] != "done":
                if "activity" in (reply := await packet()):
                    page.take(reply["activity"])
            assert "Read notes.md" in page.texts() and page.texts()[-1] == "Task completed"
            fields = {"session": page.state["session"], "task_seq": page.state["task"]["seq"]}
            refused = await request("control", action="hold", **fields)
            assert refused == {"ok": False, "words": "This task is no longer running"}
            assert (await request("close"))["closed"]
            assert await asyncio.wait_for(process.wait(), 10) == 0
            assert await process.stderr.read() == b""
        finally:
            if process.returncode is None:
                process.kill()
                await process.wait()


@pytest.mark.parametrize(
    "method, params",
    [
        ("activity", {}),
        ("activity", {"open": 1}),
        ("activity", {"open": True, "task": True}),
        ("activity", {"open": True, "task": -1}),
        ("activity", {"open": True, "rows": 5}),
        ("control", {}),
        ("control", {"action": "stop_task", "session": "s", "task_seq": 1}),
        ("control", {"action": ["hold"], "session": "s", "task_seq": 1}),
        ("control", {"action": "hold", "session": "s"}),
        ("control", {"action": "hold", "session": 4, "task_seq": 1}),
        ("control", {"action": "hold", "session": "s", "task_seq": "1"}),
        ("control", {"action": "hold", "session": "s", "task_seq": 0}),
        ("control", {"action": "step", "session": "s", "task_seq": 1}),
        ("control", {"action": "step", "session": "s", "task_seq": 1, "hold_seq": True}),
        ("control", {"action": "note", "session": "s", "task_seq": 1}),
        ("control", {"action": "note", "session": "s", "task_seq": 1, "text": "é" * 4001}),
        (
            "control",
            {"action": "note", "session": "s", "task_seq": 1, "text": "a", "about": "b" * 401},
        ),
        ("control", {"action": "stop_job", "session": "s", "job": "job-1"}),
        ("control", {"action": "hold", "session": "s", "task_seq": 1, "by": "you"}),
    ],
)
async def test_wrong_parameters_are_protocol_errors(app, method, params):
    harness, project = app
    with pytest.raises(GearFifthError) as closed:
        await harness.server.dispatch(method, params)
    assert closed.value.code == "session_closed"
    await start(harness, project)
    with pytest.raises(GearFifthError) as refused:
        await harness.server.dispatch(method, params)
    assert refused.value.code == "invalid_arguments"


async def test_activity_pages_share_the_live_tasks_chapters_history_and_rules(app):
    harness, project = app
    harness.providers.append(
        ScriptedProvider([tool_reply("r", "read", {"path": "value.txt"}), "Done"])
    )
    await start(harness, project)
    page = await Page(harness).open()
    await harness.server.dispatch("send", {"text": "Read the file"})
    await page.done()
    key = next(row["key"] for row in page.listed() if row.get("tool") == "read")
    chapters = (await page.control("section", page="chapters"))["data"]["chapters"]
    assert any(step[3] == key for chapter in chapters for step in chapter["steps"])
    assert (await page.control("section", page="history"))["data"]["scores"]
    for removed in ("agent", "session", "track"):
        with pytest.raises(GearFifthError, match="Unknown Activity page"):
            await page.control("section", page=removed)
    choices = (await page.control("section", page="rules", key=key))["data"]["options"]
    assert "value.txt changes" in choices
    assert (await page.control("rule_option", key=key, option=choices.index("value.txt changes")))[
        "ok"
    ]
    watch = (await page.control("section", page="rules"))["data"]["rules"][0]
    assert watch[-1] == "tell"
    assert (await page.control("unwatch", rule=watch[0]))["ok"]
    assert (await page.control("rule_option", option=0))["ok"]
    await page.until(lambda p: p.state["now"]["rules"])
    rule = (await page.control("section", page="rules"))["data"]["rules"][0]
    assert rule[-1] == "hold" and rule[2]
    assert (await page.control("toggle_rule", rule=rule[0]))["ok"]
    await page.until(lambda p: not p.state["now"]["rules"][0]["on"])
    assert not (await page.control("section", page="rules"))["data"]["rules"][0][2]
    assert (await page.control("remove_rule", rule=rule[0]))["ok"]
    await page.until(lambda p: not p.state["now"]["rules"])
    assert not (await page.control("remove_rule", rule=rule[0]))["ok"]
    empty = (await page.control("section", page="rules"))["data"]
    assert not empty["rules"]
    index = empty["options"].index("Network access")
    assert empty["option_groups"][index].startswith("Fence")
    assert (await page.control("rule_option", option=index))["ok"]
    await page.until(lambda p: p.state["now"]["rules"])
    updated = (await page.control("section", page="rules"))["data"]
    assert updated["fence"] == "outside" and "network access" in updated["rules"][0][1]
    assert updated["rule_meta"] == [{"group": "Stop points", "watch": False}]
    assert not (await page.control("section", page="rules", session="another"))["ok"]


async def test_custom_rules_validate_conditions_paths_and_effects_before_saving(app):
    harness, project = app
    await start(harness, project)
    page = await Page(harness).open()
    data = (await page.control("section", page="rules"))["data"]
    assert any(item["key"] == "consecutive_fails" for item in data["builder"])
    for bad in (
        dict(condition="budget_context", amount="101"),
        dict(condition="change_file", target="../other"),
        dict(condition="command_again", effect="tell", target="pytest"),
        dict(condition="bad", target="test"),
    ):
        reply = await page.control("custom_rule", **({"effect": "hold"} | bad))
        assert not reply["ok"]
    assert not (await page.control("section", page="rules"))["data"]["rules"]
    assert (await page.control("custom_rule", condition="budget_time", effect="hold", amount="12"))[
        "ok"
    ]
    await page.until(lambda p: p.state["now"]["rules"])
    assert page.state["now"]["rules"][0]["value"] == 720000
    assert (
        await page.control(
            "custom_rule", condition="change_file", effect="tell", target="notes.txt"
        )
    )["ok"]
    assert (
        await page.control("custom_rule", condition="budget_steps", effect="tell", amount="20")
    )["ok"]
    await asyncio.sleep(0)
    rules = (await page.control("section", page="rules"))["data"]
    assert [row[-1] for row in rules["rules"]] == ["hold", "tell", "tell"]
    assert [meta["watch"] for meta in rules["rule_meta"]] == [False, False, True]
    ident = rules["rules"][1][0]
    assert (await page.control("toggle_rule", rule=ident))["ok"]
    assert (await page.control("remove_rule", rule=ident))["ok"]


async def test_stale_step_rules_fall_back_to_session_rules(app):
    harness, project = app
    await start(harness, project)
    page = await Page(harness).open()
    key = "task:99:call:missing"
    generic = await page.control("section", page="rules")
    stale = await page.control("section", page="rules", key=key)
    assert stale == {**generic, "data": {**generic["data"], "step_missing": True}}
    with pytest.raises(GearFifthError, match="Choose a step in the current task"):
        await page.control("rule_option", key=key, option=0)


async def test_a_watch_notice_expires_without_another_event(app):
    harness, project = app
    await start(harness, project)
    page = await Page(harness).open()
    feed = harness.server.activity_service.feed
    feed.model.fires.append((now_ms() - TOLD_MS + 1200, "A watch fired"))
    await page.open()
    assert page.state["now"]["told"] == "A watch fired"
    assert not feed.running
    async with asyncio.timeout(4):
        await page.until(lambda p: "told" not in p.state["now"])


async def test_a_large_activity_section_is_built_off_the_event_loop(app, monkeypatch):
    harness, project = app
    await start(harness, project)
    page = await Page(harness).open()
    main = threading.get_ident()
    threads = []
    snapshot = ActivityModel.snapshot_for_terminal

    def record(model, now):
        threads.append(threading.get_ident())
        return snapshot(model, now)

    monkeypatch.setattr(ActivityModel, "snapshot_for_terminal", record)
    monkeypatch.setattr(ActivityFeed, "long", property(lambda feed: True))
    result = await page.control("section", page="chapters")
    assert result["ok"] and threads and main not in threads


async def test_panel_stop_is_bound_to_the_requested_task(app):
    harness, project = app
    waiting = gated(harness, "Done")
    await start(harness, project)
    running = send(harness)
    await asyncio.wait_for(waiting.entered.wait(), 5)
    page = await Page(harness).open()
    seq = page.state["task"]["seq"]
    try:
        assert not (await page.control("stop_task", confirmed=True, task_seq=seq + 1))["ok"]
        assert not (await page.control("stop_task", confirmed=True, task_seq=seq, session="past"))[
            "ok"
        ]
        assert (await page.control("stop_task", confirmed=True, task_seq=seq))["ok"]
    finally:
        waiting.release.set()
    assert (await asyncio.wait_for(running, 10))["stop"] == "cancelled"
