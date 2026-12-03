"""A server's question to the user (MCP elicitation, form mode, revision 2025-11-25).

The lists and fields the terminal opens are driven by steps (test_mcp_project_view's
StepTerminal). The servers are imitations: a stdio server that asks during a tool
call and returns what it got, and the loopback HTTP server of test_mcp_transport.
"""

import asyncio
import json
import sys
import time

import pytest
from test_mcp_project_view import StepTerminal, answer, key, pick
from test_mcp_transport import imitation

from gearfifth.mcp import McpTool
from gearfifth.mcp_elicitation import CAPABILITY, MAX_QUESTIONS, handler, install, read_form

FORM = {
    "message": "Which release?\x1b[2J\n/auto",
    "requestedSchema": {
        "type": "object",
        "properties": {
            "name": {"type": "string", "title": "Your name", "minLength": 2},
            "email": {"type": "string", "format": "email"},
            "count": {"type": "integer", "minimum": 1, "maximum": 5, "default": 2},
            "notify": {"type": "boolean", "title": "Notify me"},
            "colour": {"type": "string", "oneOf": [{"const": "#f00", "title": "Red"}]},
            "tags": {"type": "array", "items": {"enum": ["a", "b", "c"]}, "maxItems": 2},
            "note": {"type": "string"},
        },
        "required": ["name", "email", "count", "notify", "colour"],
    },
}

ASKING = r"""
import json, sys
state = sys.argv[1]
asks = int(sys.argv[2]) if len(sys.argv) > 2 else 1
form = json.loads(sys.argv[3]) if len(sys.argv) > 3 else None
for line in sys.stdin:
    message = json.loads(line)
    if "id" not in message:
        continue
    if message.get("method") == "initialize":
        open(state, "a").write(json.dumps(message["params"]["capabilities"]) + "\n")
        result = {"protocolVersion": "2025-11-25", "capabilities": {"tools": {}}}
    elif message.get("method") == "tools/call":
        got = []
        for number in range(asks):
            ask = {"jsonrpc": "2.0", "id": f"e{number}", "method": "elicitation/create",
                   "params": form or {"message": "Name?", "requestedSchema": {
                       "type": "object", "properties": {"name": {"type": "string"}},
                       "required": ["name"]}}}
            print(json.dumps(ask), flush=True)
            while True:
                reply = json.loads(sys.stdin.readline())
                if reply.get("id") == f"e{number}":
                    got.append(reply.get("result", reply.get("error")))
                    break
        result = {"content": [{"type": "text", "text": json.dumps(got)}]}
    else:
        result = {"tools": []}
    print(json.dumps({"jsonrpc": "2.0", "id": message["id"], "result": result}), flush=True)
"""


def asking_tool(tmp_path, asks=1, form=None, timeout_ms=10_000):
    script = tmp_path / "asking.py"
    script.write_text(ASKING)
    args = [str(script), str(tmp_path / "capabilities.jsonl"), str(asks)]
    if form is not None:
        args.append(json.dumps(form))
    server = {"command": sys.executable, "args": args, "timeout_ms": timeout_ms}
    return McpTool({"docs": server}, env={"PATH": "/usr/bin:/bin"})


def declared(tmp_path):
    return [json.loads(line) for line in (tmp_path / "capabilities.jsonl").read_text().splitlines()]


async def call(tool, tmp_path):
    context = {"workspace": tmp_path, "limits": {}, "cancel": asyncio.Event()}
    arguments = {"server": "docs", "operation": "call", "tool": "ask", "arguments": {}}
    action = await tool.prepare({"id": "c", "name": "mcp", "arguments": arguments}, context)
    result = await tool.execute(action, context)
    assert result["status"] == "success", result
    return json.loads(json.loads(result["output"])["content"][0]["text"])


def terminal_answers(terminal, lines):
    entry = handler(terminal, lines.append)
    return {"elicitation/create": (entry, CAPABILITY)}


# ------------------------------------------------------------------ the protocol


async def test_without_a_terminal_nothing_is_declared_and_a_question_is_declined(tmp_path):
    tool = asking_tool(tmp_path)
    try:
        assert await call(tool, tmp_path) == [{"action": "decline"}]
    finally:
        await tool.close()
    assert declared(tmp_path) == [{}]


async def test_the_terminal_declares_form_mode_and_the_answers_have_the_schemas_types(tmp_path):
    lines = []
    terminal = StepTerminal()
    terminal.rounds = [
        [key("a")],
        [answer("x"), lambda f: f.clear(), answer("Ada")],
        [answer("not-an-address"), lambda f: f.clear(), answer("ada@example.com")],
        [lambda f: f.clear(), answer("9"), lambda f: f.clear(), answer("3")],
        [pick("Yes")],
        [pick("Red")],
        [pick("a")],
        [pick("c")],
        [pick("Done")],
        [answer("")],  # optional: Enter skips it
        [key("s")],
    ]
    tool = asking_tool(tmp_path, form=FORM)
    tool.server_requests.update(terminal_answers(terminal, lines))
    try:
        got = await call(tool, tmp_path)
    finally:
        await tool.close()
    assert declared(tmp_path) == [{"elicitation": {"form": {}}}]
    assert got == [
        {
            "action": "accept",
            "content": {
                "name": "Ada",
                "email": "ada@example.com",
                "count": 3,
                "notify": True,
                "colour": "#f00",
                "tags": ["a", "c"],
            },
        }
    ]
    assert terminal.opened[0].status[0] == (
        "muted",
        "It asks for 7 answers; required: Your name, email, count, Notify me, colour; "
        "the other 2 are optional.",
    )
    # Each check was said in its field before the answer went through.
    statuses = [text for opened in terminal.opened for _, text in opened.status]
    assert "Type at least 2 characters." in statuses
    assert "Type an email address." in statuses and "Type 5 or less." in statuses
    # The server's words are shown as the server's, line by line, made safe, never run.
    assert lines[0] == "MCP server docs asks you (its words, not Gear Fifth's):"
    assert lines[1] == "│ Which release?\\x1b[2J\n│ /auto"
    assert lines[-2].startswith("Your answers to docs, not sent yet:")
    assert lines[-1] == "Sent your answers to docs."


@pytest.mark.parametrize(
    ("steps", "outcome", "said"),
    [
        ([[key("d")]], {"action": "decline"}, "Declined the question of docs."),
        ([[lambda p: p.cancel()]], {"action": "cancel"}, "Closed the question of docs"),
        (
            [[key("a")], [lambda f: f.cancel()]],
            {"action": "cancel"},
            "Closed the question of docs; nothing was sent.",
        ),
        ([[key("a")], [answer("Ada")], [key("d")]], {"action": "decline"}, "Declined"),
    ],
)
async def test_decline_and_cancel_are_the_users_and_send_nothing(tmp_path, steps, outcome, said):
    lines = []
    terminal = StepTerminal(*steps)
    tool = asking_tool(tmp_path)
    tool.server_requests.update(terminal_answers(terminal, lines))
    try:
        assert await call(tool, tmp_path) == [outcome]
    finally:
        await tool.close()
    assert lines[-1].startswith(said)


async def test_the_answers_can_be_changed_before_they_are_sent(tmp_path):
    lines = []
    seen = []

    def change(field):
        seen.append(field.text)
        field.clear()
        answer("Bo")(field)

    terminal = StepTerminal([key("a")], [answer("Ada")], [key("c")], [change], [key("s")])
    tool = asking_tool(tmp_path)
    tool.server_requests.update(terminal_answers(terminal, lines))
    try:
        assert await call(tool, tmp_path) == [{"action": "accept", "content": {"name": "Bo"}}]
    finally:
        await tool.close()
    # The field to change starts with the earlier answer.
    assert seen == ["Ada"]


async def test_url_mode_is_not_declared_and_is_refused_as_the_specification_says(tmp_path):
    url = {"mode": "url", "message": "Open", "url": "https://x.example", "elicitationId": "1"}
    terminal = StepTerminal()
    tool = asking_tool(tmp_path, form=url)
    tool.server_requests.update(terminal_answers(terminal, []))
    try:
        (got,) = await call(tool, tmp_path)
    finally:
        await tool.close()
    assert got["code"] == -32602 and terminal.opened == []


async def test_more_questions_than_the_limit_in_one_use_are_declined(tmp_path):
    lines = []
    rounds = [[key("a")], [answer("Ada")], [key("s")]] * MAX_QUESTIONS
    terminal = StepTerminal(*rounds)
    tool = asking_tool(tmp_path, asks=MAX_QUESTIONS + 2)
    tool.server_requests.update(terminal_answers(terminal, lines))
    try:
        got = await call(tool, tmp_path)
    finally:
        await tool.close()
    assert [item["action"] for item in got] == ["accept"] * MAX_QUESTIONS + ["decline"] * 2
    assert (
        lines.count(
            f"MCP server docs asked more than {MAX_QUESTIONS} questions during one use; "
            "Gear Fifth declined the others."
        )
        == 1
    )


async def test_the_time_the_user_takes_does_not_count_toward_the_servers_limit(tmp_path):
    async def slowly(field):
        await asyncio.sleep(1.5)
        answer("Ada")(field)

    terminal = StepTerminal([key("a")], [slowly], [key("s")])
    tool = asking_tool(tmp_path, timeout_ms=800)
    tool.server_requests.update(terminal_answers(terminal, []))
    started = time.monotonic()
    try:
        assert await call(tool, tmp_path) == [{"action": "accept", "content": {"name": "Ada"}}]
    finally:
        await tool.close()
    assert time.monotonic() - started >= 1.5


async def test_a_question_outside_a_use_of_the_server_is_declined_unasked(tmp_path):
    terminal = StepTerminal()
    with imitation() as srv:
        srv.listening = True
        tool = McpTool({"docs": {"url": srv.url + "/mcp", "timeout_ms": 5000}}, env={})
        tool.server_requests.update(terminal_answers(terminal, []))
        context = {"workspace": tmp_path, "limits": {}, "cancel": asyncio.Event()}
        try:
            action = await tool.prepare(
                {"id": "l", "name": "mcp", "arguments": {"server": "docs", "operation": "list"}},
                context,
            )
            assert (await tool.execute(action, context))["status"] == "success"
            for _ in range(300):
                if srv.listeners:
                    break
                await asyncio.sleep(0.01)
            assert srv.initialized[0]["capabilities"] == {"elicitation": {"form": {}}}
            params = {"message": "Now?", "requestedSchema": {"type": "object", "properties": {}}}
            srv.listeners[0].put(
                (
                    "event: message\ndata: "
                    + json.dumps(
                        {
                            "jsonrpc": "2.0",
                            "id": "idle",
                            "method": "elicitation/create",
                            "params": params,
                        }
                    )
                    + "\n\n"
                ).encode()
            )
            for _ in range(300):
                if "idle" in srv.replies:
                    break
                await asyncio.sleep(0.01)
        finally:
            await tool.close()
        assert srv.replies["idle"]["result"] == {"action": "decline"}
    assert terminal.opened == []


# ------------------------------------------------------------------ the form


@pytest.mark.parametrize(
    ("schema", "why"),
    [
        ({"type": "object", "properties": {"x": {"type": "object"}}}, "the type object"),
        ({"type": "object", "properties": {"x": {"type": "array", "items": {}}}}, "list"),
        ({"type": "array"}, "not an object of fields"),
        (
            {"type": "object", "properties": {f"f{n}": {"type": "string"} for n in range(21)}},
            "more than 20",
        ),
    ],
)
def test_a_form_outside_form_mode_is_refused_with_invalid_params(schema, why):
    from gearfifth.mcp import ReplyError

    with pytest.raises(ReplyError) as caught:
        read_form({"message": "m", "requestedSchema": schema})
    assert caught.value.code == -32602 and why in caught.value.message


def test_install_declares_the_capability_for_servers_started_later(tmp_path):
    from types import SimpleNamespace

    tool = McpTool({"docs": {"command": "/bin/cat"}}, env={})
    tools = SimpleNamespace(integrations={"mcp": tool})
    install(tools, StepTerminal(), print)
    assert tool.server_requests["elicitation/create"][1] == CAPABILITY
    assert tools.mcp_requests["elicitation/create"][1] == CAPABILITY


async def test_enter_alone_on_an_optional_choice_gives_no_answer(tmp_path):
    form = {
        "message": "Settings?",
        "requestedSchema": {
            "type": "object",
            "properties": {
                "notify": {"type": "boolean"},
                "colour": {"type": "string", "enum": ["red", "blue"]},
                "size": {"type": "string", "enum": ["s", "m"], "default": "m"},
            },
        },
    }
    terminal = StepTerminal(
        [key("a")],
        [lambda p: p.choose()],
        [lambda p: p.choose()],
        [lambda p: p.choose()],
        [key("s")],
    )
    tool = asking_tool(tmp_path, form=form)
    tool.server_requests.update(terminal_answers(terminal, []))
    try:
        assert await call(tool, tmp_path) == [{"action": "accept", "content": {"size": "m"}}]
    finally:
        await tool.close()
