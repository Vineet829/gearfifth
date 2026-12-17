"""The app's web interface in its real window on the offscreen platform: the page
drawn by the web engine, the channel both ways, the content rule and the question's
timing, driven with real key and mouse events.

No window is ever shown on the display. Skipped without the app's Qt packages.
"""

import os

os.environ["QT_QPA_PLATFORM"] = "offscreen"

import json  # noqa: E402
import re  # noqa: E402
import warnings  # noqa: E402

import pytest  # noqa: E402

pytest.importorskip("PySide6.QtWebEngineWidgets", reason="the app's Qt packages are not installed")

from app_qt import application, dispose, run_js, wait_for, web_window  # noqa: E402
from PySide6.QtCore import QPoint, Qt  # noqa: E402
from PySide6.QtTest import QTest  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from gearfifth.app.gate import WAIT_SECONDS  # noqa: E402
from gearfifth.app.webapp import asset  # noqa: E402

WAIT_MS = int(WAIT_SECONDS * 1000) + 300


@pytest.fixture
def windows(tmp_path):
    opened = []

    def make(*recordings, **options):
        options.setdefault("settings_path", tmp_path / f"app-{len(opened)}.json")
        window, clients = web_window(*recordings, **options)
        opened.append(window)
        return window, clients

    yield make
    for window in opened:
        dispose(window)
    application().processEvents()


def proxy(window):
    return window.web.focusProxy()


def ready(window):
    window.start()
    assert wait_for(lambda: window.view.controls.ready)
    assert wait_for(lambda: run_js(window, "!!document.querySelector('.composer textarea')"))


def centre(window, selector):
    box = run_js(
        window,
        f"(() => {{ const r = document.querySelector({json.dumps(selector)})"
        ".getBoundingClientRect(); return (r.x + r.width / 2) + ',' + (r.y + r.height / 2); })()",
    )
    x, y = (float(part) for part in str(box).split(","))
    return QPoint(round(x), round(y))


def click(window, selector):
    QTest.mouseClick(proxy(window), Qt.MouseButton.LeftButton, pos=centre(window, selector))


def typed(window, text):
    run_js(window, "document.querySelector('.composer textarea').focus(); 1")
    QTest.keyClicks(proxy(window), text)


def start_task(window, text="Change value.txt to new"):
    ready(window)
    typed(window, text)
    QTest.keyClick(proxy(window), Qt.Key.Key_Return)
    assert wait_for(lambda: window.controller.approval is not None)
    card = window.controller.approval
    assert wait_for(lambda: window.seen.get(card.id))
    return card


def armed(window, card):
    return wait_for(
        lambda: run_js(
            window,
            f"!document.querySelector('.question[data-question=\"{card.id}\"] .btn').disabled",
        )
    )


def test_the_page_opens_on_the_start_screen_and_sends_what_is_typed(windows):
    window, clients = windows("edit_approved", size=(1440, 900))
    ready(window)
    assert run_js(window, "document.getElementById('start').hidden") is False
    greeting = run_js(window, "document.querySelector('#start .greeting').textContent")
    assert greeting == "What needs doing?"
    assert run_js(window, "document.querySelector('#dock .place .label').textContent") == (
        "/work/project"
    )
    assert run_js(window, "getComputedStyle(document.querySelector('.answer, body')).fontSize") in (
        "15px",
        "16px",
    )
    typed(window, "Change value.txt to new")
    QTest.keyClick(proxy(window), Qt.Key.Key_Return)
    assert wait_for(lambda: clients[-1].sent("send") == [{"text": "Change value.txt to new"}])
    assert wait_for(lambda: run_js(window, "document.getElementById('start').hidden") is True)
    assert window.page.console == [] and window.refused == []


def test_first_session_wraps_its_workspace_and_keeps_long_opening_notes_reachable(windows):
    from gearfifth.app.view_model import Welcome

    window, _ = windows("edit_approved", size=(900, 650), zoom=1.25)
    ready(window)
    path = "/work/November audits/" + "W" * 47 + "/console"
    window.view.set_status(folder="console", folder_path=path)
    opening = next(item for item in window.view.items if isinstance(item, Welcome))
    opening.notes = [{"text": f"Project setup message {n}", "tone": "quiet"} for n in range(24)]
    opening.notes.append({"text": "Check the project folder first", "tone": "warning"})
    window.view.changed(opening)
    label = "document.querySelector('#dock .place .label')"
    notes = "document.querySelector('#start .start-notes')"
    assert wait_for(lambda: run_js(window, f"{label}.textContent") == path)
    assert run_js(window, f"{label}.scrollHeight <= {label}.clientHeight + 1")
    assert wait_for(lambda: run_js(window, f"{notes}.scrollHeight > {notes}.clientHeight"))
    run_js(window, f"{notes}.focus(); 1")
    QTest.keyClick(proxy(window), Qt.Key.Key_End)
    assert wait_for(
        lambda: run_js(
            window, f"{notes}.scrollTop + {notes}.clientHeight >= {notes}.scrollHeight - 1"
        )
    )
    assert run_js(window, f"{notes}.lastElementChild.classList.contains('warning')")


def test_inspect_changes_at_an_intermediate_checkpoint_and_return_to_it(windows):
    window, clients = windows("edit_approved", size=(1440, 900))
    ready(window)
    client = clients[-1]
    client.silent = True
    source = window.controller.session_id
    root, selected, latest = (f"{source}:{n}" for n in range(1, 4))
    window.controller.open_work("timelines")

    def request(action):
        return next(
            (
                pair
                for pair in reversed(client.requests)
                if pair[1] == "timelines" and pair[2]["action"] == action
            ),
            None,
        )

    def button(name):
        return f'[data-timeline-action="{name}"]'

    def shown(selector):
        return run_js(window, f"!!document.querySelector({json.dumps(selector)})")

    def select_checkpoint(point):
        click(window, f'[data-checkpoint="{point}"]')
        assert wait_for(lambda: shown(f'[data-timeline-selected="{point}"]'))

    def panel_text():
        return run_js(window, "document.querySelector('#work').innerText")

    graph = {
        "current": source,
        "heads": [{"session": source, "name": "Main", "node": latest}],
        "nodes": [
            {"id": point, "parent": parent, "session": source, "seq": seq, "label": f"Save {seq}"}
            for seq, (point, parent) in enumerate(
                ((root, None), (selected, root), (latest, selected)), 1
            )
        ],
    }
    assert wait_for(lambda: request("graph"))
    client.receive({"id": request("graph")[0], "result": graph})
    assert wait_for(lambda: shown(f'[data-checkpoint="{root}"]'))
    select_checkpoint(root)
    assert not shown(button("parent-changes"))
    select_checkpoint(selected)
    assert "Checkpoint activity" in panel_text()
    click(window, button("steps"))
    assert wait_for(lambda: request("steps"))
    number, _, fields = request("steps")
    assert fields["checkpoint"] == selected
    client.receive({"id": number, "result": {"node": selected, "steps": [{"text": "Saved edit"}]}})
    assert wait_for(lambda: "Saved edit" in panel_text())
    assert "Checkpoint activity" in panel_text() and "View steps" not in panel_text()
    click(window, button("back"))
    assert wait_for(lambda: shown(f'[data-timeline-selected="{selected}"]'))
    click(window, button("parent-changes"))

    last_reply = 0

    def reply(before, after, *, path=None, error=None, **result):
        nonlocal last_reply
        expected = {"action": "compare", "source_session": source, "before": before, "after": after}
        if path:
            expected["path"] = path
            result["path"] = path
        assert wait_for(lambda: (item := request("compare")) and item[0] > last_reply)
        last_reply, _, params = request("compare")
        assert params == expected
        packet = {"result": {"before": before, "after": after, **result}}
        if error:
            packet = {"error": {"message": error}}
        client.receive({"id": last_reply, **packet})

    reply(root, selected, files=[{"path": "value.txt", "status": "modified"}])
    assert wait_for(lambda: shown("[data-timeline-file]"))
    assert not shown("[data-timeline-baseline]")
    assert shown('[data-timeline-action="checkpoints"][aria-pressed=true]')
    click(window, "[data-timeline-file]")
    reply(root, selected, path="value.txt", lines=["-old", "+new"])
    assert wait_for(lambda: "+new" in panel_text())
    click(window, button("back"))
    assert wait_for(lambda: shown("[data-timeline-file]"))
    QTest.keyClick(proxy(window), Qt.Key.Key_Escape)
    assert wait_for(lambda: shown(f'[data-timeline-selected="{selected}"]'))
    assert run_js(window, "document.activeElement.dataset.timelineAction") == "parent-changes"

    select_checkpoint(latest)
    click(window, button("parent-changes"))
    reply(selected, latest, files=[])
    assert wait_for(lambda: "No file changes since parent." in panel_text())
    click(window, button("back"))
    assert wait_for(lambda: shown(f'[data-timeline-selected="{latest}"]'))
    click(window, button("parent-changes"))
    reply(selected, latest, error="The saved files for these checkpoints are unavailable")
    assert wait_for(lambda: "saved files for these checkpoints are unavailable" in panel_text())
    assert "No file changes" not in panel_text() and "Loading changes" not in panel_text()
    assert window.page.console == [] and window.refused == []


@pytest.mark.parametrize("width", [1440, 860])
def test_find_checkpoint_across_graph_pages_preserves_selection_and_draft_on_refresh(
    windows, width
):
    window, clients = windows("edit_approved", size=(width, 900))
    ready(window)
    typed(window, "Draft to keep")
    client = clients[-1]
    client.silent = True
    source = window.controller.session_id

    def point(seq):
        return f"{source}:{seq}"

    def node(n):
        return {
            "id": point(n),
            "parent": point(n - 1) if n > 1 else None,
            "seq": n,
            "session": source,
            "label": "Review cache" if n in {2, 74, 86} else f"Snapshot {n}",
        }

    nodes = [node(n) for n in range(1, 86)]
    heads = [
        {"session": source, "name": "Main", "node": point(85)},
        {"session": "parked", "name": "Alt", "display_name": "Maßnahmen", "node": point(12)},
    ]
    window.controller.open_work("timelines")
    assert wait_for(lambda: client.sent("timelines"))
    req = next(item for item in client.requests if item[1] == "timelines")
    client.receive({"id": req[0], "result": {"current": source, "nodes": nodes, "heads": heads}})
    find = '[data-timeline-action="find"]'
    assert wait_for(lambda: run_js(window, f"!!document.querySelector('{find}')"))
    click(window, find)

    def query(value, *, just_opened=False):
        if just_opened:
            # Native click/key events reach the web renderer asynchronously. Type
            # only once the panel itself has moved focus to its new search field.
            assert wait_for(
                lambda: run_js(window, "document.activeElement.matches('[data-timeline-find]')")
            )
        else:
            run_js(window, "document.querySelector('[data-timeline-find]').select(); 1")
        QTest.keyClicks(proxy(window), value)
        assert wait_for(
            lambda: run_js(window, "document.querySelector('[data-timeline-find]')?.value") == value
        )

    def selected():
        return run_js(
            window, "document.querySelector('[data-timeline-selected]').dataset.timelineSelected"
        )

    def status():
        return run_js(window, "document.querySelector('.tl-find [role=status]').textContent")

    query("rEvIeW cache", just_opened=True)
    assert selected() == point(74) and status() == "1 of 2"
    QTest.keyClick(proxy(window), Qt.Key.Key_Return)
    assert wait_for(lambda: selected() == point(2) and status() == "2 of 2")
    assert run_js(window, f"!!document.querySelector('[data-checkpoint=\"{point(3)}\"]')")
    assert run_js(window, "document.activeElement.hasAttribute('data-timeline-find')")
    QTest.keyClick(proxy(window), Qt.Key.Key_Return, Qt.KeyboardModifier.ShiftModifier)
    assert wait_for(lambda: selected() == point(74))
    click(window, '[data-timeline-action="find-next"]')
    assert wait_for(lambda: selected() == point(2))

    # A matching new head changes the count while the reader stays at checkpoint 2.
    window.controller.timelines.graph(
        {
            "current": source,
            "nodes": [*nodes, node(86)],
            "heads": [{**heads[0], "node": point(86)}, heads[1]],
        }
    )
    assert wait_for(lambda: status() == "3 of 3")
    assert selected() == point(2)
    query("#02")
    assert selected() == point(2) and status() == "1 of 1"
    query("MASSNAHMEN")
    assert selected() == point(12) and status() == "1 of 1"
    query("No such checkpoint")
    assert selected() == point(12) and status() == "No matches"
    assert run_js(window, "document.querySelector('[data-timeline-action=find-next]').disabled")
    QTest.keyClick(proxy(window), Qt.Key.Key_Escape)
    assert wait_for(lambda: not run_js(window, "!!document.querySelector('[data-timeline-find]')"))
    assert run_js(window, "document.activeElement.dataset.checkpoint") == point(12)
    QTest.keyClick(proxy(window), Qt.Key.Key_Slash)
    query("MAIN", just_opened=True)
    assert selected() == point(12) and status().endswith("of 86")
    assert run_js(window, "document.querySelector('.composer textarea').value") == "Draft to keep"
    assert window.controller.session_id == source
    assert {args["action"] for args in client.sent("timelines")} == {"graph"}
    assert window.page.console == [] and window.refused == []


def test_model_text_with_markup_is_shown_as_text_and_only_web_links_open(windows):
    window, clients = windows("edit_approved")
    ready(window)
    text = (
        "See [the guide](https://example.com/guide), ![a picture](file:///etc/hosts), "
        "[run](javascript:alert(1)) <b>bold?</b> <img src=x onerror=alert(2)>"
    )
    clients[-1].receive({"event": {"type": "assistant_delta", "text": text}})
    clients[-1].receive({"event": {"kind": {"type": "turn_ended"}}})
    script = "(document.querySelector('.answer') || {}).textContent || ''"
    assert wait_for(lambda: "bold?" in run_js(window, script))
    shown = run_js(window, script)
    assert "<b>bold?</b>" in shown and "<img src=x onerror=alert(2)>" in shown
    assert run_js(window, "document.querySelectorAll('.answer img, .answer b').length") == 0
    run_js(window, "document.querySelectorAll('.answer a')[1].click(); 1")
    assert wait_for(lambda: any(m.get("type") == "toast" for m in window.sent[-3:]))
    assert window.opened == []
    run_js(window, "document.querySelectorAll('.answer a')[0].click(); 1")
    assert wait_for(lambda: window.opened == ["https://example.com/guide"])


def test_the_page_cannot_navigate_away_or_load_anything_but_its_own_files(windows):
    window, _ = windows("edit_approved")
    ready(window)
    run_js(window, "location.href = 'https://example.com/'; 1")
    assert wait_for(lambda: "https://example.com/" in window.page.refused)
    assert window.page.url().toString() == "gearfifth-app://app/index.html"
    assert asset("../webstate.py") is None and asset("app.js") is not None
    # The content policy lets the page's script make no requests at all.
    policy = run_js(
        window,
        "document.querySelector('meta[http-equiv=Content-Security-Policy]').content",
    )
    assert "connect-src 'none'" in policy and "script-src 'self'" in policy
    assert "'unsafe-inline'" not in policy


def test_malformed_messages_from_the_page_are_refused(windows):
    window, clients = windows("edit_approved")
    ready(window)
    before = list(clients[-1].methods())
    for text in ("{", '{"type": "shell", "command": "ls"}', '{"type": "send", "text": 3}'):
        window._intent(text)
    assert len(window.refused) == 3 and clients[-1].methods() == before


def test_the_page_takes_every_message_kind_python_sends(windows):
    window, _ = windows("long_task")
    ready(window)
    for message in (
        {"type": "theme", "theme": "dark", "motion": "off"},
        {"type": "toast", "text": "Copied", "error": False},
        {"type": "draft", "text": "a draft"},
        {"type": "focus"},
        {"type": "gate", "id": 999, "ready": True, "early": True},
        {"type": "item", "op": "reset"},
    ):
        window.post(message)
    window._intent('{"type": "models"}')
    assert wait_for(lambda: run_js(window, "document.documentElement.dataset.theme") == "dark")
    assert run_js(window, "document.querySelector('.composer textarea').value") == "a draft"
    assert window.page.console == []


def test_a_question_takes_no_key_or_click_before_it_could_be_read(windows):
    window, clients = windows("edit_approved")
    card = start_task(window)
    assert run_js(window, "document.activeElement.classList.contains('question')")
    # One state, one phrase: the card and the step line say the same.
    assert "Waiting for your answer" in run_js(
        window, "document.querySelector('.question').textContent"
    )
    assert "Needs your answer" not in run_js(window, "document.body.textContent")
    # A key too early does not answer, says so, and starts the wait again.
    QTest.keyClick(proxy(window), Qt.Key.Key_Y)
    assert wait_for(lambda: run_js(window, "!!document.querySelector('.question .early')"))
    assert clients[-1].sent("approve") == []
    # A click on the disabled button does nothing either.
    click(window, ".question .btn.primary")
    QTest.qWait(50)
    assert clients[-1].sent("approve") == []
    assert armed(window, card)
    run_js(window, "document.querySelector('.question').focus(); 1")
    QTest.keyClick(proxy(window), Qt.Key.Key_Y)
    assert wait_for(lambda: clients[-1].sent("approve"))
    assert clients[-1].sent("approve")[0]["response"] == {"decision": "approve", "scope": "once"}


def test_a_click_counts_only_when_its_press_began_after_the_wait(windows):
    window, clients = windows("edit_approved")
    card = start_task(window)
    assert armed(window, card)
    click(window, ".question .btn.refuse")
    assert wait_for(lambda: clients[-1].sent("approve"))
    assert clients[-1].sent("approve")[0]["response"] == {"decision": "deny", "scope": "once"}


def test_a_key_held_since_before_the_question_never_answers_it(windows):
    window, clients = windows("edit_approved")
    card = start_task(window)
    QTest.keyPress(proxy(window), Qt.Key.Key_Y)
    assert armed(window, card)
    run_js(window, "document.querySelector('.question').focus(); 1")
    QTest.keyPress(proxy(window), Qt.Key.Key_Y)  # the system's repeat
    QTest.qWait(80)
    assert clients[-1].sent("approve") == []
    # An activation with no key or click of its own is refused while Y is held.
    window._intent(
        json.dumps({"type": "answer", "id": card.id, "choice": "once", "by": "activation"})
    )
    assert clients[-1].sent("approve") == []
    QTest.keyRelease(proxy(window), Qt.Key.Key_Y)
    assert armed(window, card)
    window._intent(
        json.dumps({"type": "answer", "id": card.id, "choice": "once", "by": "activation"})
    )
    assert wait_for(lambda: clients[-1].sent("approve"))


def test_time_while_the_window_is_hidden_does_not_count(windows):
    window, clients = windows("edit_approved")
    card = start_task(window)
    QTest.qWait(WAIT_MS // 3)
    window.hide()
    QTest.qWait(WAIT_MS)
    assert not window.gates[card.id].ready()
    window.show()
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", DeprecationWarning)
        QApplication.setActiveWindow(window)
    QTest.qWait(20)
    assert not window.gates[card.id].ready()
    assert armed(window, card)


def test_the_work_of_a_turn_is_one_line_that_opens(windows):
    window, clients = windows("long_task", size=(1440, 900))
    ready(window)
    text = "Make the parser handle blank lines and add tests for empty input"
    window._intent(json.dumps({"type": "send", "text": text}))
    for _ in range(3):
        assert wait_for(
            lambda: window.controller.approval is not None or not window.view.controls.busy
        )
        if window.controller.approval is None:
            break
        window.controller.answer(window.controller.approval, "once")
    assert wait_for(lambda: not window.view.controls.busy)
    script = "(document.querySelector('.work .line') || {}).textContent || ''"
    assert wait_for(lambda: run_js(window, script).startswith("Worked for"))
    assert "ran 1 command" in run_js(window, script)
    # Folded, the line keeps what was read and run; only the changes stay in view.
    shown = run_js(window, "document.querySelectorAll('.step-row').length")
    assert shown == run_js(window, "document.querySelectorAll('.change > .step-row').length")
    assert 0 < shown < 5
    # Opening the line redraws that item only; the rest of the page stays as it is.
    run_js(window, "document.querySelector('.user .bubble').dataset.kept = 'yes'; 1")
    run_js(window, "document.querySelector('.work .line').scrollIntoView({block: 'center'}); 1")
    QTest.qWait(50)
    click(window, ".work .line")
    assert wait_for(lambda: run_js(window, "document.querySelectorAll('.step-row').length") == 5)
    assert run_js(window, "document.querySelector('.user .bubble').dataset.kept") == "yes"
    code = run_js(window, "document.querySelector('.code .more-lines').textContent")
    assert code == "Show all 39 lines"
    assert run_js(window, "document.querySelectorAll('.code .line').length") == 24


def test_long_snippet_disclosure_preserves_full_code_wrap_and_keyboard_focus(windows):
    from gearfifth.app.view_model import AssistantMessage

    window, _ = windows("edit_approved")
    ready(window)
    text = "\n".join(f"value_{index} = {index}" for index in range(35))
    answer = window.view.add(AssistantMessage(text=f"```python\n{text}\n```\n\n```sh\npwd\n```"))
    header = ".code-disclosure"
    assert wait_for(
        lambda: run_js(window, "document.querySelectorAll('.code-disclosure').length === 1")
    )

    def activate(selector, key=Qt.Key.Key_Return):
        run_js(window, f"document.querySelector({json.dumps(selector)}).focus()")
        QTest.keyClick(proxy(window), key)

    activate(".code .more-lines")
    assert wait_for(
        lambda: run_js(window, "document.querySelector('.code pre code').childElementCount === 35")
    )
    activate(".code-head .chip-button")
    # Let WebEngine finish the wrap keypress before moving focus to the header.
    assert wait_for(
        lambda: run_js(
            window, "document.activeElement.matches('.code.wrap .chip-button[aria-pressed=true]')"
        )
    )
    activate(header, Qt.Key.Key_Space)
    assert wait_for(
        lambda: run_js(window, "document.querySelector('.code pre').offsetHeight === 0")
    )
    assert run_js(window, "document.activeElement.getAttribute('aria-expanded')") == "false"
    assert run_js(
        window, "document.querySelectorAll('.code')[1].querySelector('pre').offsetHeight > 0"
    )

    answer.text += "\n\nBoth checks passed."
    window.view.changed(answer)
    assert wait_for(
        lambda: run_js(
            window, "document.querySelector('.answer').innerText.includes('Both checks passed.')"
        )
    )
    assert run_js(window, "document.activeElement.matches('.code-disclosure[aria-expanded=false]')")
    QTest.keyClick(proxy(window), Qt.Key.Key_Return)
    assert wait_for(
        lambda: run_js(window, "document.querySelector('.code.wrap pre').offsetHeight > 0")
    )
    assert (
        run_js(window, "document.querySelector('.code .more-lines').textContent")
        == "Show fewer lines"
    )
    copy_answer = ".assistant-item .actions-bar [data-key=copy]"
    activate(copy_answer)
    assert wait_for(lambda: "value_34 = 34" in QApplication.clipboard().text())
    expanded = QApplication.clipboard().text()
    activate(header)
    assert wait_for(
        lambda: run_js(
            window, "document.activeElement.matches('.code-disclosure[aria-expanded=false]')"
        )
    )
    QApplication.clipboard().clear()
    activate(copy_answer)
    assert wait_for(lambda: QApplication.clipboard().text() == expanded)
    assert run_js(window, "document.querySelector('.code pre').offsetHeight === 0")
    activate(".code-head .chip-button:last-child")
    assert wait_for(lambda: QApplication.clipboard().text() == text)


def test_selected_shell_step_keeps_its_recorded_action_beside_its_result(windows):
    window, clients = windows("edit_approved")
    ready(window)
    client = clients[-1]
    for index, target in enumerate(("east", "west")):
        client.receive(
            {
                "event": {
                    "type": "tool_started",
                    "tool": "shell",
                    "call_id": target,
                    "summary": "Run: prepare\ncheck --area=" + target,
                }
            }
        )
        client.receive(
            {
                "event": {
                    "seq": 20 + index,
                    "kind": {
                        "type": "tool_finished",
                        "result": {
                            "call_id": target,
                            "status": "success",
                            "output": target.upper(),
                            "truncated": target == "west",
                        },
                    },
                }
            }
        )
    assert wait_for(lambda: len(window.view.steps()) == 2)
    if not run_js(window, "!!document.querySelector('.step-row')"):
        click(window, ".work .line")
    assert wait_for(lambda: run_js(window, "document.querySelectorAll('.step-row').length") == 2)
    step = window.controller.steps["west"]
    row = f'.step-row[data-step="{step.id}"]'
    run_js(window, f"document.querySelector({json.dumps(row)}).focus()")
    QTest.keyClick(proxy(window), Qt.Key.Key_Return)
    detail = row + " + .unfold .step-detail"

    def text():
        return run_js(window, f'document.querySelector({json.dumps(detail)})?.innerText || ""')

    assert wait_for(lambda: "--area=west" in text())
    assert "WEST" in text() and "east" not in text() and "capture was truncated" in text()
    assert run_js(window, "document.activeElement.dataset.step") == str(step.id)
    copy = detail + ' [aria-label="Copy the recorded action"]'
    run_js(window, f"document.querySelector({json.dumps(copy)}).focus()")
    QTest.keyClick(proxy(window), Qt.Key.Key_Return)
    assert wait_for(lambda: QApplication.clipboard().text() == "Run: prepare\ncheck --area=west")


def test_a_summary_during_a_task_is_a_quiet_line_where_it_happened(windows):
    from gearfifth.presentation import MID_TASK_SUMMARY

    window, clients = windows("edit_approved")
    ready(window)

    def event(kind, seq):
        clients[-1].receive({"event": {"v": 1, "seq": seq, "ts_ms": 1, "kind": kind}})

    event({"type": "assistant_delta", "text": "Reading the parts first."}, 1)
    text = [{"type": "text", "text": "Reading the parts first."}]
    event({"type": "assistant_message", "content": text}, 2)
    # A summary the person asked for (/compact) is told by its command's reply.
    event({"type": "conversation_compacted", "summary": "s", "by": "user", "usage": {}}, 3)
    event({"type": "model_retry", "attempt": 2, "of": 3, "reason": "HTTP 503"}, 4)
    summarized = {"type": "conversation_compacted", "summary": "s", "by": "system", "usage": {}}
    event({**summarized, "mid_task": True}, 5)
    event({"type": "assistant_delta", "text": "All parts are read."}, 6)
    event({"type": "turn_ended", "stop": "completed", "usage": {}}, 7)
    every = "[...document.querySelectorAll('.item.notice')]"
    notes = f"{every}.filter(n => n.textContent === {json.dumps(MID_TASK_SUMMARY)})"
    assert wait_for(lambda: run_js(window, f"{notes}.length") == 1)
    # Quiet, as the line that says a request is tried again.
    retry = f"{every}.find(n => n.textContent.startsWith('Retrying (2 of 3)'))"
    assert run_js(window, f"{notes}[0].className") == run_js(window, f"{retry}.className")
    assert "muted" in run_js(window, f"{notes}[0].className")
    # In the conversation where it happened: after the first reply, before the next.
    page = run_js(window, "document.querySelector('.column').innerText")
    assert (
        page.index("Reading the parts first.")
        < page.index(MID_TASK_SUMMARY)
        < page.index("All parts are read.")
    )


def test_a_process_that_opened_the_window_ends_cleanly(tmp_path):
    """The page and its profile are freed in order: a process that showed the window
    and closed it exits with status 0, not a crash at shutdown."""
    import subprocess
    import sys

    script = tmp_path / "window.py"
    script.write_text(
        "import os, sys\n"
        "os.environ['QT_QPA_PLATFORM'] = 'offscreen'\n"
        f"sys.path.insert(0, {os.path.dirname(__file__)!r})\n"
        "from app_qt import dispose, wait_for, web_window\n"
        "for number in range(2):\n"
        f"    window, _ = web_window('edit_approved', settings_path={str(tmp_path)!r} + f'/{{number}}.json')\n"
        "    window.start()\n"
        "    wait_for(lambda: window.view.controls.ready)\n"
        "    dispose(window)\n"
    )
    environment = {**os.environ, "QT_QPA_PLATFORM": "offscreen", "HOME": str(tmp_path)}
    done = subprocess.run(
        [sys.executable, str(script)], env=environment, capture_output=True, timeout=120
    )
    assert done.returncode == 0, done.stderr.decode(errors="replace")[-2000:]
    assert b"still not deleted" not in done.stderr


def test_the_palette_finds_and_runs_actions_and_commands(windows):
    window, clients = windows("long_task")
    ready(window)
    window.show_panel("palette")
    assert wait_for(lambda: run_js(window, "!!document.querySelector('.palette input')"))
    run_js(window, "document.querySelector('.palette input').focus(); 1")
    QTest.keyClicks(proxy(window), "changed files")
    script = "document.querySelector('.palette input').value"
    assert wait_for(lambda: run_js(window, script) == "changed files")
    assert run_js(
        window, "document.querySelector('.palette .entry.active .title').textContent"
    ) == ("Show the changed files")
    QTest.keyClick(proxy(window), Qt.Key.Key_Return)
    assert wait_for(lambda: window.view.work.open and window.view.work.view == "changes")
    assert {"view": "changes"} in clients[-1].sent("inspect")
    assert wait_for(lambda: run_js(window, "!!document.getElementById('work')"))


def test_the_palette_lists_each_action_once_and_neither_list_offers_connect(windows):
    window, _ = windows("edit_approved")
    ready(window)
    window.show_panel("palette")
    assert wait_for(lambda: run_js(window, "!!document.querySelector('.palette .entry .title')"))
    titles = run_js(
        window,
        "[...document.querySelectorAll('.palette .entry .title')]"
        ".map((title) => title.textContent).join('|')",
    ).split("|")
    assert len(titles) == len(set(titles)), titles
    # A command that has a plainly named row of its own is not listed again; /connect
    # needs the full-screen terminal.
    for name in ["/ask", "/auto", "/sandbox", "/mode", "/plan", "/strict", "/model", "/undo"]:
        assert name not in titles, name
    assert "/jobs" not in titles and "/connect" not in titles
    for title in [
        "Permissions: Ask",
        "Permissions: Sandbox",
        "Mode: Plan",
        "Turn strict checks on",
        "Choose a model…",
        "Undo the last task",
        "Show background commands",
        "/docs",
        "/review",
    ]:
        assert title in titles, title
    QTest.keyClick(proxy(window), Qt.Key.Key_Escape)
    assert wait_for(lambda: not run_js(window, "!!document.querySelector('.palette')"))
    typed(window, "/co")
    script = (
        "Array.from(document.querySelectorAll('#slash .name')).map(n => n.textContent).join(',')"
    )
    assert wait_for(lambda: "/compact" in run_js(window, script).split(","))
    assert "/connect" not in run_js(window, script).split(",")


def test_a_question_answers_as_the_terminal_does_and_d_shows_the_details(windows):
    window, clients = windows("edit_approved")
    card = start_task(window)
    assert armed(window, card)
    words = run_js(
        window,
        "[...document.querySelectorAll('.question .answers .btn')]"
        ".map((b) => b.firstChild.textContent + ' ' + b.querySelector('.key').textContent)"
        ".join('|')",
    )
    assert words.split("|") == ["Yes Y", "Yes, for this session S", "No N"]
    run_js(window, "document.querySelector('.question').focus(); 1")
    QTest.keyClick(proxy(window), Qt.Key.Key_D)
    assert wait_for(lambda: run_js(window, "!!document.querySelector('.question .details')"))
    QTest.keyClick(proxy(window), Qt.Key.Key_D)
    assert wait_for(lambda: not run_js(window, "!!document.querySelector('.question .details')"))
    assert clients[-1].sent("approve") == []
    # The card drawn again takes an answer after the usual wait, as after a click on
    # "Show the full details".
    assert armed(window, card)
    QTest.keyClick(proxy(window), Qt.Key.Key_N)
    assert wait_for(lambda: clients[-1].sent("approve"))
    assert clients[-1].sent("approve")[0]["response"] == {"decision": "deny", "scope": "once"}


def test_the_shortcut_list_names_where_keys_apply_and_lists_each_action_once(windows):
    window, _ = windows("edit_approved")
    ready(window)
    window.show_panel("shortcuts")
    assert wait_for(lambda: run_js(window, "!!document.querySelector('.shortcut-grid')"))
    groups = run_js(
        window,
        "[...document.querySelectorAll('.shortcut-grid .settings-group')]"
        ".map((g) => g.textContent).join('|')",
    ).split("|")
    assert groups == ["Messages", "In a question", "In a diff", "In Activity", "Window"]
    rows = run_js(
        window,
        "[...document.querySelectorAll('.shortcut-grid .shortcut')]"
        ".map((r) => r.firstChild.textContent).join('|')",
    ).split("|")
    assert len(rows) == len(set(rows)), rows
    assert "Stop the task" in rows and "Stop" not in rows
    assert ["Yes", "Yes, for this session", "No"] == rows[rows.index("Yes") :][:3]


def test_the_slash_menu_lists_commands_and_tab_completes(windows):
    window, _ = windows("edit_approved")
    ready(window)
    typed(window, "/mo")
    script = (
        "Array.from(document.querySelectorAll('#slash .name')).map(n => n.textContent).join(',')"
    )
    assert wait_for(lambda: run_js(window, script).startswith("/mode,/model"))
    QTest.keyClick(proxy(window), Qt.Key.Key_Down)
    QTest.keyClick(proxy(window), Qt.Key.Key_Tab)
    assert wait_for(
        lambda: run_js(window, "document.querySelector('.composer textarea').value") == "/model "
    )
    assert run_js(window, "!!document.getElementById('slash')") is False


def test_up_brings_back_earlier_inputs(windows):
    window, clients = windows("edit_approved")
    ready(window)
    window.controller.history.add("an earlier message")
    run_js(window, "document.querySelector('.composer textarea').focus(); 1")
    QTest.keyClick(proxy(window), Qt.Key.Key_Up)
    assert wait_for(
        lambda: (
            run_js(window, "document.querySelector('.composer textarea').value")
            == "an earlier message"
        )
    )


def chooser_menu(long_name):
    names = {
        "vllm": [f"coder-{n}b" for n in range(1, 8)],
        "lmstudio": [f"model-{n}" for n in range(1, 7)],
        "ollama": [f"local-{n}:latest" for n in range(1, 7)],
    }
    groups = [
        {
            "name": "openrouter",
            "label": "OpenRouter",
            "state": "listed",
            "rows": [
                {
                    "reference": long_name,
                    "model": long_name,
                    "in_use": True,
                    "context_window": 131072,
                }
            ],
        }
    ]
    for name, models in names.items():
        groups.append(
            {
                "name": name,
                "label": name,
                "address": "http://127.0.0.1:8000/v1",
                "state": "listed",
                "rows": [{"reference": f"{name}/{model}", "model": model} for model in models],
            }
        )
    return {"current": long_name, "groups": groups, "filling": False}


def test_the_model_chooser_takes_long_names_and_many_models(windows):
    from gearfifth.app.picker import menu_view

    window, clients = windows("servers")
    ready(window)
    long_name = "openrouter/meta-llama/llama-3.3-70b-instruct-turbo-free-preview"
    window.view.status.model = long_name
    window.view.set_status()
    window.view.set_models(open=True, loading=False, menu=menu_view(chooser_menu(long_name)))
    assert wait_for(
        lambda: run_js(window, "document.querySelectorAll('#models .entry').length") == 20
    )
    groups = run_js(window, "Array.from(document.querySelectorAll('#models .group')).length")
    assert groups == 4
    # No row is wider than the chooser: a long name ends in an ellipsis.
    assert run_js(
        window,
        "Array.from(document.querySelectorAll('#models .entry')).every("
        "e => e.scrollWidth <= e.clientWidth + 1)",
    )
    assert run_js(window, "document.querySelector('.composer .chip.model').offsetWidth") <= 290
    QTest.keyClicks(proxy(window), "local-3")
    QTest.keyClick(proxy(window), Qt.Key.Key_Return)
    assert wait_for(lambda: {"text": "/model ollama/local-3:latest"} in clients[-1].sent("command"))


def test_the_model_chooser_shows_the_runtime_s_list(windows):
    window, clients = windows("servers")
    ready(window)
    window._intent('{"type": "models"}')
    assert wait_for(lambda: not window.view.models.loading and window.view.models.menu)
    text = "document.getElementById('models').textContent"
    assert wait_for(lambda: "qwen3:8b" in run_js(window, text))
    shown = run_js(window, text)
    assert "is installed but not running" in shown and "llama-server" in shown
    assert "on the CPU" in shown and "not set up yet" in shown
    assert "subagent" in shown and "reviewer" in shown
    assert "office" in shown and "could not list models" in shown


def test_settings_change_the_look_and_are_saved_in_the_apps_own_file(windows, tmp_path):
    path = tmp_path / "home/.gearfifth/app.json"
    window, _ = windows("edit_approved", settings_path=path, theme=None)
    ready(window)
    window.show_panel("settings")
    assert wait_for(lambda: run_js(window, "!!document.querySelector('.settings')"))
    window._intent(json.dumps({"type": "setting", "name": "appearance", "text": "dark"}))
    assert wait_for(lambda: run_js(window, "document.documentElement.dataset.theme") == "dark")
    # One size control: Zoom. Text size is gone, and a request for it is refused.
    panel = run_js(window, "document.querySelector('.settings').textContent")
    assert "Zoom" in panel and "Text size" not in panel
    window._intent(json.dumps({"type": "setting", "name": "text_size", "text": "large"}))
    assert window.refused and "text_size" in window.refused[-1]
    window._intent(json.dumps({"type": "setting", "name": "default_mode", "text": "plan"}))
    window._intent(json.dumps({"type": "setting", "name": "default_approval", "text": "auto"}))
    saved = json.loads(path.read_text())
    assert (saved["appearance"], saved["default_mode"]) == ("dark", "plan")
    assert "text_size" not in saved
    assert saved["default_approval"] == "auto" and "default_auto" not in saved
    assert window.controller.defaults == {"mode": "plan", "approval": "auto"}
    window._intent(json.dumps({"type": "setting", "name": "default_approval", "text": "sandbox"}))
    assert window.controller.defaults == {"mode": "plan", "sandbox": "workspace"}


def test_the_sidebar_and_the_work_panel_are_remembered(windows, tmp_path):
    path = tmp_path / "state.json"
    window, _ = windows("long_task", settings_path=path)
    ready(window)
    window.show_panel("sidebar")
    assert wait_for(
        lambda: run_js(window, "document.getElementById('app').classList.contains('no-sidebar')")
    )
    window._intent('{"type": "work", "view": "changes"}')
    assert wait_for(lambda: run_js(window, "!!document.querySelector('#work-tab-changes.on')"))
    window.show_panel("shortcuts")
    assert wait_for(lambda: run_js(window, "document.querySelectorAll('.shortcut').length") > 15)
    saved = json.loads(path.read_text())
    assert saved["sidebar_open"] is False
    assert saved["work_view"] == "changes" and "work_open" not in saved


@pytest.mark.parametrize(("entry", "width"), [("button", 1728), ("F4", 840)])
def test_timelines_opens_from_a_draft_and_returns_to_its_selection(windows, entry, width):
    window, clients = windows("edit_approved", size=(width, 900))
    ready(window)
    client = clients[-1]
    client.silent = True
    button = "#topbar button[data-key=timelines]"
    trigger = f"document.querySelector('{button}')"
    assert run_js(window, f"{trigger}.innerText") == "Timelines"
    assert run_js(window, f"{trigger}.getAttribute('aria-expanded')") == "false"
    typed(window, "Keep draft A")
    QTest.keyClick(proxy(window), Qt.Key.Key_Left, Qt.KeyboardModifier.ShiftModifier)

    if entry == "button":
        click(window, button)
    else:
        QTest.keyClick(proxy(window), Qt.Key.Key_F4)
    assert wait_for(
        lambda: run_js(window, "document.activeElement.dataset.timelineAction") == "checkpoints"
    )
    assert run_js(window, f"{trigger}.getAttribute('aria-expanded')") == "true"
    assert any(request["action"] == "graph" for request in client.sent("timelines"))
    assert window.view.draft == "Keep draft A"

    if entry == "button":
        click(window, button)
    else:
        QTest.keyClick(proxy(window), Qt.Key.Key_Escape)
    assert wait_for(lambda: not window.view.work.open and active(window) == "Message")
    assert run_js(window, f"{trigger}.getAttribute('aria-expanded')") == "false"
    QTest.keyClicks(proxy(window), "B")
    assert wait_for(lambda: window.view.draft == "Keep draft B")
    assert client.sent("send") == [] and client.sent("cancel") == []


def test_the_title_bar_stays_standard_where_merging_is_off_or_unavailable(windows, monkeypatch):
    from gearfifth.app.settings import TITLE_BAR_ENV

    window, _ = windows("edit_approved")
    ready(window)
    # Offscreen (and anywhere but macOS) there is nothing to merge: no room is kept.
    assert window.merged is False and window.title_inset() == [0, 0]
    assert TITLE_BAR_ENV == "GEARFIFTH_APP_TITLE_BAR"
    monkeypatch.setattr("gearfifth.app.webapp.sys.platform", "darwin")
    monkeypatch.setattr(
        "gearfifth.app.webapp.QGuiApplication.platformName", staticmethod(lambda: "cocoa")
    )
    monkeypatch.setenv(TITLE_BAR_ENV, "standard")
    assert window._merge_title_bar() is False
    monkeypatch.delenv(TITLE_BAR_ENV)

    def refuse(*_args):
        raise RuntimeError("no such window flag here")

    monkeypatch.setattr(window, "setWindowFlag", refuse)
    assert window._merge_title_bar() is False


def test_a_quick_second_press_never_answers_strict_modes_second_question(windows):
    window, clients = windows("edit_approved")
    card = start_task(window)
    assert armed(window, card)
    run_js(window, "document.querySelector('.question').focus(); 1")
    QTest.keyClick(proxy(window), Qt.Key.Key_Y)
    assert wait_for(lambda: len(clients[-1].sent("approve")) == 1)
    action = {"call": {"id": "c9", "name": "shell", "arguments": {"command": "rm -rf build"}}}
    clients[-1].receive(
        {
            "approval": {
                "id": "second",
                "request_id": "second",
                "action": {**action, "summary": "Run: rm -rf build", "effects": ["execute"]},
                "scopes": ["once"],
                "confirm": True,
                "reason": "Are you sure? rm -rf build deletes files, and Gear Fifth cannot undo it.",
                "classification": {"label": "destructive", "reason": "deletes files: rm -rf build"},
            }
        }
    )
    assert wait_for(lambda: window.controller.approval is not None)
    second = window.controller.approval
    # The double press: a second Y right after the first never answers the second one.
    QTest.keyClick(proxy(window), Qt.Key.Key_Y)
    QTest.qWait(80)
    assert len(clients[-1].sent("approve")) == 1
    assert wait_for(lambda: run_js(window, "!!document.querySelector('.question.confirm')"))
    assert "cannot undo it" in run_js(window, "document.querySelector('.consequence').textContent")
    assert armed(window, second)
    run_js(window, "document.querySelector('.question').focus(); 1")
    QTest.keyClick(proxy(window), Qt.Key.Key_N)
    assert wait_for(lambda: len(clients[-1].sent("approve")) == 2)
    assert clients[-1].sent("approve")[-1]["response"]["decision"] == "deny"


@pytest.mark.parametrize(
    "action,words",
    [
        ({"call": {"id": "c9", "name": "shell", "arguments": {"command": "rm x"}}}, "Yes, run it"),
        (
            {
                "call": {"id": "c9", "name": "edit", "arguments": {"path": "value.txt"}},
                "targets": [{"path": "value.txt", "access": "write"}],
            },
            "Yes, change it",
        ),
    ],
    ids=["command", "change"],
)
def test_the_second_question_says_what_yes_does_as_the_terminal_does(windows, action, words):
    window, clients = windows("edit_approved")
    card = start_task(window)
    assert armed(window, card)
    window.controller.answer(card, "once")
    assert wait_for(lambda: len(clients[-1].sent("approve")) == 1)
    clients[-1].receive(
        {
            "approval": {
                "id": "second",
                "request_id": "second",
                "action": {**action, "summary": "x", "effects": ["write"]},
                "scopes": ["once"],
                "confirm": True,
                "reason": "Are you sure? Gear Fifth cannot undo it.",
            }
        }
    )
    assert wait_for(lambda: run_js(window, "!!document.querySelector('.question.confirm')"))
    labels = run_js(
        window,
        "[...document.querySelectorAll('.question.confirm .answers .btn')]"
        ".map((b) => b.firstChild.textContent).join('|')",
    )
    assert labels.split("|") == [words, "No"]


def box(window, selector):
    text = run_js(
        window,
        f"(() => {{ const r = document.querySelector({json.dumps(selector)})"
        ".getBoundingClientRect(); return r.left + ',' + r.width; })()",
    )
    left, width = (float(part) for part in str(text).split(","))
    return left, width


def edges(window, selector):
    """The left and right edge of the first element ``selector`` finds."""
    left, width = box(window, selector)
    return left, left + width


# The owner's screen and the usual smaller windows.
WIDTHS = [(1728, 1117), (1440, 900), (1280, 800), (1024, 700)]


SIDEBAR = 301  # The full column folds to a 54-point toolbar.
COLUMN = 760  # the conversation's column at the Normal size
SIDE = 48  # the least space on each side of the column


def column_for(pane, scale=1.0):
    return min(COLUMN * scale, pane - 2 * SIDE)


def centred_in(window, selector, left, right):
    """``selector`` is centred between ``left`` and ``right`` with the column's width."""
    edge = edges(window, selector)
    assert edge[0] - left == pytest.approx(right - edge[1], abs=1.5)
    return edge


@pytest.mark.parametrize("size", [*WIDTHS, (1920, 1080), (2560, 1440)])
def test_the_conversation_is_one_centred_column_with_the_box_at_the_bottom(windows, tmp_path, size):
    path = tmp_path / "column.json"
    path.write_text(json.dumps({}))
    window, _ = windows("edit_approved", size=size, settings_path=path)
    ready(window)
    width, height = size
    factor = 1.0
    assert edges(window, "#sidebar") == pytest.approx((0, SIDEBAR), abs=1)
    assert edges(window, "#sidebar .rail") == pytest.approx((0, SIDEBAR), abs=1)
    assert edges(window, "#main") == pytest.approx((SIDEBAR, width), abs=1)
    # The first task and its workspace sit just above the box in its usual position.
    assert wait_for(lambda: box(window, "#dock .composer")[1] > 0)
    composer = centred_in(window, "#dock .composer", SIDEBAR, width)
    assert composer[1] - composer[0] == pytest.approx(column_for(width - SIDEBAR, factor), abs=1)
    top, bottom = rect(window, "#dock .composer")[1::2]
    assert bottom == pytest.approx(height - 16, abs=1) and bottom - top == pytest.approx(102, abs=1)
    # The strip over the box has the box's own edges.
    strip = edges(window, "#dock .where")
    assert strip == pytest.approx(composer, abs=1)
    assert "project" in run_js(window, "document.querySelector('#dock .where .place').textContent")
    assert 0 < rect(window, ".composer textarea")[1] - rect(window, "#start .greeting")[3] < 100
    assert run_js(window, "!document.querySelector('#start .starter, #start .recent')")
    # A conversation: the column and the box keep the same edges.
    window._intent('{"type": "send", "text": "Change value.txt to new"}')
    assert wait_for(lambda: run_js(window, "!!document.querySelector('.user-item')"))
    QTest.qWait(100)
    assert edges(window, ".column") == pytest.approx(composer, abs=1)
    assert edges(window, "#dock .composer") == pytest.approx(composer, abs=1)
    assert not window.view.work.open and run_js(window, "!document.getElementById('work')")


@pytest.mark.parametrize("size", WIDTHS)
def test_the_open_panel_takes_the_right_and_the_column_centres_in_the_rest(windows, size):
    window, _ = windows("long_task", size=size)
    ready(window)
    window._intent('{"type": "send", "text": "x"}')
    assert wait_for(lambda: run_js(window, "!!document.querySelector('.user-item')"))
    window._intent('{"type": "work", "view": "changes"}')
    assert wait_for(lambda: run_js(window, "!!document.querySelector('#work-tab-changes.on')"))
    QTest.qWait(250)  # the panel's entrance
    width = size[0]
    panel = edges(window, "#work")
    sidebar = edges(window, "#sidebar")[1]
    assert panel[1] == pytest.approx(width, abs=1)
    if width >= 54 + 640 + 360:
        # Side by side: the column centres between the sidebar and the panel.
        column = centred_in(window, ".column", sidebar, panel[0])
        assert edges(window, "#dock .composer") == pytest.approx(column, abs=1)
        assert column[1] - column[0] == pytest.approx(column_for(panel[0] - sidebar), abs=1)
        assert panel[1] - panel[0] >= 360 and panel[0] - sidebar >= 640
        if width == 1728:
            assert panel[1] - panel[0] == pytest.approx(523, abs=1)
        assert sidebar == (SIDEBAR if width - SIDEBAR >= 1000 else 54)
    else:
        # Too narrow for both: the list folds into the rail and the panel lies over the
        # conversation, which keeps its place.
        assert sidebar == 54
        assert run_js(window, "getComputedStyle(document.getElementById('work')).position") == (
            "fixed"
        )
        centred_in(window, ".column", sidebar, width)
    window._intent('{"type": "work_close"}')
    assert wait_for(lambda: run_js(window, "!document.getElementById('work')"))
    QTest.qWait(300)  # the column's glide to its new centre
    assert edges(window, "#sidebar")[1] == SIDEBAR
    centred_in(window, ".column", SIDEBAR, width)


@pytest.mark.parametrize("size", WIDTHS)
@pytest.mark.parametrize("panel", [False, True])
def test_a_hidden_sidebar_is_gone_and_comes_back_from_the_top_left(windows, tmp_path, size, panel):
    path = tmp_path / "sidebar.json"
    window, _ = windows("long_task", size=size, settings_path=path)
    ready(window)
    window._intent('{"type": "send", "text": "x"}')
    assert wait_for(lambda: run_js(window, "!!document.querySelector('.user-item')"))
    if panel:
        window._intent('{"type": "work", "view": "changes"}')
        assert wait_for(lambda: run_js(window, "!!document.querySelector('#work-tab-changes.on')"))
    click(window, "#sidebar .rail .hide")
    assert wait_for(lambda: box(window, "#sidebar")[1] == 0)
    QTest.qWait(250)
    # Nothing of it takes room, clicks or the keyboard.
    script = (
        "[...document.querySelectorAll('#sidebar button, #sidebar input')]"
        ".every(node => node.offsetParent === null)"
    )
    assert run_js(window, script)
    width = size[0]
    assert edges(window, "#main")[0] == pytest.approx(0, abs=1)
    right = edges(window, "#work")[0] if panel and width >= 1000 else width
    centred_in(window, ".column", 0, right)
    # The control that brings it back is the first thing at the top left, and has
    # the focus that the hide button had.
    toggle = edges(window, "#topbar .icon-button")
    assert toggle[0] < 20
    assert "sidebar" in run_js(window, "document.activeElement.getAttribute('aria-label') || ''")
    assert json.loads(path.read_text())["sidebar_open"] is False
    assert run_js(window, "!document.getElementById('app').classList.contains('folded')")
    click(window, "#topbar .icon-button")
    assert wait_for(lambda: box(window, "#sidebar")[1] > 0)


def changed_files(window, client):
    """The stand-in runtime answers a reading of the changes with one changed file."""
    diff = "--- a/value.txt\n+++ b/value.txt\n@@ -1 +1 @@\n-old\n+new\n"
    default = client._default

    def answer(identifier, method):
        last = client.requests[-1][2]
        if method == "inspect" and last.get("view") == "changes":
            data = {"files": [{"path": "value.txt", "state": "changed", "diff": diff}]}
            return {"id": identifier, "result": {"view": "changes", "data": data}}
        if method == "inspect" and last.get("view") == "plan":
            return {"id": identifier, "result": {"view": "plan", "data": {"steps": []}}}
        return default(identifier, method)

    client._default = answer


def test_the_panel_stays_closed_and_its_button_says_when_there_are_changes(windows, tmp_path):
    path = tmp_path / "saved.json"
    path.write_text(json.dumps({"work_view": "changes"}))
    window, clients = windows("edit_approved", size=(1728, 1117), settings_path=path)
    ready(window)
    QTest.qWait(300)
    assert not window.view.work.open
    assert run_js(window, "!document.getElementById('work')")
    changed_files(window, clients[-1])
    window._intent('{"type": "send", "text": "Change value.txt to new"}')
    assert wait_for(lambda: window.controller.approval is not None)
    window.controller.answer(window.controller.approval, "once")
    assert wait_for(lambda: window.view.work.changes)
    assert wait_for(lambda: run_js(window, "!!document.querySelector('.icon-button.has-work')"))
    QTest.qWait(300)
    assert not window.view.work.open
    click(window, ".icon-button.has-work")
    assert wait_for(lambda: run_js(window, "!!document.querySelector('#work .file')"))
    # A new session starts without it and without the mark.
    window._intent('{"type": "work_close"}')
    window.controller.new()
    assert not window.view.work.open
    assert wait_for(lambda: run_js(window, "!document.querySelector('.icon-button.has-work')"))
    assert run_js(window, "!document.getElementById('work')")


def test_the_divider_is_dragged_and_kept(windows, tmp_path):
    path = tmp_path / "divider.json"
    window, _ = windows("long_task", size=(1728, 1117), settings_path=path)
    ready(window)
    window._intent('{"type": "work", "view": "changes"}')
    assert wait_for(lambda: run_js(window, "!!document.querySelector('#work .resize')"))
    QTest.qWait(250)
    assert box(window, "#work")[1] == pytest.approx(523, abs=1)
    handle = centre(window, "#work .resize")
    target = QPoint(handle.x() - 120, handle.y())
    QTest.mousePress(proxy(window), Qt.MouseButton.LeftButton, pos=handle)
    for step in range(1, 7):
        QTest.mouseMove(proxy(window), QPoint(handle.x() - 20 * step, handle.y()))
        QTest.qWait(20)
    QTest.mouseRelease(proxy(window), Qt.MouseButton.LeftButton, pos=target)
    assert wait_for(lambda: json.loads(path.read_text()).get("work_width") == 643)
    assert box(window, "#work")[1] == pytest.approx(643, abs=1)
    again, _ = windows("long_task", size=(1728, 1117), settings_path=path)
    ready(again)
    again._intent('{"type": "work", "view": "changes"}')
    assert wait_for(lambda: run_js(again, "!!document.querySelector('#work-tab-changes.on')"))
    QTest.qWait(250)
    assert box(again, "#work")[1] == pytest.approx(643, abs=1)
    # Narrower windows keep the conversation's minimum (here beside the rail); the
    # kept width comes back.
    again.resize(1280, 800)
    assert wait_for(lambda: abs(box(again, "#work")[1] - (1280 - 54 - 640)) <= 1)
    again.resize(1728, 1117)
    assert wait_for(lambda: abs(box(again, "#work")[1] - 643) <= 1)
    # A double click goes back to the usual width, which is kept too.
    # (The offscreen platform does not pass a double click on; the page's own event.)
    run_js(
        again,
        "document.querySelector('#work .resize')"
        ".dispatchEvent(new MouseEvent('dblclick', {bubbles: true})); 1",
    )
    assert wait_for(lambda: json.loads(path.read_text()).get("work_width") == 0)
    assert wait_for(lambda: abs(box(again, "#work")[1] - 523) <= 1)


def test_files_dragged_onto_the_window_are_attached_or_refused_with_a_cue(windows, tmp_path):
    from PySide6.QtCore import QMimeData, QPointF, QUrl
    from PySide6.QtGui import QDragEnterEvent, QDragLeaveEvent, QDropEvent

    window, _ = windows("edit_approved")
    ready(window)
    (tmp_path / "parser.py").write_text("x")
    window.controller.workspace = tmp_path
    target = proxy(window)

    def mime(*paths):
        data = QMimeData()
        data.setUrls([QUrl.fromLocalFile(str(path)) for path in paths])
        return data

    point = QPointF(400, 400)
    actions = Qt.DropAction.CopyAction
    buttons, keys = Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier
    files = mime(tmp_path / "parser.py")
    QApplication.sendEvent(target, QDragEnterEvent(point, actions, files, buttons, keys))
    assert wait_for(
        lambda: run_js(window, "!!document.querySelector('.composer .drop-cue:not(.no)')")
    )
    assert "parser.py" in run_js(window, "document.querySelector('.drop-cue').textContent")
    QApplication.sendEvent(target, QDropEvent(point, actions, files, buttons, keys))
    script = "document.querySelector('.composer textarea').value"
    assert wait_for(lambda: run_js(window, script) == "@parser.py ")
    assert run_js(window, "!document.querySelector('.drop-cue')")
    folder = mime(tmp_path)
    QApplication.sendEvent(target, QDragEnterEvent(point, actions, folder, buttons, keys))
    assert wait_for(lambda: run_js(window, "!!document.querySelector('.composer .drop-cue.no')"))
    QApplication.sendEvent(target, QDragLeaveEvent())
    assert wait_for(lambda: run_js(window, "!document.querySelector('.drop-cue')"))
    assert window.page.url().toString() == "gearfifth-app://app/index.html"


def test_changed_files_open_in_the_editor_only_inside_the_folder(windows, tmp_path):
    window, _ = windows("edit_approved")
    ready(window)
    (tmp_path / "parser.py").write_text("x")
    window.controller.workspace = tmp_path
    window.open_url = lambda url: window.opened.append(url.toString()) or True
    window._intent(json.dumps({"type": "open_file", "path": "parser.py"}))
    window._intent(json.dumps({"type": "open_file", "path": "parser.py", "reveal": True}))
    window._intent(json.dumps({"type": "open_file", "path": "../outside.txt"}))
    assert window.opened == [(tmp_path / "parser.py").as_uri(), tmp_path.as_uri()]
    assert any(m.get("error") for m in window.sent if m.get("type") == "toast")


def test_right_click_menus_and_tooltips_name_what_a_control_does(windows):
    window, _ = windows("edit_approved", size=(1440, 900))
    ready(window)
    window._intent('{"type": "send", "text": "Change value.txt to new"}')
    assert wait_for(lambda: window.controller.approval is not None)
    window.controller.answer(window.controller.approval, "once")
    assert wait_for(lambda: not window.view.controls.busy)
    assert wait_for(lambda: run_js(window, "!!document.querySelector('.assistant-item .answer p')"))
    run_js(
        window,
        "(() => { const n = document.querySelector('.assistant-item .answer p');"
        " const r = n.getBoundingClientRect();"
        " n.dispatchEvent(new MouseEvent('contextmenu', {bubbles: true, cancelable: true,"
        " clientX: r.left + 10, clientY: r.top + 5})); return 1; })()",
    )
    titles = (
        "Array.from(document.querySelectorAll('.menu .entry .title'))"
        ".map(t => t.textContent).join('|')"
    )
    assert wait_for(lambda: run_js(window, titles) == "Copy the answer|Copy as Markdown")
    QTest.keyClick(proxy(window), Qt.Key.Key_Down)
    QTest.keyClick(proxy(window), Qt.Key.Key_Return)
    assert wait_for(lambda: any(m.get("type") == "toast" for m in window.sent[-3:]))
    assert run_js(window, "!document.querySelector('.menu:not(.leaving)')")
    tips = run_js(
        window,
        "Array.from(document.querySelectorAll('#topbar .icon-button'))"
        ".map(b => b.dataset.tip + '|' + (b.dataset.keys || '')).join('\\n')",
    ).split("\n")
    assert "Commands and actions|Ctrl+K" in tips or "Commands and actions|⌘K" in tips
    assert all(tip.split("|")[0] for tip in tips)
    assert window.page.console == []


def test_the_docs_offer_and_sources_are_drawn_from_the_runtime_s_fields(windows):
    window, clients = windows("edit_approved")
    ready(window)
    preview = {
        "indexed": False,
        "folder": "~/Manuals",
        "intro": ["Docs mode answers from the documents in ~/Manuals, with sources.", "Read only."],
        "found_line": "Found 2 documents (1 KB): 1 Markdown, 1 text.",
        "question": "Make a private index in ~/.gearfifth/docs (about 66 KB)?",
        "choices": [{"answer": "yes", "label": "yes"}, {"answer": "no", "label": "no"}],
    }
    clients[-1].steps.append(
        {
            "request": {"method": "docs", "params": {"action": "preview"}},
            "packets": [{"id": "$self", "result": preview}],
            "used": False,
        }
    )
    # The mode menu and the command palette offer no way into docs mode; /docs does.
    window.show_panel("palette")
    assert wait_for(lambda: run_js(window, "!!document.querySelector('.palette .entry .title')"))
    titles = run_js(
        window,
        "[...document.querySelectorAll('.palette .entry .title')]"
        ".map((title) => title.textContent).join('|')",
    )
    assert "Mode: Plan" in titles and "Mode: Docs" not in titles, titles
    QTest.keyClick(proxy(window), Qt.Key.Key_Escape)
    assert wait_for(lambda: not run_js(window, "!!document.querySelector('.palette')"))
    click(window, ".chip.mode")
    assert wait_for(lambda: run_js(window, "!!document.querySelector('.menu')"))
    menu = run_js(window, "document.querySelector('.menu').textContent")
    assert "Plan" in menu and "Docs" not in menu, menu
    QTest.keyClick(proxy(window), Qt.Key.Key_Escape)
    assert wait_for(lambda: run_js(window, "!document.querySelector('.menu:not(.leaving)')"))
    window._intent('{"type": "send", "text": "/docs"}')
    text = "(document.querySelector('.docs-offer') || {}).textContent || ''"
    assert wait_for(lambda: "Make a private index" in run_js(window, text))
    assert "Found 2 documents" in run_js(window, text)
    window._intent('{"type": "docs", "answer": "no"}')
    assert wait_for(lambda: "nothing was saved" in run_js(window, text))
    assert window.refused == []


def test_the_leave_button_in_docs_mode_goes_back_as_docs_off_does(windows):
    window, clients = windows("edit_approved")
    ready(window)
    clients[-1].steps.append(
        {
            "request": {"method": "docs", "params": {"action": "off"}},
            "packets": [{"id": "$self", "result": {"mode": "plan", "busy": False}}],
            "used": False,
        }
    )
    window.view.set_status(mode="docs")
    label = "document.querySelector('.composer .chip.back').textContent"
    assert wait_for(lambda: run_js(window, label) == "Leave docs mode")
    click(window, ".composer .chip.back")
    assert wait_for(lambda: window.view.status.mode == "plan")
    assert clients[-1].sent("docs") == [{"action": "off"}] and not clients[-1].sent("mode")
    assert window.refused == []


def active(window):
    return run_js(
        window,
        "(() => { const a = document.activeElement; return (a.getAttribute('aria-label') ||"
        " a.className || a.tagName); })()",
    )


def test_the_view_follows_a_fast_reply_until_the_person_scrolls_up(windows):
    from gearfifth.app.view_model import AssistantMessage

    window, _ = windows("edit_approved", size=(1440, 900))
    ready(window)
    answer = window.view.add(AssistantMessage(text="", streaming=True))
    paragraph = "A line of the reply that keeps coming. " * 12 + "\n\n"
    gap = "(() => { const t = document.getElementById('thread');"
    gap += " return t.scrollHeight - t.scrollTop - t.clientHeight; })()"
    for _ in range(30):  # large pieces, quickly: the page's own scrolling keeps up
        answer.text += paragraph
        window.view.changed(answer)
        QTest.qWait(30)
    QTest.qWait(300)
    assert run_js(window, gap) < 2
    # The caret stays at the end of the text, also after inline code.
    answer.text += "It ends with `parse()` and"
    window.view.changed(answer)
    assert wait_for(
        lambda: run_js(window, "document.querySelector('.caret').parentElement.tagName") == "P"
    )
    # The person scrolls up: the view stays there and offers the way back.
    run_js(
        window,
        "const t = document.getElementById('thread');"
        " t.dispatchEvent(new WheelEvent('wheel', {deltaY: -400, bubbles: true}));"
        " t.scrollTop = 0; 1",
    )
    for _ in range(5):
        answer.text += paragraph
        window.view.changed(answer)
        QTest.qWait(40)
    QTest.qWait(200)
    assert run_js(window, "document.getElementById('thread').scrollTop") == 0
    assert wait_for(lambda: run_js(window, "!!document.getElementById('latest')"))
    click(window, "#latest")
    QTest.qWait(600)
    assert run_js(window, gap) < 2 and active(window) == "Message"
    answer.text += paragraph
    window.view.changed(answer)
    QTest.qWait(300)
    assert run_js(window, gap) < 2


def test_the_focus_stays_where_the_person_works(windows):
    window, _ = windows("long_task", size=(1728, 1117))
    ready(window)
    # A choice in the box's own menu gives the focus back to the box.
    click(window, ".chip.mode")
    assert wait_for(lambda: run_js(window, "!!document.querySelector('.menu')"))
    QTest.keyClick(proxy(window), Qt.Key.Key_Down)
    QTest.keyClick(proxy(window), Qt.Key.Key_Return)
    assert wait_for(lambda: active(window) == "Message")
    # The top bar is drawn again when the panel opens; its button keeps the focus.
    run_js(window, "document.querySelector('#topbar [data-key=\"panel\"]').focus(); 1")
    QTest.keyClick(proxy(window), Qt.Key.Key_Space)
    assert wait_for(lambda: window.view.work.open)
    QTest.qWait(200)
    assert active(window) == "Hide the work panel"
    # Closed from inside, the focus goes to the button that opens it again.
    run_js(window, "document.querySelector('#work [data-key=\"x\"]').focus(); 1")
    QTest.keyClick(proxy(window), Qt.Key.Key_Space)
    assert wait_for(lambda: not window.view.work.open)
    QTest.qWait(200)
    assert active(window).startswith("Show the work panel")
    # A new session: the box.
    run_js(window, "document.activeElement.blur(); 1")
    window._intent('{"type": "new_session"}')
    assert wait_for(lambda: active(window) == "Message")


def test_the_approval_menu_offers_three_modes_and_only_auto_stands_out(windows):
    window, clients = windows("edit_approved", size=(1728, 1117))
    ready(window)
    click(window, ".chip.approval")
    assert wait_for(lambda: run_js(window, "!!document.querySelector('.menu')"))
    rows = json.loads(
        run_js(
            window,
            "JSON.stringify([...document.querySelectorAll('.menu .entry')].slice(0, 3).map("
            "(row) => [row.querySelector('.title').textContent, "
            "row.querySelector('.sub').textContent, row.classList.contains('warn')]))",
        )
    )
    assert rows == [
        ["Ask", "Asks before every change or command", False],
        ["Auto", "Runs locally and asks about destructive or unknown actions", True],
        [
            "Sandbox",
            "Never asks; commands run in the OS sandbox, which can change only this folder",
            False,
        ],
    ]
    # Choosing Sandbox sends the runtime's own /sandbox.
    run_js(window, "document.querySelectorAll('.menu .entry')[2].click(); 1")
    assert wait_for(lambda: {"text": "/sandbox"} in clients[-1].sent("command"), timeout=5), (
        clients[-1].sent("command")
    )


def open_empty_plan(window, client):
    client.steps.append(
        {
            "used": False,
            "request": {"method": "inspect", "params": {"view": "plan"}},
            "packets": [{"id": "$self", "result": {"view": "plan", "data": {"steps": []}}}],
        }
    )
    window.controller.open_work("plan")
    assert wait_for(lambda: run_js(window, "!!document.querySelector('#work .plan-empty')"))


def test_compact_work_header_fits_counts_and_wraps_accessibly_for_larger_text(windows):
    from gearfifth.app.view_model import ChangedFile, JobRow

    window, clients = windows("edit_approved", size=(1440, 900))
    ready(window)
    open_empty_plan(window, clients[0])
    clients[0].silent = True
    window.view.set_work(
        changes=[ChangedFile(f"file-{i}") for i in range(22)],
        job_rows=[JobRow(f"job-{i}", "check", "exited") for i in range(22)],
    )
    assert wait_for(
        lambda: run_js(window, "document.querySelectorAll('.work-head .count').length") == 1
    )
    geometry = (
        "JSON.stringify([...document.querySelectorAll('.work-head button')].map(b => {"
        "const r = b.getBoundingClientRect(); return [r.top, r.width, r.height]}))"
    )
    assert run_js(window, "document.getElementById('work').clientWidth") == 400
    run_js(window, "document.getElementById('work-tab-activity').focus(); 1")
    for view in ("activity", "changes"):
        assert wait_for(lambda: run_js(window, "document.activeElement.id") == "work-tab-" + view)
        rows = json.loads(run_js(window, geometry))
        assert len(rows) == 4 and len({top for top, _, _ in rows}) == 1
        assert all(width >= 28 and height >= 32 for _, width, height in rows)
        if view != "changes":
            QTest.keyClick(proxy(window), Qt.Key.Key_Right)
    run_js(window, "document.documentElement.style.setProperty('--scale', '1.6'); 1")
    rows = json.loads(run_js(window, geometry))
    assert len(rows) == 4
    assert rows[-1][0] == rows[0][0]  # the panel's close button stays on the first line
    visible_controls = (
        "[...document.querySelectorAll('.work-head button')].every(b => {"
        "const r=b.getBoundingClientRect(); return b.scrollWidth <= b.clientWidth + 1 && "
        "b.contains(document.elementFromPoint(r.x + r.width / 2, r.y + r.height / 2))})"
    )
    assert run_js(window, visible_controls)
    QTest.keyClick(proxy(window), Qt.Key.Key_End)
    assert wait_for(lambda: run_js(window, "document.activeElement.id") == "work-tab-changes")
    run_js(window, "document.documentElement.style.setProperty('--scale', '1'); 1")
    window.view.set_work(
        changes=[ChangedFile(f"file-{i}") for i in range(999)],
        job_rows=[JobRow(f"job-{i}", "check", "exited") for i in range(999)],
    )
    badges = (
        "Array.from(document.querySelectorAll('.work-head .count'), b => b.textContent).join(',')"
    )
    assert wait_for(lambda: run_js(window, badges) == "999")
    assert run_js(window, visible_controls)
    assert window.page.console == []


def test_job_output_preserves_keyboard_focus_on_refresh_and_terminal_outcomes(windows):
    from gearfifth.app.view_model import JobRow

    window, clients = windows("edit_approved", size=(900, 650))
    ready(window)
    client = clients[0]
    client.silent = True
    prefix = "job-0000000000"
    rows = [
        JobRow(prefix + f"{i:02d}", f"check region {i}", "exited", exit_code=0, has_output=True)
        for i in range(32)
    ]
    rows[20] = JobRow(
        rows[20].id, "inspect selected region", "exited", active=True, exit_code=7, has_output=True
    )
    rows.extend(
        [
            JobRow(prefix + "97", "probe", "unknown"),
            JobRow(prefix + "98", "unknown code", "exited"),
            JobRow(prefix + "99", "launch", "starting"),
        ]
    )
    window.view.set_work(open=True, view="jobs", job_rows=rows)
    target = rows[20].id
    selector = f'button.job-row[data-job-control="{target}"]'
    assert wait_for(
        lambda: run_js(
            window,
            f"document.querySelector('{selector}')?.closest('.job').textContent"
            ".includes('Failed · exit 7')",
        )
    )
    assert run_js(window, "document.querySelectorAll('.job').length") == 35
    assert (
        run_js(
            window,
            "document.querySelector('#work-content').innerText.split('Outcome unknown').length-1",
        )
        == 2
    )
    assert run_js(window, "document.querySelector('#work-content').innerText.includes('Starting')")
    run_js(window, f"document.querySelector('{selector}').focus(); 1")
    QTest.keyClick(proxy(window), Qt.Key.Key_Space)
    reading = {"action": "output", "id": target, "stream": "stderr", "offset": 0}
    assert wait_for(lambda: reading in client.sent("jobs"))
    request = next(r[0] for r in client.requests if r[2] == reading)
    text = "<em>received literal output</em>\n"
    payload = {
        "job": dict(id=target, log_id="cmd-example"),
        "output": dict(id="cmd-example", stream="stderr", text=text),
    }
    client.receive({"id": request, "result": payload})
    assert wait_for(
        lambda: run_js(window, "document.querySelector('.job-log')?.textContent") == text
    )
    assert not run_js(window, "!!document.querySelector('.job-log em')")
    rows[-1].state = "running"
    window.view.set_work(job_rows=list(reversed(rows)))
    assert wait_for(
        lambda: run_js(window, "document.querySelector('.job').textContent.includes('Running')")
    )
    assert run_js(window, "document.querySelector('.job').textContent.includes('launch')")
    assert run_js(window, "document.activeElement.dataset.jobControl") == target
    assert run_js(
        window,
        "document.querySelector('.job-record').scrollWidth<=document.querySelector('.job-record').clientWidth+1",
    )
    window.controller.refresh_work()
    assert wait_for(lambda: client.requests[-1][2] == {"action": "list"})
    client.receive({"id": client.requests[-1][0], "result": {"jobs": []}})
    assert wait_for(
        lambda: run_js(
            window,
            "document.querySelector('#work-content').innerText.includes('No background commands')",
        )
    )
    assert not window.view.work.job_output and run_js(
        window, "document.activeElement.id === 'work-tab-activity'"
    )
    window.view.set_work(job_rows=rows[:4])
    assert wait_for(lambda: run_js(window, "document.querySelectorAll('.job').length") == 4)
    assert not run_js(
        window, "document.querySelector('#work-content').innerText.includes('Failed')"
    )
    assert not window.page.console and not window.refused


def test_live_plan_follows_the_current_task_and_opens_the_exact_folded_step(windows):
    window, clients = windows("edit_approved", size=(1440, 900))
    ready(window)
    client = clients[0]
    open_empty_plan(window, client)

    def text():
        return run_js(window, "document.getElementById('work-content').innerText")

    assert text() == "No plan yet"
    client.silent = True
    task = "Investigate why the parser drops blank lines.\n" + "Preserve original offsets. " * 20
    window._intent(json.dumps({"type": "send", "text": task}))
    assert wait_for(lambda: "Waiting for the model" in text())
    assert "Investigate why" in text() and "No plan yet" not in text()
    title = run_js(window, "document.querySelector('.plan-task').innerText")
    assert title.endswith("…") and len(title) <= 97 and "\n" not in title
    click(window, ".plan-activity button")
    assert wait_for(lambda: run_js(window, "document.activeElement.matches('.bubble')"))
    assert run_js(window, "document.activeElement.innerText").strip() == task.strip()
    window._intent(json.dumps({"type": "send", "text": "Include whitespace-only input"}))
    for call_id, name in (("old", "first.txt"), ("new", "parser.py")):
        client.receive(
            {"event": {"type": "tool_started", "tool": "read", "call_id": call_id, "summary": name}}
        )
    assert wait_for(lambda: "parser.py" in text())
    assert "Include whitespace" not in text()
    step = window.controller.steps["new"]
    assert not run_js(window, f"!!document.querySelector('[data-step=\"{step.id}\"]')")
    click(window, ".plan-activity button")
    assert wait_for(lambda: run_js(window, "document.activeElement.dataset.step") == str(step.id))
    assert not run_js(window, "document.activeElement.getAttribute('aria-expanded') == 'true'")
    identifier = next(n for n, method, _ in client.requests if method == "send")
    client.receive({"id": identifier, "result": {"stop": "completed"}})
    assert wait_for(lambda: text() == "No plan yet")
    assert window.page.console == []


def test_streaming_and_status_updates_preserve_the_plan_selection_focus_and_scroll(windows):
    window, clients = windows("edit_approved", size=(1440, 900))
    ready(window)
    client = clients[0]
    open_empty_plan(window, client)
    client.silent = True
    window._intent('{"type":"send","text":"Read the parser"}')
    steps = [{"status": "pending", "text": f"Verify input {i}"} for i in range(80)]
    window.controller._show_plan(steps)
    assert wait_for(lambda: run_js(window, "document.querySelectorAll('.plan-step').length == 80"))
    run_js(
        window,
        "window.firstPlanRow = document.querySelector('.plan-step');"
        "window.planJump = document.querySelector('.plan-activity button'); planJump.focus();"
        "document.querySelector('.work-scroll').scrollTop = 320; 1",
    )
    client.receive({"event": {"type": "assistant_delta", "text": "First chunk"}})
    client.receive({"event": {"type": "assistant_delta", "text": " and second chunk"}})
    window.controller._show_plan(steps)
    window.view.emit("controls")
    window.view.emit("status")
    assert wait_for(
        lambda: (
            run_js(window, "document.querySelector('.plan-operation').innerText")
            == "Writing a reply"
        )
    )
    assert run_js(
        window,
        "document.activeElement === planJump && document.querySelector('.plan-step') === firstPlanRow"
        " && document.querySelector('.work-scroll').scrollTop === 320",
    )
    run_js(window, "planJump.click(); 1")
    assert run_js(window, "document.activeElement.matches('.answer')")
    client.receive({"event": {"type": "assistant_delta", "text": " and third chunk"}})
    assert wait_for(
        lambda: run_js(window, "document.activeElement.innerText").endswith("third chunk")
    )
    assert window.page.console == []


@pytest.mark.parametrize("size", [(1440, 900), (900, 650)])
def test_plan_review_opens_the_matching_conversation_card_without_answering(windows, size):
    window, clients = windows("edit_approved", size=size)
    ready(window)
    open_empty_plan(window, clients[0])
    window._intent('{"type":"send","text":"Change value.txt to new"}')
    assert wait_for(lambda: window.controller.approval is not None)
    card = window.controller.approval
    assert wait_for(
        lambda: (
            run_js(window, "document.querySelector('.plan-activity button').innerText")
            == "Review request"
        )
    )
    text = run_js(window, "document.querySelector('.plan-activity').innerText")
    assert "Change value.txt to new" in text and card.line in text
    assert run_js(window, "document.querySelectorAll('.plan-activity button').length") == 1
    narrow = run_js(window, "document.getElementById('app').classList.contains('overlay-work')")
    click(window, ".plan-activity button")
    assert wait_for(
        lambda: (
            run_js(window, "document.activeElement.dataset.question") == str(card.id)
            and run_js(window, "!!document.querySelector('#work')") is not narrow
        )
    )
    assert window.controller.approval is card and not clients[0].sent("approve")
    assert window.page.console == []


def test_a_toast_stands_above_the_message_box_and_the_plan_note_is_plain(windows):
    window, _ = windows("long_task", size=(1728, 1117))
    ready(window)
    window._intent('{"type": "send", "text": "x"}')
    assert wait_for(lambda: box(window, "#dock .composer")[1] > 0)
    window.toast("Correction queued for the next step.")
    assert wait_for(
        lambda: run_js(window, "!document.getElementById('toast').classList.contains('away')")
    )
    QTest.qWait(250)
    bottom = run_js(window, "document.getElementById('toast').getBoundingClientRect().bottom")
    top = run_js(window, "document.querySelector('#dock .composer').getBoundingClientRect().top")
    assert bottom <= top
    window.controller._show_plan(
        [{"text": "Read the parser", "status": "done"}],
        "Step status, ownership and text evidence are model-reported.",
    )
    window.controller.open_work("plan")
    assert wait_for(lambda: run_js(window, "!!document.querySelector('#work .work-note')"))
    note = run_js(window, "document.querySelector('#work .work-note').textContent")
    assert "model-reported" not in note and note.startswith("The model ticks these steps")


def test_the_slash_menu_opens_above_the_box_inside_the_window(windows):
    window, _ = windows("edit_approved", size=(1440, 900))
    ready(window)
    typed(window, "/")
    assert wait_for(lambda: run_js(window, "!!document.getElementById('slash')"))
    menu = run_js(
        window,
        "(() => { const r = document.getElementById('slash').getBoundingClientRect();"
        " return r.top + ',' + r.bottom; })()",
    )
    top, bottom = (float(part) for part in menu.split(","))
    box_top = run_js(window, "document.querySelector('#dock .where').getBoundingClientRect().top")
    assert top >= 45 and bottom <= box_top + 1
    starts = run_js(
        window,
        "[...document.querySelectorAll('#slash .entry')].map(row =>"
        " Math.round(row.querySelector('.sub').getBoundingClientRect().left)).join(',')",
    )
    assert len(set(starts.split(","))) == 1  # one column for what each command does


def rect(window, selector, index=0):
    """left, top, right, bottom of the element ``selector`` finds at ``index``."""
    text = run_js(
        window,
        f"(() => {{ const r = document.querySelectorAll({json.dumps(selector)})[{index}]"
        ".getBoundingClientRect(); return [r.left, r.top, r.right, r.bottom].join(','); })()",
    )
    return [float(part) for part in str(text).split(",")]


def luminance(window, selector):
    colour = run_js(
        window, f"getComputedStyle(document.querySelector({json.dumps(selector)})).backgroundColor"
    )
    inside = colour[colour.index("(") + 1 : colour.index(")")]
    red, green, blue = (float(part) for part in inside.split(",")[:3])
    return 0.2126 * red + 0.7152 * green + 0.0722 * blue


def a_short_exchange_then_a_task(window, started=False):
    """Two short turns (one with a long message), then the recorded task that
    changes value.txt, answered: its reply ends the conversation."""
    from gearfifth.app.view_model import AssistantMessage, Notice, UserMessage

    if not started:
        ready(window)
    window.view.add(UserMessage(text="hi"))
    window.view.add(AssistantMessage(text="Hello. What should we work on?"))
    done = ["done", "0.9k tokens"]
    window.view.add(Notice(text="done · 0.9k tokens", tone="outcome", state="done", parts=done))
    window.view.add(UserMessage(text="Tell me about the parser " * 24))
    window.view.add(AssistantMessage(text="It splits words and lowers them."))
    window.view.add(Notice(text="done · 1k tokens", tone="outcome", state="done", parts=done))
    window._intent('{"type": "send", "text": "Change value.txt to new"}')
    assert wait_for(lambda: window.controller.approval is not None)
    window.controller.answer(window.controller.approval, "once")
    assert wait_for(lambda: not window.view.controls.busy)
    assert wait_for(lambda: run_js(window, "!!document.querySelector('.assistant-item.last')"))
    QTest.qWait(300)


def test_messages_are_pills_on_the_right_and_replies_plain_text_from_the_left(windows):
    window, _ = windows("edit_approved", size=(1728, 1117), theme="dark")
    a_short_exchange_then_a_task(window)
    column = edges(window, ".column")
    width = column[1] - column[0]
    # The column's edges are the message box's.
    assert edges(window, "#dock .composer") == pytest.approx(column, abs=1)
    # The person's message: a pill sized to its words on the column's right edge,
    # round on one line, no name.
    left, top, right, bottom = rect(window, ".user .bubble", 0)
    assert right == pytest.approx(column[1], abs=1)
    assert 38 <= bottom - top <= 46 and right - left < 80
    radius = float(
        run_js(
            window, "getComputedStyle(document.querySelector('.user .bubble')).borderTopLeftRadius"
        ).rstrip("px")
    )
    assert radius >= (bottom - top) / 2 - 0.5
    # A long one wraps at 70% of the column, still on its right edge.
    left, top, right, bottom = rect(window, ".user .bubble", 1)
    assert right == pytest.approx(column[1], abs=1)
    assert 0.66 * width <= right - left <= 0.7 * width + 1 and bottom - top > 80
    # The reply: plain text from the column's left edge, with no name, mark or box.
    assert rect(window, ".assistant-item .answer p", 0)[0] == pytest.approx(column[0], abs=1)
    labels = (
        "[...document.querySelectorAll('.user-item, .assistant-item')].some(n =>"
        " n.querySelector('.who, .name, .avatar, .mark, .label') ||"
        " /^(You|Gear Fifth)$/m.test(n.innerText))"
    )
    assert run_js(window, labels) is False
    assert run_js(
        window, "getComputedStyle(document.querySelector('.assistant-item')).backgroundColor"
    ) in (
        "rgba(0, 0, 0, 0)",
        "transparent",
    )
    # Turns breathe: about 80 points from a message's middle to its reply's first
    # line, about 100 from a reply's last line to the next message's middle.
    pill = rect(window, ".user .bubble", 0)
    reply = rect(window, ".assistant-item .answer", 0)
    line = float(
        run_js(
            window, "parseFloat(getComputedStyle(document.querySelector('.answer p')).lineHeight)"
        )
    )
    assert reply[1] + line / 2 - (pill[1] + pill[3]) / 2 == pytest.approx(81, abs=6)
    following = rect(window, ".user .bubble", 1)  # its first line's middle
    middle = following[1] + (pill[3] - pill[1]) / 2
    assert middle - (reply[3] - line / 2) == pytest.approx(100, abs=6)
    # Planes in dark: the main area a step darker than the sidebar, the pill a step
    # lighter than the main area.
    assert luminance(window, "#sidebar") > luminance(window, "#main")
    assert luminance(window, ".user .bubble") > luminance(window, "#main")


def test_the_last_reply_has_its_quiet_actions_and_the_task_s_outcome(windows):
    window, _ = windows("edit_approved", size=(1440, 900))
    a_short_exchange_then_a_task(window)
    bars = ".assistant-item > .actions-bar"
    count = run_js(window, f"document.querySelectorAll('{bars}').length")
    assert count == 3
    opacity = f"getComputedStyle(document.querySelectorAll('{bars}')[%d]).opacity"
    assert run_js(window, opacity % (count - 1)) == "1"  # under the last reply, always
    assert run_js(window, opacity % 0) == "0"  # the others while the pointer rests there
    assert (
        run_js(
            window,
            f"document.querySelectorAll('{bars}')[0].parentElement.classList.contains('last')",
        )
        is False
    )
    last = "document.querySelector('.assistant-item.last > .actions-bar')"
    words = run_js(
        window, f"[...{last}.querySelectorAll('.icon-button')].map(b => b.dataset.tip).join('|')"
    )
    assert words.startswith("Copy|Copy as Markdown|Undo: put back 1 file")
    # The row sits under the reply's text, on the column's left edge.
    answer = rect(window, ".assistant-item.last .answer")
    row = rect(window, ".assistant-item.last > .actions-bar")
    assert 0 <= row[1] - answer[3] <= 8
    assert row[0] == pytest.approx(edges(window, ".column")[0] - 6, abs=1)
    # The task's outcome is told in that row: no separate line after a reply.
    assert "1 file edited" in run_js(window, f"{last}.querySelector('.facts').textContent")
    assert run_js(
        window,
        "[...document.querySelectorAll('.item.outcome')].every(n => n.offsetParent === null)",
    )
    # Only the latest task offers Undo.
    assert run_js(window, "document.querySelectorAll('.actions-bar .undo').length") == 1
    click_undo = f"{last}.querySelector('.undo').click(); 1"
    run_js(window, click_undo)
    assert wait_for(
        lambda: run_js(window, "!!document.querySelector('.menu .undo-confirm, .undo-confirm')")
    )
    # A new message: the row waits for the next reply.
    from gearfifth.app.view_model import UserMessage

    run_js(window, "document.dispatchEvent(new KeyboardEvent('keydown', {key: 'Escape'})); 1")
    window.view.add(UserMessage(text="and now?"))
    assert wait_for(lambda: run_js(window, "!document.querySelector('.assistant-item.last')"))


def test_the_top_bar_the_box_and_the_selected_session_in_a_running_session(windows):
    import time

    from gearfifth.app.sessions import SessionRow

    window, _ = windows("edit_approved", size=(1728, 1117))
    ready(window)
    # The start screen: the strip with the folder over the box, no session actions.
    assert run_js(window, "document.querySelector('#dock .where').offsetParent !== null")
    assert run_js(window, "!document.querySelector('#topbar .session-actions')")
    a_short_exchange_then_a_task(window, started=True)
    current = window.view.current_session or "s1"
    window.view.current_session = current
    window.view.set_sessions([SessionRow(current, "hi", "now", 1, int(time.time() * 1000))])
    assert wait_for(lambda: run_js(window, "!!document.querySelector('.session.current')"))
    # No strip over the box in a session; the box keeps its size and place.
    assert run_js(window, "document.querySelector('#dock .where').offsetParent === null")
    top, bottom = rect(window, "#dock .composer")[1::2]
    assert bottom == pytest.approx(1117 - 16, abs=1) and bottom - top == pytest.approx(102, abs=1)
    # The top bar: the session's title 15 points from the sidebar's edge, then quiet
    # icons for what exists; no counter.
    assert run_js(window, "document.querySelector('#topbar .title').textContent") == "hi"
    assert rect(window, "#topbar .title")[0] - 301 == pytest.approx(15, abs=1)
    tips = run_js(
        window,
        "[...document.querySelectorAll('#topbar .icon-button')].map(b => b.getAttribute('aria-label')).join('|')",
    )
    assert tips.split("|")[:2] == ["Session actions", "Commands and actions"]
    assert "work panel" in tips.split("|")[2] and len(tips.split("|")) == 3
    assert run_js(window, "!document.querySelector('#topbar .ring, #topbar .chip')")
    click(window, "#topbar .session-actions")
    titles = (
        "[...document.querySelectorAll('.menu .entry .title')].map(t => t.textContent).join('|')"
    )
    assert wait_for(lambda: "Copy the export command" in run_js(window, titles))
    assert "Open|" not in run_js(window, titles) + "|"
    QTest.keyClick(proxy(window), Qt.Key.Key_Escape)
    # The context the task used: in the box's row, beside the model.
    context = "document.querySelector('.composer .bar .chip.context')"
    assert run_js(window, f"{context}.offsetParent !== null")
    assert run_js(window, f"{context}.dataset.tip").startswith("Context used by the last task")
    assert run_js(window, f"{context}.nextElementSibling.classList.contains('model')")
    # The selected session: a rounded pill inset 12 points from each side of the list.
    left, _, right, _ = rect(window, ".session.current")
    assert (left, right) == pytest.approx((12, SIDEBAR - 12), abs=1)
    assert (
        run_js(
            window, "getComputedStyle(document.querySelector('.session.current .title')).fontWeight"
        )
        == "400"
    )


def test_the_whole_page_is_drawn_twenty_percent_larger(windows):
    """Text, spacing and controls grow together: the page lays out in a smaller CSS width."""
    from gearfifth.app.webapp import ZOOM

    assert ZOOM == 1.2
    window, _ = windows("edit_approved", zoom=ZOOM)
    ready(window)
    assert wait_for(lambda: abs(window.page.zoomFactor() - ZOOM) < 1e-6)
    width = window.web.width()
    assert wait_for(lambda: abs(run_js(window, "window.innerWidth") - width / ZOOM) <= 2)
    body = run_js(window, "getComputedStyle(document.querySelector('.composer textarea')).fontSize")
    assert body.endswith("px")


def zoomed(window, percent, base):
    """The window is at ``percent`` of its usual size: the setting, Qt's zoom factor
    and the page's own width all say so."""
    width = window.web.width()
    return wait_for(
        lambda: (
            window.settings.zoom == percent
            and abs(window.page.zoomFactor() - base * percent / 100) < 1e-6
            and abs(run_js(window, "window.innerWidth") - width / (base * percent / 100)) <= 2
        )
    )


def zoom_note(window):
    return run_js(
        window,
        "(() => { const n = document.getElementById('zoom-note');"
        " return n && !n.classList.contains('away') ? n.textContent : ''; })()",
    )


def test_the_whole_window_zooms_in_and_out_in_steps_from_the_menu_and_the_keys(windows, tmp_path):
    from PySide6.QtWidgets import QMenu

    from gearfifth.app.webapp import ZOOM, add_menus

    path = tmp_path / "zoom.json"
    window, _ = windows("edit_approved", settings_path=path, zoom=ZOOM)
    add_menus(window)
    ready(window)
    view = next(menu for menu in window.menuBar().findChildren(QMenu) if menu.title() == "View")
    entries = {action.text(): action for action in view.actions()}
    keys = {name: [key.toString() for key in entries[name].shortcuts()] for name in entries}
    assert keys["Zoom In"][:1] == ["Ctrl+="] and "Ctrl++" in keys["Zoom In"]
    assert keys["Zoom Out"][:1] == ["Ctrl+-"] and keys["Actual Size"] == ["Ctrl+0"]
    # 100 % is the app's usual look; the keys work where the page has the focus.
    assert zoomed(window, 100, ZOOM)
    QTest.keyClick(proxy(window), Qt.Key.Key_Equal, Qt.KeyboardModifier.ControlModifier)
    assert zoomed(window, 110, ZOOM)
    assert wait_for(lambda: zoom_note(window) == "110%")
    # "Plus" as most keyboards type it: with Shift, or the + key itself.
    QTest.keyClick(
        proxy(window),
        Qt.Key.Key_Plus,
        Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.ShiftModifier,
    )
    assert zoomed(window, 125, ZOOM)
    QTest.keyClick(proxy(window), Qt.Key.Key_Minus, Qt.KeyboardModifier.ControlModifier)
    QTest.keyClick(proxy(window), Qt.Key.Key_Minus, Qt.KeyboardModifier.ControlModifier)
    assert zoomed(window, 100, ZOOM)
    QTest.keyClick(proxy(window), Qt.Key.Key_Minus, Qt.KeyboardModifier.ControlModifier)
    assert zoomed(window, 90, ZOOM)
    assert json.loads(path.read_text())["zoom"] == 90
    QTest.keyClick(proxy(window), Qt.Key.Key_0, Qt.KeyboardModifier.ControlModifier)
    assert zoomed(window, 100, ZOOM)
    # The ends: further steps keep the largest and the smallest, and say so.
    for _ in range(12):
        entries["Zoom In"].trigger()
    assert zoomed(window, 200, ZOOM) and wait_for(lambda: zoom_note(window) == "200%")
    for _ in range(12):
        entries["Zoom Out"].trigger()
    assert zoomed(window, 67, ZOOM) and wait_for(lambda: zoom_note(window) == "67%")
    # The note is brief, as a browser's.
    assert wait_for(lambda: zoom_note(window) == "", timeout=4)
    entries["Actual Size"].trigger()
    assert zoomed(window, 100, ZOOM)
    assert json.loads(path.read_text())["zoom"] == 100
    assert window.page.console == [] and window.refused == []


def test_the_zoom_is_restored_before_the_page_is_drawn(windows, tmp_path):
    from types import SimpleNamespace

    from app_qt import OPTIONS
    from app_replay import ReplayClient

    from gearfifth.app.webapp import ZOOM, WebWindow

    path = tmp_path / "zoom.json"
    path.write_text(json.dumps({"zoom": 150}))
    # Set before the page loads, so nothing is drawn at another size first.
    early = WebWindow(
        SimpleNamespace(**OPTIONS),
        start_client=lambda receive: ReplayClient(receive, [], silent=True),
        load_sessions=False,
        settings_path=path,
        theme="light",
    )
    assert abs(early.page.zoomFactor() - ZOOM * 1.5) < 1e-6
    dispose(early)
    window, _ = windows("edit_approved", settings_path=path, zoom=ZOOM)
    ready(window)
    assert zoomed(window, 150, ZOOM)


def test_the_settings_have_a_zoom_row_with_minus_the_percent_and_plus(windows, tmp_path):
    path = tmp_path / "zoom.json"
    path.write_text(json.dumps({"zoom": 125}))
    window, _ = windows("edit_approved", settings_path=path)
    ready(window)
    window.show_panel("settings")
    row = ".setting.zoom"
    assert wait_for(lambda: run_js(window, f"!!document.querySelector('{row}')"))
    percent = f"document.querySelector('{row} .zoom-percent')"
    assert run_js(window, f"{percent}.textContent") == "125%"
    # One row as the others: its title and words, and a control of the same height.
    assert run_js(window, f"document.querySelector('{row} .setting-title').textContent") == "Zoom"
    heights = run_js(
        window,
        "[...document.querySelectorAll('.settings .segmented')].map(n => n.offsetHeight).join(',')",
    )
    assert len(set(heights.split(","))) == 1
    run_js(window, f"document.querySelector('{row} .zoom-out').click(); 1")
    assert zoomed(window, 110, 1.0)
    assert wait_for(lambda: run_js(window, f"{percent}.textContent") == "110%")
    # A click on the percent goes back to the usual size; the panel's own number is
    # enough, so no note floats over it.
    run_js(window, f"{percent}.click(); 1")
    assert zoomed(window, 100, 1.0)
    assert zoom_note(window) == ""
    for _ in range(12):
        run_js(window, f"document.querySelector('{row} .zoom-in').click(); 1")
        QTest.qWait(30)
    assert zoomed(window, 200, 1.0)
    assert wait_for(lambda: run_js(window, f"document.querySelector('{row} .zoom-in').disabled"))
    assert not run_js(window, f"document.querySelector('{row} .zoom-out').disabled")
    assert json.loads(path.read_text())["zoom"] == 200


# Everything that the window shows, checked in the page: nothing wider than the
# window, every control inside it, the box's controls inside the box, no text cut
# without an ellipsis, the top bar, the conversation and the box one under another.
PROBLEMS = """(() => {
  const W = innerWidth, H = innerHeight, found = [];
  const shown = (n) => n.offsetParent !== null && n.getClientRects().length > 0
    && getComputedStyle(n).visibility !== 'hidden' && getComputedStyle(n).opacity !== '0';
  const name = (n) => (n.id ? '#' + n.id : '') + '.' + String(n.className.baseVal ?? n.className).split(' ').join('.')
    + ' ' + (n.getAttribute('aria-label') || n.textContent || '').trim().slice(0, 30);
  if (document.documentElement.scrollWidth > W + 1) found.push('the page is wider than the window');
  const controls = '#topbar button, .rail button, #dock button, #dock textarea, #sidebar .search, #sidebar .new-session, .workspace button,'
    + ' #work .tab, #work .work-head button, .panel button, .panel-head, #zoom-note';
  // A control in a list that scrolls is reached by scrolling: only its sides count.
  const scroller = (n) => { for (let p = n.parentElement; p; p = p.parentElement) {
    const y = getComputedStyle(p).overflowY; if ((y === 'auto' || y === 'scroll') && p.scrollHeight > p.clientHeight) return p; }
    return null; };
  for (const n of document.querySelectorAll(controls)) {
    if (!shown(n)) continue;
    const r = n.getBoundingClientRect();
    const inside = scroller(n);
    const across = r.left < -0.5 || r.right > W + 0.5;
    const down = !inside && (r.top < -0.5 || r.bottom > H + 0.5);
    if (across || down) found.push('outside the window: ' + name(n));
    if (inside) {
      const s = inside.getBoundingClientRect();
      if (s.top < -0.5 || s.bottom > H + 0.5 || s.left < -0.5 || s.right > W + 0.5) found.push('a list past the window: ' + name(inside));
    }
  }
  const box = document.querySelector('#dock .composer').getBoundingClientRect();
  for (const n of document.querySelectorAll('#dock .composer .bar > *')) {
    if (!shown(n)) continue;
    const r = n.getBoundingClientRect();
    if (r.width && (r.left < box.left - 0.5 || r.right > box.right + 0.5)) found.push('outside the box: ' + name(n));
  }
  for (const n of document.querySelectorAll('#app *, .panel *, .tip, #zoom-note *')) {
    if (!shown(n) || n.children.length || !n.textContent.trim()) continue;
    const style = getComputedStyle(n);
    const clipped = style.overflowX !== 'visible' || style.overflow !== 'visible';
    if (clipped && n.scrollWidth > n.clientWidth + 1 && style.textOverflow !== 'ellipsis'
        && !n.closest('pre, .code, .scroll-x, textarea, .diff')) found.push('text cut: ' + name(n));
    // An ellipsis keeps a few words, never just the dots.
    if (style.textOverflow === 'ellipsis' && n.scrollWidth > n.clientWidth + 1 && n.clientWidth < 48)
      found.push('text squeezed away: ' + name(n));
    const r = n.getBoundingClientRect();
    if (r.right > W + 0.5 && !n.closest('.scroll-x, pre, .code, .diff')) found.push('text past the window: ' + name(n));
  }
  const top = document.getElementById('topbar').getBoundingClientRect();
  const thread = document.getElementById('thread').getBoundingClientRect();
  if (top.bottom > box.top + 0.5) found.push('the box is under the top bar');
  if (box.bottom > H + 0.5) found.push('the box goes past the window');
  if (!document.getElementById('start').hidden) {
    const start = document.querySelector('#start .greeting');
    if (start && start.getBoundingClientRect().bottom > box.top + 0.5) found.push('the greeting is under the box');
  } else if (thread.height < 48) found.push('no room for the conversation: ' + thread.height);
  return found.join(' | ');
})()"""


def test_the_window_keeps_room_for_the_page_at_a_larger_zoom_within_the_screen():
    from gearfifth.app.webapp import ZOOM, minimum_size

    # The usual zoom keeps the app's smallest window; 200 % keeps 640 by 400 of the
    # page's points, unless the screen is smaller.
    assert minimum_size(ZOOM) == (900, 600) and minimum_size(ZOOM * 0.67) == (900, 600)
    assert minimum_size(ZOOM * 2, (1728, 1117)) == (1536, 960)
    assert minimum_size(ZOOM * 1.5, (1728, 1117)) == (1152, 720)
    assert minimum_size(ZOOM * 2, (1280, 800)) == (1280, 800)
    assert minimum_size(ZOOM * 2, (800, 500)) == (900, 600)


@pytest.mark.parametrize("percent", [67, 200])
@pytest.mark.parametrize("where", ["the owner's screen", "the smallest window"])
def test_every_part_of_the_window_stays_usable_at_either_end_of_the_zoom(
    windows, tmp_path, percent, where
):
    from gearfifth.app.webapp import ZOOM, minimum_size

    path = tmp_path / "zoom.json"
    path.write_text(json.dumps({"zoom": percent}))
    screen = (1728, 1117)
    size = screen if where == "the owner's screen" else minimum_size(ZOOM * percent / 100, screen)
    window, _ = windows("long_task", settings_path=path, zoom=ZOOM, size=size)
    ready(window)
    assert zoomed(window, percent, ZOOM)
    # A long model name and the context the last task used, as a real session has.
    window.view.set_status(
        model="qwen2.5-coder-32b-instruct", context_tokens=1300, context_window=32768
    )
    assert run_js(window, PROBLEMS) == "", "start screen"
    window._intent('{"type": "send", "text": "x"}')
    assert wait_for(lambda: run_js(window, "!!document.querySelector('.user-item')"))
    QTest.qWait(300)
    assert run_js(window, PROBLEMS) == "", "conversation"
    # The sidebar's sessions are there to use: beside the conversation, or over it
    # from the rail's button when the window is too narrow for both.
    listed = "(() => { const n = document.getElementById('sessions'); const r = n.getBoundingClientRect();"
    listed += " return n.offsetParent !== null && r.width >= 200 && r.right <= innerWidth; })()"
    if not run_js(window, listed):
        run_js(window, "document.querySelector('.rail .sessions').click(); 1")
        assert wait_for(lambda: run_js(window, listed)), "the sessions over the conversation"
        assert run_js(window, PROBLEMS) == "", "sessions over the conversation"
        QTest.keyClick(proxy(window), Qt.Key.Key_Escape)
        assert wait_for(lambda: not run_js(window, listed))
    window._intent('{"type": "work", "view": "changes"}')
    assert wait_for(lambda: run_js(window, "!!document.querySelector('#work-tab-changes.on')"))
    QTest.qWait(300)
    assert run_js(window, PROBLEMS) == "", "work panel"
    window._intent('{"type": "work_close"}')
    window.show_panel("settings")
    assert wait_for(lambda: run_js(window, "!!document.querySelector('.settings .setting.zoom')"))
    QTest.qWait(200)
    assert run_js(window, PROBLEMS) == "", "settings"
    assert window.page.console == []


def listed_sessions(now):
    """A folder's sessions over several weeks, newest first as the runtime lists them.

    Each sits at a fixed point of a local calendar day (noon, days ago), so the groups
    are the same at any hour, around midnight and across a daylight-saving change;
    the open one is ``now`` and "a" half-way between today's midnight and ``now``."""
    from datetime import date, datetime, timedelta
    from datetime import time as clock

    from gearfifth.app.sessions import SessionRow

    today = datetime.fromtimestamp(now / 1000).date()
    midnight = int(datetime.combine(today, clock()).timestamp() * 1000)

    def noon(days_ago: int) -> int:
        day: date = today - timedelta(days=days_ago)
        return int(datetime.combine(day, clock(12)).timestamp() * 1000)

    moments = [
        ("open", "Change value.txt to new", now),
        ("a", "Find why the parser test fails on empty input", (midnight + now) // 2),
        ("b", "Add a --json option to the export command", noon(1)),
        ("c", "Explain how the session log is written and locked", noon(3)),
        ("d", "Rename the config loader and update every caller in the tests", noon(9)),
        ("e", "Profile the export command", noon(30)),
    ]
    return [SessionRow(key, title, "", 2, moment) for key, title, moment in moments]


def sidebar_rows(window):
    return json.loads(
        run_js(
            window,
            "JSON.stringify([...document.querySelectorAll('#sessions .day, #sessions .session')]"
            ".map(n => n.classList.contains('day') ? ['day', n.textContent]"
            " : [n.dataset.session, n.querySelector('.meta') ? n.querySelector('.meta').textContent : '',"
            " n.classList.contains('current')]))",
        )
    )


def test_the_sidebar_lists_the_folder_s_sessions_by_time_with_the_open_one_selected(windows):
    import time

    window, _ = windows("edit_approved", size=(1728, 1117))
    ready(window)
    window.view.current_session = "open"
    window.view.set_sessions(listed_sessions(int(time.time() * 1000)))
    assert wait_for(lambda: run_js(window, "!!document.querySelector('.session.current')"))
    rows = sidebar_rows(window)
    days = [text for kind, text, *_ in rows if kind == "day"]
    assert days == ["Today", "Yesterday", "Previous 7 days", "Older"]
    order = [row[0] for row in rows if row[0] != "day"]
    assert order == ["open", "a", "b", "c", "d", "e"]
    assert [row[0] for row in rows if row[0] != "day" and row[2]] == ["open"]
    # The time is quiet and says what the label does not: no "Yesterday" twice.
    times = {row[0]: row[1] for row in rows if row[0] != "day"}
    # Today: how long ago ("now", "12 min", "3 h"); yesterday: its time of day.
    assert re.fullmatch(r"now|\d+ min|\d+ h", times["a"]), times["a"]
    assert times["b"] != "Yesterday" and ":" in times["b"]
    # Each row one line, 32 points, the title cut with an ellipsis; 15-point text,
    # the quiet parts 13, nothing smaller anywhere in the sidebar.
    heights = json.loads(
        run_js(
            window,
            "JSON.stringify([...document.querySelectorAll('#sessions .session')]"
            ".map(n => n.offsetHeight))",
        )
    )
    assert set(heights) == {32}
    title = "document.querySelector('.session[data-session=\"d\"] .title')"
    # Too long for the row: cut after a whole word, its full words in its tooltip.
    assert run_js(window, f"{title}.textContent").endswith("…")
    assert run_js(window, f"{title}.dataset.cut") == "1"
    assert run_js(window, f"getComputedStyle({title}).textOverflow") == "ellipsis"
    assert run_js(window, f"getComputedStyle({title}).fontSize") == "15px"
    sizes = json.loads(
        run_js(
            window,
            "JSON.stringify([...document.querySelectorAll('#sidebar *')].filter(n =>"
            " n.childElementCount === 0 && n.textContent.trim())"
            ".map(n => parseFloat(getComputedStyle(n).fontSize)))",
        )
    )
    assert min(sizes) >= 13
    # The selected row: the pill inset 12 points from each side of the list.
    left, _, right, _ = rect(window, ".session.current")
    assert (left, right) == pytest.approx((12, SIDEBAR - 12), abs=1)


def test_the_sidebar_s_new_session_row_folder_and_rail_name_their_keys(windows):
    window, clients = windows("edit_approved", size=(1728, 1117))
    ready(window)
    # A clear New session row at the top of the list, with its key.
    new = "#sidebar .list .new-session"
    assert run_js(window, f"document.querySelector('{new} .label').textContent") == "New session"
    assert run_js(window, f"document.querySelector('{new} .keys').textContent") in (
        "⌘N",
        "Ctrl+N",
    )
    # The folder: its name, and its full path in its tooltip and its menu.
    head = "#sidebar .workspace .folder"
    assert run_js(window, f"document.querySelector('{head} .name').textContent") == "project"
    assert "/work/project" in run_js(window, f"document.querySelector('{head}').dataset.tip")
    run_js(window, f"document.querySelector('{head}').click(); 1")
    titles = (
        "[...document.querySelectorAll('.menu .entry .title')].map(t => t.textContent).join('|')"
    )
    assert wait_for(lambda: "Open another folder…" in run_js(window, titles).split("|"))
    assert "Copy the folder's path" in run_js(window, titles).split("|")
    assert "/work/project" in run_js(
        window, "document.querySelector('.menu .menu-title').textContent"
    )
    QTest.keyClick(proxy(window), Qt.Key.Key_Escape)
    # Wide windows have one set of actions. The shortcuts stay on their controls.
    assert run_js(window, "document.querySelector('#sidebar .search .keys').textContent") in (
        "⌘F",
        "Ctrl+F",
    )
    tips = json.loads(
        run_js(
            window,
            "JSON.stringify([...document.querySelectorAll('.rail .icon-button, .workspace .icon-button')]"
            ".filter(n => n.offsetParent).map(n => [n.dataset.tip, n.dataset.keys || '']))",
        )
    )
    named = dict(tips)
    assert set(named) == {"Settings", "Hide the sidebar"} and named["Settings"]
    assert named["Hide the sidebar"] and all(words for words, _ in tips)
    run_js(window, f"document.querySelector('{new}').click(); 1")
    assert wait_for(lambda: len(clients) == 2)  # a new session: a new runtime


def test_a_running_session_is_marked_quietly_and_rows_take_the_keyboard(windows):
    import time

    window, _ = windows("edit_approved", size=(1728, 1117))
    ready(window)
    window.view.current_session = "open"
    window.view.set_sessions(listed_sessions(int(time.time() * 1000)))
    current = ".session.current"
    assert wait_for(lambda: run_js(window, f"!!document.querySelector('{current}')"))
    window.view.set_session_state("running")
    assert wait_for(lambda: run_js(window, f"!!document.querySelector('{current} .gear')"))
    assert run_js(window, f"document.querySelector('{current} .gear').dataset.tip") == "Working"
    window.view.set_session_state("done")
    # Done is the usual end: no mark.
    assert wait_for(
        lambda: run_js(window, f"!document.querySelector('{current} .gear, {current} .state')")
    )
    # A row takes the focus from the keyboard and shows it inside its own edge.
    run_js(window, "document.querySelector('#sidebar .search input').focus(); 1")
    QTest.keyClick(proxy(window), Qt.Key.Key_Tab)
    assert wait_for(lambda: run_js(window, "document.activeElement.classList.contains('session')"))
    ring = run_js(window, "getComputedStyle(document.activeElement).boxShadow")
    assert "inset" in ring


def test_the_sidebar_says_when_there_is_nothing_to_list(windows):
    window, _ = windows("edit_approved", size=(1728, 1117))
    ready(window)
    window.view.current_session = None
    window.view.set_sessions([])
    empty = "#sessions .list-empty"
    assert wait_for(lambda: run_js(window, f"!!document.querySelector('{empty}')"))
    assert run_js(window, f"!!document.querySelector('{empty} svg.mark')")
    assert run_js(window, f"document.querySelector('{empty} .title').textContent") == (
        "No sessions here yet"
    )
    # While the list loads, still rows; nothing moves but the working sign.
    window.view.sessions_loading = True
    window.view.emit("sessions")
    assert wait_for(lambda: run_js(window, "!!document.querySelector('#sessions .skeleton')"))
    assert (
        run_js(
            window, "getComputedStyle(document.querySelector('#sessions .skeleton')).animationName"
        )
        == "none"
    )


# What moves in the page: only the working sign (and the caret of a reply that is
# still arriving).
MOVING = """JSON.stringify([...document.querySelectorAll('*')].filter(n => {
  const style = getComputedStyle(n);
  return style.animationName !== 'none' && style.animationIterationCount === 'infinite';
}).map(n => (n.className.baseVal ?? n.className) + ':' + getComputedStyle(n).animationName))"""


def test_gear_fifth_s_own_look_the_gear_mark_and_its_working_sign(windows):
    from gearfifth.app.view_model import ToolStep

    window, clients = windows("edit_approved", size=(1728, 1117))
    ready(window)
    # The mark is the gear, at rest in the blue, on the rail and the start screen: an
    # outline drawn with the icons' pen.
    for where in ("#sidebar .rail", "#start"):
        assert run_js(
            window, f"!!document.querySelector('{where} svg.mark path[fill-rule=evenodd]')"
        )
    mark = "getComputedStyle(document.querySelector('#start .mark'))"
    assert run_js(window, mark + ".strokeWidth") == "1.5px"
    colour = run_js(window, mark + ".stroke")
    red, green, blue = (int(part) for part in colour[4:-1].split(","))
    assert blue > red + 80
    assert json.loads(run_js(window, MOVING)) == []
    # Send is a rounded square of the accent (on the radius scale), not a circle.
    assert (
        run_js(window, "getComputedStyle(document.querySelector('.composer .send')).borderRadius")
        == "8px"
    )
    # A task works: the gear pulses on the working line, small gears turn where a
    # step runs; no light sweeps over words and no ring spins.
    client = clients[-1]
    client.silent = True
    window._intent('{"type": "send", "text": "Run the tests and fix what fails"}')
    client.receive(
        {
            "event": {
                "kind": {
                    "type": "tool_call_requested",
                    "call": {"id": "c1", "name": "shell", "arguments": {"command": "pytest"}},
                }
            }
        }
    )
    client.receive(
        {
            "event": {
                "kind": {
                    "type": "tool_started",
                    "call_id": "c1",
                    "tool": "shell",
                    "summary": "Run: pytest",
                }
            }
        }
    )
    assert wait_for(lambda: run_js(window, "!!document.querySelector('.work .line .gear')"))
    group = next(item for item in window.view.items if item.kind == "steps")
    window.view.toggle_fold(group)
    assert wait_for(lambda: run_js(window, "!!document.querySelector('.step-row .gear.turning')"))
    assert run_js(window, "!document.querySelector('.sheen')")
    moving = json.loads(run_js(window, MOVING))
    assert moving and all(entry.startswith("gear") for entry in moving), moving
    assert any("glow" in entry for entry in moving)
    assert isinstance(group.steps[0], ToolStep)
    # Reduced motion: the gear stays still, in the middle blue.
    window._intent(json.dumps({"type": "setting", "name": "motion", "text": "off"}))
    assert wait_for(lambda: json.loads(run_js(window, MOVING)) == [])


# Every text in the window: its size, and its contrast with what is under it.
LEGIBLE = """(() => {
  const rgb = (c) => (c.match(/[\\d.]+/g) || []).map(Number);
  const lum = ([r, g, b]) => { const f = (x) => { x /= 255; return x <= 0.03928 ? x / 12.92 : ((x + 0.055) / 1.055) ** 2.4; };
    return 0.2126 * f(r) + 0.7152 * f(g) + 0.0722 * f(b); };
  const over = (top, under) => { const a = top[3] === undefined ? 1 : top[3]; return [0, 1, 2].map((i) => top[i] * a + under[i] * (1 - a)); };
  const under = (n) => { const layers = []; for (let p = n; p; p = p.parentElement) { const c = rgb(getComputedStyle(p).backgroundColor);
      if (c.length && (c[3] === undefined || c[3] > 0)) layers.push(c); if (c.length && (c[3] === undefined || c[3] === 1)) break; }
    let base = rgb(getComputedStyle(document.body).backgroundColor); for (const layer of layers.reverse()) base = over(layer, base); return base; };
  const found = [];
  for (const n of document.querySelectorAll('body *')) {
    if (n.children.length || !n.textContent.trim() || n.offsetParent === null || n.closest('[disabled], .code, .diff-rows, textarea')) continue;
    const s = getComputedStyle(n); if (parseFloat(s.opacity) === 0 || s.visibility === 'hidden') continue;
    const size = parseFloat(s.fontSize); const bg = under(n); const fg = over(rgb(s.color), bg);
    const a = lum(fg), b = lum(bg); const ratio = (Math.max(a, b) + 0.05) / (Math.min(a, b) + 0.05);
    const large = size >= 18.66 || (size >= 14 && parseInt(s.fontWeight) >= 600);
    if (size < 13) found.push(`${n.textContent.trim().slice(0, 20)}: ${size}px`);
    if (ratio < (large ? 3 : 4.5)) found.push(`${n.textContent.trim().slice(0, 20)}: ${ratio.toFixed(2)}:1`);
  }
  return found.join(' | ');
})()"""


@pytest.mark.parametrize("theme", ["dark", "light"])
def test_every_text_is_13_points_or_more_and_reads_on_its_surface(windows, theme):
    window, _ = windows("long_task", theme=theme, size=(1440, 931))
    ready(window)
    assert run_js(window, LEGIBLE) == "", "start screen"
    window._intent(
        '{"type": "send", "text": "Make the parser handle blank lines and add tests for empty input"}'
    )
    assert wait_for(lambda: window.controller.approval is not None)
    card = window.controller.approval
    assert armed(window, card)
    assert run_js(window, LEGIBLE) == "", "a question"
    window.show_panel("settings")
    assert wait_for(lambda: run_js(window, "!!document.querySelector('.settings')"))
    QTest.qWait(200)
    assert run_js(window, LEGIBLE) == "", "settings"


def test_a_diff_s_counts_sit_at_its_edge_and_its_actions_take_their_place(windows):
    window, _ = windows("long_task", size=(1440, 931))
    ready(window)
    window._intent(
        '{"type": "send", "text": "Make the parser handle blank lines and add tests for empty input"}'
    )
    assert wait_for(
        lambda: run_js(window, "!!document.querySelector('.question .diff-head .counts')")
    )
    QTest.qWait(300)
    head = rect(window, ".question .diff-head")
    counts = rect(window, ".question .diff-head .counts")
    assert head[2] - counts[2] == pytest.approx(12, abs=1)
    tools = "getComputedStyle(document.querySelector('.question .diff-head .head-tools')).opacity"
    assert run_js(window, tools) == "0"
    # Pointed at, the actions show where the counts were.
    QTest.mouseMove(proxy(window), centre(window, ".question .diff-head .path"))
    assert wait_for(lambda: run_js(window, tools) == "1")
    hidden = "getComputedStyle(document.querySelector('.question .diff-head .counts')).visibility"
    assert run_js(window, hidden) == "hidden"


def test_the_open_session_is_named_by_its_first_message_once_sent_and_a_stop_is_said_once(
    windows,
):
    import time

    from gearfifth.app.sessions import SessionRow

    window, clients = windows("edit_approved", size=(1440, 931))
    ready(window)
    current = window.view.current_session
    window.view.set_sessions(
        [SessionRow(current, "(no tasks yet)", "now", 0, int(time.time() * 1000))]
    )
    row = f'#sessions .session[data-session="{current}"] .title'
    assert wait_for(
        lambda: run_js(window, f"document.querySelector('{row}').textContent") == "New session"
    )
    client = clients[-1]
    client.silent = True
    window._intent('{"type": "send", "text": "Run the tests and fix what fails"}')
    # (The row says it whole or cut after a word; its words are the whole title.)
    assert wait_for(
        lambda: (
            run_js(window, f"document.querySelector('{row}').dataset.words")
            == "Run the tests and fix what fails"
        )
    )
    assert run_js(window, "document.querySelector('#topbar .title').textContent") == (
        "Run the tests and fix what fails"
    )
    client.receive(
        {
            "id": client._ids["send"],
            "result": {"stop": "cancelled", "changed_files": [], "commands": []},
        }
    )
    said = "(document.querySelector('.item.outcome') || {}).textContent || ''"
    assert wait_for(lambda: "Stopped by you" in run_js(window, said))
    assert "stopped by you" not in run_js(window, said)


def test_the_model_menu_s_server_addresses_are_quiet_text(windows):
    from gearfifth.app.picker import menu_view

    window, _ = windows("edit_approved", size=(1440, 931))
    ready(window)
    menu = {
        "current": "vllm/coder",
        "groups": [
            {
                "name": "vllm",
                "label": "vLLM",
                "address": "http://127.0.0.1:8000/v1",
                "kind": "configured",
                "state": "listed",
                "rows": [{"reference": "vllm/coder", "model": "coder", "in_use": True}],
            }
        ],
    }
    window.view.set_models(open=True, loading=False, menu=menu_view(menu))
    address = "document.querySelector('#models .group .where')"
    assert wait_for(lambda: run_js(window, f"!!{address}"))
    assert run_js(window, f"{address}.getBoundingClientRect().height") < 24
    assert run_js(window, f"getComputedStyle({address}).backgroundColor") == "rgba(0, 0, 0, 0)"


def test_the_count_of_changed_files_under_a_reply_opens_them(windows):
    window, clients = windows("edit_approved", size=(1440, 931))
    ready(window)
    changed_files(window, clients[-1])
    window._intent('{"type": "send", "text": "Change value.txt to new"}')
    assert wait_for(lambda: window.controller.approval is not None)
    window.controller.answer(window.controller.approval, "once")
    facts = ".assistant-item .actions-bar .facts.opens"
    assert wait_for(lambda: run_js(window, f"!!document.querySelector('{facts}')"))
    assert "file edited" in run_js(window, f"document.querySelector('{facts}').textContent")
    click(window, facts)
    assert wait_for(lambda: window.view.work.open and window.view.work.view == "changes")


def test_one_short_title_names_the_session_in_the_bar_the_list_and_the_window(windows):
    import time

    from gearfifth.app.sessions import SessionRow

    window, clients = windows("edit_approved", size=(1440, 931))
    ready(window)
    current = window.view.current_session
    window.view.set_sessions(
        [SessionRow(current, "(no tasks yet)", "now", 0, int(time.time() * 1000))]
    )
    assert window.windowTitle() == "Gear Fifth"
    client = clients[-1]
    client.silent = True
    message = (
        "Make the parser handle blank lines and add tests for empty input. Keep the old behaviour"
        " for None, do not touch the CLI, and when you are done tell me which files changed."
    )
    window._intent(json.dumps({"type": "send", "text": message}))
    title = "Make the parser handle blank lines and add tests for empty input"
    bar = "document.querySelector('#topbar .title').textContent"
    assert wait_for(lambda: run_js(window, bar) == title)
    assert window.windowTitle() == f"{title} — Gear Fifth"
    # The list is narrower: the same title, cut after a whole word.
    row = run_js(
        window, f"document.querySelector('.session[data-session=\"{current}\"] .title').textContent"
    )
    assert row.endswith("…") and title.startswith(row[:-1]) and title[len(row) - 1] == " "
    # Its full words in its tooltip; the conversation keeps the whole message.
    tip_words = f"document.querySelector('.session[data-session=\"{current}\"] .title').dataset.fit"
    assert run_js(window, tip_words).startswith(title)
    assert run_js(window, "document.querySelector('.user .bubble').textContent") == message


def test_the_message_box_says_the_token_count_in_the_terminals_words(windows):
    window, _ = windows("edit_approved")
    ready(window)
    shown = "document.querySelector('.composer .chip.context').textContent"
    window.view.set_status(context_tokens=1300, context_window=None)
    assert wait_for(lambda: run_js(window, shown) == "1.3k tokens")
    window.view.set_status(context_tokens=3400, context_window=1_000_000)
    assert wait_for(lambda: run_js(window, shown) == "3.4k of 1M tokens")


def test_a_failed_command_shows_the_sandbox_s_note_under_its_output(windows):
    window, clients = windows("edit_approved", size=(1440, 931))
    ready(window)
    client = clients[-1]
    client.silent = True
    window._intent('{"type": "send", "text": "Copy the file into /etc"}')
    note = (
        "The sandbox blocked a file write outside the project folder: /etc/hosts\n"
        "Run it in the terminal yourself, or allow the path in [sandbox] write_paths."
    )
    for kind in (
        {
            "type": "tool_call_requested",
            "call": {"id": "s1", "name": "shell", "arguments": {"command": "cp a /etc"}},
        },
        {"type": "tool_started", "call_id": "s1", "tool": "shell", "summary": "Run: cp a /etc"},
        {
            "type": "tool_finished",
            "result": {
                "call_id": "s1",
                "status": "failed",
                "output": "cp: /etc/a: Operation not permitted\nexit 1",
                "error": {"code": "io", "message": "Command exited with status 1"},
                "exit_code": 1,
                "sandbox_note": note,
            },
        },
    ):
        client.receive({"event": {"kind": kind}})
    assert wait_for(lambda: any(step.sandbox for step in window.view.steps()))
    group = next(item for item in window.view.items if item.kind == "steps")
    if group.folded:
        window.view.toggle_fold(group)
    assert wait_for(lambda: run_js(window, "!!document.querySelector('.step-row')"))
    run_js(window, "document.querySelector('.step-row').click(); 1")
    box = ".step-detail .sandbox-note"
    assert wait_for(lambda: run_js(window, f"!!document.querySelector('{box}')"))
    lines = run_js(
        window, f"[...document.querySelectorAll('{box} .line')].map(n => n.textContent).join('|')"
    )
    assert lines.split("|") == note.split("\n")
    # Under the output, in the quiet warning tone.
    after = run_js(
        window,
        f"document.querySelector('.step-detail .output').compareDocumentPosition(document.querySelector('{box}')) & 4",
    )
    assert after == 4
    # The app's warning ink (--amber-ink, #7a4b00 in light).
    tone = run_js(window, f"getComputedStyle(document.querySelector('{box}')).color")
    assert tone == "rgb(122, 75, 0)"


def test_jump_to_a_saved_hunk_by_keyboard_without_changing_the_patch(windows):
    window, clients = windows("edit_approved", size=(1000, 720))
    ready(window)
    client = clients[-1]
    client.silent = True
    session = window.controller.session_id
    first, second = (f"{session}:{i}" for i in (1, 2))
    window.controller.open_work("timelines")

    def respond(action, result, path=None):
        def request():
            return next(
                (
                    r
                    for r in reversed(client.requests)
                    if r[1] == "timelines" and r[2]["action"] == action and r[2].get("path") == path
                ),
                None,
            )

        assert wait_for(request)
        client.receive({"id": request()[0], "result": result})

    def shown(selector):
        return run_js(window, f"!!document.querySelector({json.dumps(selector)})")

    respond(
        "graph",
        {
            "current": session,
            "heads": [{"session": session, "name": "Main", "node": second}],
            "nodes": [
                {"id": first, "parent": None, "session": session, "seq": 1, "label": "Before"},
                {"id": second, "parent": first, "session": session, "seq": 2, "label": "After"},
            ],
        },
    )
    open_changes = '[data-timeline-action="parent-changes"]'
    assert wait_for(lambda: shown(open_changes))
    click(window, open_changes)
    endpoints = {"before": first, "after": second}
    respond("compare", {**endpoints, "files": [{"path": "saved.txt", "status": "modified"}]})
    assert wait_for(lambda: shown("[data-timeline-file]"))
    click(window, "[data-timeline-file]")
    lines = [
        "@@ -1,80 +1,2 @@",
        *[f"-row {i}" for i in range(80)],
        "+@@ -4 +4 @@",
        "+new",
        "@@ -130 +52 @@",
        "-old tail",
        "+saved tail",
    ]
    respond("compare", {**endpoints, "path": "saved.txt", "lines": lines}, "saved.txt")
    jump = "select[aria-label='Jump to hunk']"
    assert wait_for(lambda: shown(".tl-patch"))
    assert shown(jump)
    assert run_js(window, f"document.querySelector({json.dumps(jump)}).options.length") == 3
    run_js(window, "document.querySelector('.tl-patch').focus(); 1")
    QTest.keyClick(proxy(window), Qt.Key.Key_Backtab)
    assert wait_for(
        lambda: (
            run_js(window, "document.activeElement.getAttribute('aria-label')") == "Jump to hunk"
        )
    )
    QTest.keyClicks(proxy(window), "2")
    assert wait_for(
        lambda: run_js(
            window,
            "document.activeElement.matches('.tl-patch') && document.activeElement.scrollTop > 0",
        )
    )
    assert (
        run_js(window, "document.querySelector('.tl-patch').textContent") == "\n".join(lines) + "\n"
    )
    assert run_js(
        window,
        """(() => {
        const p = document.querySelector('.tl-patch'), r = p.getBoundingClientRect();
        const t = p.querySelectorAll('.tl-hunk')[1].getBoundingClientRect();
        return t.top >= r.top && t.bottom <= r.bottom;
    })()""",
    )


def test_usage_shows_all_of_a_long_context_report_and_keeps_it_open(windows):
    window, clients = windows("edit_approved", size=(1440, 900))
    ready(window)
    client = clients[-1]
    client.silent = True
    report = "\n".join(
        [
            "Context · local inspection; no model request",
            "  system bytes: 1052",
            "  conversation bytes: 3975",
            "  tools bytes: 7394",
            "tool results: 19 saved · 0 repeated results",
            *[f"  read read-{i:02d}: 94 saved bytes" for i in range(19)],
        ]
    )
    client.steps.append(
        {
            "used": False,
            "request": {"method": "command", "params": {"text": "/details context"}},
            "packets": [{"id": "$self", "result": {"text": report + "\n"}}],
        }
    )

    def press(selector):
        run_js(window, f"document.querySelector({json.dumps(selector)}).scrollIntoView(); 1")
        click(window, selector)

    def shown():
        return run_js(window, "document.querySelector('#overlay .output pre').textContent")

    last_lines = "\n".join(report.split("\n")[-12:])
    more = "#overlay .output .more"
    window.view.set_status(context_tokens=100, context_window=1000)
    assert wait_for(lambda: run_js(window, "!document.querySelector('button.context').hidden"))
    press("button.context")
    assert wait_for(lambda: run_js(window, "!!document.querySelector('#overlay .context-card')"))
    press("#overlay .context-card .link-button")
    assert wait_for(lambda: run_js(window, f"!!document.querySelector({json.dumps(more)})"))
    assert shown() == last_lines
    press(more)
    assert wait_for(lambda: shown() == report)
    assert run_js(window, f"document.querySelector({json.dumps(more)}).textContent") == (
        "Show the last lines only"
    )
    # The report stays expanded when the context message changes.
    note = "Context details can be read when the step ends."
    window.view.set_work(context_message=note)
    assert wait_for(
        lambda: run_js(
            window, "document.querySelector('#overlay .context-body').textContent"
        ).endswith(note)
    )
    assert shown() == report
    press(more)
    assert wait_for(lambda: shown() == last_lines)
    press("#overlay .output .tools button")
    assert wait_for(lambda: QApplication.clipboard().text() == report)
    assert window.page.console == [] and not client.sent("send")


@pytest.mark.parametrize("compact", [False, True])
def test_session_search_keeps_the_match_and_the_keyboard_in_the_sidebar(windows, compact):
    import time

    from gearfifth.app.sessions import SessionRow

    window, clients = windows("edit_approved", size=(1024, 700))
    ready(window)
    now = int(time.time() * 1000)
    window.view.set_sessions(
        [
            SessionRow(
                "first",
                "Investigate all the paths through the retry queue and fix the filter",
                "",
                1,
                now,
            ),
            SessionRow("FILTER-02", "Review search options", "", 1, now),
        ]
    )
    if compact:
        window.controller.open_work("changes")
        assert wait_for(
            lambda: run_js(window, "document.querySelector('.rail .sessions').offsetWidth > 0")
        )
        assert run_js(window, "document.querySelector('.rail .find').dataset.keys") in (
            "⌘F",
            "Ctrl+F",
        )
        assert run_js(window, "document.querySelector('.rail .new').dataset.keys") in (
            "⌘N",
            "Ctrl+N",
        )
        click(window, ".rail .sessions")
        # Qt delivers the click to Chromium asynchronously. A hidden input
        # has a zero-sized rectangle, so measuring it now can click (0, 0).
        assert wait_for(
            lambda: run_js(
                window, "document.querySelector('#sidebar .search input').offsetWidth > 0"
            )
        )
    field = "#sidebar .search input"
    click(window, field)
    assert wait_for(lambda: run_js(window, "document.activeElement.matches('#sidebar input')"))
    QTest.keyClicks(proxy(window), "fil")
    assert wait_for(lambda: run_js(window, "document.activeElement.value") == "fil")
    window.post({**window._snapshot(), "draft": "Draft refreshed during search"})
    assert wait_for(
        lambda: (
            run_js(window, "document.querySelector('.composer textarea').value")
            == "Draft refreshed during search"
        )
    )
    assert run_js(window, "document.activeElement.value") == "fil"
    QTest.keyClicks(proxy(window), "ter")
    # Both the prefix and the full search match the same two sessions.
    assert wait_for(
        lambda: (
            run_js(
                window,
                "[...document.querySelectorAll('#sessions .session mark')].map(m => m.textContent.toLowerCase()).join(',')",
            )
            == "filter,filter"
        )
    )
    assert run_js(
        window,
        """[...document.querySelectorAll('#sessions .session mark')].every(m =>
      m.textContent.toLowerCase() === 'filter' && m.getBoundingClientRect().right <=
      m.closest('.title').getBoundingClientRect().right + 1)""",
    )
    assert run_js(
        window,
        "document.querySelector('[data-session=first] .title').dataset.words.endsWith('fix the filter')",
    )
    for key, expected in (
        (Qt.Key.Key_Down, "first"),
        (Qt.Key.Key_Down, "FILTER-02"),
        (Qt.Key.Key_Up, "first"),
    ):
        QTest.keyClick(proxy(window), key)
        assert wait_for(
            lambda: run_js(window, "document.activeElement.dataset.session") == expected
        )
    QTest.keyClick(proxy(window), Qt.Key.Key_Escape)
    assert wait_for(lambda: run_js(window, "document.activeElement.value") == "filter")
    QTest.keyClick(proxy(window), Qt.Key.Key_Escape)
    assert wait_for(
        lambda: run_js(
            window,
            "document.activeElement.matches('#sidebar input') && !document.activeElement.value",
        )
    )
    QTest.keyClick(proxy(window), Qt.Key.Key_Escape)
    target = ".rail .sessions" if compact else ".composer textarea"
    assert wait_for(lambda: run_js(window, f"document.activeElement.matches('{target}')"))
    assert not clients[0].sent("cancel") and not window.page.console


def test_session_actions_keep_titles_steady_and_workspace_stays_visible(windows):
    import time

    from gearfifth.app.sessions import SessionRow

    window, _ = windows("edit_approved", size=(1024, 700))
    ready(window)
    now = int(time.time() * 1000)
    window.view.set_sessions(
        [
            SessionRow(f"s{i}", f"Run {i} and validate the session history", "", 1, now)
            for i in range(50)
        ]
    )
    assert wait_for(lambda: run_js(window, "!!document.querySelector('[data-session=s49]')"))
    footer = rect(window, "#sidebar .workspace")
    title = "[data-session=s49] .title"
    run_js(
        window, "document.querySelector('[data-session=s49]').scrollIntoView({block:'nearest'}); 1"
    )
    before = rect(window, title)
    click(window, "#sidebar .search input")
    QTest.keyClicks(proxy(window), "Run 5 ")
    assert wait_for(
        lambda: run_js(window, "document.querySelectorAll('#sessions .session').length == 1")
    )
    QTest.keyClick(proxy(window), Qt.Key.Key_Escape)
    assert wait_for(lambda: run_js(window, "!!document.querySelector('[data-session=s49]')"))
    assert rect(window, title) == before
    run_js(window, "document.querySelector('[data-session=s49] .more-actions').focus(); 1")
    assert rect(window, title) == before
    assert rect(window, "#sidebar .workspace") == footer and before[3] <= footer[1]
    click(window, "[data-session=s49] .more-actions")
    assert wait_for(lambda: run_js(window, "!!document.querySelector('.menu')"))
    assert rect(window, title) == before
    QTest.keyClick(proxy(window), Qt.Key.Key_Escape)
    assert wait_for(
        lambda: run_js(window, "document.activeElement.matches('[data-session=s49] .more-actions')")
    )
    click(window, "#sidebar .workspace .folder")
    assert wait_for(lambda: run_js(window, "!!document.querySelector('.menu-title.path')"))
    assert rect(window, ".menu-title.path")[3] < footer[1]
    click(window, "#sidebar .workspace .folder")
    assert wait_for(lambda: run_js(window, "!document.querySelector('.menu-title.path')"))
    assert not window.page.console


def test_checkpoint_summary_expands_and_requests_all_intervening_steps(windows):
    window, clients = windows("edit_approved", size=(1440, 900))
    ready(window)
    client = clients[-1]
    client.silent = True
    source = window.controller.session_id
    root, read, edit = (f"{source}:{n}" for n in range(1, 4))
    window.controller.open_work("timelines")
    assert wait_for(lambda: client.sent("timelines"))
    request = next(item for item in client.requests if item[1] == "timelines")
    nodes = [
        dict(id=root, parent=None, session=source, seq=1, label="Start"),
        dict(id=read, parent=root, session=source, seq=2, label="Read", activity_only=True),
        dict(id=edit, parent=read, session=source, seq=3, label="Edit", summary_parent=root),
    ]
    graph = {
        "current": source,
        "heads": [{"session": source, "name": "Main", "node": edit}],
        "nodes": nodes,
    }
    client.receive({"id": request[0], "result": graph})
    toggle = "[data-timeline-action=detail]"

    def shown(selector):
        return run_js(window, f"!!document.querySelector({json.dumps(selector)})")

    middle = f'[data-checkpoint="{read}"]'
    assert wait_for(lambda: shown(toggle))
    assert not shown(middle)
    click(window, toggle)
    assert wait_for(lambda: shown(middle))
    click(window, toggle)
    assert wait_for(lambda: not shown(middle))
    click(window, "[data-timeline-action=steps]")
    assert wait_for(
        lambda: any(
            name == "timelines"
            and fields.get("checkpoint") == edit
            and fields.get("grouped") is True
            for _, name, fields in client.requests
        )
    )


def test_work_width_button_restores_custom_width_across_views(windows, tmp_path):
    path = tmp_path / "width-button.json"
    window, _ = windows("long_task", size=(1728, 1117), settings_path=path)
    ready(window)
    window.controller.open_work("activity")
    toggle = '#work .work-head [data-key="widen"]'

    def label(text):
        return (
            run_js(window, f"document.querySelector('{toggle}')?.getAttribute('aria-label')")
            == text
        )

    assert wait_for(lambda: label("Widen panel"))
    run_js(window, "document.querySelector('#work .resize').focus(); 1")
    QTest.keyClick(proxy(window), Qt.Key.Key_Left)
    assert wait_for(lambda: abs(box(window, "#work")[1] - 555) <= 1)
    for view in ("changes", "timelines", "activity"):
        click(window, toggle)
        assert wait_for(lambda: label("Narrow panel") and box(window, "#work")[1] > 555)
        window.controller.open_work(view)
        assert wait_for(
            lambda: run_js(window, "document.querySelector('#work').dataset.view") == view
        )
        click(window, toggle)
        assert wait_for(lambda: label("Widen panel") and abs(box(window, "#work")[1] - 555) <= 1)
    assert json.loads(path.read_text())["work_width"] == 555
    window.resize(940, 800)
    assert wait_for(lambda: run_js(window, f"document.querySelector('{toggle}').hidden"))
