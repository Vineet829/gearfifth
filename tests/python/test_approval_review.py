"""Exact approval details stay bounded, inspectable and separate from decisions."""

import asyncio
import copy
import io
import json
import os
import termios
import time

import pytest
from test_terminal_interactive import PtyClient
from test_terminal_screen import APPROVAL_DRIVER, displayed
from test_terminal_stop import normalized, owns_input
from test_terminal_stop import terminal as terminal

from gearfifth.approval_review import ApprovalReview
from gearfifth.presentation import Presenter
from gearfifth.terminal import ANSWER_AFTER_SECONDS, InputReader, Terminal


def request():
    return {
        "id": "approval-exact",
        "action": {
            "call": {
                "id": "write-1",
                "name": "write",
                "arguments": {
                    "path": "/workspace/result.txt",
                    "content": "long value " * 300 + "HIDDEN_CHANGE\x1b[31m\u202e\r\ny",
                },
            },
            "cwd": "/workspace",
            "effects": ["write"],
            "targets": [{"path": "/workspace/result.txt", "access": "create"}],
            "summary": "Write result.txt\n[preview shortened; full change is in action arguments]",
            "bindings": {"profiles": {"worker": {"name": "editor", "sha256": "a" * 64}}},
        },
        "scopes": ["once"],
    }


@pytest.mark.parametrize("width,height", [(20, 1), (76, 14), (196, 8)])
def test_all_pages_reconstruct_exact_action_without_mutating_approval(width, height):
    original = request()
    before = copy.deepcopy(original)
    review = ApprovalReview(original["action"], width=width, height=height)
    pages = []
    while not review.page.complete:
        page = review.advance()
        # A page uses the room it is given, also beyond 88 columns.
        assert len(page.rows) <= height
        assert all(len(row) <= width and row.isascii() for row in page.rows)
        assert page.number == len(pages) + 1
        pages.append(page)
    assert len(pages) > 1
    shown = "".join(row for page in pages for row in page.rows)
    assert "HIDDEN_CHANGE" in shown and "\\u202e" in shown and "\\u001b" in shown
    assert json.loads(shown) == original["action"]
    assert original == before
    assert review.advance() == pages[-1]
    review.restart()
    assert review.advance() == pages[0]


def test_a_resize_lays_out_the_pages_not_shown_yet_and_keeps_every_field():
    original = request()
    review = ApprovalReview(original["action"], width=150, height=20)
    first = review.advance()
    assert max(len(row) for row in first.rows) == 150 and len(first.rows) == 20
    # The terminal became narrow and short: the next pages continue where page 1 ended.
    review.resize(36, 5)
    rows = list(first.rows)
    while not review.page.complete:
        page = review.advance()
        assert len(page.rows) <= 5 and all(len(row) <= 36 for row in page.rows)
        rows.extend(page.rows)
    assert json.loads("".join(rows)) == original["action"]
    review.restart()
    assert all(len(row) <= 36 for row in review.advance().rows)


def test_overview_shows_team_file_scope_and_details_keep_execution_and_bindings():
    approval = request()
    action = approval["action"]
    action["call"] = {
        "id": "team",
        "name": "team",
        "arguments": {"tasks": [{"name": "worker", "files": [f"file-{i}.py" for i in range(8)]}]},
    }
    action["targets"] = []
    output = io.StringIO()
    Presenter(output=output).approval(approval, interactive=True)
    shown = output.getvalue()
    assert "Tool: team" in shown and "Directory: /workspace" in shown
    assert "Subagent worker" in shown and "file-3.py" in shown
    assert "additional files in details" in shown and "d details" in shown
    assert "file-7.py" not in shown
    action["exec"] = {"enforcement": {"kind": "os", "network": False}}
    review = ApprovalReview(action)
    rows = []
    while not review.page.complete:
        rows.extend(review.advance().rows)
    rebuilt = json.loads("".join(rows))
    assert rebuilt["exec"] == action["exec"] and rebuilt["bindings"] == action["bindings"]
    assert rebuilt["call"]["arguments"]["tasks"][0]["files"][-1] == "file-7.py"


def test_overview_does_not_allow_controls_or_unbounded_paths_to_hide_review_labels():
    approval = request()
    approval["action"]["cwd"] = "\x1b[2J\u202e\nFake label: " + "x" * 10000
    output = io.StringIO()
    Presenter(output=output).approval(approval, interactive=True)
    shown = output.getvalue()
    assert "\x1b" not in shown and "\u202e" not in shown
    assert "\\nFake label" in shown and "full value in details" in shown
    assert len(shown) < 2000


@pytest.mark.parametrize(
    "choice,decision",
    [(b"y", "approve"), (b"n", "reject"), (b"\x1b", "reject"), (b"\x03", "reject")],
)
async def test_pty_detail_navigation_never_resolves_approval_and_stop_is_preserved(
    terminal, choice, decision
):
    ui, master, slave, original = terminal
    output = io.StringIO()
    ui.output = Presenter(output=output)
    cancel = asyncio.Event()
    approval = request()
    before = copy.deepcopy(approval)
    async with ui.running(cancel):
        task = asyncio.create_task(ui.approve(approval))
        try:
            await owns_input(ui, task)
            for key, page in [(b"d", 1), (b"d", 2), (b"r", 1)]:
                offset = len(output.getvalue())
                os.write(master, key)
                await owns_input(ui, task)
                assert f"Exact action · page {page}" in output.getvalue()[offset:]
                assert not task.done() and not cancel.is_set()
            os.write(master, b"s\x1b[200~yd\x1b\x03\x1b[201~")
            await owns_input(ui, task)
            assert not task.done() and not cancel.is_set(), "Unpermitted scope or paste decided"
            await asyncio.sleep(ANSWER_AFTER_SECONDS)  # an answer comes once it is read
            os.write(master, choice)
            result = await asyncio.wait_for(task, 2)
            assert result["decision"] == decision
            assert cancel.is_set() == (choice in {b"\x1b", b"\x03"})
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
    assert approval == before
    assert normalized(termios.tcgetattr(slave)) == normalized(original)
    assert ui._approval_review is None and ui._approval_request is None


async def test_redirected_input_details_then_session_scope_remain_available(tmp_path):
    read_fd, write_fd = os.pipe()
    output = io.StringIO()
    ui = Terminal(tmp_path, "build", output=Presenter(output=output))
    ui.interactive = False
    ui.reader = InputReader(read_fd)
    approval = request()
    approval["scopes"].append("session")
    try:
        os.write(write_fd, b"d\nd\nr\ns\n")
        result = await asyncio.wait_for(ui.approve(approval), 2)
        assert result == {"decision": "approve", "scope": "session"}
        shown = output.getvalue()
        assert shown.count("Exact action · page 1") == 2
        assert "page 2" in shown and "More details remain" in shown
        assert ui._approval_review is None
    finally:
        os.close(read_fd)
        os.close(write_fd)


@pytest.mark.parametrize("choice,approved", [("y", True), ("\x1b", False)])
def test_screen_review_preserves_draft_and_waits_for_explicit_approval(tmp_path, choice, approved):
    client = PtyClient(tmp_path, driver=APPROVAL_DRIVER)
    try:
        client.until("Tab mode")
        client.send("Write the file\r")
        client.until("PREPARING_APPROVAL")
        client.send("Keep my draft y")
        client.until_condition(lambda: "Keep my draft y" in displayed(client))
        (client.project / "ask").touch()
        client.until_condition(lambda: "Create result.txt?" in displayed(client))
        time.sleep(0.45)  # A key pressed sooner is ignored (terminal_approval.AnswerGuard).
        # d shows the exact action in the box, and d again the action; neither answers.
        for key, shown in [("d", '"call": {'), ("d", "d details"), ("d", "d action")]:
            client.send(key)
            client.until_condition(lambda: shown in displayed(client))
            assert not (client.project / "result.txt").exists()
        if not approved:
            client.resize(28, 6)
            client.until_condition(lambda: "Esc" in client.screen()[-1])
        client.send(choice)
        client.until("APPROVAL_TASK_FINISHED" if approved else "cancelled")
        client.until_condition(lambda: "build › Keep my draft y" in displayed(client))
        assert (client.project / "result.txt").exists() == approved
        client.send("\x03/quit\r")
        client.until("Saved.")
        assert client.wait() == 0
    finally:
        client.close()


LONG_APPROVAL_DRIVER = r"""
import sys
import gearfifth.cli as cli
from gearfifth.providers.scripted import ScriptedProvider, text_reply, tool_reply
cli.create_provider = lambda *a, **kw: ScriptedProvider([
    tool_reply("write", "write", {"path": "result.txt", "content": "long value " * 900}),
    text_reply("APPROVAL_TASK_FINISHED"),
])
sys.argv = ["gearfifth", "--mode", "build", "--model", "fixture"]
cli.main()
"""


def test_screen_details_pages_follow_the_terminal_size_and_keep_the_question_in_view(tmp_path):
    client = PtyClient(tmp_path, driver=LONG_APPROVAL_DRIVER)
    try:
        client.resize(200, 50)
        client.until("Tab mode")
        client.send("Write the file\r")
        client.until_condition(lambda: "Create result.txt?" in displayed(client))
        client.send("d")
        client.until_condition(lambda: '"content": "long value' in displayed(client))
        for size in [(200, 50), (80, 24), (120, 30)]:
            client.resize(*size)
            client.until_condition(
                lambda: (
                    len(client.screen()[0]) == size[0]
                    and "long value long value" in displayed(client)
                    and "Create result.txt?" in displayed(client)
                )
            )
            client.send("\x1b[6~")  # PgDn scrolls the exact action inside the box
            client.until_condition(lambda: "↑ " in displayed(client))
            screen = client.screen()
            top = next(i for i, row in enumerate(screen) if "● Create a file" in row)
            question = next(i for i, row in enumerate(screen) if "Create result.txt?" in row)
            rows = [row.rstrip() for row in screen[top + 1 : question]]
            # The details fill the box at this size; the question stays in view.
            assert all(len(row) <= size[0] - 2 for row in rows)
            assert question - top > min(size[1] // 3, 12)
            assert "Esc stops the task" in screen[-1] and question < size[1] - 2
            assert not (client.project / "result.txt").exists()
        time.sleep(0.45)
        client.send("y")
        client.until("APPROVAL_TASK_FINISHED")
        client.send("/quit\r")
        client.until("Saved.")
        assert client.wait() == 0
    finally:
        client.close()
