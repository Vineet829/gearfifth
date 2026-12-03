"""Read-only review of two saved timeline checkpoints in the Activity panel."""

from __future__ import annotations

import asyncio
import inspect
from bisect import bisect_left, bisect_right
from dataclasses import dataclass, replace

from .terminal_panel import ACCENT, AMBER, DIM, FAILED, PASSED, TITLE, Choice
from .terminal_style import fit_text, wrap_fragments


def _encoded(text, encoding):
    return text.encode(encoding, "backslashreplace").decode(encoding) if encoding else text


def _visible(text, *, filename=False):
    """Escape terminal controls and undecodable filenames for display only."""
    if text.isprintable() and not (filename and "\\" in text):
        return text
    displayed = []
    for char in text:
        if char == "\\" and filename:
            displayed.append("\\\\")
        elif char.isprintable():
            displayed.append(char)
        elif 0xDC80 <= ord(char) <= 0xDCFF:
            displayed.append(f"\\x{ord(char) - 0xDC00:02x}")
        else:
            displayed.append(char.encode("unicode_escape").decode("ascii"))
    return "".join(displayed)


@dataclass(frozen=True)
class _Point:
    id: str
    name: str
    seq: int
    branch: str | None = None

    def label(self, room, encoding):
        suffix = f" #{self.seq}"
        if room <= len(suffix):
            return fit_text(suffix.strip(), room)
        return fit_text(_encoded(self.name, encoding), room - len(suffix)) + suffix


@dataclass
class _Patch:
    """Cache the bounded hunk's visible rows when the terminal width changes."""

    parts: tuple
    copy_text: str | None
    _size: tuple | None = None
    _rows: tuple = ()
    _choices: tuple = ()
    _starts: tuple = ()

    def position(self, chosen):
        return max(0, bisect_right(self._starts, _index(chosen)) - 1)

    def layout(self, width, encoding, chosen):
        if (width, encoding) != self._size:
            anchored = self._choices and self._choices[self.position(chosen)].key == chosen
            starts, rows, offset = [], [], 0
            for style, line in self.parts:
                text = _encoded(line, encoding)
                local = []
                rows.extend(
                    wrap_fragments([(style, text)], width, hang=0, starts=local, min_width=1)
                )
                starts.extend(offset + start for start in local)
                offset += len(text) + 1
            self._starts = tuple(starts)
            # The original character can now be in the middle of a row. Keep its key
            # through successive resizes until the reader chooses another row.
            if anchored:
                starts[self.position(chosen)] = _index(chosen)
            self._rows = tuple(rows)
            self._choices = tuple(
                Choice(f"compare-line:{pos}", ("compare-line",), "") for pos in starts
            )
            self._size = width, encoding
        return self._rows, self._choices


_STATUS = {
    "added": PASSED,
    "deleted": FAILED,
    "modified": ACCENT,
    "type changed": AMBER,
    "mode changed": AMBER,
}


@dataclass(frozen=True, eq=False)
class TimelineComparison:
    origin_position: tuple
    baselines: tuple[_Point, ...]
    before: _Point
    after: _Point
    stage: str = "files"
    files: tuple = ()
    file_choices: tuple = ()
    baseline_choices: tuple = ()
    file_position: tuple = (None, 0)
    matches: tuple = ()
    match_choices: tuple = ()
    saved_search: tuple = ()
    index: int | None = None
    patch: _Patch | None = None
    loading: bool = True
    notice: str = ""

    @classmethod
    def open(cls, panel, before, after, *, head=None):
        view, graph = panel.view, panel.view.graph
        if head is None:
            parent, selected = graph.nodes[before], graph.nodes[after]
            start = _Point(before, _visible(parent.label), parent.seq)
            target = _Point(after, _visible(selected.label), selected.seq)
            baselines = ()
        else:
            start = _Point(before, "Starting checkpoint", graph.nodes[before].seq)
            target = _Point(
                after, _visible(head.display_name), graph.nodes[after].seq, head.session
            )
            others = tuple(
                _Point(h.node, _visible(h.display_name), graph.nodes[h.node].seq, h.session)
                for h in graph.sorted_heads
                if h.session != head.session and h.node in graph.nodes
            )
            baselines = (start, *others)
        review = cls((view.chosen, view.top), baselines, start, target)
        view.page, view.graph_stop, view.said = "timeline-changes", None, ""
        review.show(panel)
        review.load(panel)

    def show(self, panel, position=(None, 0)):
        panel.view.comparison = self
        panel.view.chosen, panel.view.top = position
        panel._refresh()

    def accepts(self, action):
        if self.stage in ("files", "find") and action[0] == "compare-file":
            index = action[-1]
            return (
                type(index) is int
                and 0 <= index < len(self.file_choices)
                and self.file_choices[index].action == action
                and (self.stage != "find" or index in self.matches)
            )
        if self.stage == "bases" and action[0] == "compare-base":
            return any(choice.action == action for choice in self.baseline_choices)
        return self.stage == "file" and action == ("compare-line",)

    def filter_files(self, panel):
        view = panel.view
        query = view.search_query.casefold()
        matches = tuple(
            i
            for i, (path, _) in enumerate(self.files)
            if query in path.casefold() or query in _visible(path, filename=True).casefold()
        )
        choices = tuple(self.file_choices[i] for i in matches)
        chosen = view.chosen if _index(view.chosen) in matches and view.chosen else None
        if not chosen and choices:
            chosen = choices[0].key
        replace(self, matches=matches, match_choices=choices).show(panel, (chosen, 0))

    def open_found(self, panel):
        # Pasted input and Enter can arrive before the next terminal redraw.
        index = _index(panel.view.chosen)
        if panel.view.chosen is not None and index in self.matches:
            self.act(panel, self.file_choices[index].action)

    def close_find(self, view):
        view.search_query, view.search_cursor = self.saved_search
        view.search_editing = False
        return replace(self, stage="files", saved_search=(), matches=(), match_choices=())

    def act(self, panel, action):
        name = action[0]
        position = panel.view.chosen, panel.view.top
        if name == "compare-find" and self.stage == "files" and self.file_choices:
            view = panel.view
            finding = replace(
                self,
                stage="find",
                file_position=position,
                saved_search=(view.search_query, view.search_cursor),
            )
            view.search_query, view.search_cursor, view.search_editing = "", 0, True
            finding.filter_files(panel)
            return
        if name == "compare-copy":
            view = panel.view
            if self.patch is None or self.patch.copy_text is None or view.copying_patch:
                return
            task = panel.copy_patch(self.patch.copy_text)
            view.copying_patch = True

            def copied(_):
                view.copying_patch = False
                if panel.view is view:
                    panel._refresh()

            task.add_done_callback(copied)
            panel._refresh()
            return
        if name == "compare-with" and self.stage == "files" and self.baselines:
            choices = tuple(
                Choice(f"compare-base:{i}", ("compare-base", self.after.id, i, point.id), "select")
                for i, point in enumerate(self.baselines)
            )
            selected = choices[self.baselines.index(self.before)].key
            replace(self, stage="bases", baseline_choices=choices, file_position=position).show(
                panel, (selected, 0)
            )
            return
        if not self.accepts(action):
            return
        if name == "compare-line":
            panel._refresh()
        elif name == "compare-file":
            files = self.close_find(panel.view) if self.stage == "find" else self
            opened = replace(
                files,
                stage="file",
                index=action[-1],
                file_position=position,
                patch=None,
                notice="",
                loading=True,
            )
            opened.show(panel)
            opened.load(panel)
        elif name == "compare-base":
            point = self.baselines[action[-2]]
            if point == self.before:
                self.back(panel)
                return
            changed = replace(
                self,
                stage="files",
                before=point,
                files=(),
                file_choices=(),
                notice="",
                loading=True,
            )
            changed.show(panel)
            changed.load(panel)

    def back(self, panel):
        if self.stage == "find":
            self.close_find(panel.view).show(panel, self.file_position)
        elif self.stage == "files":
            panel.view.comparison, panel.view.page = None, "timelines"
            panel.view.chosen, panel.view.top = self.origin_position
            panel.refresh_graph(force=True)
        else:
            resume_load = self.stage == "bases" and self.loading
            files = replace(
                self,
                stage="files",
                index=None,
                patch=None,
                notice=self.notice if self.stage == "bases" else "",
                loading=resume_load,
            )
            files.show(panel, self.file_position)
            if resume_load:
                # The list may have been loading when the user opened its baseline menu.
                files.load(panel)

    def load(self, panel):
        controls, view, session = panel.controls, panel.view, panel.session_id
        path = self.files[self.index][0] if self.stage == "file" else None
        previous = panel._comparison_task

        def current():
            return (
                panel.view is view
                and view.comparison is self
                and panel.controls is controls
                and panel.session_id == session
            )

        async def read():
            # A disk read may already be running in a worker thread. Let it finish,
            # then read only the comparison still on screen.
            if previous is not None and not previous.done():
                await asyncio.wait((previous,))
            if not current():
                return
            try:
                result = controls.timeline_changes(self.before.id, self.after.id, path)
                if inspect.isawaitable(result):
                    result = await result
                if not current():
                    return
                if not result.ok:
                    raise ValueError(result.words or "Could not read the saved changes.")
                data = result.value
                if (
                    data["before"] != self.before.id
                    or data["after"] != self.after.id
                    or data.get("path") != path
                ):
                    raise ValueError(
                        "The result refers to different checkpoints or a different file."
                    )
                if path is None:
                    files = tuple((row["path"], row["status"]) for row in data["files"])
                    choices = tuple(
                        Choice(
                            f"compare-file:{i}",
                            ("compare-file", self.before.id, self.after.id, i),
                            "view",
                        )
                        for i in range(len(files))
                    )
                    loaded = replace(self, files=files, file_choices=choices, loading=False)
                else:
                    status = _visible(data["status"].capitalize())
                    parts = [(TITLE, status + "  " + _visible(path, filename=True))]
                    for line in data["lines"]:
                        style = (
                            PASSED
                            if line.startswith("+")
                            else FAILED
                            if line.startswith("-")
                            else ACCENT
                            if line.startswith("@@")
                            else ""
                        )
                        parts.append((style, _visible(line)))
                    if data["notice"]:
                        parts.append((DIM, _visible(data["notice"])))
                    text = "\n".join(data["lines"]) if panel.copy_patch and data["lines"] else None
                    loaded = replace(self, patch=_Patch(tuple(parts), text), loading=False)
            except Exception as error:
                loaded = replace(
                    self,
                    notice=_visible(str(error) or "Could not read the saved changes."),
                    loading=False,
                )
            if current():
                loaded.show(panel)

        panel._comparison_task = asyncio.get_running_loop().create_task(read())

    def frame(self, frame, height):
        if height <= 0:
            return frame.render([], 0)
        top, footer = [], []
        title = {
            "files": "Compare changes" if self.baselines else "Changes since parent",
            "bases": "Compare with…",
            "find": "Find changed file",
            "file": "File changes",
        }[self.stage]
        if height >= 2 and (self.stage != "find" or height >= 3):
            back = "Esc Back" if frame.inner >= 21 else "Esc"
            top.append(
                frame.row(
                    [(TITLE, title)],
                    [(ACCENT, back)],
                    words=[(frame.inner - len(back), frame.inner, ("escape",), "Esc")],
                )
            )
        if height >= 5:
            for caption, point in (("From  ", self.before), ("To    ", self.after)):
                top.append(
                    frame.row(
                        [
                            (DIM, caption),
                            ("", point.label(frame.inner - len(caption), frame.graph_encoding)),
                        ]
                    )
                )
        if self.stage == "find" and height >= 2:
            top.append(frame.search_row(files=True))
        if self.stage == "files" and height >= 3:
            actions = [("b", "Compare with…", ("compare-with",))] if self.baselines else []
            if self.file_choices:
                actions.extend(
                    [("/", "Find file", ("compare-find",)), ("Enter", "view", ("activate",))]
                )
            if actions:
                footer.append(frame.key_row(actions))
        elif (
            self.patch
            and self.patch.copy_text is not None
            and not frame.view.copying_patch
            and height >= 3
        ):
            footer.append(frame.key_row([("c", "Copy patch", ("compare-copy",))]))
        choices, get_rows = self.rows(frame)
        frame.choices = choices
        room = max(1, height - len(top) - len(footer))
        index = self.patch.position(frame.view.chosen) if self.patch else _index(frame.view.chosen)
        if self.stage == "find":
            index = bisect_left(self.matches, index)
        index = min(len(choices) - 1, max(0, index))
        start = max(0, min(frame.view.top, index, len(choices) - room), index - room + 1)
        groups = [get_rows(i) for i in range(start, index + 1)]
        used = sum(len(group) for group in groups)
        while used > room and start < index:
            used -= len(groups.pop(0))
            start += 1
        for i in range(index + 1, len(choices)):
            if used >= room:
                break
            group = get_rows(i)
            groups.append(group)
            used += len(group)
        body = [row for group in groups for row in group][:room]
        if not body:
            if self.stage == "find":
                message = "No matching files"
            elif self.loading:
                message = "Loading file changes…" if self.stage == "file" else "Loading changes…"
            else:
                message = (
                    "No changes between these checkpoints"
                    if self.baselines
                    else "No file changes since parent."
                )
            body = [
                frame.row(parts)
                for parts in wrap_fragments(
                    [(DIM, _encoded(self.notice or message, frame.graph_encoding))],
                    frame.inner,
                    min_width=1,
                )
            ][:room]
        return frame.render_graph(
            top + body + [frame.blank() for _ in range(room - len(body))] + footer, start, height
        )

    def rows(self, frame):
        if self.stage == "file":
            wrapped, choices = (
                self.patch.layout(frame.inner, frame.graph_encoding, frame.view.chosen)
                if self.patch
                else ((), ())
            )

            def file_line(i):
                row = frame.row(wrapped[i], choice=choices[i], chevron=False)
                if frame.view.browsing and choices[i].key == frame.view.chosen:
                    row.parts = [
                        ((style + " class:timeline-selected").strip(), text)
                        for style, text in row.parts
                    ]
                return [row]

            return choices, file_line
        if self.stage == "bases":

            def baseline(i):
                return [
                    frame.row(
                        [("", self.baselines[i].label(frame.inner - 2, frame.graph_encoding))],
                        choice=self.baseline_choices[i],
                        lead=True,
                        chevron=False,
                    )
                ]

            return self.baseline_choices, baseline

        def changed_file(i):
            if self.stage == "find":
                i = self.matches[i]
            path, status = self.files[i]
            parts = [
                (_STATUS.get(status, DIM), _visible(status.capitalize()) + "  "),
                ("", _encoded(_visible(path, filename=True), frame.graph_encoding)),
            ]
            lines = wrap_fragments(parts, max(1, frame.inner - 2), hang=0, min_width=1)
            if len(lines) > 2:
                # The file's detail view has its complete path.
                lines = [lines[0], [(DIM, "…"), *lines[-1]]]
            return [
                frame.row(
                    line if j == 0 else [("", "  "), *line],
                    choice=self.file_choices[i],
                    lead=j == 0,
                    chevron=False,
                )
                for j, line in enumerate(lines)
            ]

        return self.match_choices if self.stage == "find" else self.file_choices, changed_file


def _index(chosen):
    try:
        return int((chosen or "").rsplit(":", 1)[-1])
    except ValueError:
        return 0
