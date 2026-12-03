"""The app's own settings: appearance, text size, zoom, window state and defaults for
new sessions. No Qt here.

They are kept in a small JSON file of the app's own (``app.json`` in Gear Fifth's
folder in the home folder), separate from Gear Fifth's configuration, which the app
never writes. Defaults for new sessions are sent with ``open``, as the command
line's ``--mode``, ``--auto`` and ``--sandbox`` are; the runtime still decides.
"""

from __future__ import annotations

import json
import os
import tempfile
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path

from ..modes import FORMER_MODES

APPEARANCES = ("system", "light", "dark")
# The approval mode a new session starts in: empty, the configuration's; auto or sandbox.
APPROVALS = ("", "auto", "sandbox")
# Said once when settings saved before the three modes are read: "Start in Auto" was
# Auto inside the sandbox, which is Sandbox mode now.
REPLACED_DEFAULT_AUTO = (
    "Start in Auto, saved before, now starts on Sandbox; choose Auto in Settings for Auto "
    "on this computer."
)
MOTIONS = ("system", "on", "off")
# A text size saved by an earlier version, and the zoom it becomes once.
TEXT_SIZE_ZOOM = {"small": 90, "large": 110}
# The whole window's zoom, in percent of the app's usual size, in a browser's steps.
ZOOM_STEPS = (67, 75, 80, 90, 100, 110, 125, 150, 175, 200)
# Setting this to "standard" keeps the system's own title bar on macOS, whatever the
# settings file says.
TITLE_BAR_ENV = "GEARFIFTH_APP_TITLE_BAR"
MODES = ("plan", "build", "tdd")
WORK_VIEWS = ("activity", "plan", "changes", "jobs", "usage", "timelines")
SETTINGS_BYTES = 64 * 1024
WORK_WIDTH = (360, 1200)  # the narrowest and widest work panel a drag keeps


def default_path() -> Path:
    return Path.home() / ".gearfifth" / "app.json"


@dataclass
class AppSettings:
    appearance: str = "system"
    zoom: int = 100  # the whole window, in percent of the usual size (one of ZOOM_STEPS)
    motion: str = "system"  # animations: the system's preference, always or never
    title_bar: str = "merged"  # macOS: the window's title area merged with the page, or standard
    default_mode: str = ""  # empty: the configuration's mode
    default_approval: str = ""  # auto or sandbox for new sessions; empty: the configuration
    default_strict: bool = False  # strict checks for new sessions; off: the configuration decides
    sidebar_open: bool = True
    work_view: str = "activity"  # the work panel's last view
    work_width: int = 0  # the work panel's width in points, as the person dragged it; 0: default
    geometry: list[int] = field(default_factory=list)  # x, y, width, height

    def clean(self) -> AppSettings:
        if self.appearance not in APPEARANCES:
            self.appearance = "system"
        if type(self.zoom) is not int or self.zoom not in ZOOM_STEPS:
            self.zoom = 100
        if self.motion not in MOTIONS:
            self.motion = "system"
        if self.title_bar not in ("merged", "standard"):
            self.title_bar = "merged"
        # ask, saved by 0.3.0, is kept and sent: the session selects Plan, which Ask
        # mode is part of now, and says so.
        if self.default_mode and self.default_mode not in (*MODES, *FORMER_MODES):
            self.default_mode = ""
        if self.work_view not in WORK_VIEWS:
            self.work_view = "activity"
        if self.default_approval not in APPROVALS:
            self.default_approval = ""
        self.default_strict = self.default_strict is True
        self.sidebar_open = self.sidebar_open is not False
        if type(self.work_width) is not int or not (
            WORK_WIDTH[0] <= self.work_width <= WORK_WIDTH[1]
        ):
            self.work_width = 0
        if not (
            isinstance(self.geometry, list)
            and len(self.geometry) == 4
            and all(type(value) is int and -100_000 < value < 100_000 for value in self.geometry)
        ):
            self.geometry = []
        return self


def zoom_step(percent: int, direction: int) -> int:
    """The zoom one step larger (1) or smaller (-1) than ``percent``, staying at either
    end; the usual size (100) for 0."""
    if direction == 0:
        return 100
    if direction > 0:
        return next((step for step in ZOOM_STEPS if step > percent), ZOOM_STEPS[-1])
    return next((step for step in reversed(ZOOM_STEPS) if step < percent), ZOOM_STEPS[0])


def load(path: Path) -> AppSettings:
    """The saved settings, or the defaults when the file is missing or damaged."""
    try:
        raw = path.read_bytes()[: SETTINGS_BYTES + 1]
        data = json.loads(raw) if len(raw) <= SETTINGS_BYTES else {}
    except (OSError, ValueError):
        data = {}
    known = {item.name for item in fields(AppSettings)}
    values = (
        {key: value for key, value in data.items() if key in known}
        if isinstance(data, dict)
        else {}
    )
    # Saved before the three modes: Auto inside the sandbox, Sandbox mode now.
    replaced = (
        isinstance(data, dict)
        and data.get("default_auto") is True
        and "default_approval" not in data
    )
    if replaced:
        values["default_approval"] = "sandbox"
    try:
        settings = AppSettings(**values).clean()
    except TypeError:
        return AppSettings()
    # Settings has one size control, Zoom: a text size saved by an earlier version
    # becomes the zoom, unless a zoom other than the usual size was saved; the next
    # save leaves it out.
    size = data.get("text_size") if isinstance(data, dict) else None
    if isinstance(size, str) and size in TEXT_SIZE_ZOOM and settings.zoom == 100:
        settings.zoom = TEXT_SIZE_ZOOM[size]
    settings.replaced = REPLACED_DEFAULT_AUTO if replaced else ""
    return settings


def save(path: Path, settings: AppSettings) -> bool:
    """Write the settings privately and atomically; False when that is not possible."""
    try:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        descriptor, temporary = tempfile.mkstemp(prefix=".app-", dir=path.parent)
        with os.fdopen(descriptor, "w", encoding="utf-8") as file:
            json.dump(asdict(settings.clean()), file, indent=1)
        os.chmod(temporary, 0o600)
        os.replace(temporary, path)
        return True
    except OSError:
        return False


def open_defaults(settings: AppSettings) -> dict:
    """What a new session's ``open`` takes from the settings."""
    defaults = {}
    if settings.default_mode:
        defaults["mode"] = settings.default_mode
    if settings.default_approval == "auto":
        defaults["approval"] = "auto"
    elif settings.default_approval == "sandbox":
        defaults["sandbox"] = "workspace"
    return defaults


def system_reduces_motion(platform: str | None = None, run=None) -> bool:
    """Whether this computer asks apps to reduce motion (macOS: Reduce motion in the
    accessibility settings; GNOME: animations off). False when it cannot be read."""
    import subprocess
    import sys

    platform = platform or sys.platform
    run = run or subprocess.run
    if platform == "darwin":
        command = ["defaults", "read", "com.apple.universalaccess", "reduceMotion"]
        wanted = {"1"}
    elif platform.startswith("linux"):
        command = ["gsettings", "get", "org.gnome.desktop.interface", "enable-animations"]
        wanted = {"false"}
    else:
        return False
    try:
        done = run(command, capture_output=True, text=True, timeout=1.0, check=False)
    except (OSError, subprocess.SubprocessError):
        return False
    return done.returncode == 0 and done.stdout.strip() in wanted


def motion_allowed(settings: AppSettings, system_reduces) -> bool:
    """Whether the app animates: the setting, or the system's preference."""
    if settings.motion == "on":
        return True
    if settings.motion == "off":
        return False
    return not system_reduces()
