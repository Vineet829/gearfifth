"""Exercise desktop timeline requests on real journals, runtimes and private workspaces."""

import asyncio
import json
import os
import sys
from collections import deque
from pathlib import Path

import pytest
from test_runtime_server import Writer

from gearfifth.protocol import GearFifthError
from gearfifth.providers import common
from gearfifth.providers.scripted import ScriptedProvider, tool_reply
from gearfifth.runtime import RuntimeFactories, open_runtime
from gearfifth.runtime_settings import session_open_elsewhere
from gearfifth.server import MAX_REQUEST, JsonServer, encode_packet, serve


class Harness:
    def __init__(self, home):
        self.packets = []
        self.providers = deque()
        self.server = JsonServer(self.emit, home=home, factory=self.open)

    async def emit(self, packet):
        self.packets.append(json.loads(encode_packet(packet)))

    async def open(self, **options):
        provider = self.providers.popleft() if self.providers else ScriptedProvider([])
        return await open_runtime(
            **options, factories=RuntimeFactories(provider=lambda *args, **kw: provider)
        )

    async def timeline(self, action, **params):
        result = await self.server.dispatch("timelines", {"action": action, **params})
        return json.loads(encode_packet(result))

    async def until(self, action, predicate, **params):
        async with asyncio.timeout(10):
            while True:
                result = await self.timeline(action, **params)
                if predicate(result):
                    return result
                await asyncio.sleep(0.01)


@pytest.fixture
async def app(tmp_path, monkeypatch):
    home, project = tmp_path / "home", tmp_path / "project"
    home.mkdir()
    project.mkdir()
    monkeypatch.setenv("HOME", str(home))
    (project / "value.txt").write_text("original\n")
    harness = Harness(home)
    try:
        yield harness, project
    finally:
        await harness.server.close()


async def start(harness, project, *, approval="auto"):
    status = await harness.server.dispatch(
        "open",
        {"workspace": str(project), "model": "fixture", "mode": "build", "approval": approval},
    )
    return status["session_id"]


def write(identifier, path, value):
    return tool_reply(identifier, "write", {"path": path, "content": value})


def by_id(graph, branch):
    return next(row for row in graph["heads"] if row["session"] == branch)


async def test_desktop_snapshots_step_links_and_foreground_activation(app):
    harness, project = app
    harness.providers.append(
        ScriptedProvider(
            [
                tool_reply("read", "read", {"path": "value.txt"}),
                write("edit", "value.txt", "new\n"),
                "Edited",
            ]
        )
    )
    main = await start(harness, project)
    t = harness.timeline
    graph = await t("graph", source_session=main)
    assert by_id(graph, main)["live"]["state"] == "idle"
    initial = graph["nodes"][0]["id"]
    before = (await t("save", label="Before edit"))["checkpoint"]
    assert before != initial
    await harness.server.dispatch("send", {"text": "Edit the file"})
    events = harness.server.runtime.session.events
    task = next(e["seq"] for e in events if e["kind"]["type"] == "user_message")
    read_seq, seq = [e["seq"] for e in events if e["kind"]["type"] == "tool_finished"]
    points = await t("step_checkpoint", result_seq=seq, task_seq=task)
    assert points == {"before": f"{main}:{read_seq}", "after": f"{main}:{seq}"}
    with pytest.raises(GearFifthError, match="another task"):
        await t("step_checkpoint", result_seq=seq, task_seq=task + 1)
    with pytest.raises(GearFifthError, match="completed tool"):
        await t("step_checkpoint", result_seq=task)
    group = await t("steps", checkpoint=points["after"])
    step = next(s for s in group["steps"] if s["result_seq"] == seq)
    assert "value.txt" in step["text"] and step["phases"] and "operation" not in step
    assert (await t("compare", before=before, after=points["after"]))["files"] == [
        {"path": "value.txt", "status": "modified"}
    ]
    detail = await t("compare", **points, path="value.txt")
    assert "-original" in detail["lines"] and "+new" in detail["lines"]
    branch = (await t("fork", checkpoint=before))["branch"]
    prior = harness.server.runtime
    previous_event, previous_approval = prior.agent.event_sink, prior.agent.approver
    parked = await t("open", branch=branch, source_session=main)
    assert Path(parked["workspace"], "value.txt").read_text() == "original\n"
    assert harness.server.runtime is prior and not prior._closed
    opened = await t("open", branch=branch, activate=True, source_session=main)
    assert opened["status"]["session_id"] == branch and opened["status"]["protocol_version"] == 1
    assert (await t("graph"))["current"] == branch and prior._closed
    await previous_event({"type": "old_reader_finished"})
    assert {"event": {"type": "old_reader_finished"}} not in harness.packets
    assert (await previous_approval({"id": "old-question"})) == {"decision": "reject"}
    assert not (await harness.server.dispatch("history", {}))["items"]
    with pytest.raises(GearFifthError, match="foreground"):
        await t("save", source_session=main)
    assert (await t("open", branch=main, activate=True))["status"]["workspace"] == str(project)
    assert (await t("step_checkpoint", result_seq=seq)) == points
    assert (project / "value.txt").read_text() == "new\n"


async def test_owned_approval_keeps_its_target_across_a_switch_and_rejects_stale_answers(
    app, monkeypatch
):
    harness, project = app
    main = await start(harness, project, approval="always")
    t = harness.timeline
    point = (await t("save"))["checkpoint"]
    parked = (await t("fork", checkpoint=point))["branch"]
    private_value = "temporary-private-fixture-27893106"
    monkeypatch.setattr(common, "_recent", ())
    monkeypatch.setattr(common, "_hidden", ())
    common.hide_in_records(private_value)
    harness.providers.append(
        ScriptedProvider(
            [write("first", "one.txt", "one"), write("second", "two.txt", private_value), "done"]
        )
    )
    child = (await t("start", checkpoint=point, task="Prepare both edits"))["branch"]
    pending = (await harness.until("review", lambda r: r["approval"], branch=child))["approval"]
    identity = {k: pending[k] for k in ("request_id", "token", "task_seq", "instance")}
    assert pending["scopes"] == ["once"] and "one.txt" in pending["display"]["summary"]
    assert not any("approval" in packet for packet in harness.packets)
    live = by_id(await t("graph"), child)
    assert live["can_review"] and live["live"]["state"] == "waiting"
    assert pending["instance"] == live["live"]["instance"]
    with pytest.raises(GearFifthError, match="approval"):
        await t(
            "control",
            branch=child,
            command="stop",
            **{k: identity[k] for k in ("task_seq", "instance")},
        )
    with pytest.raises(GearFifthError, match="expired"):
        await t("review", branch=parked, decision="approve", **identity)
    with pytest.raises(GearFifthError, match="offered"):
        await t("review", branch=child, decision="approve", scope="session", **identity)
    with pytest.raises(GearFifthError, match="expired"):
        await t("review", branch=child, decision="approve", **{**identity, "token": "0" * 32})
    with pytest.raises(GearFifthError, match="already open"):
        await t("open", branch=child, activate=True)
    assert (await t("open", branch=parked, activate=True))["status"]["session_id"] == parked
    assert (await t("review", branch=child))["approval"] == pending
    assert (await t("review", branch=child, decision="approve", **identity))["accepted"]
    second = (
        await harness.until(
            "review",
            lambda r: r["approval"] and r["approval"]["token"] != identity["token"],
            branch=child,
        )
    )["approval"]
    assert private_value not in json.dumps(second) and "<redacted>" in second["display"]["details"]
    with pytest.raises(GearFifthError, match="expired"):
        await t("review", branch=child, decision="approve", **identity)
    assert (await t("review", branch=child, decision="deny", **{k: second[k] for k in identity}))[
        "accepted"
    ]
    ended = await harness.until("graph", lambda g: by_id(g, child).get("run_state") == "completed")
    assert not by_id(ended, child)["can_review"]
    folder = Path((await t("open", branch=child))["workspace"])
    assert (folder / "one.txt").read_text() == "one" and not (folder / "two.txt").exists()
    assert not (project / "one.txt").exists() and not (folder / "approval.json").exists()
    assert {"event": {"type": "timelines_changed", "session": parked}} in harness.packets
    assert (await t("open", branch=main, activate=True))["status"]["approval"] == "always"


async def test_family_validation_broad_scope_and_unusual_names(app, monkeypatch):
    harness, project = app
    main = await start(harness, project)
    t = harness.timeline
    before = (await t("save"))["checkpoint"]
    odd = "line\n雪" if sys.platform == "darwin" else os.fsdecode(b"line\n\xff")
    (project / odd).write_bytes(b"hello\n")
    private_name = "test-registered-credential-903680"
    monkeypatch.setattr(common, "_recent", ())
    monkeypatch.setattr(common, "_hidden", ())
    common.hide_in_records(private_name)
    (project / private_name).write_text("unlisted")
    after = (await t("save"))["checkpoint"]
    assert (await t("compare", before=before, after=after))["files"] == [
        {"path": odd, "status": "added"}
    ]
    assert "+hello" in (await t("compare", before=before, after=after, path=odd))["lines"]
    with pytest.raises(GearFifthError, match="protected"):
        await t("compare", before=before, after=after, path=private_name)
    for path in ("../value.txt", "/value.txt", "a//b", "a/./b", "a\0b", "\ud800"):
        with pytest.raises(GearFifthError, match="relative path"):
            await t("compare", before=before, after=after, path=path)
    assert json.loads(encode_packet({"path": "雪\udcbf"}))["path"] == "雪\udcbf"
    other = Harness(harness.server.home)
    try:
        different = await start(other, project)
        foreign = (await other.timeline("save"))["checkpoint"]
        fork = (await other.timeline("fork", checkpoint=foreign))["branch"]
        for action, params in (
            ("fork", {"checkpoint": foreign}),
            ("start", {"checkpoint": foreign, "task": "Some task"}),
            ("steps", {"checkpoint": foreign}),
            ("compare", {"before": before, "after": foreign}),
            ("open", {"branch": different, "activate": True}),
            ("review", {"branch": fork}),
            ("run", {"branch": fork, "task": "Some task"}),
            (
                "control",
                {"branch": different, "command": "stop", "task_seq": 3, "instance": "a" * 32},
            ),
            ("save", {"whole_workspace": True}),
        ):
            with pytest.raises(GearFifthError):
                await t(action, **params)
        assert (await t("graph"))["current"] == main
    finally:
        await other.server.close()
    broad = Harness(harness.server.home)
    try:
        await start(broad, harness.server.home)
        graph = await broad.timeline("graph")
        assert graph["scope_blocked"] and "project folder" in graph["issue"] and not graph["nodes"]
        with pytest.raises(GearFifthError, match="home folder"):
            await broad.timeline("save")
    finally:
        await broad.server.close()


class GatedProvider(ScriptedProvider):
    def __init__(self, replies):
        super().__init__(replies)
        self.entered = asyncio.Event()
        self.release = asyncio.Event()

    async def stream(self, request, cancel=None):
        self.entered.set()
        while not self.release.is_set() and not (cancel and cancel.is_set()):
            await asyncio.sleep(0.005)
        async for event in super().stream(request, cancel):
            yield event


async def test_parallel_live_controls_only_affect_the_named_branch_and_close_stops_workers(app):
    h, project = app
    main = await start(h, project)
    t = h.timeline
    point = (await t("save"))["checkpoint"]
    left, right = [(await t("fork", checkpoint=point))["branch"] for _ in range(2)]
    lh = GatedProvider([write("work", "alternative", "left"), "Left finished"])
    rh = GatedProvider([write("work", "alternative", "right"), "Right finished"])
    for branch, provider in ((left, lh), (right, rh)):
        h.providers.append(provider)
        assert (await t("run", branch=branch, task="Implement an alternative"))["branch"] == branch
        await asyncio.wait_for(provider.entered.wait(), 5)
    snapshot = await t("graph")
    identity = {k: by_id(snapshot, left)["live"][k] for k in ("task_seq", "instance")}
    other = by_id(snapshot, right)["live"]
    assert other["state"] == "running" and identity["instance"] != other["instance"]
    for wrong in ({"task_seq": identity["task_seq"] + 1}, {"instance": other["instance"]}):
        with pytest.raises(GearFifthError, match="changed"):
            await t("control", branch=left, command="stop", **{**identity, **wrong})
    assert (await t("control", branch=left, command="hold", **identity))["state"] == "holding"
    assert by_id(await t("graph"), right)["live"] == other
    rh.release.set()
    lh.release.set()
    await h.until("graph", lambda g: by_id(g, left).get("live", {}).get("state") == "held")
    assert (await t("control", branch=left, command="step", **identity))["message"]
    await h.until("graph", lambda g: by_id(g, left).get("live", {}).get("state") == "held")
    assert (await t("control", branch=left, command="resume", **identity))["message"]
    graph = await h.until(
        "graph", lambda g: all(by_id(g, b).get("run_state") == "completed" for b in (left, right))
    )
    first, second = (by_id(graph, b)["node"] for b in (left, right))
    preview = await t("compare", before=first, after=second, path="alternative")
    assert "-left" in preview["lines"] and "+right" in preview["lines"]
    assert not (project / "alternative").exists() and by_id(graph, main)["node"] == point

    waiting = GatedProvider([write("never", "cancelled", "bad"), "Unexpected"])
    h.providers.append(waiting)
    await t("run", branch=right, task="Wait for an external signal")
    await asyncio.wait_for(waiting.entered.wait(), 5)
    live = by_id(await t("graph"), right)["live"]
    stopped = await t("control", branch=right, command="stop", **{k: live[k] for k in identity})
    assert stopped["state"] in {"stopping", "idle"}
    await h.until("graph", lambda g: by_id(g, right).get("run_state") == "stopped")
    h.providers.append(GatedProvider([write("never-again", "cancelled", "bad"), "Unexpected"]))
    await t("run", branch=right, task="Wait again")
    await h.until("graph", lambda g: by_id(g, right).get("live", {}).get("state") == "running")
    runs = h.server.timeline_service.runs
    folder = runs.runs[right].workspace
    await h.server.close()
    assert runs.runs[right].worker.done() and runs.runs[right].runtime is None
    assert runs.runs[right].state == "stopped" and not (folder / "cancelled").exists()


async def test_failed_activation_leaves_foreground_live_and_preserves_settings(app):
    h, project = app
    main = await start(h, project, approval="always")
    before = (await h.timeline("save", label="ready"))["checkpoint"]
    child = (await h.timeline("fork", checkpoint=before))["branch"]
    normal = h.server.factory

    async def cannot_open(**options):
        assert options["session_id"] == child
        assert options["config"]["approval"] == "always"
        raise GearFifthError("provider_error", "Could not initialize this test provider")

    h.server.factory = cannot_open
    with pytest.raises(GearFifthError, match="initialize"):
        await h.timeline("open", branch=child, activate=True)
    assert (await h.server.dispatch("status", {}))["session_id"] == main
    assert (await h.timeline("graph"))["current"] == main
    h.server.factory = normal
    assert (await h.timeline("open", branch=child, activate=True))["status"]["approval"] == "always"


async def test_jsonl_disconnect_rejects_pending_branch_approval_and_stops_foreground(app):
    h, project = app
    home = h.server.home
    read, written = asyncio.StreamReader(limit=MAX_REQUEST + 1), Writer()
    waiting = GatedProvider(["This task was stopped"])
    h.providers.extend(
        [waiting, ScriptedProvider([write("branch-write", "blocked.txt", "private"), "done"])]
    )
    serving = asyncio.create_task(serve(read, written, home=home, factory=h.open))
    serial = 0

    def submit(method, **params):
        nonlocal serial
        serial += 1
        read.feed_data(encode_packet({"id": serial, "method": method, "params": params}))
        return serial

    async def request(method, **params):
        identifier = submit(method, **params)
        return await written.until(lambda p: p.get("id") == identifier)

    try:
        main = (
            await request(
                "open", workspace=str(project), model="fixture", mode="build", approval="always"
            )
        )["result"]["session_id"]
        point = (await request("timelines", action="save"))["result"]["checkpoint"]
        submit("send", text="Wait for the user")
        await asyncio.wait_for(waiting.entered.wait(), 3)
        assert (await request("timelines", action="save"))["error"]["code"] == "busy"
        child = (
            await request(
                "timelines",
                action="start",
                checkpoint=point,
                task="Make an isolated change",
                source_session=main,
            )
        )["result"]["branch"]
        async with asyncio.timeout(5):
            while True:
                approval = (await request("timelines", action="review", branch=child))["result"][
                    "approval"
                ]
                if approval:
                    break
                await asyncio.sleep(0.01)
        assert "blocked.txt" in approval["display"]["details"]
        assert not any("approval" in packet for packet in written.packets)
    finally:
        read.feed_eof()
        await asyncio.wait_for(serving, 5)
    directory = home / ".gearfifth/sessions"
    assert not any(session_open_elsewhere(directory / f"{sid}.jsonl") for sid in (main, child))
    assert not (directory / "timelines/workspaces" / child / "workspace/blocked.txt").exists()
