"""Checks for actions that cannot be undone, wired into approvals: strict checks off and on.

Off, a destructive action is asked once, always: under Ask, under Auto and after an
earlier "Yes, for this session". On, it is asked twice; the second question states
the consequence. A command the rules cannot see through is asked once. A deletion
that /undo can put back is a change, so it follows the permissions.
"""

import io
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from test_core import answer, call, setup
from test_risk_policy import command

from gearfifth.commands import SessionCommands
from gearfifth.config import load_config
from gearfifth.policy import PolicyState
from gearfifth.presentation import Presenter
from gearfifth.protocol import GearFifthError
from gearfifth.runtime_settings import new_session_config, resumed_config
from gearfifth.tools.specs import BUILTINS

SHELL = BUILTINS["shell"]


@pytest.fixture
def folders(tmp_path, monkeypatch):
    """A temporary workspace and HOME."""
    workspace, home = tmp_path / "project", tmp_path / "home"
    workspace.mkdir()
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    return workspace.resolve(), home.resolve()


# Auto runs commands on this computer.
AUTO = {"kind": "host"}


def ask(policy, action, **options):
    decision = policy.evaluate(action, SHELL, **options)
    return decision["decision"], decision.get("request")


# Policy: the label decides before the approval setting does


def test_a_destructive_command_is_asked_once_under_ask_with_its_reason(folders):
    workspace, _ = folders
    decision, request = ask(
        PolicyState(workspace, "build", "remember"), command(workspace, "rm -rf build")
    )
    assert decision == "ask" and request["scopes"] == ["once"]
    assert request["classification"]["label"] == "destructive"
    assert request["notes"][0] == "Cannot be undone: deletes files: rm -rf build"
    assert "Cannot be undone: deletes files: rm -rf build" in request["reason"]
    assert "strict" not in request


def test_auto_asks_before_a_destructive_command_and_runs_a_change(folders):
    workspace, _ = folders
    policy = PolicyState(workspace, "build", "auto", AUTO)
    destructive = command(workspace, "git push --force", enforcement=AUTO)
    assert ask(policy, destructive)[0] == "ask"
    assert ask(policy, command(workspace, "mkdir -p build", enforcement=AUTO))[0] == "allow"


def test_an_earlier_session_answer_never_covers_a_destructive_command(folders):
    workspace, _ = folders
    policy = PolicyState(workspace, "build", "remember")
    action = command(workspace, "rm -rf build")
    _, request = ask(policy, action)
    with pytest.raises(GearFifthError):
        policy.resolve(request["id"], action, {"decision": "approve", "scope": "session"})
    assert not policy.grants
    # Even a grant recorded for this exact action, by any route, does not cover it.
    policy.grants[action["fingerprint"]] = {}
    assert ask(policy, action)[0] == "ask"


def test_a_command_the_rules_cannot_see_through_is_asked_once(folders):
    workspace, _ = folders
    policy = PolicyState(workspace, "build", "auto", AUTO)
    decision, request = ask(policy, command(workspace, 'eval "$CMD"', enforcement=AUTO))
    assert decision == "ask" and request["scopes"] == ["once"]
    assert request["notes"][0].startswith("Could not be checked: ")
    policy.strict = True
    _, request = ask(policy, command(workspace, 'eval "$CMD"', enforcement=AUTO))
    assert "strict" not in request and policy.confirmation(request) is None


def test_a_workspace_script_is_asked_under_auto_and_s_covers_its_content(folders):
    workspace, _ = folders
    script = workspace / "build.sh"
    script.write_text("echo built\n")
    policy = PolicyState(workspace, "build", "auto", AUTO)
    action = command(workspace, "./build.sh", enforcement=AUTO)
    decision, request = ask(policy, action)
    assert decision == "ask" and request["scopes"] == ["once", "session"]
    policy.resolve(request["id"], action, {"decision": "approve", "scope": "session"})
    assert ask(policy, action)[0] == "allow"
    script.write_text("rm -rf src\n")
    assert ask(policy, action)[0] == "ask"


def test_strict_asks_a_second_question_that_states_the_consequence(folders):
    workspace, _ = folders
    policy = PolicyState(workspace, "build", "remember")
    policy.set_strict(True)
    action = command(workspace, "rm -rf build")
    _, first = ask(policy, action)
    assert first["strict"] is True and first["notes"][:2] == [
        "Cannot be undone: deletes files: rm -rf build",
        "Strict checks: a second question follows your yes.",
    ]
    policy.resolve(first["id"], action, {"decision": "approve", "scope": "once"})
    second = policy.confirmation(first)
    assert second["confirm"] is True and second["scopes"] == ["once"]
    assert second["reason"] == (
        "Are you sure? rm -rf build deletes files, and Gear Fifth cannot undo it."
    )
    assert policy.confirmation(second) is None
    policy.resolve(second["id"], action, {"decision": "approve", "scope": "once"})


def test_strict_never_asks_twice_for_a_change(folders):
    workspace, _ = folders
    policy = PolicyState(workspace, "build", "always")
    policy.set_strict(True)
    _, request = ask(policy, command(workspace, "mkdir -p build"))
    assert "strict" not in request and policy.confirmation(request) is None


def test_a_deletion_undo_can_put_back_is_a_change(folders):
    workspace, _ = folders
    (workspace / "notes.txt").write_text("notes\n")
    saved = {str(workspace / "notes.txt")}
    policy = PolicyState(workspace, "build", "auto", AUTO)
    action = command(workspace, "rm notes.txt", enforcement=AUTO)
    assert ask(policy, action, restorable=lambda path: path in saved)[0] == "allow"
    assert ask(policy, action, restorable=lambda path: False)[0] == "ask"
    assert ask(policy, action)[0] == "ask"
    # Under Ask it is asked like any change, and says that /undo can put it back.
    policy = PolicyState(workspace, "build", "remember")
    _, request = ask(policy, command(workspace, "rm notes.txt"), restorable=saved.__contains__)
    assert request["classification"]["label"] == "change"
    assert request["notes"] == ["Deletes files that /undo can put back: rm notes.txt"]
    assert request["scopes"] == ["once", "session"]
    # A compound command is as severe as its worst part.
    mixed = command(workspace, "rm notes.txt && git push")
    _, request = ask(policy, mixed, restorable=saved.__contains__)
    assert (
        request["notes"][0]
        == "Cannot be undone: publishes commits to a shared repository: git push"
    )


@pytest.mark.parametrize(
    "text,covered",
    [
        ("find build -name '*.o' -delete", True),
        ("find build -name '*.o' -exec rm {} +", True),
        ("find build -name '*.o' | xargs rm", True),
        ("find build -name '*.o' -print0 | xargs -0 rm -f", True),
        ("git checkout -- src/a.py", True),
        ("git checkout src/a.py", True),
        ("git restore src/a.py", True),
        ("git clean -f build", True),
        ("find src -delete", False),  # src holds a file the save left out
        ("find . -delete", False),
        ("ls | xargs rm", False),
        ("git checkout HEAD~1 -- src/a.py", False),  # the index changes too
        ("git restore --staged --worktree src/a.py", False),
        ("git restore --source HEAD~1 build", False),
        ("git clean -fx build", False),  # ignored files are not saved
        ("git clean -f -e keep build", False),
    ],
)
def test_deletes_and_discards_undo_covers_are_changes(folders, text, covered):
    """find -delete, xargs rm and git's discards of working-tree files: undoable when
    /undo holds every path they can reach, as rm is."""
    from gearfifth import classifier

    workspace, _ = folders
    for folder in ("build", "src"):
        (workspace / folder).mkdir()
        (workspace / folder / "a.py").write_text("x\n")
    held = str(workspace / "build")

    def restorable(path):
        real = str(Path(path).resolve()) if "*" not in path else path
        return real == held or real.startswith(held + "/") or real.endswith("src/a.py")

    verdict = classifier.classify(
        "shell", {"command": text, "cwd": str(workspace)}, workspace, restorable=restorable
    )
    assert (verdict.label == classifier.CHANGE) is covered, (text, verdict)
    without = classifier.classify("shell", {"command": text, "cwd": str(workspace)}, workspace)
    assert without.label == classifier.DESTRUCTIVE, text


# The agent: questions, answers and the journal


def strict_agent(tmp_path, command_text, answers):
    replies = [call("shell", {"command": command_text}, "c"), answer()]
    agent, _, session, workspace, _ = setup(tmp_path, replies, strict=True)
    asked = []

    def approver(request):
        asked.append(request)
        return answers[len(asked) - 1]

    agent.approver = approver
    return agent, session, workspace, asked


def journal(session, kind):
    return [event["kind"] for event in session.events if event["kind"]["type"] == kind]


async def test_strict_asks_twice_and_records_each_answer(tmp_path):
    yes = {"decision": "approve", "scope": "once"}
    agent, session, workspace, asked = strict_agent(tmp_path, "rm -rf build", [yes, yes])
    (workspace / "build").mkdir()
    (workspace / ".gitignore").write_text("build/\n")
    try:
        await agent.run_task("clean")
    finally:
        agent.close()
    assert [request.get("confirm", False) for request in asked] == [False, True]
    assert not (workspace / "build").exists()
    requested = journal(session, "approval_requested")
    assert [r["request"]["classification"]["label"] for r in requested] == ["destructive"] * 2
    resolved = journal(session, "approval_resolved")
    assert [r["request_id"] for r in resolved] == [r["request"]["id"] for r in requested]
    assert len({r["fingerprint"] for r in resolved}) == 1
    started = journal(session, "tool_started")
    assert started[0]["classification"] == {"label": "destructive"}


async def test_a_no_to_either_strict_question_runs_nothing(tmp_path):
    yes = {"decision": "approve", "scope": "once"}
    no = {"decision": "reject", "note": "User declined"}
    for answers, count in (([no], 1), ([yes, no], 2)):
        folder = tmp_path / str(count)
        folder.mkdir()
        agent, session, workspace, asked = strict_agent(folder, "rm -rf build", answers)
        (workspace / "build").mkdir()
        (workspace / ".gitignore").write_text("build/\n")
        try:
            await agent.run_task("clean")
        finally:
            agent.close()
        assert (workspace / "build").exists() and len(asked) == count
        assert len(journal(session, "approval_resolved")) == count
        rejected = journal(session, "tool_call_rejected")[0]["error"]["message"]
        assert rejected.startswith(
            "The user declined a destructive action (deletes files: rm -rf build)."
        )


async def test_a_deletion_undo_saved_runs_as_a_change_and_undo_puts_it_back(tmp_path):
    replies = [call("shell", {"command": "rm notes.txt"}, "c"), answer()]
    agent, _, session, workspace, _ = setup(tmp_path, replies)
    (workspace / "notes.txt").write_text("notes\n")
    asked = []
    agent.approver = lambda request: asked.append(request) or True
    try:
        await agent.run_task("remove the notes")
        assert not (workspace / "notes.txt").exists()
        assert asked[0]["classification"]["label"] == "change"
        assert asked[0]["notes"] == ["Deletes files that /undo can put back: rm notes.txt"]
        await agent.undo()
    finally:
        agent.close()
    assert (workspace / "notes.txt").read_text() == "notes\n"


# Switching: /strict, --strict, strict = true, and resume


def session_commands(agent, config):
    output = io.StringIO()
    terminal = SimpleNamespace(mode="build", screen=None, active_cancel=None, approval="remember")
    notes = SimpleNamespace(get=None)
    runner = SessionCommands(
        agent, config, None, agent.session, Presenter(output=output), terminal, notes
    )
    return runner, output, terminal


async def test_strict_turns_strict_checks_on_or_off_in_one_line_and_is_journaled(tmp_path):
    agent, _, session, workspace, _ = setup(tmp_path, [])
    config = {"workspace": str(workspace), "mode": "build", "approval": "remember"}
    runner, output, terminal = session_commands(agent, config)
    try:
        await runner.run("/strict")
        assert agent.policy.strict and terminal.strict and config["strict"]
        await runner.run("/strict")
        assert not agent.policy.strict and not terminal.strict and not config["strict"]
        await runner.run("/strict now")
        assert not agent.policy.strict
    finally:
        agent.close()
    assert output.getvalue().splitlines() == [
        "Strict checks on: what cannot be undone is asked twice. /strict asks once.",
        "Strict checks off: what cannot be undone is asked once. /strict asks twice.",
        "Use /strict with nothing after it",
    ]
    assert [(k["strict"], k["by"]) for k in journal(session, "policy_changed")] == [
        (True, "user"),
        (False, "user"),
    ]


def write_config(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


def test_strict_true_in_the_configuration_and_a_project_only_turns_it_on(folders):
    workspace, home = folders
    project = workspace / ".gearfifth/config.toml"
    assert load_config(workspace, home=home)["strict"] is False
    write_config(project, "strict = true\n")
    assert load_config(workspace, trust_project=True, home=home)["strict"] is True
    write_config(home / ".gearfifth/config.toml", "strict = true\n")
    write_config(project, "strict = false\n")
    assert load_config(workspace, trust_project=True, home=home)["strict"] is True
    write_config(home / ".gearfifth/config.toml", 'strict = "yes"\n')
    with pytest.raises(GearFifthError):
        load_config(workspace, home=home)


def arguments(**options):
    names = "mode approval provider model endpoint api_key_env sandbox trust_project json".split()
    values = {name: None for name in names}
    values.update(sandbox_network=False, trust_project=False, json=False, strict=False)
    values.update(options)
    return SimpleNamespace(**values)


def test_the_strict_option_turns_it_on_for_a_new_session(folders):
    workspace, home = folders
    assert new_session_config(arguments(strict=True), workspace, home=home)["strict"] is True
    assert new_session_config(arguments(), workspace, home=home)["strict"] is False


def started(workspace, strict):
    kind = {
        "type": "session_started",
        "workspace": str(workspace),
        "model": {"provider": "anthropic", "model": "m"},
        "mode": "build",
        "approval": "remember",
        "enforcement": {"kind": "host"},
        "strict": strict,
        "limits": {},
    }
    return {"kind": kind}


def switched(strict):
    return {
        "kind": {
            "type": "policy_changed",
            "revision": 1,
            "by": "user",
            "summary": "",
            "strict": strict,
        }
    }


def test_resume_follows_the_last_switch(folders):
    workspace, home = folders

    def resumed(events, **options):
        return resumed_config(arguments(**options), workspace, events, home=home)["strict"]

    assert resumed([started(workspace, True)]) is True
    assert resumed([started(workspace, False)]) is False
    assert resumed([started(workspace, False), switched(True)]) is True
    assert resumed([started(workspace, True), switched(True), switched(False)]) is False
    write_config(home / ".gearfifth/config.toml", "strict = true\n")
    # The last switch wins over the configuration; --strict turns it on again.
    assert resumed([started(workspace, True), switched(False)]) is False
    assert resumed([started(workspace, False)]) is True
    assert resumed([started(workspace, True), switched(False)], strict=True) is True


async def test_the_agent_starts_strict_from_its_configuration_and_records_it(tmp_path):
    agent, _, session, _, _ = setup(tmp_path, [answer()], strict=True)
    try:
        await agent.run_task("hello")
    finally:
        agent.close()
    assert agent.policy.strict is True
    assert journal(session, "session_started")[0]["strict"] is True


def presenter(output, workspace):
    shown = Presenter(output=output)
    shown.workspace = workspace
    return shown


def test_the_questions_render_the_label_and_the_second_question(folders):
    workspace, _ = folders
    policy = PolicyState(workspace, "build", "remember")
    policy.set_strict(True)
    action = command(workspace, "rm -rf build")
    _, first = ask(policy, action)
    output = io.StringIO()
    presenter(output, workspace).approval(first, interactive=True)
    shown = output.getvalue()
    assert "Cannot be undone: deletes files: rm -rf build" in shown
    assert "allow? [y yes / n no]" in shown
    policy.resolve(first["id"], action, {"decision": "approve", "scope": "once"})
    output = io.StringIO()
    presenter(output, workspace).approval(policy.confirmation(first), interactive=True)
    assert output.getvalue().splitlines()[-2:] == [
        "Are you sure? rm -rf build deletes files, and Gear Fifth cannot undo it.",
        "  run it? [y yes / any other key no] · Esc stop",
    ]
    assert json.dumps(first)  # the request stays plain JSON for every frontend


EDIT = {"call": {"name": "edit"}, "targets": [{"path": "notes.txt", "access": "write"}]}
CREATE = {"call": {"name": "write"}, "targets": [{"path": "new.txt", "access": "create"}]}


@pytest.mark.parametrize(
    "action,words",
    [
        ({"call": {"name": "shell"}}, "run it"),
        (EDIT, "change it"),
        (CREATE, "create it"),
        ({"call": {"name": "browser"}}, "go ahead"),
    ],
)
def test_the_second_question_says_what_yes_does_to_what_is_asked(action, words):
    """The plain second question fits its action, as the box and the app do."""
    output = io.StringIO()
    request = {"confirm": True, "reason": "Are you sure?", "action": {**action, "summary": "x"}}
    Presenter(output=output).approval(request, interactive=True)
    assert output.getvalue().splitlines()[-1] == (
        f"  {words}? [y yes / any other key no] · Esc stop"
    )


@pytest.mark.parametrize(
    "request_,keys",
    [
        ({}, "y yes · n no · Esc stop"),
        ({"confirm": True, "action": {"call": {"name": "shell"}}}, "y run it · any other key no"),
        ({"confirm": True, "action": EDIT}, "y change it · any other key no"),
    ],
    ids=["first", "command", "change"],
)
def test_the_status_line_names_the_keys_of_the_question_that_is_open(monkeypatch, request_, keys):
    """The second question has no n: the status line's keys say so too, beside the
    strict sign, which stays at every width."""
    import types

    import gearfifth.terminal as terminal

    stub = object.__new__(terminal.Terminal)
    stub.__dict__.update(
        mode="build",
        docs_return="build",
        screen=None,
        session=types.SimpleNamespace(default_buffer=types.SimpleNamespace(text="")),
        strict=True,
        approval="remember",
        context_report={},
        new_session=True,
        _footer_notice=None,
        _screen_approval=(None, ["once"]),
        _screen_question=None,
        _watching=False,
        _steer=False,
        _instead=False,
        _approval_request=request_,
    )
    monkeypatch.setattr(terminal, "terminal_columns", lambda stream: 80)
    shown = "".join(text for _, text in stub._footer())
    assert shown.startswith("  ask · strict · ")
    assert keys in shown and "n deny" not in shown
    # Too narrow for the keys, the line keeps Ask and the strict sign.
    monkeypatch.setattr(terminal, "terminal_columns", lambda stream: 30)
    assert "".join(text for _, text in stub._footer()).startswith("  ask · strict")


def test_a_home_folder_inside_a_temporary_folder_keeps_its_files_outside(tmp_path, monkeypatch):
    """Found in a gate run with TMPDIR=/private/tmp: $HOME/.profile read as scratch."""
    from gearfifth import classifier

    home = Path("/private/tmp" if Path("/private/tmp").is_dir() else "/tmp") / tmp_path.name
    home.mkdir(exist_ok=True)
    workspace = tmp_path / "work"
    workspace.mkdir()
    monkeypatch.setenv("HOME", str(home))
    try:
        for text in ('printf x >> "$HOME/.profile"', "rm -f ~/notes.txt"):
            verdict = classifier.classify(
                "shell", {"command": text, "cwd": str(workspace)}, workspace
            )
            assert verdict.label == classifier.DESTRUCTIVE, (text, verdict)
        # A temporary folder inside the home folder stays scratch space.
        scratch = home / "tmp"
        verdict = classifier.classify(
            "shell",
            {"command": f"printf x > {scratch}/a", "cwd": str(workspace)},
            workspace,
            temp_dirs=[*classifier.TEMP_DIRS, str(scratch)],
        )
        assert verdict.label == classifier.CHANGE
    finally:
        home.rmdir()
