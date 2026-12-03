"""Live controls in an individual Activity timeline inspector."""

import json
from dataclasses import replace

from test_terminal_interactive import PtyClient
from test_terminal_panel import ALL, WIDTH, Controls, panel_for, press, texts
from test_terminal_panel_screen import DOWN, ESC, F3, PANEL, SLOW_DRIVER, click
from test_terminal_timeline_browse import panel_text

from gearfifth.activity import Hold, TaskRow
from gearfifth.activity_timeline import TimelineStep


class Scoped(Controls):
    def __init__(self):
        super().__init__()
        self.live = True
        self.pending = False
        self.jobs = set()

    def can_control_task(self, seq, session):
        return self.live and (seq, session) == (10, "this-session")

    def owns_job(self, job, call, session):
        return (job, call, session) in self.jobs

    def hold_requested(self, seq, session):
        return self.can_control_task(seq, session) and self.pending


def setup_panel(*steps, **changes):
    controls = Scoped()
    activity = replace(ALL["mid_work"], timeline=steps, **changes)
    panel, app, model, clock = panel_for(activity, controls=controls)
    panel._session_id, panel.task_seq = "this-session", 10
    panel.drawn(WIDTH, 38)
    panel.enter()
    opened = "event:" + steps[-1].key
    panel.act(("open", opened))
    return panel, controls, model, clock


def action_row(panel, verb):
    return next(
        choice for choice in panel.last.choices if choice.action[:2] == ("step-control", verb)
    )


def choose(panel, verb):
    choice = action_row(panel, verb)
    panel.click(("press", choice.key, choice.action))


def labels(panel):
    return "\n".join(texts(panel.last))


def test_selected_steps_steer_the_exact_task_and_confirmation_defaults_to_keep():
    first, second = (
        TimelineStep(
            f"task:10:call:{seq}", 1250, "read", f"Read {name}", seq, ("reused",), running=True
        )
        for seq, name in ((11, "first.txt"), (12, "second.txt"))
    )
    panel, controls, model, clock = setup_panel(first, second)
    assert "Hold before next step" in labels(panel) and "Stop task" in labels(panel)
    previous_hold = action_row(panel, "hold").action
    choose(panel, "hold")
    assert controls.calls == [("control_step", "hold", 10, "this-session")]
    controls.pending = True
    clock[0] += 1
    panel.drawn(WIDTH, 38)
    assert "Hold requested" in labels(panel) and "Hold before next step" not in labels(panel)
    panel.act(previous_hold)
    assert len(controls.calls) == 1

    controls.pending = False
    model.activity = replace(model.activity, hold=Hold("held", seq=16))
    panel.snapshot(refresh=True)
    clock[0] += 1
    panel.drawn(WIDTH, 38)
    assert "Run one step" in labels(panel) and "Resume task" in labels(panel)
    assert "Hold before next step" not in labels(panel)
    choose(panel, "step")
    choose(panel, "resume")
    assert controls.calls[-2:] == [
        ("control_step", op, 10, "this-session", 16) for op in ("step", "resume")
    ]
    old_release = action_row(panel, "resume").action
    model.activity = replace(model.activity, hold=Hold("held", seq=17))
    panel.snapshot(refresh=True)
    before = list(controls.calls)
    panel.act(old_release)
    assert controls.calls == before

    choose(panel, "stop-task")
    confirm = action_row(panel, "confirm-stop-task").action
    assert "Yes, stop this task" in labels(panel)
    press(panel, "s", "m", "1", "n")
    assert not panel.view.confirming and panel.view.browsing
    assert panel.composer_stub.typed == [] and panel.view.field is None
    choose(panel, "stop-task")
    press(panel, "enter")
    assert all(name != "stop_task" for name, *_ in controls.calls)
    panel.act(confirm)
    assert all(name != "stop_task" for name, *_ in controls.calls)
    choose(panel, "stop-task")
    press(panel, "down", "enter")
    assert controls.calls[-1] == ("stop_task", 10, "this-session")

    panel.act(("open", "event:" + first.key))
    choose(panel, "note")
    assert "first.txt" in panel.view.note_target
    panel.view.field = "Check the version"
    panel.act(("send",))
    assert controls.calls[-1] == (
        "note_step",
        10,
        "this-session",
        "0:01.250, Read first.txt (event 11)",
        "Check the version",
    )
    choose(panel, "note")
    panel.view.field = "Only for the first task"
    panel.feed({"seq": 20, "kind": {"type": "user_message", "text": "New task"}})
    sent = list(controls.calls)
    panel.act(("send",))
    assert controls.calls == sent
    assert panel.view.field == "Only for the first task"


def test_background_stop_requires_a_live_owned_receipt_and_current_open_inspector():
    job = TimelineStep(
        "task:10:job:first",
        1,
        "run",
        "Background job · sleep",
        None,
        ("launch",),
        running=True,
        right="running",
        job_id="job-123456789012",
    )
    archived = TaskRow("Old task", 1, 0, 0, 0, "done", 1, timeline=(job,))
    panel, controls, model, clock = setup_panel(job, task_ended_ms=12345, earlier=(archived,))
    assert "Stop job" not in labels(panel)
    controls.jobs.add((job.job_id, "launch", "this-session"))
    clock[0] += 1
    panel.drawn(WIDTH, 38)
    assert "Stop job" in labels(panel) and "Stop task" not in labels(panel)
    for height in (12, 16, 24):
        panel.drawn(WIDTH, height)
        choose(panel, "stop-job")
        assert "Keep job running" in labels(panel) and "Yes, stop this job" in labels(panel)
        press(panel, "escape")
    choose(panel, "stop-job")
    assert panel.view.chosen.endswith("/keep")
    confirm = action_row(panel, "confirm-stop-job").action
    panel.may_browse = lambda: False
    panel.click(("press", action_row(panel, "confirm-stop-job").key, confirm))
    assert not controls.calls
    panel.may_browse = lambda: True
    press(panel, "escape")
    assert not panel.view.confirming and panel.view.opened
    choose(panel, "stop-job")
    model.activity = replace(
        model.activity, timeline=(replace(job, running=False, right="exit 0"),)
    )
    panel.snapshot(refresh=True)
    panel.act(confirm)
    assert not controls.calls

    model.activity = replace(model.activity, timeline=(job,))
    panel.snapshot(refresh=True)
    clock[0] += 1
    panel.drawn(WIDTH, 38)
    choose(panel, "stop-job")
    press(panel, "y")
    assert controls.calls == [("stop_job", job.job_id, "launch", "this-session")]
    panel.open_page("session")
    panel.open_past(0)
    panel.act(("open", "event:" + job.key))
    assert "Stop job" not in labels(panel)
    panel.act(confirm)
    assert len(controls.calls) == 1


def test_job_script_name_fits_the_normal_panel_and_its_launch_uses_the_exact_receipt():
    class ChatLine:
        pass

    job = TimelineStep(
        "task:10:job:receipt",
        1250,
        "run",
        "Background job · render_preview.py",
        None,
        ("reused",),
        job_id="job-123456789012",
        job_launch_seq=12,
        right="exit 0",
    )
    panel, _, _, _ = setup_panel(job, task_ended_ms=12345)
    assert "Job · render_preview.py" in labels(panel)
    panel.drawn(64, 30)
    assert "Background job · render_preview.py" in labels(panel)
    panel.drawn(26, 30)
    assert "render_preview.py" in labels(panel)
    panel.drawn(WIDTH, 30)
    assert "Show launch in chat" in labels(panel) and "Stop job" not in labels(panel)
    launch = ChatLine()
    panel.result_lines[12] = launch
    panel.lines["reused"] = ChatLine()
    choice = next(c for c in panel.last.choices if c.key.endswith("/chat"))
    assert choice.action == ("jump", ("reused",), 12)
    panel.click(("press", choice.key, choice.action))
    assert panel.conversation.shown == [launch]


def journal(client):
    path = next((client.home / ".gearfifth" / "sessions").glob("*.jsonl"))
    return [json.loads(line)["kind"] for line in path.read_text().splitlines()]


def click_panel(client, label):
    client.until_condition(lambda: any(label in row[-PANEL:] for row in client.screen()))
    y, row = next((y, row) for y, row in enumerate(client.screen()) if label in row[-PANEL:])
    click(client, row.rindex(label), y)


HOLD_DRIVER = r"""
import asyncio
import sys
from pathlib import Path
import gearfifth.cli as cli
from gearfifth.providers.scripted import ScriptedProvider, text_reply, tool_reply

class Files(ScriptedProvider):
    async def stream(self, request, cancel=None):
        if self.remaining() == 4:
            Path('waiting.fixture').touch()
            while not Path('continue.fixture').exists():
                await asyncio.sleep(.02)
        async for event in super().stream(request, cancel):
            yield event

files = ('alpha.txt', 'beta.txt', 'gamma.txt', 'delta.txt')
for name in files:
    Path(name).write_text(name)
provider = Files([*(tool_reply(name, 'read', {'path': name}) for name in files), text_reply('LIVE_DONE')])
cli.create_provider = lambda *args, **kwargs: provider
sys.argv = ['gearfifth', '--mode', 'build', '--model', 'fixture', '--auto']
cli.main()
"""


def test_step_note_and_hold_one_step_resume_work_in_the_terminal(tmp_path):
    columns = 160
    client = PtyClient(tmp_path, driver=HOLD_DRIVER)
    try:
        client.resize(columns, 46)
        client.until("Tab mode")
        client.send("Read the files\r")
        client.until_condition(lambda: (client.project / "waiting.fixture").exists())
        client.send("unsent draft")
        click_panel(client, "Read alpha.txt")
        click_panel(client, "Note about this step")
        client.send("Check that copy again\r")
        client.until_condition(
            lambda: any(
                row.get("type") == "user_steering"
                and "Read alpha.txt" in row.get("text", "")
                and "Check that copy again" in row["text"]
                for row in journal(client)
            )
        )
        click_panel(client, "Task started")
        click_panel(client, "Hold before next step")
        client.until_condition(lambda: "Hold requested" in panel_text(client, columns))
        assert "Hold before next step" not in panel_text(client, columns)
        assert not any(row["type"] == "task_held" for row in journal(client))
        (client.project / "continue.fixture").touch()
        client.until_condition(lambda: "Time on hold" in panel_text(client, columns))
        click_panel(client, "Run one step")
        # Wait for the second hold to be drawn. Its Resume button belongs to a
        # different journal receipt than the first, even at the same coordinates.
        client.until_condition(lambda: panel_text(client, columns).count("Task put on hold") == 2)
        click_panel(client, "Resume task")
        client.until("LIVE_DONE", timeout=10)
        client.send(F3 + "!")
        client.until_condition(lambda: any("unsent draft!" in row for row in client.screen()))
        assert [row["how"] for row in journal(client) if row.get("type") == "task_resumed"] == [
            "one_step",
            "go_on",
        ]
    finally:
        client.close()


def test_stop_active_task_requires_keyboard_confirmation_and_keeps_the_draft(tmp_path):
    columns = 160
    client = PtyClient(tmp_path)
    try:
        client.resize(columns, 40)
        client.until("Tab mode")
        client.send("slow job\r")
        client.until("STREAM_READY")
        client.send("existing draft")
        click_panel(client, "Task started")
        click_panel(client, "Stop task")
        client.until_condition(lambda: "Keep task running" in panel_text(client, columns))
        client.send(ESC)
        client.until_condition(lambda: "Keep task running" not in panel_text(client, columns))
        assert not any(row.get("type") == "turn_ended" for row in journal(client))
        click_panel(client, "Stop task")
        client.until_condition(lambda: "Yes, stop this task" in panel_text(client, columns))
        client.send(DOWN + "\r")
        client.until_condition(
            lambda: any(
                row.get("type") == "turn_ended" and row.get("stop") == "cancelled"
                for row in journal(client)
            )
        )
        client.send(F3 + "!")
        client.until_condition(lambda: any("existing draft!" in row for row in client.screen()))
    finally:
        client.close()


def test_long_command_keeps_its_pending_and_reached_hold_in_the_same_inspector(tmp_path):
    columns = 148
    client = PtyClient(tmp_path, driver=SLOW_DRIVER.replace("sleep 2;", "sleep 4;"))
    try:
        client.resize(columns, 36)
        client.until("Tab mode")
        client.send("Run the command\r")
        click_panel(client, "Command started")
        click_panel(client, "Hold before next step")
        client.until_condition(lambda: "Hold requested" in panel_text(client, columns))
        assert "Hold before next step" not in panel_text(client, columns)
        assert not any(row["type"] == "task_held" for row in journal(client))
        client.until_condition(lambda: "Run one step" in panel_text(client, columns), timeout=10)
        assert "Ran sleep" in panel_text(client, columns)
        click_panel(client, "Resume task")
        client.until("SLOW_DONE", timeout=10)
    finally:
        client.close()
