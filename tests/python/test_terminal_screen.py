"""Real terminal cells verify a stable composer and independent chat scrolling."""

import json
import re

import pytest
from prompt_toolkit.utils import get_cwidth
from test_terminal_interactive import DRIVER, PtyClient, message_box, message_line, status_line

from gearfifth.execution.jobs import JobStore
from gearfifth.terminal_screen import Conversation

LONG_DRIVER = DRIVER.replace(
    'yield {"type": "text_delta", "text": "STREAM_READY\\n"}',
    'yield {"type": "text_delta", "text": "".join(f"History {i:03d}\\n" for i in range(120)) + "STREAM_READY\\n"}\n'
    '            while not Path("continue").exists() and not cancel.is_set():\n'
    "                await asyncio.sleep(0.01)\n"
    "            if not cancel.is_set():\n"
    '                yield {"type": "text_delta", "text": "LATEST_AFTER_SCROLL\\n"}\n'
    '                Path("continued").touch()',
)

APPROVAL_DRIVER = r"""
import asyncio
import sys
from pathlib import Path
import gearfifth.cli as cli
from gearfifth.providers.scripted import ScriptedProvider, text_reply, tool_reply
class Provider(ScriptedProvider):
    async def stream(self, request, cancel=None):
        if not self.requests():
            yield {"type": "text_delta", "text": "PREPARING_APPROVAL\n"}
            while not Path("ask").exists():
                await asyncio.sleep(0.01)
        async for event in super().stream(request, cancel=cancel):
            yield event
cli.create_provider = lambda *a, **kw: Provider([
    tool_reply("write", "write", {"path": "result.txt", "content": "approved only"}),
    text_reply("APPROVAL_TASK_FINISHED"),
])
sys.argv = ["gearfifth", "--mode", "build", "--model", "fixture"]
cli.main()
"""


def displayed(client):
    return "\n".join(client.screen())


def box_open(client, *texts):
    """Wait until the approval box shows every text, then as long as a person takes
    to read it: a key pressed sooner is ignored (terminal_approval.AnswerGuard)."""
    import time

    client.until_condition(lambda: all(text in displayed(client) for text in texts))
    time.sleep(0.45)


def decline(client):
    """n opens the box's last answer; an empty Enter then just declines."""
    client.send("n")
    client.until_condition(lambda: "Say what to do instead" in displayed(client))
    client.send("\r")


def test_command_menu_drops_down_from_the_message_line_and_escape_keeps_the_draft(tmp_path):
    client = PtyClient(tmp_path)
    try:
        client.until("Tab mode")
        client.send("/s\t")
        client.until_condition(
            lambda: "Model, permissions, sandbox, limits and what is set up" in displayed(client)
        )
        assert "Ask twice before what cannot be undone; again: once" in displayed(client)
        rows = client.screen()
        box = message_box(rows)
        # Directly under the message box, in the status line's place, with its own keys.
        assert "plan › /status" in rows[box.message] and box.bottom == box.message + 1
        assert rows[box.bottom + 1].startswith(
            "  ❯ /status    Model, permissions, sandbox, limits and what is set up"
        )
        assert rows[box.bottom + 2].startswith(
            "    /sandbox   Run without asking, inside the OS sandbox"
        )
        assert rows[box.bottom + 3].startswith(
            "    /strict    Ask twice before what cannot be undone; again: once"
        )
        assert rows[-1].startswith("  ↑↓ move · Tab complete · Enter run · Esc close")
        assert "Tab mode" not in displayed(client)
        client.send("\x1c")  # Open Timelines while the command menu has a selection.
        client.until_condition(lambda: "back to chat" in status_row(client))
        assert "Tab complete" not in displayed(client)
        client.send("\x07")
        client.until_condition(lambda: "Tab complete" in status_row(client))
        assert "❯ /status" in displayed(client) and "plan › /status" in message_line(
            client.screen()
        )
        assert not (client.project / "requests.jsonl").exists()
        client.send("\x1b")
        client.until_condition(
            lambda: (
                "Model, permissions, sandbox, limits and what is set up" not in displayed(client)
            )
        )
        # The status line is back; its keys stay hidden while the box holds a draft.
        assert "plan › /s" in message_line(client.screen())
        assert status_line(client.screen()).startswith("  ask · ")
        assert "Tab mode" not in status_line(client.screen())
        client.send("\x03/quit\r")
        client.until("Saved.")
        assert client.wait() == 0
    finally:
        client.close()


@pytest.mark.parametrize("plain", ["", "no_color"])
def test_composer_stays_at_bottom_on_resize_stream_scroll_and_stop(tmp_path, plain):
    client = PtyClient(tmp_path, plain, driver=LONG_DRIVER)
    try:
        client.until("Tab mode")
        client.send("a note")
        for columns, rows in [(100, 36), (40, 16), (140, 42), (28, 10), (28, 6), (100, 36)]:
            client.resize(columns, rows)
            client.until_condition(
                lambda: (
                    len(client.screen()) == rows
                    and status_line(client.screen()).startswith("  ask")
                    and "a note" in displayed(client)
                )
            )
            screen = client.screen()
            assert "plan › a note" in message_line(screen)
            # One status line under the box; with a draft in it, no keys.
            assert status_line(screen).startswith("  ask") and "Tab" not in status_line(screen)
            assert not (client.project / "requests.jsonl").exists()
        client.send("\x03slow\r")
        client.until("STREAM_READY")
        client.until_condition(lambda: "Update ›" in displayed(client))
        client.send("Keep this draft")
        client.until_condition(lambda: "Keep this draft" in displayed(client))
        # The message box, from the line above it, and the status line.
        shown = client.screen()
        bottom = shown[message_box(shown).top :]
        client.send("\x1b[5~")  # Page Up leaves the composer focused.
        client.until_condition(lambda: "Reading earlier messages" in displayed(client))
        earlier = client.screen()[:20]
        assert "STREAM_READY" not in displayed(client)
        (client.project / "continue").touch()
        client.until_condition(lambda: (client.project / "continued").exists())
        assert client.screen()[:20] == earlier
        assert client.screen()[-len(bottom) :] == bottom
        client.send("\x1b[1;5F")  # Ctrl-End follows the latest output again.
        client.until_condition(lambda: "LATEST_AFTER_SCROLL" in displayed(client))
        assert "Keep this draft" in displayed(client)
        client.send("\x1b")
        client.until("cancelled")
        client.until_condition(lambda: "plan › Keep this draft" in displayed(client))
        requests = [
            json.loads(line)
            for line in (client.project / "requests.jsonl").read_text().splitlines()
        ]
        assert len(requests) == 1, "Scrolling and draft editing must not call the model"
        assert requests[0]["messages"][-1]["content"] == [{"type": "text", "text": "slow"}]
        client.send("\x03/quit\r")
        client.until("Saved.")
        assert client.wait() == 0
    finally:
        client.close()


def test_wrapped_unicode_paragraph_can_scroll_through_its_middle(tmp_path):
    driver = DRIVER.replace(
        '"STREAM_READY\\n"',
        '" ".join(f"part-{i:04d}界" for i in range(1000)) + "\\nSTREAM_READY\\n"',
    )
    client = PtyClient(tmp_path, driver=driver)
    try:
        client.until("Tab mode")
        client.send("slow\r")
        client.until_condition(lambda: "STREAM_READY" in displayed(client))
        latest = client.screen()[:20]
        client.send("\x1b[5~")
        client.until_condition(lambda: "Reading earlier messages" in displayed(client))
        middle = client.screen()[:20]
        assert middle != latest
        assert "part-0000" not in displayed(client) and "STREAM_READY" not in displayed(client)
        client.send("\x1b[5~")
        client.until_condition(lambda: client.screen()[:20] != middle)
        client.send("\x1b[6~")
        client.until_condition(lambda: client.screen()[:20] == middle)
        client.send("\x1b[1;5F")
        client.until_condition(lambda: "STREAM_READY" in displayed(client))
        client.send("\x1b")
        client.until("cancelled")
        client.send("/quit\r")
        client.until("Saved.")
        assert client.wait() == 0
    finally:
        client.close()


def test_one_row_conversation_keeps_latest_output_and_stop_visible(tmp_path):
    client = PtyClient(tmp_path, driver=LONG_DRIVER)
    try:
        client.until("Tab mode")
        # Five rows: one of conversation, the activity line, the rule, the message line
        # and the status line.
        client.resize(28, 5)
        client.until_condition(lambda: len(client.screen()) == 5)
        client.send("slow\r")
        client.until_condition(lambda: "STREAM_READY" in client.screen()[0])
        # The one-line activity has room for its label. The footer keeps the stop key.
        assert "Esc" not in client.screen()[1] and "Esc stop" in status_line(client.screen())
        assert status_line(client.screen()).startswith("  ask")
        client.send("Keep this draft")
        client.until_condition(lambda: "Keep this draft" in displayed(client))
        assert "STREAM_READY" in client.screen()[0]
        client.send("\x1b")
        client.until_condition(lambda: "cancelled" in client.screen()[0])
        client.until_condition(lambda: "plan › " in message_line(client.screen()))
        assert "Keep this draft" in displayed(client)
        client.send("\x03/quit\r")
        client.until("Saved.")
        assert client.wait() == 0
    finally:
        client.close()


def test_stop_preserves_pending_update_and_newer_draft(tmp_path):
    driver = DRIVER.replace(
        "cli.main()",
        """
from gearfifth.runtime import Runtime
async def delayed_update(self, text):
    Path("update-pending").touch()
    await asyncio.Event().wait()
Runtime.steer = delayed_update
cli.main()
""",
    )
    client = PtyClient(tmp_path, driver=driver)
    try:
        client.until("Tab mode")
        client.send("slow\r")
        client.until("STREAM_READY")
        client.send("Use metric units\r")
        client.until_condition(lambda: (client.project / "update-pending").exists())
        client.send("Keep this too")
        client.until_condition(lambda: "Keep this too" in displayed(client))
        client.send("\x1b")
        client.until("cancelled")
        client.until_condition(lambda: "plan › " in displayed(client))
        assert "Use metric units" in displayed(client) and "Keep this too" in displayed(client)
        assert "delivery is unknown" in displayed(client)
        assert len((client.project / "requests.jsonl").read_text().splitlines()) == 1
        client.send("\x03/quit\r")
        client.until("Saved.")
        assert client.wait() == 0
    finally:
        client.close()


@pytest.mark.parametrize(
    "answer,approved,recorded",
    [("y", True, "→ Yes"), ("n", False, "→ No"), ("\x1b", False, "not run")],
)
def test_persistent_composer_preserves_draft_and_exact_approval_boundary(
    tmp_path, answer, approved, recorded
):
    client = PtyClient(tmp_path, driver=APPROVAL_DRIVER)
    try:
        client.until("Tab mode")
        client.send("Write the file\r")
        client.until("PREPARING_APPROVAL")
        client.send("Keep my draft y")
        client.until_condition(lambda: "Keep my draft y" in displayed(client))
        (client.project / "ask").touch()
        box_open(client, "Create result.txt?")
        assert not (client.project / "result.txt").exists()
        assert "Enter choose" in status_line(client.screen())
        assert "Update ›" not in displayed(client), "The approval composer reads as a task update"
        # A paste never answers, not even one that holds y, Enter or Ctrl-C.
        client.send("\x1b[200~y\r\x03\x1b[201~")
        box_open(client, "Create result.txt?")
        assert not (client.project / "result.txt").exists(), "Paste approved an action"
        if answer == "n":
            decline(client)
        else:
            client.send(answer)
        client.until("cancelled" if answer == "\x1b" else "APPROVAL_TASK_FINISHED")
        client.until_condition(lambda: "build › Keep my draft y" in displayed(client))
        assert (client.project / "result.txt").exists() == approved
        assert recorded in "\n".join(client.screen()), "The answer was not recorded"
        assert "Keep my draft y" in displayed(client)
        client.send("\x03/quit\r")
        client.until("Saved.")
        assert client.wait() == 0
    finally:
        client.close()


def test_empty_enter_applies_tab_mode_or_shows_its_refusal(tmp_path):
    client = PtyClient(tmp_path)
    try:
        client.until("Tab mode")
        # A running background job holds the shared project lease, so TDD must refuse.
        with JobStore(client.home, client.project).mode_lease(False):
            client.send("\t\t")
            client.until_condition(lambda: "tdd ›" in mode_row(client))
            client.send("\r")
            client.until("Stop this project's background jobs")
            client.until_condition(lambda: "plan ›" in mode_row(client))
        client.send("\t\r")
        client.until_condition(lambda: mode_changes(client) == ["build"])
        client.send("/status\r")
        client.until_condition(lambda: "terminal-test · build mode" in displayed(client))
        client.send("/quit\r")
        client.until("Saved.")
        assert client.wait() == 0
        assert mode_changes(client) == ["build"]
        assert not (client.project / "requests.jsonl").exists()
    finally:
        client.close()


def test_entries_typed_in_one_burst_are_all_submitted_in_order(tmp_path):
    client = PtyClient(tmp_path)
    try:
        client.until("Tab mode")
        # The keys arrive together, so later entries reach the composer before the
        # session has taken the first one.
        client.send("\t\r/status\r/mode tdd\r")
        client.until_condition(lambda: "tdd mode" in displayed(client))
        assert "terminal-test · build mode" in displayed(client)
        assert mode_changes(client) == ["build", "tdd"]
        assert not (client.project / "requests.jsonl").exists()
        client.send("/quit\r")
        client.until("Saved.")
        assert client.wait() == 0
    finally:
        client.close()


def mode_row(client):
    """The message line, which starts with the mode; empty until the first screen is
    captured."""
    return message_line(client.screen())


def status_row(client):
    """The one status line under the message box."""
    return status_line(client.screen())


def mode_changes(client):
    events = []
    for log in (client.home / ".gearfifth/sessions").glob("*.jsonl"):
        events += [json.loads(line)["kind"] for line in log.read_text().splitlines()]
    return [event["to"] for event in events if event["type"] == "mode_changed"]


def test_visible_history_is_bounded_without_losing_the_latest_text():
    conversation = Conversation(lambda: None)
    conversation.write("\x1b[31m" + "x" * 300000 + "\x1b[0m")
    conversation.write("\n".join(f"row {i}" for i in range(3000)) + "\nlatest")
    content = conversation.create_content(80, 24)
    text = "\n".join(
        "".join(part[1] for part in content.get_line(i)) for i in range(content.line_count)
    )
    assert text.startswith("  Earlier display text omitted") and text.endswith("row 2999\nlatest")
    assert "row 0\n" not in text
    assert content.line_count <= 2001 and len(text) < 256 * 1024


def test_forced_quit_from_the_screen_turns_off_mouse_reporting_and_the_cursor_shape(tmp_path):
    client = PtyClient(tmp_path)
    try:
        client.until("Tab mode")
        client.send("slow\r")
        client.until("STREAM_READY")
        assert b"\x1b[?1000h" in client.output and b"\x1b[6 q" in client.output
        start = len(client.output)
        client.send("\x03\x03")  # Both presses in one read: the second quits at once.
        assert client.wait() == 130
        tail = bytes(client.output[start:])
        assert b"quit before the stop finished" in tail
        for sequence in (b"?1000l", b"?1003l", b"?1015l", b"?1006l", b"0 q", b"?1049l"):
            assert b"\x1b[" + sequence in tail, sequence
    finally:
        client.close()


def row_text(content, index):
    return "".join(part[1] for part in content.get_line(index))


def test_conversation_wraps_between_words_and_keeps_the_reading_position_on_resize():
    conversation = Conversation(lambda: None)
    conversation.write("".join(f"line {i:03d} " + "word " * 30 + "\n" for i in range(50)))
    content = conversation.create_content(80, 10)
    rows = [row_text(content, index) for index in range(content.line_count)]
    assert all(get_cwidth(row) <= 80 for row in rows)
    assert rows[0].startswith("line 000 word") and rows[1].startswith("  word")
    assert not any(row.endswith(("wor", "wo")) for row in rows), "A word was split"
    conversation.follow = False
    conversation.anchor = (20, 0)
    for width in (80, 40, 100, 30):
        content = conversation.create_content(width, 10)
        assert row_text(content, content.cursor_position.y).startswith("line 020 ")


def test_slash_opens_the_command_menu_as_you_type_and_tab_completes_it(tmp_path):
    client = PtyClient(tmp_path)
    try:
        client.until("Tab mode")
        client.send("/")
        client.until_condition(
            lambda: "Model, permissions, sandbox, limits and what is set up" in displayed(client)
        )
        client.send("sta")
        client.until_condition(
            lambda: (
                "Ask twice before what cannot be undone; again: once" not in displayed(client)
                and "Model, permissions, sandbox, limits and what is set up" in displayed(client)
            )
        )
        client.send("\t")
        client.until_condition(lambda: "› /status" in displayed(client))
        assert "plan ›" in mode_row(client), "Tab switched the mode inside the command menu"
        client.send("\r")
        client.until_condition(lambda: "terminal-test · plan mode" in displayed(client))
        client.send("\t")
        client.until_condition(lambda: "build ›" in mode_row(client))
        # With no matching command there is no menu, so Tab switches the mode.
        client.send("/zz\t")
        client.until_condition(lambda: "tdd ›" in mode_row(client))
        assert "› /zz" in displayed(client)
        client.send("\x03/quit\r")
        client.until("Saved.")
        assert client.wait() == 0
        assert not (client.project / "requests.jsonl").exists()
    finally:
        client.close()


def test_ctrl_c_clears_the_draft_says_how_to_get_it_back_and_up_restores_it(tmp_path):
    client = PtyClient(tmp_path)
    try:
        client.until("Tab mode")
        client.send("half typed draft")
        client.until_condition(lambda: "› half typed draft" in displayed(client))
        client.send("\x03")
        client.until_condition(lambda: "Draft cleared · Up brings it back" in displayed(client))
        assert "› half typed draft" not in displayed(client)
        client.send("\x1b[A")
        client.until_condition(lambda: "› half typed draft" in displayed(client))
        client.send("\x03\x03")
        client.until_condition(lambda: "Ctrl-D or /quit saves and exits" in displayed(client))
        assert client.process.poll() is None
        client.send("/quit\r")
        client.until("Saved.")
        assert client.wait() == 0
        assert not (client.project / "requests.jsonl").exists()
    finally:
        client.close()


# A paragraph of a reply, long enough to wrap on the widest screen.
WORDS = " ".join(f"word{i:03d}" for i in range(80))


def test_the_message_box_frame_and_the_replies_reach_the_right_margin_at_every_width(tmp_path):
    driver = DRIVER.replace('"NEXT_TASK_COMPLETED\\n"', f'"{WORDS}\\nNEXT_TASK_COMPLETED\\n"')
    client = PtyClient(tmp_path, driver=driver)
    try:
        client.until("Tab mode")
        client.send("quick\r")
        client.until_condition(lambda: "NEXT_TASK_COMPLETED" in displayed(client))
        hide_the_panel(client)
        for columns in (140, 260, 60, 100):
            client.resize(columns)

            def fitted():
                rows = client.screen()
                if not rows or len(rows[0]) != columns:
                    return False
                box = message_box(rows)
                if box is None or box.bottom is None:
                    return False
                # The lines span the width inside the two-cell margins, the status line
                # directly under it; the header and every row of the conversation above
                # it, prose too, use the width up to the right margin.
                title = next((row for row in rows if "⚙ Gear Fifth" in row), "")
                prose = [get_cwidth(row.rstrip()) for row in rows if "word0" in row]
                message = rows[box.message].rstrip()
                return (
                    get_cwidth(rows[box.top].rstrip()) == columns - 2
                    and rows[box.bottom].rstrip() == "  " + "─" * (columns - 4)
                    and message.startswith("  plan › ")
                    and box.bottom == box.message + 1 == len(rows) - 2
                    # While the first line shows, it names the folder.
                    and (not title or title.startswith("  ⚙ Gear Fifth · "))
                    and (not title or "project" in title)
                    and all(get_cwidth(row.rstrip()) <= columns - 2 for row in rows[: box.top])
                    and len(prose) > 1
                    and columns - 2 - 8 <= max(prose) <= columns - 2
                    and "terminal-test" in rows[-1]
                    and len(rows[-1].rstrip()) == columns - 2
                )

            client.until_condition(fitted)
        client.send("/quit\r")
        client.until("Saved.")
        assert client.wait() == 0
    finally:
        client.close()


def test_history_search_shows_the_found_entry_without_the_placeholder(tmp_path):
    client = PtyClient(tmp_path)
    try:
        client.until("Tab mode")
        client.send("quick\r")
        client.until("NEXT_TASK_COMPLETED")
        client.until_condition(lambda: "Ask a question" in displayed(client))
        client.send("\x12qui")
        client.until_condition(lambda: "I-search" in displayed(client))
        client.until_condition(lambda: "plan › quick" in mode_row(client))
        row = mode_row(client)
        assert "Ask a question" not in row, "The placeholder ran into the found entry"
        client.send("\x07\x03/quit\r")
        client.until("Saved.")
        assert client.wait() == 0
    finally:
        client.close()


# Commands in Sandbox mode need OS isolation; this driver's computer cannot provide it.
REFUSED_DRIVER = (
    "from gearfifth.execution import Executor\n"
    "from gearfifth.protocol import GearFifthError\n"
    "async def refuse(self):\n"
    "    if self.sandbox is not None:\n"
    "        raise GearFifthError('isolation_unavailable', 'seatbelt self-check failed: denied')\n"
    "Executor.probe = refuse\n" + DRIVER
)


def policy_changes(client):
    events = []
    for log in (client.home / ".gearfifth/sessions").glob("*.jsonl"):
        events += [json.loads(line)["kind"] for line in log.read_text().splitlines()]
    return [event["approval"] for event in events if event["type"] == "policy_changed"]


def test_shift_tab_switches_between_ask_and_auto_and_keeps_the_draft(tmp_path):
    from test_core_approval import isolation_reason

    project = tmp_path / "project"
    project.mkdir()
    reason = isolation_reason(project)
    project.rmdir()
    if reason is not None:
        pytest.skip(f"OS command isolation is unavailable here: {reason}")
    client = PtyClient(tmp_path)
    try:
        client.until_condition(lambda: "⚙ Gear Fifth" in displayed(client))
        # The first line names neither Ask nor Auto; the status line does.
        assert "Ask before" not in displayed(client) and "sandbox" not in displayed(client)
        client.until_condition(lambda: status_row(client).startswith("  ask · "))
        client.send("a note")
        client.until_condition(lambda: "a note" in displayed(client))
        client.send("\x1b[Z")
        client.until_condition(lambda: status_row(client).startswith("  auto · "))
        client.until_condition(
            lambda: "Auto: runs on this computer without asking" in displayed(client)
        )
        shown = displayed(client)
        assert "› a note" in shown, "Switching lost the draft"
        # Auto stays first in the status line at every width, under the message line.
        for columns, rows in [(40, 16), (30, 16), (40, 10), (24, 6)]:
            client.resize(columns, rows)
            client.until_condition(
                lambda: len(client.screen()) == rows and status_row(client).startswith("  auto")
            )
            assert "plan › a note" in mode_row(client)
        client.resize(100, 36)
        client.until_condition(lambda: status_row(client).startswith("  auto · "))
        # Shift-Tab goes back to Ask, never on to Sandbox: Sandbox is chosen by name.
        client.send("\x1b[Z")
        client.until_condition(lambda: status_row(client).startswith("  ask · "))
        assert "sandbox" not in status_row(client)
        client.send("\x03/sandbox\r")
        client.until_condition(lambda: status_row(client).startswith("  sandbox · "))
        client.until_condition(
            lambda: "Sandbox: runs without asking inside the folder's" in displayed(client)
        )
        # From Sandbox, Shift-Tab goes to Ask.
        client.send("\x1b[Z")
        client.until_condition(lambda: status_row(client).startswith("  ask · "))
        client.until_condition(
            lambda: (
                "Ask: asks before every change or command. Commands run on this"
                in displayed(client)
            )
        )
        client.send("\x03/quit\r")
        client.until("Saved.")
        assert client.wait() == 0
        # Auto, Ask, then Sandbox from Ask (Ask's approval inside the sandbox), then Ask.
        assert policy_changes(client) == ["auto", "remember", "remember", "remember"]
        assert not (client.project / "requests.jsonl").exists()
    finally:
        client.close()


def test_a_refused_sandbox_mode_says_why_and_the_footer_stays(tmp_path):
    client = PtyClient(tmp_path, driver=REFUSED_DRIVER)

    def words():
        # Where the sandbox cannot even start, as with bubblewrap older than 0.12,
        # its own reason is shown, and a long one wraps onto the next row.
        return " ".join(displayed(client).split())

    try:
        client.until_condition(lambda: status_row(client).startswith("  ask · "))
        client.send("/sandbox\r")
        client.until_condition(lambda: "Still on Ask." in words())
        assert "Sandbox is not available: " in displayed(client)
        assert status_row(client).startswith("  ask · ")
        # Auto runs on this computer and needs no sandbox; Shift-Tab goes between Ask
        # and Auto and never asks for Sandbox.
        client.send("\x1b[Z")
        client.until_condition(lambda: status_row(client).startswith("  auto · "))
        client.send("\x1b[Z")
        client.until_condition(lambda: status_row(client).startswith("  ask · "))
        assert "Sandbox is not available" not in displayed(client).split("Still on Ask.")[-1]
        client.send("/quit\r")
        client.until("Saved.")
        assert client.wait() == 0
        assert policy_changes(client) == ["auto", "remember"]
    finally:
        client.close()


def test_no_switch_during_a_task_says_so_in_the_footer_and_keeps_the_draft(tmp_path):
    client = PtyClient(tmp_path, driver=REFUSED_DRIVER)
    try:
        client.until("Tab mode")
        client.send("slow\r")
        client.until("STREAM_READY")
        client.send("\x1b[Z")
        client.until_condition(lambda: "Not switched: a task is running" in status_row(client))
        client.send("/auto\r")
        client.until_condition(lambda: "Update › /auto" in displayed(client))
        assert "Not switched: a task is running" in status_row(client)
        client.send("\x1b")
        client.until("cancelled")
        client.until_condition(lambda: "› /auto" in displayed(client))
        client.send("\x03/quit\r")
        client.until("Saved.")
        assert client.wait() == 0
        events = []
        for log in (client.home / ".gearfifth/sessions").glob("*.jsonl"):
            events += [json.loads(line)["kind"]["type"] for line in log.read_text().splitlines()]
        assert "user_steering" not in events and "policy_changed" not in events
    finally:
        client.close()


def test_a_fitted_row_is_laid_out_again_for_each_width_and_keeps_the_reading_position():
    conversation = Conversation(lambda: None)
    conversation.write("intro\n")
    conversation.write_row("─" * 296 + "\n", lambda columns: "─" * (columns - 4))
    # A row that needs two rows when narrow, as the header's workspace does.
    conversation.write_row("left right\n", lambda c: "left" + ("\nright" if c < 30 else " right"))
    conversation.write("partial ")
    conversation.write_row("not fitted\n", lambda columns: "never used")
    conversation.write("".join(f"line {i}\n" for i in range(30)))
    for width in (300, 80, 24, 160):
        content = conversation.create_content(width, 10)
        rows = [row_text(content, index) for index in range(content.line_count)]
        # A fitted line is laid out for the window's width, also on a wide screen.
        assert rows[1] == "─" * (width - 4)
        narrow = width < 30
        assert rows[2:4] == (["left", "right"] if narrow else ["left right", "partial not fitted"])
        assert "never used" not in rows
    # Reading back from a fitted row keeps it on top through a resize.
    conversation.follow = False
    conversation.anchor = (2, 0)
    for width in (24, 300, 80):
        content = conversation.create_content(width, 10)
        assert row_text(content, conversation.window.vertical_scroll).startswith("left")
    assert conversation.characters < 1000


def test_tabs_are_spaces_to_the_next_stop_counted_in_cells_across_writes():
    conversation = Conversation(lambda: None)
    conversation.write("col1\tcol2\tcol3\n")
    conversation.write("\x1b[31mx\x1b[0m")
    conversation.write("\ty\n文\tx\n")
    content = conversation.create_content(80, 10)
    rows = [row_text(content, index) for index in range(content.line_count)]
    # Stops are every 4 cells from the 2-cell margin: 2, 6, 10, ...
    assert rows[:3] == ["col1  col2    col3", "x y", "文    x"]
    conversation.write("  -\tindented\n  +\t\tmore\n")
    content = conversation.create_content(80, 10)
    assert row_text(content, 3) == "  -   indented" and row_text(content, 4) == "  +       more"
    line = "\tTabbed\tline\twith\ttabs and more words to make this line long enough to wrap"
    conversation.write(line + "\n")
    for width in (12, 40, 80):
        content = conversation.create_content(width, 10)
        rows = [row_text(content, index) for index in range(content.line_count)]
        assert all("\t" not in row and get_cwidth(row) <= width for row in rows)
        words = " ".join(rows).split()
        assert "Tabbed" in words and "enough" in words and "wrap" in words


def test_the_reading_position_stays_the_top_row_after_a_resize_or_a_trim():
    conversation = Conversation(lambda: None)
    conversation.write("".join(f"line {i:04d} " + "word " * 15 + "\n" for i in range(1990)))
    conversation.follow = False
    conversation.anchor = (1500, 0)
    for width in (100, 40, 30):
        content = conversation.create_content(width, 10)
        top = conversation.window.vertical_scroll
        assert row_text(content, top).startswith("line 1500 ")
    # Writing past 2,000 lines drops the oldest ones; the same text stays on top.
    conversation.write("".join(f"new {i}\n" for i in range(50)))
    content = conversation.create_content(100, 10)
    assert row_text(content, conversation.window.vertical_scroll).startswith("line 1500 ")


TAB_TEXT = (
    "\\tTabbed\\tline\\twith\\ttabs and more words to make this line long enough to wrap around\\n"
    "col1\\tcol2\\tcol3\\n文\\tx\\n"
)


@pytest.mark.parametrize(
    "columns,plain", [(40, ""), (80, ""), (120, ""), (80, "no_color")], ids=str
)
def test_tabs_show_as_aligned_spaces_and_wrap_between_words(tmp_path, columns, plain):
    driver = DRIVER.replace('"NEXT_TASK_COMPLETED\\n"', f'"{TAB_TEXT}NEXT_TASK_COMPLETED\\n"')
    client = PtyClient(tmp_path, plain, driver=driver)
    try:
        client.resize(columns)
        client.until_condition(lambda: client.screen() and len(client.screen()[0]) == columns)
        client.until("Tab mode")
        client.send("quick\r")
        client.until_condition(lambda: "NEXT_TASK_COMPLETED" in displayed(client))
        shown = displayed(client)
        assert "^I" not in shown
        assert "  col1    col2    col3" in shown and "  文  x" in shown
        words = shown.split()
        for word in "Tabbed line with tabs more words make this long enough wrap around".split():
            assert word in words, (word, shown)
        client.send("/quit\r")
        client.until("Saved.")
        assert client.wait() == 0
    finally:
        client.close()


PARAGRAPHS = "\\n\\n".join(
    f"Paragraph {i:03d}: " + " ".join(f"w{i:03d}x{j:02d}" for j in range(14)) for i in range(60)
)


def hide_the_panel(client):
    """At a wide terminal, F2 hides the Activity panel for the rest of the session, so
    the conversation keeps the whole width at every width; then the width is 100 again."""
    client.resize(120)
    client.until_condition(lambda: any("F2 hide" in row for row in client.screen()))
    client.send("\x1bOQ")
    client.until_condition(lambda: not any("F2 hide" in row for row in client.screen()))
    client.resize(100)
    client.until_condition(lambda: client.screen() and len(client.screen()[0]) == 100)


def first_words(client):
    """The first word of the first written conversation row, and that row."""
    for row in client.screen():
        if row.strip():
            return row.split()[0], row
    return "", ""


def test_a_resize_while_reading_earlier_messages_keeps_the_same_text_on_top(tmp_path):
    driver = DRIVER.replace('"NEXT_TASK_COMPLETED\\n"', f'"{PARAGRAPHS}\\nNEXT_TASK_COMPLETED\\n"')
    client = PtyClient(tmp_path, driver=driver)
    try:
        client.until("Tab mode")
        client.send("quick\r")
        client.until_condition(lambda: "NEXT_TASK_COMPLETED" in displayed(client))
        client.until_condition(lambda: "Tab mode" in status_row(client))
        for _ in range(3):
            before = client.screen()[:20]
            client.send("\x1b[5~")
            client.until_condition(lambda: client.screen()[:20] != before)
        word, row = first_words(client)
        assert word and "Reading earlier messages" in displayed(client)
        hide_the_panel(client)
        assert word in first_words(client)[1], (word, row, client.screen()[:6])
        for columns in (50, 120, 100):
            client.resize(columns)
            client.until_condition(lambda: client.screen() and len(client.screen()[0]) == columns)
            assert word in first_words(client)[1], (word, row, client.screen()[:6])
        client.send("\x1b[1;5F")
        client.until_condition(lambda: "NEXT_TASK_COMPLETED" in displayed(client))
        client.send("/quit\r")
        client.until("Saved.")
        assert client.wait() == 0
    finally:
        client.close()


def test_enter_runs_the_command_typed_in_full_the_highlighted_one_or_the_only_match(tmp_path):
    client = PtyClient(tmp_path)
    try:
        client.until("Tab mode")
        client.until_condition(lambda: "context: none yet" in status_row(client))
        # Only /status starts with /sta: Enter runs it, with the menu open or not.
        client.send("/sta")
        client.until_condition(
            lambda: "Model, permissions, sandbox, limits and what is set up" in displayed(client)
        )
        client.send("\r")
        client.until_condition(lambda: "terminal-test · plan mode" in displayed(client))
        assert "Unknown command" not in displayed(client)
        # A full command runs although the menu offers longer ones that start with it.
        for typed, menu, answer in [
            ("/mode", "Choose the model for this session", "Current mode: plan"),
        ]:
            client.send(typed)
            client.until_condition(lambda: menu in displayed(client))
            client.send("\r")
            client.until_condition(lambda: answer in displayed(client))
            client.until_condition(lambda: menu not in displayed(client))
        client.send("/mode b\r")
        client.until_condition(lambda: "Switched to build mode" in displayed(client))
        # The row highlighted with the arrow keys is the one Enter runs.
        client.send("/s")
        client.until_condition(
            lambda: "Ask twice before what cannot be undone; again: once" in displayed(client)
        )
        client.send("\x1b[B\x1b[B\x1b[B")  # /status, /sandbox, then /strict
        client.until_condition(lambda: "› /strict" in displayed(client))
        client.send("\r")
        client.until_condition(
            lambda: any(row.rstrip() == "  › /strict" for row in client.screen())
        )
        client.until_condition(
            lambda: "Strict checks on: what cannot be undone" in displayed(client)
        )
        # Several commands match /co and none is highlighted: Enter sends it as typed,
        # and the reply suggests one; Enter is never held by the menu.
        client.send("/co\r")
        client.until_condition(lambda: "Unknown command /co." in displayed(client))
        client.send("/models")
        client.until_condition(lambda: "› /models" in displayed(client))
        client.send("\r")
        client.until_condition(
            lambda: "Unknown command /models. Did you mean /model?" in displayed(client)
        )
        client.send("/quit\r")
        client.until("Saved.")
        assert client.wait() == 0
        assert not (client.project / "requests.jsonl").exists()
    finally:
        client.close()


def test_the_menu_lists_strict_and_undo_and_enter_runs_them(tmp_path):
    client = PtyClient(tmp_path)
    try:
        client.until("Tab mode")
        client.send("/")
        client.until_condition(
            lambda: "Model, permissions, sandbox, limits and what is set up" in displayed(client)
        )
        assert "/strict" in displayed(client) and "/normal" not in displayed(client)
        client.send("\x15/s")
        client.until_condition(
            lambda: (
                "Ask twice before what cannot be undone; again: once" in displayed(client)
                and "Model, permissions, sandbox, limits and what is set up" in displayed(client)
            )
        )
        assert "/models" not in displayed(client) and "/skills" not in displayed(client)
        client.send("tr\r")  # Only /strict starts with /str: Enter runs it.
        client.until_condition(
            lambda: "Strict checks on: what cannot be undone" in displayed(client)
        )
        # /strict again turns strict checks off.
        client.send("/strict\r")
        client.until_condition(
            lambda: "Strict checks off: what cannot be undone" in displayed(client)
        )
        # /undo typed in full runs, although /undo list is a form of it.
        client.send("/undo\r")
        client.until_condition(lambda: any(row.rstrip() == "  › /undo" for row in client.screen()))
        assert "Unknown command" not in displayed(client)
        client.send("/models\r")
        client.until_condition(
            lambda: "Unknown command /models. Did you mean /model?" in displayed(client)
        )
        client.send("/quit\r")
        client.until("Saved.")
        assert client.wait() == 0
        assert not (client.project / "requests.jsonl").exists()
    finally:
        client.close()


# A one-shot task saves a session, which the terminal then resumes.
RESUME_DRIVER = (
    "import json, os, subprocess, sys\n"
    "first = dict(os.environ, TEST_GEARFIFTH_ARGS=json.dumps(['quick']))\n"
    f"subprocess.run([sys.executable, '-c', {DRIVER!r}], env=first, check=True,\n"
    "    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n"
    "os.environ['TEST_GEARFIFTH_ARGS'] = json.dumps(['--continue'])\n" + DRIVER
)


def test_context_is_none_yet_only_in_a_new_session_and_unknown_after_a_stop(tmp_path):
    client = PtyClient(tmp_path)
    try:
        client.until("Tab mode")
        client.until_condition(lambda: "context: none yet" in status_row(client))
        client.send("quick\r")
        client.until("NEXT_TASK_COMPLETED")
        client.until_condition(lambda: " tokens" in status_row(client))
        client.send("slow\r")
        client.until("STREAM_READY")
        client.send("\x1b")
        client.until("cancelled")
        client.until_condition(lambda: "context: unknown" in status_row(client))
        client.send("/quit\r")
        client.until("Saved.")
        assert client.wait() == 0
    finally:
        client.close()


def test_a_resumed_session_says_its_context_is_unknown(tmp_path):
    client = PtyClient(tmp_path, driver=RESUME_DRIVER)
    try:
        client.until("Tab mode")
        client.until_condition(lambda: "Resumed session" in displayed(client))
        client.until_condition(lambda: "context: unknown" in status_row(client))
        assert "none yet" not in displayed(client)
        client.send("/quit\r")
        client.until("Saved.")
        assert client.wait() == 0
    finally:
        client.close()


# The second start finds a session whose last task never ended (its window closed,
# its process stopped): the log has the task, but not the task's end.
STOPPED_DRIVER = (
    "import json, os, subprocess, sys\n"
    "from pathlib import Path\n"
    "Path('AGENTS.md').write_text('Use tabs.\\n')\n"
    "first = dict(os.environ, TEST_GEARFIFTH_ARGS=json.dumps(['quick']))\n"
    f"subprocess.run([sys.executable, '-c', {DRIVER!r}], env=first, check=True,\n"
    "    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n"
    "(log,) = (Path(os.environ['HOME']) / '.gearfifth/sessions').glob('*.jsonl')\n"
    "lines = log.read_bytes().splitlines(True)\n"
    "assert json.loads(lines[-1])['kind']['type'] == 'turn_ended'\n"
    "log.write_bytes(b''.join(lines[:-1]))\n"
    "os.environ['TEST_GEARFIFTH_ARGS'] = json.dumps(['--continue'])\n" + DRIVER
)


def test_a_resumed_session_says_its_task_stopped_and_the_project_line_is_plain(tmp_path):
    client = PtyClient(tmp_path, driver=STOPPED_DRIVER)
    try:
        client.until("Tab mode")
        client.until_condition(lambda: "Stopped before the task finished" in displayed(client))
        rows = [row.rstrip() for row in client.screen()]
        resumed = next(i for i, row in enumerate(rows) if row.startswith("  Resumed session "))
        # Right under the line that says which session this is, as a line of its own.
        assert rows[resumed + 1].strip() == "Stopped before the task finished"
        # What the project gives is information in the conversation, not a warning.
        (project,) = [row for row in rows if "From this project: AGENTS.md" in row]
        assert project.startswith("  From this project: AGENTS.md") and "!" not in project
        client.send("/quit\r")
        client.until("Saved.")
        assert client.wait() == 0
    finally:
        client.close()


def test_a_cleared_draft_comes_back_with_up_but_is_never_written_to_the_history_file(tmp_path):
    client = PtyClient(tmp_path)
    try:
        client.until("Tab mode")
        client.send("pasted by mistake")
        client.until_condition(lambda: "› pasted by mistake" in displayed(client))
        client.send("\x03")
        client.until_condition(lambda: "Draft cleared · Up brings it back" in displayed(client))
        client.send("/status\r")
        client.until_condition(lambda: "terminal-test · plan mode" in displayed(client))
        client.send("\x1b[A")
        client.until_condition(lambda: "plan › /status" in displayed(client))
        client.send("\x1b[A")
        client.until_condition(lambda: "plan › pasted by mistake" in displayed(client))
        client.send("\x03")
        client.until_condition(lambda: "› pasted by mistake" not in displayed(client))
        # A cleared draft sent after all is saved like any sent message.
        client.send("quick after all")
        client.until_condition(lambda: "› quick after all" in displayed(client))
        client.send("\x03")
        client.until_condition(lambda: "› quick after all" not in displayed(client))
        client.send("\x1b[A")
        client.until_condition(lambda: "› quick after all" in displayed(client))
        client.send("\r")
        client.until("NEXT_TASK_COMPLETED")
        client.until_condition(lambda: "Tab mode" in status_row(client))
        client.send("/quit\r")
        client.until("Saved.")
        assert client.wait() == 0
        history = (client.home / ".gearfifth/history").read_text()
        assert "pasted by mistake" not in history
        assert history.count("+quick after all\n") == 1
        assert "+/status\n" in history and "+/quit\n" in history
    finally:
        client.close()


EDIT_DRIVER = r"""
import sys
from pathlib import Path
import gearfifth.cli as cli
from gearfifth.providers.scripted import ScriptedProvider, text_reply, tool_reply
Path("value.txt").write_text("broken")
cli.create_provider = lambda *a, **kw: ScriptedProvider([
    tool_reply("r", "read", {"path": "value.txt"}),
    tool_reply("e", "edit", {"path": "value.txt", "old": "broken", "new": "fixed"}),
    text_reply("EDIT_TASK_FINISHED"),
])
sys.argv = ["gearfifth", "--mode", "build", "--model", "fixture"]
cli.main()
"""


@pytest.mark.parametrize("columns,answer", [(80, "y"), (40, "n"), (120, "n")])
def test_an_edit_approval_shows_the_exact_replacement_and_its_answer_whole(
    tmp_path, columns, answer
):
    client = PtyClient(tmp_path, driver=EDIT_DRIVER)
    try:
        client.resize(columns)
        client.until_condition(lambda: client.screen() and len(client.screen()[0]) == columns)
        client.until("Tab mode")
        client.send("Fix the value\r")
        box_open(client, "Make this change to value.txt?")
        rows = [row.strip(" │") for row in client.screen()]
        start = next(i for i, row in enumerate(rows) if row.startswith("▎ 1    − broken"))
        marker = "No newline at end of file"
        assert [row.strip() for row in rows[start : start + 4]] == [
            "▎ 1    − broken",
            marker,
            "▎    1 + fixed",
            marker,
        ]
        if answer == "n":
            decline(client)
        else:
            client.send(answer)
        client.until_condition(lambda: "EDIT_TASK_FINISHED" in displayed(client))
        shown = " ".join(displayed(client).split())
        if answer == "y":
            # The read and the edit are steps of their own, either side of the question.
            assert "● Read value.txt" in shown and "● Edited value.txt +1 −1" in shown
            assert (client.project / "value.txt").read_text() == "fixed"
        else:
            assert "→ No" in shown and "declined" not in shown
            assert (client.project / "value.txt").read_text() == "broken"
        client.send("/quit\r")
        client.until("Saved.")
        assert client.wait() == 0
    finally:
        client.close()


COMMANDS_DRIVER = r"""
import sys
import gearfifth.cli as cli
from gearfifth.providers.scripted import ScriptedProvider, text_reply

def run(identifier, command):
    return {"type": "tool_call", "call": {"id": identifier, "name": "shell", "arguments": {"command": command}}}

cli.create_provider = lambda *a, **kw: ScriptedProvider([
    [
        run("c1", "printf 'no final newline'; exit 2"),
        run("c2", "echo second"),
        run("c3", "echo third"),
        {"type": "done", "stop": {"kind": "tool_use"}},
    ],
    text_reply("NOT_REACHED"),
])
sys.argv = ["gearfifth", "--mode", "build", "--model", "fixture"]
cli.main()
"""


def test_output_without_a_final_newline_and_calls_refused_by_a_stop_stay_readable(tmp_path):
    client = PtyClient(tmp_path, driver=COMMANDS_DRIVER)
    try:
        client.until("Tab mode")
        client.send("Run the commands\r")
        box_open(client, "Run this command?", "printf 'no final newline'")
        client.send("y")
        box_open(client, "Run this command?", "echo second")
        # The command that ran is a step of its own: its output, without a final
        # newline, and its exit status under it.
        rows = [row.rstrip() for row in client.screen()]
        step = rows.index("  ● Ran printf 'no final newline'; exit 2")
        assert rows[step + 1 : step + 3] == ["    ⎿  no final newline", "       exit 2"]
        client.send("\x1b")
        client.until_condition(lambda: "Not run: Task stopped" in displayed(client))
        client.until_condition(lambda: "Tab mode" in status_row(client))
        rows = [row.rstrip() for row in client.screen()]
        step = rows.index("  ● Did not run echo third")
        assert rows[step + 1] == "    ⎿  Not run: Task stopped before tool execution"
        assert "● tool" not in displayed(client)
        # Ctrl-O shows the same, as the output is short; the footer says how to fold it.
        client.send("\x0f")
        client.until_condition(lambda: "Ctrl-O folds" in status_row(client))
        assert "    ⎿  no final newline" in [row.rstrip() for row in client.screen()]
        client.send("/quit\r")
        client.until("Saved.")
        assert client.wait() == 0
    finally:
        client.close()


FETCH_DRIVER = r"""
import sys
import gearfifth.cli as cli
from gearfifth.providers.scripted import ScriptedProvider, text_reply, tool_reply
cli.create_provider = lambda *a, **kw: ScriptedProvider([
    tool_reply("w", "web_fetch", {"url": "http://127.0.0.1:9/page"}),
    text_reply("FETCH_TASK_FINISHED"),
])
sys.argv = ["gearfifth", "--mode", "build", "--model", "fixture"]
cli.main()
"""


def test_a_web_fetch_question_says_s_covers_what_the_line_above_states(tmp_path):
    client = PtyClient(tmp_path, driver=FETCH_DRIVER)
    try:
        client.resize(80)
        client.until_condition(lambda: client.screen() and len(client.screen()[0]) == 80)
        client.until("Tab mode")
        client.send("Read http://127.0.0.1:9/page\r")
        box_open(client, "Fetch this page?")
        shown = displayed(client)
        assert "http://127.0.0.1:9/page" in shown
        # Answer 2 covers what s has always covered: any page of that site.
        assert "2. Yes, allow any page on http://127.0.0.1:9 for this session" in shown
        assert "same" not in shown
        decline(client)
        client.until_condition(lambda: "FETCH_TASK_FINISHED" in displayed(client))
        client.send("/quit\r")
        client.until("Saved.")
        assert client.wait() == 0
    finally:
        client.close()


# Mouse reports Gear Fifth cannot use: coordinates that are not numbers, as one
# terminal sent them, parts missing, an unknown X10 button, and a report cut short
# by the next key.
DAMAGED_REPORTS = [
    b"\x1b[<0;NaN;NaNM",
    b"\x1b[<35;NaN;NaNm",
    b"\x1b[0;NaN;NaNM",
    b"\x1b[<64;10M",
    b"\x1b[<0;M",
    b"\x1b[M\x7f!!",
    b"\x1b[<0;12",
]
# Well-formed reports of kinds Gear Fifth does not use, over the conversation:
# a click and its release, movement, a right click and a sideways wheel.
UNUSED_REPORTS = [b"\x1b[<0;5;5M", b"\x1b[<0;5;5m", b"\x1b[<35;6;6M", b"\x1b[<2;5;5M"]
UNUSED_REPORTS += [b"\x1b[<66;5;5M"]


def draft_row(client):
    """The message line, without its margin."""
    return mode_row(client).strip()


def send_reports(client, reports):
    """Send each report on its own, then ones split across two reads, with and
    without a pause longer than the key timeout between the two parts."""
    import time

    for report in reports:
        client.send(report)
        time.sleep(0.02)
    for head, tail, pause in (
        (b"\x1b[<0;Na", b"N;NaNM", 0.02),
        (b"\x1b", b"[<0;NaN;NaNM", 0.02),
        (b"\x1b[<0;N", b"aN;NaNM", 0.5),
    ):
        client.send(head)
        time.sleep(pause)
        client.send(tail)
        time.sleep(0.02)


def test_damaged_mouse_reports_never_reach_the_draft_and_the_wheel_still_scrolls(tmp_path):
    client = PtyClient(tmp_path)
    try:
        client.until("Tab mode")
        client.send("/help\r")
        client.until_condition(lambda: "Ctrl-D or /quit" in displayed(client))
        client.send("keep")
        client.until_condition(lambda: "› keep" in displayed(client))
        send_reports(client, DAMAGED_REPORTS + UNUSED_REPORTS)
        client.send("end")
        client.until_condition(lambda: "› keep" in draft_row(client) and "end" in draft_row(client))
        assert draft_row(client) == "plan › keepend"
        assert "Draft cleared" not in displayed(client)
        client.send(b"\x1b[<64;10;5M")  # The wheel, over the conversation.
        client.until_condition(lambda: "Reading earlier messages" in displayed(client))
        client.send(b"\x1b[<65;10;5M" * 40)
        client.until_condition(lambda: "Reading earlier messages" not in displayed(client))
        client.send("\x03/quit\r")
        client.until("Saved.")
        assert client.wait() == 0
        assert not (client.project / "requests.jsonl").exists()
    finally:
        client.close()


def test_damaged_mouse_reports_neither_stop_a_task_nor_answer_its_approval(tmp_path):
    client = PtyClient(tmp_path, driver=APPROVAL_DRIVER)
    try:
        client.until("Tab mode")
        client.send("Write the file\r")
        client.until("PREPARING_APPROVAL")
        # Escape stops a task, and N declines an approval: a damaged report holds both.
        send_reports(client, DAMAGED_REPORTS + UNUSED_REPORTS)
        (client.project / "ask").touch()
        box_open(client, "Create result.txt?")
        send_reports(client, DAMAGED_REPORTS + UNUSED_REPORTS)
        # The wheel, over the conversation and over the box, answers nothing.
        client.send(b"\x1b[<64;10;5M\x1b[<65;10;20M\x1b[<64;10;20M")
        box_open(client, "Create result.txt?")
        shown = displayed(client) + bytes(client.output).decode(errors="replace")
        assert "Stopping" not in shown and "→ " not in displayed(client)
        assert not (client.project / "result.txt").exists()
        client.send("y")
        client.until_condition(lambda: "APPROVAL_TASK_FINISHED" in displayed(client))
        assert "→ Yes" in displayed(client)
        assert (client.project / "result.txt").read_text() == "approved only"
        client.send("/quit\r")
        client.until("Saved.")
        assert client.wait() == 0
    finally:
        client.close()


async def test_closing_the_screen_shows_the_cursor_even_when_a_frame_was_lost():
    """prompt_toolkit's output remembers whether it showed the cursor and drops a frame
    whose write a signal interrupts (EINTR), so it can believe the cursor shown while
    the terminal's last word was to hide it, as when a signal ends a task. Closing the
    screen shows it regardless."""
    import asyncio
    import io

    from prompt_toolkit import PromptSession
    from prompt_toolkit.data_structures import Size
    from prompt_toolkit.input import create_pipe_input
    from prompt_toolkit.output.vt100 import Vt100_Output

    from gearfifth.terminal_screen import TerminalScreen

    written = io.StringIO()
    output = Vt100_Output(written, lambda: Size(rows=24, columns=80), term="xterm-256color")
    with create_pipe_input() as keys:
        session = PromptSession(input=keys, output=output)
        screen = TerminalScreen(session, lambda: None)
        await screen.start()
        assert written.getvalue().endswith("\x1b[?25h")
        # A frame that hid the cursor reached the terminal; the one that showed it again
        # was dropped, so the output still believes the cursor shown.
        written.write("\x1b[?25l")
        await asyncio.wait_for(screen.close(), 5)
    text = written.getvalue()
    assert "\x1b[?1049l" in text
    assert text.rfind("\x1b[?25h") > max(text.rfind("\x1b[?25l"), text.rfind("\x1b[?1049l"))


# The calm layout's rules, on the conversation itself.


def screen_presenter(monkeypatch, columns=120):
    """A coloured presenter that writes to a Conversation, as the full-screen view."""
    import io

    from gearfifth.presentation import Presenter

    class Tty(io.StringIO):
        def isatty(self):
            return True

    monkeypatch.setenv("TERM", "xterm-256color")
    for name in ("NO_COLOR", "COLORFGBG", "COLORTERM"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr("gearfifth.presentation.terminal_columns", lambda output: columns)
    presenter = Presenter(output=Tty())
    conversation = Conversation(lambda: None)
    conversation.set_activity = lambda text: None
    presenter.screen = conversation
    return presenter, conversation


def drawn(conversation, width):
    import re

    content = conversation.create_content(width, 200)
    return [
        re.sub(r"\x1b\[[0-9;]*m", "", row_text(content, index))
        for index in range(content.line_count)
    ]


def test_prose_and_code_wrap_at_the_window_width_inside_the_margins(monkeypatch):
    presenter, conversation = screen_presenter(monkeypatch, 200)
    words = " ".join(f"word{i:03d}" for i in range(80))
    code = "x = [" + ", ".join(str(i) for i in range(60)) + "]"
    presenter.event({"type": "assistant_delta", "text": f"{words}\n\n```python\n{code}\n```\n"})
    presenter.flush_stream()
    for width in (200, 120, 80):
        rows = drawn(conversation, width)
        prose = [row for row in rows if "word" in row]
        # Up to two cells short of the edge, after the two-cell margin: a full row ends
        # within one word (8 cells) of the right margin, at every width; the rows hang
        # under the text after the reply's bullet.
        assert all(get_cwidth(row) <= width - 2 for row in prose), width
        assert all(get_cwidth(row) >= width - 2 - 8 for row in prose[:-1]), (width, prose)
        assert prose[0].startswith("  ● word000"), prose
        assert all(row.startswith("    word") for row in prose[1:]), "rows line up"
        assert len(prose) > 1
        lines = [row for row in rows if "x = [" in row or row.startswith("    │ ")]
        assert get_cwidth(lines[0]) > 102 if width == 200 else True
        assert all(get_cwidth(row) <= width - 2 for row in rows)


def test_each_step_has_its_own_line_and_ctrl_o_shows_its_output(monkeypatch):
    presenter, conversation = screen_presenter(monkeypatch)
    presenter.event({"type": "assistant_delta", "text": "I'll look.\n"})
    calls = [
        ("g1", "grep", "Grep .", {"pattern": "notice"}),
        ("g2", "grep", "Grep .", {"pattern": "deposit"}),
        ("r1", "read", "Read lease/agreement.pdf", {"path": "lease/agreement.pdf"}),
        ("s1", "shell", "Run: pytest -q", {"command": "pytest -q"}),
    ]
    for call_id, tool, summary, arguments in calls:
        call = {"id": call_id, "name": tool, "arguments": arguments}
        presenter.event({"type": "tool_call_requested", "call": call})
    presenter.flush_stream()
    seen = []
    for call_id, tool, summary, _ in calls:
        presenter.event(
            {"type": "tool_started", "call_id": call_id, "tool": tool, "summary": summary}
        )
        seen.append([row for row in drawn(conversation, 120) if row.startswith("  ● ")])
        if tool == "shell":
            presenter.event({"type": "tool_output_delta", "call_id": call_id, "chunk": "1 failed"})
        result = {"call_id": call_id, "output": "out"}
        if tool == "shell":
            result.update(exit_code=1, error={"code": "io", "message": "exit 1"})
        presenter.event({"type": "tool_finished", "result": result})
    presenter.event({"type": "assistant_delta", "text": "Done.\n"})
    presenter.flush_stream()
    # A step shows as it starts, in the Activity panel's words, its running form while
    # it runs; searches and reads in a row become one "Explored" step, a line each; a
    # command is its own.
    assert seen[0] == ["  ● I'll look.", '  ● Searching "notice"']
    assert seen[1] == seen[2] == ["  ● I'll look.", "  ● Explored"]
    assert seen[3] == ["  ● I'll look.", "  ● Explored", "  ● Running pytest -q"]
    rows = drawn(conversation, 120)
    assert rows == [
        "  ● I'll look.",
        "",
        "  ● Explored",
        '    ⎿  Searched "notice"',
        '       Searched "deposit"',
        "       Read lease/agreement.pdf",
        "",
        "  ● Ran pytest -q",
        "    ⎿  1 failed",
        "       exit 1",
        "",
        "  ● Done.",
    ]
    # Ctrl-O shows each step's output where it is, and folds it again.
    assert conversation.toggle_steps() is True
    opened = drawn(conversation, 120)
    assert opened[2:9] == [
        "  ● Explored",
        '    ⎿  Searched "notice"',
        "       out",
        '       Searched "deposit"',
        "       out",
        "       Read lease/agreement.pdf",
        "       out",
    ]
    assert conversation.toggle_steps() is False and drawn(conversation, 120) == rows


def test_a_command_the_sandbox_refused_says_why_under_its_step(monkeypatch):
    from gearfifth.terminal_markdown import _style

    presenter, conversation = screen_presenter(monkeypatch, columns=80)
    presenter.event(
        {"type": "tool_started", "call_id": "s", "tool": "shell", "summary": "Run: rm notes.txt"}
    )
    refused = "rm: cannot remove 'notes.txt': Read-only file system\n"
    presenter.event({"type": "tool_output_delta", "call_id": "s", "chunk": refused})
    note = (
        "Sandbox: on Linux, commands here cannot create, rename or delete files in this "
        "folder; they can only change files that already exist. Send new files to $TMPDIR. "
        "Switch to Ask (Shift-Tab or /ask) to run it on this computer."
    )
    result = {"call_id": "s", "status": "failed", "output": refused, "exit_code": 1}
    result.update(error={"code": "io", "message": "exit 1"}, sandbox_note=note)
    presenter.event({"type": "tool_finished", "result": result})
    rows = drawn(conversation, 80)
    step = rows.index("  ● Ran rm notes.txt")
    assert rows[step + 1 : step + 3] == [
        "    ⎿  rm: cannot remove 'notes.txt': Read-only file system",
        "       exit 1",
    ]
    # The whole note, wrapped under the step's result lines, in the warning colour.
    below = rows[step + 3 :]
    assert all(row.startswith("       ") and len(row) <= 80 for row in below), below
    assert " ".join(row.strip() for row in below) == note
    line = next(line for line in conversation.lines if "Sandbox:" in "".join(p[1] for p in line))
    after = line[next(i for i, part in enumerate(line) if part[1] == "exit 1") + 1 :]
    assert {part[0] for part in after if part[1].strip()} == {_style("warning")}, line
    # Ctrl-O keeps it there.
    conversation.toggle_steps()
    assert " ".join(row.strip() for row in drawn(conversation, 80)[step + 3 :]) == note
    conversation.toggle_steps()
    # A pipe such as | tail makes a command that could not connect end with 0.
    presenter.event(
        {"type": "tool_started", "call_id": "p", "tool": "shell", "summary": "Run: npm i | tail"}
    )
    offline = "npm error network If you are behind a proxy\n"
    presenter.event({"type": "tool_output_delta", "call_id": "p", "chunk": offline})
    result = {"call_id": "p", "status": "success", "output": offline, "exit_code": 0}
    presenter.event({"type": "tool_finished", "result": {**result, "sandbox_note": note}})
    rows = drawn(conversation, 80)
    step = rows.index("  ● Ran npm i | tail")
    assert rows[step + 1] == "    ⎿  npm error network If you are behind a proxy"
    assert " ".join(row.strip() for row in rows[step + 2 :]) == note


def test_a_step_shows_its_state_and_the_first_lines_of_long_output(monkeypatch):
    from gearfifth.terminal_markdown import _style

    presenter, conversation = screen_presenter(monkeypatch)

    def bullet(row_text):
        line = next(line for line in conversation.lines if row_text in "".join(p[1] for p in line))
        return next(part[0] for part in line if part[1] == "●")

    presenter.event(
        {"type": "tool_started", "call_id": "s", "tool": "shell", "summary": "Run: seq 1 40"}
    )
    running = bullet("Running seq 1 40")
    output = "".join(f"{n}\n" for n in range(1, 41))
    presenter.event({"type": "tool_output_delta", "call_id": "s", "chunk": output})
    presenter.event({"type": "tool_finished", "result": {"call_id": "s", "exit_code": 0}})
    rows = drawn(conversation, 80)
    assert rows[-5:] == [
        "  ● Ran seq 1 40",
        "    ⎿  1",
        "       2",
        "       3",
        "       … +37 lines (Ctrl + letter O to expand)",
    ]
    done = bullet("Ran seq 1 40")
    presenter.event(
        {"type": "tool_started", "call_id": "m", "tool": "read", "summary": "Read missing.txt"}
    )
    presenter.event(
        {
            "type": "tool_finished",
            "result": {"call_id": "m", "error": {"code": "io", "message": "No such file."}},
        }
    )
    rows = drawn(conversation, 80)
    assert rows[-2:] == ["  ● Read missing.txt", "    ⎿  No such file (the model was told)"]
    failed = bullet("Read missing.txt")
    # Dim while it runs, green when done, red when it failed.
    assert (running, done, failed) == (_style("muted"), _style("success"), _style("error"))
    # Ctrl-O shows more of the output; /details has all of it.
    conversation.toggle_steps()
    opened = drawn(conversation, 80)
    assert "       20" in opened and "       … +20 lines (/details shows all)" in opened


def test_a_plan_shows_as_a_checklist_with_the_current_step_bold(monkeypatch):
    presenter, conversation = screen_presenter(monkeypatch)
    steps = [
        {"text": "Read the loader", "status": "done"},
        {"text": "Write the test", "status": "in_progress"},
        {"text": "Fix the default", "status": "pending"},
    ]
    presenter.event({"type": "plan_updated", "call_id": "p", "steps": steps})
    assert drawn(conversation, 80)[-4:] == [
        "  ● Plan",
        "    ⎿  ☒ Read the loader",
        "       ☐ Write the test",
        "       ☐ Fix the default",
    ]
    line = next(
        line for line in conversation.lines if "Write the test" in "".join(p[1] for p in line)
    )
    assert any("bold" in part[0] for part in line if "Write the test" in part[1])


def test_a_turn_has_one_empty_line_between_its_parts_and_before_the_next(monkeypatch):
    presenter, conversation = screen_presenter(monkeypatch, 100)
    for number in (1, 2):
        presenter.user_message(f"Question {number}\nwith a second line")
        presenter.event({"type": "assistant_delta", "text": f"Answer {number}.\n"})
        presenter.flush_stream()
        presenter.finish_task({"stop": "completed", "context_tokens": 10}, 1.0)
    rows = [row.rstrip() for row in drawn(conversation, 100)]
    assert rows[:11] == [
        "  › Question 1",
        "    with a second line",
        "",
        "  ● Answer 1.",
        "",
        "  ✓ done · 1s",
        "",
        "  › Question 2",
        "    with a second line",
        "",
        "  ● Answer 2.",
    ]
    # The closing line leaves the context to the status line on this view.
    assert "context" not in "\n".join(rows)


@pytest.mark.parametrize("width", [80, 120, 200])
def test_a_sent_message_has_a_dim_band_to_the_right_margin_and_copies_without_its_mark(
    monkeypatch, width
):
    from gearfifth.terminal_style import user_band

    presenter, conversation = screen_presenter(monkeypatch, width)
    USER_BAND = user_band()
    presenter.user_message("Find the notice period " + "and more words " * 30)
    content = conversation.create_content(width, 20)
    banded = [
        sum(get_cwidth(part[1]) for part in content.get_line(index) if USER_BAND in part[0])
        for index in range(content.line_count)
    ]
    # Behind every row of the message, from the margin to the right margin; nothing else.
    assert len(banded) >= 2 and set(banded) == {width - 4}, banded
    index = next(i for i, line in enumerate(conversation.lines) if line)
    conversation.selected = ((index, 0), (index, 10_000))
    assert conversation.selected_text().startswith("Find the notice period and more")


def test_the_screen_opens_with_two_dim_lines_and_ends_with_one_status_line(tmp_path):
    client = PtyClient(tmp_path)
    try:
        client.until_condition(
            lambda: "Tab mode" in status_row(client) and "Gear Fifth" in displayed(client)
        )
        rows = client.screen()
        written = [row.rstrip() for row in rows if row.strip()]
        # One dim line at the top: the mark and the name, the folder and the /help hint,
        # with no lines around it; then the message line between the message box's
        # lines, and the status line, and nothing else.
        box = message_box(rows)
        assert rows[0].strip() == "" and written[0].startswith("  ⚙ Gear Fifth · ")
        assert written[0].endswith(" · /help for commands") and "project" in written[0]
        assert len(written) == 5, written
        assert box.bottom == box.message + 1 == box.top + 2 == len(rows) - 2
        assert rows[box.message].startswith("  plan › Ask a question")
        status = rows[-1].rstrip()
        assert status.startswith("  ask · terminal-test · context: none yet")
        assert status.endswith("Tab mode · Ctrl-G timeline · / commands")
        # The keys show only while the message box is empty.
        client.send("x")
        client.until_condition(lambda: "Tab mode" not in status_row(client))
        assert status_row(client).rstrip() == "  ask · terminal-test · context: none yet"
        client.send("\x7f")
        client.until_condition(lambda: "Tab mode" in status_row(client))
        # Fewer as the terminal narrows; Ask or Auto stays first at every width.
        for columns, last in (
            (80, "Ctrl-G timeline"),
            (60, "Tab mode"),
            (120, "Ctrl-J new line"),
        ):
            client.resize(columns)
            client.until_condition(
                lambda: (
                    len(client.screen()[0]) == columns
                    and status_row(client).rstrip().endswith(last)
                    and status_row(client).startswith("  ask · ")
                )
            )
        # Ctrl-O says what it does, also before a task has steps.
        client.send("\x0f")
        client.until_condition(lambda: "No steps yet" in status_row(client))
        client.send("/quit\r")
        client.until("Saved.")
        assert client.wait() == 0
    finally:
        client.close()


def bottom_rows(client, columns, rows):
    """The screen's rows once it is drawn at ``columns`` by ``rows``, its message box ready."""
    client.resize(columns, rows)
    client.until_condition(
        lambda: (
            len(client.screen()) == rows
            and len(client.screen()[0]) == columns
            and message_box(client.screen()) is not None
            and "Tab mode" in status_row(client)
        )
    )
    return client.screen()


def test_the_message_box_sits_between_two_lines_and_grows_with_the_draft(tmp_path):
    client = PtyClient(tmp_path)
    try:
        client.until("Tab mode")
        for columns, height in ((120, 40), (80, 24)):
            rows = bottom_rows(client, columns, height)
            box = message_box(rows)
            # A quiet line above and one below across the window inside the two-cell
            # margins, with no sides or corners; the message line starts at the
            # margin, where the lines start; the status line directly under the lower
            # line, and an empty row between the conversation and the upper line.
            edge = "─" * (columns - 4)
            assert get_cwidth(rows[box.top].rstrip()) == columns - 2
            assert rows[box.bottom] == "  " + edge + "  "
            message = rows[box.message]
            assert message.startswith("  plan › Ask a question or describe a task to plan")
            assert get_cwidth(message) == columns
            assert not any(mark in "".join(rows[box.top :]) for mark in "│╭╮╰╯")
            assert box.bottom == box.message + 1 and box.status == box.bottom + 1
            assert rows[box.top - 1].strip() == ""
            assert status_row(client).startswith("  ask · terminal-test · context: none yet")
        # A draft of three lines grows between the lines.
        client.send("line one\x0aline two\x0aline three")
        client.until_condition(lambda: "line three" in displayed(client))
        rows = client.screen()
        box = message_box(rows)
        drafted = rows[box.message : box.bottom]
        assert [row.rstrip() for row in drafted] == [
            "  plan › line one",
            "    line two",
            "    line three",
        ]
        assert box.bottom == box.message + 3 and box.status == box.bottom + 1
        # The command menu drops down under the lower line, in the status line's place.
        client.send("\x03/s")
        client.until_condition(
            lambda: "Model, permissions, sandbox, limits and what is set up" in displayed(client)
        )
        rows = client.screen()
        box = message_box(rows)
        assert rows[box.message].startswith("  plan › /s ")
        assert rows[box.bottom + 1].startswith(
            "    /status    Model, permissions, sandbox, limits and what is set up"
        )
        assert rows[-1].startswith("  ↑↓ move · Tab complete · Enter run · Esc close")
        client.send("\x1b\x03")
        client.until_condition(lambda: "Tab mode" in status_row(client))
        client.send("/quit\r")
        client.until("Saved.")
        assert client.wait() == 0
    finally:
        client.close()


def test_a_short_screen_keeps_only_the_line_above_the_message_line(tmp_path):
    client = PtyClient(tmp_path)
    try:
        client.until("Tab mode")
        for columns, height in ((60, 12), (80, 13)):
            rows = bottom_rows(client, columns, height)
            box = message_box(rows)
            assert box.bottom is None
            assert get_cwidth(rows[box.top].rstrip()) == columns - 2
            assert rows[box.message].startswith("  plan › Ask a question or describe a task")
            assert box.message == box.top + 1 == len(rows) - 2
        # From 14 rows the line below is back.
        rows = bottom_rows(client, 60, 14)
        assert message_box(rows).bottom == len(rows) - 2
        client.send("/quit\r")
        client.until("Saved.")
        assert client.wait() == 0
    finally:
        client.close()


# Two one-shot tasks save two sessions of this folder; the terminal then starts.
SESSIONS_DRIVER = (
    "import json, os, subprocess, sys, time\n"
    "for task in ('Fix the first thing. More words here', 'Second quick task'):\n"
    "    first = dict(os.environ, TEST_GEARFIFTH_ARGS=json.dumps(['--', task]))\n"
    f"    subprocess.run([sys.executable, '-c', {DRIVER!r}], env=first, check=True,\n"
    "        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n"
    "    time.sleep(0.05)\n" + DRIVER
)


def test_resume_without_an_id_lists_the_sessions_and_opens_the_one_chosen(tmp_path):
    client = PtyClient(tmp_path, args=["--resume"], driver=SESSIONS_DRIVER)
    try:
        client.until_condition(lambda: "Open a saved session" in displayed(client), timeout=20)
        shown = displayed(client)
        # Newest first, each with its title (the first sentence) and when it was used.
        assert shown.index("Second quick task") < shown.index("Fix the first thing")
        assert "More words here" not in shown and "just now" in shown
        client.send("first")  # Typing narrows the list.
        client.until_condition(lambda: "Second quick task" not in displayed(client))
        client.send("\r")
        client.until_condition(lambda: "Resumed session" in displayed(client))
        assert "Fix the first thing" in displayed(client)
        client.send("/quit\r")
        client.until("Saved.")
        assert client.wait() == 0
    finally:
        client.close()


def test_resume_without_an_id_leaves_on_esc_and_says_when_there_is_no_session(tmp_path):
    client = PtyClient(tmp_path, args=["-r"], driver=SESSIONS_DRIVER)
    try:
        client.until_condition(lambda: "Open a saved session" in displayed(client), timeout=20)
        client.send("\x1b")
        assert client.wait() == 0
        assert b"Resumed session" not in client.output
    finally:
        client.close()
    empty = tmp_path / "empty"
    empty.mkdir()
    client = PtyClient(empty, args=["--resume"])
    try:
        client.until("No saved session for this folder")
        assert client.wait() == 2
    finally:
        client.close()


def test_slash_resume_switches_to_the_session_chosen_in_place(tmp_path):
    client = PtyClient(tmp_path, driver=SESSIONS_DRIVER)
    try:
        client.until("Tab mode", timeout=20)
        client.send("/resume\r")
        client.until_condition(lambda: "Open a saved session" in displayed(client))
        shown = displayed(client)
        assert "Second quick task" in shown and "Fix the first thing" in shown
        client.send("second\r")
        client.until_condition(lambda: "Resumed session" in displayed(client))
        # The task runs in the session chosen, and leaving names that session.
        client.send("quick\r")
        client.until("NEXT_TASK_COMPLETED")
        client.send("/quit\r")
        client.until("Saved.")
        assert client.wait() == 0
        logs = {
            path.stem: path.read_text() for path in (client.home / ".gearfifth/sessions").iterdir()
        }
        (chosen,) = [name for name, text in logs.items() if "Second quick task" in text]
        assert logs[chosen].count('"user_message"') == 2
        assert f"--resume {chosen}" in client.output.decode(errors="replace")
    finally:
        client.close()


# ------------------------------------------------------------- code changes in the steps


def edit_summary(before: list[str], after: list[str], path: str = "calc.py", verb="Edit") -> str:
    """An edit step's summary as the edit tool makes it: its line, then the diff."""
    import difflib

    diff = "".join(
        difflib.unified_diff(
            [line + "\n" for line in before],
            [line + "\n" for line in after],
            fromfile=path,
            tofile=path,
        )
    )
    return f"{verb} {path}\n{diff}"


BEFORE = [f"line {n}" for n in range(1, 21)]
AFTER = BEFORE[:4] + ["line 5 changed", "line 6 changed", "added line"] + BEFORE[6:]


def finish(presenter, call_id: str, summary: str, tool: str = "edit") -> None:
    presenter.event({"type": "tool_started", "call_id": call_id, "tool": tool, "summary": summary})
    presenter.event({"type": "tool_finished", "result": {"call_id": call_id, "status": "success"}})


def stripped(conversation, width=80):
    return [row.rstrip() for row in drawn(conversation, width)]


def cells(conversation, text, width=80):
    """The drawn row that holds ``text``, as (style, character) cells."""
    content = conversation.create_content(width, 200)
    for index in range(content.line_count):
        row = [
            (style, character) for style, part, *_ in content.get_line(index) for character in part
        ]
        if text in "".join(character for _, character in row):
            return row
    raise AssertionError(text)


def ground(row, text):
    """The background of the first cell of ``text`` in a row of cells."""
    at = "".join(character for _, character in row).index(text)
    style = row[at][0]
    return next((word for word in style.split() if word.startswith("bg:")), "")


def test_an_edit_step_shows_its_change_folded_and_more_with_ctrl_o(monkeypatch):
    from gearfifth.terminal_diff import DARK, _xterm

    presenter, conversation = screen_presenter(monkeypatch)
    finish(presenter, "e", edit_summary(BEFORE, AFTER))
    rows = stripped(conversation)
    # The app's step row: the verb, the path, the counts; under it the change as the
    # app draws it, two number columns, the sign, an edge on changed rows.
    step = rows.index("  ● Edited calc.py +3 −2")
    # Folded, its rows go to the change: one unchanged line before it, then the change.
    assert rows[step + 1 : step + 8] == [
        "      4  4   line 4",
        "    ▎ 5    − line 5",
        "    ▎ 6    − line 6",
        "    ▎    5 + line 5 changed",
        "    ▎    6 + line 6 changed",
        "    ▎    7 + added line",
        "    Show 5 more lines · click or Ctrl + letter O",
    ]
    # A soft band across the row, a stronger one behind the words that changed.
    row = cells(conversation, "5 + line 5 changed")
    assert ground(row, "line 5") != ground(row, "changed")
    assert ground(row, "line 5") == ground(row, "+ line")
    del DARK, _xterm
    # Ctrl-O shows the change with the lines around it, as the app's opened diff.
    conversation.toggle_steps()
    opened = stripped(conversation)
    step = opened.index("  ● Edited calc.py +3 −2")
    assert opened[step + 1 : step + 5] == [
        "           ⋯ 1 unchanged line",
        "      2  2   line 2",
        "      3  3   line 3",
        "      4  4   line 4",
    ]
    assert opened[step + 12] == "      9 10   line 9"
    conversation.toggle_steps()
    many = [f"row {n}" for n in range(1, 60)]
    finish(presenter, "n", edit_summary([], many, "new.txt", "Write"), tool="write")
    rows = stripped(conversation)
    step = rows.index("  ● Wrote new.txt +59 −0")
    # A new file shows its first lines.
    assert rows[step + 1 : step + 3] == ["    ▎    1 + row 1", "    ▎    2 + row 2"]
    assert rows[step + 7] == "    Show 53 more lines · click or Ctrl + letter O"
    conversation.toggle_steps()
    rows = stripped(conversation)
    step = rows.index("  ● Wrote new.txt +59 −0")
    assert rows[step + 20] == "    ▎   20 + row 20"
    assert rows[step + 59] == "    ▎   59 + row 59"
    assert rows[step + 60] == "    Fold diff · click or Ctrl + letter O"


def test_a_small_change_shows_one_line_before_and_one_after_it(monkeypatch):
    presenter, conversation = screen_presenter(monkeypatch)
    after = BEFORE[:9] + ["line 10 changed"] + BEFORE[10:]
    finish(presenter, "e", edit_summary(BEFORE, after))
    rows = stripped(conversation)
    step = rows.index("  ● Edited calc.py +1 −1")
    assert rows[step + 1 : step + 6] == [
        "      9  9   line 9",
        "    ▎10    − line 10",
        "    ▎   10 + line 10 changed",
        "     11 11   line 11",
        "    Show 4 more lines · click or Ctrl + letter O",
    ]


def test_an_edit_the_question_just_showed_keeps_only_its_counts(monkeypatch):
    presenter, conversation = screen_presenter(monkeypatch)
    summary = edit_summary(BEFORE, AFTER)
    request = {
        "id": "q1",
        "action": {
            "call": {"id": "e", "name": "edit", "arguments": {"path": "calc.py"}},
            "summary": summary,
            "targets": [{"path": "calc.py", "access": "modify"}],
        },
    }
    presenter.event({"type": "approval_requested", "request": request})
    presenter.event(
        {"type": "approval_resolved", "request_id": "q1", "response": {"decision": "approve"}}
    )
    finish(presenter, "e", summary)
    rows = stripped(conversation)
    step = rows.index("  ● Edited calc.py +3 −2")
    assert rows[step + 1 :] in ([], [""]), rows[step:]
    # Show in chat reopens the recorded diff even after the approval box is gone.
    line = next(line for line in conversation.lines if hasattr(line, "steps"))
    assert conversation.show_line(line)
    assert "    ▎    7 + added line" in stripped(conversation)
    assert conversation.toggle_steps() is False
    # The next change, not asked about, shows its rows again.
    finish(presenter, "f", edit_summary(BEFORE, AFTER))
    rows = stripped(conversation)
    assert rows[rows.index("  ● Edited calc.py +3 −2", step + 1) + 1] == "      4  4   line 4"


def test_the_end_of_task_line_names_the_changed_files_and_their_lines(monkeypatch):
    presenter, conversation = screen_presenter(monkeypatch)
    finish(presenter, "e", edit_summary(BEFORE, AFTER))
    finish(presenter, "w", edit_summary([], ["one", "two"], "new.txt", "Write"), tool="write")
    report = {"stop": "completed", "changed_files": ["/w/calc.py", "/w/new.txt"]}
    presenter.finish_task(report, 3)
    rows = [row.strip() for row in drawn(conversation, 80) if row.strip()]
    assert rows[-1] == "✓ done · 2 files edited +5 −2 · /details changes shows them · 3s"


AUTO_EDIT_DRIVER = r"""
import sys
from pathlib import Path
import gearfifth.cli as cli
from gearfifth.providers.scripted import ScriptedProvider, text_reply, tool_reply
Path("calc.py").write_text("".join(f"line {n}\n" for n in range(1, 21)))
new = "line 5 changed\nline 6 changed\nadded line\n"
cli.create_provider = lambda *a, **kw: ScriptedProvider([
    tool_reply("r", "read", {"path": "calc.py"}),
    tool_reply("e", "edit", {"path": "calc.py", "old": "line 5\nline 6\n", "new": new}),
    text_reply("EDIT_TASK_FINISHED"),
])
sys.argv = ["gearfifth", "--mode", "build", "--auto", "--model", "fixture"]
cli.main()
"""


def test_the_terminal_shows_an_edits_change_and_ctrl_o_shows_all_of_it(tmp_path):
    client = PtyClient(tmp_path, driver=AUTO_EDIT_DRIVER)
    try:
        client.until("Tab mode")
        client.send("Fix the lines\r")
        client.until_condition(lambda: "EDIT_TASK_FINISHED" in displayed(client))
        rows = [row.rstrip() for row in client.screen()]
        step = next(i for i, row in enumerate(rows) if row.strip() == "● Edited calc.py +3 −2")
        assert rows[step + 1 : step + 8] == [
            "      4  4   line 4",
            "    ▎ 5    − line 5",
            "    ▎ 6    − line 6",
            "    ▎    5 + line 5 changed",
            "    ▎    6 + line 6 changed",
            "    ▎    7 + added line",
            "    Show 5 more lines · click or Ctrl + letter O",
        ]
        assert "1 file edited +3 −2 · /details changes shows them" in displayed(client)
        client.send("\x0f")  # Ctrl-O: the full context again
        client.until_condition(lambda: "      9 10   line 9" in displayed(client))
        assert "Fold diff · click or Ctrl + letter O" in displayed(client)
        client.send("/quit\r")
        client.until("Saved.")
        assert client.wait() == 0
    finally:
        client.close()


PLATFORMER_WRITE_DRIVER = r"""
import sys
from pathlib import Path
import gearfifth.cli as cli
from gearfifth.providers.scripted import ScriptedProvider, text_reply, tool_reply
Path("platformer_game").mkdir()
game = "import sys\n\n# Simple text-based platformer\nplayer = 'P'\nplatform = 'X'\n\n"
game += "".join(f"# platformer line {n}\n" for n in range(7, 44))
other = "".join(f"other line {n}\n" for n in range(1, 10))
cli.create_provider = lambda *a, **kw: ScriptedProvider([
    tool_reply("game", "write", {"path": "platformer_game/platformer.py", "content": game}),
    tool_reply("other", "write", {"path": "other.txt", "content": other}),
    text_reply("WRITES_FINISHED"),
    tool_reply("confirm", "write", {"path": "pending.txt", "content": "write after approval"}),
    text_reply("SECOND_TASK_FINISHED"),
])
sys.argv = ["gearfifth", "--mode", "build", "--auto", "--model", "fixture"]
cli.main()
"""


@pytest.mark.parametrize("plain", ["", "no_color"])
def test_a_43_line_write_opens_with_a_click_and_ctrl_o_from_either_pane(tmp_path, plain):
    from test_terminal_copy import click, find, press, release

    client = PtyClient(tmp_path, plain, driver=PLATFORMER_WRITE_DRIVER)
    try:
        client.resize(145, 64)
        client.until("Tab mode")
        client.send("Write the platformer\r")
        client.until_condition(lambda: "WRITES_FINISHED" in displayed(client))
        first, second = "Show 37 more lines", "Show 3 more lines"
        assert first in displayed(client) and second in displayed(client)
        last = "43 + # platformer line 43"
        client.send("draft 0")
        client.until_condition(lambda: "draft 0" in message_line(client.screen()))
        client.send("\x1bOR")  # F3 gives the Activity panel the keyboard.
        client.until_condition(lambda: "Esc back" in displayed(client))
        # A release on another cell is not a click, even without a motion report.
        x, y = find(client, first)
        client.send(press(x + 4, y) + release(x + 9, y))
        client.send("\x0f")
        client.until_condition(
            lambda: last in displayed(client) and "9 + other line 9" in displayed(client)
        )
        client.send("\x0f")
        client.until_condition(lambda: first in displayed(client) and second in displayed(client))
        # A click opens only the chosen change and a second click folds it in place.
        client.send(click(*find(client, first)))
        client.until_condition(lambda: last in displayed(client))
        assert second in displayed(client) and "9 + other line 9" not in displayed(client)
        client.send(click(*find(client, "Fold diff")))
        client.until_condition(lambda: first in displayed(client) and last not in displayed(client))
        client.send("\x1bOR")
        client.until_condition(lambda: "Esc back" not in displayed(client))
        client.send("\x0f")
        client.until_condition(lambda: last in displayed(client))
        assert "draft 0" in message_line(client.screen())
        # On a shorter screen every new line is reachable by paging the conversation.
        client.resize(132, 25)
        client.until_condition(lambda: len(client.screen()) == 25)
        client.send("\x1b[1;5F")  # Ctrl-End
        client.until_condition(lambda: "● WRITES_FINISHED" in displayed(client))
        seen = set()
        for _ in range(6):
            rows = client.screen()
            seen.update(int(n) for n in re.findall(r"\+ # platformer line (\d+)", "\n".join(rows)))
            if 7 in seen:
                break
            client.send("\x1b[5~")  # Page Up
            client.until_condition(lambda: client.screen()[:5] != rows[:5])
        assert seen == set(range(7, 44))
        client.send("\x03/quit\r")
        client.until("Saved.")
        assert client.wait() == 0
    finally:
        client.close()


def test_a_fold_control_cannot_change_a_pending_approval(tmp_path):
    from test_terminal_copy import click, find

    client = PtyClient(tmp_path, driver=PLATFORMER_WRITE_DRIVER)
    try:
        client.resize(145, 64)
        client.until("Tab mode")
        client.send("Write the platformer\r")
        client.until_condition(lambda: "WRITES_FINISHED" in displayed(client))
        client.send("/ask\r")
        client.until_condition(lambda: status_row(client).lstrip().startswith("ask"))
        client.send("Write the next file\r")
        box_open(client, "Create pending.txt?")
        first = "Show 37 more lines"
        client.send(click(*find(client, first)) + b"\x0f")
        client.send("\x1b[B")
        box_open(client, "Create pending.txt?", "❯ 2. Yes")
        assert first in displayed(client) and "Fold diff" not in displayed(client)
        assert not (client.project / "pending.txt").exists()
        decline(client)
        client.until_condition(lambda: "SECOND_TASK_FINISHED" in displayed(client))
        client.send("/quit\r")
        client.until("Saved.")
        assert client.wait() == 0
    finally:
        client.close()


def test_show_in_chat_reads_a_resumed_write_after_the_file_has_changed(tmp_path):
    from test_terminal_copy import click

    driver = PLATFORMER_WRITE_DRIVER.replace(".mkdir()", ".mkdir(exist_ok=True)")
    saved = driver.replace('"fixture"]', '"fixture", "Write a platformer"]')
    resumed = driver.replace('"fixture"]', '"fixture", "--continue"]')
    script = (
        "import subprocess, sys\nfrom pathlib import Path\n"
        f"subprocess.run([sys.executable, '-c', {saved!r}], check=True, stdin=subprocess.DEVNULL, "
        "stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n"
        'Path("platformer_game/platformer.py").write_text("UNRELATED_CURRENT_CONTENT")\n' + resumed
    )
    client = PtyClient(tmp_path, driver=script)
    try:
        client.resize(145, 36)
        client.until("Resumed session")

        def panel_cell(*words):
            for y, row in enumerate(client.screen()):
                right = row[-42:]
                if all(word in right for word in words):
                    return len(row) - 42 + right.index(words[0]), y
            return None

        client.until_condition(lambda: panel_cell("Wrote", "platformer.py"))
        client.send("draft 0")
        client.until_condition(lambda: "draft 0" in message_line(client.screen()))
        client.send(click(*panel_cell("Wrote", "platformer.py")))
        client.until_condition(lambda: panel_cell("Show in chat"))
        client.send(click(*panel_cell("Show in chat")))
        client.until_condition(lambda: "Saved tool evidence" in displayed(client))
        assert "Esc back" not in displayed(client)
        client.send("\x1b[6~")
        client.until_condition(lambda: "# platformer line 43" in displayed(client))
        assert "draft 0" in message_line(client.screen())
        assert "UNRELATED_CURRENT_CONTENT" not in displayed(client)
        assert (
            client.project / "platformer_game/platformer.py"
        ).read_text() == "UNRELATED_CURRENT_CONTENT"
        client.send("\x03/quit\r")
        client.until("Saved.")
        assert client.wait() == 0
    finally:
        client.close()


async def test_a_saved_jump_uses_its_result_seq_and_ignores_a_session_switch():
    import asyncio

    from test_terminal_panel import ALL, Controls, Result, panel_for

    from gearfifth.terminal_screen import FittedLine

    work = asyncio.get_running_loop().create_future()
    controls = Controls()
    requested, records = [], []

    def step_details(seq):
        requested.append(seq)
        return work

    controls.step_details = step_details
    panel, *_ = panel_for(ALL["mid_work"], controls=controls)
    panel.conversation.show_record = records.append
    panel.enter()
    panel.lines["reused"] = "a later task's line"
    panel.act(("jump", ("reused",), 12))
    assert requested == [12] and not panel.conversation.shown
    panel.controls = Controls()
    work.set_result(Result(True, value={"session_id": "previous"}))
    await asyncio.sleep(0)
    assert not records and not panel.conversation.shown and panel.browsing()
    older = FittedLine(lambda columns: "older", [])
    panel.result_lines[12] = older
    panel.act(("jump", ("reused",), 12))
    assert panel.conversation.shown[-1] is older and not panel.browsing()


def test_a_saved_step_preserves_streaming_output_and_labels_the_recorded_action_limit():
    from gearfifth.details import ACTION_CHARACTERS

    conversation = Conversation(lambda: None)
    conversation.write("Earlier live text\n", None)
    conversation.set_partial("streaming")
    live = conversation.lines[-1]
    page = {
        "notice": "Saved tool evidence",
        "record": {
            "event_seq": 12,
            "call_id": "w",
            "tool": "write",
            "status": "success",
            "bytes": 0,
            "capture_truncated": False,
        },
        "action": "x" * (ACTION_CHARACTERS - 1) + "…",
        "text": "",
        "offset": 0,
        "next_offset": None,
    }
    conversation.show_record(page)
    assert any("4,096-character limit" in line for line in drawn(conversation, 100))
    assert conversation.lines[-1] is live
    conversation.set_partial("streaming continued")
    conversation.show_record({**page, "action": "An earlier saved step"})
    lines = drawn(conversation, 100)
    assert sum("Saved tool evidence" in line for line in lines) == 1
    assert lines[-2:] == ["Earlier live text", "streaming continued"]
    conversation.clear_record()
    assert drawn(conversation, 100) == ["Earlier live text", "streaming continued"]


# The box of an edit, its cells' styles saved beside their characters.
STYLE_CAPTURE = r"""
import json
import re
from pathlib import Path
from prompt_toolkit.renderer import Renderer
drawn = Renderer.render
def styles(self, *args, **kwargs):
    drawn(self, *args, **kwargs)
    screen = self._last_screen
    if screen:
        size = self.output.get_size()
        rows = [[screen.data_buffer[y][x].style for x in range(size.columns)] for y in range(size.rows)]
        Path("styles.partial").write_text(json.dumps(rows))
        Path("styles.partial").replace("styles.json")
Renderer.render = styles
"""
MARKED_EDIT_DRIVER = STYLE_CAPTURE + EDIT_DRIVER.replace(
    'write_text("broken")', 'write_text("total = a - b\\n")'
).replace('"old": "broken", "new": "fixed"', '"old": "a - b", "new": "a + b"')


def test_the_approval_box_marks_the_changed_words_of_an_edit(tmp_path):
    client = PtyClient(tmp_path, driver=MARKED_EDIT_DRIVER)
    try:
        client.until("Tab mode")
        client.send("Fix the sum\r")
        box_open(client, "Make this change to value.txt?")
        rows = client.screen()
        styles = json.loads((client.project / "styles.json").read_text())
        y = next(i for i, row in enumerate(rows) if "1 + total = a + b" in row)
        x = rows[y].index("1 + total = a + b") + len("1 + total = a ")

        def ground(cell):
            return next((word for word in cell.split() if word.startswith("bg:")), "")

        # The row on its band, the changed word on a stronger one, as the steps draw it;
        # the diff's header row names the file and its counts.
        assert ground(styles[y][x]) and ground(styles[y][x - 2])
        assert ground(styles[y][x]) != ground(styles[y][x - 2]), (styles[y][x], styles[y][x - 2])
        assert any("value.txt" in row and "+1 −1" in row for row in rows)
        decline(client)
        client.until_condition(lambda: "EDIT_TASK_FINISHED" in displayed(client))
        client.send("/quit\r")
        client.until("Saved.")
        assert client.wait() == 0
    finally:
        client.close()


@pytest.mark.parametrize("typing", [False, True], ids=["one-shot", "session"])
@pytest.mark.parametrize("decorated", [False, True], ids=["plain", "terminal"])
def test_plain_output_and_one_shot_runs_show_an_edits_change_too(monkeypatch, decorated, typing):
    import io
    import re

    from gearfifth.presentation import Presenter

    class Out(io.StringIO):
        def isatty(self):
            return decorated

    monkeypatch.setenv("TERM", "xterm-256color")
    monkeypatch.delenv("NO_COLOR", raising=False)
    monkeypatch.setattr("gearfifth.presentation.terminal_columns", lambda output: 80)
    output = Out()
    presenter = Presenter(output=output)
    # Whether /details can still be typed: not after a task given on the command line.
    presenter.typing = typing
    many = BEFORE[:2] + [f"new {n}" for n in range(30)] + BEFORE[2:]
    finish(presenter, "e", edit_summary(BEFORE, many))
    presenter.finish_task({"stop": "completed", "changed_files": ["/w/calc.py"]}, 3)
    shown = output.getvalue()
    lines = [
        line.rstrip() for line in re.sub(r"\x1b\[[0-9;]*m", "", shown).splitlines() if line.strip()
    ]
    first = lines.index("  ↳ Edit calc.py (+30 −0)" if decorated else "  › Edit calc.py (+30 −0)")
    # A bounded preview, drawn as the full-screen steps draw it (with the
    # edge column where colour is on, plain - and + markers where it is off), nothing
    # to expand, and /details only where it can still be typed.
    edge, sign = (" ", "+") if decorated else ("", "+")
    added = "▎" if decorated else ""
    assert lines[first + 1 : first + 4] == [
        f"    {edge} 1  1   line 1",
        f"    {edge} 2  2   line 2",
        f"    {added}    3 {sign} new 0",
    ]
    assert lines[first + 20] == f"    {added}   20 {sign} new 17"
    more = " (/details changes shows all)" if typing else ""
    assert lines[first + 21] == ("             " if decorated else "            ") + (
        "… +15 lines" + more
    )
    assert ("/details changes shows them" in lines[-1]) is typing and "+30 −0" in lines[-1]
    assert ("\x1b[" in shown) is decorated and "--- calc.py" not in shown and "@@" not in shown


# The cells of the screen with the colours the terminal draws them in.
COLOR_CAPTURE = r"""
import json, os
from pathlib import Path
from prompt_toolkit.renderer import Renderer
os.environ["COLORFGBG"] = "0;15"  # a light terminal says so
_drawn = Renderer.render
def _colours(self, *args, **kwargs):
    _drawn(self, *args, **kwargs)
    screen = self._last_screen
    if screen:
        size = self.output.get_size()
        rows = [
            [self.style.get_attrs_for_style_str(screen.data_buffer[y][x].style).color or ""
             for x in range(size.columns)]
            for y in range(size.rows)
        ]
        Path("colours.partial").write_text(json.dumps(rows))
        Path("colours.partial").replace("colours.json")
Renderer.render = _colours
"""


def test_on_a_light_terminal_the_question_its_title_and_the_chosen_answer_are_readable(
    tmp_path,
):
    import time

    from test_terminal_style import LIGHT_GROUNDS, contrast

    client = PtyClient(tmp_path, driver=COLOR_CAPTURE + EDIT_DRIVER)
    try:
        client.until("Tab mode")
        client.send("Fix the value\r")
        box_open(client, "Make this change to value.txt?")
        time.sleep(0.3)
        rows = client.screen()
        colours = json.loads((client.project / "colours.json").read_text())
        for text in ("Change a file", "Make this change to value.txt?", "1. Yes", "3. No"):
            y = next(i for i, row in enumerate(rows) if text in row)
            x = rows[y].index(text)
            color = "#" + colours[y][x].lstrip("#")
            assert colours[y][x], (text, "drawn in the terminal's own colour")
            for ground in LIGHT_GROUNDS:
                assert contrast(color, ground) >= 4.5, (text, color, ground)
        decline(client)
        client.until_condition(lambda: "EDIT_TASK_FINISHED" in displayed(client))
        client.send("/quit\r")
        client.until("Saved.")
        assert client.wait() == 0
    finally:
        client.close()


# The conversation beside the activity panel: narrower than the terminal.

WIDE_TABLE = "| name | what it holds | owner | state |\n|---|---|---|---|\n" + "".join(
    f"| row{n} | {'a long cell of plain words ' * 2}| someone{n} | open |\n" for n in range(3)
)
LONG_CODE = "result = compute(" + ", ".join(f"argument_{n}" for n in range(12)) + ")"
LONG_PATH = "src/" + "/".join(f"folder{n}" for n in range(12)) + "/module.py"


def conversation_beside(monkeypatch, columns, provider, width=78):
    """A short task's conversation in a terminal of ``columns`` whose
    conversation_columns provider is ``provider``: the rows the presenter laid out
    itself (each stored line's text, before the screen draws it), and the rows drawn
    ``width`` columns wide."""
    from gearfifth.terminal_screen import FittedLine
    from gearfifth.terminal_style import set_conversation_columns

    presenter, conversation = screen_presenter(monkeypatch, columns)
    set_conversation_columns(provider)
    try:
        prose = " ".join(f"word{n:03d}" for n in range(40))
        reply = f"{prose}\n\n{WIDE_TABLE}\n```python\n{LONG_CODE}\n```\n"
        presenter.event({"type": "assistant_delta", "text": reply})
        presenter.flush_stream()
        finish(presenter, "e", edit_summary(BEFORE, AFTER))
        finish(presenter, "r", f"Read {LONG_PATH}", tool="read")
        presenter.finish_task({"stop": "completed", "changed_files": ["/w/calc.py"]}, 3)
        laid = [
            row
            for line in conversation.lines
            if isinstance(line, FittedLine)
            for row in re.sub(r"\x1b\[[0-9;]*m", "", "".join(part[1] for part in line)).split("\n")
        ]
        return laid, drawn(conversation, width)
    finally:
        set_conversation_columns(None)


def test_the_conversation_beside_the_panel_is_laid_out_for_its_own_width(monkeypatch):
    """A provider of 78 columns in a 120-column terminal: the reply's prose, a wide
    table, a long code line, a step with its diff, a long path in a step's title and the
    line that ends the task are laid out for 78 columns by the presenter itself, and
    drawn as a 78-column terminal draws them."""
    laid, beside = conversation_beside(monkeypatch, 120, lambda: 78)
    alone_laid, alone = conversation_beside(monkeypatch, 78, None)
    assert laid == alone_laid and beside == alone
    # Only a table too wide for 78 columns keeps rows longer: its cells in order, which
    # the screen wraps, as in a 78-column terminal.
    assert all(get_cwidth(row.rstrip()) <= 78 or " │ " in row for row in laid), laid
    assert all(get_cwidth(row.rstrip()) <= 78 for row in beside), beside
    assert any("module.py" in row for row in beside) and any("│" in row for row in beside)
    assert any("✓ done" in row for row in beside)


def test_without_a_provider_the_conversation_is_as_wide_as_the_terminal(monkeypatch):
    from gearfifth.terminal_style import conversation_columns, set_conversation_columns

    laid, _ = conversation_beside(monkeypatch, 120, None, width=120)
    assert max(get_cwidth(row.rstrip()) for row in laid) > 78
    set_conversation_columns(lambda: 78)
    try:
        assert conversation_columns(None, lambda output: 120) == 78
    finally:
        set_conversation_columns(None)
    assert conversation_columns(None, lambda output: 120) == 120
