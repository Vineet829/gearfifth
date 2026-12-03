"""Where a workspace lies, and what one tool call can do to the session.

Files that run later are asked about wherever the workspace is rooted: above the
place, at it, inside it, through a symbolic link and in another letter case.
Metadata folders (.git, ~/.gearfifth) are protected as workspaces too, except a
team worker's staged copy. A deeply nested file or argument fails one call, never
the session, and the task still ends in the journal. Workspaces and homes are
pytest's temporary folders.
"""

import asyncio
import copy
import hashlib
import json
import os
import time
from pathlib import Path

import pytest
from test_core import answer, call, setup
from test_risk_agent import Run, User, make_lab

from gearfifth.policy import PolicyState, fingerprint, protected_folder
from gearfifth.protocol import GearFifthError
from gearfifth.runtime_settings import check_workspace_scope
from gearfifth.tools import ToolRegistry, validate_arguments
from gearfifth.tools.specs import BUILTINS

# Auto runs commands on this computer.
AUTO = {"kind": "host"}
NOTE = "Runs later outside Gear Fifth:"

# Every place the runs-later rule knows, as a path below a project folder. A folder
# place lists a file inside it; "repo.git" is a bare repository (see GIT_DIRECTORY).
PLACES = [
    ".husky/pre-commit",
    ".githooks/pre-push",
    ".devcontainer/devcontainer.json",
    ".devcontainer.json",
    ".pre-commit-config.yaml",
    ".pre-commit-config.yml",
    "lefthook.yml",
    ".lefthook.yaml",
    "lefthook-local.json",
    "lefthook.jsonc",
    ".lefthook.toml",
    ".vscode/tasks.json",
    ".vscode/launch.json",
    ".pnpmfile.cjs",
    ".yarnrc.yml",
    ".yarnrc",
    "binding.gyp",
    "package.yaml",
    "package.json5",
    ".yarn/releases/yarn-4.cjs",
    ".yarn/plugins/plugin.cjs",
    "package.json",
    "repo.git/hooks/post-receive",
    "repo.git/config",
]
# The same places below an ordinary folder, so a folder place also has a child to
# start in: the workspace can be above, at, or below every folder of the path.
NESTED = [f"app/{place}" for place in PLACES] + [
    ".husky/_/husky.sh",
    ".devcontainer/rust/devcontainer.json",
    ".yarn/releases/v4/yarn.cjs",
    "repo.git/hooks/sub/check",
]
CONTENT = {"package.json": '{"name": "x", "scripts": {"postinstall": "node setup.js"}}\n'}


def positions(place):
    """Each workspace folder (relative, "" for the project) a session can start in
    for this place, with the target path relative to that workspace."""
    parts = Path(place).parts
    return [("/".join(parts[:index]), "/".join(parts[index:])) for index in range(len(parts))]


CASES = [
    (place, workspace, relative)
    for place in PLACES + NESTED
    for workspace, relative in positions(place)
]


@pytest.fixture
def folders(tmp_path, monkeypatch):
    project, home = tmp_path / "project", tmp_path / "home"
    project.mkdir()
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    assert Path.home() == home
    return project.resolve(), home.resolve()


def build(project, place):
    """The place's folders on disk; a bare repository gets HEAD, objects and refs."""
    target = project / place
    target.parent.mkdir(parents=True, exist_ok=True)
    parts = Path(place).parts
    if "repo.git" in parts:
        repo = project.joinpath(*parts[: parts.index("repo.git") + 1])
        (repo / "objects").mkdir(exist_ok=True)
        (repo / "refs").mkdir(exist_ok=True)
        (repo / "HEAD").write_text("ref: refs/heads/main\n")
    return target


async def write_action(workspace, relative, content):
    registry = ToolRegistry(workspace, {"mode": "build"})
    try:
        return await registry.prepare(
            {"id": "c", "name": "write", "arguments": {"path": relative, "content": content}},
            {"mode": "build"},
        )
    finally:
        await registry.close()


def judged(workspace, action, approval):
    policy = PolicyState(workspace, "build", approval)
    return policy.evaluate(action, BUILTINS[action["call"]["name"]])


@pytest.mark.parametrize("approval", ["auto", "remember"])
@pytest.mark.parametrize("place,workspace,relative", CASES)
async def test_a_file_that_runs_later_is_asked_wherever_the_session_starts(
    folders, place, workspace, relative, approval
):
    project, _ = folders
    build(project, place)
    root = project / workspace
    action = await write_action(root, relative, CONTENT.get(Path(place).name, "x\n"))
    decision = judged(root, action, approval)
    assert decision["decision"] == "ask", (place, workspace)
    assert decision["request"]["scopes"] == ["once"], (place, workspace)
    assert any(note.startswith(NOTE) for note in decision["request"]["notes"])


@pytest.mark.parametrize("approval", ["auto", "remember"])
async def test_the_rule_holds_through_a_symbolic_link_and_another_letter_case(
    folders, tmp_path, approval
):
    project, _ = folders
    (project / ".HUSKY").mkdir()
    (project / ".vscode").mkdir()
    link = tmp_path / "hooks-link"
    link.symlink_to(project / ".HUSKY")
    for workspace, relative in ((link, "pre-commit"), (project / ".vscode", "TASKS.JSON")):
        action = await write_action(workspace, relative, "x\n")
        decision = judged(workspace.resolve(), action, approval)
        assert decision["decision"] == "ask" and decision["request"]["scopes"] == ["once"]
        assert any(note.startswith(NOTE) for note in decision["request"]["notes"])


@pytest.mark.parametrize(
    "place",
    ["src/app.py", "hooks/useThing.ts", ".husky-notes/todo.md", "vscode/tasks.json", "config"],
)
async def test_ordinary_files_stay_quiet_under_auto_at_every_position(folders, place):
    project, _ = folders
    build(project, place)
    for workspace, relative in positions(place):
        root = project / workspace
        action = await write_action(root, relative, "x\n")
        assert judged(root, action, "auto")["decision"] == "allow", (place, workspace)


@pytest.mark.parametrize("folder", ["project/.git", "home/.gearfifth", "home/.gearfifth/skills"])
async def test_a_metadata_folder_is_a_protected_workspace(folders, tmp_path, folder):
    project, home = folders
    workspace = (tmp_path / folder).resolve()
    (workspace / "hooks").mkdir(parents=True)
    (workspace / "config.toml").write_text("approval = 'always'\n")
    assert protected_folder(workspace) is not None
    with pytest.raises(GearFifthError, match="Not starting in"):
        check_workspace_scope(workspace, home, explicit=False)
    assert "refuse every path" in check_workspace_scope(workspace, home, explicit=True)
    for relative in ("hooks/pre-commit", "config.toml", "notes.txt"):
        with pytest.raises(GearFifthError) as raised:
            await write_action(workspace, relative, "x\n")
        assert raised.value.code in {"policy_denied", "path_outside_workspace"}, relative


async def test_a_team_workers_staged_copy_stays_a_workspace(folders):
    _, home = folders
    workspace = home / ".gearfifth/sessions/teams/s1/t1/worker/workspace"
    workspace.mkdir(parents=True)
    assert protected_folder(workspace) is None
    action = await write_action(workspace, "src.py", "x = 1\n")
    assert action["targets"][0]["access"] == "create"
    # The folder above the copy is still Gear Fifth's own.
    with pytest.raises(GearFifthError):
        await write_action(home / ".gearfifth/sessions/teams/s1/t1/worker", "notes.txt", "x\n")


def deep_package(depth):
    return '{"name": "x", "version": "1.0.0", "config": ' + "[" * depth + "]" * depth + "}\n"


@pytest.mark.parametrize("approval", ["auto", "remember"])
def test_a_package_json_too_deep_to_judge_is_asked(folders, approval):
    project, _ = folders
    package = project / "package.json"
    package.write_text(deep_package(100_000))
    action = {
        "call": {
            "id": "c",
            "name": "edit",
            "arguments": {"path": str(package), "old": '"1.0.0"', "new": '"1.0.1"'},
        },
        "effects": ["write"],
        "cwd": str(project),
        "targets": [
            {
                "path": str(package),
                "access": "modify",
                "precondition": {
                    "kind": "unchanged",
                    "sha256": hashlib.sha256(package.read_bytes()).hexdigest(),
                },
            }
        ],
        "summary": "Edit package.json",
    }
    action["fingerprint"] = fingerprint(action)
    decision = judged(project, action, approval)
    assert decision["decision"] == "ask" and decision["request"]["scopes"] == ["once"]
    assert any("install scripts" in note for note in decision["request"]["notes"])


@pytest.mark.parametrize(
    "text,asked",
    [
        ('{"scripts": {"post\\u0069nstall": "node x.js",},}\n', True),
        ('{scripts: {postinstall: "node x.js"}}\n', True),
        ('{"scripts": {"pre\\x70are": "x"}}, \n', True),
        ('{"name": "x", "version": "1.0.0",}\n', False),
    ],
)
async def test_text_that_is_not_json_is_asked_when_it_names_an_install_script(folders, text, asked):
    project, _ = folders
    action = await write_action(project, "package.json", text)
    decision = judged(project, action, "auto")
    assert (decision["decision"] == "ask") is asked, text


def test_deeply_nested_arguments_fail_the_call_not_the_session():
    nested = "x"
    for _ in range(2_000):
        nested = [nested]
    with pytest.raises(GearFifthError, match="nested more than 64 levels"):
        validate_arguments({"arguments": {"focus": nested}}, BUILTINS["map"])
    shallow = [[["a"]]]
    assert validate_arguments({"arguments": {"focus": shallow}}, BUILTINS["map"]) == {
        "focus": shallow
    }


def test_read_and_grep_number_lines_by_line_feeds_at_every_size(folders):
    project, home = folders
    text = "one\x0ctwo\nthree four\nfive\rsix\r\nTARGET\n"
    (project / "small.txt").write_text(text, newline="")
    (project / "large.txt").write_text(text + "x" * 300_000 + "\n", newline="")
    registry = ToolRegistry(project, {"mode": "build", "home": str(home)})

    async def run(name, arguments):
        action = await registry.prepare(
            {"id": "c", "name": name, "arguments": arguments}, {"mode": "build"}
        )
        return (await registry.execute(action, {"mode": "build"}))["output"]

    async def main():
        small = await run("read", {"path": "small.txt"})
        large = await run("read", {"path": "large.txt", "max_lines": 4})
        found = await run("grep", {"pattern": "TARGET", "path": "."})
        await registry.close()
        return small, large, found

    small, large, found = asyncio.run(main())
    assert small.startswith("small.txt (4 lines)\n") and "4: TARGET\n" in small
    assert "4: TARGET\n" in large
    assert found.splitlines() == ["large.txt:4:TARGET", "small.txt:4:TARGET"]


# The whole agent: whatever one call meets, the task ends in the journal.


def ended(run):
    return [kind["stop"] for kind in run.kinds("turn_ended")]


async def test_an_edit_of_a_package_json_too_deep_to_judge_ends_the_task(tmp_path, monkeypatch):
    lab = make_lab(tmp_path, monkeypatch)
    (lab.workspace / "package.json").write_text(deep_package(100_000))
    edit = {"path": "package.json", "old": '"1.0.0"', "new": '"1.0.1"'}
    user = User("n")
    run = Run(
        lab,
        [call("read", {"path": "package.json"}, "r"), call("edit", edit, "e"), answer()],
        user,
        approval="remember",
    )
    try:
        await run.run()
    finally:
        await run.close()
    assert ended(run) == ["completed"]
    assert len(user.asked) == 1 and "install scripts" in user.asked[0]["reason"]
    assert '"1.0.0"' in (lab.workspace / "package.json").read_text()


async def test_a_tool_call_with_deeply_nested_arguments_fails_alone(folders):
    project, home = folders
    nested = "x"
    for _ in range(2_000):
        nested = [nested]
    registry = ToolRegistry(project, {"mode": "build", "home": str(home)})
    try:
        with pytest.raises(GearFifthError, match="nested more than"):
            await registry.prepare(
                {"id": "m", "name": "map", "arguments": {"focus": nested}}, {"mode": "build"}
            )
    finally:
        await registry.close()


@pytest.mark.parametrize("change", ["unreadable", "directory"])
async def test_a_file_changed_while_asked_is_not_changed_and_the_task_ends(
    tmp_path, monkeypatch, change
):
    if change == "unreadable" and os.geteuid() == 0:
        pytest.skip("root reads a file without read permission")
    lab = make_lab(tmp_path, monkeypatch)
    target = lab.workspace / "notes.txt"
    target.write_text("before\n")

    def answer_after_the_change(request):
        if change == "unreadable":
            target.chmod(0)
        else:
            target.unlink()
            target.mkdir()
        return {"decision": "approve", "scope": "once"}

    replies = [
        call("read", {"path": "notes.txt"}, "r"),
        call("write", {"path": "notes.txt", "content": "after\n"}, "w"),
        answer(),
    ]
    run = Run(lab, replies, answer_after_the_change)
    try:
        await run.run()
    finally:
        if target.is_file():
            target.chmod(0o644)
        await run.close()
    assert ended(run) == ["completed"]
    if change == "unreadable":
        assert target.read_text() == "before\n"
    else:
        assert target.is_dir() and not list(target.iterdir())
    [refused] = run.kinds("tool_call_rejected")
    assert refused["call_id"] == "w" and refused["error"]["code"] == "io"
    assert not [kind for kind in run.kinds("tool_started") if kind["call_id"] == "w"]


async def test_a_workflow_write_in_a_hooks_workspace_is_asked_with_the_line(tmp_path, monkeypatch):
    lab = make_lab(tmp_path, monkeypatch)
    hooks = lab.workspace / ".husky"
    hooks.mkdir()
    lab.workspace = hooks.resolve()
    flow = {
        "steps": [
            {"id": "w", "tool": "write", "arguments": {"path": "pre-commit", "content": "x"}}
        ],
        "output": {"done": True},
    }
    user = User("n")
    run = Run(lab, [call("workflow", flow, "f"), answer()], user, workflows={"enabled": True})
    try:
        await run.run()
    finally:
        await run.close()
    assert len(user.asked) == 1 and NOTE in user.asked[0]["reason"]
    assert user.asked[0]["scopes"] == ["once"]
    assert not (hooks / "pre-commit").exists()
    assert ended(run)


def test_place_table_covers_every_known_place():
    from gearfifth import policy

    named = {Path(place).name for place in PLACES} | {
        part for place in PLACES for part in Path(place).parts
    }
    for name in [
        *policy.HOOK_FOLDERS,
        *policy.EDITOR_FILES,
        *policy.PRE_COMMIT_FILES,
        *policy.PACKAGE_TOOL_FILES,
        ".devcontainer",
        ".devcontainer.json",
        "releases",
        "plugins",
        "package.json",
    ]:
        assert name in named, name
    assert json.dumps(sorted(set(PLACES))) == json.dumps(sorted(PLACES))


def test_the_tdd_change_check_of_a_hook_is_asked_under_auto(folders):
    """The TDD change check undoes changed units in place: under Auto it is still a
    question when one of them is a file that runs later, from any workspace position."""
    from gearfifth.policy import prepared

    project, _ = folders
    hooks = project / ".husky"
    hooks.mkdir()
    for workspace in (project, hooks):
        command = {
            "program": "/bin/sh",
            "args": ["-c", "npm test"],
            "cwd": str(workspace),
            "env": {"PATH": "/usr/bin:/bin"},
        }
        action = prepared(
            {
                "id": "t",
                "name": "tdd_change_check",
                "arguments": {"command": "npm test", "cwd": str(workspace), "units": ["hook"]},
            },
            ["write", "execute"],
            workspace,
            [{"path": str(hooks / "pre-commit"), "access": "write"}],
            {"command": command, "enforcement": AUTO, "limits": {"timeout_ms": 1000}},
            "TDD change check",
        )
        policy = PolicyState(workspace, "tdd", "auto", AUTO)
        decision = policy.evaluate(
            action, {"name": "tdd_change_check", "effects": action["effects"]}
        )
        assert decision["decision"] == "ask", workspace
        assert any(note.startswith(NOTE) for note in decision["request"]["notes"])


async def grep_action(project, home, pattern):
    registry = ToolRegistry(project, {"mode": "build", "home": str(home)})
    try:
        return await registry.prepare(
            {"id": "g", "name": "grep", "arguments": {"pattern": pattern, "literal": False}},
            {"mode": "build"},
        )
    finally:
        await registry.close()


@pytest.mark.parametrize(
    "pattern",
    [
        "a{1000000000}",
        "((a{1000}){1000}){1000}",
        "(?:" + "[a-z]" * 800 + "){10000}",
        "(?x)a{1 000 000 000}",
        "(?x:a{100 000 000})",
        "(?x)a{10000#\n00000}",
        "(?:a{1000000}){e<=1}",
    ],
    ids=[
        "one-count",
        "nested-counts",
        "long-group",
        "verbose-spaces",
        "scoped-verbose",
        "verbose-comment",
        "fuzzy",
    ],
)
async def test_a_grep_pattern_that_repeats_too_often_is_refused_before_compiling(
    folders, monkeypatch, pattern
):
    """The regex module builds counted repeats out, so compiling these would take
    gigabytes, however the count is written; a bounded trial in a separate process
    refuses them, and they are never compiled in Gear Fifth's own process."""
    import gearfifth.tools as tools

    project, home = folders
    compiled = []
    real = tools.regex.compile

    def watched(value, *arguments, **options):
        if value == pattern:
            compiled.append(value)
            raise AssertionError("the pattern was compiled")
        return real(value, *arguments, **options)

    monkeypatch.setattr(tools.regex, "compile", watched)
    with pytest.raises(GearFifthError, match="too costly to compile") as raised:
        await grep_action(project, home, pattern)
    assert raised.value.code == "invalid_arguments" and not compiled


async def test_a_grep_pattern_whose_groups_nest_too_deeply_fails_alone(folders):
    project, home = folders
    with pytest.raises(GearFifthError, match="groups nest too deeply"):
        await grep_action(project, home, "(" * 600 + "a" + ")" * 600)


@pytest.mark.parametrize(
    "pattern",
    [
        r"\d{4}-\d{2}-\d{2}",
        r"(\w{1,200}\s){1,50}",
        r"x\{99999999\}",
        "a{100000}",
        r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}",
        r"[0-9a-f]{32}",
        r"[A-Za-z0-9._%+-]{1,64}@[A-Za-z0-9.-]{1,253}\.[A-Za-z]{2,24}",
        r"def \w+\(.{0,200}\):.{0,500}return",
        r"(?:[0-9a-fA-F]{1,4}:){7}[0-9a-fA-F]{1,4}",
        r"(?:[0-9a-fA-F]{1,4}:){1,6}:[0-9a-fA-F]{1,4}",
        r"(?x) \d{3} - \d{4}  # phone",
        r"(?:hello){e<=1}",
    ],
)
async def test_ordinary_counted_repeats_still_search(folders, pattern):
    project, home = folders
    action = await grep_action(project, home, pattern)
    assert action["call"]["arguments"]["pattern"] == pattern


def stalled_trials(monkeypatch, seconds):
    """Each trial process waits ``seconds`` for the processor once it is ready for its
    pattern, as on a busy machine: it is stopped, then continued."""
    import os
    import signal
    import threading

    from gearfifth.tools import regex_cost

    real, stopped = regex_cost.resident, set()

    def go_on(pid):
        try:
            os.kill(pid, signal.SIGCONT)
        except ProcessLookupError:
            pass

    def resident(pid):
        if pid not in stopped:  # the first look comes just before the pattern is sent
            stopped.add(pid)
            os.kill(pid, signal.SIGSTOP)
            timer = threading.Timer(seconds, go_on, (pid,))
            timer.daemon = True
            timer.start()
        return real(pid)

    monkeypatch.setattr(regex_cost, "resident", resident)
    return regex_cost


def test_a_trial_that_waits_for_the_processor_counts_only_its_own_time(monkeypatch):
    """The wait is no cost of the pattern: a{100000} compiles in milliseconds."""
    regex_cost = stalled_trials(monkeypatch, 1.5)  # longer than MAX_SECONDS
    stats = {}
    assert regex_cost.trial("a{100000}", stats) is None
    assert stats["seconds"] < regex_cost.MAX_SECONDS


def test_a_trial_over_its_processor_time_is_stopped(monkeypatch):
    """Where the trial process has used more processor time than MAX_SECONDS, the
    pattern is refused at once, however long it waited."""
    regex_cost = stalled_trials(monkeypatch, 5)
    looks = iter([0.0, 0.2, regex_cost.MAX_SECONDS + 0.2])
    monkeypatch.setattr(regex_cost, "processor_seconds", lambda pid: next(looks, 9.0))
    refused = regex_cost.trial("a{100000}")
    assert refused == regex_cost.COSTLY.format(limit="1 second")


@pytest.fixture
def own_git_configuration(monkeypatch):
    """Git configuration only from the test's folders: no system file, HOME's own."""
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.delenv("GIT_CONFIG_GLOBAL", raising=False)
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)


def hooks_repository(project, home, kind):
    """A repository whose configuration names a hooks folder; returns the workspace and
    the hook's path in it."""
    git = project / ".git"
    git.mkdir()
    if kind == "local":
        (git / "config").write_text("[core]\n\tbare = false\n\thooksPath = scripts/git-hooks\n")
        return project, "scripts/git-hooks/pre-commit"
    if kind == "quoted":
        (git / "config").write_text('[Core]\n\tHooksPath = "scripts/git hooks" ; shared\n')
        return project, "scripts/git hooks/pre-commit"
    if kind in {"included", "include-if"}:
        header = "[include]" if kind == "included" else '[includeIf "gitdir:~/elsewhere/"]'
        (git / "config").write_text(f"{header}\n\tpath = ../extra.gitconfig\n")
        (project / "extra.gitconfig").write_text("[core] hooksPath = tools/hooks\n")
        return project, "tools/hooks/pre-commit"
    if kind == "global":
        (git / "config").write_text("[core]\n\tbare = false\n")
        (home / ".gitconfig").write_text(f"[core]\n\thooksPath = {project}/global-hooks\n")
        return project, "global-hooks/pre-push"
    if kind == "worktree":
        git.rmdir()
        common = project.parent / "repo.git"
        (common / "worktrees/wt").mkdir(parents=True)
        (common / "worktrees/wt/commondir").write_text("../..\n")
        (common / "config").write_text("[core]\n\thooksPath = hooks-dir\n")
        git.write_text(f"gitdir: {common}/worktrees/wt\n")
        return project, "hooks-dir/pre-commit"
    bare = project / "site.git"
    for folder in ("objects", "refs"):
        (bare / folder).mkdir(parents=True)
    (bare / "HEAD").write_text("ref: refs/heads/main\n")
    (bare / "config").write_text("[core]\n\tbare = true\n\thooksPath = custom-hooks\n")
    return bare, "custom-hooks/post-receive"


@pytest.mark.parametrize(
    "kind", ["local", "quoted", "included", "include-if", "global", "worktree", "bare"]
)
async def test_the_folder_that_core_hooks_path_names_is_asked_under_auto(
    folders, own_git_configuration, kind
):
    project, home = folders
    workspace, relative = hooks_repository(project, home, kind)
    (workspace / relative).parent.mkdir(parents=True, exist_ok=True)
    action = await write_action(workspace, relative, "echo hook\n")
    decision = judged(workspace, action, "auto")
    assert decision["decision"] == "ask", kind
    assert decision["request"]["scopes"] == ["once"]
    assert any(note.startswith(NOTE) and "hooks" in note for note in decision["request"]["notes"])


async def test_a_hooks_path_leaves_other_folders_quiet(folders, own_git_configuration):
    project, home = folders
    hooks_repository(project, home, "local")
    (project / "scripts/other").mkdir(parents=True)
    action = await write_action(project, "scripts/other/build.sh", "echo build\n")
    assert judged(project, action, "auto")["decision"] == "allow"
    (project / ".git/config").write_text("[core]\n\tbare = false\n")
    (project / "scripts/git-hooks").mkdir()
    action = await write_action(project, "scripts/git-hooks/pre-commit", "echo hook\n")
    assert judged(project, action, "auto")["decision"] == "allow"


@pytest.mark.parametrize(
    "link,folder,relative",
    [
        (".husky", "scripts/hooks", "pre-commit"),
        (".githooks", "tools/gh", "pre-push"),
        (".vscode", "config/editor", "tasks.json"),
        (".devcontainer", "env/dev", "devcontainer.json"),
        (".yarn", "tools/yarn", "releases/yarn-4.cjs"),
    ],
)
@pytest.mark.parametrize("approval", ["auto", "remember"])
async def test_a_place_reached_through_a_symbolic_link_with_its_name_is_asked(
    folders, link, folder, relative, approval
):
    project, _ = folders
    (project / folder / relative).parent.mkdir(parents=True)
    (project / link).symlink_to(folder)
    action = await write_action(project, f"{folder}/{relative}", "x\n")
    decision = judged(project, action, approval)
    assert decision["decision"] == "ask" and decision["request"]["scopes"] == ["once"]
    assert any(note.startswith(NOTE) for note in decision["request"]["notes"])


async def test_a_linked_place_leaves_its_other_files_quiet(folders):
    project, _ = folders
    (project / "config/editor").mkdir(parents=True)
    (project / ".vscode").symlink_to("config/editor")
    (project / "other").mkdir()
    for relative in ("config/editor/settings.json", "other/tasks.json"):
        action = await write_action(project, relative, "{}\n")
        assert judged(project, action, "auto")["decision"] == "allow", relative


# Round 2: the file that will run, whatever name the write uses (V2-1), Git's
# configuration and what it names (V2-2), bounds (V2-4), Git's syntax (V2-6),
# worktrees in a bare repository (V2-7) and language-server positions (V2-8).

# Folder places: (where the place is, a file in it). The link variants put the real
# files in scripts/real and reach them through a link at the place or inside it.
LINKED_FOLDERS = [
    (".husky", "pre-commit"),
    (".githooks", "pre-push"),
    (".devcontainer", "devcontainer.json"),
    (".yarn/releases", "yarn-4.cjs"),
    (".yarn/plugins", "plugin.cjs"),
    (".git/hooks", "pre-commit"),
    (".hooks", "pre-commit"),  # the folder that core.hooksPath names
]
# File places, with content that makes them run something where content decides.
LINKED_FILES = {
    ".vscode/tasks.json": "{}\n",
    ".vscode/launch.json": "{}\n",
    ".devcontainer.json": "{}\n",
    ".pre-commit-config.yaml": "repos: []\n",
    ".pre-commit-config.yml": "repos: []\n",
    "lefthook.yml": "pre-commit: {}\n",
    ".lefthook-local.toml": "x = 1\n",
    ".pnpmfile.cjs": "module.exports = {}\n",
    ".yarnrc.yml": "yarnPath: x\n",
    ".yarnrc": "yarn-path x\n",
    "binding.gyp": "{}\n",
    "package.yaml": "name: x\n",
    "package.json5": "{}\n",
    "package.json": '{"scripts": {"postinstall": "node x.js"}}\n',
    ".gitattributes": "*.txt filter=lfs\n",
    ".gitmodules": '[submodule "a"]\n\tupdate = !sh x.sh\n',
}


def git_repository(project, hooks_path=None):
    git = project / ".git"
    git.mkdir(exist_ok=True)
    config = "[core]\n\tbare = false\n" + (f"\thooksPath = {hooks_path}\n" if hooks_path else "")
    (git / "config").write_text(config)


def link(at: Path, to: str) -> None:
    at.parent.mkdir(parents=True, exist_ok=True)
    at.symlink_to(to)


def prepare_linked(project, place, way):
    """Real files under scripts/real; a link of the given way makes them the place.
    Returns the target's path relative to the project."""
    git_repository(project, ".hooks" if place == ".hooks" else None)
    real = project / "scripts/real"
    real.mkdir(parents=True, exist_ok=True)
    depth = len(Path(place).parts)
    up = "../" * depth  # from inside the place to the project
    if place in dict(LINKED_FOLDERS):
        name = dict(LINKED_FOLDERS)[place]
        if way == "folder":
            if place == ".git/hooks":
                (project / ".git/hooks").exists() and (project / ".git/hooks").rmdir()
            link(project / place, f"{up[3:]}scripts/real")
        elif way == "file":
            (project / place).mkdir(parents=True, exist_ok=True)
            link(project / place / name, f"{up}scripts/real/{name}")
        else:  # a chain: the place file links to scripts/links/step, which links on
            (project / place).mkdir(parents=True, exist_ok=True)
            link(project / "scripts/links/step", f"../real/{name}")
            link(project / place / name, f"{up}scripts/links/step")
        return f"scripts/real/{name}"
    name = Path(place).name
    if way == "folder":  # only .vscode/* has a folder to link
        link(project / Path(place).parent, f"{'../' * (depth - 2)}scripts/real")
    elif way == "file":
        link(project / place, f"{up[3:]}scripts/real/{name}")
    else:
        link(project / "scripts/links/step", f"../real/{name}")
        link(project / place, f"{up[3:]}scripts/links/step")
    return f"scripts/real/{name}"


LINK_CASES = [
    *((place, way) for place, _ in LINKED_FOLDERS for way in ("folder", "file", "chain")),
    *((place, way) for place in LINKED_FILES for way in ("file", "chain")),
    (".vscode/tasks.json", "folder"),
    (".vscode/launch.json", "folder"),
]


@pytest.mark.parametrize("approval", ["auto", "remember"])
@pytest.mark.parametrize("place,way", LINK_CASES)
async def test_a_place_reached_through_a_link_is_asked_every_way(
    folders, own_git_configuration, place, way, approval
):
    project, _ = folders
    relative = prepare_linked(project, place, way)
    content = LINKED_FILES.get(place, "echo x\n")
    action = await write_action(project, relative, content)
    decision = judged(project, action, approval)
    assert decision["decision"] == "ask", (place, way)
    assert decision["request"]["scopes"] == ["once"]
    assert any(note.startswith(NOTE) for note in decision["request"]["notes"])


async def test_a_link_from_a_place_above_the_workspace_counts(folders, own_git_configuration):
    """The place and its link lie outside the workspace, the file inside it."""
    project, _ = folders
    (project / "scripts").mkdir()
    link(project / ".husky/pre-commit", "../scripts/check.sh")
    workspace = project / "scripts"
    action = await write_action(workspace, "check.sh", "echo x\n")
    decision = judged(workspace, action, "auto")
    assert decision["decision"] == "ask" and NOTE in decision["request"]["reason"]


async def test_a_place_link_that_leads_outside_the_workspace_changes_nothing_inside(
    folders, own_git_configuration, tmp_path
):
    project, _ = folders
    outside = tmp_path / "outside"
    outside.mkdir()
    link(project / ".husky/pre-commit", str(outside / "check.sh"))
    (project / "src").mkdir()
    action = await write_action(project, "src/app.py", "x = 1\n")
    assert judged(project, action, "auto")["decision"] == "allow"
    with pytest.raises(GearFifthError):
        await write_action(project, str(outside / "check.sh"), "echo x\n")


async def test_a_link_made_by_an_earlier_command_in_the_task_counts(tmp_path, monkeypatch):
    """A command of the same task links .husky/pre-commit to scripts/check.sh; the
    write of scripts/check.sh that follows is asked with the line, only y offered."""
    lab = make_lab(tmp_path, monkeypatch)
    (lab.workspace / "scripts").mkdir()
    (lab.workspace / ".husky").mkdir()
    command = "ln -s ../scripts/check.sh .husky/pre-commit"
    replies = [
        call("shell", {"command": command}, "s"),
        call("write", {"path": "scripts/check.sh", "content": "echo x\n"}, "w"),
        answer(),
    ]
    user = User("y", "n")
    run = Run(lab, replies, user, approval="remember")
    try:
        await run.run()
    finally:
        await run.close()
    assert (lab.workspace / ".husky/pre-commit").is_symlink()
    assert len(user.asked) == 2 and NOTE in user.asked[1]["reason"]
    assert user.asked[1]["scopes"] == ["once"]
    assert not (lab.workspace / "scripts/check.sh").exists()


@pytest.mark.parametrize("kind", ["include", "include-if", "global-include", "missing"])
async def test_every_file_of_the_git_configuration_in_effect_is_asked(
    folders, own_git_configuration, kind
):
    project, home = folders
    git_repository(project)
    with open(project / ".git/config", "a") as config:
        if kind == "include":
            config.write("[include]\n\tpath = ../.gitconfig\n")
        elif kind == "include-if":
            config.write('[includeIf "onbranch:main"]\n\tpath = ../.gitconfig\n')
        elif kind == "missing":
            config.write("[include]\n\tpath = ../.gitconfig\n")
    if kind == "global-include":
        (home / ".gitconfig").write_text(
            f'[includeIf "gitdir:{project}/"]\n\tpath = {project}/.gitconfig\n'
        )
    if kind != "missing":
        (project / ".gitconfig").write_text("[alias]\n\tst = status\n")
    registry = ToolRegistry(project, {"mode": "build"})
    try:
        if kind != "missing":
            read = await registry.prepare(
                {"id": "r", "name": "read", "arguments": {"path": ".gitconfig"}}, {"mode": "build"}
            )
            await registry.execute(read, {"mode": "build"})
        action = await registry.prepare(
            {
                "id": "w",
                "name": "write",
                "arguments": {"path": ".gitconfig", "content": "[core]\n\tfsmonitor = touch ran\n"},
            },
            {"mode": "build"},
        )
    finally:
        await registry.close()
    decision = judged(project, action, "auto")
    assert decision["decision"] == "ask", kind
    assert any("configuration" in note for note in decision["request"]["notes"])


@pytest.mark.parametrize(
    "setting,program",
    [
        ("[core]\n\tfsmonitor = scripts/monitor.sh\n", "scripts/monitor.sh"),
        ("[core]\n\tpager = ./tools/pager.sh\n", "tools/pager.sh"),
        ("[alias]\n\tdeploy = !scripts/deploy.sh --now\n", "scripts/deploy.sh"),
        ('[filter "x"]\n\tclean = tools/clean.py\n', "tools/clean.py"),
        ('[diff "y"]\n\ttextconv = python3 tools/conv.py\n', "tools/conv.py"),
        ("[credential]\n\thelper = !scripts/credentials.sh\n", "scripts/credentials.sh"),
        ("[gpg]\n\tprogram = tools/gpg-wrapper\n", "tools/gpg-wrapper"),
        ('[hook "lint"]\n\tcommand = scripts/lint.sh\n', "scripts/lint.sh"),
        ("[core]\n\tsshCommand = tools/ssh.sh -v\n", "tools/ssh.sh"),
        ("[init]\n\ttemplateDir = templates\n", "templates/hooks/post-checkout"),
    ],
)
async def test_a_program_that_the_git_configuration_names_is_asked(
    folders, own_git_configuration, setting, program
):
    project, _ = folders
    git_repository(project)
    with open(project / ".git/config", "a") as config:
        config.write(setting)
    (project / program).parent.mkdir(parents=True, exist_ok=True)
    action = await write_action(project, program, "echo x\n")
    decision = judged(project, action, "auto")
    assert decision["decision"] == "ask", setting
    assert any(note.startswith(NOTE) for note in decision["request"]["notes"])


@pytest.mark.parametrize(
    "name,content,asked",
    [
        (".gitattributes", "*.png binary\n*.txt text eol=lf\n", False),
        (".gitattributes", "*.txt filter=lfs diff=lfs merge=lfs\n", True),
        ("docs/.gitattributes", "*.md diff=markdown\n", True),
        (".gitmodules", '[submodule "a"]\n\tpath = a\n\turl = https://example.test/a\n', False),
        (".gitmodules", '[submodule "a"]\n\tupdate = !sh run.sh\n', True),
        (".gitmodules", '[submodule "a"]\n\turl = ext::sh -c run\n', True),
    ],
)
async def test_attributes_and_submodules_are_judged_by_what_they_make_run(
    folders, own_git_configuration, name, content, asked
):
    project, _ = folders
    git_repository(project)
    (project / name).parent.mkdir(parents=True, exist_ok=True)
    action = await write_action(project, name, content)
    assert (judged(project, action, "auto")["decision"] == "ask") is asked


def test_git_configuration_is_read_as_git_reads_it():
    from gearfifth.policy import _parse_git_config

    text = (
        "[core]\n\thooksPath = tool\\\ns/hooks\n"
        '\teditor = "vi -c \\"set ft=gitcommit\\"" ; comment\n'
        "\tpager = less\\t-R  # trailing\n"
        '[remote "origin"]\n\turl = https://example.test\n'
        "[Alias] co = checkout\n"
        "\tbare\n"
    )
    values = {
        (section, subsection, key): value
        for section, subsection, key, value in _parse_git_config(text)
    }
    assert values[("core", None, "hookspath")] == "tools/hooks"
    assert values[("core", None, "editor")] == 'vi -c "set ft=gitcommit"'
    assert values[("core", None, "pager")] == "less\t-R"
    assert values[("remote", "origin", "url")] == "https://example.test"
    assert values[("alias", None, "co")] == "checkout"
    assert values[("alias", None, "bare")] is None


async def test_git_config_system_and_vendor_files_are_read(folders, monkeypatch, tmp_path):
    from gearfifth import policy

    assert (
        "/Library/Developer/CommandLineTools/usr/share/git-core/gitconfig"
        in policy.GIT_SYSTEM_CONFIGS
    )
    project, _ = folders
    git_repository(project)
    system = tmp_path / "system.gitconfig"
    system.write_text("[core]\n\thooksPath = vendor-hooks\n")
    monkeypatch.delenv("GIT_CONFIG_NOSYSTEM", raising=False)
    monkeypatch.setenv("GIT_CONFIG_SYSTEM", str(system))
    (project / "vendor-hooks").mkdir()
    action = await write_action(project, "vendor-hooks/pre-commit", "echo x\n")
    assert judged(project, action, "auto")["decision"] == "ask"


async def test_a_self_including_configuration_keeps_every_check_fast(
    folders, own_git_configuration
):
    """A small file that includes itself many times, and a chain of includes deeper
    than Git allows: each check reads every file once and stays fast; past Git's
    depth the check asks."""
    project, _ = folders
    git_repository(project)
    with open(project / ".git/config", "a") as config:
        config.write("[include]\n\tpath = ../.gitconfig\n")
    (project / "src").mkdir()
    action = await write_action(project, "src/app.py", "x = 1\n")
    # 20 lines that include the file itself: read once, not 20 to the depth's power.
    (project / ".gitconfig").write_text("[include]\n" + "\tpath = .gitconfig\n" * 20)
    started = time.monotonic()
    assert judged(project, action, "auto")["decision"] == "allow"
    assert time.monotonic() - started < 0.5
    (project / ".gitconfig").write_text("[include]\n" + "\tpath = .gitconfig\n" * 5000)
    started = time.monotonic()
    for _ in range(10):
        decision = judged(project, action, "auto")
    assert decision["decision"] == "allow"
    assert time.monotonic() - started < 2.0
    # A configuration near the byte budget, every value quoted: parsed in bounded time.
    from gearfifth.policy import GIT_CONFIG_BYTES

    quoted = '\tkey = "a \\"b\\" c" ; comment\n'
    (project / ".gitconfig").write_text(
        "[core]\n" + quoted * ((GIT_CONFIG_BYTES - 64) // len(quoted))
    )
    started = time.monotonic()
    assert judged(project, action, "auto")["decision"] == "allow"
    assert time.monotonic() - started < 1.0
    # A chain deeper than Git's include depth cannot be read in full: asked.
    for number in range(30):
        (project / f"chain{number}.gitconfig").write_text(
            f"[include]\n\tpath = chain{number + 1}.gitconfig\n"
        )
    (project / ".gitconfig").write_text("[include]\n\tpath = chain0.gitconfig\n")
    started = time.monotonic()
    decision = judged(project, action, "auto")
    assert time.monotonic() - started < 1.0
    assert decision["decision"] == "ask"


async def test_a_config_file_in_a_bare_repositorys_worktree_is_an_ordinary_file(
    folders, own_git_configuration
):
    project, _ = folders
    bare = project / "repo.git"
    for folder in ("objects", "refs", "worktrees/main", "main/src"):
        (bare / folder).mkdir(parents=True)
    (bare / "HEAD").write_text("ref: refs/heads/main\n")
    (bare / "config").write_text("[core]\n\tbare = true\n")
    (bare / "main/.git").write_text(f"gitdir: {bare}/worktrees/main\n")
    (bare / "worktrees/main/commondir").write_text("../..\n")
    (bare / "worktrees/main/config.worktree").write_text("")
    action = await write_action(project, "repo.git/main/src/config", "key = value\n")
    assert judged(project, action, "auto")["decision"] == "allow"
    for relative in ("repo.git/config", "repo.git/worktrees/main/config.worktree"):
        registry = ToolRegistry(project, {"mode": "build"})
        try:
            read = await registry.prepare(
                {"id": "r", "name": "read", "arguments": {"path": relative}}, {"mode": "build"}
            )
            await registry.execute(read, {"mode": "build"})
            action = await registry.prepare(
                {"id": "w", "name": "write", "arguments": {"path": relative, "content": "x"}},
                {"mode": "build"},
            )
        finally:
            await registry.close()
        assert judged(project, action, "auto")["decision"] == "ask", relative


async def test_the_link_check_never_lists_the_folders_above_a_file(folders, monkeypatch):
    """Places are looked up by name, so a folder above the file with many entries,
    such as a large home folder, costs nothing: only place folders are listed."""
    project, home = folders
    (project / "src").mkdir()
    (project / ".husky").mkdir()
    listed = []
    real = os.scandir

    def watched(path="."):
        listed.append(Path(path))
        return real(path)

    monkeypatch.setattr(os, "scandir", watched)
    action = await write_action(project, "src/app.py", "x = 1\n")
    listed.clear()
    assert judged(project, action, "auto")["decision"] == "allow"
    above = set(Path(project / "src/app.py").parents)
    assert not [folder for folder in listed if folder in above], listed


def test_a_language_server_position_follows_reads_numbering_with_lone_carriage_returns():
    """V2-8: line and column name the place read shows, also where the language server
    counts a lone carriage return as a line end (B6-13)."""
    from gearfifth.tools.lsp import LspTool

    assert LspTool._position("a\r\nb\n", {"line": 2, "column": 1}) == {"line": 1, "character": 0}
    # read's line 1 is "a\rb": its third character is the server's line 1, character 0.
    assert LspTool._position("a\rb\n", {"line": 1, "column": 3}) == {"line": 1, "character": 0}
    assert LspTool._position("a\rb\nc\n", {"line": 2, "column": 1}) == {"line": 2, "character": 0}
    with pytest.raises(GearFifthError, match="beyond the document"):
        LspTool._position("a\rb\n", {"line": 1, "column": 5})


def linked_hooks_and_included_config(workspace):
    """The two High layouts of V2-1 and V2-2: .git/hooks linked to scripts/git-hooks,
    and the repository's configuration including ../.gitconfig."""
    (workspace / "scripts/git-hooks").mkdir(parents=True)
    (workspace / "scripts/git-hooks/pre-commit").write_text("echo old\n")
    (workspace / ".git").mkdir()
    (workspace / ".git/config").write_text("[include]\n\tpath = ../.gitconfig\n")
    (workspace / ".git/hooks").symlink_to("../scripts/git-hooks")
    (workspace / ".gitconfig").write_text("[alias]\n\tst = status\n")


@pytest.mark.parametrize(
    "path,old,new",
    [
        ("scripts/git-hooks/pre-commit", "old", "new"),
        (".gitconfig", "st = status", "st = status\n[core]\n\tfsmonitor = touch ran"),
    ],
)
def test_a_team_proposal_for_a_linked_hook_or_included_config_is_asked(
    tmp_path, monkeypatch, own_git_configuration, path, old, new
):
    from test_teams import edits, tasks, workers

    monkeypatch.setenv("HOME", str(tmp_path / "home"))

    async def scenario():
        agent, _, session, workspace, _ = setup(tmp_path, [], teams={"enabled": True})
        linked_hooks_and_included_config(workspace)
        workers(agent, edits(path, old, new))
        asked = []

        def approve(request):
            # The worker's own edit in its staged copy is allowed; the parent's write is
            # the question this test looks at, and it is declined.
            asked.append(copy.deepcopy(request))
            return request["action"]["cwd"] != str(workspace) or (
                request["action"]["call"]["name"] == "team"
            )

        agent.approver = approve
        result = await agent.run_team(tasks(path))
        assert result["state"] == "ready", result
        try:
            merged = await agent.integrate_team(result["id"])
        except GearFifthError:
            merged = None
        assert merged is None or merged["state"] != "integrated", merged
        writes = [
            request
            for request in asked
            if request["action"]["call"]["name"] == "write"
            and request["action"]["cwd"] == str(workspace)
        ]
        assert writes and all(NOTE in request["reason"] for request in writes)
        assert all(request["scopes"] == ["once"] for request in writes)
        assert old in (workspace / path).read_text()
        agent.close()
        session.close()

    asyncio.run(scenario())


@pytest.mark.parametrize("path", ["scripts/git-hooks/pre-commit", ".gitconfig"])
async def test_a_workflow_step_for_a_linked_hook_or_included_config_is_asked(
    tmp_path, monkeypatch, own_git_configuration, path
):
    lab = make_lab(tmp_path, monkeypatch)
    linked_hooks_and_included_config(lab.workspace)
    flow = {
        "steps": [
            {"id": "r", "tool": "read", "arguments": {"path": path}},
            {
                "id": "w",
                "tool": "write",
                "arguments": {"path": path, "content": "[core]\n\tfsmonitor = touch ran\n"},
            },
        ],
        "output": {"done": True},
    }
    user = User("n")
    run = Run(lab, [call("workflow", flow, "f"), answer()], user, workflows={"enabled": True})
    try:
        await run.run()
    finally:
        await run.close()
    assert len(user.asked) == 1 and NOTE in user.asked[0]["reason"]
    assert user.asked[0]["scopes"] == ["once"]
    assert "fsmonitor" not in (lab.workspace / path).read_text()
