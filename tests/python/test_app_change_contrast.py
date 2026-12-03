"""The Changes list's rows in their real window on the offscreen platform: every
status letter, count and kind word reads at 4.5:1 or more over its row at rest,
under the pointer and selected, and keeps its colour, in both themes.

No window is ever shown on the display. Skipped without the app's Qt packages.
"""

import os

os.environ["QT_QPA_PLATFORM"] = "offscreen"

import colorsys  # noqa: E402
import json  # noqa: E402

import pytest  # noqa: E402

pytest.importorskip("PySide6.QtWebEngineWidgets", reason="the app's Qt packages are not installed")

from app_qt import dispose, run_js, wait_for, web_window  # noqa: E402
from PySide6.QtCore import QPoint, Qt  # noqa: E402
from PySide6.QtTest import QTest  # noqa: E402
from test_app_web import proxy, ready  # noqa: E402

from gearfifth.app.view_model import ChangedFile, WorkingTree  # noqa: E402

# Each status part of a row: its text, colour and contrast with what is under it,
# every translucent background on the way up laid over the first opaque one.
READ = """(row) => {
  const rgb = (value) => (value.match(/[\\d.]+/g) || []).map(Number);
  const over = (top, below) => below.map((c, i) =>
    (top[3] ?? 1) * top[i] + (1 - (top[3] ?? 1)) * c);
  const lum = (colour) => colour.slice(0, 3).map((v) => {
    const x = v / 255;
    return x <= 0.04045 ? x / 12.92 : ((x + 0.055) / 1.055) ** 2.4;
  }).reduce((sum, c, i) => sum + c * [0.2126, 0.7152, 0.0722][i], 0);
  const parts = [];
  for (const part of row.querySelectorAll(".letter, .plus, .minus, .kind")) {
    const layers = [];
    for (let p = part; p; p = p.parentElement) {
      const c = rgb(getComputedStyle(p).backgroundColor);
      if (c.length >= 3 && (c[3] ?? 1) > 0) layers.push(c);
      if (c.length >= 3 && (c[3] ?? 1) === 1) break;
    }
    const ground = layers.reverse().reduce((base, layer) => over(layer, base), [255, 255, 255]);
    const ink = over(rgb(getComputedStyle(part).color), ground);
    const [a, b] = [lum(ink), lum(ground)];
    parts.push({ text: part.textContent, kind: part.className, colour: ink.map(Math.round),
      contrast: (Math.max(a, b) + 0.05) / (Math.min(a, b) + 0.05) });
  }
  return JSON.stringify(parts);
}"""


def edit(old, new):
    return f"--- {old}\n+++ {new}\n@@ -1 +1 @@\n-before\n+after\n"


# The session's letters M, A, D, R, ! and ?; git's M, A, D, T and U; a binary file
# shows its kind instead of counts; +0 and −0 are the quiet counts.
SESSION = [
    ChangedFile(
        "src/config.py", diff=edit("a/src/config.py", "b/src/config.py"), added=3, removed=1
    ),
    ChangedFile("src/rule.py", diff=edit("/dev/null", "b/src/rule.py"), added=4),
    ChangedFile("src/old.py", diff=edit("a/src/old.py", "/dev/null"), removed=5),
    ChangedFile("src/rates.py", state="restored"),
    ChangedFile("src/audit.py", state="diverged", added=2, removed=2),
    ChangedFile("src/notes.txt", state="unknown", added=1, removed=1),
]
GIT = [
    ChangedFile(
        f"docs/{name}",
        area="staged",
        letter=letter,
        kind="text",
        diff=edit("a/x", "b/x"),
        added=added,
        removed=removed,
    )
    for letter, name, added, removed in [
        ("M", "guide.md", 6, 2),
        ("A", "intro.md", 9, 0),
        ("D", "legacy.md", 0, 7),
        ("T", "link.md", 1, 1),
        ("U", "merge.md", 3, 3),
    ]
] + [ChangedFile("assets/logo.png", area="unstaged", letter="M", kind="binary")]
SHOWN = {"M", "A", "D", "R", "T", "U", "!", "?", "binary", "+0", "−0", "+9", "−7"}
# The colour each status keeps, as a range of hue in degrees.
HUES = {"amber": (20, 50), "green": (120, 170), "red": (-15, 15)}
FAMILY = {"M": "amber", "T": "amber", "A": "green", "D": "red", "U": "red"}


def row_of(key):
    escaped = f"CSS.escape({json.dumps(key)})"
    return f"document.querySelector('#work .file[data-key=' + {escaped} + ']')"


def family(part):
    if "zero" in part["kind"] or "kind" in part["kind"]:
        return ""
    if "plus" in part["kind"]:
        return "green"
    if "minus" in part["kind"]:
        return "red"
    return FAMILY.get(part["text"], "")


def hue(colour):
    h, _, s = colorsys.rgb_to_hls(*(c / 255 for c in colour))
    degrees = h * 360
    return (degrees - 360 if degrees > 180 else degrees), s


@pytest.mark.parametrize("theme", ["light", "dark"])
def test_change_rows_read_at_4_5_to_1_at_rest_under_the_pointer_and_selected(tmp_path, theme):
    window, clients = web_window(
        "edit_approved", theme=theme, size=(1440, 900), settings_path=tmp_path / "app.json"
    )
    try:
        ready(window)
        clients[0].silent = True
        tree = WorkingTree(repository=True, branch="main", files=GIT, staged=5, total=len(GIT))
        window.view.set_work(open=True, view="changes", changes=SESSION, git=tree)
        rows = "document.querySelectorAll('#work .file')"
        assert wait_for(lambda: run_js(window, f"{rows}.length") == len(SESSION) + len(GIT))
        keys = json.loads(run_js(window, f"JSON.stringify([...{rows}].map((r) => r.dataset.key))"))

        def centre(selector):
            box = json.loads(
                run_js(
                    window,
                    f"(() => {{ const r = {selector}.getBoundingClientRect();"
                    " return JSON.stringify([r.x + r.width / 2, r.y + r.height / 2]); })()",
                )
            )
            return QPoint(round(box[0]), round(box[1]))

        low, lost, seen = [], [], set()
        for key in keys:
            row = row_of(key)
            for state in ("rest", "pointer", "selected"):
                run_js(window, f"{row}.scrollIntoView({{block: 'nearest'}}); 1")
                if state == "rest":
                    window.view.set_work(selected="")
                    QTest.mouseMove(
                        proxy(window), centre("document.getElementById('work-tab-changes')")
                    )
                    ready_now = (
                        f"!{row}.matches(':hover')"
                        f" && {row}.getAttribute('aria-selected') === 'false'"
                    )
                elif state == "pointer":
                    QTest.mouseMove(proxy(window), centre(row))
                    ready_now = f"{row}.matches(':hover')"
                else:
                    QTest.mouseClick(proxy(window), Qt.MouseButton.LeftButton, pos=centre(row))
                    ready_now = f"{row}.getAttribute('aria-selected') === 'true'"
                # The row's background eases to its new colour: read it when it is there.
                assert wait_for(
                    lambda: run_js(window, f"{ready_now} && {row}.getAnimations().length === 0")
                )
                for part in json.loads(run_js(window, f"({READ})({row})")):
                    seen.add(part["text"])
                    if part["contrast"] < 4.5:
                        low.append((state, key, part["text"], round(part["contrast"], 2)))
                    if name := family(part):
                        degrees, saturation = hue(part["colour"])
                        first, last = HUES[name]
                        if not (first <= degrees <= last and saturation > 0.3):
                            lost.append(
                                (state, key, part["text"], name, round(degrees), part["colour"])
                            )
        assert low == []
        assert lost == []
        assert SHOWN <= seen
        assert window.page.console == []
    finally:
        dispose(window)
