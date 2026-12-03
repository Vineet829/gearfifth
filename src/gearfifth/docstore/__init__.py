"""The documents of a folder, read, cut into passages, and kept in a private search index.

This is the layer under docs mode: finding the documents, reading them in a
bounded reader process, cutting them into passages, the index, and keyword
search. Nothing here calls a model or uses the network.

- ``survey(folder)`` looks at the folder and reads nothing into an index.
- ``build(folder)`` creates the index, or refreshes it when it exists.
- ``open_index(folder)`` opens an existing index, or returns None.
- ``Index.refresh()`` reads only what changed; ``Index.search(question)`` finds
  passages; ``Index.read(file)`` gives a document's passages in order.

Every function takes ``home``, the folder that holds ``.gearfifth``; it defaults
to the user's home folder. ``progress(done, total, current)`` is called from the
thread that builds; ``cancel`` is a ``threading.Event`` that stops the work
promptly and keeps what was finished.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

# Only the index's location loads with this package: every terminal session asks
# whether its folder has an index. The index code (SQLite, the readers, the walk)
# loads on first use of anything else here.
from .location import index_path

if TYPE_CHECKING:
    from .store import Index

__all__ = [
    "Index",
    "IndexDamaged",
    "Passage",
    "Report",
    "Survey",
    "build",
    "check_fts5",
    "forget",
    "index_path",
    "open_index",
    "survey",
]

_FROM_STORE = {"Index", "IndexDamaged", "Passage", "Report", "check_fts5"}


def __getattr__(name: str):
    if name in _FROM_STORE:
        from . import store

        return getattr(store, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


@dataclass(frozen=True)
class Survey:
    folder: Path
    documents: int  # files that will be read
    bytes: int  # their total size
    kinds: dict[str, int]  # display kind -> count, most common first, e.g. {"Word": 52}
    left_out: list[tuple[str, str]]  # (path relative to the folder, plain reason)


def survey(folder: Path) -> Survey:
    """What docs mode would read in folder, and what it would leave out; reads no document."""
    from . import discover, kinds

    path = discover.canonical(folder)
    found = discover.find(path)
    counts = Counter(kinds.DISPLAY[candidate.kind] for candidate in found.documents)
    ordered = dict(sorted(counts.items(), key=lambda item: (-item[1], item[0])))
    return Survey(
        folder=path,
        documents=len(found.documents),
        bytes=sum(candidate.size for candidate in found.documents),
        kinds=ordered,
        left_out=sorted(found.left_out),
    )


def open_index(folder: Path, home: Path | None = None) -> Index | None:
    """The existing index of folder, or None. Raises IndexDamaged when it cannot be used."""
    from . import discover
    from .location import store_folder
    from .store import Index, check_fts5

    check_fts5()
    path = discover.canonical(folder)
    return Index.open(path, store_folder(path, home) / "index.sqlite", create=False)


def build(folder: Path, home: Path | None = None, progress=None, cancel=None) -> Index:
    """Create the index of folder, or refresh it; a damaged index is made again.

    The returned index holds what was finished, also after a cancel; its
    ``last_report`` says what changed and what was left out.
    """
    from . import discover
    from .location import store_folder
    from .store import Index, IndexDamaged, check_fts5, remove

    check_fts5()
    path = discover.canonical(folder)
    location = store_folder(path, home) / "index.sqlite"
    try:
        index = Index.open(path, location, create=False)
    except IndexDamaged:
        remove(location.parent)
        index = None
    if index is None:
        index = Index.open(path, location, create=True)
    try:
        index.refresh(progress, cancel)
    except BaseException:
        index.close()
        raise
    return index


def forget(folder: Path, home: Path | None = None) -> None:
    """Delete the index of folder, also when it is damaged; the documents are untouched."""
    from .store import remove

    remove(index_path(folder, home).parent)
