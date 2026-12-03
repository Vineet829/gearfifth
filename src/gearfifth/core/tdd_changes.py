"""Units of change for TDD: one per changed function, method, class or constant.

Gear Fifth reverts each unit on its own and reruns the behavior's test, so every unit must
be needed by a test written first. Definitions come from the repository map's outline
of eleven language families; other text falls back to one unit per changed block of
lines. Blank lines belong to the definition that follows them.
"""

from __future__ import annotations

import difflib
from dataclasses import dataclass
from pathlib import Path

from gearfifth.repomap_scan import Outline


@dataclass(frozen=True)
class Unit:
    path: Path
    label: str


@dataclass(frozen=True)
class _Segment:
    old: str
    new: str
    unit: Unit | None


def _lines(text: str) -> list[str]:
    parts = text.split("\n")
    return [part + "\n" for part in parts[:-1]] + ([parts[-1]] if parts[-1] else [])


def _span(first: int, last: int) -> str:
    return f"line {first}" if first == last else f"lines {first}-{last}"


class FileChange:
    """One file's change during a cycle, split into units that revert one at a time."""

    def __init__(self, path: Path, before: bytes | None, after: bytes | None):
        self.path, self.before, self.after = Path(path), before, after
        self.units: list[Unit] = []
        self._segments: list[_Segment] = []
        if before == after:
            return
        if after is None:
            self.units.append(Unit(self.path, f"{self.path.name}: deleted"))
            return
        try:
            old = "" if before is None else before.decode()
            new = after.decode()
        except UnicodeDecodeError:
            self.units.append(Unit(self.path, f"{self.path.name}: whole file"))
            return
        self._split(_lines(old), _lines(new), Outline(str(path), old), Outline(str(path), new))

    def reverted(self, unit: Unit) -> bytes | None:
        """Return the file with only this unit undone; None means the file should not exist."""
        if unit not in self.units:
            raise ValueError(f"{unit.label} is not part of this change")
        if not self._segments:
            return self.before
        text = "".join(part.old if part.unit == unit else part.new for part in self._segments)
        if self.before is None and not text.strip():
            return None
        return text.encode()

    def _unit(self, key: tuple, label: str) -> Unit:
        found = self._keys.get(key)
        if found is None:
            found = self._keys[key] = Unit(self.path, f"{self.path.name}: {label}")
            self.units.append(found)
        return found

    def _owner(self, outline: Outline, line: int) -> str | None:
        definition = outline.enclosing(line)
        return definition.name if definition else None

    def _split(self, old: list[str], new: list[str], before: Outline, after: Outline) -> None:
        self._keys: dict[tuple, Unit] = {}
        matcher = difflib.SequenceMatcher(None, old, new, autojunk=False)
        for tag, i1, i2, j1, j2 in matcher.get_opcodes():
            if tag == "equal":
                same = "".join(old[i1:i2])
                self._segments.append(_Segment(same, same, None))
            elif tag == "replace":
                self._replace(old, new, before, after, (i1, i2, j1, j2))
            elif tag == "insert":
                for first, last, owner in self._groups(new, j1, j2, after):
                    unit = self._group_unit(owner, "", first, last)
                    self._segments.append(_Segment("", "".join(new[first:last]), unit))
            else:
                for first, last, owner in self._groups(old, i1, i2, before):
                    unit = self._group_unit(owner, "removed ", first, last)
                    self._segments.append(_Segment("".join(old[first:last]), "", unit))

    def _replace(self, old, new, before: Outline, after: Outline, span) -> None:
        i1, i2, j1, j2 = span
        code = [index for index in range(j1, j2) if new[index].strip()]
        removed = [index for index in range(i1, i2) if old[index].strip()]
        if not code and not removed:
            unit = None
        elif code and (owner := self._owner(after, code[0] + 1)):
            unit = self._unit(("definition", owner), owner)
        elif removed and not code and (owner := self._owner(before, removed[0] + 1)):
            unit = self._unit(("definition", owner), owner)
        else:
            unit = self._unit(("lines", "new", j1), _span(j1 + 1, j2))
        self._segments.append(_Segment("".join(old[i1:i2]), "".join(new[j1:j2]), unit))

    def _group_unit(self, owner: str | None, prefix: str, first: int, last: int):
        if owner is None:
            return self._unit(("lines", prefix, first), prefix + _span(first + 1, last))
        if owner == "":
            return None
        return self._unit(("definition", owner), owner)

    def _groups(self, lines: list[str], start: int, end: int, outline: Outline):
        """Yield (first, last, owner) runs; owner "" marks a run of only blank lines."""
        owners: list[str | None | bool] = []
        for index in range(start, end):
            owners.append(self._owner(outline, index + 1) if lines[index].strip() else False)
        if all(owner is False for owner in owners):
            yield start, end, ""
            return
        following = None
        for position in range(len(owners) - 1, -1, -1):
            if owners[position] is False:
                owners[position] = following if following is not False else None
            following = owners[position]
        # Trailing blank lines join the run before them.
        last_code = max(i for i in range(len(owners)) if lines[start + i].strip())
        for position in range(last_code + 1, len(owners)):
            owners[position] = owners[last_code]
        first = 0
        for position in range(1, len(owners) + 1):
            if position == len(owners) or owners[position] != owners[first]:
                yield start + first, start + position, owners[first]
                first = position
