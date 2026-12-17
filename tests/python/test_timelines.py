"""The runtime, session journal and private Git store agree about the selected checkpoint."""

import asyncio
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

from gearfifth.cli import saved_session
from gearfifth.cli_arguments import parser
from gearfifth.commands import SessionCommands
from gearfifth.config import default_config
from gearfifth.panel_controls import PanelControls
from gearfifth.policy import _reach, protected_folder, protected_on_disk, protected_path
from gearfifth.protocol import GearFifthError
from gearfifth.providers.scripted import ScriptedProvider, tool_reply
from gearfifth.runtime import RuntimeFactories, open_runtime
from gearfifth.runtime_settings import resolve_open
from gearfifth.session import delete_session, safe_checkpoint
from gearfifth.timeline_files import TimelineFiles
from gearfifth.timelines import TimelineIndex, saved_timeline_workspace


async def runtime(home, workspace, replies=(), **options):
    provider = ScriptedProvider(replies)
    settings = options.pop("config", None) or {
        **default_config(),
        "mode": "build",
        "approval": "auto",
    }
    return await open_runtime(
        settings,
        workspace,
        home=home,
        factories=RuntimeFactories(provider=lambda *a, **kw: provider),
        **options,
    )


def writing(call, path, content):
    return tool_reply(call, "write", {"path": path, "content": content})


@pytest.fixture
def folders(tmp_path, monkeypatch):
    home, project = tmp_path / "home", tmp_path / "project"
    home.mkdir()
    project.mkdir()
    monkeypatch.setenv("HOME", str(home))
    (project / "base.txt").write_text("base")
    return home.resolve(), project.resolve()


async def test_launcher_can_open_a_fork_through_an_alias_of_its_home(folders, tmp_path):
    home, project = folders
    alias = tmp_path / "home-alias"
    alias.symlink_to(home, target_is_directory=True)
    app = await runtime(home, project)
    try:
        point = await app.agent.save_timeline_checkpoint("Start")
        index = app.agent.timelines.index
        child = index.fork(app.session.id, point)
        workspace = saved_timeline_workspace(alias / ".gearfifth" / "sessions", child)
        assert workspace == Path(index.branch(child)["workspace"])
        assert (workspace / "base.txt").read_text() == "base"
    finally:
        await app.close()


async def test_review_sibling_files_at_the_selected_saved_points(folders):
    home, project = folders
    (project / "search.py").write_text("return scan()\n")
    main = await runtime(home, project)
    owner = main.session.id
    index = main.agent.timelines.index
    try:
        base = await main.agent.save_timeline_checkpoint("Before search changes")
        cache, query, parked = [index.fork(owner, base) for _ in range(3)]
        graph = index.graph(owner)
        assert {h["session"]: h["base"] for h in graph["heads"]} == {
            owner: None,
            cache: base,
            query: base,
            parked: base,
        }
        points = {}
        for child, implementation in ((cache, "cache()"), (query, "search_index()")):
            agent = await runtime(home, project, session_id=child, action="resume")
            try:
                (agent.workspace / "search.py").write_text(f"return {implementation}\n")
                points[child] = await agent.agent.save_timeline_checkpoint("Try " + implementation)
            finally:
                await agent.close()

        controls = PanelControls(main)
        before, after = points[cache], points[query]
        listing = await controls.timeline_changes(before, after)
        assert listing.ok and listing.value == {
            "before": before,
            "after": after,
            "files": [{"path": "search.py", "status": "modified"}],
        }
        original = await controls.timeline_changes(base, after, "search.py")
        assert "-return scan()" in original.value["lines"]
        assert "+return search_index()" in original.value["lines"]

        # A working folder can go away and a head can advance while a review is open.
        cache_folder = Path(index.branch(cache)["workspace"])
        cache_folder.rename(cache_folder.parent / "temporarily-moved")
        query_app = await runtime(home, project, session_id=query, action="resume")
        try:
            (query_app.workspace / "search.py").write_text("return newest()\n")
            newer = await query_app.agent.save_timeline_checkpoint("Another idea")
        finally:
            await query_app.close()
        review = await controls.timeline_changes(before, after, "search.py")
        assert review.ok and "-return cache()" in review.value["lines"]
        assert "+return search_index()" in review.value["lines"]
        assert not any("newest" in line for line in review.value["lines"])
        assert index.branch(query)["head"] == newer
        assert not cache_folder.exists() and not Path(index.branch(parked)["workspace"]).exists()
        assert (project / "search.py").read_text() == "return scan()\n"
        assert (await controls.timeline_changes(base, base)).value["files"] == []
    finally:
        await main.close()


async def test_comparing_checkpoints_cannot_cross_session_families_in_the_same_project(folders):
    home, project = folders
    a, b = await runtime(home, project), await runtime(home, project)
    try:
        first = await a.agent.save_timeline_checkpoint("Before")
        second = await b.agent.save_timeline_checkpoint("Independent work")
        controls = PanelControls(a)
        for left, right in ((first, second), (second, first), (second, second), (first, "missing")):
            reply = await controls.timeline_changes(left, right)
            assert not reply.ok and "unavailable" in reply.words
        assert (await controls.timeline_changes(first, first)).ok
        await a.close()
        assert not (await controls.timeline_changes(first, first)).ok
    finally:
        await b.close()
        await a.close()


async def test_an_in_progress_review_can_finish_while_its_branch_is_deleted(folders, monkeypatch):
    home, project = folders
    app = await runtime(home, project)
    index = app.agent.timelines.index
    entered, release = threading.Event(), threading.Event()
    listing = deletion = None
    try:
        base = await app.agent.save_timeline_checkpoint("Original")
        child = index.fork(app.session.id, base)
        worker = await runtime(home, project, session_id=child, action="resume")
        try:
            (worker.workspace / "new.txt").write_text("branch only")
            tip = await worker.agent.save_timeline_checkpoint("New file")
        finally:
            await worker.close()
        compare = TimelineFiles.changed_paths

        def waiting_for_objects(files, before, after):
            entered.set()
            assert release.wait(5)
            return compare(files, before, after)

        monkeypatch.setattr(TimelineFiles, "changed_paths", waiting_for_objects)
        controls = PanelControls(app)
        listing = asyncio.create_task(controls.timeline_changes(base, tip))
        assert await asyncio.to_thread(entered.wait, 5)
        deletion = asyncio.create_task(asyncio.to_thread(delete_session, index.sessions, child))
        async with asyncio.timeout(5):
            while (index.sessions / f"{child}.jsonl").exists():
                await asyncio.sleep(0.01)
        assert not deletion.done()
        release.set()
        result = await listing
        assert result.ok and result.value["files"] == [{"path": "new.txt", "status": "added"}]
        await deletion
        assert not (await controls.timeline_changes(base, tip)).ok
    finally:
        release.set()
        await asyncio.gather(*(op for op in (listing, deletion) if op), return_exceptions=True)
        await app.close()


async def test_parallel_lanes_reopen_an_exact_earlier_step_and_keep_the_parent(folders):
    home, project = folders
    parent = await runtime(
        home,
        project,
        [
            writing("early", "first.txt", "first"),
            "First done",
            writing("later", "later.txt", "later"),
            "Second done",
        ],
    )
    index = parent.agent.timelines.index
    directory = parent.session.directory
    try:
        assert not index.database.exists()
        await parent.agent.timelines.start(idle=True)
        assert (await parent.send("Create the first file"))["stop"] == "completed"
        cut = next(e["seq"] for e in parent.session.events if e["kind"]["type"] == "tool_finished")
        point = f"{parent.session.id}:{cut}"
        assert (await parent.send("Create the second file"))["stop"] == "completed"
        assert (project / "later.txt").read_text() == "later"
        siblings = await asyncio.gather(
            *(asyncio.to_thread(index.fork, parent.session.id, point) for _ in range(2))
        )
        paths = [Path(index.branch(s)["workspace"]) for s in siblings]
        assert all(not path.exists() for path in paths)
        assert [
            h["node"] for h in index.graph(parent.session.id)["heads"] if h["session"] in siblings
        ] == [point, point]
        # Both normal frontend entry points can open a parked branch for the first time.
        args = parser().parse_args([])
        selection = await asyncio.to_thread(
            saved_session, args, directory, project, "resume", siblings[0]
        )
        assert selection[1] == paths[0] and not paths[1].exists()
        selected = await asyncio.to_thread(
            resolve_open, {"workspace": str(paths[1]), "session_id": siblings[1]}, home=home
        )
        assert selected["workspace"] == paths[1]
        for path in paths:
            assert (path / "first.txt").read_text() == "first"
            assert not (path / "later.txt").exists()
        child = await runtime(
            home,
            project,
            [writing("branch", "child.txt", "alternative"), "Branch done"],
            session_id=siblings[0],
            action="resume",
        )
        try:
            assert child.workspace == paths[0]
            assert "Create the second file" not in [
                e["kind"].get("text") for e in child.session.events
            ]
            assert (await child.send("Try an alternative"))["stop"] == "completed"
            assert (paths[0] / "child.txt").read_text() == "alternative"
            assert not (project / "child.txt").exists() and not (paths[1] / "child.txt").exists()
            graph = index.graph(child.session.id)
            child_nodes = [n for n in graph["nodes"] if n["session"] == child.session.id]
            assert child_nodes[-1]["parent"] == point
            nested = index.fork(child.session.id, child_nodes[0]["id"])
            assert (index.ensure_workspace(nested) / "child.txt").read_text() == "alternative"
            for n in child_nodes:
                assert safe_checkpoint(child.session.events, n["seq"])
        finally:
            await child.close()
    finally:
        await parent.close()
    # A retained ancestor still has a usable journal and tree after its owner is deleted.
    delete_session(directory, parent.session.id)
    branch_from_deleted = index.fork(siblings[1], point)
    assert (index.ensure_workspace(branch_from_deleted) / "first.txt").read_text() == "first"
    assert parent.session.id not in {h["session"] for h in index.graph(siblings[1])["heads"]}
    all_children = [*siblings, nested, branch_from_deleted]
    storage = index.files(index.branch(siblings[0]))
    for identifier in all_children:
        delete_session(directory, identifier)
    assert storage._git("for-each-ref", "refs/gearfifth/roots/").strip() == b""
    assert (paths[0] / "child.txt").read_text() == "alternative"


async def test_shared_store_is_incremental_and_new_sessions_remember_opt_in(folders, monkeypatch):
    home, project = folders
    captures = []
    original = TimelineFiles.capture

    def capture(self, previous, paths=None):
        captures.append(paths)
        return original(self, previous, paths)

    monkeypatch.setattr(TimelineFiles, "capture", capture)
    first = await runtime(
        home,
        project,
        [
            writing("change", "created.txt", "created"),
            "Done",
            tool_reply("look", "read", {"path": "created.txt"}),
            "Looked",
            tool_reply("command", "shell", {"command": "touch by-shell"}),
            "Ran",
        ],
    )
    try:
        await first.agent.timelines.start(idle=True)
        assert (await first.send("Create a file"))["stop"] == "completed"
        assert captures == [None, (str(project / "created.txt"),)]
        before = first.agent.timelines.tree
        assert (await first.send("Read the file"))["stop"] == "completed"
        assert len(captures) == 2 and first.agent.timelines.tree == before
        await first.send("Run the local command")
        assert (project / "by-shell").exists()
        assert captures[-1] is None and first.agent.timelines.tree != before
    finally:
        await first.close()
    again = await runtime(home, project, ["OK"])
    try:
        assert again.agent.timelines.requested
        await again.send("Continue")
        graph = again.agent.timelines.index.graph(again.session.id)
        assert len(graph["heads"]) == 1
        assert len(graph["nodes"]) >= 2
        assert [n["session"] for n in graph["nodes"]] == [again.session.id] * len(graph["nodes"])
    finally:
        await again.close()


async def test_recording_failure_leaves_a_usable_task_and_retries_the_full_capture(
    folders, monkeypatch
):
    home, project = folders
    events = []
    app = await runtime(
        home, project, [writing("change", "recover.txt", "ok"), "Next"], event_sink=events.append
    )
    try:
        rec = app.agent.timelines
        await rec.start(idle=True)
        original = rec.index.save
        calls = []

        def fail_once(branch, event, previous, paths, label):
            calls.append(paths)
            if len(calls) == 1:
                raise OSError("disk is busy")
            return original(branch, event, previous, paths, label)

        monkeypatch.setattr(rec.index, "save", fail_once)
        assert (await app.send("Recover"))["stop"] == "completed"
        assert (project / "recover.txt").read_text() == "ok"
        assert calls[-1] is None
        assert any("disk is busy" in e.get("message", "") for e in events)
        assert len(rec.index.graph(app.session.id)["nodes"]) == 2
    finally:
        await app.close()


async def test_plain_terminal_can_discover_and_create_a_parked_timeline(folders):
    home, project = folders
    app = await runtime(home, project)
    try:
        lines = []
        commands = SessionCommands(
            app.agent,
            app.config,
            app.tools,
            app.session,
            SimpleNamespace(note=lines.append),
            SimpleNamespace(screen=None),
            None,
        )
        assert await commands.run("/timelines")
        key = app.agent.timelines.branch["head"]
        assert key in lines[-1]
        assert await commands.run(f"/timelines fork {key}")
        branch = next(
            h
            for h in app.agent.timelines.index.graph(app.session.id)["heads"]
            if h["session"] != app.session.id
        )
        assert f"--resume {branch['session']}" in lines[-1]
        assert not Path(app.agent.timelines.index.branch(branch["session"])["workspace"]).exists()
        app.agent.timelines.index.name_assignment(branch["session"], "Cache search results")
        for command in ("/timelines", "/timelines list", "/timelines graph"):
            assert await commands.run(command)
            listing = lines[-1]
            assert "Cache search results" in listing and branch["session"] in listing
            assert key in listing
    finally:
        await app.close()


async def test_cancelling_a_capture_waiter_keeps_the_next_checkpoint_on_its_parent(
    folders, monkeypatch
):
    home, project = folders
    app = await runtime(home, project, ["Done"])
    recorder = app.agent.timelines
    started, finish = threading.Event(), threading.Event()
    save = recorder.index.save

    def delayed(*args):
        started.set()
        assert finish.wait(5)
        return save(*args)

    monkeypatch.setattr(recorder.index, "save", delayed)
    opening = asyncio.create_task(recorder.start(idle=True))
    try:
        assert await asyncio.to_thread(started.wait, 5)
        opening.cancel()
        finish.set()
        with pytest.raises(asyncio.CancelledError):
            await opening
        base = recorder.branch["head"]
        assert recorder.index.branch(app.session.id)["head"] == base
        await app.send("Continue working")
        assert recorder.index.graph(app.session.id)["nodes"][0]["parent"] == base
    finally:
        finish.set()
        await app.close()


async def test_an_occupied_parked_folder_is_never_adopted_and_an_abandoned_pin_is_reclaimed(
    folders,
):
    home, project = folders
    app = await runtime(home, project)
    try:
        rec = app.agent.timelines
        await rec.start(idle=True)
        tree = rec.tree
        child = rec.index.fork(app.session.id, rec.branch["head"])
        path = Path(rec.index.branch(child)["workspace"])
        path.parent.mkdir(mode=0o700, parents=True)
        path.mkdir()
        (path / "mine").write_text("keep this")
        with pytest.raises(GearFifthError, match="already occupied"):
            rec.index.ensure_workspace(child)
        files = rec.index.files(rec.branch)
        (project / "orphan").write_text("object from an interrupted capture")
        orphan = files.capture(tree, [project / "orphan"])
        assert tree != orphan
        delete_session(app.session.directory, child)
        assert (path / "mine").read_text() == "keep this"
        dest = project.parent / "orphaned"
        with pytest.raises(OSError):
            files.materialize(orphan, dest)
        files.materialize(tree, project.parent / "retained")
        assert (project.parent / "retained/base.txt").read_text() == "base"
    finally:
        await app.close()


def test_only_the_generated_checkout_is_exempt_from_its_metadata_ancestor(folders):
    home, _ = folders
    example = Path(".gearfifth/sessions/timelines/workspaces/20261125T133500Z-1a2b3c4d/workspace")
    workspace = home / example
    workspace.mkdir(parents=True)
    (workspace / "code.py").touch()
    assert protected_folder(workspace) is None
    assert not protected_on_disk(workspace, workspace / "code.py")
    assert protected_path(workspace, workspace / ".git/config")
    assert protected_path(workspace, workspace / ".env")
    assert _reach(str(workspace / "code.py"), workspace, workspace, home) is None
    assert _reach(str(workspace / ".git/config"), workspace, workspace, home) == "data"
    assert _reach(str(workspace / ".env"), workspace, workspace, home) == "credential"
    assert protected_folder(home / ".aws" / example) is not None
    assert protected_folder(home / ".git" / example) is not None
    assert protected_folder(workspace.parent) is not None
    assert protected_folder(workspace.parent.parent / "other" / "workspace") is not None
    assert not TimelineIndex(home / ".gearfifth/sessions").database.exists()


async def test_a_lost_index_does_not_redirect_a_fork_to_the_project_or_block_a_regular_session(
    folders,
):
    home, project = folders
    primary = await runtime(home, project)
    try:
        rec = primary.agent.timelines
        await rec.start(idle=True)
        child = rec.index.fork(primary.session.id, rec.branch["head"])
        index = rec.index.database
    finally:
        await primary.close()
    index.rename(index.with_suffix(".missing"))
    with pytest.raises(GearFifthError, match="index.*unavailable"):
        await runtime(home, project, session_id=child, action="resume")
    index.write_bytes(b"damaged index")
    index.chmod(0o600)
    normal = await runtime(home, project, ["Okay"], session_id=primary.session.id, action="resume")
    try:
        assert normal.workspace == project
        assert any("timeline index" in warning for warning in normal.warnings)
        assert (await normal.send("Continue"))["stop"] == "completed"
    finally:
        await normal.close()


async def test_summary_keeps_file_changes_and_groups_quiet_steps_without_losing_fork_points(
    folders,
):
    home, project = folders
    app = await runtime(
        home,
        project,
        [
            tool_reply("read", "read", {"path": "base.txt"}),
            writing("edit", "feature.txt", "one"),
            tool_reply("check", "shell", {"command": "cat feature.txt"}),
            "Checked",
        ],
    )
    try:
        recorder = app.agent.timelines
        await recorder.start(idle=True)
        index, owner = recorder.index, app.session.id
        manual = await app.agent.save_timeline_checkpoint("Read base.txt")
        assert (await app.send("Try it"))["stop"] == "completed"
        graph = index.graph(owner)
        end, check, edit, read, saved, root = graph["nodes"]
        assert saved["id"] == manual and not saved.get("activity_only")
        assert read["activity_only"] and check["activity_only"]
        assert edit["parent"] == read["id"] and edit["summary_parent"] == manual
        assert end["summary_parent"] == edit["id"]
        assert not any(n.get("activity_only") for n in [root, edit, end])
        steps = index.checkpoint_steps(owner, end["id"], grouped=True)["steps"]
        assert any(step.kind == "run" for step in steps)
        assert not any(
            step.kind == "run" for step in index.checkpoint_steps(owner, end["id"])["steps"]
        )
        # A pre-upgrade journal must give exactly the same result, regardless of labels.
        with index.connect() as db:
            db.execute("DELETE FROM checkpoint_events")
        old = TimelineIndex(app.session.directory)
        assert old.graph(owner)["nodes"] == graph["nodes"]
        old.fork(owner, read["id"])
        points = {n["id"]: n for n in old.graph(owner)["nodes"]}
        assert not points[read["id"]].get("activity_only")
        assert "summary_parent" not in points[edit["id"]]
    finally:
        await app.close()


async def test_checkpoint_summary_uses_saved_files_instead_of_command_outcome(folders):
    home, project = folders
    app = await runtime(
        home,
        project,
        [
            tool_reply("changed", "shell", {"command": "echo hello > result.txt"}),
            tool_reply("failed", "shell", {"command": "exit 1"}),
            "Finished",
        ],
    )
    try:
        await app.agent.timelines.start(idle=True)
        await app.send("Check commands")
        index, owner = app.agent.timelines.index, app.session.id
        end, failed, changed, _ = index.graph(owner)["nodes"]
        assert not changed.get("activity_only")
        assert failed["activity_only"]
        assert end["summary_parent"] == changed["id"]
        steps = index.checkpoint_steps(owner, end["id"], grouped=True)["steps"]
        assert any(s.kind == "run" and s.mark == "failed" for s in steps)
    finally:
        await app.close()
