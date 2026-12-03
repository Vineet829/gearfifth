"""A slash command typed while a task runs is never sent to the model as a correction.

commands.DURING_TASK says what each command does then: /to updates its worker at once;
/ask, /auto, /model, /connect and /docs switch nothing and keep the draft; /undo says
to press Esc first; every other command runs when the task ends. A first word that
only looks like a command, such as a pasted /usr/bin/python, is a correction.
"""

import json
import time

import pytest
from test_terminal_interactive import PtyClient, message_box
from test_terminal_panel_screen import click

from gearfifth.commands import COMMANDS

# The task waits until the file release exists; every correction the session sends is
# logged, so a test can tell what reached the model.
WAITING = r"""
import asyncio
import json
import sys
from pathlib import Path
import gearfifth.cli as cli

present = cli.Presenter.event
def event(self, packet):
    present(self, packet)
    kind = packet.get("kind", {})
    if kind.get("type") == "user_steering":
        with Path("corrections.jsonl").open("a") as log:
            log.write(json.dumps(kind, default=str) + "\n")
cli.Presenter.event = event

# Every command the session runs, and whether the task had been released by then.
from gearfifth.commands import SessionCommands
run_command = SessionCommands.run
async def logged_run(self, text):
    with Path("ran.jsonl").open("a") as log:
        log.write(json.dumps({"text": text, "after": Path("release").exists()}) + "\n")
    result = await run_command(self, text)
    Path("last-finished").write_text(text)
    return result
SessionCommands.run = logged_run

class Provider:
    def info(self):
        return {"provider": "offline", "model": "during-test"}
    def capabilities(self):
        return {"tool_calls": True, "context_window": 100000}
    async def stream(self, request, cancel=None):
        with Path("requests.jsonl").open("a") as log:
            log.write(json.dumps(request["messages"], default=str) + "\n")
        if "wait" in str(request["messages"][-1]):
            yield {"type": "text_delta", "text": "TASK_WAITING\n"}
            while not Path("release").exists() and not cancel.is_set():
                await asyncio.sleep(0.02)
        Path("ended").touch()
        yield {"type": "text_delta", "text": "Released and ended.\n"}
        yield {"type": "done", "stop": {"kind": "end_turn"}}

cli.create_provider = lambda *args, **kwargs: Provider()
sys.argv = ["gearfifth", "--mode", "plan", "--model", "during-test"]
cli.main()
"""


def test_every_command_has_one_decision_and_none_is_a_correction():
    from gearfifth.commands import DURING_TASK
    from gearfifth.terminal import command_during_task

    for name in COMMANDS:
        for text in (name, f"{name} some words here"):
            decision, line = command_during_task(text)
            expected = DURING_TASK.get(name, "after")
            if name == "/to" and text == name:
                expected = "refuse"  # /to needs a worker and a message
            assert decision == expected, (text, decision)
            assert decision != "correction" and (line or decision == "now"), text
    # A key is a command or a command and its first word, such as /undo list.
    assert {key.split()[0] for key in DURING_TASK} <= set(COMMANDS)
    assert command_during_task("/undo list")[0] == "after"  # it only shows the list
    # /resume would leave the session whose task is running.
    assert command_during_task("/resume") == (
        "refuse",
        "/resume cannot be used while a task runs: press Esc to stop it first.",
    )
    assert command_during_task("/undo 2")[0] == "refuse"
    # /docs asks its own question before it makes an index: queued, it would hold every
    # command typed after it, so it is not run later; the draft stays.
    assert command_during_task("/docs") == (
        "switch",
        "/docs cannot be used now: a task is running; use it when the task ends.",
    )


def test_a_removed_command_typed_during_a_task_says_where_its_job_went():
    """Typed anywhere, a removed name says in one line where its job is now; during a
    task it is not sent and the draft stays, as an unknown word's is."""
    from gearfifth.commands import MOVED
    from gearfifth.terminal import command_during_task

    for name, line in MOVED.items():
        assert command_during_task(name) == ("unknown", line)
    assert command_during_task("/report") == (
        "unknown",
        "/report is now /details: it shows what the last task did.",
    )


@pytest.mark.parametrize(
    "text, decision",
    [
        ("/usr/bin/python is the wrong interpreter", "correction"),
        ("/tmp holds the build output", "correction"),  # a path that exists
        ("/qiut", "unknown"),
        ("/memory add\nUse metric units", "correction"),  # several lines are text
        ("use metric units", "correction"),
        ("  /status  ", "after"),
    ],
)
def test_text_that_only_looks_like_a_command(text, decision):
    from gearfifth.terminal import command_during_task

    assert command_during_task(text)[0] == decision


def ran(client):
    log = client.project / "ran.jsonl"
    return [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []


def corrections(client):
    log = client.project / "corrections.jsonl"
    return [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []


def start_waiting_task(client):
    client.until("plan › ")
    client.send("wait for the release\r")
    client.until("TASK_WAITING")


def typed(client, text):
    before = len(client.output)
    client.send(text + "\r")
    return before


@pytest.mark.parametrize("plain", ["", "dumb"])
def test_commands_typed_during_a_task_run_after_it_and_reach_no_model(tmp_path, plain):
    client = PtyClient(tmp_path, plain, driver=WAITING)
    try:
        start_waiting_task(client)
        # The commands of B7-5: none may become a correction.
        for text in ("/memory add Use metric units", "/mode build", "/status"):
            typed(client, text)
            client.until(f"{text.split()[0]} runs when the task ends")
        typed(client, "/undo")
        client.until("/undo cannot be used while a task runs: press Esc to stop it first.")
        client.send("\x15")  # Ctrl-U: the refused draft stays until removed
        typed(client, "/qiut")
        client.until("Unknown command /qiut; it was not sent.")
        client.send("\x15")
        time.sleep(0.5)
        assert corrections(client) == []
        (client.project / "release").touch()
        client.until_condition((client.project / "ended").exists)
        # After the task, the queued commands run in order.
        client.until("model calls/task")  # /status
        client.until("build › ")  # /mode build
        memory = list((client.home / ".gearfifth/memory").glob("*/memory.json"))
        assert memory and "Use metric units" in memory[0].read_text()
        assert corrections(client) == []
        client.send("/quit\r")
        client.until("Saved. Continue with:")
        assert client.wait(timeout=10) == 0
    finally:
        client.close()


@pytest.mark.parametrize("plain", ["", "dumb"])
def test_a_pasted_path_during_a_task_is_a_correction(tmp_path, plain):
    client = PtyClient(tmp_path, plain, driver=WAITING)
    try:
        start_waiting_task(client)
        typed(client, "/usr/bin/python is the wrong interpreter")
        client.until_condition(lambda: corrections(client))
        assert "/usr/bin/python is the wrong interpreter" in json.dumps(corrections(client))
        (client.project / "release").touch()
        client.until_condition((client.project / "ended").exists)
        client.send("/quit\r")
        client.until("Saved. Continue with:")
        assert client.wait(timeout=10) == 0
    finally:
        client.close()


@pytest.mark.parametrize("plain", ["", "dumb"])
def test_quit_typed_during_a_task_quits_when_it_ends(tmp_path, plain):
    client = PtyClient(tmp_path, plain, driver=WAITING)
    try:
        start_waiting_task(client)
        typed(client, "/quit")
        client.until("/quit runs when the task ends")
        time.sleep(0.5)
        assert client.process.poll() is None
        (client.project / "release").touch()
        client.until("Saved. Continue with:")
        assert client.wait(timeout=10) == 0
        requests = (client.project / "requests.jsonl").read_text().splitlines()
        assert len(requests) == 1, "/quit started another model request"
        assert corrections(client) == []
    finally:
        client.close()


# Each command, typed during one task. Commands that switch or open lists keep their
# draft; Ctrl-U removes it before the next one. /quit is tested above.
EVERY = [name for name in COMMANDS if name != "/quit"]


def test_every_command_typed_during_a_task_does_what_the_table_says(tmp_path):
    from gearfifth.terminal import command_during_task

    client = PtyClient(tmp_path, driver=WAITING)
    try:
        start_waiting_task(client)
        queued = []
        for name in EVERY:
            text = "/to builder check the tests" if name == "/to" else name
            decision, line = command_during_task(text)
            typed(client, text)
            if decision == "now":
                # /to goes to its worker; without a team that is refused, and the draft
                # comes back.
                time.sleep(1)
                client.send("\x15")
                continue
            client.until(line[:40])
            if decision == "after":
                queued.append(name)
            else:
                client.send("\x15")
        time.sleep(0.5)
        sent = json.dumps(corrections(client))
        for name in EVERY:
            if name != "/to":
                assert f"\\n{name}" not in sent and f'"{name}' not in sent, name
        (client.project / "release").touch()
        client.until_condition((client.project / "ended").exists)
        # The queued commands run after the task, in the order they were typed.
        finished = client.project / "last-finished"
        client.until_condition(lambda: finished.exists() and finished.read_text() == queued[-1])
        assert [row["text"] for row in ran(client)] == queued
        assert all(row["after"] for row in ran(client))
        # The queued /timelines gave the graph the keyboard. Click the prompt to type /quit.
        rows = client.screen()
        box = message_box(rows)
        assert box is not None
        click(client, len(rows[box.message]) // 2, box.message)
        client.until_condition(lambda: any("[ Timelines" in row for row in client.screen()))
        client.send("/quit\r")
        client.until("Saved. Continue with:")
        assert client.wait(timeout=20) == 0
    finally:
        client.close()


def test_a_command_typed_as_what_to_do_instead_is_never_sent():
    """The approval box's last answer: commands.DURING_TASK decides, not the model."""
    from gearfifth.terminal import instead_command

    assert instead_command("use the other file instead") is None
    assert instead_command("/usr/bin/python3 a.py instead") is None  # a path: text
    assert instead_command("/model local/x") == "Not switched: answer the question first."
    assert instead_command("/mcp") == "/mcp cannot be used now: answer the question first."
    assert instead_command("/undo").startswith("/undo cannot be used while a task runs")
    assert instead_command("/qiut").startswith("Unknown command /qiut")
    assert instead_command("/status") == (
        "/status waits until the question is answered; Enter on an empty line declines."
    )
