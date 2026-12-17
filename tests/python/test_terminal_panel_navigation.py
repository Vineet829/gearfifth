"""Exercise the timeline through the same keys and mouse reports as a terminal."""

import json
import re
from dataclasses import replace

import pytest
from test_terminal_interactive import PtyClient, message_box
from test_terminal_panel import ALL, WIDTH, panel_for
from test_terminal_panel_screen import (
    ASK_DRIVER,
    ESC,
    F2,
    MANY_DRIVER,
    PANEL,
    SLOW_DRIVER,
    click,
    panel_text,
    started,
    wheel,
)
from test_terminal_screen import box_open, decline, displayed, status_row

from gearfifth.activity_timeline import TimelineStep

CTRL_G = "\x07"
HOME, END, PGDN = "\x1b[H", "\x1b[F", "\x1b[6~"


def timeline_range(client):
    for row in client.screen():
        part = row[-PANEL:]
        if "Find" in part:
            match = re.search(r"(\d+)–(\d+) of (\d+)", part)
            if match:
                return tuple(map(int, match.groups()))
    return ()


def test_browsing_history_and_clicking_back_into_a_draft(tmp_path):
    columns = 140
    client = PtyClient(tmp_path, driver=MANY_DRIVER)
    try:
        client.resize(columns, 24)
        client.until("Tab mode")
        client.send("Write the files\r")
        client.until("MANY_DONE", timeout=20)
        client.until_condition(
            lambda: "Task completed" in displayed(client) and timeline_range(client)
        )
        last_view = timeline_range(client)
        assert last_view[0] > 1 and last_view[1] == last_view[2]

        client.send("draft")
        wheel(client, columns, 8, up=True)
        client.until_condition(lambda: timeline_range(client)[0] < last_view[0])
        client.send("X")
        client.until("build › draftX")
        y, row = next(
            (n, row)
            for n, row in enumerate(client.screen())
            if "Find" in row and "latest" in row.lower()
        )
        assert "Summary" in row
        click(client, row.lower().index("latest"), y)
        client.until_condition(lambda: timeline_range(client) == last_view)
        assert "Esc back" not in displayed(client)

        client.send(CTRL_G)
        client.until("Esc back")
        client.send(HOME)
        client.until_condition(lambda: timeline_range(client)[0] == 1)
        client.send(PGDN)
        client.until_condition(lambda: timeline_range(client)[0] > 1)
        client.send(END)
        client.until_condition(lambda: timeline_range(client) == last_view)
        assert "latest" not in panel_text(client, columns).lower()

        click(client, columns - 4, message_box(client.screen()).message)
        client.send("2")
        client.until("build › draftX2")
        assert "Esc back" not in displayed(client)
    finally:
        client.close()


def test_narrow_terminal_opens_and_closes_the_timeline_with_the_draft_intact(tmp_path):
    client = started(tmp_path, 100)
    try:
        client.until("Ctrl-G timeline")
        client.send("almost ready" + CTRL_G)
        client.until("Esc back")
        client.until_condition(lambda: "Ctrl-G back to chat" in status_row(client))
        assert "/ commands" not in status_row(client) and "new line" not in status_row(client)
        client.send(ESC)
        client.until_condition(lambda: "Esc back" not in displayed(client))
        assert "back to chat" not in status_row(client)
        client.send("!")
        client.until("build › almost ready!")
    finally:
        client.close()


@pytest.mark.parametrize(
    ("columns", "mouse"), [(84, True), (154, False)], ids=["mouse", "keyboard"]
)
def test_open_timelines_from_the_composer_and_finish_the_same_draft(tmp_path, columns, mouse):
    client = PtyClient(tmp_path)
    try:
        client.resize(columns)
        client.until("Tab mode")
        client.send("Draft for Main\x0aleft right" + "\x1b[D" * 5)
        client.until_condition(lambda: "left right" in displayed(client))
        rows = client.screen()
        top = message_box(rows).top
        assert "Timelines" in rows[top] and "Ctrl-\\" in rows[top]
        if mouse:
            click(client, rows[top].index("Timelines"), top)
        else:
            client.send("\x1c")  # Ctrl-\
        client.until_condition(
            lambda: (
                "Starting workspace" in displayed(client) and "back to chat" in status_row(client)
            )
        )
        client.send("l")
        client.until_condition(lambda: "Latest checkpoint" in displayed(client))
        client.send(CTRL_G)
        client.until_condition(lambda: "back to chat" not in status_row(client))
        # Graph shortcuts are ordinary letters again, at the original cursor.
        client.send("ctl\r")
        client.until("NEXT_TASK_COMPLETED")
        requests = (client.project / "requests.jsonl").read_text().splitlines()
        assert len(requests) == 1
        assert json.loads(requests[0])["messages"][-1]["content"] == [
            {"type": "text", "text": "Draft for Main\nleft ctlright"}
        ]
    finally:
        client.close()


def test_running_footer_names_the_actual_escape_action_and_the_loading_dots_stay_quiet(tmp_path):
    client = PtyClient(tmp_path)
    try:
        client.resize(140, 28)
        client.until("Tab mode")
        client.send("slow\r")
        client.until("STREAM_READY")

        def activity_caption():
            return next(
                (row for row in client.screen() if re.match(r"^  [·∙•]{3}  .* · \d+s", row)), ""
            )

        client.until_condition(lambda: activity_caption() and "Esc stop" in status_row(client))
        assert "Esc" not in activity_caption()
        client.send("keep my draft" + CTRL_G)
        client.until_condition(lambda: "Ctrl-G back to chat" in status_row(client))
        assert "Esc stop" not in status_row(client)
        assert "Esc back" in displayed(client)

        client.resize(140, 18)
        client.until_condition(lambda: len(client.screen()) == 18 and activity_caption())
        assert "Esc" not in activity_caption()
        client.send(CTRL_G)
        client.until_condition(lambda: "Esc stop" in status_row(client))
        assert "keep my draft" in displayed(client)

        client.resize(90, 18)
        client.until_condition(
            lambda: len(client.screen()[0]) == 90 and "Esc stop" in status_row(client)
        )
        client.send(CTRL_G)
        client.until_condition(lambda: "Esc back" in displayed(client) and activity_caption())
        client.send(CTRL_G)
        client.until_condition(lambda: "Ctrl-G back to chat" not in status_row(client))
        client.until_condition(lambda: "Esc close timeline" in status_row(client))
        assert "Esc" not in activity_caption()
        client.send(ESC)
        client.until_condition(lambda: "Esc stop" in status_row(client))
        assert "keep my draft" in displayed(client)
        assert "cancelled" not in displayed(client)
        client.send("!")
        client.until("keep my draft!")
        client.send(ESC)
        client.until("cancelled")
        assert "keep my draft!" in displayed(client)
    finally:
        client.close()


def test_scrolled_history_stays_put_across_events_and_a_new_task_follows_again():
    rows = tuple(TimelineStep(str(n), n, "think", f"Event {n}", n) for n in range(40))
    panel, _, model, clock = panel_for(replace(ALL["mid_work"], timeline=rows[:20]))
    panel.drawn(WIDTH, 17)
    panel.wheel(-1)
    where = panel.view.top, panel.view.chosen
    assert not panel.view.follow and not panel.browsing()

    model.activity = replace(model.activity, timeline=rows[:30])
    clock[0] += 1
    panel.drawn(WIDTH, 17)
    assert (panel.view.top, panel.view.chosen) == where
    panel.enter()
    panel.edge("last")
    assert panel.view.follow and panel.view.chosen == "event:29"
    model.activity = replace(model.activity, timeline=rows)
    clock[0] += 1
    panel.drawn(WIDTH, 17)
    assert panel.view.chosen == "event:39"

    panel.leave()
    panel.wheel(-1)
    panel.feed({"type": "user_message", "text": "Another task"})
    assert panel.view.follow and panel.view.chosen is None


def test_double_escape_closes_a_narrow_overlay_without_stopping_the_task(tmp_path):
    client = PtyClient(tmp_path, driver=SLOW_DRIVER)
    try:
        client.resize(95, 25)
        client.until("Tab mode")
        client.send("Run it\r")
        client.until("sleep 2")
        client.send(F2)
        client.until("F2 close")
        client.until_condition(lambda: "Esc close timeline" in status_row(client))
        client.send(ESC)
        client.until_condition(lambda: "F2 close" not in displayed(client))
        client.send(ESC)
        client.until("SLOW_DONE", timeout=10)
        assert "Command stopped" not in displayed(client)
    finally:
        client.close()


def test_focus_shortcut_and_panel_click_leave_an_approval_waiting(tmp_path):
    columns = 140
    client = PtyClient(tmp_path, driver=ASK_DRIVER)
    try:
        client.resize(columns, 34)
        client.until("Tab mode")
        client.send("Fix the value\r")
        question = "Make this change to value.txt?"
        box_open(client, question)
        client.send(CTRL_G + "\x1c")  # Activity and Timelines shortcuts.
        rows = client.screen()
        tabs = next(i for i, row in enumerate(rows) if "Steps  Timelines  Rules" in row[-PANEL:])
        click(client, columns - PANEL + 3, tabs)
        # Each report gets a round trip through the real key processor.
        box_open(client, question)
        assert "Esc back" not in displayed(client)
        decline(client)
        client.until("ASK_DONE", timeout=15)
        assert (client.project / "value.txt").read_text() == "broken"
    finally:
        client.close()
