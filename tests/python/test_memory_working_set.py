"""Provider-facing memory behavior: request size, exact recall and lifecycle."""

import copy
import json

import pytest
from test_core import Provider, answer, call, setup

from gearfifth.core.history import Conversation
from gearfifth.protocol import GearFifthError


def text_blocks(request):
    return [
        block["text"]
        for item in request["messages"]
        for block in item["content"]
        if block["type"] == "text"
    ]


def results(messages):
    return {
        block["call_id"]: block["output"]
        for item in messages
        for block in item["content"]
        if block["type"] == "tool_result"
    }


async def populated(tmp_path):
    replies = []
    for index in range(6):
        replies.extend(
            [
                call("read", {"path": f"manual-{index}.md", "max_lines": 1000}, f"read-{index}"),
                answer(),
            ]
        )
    agent, provider, session, workspace, _ = setup(
        tmp_path,
        replies,
        automatic_memory={"enabled": True},
        limits={"tool_output_max_bytes": 65536},
    )
    for index in range(6):
        lines = [
            f"{line}: ordinary reference details for volume {index}.\n" for line in range(1000)
        ]
        lines[500] = f"SPECIAL_ENTRANCE_{index}: use the north gate except during drills.\n"
        (workspace / f"manual-{index}.md").write_text("".join(lines))
        report = await agent.run_task(f"Inspect reference volume {index}")
        assert report["stop"] == "completed" and report["model_calls"] == 2
    return agent, provider, session, workspace


@pytest.mark.asyncio
async def test_old_reads_leave_working_context_but_exact_bytes_and_log_survive(tmp_path):
    agent, provider, session, _ = await populated(tmp_path)
    try:
        original = copy.deepcopy(agent.conversation.messages)
        saved_log = session.path.read_bytes()
        original_results = results(original)
        source_id = next(
            key
            for key, source in agent.session_memory.sources.items()
            if source.path and "manual-0" in source.path
        )
        report = await agent.run_task("What does SPECIAL_ENTRANCE_0 say?")
        request = provider.requests[-1]
        shown = results(request["messages"])
        assert len(shown["read-0"].encode()) < 1024
        assert source_id in shown["read-0"]
        assert shown["read-5"] == original_results["read-5"]
        assert shown["read-4"] == original_results["read-4"]
        assert (
            len(json.dumps(request["messages"]).encode()) < len(json.dumps(original).encode()) / 2
        )
        assert any("north gate except during drills" in text for text in text_blocks(request))
        assert agent.conversation.messages[: len(original)] == original
        assert session.path.read_bytes().startswith(saved_log)
        assert Conversation.from_events(session.events).messages == agent.conversation.messages
        assert report["model_calls"] == 1

        raw, offset = "", 0
        while True:
            page = await agent.memory_recall(source_ids=[source_id], offset=offset)
            raw += page["evidence"][0]["text"]
            if page["next_offset"] is None:
                break
            offset = page["next_offset"]
        assert raw == original_results["read-0"]
    finally:
        agent.close()
        session.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("denied", [{"session_memory"}, {"read"}])
async def test_projection_never_hides_reads_that_policy_prevents_recalling(tmp_path, denied):
    agent, provider, session, _ = await populated(tmp_path)
    try:
        original = results(agent.conversation.messages)
        agent.policy.set_denied_tools(denied)
        await agent.run_task("Recall reference volume zero SPECIAL_ENTRANCE_0")
        request = provider.requests[-1]
        assert results(request["messages"]) == original
        if "session_memory" in denied:
            assert not any(text.startswith("Session memory:") for text in text_blocks(request))
            with pytest.raises(GearFifthError):
                await agent.memory_recall("reference")
    finally:
        agent.close()
        session.close()


@pytest.mark.asyncio
async def test_denied_memory_tool_cannot_be_bypassed_by_automatic_recall_after_compaction(tmp_path):
    agent, _, session, _ = await populated(tmp_path)
    try:
        agent.provider = Provider([answer("A short summary without the entrance details.")])
        await agent.compact()
        agent.policy.set_denied_tools({"session_memory"})
        provider = Provider([answer()])
        agent.provider = provider
        await agent.run_task("What does SPECIAL_ENTRANCE_0 say?")
        assert not any(
            text.startswith("Session memory:") for text in text_blocks(provider.requests[0])
        )
    finally:
        agent.close()
        session.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["disable", "clear"])
async def test_disabling_or_clearing_restores_raw_history_without_dangling_pointers(
    tmp_path, operation
):
    agent, provider, session, _ = await populated(tmp_path)
    try:
        original = results(agent.conversation.messages)
        if operation == "disable":
            await agent.set_automatic_memory(False)
        else:
            await agent.clear_automatic_memory()
        await agent.run_task("Continue with current work")
        assert results(provider.requests[-1]["messages"]) == original
    finally:
        agent.close()
        session.close()


@pytest.mark.asyncio
async def test_current_task_reads_and_explicit_helper_context_are_not_projected(tmp_path):
    replies = []
    for index in range(5):
        replies.append(call("read", {"path": f"chunk-{index}.txt"}, f"fresh-{index}"))
    replies.append(answer())
    agent, provider, session, workspace, _ = setup(
        tmp_path, replies, automatic_memory={"enabled": True}
    )
    try:
        for index in range(5):
            (workspace / f"chunk-{index}.txt").write_text((f"Fresh content {index}\n" * 200))
        assert (await agent.run_task("Read all five inputs together"))["stop"] == "completed"
        for index in range(5):
            assert (
                f"Fresh content {index}"
                in results(provider.requests[-1]["messages"])[f"fresh-{index}"]
            )
        explicit = copy.deepcopy(agent.conversation.messages)
        assert agent._request(messages=explicit)["messages"] == explicit
        assert agent._request(messages=explicit, helper=True)["messages"] == explicit
    finally:
        agent.close()
        session.close()


@pytest.mark.asyncio
async def test_catalogue_navigation_uses_normal_model_turns_and_accounting(tmp_path):
    agent, _, session, _ = await populated(tmp_path)
    try:
        source_id = next(key for key in agent.session_memory.sources if key.startswith("r"))
        provider = Provider(
            [
                call("session_memory", {"view": "catalogue"}, "catalogue"),
                call("session_memory", {"source_ids": [source_id]}, "page"),
                answer(),
            ]
        )
        agent.provider = provider
        report = await agent.run_task("Find earlier reference details through the archive")
        assert report["stop"] == "completed" and report["model_calls"] == 3
        assert len(provider.requests) == 3
        assert report["usage"]["input_tokens"] == 240
        catalogue = json.loads(results(provider.requests[1]["messages"])["catalogue"])
        assert catalogue["entries"]
        assert not any(
            kind["type"] == "tool_call_rejected"
            for event in session.events
            if (kind := event["kind"]).get("call_id") in {"catalogue", "page"}
        )
    finally:
        agent.close()
        session.close()


@pytest.mark.asyncio
async def test_visible_delta_keeps_its_old_exact_base_after_replay(tmp_path):
    from gearfifth.core import Agent

    agent, _, session, workspace = await populated(tmp_path)
    try:
        original = results(agent.conversation.messages)["read-0"]
        agent.provider = Provider(
            [call("read", {"path": "manual-0.md", "max_lines": 1000}, "repeat"), answer()]
        )
        await agent.run_task("Recheck the first reference")
        assert any(event["kind"].get("refers_to") == "read-0" for event in session.events)
        agent.close()
        provider = Provider([answer()])
        agent = Agent(agent.config, workspace, provider, agent.tools, session)
        await agent.run_task("Continue with reference work")
        assert results(provider.requests[0]["messages"])["read-0"] == original
        assert len(results(provider.requests[0]["messages"])["read-1"].encode()) < 1024
    finally:
        agent.close()
        session.close()


@pytest.mark.asyncio
async def test_changed_file_cannot_be_offloaded_to_an_unavailable_source(tmp_path):
    agent, provider, session, workspace = await populated(tmp_path)
    try:
        original = results(agent.conversation.messages)["read-0"]
        (workspace / "manual-0.md").write_text("A new unobserved revision")
        await agent.run_task("What does SPECIAL_ENTRANCE_0 say?")
        assert results(provider.requests[-1]["messages"])["read-0"] == original
        for text in text_blocks(provider.requests[-1]):
            if text.startswith("Session memory:\n"):
                packet = json.loads(text.removeprefix("Session memory:\n"))
                assert all("SPECIAL_ENTRANCE_0:" not in span["text"] for span in packet["evidence"])
                assert "A new unobserved revision" not in text
    finally:
        agent.close()
        session.close()


@pytest.mark.asyncio
async def test_instruction_carrier_remains_visible_after_later_reads(tmp_path):
    agent, provider, session, workspace = await populated(tmp_path)
    try:
        folder = workspace / "nested"
        folder.mkdir()
        (folder / "AGENTS.md").write_text("Keep the phrase LOCAL_INSTRUCTION in all answers.")
        (folder / "source.txt").write_text("Nested source information\n" * 200)
        provider = Provider(
            [
                call("read", {"path": "nested/source.txt"}, "guided"),
                answer(),
                call("read", {"path": "manual-4.md"}, "later-a"),
                answer(),
                call("read", {"path": "manual-5.md"}, "later-b"),
                answer(),
                answer(),
            ]
        )
        agent.provider = provider
        await agent.run_task("Inspect the nested source")
        guided = results(agent.conversation.messages)["guided"]
        assert "LOCAL_INSTRUCTION" in guided
        await agent.run_task("Read the fourth reference")
        await agent.run_task("Read the fifth reference")
        await agent.run_task("Continue")
        assert results(provider.requests[-1]["messages"])["guided"] == guided
    finally:
        agent.close()
        session.close()
