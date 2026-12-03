"""A checkpoint's plain task composer has its own draft and dispatch destination."""

import asyncio
from types import SimpleNamespace

import pytest
from prompt_toolkit.buffer import Buffer
from prompt_toolkit.document import Document
from prompt_toolkit.keys import Keys
from prompt_toolkit.layout.controls import BufferControl

from gearfifth.commands import command_text, timeline_run_input
from gearfifth.protocol import GearFifthError
from gearfifth.terminal import Terminal, command_during_task


@pytest.fixture
def editor(tmp_path):
    term = Terminal(tmp_path, "build", json_mode=True)
    notes, messages, work = [], [], []
    original = Document("An unsent draft on Main", 3)
    buffer = Buffer(document=original)
    term._composer_control = BufferControl(buffer)
    term.session = SimpleNamespace(
        default_buffer=buffer,
        app=SimpleNamespace(
            invalidate=lambda: None,
            create_background_task=work.append,
            is_done=False,
            layout=SimpleNamespace(is_searching=False),
        ),
    )
    term.screen = SimpleNamespace(
        panel=SimpleNamespace(
            session_id="main",
            close_overlay=lambda: False,
            leave=lambda: None,
            status_item=lambda: [],
        ),
        panel_has_keys=lambda: False,
        wait=lambda future: future,
    )
    term.output = SimpleNamespace(user_message=messages.append, live_input=lambda *args: None)
    term.notice = notes.append
    return SimpleNamespace(
        term=term, buffer=buffer, original=original, notes=notes, messages=messages, work=work
    )


async def prompt(term):
    waiting = asyncio.create_task(term.prompt())
    await asyncio.sleep(0)
    assert term._waiting_for_prompt
    return waiting


def key(editor, code):
    term = editor.term
    bindings = [b for b in term._keys().get_bindings_for_keys((code,)) if b.filter()]
    assert term.session.default_buffer is term._composer_control.buffer
    bindings[-1].handler(
        SimpleNamespace(current_buffer=term.session.default_buffer, app=term.session.app)
    )


@pytest.mark.parametrize(
    ("action", "target", "verb", "label", "placeholder", "hint"),
    [
        (
            "start",
            "sibling:19",
            "start",
            "New agent",
            "Describe the task for this agent…",
            "start agent",
        ),
        (
            "assign",
            "sibling",
            "run",
            "Assign task",
            "Describe the task for this branch…",
            "assign task",
        ),
    ],
)
@pytest.mark.parametrize("task", ["/quit", "  /review the code\nKeep the indentation:\n    x  \n"])
async def test_idle_composer_hides_the_internal_command_and_preserves_the_exact_task(
    editor, task, action, target, verb, label, placeholder, hint
):
    term, buffer = editor.term, editor.buffer
    waiting = await prompt(term)
    assert term.prepare_timeline_command("main", target, action)
    branch = term.session.default_buffer
    assert not branch.text and branch.cursor_position == 0
    assert term._prompt_label()[0][1].strip() == label + " ›"
    assert term._placeholder()[0][1] == placeholder
    assert term._key_hints() == [("Enter", hint), ("Esc", "cancel")]
    branch.insert_text(task)
    assert not term._menu_open()
    key(editor, Keys.ControlM)
    command = await waiting
    assert (
        timeline_run_input(command)
        and command_text(command) == f"/timelines {verb} {target} " + task
    )
    assert buffer.document == editor.original and buffer.cursor_position == 3
    assert not editor.messages and not buffer.history.get_strings()
    following = await prompt(term)
    term.input_task.set_result("A normal message for Main")
    assert await following == "A normal message for Main"
    assert editor.messages == ["A normal message for Main"]


@pytest.mark.parametrize(
    ("typed", "button"),
    [("cancel this", Keys.Escape), (" \n ", Keys.ControlM), ("", Keys.ControlD)],
)
async def test_cancel_or_blank_submission_restores_the_draft_without_waking_the_main_prompt(
    editor, typed, button
):
    term = editor.term
    waiting = await prompt(term)
    assert term.prepare_timeline_command("main", "main:1", "start")
    term.session.default_buffer.insert_text(typed)
    key(editor, button)
    assert term._timeline_assignment is None and not term.input_task.done()
    assert editor.buffer.document == editor.original and not editor.work and not editor.messages
    term.input_task.set_result("")
    await waiting


@pytest.mark.parametrize(
    "point",
    [None, "main", "main:0", "main:+2", "main:01", "bad/path:5", "main:1-2", "main:2\n/quit"],
)
async def test_malformed_checkpoint_identifiers_never_replace_the_original_document(editor, point):
    term = editor.term
    waiting = await prompt(term)
    with pytest.raises(GearFifthError):
        term.prepare_timeline_command("main", point, "start")
    assert term._timeline_assignment is None and editor.buffer.document == editor.original
    term.input_task.set_result("")
    await waiting


async def test_running_submission_goes_to_the_immediate_branch_command_and_refuses_a_different_turn(
    editor,
):
    term, buffer = editor.term, editor.buffer
    sent = []

    async def dispatch(command):
        assert command_during_task(command)[0] == "now"
        sent.append(command)

    async with term.running(asyncio.Event(), steer=dispatch):
        assert term.prepare_timeline_command("main", "root:5", "start")
        assert not term.session.default_buffer.text and "New agent" in term._prompt_label()[0][1]
        task = "/quit\n  Actually describe this file.  "
        term.session.default_buffer.insert_text(task)
        key(editor, Keys.ControlM)
        await editor.work.pop()
        assert sent == ["/timelines start root:5 " + task]
        assert buffer.document == editor.original and not editor.messages
        assert term.prepare_timeline_command("main", "root:5", "start")
        term.session.default_buffer.insert_text("Do not deliver a stale task")
        key(editor, Keys.ControlM)
    async with term.running(asyncio.Event(), steer=dispatch):
        await editor.work.pop()
    assert len(sent) == 1 and not editor.messages and buffer.document == editor.original


@pytest.mark.parametrize(("action", "target"), [("start", "root:3"), ("assign", "sibling")])
async def test_foreground_ending_mid_input_does_not_turn_the_remaining_keystrokes_into_main_chat(
    editor,
    action,
    target,
):
    term, buffer = editor.term, editor.buffer
    main = Document("", 0)
    buffer.set_document(main)
    async with term.running(asyncio.Event(), steer=lambda text: None):
        assert term.prepare_timeline_command("main", target, action)
        term.session.default_buffer.insert_text("/quit\nNew agent only")
    assert term._timeline_task_input() and term.draft == ""
    waiting = await prompt(term)
    term.session.default_buffer.insert_text(" even after Main finishes.")
    key(editor, Keys.ControlM)
    assert not term.input_task.done() and buffer.document == main
    assert not editor.messages and not editor.work
    term.input_task.set_result("")
    await waiting


async def test_running_form_keeps_its_shortcuts_and_an_approval_return_key_cannot_start_an_agent(
    editor, monkeypatch
):
    term, buffer = editor.term, editor.buffer
    monkeypatch.setattr("gearfifth.terminal.terminal_columns", lambda output: 42)
    cancel = asyncio.Event()
    async with term.running(cancel, steer=lambda text: None):
        assert term.prepare_timeline_command("main", "root:3", "start")
        assert "Enter start agent · Esc cancel" in "".join(text for _, text in term._footer())
        branch = term.session.default_buffer
        branch.set_document(Document("unfinished task", 0))
        key(editor, Keys.ControlD)
        assert branch.text == "nfinished task" and not cancel.is_set()
        term._answer_rest.start("y")
        term._answer_rest.draft = branch.text
        key(editor, Keys.ControlM)
        assert term._timeline_task_input() and not editor.work
        key(editor, Keys.Escape)
        assert buffer.document == editor.original


async def test_new_agent_history_and_undo_stay_out_of_main_and_main_keeps_its_undo(editor):
    term, main = editor.term, editor.buffer
    main.history.append_string("previous message for Main")
    main.set_document(Document("earlier edit in Main", 5))
    main.save_to_undo_stack()
    main.set_document(editor.original)
    waiting = await prompt(term)
    assert term.prepare_timeline_command("main", "root:2", "start")
    branch = term.session.default_buffer
    assert branch is not main and not branch.history.get_strings()
    branch.insert_text("private wording only for the branch")
    branch.save_to_undo_stack()
    branch.insert_text("!")
    key(editor, Keys.Escape)
    assert term.session.default_buffer is main and main.document == editor.original
    main.undo()
    assert main.document == Document("earlier edit in Main", 5)
    main.redo()
    assert main.document == editor.original and main.history.get_strings() == [
        "previous message for Main"
    ]
    term.input_task.set_result("")
    await waiting
