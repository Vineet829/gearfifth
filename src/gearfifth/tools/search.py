"""Bounded Git-aware traversal that never follows repository symlinks or FIFOs."""

from __future__ import annotations

import os
import stat
from pathlib import Path

import pathspec

from ..policy import protected_path
from ..protocol import GearFifthError
from .filesystem import read


class Walker:
    def __init__(self, workspace: Path, cancel=None, maximum: int = 10_000):
        self.workspace, self.cancel, self.maximum = workspace, cancel, maximum
        self.visited = self.skipped = 0
        self.truncated = False
        self.ignore_bytes = self.ignore_lines = 0

    def _rules(self, directory: Path):
        rules = []
        for name in (".ignore", ".gitignore", ".git/info/exclude"):
            path = directory / name
            if not path.exists() and not path.is_symlink():
                rules.append(None)
                continue
            try:
                raw = read(path, 64 * 1024)
                lines = raw.decode("utf-8").lstrip("\ufeff").splitlines()
            except (OSError, GearFifthError, UnicodeError) as error:
                raise GearFifthError(
                    "io", f"Cannot safely read ignore file {path}: {error}"
                ) from error
            self.ignore_bytes += len(raw)
            self.ignore_lines += len(lines)
            if self.ignore_bytes > 1024 * 1024 or self.ignore_lines > 8192:
                raise GearFifthError(
                    "invalid_arguments", "Repository ignore rules exceed their bounded budget"
                )
            rules.append(pathspec.GitIgnoreSpec.from_lines(lines))
        return (directory, rules, (directory / ".git").exists())

    @staticmethod
    def _ignored(path: Path, directory: bool, layers) -> bool:
        for category in range(3):
            for root, rules, repository in reversed(layers):
                matcher = rules[category]
                if matcher:
                    relative = path.relative_to(root).as_posix() + ("/" if directory else "")
                    result = matcher.check_file(relative)
                    if result.include is not None:
                        return result.include
                if category and repository:
                    break
        return False

    def walk(self, base: Path, depth: int = 64):
        if base.is_file():
            yield base, False
            return
        ancestors = [parent for parent in base.parents if parent.is_relative_to(self.workspace)]
        layers = [self._rules(parent) for parent in reversed(ancestors)]
        yield from self._directory(base, depth, layers)

    def _directory(self, base: Path, depth: int, layers):
        if self.cancel and self.cancel.is_set():
            raise GearFifthError("cancelled", "Search cancelled")
        layers = [*layers, self._rules(base)]
        # Enumerating/sorting at most the traversal limit bounds a single huge folder.
        with os.scandir(base) as source:
            entries = []
            for entry in source:
                entries.append(entry)
                if len(entries) + self.visited > self.maximum:
                    self.truncated = True
                    break
        for entry in sorted(entries, key=lambda item: item.name):
            if self.cancel and self.cancel.is_set():
                raise GearFifthError("cancelled", "Search cancelled")
            self.visited += 1
            if self.visited > self.maximum:
                self.truncated = True
                return
            path = Path(entry.path)
            try:
                info = entry.stat(follow_symlinks=False)
            except OSError:
                self.skipped += 1
                continue
            if (
                protected_path(self.workspace, path)
                or stat.S_ISLNK(info.st_mode)
                or not (stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode))
            ):
                self.skipped += 1
                continue
            directory = stat.S_ISDIR(info.st_mode)
            if self._ignored(path, directory, layers):
                continue
            yield path, directory
            if directory and depth > 1:
                yield from self._directory(path, depth - 1, layers)
