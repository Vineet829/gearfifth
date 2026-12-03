"""A wrapped draft stays readable while the composer and transcript share the window."""

import json
import os

import pytest

os.environ["QT_QPA_PLATFORM"] = "offscreen"
pytest.importorskip("PySide6.QtWebEngineWidgets", reason="desktop extras required")

from app_qt import application, dispose, run_js, wait_for, web_window
from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
from PySide6.QtWebEngineCore import QWebEnginePage
from PySide6.QtWidgets import QApplication, QFileDialog
from test_app_web import open_empty_plan, proxy, ready, typed

AREA = "document.querySelector('.composer textarea')"


def dimensions(window):
    return json.loads(
        run_js(
            window,
            f"""JSON.stringify((a => ({{
                height: a.clientHeight, content: a.scrollHeight, width: a.clientWidth,
                cap: innerHeight * 0.4, top: a.scrollTop,
                dock: document.getElementById('dock').offsetHeight,
                reserved: parseFloat(getComputedStyle(document.documentElement).getPropertyValue('--dock'))
            }}))({AREA}))""",
        )
    )


@pytest.fixture
def opened(tmp_path):
    window, clients = web_window(
        "edit_approved", size=(1280, 800), zoom=1.2, settings_path=tmp_path / "settings"
    )
    try:
        ready(window)
        yield window, clients[-1]
    finally:
        dispose(window)
        application().processEvents()


def test_both_wrapped_file_references_fit_after_leaving_the_editor(opened, monkeypatch, tmp_path):
    window, client = opened
    files = [tmp_path / "audits" / region / "ledger.csv" for region in ("east", "west")]
    for file in files:
        file.parent.mkdir(parents=True)
        file.write_text("region,budget\n")
    window.controller.workspace = tmp_path
    monkeypatch.setattr(QFileDialog, "getOpenFileNames", lambda *_: ([str(p) for p in files], ""))
    prefix = "Review the release notes before Monday."
    typed(window, prefix)
    assert wait_for(lambda: window.view.draft == prefix)
    initial = dimensions(window)
    QTest.keyClick(proxy(window), Qt.Key.Key_Tab)
    assert wait_for(lambda: run_js(window, "document.activeElement.matches('.composer .attach')"))
    QTest.keyClick(proxy(window), Qt.Key.Key_Space)
    expected = prefix + " @audits/east/ledger.csv @audits/west/ledger.csv "
    assert wait_for(lambda: window.view.draft == expected)
    assert wait_for(lambda: dimensions(window)["height"] > initial["height"])
    run_js(window, AREA + ".blur(); true")
    measured = dimensions(window)
    assert measured["height"] == measured["content"] and measured["top"] == 0
    assert run_js(window, AREA + ".value") == expected and not client.sent("send")


def test_idle_draft_reflows_with_the_work_panel_and_long_drafts_can_scroll(opened):
    window, client = opened
    window.resize(1440, 850)
    draft = "release " * 84
    typed(window, draft)
    assert wait_for(lambda: window.view.draft == draft)
    initial = dimensions(window)
    open_empty_plan(window, client)

    def fits_narrower_panel():
        measured = dimensions(window)
        return (
            measured["width"] < initial["width"]
            and measured["height"] > initial["height"]
            and measured["height"] == measured["content"]
            and measured["reserved"] == measured["dock"] + 24
        )

    assert wait_for(fits_narrower_panel)
    assert window.view.draft == draft and not client.sent("send")
    window.controller.close_work()
    assert wait_for(lambda: dimensions(window)["height"] == initial["height"])
    run_js(window, AREA + ".focus(); " + AREA + ".select(); true")
    long_draft = "\n".join(f"Recorded line {i} for review." for i in range(48))
    clipboard = QApplication.clipboard()
    previous = clipboard.text()
    try:
        clipboard.setText(long_draft)
        window.page.triggerAction(QWebEnginePage.WebAction.Paste)
        assert wait_for(lambda: window.view.draft == long_draft)
    finally:
        clipboard.setText(previous)
    measured = dimensions(window)
    assert abs(measured["height"] - measured["cap"]) <= 1
    assert measured["content"] > measured["height"]
    run_js(window, AREA + ".scrollTop = " + AREA + ".scrollHeight; true")
    assert dimensions(window)["top"] > 0 and not client.sent("send")
