"""The Activity panel's drawing (terminal_panel.draw) and its window (ActivityPanel):
the clean look of SPEC-2, sections 9 and 10."""

from __future__ import annotations

import re
from dataclasses import replace

import pytest
from activity_fixtures import T0, moment, snapshots
from prompt_toolkit.utils import get_cwidth

from gearfifth import terminal_panel
from gearfifth.activity import Budget, Rule, TaskRow
from gearfifth.terminal_panel import View, draw
from gearfifth.terminal_style import screen_styles

ALL = snapshots()
# The panel's drawn width: the rule's column stands beside it.
WIDTH = 42
HEIGHTS = (24, 30, 34, 40)
PAGES = ("track", "rules")
# Block elements, shades and filled squares: never drawn (SPEC-2, section 10).
BLOCKS = {chr(code) for code in range(0x2580, 0x25A0)} | set("■□▰▱▬▮")
# The only styles the panel draws with.
STYLES = {
    "panel-title",
    "panel-dim",
    "panel-rule",
    "panel-accent",
    "panel-state",
    "panel-amber",
    "panel-failed",
    "panel-passed",
}


def now(activity) -> int:
    """The moment a snapshot was taken: the task's time so far."""
    return T0 + activity.elapsed_ms


def drawn_rows(activity, height=40, view=None, width=WIDTH, offset=0):
    return draw(activity, width, height, now(activity) + offset, view)


def text(row) -> str:
    return "".join(part[1] for part in row)


def texts(drawn) -> list[str]:
    return [text(row) for row in drawn.rows]


def find(drawn, needle) -> int:
    return next(index for index, row in enumerate(texts(drawn)) if needle in row)


def styles(row) -> set[str]:
    return {name for part in row for name in re.findall(r"class:([\w-]+)", part[0])}


def line(left="", right="", width=WIDTH):
    """A row as the panel draws it: two columns of margin each side, ``left`` from the
    text's left edge and ``right`` ending on its right edge."""
    inner = width - 4
    return "  " + left + " " * (inner - get_cwidth(left) - get_cwidth(right)) + right + "  "


def style_of(row, needle) -> str:
    return next(part[0] for part in row if needle in part[1])


def timeline(activity):
    drawn = drawn_rows(activity, view=View(page="track"))
    return drawn.rows[find(drawn, "Timeline")]


def cells_of(row, needle):
    """The first and the after-last cell of ``needle`` in a drawn row."""
    start = get_cwidth(text(row)[: text(row).index(needle)])
    return start, start + get_cwidth(needle)


# ---------------------------------------------------------------------- every moment


@pytest.mark.parametrize("name", sorted(ALL))
@pytest.mark.parametrize("height", HEIGHTS)
@pytest.mark.parametrize("page", [None, *PAGES])
def test_every_moment_fills_its_width_and_height_with_thin_lines_only(name, height, page):
    for browsing in (False, True):
        drawn = drawn_rows(ALL[name], height, View(page=page, browsing=browsing))
        rows = texts(drawn)
        assert len(rows) == height
        assert all(get_cwidth(row) == WIDTH for row in rows), rows
        assert not BLOCKS & set("".join(rows))
        used = set().union(*(styles(row) for row in drawn.rows))
        assert used <= STYLES, used - STYLES
        # No background, no reverse, no underline anywhere.
        assert not any(
            word in part[0]
            for row in drawn.rows
            for part in row
            for word in ("bg:", "reverse", "underline")
        )
        # Nothing touches the panel's edges.
        assert all(row[:2] == "  " and row[-2:] == "  " for row in rows)
        keys = "".join(rows[-2:])
        assert any(word in keys for word in ("Ctrl-G browse", "Esc back", "h go on")), rows


@pytest.mark.parametrize("name", sorted(ALL))
def test_only_the_heading_and_waiting_time_use_bold_styles(name):
    activity = ALL[name]
    draw = drawn_rows(activity)
    headings = [row for row in draw.rows if "panel-title" in styles(row)]
    assert len(headings) == 1 and text(headings[0]).strip().startswith("Activity")
    assert style_of(headings[0], "Activity") == "class:panel-title"
    states = [text(row).strip() for row in draw.rows if "panel-state" in styles(row)]
    expected = {"needs_you": "Approval wait", "held": "Time on hold"}.get(activity.now.level)
    if expected:
        assert len(states) == 1 and states[0].startswith(expected)
    else:
        assert not states


# ---------------------------------------------------------------------- the calm view


def test_the_overview_shows_progress_the_chronological_steps_and_page_links():
    activity = ALL["mid_work"]
    drawn = drawn_rows(activity)
    rows = texts(drawn)
    assert line("Activity", "0:43") in rows
    assert activity.title.split(" and ")[0] not in "".join(rows)
    assert line("Plan  ━━━━━━ ━━━━━━ •────", "2 of 3 done") in rows
    assert line("Step time", "5s · usually 6–9s") in rows
    assert line("Needs you within about 15s") in rows
    assert rows[-4:] == [
        line("1 Steps  3 Rules"),
        line(),
        line("Scroll steps · Ctrl-G browse · F2 hide"),
        line(),
    ]
    heading = rows.index(line("Timeline   Find", f"{len(activity.timeline)} steps · Live"))
    listed = [choice for choice in drawn.choices if choice.kind == "step"]
    assert [choice.key for choice in listed] == ["event:" + step.key for step in activity.timeline]
    assert "pytest" in rows[heading + len(listed)]
    assert "Running pytest -q" not in "".join(rows)
    assert style_of(drawn.rows[find(drawn, "0:43")], "0:43") == "class:panel-dim"
    bar = drawn.rows[find(drawn, "of 3 done")]
    assert style_of(bar, "━") == "class:panel-accent" and style_of(bar, "─") == "class:panel-rule"
    track = timeline(activity)
    assert style_of(track, "─") == "class:panel-accent"
    assert style_of(track, "?") == "" and style_of(track, "•") == "class:panel-accent"
    assert style_of(track, "┄") == "class:panel-dim" and style_of(track, "◇") == "class:panel-dim"
    index = drawn.rows[-4]
    assert style_of(index, "Steps") == "" and style_of(index, "1 ") == "class:panel-dim"
    keys = drawn.rows[-2]
    assert style_of(keys, "Ctrl-G") == "" and style_of(keys, " browse") == "class:panel-dim"


def test_the_step_comparison_only_appears_when_prior_timings_exist():
    activity = ALL["mid_work"]
    slow = drawn_rows(activity, offset=5_000)
    timing = slow.rows[find(slow, "Step time")]
    assert text(timing) == line("Step time", "10s · usually 6–9s")
    assert style_of(timing, "10s") == "class:panel-amber"
    assert "Step time" not in "".join(texts(drawn_rows(ALL["no_history"])))


def test_an_unplanned_task_counts_recorded_steps_even_when_the_reads_are_grouped():
    activity = moment(7)
    assert not activity.plan and len(activity.steps) == 1  # three reads share a chapter row
    rows = texts(drawn_rows(activity))
    assert line("Activity", "3 tool calls · 0:07") in rows
    assert not any(row.strip().startswith("Plan ") for row in rows)
    assert sum("· Read " in row for row in rows) == 3
    fresh = texts(drawn_rows(moment(0)))
    assert line("Activity", "0:00") in fresh


def test_every_step_of_a_long_task_is_reachable_and_new_events_respect_the_readers_place():
    activity = ALL["mid_work"]
    read = next(step for step in activity.timeline if step.kind == "read")
    steps = tuple(
        replace(read, key=f"call:{i}", text=f"Read item-{i:03}.txt", at_ms=i * 1000)
        for i in range(153)
    )
    long_task = replace(activity, timeline=steps)
    live = drawn_rows(long_task, height=16)
    assert "Read item-152.txt" in "".join(texts(live))
    assert "Read item-000.txt" not in "".join(texts(live))
    view = View(browsing=True, follow=False, top=live.top)
    for step in reversed(steps):
        view.chosen = "event:" + step.key
        shown = drawn_rows(long_task, height=16, view=view)
        assert step.text in "".join(texts(shown))
        view.top = shown.top
    assert view.top == 0
    first = texts(shown)
    new = replace(read, key="another", text="Read next.txt")
    updated = drawn_rows(replace(long_task, timeline=(*steps, new)), height=16, view=view)
    assert updated.top == shown.top
    assert [row for row in texts(updated) if "item-" in row] == [
        row for row in first if "item-" in row
    ]
    head = find(updated, "End latest")
    assert updated.targets.at(cells_of(updated.rows[head], "End latest")[0], head).action == (
        "edge",
        "last",
    )


def test_an_earlier_task_opens_its_own_steps_and_a_long_path_wraps_in_details():
    activity = ALL["mid_work"]
    read = next(step for step in activity.timeline if step.kind == "read")
    path = "platformer_game/assets/levels/old/this_is_the_original_level_map.py"
    read = replace(read, key="old:read", text=f"Read {path}")
    last = TaskRow("Inspect the level", 2000, 0, 0, 0, "done", 1, timeline=(read,))
    history = replace(activity, earlier=(last,))
    key = "event:" + read.key
    view = View(page="track", browsing=True, past=0, chosen=key, opened=key)
    drawn = drawn_rows(history, view=view)
    assert last.title in texts(drawn)[find(drawn, last.title)]
    header = find(drawn, "All tasks")
    x, _ = cells_of(drawn.rows[header], "All tasks")
    assert drawn.targets.at(x, header).action == ("past", 0)
    assert any(choice.key == key and choice.step_ids == read.step_ids for choice in drawn.choices)
    wrapped = [row.partition("│")[2].strip() for row in texts(drawn) if "│" in row]
    assert path in "".join(wrapped)


def test_plan_progress_stays_put_across_waits_and_holds_until_the_plan_changes():
    def progress(name):
        shot = drawn_rows(ALL[name])
        return texts(shot)[find(shot, "of 3 done")]

    working = progress("mid_work")
    assert working == progress("needs_you") == progress("held") == progress("stopped")
    assert "─" in working and "2 of 3 done" in working
    assert "─" not in progress("done") and "3 of 3 done" in progress("done")


def test_plan_bar_keeps_its_width_across_digit_changes_and_fits_a_narrow_panel():
    base = ALL["mid_work"]
    plan = (base.plan[0],) * 12
    bars = []
    for done in (0, 1, 9, 10, 11, 12):
        activity = replace(base, plan=plan, plan_done=done)
        drawn = drawn_rows(activity)
        row = texts(drawn)[find(drawn, "of 12 done")]
        bar = re.search(r"[━─]+", row).group()
        bars.append(bar)
        assert row.rstrip().endswith(f"{done} of 12 done")
        assert ("━" in bar) == (done > 0)
        assert ("─" in bar) == (done < 12)
    assert len({len(bar) for bar in bars}) == 1
    assert [bar.count("━") for bar in bars] == sorted(bar.count("━") for bar in bars)
    narrow = texts(drawn_rows(activity, width=17))
    assert all(get_cwidth(row) == 17 for row in narrow)
    assert line("Plan", "12/12", width=17) in narrow


def test_the_page_numbers_and_focus_marker_appear_when_the_panel_has_the_keyboard():
    drawn = drawn_rows(ALL["idle"], view=View(browsing=True, chosen="index:rules"))
    for number, page in ((1, "activity"), (3, "rules")):
        at = find(drawn, f"{number} " + ("Steps" if page == "activity" else page.title()))
        assert texts(drawn)[at].lstrip().startswith("›") == (page == "rules")
        assert drawn.targets.at(4, at).action == ("press", f"index:{page}", ("page", page))


def test_needs_you_is_the_one_bold_amber_state_with_its_two_rows():
    drawn = drawn_rows(ALL["needs_you"])
    rows = texts(drawn)
    you = find(drawn, "Approval wait")
    assert rows[you] == line("Approval wait", "10s")
    assert style_of(drawn.rows[you], "Approval wait") == "class:panel-state"
    assert style_of(drawn.rows[you], "10s") == "class:panel-dim"
    assert rows[you + 1 : you + 3] == [
        line("You said yes to this at 0:38"),
        line("Last run took 8s and failed ✗"),
    ]
    failed = drawn.rows[you + 2]
    assert style_of(failed, "✗") == "class:panel-failed" and style_of(failed, "Last") == ""
    # The line while it waits: the past squeezed to leave what follows a yes.
    track = text(timeline(ALL["needs_you"])).strip()
    assert track.endswith("•┄┄┄?┄┄┄┄┄") and "✗" in track and get_cwidth(track) == 38


def test_the_lines_future_marks_only_the_first_time_you_are_needed():
    # The forecast asks again and again: one ? ahead only, in the cell the model says
    # you are first needed (Line.next_need).
    activity = ALL["slipping"]

    def ahead(activity):
        return text(timeline(activity)).strip().split("•")[1]

    assert ahead(activity) == "┄?┄┄┄┄┄┄┄┄┄"
    assert ahead(replace(activity, line=replace(activity.line, next_need=4))) == "┄┄┄┄?┄┄┄┄┄┄"
    assert "?" not in ahead(replace(activity, line=replace(activity.line, next_need=None)))


def test_held_by_a_rule_says_what_waits_which_rule_and_four_words():
    activity = ALL["held"]
    drawn = drawn_rows(activity)
    rows = texts(drawn)
    you = find(drawn, "Time on hold")
    assert rows[you : you + 3] == [
        line("Time on hold", "4s"),
        line("Rule   before any change to names.py"),
        line("go on · one step · note · back"),
    ]
    assert style_of(drawn.rows[you], "Time on hold") == "class:panel-state"
    assert style_of(drawn.rows[you + 1], "Rule") == "class:panel-dim"
    words = drawn.rows[you + 2]
    assert style_of(words, "go on") == "" and style_of(words, " · ") == "class:panel-dim"
    actions = {}
    for word in ("go on", "one step", "note", "back"):
        start, end = cells_of(words, word)
        target = drawn.targets.at(start, you + 2)
        assert (target.start, target.end) == (start, end)
        actions[word] = (target.action, target.key)
    assert actions == {
        "go on": (("resume",), "h"),
        "one step": (("step",), "."),
        "note": (("note",), "m"),
        "back": (("back",), "b"),
    }
    # The line stops at the active dot: nothing is forecast while held.
    assert text(timeline(activity)).strip().endswith("─•")
    # With the keys in the panel, the bottom row lists the four letters.
    keys = texts(drawn_rows(activity, view=View(browsing=True)))[-2]
    assert keys == line("h go on · . one step · m note · b back")


def test_completion_shows_the_time_split_and_leaves_the_change_summary_in_chat():
    activity = ALL["done"]
    drawn = drawn_rows(activity)
    rows = texts(drawn)
    assert line("Activity", "1:30") in rows
    assert line("steps 23s · you 23s · unassigned 44s") in rows
    assert all("2 files edited" not in row for row in rows)
    assert style_of(drawn.rows[find(drawn, "unassigned 44s")], "unassigned") == "class:panel-dim"
    assert "Task completed" in "".join(rows)
    assert "Done in" not in "".join(rows)
    assert text(timeline(activity)) == line("Timeline  ─────?─?───✗─?─?────✓──")
    assert line("While away  pytest -q failed ✗…") in rows


def test_a_finished_task_keeps_each_commands_distinct_result_in_the_timeline():
    activity = ALL["done"]
    for event in (
        step
        for step in activity.timeline
        if step.kind == "run" and step.mark in ("passed", "failed")
    ):
        key = "event:" + event.key
        draw = drawn_rows(activity, height=14, view=View(browsing=True, follow=False, chosen=key))
        target = next(t for t in draw.targets if t.action[:2] == ("press", key))
        row = draw.rows[target.row]
        assert style_of(row, "✗" if event.mark == "failed" else "✓") == f"class:panel-{event.mark}"


def test_only_a_pending_approval_has_the_amber_question_mark():
    activity = ALL["needs_you"]
    pending = next(s for s in activity.timeline if s.right == "waiting" and s.kind == "you")
    for outcome in ("approved", "approved for session", "declined", "outcome unknown", "waiting"):
        step = replace(pending, right=outcome, running=outcome == "waiting")
        drawn = drawn_rows(replace(activity, timeline=(step,)))
        target = next(t for t in drawn.targets if t.action[:2] == ("press", "event:" + step.key))
        row = drawn.rows[target.row]
        assert outcome in text(row)
        if outcome == "waiting":
            assert style_of(row, "?") == "class:panel-amber"
        elif outcome == "outcome unknown":
            assert style_of(row, "!") == "class:panel-amber"
        else:
            assert "?" not in text(row) and "panel-amber" not in styles(row)


def test_last_failure_click_and_key_open_the_failure_that_finished_latest():
    activity = ALL["done"]
    failed = next(s for s in activity.timeline if s.mark == "failed")
    # The second command started later, but failed before the first.
    second = replace(failed, key="second", text="Ran build", at_ms=failed.at_ms + 1, phases=())
    panel, _, _, _ = panel_for(replace(activity, timeline=(failed, second)))
    drawn = panel.drawn(WIDTH, 24)
    row = find(drawn, "! Last failure")
    target = drawn.targets.at(cells_of(drawn.rows[row], "Last failure")[0], row)
    assert target.action == ("last-failure", "event:" + failed.key)
    panel.click(target.action)
    assert panel.view.browsing and not panel.view.follow
    assert panel.view.opened == panel.view.chosen == "event:" + failed.key
    assert "Exit code 1" in "".join(texts(panel.drawn(WIDTH, 24)))
    panel.edge("last")
    assert panel.view.follow and panel.view.opened is None
    press(panel, "!")
    assert panel.view.opened == "event:" + failed.key
    panel.start_search()
    panel.edit_search("build")
    panel.finish_search()
    press(panel, "!")
    assert panel.view.opened == "event:second" and panel.view.search_query == "build"
    panel.start_search()
    panel.edit_search(" no match")
    panel.finish_search()
    assert "Last failure" not in "".join(texts(panel.drawn(WIDTH, 24)))
    press(panel, "!")
    assert panel.view.opened is None


def test_last_failure_is_absent_without_a_failure_and_cannot_take_an_open_question():
    assert "Last failure" not in "".join(texts(drawn_rows(ALL["mid_work"])))
    panel, _, _, _ = panel_for(ALL["needs_you"])
    drawn = panel.drawn(WIDTH, 24)
    target = next(t for t in drawn.targets if t.action[0] == "last-failure")
    panel.may_browse = lambda: False
    panel.click(target.action)
    assert not panel.view.browsing and panel.view.opened is None


def test_a_long_main_prompt_and_loading_label_never_use_space_on_activity_pages():
    activity = replace(
        ALL["mid_work"], title="Build a small platformer game in React and then open it"
    )
    activity = replace(
        activity, now=replace(activity.now, headline="Loading the platformer workspace")
    )
    for page in (None, "track", "rules"):
        rows = "".join(texts(drawn_rows(activity, 18, view=View(page=page))))
        assert "Build a small" not in rows and "Loading the platformer" not in rows
    session = "".join(texts(drawn_rows(activity, view=View(page="track", opened="history"))))
    assert "Build a small" in session and "Export latest task" in session


def test_stopped_and_idle_say_their_state_in_words():
    rows = texts(drawn_rows(ALL["stopped"]))
    assert sum("Stopped by you" in row for row in rows) == 1
    assert line("steps 14s · you 6s · unassigned 30s") in rows
    assert line("Still open  2 · pytest -q: no pass…", "›") in rows
    idle = texts(drawn_rows(ALL["idle"]))
    assert line("Activity") in idle and line("No steps yet") in idle
    assert idle[-5:-3] == [
        line("Steps    Task activity", "›"),
        line("Rules    Stops and watches", "›"),
    ]
    assert sum(1 for row in idle if row.strip()) == 5


def test_keep_an_eye_appears_with_its_reason_and_what_is_still_open():
    drawn = drawn_rows(ALL["keep_an_eye"])
    rows = texts(drawn)
    assert "Waiting for the model" not in "".join(rows)
    eye = find(drawn, "Keep an eye")
    assert rows[eye : eye + 5] == [
        line("Keep an eye", "since 0:46"),
        line("The test run failed 0:04 ago."),
        line(),
        line("Still open  2 · pytest -q: no pass…", "›"),
        line(),
    ]
    assert style_of(drawn.rows[eye], "Keep an eye") == "class:panel-amber"  # not bold
    slipping = drawn_rows(ALL["slipping"])
    rows = texts(slipping)
    eye = find(slipping, "Keep an eye")
    assert rows[eye : eye + 2] == [
        line("Keep an eye · slipping", "since 2:00"),
        line("pytest -q failed twice since 0:38"),
    ]
    assert "Waiting for the model" not in "".join(rows)


def test_while_you_were_away_shows_what_happened():
    drawn = drawn_rows(ALL["away"])
    rows = texts(drawn)
    away = find(drawn, "While you were away")
    assert rows[away : away + 3] == [
        line("While you were away", "since 0:40"),
        line("pytest -q failed ✗ · 1 file edited"),
        line("2 questions"),
    ]
    assert style_of(drawn.rows[away + 1], "✗") == "class:panel-failed"


def test_reach_shows_only_past_the_fence_or_when_a_step_cannot_be_undone():
    activity = ALL["mid_work"]
    calm = replace(activity, reach=replace(activity.reach, past_fence=0))
    assert not any("Reach" in row for row in texts(drawn_rows(calm)))
    fenced = replace(calm, reach=replace(calm.reach, fence="files", past_fence=1, cannot_undo=2))
    row = next(row for row in texts(drawn_rows(fenced)) if "Reach" in row)
    assert row.startswith("  Reach       1 past your fence · ") and row.endswith("›  ")


def test_a_watch_that_fired_is_told_in_one_row_while_the_model_tells_it():
    activity = ALL["watch_fired"]
    drawn = drawn_rows(activity)
    rows = texts(drawn)
    assert line("Watch       pytest -q passed", "1s ago") in rows
    assert "1 on" in "".join(texts(page_rows(activity, "rules")))
    told = find(drawn, "Watch ")
    assert style_of(drawn.rows[told], "Watch") == "" and style_of(drawn.rows[told], "1s") == (
        "class:panel-dim"
    )
    quiet = replace(activity, told="")
    assert not any("Watch " in row for row in texts(drawn_rows(quiet)))


def test_a_quiet_row_says_why_a_call_did_not_work():
    activity = ALL["mid_work"]
    view = View(said="Nothing is held", said_until=now(activity) + 4_000)
    drawn = drawn_rows(activity, view=view)
    rows = texts(drawn)
    assert rows[-4:] == [
        line(),
        line("Nothing is held"),
        line("Scroll steps · Ctrl-G browse · F2 hide"),
        line(),
    ]
    assert style_of(drawn.rows[-3], "Nothing") == "class:panel-dim"
    assert "Nothing is held" not in "".join(texts(drawn_rows(activity, view=view, offset=4_000)))


# ---------------------------------------------------------------------- short panels


@pytest.mark.parametrize("name", sorted(ALL))
@pytest.mark.parametrize("height", [24, 18, 14])
def test_a_short_panel_keeps_the_task_state_and_the_keys(name, height):
    activity = ALL[name]
    drawn = drawn_rows(activity, height)
    rows = texts(drawn)
    assert len(rows) == height
    assert "Ctrl-G browse" in "".join(rows[-2:])
    title = next(text(row).strip() for row in drawn.rows if "panel-title" in styles(row))
    assert title.startswith("Activity")
    if activity.now.level in ("needs_you", "held"):
        assert any("Approval wait" in row or "Time on hold" in row for row in rows)
    if activity.timeline:
        assert "Timeline" in "".join(rows)
        assert any(
            target.action[:1] == ("press",) and target.action[1].startswith("event:")
            for target in drawn.targets
        )


def test_a_short_panel_keeps_several_individual_steps_between_the_alerts_and_navigation():
    activity = ALL["keep_an_eye"]
    for height in (30, 24, 20):
        shot = drawn_rows(activity, height)
        header = find(shot, "Timeline")
        nav = find(shot, "1 Steps")
        steps = [
            target
            for target in shot.targets
            if target.action[:1] == ("press",) and target.action[1].startswith("event:")
        ]
        assert len(steps) >= 5
        assert all(header < step.row < nav for step in steps)


# ---------------------------------------------------------------------- the pages


def page_rows(activity, page, height=40, **view):
    return drawn_rows(activity, height, View(page=page, browsing=True, **view))


def test_the_track_page_lists_chapters_and_the_open_ones_steps():
    drawn = page_rows(ALL["mid_work"], "track", chosen="chapter:2")
    rows = texts(drawn)
    start = find(drawn, "Chapters")
    assert rows[start : start + 14] == [
        line("Chapters", "3 chapters"),
        line("Timeline  ──────────?────?─?───•┄┄◇"),
        line(),
        line("  ✓ Looking around      ━━━━━━", "21s ›"),
        line("  ✓ First change        ━━━━", "13s ›"),
        line("› • Running the tests   ━━━", "9s ›"),
        line("    0:34 You said yes to pytest…", "4s ›"),
        line("    0:38 Running pytest -q", "5s ›"),
        line(),
        line("Ahead       done in ~8s", "›"),
        line("Still open  1 · names.py untested…", "›"),
        line("Plan        2 of 3 done", "›"),
        line("Files       2 looked · 1 checked…", "›"),
        line(),
    ]
    chosen = drawn.rows[start + 5]
    assert style_of(chosen, "›") == "class:panel-accent"
    assert style_of(chosen, "Running the tests") == "class:panel-accent"
    assert style_of(chosen, "•") == "class:panel-accent"
    assert style_of(drawn.rows[start + 3], "✓") == "class:panel-passed"
    assert style_of(drawn.rows[start + 3], "━") == "class:panel-dim"
    assert style_of(drawn.rows[start], "Chapters") == "class:panel-accent"
    assert rows[-2] == line("Esc back · ↑↓ · Enter open · p stop")


def test_a_summary_row_opens_in_place_on_enter():
    activity = ALL["mid_work"]
    drawn = page_rows(activity, "track", chosen="row:files", opened="row:files")
    rows = texts(drawn)
    files = find(drawn, "Files")
    assert rows[files + 1 : files + 5] == [
        line("  looked   core.py · util.py"),
        line("  checked  • names.py"),
        line("  settled  ◦ parser.md"),
        line(),
    ]
    ahead = texts(page_rows(activity, "track", chosen="row:ahead", opened="row:ahead"))
    at = ahead.index(line("Ahead       done in ~8s", "›"))
    assert ahead[at + 1 : at + 3] == [
        line("  now   runs pytest -q", "sure"),
        line("  ~8s   done", "likely"),
    ]
    still = texts(page_rows(activity, "track", chosen="row:open", opened="row:open"))
    at = next(n for n, row in enumerate(still) if "Still open" in row)
    assert still[at + 1] == line("  names.py untested since 0:22")


def test_another_chapter_opens_in_place_of_the_running_one():
    activity = ALL["mid_work"]
    rows = texts(page_rows(activity, "track", chosen="chapter:1", opened="chapter:1"))
    at = rows.index(line("› ✓ First change        ━━━━", "13s ›"))
    # The chapter begins with the question before its first edit (0:21).
    assert "0:21 Approval" in rows[at + 1] and "approved" in rows[at + 1]
    assert "0:22 Edited …/names.py" in rows[at + 2] and "+14 −9" in rows[at + 2]
    assert "Wrote docs/parser.md" in rows[at + 4] and "+18" in rows[at + 4]
    assert not any("You said yes to pytest" in row for row in rows)


def test_enter_expands_each_completed_chapter_and_can_close_it_again():
    panel, *_ = panel_for(ALL["done"])
    panel.enter()
    press(panel, "v")
    for index, chapter in enumerate(ALL["done"].chapters):
        assert panel.view.chosen == f"chapter:{index}"
        press(panel, "enter")
        steps = [c for c in panel.last.choices if c.kind == "step"]
        assert steps and panel.chosen().enter == "close"
        assert all(c.action[0] == "track-step" for c in steps)
        if index == 0:
            assert len(steps) == 4 and "Read src/parser/names.py" in steps[0].about
        if chapter.title == "Writing the reply":
            assert "Model replied" in steps[0].about
        press(panel, "enter")
        assert not any(c.kind == "step" for c in panel.last.choices)
        press(panel, "down")


def test_running_chapter_can_be_collapsed_even_when_it_has_a_live_preview():
    panel, *_ = panel_for(ALL["mid_work"])
    panel.enter()
    press(panel, "v", "down", "down")
    assert any("Running pytest" in line for line in texts(panel.last))
    press(panel, "enter")
    assert any("Command started" in line for line in texts(panel.last))
    press(panel, "enter")
    assert panel.chosen().enter == "open"
    assert not any(c.kind == "step" for c in panel.last.choices)


def test_short_chapters_page_shows_the_first_step_below_the_expanded_heading():
    drawn = page_rows(ALL["done"], "track", 13, chosen="chapter:5", opened="chapter:5")
    assert "Model replied" in texts(drawn)[find(drawn, "Writing the reply") + 1]


def test_opening_a_chapter_clears_the_filter_and_shows_the_selected_step():
    panel, *_ = panel_for(ALL["done"])
    panel.enter()
    press(panel, "v", "v")
    assert panel.view.filter and panel.view.chosen == "chapter:0"
    press(panel, "enter", "down")
    assert not panel.view.filter and "Read src/parser/names.py" in panel.chosen().about
    press(panel, "enter")
    assert panel.view.page is None
    assert panel.view.chosen == panel.view.opened == "event:task:2:call:r1"


def test_the_filter_shows_only_the_steps_of_one_kind():
    rows = texts(page_rows(ALL["keep_an_eye"], "track", filter=2))  # runs
    assert line("Chapters", "3 chapters · runs") in rows
    assert line("    0:38 Ran pytest -q: failed ✗", "8s ›") in rows
    assert not any("Edited names.py" in row for row in rows)


def test_the_rules_page_groups_active_and_disabled_rules_with_actions():
    activity = ALL["held"]
    rules = activity.rules + (
        Rule("r2", "fails", "", "hold", 2, "when a test run fails 2 times", False, None),
        Rule("w1", "watch", "pytest -q", "tell", None, "pytest -q passes", True, None),
        Rule("b1", "budget_time", "", "hold", 600_000, "agent time 10:00", True, None),
    )
    budgets = (Budget("time", 62_000, 600_000, "hold"),)
    drawn = page_rows(replace(activity, rules=rules, budgets=budgets), "rules", chosen="rule:r1")
    rows = texts(drawn)
    start = find(drawn, "Rules")
    assert rows[start : start + 18] == [
        line("Rules", "3 on · 1 off"),
        line(),
        line("Stop points · pause the task"),
        line("› before any change to", "On ›"),
        line("  src/parser/names.py"),
        line("  Task paused here"),
        line("  when a test run fails 2 times", "Off ›"),
        line(),
        line("Limits"),
        line("  agent time 10:00", "On ›"),
        line("  1:02 of 10:00"),
        line(),
        line("Watches · notify only"),
        line("  ○ pytest -q passes", "On ›"),
        line(),
        line("Add a stop point", "›"),
        line("Create custom rule", "›"),
        line("Actions by scope", "›"),
    ]
    assert style_of(drawn.rows[start + 2], "Stop points") == "class:panel-dim"
    assert style_of(drawn.rows[start + 3], "before") == "class:panel-accent"
    assert style_of(drawn.rows[start + 6], "when") == "class:panel-dim"  # off
    assert rows[-2] == line("Enter turn off · d remove · Esc back")
    empty = texts(page_rows(ALL["mid_work"], "rules"))
    assert line("Rules", "none set") in empty and line("Add a stop point", "›") in empty


def test_actions_by_scope_preserves_the_ladder():
    rows = texts(page_rows(ALL["mid_work"], "rules", chosen="row:fence", opened="row:fence"))
    at = rows.index(line("Actions by scope", "›"))
    ladder = rows[at + 1 : at + 7]
    assert [row.split()[0] for row in ladder] == [
        "network",
        "outside",
        "protected",
        "project",
        "files",
        "look",
    ]
    assert ladder[-1] == line("  look       ○○○○○", "5")


def test_folded_prompts_show_titles_and_export_without_a_second_heading_or_scores():
    activity = replace(
        ALL["done"],
        earlier=(TaskRow("Add a quiet flag", 146_000, 2, 9, 1, "done", 12),),
    )
    drawn = page_rows(activity, "track", chosen="session:current", opened="history")
    rows = texts(drawn)
    assert any("▸ 1  Add a quiet flag" in row and "✓ 2:26" in row for row in rows)
    assert any("▸ 2  " in row and activity.title[:10] in row for row in rows)
    assert any("Export latest task" in row for row in rows)
    assert not any("Guesses" in row or "Task history" in row for row in rows)


def test_a_long_page_scrolls_to_keep_its_chosen_row_in_view():
    activity = ALL["slipping"]
    tall = page_rows(activity, "track", 40, chosen="chapter:0")
    short = page_rows(activity, "track", 14, chosen="row:files")
    rows = texts(short)
    assert any("Files" in row for row in rows)
    assert any(row.strip().startswith("…") for row in rows)
    assert short.top > 0 and tall.top == 0
    assert len(rows) == 14
    top = page_rows(activity, "track", 14, chosen="chapter:0")
    assert any("Looking around" in row for row in texts(top)) and top.top == 0


def test_the_chooser_offers_the_kinds_that_fit_the_chosen_row():
    activity = ALL["mid_work"]
    options = (
        ("before pytest -q runs again", "command_again", "pytest -q", None),
        ("when pytest -q fails 2 times", "fails", "pytest -q", 2),
        ("before the next command", "next_command", "", None),
    )
    drawn = drawn_rows(activity, view=View(browsing=True, chooser=options, chosen="pick:1"))
    rows = texts(drawn)
    start = rows.index(line("Stop points · pause the task"))
    assert rows[start + 2 : start + 5] == [
        line("  before pytest -q runs again", "›"),
        line("› when pytest -q fails 2 times", "›"),
        line("  before the next command", "›"),
    ]
    assert rows[-2] == line("Esc back · ↑↓ · Enter add")
    target = drawn.targets.at(10, start + 3)
    assert target.action == ("press", "pick:1", ("pick", 1))


def test_the_note_field_takes_the_bottom_with_its_cursor():
    drawn = drawn_rows(ALL["mid_work"], view=View(browsing=True, field="keep upper() for"))
    rows = texts(drawn)
    assert rows[-3:] == [
        line("Note  keep upper() for"),
        line("Enter send · Esc drop"),
        line(),
    ]
    assert drawn.cursor == (2 + len("Note  keep upper() for"), len(rows) - 3)


# ---------------------------------------------------------------------- targets


@pytest.mark.parametrize("name", sorted(ALL))
@pytest.mark.parametrize("page", [None, *PAGES])
def test_every_row_that_ends_in_a_chevron_is_a_click_target(name, page):
    drawn = drawn_rows(ALL[name], view=View(page=page, browsing=True))
    taken = set()
    for target in drawn.targets:
        assert 0 <= target.row < len(drawn.rows) and 2 <= target.start < target.end <= WIDTH - 2
        assert target.key
        cells = {(target.row, x) for x in range(target.start, target.end)}
        assert not cells & taken
        taken |= cells
    for index, row in enumerate(texts(drawn)):
        if row.rstrip().endswith("›"):
            target = drawn.targets.at(2, index)
            assert target is not None and (target.start, target.end) == (2, WIDTH - 2)
            assert target.action[0] == "press" and target.key == "Enter"
    keys = [choice.key for choice in drawn.choices]
    assert len(set(keys)) == len(keys)


def test_the_key_rows_words_are_their_own_targets():
    drawn = drawn_rows(ALL["mid_work"])
    footer = len(drawn.rows) - 2
    row = drawn.rows[footer]
    hide = drawn.targets.at(cells_of(row, "F2 hide")[0], footer)
    assert hide.action == ("toggle",) and hide.key == "F2"
    assert (hide.start, hide.end) == cells_of(row, "F2 hide")
    more = drawn.targets.at(cells_of(row, "Ctrl-G browse")[1] - 1, footer)
    assert more.action == ("browse",) and more.key == "Ctrl-G"
    assert drawn.targets.at(cells_of(row, " · ")[0] + 1, footer) is None
    assert drawn.targets.at(5, 0) is None
    overlay = drawn_rows(ALL["mid_work"], view=View(overlay=True))
    assert "Ctrl-G browse" in texts(overlay)[-2] and "F2 close" in texts(overlay)[-2]
    index = find(drawn, "1 Steps")
    for page in ("activity", "rules"):
        x = cells_of(drawn.rows[index], "Steps" if page == "activity" else page.title())[0]
        assert drawn.targets.at(x, index).action == ("press", f"index:{page}", ("page", page))


# ---------------------------------------------------------------------- glyphs and colours


def test_a_glyph_wider_than_one_cell_turns_every_mark_plain(monkeypatch):
    real = terminal_panel.get_cwidth
    monkeypatch.setattr(
        terminal_panel, "get_cwidth", lambda text: 2 * len(text) if "•" in text else real(text)
    )
    rows = texts(drawn_rows(ALL["mid_work"]))
    assert line("Plan  ====== ====== >----", "2 of 3 done") in rows
    assert any("> " in row and "pytest" in row for row in rows)
    assert rows[-4] == line("1 Steps  3 Rules")
    done = texts(drawn_rows(ALL["done"]))
    assert any("v " in row and "pytest" in row for row in done)
    assert text(timeline(ALL["done"])) == line("Timeline  -----?-?---x-?-?----v--")
    for name in ALL:
        for page in (None, *PAGES):
            rows = texts(drawn_rows(ALL[name], view=View(page=page, browsing=True)))
            assert not set("".join(rows)) & set("•✓✗◇─━┄›│○↑↓"), (name, page)


def contrast(first, second):
    def luminance(color):
        channels = [int(color[i : i + 2], 16) / 255 for i in (1, 3, 5)]
        linear = [c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4 for c in channels]
        return 0.2126 * linear[0] + 0.7152 * linear[1] + 0.0722 * linear[2]

    high, low = sorted((luminance(first), luminance(second)), reverse=True)
    return (high + 0.05) / (low + 0.05)


# The terminal's own background: the panel has none of its own.
GROUNDS = {False: ("#000000", "#1e1e1e", "#282c34"), True: ("#ffffff", "#f6f5f2")}


@pytest.mark.parametrize("full", [True, False])
@pytest.mark.parametrize("light", [False, True])
def test_the_panels_few_colours_read_on_a_dark_and_a_light_terminal(light, full):
    from gearfifth.terminal_style import panel_styles

    table = panel_styles(light, full)
    # Rules are softer than secondary text. Only outcomes and attention get other hues.
    assert set(table) == STYLES
    assert table["panel-title"] == "bold" and table["panel-state"].startswith("bold ")
    assert not any("bg:" in value or "underline" in value for value in table.values())
    colours = {value.split()[-1] for name, value in table.items() if name != "panel-title"}
    assert len(colours) == 6
    for ground in GROUNDS[light]:
        assert contrast(table["panel-rule"], ground) < contrast(table["panel-dim"], ground)
    for name, value in table.items():
        if name in ("panel-title", "panel-rule"):
            continue
        need = 3.0 if name == "panel-dim" else 4.5
        for ground in GROUNDS[light]:
            assert contrast(value.split()[-1], ground) >= need, (name, value, ground)


def test_every_style_the_panel_uses_is_in_the_dark_and_the_light_set():
    for light in (False, True):
        known = screen_styles(light=light)
        assert STYLES <= set(known)


# ---------------------------------------------------------------------- the window


class Size:
    def __init__(self, columns, rows=40):
        self.columns, self.rows = columns, rows


class StubApp:
    """What the panel asks of the application: its size, a redraw, the focus."""

    def __init__(self, columns):
        self.size = Size(columns)
        self.invalidated = 0
        self.output = self
        self.layout = self
        self.focused = None

    def get_size(self):
        return self.size

    def invalidate(self):
        self.invalidated += 1

    def has_focus(self, window):
        return self.focused is window

    def focus(self, window):
        self.focused = window


class CountingModel:
    """Fixture snapshots, counting how often the panel asks for one."""

    def __init__(self, activity):
        self.activity = activity
        self.snapshots = 0
        self.fed, self.keys, self.ticks, self.windows, self.job_rows = [], [], [], [], []
        self.watched, self.unwatched = [], []

    def snapshot(self, now_ms):
        self.snapshots += 1
        return self.activity

    def feed(self, envelope):
        self.fed.append(envelope)

    def key_pressed(self, ts_ms):
        self.keys.append(ts_ms)

    def tick(self, now_ms):
        self.ticks.append(now_ms)

    def set_context_window(self, window):
        self.windows.append(window)

    def jobs(self, rows):
        self.job_rows.append(rows)

    def watch(self, rule):
        self.watched.append(rule)
        return f"w{len(self.watched)}"

    def unwatch(self, watch_id):
        self.unwatched.append(watch_id)
        return True


class Result:
    def __init__(self, ok, words="", value=None):
        self.ok, self.words, self.value = ok, words, value


class Controls:
    """The runtime's side, as PanelControls gives it: every call answers at once."""

    def __init__(self, ok=True, words="Done.", facts=None):
        self.calls, self.ok, self.words, self.facts = [], ok, words, facts
        self.notify = None

    def __getattr__(self, name):
        if name.startswith("_"):
            raise AttributeError(name)

        def call(*args):
            self.calls.append((name, *args))
            if name == "agent_facts":
                return Result(True, "", self.facts)
            return Result(self.ok, self.words)

        return call


class Composer:
    def __init__(self):
        self.window, self.typed = object(), []
        self.buffer = self

    def insert_text(self, data):
        self.typed.append(data)


class ShownLines:
    def __init__(self):
        self.shown = []

    def show_line(self, line):
        self.shown.append(line)
        return True


def panel_for(activity, columns=160, controls=None, **options):
    from gearfifth.terminal_panel import ActivityPanel

    clock = [now(activity) / 1000]
    app, model = StubApp(columns), CountingModel(activity)
    composer = Composer()
    panel = ActivityPanel(
        app,
        model,
        ShownLines(),
        lambda: (composer.window, composer.buffer),
        clock=lambda: clock[0],
        **options,
    )
    panel.composer_stub = composer
    if controls is not None:
        panel.controls = controls
    return panel, app, model, clock


def press(panel, *keys):
    """Keys while the panel has the keyboard: each goes to the binding prompt_toolkit
    would pick (the most specific whose filter holds)."""
    from types import SimpleNamespace

    from prompt_toolkit.keys import Keys

    names = {"up": Keys.Up, "down": Keys.Down, "enter": Keys.ControlM, "escape": Keys.Escape}
    names |= {"f3": Keys.F3, "backspace": Keys.ControlH}
    for key in keys:
        panel.drawn(WIDTH, 40)
        name = names.get(key, key)
        found = [each for each in panel.keys.get_bindings_for_keys((name,)) if each.filter()]
        data = "" if key in names else key
        found[-1].handler(SimpleNamespace(data=data, key_sequence=[SimpleNamespace(key=name)]))


def tool_call(panel, seq, call_id, name, arguments):
    panel.feed(
        {
            "seq": seq,
            "ts_ms": 1,
            "kind": {
                "type": "tool_call_requested",
                "call": {"id": call_id, "name": name, "arguments": arguments},
            },
        }
    )


def test_ascii_divider_follows_keyboard_focus_independently_of_the_selected_row(monkeypatch):
    panel, app, _, _ = panel_for(ALL["mid_work"])
    width = terminal_panel.get_cwidth
    monkeypatch.setattr(
        terminal_panel, "get_cwidth", lambda text: 2 if text == "┃" else width(text)
    )
    divider = panel.box.children[0]
    assert divider.char() == "|" and divider.style() == terminal_panel.RULE
    assert panel.enter()
    chosen = panel.view.chosen
    assert divider.char() == "#" and divider.style() == terminal_panel.ACCENT
    app.layout.focus(panel.composer_stub.window)
    assert panel.view.browsing and panel.view.chosen == chosen
    assert divider.char() == "|" and divider.style() == terminal_panel.RULE


def test_the_panel_is_drawn_again_at_most_four_times_a_second():
    panel, app, model, clock = panel_for(ALL["mid_work"])
    panel.drawn(42, 40)
    for _ in range(5):
        clock[0] += 0.05
        panel.drawn(42, 40)
    assert model.snapshots == 1
    clock[0] += 0.05
    panel.drawn(42, 40)
    assert model.snapshots == 2
    # A new size, or a key in the panel, draws it at once.
    panel.drawn(42, 30)
    assert model.snapshots == 3


def test_the_tick_moves_timers_and_redraws_only_what_moves_or_changed():
    panel, app, model, clock = panel_for(
        replace(ALL["done"], away=None),
        context_window=lambda: 200_000,
    )
    panel.tick()
    assert model.windows == [200_000]
    assert model.ticks and app.invalidated == 0  # done: nothing moves
    panel.feed({"seq": 1, "ts_ms": 5, "kind": {"type": "user_message", "text": "hi"}})
    panel.tick()
    assert app.invalidated == 1  # what was fed shows at the next tick
    panel.drawn(42, 30)
    panel.tick()
    assert app.invalidated == 1
    live, app, model, clock = panel_for(ALL["mid_work"])
    live.tick()
    live.tick()
    assert app.invalidated == 2
    live.feed({"type": "assistant_delta", "text": "x"})
    assert model.fed[-1]["kind"] == {"type": "assistant_delta", "text": "x"}
    assert model.fed[-1]["ts_ms"] == int(clock[0] * 1000)


def test_it_shows_beside_from_120_columns_and_over_the_conversation_below_with_f2():
    panel, app, model, clock = panel_for(ALL["mid_work"], columns=120)
    assert panel.beside() and not panel.over()
    assert panel.conversation_columns() == 120 - 43
    panel.toggle()
    assert not panel.visible() and panel.conversation_columns() == 120
    panel.toggle()
    assert panel.beside()
    narrow, app, model, clock = panel_for(ALL["mid_work"], columns=119)
    assert not narrow.visible() and narrow.conversation_columns() == 119
    narrow.toggle()
    assert narrow.over() and narrow.conversation_columns() == 119
    assert narrow.close_overlay() and not narrow.visible()
    assert not narrow.close_overlay()


def test_the_status_line_item_says_what_the_hidden_panel_would_show_first():
    panel, app, model, clock = panel_for(ALL["away"], columns=100)
    assert "".join(part[1] for part in panel.status_item()) == "F2 needs you"
    calm = replace(ALL["mid_work"], unseen=4, needs_you=False)
    panel, app, model, clock = panel_for(calm, columns=100)
    assert "".join(part[1] for part in panel.status_item()) == "F2 activity · 4 new"


def test_f3_then_arrows_and_enter_open_a_page_and_esc_goes_back_one_level_at_a_time():
    panel, app, model, clock = panel_for(ALL["mid_work"])
    panel.drawn(WIDTH, 40)
    panel.enter()
    assert panel.view.browsing and app.focused is panel.window
    assert panel.chosen().key == "event:" + model.activity.timeline[-1].key
    press(panel, "up", "enter")
    assert panel.view.opened == panel.view.chosen
    press(panel, "escape", "2")
    assert panel.view.page is None and "Timelines unavailable" in panel.view.said
    press(panel, "3")
    assert panel.view.page == "rules"
    press(panel, "escape")
    assert panel.view.page is None and panel.view.browsing
    assert panel.chosen().kind == "step"
    press(panel, "v")
    assert panel.view.page == "track" and panel.view.chosen == "chapter:0"
    press(panel, "down", "enter")
    assert panel.view.opened == "chapter:1"
    press(panel, "escape")
    assert panel.view.opened is None and panel.view.page == "track"
    press(panel, "escape", "escape")
    assert not panel.view.browsing and app.focused is panel.composer_stub.window
    # The Esc that left is noted: a second within a second is dropped, once.
    clock[0] += 0.5
    assert panel.esc_dropped()
    assert not panel.esc_dropped()
    panel.enter()
    press(panel, "escape")
    clock[0] += 1.5
    assert not panel.esc_dropped()


def test_f3_leaves_at_once_and_a_typed_letter_goes_to_the_message_box():
    panel, app, model, clock = panel_for(ALL["mid_work"])
    panel.enter()
    press(panel, "v")
    assert panel.view.page == "track"
    press(panel, "f3")
    assert not panel.view.browsing and panel.view.page == "track"
    for letter in ("y", "s", "n"):
        panel.enter()
        press(panel, letter)
        assert not panel.view.browsing
    assert panel.composer_stub.typed == ["y", "s", "n"]
    # Leaving with F3 or a letter never drops the next Esc.
    assert not panel.esc_dropped()


def test_the_panel_never_takes_the_keys_while_a_question_waits():
    panel, app, model, clock = panel_for(ALL["needs_you"])
    panel.may_browse = lambda: False
    panel.enter()
    assert not panel.view.browsing
    drawn = panel.drawn(WIDTH, 40)
    click(panel, 10, find(drawn, "1 Steps"))
    assert not panel.view.browsing and panel.view.page is None


def test_the_letters_call_the_runtime_and_say_why_when_it_could_not():
    controls = Controls(ok=False, words="Nothing is held")
    panel, app, model, clock = panel_for(ALL["mid_work"], controls=controls)
    panel.enter()
    press(panel, "h")
    assert controls.calls == [("hold",)]
    assert panel.view.said == "Nothing is held"
    assert any("Nothing is held" in row for row in texts(panel.drawn(WIDTH, 40)))
    held, app, model, clock = panel_for(ALL["held"], controls=Controls())
    held.feed(
        {"seq": 30, "ts_ms": 1, "kind": {"type": "tool_finished", "result": {"call_id": "e2"}}}
    )
    held.enter()
    press(held, "h", ".")
    assert held.controls.calls == [("resume",), ("step",)]
    assert held.view.said == ""  # it worked: the card shows what changed
    press(held, "b")
    assert held.controls.calls[-1] == ("restore_plan", 30)


def test_a_note_is_written_in_a_one_line_field_and_sent_with_enter():
    controls = Controls()
    panel, app, model, clock = panel_for(ALL["mid_work"], controls=controls)
    panel.enter()
    press(panel, "v")
    panel.view.chosen = "step:s1"
    press(panel, "m")
    assert panel.view.field == ""
    press(panel, "k", "h", "x", "backspace", " ", "p", "enter")
    assert panel.view.field is None
    assert controls.calls == [("note", "0:38, Running pytest -q", "kh p", "next")]
    press(panel, "m", "w", "t")
    assert panel.view.field == "wt"
    press(panel, "escape")
    assert panel.view.field is None and len(controls.calls) == 1
    assert panel.view.browsing  # Esc only dropped the note


def test_p_opens_a_chooser_of_stop_points_for_the_chosen_step_and_adds_one():
    controls = Controls()
    panel, app, model, clock = panel_for(ALL["mid_work"], controls=controls)
    tool_call(panel, 7, "s1", "shell", {"command": "pytest -q"})
    panel.enter()
    press(panel, "v")
    panel.view.chosen = "step:s1"
    press(panel, "p")
    words = [option[0] for option in panel.view.chooser]
    assert words[:2] == ["before pytest -q runs again", "when pytest -q fails 2 times"]
    assert "before the next command" in words
    press(panel, "down", "enter")
    assert controls.calls == [("add_rule", "fails", "pytest -q", 2)]
    assert panel.view.chooser == () and panel.view.page == "track"
    # On an edit, the file's and its folder's.
    tool_call(panel, 8, "e1", "edit", {"path": "src/parser/names.py"})
    panel.view.chosen = "chapter:1"
    press(panel, "enter", "down", "p")
    words = [option[0] for option in panel.view.chooser]
    assert words[:2] == ["before any change to names.py", "before any change in src/parser/"]


def test_t_watches_the_chosen_step_in_the_model_and_enter_on_a_rule_turns_it_off():
    controls = Controls()
    panel, app, model, clock = panel_for(ALL["held"], controls=controls)
    tool_call(panel, 7, "s1", "shell", {"command": "pytest -q"})
    panel.enter()
    press(panel, "v")
    panel.view.chosen = "chapter:2"
    press(panel, "enter", "down", "t")
    assert [option[0] for option in panel.view.chooser] == [
        "pytest -q passes",
        "pytest -q fails",
        "pytest -q ends",
        "pytest -q runs longer than usual",
    ]
    rows = texts(panel.drawn(WIDTH, 40))
    assert line("Watches · notify only") in rows
    press(panel, "enter")
    assert model.watched == [
        {"kind": "watch", "subject": "pytest -q", "action": "tell", "value": "passes"}
    ]
    assert panel.view.chooser == () and controls.calls == []
    press(panel, "3")
    assert panel.view.page == "rules"
    panel.view.chosen = "rule:r1"
    press(panel, "enter")
    assert controls.calls == [("toggle_rule", "r1")]
    # A file: read or changed.
    panel, app, model, clock = panel_for(ALL["mid_work"], controls=controls)
    tool_call(panel, 8, "e1", "edit", {"path": "src/parser/names.py"})
    panel.enter()
    press(panel, "v")
    panel.view.chosen = "chapter:1"
    press(panel, "enter", "down", "t")
    assert [option[0] for option in panel.view.chooser] == [
        "names.py is read or changed",
        "names.py is read",
        "names.py changes",
    ]
    # Enter on a watch asks before ending it.
    watching, app, model, clock = panel_for(ALL["watch_fired"], controls=Controls())
    watching.enter()
    press(watching, "3")
    watching.view.chosen = "rule:w1"
    press(watching, "enter")
    assert not model.unwatched
    press(watching, "down", "enter")
    assert model.unwatched == ["w1"] and watching.controls.calls == []


def test_delete_a_selected_rule_defaults_to_keep_and_requires_explicit_removal():
    controls = Controls()
    panel, *_ = panel_for(ALL["held"], controls=controls)
    panel.enter()
    press(panel, "3", "d")
    assert panel.view.chosen == "keep-rule"
    confirmation = "".join(texts(panel.drawn(WIDTH, 24)))
    assert "Remove this rule?" in confirmation and "will stay paused" in confirmation
    press(panel, "enter", "d", "down", "escape")
    assert panel.view.chosen == "rule:r1" and not controls.calls
    press(panel, "d", "down", "enter")
    assert controls.calls == [("remove_rule", "r1")]
    assert panel.view.opened is None


def test_fence_in_stop_points_uses_the_boundary_below_the_selected_action():
    controls = Controls()
    panel, *_ = panel_for(ALL["mid_work"], controls=controls)
    panel.enter()
    press(panel, "3", "p")
    rows = texts(panel.drawn(WIDTH, 40))
    assert line("Fence · pause at this level or higher") in rows
    assert "Fence  not set" not in "".join(rows)
    press(panel, *(["down"] * (len(panel.view.chooser) - 1)), "enter")
    assert controls.calls == [("add_rule", "fence", "outside", None)]


def test_custom_rule_keyboard_field_owns_shortcuts_and_saves_explicitly():
    controls = Controls()
    calls = []

    def add_rule(*args, **kwargs):
        calls.append((args, kwargs))
        return Result(True)

    controls.add_rule = add_rule
    panel, *_ = panel_for(ALL["mid_work"], controls=controls)
    panel.enter()
    press(panel, "3", "down", "enter", "enter", "down", "down", "down", "enter")
    press(panel, "enter", *"pytest -q 13", "enter", "down", "enter", "backspace", "0", "enter")
    press(panel, "down", "enter")
    assert not calls and "Failures must" in "".join(texts(panel.drawn(WIDTH, 40)))
    press(panel, "up", "enter", "backspace", "4", "enter", "down", "enter")
    assert calls == [(("consecutive_fails", "pytest -q 13", 4), {"action": "hold"})]
    assert panel.view.rule_draft is None and not panel.view.search_query


def test_custom_rule_can_cancel_edit_then_save_a_file_watch():
    panel, _, model, _ = panel_for(ALL["mid_work"], controls=Controls())
    panel.enter()
    press(panel, "3", "down", "enter", "down", "enter", *"src/a.py", "enter")
    press(panel, "enter", "w", "escape", "down", "enter", "down", "enter")
    assert model.watched == [
        {"kind": "watch", "action": "tell", "subject": "src/a.py", "value": "changed"}
    ]
    assert panel.view.rule_draft is None
    press(panel, "enter", "enter", "escape", "escape")
    assert panel.view.page == "rules" and panel.view.rule_draft is None


def test_activity_navigation_does_not_poll_for_agent_details():
    controls = Controls()
    panel, app, model, clock = panel_for(ALL["mid_work"], controls=controls)
    panel.enter()
    for key in ("1", "v", "2", "3"):
        press(panel, key)
        clock[0] += 6
        panel.tick()
        assert "Agent details" not in "".join(texts(panel.drawn(WIDTH, 40)))
    assert not controls.calls


def test_export_writes_the_tasks_record_and_says_where():
    controls = Controls(words="Saved this task's record: /x/task.md")
    panel, app, model, clock = panel_for(ALL["done"], controls=controls)
    panel.feed({"seq": 41, "ts_ms": 1, "kind": {"type": "user_message", "text": "go"}})
    panel.enter()
    panel.open_page("track", "history")
    panel.view.chosen = "export"
    press(panel, "enter")
    assert controls.calls == [("export_task", 41)]
    assert panel.view.said == "Saved this task's record: /x/task.md"


def test_a_note_that_fails_later_shows_in_the_quiet_row():
    controls = Controls()
    panel, app, model, clock = panel_for(ALL["mid_work"], controls=controls)
    controls.notify(Result(False, "The session is not open"))
    assert panel.view.said == "The session is not open"


def mouse(panel, kind, x, y):
    from prompt_toolkit.data_structures import Point
    from prompt_toolkit.mouse_events import MouseButton, MouseEvent, MouseEventType

    kinds = {
        "down": (MouseEventType.MOUSE_DOWN, MouseButton.LEFT),
        "up": (MouseEventType.MOUSE_UP, MouseButton.LEFT),
        "wheel": (MouseEventType.SCROLL_DOWN, MouseButton.NONE),
    }
    event_type, button = kinds[kind]
    event = MouseEvent(Point(x=x, y=y), event_type, button, frozenset())
    return panel.control.mouse_handler(event)


def click(panel, x, y):
    mouse(panel, "down", x, y)
    return mouse(panel, "up", x, y)


def test_a_click_acts_on_release_only_over_the_target_it_pressed():
    panel, app, model, clock = panel_for(ALL["mid_work"], controls=Controls())
    drawn = panel.drawn(WIDTH, 40)
    nav = find(drawn, "1 Steps")
    track, rules = (cells_of(drawn.rows[nav], name)[0] for name in ("Steps", "Rules"))
    mouse(panel, "down", track, nav)
    mouse(panel, "up", rules, nav)
    assert panel.view.page is None
    mouse(panel, "up", track, nav)  # a release with no press of its own
    assert panel.view.page is None
    click(panel, rules, nav)
    assert panel.view.page == "rules" and panel.view.browsing
    drawn = panel.drawn(WIDTH, 40)
    footer = len(drawn.rows) - 2
    click(panel, cells_of(drawn.rows[footer], "Esc back")[0], footer)
    assert panel.view.page is None
    assert click(panel, 5, 0) is NotImplemented  # no target there


def test_a_click_on_a_step_goes_to_it_in_the_conversation():
    panel, app, model, clock = panel_for(ALL["mid_work"])
    panel.lines["s1"] = "the run's line"
    panel.enter()
    press(panel, "v")
    drawn = panel.drawn(WIDTH, 40)
    click(panel, 12, find(drawn, "0:38 Running pytest -q"))
    assert panel.conversation.shown == ["the run's line"]


def test_the_held_cards_words_and_the_wheel():
    controls = Controls()
    panel, app, model, clock = panel_for(ALL["held"], controls=controls)
    drawn = panel.drawn(WIDTH, 40)
    words = find(drawn, "go on · one step")
    click(panel, cells_of(drawn.rows[words], "one step")[0] + 1, words)
    assert controls.calls == [("step",)]
    panel.enter()
    press(panel, "v")
    assert panel.view.chosen == "chapter:0"
    mouse(panel, "wheel", 5, 5)
    assert panel.view.chosen == "row:open"


def test_a_resize_that_hides_the_panel_gives_the_keys_back():
    panel, app, model, clock = panel_for(ALL["mid_work"])
    panel.enter()
    app.size.columns = 100
    panel.tick()
    assert not panel.view.browsing


def test_what_was_fed_is_drawn_even_when_the_tick_comes_soon_after_a_drawing():
    panel, app, model, clock = panel_for(replace(ALL["done"], away=None))
    panel.drawn(WIDTH, 40)
    panel.feed({"seq": 1, "ts_ms": 5, "kind": {"type": "user_message", "text": "hi"}})
    clock[0] += 0.05
    panel.tick()
    assert app.invalidated == 1
    clock[0] += 0.05
    panel.tick()
    assert app.invalidated == 2  # not drawn yet: still dirty
    clock[0] += 0.3
    panel.drawn(WIDTH, 40)
    panel.tick()
    assert app.invalidated == 2
