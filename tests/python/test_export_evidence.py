"""Human exports retain scoped observations without granting model access to them."""

import copy
import json
import os
import re
import shutil
import stat
import subprocess
import sys
from pathlib import Path

import pytest
from test_core import answer, call, setup
from test_workflows import action, pipeline

import gearfifth
from gearfifth.core.history import Conversation
from gearfifth.export import PREVIEW_BYTES, PREVIEW_LINES, jsonl, markdown


def evidence(output, *, truncated=False, **extra):
    return {
        "seq": 7,
        "kind": {
            "type": "helper_tool_finished",
            "parent_call_id": "parent-h",
            "call": {"id": "child-h", "name": "read", "arguments": {}},
            "result": {
                "call_id": "child-h",
                "status": "success",
                "output": output,
                "truncated": truncated,
            },
            **extra,
        },
    }


def code_body(export):
    opening = re.search(r"(?m)^(`{3,})\n", export)
    assert opening is not None
    closing = export.index("\n" + opening[1], opening.end())
    return export[opening.end() : closing]


async def test_real_helper_export_keeps_full_recorded_evidence_outside_model_history(tmp_path):
    agent, provider, session, workspace, _ = setup(
        tmp_path,
        [
            call("task", {"prompt": "Read twice"}, "parent-h"),
            call("read", {"path": "evidence.txt"}, "first-h"),
            call("read", {"path": "evidence.txt"}, "second-h"),
            answer("Selected helper summary"),
            answer("Done"),
        ],
        helper_requests=4,
    )
    (workspace / "evidence.txt").write_text("HELPER_SAVED_EVIDENCE\n" + "Repeated evidence\n" * 150)
    try:
        assert (await agent.run_task("Inspect with a helper"))["stop"] == "completed"
        before_events = copy.deepcopy(session.events)
        before_messages = copy.deepcopy(agent.conversation.messages)
        before_reads = dict(agent.tools.reads)
        before_requests = copy.deepcopy(provider.requests)
        exported = markdown(session.events)
        assert exported.count("HELPER_SAVED_EVIDENCE") == 2
        assert "Subagent of call parent-h · tool read · call first-h · event" in exported
        assert "Subagent of call parent-h · tool read · call second-h · event" in exported
        assert "subagent's context used shortened text referring to call first-h" in exported
        assert "Selected helper summary" in exported
        assert "HELPER_SAVED_EVIDENCE" not in json.dumps(before_messages)
        assert session.events == before_events and agent.conversation.messages == before_messages
        assert agent.tools.reads == before_reads == {}
        assert provider.requests == before_requests
        assert Conversation.from_events(session.events).messages == before_messages
        assert [json.loads(line) for line in jsonl(session.events).splitlines()] == before_events
    finally:
        agent.close()
        await agent.tools.close()
        session.close()


async def test_real_workflow_export_identifies_parent_step_and_saved_child_result(tmp_path):
    flow = pipeline(action("inspect", "read", path="evidence.txt"), output={"done": True})
    agent, provider, session, workspace, _ = setup(
        tmp_path, [call("workflow", flow, "parent-w"), answer()], workflows={"enabled": True}
    )
    (workspace / "evidence.txt").write_text("WORKFLOW_SAVED_EVIDENCE")
    try:
        assert (await agent.run_task("Inspect through workflow"))["stop"] == "completed"
        before = copy.deepcopy(session.events)
        messages = copy.deepcopy(agent.conversation.messages)
        reads = dict(agent.tools.reads)
        exported = markdown(session.events)
        child = next(
            event["kind"]["call"]["id"]
            for event in session.events
            if event["kind"].get("workflow", {}).get("step") == "inspect"
        )
        escaped_child = child.replace("_", "\\_")
        assert f"Workflow parent-w · step inspect · tool read · call {escaped_child}" in exported
        assert "Parent · tool workflow · call parent-w · event" in exported
        assert "WORKFLOW_SAVED_EVIDENCE" in exported
        assert "WORKFLOW_SAVED_EVIDENCE" not in json.dumps(provider.requests[-1])
        assert session.events == before and agent.conversation.messages == messages
        assert agent.tools.reads == reads
        assert Conversation.from_events(session.events).messages == messages
    finally:
        agent.close()
        await agent.tools.close()
        session.close()


@pytest.mark.parametrize(
    "output",
    [
        "x" * (2 * 1024 * 1024),
        "😀é" * 20_000,
        "line\n" * 100_000,
        "\x1b\u202e" * 20_000,
        "`" * (PREVIEW_BYTES * 2),
    ],
)
def test_tool_previews_bound_rendered_utf8_bytes_and_lines(output):
    exported = markdown([evidence(output)])
    preview = code_body(exported)
    assert len(preview.encode()) <= PREVIEW_BYTES
    assert len(preview.splitlines()) <= PREVIEW_LINES
    assert len(exported.encode()) < PREVIEW_BYTES * 3 + 1024
    assert "Export preview clipped" in exported and "/details 7" in exported
    assert "Tool capture was truncated" not in exported
    assert "\x1b" not in exported and "\u202e" not in exported


def test_capture_truncation_and_model_shortening_never_imply_missing_source_is_saved():
    event = evidence(
        "Only captured evidence",
        truncated=True,
        model_output="Reference to earlier text",
        refers_to="base",
    )
    exported = markdown([event])
    assert "Only captured evidence" in exported and "Reference to earlier text" not in exported
    assert "subagent's context used shortened text referring to call base" in exported
    assert (
        "Tool capture was truncated; omitted source content is not present in this record"
        in exported
    )
    assert "Export preview clipped" not in exported
    assert json.loads(jsonl([event])) == event


def test_scoped_metadata_and_evidence_cannot_inject_markdown_structure():
    event = evidence("````\nCaptured \x1b[2J\u202e text")
    event["kind"]["parent_call_id"] = "bad\n# Spoofed\n```<script>"
    event["kind"]["call"]["name"] = "read\t[click](https://example.invalid)"
    event.pop("seq")
    exported = markdown([event])
    assert "\n# Spoofed" not in exported and "<script>" not in exported
    assert "[click](" not in exported and "\x1b" not in exported
    assert "\\x1b[2J" in exported and "\\u{202e}" in exported
    assert "`````\n````\n" in exported and "event unknown" in exported
    assert "Parent ·" in markdown(
        [
            {"kind": {"type": "tool_call_requested", "call": []}},
            {"kind": {"type": "tool_call_requested", "call": {"id": "c"}, "workflow": []}},
            {
                "kind": {
                    "type": "tool_finished",
                    "result": {"call_id": "c", "status": "success", "output": "saved"},
                }
            },
        ]
    )


async def test_cli_exports_scoped_evidence_privately_without_overwrite_or_provider(tmp_path):
    agent, _, session, workspace, _ = setup(
        tmp_path,
        [
            call("task", {"prompt": "Read"}, "parent-h"),
            call("read", {"path": "evidence.txt"}, "child-h"),
            answer("Helper summary"),
            answer(),
        ],
        helper_requests=3,
    )
    (workspace / "evidence.txt").write_text("CLI_HELPER_EVIDENCE")
    try:
        assert (await agent.run_task("Inspect"))["stop"] == "completed"
        events = copy.deepcopy(session.events)
        home = tmp_path / "cli-home"
        directory = home / ".gearfifth" / "sessions"
        directory.mkdir(parents=True)
        shutil.copy2(session.path, directory / session.path.name)
        output = tmp_path / "transcript.md"
        command = [
            sys.executable,
            "-m",
            "gearfifth",
            "--workspace",
            str(workspace),
            "export",
            session.id,
        ]
        env = {
            "HOME": str(home),
            "PATH": os.environ.get("PATH", ""),
            "PYTHONPATH": str(Path(gearfifth.__file__).resolve().parent.parent),
        }
        result = subprocess.run(
            command + ["--output", str(output)],
            cwd=workspace,
            env=env,
            capture_output=True,
            text=True,
            timeout=10,
        )
        assert result.returncode == 0, result.stderr
        helper_seq = next(e["seq"] for e in events if e["kind"]["type"] == "helper_tool_finished")
        trace = subprocess.run(
            command + ["--tool-step", str(helper_seq)],
            cwd=workspace,
            env=env,
            capture_output=True,
            text=True,
            timeout=10,
        )
        assert trace.returncode == 0, trace.stderr
        assert trace.stdout.splitlines()[2:] == [
            f"- Step {helper_seq} · task 1 · helper · read · success"
        ]
        assert "CLI_HELPER_EVIDENCE" not in trace.stdout and "Helper summary" not in trace.stdout
        saved = output.read_bytes()
        assert b"CLI_HELPER_EVIDENCE" in saved and b"Subagent of call parent-h" in saved
        assert stat.S_IMODE(output.stat().st_mode) == 0o600
        refused = subprocess.run(
            command + ["--output", str(output)],
            cwd=workspace,
            env=env,
            capture_output=True,
            text=True,
            timeout=10,
        )
        assert refused.returncode != 0 and output.read_bytes() == saved
        raw = subprocess.run(
            command + ["--format", "jsonl"],
            cwd=workspace,
            env=env,
            capture_output=True,
            text=True,
            timeout=10,
        )
        assert raw.returncode == 0, raw.stderr
        assert [json.loads(line) for line in raw.stdout.splitlines()] == events
    finally:
        agent.close()
        await agent.tools.close()
        session.close()


def test_transcript_writes_a_resume_marker_only_before_new_content():
    def event(seq, kind):
        return {"session": "child", "seq": seq, "kind": kind}

    resumed = {"type": "session_resumed", "last_seq": 1, "partial_tail": False, "uncertain": []}
    events = [
        event(1, {"type": "session_started", "workspace": "/work", "model": {}, "mode": "build"}),
        event(2, {"type": "user_message", "text": "First task"}),
        event(3, {"type": "turn_ended", "stop": "completed"}),
        event(4, {"type": "user_message", "text": "Second task"}),
        event(5, {"type": "turn_ended", "stop": "completed"}),
        event(6, {"type": "session_forked", "from": "parent", "after_task": 4, "parent_seq": 5}),
        event(7, resumed),
        event(8, resumed),
        event(9, resumed),
        event(10, {"type": "user_message", "text": "Third task"}),
        event(11, resumed),
    ]
    text = markdown(events)
    assert text.count("_Resumed session._") == 1
    assert "_Forked from parent after task 2._\n\n_Resumed session._\n\n## Task 3" in text
    assert text.endswith("## Task 3: Third task\n")


def test_a_model_change_is_one_line_in_the_transcript():
    events = [
        {
            "seq": 1,
            "kind": {
                "type": "model_changed",
                "from": {"provider": "local", "model": "a"},
                "to": {"provider": "hosted", "model": "b\nsecond line"},
                "by": "user",
            },
        }
    ]
    shown = markdown(events)
    assert "_Model changed to hosted/b\\\\nsecond line._\n" in shown
    assert shown.count("\n") == 1


def test_the_transcript_says_which_commands_ran_without_a_question():
    """The approval a session started with, and each switch between Ask, Auto and Sandbox."""
    sandbox = {"kind": "os", "backend": "seatbelt", "fs": "workspace_write", "network": False}
    host = {"kind": "host"}

    def event(seq, kind):
        return {"session": "s", "seq": seq, "kind": kind}

    def switch(by, approval, enforcement):
        summary = {"by": by, "summary": "Switched", "revision": 1}
        return {
            "type": "policy_changed",
            **summary,
            "approval": approval,
            "enforcement": enforcement,
        }

    start = {"type": "session_started", "workspace": "/work", "model": {}, "mode": "build"}
    events = [
        event(1, {**start, "approval": "remember", "enforcement": host}),
        event(2, switch("user", "auto", sandbox)),
        event(3, {"type": "user_message", "text": "Run the build"}),
        event(4, switch("user", "remember", host)),
        event(5, switch("system", "always", host)),
        event(6, switch("user", "auto", host)),
        # A 0.3.0 record without the setting is not shown.
        event(7, {"type": "policy_changed", "by": "user", "summary": "Policy", "revision": 2}),
    ]
    text = markdown(events)
    # Today's words: the permissions, and where Sandbox lets commands write.
    assert "Mode: build\n\nPermissions: Ask (commands run on this machine)\n\n" in text
    # Any approval inside the OS sandbox is Sandbox, as Auto saved it before.
    assert (
        "_Switched to Sandbox (writes only in this folder, network off)._\n\n"
        "## Task 1: Run the build\n\n"
        "_Switched to Ask (commands run on this machine)._\n\n"
        "_Continued on Ask, every time (commands run on this machine)._\n\n"
        "_Switched to Auto (commands run on this machine)._\n"
    ) in text
    assert "Approval:" not in text and "workspace sandbox" not in text
    assert text.count("_Switched") == 3


def test_what_the_question_offered_is_in_the_words_of_its_answers():
    """A fetch's summary holds the line of what s allows; the transcript names the
    answer that offered it, as the question showed it."""
    summary = (
        "Fetch https://a.test/\nGET only, with no cookies or credentials; redirects to "
        "other hosts are not followed.\ns allows any page on https://a.test until exit."
    )
    result = {"call_id": "f", "status": "success", "output": "page"}
    events = [
        {
            "session": "s",
            "seq": 1,
            "kind": {"type": "tool_started", "call_id": "f", "summary": summary},
        },
        {"session": "s", "seq": 2, "kind": {"type": "tool_finished", "result": result}},
    ]
    text = markdown(events)
    assert "Offered: Yes, allow any page on https://a\\.test for this session" in text
    assert "s allows" not in text and "until exit" not in text


def test_a_write_shows_its_diff_in_a_block_and_restored_files_by_their_names():
    def event(seq, kind):
        return {"session": "s", "seq": seq, "kind": kind}

    start = {"type": "session_started", "workspace": "/work", "model": {}, "mode": "build"}
    summary = "Write hello.txt\n--- hello.txt\n+++ hello.txt\n@@ -0,0 +1 @@\n+hi"
    result = {"call_id": "w", "status": "success", "output": "Wrote hello.txt"}
    events = [
        event(1, start),
        event(2, {"type": "tool_started", "call_id": "w", "summary": summary}),
        event(3, {"type": "tool_finished", "result": result}),
        event(4, {"type": "files_restored", "task": 2, "files": ["/work/hello.txt", "/else/a"]}),
    ]
    text = markdown(events)
    assert "Action: Write hello\\.txt\n\n```\n--- hello.txt\n+++ hello.txt\n" in text
    assert "@@ -0,0 +1 @@\n+hi\n```\n" in text
    assert "_Files restored: hello\\.txt, /else/a._" in text
