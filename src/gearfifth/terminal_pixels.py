"""Terminal work tabs and pixel meters. Labels stay on the first row."""

from __future__ import annotations

import os
import sys

from prompt_toolkit.utils import get_cwidth

from .work_panel import WORK_TABS

GLYPHS = "▀▄"
COMPACT = ("Act", "Diff")


def pixels_available():
    if "NO_COLOR" in os.environ or os.getenv("TERM") == "dumb":
        return False
    try:
        GLYPHS.encode(getattr(sys.stdout, "encoding", None) or "utf-8")
    except (LookupError, UnicodeEncodeError):
        return False
    return all(get_cwidth(mark) == 1 for mark in GLYPHS)


def tab_strip(width, height, active, pixels):
    """Keep labels, underlines and hit areas centered on the same columns."""
    if height < 7 or width < 12:
        return [], []
    labels = tuple(WORK_TABS.values())
    count = len(labels)
    equal = width >= count * max(map(len, labels)) + count - 1 + 4
    if width < sum(map(len, labels)) + count - 1:
        labels = COMPACT
    if width < sum(map(len, labels)) + count - 1:
        labels = tuple(label[0] for label in labels)

    # Match the body inset and keep a one-cell gutter between the rules.
    # In tight spaces give each label its own minimum before sharing spare cells.
    inset = 2 if equal else 0
    sizes = [0] * count if equal else list(map(len, labels))
    spare = width - 2 * inset - (count - 1) - sum(sizes)
    labels_row, rules, ranges = [], [], []
    x = 0
    for n, (key, label) in enumerate(zip(WORK_TABS, labels, strict=True)):
        gap = inset if not n else 1
        size = sizes[n] + round(spare * (n + 1) / count) - round(spare * n / count)
        selected = key == active
        style = "class:panel-accent bold" if selected else "class:panel-dim"
        labels_row.extend([("", " " * gap), (style, label.center(size))])
        rule = ("class:panel-accent", "━") if selected else ("class:panel-rule", "─")
        rules.extend([("", " " * gap), (rule[0], rule[1] * size)])
        end = x + gap + size + (inset if n == count - 1 else 0)
        ranges.append((x, end, key))
        x = end
    labels_row.append(("", " " * inset))
    rules.append(("", " " * inset))
    return ([labels_row, rules] if pixels and height >= 22 and equal else [labels_row]), ranges
