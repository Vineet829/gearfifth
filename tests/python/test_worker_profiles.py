"""Named specialists use staged teams without expanding authority or request budgets."""

import asyncio
import copy
import json
from contextlib import asynccontextmanager

import pytest
from test_agent_profiles import catalogue, profile
from test_core import Provider, answer, call, setup
from test_plugins import bundle
from test_teams import edits, tasks, workers

from gearfifth.core.agent import _blank_report
from gearfifth.core.team_worker import RequestBudget, WorkerBudget
from gearfifth.plugins import PluginSnapshot, PluginStore
from gearfifth.policy import fingerprint, prepared
from gearfifth.protocol import GearFifthError, recorded_attempt


def worker_profile(work, name="editor", **values):
    return profile(
        work,
        name,
        **{
            "kind": "team",
            "tools": ["read", "edit"],
            "memory": False,
            "instructions": "PRIVATE_WORKER_INSTRUCTIONS: make the requested change.",
            **values,
        },
    )


def named_tasks(*files, name="editor"):
    return [{**task, "profile": name} for task in tasks(*files)]


@asynccontextmanager
async def team(tmp_path, replies=(), **options):
    agent, parent, session, work, _ = setup(
        tmp_path, list(replies), **{"teams": {"enabled": True}, **options}
    )
    worker_profile(work)
    agent.profiles.reload()
    (work / "a").write_text("old")
    try:
        yield agent, parent, session, work
    finally:
        agent.close()
        await agent.tools.close()
        session.close()


@pytest.mark.parametrize(
    "values",
    [
        {"kind": "primary"},
        {"kind": []},
        {"tools": ["shell"]},
        {"tools": ["team"]},
        {"tools": ["memory"]},
        {"tools": ["edit", "edit"]},
        {"memory": True},
        {"max_requests": 0},
        {"files": ["a"]},
        {"permissions": "auto"},
    ],
)
def test_invalid_workers_cannot_expand_capabilities(tmp_path, values):
    _, work, profiles = catalogue(tmp_path)
    worker_profile(work, **values)
    profiles.reload()
    assert not profiles.available() and profiles.warnings


def test_existing_profiles_stay_helpers_and_worker_notes_are_unavailable(tmp_path):
    _, work, profiles = catalogue(tmp_path)
    profile(work, memory=False)
    worker_profile(work, tools=["read", "write"])
    profiles.reload()
    assert profiles.select("auditor").kind == "subagent"
    assert "kind" not in profiles.select("auditor").metadata()
    assert profiles.select("editor").metadata()["kind"] == "team"
    with pytest.raises(GearFifthError, match="disabled"):
        profiles.memory("editor")
    with pytest.raises(GearFifthError, match="requires a team task"):
        profiles.select("editor", kind="subagent")
    with pytest.raises(GearFifthError, match="requires the task tool"):
        profiles.select("auditor", kind="team")


async def test_catalogue_exposes_only_runnable_kinds_and_lazy_schemas(tmp_path):
    async with team(tmp_path, teams={"enabled": False}) as (agent, _, _, work):
        assert "agents" not in {spec["name"] for spec in agent.tool_specs()}
        await agent.set_teams_enabled(True)
        specs = {spec["name"]: spec for spec in agent.tool_specs()}
        assert "agents" in specs and "task" not in specs
        assert (
            "profile" in specs["team"]["input_schema"]["properties"]["tasks"]["items"]["properties"]
        )
        profile(work)
        agent.profiles.reload()
        report = _blank_report(None)
        result = await agent._tool(
            {"id": "catalogue", "name": "agents", "arguments": {}}, report, asyncio.Event()
        )
        assert [p["name"] for p in json.loads(result["output"])["profiles"]] == ["editor"]
        agent.helper_requests = 3
        result = await agent._tool(
            {"id": "both", "name": "agents", "arguments": {}}, report, asyncio.Event()
        )
        assert json.loads(result["output"])["total"] == 2
        assert "PRIVATE_" not in result["output"]
        assert len([spec for spec in agent.tool_specs() if spec["name"] == "agents"]) == 1
        agent.policy.set_denied_tools({"team", "task"})
        assert "agents" not in {spec["name"] for spec in agent.tool_specs()}


async def test_profile_instructions_are_private_and_changes_need_separate_integration(tmp_path):
    async with team(tmp_path) as (agent, parent, session, work):
        children = workers(agent, edits("a", "old", "new"))
        approvals = []
        agent.approver = lambda request: approvals.append(copy.deepcopy(request)) or True
        result = await agent.run_team(named_tasks("a"))
        selected = agent.profiles.select("editor")
        assert result["state"] == "ready" and result["unverified"]
        assert result["subagents"][0]["profile_source"] == selected.provenance()
        assert result["subagents"][0]["profile"] == "editor"
        assert "PRIVATE_WORKER_INSTRUCTIONS" not in json.dumps(result)
        assert approvals[0]["action"]["bindings"] == {
            "profiles": {"worker0": selected.provenance()}
        }
        assert all("PRIVATE_WORKER_INSTRUCTIONS" in r["system"] for r in children[0].requests)
        assert {s["name"] for s in children[0].requests[0]["tools"]} == {
            "read",
            "edit",
            "update_plan",
        }
        assert (work / "a").read_text() == "old" and not parent.requests
        saved = agent.teams.store.load(result["id"])
        assert saved["workers"][0]["profile_source"] == selected.provenance()
        assert "PRIVATE_WORKER_INSTRUCTIONS" not in json.dumps(saved)
        integrated = await agent.integrate_team(result["id"])
        assert integrated["state"] == "integrated" and (work / "a").read_text() == "new"
        assert any(
            r["action"]["call"]["name"] == "write" and r["action"]["cwd"] == str(work)
            for r in approvals
        )
        await agent.undo()
        assert (work / "a").read_text() == "old"
        assert session.events


async def test_helper_profiles_cannot_be_submitted_as_workers(tmp_path):
    async with team(tmp_path) as (agent, parent, session, work):
        profile(work)
        agent.profiles.reload()
        approvals = []
        agent.approver = lambda request: approvals.append(request) or True
        with pytest.raises(GearFifthError, match="requires the task tool"):
            await agent.run_team(named_tasks("a", name="auditor"))
        assert not approvals and not parent.requests
        assert not (session.directory / "teams").exists()


async def test_workers_cannot_be_submitted_as_read_only_helpers(tmp_path):
    async with team(
        tmp_path,
        [call("task", {"profile": "editor", "prompt": "Change a"}), answer("Stopped")],
        helper_requests=4,
    ) as (agent, parent, _, work):
        profile(work)
        agent.profiles.reload()
        await agent.run_task("Use the editor")
        assert len(parent.requests) == 2
        assert "requires a team task" in json.dumps(parent.requests[-1])
        assert (work / "a").read_text() == "old"


@pytest.mark.parametrize("denied", [False, True])
async def test_profile_and_parent_tool_restrictions_survive_unoffered_calls(tmp_path, denied):
    async with team(tmp_path) as (agent, _, _, work):
        worker_profile(work, tools=["read", "edit"] if denied else ["read"])
        agent.profiles.reload()
        if denied:
            agent.policy.set_denied_tools({"edit"})
        children = workers(
            agent,
            [
                call("read", {"path": "a"}),
                call("edit", {"path": "a", "old": "old", "new": "bad"}),
                call("write", {"path": "elsewhere", "content": "bad"}),
                answer("No changes"),
            ],
        )
        result = await agent.run_team(named_tasks("a"))
        assert not result["changes"]
        assert (work / "a").read_text() == "old" and not (work / "elsewhere").exists()
        errors = [
            b
            for m in children[0].requests[-1]["messages"]
            for b in m["content"]
            if b["type"] == "tool_result" and b["is_error"]
        ]
        assert len(errors) == 2
        assert "edit" not in {s["name"] for s in children[0].requests[0]["tools"]}


async def test_profile_cap_shares_parent_budget_and_preserves_final_reply(tmp_path):
    definitions = named_tasks("a") + [{**named_tasks("b", name="second")[0], "name": "worker1"}]
    async with team(
        tmp_path,
        [call("team", {"tasks": definitions}), answer("Parent final")],
        teams={"enabled": True, "max_workers": 1, "max_requests": 4},
    ) as (agent, parent, _, work):
        worker_profile(work, max_requests=1)
        worker_profile(work, "second", max_requests=12)
        agent.profiles.reload()
        agent.limits["max_turns"] = 6
        (work / "b").write_text("old")
        children = workers(agent, [call("read", {"path": "a"})] * 9, edits("b", "old", "new"))
        result = await agent.run_task("Delegate both changes")
        assert result["model_calls"] == 6 and len(parent.requests) == 2
        assert [len(p.requests) for p in children] == [1, 3]
        assert result["usage"]["coverage"]["attempts"] == 6
        assert result["final_text"] == "Parent final"
        saved = agent.team_status()["teams"][0]
        assert saved["subagents"][0]["state"] == "turn_limit"
        assert [change["path"] for change in saved["changes"]] == ["b"]
        assert "PRIVATE_WORKER_INSTRUCTIONS" not in json.dumps(parent.requests)


async def test_worker_budget_counts_every_reservation_and_preserves_unknown_usage():
    shared = RequestBudget(5)
    budget = WorkerBudget(shared, 2, lambda: None)
    assert await budget.reserve()
    budget.finish(recorded_attempt(None, False))
    assert await budget.reserve()
    budget.finish(recorded_attempt({"input_tokens": 3, "output_tokens": 1}, True))
    assert not await budget.reserve() and shared.used == 2
    assert shared.usage["coverage"]["incomplete_attempts"] == 1
    assert await WorkerBudget(shared, 4, lambda: None).reserve()


@pytest.mark.parametrize("when", ["before", "approval", "startup"])
async def test_changed_definition_is_rejected_before_worker_requests(tmp_path, when):
    async with team(tmp_path) as (agent, _, session, work):
        child = Provider([answer()])
        path = work / ".gearfifth/agents/editor.toml"

        def change():
            path.write_text(path.read_text().replace("requested change", "different change"))

        async def create():
            if when == "startup":
                change()
            return child

        def approve(request):
            if when == "approval":
                change()
            return True

        agent.provider_factory, agent.approver = create, approve
        if when == "before":
            change()
        if when == "startup":
            result = await agent.run_team(named_tasks("a"))
            assert result["state"] == "failed" and "changed" in result["subagents"][0]["error"]
        else:
            with pytest.raises(GearFifthError, match="changed"):
                await agent.run_team(named_tasks("a"))
            assert not (session.directory / "teams").exists()
        assert not child.requests and (work / "a").read_text() == "old"


async def test_running_local_profile_keeps_its_immutable_instructions(tmp_path):
    async with team(tmp_path) as (agent, _, _, work):

        def changed(request):
            worker_profile(work, instructions="REPLACEMENT_INSTRUCTIONS", tools=[])
            return call("read", {"path": "a"})

        children = workers(agent, [changed, answer("No edits")])
        result = await agent.run_team(named_tasks("a"))
        assert result["state"] == "ready" and len(children[0].requests) == 2
        assert all(
            "PRIVATE_WORKER_INSTRUCTIONS" in r["system"]
            and "REPLACEMENT_INSTRUCTIONS" not in r["system"]
            for r in children[0].requests
        )


async def test_waiting_dependency_rechecks_profile_before_starting(tmp_path):
    async with team(tmp_path) as (agent, _, _, work):
        worker_profile(work, "second")
        agent.profiles.reload()

        def change_waiting(request):
            worker_profile(work, "second", instructions="Changed while waiting")
            return answer("First worker complete")

        children = workers(agent, [change_waiting], [answer("Must not start")])
        definitions = named_tasks("a") + [
            {**named_tasks("a", name="second")[0], "name": "worker1", "depends_on": ["worker0"]}
        ]
        result = await agent.run_team(definitions)
        assert result["subagents"][0]["state"] == "completed"
        assert result["subagents"][1]["state"] == "failed"
        assert "changed" in result["subagents"][1]["error"]
        assert result["requests"] == 1 and not children[1].requests


async def test_named_worker_stop_retains_partial_usage_and_never_integrates(tmp_path):
    async with team(tmp_path) as (agent, _, _, work):
        started, stopped, closed = asyncio.Event(), asyncio.Event(), asyncio.Event()

        class Waiting(Provider):
            async def stream(self, request, cancel=None):
                self.requests.append(copy.deepcopy(request))
                started.set()
                try:
                    await cancel.wait()
                    yield {"type": "usage", "usage": {"input_tokens": 17}}
                    raise GearFifthError("cancelled", "Stopped")
                finally:
                    closed.set()

        child = Waiting([])
        agent.provider_factory = lambda: child
        task = asyncio.create_task(agent.run_team(named_tasks("a"), stopped))
        try:
            await asyncio.wait_for(started.wait(), 2)
            stopped.set()
            result = await asyncio.wait_for(task, 2)
            assert result["state"] == "cancelled" and closed.is_set()
            assert result["usage"]["input_tokens"] == 17
            assert result["usage"]["coverage"]["incomplete_attempts"] == 1
            assert (work / "a").read_text() == "old"
        finally:
            stopped.set()
            await asyncio.gather(task, return_exceptions=True)


async def test_session_approval_is_bound_to_exact_profile_digest(tmp_path):
    async with team(tmp_path) as (agent, _, _, work):
        agent.policy.set_approval("remember")
        approvals = []

        def approve(request):
            approvals.append(request)
            return {"response": "approve", "scope": "session"}

        agent.approver = approve
        workers(agent, [answer()], [answer()], [answer()])
        await agent.run_team(named_tasks("a"))
        await agent.run_team(named_tasks("a"))
        assert len(approvals) == 1
        worker_profile(work, instructions="Revised instructions")
        agent.profiles.reload()
        await agent.run_team(named_tasks("a"))
        assert len(approvals) == 2
        assert approvals[0]["action"]["fingerprint"] != approvals[1]["action"]["fingerprint"]
        corrupted = copy.deepcopy(approvals[1]["action"])
        corrupted["bindings"]["profiles"]["worker0"]["sha256"] = "0" * 64
        with pytest.raises(GearFifthError, match="fingerprint"):
            agent.policy.check(corrupted)
        ordinary = prepared({"id": "a", "name": "read", "arguments": {}}, ["read"], work)
        assert "bindings" not in ordinary and ordinary["fingerprint"] == fingerprint(ordinary)


@pytest.mark.parametrize("when", ["reply", "edit_approval"])
async def test_plugin_revocation_blocks_future_worker_requests_and_writes(tmp_path, when):
    async with team(tmp_path) as (agent, _, _, work):
        source = bundle(tmp_path / "bundle", capabilities=["agents"], skills=[], mcp_servers={})
        path = source / "agents/auditor.toml"
        path.write_text(worker_profile(work).read_text())
        store = PluginStore(tmp_path / "home", work)
        review = store.review(source)
        assert review["agents"][0]["kind"] == "team"
        store.install(source, review["sha256"])
        store.enable("audit-kit", review["sha256"])
        snapshot = PluginSnapshot(store)
        agent.plugins = agent.profiles.plugins = snapshot
        agent.profiles.reload()

        def revoke(request):
            store.disable("audit-kit")
            return call("edit", {"path": "a", "old": "old", "new": "bad"})

        children = workers(
            agent,
            [
                call("read", {"path": "a"}),
                revoke
                if when == "reply"
                else call("edit", {"path": "a", "old": "old", "new": "bad"}),
                answer(),
            ],
        )

        def approve(request):
            if when == "edit_approval" and request["action"]["call"]["name"] == "edit":
                store.disable("audit-kit")
            return True

        agent.approver = approve
        result = await agent.run_team(named_tasks("a", name="audit-kit:auditor"))
        assert result["state"] == "failed" and not result["changes"]
        assert len(children[0].requests) == result["requests"] == 2
        assert (work / "a").read_text() == "old"
        staged = agent.teams.store.path(result["id"]).parent / "worker0/workspace/a"
        assert staged.read_text() == "old"
        assert "disabled" in result["subagents"][0]["error"]
        assert all(p.name != "audit-kit:auditor" for p in agent.profiles.available())
