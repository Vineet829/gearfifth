"""Search by meaning in a docs session: the one-key offer, and vectors made in the background.

When a model server that the user configured on this computer offers an
embedding model (see embeddings.py), docs mode offers it once per folder: in
the first-time index question (Enter yes · k keywords only · n no), or once
when a folder that has an index first meets such a model. Enter accepts and
``k`` declines; keyword search works either way, and ``/docs meaning`` asks
again. The answer is kept with the folder's index.

Once accepted, the passages are embedded in the background of the session, 32
per request, so questions can be asked at once; questions use whatever
vectors exist. The builder:

- pauses while a question is answered, so it does not compete with the
  answer for the model server;
- keeps every finished batch: a stopped session, a crash or a full machine
  loses at most the batch in flight, and the next session goes on from there;
- embeds only passages that have no vector of that model, so an edited or
  renamed file costs only its changed passages;
- stops with one plain line when the server is down, slow, refuses or answers
  in another shape; keyword search answers meanwhile;
- makes the vectors again, and says so, when the model changed (Ollama's model
  digest, or another vector size after ``/docs meaning``).

Every request is counted with the folder's index (``Index.embedding_usage``)
and shown by ``/docs status``. Nothing here runs without docs mode, and nothing goes
to a server that is not on this computer.
"""

from __future__ import annotations

import asyncio
import contextlib
from contextlib import asynccontextmanager

import httpx

from . import docstore, embeddings
from .protocol import GearFifthError

# A builder stops after this many passages it could not embed even after cutting them.
MAX_SKIPPED = 20
# How long closing a session waits for the batch in flight to be stored.
STOP_WAIT = 5.0


def plural(count: int, word: str) -> str:
    return f"{count:,} {word}{'' if count == 1 else 's'}"


def tokens_text(count: int) -> str:
    if count >= 1_000_000:
        return f"{count / 1_000_000:.1f} M"
    if count >= 10_000:
        return f"{count / 1000:.0f} K"
    return f"{count:,}"


class Builder:
    """Embeds the folder's passages that have no vector of one model, in the background."""

    def __init__(self, meaning: Meaning, embedder: embeddings.Embedder):
        self.meaning, self.embedder = meaning, embedder
        self.idle = asyncio.Event()
        self.idle.set()
        self.wake = asyncio.Event()
        self.done = self.total = 0
        self.state = "starting"  # starting, running, ready, stopped
        self.reason = ""
        self.task: asyncio.Task | None = None
        # A batch sent to the server and not stored yet; stop() lets it finish.
        self.in_flight = False
        self.stopping = False

    def start(self) -> None:
        self.task = asyncio.create_task(self._run())

    async def stop(self) -> None:
        """End the build. A batch already sent is stored first, within STOP_WAIT seconds,
        so that the next session does not embed it again; nothing new is sent."""
        self.stopping = True
        if self.task is not None and not self.task.done():
            if self.in_flight:
                with contextlib.suppress(TimeoutError, asyncio.CancelledError):
                    await asyncio.wait_for(asyncio.shield(self.task), STOP_WAIT)
            self.task.cancel()
        if self.task is not None:
            await asyncio.gather(self.task, return_exceptions=True)
        self.meaning.flow.output_idle(None)

    async def _run(self) -> None:
        flow = self.meaning.flow
        key = self.embedder.key
        index = await asyncio.to_thread(docstore.open_index, flow.folder, flow.home)
        if index is None:
            return
        try:
            await asyncio.to_thread(index.drop_vectors, key)
            self.done, self.total = await asyncio.to_thread(index.meaning_counts, key)
            after, skip, announced = 0, set(), self.done == self.total and self.total > 0
            self.state = "running"
            while not self.stopping:
                await self.idle.wait()
                if self.stopping:
                    break
                batch, last = await asyncio.to_thread(
                    index.pending, key, embeddings.BATCH, after, frozenset(skip)
                )
                if not batch and after:
                    after = 0  # once more from the start: passages added meanwhile
                    continue
                if not batch:
                    self.state, self.done = "ready", self.total
                    flow.output_idle(None)
                    if not announced and self.total:
                        announced = True
                        flow.say(
                            f"Search by meaning ready: {plural(self.total, 'passage')}, "
                            f"{self.embedder.label}."
                        )
                    # Woken after a question or a refresh: a new pass only when another
                    # connection wrote to the index (a pass over 100,000 passages takes
                    # about half a second).
                    seen = await asyncio.to_thread(index.signature)
                    while True:
                        self.wake.clear()
                        await self.wake.wait()
                        if await asyncio.to_thread(index.signature) != seen:
                            break
                    self.done, self.total = await asyncio.to_thread(index.meaning_counts, key)
                    announced = self.done == self.total
                    self.state = "running"
                    continue
                after = last
                self.in_flight = True
                try:
                    items, usage = await self._embed(batch, skip)
                    await asyncio.to_thread(index.put_vectors, key, items, usage)
                finally:
                    self.in_flight = False
                self.done = min(self.total, self.done + len(items))
                if len(skip) > MAX_SKIPPED:
                    raise embeddings.EmbeddingError(
                        f"{len(skip)} passages are too long for {self.embedder.label}"
                    )
                flow.output_idle(
                    f"Search by meaning: {self.done:,} of {plural(self.total, 'passage')} "
                    "(this computer)"
                )
        except asyncio.CancelledError:
            raise
        except (GearFifthError, OSError) as error:
            self.state, self.reason = "stopped", getattr(error, "message", str(error))
            flow.output_idle(None)
            hint = (
                "; if the model changed, /docs meaning makes the vectors again"
                if getattr(error, "code", "") == "embedding_size"
                else ""
            )
            flow.say(
                f"Search by meaning stopped at {self.done:,} of {self.total:,} passages: "
                f"{self.reason}{hint}. Keyword search answers; /docs meaning tries again.",
                role="warning",
            )
        finally:
            await asyncio.to_thread(index.close)

    async def _embed(self, batch, skip: set) -> tuple[list, dict]:
        """Vectors for a batch, and what the requests cost. A text the model says is
        too long is sent alone, cut in half until it fits, at most twice; a passage
        that still does not fit is skipped (keyword search still finds it)."""
        # Each request counts, also a failed one, whose tokens stay unknown.
        usage = {"requests": 0, "inputs": 0, "tokens": 0, "unmetered": 0}

        async def ask(texts):
            usage["requests"] += 1
            usage["inputs"] += len(texts)
            try:
                result = await embeddings.embed(self.embedder, texts)
            except embeddings.EmbeddingError:
                usage["unmetered"] += 1
                raise
            if result.tokens is None:
                usage["unmetered"] += 1
            else:
                usage["tokens"] += result.tokens
            return result.vectors

        document = self.embedder.document_text
        try:
            vectors = await ask([document(p.context, p.text) for p in batch])
            return [(p.digest, vector) for p, vector in zip(batch, vectors)], usage
        except embeddings.EmbeddingError as error:
            if not error.too_long:
                await self._save_usage(usage)
                raise
        items = []
        for passage in batch:
            text = passage.text
            for _attempt in range(3):
                try:
                    [vector] = await ask([document(passage.context, text)])
                except embeddings.EmbeddingError as error:
                    if not error.too_long:
                        await self._save_usage(usage)
                        raise
                    cut = text[: len(text) // 2]
                    text = cut.rsplit(None, 1)[0] if " " in cut.strip() else cut
                    continue
                items.append((passage.digest, vector))
                break
            else:
                skip.add(passage.digest)
        return items, usage

    async def _save_usage(self, usage: dict) -> None:
        """Failed requests count too: keep them with the index before stopping."""
        flow = self.meaning.flow

        def save():
            index = docstore.open_index(flow.folder, flow.home)
            if index is not None:
                try:
                    index.put_vectors(self.embedder.key, [], usage)
                finally:
                    index.close()

        await asyncio.to_thread(save)


class Meaning:
    """Search by meaning for one docs session; DocsFlow owns one."""

    def __init__(self, flow):
        self.flow = flow
        self.builder: Builder | None = None
        # Whether this session has looked at the folder's answer (on_open ran).
        self.opened = False

    @property
    def config(self) -> dict:
        return self.flow.commands.config

    async def find(self) -> embeddings.Embedder | None:
        """The embedding model of a configured server on this computer, or None."""
        try:
            return await embeddings.find(self.config)
        except (GearFifthError, OSError, KeyError, TypeError):
            return None

    async def _with_index(self, operation):
        def work():
            index = docstore.open_index(self.flow.folder, self.flow.home)
            if index is None:
                return None
            try:
                return operation(index)
            finally:
                index.close()

        return await asyncio.to_thread(work)

    async def choice(self) -> dict | None:
        return await self._with_index(lambda index: index.meaning())

    async def remember(self, embedder: embeddings.Embedder | None) -> None:
        """Keep the user's answer: this model, or keywords only (its vectors go)."""
        value = (
            {"choice": "accepted", "embedder": embedder.to_dict()}
            if embedder
            else {"choice": "declined"}
        )

        def save(index):
            index.set_meaning(value)
            index.drop_vectors(embedder.key if embedder else None)

        await self._with_index(save)

    async def start(self, embedder: embeddings.Embedder) -> None:
        await self.stop()
        self.builder = Builder(self, embedder)
        self.builder.start()

    async def stop(self) -> None:
        if self.builder is not None:
            await self.builder.stop()
            self.builder = None

    def wake(self) -> None:
        """Passages may have changed: the builder looks again for passages to embed."""
        if self.builder is not None:
            self.builder.wake.set()

    @asynccontextmanager
    async def paused(self):
        """While a question is answered, the builder waits after its batch in flight."""
        builder = self.builder
        if builder is not None:
            builder.idle.clear()
        try:
            yield
        finally:
            if builder is not None:
                builder.idle.set()
                builder.wake.set()

    async def ask(self, embedder: embeddings.Embedder) -> bool:
        """The one-key question for a folder that has an index; True when accepted."""
        self.flow.say(embedder.offer)
        answer = await self.flow.terminal.ask_key(
            "Send each passage once to it, to search by meaning?",
            {"enter": "yes", "k": "keywords"},
            [("Enter", "yes"), ("k", "keywords only")],
        )
        accepted = answer == "yes"
        # A running build would write vectors after the answer deleted them.
        await self.stop()
        await self.remember(embedder if accepted else None)
        if accepted:
            await self.start(embedder)
        else:
            self.flow.say("Keyword search only; /docs meaning asks again.")
        return accepted

    async def on_open(self, *, ask: bool, build: bool) -> None:
        """A session that opens on an index: offer once (``ask``), follow a changed
        model, and go on embedding where the last session stopped (``build``; a task
        run once from the command line does neither)."""
        self.opened = True
        choice = await self.choice()
        if choice is None:
            if ask:
                embedder = await self.find()
                if embedder is not None:
                    await self.ask(embedder)
            return
        if choice.get("choice") != "accepted":
            return
        stored = embeddings.Embedder.from_dict(choice.get("embedder"))
        if stored is None:
            return
        try:
            offered = await embeddings.models(stored.runtime, stored.endpoint)
        except (GearFifthError, OSError, ValueError, httpx.HTTPError):
            offered = None  # the builder says why when it cannot reach the server
        current = next((m for m in offered or [] if m.model == stored.model), None)
        if current is not None and current.key != stored.key:
            self.flow.say(
                f"The embedding model {stored.label} changed; its vectors are made again.",
                role="warning",
            )
            await self.remember(current)
            stored = current
        if build:
            await self.start(stored)

    async def command(self) -> None:
        """/docs meaning: ask again whether to search by meaning."""
        embedder = await self.find()
        if embedder is None:
            self.flow.say(NO_MODEL)
            return
        choice = await self.choice() or {}
        stored = embeddings.Embedder.from_dict(choice.get("embedder"))
        if stored is not None and stored.key != embedder.key and choice.get("choice") == "accepted":
            self.flow.say(f"Search by meaning uses {stored.label} now.")
        await self.ask(embedder)

    async def status_lines(self) -> list[str]:
        """/docs status: how the folder is searched, and what embedding has cost."""

        def read(index):
            choice = index.meaning()
            embedder = embeddings.Embedder.from_dict((choice or {}).get("embedder"))
            counts = index.meaning_counts(embedder.key) if embedder else None
            return choice, embedder, counts, index.embedding_usage()

        found = await self._with_index(read)
        if found is None:
            return []
        choice, embedder, counts, usage = found
        lines = []
        if choice and choice.get("choice") == "accepted" and embedder is not None:
            done, total = counts
            state = ""
            if self.builder is not None and self.builder.state == "stopped":
                state = f" · stopped: {self.builder.reason}"
            lines.append(
                f"Search: keywords + meaning · {embedder.label} · "
                f"{done:,} of {plural(total, 'passage')}{state}"
            )
        elif choice and choice.get("choice") == "declined":
            lines.append("Search: keywords only · /docs meaning offers search by meaning")
        else:
            lines.append(f"Search: keywords. {NO_MODEL}")
        if usage["requests"]:
            tokens = (
                f"{tokens_text(usage['tokens'])} input tokens"
                if not usage["unmetered"]
                else f"input tokens unknown for {plural(usage['unmetered'], 'request')}"
                + (f", {tokens_text(usage['tokens'])} for the rest" if usage["tokens"] else "")
            )
            lines.append(
                f"Embedding so far: {plural(usage['requests'], 'request')} · "
                f"{plural(usage['inputs'], 'passage')} · {tokens} · this computer"
            )
        return lines

    async def close(self) -> None:
        await self.stop()


NO_MODEL = (
    "For search by meaning, run an embedding model on your model server on this computer "
    "(Ollama, LM Studio, llama.cpp or vLLM), then use /docs meaning."
)
