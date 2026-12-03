"""Gear Fifth's app icon, drawn here: the Dock, the app switcher, the taskbar, the
window and the notifications all take it from ``app_icon``. The package ships no
image; each size is drawn for its own pixels.

The artwork: Gear Fifth's gear in the terminal's blues (the light at its top, the
terminal's accent at its middle, a deeper blue at its foot) on a dark tile with a
soft blue glow behind it, as the terminal's gear glows while it works. The tile is
the macOS app icon shape: a rounded square on the standard grid (824 of 1024 with
even margins), a light rim along its top and a soft shadow under it. At 32 pixels
and less the glow, the rim and the shadow go, and the gear has six broad teeth and
a smaller centre, so it still reads as a gear.
"""

from __future__ import annotations

import math

from PySide6.QtCore import QPointF, QRectF, Qt
from PySide6.QtGui import (
    QColor,
    QIcon,
    QImage,
    QLinearGradient,
    QPainter,
    QPainterPath,
    QPen,
    QPixmap,
    QPolygonF,
    QRadialGradient,
)

SIZES = (16, 32, 48, 64, 128, 256, 512, 1024)
SMALL = 32  # this size and less: the simple artwork
# The tile on the macOS grid: 824 of 1024, centred; its corners about 22 % of it.
BODY = 824 / 1024
CORNER = 0.225
# The terminal's gear colours (xterm 153, 75) and a deeper blue for its foot.
GEAR_TOP, GEAR_MIDDLE, GEAR_FOOT = "#afd7ff", "#5fafff", "#2a7ad8"
TILE_TOP, TILE_FOOT = "#2b2f37", "#14161a"
TURN = 11.25  # degrees: half a tooth's half-step


def gear_path(
    size: float, teeth: int = 8, left: float = 0.0, top: float = 0.0, turn: float = 0.0
) -> QPainterPath:
    """Gear Fifth's gear, as the page draws it (``GEAR`` in web/app.js): teeth around
    an open centre, in a square of ``size`` at ``left``, ``top``, turned ``turn``
    degrees. Six broad teeth and a smaller centre are the gear for the smallest sizes."""
    unit = size / 24
    centre = QPointF(left + size / 2, top + size / 2)
    small = teeth < 8
    outer, root, hole = 11 * unit, (7.6 if small else 8.3) * unit, (2.6 if small else 3.3) * unit
    base, tip = (0.32, 0.2) if small else (0.3, 0.17)
    step = 360 / teeth

    def at(radius: float, degrees: float) -> QPointF:
        angle = math.radians(degrees + turn - 90)
        return QPointF(centre.x() + radius * math.cos(angle), centre.y() + radius * math.sin(angle))

    outline = QPolygonF()
    for index in range(teeth):
        middle = index * step
        for radius, offset in ((root, -base), (outer, -tip), (outer, tip), (root, base)):
            outline.append(at(radius, middle + offset * step))
        for part in range(1, 8):  # the root's arc to the next tooth
            outline.append(at(root, middle + step * (base + (1 - 2 * base) * part / 8)))
    path = QPainterPath()
    path.addPolygon(outline)
    path.closeSubpath()
    path.addEllipse(centre, hole, hole)
    path.setFillRule(Qt.FillRule.OddEvenFill)
    return path


def _tile(size: float) -> tuple[QRectF, QPainterPath]:
    side = size * BODY
    margin = (size - side) / 2
    # A little higher than the middle, as the grid leaves room for the shadow below.
    rect = QRectF(margin, margin - size * 0.004, side, side)
    path = QPainterPath()
    path.addRoundedRect(rect, side * CORNER, side * CORNER)
    return rect, path


def _shadow(size: int, tile: QPainterPath) -> QImage:
    """A soft shadow under the tile: drawn small and scaled up, which blurs it."""
    small = max(8, size // 5)  # a fifth of the pixels: a blur of a few pixels, close to the tile
    image = QImage(small, small, QImage.Format.Format_ARGB32_Premultiplied)
    image.fill(Qt.GlobalColor.transparent)
    painter = QPainter(image)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    painter.scale(small / size, small / size)
    painter.translate(0, size * 0.01)
    painter.fillPath(tile, QColor(0, 0, 0, 80))
    painter.end()
    return image.scaled(
        size, size, Qt.AspectRatioMode.IgnoreAspectRatio, Qt.TransformationMode.SmoothTransformation
    )


def app_icon_image(size: int) -> QImage:
    """The app icon at ``size`` pixels, drawn for that size."""
    image = QImage(size, size, QImage.Format.Format_ARGB32_Premultiplied)
    image.fill(Qt.GlobalColor.transparent)
    simple = size <= SMALL
    rect, tile = _tile(size)
    painter = QPainter(image)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    if not simple:
        painter.drawImage(0, 0, _shadow(size, tile))
    # The tile: dark, a step lighter at its top.
    fill = QLinearGradient(rect.topLeft(), rect.bottomLeft())
    fill.setColorAt(0, QColor(TILE_TOP))
    fill.setColorAt(1, QColor(TILE_FOOT))
    painter.fillPath(tile, fill)
    gear_side = rect.width() * (0.7 if simple else 0.6)
    gear_left = rect.center().x() - gear_side / 2
    gear_top = rect.center().y() - gear_side / 2
    if not simple:
        # The gear's glow, as the terminal's gear glows while it works.
        glow = QRadialGradient(rect.center(), rect.width() * 0.5)
        glow.setColorAt(0, QColor(95, 175, 255, 92))
        glow.setColorAt(0.55, QColor(95, 175, 255, 26))
        glow.setColorAt(1, QColor(95, 175, 255, 0))
        painter.save()
        painter.setClipPath(tile)
        painter.fillRect(rect, glow)
        painter.restore()
    # Turned a little, as a gear that is moving; its corners rounded by a stroke of
    # its own colour.
    gear = gear_path(gear_side, 6 if simple else 8, gear_left, gear_top, 0 if simple else TURN)
    shade = QLinearGradient(QPointF(0, gear_top), QPointF(0, gear_top + gear_side))
    shade.setColorAt(0, QColor(GEAR_TOP))
    shade.setColorAt(0.45, QColor(GEAR_MIDDLE))
    shade.setColorAt(1, QColor(GEAR_FOOT))
    if simple:
        painter.fillPath(gear, QColor(GEAR_MIDDLE))
    else:
        painter.fillPath(gear, shade)
        round_corners = QPen(shade, gear_side * 0.03)
        round_corners.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
        painter.strokePath(gear, round_corners)
    if not simple:
        # A light rim along the tile's top edge, fading down its sides: the tile's depth.
        rim = QLinearGradient(rect.topLeft(), rect.bottomLeft())
        rim.setColorAt(0, QColor(255, 255, 255, 46))
        rim.setColorAt(0.35, QColor(255, 255, 255, 14))
        rim.setColorAt(1, QColor(255, 255, 255, 8))
        pen = QPen(rim, max(1.0, size / 256))
        painter.setPen(pen)
        inset = pen.widthF() / 2
        side = rect.width() - 2 * inset
        painter.drawRoundedRect(
            rect.adjusted(inset, inset, -inset, -inset), side * CORNER, side * CORNER
        )
    else:
        # A faint edge keeps the dark tile apart from a dark background.
        painter.setPen(QPen(QColor(255, 255, 255, 28), 1))
        painter.drawPath(tile)
    painter.end()
    return image


_ICON: QIcon | None = None


def app_icon() -> QIcon:
    """The app icon, every size drawn for its own pixels (once per process)."""
    global _ICON
    if _ICON is None:
        _ICON = QIcon()
        for size in SIZES:
            _ICON.addPixmap(QPixmap.fromImage(app_icon_image(size)))
    return _ICON


def name_the_process(name: str) -> str:
    """macOS: the name the menu bar and the Dock use, set before Qt starts, through
    the system's own Objective-C runtime (ctypes, no added package). A process that
    is not an app bundle is otherwise named after its program (Python). Returns the
    name the bundle reads back, or "" where this cannot be done."""
    import ctypes
    import ctypes.util
    import sys

    if sys.platform != "darwin":
        return ""
    try:
        objc = ctypes.cdll.LoadLibrary(ctypes.util.find_library("objc") or "")
        ctypes.cdll.LoadLibrary(ctypes.util.find_library("Foundation") or "")
    except OSError:
        return ""
    objc.objc_getClass.restype = ctypes.c_void_p
    objc.objc_getClass.argtypes = [ctypes.c_char_p]
    objc.sel_registerName.restype = ctypes.c_void_p
    objc.sel_registerName.argtypes = [ctypes.c_char_p]
    send = ctypes.cast(objc.objc_msgSend, ctypes.c_void_p).value

    def message(result, *arguments):
        # objc_msgSend is called with the exact types of each message.
        return ctypes.CFUNCTYPE(result, ctypes.c_void_p, ctypes.c_void_p, *arguments)(send)

    def string(text: str):
        return message(ctypes.c_void_p, ctypes.c_char_p)(
            objc.objc_getClass(b"NSString"),
            objc.sel_registerName(b"stringWithUTF8String:"),
            text.encode(),
        )

    bundle = message(ctypes.c_void_p)(
        objc.objc_getClass(b"NSBundle"), objc.sel_registerName(b"mainBundle")
    )
    info = message(ctypes.c_void_p)(bundle, objc.sel_registerName(b"infoDictionary"))
    if not info:
        return ""
    key = string("CFBundleName")
    message(None, ctypes.c_void_p, ctypes.c_void_p)(
        info, objc.sel_registerName(b"setObject:forKey:"), string(name), key
    )
    process = message(ctypes.c_void_p)(
        objc.objc_getClass(b"NSProcessInfo"), objc.sel_registerName(b"processInfo")
    )
    message(None, ctypes.c_void_p)(process, objc.sel_registerName(b"setProcessName:"), string(name))
    named = message(ctypes.c_void_p, ctypes.c_void_p)(
        info, objc.sel_registerName(b"objectForKey:"), key
    )
    if not named:
        return ""
    text = message(ctypes.c_char_p)(named, objc.sel_registerName(b"UTF8String"))
    return text.decode() if text else ""
