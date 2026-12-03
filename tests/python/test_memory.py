import hashlib
import json
import os
import random
import time
from types import SimpleNamespace

import pytest

from gearfifth.memory import MemoryStore
from gearfifth.protocol import GearFifthError
from gearfifth.tools.memory import MemoryTool


def test_memory_paging_matches_exact_prefix_oracle_at_byte_boundaries():
    """A brute-force oracle covers JSON escaping, UTF-8 offsets and final metadata."""
    rng = random.Random(9182)
    corpus = ["", "a", 'quote" slash\\ newline\n λ🙂', "x" * 128]
    corpus += ["".join(rng.choices('ab λ🙂\n"\\\u2028', k=80)) for _ in range(12)]

    def encode(page):
        return json.dumps(page, ensure_ascii=False, separators=(",", ":"))

    for text in corpus:
        raw = text.encode()
        entry = {
            "id": 1,
            "revision": 3,
            "source": "user:test",
            "sha256": hashlib.sha256(raw).hexdigest(),
            "text": text,
        }
        tool = object.__new__(MemoryTool)
        tool.store = SimpleNamespace(get=lambda identifier: entry)
        offsets = {0, len(raw), len(raw) + 1, min(1, len(raw)), min(10, len(raw))}
        for offset in offsets:
            try:
                suffix = raw[offset:].decode()
            except UnicodeDecodeError:
                with pytest.raises(GearFifthError, match="UTF-8 boundary"):
                    tool.recall({"id": 1, "offset": offset}, 4096)
                continue
            if offset > len(raw):
                with pytest.raises(GearFifthError, match="Invalid memory offset"):
                    tool.recall({"id": 1, "offset": offset}, 4096)
                continue
            candidates = []
            for count in range(len(suffix), -1, -1):
                value = suffix[:count]
                end = offset + len(value.encode())
                if not value and offset != len(raw):
                    continue
                page = {key: entry[key] for key in ("id", "revision", "source", "sha256")}
                page.update(
                    offset=offset,
                    next_offset=end if end < len(raw) else None,
                    text=value,
                    kind="user_saved_memory",
                )
                candidates.append((encode(page), end < len(raw)))
            full_size = len(candidates[0][0].encode())
            for budget in {0, 150, 200, 255, 512, full_size - 1, full_size, full_size + 1}:
                expected = next(
                    (page for page in candidates if len(page[0].encode()) <= budget), None
                )
                if expected is None:
                    with pytest.raises(GearFifthError, match="budget is too small"):
                        tool.recall({"id": 1, "offset": offset}, budget)
                else:
                    assert tool.recall({"id": 1, "offset": offset}, budget) == expected


def test_explicit_memory_exact_text_dedup_scoping_and_revisions(tmp_path):
    first = tmp_path / "one"
    first.mkdir()
    second = tmp_path / "two"
    second.mkdir()
    store, other = MemoryStore(tmp_path, first), MemoryStore(tmp_path, second)
    assert not store.exists()
    note = "Deploy Tuesday, not Monday. λ🙂\nKeep exceptions."
    initial = store.remember(note, "user:test")
    assert store.get(initial["id"])["text"] == note
    assert store.remember(note)["id"] == initial["id"]
    assert not other.entries()
    replacement = store.replace(initial["id"], initial["revision"], "Deploy Wednesday")
    with pytest.raises(GearFifthError):
        store.replace(initial["id"], initial["revision"], "stale")
    with pytest.raises(GearFifthError):
        store.forget(initial["id"], initial["revision"])
    assert store.search("Wednesday")[0]["id"] == initial["id"]
    store.forget(replacement["id"], replacement["revision"])
    assert store.remember("Next")["id"] > initial["id"]


def test_memory_integrity_bounds_and_private_files(tmp_path):
    store = MemoryStore(tmp_path, tmp_path)
    with pytest.raises(GearFifthError):
        store.remember("🙂" * 3000)
    store.remember("remember this")
    path = store.root / "memory.json"
    assert path.stat().st_mode & 0o077 == 0
    data = json.loads(path.read_text())
    data["entries"][0]["text"] = "forged"
    path.write_text(json.dumps(data))
    with pytest.raises(GearFifthError):
        store.entries()


def test_memory_symlink_and_hardlink_refused(tmp_path):
    store = MemoryStore(tmp_path, tmp_path)
    store.remember("data")
    path = store.root / "memory.json"
    outside = tmp_path / "outside"
    os.link(path, outside)
    with pytest.raises(GearFifthError):
        store.entries()
    outside.unlink()
    path.rename(outside)
    path.symlink_to(outside)
    with pytest.raises((GearFifthError, OSError)):
        store.entries()


def test_memory_search_returns_exact_originals_with_rare_term_ranking(tmp_path):
    store = MemoryStore(tmp_path, tmp_path)
    first = store.remember("Project builds every Tuesday")
    store.remember("Project builds every Monday")
    found = store.search("Tuesday project")
    assert found[0]["id"] == first["id"]
    assert len(store.page(max_bytes=70).encode()) <= 70


def test_memory_tool_pages_exact_utf8_and_hides_unrelated_entries(tmp_path):
    import asyncio

    from gearfifth.tools import ToolRegistry

    registry = ToolRegistry(tmp_path, {"home": str(tmp_path)})
    assert "memory" not in {spec["name"] for spec in registry.definitions("plan")}
    store = MemoryStore(tmp_path, tmp_path)
    entry = store.remember("🙂quoted\\word\n" * 100)
    store.remember("unrelated private note")

    async def scenario():
        text, offset = "", 0
        while True:
            result = await registry.execute(
                {"id": "m", "name": "memory", "arguments": {"id": entry["id"], "offset": offset}},
                {"mode": "plan", "limits": {"tool_output_max_bytes": 512}},
            )
            assert result["status"] == "success", result
            assert len(result["output"].encode()) <= 512
            packet = json.loads(result["output"])
            assert "unrelated" not in result["output"]
            text += packet["text"]
            offset = packet["next_offset"]
            if offset is None:
                break
        assert text == entry["text"]

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "change",
    [
        lambda data: data.update(entries="wrong"),
        lambda data: data.update(next_id=True),
        lambda data: data["entries"][0].update(revision=False),
    ],
)
def test_malformed_memory_records_never_overwrite_database(tmp_path, change):
    store = MemoryStore(tmp_path, tmp_path)
    store.remember("preserve")
    path = store.root / "memory.json"
    value = json.loads(path.read_text())
    change(value)
    path.write_text(json.dumps(value))
    before = path.read_bytes()
    with pytest.raises(GearFifthError):
        store.remember("must not overwrite")
    assert path.read_bytes() == before


def _sessions(tmp_path):
    workspace = tmp_path / "project"
    workspace.mkdir(exist_ok=True)
    return MemoryStore(tmp_path, workspace), MemoryStore(tmp_path, workspace)


@pytest.mark.parametrize("action", ["set", "forget"])
def test_a_terminal_change_never_replaces_a_newer_correction_made_elsewhere(tmp_path, action):
    """B7-4: /memory set and forget look the note up just before changing it."""
    mine, other = _sessions(tmp_path)
    note = mine.remember("Release freeze starts Monday.")
    mine.get(note["id"])  # /memory show 1
    other.replace(note["id"], 1, "Release freeze moved to Wednesday.")  # another session
    entry = mine.get(note["id"])  # the command's own lookup
    with pytest.raises(GearFifthError, match="changed since it was last shown here"):
        if action == "set":
            mine.replace(entry["id"], entry["revision"], "Release freeze starts Monday; tell QA.")
        else:
            mine.forget(entry["id"], entry["revision"])
    assert other.get(note["id"])["text"] == "Release freeze moved to Wednesday."
    # Once shown again, the change goes through.
    mine.get(note["id"])
    entry = mine.get(note["id"])
    if action == "set":
        assert mine.replace(entry["id"], entry["revision"], "Both noted.")["revision"] == 3
    else:
        mine.forget(entry["id"], entry["revision"])
        assert mine.entries() == []


def test_a_note_changed_elsewhere_while_open_is_not_changed_unseen(tmp_path):
    first, _ = _sessions(tmp_path)
    note = first.remember("Old text")
    mine = MemoryStore(tmp_path, tmp_path / "project")  # this session opens
    time.sleep(0.005)  # timestamps are whole milliseconds
    first.replace(note["id"], 1, "Newer text")  # changed elsewhere, never shown here
    entry = mine.get(note["id"])
    with pytest.raises(GearFifthError, match="changed by another session while this one"):
        mine.replace(entry["id"], entry["revision"], "Mine")
    assert first.get(note["id"])["text"] == "Newer text"


def test_notes_saved_before_the_session_and_explicit_revisions_still_work(tmp_path):
    first, _ = _sessions(tmp_path)
    note = first.remember("Saved earlier")
    time.sleep(0.005)
    mine = MemoryStore(tmp_path, tmp_path / "project")
    entry = mine.get(note["id"])
    assert mine.replace(entry["id"], entry["revision"], "Changed here")["revision"] == 2
    # A caller that passes the revision it showed, as the JSONL route does.
    assert (
        MemoryStore(tmp_path, tmp_path / "project").replace(note["id"], 2, "Again")["revision"] == 3
    )


@pytest.mark.parametrize("damage", ["edited", "json", "large", "link"])
def test_damaged_notes_name_the_file_and_what_to_do(tmp_path, damage):
    """B7-14: the message names memory.json and says how to recover."""
    store = MemoryStore(tmp_path, tmp_path)
    store.remember("The deploy region is Mumbai.")
    path = store.root / "memory.json"
    data = json.loads(path.read_text())
    if damage == "edited":
        data["entries"][0]["text"] = "The deploy region is Chennai."
        path.write_text(json.dumps(data))
        reason = "integrity check failed"
    elif damage == "json":
        path.write_text(path.read_text()[:-5])
        reason = "cannot be read: it is not valid JSON"
    elif damage == "large":
        path.write_text(json.dumps(data) + " " * (5 << 20))
        reason = "cannot be read: it is larger than 4 MiB"
    else:
        outside = tmp_path / "outside.json"
        path.rename(outside)
        path.symlink_to(outside)
        reason = "cannot be read: "
    with pytest.raises(GearFifthError) as caught:
        store.entries()
    message = caught.value.message
    assert message.startswith(f"Project notes in {path}") and reason in message, message
    assert "Move the file aside" in message and "Errno" not in message


def test_deeply_nested_notes_are_one_plain_error(tmp_path):
    store = MemoryStore(tmp_path, tmp_path)
    store.remember("keep")
    path = store.root / "memory.json"
    path.write_text("[" * 200000 + "]" * 200000)
    with pytest.raises(GearFifthError) as caught:
        store.entries()
    assert caught.value.message.startswith(f"Project notes in {path} cannot be read: ")
    assert "Move the file aside" in caught.value.message


def test_a_refusal_shows_the_newer_text_so_a_repeat_is_informed(tmp_path):
    """V7-2: the refused command saw the newer text; repeating it is a choice made knowing it."""
    mine, other = _sessions(tmp_path)
    note = mine.remember("Old")
    mine.get(note["id"])
    other.replace(note["id"], 1, "Newer from elsewhere")
    entry = mine.get(note["id"])
    with pytest.raises(GearFifthError) as caught:
        mine.replace(entry["id"], entry["revision"], "Mine")
    assert 'It now reads: "Newer from elsewhere"' in caught.value.message
    assert "nothing was changed" in caught.value.message
    assert other.get(note["id"])["text"] == "Newer from elsewhere"


@pytest.mark.parametrize("action", ["set", "forget"])
def test_specialist_notes_never_replace_a_newer_correction_unseen(tmp_path, action):
    """V7-17: /agents memory NAME uses one store per specialist for the session."""
    from gearfifth.agent_profiles import ProfileCatalogue

    home, workspace = tmp_path / "home", tmp_path / "project"
    (home / ".gearfifth/agents").mkdir(parents=True)
    workspace.mkdir()
    (home / ".gearfifth/agents/auditor.toml").write_text(
        'description = "Audits documents"\ninstructions = "Check them."\nmemory = true\n'
    )
    mine, theirs = ProfileCatalogue(workspace, home), ProfileCatalogue(workspace, home)
    assert mine.memory("auditor") is mine.memory("auditor")
    note = mine.memory("auditor").remember("Check totals first.")
    mine.memory("auditor").get(note["id"])  # /agents memory auditor show 1
    theirs.memory("auditor").replace(note["id"], 1, "Check totals and dates.")
    entry = mine.memory("auditor").get(note["id"])  # the command's own lookup
    with pytest.raises(GearFifthError, match="changed since it was last shown here"):
        if action == "set":
            mine.memory("auditor").replace(entry["id"], entry["revision"], "Mine")
        else:
            mine.memory("auditor").forget(entry["id"], entry["revision"])
    assert theirs.memory("auditor").get(note["id"])["text"] == "Check totals and dates."
