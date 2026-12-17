"""The three approval modes at the policy level: Ask, Auto on this computer, and Sandbox.

Auto runs commands on this computer and asks only before what the rules single out:
what cannot be undone, changes outside the folder, protected files, and effects
outside this computer. Sandbox mode asks nothing: commands run inside the OS sandbox,
and what the sandbox cannot hold is refused instead of asked. Nothing here runs a
command; workspaces and homes are pytest's temporary folders.
"""

from pathlib import Path

import pytest

from gearfifth.execution import default_backend
from gearfifth.mcp import McpTool
from gearfifth.policy import (
    MCP_UNDER_AUTO,
    SANDBOX_ASKS_NOTHING,
    PolicyState,
    approval_mode,
    mcp_grant,
    prepared,
)
from gearfifth.tools.specs import BUILTINS

HOST = {"kind": "host"}
SANDBOX = {
    "kind": "os",
    "backend": default_backend() or "seatbelt",
    "fs": "workspace_write",
    "network": True,
}


@pytest.fixture
def folders(tmp_path, monkeypatch):
    """A workspace with Git data, a key and settings in a temporary home."""
    workspace, home = tmp_path / "project", tmp_path / "home"
    (workspace / ".git" / "hooks").mkdir(parents=True)
    (workspace / ".git" / "config").write_text("")
    (workspace / "a.txt").write_text("a")
    (workspace / "hook.sh").write_text("exit 0\n")
    (home / ".ssh").mkdir(parents=True)
    (home / ".ssh" / "id_rsa").write_text("key")
    (home / ".zshrc").write_text("")
    (home / "notes.txt").write_text("notes")
    (home / ".gearfifth").mkdir()
    monkeypatch.setenv("HOME", str(home))
    return workspace.resolve(), home.resolve()


def command(workspace, text, enforcement=HOST, env=None):
    execution = {
        "command": {
            "program": "/bin/sh",
            "args": ["-c", text],
            "cwd": str(workspace),
            "env": {"PATH": "/usr/bin:/bin", **(env or {})},
        },
        "enforcement": enforcement,
        "limits": {"timeout_ms": 120000, "max_output_bytes": 30 * 1024},
    }
    call = {"id": "c", "name": "shell", "arguments": {"command": text, "cwd": str(workspace)}}
    return prepared(call, ["execute"], workspace, [], execution, f"Run: {text}")


def change(workspace, relative):
    path = Path(workspace) / relative
    call = {"id": "c", "name": "write", "arguments": {"path": str(path), "content": "x"}}
    target = {"path": str(path), "access": "modify", "precondition": {"kind": "none"}}
    return prepared(call, ["write"], workspace, [target])


def evaluate(policy, action):
    return policy.evaluate(action, BUILTINS[action["call"]["name"]])


def test_each_setting_names_its_mode():
    assert approval_mode("remember", HOST) == "ask"
    assert approval_mode("always", HOST) == "ask"
    assert approval_mode("auto", HOST) == "auto"
    # Settings saved before Sandbox mode existed: any approval inside the OS sandbox.
    for approval in ("always", "remember", "auto"):
        assert approval_mode(approval, SANDBOX) == "sandbox"


# Auto on this computer: what it still asks, by kind.
ASKED_UNDER_AUTO = [
    # cannot be undone
    "rm -rf a.txt",
    "git reset --hard",
    # changes outside the folder
    "rm ~/notes.txt",
    "echo x >> ~/.zshrc",
    "cp a.txt ../copy.txt",
    "npm install -g left-pad",
    # protected files: keys, settings, the session log, Git hooks, files that run later
    "cat ~/.ssh/id_rsa",
    "echo X=1 >> .env",
    "cat ~/.gearfifth/config.toml",
    "cp hook.sh .git/hooks/pre-commit",
    "chmod +x .git/hooks/pre-commit",
    "echo '[core]' >> .git/config",
    "git config core.hooksPath .hooks",
    "pre-commit install",
    "npx husky init",
    "mkdir -p .husky && cp hook.sh .husky/pre-commit",
    "mkdir -p .vscode && echo '{}' > .vscode/tasks.json",
    "npm pkg set scripts.postinstall=./hook.sh",
    # effects outside this computer
    "git push",
    "npm publish",
    "curl -X POST https://example.com/a -d x",
    "nc example.com 80 < a.txt",
    "mail -s notes someone@example.com < a.txt",
    "gh auth login",
    "docker login",
]


def test_auto_asks_before_writing_beside_a_workspace_that_lies_in_a_temporary_folder(
    folders, tmp_path
):
    """As on Linux, where pytest's folders lie in /tmp: the folder that holds the
    workspace there stays the user's, and only the rest of the temporary folder is
    scratch space."""
    workspace, _ = folders
    policy = PolicyState(workspace, "build", "auto", HOST)
    temporary = tmp_path.parent.parent
    for text, asked in (
        ("cp a.txt ../copy.txt", True),
        ("rm -rf ../../other-project", True),
        (f"cp a.txt {temporary}/scratch.txt", False),
    ):
        action = command(workspace, text, env={"TMPDIR": str(temporary)})
        assert (evaluate(policy, action)["decision"] == "ask") is asked, text


@pytest.mark.parametrize("approval", ["always", "remember", "auto"])
@pytest.mark.parametrize(
    "text",
    [
        "project-helper",
        "project-helper --version",
        "./bin/project-helper",
        "sh hook.sh && project-helper",
        "project-helper && sh hook.sh",
    ],
)
def test_unrecognized_program_requires_a_fresh_decision(folders, approval, text):
    workspace, _ = folders
    policy = PolicyState(workspace, "build", approval, HOST)
    action = command(workspace, text)
    request = evaluate(policy, action)["request"]
    assert request["classification"]["label"] == "unknown"
    assert "project-helper" in request["classification"]["part"]
    assert request["scopes"] == ["once"]
    policy.resolve(request["id"], action, {"decision": "approve", "scope": "once"})
    assert evaluate(policy, action)["decision"] == "ask"


@pytest.mark.parametrize("text", ASKED_UNDER_AUTO)
def test_auto_on_this_computer_asks_before_each_kind_of_destructive_action(folders, text):
    workspace, _ = folders
    policy = PolicyState(workspace, "build", "auto", HOST)
    decision = evaluate(policy, command(workspace, text))
    assert decision["decision"] == "ask", text
    # Each question says why in one line.
    assert decision["request"].get("notes"), text


@pytest.mark.parametrize(
    "text",
    [
        "make",
        "npm run build",
        "python3 build.py",
        "mkdir build",
        "echo x > new.txt",
        "curl -o page.html https://example.com",
        "echo .env >> .gitignore",
        "grep -rn TODO --exclude-dir=.git .",
        "find . -not -path './.git/*' -name '*.py'",
        "git commit -m 'Add notes'",
        "npm pkg set scripts.test=vitest",
    ],
)
def test_auto_on_this_computer_runs_ordinary_work_without_a_question(folders, text):
    workspace, _ = folders
    policy = PolicyState(workspace, "build", "auto", HOST)
    assert evaluate(policy, command(workspace, text))["decision"] == "allow", text


def test_auto_on_this_computer_asks_about_a_protected_file_once_with_its_name(folders):
    workspace, _ = folders
    policy = PolicyState(workspace, "build", "auto", HOST)
    request = evaluate(policy, command(workspace, "cat ~/.ssh/id_rsa"))["request"]
    assert "Names a protected file: ~/.ssh/id_rsa" in request["notes"]
    assert request["scopes"] == ["once"]
    # Ask is unchanged: every command is a question, and s is offered.
    ask = PolicyState(workspace, "build", "remember", HOST)
    request = evaluate(ask, command(workspace, "cat ~/.ssh/id_rsa"))["request"]
    assert request["scopes"] == ["once", "session"]


async def test_auto_on_this_computer_asks_each_mcp_use_and_says_why(folders):
    workspace, _ = folders
    import asyncio

    tool = McpTool({"docs": {"command": "/bin/cat"}}, env={})
    policy = PolicyState(workspace, "build", "auto", HOST)
    context = {"workspace": workspace, "policy": policy, "limits": {}, "cancel": asyncio.Event()}
    call = {"server": "docs", "operation": "call", "tool": "search", "arguments": {"q": "a"}}
    action = await tool.prepare({"id": "c", "name": "mcp", "arguments": call}, context)
    decision = policy.evaluate(action, tool.spec())
    assert decision["decision"] == "ask"
    assert decision["request"]["notes"] == [MCP_UNDER_AUTO]
    assert decision["request"]["scopes"] == ["once", "session"]
    # An extension tool runs on this computer under Auto, as other tools do.
    extension = prepared({"id": "e", "name": "kit__send", "arguments": {}}, ["external"], workspace)
    spec = {"name": "kit__send", "effects": ["external"]}
    assert policy.evaluate(extension, spec)["decision"] == "allow"
    assert mcp_grant("docs", "call", "search") == "mcp docs tool search"


def test_web_pages_are_read_without_a_question_under_auto(folders):
    from gearfifth.tools.web import SPEC

    workspace, _ = folders
    policy = PolicyState(workspace, "build", "auto", HOST)
    call = {"id": "w", "name": "web_fetch", "arguments": {"url": "https://example.com/"}}
    action = prepared(call, ["network"], workspace, grant="web_fetch https://example.com")
    assert policy.evaluate(action, SPEC)["decision"] == "allow"


# Sandbox mode: nothing is asked.


@pytest.mark.parametrize(
    "text", ["rm -rf a.txt", "make", "project-helper", "curl -X POST https://example.com -d x"]
)
def test_sandbox_mode_runs_commands_without_a_question(folders, text):
    workspace, _ = folders
    for approval in ("remember", "always", "auto"):
        policy = PolicyState(workspace, "build", approval, SANDBOX)
        assert evaluate(policy, command(workspace, text, SANDBOX))["decision"] == "allow"


def test_sandbox_mode_refuses_what_it_would_have_to_ask(folders):
    workspace, _ = folders
    policy = PolicyState(workspace, "build", "auto", SANDBOX)
    # A file that another tool runs later, outside the sandbox.
    refused = evaluate(policy, change(workspace, ".husky/pre-commit"))
    assert refused["decision"] == "deny"
    assert refused["error"]["code"] == "policy_denied"
    lines = refused["error"]["message"].splitlines()
    assert lines[0].startswith("Runs later outside Gear Fifth:")
    assert lines[-1] == SANDBOX_ASKS_NOTHING
    # An ordinary file change runs without a question.
    assert evaluate(policy, change(workspace, "notes.md"))["decision"] == "allow"
    # Strict mode has nothing to ask twice.
    policy.strict = True
    assert evaluate(policy, command(workspace, "rm -rf a.txt", SANDBOX))["decision"] == "allow"


async def test_sandbox_mode_refuses_an_mcp_call_unless_the_user_allowed_that_tool(folders):
    workspace, _ = folders
    import asyncio

    tool = McpTool({"docs": {"command": "/bin/cat"}}, env={})
    policy = PolicyState(workspace, "build", "remember", SANDBOX)
    context = {"workspace": workspace, "policy": policy, "limits": {}, "cancel": asyncio.Event()}
    call = {"server": "docs", "operation": "call", "tool": "search", "arguments": {"q": "a"}}
    action = await tool.prepare({"id": "c", "name": "mcp", "arguments": call}, context)
    refused = policy.evaluate(action, tool.spec())
    assert refused["decision"] == "deny"
    assert refused["error"]["message"].splitlines()[-1] == SANDBOX_ASKS_NOTHING
    policy.trusted_tools = {mcp_grant("docs", "call", "search")}
    assert policy.evaluate(action, tool.spec())["decision"] == "allow"
    source = policy.evaluate(action, tool.spec(), include_source=True)["permission_source"]
    assert source == "trusted_tools"


def test_the_model_is_told_in_one_sentence_what_happens_to_its_commands():
    from gearfifth.core.prompt import approval_rule

    assert approval_rule("remember", HOST) == (
        "Approval: Ask. Your commands run on the user's computer after the user approves each one."
    )
    assert approval_rule("auto", HOST) == (
        "Approval: Auto. Your commands run on the user's computer without approval, except "
        "actions that cannot be undone, change files outside this folder or protected files, "
        "or reach other computers, which the user approves first."
    )
    assert approval_rule("remember", {**SANDBOX, "backend": "seatbelt"}) == (
        "Approval: Sandbox. Your commands run without the user's approval inside a sandbox, "
        "where they can change files only in this folder, cannot open .git or protected "
        "files, and have network access."
    )
    linux = {**SANDBOX, "backend": "bubblewrap", "network": False}
    assert "not create, rename or delete them" in approval_rule("auto", linux)
    assert approval_rule("auto", linux).endswith("and have no network access.")


@pytest.mark.skipif(default_backend() != "seatbelt", reason="Seatbelt is macOS's sandbox")
def test_sandbox_mode_on_macos_lets_commands_connect_and_look_up_names(tmp_path):
    from gearfifth.execution.seatbelt import Seatbelt

    lookups = '(allow network-outbound (literal "/private/var/run/mDNSResponder"))'
    for network in (True, False):
        sandbox = Seatbelt(tmp_path, {**SANDBOX, "network": network})
        try:
            profile, _ = sandbox.profile({"PATH": "/usr/bin:/bin"})
        finally:
            sandbox.close()
        # Outbound connections, and name lookups, which go through the system's
        # resolver socket, only with the network on.
        assert ("(allow network-outbound (remote ip))" in profile) is network
        assert (lookups in profile) is network


def test_auto_judges_only_the_part_of_a_path_below_the_workspace(tmp_path, monkeypatch):
    # A team subagent's staged copy lies in ~/.gearfifth; its own files are not protected.
    workspace = tmp_path / "home/.gearfifth/sessions/teams/t1/workspace"
    (workspace / "src").mkdir(parents=True)
    (workspace / "src/app.py").write_text("x = 1\n")
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    policy = PolicyState(workspace.resolve(), "build", "auto", HOST)
    text = f"cat {workspace.resolve()}/src/app.py"
    assert evaluate(policy, command(workspace.resolve(), text))["decision"] == "allow"
    text = f"cat {workspace.resolve()}/.env"
    assert evaluate(policy, command(workspace.resolve(), text))["decision"] == "ask"


@pytest.mark.parametrize(
    "text",
    [
        "git push",
        "git push origin main",
        "git -C . push",
        "/usr/bin/git push",
        "git status && git push",
        "git push | cat",
        "env git push",
        "echo $(git push)",
        "sh -c 'git push'",
        "git 'push'",
        "git push && rm -rf a.txt",
        "git status || git push",
    ],
)
def test_deny_wins_across_parsed_commands(folders, text):
    workspace, _ = folders
    rules = {"allow": ["git push"], "ask": ["git"], "deny": ["git push"]}
    policy = PolicyState(workspace, "build", "auto", HOST, command_rules=rules)
    result = evaluate(policy, command(workspace, text))
    assert result["decision"] == "deny"
    assert "command_rules.deny" in result["error"]["message"]
    assert not policy.pending


def test_ask_forces_a_fresh_answer_and_respects_word_boundaries(folders):
    workspace, _ = folders
    rules = {"allow": ["echo yes"], "ask": ["echo yes"], "deny": ["echo yesterday"]}
    for approval in ("auto", "remember"):
        policy = PolicyState(workspace, "build", approval, HOST, command_rules=rules)
        action = command(workspace, "echo yes")
        request = evaluate(policy, action)["request"]
        assert request["scopes"] == ["once"]
        assert "command_rules.ask" in request["reason"]
        policy.resolve(request["id"], action, {"decision": "approve", "scope": "once"})
        assert evaluate(policy, action)["decision"] == "ask"
    auto = PolicyState(workspace, "build", "auto", HOST, command_rules=rules)
    assert evaluate(auto, command(workspace, "echo yesman"))["decision"] == "allow"
    assert evaluate(auto, command(workspace, "echo yes indeed"))["decision"] == "ask"


def test_remember_mode_only_allows_exact_eligible_foreground_commands(folders):
    workspace, _ = folders
    rules = {"allow": ["git status", "rm -rf a.txt", "cat .env", "project-helper"]}
    policy = PolicyState(workspace, "build", "remember", HOST, command_rules=rules)
    assert evaluate(policy, command(workspace, "git status"))["decision"] == "allow"
    for text in [
        "git status --short",
        "git status && pwd",
        "git status > log",
        "env git status",
        "rm -rf a.txt",
        "cat .env",
        "project-helper",
    ]:
        assert evaluate(policy, command(workspace, text))["decision"] == "ask", text
    sub = workspace / "sub"
    sub.mkdir()
    assert evaluate(policy, command(sub, "git status"))["decision"] == "ask"
    always = PolicyState(workspace, "build", "always", HOST, command_rules=rules)
    assert evaluate(always, command(workspace, "git status"))["decision"] == "ask"


def test_rules_cannot_authorize_forbidden_actions_or_prompt_in_sandbox(folders):
    workspace, _ = folders
    rules = {"allow": ["echo hello"], "ask": ["echo check"], "deny": ["echo stop"]}
    sandbox = PolicyState(workspace, "build", "auto", SANDBOX, command_rules=rules)
    for text in ("echo check", "echo stop"):
        assert evaluate(sandbox, command(workspace, text, SANDBOX))["decision"] == "deny"
    policy = PolicyState(workspace, "build", "remember", HOST, command_rules=rules)
    policy.denied_tools.add("shell")
    assert evaluate(policy, command(workspace, "echo hello"))["decision"] == "deny"
    assert not sandbox.pending and not policy.pending


def test_unattended_refuses_any_action_requiring_a_question(folders):
    workspace, _ = folders
    policy = PolicyState(
        workspace, "build", "auto", HOST, command_rules={"ask": ["echo"]}, deny_unapproved=True
    )
    for text in ("echo hello", "rm -rf a.txt", "unknown-program"):
        assert evaluate(policy, command(workspace, text))["decision"] == "deny"
    assert evaluate(policy, command(workspace, "pwd"))["decision"] == "allow"
    policy = PolicyState(workspace, "build", "remember", HOST, deny_unapproved=True)
    assert evaluate(policy, change(workspace, "a.txt"))["decision"] == "deny"
    assert not policy.pending


def test_standing_grant_cannot_depend_on_undo_or_mismatched_arguments(folders):
    workspace, _ = folders
    policy = PolicyState(
        workspace, "build", "remember", HOST, command_rules={"allow": ["rm a.txt", "echo yes"]}
    )
    action = command(workspace, "rm a.txt")
    decision = policy.evaluate(action, BUILTINS["shell"], restorable=lambda path: True)
    assert decision["decision"] == "ask"
    other = command(workspace, "echo yes")
    other["exec"]["command"]["args"] = ["-c", "echo different"]
    assert evaluate(policy, other)["decision"] != "allow"


def test_session_decline_takes_priority_over_an_exact_allow(folders):
    workspace, _ = folders
    policy = PolicyState(
        workspace, "build", "remember", HOST, command_rules={"allow": ["echo test"]}
    )
    action = command(workspace, "echo test")
    policy.decline(action)
    assert evaluate(policy, action)["decision"] == "deny"


@pytest.mark.parametrize("text", ["git $SUBCOMMAND", "$PROGRAM push", "git 'unterminated"])
def test_unresolved_command_does_not_silently_skip_a_restriction(folders, text):
    workspace, _ = folders
    policy = PolicyState(workspace, "build", "auto", HOST, command_rules={"deny": ["git push"]})
    assert evaluate(policy, command(workspace, text))["decision"] == "deny"


@pytest.mark.parametrize(
    "text",
    [
        'echo "$(cat .env)"',
        'printf "%s" "$(cat < .env)"',
        "echo `cat .env`",
        "sh -c 'cat .env'",
        "sh -c 'git config core.hooksPath .hooks'",
        "git config core.editor get",
        "git config core.hooksPath list",
        "git config set core.hooksPath get",
        "git config --local core.pager cat",
        "git config --get core.editor > .env",
        "git diff --output=a.txt",
        "git push -oenv=test origin main",
        "git clean -f -- -n",
        "rg pattern .env",
        "rg -e pattern .env",
        "rg .env -e pattern",
        "rg --files .env",
        "grep -f .env a.txt",
        "grep -n .env .env",
        "grep -n .env < .env",
        'rg "$(cat .env)" a.txt',
        "grep -n .env a.txt && cat .env",
    ],
)
def test_auto_checks_each_command_and_real_file_operand(folders, text):
    workspace, _ = folders
    policy = PolicyState(workspace, "build", "auto", HOST)
    result = evaluate(policy, command(workspace, text))
    assert result["decision"] == "ask"
    assert result["request"]["notes"]


@pytest.mark.parametrize(
    "text",
    [
        "git config core.editor",
        "git config --global core.pager",
        "git config --file settings core.hooksPath",
        "git config --show-origin core.hooksPath",
        "git config get --global core.editor",
        "git config core.editor > new.txt",
        "git push -h",
        "git checkout -bfeature",
        "git switch -cfix",
        "git clean -nd",
        "rg -n -F '.env' a.txt",
        "grep -rn '.env' a.txt",
        "grep -e .env a.txt",
        'echo "$(echo .env)"',
        'printf "%s" .env',
    ],
)
def test_auto_avoids_false_alarms_but_preserves_ask_mode(folders, text):
    workspace, _ = folders
    action = command(workspace, text)
    auto = PolicyState(workspace, "build", "auto", HOST)
    assert evaluate(auto, action)["decision"] == "allow"
    ask = PolicyState(workspace, "build", "remember", HOST)
    assert evaluate(ask, action)["decision"] == "ask"


@pytest.mark.parametrize("effect, expected", [("ask", "ask"), ("deny", "deny")])
def test_explicit_rules_still_cover_help_and_previews(folders, effect, expected):
    workspace, _ = folders
    policy = PolicyState(
        workspace, "build", "auto", HOST, command_rules={effect: ["git push", "rsync"]}
    )
    for text in ("git push -h", "git push --dry-run", "rsync -an --delete src/ backup/"):
        assert evaluate(policy, command(workspace, text))["decision"] == expected
