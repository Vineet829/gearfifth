import json

import pytest
from test_core import answer, call, setup

from gearfifth.providers.anthropic import request_body


def has_notice(value):
    return "This is the last model turn available for this task." in json.dumps(value)


async def test_limit_notice_retains_tools_signed_prefix_and_journal(tmp_path):
    first_reply = call("read", {"path": "value.txt"})
    thinking = {"type": "thinking", "thinking": "Check the value", "signature": "signed"}
    first_reply.insert(
        -1,
        {"type": "content", "blocks": [thinking, {"type": "tool_use", **first_reply[0]["call"]}]},
    )
    agent, provider, session, workspace, _ = setup(
        tmp_path, [first_reply, answer("blue"), answer("Next task")]
    )
    agent.limits["max_turns"] = 2
    (workspace / "value.txt").write_text("blue")
    try:
        assert (await agent.run_task("Read value.txt"))["stop"] == "completed"
        first, final = provider.requests
        assert first["system"] == final["system"] and first["tools"] == final["tools"]
        assert not has_notice(first)
        messages = request_body(final)["messages"]
        assert messages[-2]["content"][0] == thinking
        content = messages[-1]["content"]
        assert [block["type"] for block in content] == ["tool_result", "text"]
        assert has_notice(content[-1])
        assert not has_notice(agent.conversation.messages)
        assert not has_notice(session.events)
        assert (await agent.run_task("Thank you"))["stop"] == "completed"
        assert not has_notice(provider.requests[-1])
    finally:
        agent.close()
        await agent.tools.close()
        session.close()


@pytest.mark.parametrize("room", ["enough", "fits_without_notice"])
async def test_one_turn_can_still_write_and_a_notice_never_forces_compaction(tmp_path, room):
    agent, provider, session, workspace, _ = setup(
        tmp_path, [call("write", {"path": "marker", "content": "orange"})]
    )
    agent.limits["max_turns"] = 1
    if room == "fits_without_notice":
        # Restrict the final projection to the exact estimate for the original request.
        def limit(request):
            content = request["messages"][-1]["content"]
            previous = content[:-1] if has_notice(content) else content
            messages = [*request["messages"][:-1], {**request["messages"][-1], "content": previous}]
            return agent.next_request_tokens({**request, "messages": messages})

        agent._input_limit = limit
    try:
        result = await agent.run_task("Write orange to marker")
        assert result["stop"] == "turn_limit"
        assert result["model_calls"] == 1
        assert (workspace / "marker").read_text() == "orange"
        assert has_notice(provider.requests[0]) == (room == "enough")
        assert not has_notice(session.events)
    finally:
        agent.close()
        await agent.tools.close()
        session.close()
