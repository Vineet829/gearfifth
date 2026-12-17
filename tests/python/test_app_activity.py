"""The Activity tab in its real window on the offscreen platform, fed the runtime's
packets through the client, as the runtime sends them, and driven with real input."""

from __future__ import annotations

import json
import time

import pytest

pytest.importorskip("PySide6.QtWebEngineWidgets", reason="the app's Qt packages are not installed")

from app_qt import application, dispose, run_js, wait_for, web_window
from app_replay import recording
from PySide6.QtCore import QPoint, Qt
from PySide6.QtTest import QTest
from test_app_web import active, centre, proxy, ready, typed

from gearfifth.activity_timeline import TimelinePhase, TimelineStep, _Tool
from gearfifth.app.view_model import ToolStep
from gearfifth.terminal_panel import matched_steps

Key = Qt.Key
TASK = {"number": 0, "seq": 2, "title": "Review", "ended_ms": None, "steps": 0}
NOW = {
    "level": "working",
    "headline": "Waiting for the model",
    "lines": [],
    "since_ms": None,
    "mark": "",
    "hold": None,
    "holding": False,
    "can_control": True,
    "usual": None,
    "you": "",
    "eye": [],
    "still_open": [],
    "plan": None,
    "time": None,
    "rules": [],
}


class Feed:
    """The runtime's side of the tab: answers its request, then sends packets."""

    def __init__(self, window, client):
        self.window, self.client, self.view = window, client, 1

    @property
    def session(self):
        return self.window.controller.session_id

    def answer(self, packet):
        def request():
            return next(
                (
                    n
                    for n, method, params in reversed(self.client.requests)
                    if method == "activity" and params["open"]
                ),
                None,
            )

        assert wait_for(request)
        self.view += 1
        result = {**packet, "session": self.session, "view": self.view}
        self.client.receive({"id": request(), "result": result})

    def push(self, **packet):
        self.client.receive({"activity": {**packet, "session": self.session, "view": self.view}})

    def said(self, ok, words):
        n = next(n for n, method, _ in reversed(self.client.requests) if method == "control")
        self.client.receive({"id": n, "result": {"ok": ok, "words": words}})


@pytest.fixture
def windows(tmp_path):
    opened = []

    def make(recording_name="edit_approved", **options):
        options.setdefault("settings_path", tmp_path / f"app-{len(opened)}.json")
        options.setdefault("size", (1440, 900))
        window, clients = web_window(recording_name, **options)
        opened.append(window)
        ready(window)
        clients[0].silent = True
        return window, Feed(window, clients[0])

    yield make
    for window in opened:
        assert window.page.console == [] and window.refused == []
        dispose(window)
    application().processEvents()


def js(window, script):
    return run_js(window, f"JSON.stringify((() => {{ {script} }})())")


def get(window, script):
    text = js(window, script)
    return json.loads(text) if isinstance(text, str) else text


def rows(window):
    """Each drawn row as (time, sentence, outcome)."""
    return [
        tuple(each)
        for each in get(
            window,
            "return [...document.querySelectorAll('.act-rows .act-row')].map(r => "
            "[...r.querySelectorAll('.act-at, .act-what, .act-end')].map(n => "
            "[...n.childNodes].map(c => c.textContent).join(n.className === 'act-end' ? ' ' : '')))",
        )
    ]


def sentences(window):
    return [sentence for _, sentence, _ in rows(window)]


def text(window, selector):
    return run_js(window, f"document.querySelector({json.dumps(selector)})?.textContent ?? null")


def holds(window, script, timeout=10):
    return wait_for(lambda: run_js(window, script) is True, timeout)


def press(window, key, modifiers=Qt.KeyboardModifier.NoModifier):
    QTest.keyClick(proxy(window), key, modifiers)


def click(window, selector):
    """A press on ``selector``, whatever the page's zoom."""
    point = centre(window, selector) * window.page.zoomFactor()
    QTest.mouseClick(proxy(window), Qt.MouseButton.LeftButton, pos=point)


def asking(window):
    """A task that waits for an answer: its question."""
    typed(window, "Change value.txt to new")
    press(window, Key.Key_Return)
    assert wait_for(lambda: window.controller.approval is not None)
    card = window.controller.approval
    assert wait_for(lambda: window.seen.get(card.id))
    return card


def step(n, *, at=None, text=None, seq=None, **fields):
    at = n * 100 if at is None else at
    return {
        "key": f"task:2:call:c{n}",
        "at": at,
        "kind": "read",
        "text": text or f"Read src/file_{n}.py",
        "target": f"src/file_{n}.py",
        "tool": "read",
        "calls": [f"c{n}"],
        "seq": seq or n + 10,
        "result": n + 10,
        "phases": [["Started", at], ["Finished", at + 4]],
        "ended": at + 4,
        **fields,
    }


def task(**fields):
    return {**TASK, "started_ms": int(time.time() * 1000) - 20_000, **fields}


def opened(window, feed, steps=(), now=None, **fields):
    """The tab open on a running task with these steps."""
    window.controller.open_work("activity")
    feed.answer(
        {
            "task": task(**fields),
            "now": {**NOW, **(now or {})},
            "rows": [[i, each] for i, each in enumerate(steps)],
            "count": len(steps),
            "earlier": [],
        }
    )
    count = min(len(steps), 300)
    assert wait_for(
        lambda: run_js(window, "document.querySelectorAll('.act-rows .act-row').length") == count
    )
    assert holds(window, "!document.querySelector('.act-bar').hidden")


def many(count, first=0):
    return [step(n) for n in range(first, first + count)]


def fixture():
    return recording("activity")


def play(feed, packets):
    feed.answer({key: value for key, value in packets[0].items() if key != "reset"})
    for packet in packets[1:]:
        feed.push(**{k: v for k, v in packet.items() if k not in ("session", "view")})


def test_edit_links_only_to_its_exact_session_change(windows):
    from gearfifth.app.view_model import ChangedFile

    window, feed = windows()
    path = "src/parser/names.py"
    edit = dict(kind="edit", tool="edit", target=path, text=f"Edited {path}")
    opened(window, feed, [step(0, **edit), step(1, **edit, mark="failed")])
    selector = ".act-links [data-act=change]"
    first = ChangedFile("other/names.py")
    target = ChangedFile(path, diff=f"--- a/{path}\n+++ b/{path}\n@@ -1 +1 @@\n-old\n+correct")
    window.view.set_work(changes=[first], selected=first.key)
    click(window, ".act-row")
    assert holds(window, "!!document.querySelector('.act-detail')")
    assert run_js(window, f"!document.querySelector('{selector}')")
    window.view.set_work(changes=[first, target])
    assert wait_for(lambda: text(window, selector) == "View in Changes")
    click(window, ".act-rows .act-item:nth-child(2) .act-row")
    assert holds(window, "!!document.querySelector('.act-item:nth-child(2) .act-detail')")
    assert run_js(window, f"!document.querySelector('{selector}')")
    click(window, ".act-row")
    click(window, selector)
    assert wait_for(lambda: window.view.work.view == "changes")
    assert window.view.work.selected == target.key
    assert holds(window, f"document.querySelector('.change-inspector')?.dataset.key === '{path}'")
    assert holds(window, f"document.activeElement.dataset.key === '{path}'")
    click(window, "#work-tab-activity")
    assert holds(window, "!!document.querySelector('.act-rows .act-item.open .act-detail')")


# --------------------------------------------------------------------- the frame


@pytest.mark.parametrize(
    ("size", "zoom", "width"),
    [
        ((1920, 1009), 1.25, 400),
        ((1536, 768), 1.25, 400),
        ((1440, 900), 1.0, 400),
        ((2336, 1466), 1.25, 560),
    ],
)
def test_two_tabs_fit_one_line_with_two_digit_counts(windows, size, zoom, width):
    from gearfifth.app.view_model import ChangedFile, JobRow

    window, feed = windows(size=size, zoom=zoom)
    window.view.set_work(
        changes=[ChangedFile(f"file-{i}") for i in range(88)],
        job_rows=[JobRow(f"job-{i}", "check", "exited") for i in range(88)],
    )
    opened(window, feed)
    for view in ("activity", "changes", "jobs"):
        window.controller.open_work(view)
        tab = "activity" if view == "jobs" else view
        assert holds(
            window, f"document.querySelector('.work-head .tab.on')?.dataset.view === '{tab}'"
        )
        found = get(
            window,
            "const head = document.querySelector('.work-head');"
            "const tabs = [...head.querySelectorAll('.tab')];"
            "return {labels: tabs.map(t => t.textContent),"
            " rows: new Set([...head.querySelectorAll('button')].map(b => b.getBoundingClientRect().top)).size,"
            " cut: tabs.filter(t => t.scrollWidth > t.clientWidth).map(t => t.textContent),"
            " over: tabs.at(-1).getBoundingClientRect().right > head.querySelector('[data-key=x]').getBoundingClientRect().left,"
            " small: tabs.filter(t => parseFloat(getComputedStyle(t).fontSize) < 13).length,"
            " refresh: !!head.querySelector('[data-key=refresh]'),"
            " width: Math.round(document.getElementById('work').getBoundingClientRect().width)};",
        )
        assert found == {
            "labels": ["Activity", "Changes88"],
            "rows": 1,
            "cut": [],
            "over": False,
            "small": 0,
            "refresh": False,
            "width": width,
        }


def test_every_view_starts_twelve_points_under_the_header(windows):
    from gearfifth.app.view_model import ChangedFile, JobRow

    window, feed = windows(size=(1440, 900))
    window.view.set_work(
        changes=[ChangedFile(f"file-{i}") for i in range(3)],
        job_rows=[JobRow(f"job-{i}", "check", "exited") for i in range(3)],
        plan=[{"text": "Read the parser", "status": "pending", "owner": ""}],
    )
    starts = {}
    for view, selector in {
        "activity": ".act-state",
        "plan": ".work-title",
        "changes": ".work-title",
        "timelines": ".tl-nav",
        "jobs": ".work-title",
    }.items():
        if view == "activity":
            opened(window, feed)
        else:
            window.controller.open_work(view)
        assert holds(window, f"!!document.querySelector('#work[data-view={view}] {selector}')")
        starts[view] = run_js(
            window,
            f"Math.round(document.querySelector('#work {selector}').getBoundingClientRect().top"
            " - (document.querySelector('.act-pages') || document.querySelector('.work-head')).getBoundingClientRect().bottom)",
        )
    assert starts == dict.fromkeys(starts, 12)
    # Read again stands in Changes, where it can be pressed.
    window.controller.open_work("changes")
    assert holds(window, "!!document.querySelector('#work[data-view=changes] .change-again')")
    again = []
    window.controller.refresh_work = lambda: again.append(True)
    click(window, "#work .change-again")
    assert wait_for(lambda: again == [True])
    where = "document.querySelector('.change-again').parentElement.className.split(' ')[0]"
    assert run_js(window, where) == "change-index"
    # With enough files for the find field, beside it.
    window.view.set_work(changes=[ChangedFile(f"file-{i}") for i in range(30)])
    assert holds(window, "!document.querySelector('.change-find').hidden")
    beside = (
        "const a = document.querySelector('.change-again').getBoundingClientRect();"
        "const f = document.querySelector('.change-find').getBoundingClientRect();"
        "return [a.left >= f.right, Math.abs((a.top + a.bottom) / 2 - (f.top + f.bottom) / 2) < 1]"
    )
    assert get(window, beside) == [True, True]
    click(window, "#work .change-again")
    assert wait_for(lambda: again == [True, True])


# --------------------------------------------------------------------- the steps


STEPS = [
    ("0:00", "Searched files", ""),
    ("0:00", "Listed src/orders", ""),
    ("0:01", "Read src/orders/filters.py", ""),
    ("0:01", "Read src/orders/api.py", ""),
    ("0:01", "Read tests/test_filters.py", ""),
    ("0:01", "Read docs/api.md", ""),
    ("0:02", "Edited src/orders/filters.py", "+6"),
    ("0:04", "Edited src/orders/api.py", "+6 −1"),
    ("0:05", "Edited src/orders/api.py", "+4"),
    ("0:06", "Read tests/test_filters.py", ""),
    ("0:07", "Wrote tests/test_filters.py", "+17 −1"),
    ("0:08", "python3 -m unittest discover -q -s tests", "exit 1 1.6 s"),
    ("0:11", "Edited src/orders/filters.py", "+1 −1"),
    ("0:12", "python3 -m unittest discover -q -s tests", "passed 1.6 s"),
    ("0:16", "Edited docs/api.md", "+3 −1"),
    ("0:17", "python3 -m http.server 0 --bind 127.0.0.1", "accepted"),
    ("0:18", "sh -c 'echo building; sleep 1; echo missing module >&2; exit 2'", "accepted"),
    ("0:19", "Model replied", ""),
]


def test_a_real_task_lists_each_step_with_its_time_and_outcome(windows):
    window, feed = windows()
    window.controller.open_work("activity")
    play(feed, fixture())
    assert wait_for(lambda: rows(window) == STEPS), rows(window)
    assert text(window, ".act-word") == "Done in 0:19"
    assert text(window, ".act-rest") == "the failed command now passes"
    assert text(window, ".act-line") == "3 code files untested · oldest 0:02"
    assert text(window, ".act-time-words") == "Model 0:08Steps 0:03You 0:07"
    # The finished checklist stays available after the task ends.
    assert get(window, "return document.querySelectorAll('.act-controls button').length") == 0
    assert text(window, ".act-plan-words") == "5 of 5"
    # Everything is the terminal's whole record, in its order.
    click(window, ".act-filter")
    assert holds(window, "document.querySelectorAll('.menu .entry').length === 5")
    press(window, Key.Key_Down)
    press(window, Key.Key_Return)
    whole = {}
    for packet in fixture():
        for index, row in packet.get("rows", ()):
            whole[index] = row
    assert wait_for(lambda: len(rows(window)) == len(whole) == 63)
    assert text(window, ".act-filter") == "Everything"
    shown = sentences(window)
    for index, row in whole.items():
        assert shown[index] == row.get("command", row["text"])


def test_find_gives_the_terminals_matches(windows):
    window, feed = windows()
    window.controller.open_work("activity")
    record = {}
    for packet in fixture():
        for index, row in packet.get("rows", ()):
            record[index] = row
    more = [
        step(70, text="Read src/Straße/Δοκιμή_ΟΔΟΣ.py", target="src/Straße/Δοκιμή_ΟΔΟΣ.py"),
        step(71, text="Used my_server.look_up", tool="my_server.look_up", target="", kind="run"),
        step(72, right="outcome unknown"),
        step(73, mark="refused", right="declined", result=None),
        step(74, mark="stopped", right="stopped", result=None),
        step(75, running=True, right="running", result=None, ended=None),
        step(76, mark="failed", right="path not found", detail=["path_not_found"]),
        {
            "key": "task:2:event:90",
            "at": 9000,
            "kind": "you",
            "text": "You sent guidance",
            "seq": 90,
        },
        {"key": "task:2:retry:3:1", "at": 9100, "kind": "think", "text": "Retrying model request"},
    ]
    rows_ = [record[i] for i in sorted(record)] + [
        {key: value for key, value in row.items() if value not in (None, "")} for row in more
    ]
    feed.answer(
        {
            "task": task(),
            "now": NOW,
            "rows": [[i, row] for i, row in enumerate(rows_)],
            "count": len(rows_),
        }
    )
    assert holds(window, "document.querySelectorAll('.act-rows .act-row').length > 20")
    steps = [
        TimelineStep(
            row["key"],
            row["at"],
            row["kind"],
            row["text"],
            row.get("seq"),
            tuple(row.get("calls", ())),
            row.get("right", ""),
            row.get("mark", ""),
            row.get("running", False),
            # The app shows the command of a row, so its words are found too.
            (*row.get("detail", ()), row.get("command", "")),
            row.get("result"),
            tuple(TimelinePhase(label, at, None) for label, at in row.get("phases", ())),
            _Tool(row.get("tool", ""), row["kind"], row.get("target", ""))
            if "tool" in row or "target" in row
            else None,
        )
        for row in rows_
    ]
    queries = [
        *("http.server", "unittest discover", "-m 127.0.0.1"),
        *("filters", "FILTERS.py edit", "plan update", "approved", "error", "failure", "success"),
        *("succeeded python3", "exit code 1", "waited", "input tokens", "directory listing"),
        *("text search", "running", "declined", "cancelled", "strasse", "ΣΤΡΑΣΣΕ", "δοκιμή_οδοσ"),
        *(
            "my server call",
            "look_up",
            "path_not_found",
            "guidance",
            "retrying",
            "started finished",
        ),
        *(
            "background launch",
            "no such step",
            "think",
            "you",
            "proposed queued",
            "  edit  api.md ",
        ),
    ]
    for query in queries:
        expected = [found.key for found in matched_steps(steps, query)]
        run_js(
            window,
            "(() => { const f = document.querySelector('.act-find input');"
            f" f.value = {json.dumps(query)}; f.dispatchEvent(new Event('input')); }})()",
        )
        assert wait_for(
            lambda: (
                get(
                    window,
                    "return [...document.querySelectorAll('.act-rows .act-item')].map(n => n.dataset.key)",
                )
                == expected
            )
        ), query
        count = len(expected)
        assert text(window, ".act-matched") == f"{count} match{'' if count == 1 else 'es'}"


def test_find_goes_through_the_matches_and_escape_brings_back_the_place(windows):
    window, feed = windows(size=(1440, 700))
    opened(window, feed, many(120))
    typed(window, "Keep this draft")
    run_js(
        window,
        "const b = document.querySelector('.act-list'); b.dispatchEvent(new WheelEvent('wheel',"
        " {deltaY: -400})); b.scrollTop = 900; 1",
    )
    assert holds(window, "!document.querySelector('.act-pill').hidden")
    place = run_js(window, "document.querySelector('.act-list').scrollTop")
    click(window, ".act-find input")
    QTest.keyClicks(proxy(window), "file_11")
    assert wait_for(lambda: text(window, ".act-matched") == "11 matches")
    assert sentences(window)[0] == "Read src/file_11.py" and len(sentences(window)) == 11
    at = "document.querySelector('.act-item.match')?.dataset.key"
    for key, modifiers, expected, shown in (
        (Key.Key_Return, Qt.KeyboardModifier.NoModifier, "c11", "1 of 11"),
        (Key.Key_Down, Qt.KeyboardModifier.NoModifier, "c110", "2 of 11"),
        (Key.Key_Up, Qt.KeyboardModifier.NoModifier, "c11", "1 of 11"),
        (Key.Key_Return, Qt.KeyboardModifier.ShiftModifier, "c119", "11 of 11"),
        (Key.Key_Return, Qt.KeyboardModifier.NoModifier, "c11", "1 of 11"),
    ):
        press(window, key, modifiers)
        assert wait_for(lambda: run_js(window, at) == f"task:2:call:{expected}")
        assert text(window, ".act-matched") == shown
    QTest.keyClicks(proxy(window), "zz")
    assert wait_for(lambda: text(window, ".act-none") == "No matching steps")
    press(window, Key.Key_Escape)
    assert holds(window, "document.querySelectorAll('.act-rows .act-row').length === 120")
    assert run_js(window, "document.querySelector('.act-list').scrollTop") == pytest.approx(
        place, abs=1
    )
    assert run_js(window, "document.querySelector('.act-find input').value") == ""
    press(window, Key.Key_Escape)
    assert wait_for(lambda: active(window) == "Message")
    assert run_js(window, "document.querySelector('.composer textarea').value") == "Keep this draft"
    assert feed.client.sent("cancel") == []


# --------------------------------------------------------------------- live updates


def test_updates_change_only_their_own_rows_and_keep_the_draft_the_selection_and_the_focus(windows):
    window, feed = windows()
    running = step(5, text="Reading src/file_5.py", running=True, right="running", ended=None)
    opened(window, feed, [*many(5), {k: v for k, v in running.items() if v is not None}])
    typed(window, "Keep this draft")
    press(window, Key.Key_Left, Qt.KeyboardModifier.ShiftModifier)
    run_js(
        window,
        "window.before = [...document.querySelectorAll('.act-item')];"
        "window.parts = [...document.querySelectorAll('.act-rows .act-what')].map(n => n.firstChild); 1",
    )
    assert run_js(window, "!!document.querySelector('.act-rows .act-dots')")
    assert holds(window, "/^\\d+ s$/.test(document.querySelector('[data-since]').textContent)")
    feed.push(rows=[[5, step(5, right="4 ms")], [6, step(6)]], count=7)
    assert wait_for(lambda: len(rows(window)) == 7)
    assert run_js(window, "!document.querySelector('.act-rows .act-dots')")
    same = (
        "const now = [...document.querySelectorAll('.act-item')];"
        "return [before.slice(0, 6).every((n, i) => n === now[i]),"
        " parts.slice(0, 5).every((n, i) => n === now[i].querySelector('.act-what').firstChild)]"
    )
    assert get(window, same) == [True, True]
    field = "document.querySelector('.composer textarea')"
    assert active(window) == "Message"
    assert run_js(window, f"{field}.selectionEnd - {field}.selectionStart") == 1
    assert run_js(window, f"{field}.value") == "Keep this draft"


def test_rows_that_move_or_disappear_keep_their_nodes_and_the_focus(windows):
    window, feed = windows()
    opened(window, feed, many(6))
    run_js(
        window,
        "document.querySelectorAll('.act-row')[3].focus();"
        "window.third = document.querySelectorAll('.act-item')[3]; 1",
    )
    # A row takes the place of another one, which comes after it.
    feed.push(rows=[[3, step(40, at=300)], [4, step(3)], [5, step(4)], [6, step(5)]], count=7)
    assert wait_for(lambda: len(rows(window)) == 7)
    assert sentences(window)[3:5] == ["Read src/file_40.py", "Read src/file_3.py"]
    assert run_js(window, "document.querySelectorAll('.act-item')[4] === third")
    assert run_js(window, "document.activeElement === third.firstElementChild")
    # The record is shorter now: what is past its end is gone, and the focus has a row.
    feed.push(rows=[[2, step(2)]], count=3)
    assert wait_for(lambda: len(rows(window)) == 3)
    assert run_js(window, "document.activeElement.closest('.act-item')?.dataset.key") == (
        "task:2:call:c2"
    )
    assert run_js(window, "document.querySelectorAll('.act-row[tabindex=\"0\"]').length") == 1


def test_reading_earlier_rows_keeps_every_one_in_its_place_while_steps_arrive(windows):
    window, feed = windows(size=(1440, 760), zoom=1.25)
    opened(window, feed, many(90))
    assert holds(
        window,
        "(() => { const b = document.querySelector('.act-list');"
        " return b.scrollTop + b.clientHeight >= b.scrollHeight - 1; })()",
    )
    run_js(
        window,
        "const b = document.querySelector('.act-list'); b.dispatchEvent(new WheelEvent('wheel',"
        " {deltaY: -300})); b.scrollTop -= 640; 1",
    )
    assert wait_for(lambda: text(window, ".act-pill") == "Latest")
    eye = (
        "const b = document.querySelector('.act-list').getBoundingClientRect();"
        "const row = [...document.querySelectorAll('.act-rows .act-row')]"
        ".find(r => r.getBoundingClientRect().top >= b.top + 60);"
        "return [row.parentNode.dataset.key, row.getBoundingClientRect().top]"
    )
    key, top = get(window, eye)
    here = f"document.querySelector('[data-key=\"{key}\"] .act-row').getBoundingClientRect().top"
    for n in range(90, 290):
        fields = {}
        if n == 120:  # the state bar grows by two lines
            plan = {"done": 1, "total": 4, "current": "Read the rest"}
            fields["now"] = {**NOW, "you": "Needs you within about 5s", "plan": plan}
        feed.push(rows=[[n, step(n)]], count=n + 1, **fields)
        if n % 40 == 0:
            assert wait_for(lambda: text(window, ".act-pill") == f"{n - 89} new steps")
            assert abs(run_js(window, here) - top) < 0.75
    assert wait_for(lambda: text(window, ".act-pill") == "200 new steps")
    assert abs(run_js(window, here) - top) < 0.75
    click(window, ".act-pill")
    assert holds(
        window,
        "(() => { const b = document.querySelector('.act-list');"
        " return b.scrollTop + b.clientHeight >= b.scrollHeight - 1"
        " && document.querySelector('.act-pill').hidden; })()",
    )
    feed.push(rows=[[290, step(290)]], count=291)
    assert wait_for(lambda: sentences(window)[-1] == "Read src/file_290.py")
    assert holds(
        window,
        "(() => { const b = document.querySelector('.act-list');"
        " return b.scrollTop + b.clientHeight >= b.scrollHeight - 1; })()",
    )


def test_an_opened_row_stops_following_and_closing_it_at_the_bottom_follows_again(windows):
    window, feed = windows(size=(1440, 700))
    opened(window, feed, many(60))
    click(window, ".act-rows .act-item:last-child .act-row")
    assert holds(window, "!!document.querySelector('.act-rows .act-item:last-child .act-detail')")
    key = run_js(window, "document.querySelector('.act-item.open').dataset.key")
    here = f"document.querySelector('[data-key=\"{key}\"] .act-row').getBoundingClientRect().top"
    top = run_js(window, here)
    feed.push(rows=[[60 + n, step(60 + n)] for n in range(3)], count=63)
    assert wait_for(lambda: text(window, ".act-pill") == "3 new steps")
    assert abs(run_js(window, here) - top) < 0.75
    click(window, ".act-pill")
    assert holds(window, "!document.querySelector('.act-detail')")
    click(window, ".act-rows .act-item:last-child .act-row")
    assert holds(window, "!!document.querySelector('.act-detail')")
    press(window, Key.Key_Return)
    assert holds(window, "!document.querySelector('.act-detail')")
    feed.push(rows=[[63, step(63)]], count=64)
    assert holds(
        window,
        "(() => { const b = document.querySelector('.act-list');"
        " return document.querySelectorAll('.act-rows .act-row').length === 64"
        " && b.scrollTop + b.clientHeight >= b.scrollHeight - 1; })()",
    )


def test_the_pill_covers_no_line_and_the_dots_stand_on_the_text_line(windows):
    window, feed = windows(size=(1440, 700), zoom=1.25)
    opened(window, feed, many(60))
    middle = (
        "const box = document.querySelector('.act-item.live');"
        "const y = n => { const r = n.getBoundingClientRect(); return r.top + r.height / 2; };"
        "const range = document.createRange(); range.selectNodeContents(box.querySelector('.act-what'));"
        "const dots = [...box.querySelectorAll('.act-dots i')];"
        "return Math.max(...dots.map(d => Math.abs(y(d) - y(range))))"
    )
    # A live time stands beside them or not.
    feed.push(now={**NOW, "since_ms": int(time.time() * 1000) + 3_000})
    assert holds(window, "document.querySelector('.act-item.live .act-took').textContent === ''")
    assert get(window, middle) < 1
    feed.push(now={**NOW, "since_ms": int(time.time() * 1000) - 3_000})
    assert holds(window, "document.querySelector('.act-item.live .act-took').textContent !== ''")
    assert get(window, middle) < 1
    run_js(window, "document.querySelector('.act-rows .act-item:last-child .act-row').focus(); 1")
    press(window, Key.Key_Return)
    assert holds(window, "!!document.querySelector('.act-detail')")
    below_detail = (
        "return document.querySelector('.act-pill').getBoundingClientRect().top"
        " - [...document.querySelectorAll('.act-detail > :not([hidden])')].at(-1).getBoundingClientRect().bottom"
    )
    assert holds(window, "!document.querySelector('.act-pill').hidden")
    assert get(window, below_detail) >= 0
    feed.push(rows=[[60, step(60, text="Read src/last.py", target="src/last.py")]], count=61)
    assert wait_for(lambda: text(window, ".act-pill") == "1 new step")
    run_js(window, "const b = document.querySelector('.act-list'); b.scrollTop = b.scrollHeight; 1")
    below = (
        "const pill = document.querySelector('.act-pill').getBoundingClientRect();"
        "return pill.top - Math.max(...[...document.querySelectorAll('.act-rows .act-row, .act-item.live')]"
        ".map(n => n.getBoundingClientRect().bottom))"
    )
    assert get(window, below) >= 0


def test_a_long_task_draws_its_newest_rows_and_earlier_ones_when_asked(windows):
    window, feed = windows()
    total = 10_000
    window.controller.open_work("activity")
    feed.answer(
        {
            "task": task(),
            "now": NOW,
            "count": total,
            "rows": [[n, step(n)] for n in range(total - 400, total)],
        }
    )
    drawn = "document.querySelectorAll('.act-rows .act-row').length"
    assert holds(window, drawn + " === 300")
    assert text(window, ".act-earlier") == "Earlier steps (100)"
    for start in range(total - 800, -1, -400):
        feed.push(rows=[[n, step(n)] for n in range(start, start + 400)], count=total)
    assert wait_for(lambda: text(window, ".act-earlier") == "Earlier steps (9,700)")
    assert run_js(window, drawn) == 300
    run_js(
        window,
        "const b = document.querySelector('.act-list'); b.dispatchEvent(new WheelEvent('wheel',"
        " {deltaY: -300})); b.scrollTop = 0; 1",
    )
    assert holds(window, "!document.querySelector('.act-pill').hidden")
    first = "document.querySelector('[data-key=\"task:2:call:c9700\"] .act-row').getBoundingClientRect().top"
    top = run_js(window, first)
    click(window, ".act-earlier")
    assert holds(window, drawn + " === 600")
    assert text(window, ".act-earlier") == "Earlier steps (9,400)"
    assert abs(run_js(window, first) - top) < 0.75
    # A new step at the end changes nothing the person reads.
    feed.push(rows=[[total, step(total)]], count=total + 1)
    assert holds(window, drawn + " === 601")
    assert abs(run_js(window, first) - top) < 0.75
    # Following again, the newest 300 are drawn.
    click(window, ".act-pill")
    assert holds(window, drawn + " === 300")


# --------------------------------------------------------------------- the state bar


def buttons(window):
    return get(
        window,
        "return [...document.querySelectorAll('.act-controls button')].map(b => b.textContent)",
    )


def test_the_state_bar_controls_the_task_and_says_a_refusal_in_place(windows):
    window, feed = windows()
    plan = {"done": 1, "total": 5, "current": "Pass the new limits"}
    opened(window, feed, many(3), {"plan": plan, "you": "Needs you within about 5s"})
    assert text(window, ".act-word") == "Working" and buttons(window) == ["Pause"]
    assert holds(window, "/^0:[2-5]\\d$/.test(document.querySelector('.act-clock').textContent)")
    assert text(window, ".act-line") == "Needs you within about 5s"
    assert text(window, ".act-plan-words") == "1 of 5 · Pass the new limits"
    assert get(
        window, "return [...document.querySelectorAll('.act-track i')].map(i => i.className)"
    ) == [*("done", "now", "", "", "")]
    sent = feed.client.sent
    click(window, "[data-control=hold]")
    session = feed.session
    assert wait_for(
        lambda: sent("control") == [{"action": "hold", "session": session, "task_seq": 2}]
    )
    feed.said(False, "A question is open: answer it first")
    assert wait_for(lambda: text(window, ".act-line") == "A question is open: answer it first")
    feed.push(now={**NOW, "holding": True})
    assert wait_for(lambda: text(window, ".act-word") == "Pausing after this step")
    assert buttons(window) == ["Cancel"]
    click(window, "[data-control=resume]")
    assert wait_for(
        lambda: sent("control")[-1] == {"action": "resume", "session": session, "task_seq": 2}
    )
    hold = {
        "state": "held",
        "by": "rule",
        "words": "before any change to filters.py",
        "next": "Edit filters.py",
        "since_ms": int(time.time() * 1000) - 12_000,
        "seq": 41,
    }
    feed.push(now={**NOW, "level": "held", "headline": "Held by your rule", "hold": hold})
    assert wait_for(lambda: text(window, ".act-word") == "Paused")
    assert buttons(window) == ["Run one step", "Resume"]
    assert holds(window, "/^0:[1-5]\\d$/.test(document.querySelector('.act-clock').textContent)")
    assert holds(
        window,
        "document.querySelector('.act-line').textContent === 'Pause point · before any change to filters.py'",
        timeout=12,
    )
    # Nothing runs while it is paused, and nothing says so.
    assert run_js(window, "document.querySelector('.act-item.live').hidden")
    click(window, "[data-control=step]")
    expected = {"action": "step", "session": session, "task_seq": 2, "hold_seq": 41}
    assert wait_for(lambda: sent("control")[-1] == expected)
    feed.push(now={**NOW, "hold": {**hold, "state": "stepping"}})
    assert wait_for(lambda: text(window, ".act-word") == "Running one step")
    assert buttons(window) == []
    feed.push(now={**NOW, "level": "held", "hold": {**hold, "by": "you", "words": ""}})
    assert wait_for(lambda: text(window, ".act-line") == "Next · Edit filters.py")
    click(window, "[data-control=resume]")
    assert wait_for(lambda: sent("control")[-1] == {**expected, "action": "resume"})
    # The person's draft and the conversation are as they were.
    assert feed.client.sent("cancel") == [] and window.view.find("notice") is None
    # The plan line opens Plan.
    feed.push(now={**NOW, "plan": plan})
    assert holds(window, "!document.querySelector('.act-plan').hidden")
    click(window, ".act-plan")
    assert wait_for(lambda: window.view.work.view == "plan")


def test_each_state_has_its_word_its_dot_and_one_more_line(windows):
    window, feed = windows()
    command = step(
        3,
        kind="run",
        tool="shell",
        command="pytest -q",
        text="Command started · pytest",
        running=True,
        right="running",
        at=18_000,
        phases=[["Started", 8_000]],
    )
    opened(
        window, feed, [*many(3), {k: v for k, v in command.items() if k not in ("ended", "result")}]
    )
    dot = "document.querySelector('.act-dot').className"
    usual = {"low_ms": 6000, "high_ms": 9000, "runs": 4}
    for now, word, tone, line in (
        ({"usual": usual}, "Working", "works", "Step time [1-5]\\d s · usually 6–9 s"),
        (
            {"eye": ["The test run failed 0:04 ago."], "level": "keep_an_eye", "usual": usual},
            *("Working", "works", "Keep an eye · The test run failed 0:04 ago."),
        ),
        ({"still_open": ["▓ 3 code files untested"]}, "Working", "works", "3 code files untested"),
        (
            {"level": "needs_you", "can_control": False, "lines": ["You said yes to this at 0:04"]},
            *("Needs your answer", "asks", "You said yes to this at 0:04"),
        ),
    ):
        feed.push(now={**NOW, "since_ms": int(time.time() * 1000), **now})
        assert holds(
            window,
            f"document.querySelector('.act-word').textContent === '{word}' && "
            f"/^{line}$/.test(document.querySelector('.act-line').textContent)",
        ), now
        assert run_js(window, dot) == "act-dot " + tone
    for headline, level, mark, row, word, tone, rest in (
        (
            "Done in 0:19 · last command failed ✗",
            "done",
            "failed",
            "",
            "Done in 0:19",
            "failed",
            "last command failed",
        ),
        ("Stopped by you", "stopped", "", "stopped", "Stopped by you", "off", ""),
        ("Stopped: model error", "stopped", "", "failed", "Stopped: model error", "failed", ""),
        ("Done in 2:31", "done", "", "", "Done in 2:31", "done", ""),
    ):
        ended = task(ended_ms=int(time.time() * 1000))
        end = {"key": "task:2:event:60", "at": 19_000, "kind": "think", "text": word, "mark": row}
        feed.push(
            task=ended,
            now={**NOW, "level": level, "headline": headline, "mark": mark, "can_control": False},
            rows=[[4, end]],
            count=5,
        )
        assert wait_for(lambda: text(window, ".act-word") == word), word
        assert run_js(window, dot) == "act-dot " + tone
        assert text(window, ".act-rest") == rest
    # Once it has ended nothing pulses and no time goes on.
    assert run_js(window, "document.querySelector('.act-item.live').hidden")


def test_review_request_brings_the_question_into_view_and_its_keys_stay_its_own(windows):
    window, feed = windows()
    card = asking(window)
    waiting = {
        "key": "task:2:approval:a1",
        "at": 2000,
        "kind": "you",
        "text": "Approval · value.txt",
        "right": "waiting",
        "running": True,
        "calls": [card.call_id],
        "phases": [["Requested", 2000]],
    }
    opened(
        window,
        feed,
        [*many(2), waiting],
        {"level": "needs_you", "can_control": False, "since_ms": int(time.time() * 1000)},
    )
    assert sentences(window)[-1] == "Waiting for you · value.txt"
    assert buttons(window) == ["Review request"]
    # The question has the focus: the panel takes none of its keys.
    run_js(window, "document.querySelector('.question').focus(); 1")
    press(window, Key.Key_D)
    assert holds(window, "!!document.querySelector('.question pre.details')")
    run_js(window, "document.querySelector('.composer textarea').focus(); 1")
    click(window, "[data-control=review]")
    assert wait_for(
        lambda: run_js(window, "document.activeElement.dataset.question") == str(card.id)
    )
    assert window.controller.approval is card and feed.client.sent("approve") == []
    # The row that waits opens on the same question.
    click(window, ".act-item.asks .act-row")
    assert holds(window, "!!document.querySelector('.act-detail [data-act=show]')")
    assert text(window, ".act-detail [data-act=show]") == "Review request"
    click(window, ".act-detail [data-act=show]")
    assert wait_for(
        lambda: run_js(window, "document.activeElement.dataset.question") == str(card.id)
    )
    # Answered, it folds into its step, which takes its place with what it had.
    done = step(8, at=2400, kind="edit", tool="edit", text="Edited value.txt", target="value.txt")
    done.update(calls=[card.call_id], right="+1 −1", phases=[["Started", 2400], ["Finished", 2404]])
    answered = {**waiting, "right": "approved", "running": False, "ended": 2300}
    answered["phases"] = [["Requested", 2000], ["Approved", 2300]]
    feed.push(rows=[[2, answered], [3, done]], count=4, now={**NOW})
    assert wait_for(lambda: sentences(window)[-1] == "Edited value.txt")
    assert len(sentences(window)) == 3
    phases = "[...document.querySelectorAll('.act-item.open .act-phases span')].map(s => s.textContent).join('|')"
    assert wait_for(
        lambda: (
            run_js(window, phases)
            == "0:02.000|Approval requested|0:02.300|Approved|0:02.400|Started|0:02.404|Finished"
        )
    )


# --------------------------------------------------------------------- an opened row


def finish(window, feed):
    """A task with one finished step in the conversation, folded; its journal number."""
    card = asking(window)
    window.controller.answer(card, "once")
    assert wait_for(lambda: not window.controller.task_running)
    (done,) = [each for each in window.view.steps() if each.call_id == card.call_id]
    return done


def test_show_in_conversation_unfolds_the_task_opens_the_step_and_moves_the_focus(windows):
    for size, closes in (((1440, 900), False), ((900, 700), True)):
        window, feed = windows(size=size)
        feed.client.silent = False
        done = finish(window, feed)
        feed.client.silent = True
        row = step(4, kind="edit", tool="edit", text="Edited value.txt", target="value.txt")
        row.update(calls=[done.call_id], result=done.seq, right="+1 −1")
        opened(window, feed, [*many(2), row], ended_ms=int(time.time() * 1000))
        assert not run_js(window, f"!!document.querySelector('[data-step=\"{done.id}\"].open')")
        click(window, ".act-rows .act-item:last-child .act-row")
        assert holds(window, "!!document.querySelector('.act-detail [data-act=show]')")
        assert text(window, ".act-detail [data-act=show]") == "Show in conversation"
        click(window, ".act-detail [data-act=show]")
        assert wait_for(
            lambda: run_js(window, "document.activeElement.dataset.step") == str(done.id)
        )
        assert run_js(window, "document.activeElement.getAttribute('aria-expanded')") == "true"
        assert run_js(window, "!!document.querySelector('.item.work.open .steps')")
        assert wait_for(lambda: window.view.work.open is not closes)


def test_a_result_the_conversation_no_longer_holds_is_read_into_its_row(windows):
    window, feed = windows()
    opened(window, feed, [*many(2), step(2, parent="c0", text="Subagent · Read src/file_2.py")])
    assert sentences(window)[-1] == "Read src/file_2.py"
    assert run_js(window, "!!document.querySelector('.act-item.child')")
    click(window, ".act-item.child .act-row")
    assert holds(window, "!!document.querySelector('.act-detail [data-act=output]')")
    links = "[...document.querySelectorAll('.act-links button')].map(b => b.textContent).join('|')"
    assert run_js(window, links) == "Read its output|Note to the main agent"
    click(window, "[data-act=output]")

    def asked():
        found = [
            n
            for n, method, params in feed.client.requests
            if method == "inspect" and params.get("event_seq") == 12
        ]
        return found[-1] if found else None

    assert wait_for(asked)
    assert "Reading…" in text(window, ".act-output")
    page = {"view": "details", "data": {"text": "<b>first</b>\nsecond\n", "next_offset": None}}
    feed.client.receive({"id": asked(), "result": page})
    assert wait_for(lambda: text(window, ".act-output .output pre") == "<b>first</b>\nsecond\n")
    assert not run_js(window, "!!document.querySelector('.act-output b')")
    assert text(window, "[data-act=output]") == "Hide its output"
    # An update of the row keeps what was read, and the focus.
    run_js(window, "window.shown = document.querySelector('.act-output .output'); 1")
    feed.push(rows=[[2, step(2, parent="c0", detail=["Took 1 ms", "Seen"])]], count=3)
    assert holds(window, "document.querySelector('.act-lines').textContent.includes('Seen')")
    assert run_js(window, "document.querySelector('.act-output .output') === shown")
    click(window, "[data-act=output]")
    assert holds(window, "!document.querySelector('.act-output .output')")


def test_a_note_about_a_step_goes_out_with_its_time_and_leaves_the_draft_alone(windows):
    window, feed = windows()
    edit = step(3, at=22_300, kind="edit", tool="edit", text="Edited names.py", right="+14 −9")
    opened(window, feed, [*many(3), edit])
    typed(window, "Keep this draft")
    press(window, Key.Key_Left, Qt.KeyboardModifier.ShiftModifier)
    run_js(window, "document.querySelector('.act-rows .act-item:last-child .act-row').focus(); 1")
    press(window, Key.Key_M)
    focused = "document.activeElement.closest('.act-note') !== null"
    assert holds(window, focused)
    QTest.keyClicks(proxy(window), "Keep h and . in the name!")
    # Steps that arrive meanwhile leave the words, the caret and the focus as they are.
    feed.push(rows=[[3, {**edit, "detail": ["Seen"]}], [4, step(4)]], count=5)
    assert wait_for(lambda: len(rows(window)) == 5)
    assert run_js(window, focused)
    press(window, Key.Key_Escape)
    assert holds(window, "!document.querySelector('.act-note input')")
    assert run_js(window, "document.activeElement.className") == "act-row"
    assert feed.client.sent("control") == [] and feed.client.sent("cancel") == []
    press(window, Key.Key_M)
    assert holds(window, focused)
    QTest.keyClicks(proxy(window), "Keep the old name")
    press(window, Key.Key_Return)
    expected = {
        "action": "note",
        "session": feed.session,
        "task_seq": 2,
        "about": "0:22, Edited names.py +14 −9",
        "text": "Keep the old name",
    }
    assert wait_for(lambda: feed.client.sent("control") == [expected])
    # Refused, the note stays to be sent again; taken, it goes.
    feed.said(False, "A question is open: answer it first")
    assert wait_for(lambda: text(window, ".act-line") == "A question is open: answer it first")
    assert run_js(window, "document.activeElement.value") == "Keep the old name"
    press(window, Key.Key_Return)
    assert wait_for(lambda: feed.client.sent("control") == [expected] * 2)
    feed.said(True, "Note queued for the next step")
    assert wait_for(lambda: text(window, ".act-line") == "Note queued for the next step")
    assert run_js(window, "document.activeElement.className") == "act-row"
    field = "document.querySelector('.composer textarea')"
    assert run_js(
        window, f"[{field}.value, {field}.selectionStart, {field}.selectionEnd].join()"
    ) == ("Keep this draft,14,15")
    # A task that ends while a note is written keeps the note and says why it stays.
    press(window, Key.Key_M)
    assert holds(window, focused)
    QTest.keyClicks(proxy(window), "Too late")
    feed.push(
        task=task(ended_ms=int(time.time() * 1000)),
        now={**NOW, "level": "done", "headline": "Done in 0:30"},
    )
    assert wait_for(lambda: text(window, ".act-word") == "Done in 0:30")
    assert run_js(window, "document.activeElement.value") == "Too late"
    press(window, Key.Key_Return)
    assert wait_for(lambda: text(window, ".act-line") == "This task has ended. Esc drops the note.")
    assert run_js(window, "document.activeElement.value") == "Too late"
    assert len(feed.client.sent("control")) == 2


def test_stopping_a_job_asks_once_in_place(windows):
    window, feed = windows()
    launch = step(2, kind="run", tool="background", text="Background launch · python3")
    launch.update(command="python3 -m http.server", right="accepted")
    job = {
        "key": "task:2:job:job-abcdefghijkl",
        "at": 250,
        "kind": "run",
        "text": "Background job · http.server",
        "right": "running",
        "running": True,
        "calls": ["c2"],
        "tool": "background",
        "target": "python3",
        "command": "python3 -m http.server",
        "job": "job-abcdefghijkl",
        "launch": 12,
        "phases": [["Job created", 250], ["Process started", 260]],
    }
    ended = int(time.time() * 1000)
    # The job outlives its task, and its launch is one row with it.
    window.controller.open_work("activity")
    feed.answer(
        {
            "task": task(ended_ms=ended),
            "now": {**NOW, "level": "done", "headline": "Done in 0:20"},
            "rows": [[0, step(0)], [1, step(1)], [2, launch], [3, job]],
            "count": 4,
        }
    )
    assert wait_for(lambda: len(rows(window)) == 3)
    assert rows(window)[-1][1] == "python3 -m http.server"
    assert rows(window)[-1][2].startswith("running ")
    click(window, ".act-rows .act-item:last-child .act-row")
    assert holds(window, "!!document.querySelector('[data-act=stop]')")
    click(window, "[data-act=stop]")
    assert wait_for(lambda: active(window) is None or "Keep" in text(window, ".act-ask"))
    assert wait_for(lambda: run_js(window, "document.activeElement.dataset.act") == "keep")
    press(window, Key.Key_Escape)
    assert holds(window, "!document.querySelector('[data-act=keep]')")
    assert feed.client.sent("control") == []
    click(window, "[data-act=stop]")
    assert holds(window, "!!document.querySelector('[data-act=stop-now]')")
    click(window, "[data-act=stop-now]")
    expected = {"action": "stop_job", "session": feed.session, "job": job["job"], "call": "c2"}
    assert wait_for(lambda: feed.client.sent("control") == [expected])
    feed.said(True, "Background job stopped")
    assert wait_for(lambda: text(window, ".act-line") == "Background job stopped")


# --------------------------------------------------------------------- keys


def test_keys_move_open_find_and_control_and_escape_goes_back_one_thing_at_a_time(windows):
    window, feed = windows(size=(1440, 700))
    failed = step(30, kind="run", tool="shell", command="pytest -q", text="Ran pytest")
    failed.update(
        mark="failed", right="exit 1", phases=[["Started", 3000], ["Failed", 9000]], ended=9000
    )
    opened(window, feed, [*many(30), failed, *many(29, 31)])
    at = "document.activeElement.closest('.act-item')?.dataset.key.split(':').pop()"
    # One tab stop, reached from the find row with Tab.
    assert run_js(window, "document.querySelectorAll('.act-row[tabindex=\"0\"]').length") == 1
    run_js(window, "document.querySelector('.act-filter').focus(); 1")
    press(window, Key.Key_Tab)
    assert wait_for(lambda: run_js(window, at) == "c59")
    page = run_js(
        window,
        "Math.max(1, Math.floor(document.querySelector('.act-list').clientHeight / "
        "document.querySelector('.act-rows .act-item').offsetHeight) - 1)",
    )
    for key, expected in (
        (Key.Key_Up, 58),
        (Key.Key_PageUp, 58 - int(page)),
        (Key.Key_PageDown, 58),
        (Key.Key_Down, 59),
        (Key.Key_Down, 59),
        (Key.Key_Home, 0),
        (Key.Key_End, 59),
        (Key.Key_Exclam, 30),
    ):
        press(window, key)
        assert wait_for(lambda: run_js(window, at) == f"c{expected}"), expected
        inside = (
            "(() => { const r = document.activeElement.getBoundingClientRect(),"
            " b = document.querySelector('.act-list').getBoundingClientRect();"
            " return r.top >= b.top - 1 && r.bottom <= b.bottom + 1; })()"
        )
        assert run_js(window, inside)
    # Last failure opened the row; Enter and Space close it and open it.
    expanded = "document.activeElement.getAttribute('aria-expanded')"
    assert run_js(window, expanded) == "true"
    press(window, Key.Key_Return)
    assert wait_for(lambda: run_js(window, expanded) == "false")
    press(window, Key.Key_Space)
    assert wait_for(lambda: run_js(window, expanded) == "true")

    def control(action):
        return wait_for(
            lambda: [sent["action"] for sent in feed.client.sent("control")][-1:] == [action]
        )

    press(window, Key.Key_H)
    assert control("hold")
    press(window, Key.Key_Period)  # one step only while it is paused
    hold = {"state": "held", "by": "you", "words": "", "next": "", "since_ms": 1, "seq": 41}
    feed.push(now={**NOW, "level": "held", "hold": hold})
    assert wait_for(lambda: buttons(window) == ["Run one step", "Resume"])
    for key, action in ((Key.Key_Period, "step"), (Key.Key_H, "resume")):
        press(window, key)
        assert control(action) and feed.client.sent("control")[-1]["hold_seq"] == 41
    # Other letters stay the page's: nothing is typed anywhere.
    for key in (Key.Key_A, Key.Key_Y, Key.Key_N, Key.Key_S):
        press(window, key)
    press(window, Key.Key_Slash)
    assert wait_for(lambda: active(window) == "Find steps by file, action or outcome")
    QTest.keyClicks(proxy(window), "h.m!/")
    assert run_js(window, "document.activeElement.value") == "h.m!/"
    assert len(feed.client.sent("control")) == 3
    # Escape: the find, then the opened row, then the message box; never the task.
    press(window, Key.Key_Escape)
    assert holds(window, "document.querySelector('.act-find input').value === ''")
    run_js(window, "document.querySelector('.act-item.open .act-row').focus(); 1")
    press(window, Key.Key_Escape)
    assert holds(window, "!document.querySelector('.act-item.open')")
    assert run_js(window, at) == "c30"
    press(window, Key.Key_Escape)
    assert wait_for(lambda: active(window) == "Message")
    assert feed.client.sent("cancel") == []
    assert run_js(window, "document.querySelector('.composer textarea').value") == ""
    # In the message box the same letters are text.
    QTest.keyClicks(proxy(window), "h.!/")
    assert run_js(window, "document.querySelector('.composer textarea').value") == "h.!/"
    assert len(feed.client.sent("control")) == 3


# --------------------------------------------------------------------- around the record


def test_the_tab_before_the_first_task_while_it_waits_and_when_it_cannot_be_read(windows):
    window, feed = windows()
    window.controller.open_work("activity")
    assert holds(window, "!!document.querySelector('.act-empty .skeleton')")
    feed.answer({"task": None, "count": 0, "rows": [], "now": None, "earlier": []})
    assert wait_for(lambda: text(window, ".act-empty .title") == "Nothing has run yet")
    assert run_js(window, "document.querySelector('.act-bar').hidden")
    assert holds(window, "document.querySelector('.act-find input').offsetWidth > 0")
    assert text(window, ".act-filter") == "Summary"
    open_steps_menu_item(window, "Everything")
    assert wait_for(lambda: text(window, ".act-filter") == "Everything")
    open_steps_menu_item(window, "Summary")
    # The first task begins while it is shown.
    feed.push(reset=True, task=task(), now=NOW, rows=[[0, step(0)]], count=1)
    assert wait_for(lambda: sentences(window) == ["Read src/file_0.py"])
    assert run_js(window, "document.querySelector('.act-empty').hidden")
    assert text(window, ".act-item.live .act-what") == "Thinking"
    # The record stops: the steps stay, with one line and a way to ask again.
    feed.push(failed=True)
    assert wait_for(
        lambda: text(window, ".act-halted") == "The record of this session stopped.Try again"
    )
    assert sentences(window) == ["Read src/file_0.py"] and buttons(window) == []
    assert run_js(window, "document.querySelector('.act-item.live').hidden")
    count = len(feed.client.sent("activity"))
    click(window, ".act-halted button")
    assert wait_for(lambda: feed.client.sent("activity")[count:] == [{"open": True}])
    feed.answer({"task": task(), "now": NOW, "rows": [[0, step(0)], [1, step(1)]], "count": 2})
    assert wait_for(lambda: len(sentences(window)) == 2)
    assert run_js(window, "document.querySelector('.act-halted').hidden")
    # A runtime that cannot show it says so, and Read again asks again.
    window.controller.close_work()
    window.controller.open_work("activity")
    n = next(n for n, m, _ in reversed(feed.client.requests) if m == "activity")
    feed.client.receive({"id": n, "error": {"code": "busy", "message": "Reading"}})
    assert wait_for(
        lambda: text(window, ".act-empty .title") == "Gear Fifth could not read the activity."
    )
    count = len(feed.client.sent("activity"))
    click(window, ".act-empty .btn")
    assert wait_for(lambda: feed.client.sent("activity")[count:] == [{"open": True}])


def test_the_runtime_stopping_and_a_new_task_or_session_begin_from_nothing(windows):
    window, feed = windows()
    opened(window, feed, many(40), {"you": "Needs you within about 5s"})
    click(window, ".act-rows .act-item:nth-child(38) .act-row")
    assert holds(window, "!!document.querySelector('.act-item.open')")
    # The next task begins: its own steps, followed again, with nothing left open.
    feed.push(
        reset=True,
        task={**task(), "number": 1, "seq": 90},
        now=NOW,
        rows=[[0, {**step(1), "key": "task:90:call:c1"}]],
        count=1,
    )
    assert wait_for(lambda: sentences(window) == ["Read src/file_1.py"])
    assert run_js(
        window,
        "!document.querySelector('.act-detail') && document.querySelector('.act-pill').hidden",
    )
    assert text(window, ".act-line") == ""
    # A row of the task before, late, belongs to an earlier view and changes nothing.
    feed.client.receive(
        {"activity": {"session": feed.session, "view": feed.view - 1, "count": 0, "rows": []}}
    )
    feed.client.receive({"activity": {"session": "other", "view": feed.view, "count": 0}})
    # The runtime stops in the middle of a step, while a note is being written.
    running = {**step(2, running=True, right="running"), "key": "task:90:call:c2"}
    feed.push(rows=[[1, {k: v for k, v in running.items() if k != "ended"}]], count=2)
    assert holds(window, "!!document.querySelector('.act-rows .act-dots')")
    run_js(window, "document.querySelector('.act-rows .act-row').focus(); 1")
    press(window, Key.Key_M)
    assert holds(window, "!!document.activeElement.closest('.act-note')")
    QTest.keyClicks(proxy(window), "Look here")
    feed.client.stop(printed=b"")
    assert wait_for(lambda: text(window, ".act-word") == "Not connected")
    assert sentences(window) == ["Read src/file_1.py", "Read src/file_2.py"]
    assert rows(window)[-1][2] == "outcome unknown"
    assert text(window, ".act-line") == ""
    assert run_js(window, "document.querySelector('.act-note input').value") == "Look here"
    assert buttons(window) == [] and run_js(
        window, "document.querySelector('.act-item.live').hidden"
    )
    window._intent('{"type": "new_session"}')
    assert holds(window, "!document.getElementById('work')")


def test_a_branch_opened_while_the_tab_shows_brings_its_own_record(windows):
    window, feed = windows()
    opened(window, feed, many(30))
    typed(window, "Draft of this session")
    click(window, ".act-pages [data-page=rules]")
    assert holds(
        window, "document.querySelector('.act-pages [aria-pressed=true]').dataset.page === 'rules'"
    )
    client, before = feed.client, feed.session
    window.controller._timeline_opened(
        {
            "protocol_version": 1,
            "session_id": "branch-b",
            "workspace": str(window.controller.workspace),
            "mode": "build",
        }
    )
    # Nothing of the session before is left while the branch opens, also when late.
    assert holds(window, "!!document.querySelector('.act-empty .skeleton')")
    assert holds(
        window, "document.querySelector('.act-pages [aria-pressed=true]').dataset.page === 'steps'"
    )
    late = {"session": before, "view": feed.view, "rows": [[30, step(30)]], "count": 31}
    client.receive({"activity": late})

    def answer(method, result):
        n = next(n for n, name, _ in reversed(client.requests) if name == method)
        client.receive({"id": n, "result": result})

    requests, commands = len(client.sent("activity")), len(client.sent("command"))
    answer("history", {"items": [], "through_seq": 0})
    assert wait_for(lambda: client.sent("command")[commands:] == [{"text": "/mode"}])
    answer("command", {"text": "/mode build"})
    assert wait_for(lambda: client.sent("activity")[requests:] == [{"open": True}])
    feed.answer({"task": task(), "now": NOW, "rows": [[0, step(7)]], "count": 1})
    assert wait_for(lambda: sentences(window) == ["Read src/file_7.py"])
    assert window.view.work.open and text(window, ".act-word") == "Working"


def test_declined_live_edit_keeps_the_decision_inside_the_refused_action(windows):
    window, feed = windows()
    receipt = {
        "key": "task:2:approval:a",
        "at": 1000,
        "kind": "you",
        "text": "Approval · a.py",
        "right": "declined",
        "mark": "refused",
        "calls": ["c1"],
        "phases": [["Requested", 1000], ["Declined", 3000]],
        "in_steps": True,
    }
    edit = step(
        1,
        at=3000,
        kind="edit",
        tool="edit",
        text="Did not run edit · a.py",
        mark="refused",
        right="refused",
        phases=[["Rejected", 3000]],
        in_steps=True,
    )
    opened(window, feed, [receipt])
    feed.push(rows=[[1, edit]], count=2)
    assert wait_for(lambda: sentences(window) == [edit["text"]])
    click(window, ".act-item .act-row")
    assert wait_for(lambda: "Declined" in text(window, ".act-detail"))


def test_a_decline_a_refusal_and_a_models_no_each_have_one_row(windows):
    window, feed = windows()
    model = {"kind": "think", "phases": [["Request sent", 100], ["Response received", 900]]}
    model["ended"] = 900
    asked = {"kind": "you", "phases": [["Requested", 1000], ["Declined", 3000]], "ended": 3000}
    steps = [
        {
            **model,
            "key": "task:2:model:request:1",
            "at": 900,
            "text": "Model requested 2 edits",
            "detail": ["20 input tokens"],
        },
        {
            **asked,
            "key": "task:2:approval:a",
            "at": 1000,
            "text": "Approval · a.py",
            "right": "declined",
            "mark": "refused",
            "calls": ["c1"],
            "tool": "edit",
        },
        step(
            1,
            at=3001,
            kind="edit",
            tool="edit",
            text="Did not run edit · a.py",
            target="a.py",
            mark="refused",
            right="declined",
        ),
        step(
            2,
            at=3100,
            kind="edit",
            tool="edit",
            text="Did not run edit · b.py",
            target="b.py",
            mark="refused",
            right="refused",
        ),
        {
            "key": "task:2:hook:h1",
            "at": 3200,
            "kind": "run",
            "text": "Ran hook lint",
            "right": "done",
            "calls": ["c3"],
            "phases": [["Started", 3200], ["Finished", 3300]],
        },
        step(3, at=3400, text="Read c.py", target="c.py"),
        {**model, "key": "task:2:model:request:2", "at": 5000, "text": "Editor request"},
        {
            **model,
            "key": "task:2:model:request:3",
            "at": 6000,
            "text": "Model declined the request",
        },
    ]
    window.controller.open_work("activity")
    feed.answer(
        {
            "task": task(),
            "now": NOW,
            "rows": [[i, row] for i, row in enumerate(steps)],
            "count": len(steps),
        }
    )
    assert wait_for(
        lambda: (
            [row[1:] for row in rows(window)]
            == [
                ("Approval · a.py", "declined 2.0 s"),
                ("Did not run edit · b.py", "refused"),
                ("Read c.py", ""),
                ("Model declined the request", "0.8 s"),
            ]
        )
    ), rows(window)
    # What each row folds shows when it opens.
    click(window, ".act-rows .act-item:first-child .act-row")
    assert holds(window, "!!document.querySelector('.act-detail')")
    phases = "return [...document.querySelectorAll('.act-phases span:nth-child(even)')].map(s => s.textContent)"
    assert get(window, phases) == [
        *("Model request sent", "Model response received", "Approval requested", "Declined"),
        *("Started", "Finished"),
    ]
    assert text(window, ".act-lines") == "Model request · 20 input tokens"
    click(window, ".act-rows .act-item:nth-child(3) .act-row")
    assert wait_for(
        lambda: (
            get(window, phases)
            == [
                *("Model request sent", "Model response received"),
                *("Ran hook lint · started", "Ran hook lint · finished", "Started", "Finished"),
            ]
        )
    )


def test_closing_the_panel_stops_everything_and_reopening_it_keeps_the_place(windows):
    window, feed = windows(size=(1440, 700))
    opened(window, feed, many(100))
    run_js(
        window,
        "const b = document.querySelector('.act-list'); b.dispatchEvent(new WheelEvent('wheel',"
        " {deltaY: -300})); b.scrollTop = 700; 1",
    )
    assert holds(window, "!document.querySelector('.act-pill').hidden")
    top = run_js(window, "document.querySelector('.act-list').scrollTop")
    window.controller.close_work()
    assert holds(window, "!document.getElementById('work')")
    assert feed.client.sent("activity")[-1] == {"open": False}
    # No timer is left: the page asks for nothing and changes nothing by itself.
    sent = len(window.sent)
    feed.push(rows=[[100, step(100)]], count=101)
    QTest.qWait(1200)
    assert len(window.sent) == sent
    window.controller.open_work("activity")
    feed.answer(
        {
            "task": task(),
            "now": NOW,
            "rows": [[n, step(n)] for n in range(0, 104)],
            "count": 104,
        }
    )
    assert wait_for(lambda: text(window, ".act-pill") == "4 new steps")
    assert run_js(window, "document.querySelector('.act-list').scrollTop") == pytest.approx(
        top, abs=1
    )


@pytest.mark.parametrize(
    ("size", "zoom", "theme"),
    [((1440, 900), 1.0, "light"), ((900, 700), 1.0, "dark"), ((1536, 960), 2.4, "dark")],
)
def test_long_names_and_commands_stay_inside_and_text_stays_readable(windows, size, zoom, theme):
    window, feed = windows(size=size, zoom=zoom, theme=theme)
    folder = "src/" + "a_rather_long_package_name/" * 5
    path = folder + "the_module_that_matters.py"
    command = "python3 -m pytest -q " + " ".join(f"tests/test_{n}.py::test_one" for n in range(30))
    steps = [
        step(0, text="Read " + path, target=path),
        step(
            1,
            kind="run",
            tool="shell",
            text="Ran python3",
            command=command,
            mark="failed",
            right="exit 1",
        ),
        step(2, kind="edit", tool="edit", text="Edited " + path, target=path, right="+1234 −567"),
        step(
            3,
            text="Did not run edit · " + path,
            target=path,
            kind="edit",
            mark="refused",
            right="approval rejected by the policy",
        ),
        step(4, at=4_000_000, text="Read " + "x" * 300 + ".py", target="x" * 300 + ".py"),
        step(
            5, kind="read", mark="failed", right="path not found", target=path, text="Read " + path
        ),
    ]
    plan = {"done": 1, "total": 30, "current": "Write " + "a very long plan item " * 12}
    now = {"plan": plan, "eye": ["The test run " * 20], "level": "keep_an_eye"}
    opened(window, feed, steps, now)
    overflow = (
        "const work = document.getElementById('work'), frame = work.getBoundingClientRect();"
        "return [...work.querySelectorAll('*')].filter(n => n.getClientRects().length && !n.closest('svg')"
        " && !n.closest('.resize, .act-dir, .act-name, .act-code, .act-text, .act-line, .act-plan-words')"
        " && (n.getBoundingClientRect().right > frame.right + 1 || n.getBoundingClientRect().left < frame.left - 1))"
        ".map(n => n.className)"
    )
    small = (
        "return [...document.querySelectorAll('#work *')].filter(n => n.getClientRects().length &&"
        " [...n.childNodes].some(c => c.nodeType === 3 && c.textContent.trim()) &&"
        " parseFloat(getComputedStyle(n).fontSize) < 13).map(n => n.className)"
    )
    names = (
        "return [...document.querySelectorAll('.act-rows .act-name')].slice(0, 2)"
        ".map(n => n.textContent === 'the_module_that_matters.py' && n.scrollWidth <= n.clientWidth + 1)"
    )
    assert get(window, overflow) == [] and get(window, small) == []
    assert get(window, names) == [True, True]
    heights = "return [...new Set([...document.querySelectorAll('.act-rows .act-row')].map(r => r.offsetHeight))]"
    assert get(window, heights) == [28]
    # Opened, the sentence is whole.
    click(window, ".act-rows .act-item:nth-child(2) .act-row")
    assert holds(window, "!!document.querySelector('.act-item.open .act-detail')")
    whole = (
        "(() => { const n = document.querySelector('.act-item.open .act-what');"
        " return n.textContent.endsWith('test_29.py::test_one') && n.scrollWidth <= n.clientWidth + 1; })()"
    )
    assert run_js(window, whole)
    assert get(window, overflow) == [] and get(window, small) == []


def test_reduced_motion_stops_every_pulse_and_the_level_alone_is_spoken(windows):
    window, feed = windows()
    running = step(1, running=True, right="running", text="Reading src/file_1.py")
    opened(
        window, feed, [step(0), {k: v for k, v in running.items() if k not in ("ended", "result")}]
    )
    pulses = (
        "return [...document.querySelectorAll('.act-dot, .act-rows .act-dots i')]"
        ".map(n => getComputedStyle(n).animationName)"
    )
    assert get(window, pulses) == ["glow", "act-pulse", "act-pulse", "act-pulse"]
    window.change_setting("motion", "off")
    assert holds(window, "document.documentElement.dataset.motion === 'off'")
    assert get(window, pulses) == ["none"] * 4
    assert get(
        window,
        """
        const indicator = getComputedStyle(document.querySelector(".act-pages"), "::before");
        const content = getComputedStyle(document.querySelector("#work .work-scroll"));
        return [indicator.transitionDuration, content.animationName];
    """,
    ) == ["0s", "none"]
    spoken = (
        "return [...document.querySelectorAll('#work[data-view=activity] [aria-live], "
        "#work[data-view=activity] [role=status]')].map(n => n.className)"
    )
    assert get(window, spoken) == ["act-word", "act-matched"]
    expanded = "return [...document.querySelectorAll('.act-rows .act-row')].map(r => r.getAttribute('aria-expanded'))"
    assert get(window, expanded) == ["false", "false"]
    # The word is written only when it changes, so nothing is spoken with each packet.
    run_js(
        window,
        "window.written = 0; new MutationObserver(all => written += all.length)"
        ".observe(document.querySelector('.act-word'), {childList: true, characterData: true, subtree: true}); 1",
    )
    for n in range(2, 12):
        feed.push(rows=[[n, step(n)]], count=n + 1, now={**NOW, "you": f"Needs you in {n}s"})
    assert wait_for(lambda: len(rows(window)) == 12)
    assert run_js(window, "window.written") == 0


def test_a_press_outside_the_panel_is_never_the_lists(windows):
    window, feed = windows(size=(900, 700))
    opened(window, feed, many(20))
    assert run_js(window, "document.getElementById('app').classList.contains('overlay-work')")
    run_js(window, "document.querySelector('.act-row[tabindex=\"0\"]').focus(); 1")
    # Over the conversation, the last Escape closes the panel and the task goes on.
    press(window, Key.Key_Escape)
    assert wait_for(lambda: not window.view.work.open)
    assert feed.client.sent("cancel") == []
    window.controller.open_work("activity")
    assert holds(window, "!!document.getElementById('work')")
    QTest.mouseClick(proxy(window), Qt.MouseButton.LeftButton, pos=QPoint(200, 300))
    assert wait_for(lambda: not window.view.work.open)


# ------------------------------------------------------- the focus, notes and wrong packets

HELD = {"state": "held", "by": "you", "words": "", "next": "", "since_ms": 1, "seq": 44}
IN_LIST = "document.activeElement.matches('.act-rows .act-row')"
PLACE = "document.querySelector('.act-list').scrollTop"
AT_END = (
    "(b => b.scrollTop + b.clientHeight >= b.scrollHeight - 1)(document.querySelector('.act-list'))"
)


def note(window):
    return run_js(window, "document.querySelector('.act-note input')?.value ?? null")


def write(window, row, words):
    selector = f".act-rows .act-item:nth-child({row}) .act-row"
    run_js(window, f"document.querySelector('{selector}').focus(); 1")
    press(window, Key.Key_M)
    assert holds(window, "!!document.activeElement.closest('.act-note')")
    QTest.keyClicks(proxy(window), words)
    assert wait_for(lambda: note(window) == words)


def actions(feed):
    return [sent["action"] for sent in feed.client.sent("control")]


def test_the_focus_an_update_takes_goes_where_escape_stops_nothing(windows):
    window, feed = windows()
    asking(window)
    window.controller.open_work("activity")
    feed.answer(
        {
            "task": task(),
            "now": {**NOW, "can_control": False, "hold": HELD},
            "rows": [[0, step(0)]],
            "count": 1,
        }
    )
    assert wait_for(lambda: buttons(window) == ["Run one step", "Resume"])
    run_js(window, "document.querySelector('[data-control=step]').focus(); 1")
    press(window, Key.Key_Return)
    assert wait_for(lambda: actions(feed) == ["step"])
    feed.push(now={**NOW, "can_control": False, "hold": {**HELD, "state": "stepping"}})
    assert wait_for(lambda: buttons(window) == [])
    assert holds(window, IN_LIST)
    press(window, Key.Key_Escape)
    assert wait_for(lambda: active(window) == "Message")
    assert feed.client.sent("cancel") == []
    # With nothing listed, the message box has it.
    run_js(window, "document.querySelector('.act-filter').focus(); 1")
    feed.push(reset=True, task=None, now=None, rows=[], count=0)
    assert wait_for(lambda: active(window) == "Message")
    run_js(window, "document.querySelector('.act-find input').focus(); 1")
    feed.push(task=None, now=None, rows=[], count=0)
    assert wait_for(lambda: holds(window, "document.activeElement.matches('.act-find input')"))


def test_a_note_stays_by_its_row_until_enter_or_escape(windows):
    window, feed = windows()
    failed = step(3, mark="failed", right="exit 1", kind="run", tool="shell", command="make")
    opened(window, feed, [*many(3), failed, *many(36, 4)])
    row = ".act-rows .act-item:nth-child(2) .act-row"
    others = (".act-rows .act-item:nth-child(5) .act-row", ".act-pill", ".act-failure", row)
    for other in others:
        write(window, 2, "Keep the old names")
        click(window, other)
        assert holds(window, "!document.querySelector('.act-note input')"), other
        run_js(window, f"document.querySelector('{row}').click(); 1")
        assert wait_for(lambda: note(window) == "Keep the old names"), other
        run_js(window, "document.querySelector('.act-note input').focus(); 1")
        press(window, Key.Key_Escape)
        assert holds(window, "!document.querySelector('.act-note input')")
        run_js(window, f"document.querySelector('{row}').click(); 1")
        assert holds(window, "!document.querySelector('.act-item.open')")
        run_js(window, f"document.querySelector('{row}').click(); 1")
        assert holds(window, "!!document.querySelector('.act-item.open .act-detail')")
        assert not note(window)
    assert actions(feed) == []


def test_a_note_stays_in_view_when_its_row_or_its_task_goes(windows):
    window, feed = windows()
    running = step(3, kind="run", tool="shell", command="make build", text="Command make")
    running.update(running=True, phases=[["Started", 300]])
    del running["ended"], running["result"]
    opened(window, feed, [*many(3), running])
    click(window, ".act-find input")
    QTest.keyClicks(proxy(window), "running")
    assert wait_for(lambda: len(rows(window)) == 1)
    write(window, 1, "Use the other target")
    press(window, Key.Key_Left)
    # The step ends: its row no longer matches, and stays while something is written there.
    ended = step(3, kind="run", tool="shell", command="make build", text="Ran make build")
    feed.push(rows=[[3, {**ended, "right": "exit 0"}]], count=4)
    assert wait_for(lambda: [each[2] for each in rows(window)] == ["exit 0"])
    caret = "[document.activeElement.value, document.activeElement.selectionStart].join()"
    assert run_js(window, caret) == "Use the other target,19"
    # The next task begins: the note stays, with the focus and the caret, and says why.
    feed.push(
        reset=True,
        task={**task(), "number": 1, "seq": 90},
        now=NOW,
        rows=[[0, {**step(1), "key": "task:90:call:c1"}]],
        count=1,
    )
    assert wait_for(lambda: sentences(window) == ["Read src/file_1.py"])
    assert run_js(window, caret) == "Use the other target,19"
    assert "Its task has ended." in text(window, ".act-note-keys")
    press(window, Key.Key_Return)
    assert wait_for(lambda: text(window, ".act-line") == "Its task has ended. Esc drops the note.")
    assert note(window) == "Use the other target" and actions(feed) == []
    press(window, Key.Key_Escape)
    assert holds(window, "!document.querySelector('.act-note input')")
    assert holds(window, IN_LIST) and feed.client.sent("cancel") == []


def test_the_focus_stays_on_the_control_that_does_the_same(windows):
    window, feed = windows()
    opened(window, feed, many(5), {"holding": True})
    assert wait_for(lambda: buttons(window) == ["Cancel"])
    run_js(window, "document.querySelector('.act-controls button').focus(); 1")
    feed.push(now={**NOW, "can_control": False, "level": "held", "hold": HELD})
    assert wait_for(lambda: buttons(window) == ["Run one step", "Resume"])
    assert run_js(window, "document.activeElement.textContent") == "Resume"
    press(window, Key.Key_Return)
    assert wait_for(lambda: actions(feed) == ["resume"])


def test_a_key_that_is_held_down_acts_once(windows):
    window, feed = windows()
    opened(window, feed, many(5))

    def key(name, repeat):
        event = json.dumps({"key": name, "repeat": repeat, "bubbles": True, "cancelable": True})
        return run_js(
            window, f"document.activeElement.dispatchEvent(new KeyboardEvent('keydown', {event}))"
        )

    run_js(window, "document.querySelector('.act-rows .act-row').focus(); 1")
    key("h", False)
    assert wait_for(lambda: actions(feed) == ["hold"])
    feed.push(now={**NOW, "holding": True})
    assert wait_for(lambda: buttons(window) == ["Cancel"])
    key("h", True)
    feed.push(now={**NOW, "can_control": False, "hold": HELD})
    assert wait_for(lambda: buttons(window) == ["Run one step", "Resume"])
    key("h", True)
    key(".", True)
    key(".", False)
    assert wait_for(lambda: actions(feed)[-1:] == ["step"])
    run_js(window, "document.querySelector('[data-control=resume]').focus(); 1")
    assert key("Enter", True) is False
    run_js(window, "document.querySelector('.act-rows .act-row').focus(); 1")
    key("h", False)
    assert wait_for(lambda: actions(feed)[-1:] == ["resume"])
    assert actions(feed) == ["hold", "step", "resume"]


def test_rows_under_the_pointer_stay_while_steps_arrive(windows):
    window, feed = windows(size=(1440, 600))
    opened(window, feed, many(60))
    row = ".act-rows .act-item:nth-child(50) .act-row"
    point = centre(window, row)
    for count in (63, 66):
        assert holds(window, AT_END)
        QTest.mouseMove(proxy(window), point - QPoint(0, 2))
        QTest.mouseMove(proxy(window), point)
        assert holds(window, "document.querySelector('.act-rows').matches(':hover')")
        place = run_js(window, PLACE)
        feed.push(rows=[[n, step(n)] for n in range(count - 3, count)], count=count)
        assert wait_for(lambda: len(rows(window)) == count)
        assert run_js(window, PLACE) == place
        if count == 63:
            # It leaves: the newest step is in view again.
            QTest.mouseMove(proxy(window), QPoint(600, 300))
    key = run_js(
        window,
        f"document.elementFromPoint({point.x()}, {point.y()}).closest('.act-item').dataset.key",
    )
    QTest.mouseMove(proxy(window), point - QPoint(0, 1))
    feed.push(rows=[[66, step(66)]], count=67)
    QTest.mouseClick(proxy(window), Qt.MouseButton.LeftButton, pos=point)
    assert wait_for(
        lambda: run_js(window, "document.querySelector('.act-item.open')?.dataset.key") == key
    )


def test_a_pointer_that_only_rests_on_the_rows_does_not_stop_the_list_from_following(windows):
    window, feed = windows(size=(1440, 600))
    opened(window, feed, many(60))
    assert holds(window, AT_END)
    point = centre(window, ".act-rows .act-item:nth-child(50) .act-row")
    QTest.mouseMove(proxy(window), point - QPoint(0, 2))
    QTest.mouseMove(proxy(window), point)
    assert holds(window, "document.querySelector('.act-rows').matches(':hover')")
    feed.push(rows=[[n, step(n)] for n in range(60, 66)], count=66)
    assert wait_for(lambda: len(rows(window)) == 66)
    assert wait_for(lambda: run_js(window, AT_END), 15)
    feed.push(rows=[[n, step(n)] for n in range(66, 70)], count=70)
    assert wait_for(lambda: len(rows(window)) == 70)
    assert holds(window, AT_END)


def test_the_live_row_keeps_its_columns_after_an_hour(windows):
    window, feed = windows()
    now = int(time.time() * 1000)
    steps = [step(0), step(1, at=75 * 60_000 - 5000)]
    opened(window, feed, steps, {"since_ms": now - 3000}, started_ms=now - 75 * 60_000)
    assert holds(window, "!document.querySelector('.act-item.live').hidden")
    for part, edges in ((".act-at", "right"), (".act-icon", "left"), (".act-what", "left")):
        row, live = get(
            window,
            f"return [...document.querySelectorAll('.act-item {part}')].slice(-2)"
            f".map(n => n.getBoundingClientRect().{edges});",
        )
        assert live == pytest.approx(row, abs=0.5), part


def test_a_start_that_failed_and_an_output_after_a_stop_do_not_load_for_good(windows, tmp_path):
    window, clients = web_window(settings_path=tmp_path / "failed.json", size=(1440, 900))
    window.start()
    assert wait_for(lambda: clients)
    clients[0].stop(printed=b"stopped")
    assert wait_for(lambda: window.view.status.activity == "Not connected")
    window.controller.open_work("activity")
    assert wait_for(lambda: text(window, ".act-empty .title") == "Not connected")
    assert not run_js(window, "!!document.querySelector('.act-empty .skeleton')")
    dispose(window)
    window, feed = windows()
    opened(window, feed, many(3))
    feed.client.stop(printed=b"")
    assert wait_for(lambda: text(window, ".act-word") == "Not connected")
    click(window, ".act-rows .act-item:nth-child(2) .act-row")
    assert holds(window, "!!document.querySelector('[data-act=output]')")
    click(window, "[data-act=output]")
    assert wait_for(lambda: text(window, ".act-output") == "The output could not be read.")


def test_a_call_id_used_twice_leads_to_the_paired_step_or_nowhere(windows):
    window, feed = windows()
    for seq, line in ((12, "Edit src/first.py"), (40, "Edit src/second.py")):
        window.controller._add(
            ToolStep(call_id="call_0", tool="edit", line=line, summary=line, state="done", seq=seq)
        )
    approval = {
        "key": "task:2:approval:a",
        "at": 100,
        "kind": "you",
        "text": "Approval · first.py",
        "right": "declined",
        "calls": ["call_0"],
        "seq": 9,
        "phases": [["Requested", 100], ["Declined", 150]],
    }
    first, second = (
        step(n, kind="edit", tool="edit", calls=["call_0"], result=result, seq=result)
        for n, result in ((1, 12), (2, 40))
    )
    third = step(3, kind="edit", tool="edit", calls=["call_0"], running=True, right="running")
    del third["ended"], third["result"]
    opened(window, feed, [approval, first, second, third])
    click(window, ".act-rows .act-item:nth-child(1) .act-row")
    assert holds(window, "!!document.querySelector('[data-act=show]')")
    click(window, "[data-act=show]")
    assert wait_for(
        lambda: "first.py" in (run_js(window, "document.activeElement.textContent") or "")
    )
    click(window, ".act-rows .act-item:nth-child(4) .act-row")
    assert holds(window, "!!document.querySelector('.act-item:nth-child(4).open .act-detail')")
    assert not run_js(window, "!!document.querySelector('[data-act=show]')")


def test_what_is_wrong_in_a_packet_is_skipped(windows):
    window, feed = windows()
    opened(window, feed, many(3))
    wrong = [{"rows": pairs, "count": 4} for pairs in (None, [None], {"a": 1}, [5], [[3]])]
    for pair in ([3, None], [3, {}], ["x", step(3)], [-1, step(3)], [4, step(3)], [1.5, step(3)]):
        wrong.append({"rows": [pair], "count": 4})
    for field in ("key", "text", "at", "detail", "phases", "calls", "right", "target", "command"):
        for value in (None, "x", 5, [5]):
            if (field, value) in (("text", "x"), ("right", "x"), ("target", "x")):
                continue
            if (field, value) in (("command", "x"), ("key", "x"), ("at", 5)):
                continue
            wrong.append({"rows": [[3, {**step(3), field: value}]], "count": 4})
    wrong += [{"rows": [[10**9, step(3)]], "count": count} for count in (4, 10**9 + 1)]
    wrong += [{"count": count} for count in (-1, "x", None, 1.5)]
    wrong += [{"task": value} for value in ("x", {}, {"seq": 2}, 5)]
    wrong += [{"now": value} for value in ("x", {}, {**NOW, "hold": {}}, {**NOW, "plan": {}})]
    wrong += [{"now": {**NOW, "eye": value}} for value in ("abc", [None], [5])]
    wrong += [{"now": {**NOW, "level": "needs_you", "lines": value}} for value in (None, "x", [5])]
    ended = task(ended_ms=int(time.time() * 1000))
    wrong += [{"now": {**NOW, "headline": None, "still_open": [None]}, "task": ended}]
    for number, packet in enumerate(wrong):
        feed.push(**packet)
        good = [[n, step(n)] for n in range(3)]
        feed.push(task=task(), now={**NOW, "you": f"Checked {number}"}, rows=good, count=3)
        assert wait_for(lambda: text(window, ".act-line") == f"Checked {number}", 5), packet
        assert sentences(window) == [each["text"] for each in many(3)], packet
        assert window.page.console == [], packet


def test_a_reply_that_arrives_on_another_tab_starts_no_timer(windows):
    window, feed = windows()
    opened(window, feed, many(3))
    click(window, "[data-control=hold]")
    assert wait_for(lambda: actions(feed) == ["hold"])
    window.controller.show_work("plan")
    assert holds(window, "!document.querySelector('.act-bar')")
    run_js(
        window,
        "(set => { window.waits = []; window.setTimeout = (run, ms, ...rest) =>"
        " { waits.push(ms); return set(run, ms, ...rest); }; })(window.setTimeout); 1",
    )
    feed.said(False, "Nothing is held")
    assert wait_for(lambda: any(sent.get("said") for sent in window.sent))
    assert get(window, "return waits.filter(ms => ms > 5000);") == []


@pytest.mark.parametrize("page", ["rules", "timelines"])
def test_arrow_back_from_changes_returns_to_the_activity_page(windows, page):
    window, feed = windows()
    opened(window, feed, [step(1)])
    click(window, f".act-pages [data-page={page}]")
    selected = (
        f"document.querySelector('.act-pages [aria-pressed=true]')?.dataset.page === '{page}'"
    )
    assert holds(window, selected)
    run_js(window, "document.getElementById('work-tab-activity').focus(); 1")
    press(window, Key.Key_Right)
    assert holds(window, "!!document.querySelector('#work[data-view=changes]')")
    press(window, Key.Key_Left)
    assert holds(window, selected)
    if page == "rules":
        feed.answer({"task": task(), "now": NOW, "rows": [[0, step(1)]], "count": 1, "earlier": []})
        assert holds(window, "!document.querySelector('.act-page').hidden")
    else:
        assert holds(window, "!!document.querySelector('#work .tl-nav')")


def test_activity_views_keep_their_parent_and_positions_when_switching(windows):
    window, feed = windows()
    opened(window, feed, [step(1)])
    assert get(
        window, "return [...document.querySelectorAll('.act-pages button')].map(b=>b.textContent)"
    ) == ["Steps", "Timelines", "Rules"]
    assert not run_js(window, "!!document.getElementById('work-tab-jobs')")

    def position(page):
        assert holds(window, "document.querySelector('.tab.on')?.id === 'work-tab-activity'")
        assert holds(
            window,
            f"document.querySelector('.act-pages [aria-pressed=true]')?.dataset.page === '{page}'",
        )
        return get(
            window,
            "return [...document.querySelectorAll('.act-pages button')].map(b => [b.offsetLeft, b.offsetTop, b.offsetWidth])",
        )

    places = position("steps")
    run_js(
        window,
        "window.navButtons = [...document.querySelectorAll('.work-head .tab, .act-pages button')]; 1",
    )
    run_js(window, "document.querySelector('[data-page=steps]').focus(); 1")
    press(window, Key.Key_3)
    assert position("rules") == places

    def request():
        return next(
            (
                n
                for n, method, params in reversed(feed.client.requests)
                if method == "control" and params.get("page") == "rules"
            ),
            None,
        )

    assert wait_for(request)
    result = {"ok": True, "page": "rules", "data": {"rules": [], "options": [], "rungs": []}}
    feed.client.receive({"id": request(), "result": result})
    assert holds(
        window, "document.querySelector('.act-page').innerText.includes('Stops and watches')"
    )
    press(window, Key.Key_2)
    assert position("timelines") == places
    assert holds(window, "navButtons.every(button => button.isConnected)")
    click(window, "[data-page=rules]")
    assert holds(window, "!!document.querySelector('.act-frame')")
    feed.answer({"task": task(), "now": NOW, "rows": [[0, step(1)]], "count": 1, "earlier": []})
    assert position("rules") == places
    click(window, "[data-page=steps]")
    assert position("steps") == places
    assert holds(window, "navButtons.every(button => button.isConnected)")
    assert holds(window, "document.querySelector('.act-page').hidden")
    click(window, ".act-filter")
    assert holds(window, "!!document.querySelector('.menu .entry')")
    run_js(
        window,
        "[...document.querySelectorAll('.menu .entry')].find(el => el.textContent.includes('Background commands')).click();1",
    )
    assert holds(window, "!!document.querySelector('#work[data-view=jobs]')")
    assert position("steps") == places
    click(window, "[data-page=steps]")
    assert holds(window, "!!document.querySelector('.act-frame')")


def test_both_panels_show_the_same_record_and_stop_requires_confirmation(windows):
    from types import SimpleNamespace

    from activity_fixtures import HISTORY, at, example_events

    from gearfifth.activity_feed import ActivityFeed, View
    from gearfifth.work_panel import activity_steps

    window, feed = windows()
    window.controller.open_work("activity")
    started = int(time.time() * 1000) - 43_000
    events = [
        dict(e, ts_ms=started + e["ts_ms"] - at(0))
        for e in example_events()
        if e["ts_ms"] <= at(43)
    ]
    source = ActivityFeed(SimpleNamespace(events=events, id=feed.session))
    source.history(HISTORY)
    assert source.replay(5)
    now = started + 43_000
    source.model.tick(now)
    packet = source.packet(View(1), {"can_control": True}, now, first=True)
    feed.answer(packet)
    terminal = activity_steps(source.model.snapshot_for_terminal(now).timeline)
    keys = [e.key for e in terminal]
    assert not any(e.text == "Updated plan" for e in terminal)
    assert not any(":approval:" in key for key in keys)
    assert holds(
        window, "document.querySelector('.act-plan-words')?.textContent.includes('2 of 3')"
    )
    assert holds(window, "document.querySelector('.act-line')?.textContent.includes('Step time')")
    assert not run_js(window, "!!document.querySelector('.act-rows [data-since]')")
    assert wait_for(
        lambda: (
            get(
                window,
                "return [...document.querySelectorAll('.act-rows .act-item')].map(item=>item.dataset.key)",
            )
            == keys
        )
    )
    click(window, '.act-item[data-key="task:2:call:e1"] .act-row')
    assert wait_for(lambda: "Waited 1s for your answer" in text(window, ".act-detail"))
    detail = text(window, ".act-detail")
    assert "Approval requested" in detail and "Approved" in detail
    click(window, ".act-item .act-row")
    assert holds(window, "!!document.querySelector('[data-act=stop-task]')")
    click(window, "[data-act=stop-task]")
    assert holds(window, "document.activeElement.dataset.act === 'keep'")
    press(window, Key.Key_Return)
    assert not feed.client.sent("control")
    click(window, "[data-act=stop-task]")
    assert holds(window, "!!document.querySelector('[data-act=stop-now]')")
    click(window, "[data-act=stop-now]")
    assert wait_for(
        lambda: (
            feed.client.sent("control")
            == [
                {
                    "action": "stop_task",
                    "confirmed": True,
                    "session": feed.session,
                    "task_seq": packet["task"]["seq"],
                }
            ]
        )
    )


def test_usage_shows_capacity_left_and_warns_only_when_space_is_low(windows):
    window, feed = windows()
    window.view.set_status(context_tokens=100, context_window=1000)
    assert holds(window, "!document.querySelector('button.context').hidden")
    click(window, "button.context")
    assert holds(window, "!document.getElementById('work')")
    assert holds(
        window, "document.querySelector('.context-card')?.textContent.includes('900 tokens')"
    )
    ring = "document.querySelector('.context-card circle:last-child').getAttribute('stroke')"
    assert run_js(window, ring) == "var(--accent)"
    window.view.set_status(context_tokens=950)
    assert holds(
        window, "document.querySelector('.context-card').textContent.includes('50 tokens')"
    )
    assert run_js(window, ring) == "var(--red)"


@pytest.mark.parametrize("exit_graph", ["steps", "escape"])
def test_timelines_and_live_steps_share_the_activity_tab(windows, exit_graph):
    window, feed = windows()
    opened(window, feed, [step(1)])
    click(window, ".act-pages [data-page=timelines]")
    assert holds(window, "!!document.querySelector('#work .tl-nav')")
    assert holds(window, "document.querySelector('.work-head .tab.on').dataset.view === 'activity'")
    assert holds(
        window,
        "document.querySelector('#work-content').getAttribute('aria-labelledby') === 'work-tab-activity'",
    )
    if exit_graph == "steps":
        click(window, ".act-pages [data-page=steps]")
    else:
        press(window, Key.Key_Escape)
    assert holds(window, "!!document.querySelector('#work .act-frame')")
    assert holds(
        window, "document.activeElement.matches('#work-tab-activity, .act-pages [data-page=steps]')"
    )


@pytest.mark.parametrize("use_mouse", [True, False])
def test_activity_checklist_returns_to_the_same_steps(windows, use_mouse):
    window, feed = windows()
    opened(window, feed, many(80))
    assert run_js(window, "document.querySelector('.act-plan').hidden")
    plan = [
        {"text": "Read file", "status": "done"},
        {"text": "Update tests", "status": "in_progress", "owner": "Kai"},
    ]
    window.controller._show_plan(plan)
    feed.push(now={**NOW, "plan": {"done": 1, "total": 2, "current": "Update tests"}})
    assert holds(window, "!document.querySelector('.act-plan').hidden")
    run_js(window, "document.querySelector('.act-list').scrollTop = 370; 1")
    QTest.qWait(100)
    if use_mouse:
        click(window, ".act-plan")
    else:
        run_js(window, "document.querySelector('.act-plan').focus(); 1")
        press(window, Key.Key_5)
        assert holds(window, "!!document.querySelector('.act-plan:focus')")
        press(window, Key.Key_Return)
    assert holds(window, "document.querySelectorAll('.plan-step').length === 2")
    assert text(window, ".plan-step.in_progress .pill") == "Kai"
    assert holds(window, "document.querySelector('.tab.on').id === 'work-tab-activity'")
    assert holds(window, "!document.getElementById('work-tab-plan')")
    if use_mouse:
        click(window, ".plan-collapse")
    else:
        press(window, Key.Key_5)
        assert holds(window, "!!document.querySelector('.plan-collapse')")
        press(window, Key.Key_Escape)
    assert holds(window, "!!document.querySelector('.act-frame')")
    assert holds(window, "document.activeElement.matches('.act-plan')")
    assert holds(window, "document.querySelector('.act-list').scrollTop === 370")


def open_steps_menu_item(window, label):
    click(window, ".act-filter")
    assert holds(window, "!!document.querySelector('.menu .entry')")
    run_js(
        window,
        "[...document.querySelectorAll('.menu .entry')]"
        f".find(el => el.textContent.includes({json.dumps(label)})).click();1",
    )


def test_enter_opens_a_chapter_and_selects_the_exact_recorded_step(windows):
    window, feed = windows()
    first = step(0)
    second = step(1, at=first["at"], text=first["text"])
    opened(window, feed, [first, second])
    open_steps_menu_item(window, "Chapters")

    def reads():
        return [
            n
            for n, method, fields in feed.client.requests
            if method == "control" and fields.get("page") == "chapters"
        ]

    assert wait_for(reads)
    chapter = {
        "title": "Looking around",
        "duration": 4000,
        "steps": [[0, second["text"], "", second["key"]]],
    }
    data = {"chapters": [chapter], "ahead": [], "open": [], "files": {}}
    result = {"ok": True, "page": "chapters", "data": data}
    feed.client.receive({"id": reads()[-1], "result": result})
    assert holds(window, "!!document.querySelector('.act-page summary')")
    run_js(window, "document.querySelector('.act-page summary').focus(); 1")
    press(window, Key.Key_Return)
    assert holds(window, "!!document.querySelector('.act-page details[open] .link-button')")
    run_js(window, "document.querySelector('.act-page .link-button').focus(); 1")
    press(window, Key.Key_Return)
    assert wait_for(
        lambda: (
            run_js(window, "document.querySelector('.act-item.open')?.dataset.key") == second["key"]
        )
    )


def test_folded_prompts_keep_a_working_toolbar_above_the_list(windows):
    window, feed = windows()
    opened(window, feed, many(3))
    click(window, ".act-task")
    assert holds(window, "document.querySelector('.act-frame').hidden")
    assert get(
        window,
        """const tools = document.querySelector('.act-tools').getBoundingClientRect();
        return tools.height > 0 && tools.bottom <= document.querySelector('.act-task').getBoundingClientRect().top""",
    )
    open_steps_menu_item(window, "Everything")
    assert wait_for(lambda: text(window, ".act-filter") == "Everything")
    assert run_js(window, "document.querySelector('.act-frame').hidden")
    click(window, ".act-find input")
    QTest.keyClicks(proxy(window), "file_1")
    assert holds(window, "!document.querySelector('.act-frame').hidden")
    assert wait_for(lambda: sentences(window) == ["Read src/file_1.py"])
    click(window, ".act-task")
    assert holds(window, "document.querySelector('.act-filter').offsetWidth > 0")


@pytest.mark.parametrize("focus_reader_button", [False, True])
def test_shorter_window_keeps_the_open_prompt_above_its_steps(windows, focus_reader_button):
    window, feed = windows(size=(1440, 900))
    opened(window, feed, [step(0)])
    feed.push(
        task=task(followups=[[1, "Check date filtering"]]),
        rows=[[1, step(1, text="You sent guidance")], [2, step(2)]],
        count=3,
    )
    assert wait_for(lambda: sentences(window) == ["Read src/file_2.py"])
    visible = """(() => {
      const row = document.querySelector('.act-open-prompt');
      const outer = row.parentElement.getBoundingClientRect(), box = row.getBoundingClientRect();
      return box.top >= outer.top - 1 && box.bottom <= outer.bottom + 1;
    })()"""
    assert holds(window, visible)
    if focus_reader_button:
        run_js(window, "document.querySelector('.act-full-prompt').focus(); 1")
    window.set_zoom(150)
    window.resize(960, 600)
    assert holds(window, "innerHeight <= 450")
    assert holds(window, visible, timeout=2)
    if focus_reader_button:
        assert holds(window, "document.activeElement.matches('.act-full-prompt')")
    assert text(window, ".act-open-prompt .act-prompt") == "Check date filtering"
    assert sentences(window) == ["Read src/file_2.py"]


def test_steps_group_prompts_inline_and_switch_between_archived_and_latest(windows):
    window, feed = windows()
    opened(window, feed, many(1))
    run_js(window, "document.querySelector('.act-filter').focus(); 1")
    press(window, Key.Key_4)
    assert holds(window, "document.querySelector('.act-page').hidden")
    assert text(window, ".act-prompt") == "Review"
    assert "Task history" not in text(window, ".work-body")
    assert "Guesses" not in text(window, ".work-body")
    click(window, ".act-task")
    assert holds(window, "document.querySelector('.act-frame').hidden")
    click(window, ".act-task")
    assert holds(window, "!document.querySelector('.act-frame').hidden")
    feed.push(
        reset=True,
        task=task(number=1, seq=12, title="Run tests"),
        now=NOW,
        earlier=[{"number": 0, "title": "Review", "duration_ms": 1000}],
        count=0,
        rows=[],
    )
    assert wait_for(
        lambda: text(window, ".act-task[aria-expanded=true] .act-prompt") == "Run tests"
    )
    assert text(window, ".act-task[aria-expanded=false] .act-prompt") == "Review"
    click(window, ".act-task[aria-expanded=false]")
    assert wait_for(lambda: feed.client.sent("activity")[-1] == {"open": True, "task": 0})
    assert holds(
        window,
        "!!document.querySelector('.act-empty .skeleton') && document.querySelector('.act-bar').hidden",
    )
    feed.answer({"task": task(ended_ms=1000), "now": NOW, "rows": [[0, step(3)]], "count": 1})
    assert wait_for(lambda: sentences(window) == ["Read src/file_3.py"])
    assert text(window, ".act-task[aria-expanded=true] .act-prompt") == "Review"
    click(window, ".act-task[aria-expanded=false]")
    assert wait_for(lambda: feed.client.sent("activity")[-1] == {"open": True})
    feed.answer(
        {
            "task": task(number=1, seq=12, title="Run tests"),
            "now": NOW,
            "rows": [[0, step(5)]],
            "count": 1,
        }
    )
    assert wait_for(lambda: sentences(window) == ["Read src/file_5.py"])
    open_steps_menu_item(window, "Export this task")
    assert wait_for(lambda: "export_task" in actions(feed))
    assert feed.client.sent("control")[-1]["task_seq"] == 12
    feed.said(True, "Task exported")
    assert wait_for(lambda: text(window, ".act-line") == "Task exported")


def test_archived_prompt_survives_changes_and_keeps_the_latest_title_current(windows):
    window, feed = windows()
    opened(window, feed, [step(1)])
    earlier = [{"number": 0, "title": "Review", "duration_ms": 1000}]
    latest = task(number=1, seq=12, title="Test")
    live = {"task": latest, "now": NOW, "earlier": earlier, "count": 0, "rows": []}
    feed.push(reset=True, **live)
    assert holds(window, "document.querySelectorAll('.act-task').length === 2")
    click(window, ".act-task[aria-expanded=false]")
    archive = {
        "task": task(ended_ms=1000),
        "now": None,
        "rows": [[0, step(3)]],
        "count": 1,
        "earlier": earlier,
        "latest": latest,
    }
    assert wait_for(lambda: feed.client.sent("activity")[-1] == {"open": True, "task": 0})
    feed.answer(archive)
    assert wait_for(lambda: sentences(window) == ["Read src/file_3.py"])
    assert text(window, ".act-duration") == "Live"
    click(window, "#work-tab-changes")
    assert holds(window, "!!document.querySelector('#work[data-view=changes]')")
    click(window, "#work-tab-activity")
    assert wait_for(lambda: feed.client.sent("activity")[-1] == {"open": True})
    feed.answer(live)
    assert wait_for(lambda: feed.client.sent("activity")[-1] == {"open": True, "task": 0})
    feed.answer(archive)
    assert wait_for(lambda: sentences(window) == ["Read src/file_3.py"])
    feed.push(
        earlier=earlier + [{"number": 1, "title": "Test", "duration_ms": 2000}],
        latest=task(number=2, seq=23, title="Review"),
    )
    assert holds(window, "document.querySelectorAll('.act-task').length === 3")
    assert get(
        window, "return [...document.querySelectorAll('.act-prompt')].map(n => n.textContent)"
    ) == ["Review", "Test", "Review"]
    assert sentences(window) == ["Read src/file_3.py"]


def test_full_prompt_reader_preserves_lines_and_returns_to_steps(windows):
    window, feed = windows()
    opened(window, feed, [step(1)])
    click(window, ".act-full-prompt")
    assert wait_for(lambda: "section" in actions(feed))
    fields = feed.client.sent("control")[-1]
    assert fields["page"] == "prompt" and fields["key"] == "task:2:event:2"
    n = next(n for n, method, _ in reversed(feed.client.requests) if method == "control")
    body = "Review the tracker\n" + "界" * 420 + "\nLast line <script>"
    feed.client.receive(
        {
            "id": n,
            "result": {"ok": True, "page": "prompt", "data": {"key": fields["key"], "text": body}},
        }
    )
    assert wait_for(lambda: text(window, ".act-prompt-text") == body)
    assert get(
        window,
        "const b=document.querySelector('.act-prompt-text'); return b.scrollWidth <= b.clientWidth + 1",
    )
    press(window, Key.Key_Escape)
    assert holds(window, "!document.querySelector('.act-frame').hidden")
    assert sentences(window) == ["Read src/file_1.py"]
    assert holds(window, "document.activeElement.matches('.act-full-prompt')")


def test_followups_are_numbered_siblings_and_open_their_own_steps(windows):
    window, feed = windows()
    earlier = [
        {
            "number": 0,
            "title": "Build",
            "duration_ms": 1000,
            "followups": [[1, "Test"], [3, "Review"], [5, "Finish"]],
        }
    ]
    latest = task(number=1, seq=20, title="Fix dates", followups=[[1, "Combine filters"]])

    def packet(task_info, start, size):
        rows = [
            [i, step(start + i, **({"text": "You sent guidance", "target": ""} if i % 2 else {}))]
            for i in range(size)
        ]
        return {
            "task": task_info,
            "earlier": earlier,
            "rows": rows,
            "count": size,
            "now": NOW if start == 10 else None,
        }

    window.controller.open_work("activity")
    feed.answer(packet(latest, 10, 3))
    assert wait_for(lambda: sentences(window) == ["Read src/file_12.py"])
    toolbar_first = """const tools = document.querySelector('.act-tools').getBoundingClientRect();
        const prompts = document.querySelector('.act-tasks').getBoundingClientRect();
        return tools.height > 0 && tools.bottom <= prompts.top + 1;"""
    assert get(window, toolbar_first)
    assert get(
        window,
        "return [...document.querySelectorAll('.act-task')].map(b=>[b.querySelector('.act-ordinal').textContent,b.querySelector('.act-prompt').textContent])",
    ) == [
        [str(i), title]
        for i, title in enumerate(
            ["Build", "Test", "Review", "Finish", "Fix dates", "Combine filters"], 1
        )
    ]
    click(window, '.act-task[data-number="4"]')
    assert wait_for(lambda: sentences(window) == ["Read src/file_10.py"])
    click(window, '.act-task[data-number="3"]')
    assert wait_for(lambda: feed.client.sent("activity")[-1] == {"open": True, "task": 0})
    feed.answer(packet(task(title="Build", ended_ms=1000, followups=earlier[0]["followups"]), 0, 7))
    assert wait_for(lambda: sentences(window) == ["Read src/file_6.py"])
    click(window, '.act-task[data-number="2"]')
    assert wait_for(lambda: sentences(window) == ["Read src/file_4.py"])
    assert text(window, ".act-task[aria-expanded=true] .act-prompt") == "Review"
    assert get(window, toolbar_first)
    click(window, ".act-full-prompt")
    assert wait_for(lambda: "section" in actions(feed))
    fields = feed.client.sent("control")[-1]
    assert fields["key"] == step(3)["key"]
    n = next(n for n, method, _ in reversed(feed.client.requests) if method == "control")
    body = "Review\nComplete archived follow-up"
    feed.client.receive(
        {
            "id": n,
            "result": {"ok": True, "page": "prompt", "data": {"key": fields["key"], "text": body}},
        }
    )
    assert wait_for(lambda: text(window, ".act-prompt-text") == body)
    click(window, ".act-prompt-head .link-button")
    assert holds(window, "!document.querySelector('.act-frame').hidden")
    assert text(window, ".act-task[aria-expanded=true] .act-prompt") == "Review"
    assert sentences(window) == ["Read src/file_4.py"]
    click(window, '.act-task[data-number="4"]')
    assert wait_for(lambda: feed.client.sent("activity")[-1] == {"open": True})
    feed.answer(packet(latest, 10, 3))
    assert wait_for(lambda: sentences(window) == ["Read src/file_10.py"])


def test_rules_confirm_removal_and_refresh_without_removing_other_rules(windows):
    window, feed = windows()
    opened(window, feed, many(1))
    click(window, ".act-pages [data-page=rules]")

    def requests(action):
        return [
            n
            for n, method, fields in feed.client.requests
            if method == "control" and fields.get("action") == action
        ]

    assert wait_for(lambda: requests("section"))
    before = requests("section")[-1]
    data = {
        "rules": [["r1", "before edits", False, "hold"], ["w1", "pytest passes", True, "tell"]],
        "options": ["Network access"],
        "option_groups": ["Fence · pause at this level or higher"],
        "held_rule": "r1",
        "rungs": [],
    }
    result = {"ok": True, "page": "rules", "data": data}
    feed.client.receive({"id": before, "result": result})
    assert wait_for(lambda: "1 on · 1 off" in text(window, ".act-page"))
    assert "Turn on" in text(window, ".act-page")
    assert "Watches · notify only" in text(window, ".act-page")
    click(window, '.act-page [data-action="Add a stop point"]')
    assert wait_for(lambda: "Network access" in text(window, ".act-page"))
    assert "Fence · pause" in text(window, ".act-page")
    click(window, '.act-page [data-action="Remove:r1"]')
    assert "Task paused here" in text(window, ".act-page")
    assert "will stay paused" in text(window, ".act-page")
    click(window, '.act-page [data-action="Keep:r1"]')
    assert not requests("remove_rule")
    click(window, '.act-page [data-action="Remove:r1"]')
    click(window, ".act-rule-delete")
    assert wait_for(lambda: requests("remove_rule"))
    assert feed.client.sent("control")[-1] == {
        "action": "remove_rule",
        "session": feed.session,
        "rule": "r1",
    }
    feed.client.receive(
        {"id": requests("remove_rule")[-1], "result": {"ok": True, "words": "Removed"}}
    )
    assert wait_for(lambda: requests("section")[-1] != before)
    data["rules"] = data["rules"][1:]
    feed.client.receive({"id": requests("section")[-1], "result": result})
    assert wait_for(lambda: "before edits" not in text(window, ".act-page"))
    assert "pytest passes" in text(window, ".act-page")
    click(window, '.act-page [data-action="Remove:w1"]')
    click(window, ".act-rule-delete")
    assert wait_for(lambda: requests("unwatch"))
    assert feed.client.sent("control")[-1]["rule"] == "w1"


def test_custom_rule_builder_keeps_draft_during_updates_and_handles_errors(windows):
    from gearfifth.custom_rules import menu

    window, feed = windows()
    opened(window, feed, many(1))
    click(window, ".act-pages [data-page=rules]")

    def requests(action):
        return [
            n
            for n, method, fields in feed.client.requests
            if method == "control" and fields.get("action") == action
        ]

    assert wait_for(lambda: requests("section"))
    data = {"rules": [], "options": [], "rungs": [], "builder": menu()}
    result = {"ok": True, "page": "rules", "data": data}
    feed.client.receive({"id": requests("section")[-1], "result": result})
    assert wait_for(lambda: "Create custom rule" in text(window, ".act-page"))
    click(window, ".act-rule-create")
    click(window, ".act-rule-form input[name=target]")
    QTest.keyClicks(proxy(window), "src/example.py")
    assert holds(
        window, "document.querySelector('.act-rule-form [name=target]').value === 'src/example.py'"
    )
    press(window, Key.Key_Escape)
    assert holds(window, "!document.querySelector('.act-rule-form')")
    assert not requests("custom_rule")
    click(window, ".act-rule-create")
    js(
        window,
        """const select = document.querySelector('.act-rule-form [name=condition]');
                  select.value = 'consecutive_fails';
                  select.dispatchEvent(new Event('change'));""",
    )
    click(window, ".act-rule-form input[name=target]")
    QTest.keyClicks(proxy(window), "pytest -q")
    data["rungs"] = [["files", 1, ""]]
    data["rules"] = [["r1", "File edits", False, "hold"]]
    feed.client.receive({"id": requests("section")[-1], "result": result})
    assert wait_for(lambda: "Turn on" in text(window, ".act-page"))
    assert holds(
        window,
        "document.activeElement.name === 'target' && document.activeElement.value === 'pytest -q'",
    )
    click(window, ".act-rule-form [type=submit]")
    assert wait_for(lambda: requests("custom_rule"))
    assert next(p for p in feed.client.sent("control") if p.get("action") == "custom_rule") == {
        "session": feed.session,
        "action": "custom_rule",
        "condition": "consecutive_fails",
        "target": "pytest -q",
        "amount": "2",
        "effect": "hold",
    }
    feed.client.receive(
        {"id": requests("custom_rule")[-1], "result": {"ok": False, "words": "Try again"}}
    )
    assert wait_for(lambda: "Try again" in text(window, ".act-rule-form"))
    click(window, ".act-rule-form [type=submit]")
    assert wait_for(lambda: len(requests("custom_rule")) == 2)
    feed.client.receive(
        {"id": requests("custom_rule")[-1], "result": {"ok": True, "words": "Saved"}}
    )
    assert holds(window, "!document.querySelector('.act-rule-form')")
    assert wait_for(lambda: "Saved" in text(window, ".act-page"))


def test_rule_draft_survives_leaving_rules_and_cancel_discards_it(windows):
    from gearfifth.custom_rules import menu

    window, feed = windows()
    opened(window, feed, many(1))
    latest = None

    def request():
        return next(
            (
                n
                for n, method, fields in reversed(feed.client.requests)
                if method == "control" and fields.get("page") == "rules"
            ),
            None,
        )

    for state in ("new", "restored", "cancelled"):
        click(window, ".act-pages [data-page=rules]")
        assert wait_for(lambda: request() and request() != latest)
        latest = request()
        result = {
            "ok": True,
            "page": "rules",
            "data": {"rules": [], "options": [], "rungs": [], "builder": menu()},
        }
        feed.client.receive({"id": latest, "result": result})
        assert wait_for(lambda: "Create custom rule" in text(window, ".act-page"))
        if state == "new":
            click(window, ".act-rule-create")
            click(window, ".act-rule-form input[name=target]")
            QTest.keyClicks(proxy(window), "src/lib.py")
        elif state == "restored":
            assert holds(
                window,
                "document.querySelector('.act-rule-form [name=target]')?.value === 'src/lib.py'",
            )
            click(window, ".act-rule-form [type=button]")
        else:
            assert holds(window, "!document.querySelector('.act-rule-form')")
        click(window, ".act-pages [data-page=steps]")
    assert not any(p.get("action") == "custom_rule" for p in feed.client.sent("control"))


def test_late_custom_rule_save_cannot_close_a_new_editor(windows):
    from gearfifth.custom_rules import menu

    window, feed = windows()
    opened(window, feed, many(1))
    previous = None

    def latest(action):
        return next(
            (
                n
                for n, method, fields in reversed(feed.client.requests)
                if method == "control" and fields.get("action") == action
            ),
            None,
        )

    for path in ("a.py", "b.py"):
        click(window, ".act-pages [data-page=rules]")
        assert wait_for(lambda: latest("section") and latest("section") != previous)
        previous = latest("section")
        result = {
            "ok": True,
            "page": "rules",
            "data": {"rules": [], "options": [], "rungs": [], "builder": menu()},
        }
        feed.client.receive({"id": previous, "result": result})
        assert wait_for(lambda: "Create custom rule" in text(window, ".act-page"))
        click(window, ".act-rule-create")
        click(window, ".act-rule-form input[name=target]")
        QTest.keyClicks(proxy(window), path)
        if path == "a.py":
            click(window, ".act-rule-form [type=submit]")
            assert wait_for(lambda: latest("custom_rule"))
            click(window, ".act-pages [data-page=steps]")
    feed.client.receive({"id": latest("custom_rule"), "result": {"ok": True, "words": "Saved"}})
    assert wait_for(lambda: latest("section") != previous)
    assert holds(window, "document.querySelector('.act-rule-form [name=target]')?.value === 'b.py'")


def test_rules_can_retry_a_failed_read_in_place(windows):
    window, feed = windows()
    opened(window, feed, many(1))
    click(window, ".act-pages [data-page=rules]")

    def reads():
        return [
            n
            for n, method, fields in feed.client.requests
            if method == "control" and fields.get("page") == "rules"
        ]

    assert wait_for(reads)
    before = reads()[-1]
    feed.client.receive({"id": before, "error": {"code": "busy", "message": "Cannot read rules"}})
    assert wait_for(lambda: "Cannot read rules" in text(window, ".act-page"))
    assert "Try again" in text(window, ".act-page")
    click(window, ".act-page .link-button")
    assert wait_for(lambda: reads()[-1] != before)
    result = {"ok": True, "page": "rules", "data": {"rules": [], "options": [], "rungs": []}}
    feed.client.receive({"id": reads()[-1], "result": result})
    assert wait_for(lambda: "Stops and watches" in text(window, ".act-page"))
    assert "Cannot read rules" not in text(window, ".act-page")


def test_rules_drop_a_stale_step_key_before_offering_general_options(windows):
    window, feed = windows()
    row = step(1)
    opened(window, feed, [row])
    click(window, ".act-item .act-row")
    assert holds(window, "!!document.querySelector('.act-item.open')")
    click(window, ".act-pages [data-page=rules]")
    assert wait_for(lambda: feed.client.sent("control"))
    assert feed.client.sent("control")[-1]["key"] == row["key"]
    request = feed.client.requests[-1][0]
    feed.client.receive(
        {
            "id": request,
            "result": {
                "ok": True,
                "page": "rules",
                "data": {
                    "step_missing": True,
                    "rules": [],
                    "options": ["Before the next command"],
                    "rungs": [],
                },
            },
        }
    )
    assert wait_for(lambda: "Add a stop point" in text(window, ".act-page"))
    assert "Add a stop point or watch" not in text(window, ".act-page")
    click(window, '.act-page [data-action="Add a stop point"]')
    click(window, '.act-page [data-action="Before the next command"]')
    assert wait_for(lambda: feed.client.sent("control")[-1]["action"] == "rule_option")
    assert feed.client.sent("control")[-1] == {
        "action": "rule_option",
        "option": 0,
        "session": feed.session,
    }


def test_return_to_steps_waits_for_current_controls_and_drops_stop_confirmation(windows):
    window, feed = windows()
    opened(window, feed, [step(1)])
    click(window, ".act-item .act-row")
    assert holds(window, "!!document.querySelector('[data-act=stop-task]')")
    click(window, "[data-act=stop-task]")
    assert holds(window, "!!document.querySelector('[data-act=stop-now]')")
    click(window, "[data-page=timelines]")
    assert holds(window, "!!document.querySelector('#work .tl-nav')")
    click(window, "[data-page=steps]")
    assert holds(window, "!!document.querySelector('.act-frame')")
    assert run_js(window, "document.querySelector('.act-controls button').disabled")
    assert not run_js(
        window, "!!document.querySelector('[data-act=stop-now], [data-act=stop-task]')"
    )
    feed.answer({"task": task(), "now": NOW, "rows": [[0, step(1)]], "count": 1})
    assert holds(window, "!!document.querySelector('[data-act=stop-task]')")
    assert not run_js(window, "!!document.querySelector('[data-act=stop-now]')")
    assert run_js(window, "document.querySelector('.act-controls button:enabled') !== null")
    assert not feed.client.sent("control")


def test_return_to_rules_never_uses_a_previous_tasks_step(windows):
    window, feed = windows()
    opened(window, feed, [step(1)])
    click(window, ".act-item .act-row")
    assert holds(window, "!!document.querySelector('.act-item.open')")
    click(window, "[data-page=timelines]")
    assert holds(window, "!!document.querySelector('#work .tl-nav')")
    click(window, "[data-page=rules]")
    assert holds(window, "document.querySelector('.act-page')?.innerText.includes('Reading')")
    assert not feed.client.sent("control")
    feed.answer({"task": task(seq=12), "now": NOW, "rows": [[0, step(4)]], "count": 1})
    assert wait_for(lambda: feed.client.sent("control"))
    assert feed.client.sent("control") == [
        {"action": "section", "page": "rules", "session": feed.session}
    ]


@pytest.mark.parametrize(
    "selector",
    [
        "#work-tab-activity",
        ".act-pages [data-page=steps]",
        "#work-tab-changes",
        ".change-index .file",
    ],
)
def test_escape_on_panel_navigation_or_changed_file_cannot_cancel_a_running_task(windows, selector):
    from gearfifth.app.view_model import ChangedFile

    window, feed = windows()
    feed.client.steps.clear()
    window._intent('{"type":"send","text":"Keep this task running"}')
    assert window.controller.task_running
    if "change" in selector:
        window.controller.open_work("changes")
        window.view.set_work(
            loading=False, changes=[ChangedFile(path="example.py")], selected="example.py"
        )
    else:
        opened(window, feed, [step(1)])
    assert holds(window, f"!!document.querySelector({json.dumps(selector)})")
    run_js(window, f"document.querySelector({json.dumps(selector)}).focus(); 1")
    press(window, Key.Key_Escape)
    assert wait_for(lambda: feed.client.sent("cancel") or active(window) == "Message")
    assert not feed.client.sent("cancel")
    assert window.controller.task_running and active(window) == "Message"


def test_out_of_order_note_replies_keep_the_refused_draft_on_its_own_step(windows):
    window, feed = windows()
    opened(window, feed, many(3))
    write(window, 1, "First draft")
    press(window, Key.Key_Return)
    assert wait_for(lambda: actions(feed) == ["note"])
    write(window, 2, "Second draft")
    press(window, Key.Key_Return)
    assert wait_for(lambda: actions(feed) == ["note", "note"])
    first, second = [n for n, method, _ in feed.client.requests if method == "control"]
    feed.client.receive({"id": second, "result": {"ok": True, "words": "Second accepted"}})
    assert wait_for(lambda: text(window, ".act-line") == "Second accepted")
    assert holds(window, "!document.querySelector('.act-note input')")
    feed.client.receive({"id": first, "error": {"code": "busy", "message": "First refused"}})
    assert wait_for(lambda: text(window, ".act-line") == "First refused")
    click(window, ".act-rows .act-item:first-child .act-row")
    assert wait_for(lambda: note(window) == "First draft")
    run_js(window, "document.querySelector('.act-note input').focus(); 1")
    press(window, Key.Key_Return)
    assert wait_for(lambda: len(actions(feed)) == 3)
    assert feed.client.sent("control")[0] == feed.client.sent("control")[-1]


def test_note_acknowledgement_preserves_edits_made_during_delivery(windows):
    window, feed = windows()
    opened(window, feed, many(2))
    write(window, 2, "Original")
    press(window, Key.Key_Return)
    assert wait_for(lambda: actions(feed) == ["note"])
    QTest.keyClicks(proxy(window), " updated")
    assert wait_for(lambda: note(window) == "Original updated")
    feed.said(True, "Accepted")
    assert wait_for(lambda: text(window, ".act-line") == "Accepted")
    assert note(window) == "Original updated"
    press(window, Key.Key_Return)
    assert wait_for(lambda: len(actions(feed)) == 2)
    assert feed.client.sent("control")[-1]["text"] == "Original updated"


def test_delayed_rule_reply_does_not_refresh_or_overwrite_chapters(windows):
    window, feed = windows()
    opened(window, feed, many(1))

    def latest(action):
        return next(
            (
                n
                for n, method, fields in reversed(feed.client.requests)
                if method == "control" and fields.get("action") == action
            ),
            None,
        )

    click(window, ".act-pages [data-page=rules]")
    assert wait_for(lambda: latest("section"))
    rules = latest("section")
    data = {"rules": [["r1", "Edits", True, "stop"]], "options": [], "rungs": []}
    feed.client.receive({"id": rules, "result": {"ok": True, "page": "rules", "data": data}})
    assert wait_for(lambda: "Turn off" in text(window, ".act-page"))
    click(window, ".act-page .link-button")
    assert wait_for(lambda: latest("toggle_rule"))
    click(window, ".act-pages [data-page=steps]")
    open_steps_menu_item(window, "Chapters")
    assert wait_for(lambda: latest("section") != rules)
    chapters = latest("section")
    data = {"chapters": [], "ahead": [], "open": [], "files": {}}
    feed.client.receive({"id": chapters, "result": {"ok": True, "page": "chapters", "data": data}})
    assert wait_for(lambda: "Nothing yet" in text(window, ".act-page"))
    feed.client.receive(
        {"id": latest("toggle_rule"), "result": {"ok": True, "words": "Stopped watching"}}
    )
    QTest.qWait(80)
    assert "Stopped watching" not in text(window, ".act-page")
    assert latest("section") == chapters


def test_scrolling_near_the_end_does_not_measure_the_whole_step_list(windows):
    window, feed = windows(size=(1440, 700))
    opened(window, feed, many(300))
    measured = get(
        window,
        """
        const box = document.querySelector('.act-list');
        const rows = [...box.querySelectorAll('.act-rows .act-row')];
        box.dispatchEvent(new WheelEvent('wheel', {deltaY: -300}));
        let count = 0;
        for (const row of rows) {
          row.getBoundingClientRect = function() {
            count++;
            return Element.prototype.getBoundingClientRect.call(this);
          };
        }
        box.scrollTop -= 500;
        box.dispatchEvent(new Event('scroll'));
        for (const row of rows) delete row.getBoundingClientRect;
        return count;
    """,
    )
    assert 0 < measured < 60


def test_failed_step_previews_only_its_own_saved_output(windows):
    window, feed = windows()
    failed = step(
        1,
        mark="failed",
        kind="run",
        tool="shell",
        target="pytest",
        text="Ran pytest",
        right="exit 1",
        detail=[
            "Directory · packages/backend",
            "Permission · Auto",
            "Passed · 47",
            "Failed · 3",
            "Skipped · 2",
        ],
    )
    opened(window, feed, [failed, step(2)])
    assert not run_js(window, "!!document.querySelector('.act-lines')")

    def reads():
        return [
            n
            for n, method, params in feed.client.requests
            if method == "inspect" and params.get("event_seq") == 11
        ]

    def reply(request):
        data = {
            "record": {"event_seq": 11, "capture_truncated": True},
            "text": "full recorded output\nAssertionError: <b>41</b>",
            "failure_excerpt": "AssertionError: <b>41</b>\ntest_total.py:38",
            "next_offset": None,
        }
        feed.client.receive({"id": request, "result": {"view": "details", "data": data}})

    assert not reads()
    click(window, ".act-row")
    assert wait_for(lambda: len(reads()) == 1)
    for line in failed["detail"]:
        assert text(window, ".act-lines").count(line) == 1
    click(window, ".act-item:nth-child(2) .act-row")
    reply(reads()[0])
    assert holds(window, "!!document.querySelector('.act-item:nth-child(2) .act-detail')")
    assert "AssertionError" not in text(window, ".act-detail")
    click(window, ".act-row")
    assert wait_for(lambda: len(reads()) == 2)
    reply(reads()[-1])
    assert holds(window, "!!document.querySelector('.act-excerpt pre')")
    assert "Output excerpt · truncated" in text(window, ".act-excerpt")
    assert "AssertionError: <b>41</b>" in text(window, ".act-excerpt pre")
    assert not run_js(window, "!!document.querySelector('.act-excerpt b')")
    assert "full recorded output" not in text(window, ".act-detail")
    assert not run_js(window, "!!document.querySelector('.act-detail [data-act=output]')")
    assert len(reads()) == 2


@pytest.mark.parametrize("shared", [True, False])
def test_job_folds_only_its_own_launch_when_a_call_id_is_reused(windows, shared):
    window, feed = windows()
    common = dict(kind="run", tool="background", calls=["same"])
    if shared:
        common.update(in_steps=True)
    launch = step(
        1,
        **common,
        text="Background launch · worker",
        right="accepted",
        detail=["Directory · backend"],
    )
    failed = step(
        2,
        **common,
        text="Background launch · other",
        mark="failed",
        detail=["Directory · frontend"],
    )
    job = step(3, **common, text="Background job · worker", right="running", running=True)
    job.update(key="task:2:job:job-abcdefghijkl", job="job-abcdefghijkl", launch=launch["result"])
    job.pop("result")
    window.controller.open_work("activity")
    feed.answer(
        {"task": task(), "now": NOW, "rows": [[0, launch], [1, failed], [2, job]], "count": 3}
    )
    assert wait_for(lambda: len(rows(window)) == 2)
    click(window, ".act-item:first-child .act-row")
    assert holds(window, "!!document.querySelector('.act-lines')")
    assert "Directory · frontend" in text(window, ".act-lines")
    assert "Directory · backend" not in text(window, ".act-lines")
    click(window, ".act-item:last-child .act-row")
    assert wait_for(lambda: "Directory · backend" in text(window, ".act-lines"))
    assert "Directory · frontend" not in text(window, ".act-lines")


@pytest.mark.parametrize("scenario", ["live", "archived", "new_followup", "new_task", "new_choice"])
def test_full_followup_survives_changes_and_waits_for_its_own_row(windows, scenario):
    window, feed = windows()
    archived = scenario in ("archived", "new_choice")
    prompts = [[1, "Review changes"]]
    review = task(number=0, seq=2, title="Build", followups=prompts)
    later = task(number=1, seq=20, title="Deploy")
    earlier = (
        [dict(number=0, title="Build", duration_ms=1000, followups=prompts)] if archived else []
    )
    packet = {
        "task": review,
        "earlier": earlier,
        "count": 3,
        "now": None if archived else NOW,
        "rows": [[0, step(0)], [1, step(1, text="You sent guidance")], [2, step(2)]],
    }
    live = packet
    if archived:
        packet.update(latest=later)
        live = dict(task=later, earlier=earlier, count=1, now=NOW, rows=[[0, step(9)]])

    def open_review():
        assert holds(window, "!!document.querySelector('.act-full-prompt:not(:disabled)')")
        click(window, ".act-full-prompt")
        assert wait_for(lambda: "section" in actions(feed))
        assert feed.client.sent("control")[-1]["key"] == step(1)["key"]

    def answer_prompt():
        fields = feed.client.sent("control")[-1]
        assert fields["key"] == step(1)["key"]
        n = next(n for n, method, _ in reversed(feed.client.requests) if method == "control")
        data = {"key": fields["key"], "text": "Review changes in full"}
        feed.client.receive({"id": n, "result": {"ok": True, "page": "prompt", "data": data}})
        assert wait_for(lambda: text(window, ".act-prompt-text") == data["text"])

    window.controller.open_work("activity")
    feed.answer(live)
    if archived:
        assert holds(window, "!!document.querySelector('.act-task[data-number=\"1\"]')")
        click(window, '.act-task[data-number="1"]')
        assert wait_for(lambda: feed.client.sent("activity")[-1] == {"open": True, "task": 0})
        feed.answer(packet)
    assert wait_for(lambda: sentences(window) == ["Read src/file_2.py"])
    open_review()
    answer_prompt()
    update = dict(
        task={**review, "followups": [*prompts, [3, "Check the tests"]]},
        count=5,
        rows=[[3, step(3, text="You sent guidance")], [4, step(4)]],
    )
    if scenario == "new_followup":
        feed.push(**update)
        packet = {**packet, **update, "rows": packet["rows"] + update["rows"]}
    click(window, "#work-tab-changes")
    assert holds(window, "!!document.querySelector('#work[data-view=changes]')")
    click(window, "#work-tab-activity")
    assert wait_for(lambda: feed.client.sent("activity")[-1] == {"open": True})
    if scenario == "new_task":
        earlier = [dict(number=0, title="Build", duration_ms=1000, followups=prompts)]
        packet.update(latest=later, now=None, earlier=earlier)
        live = dict(task=later, earlier=earlier, count=1, now=NOW, rows=[[0, step(9)]])
    if archived or scenario == "new_task":
        feed.answer(live)
        assert wait_for(lambda: feed.client.sent("activity")[-1] == {"open": True, "task": 0})
    feed.answer({**packet, "rows": packet["rows"][2:]})
    if scenario == "new_choice":
        assert wait_for(lambda: sentences(window) == ["Read src/file_2.py"])
        click(window, ".act-row")
        assert holds(window, "!!document.querySelector('.act-item.open .act-detail')")
        feed.push(rows=packet["rows"][:2], count=4)
        feed.push(rows=[[3, step(3)]])
        assert wait_for(lambda: len(sentences(window)) == 2)
        assert actions(feed).count("section") == 1
        return
    feed.push(rows=packet["rows"][:2])
    assert wait_for(lambda: actions(feed).count("section") == 2, timeout=2)
    answer_prompt()
    press(window, Key.Key_Escape)
    assert wait_for(lambda: sentences(window) == ["Read src/file_2.py"])
    if scenario == "live":
        feed.push(**update)
        assert wait_for(lambda: sentences(window) == ["Read src/file_4.py"])
