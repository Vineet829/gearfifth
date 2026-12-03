"""Malformed model calls remain rejected tool rounds, not broken sessions."""

import pytest
from test_core import answer, call, setup

from gearfifth.core.history import Conversation
from gearfifth.providers.anthropic import request_body as anthropic_body
from gearfifth.providers.openai import request_body as openai_body

CORE_TOOLS = ("update_plan", "task", "skill", "tdd_cycle", "session_memory", "team")


@pytest.mark.parametrize("name", CORE_TOOLS)
@pytest.mark.parametrize("arguments", [None, [], 7, "{broken"])
async def test_nonobject_core_arguments_reject_and_continue(tmp_path, name, arguments):
    await check_rejected(tmp_path, name, arguments)


@pytest.mark.parametrize(
    "name,arguments",
    [
        ("update_plan", {}),
        ("update_plan", {"steps": [], "unexpected": True}),
        ("update_plan", {"steps": [{"text": "Read", "status": []}]}),
        ("task", {}),
        ("task", {"prompt": "Read", "unexpected": True}),
        ("task", {"prompt": "Read", "description": 3}),
        ("task", {"prompt": []}),
        ("skill", {}),
        ("skill", {"name": "fixture", "unexpected": True}),
        ("skill", {"name": []}),
        ("tdd_cycle", {}),
        ("tdd_cycle", {"runner": [], "test_file": "test_calc.py", "cwd": "."}),
        ("tdd_cycle", {"runner": "pytest", "test_file": "test_calc.py", "cwd": ".", "x": 1}),
        ("session_memory", {"unexpected": True}),
        ("session_memory", {"source_ids": "u1"}),
        ("session_memory", {"offset": True}),
        ("team", {}),
        ("team", {"tasks": [], "unexpected": True}),
        ("team", {"tasks": "worker"}),
    ],
)
async def test_core_field_errors_reject_before_execution(tmp_path, name, arguments):
    await check_rejected(tmp_path, name, arguments)


async def check_rejected(tmp_path, name, arguments):
    agent, provider, session, _, emitted = setup(
        tmp_path,
        [call(name, arguments, "bad"), answer("Corrected answer")],
        mode="tdd" if name == "tdd_cycle" else "build",
        helper_requests=2,
        skills=[{"name": "fixture", "description": "Test skill", "body": "Skill body"}],
        automatic_memory={"enabled": True},
        teams={"enabled": True},
    )
    try:
        report = await agent.run_task("Handle the task")
        assert report["stop"] == "completed"
        assert report["final_text"] == "Corrected answer"
        assert report["model_calls"] == len(provider.requests) == 2
        rejected = [
            event["kind"]
            for event in session.events
            if event["kind"]["type"] == "tool_call_rejected"
        ]
        assert len(rejected) == 1 and rejected[0]["error"]["code"] == "invalid_arguments"
        assert not any(
            event["kind"]["type"] in {"tool_started", "approval_requested"}
            for event in session.events
        )
        assert session.events[-1]["kind"]["type"] == "turn_ended"
        results = [
            block
            for item in provider.requests[-1]["messages"]
            for block in item["content"]
            if block["type"] == "tool_result"
        ]
        assert len(results) == 1 and results[0]["call_id"] == "bad" and results[0]["is_error"]
        assert Conversation.from_events(session.events).messages == agent.conversation.messages
        # Provider serialization must be able to replay the rejected original input.
        assert anthropic_body(provider.requests[-1])
        assert openai_body(provider.requests[-1])
        assert not any(event.get("type") == "helper_activity" for event in emitted)
    finally:
        agent.close()
        session.close()
