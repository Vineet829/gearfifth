"""Gear Fifth's app icon: drawn in code for each size, set on the application and
every window, shared with the notifications and shown in About. Offscreen only."""

import os

os.environ["QT_QPA_PLATFORM"] = "offscreen"

import subprocess  # noqa: E402
import sys  # noqa: E402

import pytest  # noqa: E402

pytest.importorskip("PySide6.QtWebEngineWidgets", reason="the app's Qt packages are not installed")

from app_qt import application, dispose, run_js, wait_for, web_window  # noqa: E402


def blue(colour):
    return colour.blue() > colour.red() + 60 and colour.alpha() > 200


def test_the_icon_is_drawn_for_every_size_as_a_gear_on_a_tile():
    application()
    from gearfifth.app.icon import SIZES, app_icon, app_icon_image

    sizes = sorted(size.width() for size in app_icon().availableSizes())
    assert sizes == list(SIZES) and {16, 32, 64, 512, 1024} <= set(sizes)
    for size in (1024, 64, 16):
        image = app_icon_image(size)
        assert (image.width(), image.height()) == (size, size)
        # Outside the rounded tile, nothing: the system's own margins.
        assert image.pixelColor(1, 1).alpha() == 0
        # The gear's open centre shows the dark tile; the gear around it is blue.
        hub = image.pixelColor(size // 2, size // 2)
        assert hub.alpha() == 255 and max(hub.red(), hub.green(), hub.blue()) < 120
        ring = [image.pixelColor(size // 2 + dx, size // 2) for dx in range(size // 16, size // 4)]
        assert any(blue(colour) for colour in ring), size


def test_the_application_and_every_window_carry_the_icon_and_the_name(tmp_path):
    from gearfifth.app.icon import app_icon
    from gearfifth.app.webapp import dress

    app = application()
    dress(app)
    assert app.applicationDisplayName() == "Gear Fifth"
    assert not app.windowIcon().isNull()
    assert app.windowIcon().cacheKey() == app_icon().cacheKey()
    window, _ = web_window("edit_approved", settings_path=tmp_path / "app.json")
    try:
        assert window.windowIcon().cacheKey() == app_icon().cacheKey()
        # About, in Settings, shows the same artwork.
        window.show_panel("settings")
        assert wait_for(lambda: run_js(window, "!!document.querySelector('.about svg.app-icon')"))
    finally:
        dispose(window)


@pytest.mark.skipif(sys.platform != "darwin", reason="the menu bar's name is a macOS matter")
def test_macos_names_the_process_gear_fifth_not_python():
    script = (
        "from gearfifth.app.icon import name_the_process; print(name_the_process('Gear Fifth'))"
    )
    done = subprocess.run(
        [sys.executable, "-c", script], capture_output=True, text=True, timeout=60
    )
    assert done.stdout.strip() == "Gear Fifth", done.stderr
