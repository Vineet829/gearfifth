"""Qt for the web window's Python side: the controller's thread and timers, and
the watch on key and mouse input that the answer gate counts."""

from __future__ import annotations

import threading
from collections.abc import Callable

from PySide6.QtCore import QEvent, QObject, Qt, QTimer, Signal
from PySide6.QtWidgets import QWidget

from ..crash import record_crash
from .gate import InputTracker
from .sessions import SessionListError, list_sessions


class TimerHandle:
    """One timer; it is deleted once it fired or was cancelled."""

    def __init__(self, timer: QTimer):
        self.timer: QTimer | None = timer

    def cancel(self) -> None:
        timer, self.timer = self.timer, None
        if timer is not None:
            timer.stop()
            timer.deleteLater()


class QtLoop(QObject):
    """Runs callables on the window's thread; ``post`` is safe from any thread."""

    posted = Signal(object)

    def __init__(self, on_error: Callable[[str], None] | None = None):
        super().__init__()
        self.on_error = on_error
        self.posted.connect(self._run, Qt.ConnectionType.QueuedConnection)

    def post(self, callback: Callable[[], None]) -> None:
        self.posted.emit(callback)

    def _run(self, callback) -> None:
        try:
            callback()
        except Exception as error:  # a window callback must not end the app
            self.failed(error)

    def failed(self, error: Exception) -> None:
        """Save a crash record; the window stays open and says where it is."""
        message = record_crash(error, "gearfifth-app")
        if self.on_error is not None:
            self.on_error(message)

    def schedule(self, seconds: float, callback: Callable[[], None]) -> TimerHandle:
        timer = QTimer(self)
        timer.setSingleShot(True)
        handle = TimerHandle(timer)

        def fire():
            handle.cancel()
            self._run(callback)

        timer.timeout.connect(fire)
        timer.start(max(0, int(seconds * 1000)))
        return handle

    def load_sessions(self, workspace, done) -> None:
        """List the folder's sessions on a worker thread; ``done`` runs here."""

        def work():
            try:
                rows, message = list_sessions(workspace), ""
            except SessionListError as error:
                rows, message = None, str(error)
            try:
                self.post(lambda: done(rows, message))
            except RuntimeError:
                pass  # The window closed while the list was read.

        threading.Thread(target=work, name="gearfifth-app-sessions", daemon=True).start()


def _value(item) -> int:
    return item.value if hasattr(item, "value") else int(item)


def key_name(event) -> str:
    return f"key:{_value(event.key())}"


def mouse_name(event) -> str:
    return f"mouse:{_value(event.button())}"


class InputWatcher(QObject):
    """An application-wide event filter that feeds an ``InputTracker``.

    Qt hands a key or mouse event that a widget does not take on to its parent, and
    this filter sees each of those deliveries. An event is counted at its first
    delivery only: the same event passed on to an ancestor of the widget that saw it
    is skipped.
    """

    KEYS = {QEvent.Type.KeyPress, QEvent.Type.KeyRelease}
    BUTTONS = {
        QEvent.Type.MouseButtonPress,
        QEvent.Type.MouseButtonDblClick,
        QEvent.Type.MouseButtonRelease,
    }

    def __init__(self, tracker: InputTracker):
        super().__init__()
        self.tracker = tracker
        self.last = None  # (signature, the widget that saw it first)

    def _first(self, signature, watched: QWidget) -> bool:
        if self.last is not None and self.last[0] == signature:
            earlier = self.last[1]
            try:
                if watched is not earlier and watched.isAncestorOf(earlier):
                    return False
            except RuntimeError:
                pass
        self.last = (signature, watched)
        return True

    def eventFilter(self, watched, event):
        kind = event.type()
        if not isinstance(watched, QWidget):
            return False
        if kind in self.KEYS:
            name = key_name(event)
            signature = (kind, name, event.isAutoRepeat(), event.timestamp())
            if self._first(signature, watched):
                if kind == QEvent.Type.KeyPress:
                    self.tracker.down(name, repeat=event.isAutoRepeat())
                elif not event.isAutoRepeat():
                    self.tracker.up(name)
        elif kind in self.BUTTONS:
            point = event.globalPosition()
            name = mouse_name(event)
            signature = (kind, name, event.timestamp(), round(point.x()), round(point.y()))
            if self._first(signature, watched):
                if kind == QEvent.Type.MouseButtonRelease:
                    self.tracker.up(name)
                else:
                    self.tracker.down(name)
        return False
