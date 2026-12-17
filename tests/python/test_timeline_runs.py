"""Explicit branch tasks use separate workspaces and wait for their own operator."""

import asyncio
import threading
from types import SimpleNamespace

import pytest

from gearfifth.commands import SessionCommands, command_text
from gearfifth.protocol import GearFifthError
from gearfifth.providers import common
from gearfifth.session import Session, load
from gearfifth.terminal import command_during_task
from gearfifth.timeline_runs import TimelineRuns
from gearfifth.timelines import TimelineIndex, TimelineRecorder


@pytest.fixture
async def family(tmp_path):
    main = tmp_path / "project"
    main.mkdir()
    (main / "work.txt").write_text("original")
    with Session(tmp_path / "sessions", "main") as session:
        session.append(
            {
                "type": "session_started",
                "workspace": str(main),
                "model": {},
                "mode": "build",
                "approval": "always",
                "enforcement": {"kind": "host"},
                "limits": {},
                "instructions": [],
                "gearfifth_version": "test",
            }
        )
        recorder = TimelineRecorder(session, main)
        await recorder.start(idle=True)
        point = recorder.branch["head"]
        left, right = (recorder.index.fork("main", point) for _ in range(2))
        yield SimpleNamespace(
            main=main,
            session=session,
            recorder=recorder,
            index=recorder.index,
            left=left,
            right=right,
        )


class Worker:
    def __init__(self, workspace, sink, ask, asks=False):
        self.workspace, self.sink, self.ask = workspace, sink, ask
        self.asks = asks
        self.sent, self.answers = [], []
        self.started, self.proceed = asyncio.Event(), asyncio.Event()
        self.closed = False

    async def send(self, task, *, cancel):
        self.sent.append(task)
        self.started.set()
        if self.asks:
            decision = await self.ask(
                {
                    "action": {
                        "call": {"name": "write", "arguments": {}},
                        "summary": "edit work.txt",
                    },
                    "scopes": ["once"],
                }
            )
            self.answers.append(decision)
            if decision["decision"] != "approve":
                return {"stop": "cancelled"}
        await self.proceed.wait()
        if task == "fail":
            raise OSError("scripted failure")
        (self.workspace / "work.txt").write_text(task)
        self.sink(
            {
                "type": "assistant_message",
                "content": [{"type": "text", "text": "Saved branch work"}],
            }
        )
        return {"stop": "completed"}

    async def close(self):
        self.closed = True


async def waiting(predicate):
    async with asyncio.timeout(5):
        while not predicate():
            await asyncio.sleep(0.001)


@pytest.mark.parametrize("decision", ["approve", "reject"])
async def test_two_live_forks_forward_only_the_task_and_review_its_exact_approval(family, decision):
    created, dialogs, notices = {}, [], []

    async def open_branch(session, path, sink, ask):
        assert await asyncio.to_thread(family.index.ensure_workspace, session) == path
        worker = created[session] = Worker(path, sink, ask, asks=session == family.left)
        return worker

    async def approve(request):
        dialogs.append(request)
        return {"decision": decision, **({"scope": "once"} if decision == "approve" else {})}

    runs = TimelineRuns(open_branch, approve, notices.append)
    terminal = SimpleNamespace(timeline_runs=runs)
    commands = SessionCommands(
        SimpleNamespace(timelines=family.recorder),
        {},
        None,
        family.session,
        SimpleNamespace(note=notices.append),
        terminal,
        None,
    )
    task = "  change the file\n  keep this indent  \n"
    text = f"/timelines run {family.left} {task}"
    assert command_during_task(text)[0] == "now" and command_text(text) == text
    assert command_during_task(f"/timelines status {family.left}")[0] == "now"
    assert command_during_task(f"/timelines review {family.left}")[0] == "after"
    await commands.run(text)
    await commands.run(f"/timelines run {family.right} write right")
    await waiting(
        lambda: (runs.describe(family.left) or {}).get("can_review") and family.right in created
    )
    left, right = created[family.left], created[family.right]
    assert left.sent == [task] and not dialogs
    assert len({left.workspace, right.workspace, family.main}) == 3
    right.proceed.set()
    await runs.runs[family.right].worker
    assert runs.describe(family.right)["run_state"] == "completed"
    assert "Saved branch work" in (await runs.status(family.index, "main", family.right))
    assert runs.describe(family.left)["run_state"] == "approval"
    assert (left.workspace / "work.txt").read_text() == "original"
    await commands.run(f"/timelines review {family.left}")
    left.proceed.set()
    await runs.runs[family.left].worker
    assert family.left in dialogs[0]["timeline_context"] and dialogs[0][
        "timeline_workspace"
    ] == str(left.workspace)
    assert dialogs[0]["scopes"] == ["once"] and left.answers[0]["decision"] == decision
    assert (left.workspace / "work.txt").read_text() == (
        task if decision == "approve" else "original"
    )
    assert (right.workspace / "work.txt").read_text() == "write right"
    assert (family.main / "work.txt").read_text() == "original"
    assert right.closed and left.closed
    await runs.close()


async def test_close_invalidates_an_open_review_and_failure_reason_is_visible(family):
    shown, dismissed = asyncio.Event(), asyncio.Event()
    workers = {}

    async def open_branch(session, path, sink, ask):
        await asyncio.to_thread(family.index.ensure_workspace, session)
        worker = workers[session] = Worker(path, sink, ask, asks=session == family.left)
        worker.proceed.set()
        return worker

    async def approve(request):
        shown.set()
        try:
            await asyncio.Event().wait()
        finally:
            dismissed.set()

    runs = TimelineRuns(open_branch, approve, lambda words: None)
    with pytest.raises(GearFifthError):
        await runs.launch(family.index, "main", "main", "x")
    family.index.register("foreign", family.main)
    with pytest.raises(GearFifthError):
        await runs.launch(family.index, "foreign", family.left, "x")
    await runs.launch(family.index, "main", family.right, "fail")
    await runs.runs[family.right].worker
    assert runs.describe(family.right) == {
        "run_state": "failed",
        "run_task": "fail",
        "run_detail": "scripted failure",
        "can_review": False,
    }
    await runs.launch(family.index, family.right, family.left, "needs review")
    await waiting(lambda: runs.describe(family.left)["can_review"])
    review = asyncio.create_task(runs.review(family.index, "main", family.left))
    await shown.wait()
    with pytest.raises(GearFifthError, match="already"):
        await runs.launch(family.index, "main", family.left, "another")
    await runs.close()
    assert "no longer pending" in await review and dismissed.is_set()
    assert workers[family.left].answers == [
        {"decision": "reject", "note": "Operator terminal closed"}
    ]
    assert runs.describe(family.left)["run_state"] == "stopped"
    with pytest.raises(GearFifthError):
        await runs.review(family.index, "main", family.left)


@pytest.mark.parametrize("action", ["run", "start"])
def test_cli_dispatches_a_multiline_assignment_to_a_resumed_branch_and_reports_its_result(
    tmp_path, action
):
    from test_terminal_interactive import DRIVER, HomeClient, start_driver
    from test_terminal_panel_screen import PANEL_DRIVER

    hold = """
import asyncio
original_stream = ScriptedProvider.stream
async def controlled(self, request, cancel=None):
    if 'WAIT_FOR_BRANCH_TASK' in str(request):
        (Path.home() / 'supervisor-waiting').touch()
        while not (Path.home() / 'release-supervisor').exists() and not (cancel and cancel.is_set()):
            await asyncio.sleep(.02)
    async for value in original_stream(self, request, cancel=cancel):
        yield value
ScriptedProvider.stream = controlled
"""
    driver = (
        start_driver(folder="Path.cwd()").removesuffix(DRIVER)
        + "os.environ['TEST_WORDS']='3'\n"
        + PANEL_DRIVER.replace("cli.main()", hold + "cli.main()")
    )
    client = HomeClient(tmp_path, driver=driver)

    def shows(text):
        client.until_condition(lambda: any(text in line for line in client.screen()), timeout=12)

    try:
        client.resize(154, 38)
        shows("[ Timelines · Ctrl-\\ ]")
        client.send("\x1bOS")
        shows("Starting workspace")
        sessions = client.home / ".gearfifth" / "sessions"
        parent = next(
            p
            for p in sessions.glob("*.jsonl")
            if load(p)["events"][0]["kind"]["workspace"] == str(client.project)
        )
        if action == "run":
            client.send("f")
            shows("[Main +1]")
            argument = next(p.stem for p in sessions.glob("*.jsonl") if p != parent)
        else:
            argument = TimelineIndex(sessions).branch(parent.stem)["head"]
        task = "Fix the value\n  preserve the second line  "
        client.send("\x07")
        client.send("WAIT_FOR_BRANCH_TASK\r")
        client.until_condition(lambda: (client.home / "supervisor-waiting").is_file())
        client.send(f"\x1b[200~/timelines {action} {argument} {task}\x1b[201~\r")
        client.until_condition(lambda: any(p != parent for p in sessions.glob("*.jsonl")))
        child = next(p for p in sessions.glob("*.jsonl") if p != parent)
        folder = sessions / "timelines" / "workspaces" / child.stem / "workspace"
        client.until_condition(
            lambda: (
                (folder / "value.txt").is_file() and (folder / "value.txt").read_text() == "fixed"
            ),
            timeout=14,
        )
        shows("completed")

        def messages(path):
            return [
                e["kind"]["text"]
                for e in load(path)["events"]
                if e["kind"]["type"] == "user_message"
            ]

        assert messages(child) == [task] and messages(parent) == ["WAIT_FOR_BRANCH_TASK"]
        assert (client.project / "value.txt").read_text() == "broken"
        client.send(f"/timelines status {child.stem}\r")
        # The asynchronous completion notice has a period after the state. This
        # separate line is the status command's reply while Main is still waiting.
        status = f"({child.stem}) · completed"
        client.until_condition(
            lambda: any(status in row and status + "." not in row for row in client.screen())
        )
        shows("PANEL_TASK_FINISHED")
    finally:
        (client.home / "release-supervisor").touch()
        client.close()


async def test_start_validates_before_fork_pins_opener_and_follows_the_named_agent(
    family, monkeypatch
):
    point = family.recorder.branch["head"]
    followed, notices, workers = [], [], []

    async def open_original(session, path, sink, approve):
        await asyncio.to_thread(family.index.ensure_workspace, session)
        worker = Worker(path, sink, approve)
        workers.append(worker)
        worker.proceed.set()
        return worker

    active_opener = [open_original]
    source_requests = []

    def opener_for(session):
        source_requests.append(session)
        return active_opener[0]

    runs = TimelineRuns(None, None, notices.append, opener_for=opener_for)
    panel = SimpleNamespace(follow_timeline_agent=lambda *args: followed.append(args))
    commands = SessionCommands(
        SimpleNamespace(timelines=family.recorder),
        {},
        None,
        family.session,
        SimpleNamespace(note=notices.append),
        SimpleNamespace(timeline_runs=runs, screen=SimpleNamespace(panel=panel)),
        None,
    )
    heads = family.index.graph("main")["heads"]
    for command in [
        f"/timelines start {point}",
        f"/timelines start {point} \n \t",
        "/timelines start another:97 valid task",
    ]:
        assert await commands.run(command)
    assert family.index.graph("main")["heads"] == heads and not followed
    with pytest.raises(GearFifthError):
        await runs.start(family.index, "main", point, None)
    source_requests.clear()

    entered, release = threading.Event(), threading.Event()
    fork = family.index.fork

    def slow_fork(source, checkpoint):
        assert source == "main" and checkpoint == point
        entered.set()
        assert release.wait(5)
        return fork(source, checkpoint)

    monkeypatch.setattr(family.index, "fork", slow_fork)
    key = "unit-test-private-value-719103"
    monkeypatch.setattr(common, "_recent", ())
    monkeypatch.setattr(common, "_hidden", ())
    common.hide_in_records(key)
    task = f"  first line\n  {key}  second line " + "long task " * 20
    text = f"/timelines start {point} {task}"
    assert command_text(text) == text and command_during_task(text)[0] == "now"
    command = asyncio.create_task(commands.run(text))
    assert await asyncio.to_thread(entered.wait, 5)
    active_opener[0] = lambda *_: pytest.fail("used the next session's connection")
    release.set()
    assert await command
    ((source, selected, child),) = followed
    assert (source, selected) == ("main", point) and source_requests == [source]
    await runs.runs[child].worker
    branch = family.index.branch(child)
    assert branch["base"] == point and workers[0].sent == [task]
    preview = runs.describe(child)["run_task"]
    assert preview.startswith("first line <redacted> second line") and preview.endswith("…")
    assert len(preview) == 120 and key not in preview and "\n" not in preview
    assert branch["title"] == "first line"
    assert "Starting agent · first line" in notices
    assert all(child not in line for line in notices)
    await runs.close()


@pytest.mark.parametrize("at_schedule", [False, True])
async def test_failed_start_retains_a_named_retryable_fork(family, monkeypatch, at_schedule):
    notices = []

    async def cannot_open(*_):
        raise OSError("provider is offline")

    runs = TimelineRuns(cannot_open, None, notices.append)
    point = family.recorder.branch["head"]
    before = {h["session"] for h in family.index.graph("main")["heads"]}
    if at_schedule:

        def cannot_schedule(*_):
            raise OSError("terminal closing")

        monkeypatch.setattr(runs, "_schedule", cannot_schedule)
        with pytest.raises(GearFifthError, match="was saved") as err:
            await runs.start(family.index, "main", point, "work")
        message = err.value.message
        monkeypatch.undo()
    else:
        child, _ = await runs.start(family.index, "main", point, "work")
        await runs.runs[child].worker
        message = notices[-1]
    (child,) = {h["session"] for h in family.index.graph("main")["heads"]} - before
    branch = family.index.branch(child)
    assert (branch["name"] if at_schedule else branch["title"]) in message and "assign" in message

    async def working(session, path, sink, approve):
        assert await asyncio.to_thread(family.index.ensure_workspace, session) == path
        worker = Worker(path, sink, approve)
        worker.proceed.set()
        return worker

    runs.open_branch = working
    await runs.launch(family.index, "main", child, "retry")
    await runs.runs[child].worker
    assert runs.describe(child)["run_state"] == "completed"
    await runs.close()


async def test_cancel_during_fork_reports_the_retained_branch_without_sending(family, monkeypatch):
    added, release = threading.Event(), threading.Event()
    created, notes = [], []
    fork = family.index.fork

    def slow_return(*args):
        created.append(fork(*args))
        added.set()
        assert release.wait(5)
        return created[0]

    monkeypatch.setattr(family.index, "fork", slow_return)
    runs = TimelineRuns(lambda *_: pytest.fail("sent a cancelled task"), None, notes.append)
    launch = asyncio.create_task(
        runs.start(family.index, "main", family.recorder.branch["head"], "task")
    )
    assert await asyncio.to_thread(added.wait, 5)
    launch.cancel()
    with pytest.raises(asyncio.CancelledError):
        await launch
    release.set()
    await runs.close()
    assert not runs.runs
    assert family.index.branch(created[0])["name"] in notes[0] and "was saved" in notes[0]
