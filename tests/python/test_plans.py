"""Durable plans preserve dependencies and distinguish claims from tool outcomes."""

import json

import pytest
from test_core import Provider, answer, call, setup

from gearfifth.core.agent import Agent
from gearfifth.core.plan import PlanBoard
from gearfifth.session import Session, fork_session
from gearfifth.tools import ToolRegistry


def step(identifier="inspect", status="pending", **extra):
    return {"id": identifier, "text": identifier.title(), "status": status, **extra}


async def close(agent, session):
    agent.close()
    await agent.tools.close()
    session.close()


async def test_legacy_updates_gain_stable_ids_and_local_inspection_is_read_only(tmp_path):
    first = [{"text": "Inspect", "status": "in_progress"}, {"text": "Repair", "status": "pending"}]
    second = [{"text": "Repair", "status": "in_progress"}, {"text": "Inspect", "status": "done"}]
    agent, provider, session, _, _ = setup(
        tmp_path,
        [
            call("update_plan", {"steps": first}),
            answer(),
            call("update_plan", {"steps": second}),
            answer(),
        ],
    )
    try:
        await agent.run_task("Inspect then repair")
        before = agent.plan_status()
        assert len(before["steps"]) == 2 and before["revision"] > before["task"]
        await agent.run_task("Continue")
        after = agent.plan_status()
        assert {s["text"]: s["id"] for s in before["steps"]} == {
            s["text"]: s["id"] for s in after["steps"]
        }
        assert after["revision"] > before["revision"]
        after["steps"][0]["text"] = "External mutation"
        assert agent.plan_status()["steps"][0]["text"] == "Repair"
    finally:
        await close(agent, session)


@pytest.mark.parametrize(
    "steps",
    [
        [step("same"), step("same")],
        [step(depends_on=["unknown"])],
        [step(depends_on=["inspect"])],
        [step("a", depends_on=["b"]), step("b", depends_on=["a"])],
        [step("a"), step("b", "in_progress", depends_on=["a"])],
        [step("a"), step("b", "done", depends_on=["a"])],
        [step(depends_on=["a", "a"]), step("a")],
        [step(owner=[])],
        [step(evidence=[{"text": "Claim", "call_id": "x"}])],
        [step(evidence=[{"call_id": "not-observed"}])],
        [step(evidence=[{"text": "x" * 401}])],
        [step(extra="unknown")],
        [step(str(index)) for index in range(31)],
    ],
)
async def test_invalid_board_is_rejected_without_replacing_previous_plan(tmp_path, steps):
    agent, provider, session, _, _ = setup(
        tmp_path,
        [
            call("update_plan", {"steps": [step()]}),
            answer(),
            call("update_plan", {"steps": steps}),
            answer(),
        ],
    )
    try:
        await agent.run_task("Start")
        before = agent.plan_status()
        report = await agent.run_task("Invalid update")
        assert report["stop"] == "completed" and len(provider.requests) == 4
        assert agent.plan_status() == before
        rejected = [
            event["kind"]
            for event in session.events
            if event["kind"]["type"] == "tool_call_rejected"
        ]
        assert rejected[-1]["error"]["code"] == "invalid_arguments"
    finally:
        await close(agent, session)


async def test_evidence_reports_failed_observation_without_inventing_verification(tmp_path):
    agent, _, session, _, _ = setup(
        tmp_path,
        [
            call("shell", {"command": "printf 'fixture outcome'; exit 1"}, "check"),
            call(
                "update_plan",
                {
                    "steps": [
                        step(
                            "inspect",
                            "done",
                            owner="reviewer",
                            evidence=[{"text": "All tests passed"}, {"call_id": "check"}],
                        ),
                        step("repair", "in_progress", depends_on=["inspect"]),
                    ]
                },
            ),
            answer(),
        ],
    )
    try:
        report = await agent.run_task("Run a check")
        board = agent.plan_status()
        evidence = board["steps"][0]["evidence"]
        assert evidence[0] == {"kind": "model_reported", "text": "All tests passed"}
        assert evidence[1]["kind"] == "observed"
        assert evidence[1]["call_id"] == "check" and evidence[1]["status"] == "failed"
        assert evidence[1]["exit_code"] == 1
        assert session.events[evidence[1]["event_seq"] - 1]["kind"]["type"] == "tool_finished"
        assert report["plan"][0]["evidence"] == evidence
        assert "not" in board["notice"] and "proof" in board["notice"]
    finally:
        await close(agent, session)


async def test_board_resume_fork_compaction_and_rewind_follow_active_timeline(tmp_path):
    agent, provider, session, workspace, _ = setup(
        tmp_path,
        [
            call("read", {"path": "note"}, "seen"),
            call("update_plan", {"steps": [step("first", "done", evidence=[{"call_id": "seen"}])]}),
            answer(),
            call("update_plan", {"steps": [step("second", "in_progress")]}),
            answer(),
            answer("Summary"),
        ],
    )
    (workspace / "note").write_text("Observed fact")
    try:
        await agent.run_task("First task")
        first = agent.plan_status()
        await agent.run_task("Second task")
        second = agent.plan_status()
        await agent.rewind()
        assert agent.plan_status() == first
        await agent.compact()
        assert agent.plan_status() == first
        count = len(provider.requests)
        assert agent.plan_status() == first and len(provider.requests) == count
        directory, identifier, config = session.path.parent, session.id, agent.config
    finally:
        await close(agent, session)
    forked = fork_session(directory, identifier)
    for selected in (identifier, forked["id"]):
        restored = Session(directory, selected, resume=True)
        resumed = Agent(config, workspace, Provider([]), ToolRegistry(workspace, config), restored)
        try:
            # A fork selects the latest finished task, before the later rewind.
            assert resumed.plan_status() == (first if selected == identifier else second)
        finally:
            await close(resumed, restored)


async def test_rewound_tool_cannot_be_cited_by_a_later_plan(tmp_path):
    agent, _, session, workspace, _ = setup(
        tmp_path,
        [
            call("read", {"path": "note"}, "removed"),
            answer(),
            call("update_plan", {"steps": [step(evidence=[{"call_id": "removed"}])]}),
            answer(),
        ],
    )
    (workspace / "note").write_text("Older result")
    try:
        await agent.run_task("Read")
        await agent.rewind()
        await agent.run_task("Plan")
        assert agent.plan_status()["steps"] == []
        assert any(event["kind"]["type"] == "tool_call_rejected" for event in session.events)
    finally:
        await close(agent, session)


async def test_aggregate_utf8_bound_and_empty_board_updates_are_atomic(tmp_path):
    oversized = [step(f"step{index}", evidence=[{"text": "漢" * 400}] * 4) for index in range(30)]
    agent, _, session, _, _ = setup(
        tmp_path,
        [
            call("update_plan", {"steps": [step()]}),
            answer(),
            call("update_plan", {"steps": oversized}),
            answer(),
            call("update_plan", {"steps": []}),
            answer(),
        ],
    )
    try:
        await agent.run_task("Start")
        initial = agent.plan_status()
        await agent.run_task("Oversized")
        assert agent.plan_status() == initial
        await agent.run_task("Clear plan")
        cleared = agent.plan_status()
        assert cleared["steps"] == [] and cleared["revision"] > initial["revision"]
        await agent.rewind()
        assert agent.plan_status() == initial
    finally:
        await close(agent, session)


def test_legacy_saved_plan_keeps_its_board_after_compaction():
    events = [
        {"seq": 1, "kind": {"type": "user_message", "text": "Work"}},
        {
            "seq": 2,
            "kind": {
                "type": "plan_updated",
                "call_id": "p",
                "steps": [
                    {"text": "Inspect", "status": "done"},
                ],
            },
        },
        {"seq": 3, "kind": {"type": "conversation_compacted", "summary": "Summary"}},
    ]
    board = PlanBoard(events).status()
    assert board["steps"] == [
        {
            "id": "step-1",
            "text": "Inspect",
            "status": "done",
            "owner": None,
            "depends_on": [],
            "evidence": [],
        }
    ]
    assert board["revision"] == 2 and board["task"] == 1


async def test_legacy_log_resumes_after_reordering_steps_across_tasks(tmp_path):
    first = [{"text": "Inspect", "status": "done"}, {"text": "Repair", "status": "pending"}]
    second = [{"text": "Repair", "status": "in_progress"}, {"text": "Inspect", "status": "done"}]
    agent, _, session, workspace, _ = setup(
        tmp_path,
        [
            call("update_plan", {"steps": first}),
            answer(),
            call("update_plan", {"steps": second}),
            answer(),
        ],
    )
    try:
        await agent.run_task("First")
        await agent.run_task("Second")
        expected, config = agent.plan_status(), agent.config
        path, identifier = session.path, session.id
    finally:
        await close(agent, session)
    # Version-1 producers recorded only these two fields in each row.
    events = [json.loads(line) for line in path.read_text().splitlines()]
    for event in events:
        if event["kind"]["type"] == "plan_updated":
            event["kind"]["steps"] = [
                {key: row[key] for key in ("text", "status")} for row in event["kind"]["steps"]
            ]
    path.write_text("".join(json.dumps(event) + "\n" for event in events))
    restored = Session(path.parent, identifier, resume=True)
    resumed = Agent(config, workspace, Provider([]), ToolRegistry(workspace, config), restored)
    try:
        assert resumed.plan_status() == expected
    finally:
        await close(resumed, restored)


async def test_evidence_uses_the_canonical_call_id_visible_to_the_model(tmp_path):
    agent, provider, session, workspace, _ = setup(
        tmp_path,
        [
            call("read", {"path": "note"}, "duplicate"),
            call("read", {"path": "note"}, "duplicate"),
            call(
                "update_plan",
                {"steps": [step("read", "done", evidence=[{"call_id": "g5_call_1"}])]},
                "plan",
            ),
            answer(),
        ],
    )
    (workspace / "note").write_text("Evidence")
    try:
        await agent.run_task("Read twice and record the second outcome")
        visible_calls = [
            block["id"]
            for item in provider.requests[2]["messages"]
            for block in item["content"]
            if block["type"] == "tool_use"
        ]
        assert visible_calls == ["duplicate", "g5_call_1"]
        evidence = agent.plan_status()["steps"][0]["evidence"][0]
        assert evidence["call_id"] == "g5_call_1"
        assert session.events[evidence["event_seq"] - 1]["kind"]["result"]["call_id"] == "g5_call_1"
    finally:
        await close(agent, session)


def test_deeply_nested_plan_input_is_one_plain_refusal():
    from gearfifth.core.plan import PlanBoard
    from gearfifth.protocol import GearFifthError

    deep = "x"
    for _ in range(20000):
        deep = [deep]
    for steps in (deep, [{"text": "t", "status": "pending", "evidence": deep}]):
        with pytest.raises(GearFifthError):
            PlanBoard().parse({"steps": steps})


@pytest.mark.parametrize("order", [("owner", "peer"), ("peer", "owner")])
async def test_two_plan_proposals_from_one_revision_apply_once(tmp_path, order):
    def proposals(request):
        version = agent.plan_status()["version"]
        assert (
            request["messages"][-1]["content"][-1]["output"] == f"Plan updated.\nversion={version}"
        )
        calls = [
            call("update_plan", {"steps": [step(name)], "if_version": version}, name)[0]
            for name in order
        ]
        return [*calls, {"type": "done", "stop": {"kind": "tool_use"}}]

    agent, provider, session, _, _ = setup(
        tmp_path, [call("update_plan", {"steps": [step()]}, "seed"), proposals, answer()]
    )
    try:
        await agent.run_task("Update the board")
        assert [value["id"] for value in agent.plan_status()["steps"]] == [order[0]]
        outcomes = provider.requests[-1]["messages"][-1]["content"]
        assert [item["is_error"] for item in outcomes] == [False, True]
        assert "version" in outcomes[1]["output"]
        assert [
            e["kind"]["call_id"] for e in session.events if e["kind"]["type"] == "plan_updated"
        ] == ["seed", order[0]]
        for request, offered in ((provider.requests[0], False), (provider.requests[1], True)):
            spec = next(tool for tool in request["tools"] if tool["name"] == "update_plan")
            assert ("if_version" in spec["input_schema"]["properties"]) == offered
    finally:
        await close(agent, session)


async def test_plan_version_expires_on_new_task_and_after_a_clear(tmp_path):
    versions = []

    def clear(_):
        versions.append(agent.plan_status()["version"])
        return call("update_plan", {"steps": [], "if_version": versions[0]}, "clear")

    def outdated(_):
        return call("update_plan", {"steps": [step("stale")], "if_version": versions[-1]})

    agent, _, session, _, _ = setup(
        tmp_path,
        [
            call("update_plan", {"steps": [step()]}),
            clear,
            outdated,
            answer(),
            outdated,
            answer(),
            call("update_plan", {"steps": [step("fresh")]}),
            answer(),
        ],
    )
    try:
        await agent.run_task("Clear")
        first = agent.plan_status()
        assert first["steps"] == [] and first["version"] != versions[0]
        versions.append(first["version"])
        await agent.run_task("A delayed proposal from the previous task arrived")
        assert agent.plan_status() == first
        await agent.run_task("Start another board")
        assert agent.plan_status()["steps"][0]["id"] == "fresh"
        assert sum(e["kind"]["type"] == "tool_call_rejected" for e in session.events) == 2
    finally:
        await close(agent, session)


@pytest.mark.parametrize("invalid_version", [None, "", 5, {}, "unknown"])
async def test_malformed_plan_versions_cannot_clear_a_valid_board(tmp_path, invalid_version):
    agent, _, session, _, _ = setup(
        tmp_path,
        [
            call("update_plan", {"steps": [step()]}),
            call("update_plan", {"steps": [], "if_version": invalid_version}),
            answer(),
        ],
    )
    try:
        await agent.run_task("Use the board")
        assert agent.plan_status()["steps"][0]["id"] == "inspect"
        assert sum(e["kind"]["type"] == "tool_call_rejected" for e in session.events) == 1
    finally:
        await close(agent, session)


async def test_plan_receipt_survives_replay_and_preserves_old_transcripts(tmp_path):
    from gearfifth.core.history import Conversation

    agent, provider, session, _, _ = setup(
        tmp_path, [call("update_plan", {"steps": [step()]}), answer()]
    )
    try:
        await agent.run_task("Make a plan")

        def receipt(events):
            return next(
                b["output"]
                for m in Conversation.from_events(events).messages
                for b in m["content"]
                if b["type"] == "tool_result"
            )

        assert (
            receipt(session.events) == provider.requests[-1]["messages"][-1]["content"][0]["output"]
        )
        historical = json.loads(json.dumps(session.events))
        for event in historical:
            event["kind"].pop("version", None)
        assert receipt(historical) == "Plan updated."
    finally:
        await close(agent, session)
