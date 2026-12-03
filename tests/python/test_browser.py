"""Browser routing uses real MCP pipes and policy; the fixture is not a browser."""

import asyncio
import copy
import json
import os
import sys
from contextlib import contextmanager

import pytest

from gearfifth.browser import browser_settings
from gearfifth.config import default_config, load_config
from gearfifth.protocol import GearFifthError
from gearfifth.providers.scripted import ScriptedProvider, text_reply, tool_reply
from gearfifth.runtime import RuntimeFactories, open_runtime
from gearfifth.server import JsonServer

SERVER = r"""
import base64, json, sys
from pathlib import Path
with open("starts", "a") as marker: marker.write("once\n")
for line in sys.stdin:
    request = json.loads(line)
    if "id" not in request: continue
    if request["method"] == "initialize":
        result = {"protocolVersion": "2025-11-25"}
    elif request["method"] == "tools/list":
        result = {"tools": [{"name": "browser_snapshot", "description": "Inspect current page", "inputSchema": {"type": "object", "properties": {}}}, {"name": "browser_take_screenshot", "description": "Save visual evidence", "inputSchema": {"type": "object", "properties": {}}}]}
    else:
        name = request["params"]["name"]
        with open("calls", "a") as marker: marker.write(name + "\n")
        output = Path("browser-artifacts")
        output.mkdir(exist_ok=True)
        if name == "browser_take_screenshot":
            # Tiny binary fixture only; no claim of native browser rendering.
            raw = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAIAAACQd1PeAAAADElEQVR4nGP4LyAIAAMyASHPmdhjAAAAAElFTkSuQmCC")
            (output / "page.png").write_bytes(raw)
            result = {"content": [{"type": "text", "text": "Saved browser-artifacts/page.png"}, {"type": "image", "mimeType": "image/png", "data": base64.b64encode(raw).decode()}]}
        elif name == "browser_wait_for":
            Path("waiting").write_text("ready")
            import time; time.sleep(30)
            result = {"content": []}
        else:
            (output / "snapshot.txt").write_text("Heading: Fixture page\nButton: Continue")
            result = {"content": [{"type": "text", "text": "Heading: Fixture page\nButton: Continue"}]}
    print(json.dumps({"jsonrpc": "2.0", "id": request["id"], "result": result}), flush=True)
"""


@pytest.fixture
def setup(tmp_path):
    home, work = tmp_path / "home", tmp_path / "work"
    home.mkdir()
    work.mkdir()
    script = tmp_path / "browser_fixture.py"
    script.write_text(SERVER)
    config = default_config()
    config.update(
        mode="build",
        model={"provider": "scripted", "model": "fixture"},
        mcp_servers={"pages": {"command": sys.executable, "args": [str(script)]}},
        browser={"server": "pages", "artifacts": "browser-artifacts"},
    )
    return home, work, config


async def opened(setup, replies=(), approve=True):
    home, work, config = setup
    provider = ScriptedProvider(replies)
    return await open_runtime(
        config,
        work,
        home=home,
        approver=lambda _: approve,
        factories=RuntimeFactories(provider=lambda *args, **kw: provider),
    )


async def test_browser_discovery_calls_and_evidence_share_one_mcp_process(setup):
    home, work, config = setup
    replies = [
        tool_reply("discover", "browser", {"operation": "list", "query": "snapshot"}),
        tool_reply("snapshot", "browser", {"operation": "call", "tool": "browser_snapshot"}),
        tool_reply(
            "screenshot", "browser", {"operation": "call", "tool": "browser_take_screenshot"}
        ),
        # A prior session's general MCP call uses the very same connection.
        tool_reply(
            "legacy", "mcp", {"server": "pages", "operation": "call", "tool": "browser_snapshot"}
        ),
        text_reply("Saved evidence"),
    ]
    runtime = await opened(setup, replies)
    try:
        assert not (work / "starts").exists()
        browser = runtime.tools.integrations["browser"]
        assert not browser.status()["connected"]
        names = {tool["name"] for tool in runtime.tools.definitions("build")}
        assert "browser" in names and "mcp" not in names
        assert "server" not in browser.spec()["input_schema"]["properties"]
        report = await runtime.send("Inspect the page and save evidence")
        assert report["stop"] == "completed"
        assert (work / "starts").read_text() == "once\n"
        assert (work / "calls").read_text().splitlines() == [
            "browser_snapshot",
            "browser_take_screenshot",
            "browser_snapshot",
        ]
        assert browser.connections is runtime.tools.integrations["mcp"].connections
        process = browser.connections["pages"].process
        before = runtime.provider.requests(), list(runtime.session.events)
        catalogue = (await runtime.inspect_async("artifacts"))["data"]
        assert {row["path"] for row in catalogue["files"]} == {
            "browser-artifacts/page.png",
            "browser-artifacts/snapshot.txt",
        }
        assert "not proof" in catalogue["notice"]
        artifact = await runtime.artifact("browser-artifacts/page.png")
        assert artifact["kind"] == "binary"
        finish = next(
            event
            for event in runtime.session.events
            if event["kind"]["type"] == "tool_finished"
            and event["kind"]["result"]["call_id"] == "screenshot"
        )
        record = await runtime.inspect_async("details", event_seq=finish["seq"])
        assert record["data"]["browser_png_digests"] == [{"block": 2, "sha256": artifact["sha256"]}]
        assert artifact["sha256"] not in finish["kind"]["result"]["output"]
        assert "Fixture page" in (await runtime.artifact("browser-artifacts/snapshot.txt"))["text"]
        assert before == (runtime.provider.requests(), runtime.session.events)
        screenshot = next(
            event["kind"]["result"]
            for event in runtime.session.events
            if event["kind"]["type"] == "tool_finished"
            and event["kind"]["result"]["call_id"] == "screenshot"
        )
        assert "binary MCP content omitted" in screenshot["output"]
        assert '"data"' not in screenshot["output"]
        assert browser.status()["connected"]
    finally:
        await runtime.close()
    assert process.returncode is not None
    assert not browser.connections


@pytest.mark.parametrize("mode,approval", [("plan", True), ("tdd", True), ("build", False)])
async def test_browser_never_starts_without_policy_and_approval(setup, mode, approval):
    home, work, config = setup
    config["mode"] = mode
    runtime = await opened(
        setup,
        [
            tool_reply("call", "browser", {"operation": "list"}),
            text_reply("Done"),
            text_reply("Done"),
        ],
        approval,
    )
    try:
        await runtime.send("Use browser")
        assert not (work / "starts").exists()
        assert not (work / "browser-artifacts").exists()
    finally:
        await runtime.close()


async def test_browser_cannot_select_another_destination_or_execute_stale_approval(setup):
    home, work, config = setup
    config["mcp_servers"]["other"] = config["mcp_servers"]["pages"]
    runtime = await opened(setup)
    try:
        mcp = runtime.tools.integrations["mcp"]
        assert mcp.available() and mcp.spec()["input_schema"]["properties"]["server"]["enum"] == [
            "other"
        ]
        context = runtime.agent._context(asyncio.Event())
        call = {"id": "one", "name": "browser", "arguments": {"operation": "list"}}
        with pytest.raises(GearFifthError, match="another"):
            await runtime.tools.prepare(
                {**call, "arguments": {"operation": "list", "server": "other"}}, context
            )
        prepared = await runtime.tools.prepare(call, context)
        stale = copy.deepcopy(prepared)
        stale["call"]["arguments"]["operation"] = "call"
        context["approved"] = True
        assert (await runtime.tools.execute(stale, context))["status"] == "failed"
        assert not (work / "starts").exists()
    finally:
        await runtime.close()


@pytest.mark.parametrize("denied,called", [("browser", "mcp"), ("mcp", "browser")])
async def test_browser_profile_cannot_route_around_a_denied_tool_name(setup, denied, called):
    home, work, config = setup
    config["denied_tools"] = [denied]
    arguments = {"operation": "list", **({"server": "pages"} if called == "mcp" else {})}
    runtime = await opened(setup, [tool_reply("attempt", called, arguments), text_reply("Denied")])
    try:
        await runtime.send("Try the other route")
        assert not (work / "starts").exists()
        assert not runtime.tools.integrations["mcp"].connections
    finally:
        await runtime.close()


async def test_browser_cancel_closes_process_and_does_not_retry(setup):
    home, work, config = setup
    runtime = await opened(
        setup, [tool_reply("wait", "browser", {"operation": "call", "tool": "browser_wait_for"})]
    )
    cancel = asyncio.Event()
    task = asyncio.create_task(runtime.send("Wait", cancel=cancel))
    try:
        async with asyncio.timeout(3):
            while not (work / "waiting").exists():
                await asyncio.sleep(0.005)
        connection = runtime.tools.integrations["browser"].connections["pages"]
        process = connection.process
        cancel.set()
        assert (await asyncio.wait_for(task, 3))["stop"] == "cancelled"
        assert process.returncode is not None
        assert (work / "calls").read_text() == "browser_wait_for\n"
        assert not runtime.tools.integrations["mcp"].connections
    finally:
        await runtime.close()


@pytest.mark.parametrize(
    "value",
    [
        {"artifacts": "../secret"},
        {"artifacts": "/tmp"},
        {"artifacts": ".gearfifth"},
        {"artifacts": ".config/gh"},
        {"server": []},
        {"unknown": True},
    ],
)
def test_invalid_browser_settings_fail(value):
    with pytest.raises(GearFifthError):
        browser_settings(value)


async def test_browser_settings_are_user_only_and_status_never_connects(setup):
    home, work, config = setup
    (work / ".gearfifth").mkdir()
    (work / ".gearfifth/config.toml").write_text('[browser]\nserver="pages"')
    with pytest.raises(GearFifthError, match="Project config cannot"):
        load_config(work, trust_project=True, home=home)
    runtime = await opened(setup)
    server = JsonServer(lambda _: asyncio.sleep(0))
    server.runtime, server.opened = runtime, True
    try:
        status = await server.dispatch("command", {"text": "/status"})
        assert "browser: pages · connects when first used" in status["text"]
        assert not (work / "starts").exists() and not runtime.provider.requests()
    finally:
        await server.close()


async def test_browser_artifacts_reject_links_and_bound_even_failed_directory_entries(
    setup, monkeypatch
):
    home, work, config = setup
    folder = work / "browser-artifacts"
    folder.mkdir()
    secret = work.parent / "secret.txt"
    secret.write_text("PRIVATE")
    for i in range(250):
        (folder / str(i)).symlink_to(secret)
    real_scandir, visited = os.scandir, []

    @contextmanager
    def counted(path):
        with real_scandir(path) as entries:

            def counted_entries():
                for entry in entries:
                    visited.append(entry.name)
                    yield entry

            yield counted_entries()

    runtime = await opened(setup)
    try:
        with monkeypatch.context() as patch:
            patch.setattr("gearfifth.inspection.os.scandir", counted)
            result = (await runtime.inspect_async("artifacts"))["data"]
        assert len(visited) == 200 and result["truncated"]
        assert not result["files"] and "PRIVATE" not in json.dumps(result)
        with pytest.raises(GearFifthError):
            await runtime.artifact("browser-artifacts/1")
    finally:
        await runtime.close()
