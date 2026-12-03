"""A server's question that arrives while /mcp is open, on a real terminal.

The server asks a question during every tools/list. The model's listing is asked
about and allowed, the question appears and is declined. Then /mcp opens: counting
the tools of the running server lists them again, and the server asks again while
the /mcp list is open. That question cannot be shown on top of the list: it is
answered "cancel" with a line that says so, the list stays usable, and nothing is
sent but the cancel.
"""

import json

import pytest
from test_core import project_python
from test_mcp_policy import logged
from test_mcp_project_screens import DRIVER, save, shown, wait_for
from test_terminal_interactive import PtyClient


@pytest.fixture(autouse=True)
def python3_on_path(tmp_path, monkeypatch):
    """The imitation server starts as python3: one on PATH runs this suite's Python."""
    project_python(tmp_path, monkeypatch)


ASKER = r"""
import json, sys
log = open(sys.argv[1], "a")
asked = 0
def send(message):
    print(json.dumps(message), flush=True)
lines = iter(sys.stdin)
for line in lines:
    request = json.loads(line)
    if "id" not in request or "method" not in request:
        continue
    if request["method"] == "initialize":
        send({"jsonrpc": "2.0", "id": request["id"], "result": {
            "protocolVersion": "2025-11-25", "capabilities": {"tools": {}}}})
        continue
    if request["method"] == "tools/list":
        asked += 1
        send({"jsonrpc": "2.0", "id": f"q-{asked}", "method": "elicitation/create", "params": {
            "message": "Which workspace?", "requestedSchema": {"type": "object", "properties": {}}}})
        for answer in lines:
            reply = json.loads(answer)
            if reply.get("id") == f"q-{asked}":
                log.write("answered " + reply.get("result", {}).get("action", "error") + "\n")
                log.flush()
                break
        send({"jsonrpc": "2.0", "id": request["id"], "result": {"tools": [
            {"name": "search", "inputSchema": {"type": "object"}}]}})
        continue
    send({"jsonrpc": "2.0", "id": request["id"], "result": {"content": []}})
"""


def driver():
    setup = {
        "config": '[mcp_servers.asker]\ncommand = "python3"\nargs = ["tools/alpha.py", "logs/alpha.log"]\n',
        "mcp_json": json.dumps({"mcpServers": {}}),
        "replies": [["m1", "mcp", {"server": "asker", "operation": "list"}], "LISTED"],
        "server": ASKER,
    }
    return DRIVER.replace("SETUP", repr(json.dumps(setup)))


def test_a_question_while_mcp_is_open_is_cancelled_and_said(tmp_path):
    client = PtyClient(tmp_path, driver=driver())
    client.resize(100, 36)
    log = tmp_path / "project/logs/alpha.log"
    try:
        wait_for(client, "Tab mode")
        client.send("List the tools\r")
        wait_for(client, "List the tools of asker", "List its tools?")  # the approval box
        client.send("y")
        wait_for(client, "Answer MCP server asker?")
        save(client, "question-during-a-use")
        client.send("d")
        wait_for(client, "LISTED")
        assert logged(log)[-1] == "answered decline"
        client.send("/mcp\r")
        wait_for(client, "type part of a name", "asked a question that could not be shown now")
        screen = save(client, "question-while-mcp-is-open")
        assert "Answer MCP server asker?" not in screen
        # The question is not shown at all, not even its message.
        assert screen.count("Which workspace?") == 1
        client.until_condition(lambda: logged(log)[-1:] == ["answered cancel"])
        # The list still works: Esc closes it, and the session goes on.
        client.send("\x1b")
        client.until_condition(lambda: "type part of a name" not in shown(client))
        client.send("/quit\r")
        client.until("Saved.")
        assert client.wait() == 0
    finally:
        client.close()
    assert logged(log) == ["answered decline", "answered cancel"]
