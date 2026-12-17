"""Cross-frontend contracts and live terminal navigation, using only local fixtures."""

import asyncio
from dataclasses import replace
from types import SimpleNamespace

import pytest
from prompt_toolkit.keys import Keys
from prompt_toolkit.utils import get_cwidth
from test_terminal_panel import ALL, panel_for, press, texts

from gearfifth.activity import TaskRow
from gearfifth.activity_timeline import TimelineStep
from gearfifth.app.view_model import ViewModel
from gearfifth.app.webstate import work_data
from gearfifth.panel_controls import PanelControls
from gearfifth.terminal_pixels import GLYPHS, tab_strip
from gearfifth.work_panel import WORK_TABS, WORK_VIEWS, activity_steps


def test_labels_are_first_and_underlines_hit_the_same_tabs():
    assert WORK_VIEWS == ("activity", "changes")
    tabs = work_data(ViewModel())["tabs"]
    assert [key for key, _ in tabs] == list(WORK_VIEWS)
    for w in range(12, 97):
        for pixels in (False, True):
            for active in WORK_VIEWS:
                rows, targets = tab_strip(w, 28, active, pixels)
                assert [key for _, _, key in targets] == list(WORK_VIEWS)
                labels, *rules = ["".join(part for _, part in row) for row in rows]
                assert not set(labels).intersection("▀▄█")
                assert len(labels) == w
                assert len(rules) == int(pixels and w >= 21)
                assert [x for start, end, _ in targets for x in range(start, end)] == list(range(w))
                for start, end, key in targets:
                    label = labels[start:end].strip()
                    if w >= 21:
                        assert label == WORK_TABS[key]
                    if rules:
                        assert len(rules[0]) == w
                        line = rules[0][start:end]
                        mark = "━" if active == key else "─"
                        assert set(line.strip()) == {mark}
                        center = 2 * line.index(mark) + len(line.strip())
                        assert abs(center - 2 * labels[start:end].index(label) - len(label)) <= 1
    assert len(tab_strip(42, 20, "activity", True)[0]) == 1


class Runtime:
    tools = SimpleNamespace(jobs=SimpleNamespace(list=lambda unreadable: []))

    def task_running(self):
        return False

    async def inspect_async(self, page):
        if page == "plan":
            return {"data": {"steps": [{"status": "done", "text": "Verify α", "owner": "Kai"}]}}
        return {
            "data": {
                "files": [
                    {
                        "path": "main.py",
                        "diff": "--- a/main.py\n+++ b/main.py\n@@ -1 +1 @@\n-broken\n+fixed",
                    }
                ]
            }
        }

    async def git_changes(self, path=None):
        return {
            "repository": True,
            "branch": "main",
            "files": [
                {
                    "area": "staged",
                    "path": "demo.py",
                    "omitted": not path,
                    "diff": "+working" if path else "",
                }
            ],
        }


def make(runtime):
    controls = PanelControls(runtime, SimpleNamespace())
    panel, *_ = panel_for(ALL["mid_work"], controls=controls)
    panel.enter()
    panel.drawn(42, 40)
    return panel


async def test_pixel_panel_spacing_meter_and_navigation():
    panel = make(Runtime())
    panel.view.work.pixels = True
    panel.view.follow = True
    panel.view.browsing = False
    drawn = panel.drawn(42, 29)
    rows = texts(drawn)
    assert rows[0].split() == ["Activity", "Changes"]
    assert not rows[2].strip()
    for heading in ("Plan", "Find", "▾ 1", "Steps", "Scroll"):
        index = next(i for i, line in enumerate(rows) if line.strip().startswith(heading))
        assert not rows[index - 1].strip()
    index = next(i for i, line in enumerate(rows) if "2 of 3 done" in line)
    assert rows[index].split()[1:4] == ["▀" * 5] * 3
    blocks = [(style, len(value)) for style, value in drawn.rows[index] if "▀" in value]
    assert blocks[:2] == [("class:panel-accent", 5)] * 2
    assert blocks[-1][0] == "class:panel-rule"
    assert all(row.startswith("  ├ 0:") for row in rows if " · Read " in row)
    for y in (0, 1):
        for name, key in WORK_TABS.items():
            x = rows[0].index(key)
            target = next(t for t in drawn.targets if t.row == y and t.start <= x < t.end)
            assert target.action == ("page", name)
    panel.view.work.pixels = False
    assert not any(set(GLYPHS) & set(line) for line in texts(panel.drawn(42, 30)))


async def test_only_main_activity_tabs_have_number_shortcuts():
    panel = make(Runtime())
    assert "5 Plan" not in "".join(texts(panel.drawn(42, 40)))
    for page in (None, "plan"):
        if page:
            panel.open_page(page)
            await panel.view.work.pending
        bound = {
            key
            for key in "0123456789"
            for binding in panel.keys.bindings
            if binding.keys == (key,) and binding.filter()
        }
        assert bound == {"1", "2", "3"}


async def test_real_tabs_open_details_and_restore_activity():
    panel = make(Runtime())
    work = panel.view.work
    plan = next(
        t for t in panel.drawn(42, 40).targets if t.action[:2] == ("press", "overview:plan")
    )
    panel.click(plan.action)
    await work.pending
    assert panel.view.page == "plan" and panel.view.tab == "activity"
    press(panel, "enter")
    text = "".join(texts(panel.drawn(42, 40)))
    assert "Kai" in text and text.count("Verify α") == 1
    header = next(
        hit
        for hit in panel.drawn(42, 40).targets
        if hit.action == ("page", "activity") and hit.key == "Esc"
    )
    panel.click(header.action)
    assert panel.view.page is None
    press(panel, Keys.Right)
    assert panel.view.page == "changes"
    await work.pending
    press(panel, "enter")
    text = "".join(texts(panel.drawn(42, 40)))
    assert "+fixed" in text and "Staged" in text and "demo.py" in text
    assert text.count("main.py") == 1  # The list supplies the path for the expanded patch.
    panel.click(("press", "file:git:staged:demo.py", ("work", "fold", "file:git:staged:demo.py")))
    await work.pending
    assert "+working" in "".join(texts(panel.drawn(42, 40)))
    press(panel, Keys.Right)
    assert panel.view.page is None
    press(panel, "j")
    await work.pending
    assert not work.data.failed and panel.view.tab == "activity" and panel.view.page == "jobs"
    press(panel, "escape")
    assert panel.view.page is None and panel.on_timeline()


@pytest.mark.parametrize("present", [True, False])
async def test_step_opens_only_its_session_file_and_keeps_activity_position(present):
    path = "src/parser/names.py"
    runtime = Runtime()

    async def inspect(page):
        files = [{"path": "other/names.py", "diff": "+wrong"}]
        if present:
            files.append({"path": path, "diff": "+correct"})
        return {"data": {"files": files}}

    runtime.inspect_async = inspect
    panel = make(runtime)
    panel.open_page("changes")
    await panel.view.work.pending
    press(panel, "/", "o", "t", "h", "e", "r", "enter", "enter", Keys.Left)
    key = "event:task:2:call:e1"
    panel.click(("press", key, ("open", key)))
    drawn = panel.drawn(42, 40)
    assert "View in Changes" in "".join(texts(drawn))
    link = next(hit for hit in drawn.targets if hit.action[-1] == ("step-change", path))
    panel.click(link.action)
    await panel.view.work.pending
    lines = "".join(texts(panel.drawn(42, 40)))
    assert panel.view.page == "changes" and not panel.view.search_query
    assert "+wrong" not in lines
    if present:
        assert panel.view.opened == panel.view.chosen == "file:" + path
        assert "+correct" in lines
    else:
        assert panel.view.opened is None and "No unique session change" in lines
    press(panel, Keys.Left)
    assert panel.view.opened == key and panel.view.chosen == link.action[1]


async def test_checkpoints_open_within_activity_and_return_to_steps():
    panel = make(Runtime())
    calls = []
    panel.controls.timeline_graph = lambda: calls.append("read")
    links = panel.drawn(42, 40).targets
    entry = next(hit for hit in links if hit.action[:2] == ("press", "index:timelines"))
    assert not calls
    panel.click(entry.action)
    assert panel.view.tab == "activity" and panel.view.page == "timelines"
    assert calls == ["read"]
    panel.click(("page", "activity"))
    assert panel.view.page is None and panel.on_timeline()


async def test_return_from_changes_keeps_an_unsaved_rule_and_its_edit_cursor():
    panel = make(Runtime())
    press(panel, "3", "down", "enter", "down", "enter", *"notes.txt", Keys.Left)
    assert panel.view.search_cursor == 8
    panel.open_page("rules")
    assert panel.view.rule_draft.editing == "target"
    panel.open_page("changes")
    await panel.view.work.pending
    press(panel, Keys.Left)
    assert panel.view.search_query == "notes.txt" and panel.view.search_cursor == 8
    press(panel, "enter", Keys.Right)
    assert panel.view.page == "changes"
    if panel.view.work.pending:
        await panel.view.work.pending
    press(panel, Keys.Left)
    assert panel.view.rule_draft.target == "notes.txt"
    press(panel, "escape")
    assert panel.view.rule_draft is None


@pytest.mark.parametrize("page", ["rules", "track", "timelines", "plan", "jobs"])
async def test_changes_round_trip_preserves_activity_and_the_open_diff(page):
    from test_panel_timeline_graph import Controls, source

    panel = make(Runtime())
    panel.controls.timeline_graph = Controls(source()).timeline_graph
    panel.open_page(page)
    if panel.view.work.pending:
        await panel.view.work.pending
        panel.drawn(42, 40)
    if page == "track":
        press(panel, "enter", "down")
    elif page == "timelines":
        press(panel, "up")
        assert panel.view.chosen != panel.view.graph.initial()
    elif page == "rules":
        press(panel, "down", "w")
    position, width = panel.view.position(), panel.panel_columns()
    press(panel, Keys.Right)
    assert panel.view.page == "changes"
    await panel.view.work.pending
    press(panel, "/", "m", "a", "i", "n", "enter", "enter", "n")
    assert panel.chosen().kind == "hunk"
    diff = panel.view.position()
    press(panel, Keys.Left)
    if panel.view.work.pending:
        await panel.view.work.pending
    assert panel.view.page == page and panel.view.position() == position
    assert panel.panel_columns() == width and not panel.view.search_query
    panel.click(("page", "changes"))
    await panel.view.work.pending
    assert panel.view.position() == diff and panel.view.search_query == "main"
    panel.click(("page", "activity"))
    if panel.view.work.pending:
        await panel.view.work.pending
    assert panel.view.page == page and panel.view.position() == position


async def test_every_user_instruction_has_its_own_number_and_steps():
    from activity_fixtures import Recorder, at

    from gearfifth.activity import ActivityModel

    record = Recorder()
    titles = ["Build", "Test", "Review", "Finish", "Fix dates", "Combine filters"]
    for i, title in enumerate(titles):
        if i in (0, 4):
            record.ask(i * 4, title)
            task = record.seq
        else:
            record.add(i * 4, {"type": "user_steering", "by": "user", "text": title, "task": task})
            record.add(i * 4, {"type": "steering_applied", "messages": [record.seq]})
        record.read(i * 4 + 1, i * 4 + 2, f"r{i}", f"file_{i}.py")
        if i in (3, 5):
            record.ended(i * 4 + 3)
    model = ActivityModel()
    for event in record.events:
        model.feed(event)
    panel = make(Runtime())
    panel.model.activity = model.snapshot_for_terminal(at(25))
    panel.snapshot(refresh=True)
    assert len(panel.snapshot().earlier) == 1
    assert "▾ 6  Combine filters" in "".join(texts(panel.drawn(42, 36)))
    for i, title in enumerate(titles):
        press(panel, "T")
        labels = "".join(texts(panel.drawn(42, 36)))
        assert all(f"▸ {n}  {label}" in labels for n, label in enumerate(titles, 1))
        press(panel, "home", *(["down"] * i), "enter")
        lines = "".join(texts(panel.drawn(42, 36)))
        assert f"▾ {i + 1}  {title}" in lines
        assert lines.index("Find   Summary") < lines.index("1  Build")
        assert lines.count("Find   Summary") == 1
        assert f"Read file_{i}.py" in lines and lines.count("Read file_") == 1
        assert "You sent guidance" not in lines
    press(panel, "T", "home", "down", "down", "enter", Keys.Right)
    await panel.view.work.pending
    press(panel, Keys.Left)
    assert "▾ 3  Review" in "".join(texts(panel.drawn(42, 36)))


@pytest.mark.parametrize("empty", [False, True])
async def test_steps_toolbar_without_an_expanded_prompt(empty):
    panel = make(Runtime())
    if empty:
        panel.model.activity = ALL["idle"]
        panel.snapshot(refresh=True)
    else:
        press(panel, "T")

    def toolbar(label):
        frame = panel.drawn(42, 21)
        lines = "".join(texts(frame))
        assert lines.count("Find   " + label + " ↓") == 1
        assert lines.index("Find") < lines.index("No steps yet" if empty else "▸ 1")
        return frame

    frame = toolbar("Summary")
    panel.click(next(t.action for t in frame.targets if t.action == ("page", "step_menu")))
    press(panel, "escape")
    frame = toolbar("Summary")
    panel.click(next(t.action for t in frame.targets if t.action == ("page", "step_menu")))
    press(panel, "down", "enter")
    frame = toolbar("Everything")
    panel.click(next(t.action for t in frame.targets if t.action == ("search",)))
    assert panel.view.search_editing and panel.on_timeline()


async def test_long_session_can_open_first_prompt_and_return_from_changes():
    panel = make(Runtime())
    snapshot = panel.snapshot()
    earlier = tuple(
        TaskRow(f"Review {i}", 1000, 0, 0, 0, "done", 1, timeline=snapshot.timeline[:1])
        for i in range(60)
    )
    panel.model.activity = replace(snapshot, earlier=earlier)
    panel.snapshot(refresh=True)
    labels = texts(panel.drawn(42, 24))
    assert "".join(labels).index("Find   Summary") < "".join(labels).index("All 61 prompts")
    assert any("▾ 61 " in row for row in labels)
    assert all(row.endswith("  ") for row in labels if row.startswith(("  ├", "  └")))
    press(panel, "T", "home")
    folded = panel.drawn(42, 24)
    labels = "".join(texts(folded))
    assert labels.index("Find   Summary ↓") < labels.index("Review 0")
    panel.click(next(t.action for t in folded.targets if t.action == ("search",)))
    assert panel.view.search_editing and panel.archived() and panel.view.past == 0
    press(panel, "escape", "T", "home", "enter")
    assert panel.archived() and panel.view.past == 0
    assert "▾ 1  Review 0" in "".join(texts(panel.drawn(42, 24)))
    press(panel, Keys.Right)
    await panel.view.work.pending
    press(panel, Keys.Left)
    assert panel.archived() and panel.view.past == 0
    press(panel, "T", "end", "up", "enter")
    assert panel.on_timeline() and not panel.archived()


async def test_changes_keeps_a_scrolled_steps_search_and_its_escape_position():
    from test_terminal_timeline_browse import timeline

    panel = make(Runtime())
    panel.model.activity = replace(panel.snapshot(), timeline=timeline(100))
    panel.snapshot(refresh=True)
    press(panel, "up", "up")
    start = panel.view.position()
    press(panel, "/", "f", "i", "l", "e", "enter", Keys.PageDown, Keys.PageDown, "enter")
    expected = panel.view.position()
    assert expected[2] > 0 and expected[1]
    press(panel, Keys.Right)
    await panel.view.work.pending
    press(panel, "/", "m", "enter", Keys.Left)
    assert panel.view.position() == expected and panel.view.search_query == "file"
    press(panel, "escape", "escape")
    assert panel.view.position() == start and not panel.view.search_query


async def test_number_one_from_changes_always_opens_steps_and_session_switch_resets_tabs():
    panel = make(Runtime())
    panel.restore_session("first", [])
    panel.controls = PanelControls(Runtime(), SimpleNamespace())
    press(panel, "3", Keys.Right)
    await panel.view.work.pending
    press(panel, "1")
    assert panel.on_timeline()
    press(panel, "3", Keys.Right)
    await panel.view.work.pending
    panel.restore_session("next", [])
    panel.controls = PanelControls(Runtime(), SimpleNamespace())
    panel.enter()
    press(panel, Keys.Left)
    await panel.view.work.pending
    press(panel, Keys.Right)
    assert panel.on_timeline()


async def test_old_read_never_replaces_current_page():
    runtime = Runtime()
    waiting = asyncio.Event()

    async def inspect(page):
        await waiting.wait()
        return {"data": {"steps": [{"text": "old"}]}}

    runtime.inspect_async = inspect
    panel = make(runtime)
    panel.open_page("plan")
    read = panel.view.work.pending
    await asyncio.sleep(0)
    panel.open_page("activity")
    waiting.set()
    await read
    assert panel.view.page is None and not panel.view.work.data.plan


async def test_changes_search_and_hunk_navigation_stay_in_changes():
    panel = make(Runtime())
    panel.open_page("changes")
    await panel.view.work.pending
    press(panel, "enter", "n")
    assert panel.chosen().kind == "hunk"
    press(panel, "j")
    await panel.view.work.pending
    assert panel.view.opened == "file:git:staged:demo.py"
    press(panel, "/", "m", "a", "i", "n", "enter")
    shown = "".join(texts(panel.drawn(42, 40)))
    assert "main.py" in shown and "demo.py" not in shown
    press(panel, "escape")
    assert panel.view.page == "changes" and "demo.py" in "".join(texts(panel.drawn(42, 40)))


async def test_jobs_output_and_stop_require_an_explicit_confirmation():
    job = dict(id="a", state="running", active=True, command="check", log_id="log")
    stopped = []

    def stop(identifier):
        stopped.append(identifier)
        job.update(state="exited", active=False, exit_code=0)

    def read(identifier, stream, offset, *, redact):
        assert redact and identifier == "a"
        return dict(
            id="log", stream=stream, text=stream + "    text", stored_bytes=14, observed_bytes=14
        )

    runtime = Runtime()
    runtime.tools = SimpleNamespace(
        jobs=SimpleNamespace(
            list=lambda unreadable: [job],
            get=lambda identifier: job,
            stop=stop,
            read_output=read,
        )
    )
    panel = make(runtime)
    work = panel.view.work
    panel.open_page("jobs")
    await work.pending
    press(panel, "enter")
    await work.pending
    text = "".join(texts(panel.drawn(42, 40)))
    assert "stdout    text" in text and text.count("check") == 1

    def choose(key):
        target = next(c for c in panel.drawn(42, 40).choices if c.key == key)
        panel.click(("press", target.key, target.action))

    choose("stderra")
    await work.pending
    assert "stderr    text" in "".join(texts(panel.drawn(42, 40)))
    choose("stop:a")
    press(panel, "enter")
    assert not stopped and not work.confirm
    choose("stop:a")
    choose("confirm:a")
    await work.pending
    assert stopped == ["a"] and "Finished" in "".join(texts(panel.drawn(42, 40)))


async def test_pause_belongs_to_the_task_that_displayed_it():
    from gearfifth.panel_controls import Result

    panel = make(Runtime())
    panel._session_id, panel.task_seq = "current", 10
    controls = panel.controls
    calls = []
    controls.can_control_task = lambda *args: True
    controls.hold_requested = lambda *args: bool(calls)
    controls.control_step = lambda *args: calls.append(args) or Result(True, "")
    drawn = panel.drawn(42, 38)
    pause = next(t.action for t in drawn.targets if t.action[0] == "pause-task")
    panel.click(pause)
    assert calls == [("hold", 10, "current")]
    panel.task_seq = 20
    panel.click(pause)
    assert len(calls) == 1


async def test_work_views_keep_text_and_click_targets_inside_the_panel_on_resize():
    panel = make(Runtime())
    for page in ("activity", "plan", "changes", "jobs"):
        panel.open_page(page)
        if panel.view.work.pending:
            await panel.view.work.pending
        for width in (20, 28, 32, 35, 36, 37, 39, 40, 41, 42, 48, 63, 81):
            for height in (7, 10, 12, 15, 17, 18, 19, 21, 24, 30, 40):
                drawn = panel.drawn(width, height)
                assert len(drawn.rows) == height
                assert all(
                    get_cwidth("".join(text for _, text in row)) == width for row in drawn.rows
                )
                if height < 18 or width < 36:
                    assert not set(texts(drawn)[0]).intersection(GLYPHS.strip())
                for hit in drawn.targets:
                    assert 0 <= hit.row < height and 0 <= hit.start < hit.end <= width


async def test_steps_leave_progress_and_live_time_to_the_header():
    panel = make(Runtime())
    rows = texts(panel.drawn(42, 40))
    assert any("2 of 3 done" in row for row in rows)
    assert not any("Updated plan" in row for row in rows)
    assert any("5s · usually" in row for row in rows)
    assert "5s" not in next(row for row in rows if "Command started" in row)
    press(panel, "e")
    assert "Updated plan" in "".join(texts(panel.drawn(42, 40)))
    press(panel, "e", "/", "p", "l", "a", "n", "enter")
    assert "Updated plan" in "".join(texts(panel.drawn(42, 40)))


async def test_chapters_can_reveal_one_hidden_event_without_switching_to_everything():
    panel = make(Runtime())
    activity = panel.snapshot()
    checkpoint = TimelineStep("task:2:event:51", 34_000, "edit", "Saved checkpoint", 51)
    timeline = (*activity.timeline, checkpoint)
    panel.model.activity = replace(activity, timeline=timeline)
    panel.snapshot(refresh=True)
    panel.open_page("track")
    panel.jump_track((), checkpoint.at_ms, activity.task_started_ms, checkpoint.key)
    assert panel.view.page is None
    assert panel.view.opened == "event:" + checkpoint.key
    assert not panel.view.everything
    assert panel.view.timeline_listing(timeline).steps == (*activity_steps(timeline), checkpoint)
    press(panel, "escape")
    assert panel.view.timeline_listing(timeline).steps == activity_steps(timeline)


def test_successful_linked_hooks_fold_without_hiding_failures_or_ambiguous_links():
    call = next(s for s in ALL["mid_work"].timeline if s.key.endswith(":call:e1"))
    hook = TimelineStep("task:2:hook:verify", 30_000, "run", "Ran hook verify", 50, call.step_ids)
    assert activity_steps((call, hook)) == (call,)
    for separate in (
        replace(hook, mark="failed"),
        replace(hook, running=True),
        replace(hook, step_ids=()),
    ):
        assert activity_steps((call, separate)) == (call, separate)
    second = replace(call, key="task:2:call:retry")
    assert activity_steps((call, hook, second)) == (call, hook, second)


async def test_plan_details_restore_clipped_text():
    panel = make(Runtime())
    panel.open_page("plan")
    await panel.view.work.pending
    panel.view.work.data.plan[0]["text"] = (
        "Check that a long plan description keeps its final words"
    )
    press(panel, "enter")
    assert "final words" in "".join(texts(panel.drawn(42, 40)))


def test_only_unambiguous_one_time_approvals_fold_into_a_visible_action():
    log = ALL["mid_work"].timeline
    receipt = next(s for s in log if s.key.endswith(":approval:approval-e1"))
    call = next(s for s in log if s.key.endswith(":call:e1"))
    assert activity_steps((receipt, call)) == (call,)
    assert activity_steps((receipt,)) == (receipt,)
    for separate in (
        replace(receipt, running=True, right="waiting"),
        replace(receipt, right="approved for session"),
        replace(receipt, right="declined"),
        replace(receipt, phases=()),
        replace(receipt, key="task:3:approval:other"),
    ):
        assert activity_steps((separate, call)) == (separate, call)
    retry = replace(call, key="task:2:call:retry")
    failed = replace(call, mark="failed")
    assert activity_steps((receipt, failed, retry)) == (receipt, failed, retry)


async def test_approved_action_keeps_times_and_searchable_receipt():
    panel = make(Runtime())

    def visible():
        return "\n".join(texts(panel.drawn(42, 40)))

    assert "approved" not in visible()
    key = "event:task:2:call:e1"
    panel.click(("press", key, ("open", key)))
    details = visible()
    assert (
        details.index("Approval requested") < details.index("Approved") < details.index("Started")
    )
    assert details.count("Waited 1s for your answer") == 1
    press(panel, "enter", "e")
    assert "approved" in visible()
    press(panel, "e", "/", *"approved", "enter")
    assert "approved" in visible()


async def test_open_git_diff_remains_current_across_changes_refresh():
    runtime = Runtime()
    panel = make(runtime)
    work = panel.view.work
    panel.open_page("changes")
    await work.pending
    work.act("fold", "file:git:staged:demo.py")
    await work.pending
    assert "+working" in "".join(texts(panel.drawn(42, 40)))
    read = runtime.git_changes

    async def update(path=None):
        result = await read(path)
        result["files"][0]["diff"] = "+updated" if path else ""
        return result

    runtime.git_changes = update
    work.request()
    await work.pending
    assert "+updated" in "".join(texts(panel.drawn(42, 40)))


async def test_task_finishing_during_a_read_gets_a_final_refresh():
    runtime = Runtime()
    panel = make(runtime)
    work = panel.view.work
    started, release = asyncio.Event(), asyncio.Event()
    calls = []

    async def read(page):
        calls.append(page)
        step = "Old" if len(calls) == 1 else "Final"
        started.set()
        await release.wait()
        return {"data": {"steps": [{"text": step, "status": "done"}]}}

    runtime.inspect_async = read
    panel.open_page("plan")
    await started.wait()
    work.task_finished()
    release.set()
    await work.pending
    work.poll()
    if work.pending:
        await work.pending
    assert work.data.plan[0]["text"] == "Final"


async def test_unavailable_job_log_does_not_hide_other_jobs_or_stop_controls():
    from gearfifth.protocol import GearFifthError

    jobs = [
        dict(id="a", command="build", active=True, state="running", log_id="log"),
        dict(id="b", command="tests", active=True, state="running"),
    ]

    def missing(*args, **kwargs):
        raise GearFifthError("io", "Recording unavailable")

    runtime = Runtime()
    runtime.tools = SimpleNamespace(
        jobs=SimpleNamespace(
            list=lambda unreadable: jobs, get=lambda identifier: jobs[0], read_output=missing
        )
    )
    panel = make(runtime)
    work = panel.view.work
    panel.open_page("jobs")
    await work.pending
    work.act("fold", "job:a")
    await work.pending
    drawn = panel.drawn(42, 40)
    assert not work.data.failed
    assert {"job:b", "stop:a"} <= {choice.key for choice in drawn.choices}
    assert "unavailable" in "".join(texts(drawn)).lower()


async def test_job_opened_before_its_log_follows_output_and_clears_obsolete_confirmation():
    job = dict(id="a", command="build", state="starting", active=True)
    reads = []

    def read(identifier, stream, offset, *, redact):
        reads.append((identifier, stream, offset))
        return dict(id="log", stream=stream, text="ready")

    runtime = Runtime()
    runtime.tools = SimpleNamespace(
        jobs=SimpleNamespace(
            list=lambda unreadable: [job], get=lambda identifier: job, read_output=read
        )
    )
    panel = make(runtime)
    work = panel.view.work
    panel.open_page("jobs")
    await work.pending
    work.act("fold", "job:a")
    assert not reads
    job.update(state="running", log_id="log")
    work.request()
    await work.pending
    assert reads == [("a", "stdout", 0)]
    assert "ready" in "".join(texts(panel.drawn(42, 40)))
    work.act("review", "a")
    assert work.confirm == "a"
    job.update(state="exited", active=False, exit_code=0)
    work.request()
    await work.pending
    assert work.confirm is None
    press(panel, "escape")
    assert panel.view.opened is None


async def test_failed_stop_stays_with_its_job_and_failed_poll_keeps_the_listing():
    from gearfifth.protocol import GearFifthError

    jobs = [
        dict(id="a", command="build", active=True, state="running"),
        dict(id="b", command="tests", active=True, state="running"),
    ]
    stops = []

    def stop(identifier):
        stops.append(identifier)
        raise GearFifthError("io", "Supervisor unavailable")

    def failed_poll(unreadable):
        raise OSError("Store unavailable")

    runtime = Runtime()
    runtime.tools = SimpleNamespace(jobs=SimpleNamespace(list=lambda unreadable: jobs, stop=stop))
    panel = make(runtime)
    work = panel.view.work
    panel.open_page("jobs")
    await work.pending
    work.act("fold", "job:a")
    work.act("review", "a")
    work.act("stop", "a")
    await work.pending
    drawn = panel.drawn(42, 40)
    assert {"job:b", "stop:a"} <= {c.key for c in drawn.choices}
    assert "Supervisor unavailable" in "".join(texts(drawn))
    runtime.tools.jobs.list = failed_poll
    work.request()
    await work.pending
    drawn = panel.drawn(42, 40)
    assert "last" in "".join(texts(drawn)).lower()
    assert {"job:b", "refresh"} <= {c.key for c in drawn.choices}
    runtime.tools.jobs.list = lambda unreadable: jobs
    work.request()
    await work.pending
    assert not work.data.message and not work.data.failed
    assert stops == ["a"]


async def test_confirmed_job_stop_survives_a_tab_change_but_never_a_session_change():
    for switch_session in (False, True):
        stopped = []
        job = dict(id="a", state="running", active=True, command="build")
        runtime = Runtime()
        runtime.tools = SimpleNamespace(
            jobs=SimpleNamespace(list=lambda unreadable: [job], stop=stopped.append)
        )
        panel = make(runtime)
        work = panel.view.work
        panel.open_page("jobs")
        await work.pending
        work.act("fold", "job:a")
        work.act("review", "a")
        panel.open_page("activity")
        assert not stopped and work.confirm is None
        panel.open_page("jobs")
        await work.pending
        work.act("fold", "job:a")
        async with work.lock:
            work.act("review", "a")
            work.act("stop", "a")
            request = work.pending
            if switch_session:
                panel.controls = PanelControls(Runtime(), SimpleNamespace())
            panel.open_page("activity")
        await request
        assert stopped == ([] if switch_session else ["a"])
        assert panel.view.page is None


async def test_job_stop_is_sent_once_even_when_output_is_still_loading():
    job = dict(id="a", state="running", active=True, command="build")
    loop = asyncio.get_running_loop()
    called = asyncio.Event()
    stopped = []

    def stop(identifier):
        stopped.append(identifier)
        loop.call_soon_threadsafe(called.set)

    runtime = Runtime()
    runtime.tools = SimpleNamespace(jobs=SimpleNamespace(list=lambda unreadable: [job], stop=stop))
    panel = make(runtime)
    work = panel.view.work
    panel.open_page("jobs")
    await work.pending
    work.act("fold", "job:a")
    async with work.lock:
        for _ in range(2):
            work.act("review", "a")
            work.act("stop", "a")
        assert "Stopping" in "".join(texts(panel.drawn(42, 40)))
        await asyncio.wait_for(called.wait(), timeout=1)
    await work.pending
    assert stopped == ["a"]


async def test_steps_menu_and_navigation_keep_the_same_parent_and_position():
    panel = make(Runtime())
    panel.view.work.pixels = True

    def links():
        return [
            (t.row, t.start, t.end, t.action)
            for t in panel.drawn(42, 34).targets
            if t.action[0] == "press" and t.action[1].startswith("index:")
        ]

    expected = links()
    assert [a[3][1] for a in expected] == ["index:activity", "index:timelines", "index:rules"]
    panel.controls.timeline_graph = lambda: None
    for key, page in (("2", "timelines"), ("3", "rules"), ("2", "timelines"), ("1", None)):
        press(panel, key)
        assert panel.view.page == page
        assert panel.view.tab == "activity" and links() == expected

    def menu():
        panel.click(
            next(t.action for t in panel.drawn(42, 34).targets if t.action == ("page", "step_menu"))
        )
        labels = "".join(texts(panel.drawn(42, 34)))
        assert all(
            label in labels
            for label in (
                "Summary",
                "Everything",
                "Chapters",
                "Background commands",
            )
        )

    menu()
    assert "Task history" not in "".join(texts(panel.drawn(42, 34)))
    press(panel, "down", "enter")
    assert panel.view.everything and panel.on_timeline()
    menu()
    press(panel, "end", "enter")
    await panel.view.work.pending
    assert panel.view.page == "jobs" and panel.view.tab == "activity"
    press(panel, "escape")
    assert panel.on_timeline() and panel.view.everything


async def test_changes_share_only_complete_identical_patches_and_keep_both_staging_areas():
    runtime = Runtime()
    patch = "--- a/main.py\n+++ b/main.py\n@@ -1 +1 @@\n-broken\n+fixed"
    entry = dict(path="main.py", area="unstaged", diff=patch, added=1, removed=1)
    entries = [entry]

    async def git(path=None):
        return dict(repository=True, branch="main", files=entries)

    runtime.git_changes = git
    panel = make(runtime)
    panel.view.work.pixels = True
    panel.open_page("changes")
    work = panel.view.work
    await work.pending

    def displayed():
        return "\n".join(texts(panel.drawn(42, 40)))

    listing = displayed()
    assert listing.count("main.py") == 1 and "This session" not in listing
    assert "Session +1 -1" in listing and "Not staged" in listing and "▄▄▄▄▄▄" in listing
    press(panel, "enter", "n")
    assert "1 +fixed" in displayed() and panel.chosen().kind == "hunk"
    for files, count in (
        ([dict(entry, diff=patch.replace("fixed", "other"))], 2),
        ([dict(entry, truncated=True)], 2),
        ([dict(entry, area="staged"), entry], 3),
    ):
        entries = files
        work.request()
        await work.pending
        assert displayed().count("main.py") == count
    assert "Staged" in displayed() and "Not staged" in displayed()
    work.act("fold", "file:main.py")
    press(panel, "n")
    assert panel.chosen().kind == "hunk"
    entries = [entry]
    work.request()
    await work.pending
    assert panel.view.opened == "file:git:unstaged:main.py"
    assert displayed().count("main.py") == 1 and "+fixed" in displayed()
    assert panel.chosen().kind == "hunk"
    entries = []
    work.request()
    await work.pending
    assert panel.view.opened == "file:main.py"
    assert "+fixed" in displayed() and panel.chosen().kind == "hunk"


async def test_changes_keep_the_filename_wrap_code_and_avoid_fake_zero_counts():
    runtime = Runtime()
    path = "packages/deep/解析/components/summary.py"
    patch = (
        f"--- before/{path}\n+++ current/{path}\n@@ -32 +42 @@\n--- removed\n+++ added "
        + "中" * 50
        + "tail"
    )

    async def inspect(page):
        return {"data": {"files": [{"path": path, "diff": patch}]}}

    async def git(path=None):
        return {
            "repository": True,
            "files": [dict(area="unstaged", path="blob.bin", kind="binary", message="No preview")],
        }

    runtime.inspect_async = inspect
    runtime.git_changes = git
    panel = make(runtime)
    panel.open_page("changes")
    await panel.view.work.pending
    rows = texts(panel.drawn(42, 40))
    assert any("…/" in row and "summary.py" in row for row in rows)
    assert any("Binary" in row and "+0" not in row for row in rows)
    press(panel, "enter")
    for width in (28, 42, 60):
        rows = texts(panel.drawn(width, 50))
        assert all(get_cwidth(row) == width for row in rows)
        shown = "\n".join(rows)
        assert "tail" in shown and "+++ added" in shown and "--- removed" in shown
        assert "before/" not in shown and "current/" not in shown
    assert "32 --- removed" in shown and "42 +++ added" in shown
    press(panel, "/", "z", "z", "z", "enter")
    shown = "".join(texts(panel.drawn(42, 40)))
    assert shown.count("No matching files") == 1 and "Working tree" not in shown


async def test_widen_changes_keeps_the_selected_hunk_and_filter_across_rewraps():
    runtime = Runtime()

    async def inspect(page):
        patch = "@@ -1 +1 @@\n-" + "a" * 150 + "\n+" + "b" * 150 + "\n@@ -44 +44 @@\n-old\n+new"
        return {
            "data": {"files": [{"path": "long/subfolder/another/directory/main.py", "diff": patch}]}
        }

    runtime.inspect_async = inspect
    panel = make(runtime)
    panel.open_page("changes")
    await panel.view.work.pending
    press(panel, "/", "w")
    assert panel.view.search_query == "w" and panel.panel_columns() == 42
    press(panel, "escape", "/", "m", "a", "i", "n", "enter", "enter", "n", "n")
    original = panel.view.chosen
    assert panel.chosen().kind == "hunk"
    press(panel, "w")
    for columns, width in (
        (160, 79),
        (240, 96),
        (120, 59),
        (100, 96),
        (80, 79),
        (38, 37),
        (160, 79),
    ):
        panel.app.size.columns = columns
        assert panel.panel_columns() == width
        frame = panel.drawn(width, 21)
        assert panel.view.chosen == original and panel.view.search_query == "main"
        assert "@@ -44 +44 @@" in "".join(texts(frame))
        assert all(get_cwidth(row) == width for row in texts(frame))
        assert any(t.action[0] == "panel-width" for t in frame.targets) == (width > 42)
    panel.click(next(t.action for t in frame.targets if t.action[0] == "panel-width"))
    assert panel.panel_columns() == 42
    panel.drawn(42, 21)
    assert panel.view.chosen == original and panel.chosen().kind == "hunk"
    press(panel, "w", Keys.Left)
    assert panel.view.tab == "activity" and panel.panel_columns() == 42


async def test_clicking_selected_changes_keeps_the_open_diff_and_find():
    panel = make(Runtime())
    panel.open_page("changes")
    await panel.view.work.pending
    press(panel, "/", "m", "a", "i", "n", "enter", "enter", "n")
    previous = panel.view.chosen
    assert panel.chosen().kind == "hunk"
    panel.click(("page", "changes"))
    assert panel.view.search_query == "main"
    assert panel.view.opened == "file:main.py" and panel.view.chosen == previous
    assert panel.view.work.pending is None


async def test_file_refresh_clears_removed_selection_and_can_open_its_replacement():
    runtime = Runtime()
    panel = make(runtime)
    panel.open_page("changes")
    work = panel.view.work
    await work.pending
    work.act("fold", "file:git:staged:demo.py")
    await work.pending

    async def empty(path=None):
        return {"repository": True, "files": []}

    runtime.git_changes = empty
    work.request()
    await work.pending
    panel.drawn(42, 40)
    assert panel.view.opened is None
    press(panel, "enter")
    assert panel.view.opened == "file:main.py"


async def test_lazy_diff_cannot_consume_or_displace_the_final_task_refresh():
    for during in (False, True):
        panel = make(Runtime())
        panel.open_page("changes")
        work = panel.view.work
        await work.pending
        work.task_finished()
        if during:
            work.poll()
            displaced = work.pending
        work.act("fold", "file:git:staged:demo.py")
        await work.pending
        if during:
            await displaced
        work.poll()
        assert work.pending is not None
        await work.pending


async def test_open_diff_follows_a_file_unstaged_while_its_patch_is_loading():
    runtime = Runtime()

    async def git(path=None):
        result = await Runtime.git_changes(runtime, path)
        if path:
            result["files"][0]["area"] = "unstaged"
        return result

    runtime.git_changes = git
    panel = make(runtime)
    panel.open_page("changes")
    work = panel.view.work
    await work.pending
    work.act("fold", "file:git:staged:demo.py")
    await work.pending
    assert panel.view.opened == panel.view.chosen == "file:git:unstaged:demo.py"
    assert "+working" in "".join(texts(panel.drawn(42, 40)))


async def test_next_and_previous_hunk_start_at_the_current_diff_line():
    runtime = Runtime()

    async def inspect(page):
        patch = "@@ -1 +1 @@\n-old\n+new\n@@ -20 +20 @@\n-left\n+right"
        return {"data": {"files": [{"path": "demo.txt", "diff": patch}]}}

    runtime.inspect_async = inspect
    panel = make(runtime)
    panel.open_page("changes")
    await panel.view.work.pending
    press(panel, "enter", "n")
    first = panel.view.chosen
    press(panel, "down", "n")
    second = panel.view.chosen
    assert first != second and panel.chosen().kind == "hunk"
    press(panel, "up", "p")
    assert panel.view.chosen == first
    press(panel, "p")
    assert panel.view.chosen == second
    press(panel, "n")
    assert panel.view.chosen == first


async def test_cancel_changes_search_restores_open_hunk_and_click_commits_filter():
    panel = make(Runtime())
    panel.open_page("changes")
    await panel.view.work.pending
    press(panel, "enter", "n")
    previous = panel.view.position()
    assert panel.chosen().kind == "hunk"
    press(panel, "/", "z", "escape")
    assert panel.view.position() == previous
    press(panel, "/", "m")
    row = next(c for c in panel.drawn(42, 40).choices if c.key == "file:main.py")
    panel.click(("press", row.key, row.action))
    assert panel.view.opened == row.key and not panel.view.search_editing
    press(panel, "n")
    assert panel.chosen().kind == "hunk" and panel.view.search_query == "m"
    panel.feed({"type": "user_message", "text": "Continue"})
    assert panel.view.search_query == "m" and panel.view.opened == row.key


async def test_filter_files_matches_desktop_terms_and_decomposed_filenames():
    runtime = Runtime()

    async def inspect(page):
        return {
            "data": {"files": [{"path": "notes/cafe\u0301.md"}, {"path": "drafts/cafe\u0301.md"}]}
        }

    runtime.inspect_async = inspect
    panel = make(runtime)
    panel.open_page("changes")
    await panel.view.work.pending
    panel.start_search()
    panel.edit_search("CAFÉ   notes")
    panel.finish_search()
    assert [c.key for c in panel.drawn(42, 40).choices if c.kind == "file"] == [
        "file:notes/cafe\u0301.md"
    ]


async def test_missing_command_closes_its_details_and_stop_prompt():
    runtime = Runtime()
    jobs = [dict(id="a", command="build", state="running", active=True)]
    runtime.tools = SimpleNamespace(jobs=SimpleNamespace(list=lambda unreadable: jobs))
    panel = make(runtime)
    panel.open_page("jobs")
    work = panel.view.work
    await work.pending
    work.act("fold", "job:a")
    work.act("review", "a")
    jobs.clear()
    work.request()
    await work.pending
    assert work.confirm is None and panel.view.opened is None
    press(panel, "escape")
    assert panel.view.page is None


async def test_leaving_background_commands_cancels_a_pending_confirmation():
    runtime = Runtime()
    job = dict(id="a", command="build", state="running", active=True)
    runtime.tools = SimpleNamespace(jobs=SimpleNamespace(list=lambda unreadable: [job]))
    panel = make(runtime)
    panel.open_page("jobs")
    work = panel.view.work
    await work.pending
    work.act("fold", "job:a")
    work.act("review", "a")
    assert work.confirm == "a"
    panel.leave()
    panel.enter()
    assert work.confirm is None
    assert panel.view.chosen == "stop:a"
    assert "Confirm stop" not in "".join(texts(panel.drawn(42, 40)))


async def test_cancel_filter_after_refresh_restores_the_new_staging_area_or_no_file():
    runtime = Runtime()
    rows = [dict(area="staged", path="demo.py", omitted=True)]

    async def git(path=None):
        if path:
            return dict(repository=True, files=[dict(rows[0], omitted=False, diff="+current")])
        return dict(repository=True, files=rows)

    runtime.git_changes = git
    panel = make(runtime)
    panel.open_page("changes")
    work = panel.view.work
    await work.pending
    work.act("fold", "file:git:staged:demo.py")
    await work.pending
    press(panel, "/", "x")
    rows[0]["area"] = "unstaged"
    work.request()
    await work.pending
    press(panel, "escape")
    assert panel.view.opened == "file:git:unstaged:demo.py"
    assert "+current" in "".join(texts(panel.drawn(42, 40)))
    press(panel, "/", "x")
    rows.clear()
    work.request()
    await work.pending
    press(panel, "escape")
    assert panel.view.opened is None


async def test_git_refresh_failure_keeps_the_open_patch_until_a_successful_retry():
    panel = make(Runtime())
    work = panel.view.work
    panel.open_page("changes")
    await work.pending
    work.act("fold", "file:git:staged:demo.py")
    await work.pending

    async def busy(path=None):
        raise OSError("busy")

    work.controls.runtime.git_changes = busy
    work.request()
    await work.pending
    shown = " ".join(" ".join(texts(panel.drawn(42, 40))).split())
    assert "+working" in shown and "last successful" in shown
    work.controls.runtime.git_changes = Runtime().git_changes
    work.request()
    await work.pending
    assert not work.data.git.failed and work.data.git.files[0].diff == "+working"


async def test_task_finish_retries_a_failed_changes_read_once():
    runtime = Runtime()
    panel = make(runtime)
    work = panel.view.work
    reads = []

    async def read(page):
        reads.append(page)
        if len(reads) == 1:
            raise OSError("Unavailable")
        return await Runtime.inspect_async(runtime, page)

    runtime.inspect_async = read
    panel.open_page("changes")
    await work.pending
    assert work.data.failed == "Unavailable"
    panel.clock = lambda: 1000000
    runtime.task_running = lambda: True
    work.poll()
    assert not work.pending
    runtime.task_running = lambda: False
    work.task_finished()
    work.poll()
    assert work.pending
    await work.pending
    assert reads == ["changes", "changes"]
    assert not work.data.failed and work.data.git.files[0].path == "demo.py"


async def test_width_controls_follow_each_activity_tab_and_leave_search_alone():
    panel = make(Runtime())
    panel.controls.timeline_graph = lambda: None

    def toggle(width):
        assert panel.panel_columns() == width
        frame = panel.drawn(width, 25)
        target = next(hit for hit in frame.targets if hit.action[0] == "panel-width")
        assert ("Widen" if width == 42 else "Narrow") in texts(frame)[target.row]
        assert all(
            hit.row != target.row
            for hit in frame.targets
            if hit.action[0] == "page"
            or (hit.action[0] == "press" and hit.action[1].startswith("index:"))
        )
        panel.click(target.action)

    toggle(42)
    assert panel.panel_columns() == 79
    press(panel, "3")
    assert panel.view.page == "rules"
    toggle(42)
    assert panel.panel_columns() == 79
    press(panel, "2")
    assert panel.view.page == "timelines"
    toggle(79)
    assert panel.panel_columns() == 42
    press(panel, "1")
    assert panel.panel_columns() == 79
    press(panel, "w", "/", "w", "W")
    assert panel.panel_columns() == 42 and panel.view.search_query == "wW"
    toggle(42)
    assert panel.view.search_editing and panel.view.search_query == "wW"
    press(panel, "escape", "2")
    assert panel.panel_columns() == 42
    press(panel, "3")
    assert panel.panel_columns() == 79
    panel.leave()
    assert panel.panel_columns() == 42
    panel.enter()
    toggle(79)
    assert panel.panel_columns() == 42


async def test_watch_does_not_replace_a_step_with_the_latest_command_or_reset_selection():
    from test_terminal_panel import tool_call

    panel = make(Runtime())
    tool_call(panel, 7, "s1", "shell", {"command": "pytest -q"})
    tool_call(panel, 8, "e1", "edit", {"path": "src/parser/names.py"})
    press(panel, "home", "t")
    assert not panel.view.chooser
    panel.view.chosen = next(c.key for c in panel.last.choices if "e1" in c.step_ids)
    panel.drawn(42, 40)
    before = panel.view.position()
    for width in (42, 79):
        frame = panel.drawn(width, 40)
        target = next(t for t in frame.targets if t.action == ("full-prompt",))
        line = texts(frame)[target.row]
        assert target.key == "Shift+P" and line[target.start : target.end] == "Shift+P Full prompt"
        assert "t Watch" in line and ("w Widen" if width == 42 else "w Narrow") in line
    press(panel, "w")
    assert panel.panel_columns() == 79 and not panel.view.chooser
    assert panel.view.chosen == before[0]
    press(panel, "w")
    assert panel.panel_columns() == 42
    panel.click(next(hit.action for hit in panel.drawn(42, 40).targets if hit.action == ("watch",)))
    assert panel.view.watching and "names.py" in panel.view.chooser[0][0]
    press(panel, "down", "t")
    assert not panel.view.chooser and panel.view.position() == before
    press(panel, "t", "escape")
    assert panel.view.position() == before
    press(panel, "t", "enter")
    assert panel.view.position() == before
    assert panel.model.watched[0]["subject"] == "src/parser/names.py"


@pytest.mark.parametrize("everything", [False, True])
async def test_steps_toolbar_stays_interactive_in_watch_picker(everything):
    from test_terminal_panel import tool_call

    panel = make(Runtime())
    tool_call(panel, 7, "s1", "shell", {"command": "pytest -q"})
    if everything:
        press(panel, "e")
    press(panel, "t")
    assert panel.view.watching
    frame = panel.drawn(42, 21)
    title = "Everything" if everything else "Summary"
    assert any(f"Find   {title}" in line for line in texts(frame))
    panel.click(next(t.action for t in frame.targets if t.action == ("page", "step_menu")))
    assert panel.view.page == "step_menu" and not panel.view.chooser
    press(panel, "escape", "t")
    assert panel.view.watching
    panel.click(next(t.action for t in panel.drawn(42, 21).targets if t.action == ("search",)))
    assert not panel.view.chooser and panel.view.search_editing
    assert not panel.model.watched


async def test_failure_excerpt_follows_only_the_expanded_result_without_a_saved_output_action():
    class Evidence(Runtime):
        def __init__(self):
            self.reads = []
            self.ready = asyncio.Event()

        async def inspect_async(self, page, **options):
            if page != "details":
                return await super().inspect_async(page)
            seq = options["event_seq"]
            self.reads.append(seq)
            await self.ready.wait()
            return {
                "data": {
                    "record": {"event_seq": seq, "capture_truncated": True},
                    "failure_excerpt": "AssertionError: 41 != 42\ntest_total.py:38",
                    "text": "long output not in excerpt",
                }
            }

    runtime = Evidence()
    panel = make(runtime)
    shot = panel.snapshot()
    target = shot.timeline[-1]
    failed = replace(
        target,
        running=False,
        mark="failed",
        right="exit 1",
        seq=55,
        result_seq=55,
        detail=(
            "Directory · packages/backend",
            "Permission · Auto",
            "Passed · 47",
            "Failed · 3",
            "Skipped · 2",
        ),
    )
    panel.model.activity = replace(shot, timeline=(*shot.timeline[:-1], failed))
    panel.snapshot(refresh=True)
    panel.view.work.pixels = True

    def visible():
        return "\n".join(texts(panel.drawn(48, 52)))

    key = "event:" + target.key
    assert all(line not in visible() for line in failed.detail)
    assert not runtime.reads
    panel.click(("press", key, ("open", key)))
    for line in failed.detail:
        assert visible().count(line) == 1
    await asyncio.sleep(0.01)
    assert runtime.reads == [55]
    other = "event:task:2:call:e1"
    panel.click(("press", other, ("open", other)))
    runtime.ready.set()
    await asyncio.sleep(0.01)
    assert "AssertionError" not in visible()
    panel.click(("press", key, ("open", key)))
    await asyncio.sleep(0.01)
    lines = visible()
    assert "Output excerpt · truncated" in lines
    assert lines.count("AssertionError: 41 != 42") == 1 and "test_total.py:38" in lines
    assert "View saved output" not in lines and "long output" not in lines
    assert "Show in chat" not in lines
    assert runtime.reads == [55, 55]
    panel.result_lines[55] = runtime
    panel.last = None
    assert visible().count("Show in chat") == 1
    assert runtime.reads == [55, 55]


async def test_opening_and_refreshing_a_git_diff_uses_the_original_filename():
    runtime = Runtime()
    requests = []
    filename = "a\tb.py"

    async def git(path=None):
        requests.append(path)
        result = await Runtime.git_changes(runtime, path)
        result["files"][0]["path"] = filename
        return result

    runtime.git_changes = git
    panel = make(runtime)
    panel.open_page("changes")
    work = panel.view.work
    await work.pending
    key = work.data.git.files[0].key
    assert "\t" not in key
    work.act("fold", "file:" + key)
    await work.pending
    work.request()
    await work.pending
    assert requests == [None, filename, None, filename]
    assert "+working" in "".join(texts(panel.drawn(42, 40)))


async def test_a_delayed_file_click_cannot_replace_an_open_plan_item():
    panel = make(Runtime())
    panel.open_page("changes")
    await panel.view.work.pending
    file = next(c for c in panel.drawn(42, 40).choices if c.key.startswith("file:"))
    panel.open_page("plan")
    await panel.view.work.pending
    press(panel, "enter")
    assert panel.view.opened == "plan:0"
    panel.click(("press", file.key, file.action))
    assert panel.view.chosen == panel.view.opened == "plan:0"
    assert "Kai" in "".join(texts(panel.drawn(42, 40)))


async def test_old_job_page_cannot_override_a_stream_switch_or_new_selection():
    jobs = [
        dict(id=name, state="running", active=True, command=name, log_id=name)
        for name in ("one", "two")
    ]
    reads = []

    def read(identifier, stream, offset, *, redact):
        reads.append((identifier, stream, offset))
        return dict(
            id=identifier,
            stream=stream,
            text=f"{identifier} {stream}",
            next_offset=10 if not offset else None,
        )

    runtime = Runtime()
    runtime.tools = SimpleNamespace(
        jobs=SimpleNamespace(
            list=lambda unreadable: jobs,
            get=lambda identifier: next(job for job in jobs if job["id"] == identifier),
            read_output=read,
        )
    )
    panel = make(runtime)
    work = panel.view.work
    panel.open_page("jobs")
    await work.pending
    work.act("fold", "job:one")
    await work.pending
    assert "one stdout" in "".join(texts(panel.drawn(42, 40)))
    # A click on Show more from the previous frame can arrive before the new read.
    async with work.lock:
        work.act("stream", "one", "stderr")
        work.act("more", "one", "stdout")
    await work.pending
    assert reads == [("one", "stdout", 0), ("one", "stderr", 0)]
    assert "one stderr" in "".join(texts(panel.drawn(42, 40)))
    async with work.lock:
        work.act("fold", "job:two")
        work.act("stream", "one", "stdout")
    await work.pending
    assert reads[-1] == ("two", "stdout", 0)
    assert "two stdout" in "".join(texts(panel.drawn(42, 40)))
