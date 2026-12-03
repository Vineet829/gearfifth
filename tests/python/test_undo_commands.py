"""The /undo command: one number per choice in the terminal, typed arguments elsewhere."""

import io
from types import SimpleNamespace

import pytest

from gearfifth.commands import SessionCommands
from gearfifth.presentation import Presenter

CHOICES = [
    {
        "number": 1,
        "kind": "task",
        "seq": 30,
        "title": "Rename the config keys",
        "files": 2,
        "unsaved": 0,
        "undone": False,
        "conversation": True,
    },
    {
        "number": 2,
        "kind": "restore",
        "seq": 25,
        "title": 'Undo back to before "Add parser tests"',
        "files": 1,
        "unsaved": 0,
        "undone": False,
        "conversation": False,
    },
    {
        "number": 3,
        "kind": "task",
        "seq": 12,
        "title": "Add parser tests",
        "files": 1,
        "unsaved": 1,
        "undone": True,
        "conversation": True,
    },
    {
        "number": 4,
        "kind": "task",
        "seq": 1,
        "title": "Explain the build script",
        "files": 0,
        "unsaved": 0,
        "undone": False,
        "conversation": True,
    },
]


class Agent:
    def __init__(self, workspace):
        self.workspace = workspace
        self.mode = "build"
        self.extension_commands = {}
        self.calls = []

    async def undo_choices(self):
        return CHOICES

    async def undo(self, cancel, choice=None, restore="files"):
        self.calls.append((choice, restore))
        title = next((item["title"] for item in CHOICES if item["number"] == choice), "")
        restored = [] if restore == "conversation" else [str(self.workspace / "src/app.py")]
        return {
            "restored": restored,
            "kept": [],
            "unsaved": 0,
            "title": title,
            "conversation": restore != "files",
        }


def runner(tmp_path, answers=None):
    output = io.StringIO()
    agent = Agent(tmp_path)
    terminal = SimpleNamespace(mode="build", screen=None, active_cancel=None, draft="")
    if answers is not None:
        replies = iter(answers)

        async def prompt():
            return next(replies)

        terminal.prompt = prompt
    commands = SessionCommands(
        agent, {"workspace": str(tmp_path)}, None, None, Presenter(output=output), terminal, None
    )
    return commands, output, agent, terminal


LIST = (
    "Undo · newest first\n"
    "  1  Rename the config keys · 2 files\n"
    '  2  Undo back to before "Add parser tests" · 1 file\n'
    "  3  Add parser tests · 1 file · some command changes were not saved · undone\n"
    "  4  Explain the build script · no file changes\n"
)


async def test_the_list_takes_one_number_then_one_number_for_what_to_restore(tmp_path):
    commands, output, agent, _ = runner(tmp_path, ["3", "3"])
    await commands.run("/undo list")
    assert agent.calls == [(3, "both")]
    assert output.getvalue() == (
        LIST
        + "Type a number from 1 to 4; Enter alone cancels.\n"
        + 'Go back to before "Add parser tests":\n'
        + "  1  files   2  conversation   3  both\n"
        + "Type 1, 2 or 3; Enter alone cancels.\n"
        + "Restored files: src/app.py\n"
        + 'The conversation is back to before "Add parser tests".\n'
    )


@pytest.mark.parametrize(
    ("answer", "call"),
    [("2", (2, "files")), ("4", (4, "conversation"))],
)
async def test_an_entry_with_one_thing_to_restore_needs_no_second_question(tmp_path, answer, call):
    commands, output, agent, _ = runner(tmp_path, [answer])
    await commands.run("/undo list")
    assert agent.calls == [call]
    assert "1  files   2  conversation" not in output.getvalue()


async def test_enter_alone_or_other_text_undoes_nothing_and_keeps_the_text(tmp_path):
    commands, output, agent, terminal = runner(tmp_path, [""])
    await commands.run("/undo list")
    assert agent.calls == [] and output.getvalue().endswith("Nothing was undone.\n")
    commands, output, agent, terminal = runner(tmp_path, ["fix the parser instead"])
    await commands.run("/undo list")
    assert agent.calls == [] and terminal.draft == "fix the parser instead"
    assert output.getvalue().endswith("Nothing was undone. Your text is back in the message box.\n")


async def test_without_a_terminal_the_same_choices_are_typed_as_arguments(tmp_path):
    commands, output, agent, _ = runner(tmp_path)
    await commands.run("/undo list")
    assert output.getvalue() == LIST + (
        "Choose with /undo NUMBER for its files, /undo NUMBER conversation, or /undo NUMBER both.\n"
    )
    await commands.run("/undo 3 conversation")
    await commands.run("/undo 1 3")
    await commands.run("/undo 1")
    assert agent.calls == [(3, "conversation"), (1, "both"), (1, "files")]


@pytest.mark.parametrize("argument", ["7", "x", "1 everything", "list 2", "1 2 3"])
async def test_a_wrong_choice_shows_how_to_choose(tmp_path, argument):
    commands, output, agent, _ = runner(tmp_path)
    await commands.run("/undo " + argument)
    assert agent.calls == []
    assert output.getvalue() in {
        "Use /undo, /undo list, or /undo NUMBER [files|conversation|both]\n",
        "Choose a number from 1 to 4; /undo list shows them\n",
    }
