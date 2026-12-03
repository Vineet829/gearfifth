"""Configured hooks preserve approval, deadlines and failure boundaries."""

import asyncio
import copy
import json
import sys

import pytest
from test_core_approval import isolation_problem
from test_execution import old_bubblewrap

from gearfifth.config import DEFAULT_LIMITS
from gearfifth.execution import Executor
from gearfifth.hooks import HookRunner, validate_hooks
from gearfifth.policy import PolicyState, prepared
from gearfifth.protocol import GearFifthError


def hook(script, **options):
    return {"check": {"command": sys.executable, "args": ["-c", script], **options}}


async def skip_without_isolation(workspace):
    """Skip with Gear Fifth's own reason where it cannot isolate commands, as on a Linux
    without bubblewrap 0.12.0 or newer; TDD and Auto run hooks in that sandbox."""
    reason = await isolation_problem(workspace)
    if reason is not None:
        pytest.skip(f"OS command isolation is unavailable here: {reason}")


def action(workspace):
    return prepared(
        {
            "id": "edit-1",
            "name": "edit",
            "arguments": {"path": "example.py", "text": "$(touch ignored)"},
        },
        ["write"],
        workspace,
    )


@pytest.fixture
def runtime(tmp_path):
    executor = Executor(tmp_path)
    context = {
        "mode": "build",
        "cancel": asyncio.Event(),
        "limits": DEFAULT_LIMITS,
        "policy": PolicyState(tmp_path, "build", "always"),
    }
    events = []

    async def record(event):
        events.append(copy.deepcopy(event))

    async def approve(item, spec, child_context):
        decision = context["policy"].evaluate(item, spec)
        if decision["decision"] == "deny":
            raise GearFifthError.from_dict(decision["error"])
        if decision["decision"] == "ask":
            context["policy"].resolve(
                decision["request"]["id"], item, {"decision": "approve", "scope": "once"}
            )
        child_context.update(approved=True, approval_fingerprint=item["fingerprint"])

    yield executor, context, events, record, approve
    executor.close()


@pytest.mark.asyncio
async def test_hook_input_is_data_and_provider_credentials_are_not_inherited(
    tmp_path, runtime, monkeypatch
):
    executor, context, events, record, approve = runtime
    monkeypatch.setenv("ANTHROPIC_API_KEY", "private-provider-key")
    script = (
        "import json,os,pathlib; "
        "assert 'ANTHROPIC_API_KEY' not in os.environ; "
        "data=json.loads(os.environ['GEARFIFTH_HOOK_INPUT']); "
        "pathlib.Path('observed.json').write_text(json.dumps(data))"
    )
    runner = HookRunner(tmp_path, hook(script), executor)
    before_mode = context["mode"]
    await runner.run("before_tool", action(tmp_path), context, approve=approve, record=record)
    payload = json.loads((tmp_path / "observed.json").read_text())
    assert payload["arguments"]["text"] == "$(touch ignored)"
    assert not (tmp_path / "ignored").exists()
    assert "approved" not in context and "approval_fingerprint" not in context
    assert context["mode"] == before_mode
    assert [event["type"] for event in events] == ["hook_started", "hook_finished"]
    assert events[-1]["status"] == "success"


@pytest.mark.asyncio
async def test_hooks_receive_pass_env_names(tmp_path, runtime, monkeypatch):
    executor, context, events, record, approve = runtime
    monkeypatch.setenv("JAVA_HOME", "/opt/example-jdk")
    monkeypatch.setenv("GEARFIFTH_TEST_UNLISTED", "unlisted")
    script = (
        "import os,pathlib; pathlib.Path('seen.txt').write_text("
        "os.environ.get('JAVA_HOME', 'unset') + '|' + os.environ.get('GEARFIFTH_TEST_UNLISTED', 'unset'))"
    )
    runner = HookRunner(tmp_path, hook(script), executor, pass_env=("JAVA_HOME",))
    await runner.run("before_tool", action(tmp_path), context, approve=approve, record=record)
    assert (tmp_path / "seen.txt").read_text() == "/opt/example-jdk|unset"


@pytest.mark.asyncio
async def test_required_failure_blocks_and_optional_failure_is_visible(tmp_path, runtime):
    executor, context, events, record, approve = runtime
    runner = HookRunner(tmp_path, hook("import sys; print('rejected'); sys.exit(2)"), executor)
    with pytest.raises(GearFifthError, match="Hook check failed"):
        await runner.run("before_tool", action(tmp_path), context, approve=approve, record=record)
    assert events[-1]["status"] == "failed"
    optional = HookRunner(tmp_path, hook("raise SystemExit(2)", required=False), executor)
    await optional.run("before_tool", action(tmp_path), context, approve=approve, record=record)
    assert events[-1]["type"] == "warning"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "modes", [("plan", "build"), ("plan", "tdd", "build")], ids=["host", "tdd"]
)
async def test_hooks_are_asked_and_run_in_every_mode_and_cancel_never_starts_them(
    tmp_path, runtime, modes
):
    """Plan and TDD run a configured hook after the same question as Build."""
    if "tdd" in modes:
        await skip_without_isolation(tmp_path)
    executor, context, events, record, approve = runtime
    runner = HookRunner(
        tmp_path, {"check": {"command": "/bin/sh", "args": ["-c", "exit 0"]}}, executor
    )
    decisions = []

    async def asking(item, spec, child_context):
        decisions.append(context["policy"].evaluate(item, spec)["decision"])
        await approve(item, spec, child_context)

    for mode in modes:
        context["policy"].set_mode(mode)
        await runner.run("before_tool", action(tmp_path), context, approve=asking, record=record)
        assert context["policy"].mode == mode
        assert context["policy"].enforcement == {"kind": "host"}
    assert decisions == ["ask"] * len(modes)
    assert [event["status"] for event in events if event["type"] == "hook_finished"] == [
        "success"
    ] * len(modes)
    context["cancel"].set()
    with pytest.raises(GearFifthError) as cancelled:
        await runner.run("before_tool", action(tmp_path), context, approve=approve, record=record)
    assert cancelled.value.code == "cancelled"


@pytest.mark.asyncio
@pytest.mark.parametrize("event", ["before_tool", "after_tool"])
async def test_in_tdd_a_hook_cannot_change_workspace_files(tmp_path, runtime, event):
    """TDD lets only the registered test commands change files: hooks run read-only."""
    await skip_without_isolation(tmp_path)
    executor, context, events, record, approve = runtime
    (tmp_path / "add.sh").write_text("echo 0\n")
    script = "echo made > hook-made.txt; echo 'echo 3' > add.sh"
    runner = HookRunner(
        tmp_path,
        {
            "fmt": {
                "event": event,
                "command": "/bin/sh",
                "args": ["-c", script],
                "required": event == "before_tool",
            }
        },
        executor,
    )
    context["policy"].set_mode("tdd")
    result = {"status": "success", "output": ""} if event == "after_tool" else None
    if event == "before_tool":
        with pytest.raises(GearFifthError, match="failed in TDD's read-only sandbox"):
            await runner.run(
                event, action(tmp_path), context, approve=approve, record=record, result=result
            )
    else:
        await runner.run(
            event, action(tmp_path), context, approve=approve, record=record, result=result
        )
        assert "failed in TDD's read-only sandbox" in events[-1]["message"]
    assert not (tmp_path / "hook-made.txt").exists()
    assert (tmp_path / "add.sh").read_text() == "echo 0\n"
    assert context["policy"].enforcement == {"kind": "host"}


@pytest.mark.asyncio
async def test_in_tdd_with_a_bubblewrap_too_old_a_required_hook_says_what_to_install(
    tmp_path, runtime, monkeypatch
):
    """On Ubuntu 24.04 (bubblewrap 0.9.0) a hook in TDD cannot have its sandbox: one
    plain line names what is installed, what is needed and how to get it."""
    old_bubblewrap(monkeypatch)
    monkeypatch.setattr("gearfifth.hooks.default_backend", lambda: "bubblewrap")
    executor, context, events, record, approve = runtime
    runner = HookRunner(
        tmp_path, {"check": {"command": "/bin/sh", "args": ["-c", "exit 0"]}}, executor
    )
    context["policy"].set_mode("tdd")
    with pytest.raises(GearFifthError) as refused:
        await runner.run("before_tool", action(tmp_path), context, approve=approve, record=record)
    assert refused.value.code == "isolation_unavailable"
    assert refused.value.message == (
        "Required hook check cannot run: bubblewrap 0.9.0 is installed, and the Linux sandbox "
        "needs bubblewrap 0.12.0 or newer at /usr/bin/bwrap: install a newer one from your "
        "distribution if it has one, or build it from "
        "https://github.com/containers/bubblewrap/releases. So edit was not run; to use edit "
        "here, remove it from the hook's tools or set required = false for hook check"
    )
    assert not events


@pytest.mark.asyncio
async def test_hook_timeout_reaps_command_and_records_failure(tmp_path, runtime):
    executor, context, events, record, approve = runtime
    runner = HookRunner(tmp_path, hook("import time; time.sleep(60)", timeout_ms=50), executor)
    with pytest.raises(GearFifthError, match="timed out"):
        await asyncio.wait_for(
            runner.run("before_tool", action(tmp_path), context, approve=approve, record=record), 3
        )
    assert events[-1]["status"] == "failed"


@pytest.mark.asyncio
async def test_changed_or_missing_hook_approval_does_not_execute(tmp_path, runtime):
    executor, context, events, record, approve = runtime
    runner = HookRunner(tmp_path, hook("raise AssertionError('must not start')"), executor)

    async def tamper(item, spec, child_context):
        await approve(item, spec, child_context)
        item["exec"]["command"]["args"].append("changed")

    async def absent(*args):
        pass

    for invalid_approval in (tamper, absent):
        with pytest.raises(GearFifthError, match="exact action"):
            await runner.run(
                "before_tool", action(tmp_path), context, approve=invalid_approval, record=record
            )
    assert not events


@pytest.mark.asyncio
async def test_post_hook_gets_bounded_preview_and_cannot_rewrite_result(tmp_path, runtime):
    executor, context, events, record, approve = runtime
    script = (
        "import json,os; p=json.loads(os.environ['GEARFIFTH_HOOK_INPUT']); "
        "assert p['result']['output_truncated']; "
        "assert len(p['result']['output'].encode()) <= 8192"
    )
    runner = HookRunner(tmp_path, hook(script, event="after_tool"), executor)
    result = {"status": "success", "output": "λ" * 6000}
    expected = copy.deepcopy(result)
    await runner.run(
        "after_tool", action(tmp_path), context, approve=approve, record=record, result=result
    )
    assert result == expected
    assert events[-1]["status"] == "success"


@pytest.mark.parametrize(
    "settings",
    [
        hook("", timeout_ms=True),
        hook("", event="unknown"),
        hook("", event="after_tool", required=True),
        hook("", tools=[]),
        hook("", args="not a list"),
        hook("", extra=True),
        {"bad/name": {"command": "python3"}},
    ],
)
def test_invalid_hook_configuration_is_rejected(settings):
    with pytest.raises(GearFifthError):
        validate_hooks(settings)


def answer_with(context, scope, decisions):
    """An approve callback that records the policy's decision and answers with scope."""

    async def approve(item, spec, child_context):
        decision = context["policy"].evaluate(item, spec)
        decisions.append(decision["decision"])
        if decision["decision"] == "deny":
            raise GearFifthError.from_dict(decision["error"])
        if decision["decision"] == "ask":
            assert scope in decision["request"]["scopes"]
            context["policy"].resolve(
                decision["request"]["id"], item, {"decision": "approve", "scope": scope}
            )
        child_context.update(approved=True, approval_fingerprint=item["fingerprint"])

    return approve


def edit_action(workspace, text):
    return prepared(
        {"id": "edit-2", "name": "edit", "arguments": {"path": "example.py", "text": text}},
        ["write"],
        workspace,
    )


@pytest.mark.asyncio
async def test_s_for_a_hook_covers_that_exact_hook_command_until_exit(tmp_path, runtime):
    executor, context, events, record, _ = runtime
    context["policy"] = PolicyState(tmp_path, "build", "remember")
    runner = HookRunner(tmp_path, hook("pass"), executor)
    decisions = []
    approve = answer_with(context, "session", decisions)
    for text in ("first input", "second input"):
        await runner.run(
            "before_tool", edit_action(tmp_path, text), context, approve=approve, record=record
        )
    assert decisions == ["ask", "allow"]
    changed = HookRunner(tmp_path, hook("pass", timeout_ms=4000), executor)
    await changed.run("before_tool", action(tmp_path), context, approve=approve, record=record)
    assert decisions == ["ask", "allow", "ask"]


@pytest.mark.asyncio
async def test_s_for_a_hook_running_a_project_script_ends_when_the_script_changes(
    tmp_path, runtime
):
    executor, context, events, record, _ = runtime
    context["policy"] = PolicyState(tmp_path, "build", "remember")
    (tmp_path / "scripts").mkdir()
    script = tmp_path / "scripts/check.sh"
    script.write_text("exit 0\n")
    runner = HookRunner(
        tmp_path, {"check": {"command": "/bin/sh", "args": ["scripts/check.sh"]}}, executor
    )
    decisions = []
    approve = answer_with(context, "session", decisions)
    for text in ("one", "two"):
        await runner.run(
            "before_tool", edit_action(tmp_path, text), context, approve=approve, record=record
        )
    script.write_text("echo changed; exit 0\n")
    await runner.run(
        "before_tool", edit_action(tmp_path, "three"), context, approve=approve, record=record
    )
    assert decisions == ["ask", "allow", "ask"]


@pytest.mark.asyncio
async def test_in_sandbox_mode_a_hook_runs_in_the_sandbox_without_a_question(tmp_path, runtime):
    from gearfifth.execution import default_backend

    await skip_without_isolation(tmp_path)
    backend = default_backend()
    enforcement = {"kind": "os", "backend": backend, "fs": "workspace_write", "network": False}
    executor = Executor(tmp_path, enforcement)
    _, context, events, record, _ = runtime
    context["policy"] = PolicyState(tmp_path, "build", "auto", enforcement)
    context["isolation_after_ask"] = {"kind": "host"}
    outside = tmp_path.parent / f"{tmp_path.name}-outside"
    runner = HookRunner(
        tmp_path,
        {
            "check": {"command": "/usr/bin/true"},
            "log": {"command": "/bin/sh", "args": ["-c", f"echo x > {outside}"]},
        },
        executor,
    )
    decisions = []
    approve = answer_with(context, "session", decisions)
    try:
        with pytest.raises(GearFifthError) as stopped:
            await runner.run(
                "before_tool", edit_action(tmp_path, "x"), context, approve=approve, record=record
            )
    finally:
        executor.close()
    assert decisions == ["allow", "allow"]
    assert events[1]["status"] == "success" and not outside.exists()
    message = stopped.value.message
    assert message.startswith(
        "Hook log failed in the OS sandbox that Sandbox uses, with the network off and writes "
        "only in this folder, which may have stopped it (on Ask or Auto (Shift-Tab, /ask or /auto) "
        "hooks run on this machine): "
    ), message


@pytest.mark.asyncio
async def test_a_hook_question_no_one_can_answer_names_the_hook(tmp_path, runtime):
    from gearfifth.policy import NOT_ASKED

    executor, context, events, record, _ = runtime
    runner = HookRunner(tmp_path, hook("pass"), executor)

    async def unanswered(item, spec, child_context):
        reason = "interactive approval is unavailable in JSON mode"
        raise GearFifthError("approval_rejected", f"{NOT_ASKED}: {reason}.")

    with pytest.raises(GearFifthError) as refused:
        await runner.run(
            "before_tool", action(tmp_path), context, approve=unanswered, record=record
        )
    message = refused.value.message
    assert message.startswith("Required hook check must be approved before edit runs")
    assert "interactive approval is unavailable in JSON mode" in message
    assert "use --auto" in message and "required = false for hook check" in message


def test_a_hook_without_tools_checks_every_command_tool():
    settings = validate_hooks({"check": {"command": "/usr/bin/true"}})
    assert {"write", "edit", "shell", "background"} <= set(settings["check"]["tools"])


@pytest.mark.asyncio
async def test_hook_input_is_utf8_json_and_a_large_one_comes_in_a_file(
    tmp_path, runtime, monkeypatch
):
    import gearfifth.hooks as hooks

    executor, context, events, record, approve = runtime
    small = (
        "import os; raw = os.environ['GEARFIFTH_HOOK_INPUT']; "
        "assert 'GEARFIFTH_HOOK_INPUT_FILE' not in os.environ; "
        "assert '\u4e2d' * 3 in raw and '\\\\u4e2d' not in raw, raw[:200]"
    )
    runner = HookRunner(tmp_path, hook(small), executor)
    await runner.run(
        "before_tool", edit_action(tmp_path, "\u4e2d" * 30), context, approve=approve, record=record
    )
    assert events[-1]["status"] == "success"
    large = (
        "import json, os; stub = json.loads(os.environ['GEARFIFTH_HOOK_INPUT']); "
        "path = os.environ['GEARFIFTH_HOOK_INPUT_FILE']; assert stub['input_file'] == path; "
        "data = json.load(open(path, encoding='utf-8')); "
        "assert data['arguments']['text'] == '\u4e2d' * 50000; "
        "assert stub['input_bytes'] == os.path.getsize(path)"
    )
    runner = HookRunner(tmp_path, hook(large), executor)
    for size in (50_000, 130_000):
        text = "\u4e2d" * 50_000 if size == 50_000 else "a" * size
        if size == 130_000:
            runner = HookRunner(
                tmp_path, hook("import os; os.environ['GEARFIFTH_HOOK_INPUT_FILE']"), executor
            )
        await runner.run(
            "before_tool", edit_action(tmp_path, text), context, approve=approve, record=record
        )
        assert events[-1]["status"] == "success", events[-1]
    monkeypatch.setattr(hooks, "MAX_FILE_INPUT_BYTES", 1000)
    with pytest.raises(GearFifthError) as refused:
        await runner.run(
            "before_tool",
            edit_action(tmp_path, "a" * 2000),
            context,
            approve=approve,
            record=record,
        )
    message = refused.value.message
    assert "over the 1,000-byte limit for hook input; edit was not run" in message
    assert "smaller parts, or set required = false for hook check" in message


@pytest.mark.asyncio
async def test_hook_question_shows_the_arguments_and_a_signal_is_named(tmp_path, runtime):
    executor, context, events, record, approve = runtime
    script = "import os, signal; os.kill(os.getpid(), signal.SIGKILL)"
    runner = HookRunner(tmp_path, hook(script), executor)
    summaries = []

    async def showing(item, spec, child_context):
        summaries.append(item["summary"])
        await approve(item, spec, child_context)

    with pytest.raises(GearFifthError, match="stopped by SIGKILL"):
        await runner.run("before_tool", action(tmp_path), context, approve=showing, record=record)
    assert summaries and "os.kill(os.getpid(), signal.SIGKILL)" in summaries[0]
    assert summaries[0].startswith(f"Hook check (before_tool) for edit: {sys.executable} -c ")


@pytest.mark.asyncio
async def test_hook_programs_are_absolute_or_found_in_absolute_path_folders(
    tmp_path, runtime, monkeypatch
):
    executor, context, events, record, approve = runtime
    with pytest.raises(GearFifthError, match="absolute path or a program name") as relative:
        validate_hooks({"check": {"command": "./check.sh"}})
    assert 'command = "/bin/sh" with args = ["ci/check.sh"]' in relative.value.message
    with pytest.raises(GearFifthError, match="not expand; write the full path"):
        validate_hooks({"check": {"command": "~/bin/check.sh"}})
    project_bin = tmp_path / "bin"
    project_bin.mkdir()
    (project_bin / "project-check").write_text("#!/bin/sh\ntouch ran\n")
    (project_bin / "project-check").chmod(0o755)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("PATH", "bin:/usr/bin:/bin")
    runner = HookRunner(tmp_path, {"check": {"command": "project-check"}}, executor)
    with pytest.raises(GearFifthError, match="not in an absolute folder on PATH"):
        await runner.run("before_tool", action(tmp_path), context, approve=approve, record=record)
    assert not (tmp_path / "ran").exists()
    missing = HookRunner(tmp_path, {"check": {"command": "/nonexistent/check"}}, executor)
    with pytest.raises(GearFifthError) as refused:
        await missing.run("before_tool", action(tmp_path), context, approve=approve, record=record)
    assert "/nonexistent/check does not exist" in refused.value.message
    assert "Errno" not in refused.value.message


@pytest.mark.asyncio
async def test_a_hook_question_leaves_the_mode_and_approval_of_everything_else(tmp_path, runtime):
    """Only the hook's own action is asked as a hook run; the session's settings stay."""
    executor, context, events, record, approve = runtime
    runner = HookRunner(tmp_path, hook("pass"), executor)
    edit = {"name": "edit", "effects": ["write"]}
    seen = []

    async def asking(item, spec, child_context):
        policy = context["policy"]
        seen.append((policy.mode, policy.approval, policy.evaluate(action(tmp_path), edit)))
        await approve(item, spec, child_context)

    context["policy"].set_mode("plan")
    await runner.run("before_tool", action(tmp_path), context, approve=asking, record=record)
    assert [(mode, approval) for mode, approval, _ in seen] == [("plan", "always")]
    # An edit judged while the hook is asked about is refused as Plan refuses it.
    assert [decision["decision"] for _, _, decision in seen] == ["deny"]
    assert {decision["error"]["code"] for _, _, decision in seen} == {"mode_forbidden"}


def test_only_a_hook_run_is_asked_as_one(tmp_path):
    policy = PolicyState(tmp_path, "plan", "always")
    claimed = prepared(
        {"id": "edit-3", "name": "edit", "arguments": {"path": "example.py"}},
        ["write"],
        tmp_path,
        hook=True,
    )
    decision = policy.evaluate(claimed, {"name": "edit", "effects": ["write"]})
    assert decision["decision"] == "deny"
    assert decision["error"]["code"] == "invalid_arguments"
    unmarked = prepared(
        {"id": "hook-1", "name": "hook:check", "arguments": {}},
        ["execute"],
        tmp_path,
        execution={
            "command": {"program": "/usr/bin/true", "args": [], "cwd": str(tmp_path)},
            "enforcement": {"kind": "host"},
            "limits": {},
        },
    )
    decision = policy.evaluate(unmarked, {"name": "hook:check", "effects": ["execute"]})
    assert decision["error"]["code"] == "mode_forbidden"


@pytest.mark.parametrize("stop", ["cancel", "forced quit"])
@pytest.mark.asyncio
async def test_a_stopped_hook_ends_with_what_it_started(tmp_path, runtime, stop):
    """Stopping the task (Esc, SIGTERM, SIGHUP, Ctrl-C) or a forced quit ends the hook's
    program and a helper it started in a session of its own."""
    import os
    import time

    from gearfifth.execution import leftovers, stop_running_commands

    if leftovers.default_scanner() is None:
        pytest.skip("this platform gives no way to look at other processes")
    executor, context, events, record, approve = runtime
    pids = tmp_path / "pids"
    script = (
        "import os, subprocess, sys, time\n"
        "helper = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'],"
        " start_new_session=True)\n"
        f"open({str(pids)!r}, 'w').write(f'{{os.getpid()}} {{helper.pid}}')\n"
        "time.sleep(30)\n"
    )
    runner = HookRunner(tmp_path, hook(script, timeout_ms=30000), executor)
    task = asyncio.create_task(
        runner.run("before_tool", action(tmp_path), context, approve=approve, record=record)
    )
    deadline = time.monotonic() + 10
    while not (pids.exists() and len(pids.read_text().split()) == 2):
        assert time.monotonic() < deadline, "the hook did not start"
        await asyncio.sleep(0.02)
    started = [int(pid) for pid in pids.read_text().split()]
    try:
        if stop == "cancel":
            context["cancel"].set()
        else:
            assert stop_running_commands() == []
        with pytest.raises(GearFifthError):
            await asyncio.wait_for(task, 10)

        def running(pid):
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                return False
            return True

        deadline = time.monotonic() + 5
        while any(running(pid) for pid in started) and time.monotonic() < deadline:
            await asyncio.sleep(0.05)
        assert not any(running(pid) for pid in started), "the hook or its helper kept running"
    finally:
        for pid in started:
            try:
                os.kill(pid, 9)
            except ProcessLookupError:
                pass


async def test_a_worker_hook_checks_the_original_file(tmp_path, runtime):
    executor, context, events, record, approve = runtime
    parent, worker = tmp_path / "parent", tmp_path / "worker"
    parent.mkdir()
    worker.mkdir()
    script = (
        "import json, os, sys; data = json.loads(os.environ['GEARFIFTH_HOOK_INPUT']); "
        f"assert data['workspace'] == {str(parent.resolve())!r}, data; "
        f"assert data['arguments']['path'] == {str(parent.resolve() / 'secret.txt')!r}, data; "
        "sys.exit(1)"
    )
    settings = {
        "guard": {"command": sys.executable, "args": ["-c", script], "tools": ["read"]},
        "fmt": {"command": "/usr/bin/true", "tools": ["write"]},
    }
    hooks = HookRunner(parent, settings, executor).for_worker()
    assert set(hooks) == {"guard"} and hooks.origin == parent.resolve()
    runner = HookRunner(worker, hooks, Executor(worker))
    read = prepared(
        {"id": "r", "name": "read", "arguments": {"path": str(worker.resolve() / "secret.txt")}},
        ["read"],
        worker,
        [
            {
                "path": str(worker.resolve() / "secret.txt"),
                "access": "read",
                "precondition": {"kind": "none"},
            }
        ],
    )
    context["policy"] = PolicyState(worker, "build", "always")
    with pytest.raises(GearFifthError, match="Hook guard failed"):
        await runner.run("before_tool", read, context, approve=approve, record=record)
    runner.executor.close()


@pytest.mark.asyncio
async def test_a_replacement_copy_left_by_the_tdd_check_is_checked_as_its_file(tmp_path, runtime):
    executor, context, events, record, approve = runtime
    copy_path = str(tmp_path.resolve() / ".secret.txt.gearfifth-0a1b2c3d")
    script = (
        "import json, os, sys; data = json.loads(os.environ['GEARFIFTH_HOOK_INPUT']); "
        f"sys.exit(0 if data['arguments']['path'] == {str(tmp_path.resolve() / 'secret.txt')!r} else 3)"
    )
    runner = HookRunner(tmp_path, hook(script, tools=["read"]), executor)
    read = prepared(
        {"id": "r", "name": "read", "arguments": {"path": copy_path}},
        ["read"],
        tmp_path,
        [{"path": copy_path, "access": "read", "precondition": {"kind": "none"}}],
    )
    await runner.run("before_tool", read, context, approve=approve, record=record)
    assert events[-1]["status"] == "success"
