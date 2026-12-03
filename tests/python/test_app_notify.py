"""System notifications: a task that ends or a question that waits while the window
is not in front is said in one plain line; clicking it brings the window back on
that session. The system call is a stand-in: nothing is shown on any screen."""

import os

import pytest
from test_app_controller import App

from gearfifth.app.view_model import Attention

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
pytest.importorskip("PySide6.QtWebEngineWidgets")
from app_qt import dispose, web_window  # noqa: E402


class Shown:
    """Stands in for the system's notifications."""

    def __init__(self):
        self.lines, self.clicks, self.withdrawn = [], [], 0

    def show(self, line, clicked):
        self.lines.append(line)
        self.clicks.append(clicked)
        return True

    def withdraw(self):
        self.withdrawn += 1


def attention_of(app):
    said = []
    app.view.listen(lambda name, item: said.append(item.text) if name == "attention" else None)
    return said


def test_the_controller_calls_for_attention_when_a_task_ends_or_a_question_waits():
    app = App("long_task")
    said = attention_of(app)
    app.start()
    assert said == []
    app.type("Make the parser handle blank lines and add tests for empty input")
    assert said == ["Gear Fifth is waiting for your answer"]
    while app.controller.approval is not None:
        app.controller.answer(app.controller.approval, "once")
        app.loop.run()
    assert said[-1] == "Task finished in project"
    assert said.count("Gear Fifth is waiting for your answer") == 3


def test_a_task_the_person_stopped_says_nothing():
    app = App("long_task")
    said = attention_of(app)
    app.start()
    app.type("Make the parser handle blank lines and add tests for empty input")
    app.controller.stopping = True  # the person pressed Stop
    app.controller._finished({"stop": "cancelled"})
    assert not [line for line in said if line.startswith("Task")]


def test_a_failed_task_says_so():
    app = App("long_task")
    said = attention_of(app)
    app.start()
    app.controller._finished({"stop": "provider_error"})
    assert said[-1] == "Task failed in project"


def test_the_window_notifies_only_when_it_is_not_in_front_and_a_click_brings_it_back():
    window, _clients = web_window("edit_approved")
    try:
        shown = Shown()
        window.notifier = shown
        front = {"value": True}
        window.in_front = lambda: front["value"]
        window.view.call_attention("Task finished in project", "s1")
        assert shown.lines == []  # in front: nothing
        front["value"] = False
        window.view.call_attention("Task finished in project", "s1")
        window.view.call_attention("Gear Fifth is waiting for your answer", "s1")
        assert shown.lines == ["Task finished in project", "Gear Fifth is waiting for your answer"]
        opened, raised = [], []
        window.open_session = opened.append
        window.raise_ = lambda: raised.append(True)
        window.view.current_session = "s1"
        shown.clicks[0]()
        assert raised and opened == []  # the same session: only brought to the front
        window.view.current_session = "s2"
        shown.clicks[1]()
        assert opened == ["s1"]  # another session open now: back on the one that asked
    finally:
        dispose(window)


def test_the_window_withdraws_its_notification_when_it_comes_to_the_front():
    from PySide6.QtCore import QEvent

    window, _clients = web_window("edit_approved")
    try:
        shown = Shown()
        window.notifier = shown
        window.in_front = lambda: True
        window.changeEvent(QEvent(QEvent.Type.ActivationChange))
        assert shown.withdrawn == 1
        assert isinstance(Attention("x"), Attention)
        # Drawn offscreen, the real notifier shows nothing anywhere.
        from gearfifth.app.notify import Notifier

        real = Notifier()
        assert not real.available() and real.show("Task finished in project", lambda: None) is False
    finally:
        dispose(window)


def test_the_notification_shows_the_app_s_own_icon():
    from gearfifth.app import icon, notify

    # One source: the icon the Dock and the windows show.
    assert notify.app_icon is icon.app_icon
