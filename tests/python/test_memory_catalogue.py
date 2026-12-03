import asyncio

import pytest
from test_session_memory import event, memory, observed

from gearfifth.core.memory import SessionMemory, encode
from gearfifth.protocol import GearFifthError


def pages(store, **kwargs):
    cursor, visited = None, set()
    while True:
        packet = store.recall(view="catalogue", cursor=cursor, **kwargs)
        assert len(encode(packet).encode()) <= kwargs.get("max_bytes", store.options["max_bytes"])
        assert packet["view"] == "catalogue" and packet["evidence"] == []
        yield packet
        following = packet["next_cursor"]
        if following is None:
            return
        assert following not in visited
        if cursor is not None:
            assert tuple(map(int, following.split(":"))) > tuple(map(int, cursor.split(":")))
        visited.add(following)
        cursor = following


def test_catalogue_navigation_recovers_paraphrase_without_lexical_overlap(tmp_path):
    path = tmp_path / "billing-handbook.md"
    path.write_text(
        "# Payment terms\n"
        + "Ordinary charges apply.\n" * 80
        + "## Voided symposium\nAttendees receive ninety percent reimbursement.\n"
    )
    store = memory(tmp_path, observed(path, path.read_text()), max_bytes=1024, max_sources=1)
    assert store.recall("abandoned conference refund")["evidence"] == []
    sources = [entry for packet in pages(store) for entry in packet["entries"]]
    assert len(sources) == 1 and sources[0]["path"] == str(path)
    preview = sources[0]["preview"]
    assert preview["text"] == path.read_bytes()[preview["start"] : preview["end"]].decode()
    outlines = [entry for packet in pages(store, source_ids=["r3"]) for entry in packet["entries"]]
    section = next(entry for entry in outlines if entry["heading"] == "## Voided symposium")
    packet = store.recall(source_ids=[section["id"]], offset=section["start"])
    assert "ninety percent reimbursement" in packet["evidence"][0]["text"]
    assert outlines[0]["end"] == section["start"]


def test_source_and_section_pagination_are_bounded_exact_and_deterministic(tmp_path):
    text = '# é🙂 "quoted"\\heading\n' + "é🙂 data\n" * 10
    events = [event(seq, {"type": "user_message", "text": text + str(seq)}) for seq in range(1, 18)]
    store = memory(tmp_path, events, max_bytes=1024)
    packets = list(pages(store))
    assert all(packet["partial"] for packet in packets)
    assert [item["id"] for packet in packets for item in packet["entries"]] == [
        f"u{seq}" for seq in range(1, 18)
    ]
    assert packets == list(pages(store))
    for packet in packets:
        for item in packet["entries"]:
            source = store.sources[item["id"]]
            assert item["sha256"] == source.sha256 and item["revision"] == 1
            preview = item["preview"]
            assert preview["text"].encode() == source.text.encode()[: preview["end"]]


@pytest.mark.parametrize("cursor", ["garbage", "1:-1", "01:0", "1:00", "1:1", "999:0", 1, []])
def test_catalogue_rejects_malformed_noncanonical_or_out_of_scope_cursors(tmp_path, cursor):
    store = memory(tmp_path, [event(1, {"type": "user_message", "text": "# Heading\nbody"})])
    with pytest.raises(GearFifthError, match="cursor"):
        store.recall(view="catalogue", cursor=cursor)


def test_cursor_cannot_escape_source_exclusion_task_or_cleared_scope(tmp_path):
    store = memory(
        tmp_path, [event(i, {"type": "user_message", "text": f"item {i}"}) for i in (1, 2)]
    )
    for kwargs in ({"exclude": {"u2"}}, {"before_task": 2}, {"source_ids": ["u1"]}):
        with pytest.raises(GearFifthError, match="scope"):
            store.recall(view="catalogue", cursor="2:0", **kwargs)
    store.observe(event(3, {"type": "conversation_rewound", "task": 2}))
    assert store.recall(view="catalogue", source_ids=["u2"])["missing"] == ["u2"]
    store.observe(
        event(4, {"type": "automatic_memory_changed", "enabled": True, "cleared_through": 3})
    )
    assert store.recall(view="catalogue")["entries"] == []
    with pytest.raises(GearFifthError, match="scope"):
        store.recall(view="catalogue", cursor="1:0")
    assert memory(tmp_path, []).recall(view="catalogue")["entries"] == []


@pytest.mark.parametrize("single", [False, True])
def test_catalogue_does_not_expose_stale_or_protected_previews_or_headings(tmp_path, single):
    path = tmp_path / "secret.md"
    path.write_text("# Hidden policy\nPRIVATE DETAILS\n")
    events = observed(path, path.read_text())

    def deny(path):
        raise GearFifthError("denied", "Protected path")

    store = SessionMemory(tmp_path, "session", events, {"enabled": True}, check_read=deny)
    kwargs = {"source_ids": ["r3"]} if single else {}
    packet = store.recall(view="catalogue", **kwargs)
    assert packet["stale"] == ["r3"] and packet["entries"] == []
    assert "Hidden policy" not in encode(packet) and "PRIVATE" not in encode(packet)
    store.check_read = None
    path.write_text("different revision")
    assert store.recall(view="catalogue", **kwargs)["entries"] == []


def test_oversized_heading_is_skipped_explicitly_without_stalling(tmp_path):
    text = "# " + "long" * 1000 + "\nfirst\n## Small heading\nlast\n"
    store = memory(tmp_path, [event(1, {"type": "user_message", "text": text})], max_bytes=1024)
    packets = list(pages(store, source_ids=["u1"]))
    assert packets[0]["omitted_entries"] == 1
    assert packets[0]["partial"]
    assert packets[0]["entries"][0]["heading"] == "## Small heading"
    assert packets[-1]["next_cursor"] is None


def test_catalogue_cancellation_does_not_publish_a_partial_working_packet(tmp_path):
    path = tmp_path / "file.md"
    path.write_text("# Visible\nbody")
    store = memory(tmp_path, observed(path, path.read_text()))
    original = store.recall()
    stop = asyncio.Event()

    def cancel(path):
        stop.set()

    store.check_read = cancel
    for method in (
        lambda: store.recall(view="catalogue", cancel=stop),
        lambda: store.read_sources({"read"}, before_task=10, cancel=stop),
    ):
        stop.clear()
        with pytest.raises(GearFifthError, match="recall stopped"):
            method()
        assert store.last_packet == original


def test_default_evidence_contract_and_argument_validation_remain_explicit(tmp_path):
    store = memory(tmp_path, [event(1, {"type": "user_message", "text": "small fact"})])
    assert set(store.recall()) == {
        "scope",
        "session",
        "notice",
        "evidence",
        "partial",
        "missing",
        "stale",
        "next_offset",
    }
    for kwargs in (
        {"view": "semantic"},
        {"cursor": "1:0"},
        {"view": "catalogue", "offset": 1, "source_ids": ["u1"]},
    ):
        with pytest.raises(GearFifthError):
            store.recall(**kwargs)
