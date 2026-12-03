"""Read an unselected, truncated checkpoint title in the real desktop graph."""

import json
import os

import pytest

os.environ["QT_QPA_PLATFORM"] = "offscreen"
pytest.importorskip("PySide6.QtWebEngineWidgets")
from app_qt import dispose, run_js, wait_for, web_window
from PySide6.QtCore import QPoint
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QToolTip
from test_app_web import centre, proxy, ready


@pytest.mark.parametrize(
    "width,theme,scale,label",
    [
        (
            1440,
            "light",
            1,
            "Reopen historical checkpoints after reconnecting to a session with a longer recorded title",
        ),
        (900, "dark", 1.6, "Saved version of the workspace before finishing a long-running branch"),
        (900, "light", 1, "WORKTREE_" + ("W" * 48)),
    ],
)
def test_mouse_can_read_full_checkpoint_title_without_changing_the_keyboard_selection(
    tmp_path, width, theme, scale, label
):
    window, clients = web_window(
        "edit_approved", theme=theme, size=(width, 820), settings_path=tmp_path / "app.json"
    )
    try:
        ready(window)
        client = clients[-1]
        client.silent = True
        source = window.controller.session_id
        saved, tip = f"{source}:2", f"{source}:3"
        run_js(window, f"document.documentElement.style.setProperty('--scale', '{scale}');1")
        window.controller.open_work("timelines")
        assert wait_for(lambda: client.sent("timelines"))
        req = next(x for x in client.requests if x[1] == "timelines")
        client.receive(
            {
                "id": req[0],
                "result": {
                    "current": source,
                    "heads": [{"session": source, "name": "Main", "node": tip}],
                    "nodes": [
                        {
                            "id": tip,
                            "session": source,
                            "seq": 3,
                            "parent": saved,
                            "label": "Latest",
                        },
                        {"id": saved, "session": source, "seq": 2, "parent": None, "label": label},
                    ],
                },
            }
        )
        row = f'[data-checkpoint="{saved}"] .tl-row-title'
        node = f"document.querySelector({json.dumps(row)})"
        assert wait_for(
            lambda: run_js(window, f"{node} && {node}.scrollWidth > {node}.clientWidth")
        )
        # The newly opened work panel animates. Wait for its row to stop moving
        # before delivering a physical pointer event to the web view.
        assert wait_for(
            lambda: run_js(window, "!document.querySelector('#app').classList.contains('reflow')")
        )
        QTest.mouseMove(proxy(window), QPoint(4, 4))
        QTest.mouseMove(proxy(window), centre(window, row))
        assert wait_for(
            lambda: run_js(window, "document.querySelector('.tip .words')?.textContent") == label
        )
        assert run_js(
            window,
            """(() => {
            const text = document.querySelector('.tip .words');
            return text.scrollWidth <= text.clientWidth + 1;
        })()""",
        )
        assert (
            run_js(
                window,
                "document.querySelector('[data-timeline-selected]').dataset.timelineSelected",
            )
            == tip
        )
        assert [m["action"] for m in client.sent("timelines")] == ["graph"]
        # Qt's native graph hint normally appears later than the web tooltip.
        QTest.qWait(1350)
        assert not QToolTip.isVisible(), QToolTip.text()
        # The same native hint is still discoverable on the graph row's left gutter.
        QTest.mouseMove(proxy(window), QPoint(4, 4))
        QTest.qWait(250)
        position = json.loads(
            run_js(
                window,
                f"""JSON.stringify((() => {{
                    const r = {node}.closest('[data-checkpoint]').getBoundingClientRect();
                    return [Math.round(r.x + 4), Math.round(r.y + r.height / 2)];
                }})())""",
            )
        )
        QTest.mouseMove(proxy(window), QPoint(*position))
        assert wait_for(
            lambda: (
                QToolTip.isVisible()
                and QToolTip.text() == "Left arrow for parent, right arrow for child checkpoints"
            )
        )
        assert not window.page.console
    finally:
        dispose(window)
