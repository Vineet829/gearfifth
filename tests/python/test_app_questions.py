"""How an approval question ends in the app when the person does not answer it, and
what a resumed session's unknown outcomes say.

The controller runs against the real ``gearfifth.server`` child process (through
``BackendClient``, a temporary home and project, and a scripted model on
loopback), or against recorded conversations changed by the test. No window.
"""

import json
import queue
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from app_replay import recording
from loopback_models import chat_chunks, served_in_thread
from test_app_controller import App

from gearfifth.app.controller import AppController
from gearfifth.app.view_model import ViewModel
from gearfifth.client import BackendClient
from gearfifth.protocol import resume_notices

SLOW = 30


class Timer:
    def cancel(self):
        pass


class Live:
    """A controller and a runtime child; ``until`` runs the posted packets."""

    def __init__(self, home: Path, project: Path, endpoint: str):
        self.inbox = queue.Queue()
        self.clients: list[BackendClient] = []
        self.view = ViewModel()
        env = {"PATH": "/usr/bin:/bin", "HOME": str(home), "LANG": "C.UTF-8"}

        def start(receive):
            client = BackendClient(receive, env=env)
            self.clients.append(client)
            return client

        options = SimpleNamespace(
            workspace=project,
            session_id=None,
            mode="build",
            provider="openai-compatible",
            model="offline-fixture",
            endpoint=endpoint,
        )
        self.controller = AppController(
            self.view,
            options,
            start_client=start,
            post=self.inbox.put,
            schedule=lambda _seconds, _callback: Timer(),
            home=home,
        )
        self.controller.connect(None)
        assert self.until(lambda: self.controller.ready)

    def until(self, condition, seconds=SLOW) -> bool:
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            try:
                self.inbox.get(timeout=0.05)()
            except queue.Empty:
                pass
            if condition():
                return True
        return False

    def edited(self, project: Path):
        """A task that changes value.txt, approved once; then a change made outside."""
        self.view.draft = "Change value.txt to new"
        assert self.controller.submit()
        assert self.until(lambda: self.controller.approval is not None)
        assert self.controller.answer(self.controller.approval, "once")
        assert self.until(lambda: not self.controller.task_running)
        (project / "value.txt").write_text("changed outside\n")

    def undo_question(self):
        """/undo would discard the change made outside, so it asks first."""
        self.controller.undo()
        assert self.until(lambda: self.controller.approval is not None)
        return self.controller.approval

    def close(self):
        self.controller.close()
        for client in self.clients:
            client.close()
        return [client.process.poll() for client in self.clients]


@pytest.fixture
def live(tmp_path):
    home, project = tmp_path / "home", tmp_path / "project"
    home.mkdir()
    project.mkdir()
    (project / "value.txt").write_text("old\n")
    project = project.resolve()
    replies = [
        chat_chunks(calls=[("read", json.dumps({"path": "value.txt"}))]),
        chat_chunks(
            calls=[("edit", json.dumps({"path": "value.txt", "old": "old\n", "new": "new\n"}))]
        ),
        chat_chunks(text="Done."),
    ]
    routes = {
        ("POST", "/v1/chat/completions"): lambda _seen: (
            200,
            replies.pop(0) if replies else chat_chunks(text="Nothing more."),
        ),
        ("GET", "/v1/models"): lambda _seen: (200, {"object": "list", "data": []}),
    }
    with served_in_thread(routes) as (server,):
        app = Live(home, project, server.url + "/v1")
        try:
            yield app, project
        finally:
            assert None not in app.close(), "a runtime child process was left running"


def settled(app, card) -> bool:
    return card.state == "answered" and not app.controller.busy


def test_a_question_of_the_task_closes_when_the_task_is_stopped(live):
    app, _ = live
    app.view.draft = "Change value.txt to new"
    app.controller.submit()
    assert app.until(lambda: app.controller.approval is not None)
    card = app.controller.approval
    app.controller.stop()
    assert app.until(lambda: settled(app, card) and not app.controller.task_running)
    assert card.answer == "→ not run"
    assert app.controller.approval is None and not app.view.controls.question_open
    assert app.view.controls.can_send


def test_an_undo_question_closes_when_undo_is_stopped_and_cannot_be_answered_after(live):
    app, project = live
    app.edited(project)
    card = app.undo_question()
    assert card.state == "open" and app.view.controls.question_open
    app.controller.stop()
    # The runtime sends approval_closed and no approval_resolved for this question.
    assert app.until(lambda: settled(app, card))
    assert card.answer == "→ not run"
    assert app.controller.approval is None
    controls = app.view.controls
    assert not controls.question_open and controls.can_send
    assert app.view.status.activity == "Ready"
    assert app.view.items[-1].text == "Undo stopped; any restored files remain recorded"
    # An answer to the closed question is not sent.
    sent = len(app.controller.pending)
    assert not app.controller.answer(card, "once")
    assert len(app.controller.pending) == sent and card.answer == "→ not run"
    assert (project / "value.txt").read_text() == "changed outside\n"


@pytest.mark.parametrize(
    ("choice", "words", "result", "content"),
    [
        ("once", "→ Yes", "Restored files: value.txt", "old\n"),
        (
            "deny",
            "→ not run",
            "Undo stopped: nothing was restored, and the later changes were kept",
            "changed outside\n",
        ),
    ],
)
def test_an_answered_undo_question_shows_the_answer(live, choice, words, result, content):
    app, project = live
    app.edited(project)
    card = app.undo_question()
    assert app.controller.answer(card, choice)
    # Taken by the runtime: the reply settles it, as no approval_resolved follows.
    assert app.until(lambda: settled(app, card))
    assert card.answer == words
    assert app.view.items[-1].text == result
    assert (project / "value.txt").read_text() == content


def worker_question():
    """The edit_approved recording as a team worker's question arrives: its answer is
    recorded in the worker's own log, so the parent stream has approval_closed and
    no approval_resolved (server.JsonServer._approval)."""
    steps = recording("edit_approved")
    asked = next(step for step in steps if step["request"]["method"] == "send")
    (packet,) = [packet for packet in asked["packets"] if "approval" in packet]
    question = packet["approval"]
    question["reason"] = "Team subagent w1 (staged copy). " + question["reason"]
    answered = next(step for step in steps if step["request"]["method"] == "approve")
    closed = {"event": {"type": "approval_closed", "request_id": question["request_id"]}}
    answered["packets"] = [
        closed
        if (item.get("event") or {}).get("kind", {}).get("type") == "approval_resolved"
        else item
        for item in answered["packets"]
    ]
    return steps, closed


def test_a_team_workers_question_shows_its_answer_without_approval_resolved():
    steps, _ = worker_question()
    app = App(steps)
    app.start()
    app.type("Change value.txt to new")
    card = app.controller.approval
    assert app.controller.answer(card, "once")
    app.loop.run()
    assert card.state == "answered" and card.answer == "→ Yes"


def test_a_team_workers_question_closed_before_an_answer_is_no_longer_asked():
    steps, closed = worker_question()
    app = App(steps)
    app.start()
    app.type("Change value.txt to new")
    card = app.controller.approval
    # The worker was stopped or its correction withdrew the question.
    app.client.receive(closed)
    app.loop.run()
    assert card.state == "answered" and card.answer == "→ not run"
    assert app.controller.approval is None and not app.view.controls.question_open
    assert app.view.status.activity != "Waiting for your answer"
    assert not app.controller.answer(card, "once")
    assert app.client.sent("approve") == []


def test_a_question_open_when_the_runtime_ends_says_it_was_not_answered():
    app = App("runtime_stopped")
    app.start()
    app.type("Run the slow check")
    card = app.controller.approval
    app.client.stop(-9)
    app.loop.run()
    assert card.state == "answered"
    assert card.answer == "→ not answered: the connection closed"
    assert app.controller.approval is None


def resumed_with_unknown_outcome(**fields):
    """The resume_unknown recording with the open reply's resume_notices, as the
    runtime makes them, and the runtime's reply to acknowledge."""
    steps = recording("resume_unknown")
    (reply,) = [packet for packet in steps[0]["packets"] if "result" in packet]
    reply["result"].update(fields)
    reply["result"]["resume_notices"] = resume_notices(reply["result"])
    steps.append(
        {
            "request": {"method": "acknowledge", "params": {"uncertain": ["call_0"]}},
            "packets": [{"id": "$self", "result": {"acknowledged": ["call_0"], "uncertain": []}}],
        }
    )
    return steps


def test_a_resumed_unknown_outcome_is_shown_in_the_terminals_words_and_acknowledged():
    saved = "/work/home/.gearfifth/sessions/session.partial-1a2b3c4d"
    steps = resumed_with_unknown_outcome(partial_tail_saved_to=saved)
    app = App(steps)
    app.start(steps[0]["request"]["params"]["session_id"])
    lines = [(item.text, item.tone) for item in app.view.items if item.kind == "notice"]
    assert lines[-2:] == [
        ("Action outcome unknown; not run again: Run: sleep 5", "warning"),
        (
            "The last line of the session log was incomplete or damaged; loaded the session"
            f" up to it and saved its bytes to {saved}",
            "warning",
        ),
    ]
    # Sent once the lines are in the conversation, with the outcome's call ID only.
    assert app.client.sent("acknowledge") == [{"uncertain": ["call_0"]}]
    methods = app.client.methods()
    assert methods.index("acknowledge") == methods.index("history") + 1


def test_an_acknowledge_that_fails_says_nothing():
    steps = resumed_with_unknown_outcome()
    steps[-1]["packets"] = [
        {"id": "$self", "error": {"code": "session_closed", "message": "Open a session first"}}
    ]
    app = App(steps)
    app.start(steps[0]["request"]["params"]["session_id"])
    assert app.client.sent("acknowledge") == [{"uncertain": ["call_0"]}]
    assert not any("Open a session first" in getattr(item, "text", "") for item in app.view.items)
    assert app.view.controls.ready


def test_a_resume_without_unknown_outcomes_sends_no_acknowledge():
    app = App("resume")
    app.start(recording("resume")[0]["request"]["params"]["session_id"])
    assert app.client.sent("acknowledge") == []
