"""The right Work drawer starts from a visible, usable focus target."""

from __future__ import annotations

import sys

import pytest

pytest.importorskip("PySide6.QtWebEngineWidgets")
from app_qt import dispose, run_js, wait_for, web_window
from PySide6.QtCore import Qt
from PySide6.QtGui import QKeySequence
from PySide6.QtTest import QTest
from test_app_web import proxy, ready, typed

from gearfifth.app.webapp import add_menus


@pytest.mark.parametrize(("width", "overlay"), [(900, True), (1440, False)])
def test_work_button_and_draft_shortcut_keep_focus_in_the_right_place(tmp_path, width, overlay):
    window, clients = web_window(
        "edit_approved", size=(width, 700), settings_path=tmp_path / "app.json"
    )
    add_menus(window)
    try:
        ready(window)
        clients[0].silent = True
        typed(window, "Keep this draft")
        QTest.keyClick(proxy(window), Qt.Key.Key_Left, Qt.KeyboardModifier.ShiftModifier)
        selected = "document.activeElement.matches('#work .tab[aria-selected=true]')"
        button = "document.activeElement.matches('#topbar [data-key=panel]')"
        draft = "document.activeElement.matches('.composer textarea')"
        is_overlay = "document.getElementById('app').classList.contains('overlay-work')"
        # Use the same keyboard activation as a user with the Work button focused.
        run_js(window, "document.querySelector('#topbar [data-key=panel]').focus(); true")
        QTest.keyClick(proxy(window), Qt.Key.Key_Return)
        assert wait_for(lambda: run_js(window, "!!document.getElementById('work')"))
        assert run_js(window, is_overlay) == overlay
        assert wait_for(lambda: run_js(window, selected if overlay else button))
        toggle = QKeySequence("Ctrl+J" if sys.platform == "darwin" else "Ctrl+Shift+J")
        if overlay:
            QTest.keyClick(proxy(window), Qt.Key.Key_Escape)
        else:
            QTest.keySequence(proxy(window), toggle)
        assert wait_for(lambda: run_js(window, "!document.getElementById('work')"))
        assert run_js(window, button)
        run_js(window, "document.querySelector('.composer textarea').focus(); true")
        QTest.keySequence(proxy(window), toggle)
        assert wait_for(lambda: run_js(window, "!!document.getElementById('work')"))
        assert wait_for(lambda: run_js(window, selected if overlay else draft))
        if overlay:
            assert run_js(window, "getComputedStyle(document.activeElement).boxShadow !== 'none'")
        QTest.keySequence(proxy(window), toggle)
        assert wait_for(lambda: run_js(window, "!document.getElementById('work')"))
        assert run_js(window, draft)
        assert run_js(window, "document.activeElement.value") == "Keep this draft"
        assert (
            run_js(
                window,
                "document.activeElement.selectionEnd - document.activeElement.selectionStart",
            )
            == 1
        )
        assert not clients[0].sent("send")
    finally:
        dispose(window)
