"""Reading a server's resources under the MCP rule: asked on Ask and on Auto.

``s`` on a question about a server's resources covers listing and reading that
server's resources until exit, any address it gave; ``resources/read`` in
``trusted_tools`` of the user's own configuration lets them be read without a
question. Neither covers that server's tools, nor another server.
"""

import asyncio
import json
import sys

import pytest
from test_mcp_policy import HOST, SANDBOX, User, folders, isolated, prepare  # noqa: F401

from gearfifth.config import load_config
from gearfifth.mcp import McpTool
from gearfifth.mcp_content import given
from gearfifth.policy import MCP_IN_SANDBOX, MCP_UNDER_AUTO, PolicyState, mcp_grant
from gearfifth.providers.scripted import ScriptedProvider, text_reply, tool_reply
from gearfifth.runtime import RuntimeFactories, open_runtime

READ = {"server": "docs", "operation": "read", "uri": "notes://a"}
LINE = "s allows listing and reading the resources of docs until exit."


@pytest.fixture
def lab(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    tool = McpTool({"docs": {"command": "/bin/cat"}, "other": {"command": "/bin/cat"}}, env={})
    for server in ("docs", "other"):
        for uri in ("notes://a", "notes://b"):
            given(tool, server).add(uri)
    return workspace.resolve(), tool


@pytest.mark.parametrize(
    ("approval", "enforcement", "notes"),
    [
        ("remember", HOST, None),
        ("auto", HOST, [MCP_UNDER_AUTO]),
    ],
)
async def test_a_read_is_asked_and_s_covers_that_servers_resources(
    lab, approval, enforcement, notes
):
    workspace, tool = lab
    policy = PolicyState(workspace, "build", approval, enforcement)
    action = await prepare(policy, tool, READ, workspace)
    revision = tool.servers["docs"][3]
    assert action["grant"] == mcp_grant("docs", "read", revision=revision)
    assert mcp_grant("docs", "read") == "mcp docs resources"  # trusted_tools
    assert action["summary"].splitlines() == ["MCP docs · read notes://a (external service)", LINE]
    decision = policy.evaluate(action, tool.spec())
    assert decision["decision"] == "ask"
    assert decision["request"]["scopes"] == ["once", "session"]
    assert decision["request"].get("notes") == notes
    policy.resolve(decision["request"]["id"], action, {"decision": "approve", "scope": "session"})
    for allowed in (
        dict(READ, uri="notes://b"),
        {"server": "docs", "operation": "resources"},
        {"server": "docs", "operation": "templates"},
    ):
        assert policy.evaluate(await prepare(policy, tool, allowed, workspace), tool.spec()) == {
            "decision": "allow"
        }, allowed
    for asked in (
        dict(READ, server="other"),
        {"server": "docs", "operation": "call", "tool": "search", "arguments": {}},
    ):
        decision = policy.evaluate(await prepare(policy, tool, asked, workspace), tool.spec())
        assert decision["decision"] == "ask", asked


async def test_with_approval_always_a_read_is_asked_each_time(lab):
    workspace, tool = lab
    policy = PolicyState(workspace, "build", "always", HOST)
    action = await prepare(policy, tool, READ, workspace)
    assert LINE not in action["summary"]
    assert policy.evaluate(action, tool.spec())["request"]["scopes"] == ["once"]


@pytest.mark.parametrize("enforcement", [HOST, SANDBOX])
async def test_resources_read_in_trusted_tools_reads_without_a_question(lab, enforcement):
    workspace, tool = lab
    policy = PolicyState(workspace, "build", "auto", enforcement)
    from gearfifth.policy import trusted_grants

    policy.trusted_tools = trusted_grants({"docs": ["resources/read"]}, {"docs": {}})
    assert policy.evaluate(await prepare(policy, tool, READ, workspace), tool.spec()) == {
        "decision": "allow"
    }
    call = {"server": "docs", "operation": "call", "tool": "resources/read", "arguments": {}}
    # Not trusted: asked under Auto; Sandbox mode, which asks nothing, refuses it.
    assert policy.evaluate(await prepare(policy, tool, call, workspace), tool.spec())[
        "decision"
    ] == ("ask" if enforcement == HOST else "deny")


async def test_sandbox_mode_refuses_a_read_it_would_have_to_ask(lab):
    workspace, tool = lab
    policy = PolicyState(workspace, "build", "remember", SANDBOX)
    refused = policy.evaluate(await prepare(policy, tool, READ, workspace), tool.spec())
    assert refused["decision"] == "deny"
    assert refused["error"]["message"].splitlines()[0] == MCP_IN_SANDBOX


CONTENT = r"""
import json, sys
log = open(sys.argv[1], "a")
for line in sys.stdin:
    request = json.loads(line)
    if "id" not in request:
        continue
    method = request["method"]
    log.write(method + "\n"); log.flush()
    if method == "initialize":
        result = {"protocolVersion": "2025-11-25", "capabilities": {"resources": {}}}
    elif method == "resources/list":
        result = {"resources": [{"uri": "notes://a", "name": "a"}, {"uri": "notes://b", "name": "b"}]}
    else:
        result = {"contents": [{"uri": request["params"]["uri"], "text": "notes"}]}
    print(json.dumps({"jsonrpc": "2.0", "id": request["id"], "result": result}), flush=True)
"""


def resource(identifier, operation, uri=None):
    arguments = {"server": "docs", "operation": operation, **({"uri": uri} if uri else {})}
    return tool_reply(identifier, "mcp", arguments)


async def open_session(paths, trusted, replies, user):
    home, workspace, outside = paths
    script, log = outside / "content.py", outside / "content.log"
    script.write_text(CONTENT)
    (home / ".gearfifth").mkdir(exist_ok=True)
    (home / ".gearfifth/config.toml").write_text(
        f"[mcp_servers.docs]\ncommand = {json.dumps(sys.executable)}\n"
        f"args = {json.dumps([str(script), str(log)])}\n"
        + (f"trusted_tools = {json.dumps(trusted)}\n" if trusted else "")
    )
    config = load_config(workspace, home=home)
    config["mode"] = "build"
    provider = ScriptedProvider(replies)
    runtime = await open_runtime(
        config,
        workspace,
        home=home,
        factories=RuntimeFactories(provider=lambda *_a, **_k: provider),
        approver=user,
    )
    return runtime, log


@pytest.mark.parametrize("approval", ["remember", "auto"])
async def test_in_a_session_s_on_a_read_covers_the_next_reads(isolated, approval):  # noqa: F811
    user = User("s")
    replies = [
        resource("l1", "resources"),
        resource("r1", "read", "notes://a"),
        resource("r2", "read", "notes://b"),
        text_reply("Done"),
    ]
    runtime, log = await open_session(isolated, None, replies, user)
    try:
        if approval == "auto":
            await runtime.agent.set_approval("auto")
        await runtime.send("Read the notes")
        assert [asked["action"]["call"]["id"] for asked in user.asked] == ["l1"]
        assert user.asked[0]["action"]["summary"].splitlines()[-1] == LINE
        assert log.read_text().splitlines() == [
            "initialize",
            "resources/list",
            "resources/read",
            "resources/read",
        ]
    finally:
        await runtime.close()


async def test_in_a_session_trusted_tools_reads_without_a_question_on_auto(isolated):  # noqa: F811
    user = User()
    replies = [resource("l1", "resources"), resource("r1", "read", "notes://a"), text_reply("Done")]
    runtime, log = await open_session(isolated, ["resources/read"], replies, user)
    try:
        await runtime.agent.set_approval("auto")
        await runtime.send("Read the notes")
        assert user.asked == []
        assert log.read_text().splitlines()[-1] == "resources/read"
    finally:
        await runtime.close()
    await asyncio.sleep(0)
