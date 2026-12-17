"""The panel switches sessions through an idle prompt and checks out saved files off-loop."""

import asyncio
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest
from prompt_toolkit.buffer import Buffer
from prompt_toolkit.document import Document

from gearfifth.panel_controls import PanelControls
from gearfifth.session import Session
from gearfifth.terminal import Terminal
from gearfifth.timelines import TimelineRecorder


@pytest.fixture
def live(tmp_path):
    workspace = tmp_path / "project"
    workspace.mkdir()
    (workspace / "example.txt").write_text("first version")
    with Session(tmp_path / "sessions", "main") as session:
        session.append(
            {
                "type": "session_started",
                "workspace": str(workspace),
                "model": {},
                "mode": "build",
                "approval": "always",
                "enforcement": {"kind": "host"},
                "limits": {},
                "instructions": [],
                "gearfifth_version": "test",
            }
        )
        recorder = TimelineRecorder(session, workspace)
        runtime = SimpleNamespace(
            _closed=False, session=session, agent=SimpleNamespace(timelines=recorder), busy=False
        )
        runtime.task_running = lambda: runtime.busy
        terminal = Terminal(tmp_path, "build")
        terminal.screen = SimpleNamespace(
            panel=SimpleNamespace(session_id=session.id), wait=lambda f: f
        )
        terminal.session = SimpleNamespace(
            default_buffer=Buffer(document=Document("A draft for later", 4)),
            app=SimpleNamespace(invalidate=lambda: None),
        )
        terminal.output = SimpleNamespace(user_message=lambda text: None)
        notes = []
        controls = PanelControls(runtime, SimpleNamespace(terminal=terminal), notify=notes.append)
        yield SimpleNamespace(
            workspace=workspace,
            runtime=runtime,
            recorder=recorder,
            index=recorder.index,
            terminal=terminal,
            controls=controls,
            notes=notes,
        )


async def loaded(live):
    live.controls.timeline_graph()
    await asyncio.gather(*tuple(live.controls._tasks))
    return live.notes[-1].value


async def idle_prompt(terminal):
    task = asyncio.create_task(terminal.prompt())
    await asyncio.sleep(0)
    assert terminal._waiting_for_prompt
    return task


async def test_one_async_read_returns_a_cache_notifies_only_on_change_and_recovers(
    live, monkeypatch
):
    loop_thread = threading.get_ident()
    calls, start, release = [], threading.Event(), threading.Event()
    read = live.index.graph

    def graph(session_id):
        calls.append(threading.get_ident())
        start.set()
        assert release.wait(5)
        return read(session_id)

    monkeypatch.setattr(live.index, "graph", graph)
    assert live.controls.timeline_graph() is None
    assert live.controls.timeline_graph() is None
    assert await asyncio.to_thread(start.wait, 5)
    assert live.controls.timeline_graph() is None and len(calls) == 1
    release.set()
    await asyncio.gather(*tuple(live.controls._tasks))
    first = live.notes[-1]
    assert first.ok and first.value["current"] == "main" and len(first.value["nodes"]) == 1
    assert live.controls.timeline_graph() is first
    await asyncio.gather(*tuple(live.controls._tasks))
    assert len(calls) == 2 and loop_thread not in calls and live.notes == [first]

    def fail(session_id):
        raise OSError("read failed")

    monkeypatch.setattr(live.index, "graph", fail)
    assert live.controls.timeline_graph() is first
    await asyncio.gather(*tuple(live.controls._tasks))
    assert not live.notes[-1].ok
    monkeypatch.setattr(live.index, "graph", read)
    await loaded(live)
    assert live.notes[-1] == first


async def test_fork_parks_without_checkout_and_open_uses_the_saved_files_and_keeps_the_draft(live):
    graph = await loaded(live)
    point = graph["nodes"][0]["id"]
    (live.workspace / "example.txt").write_text("change in main")
    fork = await live.controls.fork_timeline(point)
    assert fork.ok
    child = live.index.branch(fork.value)
    path = Path(child["workspace"])
    assert child["head"] == child["base"] == point and not path.exists()

    prompt = await idle_prompt(live.terminal)
    buffer = live.terminal.session.default_buffer
    before = buffer.document
    opened = await live.controls.open_timeline(fork.value)
    assert opened.ok and await prompt == "/resume " + fork.value
    assert (path / "example.txt").read_text() == "first version"
    assert (live.workspace / "example.txt").read_text() == "change in main"
    assert buffer.document == before and buffer.cursor_position == 4


async def test_switch_requires_an_idle_prompt_and_a_target_in_the_current_family(live):
    graph = await loaded(live)
    point = graph["nodes"][0]["id"]
    assert not (await live.controls.fork_timeline(point, switch=True)).ok
    prompt = await idle_prompt(live.terminal)
    live.runtime.busy = True
    assert not (await live.controls.fork_timeline(point, switch=True)).ok
    assert len(live.index.graph("main")["heads"]) == 1
    live.runtime.busy = False
    live.index.register("unrelated", live.workspace)
    assert "this timeline graph" in (await live.controls.open_timeline("unrelated")).words
    assert not (await live.controls.open_timeline("wrong\n/exit")).ok
    assert not (await live.controls.fork_timeline("unrelated:1")).ok
    rewind = await live.controls.fork_timeline(point, switch=True)
    assert rewind.ok and await prompt == "/resume " + rewind.value


async def test_prepare_task_and_request_review_preserve_the_original_document(live):
    point = (await loaded(live))["nodes"][0]["id"]
    child = (await live.controls.fork_timeline(point)).value
    await loaded(live)
    terminal, buffer = live.terminal, live.terminal.session.default_buffer
    terminal.screen.panel.close_overlay = lambda: False
    terminal.screen.panel.leave = lambda: None
    terminal.timeline_runs = SimpleNamespace(describe=lambda session: None)
    old = buffer.document
    command = await idle_prompt(terminal)
    assert not live.controls.prepare_timeline_task(child, "review").ok
    assert live.controls.prepare_timeline_task(child, "assign").ok
    assert (
        terminal.session.default_buffer is not buffer and not terminal.session.default_buffer.text
    )
    terminal._restore_assignment_draft()
    assert buffer.document == old and buffer.cursor_position == 4
    assert live.controls.prepare_timeline_task(child, "assign").ok
    terminal.session.default_buffer.insert_text("Read the notes\nthen fix the title")
    terminal._screen_submit()
    assert await command == f"/timelines run {child} Read the notes\nthen fix the title"
    assert buffer.document == old and buffer.cursor_position == 4
    command = await idle_prompt(terminal)
    terminal.timeline_runs = SimpleNamespace(
        describe=lambda session: {"can_review": session == child}
    )
    assert live.controls.prepare_timeline_task(child, "review").ok
    assert await command == f"/timelines review {child}"
    assert buffer.document == old and buffer.cursor_position == 4


async def test_foreground_assignment_is_bound_to_its_local_turn_and_preserves_the_running_draft(
    live,
):
    point = (await loaded(live))["nodes"][0]["id"]
    child = (await live.controls.fork_timeline(point)).value
    await loaded(live)
    terminal, buffer = live.terminal, live.terminal.session.default_buffer
    terminal.screen.panel.close_overlay = lambda: False
    terminal.screen.panel.leave = lambda: None
    notices, waiting, sent = [], [], []
    terminal.notice = notices.append
    terminal.session.app.create_background_task = waiting.append

    async def dispatch(command):
        sent.append(command)

    terminal._steer = dispatch
    live.runtime.busy = terminal._watching = True
    terminal.active_cancel = asyncio.Event()
    old = buffer.document
    assert live.controls.prepare_timeline_task(child, "assign").ok
    terminal.session.default_buffer.insert_text("Work on the parked copy")
    terminal._screen_submit()
    assert buffer.document == old and buffer.cursor_position == 4
    await waiting.pop()
    assert sent == [f"/timelines run {child} Work on the parked copy"]
    assert live.controls.prepare_timeline_task(child, "assign").ok
    terminal.session.default_buffer.insert_text("Stale assignment")
    terminal._screen_submit()
    terminal.active_cancel = asyncio.Event()
    await waiting.pop()
    assert len(sent) == 1 and "foreground task changed" in notices[-1]
    terminal._screen_approval = object()
    assert not live.controls.prepare_timeline_task(child, "assign").ok


@pytest.mark.parametrize("changed", ["running", "session", "new-prompt"])
async def test_checkout_cannot_submit_into_a_changed_session_or_prompt(live, monkeypatch, changed):
    point = (await loaded(live))["nodes"][0]["id"]
    prompt = await idle_prompt(live.terminal)
    entered, release = threading.Event(), threading.Event()
    original = live.index.ensure_workspace

    def paused(target):
        entered.set()
        assert release.wait(5)
        return original(target)

    monkeypatch.setattr(live.index, "ensure_workspace", paused)
    switching = asyncio.create_task(live.controls.fork_timeline(point, switch=True))
    assert await asyncio.to_thread(entered.wait, 5)
    duplicate = await live.controls.fork_timeline(point, switch=True)
    assert not duplicate.ok and "already in progress" in duplicate.words
    if changed == "running":
        live.runtime.busy = True
    elif changed == "session":
        live.terminal.screen.panel.session_id = "another"
    else:
        live.terminal.input_task.set_result("")
        await prompt
        prompt = await idle_prompt(live.terminal)
    release.set()
    result = await switching
    assert not result.ok and "Fork saved" in result.words
    assert live.index.branch(result.value)["head"] == point
    assert not live.terminal.input_task.done()
    live.terminal.input_task.set_result("")
    await prompt


def test_full_screen_f4_opens_the_graph_and_a_parked_branch_with_an_unsent_draft(tmp_path):
    from test_terminal_interactive import DRIVER, HomeClient, start_driver
    from test_terminal_panel_screen import PANEL_DRIVER

    capture = start_driver(folder="Path.cwd()").removesuffix(DRIVER)
    client = HomeClient(
        tmp_path, driver=capture + "os.environ['TEST_WORDS'] = '5'\n" + PANEL_DRIVER
    )
    try:
        client.resize(154, 36)

        def shows(words):
            client.until_condition(lambda: any(words in row for row in client.screen()), timeout=12)

        shows("[ Timelines · Ctrl-\\ ]")
        client.send("draft for the branch")
        shows("draft for the branch")
        client.send("\x1bOS")  # F4, directly from the composer
        shows("Starting workspace")
        (client.project / "after-opening.txt").write_text("manual save")
        client.send("c")
        shows("Manual checkpoint")
        client.send("f")
        shows("[Main +1]")
        client.send("l")
        shows("Timeline 2")
        client.send("\x1b[B\r")
        shows("Working on Timeline 2")
        shows("draft for the branch")
        assert (client.project / "value.txt").read_text() == "broken"
        client.send("\x07\r")  # Ctrl-G returns to the composer. Enter sends the preserved draft.
        shows("PANEL_TASK_FINISHED")
        folders = client.home / ".gearfifth" / "sessions" / "timelines" / "workspaces"
        assert [f.read_text() for f in folders.glob("*/workspace/value.txt")] == ["fixed"]
        assert [f.read_text() for f in folders.glob("*/workspace/after-opening.txt")] == [
            "manual save"
        ]
        assert (client.project / "value.txt").read_text() == "broken"
    finally:
        client.close()


def test_full_screen_assign_and_review_a_fork_with_keys_and_keep_the_main_draft(tmp_path):
    from test_terminal_interactive import DRIVER, HomeClient, start_driver
    from test_terminal_panel_screen import ASK_DRIVER
    from test_terminal_screen import box_open

    capture = start_driver(folder="Path.cwd()").removesuffix(DRIVER)
    client = HomeClient(tmp_path, driver=capture + ASK_DRIVER)
    try:
        client.resize(154, 36)

        def shows(words):
            client.until_condition(lambda: any(words in row for row in client.screen()), timeout=15)

        shows("[ Timelines · Ctrl-\\ ]")
        client.send("Unsent on Main")
        shows("Unsent on Main")
        client.send("\x1bOS")
        shows("Starting workspace")
        client.send("f")
        shows("[Main +1]")
        client.send("l\x1b[B")
        shows("t Assign task")
        client.send("t")
        shows("Assign task ›")
        assert "/timelines run " not in "\n".join(client.screen())
        client.send("A scratch assignment\x1b")
        shows("Unsent on Main")

        client.send("t")  # Cancel restored the selected branch's keyboard focus.
        shows("Assign task ›")
        assert "/timelines run " not in "\n".join(client.screen())
        client.send("Fix the value on the branch\r")
        shows("Unsent on Main")
        shows("a Review approval")
        client.send("\x07a")
        box_open(client, "Fix the value on the branch (", "Make this change to value.txt?")
        client.send("n")
        shows("Unsent on Main")
        shows("Completed")
        shows("ASK_DONE")
        client.send("\x1bOS")
        shows("Start agent here")
        shows("Fix the value")
        assert (client.project / "value.txt").read_text() == "broken"
        folders = client.home / ".gearfifth" / "sessions" / "timelines" / "workspaces"
        assert [f.read_text() for f in folders.glob("*/workspace/value.txt")] == ["broken"]
    finally:
        client.close()


def test_full_screen_assign_runs_the_fork_before_the_foreground_turn_finishes(tmp_path):
    from test_terminal_interactive import HomeClient, start_driver

    client = HomeClient(tmp_path, driver=start_driver(folder="Path.cwd()"))
    try:
        client.resize(154, 36)

        def shows(words):
            client.until_condition(lambda: any(words in row for row in client.screen()), timeout=15)

        shows("[ Timelines · Ctrl-\\ ]")
        client.send("\x1bOS")
        shows("Starting workspace")
        client.send("f")
        shows("[Main +1]")
        client.send("l\x1b[B")
        shows("t Assign task")
        client.send("\x07slow foreground turn\r")
        shows("STREAM_READY")
        client.send("Unsent foreground update")
        shows("Unsent foreground update")
        client.send("\x07t")
        shows("Assign task ›")
        assert "/timelines run " not in "\n".join(client.screen())
        client.send("Work on the fork in parallel\r")
        shows("Unsent foreground update")
        shows("NEXT_TASK_COMPLETED")
        shows("Completed")
        # OfflineProvider's "slow" request is still awaiting cancellation at this point.
        assert any("Unsent foreground update" in row for row in client.screen())
    finally:
        client.close()


def test_read_the_entire_branch_result_and_return_to_the_main_draft(tmp_path):
    import re

    from test_terminal_copy import click
    from test_terminal_interactive import HomeClient, message_box, start_driver
    from test_terminal_panel_selection import visible

    words = [f"item{i:02d}" for i in range(40)]
    driver = start_driver(folder="Path.cwd()").replace("NEXT_TASK_COMPLETED", " ".join(words))
    client = HomeClient(tmp_path, driver=driver)
    try:
        client.resize(84, 24)
        client.until("Ctrl-\\")
        client.send("Main draft" + "\x1b[D" * 5)
        client.until("plan › Main draft")
        client.send("\x1c")
        visible(client, "Start agent here")
        client.send("t")
        client.until("New agent ›")
        client.send("Review the index\r")
        visible(client, "Completed")
        client.resize(32, 12)
        client.until_condition(lambda: len(client.screen()) == 12 and len(client.screen()[0]) == 32)
        client.send(click(*visible(client, "Read result")))
        visible(client, "Branch result")

        def page():
            rows = client.screen()
            return set(re.findall(r"\bitem\d{2}\b", "\n".join(rows[: message_box(rows).top])))

        client.until_condition(lambda: words[0] in page())
        assert words[-1] not in page()
        seen = set()
        while words[-1] not in seen:
            client.until_condition(lambda: page() - seen)
            seen.update(page())
            if words[-1] not in seen:
                client.send("\x1b[6~")  # Page Down.
        assert seen == set(words)
        client.send("\x1b[H")
        client.until_condition(lambda: words[0] in page() and words[-1] not in page())
        client.send("\x1b[F")
        client.until_condition(lambda: words[-1] in page())
        client.send("\x1b")
        visible(client, "Read result")
        client.send("o")  # The selected branch still has this result.
        visible(client, "Branch result")
        client.send("\x07kept ")
        client.until_condition(
            lambda: any("plan › Main kept draft" in row for row in client.screen())
        )
    finally:
        client.close()
