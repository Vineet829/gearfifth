import asyncio
import copy
import json
import os
import shlex
import sys

import pytest

from gearfifth.config import default_config
from gearfifth.core import Agent, render_report
from gearfifth.core.history import Conversation
from gearfifth.protocol import GearFifthError
from gearfifth.session import Session
from gearfifth.tools import ToolRegistry


def answer(text="Done", usage=True):
    result = [{"type": "text_delta", "text": text}]
    if usage:
        result.append({"type": "usage", "usage": {"input_tokens": 80, "output_tokens": 20}})
    return result + [{"type": "done", "stop": {"kind": "end_turn"}}]


def call(name, arguments, identifier="c"):
    return [
        {"type": "tool_call", "call": {"id": identifier, "name": name, "arguments": arguments}},
        {"type": "usage", "usage": {"input_tokens": 80, "output_tokens": 20}},
        {"type": "done", "stop": {"kind": "tool_use"}},
    ]


class Provider:
    def __init__(self, replies):
        self.replies = iter(replies)
        self.requests = []

    def info(self):
        return {"provider": "scripted", "model": "test"}

    def capabilities(self):
        return {"tool_calls": True, "streaming": True, "context_window": 100000}

    async def stream(self, request, cancel=None):
        self.requests.append(copy.deepcopy(request))
        reply = next(self.replies, answer())
        if callable(reply):
            reply = reply(request)
        for event in reply:
            if isinstance(event, Exception):
                raise event
            yield event


def project_python(tmp_path, monkeypatch):
    """Put a `python3` for commands on PATH, as a project's own Python would be.

    Commands get PATH without Gear Fifth's own environment, so on a computer
    without a system python3 they find none. This one runs the suite's own
    interpreter, as in scripts/tdd_cli.py.
    """
    tools = tmp_path / "project-tools"
    tools.mkdir(exist_ok=True)
    (tools / "python3").write_text(f'#!/bin/sh\nexec {shlex.quote(sys.executable)} "$@"\n')
    (tools / "python3").chmod(0o755)
    monkeypatch.setenv("PATH", f"{tools}{os.pathsep}{os.environ.get('PATH', '')}")


def setup(tmp_path, replies, mode="build", **options):
    workspace = tmp_path / "project"
    workspace.mkdir(exist_ok=True)
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    config = default_config()
    config.update(mode=mode, home=str(home), **options)
    provider = Provider(replies)
    registry = ToolRegistry(workspace, config)
    session = Session(home / "sessions")
    emitted = []
    agent = Agent(
        config, workspace, provider, registry, session, emitted.append, lambda request: True
    )
    return agent, provider, session, workspace, emitted


def execute(agent, prompt="work"):
    try:
        return asyncio.run(agent.run_task(prompt))
    finally:
        agent.close()


def test_read_reports_the_workspace_line_limit_and_accepts_a_corrected_call(tmp_path):
    limits = {**default_config()["limits"], "file_read_max_lines": 2}
    agent, provider, session, workspace, _ = setup(
        tmp_path,
        [
            call("read", {"path": "notes.txt", "max_lines": 5}, "too_many"),
            call("read", {"path": "notes.txt", "start_line": 0, "max_lines": 5}, "bad_start"),
            call("read", {"path": "notes.txt", "start_line": 2, "max_lines": 2}, "corrected"),
            answer(),
        ],
        mode="plan",
        limits=limits,
    )
    (workspace / "notes.txt").write_text("one\ntwo\nthree\nfour\n")
    try:
        assert execute(agent, "Read lines two and three of notes.txt.")["stop"] == "completed"
        read = next(tool for tool in provider.requests[0]["tools"] if tool["name"] == "read")
        assert read["input_schema"]["properties"]["max_lines"]["maximum"] == 2
        assert "maximum" not in read["input_schema"]["properties"]["start_line"]
        results = {
            block["call_id"]: block
            for message in provider.requests[-1]["messages"]
            for block in message["content"]
            if block["type"] == "tool_result"
        }
        assert results["too_many"]["is_error"]
        assert results["too_many"]["output"] == (
            "Not run: max_lines exceeds this workspace's limit of 2 lines. Use 1 through 2."
        )
        assert results["bad_start"]["is_error"]
        assert "start_line 0 is outside its bounds" in results["bad_start"]["output"]
        assert not results["corrected"]["is_error"]
        assert "2: two\n3: three\n" in results["corrected"]["output"]
        assert "4: four" not in results["corrected"]["output"]
    finally:
        session.close()
        asyncio.run(agent.tools.close())


def test_startup_tdd_lease_refusal_does_not_record_a_session_or_mode(tmp_path):
    from gearfifth.execution.jobs import JobStore

    workspace, home = tmp_path / "project", tmp_path / "home"
    workspace.mkdir()
    home.mkdir()
    config = default_config()
    config.update(home=str(home), mode="build")
    tools = ToolRegistry(workspace, config)
    with Session(home / "sessions") as session:
        with JobStore(home, workspace).mode_lease(False):
            with pytest.raises(GearFifthError, match="background jobs"):
                Agent(config, workspace, Provider([]), tools, session, startup_mode="tdd")
        assert session.events == []
        assert session.path.read_bytes() == b""


def test_reusable_core_deduplicates_attachments_before_unique_file_limit(tmp_path):
    agent, provider, session, workspace, _ = setup(tmp_path, [answer()])
    for index in range(11):
        (workspace / f"{index}.txt").write_text(f"UNIQUE_CONTENT_{index}\n")
    for _ in range(12):
        agent.attach("0.txt")
        agent.attach(str(workspace / "./0.txt"))
    for index in range(1, 11):
        agent.attach(f"{index}.txt")
    report = execute(agent)
    assert report["stop"] == "completed"
    user = next(
        event["kind"] for event in session.events if event["kind"]["type"] == "user_message"
    )
    assert len(user["attachments"]) == 10
    assert [item["path"] for item in user["attachments"]] == [
        str(workspace / f"{index}.txt") for index in range(10)
    ]
    assert len(provider.requests) == 1
    session.close()


def test_real_file_edit_checkpoint_undo_resume_and_duplicate_call_ids(tmp_path):
    agent, provider, session, workspace, emitted = setup(
        tmp_path,
        [
            call("read", {"path": "file.py"}),
            call("edit", {"path": "file.py", "old": "a - b", "new": "a + b"}),
            answer(),
        ],
    )
    source = workspace / "file.py"
    source.write_text("a - b\n")
    result = execute(agent)
    assert result["stop"] == "completed", result
    assert source.read_text() == "a + b\n"
    assert result["usage"]["input_tokens"] == 240
    calls = [
        item["kind"]["call"]["id"]
        for item in session.events
        if item["kind"]["type"] == "tool_call_requested"
    ]
    assert calls == ["c", "g5_call_1"]
    assert Conversation.from_events(session.events).messages == agent.conversation.messages
    restored = asyncio.run(agent.undo())
    assert restored["restored"] == [str(source)]
    assert source.read_text() == "a - b\n"
    assert Conversation.from_events(session.events).notes == agent.conversation.notes
    session.close()


def test_plan_mode_rejects_unoffered_mutation(tmp_path):
    agent, _, session, workspace, _ = setup(
        tmp_path, [call("write", {"path": "bad", "content": "x"}), answer()], "plan"
    )
    result = execute(agent)
    assert result["stop"] == "completed"
    assert not (workspace / "bad").exists()
    assert any(event["kind"]["type"] == "tool_call_rejected" for event in session.events)
    session.close()


def test_approval_denied_and_stale_file_cannot_write(tmp_path):
    agent, _, session, workspace, _ = setup(
        tmp_path,
        [
            call("read", {"path": "a"}),
            call("edit", {"path": "a", "old": "one", "new": "two"}),
            answer(),
        ],
    )
    source = workspace / "a"
    source.write_text("one")

    def approve(request):
        source.write_text("external")
        return {"decision": "approve", "scope": "once"}

    agent.approver = approve
    execute(agent)
    assert source.read_text() == "external"
    assert any(
        event["kind"].get("result", {}).get("error", {}).get("code") == "stale_read"
        for event in session.events
    )
    session.close()


def test_retry_and_missing_usage_are_never_lost(tmp_path):
    retry = {
        "type": "retry_usage",
        "usage": {"input_tokens": 999, "coverage": {"attempts": 1, "incomplete_attempts": 1}},
    }
    agent, _, session, _, _ = setup(tmp_path, [[retry, *answer()]])
    result = execute(agent)
    assert result["usage"]["input_tokens"] + result["usage"]["output_tokens"] == 1099
    assert result["context_tokens"] == 100
    assert result["usage"]["coverage"] == {"attempts": 2, "incomplete_attempts": 1}
    assert "Usage incomplete" in render_report(result)
    session.close()
    second, _, session, _, _ = setup(tmp_path, [answer(usage=False)])
    result = execute(second)
    assert result["usage"] == {"coverage": {"attempts": 1, "incomplete_attempts": 1}}
    session.close()


def test_provider_failure_preserves_observed_usage(tmp_path):
    agent, _, session, _, _ = setup(
        tmp_path,
        [
            [
                {"type": "usage", "usage": {"input_tokens": 55}},
                GearFifthError("provider_network", "offline"),
            ]
        ],
    )
    result = execute(agent)
    assert result["stop"] == "provider_error"
    assert result["usage"]["input_tokens"] == 55
    assert result["usage"]["coverage"]["incomplete_attempts"] == 1
    session.close()


def test_helper_is_read_only_and_its_usage_counts(tmp_path):
    agent, provider, session, workspace, _ = setup(
        tmp_path,
        [
            call("task", {"prompt": "Read a"}),
            call("read", {"path": "a"}, "h"),
            answer("Helper findings"),
            answer("Main answer"),
        ],
        helper_requests=4,
    )
    (workspace / "a").write_text("important fact")
    result = execute(agent)
    assert result["stop"] == "completed", result
    assert result["model_calls"] == 4
    assert result["usage"]["input_tokens"] == 320
    assert len([event for event in session.events if event["kind"]["type"] == "tool_started"]) == 1
    assert all(
        set(spec["effects"]) == {"read"} and spec["name"] != "task"
        for spec in provider.requests[1]["tools"]
    )
    assert "important fact" not in json.dumps(provider.requests[-1])
    session.close()


def test_repeated_results_shortened_in_context_but_full_in_log(tmp_path):
    agent, provider, session, workspace, _ = setup(
        tmp_path, [call("read", {"path": "long"}), call("read", {"path": "long"}), answer()]
    )
    (workspace / "long").write_text("a long source line\n" * 100)
    result = execute(agent)
    assert result["stop"] == "completed"
    shortened = [
        event["kind"] for event in session.events if event["kind"]["type"] == "result_shortened"
    ]
    assert len(shortened) == 1
    full = [
        event["kind"]["result"]["output"]
        for event in session.events
        if event["kind"]["type"] == "tool_finished"
    ]
    assert full[0] == full[1] and len(full[1]) > 1000
    assert Conversation.from_events(session.events).messages == agent.conversation.messages
    session.close()


RED_BALL = '<div style="width:80px;height:80px;border-radius:50%;background:red"></div>\n'


def test_a_write_over_a_large_existing_file_is_explained_and_another_name_works(tmp_path):
    import io

    from gearfifth.presentation import Presenter

    told = []

    def after_the_refusal(request):
        told.append(request["messages"][-1]["content"][0]["output"])
        return call("write", {"path": "red-ball.html", "content": RED_BALL}, "w2")

    agent, _, session, workspace, emitted = setup(
        tmp_path,
        [
            call("write", {"path": "index.html", "content": RED_BALL}, "w1"),
            after_the_refusal,
            answer("Made red-ball.html"),
        ],
    )
    old = workspace / "index.html"
    old.write_bytes(b"<p>old</p>\n" * 52_795 + b"x" * 8)  # 580,753 bytes
    before = old.read_bytes()
    report = execute(agent)
    assert report["stop"] == "completed", report
    assert told == [
        "Not run: index.html already exists (567 KiB) and is too large for Gear Fifth to "
        "replace\nNothing was changed. write and edit cannot change a file larger than "
        "256 KiB, so this call would fail the same way again: do not repeat it. If the task "
        "is to create something new, write it under another file name. If replacing the "
        "existing index.html may really be what the user wants, ask them first."
    ]
    assert old.read_bytes() == before
    assert (workspace / "red-ball.html").read_text() == RED_BALL
    assert report["unresolved"] == [
        "Write index.html not run: index.html already exists (567 KiB) and is too large "
        "for Gear Fifth to replace"
    ]
    output = io.StringIO()
    presenter = Presenter(output=output)
    presenter.workspace = workspace
    for event in emitted:
        presenter.event(event)
    assert (
        "  › Write index.html · not run: index.html already exists (567 KiB) and is too "
        "large for Gear Fifth to replace (the model was told)\n"
    ) in output.getvalue()
    session.close()


def test_an_identical_retry_of_that_write_is_told_the_same_and_the_third_ends_the_task(tmp_path):
    write = {"path": "index.html", "content": RED_BALL}
    agent, provider, session, workspace, _ = setup(
        tmp_path, [call("write", write, f"w{n}") for n in range(4)]
    )
    (workspace / "index.html").write_bytes(b"<p>old</p>\n" * 52_795 + b"x" * 8)
    report = execute(agent)
    assert report["stop"] == "repeated_failure"
    told = [request["messages"][-1]["content"][0]["output"] for request in provider.requests[1:]]
    assert len(told) == 2 and told[0] == told[1]
    assert told[0].startswith("Not run: index.html already exists (567 KiB)")
    session.close()


def test_manual_compaction_failure_keeps_context_and_records_usage(tmp_path):
    agent, _, session, _, _ = setup(tmp_path, [answer("First answer"), call("read", {"path": "a"})])
    execute(agent)
    before = copy.deepcopy(agent.conversation.messages)
    with pytest.raises(GearFifthError, match="usable summary"):
        asyncio.run(agent.compact())
    assert agent.conversation.messages == before
    assert session.events[-1]["kind"]["type"] == "compaction_failed"
    assert session.events[-1]["kind"]["usage"]["input_tokens"] == 80
    session.close()


def test_folder_instructions_defer_mutating_action(tmp_path):
    agent, provider, session, workspace, _ = setup(
        tmp_path,
        [
            call("write", {"path": "sub/a", "content": "ok"}),
            call("write", {"path": "sub/a", "content": "ok"}),
            answer(),
        ],
    )
    (workspace / "sub").mkdir()
    (workspace / "sub/AGENTS.md").write_text("Keep files short.")
    execute(agent)
    rejected = [
        event["kind"] for event in session.events if event["kind"]["type"] == "tool_call_rejected"
    ]
    assert rejected[0]["error"]["code"] == "instructions_first"
    assert "Keep files short" in json.dumps(provider.requests[1])
    assert (workspace / "sub/a").read_text() == "ok"
    session.close()


def test_a_subfolder_instruction_file_that_cannot_be_used_is_named_once(tmp_path):
    agent, provider, session, workspace, _ = setup(
        tmp_path,
        [
            call("write", {"path": "sub/a", "content": "ok"}, "w1"),
            call("write", {"path": "sub/b", "content": "ok"}, "w2"),
            call("read", {"path": "linked/c"}, "r1"),
            answer(),
        ],
    )
    (workspace / "sub").mkdir()
    (workspace / "sub/AGENTS.md").write_bytes(b"Keep files short.")
    (workspace / "linked").mkdir()
    (workspace / "linked/c").write_text("c\n")
    (tmp_path / "elsewhere.md").write_text("outside")
    (workspace / "linked/AGENTS.md").symlink_to(tmp_path / "elsewhere.md")
    os.chmod(workspace / "sub/AGENTS.md", 0)
    try:
        execute(agent)
    finally:
        os.chmod(workspace / "sub/AGENTS.md", 0o600)
    kinds = [event["kind"] for event in session.events]
    warnings = [kind["message"] for kind in kinds if kind["type"] == "warning"]
    unreadable = workspace.resolve() / "sub/AGENTS.md"
    linked = workspace.resolve() / "linked/AGENTS.md"
    # Each file once, with why, as the files read at the start are named; the actions
    # it would have applied to are not held back.
    assert warnings == [
        f"Skipped instruction file: {unreadable} cannot be read: permission denied",
        f"Skipped symlinked instruction file {linked}",
    ]
    assert not [kind for kind in kinds if kind["type"] == "tool_call_rejected"]
    assert (workspace / "sub/a").read_text() == (workspace / "sub/b").read_text() == "ok"
    session.close()


def test_tdd_real_runner_red_implementation_full_suite(tmp_path, monkeypatch):
    project_python(tmp_path, monkeypatch)
    test = "import unittest\nfrom calc import add\nclass Add(unittest.TestCase):\n def test_add(self): self.assertEqual(add(2,3),5)\n"
    command = "python3 -B -m unittest -- test_calc.py"
    verification = command + " && python3 -B -m unittest discover -s . -p '*test*.py'"
    agent, _, session, workspace, _ = setup(
        tmp_path,
        [
            call("read", {"path": "calc.py"}),
            call(
                "tdd_cycle",
                {
                    "behavior": "add returns the sum",
                    "runner": "unittest",
                    "test_file": "test_calc.py",
                    "cwd": ".",
                },
            ),
            call("write", {"path": "test_calc.py", "content": test}),
            call("shell", {"command": command, "cwd": "."}),
            call("edit", {"path": "calc.py", "old": "a-b", "new": "a+b"}),
            call("shell", {"command": verification, "cwd": "."}),
            answer(),
        ],
        "tdd",
    )
    (workspace / "calc.py").write_text("def add(a,b): return a-b\n")
    result = execute(agent)
    assert result["stop"] == "completed", result
    assert agent.tdd.phase == "green"
    # Explicit runs still work; Gear Fifth had already run each one after the preceding edit.
    assert [item["exit_code"] for item in result["commands"]] == [1, 1, 0, 0]
    session.close()


def test_tdd_only_one_reminder_and_no_unverified_completion(tmp_path):
    agent, provider, session, _, _ = setup(
        tmp_path,
        [call("write", {"path": "production.py", "content": "bad"}), answer(), answer()],
        "tdd",
    )
    result = execute(agent)
    assert result["stop"] == "error"
    assert len(provider.requests) == 3
    assert "TDD is unfinished" in render_report(result)
    session.close()


def test_cancellation_is_bounded_and_counts_incomplete_attempt(tmp_path):
    agent, provider, session, _, _ = setup(tmp_path, [])

    async def hanging(request, cancel):
        yield {"type": "usage", "usage": {"input_tokens": 12}}
        await asyncio.Event().wait()

    provider.stream = hanging

    async def run():
        cancel = asyncio.Event()
        asyncio.get_running_loop().call_later(0.02, cancel.set)
        return await asyncio.wait_for(agent.run_task("work", cancel), timeout=1)

    result = asyncio.run(run())
    assert result["stop"] == "cancelled"
    assert result["usage"]["input_tokens"] == 12
    assert result["usage"]["coverage"]["incomplete_attempts"] == 1
    session.close()


def test_undo_respects_read_only_policy_and_accepts_already_restored_files(tmp_path):
    agent, _, session, workspace, _ = setup(
        tmp_path,
        [
            call("read", {"path": "a"}),
            call("edit", {"path": "a", "old": "old", "new": "new"}),
            answer(),
        ],
    )
    source = workspace / "a"
    source.write_text("old")
    execute(agent)
    agent.policy.enforcement = {
        "kind": "os",
        "backend": "seatbelt",
        "fs": "read_only",
        "network": False,
    }
    with pytest.raises(GearFifthError, match="read-only"):
        asyncio.run(agent.undo())
    assert source.read_text() == "new"
    agent.policy.enforcement = {"kind": "host"}
    source.write_text("old")
    restored = asyncio.run(agent.undo())
    assert restored["restored"] == [str(source)]
    assert source.read_text() == "old"
    assert agent.checkpoints.plan() is None
    session.close()


class ChatOnlyProvider(Provider):
    def capabilities(self):
        return {"tool_calls": False, "streaming": True}


def chat_only_agent(tmp_path, replies, mode):
    agent, _, session, workspace, emitted = setup(tmp_path, [], mode=mode)
    provider = ChatOnlyProvider(replies)
    agent.provider = provider
    return agent, provider, session


def test_chat_only_model_gets_no_tools_and_build_says_what_it_cannot_do(tmp_path):
    agent, provider, session = chat_only_agent(
        tmp_path, [answer("Hello"), answer("Again")], "build"
    )
    try:
        report = asyncio.run(agent.run_task("hi"))
        assert report["stop"] == "completed" and report["final_text"] == "Hello"
        assert provider.requests[0]["tools"] == []
        assert asyncio.run(agent.run_task("more"))["stop"] == "completed"
    finally:
        agent.close()
    warnings = [e["kind"]["message"] for e in session.events if e["kind"]["type"] == "warning"]
    assert len(warnings) == 1
    assert "scripted/test is chat-only" in warnings[0]
    assert warnings[0].endswith(" Build mode needs a model with tool calls.")
    assert "Plan" not in warnings[0]


def test_plan_mode_with_a_chat_only_model_answers_and_says_so_once(tmp_path):
    """Plan is the mode for a model without tool calls: it answers from the conversation."""
    agent, provider, session = chat_only_agent(tmp_path, [answer("Hello"), answer("Again")], "plan")
    try:
        report = asyncio.run(agent.run_task("hi"))
        assert report["stop"] == "completed" and report["final_text"] == "Hello"
        assert provider.requests[0]["tools"] == []
        assert asyncio.run(agent.run_task("more"))["stop"] == "completed"
    finally:
        agent.close()
    warnings = [e["kind"]["message"] for e in session.events if e["kind"]["type"] == "warning"]
    assert warnings == [
        "scripted/test cannot use tools, so Plan answers from the conversation only and "
        "cannot read your files."
    ]


def test_tdd_refuses_a_chat_only_model_before_any_model_call(tmp_path):
    agent, provider, _ = chat_only_agent(tmp_path, [answer()], "tdd")
    report = execute(agent)
    assert report["stop"] == "error" and not provider.requests
    assert report["unresolved"][0] == (
        "TDD mode needs a model that makes tool calls, and scripted/test cannot use tools. "
        "Use Plan mode, which answers from the conversation only, or choose a model with "
        "tool calls."
    )


@pytest.mark.parametrize(
    "name,options",
    [
        # Reading calls written as text is off: even a call it could read stays text.
        # With it on, a call to a tool not offered gets corrections (test_text_calls).
        ("read", {"text_tool_calls": {"enabled": False}}),
        ("bash", {"text_tool_calls": {"enabled": False}}),
    ],
)
def test_tool_markup_in_a_reply_gets_one_local_notice_with_the_server_hint(tmp_path, name, options):
    markup = f'<tool_call>\n{{"name": "{name}", "arguments": {{"path": "a.txt"}}}}\n</tool_call>'
    agent, provider, session, _, _ = setup(tmp_path, [answer(markup), answer(markup)], **options)
    provider.tool_call_hint = lambda: "start vLLM with --enable-auto-tool-choice"
    try:
        assert asyncio.run(agent.run_task("read a.txt"))["stop"] == "completed"
        assert asyncio.run(agent.run_task("again"))["stop"] == "completed"
    finally:
        agent.close()
    warnings = [e["kind"]["message"] for e in session.events if e["kind"]["type"] == "warning"]
    assert warnings == [
        "The model wrote a tool call as text, so nothing was run. To fix this, "
        "start vLLM with --enable-auto-tool-choice."
    ]
    assert len(provider.requests) == 2
    assert not [e for e in session.events if e["kind"]["type"] == "tool_call_requested"]


def test_unsigned_reasoning_survives_a_mode_change_but_signed_thinking_does_not(tmp_path):
    reasoning = {"type": "thinking", "thinking": "plan", "signature": "", "field": "reasoning"}
    replies = [
        [
            {"type": "text_delta", "text": "first"},
            {"type": "content", "blocks": [reasoning, {"type": "text", "text": "first"}]},
            {"type": "done", "stop": {"kind": "end_turn"}},
        ],
        answer("second"),
    ]
    agent, provider, session, _, _ = setup(tmp_path, replies)
    try:
        assert asyncio.run(agent.run_task("one"))["stop"] == "completed"
        asyncio.run(agent.set_mode("plan"))
        assert asyncio.run(agent.run_task("two"))["stop"] == "completed"
    finally:
        agent.close()
    assert provider.requests[1]["messages"][1]["content"][0] == reasoning
    assert not [e for e in session.events if e["kind"]["type"] == "thinking_dropped"]
    signed = {"type": "thinking", "thinking": "x", "signature": "sig"}
    replies = [
        [
            {"type": "content", "blocks": [signed, {"type": "text", "text": "a"}]},
            {"type": "done", "stop": {"kind": "end_turn"}},
        ],
        answer("b"),
    ]
    (tmp_path / "signed").mkdir()
    agent, provider, session, _, _ = setup(tmp_path / "signed", replies)
    try:
        asyncio.run(agent.run_task("one"))
        asyncio.run(agent.set_mode("plan"))
        asyncio.run(agent.run_task("two"))
    finally:
        agent.close()
    assert all(
        block["type"] != "thinking" for block in provider.requests[1]["messages"][1]["content"]
    )


def test_the_report_names_a_declined_command_not_only_its_tool(tmp_path):
    replies = [call("shell", {"command": "python3 -m pytest -q\necho more"}), answer()]
    agent, _, _, _, _ = setup(tmp_path, replies)
    agent.approver = lambda request: {"decision": "reject", "note": "User declined"}
    report = execute(agent)
    assert report["unresolved"] == ["Run: python3 -m pytest -q not run: you declined it"]


def test_a_retry_before_the_reply_is_passed_on_as_a_transient_notice(tmp_path):
    retrying = {"type": "retrying", "attempt": 2, "of": 3, "reason": "HTTP 503"}
    agent, _, session, _, emitted = setup(tmp_path, [[retrying, *answer()]])
    assert execute(agent)["stop"] == "completed"
    notices = [event for event in emitted if event.get("type") == "model_retry"]
    assert notices == [{"type": "model_retry", "attempt": 2, "of": 3, "reason": "HTTP 503"}]
    assert not [event for event in session.events if "retry" in event["kind"]["type"]]


@pytest.mark.parametrize("where", ["before", "running", "after"])
def test_whatever_a_tool_call_raises_fails_only_that_call(tmp_path, monkeypatch, where):
    """An unexpected exception at any point of a call ends neither the task nor its journal."""
    replies = [call("read", {"path": "notes.txt"}, "r"), answer("Finished")]
    agent, provider, session, workspace, _ = setup(
        tmp_path, replies, mode="tdd" if where == "running" else "build"
    )
    (workspace / "notes.txt").write_text("NOTE_TEXT\n")

    def broken(*args, **kwargs):
        raise RuntimeError("broken part")

    if where == "before":
        monkeypatch.setattr(agent.guidance, "discover", broken)
    elif where == "running":
        from gearfifth.core.tdd import TddState

        # Each task starts with a new TddState.
        monkeypatch.setattr(TddState, "after", broken)
    else:
        monkeypatch.setattr(agent, "_shorten", broken)
    report = execute(agent)
    assert report["stop"] == "completed", report
    kinds = [event["kind"] for event in session.events]
    assert kinds[-1]["type"] == "turn_ended" and kinds[-1]["stop"] == "completed"
    ended = [
        kind
        for kind in kinds
        if kind["type"] in {"tool_call_rejected", "tool_finished"}
        and (kind.get("call_id") or kind.get("result", {}).get("call_id")) == "r"
    ]
    assert len(ended) == 1, ended
    sent = json.dumps(provider.requests[-1])
    if where == "before":
        assert ended[0]["type"] == "tool_call_rejected"
        assert ended[0]["error"]["code"] == "internal"
        assert "RuntimeError: broken part" in ended[0]["error"]["message"]
        assert "NOTE_TEXT" not in sent and "RuntimeError: broken part" in sent
    elif where == "running":
        assert ended[0]["result"]["status"] == "failed"
        assert ended[0]["result"]["error"]["code"] == "internal"
        assert "RuntimeError: broken part" in sent
    else:
        # The call had finished: its saved result is what the model gets.
        assert ended[0]["result"]["status"] == "success"
        assert "NOTE_TEXT" in sent
        warnings = [kind["message"] for kind in kinds if kind["type"] == "warning"]
        assert any("RuntimeError: broken part" in text for text in warnings), warnings
