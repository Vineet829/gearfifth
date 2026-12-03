"""A key means the same in the app as in the terminal: real key presses in the app's
window on the offscreen platform, and the menus' keys on macOS and elsewhere.

The page reads the Control key as ``ctrlKey`` (on macOS too: Qt's web engine gives
the Command key as ``metaKey``), so Qt's Control modifier stands for it here. No
window is ever shown on the display. Skipped without the app's Qt packages.
"""

import os

os.environ["QT_QPA_PLATFORM"] = "offscreen"

import json  # noqa: E402

import pytest  # noqa: E402

pytest.importorskip("PySide6.QtWebEngineWidgets", reason="the app's Qt packages are not installed")

from app_qt import dispose, run_js, wait_for, web_window  # noqa: E402
from PySide6.QtCore import Qt  # noqa: E402
from PySide6.QtTest import QTest  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

CONTROL = Qt.KeyboardModifier.ControlModifier
SHIFT = Qt.KeyboardModifier.ShiftModifier
AREA = "document.querySelector('.composer textarea')"
# The terminal's keys (commands.KEYS), which no menu of the app may take.
TERMINAL_KEYS = {"Ctrl+C", "Ctrl+D", "Ctrl+J", "Ctrl+O", "Ctrl+R", "Ctrl+End"}


@pytest.fixture
def windows(tmp_path):
    opened = []

    def make(*recordings, **options):
        options.setdefault("settings_path", tmp_path / f"app-{len(opened)}.json")
        window, clients = web_window(*recordings, **options)
        opened.append(window)
        return window, clients

    yield make
    for window in opened:
        dispose(window)
    QApplication.instance().processEvents()


def proxy(window):
    return window.web.focusProxy()


def ready(window):
    window.start()
    assert wait_for(lambda: window.view.controls.ready)
    assert wait_for(lambda: run_js(window, f"!!{AREA}"))


def press(window, key, modifiers=CONTROL):
    QTest.keyClick(proxy(window), key, modifiers)
    QTest.qWait(30)


def draft(window):
    return run_js(window, f"{AREA}.value")


def toast(window):
    return run_js(
        window,
        "(() => { const n = document.getElementById('toast');"
        " return n && !n.classList.contains('away') ? n.textContent : ''; })()",
    )


def end_turn(client):
    """The runtime's answer to the task's request: the turn is over."""
    client.receive({"id": client._ids["send"], "result": {"stop": "completed", "final_text": ""}})


def finished_task(window, client, output="first line\nsecond line"):
    """A task that read a file and ran one command, over: its steps fold to one line."""
    client.silent = True
    window._intent('{"type": "send", "text": "List the files"}')
    for kind in (
        {
            "type": "tool_call_requested",
            "call": {"id": "r1", "name": "shell", "arguments": {"command": "ls"}},
        },
        {"type": "tool_started", "call_id": "r1", "tool": "shell", "summary": "Run: ls"},
        {
            "type": "tool_finished",
            "result": {"call_id": "r1", "status": "success", "output": output, "exit_code": 0},
        },
        {"type": "turn_ended", "stop": "completed", "usage": {}},
    ):
        client.receive({"event": {"kind": kind}})
    end_turn(client)
    assert wait_for(lambda: any(item.kind == "steps" for item in window.view.items))
    group = next(item for item in window.view.items if item.kind == "steps")
    assert wait_for(lambda: group.done and group.folded)
    assert wait_for(lambda: run_js(window, "!!document.querySelector('.item.work')"))
    return group


def shown_steps(window):
    return json.loads(
        run_js(
            window,
            "JSON.stringify({open: !!document.querySelector('.item.work.open'),"
            " rows: document.querySelectorAll('.step-row').length,"
            " opened: document.querySelectorAll('.step-row.open').length,"
            " output: [...document.querySelectorAll('.step-detail')].map(n => n.textContent).join('|')})",
        )
    )


def test_ctrl_o_shows_each_step_s_output_and_folds_it_again_as_in_the_terminal(windows):
    window, clients = windows("edit_approved", size=(1440, 931))
    ready(window)
    group = finished_task(window, clients[-1])
    assert shown_steps(window) == {"open": False, "rows": 0, "opened": 0, "output": ""}
    run_js(window, f"{AREA}.focus(); 1")
    # Ctrl+O, typed in the message box: every task's steps, each with its output.
    press(window, Qt.Key.Key_O)
    assert wait_for(lambda: window.view.steps_open and not group.folded)
    assert wait_for(lambda: shown_steps(window)["opened"] == 1)
    assert "second line" in shown_steps(window)["output"]
    # The terminal's line, with the app's name for the key (offscreen runs on macOS
    # here, so the page names the Control key ⌃).
    assert wait_for(
        lambda: (
            toast(window)
            in (
                "Step output shown · ⌃O folds it again",
                "Step output shown · Ctrl+O folds it again",
            )
        )
    )
    assert draft(window) == "" and clients[-1].sent("send") == [{"text": "List the files"}]
    # A step closed by hand stays closed; the rest keep showing.
    run_js(window, "document.querySelector('.step-row').click(); 1")
    assert wait_for(lambda: shown_steps(window)["opened"] == 0)
    # Ctrl+O again, from the conversation: one line each again.
    run_js(window, "document.activeElement.blur(); 1")
    press(window, Qt.Key.Key_O)
    assert wait_for(lambda: not window.view.steps_open and group.folded)
    assert wait_for(
        lambda: shown_steps(window) == {"open": False, "rows": 0, "opened": 0, "output": ""}
    )
    assert wait_for(lambda: "Step output folded" in toast(window))
    # Shown again, the step closed by hand shows like the others.
    press(window, Qt.Key.Key_O)
    assert wait_for(lambda: shown_steps(window)["opened"] == 1)
    assert window.page.console == []


def test_ctrl_o_before_any_step_says_what_it_will_do_and_new_tasks_follow_it(windows):
    window, clients = windows("edit_approved", size=(1440, 931))
    ready(window)
    press(window, Qt.Key.Key_O)
    assert wait_for(lambda: toast(window).startswith("No steps yet"))
    assert window.view.steps_open
    # The next task's steps come shown, and stay shown when it ends.
    client = clients[-1]
    client.silent = True
    window._intent('{"type": "send", "text": "List the files"}')
    for kind in (
        {
            "type": "tool_call_requested",
            "call": {"id": "r1", "name": "shell", "arguments": {"command": "ls"}},
        },
        {"type": "tool_started", "call_id": "r1", "tool": "shell", "summary": "Run: ls"},
        {
            "type": "tool_finished",
            "result": {"call_id": "r1", "status": "success", "output": "a.txt", "exit_code": 0},
        },
        {"type": "turn_ended", "stop": "completed", "usage": {}},
    ):
        client.receive({"event": {"kind": kind}})
    end_turn(client)
    assert wait_for(lambda: any(item.kind == "steps" for item in window.view.items))
    group = next(item for item in window.view.items if item.kind == "steps")
    assert wait_for(lambda: group.done)
    assert not group.folded
    assert wait_for(lambda: shown_steps(window)["opened"] == 1)
    assert "a.txt" in shown_steps(window)["output"]


def test_ctrl_j_is_a_new_line_in_the_message_box_as_in_the_terminal(windows):
    window, clients = windows("edit_approved", size=(1440, 931))
    ready(window)
    run_js(window, f"{AREA}.focus(); 1")
    QTest.keyClicks(proxy(window), "one")
    press(window, Qt.Key.Key_J)
    QTest.keyClicks(proxy(window), "two")
    assert wait_for(lambda: draft(window) == "one\ntwo")
    # Shift+Enter still adds a line; nothing was sent and no panel opened.
    press(window, Qt.Key.Key_Return, SHIFT)
    QTest.keyClicks(proxy(window), "three")
    assert wait_for(lambda: draft(window) == "one\ntwo\nthree")
    assert clients[-1].sent("send") == [] and not window.view.work.open
    # In the middle of the text, at the caret; the line it makes can be undone.
    run_js(window, f"{AREA}.setSelectionRange(1, 1); 1")
    press(window, Qt.Key.Key_J)
    assert wait_for(lambda: draft(window) == "o\nne\ntwo\nthree")


@pytest.mark.parametrize("platform", ["darwin", "linux"])
def test_ctrl_c_stops_a_task_and_clears_an_idle_draft_as_in_the_terminal(
    windows, monkeypatch, platform
):
    monkeypatch.setattr("gearfifth.app.webapp.sys.platform", platform)
    window, clients = windows("edit_approved", size=(1440, 931))
    ready(window)
    client = clients[-1]
    run_js(window, f"{AREA}.focus(); 1")
    QTest.keyClicks(proxy(window), "a draft to keep")
    run_js(window, f"{AREA}.setSelectionRange(2, 7); 1")
    QApplication.clipboard().setText("before")
    press(window, Qt.Key.Key_C)
    if platform == "linux":
        # Where Ctrl+C is also the copy key, selected text is copied, as before.
        assert wait_for(lambda: QApplication.clipboard().text() == "draft")
        assert draft(window) == "a draft to keep"
        run_js(window, f"{AREA}.setSelectionRange(15, 15); 1")
        press(window, Qt.Key.Key_C)
    # No task runs, so the draft is cleared (on macOS ⌘C copies, so Control+C is
    # the terminal's key with a selection too), and Up brings it back.
    assert wait_for(lambda: draft(window) == "")
    assert wait_for(lambda: toast(window) == "Draft cleared · Up brings it back")
    if platform == "darwin":
        assert QApplication.clipboard().text() == "before"
    press(window, Qt.Key.Key_Up, Qt.KeyboardModifier.NoModifier)
    assert wait_for(lambda: draft(window) == "a draft to keep")
    assert client.sent("send") == [] and client.sent("cancel") == []
    # While a task runs, Ctrl+C stops it, as Esc does.
    client.silent = True
    press(window, Qt.Key.Key_Return, Qt.KeyboardModifier.NoModifier)
    assert wait_for(lambda: window.controller.busy and window.view.controls.busy)
    QTest.qWait(100)
    press(window, Qt.Key.Key_C)
    assert wait_for(lambda: len(client.sent("cancel")) == 1)


@pytest.mark.parametrize("platform", ["darwin", "linux"])
def test_the_app_s_own_actions_leave_the_terminal_s_keys_alone(windows, monkeypatch, platform):
    from PySide6.QtWidgets import QMenu

    from gearfifth.app.webapp import add_menus

    monkeypatch.setattr("gearfifth.app.webapp.sys.platform", platform)
    mac = platform == "darwin"
    window, _ = windows("edit_approved", size=(1440, 931))
    chosen = []
    window.choose_folder = lambda: chosen.append(True)
    add_menus(window)
    ready(window)
    menus = {
        menu.title(): {
            action.text(): [key.toString() for key in action.shortcuts()]
            for action in menu.actions()
            if action.text()
        }
        for menu in window.menuBar().findChildren(QMenu)
    }
    # Qt writes the Command key as Ctrl on macOS: there the actions keep ⌘O and ⌘J.
    assert menus["File"]["Open Folder…"] == ["Ctrl+O" if mac else "Ctrl+Shift+O"]
    assert menus["View"]["Work Panel"] == ["Ctrl+J" if mac else "Ctrl+Shift+J"]
    assert ("Ctrl+C" in menus["Edit"]["Copy"]) is mac
    if not mac:
        taken = {key for entries in menus.values() for keys in entries.values() for key in keys}
        assert taken & TERMINAL_KEYS == set()
    # The page names the same keys: in its tooltips, the palette and the shortcut list.
    tips = json.loads(
        run_js(
            window,
            "JSON.stringify(Object.fromEntries([...document.querySelectorAll('[data-tip]')]"
            ".filter(n => n.dataset.keys).map(n => [n.dataset.tip, n.dataset.keys])))",
        )
    )
    assert tips["Show the work panel"] == ("⌘J" if mac else "Ctrl+Shift+J")
    folder = next(
        keys
        for words, keys in tips.items()
        if "open another folder" in words.lower() or words == "Open a folder"
    )
    assert folder == ("⌘O" if mac else "Ctrl+Shift+O")
    window.show_panel("shortcuts")
    assert wait_for(lambda: run_js(window, "document.querySelectorAll('.shortcut').length") > 15)
    rows = json.loads(
        run_js(
            window,
            "JSON.stringify([...document.querySelectorAll('.shortcut')].map(r =>"
            " [r.firstChild.textContent, [...r.lastChild.children].map(k => k.textContent).join(' ')]))",
        )
    )
    listed = dict(rows)
    assert listed["Open a folder"] == ("⌘O" if mac else "Ctrl+Shift+O")
    assert listed["Work panel"] == ("⌘J" if mac else "Ctrl+Shift+J")
    control = "⌃" if mac else "Ctrl+"
    assert listed["New line"] == f"⇧⏎ {control}J"
    assert listed["Expand or fold the output of steps"] == f"{control}O"
    # Stopping is listed once, with every key that stops: Esc, the terminal's Ctrl+C
    # and the app's own Stop.
    assert listed["Stop the task"] == f"Esc {control}C " + ("⌘." if mac else "Ctrl+.")
    assert listed["Clear the draft when no task runs"] == f"{control}C"
    QTest.keyClick(proxy(window), Qt.Key.Key_Escape)
    assert wait_for(lambda: not run_js(window, "!!document.getElementById('overlay')"))
    if mac:
        # Offscreen, Qt's Control is the menus' ⌘: the page's own keys are tested above.
        return
    # Real presses: Ctrl+O and Ctrl+J are the terminal's, Ctrl+Shift+O and
    # Ctrl+Shift+J the app's.
    run_js(window, f"{AREA}.focus(); 1")
    QTest.keyClicks(proxy(window), "a")
    press(window, Qt.Key.Key_J)
    assert wait_for(lambda: draft(window) == "a\n")
    press(window, Qt.Key.Key_O)
    assert wait_for(lambda: window.view.steps_open)
    assert chosen == [] and not window.view.work.open
    press(window, Qt.Key.Key_O, CONTROL | SHIFT)
    assert wait_for(lambda: chosen == [True])
    press(window, Qt.Key.Key_J, CONTROL | SHIFT)
    assert wait_for(lambda: window.view.work.open)
    assert draft(window) == "a\n"
    # Copy no longer takes Ctrl+C from the conversation: the page has it.
    run_js(window, "document.activeElement.blur(); 1")
    press(window, Qt.Key.Key_C)
    assert wait_for(lambda: draft(window) == "")
