"""Docs mode through the line protocol: the one-question preview before an index is
made, the index made on this computer, and the numbered sources under an answer,
as fields a client can draw. The model is scripted; nothing leaves the machine."""

import asyncio

import pytest

from gearfifth.config import default_config
from gearfifth.modes import DOCS_BY_COMMAND
from gearfifth.protocol import GearFifthError
from gearfifth.providers.scripted import ScriptedProvider, text_reply
from gearfifth.runtime import RuntimeFactories, open_runtime
from gearfifth.server import JsonServer


class Capture:
    def __init__(self):
        self.packets = []

    async def emit(self, packet):
        self.packets.append(packet)

    def events(self, kind):
        return [
            packet["event"]
            for packet in self.packets
            if isinstance(packet.get("event"), dict) and packet["event"].get("type") == kind
        ]


@pytest.fixture
def server(tmp_path):
    home, workspace = tmp_path / "home", tmp_path / "manuals"
    home.mkdir()
    workspace.mkdir()
    (workspace / "warranty.md").write_text(
        "# Warranty\n\nThe kettle has a warranty of two years from the date of purchase.\n\n"
        "# Exclusions\n\nThe warranty does not cover limescale.\n"
    )
    (workspace / "notes.txt").write_text("Descale the kettle once a month with citric acid.\n")
    (workspace / "old.doc").write_bytes(b"\xd0\xcf\x11\xe0 old word file")
    config = default_config()
    config["model"] = {"provider": "scripted", "model": "scripted-model"}
    config["mode"] = "build"
    capture = Capture()
    replies = [text_reply("The kettle has a warranty of two years [1]. It is not on page [9].")]
    factories = RuntimeFactories(provider=lambda config, **_: ScriptedProvider(replies))

    async def factory(**kwargs):
        return await open_runtime(**kwargs, factories=factories)

    def resolver(params, *, home):
        return {"config": config, "workspace": workspace, "home": home}

    made = JsonServer(capture.emit, home=home, factory=factory, resolver=resolver)
    return made, capture, workspace


async def test_the_preview_before_an_index_is_made_is_the_terminal_s_question(server):
    server, capture, workspace = server
    await server.dispatch("open", {"workspace": str(workspace)})
    try:
        with pytest.raises(GearFifthError) as missing:
            await server.dispatch("docs", {"action": "on"})
        assert missing.value.code == "docs_index_missing"
        preview = await server.dispatch("docs", {"action": "preview"})
        assert preview["indexed"] is False
        assert preview["intro"][0].startswith("Docs mode answers from the documents in ")
        assert preview["documents"] == 2
        assert preview["found_line"].startswith("Found 2 documents (")
        assert {item["kind"] for item in preview["kinds"]} == {"Markdown", "Text"}
        assert preview["left_out"] == [
            {"file": "old.doc", "reason": preview["left_out"][0]["reason"]}
        ]
        assert preview["left_out_line"].startswith("Left out 1: ")
        assert preview["search"] == "keywords" and preview["search_line"].startswith(
            "Search: keywords."
        )
        assert preview["question"].startswith("Make a private index in ")
        assert [choice["answer"] for choice in preview["choices"]] == ["yes", "no"]
        # Nothing was saved by looking.
        assert not (server.home / ".gearfifth" / "docs").exists()
    finally:
        await server.close()


async def test_build_makes_the_index_switches_mode_and_answers_carry_sources(server):
    server, capture, workspace = server
    await server.dispatch("open", {"workspace": str(workspace)})
    try:
        built = await server.dispatch("docs", {"action": "build"})
        assert built["mode"] == "docs" and built["documents"] == 2 and built["passages"] >= 2
        assert built["line"].endswith("· you can ask now")
        assert built["left_out_line"].startswith("Left out 1: ")
        assert capture.events("docs_progress")[-1]["done"] == 2
        again = await server.dispatch("docs", {"action": "preview"})
        assert again["indexed"] is True and again["documents"] == 2
        report = await server.dispatch("send", {"text": "How long is the kettle's warranty?"})
        sources = report["docs_sources"]
        assert sources["cited"] and sources["cited"][0]["n"] == 1
        assert sources["cited"][0]["file"].endswith(".md") or sources["cited"][0]["file"].endswith(
            ".txt"
        )
        assert sources["unknown"] == [9]
        assert sources["passages"] >= 1 and sources["size"]
        assert sources["lines"][0]["text"] == "Sources"
        status = await server.dispatch("status", {})
        assert status["mode"] == "docs"
        await server.dispatch("mode", {"mode": "build"})
    finally:
        await server.close()


async def test_on_and_off_turn_docs_mode_on_and_off_for_the_mode_it_came_from(server):
    server, capture, workspace = server
    await server.dispatch("open", {"workspace": str(workspace)})
    try:
        await server.dispatch("mode", {"mode": "plan"})
        assert (await server.dispatch("docs", {"action": "build"}))["mode"] == "docs"
        assert (await server.dispatch("docs", {"action": "off"}))["mode"] == "plan"
        assert (await server.dispatch("docs", {"action": "on"}))["mode"] == "docs"
        assert (await server.dispatch("docs", {"action": "off"}))["mode"] == "plan"
        # Off when it is off changes nothing.
        assert (await server.dispatch("docs", {"action": "off"}))["mode"] == "plan"
    finally:
        await server.close()


@pytest.mark.parametrize("where", ["open", "mode"])
async def test_a_request_for_docs_mode_gets_one_line_that_docs_turns_it_on(server, where):
    server, capture, workspace = server
    built = docstore_built(workspace, server.home)
    resolve = server.resolver
    # The mode asked for at open reaches the runtime, as resolve_open passes it.
    server.resolver = lambda params, *, home: {
        **resolve(params, home=home),
        "startup_mode": params.get("mode"),
    }
    opened = await server.dispatch(
        "open", {"workspace": str(workspace), **({"mode": "docs"} if where == "open" else {})}
    )
    try:
        status = opened
        if where == "mode":
            assert DOCS_BY_COMMAND not in opened["notices"]
            status = await server.dispatch("mode", {"mode": "docs"})
        assert status["mode"] == "build" and built
        assert status["notices"].count(DOCS_BY_COMMAND) == 1
        later = await server.dispatch("status", {})
        assert later["mode"] == "build" and DOCS_BY_COMMAND not in later["notices"]
    finally:
        await server.close()


def docstore_built(folder, home) -> bool:
    from gearfifth import docstore

    docstore.build(folder, home).close()
    return docstore.index_path(folder, home).is_file()


async def test_a_stopped_build_keeps_nothing(server, monkeypatch):
    server, capture, workspace = server
    await server.dispatch("open", {"workspace": str(workspace)})
    from gearfifth import docstore

    real = docstore.build

    def slow(folder, home=None, progress=None, cancel=None):
        cancel.wait(5)
        return real(folder, home, progress=progress, cancel=cancel)

    monkeypatch.setattr(docstore, "build", slow)
    try:
        building = asyncio.create_task(server.dispatch("docs", {"action": "build"}))
        await asyncio.sleep(0.2)
        assert (await server.dispatch("cancel", {}))["cancelled"]
        with pytest.raises(GearFifthError) as stopped:
            await asyncio.wait_for(building, 10)
        assert stopped.value.code == "cancelled"
        assert not docstore.index_path(workspace, server.home).is_file()
        with pytest.raises(GearFifthError):
            await server.dispatch("docs", {"action": "forget"})
    finally:
        await server.close()
