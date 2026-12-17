"""Saved parent/helper evidence is inspectable without replay, reads or model calls."""

import asyncio
import copy
import json
from types import SimpleNamespace

import pytest
from test_runtime_server import factories
from test_runtime_server import setup as runtime_setup

from gearfifth.details import PAGE_BYTES, details_text, inspect_details
from gearfifth.protocol import GearFifthError
from gearfifth.providers.scripted import text_reply, tool_reply
from gearfifth.runtime import open_runtime
from gearfifth.server import JsonServer

setup = runtime_setup


async def test_live_tool_evidence_uses_the_saved_redaction_before_split_points(monkeypatch):
    from gearfifth.details import ACTION_CHARACTERS
    from gearfifth.providers import common

    secret = "fixture-hidden-value-for-records"
    monkeypatch.setattr(common, "_hidden", (secret,))
    sequence = [
        {
            "seq": 1,
            "kind": {
                "type": "tool_started",
                "call_id": "read-1",
                "summary": "a" * (ACTION_CHARACTERS - 4) + secret,
            },
        },
        {
            "seq": 2,
            "kind": {
                "type": "tool_finished",
                "result": {
                    "call_id": "read-1",
                    "status": "success",
                    "output": "b" * (PAGE_BYTES - 4) + secret + " tail",
                },
            },
        },
    ]
    original = copy.deepcopy(sequence)
    sent = []

    async def receive(packet):
        sent.append(packet["event"])

    server = JsonServer(receive)
    for event in sequence:
        await server._event(event)
    assert sent == common.redact_records(sequence)
    live = SimpleNamespace(id="saved", events=sequence)
    disk = SimpleNamespace(id="saved", events=sent)
    assert inspect_details(live) == inspect_details(disk)
    first = inspect_details(live, event_seq=2)
    assert first == inspect_details(disk, event_seq=2)
    following = inspect_details(live, event_seq=2, offset=first["next_offset"])
    assert first["text"] + following["text"] == "b" * (PAGE_BYTES - 4) + "<redacted> tail"
    assert first["record"]["bytes"] == len((first["text"] + following["text"]).encode())
    assert sequence == original


async def helper_runtime(setup):
    home, work, config = setup
    config["helper_requests"] = 4
    (work / "evidence.txt").write_text("".join(f"{i:04} αβγ evidence\n" for i in range(1300)))
    return await open_runtime(
        config,
        work,
        home=home,
        factories=factories(
            [
                tool_reply("helper", "task", {"prompt": "Read twice"}),
                tool_reply("first", "read", {"path": "evidence.txt", "max_lines": 1300}),
                tool_reply("second", "read", {"path": "evidence.txt", "max_lines": 1300}),
                text_reply("Helper found evidence"),
                text_reply("Done"),
            ]
        ),
        approver=lambda _: True,
    )


async def test_details_page_real_helper_evidence_without_context_or_authority_changes(setup):
    runtime = await helper_runtime(setup)
    try:
        await runtime.send("Delegate the reading")
        events = copy.deepcopy(runtime.session.events)
        messages = copy.deepcopy(runtime.agent.conversation.messages)
        calls = len(runtime.provider.requests())
        before_reads = dict(runtime.tools.reads)
        catalogue = (await runtime.inspect_async("details"))["data"]
        assert [row["call_id"] for row in catalogue["records"]] == ["helper", "second", "first"]
        child = catalogue["records"][1]
        assert child["parent_call_id"] == "helper" and child["helper_requests"] == 3
        assert child["refers_to"] == "first" and child["model_bytes"] < child["bytes"]
        assert catalogue["next_before"] is None
        # Inspection reads recorded text, even when current source is gone or denied.
        (runtime.workspace / "evidence.txt").unlink()
        runtime.agent.policy.set_denied_tools({"read"})
        pieces, offset = [], 0
        while True:
            page = (
                await runtime.inspect_async("details", event_seq=child["event_seq"], offset=offset)
            )["data"]
            assert len(page["text"].encode()) <= PAGE_BYTES
            assert page["session_id"] == runtime.session.id
            pieces.append(page["text"])
            if page["next_offset"] is None:
                break
            assert page["next_offset"] > offset
            offset = page["next_offset"]
        saved = next(
            e["kind"]["result"]["output"] for e in events if e["seq"] == child["event_seq"]
        )
        assert "".join(pieces) == saved and len(pieces) > 1
        assert runtime.session.events == events
        assert runtime.agent.conversation.messages == messages
        assert runtime.tools.reads == before_reads == {}
        assert len(runtime.provider.requests()) == calls
    finally:
        await runtime.close()


async def test_details_survive_resume_and_do_not_restore_child_read_authority(setup):
    runtime = await helper_runtime(setup)
    await runtime.send("Delegate")
    before = runtime.inspect("details")
    identifier = runtime.session.id
    await runtime.close()
    home, work, config = setup
    restored = await open_runtime(
        config, work, home=home, session_id=identifier, action="resume", factories=factories([])
    )
    try:
        assert restored.inspect("details") == before
        assert not restored.tools.reads and not restored.provider.requests()
    finally:
        await restored.close()


async def test_server_details_remain_local_and_available_while_busy(setup):
    runtime = await helper_runtime(setup)
    notifications = []

    async def emit(item):
        notifications.append(item)

    server = JsonServer(emit)
    server.runtime = runtime
    try:
        await runtime.send("Delegate")
        original = len(runtime.provider.requests())
        blocked = asyncio.create_task(asyncio.Event().wait())
        server.operation = blocked
        try:
            result = await server.dispatch("inspect", {"view": "details"})
            event = result["data"]["records"][1]["event_seq"]
            page = await server.dispatch("inspect", {"view": "details", "event_seq": event})
            assert "evidence" in page["data"]["text"]
            assert server.operation is blocked and not notifications
        finally:
            blocked.cancel()
            await asyncio.gather(blocked, return_exceptions=True)
            server.operation = None
        catalogue = await server.dispatch("command", {"text": f"/details before {event + 99}"})
        assert "subagent helper" in catalogue["text"] and "/details N " in catalogue["text"]
        output = await server.dispatch("command", {"text": f"/details {event}"})
        assert "Recorded output" in output["text"] and "Next page:" in output["text"]
        assert len(runtime.provider.requests()) == original
    finally:
        await runtime.close()


def saved_session(count=23, text="é😀 x\n", truncated=False):
    return SimpleNamespace(
        id="saved",
        events=[
            {
                "seq": index + 1,
                "kind": {
                    "type": "helper_tool_finished",
                    "parent_call_id": "h",
                    "call": {"id": f"c{index}", "name": "read"},
                    "result": {
                        "call_id": f"c{index}",
                        "status": "success",
                        "output": text,
                        "truncated": truncated,
                    },
                },
            }
            for index in range(count)
        ],
    )


def test_catalogue_paging_is_stable_when_new_records_arrive_and_pages_keep_capture_limits():
    session = saved_session(truncated=True)
    first = inspect_details(session)
    assert len(first["records"]) == 20 and first["next_before"] == 4
    session.events.append({**session.events[-1], "seq": 24})
    second = inspect_details(session, before_seq=first["next_before"])
    assert [row["event_seq"] for row in second["records"]] == [3, 2, 1]
    assert second["next_before"] is None
    page = inspect_details(session, event_seq=1)
    assert page["record"]["capture_truncated"] and page["next_offset"] is None
    assert page["text"] == "é😀 x\n"


@pytest.mark.parametrize(
    "options",
    [
        {"event_seq": True},
        {"event_seq": 0},
        {"event_seq": 24},
        {"event_seq": 1, "offset": 1},
        {"event_seq": 1, "offset": 999},
        {"event_seq": 1, "before_seq": 3},
        {"offset": 1},
        {"before_seq": 0},
        {"before_seq": False},
    ],
)
def test_details_reject_invalid_or_ambiguous_cursors(options):
    with pytest.raises(GearFifthError):
        inspect_details(saved_session(), **options)


async def test_details_options_cannot_change_other_inspection_views(setup):
    runtime = await helper_runtime(setup)
    try:
        with pytest.raises(GearFifthError, match="Only Details"):
            await runtime.inspect_async("plan", event_seq=1)
        with pytest.raises(GearFifthError, match="Only Details"):
            runtime.inspect("plan", offset=0)
        value = runtime.inspect("details")
        assert value["data"]["records"] == []
        assert len(json.dumps(value).encode()) < 262144
        assert not runtime.provider.requests()
    finally:
        await runtime.close()


@pytest.mark.parametrize("value", ["😀" * 10_000, "\x00" * 10_000])
def test_details_catalogue_bounds_large_profile_metadata_including_json_escaping(value):
    session = saved_session(20)
    session.events.append(
        {
            "seq": 21,
            "kind": {
                "type": "helper_finished",
                "call_id": "h",
                "requests": 3,
                "profile": dict.fromkeys(("name", "scope", "path", "sha256"), value),
            },
        }
    )
    result = inspect_details(session)
    assert len(result["records"]) == 20
    assert len(json.dumps(result, ensure_ascii=False).encode()) < 256 * 1024
    assert all(row["profile"]["path"].endswith("…") for row in result["records"])


def test_details_pages_reconstruct_unicode_across_encoding_chunk_boundaries():
    text = "a" * (PAGE_BYTES - 1) + "😀é\n" * 20_000
    session = saved_session(1, text=text)
    offset, parts = 0, []
    while True:
        result = inspect_details(session, event_seq=1, offset=offset)
        parts.append(result["text"])
        assert len(result["text"].encode()) <= PAGE_BYTES
        if result["next_offset"] is None:
            break
        offset = result["next_offset"]
    assert "".join(parts) == text


def test_details_ignores_malformed_legacy_metadata_without_stringifying_nested_objects():
    session = saved_session(1)
    session.events.extend(
        [
            {
                "seq": 2,
                "kind": {"type": "helper_finished", "call_id": [], "requests": 0, "steps": []},
            },
            {"seq": 3, "kind": {"type": "tool_call_requested", "call": {"id": [], "name": "read"}}},
            {
                "seq": 4,
                "kind": {
                    "type": "helper_finished",
                    "call_id": "h",
                    "requests": 1,
                    "steps": [],
                    "profile": {"name": ["DO_NOT_STRINGIFY"], "path": {"huge": "DO_NOT_STRINGIFY"}},
                },
            },
        ]
    )
    result = inspect_details(session)
    assert len(result["records"]) == 1
    assert result["records"][0]["profile"]["name"] == ""
    assert "DO_NOT_STRINGIFY" not in json.dumps(result)


def test_an_edit_record_shows_its_recorded_diff_on_the_first_page():
    diff = "Edit value.txt\n--- value.txt\n+++ value.txt\n@@ -1 +1 @@\n-broken\n+fixed\n"
    session = SimpleNamespace(
        id="saved",
        events=[
            {
                "seq": 1,
                "kind": {
                    "type": "tool_started",
                    "call_id": "e1",
                    "tool": "edit",
                    "fingerprint": "f",
                    "effects": ["write"],
                    "summary": diff,
                },
            },
            {
                "seq": 2,
                "kind": {
                    "type": "tool_finished",
                    "result": {"call_id": "e1", "status": "success", "output": "Updated value.txt"},
                },
            },
        ],
    )
    page = inspect_details(session, event_seq=2)
    assert page["action"] == diff
    shown = details_text(page)
    assert shown.index("Action\n" + diff) < shown.index("Recorded output")
    assert "action" not in inspect_details(session, event_seq=2, offset=5)


async def test_details_alone_shows_what_the_last_task_did_and_its_steps_by_number(setup):
    """/details is the one command for what happened: the last task's results, checks
    and changed files (what /report showed), then its steps, short, by number."""
    runtime = await helper_runtime(setup)
    server = JsonServer(lambda _: asyncio.sleep(0))
    server.runtime, server.opened = runtime, True
    try:
        await runtime.send("Delegate the reading")
        calls = len(runtime.provider.requests())
        shown = (await server.dispatch("command", {"text": "/details"}))["text"].splitlines()
        assert shown[:2] == ["Task completed.", "Changed files: none"]
        assert "Commands run: none. No checks were run." in shown
        heading = shown.index("Steps · /details N shows one in full")
        steps = shown[heading + 1 :]
        records = (await runtime.inspect_async("details"))["data"]["records"]
        numbers = sorted(row["event_seq"] for row in records)
        assert [int(line.split()[0]) for line in steps] == numbers
        assert all(line.startswith("  ") for line in steps)
        assert sum("subagent read" in line for line in steps) == 2
        assert len(runtime.provider.requests()) == calls  # no model request
    finally:
        await runtime.close()


def test_a_step_in_full_shows_what_it_ran_its_output_and_the_sandbox_note():
    note = "Sandbox: writing outside the workspace was refused.\nAllow it with /ask."
    session = SimpleNamespace(
        id="saved",
        events=[
            {
                "seq": 1,
                "kind": {
                    "type": "tool_started",
                    "call_id": "s1",
                    "tool": "shell",
                    "fingerprint": "f",
                    "effects": ["execute"],
                    "summary": "Run: touch ~/x",
                },
            },
            {
                "seq": 2,
                "kind": {
                    "type": "tool_finished",
                    "result": {
                        "call_id": "s1",
                        "status": "error",
                        "output": "touch: Operation not permitted\nexit 1",
                        "sandbox_note": note,
                    },
                },
            },
        ],
    )
    page = inspect_details(session, event_seq=2)
    assert page["sandbox_note"] == note
    shown = details_text(page)
    assert shown.index("Action\nRun: touch ~/x") < shown.index("Recorded output")
    assert shown.endswith("Sandbox\n" + note)


async def test_saved_workflow_receipt_names_its_parent_and_step_through_the_command(setup):
    home, work, config = setup
    config["workflows"] = {"enabled": True}
    (work / "evidence.txt").write_text("original workflow output")
    steps = [{"id": "inspect", "tool": "read", "arguments": {"path": "evidence.txt"}}]
    runtime = await open_runtime(
        config,
        work,
        home=home,
        factories=factories(
            [
                tool_reply("outer", "workflow", {"steps": steps, "output": {"done": True}}),
                text_reply("Done"),
            ]
        ),
        approver=lambda _: True,
    )
    try:
        await runtime.send("Inspect through the workflow")
        (work / "evidence.txt").unlink()
        server = JsonServer(lambda _: None)
        server.runtime = runtime
        records = (await server.dispatch("inspect", {"view": "details"}))["data"]["records"]
        assert len(records) == 2
        outer, child = records
        assert outer["call_id"] == "outer" and "workflow" not in outer
        assert child["workflow"] == {"call_id": "outer", "step": "inspect"}
        shown = await server.dispatch("command", {"text": f"/details {child['event_seq']}"})
        assert "workflow outer · step inspect" in shown["text"]
        assert "original workflow output" in shown["text"]
    finally:
        await runtime.close()


def test_saved_origins_use_the_receipt_occurrence_and_task_boundary():
    def request(name, **fields):
        return {"type": "tool_call_requested", "call": {"id": "c", "name": name}, **fields}

    def result():
        return {
            "type": "tool_finished",
            "result": {"call_id": "c", "status": "success", "output": ""},
        }

    def child():
        return {
            "type": "helper_tool_finished",
            "parent_call_id": "h",
            "call": {"id": "r", "name": "read"},
            "result": {"call_id": "r", "status": "success", "output": ""},
        }

    def returned(name):
        return {"type": "helper_finished", "call_id": "h", "requests": 1, "profile": {"name": name}}

    journal = [
        request("write", workflow={"call_id": "rejected", "step": "old"}),
        {"type": "tool_call_rejected", "call_id": "c"},
        request("read", workflow={"call_id": "owner", "step": "current"}),
        result(),
        child(),
        returned("first"),
        {"type": "user_message"},
        child(),
        returned("second"),
        {"type": "tool_started", "call_id": "c", "tool": "list", "summary": "list"},
        result(),
        request("read", workflow={"call_id": "one", "step": "x"}),
        request("read", workflow={"call_id": "two", "step": "y"}),
        result(),
        request("shell", workflow={"kind": "tdd", "call_id": "cycle", "step": "tdd"}),
        result(),
    ]
    session = SimpleNamespace(
        id="saved", events=[{"seq": i, "kind": k} for i, k in enumerate(journal, 1)]
    )
    records = list(reversed(inspect_details(session)["records"]))
    assert len(records) == 6
    assert records[0]["workflow"] == {"call_id": "owner", "step": "current"}
    assert [row["profile"]["name"] for row in records[1:3]] == ["first", "second"]
    assert records[3]["origin_unknown"] and records[3]["tool"] == "list"
    assert records[4]["origin_unknown"] and "workflow" not in records[4]
    assert records[5]["workflow"] == {"kind": "tdd", "call_id": "cycle", "step": "tdd"}


def test_failed_step_excerpt_uses_redacted_tail_without_exposing_the_full_log(monkeypatch):
    from gearfifth.providers import common

    secret = "fixture-hidden-value-for-excerpt"
    monkeypatch.setattr(common, "_hidden", (secret,))
    raw = (
        "earlier output\n" * 1800
        + "stderr:\n\x1b[31mAssertionError\x1b[0m\n"
        + f"expected 42, got 41 {secret}\n\n  tests/test_total.py:38\nexit 1\n"
        + "[saved output id=123; capture incomplete]"
    )
    session = saved_session(count=1, text=raw, truncated=True)
    event = session.events[0]["kind"]
    event["call"]["name"] = "shell"
    event["result"].update(status="failed", exit_code=1)
    page = inspect_details(session, event_seq=1)
    assert page["failure_excerpt"] == (
        "AssertionError\nexpected 42, got 41 <redacted>\n  tests/test_total.py:38"
    )
    assert secret not in str(page)
    assert "failure_excerpt" not in str(inspect_details(session))
    assert "failure_excerpt" not in inspect_details(
        session, event_seq=1, offset=page["next_offset"]
    )
    assert event["result"]["output"] == raw


def test_excerpt_is_bounded_and_uses_only_saved_failed_output():
    session = saved_session(count=1, text="ok")
    result = session.events[0]["kind"]["result"]
    assert "failure_excerpt" not in inspect_details(session, event_seq=1)
    result.update(exit_code=1, output="a" * 10000 + "\x00")
    text = inspect_details(session, event_seq=1)["failure_excerpt"]
    assert len(text) == 120 and text.endswith("…")
    result.update(status="failed", error={"code": "cancelled"})
    assert "failure_excerpt" not in inspect_details(session, event_seq=1)
    result.update(output="", error={"code": "io", "message": "private error"})
    assert "failure_excerpt" not in inspect_details(session, event_seq=1)


def test_pytest_banner_stays_in_saved_output_without_displacing_the_assertion():
    output = (
        "test_total.py:2: in test_total\n    assert 41 == 42\nE   assert 41 == 42\n"
        "================== short test summary info ==================\n"
        "FAILED test_total.py::test_total - assert 41 == 42\n1 failed in 0.01s\nexit 1"
    )
    session = saved_session(count=1, text=output)
    session.events[0]["kind"]["call"]["name"] = "shell"
    session.events[0]["kind"]["result"].update(status="failed", exit_code=1)
    page = inspect_details(session, event_seq=1)
    assert page["text"] == output
    assert page["failure_excerpt"].splitlines() == [
        "E   assert 41 == 42",
        "FAILED test_total.py::test_total - assert 41 == 42",
        "1 failed in 0.01s",
    ]
    session.events[0]["kind"]["result"]["test_counts"] = {"passed": 0, "failed": 1, "skipped": 0}
    page = inspect_details(session, event_seq=1)
    assert page["text"] == output
    assert "1 failed in 0.01s" not in page["failure_excerpt"]
    assert "E   assert 41 == 42" in page["failure_excerpt"]
