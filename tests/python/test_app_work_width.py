"""Adjust the Work panel from its selected tab using native keyboard input."""

import json
import os

import pytest

os.environ["QT_QPA_PLATFORM"] = "offscreen"
pytest.importorskip("PySide6.QtWebEngineWidgets")
from app_qt import dispose, run_js, wait_for, web_window
from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
from test_app_web import click, proxy, ready, typed


def test_divider_keyboard_range_reset_focus_and_narrow_layout(tmp_path):
    path = tmp_path / "settings.json"
    window, _ = web_window("long_task", size=(2560, 900), settings_path=path)
    keys = Qt.Key
    shift = Qt.KeyboardModifier.ShiftModifier
    divider = "document.querySelector('#work .resize')"
    active_tab = "document.querySelector('#work .tab.on')"

    def press(key, modifiers=Qt.KeyboardModifier.NoModifier):
        QTest.keyClick(proxy(window), key, modifiers)

    def panel_width():
        return run_js(
            window, "Math.round(document.getElementById('work').getBoundingClientRect().width)"
        )

    def saved_width():
        return json.loads(path.read_text())["work_width"] if path.exists() else None

    def expect_size(visual, saved):
        assert wait_for(lambda: panel_width() == visual and saved_width() == saved)
        assert run_js(window, f"{divider}.getAttribute('aria-valuenow')") == str(int(visual))
        assert (
            run_js(window, f"{divider}.getAttribute('aria-valuetext')") == f"{int(visual)} pixels"
        )

    try:
        ready(window)
        typed(window, "review these totals")
        press(keys.Key_Left, shift)
        window.controller.open_work("activity")
        assert wait_for(lambda: run_js(window, "!!document.querySelector('#work .act-frame')"))
        click(window, "#work-tab-activity")
        press(keys.Key_Tab, shift)
        assert wait_for(lambda: run_js(window, f"document.activeElement === {divider}"))
        assert run_js(window, f"{divider}.matches(':focus-visible')")
        # Focus shows the divider's one accent line, as hover does, not a ring around it.
        assert run_js(window, f"getComputedStyle({divider}).boxShadow") == "none"
        accent = run_js(window, f"getComputedStyle({divider}, '::after').backgroundColor")
        assert accent not in ("", "transparent", "rgba(0, 0, 0, 0)")
        assert run_js(window, f"{divider}.getAttribute('role')") == "separator"
        assert run_js(window, f"{divider}.getAttribute('aria-orientation')") == "vertical"
        assert run_js(window, f"{divider}.getAttribute('aria-controls')") == "work"
        assert run_js(window, f"{divider}.getAttribute('aria-label')") == "Work panel width"
        assert run_js(window, f"{divider}.getAttribute('aria-valuemin')") == "360"
        assert run_js(window, f"{divider}.getAttribute('aria-valuemax')") == "1200"

        initial = panel_width()
        press(keys.Key_Left)
        expect_size(initial + 32, initial + 32)
        press(keys.Key_Right)
        expect_size(initial, initial)
        press(keys.Key_Home)
        expect_size(360, 360)
        press(keys.Key_End)
        expect_size(1200, 1200)
        window.controller.refresh_work()
        assert wait_for(lambda: run_js(window, f"document.activeElement === {divider}"))
        press(keys.Key_End)
        expect_size(1200, 1200)

        window.resize(850, 650)
        assert wait_for(lambda: run_js(window, f"document.activeElement === {active_tab}"))
        assert run_js(window, f"{divider}.tabIndex === -1 && !{divider}.getClientRects().length")
        window.resize(2560, 900)
        expect_size(1200, 1200)
        press(keys.Key_Tab, shift)
        assert wait_for(lambda: run_js(window, f"document.activeElement === {divider}"))
        press(keys.Key_0)
        expect_size(initial, 0)
        press(keys.Key_Tab)
        assert wait_for(lambda: run_js(window, f"document.activeElement === {active_tab}"))
        assert run_js(
            window,
            "(() => { const t = document.querySelector('.composer textarea'); "
            "return t.value === 'review these totals' && t.selectionStart === 18 && "
            "t.selectionEnd === 19; })()",
        )
    finally:
        dispose(window)
