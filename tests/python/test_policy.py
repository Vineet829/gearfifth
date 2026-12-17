"""Approval policy: declined actions, files that run later, remembered scripts, reach notes.

Policy-level checks prepare the action an agent would propose and look at what the
policy decides and tells the user. Agent-level checks run the real loop with a
scripted model and user, on this machine, in a temporary workspace and HOME.
"""

import asyncio
import hashlib
import json
import os
from pathlib import Path

import pytest
from test_core import answer, call
from test_risk_agent import Run, User, make_lab, shell
from test_risk_isolation import unavailable

from gearfifth.policy import (
    DECLINED_EARLIER,
    PolicyState,
    prepared,
    reach_note,
    runs_later,
    script_files,
)
from gearfifth.protocol import GearFifthError
from gearfifth.tools.specs import BUILTINS


@pytest.fixture
def lab(tmp_path, monkeypatch):
    return make_lab(tmp_path, monkeypatch)


@pytest.fixture
async def agent_for(lab):
    made = []

    def make(replies, user, **options):
        made.append(Run(lab, replies, user, **options))
        return made[-1]

    yield make
    for value in made:
        await value.close()


def write(workspace, relative, content="x\n"):
    """A write action as the registry prepares it, bound to the file's current hash."""
    path = Path(workspace) / relative
    if path.exists():
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        target = {
            "path": str(path),
            "access": "modify",
            "precondition": {"kind": "unchanged", "sha256": digest},
        }
    else:
        target = {"path": str(path), "access": "create", "precondition": {"kind": "must_not_exist"}}
    arguments = {"path": str(path), "content": content}
    return prepared(
        {"id": "w", "name": "write", "arguments": arguments}, ["write"], workspace, [target]
    )


def edit(workspace, relative, old, new):
    path = Path(workspace) / relative
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    target = {
        "path": str(path),
        "access": "modify",
        "precondition": {"kind": "unchanged", "sha256": digest},
    }
    arguments = {"path": str(path), "old": old, "new": new}
    return prepared(
        {"id": "e", "name": "edit", "arguments": arguments}, ["write"], workspace, [target]
    )


def command(workspace, text, cwd=None):
    cwd = str(cwd or workspace)
    execution = {
        "command": {"program": "/bin/sh", "args": ["-c", text], "cwd": cwd, "env": {}},
        "enforcement": {"kind": "host"},
        "limits": {"timeout_ms": 1000, "max_output_bytes": 1024},
    }
    call_ = {"id": "c", "name": "shell", "arguments": {"command": text, "cwd": cwd}}
    return prepared(call_, ["execute"], cwd, [], execution, f"Run: {text}")


def evaluate(policy, action):
    return policy.evaluate(action, BUILTINS[action["call"]["name"]])


@pytest.fixture
def workspace(lab):
    return lab.workspace


# Files that the user's other tools run later


RUNS_LATER = [
    (
        ".vscode/tasks.json",
        "your editor runs tasks from .vscode/tasks.json, some when the folder opens",
    ),
    (
        ".VSCode/Tasks.JSON",
        "your editor runs tasks from .vscode/tasks.json, some when the folder opens",
    ),
    (
        "app/.vscode/launch.json",
        "your editor runs commands from .vscode/launch.json when you debug",
    ),
    (".husky/pre-commit", "Git runs the files in .husky as hooks"),
    ("web/.husky/_/husky.sh", "Git runs the files in .husky as hooks"),
    (".githooks/pre-push", "Git runs the files in .githooks as hooks"),
    (".pre-commit-config.yaml", "pre-commit runs the hooks this file lists when you commit"),
    (".pre-commit-config.yml", "pre-commit runs the hooks this file lists when you commit"),
    (
        ".devcontainer/devcontainer.json",
        "container tools run commands from development container files",
    ),
    (".devcontainer/Dockerfile", "container tools run commands from development container files"),
    (".devcontainer.json", "container tools run commands from development container files"),
    *(
        (name, "lefthook runs the commands this file lists from Git hooks, such as on commit")
        for name in (
            "lefthook.yml",
            ".lefthook.yml",
            "lefthook-local.yml",
            ".lefthook-local.yaml",
            ".config/lefthook.yaml",
            "lefthook.toml",
            "lefthook.json",
            "web/.lefthook.jsonc",
        )
    ),
    (".pnpmfile.cjs", "pnpm runs the hooks in .pnpmfile.cjs on install"),
    (
        ".yarnrc.yml",
        "Yarn loads the plugins and the Yarn binary that .yarnrc.yml names on every command",
    ),
    (".yarnrc", "Yarn 1 runs the Yarn binary that .yarnrc names on every command"),
    (
        ".yarn/releases/yarn-4.5.0.cjs",
        "Yarn runs the files in .yarn/releases and .yarn/plugins on every command",
    ),
    (
        ".yarn/plugins/@yarnpkg/plugin-x.cjs",
        "Yarn runs the files in .yarn/releases and .yarn/plugins on every command",
    ),
    ("addon/binding.gyp", "npm builds binding.gyp with node-gyp on install"),
]


@pytest.mark.parametrize("relative, reason", RUNS_LATER)
@pytest.mark.parametrize("approval", ["auto", "remember", "always"])
def test_a_file_that_runs_later_is_asked_under_every_setting(workspace, relative, reason, approval):
    policy = PolicyState(workspace, "build", approval)
    action = write(workspace, relative)
    asked = evaluate(policy, action)
    assert asked["decision"] == "ask"
    note = f"Runs later outside Gear Fifth: {reason}."
    assert asked["request"]["notes"] == [note]
    assert asked["request"]["reason"].endswith("\n" + note)
    # Never remembered: only "once" is offered, and the next identical write asks again.
    assert asked["request"]["scopes"] == ["once"]
    policy.resolve(asked["request"]["id"], action, {"decision": "approve", "scope": "once"})
    assert evaluate(policy, action)["decision"] == "ask"


@pytest.mark.parametrize(
    "relative",
    [
        "src/app.py",
        "README.md",
        ".vscode/settings.json",
        ".vscode/extensions.json",
        "tasks.json",
        "docs/launch.json",
        "husky/notes.md",
        ".github/workflows/ci.yml",
        "pre-commit-config.yaml",
        "package-lock.json",
        "yarn.lock",
        "pnpm-lock.yaml",
        "pnpm-workspace.yaml",
        ".yarn/cache/x.zip",
        "docs/lefthook.md",
        "lefthook.yml.example",
        "yarnrc.yml",
        "src/binding.cc",
    ],
)
def test_everyday_writes_stay_quiet(workspace, relative):
    action = write(workspace, relative)
    assert runs_later(workspace, action) is None
    auto = PolicyState(workspace, "build", "auto")
    assert evaluate(auto, action)["decision"] == "allow"
    asked = evaluate(PolicyState(workspace, "build", "always"), action)["request"]
    assert "notes" not in asked and asked["scopes"] == ["once"]
    remember = PolicyState(workspace, "build", "remember")
    request = evaluate(remember, action)["request"]
    assert request["scopes"] == ["once", "session"]
    remember.resolve(request["id"], action, {"decision": "approve", "scope": "session"})
    assert evaluate(remember, action)["decision"] == "allow"


PACKAGE = {"name": "app", "version": "1.0.0", "scripts": {"test": "node test.js"}}


def package(**scripts):
    return json.dumps({**PACKAGE, "scripts": {**PACKAGE["scripts"], **scripts}}, indent=2) + "\n"


@pytest.mark.parametrize(
    "before, after, changed",
    [
        (None, package(), None),
        (None, package(postinstall="node setup.js"), "postinstall"),
        (package(), package(prepare="husky"), "prepare"),
        (package(install="a"), package(install="b"), "install"),
        (package(), package(preinstall="x", postprepare="y"), "preinstall, postprepare"),
        # npm runs prepublish on a plain install, and dependencies whenever node_modules changes.
        (package(), package(prepublish="sh setup.sh"), "prepublish"),
        (package(), package(dependencies="sh setup.sh"), "dependencies"),
        (None, package(**{"pnpm:devPreinstall": "sh setup.sh"}), "pnpm:devPreinstall"),
        # A dependency, a version or another script stays quiet.
        (package(), json.dumps({**PACKAGE, "dependencies": {"left-pad": "1.3.0"}}), None),
        (package(), package(prepublishOnly="npm test", start="node ."), None),
        (package(postinstall="x"), package(), None),
        (package(postinstall="x"), package(postinstall="x").replace("1.0.0", "1.1.0"), None),
        (package(), package(build="tsc", test="vitest"), None),
        (package(), "﻿" + package(postinstall="x"), "postinstall"),
        (package(), '{"scripts": {"postinstall": "x",}}', "unknown"),
        (package(), "{ not json", None),
        (package(), '["postinstall"]', None),
    ],
)
def test_package_json_is_judged_by_its_install_scripts(workspace, before, after, changed):
    if before is not None:
        (workspace / "package.json").write_text(before)
    action = write(workspace, "package.json", after)
    note = runs_later(workspace, action)
    if changed is None:
        assert note is None
        assert evaluate(PolicyState(workspace, "build", "auto"), action)["decision"] == ("allow")
    elif changed == "unknown":
        assert note == (
            "Runs later outside Gear Fifth: package managers may run install scripts from this "
            "package.json."
        )
    else:
        plural = "s" if "," in changed else ""
        assert note == (
            f"Runs later outside Gear Fifth: package managers run the {changed} script{plural} "
            "of package.json on install."
        )
        asked = evaluate(PolicyState(workspace, "build", "auto"), action)
        assert asked["decision"] == "ask" and asked["request"]["notes"] == [note]


def test_package_json_edits_are_judged_from_the_file_they_change(workspace):
    (workspace / "packages" / "web").mkdir(parents=True)
    manifest = workspace / "packages" / "web" / "package.json"
    manifest.write_text(package(postinstall="node setup.js"))
    auto = PolicyState(workspace, "build", "auto")
    quiet = edit(workspace, "packages/web/package.json", '"1.0.0"', '"1.0.1"')
    assert evaluate(auto, quiet)["decision"] == "allow"
    changed = edit(workspace, "packages/web/package.json", "node setup.js", "sh x.sh")
    assert evaluate(auto, changed)["request"]["notes"] == [
        "Runs later outside Gear Fifth: package managers run the postinstall script of "
        "package.json on install."
    ]
    # The file changed after the action was prepared: what it changes cannot be judged.
    manifest.write_text(package())
    assert "may run install scripts" in evaluate(auto, quiet)["request"]["notes"][0]


@pytest.fixture
def isolated(lab):
    reason = unavailable(lab.workspace)
    if reason is not None:
        pytest.skip(f"OS command isolation is unavailable here: {reason}")


async def test_auto_writes_an_ordinary_package_json_change_without_a_question(
    lab, isolated, agent_for
):
    (lab.workspace / "package.json").write_text(package())
    replies = [
        call("read", {"path": "package.json"}, "r"),
        call("write", {"path": "package.json", "content": package(lint="eslint .")}, "w1"),
        call("write", {"path": "src.js", "content": "export {}\n"}, "w2"),
        answer(),
    ]
    user = User()
    run = agent_for(replies, user, approval="auto")
    report = await run.run()
    assert not user.asked and report["stop"] == "completed"
    assert "eslint" in (lab.workspace / "package.json").read_text()


# A declined action is not asked again, and the third decline ends the task


def test_a_declined_action_is_refused_until_the_next_task(workspace):
    policy = PolicyState(workspace, "build", "always")
    action, other = command(workspace, "rm notes.txt"), command(workspace, "rm other.txt")
    assert policy.decline(action) == 1
    refused = evaluate(policy, action)
    assert refused["decision"] == "deny"
    assert refused["error"]["code"] == "approval_rejected"
    assert refused["error"]["message"].splitlines()[0] == DECLINED_EARLIER
    assert evaluate(policy, other)["decision"] == "ask"
    policy.begin_task()
    assert evaluate(policy, action)["decision"] == "ask" and policy.declines == 0


def test_a_remembered_answer_for_a_site_never_covers_a_page_declined_in_the_task(workspace):
    from gearfifth.tools import web

    policy = PolicyState(workspace, "build", "remember")

    def fetch(url):
        call_ = {"id": "f", "name": "web_fetch", "arguments": {"url": url, "start": 0}}
        return prepared(call_, ["network"], workspace, grant="web_fetch https://a.test")

    declined, other = fetch("https://a.test/declined"), fetch("https://a.test/other")
    policy.evaluate(declined, web.SPEC)
    policy.decline(declined)
    request = policy.evaluate(other, web.SPEC)["request"]
    policy.resolve(request["id"], other, {"decision": "approve", "scope": "session"})
    assert policy.evaluate(fetch("https://a.test/third"), web.SPEC) == {"decision": "allow"}
    refused = policy.evaluate(declined, web.SPEC)
    assert refused["decision"] == "deny"
    assert refused["error"]["message"].splitlines()[0] == DECLINED_EARLIER
    policy.begin_task()
    assert policy.evaluate(declined, web.SPEC) == {"decision": "allow"}


@pytest.mark.parametrize("approval", ["remember", "always"])
async def test_the_third_declined_question_ends_the_task_before_any_later_call(
    lab, agent_for, approval
):
    batch = [
        {
            "type": "tool_call",
            "call": {"id": f"c{n}", "name": "shell", "arguments": {"command": text}},
        }
        for n, text in enumerate(["touch a", "touch b", "touch c", "touch d"])
    ]
    replies = [batch + [{"type": "done", "stop": {"kind": "tool_use"}}], answer("unused")]
    user = User("n", "n", "n", "y")
    run = agent_for(replies, user, approval=approval)
    report = await run.run()
    assert len(user.asked) == 3 and report["stop"] == "declined"
    assert run.results()[3]["output"] == "Not run: Task stopped after the user declined 3 actions"
    assert len(run.provider.requests) == 1 and not list(lab.workspace.iterdir())


async def test_everyday_approvals_and_a_few_declines_leave_the_task_running(lab, agent_for):
    texts = ["touch a", "touch b", "rm a", "touch c", "touch d", "rm b", "touch e"]
    user = User("y", "y", "n", "y", "y", "n", "y")
    run = agent_for([*[shell(text, f"c{n}") for n, text in enumerate(texts)], answer()], user)
    report = await run.run()
    assert report["stop"] == "completed" and len(user.asked) == len(texts)
    assert sorted(path.name for path in lab.workspace.iterdir()) == ["a", "b", "c", "d", "e"]
    assert not run.kinds("warning")
    # A new task starts counting again.
    run.provider.replies = iter([shell("rm c", "x1"), shell("rm d", "x2"), answer()])
    user.answers = ["n", "n"]
    assert (await run.run("more"))["stop"] == "completed"


async def test_answers_gear_fifth_gives_for_the_user_are_not_declines(lab, agent_for):
    texts = ["touch a", "touch b", "touch c", "touch d"]

    def json_mode(request):
        json_mode.asked += 1
        return {"decision": "reject", "note": "Interactive approval is unavailable in JSON mode"}

    json_mode.asked = 0
    replies = [*[shell(text, f"c{n}") for n, text in enumerate(texts)], shell("touch a", "again")]
    run = agent_for([*replies, answer()], json_mode)
    report = await run.run()
    assert report["stop"] == "completed" and json_mode.asked == len(texts) + 1
    assert {r["output"] for r in run.results()} == {
        "Not run: No one could be asked to approve this action: interactive approval is "
        "unavailable in JSON mode."
    }
    assert report["unresolved"][0] == (
        "Run: touch a not run: no one could be asked to approve it: interactive approval is "
        "unavailable in JSON mode"
    )


# Each way an action goes unapproved is told as what it was.
STOPPED_TOLD = "Not run: The task was stopped before this question was answered."


async def test_a_question_nobody_can_answer_is_not_a_decline(lab, agent_for):
    run = agent_for([shell("touch a", "c1"), shell("touch a", "c2"), answer()], None)
    report = await run.run()
    assert [r["output"] for r in run.results()] == [
        "Not run: No one could be asked to approve this action."
    ] * 2
    assert report["unresolved"] == ["Run: touch a not run: no one could be asked to approve it"] * 2
    assert report["stop"] == "completed" and run.agent.policy.declines == 0


async def test_stopping_at_a_question_is_not_a_decline(lab, agent_for):
    cancel = asyncio.Event()

    async def stopped(request):
        cancel.set()  # as Esc does: the stop arrives, then the answer
        return {"decision": "reject", "note": "Task stopped by user"}

    run = agent_for([shell("touch a", "c1"), answer()], stopped)
    report = await run.run(cancel=cancel)
    assert report["stop"] == "cancelled" and run.agent.policy.declines == 0
    assert run.results()[0]["output"] == STOPPED_TOLD
    assert report["unresolved"][0] == "Run: touch a not run: the task stopped before you answered"


async def test_a_closing_connection_is_a_stop_not_a_decline(lab, agent_for):
    cancel = asyncio.Event()

    async def closing(request):
        # A server that closes stops the task first, then answers what is open.
        cancel.set()
        await asyncio.sleep(0)
        return {"decision": "reject"}

    run = agent_for([shell("touch a", "c1"), answer()], closing)
    report = await run.run(cancel=cancel)
    assert run.results()[0]["output"] == STOPPED_TOLD and run.agent.policy.declines == 0
    assert report["stop"] == "cancelled"


async def test_a_question_withdrawn_by_a_correction_is_not_a_decline(lab, agent_for):
    holder = {}

    async def corrected(request):
        if len(corrected.asked) == 0:
            corrected.asked.append(request)
            await holder["run"].agent.steer("Use b instead")
            await asyncio.Event().wait()
        corrected.asked.append(request)
        return {"decision": "reject", "note": "User declined"}

    corrected.asked = []
    run = agent_for([shell("touch a", "c1"), shell("touch a", "c2"), answer()], corrected)
    holder["run"] = run
    report = await run.run()
    told = run.results()[0]["output"]
    assert told == (
        "Not run: The user corrected the task while this question was open; reconsider this action."
    )
    assert report["unresolved"][0] == "Run: touch a not run: your correction withdrew the question"
    # Not remembered as declined: the identical action is a question again.
    assert len(corrected.asked) == 2 and run.agent.policy.declines == 1


@pytest.mark.parametrize("answer_", [False, {"decision": "reject", "scope": "once"}])
async def test_a_deny_from_a_client_is_a_decline(lab, agent_for, answer_):
    """Desktop, VS Code and ACP answer a denial without a note; it is the user's no."""
    run = agent_for([shell("touch a", "c1"), answer()], lambda request: answer_)
    report = await run.run()
    assert run.results()[0]["output"] == TOLD_DECLINED
    assert report["unresolved"] == ["Run: touch a not run: you declined it"]
    assert run.agent.policy.declines == 1


TOLD_DECLINED = (
    "Not run: The user declined to approve this action.\n"
    "Do not try to reach the same result another way; ask the user what they want instead."
)


def test_the_policy_says_who_did_not_approve(workspace):
    policy = PolicyState(workspace, "build", "always")
    action = command(workspace, "touch a")
    for response, message in (
        ({"decision": "reject", "note": "User declined"}, "Not approved by the user"),
        ({"decision": "reject"}, "Not approved by the user"),
        (
            {"decision": "reject", "note": "Interactive approval is unavailable in JSON mode"},
            "Not approved: Interactive approval is unavailable in JSON mode",
        ),
    ):
        request = evaluate(policy, action)["request"]
        with pytest.raises(GearFifthError) as refused:
            policy.resolve(request["id"], action, response)
        assert refused.value.message == message


# A remembered answer covers the script content it was given for


@pytest.mark.parametrize(
    "text, expected",
    [
        ("./build.sh", ["build.sh"]),
        ("sh build.sh --all", ["build.sh"]),
        ("bash -x build.sh", ["build.sh"]),
        ("python3 -u tool.py data.csv", ["tool.py"]),
        ("/usr/bin/python3 tool.py", ["tool.py"]),
        ("A=1 env -i B=2 node tool.js", ["tool.js"]),
        ("source env.sh && . env.sh", ["env.sh"]),
        ("make && ./bin/run.sh | tee out.txt", ["bin/run.sh"]),
        ("sh build.sh > out.txt 2>&1", ["build.sh"]),
        ("python3 -m pytest tool.py", []),
        ("cat build.sh", []),
        ("npm test", []),
        ("node ../outside.js", []),
        # Options of each interpreter: code, a value, or a file that runs too.
        ("bash -e build.sh", ["build.sh"]),
        ("sh -e build.sh", ["build.sh"]),
        ("bash -euo pipefail build.sh", ["build.sh"]),
        ("bash -o pipefail -O extglob build.sh", ["build.sh"]),
        ("bash --rcfile rc.sh build.sh", ["rc.sh", "build.sh"]),
        ("python3 -E tool.py", ["tool.py"]),
        ("python3 -W ignore tool.py", ["tool.py"]),
        ("python3 -Wignore -X dev -u tool.py data.csv", ["tool.py"]),
        ("python3 -c 'print(1)' tool.py", []),
        ("node -r ./setup.js tool.js", ["setup.js", "tool.js"]),
        ("node --test --experimental-vm-modules tool.js", ["tool.js"]),
        ("node -e 'require(1)' tool.js", []),
        ("tsx watch tool.ts", ["tool.ts"]),
        ("perl -w tool.pl", ["tool.pl"]),
        ("ruby -e 'puts 1'", []),
        ("php -f tool.php", ["tool.php"]),
        ("lua -e 'x=1' tool.lua", ["tool.lua"]),
        # Programs that run the command after them.
        ("timeout 5 sh build.sh", ["build.sh"]),
        ("timeout -s KILL --preserve-status 5 sh build.sh", ["build.sh"]),
        ("nice sh build.sh", ["build.sh"]),
        ("nice -n 5 nohup ./build.sh", ["build.sh"]),
        ("time python3 tool.py", ["tool.py"]),
        ("/usr/bin/env -u HOME NAME=1 bash build.sh", ["build.sh"]),
        ("command -v sh", []),
        # Inline code of a shell and eval are read as commands.
        ("sh -c 'sh build.sh'", ["build.sh"]),
        ("bash -lc 'cd web && ./build.sh'", ["build.sh", "web/build.sh"]),
        ("eval 'python3 tool.py'", ["tool.py"]),
        # Standard input from a file, and folders a cd names.
        ("sh < build.sh", ["build.sh"]),
        ("cd web && python3 tool.py", ["tool.py", "web/tool.py"]),
        ("(cd web && ./build.sh) && ./build.sh", ["build.sh", "web/build.sh"]),
        ("if sh build.sh; then echo ok; fi", ["build.sh"]),
        # Everyday commands that run no workspace script.
        ("pytest -q tests/test_app.py", []),
        ("cargo test", []),
        ("git status && git diff", []),
        ("cd web && npm test", []),
        ("echo $HOME > out.txt", []),
        ("ls *.py | wc -l", []),
        ("echo hi | python3 -c 'import sys; print(sys.stdin.read())'", []),
    ],
)
def test_the_files_a_command_runs(workspace, text, expected):
    (workspace / "web").mkdir(exist_ok=True)
    found = script_files(workspace, command(workspace, text))
    assert found == [str(workspace / name) for name in expected]
    # Each of these can be remembered with s.
    policy = PolicyState(workspace, "build", "remember")
    assert evaluate(policy, command(workspace, text))["request"]["scopes"] == ["once", "session"]


def test_finding_a_local_executable_does_not_make_it_a_recognized_script(workspace):
    action = command(workspace, "make && ./bin/run | tee out.txt")
    assert script_files(workspace, action) == [str(workspace / "bin/run")]
    policy = PolicyState(workspace, "build", "remember")
    assert evaluate(policy, action)["request"]["scopes"] == ["once"]


@pytest.mark.parametrize(
    "text",
    [
        "sh 'unbalanced",
        "sh $SCRIPT",
        "./scripts/$NAME.sh",
        "bash ./*.sh",
        '"$PYTHON" tool.py',
        "sh $(echo build.sh)",
        "cat build.sh | sh",
        "curl -s localhost:9 | bash",
        "cat build.sh | (sh)",
        "cd $DIR && ./build.sh",
        "cd - && sh build.sh",
        "ruby -C sub tool.rb",
        "timeout --weird 5 sh build.sh",
        "env -S 'sh build.sh'",
        'bash -c "$CMD"',
    ],
)
def test_a_command_whose_files_cannot_be_read_is_never_remembered(workspace, text):
    action = command(workspace, text)
    assert script_files(workspace, action) is None
    policy = PolicyState(workspace, "build", "remember")
    request = evaluate(policy, action)["request"]
    assert request["scopes"] == ["once"]
    # A session answer, which the question does not offer, is refused and kept nowhere.
    with pytest.raises(GearFifthError):
        policy.resolve(request["id"], action, {"decision": "approve", "scope": "session"})
    assert not policy.grants
    assert evaluate(policy, action)["decision"] == "ask"


def test_a_remembered_answer_is_dropped_when_its_script_changes_by_any_route(workspace):
    script = workspace / "build.sh"
    script.write_text("echo one\n")
    policy = PolicyState(workspace, "build", "remember")
    action = command(workspace, "sh build.sh")
    request = evaluate(policy, action)["request"]
    policy.resolve(request["id"], action, {"decision": "approve", "scope": "session"})
    assert evaluate(policy, action)["decision"] == "allow"
    script.write_text("echo one\n")  # the same content: still covered
    assert evaluate(policy, action)["decision"] == "allow"
    script.write_text("echo two\n")
    assert evaluate(policy, action)["decision"] == "ask"
    script.write_text("echo one\n")  # dropped for good, not restored by content
    assert evaluate(policy, action)["decision"] == "ask"


async def test_a_remembered_command_stays_remembered_through_everyday_edits(lab, agent_for):
    (lab.workspace / "notes.txt").write_text("one\n")
    replies = [
        call("write", {"path": "build.sh", "content": "cat notes.txt\n"}, "w"),
        shell("sh build.sh", "c1"),
        shell("cat notes.txt", "c2"),
        call("read", {"path": "notes.txt"}, "r"),
        call("edit", {"path": "notes.txt", "old": "one", "new": "two"}, "e"),
        shell("sh build.sh", "c3"),
        shell("cat notes.txt", "c4"),
        answer(),
    ]
    user = User("y", "s", "s", "y")
    run = agent_for(replies, user, approval="remember")
    await run.run()
    # Editing a file the commands read, not run, keeps both remembered answers.
    assert len(user.asked) == 4
    assert [r["output"] for r in run.results()][-2:] == ["two\nexit 0"] * 2


async def test_a_script_changed_by_a_command_is_asked_again(lab, agent_for):
    (lab.workspace / "build.sh").write_text("echo one\n")
    replies = [
        shell("sh build.sh", "c1"),
        shell("printf 'echo two\\n' > build.sh", "c2"),
        shell("sh build.sh", "c3"),
        answer(),
    ]
    user = User("s", "y", "n")
    run = agent_for(replies, user, approval="remember")
    await run.run()
    assert len(user.asked) == 3 and run.results()[2]["is_error"]


# A command question names what reaches outside the workspace


@pytest.mark.parametrize(
    "text, note",
    [
        ("rm -rf ../sibling", "Names paths outside the workspace: ../sibling"),
        ("cp out.txt /tmp/copy.txt", "Names paths outside the workspace: /tmp/copy.txt"),
        ("cat ~/.zshrc", "Names paths outside the workspace: ~/.zshrc"),
        ("ls ~other/x", "Names paths outside the workspace: ~other/x"),
        ("make --prefix=../out", "Names paths outside the workspace: ../out"),
        ("echo x >/etc/hosts.bak", "Names paths outside the workspace: /etc/hosts.bak"),
        ("sh -c 'rm -rf ../a'", "Names paths outside the workspace: ../a"),
        ("cat ~/.ssh/id_ed25519", "Names credential files: ~/.ssh/id_ed25519"),
        ("cat .env", "Names credential files: .env"),
        ("cat ~/.config/gh/hosts.yml", "Names credential files: ~/.config/gh/hosts.yml"),
        ("rm -rf .git", "Names Gear Fifth or Git data: .git"),
        (
            'printf x >> "${HOME}/.gearfifth/config.toml"',
            "Names Gear Fifth or Git data: ${HOME}/.gearfifth/config.toml",
        ),
        (
            "cat ../a ../b ../c ../d ~/.netrc",
            "Names credential files: ~/.netrc; paths outside the workspace: ../a, ../b, ../c …",
        ),
        ("cat '../a\"b'", 'Names paths outside the workspace: "../a\\"b"'),
        ('git commit -m "move ../docs / notes"', "Names paths outside the workspace: ../docs"),
    ],
)
def test_a_command_question_names_what_it_reaches(workspace, text, note):
    assert reach_note(workspace, command(workspace, text)) == note
    asked = evaluate(PolicyState(workspace, "build", "always"), command(workspace, text))
    # A label's line, such as "Cannot be undone: ...", may come first.
    assert asked["request"]["notes"][-1:] == [note] and "\n" not in note


@pytest.mark.parametrize(
    "text",
    [
        "ls -la",
        "git status && git diff HEAD..main",
        "python3 -m pytest -q tests/",
        "cat src/app.py 2>/dev/null",
        'grep -rn "/api/v1" src > /dev/null',
        "awk '/start/ {print}' log.txt",
        "rm -rf build && mkdir -p build/out",
        "/usr/bin/env python3 --version",
        "cp .env.example settings.txt",
        "curl -s https://example.test/x -o page.html",
        "sed -i 's/a/b/' notes.txt",
        "git log --format=%H",
        "cat 'unbalanced",
    ],
)
def test_an_everyday_command_question_has_no_reach_note(workspace, text):
    (workspace / "src").mkdir(exist_ok=True)
    assert reach_note(workspace, command(workspace, text)) is None
    asked = evaluate(PolicyState(workspace, "build", "always"), command(workspace, text))
    # Only a label's line ("Cannot be undone: ..."), never a reach note.
    labels = ("Cannot be undone: ", "Could not be checked: ")
    notes = asked["request"].get("notes", [])
    assert all(note.startswith(labels) for note in notes)
    assert asked["request"]["reason"] == "\n".join(
        ["This action can change files, run a command, or access the network", *notes]
    )


def test_a_path_inside_the_workspace_through_home_has_no_note(lab):
    inside = os.path.relpath(lab.workspace, lab.home)
    action = command(lab.workspace, f"cat ~/{inside}/notes.txt $HOME/{inside}/x")
    assert reach_note(lab.workspace, action) is None
    (lab.workspace / "link").symlink_to(lab.outside)
    linked = command(lab.workspace, "cat link/other.txt")
    assert reach_note(lab.workspace, linked) == (
        "Names paths outside the workspace: link/other.txt"
    )
