"""A question takes the keys when it opens, and only then, and never from someone who is
writing: what the person types into a field is their text, never an answer."""

import pytest

pytest.importorskip("PySide6.QtWebEngineWidgets")

from app_qt import dispose, run_js, wait_for, web_window  # noqa: E402
from PySide6.QtCore import Qt  # noqa: E402
from PySide6.QtTest import QTest  # noqa: E402
from test_app_web import proxy, ready  # noqa: E402

BOX = "document.querySelector('.composer textarea')"
WAITS = "!!document.querySelector('.question[data-question]')"
ASKED = {
    "request_id": "q1",
    "id": "q1",
    "scopes": ["once", "session"],
    "action": {
        "summary": "Run: make clean",
        "call": {"id": "c1", "name": "shell", "arguments": {"command": "make clean"}},
        "effects": ["execute"],
    },
    "display": {},
}


@pytest.fixture
def task(tmp_path):
    window, clients = web_window("edit_approved", settings_path=tmp_path / "app.json")
    ready(window)
    client = clients[0]
    client.silent = True
    QTest.keyClicks(proxy(window), "go")
    assert wait_for(lambda: run_js(window, f"{BOX}.value") == "go")
    QTest.keyClick(proxy(window), Qt.Key.Key_Return)
    assert wait_for(lambda: client.sent("send"))
    yield window, client
    dispose(window)


def focused(window):
    return run_js(
        window,
        "document.activeElement.closest('.question') ? 'question' : document.activeElement.tagName",
    )


def takes_answers(window):
    waits = wait_for(lambda: run_js(window, WAITS))
    return waits and wait_for(lambda: any(gate.ready() for gate in window.gates.values()))


def ticks(window):
    for _ in range(3):
        window.controller._tick()
        QTest.qWait(50)


def test_a_question_takes_the_keys_once_and_gives_them_back(task):
    window, client = task
    client.receive({"approval": ASKED})
    assert wait_for(lambda: focused(window) == "question")
    assert takes_answers(window)
    # The person goes to the message box; the clock of the waiting task ticks on.
    run_js(window, f"{BOX}.focus(); 1")
    ticks(window)
    assert focused(window) == "TEXTAREA"
    QTest.keyClicks(proxy(window), "why")
    assert wait_for(lambda: run_js(window, f"{BOX}.value") == "why")
    assert client.sent("approve") == []
    run_js(window, f"{BOX}.value = ''; {BOX}.dispatchEvent(new Event('input')); 1")
    # The next question takes them again, once.
    client.receive({"event": {"type": "approval_closed", "request_id": "q1"}})
    assert wait_for(lambda: not run_js(window, WAITS))
    client.receive({"approval": {**ASKED, "request_id": "q2", "id": "q2"}})
    assert wait_for(lambda: focused(window) == "question")


@pytest.mark.parametrize("field", ["message box", "field of the panel"])
def test_a_question_never_takes_the_keys_from_someone_who_is_writing(task, field):
    window, client = task
    if field == "message box":
        where = BOX
    else:
        window.controller.open_work("activity")
        assert wait_for(lambda: run_js(window, "!!document.querySelector('#work .work-body')"))
        where = "document.querySelector('#work .work-body input.probe')"
        run_js(
            window,
            "(() => { const field = document.createElement('input'); field.className = 'probe';"
            " document.querySelector('#work .work-body').appendChild(field); return 1; })()",
        )
    run_js(window, f"{where}.focus(); 1")
    QTest.keyClicks(proxy(window), "keep the ")
    client.receive({"approval": ASKED})
    assert takes_answers(window)
    ticks(window)
    QTest.keyClicks(proxy(window), "old names")
    assert wait_for(lambda: run_js(window, f"{where}.value") == "keep the old names")
    assert client.sent("approve") == []
    # What the runtime puts back into the message box leaves the field its keys too.
    window.view.set_draft("put back")
    assert wait_for(lambda: run_js(window, f"{BOX}.value") == "put back")
    assert focused(window) == ("TEXTAREA" if field == "message box" else "INPUT")
