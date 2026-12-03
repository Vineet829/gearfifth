"""Native graph navigation through a freshly saved and reopened fork family."""

import asyncio
import json

import pytest

pytest.importorskip("PySide6.QtWebEngineWidgets")
from app_qt import run_js, wait_for
from loopback_models import served_in_thread
from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
from test_app_runtime import Opened, scripted
from test_timelines import runtime


async def save_family(home, project):
    main = await runtime(home, project)
    try:
        owner = main.session.id
        root = await main.agent.save_timeline_checkpoint("Branch point")
        index = main.agent.timelines.index
        side = index.fork(owner, root)
        middle = await main.agent.save_timeline_checkpoint("Duplicate label")
        await main.agent.save_timeline_checkpoint("Last save")
        child = await runtime(home, project, session_id=side, action="resume")
        try:
            await child.agent.save_timeline_checkpoint("Duplicate label")
        finally:
            await child.close()
        return owner, root, middle
    finally:
        await main.close()


def test_browse_real_checkpoint_relatives_and_current_head_after_reopen(tmp_path, monkeypatch):
    home = tmp_path / "home"
    project = tmp_path / "project"
    home.mkdir()
    project.mkdir()
    (project / "value.txt").write_text("old\n")
    monkeypatch.setenv("HOME", str(home))
    owner, root, middle = asyncio.run(save_family(home, project))
    opened = Opened()
    try:
        with served_in_thread(scripted([])) as (server,):
            for _ in range(2):
                window = opened.window(project, server.url + "/v1", session_id=owner)
                window.start()
                assert wait_for(lambda: window.view.controls.ready)
                keys = window.web.focusProxy()
                QTest.keyClick(keys, Qt.Key.Key_F4)
                assert wait_for(lambda: len(window.view.work.timelines.get("heads", [])) == 2)
                graph = window.view.work.timelines
                tip = next(h["node"] for h in graph["heads"] if h["session"] == owner)
                parent = {n["id"]: n["parent"] for n in graph["nodes"]}
                children = {n for n, p in parent.items() if p == root}
                assert middle in children and len(children) >= 2

                def selected():
                    return run_js(
                        window,
                        "document.querySelector('[data-timeline-selected]')?.dataset.timelineSelected",
                    )

                def point(point_id):
                    selector = f'[data-checkpoint="{point_id}"]'
                    assert wait_for(
                        lambda: run_js(window, f"!!document.querySelector({json.dumps(selector)})")
                    )
                    run_js(window, f"document.querySelector({json.dumps(selector)}).focus();1")
                    assert wait_for(
                        lambda: (
                            run_js(window, "document.activeElement.dataset.checkpoint") == point_id
                        )
                    )
                    QTest.keyClick(keys, Qt.Key.Key_Return)
                    assert wait_for(lambda: selected() == point_id)

                point(middle)
                QTest.keyClick(keys, Qt.Key.Key_Left)
                assert wait_for(lambda: selected() == root)
                QTest.keyClick(keys, Qt.Key.Key_Right)
                select = "document.querySelector('[data-child-checkpoint]')"
                assert wait_for(lambda: run_js(window, f"document.activeElement==={select}"))
                options = json.loads(
                    run_js(
                        window,
                        f"JSON.stringify(Array.from({select}.options).map(o=>o.value).filter(Boolean))",
                    )
                )
                assert set(options) == children and selected() == root
                QTest.keyClick(keys, Qt.Key.Key_Escape)
                assert wait_for(
                    lambda: run_js(window, "document.activeElement.dataset.checkpoint") == root
                )
                assert window.view.work.open and selected() == root
                target = "[data-timeline-action=working-checkpoint]"
                run_js(window, f"document.querySelector('{target}').focus();1")
                assert wait_for(
                    lambda: (
                        run_js(window, "document.activeElement.dataset.timelineAction")
                        == "working-checkpoint"
                    )
                )
                QTest.keyClick(keys, Qt.Key.Key_Return)
                assert wait_for(lambda: selected() == tip)
                assert (
                    window.controller.session_id == owner
                    and (project / "value.txt").read_text() == "old\n"
                )
                assert not window.page.console and not window.refused
                window.close()
    finally:
        assert None not in opened.close()
