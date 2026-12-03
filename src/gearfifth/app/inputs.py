"""The message box's helpers: earlier inputs and the ``/`` menu. No Qt here."""

from __future__ import annotations

from dataclasses import dataclass

from ..commands import COMMANDS, USAGE

HISTORY_ENTRIES = 200


class InputHistory:
    """Earlier inputs for Up and Down, newest last, like the terminal's history.

    Moving away from the text being written keeps it, and moving back past the
    newest entry returns it unchanged.
    """

    def __init__(self, limit: int = HISTORY_ENTRIES):
        self.limit = limit
        self.entries: list[str] = []
        self.position: int | None = None
        self.draft = ""

    def add(self, text: str) -> None:
        text = text.strip()
        if text and (not self.entries or self.entries[-1] != text):
            self.entries.append(text)
            del self.entries[: -self.limit]
        self.position = None

    def seed(self, texts: list[str]) -> None:
        """Earlier inputs from a resumed session, oldest first."""
        for text in texts:
            self.add(text)

    def older(self, current: str) -> str | None:
        if not self.entries:
            return None
        if self.position is None:
            self.draft, self.position = current, len(self.entries)
        if self.position == 0:
            return None
        self.position -= 1
        return self.entries[self.position]

    def newer(self) -> str | None:
        if self.position is None:
            return None
        self.position += 1
        if self.position >= len(self.entries):
            self.position = None
            return self.draft
        return self.entries[self.position]

    def reset(self) -> None:
        self.position = None


@dataclass(frozen=True)
class SlashCommand:
    name: str
    usage: str
    description: str


def slash_matches(text: str) -> list[SlashCommand]:
    """The commands a ``/`` draft can still become; empty once it holds a space."""
    if not text.startswith("/") or any(char.isspace() for char in text):
        return []
    needle = text.lower()
    found = [name for name in COMMANDS if name.startswith(needle)]
    found += [name for name in COMMANDS if needle[1:] and needle[1:] in name and name not in found]
    return [SlashCommand(name, USAGE.get(name, ""), COMMANDS[name]) for name in found]


MAX_DROPPED = 10


@dataclass(frozen=True)
class DropVerdict:
    """What a drop onto the window would do: attach files to the message (``text``
    is what goes in the box), or nothing, with a line that says why."""

    ok: bool
    line: str
    text: str = ""


def drop_verdict(paths: list[str], workspace, outside: int = 0) -> DropVerdict:
    """Files dropped on the window become ``@path`` words in the message box, which
    the runtime attaches as it attaches them typed: files inside the session's
    folder, by a path without spaces. Anything else is refused with one line.

    ``outside`` counts dropped items that are not files on this computer."""
    from pathlib import Path

    folder = Path(workspace).resolve()
    if outside or not paths:
        return DropVerdict(False, "Only files from this computer can be attached.")
    if len(paths) > MAX_DROPPED:
        return DropVerdict(False, f"At most {MAX_DROPPED} files can be attached at once.")
    words = []
    for raw in paths:
        try:
            path = Path(raw).resolve()
            relative = path.relative_to(folder)
        except (OSError, ValueError, RuntimeError):
            return DropVerdict(False, f"Only files inside {folder.name} can be attached.")
        if path.is_dir():
            return DropVerdict(
                False, "Folders cannot be attached. Drop the files inside it, or name it in words."
            )
        if not path.is_file():
            return DropVerdict(False, "Only files that exist can be attached.")
        if any(character.isspace() for character in str(relative)):
            return DropVerdict(
                False, "A file whose path has a space cannot be attached; name it in words."
            )
        words.append("@" + relative.as_posix())
    count = len(words)
    named = words[0][1:] if count == 1 else f"{count} files"
    return DropVerdict(True, f"Drop to attach {named}", " ".join(words) + " ")
