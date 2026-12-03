"""Where a folder's index lives, found without loading the index code.

Docs mode asks whether its folder has an index before anything else, so this
module holds only what that question needs: a hash and a path. SQLite, the
readers and the folder walk load when they are used.
"""

from __future__ import annotations

import hashlib
from pathlib import Path

from .. import credentials


def store_folder(folder: Path, home: Path | None = None) -> Path:
    """~/.gearfifth/docs/<sha256 of the canonical folder>; folder must be canonical."""
    # The same default home as saved keys: the user's, which the tests replace.
    base = credentials.default_home() if home is None else Path(home)
    digest = hashlib.sha256(str(folder).encode("utf-8", "surrogateescape")).hexdigest()
    return base / ".gearfifth" / "docs" / digest


def index_path(folder: Path, home: Path | None = None) -> Path:
    """Where the index of folder lives: ~/.gearfifth/docs/<sha256 of the folder>/index.sqlite."""
    try:
        canonical = Path(folder).expanduser().resolve()
    except (OSError, RuntimeError):
        canonical = Path(folder).expanduser().absolute()
    return store_folder(canonical, home) / "index.sqlite"
