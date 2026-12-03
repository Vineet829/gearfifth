"""Dependency scheduling respects observed worker outcomes and isolated file scope."""

import asyncio
import json

import pytest
from test_core import Provider, answer, call, setup
from test_teams import edits, workers

from gearfifth.protocol import GearFifthError


def task(name, *files, depends_on=None):
    value = {"name": name, "prompt": f"Work as {name}", "files": list(files)}
    if depends_on is not None:
        value["depends_on"] = depends_on
    return value


def team_setup(tmp_path, **options):
    return setup(tmp_path, [], teams={"enabled": True, "max_requests": 30, **options})


@pytest.mark.parametrize(
    "tasks",
    [
        [task("a", "x", depends_on="b"), task("b", "x")],
        [task("a", "x", depends_on=["missing"])],
        [task("a", "x", depends_on=["a"])],
        [task("a", "x", depends_on=["b", "b"]), task("b", "x")],
        [task("a", "x", depends_on=["b"]), task("b", "x", depends_on=["a"])],
        [task("a", "x", depends_on=[1]), task("b", "x")],
    ],
)
async def test_invalid_dependency_graph_refuses_before_staging_or_model_call(tmp_path, tasks):
    agent, provider, session, workspace, _ = team_setup(tmp_path)
    (workspace / "x").write_text("old")
    factories = []
    agent.provider_factory = lambda: factories.append(True)
    try:
        before = list(session.events)
        with pytest.raises(GearFifthError) as caught:
            await agent.run_team(tasks)
        assert caught.value.code == "invalid_arguments"
        assert session.events == before and not factories and not provider.requests
        assert not agent.teams.store.root.exists()
        assert (workspace / "x").read_text() == "old"
    finally:
        agent.close()
        session.close()


async def test_shared_write_scopes_are_visible_before_team_approval_and_dispatch(tmp_path):
    agent, _, session, workspace, _ = team_setup(tmp_path)
    source = workspace / "record.txt"
    source.write_text("original")
    starts, questions = [], []
    agent.provider_factory = lambda: starts.append(True)

    def decline(request):
        questions.append(request["action"]["summary"])
        return False

    agent.approver = decline
    try:
        with pytest.raises(GearFifthError, match="declined"):
            await agent.run_team(
                [
                    task("join", "record.txt", depends_on=["left", "right"]),
                    task("left", "./record.txt", depends_on=["root"]),
                    task("right", str(source), depends_on=["root"]),
                    task("root", "record.txt"),
                ]
            )
        assert questions == [
            'Independent subagents share writable files.\n"record.txt" — left and right'
        ]
        assert not starts and not agent.teams.store.root.exists()
        assert source.read_text() == "original"
    finally:
        agent.close()
        session.close()


async def test_shared_file_with_read_only_profile_has_no_overlap_notice(tmp_path):
    from test_worker_profiles import worker_profile

    agent, _, session, workspace, _ = team_setup(tmp_path)
    (workspace / "record.txt").write_text("original")
    worker_profile(workspace, name="observer", tools=["read"])
    agent.profiles.reload()
    questions = []
    agent.approver = lambda request: questions.append(request["action"]["summary"]) or True
    workers(agent, [answer()], [answer()])
    try:
        status = await agent.run_team(
            [task("writer", "record.txt"), {**task("reader", "record.txt"), "profile": "observer"}]
        )
        assert status["state"] == "ready" and status["requests"] == 2
        assert len(questions) == 1 and "reader: observer" in questions[0]
        assert "share writable files" not in questions[0]
    finally:
        agent.close()
        session.close()


async def test_dependency_receives_only_declared_ancestor_files_and_parent_stays_unchanged(
    tmp_path,
):
    agent, _, session, workspace, _ = team_setup(tmp_path)
    (workspace / "a").write_text("old")
    (workspace / "b").write_text("separate")
    upstream = [
        call("read", {"path": "a"}),
        call("edit", {"path": "a", "old": "old", "new": "first"}),
        call("write", {"path": "b", "content": "PRIVATE_ANCESTOR_OUTPUT"}),
        answer("PREDECESSOR_SUMMARY_MARKER; checks were not run."),
    ]
    downstream = [
        call("read", {"path": "b"}),
        *edits("a", "first", "final"),
    ]
    providers = workers(agent, upstream, downstream)
    try:
        result = await agent.run_team(
            [task("downstream", "a", depends_on=["upstream"]), task("upstream", "a", "b")]
        )
        assert result["state"] == "ready", result
        assert result["requests"] == 8
        assert not result["conflicts"]
        child_requests = json.dumps(providers[1].requests)
        assert "PREDECESSOR_SUMMARY_MARKER" in child_requests
        assert "unverified" in child_requests.lower()
        assert "PRIVATE_ANCESTOR_OUTPUT" not in child_requests
        manifest = agent.teams.store.load(result["id"])
        child = manifest["workers"][0]
        child_root = agent.teams.store.path(result["id"]).parent / "downstream" / "workspace"
        assert (child_root / "a").read_text() == "final"
        assert not (child_root / "b").exists()
        assert (workspace / "a").read_text() == "old"
        proposal = next(row for row in result["changes"] if row["path"] == "a")
        assert proposal["base"] == child["baseline"]["a"]
        assert proposal["subagents"] == ["downstream"]
        assert (await agent.integrate_team(result["id"]))["state"] == "integrated"
        assert (workspace / "a").read_text() == "final"
    finally:
        agent.close()
        session.close()


@pytest.mark.parametrize("revert", [False, True])
async def test_completed_descendant_supersedes_ancestor_even_when_it_makes_no_net_change(
    tmp_path, revert
):
    agent, _, session, workspace, _ = team_setup(tmp_path)
    (workspace / "a").write_text("original")
    workers(
        agent,
        edits("a", "original", "ancestor"),
        edits("a", "ancestor", "original") if revert else [answer("Keep inherited work")],
    )
    try:
        result = await agent.run_team(
            [task("ancestor", "a"), task("child", "a", depends_on=["ancestor"])]
        )
        assert result["state"] == "ready" and not result["conflicts"]
        manifest = agent.teams.store.load(result["id"])
        child_proposal = manifest["workers"][1]["proposals"][0]
        assert (child_proposal["base"] == child_proposal["after"]) is revert
        if revert:
            assert result["changes"] == []
        else:
            assert result["changes"][0]["subagents"] == ["child"]
        # Reconstructing a interrupted final save must not revive an ancestor proposal.
        manifest["proposals"] = []
        await agent.teams.store.save(manifest, "running")
        restored = agent.team_status(result["id"])
        assert restored["changes"] == result["changes"]
        assert (workspace / "a").read_text() == "original"
    finally:
        agent.close()
        session.close()


async def test_failed_prerequisite_blocks_descendants_without_provider_calls_but_independent_finishes(
    tmp_path,
):
    agent, _, session, workspace, _ = team_setup(tmp_path)
    (workspace / "a").write_text("old")
    (workspace / "b").write_text("old")
    providers = workers(
        agent, [[GearFifthError("provider", "fixture failure")]], edits("b", "old", "new")
    )
    try:
        result = await agent.run_team(
            [
                task("failure", "a"),
                task("dependent", "a", depends_on=["failure"]),
                task("descendant", "a", depends_on=["dependent"]),
                task("independent", "b"),
            ]
        )
        states = {worker["name"]: worker["state"] for worker in result["subagents"]}
        assert states["dependent"] == states["descendant"] == "blocked"
        assert states["independent"] == "completed" and states["failure"] != "completed"
        assert result["state"] == "partial"
        assert result["requests"] == 4
        assert [len(provider.requests) for provider in providers] == [1, 3]
        assert [row["path"] for row in result["changes"]] == ["b"]
    finally:
        agent.close()
        session.close()


async def test_conflicting_ancestors_block_join_before_provider_creation(tmp_path):
    agent, _, session, workspace, _ = team_setup(tmp_path)
    (workspace / "a").write_text("old")
    providers = workers(agent, edits("a", "old", "one"), edits("a", "old", "two"))
    try:
        result = await agent.run_team(
            [
                task("left", "a"),
                task("right", "a"),
                task("join", "a", depends_on=["left", "right"]),
            ]
        )
        assert result["state"] == "conflicted" and result["conflicts"] == ["a"]
        assert result["subagents"][2]["state"] == "blocked"
        assert "conflict" in result["subagents"][2]["error"].lower()
        assert result["requests"] == 6 and len(providers) == 2
        assert (workspace / "a").read_text() == "old"
    finally:
        agent.close()
        session.close()


async def test_cancellation_does_not_create_unstarted_dependent_or_independent_providers(tmp_path):
    agent, _, session, workspace, _ = team_setup(tmp_path, max_workers=1)
    (workspace / "a").write_text("old")
    started = asyncio.Event()
    created = []

    class WaitingProvider(Provider):
        async def stream(self, request, cancel=None):
            self.requests.append(request)
            started.set()
            await cancel.wait()
            raise GearFifthError("cancelled", "Stopped fixture")
            yield

    def create():
        provider = WaitingProvider([])
        created.append(provider)
        return provider

    agent.provider_factory = create
    stopped = asyncio.Event()
    pending = asyncio.create_task(
        agent.run_team(
            [task("first", "a"), task("child", "a", depends_on=["first"]), task("other", "a")],
            stopped,
        )
    )
    try:
        await asyncio.wait_for(started.wait(), 2)
        stopped.set()
        result = await asyncio.wait_for(pending, 2)
        assert len(created) == 1 and result["requests"] == 1
        assert all(worker["state"] == "cancelled" for worker in result["subagents"])
        assert result["state"] == "cancelled"
    finally:
        stopped.set()
        await asyncio.gather(pending, return_exceptions=True)
        agent.close()
        session.close()


async def test_exhausted_shared_budget_does_not_create_queued_providers(tmp_path):
    agent, _, session, workspace, _ = team_setup(tmp_path, max_requests=1, max_workers=3)
    (workspace / "a").write_text("old")
    created = []

    def create():
        provider = Provider([answer("Finished")])
        created.append(provider)
        return provider

    agent.provider_factory = create
    try:
        result = await agent.run_team(
            [task("first", "a"), task("child", "a", depends_on=["first"]), task("other", "a")]
        )
        assert len(created) == 1 and result["requests"] == 1
        assert [row["state"] for row in result["subagents"]] == [
            "completed",
            "request_limit",
            "request_limit",
        ]
    finally:
        agent.close()
        session.close()


async def test_ready_dependent_starts_before_unrelated_slow_branch_finishes(tmp_path):
    agent, _, session, workspace, _ = team_setup(tmp_path, max_workers=2)
    (workspace / "a").write_text("old")
    release, child_started = asyncio.Event(), asyncio.Event()
    active, maximum = 0, 0

    class OrderedProvider(Provider):
        def __init__(self, name):
            super().__init__([answer("Finished " + name)])
            self.name = name

        async def stream(self, request, cancel=None):
            nonlocal active, maximum
            active += 1
            maximum = max(maximum, active)
            try:
                if self.name == "slow":
                    await release.wait()
                elif self.name == "child":
                    assert not release.is_set()
                    child_started.set()
                async for event in super().stream(request, cancel):
                    yield event
            finally:
                active -= 1

    providers = iter(OrderedProvider(name) for name in ("slow", "fast", "child"))
    agent.provider_factory = lambda: next(providers)
    pending = asyncio.create_task(
        agent.run_team(
            [task("slow", "a"), task("fast", "a"), task("child", "a", depends_on=["fast"])]
        )
    )
    try:
        await asyncio.wait_for(child_started.wait(), 2)
        release.set()
        result = await pending
        assert result["state"] == "ready" and result["requests"] == 3
        assert maximum == 2
    finally:
        release.set()
        await asyncio.gather(pending, return_exceptions=True)
        agent.close()
        session.close()


@pytest.mark.parametrize("failure", ["baseline", "blob"])
async def test_invalid_predecessor_snapshot_blocks_before_provider_creation(
    tmp_path, monkeypatch, failure
):
    agent, _, session, workspace, _ = team_setup(tmp_path)
    (workspace / "a").write_text("old")
    created = []

    def create():
        provider = Provider(edits("a", "old", "first"))
        created.append(provider)
        return provider

    agent.provider_factory = create
    if failure == "baseline":
        snapshot = agent.teams._snapshot

        def changed_parent(worker, cancel):
            if worker["name"] == "child":
                (workspace / "a").write_text("external")
            return snapshot(worker, cancel)

        monkeypatch.setattr(agent.teams, "_snapshot", changed_parent)
    else:
        get_blob = session.get_blob

        def damaged_blob(digest, **options):
            if "max_bytes" in options:
                (session.path.with_suffix(".checkpoints") / digest).write_bytes(b"damaged")
            return get_blob(digest, **options)

        monkeypatch.setattr(session, "get_blob", damaged_blob)
    try:
        result = await agent.run_team(
            [task("first", "a"), task("child", "a", depends_on=["first"])]
        )
        assert len(created) == 1 and result["requests"] == 3
        child = result["subagents"][1]
        assert child["state"] == "blocked" and child["blocked_by"] == ["first"]
        assert (
            "baseline" in child["error"] if failure == "baseline" else "damaged" in child["error"]
        )
        assert (workspace / "a").read_text() == ("external" if failure == "baseline" else "old")
    finally:
        agent.close()
        session.close()


async def test_read_revoked_during_handoff_prevents_delivery_and_provider_creation(
    tmp_path, monkeypatch
):
    import threading

    agent, _, session, workspace, _ = team_setup(tmp_path)
    (workspace / "a").write_text("old")
    providers = workers(agent, edits("a", "old", "first"))
    started, release = asyncio.Event(), threading.Event()
    loop, get_blob = asyncio.get_running_loop(), session.get_blob

    def paused_blob(digest, **options):
        if "max_bytes" in options:
            loop.call_soon_threadsafe(started.set)
            if not release.wait(5):
                raise AssertionError("Test did not release handoff")
        return get_blob(digest, **options)

    monkeypatch.setattr(session, "get_blob", paused_blob)
    pending = asyncio.create_task(
        agent.run_team([task("first", "a"), task("child", "a", depends_on=["first"])])
    )
    try:
        await asyncio.wait_for(started.wait(), 2)
        agent.policy.set_denied_tools({"read"})
        release.set()
        result = await pending
        assert result["subagents"][1]["state"] == "blocked"
        assert result["subagents"][1]["blocked_by"] == ["first"]
        assert "denied" in result["subagents"][1]["error"]
        assert result["requests"] == 3 and len(providers[0].requests) == 3
        child_root = agent.teams.store.path(result["id"]).parent / "child"
        assert not child_root.exists()
        assert (workspace / "a").read_text() == "old"
    finally:
        release.set()
        await asyncio.gather(pending, return_exceptions=True)
        agent.close()
        session.close()


@pytest.mark.parametrize("direct_cancel", [False, True])
async def test_unfinished_async_factory_is_cancelled_before_child_start(tmp_path, direct_cancel):
    agent, _, session, workspace, _ = team_setup(tmp_path)
    (workspace / "a").write_text("old")
    entered, finished, stopped = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def create():
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            finished.set()

    agent.provider_factory = create
    pending = asyncio.create_task(
        agent.run_team([task("first", "a"), task("child", "a", depends_on=["first"])], stopped)
    )
    try:
        await asyncio.wait_for(entered.wait(), 2)
        if direct_cancel:
            pending.cancel()
        else:
            stopped.set()
        result = await asyncio.wait_for(pending, 2)
        assert result["state"] == "cancelled" and result["requests"] == 0
        assert finished.is_set()
        assert all(row["state"] == "cancelled" for row in result["subagents"])
        assert (workspace / "a").read_text() == "old"
    finally:
        stopped.set()
        await asyncio.gather(pending, return_exceptions=True)
        agent.close()
        session.close()


async def test_factory_ignoring_cancellation_blocks_new_team_until_unused_provider_disposed(
    tmp_path, monkeypatch
):
    from gearfifth.core import teams

    monkeypatch.setattr(teams, "PROVIDER_INIT_CANCEL_SECONDS", 0)
    agent, _, session, workspace, _ = team_setup(tmp_path)
    (workspace / "a").write_text("old")
    entered, ignored, release, disposed = (asyncio.Event() for _ in range(4))
    stopped = asyncio.Event()

    class UnusedProvider(Provider):
        def close(self):
            disposed.set()

    async def create():
        entered.set()
        try:
            await release.wait()
        except asyncio.CancelledError:
            ignored.set()
            await release.wait()
        return UnusedProvider([])

    agent.provider_factory = create
    pending = asyncio.create_task(agent.run_team([task("first", "a")], stopped))
    try:
        await asyncio.wait_for(entered.wait(), 2)
        stopped.set()
        result = await asyncio.wait_for(pending, 2)
        await asyncio.wait_for(ignored.wait(), 2)
        assert result["state"] == "cancelled" and result["requests"] == 0
        assert "cleanup is incomplete" in result["subagents"][0]["error"]
        with pytest.raises(GearFifthError) as caught:
            await agent.run_team([task("another", "a")])
        assert caught.value.code == "busy"
        release.set()
        await asyncio.wait_for(disposed.wait(), 2)
        workers(agent, [answer("Done")])
        assert (await agent.run_team([task("another", "a")]))["state"] == "ready"
    finally:
        release.set()
        stopped.set()
        await asyncio.gather(pending, *agent.teams._provider_cleanup, return_exceptions=True)
        agent.close()
        session.close()
