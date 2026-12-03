"""Directory reuse preserves fresh observations, permissions and replay."""

import pytest
from test_core import Provider, answer, call, setup

from gearfifth.core import Agent
from gearfifth.core.history import Conversation

ARGS = {"path": "inventory", "max_results": 128}


def populate(workspace, count=100):
    directory = workspace / "inventory"
    directory.mkdir()
    for index in range(count):
        (directory / f"product_{index:03d}_catalogue.txt").write_text("entry\n")
    return directory


def outputs(messages):
    return {
        block["call_id"]: block
        for item in messages
        for block in item["content"]
        if block["type"] == "tool_result"
    }


def finished(session):
    return {
        event["kind"]["result"]["call_id"]: event["kind"]["result"]
        for event in session.events
        if event["kind"]["type"] == "tool_finished"
    }


async def close(agent, session):
    agent.close()
    await agent.tools.close()
    session.close()


@pytest.mark.asyncio
async def test_repeated_directory_list_is_shortened_only_in_context(tmp_path):
    agent, provider, session, work, _ = setup(
        tmp_path,
        [call("list", ARGS, "first"), call("list", ARGS, "second"), answer()],
    )
    directory = populate(work)
    try:
        report = await agent.run_task("Check the inventory twice.")
        full = finished(session)
        visible = outputs(provider.requests[-1]["messages"])
        assert report["stop"] == "completed" and report["model_calls"] == 3
        assert full["first"]["output"] == full["second"]["output"]
        assert len(full["second"]["output"].encode()) > 1000
        assert visible["first"]["output"] == full["first"]["output"]
        assert "Same output as call first" in visible["second"]["output"]
        assert not visible["second"]["is_error"]
        assert len(list(directory.iterdir())) == 100
        assert Conversation.from_events(session.events).messages == agent.conversation.messages
    finally:
        await close(agent, session)


@pytest.mark.asyncio
async def test_changed_directory_is_reexecuted_and_returns_exact_delta(tmp_path):
    def changed(request):
        (directory / "product_ADDED_é.txt").write_text("new\n")
        (directory / "product_050_catalogue.txt").unlink()
        return call("list", ARGS, "second")

    agent, provider, session, work, _ = setup(
        tmp_path, [call("list", ARGS, "first"), changed, answer()]
    )
    directory = populate(work)
    try:
        assert (await agent.run_task("Check the current inventory."))["stop"] == "completed"
        full = finished(session)
        delta = outputs(provider.requests[-1]["messages"])["second"]["output"]
        assert full["first"]["output"] != full["second"]["output"]
        assert "+inventory/product_ADDED_é.txt" in delta
        assert "-inventory/product_050_catalogue.txt" in delta
        assert "all other lines are the same" in delta
        assert len(delta.encode()) < len(full["second"]["output"].encode())
        assert Conversation.from_events(session.events).messages == agent.conversation.messages
    finally:
        await close(agent, session)


@pytest.mark.asyncio
async def test_requesting_a_shortened_listing_again_returns_full_output(tmp_path):
    agent, provider, session, work, _ = setup(
        tmp_path, [*(call("list", ARGS, name) for name in ("first", "second", "third")), answer()]
    )
    populate(work)
    try:
        await agent.run_task("Recheck the inventory when detail is needed.")
        visible = outputs(provider.requests[-1]["messages"])
        assert "Same output" in visible["second"]["output"]
        assert visible["third"]["output"] == finished(session)["third"]["output"]
        assert visible["first"]["output"] == visible["third"]["output"]
    finally:
        await close(agent, session)


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["denied", "missing"])
async def test_repeated_listing_rechecks_policy_and_current_files(tmp_path, failure):
    def invalidate(request):
        if failure == "denied":
            agent.policy.denied_tools.add("list")
        else:
            directory.rename(work / "relocated")
        return call("list", ARGS, "second")

    agent, provider, session, work, _ = setup(
        tmp_path, [call("list", ARGS, "first"), invalidate, answer()]
    )
    directory = populate(work)
    try:
        await agent.run_task("Check inventory and report any access failure.")
        second = outputs(provider.requests[-1]["messages"])["second"]
        assert second["is_error"] and "Same output" not in second["output"]
        assert "Not run:" in second["output"]
        if failure == "denied":
            assert "explicitly denied" in second["output"]
        else:
            assert "does not exist" in second["output"]
        assert Conversation.from_events(session.events).messages == agent.conversation.messages
    finally:
        await close(agent, session)


@pytest.mark.asyncio
async def test_small_listing_and_changed_arguments_remain_full(tmp_path):
    agent, provider, session, work, _ = setup(
        tmp_path,
        [
            call("list", ARGS, "first"),
            call("list", ARGS, "small"),
            call("list", {}, "other"),
            answer(),
        ],
    )
    populate(work, 1)
    try:
        await agent.run_task("Inspect both inventory and project.")
        visible = outputs(provider.requests[-1]["messages"])
        for name, result in finished(session).items():
            assert visible[name]["output"] == result["output"]
        assert not any(event["kind"]["type"] == "result_shortened" for event in session.events)
    finally:
        await close(agent, session)


@pytest.mark.asyncio
async def test_identical_large_listings_with_different_arguments_stay_full(tmp_path):
    agent, provider, session, work, _ = setup(
        tmp_path,
        [
            call("list", ARGS, "first"),
            call("list", {**ARGS, "max_results": 129}, "second"),
            answer(),
        ],
    )
    populate(work)
    try:
        await agent.run_task("Inspect the inventory using both bounds.")
        full = finished(session)
        assert full["first"]["output"] == full["second"]["output"]
        visible = outputs(provider.requests[-1]["messages"])
        assert visible["second"]["output"] == full["second"]["output"]
    finally:
        await close(agent, session)


@pytest.mark.asyncio
async def test_two_listings_in_one_reply_keep_a_visible_full_base(tmp_path):
    first = call("list", ARGS, "first")
    batch = [first[0], call("list", ARGS, "second")[0], *first[1:]]
    agent, provider, session, work, _ = setup(tmp_path, [batch, answer()])
    populate(work)
    try:
        report = await agent.run_task("Check the inventory twice.")
        assert report["model_calls"] == 2
        visible = outputs(provider.requests[-1]["messages"])
        assert visible["first"]["output"] == finished(session)["first"]["output"]
        assert "Same output as call first" in visible["second"]["output"]
        assert Conversation.from_events(session.events).messages == agent.conversation.messages
    finally:
        await close(agent, session)


@pytest.mark.asyncio
async def test_shortened_listing_survives_resume_and_returns_full_on_request(tmp_path):
    agent, _, session, work, _ = setup(
        tmp_path, [call("list", ARGS, "first"), call("list", ARGS, "second"), answer()]
    )
    populate(work)
    try:
        await agent.run_task("Check the inventory.")
        before = agent.conversation.messages
        agent.close()
        provider = Provider([call("list", ARGS, "third"), answer()])
        agent = Agent(agent.config, work, provider, agent.tools, session)
        assert agent.conversation.messages == before
        await agent.run_task("Show the inventory detail again.")
        visible = outputs(provider.requests[-1]["messages"])
        assert "Same output" in visible["second"]["output"]
        assert visible["third"]["output"] == finished(session)["third"]["output"]
        assert Conversation.from_events(session.events).messages == agent.conversation.messages
    finally:
        await close(agent, session)


@pytest.mark.asyncio
async def test_compaction_expands_listing_when_its_base_is_removed(tmp_path):
    agent, provider, session, work, _ = setup(
        tmp_path,
        [
            call("list", ARGS, "first"),
            answer("Earlier detailed analysis. " * 2000),
            call("list", ARGS, "second"),
            answer(),
            answer("Earlier inventory inspection completed."),
            answer(),
        ],
    )
    populate(work)
    try:
        await agent.run_task("Inspect inventory and analyze its catalogue.")
        await agent.run_task("Check it again.")
        assert "Same output" in outputs(agent.conversation.messages)["second"]["output"]
        await agent.compact()
        visible = outputs(agent.conversation.messages)
        assert "first" not in visible
        assert visible["second"]["output"] == finished(session)["second"]["output"]
        assert Conversation.from_events(session.events).messages == agent.conversation.messages
        await agent.run_task("Continue from the retained evidence.")
        assert outputs(provider.requests[-1]["messages"])["second"] == visible["second"]
        assert not any("first above" in block["output"] for block in visible.values())
    finally:
        await close(agent, session)


@pytest.mark.asyncio
async def test_listing_that_loads_folder_instructions_is_not_a_reference_base(tmp_path):
    agent, provider, session, work, _ = setup(
        tmp_path,
        [call("list", ARGS, "guided"), call("list", ARGS, "second"), answer()],
    )
    directory = populate(work)
    (directory / "AGENTS.md").write_text("Keep LOCAL_INVENTORY_RULE visible.\n")
    try:
        await agent.run_task("Inspect the inventory twice.")
        visible = outputs(provider.requests[-1]["messages"])
        assert "LOCAL_INVENTORY_RULE" in visible["guided"]["output"]
        assert visible["second"]["output"] == finished(session)["second"]["output"]
        assert "Same output" not in visible["second"]["output"]
    finally:
        await close(agent, session)
