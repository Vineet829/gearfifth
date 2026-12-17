"""The Jobs tab in the app's real window on the offscreen platform: its rows, and that they
stay the same rows, with their focus, selection and place, while the list is read again.

No window is ever shown on the display. Skipped without the app's Qt packages.
"""

import os

os.environ["QT_QPA_PLATFORM"] = "offscreen"

import json  # noqa: E402
import sys  # noqa: E402
import time  # noqa: E402

import pytest  # noqa: E402

pytest.importorskip("PySide6.QtWebEngineWidgets", reason="the app's Qt packages are not installed")

from app_qt import dispose, run_js, wait_for, web_window  # noqa: E402
from loopback_models import chat_chunks, served_in_thread  # noqa: E402
from PySide6.QtCore import Qt  # noqa: E402
from PySide6.QtTest import QTest  # noqa: E402
from test_app_runtime import SLOW, Opened, scripted, send  # noqa: E402
from test_app_web import click, proxy, ready  # noqa: E402

from gearfifth.app.view_model import JobRow  # noqa: E402
from gearfifth.execution.jobs import JobStore  # noqa: E402

NOW = 0  # the time at which each test starts


def name(number):
    return f"job-{number:012d}"


def row(number, state="running", **fields):
    running = state in {"starting", "running"}
    fields = {
        "command": f"npm run check:{number} -- --region {number}",
        "active": running,
        "exit_code": 0 if state == "exited" else None,
        "started_ms": NOW - 60_000 + number * 1000,
        "ended_ms": None if running else NOW - 30_000 - number * 1000,
        "has_output": True,
        **fields,
    }
    return JobRow(name(number), fields.pop("command"), state, **fields)


class Tab:
    """The open Jobs tab of a window whose runtime answers only what the test gives it."""

    def __init__(self, tmp_path, size=(1440, 900), **options):
        self.window, clients = web_window(
            "edit_approved", size=size, settings_path=tmp_path / "app.json", **options
        )
        ready(self.window)
        self.client = clients[0]
        self.drawn = 0
        self.client.silent = True
        self.client._default = lambda *_: {"id": -1}

    def js(self, script):
        return run_js(self.window, script)

    def wait(self, script):
        assert wait_for(lambda: self.js(script)), script

    def show(self, *rows, **fields):
        """Give the tab its rows, and wait until the page has drawn exactly these."""
        self.drawn += 1
        self.window.view.set_work(
            open=True, view="jobs", job_rows=list(rows), message=f"drawing {self.drawn}.", **fields
        )
        self.wait(
            "[...document.querySelectorAll('#work-content > .work-note')]"
            f".some(note => note.textContent.startsWith('drawing {self.drawn}.'))"
        )
        assert self.js("document.querySelectorAll('.job').length") == len(rows)

    def order(self):
        return json.loads(
            self.js(
                "JSON.stringify([...document.querySelectorAll('.job')].map("
                "node => Number(node.dataset.job.slice(4))))"
            )
        )

    def said(self, number):
        return self.js(
            f"document.querySelector('[data-job=\"{name(number)}\"] .job-said').innerText"
        )

    def control(self, suffix):
        return f'[data-job-control="{suffix}"]'

    def press(self, suffix):
        selector = self.control(suffix)
        self.wait(f"!!document.querySelector('{selector}')?.offsetParent")
        self.js(f"document.querySelector('{selector}').scrollIntoView({{block: 'nearest'}}); 1")
        click(self.window, selector)

    def reply(self, number, text, following=None, state="running"):
        def waits():
            return [
                (request, params)
                for request, method, params in self.client.requests
                if method == "jobs"
                and request in self.window.controller.pending
                and params.get("id") == name(number)
            ]

        assert wait_for(lambda: waits())
        request, params = waits()[0]
        output = {"id": "cmd-a", "stream": params["stream"], "text": text}
        output |= {"next_offset": following, "stored_bytes": 9, "observed_bytes": 9}
        job = {"id": name(number), "log_id": "cmd-a", "state": state}
        self.client.receive({"id": request, "result": {"job": job, "output": output}})
        return params

    def has_focus(self, suffix):
        self.wait(f"document.activeElement.matches('{self.control(suffix)}')")


@pytest.fixture
def tab(tmp_path, monkeypatch):
    monkeypatch.setattr(sys.modules[__name__], "NOW", int(time.time() * 1000))
    made = []

    def make(**options):
        made.append(Tab(tmp_path, **options))
        return made[-1]

    yield make
    for opened in made:
        assert opened.window.page.console == [] and opened.window.refused == []
        dispose(opened.window)


def test_rows_say_how_each_command_goes_running_first_then_the_latest_ended(tab):
    tab = tab()
    command = "python3 -m http.server 0 --bind 127.0.0.1 --directory site/public/assets " * 4
    tab.show(
        row(1, "exited", started_ms=NOW - 90_000, ended_ms=NOW - 78_000),
        row(2, command=command, text=command, started_ms=NOW - 84_000),
        row(3, "exited", exit_code=2, started_ms=NOW - 6000, ended_ms=NOW - 5000),
        row(4, "cancelled", started_ms=NOW - 63_000, ended_ms=NOW - 60_000),
        row(5, "unknown", error="Its supervisor is gone"),
        row(6, "starting", started_ms=None, created_ms=NOW - 500),
        row(7, "timed_out", started_ms=NOW - 400_000, ended_ms=NOW - 220_000),
        row(8, "failed", started_ms=None, ended_ms=NOW - 90_000, has_output=False),
    )
    assert tab.order() == [2, 6, 3, 5, 4, 1, 8, 7]
    started = tab.said(2)
    assert started.startswith("Running 1:") and "Stop" in started
    tab.wait(
        f"document.querySelector('[data-job=\"{name(2)}\"] .job-said').innerText !== {json.dumps(started)}"
    )
    assert tab.said(1).startswith("Finished in 12 s")
    assert tab.said(3).startswith("Failed · exit 2 · after 1 s")
    assert tab.said(4).startswith("Stopped after 3 s")
    assert tab.said(5).startswith("Outcome unknown") and tab.said(6).startswith("Starting")
    assert tab.said(7).startswith("Timed out after 3 min 00 s")
    assert tab.said(8).split("\n")[0] == "Failed"  # it never ran
    clock = tab.js(f"document.querySelector('[data-job=\"{name(3)}\"] .job-when').textContent")
    assert ":" in clock
    # One line each, no identifier in a row, and the whole command in its tooltip.
    assert "job-0" not in tab.js("document.getElementById('work-content').innerText")
    assert tab.js(
        "[...document.querySelectorAll('.job .command')].every(node =>"
        " node.getClientRects().length === 1 && node.offsetHeight < 24)"
    )
    cut = f"document.querySelector('[data-job=\"{name(2)}\"] .command')"
    assert tab.js(f"{cut}.scrollWidth > {cut}.clientWidth && {cut}.dataset.fit") == command
    # Every row is as high as the next, whatever its state, and no text is under 13 px.
    heights = "new Set([...document.querySelectorAll('.job-head:not(:has(.job-note:not([hidden])))')].map(n => n.offsetHeight)).size"
    assert tab.js(heights) == 1
    assert tab.js(
        "[...document.querySelectorAll('#work-content *')].every(node =>"
        " !node.textContent || parseFloat(getComputedStyle(node).fontSize) >= 13)"
    )


def test_a_command_is_never_cut_inside_an_option_when_its_row_opens(tab):
    tab = tab()
    text = (
        "cd site\nnpx vite --host 127.0.0.1 --port 5173 --strict-port --clear-screen=false "
        + "--base=/"
        + "segment/" * 12
        + " -- --mode development"
    )
    for width in (360, 400, 560):
        tab.window._intent(json.dumps({"type": "work_width", "width": width}))
        tab.window.settings.work_width = width
        tab.js("dispatchEvent(new Event('resize')); 1")
        tab.window.view.set_work(job_output={"id": name(1), "stream": ""})
        tab.show(row(1, "exited", command=text.replace("\n", "\\n"), text=text))
        tab.wait("!!document.querySelector('.job.open')")
        command = "document.querySelector('.job.open .command')"
        assert tab.js(f"{command}.textContent") == text
        # A word fits its line or has lines of its own; nothing runs out of the panel.
        assert tab.js(
            f"[...{command}.querySelectorAll('.word')].every(word =>"
            " word.getClientRects().length === 1 &&"
            f" (word.offsetHeight < 24 || word.textContent.length > 30))"
        )
        assert tab.js(f"{command}.scrollWidth <= {command}.clientWidth + 1")
        content = "document.getElementById('work-content')"
        assert tab.js(f"{content}.scrollWidth <= {content}.clientWidth + 1")


def test_an_opened_row_keeps_its_output_focus_selection_and_place(tab):
    tab = tab(size=(1200, 620))
    rows = [row(1), row(2), row(3)] + [row(number, "exited") for number in range(10, 24)]
    tab.show(*rows)
    tab.window.view.set_draft("keep this draft")
    tab.press(name(2))
    lines = "".join(f"line {number}\n" for number in range(60))
    assert tab.reply(2, lines)["stream"] == "stdout"
    tab.wait("document.querySelector('.job-log')?.textContent.startsWith('line 0')")
    tab.js(
        "window.kept = document.querySelector('.job.open');"
        " const log = document.querySelector('.job-log'); log.scrollTop = 120;"
        " getSelection().setBaseAndExtent(log.firstChild, 5, log.firstChild, 25);"
        f" document.querySelector('{tab.control(name(2) + '-stderr')}').focus(); 1"
    )
    place = (
        "JSON.stringify([window.kept === document.querySelector('.job.open'),"
        " Math.round(window.kept.getBoundingClientRect().top), getSelection().toString(),"
        " document.querySelector('.job-log').scrollTop,"
        " document.activeElement.dataset.jobControl,"
        " document.getElementById('thread').scrollTop, document.querySelector('.composer textarea').value])"
    )
    before = tab.js(place)
    assert json.loads(before)[2] == "0\nline 1\nline 2\nline" and json.loads(before)[1] > 0

    def is_kept(expected, output):
        tab.show(*rows)
        assert tab.order() == expected
        assert tab.js("document.querySelector('.job-log').textContent") == output
        assert tab.js(place) == before

    ended = list(range(10, 24))
    is_kept([1, 2, 3, *ended], lines)
    # Output that grew, and a new command.
    tab.window.view.work.job_output["parts"] = [(0, lines + "more\n")]
    rows.append(row(4))
    is_kept([1, 2, 3, 4, *ended], lines + "more\n")
    # The row above it ended and the list is at its top: it stays above.
    rows[0] = row(1, "exited", exit_code=1, ended_ms=NOW)
    is_kept([1, 2, 3, 4, *ended], lines + "more\n")
    # The opened one ended: it moves below those that run, and the list scrolls with it.
    rows[1] = row(2, "exited", ended_ms=NOW + 1000)
    is_kept([3, 4, 1, 2, *ended], lines + "more\n")
    # A row goes, others come.
    del rows[3:6]
    rows += [row(5), row(6), row(30, "exited")]
    is_kept([3, 4, 5, 6, 1, 2, *ended[3:], 30], lines + "more\n")
    # Closed again, the list takes its own order, and the focus stays on the row.
    tab.press(name(2))
    tab.wait("!document.querySelector('.job.open')")
    assert tab.order() == [3, 4, 5, 6, 2, 1, *ended[3:], 30]
    tab.has_focus(name(2))


def test_a_reading_leaves_the_message_box_the_focus_and_the_conversation_alone(tab):
    tab = tab()
    tab.show(row(1), row(2, "exited"))
    QTest.keyClicks(proxy(tab.window), "keep this draft")
    tab.wait("document.querySelector('.composer textarea').value === 'keep this draft'")
    tab.js("document.querySelector('.composer textarea').setSelectionRange(5, 9); 1")
    place = (
        "(() => { const area = document.querySelector('.composer textarea');"
        " return JSON.stringify([area.value, area.selectionStart, area.selectionEnd,"
        " document.activeElement === area, document.getElementById('thread').scrollTop,"
        " document.querySelector('.work-scroll').scrollTop]); })()"
    )
    before = tab.js(place)
    assert json.loads(before)[:4] == ["keep this draft", 5, 9, True]
    jobs = tab.window.controller.jobs
    for number in range(4):
        jobs.read()
        request = tab.client.requests[-1]
        assert request[1:] == ("jobs", {"action": "list"})
        record = {"id": name(1), "state": "running", "active": True, "started_ms": NOW}
        new = {"id": name(10 + number), "state": "exited", "exit_code": number}
        tab.client.receive({"id": request[0], "result": {"jobs": [record, new]}})
        tab.wait(f"!!document.querySelector('[data-job=\"{name(10 + number)}\"]')")
        assert tab.js(place) == before
    assert tab.window.view.draft == "keep this draft"


def test_a_scrolled_list_stays_where_it_is_while_commands_start_and_end(tab):
    tab = tab(size=(1200, 620))
    rows = [row(number) for number in range(1, 4)] + [row(n, "exited") for n in range(10, 40)]
    tab.show(*rows)
    scroller = "document.querySelector('.work-scroll')"
    tab.js(f"{scroller}.scrollTop = 600; 1")
    seen = (
        "JSON.stringify([...document.querySelectorAll('.job')].filter(node =>"
        " node.getBoundingClientRect().top > 150 && node.getBoundingClientRect().top < 400)"
        ".map(node => [node.dataset.job, Math.round(node.getBoundingClientRect().top)]))"
    )
    before = tab.js(seen)
    assert len(json.loads(before)) >= 3
    rows.append(row(4))
    rows[0] = row(1, "exited", ended_ms=NOW)
    tab.show(*rows)
    assert tab.order()[:5] == [2, 3, 4, 1, 10] and tab.js(seen) == before
    del rows[1:3]
    tab.show(*rows)
    assert tab.js(seen) == before


def test_stop_asks_once_in_its_place_and_the_focus_is_never_lost(tab):
    tab = tab()
    tab.show(row(1), row(2))
    height = tab.js("document.querySelector('.job').offsetHeight")
    tab.press(name(1) + "-stop")
    tab.has_focus(name(1) + "-stop-yes")
    assert tab.said(1).split("\n") == ["Stop this command?", "Stop", "Keep running"]
    assert tab.js("document.querySelector('.job').offsetHeight") == height
    tab.show(row(1), row(2), row(3))
    tab.has_focus(name(1) + "-stop-yes")  # the question stays across a refresh
    QTest.keyClick(proxy(tab.window), Qt.Key.Key_Escape)
    tab.has_focus(name(1) + "-stop")
    assert not tab.js("!!document.querySelector('.job-ask')")
    tab.press(name(2) + "-stop")
    tab.has_focus(name(2) + "-stop-yes")
    tab.press(name(1) + "-stop")  # one question at a time
    tab.has_focus(name(1) + "-stop-yes")
    assert tab.js("document.querySelectorAll('.job-ask').length") == 1
    tab.press(name(1) + "-stop-no")
    tab.has_focus(name(1) + "-stop")
    assert not tab.client.sent("jobs") and not tab.client.sent("cancel")
    tab.press(name(1) + "-stop")
    tab.press(name(1) + "-stop-yes")
    assert wait_for(lambda: tab.client.sent("jobs") == [{"action": "stop", "id": name(1)}])
    tab.wait(f"document.querySelector('[data-job=\"{name(1)}\"]').innerText.includes('Stopping…')")
    tab.has_focus(name(1))
    assert "Stop" not in tab.said(1).split("\n")
    # A command that ends under its question takes the question away, not the focus.
    tab.press(name(2) + "-stop")
    tab.has_focus(name(2) + "-stop-yes")
    tab.show(row(1), row(2, "exited"), row(3))
    assert not tab.js("!!document.querySelector('.job-ask')")
    tab.has_focus(name(2))
    # A stop that was refused says so in the row.
    words = "No background job with this ID in this folder"
    tab.show(row(1), row(2, "exited"), row(3), job_stops={name(3): words})
    assert (
        tab.js(f"document.querySelector('[data-job=\"{name(3)}\"] .job-note').innerText") == words
    )
    assert "Stop" in tab.said(3).split("\n")


def test_the_next_part_is_one_press_and_the_identifier_is_in_the_opened_row(tab):
    tab = tab()
    tab.show(row(1, "exited", exit_code=1))
    tab.press(name(1))
    assert tab.reply(1, "first\n", 6, "exited")["stream"] == "stderr"  # it failed
    tab.wait("document.querySelector('.job-log')?.textContent === 'first\\n'")
    pane = "document.querySelector('.job-record')"
    assert tab.js(f"{pane}.querySelector('.job-id').textContent") == name(1)
    assert tab.js(f"{pane}.querySelector('.job-next').textContent") == "Next part"
    tab.js(
        "const text = document.querySelector('.job-log').firstChild;"
        " getSelection().setBaseAndExtent(text, 0, text, 5); 1"
    )
    tab.press(name(1) + "-next")
    assert tab.reply(1, "\x00<b>second</b>\n", None, "exited")["offset"] == 6
    tab.wait("document.querySelector('.job-log').textContent.includes('second')")
    assert tab.js("document.querySelector('.job-log').textContent") == (
        "first\n\\x00<b>second</b>\n"
    )
    assert tab.js("getSelection().toString()").strip() == "first"
    # The last part was read: the button goes, the focus stays in the row.
    assert tab.js("document.querySelector('.job-next').hidden")
    tab.has_focus(name(1) + "-text")
    # The app's own history of messages does not keep the output again and again.
    assert "second" not in json.dumps(tab.window.sent)
    tab.press(name(1) + "-stdout")
    tab.reply(1, "", None, "exited")
    tab.wait(f"{pane}.innerText.includes('No recorded standard output.')")


def test_a_hundred_commands_keep_their_rows(tab):
    tab = tab()
    rows = [row(number, "exited") for number in range(100)]
    rows[40] = row(40, command="x " * 256, text="x " * 256 + "…")
    tab.show(*rows)
    assert tab.order()[0] == 40
    nodes = "window.first ??= document.querySelector('.job'); window.first === document.querySelector('.job')"
    assert tab.js(nodes)
    rows[7] = row(7, "exited", exit_code=3)
    tab.show(*rows)
    tab.wait(f"document.querySelector('[data-job=\"{name(7)}\"]').innerText.includes('exit 3')")
    assert tab.js(nodes)


def test_a_runtime_that_stops_leaves_the_rows_and_says_so(tab):
    tab = tab()
    tab.show(row(1), row(2, "exited"))
    tab.press(name(1) + "-stop")
    tab.press(name(1) + "-stop-yes")
    assert wait_for(lambda: tab.client.sent("jobs"))
    tab.client.stop()
    tab.wait("document.querySelector('#work-content').innerText.includes('Not connected.')")
    assert tab.order() == [1, 2]
    tab.wait(f"document.querySelector('[data-job=\"{name(1)}\"]').innerText.includes('Running')")
    tab.window.view.set_work(job_rows=None, jobs_unreadable=0)
    tab.wait("document.querySelector('#work-content').innerText.includes('No background commands')")


def test_a_window_that_is_not_shown_asks_for_nothing(tab):
    tab = tab()
    tab.show(row(1))
    jobs = tab.window.controller.jobs
    assert jobs.window_shown()
    tab.window.showMinimized()
    assert wait_for(lambda: not jobs.window_shown())
    jobs.read()
    jobs._tick()
    assert not tab.client.sent("jobs")
    tab.window.showNormal()
    assert wait_for(lambda: tab.client.sent("jobs") == [{"action": "list"}])


def test_the_tab_has_no_timer_once_it_is_left(tab):
    tab = tab()
    tab.js(
        "window.ticks = 0; const real = clearInterval; window.clearInterval = id => { window.ticks++; real(id); }; 1"
    )
    tab.show(row(1))
    tab.window.view.set_work(view="activity", job_output={})
    tab.wait("document.getElementById('work').dataset.view === 'activity'")
    cleared = tab.js("window.ticks")
    assert cleared
    tab.window.view.set_work(view="jobs")
    tab.wait("document.querySelectorAll('.job').length === 1")
    tab.window.view.set_work(open=False)
    tab.wait("!document.getElementById('work')")
    assert tab.js("window.ticks") > cleared


def test_a_command_the_agent_starts_is_followed_while_its_task_still_runs(tmp_path, monkeypatch):
    home, project = tmp_path / "home", tmp_path / "project"
    home.mkdir()
    project.mkdir()
    monkeypatch.setenv("HOME", str(home))
    call = lambda name, command: chat_chunks(calls=[(name, json.dumps({"command": command}))])  # noqa: E731
    replies = [
        call(
            "background",
            "echo building; echo missing module >&2; while [ ! -e fail ]; do sleep 0.05; done; exit 2",
        ),
        call("background", "echo up; exec sleep 300"),
        call("shell", "while [ ! -e go ]; do sleep 0.05; done"),
        chat_chunks(text="Done."),
    ]
    opened = Opened()
    try:
        with served_in_thread(scripted(replies)) as (server,):
            window = opened.window(project.resolve(), server.url + "/v1")
            window.start()
            assert wait_for(lambda: window.view.controls.ready, SLOW)
            window.controller.open_work("jobs")
            send(window, "start them")

            def press(selector):
                assert run_js(window, f"document.querySelector('{selector}').click(); true")

            def approving(condition):
                def held():
                    if window.controller.approval is not None:
                        window.controller.answer(window.controller.approval, "once")
                    return condition()

                return wait_for(held, SLOW)

            text = lambda: run_js(window, "document.getElementById('work-content').innerText")  # noqa: E731
            assert approving(lambda: text().count("Running 0:") == 2), text()
            assert approving(
                lambda: any(
                    step.tool == "shell" and step.state == "running" for step in window.view.steps()
                )
            )
            (project / "fail").touch()
            assert wait_for(lambda: "Failed · exit 2 · after" in text(), SLOW), text()
            press(".job:last-child .job-row")
            assert wait_for(lambda: "missing module" in text(), SLOW), text()
            press(".job:first-child .job-stop")
            press(".job:first-child .job-ask .danger")
            assert wait_for(lambda: "Stopped after" in text(), SLOW), text()
            assert window.controller.task_running  # all of it while the task runs
            (project / "go").touch()
            assert wait_for(lambda: not window.controller.task_running, SLOW)
            assert window.page.console == [] and window.refused == []
    finally:
        for file in ("fail", "go"):
            (project / file).touch()
        store = JobStore(home, project)
        for job in store.active():
            store.stop(job["id"])
        statuses = opened.close()
    assert None not in statuses
