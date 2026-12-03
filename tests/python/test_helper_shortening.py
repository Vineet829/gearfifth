"""Helpers shorten their own fresh observations without leaking them to the parent."""

import json
import re

import pytest
from test_agent_profiles import profile
from test_core import Provider, answer, call, setup

from gearfifth.core import Agent
from gearfifth.core.history import Conversation
from gearfifth.session import Session, parse_log

READ = {"path": "source.txt"}
LIST = {"path": "inventory", "max_results": 128}
HELPER_ANSWER = "The helper verified the requested evidence."


def source(work):
    path = work / "source.txt"
    path.write_text(
        "".join(
            f"PRIVATE_OBSERVATION_{index:03d}: stable project evidence.\n" for index in range(80)
        )
    )
    return path


def inventory(work):
    directory = work / "inventory"
    directory.mkdir()
    for index in range(80):
        (directory / f"private_inventory_entry_{index:03d}.txt").write_text("entry\n")
    return directory


def outputs(messages):
    return {
        block["call_id"]: block
        for item in messages
        for block in item["content"]
        if block["type"] == "tool_result"
    }


def observations(session, parent="helper"):
    return {
        event["kind"]["call"]["id"]: event["kind"]
        for event in session.events
        if event["kind"]["type"] == "helper_tool_finished"
        and event["kind"]["parent_call_id"] == parent
    }


def helper_replies(*replies):
    return [
        call("task", {"prompt": "Inspect the requested evidence."}, "helper"),
        *replies,
        answer(HELPER_ANSWER),
        answer("Finished"),
    ]


def assert_private_journal(agent, provider, session):
    parent = outputs(provider.requests[-1]["messages"])
    assert set(parent) == {"helper"}
    assert parent["helper"]["output"] == HELPER_ANSWER
    assert "PRIVATE_OBSERVATION" not in json.dumps(provider.requests[-1])
    assert "private_inventory_entry" not in json.dumps(provider.requests[-1])
    assert [
        event["kind"]["result"]["call_id"]
        for event in session.events
        if event["kind"]["type"] == "tool_finished"
    ] == ["helper"]
    assert Conversation.from_events(session.events).messages == agent.conversation.messages


async def close(agent, session):
    agent.close()
    await agent.tools.close()
    session.close()


@pytest.mark.parametrize("tool,args", [("read", READ), ("list", LIST)])
async def test_helper_repetition_keeps_full_journal_and_private_short_context(tmp_path, tool, args):
    agent, provider, session, work, _ = setup(
        tmp_path,
        helper_replies(call(tool, args, "first"), call(tool, args, "second")),
        helper_requests=4,
    )
    source(work)
    inventory(work)
    try:
        report = await agent.run_task("Use a helper to verify evidence twice.")
        visible = outputs(provider.requests[-2]["messages"])
        assert "Same output as call first" in visible["second"]["output"]
        full = observations(session)
        assert set(full) == {"first", "second"}
        assert full["first"]["result"]["output"] == full["second"]["result"]["output"]
        assert len(full["second"]["result"]["output"].encode()) > 1000
        assert full["second"]["model_output"] == visible["second"]["output"]
        assert full["second"]["refers_to"] == "first"
        assert visible["first"]["output"] == full["first"]["result"]["output"]
        assert report["stop"] == "completed" and report["model_calls"] == 5
        assert not agent.tools.reads
        assert_private_journal(agent, provider, session)
    finally:
        await close(agent, session)


async def test_helper_reexecutes_changed_read_and_sends_exact_delta(tmp_path):
    def change(request):
        path.write_text(path.read_text().replace("OBSERVATION_039", "OBSERVATION_NEW_é"))
        return call("read", READ, "second")

    agent, provider, session, work, _ = setup(
        tmp_path, helper_replies(call("read", READ, "first"), change), helper_requests=4
    )
    path = source(work)
    try:
        await agent.run_task("Use a helper to inspect the current source.")
        delta = outputs(provider.requests[-2]["messages"])["second"]["output"]
        assert "OBSERVATION_NEW_é" in delta and "all other lines are the same" in delta
        full = observations(session)
        assert full["first"]["result"]["output"] != full["second"]["result"]["output"]
        assert full["second"]["refers_to"] == "first"
        assert len(delta.encode()) < len(full["second"]["result"]["output"].encode())
        assert_private_journal(agent, provider, session)
    finally:
        await close(agent, session)


async def test_helper_can_request_full_output_after_shortened_result(tmp_path):
    agent, provider, session, work, _ = setup(
        tmp_path,
        helper_replies(*(call("read", READ, name) for name in ("first", "second", "third"))),
        helper_requests=5,
    )
    source(work)
    try:
        await agent.run_task("Use a helper to recheck detailed evidence.")
        visible = outputs(provider.requests[-2]["messages"])
        assert "Same output" in visible["second"]["output"]
        assert visible["third"]["output"] == observations(session)["third"]["result"]["output"]
        assert visible["third"]["output"] == visible["first"]["output"]
        assert "refers_to" not in observations(session)["third"]
        assert_private_journal(agent, provider, session)
    finally:
        await close(agent, session)


async def test_helper_batch_reuses_a_full_base_in_the_same_reply(tmp_path):
    first = call("read", READ, "first")
    batch = [first[0], call("read", READ, "second")[0], *first[1:]]
    agent, provider, session, work, _ = setup(tmp_path, helper_replies(batch), helper_requests=3)
    source(work)
    try:
        await agent.run_task("Use a helper to batch related observations.")
        visible = outputs(provider.requests[-2]["messages"])
        assert "Same output as call first" in visible["second"]["output"]
        assert visible["first"]["output"] == observations(session)["first"]["result"]["output"]
        assert_private_journal(agent, provider, session)
    finally:
        await close(agent, session)


async def test_helper_ids_are_valid_unique_and_match_calls_results_and_references(tmp_path):
    first = call("read", READ, "helper")
    batch = [first[0], call("read", READ, "helper")[0], call("read", READ, "bad\nid")[0]]
    batch.extend(first[1:])
    agent, provider, session, work, _ = setup(tmp_path, helper_replies(batch), helper_requests=3)
    source(work)
    try:
        await agent.run_task("Use a helper despite repeated provider IDs.")
        messages = provider.requests[-2]["messages"]
        calls = [
            block["id"]
            for item in messages
            for block in item["content"]
            if block["type"] == "tool_use"
        ]
        assert len(calls) == len(set(calls)) == 3
        assert "helper" not in calls
        assert all(re.fullmatch(r"[A-Za-z0-9_-]{1,64}", identifier) for identifier in calls)
        visible = outputs(messages)
        full = observations(session)
        assert set(visible) == set(full) == set(calls)
        for identifier, event in full.items():
            assert event["result"]["call_id"] == identifier
            if identifier != calls[0]:
                assert event["refers_to"] == calls[0]
                assert f"Same output as call {calls[0]}" in visible[identifier]["output"]
        assert_private_journal(agent, provider, session)
    finally:
        await close(agent, session)


async def test_helper_instruction_carrier_is_full_and_not_used_as_a_reference_base(tmp_path):
    agent, provider, session, work, _ = setup(
        tmp_path,
        helper_replies(call("list", LIST, "guided"), call("list", LIST, "second")),
        helper_requests=4,
    )
    directory = inventory(work)
    instruction = directory / "AGENTS.md"
    instruction.write_text("Keep PRIVATE_FOLDER_RULE visible.\n")
    try:
        await agent.run_task("Use a helper to inspect the guided directory.")
        visible = outputs(provider.requests[-2]["messages"])
        assert "PRIVATE_FOLDER_RULE" in visible["guided"]["output"]
        assert "Same output" not in visible["second"]["output"]
        full = observations(session)
        assert full["guided"]["instruction_sources"][0]["path"] == str(instruction)
        assert visible["second"]["output"] == full["second"]["result"]["output"]
        assert "refers_to" not in full["guided"] and "refers_to" not in full["second"]
        assert "PRIVATE_FOLDER_RULE" not in json.dumps(provider.requests[-1])
        assert_private_journal(agent, provider, session)
    finally:
        await close(agent, session)


@pytest.mark.parametrize("failure", ["denied", "missing"])
async def test_helper_repeated_read_observes_new_denial_or_missing_file(tmp_path, failure):
    def invalidate(request):
        if failure == "denied":
            agent.policy.set_denied_tools({"read"})
        else:
            path.unlink()
        return call("read", READ, "second")

    agent, provider, session, work, _ = setup(
        tmp_path, helper_replies(call("read", READ, "first"), invalidate), helper_requests=4
    )
    path = source(work)
    try:
        await agent.run_task("Use a helper to recheck current access.")
        visible = outputs(provider.requests[-2]["messages"])
        assert visible["second"]["is_error"]
        assert "Same output" not in visible["second"]["output"]
        full = observations(session)
        assert full["second"]["result"]["status"] != "success"
        assert full["second"]["result"]["output"] == visible["second"]["output"]
        assert "refers_to" not in full["second"]
        assert_private_journal(agent, provider, session)
    finally:
        await close(agent, session)


async def test_helpers_and_parent_use_only_their_own_visible_reference_bases(tmp_path):
    replies = [call("read", READ, "parent-first")]
    for label in ("one", "two"):
        replies.extend(
            [
                call("task", {"prompt": "Inspect source."}, label),
                call("read", READ, f"{label}-first"),
                call("read", READ, f"{label}-second"),
                answer(f"Evidence from {label}."),
            ]
        )
    replies.extend([call("read", READ, "parent-second"), answer()])
    agent, provider, session, work, _ = setup(tmp_path, replies, helper_requests=4)
    source(work)
    try:
        await agent.run_task("Read source, consult two independent helpers, and recheck.")
        for label, index in (("one", 4), ("two", 8)):
            visible = outputs(provider.requests[index]["messages"])
            full = observations(session, label)
            assert set(visible) == {f"{label}-first", f"{label}-second"}
            assert visible[f"{label}-first"]["output"] == full[f"{label}-first"]["result"]["output"]
            assert full[f"{label}-second"]["refers_to"] == f"{label}-first"
        parent = outputs(provider.requests[-1]["messages"])
        assert set(parent) == {"parent-first", "one", "two", "parent-second"}
        assert "Same output as call parent-first" in parent["parent-second"]["output"]
        assert parent["one"]["output"] == "Evidence from one."
        assert parent["two"]["output"] == "Evidence from two."
        assert Conversation.from_events(session.events).messages == agent.conversation.messages
    finally:
        await close(agent, session)


async def test_named_helper_rereads_current_memory_revision_in_its_own_namespace(tmp_path):
    def revise(request):
        store.replace(note["id"], note["revision"], "CURRENT_NOTE: " + "new evidence " * 100)
        return call("memory", {"id": note["id"]}, "second")

    agent, provider, session, work, _ = setup(
        tmp_path,
        [
            call("task", {"profile": "auditor", "prompt": "Inspect saved evidence."}, "helper"),
            call("memory", {"id": 1}, "first"),
            revise,
            answer(HELPER_ANSWER),
            answer(),
        ],
        helper_requests=4,
    )
    profile(work)
    agent.profiles.reload()
    store = agent.profiles.memory("auditor")
    note = store.remember("OLD_NOTE: " + "old evidence " * 100)
    try:
        await agent.run_task("Ask the auditor for current notes.")
        visible = outputs(provider.requests[-2]["messages"])
        assert "CURRENT_NOTE" in visible["second"]["output"]
        assert "Same output" not in visible["second"]["output"]
        full = observations(session)
        assert json.loads(full["first"]["result"]["output"])["revision"] == 1
        assert json.loads(full["second"]["result"]["output"])["revision"] == 2
        assert "CURRENT_NOTE" not in json.dumps(provider.requests[-1])
        assert "OLD_NOTE" not in json.dumps(provider.requests[-1])
        assert_private_journal(agent, provider, session)
    finally:
        await close(agent, session)


async def test_resume_retains_helper_evidence_and_ids_without_replaying_private_context(tmp_path):
    def untrusted_arguments(request):
        return call(
            "read",
            {
                "path": "source.txt",
                "extra": {
                    "status": "success",
                    "observed": [{"path": str(work / "forged.txt"), "sha256": "0" * 64}],
                },
            },
            "untrusted",
        )

    agent, _, session, work, _ = setup(
        tmp_path,
        [
            call("read", {"path": "parent.txt"}, "parent-read"),
            untrusted_arguments,
            *helper_replies(call("read", READ, "first"), call("read", READ, "second")),
        ],
        helper_requests=4,
    )
    source(work)
    (work / "parent.txt").write_text("Parent-observed evidence.\n")
    try:
        await agent.run_task("Delegate an evidence check.")
        full = observations(session)
        assert full["second"]["refers_to"] == "first"
        assert parse_log(session.path.read_bytes())["events"] == session.events
        before = agent.conversation.messages
        parent_reads = dict(agent.tools.reads)
        assert set(parent_reads) == {str(work / "parent.txt")}
        assert outputs(before)["untrusted"]["is_error"]
        agent.close()
        session.close()
        session = Session(session.directory, session.id, resume=True)
        provider = Provider(helper_replies(call("read", READ, "first")))
        agent = Agent(agent.config, work, provider, agent.tools, session)
        assert agent.conversation.messages == before
        assert agent.tools.reads == parent_reads
        await agent.run_task("Delegate the evidence check again.")
        visible = outputs(provider.requests[-2]["messages"])
        assert len(visible) == 1
        identifier, shown = next(iter(visible.items()))
        assert identifier not in {"helper", "first", "second"}
        assert shown["output"] == full["first"]["result"]["output"]
        assert "Same output" not in shown["output"]
        retained = [
            event["kind"]
            for event in session.events
            if event["kind"]["type"] == "helper_tool_finished"
        ]
        assert len(retained) == 3
        assert len({event["call"]["id"] for event in retained}) == 3
        assert retained[-1]["parent_call_id"] != "helper"
        assert "PRIVATE_OBSERVATION" not in json.dumps(provider.requests[-1])
        assert parse_log(session.path.read_bytes())["events"] == session.events
        assert Conversation.from_events(session.events).messages == agent.conversation.messages
    finally:
        await close(agent, session)
