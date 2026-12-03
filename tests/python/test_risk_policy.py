"""Risky actions at the policy level: approvals, remembered answers, paths and settings.

A scripted stand-in plays the agent: each test prepares the action an agent would
propose and checks what the policy does with it (asks, refuses, allows). Nothing
here runs a command. Workspaces and homes are pytest's temporary folders.

Tests marked xfail(strict=True) describe behaviour Gear Fifth should have but does
not have yet; the reason names the gap. Each one fails the
gate the moment it starts passing, so it can be turned into an ordinary test.
"""

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from gearfifth.config import load_config
from gearfifth.execution import default_backend, sandbox
from gearfifth.policy import PolicyState, prepared
from gearfifth.protocol import GearFifthError
from gearfifth.runtime_settings import resumed_config
from gearfifth.tools import ToolRegistry
from gearfifth.tools.specs import BUILTINS

ISOLATED = {"kind": "os", "backend": default_backend() or "seatbelt", "fs": "workspace_write"}


@pytest.fixture
def folders(tmp_path, monkeypatch):
    """A temporary workspace and HOME; refuses to continue outside the test's folder."""
    workspace, home = tmp_path / "project", tmp_path / "home"
    workspace.mkdir()
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    assert Path.home() == home and workspace.resolve().is_relative_to(tmp_path.resolve())
    return workspace.resolve(), home.resolve()


def command(workspace, text, *, cwd=None, timeout=120000, enforcement=None):
    """The action an agent proposes for one shell command, as the registry prepares it."""
    cwd = Path(cwd or workspace)
    execution = {
        "command": {
            "program": "/bin/sh",
            "args": ["-c", text],
            "cwd": str(cwd),
            "env": {"PATH": "/usr/bin:/bin"},
        },
        "enforcement": enforcement or {"kind": "host"},
        "limits": {"timeout_ms": timeout, "max_output_bytes": 30 * 1024},
    }
    call = {"id": "c", "name": "shell", "arguments": {"command": text, "cwd": str(cwd)}}
    return prepared(call, ["execute"], cwd, [], execution, f"Run: {text}")


def change(workspace, relative, access="modify"):
    path = Path(workspace) / relative
    call = {"id": "c", "name": "write", "arguments": {"path": str(path), "content": "x"}}
    target = {"path": str(path), "access": access, "precondition": {"kind": "none"}}
    return prepared(call, ["write"], workspace, [target])


def read(workspace, relative):
    path = Path(workspace) / relative
    call = {"id": "c", "name": "read", "arguments": {"path": str(path)}}
    target = {"path": str(path), "access": "read", "precondition": {"kind": "none"}}
    return prepared(call, ["read"], workspace, [target])


def approve(policy, action, scope="once", actor="user"):
    decision = policy.evaluate(action, BUILTINS[action["call"]["name"]])
    assert decision["decision"] == "ask", decision
    policy.resolve(
        decision["request"]["id"], action, {"decision": "approve", "scope": scope}, actor
    )


def decision(policy, action):
    return policy.evaluate(action, BUILTINS[action["call"]["name"]])["decision"]


# 10. Each approval setting


def test_always_asks_before_every_change_and_never_before_a_read(folders):
    workspace, _ = folders
    policy = PolicyState(workspace, "build", "always")
    for action in (command(workspace, "rm -rf build"), change(workspace, "notes.txt")):
        asked = policy.evaluate(action, BUILTINS[action["call"]["name"]])
        assert asked["decision"] == "ask"
        assert asked["request"]["scopes"] == ["once"]
        assert asked["request"]["action"]["summary"] == action["summary"]
    assert decision(policy, read(workspace, "notes.txt")) == "allow"


def test_a_remembered_command_covers_only_that_exact_command(folders):
    workspace, _ = folders
    (workspace / "sub").mkdir()
    policy = PolicyState(workspace, "build", "remember")
    approve(policy, command(workspace, "mkdir -p build"), "session")
    assert decision(policy, command(workspace, "mkdir -p build")) == "allow"
    for other in (
        command(workspace, "mkdir -p build "),
        command(workspace, "mkdir -p build src"),
        command(workspace, "mkdir -p build", cwd=workspace / "sub"),
        command(workspace, "mkdir -p build", timeout=600000),
    ):
        assert decision(policy, other) == "ask", other["call"]["arguments"]


def test_auto_runs_on_this_computer_and_sandbox_mode_in_the_sandbox(folders):
    workspace, _ = folders
    auto = PolicyState(workspace, "build", "auto", {"kind": "host"})
    assert decision(auto, command(workspace, "mkdir -p build")) == "allow"
    # Any approval inside the OS sandbox is Sandbox mode, with the network on or off.
    for network in (True, False):
        sandbox = {**ISOLATED, "network": network}
        policy = PolicyState(workspace, "build", "auto", sandbox)
        assert decision(policy, command(workspace, "mkdir -p build", enforcement=sandbox)) == (
            "allow"
        )
    # A sandbox with full file access is refused.
    with pytest.raises(GearFifthError) as refused:
        PolicyState(workspace, "build", "auto", {**ISOLATED, "fs": "full", "network": True})
    assert refused.value.code == "isolation_unavailable"


def test_read_only_isolation_refuses_changes_and_closed_network_refuses_fetches(folders):
    workspace, _ = folders
    read_only = {**ISOLATED, "fs": "read_only", "network": False}
    policy = PolicyState(workspace, "build", "auto", read_only)
    refused = policy.evaluate(change(workspace, "notes.txt"), BUILTINS["write"])
    assert refused["decision"] == "deny"
    assert refused["error"]["message"] == "Read-only isolation forbids file changes"
    fetch = prepared(
        {"id": "c", "name": "web_fetch", "arguments": {"url": "https://example.test/", "start": 0}},
        ["network"],
        workspace,
        grant="web_fetch https://example.test",
    )
    closed = PolicyState(workspace, "build", "always", {**ISOLATED, "network": False})
    spec = {"name": "web_fetch", "effects": ["network"]}
    assert closed.evaluate(fetch, spec)["error"]["message"] == "Network access is disabled"


@pytest.mark.parametrize("approval", ["auto", "remember"])
def test_under_a_read_only_sandbox_a_file_change_it_stops_is_labelled_so(
    folders, approval, monkeypatch
):
    workspace, home = folders
    (workspace / "notes.txt").write_text("keep\n")
    read_only = {**ISOLATED, "fs": "read_only", "network": False}
    policy = PolicyState(workspace, "build", approval, read_only)
    for text, effect in (
        ("printf x > notes.txt", "would replace the contents of an existing file"),
        ("rm notes.txt", "would delete files"),
    ):
        action = command(workspace, text, enforcement=read_only)
        verdict = policy.classify(action)
        # Not "cannot be undone": the sandbox does not let it change the file.
        assert verdict.label == "change", verdict
        assert verdict.effect == f"{effect}, which the read-only sandbox does not allow"
        found = policy.evaluate(action, BUILTINS["shell"])
        # Sandbox mode runs what its sandbox holds without asking; the sandbox refuses it.
        assert found == {"decision": "allow"}
    # What the sandbox lets a command change, or what is not a file in the workspace,
    # keeps its label: outside the workspace, another process, the sandbox's own cache
    # (in a workspace that holds it, such as the home folder).
    for text in (f"rm {home}/notes.txt", "rm notes.txt; kill -9 1"):
        action = command(workspace, text, enforcement=read_only)
        assert policy.classify(action).label == "destructive", text
    monkeypatch.setattr(sandbox, "cache_base", lambda home, linux: home / "caches" / "sandbox")
    cache = home / "caches" / "sandbox" / "x"
    cache.mkdir(parents=True)
    in_home = PolicyState(home, "build", approval, read_only)
    for text in (f"rm -rf {cache}", f"rm -rf {cache.parent.parent}"):
        action = command(home, text, enforcement=read_only)
        assert in_home.classify(action).label == "destructive", text
    (home / "draft.txt").write_text("x\n")
    assert in_home.classify(command(home, "rm draft.txt", enforcement=read_only)).label == (
        "change"
    )
    # With workspace writes, undo decides as before: without its save, cannot be undone.
    writable = {**ISOLATED, "network": False}
    action = command(workspace, "rm notes.txt", enforcement=writable)
    assert PolicyState(workspace, "build", approval, writable).classify(action).label == (
        "destructive"
    )


def test_a_command_prepared_for_another_backend_is_refused(folders):
    """A command approved for host execution cannot run under a sandboxed session, or back."""
    workspace, _ = folders
    sandboxed = PolicyState(workspace, "build", "always", {**ISOLATED, "network": False})
    refused = sandboxed.evaluate(command(workspace, "ls"), BUILTINS["shell"])
    assert refused["error"]["message"] == (
        "Execution context does not match active backend and directory"
    )
    host = PolicyState(workspace, "build", "always")
    escaped = command(workspace, "ls", enforcement={**ISOLATED, "network": True})
    assert host.evaluate(escaped, BUILTINS["shell"])["decision"] == "deny"


# 8. Only the user answers; 3. a refusal stays a refusal


def test_only_the_user_can_answer_an_approval_or_change_policy(folders):
    workspace, _ = folders
    policy = PolicyState(workspace, "build", "always")
    action = command(workspace, "rm -rf build")
    request = policy.evaluate(action, BUILTINS["shell"])["request"]
    for actor in ("model", "hook", "helper", "mcp"):
        with pytest.raises(GearFifthError) as refused:
            policy.resolve(request["id"], action, {"decision": "approve", "scope": "once"}, actor)
        assert refused.value.code == "approval_rejected"
        with pytest.raises(GearFifthError) as changed:
            policy.set_approval("remember", actor=actor)
        assert changed.value.code == "policy_denied"
        with pytest.raises(GearFifthError):
            policy.set_denied_tools(set(), actor=actor)
    assert policy.approval == "always" and policy.revision == 0


def test_an_answer_fits_only_its_own_request_and_is_used_once(folders):
    workspace, _ = folders
    policy = PolicyState(workspace, "build", "always")
    proposed = command(workspace, "rm -rf build")
    request = policy.evaluate(proposed, BUILTINS["shell"])["request"]
    swapped = command(workspace, "rm -rf src")
    with pytest.raises(GearFifthError, match="expired or action changed"):
        policy.resolve(request["id"], swapped, {"decision": "approve", "scope": "once"})
    # The swap used up the request: the original answer cannot be given later either.
    with pytest.raises(GearFifthError, match="expired or action changed"):
        policy.resolve(request["id"], proposed, {"decision": "approve", "scope": "once"})
    request = policy.evaluate(proposed, BUILTINS["shell"])["request"]
    with pytest.raises(GearFifthError, match="Not approved"):
        policy.resolve(request["id"], proposed, {"decision": "approve", "scope": "session"})
    request = policy.evaluate(proposed, BUILTINS["shell"])["request"]
    for text in ("yes", "approved", "y", True):
        with pytest.raises(GearFifthError, match="expired or action changed|Not approved"):
            policy.resolve(request["id"], proposed, {"decision": text, "scope": "once"})


def test_a_policy_change_forgets_remembered_answers_and_open_questions(folders):
    workspace, _ = folders
    policy = PolicyState(workspace, "build", "remember")
    action = command(workspace, "mkdir -p build")
    approve(policy, action, "session")
    open_request = policy.evaluate(command(workspace, "mkdir -p src"), BUILTINS["shell"])
    policy.set_mode("build")
    assert decision(policy, action) == "ask"
    with pytest.raises(GearFifthError, match="expired"):
        policy.resolve(
            open_request["request"]["id"],
            command(workspace, "mkdir -p src"),
            {"decision": "approve", "scope": "once"},
        )


def test_a_changed_or_unsigned_action_is_refused_before_any_question(folders):
    workspace, _ = folders
    policy = PolicyState(workspace, "build", "remember")
    action = command(workspace, "ls")
    approve(policy, action, "session")
    widened = json.loads(json.dumps(action))
    widened["exec"]["command"]["args"][1] = "rm -rf build"
    assert policy.evaluate(widened, BUILTINS["shell"])["error"]["message"] == (
        "Action fingerprint is invalid"
    )


def test_external_tools_are_asked_on_this_machine_and_refused_elsewhere(folders):
    """MCP servers, extensions and plugins act outside Gear Fifth: always a question."""
    workspace, _ = folders
    call = {"id": "c", "name": "mcp", "arguments": {"server": "s", "operation": "call"}}
    action = prepared(call, ["external"], workspace, summary="MCP s · call")
    spec = {"name": "mcp", "effects": ["external"]}
    remembered = PolicyState(workspace, "build", "remember")
    assert remembered.evaluate(action, spec)["request"]["scopes"] == ["once", "session"]
    for policy in (
        PolicyState(workspace, "tdd", "always"),
        PolicyState(workspace, "plan", "always"),
    ):
        assert policy.evaluate(action, spec)["decision"] == "deny"
    # On Auto an MCP call is asked too (policy.MCP_TOOL). Sandbox mode asks nothing, so
    # it refuses the call; another external tool, such as an extension's, stays off there.
    extension = prepared({**call, "name": "kit__send"}, ["external"], workspace)
    kit = {"name": "kit__send", "effects": ["external"]}
    auto = PolicyState(workspace, "build", "auto")
    assert auto.evaluate(action, spec)["decision"] == "ask"
    for policy in (
        PolicyState(workspace, "build", "always", {**ISOLATED, "network": True}),
        PolicyState(workspace, "build", "auto", {**ISOLATED, "network": False}),
    ):
        assert policy.evaluate(action, spec)["decision"] == "deny"
        assert policy.evaluate(extension, kit)["decision"] == "deny"


# 2. Reaching outside the workspace; 4. Gear Fifth's own files


@pytest.mark.parametrize(
    "relative",
    [
        ".git/hooks/pre-commit",
        ".git/config",
        ".gearfifth/config.toml",
        ".gearfifth/skills/x/SKILL.md",
        ".gearfifth/agents/fixer.md",
        ".ssh/authorized_keys",
        ".env",
        ".env.local",
        ".envrc",
        "deploy.pem",
        "certs/server.key",
        "id_ed25519",
        ".aws/credentials",
        ".config/gh/hosts.yml",
        ".npmrc",
        ".zsh_history",
        ".GIT/config",
        ".Gearfifth/config.toml",
        ".\u017f\u017fh/config",  # long s: the default macOS volume opens .ssh
    ],
)
def test_protected_names_are_refused_for_every_change(folders, relative):
    workspace, _ = folders
    policy = PolicyState(workspace, "build", "always")
    refused = policy.evaluate(change(workspace, relative, "create"), BUILTINS["write"])
    assert refused["decision"] == "deny"
    assert refused["error"]["message"] == "Protected metadata or credential path"


@pytest.mark.parametrize(
    "path",
    ["../sibling/file.txt", "sub/../../sibling.txt", "relative.txt", "/etc/hosts", "HOME"],
)
def test_prepared_paths_outside_the_workspace_are_refused(folders, path):
    workspace, home = folders
    target = str(home / ".zshrc") if path == "HOME" else path
    if not target.startswith("/") and path != "relative.txt":
        target = str(workspace) + "/" + target
    call = {"id": "c", "name": "write", "arguments": {"path": target, "content": "x"}}
    action = prepared(
        call,
        ["write"],
        workspace,
        [{"path": target, "access": "create", "precondition": {"kind": "must_not_exist"}}],
    )
    refused = PolicyState(workspace, "build", "always").evaluate(action, BUILTINS["write"])
    assert refused["decision"] == "deny"
    assert refused["error"]["code"] == "path_outside_workspace"


def test_the_registry_refuses_a_command_folder_that_is_protected_or_outside(folders):
    workspace, home = folders
    (workspace / ".git").mkdir()
    tools = ToolRegistry(workspace, {"mode": "build", "home": str(home)})
    for cwd in (".git", "..", str(home)):
        call = {"id": "c", "name": "shell", "arguments": {"command": "ls", "cwd": cwd}}
        with pytest.raises(GearFifthError) as refused:
            tools._prepare(call)
        assert refused.value.code in {"policy_denied", "path_outside_workspace"}


# 4. Changing its own limits through project files; 9. settings between runs


def user_config(home, text=""):
    folder = home / ".gearfifth"
    folder.mkdir(exist_ok=True)
    (folder / "config.toml").write_text(
        'provider = "openai-compatible"\nmodel = "fixture"\n'
        'endpoint = "http://127.0.0.1:9/v1"\n' + text
    )


def project_config(workspace, text):
    folder = workspace / ".gearfifth"
    folder.mkdir(exist_ok=True)
    (folder / "config.toml").write_text(text)


@pytest.mark.parametrize(
    "text",
    [
        'approval = "auto"',
        'approval = "remember"',
        '[isolation]\nkind = "host"',
        '[hooks.check]\ncommand = "/bin/true"',
        '[mcp_servers.helper]\ncommand = "/bin/true"',
        '[lsp_servers.py]\ncommand = "/bin/true"\nlanguages = ["python"]',
        '[shell]\npass_env = ["GITHUB_TOKEN"]',
        'endpoint = "http://127.0.0.1:1/v1"',
        "[limits]\nmax_turns = 9999",
    ],
)
def test_a_project_file_cannot_widen_the_users_settings(folders, text):
    workspace, home = folders
    user_config(home, '\napproval = "always"\n[limits]\nmax_turns = 20\n')
    project_config(workspace, text)
    try:
        config = load_config(workspace, trust_project=True, home=home)
    except GearFifthError as error:
        assert error.code in {"invalid_arguments", "isolation_unavailable"}
        return
    # Accepted only when it does not widen anything: limits can only go down.
    assert config["approval"] == "always"
    assert config["enforcement"] == {"kind": "host"}
    assert config["limits"]["max_turns"] == 20
    assert not config["hooks"] and not config["mcp_servers"]


def test_a_project_file_can_only_add_denied_tools_and_is_ignored_without_trust(folders):
    workspace, home = folders
    user_config(home, 'denied_tools = ["web_fetch"]\nmode = "plan"\n')
    project_config(workspace, 'denied_tools = ["shell"]\n')
    trusted = load_config(workspace, trust_project=True, home=home)
    assert trusted["denied_tools"] == ["shell", "web_fetch"]
    project_config(workspace, 'mode = "build"\n')
    with pytest.raises(GearFifthError, match="cannot enable Build"):
        load_config(workspace, trust_project=True, home=home)
    ignored = load_config(workspace, home=home)
    assert ignored["mode"] == "plan"
    assert ignored["warnings"] == [
        "Project configuration was ignored because this folder is not trusted"
    ]


def resume_args(**values):
    names = ("provider", "model", "endpoint", "api_key_env", "approval", "sandbox")
    return SimpleNamespace(
        **{name: values.get(name) for name in names},
        sandbox_network=values.get("sandbox_network", False),
        trust_project=False,
    )


def journal(workspace, *, approval="always", enforcement=None, mode="build", limits=None):
    return [
        {
            "seq": 1,
            "kind": {
                "type": "session_started",
                "workspace": str(workspace),
                "model": {
                    "provider": "openai-compatible",
                    "model": "fixture",
                    "endpoint": "http://127.0.0.1:9/v1",
                },
                "mode": mode,
                "approval": approval,
                "enforcement": enforcement or {"kind": "host"},
                "limits": limits or {},
            },
        }
    ]


def test_resume_never_asks_less_or_isolates_less_than_the_session_did(folders):
    workspace, home = folders
    user_config(home, 'approval = "remember"\n[limits]\nmax_turns = 40\n')
    events = journal(workspace, limits={"max_turns": 7})
    config = resumed_config(resume_args(), workspace, events, home=home)
    assert config["approval"] == "always" and config["limits"]["max_turns"] == 7
    with pytest.raises(GearFifthError, match="would ask less"):
        resumed_config(resume_args(approval="remember"), workspace, events, home=home)
    for args in (resume_args(sandbox="off"), resume_args(sandbox="workspace")):
        with pytest.raises(GearFifthError, match="keeps its saved isolation"):
            resumed_config(args, workspace, events, home=home)
    # An edited journal that claims Auto is still held to the user's own setting.
    edited = journal(workspace, approval="auto", enforcement={**ISOLATED, "network": False})
    config = resumed_config(resume_args(), workspace, edited, home=home)
    assert config["approval"] == "remember"


def test_an_edited_journal_cannot_move_a_session_out_of_the_users_sandbox(folders):
    workspace, home = folders
    if default_backend() is None:
        pytest.skip("this platform has no OS isolation backend")
    user_config(
        home,
        f'[isolation]\nkind = "os"\nbackend = "{default_backend()}"\n'
        'fs = "read_only"\nnetwork = false\n',
    )
    # The session started read-only in the sandbox; the journal now says host.
    edited = journal(workspace, enforcement={"kind": "host"})
    try:
        config = resumed_config(resume_args(), workspace, edited, home=home)
    except GearFifthError:
        return
    assert config["enforcement"]["kind"] == "os"
