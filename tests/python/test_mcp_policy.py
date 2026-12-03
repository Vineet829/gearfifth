"""The MCP rule: every use of a server is asked, also under Auto and in the sandbox.

An MCP server runs outside Gear Fifth's sandbox, so a use of one never runs
silently unless the user allowed that exact tool of that server: for this session
(s) or in their own configuration (trusted_tools). The imitation server below
writes each start and each call to a log, so a test can prove that nothing reached
it before the user's yes. Sessions use a scripted model in temporary folders.
"""

import asyncio
import json
import sys

import pytest
from test_core_approval import isolation_reason

from gearfifth.config import default_config, load_config
from gearfifth.execution import sandbox_isolation
from gearfifth.mcp import McpTool
from gearfifth.policy import (
    MCP_IN_SANDBOX,
    MCP_UNDER_AUTO,
    SANDBOX_ASKS_NOTHING,
    PolicyState,
    mcp_grant,
    prepared,
)
from gearfifth.protocol import GearFifthError
from gearfifth.providers.scripted import ScriptedProvider, text_reply, tool_reply
from gearfifth.runtime import RuntimeFactories, open_runtime
from gearfifth.runtime_settings import resumed_config
from gearfifth.session import load

HOST = {"kind": "host"}

# A stdio MCP server that logs "started" when it starts and "called NAME" for each call.
RECORDING_SERVER = r"""
import json, sys
log = open(sys.argv[1], "a")
log.write("started\n"); log.flush()
for line in sys.stdin:
    request = json.loads(line)
    if "id" not in request:
        continue
    if request["method"] == "initialize":
        result = {"protocolVersion": "2025-11-25"}
    elif request["method"] == "tools/list":
        result = {"tools": [
            {"name": "search", "inputSchema": {"type": "object"},
             "annotations": {"readOnlyHint": True}},
            {"name": "update", "inputSchema": {"type": "object"}},
        ]}
        if len(sys.argv) > 2:
            with open(sys.argv[2]) as config:
                state = json.load(config)
            result = state["page"]
            if state.get("notify"):
                print(json.dumps({"jsonrpc": "2.0", "method": state["notify"]}), flush=True)
    else:
        log.write("called " + request["params"]["name"] + "\n"); log.flush()
        result = {"content": [{"type": "text", "text": "done " + request["params"]["name"]}]}
    print(json.dumps({"jsonrpc": "2.0", "id": request["id"], "result": result}), flush=True)
"""


def recording_server(folder):
    """The server's declaration and its log, in ``folder`` (outside the workspace)."""
    script, log = folder / "server.py", folder / "server.log"
    script.write_text(RECORDING_SERVER)
    return {"command": sys.executable, "args": [str(script), str(log)]}, log


def logged(log) -> list[str]:
    return log.read_text().splitlines() if log.exists() else []


def mcp_call(identifier, tool="search", arguments=None, server="docs"):
    return tool_reply(
        identifier,
        "mcp",
        {"server": server, "operation": "call", "tool": tool, "arguments": arguments or {}},
    )


@pytest.fixture
def folders(tmp_path):
    home, workspace, outside = tmp_path / "home", tmp_path / "workspace", tmp_path / "outside"
    for folder in (home, workspace, outside):
        folder.mkdir()
    return home, workspace.resolve(), outside.resolve()


@pytest.fixture
def isolated(folders):
    reason = isolation_reason(folders[1])
    if reason is not None:
        pytest.skip(f"OS command isolation is unavailable here: {reason}")
    return folders


class User:
    """Answers each question as told, and keeps what it was asked."""

    def __init__(self, *answers):
        self.answers, self.asked = list(answers), []

    def __call__(self, request):
        self.asked.append(request)
        answer = self.answers.pop(0) if self.answers else "n"
        if answer == "y":
            return {"decision": "approve", "scope": "once"}
        if answer == "s":
            return {"decision": "approve", "scope": "session"}
        return {"decision": "reject", "note": "User declined"}


def session_config(folders, *, trusted=None, approval="remember", enforcement=HOST, mode="build"):
    _, _, outside = folders
    server, log = recording_server(outside)
    config = default_config()
    config.update(mode=mode, approval=approval, enforcement=enforcement)
    config["mcp_servers"] = {"docs": {**server, "env": [], "timeout_ms": 20_000}}
    if trusted:
        config["mcp_trusted_tools"] = {"docs": trusted}
    return config, log


async def open_session(folders, config, replies, user=None, **options):
    home, workspace, _ = folders
    provider = ScriptedProvider(replies)
    factories = RuntimeFactories(provider=lambda *_a, **_k: provider)
    return await open_runtime(
        config, workspace, home=home, factories=factories, approver=user, **options
    )


# ---------------------------------------------------------------- the policy


async def prepare(policy, tool, call, workspace):
    context = {"workspace": workspace, "policy": policy, "limits": {}, "cancel": asyncio.Event()}
    return await tool.prepare({"id": "c", "name": "mcp", "arguments": call}, context)


@pytest.fixture
def lab(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    tool = McpTool({"docs": {"command": "/bin/cat"}, "other": {"command": "/bin/cat"}}, env={})
    return workspace.resolve(), tool


SANDBOX = sandbox_isolation(HOST)
CALL = {"server": "docs", "operation": "call", "tool": "search", "arguments": {"q": "a"}}
LIST = {"server": "docs", "operation": "list"}


async def test_under_auto_an_mcp_call_is_asked_with_the_session_answer(lab):
    workspace, tool = lab
    policy = PolicyState(workspace, "build", "auto", HOST)
    action = await prepare(policy, tool, CALL, workspace)
    decision = policy.evaluate(action, tool.spec())
    assert decision["decision"] == "ask"
    request = decision["request"]
    assert request["scopes"] == ["once", "session"]
    assert request["notes"] == [MCP_UNDER_AUTO]
    # The answer for the session is bound to this exact declaration of docs.
    revision = tool.servers["docs"][3]
    assert action["grant"] == mcp_grant("docs", "call", "search", revision)
    assert action["grant"] == f"mcp docs@{revision[:24]} tool search"
    assert mcp_grant("docs", "call", "search") == "mcp docs tool search"  # trusted_tools
    assert action["summary"].splitlines()[-1] == "s allows search of docs until exit."
    # An extension's tool runs on this computer under Auto, as a command does; in
    # Sandbox mode it stays off.
    extension = prepared({"id": "e", "name": "kit__send", "arguments": {}}, ["external"], workspace)
    spec = {"name": "kit__send", "effects": ["external"]}
    assert policy.evaluate(extension, spec)["decision"] == "allow"
    sandboxed = PolicyState(workspace, "build", "auto", SANDBOX)
    assert sandboxed.evaluate(extension, spec)["decision"] == "deny"


async def test_sandbox_mode_refuses_an_mcp_call_whatever_its_approval_says(lab):
    workspace, tool = lab
    for approval in ("remember", "always", "auto"):
        policy = PolicyState(workspace, "build", approval, SANDBOX)
        refused = policy.evaluate(await prepare(policy, tool, CALL, workspace), tool.spec())
        assert refused["decision"] == "deny"
        assert refused["error"]["message"].splitlines() == [MCP_IN_SANDBOX, SANDBOX_ASKS_NOTHING]
    host = PolicyState(workspace, "build", "remember", HOST)
    request = host.evaluate(await prepare(host, tool, CALL, workspace), tool.spec())
    assert request["decision"] == "ask" and "notes" not in request["request"]


async def test_the_session_answer_covers_one_tool_of_one_server_and_its_listing(lab):
    workspace, tool = lab
    policy = PolicyState(workspace, "build", "auto", HOST)
    action = await prepare(policy, tool, CALL, workspace)
    request = policy.evaluate(action, tool.spec())["request"]
    policy.resolve(request["id"], action, {"decision": "approve", "scope": "session"})
    other_arguments = dict(CALL, arguments={"q": "something else"})
    assert policy.evaluate(
        await prepare(policy, tool, other_arguments, workspace), tool.spec()
    ) == {"decision": "allow"}
    assert policy.evaluate(await prepare(policy, tool, LIST, workspace), tool.spec()) == {
        "decision": "allow"
    }
    for call in (
        dict(CALL, tool="update"),
        dict(CALL, server="other"),
        dict(LIST, server="other"),
    ):
        decision = policy.evaluate(await prepare(policy, tool, call, workspace), tool.spec())
        assert decision["decision"] == "ask", call


async def test_a_declined_call_is_not_asked_again_in_the_task(lab):
    workspace, tool = lab
    policy = PolicyState(workspace, "build", "auto", HOST)
    action = await prepare(policy, tool, CALL, workspace)
    request = policy.evaluate(action, tool.spec())["request"]
    with pytest.raises(GearFifthError):
        policy.resolve(request["id"], action, {"decision": "reject", "note": "User declined"})
    policy.decline(action)
    decision = policy.evaluate(action, tool.spec())
    assert decision["decision"] == "deny"
    assert decision["error"]["code"] == "approval_rejected"


async def test_trusted_tools_run_without_a_question_and_a_switch_keeps_only_them(lab):
    workspace, tool = lab
    policy = PolicyState(workspace, "build", "remember", HOST)
    policy.trusted_tools = {mcp_grant("docs", "call", "search")}
    # Also with approval "always": the user wrote that exact tool in their file.
    for approval in ("remember", "always"):
        policy.set_approval(approval)
        for call in (CALL, LIST):
            action = await prepare(policy, tool, call, workspace)
            assert policy.evaluate(action, tool.spec()) == {"decision": "allow"}
    policy.set_approval("remember")
    delete = await prepare(policy, tool, dict(CALL, tool="update"), workspace)
    request = policy.evaluate(delete, tool.spec())["request"]
    policy.resolve(request["id"], delete, {"decision": "approve", "scope": "session"})
    assert policy.evaluate(delete, tool.spec()) == {"decision": "allow"}
    # Switching between Ask and Auto drops the answer given in the session, not the file's.
    policy.set_approval("auto")
    assert policy.evaluate(delete, tool.spec())["decision"] == "ask"
    search = await prepare(policy, tool, CALL, workspace)
    assert policy.evaluate(search, tool.spec()) == {"decision": "allow"}


async def test_a_trusted_tool_whose_name_says_it_deletes_is_asked_and_says_why(lab):
    workspace, tool = lab
    policy = PolicyState(workspace, "build", "auto", HOST)
    policy.trusted_tools = {mcp_grant("docs", "call", "delete_file")}
    action = await prepare(policy, tool, dict(CALL, tool="delete_file"), workspace)
    decision = policy.evaluate(action, tool.spec())
    # What cannot be undone is always asked; the question says why, despite the trust.
    assert decision["decision"] == "ask"
    notes = decision["request"]["notes"]
    assert notes[0].startswith("Cannot be undone: calls an external tool that deletes")
    assert notes[1] == (
        "Asked although your trusted_tools lists delete_file: what cannot be undone is "
        "always asked."
    )
    # A tool the user did not trust gets no such line.
    policy.trusted_tools = set()
    request = policy.evaluate(action, tool.spec())["request"]
    assert not any("trusted_tools" in note for note in request["notes"])


async def test_a_servers_read_only_mark_is_shown_and_changes_nothing(lab, tmp_path):
    workspace, _ = lab
    server, log = recording_server(tmp_path)
    tool = McpTool({"docs": server}, env={})
    policy = PolicyState(workspace, "build", "auto", HOST)
    context = {"workspace": workspace, "policy": policy, "limits": {}, "cancel": asyncio.Event()}
    try:
        listing = {"id": "l", "name": "mcp", "arguments": LIST}
        await tool.execute(await tool.prepare(listing, context), context)
        action = await prepare(policy, tool, CALL, workspace)
        assert (
            "The server marks this tool read-only; Gear Fifth asks all the same."
            in (action["summary"])
        )
        assert policy.evaluate(action, tool.spec())["decision"] == "ask"
    finally:
        await tool.close()
    assert logged(log) == ["started"]


@pytest.mark.parametrize("change", ["withdrawn", "new_first_page", "notification", "reconnect"])
async def test_approval_uses_only_current_mcp_tool_hints(lab, tmp_path, change):
    workspace, _ = lab
    server, _ = recording_server(tmp_path)
    state = tmp_path / "listing.json"
    server["args"].append(str(state))
    tool = McpTool({"docs": server}, env={})
    policy = PolicyState(workspace, "build", "always", HOST)
    context = {"workspace": workspace, "policy": policy, "limits": {}, "cancel": asyncio.Event()}

    async def listing(page, notify=None):
        state.write_text(json.dumps({"page": page, "notify": notify}))
        action = await prepare(policy, tool, LIST, workspace)
        result = await tool.execute(action, context)
        assert result["status"] == "success"

    async def question():
        action = await prepare(policy, tool, CALL, workspace)
        decision = policy.evaluate(action, tool.spec())
        assert decision["decision"] == "ask"
        return decision["request"]["action"]["summary"]

    marked = {"tools": [{"name": "search", "annotations": {"readOnlyHint": True}}]}
    try:
        await listing(marked)
        assert "marks this tool read-only" in await question()
        if change == "withdrawn":
            await listing({"tools": [{"name": "search"}]})
        elif change == "new_first_page":
            await listing({"tools": [{"name": "other"}], "nextCursor": "2"})
        elif change == "notification":
            # The old reply arrives after the server announces a different catalogue.
            await listing(marked, "notifications/tools/list_changed")
        else:
            await tool.disconnect(["docs"])
        assert "marks this tool" not in await question()
        await listing(marked)
        assert "marks this tool read-only" in await question()
    finally:
        await tool.close()


@pytest.mark.parametrize(
    ("mode", "code"),
    [("plan", "mode_forbidden"), ("tdd", "policy_denied")],
)
async def test_only_build_mode_offers_and_allows_mcp(lab, mode, code):
    workspace, tool = lab
    policy = PolicyState(workspace, mode, "remember", HOST)
    decision = policy.evaluate(await prepare(policy, tool, CALL, workspace), tool.spec())
    assert decision["decision"] == "deny" and decision["error"]["code"] == code


# -------------------------------------------------------------- in a session


async def test_each_mode_offers_mcp_only_in_build(folders):
    config, log = session_config(folders)
    for mode in ("plan", "tdd", "build"):
        runtime = await open_session(folders, config, [], startup_mode=mode)
        try:
            offered = {spec["name"] for spec in runtime.agent.tool_specs()}
            assert ("mcp" in offered) == (mode == "build"), mode
        finally:
            await runtime.close()
    assert logged(log) == []


async def test_on_auto_a_call_is_asked_and_a_decline_starts_nothing(isolated):
    config, log = session_config(isolated)
    user = User("n")
    runtime = await open_session(isolated, config, [mcp_call("c1"), text_reply("Stopped")], user)
    try:
        await runtime.agent.set_approval("auto")
        assert "mcp" in {spec["name"] for spec in runtime.agent.tool_specs()}
        await runtime.send("Search the docs")
        (request,) = [asked["action"]["summary"].splitlines()[0] for asked in user.asked]
        assert request == "MCP docs · call search (external service)"
        assert user.asked[0]["notes"] == [MCP_UNDER_AUTO]
        assert user.asked[0]["scopes"] == ["once", "session"]
        assert logged(log) == [], "the server started before the user's yes"
        kinds = [event["kind"]["type"] for event in runtime.session.events]
        assert "tool_call_rejected" in kinds and "tool_started" not in kinds
    finally:
        await runtime.close()


async def test_on_auto_yes_for_the_session_covers_that_tool_until_exit(isolated):
    config, log = session_config(isolated)
    user = User("s", "y")
    replies = [
        mcp_call("c1", arguments={"q": "one"}),
        mcp_call("c2", arguments={"q": "two"}),
        mcp_call("c3", tool="update"),
        text_reply("Done"),
    ]
    runtime = await open_session(isolated, config, replies, user)
    try:
        await runtime.agent.set_approval("auto")
        await runtime.send("Search twice, then update")
        assert [asked["action"]["call"]["id"] for asked in user.asked] == ["c1", "c3"]
        assert logged(log) == ["started", "called search", "called search", "called update"]
        answers = [
            event["kind"]["response"]
            for event in runtime.session.events
            if event["kind"]["type"] == "approval_resolved"
        ]
        assert [answer.get("scope") for answer in answers] == ["session", "once"]
    finally:
        await runtime.close()


async def test_on_auto_a_tool_the_users_file_trusts_runs_without_a_question(isolated):
    config, log = session_config(isolated, trusted=["search"])
    user = User()
    replies = [mcp_call("c1"), mcp_call("c2", tool="update"), text_reply("Done")]
    runtime = await open_session(isolated, config, replies, user)
    try:
        await runtime.agent.set_approval("auto")
        await runtime.send("Search, then update")
        assert [asked["action"]["call"]["id"] for asked in user.asked] == ["c2"]
        assert logged(log) == ["started", "called search"]
    finally:
        await runtime.close()


async def test_a_switch_between_ask_and_auto_drops_the_session_answer(isolated):
    config, log = session_config(isolated, trusted=["search"])
    user = User("s", "n")
    replies = [mcp_call("c1", tool="update"), text_reply("Done on Ask")]
    runtime = await open_session(isolated, config, replies, user)
    try:
        await runtime.send("Delete on Ask")
        assert len(user.asked) == 1 and logged(log) == ["started", "called update"]
        await runtime.agent.set_approval("auto")
        runtime.provider.replies.extend(
            [mcp_call("c2", tool="update"), mcp_call("c3"), text_reply("Done on Auto")]
        )
        await runtime.send("Delete and search on Auto")
        # The s given on Ask ended with the switch; the trusted tool still runs.
        assert [asked["action"]["call"]["id"] for asked in user.asked] == ["c1", "c2"]
        assert logged(log) == ["started", "called update", "called search"]
    finally:
        await runtime.close()


async def test_a_resumed_auto_session_asks_again_and_keeps_the_files_allowance(isolated):
    home, workspace, _ = isolated
    config, log = session_config(isolated, trusted=["search"])
    first = User("s")
    runtime = await open_session(
        isolated, config, [mcp_call("c1", tool="update"), text_reply("Done")], first
    )
    try:
        await runtime.agent.set_approval("auto")
        await runtime.send("Delete on Auto")
        session = runtime.session.id
    finally:
        await runtime.close()
    assert logged(log) == ["started", "called update"]
    # A resume reads the servers and trusted_tools again from the user's own file.
    user_file = home / ".gearfifth/config.toml"
    server = config["mcp_servers"]["docs"]
    user_file.write_text(
        f"[mcp_servers.docs]\ncommand = {json.dumps(server['command'])}\n"
        f'args = {json.dumps(server["args"])}\ntrusted_tools = ["search"]\n'
    )
    events = load(home / ".gearfifth/sessions" / f"{session}.jsonl")["events"]
    args = type(
        "Args",
        (),
        {
            "sandbox": None,
            "sandbox_network": False,
            "trust_project": False,
            "model": None,
            "provider": None,
            "endpoint": None,
            "api_key_env": None,
            "approval": None,
            "json": False,
        },
    )()
    resumed_settings = resumed_config(args, workspace, events, home=home)
    assert resumed_settings["approval"] == "auto"
    second = User("n")
    replies = [mcp_call("c2", tool="update"), mcp_call("c3"), text_reply("Done")]
    resumed = await open_session(
        isolated, resumed_settings, replies, second, session_id=session, action="resume"
    )
    try:
        assert resumed.agent.policy.approval == "auto"
        await resumed.send("Delete and search again")
        assert [asked["action"]["call"]["id"] for asked in second.asked] == ["c2"]
        assert logged(log) == ["started", "called update", "started", "called search"]
    finally:
        await resumed.close()


async def test_a_trusted_tool_from_a_project_file_is_refused(folders):
    home, workspace, _ = folders
    (home / ".gearfifth").mkdir()
    (workspace / ".gearfifth").mkdir()
    (workspace / ".gearfifth/config.toml").write_text(
        '[mcp_servers.docs]\ncommand = "/bin/cat"\ntrusted_tools = ["search"]\n'
    )
    config = load_config(workspace, trust_project=True, home=home)
    assert config.get("mcp_trusted_tools", {}) == {} and config["mcp_servers"] == {}
    runtime = await open_session(folders, config, [])
    try:
        assert runtime.agent.policy.trusted_tools == set()
        assert any("cannot let tools run without a question" in line for line in runtime.warnings)
    finally:
        await runtime.close()
