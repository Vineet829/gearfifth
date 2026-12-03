"""Finding the program a configured name stands for, without looking in the project."""

from __future__ import annotations

import os
import shutil


def absolute_folders(path: str) -> str:
    """The absolute folders of a PATH value, in order, as one PATH value.

    A relative entry, such as ``bin``, ``./node_modules/.bin`` or an empty one,
    names a folder of whatever the current folder is, usually the project, so
    a program found there would be the project's own file.
    """
    return os.pathsep.join(part for part in path.split(os.pathsep) if os.path.isabs(part))


def find_program(name: str, path: str) -> str | None:
    """The absolute path of the program ``name`` in the absolute folders of ``path``."""
    folders = absolute_folders(path)
    return shutil.which(name, path=folders) if folders else None
