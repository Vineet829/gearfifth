"""The desktop file chooser inserts a checked reference into its owning draft."""

import os

import pytest

os.environ["QT_QPA_PLATFORM"] = "offscreen"
pytest.importorskip("PySide6.QtWebEngineWidgets", reason="desktop extras required")

from app_qt import application, dispose, run_js, wait_for, web_window
from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
from PySide6.QtWebEngineCore import QWebEnginePage
from PySide6.QtWidgets import QFileDialog
from test_app_web import click, proxy, ready, typed

AREA = "document.querySelector('.composer textarea')"
ATTACH = ".composer button.attach"


@pytest.fixture
def opened(tmp_path):
    window, clients = web_window(
        "edit_approved", size=(1000, 800), settings_path=tmp_path / "prefs"
    )
    try:
        ready(window)
        clients[-1].silent = True
        workspace = tmp_path / "project"
        workspace.mkdir()
        window.controller.workspace = workspace
        yield window, clients[-1], workspace
    finally:
        dispose(window)
        application().processEvents()


def test_attach_files_works_from_the_keyboard_and_only_adds_references(opened, monkeypatch):
    w, client, workspace = opened
    nested = workspace / "src"
    nested.mkdir()
    files = [nested / "a.py", nested / "b.py"]
    for path in files:
        path.write_text("Contents stay behind the runtime's checked read.")
    opened_dirs = []

    def choose(parent, title, start):
        assert parent is w and title == "Attach files"
        opened_dirs.append(start)
        return [str(path) for path in files], ""

    monkeypatch.setattr(QFileDialog, "getOpenFileNames", choose)
    typed(w, "Compare X")
    assert wait_for(lambda: w.view.draft == "Compare X")
    QTest.keyClick(proxy(w), Qt.Key.Key_Left, Qt.KeyboardModifier.ShiftModifier)
    QTest.keyClick(proxy(w), Qt.Key.Key_Tab)
    assert wait_for(lambda: run_js(w, f"document.activeElement.matches('{ATTACH}')"))
    assert run_js(w, "document.activeElement.getAttribute('aria-label')") == "Attach files"
    QTest.keyClick(proxy(w), Qt.Key.Key_Space)
    assert wait_for(lambda: w.view.draft == "Compare @src/a.py @src/b.py ")
    assert opened_dirs == [str(workspace)] and not client.sent("send")
    assert run_js(w, f"document.activeElement === {AREA}")
    w.page.triggerAction(QWebEnginePage.WebAction.Undo)
    assert wait_for(lambda: w.view.draft == "Compare X")
    w.page.triggerAction(QWebEnginePage.WebAction.Redo)
    assert wait_for(lambda: w.view.draft == "Compare @src/a.py @src/b.py ")
    QTest.keyClick(proxy(w), Qt.Key.Key_Return)
    assert wait_for(lambda: client.sent("send") == [{"text": "Compare @src/a.py @src/b.py"}])


@pytest.mark.parametrize("outcome", ["cancel", "outside", "changed-session", "approval-arrived"])
def test_cancelled_rejected_or_stale_file_choice_preserves_the_draft(opened, monkeypatch, outcome):
    w, client, workspace = opened
    path = (workspace.parent if outcome == "outside" else workspace) / "a.py"
    path.write_text("Private contents")
    opened_picker = []

    def choose(*_):
        opened_picker.append(True)
        if outcome == "changed-session":
            w.controller.session_id = "another-session"
        if outcome == "approval-arrived":
            w.view.set_controls(question_open=True, can_send=False)
        return ([] if outcome == "cancel" else [str(path)]), ""

    monkeypatch.setattr(QFileDialog, "getOpenFileNames", choose)
    typed(w, "An unsent draft")
    assert wait_for(lambda: w.view.draft == "An unsent draft")
    click(w, ATTACH)
    assert wait_for(lambda: len(opened_picker) == 1)
    if outcome == "outside":
        assert wait_for(
            lambda: "inside" in run_js(w, "document.getElementById('toast').textContent")
        )
    if outcome == "approval-arrived":
        assert wait_for(lambda: run_js(w, f"document.querySelector('{ATTACH}').disabled"))
    assert run_js(w, f"{AREA}.value") == w.view.draft == "An unsent draft"
    assert not client.sent("send")
