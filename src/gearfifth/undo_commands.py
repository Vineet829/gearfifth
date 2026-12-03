"""The /undo command: undo the latest task, or go back to before an earlier one.

``/undo`` puts back the latest task's files. ``/undo list`` shows a short
numbered list and, in the terminal, waits for one number, then (when both make
sense) for 1 files, 2 conversation or 3 both. Frontends without a terminal type
the same answers as arguments: ``/undo 2``, ``/undo 2 conversation``.
"""

from __future__ import annotations

from .approval_review import display_path
from .presentation import sanitize

USAGE = "Use /undo, /undo list, or /undo NUMBER [files|conversation|both]"
KINDS = {"1": "files", "2": "conversation", "3": "both"}
SHOWN_FILES = 10


def _count(number: int, word: str) -> str:
    return f"{number} {word}{'' if number == 1 else 's'}"


def list_text(choices: list[dict]) -> str:
    lines = ["Undo · newest first"]
    for item in choices:
        parts = [sanitize(item["title"], exact=True)]
        parts.append(_count(item["files"], "file") if item["files"] else "no file changes")
        if item["unsaved"]:
            parts.append("some command changes were not saved")
        if item["undone"]:
            parts.append("undone")
        lines.append(f"  {item['number']}  " + " · ".join(parts))
    return "\n".join(lines)


def options(item: dict) -> list[str]:
    """What going back to before an entry can restore."""
    files = item["kind"] == "restore" or item["files"] > 0
    found = (["files"] if files else []) + (["conversation"] if item["conversation"] else [])
    return found + (["both"] if len(found) == 2 else [])


async def ask(commands, question: str) -> str | None:
    """The next line typed in the terminal, or None when the frontend has no terminal."""
    prompt = getattr(commands.terminal, "prompt", None)
    if prompt is None or getattr(commands.terminal, "json_mode", False):
        return None
    commands.show(question)
    return ((await prompt()) or "").strip()


def nothing_undone(commands, reply: str) -> None:
    if reply and not reply.isdigit() and hasattr(commands.terminal, "draft"):
        # Text typed instead of a number is a message; keep it for the next prompt.
        commands.terminal.draft = reply
        commands.show("Nothing was undone. Your text is back in the message box.")
    else:
        commands.show("Nothing was undone.")


async def undo_command(commands, argument: str) -> None:
    words = argument.split(maxsplit=2)
    agent = commands.agent
    if not words:
        show_result(commands, await commands.run_cancellable(agent.undo), "files")
        return
    if len(words) == 3 and words[0].isdigit() and words[1] == "file":
        value = await commands.run_cancellable(
            agent.undo, choice=int(words[0]), selected_file=words[2]
        )
        show_result(commands, value, "files")
        return
    if len(words) == 2 and words[1] == "file":
        raise ValueError("Use /undo NUMBER file PATH, giving the path relative to the workspace")
    if len(words) > 2 or words[0] == "list" and len(words) > 1:
        raise ValueError(USAGE)
    choices = await agent.undo_choices()
    if not choices:
        commands.show("Nothing to undo yet.")
        return
    if words[0] == "list":
        commands.show(list_text(choices))
        reply = await ask(commands, f"Type a number from 1 to {len(choices)}; Enter alone cancels.")
        if reply is None:
            commands.show(
                "Choose with /undo NUMBER for its files, /undo NUMBER conversation, "
                "or /undo NUMBER both."
            )
            return
        if reply not in {str(item["number"]) for item in choices}:
            nothing_undone(commands, reply)
            return
        choice = int(reply)
    else:
        try:
            choice = int(words[0])
        except ValueError:
            raise ValueError(USAGE) from None
    item = next((item for item in choices if item["number"] == choice), None)
    if item is None:
        raise ValueError(f"Choose a number from 1 to {len(choices)}; /undo list shows them")
    available = options(item)
    if len(words) == 2:
        restore = KINDS.get(words[1], words[1])
        if restore not in {"files", "conversation", "both"}:
            raise ValueError(USAGE)
    elif len(available) <= 1:
        restore = available[0] if available else "files"
    else:
        title = sanitize(item["title"], exact=True)
        commands.show(f'Go back to before "{title}":\n  1  files   2  conversation   3  both')
        reply = await ask(commands, "Type 1, 2 or 3; Enter alone cancels.")
        if reply is None:
            restore = "files"
        elif reply not in KINDS:
            nothing_undone(commands, reply)
            return
        else:
            restore = KINDS[reply]
    value = await commands.run_cancellable(agent.undo, choice=choice, restore=restore)
    show_result(commands, value, restore)


def show_result(commands, value: dict, restore: str) -> None:
    workspace = commands.workspace()
    restored = [display_path(path, workspace) for path in value.get("restored", [])]
    lines = []
    if restore != "conversation":
        if restored:
            shown = ", ".join(restored[:SHOWN_FILES])
            more = len(restored) - SHOWN_FILES
            lines.append("Restored files: " + shown + (f" and {more} more" if more > 0 else ""))
        else:
            lines.append("No files needed restoring.")
    if value.get("kept"):
        lines.append(
            f"Kept {_count(len(value['kept']), 'folder')} that hold files undo does not save: "
            + ", ".join(value["kept"][:SHOWN_FILES])
        )
    if value.get("unsaved"):
        lines.append(
            f"{_count(value['unsaved'], 'command')} ran without a saved workspace, "
            "so what they changed stays."
        )
    if value.get("conversation"):
        lines.append(
            f'The conversation is back to before "{sanitize(value["title"], exact=True)}".'
        )
    commands.show("\n".join(lines))
