"""Geometry and reading order of live, filtered and saved Activity timelines."""

from dataclasses import replace

import pytest
from activity_fixtures import Recorder, at
from prompt_toolkit.utils import get_cwidth
from test_terminal_panel import ALL, drawn_rows, panel_for, press, texts

from gearfifth.activity import ActivityModel, PlanItem, TaskRow
from gearfifth.activity_timeline import TimelinePhase, TimelineStep
from gearfifth.terminal_panel import View, matched_steps


@pytest.mark.parametrize(
    "page", ["timelines", "checkpoint-steps", "timeline-changes", "branch-result"]
)
def test_focused_timelines_inspector_width_tracks_size_and_returns_space_to_the_draft(page):
    panel, app, _, _ = panel_for(ALL["idle"], columns=154)
    panel.enter()
    assert panel.panel_columns() == 42
    panel.view.page = page
    for columns, width, conversation in (
        (154, 76, 77),
        (240, 96, 143),
        (120, 59, 60),
        (119, 96, 119),
        (84, 83, 84),
        (32, 31, 32),
    ):
        app.size.columns = columns
        assert panel.window.preferred_width(columns).preferred == width
        assert panel.conversation_columns() == conversation
        assert panel.over() == (columns < 120)
        assert panel.visible() and app.has_focus(panel.window)
    app.size.columns = 154
    app.layout.focus(panel.composer_stub.window)
    assert panel.view.browsing and panel.panel_columns() == 42
    app.layout.focus(panel.window)
    panel.may_browse = lambda: False
    assert panel.panel_columns() == 42
    panel.may_browse = lambda: True
    panel.leave()
    assert app.has_focus(panel.composer_stub.window)
    assert panel.panel_columns() == 42 and panel.conversation_columns() == 111


def test_resizing_timelines_to_an_overlay_preserves_focus_and_ctrl_g_restores_the_draft():
    from test_panel_timeline_graph import panel_with, source

    panel, _, _ = panel_with(source())
    app = panel.app
    panel.composer_stub.insert_text("Unsent draft")
    app.size.columns = 84
    panel.drawn(panel.panel_columns(), 22)
    panel.tick()
    assert panel.over() and app.has_focus(panel.window)
    assert panel.view.chosen == "checkpoint:fix"
    press(panel, "l", "escape")
    assert panel.view.chosen == "checkpoint:fix" and panel.panel_columns() == 83
    press(panel, "c-g")
    assert app.has_focus(panel.composer_stub.window)
    assert panel.composer_stub.typed == ["Unsent draft"] and panel.panel_columns() == 42
    assert panel.close_overlay() and not panel.visible()


def event_targets(frame):
    return [
        target
        for target in frame.targets
        if target.action[0] == "press" and target.action[1].startswith("event:")
    ]


def test_short_overview_and_review_give_priority_to_steps():
    activity = ALL["keep_an_eye"]
    live = drawn_rows(activity, height=20)
    assert len(event_targets(live)) >= 10
    assert any("Keep an eye" in row for row in texts(live))
    view = View(
        follow=False, review_at=len(activity.timeline), chosen=f"event:{activity.timeline[0].key}"
    )
    review = drawn_rows(activity, height=20, view=view)
    assert len(event_targets(review)) > len(event_targets(live))
    assert any("End latest" in row for row in texts(review))
    assert not any("Needs you within" in row or "Keep an eye" in row for row in texts(review))
    waiting = drawn_rows(ALL["needs_you"], height=12, view=view)
    assert any("Approval wait" in row for row in texts(waiting))
    assert len(event_targets(waiting)) >= 5


def test_segments_show_each_actual_item_and_the_bar_opens_its_checklist():
    plan = (
        PlanItem("Read source files", "done"),
        PlanItem("Run checks", "in_progress"),
        PlanItem("Update documentation", "pending"),
        PlanItem("Prepare changelog", "done"),
    )
    activity = replace(ALL["mid_work"], plan=plan, plan_done=2)
    overview = drawn_rows(activity)
    y = next(i for i, line in enumerate(texts(overview)) if "2 of 4 done" in line)
    segments = texts(overview)[y].split("Plan")[1].split("2 of 4")[0].split()
    assert [s[0] for s in segments] == ["━", "•", "─", "━"]
    assert overview.targets.at(5, y).action == (
        "press",
        "overview:plan",
        ("page", "track", "row:plan"),
    )
    frame = drawn_rows(activity, view=View(page="track", browsing=True, opened="row:plan"))
    for item, mark, status in zip(plan, "✓•○✓", ("done", "in progress", "pending", "done")):
        row = next(line for line in texts(frame) if item.text in line)
        assert mark in row and row.rstrip().endswith(status)


def test_details_keep_nested_path_lifecycle_times_and_saved_evidence_together():
    path = "packages/frontend/components/navigation/index.tsx"
    phases = (
        TimelinePhase("Queued", 450, 2),
        TimelinePhase("Started", 475, 3),
        TimelinePhase("Finished", 490, 4),
    )
    step = TimelineStep(
        "read-a", 450, "read", "Read " + path, 4, ("a",), phases=phases, result_seq=4
    )
    view = View(browsing=True, follow=False, opened="event:read-a", chosen="event:read-a")
    frame = drawn_rows(replace(ALL["mid_work"], timeline=(step,)), height=20, view=view)
    rows = texts(frame)
    assert any("Read …/navigation/index.tsx" in row for row in rows)
    assert path in "".join(row.partition("│")[2].strip() for row in rows if "│" in row)
    times = [(i, line.strip()) for i, line in enumerate(rows) if "0:00." in line]
    assert [line.split("│")[-1].split() for _, line in times] == [
        ["0:00.450", "Queued"],
        ["0:00.475", "Started"],
        ["0:00.490", "Finished"],
    ]
    target = next(t for t in frame.targets if t.action[1:2] == ("event:read-a/chat",))
    assert target.action[-1] == ("jump", ("a",), 4) and target.row > times[-1][0]


@pytest.mark.parametrize("width", [26, 34, 42, 54])
def test_helper_phase_numbers_stay_with_their_labels_and_receipts_at_each_width(width):
    phases = (
        TimelinePhase("Queued", 154, 4),
        TimelinePhase("Preparing model request 1", 157, 9),
        TimelinePhase("Preparing model request 12", 3704, 9),
        TimelinePhase("Subagent returned · 12 requests", 3855, 9),
        TimelinePhase("Finished", 3855, 10),
    )
    parent = TimelineStep("helper", 157, "run", "Ran subagent", 10, phases=phases, result_seq=10)
    key = "event:helper"
    view = View(browsing=True, follow=False, chosen=key, opened=key)
    frame = drawn_rows(replace(ALL["done"], timeline=(parent,)), view=view, width=width)
    rows = texts(frame)
    previous = -1
    for phase, stamp in zip(
        phases, ("0:00.154", "0:00.157", "0:03.704", "0:03.855", "0:03.855"), strict=True
    ):
        prefix = f"{key}/phase:{phase.label}:"
        entries = [t for t in event_targets(frame) if t.action[1].startswith(prefix)]
        assert entries[0].row > previous
        previous = entries[-1].row
        lines = [rows[t.row].partition("│")[2].strip() for t in entries]
        assert " ".join(" ".join(lines).split()) == f"{stamp} {phase.label}"
        assert not any(line.isdecimal() or line in ("request", "requests") for line in lines)
        if phase.label.startswith("Preparing"):
            assert any("request " + phase.label.split()[-1] in line for line in lines)
            if width == 42 and phase.label.endswith(" 1"):
                assert len(lines) == 1
        if phase.label.startswith("Subagent returned"):
            assert any("12 requests" in line for line in lines)
            assert any("Subagent returned" in line for line in lines)
        if width == 54:
            assert len(lines) == 1
    target = next(t for t in frame.targets if t.action[1:2] == (key + "/chat",))
    assert target.row > previous and target.action[-1] == ("jump", (), 10)


def test_one_recorded_phase_uses_its_own_time_even_after_the_task_clock_stopped():
    step = TimelineStep(
        "interrupted",
        5_000,
        "think",
        "Task interrupted",
        9,
        phases=(TimelinePhase("Interruption found on resume", 3_605_120, 9),),
    )
    activity = replace(ALL["done"], timeline=(step,))
    view = View(browsing=True, follow=False, opened="event:interrupted", chosen="event:interrupted")
    rows = texts(drawn_rows(activity, view=view))
    assert any("0:05" in row and "Task interrupted" in row for row in rows)
    details = " ".join(row.partition("│")[2].strip() for row in rows if "│" in row)
    assert "1:00:05.120  Interruption found on resume" in details


def test_review_stays_on_the_same_phase_when_earlier_detail_arrives_or_the_label_wraps():
    phase = TimelinePhase("Started", 475, 3)
    step = TimelineStep("read-a", 475, "read", "Read a.py", 3, phases=(phase,), running=True)
    view = View(browsing=True, follow=False, opened="event:read-a", chosen="event:read-a")

    def frame_for(event, width):
        return drawn_rows(replace(ALL["mid_work"], timeline=(event,)), width=width, view=view)

    def started_key(frame):
        y = next(
            i for i, line in enumerate(texts(frame)) if "0:00.475" in line and "Started" in line
        )
        return next(t.action[1] for t in event_targets(frame) if t.row == y)

    view.chosen = started_key(frame_for(step, 42))
    enriched = replace(
        step,
        text="Read packages/frontend/navigation/controls.py",
        phases=(TimelinePhase("Queued", 450, 2), phase, TimelinePhase("Finished", 500, 4)),
        running=False,
        result_seq=4,
    )
    for width in (42, 30):
        assert started_key(frame_for(enriched, width)) == view.chosen


def test_a_subagent_step_exposes_its_chat_link_when_its_own_result_is_ready():
    step = TimelineStep(
        "child",
        0,
        "read",
        "Subagent · Reading example.py",
        None,
        ("reader",),
        running=True,
        parent_call_id="parent",
    )
    view = View(browsing=True, follow=False, opened="event:child", chosen="event:child")

    def links(event):
        activity = replace(ALL["mid_work"], timeline=(event,))
        return [
            t.action
            for t in event_targets(drawn_rows(activity, view=view))
            if t.action[1].endswith("/chat")
        ]

    assert links(step) == []
    completed = replace(step, text="Subagent · Read example.py", running=False, result_seq=17)
    assert links(completed) == [("press", "event:child/chat", ("jump", ("reader",), 17))]


def test_short_child_search_caption_keeps_the_action_and_filename_and_one_running_state():
    r = Recorder()
    r.ask(0, "Use a helper")
    r.add(
        1,
        {
            "type": "helper_tool_progress",
            "parent_call_id": "parent",
            "call_id": "query",
            "phase": "started",
            "tool": "grep",
            "at_ms": at(1),
            "path": "notes/test.txt",
        },
    )
    model = ActivityModel()
    for event in r.events:
        model.feed(event)
    activity = model.snapshot(at(2))
    child = next(s for s in activity.timeline if s.parent_call_id)
    key = "event:" + child.key
    view = View(browsing=True, follow=False, chosen=key, opened=key)
    frame = drawn_rows(activity, width=42, view=view)
    y = next(t.row for t in event_targets(frame) if t.action[1] == key)
    assert "Searching files" in texts(frame)[y] and "test.txt" in texts(frame)[y]
    details = [r.partition("│")[2].strip() for r in texts(frame) if "│" in r]
    assert any("Started" in row for row in details) and "running" not in details
    assert "Subagent · notes/test.txt" in details
    assert all("Searching files" not in row for row in details)
    # Even when the overview cannot fit the verb, the open step keeps its whole action.
    for width in (12, 15, 19):
        narrow = texts(drawn_rows(activity, width=width, height=32, view=view))
        complete = "".join(line.partition("│")[2].strip() for line in narrow if "│" in line)
        assert "Searchingfiles" in complete.replace(" ", "")
        assert "notes/test.txt" in complete and "0:01.000" in complete


def test_a_rejected_file_keeps_its_name_and_reason_beside_an_hour_long_timestamp():
    record = Recorder()
    record.ask(0, "Read the inputs")
    record.model(6840, [("r19", "read", {"path": "inputs/stage-19.txt"})])
    record.add(
        6840.015,
        {"type": "tool_call_rejected", "call_id": "r19", "error": {"code": "path_not_found"}},
    )
    model = ActivityModel()
    for event in record.events:
        model.feed(event)
    activity = model.snapshot(at(7200))
    step = next(row for row in activity.timeline if "r19" in row.step_ids)
    key = "event:" + step.key
    view = View(browsing=True, follow=False, search_query="read failure", chosen=key, opened=key)
    drawn = drawn_rows(activity, width=42, view=view)
    rows = texts(drawn)
    header = next(rows[t.row] for t in event_targets(drawn) if t.action[1] == key)
    assert "1:54:00" in header and "Read stage-19.txt" in header and "missing" in header
    inspector = "\n".join(line for line in rows if "│" in line)
    assert "inputs/stage-19.txt" in inspector and inspector.count("path not found") == 1
    assert "Rejected" in inspector and "Started" not in inspector
    assert not any("Show in chat" in row for row in rows)


def test_narrow_checklist_keeps_full_wide_character_item():
    item = PlanItem("确认源文件后运行测试", "in_progress")
    activity = replace(ALL["mid_work"], plan=(item,), plan_done=0)
    view = View(page="track", browsing=True, chosen="row:plan", opened="row:plan")
    frame = drawn_rows(activity, width=12, height=40, view=view)
    rows = texts(frame)
    parts = [
        rows[t.row].strip(" •│")
        for t in frame.targets
        if t.action[0] == "press" and t.action[1].startswith("row:plan/1:")
    ]
    assert "".join(parts) == item.text


@pytest.mark.parametrize("width", [17, 24, 30, 42])
@pytest.mark.parametrize("height", [8, 14, 28])
def test_empty_search_at_different_sizes_keeps_visible_input_and_real_click_targets(width, height):
    activity = ALL["done"]
    query = "故障 résumé " * 3 + "absent"
    for cursor in (0, len(query) // 2, len(query)):
        view = View(
            browsing=True,
            follow=False,
            search_query=query,
            search_editing=True,
            search_cursor=cursor,
            review_at=0,
        )
        frame = drawn_rows(activity, width=width, height=height, view=view)
        assert all(get_cwidth(row) == width for row in texts(frame))
        assert frame.cursor is not None
        x, y = frame.cursor
        assert 2 <= x < width - 2 and "Find" in texts(frame)[y]
        assert not event_targets(frame)
        for target in frame.targets:
            assert 2 <= target.start < target.end <= width - 2
        if width == 42:
            assert any("No matching steps" in line for line in texts(frame))
            assert any("0 matches" in line for line in texts(frame))


def test_archived_search_takes_counts_times_and_evidence_from_that_task_only():
    old = TimelineStep(
        "old",
        3_602_000,
        "run",
        "Ran test",
        7,
        ("old-call",),
        right="exit 1",
        mark="failed",
        result_seq=7,
    )
    saved = TaskRow("Previous run", 3_603_000, 0, 1, 0, "failed", 1, timeline=(old,))
    activity = replace(ALL["mid_work"], earlier=(saved,))
    frame = drawn_rows(
        activity,
        height=16,
        view=View(
            page="session",
            past=0,
            browsing=True,
            search_query="exit 1",
            review_at=0,
            follow=False,
            chosen="event:old",
        ),
    )
    rows = texts(frame)
    assert any("1:00:03" in row and "All tasks" in row for row in rows)
    assert any("1:00:02" in row and "Ran test" in row for row in rows)
    assert any("1 match" in row for row in rows)
    assert all("new ↓" not in row and "End latest" not in row and "Live" not in row for row in rows)
    assert [t.action[1] for t in event_targets(frame)] == ["event:old"]


@pytest.mark.parametrize("width", [10, 13, 16, 18, 22, 28, 42])
def test_jump_to_latest_hit_area_stays_over_the_label_as_the_heading_shrinks(width):
    activity = ALL["keep_an_eye"]
    view = View(browsing=True, follow=False, review_at=0)
    frame = drawn_rows(activity, height=10, width=width, view=view)
    target = next(t for t in frame.targets if t.action == ("edge", "last"))
    label = texts(frame)[target.row][target.start : target.end]
    assert "new" in label or label.startswith("↓")
    assert frame.targets.at(target.start, target.row).key == "End"
    assert all(2 <= t.start < t.end <= width - 2 for t in frame.targets)


@pytest.mark.parametrize("height", [1, 2, 3, 4])
def test_a_short_split_keeps_the_find_field_and_caret_while_typing(height):
    view = View(browsing=True, search_editing=True, search_query="read", search_cursor=4)
    frame = drawn_rows(ALL["mid_work"], height=height, view=view)
    assert frame.cursor is not None
    x, y = frame.cursor
    assert texts(frame)[y][:x].strip() == "Find  read"


@pytest.mark.parametrize(
    ("label", "width", "shown"),
    [
        ("Command started · npm run build", 54, "Command started · npm run build"),
        ("Command started · npm run build", 41, "Started · npm run build"),
        ("Command started · npm run build", 34, "m run build"),
        ("Background launch · npm run dev", 54, "Background launch · npm run dev"),
        ("Background launch · npm run dev", 41, "Launch · npm run dev"),
    ],
)
def test_a_command_keeps_its_name_in_view_as_the_panel_narrows(label, width, shown):
    step = TimelineStep("run", 450, "run", label, 4, ("a",), running=True)
    rows = texts(drawn_rows(replace(ALL["mid_work"], timeline=(step,)), width=width))
    assert any(row.rstrip().endswith(shown) for row in rows)
    assert all(get_cwidth(row) == width for row in rows)


def test_find_matches_the_original_tool_and_its_actual_outcome():
    steps = ALL["done"].timeline
    for query in ("command failure", "shell error", "failed pytest"):
        assert [(e.text, e.right) for e in matched_steps(steps, query)] == [
            ("Ran pytest", "exit 1")
        ]
    for query in ("file write docs/parser.md", "writes succeeded parser.md"):
        results = [e for e in matched_steps(steps, query) if e.result_seq is not None]
        assert [e.text for e in results] == ["Wrote docs/parser.md"]
    assert all(
        e.mark not in {"failed", "stopped", "refused"} for e in matched_steps(steps, "success")
    )
    assert [e.text for e in matched_steps(steps, "command success")] == ["Ran pytest"]
