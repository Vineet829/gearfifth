"""LSP queries keep process lifetime, source authority, and output bounds explicit."""

import asyncio
import copy
import json
import os
import sys
import time

import pytest

import gearfifth.execution as execution
from gearfifth.config import default_config
from gearfifth.core import Agent
from gearfifth.core.tdd import TddState
from gearfifth.execution import Executor
from gearfifth.lsp import validate_servers
from gearfifth.protocol import GearFifthError
from gearfifth.providers.scripted import ScriptedProvider, text_reply, tool_reply
from gearfifth.session import Session
from gearfifth.tools import ToolRegistry
from gearfifth.tools.lsp import LspTool

SERVER = r"""
import json, os, pathlib, sys, time
mode = sys.argv[1]
root = pathlib.Path.cwd()
(root / 'started').write_text(str(os.getpid()))
(root / 'environment.json').write_text(json.dumps({'allowed':os.getenv('ALLOW'), 'hidden':os.getenv('HIDDEN')}))

def send(value):
    raw = json.dumps(value, ensure_ascii=False).encode()
    frame = f'Content-Length: {len(raw)}\r\nContent-Type: application/vscode-jsonrpc; charset=utf-8\r\n\r\n'.encode() + raw
    for cut in (frame[:7], frame[7:21], frame[21:]):
        sys.stdout.buffer.write(cut)
        sys.stdout.buffer.flush()

def diagnostic(message='λ diagnostic'):
    return {'range':{'start':{'line':0,'character':0},'end':{'line':0,'character':2}},'severity':2,'message':message}

def response(request, result):
    send({'jsonrpc':'2.0','id':request['id'],'result':result})

while True:
    fields = {}
    while True:
        line = sys.stdin.buffer.readline()
        if not line: sys.exit(0)
        if line == b'\r\n': break
        key, value = line.decode().split(':', 1)
        fields[key.lower()] = value.strip()
    packet = json.loads(sys.stdin.buffer.read(int(fields['content-length'])))
    with (root / 'wire.jsonl').open('a') as out: out.write(json.dumps(packet) + '\n')
    method = packet.get('method')
    if method is None:
        continue
    if method == 'initialize':
        if mode == 'helper':
            import subprocess
            child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'], start_new_session=True,
                                     close_fds=True, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            (root / 'helper').write_text(str(child.pid))
        if mode == 'oversized':
            sys.stdout.buffer.write(b'Content-Length: 2097153\r\n\r\n'); sys.stdout.buffer.flush()
            continue
        if mode == 'deep':
            # Nested deeper than any Python release's JSON reader goes, under the frame limit.
            raw = b'{"jsonrpc":"2.0","id":%d,"result":' % packet['id'] + b'[' * 500000 + b']' * 500000 + b'}'
            sys.stdout.buffer.write(b'Content-Length: %d\r\n\r\n' % len(raw) + raw); sys.stdout.buffer.flush()
            continue
        if mode == 'bad_json':
            sys.stdout.buffer.write(b'Content-Length: 4\r\n\r\nnope'); sys.stdout.buffer.flush()
            continue
        if mode == 'duplicate_header':
            sys.stdout.buffer.write(b'Content-Length: 2\r\nContent-Length: 2\r\n\r\n{}'); sys.stdout.buffer.flush()
            continue
        if mode == 'truncated':
            sys.stdout.buffer.write(b'Content-Length: 20\r\n\r\n{}'); sys.stdout.buffer.flush(); sys.exit(0)
        if mode == 'wrong_id':
            send({'jsonrpc':'2.0','id':999,'result':{}}); continue
        if mode == 'flood':
            for index in range(1050): send({'jsonrpc':'2.0','method':'window/logMessage','params':{'type':3,'message':'ignored'}})
            continue
        caps = {'textDocumentSync':{'openClose':True,'change':1},'documentSymbolProvider':{},'referencesProvider':{}}
        if not mode.startswith('push'): caps['diagnosticProvider'] = {}
        if mode == 'unsupported': caps = {'textDocumentSync':1}
        if mode == 'encoding': caps['positionEncoding'] = 'utf-8'
        response(packet, {'capabilities':caps})
    elif method == 'textDocument/didOpen':
        document = packet['params']['textDocument']
        if mode == 'push' or mode == 'push_empty':
            send({'jsonrpc':'2.0','method':'textDocument/publishDiagnostics','params':{'uri':document['uri'],'version':0,'diagnostics':[diagnostic('stale')]}})
            send({'jsonrpc':'2.0','method':'textDocument/publishDiagnostics','params':{'uri':document['uri'],'version':1,'diagnostics':[] if mode == 'push_empty' else [diagnostic('current')]}})
    elif method == 'textDocument/documentSymbol':
        (root / 'query_started').write_text('yes')
        if mode == 'hang': continue
        if mode == 'server_requests':
            send({'jsonrpc':'2.0','id':'apply','method':'workspace/applyEdit','params':{'edit':{'changes':{(root/'A.py').as_uri():[]}}}})
            send({'jsonrpc':'2.0','id':'execute','method':'workspace/executeCommand','params':{'command':'touch injected'}})
        if mode == 'mutate': (root / 'A.py').write_text('changed during analysis')
        item = {'name':'Outer','kind':5,'range':diagnostic()['range'],'selectionRange':diagnostic()['range'],
                'children':[{'name':'inner','kind':12,'range':diagnostic()['range'],'selectionRange':diagnostic()['range']}]}
        response(packet, [item])
    elif method == 'textDocument/references':
        uri = packet['params']['textDocument']['uri']
        locations = [{'uri':uri,'range':diagnostic()['range']}]
        if mode == 'locations':
            locations += [{'uri':p,'range':diagnostic()['range']} for p in [(root/'B.py').as_uri(), (root/'.env').as_uri(), (root/'alias.py').as_uri(), (root.parent/'outside.py').as_uri(), 'https://example.org/file']]
        response(packet, locations)
    elif method == 'textDocument/diagnostic':
        response(packet, {'kind':'full','items':[diagnostic(str(index)) for index in range(500)] if mode == 'many' else [diagnostic()]})
    elif method == 'shutdown': response(packet, None)
    elif method == 'exit': sys.exit(0)
"""


@pytest.fixture
def setup(tmp_path):
    work = tmp_path / "work"
    work.mkdir()
    script = tmp_path / "server.py"
    script.write_text(SERVER)
    (work / "A.py").write_text("🙂alpha\nsecond line\n")
    (work / "B.py").write_text("beta\n")
    registry = ToolRegistry(work, {"home": tmp_path, "mode": "build"})

    def create(mode="normal", *, limits=None, settings=None, env=None):
        config = {
            "command": sys.executable,
            "args": [str(script), mode],
            "languages": {".py": "python"},
            "timeout_ms": 1500,
            **(settings or {}),
        }
        tool = LspTool(work, {"python": config}, executor=registry.executor, env=env)
        registry.integrations.pop("lsp", None)
        registry.register(tool)
        context = {
            "workspace": work,
            "mode": "build",
            "approved": True,
            "limits": limits or {},
            "cancel": asyncio.Event(),
        }
        return registry, tool, context

    yield work, create
    registry.executor.close()


def call(operation="symbols", **arguments):
    return {
        "id": "lsp-test",
        "name": "lsp",
        "arguments": {"server": "python", "operation": operation, "path": "A.py", **arguments},
    }


def wire(work):
    return [json.loads(line) for line in (work / "wire.jsonl").read_text().splitlines()]


def assert_stopped(work, tool):
    assert not tool.active
    with pytest.raises(ProcessLookupError):
        os.kill(int((work / "started").read_text()), 0)


@pytest.mark.parametrize(
    "setting",
    [
        {"extra": True},
        {"command": ""},
        {"args": "--stdio"},
        {"env": ["BAD-NAME"]},
        {"env": ["ANTHROPIC_API_KEY"]},
        {"env": ["OPENAI_API_KEY", "LSP_TOKEN"]},
        {"languages": {}},
        {"languages": {"../x": "python"}},
        {"languages": {".py": "../python"}},
        {"timeout_ms": True},
        {"timeout_ms": 0},
        {"initialization_options": []},
    ],
)
def test_server_configuration_is_bounded_and_copied(setting):
    config = {"command": "server", "languages": {".py": "python"}, **setting}
    with pytest.raises(GearFifthError):
        validate_servers({"python": config})
    original = {"python": {"command": "server", "languages": {".py": "python"}}}
    normalized = validate_servers(original)
    normalized["python"]["languages"][".rs"] = "rust"
    assert original == {"python": {"command": "server", "languages": {".py": "python"}}}


async def test_lazy_approval_policy_and_unavailable_server(setup):
    work, create = setup
    registry, tool, context = create()
    assert tool.status()[0]["available"] and not tool.status()[0]["running"]
    action = await registry.prepare(call(), context)
    assert action["effects"] == ["read", "execute"]
    assert not (work / "started").exists()
    denied = await registry.execute(action, {**context, "approved": False})
    assert denied["error"]["code"] == "approval_rejected"
    forbidden = await registry.execute(action, {**context, "mode": "plan"})
    assert forbidden["error"]["code"] == "mode_forbidden"
    with pytest.raises(GearFifthError):
        TddState().before(action)
    assert not (work / "started").exists()
    registry, tool, context = create(settings={"command": "/not/installed/lsp-server"})
    assert tool.status()[0]["available"] is False
    result = await registry.execute(call(), context)
    assert result["error"]["code"] == "lsp_unavailable"
    read = await registry.execute(
        {"id": "read", "name": "read", "arguments": {"path": "A.py"}}, context
    )
    assert read["status"] == "success"


async def test_initialize_reports_the_installed_gearfifth_version(setup, monkeypatch):
    monkeypatch.setattr("gearfifth.lsp.__version__", "9.8.7")
    work, create = setup
    registry, tool, context = create()
    result = await registry.execute(call(), context)
    assert result["status"] == "success", result
    assert wire(work)[0]["params"]["clientInfo"] == {"name": "gearfifth", "version": "9.8.7"}
    assert_stopped(work, tool)


async def test_symbols_initialize_sync_and_graceful_shutdown(setup):
    work, create = setup
    registry, tool, context = create()
    result = await registry.execute(call(), context)
    assert result["status"] == "success", result
    packet = json.loads(result["output"])
    assert [item["name"] for item in packet["items"]] == ["Outer", "inner"]
    assert packet["items"][1]["container"] == "Outer"
    assert packet["complete"] and packet["position_encoding"] == "utf-16"
    messages = wire(work)
    assert [message.get("method") for message in messages] == [
        "initialize",
        "initialized",
        "textDocument/didOpen",
        "textDocument/documentSymbol",
        "textDocument/didClose",
        "shutdown",
        "exit",
    ]
    assert messages[0]["params"]["rootUri"] == work.as_uri()
    assert messages[2]["params"]["textDocument"]["text"] == (work / "A.py").read_text()
    assert not registry.reads, (
        "Language queries must not replace explicit read-before-edit authority"
    )
    assert_stopped(work, tool)


@pytest.mark.parametrize(
    "mode,completion,message",
    [
        ("normal", "pull_report", "λ diagnostic"),
        ("push", "first_published_snapshot", "current"),
        ("push_empty", "first_published_snapshot", None),
    ],
)
async def test_pull_and_push_diagnostics_have_explicit_completion(setup, mode, completion, message):
    work, create = setup
    registry, tool, context = create(mode)
    result = await registry.execute(call("diagnostics"), context)
    assert result["status"] == "success", result
    packet = json.loads(result["output"])
    assert packet["completion"] == completion
    assert packet["complete"] == (completion == "pull_report")
    assert [item["message"] for item in packet["items"]] == ([message] if message else [])
    assert_stopped(work, tool)


async def test_references_convert_unicode_position_and_exclude_unsafe_locations(setup):
    work, create = setup
    (work / ".env").write_text("never disclose")
    outside = work.parent / "outside.py"
    outside.write_text("outside")
    (work / "alias.py").symlink_to(outside)
    registry, tool, context = create("locations")
    result = await registry.execute(call("references", line=1, column=3), context)
    assert result["status"] == "success", result
    packet = json.loads(result["output"])
    assert [item["path"] for item in packet["items"]] == ["A.py", "B.py"]
    assert packet["excluded_locations"] == 4 and result["truncated"]
    sent = next(
        message for message in wire(work) if message.get("method") == "textDocument/references"
    )
    assert sent["params"]["position"] == {"line": 0, "character": 3}
    assert_stopped(work, tool)


async def test_private_environment_is_not_recorded_or_implicitly_inherited(setup):
    work, create = setup
    registry, tool, context = create(
        settings={"env": ["ALLOW"]}, env={"ALLOW": "test-secret-value", "HIDDEN": "not-allowed"}
    )
    action = await registry.prepare(call(), context)
    assert "test-secret-value" not in json.dumps(action)
    assert "not-allowed" not in json.dumps(action)
    result = await registry.execute(action, context)
    assert result["status"] == "success", result
    assert json.loads((work / "environment.json").read_text()) == {
        "allowed": "test-secret-value",
        "hidden": None,
    }
    assert_stopped(work, tool)
    with pytest.raises(GearFifthError):
        LspTool(
            work,
            {"x": {"command": "server", "languages": {".py": "python"}, "env": ["MODEL_KEY"]}},
            executor=registry.executor,
            provider_key_env="MODEL_KEY",
        )


def test_language_servers_receive_pass_env_names(setup):
    work, create = setup
    registry, _, _ = create()
    tool = LspTool(
        work,
        {"x": {"command": "server", "languages": {".py": "python"}}},
        executor=registry.executor,
        env={"PATH": "/bin", "JAVA_HOME": "/opt/example-jdk", "UNLISTED": "x"},
        pass_env=("JAVA_HOME",),
    )
    assert tool.servers["x"][1] == {"PATH": "/bin", "JAVA_HOME": "/opt/example-jdk"}


@pytest.mark.parametrize("inside", [False, True])
def test_language_servers_are_not_looked_up_in_gear_fifths_own_environment(
    tmp_path, monkeypatch, inside
):
    """Commands and language servers follow one PATH rule (execution.without_own_environment)."""
    own, tools = tmp_path / "gearfifth/.venv/bin", tmp_path / "tools"
    for program in (own / "ruff", own / "only-own", tools / "ruff"):
        program.parent.mkdir(parents=True, exist_ok=True)
        program.write_text("#!/bin/sh\nexit 0\n")
        program.chmod(0o755)
    monkeypatch.setattr(execution, "own_environment", lambda: own.parent)
    work = own.parent.parent if inside else tmp_path / "work"
    work.mkdir(exist_ok=True)
    servers = {
        name: {"command": name, "languages": {".py": "python"}} for name in ("ruff", "only-own")
    }
    executor = Executor(work)
    tool = LspTool(work, servers, executor=executor, env={"PATH": f"{own}:{tools}"})
    config, env, _, _ = tool.servers["ruff"]
    command = tool._command(config, env)
    assert command["program"] == str((own if inside else tools) / "ruff")
    assert command["env"]["PATH"] == (f"{own}:{tools}" if inside else str(tools))
    available = {row["name"]: row["available"] for row in tool.status()}
    assert available == {"only-own": inside, "ruff": True}
    if not inside:
        config, env, _, _ = tool.servers["only-own"]
        with pytest.raises(GearFifthError, match="executable is unavailable"):
            tool._command(config, env)
    executor.close()


async def test_source_and_execution_changes_require_preparing_again(setup):
    work, create = setup
    registry, tool, context = create()
    action = await registry.prepare(call(), context)
    (work / "A.py").write_text("changed")
    result = await registry.execute(action, context)
    assert result["error"]["code"] == "stale_read"
    assert not (work / "started").exists()
    action = await registry.prepare(call(), context)
    changed = copy.deepcopy(action)
    changed["exec"]["command"]["args"].append("unexpected")
    result = await registry.execute(changed, context)
    assert result["status"] == "failed" and not (work / "started").exists()
    registry, tool, context = create("mutate")
    result = await registry.execute(call(), context)
    assert result["error"]["code"] == "stale_read"
    assert_stopped(work, tool)


async def test_server_cannot_apply_edits_or_request_commands(setup):
    work, create = setup
    original = (work / "A.py").read_bytes()
    registry, tool, context = create("server_requests")
    result = await registry.execute(call(), context)
    assert result["status"] == "success", result
    replies = {message.get("id"): message for message in wire(work) if "method" not in message}
    assert replies["apply"]["result"]["applied"] is False
    assert replies["execute"]["error"]["code"] == -32601
    assert (work / "A.py").read_bytes() == original
    assert not (work / "injected").exists()
    assert_stopped(work, tool)


@pytest.mark.parametrize(
    "mode",
    [
        "oversized",
        "bad_json",
        "duplicate_header",
        "truncated",
        "wrong_id",
        "flood",
        "encoding",
        "deep",
    ],
)
async def test_protocol_failures_are_bounded_and_reap_server(setup, mode):
    work, create = setup
    registry, tool, context = create(mode)
    result = await registry.execute(call(), context)
    assert result["status"] == "failed", result
    assert result["error"]["code"] == "lsp_protocol", result
    assert_stopped(work, tool)


async def test_unsupported_capability_still_shuts_down_cleanly(setup):
    work, create = setup
    registry, tool, context = create("unsupported")
    result = await registry.execute(call(), context)
    assert result["error"]["code"] == "lsp_unsupported"
    assert [message.get("method") for message in wire(work)][-2:] == ["shutdown", "exit"]
    assert_stopped(work, tool)


async def test_output_budget_retains_valid_json_and_explicit_omissions(setup):
    work, create = setup
    registry, tool, context = create("many", limits={"tool_output_max_bytes": 900})
    result = await registry.execute(call("diagnostics", max_results=500), context)
    assert result["status"] == "success", result
    packet = json.loads(result["output"])
    assert result["truncated"] and len(result["output"].encode()) <= 900
    assert packet["omitted"] + len(packet["items"]) == 500
    assert_stopped(work, tool)


async def test_silent_push_is_timeout_not_a_clean_diagnostic_report(setup):
    work, create = setup
    registry, tool, context = create("push_silent", settings={"timeout_ms": 150})
    result = await registry.execute(call("diagnostics"), context)
    assert result["status"] == "failed" and result["error"]["code"] == "timeout"
    assert_stopped(work, tool)


async def test_cancellation_after_query_reaps_process_before_return(setup):
    work, create = setup
    registry, tool, context = create("hang")
    pending = asyncio.create_task(registry.execute(call(), context))
    async with asyncio.timeout(2):
        while not (work / "query_started").exists():
            await asyncio.sleep(0.005)
    start = time.monotonic()
    context["cancel"].set()
    result = await asyncio.wait_for(pending, 2)
    assert result["error"]["code"] == "cancelled"
    assert time.monotonic() - start < 1
    assert_stopped(work, tool)


async def test_whole_agent_approves_lsp_and_replays_result_without_usage_claims(setup):
    work, create = setup
    registry, tool, _ = create()
    provider = ScriptedProvider(
        [
            tool_reply("symbols", "lsp", call()["arguments"]),
            text_reply("The document contains Outer and its inner function."),
        ]
    )
    config = default_config()
    config.update(mode="build", home=str(work.parent))
    emitted = []
    session = Session(work.parent / "sessions")
    agent = Agent(config, work, provider, registry, session, emitted.append, lambda _: True)
    try:
        report = await agent.run_task(
            "Use the configured language server to identify this document's symbols."
        )
        assert report["stop"] == "completed", report
        assert len(provider.requests()) == 2
        assert any(event["kind"]["type"] == "approval_requested" for event in session.events)
        reply = next(
            block
            for message in provider.requests()[1]["messages"]
            for block in message["content"]
            if block["type"] == "tool_result"
        )
        assert not reply["is_error"]
        assert [item["name"] for item in json.loads(reply["output"])["items"]] == ["Outer", "inner"]
        assert_stopped(work, tool)
    finally:
        agent.close()
        session.close()


async def test_direct_task_cancellation_also_reaps_the_language_server(setup):
    work, create = setup
    registry, tool, context = create("hang")
    pending = asyncio.create_task(registry.execute(call(), context))
    async with asyncio.timeout(2):
        while not (work / "query_started").exists():
            await asyncio.sleep(0.005)
    pending.cancel()
    with pytest.raises(asyncio.CancelledError):
        await pending
    assert_stopped(work, tool)


async def test_a_helper_the_server_starts_in_a_new_session_ends_with_the_query(setup):
    work, create = setup
    registry, tool, context = create("helper")
    result = await registry.execute(call(), context)
    assert result["status"] == "success", result
    helper = int((work / "helper").read_text())
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        try:
            os.kill(helper, 0)
        except ProcessLookupError:
            break
        await asyncio.sleep(0.05)
    else:
        os.kill(helper, 9)
        pytest.fail("the server's helper kept running after the query")
    assert_stopped(work, tool)


def test_a_server_name_is_looked_up_only_in_absolute_path_folders(tmp_path, monkeypatch):
    """A relative PATH entry such as ``bin`` would find a program in the project."""
    work, tools = tmp_path / "work", tmp_path / "tools"
    for program in (work / "bin/project-lsp", work / "bin/both-lsp", tools / "both-lsp"):
        program.parent.mkdir(parents=True, exist_ok=True)
        program.write_text("#!/bin/sh\nexit 0\n")
        program.chmod(0o755)
    monkeypatch.chdir(work)
    servers = {
        name: {"command": name, "languages": {".py": "python"}}
        for name in ("project-lsp", "both-lsp")
    }
    executor = Executor(work)
    try:
        tool = LspTool(work, servers, executor=executor, env={"PATH": f"bin::{tools}:./bin"})
        assert {row["name"]: row["available"] for row in tool.status()} == {
            "both-lsp": True,
            "project-lsp": False,
        }
        config, env, _, _ = tool.servers["both-lsp"]
        assert tool._command(config, env)["program"] == str(tools / "both-lsp")
        config, env, _, _ = tool.servers["project-lsp"]
        with pytest.raises(GearFifthError, match="executable is unavailable"):
            tool._command(config, env)
    finally:
        executor.close()


async def test_a_document_that_is_not_utf8_is_refused_in_plain_words(setup):
    work, create = setup
    (work / "A.py").write_bytes("caf\xe9 = 1\n".encode("latin-1"))
    registry, tool, context = create()
    with pytest.raises(GearFifthError) as refused:
        await registry.prepare(call(), context)
    assert refused.value.message == "A.py is not UTF-8 text; a language server query needs UTF-8"
    result = await registry.execute(call(), context)
    assert result["status"] == "failed" and "codec" not in result["output"], result
    assert not (work / "started").exists()


@pytest.mark.parametrize("ending,line,column", [("\r", 1, 7), ("\r\n", 2, 3), ("\n", 2, 3)])
async def test_references_count_every_lsp_line_end(setup, ending, line, column):
    """The line and column are read's, which ends lines at line feeds only; the server
    gets the same place counted its own way, a lone carriage return ending a line."""
    work, create = setup
    (work / "A.py").write_text(ending.join(["one", "two", "three"]) + ending, newline="")
    registry, tool, context = create()
    result = await registry.execute(call("references", line=line, column=column), context)
    assert result["status"] == "success", result
    sent = next(
        message for message in wire(work) if message.get("method") == "textDocument/references"
    )
    assert sent["params"]["position"] == {"line": 1, "character": 2}
    beyond = (1, 16) if ending == "\r" else (1, 5)
    with pytest.raises(GearFifthError, match="beyond the document"):
        await registry.prepare(call("references", line=beyond[0], column=beyond[1]), context)
    assert_stopped(work, tool)


async def test_the_question_shows_the_program_and_its_arguments(setup):
    import shlex

    work, create = setup
    registry, tool, context = create(settings={"args": ["server.py", "normal", "--log", "a b"]})
    action = await registry.prepare(call(), context)
    assert action["summary"].splitlines()[1] == (
        "Start and stop configured executable: "
        + shlex.join([sys.executable, "server.py", "normal", "--log", "a b"])
    )


async def test_the_servers_command_folder_is_removed_once_the_server_has_ended(setup, tmp_path):
    """V1-5: the sandbox's temporary folder for a server's command lasts as long as the
    server: kept while it runs, removed once it has ended."""
    from contextlib import asynccontextmanager

    from gearfifth.lsp import LspClient

    work, _ = setup
    folder = tmp_path / "gearfifth-sandbox-test" / "cmd-server"
    folder.mkdir(parents=True)
    command = {
        "program": sys.executable,
        "args": [str(tmp_path / "server.py"), "normal"],
        "cwd": str(work),
        "env": {"PATH": os.environ.get("PATH", "")},
        "_temporary": str(folder),
    }

    @asynccontextmanager
    async def launch():
        yield command

    client = LspClient(command, work, {}, launch=launch())
    try:
        await client.start()
        assert client.process.returncode is None and folder.is_dir()
    finally:
        await client.close()
    assert not folder.exists()


@pytest.mark.skipif(sys.platform != "darwin", reason="Seatbelt requires macOS")
async def test_finished_queries_in_the_sandbox_leave_no_command_folders(tmp_path):
    """The same through a real Seatbelt session."""
    work = tmp_path / "work"
    work.mkdir()
    (work / "server.py").write_text(SERVER)
    (work / "A.py").write_text("alpha\nsecond line\n")
    sandbox = {"kind": "os", "backend": "seatbelt", "fs": "workspace_write", "network": False}
    registry = ToolRegistry(work, {"home": str(tmp_path), "mode": "build", "enforcement": sandbox})
    config = {
        "command": "/usr/bin/python3",
        "args": [str(work / "server.py"), "normal"],
        "languages": {".py": "python"},
        "timeout_ms": 5000,
    }
    tool = LspTool(work, {"python": config}, executor=registry.executor)
    registry.integrations.pop("lsp", None)
    registry.register(tool)
    try:
        for number in range(3):
            context = {"workspace": work, "mode": "build", "approved": True, "limits": {}}
            result = await registry.execute({**call(), "id": f"q{number}"}, context)
            assert result["status"] == "success", result
            assert list(registry.executor.sandbox.scratch_root.glob("cmd-*")) == []
    finally:
        registry.executor.close()
