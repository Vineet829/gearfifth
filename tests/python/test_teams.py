import asyncio
import copy
import json

import pytest
from test_core import Provider, answer, call, setup

from gearfifth.core import Agent
from gearfifth.core.history import Conversation
from gearfifth.core.team_worker import RequestBudget
from gearfifth.protocol import GearFifthError
from gearfifth.session import Session
from gearfifth.tools import ToolRegistry


def tasks(*files):
    return [
        {"name": f"worker{index}", "prompt": f"Update {path}", "files": [path]}
        for index, path in enumerate(files)
    ]


def workers(agent, *replies):
    providers = [Provider(reply) for reply in replies]
    pending = iter(providers)
    agent.provider_factory = lambda: next(pending)
    return providers


def edits(path, old, new):
    return [
        call("read", {"path": path}),
        call("edit", {"path": path, "old": old, "new": new}),
        answer("Changed; tests were not run."),
    ]


def test_shared_budget_reservation_is_atomic_and_charges_failed_native_attempts():
    async def scenario():
        report = {"model_calls": 2, "usage": {}}
        budget = RequestBudget(3, report)
        assert sum(await asyncio.gather(*(budget.reserve() for _ in range(30)))) == 3
        budget.finish({"input_tokens": 999, "coverage": {"attempts": 2, "incomplete_attempts": 1}})
        assert report["model_calls"] == 5
        assert report["usage"]["input_tokens"] == 999
        assert budget.usage["coverage"]["incomplete_attempts"] == 1

    asyncio.run(scenario())


def test_workers_stage_independently_and_integration_uses_parent_approval_checkpoint_undo(tmp_path):
    async def scenario():
        agent, _, session, workspace, _ = setup(tmp_path, [], teams={"enabled": True})
        (workspace / "a.py").write_text("a = 1\n")
        (workspace / "b.py").write_text("b = 1\n")
        providers = workers(agent, edits("a.py", "1", "2"), edits("b.py", "1", "3"))
        approvals = []

        def approve(request):
            approvals.append(copy.deepcopy(request))
            return True

        agent.approver = approve
        result = await agent.run_team(tasks("a.py", "b.py"))
        assert result["state"] == "ready", result
        assert result["requests"] == 6 and result["usage"]["input_tokens"] == 480
        assert (workspace / "a.py").read_text() == "a = 1\n"
        assert (workspace / "b.py").read_text() == "b = 1\n"
        assert all(
            str(workspace) not in request["system"]
            for provider in providers
            for request in provider.requests
        )
        assert all(
            {spec["name"] for spec in provider.requests[0]["tools"]}
            <= {"read", "list", "glob", "grep", "map", "write", "edit", "update_plan"}
            for provider in providers
        )
        merged = await agent.integrate_team(result["id"])
        assert merged["state"] == "integrated", merged
        assert (workspace / "a.py").read_text() == "a = 2\n"
        assert (workspace / "b.py").read_text() == "b = 3\n"
        assert (
            len(
                [
                    request
                    for request in approvals
                    if request["action"]["cwd"] == str(workspace)
                    and request["action"]["call"]["name"] == "write"
                ]
            )
            == 2
        )
        assert Conversation.from_events(session.events).messages == agent.conversation.messages
        undone = await agent.undo()
        assert len(undone["restored"]) == 2
        assert (workspace / "a.py").read_text() == "a = 1\n"
        assert (workspace / "b.py").read_text() == "b = 1\n"
        agent.close()
        session.close()

    asyncio.run(scenario())


def test_conflicting_workers_and_stale_parent_refuse_before_any_parent_write(tmp_path):
    async def scenario():
        agent, _, session, workspace, _ = setup(tmp_path, [], teams={"enabled": True})
        source = workspace / "a"
        source.write_text("old")
        workers(agent, edits("a", "old", "one"), edits("a", "old", "two"))
        result = await agent.run_team(tasks("a", "a"))
        assert result["state"] == "conflicted" and result["conflicts"] == ["a"]
        with pytest.raises(GearFifthError, match="conflict-free"):
            await agent.integrate_team(result["id"])
        assert source.read_text() == "old"
        workers(agent, edits("a", "old", "fresh"))
        result = await agent.run_team(tasks("a"))
        source.write_text("external")
        with pytest.raises(GearFifthError, match="changed since staging"):
            await agent.integrate_team(result["id"])
        assert source.read_text() == "external"
        agent.close()
        session.close()

    asyncio.run(scenario())


def test_worker_cannot_escape_scope_read_parent_or_execute_commands(tmp_path):
    async def scenario():
        agent, _, session, workspace, _ = setup(tmp_path, [], teams={"enabled": True})
        (workspace / "a").write_text("old")
        (workspace / "private-not-in-scope").write_text("PRIVATE_MARKER")
        providers = workers(
            agent,
            [
                call("write", {"path": "outside-scope", "content": "bad"}),
                call("read", {"path": str(workspace / "private-not-in-scope")}),
                call("shell", {"command": "touch bad"}),
                answer("No changes"),
            ],
        )
        result = await agent.run_team(tasks("a"))
        assert result["changes"] == []
        assert not (workspace / "outside-scope").exists()
        observed = json.dumps(providers[0].requests)
        assert "PRIVATE_MARKER" not in observed
        assert "outside the subagent's declared scope" in observed
        assert "Tool is explicitly denied" in observed
        agent.close()
        session.close()

    asyncio.run(scenario())


@pytest.mark.parametrize("mode", ["plan", "tdd"])
def test_read_only_and_tdd_modes_refuse_writable_team_before_requests(tmp_path, mode):
    agent, provider, session, workspace, _ = setup(tmp_path, [], mode=mode, teams={"enabled": True})
    (workspace / "a").write_text("old")
    with pytest.raises(GearFifthError, match="Build"):
        asyncio.run(agent.run_team(tasks("a")))
    assert provider.requests == []
    assert not (session.directory / "teams").exists()
    agent.close()
    session.close()


def test_team_shared_request_cap_and_parent_final_reply_reservation(tmp_path):
    async def scenario():
        task_list = tasks("a", "b")
        agent, parent, session, workspace, _ = setup(
            tmp_path,
            [call("team", {"tasks": task_list}), answer("Parent final reply")],
            teams={"enabled": True, "max_requests": 8},
        )
        agent.limits["max_turns"] = 4
        (workspace / "a").write_text("old")
        (workspace / "b").write_text("old")
        children = workers(
            agent, [call("read", {"path": "a"})] * 8, [call("read", {"path": "b"})] * 8
        )
        report = await agent.run_task("delegate these edits")
        assert report["stop"] == "completed", report
        assert report["model_calls"] == 4
        assert sum(len(provider.requests) for provider in children) == 2
        assert len(parent.requests) == 2
        assert report["usage"]["input_tokens"] == 320
        assert report["usage"]["coverage"]["attempts"] == 4
        agent.close()
        session.close()

    asyncio.run(scenario())


def test_staged_team_recovery_is_inspectable_and_requires_explicit_integration(tmp_path):
    async def scenario():
        agent, _, session, workspace, _ = setup(tmp_path, [], teams={"enabled": True})
        source = workspace / "a"
        source.write_text("old")
        workers(agent, edits("a", "old", "new"))
        result = await agent.run_team(tasks("a"))
        identifier, directory, config = session.id, session.directory, copy.deepcopy(agent.config)
        agent.close()
        session.close()
        with Session(directory, identifier, resume=True) as resumed:
            registry = ToolRegistry(workspace, config)
            restored = Agent(
                config, workspace, Provider([]), registry, resumed, approver=lambda request: True
            )
            assert restored.team_status(result["id"])["state"] == "ready"
            assert source.read_text() == "old"
            merged = await restored.integrate_team(result["id"])
            assert merged["state"] == "integrated" and source.read_text() == "new"
            again = await restored.integrate_team(result["id"])
            assert again["applied"] == ["a"]
            restored.close()
            await registry.close()

    asyncio.run(scenario())


def test_new_or_changed_folder_guidance_blocks_integration(tmp_path):
    async def scenario():
        agent, _, session, workspace, _ = setup(tmp_path, [], teams={"enabled": True})
        (workspace / "a").write_text("old")
        workers(agent, edits("a", "old", "new"))
        result = await agent.run_team(tasks("a"))
        (workspace / "AGENTS.md").write_text("New instructions")
        with pytest.raises(GearFifthError, match="guidance.*changed"):
            await agent.integrate_team(result["id"])
        assert (workspace / "a").read_text() == "old"
        agent.close()
        session.close()

    asyncio.run(scenario())


def test_cancel_stops_all_workers_and_preserves_partial_native_usage(tmp_path):
    async def scenario():
        agent, _, session, workspace, _ = setup(tmp_path, [], teams={"enabled": True})
        for path in ("a", "b"):
            (workspace / path).write_text("old")
        started = [asyncio.Event(), asyncio.Event()]
        closed = []

        class WaitingProvider(Provider):
            def __init__(self, index):
                super().__init__([])
                self.index = index

            async def stream(self, request, cancel=None):
                started[self.index].set()
                try:
                    await cancel.wait()
                    yield {"type": "usage", "usage": {"input_tokens": 999}}
                    raise GearFifthError("cancelled", "Stopped")
                finally:
                    closed.append(self.index)

        providers = iter([WaitingProvider(0), WaitingProvider(1)])
        agent.provider_factory = lambda: next(providers)
        stopped = asyncio.Event()
        pending = asyncio.create_task(agent.run_team(tasks("a", "b"), stopped))
        await asyncio.wait_for(asyncio.gather(*(event.wait() for event in started)), 2)
        live = agent.team_status()["teams"][0]
        assert live["requests"] == 2 and live["unaccounted_calls"] == 2
        assert live["usage"]["coverage"]["incomplete_attempts"] == 2
        stopped.set()
        result = await asyncio.wait_for(pending, 2)
        assert sorted(closed) == [0, 1]
        assert result["state"] == "cancelled"
        assert result["usage"]["input_tokens"] == 1998
        assert result["usage"]["coverage"]["incomplete_attempts"] == 2
        assert agent.report()["model_calls"] == 2
        assert (workspace / "a").read_text() == "old"
        agent.close()
        session.close()

    asyncio.run(scenario())


def test_partial_integration_and_explicit_retry_do_not_repeat_already_applied_file(tmp_path):
    async def scenario():
        agent, _, session, workspace, _ = setup(tmp_path, [], teams={"enabled": True})
        for path in ("a", "b"):
            (workspace / path).write_text("old")
        workers(agent, edits("a", "old", "one"), edits("b", "old", "two"))
        result = await agent.run_team(tasks("a", "b"))
        writes = []

        def approve(request):
            action = request["action"]
            if action["call"]["name"] == "write":
                path = action["call"]["arguments"]["path"]
                writes.append(path)
                return path.endswith("/a")
            return True

        agent.approver = approve
        partial = await agent.integrate_team(result["id"])
        assert partial["state"] == "partial" and partial["applied"] == ["a"]
        assert (workspace / "a").read_text() == "one"
        assert (workspace / "b").read_text() == "old"
        assert agent.report()["stop"] == "error"
        agent.approver = lambda request: (
            writes.append(request["action"]["call"]["arguments"]["path"]) or True
        )
        merged = await agent.integrate_team(result["id"])
        assert merged["state"] == "integrated"
        assert writes.count(str(workspace / "a")) == 1
        assert writes.count(str(workspace / "b")) == 2
        agent.close()
        session.close()

    asyncio.run(scenario())


def test_interrupted_manifest_commit_recovers_journal_version_and_tampering_refuses(tmp_path):
    from gearfifth.execution.storage import load_json, save_json

    async def scenario():
        agent, _, session, workspace, _ = setup(tmp_path, [], teams={"enabled": True})
        (workspace / "a").write_text("old")
        workers(agent, edits("a", "old", "new"))
        result = await agent.run_team(tasks("a"))
        path = agent.teams.store.path(result["id"])
        committed = load_json(path)
        save_json(path.with_name("previous.json"), committed)
        modified = {**committed, "state": "integrated"}
        save_json(path, modified)
        assert agent.team_status(result["id"])["state"] == "ready"
        save_json(path.with_name("previous.json"), modified)
        with pytest.raises(GearFifthError, match="durable record"):
            await agent.integrate_team(result["id"])
        assert (workspace / "a").read_text() == "old"
        agent.close()
        session.close()

    asyncio.run(scenario())


def test_worker_approval_rejection_denial_and_protected_scope_have_no_parent_effect(tmp_path):
    async def scenario():
        agent, _, session, workspace, _ = setup(tmp_path, [], teams={"enabled": True})
        (workspace / "a").write_text("old")
        child = workers(agent, edits("a", "old", "new"))[0]
        agent.approver = lambda request: request["action"]["call"]["name"] == "team"
        result = await agent.run_team(tasks("a"))
        assert result["changes"] == [] and (workspace / "a").read_text() == "old"
        assert "Not run" in json.dumps(child.requests)
        (workspace / ".env").write_text("SECRET")
        before = len(session.events)
        with pytest.raises(GearFifthError, match="Protected"):
            await agent.run_team(tasks(".env"))
        assert len(session.events) == before
        agent.policy.set_denied_tools({"team"})
        with pytest.raises(GearFifthError, match="denied"):
            await agent.run_team(tasks("a"))
        agent.close()
        session.close()

    asyncio.run(scenario())


def test_a_worker_with_no_one_to_ask_says_so_and_it_is_not_a_decline(tmp_path):
    async def scenario():
        agent, _, session, workspace, _ = setup(tmp_path, [], teams={"enabled": True})
        (workspace / "a.py").write_text("a = 1\n")
        attempts = [call("edit", {"path": "a.py", "old": "1", "new": str(n)}) for n in (2, 3, 4)]
        child = workers(agent, [call("read", {"path": "a.py"}), *attempts, answer("Unchanged.")])[0]

        def approve(request):
            # The team is allowed; then no one is left to answer the workers' questions.
            agent.approver = None
            return True

        agent.approver = approve
        result = await agent.run_team(tasks("a.py"))
        (worker,) = result["subagents"]
        # Three questions no one could answer do not stop the worker as declined.
        assert worker["state"] == "completed", worker
        assert worker["error"].count("no one could be asked to approve it") == 3, worker
        told = json.dumps(child.requests[-1]["messages"])
        assert told.count("Not run: No one could be asked to approve this action") == 3, told
        assert "declined" not in worker["error"] + told
        assert (workspace / "a.py").read_text() == "a = 1\n"
        agent.close()
        session.close()

    asyncio.run(scenario())


def test_completed_drafts_survive_interrupted_team_and_pending_workers_are_not_replayed(tmp_path):
    async def scenario():
        agent, _, session, workspace, _ = setup(tmp_path, [], teams={"enabled": True})
        for path in ("a", "b"):
            (workspace / path).write_text("old")
        providers = workers(agent, edits("a", "old", "one"), edits("b", "old", "two"))
        result = await agent.run_team(tasks("a", "b"))
        manifest = agent.teams.store.load(result["id"])
        manifest["workers"][1]["state"] = "running"
        manifest["proposals"] = []
        await agent.teams.store.save(manifest, "running")
        snapshot = [len(provider.requests) for provider in providers]
        status = agent.team_status(result["id"])
        assert status["state"] == "interrupted"
        assert [item["path"] for item in status["changes"]] == ["a"]
        merged = await agent.integrate_team(result["id"])
        assert merged["state"] == "integrated"
        assert merged["incomplete_subagents"] == ["worker1"]
        assert [len(provider.requests) for provider in providers] == snapshot
        assert (workspace / "a").read_text() == "one"
        assert (workspace / "b").read_text() == "old"
        agent.close()
        session.close()

    asyncio.run(scenario())


def test_parent_permission_revoked_during_child_approval_is_rechecked_at_execution(tmp_path):
    async def scenario():
        agent, _, session, workspace, _ = setup(tmp_path, [], teams={"enabled": True})
        (workspace / "a").write_text("old")
        providers = workers(agent, edits("a", "old", "new"))

        def approve(request):
            if request["action"]["call"]["name"] == "edit":
                agent.policy.set_denied_tools({"edit"})
            return True

        agent.approver = approve
        result = await agent.run_team(tasks("a"))
        assert result["changes"] == []
        assert "Tool is explicitly denied" in json.dumps(providers[0].requests)
        assert (workspace / "a").read_text() == "old"
        agent.close()
        session.close()

    asyncio.run(scenario())


def test_approval_callbacks_are_serialized_across_parallel_workers(tmp_path):
    async def scenario():
        agent, _, session, workspace, _ = setup(tmp_path, [], teams={"enabled": True})
        for path in ("a", "b"):
            (workspace / path).write_text("old")
        barrier = asyncio.Barrier(2)

        class ParallelProvider(Provider):
            async def stream(self, request, cancel=None):
                async for value in super().stream(request, cancel):
                    if value["type"] == "tool_call" and value["call"]["name"] == "edit":
                        await barrier.wait()
                    yield value

        providers = iter(
            [ParallelProvider(edits("a", "old", "one")), ParallelProvider(edits("b", "old", "two"))]
        )
        agent.provider_factory = lambda: next(providers)
        active, maximum = 0, 0

        async def approve(request):
            nonlocal active, maximum
            active += 1
            maximum = max(maximum, active)
            await asyncio.sleep(0)
            active -= 1
            return True

        agent.approver = approve
        result = await asyncio.wait_for(agent.run_team(tasks("a", "b")), 3)
        assert result["state"] == "ready"
        assert maximum == 1
        agent.close()
        session.close()

    asyncio.run(scenario())


def test_deeply_nested_model_input_to_a_team_is_one_plain_refusal(tmp_path):
    agent, _, session, workspace, _ = setup(tmp_path, [], teams={"enabled": True})
    (workspace / "a.py").write_text("a = 1\n")
    deep = "w"
    for _ in range(20000):
        deep = [deep]
    try:
        with pytest.raises(GearFifthError, match="depends_on must list"):
            agent.teams.validate_tasks(
                [{"name": "w1", "prompt": "p", "files": ["a.py"], "depends_on": deep}]
            )
    finally:
        agent.close()
        session.close()


def test_a_deeply_nested_team_manifest_is_one_plain_error(tmp_path):
    async def scenario():
        agent, _, session, workspace, _ = setup(tmp_path, [], teams={"enabled": True})
        (workspace / "a.py").write_text("a = 1\n")
        workers(agent, edits("a.py", "1", "2"))
        result = await agent.run_team(tasks("a.py"))
        path = agent.teams.store.path(result["id"])
        for candidate in (path, path.with_name("previous.json")):
            if candidate.exists():
                candidate.write_text("[" * 200000 + "]" * 200000)
        with pytest.raises(GearFifthError, match="Team manifest does not match"):
            agent.teams.store.load(result["id"])
        with pytest.raises(GearFifthError, match="Team manifest does not match"):
            agent.team_status(result["id"])
        agent.close()
        session.close()

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "answer,outcome",
    [
        (True, "Yes"),
        ({"decision": "approve", "scope": "session"}, "Yes, for this session"),
        ({"decision": "reject", "note": "Input ended"}, "not run (input ended)"),
        ({"decision": "reject", "note": "User declined"}, "No"),
    ],
)
def test_a_workers_question_is_followed_by_its_outcome(tmp_path, answer, outcome):
    """As a question of the main task is, so the user sees what became of it (B7-19)."""

    async def scenario():
        agent, _, session, workspace, emitted = setup(tmp_path, [], teams={"enabled": True})
        (workspace / "a.py").write_text("a = 1\n")
        workers(agent, edits("a.py", "1", "2"))
        asked = []

        def approve(request):
            if request["reason"].startswith("Team subagent worker0"):
                asked.append(request["action"]["call"]["name"])
                return answer
            return True

        agent.approver = approve
        await agent.run_team(tasks("a.py"))
        lines = [event["text"] for event in emitted if event.get("type") == "helper_activity"]
        assert asked and f"Team worker0: {outcome}" in lines, lines
        agent.close()
        session.close()

    asyncio.run(scenario())
