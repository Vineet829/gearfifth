"""The app's window against the real runtime: a ``gearfifth.server`` child process,
a temporary home and project, and a scripted model on loopback.

Offscreen only, and skipped when the optional Qt package is not installed.
"""

import json
import os

os.environ["QT_QPA_PLATFORM"] = "offscreen"

from types import SimpleNamespace  # noqa: E402

import pytest  # noqa: E402

pytest.importorskip("PySide6.QtWebEngineWidgets", reason="the app's Qt packages are not installed")

from app_qt import application, dispose, run_js, wait_for  # noqa: E402
from loopback_models import chat_chunks, served_in_thread  # noqa: E402
from PySide6.QtCore import Qt  # noqa: E402
from PySide6.QtTest import QTest  # noqa: E402

from gearfifth.app.view_model import AssistantMessage  # noqa: E402
from gearfifth.app.webapp import WebWindow  # noqa: E402
from gearfifth.client import BackendClient  # noqa: E402

SLOW = 30


@pytest.fixture
def folders(tmp_path, monkeypatch):
    home, project = tmp_path / "home", tmp_path / "project"
    home.mkdir()
    project.mkdir()
    (project / "value.txt").write_text("old\n")
    # The runtime and the session list are child processes: they read this home.
    monkeypatch.setenv("HOME", str(home))
    return home, project.resolve()


def scripted(replies):
    def chat(_seen):
        return 200, replies.pop(0) if replies else chat_chunks(text="Nothing more to do.")

    return {
        ("POST", "/v1/chat/completions"): chat,
        ("GET", "/v1/models"): lambda _seen: (200, {"object": "list", "data": []}),
    }


class Opened:
    def __init__(self):
        self.windows = []
        self.clients = []

    def window(self, project, endpoint, **options):
        application()
        settings = project.parent / f"app-{len(self.windows)}.json"

        def start(receive):
            client = BackendClient(receive)
            self.clients.append(client)
            return client

        options_for = {
            "workspace": project,
            "session_id": None,
            "mode": "build",
            "provider": "openai-compatible",
            "model": "offline-fixture",
            "endpoint": endpoint,
            **options,
        }
        window = WebWindow(
            SimpleNamespace(**options_for),
            start_client=start,
            theme="light",
            settings_path=settings,
        )
        window.confirm = lambda *_args: True
        window.resize(1200, 800)
        window.show()
        window.activateWindow()
        self.windows.append(window)
        assert wait_for(lambda: window.ready, SLOW)
        return window

    def close(self):
        for window in self.windows:
            dispose(window)
        for client in self.clients:
            client.close()
        application().processEvents()
        return [client.process.poll() for client in self.clients]


@pytest.fixture
def opened():
    windows = Opened()
    yield windows
    statuses = windows.close()
    assert None not in statuses, "a runtime child process was left running"


def answers(window):
    return [item.text for item in window.view.items if isinstance(item, AssistantMessage)]


def send(window, text):
    """Type into the page's message box with real keys and press Return."""
    assert wait_for(lambda: run_js(window, "!!document.querySelector('.composer textarea')"), SLOW)
    run_js(window, "document.querySelector('.composer textarea').focus(); 1")
    QTest.keyClicks(window.web.focusProxy(), text)
    assert wait_for(
        lambda: run_js(window, "document.querySelector('.composer textarea').value") == text, SLOW
    )
    QTest.keyClick(window.web.focusProxy(), Qt.Key.Key_Return)


def test_a_task_with_an_edit_is_asked_and_runs_only_after_approval(folders, opened):
    _, project = folders
    replies = [
        chat_chunks(calls=[("read", json.dumps({"path": "value.txt"}))]),
        chat_chunks(
            calls=[("edit", json.dumps({"path": "value.txt", "old": "old\n", "new": "new\n"}))]
        ),
        chat_chunks(text="Done: `value.txt` now says **new**."),
    ]
    with served_in_thread(scripted(replies)) as (server,):
        window = opened.window(project, server.url + "/v1")
        window.start()
        assert wait_for(lambda: window.view.controls.ready, SLOW)
        send(window, "Change value.txt to new")
        assert wait_for(lambda: window.controller.approval is not None, SLOW)
        card = window.controller.approval
        assert card.line == "Edit value.txt (+1 −1)"
        script = "(document.querySelector('.question .diff') || {}).textContent || ''"
        assert wait_for(lambda: "+1" in run_js(window, script), SLOW)
        assert "new" in run_js(window, script)
        # Nothing changed while the question is open.
        assert (project / "value.txt").read_text() == "old\n"
        assert wait_for(
            lambda: run_js(window, "!document.querySelector('.question .btn').disabled"), SLOW
        )
        run_js(window, "document.querySelector('.question').focus(); 1")
        QTest.keyClick(window.web.focusProxy(), Qt.Key.Key_Y)
        assert wait_for(lambda: not window.controller.task_running, SLOW)
        assert (project / "value.txt").read_text() == "new\n"
        assert card.answer == "→ Yes"
        assert answers(window) == ["Done: `value.txt` now says **new**."]
        assert window.view.items[-1].text.startswith("done · 1 file edited")
        session = window.controller.session_id
        assert wait_for(lambda: [row.id for row in window.view.sessions] == [session], SLOW)
        assert window.view.sessions[0].title == "Change value.txt to new"


def test_desktop_starts_two_agents_from_one_checkpoint_and_compares_their_saved_edits(
    folders, opened
):
    _, project = folders

    def reply(seen):
        messages = seen.body["messages"]
        task = next(m["content"] for m in reversed(messages) if m["role"] == "user")
        colour = "indigo" if "indigo" in task else "amber"
        results = sum(m["role"] == "tool" for m in messages)
        if results == 0:
            return 200, chat_chunks(calls=[("read", json.dumps({"path": "value.txt"}))])
        if results == 1:
            arguments = {"path": "value.txt", "old": "old\n", "new": colour + "\n"}
            return 200, chat_chunks(calls=[("edit", json.dumps(arguments))])
        return 200, chat_chunks(text=f"Set the value to {colour}.")

    routes = scripted([])
    routes["POST", "/v1/chat/completions"] = reply
    with served_in_thread(routes) as (server,):
        window = opened.window(project, server.url + "/v1")
        window.start()
        assert wait_for(lambda: window.view.controls.ready, SLOW)
        main = window.controller.session_id

        def click(selector):
            query = "document.querySelector(" + json.dumps(selector) + ")"
            script = (
                f"(() => {{ const e = {query}; if (!e) return false; "
                "e.scrollIntoView({block:'nearest'}); if (e.disabled) return false; "
                "e.click(); return true; })()"
            )
            if not wait_for(lambda: run_js(window, script), SLOW):
                panel = run_js(window, "document.querySelector('#work')?.innerText || ''")
                pytest.fail(f"Could not click {selector}. Visible panel:\n{panel}")

        def action(name):
            click(f'[data-timeline-action="{name}"]')

        def heads():
            return window.view.work.timelines.get("heads", [])

        def main_checkpoint():
            return next((h["node"] for h in heads() if h["session"] == main), None)

        QTest.keyClick(window.web.focusProxy(), Qt.Key.Key_F4)
        assert wait_for(main_checkpoint, SLOW)
        initial = main_checkpoint()
        action("save")
        assert wait_for(lambda: main_checkpoint() not in {None, initial}, SLOW)
        start = main_checkpoint()
        area = ".composer textarea"
        run_js(window, f"document.querySelector({json.dumps(area)}).focus()")
        QTest.keyClicks(window.web.focusProxy(), "Draft for Main")
        assert wait_for(lambda: window.view.draft == "Draft for Main")

        def enter_task(task):
            before = {h["session"] for h in heads()}
            assert wait_for(
                lambda: run_js(
                    window, "document.querySelector('[data-timeline-task]')?.value === ''"
                )
            )
            run_js(window, "document.querySelector('[data-timeline-task]').focus()")
            QTest.keyClicks(window.web.focusProxy(), task)
            action("submit")
            assert wait_for(lambda: any(h["session"] not in before for h in heads()), SLOW)
            return next(h["session"] for h in heads() if h["session"] not in before)

        def branch_state(branch):
            return next((h.get("run_state") for h in heads() if h["session"] == branch), "")

        click(f'[data-checkpoint="{initial}"]')
        assert (
            run_js(
                window,
                "document.querySelector('[data-timeline-selected]').dataset.timelineSelected",
            )
            == initial
        )
        assert (
            run_js(
                window, "document.querySelector('[data-timeline-working]').dataset.timelineWorking"
            )
            == main
        )
        action("branches")
        click(f'[data-branch="{main}"]')
        assert "Manual checkpoint" in run_js(
            window, "document.querySelector('[data-timeline-latest-point]').innerText"
        )
        action("start")
        first = enter_task("Set the value to indigo")
        assert wait_for(
            lambda: any(
                h["session"] == first
                and h["node"] != start
                and h.get("display_name") == "Set the value to indigo"
                and h.get("run_state") == "approval"
                for h in heads()
            ),
            SLOW,
        )
        action("branches")
        click(f'[data-branch="{first}"]')
        assert "Set the value to indigo" in run_js(
            window, "document.querySelector('[data-branch][aria-selected=true]').innerText"
        )
        assert "Main" in run_js(
            window, "document.querySelector('[data-timeline-working]').innerText"
        )
        assert "Manual checkpoint" in run_js(
            window, "document.querySelector('[data-timeline-starting-point]').innerText"
        )
        action("another-approach")
        run_js(window, "document.querySelector('[data-timeline-task]').focus()")
        QTest.keyClicks(window.web.focusProxy(), "Discard this idea")
        QTest.keyClick(window.web.focusProxy(), Qt.Key.Key_Escape)
        assert wait_for(
            lambda: run_js(
                window, "document.activeElement?.dataset.timelineAction === 'another-approach'"
            )
        )
        assert len(heads()) == 2 and window.view.draft == "Draft for Main"
        assert (
            run_js(
                window, "document.querySelector('[data-branch][aria-selected=true]').dataset.branch"
            )
            == first
        )

        QTest.keyClick(window.web.focusProxy(), Qt.Key.Key_Return)
        second = enter_task("Set the value to amber")
        branches = (first, second)
        assert wait_for(lambda: all(branch_state(b) == "approval" for b in branches), SLOW)
        assert {h["base"] for h in heads() if h["session"] in branches} == {start}
        previous_card = None
        for branch in branches:
            action("branches")
            click(f'[data-branch="{branch}"]')
            action("review")
            assert wait_for(
                lambda: run_js(window, "!!document.querySelector('[data-branch-question]')"), SLOW
            )
            card = window._branch_card
            if previous_card is not None:
                assert card != previous_card and previous_card not in window.gates
                window._intent(
                    json.dumps(
                        {
                            "type": "answer",
                            "id": previous_card,
                            "choice": "once",
                            "by": "activation",
                        }
                    )
                )
                assert branch_state(branch) == "approval"
            previous_card = card
            allow = '[data-branch-question] [data-choice="once"]'
            click(allow)
            assert wait_for(lambda: branch_state(branch) == "completed", SLOW)
            if branch == branches[0]:
                client = window.controller.client
                for target in (branch, main):
                    action("branches")
                    click(f'[data-branch="{target}"]')
                    action("open")
                    assert wait_for(
                        lambda: (
                            window.controller.session_id == target
                            and window.view.controls.ready
                            and window.view.work.timelines.get("current") == target
                        ),
                        SLOW,
                    )
                    assert window.controller.client is client
                    assert branch_state(branches[1]) == "approval"
                    draft = "Draft for Main" if target == main else ""
                    assert window.view.draft == draft
        assert (project / "value.txt").read_text() == "old\n"
        assert window.view.draft == "Draft for Main"

        action("branches")
        click(f'[data-branch="{first}"]')
        action("compare")
        click("[data-timeline-file]")

        def patch_has(old):
            text = run_js(window, "document.querySelector('#work').innerText")
            return "-" + old in text and "+indigo" in text

        assert wait_for(lambda: patch_has("old"), SLOW)
        action("back")
        other = "Set the value to amber"
        chosen = run_js(
            window,
            "(() => {const e = document.querySelector('[data-timeline-baseline]'); "
            f"const o = [...e.options].find(o => o.dataset.timelineBranch === {json.dumps(second)}); "
            f"if (!o || o.text.split({json.dumps(other)}).length !== 2) return false; "
            "e.value = o.value; e.dispatchEvent(new Event('change', {bubbles:true})); "
            "return true;})()",
        )
        assert chosen
        click("[data-timeline-file]")
        assert wait_for(lambda: patch_has("amber"), SLOW)
        assert window.controller.session_id == main and window.view.draft == "Draft for Main"
        assert window.page.console == [] and window.refused == []

        window.close()
        again = opened.window(project, server.url + "/v1", session_id=main)
        again.start()
        assert wait_for(lambda: again.view.controls.ready, SLOW)
        QTest.keyClick(again.web.focusProxy(), Qt.Key.Key_F4)
        assert wait_for(lambda: len(again.view.work.timelines.get("heads", [])) == 3, SLOW)
        reopened = {h["session"]: h["display_name"] for h in again.view.work.timelines["heads"]}
        assert reopened == {main: "Main", first: "Set the value to indigo", second: other}


def test_desktop_step_links_show_the_after_point_and_fork_from_the_before_point(folders, opened):
    _, project = folders
    replies = [
        chat_chunks(calls=[("read", json.dumps({"path": "value.txt"}))]),
        chat_chunks(text="It says old."),
    ]
    with served_in_thread(scripted(replies)) as (server,):
        window = opened.window(project, server.url + "/v1")
        window.start()
        assert wait_for(lambda: window.view.controls.ready, SLOW)
        window.controller.open_work("timelines")
        assert wait_for(lambda: window.view.work.timelines["nodes"], SLOW)
        window.controller.close_work()
        send(window, "Read value.txt")
        assert wait_for(
            lambda: answers(window) == ["It says old."] and not window.controller.task_running, SLOW
        )
        window._intent('{"type":"steps"}')
        seq = window.view.steps()[0].seq
        session = window.controller.session_id

        def click_step(direction):
            selector = f'[data-timeline-step="{seq}"][data-timeline-direction="{direction}"]'
            script = f"(() => {{const e = document.querySelector({json.dumps(selector)}); if (!e) return false; e.click(); return true;}})()"
            assert wait_for(lambda: run_js(window, script), SLOW)

        click_step("after")
        assert wait_for(
            lambda: (window.view.work.timelines.get("step_checkpoint") or {}).get("after"), SLOW
        )
        linked = window.view.work.timelines["step_checkpoint"]
        assert linked["before"] and linked["before"] != linked["after"]
        selected = (
            "document.querySelector('[data-checkpoint][aria-selected=true]')?.dataset.checkpoint"
        )
        assert wait_for(lambda: run_js(window, selected) == linked["after"], SLOW)

        window.controller.close_work()
        click_step("before")
        assert wait_for(lambda: len(window.view.work.timelines["heads"]) == 2, SLOW)
        child = next(h for h in window.view.work.timelines["heads"] if h["session"] != session)
        assert child["base"] == linked["before"] and child["node"] == linked["before"]
        assert window.controller.session_id == session and not child.get("run_state")


def test_a_saved_session_resumes_with_its_conversation(folders, opened):
    _, project = folders
    replies = [chat_chunks(text="It holds one line."), chat_chunks(text="Still one line.")]
    with served_in_thread(scripted(replies)) as (server,):
        first = opened.window(project, server.url + "/v1", mode="plan")
        first.start()
        assert wait_for(lambda: first.view.controls.ready, SLOW)
        send(first, "What is in value.txt?")
        assert wait_for(lambda: answers(first) == ["It holds one line."], SLOW)
        assert wait_for(lambda: not first.controller.task_running, SLOW)
        session = first.controller.session_id
        first.close()
        assert opened.clients[0].process.poll() is not None

        second = opened.window(project, server.url + "/v1", session_id=session)
        second.start()
        assert wait_for(lambda: second.view.controls.ready, SLOW)
        kinds = [item.kind for item in second.view.items]
        assert kinds == ["user", "assistant"]
        assert second.view.items[0].text == "What is in value.txt?"
        assert answers(second) == ["It holds one line."]
        assert second.view.status.mode == "plan"
        assert second.view.status.context == "context: unknown"
        assert wait_for(lambda: [row.id for row in second.view.sessions] == [session], SLOW)
        send(second, "And now?")
        assert wait_for(lambda: answers(second)[-1:] == ["Still one line."], SLOW)
        assert wait_for(lambda: not second.controller.task_running, SLOW)
        assert wait_for(lambda: second.view.sessions and second.view.sessions[0].tasks == 2, SLOW)


def test_reopened_chat_shows_one_notice_for_a_failed_summary(folders, opened):
    _, project = folders
    replies = [chat_chunks(text="Earlier notes."), chat_chunks(text="")]
    with served_in_thread(scripted(replies)) as (server,):
        first = opened.window(project, server.url + "/v1")
        first.start()
        assert wait_for(lambda: first.view.controls.ready, SLOW)
        send(first, "Keep the notes.")
        assert wait_for(lambda: answers(first) == ["Earlier notes."], SLOW)
        assert wait_for(lambda: not first.controller.task_running, SLOW)
        send(first, "/compact")
        assert wait_for(lambda: "usable summary" in run_js(first, "document.body.innerText"), SLOW)
        session = first.controller.session_id
        first.close()
        assert wait_for(lambda: opened.clients[0].process.poll() is not None, SLOW)

        second = opened.window(project, server.url + "/v1", session_id=session)
        second.start()
        assert wait_for(lambda: second.view.controls.ready, SLOW)
        notice = (
            "Conversation summary failed (unusable model response). Original messages were kept."
        )
        assert wait_for(lambda: notice in run_js(second, "document.body.innerText"), SLOW)
        assert run_js(second, "document.body.innerText").count(notice) == 1
        assert answers(second) == ["Earlier notes."]
        assert server.paths().count("POST /v1/chat/completions") == 2


def test_a_resumed_session_says_where_its_task_stopped_and_what_the_project_gives(folders, opened):
    home, project = folders
    replies = [chat_chunks(text="It holds one line.")]
    with served_in_thread(scripted(replies)) as (server,):
        first = opened.window(project, server.url + "/v1", mode="plan")
        first.start()
        assert wait_for(lambda: first.view.controls.ready, SLOW)
        send(first, "What is in value.txt?")
        assert wait_for(lambda: not first.controller.task_running and answers(first), SLOW)
        session = first.controller.session_id
        first.close()
        assert wait_for(lambda: opened.clients[0].process.poll() is not None, SLOW)
        # Gear Fifth stopped during that task (its window closed, its process ended):
        # the log has the task and its answer, but not the task's end.
        log = home / ".gearfifth" / "sessions" / f"{session}.jsonl"
        lines = log.read_bytes().splitlines(True)
        end = max(i for i, line in enumerate(lines) if b'"turn_ended"' in line)
        log.write_bytes(b"".join(lines[:end]))
        (project / "AGENTS.md").write_text("Use tabs.\n")

        second = opened.window(project, server.url + "/v1", session_id=session)
        second.start()
        assert wait_for(lambda: second.view.controls.ready, SLOW)
        shown = [(item.kind, getattr(item, "text", "")) for item in second.view.items]
        stopped = ("notice", "Stopped before the task finished")
        # Right after the answer the task stopped in.
        assert shown.index(stopped) == shown.index(("assistant", "It holds one line.")) + 1
        (project_line,) = [
            item
            for item in second.view.items
            if "From this project: AGENTS.md" in getattr(item, "text", "")
        ]
        # Information, not a warning.
        assert project_line.kind == "notice" and project_line.tone == "info"
        page = "document.body.innerText"
        assert wait_for(lambda: "Stopped before the task finished" in run_js(second, page), SLOW)
        assert "From this project: AGENTS.md" in run_js(second, page)


UNKNOWN = "Action outcome unknown; not run again: Read value.txt"
DAMAGED = "The last line of the session log was incomplete or damaged; loaded the session up to it"


def test_a_resume_shows_unknown_outcomes_as_the_terminal_does_and_only_once(folders, opened):
    home, project = folders
    replies = [
        chat_chunks(calls=[("read", json.dumps({"path": "value.txt"}))]),
        chat_chunks(text="It holds one line."),
    ]
    with served_in_thread(scripted(replies)) as (server,):
        first = opened.window(project, server.url + "/v1", mode="plan")
        first.start()
        assert wait_for(lambda: first.view.controls.ready, SLOW)
        send(first, "What is in value.txt?")
        assert wait_for(lambda: not first.controller.task_running and answers(first), SLOW)
        session = first.controller.session_id
        first.close()
        assert wait_for(lambda: opened.clients[0].process.poll() is not None, SLOW)
        # Gear Fifth stopped while the read ran: the log has its start, not its end,
        # and its last line was cut short.
        log = home / ".gearfifth" / "sessions" / f"{session}.jsonl"
        lines = log.read_bytes().splitlines(True)
        end = min(i for i, line in enumerate(lines) if b'"tool_finished"' in line)
        log.write_bytes(b"".join(lines[:end]) + b'{"seq": 99, "kind": {"ty')

        second = opened.window(project, server.url + "/v1", session_id=session)
        second.start()
        assert wait_for(lambda: second.view.controls.ready, SLOW)
        page = "document.body.innerText"
        assert wait_for(lambda: UNKNOWN in run_js(second, page), SLOW)
        assert DAMAGED in run_js(second, page)
        # Shown, so the app reports it with acknowledge, and the log records it.
        assert wait_for(lambda: b'"action_outcome_unknown"' in log.read_bytes(), SLOW)
        second.close()
        assert wait_for(lambda: opened.clients[1].process.poll() is not None, SLOW)

        third = opened.window(project, server.url + "/v1", session_id=session)
        third.start()
        assert wait_for(lambda: third.view.controls.ready, SLOW)
        assert wait_for(lambda: "What is in value.txt?" in run_js(third, page), SLOW)
        assert "Action outcome unknown" not in run_js(third, page)
        assert DAMAGED not in run_js(third, page)


# What a folder gives a new session as it opens, and the tone the start screen
# shows it in: what the project gives the model only informs; the rest are warnings.
OPENING_LINES = {
    "instructions": (
        {"AGENTS.md": "Use tabs.\n"},
        "From this project: AGENTS.md",
        "quiet",
    ),
    "project settings": (
        {".gearfifth/config.toml": 'mode = "plan"\n'},
        "Project configuration was ignored because this folder is not trusted",
        "warning",
    ),
    "project server": (
        {".mcp.json": '{"mcpServers": {"docs": {"command": "/usr/bin/true"}}}'},
        "stay off until you allow them: docs",
        "warning",
    ),
}


@pytest.mark.parametrize("case", list(OPENING_LINES))
def test_a_new_session_opens_on_the_start_screen_with_its_opening_lines(folders, opened, case):
    _, project = folders
    files, line, tone = OPENING_LINES[case]
    for name, text in files.items():
        (project / name).parent.mkdir(parents=True, exist_ok=True)
        (project / name).write_text(text)
    replies = [chat_chunks(text="It holds one line.")]
    with served_in_thread(scripted(replies)) as (server,):
        window = opened.window(project, server.url + "/v1", mode="plan")
        window.start()
        assert wait_for(lambda: window.view.controls.ready, SLOW)
        # The start screen, never a conversation turn: the line sits under its question.
        (welcome,) = window.view.items
        assert welcome.kind == "welcome"
        (note,) = [note for note in welcome.notes if line in note["text"]]
        assert note["tone"] == tone
        start = "document.getElementById('start')"
        assert wait_for(lambda: run_js(window, f"!{start}.hidden"), SLOW)
        assert run_js(window, "document.getElementById('thread').hidden")
        shown = json.loads(
            run_js(
                window,
                f"JSON.stringify([...{start}.querySelectorAll('.start-note')]"
                ".map((node) => [node.textContent, node.className]))",
            )
        )
        assert any(
            line in text and ("warning" in kind) == (tone == "warning") for text, kind in shown
        )
        # The conversation begins with the person's first message.
        send(window, "What is in value.txt?")
        assert wait_for(lambda: answers(window) == ["It holds one line."], SLOW)
        assert window.view.items[0].kind == "user"
        assert not any(line in getattr(item, "text", "") for item in window.view.items)
        assert wait_for(lambda: run_js(window, f"{start}.hidden"), SLOW)


def test_the_runtime_reports_strict_mode_and_the_app_switches_it(folders, opened):
    _, project = folders
    with served_in_thread(scripted([])) as (server,):
        window = opened.window(project, server.url + "/v1")
        window.start()
        assert wait_for(lambda: window.view.controls.ready, SLOW)
        assert window.view.status.strict is False
        window._intent('{"type": "strict", "on": true}')
        assert wait_for(lambda: window.view.status.strict is True, SLOW)
        assert wait_for(
            lambda: run_js(window, "document.querySelector('.chip.strict') !== null"), SLOW
        )
