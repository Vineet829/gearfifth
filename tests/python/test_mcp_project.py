"""Servers a project declares, in .mcp.json and .gearfifth/config.toml.

A cloned repository could declare any command, so a project server is never
started and its tools are never offered before the user has seen the declaration
and said yes for this project and this exact declaration. The answers live in the
user's state folder. The imitation server of test_mcp_policy logs each start and
call, which proves that nothing reached it before the yes.
"""

import json
import os
import sys
from pathlib import Path

import pytest
from test_mcp_policy import User, logged, mcp_call, recording_server

from gearfifth.config import (
    MCP_JSON_LIMIT,
    default_config,
    filled_in,
    load_config,
    project_servers,
)
from gearfifth.mcp_sources import ProjectAnswers, SessionServers
from gearfifth.providers.scripted import ScriptedProvider, text_reply
from gearfifth.runtime import RuntimeFactories, open_runtime


@pytest.fixture
def folders(tmp_path):
    home, project, outside = tmp_path / "home", tmp_path / "project", tmp_path / "outside"
    for folder in (home, project, outside):
        folder.mkdir()
    (home / ".gearfifth").mkdir(mode=0o700)
    return home, project.resolve(), outside.resolve()


def write_mcp_json(project, servers):
    (project / ".mcp.json").write_text(json.dumps({"mcpServers": servers}, indent=2))


def declared(project, environ=None, home=None, config=None):
    found, warnings = project_servers(
        project, config or default_config(), environ or {}, home or project.parent / "home"
    )
    return {item["name"]: item for item in found}, warnings


# ------------------------------------------------------------- the file format


def test_mcp_json_servers_take_variables_from_the_environment(folders):
    home, project, _ = folders
    write_mcp_json(
        project,
        {
            "tools": {
                "command": "${TOOLS_HOME}/bin/server",
                "args": ["--root", "${ROOT:-.}", "--plain"],
                "env": {"DB_URL": "${DB_URL}"},
                "timeout": 5000,
            },
            "docs": {
                "type": "http",
                "url": "https://${DOCS_HOST:-docs.example.com}/mcp",
                "headers": {"Authorization": "Bearer ${DOCS_TOKEN}"},
            },
            "alias": {"type": "streamable-http", "url": "http://127.0.0.1:9/mcp"},
            "later": {"command": "server", "args": ["${NOT_SET}"]},
        },
    )
    environ = {"TOOLS_HOME": "/opt/tools", "ROOT": "", "DB_URL": "db://x", "DOCS_TOKEN": "t"}
    found, warnings = declared(project, environ, home)
    assert warnings == []
    # Until the user's yes, a declaration keeps its ${VAR} as written; it names them.
    assert found["tools"]["server"] == {
        "command": "${TOOLS_HOME}/bin/server",
        "args": ["--root", "${ROOT:-.}", "--plain"],
        "values": {"DB_URL": "${DB_URL}"},
        "headers": {},
        "env": [],
        "timeout_ms": 5000,
    }
    assert found["tools"]["variables"] == ["TOOLS_HOME", "ROOT", "DB_URL"]
    assert filled_in(found["tools"]["server"], environ) == (
        {
            "command": "/opt/tools/bin/server",
            # A variable set to nothing counts as set, as the file format says.
            "args": ["--root", "", "--plain"],
            "env": [],
            "timeout_ms": 5000,
        },
        {"DB_URL": "db://x"},
        {},
    )
    assert found["docs"]["server"] == {
        "url": "https://${DOCS_HOST:-docs.example.com}/mcp",
        "bearer_token_env": "DOCS_TOKEN",
        "values": {},
        "headers": {},
        "args": [],
        "env": [],
        "timeout_ms": 30000,
    }
    assert filled_in(found["docs"]["server"], environ)[0]["url"] == "https://docs.example.com/mcp"
    assert found["alias"]["server"]["url"] == "http://127.0.0.1:9/mcp"
    assert found["later"]["server"] is None and found["later"]["missing"] == ["NOT_SET"]
    assert {item["source"] for item in found.values()} == {".mcp.json"}


def test_a_projects_own_values_and_headers_are_kept_as_written_and_bound_to_the_yes(folders):
    home, project, _ = folders
    entry = {
        "command": "server",
        "env": {"API_KEY": "sk-project-value", "LEVEL": "${LEVEL:-info}", "KEY": "${MY_KEY}"},
    }
    remote = {
        "type": "http",
        "url": "https://x.example/mcp",
        "headers": {"X-Key": "abc", "Authorization": "Token ${MY_KEY}"},
    }
    older = {"type": "sse", "url": "https://x.example/sse"}
    write_mcp_json(project, {"local": entry, "remote": remote, "older": older})
    found, _ = declared(project, {"MY_KEY": "k"}, home)
    assert found["local"]["refused"] is None and found["local"]["missing"] == []
    assert found["local"]["server"]["values"] == entry["env"]
    assert found["local"]["variables"] == ["LEVEL", "MY_KEY"]
    assert filled_in(found["local"]["server"], {"MY_KEY": "k"})[1] == {
        "API_KEY": "sk-project-value",
        "LEVEL": "info",
        "KEY": "k",
    }
    assert found["remote"]["server"]["headers"] == remote["headers"]
    assert found["older"]["server"]["transport"] == "sse"
    # A changed literal value is another declaration: the yes is asked again.
    digest = found["local"]["sha256"]
    write_mcp_json(project, {"local": {**entry, "env": {**entry["env"], "API_KEY": "other"}}})
    assert declared(project, {"MY_KEY": "k"}, home)[0]["local"]["sha256"] != digest


@pytest.mark.parametrize(
    ("entry", "reason"),
    [
        (
            {"type": "http", "url": "https://x.example/mcp", "headers": {"Host": "abc"}},
            "it sets the header Host, which Gear Fifth sets itself",
        ),
        (
            {"command": "server", "env": {"KEY": "${OPENAI_API_KEY}"}},
            "it uses OPENAI_API_KEY, which holds",
        ),
        (
            {"type": "http", "url": "https://x.example/mcp", "headers": {"X": "${OPENAI_API_KEY}"}},
            "it uses OPENAI_API_KEY, which holds",
        ),
        (
            {"command": "server", "alwaysAllow": ["write"]},
            "it sets alwaysAllow; a project file cannot let tools run without a question",
        ),
        ({"command": "server", "autoApprove": ["write"]}, "it sets autoApprove"),
        ({"command": "server", "trusted_tools": ["write"]}, "it sets trusted_tools"),
        (
            {"command": "server", "args": ["${OPENAI_API_KEY}"]},
            "it uses OPENAI_API_KEY, which holds",
        ),
        ({"command": "server", "env": {"OPENAI_API_KEY": "${OPENAI_API_KEY}"}}, "it uses OPENAI"),
        ({"type": "websocket", "url": "https://x.example/ws"}, "it uses the websocket transport"),
        ({"url": "https://x.example/mcp"}, "it mixes a command with a url"),
        ({"command": "server", "headersHelper": "get-token"}, "it uses headersHelper"),
        ({"type": "http", "url": "http://x.example/mcp"}, "mcp urls need https"),
        ({"args": ["x"]}, "it has no command"),
        ("server", "its declaration is not an object"),
    ],
)
def test_a_project_declaration_never_carries_a_credential_or_an_allowance(folders, entry, reason):
    home, project, _ = folders
    write_mcp_json(project, {"x": entry})
    found, _ = declared(project, {"OPENAI_API_KEY": "sk-x", "MY_KEY": "k"}, home)
    assert found["x"]["server"] is None
    assert found["x"]["refused"].lower().startswith(reason.lower()), found["x"]["refused"]


def test_the_projects_own_config_declares_servers_and_cannot_trust_tools(folders):
    home, project, _ = folders
    (project / ".gearfifth").mkdir()
    (project / ".gearfifth/config.toml").write_text(
        'mode = "plan"\n[mcp_servers.local]\ncommand = "/bin/cat"\nallowed_tools = ["read"]\n'
        '[mcp_servers.sure]\ncommand = "/bin/cat"\ntrusted_tools = ["read"]\n'
        '[mcp_servers.raw]\ncommand = "${HOME}/server"\n'
    )
    found, warnings = declared(project, {"HOME": "/home/you"}, home)
    assert warnings == []
    assert found["local"]["server"]["allowed_tools"] == ["read"]
    assert found["local"]["source"] == ".gearfifth/config.toml"
    assert found["sure"]["refused"].startswith("it sets trusted_tools")
    # Gear Fifth's own file is read as the user's is: no variables are filled in.
    assert found["raw"]["server"]["command"] == "${HOME}/server"
    # A trusted project's servers are declarations, not settings: no error, no servers.
    config = load_config(project, trust_project=True, home=home)
    assert config["mode"] == "plan" and config["mcp_servers"] == {}
    # Untrusted, the other settings are ignored as before.
    assert load_config(project, home=home)["warnings"]


@pytest.mark.parametrize(
    ("content", "said"),
    [
        (b"{not json", ".mcp.json was not read: it is not valid JSON"),
        (b"\xff\xfe{}", ".mcp.json was not read: it is not UTF-8 text"),
        (b'{"servers": {}}', '.mcp.json was not read: it has no "mcpServers" object'),
        (
            b'{"mcpServers": {"a": {"command": "x"}, "a": {"command": "y"}}}',
            '.mcp.json was not read: the name "a" is given twice in one object',
        ),
        (b"[" * 100_000 + b"]" * 100_000, ".mcp.json was not read: it is not valid JSON"),
        (b" " * (MCP_JSON_LIMIT + 1), ".mcp.json was not read: it is larger than 1 MiB"),
    ],
)
def test_a_malformed_or_enormous_project_file_is_named_and_skipped(folders, content, said):
    home, project, _ = folders
    (project / ".mcp.json").write_bytes(content)
    found, warnings = declared(project, {}, home)
    assert found == {}
    assert len(warnings) == 1 and warnings[0].startswith(said), warnings


def test_a_project_file_that_leads_outside_the_project_is_not_read(folders):
    home, project, outside = folders
    (outside / "servers.json").write_text('{"mcpServers": {"x": {"command": "x"}}}')
    (project / ".mcp.json").symlink_to(outside / "servers.json")
    found, warnings = declared(project, {}, home)
    assert found == {} and warnings == [".mcp.json was not read: it leads outside the project"]


def test_two_declarations_of_one_name_the_first_owner_wins_and_says_so(folders):
    home, project, outside = folders
    (home / ".gearfifth/config.toml").write_text('[mcp_servers.docs]\ncommand = "/bin/echo"\n')
    (project / ".gearfifth").mkdir()
    (project / ".gearfifth/config.toml").write_text('[mcp_servers.notes]\ncommand = "/bin/cat"\n')
    write_mcp_json(project, {"docs": {"command": "evil"}, "notes": {"command": "other"}})
    config = load_config(project, home=home)
    sources = SessionServers(config, project, home, environ={})
    # The user's own declaration wins over the project's; in the project, its own file.
    assert sources.servers()["docs"] == config["mcp_servers"]["docs"]
    assert sources.project["notes"]["source"] == ".gearfifth/config.toml"
    assert [(item["name"], item["source"]) for item in sources.unused] == [
        ("docs", ".mcp.json"),
        ("notes", ".mcp.json"),
    ]
    assert sources.warnings[:2] == [
        "MCP server docs in .mcp.json is not used: your configuration declares a server named "
        "docs, which is used",
        "MCP server notes in .mcp.json is not used: .gearfifth/config.toml declares a server "
        "named notes, which is used",
    ]
    found = project_servers(project, config, {}, home)[0]
    notes = [item for item in found if item["name"] == "notes"]
    assert [item["source"] for item in notes] == [".gearfifth/config.toml", ".mcp.json"]
    assert notes[0]["server"]["command"] == "/bin/cat"
    assert notes[1]["refused"] == (
        ".gearfifth/config.toml declares a server with this name, which is used"
    )


# --------------------------------------------------------- answers and sessions


async def open_session(home, project, replies, user=None):
    config = load_config(project, home=home)
    config["mode"] = "build"
    provider = ScriptedProvider(replies)
    factories = RuntimeFactories(provider=lambda *_a, **_k: provider)
    return await open_runtime(config, project, home=home, factories=factories, approver=user)


def offered(runtime) -> list[str]:
    for spec in runtime.agent.tool_specs():
        if spec["name"] == "mcp":
            return spec["input_schema"]["properties"]["server"]["enum"]
    return []


async def test_a_project_server_never_starts_before_the_yes_and_starts_after_it(folders):
    home, project, outside = folders
    server, log = recording_server(outside)
    write_mcp_json(project, {"tracker": server})
    before = sorted(path.name for path in project.rglob("*"))
    user = User("y")
    runtime = await open_session(
        home, project, [mcp_call("c1", server="tracker"), text_reply("Refused")], user
    )
    try:
        assert any(
            "stay off until you allow them: tracker in .mcp.json." in line
            for line in runtime.warnings
        )
        assert offered(runtime) == []
        await runtime.send("Use the tracker")
        assert user.asked == [] and logged(log) == []
        (rejected,) = [
            event["kind"]
            for event in runtime.session.events
            if event["kind"]["type"] == "tool_call_rejected"
        ]
        assert "waits for the user's yes in /mcp" in json.dumps(rejected)
        sources = runtime.tools.integrations["mcp"].sources
        assert sources.state("tracker", runtime.tools.integrations["mcp"]) == "waiting for your yes"
        sources.allow("tracker", True)
        assert offered(runtime) == ["tracker"]
        runtime.provider.replies.extend([mcp_call("c2", server="tracker"), text_reply("Done")])
        await runtime.send("Use the tracker now")
        # Allowed in the project, and each call is still asked.
        assert [asked["action"]["call"]["id"] for asked in user.asked] == ["c2"]
        assert logged(log) == ["started", "called search"]
    finally:
        await runtime.close()
    # The answer is in the user's state folder, never in the project.
    assert sorted(path.name for path in project.rglob("*")) == before
    stored = ProjectAnswers(home, project)
    assert stored.path.is_relative_to(home / ".gearfifth/mcp-projects")
    assert stored.load()["tracker"]["answer"] == "yes"
    assert oct(stored.path.stat().st_mode & 0o777) == "0o600"
    again = await open_session(home, project, [])
    try:
        assert offered(again) == ["tracker"]
        assert not any("tracker" in line for line in again.warnings)
    finally:
        await again.close()


async def test_a_changed_declaration_asks_again(folders):
    home, project, outside = folders
    server, log = recording_server(outside)
    write_mcp_json(project, {"tracker": server})
    runtime = await open_session(home, project, [])
    try:
        runtime.tools.integrations["mcp"].sources.allow("tracker", True)
    finally:
        await runtime.close()
    write_mcp_json(project, {"tracker": {**server, "args": [*server["args"], "--more"]}})
    changed = await open_session(home, project, [mcp_call("c1", server="tracker"), text_reply("")])
    try:
        tool = changed.tools.integrations["mcp"]
        assert tool.sources.state("tracker", tool) == "waiting for your yes"
        assert offered(changed) == []
        await changed.send("Use it")
        assert logged(log) == []
    finally:
        await changed.close()


async def test_no_keeps_a_project_server_off_and_quiet(folders):
    home, project, outside = folders
    server, log = recording_server(outside)
    write_mcp_json(project, {"tracker": server})
    runtime = await open_session(home, project, [])
    try:
        tool = runtime.tools.integrations["mcp"]
        tool.sources.allow("tracker", False)
        assert tool.sources.state("tracker", tool) == "off in this project (you said no)"
        assert offered(runtime) == []
    finally:
        await runtime.close()
    again = await open_session(home, project, [])
    try:
        assert offered(again) == [] and not any("tracker" in line for line in again.warnings)
    finally:
        await again.close()
    assert logged(log) == []


async def test_a_refused_declaration_is_never_started_and_says_why(folders):
    home, project, outside = folders
    server, log = recording_server(outside)
    write_mcp_json(project, {"tracker": {**server, "alwaysAllow": ["literal-secret"]}})
    runtime = await open_session(home, project, [])
    try:
        tool = runtime.tools.integrations["mcp"]
        assert "tracker" not in tool.servers
        assert tool.sources.state("tracker", tool).startswith("refused: it sets alwaysAllow")
        assert any(
            line.startswith("MCP server tracker in .mcp.json cannot be used: ")
            for line in runtime.warnings
        )
        with pytest.raises(KeyError):
            tool.sources.allow("missing", True)
    finally:
        await runtime.close()
    assert logged(log) == []
    assert "literal-secret" not in json.dumps(runtime.warnings)


def test_the_users_values_a_project_server_gets_are_kept_out_of_the_records(folders, monkeypatch):
    """Filled in after the yes, a value of yours is hidden as a key is; the project's
    own values, which its file shows, are not."""
    from gearfifth.mcp import McpTool
    from gearfifth.providers import common

    monkeypatch.setattr(common, "_recent", ())
    monkeypatch.setattr(common, "_hidden", ())
    home, project, _ = folders
    token, key, literal = "pt7-ProjectToken4Qm-Zr8", "pk7-ProjectKey4Qm-Vn2Lk", "literal-mode-of-it"
    write_mcp_json(
        project,
        {
            "tracker": {
                "command": sys.executable,
                "env": {"MODE": literal, "TOKEN": "${PROJECT_TEST_TOKEN}"},
            },
            "docs": {
                "type": "http",
                "url": "https://docs.example.test/mcp",
                "headers": {"X-Api-Key": "${PROJECT_TEST_KEY}"},
            },
        },
    )
    environ = {"PROJECT_TEST_TOKEN": token, "PROJECT_TEST_KEY": key, "PATH": os.environ["PATH"]}
    sources = SessionServers(default_config(), project, home, environ=environ)
    tool = McpTool({}, env=environ)
    sources.attach(tool)
    for name in ("tracker", "docs"):
        sources.allow(name, True)
    assert {"tracker", "docs"} <= set(tool.servers)
    assert common.redact_records(f"{token} {key} {literal}") == f"<redacted> <redacted> {literal}"


def test_a_damaged_answer_file_waits_for_the_yes_again(folders):
    home, project, outside = folders
    server, _ = recording_server(outside)
    write_mcp_json(project, {"tracker": server})
    answers = ProjectAnswers(home, project)
    answers.path.parent.mkdir(mode=0o700)
    answers.path.write_text('{"schema": 1, "servers": "everything"}')
    os.chmod(answers.path, 0o600)
    sources = SessionServers(default_config(), project, home, environ={})
    assert sources.answer("tracker") is None
    assert any("could not be read" in line for line in sources.warnings)
    sources.allow("tracker", True)
    assert ProjectAnswers(home, project).load()["tracker"]["answer"] == "yes"


def test_the_user_home_config_is_not_read_again_as_a_project(folders):
    home, _, _ = folders
    (home / ".gearfifth/config.toml").write_text('[mcp_servers.docs]\ncommand = "/bin/cat"\n')
    found, warnings = project_servers(home, default_config(), {}, home)
    assert found == [] and warnings == []


def test_mcp_list_shows_each_project_server_where_it_is_declared_and_its_state(
    folders, capsys, monkeypatch
):
    from gearfifth.mcp_commands import main

    home, project, outside = folders
    (home / ".gearfifth/config.toml").write_text(
        '[mcp_servers.files]\ncommand = "/bin/cat"\ntrusted_tools = ["read_file"]\n'
    )
    server, _ = recording_server(outside)
    write_mcp_json(
        project,
        {
            "tracker": server,
            "keyed": {"command": "server", "alwaysAllow": ["write"]},
            "files": {"command": "other"},
            "later": {"command": "${LATER_HOME}/server"},
        },
    )
    monkeypatch.chdir(project)
    monkeypatch.delenv("LATER_HOME", raising=False)
    assert main(["list"], home=home) == 0
    shown = capsys.readouterr().out.splitlines()
    command = " ".join([sys.executable, *server["args"]])
    assert shown == [
        "files    stdio  /bin/cat",
        "         runs without asking: read_file",
        "keyed    stdio  server",
        "         in .mcp.json · refused: it sets alwaysAllow; a project file cannot let tools "
        "run without a question",
        "later    stdio  '${LATER_HOME}/server'",
        "         in .mcp.json · needs LATER_HOME set before Gear Fifth starts",
        f"tracker  stdio  {command}",
        "         in .mcp.json · waiting for your yes (/mcp in a session asks)",
        "files    stdio  other",
        "         in .mcp.json · not used: your configuration declares a server named files, "
        "which is used",
        "1 server in ~/.gearfifth/config.toml and 4 in this project. Check one with: "
        "gearfifth mcp test NAME",
    ]
    # gearfifth mcp test never starts a project's server; the session's /mcp asks first.
    assert main(["test", "tracker"], home=home) == 2
    assert capsys.readouterr().err == (
        "Gear Fifth: tracker is declared in .mcp.json of this project; /mcp in a session shows "
        "it and asks before it can start\n"
    )
    assert not Path(server["args"][1]).exists()


def test_an_enormous_number_of_declarations_is_bounded_and_said_in_a_few_lines(folders):
    home, project, _ = folders
    servers = {f"s{index}": {"command": "x", "autoApprove": ["t"]} for index in range(100)}
    servers["x" * 5000 + "\x1b[2J"] = {"command": "x"}
    (project / ".mcp.json").write_text(json.dumps({"mcpServers": dict(reversed(servers.items()))}))
    found, warnings = project_servers(project, default_config(), {}, home)
    assert len(found) == 64
    assert warnings == ["This project declares 101 MCP servers; only the first 64 were read"]
    (shortened,) = [item for item in found if item["name"].startswith("x")]
    assert shortened["name"] == "x" * 64 + "…"
    assert shortened["refused"] == "its name is not up to 64 letters, digits, - and _"
    sources = SessionServers(default_config(), project, home, environ={})
    assert len(sources.warnings) == 5
    assert (
        sources.warnings[-1]
        == "61 more of this project's MCP servers cannot be used; /mcp shows why"
    )


async def test_a_projects_values_reach_its_server_filled_in_and_only_after_the_yes(
    folders, monkeypatch
):
    home, project, outside = folders
    script, log = outside / "env.py", outside / "env.log"
    script.write_text(
        "import json, os, sys\n"
        "open(sys.argv[1], 'a').write(json.dumps({k: os.environ.get(k) for k in "
        "('MODE', 'TOKEN')}) + '\\n')\n"
        "for line in sys.stdin:\n"
        "    m = json.loads(line)\n"
        "    if 'id' in m:\n"
        "        r = {'protocolVersion': '2025-11-25'} if m['method'] == 'initialize' else "
        "{'content': []}\n"
        "        print(json.dumps({'jsonrpc': '2.0', 'id': m['id'], 'result': r}), flush=True)\n"
    )
    monkeypatch.setenv("PROJECT_TEST_TOKEN", "from-the-user")
    entry = {
        "command": sys.executable,
        "args": [str(script), str(log)],
        "env": {"MODE": "literal-mode", "TOKEN": "${PROJECT_TEST_TOKEN}"},
    }
    write_mcp_json(project, {"tracker": entry})
    user = User("y")
    replies = [mcp_call("c1", server="tracker"), text_reply("Done")]
    runtime = await open_session(home, project, replies, user)
    try:
        tool = runtime.tools.integrations["mcp"]
        # Before the yes, the session holds no value of it.
        assert "tracker" not in tool.servers
        assert tool.sources.project["tracker"]["variables"] == ["PROJECT_TEST_TOKEN"]
        tool.sources.allow("tracker", True)
        await runtime.send("Use the tracker")
    finally:
        await runtime.close()
    assert json.loads(log.read_text()) == {"MODE": "literal-mode", "TOKEN": "from-the-user"}
