"""Qt for the app's tests: the offscreen platform only, one application per process.

Import this module after ``pytest.importorskip("PySide6.QtWidgets")``. No window is
ever shown on the real display: the platform is set to ``offscreen`` before Qt is
loaded, and ``application`` checks it again before it creates the application.
"""

from __future__ import annotations

import os
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace

os.environ["QT_QPA_PLATFORM"] = "offscreen"

from app_replay import PROJECT, ReplayClient, recording  # noqa: E402
from PySide6.QtTest import QTest  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

OPTIONS = {
    "workspace": Path(PROJECT),
    "session_id": None,
    "mode": "build",
    "provider": "openai-compatible",
    "model": "offline-fixture",
    "endpoint": "http://127.0.0.1:8000/v1",
}


def application() -> QApplication:
    if os.environ.get("QT_QPA_PLATFORM") != "offscreen":
        raise RuntimeError("The app's tests run only on the offscreen platform")
    existing = QApplication.instance()
    if existing is not None:
        return existing
    try:
        # The web interface's scheme must be known before the application exists.
        from gearfifth.app.webapp import prepare

        prepare()
    except ImportError:
        pass
    created = QApplication(["gearfifth-app-tests"])
    created.setStyle("Fusion")
    return created


def wait_for(condition, timeout: float = 10.0, step_ms: int = 10) -> bool:
    """Run the event loop until ``condition()`` holds; False after ``timeout`` seconds."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if condition():
            return True
        QTest.qWait(step_ms)
    return bool(condition())


def web_window(
    *recordings,
    theme="light",
    size=(1200, 800),
    sessions=None,
    settings_path=None,
    zoom=1.0,
    **options,
):
    """The web interface's window with the runtime's stand-in, loaded and ready:
    the page has asked for the state. Its settings file is a temporary one."""
    application()
    if settings_path is None:
        settings_path = Path(tempfile.mkdtemp(prefix="gearfifth-app-test-")) / "app.json"
    from gearfifth.app.webapp import WebWindow

    queue = list(recordings)
    clients: list[ReplayClient] = []

    def start(receive):
        if queue:
            client = ReplayClient(receive, recording(queue.pop(0)))
        else:
            client = ReplayClient(receive, [], silent=True)
        clients.append(client)
        return client

    window = WebWindow(
        SimpleNamespace(**{**OPTIONS, **options}),
        start_client=start,
        theme=theme,
        load_sessions=False,
        settings_path=settings_path,
        zoom=zoom,
    )
    if sessions is not None:
        window.controller.load_sessions = lambda workspace, done: done(sessions, "")
    window.controller.workspace = Path(PROJECT)
    window.asked = []

    def confirm(title, text, yes):
        window.asked.append(title)
        return window.answer_to_confirm

    window.answer_to_confirm = False
    window.confirm = confirm
    window.opened = []
    window.open_url = lambda url: window.opened.append(url.toString())
    window.resize(*size)
    window.show()
    window.activateWindow()
    if not wait_for(lambda: window.ready, timeout=30):
        raise RuntimeError("the page did not load: " + "; ".join(window.page.console[-5:]))
    return window, clients


def run_js(window, script: str, timeout: float = 10.0):
    """Run ``script`` in the page and wait for its result."""
    box = {}
    window.page.runJavaScript(script, 0, lambda value: box.setdefault("value", value))
    wait_for(lambda: "value" in box, timeout=timeout)
    return box.get("value")


def dispose(window) -> None:
    """Close ``window`` and free it now, not at the interpreter's exit: the web
    engine's objects must go while the application still runs."""
    from PySide6.QtCore import QEvent

    window.answer_to_confirm = True
    window.close()
    window.deleteLater()
    QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    QApplication.processEvents()
