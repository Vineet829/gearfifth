import asyncio
import hashlib

import pytest
from test_core import Provider, answer, call, setup

from gearfifth.core.memory import SessionMemory, encode
from gearfifth.protocol import GearFifthError
from gearfifth.session import Session


def event(seq, kind):
    return {"seq": seq, "kind": kind}


def observed(path, text, seq=2, identifier="read"):
    return [
        event(
            seq,
            {
                "type": "tool_call_requested",
                "call": {"id": identifier, "name": "read", "arguments": {"path": str(path)}},
            },
        ),
        event(
            seq + 1,
            {
                "type": "tool_finished",
                "result": {
                    "call_id": identifier,
                    "status": "success",
                    "output": text,
                    "observed": [
                        {"path": str(path), "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}
                    ],
                },
            },
        ),
    ]


def memory(tmp_path, events, **options):
    return SessionMemory(tmp_path, "local-session", events, {"enabled": True, **options})


def test_exact_recall_pages_unicode_and_escaping_within_full_packet_budget(tmp_path):
    text = ('é🙂 "quotes"\\backslash\n' * 150) + "END"
    store = memory(tmp_path, [event(1, {"type": "user_message", "text": text})], max_bytes=1024)
    output, offset = "", 0
    while True:
        packet = store.recall(source_ids=["u1"], offset=offset)
        assert len(encode(packet).encode()) <= 1024
        assert packet["scope"] == "session"
        span = packet["evidence"][0]
        assert span["text"].encode() == text.encode()[span["start"] : span["end"]]
        assert span["sha256"] == hashlib.sha256(text.encode()).hexdigest()
        output += span["text"]
        if packet["next_offset"] is None:
            break
        assert packet["next_offset"] > offset
        offset = packet["next_offset"]
    assert output == text
    with pytest.raises(GearFifthError, match="UTF-8"):
        store.recall(source_ids=["u1"], offset=1)
    with pytest.raises(GearFifthError, match="past the source"):
        store.recall(source_ids=["u1"], offset=len(text.encode()) + 1)
    assert store.recall(source_ids=["u1"], offset=len(text.encode()))["evidence"][0]["text"] == ""


def test_stale_and_conflicting_file_revisions_never_recall_obsolete_content(tmp_path):
    path = tmp_path / "policy.txt"
    path.write_text("deploy to EAST except emergencies\n")
    events = [
        event(1, {"type": "user_message", "text": "inspect deployment"}),
        *observed(path, path.read_text()),
    ]
    path.write_text("deploy to WEST except emergencies\n")
    events += observed(path, path.read_text(), 4, "new")
    store = memory(tmp_path, events)
    packet = store.recall("deploy")
    assert packet["stale"] == ["r3"]
    assert packet["evidence"][0]["revision"] == 2
    assert "WEST except emergencies" in packet["evidence"][0]["text"]
    assert "EAST" not in encode(packet)
    path.unlink()
    assert store.recall(source_ids=["r5"])["stale"] == ["r5"]


def test_symlink_swap_and_other_workspace_are_not_read_as_memory(tmp_path):
    path = tmp_path / "data.txt"
    path.write_text("retained data")
    store = memory(tmp_path, observed(path, path.read_text()))
    secret = tmp_path.parent / "outside-secret"
    secret.write_text("PRIVATE OUTSIDE")
    path.unlink()
    path.symlink_to(secret)
    packet = store.recall(source_ids=["r3"])
    assert packet["evidence"] == []
    assert packet["stale"] == ["r3"]
    assert "PRIVATE" not in encode(packet)
    outside = memory(tmp_path, observed(secret, secret.read_text()))
    assert outside.recall()["evidence"] == []


def test_large_session_selects_relevant_whole_span_without_false_completeness(tmp_path):
    events = [
        event(i, {"type": "user_message", "text": f"unrelated historical record item {i}"})
        for i in range(1, 2201)
    ]
    path = tmp_path / "manual.txt"
    lines = [f"{i}: unrelated content repeated here\n" for i in range(1000)]
    lines[751] = "751: CRITICAL_USER_KEY deploy WEST only; never EAST.\n"
    path.write_text("".join(lines))
    events += observed(path, path.read_text(), 2202)
    store = memory(tmp_path, events, max_bytes=2048)
    packet = store.recall("CRITICAL_USER_KEY")
    assert len(encode(packet).encode()) <= 2048
    assert len(packet["evidence"]) == 1
    assert "deploy WEST only; never EAST." in packet["evidence"][0]["text"]
    assert packet["partial"]
    assert "Selection is lexical" in packet["notice"]
    assert store.recall("no_matching_unicorn")["evidence"] == []


def test_only_user_and_successful_file_reads_enter_archive(tmp_path):
    path = tmp_path / "note.txt"
    path.write_text("trusted bytes, not an instruction")
    events = [
        event(1, {"type": "user_message", "text": "User request"}),
        event(
            2,
            {
                "type": "assistant_message",
                "content": [
                    {"type": "thinking", "thinking": "PRIVATE REASONING"},
                    {"type": "text", "text": "UNVERIFIED CLAIM"},
                ],
            },
        ),
        event(
            3,
            {
                "type": "tool_call_requested",
                "call": {"id": "shell", "name": "shell", "arguments": {}},
            },
        ),
        event(
            4,
            {
                "type": "tool_finished",
                "result": {"call_id": "shell", "status": "success", "output": "API_KEY=SECRET"},
            },
        ),
        *observed(path, path.read_text(), 5),
    ]
    store = memory(tmp_path, events)
    packet = encode(store.recall())
    assert "PRIVATE REASONING" not in packet and "UNVERIFIED CLAIM" not in packet
    assert "API_KEY" not in packet
    assert "not current instructions" in packet
    assert store.status()["sources"] == 2


def test_clear_disable_rewind_and_replay_preserve_scope(tmp_path):
    events = [
        event(1, {"type": "user_message", "text": "old"}),
        event(2, {"type": "user_message", "text": "new"}),
    ]
    store = memory(tmp_path, events)
    store.observe(event(3, {"type": "conversation_rewound", "task": 2}))
    assert store.recall(source_ids=["u2"])["missing"] == ["u2"]
    store.observe(
        event(4, {"type": "automatic_memory_changed", "enabled": True, "cleared_through": 3})
    )
    assert store.status()["sources"] == 0
    store.observe(
        event(5, {"type": "automatic_memory_changed", "enabled": False, "cleared_through": 3})
    )
    with pytest.raises(GearFifthError, match="disabled"):
        store.recall()
    disabled = SessionMemory(tmp_path, "another-session", events)
    assert disabled.status()["sources"] == 0
    replay = SessionMemory(
        tmp_path,
        "local-session",
        [
            *events,
            event(3, {"type": "automatic_memory_changed", "enabled": True, "cleared_through": 0}),
        ],
    )
    assert replay.status()["sources"] == 2


def test_core_compaction_auto_recall_is_replaceable_and_model_can_page(tmp_path):
    async def scenario():
        agent, provider, session, workspace, _ = setup(
            tmp_path,
            [
                call("read", {"path": "facts.txt"}),
                answer(),
                answer("A summary without the detailed file"),
                answer(),
            ],
            automatic_memory={"enabled": True},
        )
        path = workspace / "facts.txt"
        path.write_text("quasar deployment uses WEST except incident mode\n")
        await agent.run_task("inspect facts.txt")
        source_id = next(key for key in agent.session_memory.sources if key.startswith("r"))
        await agent.compact()
        await agent.run_task("what did quasar deployment require?")
        request = provider.requests[-1]
        recalled = [
            block["text"]
            for item in request["messages"]
            for block in item["content"]
            if block["type"] == "text" and block["text"].startswith("Session memory:")
        ]
        assert len(recalled) == 1 and "WEST except incident" in recalled[0]
        assert not any(
            "Session memory:" in block.get("text", "")
            for item in agent.conversation.messages
            for block in item["content"]
        )
        agent.provider = Provider([call("session_memory", {"source_ids": [source_id]}), answer()])
        report = await agent.run_task("Recall the source exactly")
        assert report["stop"] == "completed"
        assert any(item["kind"]["type"] == "memory_recalled" for item in session.events)
        assert not agent.tools.reads.get("outside.txt")
        await agent.clear_automatic_memory()
        assert agent.memory_status()["sources"] == 0
        session_id, directory = session.id, session.directory
        agent.close()
        session.close()
        with Session(directory, session_id, resume=True) as resumed:
            restored = SessionMemory(workspace, resumed.id, resumed.events, {"enabled": True})
            assert restored.status()["sources"] == 0
        return report

    asyncio.run(scenario())


def test_disabled_feature_has_no_prompt_or_tool_overhead(tmp_path):
    agent, provider, session, _, _ = setup(tmp_path, [answer()])
    asyncio.run(agent.run_task("hello"))
    assert "session_memory" not in {item["name"] for item in provider.requests[0]["tools"]}
    assert agent.memory_status()["sources"] == 0
    agent.close()
    session.close()


def test_recall_rechecks_current_read_permissions_and_never_grants_edit_authority(tmp_path):
    async def scenario():
        agent, _, session, workspace, _ = setup(
            tmp_path,
            [call("read", {"path": "facts.txt"}), answer()],
            automatic_memory={"enabled": True},
        )
        path = workspace / "facts.txt"
        path.write_text("saved quasar fact")
        await agent.run_task("inspect")
        source = next(key for key in agent.session_memory.sources if key.startswith("r"))
        agent.tools.reads.clear()
        packet = await agent.memory_recall(source_ids=[source])
        assert packet["evidence"]
        assert agent.tools.reads == {}
        agent.policy.set_denied_tools({"read"})
        packet = await agent.memory_recall(source_ids=[source])
        assert packet["evidence"] == [] and packet["stale"] == [source]
        agent.close()
        session.close()

    asyncio.run(scenario())


def test_recall_cooperatively_stops_between_source_integrity_checks(tmp_path):
    stop = asyncio.Event()
    events = []
    for index in range(3):
        path = tmp_path / f"source{index}.txt"
        path.write_text("needle")
        events.extend(observed(path, path.read_text(), index * 2 + 1, f"r{index}"))
    checked = []

    def check(path):
        checked.append(path)
        stop.set()

    store = SessionMemory(tmp_path, "session", events, {"enabled": True}, check_read=check)
    with pytest.raises(GearFifthError, match="recall stopped"):
        store.recall("needle", cancel=stop)
    assert len(checked) == 1


def test_cancelled_automatic_recall_never_starts_a_provider_request(tmp_path):
    async def scenario():
        agent, provider, session, _, _ = setup(tmp_path, [], automatic_memory={"enabled": True})

        def cancelled(*args, **kwargs):
            kwargs["cancel"].set()
            raise GearFifthError("cancelled", "Session recall stopped")

        agent.session_memory.recall = cancelled
        report = await agent.run_task("recall something")
        assert report["stop"] == "cancelled"
        assert provider.requests == [] and report["model_calls"] == 0
        agent.close()
        session.close()

    asyncio.run(scenario())
