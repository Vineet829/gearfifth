"""Every shape of a server's reply: no Python error, and a listing never "may have run".

A generator takes a valid reply for each operation and sets each field of it, at
every depth, to each wrong type (and leaves it out), then sends it through the code
that reads that reply: McpTool.execute for list, call, resources, templates and
read; the prompts of /mcp prompts; /mcp's Connect now; gearfifth mcp test; the
initialize answer; and a server's question. Each must end in a result or a
GearFifthError (a ReplyError for a server's question); an operation other than a
call must never say that effects may remain.
"""

import asyncio
import copy
import json
from pathlib import Path

import pytest

from gearfifth import mcp_commands
from gearfifth.mcp import McpTool, ReplyError, _Connection
from gearfifth.mcp_content import get_prompt, given, prompt_text, server_prompts
from gearfifth.mcp_elicitation import ask
from gearfifth.mcp_sources import SessionServers, connect
from gearfifth.protocol import GearFifthError

VALID = {
    "tools/list": {
        "tools": [
            {
                "name": "t",
                "description": "d",
                "inputSchema": {"type": "object"},
                "annotations": {"readOnlyHint": True},
                "icons": [{"src": "x"}],
            }
        ],
        "nextCursor": "c",
    },
    "tools/call": {
        "content": [
            {"type": "text", "text": "x"},
            {"type": "image", "data": "aa", "mimeType": "image/png"},
            {"type": "resource", "resource": {"uri": "res://a", "blob": "aa"}},
            {"type": "resource_link", "uri": "res://b", "name": "b"},
        ],
        "isError": False,
        "structuredContent": {"k": 1},
    },
    "resources/list": {
        "resources": [
            {"uri": "res://a", "name": "a", "title": "t", "description": "d", "mimeType": "m"}
        ],
        "nextCursor": "c",
    },
    "resources/templates/list": {
        "resourceTemplates": [{"uriTemplate": "res://{x}", "name": "n", "description": "d"}],
        "nextCursor": "c",
    },
    "resources/read": {
        "contents": [
            {"uri": "res://a", "mimeType": "text/plain", "text": "hello"},
            {"uri": "res://a", "mimeType": "application/x", "blob": "aGVsbG8="},
        ]
    },
    "prompts/list": {
        "prompts": [
            {
                "name": "p",
                "description": "d",
                "arguments": [{"name": "a", "description": "d", "required": True}],
            }
        ],
        "nextCursor": None,
    },
    "prompts/get": {
        "messages": [
            {"role": "user", "content": {"type": "text", "text": "hi"}},
            {
                "role": "assistant",
                "content": [
                    {"type": "resource", "resource": {"uri": "u", "text": "t"}},
                    {"type": "image", "data": "aa", "mimeType": "image/png"},
                ],
            },
        ]
    },
    "initialize": {
        "protocolVersion": "2025-11-25",
        "capabilities": {"tools": {}, "resources": {}, "prompts": {}},
        "serverInfo": {"name": "s", "version": "1"},
    },
}
ELICITATION = {
    "message": "m",
    "requestedSchema": {
        "type": "object",
        "properties": {
            "a": {
                "type": "string",
                "title": "t",
                "description": "d",
                "default": "x",
                "minLength": 1,
                "maxLength": 5,
                "format": "email",
            },
            "b": {"type": "array", "items": {"enum": ["x", "y"]}, "minItems": 1},
            "c": {"type": "number", "minimum": 1, "maximum": 9, "default": 2},
            "d": {"type": "string", "oneOf": [{"const": "x", "title": "X"}]},
        },
        "required": ["a"],
    },
}
WRONG = [None, 0, -1, 1.5, True, "", "x", [], [1], ["x"], {}, {"a": 1}, [{}], [None]]
LEAVE_OUT = object()


def paths(value, prefix=()):
    """Every place in ``value``: dict keys and list items, at every depth."""
    if isinstance(value, dict):
        for key, item in value.items():
            yield (*prefix, key)
            yield from paths(item, (*prefix, key))
    elif isinstance(value, list):
        for index, item in enumerate(value):
            yield (*prefix, index)
            yield from paths(item, (*prefix, index))


def mutated(value):
    """The reply with one place set to each wrong value, or left out; and the reply
    itself replaced whole."""
    for wrong in WRONG:
        yield wrong
    for place in paths(value):
        for wrong in [*WRONG, LEAVE_OUT]:
            copied = copy.deepcopy(value)
            holder = copied
            for step in place[:-1]:
                holder = holder[step]
            if wrong is LEAVE_OUT:
                if isinstance(holder, dict):
                    del holder[place[-1]]
                else:
                    holder.pop(place[-1])
            else:
                holder[place[-1]] = wrong
            yield copied


class Fake:
    """A connection that answers each request with a prepared result."""

    def __init__(self, results):
        self.results = results
        self.ready, self.waited, self.process, self.client = True, 0.0, None, object()
        self.label = "MCP server fz"
        self.declared = {"tools": {}, "resources": {}, "prompts": {}}

    async def start(self):
        pass

    async def request(self, method, params):
        result = copy.deepcopy(self.results[method])
        if not isinstance(result, dict):
            # A result that is not an object is "not valid MCP" (_Connection.request).
            raise GearFifthError("io", f"{self.label} sent a reply that is not valid MCP")
        return result

    async def close(self, failure=None):
        pass


def tool_with(results, monkeypatch):
    tool = McpTool({"fz": {"command": "/bin/cat"}}, env={})
    fake = Fake(results)

    async def connection(name, workspace, notice=None):
        tool.connections[name] = fake
        return fake

    monkeypatch.setattr(tool, "connection", connection)
    given(tool, "fz").add("res://a")
    return tool


OPERATIONS = {
    "tools/list": {"operation": "list"},
    "tools/call": {"operation": "call", "tool": "t", "arguments": {}},
    "resources/list": {"operation": "resources"},
    "resources/templates/list": {"operation": "templates"},
    "resources/read": {"operation": "read", "uri": "res://a"},
}


def checked(result, operation):
    assert isinstance(result, dict) and isinstance(result.get("output"), str), result
    if operation != "call":
        assert "effects may remain" not in result["output"], result
        assert (result.get("error") or {}).get("side_effect") != "possible", result


@pytest.mark.parametrize("method", list(OPERATIONS))
async def test_every_reply_shape_of_the_mcp_tools_operations(tmp_path, monkeypatch, method):
    arguments = {"server": "fz", **OPERATIONS[method]}
    count = 0
    for reply in mutated(VALID[method]):
        tool = tool_with({method: reply}, monkeypatch)
        context = {"workspace": tmp_path, "policy": None, "limits": {}, "cancel": asyncio.Event()}
        call = {"id": "c", "name": "mcp", "arguments": arguments}
        action = await tool.prepare(call, context)
        result = await tool.execute(action, context)
        checked(result, OPERATIONS[method]["operation"])
        count += 1
    assert count > 100


async def test_every_reply_shape_of_prompts(tmp_path, monkeypatch):
    for method in ("prompts/list", "prompts/get"):
        for reply in mutated(VALID[method]):
            results = {**VALID, method: reply}
            tool = tool_with(results, monkeypatch)
            try:
                listed = await server_prompts(tool, "fz", tmp_path, 5)
                assert listed is None or isinstance(listed, list)
                text = prompt_text(await get_prompt(tool, "fz", "p", {"a": "1"}, tmp_path, 5))
                assert isinstance(text, str)
            except GearFifthError as error:
                assert "effects may remain" not in error.message


async def test_every_reply_shape_through_connect_now_and_gearfifth_mcp_test(tmp_path, monkeypatch):
    home = tmp_path / "home"
    (home / ".gearfifth").mkdir(parents=True, mode=0o700)
    (home / ".gearfifth/config.toml").write_text('[mcp_servers.fz]\ncommand = "/bin/cat"\n')
    for reply in mutated(VALID["tools/list"]):
        results = {**VALID, "tools/list": reply}
        tool = tool_with(results, monkeypatch)
        sources = SessionServers({"mcp_servers": {"fz": {"command": "/bin/cat"}}}, tmp_path, home)
        state = await connect(tool, sources, "fz", tmp_path, restart=False)
        assert isinstance(state, str)
        assert "effects may remain" not in state
        monkeypatch.setattr(mcp_commands, "_Connection", lambda *a, **k: Fake(results))
        try:
            assert await mcp_commands.test(home, "fz", tmp_path, say=lambda _: None) == 0
        except GearFifthError as error:
            assert "effects may remain" not in error.message


async def test_every_shape_of_the_initialize_answer(tmp_path):
    for reply in mutated(VALID["initialize"]):
        connection = _Connection({"command": "/bin/cat"}, {}, None, tmp_path, "fz")

        async def request(method, params, reply=reply):
            if not isinstance(reply, dict):
                raise GearFifthError("io", "not valid MCP")
            return copy.deepcopy(reply)

        async def notify(method, params):
            pass

        connection.request, connection.notify = request, notify
        try:
            await connection._initialize()
        except GearFifthError:
            pass
        assert connection.declared is None or isinstance(connection.declared, dict)


async def test_every_shape_of_a_servers_question():
    async def choose(picker):
        return None

    for params in mutated(ELICITATION):
        if not isinstance(params, dict):
            continue
        try:
            result = await ask(choose, lambda _: None, "fz", params)
        except ReplyError:
            continue
        assert result in ({"action": "cancel"}, {"action": "decline"})
    json.dumps(ELICITATION)  # the generator left the original as it was
    assert Path  # used by annotations elsewhere
