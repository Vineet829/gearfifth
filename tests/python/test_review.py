"""Review is a bounded model task with less authority than the active mode."""

import asyncio
import sys

import pytest
from test_core import answer, call, setup

from gearfifth.core.history import Conversation
from gearfifth.protocol import GearFifthError


@pytest.mark.parametrize("mode", ["plan", "build", "tdd"])
async def test_review_reads_current_evidence_and_restores_mode(tmp_path, mode):
    agent, provider, session, workspace, _ = setup(
        tmp_path,
        [call("read", {"path": "app.py"}), answer("app.py:1 returns the wrong total for [1, 2].")],
        mode=mode,
    )
    (workspace / "app.py").write_text("def total(values): return 0\n")
    policy, limit = agent.policy, agent.limits["max_turns"]
    report = await agent.review("Check total()")
    assert report["stop"] == "completed"
    assert report["model_calls"] == 2 and report["usage"]["input_tokens"] == 160
    assert agent.mode == mode and agent.policy is policy
    assert agent.limits["max_turns"] == limit
    assert "app.py:1" in report["final_text"]
    assert "wrong total" in str(Conversation.from_events(session.events).messages)
    assert "def total(values)" in str(provider.requests[-1])
    assert {tool["name"] for tool in provider.requests[0]["tools"]} == {
        "read",
        "list",
        "glob",
        "grep",
        "map",
    }
    assert not report["changed_files"]
    assert report["reviewed_files"] == [str(workspace / "app.py")]
    agent.close()
    session.close()


@pytest.mark.parametrize(
    "tool,args",
    [
        ("write", {"path": "unsafe", "content": "x"}),
        ("shell", {"command": "touch unsafe"}),
        ("task", {"prompt": "edit a file"}),
        ("team", {"tasks": [{"name": "worker", "prompt": "edit", "files": ["unsafe"]}]}),
    ],
)
async def test_review_rejects_unoffered_writes_execution_and_delegation(tmp_path, tool, args):
    agent, _, session, workspace, _ = setup(tmp_path, [call(tool, args), answer()])
    report = await agent.review()
    assert report["stop"] == "completed" and not (workspace / "unsafe").exists()
    rejected = [
        event["kind"] for event in session.events if event["kind"]["type"] == "tool_call_rejected"
    ]
    assert rejected[0]["error"]["code"] == "mode_forbidden"
    assert not any(event["kind"]["type"] == "tool_started" for event in session.events)
    session.close()


async def test_review_cancellation_budget_and_broken_provider_restore_state(tmp_path):
    agent, provider, session, _, _ = setup(tmp_path, [])
    started = asyncio.Event()

    async def stream(request, cancel):
        started.set()
        await cancel.wait()
        yield {"type": "usage", "usage": {"input_tokens": 20, "output_tokens": 1}}

    provider.stream = stream
    cancel = asyncio.Event()
    task = asyncio.create_task(agent.review(cancel=cancel))
    await asyncio.wait_for(started.wait(), 2)
    with pytest.raises(GearFifthError, match="active task"):
        await agent.review()
    cancel.set()
    report = await asyncio.wait_for(task, 2)
    assert report["stop"] == "cancelled"
    assert report["usage"]["input_tokens"] == 20
    assert not agent._reviewing and agent.policy.mode == "build"
    assert agent.limits["max_turns"] == 50
    session.close()


@pytest.mark.parametrize("passes", [False, True])
async def test_review_does_not_skip_a_required_hook_to_claim_read_access(tmp_path, passes):
    """The read-only review asks about a configured read hook and honours its answer."""
    agent, _, session, workspace, _ = setup(tmp_path, [call("read", {"path": "data"}), answer()])
    (workspace / "data").write_text("restricted evidence")
    from gearfifth.hooks import HookRunner

    asked = []
    agent.approver = lambda request: asked.append(request["action"]["call"]["name"]) or True
    agent.hooks = HookRunner(
        workspace,
        {
            "required": {
                "event": "before_tool",
                "command": sys.executable,
                "args": ["-c", f"raise SystemExit({0 if passes else 1})"],
                "tools": ["read"],
            }
        },
        agent.tools.executor,
    )
    report = await agent.review()
    assert report["stop"] == "completed"
    assert asked == ["hook:required"]
    kinds = [event["kind"]["type"] for event in session.events]
    assert "hook_started" in kinds
    refused = any(text.startswith("Read data not run: ") for text in report["unresolved"])
    assert refused is not passes and ("tool_started" in kinds) is passes
    session.close()
