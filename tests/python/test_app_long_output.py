"""Long output boxes in the app's real window on the offscreen platform: a question's
command and what a stopped runtime printed show their last lines, show all of them on
request, keep that when the page draws them again, and copy the whole text.

No window is ever shown on the display. Skipped without the app's Qt packages.
"""

import os

os.environ["QT_QPA_PLATFORM"] = "offscreen"

import json  # noqa: E402

import pytest  # noqa: E402

pytest.importorskip("PySide6.QtWebEngineWidgets", reason="the app's Qt packages are not installed")

from app_qt import dispose, run_js, wait_for, web_window  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402
from test_app_web import click, ready  # noqa: E402


@pytest.fixture
def app(tmp_path):
    made = []

    def make():
        opened, clients = web_window(
            "edit_approved", size=(1440, 900), settings_path=tmp_path / "app.json"
        )
        made.append(opened)
        ready(opened)
        return opened, clients[-1]

    yield make
    for opened in made:
        dispose(opened)


def press(window, selector):
    run_js(window, f"document.querySelector({json.dumps(selector)}).scrollIntoView(); 1")
    click(window, selector)


def shown(window, box):
    return run_js(window, f"document.querySelector({json.dumps(box + ' pre')}).textContent")


def show_all_and_copy(window, box, text, redraw):
    """The box shows the last 12 lines; Show all shows every line and stays so when
    the page draws the box again; Copy gives the whole text."""
    more = box + " .more"
    lines = text.split("\n")
    assert wait_for(lambda: run_js(window, f"!!document.querySelector({json.dumps(more)})"))
    assert shown(window, box) == "\n".join(lines[-12:])
    label = run_js(window, f"document.querySelector({json.dumps(more)}).textContent")
    assert label == f"Show all {len(lines)} lines"
    press(window, more)
    assert wait_for(lambda: shown(window, box) == text)
    assert run_js(window, f"document.querySelector({json.dumps(more)}).textContent") == (
        "Show the last lines only"
    )
    pre = f"document.querySelector({json.dumps(box + ' pre')})"
    run_js(window, f"{pre}.dataset.before = 'yes'; 1")
    redraw()
    # A new box, drawn from the kept choice.
    assert run_js(window, f"!('before' in {pre}.dataset)")
    assert shown(window, box) == text
    press(window, box + " .tools button")
    assert wait_for(lambda: QApplication.clipboard().text() == text)
    assert window.page.console == []


def test_a_long_command_in_a_question_shows_all_of_it(app):
    window, client = app()
    client.silent = True
    command = "python - <<'EOF'\n" + "\n".join(f"print('check {i:02d}')" for i in range(20))
    command += "\nEOF"
    window._intent(json.dumps({"type": "send", "text": "Run the twenty checks"}))
    action = {"call": {"id": "c7", "name": "shell", "arguments": {"command": command}}}
    client.receive(
        {
            "approval": {
                "id": "checks",
                "request_id": "checks",
                "action": {**action, "summary": "Run: " + command, "effects": ["execute"]},
                "scopes": ["once"],
                "reason": "This action can run a command",
                "classification": {"label": "command", "reason": "runs a command: python"},
            }
        }
    )
    assert wait_for(lambda: window.controller.approval is not None)

    def redraw():
        # Showing the question's full details draws the question again.
        press(window, ".question .reason .link-button")
        assert wait_for(lambda: run_js(window, "!!document.querySelector('.question .details')"))

    show_all_and_copy(window, ".question .output", command, redraw)
    assert window.controller.approval is not None and not client.sent("approve")


def test_what_a_stopped_runtime_printed_shows_all_of_it(app):
    window, client = app()
    printed = "\n".join(
        ["Traceback (most recent call last):"]
        + [f'  File "/work/project/step_{i:02d}.py", line {i + 1}, in run' for i in range(22)]
        + ["RuntimeError: the runtime stopped"]
    )
    client.stop(status=1, printed=printed.encode())
    problem = ".item.problem"
    assert wait_for(lambda: run_js(window, f"!!document.querySelector('{problem} .link-button')"))
    press(window, f"{problem} .link-button")
    item = next(item for item in window.view.items if item.kind == "problem")
    assert item.details == printed

    def redraw():
        # Hidden and shown again, the printed lines are drawn again.
        press(window, f"{problem} .link-button")
        assert wait_for(lambda: run_js(window, f"!document.querySelector('{problem} .output')"))
        press(window, f"{problem} .link-button")
        assert wait_for(lambda: run_js(window, f"!!document.querySelector('{problem} pre')"))

    show_all_and_copy(window, f"{problem} .output", printed, redraw)
