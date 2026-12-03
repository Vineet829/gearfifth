"""Docs mode in the terminal: the first minute, the index, the notice and the sources.

The terminal owns these steps; the core puts each question's passages in front
of it (core.docs) and the docs tool reads the index (tools.docs). Every step
here stays on this computer: the survey looks at the folder's file names and
sizes, the index is made and refreshed here, and the one request that carries
passages is the question to the user's chosen model, after a one-time notice
when that model runs elsewhere.
"""

from __future__ import annotations

import asyncio
import threading
import time
from collections import Counter
from contextlib import nullcontext
from pathlib import Path

from . import docstore
from .core import docs as passages
from .docs_meaning import NO_MODEL, Meaning
from .modes import mode_before_docs
from .protocol import GearFifthError

TERMINAL_ONLY = (
    "Docs mode works only in the terminal and the desktop app for now: type /docs there."
)
# What /docs does after its word: the housekeeping of docs mode.
HOUSEKEEPING = ("status", "sources", "refresh", "meaning", "forget")
NOTHING_SAVED = "No index made; nothing was saved."
# Once, dim, on the first screen of docs mode.
EXPERIMENTAL = "Experimental: docs mode has not yet been measured on a set of real questions."


def size_label(count: int) -> str:
    if count < 1024:
        return f"{count} bytes"
    if count < 1024 * 1024:
        return f"{max(1, round(count / 1024))} KB"
    value = count / (1024 * 1024)
    return f"{value:.1f} MB" if value < 10 else f"{round(value):,} MB"


# The store's kinds that are ordinary words, as they read in a count: "1 text",
# "12 web pages". Every other kind is a name (Markdown, Word, PDF) and stays as it is.
KIND_WORDS = {
    "Text": ("text", "text"),
    "Web page": ("web page", "web pages"),
    "Code": ("code file", "code files"),
    "Email": ("email", "emails"),
}


def counted(count: int, word: str, plural: str | None = None) -> str:
    """ "1 document", "2 documents", "1,024 passages"."""
    return f"{count:,} {word if count == 1 else plural or word + 's'}"


def kinds_text(kinds: dict[str, int]) -> str:
    """The kinds of documents found, most common first: "2 Markdown, 1 text"."""
    ordered = sorted(kinds.items(), key=lambda item: (-item[1], item[0]))
    return ", ".join(counted(count, *KIND_WORDS.get(kind, (kind, kind))) for kind, count in ordered)


def left_out_line(left_out: list[tuple[str, str]]) -> str:
    """One line: how many files were left out, and why, most common reason first."""
    reasons = Counter(reason for _file, reason in left_out)
    ordered = sorted(reasons.items(), key=lambda item: (-item[1], item[0]))
    if len(ordered) == 1:
        return f"Left out {len(left_out):,}: {ordered[0][0]}."
    return (
        f"Left out {len(left_out):,}: "
        + ", ".join(f"{reason} ({count:,})" for reason, count in ordered)
        + "."
    )


def contents(documents: int, passages: int) -> str:
    return f"{counted(documents, 'document')} · {counted(passages, 'passage')}"


def changes_text(report) -> str:
    parts = [
        f"{count:,} {word}"
        for count, word in (
            (report.added, "added"),
            (report.changed, "changed"),
            (report.removed, "removed"),
        )
        if count
    ]
    return ", ".join(parts) if parts else "no changes"


def ago(seconds: float) -> str:
    if seconds < 60:
        return "just now"
    if seconds < 3600:
        return f"{int(seconds // 60)} min ago"
    if seconds < 86400:
        return f"{int(seconds // 3600)} h ago"
    return f"{int(seconds // 86400)} days ago"


def index_folder_label(folder: Path, home: Path) -> str:
    """Where the index of ``folder`` is kept, as the first question names it."""
    return passages.folder_label(docstore.index_path(folder, home).parent.parent, home)


def sources_lines(found: dict, packet: dict) -> list[tuple[str, str | None]]:
    """The lines under an answer, each with its role: what the answer cites, numbers
    that name no passage that was sent, and what was sent."""
    count = found["passages"]
    sent = f"{count} passage{'s' if count != 1 else ''} sent ({size_label(found['bytes'])})"
    unknown = [
        (f"  [{number}?] not a passage from your documents", "warning")
        for number in found["unknown"]
    ]
    if not found["passages"]:
        searched = " and ".join(f'"{query}"' for query in packet.get("searched", []))
        return [
            (f"Sources: none · no passage matched {searched}", "muted"),
            *unknown,
        ]
    if not found["cited"] and not unknown:
        return [
            (f"Sources: the answer cites none of the {sent} · /docs sources shows them", "muted")
        ]
    return [
        ("Sources", "label"),
        *[(f"  [{p['n']}] {p['file']} · {p['location']}", None) for p in found["cited"]],
        *unknown,
        (f"/docs sources shows the passages · {sent}", "muted"),
    ]


def offer_fields(label: str, found, embedder, where: str) -> dict:
    """What docs mode shows before the first index of a folder is made, and the one
    question it asks, as fields: the terminal prints them as lines (``DocsFlow.offer``)
    and the line protocol's ``docs`` method sends them to a client.

    ``found`` is ``docstore.survey``'s answer; ``embedder`` the embedding model that
    search by meaning would use, or None; ``where`` the folder the index goes in."""
    # The index holds the text about twice: once to show, once to search. Vectors
    # add about 900 bytes for each passage of about 700 bytes of text (768 numbers).
    estimate = size_label((2 + (1.3 if embedder else 0)) * found.bytes + 64 * 1024)
    if embedder is not None:
        choices = [
            {"answer": "yes", "key": "Enter", "label": "yes"},
            {"answer": "keywords", "key": "k", "label": "keywords only"},
            {"answer": "no", "key": "n", "label": "no"},
        ]
    else:
        choices = [
            {"answer": "yes", "key": "Enter", "label": "yes"},
            {"answer": "no", "key": "n", "label": "no"},
        ]
    return {
        "folder": label,
        "intro": [
            f"Docs mode answers from the documents in {label}, with sources.",
            "It cannot change files, run commands or use the network.",
        ],
        "experimental": EXPERIMENTAL,
        "documents": found.documents,
        "bytes": found.bytes,
        "size": size_label(found.bytes),
        "kinds": [{"kind": kind, "count": count} for kind, count in found.kinds.items()],
        "found_line": (
            f"Found {counted(found.documents, 'document')} "
            f"({size_label(found.bytes)}): {kinds_text(found.kinds)}."
            if found.documents
            else f"No documents Gear Fifth can read in {label}."
        ),
        "left_out": [{"file": file, "reason": reason} for file, reason in found.left_out[:20]],
        "left_out_count": len(found.left_out),
        "left_out_line": left_out_line(found.left_out) if found.left_out else "",
        "search": "meaning" if embedder is not None else "keywords",
        "search_line": embedder.offer if embedder is not None else "Search: keywords. " + NO_MODEL,
        "index_folder": where,
        "estimate": estimate,
        "question": f"Make a private index in {where} (about {estimate})?",
        "choices": choices if found.documents else [],
    }


def answer_sources(report: dict, events) -> tuple[dict, dict] | None:
    """What the last docs answer cites, from the passages that were sent: the
    ``passages.sources`` record and the question's packet, or None when the task
    did not finish or sent no docs question."""
    if report.get("stop") not in {"completed", "output_limit"}:
        return None
    packet, sent = passages.task_passages(events)
    if packet is None:
        return None
    return passages.sources(report.get("final_text", ""), sent), packet


def sources_fields(found: dict, packet: dict) -> dict:
    """The sources under an answer as fields: the cited passages with their file and
    place, the numbers that name no passage that was sent, how much was sent, what
    was searched, and the terminal's own lines (``sources_lines``)."""
    return {
        "cited": [
            {"n": item["n"], "file": item["file"], "location": item["location"]}
            for item in found["cited"]
        ],
        "unknown": list(found["unknown"]),
        "passages": found["passages"],
        "size": size_label(found["bytes"]),
        "searched": [str(query) for query in packet.get("searched", [])],
        "lines": [
            {"text": text, "role": role or ""} for text, role in sources_lines(found, packet)
        ],
    }


class DocsFlow:
    """Docs mode's steps in one terminal session; SessionCommands owns one."""

    def __init__(self, commands):
        self.commands = commands
        # When this process last made or refreshed the index, and what it left out.
        self.checked: float | None = None
        self.left_out: list[tuple[str, str]] = []
        self.meaning = Meaning(self)

    @property
    def agent(self):
        return self.commands.agent

    @property
    def output(self):
        return self.commands.output

    @property
    def terminal(self):
        return self.commands.terminal

    @property
    def folder(self) -> Path:
        return Path(self.agent.workspace)

    @property
    def home(self) -> Path:
        return Path(self.commands.config.get("home") or Path.home())

    @property
    def label(self) -> str:
        return passages.folder_label(self.folder, self.home)

    def say(self, text: str = "", role: str | None = None) -> None:
        self.output.note(text, role=role)

    def output_idle(self, text: str | None) -> None:
        """Background progress on the activity line while no task runs (full screen only)."""
        if hasattr(self.output, "idle_status"):
            self.output.idle_status(text)

    def indexed(self) -> bool:
        return docstore.index_path(self.folder, self.home).is_file()

    def _terminal_only(self, message: str = TERMINAL_ONLY) -> None:
        if getattr(self.terminal, "ask_key", None) is None:
            raise GearFifthError("unavailable", message)

    def _make_one(self) -> str:
        """How a new index is made: /docs makes one; in docs mode /docs turns it off first."""
        if self.agent.mode == "docs":
            return "/docs turns docs mode off, and /docs again makes one"
        return "/docs makes one"

    def _ready(self, ready: bool) -> None:
        if hasattr(self.terminal, "docs_ready"):
            self.terminal.docs_ready = ready

    async def _working(self, label: str, work):
        """Run ``work(stop)`` in a thread while the activity line shows ``label``.

        Esc or Ctrl-C sets ``stop``; ``work`` ends at its next check, so the step
        ends without leaving its thread behind.
        """
        cancel, stop = asyncio.Event(), threading.Event()

        async def follow():
            await cancel.wait()
            stop.set()

        watcher = asyncio.create_task(follow())
        running = getattr(self.terminal, "running", None)
        try:
            async with (
                self.output.working("docs"),
                running(cancel) if running is not None else nullcontext(),
            ):
                if hasattr(self.output, "progress"):
                    self.output.progress(label)
                return await asyncio.to_thread(work, stop), stop.is_set()
        finally:
            watcher.cancel()
            await asyncio.gather(watcher, return_exceptions=True)

    def _progress(self, verb: str):
        """A progress callback for the building thread; it updates the activity line."""
        loop = asyncio.get_running_loop()

        def progress(done: int, total: int, current: str) -> None:
            if total and hasattr(self.output, "progress"):
                text = f"{verb} {total:,} documents… {done:,}/{total:,}"
                loop.call_soon_threadsafe(
                    self.output.progress, text + (f" · {current}" if current else "")
                )

        return progress

    # ------------------------------------------------------------- the first minute

    async def prepare(self) -> bool:
        """What /docs does before it turns docs mode on: refresh the index, or offer to
        make one.

        False when there is no index afterwards, because the user said no or stopped.
        """
        if self.indexed():
            if await self.refresh(opening=True):
                self.say(EXPERIMENTAL, role="muted")
                if not self.meaning.opened:
                    await self.meaning.on_open(ask=True, build=True)
            self._ready(True)
            return True
        return await self.offer()

    async def offer(self) -> bool:
        """Show what an index of the folder would hold, ask once, and make it."""
        self._terminal_only()
        try:
            # A Python whose SQLite cannot search would make the question pointless.
            docstore.check_fts5()
        except GearFifthError as error:
            self.say(error.message, role="warning")
            return False
        intro = [
            f"Docs mode answers from the documents in {self.label}, with sources.",
            "It cannot change files, run commands or use the network.",
        ]
        for line in intro:
            self.say(line)
        self.say(EXPERIMENTAL, role="muted")
        self.say()
        try:
            found = await asyncio.to_thread(docstore.survey, self.folder)
        except (GearFifthError, OSError) as error:
            self.say(getattr(error, "message", str(error)), role="warning")
            return False
        if not found.documents:
            fields = offer_fields(self.label, found, None, "")
            self.say(fields["found_line"])
            if fields["left_out_line"]:
                self.say(fields["left_out_line"])
            return False
        embedder = await self.meaning.find()
        fields = offer_fields(
            self.label, found, embedder, index_folder_label(self.folder, self.home)
        )
        self.say(fields["found_line"])
        if fields["left_out_line"]:
            self.say(fields["left_out_line"])
        self.say(fields["search_line"])
        keys = {choice["key"].lower(): choice["answer"] for choice in fields["choices"]}
        hints = [(choice["key"], choice["label"]) for choice in fields["choices"]]
        answer = await self.terminal.ask_key(fields["question"], keys, hints)
        if answer not in ("yes", "keywords"):
            self.say(NOTHING_SAVED)
            return False
        meaning = embedder if answer == "yes" else None
        if not await self.build(found, meaning=meaning is not None):
            return False
        if embedder is not None:
            await self.meaning.remember(meaning)
        if meaning is not None:
            await self.meaning.start(meaning)
        return True

    async def build(self, found, *, meaning: bool = False) -> bool:
        """Make the first index of the folder. Esc stops it and keeps nothing: the
        user stopped before saying yes to an index that holds only part of the folder."""
        import sqlite3

        progress = self._progress("Reading")

        def work(stop):
            index = docstore.build(self.folder, self.home, progress=progress, cancel=stop)
            try:
                return index.last_report
            finally:
                index.close()

        def discard():
            docstore.forget(self.folder, self.home)

        started = time.monotonic()
        try:
            report, stopped = await self._working(
                f"Reading {counted(found.documents, 'document')}…", work
            )
        except GearFifthError as error:
            if error.code != "busy":  # "busy": another Gear Fifth is making this index
                await asyncio.to_thread(discard)
            if error.code == "cancelled":
                self.say("Stopped; no index was made.")
            else:
                self.say(f"The index was not made: {error.message}", role="warning")
            return False
        except (OSError, sqlite3.Error) as error:
            await asyncio.to_thread(discard)
            self.say(f"The index was not made: {error}", role="warning")
            return False
        if stopped:
            await asyncio.to_thread(discard)
            self.say("Stopped; no index was made.")
            return False
        self.checked, self.left_out = time.time(), list(report.left_out)
        self._ready(True)
        # Files the reader could not read are known only now; the survey listed the rest.
        more = sorted(set(report.left_out) - set(found.left_out))
        if more:
            self.say(left_out_line(more).replace("Left out", "Also left out", 1))
        seconds = max(0.1, time.monotonic() - started)
        read = f"Read {contents(report.documents, report.passages)} in {seconds:.1f} s"
        if meaning:
            self.say(f"{read} · keyword search ready")
            self.say(
                f"Search by meaning: 0 of {counted(report.passages, 'passage')} (this computer) "
                "· you can ask now"
            )
        else:
            self.say(f"{read} · you can ask now")
        return True

    async def refresh(self, *, opening: bool = False) -> bool:
        """Re-read the files that changed, and say in one line what changed.

        A damaged index is made again from the documents, after a line that says so.
        """
        import sqlite3

        progress = self._progress("Re-reading")

        def work(stop):
            try:
                index = docstore.open_index(self.folder, self.home)
            except docstore.IndexDamaged as error:
                damaged.append(error.message)
                index = docstore.build(self.folder, self.home, progress=progress, cancel=stop)
                try:
                    return index.last_report
                finally:
                    index.close()
            if index is None:
                return None
            try:
                return index.refresh(progress=progress, cancel=stop)
            finally:
                index.close()

        damaged: list[str] = []
        try:
            report, stopped = await self._working("Checking the documents for changes…", work)
        except (GearFifthError, OSError, sqlite3.Error) as error:
            for message in damaged:
                self.say(message, role="warning")
            self.say(
                f"The index of {self.label} could not be refreshed: "
                + getattr(error, "message", str(error)),
                role="warning",
            )
            return False
        for message in damaged:
            self.say(message, role="warning")
        if report is None:
            self.say(f"{self.label} has no index; {self._make_one()}.")
            self._ready(False)
            return False
        self.checked, self.left_out = time.time(), list(report.left_out)
        lead = "Docs mode" if opening else "Refreshed"
        changes = "stopped before every file was read" if stopped else changes_text(report)
        if damaged and not stopped:
            changes = "made again"
        self.say(
            f"{lead} · {self.label} · {contents(report.documents, report.passages)} · {changes}"
        )
        self.meaning.wake()
        return True

    # ------------------------------------------------------------------ questions

    async def before_question(self) -> bool:
        """The one-time notice before a folder's passages first go to a model server
        that is not on this computer. False: the question is not sent."""
        destination = self.agent.docs_destination()
        host = destination["host"]
        if host is None or passages.notice_accepted(self.home, self.folder, host):
            return True
        self.say(
            f"The model runs at {host} ({destination['provider']}), not on this computer.",
            role="warning",
        )
        self.say(
            "Each question and its matching passages "
            f"(about {size_label(destination['budget'])}) would go there.",
            role="warning",
        )
        answer = await self.terminal.ask_key(
            "Send them?", {"enter": "yes"}, [("Enter", "continue"), ("Esc", "not now")]
        )
        if answer != "yes":
            self.say(
                "Not sent; your question is back in the composer. /model chooses a local model."
            )
            return False
        passages.accept_notice(self.home, self.folder, host)
        return True

    def show_sources(self, report: dict) -> None:
        """Print the sources under the last answer, from the passages that were sent."""
        answered = answer_sources(report, self.agent.session.events)
        if answered is None:
            return
        found, packet = answered
        self.say()
        for text, role in sources_lines(found, packet):
            self.say(text, role=role)

    # ----------------------------------------------------------------- /docs

    async def command(self, argument: str) -> None:
        """/docs turns docs mode on, or off in docs mode; /docs WORD is its housekeeping,
        which works in docs mode only."""
        if not argument:
            if self.agent.mode == "docs":
                await self.leave()
            else:
                await self.enter()
            return
        if argument not in HOUSEKEEPING:
            raise ValueError(
                "Use /docs, /docs status, /docs sources, /docs refresh, /docs meaning or "
                "/docs forget"
            )
        if self.agent.mode != "docs":
            raise ValueError(f"/docs {argument} works in docs mode; /docs turns it on.")
        self._terminal_only(f"/docs {argument} works only in the terminal for now.")
        if argument == "sources":
            self.show_passages()
        elif argument == "refresh":
            if not self.indexed():
                raise ValueError(f"{self.label} has no index yet; {self._make_one()}")
            await self.refresh()
        elif argument == "forget":
            await self.forget()
        elif argument == "meaning":
            if not self.indexed():
                raise ValueError(f"{self.label} has no index yet; {self._make_one()}")
            await self.meaning.command()
        else:
            await self.status()

    async def enter(self) -> None:
        """/docs: make or refresh the index, then switch to docs mode."""
        self._terminal_only()
        if await self.prepare():
            await self.commands.switch_mode("docs")

    async def leave(self) -> None:
        """/docs in docs mode: back to the mode it came from."""
        await self.commands.switch_mode(mode_before_docs(self.agent.session.events))

    async def _counts(self) -> tuple[int, int, Path, list] | None:
        """The index's documents, passages, file and the documents it could not read,
        or None without an index."""

        def work():
            index = docstore.open_index(self.folder, self.home)
            if index is None:
                return None
            try:
                return index.documents, index.passages, index.path, index.left_out()
            finally:
                index.close()

        return await asyncio.to_thread(work)

    async def status_line(self) -> None:
        """/status in docs mode: the folder and its index, in one line."""
        found = await self._counts()
        self.say(
            f"docs: {self.label} · {contents(found[0], found[1])} · /docs status shows more"
            if found
            else f"docs: {self.label} has no index yet; {self._make_one()}"
        )

    async def status(self) -> None:
        found = await self._counts()
        if found is None:
            self.say(f"{self.label} has no index yet; {self._make_one()}.")
            return
        documents, count, path, unread = found
        info = path.stat()
        checked = (
            f"checked {ago(time.time() - self.checked)}"
            if self.checked is not None
            else f"changed {ago(time.time() - info.st_mtime)}"
        )
        self.say(f"Docs for {self.label} · {contents(documents, count)} · {checked}", role="label")
        shown = passages.folder_label(path, self.home)
        key = path.parent.name
        self.say(f"Index: {shown.replace(key, key[:12] + '…')} ({size_label(info.st_size)})")
        # The last check's complete list; without one in this process, what the index
        # itself could not read.
        left_out = self.left_out if self.checked is not None else unread
        if left_out:
            self.say(left_out_line(left_out))
            for file, reason in left_out[:5]:
                self.say(f"  {file}: {reason}", role="muted")
            if len(left_out) > 5:
                self.say(f"  … and {len(left_out) - 5:,} more", role="muted")
        for line in await self.meaning.status_lines():
            self.say(line)
        self.say("/docs sources · /docs refresh · /docs meaning · /docs forget", role="muted")

    def show_passages(self) -> None:
        packet, sent = passages.task_passages(self.agent.session.events)
        if packet is None:
            self.say("No docs question yet in this session.")
            return
        if not sent:
            searched = " and ".join(f'"{query}"' for query in packet.get("searched", []))
            self.say(f"No passage was sent with the last question: none matched {searched}.")
            return
        total = sum(len(p["text"].encode()) for p in sent)
        self.say(
            f"Passages sent with the last question: {len(sent)} ({size_label(total)})",
            role="label",
        )
        for passage in sent:
            self.say()
            self.say(f"[{passage['n']}] {passage['file']} · {passage['location']}", role="label")
            self.say("  " + passage["text"].rstrip().replace("\n", "\n  "))

    async def forget(self) -> None:
        if not self.indexed():
            self.say(f"{self.label} has no index.")
            return
        size = size_label(docstore.index_path(self.folder, self.home).stat().st_size)
        answer = await self.terminal.ask_key(
            f"Delete the index of {self.label} ({size})? Your documents stay as they are.",
            {"y": "yes", "n": "no"},
            [("y", "delete"), ("n", "keep")],
        )
        if answer != "yes":
            self.say("Kept the index.")
            return

        # The background embedding holds the index open; it stops first.
        await self.meaning.stop()
        # Also an index that cannot be opened any more is deleted.
        await asyncio.to_thread(docstore.forget, self.folder, self.home)
        passages.forget_notices(self.home, self.folder)
        self.checked, self.left_out = None, []
        self._ready(False)
        self.say(f"Deleted the index of {self.label}; your documents are unchanged.")
        if self.agent.mode == "docs":
            self.say(f"Docs mode has nothing to search until {self._make_one()}.")

    def paused(self):
        """The background embedding waits while a question is answered."""
        return self.meaning.paused()

    async def before_session_question(self) -> None:
        """A session in docs mode goes on embedding too; nothing is asked here,
        between a question and its answer."""
        if not self.meaning.opened and self.indexed():
            await self.meaning.on_open(ask=False, build=True)

    async def close(self) -> None:
        """End the session's background work; what it finished stays in the index."""
        await self.meaning.close()
