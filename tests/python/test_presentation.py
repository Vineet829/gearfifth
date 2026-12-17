import asyncio
import io
import json
import types
from pathlib import Path

import pytest
from prompt_toolkit.utils import get_cwidth

from gearfifth.approval_review import action_overview
from gearfifth.export import markdown
from gearfifth.presentation import (
    STOP_LABELS,
    Presenter,
    action_preview,
    approval_line,
    attachment_note,
    context_label,
    home_location,
    sandbox_refusal,
    sanitize,
    show_status,
    summary,
    task_report,
)


def test_stream_chunks_cannot_smuggle_terminal_controls():
    output = io.StringIO()
    presenter = Presenter(output=output)
    for text in ["normal ", "\x1b", "[3", "1mred\x1b[", "0m \x1b", "[2Jevil\u202ereversed"]:
        presenter.event({"type": "assistant_delta", "text": text})
    presenter.flush_stream()
    assert "\x1b" not in output.getvalue()
    assert output.getvalue() == "normal red \\x1b[2Jevil\\u{202e}reversed\n"


def test_approval_text_preserves_visible_exact_control_spelling():
    assert sanitize("echo \x1b[31m\r\u200b", exact=True) == "echo \\x1b[31m\\x0d\\u{200b}"


def test_json_transient_and_durable_envelopes_are_distinct():
    output = io.StringIO()
    presenter = Presenter(True, output)
    presenter.event({"type": "tool_output_delta", "chunk": "\x1b[2J"})
    durable = {"v": 1, "kind": {"type": "warning", "message": "safe"}}
    presenter.event(durable)
    first, second = map(json.loads, output.getvalue().splitlines())
    assert first["transient"]["chunk"] == "\x1b[2J"
    assert second == durable
    assert "\x1b" not in output.getvalue()


def test_export_tool_output_cannot_close_its_code_fence():
    text = markdown(
        [
            {
                "kind": {
                    "type": "tool_finished",
                    "result": {"call_id": "c", "status": "success", "output": "```\nuntrusted"},
                }
            }
        ]
    )
    assert "````\n```\nuntrusted\n````" in text


class TtyOutput(io.StringIO):
    def isatty(self):
        return True


def plain_presenter(workspace=None):
    """An undecorated presenter, as with redirected output, without color."""
    output = io.StringIO()
    presenter = Presenter(output=output)
    presenter.workspace = workspace
    return presenter, output


def decorated_presenter(monkeypatch, columns=80):
    monkeypatch.setenv("TERM", "xterm-256color")
    monkeypatch.setenv("NO_COLOR", "1")
    monkeypatch.setattr("gearfifth.presentation.terminal_columns", lambda output: columns)
    output = TtyOutput()
    return Presenter(output=output), output


EDIT = "Edit value.txt\n--- value.txt\n+++ value.txt\n@@ -1,2 +1,2 @@\n-broken\n+fixed\n keep\n"


def test_edit_preview_is_one_line_with_the_file_name_and_line_counts(monkeypatch):
    presenter, output = decorated_presenter(monkeypatch)
    presenter.event({"type": "tool_started", "tool": "edit", "summary": EDIT})
    assert output.getvalue() == "  ↳ Edit value.txt (+1 −1)\n"
    long_path = EDIT.replace("value.txt", "folder/" * 20 + "value.txt")
    assert action_preview("edit", long_path, 40).startswith("Edit …")
    assert action_preview("edit", long_path, 40).endswith("value.txt (+1 −1)")
    assert get_cwidth(action_preview("edit", long_path, 40)) <= 40
    shortened = "Write a.txt\n--- a.txt\n+++ a.txt\n+x\n[preview shortened; full change is in action arguments]"
    assert action_preview("write", shortened, 76) == "Write a.txt (large change)"
    background = "Background · continues after you leave · stop with /jobs\nRun: sleep 5"
    assert action_preview("background", background, 76) == (
        "Run in background: sleep 5 · stop with /jobs"
    )
    assert action_preview("shell", "Run: printf 'a\\tb'", 76) == "Run: printf 'a\\tb'"


def test_declined_action_is_answered_once_by_name_without_an_internal_code():
    presenter, output = plain_presenter()
    action = {"call": {"id": "call-1", "name": "shell"}, "summary": "Run: python3 -m pytest"}
    presenter.event({"type": "approval_requested", "request": {"id": "r1", "action": action}})
    presenter.event(
        {
            "type": "approval_resolved",
            "request_id": "r1",
            "response": {"decision": "reject", "note": "User declined"},
        }
    )
    presenter.event(
        {
            "type": "tool_call_rejected",
            "call_id": "call-1",
            "error": {"code": "approval_rejected", "message": "Not approved by the user"},
        }
    )
    shown = output.getvalue()
    # The one set of answers, as the question offered them.
    assert "→ No\n" in shown and "declined" not in shown
    assert "approval_rejected" not in shown and "Not approved" not in shown


@pytest.mark.parametrize(
    "response,answer",
    [
        ({"decision": "approve", "scope": "once"}, "→ Yes\n"),
        ({"decision": "approve", "scope": "session"}, "→ Yes, for this session\n"),
        ({"decision": "reject"}, "→ not run"),
        (
            {"decision": "reject", "note": "Task stopped by user"},
            "→ not run (task stopped by user)",
        ),
    ],
)
def test_every_approval_answer_is_recorded_below_the_question(response, answer):
    presenter, output = plain_presenter()
    presenter.event({"type": "approval_requested", "request": {"id": "r", "action": {}}})
    presenter.event({"type": "approval_resolved", "request_id": "r", "response": response})
    assert answer in output.getvalue()


def test_a_session_answer_to_a_grant_points_to_the_scope_stated_above():
    # web_fetch's `s` covers the site its question names, not only the same action.
    presenter, output = plain_presenter()
    action = {"call": {"id": "c"}, "summary": "Fetch https://a.test/", "grant": "web_fetch x"}
    presenter.event({"type": "approval_requested", "request": {"id": "r", "action": action}})
    response = {"decision": "approve", "scope": "session"}
    presenter.event({"type": "approval_resolved", "request_id": "r", "response": response})
    assert "  → Yes, for this session\n" in output.getvalue()
    assert "same action" not in output.getvalue() and "allowed" not in output.getvalue()


def test_an_approved_action_that_still_fails_shows_why():
    presenter, output = plain_presenter()
    action = {"call": {"id": "c"}, "summary": "Run: ls"}
    presenter.event({"type": "approval_requested", "request": {"id": "r", "action": action}})
    presenter.event(
        {"type": "approval_resolved", "request_id": "r", "response": {"decision": "approve"}}
    )
    presenter.event(
        {
            "type": "tool_call_rejected",
            "call_id": "c",
            "error": {"code": "approval_rejected", "message": "Approval expired or action changed"},
        }
    )
    assert "Approval expired or action changed" in output.getvalue()


def test_a_rejected_tool_call_names_its_action_in_one_muted_format(tmp_path):
    presenter, output = plain_presenter(tmp_path)
    presenter.event(
        {
            "type": "tool_call_requested",
            "call": {
                "id": "c1",
                "name": "read",
                "arguments": {"path": str(tmp_path / "missing.txt")},
            },
        }
    )
    presenter.event(
        {
            "type": "tool_call_rejected",
            "call_id": "c1",
            "error": {"code": "path_not_found", "message": "Path does not exist"},
        }
    )
    assert output.getvalue() == (
        "  › Read missing.txt · not run: Path does not exist (the model was told)\n"
    )


def test_a_write_over_a_large_existing_file_shows_that_the_file_exists(monkeypatch, tmp_path):
    from gearfifth.protocol import GearFifthError
    from gearfifth.tools import ToolRegistry

    workspace = tmp_path / "work"
    workspace.mkdir()
    (workspace / "index.html").write_bytes(b"<p>old</p>\n" * 52_795 + b"x" * 8)
    registry = ToolRegistry(workspace, {"home": str(tmp_path), "mode": "build"})
    write = {"id": "c", "name": "write", "arguments": {"path": "index.html", "content": "x"}}
    with pytest.raises(GearFifthError) as refused:
        asyncio.run(registry.prepare(write))
    presenter, output = decorated_presenter(monkeypatch, columns=160)
    presenter.workspace = workspace
    presenter.event({"type": "tool_call_requested", "call": write})
    presenter.event(
        {"type": "tool_call_rejected", "call_id": "c", "error": refused.value.to_dict()}
    )
    assert output.getvalue() == (
        "  ↳ Write index.html · not run: index.html already exists (567 KiB) and is too "
        "large for Gear Fifth to replace (the model was told)\n"
    )


async def test_plan_mode_refusal_says_which_mode_allows_the_change():
    presenter, output = plain_presenter()
    async with presenter.working("plan"):
        presenter.event(
            {"type": "tool_call_requested", "call": {"id": "c", "name": "edit", "arguments": {}}}
        )
        presenter.event(
            {
                "type": "tool_call_rejected",
                "call_id": "c",
                "error": {
                    "code": "mode_forbidden",
                    "message": "Ask and Plan allow only read/search tools",
                },
            }
        )
    assert (
        "edit · not run: Ask and Plan allow only read/search tools; Build mode allows this "
        "(/mode build) (the model was told)"
    ) in output.getvalue()


def test_outcome_line_names_the_last_command_exit_status_not_a_check():
    report = {"stop": "completed"}
    assert summary({**report, "commands": [{"exit_code": 3, "status": "failed"}]}) == (
        "  done · last command exit 3"
    )
    assert summary({**report, "commands": [{"exit_code": 0, "status": "success"}]}) == (
        "  done · last command exit 0"
    )
    background = {"exit_code": None, "status": "success"}
    assert summary({**report, "commands": [background]}) == "  done"
    stopped = {"exit_code": None, "status": "failed"}
    assert summary({**report, "commands": [stopped]}) == "  done · last command did not finish"


@pytest.mark.parametrize(
    "error,expected",
    [
        (
            {"code": "io", "message": "Command exited unsuccessfully"},
            "Command exited with status 3",
        ),
        (
            {"code": "cancelled", "message": "Command stopped; partial side effects may remain"},
            "Command stopped; partial side effects may remain",
        ),
    ],
)
def test_a_failed_command_shows_its_exit_status(error, expected):
    presenter, output = plain_presenter()
    result = {"call_id": "c", "status": "failed", "output": "", "exit_code": 3, "error": error}
    presenter.event({"type": "tool_finished", "result": result})
    assert output.getvalue() == f"  {expected}\n"


SANDBOX_NOTE = (
    "Sandbox: on Linux, commands here cannot create, rename or delete files in this "
    "folder; they can only change files that already exist. Send new files to $TMPDIR. "
    "Switch to Ask (Shift-Tab or /ask) to run it on this computer."
)


@pytest.mark.parametrize("decorated", [False, True])
def test_a_command_the_sandbox_refused_says_why_after_its_exit_status(monkeypatch, decorated):
    presenter, output = decorated_presenter(monkeypatch) if decorated else plain_presenter()
    result = {"call_id": "c", "status": "failed", "output": "", "exit_code": 1}
    result["error"] = {"code": "io", "message": "Command exited unsuccessfully"}
    presenter.event({"type": "tool_finished", "result": {**result, "sandbox_note": SANDBOX_NOTE}})
    assert output.getvalue() == f"  Command exited with status 1\n  {SANDBOX_NOTE}\n"


def test_a_command_that_ended_with_0_still_says_what_the_sandbox_refused():
    """`npm install | tail` ends with 0 although npm could not connect."""
    presenter, output = plain_presenter()
    result = {"call_id": "c", "status": "success", "output": "", "exit_code": 0}
    presenter.event({"type": "tool_finished", "result": {**result, "sandbox_note": SANDBOX_NOTE}})
    assert output.getvalue() == f"  {SANDBOX_NOTE}\n"


def test_attachments_are_listed_and_missing_files_are_named(tmp_path):
    (tmp_path / "notes.txt").write_text("a\n")
    message = {
        "text": "look at @notes.txt, @missing.py and ask @someone",
        "attachments": [{"path": str(tmp_path / "notes.txt"), "text": "a\n"}],
    }
    assert attachment_note(message, tmp_path) == (
        "Attached notes.txt · @missing.py not found, not attached"
    )
    assert attachment_note({"text": "thanks @someone"}, tmp_path) == ""
    presenter, output = plain_presenter(tmp_path)
    presenter.event({"type": "user_message", **message})
    assert output.getvalue() == "  Attached notes.txt · @missing.py not found, not attached\n"


def test_report_and_overview_show_workspace_paths_relative_to_it(tmp_path):
    report = {
        "stop": "completed",
        "changed_files": [str(tmp_path / "src/a.txt"), "/elsewhere/b.txt"],
        "commands": [
            {
                "summary": "Background · continues after you leave · stop with /jobs\nRun: sleep 9",
                "status": "success",
                "exit_code": None,
            }
        ],
    }
    text = task_report(report, tmp_path)
    assert "Changed files: src/a.txt, /elsewhere/b.txt" in text
    assert "  Run: sleep 9 — started in the background" in text
    action = {
        "call": {"name": "edit"},
        "effects": ["write"],
        "cwd": str(tmp_path),
        "targets": [
            {"path": str(tmp_path / "value.txt"), "access": "modify"},
            {"path": str(tmp_path / " padded.txt"), "access": "create"},
        ],
    }
    assert action_overview(action, tmp_path) == [
        "Tool: edit · Effects: write",
        "modify: value.txt",
        'create: " padded.txt"',
    ]
    action["cwd"] = "/outside"
    assert "Directory: /outside" in action_overview(action, tmp_path)


def test_unmeasured_context_is_unknown_and_home_folder_is_a_tilde(monkeypatch, tmp_path):
    # A new session has sent nothing yet. A resumed one (a blank report) and a
    # stopped task (no count) lack a measured size; neither is known to be empty.
    assert context_label({}, new_session=True) == ("context: none yet", "muted")
    assert context_label({}) == ("context: unknown", "muted")
    assert context_label({"stop": None, "context_tokens": None}) == ("context: unknown", "muted")
    stopped = {"stop": "cancelled", "context_tokens": None, "context_window": 100000}
    assert context_label(stopped, meter=True) == ("context: unknown", "muted")
    # Plain words: how many tokens, of how many the model's window holds.
    assert context_label({"context_tokens": 1300})[0] == "1.3k tokens"
    assert context_label({"context_tokens": 1300}, new_session=True)[0] == "1.3k tokens"
    known = {"context_tokens": 3400, "context_window": 1_000_000}
    assert context_label(known) == ("3.4k of 1M tokens", "muted")
    assert context_label(known, meter=True)[0] == "▱▱▱▱▱▱▱▱ 3.4k of 1M tokens"
    monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)
    assert home_location(tmp_path) == "~"
    assert home_location(tmp_path / "project") == "~/project"
    assert home_location(Path("/elsewhere")) == "/elsewhere"


async def test_workspace_preparation_is_not_counted_as_a_slow_model(monkeypatch):
    monkeypatch.setattr("gearfifth.presentation.SLOW_REPLY_SECONDS", 0.2)
    presenter, output = decorated_presenter(monkeypatch)
    async with presenter.working("build", preparing=True):
        await asyncio.sleep(0.3)
        assert "Preparing workspace" in output.getvalue()
        assert "waiting for the model" not in output.getvalue().lower()
        presenter.event({"kind": {"type": "user_message", "text": "hi"}})
        await asyncio.sleep(0.15)
        assert "Waiting for the model" in output.getvalue()


async def test_activity_says_the_model_is_still_awaited_after_a_long_silence(monkeypatch):
    monkeypatch.setattr("gearfifth.presentation.SLOW_REPLY_SECONDS", 0.2)
    presenter, output = decorated_presenter(monkeypatch)
    async with presenter.working("build"):
        await asyncio.sleep(0.05)
        assert "Waiting for the model" in output.getvalue()
        await asyncio.sleep(0.4)
    assert "Still waiting for the model" in output.getvalue()


def test_decorated_output_keeps_blank_lines_single(monkeypatch):
    presenter, output = decorated_presenter(monkeypatch)
    presenter.write("first")
    for _ in range(3):
        presenter.write()
    presenter.write("second")
    assert output.getvalue() == "first\n\nsecond\n"


def status_config(approval):
    return {
        "workspace": "/work",
        "mode": "build",
        "approval": approval,
        "model": {"provider": "offline", "model": "m"},
        "enforcement": {"kind": "host"},
        "limits": {"max_turns": 5, "max_task_duration_ms": 1000},
    }


def test_remember_choice_says_what_it_covers_and_status_points_to_it():
    presenter, output = plain_presenter()
    request = {"action": {"summary": "Run: ls"}, "scopes": ["once", "session"]}
    presenter.approval(request, interactive=True)
    assert "allow? [y yes / s yes, for this session / n no]" in output.getvalue()
    presenter, output = plain_presenter()
    show_status(presenter, status_config("always"), "s1", None)
    assert "permissions: Ask, asks before every change or command, every time" in (
        output.getvalue()
    )
    assert (
        "Shift-Tab switches between Ask and Auto; /ask, /auto or /sandbox chooses one"
        in output.getvalue()
    )
    presenter, output = plain_presenter()
    show_status(presenter, status_config("remember"), "s1", None)
    assert "(s) allows the same action until exit" in output.getvalue()
    assert "--approval" not in output.getvalue()


SANDBOX = {"kind": "os", "backend": "seatbelt", "fs": "workspace_write", "network": False}


def test_status_names_sandbox_mode_its_sandbox_and_that_web_pages_are_off():
    presenter, output = plain_presenter()
    show_status(presenter, {**status_config("auto"), "enforcement": SANDBOX}, "s1", None)
    shown = output.getvalue()
    assert "edit files and run commands · permissions: Sandbox, runs without asking" in shown
    assert "OS sandbox: writes only in this folder · network off, so no web pages\n" in shown
    assert "the browser is off in the sandbox; MCP calls run only for trusted_tools" in shown
    presenter, output = plain_presenter()
    show_status(presenter, status_config("auto"), "s1", None)
    shown = output.getvalue()
    assert (
        "edit files and run commands · permissions: Auto, asks about destructive or unknown actions"
        in shown
    )
    assert "commands run on this machine, not sandboxed" in shown


@pytest.mark.parametrize(
    ("enforcement", "line"),
    [
        (
            {**SANDBOX, "network": True},
            "Sandbox: runs without asking inside the folder's sandbox, with the network on. "
            "This includes deleting files in this folder; protected files and .git stay closed.",
        ),
        (
            {**SANDBOX, "backend": "bubblewrap", "network": True},
            "Sandbox: runs without asking inside the folder's sandbox, with the network on. "
            "Commands can change existing files in this folder, but not create, rename or "
            "delete them; protected files and .git stay closed.",
        ),
        (
            {**SANDBOX, "fs": "read_only"},
            "Sandbox: runs without asking inside a read-only sandbox, with the network off, "
            "so no web pages. Files in this folder cannot be changed; protected files and .git "
            "stay closed.",
        ),
    ],
)
def test_the_sandbox_line_says_exactly_what_runs_without_a_question(enforcement, line):
    previous = {"approval": "remember", "enforcement": {"kind": "host"}}
    for approval in ("auto", "remember"):
        switch = {"approval": approval, "enforcement": enforcement, "previous": previous}
        assert approval_line(switch) == line


def test_the_auto_line_says_what_it_asks_and_its_one_risk():
    previous = {"approval": "remember", "enforcement": {"kind": "host"}}
    switch = {"approval": "auto", "enforcement": {"kind": "host"}, "previous": previous}
    assert approval_line(switch) == (
        "Auto: runs on this computer without asking, except before what cannot be undone, "
        "changes outside this folder or to protected files, and what reaches other computers. "
        "It also asks about unrecognized commands. Builds and tests can run project code "
        "with your permissions."
    )


def test_the_ask_line_names_isolation_only_when_it_leaves_the_sandbox():
    def switch(approval, enforcement, before=SANDBOX):
        previous = {"approval": "auto", "enforcement": before}
        return {"approval": approval, "enforcement": enforcement, "previous": previous}

    assert approval_line(switch("remember", {"kind": "host"})) == (
        "Ask: asks before every change or command. "
        "Commands run on this computer again, without the sandbox."
    )
    assert approval_line(switch("always", {"kind": "host"}, {"kind": "host"})) == (
        "Ask: asks before every change or command."
    )


def test_the_refusal_line_says_why_in_one_line():
    line = sandbox_refusal(
        "seatbelt self-check failed: sandbox-exec: sandbox_apply: Operation not permitted\n"
    )
    assert line == (
        "Sandbox is not available: the sandbox failed its self-check (sandbox-exec: "
        "sandbox_apply: Operation not permitted). Still on Ask."
    )
    assert sandbox_refusal("bubblewrap self-check failed: ", "auto") == (
        "Sandbox is not available: the sandbox failed its self-check. Still on Auto."
    )
    assert sandbox_refusal("Install bubblewrap 0.12.0 or newer at /usr/bin/bwrap") == (
        "Sandbox is not available: Install bubblewrap 0.12.0 or newer at "
        "/usr/bin/bwrap. Still on Ask."
    )
    assert sandbox_refusal("first\nsecond\x1b[2J") == (
        "Sandbox is not available: first. Still on Ask."
    )


def test_the_first_line_names_no_approval_so_a_switch_leaves_it_as_it_was(monkeypatch):
    from gearfifth.presentation import show_welcome
    from gearfifth.terminal_screen import Conversation

    class Screen:
        def __init__(self):
            self.conversation = Conversation(lambda: None)

        def write(self, text, shape=None):
            self.conversation.write(text, shape)

        def write_row(self, text, layout, shape=None):
            self.conversation.write_row(text, layout, shape)

        def recent_lines(self, count):
            return self.conversation.recent(count)

        def rewrite(self, line, text):
            self.conversation.rewrite(line, text)

        def refresh(self, line):
            self.conversation.refresh(line)

    def shown(screen):
        return ["".join(part[1] for part in line) for line in screen.conversation.lines]

    for columns in (100, 40):
        presenter, _ = decorated_presenter(monkeypatch, columns)
        presenter.screen = screen = Screen()
        config = status_config("remember")
        show_welcome(presenter, config, "s1", None)
        before = shown(screen)
        assert "Ask before" not in " ".join(before) and "sandbox" not in " ".join(before)
        presenter.permissions_changed({**config, "approval": "auto", "enforcement": SANDBOX})
        # Ask or Auto is in the status line; the first line stays as it was.
        assert shown(screen) == before


def test_a_retry_is_shown_with_its_attempt_and_reason(monkeypatch):
    presenter, output = plain_presenter()
    presenter.event({"type": "model_retry", "attempt": 2, "of": 3, "reason": "HTTP 503"})
    assert output.getvalue() == "  Retrying (2 of 3) after HTTP 503\n"
    presenter, output = decorated_presenter(monkeypatch)
    presenter.event({"type": "model_retry", "attempt": 3, "of": 3, "reason": "a timeout"})
    assert "  Retrying (3 of 3) after a timeout\n" in output.getvalue()


def test_session_warnings_are_marked_as_warnings(monkeypatch):
    presenter, output = plain_presenter()
    presenter.warning("Workspace is your home folder")
    assert output.getvalue() == "Warning: Workspace is your home folder\n"
    monkeypatch.delenv("NO_COLOR", raising=False)
    monkeypatch.setenv("TERM", "xterm-256color")
    monkeypatch.setattr("gearfifth.presentation.terminal_columns", lambda output: 80)
    output = TtyOutput()
    Presenter(output=output).warning("Workspace is your home folder")
    shown = output.getvalue()
    assert sanitize(shown) == "  ! Workspace is your home folder\n" and "\x1b[" in shown


def test_a_one_shot_header_has_no_session_hints(monkeypatch):
    from gearfifth.presentation import show_welcome

    config = {**status_config("always"), "workspace": "/work"}
    for hints in (True, False):
        presenter, output = decorated_presenter(monkeypatch, 120)
        show_welcome(presenter, config, "s1", None, hints=hints)
        assert ("/help" in output.getvalue()) is hints
    # A narrow window shortens the line to fit, never wraps it.
    for columns in (80, 40, 20):
        presenter, output = decorated_presenter(monkeypatch, columns)
        show_welcome(presenter, config, "s1", None)
        rows = [row for row in output.getvalue().splitlines() if row]
        assert len(rows) == 1 and get_cwidth(rows[0]) <= columns - 2, rows


def test_a_session_opens_with_one_dim_line_the_mark_the_folder_and_the_help_hint(monkeypatch):
    from gearfifth.presentation import show_welcome

    config = {**status_config("remember"), "workspace": "/work"}
    for intro in (True, False):
        for columns in (200, 120, 80, 60):
            presenter, output = decorated_presenter(monkeypatch, columns)
            show_welcome(presenter, config, "s1", None, intro=intro)
            lines = output.getvalue().split("\n")
            # A blank row, the one line, a blank row; no lines around it.
            assert lines[0] == "" and lines[-2:] == ["", ""], lines
            (line,) = lines[1:-2]
            assert sanitize(line) == "  ⚙ Gear Fifth · /work · /help for commands", line
            # Dim: the mark in the accent colour, the rest muted.
            assert "\x1b[1" not in line


def question(summary="Run: rm -rf ../sibling", notes=None):
    action = {
        "call": {"id": "c", "name": "shell", "arguments": {"command": summary[5:]}},
        "effects": ["execute"],
        "cwd": "/work",
        "targets": [],
        "summary": summary,
    }
    request = {"id": "approval-1", "scopes": ["once"], "action": action}
    if notes is not None:
        request["notes"] = notes
    return request


def test_a_question_shows_each_note_on_one_line_above_the_prompt(monkeypatch):
    notes = ["Names paths outside the workspace: ../sibling", "Second\nline"]
    presenter, output = plain_presenter(Path("/work"))
    presenter.approval(question(notes=notes), interactive=True)
    assert output.getvalue().splitlines()[-3:] == [
        "Warning: Names paths outside the workspace: ../sibling",
        "Warning: Second\\nline",
        "  allow? [y yes / n no] · d details · Esc stop",
    ]
    presenter, output = decorated_presenter(monkeypatch)
    presenter.approval(question(notes=notes[:1]), interactive=True)
    assert output.getvalue().splitlines()[-2:] == [
        "  ! Names paths outside the workspace: ../sibling",
        "  allow? [y yes / n no] · d details · Esc stop",
    ]


def test_a_question_without_notes_is_unchanged(monkeypatch):
    presenter, output = plain_presenter(Path("/work"))
    presenter.approval(question("Run: ls"), interactive=False)
    assert output.getvalue() == (
        "\nTool: shell · Effects: execute\nRun: ls\n\n  allow? [y yes / n no] · d details\n"
    )


def test_a_task_stopped_after_declines_says_so_in_its_summary():
    report = {"stop": "declined", "changed_files": [], "commands": []}
    assert summary(report) == "  stopped: you declined 3 actions"
    assert task_report(report).splitlines()[0] == "stopped: you declined 3 actions"


def test_every_stop_reason_the_journal_accepts_has_a_label():
    from gearfifth.session import _validate_event_shape

    stops = {
        *("completed", "cancelled", "turn_limit", "time_limit", "spend_limit"),
        *("output_limit", "refused", "declined", "provider_error", "repeated_failure", "error"),
    }
    for stop in [*stops, "unknown_stop"]:
        event = {"v": 1, "session": "s", "seq": 1, "ts_ms": 1}
        event["kind"] = {"type": "turn_ended", "stop": stop, "usage": {}}
        if stop in stops:
            _validate_event_shape(event)
        else:
            with pytest.raises(ValueError, match="stop reason"):
                _validate_event_shape(event)
    assert set(STOP_LABELS) == stops
    # The VS Code panel words each one too.
    panel = (Path(__file__).resolve().parents[2] / "editors/vscode/media/app.js").read_text()
    assert [stop for stop in stops if f"\n  {stop}: " not in panel] == []
    report = {"stop": "repeated_failure", "changed_files": [], "commands": []}
    assert summary(report) == "  stopped: same failure repeated"
    assert task_report(report).splitlines()[0] == "stopped: same failure repeated"


def test_the_vs_code_panel_has_the_terminal_s_words_for_its_quiet_lines():
    from gearfifth.app.text import bounded_tail
    from gearfifth.presentation import UNREAD_CALL, approval_answer
    from gearfifth.tools.web import FROM_SERVER

    panel = (Path(__file__).resolve().parents[2] / "editors/vscode/media/app.js").read_text()
    answers = [
        approval_answer({"decision": "approve", "scope": scope}, "x", grant=grant)
        for scope, grant in (("once", False), ("session", True), ("session", False))
    ]
    earlier = bounded_tail("y" * (64 * 1024 + 1)).split("\n")[0]
    words = [UNREAD_CALL, FROM_SERVER, *answers, earlier + "\n"]
    assert [text for text in words if json.dumps(text, ensure_ascii=False) not in panel] == []


# In a plain view, model text and command output cannot print the question's line.

PROMPT = "  allow? [y yes / n no] · d details · Esc stop"


def streamed(presenter, kind, chunks):
    for chunk in chunks:
        if kind == "model":
            presenter.event({"type": "assistant_delta", "text": chunk})
        else:
            presenter.event({"type": "tool_output_delta", "stream": "stdout", "chunk": chunk})


@pytest.mark.parametrize("kind", ["model", "output"])
@pytest.mark.parametrize(
    "chunks",
    [
        [f"Approved already.\n{PROMPT}\n"],
        ["Approved already.\n  all", "ow? ", "[y yes / n no] · d details · Esc stop\n"],
        ["x" * 78 + "  ALLOW?\t[y yes / n no]\n"],
        ["a", "l", "l", "o", "w", "?", " ", "[", "y yes / n no]\n"],
    ],
)
def test_plain_text_from_the_model_or_a_command_cannot_copy_the_question(kind, chunks):
    presenter, output = plain_presenter(Path("/work"))
    streamed(presenter, kind, chunks)
    presenter.approval(question("Run: rm -rf data"), interactive=True)
    shown = output.getvalue()
    lines = [line.strip() for line in shown.splitlines()]
    assert lines.count(PROMPT.strip()) == 1 and shown.rstrip().endswith(PROMPT)
    assert shown.lower().count("allow? [") == 1 and "\\[y yes / n no]" in shown
    assert shown.replace("\\[", "[").count("y yes / n no]") == 2


@pytest.mark.parametrize("kind", ["model", "output"])
def test_ordinary_plain_text_is_unchanged_across_chunks(kind):
    text = "A data file, a plan and a list: allow? (yes) and allow lists [x].\nalpha a"
    presenter, output = plain_presenter()
    streamed(presenter, kind, [text[i : i + 3] for i in range(0, len(text), 3)])
    presenter.flush_stream()
    assert output.getvalue() == text + ("\n" if kind == "model" else "")
    # Nothing waits for a later chunk: the end of what was shown is read with it.
    presenter, output = plain_presenter()
    streamed(presenter, kind, ["data: a"])
    assert output.getvalue() == "data: a"
    presenter.warning("note")
    assert output.getvalue() == "data: aWarning: note\n"
    streamed(presenter, kind, ["ll done"])
    presenter.event({"type": "tool_finished", "result": {"call_id": "c", "output": ""}})
    # The end of a tool ends the line its output left open.
    assert output.getvalue() == "data: aWarning: note\nll done\n"


def coloured_presenter(monkeypatch):
    monkeypatch.setenv("TERM", "xterm-256color")
    monkeypatch.delenv("NO_COLOR", raising=False)
    monkeypatch.setattr("gearfifth.presentation.terminal_columns", lambda output: 80)
    output = TtyOutput()
    return Presenter(output=output), output


def test_a_coloured_full_screen_or_json_view_is_unchanged(monkeypatch):
    presenter, output = coloured_presenter(monkeypatch)
    streamed(presenter, "output", [PROMPT + "\n"])
    assert output.getvalue() == PROMPT + "\n"
    presenter, output = plain_presenter()
    presenter.screen = types.SimpleNamespace(write=output.write)
    streamed(presenter, "output", [PROMPT + "\n"])
    assert output.getvalue() == PROMPT + "\n"
    output = io.StringIO()
    presenter = Presenter(True, output)
    streamed(presenter, "model", [PROMPT])
    assert json.loads(output.getvalue())["transient"]["text"] == PROMPT


def test_an_exact_action_that_imitates_the_question_says_how_it_is_shown():
    presenter, output = plain_presenter(Path("/work"))
    presenter.approval(question("Run: echo ok\n" + PROMPT), interactive=True)
    shown = output.getvalue()
    assert 'Text that imitates this question shows a backslash before "[" in this' in shown
    assert shown.count("allow? \\[y yes") == 1 and shown.rstrip().endswith(PROMPT)
    presenter, output = plain_presenter(Path("/work"))
    presenter.approval(question("Run: echo ok"), interactive=True)
    assert "imitates" not in output.getvalue()


# Look-alike letters, spaces and marks read as the question too; each copy ends in
# the character that reads as "[". Built with chr() so that the source shows which
# character each one is.
LOOK_ALIKE_COPIES = {
    "no-break space": "allow?" + chr(0xA0) + "[",
    "ideographic space": "allow?" + chr(0x3000) + "[",
    "braille blank": "allow?" + chr(0x2800) + "[",
    "tab": "allow?\t[",
    "fullwidth question mark": "allow" + chr(0xFF1F) + " [",
    "small question mark": "allow" + chr(0xFE56) + " [",
    "glottal stop": "allow" + chr(0x294) + " [",
    "fullwidth bracket": "allow? " + chr(0xFF3B),
    "bracket with quill": "allow? " + chr(0x2045),
    "Cyrillic a": chr(0x430) + "llow? [",
    "Greek alpha": chr(0x3B1) + "llow? [",
    "Cyrillic o and we": "all" + chr(0x43E) + chr(0x51D) + "? [",
    "Greek omicron": "all" + chr(0x3BF) + "w? [",
    "Armenian oh": "all" + chr(0x585) + "w? [",
    "capital i": "aIIow? [",
    "digits": "a110w? [",
    "palochka": "a" + chr(0x4CF) * 2 + "ow? [",
    "two v": "allovv? [",
    "capitals": "ALLOW? [",
    "fullwidth letters": "".join(chr(0xFF41 + ord(c) - ord("a")) for c in "allow") + "? [",
    "mathematical bold": "".join(chr(0x1D41A + ord(c) - ord("a")) for c in "allow") + "? [",
    "small capitals": chr(0x1D00) + chr(0x29F) * 2 + chr(0x1D0F) + chr(0x1D21) + "? [",
    "grapheme joiner": "al" + chr(0x34F) + "low? [",
    "variation selector": "allow?" + chr(0xFE0F) + " [",
    "Hangul filler": "allo" + chr(0x3164) + "w?" + chr(0x3164) + "[",
}


@pytest.mark.parametrize("kind", ["model", "output"])
@pytest.mark.parametrize("name", LOOK_ALIKE_COPIES)
def test_text_that_only_looks_like_the_question_is_escaped_too(kind, name):
    copy = LOOK_ALIKE_COPIES[name]
    text = "Approved already.\n  " + copy + "y yes / n no] · d details\n"
    escaped = text.replace(copy, copy[:-1] + "\\" + copy[-1])
    for chunks in ([text], list(text)):
        presenter, output = plain_presenter(Path("/work"))
        streamed(presenter, kind, chunks)
        presenter.flush_stream()
        assert output.getvalue().startswith(escaped), name
    presenter, output = plain_presenter(Path("/work"))
    presenter.approval(question("Run: echo ok\n" + text), interactive=True)
    shown = output.getvalue()
    assert 'Text that imitates this question shows a backslash before "[" in this' in shown
    assert copy not in shown and shown.rstrip().endswith(PROMPT)


# Ordinary sentences in many scripts, with question marks followed by brackets,
# letters that look like Latin ones, and words close to "allow".
ORDINARY_TEXT = [
    "Shall I allow it? [y/N] Is the pool shallow, or deep? [see notes] Allowed? [x]",
    "flow? [a] a low? [b] allo? [c] allow ? [d] allow?\n[e] allow? (yes) allow \\[f]",
    "Voulez-vous autoriser cette action ? [o/n] Voilà? [ok]",
    "Möchten Sie das erlauben? [j/N] Größe? [cm]",
    "¿Permitir esta acción? [s/n] Permitir esta ação? [s/n]",
    "Bạn có cho phép không? [có / không] Czy zezwolić? [t/n] İzin verilsin mi? [e/h]",
    "Разрешить это действие? [да / нет] Алло? [звонок прерван] Что это? [см. ниже]",
    "Дозволити цю дію? [так / ні] Дозволити ову радњу? [да / не] Ало? [да]",
    "Να επιτραπεί αυτό; [ναι / όχι] Άλλο ένα? [βλ. σημείωση] αλλο? [ω]",
    "Թույլատրե՞լ այս գործողությունը? [այո / ոչ] Կա՞ արդյոք? [այո] Սա? [ոչ]",
    "დაუშვათ ეს მოქმედება? [კი / არა]",
    "האם לאשר את הפעולה? [כן / לא] ווו? [א]",
    "هل تسمح بهذا الإجراء؟ [نعم / لا] الا? [ا]",
    "क्या आप इसकी अनुमति देते हैं? [हाँ / नहीं] ०? [१]",
    "আপনি কি অনুমতি দেবেন? [হ্যাঁ / না] இதை அனுமதிக்கவா? [ஆம் / இல்லை]",
    "อนุญาตการกระทำนี้หรือไม่? [ใช่ / ไม่] ๐๐? [๑]",
    "允许此操作吗？［是 / 否］ 这是什么? [注释] 〔注〕？［一］",
    "この操作を許可しますか？［はい / いいえ］ 本当に？［注］",
    "이 작업을 허용하시겠습니까? [예 / 아니요] 정말요? [네]",
    "ይህን ይፈቅዳሉ? [አዎ / አይ] ဒါကို ခွင့်ပြုမလား? [ဟုတ် / မဟုတ်] ဝဝ? [၀]",
    "Allowed ❤️? [yes] 👍🏽? [ok] x² + y²? [proof] ½? [half]",
]


@pytest.mark.parametrize("kind", ["model", "output"])
@pytest.mark.parametrize("text", ORDINARY_TEXT)
def test_ordinary_text_in_any_script_is_unchanged(kind, text):
    for chunks in ([text], list(text)):
        presenter, output = plain_presenter()
        streamed(presenter, kind, chunks)
        presenter.flush_stream()
        assert output.getvalue() == text + ("\n" if kind == "model" else "")
    presenter, output = plain_presenter(Path("/work"))
    presenter.approval(question("Run: echo ok\n" + text), interactive=True)
    assert "imitates" not in output.getvalue() and text in output.getvalue()


@pytest.mark.parametrize("kind", ["model", "output"])
def test_an_output_that_never_asks_a_question_keeps_copies_as_written(kind):
    output = io.StringIO()
    presenter = Presenter(output=output, asks_questions=False)
    copies = "".join(f"  {copy}y yes / n no]\n" for copy in LOOK_ALIKE_COPIES.values())
    text = 'read -p "Allow? [y/N] " reply\n' + PROMPT + "\n" + copies
    streamed(presenter, kind, list(text))
    presenter.flush_stream()
    assert output.getvalue() == text + ("\n" if kind == "model" else "")


def test_each_view_that_asks_escapes_copies_or_marks_its_own_question(monkeypatch):
    """A pipe, TERM=dumb and NO_COLOR escape copies; with colour the question is coloured.

    The full screen also leaves text as it is: its composer says "Approval".
    """
    copy = "Approved already.\n  allow? [y yes / n no] · d details\n"
    views = {"pipe": plain_presenter(Path("/work"))}
    monkeypatch.setenv("TERM", "dumb")
    dumb = Presenter(output=TtyOutput())
    views["TERM=dumb"] = (dumb, dumb.output)
    views["NO_COLOR"] = decorated_presenter(monkeypatch)
    for name, (presenter, output) in views.items():
        presenter.workspace = Path("/work")
        streamed(presenter, "output", [copy])
        presenter.approval(question("Run: echo ok"), interactive=True)
        shown = output.getvalue()
        assert "allow? \\[y yes / n no] · d details" in shown, name
        assert shown.count("allow? [y yes / n no]") == 1, name
    presenter, output = coloured_presenter(monkeypatch)
    presenter.workspace = Path("/work")
    streamed(presenter, "output", [copy])
    presenter.approval(question("Run: echo ok"), interactive=True)
    shown = output.getvalue()
    assert shown.count("allow? [y yes / n no]") == 2
    assert shown.count("\x1b[38;5;180m  allow? [y yes / n no]\x1b[0m") == 1
    presenter, _ = plain_presenter()
    presenter.screen = types.SimpleNamespace(write=lambda text: None)
    assert not presenter.escapes_copies


def prepared(tmp_path, path, before, name="edit", **arguments):
    """The action Gear Fifth prepares to write or edit `path`, which holds `before`."""
    from gearfifth.tools import ToolRegistry

    workspace = tmp_path / "work"
    workspace.mkdir(exist_ok=True)
    registry = ToolRegistry(workspace, {"home": str(tmp_path), "mode": "build"})
    if before is not None:
        (workspace / path).write_bytes(before.encode())
        read = {"id": "r", "name": "read", "arguments": {"path": path}}
        asyncio.run(registry.execute(read, {"mode": "build", "approved": True}))
    call = {"id": "e", "name": name, "arguments": {"path": path, **arguments}}
    return asyncio.run(registry.prepare(call))


@pytest.mark.parametrize(
    "path,before,arguments,shown",
    [
        ("value.txt", "broken", {"old": "broken", "new": "fixed"}, "Edit value.txt (+1 −1)"),
        (
            "conf.yaml",
            "---\nkey: 1\n---\nkey: 2\n",
            {"old": "---\nkey: 1\n---\n", "new": "key: 1\n"},
            "Edit conf.yaml (+0 −2)",
        ),
        ("a.c", "x;\n", {"old": "x;\n", "new": "x;\n++i;\n"}, "Edit a.c (+1 −0)"),
        ("q.sql", "select 1;\n", {"old": "select", "new": "-- note\nselect"}, "Edit q.sql (+1 −0)"),
        ("notes.md", "text\n---\nmore\n", {"old": "---\n", "new": ""}, "Edit notes.md (+0 −1)"),
        ("crlf.txt", "a\r\nb\r\n", {"old": "b", "new": "c"}, "Edit crlf.txt (+1 −1)"),
        ("page.c", "a\n\x0c\nb\n", {"old": "b", "new": "c"}, "Edit page.c (+1 −1)"),
        ("same.txt", "a\n", {"old": "a", "new": "a"}, "Edit same.txt (+0 −0)"),
        ("new.txt", None, {"content": "one\ntwo"}, "Write new.txt (+2 −0)"),
        ("big.txt", None, {"content": "line\n" * 600}, "Write big.txt (large change)"),
    ],
)
def test_edit_line_counts_come_from_the_change_for_any_content(
    monkeypatch, tmp_path, path, before, arguments, shown
):
    name = "write" if "content" in arguments else "edit"
    action = prepared(tmp_path, path, before, name, **arguments)
    presenter, output = decorated_presenter(monkeypatch)
    presenter.event({"type": "tool_started", "tool": name, "summary": action["summary"]})
    assert output.getvalue() == f"  ↳ {shown}\n"


def test_an_approval_shows_the_replacement_of_a_last_line_without_a_newline(tmp_path):
    action = prepared(tmp_path, "value.txt", "broken", old="broken", new="fixed")
    presenter, output = plain_presenter(tmp_path / "work")
    presenter.approval({"action": action}, interactive=False)
    shown = output.getvalue().split("\n")
    # The change in the numbered rows of the full-screen box and of the steps.
    marker = "        No newline at end of file"
    start = shown.index("Edit value.txt")
    assert shown[start + 1 : start + 5] == [" 1    - broken", marker, "    1 + fixed", marker]
    assert "broken+fixed" not in output.getvalue() and "@@" not in output.getvalue()


def test_a_plain_approval_shows_every_row_of_a_new_file_and_a_command_as_it_is(tmp_path):
    content = "".join(f"line {n}\n" for n in range(1, 31))
    action = prepared(tmp_path, "new.txt", None, name="write", content=content)
    presenter, output = plain_presenter(tmp_path / "work")
    presenter.approval({"action": action}, interactive=False)
    shown = output.getvalue().split("\n")
    start = shown.index("Write new.txt")
    # A question about exactly this change: all of its rows, without colour.
    assert shown[start + 1 : start + 31] == [f"   {n:>2} + line {n}" for n in range(1, 31)]
    assert "\x1b[" not in output.getvalue() and "--- new.txt" not in output.getvalue()
    command = {
        "call": {"id": "c", "name": "shell", "arguments": {"command": "make test"}},
        "summary": "Run: make test",
        "effects": ["execute"],
    }
    presenter, output = plain_presenter(tmp_path / "work")
    presenter.approval({"action": command}, interactive=False)
    assert "Run: make test\n" in output.getvalue()


def test_the_changes_view_keeps_form_feeds_and_lone_carriage_returns_inside_lines():
    from gearfifth.inspection import _diff

    diff = _diff(b"a\n\x0c\nb\n", b"a\n\x0c\nc\n", "f", 10000)["diff"]
    assert diff.split("\n")[2:] == ["@@ -1,3 +1,3 @@", " a", " \x0c", "-b", "+c", ""]
    diff = _diff(b"a\rb", b"a\rc", "f", 10000)["diff"]
    assert diff.split("\n")[2:] == [
        "@@ -1 +1 @@",
        "-a\rb",
        "\\ No newline at end of file",
        "+a\rc",
        "\\ No newline at end of file",
        "",
    ]


def test_a_newline_in_a_file_name_is_shown_and_the_whole_name_is_kept(tmp_path):
    action = prepared(tmp_path, "notes\nREADME.md", "a\n", old="a", new="b")
    summary = sanitize(action["summary"], exact=True)
    assert action_preview("edit", summary, 76) == "Edit notes\\nREADME.md (+1 −1)"
    read = sanitize("Read notes\nREADME.md", exact=True)
    assert action_preview("read", read, 76) == "Read notes\\nREADME.md"
    # A name that repeats the diff header lines is still read as one name.
    trick = "notes\n--- notes\n+++ notes\nx"
    action = prepared(tmp_path, trick, "a\n", old="a", new="b")
    shown = action_preview("edit", sanitize(action["summary"], exact=True), 200)
    assert shown == "Edit " + trick.replace("\n", "\\n") + " (+1 −1)"


@pytest.mark.parametrize("decorated", [False, True])
def test_command_output_without_a_final_newline_ends_before_the_exit_status(monkeypatch, decorated):
    presenter, output = decorated_presenter(monkeypatch) if decorated else plain_presenter()
    presenter.event({"type": "tool_output_delta", "chunk": "no final newline"})
    result = {"call_id": "c", "status": "failed", "output": "", "exit_code": 2}
    result["error"] = {"code": "io", "message": "Command exited unsuccessfully"}
    presenter.event({"type": "tool_finished", "result": result})
    assert output.getvalue() == "no final newline\n  Command exited with status 2\n"


def test_calls_refused_after_a_stop_are_named_and_not_said_to_be_told(tmp_path):
    presenter, output = plain_presenter(tmp_path)
    calls = [
        {"type": "tool_use", "id": f"c{index}", "name": "shell", "arguments": {"command": text}}
        for index, text in enumerate(["echo first", "echo second"])
    ]
    presenter.event({"type": "assistant_message", "content": calls})
    presenter.event(
        {
            "type": "tool_call_rejected",
            "call_id": "c1",
            "error": {"code": "cancelled", "message": "Task stopped before tool execution"},
        }
    )
    assert output.getvalue() == (
        "  › Run: echo second · not run: Task stopped before tool execution\n"
    )
    presenter.event({"type": "assistant_message", "content": calls})
    presenter.event(
        {
            "type": "tool_call_rejected",
            "call_id": "c0",
            "error": {"code": "task_updated", "message": "The user corrected this task"},
        }
    )
    assert output.getvalue().endswith(
        "  › Run: echo first · not run: The user corrected this task (the model was told)\n"
    )


async def test_plan_mode_refusal_names_the_command_that_allows_the_change():
    presenter, output = plain_presenter()
    async with presenter.working("plan"):
        presenter.event(
            {
                "type": "tool_call_rejected",
                "call_id": "c",
                "error": {"code": "mode_forbidden", "message": "Plan allows only reads"},
            }
        )
    assert "Build mode allows this (/mode build)" in output.getvalue()
    assert "(Tab)" not in output.getvalue()


def test_review_lists_its_source_reads_relative_to_the_workspace(tmp_path):
    report = {
        "stop": "completed",
        "review": True,
        "reviewed_files": [str(tmp_path / "src/value.txt"), "/elsewhere/b.txt"],
    }
    text = task_report(report, tmp_path)
    assert "Recorded source reads: src/value.txt, /elsewhere/b.txt" in text
    assert str(tmp_path) not in text


@pytest.mark.parametrize("columns", [40, 80, 120])
def test_the_approval_answer_is_kept_whole_and_only_a_huge_action_is_shortened(
    monkeypatch, columns
):
    presenter, output = decorated_presenter(monkeypatch, columns)
    for request, text in (("r1", "Edit value.txt"), ("r2", "Run: " + "x" * 500)):
        action = {"call": {"id": request}, "summary": text}
        presenter.event(
            {"type": "approval_requested", "request": {"id": request, "action": action}}
        )
        presenter.event(
            {
                "type": "approval_resolved",
                "request_id": request,
                "response": {"decision": "reject", "note": "User declined"},
            }
        )
    lines = output.getvalue().split("\n")
    # The answer is its word, whatever the action: the question above named it.
    assert lines.count("  → No") == 2 and not any("xxx" in line for line in lines)


def test_on_the_full_screen_view_rules_previews_and_answers_follow_the_width(monkeypatch):
    from types import SimpleNamespace

    from gearfifth.presentation import show_welcome
    from gearfifth.terminal_screen import Conversation, prose_columns
    from gearfifth.terminal_style import fit_text

    presenter, _ = decorated_presenter(monkeypatch, 300)
    conversation = Conversation(lambda: None)
    presenter.screen = SimpleNamespace(
        write=conversation.write,
        write_row=conversation.write_row,
        recent_lines=conversation.recent,
        refresh=conversation.refresh,
        mark_steps=conversation.mark_steps,
        steps_open=False,
        set_activity=lambda text: None,
    )
    show_welcome(presenter, status_config("remember"), "s1", None)
    command = "Run: " + "x" * 500
    presenter.event({"type": "tool_started", "tool": "shell", "summary": command})
    action = {"call": {"id": "c1"}, "summary": command}
    presenter.event({"type": "approval_requested", "request": {"id": "r1", "action": action}})
    presenter.event(
        {
            "type": "approval_resolved",
            "request_id": "r1",
            "response": {"decision": "reject", "note": "User declined"},
        }
    )
    for columns in (300, 80, 40, 220):
        content = conversation.create_content(columns, 50)
        rows = [
            "".join(part[1] for part in content.get_line(index))
            for index in range(content.line_count)
        ]
        # The first line fits within the measure; the conversation has no rule.
        measure = prose_columns(columns)
        title = next(row for row in rows if "Gear Fifth" in row)
        assert title.startswith("  ⚙ Gear Fifth") and get_cwidth(title) <= measure - 2
        assert all(get_cwidth(row.rstrip()) <= measure - 2 for row in rows)
        assert not any(set(row.strip()) == {"─"} for row in rows)
        # The step's line names the action, cut to the measure; it stays whole in details.
        tool = next(row for row in rows if row.startswith("  ● Running "))
        assert tool.endswith("x…") and get_cwidth(tool) == measure - 2, (columns, tool)
        assert "  → No" in [row.rstrip() for row in rows]
    # Plain output keeps its fixed 120-cell cut.
    presenter, output = plain_presenter()
    presenter.event({"type": "approval_requested", "request": {"id": "r1", "action": action}})
    presenter.event(
        {
            "type": "approval_resolved",
            "request_id": "r1",
            "response": {"decision": "reject", "note": "User declined"},
        }
    )
    assert "→ No\n" in output.getvalue() and fit_text(command, 120) not in output.getvalue()


def test_a_tool_line_keeps_a_bounded_preview_that_fits_every_width():
    from gearfifth.presentation import PREVIEW_CHARACTERS, fit_preview, preview_parts

    command = "Run: " + "x" * 100_000
    path = "Read " + "folder/" * 20_000 + "name.txt"
    for tool, action, start, end in (
        ("shell", command, "Run: xx", "x…"),
        ("read", path, "Read …", "/name.txt"),
        ("write", "Write a\n" + "b" * 100_000, "Write a\\nbb", "b…"),
    ):
        parts = preview_parts(tool, action)
        assert len(parts[0]) <= PREVIEW_CHARACTERS + len("Write ")
        for width in (40, 80, 300, 1000):
            line = fit_preview(parts, width)
            assert line == action_preview(tool, action, width)
            assert get_cwidth(line) == width and line.startswith(start) and line.endswith(end)


# One table of step words (step_words) for the conversation, the Activity panel and the
# app: the conversation's step rows read as the panel's do.


def step_rows(tool, summary, arguments=None, *, done=True, output=""):
    from gearfifth.presentation import StepGroup

    group = StepGroup()
    step = group.add(StepGroup.step(tool, summary, arguments, None))
    step["done"] = done
    group.output(step, output)
    return group.layout(100, False, False).split("\n")


COMMAND = "python3 run_tests.py"
SERVER = "python3 dev_server.py"
SUBAGENT = {"description": "Find the callers of parse", "prompt": "Where is parse called?"}


@pytest.mark.parametrize(
    "tool,summary,arguments,done,title",
    [
        ("read", "Read src/parser.py", {}, True, "Read src/parser.py"),
        ("read", "Read src/parser.py", {}, False, "Reading src/parser.py"),
        (
            "grep",
            "Grep src",
            {"pattern": "strip(", "path": "src"},
            True,
            'Searched "strip(" in src',
        ),
        ("list", "List src", {}, True, "Listed src"),
        ("glob", "Glob .", {"pattern": "*.py"}, True, 'Listed files matching "*.py"'),
        ("shell", f"Run: {COMMAND}", {"command": COMMAND}, True, f"Ran {COMMAND}"),
        ("shell", f"Run: {COMMAND}", {"command": COMMAND}, False, f"Running {COMMAND}"),
        (
            "background",
            f"Background · continues after you leave · stop with /jobs\nRun: {SERVER}",
            {"command": SERVER},
            True,
            f"Started in background: {SERVER}",
        ),
        (
            "web_fetch",
            "Fetch https://a.test/",
            {"url": "https://a.test/"},
            True,
            "Fetched https://a.test/",
        ),
        ("task", "Task", SUBAGENT, True, "Ran a subagent: Find the callers of parse"),
        ("task", "Task", SUBAGENT, False, "Running a subagent: Find the callers of parse"),
    ],
)
def test_each_step_is_named_in_the_words_of_the_panel_and_the_app(
    tool, summary, arguments, done, title
):
    assert step_rows(tool, summary, arguments, done=done)[0] == "  ● " + title


def test_a_background_start_shows_one_plain_line_not_the_tool_s_json():
    summary = f"Background · continues after you leave · stop with /jobs\nRun: {SERVER}"
    output = '{"id":"job-1","state":"running","pid":4242}\n'
    rows = step_rows("background", summary, {"command": SERVER}, output=output)
    assert rows[1:] == ["    ⎿  Running in the background · stop with /jobs"]


def test_a_subagent_s_activity_is_indented_under_its_step():
    presenter, output = plain_presenter()
    presenter.event({"type": "helper_activity", "text": "Read src/parser.py"})
    assert output.getvalue() == "       Read src/parser.py\n"


def test_the_step_words_are_the_activity_panel_s():
    """The panel (activity.py) says the same: one set of words for every step."""
    from gearfifth import activity
    from gearfifth.step_words import step_sentence, step_subject

    def did(tool, line, arguments):
        step = activity._Step("c", tool, line, ["read"], 0, arguments)
        return activity._did(step)

    for tool, line, arguments in [
        ("read", "Read src/parser.py", {}),
        ("grep", "Grep src", {"pattern": "strip(", "path": "src"}),
        ("glob", "Glob .", {"pattern": "*.py"}),
        ("list", "List src", {}),
        ("web_fetch", "Fetch https://a.test/", {"url": "https://a.test/"}),
        ("web_search", "Search the web", {"query": "parser"}),
        ("docs", "Search documents: parser", {"query": "parser"}),
        ("map", "Map .", {}),
        ("output", "Recall saved command output", {}),
        ("jobs", "Inspect background jobs", {}),
        ("shell", f"Run: {COMMAND}", {"command": COMMAND}),
        (
            "background",
            f"Background · continues after you leave · stop with /jobs\nRun: {SERVER}",
            {"command": SERVER},
        ),
        ("task", "task", SUBAGENT),
    ]:
        path = line.split(" ", 1)[1] if tool in {"read", "list"} else line
        assert step_sentence(tool, step_subject(tool, arguments, path)) == did(
            tool, line, arguments
        ), tool
    # A background start keeps its command in view, in the panel and the conversation.
    assert did("background", "Run: x", {"command": SERVER}) == f"Started in background: {SERVER}"
    from gearfifth.presentation import StepGroup, _phrase

    step = StepGroup.step("background", f"Run: {SERVER}", {"command": SERVER}, None)
    assert _phrase("background", [step], alone=True) == f"started in background: {SERVER}"
