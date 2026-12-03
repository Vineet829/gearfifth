"""A reviewed diff line enters the existing draft as one reversible native edit."""

import json
import os

import pytest

os.environ["QT_QPA_PLATFORM"] = "offscreen"
pytest.importorskip("PySide6.QtWebEngineWidgets", reason="desktop extras required")

from app_qt import application, dispose, run_js, wait_for, web_window
from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
from PySide6.QtWebEngineCore import QWebEnginePage
from PySide6.QtWidgets import QApplication
from test_app_web import centre, click, proxy, ready, typed

from gearfifth.app.view_model import ChangedFile, UserMessage, WorkingTree

PATH = "services/east/policy.py"
PICKER = '.change-inspector [aria-label="Add a changed line to draft"]'
MENU = ".menu:not(.leaving)"
FIELD = "document.querySelector('.composer textarea')"
TITLES = f"[...document.querySelectorAll({json.dumps(MENU + ' .entry .title')})].map(t => t.textContent).join('|')"


def has(window, selector):
    return run_js(window, f"!!document.querySelector({json.dumps(selector)})")


def show(window, chosen, *files, changes=()):
    window.view.set_work(
        open=True,
        view="changes",
        changes=list(changes),
        selected=chosen.key,
        git=WorkingTree(repository=True, files=list(files), staged=1, unstaged=1),
    )
    assert wait_for(
        lambda: (
            run_js(window, "document.querySelector('.change-inspector')?.dataset.key") == chosen.key
        )
    )


def right_click(window, selector):
    run_js(
        window,
        f"document.querySelector({json.dumps(selector)}).scrollIntoView({{block: 'center'}}); 1",
    )
    QTest.qWait(50)
    point = centre(window, selector)
    QTest.mouseClick(proxy(window), Qt.MouseButton.RightButton, pos=point)
    hit = f"document.elementFromPoint({point.x()}, {point.y()})?.outerHTML.slice(0, 160)"
    assert wait_for(lambda: has(window, MENU)), (selector, run_js(window, hit))
    return run_js(window, TITLES)


def choose(window, title):
    marked = (
        f"(() => {{ const n = [...document.querySelectorAll({json.dumps(MENU + ' .entry')})]"
        f".find(n => n.querySelector('.title').textContent === {json.dumps(title)});"
        " if (n) n.dataset.chosen = 'yes'; return !!n; })()"
    )
    assert run_js(window, marked)
    click(window, MENU + " [data-chosen=yes]")


def escape(window):
    QTest.keyClick(proxy(window), Qt.Key.Key_Escape)
    # A closed menu fades for a moment over the rows under it.
    assert wait_for(lambda: not has(window, ".menu"))


def test_changed_line_cites_the_selected_snapshot_and_undo_restores_the_draft():
    window, clients = web_window("edit_approved", size=(1400, 900))
    try:
        ready(window)
        clients[-1].silent = True
        window.view.add(UserMessage(text="Review the staged configuration."))
        path = "services/east/policy.py"
        removed = '    apply("keep @draft.md")'
        staged = ChangedFile(
            path=path,
            area="staged",
            letter="M",
            kind="text",
            diff=f'--- a/{path}\n+++ b/{path}\n@@ -41,1 +78,1 @@\n-{removed}\n+    apply("staged")\n',
        )
        unstaged = ChangedFile(
            path=path,
            area="unstaged",
            letter="M",
            kind="text",
            diff=f'--- a/{path}\n+++ b/{path}\n@@ -78,1 +78,1 @@\n-    apply("staged")\n+    apply("working")\n',
        )
        window.view.set_work(
            open=True,
            view="changes",
            selected=staged.key,
            git=WorkingTree(repository=True, files=[staged, unstaged], staged=1, unstaged=1),
        )
        picker = '.change-inspector [aria-label="Add a changed line to draft"]'
        assert wait_for(lambda: run_js(window, f"!!document.querySelector({json.dumps(picker)})"))
        typed(window, "Review TARGET today")
        field = "document.querySelector('.composer textarea')"
        assert wait_for(lambda: window.view.draft == "Review TARGET today")
        run_js(window, f"{field}.setSelectionRange(7,13)")
        click(window, picker)
        QTest.keyClicks(proxy(window), "Removed line 41")
        QTest.keyClick(proxy(window), Qt.Key.Key_Return)
        expected = 'Review Staged diff, old line 41 of "services/east/policy.py": "    apply(\\"keep \\u0040draft.md\\")" today'
        assert wait_for(lambda: window.view.draft == expected)
        assert run_js(window, f"document.activeElement === {field}")
        window.page.triggerAction(QWebEnginePage.WebAction.Undo)
        assert wait_for(lambda: window.view.draft == "Review TARGET today")
        window.page.triggerAction(QWebEnginePage.WebAction.Redo)
        assert wait_for(lambda: window.view.draft == expected)
        assert not clients[-1].sent("send") and not clients[-1].sent("undo")
    finally:
        dispose(window)
        application().processEvents()


def test_only_a_changed_row_of_one_known_file_offers_the_line_and_the_clipboard_is_kept():
    window, clients = web_window("edit_approved", size=(1400, 900))
    try:
        ready(window)
        clients[-1].silent = True
        # Twelve unchanged lines between two changes fold to "6 unchanged lines".
        unchanged = "".join(f"     step({n})\n" for n in range(12))
        body = (
            '@@ -40,16 +77,16 @@\n     keep()\n-    apply("staged")\n+    apply("working")\n'
            + unchanged
            + "-    limit = 1\n+    limit = 2\n     done()\n\\ No newline at end of file\n"
        )
        staged = ChangedFile(
            path=PATH,
            area="staged",
            letter="M",
            kind="text",
            diff=f'--- a/{PATH}\n+++ b/{PATH}\n@@ -41,1 +78,1 @@\n-    apply("old")\n+    apply("staged")\n',
        )
        unstaged = ChangedFile(
            path=PATH,
            area="unstaged",
            letter="M",
            kind="text",
            diff=f"--- a/{PATH}\n+++ b/{PATH}\n" + body,
        )
        show(window, unstaged, staged, unstaged)
        typed(window, "Review TARGET today")
        assert wait_for(lambda: window.view.draft == "Review TARGET today")
        run_js(window, f"{FIELD}.setSelectionRange(7,13)")
        QApplication.clipboard().setText("kept on the clipboard")
        asked = len(clients[-1].requests)
        rows = ".change-inspector .diff.pinned .drow"
        assert right_click(window, rows + ".added .text").endswith("|Add this line to draft")
        choose(window, "Add this line to draft")
        expected = 'Review Unstaged diff, new line 78 of "services/east/policy.py": "    apply(\\"working\\")" today'
        assert wait_for(lambda: window.view.draft == expected)
        assert run_js(window, f"document.activeElement === {FIELD}")
        assert QApplication.clipboard().text() == "kept on the clipboard"
        assert len(clients[-1].requests) == asked and window.opened == []
        # Unchanged, gap, folded and note rows are not changed lines.
        assert "6 unchanged lines" in run_js(
            window, f"document.querySelector('{rows}.fold').textContent"
        )
        for kind in ("context", "hunk", "fold", "note"):
            assert "Add this line to draft" not in right_click(window, f"{rows}.{kind} .text")
            escape(window)
        # Text chosen across two lines copies as it is and is not one line to cite.
        run_js(
            window,
            (
                "(() => { const s = window.getSelection(), r = document.createRange();"
                f" r.setStartBefore(document.querySelector({json.dumps(rows + '.removed .text')}));"
                f" r.setEndAfter(document.querySelector({json.dumps(rows + '.added .text')}));"
                " s.removeAllRanges(); s.addRange(r); return 1; })()"
            ),
        )
        titles = right_click(window, rows + ".added .text")
        assert titles.startswith("Copy|") and "Add this line to draft" not in titles
        escape(window)
        assert window.view.draft == expected
        # A cut diff, a renamed file's patch and a patch of two files name no single line.
        cut = ChangedFile(
            path=PATH, area="unstaged", letter="M", kind="text", truncated=True, diff=unstaged.diff
        )
        renamed = ChangedFile(
            path=PATH,
            area="unstaged",
            letter="M",
            kind="text",
            diff=unstaged.diff.replace(f"--- a/{PATH}", "--- a/services/old.py"),
        )
        two = ChangedFile(
            path=PATH,
            area="unstaged",
            letter="M",
            kind="text",
            diff=unstaged.diff + "--- a/other.py\n+++ b/other.py\n@@ -1 +1 @@\n-a\n+b\n",
        )
        for source in (cut, renamed, two):
            show(window, staged, staged)
            assert wait_for(lambda: has(window, PICKER))
            show(window, source, staged, source)
            assert wait_for(lambda: has(window, ".change-inspector .diff.pinned"))
            assert not has(window, PICKER)
            assert "Add this line to draft" not in right_click(window, rows + ".added .text")
            escape(window)
        assert window.view.draft == expected
        assert not clients[-1].sent("send") and not clients[-1].sent("undo")
        assert window.page.console == []
    finally:
        dispose(window)
        application().processEvents()


def test_a_line_chosen_from_a_diff_that_changed_since_is_refused():
    window, clients = web_window("edit_approved", size=(1400, 900))
    try:
        ready(window)
        clients[-1].silent = True
        path = "notes/plan.md"
        first = ChangedFile(
            path=path,
            diff=f"--- before/{path}\n+++ current/{path}\n@@ -3,1 +3,1 @@\n-old\n+first\n",
        )
        show(window, first, changes=[first])
        assert wait_for(lambda: has(window, PICKER))
        typed(window, "See ")
        assert wait_for(lambda: window.view.draft == "See ")
        click(window, PICKER)
        assert wait_for(lambda: has(window, MENU + " input"))
        fresh = ChangedFile(
            path=path,
            diff=f"--- before/{path}\n+++ current/{path}\n@@ -3,1 +3,1 @@\n-old\n+second\n",
        )
        window.view.set_work(changes=[fresh])
        assert wait_for(
            lambda: (
                run_js(
                    window,
                    "document.querySelector('.change-inspector .drow.added .text')?.textContent",
                )
                == "second"
            )
        )
        if has(window, MENU):
            QTest.keyClick(proxy(window), Qt.Key.Key_Return)
        assert wait_for(
            lambda: (
                "The diff changed" in run_js(window, "document.querySelector('#toast').textContent")
            )
        )
        assert run_js(window, "document.querySelector('#toast').classList.contains('error')")
        assert window.view.draft == "See "
        # The diff drawn now gives its own line.
        click(window, PICKER)
        assert wait_for(lambda: has(window, MENU + " input"))
        QTest.keyClicks(proxy(window), "Added line 3")
        QTest.keyClick(proxy(window), Qt.Key.Key_Return)
        assert wait_for(
            lambda: window.view.draft == 'See Session edit, new line 3 of "notes/plan.md": "second"'
        )
        assert not clients[-1].sent("send") and not clients[-1].sent("undo")
        assert window.page.console == []
    finally:
        dispose(window)
        application().processEvents()
