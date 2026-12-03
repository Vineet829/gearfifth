"""Task titles travel with their own branch and are shared by all graph readers."""

import asyncio
import json
import threading

import pytest
from test_timelines import runtime

from gearfifth import timeline_titles
from gearfifth.protocol import GearFifthError
from gearfifth.providers import common
from gearfifth.session import Session, delete_session, load
from gearfifth.timeline_runs import TimelineRuns
from gearfifth.timelines import TimelineIndex


@pytest.fixture
async def board(tmp_path, monkeypatch):
    home, project = tmp_path / "home", tmp_path / "project"
    home.mkdir()
    project.mkdir()
    monkeypatch.setenv("HOME", str(home))
    main = await runtime(home, project, ["Done"])
    try:
        await main.agent.timelines.start(idle=True)
        await main.send("The inherited request")
        yield home, project, main, main.agent.timelines.index, main.agent.timelines.branch["head"]
    finally:
        await main.close()


def heads(index, current):
    return {h["session"]: h for h in index.graph(current)["heads"]}


async def test_task_entered_directly_names_only_its_own_fork_and_survives_reopen(
    board, monkeypatch
):
    home, project, main, index, base = board
    parent = main.session.id
    left = index.fork(parent, base)
    parked = index.fork(parent, base)
    initial = heads(index, parent)
    assert initial[parent]["display_name"] == "Main" and "title" not in initial[parent]
    assert initial[left]["display_name"] == initial[left]["name"] == "Timeline 2"
    assert "title" not in initial[left] and "title" not in initial[parked]

    secret = "registered-title-fixture-value-765436"
    monkeypatch.setattr(common, "_recent", ())
    monkeypatch.setattr(common, "_hidden", ())
    common.hide_in_records(secret)
    active = await runtime(home, project, ["Done", "Next"], session_id=left, action="resume")
    try:
        await active.send("\n  Cache    search  " + secret + "\nThe rest of the request.")
        first_point = active.agent.timelines.branch["head"]
        await active.send("Do something else")
        assert index.branch(left)["title"] == "Cache search <redacted>"
    finally:
        await active.close()
    reopened = TimelineIndex(index.sessions)
    inner = reopened.fork(parked, first_point)
    graph = heads(reopened, inner)
    assert graph[left]["title"] == graph[left]["display_name"] == "Cache search <redacted>"
    assert graph[left]["name"] == "Timeline 2" and "title" not in graph[inner]
    assert secret not in json.dumps(graph) and secret.encode() not in reopened.database.read_bytes()
    nested = await runtime(home, project, ["Done"], session_id=inner, action="resume")
    try:
        await nested.send("Cache search <redacted>")
    finally:
        await nested.close()
    graph = heads(TimelineIndex(index.sessions), parent)
    assert graph[left]["display_name"] == "Timeline 2 · Cache search <redacted>"
    assert graph[inner]["display_name"] == "Timeline 4 · Cache search <redacted>"
    assert "title" not in graph[parked] and graph[parent]["display_name"] == "Main"


async def test_supervised_acceptance_names_new_and_parked_forks_without_overwriting_them(board):
    _, _, main, index, point = board
    parent = main.session.id
    parked, rejected = (index.fork(parent, point) for _ in range(2))
    notices = []

    async def unavailable(*_):
        raise OSError("fixture provider is offline")

    runs = TimelineRuns(unavailable, None, notices.append)
    try:
        child, message = await runs.start(index, parent, point, "A separate approach\nextra detail")
        assert "A separate approach" in message
        await runs.runs[child].worker
        assert any("A separate approach" in notice and "saved" in notice for notice in notices)
        assert "Build the other version" in await runs.launch(
            index, parent, parked, "Build the other version"
        )
        await runs.runs[parked].worker
        await runs.launch(index, parent, parked, "Later assignment")
        await runs.runs[parked].worker
        assert "Build the other version" in await runs.status(index, parent, parked)
        duplicate = index.fork(parent, point)
        receipt = await runs.launch(index, parent, duplicate, "A separate approach")
        assert f"{index.branch(duplicate)['name']} · A separate approach" in receipt
        await runs.runs[duplicate].worker
        assert f"{index.branch(child)['name']} · A separate approach" in await runs.status(
            index, parent, child
        )
        with pytest.raises(GearFifthError):
            await runs.launch(index, parent, rejected, " \n ")
    finally:
        await runs.close()
    loaded = heads(TimelineIndex(index.sessions), parent)
    assert loaded[child]["title"] == "A separate approach"
    assert loaded[parked]["title"] == "Build the other version"
    assert "title" not in loaded[rejected]


def full_journal(index, child):
    """The original full-copy journal format with inherited prompts in the physical file."""
    path = index.sessions / (child + ".jsonl")
    events = load(path)["events"]
    path.write_bytes(b"".join(json.dumps(e).encode() + b"\n" for e in events))
    return path


async def test_legacy_index_backfill_reads_full_or_compact_histories_once_and_skips_ancestors(
    board, monkeypatch
):
    _, _, primary, index, point = board
    main = primary.session.id
    full, compact, parked, old_assignment = (index.fork(main, point) for _ in range(4))
    full_journal(index, full)
    waiting = full_journal(index, parked)
    for branch in (full, compact, old_assignment):
        with Session(index.sessions, branch, resume=True) as old:
            old.append({"type": "user_message", "text": "First local task\nSecond line"})
            old.append({"type": "turn_ended", "stop": "completed"})
            old.append({"type": "user_message", "text": "Newer local task"})
    # Prior releases know only the seven original branches columns.
    with index.connect() as db:
        db.execute("DROP TRIGGER delete_branch_title")
        db.execute("DROP TABLE branch_titles")
    restarted = TimelineIndex(index.sessions)
    assert restarted.name_assignment(old_assignment, "A later dispatch") == "First local task"
    opened = []
    ordinary_open = timeline_titles._open_regular

    def counted(path, flags):
        opened.append(path.stem)
        return ordinary_open(path, flags)

    monkeypatch.setattr(timeline_titles, "_open_regular", counted)
    graph = heads(restarted, main)
    assert sorted(opened) == sorted((full, compact, parked))
    assert graph[full]["title"] == graph[compact]["title"] == "First local task"
    assert "title" not in graph[parked]
    opened.clear()
    assert heads(restarted, main) == heads(TimelineIndex(index.sessions), main) == graph
    assert not opened
    with restarted.connect() as db:
        offset = db.execute(
            "SELECT offset FROM branch_titles WHERE session=?", (parked,)
        ).fetchone()[0]
    assert offset == waiting.stat().st_size
    with Session(index.sessions, parked, resume=True) as old:
        old.append({"type": "user_message", "text": "Read only the new suffix"})
    scanned_from = []
    first_local = timeline_titles._first_local

    def observe_cursor(stream, *args):
        scanned_from.append(stream.tell())
        return first_local(stream, *args)

    monkeypatch.setattr(timeline_titles, "_first_local", observe_cursor)
    assert heads(restarted, main)[parked]["title"] == "Read only the new suffix"
    assert opened == [parked] and scanned_from == [offset]
    reopened = TimelineIndex(index.sessions)
    reopened.name_assignment(full, "An assignment from a newer process")
    assert heads(reopened, main)[full]["title"] == "First local task"


async def test_stale_scan_cannot_erase_a_title_or_resurrect_a_deleted_branch(board, monkeypatch):
    _, _, primary, index, point = board
    parent = primary.session.id
    child = index.fork(parent, point)
    original = timeline_titles.scan_title
    pauses = []

    def interrupt_scan(path, row, info):
        result = original(path, row, info)
        if path.stem == child and result and not pauses:
            pauses.append(True)
            # Another connection handles the user's assignment while this graph holds an old row.
            TimelineIndex(index.sessions).name_assignment(child, "Chosen first")
        return result

    monkeypatch.setattr(timeline_titles, "scan_title", interrupt_scan)
    await asyncio.to_thread(index.graph, parent)
    assert index.branch(child)["title"] == "Chosen first"
    monkeypatch.setattr(timeline_titles, "scan_title", original)
    removed = index.fork(parent, point)
    original_store = index._store_titles

    def after_deletion(updates):
        if any(item[4] == removed for item in updates):
            delete_session(index.sessions, removed)
        original_store(updates)

    monkeypatch.setattr(index, "_store_titles", after_deletion)
    await asyncio.to_thread(index.graph, parent)
    with index.connect() as db:
        assert not db.execute("SELECT 1 FROM branch_titles WHERE session=?", (removed,)).fetchone()


async def test_an_incomplete_legacy_first_assignment_cannot_be_replaced_by_a_later_guess(board):
    _, _, primary, index, point = board
    parent = primary.session.id
    child = index.fork(parent, point)
    path = index.sessions / (child + ".jsonl")
    previous = load(path)["events"][-1]
    task = {
        **previous,
        "seq": previous["seq"] + 1,
        "kind": {"type": "user_message", "text": "My first request"},
    }
    data = json.dumps(task).encode() + b"\n"
    with path.open("ab") as stream:
        stream.write(data[:-4])
    assert "title" not in heads(index, parent)[child]
    assert index.name_assignment(child, "A later proposal") is None
    with path.open("ab") as stream:
        stream.write(data[-4:])
    assert heads(index, parent)[child]["title"] == "My first request"


async def test_cancelled_dispatch_while_naming_never_opens_a_worker(board, monkeypatch):
    _, _, primary, index, point = board
    parent = primary.session.id
    child = index.fork(parent, point)
    naming, proceed = threading.Event(), threading.Event()
    assign = index.name_assignment

    def delayed(*args):
        naming.set()
        assert proceed.wait(5)
        return assign(*args)

    monkeypatch.setattr(index, "name_assignment", delayed)
    runs = TimelineRuns(
        lambda *_: pytest.fail("cancelled assignment started"), None, lambda _: None
    )
    launch = asyncio.create_task(runs.launch(index, parent, child, "A stopped task"))
    try:
        assert await asyncio.to_thread(naming.wait, 5)
        launch.cancel()
        with pytest.raises(asyncio.CancelledError):
            await launch
        await runs.runs[child].worker
        assert runs.describe(child)["run_state"] == "stopped"
    finally:
        proceed.set()
        await runs.close()


def test_display_collisions_include_case_stable_names_and_literal_qualified_titles():
    rows = [
        {"name": "Main"},
        {"name": "Timeline 2", "title": "Cache"},
        {"name": "Timeline 3", "title": "cache"},
        {"name": "Timeline 4", "title": "mAIN"},
        {"name": "Timeline 5", "title": "Timeline 6"},
        {"name": "Timeline 6"},
        {"name": "Timeline 7", "title": "Timeline 2 · Cache"},
        {"name": "Timeline 8", "title": "Unique"},
    ]
    timeline_titles.display_names(rows)
    assert [r["display_name"] for r in rows] == [
        "Main",
        "Timeline 2 · Cache",
        "Timeline 3 · cache",
        "Timeline 4 · mAIN",
        "Timeline 5 · Timeline 6",
        "Timeline 6",
        "Timeline 7 · Timeline 2 · Cache",
        "Unique",
    ]
    assert timeline_titles.branch_title("  \n“Read”    the file\nnext") == "“Read” the file"
    assert timeline_titles.branch_title("x" * 100) == "x" * 63 + "…"
    assert len(timeline_titles.branch_title("e" + "\u0301" * 1024)) <= 128
