"""Search and review a live or saved task through the actual panel controls."""

import asyncio
import json
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import patch

from activity_fixtures import Recorder, at
from prompt_toolkit.keys import Keys
from test_terminal_interactive import DRIVER, PtyClient
from test_terminal_panel import ALL, WIDTH, Controls, Result, panel_for, texts
from test_terminal_panel_resume import (
    FIRST,
    WAIT_FOR_SESSIONS,
    fold_tasks,
    open_saved,
    save_session,
)
from test_terminal_panel_screen import ASK_DRIVER, ESC, F3, MANY_DRIVER, PANEL, click
from test_terminal_screen import box_open, decline

from gearfifth import terminal_panel
from gearfifth.activity import AWAY_MS, ActivityModel, TaskRow
from gearfifth.activity_timeline import TimelinePhase, TimelineStep
from gearfifth.session import Session
from gearfifth.terminal_panel import View, matched_steps


def timeline(count, prefix="file"):
    return tuple(
        TimelineStep(
            f"{prefix}:{n}",
            n * 1000,
            "edit",
            f"Wrote {prefix}_{n:02d}.txt",
            n + 1,
            step_ids=(f"write:{n}",),
            detail=(f"workspace/{prefix}_{n:02d}.txt",),
        )
        for n in range(count)
    )


def key(panel, key, data=None):
    bindings = [binding for binding in panel.keys.get_bindings_for_keys((key,)) if binding.filter()]
    bindings[-1].handler(SimpleNamespace(data=key if data is None else data))


def event_row(panel, chosen):
    return next(
        target.row for target in panel.last.targets if target.action[:2] == ("press", chosen)
    )


def panel_text(client, columns):
    return "\n".join(
        row[-PANEL:]
        for row in client.screen()
        if row[columns - PANEL - 1 : columns - PANEL] in {"│", "┃", "|", "#"}
    )


def test_search_uses_the_public_label_details_lifecycle_and_outcome():
    first, second, third = timeline(3)
    first = replace(
        first,
        text="Ran pytest",
        kind="run",
        right="exit 17",
        mark="failed",
        detail=("src/Café/Straße/test_gear.py",),
        step_ids=("unlisted-id",),
        phases=(TimelinePhase("Requested", 1, 1), TimelinePhase("Started", 2, 2)),
    )
    second = replace(second, text="Ran pytest", right="running", running=True)
    items = (first, second, third)
    assert matched_steps(items, " PYTEST 17 cafe\u0301 STRASSE ") == (first,)
    assert matched_steps(items, "started FAILED") == (first,)
    assert matched_steps(items, "running") == (second,)
    assert matched_steps(items, "pytest") == (first, second)
    assert matched_steps(items, "unlisted-id") == ()
    assert matched_steps(items, "  ") == items


def test_keyboard_rows_and_search_text_are_reused_across_timer_frames_and_event_updates(
    monkeypatch,
):
    items = timeline(250)
    view = View()
    seen = []
    search_text = terminal_panel._search_text

    def record(step):
        seen.append(step)
        return search_text(step)

    monkeypatch.setattr(terminal_panel, "_search_text", record)
    full = view.timeline_listing(items)
    assert not seen
    assert view.timeline_listing(items) is full
    view.search_query = "FILE_18"
    matching = view.timeline_listing(items)
    assert seen == list(items)
    assert matching.steps == matched_steps(items, view.search_query)
    seen.clear()
    assert view.timeline_listing(items) is matching
    view.search_query = "file_18  "
    assert view.timeline_listing(items) is matching
    changed = replace(items[18], text="Finished the job", detail=("Outcome known",))
    extended = (*items[:18], changed, *items[19:], replace(items[0], key="extra", text="file_18"))
    updated = view.timeline_listing(extended)
    assert seen == [changed, extended[-1]]
    assert updated.steps == matched_steps(extended, view.search_query)
    assert updated.entries[0][1] is full.entries[180][1]
    view.search_query = ""
    assert view.timeline_listing(extended).entries[0][1] is full.entries[0][1]
    assert view.timeline_listing(extended).entries[18][1] is not full.entries[18][1]


def test_search_edits_in_the_panel_and_no_match_accepts_no_action():
    controls = Controls()
    items = timeline(16)
    panel, app, _, _ = panel_for(replace(ALL["mid_work"], timeline=items), controls=controls)
    panel.drawn(WIDTH, 20)
    panel.click(("search",))
    assert app.has_focus(panel.window) and panel.view.search_editing
    for letter in "yNshpmwbv.1234/":
        key(panel, letter)
    assert panel.view.search_query == "yNshpmwbv.1234/"
    assert panel.view.chosen is None and "No matching steps" in "".join(texts(panel.last))
    assert controls.calls == [] and panel.composer_stub.typed == []
    key(panel, Keys.ControlM, "")
    assert not panel.view.search_editing
    key(panel, Keys.ControlM, "")
    assert controls.calls == [] and panel.view.page is None

    key(panel, "/")
    key(panel, Keys.ControlU, "")
    key(panel, Keys.BracketedPaste, "WROTE\r\nworkspace/FILE_07")
    assert panel.view.search_query == "WROTE workspace/FILE_07"
    assert panel.view.chosen == "event:file:7"
    key(panel, Keys.Home, "")
    key(panel, Keys.Delete, "")
    key(panel, "w")
    key(panel, Keys.ControlE, "")
    key(panel, Keys.ControlH, "")
    key(panel, "8")
    assert panel.view.search_query == "wROTE workspace/FILE_08"
    assert panel.view.chosen == "event:file:8"
    key(panel, Keys.ControlM, "")
    key(panel, Keys.ControlM, "")
    assert panel.view.opened == "event:file:8"
    key(panel, Keys.Escape, "")
    assert panel.view.opened is None and panel.view.search_query
    key(panel, Keys.Escape, "")
    assert not panel.view.search_query and panel.view.follow
    assert panel.view.chosen == "event:file:15"
    assert app.has_focus(panel.window)
    key(panel, Keys.Escape, "")
    assert app.has_focus(panel.composer_stub.window) and not panel.browsing()
    assert panel.esc_dropped()


def test_local_navigation_reuses_the_timer_snapshot_until_the_model_changes():
    items = timeline(50)
    activity = replace(ALL["mid_work"], timeline=items, away=None, unseen=0)
    panel, _, model, clock = panel_for(activity)
    panel.drawn(WIDTH, 18)
    panel.enter()
    for _ in range(5):
        panel.key_pressed()
        panel.move(-1)
    panel.start_search()
    for char in "file_04":
        panel.key_pressed()
        panel.edit_search(char)
    assert model.snapshots == 1 and len(model.keys) == 12

    new = replace(items[-1], key="new", text="New file_04")
    model.activity = replace(activity, timeline=(*items, new))
    panel.feed({"type": "assistant_delta", "text": "update"})
    panel.finish_search()
    assert model.snapshots == 2
    assert panel.view.timeline_listing(model.activity.timeline).steps[-1] is new
    clock[0] += 0.3
    panel.tick()
    timer_snapshot = panel.snapshot()
    count = model.snapshots
    panel.drawn(WIDTH, 18)
    assert panel.snapshot() is timer_snapshot and model.snapshots == count

    # The reciprocal race: an arrow took this interval's snapshot just before
    # the timer fired. The live beacon and renderer both reuse that fresh view.
    clock[0] += 0.26
    panel.move(-1)
    before_tick = model.snapshots
    assert before_tick == count + 1
    clock[0] += 0.01
    panel.tick()
    panel.snapshot()
    assert model.snapshots == before_tick

    # Returning from "while you were away" still clears unread feedback immediately.
    model.activity = replace(model.activity, unseen=3)
    panel.snapshot(refresh=True)
    model.activity = replace(model.activity, unseen=0)
    panel.key_pressed()
    assert panel.snapshot().unseen == 0 and model.snapshots == before_tick + 2


def test_an_acknowledged_finished_task_stays_cached_until_a_visible_input_changes(monkeypatch):
    record = Recorder()
    record.ask(0, "Inspect the project")
    record.read(1, 2, "r1", "source.py")
    record.ended(3)
    model = ActivityModel()
    for event in record.events:
        model.feed(event)
    clock, window = [at(4) / 1000], [None]
    panel, _, _, _ = panel_for(model.snapshot(at(4)), context_window=lambda: window[0])
    panel.model, panel.clock = model, lambda: clock[0]
    model.key_pressed(at(4))
    snapshots = []
    original = model.snapshot_for_terminal

    def counted(now):
        snapshots.append(now)
        return original(now)

    def tick():
        clock[0] += 0.3
        panel.tick()
        panel.drawn(WIDTH, 20)
        return panel.snapshot()

    monkeypatch.setattr(model, "snapshot_for_terminal", counted)
    panel.drawn(WIDTH, 20)
    done = panel.snapshot()
    for _ in range(12):
        panel.jobs([])
        assert tick() is done
    assert len(snapshots) == 1

    window[0] = 200_000
    for _ in range(4):
        latest = tick()
    assert latest.footer.context_window == 200_000 and len(snapshots) == 2
    panel.history(ActivityModel(), [])
    assert tick() is latest
    panel.history(model, [])
    assert tick() is not latest and len(snapshots) == 3
    panel.feed({"type": "policy_changed", "approval": "auto"})
    assert tick().footer.permissions == "Auto"

    job = {"id": "job", "command": "check", "created_ms": at(1), "state": "running"}
    panel.jobs([job])
    running = tick()
    assert running.background[0].state == "running" and tick() is not running
    panel.jobs([{**job, "state": "exited", "exit_code": 0}])
    assert tick().background[0].state == "done"
    panel.key_pressed()
    settled = tick()
    assert tick() is settled
    panel.feed({"type": "user_message", "text": "Continue"})
    current = tick()
    assert current.title == "Continue" and tick().elapsed_ms > current.elapsed_ms


def test_finished_helpers_and_temporary_notices_expire_on_an_otherwise_quiet_panel():
    record = Recorder()
    record.ask(0, "Review")
    record.model(1, [("child", "task", {"description": "Read the guide"})])
    record.started(1, "child", "task", "task")
    record.add(2, {"type": "helper_finished", "call_id": "child", "requests": 1, "steps": []})
    record.finished(2, "child", output="Ready")
    record.ended(3)
    model = ActivityModel()
    for event in record.events:
        model.feed(event)
    clock = [at(4) / 1000]
    panel, app, _, _ = panel_for(model.snapshot(at(4)))
    panel.model, panel.clock = model, lambda: clock[0]
    model.key_pressed(at(4))
    panel.drawn(WIDTH, 25)
    assert panel.snapshot().subagents[0].state == "done"
    clock[0] += 11
    before = app.invalidated
    panel.tick()
    assert not panel.snapshot().subagents and app.invalidated > before
    panel.say("Temporary note")
    panel.drawn(WIDTH, 25)
    assert "Temporary note" in "".join(texts(panel.last))
    clock[0] += 7
    panel.tick()
    assert "Temporary note" not in "".join(texts(panel.drawn(WIDTH, 25)))


def test_mouse_only_review_keeps_unread_history_and_changes_at_the_away_deadline():
    record = Recorder()
    record.ask(0, "Check the file")
    record.read(1, 2, "r", "notes.py")
    record.ended(3)
    model = ActivityModel()
    for event in record.events:
        model.feed(event)
    start = at(0) / 1000
    clock = [start + 4]
    panel, _, _, _ = panel_for(model.snapshot(at(4)))
    panel.model, panel.clock = model, lambda: clock[0]
    panel.drawn(WIDTH, 18)
    panel.wheel(-1)
    unread = panel.snapshot()
    assert unread.unseen and unread.away is None
    clock[0] = start + AWAY_MS / 1000 - 0.3
    panel.tick()
    assert panel.snapshot() is unread
    clock[0] = start + AWAY_MS / 1000
    panel.tick()
    away = panel.snapshot()
    assert away.away is not None and away.unseen == unread.unseen
    clock[0] += 120
    panel.tick()
    panel.wheel(-1)
    assert panel.snapshot() is away
    panel.key_pressed()
    seen = panel.snapshot()
    assert seen.away is None and not seen.unseen


def test_review_keeps_the_visible_anchor_on_append_update_reorder_and_resize():
    items = timeline(60)
    panel, _, model, clock = panel_for(replace(ALL["mid_work"], timeline=items))
    panel.drawn(WIDTH, 18)
    panel.enter()
    assert panel.view.chosen == "event:file:59"
    panel.move(-20)
    chosen = panel.view.chosen
    screen_y = event_row(panel, chosen)
    assert panel.view.review_at == len(items)
    late = replace(items[0], key="late", at_ms=500)
    tail = replace(items[-1], key="new", at_ms=61000)
    model.activity = replace(
        model.activity,
        timeline=(items[0], late, *items[1:-1], replace(items[-1], right="done"), tail),
    )
    clock[0] += 1
    panel.drawn(WIDTH, 18)
    assert panel.view.chosen == chosen and event_row(panel, chosen) == screen_y
    assert "2 new" in "".join(texts(panel.last))
    panel.drawn(WIDTH, 10)
    assert event_row(panel, chosen) < 10
    panel.drawn(WIDTH, 32)
    assert event_row(panel, chosen) < 32
    panel.edge("last")
    assert panel.view.follow and panel.view.review_at is None and panel.view.chosen == "event:new"
    assert "2 new" not in "".join(texts(panel.last))


def test_a_later_selection_holds_its_screen_row_when_an_open_entry_gains_details():
    items = timeline(80)
    panel, _, model, clock = panel_for(replace(ALL["mid_work"], timeline=items))
    panel.drawn(WIDTH, 17)
    panel.enter()
    panel.edge("first")
    panel.act(("activate",))
    panel.move(20, scroll=True)
    panel.move(3)
    chosen = panel.view.chosen
    y = event_row(panel, chosen)
    assert panel.view.opened == "event:file:0"
    for new in (
        (*items[:5], replace(items[5], key="before"), *items[5:]),
        (replace(items[0], detail=("Alpha detail", "Beta detail", "Gamma detail")), *items[1:]),
        items[1:],
    ):
        model.activity = replace(model.activity, timeline=new)
        clock[0] += 1
        panel.drawn(WIDTH, 17)
        assert panel.view.chosen == chosen and event_row(panel, chosen) == y
    assert panel.view.opened is None


def test_a_matching_result_can_change_under_review_and_end_always_returns_to_live():
    items = timeline(5)
    panel, _, model, clock = panel_for(replace(ALL["mid_work"], timeline=items))
    panel.drawn(WIDTH, 20)
    panel.start_search()
    panel.edit_search("FILE_02")
    panel.finish_search()
    assert panel.view.chosen == "event:file:2"
    model.activity = replace(
        model.activity, timeline=(*items[:2], replace(items[2], text="Done", detail=()), *items[3:])
    )
    clock[0] += 1
    panel.drawn(WIDTH, 20)
    assert panel.view.chosen is None
    assert panel.view.review_at == 5
    panel.edge("last")
    assert (
        panel.view.search_query == "" and panel.view.chosen == "event:file:4" and panel.view.follow
    )


def test_earlier_task_has_its_own_search_edges_and_escape_restores_the_live_position():
    current, archived = timeline(30), timeline(36, "old")
    earlier = TaskRow("Archived project", 100, 1, 1, 0, "done", len(archived), timeline=archived)
    controls = Controls()
    panel, _, _, _ = panel_for(
        replace(ALL["mid_work"], timeline=current, earlier=(earlier,)), controls=controls
    )
    panel.drawn(WIDTH, 16)
    panel.enter()
    panel.move(-10)
    position = panel.view.position()
    panel.open_page("track", "history")
    panel.act(("past", 0))
    assert panel.view.chosen == "event:old:0" and panel.view.review_at is None
    panel.edge("last")
    assert panel.view.chosen == "event:old:35" and not panel.view.follow
    panel.start_search()
    panel.edit_search("file_12")
    assert panel.view.chosen is None
    panel.clear_search()
    panel.start_search()
    panel.edit_search("OLD_12")
    panel.finish_search()
    assert panel.view.chosen == "event:old:12"
    for letter in "h.pmbwv":
        key(panel, letter)
    assert controls.calls == []
    panel.feed({"type": "user_message", "text": "Continue"})
    assert panel.view.search_query == "OLD_12" and panel.view.past == 0
    panel.escape()
    assert panel.view.chosen == "event:old:35"
    panel.escape()
    assert panel.view.page == "track" and panel.view.chosen == "past:0"
    panel.escape()
    # The current task changed while the reader was away. Return to its live end.
    assert panel.view.follow and panel.view.chosen == "event:file:29"

    panel.move(-10)
    assert panel.view.position() == position
    panel.open_page("track", "history")
    panel.act(("past", 0))
    panel.open_page("rules")
    panel.escape()
    assert panel.view.position() == position
    panel.open_page("track", "history")
    panel.act(("current-timeline",))
    assert panel.view.page is None and panel.view.chosen == "event:file:29" and panel.view.follow


def test_mouse_search_and_real_typed_commands_keep_the_main_draft_intact(tmp_path):
    columns = 147
    client = PtyClient(tmp_path, driver=MANY_DRIVER)
    try:
        client.resize(columns, 28)
        client.until("Tab mode")
        client.send("Write the files\r")
        client.until("MANY_DONE", timeout=20)
        client.until_condition(lambda: "Task completed" in panel_text(client, columns))
        client.send("a draft")
        y, row = next((i, row) for i, row in enumerate(client.screen()) if "Find" in row[-PANEL:])
        click(client, row.rindex("Find"), y)
        client.until_condition(lambda: "Enter results" in panel_text(client, columns))
        client.send("hpmbwsv.1234/yn")
        client.until_condition(lambda: "hpmbwsv.1234/yn" in panel_text(client, columns))
        client.send("\x15\x1b[200~FILE_17\r\nWROTE\x1b[201~")
        client.until_condition(lambda: "1 match" in panel_text(client, columns))
        client.send("\r")
        client.until_condition(lambda: "Enter details" in panel_text(client, columns))
        client.send("\r")
        client.until_condition(lambda: "Show in chat" in panel_text(client, columns))
        client.send(ESC)
        client.until_condition(lambda: "Show in chat" not in panel_text(client, columns))
        client.send("\x07!")
        client.until_condition(lambda: "build › a draft!" in "\n".join(client.screen()))
        client.send(F3)
        client.until_condition(lambda: "Esc back" in panel_text(client, columns))
        client.send("\x1b[F")
        client.until_condition(
            lambda: (
                "Task completed" in panel_text(client, columns)
                and "1 match" not in panel_text(client, columns)
            )
        )
    finally:
        client.close()


def test_search_click_cannot_take_an_approval(tmp_path):
    columns = 148
    client = PtyClient(tmp_path, driver=ASK_DRIVER)
    try:
        client.resize(columns, 34)
        client.until("Tab mode")
        client.send("Fix the value\r")
        question = "Make this change to value.txt?"
        box_open(client, question)
        y, row = next((i, row) for i, row in enumerate(client.screen()) if "Find" in row[-PANEL:])
        click(client, row.rindex("Find"), y)
        box_open(client, question)
        assert "Enter results" not in panel_text(client, columns)
        decline(client)
        client.until("ASK_DONE", timeout=15)
        assert (client.project / "value.txt").read_text() == "broken"
    finally:
        client.close()


GATED_DRIVER = r"""
import asyncio
import sys
from pathlib import Path
import gearfifth.cli as cli
from gearfifth.providers.scripted import ScriptedProvider, text_reply, tool_reply

class Gated(ScriptedProvider):
    async def stream(self, request, cancel=None):
        if self.remaining() == 2:
            Path("waiting.fixture").touch()
            while not Path("continue.fixture").exists():
                await asyncio.sleep(.02)
        async for event in super().stream(request, cancel):
            yield event

for path in ("alpha.txt", "beta.txt"):
    Path(path).write_text("fixture")
provider = Gated([
    tool_reply("one", "read", {"path": "alpha.txt"}),
    tool_reply("two", "read", {"path": "beta.txt"}),
    text_reply("LIVE_DONE"),
])
cli.create_provider = lambda *args, **kwargs: provider
sys.argv = ["gearfifth", "--mode", "build", "--model", "fixture", "--auto"]
cli.main()
"""


def test_typed_search_survives_a_live_resize_and_live_arrivals(tmp_path):
    columns = 145
    client = PtyClient(tmp_path, driver=GATED_DRIVER)
    try:
        client.resize(columns, 27)
        client.until("Tab mode")
        client.send("/hel")
        client.until_condition(lambda: "build › /hel" in "\n".join(client.screen()))
        assert "Enter results" not in panel_text(client, columns)
        client.send("\x03")
        client.send("Read the files\r")
        client.until_condition(lambda: (client.project / "waiting.fixture").exists())
        client.until_condition(lambda: "Read alpha.txt" in panel_text(client, columns))
        client.send("my draft\x07/alph")
        client.until_condition(lambda: "Find  alph" in panel_text(client, columns))
        client.send("\x03")  # Cancel this query locally, without stopping the live task.
        client.until_condition(lambda: "Enter results" not in panel_text(client, columns))
        client.send("/alph")
        client.until_condition(lambda: "Find  alph" in panel_text(client, columns))

        # Keep the active field while moving from the side-by-side layout to its overlay.
        columns = 96
        client.resize(columns, 19)
        client.until_condition(lambda: "Find  alph" in panel_text(client, columns))
        client.send("\x01\x04a\x05a.txt\r")  # Home, forward-delete, restore, end, finish.
        client.until_condition(lambda: "Enter details" in panel_text(client, columns))
        chosen = next(
            row.strip()
            for row in panel_text(client, columns).splitlines()
            if row.strip().startswith("›")
        )

        (client.project / "continue.fixture").touch()
        client.until("LIVE_DONE")
        client.until_condition(lambda: " new " in panel_text(client, columns))
        assert chosen in panel_text(client, columns)
        assert "build › my draft" in "\n".join(client.screen())
        client.send("\x1b[F")
        client.until_condition(lambda: "Task completed" in panel_text(client, columns))
        assert "Find  alpha" not in panel_text(client, columns)
        client.send(ESC)
        client.until_condition(lambda: not panel_text(client, columns))
        client.send("!")
        client.until_condition(lambda: "build › my draft!" in "\n".join(client.screen()))
    finally:
        client.close()


def test_archived_search_and_return_to_current_from_a_real_saved_session(tmp_path):
    columns = 160
    client = open_saved(tmp_path, ("--resume", FIRST))
    try:
        client.until_condition(lambda: "Read current.py" in panel_text(client, columns))
        client.send("draft")
        fold_tasks(client)
        client.until_condition(lambda: "Earlier task" in panel_text(client, columns))

        def press_words(words):
            y, row = next(
                (i, row) for i, row in enumerate(client.screen()) if words in row[-PANEL:]
            )
            click(client, row.rindex(words), y)

        press_words("Earlier task")
        client.until_condition(lambda: "▾ 1  Earlier task" in panel_text(client, columns))

        def selected():
            return next(
                row.strip()
                for row in panel_text(client, columns).splitlines()
                if row.strip().startswith("› ")
            )

        first = selected()
        client.send("\t")
        client.until_condition(lambda: selected() != first)
        client.send("\x1b[Z")
        client.until_condition(lambda: selected() == first)
        client.send("\x04")
        client.until_condition(lambda: selected() != first)
        assert client.screen()[-1].strip().startswith("ask")
        assert any("plan › draft" in row for row in client.screen())
        client.send("\x01")  # Ctrl-A and Ctrl-E reach both ends on a compact keyboard.
        client.until_condition(lambda: selected() == first)
        client.send("\x05")
        client.until_condition(lambda: "Task completed" in selected())
        assert "▾ 1  Earlier task" in panel_text(client, columns)
        client.send("/current.py")
        client.until_condition(lambda: "No matching steps" in panel_text(client, columns))
        client.send("\x15archive.py\r")
        client.until_condition(lambda: "Enter details" in panel_text(client, columns))
        client.send("\x1b[F")
        client.until_condition(lambda: "Find  archive.py" in panel_text(client, columns))
        assert "Read current.py" not in panel_text(client, columns)

        client.send(F3)
        client.until_condition(lambda: "Ctrl-G browse" in panel_text(client, columns))
        press_words("Earlier task")
        client.until_condition(lambda: "Export latest task" in panel_text(client, columns))
        assert "Esc back" in panel_text(client, columns)
        client.send("\r")
        client.until_condition(lambda: "▾ 1  Earlier task" in panel_text(client, columns))
        assert "Find  archive" not in panel_text(client, columns)
        press_words("Earlier task")
        client.until_condition(lambda: "Export latest task" in panel_text(client, columns))
        press_words("Current task")
        client.until_condition(lambda: "Read current.py" in panel_text(client, columns))
        assert "› " in next(
            row for row in panel_text(client, columns).splitlines() if "Task completed" in row
        )
        client.send("\x01")
        client.until_condition(lambda: "Task started" in selected())
        client.send("\x05")
        client.until_condition(lambda: "Task completed" in selected())
        client.send("\x07\x01!\x05?")
        client.until_condition(lambda: "plan › !draft?" in "\n".join(client.screen()))
        assert not (client.project / "requests.jsonl").exists()
    finally:
        client.close()


def test_archived_controls_keep_a_different_live_task_and_draft_intact(tmp_path):
    columns = 160
    client = PtyClient(tmp_path)
    try:
        client.resize(columns, 36)
        client.until("Tab mode")
        client.send("Earlier task\r")
        client.until("NEXT_TASK_COMPLETED")
        client.until_condition(lambda: "Task completed" in panel_text(client, columns))
        client.send("slow job\r")
        client.until("STREAM_READY")
        client.send("unsent update")
        fold_tasks(client)
        client.until_condition(lambda: "Earlier task" in panel_text(client, columns))
        y, row = next(
            (i, row) for i, row in enumerate(client.screen()) if "Earlier task" in row[-PANEL:]
        )
        click(client, row.rindex("Earlier task"), y)
        client.until_condition(lambda: "▾ 1  Earlier task" in panel_text(client, columns))
        client.send("\t\x1b[Z\x04\x03")
        client.until_condition(lambda: "Ctrl-G browse" in panel_text(client, columns))
        client.send("!")
        client.until_condition(lambda: any("unsent update!" in row for row in client.screen()))
        journal = next((client.home / ".gearfifth" / "sessions").glob("*.jsonl"))
        records = [json.loads(line)["kind"] for line in journal.read_text().splitlines()]
        beginning = max(i for i, event in enumerate(records) if event["type"] == "user_message")
        assert records[beginning]["text"] == "slow job"
        assert all(event["type"] != "turn_ended" for event in records[beginning:])
        client.send("\x03")  # The composer still owns its intentional interrupt.
        client.until("cancelled")
    finally:
        client.close()


def test_an_overlay_shrinks_to_fit_a_terminal_narrower_than_the_usual_panel(tmp_path):
    client = open_saved(tmp_path, ("--resume", FIRST))
    try:
        client.until_condition(lambda: "Read current.py" in panel_text(client, 160))
        client.send("draft" + F3 + "/cur")
        client.until_condition(lambda: "Find  cur" in panel_text(client, 160))
        for width, height in ((42, 18), (36, 17), (26, 13)):
            client.resize(width, height)
            client.until_condition(lambda: len(client.screen()[0]) == width)
            client.until_condition(lambda: any("Find  cur" in row for row in client.screen()))
            assert client.screen()[0][0] == "┃"
            assert all("too small" not in row.lower() for row in client.screen())
        client.send("\r")
        client.until_condition(lambda: any("Esc back" in row for row in client.screen()))
        client.send(ESC)
        client.until_condition(lambda: all("Find  cur" not in row for row in client.screen()))
        client.send(ESC)
        client.until_condition(lambda: all("Esc back" not in row for row in client.screen()))
        client.send("!")
        client.until_condition(lambda: any("plan › draft!" in row for row in client.screen()))
    finally:
        client.close()


async def test_track_matches_only_the_current_parent_result_and_drops_it_on_task_change():
    main = replace(timeline(1)[0], step_ids=("reused",), result_seq=31)
    child = replace(main, key="child", parent_call_id="helper", result_seq=27)
    archived = TaskRow(
        "Earlier task", 100, 0, 0, 0, "done", 1, timeline=(replace(main, result_seq=9),)
    )
    activity = replace(ALL["mid_work"], earlier=(archived,), timeline=(main, child))
    controls = Controls()
    panel, _, model, _ = panel_for(activity, controls=controls)
    opened, requested = [], []
    result = asyncio.get_running_loop().create_future()

    def details(seq):
        requested.append(seq)
        return result

    controls.step_details = details
    panel.conversation.show_record = opened.append
    panel.task_seq = 20
    panel.drawn(WIDTH, 24)
    panel.enter()
    panel.open_page("track")
    panel.act(("track-step", ("reused",), 0, activity.task_started_ms))
    assert requested == [31]
    panel.feed({"seq": 44, "kind": {"type": "user_message", "text": "Another task"}})
    result.set_result(Result(True, value={"event_seq": 31}))
    await asyncio.sleep(0)
    assert not opened and panel.browsing()

    # Even a queued Track action that outlives the screen that produced it is harmless.
    model.activity = replace(activity, task_started_ms=activity.task_started_ms + 1)
    panel.snapshot(refresh=True)
    panel.act(("track-step", ("reused",), 0, activity.task_started_ms))
    assert requested == [31]


def test_track_reused_ids_and_groups_land_on_individual_steps_without_guessing_output():
    original = replace(timeline(1)[0], step_ids=("same",), result_seq=11)
    repeated = replace(
        original, key="later", at_ms=7, result_seq=19, phases=(TimelinePhase("Started", 9, 18),)
    )
    other = replace(original, key="third", at_ms=10, step_ids=("other",), result_seq=23)
    activity = replace(ALL["mid_work"], timeline=(original, repeated, other))
    controls = Controls()
    panel, app, _, _ = panel_for(activity, controls=controls)
    records = []
    controls.step_details = lambda seq: Result(True, value=seq)
    panel.conversation.show_record = records.append
    panel.drawn(WIDTH, 24)
    panel.enter()

    def select(ids, at):
        panel.open_page("track")
        panel.act(("track-step", ids, at, activity.task_started_ms))

    # The live handle belongs to the later use of the same ID. The earlier
    # row's exact time and the later one's recorded phase each resolve safely.
    panel.lines["same"], panel.seqs["same"] = "later live command", 19
    select(("same",), 0)
    assert records == [11] and not panel.conversation.shown
    select(("same",), 9)
    assert panel.conversation.shown == ["later live command"] and panel.browsing()

    # The legacy grouped row keeps its usual scroll-to-live behavior.
    select(("other", "same"), None)
    assert panel.conversation.shown == ["later live command"] * 2 and panel.view.page == "track"
    panel.lines.clear()
    for ids, when in ((("same", "other"), None), (("same",), None), (("same",), 99)):
        select(ids, when)
        assert panel.view.page is None and panel.view.chosen == "event:" + original.key
        assert app.has_focus(panel.window) and not panel.view.opened
        assert not panel.view.follow and records == [11]
        panel.move(1)
        assert panel.view.chosen == "event:" + repeated.key


TRACK_CONTINUE_DRIVER = r"""
import os
import sys
from pathlib import Path
import gearfifth.cli as cli
from gearfifth.providers.scripted import ScriptedProvider, text_reply, tool_reply

reopen = bool(os.environ.get("GEARFIFTH_TEST_TRACK_REOPEN"))
if not reopen:
    Path("evidence.txt").write_text("TRACK_RECORDED_VALUE\n")
provider = ScriptedProvider([
    tool_reply("run", "shell", {"command": "cat evidence.txt"}),
    text_reply("CHECK_WAS_RECORDED"),
])
cli.create_provider = lambda *args, **kwargs: provider
sys.argv = ["gearfifth", "--model", "fixture", "--mode", "build", "--auto"]
if reopen:
    sys.argv.append("--continue")
try:
    cli.main()
except SystemExit as error:
    if error.code not in (0, None):
        raise
if not reopen:
    os.environ["GEARFIFTH_TEST_TRACK_REOPEN"] = "1"
    os.execv(sys.executable, [sys.executable, *sys.orig_argv[1:]])
"""


def test_track_reopens_recorded_command_output_after_continue_without_reexecution(tmp_path):
    columns = 162
    client = PtyClient(tmp_path, driver=TRACK_CONTINUE_DRIVER)

    def chat():
        return [row[: columns - PANEL - 1].strip() for row in client.screen()]

    try:
        client.resize(columns, 35)
        client.until("Tab mode")
        client.send("Run the check\r")
        client.until("CHECK_WAS_RECORDED", timeout=15)
        client.until_condition(lambda: "Task completed" in panel_text(client, columns))
        (client.project / "evidence.txt").write_text("CHANGED_VALUE\n")
        client.send("/quit\r")
        client.until_condition(
            lambda: any("Resumed session" in line for line in chat()), timeout=15
        )
        client.send("draft" + F3 + "vvv")
        client.until_condition(lambda: "· runs" in panel_text(client, columns))
        y, row = next(
            (y, row)
            for y, row in enumerate(client.screen())
            if "Ran cat evidence.txt" in row[-PANEL:]
        )
        click(client, row.rindex("Ran cat evidence.txt"), y)
        client.until_condition(lambda: "TRACK_RECORDED_VALUE" in chat())
        assert "Recorded output · byte offset 0" in chat()
        assert "CHANGED_VALUE" not in chat() and "Esc back" in panel_text(client, columns)
        client.send("\x07!")
        client.until_condition(lambda: "build › draft!" in chat())
    finally:
        client.close()


def repeated_rejections():
    record = Recorder(session=FIRST)
    record.ask(0, "Review the attempts")
    # Imported providers can reuse a call ID. All three operations here also
    # have the same millisecond, so only the recorded event identifies a failure.
    for path, cause in (
        ("gone.py", "path_not_found"),
        ("folder", "invalid_arguments"),
        ("live.py", ""),
    ):
        call = {"id": "same", "name": "read", "arguments": {"path": path}}
        record.add(
            1,
            {
                "type": "assistant_message",
                "content": [{"type": "tool_use", **call}],
                "stop": {"kind": "tool_use"},
            },
        )
        record.add(1, {"type": "tool_call_requested", "call": call})
        if cause:
            record.add(
                1,
                {
                    "type": "tool_call_rejected",
                    "call_id": "same",
                    "error": {"code": cause, "message": "Input not accepted"},
                },
            )
        else:
            record.read(1, 1, "same", path, output="LATER_SUCCESS_RECEIPT")
    record.ended(2)
    return record


def test_track_rejections_keep_distinct_choices_and_never_use_a_later_live_chat_line():
    model = ActivityModel()
    for event in repeated_rejections().events:
        model.feed(event)
    activity = model.snapshot_for_terminal(at(3))
    failures = [step for step in activity.timeline if step.mark == "failed"]
    expanded = activity.chapters[0].expanded_steps(activity.timeline)
    assert [row.timeline_key for row in expanded if row.mark == "failed"] == [
        step.key for step in failures
    ]
    assert [step.timeline_key for step in activity.steps] == [
        *(step.key for step in failures),
        None,
    ]
    controls = Controls()
    panel, app, model_stub, _ = panel_for(activity, controls=controls)
    panel.lines["same"] = "a later successful read"
    panel.drawn(WIDTH, 24)
    panel.enter()
    panel.view.filter = 3  # Track's failures.
    panel.open_page("track")
    choices = [choice for choice in panel.last.choices if choice.kind == "step"]
    assert len({choice.key for choice in choices}) == 2
    for choice, step in zip(choices, failures, strict=True):
        panel.open_page("track")
        panel.act(choice.action)
        assert panel.view.chosen == panel.view.opened == "event:" + step.key
        assert app.has_focus(panel.window) and not panel.view.follow
        assert "Show in chat" not in "".join(texts(panel.last))
    assert not panel.conversation.shown and not controls.calls

    # Even if another task gets the same wall-clock start, a previously drawn
    # Track action cannot open a different observation with its call ID.
    panel.open_page("track")
    model_stub.activity = replace(activity, timeline=(replace(failures[0], key="another-task"),))
    panel.snapshot(refresh=True)
    panel.act(choices[0].action)
    assert panel.view.page == "track" and not panel.conversation.shown


def test_click_and_enter_open_their_own_rejected_track_rows_after_continue(tmp_path):
    client = PtyClient(tmp_path, args=("--continue",), driver=WAIT_FOR_SESSIONS + DRIVER)
    columns = 160

    def side():
        return panel_text(client, columns)

    def selected():
        return next(
            (row.strip() for row in side().splitlines() if row.strip().startswith("› ")), ""
        )

    try:
        client.resize(columns, 38)
        journal = save_session(client, FIRST, [])
        with Session(journal.parent, FIRST, resume=True) as session:
            for event in repeated_rejections().events:
                with patch(
                    "gearfifth.session.time.time_ns", return_value=event["ts_ms"] * 1_000_000
                ):
                    session.append(event["kind"])
        (client.project / "sessions-ready").touch()
        client.until_condition(lambda: "Task completed" in side())
        client.send("unsent draft" + F3 + "vvvv")
        client.until_condition(lambda: "· failures" in side() and "invalid arguments" in side())
        y, row = next(
            (y, row) for y, row in enumerate(client.screen()) if "invalid arguments" in row[-PANEL:]
        )
        click(client, row.rindex("invalid arguments"), y)
        client.until_condition(
            lambda: "│ invalid arguments" in side() and "Did not run read · folder" in side()
        )
        assert "Show in chat" not in side() and "Esc back" in side()

        client.send("v")
        client.until_condition(lambda: "· failures" in side())
        for _ in range(len(side().splitlines())):
            if "path not found" in selected():
                break
            previous = selected()
            client.send("\x1b[B")
            client.until_condition(lambda: selected() != previous)
        assert "path not found" in selected()
        client.send("\r")
        client.until_condition(
            lambda: "│ path not found" in side() and "Did not run read · gone.py" in side()
        )
        assert not any("LATER_SUCCESS_RECEIPT" in line[:-PANEL] for line in client.screen())
        assert "Show in chat" not in side()
        client.send("\x07!")
        client.until_condition(
            lambda: any("plan › unsent draft!" in line for line in client.screen())
        )
    finally:
        client.close()
