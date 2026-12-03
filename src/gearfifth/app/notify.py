"""System notifications for the window: a task ended or a question waits while the
window is not in front.

Qt's system tray support shows them: on macOS through the system's notification
centre, on Linux through the desktop's notification service (the freedesktop
D-Bus one, where a tray or status-notifier host is running). Each system's own
notification settings decide whether and how one is shown. The tray icon is shown
only while a notification is out and goes when the window is in front again.
Where the platform has no such support, nothing is shown, and the window still
asks for attention (the Dock icon bounces on macOS; the taskbar entry is marked
on Linux).
"""

from __future__ import annotations

from collections.abc import Callable

from PySide6.QtCore import QObject
from PySide6.QtGui import QGuiApplication
from PySide6.QtWidgets import QSystemTrayIcon

from .icon import app_icon


class Notifier(QObject):
    """Shows one plain line; ``clicked`` runs when the person clicks it."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.tray: QSystemTrayIcon | None = None
        self.clicked: Callable[[], None] | None = None

    def available(self) -> bool:
        # A window drawn without a display (offscreen, as in tests) notifies nobody.
        if QGuiApplication.platformName() in {"offscreen", "minimal"}:
            return False
        return QSystemTrayIcon.isSystemTrayAvailable() and QSystemTrayIcon.supportsMessages()

    def show(self, line: str, clicked: Callable[[], None]) -> bool:
        if not self.available():
            return False
        if self.tray is None:
            self.tray = QSystemTrayIcon(app_icon(), self)  # the app's own icon
            self.tray.setToolTip("Gear Fifth")
            self.tray.messageClicked.connect(self._clicked)
            self.tray.activated.connect(lambda _reason: self._clicked())
        self.clicked = clicked
        self.tray.show()
        self.tray.showMessage(line, "", self.tray.icon(), 10_000)
        return True

    def _clicked(self) -> None:
        clicked, self.clicked = self.clicked, None
        self.withdraw()
        if clicked is not None:
            clicked()

    def withdraw(self) -> None:
        """The window is in front again: the icon goes."""
        self.clicked = None
        if self.tray is not None and self.tray.isVisible():
            self.tray.hide()
