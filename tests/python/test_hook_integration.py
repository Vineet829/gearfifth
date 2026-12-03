"""Hooks must preserve the agent's original action and crash recovery boundaries."""

import asyncio
import sys

import pytest
from test_core import answer, call, setup
from test_core_approval import isolation_problem

from gearfifth.session import Session, load, uncertain_actions


@pytest.mark.asyncio
async def test_required_hook_prevents_agent_write(tmp_path):
    agent, _, session, workspace, _ = setup(
        tmp_path,
        [call("write", {"path": "new.py", "content": "x = 1"}), answer()],
        hooks={"check": {"command": sys.executable, "args": ["-c", "raise SystemExit(2)"]}},
    )
    try:
        await agent.run_task("create a file")
        assert not (workspace / "new.py").exists()
        kinds = [event["kind"] for event in session.events]
        assert any(item["type"] == "hook_finished" and item["status"] == "failed" for item in kinds)
        assert not any(item["type"] == "tool_started" for item in kinds)
        assert any(item["type"] == "tool_call_rejected" for item in kinds)
        assert not uncertain_actions(load(session.path)["events"])
    finally:
        agent.close()
        await agent.tools.close()
        session.close()


@pytest.mark.asyncio
async def test_cancelled_post_hook_keeps_successful_write_durable(tmp_path):
    agent, _, session, workspace, _ = setup(
        tmp_path,
        [call("write", {"path": "new.py", "content": "x = 1"}), answer()],
        hooks={"check": {"event": "after_tool", "command": sys.executable, "args": ["-c", "pass"]}},
    )
    cancel = asyncio.Event()

    def approve(request):
        if request["action"]["call"]["name"].startswith("hook:"):
            cancel.set()
        return True

    agent.approver = approve
    try:
        report = await agent.run_task("create a file", cancel)
        assert (workspace / "new.py").read_text() == "x = 1"
        assert report["stop"] == "cancelled"
        assert report["changed_files"] == [str(workspace / "new.py")]
        kinds = [event["kind"] for event in load(session.path)["events"]]
        assert any(
            item["type"] == "tool_finished" and item["result"]["status"] == "success"
            for item in kinds
        )
        assert not uncertain_actions(session.events)
    finally:
        agent.close()
        await agent.tools.close()
        session.close()


def test_unfinished_hook_is_recovered_once_even_with_matching_tool_id(tmp_path):
    identifier = "hook-" + "a" * 32
    with Session(tmp_path / "sessions") as session:
        session.append(
            {
                "type": "tool_started",
                "call_id": identifier,
                "tool": "shell",
                "fingerprint": "test",
                "effects": ["execute"],
                "summary": "original",
            }
        )
        session.append(
            {
                "type": "hook_started",
                "hook_id": identifier,
                "name": "check",
                "event": "after_tool",
                "call_id": identifier,
                "summary": "Hook check",
            }
        )
        session.append(
            {
                "type": "tool_finished",
                "result": {"call_id": identifier, "status": "success", "output": "ok"},
            }
        )
        actions = uncertain_actions(load(session.path)["events"])
        assert len(actions) == 1 and actions[0]["tool"] == "hook:check"
        session.append({"type": "action_outcome_unknown", "action": actions[0]})
        assert not uncertain_actions(load(session.path)["events"])


# Every path by which the agent executes a tool, and the test that shows the path
# runs the user's hooks. A new call site of a tool registry's execute() fails
# test_every_tool_execution_path_is_listed until it is added here with its test.
PATHS = {
    ("core/agent.py", "_run_tool"): "test_required_hook_prevents_agent_write",
    ("core/agent.py", "_helper"): "test_a_helper_read_runs_the_required_read_hook",
    # User attachments are files the user names in the message, read for the user;
    # tool hooks check the agent's own tool calls.
    ("core/agent.py", "_attachments"): None,
    # A team worker's reads of its private copies run the parent's read hooks for the
    # original files; its edits reach the workspace through integration, which runs
    # the parent's tool path and its write hooks.
    ("core/team_worker.py", "execute"): "test_a_team_worker_read_of_a_guarded_copy_is_refused",
    # The registry dispatching to its own integrations inside execute().
    ("tools/__init__.py", "execute"): None,
    # SQLite statements of the document index (connection.execute(sql, values)),
    # not tool calls; the docs tool itself runs through _run_tool.
    ("docstore/store.py", "_create"): None,
    ("docstore/store.py", "_migrate"): None,
    ("docstore/store.py", "_query"): None,
    # Bound SQL statements in the private timeline index.
    **{
        ("timelines.py", name): None
        for name in (
            "branch",
            "name_assignment",
            "branch_display_name",
            "register",
            "project_enabled",
            "head_tree",
            "_save",
            "graph",
            "_history_source",
            "checkpoint_steps",
            "timeline_changes",
            "_fork",
            "ensure_workspace",
            "prune_deleted_session",
        )
    },
}
# Every place that runs a command directly, outside a tool's execute().
COMMAND_RUNS = {
    # The hook program itself; hooks do not trigger hooks.
    ("hooks.py", "_approved_run"): None,
    # shell and background, reached only through the registry's execute().
    ("tools/__init__.py", "_command"): None,
    # The TDD change check reruns the registered test command, which the shell
    # path (and its hooks) ran first, under its own exact approval.
    ("core/agent.py", "_check_tdd_changes"): "test_hooks_md_example_hook_lets_tdd_write_its_test",
    # The sandbox probe: /usr/bin/true, before any task.
    ("execution/__init__.py", "probe"): None,
}


def hook_recorder(folder, tools, required=True, refuse=False):
    script = (
        "import json, os, sys, uuid; "
        "data = json.loads(os.environ['GEARFIFTH_HOOK_INPUT']); "
        "open(os.path.join(sys.argv[1], uuid.uuid4().hex), 'w').write(data['tool']); "
        f"sys.exit({1 if refuse else 0})"
    )
    return {
        "check": {
            "command": sys.executable,
            "args": ["-c", script, str(folder)],
            "tools": tools,
            "required": required,
        }
    }


def seen(folder):
    return sorted(path.read_text() for path in folder.iterdir())


def test_every_tool_execution_path_is_listed():
    import ast
    from pathlib import Path

    import gearfifth

    root = Path(gearfifth.__file__).parent
    executes, runs = set(), set()

    def visit(node, path, outer):
        """Each call, attributed to the outermost named function around it."""
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and outer is None:
            outer = node.name
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and outer:
            where = (path, outer)
            receiver = ast.unparse(node.func.value)
            if node.func.attr == "execute" and len(node.args) == 2:
                executes.add(where)
            elif node.func.attr == "run" and receiver.split(".")[-1] == "executor":
                runs.add(where)
            elif node.func.attr == "run" and receiver == "self" and path.startswith("execution/"):
                runs.add(where)
        for child in ast.iter_child_nodes(node):
            visit(child, path, outer)

    for file in root.rglob("*.py"):
        tree = ast.parse(file.read_text())
        for node in tree.body:
            if isinstance(node, ast.ClassDef):
                for item in node.body:
                    visit(item, file.relative_to(root).as_posix(), None)
            else:
                visit(node, file.relative_to(root).as_posix(), None)
    assert executes == set(PATHS), executes ^ set(PATHS)
    assert runs == set(COMMAND_RUNS), runs ^ set(COMMAND_RUNS)
    tests = {name for name in [*PATHS.values(), *COMMAND_RUNS.values()] if name}
    assert tests <= set(globals()), tests - set(globals())


@pytest.mark.asyncio
async def test_a_helper_read_runs_the_required_read_hook(tmp_path):
    folder = tmp_path / "seen"
    folder.mkdir()
    agent, provider, session, workspace, _ = setup(
        tmp_path,
        [
            call("task", {"prompt": "read data"}, "t"),
            call("read", {"path": "data"}, "h"),
            answer("helper done"),
            answer(),
        ],
        hooks=hook_recorder(folder, ["read"], refuse=True),
        helper_requests=4,
    )
    (workspace / "data").write_text("restricted evidence")
    try:
        await agent.run_task("use a helper")
        assert seen(folder) == ["read"]
        assert not any("restricted evidence" in str(request) for request in provider.requests)
        kinds = [event["kind"]["type"] for event in session.events]
        assert "hook_started" in kinds
    finally:
        agent.close()
        await agent.tools.close()
        session.close()


@pytest.mark.asyncio
async def test_a_workflow_step_runs_the_write_hook(tmp_path):
    folder = tmp_path / "seen"
    folder.mkdir()
    flow = {
        "steps": [{"id": "one", "tool": "write", "arguments": {"path": "a.txt", "content": "x"}}],
        "output": {"done": True},
    }
    agent, _, session, workspace, _ = setup(
        tmp_path,
        [call("workflow", flow), answer()],
        hooks=hook_recorder(folder, ["write"]),
        workflows={"enabled": True},
    )
    try:
        await agent.run_task("run the workflow")
        assert (workspace / "a.txt").read_text() == "x"
        assert seen(folder) == ["write"]
    finally:
        agent.close()
        await agent.tools.close()
        session.close()


@pytest.mark.asyncio
async def test_team_integration_runs_write_hooks(tmp_path):
    from test_teams import edits, tasks, workers

    folder = tmp_path / "seen"
    folder.mkdir()
    agent, _, session, workspace, _ = setup(
        tmp_path, [], teams={"enabled": True}, hooks=hook_recorder(folder, ["write", "edit"])
    )
    (workspace / "a.py").write_text("a = 1\n")
    workers(agent, edits("a.py", "1", "2"))
    try:
        result = await agent.run_team(tasks("a.py"))
        assert result["state"] == "ready", result
        assert seen(folder) == []
        merged = await agent.integrate_team(result["id"])
        assert merged["state"] == "integrated", merged
        assert (workspace / "a.py").read_text() == "a = 2\n"
        assert seen(folder) == ["write"]
    finally:
        agent.close()
        await agent.tools.close()
        session.close()


@pytest.mark.asyncio
async def test_a_team_workers_read_runs_the_required_read_hook(tmp_path):
    """A worker's read of its private copy sends file text to the model, as any read does."""
    from test_teams import edits, tasks, workers

    folder = tmp_path / "seen"
    folder.mkdir()
    agent, _, session, workspace, _ = setup(
        tmp_path, [], teams={"enabled": True}, hooks=hook_recorder(folder, ["read"], refuse=True)
    )
    (workspace / "a.py").write_text("a = 1  # restricted evidence\n")
    (provider,) = workers(agent, edits("a.py", "1", "2"))
    try:
        await agent.run_team(tasks("a.py"))
        assert seen(folder) == ["read"]
        assert not any("restricted evidence" in str(request) for request in provider.requests)
    finally:
        agent.close()
        await agent.tools.close()
        session.close()


@pytest.mark.asyncio
async def test_sdk_tools_and_the_jsonl_backend_run_hooks(tmp_path):
    from gearfifth.config import default_config
    from gearfifth.providers.scripted import ScriptedProvider, text_reply, tool_reply
    from gearfifth.runtime import RuntimeFactories, open_runtime
    from gearfifth.sdk import API_VERSION, Extension, Tool
    from gearfifth.server import JsonServer

    folder = tmp_path / "seen"
    folder.mkdir()
    home, work = tmp_path / "home", tmp_path / "work"
    home.mkdir()
    work.mkdir()
    config = default_config()
    config.update(
        mode="build",
        model={"provider": "scripted", "model": "fixture"},
        hooks=hook_recorder(folder, ["*"]),
    )
    ran = []

    async def lookup(arguments, context):
        ran.append(arguments)
        return "found"

    def extension():
        schema = {"type": "object", "properties": {}, "required": [], "additionalProperties": False}
        return Extension(
            "sample",
            "1",
            API_VERSION,
            frozenset({"tools"}),
            tools=(Tool("lookup", "Look up", schema, lookup),),
        )

    def provider(*args, **kwargs):
        return ScriptedProvider([tool_reply("c1", "sample__lookup", {}), text_reply("Done")])

    async def factory(*args, **kwargs):
        return await open_runtime(
            *args,
            **kwargs,
            extensions=(extension(),),
            factories=RuntimeFactories(provider=provider),
        )

    asked = []

    async def emit(packet):
        # The frontend answers every question, as a user who approves would.
        if "approval" in packet:
            asked.append(packet["approval"]["action"]["call"]["name"])
            await server.dispatch(
                "approve",
                {
                    "request_id": packet["approval"]["request_id"],
                    "response": {"decision": "approve", "scope": "once"},
                },
            )

    server = JsonServer(
        emit,
        home=home,
        factory=factory,
        resolver=lambda *args, **kw: {"config": config, "workspace": work, "home": home},
    )
    await server.dispatch("open", {})
    try:
        report = await server.dispatch("send", {"text": "look it up"})
        assert report["stop"] == "completed", report
    finally:
        await server.close()
    assert ran == [{}]
    assert seen(folder) == ["sample__lookup"]
    assert asked == ["sample__lookup", "hook:check"]


@pytest.mark.asyncio
async def test_hooks_md_example_hook_lets_tdd_write_its_test(tmp_path):
    # TDD runs hooks in this system's sandbox with read-only files.
    reason = await isolation_problem(tmp_path)
    if reason is not None:
        pytest.skip(f"OS command isolation is unavailable here: {reason}")
    cycle = {
        "behavior": "add returns the sum",
        "runner": "command",
        "test_file": "test_add.sh",
        "cwd": ".",
        "test_command": "sh test_add.sh",
        "suite_command": "sh run_all.sh",
    }
    # The HOOKS.md example, with a check that passes; and one that tries to change files.
    script = "test -f add.sh; echo 'echo 3' > add.sh 2>/dev/null; true"
    agent, _, session, workspace, _ = setup(
        tmp_path,
        [
            call("tdd_cycle", cycle, "c1"),
            call(
                "write", {"path": "test_add.sh", "content": 'test "$(sh add.sh 1 2)" = 3\n'}, "c2"
            ),
            answer(),
        ],
        mode="tdd",
        hooks={
            "validate": {
                "command": "/bin/sh",
                "args": ["-c", script],
                "tools": ["write", "edit"],
                "required": True,
                "timeout_ms": 5000,
            }
        },
    )
    (workspace / "add.sh").write_text("echo 0\n")
    (workspace / "run_all.sh").write_text(
        'for t in test_*.sh; do [ -e "$t" ] || continue; sh "$t" || exit 1; done\n'
    )
    try:
        await agent.run_task("make add work")
        assert (workspace / "test_add.sh").exists()
        assert (workspace / "add.sh").read_text() == "echo 0\n"
        finished = [e["kind"] for e in session.events if e["kind"]["type"] == "hook_finished"]
        assert [item["status"] for item in finished] == ["success"]
    finally:
        agent.close()
        await agent.tools.close()
        session.close()


@pytest.mark.asyncio
async def test_a_team_worker_read_of_a_guarded_copy_is_refused(tmp_path):
    from test_teams import tasks, workers

    folder = tmp_path / "seen"
    folder.mkdir()
    agent, _, session, workspace, _ = setup(
        tmp_path, [], teams={"enabled": True}, hooks=hook_recorder(folder, ["read"], refuse=True)
    )
    (workspace / "secret.txt").write_text("GUARDED TEXT\n")
    providers = workers(
        agent, [call("read", {"path": "secret.txt"}, "w1"), answer("Could not read it.")]
    )
    try:
        result = await agent.run_team(tasks("secret.txt"))
        assert result["state"] in {"ready", "partial", "failed"}, result
        assert seen(folder) == ["read"]
        assert not any("GUARDED TEXT" in str(request) for request in providers[0].requests)
    finally:
        agent.close()
        await agent.tools.close()
        session.close()


@pytest.mark.asyncio
async def test_tool_calls_of_one_reply_never_run_at_the_same_time(tmp_path):
    """hooks._asked changes the shared policy for one hook question: that is safe
    only while a reply's tool calls run one after another."""
    from gearfifth.sdk import API_VERSION, Extension, Tool
    from gearfifth.sdk_tools import ExtensionTool

    spans = []

    async def slow(arguments, context):
        spans.append(("start", arguments["n"]))
        await asyncio.sleep(0.05)
        spans.append(("end", arguments["n"]))
        return "ok"

    schema = {
        "type": "object",
        "properties": {"n": {"type": "integer"}},
        "required": ["n"],
        "additionalProperties": False,
    }
    both = [
        {"type": "tool_call", "call": {"id": f"c{n}", "name": "x__slow", "arguments": {"n": n}}}
        for n in (1, 2, 3)
    ] + [{"type": "done", "stop": {"kind": "tool_use"}}]
    agent, _, session, _, _ = setup(tmp_path, [both, answer()])
    owner = Extension(
        "x", "1", API_VERSION, frozenset({"tools"}), tools=(Tool("slow", "Slow", schema, slow),)
    )
    agent.tools.register(ExtensionTool(owner, owner.tools[0]))
    try:
        await agent.run_task("three calls")
    finally:
        agent.close()
        await agent.tools.close()
        session.close()
    assert spans == [("start", 1), ("end", 1), ("start", 2), ("end", 2), ("start", 3), ("end", 3)]


@pytest.mark.asyncio
async def test_no_mode_or_approval_switch_happens_while_a_hook_question_is_open(tmp_path):
    """The other fact hooks._asked relies on: no switch during a task."""
    from gearfifth.protocol import GearFifthError

    agent, _, session, workspace, _ = setup(
        tmp_path,
        [call("write", {"path": "a.txt", "content": "x"}), answer()],
        hooks={"check": {"command": "/usr/bin/true", "tools": ["write"]}},
    )
    refused, during = [], []

    async def approver(request):
        if request["action"]["call"]["name"].startswith("hook:"):
            during.append((agent.policy.mode, agent.policy.approval))
            for change in (
                agent.set_mode("plan"),
                agent.set_approval("auto"),
                agent.set_mode("tdd"),
            ):
                try:
                    await change
                except GearFifthError as error:
                    refused.append(error.message)
        return True

    agent.approver = approver
    try:
        await agent.run_task("write")
        assert (workspace / "a.txt").read_text() == "x"
        assert len(refused) == 3 and during == [("build", "remember")]
        assert (agent.mode, agent.policy.mode) == ("build", "build")
    finally:
        agent.close()
        await agent.tools.close()
        session.close()


@pytest.mark.asyncio
async def test_an_unreadable_subfolder_instruction_file_does_not_hold_back_a_write(tmp_path):
    import os

    if os.geteuid() == 0:
        pytest.skip("file permissions do not limit root")
    agent, _, session, workspace, _ = setup(
        tmp_path, [call("write", {"path": "sub/a.txt", "content": "x"}), answer()]
    )
    (workspace / "sub").mkdir()
    (workspace / "sub/AGENTS.md").write_text("rules")
    (workspace / "sub/AGENTS.md").chmod(0)
    try:
        await agent.run_task("write in sub")
        assert (workspace / "sub/a.txt").read_text() == "x"
        kinds = [event["kind"]["type"] for event in session.events]
        assert "tool_call_rejected" not in kinds
    finally:
        (workspace / "sub/AGENTS.md").chmod(0o600)
        agent.close()
        await agent.tools.close()
        session.close()
