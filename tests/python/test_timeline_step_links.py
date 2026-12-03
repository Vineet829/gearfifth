"""The Activity inspector follows one journal lineage when viewing or retrying work."""

import asyncio
from pathlib import Path
from types import SimpleNamespace

import pytest
import test_timelines
from test_terminal_panel import ALL, find, panel_for, texts
from test_timeline_control import WaitingProvider, wait_for_state
from test_timelines import runtime, writing

from gearfifth.activity import ActivityModel
from gearfifth.commands import SessionCommands
from gearfifth.config import default_config
from gearfifth.panel_controls import PanelControls
from gearfifth.providers.scripted import tool_reply
from gearfifth.runtime import RuntimeFactories, open_runtime
from gearfifth.session import delete_session
from gearfifth.timeline_runs import TimelineRuns
from gearfifth.timeline_steps import step_range

folders = test_timelines.folders


async def test_one_terminal_steers_two_dispatched_forks_and_can_branch_again_from_a_result(folders):
    home, project = folders
    primary = await runtime(home, project)
    recorder = primary.agent.timelines
    source = primary.session.id
    gates, notices = {}, []

    async def open_branch(session, path, sink, approve):
        ready, release, contents = gates[session]
        provider = WaitingProvider(
            ready, release, [writing("try", "candidate.txt", contents), f"Chose {contents}"]
        )
        return await open_runtime(
            {**default_config(), "mode": "build", "approval": "auto"},
            path,
            home=home,
            session_id=session,
            action="resume",
            event_sink=sink,
            approver=approve,
            factories=RuntimeFactories(provider=lambda *a, **kw: provider),
        )

    async def approve(request):
        pytest.fail("Both isolated fixture branches have auto approval")

    runs = TimelineRuns(open_branch, approve, notices.append)
    terminal = SimpleNamespace(timeline_runs=runs)
    commands = SessionCommands(
        primary.agent,
        {},
        None,
        primary.session,
        SimpleNamespace(note=notices.append),
        terminal,
        None,
    )
    controls = PanelControls(primary, commands)

    async def graph():
        controls.timeline_graph()
        await asyncio.gather(*tuple(controls._tasks))
        return controls._timeline_cache.value

    try:
        origin = await primary.agent.save_timeline_checkpoint("Two alternatives")
        left, right = [recorder.index.fork(source, origin) for _ in range(2)]
        for branch, contents in ((left, "first"), (right, "second")):
            gates[branch] = (asyncio.Event(), asyncio.Event(), contents)
            await commands.run(f"/timelines run {branch} Try {contents}")
        await asyncio.wait_for(
            asyncio.gather(*(ready.wait() for ready, _, _ in gates.values())), 10
        )
        active = {h["session"]: h for h in (await graph())["heads"]}
        assert active[left]["live"]["state"] == active[right]["live"]["state"] == "running"
        assert active[left]["run_state"] == active[right]["run_state"] == "running"
        live = active[left]["live"]

        async def act(verb):
            result = await controls.control_timeline(left, verb, live["task_seq"], live["instance"])
            assert result.ok, result.words

        await act("hold")
        for _, release, _ in gates.values():
            release.set()
        await wait_for_state(recorder, left, "held")
        await asyncio.wait_for(runs.runs[right].worker, 10)
        heads = {h["session"]: h for h in (await graph())["heads"]}
        assert heads[left]["live"]["state"] == "held"
        assert (
            heads[right]["run_state"] == "completed"
            and "Chose second" in heads[right]["run_detail"]
        )
        right_path = Path(recorder.index.branch(right)["workspace"])
        left_path = Path(recorder.index.branch(left)["workspace"])
        assert (right_path / "candidate.txt").read_text() == "second"
        assert not (left_path / "candidate.txt").exists()
        await act("step")
        await wait_for_state(recorder, left, "held")
        assert (left_path / "candidate.txt").read_text() == "first"
        await act("resume")
        await asyncio.wait_for(runs.runs[left].worker, 10)

        finished = await graph()
        both = {h["session"]: h for h in finished["heads"]}
        assert both[left]["run_state"] == both[right]["run_state"] == "completed"
        assert both[left]["node"] != both[right]["node"]
        assert both[source]["node"] == origin and not (project / "candidate.txt").exists()
        edit = next(
            n
            for n in finished["nodes"]
            if n["session"] == right
            and any(
                "candidate.txt" in step.text
                for step in recorder.index.checkpoint_steps(source, n["id"])["steps"]
            )
        )
        again = await controls.fork_timeline(edit["id"])
        assert again.ok
        third_path = await asyncio.to_thread(recorder.index.ensure_workspace, again.value)
        assert (third_path / "candidate.txt").read_text() == "second"
        assert (left_path / "candidate.txt").read_text() == "first"
    finally:
        for _, release, _ in gates.values():
            release.set()
        await runs.close()
        await primary.close()


async def test_inspect_a_failed_step_and_fork_before_its_operation_without_touching_other_lanes(
    folders,
):
    home, project = folders
    app = await runtime(
        home,
        project,
        [
            writing("first", "first.txt", "first"),
            "Created",
            tool_reply("bad", "read", {"path": "absent.txt"}),
            "Missing",
        ],
    )
    try:
        rec = app.agent.timelines
        await rec.start(idle=True)
        await app.send("Make the first file")
        prior = rec.branch["head"]
        await app.send("Read the absent file")
        model = ActivityModel()
        for e in app.session.events:
            model.feed(e)
        activity = model.snapshot_for_terminal(model.now)
        failed = next(
            step for step in activity.timeline if step.mark == "failed" and "bad" in step.step_ids
        )
        controls = PanelControls(app)
        first, last = step_range(failed)
        after = await controls.step_checkpoint(app.session.id, first, last)
        assert after.ok and after.value["point"] != prior
        seen = await controls.checkpoint_steps(after.value["point"])
        assert seen.ok and failed.key in [step.key for step in seen.value["steps"]]
        assert not any("first.txt" in step.text for step in seen.value["steps"])
        retry = await controls.step_checkpoint(app.session.id, first, last, fork_before=True)
        assert retry.ok and retry.value["point"] == prior
        child_id = retry.value["child"]
        assert rec.index.branch(child_id)["base"] == prior
        child = await runtime(
            home,
            project,
            [writing("alternative", "alt.txt", "fresh"), "Done"],
            session_id=child_id,
            action="resume",
        )
        try:
            await child.send("Take a different path")
            other = PanelControls(child)
            edit = next(
                e["seq"]
                for e in child.session.events
                if e["kind"]["type"] == "tool_finished"
                and e["kind"]["result"]["call_id"] == "alternative"
            )
            standalone = await other.step_checkpoint(child_id, edit, edit)
            assert standalone.ok and standalone.value["point"].startswith(child_id + ":")
            steps = (await other.checkpoint_steps(standalone.value["point"])).value["steps"]
            assert any("alt.txt" in s.text for s in steps) and not any(
                "absent.txt" in s.text for s in steps
            )
            assert not (project / "alt.txt").exists()
            assert (child.workspace / "first.txt").read_text() == "first"
            assert not any(
                e["kind"].get("text") == "Read the absent file" for e in child.session.events
            )
            foreign = await other.step_checkpoint(app.session.id, first, last)
            assert not foreign.ok
        finally:
            await child.close()
        ancestor_id = next(
            n["id"]
            for n in rec.index.graph(app.session.id)["nodes"]
            if n["session"] == app.session.id
            and n["label"]
            not in ("Starting workspace", "Make the first file", "Read the absent file")
            and n["seq"] < int(prior.split(":")[-1])
        )
        await app.close()
        delete_session(app.session.directory, app.session.id)
        assert any(
            "first.txt" in s.text
            for s in rec.index.checkpoint_steps(child_id, ancestor_id)["steps"]
        )
    finally:
        await app.close()


async def test_step_inspector_opens_exact_checkpoint_and_selects_new_retry_branch(folders):
    home, project = folders
    app = await runtime(home, project, [writing("file", "new.txt", "made"), "Done"])
    try:
        await app.agent.timelines.start(idle=True)
        await app.send("Create the file")
        controls = PanelControls(app)
        panel, _, _, _ = panel_for(ALL["idle"])
        panel.restore_session(app.session.id, app.session.events)
        panel.controls = controls
        panel.enter()
        event = next(
            s
            for s in panel.snapshot(refresh=True).timeline
            if "file" in s.step_ids and s.result_seq
        )
        parent = "event:" + event.key
        panel.act(("open", parent))
        shown = panel.drawn(46, 40)
        target = shown.targets.at(6, find(shown, "View checkpoint after step"))
        panel.click(target.action)
        for _ in range(100):
            await asyncio.sleep(0.01)
            if panel.view.page == "timelines":
                break
        assert panel.view.chosen == f"checkpoint:{app.session.id}:{event.result_seq}"
        panel.escape()
        if panel.view.opened != parent:
            panel.act(("open", parent))
        shown = panel.drawn(46, 40)
        panel.click(shown.targets.at(6, find(shown, "Create branch before this step")).action)
        for _ in range(300):
            await asyncio.sleep(0.01)
            if panel.view.graph_heads:
                break
        assert panel.view.chosen.startswith("head:")
        child = panel.view.chosen.removeprefix("head:")
        assert app.agent.timelines.index.branch(child)["base"] == app.session.id + ":1"
        assert not Path(app.agent.timelines.index.branch(child)["workspace"]).exists()
        if controls._tasks:
            await asyncio.gather(*controls._tasks)
    finally:
        await app.close()


async def test_graph_explains_a_home_workspace_and_never_starts_a_scan_when_browsed(
    folders, monkeypatch
):
    home, _ = folders
    app = await runtime(home, home)
    try:
        rec = app.agent.timelines

        def unexpected(*args, **kwargs):
            pytest.fail("browsing the home graph attempted a workspace scan")

        monkeypatch.setattr(rec.index, "save", unexpected)
        controls = PanelControls(app)
        received = []
        controls.notify = received.append
        controls.timeline_graph()
        await asyncio.gather(*tuple(controls._tasks))
        assert received[-1].ok and received[-1].value["scope_blocked"]
        assert not rec.index.database.exists()
        panel, _, _, _ = panel_for(ALL["idle"])
        panel._receive_graph(received[-1])
        panel.view.page = "timelines"
        shown = " ".join(" ".join(texts(panel.drawn(42, 14))).split())
        assert "your home folder" in shown and "your project folder" in shown
        assert not rec.requested
    finally:
        await app.close()
