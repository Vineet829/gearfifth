"""The desktop app's window: a native window whose content is the app's own page,
drawn by Qt's web engine, talking to Python over one small channel.

The page comes from the package through the ``gearfifth-app`` scheme; it cannot
navigate anywhere else, open windows or reach the network. Python sends it state
(``webstate``) and takes back intents, which ``webstate.parse_intent`` checks
before the controller sees them. Every decision stays in the runtime, the
controller and the view model; the answer gate's timing is enforced here, on input
Python sees itself, whatever the page reports.
"""

from __future__ import annotations

import json
import math
import os
import sys
import time
from importlib import resources
from pathlib import Path

from PySide6.QtCore import (
    QBuffer,
    QByteArray,
    QEvent,
    QIODevice,
    QObject,
    Qt,
    QTimer,
    QUrl,
    Signal,
    Slot,
)
from PySide6.QtGui import QColor, QDesktopServices, QGuiApplication
from PySide6.QtWidgets import QApplication, QFileDialog, QMainWindow, QMessageBox

SCHEME = b"gearfifth-app"
HOST = "app"
FILES = {
    "index.html": "text/html",
    "app.css": "text/css",
    "app.js": "text/javascript",
    "activity.js": "text/javascript",
    "timelines.js": "text/javascript",
    "jobs.js": "text/javascript",
    "qwebchannel.js": "text/javascript",
}
QUESTION_KEYS = {
    "y": ("key:89",),
    "s": ("key:83",),
    "n": ("key:78",),
    "enter": ("key:16777220", "key:16777221"),
    "space": ("key:32",),
}
FLUSH_MS = 40  # changes to one item within this time go to the page together
# The whole page is drawn this much larger than its CSS sizes: text, spacing and controls
# alike, as a browser's zoom does. This is 100 % of the zoom setting (View → Zoom In,
# Zoom Out, Actual Size), which multiplies it; the text size setting multiplies on top.
ZOOM = 1.2
# The least room the page lays out in, in its own points. The window is never made
# smaller than this times the zoom, so a larger zoom keeps a usable window; never
# below 900 by 600 points, and never beyond the screen.
PAGE_MIN = (640, 400)
WINDOW_MIN = (900, 600)


def minimum_size(factor: float, screen: tuple[int, int] | None = None) -> tuple[int, int]:
    """The window's smallest size at the zoom ``factor`` on a screen of ``screen`` points."""
    width, height = (
        max(least, math.ceil(page * factor - 1e-9))
        for least, page in zip(WINDOW_MIN, PAGE_MIN, strict=True)
    )
    if screen is not None:
        width = min(width, max(WINDOW_MIN[0], screen[0]))
        height = min(height, max(WINDOW_MIN[1], screen[1]))
    return width, height


def prepare() -> None:
    """What must happen before the application object exists: the page's scheme."""
    from PySide6.QtWebEngineCore import QWebEngineUrlScheme

    if QWebEngineUrlScheme.schemeByName(QByteArray(SCHEME)).name() == QByteArray(SCHEME):
        return
    scheme = QWebEngineUrlScheme(QByteArray(SCHEME))
    scheme.setSyntax(QWebEngineUrlScheme.Syntax.Host)
    scheme.setFlags(
        QWebEngineUrlScheme.Flag.SecureScheme
        | QWebEngineUrlScheme.Flag.LocalScheme
        | QWebEngineUrlScheme.Flag.LocalAccessAllowed
    )
    QWebEngineUrlScheme.registerScheme(scheme)
    if QGuiApplication.instance() is None:
        QApplication.setAttribute(Qt.ApplicationAttribute.AA_ShareOpenGLContexts)
    if os.environ.get("QT_QPA_PLATFORM") == "offscreen":
        # Without a display there is no GPU to draw with.
        flags = os.environ.get("QTWEBENGINE_CHROMIUM_FLAGS", "")
        if "--disable-gpu" not in flags:
            os.environ["QTWEBENGINE_CHROMIUM_FLAGS"] = (flags + " --disable-gpu").strip()


def asset(name: str) -> bytes | None:
    """One of the page's own files; nothing else is served."""
    if name not in FILES:
        return None
    if name == "qwebchannel.js":
        from PySide6.QtCore import QFile

        file = QFile(":/qtwebchannel/qwebchannel.js")
        if not file.open(QIODevice.OpenModeFlag.ReadOnly):
            return None
        data = bytes(file.readAll())
        file.close()
        return data
    return resources.files("gearfifth.app").joinpath("web", name).read_bytes()


def _engine():
    from PySide6.QtWebChannel import QWebChannel
    from PySide6.QtWebEngineCore import (
        QWebEnginePage,
        QWebEngineProfile,
        QWebEngineSettings,
        QWebEngineUrlRequestJob,
        QWebEngineUrlSchemeHandler,
    )
    from PySide6.QtWebEngineWidgets import QWebEngineView

    class Files(QWebEngineUrlSchemeHandler):
        """Serves the page's own files and nothing else."""

        def requestStarted(self, job):
            url = job.requestUrl()
            name = url.path().lstrip("/") or "index.html"
            data = asset(name) if url.host() == HOST and job.requestMethod() == b"GET" else None
            if data is None:
                job.fail(QWebEngineUrlRequestJob.Error.UrlNotFound)
                return
            buffer = QBuffer(job)
            buffer.setData(QByteArray(data))
            buffer.open(QIODevice.OpenModeFlag.ReadOnly)
            job.reply(QByteArray(FILES[name].encode()), buffer)

    class Page(QWebEnginePage):
        """The page stays the app's: no navigation away, no new windows."""

        def __init__(self, profile, parent=None):
            super().__init__(profile, parent)
            self.console: list[str] = []
            self.refused: list[str] = []

        def acceptNavigationRequest(self, url, kind, main_frame):
            own = url.scheme() == SCHEME.decode() and url.host() == HOST
            if own and kind in (
                QWebEnginePage.NavigationType.NavigationTypeTyped,
                QWebEnginePage.NavigationType.NavigationTypeReload,
                QWebEnginePage.NavigationType.NavigationTypeOther,
            ):
                return True
            self.refused.append(url.toString())
            return False

        def createWindow(self, kind):
            return None

        def javaScriptConsoleMessage(self, level, message, line, source):
            self.console.append(f"{source}:{line}: {message}")

    return QWebChannel, QWebEngineProfile, QWebEngineSettings, QWebEngineView, Files, Page


class DropWatcher(QObject):
    """Files dragged over the window: the page shows whether they can be attached,
    and a drop puts their ``@path`` words in the message box (``inputs.drop_verdict``).
    The web engine never sees the drop, so nothing navigates or uploads."""

    def __init__(self, window):
        super().__init__(window)
        self.window = window

    def verdict(self, mime):
        from .inputs import drop_verdict

        urls = list(mime.urls())
        paths = [url.toLocalFile() for url in urls if url.isLocalFile()]
        return drop_verdict(paths, self.window.controller.workspace, len(urls) - len(paths))

    def eventFilter(self, watched, event):
        kind = event.type()
        if kind in (QEvent.Type.DragEnter, QEvent.Type.DragMove, QEvent.Type.Drop):
            mime = event.mimeData()
            if mime is None or not mime.hasUrls():
                return False
            verdict = self.verdict(mime)
            event.setDropAction(Qt.DropAction.CopyAction)
            event.accept()
            if kind == QEvent.Type.DragEnter:
                self.window.post(
                    {"type": "drop", "phase": "over", "ok": verdict.ok, "text": verdict.line}
                )
            elif kind == QEvent.Type.Drop:
                self.window.post({"type": "drop", "phase": "leave"})
                if verdict.ok:
                    self.window.post({"type": "insert", "text": verdict.text})
                else:
                    self.window.toast(verdict.line, error=True)
            return True
        if kind == QEvent.Type.DragLeave:
            self.window.post({"type": "drop", "phase": "leave"})
            return True
        return False


class Bridge(QObject):
    """The channel's one object: ``message`` carries JSON to the page; ``send``
    carries the page's intents to Python."""

    message = Signal(str)

    def __init__(self, receive):
        super().__init__()
        self.receive = receive

    @Slot(str)
    def send(self, text: str) -> None:
        self.receive(text)


class WebWindow(QMainWindow):
    def __init__(
        self,
        options,
        *,
        start_client=None,
        loop=None,
        theme: str | None = None,
        load_sessions: bool = True,
        settings_path: Path | None = None,
        started: float | None = None,
        zoom: float = ZOOM,
    ):
        super().__init__()
        self.timing = {"process": started if started is not None else time.perf_counter()}
        self.timing["window"] = time.perf_counter()
        from ..client import BackendClient
        from .controller import AppController
        from .gate import InputTracker
        from .qtsupport import InputWatcher, QtLoop
        from .settings import default_path, load, open_defaults
        from .view_model import ViewModel

        QWebChannel, QWebEngineProfile, QWebEngineSettings, QWebEngineView, Files, Page = _engine()
        self.setWindowTitle("Gear Fifth")
        from .icon import app_icon

        self.setWindowIcon(app_icon())
        self.settings_path = Path(settings_path) if settings_path else default_path()
        self.settings = load(self.settings_path)
        self.zoom = zoom  # the factor for 100 %
        self.fit_minimum()
        self.forced_theme = theme
        self.loop = loop or QtLoop()
        self.loop.on_error = lambda message: self.toast(message, error=True)
        self.view = ViewModel()
        self.tracker = InputTracker()
        # Keys and buttons are watched where the web view receives them (not with an
        # application-wide filter, which the web engine's own objects do not bear).
        self.watcher = InputWatcher(self.tracker)
        self.dropper = DropWatcher(self)
        self.watched: set[int] = set()
        self.controller = AppController(
            self.view,
            options,
            start_client=start_client or (lambda receive: BackendClient(receive)),
            post=self.loop.post,
            schedule=self.loop.schedule,
            load_sessions=self.loop.load_sessions if load_sessions else None,
        )
        self.controller.jobs.window_shown = self.can_be_seen
        self.controller.defaults = open_defaults(self.settings)
        self.controller.strict_default = self.settings.default_strict
        if getattr(self.settings, "replaced", ""):
            # Said once, with what the session opens with; saved again without it.
            earlier = getattr(options, "old_option_lines", None) or []
            options.old_option_lines = [*earlier, self.settings.replaced]
            self.save_settings()
        self.view.work.view = self.settings.work_view  # the panel's last view
        self.open_url = QDesktopServices.openUrl
        self.confirm = self._confirm
        self.pick_folder = self._pick_folder
        self.gates: dict[int, object] = {}
        self.seen: dict[int, bool] = {}
        self.early: set[int] = set()
        self.told: dict[int, bool] = {}
        self._branch_question: dict | None = None
        self._branch_card = 0
        self.refused: list[str] = []
        self.sent: list[dict] = []
        self.ready = False
        self.queue: list[str] = []
        self.dirty: dict[int, object] = {}
        self.flush_timer = QTimer(self)
        self.flush_timer.setSingleShot(True)
        self.flush_timer.timeout.connect(self._flush)
        self.gate_timer = QTimer(self)
        self.gate_timer.setInterval(100)
        self.gate_timer.timeout.connect(self._watch_gates)
        self.merged = self._merge_title_bar()

        # Off the record: nothing is kept on disk. The profile must outlive its page,
        # so it becomes the window's last child below and is freed after the page.
        self.profile = QWebEngineProfile()
        self.files = Files(self.profile)
        self.profile.installUrlSchemeHandler(QByteArray(SCHEME), self.files)
        self.page = Page(self.profile, self)
        settings = self.page.settings()
        for attribute, value in (
            (QWebEngineSettings.WebAttribute.LocalContentCanAccessRemoteUrls, False),
            (QWebEngineSettings.WebAttribute.LocalContentCanAccessFileUrls, False),
            (QWebEngineSettings.WebAttribute.JavascriptCanOpenWindows, False),
            (QWebEngineSettings.WebAttribute.JavascriptCanAccessClipboard, False),
            (QWebEngineSettings.WebAttribute.PluginsEnabled, False),
            (QWebEngineSettings.WebAttribute.PdfViewerEnabled, False),
            (QWebEngineSettings.WebAttribute.NavigateOnDropEnabled, False),
            (QWebEngineSettings.WebAttribute.AllowRunningInsecureContent, False),
            (QWebEngineSettings.WebAttribute.ErrorPageEnabled, False),
        ):
            settings.setAttribute(attribute, value)
        self.bridge = Bridge(self._intent)
        self.bridge.setParent(self)
        self.channel = QWebChannel(self.page)
        self.channel.registerObject("bridge", self.bridge)
        self.page.setWebChannel(self.channel)
        self.web = QWebEngineView(self)
        self.web.setPage(self.page)
        # Set before the page loads, so it is drawn at the chosen zoom from the start.
        self.page.setZoomFactor(self.zoom_factor())
        self.web.setContextMenuPolicy(Qt.ContextMenuPolicy.NoContextMenu)
        self.setCentralWidget(self.web)
        self.profile.setParent(self)
        self.watcher.setParent(self)
        self.web.installEventFilter(self.watcher)
        self.page.loadFinished.connect(lambda _ok: self._watch_input())
        # A load can reset the zoom; set it again once the page is there.
        self.page.loadFinished.connect(lambda _ok: self.page.setZoomFactor(self.zoom_factor()))
        self._colours()
        from .notify import Notifier

        self.notifier = Notifier(self)
        self.view.listen(self._on_view)
        self.page.load(QUrl(f"{SCHEME.decode()}://{HOST}/index.html"))
        if len(self.settings.geometry) == 4:
            x, y, width, height = self.settings.geometry
            least = self.minimumSize()
            self.setGeometry(x, y, max(least.width(), width), max(least.height(), height))

    def _watch_input(self) -> None:
        """Watch the widgets the web view draws into: they get the keys and clicks."""
        from PySide6.QtWidgets import QWidget

        targets = [self.web.focusProxy(), *self.web.findChildren(QWidget)]
        for target in targets:
            if target is not None and id(target) not in self.watched:
                self.watched.add(id(target))
                target.installEventFilter(self.watcher)
                target.installEventFilter(self.dropper)
                target.setAcceptDrops(True)

    # ------------------------------------------------------------------ the look

    def theme_name(self) -> str:
        appearance = self.forced_theme or self.settings.appearance
        if appearance in {"light", "dark"}:
            return appearance
        scheme = QGuiApplication.styleHints().colorScheme()
        return "dark" if scheme == Qt.ColorScheme.Dark else "light"

    def _colours(self) -> None:
        page = "#1f1e1c" if self.theme_name() == "dark" else "#fbfaf8"
        self.page.setBackgroundColor(QColor(page))

    def _merge_title_bar(self) -> bool:
        """On macOS the title area can be part of the window: the three buttons sit
        on the sidebar and the page leaves them room. Off when the setting or the
        GEARFIFTH_APP_TITLE_BAR=standard environment variable says so, and whenever the
        system call is missing or fails: then the window keeps its own title bar."""
        from .settings import TITLE_BAR_ENV

        if sys.platform != "darwin" or QGuiApplication.platformName() == "offscreen":
            return False
        if os.environ.get(TITLE_BAR_ENV, "").strip().lower() == "standard":
            return False
        if self.settings.title_bar != "merged":
            return False
        expanded = getattr(Qt.WindowType, "ExpandedClientAreaHint", None)
        clear = getattr(Qt.WindowType, "NoTitleBarBackgroundHint", None)
        if expanded is None or clear is None:
            return False
        try:
            self.setWindowFlag(expanded, True)
            self.setWindowFlag(clear, True)
        except Exception:  # noqa: BLE001 - any failure keeps the standard title bar
            try:
                self.setWindowFlag(expanded, False)
                self.setWindowFlag(clear, False)
            except Exception:  # noqa: BLE001
                pass
            return False
        return True

    def title_inset(self) -> list[int]:
        """Room at the top for the window's buttons, only while the merged title
        area is really in effect (the system reports a top safe area)."""
        if not self.merged:
            return [0, 0]
        handle = self.windowHandle()
        try:
            top = handle.safeAreaMargins().top() if handle is not None else 0
        except Exception:  # noqa: BLE001
            top = 0
        return [0, top] if top > 0 else [0, 0]

    def zoom_factor(self) -> float:
        """Qt's zoom for the page: the app's usual factor times the zoom setting."""
        return self.zoom * self.settings.zoom / 100

    def fit_minimum(self) -> None:
        """The window's smallest size for the zoom (see ``minimum_size``)."""
        screen = self.screen() or QGuiApplication.primaryScreen()
        area = screen.availableGeometry() if screen is not None else None
        self.setMinimumSize(
            *minimum_size(self.zoom_factor(), (area.width(), area.height()) if area else None)
        )

    def set_zoom(self, percent: int, *, note: bool = False) -> None:
        """The whole window at ``percent`` of its usual size, saved for the next start.
        With ``note`` the page shows the percent for a moment, as a browser does."""
        from .settings import ZOOM_STEPS

        if percent not in ZOOM_STEPS:
            return
        if percent != self.settings.zoom:
            self.settings.zoom = percent
            self.save_settings()
            self.fit_minimum()
            self.page.setZoomFactor(self.zoom_factor())
            self._post_settings()
        if note:
            self.post({"type": "zoom", "percent": percent})

    def zoom_by(self, direction: int, *, note: bool = True) -> None:
        """One step larger (1), smaller (-1), or the usual size (0)."""
        from .settings import zoom_step

        self.set_zoom(zoom_step(self.settings.zoom, direction), note=note)

    def look(self) -> dict:
        from .settings import motion_allowed, system_reduces_motion

        offscreen = QGuiApplication.platformName() == "offscreen"
        moving = motion_allowed(
            self.settings, (lambda: False) if offscreen else system_reduces_motion
        )
        return {
            "theme": self.theme_name(),
            "motion": "on" if moving else "off",
            "platform": "mac" if sys.platform == "darwin" else "other",
            "inset": self.title_inset(),
        }

    # ------------------------------------------------------------------ to the page

    def post(self, message: dict) -> None:
        # A checkpoint path can contain surrogate-escaped filesystem bytes.
        # An ASCII JSON escape lets it round-trip through the Qt string unchanged.
        paths = message.get("type") in {"work", "state", "activity"}
        text = json.dumps(message, ensure_ascii=paths)
        recorded = message
        if "timelines" in (work := message.get("work", {})):
            # The work model owns the current graph. The diagnostic history needn't
            # keep hundreds of old graphs or copies of previously reviewed files.
            recorded = {**message, "work": {k: v for k, v in work.items() if k != "timelines"}}
        elif rows := message.get("packet", {}).get("rows"):
            # Nor the record's rows: the page has them.
            recorded = {**message, "packet": {**message["packet"], "rows": len(rows)}}
        self.sent.append(recorded)
        if len(self.sent) > 400:
            del self.sent[:200]
        if self.ready:
            self.bridge.message.emit(text)
        else:
            self.queue.append(text)

    def _snapshot(self) -> dict:
        from .. import __version__
        from ..terminal_style import MODE_DESCRIPTIONS
        from .webstate import commands_data, settings_data, snapshot
        from .words import AUTO_TIP

        state = snapshot(
            self.view,
            self._gate_states(),
            modes=MODE_DESCRIPTIONS,
            auto_tip=AUTO_TIP,
            commands=commands_data(),
            settings=settings_data(self.settings),
            sidebar_open=self.settings.sidebar_open,
            work=self._work_data(),
            version=__version__,
            merged=self.merged,
            **self.look(),
        )
        self._name_window(state["sessions"]["title"])
        return state

    def _gate_states(self) -> dict:
        return {
            identifier: {"ready": gate.ready(), "early": identifier in self.early}
            for identifier, gate in self.gates.items()
        }

    def in_front(self) -> bool:
        """Whether the person sees the window: shown, not minimised, the active one."""
        return self.isVisible() and not self.isMinimized() and self.isActiveWindow()

    def _attention(self, attention) -> None:
        """A task ended or a question waits while the window is not in front: the
        system shows one plain line; clicking it brings the window back on that
        session. Nothing when the window is in front."""
        if self.in_front():
            return
        QApplication.alert(self)  # the Dock icon bounces; the taskbar entry is marked
        self.notifier.show(attention.text, lambda: self.bring_back(attention.session))

    def bring_back(self, session: str | None = None) -> None:
        """The window in front, on ``session`` when another one is open now."""
        if self.isMinimized():
            self.showNormal()
        self.show()
        self.raise_()
        self.activateWindow()
        if session and session != self.view.current_session:
            self.open_session(session)

    def _on_view(self, name: str, item) -> None:
        from .view_model import ApprovalCard, ToolStep, UserMessage

        if name == "attention" and item is not None:
            self._attention(item)
            return
        from .webstate import (
            controls_data,
            item_data,
            models_data,
            status_data,
        )

        if name in {"added", "changed"} and item is not None:
            if isinstance(item, (ToolStep, ApprovalCard)) and item.group is not None:
                group = self.view.group_of(item)
                if group is None:
                    return
                item = group
            if name == "added":
                self._flush()
                self._track_questions(item)
                self.post(
                    {"type": "item", "op": "add", "item": item_data(item, self._gate_states())}
                )
                if isinstance(item, UserMessage) and not any(
                    isinstance(other, UserMessage) for other in self.view.items if other is not item
                ):
                    # The first message names the open session at once.
                    self._post_sessions()
            else:
                self.dirty[item.id] = item
                if not self.flush_timer.isActive():
                    self.flush_timer.start(FLUSH_MS)
        elif name == "removed" and item is not None:
            self.dirty.pop(item.id, None)
            self.post({"type": "item", "op": "remove", "id": item.id})
        elif name == "reset":
            self.dirty.clear()
            self.post({"type": "item", "op": "reset"})
        elif name == "status":
            self.post({"type": "status", "status": status_data(self.view)})
        elif name == "controls":
            if self.view.controls.ready:
                self.timing.setdefault("usable", time.perf_counter())
                self._report_timing()
            self.post({"type": "controls", "controls": controls_data(self.view)})
        elif name == "sessions":
            self._post_sessions()
        elif name == "models":
            self.post({"type": "models", "models": models_data(self.view)})
        elif name == "work":
            self._post_work()
        elif name == "activity":
            self.post({"type": "activity", **item})
        elif name == "draft":
            self.post({"type": "draft", "text": self.view.draft})
        elif name == "notice" and item is not None:
            self.toast(item.text, error=item.tone == "error")
        elif name == "quit":
            QTimer.singleShot(0, self.close)

    def _post_sessions(self) -> None:
        """The folder's sessions to the page; the window's title follows the open one."""
        from .webstate import sessions_data

        data = sessions_data(self.view)
        self.post({"type": "sessions", "sessions": data})
        self._name_window(data["title"])

    def _name_window(self, title: str) -> None:
        self.setWindowTitle(f"{title} — Gear Fifth" if title else "Gear Fifth")

    def _flush(self) -> None:
        from .webstate import item_data

        dirty, self.dirty = self.dirty, {}
        for item in dirty.values():
            if item in self.view.items:
                self._track_questions(item)
                self.post(
                    {"type": "item", "op": "change", "item": item_data(item, self._gate_states())}
                )

    def toast(self, text: str, *, error: bool = False) -> None:
        self.post({"type": "toast", "text": text, "error": error})

    # ------------------------------------------------------------------ questions

    def _track_questions(self, item) -> None:
        from .gate import AnswerGate
        from .view_model import StepGroup

        if not isinstance(item, StepGroup):
            return
        for card in item.questions:
            if card.state == "open" and card.id not in self.gates:
                self.gates[card.id] = AnswerGate(tracker=self.tracker)
                self.seen[card.id] = False
            elif card.state != "open" and card.id in self.gates:
                self.gates.pop(card.id).hidden()
                self.seen.pop(card.id, None)
                self.early.discard(card.id)
        if self.gates and not self.gate_timer.isActive():
            self.gate_timer.start()

    def can_be_seen(self) -> bool:
        """Whether any of the window can be on the screen, in front or not."""
        handle = self.windowHandle()
        return (
            self.isVisible() and not self.isMinimized() and (handle is None or handle.isExposed())
        )

    def window_shown(self) -> bool:
        handle = self.windowHandle()
        return (
            self.isVisible()
            and self.isActiveWindow()
            and not self.isMinimized()
            and (handle is None or handle.isExposed())
        )

    def _watch_gates(self) -> None:
        """Count a question's time only while the person can see it."""
        if not self.gates:
            self.gate_timer.stop()
            return
        shown = self.window_shown()
        for identifier, gate in self.gates.items():
            if shown and self.seen.get(identifier):
                gate.shown()
            else:
                gate.hidden()
            # Readiness comes with time: tell the page whenever it differs from
            # what the page was last told.
            if gate.ready() != self.told.get(identifier, False):
                self._post_gate(identifier)

    def _post_gate(self, identifier: int) -> None:
        gate = self.gates.get(identifier)
        if gate is not None:
            self.told[identifier] = gate.ready()
            self.post(
                {
                    "type": "gate",
                    "id": identifier,
                    "ready": gate.ready(),
                    "early": identifier in self.early,
                }
            )

    def _answer(self, fields: dict) -> None:
        card = self.controller.approval
        identifier = fields["id"]
        gate = self.gates.get(identifier)
        branch = self._branch_question if identifier == self._branch_card else None
        if gate is None or (not branch and (card is None or card.id != identifier)):
            return
        by = fields["by"]
        if by == "mouse":
            taken = gate.released_press("mouse:1")
        elif by == "key":
            names = QUESTION_KEYS[fields["key"]]
            name = max(names, key=lambda entry: self.tracker.last.get(entry, -1.0))
            taken = gate.released_press(name)
        else:
            taken = gate.activation()
        if not taken:
            self.early.add(identifier)
            self._post_gate(identifier)
            return
        self.early.discard(identifier)
        choice = fields["choice"]
        if branch:
            self.controller.timeline(
                {
                    "action": "review",
                    **branch,
                    "decision": "deny" if choice == "deny" else "approve",
                    "scope": "session" if choice == "session" else "once",
                }
            )
        elif self.controller.answer(card, choice):
            self.post({"type": "focus"})

    # ------------------------------------------------------------------ from the page

    def _intent(self, text: str) -> None:
        from .webstate import link_allowed, parse_intent

        intent = parse_intent(text)
        if intent is None:
            self.refused.append(text[:200])
            return
        kind, fields = intent.kind, intent.fields
        controller = self.controller
        if kind == "ready":
            self._watch_input()
            self.timing.setdefault("page", time.perf_counter())
            self.ready = True
            self.queue.clear()
            self.post(self._snapshot())
        elif kind == "draft":
            self.view.draft = fields["text"]
        elif kind == "send":
            self.view.draft = fields["text"]
            if controller.submit():
                self.post({"type": "draft", "text": ""})
        elif kind == "stop":
            controller.stop()
        elif kind == "answer":
            self._answer(fields)
        elif kind == "seen":
            if fields["id"] in self.gates:
                self.seen[fields["id"]] = fields["visible"]
                self._watch_gates()
        elif kind == "mode":
            # Docs mode is turned on with /docs only, as in the terminal.
            if fields["mode"] in self.view.controls.modes:
                controller.set_mode(fields["mode"])
        elif kind == "approval":
            controller.set_approval(fields["mode"])
        elif kind == "models":
            controller.open_models()
        elif kind == "close_models":
            controller.close_models()
        elif kind == "model":
            controller.choose_model(fields["name"], in_use=fields.get("in_use", False))
        elif kind == "fold":
            group = next((item for item in self.view.items if item.id == fields["id"]), None)
            if group is not None and group.kind == "steps":
                self.view.toggle_fold(group)
        elif kind == "steps":
            # Ctrl+O, with the terminal's line about it.
            shown = self.view.toggle_steps()
            key = control_key("O")
            if not any(item.kind == "steps" for item in self.view.items):
                self.toast(
                    "No steps yet: each task's reads, searches, edits and commands fold here"
                )
            elif shown:
                self.toast(f"Step output shown · {key} folds it again")
            else:
                self.toast(f"Step output folded · {key} shows it")
        elif kind == "details":
            step = next((step for step in self.view.steps() if step.id == fields["id"]), None)
            if step is not None:
                controller.load_details(step, next_page=fields.get("next", False))
        elif kind == "link":
            self.open_link(fields["href"])
        elif kind == "copy":
            QGuiApplication.clipboard().setText(fields["text"])
            self.toast("Copied")
        elif kind == "older":
            older = controller.history.older(fields["text"])
            if older is not None:
                self.view.set_draft(older)
        elif kind == "newer":
            newer = controller.history.newer()
            if newer is not None:
                self.view.set_draft(newer)
        elif kind == "clear_draft":
            # Ctrl+C while no task runs, as in the terminal: Up brings the draft back.
            if fields["text"].strip():
                controller.history.add(fields["text"])
                self.view.set_draft("")
                self.toast("Draft cleared · Up brings it back")
        elif kind == "new_session":
            if self._leave_running_task("Starting a new session stops the running task."):
                controller.new()
        elif kind == "open_session":
            self.open_session(fields["id"])
        elif kind == "restart":
            if not controller.has_running_timeline_agents() or self._leave_running_task(
                "Restarting ends the current runtime."
            ):
                controller.restart()
        elif kind == "attach_files":
            self.attach_files()
        elif kind == "choose_folder":
            self.choose_folder()
        elif kind == "move":
            handle = self.windowHandle()
            if self.merged and handle is not None:
                handle.startSystemMove()
        elif kind == "setting":
            self.change_setting(fields["name"], fields["text"])
        elif kind == "setting_on":
            self.change_setting(fields["name"], fields["on"])
        elif kind == "sidebar":
            if self.settings.sidebar_open != fields["open"]:
                self.settings.sidebar_open = fields["open"]
                self.save_settings()
        elif kind == "work":
            if fields["view"]:
                controller.open_work(fields["view"], job=fields.get("job"))
            else:
                controller.toggle_work()
        elif kind == "work_close":
            controller.close_work()
        elif kind == "work_refresh":
            controller.refresh_work()
        elif kind == "job_output":
            controller.jobs.open(fields["id"], fields["stream"], more=fields.get("next", False))
        elif kind == "job_stop":
            controller.jobs.stop(fields["id"])
        elif kind == "activity":
            controller.activity.submit(fields)
        elif kind == "timeline":
            controller.timeline(fields)
        elif kind == "change":
            controller.select_change(fields["path"])
        elif kind == "context_detail":
            controller.load_context_detail()
        elif kind == "strict":
            controller.set_strict(fields["on"])
        elif kind == "undo":
            controller.undo("list" if fields["list"] else "")
        elif kind == "fork":
            if self._leave_running_task("Opening a copy stops the running task."):
                controller.fork(fields["id"])
        elif kind == "open_file":
            self.open_file(fields["path"], reveal=fields.get("reveal", False))
        elif kind == "edit":
            self.edit_action(fields["action"])
        elif kind == "refresh_sessions":
            controller.refresh_sessions()
        elif kind == "leave_docs":
            controller.leave_docs()
        elif kind == "docs":
            controller.answer_docs(fields["answer"])
        elif kind == "zoom":
            # From the settings panel, which shows the percent itself.
            self.zoom_by({"in": 1, "out": -1, "reset": 0}[fields["to"]], note=False)
        elif kind == "work_width":
            width = fields["width"]
            from .settings import WORK_WIDTH

            # 0: back to the default split (a double click on the divider).
            fits = width == 0 or WORK_WIDTH[0] <= width <= WORK_WIDTH[1]
            if fits and width != self.settings.work_width:
                self.settings.work_width = width
                self.save_settings()
        _ = link_allowed

    def save_settings(self) -> None:
        from .settings import save

        save(self.settings_path, self.settings)

    def change_setting(self, name: str, value) -> None:
        """A setting from the page's settings: saved, and applied at once."""
        from .settings import open_defaults

        setattr(self.settings, name, value)
        self.settings.clean()
        self.save_settings()
        self.controller.defaults = open_defaults(self.settings)
        self.controller.strict_default = self.settings.default_strict
        if name in {"appearance", "motion"}:
            self._colours()
            self.post({"type": "theme", **self.look()})
        if name == "title_bar":
            self.toast("The title bar changes the next time the app opens.")
        self._post_settings()

    def _post_settings(self) -> None:
        from .webstate import settings_data

        self.post({"type": "settings", "settings": settings_data(self.settings)})

    def _work_data(self) -> dict:
        from .gate import AnswerGate
        from .webstate import work_data

        data = work_data(self.view)
        timelines = data.get("timelines") or {}
        review = timelines.get("review") or {}
        approval = review.get("approval")
        question = None
        if (
            data["open"]
            and data["view"] == "timelines"
            and approval
            and self.controller.session_id == timelines.get("current")
        ):
            question = {
                "source_session": self.controller.session_id,
                "branch": review["branch"],
                **{k: approval[k] for k in ("request_id", "token", "task_seq", "instance")},
            }
        if question != self._branch_question:
            if self._branch_question is not None:
                self.gates.pop(self._branch_card).hidden()
                self.seen.pop(self._branch_card, None)
                self.told.pop(self._branch_card, None)
                self.early.discard(self._branch_card)
            self._branch_question = question
            if question is not None:
                # Transcript cards have positive IDs. Each new branch question gets
                # its own gate, even if the runner reuses the same tool call ID.
                self._branch_card -= 1
                self.gates[self._branch_card] = AnswerGate(tracker=self.tracker)
                self.seen[self._branch_card] = False
                self.gate_timer.start()
        if question is not None:
            identifier = self._branch_card
            decorated = {
                "display": approval["display"],
                "scopes": approval["scopes"],
                "confirm": approval.get("confirm") is True,
                "strict": approval.get("strict") is True,
                "card_id": identifier,
                "ready": self.gates[identifier].ready(),
                "early": identifier in self.early,
            }
            data["timelines"] = {**timelines, "review": {**review, "approval": decorated}}
        elif approval:
            data["timelines"] = {**timelines, "review": None}
        if not data["open"] or data["view"] != "timelines":
            data.pop("timelines", None)
        return data

    def _post_work(self) -> None:
        work = self.view.work
        self.post({"type": "work", "work": self._work_data()})
        # Nor does that history keep a command's output again each time it grew.
        self.sent[-1]["work"].pop("job_output")
        remembered = work.remembered_view
        if remembered != self.settings.work_view:
            self.settings.work_view = remembered
            self.save_settings()

    def _report_timing(self) -> None:
        """With GEARFIFTH_APP_TIMING=1, how long the start took, on the error output."""
        if os.environ.get("GEARFIFTH_APP_TIMING") != "1" or self.timing.get("told"):
            return
        self.timing["told"] = True
        start = self.timing["process"]
        parts = [
            f"{name} {self.timing[name] - start:.2f} s"
            for name in ("window", "shown", "page", "usable")
            if name in self.timing
        ]
        print("gearfifth-app start: " + ", ".join(parts), file=sys.stderr)

    def show_panel(self, what: str) -> None:
        """Open one of the page's own panels: palette, settings, shortcuts, search."""
        self.post({"type": "open", "what": what})

    def workspace_file(self, path: str) -> Path | None:
        """A path the page names, when it is inside the session's folder and exists."""
        folder = Path(self.controller.workspace).resolve()
        try:
            target = (folder / path).resolve()
            target.relative_to(folder)
        except (OSError, ValueError, RuntimeError):
            return None
        return target if target.exists() else None

    def open_file(self, path: str, *, reveal: bool = False) -> None:
        """Open a changed file in the program the system opens it with, or show it in
        its folder; only files inside the session's folder."""
        target = self.workspace_file(path)
        if target is None:
            self.toast(f"Not opened: {path} is not a file in this folder.", error=True)
            return
        place = target.parent if reveal or target.is_dir() else target
        if self.open_url(QUrl.fromLocalFile(str(place))):
            self.toast(("Shown in its folder: " if reveal else "Opened: ") + path)
        else:
            self.toast(f"Could not open {path} on this computer.", error=True)

    def edit_action(self, action: str) -> None:
        """Cut, copy, paste and select all from the page's own menus."""
        from PySide6.QtWebEngineCore import QWebEnginePage

        names = {
            "cut": "Cut",
            "copy": "Copy",
            "paste": "Paste",
            "select_all": "SelectAll",
            "undo": "Undo",
            "redo": "Redo",
        }
        self.page.triggerAction(getattr(QWebEnginePage.WebAction, names[action]))

    def open_link(self, address: str) -> None:
        from .webstate import link_allowed

        if link_allowed(address):
            self.open_url(QUrl(address))
            self.toast(f"Opened in your browser: {address}")
        else:
            self.toast(f"Not opened: {address} is not a web address.", error=True)

    def open_session(self, identifier: str) -> None:
        if not identifier or identifier == self.view.current_session and self.controller.ready:
            return
        if self._leave_running_task("Opening another session stops the running task."):
            self.controller.resume(identifier)

    def attach_files(self) -> None:
        from .inputs import drop_verdict

        controller = self.controller
        if not self.view.controls.ready or self.view.controls.question_open:
            return
        workspace = controller.workspace
        session, generation = controller.session_id, controller.generation
        paths, _ = QFileDialog.getOpenFileNames(self, "Attach files", str(workspace))
        if (
            not paths
            or controller.closing
            or not self.view.controls.ready
            or self.view.controls.question_open
            or controller.session_id != session
            or controller.generation != generation
            or controller.workspace != workspace
        ):
            return
        verdict = drop_verdict(paths, workspace)
        if verdict.ok:
            self.post({"type": "insert", "text": verdict.text})
        else:
            self.toast(verdict.line, error=True)

    def choose_folder(self) -> None:
        folder = self.pick_folder()
        if folder is None:
            return
        if self._leave_running_task("Opening another folder stops the running task."):
            self.controller.choose_folder(Path(folder))

    def _leave_running_task(self, question: str) -> bool:
        if not self.controller.needs_confirmation_to_close():
            return True
        if self.controller.has_running_timeline_agents():
            return self.confirm(
                "Agents are running",
                "Continuing will stop the agents running in this window. "
                "You can reopen their branches from their saved checkpoints.",
                "Stop and continue",
            )
        return self.confirm(
            "A task is running",
            question + " Changes it already made stay as they are.",
            "Stop the task",
        )

    def _confirm(self, title: str, text: str, yes: str) -> bool:
        box = QMessageBox(self)
        box.setIcon(QMessageBox.Icon.Question)
        box.setWindowTitle(title)
        box.setText(title)
        box.setInformativeText(text)
        stop = box.addButton(yes, QMessageBox.ButtonRole.AcceptRole)
        keep = box.addButton("Keep working", QMessageBox.ButtonRole.RejectRole)
        box.setDefaultButton(keep)
        box.exec()
        return box.clickedButton() is stop

    def _pick_folder(self):
        folder = QFileDialog.getExistingDirectory(
            self, "Open a project folder", str(self.controller.workspace)
        )
        return folder or None

    # ------------------------------------------------------------------ the window

    def start(self) -> None:
        self.controller.start()

    def closeEvent(self, event):
        from .settings import save

        if self.controller.needs_confirmation_to_close():
            if self.controller.has_running_timeline_agents():
                title = "Agents are running"
                message = (
                    "Closing this window stops its running agents. "
                    "You can reopen their branches from their saved checkpoints."
                )
            else:
                title = "A task is running"
                message = (
                    "Closing the window stops the task. Changes it already made stay as they are. "
                    "You can open the session again."
                )
            if not self.confirm(title, message, "Stop and close"):
                event.ignore()
                return
        geometry = self.geometry()
        self.settings.geometry = [geometry.x(), geometry.y(), geometry.width(), geometry.height()]
        save(self.settings_path, self.settings)
        self.controller.close()
        self.gate_timer.stop()
        event.accept()

    def changeEvent(self, event):
        super().changeEvent(event)
        if event.type() in (QEvent.Type.ActivationChange, QEvent.Type.WindowStateChange):
            self._watch_gates()
            self.controller.jobs.shown_again()
            if self.in_front():
                self.notifier.withdraw()
        if event.type() == QEvent.Type.ThemeChange and self.ready and self.forced_theme is None:
            self._colours()
            self.post({"type": "theme", **self.look()})

    def hideEvent(self, event):
        super().hideEvent(event)
        self._watch_gates()

    def showEvent(self, event):
        super().showEvent(event)
        self.timing.setdefault("shown", time.perf_counter())
        if self.ready and self.merged:
            self.post({"type": "theme", **self.look()})
        self._watch_gates()
        self.controller.jobs.shown_again()


def default_size(application) -> tuple[int, int]:
    screen = application.primaryScreen()
    if screen is None:
        return 1280, 820
    area = screen.availableGeometry()
    return max(900, min(1440, int(area.width() * 0.8))), max(
        600, min(940, int(area.height() * 0.85))
    )


def dress(application) -> None:
    """The app's name and icon for the system: the Dock, the app switcher, the
    taskbar and every window."""
    from .icon import app_icon

    application.setApplicationName("Gear Fifth")
    application.setApplicationDisplayName("Gear Fifth")
    application.setWindowIcon(app_icon())


def run(options, started: float | None = None) -> int:
    """Open the window at once and let the runtime connect behind it."""
    prepare()
    if QGuiApplication.instance() is None:
        from .icon import name_the_process

        name_the_process("Gear Fifth")  # macOS: before Qt starts, or the menu says Python
    application = QApplication.instance() or QApplication(sys.argv[:1])
    dress(application)
    window = WebWindow(options, started=started)
    if len(window.settings.geometry) != 4:
        window.resize(*default_size(application))
    add_menus(window)
    window.show()
    # Started from a terminal: the window is up, so the terminal gets its prompt back.
    from .launch import window_is_up

    window_is_up()
    window.start()
    status = application.exec()
    # The web engine's objects go while the application still runs.
    window.deleteLater()
    application.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    return status


def control_key(letter: str) -> str:
    """The Control key with ``letter``, as the app names it: on macOS ⌃, which is not
    the ⌘ of the app's own actions."""
    return ("⌃" if sys.platform == "darwin" else "Ctrl+") + letter


def add_menus(window: WebWindow) -> None:
    """The menu bar: native on macOS, with the window's shortcuts."""
    from PySide6.QtGui import QAction, QKeySequence
    from PySide6.QtWebEngineCore import QWebEnginePage

    controller = window.controller
    edit = QWebEnginePage.WebAction
    # A key means the same as in the terminal, where Ctrl+O shows the steps' output,
    # Ctrl+J is a new line and Ctrl+C stops (commands.KEYS): the page has those. On
    # macOS the actions keep ⌘, which Qt writes as Ctrl; elsewhere they add Shift,
    # and Copy keeps Ctrl+Insert, as Ctrl+C copies selected text in the page anyway.
    mac = sys.platform == "darwin"
    copy = QKeySequence.keyBindings(QKeySequence.StandardKey.Copy)
    if not mac:
        copy = [sequence for sequence in copy if sequence != QKeySequence("Ctrl+C")]
    menus = {
        "File": [
            ("New Session", "Ctrl+N", lambda: window._intent('{"type": "new_session"}')),
            ("Open Folder…", "Ctrl+O" if mac else "Ctrl+Shift+O", window.choose_folder),
            None,
            ("Settings…", "Ctrl+,", lambda: window.show_panel("settings")),
            None,
            ("Close Window", QKeySequence.StandardKey.Close, window.close),
        ],
        "Edit": [
            ("Undo", QKeySequence.StandardKey.Undo, lambda: window.page.triggerAction(edit.Undo)),
            ("Redo", QKeySequence.StandardKey.Redo, lambda: window.page.triggerAction(edit.Redo)),
            None,
            ("Cut", QKeySequence.StandardKey.Cut, lambda: window.page.triggerAction(edit.Cut)),
            ("Copy", copy, lambda: window.page.triggerAction(edit.Copy)),
            (
                "Paste",
                QKeySequence.StandardKey.Paste,
                lambda: window.page.triggerAction(edit.Paste),
            ),
            (
                "Select All",
                QKeySequence.StandardKey.SelectAll,
                lambda: window.page.triggerAction(edit.SelectAll),
            ),
        ],
        "View": [
            ("Command Palette…", "Ctrl+K", lambda: window.show_panel("palette")),
            ("Sidebar", "Ctrl+B", lambda: window.show_panel("sidebar")),
            ("Work Panel", "Ctrl+J" if mac else "Ctrl+Shift+J", controller.toggle_work),
            ("Timelines", "F4", lambda: window.show_panel("timelines")),
            ("Search Sessions", "Ctrl+F", lambda: window.show_panel("search")),
            None,
            ("Actual Size", "Ctrl+0", lambda: window.zoom_by(0)),
            # = and + share a key on most keyboards: "plus" works with or without Shift,
            # however the system reports the key.
            (
                "Zoom In",
                ["Ctrl+=", "Ctrl++", "Ctrl+Shift+=", "Ctrl+Shift++"],
                lambda: window.zoom_by(1),
            ),
            ("Zoom Out", "Ctrl+-", lambda: window.zoom_by(-1)),
        ],
        "Session": [
            ("Choose a Model…", "Ctrl+Shift+M", controller.open_models),
            ("Ask or Auto", "Ctrl+Shift+A", controller.cycle_approval),
            ("Stop", "Ctrl+.", controller.stop),
        ],
        "Help": [("Keyboard Shortcuts", "Ctrl+/", lambda: window.show_panel("shortcuts"))],
    }
    bar = window.menuBar()
    bar.setNativeMenuBar(True)
    for title, entries in menus.items():
        menu = bar.addMenu(title)
        for entry in entries:
            if entry is None:
                menu.addSeparator()
                continue
            label, keys, action_run = entry
            action = QAction(label, window)
            if isinstance(keys, list):
                action.setShortcuts([QKeySequence(sequence) for sequence in keys])
            else:
                action.setShortcut(QKeySequence(keys))
            if label == "Settings…":
                action.setMenuRole(QAction.MenuRole.PreferencesRole)
            action.triggered.connect(lambda _checked=False, action_run=action_run: action_run())
            menu.addAction(action)
            window.addAction(action)  # the shortcut works where no menu bar is shown
    if QGuiApplication.platformName() == "offscreen" or sys.platform != "darwin":
        # Without a screen menu bar the page has its own way to every action.
        bar.hide()
