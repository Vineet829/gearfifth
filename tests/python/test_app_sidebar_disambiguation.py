"""Use the actual session list and keyboard when several titles look alike."""

import json
import os
import time

import pytest

os.environ["QT_QPA_PLATFORM"] = "offscreen"
pytest.importorskip("PySide6.QtWebEngineWidgets")
from app_qt import dispose, run_js, wait_for, web_window
from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
from test_app_web import click, proxy, ready, typed

from gearfifth.app.sessions import SessionRow


@pytest.mark.parametrize("width,theme", [(900, "dark"), (1440, "light")])
def test_similar_session_labels_and_refresh_open_the_focused_immutable_id(tmp_path, width, theme):
    window, clients = web_window(
        "edit_approved", theme=theme, size=(width, 820), settings_path=tmp_path / "settings.json"
    )
    try:
        ready(window)
        now = int(time.time() * 1000)
        owner = window.controller.session_id
        group = "Inspect all revisions of the large transfer queue beyond the long retry threshold"
        rows = [
            SessionRow(owner, "Current draft", "", 1, now),
            SessionRow("ledger-06473027", group, "", 2, now),
            SessionRow("ledger-a6473027", group, "", 2, now),
            SessionRow("north", group + " in the North region before release", "", 3, now),
            SessionRow("south", group + " in the South region before release", "", 3, now),
        ]
        window.view.set_sessions(rows)
        typed(window, "Keep the release draft")
        QTest.keyClick(proxy(window), Qt.Key.Key_Left, Qt.KeyboardModifier.ShiftModifier)
        assert wait_for(
            lambda: run_js(
                window, "!!document.querySelector('[data-session=south] .session-detail')"
            )
        )
        for row, detail in zip(rows[1:], ("06473027", "a6473027", "North", "South")):
            selector = json.dumps(f'[data-session="{row.id}"]')
            label = json.loads(
                run_js(
                    window,
                    f"""JSON.stringify((() => {{
                      const row = document.querySelector({selector}), detail = row.querySelector('.session-detail');
                      const text = detail.firstChild, start = text.textContent.indexOf({json.dumps(detail)});
                      if (start < 0) return [];
                      const range = document.createRange();
                      range.setStart(text, start); range.setEnd(text, start + {len(detail)});
                      return [row.getAttribute('aria-label'), row.offsetHeight,
                              range.getBoundingClientRect().right <= detail.getBoundingClientRect().right + 1];
                    }})())""",
                )
            )
            assert label == [row.title, 32, True]
        click(window, "#sidebar .search input")
        for _ in range(12):
            QTest.keyClick(proxy(window), Qt.Key.Key_Tab)
            if run_js(window, "document.activeElement.dataset.session") == rows[1].id:
                break
        assert run_js(window, "document.activeElement.dataset.session") == rows[1].id
        window.view.set_sessions(list(reversed(rows)))
        assert wait_for(
            lambda: (
                run_js(window, "document.querySelector('#sessions .session').dataset.session")
                == "south"
            )
        )
        assert run_js(window, "document.activeElement.dataset.session") == rows[1].id
        assert run_js(
            window,
            """(() => {const t=document.querySelector('.composer textarea');
                        return t.value==='Keep the release draft' && t.selectionEnd-t.selectionStart===1;})()""",
        )
        QTest.keyClick(proxy(window), Qt.Key.Key_Return)
        assert wait_for(lambda: len(clients) == 2 and window.controller.session_id == rows[1].id)
        assert not window.page.console
    finally:
        dispose(window)


def test_reused_batch_names_retain_their_region_and_long_tokens_expose_the_change(tmp_path):
    window, _ = web_window("edit_approved", settings_path=tmp_path / "s.json")
    try:
        ready(window)
        now = int(time.time() * 1000)
        rows = [
            SessionRow(
                region + batch,
                f"Compare validation of the saved transaction runner for {region} markets before processing batch {batch} tomorrow",
                "",
                1,
                now,
            )
            for region in ("East", "West")
            for batch in ("A7", "B8")
        ]
        part = "checkpoint" * 9
        rows.extend(SessionRow(k, part + k + part, "", 1, now) for k in ("XX", "YY"))
        window.view.set_sessions(rows)
        assert wait_for(
            lambda: run_js(window, "!!document.querySelector('[data-session=YY] .session-detail')")
        )
        for region in ("East", "West"):
            for batch in ("A7", "B8"):
                label = run_js(
                    window,
                    f"document.querySelector('[data-session={region}{batch}] .title').textContent",
                )
                assert region in label and batch in label
        for key in ("XX", "YY"):
            assert (
                run_js(
                    window,
                    f"document.querySelector('[data-session={key}] .session-detail').textContent",
                )
                == key
            )
    finally:
        dispose(window)
