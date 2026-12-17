"""The reported step in a saved plan can be reached without moving a reader."""

import json

import pytest

pytest.importorskip("PySide6.QtWebEngineWidgets")

from app_qt import dispose, run_js, wait_for, web_window  # noqa: E402
from PySide6.QtCore import Qt  # noqa: E402
from PySide6.QtTest import QTest  # noqa: E402
from test_app_web import proxy, ready  # noqa: E402


def test_late_reported_step_and_history_survive_reordering_and_completion(tmp_path):
    window, clients = web_window(
        "edit_approved", size=(900, 680), settings_path=tmp_path / "window.json"
    )
    try:
        ready(window)
        clients[0].silent = True
        rows = [
            {
                "id": f"item-{i}",
                "text": f"Check the reconciliation journal for the northern exchange for batch {i}.",
                "status": "done" if i < 22 else "pending",
            }
            for i in range(27)
        ]
        rows[20]["status"] = "pending"
        rows[22].update(text=rows[0]["text"], status="in_progress")
        rows[24]["status"] = "in_progress"
        clients[0].steps.append(
            {
                "used": False,
                "request": {"method": "inspect", "params": {"view": "plan"}},
                "packets": [{"id": "$self", "result": {"view": "plan", "data": {"steps": rows}}}],
            }
        )
        window.controller.open_work("plan")
        label = "document.querySelector('.plan-locate:not([hidden])')?.getAttribute('aria-label')"
        assert wait_for(lambda: "first of 2 marked in progress" in (run_js(window, label) or ""))
        assert "step 23 of 27" in run_js(window, label)
        run_js(window, "document.getElementById('work-tab-activity').focus(); 1")
        for _ in range(4):
            QTest.keyClick(proxy(window), Qt.Key.Key_Tab)
            QTest.qWait(40)
            if run_js(window, "document.activeElement.matches('.plan-locate')"):
                break
        assert run_js(window, "document.activeElement.matches('.plan-locate')")
        QTest.keyClick(proxy(window), Qt.Key.Key_Return)
        assert wait_for(
            lambda: run_js(window, "document.activeElement.dataset.planId") == "item-22"
        )
        assert run_js(window, "document.querySelector('.work-scroll').scrollTop > 0")

        anchor = """JSON.stringify((()=>{const s=document.querySelector('.work-scroll');
            const b=s.getBoundingClientRect().top; const r=[...s.querySelectorAll('.plan-step')]
            .find(x=>x.getBoundingClientRect().bottom>b); return [r.dataset.planId,
            Math.round(r.getBoundingClientRect().top-b)]})())"""
        before = json.loads(run_js(window, anchor))
        # Both equal-titled rows change index and the new reported step fits at the top.
        changed = [rows[1], *rows[2:], rows[0]]
        for row in changed:
            row["status"] = "done"
        changed[1]["status"] = "in_progress"
        window.controller._show_plan(changed)
        assert wait_for(lambda: run_js(window, "document.querySelector('.plan-locate')?.hidden"))
        assert run_js(window, "document.activeElement.dataset.planId") == "item-22"
        assert "Marked done" in run_js(window, "document.activeElement.ariaLabel")
        after = json.loads(run_js(window, anchor))
        assert after[0] == before[0] and abs(after[1] - before[1]) <= 1

        for row in changed:
            row["status"] = "done"
        changed[-1]["status"] = "pending"
        window.controller._show_plan(changed)
        assert wait_for(lambda: "first pending" in (run_js(window, label) or ""))
        assert "step 27 of 27" in run_js(window, label)
        changed[-1]["status"] = "done"
        window.controller._show_plan(changed)
        assert wait_for(lambda: run_js(window, "!document.querySelector('.plan-locate')"))
        changed[-1].pop("status")
        changed[-2]["status"] = {}
        window.controller._show_plan(changed)
        assert wait_for(
            lambda: run_js(window, "document.querySelectorAll('.plan-step.unknown').length") == 2
        )
        assert not run_js(window, "!!document.querySelector('.plan-locate')")
        assert "Status not reported" in run_js(
            window, "document.querySelector('.plan-step.unknown').ariaLabel"
        )
        window.controller._show_plan([])
        assert wait_for(lambda: run_js(window, "!!document.querySelector('.plan-empty')"))
        assert run_js(window, "document.activeElement.id") == "work-tab-activity"
        assert window.page.console == []
    finally:
        dispose(window)
