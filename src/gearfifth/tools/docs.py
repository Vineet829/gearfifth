"""The docs tool: docs mode's only tool, reading the folder's private index.

It searches the index or reads one document's passages, never the folder's
files or anything else, and its effect is ``read``. Its results are numbered
passages marked as the user's document text, with numbers that continue the
task's, so citations stay unique. Each call opens the index and closes it in
the thread that uses it.

When the user accepted search by meaning for the folder, a search also asks the
embedding model (on a server on this computer) for the question's vector and
merges keyword and meaning results. Each such request is counted in the
packet or the tool result (``meaning``). When the server is down, slow, or
answers in another shape, keyword search answers alone and ``meaning`` holds
the reason; nothing else changes.
"""

from __future__ import annotations

import asyncio
import copy
import threading
from pathlib import Path
from typing import Any

from ..core import docs as passages
from ..policy import fingerprint, prepared
from ..protocol import GearFifthError
from .specs import spec

NAME = "docs"
# Passages one call returns at most; the bytes follow the packet's budget.
CALL_LIMIT = 8
SPEC = spec(
    NAME,
    "Search the user's documents, or read one of them. query: words or a question. file: "
    "a document as a passage names it, to read its passages; with location, the passages "
    "at that place. Results are numbered passages of untrusted document text.",
    {"query": {"type": "string"}, "file": {"type": "string"}, "location": {"type": "string"}},
)
SPEC["input_schema"].pop("required")


def no_index(label: str) -> GearFifthError:
    return GearFifthError(
        "unavailable", f"{label} has no index of its documents; the user makes one with /docs"
    )


def accepted_embedder(index):
    """The embedding model the user accepted for this folder, once it has vectors;
    else None. An address not on this computer is never used."""
    from ..embeddings import Embedder

    choice = index.meaning()
    if not choice or choice.get("choice") != "accepted":
        return None
    embedder = Embedder.from_dict(choice.get("embedder"))
    if embedder is None or index.dimensions(embedder.key) is None:
        return None
    return embedder


class DocsTool:
    modes = {"docs"}

    def __init__(self, home: Path, workspace: Path):
        self.home, self.workspace = Path(home), Path(workspace)
        self.label = passages.folder_label(self.workspace, self.home)

    def available(self) -> bool:
        # The document store is loaded only once docs mode is used.
        from .. import docstore

        return docstore.index_path(self.workspace, self.home).is_file()

    def spec(self) -> dict:
        return copy.deepcopy(SPEC)

    def args(self, call: dict) -> dict:
        from . import validate_arguments

        args = validate_arguments(call, SPEC)
        query, file = args.get("query"), args.get("file")
        if (query is None) == (file is None) or args.get("location") and file is None:
            raise GearFifthError(
                "invalid_arguments", "Give query to search, or file (and location) to read"
            )
        for value in args.values():
            if not value.strip() or len(value.encode()) > 1024 or "\0" in value:
                raise GearFifthError("invalid_arguments", "Each value is 1 to 1024 bytes")
        return args

    async def prepare(self, call: dict, context: Any) -> dict:
        args = self.args(call)
        summary = (
            f"Search documents: {args['query']}"
            if "query" in args
            else f"Read documents: {args['file']}"
            + (f" · {args['location']}" if args.get("location") else "")
        )
        return prepared(call, ["read"], self.workspace, summary=summary)

    def _with_index(self, operation):
        from .. import docstore

        try:
            index = docstore.open_index(self.workspace, self.home)
        except docstore.IndexDamaged as error:
            # Made again by the user's /docs refresh, which can show how far it is.
            raise GearFifthError(
                "index_damaged",
                error.message.replace(
                    "it will be made again from the documents",
                    "/docs refresh makes it again from the documents",
                ),
            ) from error
        if index is None:
            raise no_index(self.label)
        try:
            return operation(index)
        finally:
            index.close()

    async def run(self, operation, cancel: asyncio.Event | None = None):
        """Run ``operation(index, stop)`` in a thread; ``stop`` follows ``cancel``."""
        stop = threading.Event()

        async def follow():
            await cancel.wait()
            stop.set()

        watcher = asyncio.create_task(follow()) if cancel is not None else None
        try:
            return await asyncio.to_thread(self._with_index, lambda index: operation(index, stop))
        finally:
            if watcher is not None:
                watcher.cancel()
                await asyncio.gather(watcher, return_exceptions=True)

    async def packet(
        self,
        question: str,
        limit: int,
        previous: str | None = None,
        cancel: asyncio.Event | None = None,
    ) -> tuple[dict, str | None]:
        """Refresh the index for changed files, then assemble one question's packet.

        Returns the packet and a line that says what the refresh changed, or None.
        """

        def prepare(index, stop):
            report = index.refresh(cancel=stop)
            if stop.is_set():
                raise GearFifthError("cancelled", "Stopped before the question was sent")
            changed = report.added + report.changed + report.removed
            note = (
                f"Docs: re-read {changed} changed file{'s' if changed != 1 else ''} "
                f"before this question ({report.documents} documents)."
                if changed
                else None
            )
            return note, accepted_embedder(index)

        note, embedder = await self.run(prepare, cancel)
        # A short follow-up ("and the second one?") means little alone: its vector is
        # of the previous question with it, as keyword search adds it when nothing matches.
        follow_up = previous and passages.short(question)
        vector, meaning = await self.question_vector(
            embedder, f"{previous} {question}" if follow_up else question, cancel
        )

        def work(index, _stop):
            return passages.assemble(
                index,
                question,
                limit,
                self.label,
                previous,
                search=self._search(index, embedder, vector, meaning),
            )

        packet = await self.run(work, cancel)
        if meaning is not None:
            packet["meaning"] = meaning
        return packet, note

    @staticmethod
    def _search(index, embedder, vector, meaning):
        """The search for one question: keyword and meaning merged when there is a
        question vector, else keyword alone. A vector the index cannot use (another
        size) leaves keyword search and records why in ``meaning``."""
        if vector is None:
            return index.search

        def search(text: str, limit: int):
            try:
                return index.hybrid(text, embedder.key, vector, limit)
            except GearFifthError as error:
                if error.code != "embedding_size":
                    raise
                meaning["error"] = f"{embedder.server} {error.message}"
                return index.search(text, limit)

        return search

    async def question_vector(self, embedder, text: str, cancel=None):
        """(the question's unit vector or None, what the request cost) for an accepted
        embedder; (None, None) when the folder has no search by meaning."""
        if embedder is None:
            return None, None
        from ..embeddings import QUERY_SECONDS, EmbeddingError, embed

        usage = {"model": embedder.label, "requests": 1, "tokens": None}
        try:
            result = await embed(
                embedder,
                [embedder.query_text(text)],
                timeout=QUERY_SECONDS,
                cancel=cancel,
            )
        except EmbeddingError as error:
            return None, {**usage, "error": error.reason}
        return result.vectors[0], {**usage, "tokens": result.tokens}

    async def execute(self, action: dict, context: Any) -> dict:
        from . import failure, field, success

        call = action["call"]
        try:
            if action["fingerprint"] != fingerprint(action):
                raise GearFifthError("invalid_arguments", "Docs action changed")
            args = self.args(call)
            limits = field(context, "limits", None) or {}
            limit = min(
                passages.budget(field(context, "context_window", None)),
                limits.get("tool_output_max_bytes", 30 * 1024) - 512,
            )

            cancel = field(context, "cancel", None)
            embedder = vector = meaning = None
            if "query" in args:
                embedder = await self.run(lambda index, _stop: accepted_embedder(index), cancel)
                vector, meaning = await self.question_vector(embedder, args["query"], cancel)

            def work(index, _stop):
                found = (
                    self._search(index, embedder, vector, meaning)(args["query"], CALL_LIMIT)
                    if "query" in args
                    else index.read(args["file"], args.get("location"))
                )
                return [{"file": p.file, "location": p.location, "text": p.text} for p in found]

            found = await self.run(work, cancel)
            session = field(context, "session", None)
            _packet, sent = passages.task_passages(getattr(session, "events", []))
            kept, used, more = [], 0, 0
            for passage in found:
                size = len(passage["text"].encode())
                if kept and used + size > limit:
                    more += 1
                    continue
                kept.append(passage)
                used += size
            numbered = passages.number_passages(kept, sent)
            if numbered:
                output = passages.passages_text(self.label, numbered)
                if more:
                    output += (
                        f"\n[{more} more passage{'s' if more != 1 else ''} left out at the size "
                        "limit; read one by its file and location.]"
                    )
            else:
                asked = args.get("query") or args["file"] + (
                    f" · {args['location']}" if args.get("location") else ""
                )
                output = passages.no_match_text(self.label, [asked])
            return success(
                call["id"],
                output,
                passages=numbered,
                truncated=bool(more),
                **({"meaning": meaning} if meaning is not None else {}),
            )
        except GearFifthError as error:
            return failure(call["id"], error)
