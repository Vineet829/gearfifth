import asyncio

from test_session_memory import event, memory, observed

from gearfifth.core.memory import SessionMemory, encode
from gearfifth.tools import ToolRegistry


def test_path_terms_retrieve_a_source_without_body_matches(tmp_path):
    path = tmp_path / "deployment-runbook.md"
    path.write_text("Use the western cluster.\n")
    store = memory(tmp_path, observed(path, path.read_text()))
    packet = store.recall("deployment runbook")
    assert packet["evidence"][0]["id"] == "r3"
    assert "western cluster" in packet["evidence"][0]["text"]
    assert store.recall("unrelated zeppelin")["evidence"] == []


def test_heading_bonus_ranks_section_above_repeated_body_word(tmp_path):
    store = memory(
        tmp_path,
        [
            event(1, {"type": "user_message", "text": "# Quasar recovery\nUse WEST.\n"}),
            event(2, {"type": "user_message", "text": "quasar " * 120}),
        ],
        max_sources=1,
    )
    packet = store.recall("quasar")
    assert packet["evidence"][0]["id"] == "u1"
    assert "Use WEST" in packet["evidence"][0]["text"]


def test_chunk_rarity_finds_rare_constraint_over_common_query_terms(tmp_path):
    repeated = "system deployment configuration is described elsewhere.\n" * 500
    text = repeated + "# Special rule\nThe quasar must use WEST, never EAST.\n"
    store = memory(tmp_path, [event(1, {"type": "user_message", "text": text})], max_bytes=2048)
    packet = store.recall("system deployment configuration quasar")
    assert "quasar must use WEST, never EAST" in packet["evidence"][0]["text"]
    assert len(encode(packet).encode()) <= 2048


def test_frozen_evaluator_boilerplate_regression_preserves_rare_identifier(tmp_path):
    # Verbatim rare_term_boilerplate source/query from the independent, frozen
    # harness-memory-upgrade fixture. Production code never imports its oracle.
    text = "Planning review schedule revision notes are routine.\n" * 29
    text += "Archive filler without relevant subject.\n" * 20
    text += "ZXQ741: retain the signed receipt for forty days.\n"
    path = tmp_path / "operations.md"
    path.write_text(text)
    store = memory(tmp_path, observed(path, text), max_bytes=2048, max_sources=4)
    packet = store.recall("planning review schedule revision ZXQ741")
    assert "ZXQ741: retain the signed receipt for forty days." in packet["evidence"][0]["text"]
    assert len(encode(packet).encode()) <= 2048


def test_within_source_frequency_damping_and_window_fit_are_not_identifier_specific(tmp_path):
    text = "Archive status report update all remain unchanged.\n" * 70
    text += "Background information is available separately.\n" * 25
    text += "Cerulean handling requires signed acknowledgment.\n"
    store = memory(tmp_path, [event(1, {"type": "user_message", "text": text})], max_bytes=2048)
    packet = store.recall("archive status report update cerulean")
    span = packet["evidence"][0]
    assert "Cerulean handling requires signed acknowledgment." in span["text"]
    assert len(span["text"].encode()) > 1000
    assert len(encode(packet).encode()) <= 2048


def test_whole_line_neighbors_preserve_exception_across_old_chunk_boundary(tmp_path):
    rule = "deployment: EAST is the ordinary destination.\n"
    prefix = ("ambient filler".ljust(99) + "\n") * 14
    prefix += "f" * (1536 - len(rule.encode()) - len(prefix.encode()) - 1) + "\n"
    text = prefix + rule + "Except during eclipse mode: use WEST, never EAST.\n"
    assert len((prefix + rule).encode()) == 1536
    store = memory(tmp_path, [event(1, {"type": "user_message", "text": text})], max_bytes=2048)
    span = store.recall("deployment")["evidence"][0]
    assert rule in span["text"]
    assert "Except during eclipse mode: use WEST, never EAST." in span["text"]
    assert text.encode()[span["start"] : span["end"]].decode() == span["text"]
    assert span["start"] == 0 or text.encode()[span["start"] - 1 : span["start"]] == b"\n"


def test_real_numbered_tool_output_preserves_heading_and_fence_structure(tmp_path):
    path = tmp_path / "manual.md"
    path.write_text(
        "# Quasar fallback\nUse WEST.\n```markdown\n# Not a section\n```\n"
        "## Exceptions\nNever EAST during eclipse.\n"
    )
    registry = ToolRegistry(tmp_path, {"home": str(tmp_path), "mode": "build"})
    call = {"id": "read-real", "name": "read", "arguments": {"path": "manual.md"}}

    async def read():
        try:
            return await registry.execute(call, {"mode": "build", "approved": True})
        finally:
            await registry.close()

    result = asyncio.run(read())
    assert result["status"] == "success"
    store = memory(
        tmp_path,
        [
            event(1, {"type": "tool_call_requested", "call": call}),
            event(2, {"type": "tool_finished", "result": result}),
        ],
    )
    catalogue = store.recall(view="catalogue", source_ids=["r2"])
    headings = [entry["heading"] for entry in catalogue["entries"]]
    assert "1: # Quasar fallback" in headings
    assert "6: ## Exceptions" in headings
    assert "4: # Not a section" not in headings
    span = store.recall("quasar fallback")["evidence"][0]
    assert "1: # Quasar fallback\n2: Use WEST." in span["text"]
    assert span["text"] == result["output"].encode()[span["start"] : span["end"]].decode()


def test_query_dedup_keeps_latest_identical_read_but_explicit_history_is_intact(tmp_path):
    path = tmp_path / "a.md"
    path.write_text("quasar payload\nsecond constraint\n")
    other = tmp_path / "b.md"
    other.write_text(path.read_text())
    events = [
        *observed(path, path.read_text(), 1, "first"),
        *observed(path, path.read_text(), 3, "second"),
        *observed(other, other.read_text(), 5, "other-path"),
        *observed(path, "second constraint\n", 7, "partial"),
        event(9, {"type": "user_message", "text": "quasar payload"}),
        event(10, {"type": "user_message", "text": "quasar payload"}),
    ]
    store = memory(tmp_path, events)
    ids = {entry["id"] for entry in store.recall("quasar constraint")["evidence"]}
    assert {"r4", "r6", "r8", "u9", "u10"} <= ids
    assert "r2" not in ids
    assert store.recall(source_ids=["r2"])["evidence"][0]["id"] == "r2"
    catalogue_ids = {entry["id"] for entry in store.recall(view="catalogue")["entries"]}
    assert {"r2", "r4", "r6", "r8", "u9", "u10"} <= catalogue_ids


def test_read_sources_respects_task_scope_hash_policy_and_clear(tmp_path):
    path = tmp_path / "facts.md"
    path.write_text("quasar fact")
    store = memory(
        tmp_path,
        [
            event(1, {"type": "user_message", "text": "read"}),
            *observed(path, path.read_text(), 2, "c1"),
        ],
    )
    assert store.sources["r3"].call_id == "c1"
    assert store.read_sources({"c1"}, before_task=1) == {}
    assert store.read_sources({"c1"}, before_task=4)["c1"].id == "r3"
    assert store.read_sources({"different"}, before_task=4) == {}
    path.write_text("changed")
    assert store.read_sources({"c1"}, before_task=4) == {}
    path.write_text("quasar fact")
    store.observe(
        event(4, {"type": "automatic_memory_changed", "enabled": True, "cleared_through": 3})
    )
    assert store.read_sources({"c1"}, before_task=5) == {}
    fresh = SessionMemory(tmp_path, "different", [], {"enabled": True})
    assert fresh.read_sources({"c1"}, before_task=5) == {}
