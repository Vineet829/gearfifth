"""The Activity panel beside the conversation: what the agent is doing, at a glance.

``draw`` turns an ``activity.Activity`` snapshot into styled rows for a width and a
height. It is pure: the same snapshot, size, time and ``View`` give the same rows,
so it is tested without a terminal. The window, its keys and its clicks live in
``ActivityPanel`` further down; what the panel asks of the runtime goes through
``ActivityPanel.controls`` (panel_controls.PanelControls), and watches go to the model.

The overview follows the task's individual steps and shows plan progress and
timing. The request, live loading indicator, approval prompt and reply live in
the conversation. The step list can also be grouped into chapters.
The panel uses the terminal's own background, light rules, one accent, amber for
attention, and red and green for outcomes.
"""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import re
import sys
import time
import unicodedata
from bisect import bisect_left, bisect_right
from dataclasses import dataclass, field, fields, replace
from functools import cached_property
from heapq import heapify, heappop, heappush
from typing import TYPE_CHECKING
from weakref import WeakValueDictionary
from zlib import crc32

from prompt_toolkit.data_structures import Point
from prompt_toolkit.filters import Condition, has_selection
from prompt_toolkit.key_binding import KeyBindings
from prompt_toolkit.keys import Keys
from prompt_toolkit.layout import VSplit, Window
from prompt_toolkit.layout.controls import UIContent, UIControl
from prompt_toolkit.mouse_events import MouseButton, MouseEventType
from prompt_toolkit.utils import get_cwidth

from . import custom_rules
from .activity import AWAY_MS, ActivityModel, plural
from .activity_timeline import TimelineStep, tool_nouns
from .terminal_pixels import pixels_available, tab_strip
from .terminal_select import cell_index, highlight, word_span
from .terminal_style import clock, fit_text, took, wrap_fragments
from .terminal_work import PAGES as WORK_PAGES
from .terminal_work import TerminalWork, work_rows
from .work_panel import (
    ACTIVITY_PAGES,
    WORK_TABS,
    WORK_VIEWS,
    grouped_steps,
    option_heading,
    rule_choices,
    work_tab,
)

if TYPE_CHECKING:
    from .terminal_timeline_changes import TimelineComparison

# Panel content widths exclude the one-column rule on the left.
PANEL_COLUMNS = 42
WIDE_PANEL_COLUMNS = 96
TIMELINES_PAGES = {"timelines", "checkpoint-steps", "timeline-changes", "branch-result"}
# Columns of space left and right of the text: nothing touches the panel's edges.
MARGIN = 2
_SHORT_FAILURES = {"path not found": "missing", "invalid arguments": "invalid input"}
_STEP_ENTER = {
    "note": "write",
    "stop-job": "review",
    "stop-task": "review",
    "confirm-stop-job": "confirm",
    "confirm-stop-task": "confirm",
}
# The marks; the plain set is used where one of them is not one cell wide.
MARKS = {
    "active": "•",
    "failed": "✗",
    "passed": "✓",
    "you": "?",
    "end": "◇",
    "thin": "─",
    "future": "┄",
    "heavy": "━",
    "more": "›",
    "rule": "│",
    "focused_rule": "┃",
    "watch": "○",
    "up": "↑",
    "down": "↓",
}
PLAIN = {
    "active": ">",
    "failed": "x",
    "passed": "v",
    "you": "?",
    "end": "*",
    "thin": "-",
    "future": ".",
    "heavy": "=",
    "more": ">",
    "rule": "|",
    "focused_rule": "#",
    "watch": "o",
    "up": "^",
    "down": "v",
}
# The marks a snapshot's own words may hold, as the plain set says them.
_PLAIN_WORDS = str.maketrans({MARKS[name]: PLAIN[name] for name in MARKS})
# Line breaks and other controls in a snapshot's words, drawn as spaces.
_CONTROLS = re.compile(r"[\x00-\x1f\x7f]")
# Only the local pixel renderer can draw blocks. Strip them from external words.
_BLOCKS = re.compile("[▀-▟■□▬▮▰▱]")

# The styles: nothing else is drawn with.
TITLE = "class:panel-title"
DIM = "class:panel-dim"
RULE = "class:panel-rule"
ACCENT = "class:panel-accent"
STATE = "class:panel-state"
AMBER = "class:panel-amber"
FAILED = "class:panel-failed"
PASSED = "class:panel-passed"

PAGES = ("track", "rules", "step_menu", "prompt_reader")
_COMPARISON_NAVIGATION = {
    "toggle",
    "browse",
    "activate",
    "escape",
    "edge",
    "page",
    "graph-show",
    "graph-refresh",
}
# Chapter filter (v): what its steps list keeps.
FILTERS = ("all", "edits", "runs", "failures", "my turns")
_KEEPS = {
    "edits": lambda step: step.kind == "edit",
    "runs": lambda step: step.kind == "run",
    "failures": lambda step: step.mark == "failed",
    "my turns": lambda step: step.kind == "you",
}
# A chapter's title column and its length line's longest.
CHAPTER_TITLE = 20
CHAPTER_CELLS = 6
SIGNS = {"slipping": "slipping", "circles": "going in circles"}
# How long a block holds its place when the panel is short: higher stays longer.
NEVER = 99
# A page shown with fewer rows than this scrolls only after the empty rows went.
PAGE_LEAST = 6


@dataclass
class View:
    """What the person did with the panel."""

    # The open page (track or rules), or None for the calm view.
    page: str | None = None
    # The panel has the keyboard (F3, or a click on a row).
    browsing: bool = False
    # The chosen row's key (a Choice's), and a page's row opened in place.
    chosen: str | None = None
    opened: str | None = None
    # Only the opened failure can hold a short, redacted excerpt. It is not
    # part of the searchable timeline, exported steps, or the session model.
    preview_seq: int | None = None
    preview_in_chat: bool = False
    preview: tuple[str, bool] | None = field(default=None, repr=False)
    # Chapter filter: an index into FILTERS.
    filter: int = 0
    folded_chapter: str | None = None  # suppress the live preview after closing it
    menu_prompts: tuple | None = None  # folded list position while choosing a step view
    # A long page's first row shown.
    top: int = 0
    # The overview follows new steps until the reader moves back in time.
    follow: bool = True
    # The full timeline's size when the reader stopped following.
    review_at: int | None = None
    search_query: str = ""
    search_editing: bool = False
    exact_filter: bool = False
    search_cursor: int = 0
    before_search: tuple | None = None
    _listings: _TimelineListings = field(
        default_factory=lambda: _TimelineListings(), init=False, repr=False, compare=False
    )
    # An earlier task expanded in Steps (oldest first).
    past: int | None = None
    # Prompt within the selected task. None follows the newest prompt.
    prompt: int | None = None
    reader: tuple | None = field(default=None, repr=False)  # previous page, position, text
    _range: tuple = field(default=(), init=False, repr=False, compare=False)
    # The stop points (p) or watches (t) offered for the chosen row:
    # (words, kind, subject, value) each.
    chooser: tuple = ()
    watching: bool = False
    rule_draft: custom_rules.Draft | None = None
    graph_save_task: asyncio.Future | None = field(default=None, repr=False)
    # The note being written (m), or None.
    field: str | None = None
    note_target: str = ""
    note_pending: object | None = None
    # Live controls belong to one journal task. A confirmed stop also names its row.
    control_scope: tuple[int, str] | None = None
    can_steer: bool = False
    hold_requested: bool = False
    confirming: tuple[str, str] | None = None
    # A call's words when it did not work (or where an export went): one quiet row
    # until ``said_until`` (ms).
    said: str = ""
    said_until: int = 0
    graph_available: bool = False
    step_session: str | None = None
    step_has_checkpoint: bool = False
    graph_pending: str = ""
    graph_issue: str = ""
    graph_scope_blocked: bool = False
    graph: _CheckpointGraph | None = None
    # A checkpoint whose branch heads are open, or "*" for every timeline.
    graph_heads: str | None = None
    graph_stop: tuple | None = None
    graph_anchor: str | None = None
    graph_saved_node: str | None = None
    graph_more: bool = False
    graph_all: bool = False
    graph_started_agent: tuple[str, str] | None = None
    graph_start_origin: tuple[str, str, str] | None = None
    graph_steps: tuple[TimelineStep, ...] = ()
    # The branch being read, captured on opening, and its list's scroll position.
    branch_result: tuple[_Head, int] | None = None
    comparison: TimelineComparison | None = None
    copying_patch: bool = False
    # Drawn over the conversation (a narrow terminal), not beside it.
    overlay: bool = False
    work: TerminalWork | None = None
    everything: bool = False
    chapter_step: str | None = None
    wide_tabs: frozenset[str] = frozenset({"timelines"})
    pause_scope: tuple[int, str] | None = None

    @property
    def tab(self):
        return work_tab(self.page) if self.page in WORK_PAGES else "activity"

    @property
    def width_tab(self):
        if self.page in TIMELINES_PAGES:
            return "timelines"
        return self.page if self.page in ("changes", "rules") else "activity"

    @property
    def activity_pages(self):
        return tuple(
            (number, "activity" if page == "steps" else page)
            for number, page in enumerate(ACTIVITY_PAGES, 1)
            if page != "timelines" or (self.work and self.graph_available)
        )

    def prompt_number(self, task):
        return len(task.followups) if self.prompt is None else min(self.prompt, len(task.followups))

    def prompt_steps(self, task):
        steps = task.timeline
        if not self.work or not task.followups:
            return steps
        part = self.prompt_number(task)
        start = task.followups[part - 1][0] if part else 0
        end = task.followups[part][0] if part < len(task.followups) else len(steps)
        # Summary already has the prompt as its heading. Everything retains its receipt.
        if part and not (self.everything or self.search_query or self.chapter_step):
            start += 1
        if not self._range or self._range[0] is not steps or self._range[1:3] != (start, end):
            self._range = (steps, start, end, steps[start:end])
        return self._range[3]

    def timeline_listing(self, steps: tuple[TimelineStep, ...]) -> _TimelineListing:
        """The current search results and their keyboard rows, in timeline order."""
        listing = self._listings.get(steps, self.search_query, exact=self.exact_filter)
        if self.work and not self.everything and not self.search_query.strip():
            if self.chapter_step and self.chosen == self.chapter_step:
                return listing.with_step(self.chapter_step)
            return listing.condensed
        return listing

    def reset_search(self):
        self.before_search = None
        self.exact_filter = False
        self.search_query, self.search_cursor, self.search_editing = "", 0, False

    def position(self) -> tuple:
        return self.chosen, self.opened, self.top, self.follow, self.review_at

    def restore_position(self, position: tuple) -> None:
        self.chosen, self.opened, self.top, self.follow, self.review_at = position


@dataclass(frozen=True)
class Target:
    """A part of a drawn row a click acts on, and the key that does the same."""

    row: int
    start: int  # its first cell
    end: int  # the cell after its last
    action: tuple  # what ActivityPanel.click does: ("press", key, action), ("toggle",), ...
    key: str  # the key that does the same, as the key row names it
    hint: str = ""


class Targets:
    """The click targets of one drawn frame: every one has a key that does the same."""

    def __init__(self, items=()):
        self.items = list(items)

    def __iter__(self):
        return iter(self.items)

    def __len__(self):
        return len(self.items)

    def at(self, x: int, y: int) -> Target | None:
        """The target at cell (x, y) of the panel, or None."""
        return next(
            (item for item in self.items if item.row == y and item.start <= x < item.end), None
        )


@dataclass(frozen=True)
class Choice:
    """A row that can be chosen (↑↓) and opened (Enter, or a click): it ends in ›."""

    key: str
    action: tuple  # what Enter does
    enter: str = "open"  # Enter's word in the key row
    kind: str = ""  # index, summary, chapter, step, rule, add, export, agent, pick
    step_ids: tuple = ()  # the steps it stands for: p, m, w and b act on them
    about: str = ""  # its time and sentence, for a note


@dataclass(frozen=True)
class _Checkpoint:
    id: str
    parent: str | None
    session: str
    seq: int
    label: str
    ts_ms: int


@dataclass(frozen=True)
class _Head:
    session: str
    name: str
    node: str | None
    status: str
    state: str = ""
    task_seq: int | None = None
    instance: str = ""
    run_state: str = ""
    run_detail: str = ""
    can_review: bool = False
    can_assign: bool = True
    run_task: str = ""
    base: str | None = None
    title: str = ""
    display_name: str = ""

    def work(self, current):
        if self.can_review:
            return ("a", "Review approval", ("graph-work", self.session, "review"))
        if self.session != current and self.can_assign and self.parked():
            return ("t", "Assign task", ("graph-work", self.session, "assign"))
        return None

    def parked(self):
        return (
            self.status in ("saved", "parked")
            and self.state in ("", "idle")
            and self.run_state not in ("starting", "running", "approval")
        )

    def controls(self):
        if (
            self.can_review
            or self.run_state == "approval"
            or type(self.task_seq) is not int
            or self.task_seq < 1
            or not self.instance
        ):
            return ()
        allowed = _HEAD_CONTROLS.get(self.state, ())
        return tuple(
            (
                key,
                verb.capitalize(),
                ("graph-control", self.session, verb, self.task_seq, self.instance),
            )
            for key, verb in allowed
        )


_HEAD_CONTROLS = {
    "running": (("h", "hold"), ("x", "stop")),
    "holding": (("r", "resume"), ("x", "stop")),
    "held": ((".", "step"), ("r", "resume"), ("x", "stop")),
}
_HEAD_STATUS = {
    "running": "Running",
    "held": "Held",
    "holding": "Hold requested",
    "waiting": "Needs input",
    "stopping": "Stopping",
    "idle": "Idle",
}
_RUN_STATUS = {
    "starting": "Starting",
    "running": "Running",
    "approval": "Needs input",
    "completed": "Completed",
    "stopped": "Stopped",
    "failed": "Failed",
}
_LANE_STYLES = (ACCENT, "class:timeline-violet", PASSED, FAILED, "class:timeline-cyan")
_GRAPH_MARKS = "─│●○├┤┼╰╯┴…·›"


class _CheckpointGraph:
    """Lay out saved checkpoints once. Live agent controls can change between saves."""

    def __init__(self, value, *, everything=False):
        self._read_heads(value)
        nodes = value.get("nodes", ())
        self.has_activity = any(n.get("activity_only") for n in nodes)
        self.grouped = set()
        if not everything and self.has_activity:
            self.grouped = {n["id"] for n in nodes if "summary_parent" in n}
            nodes = [
                {**n, "parent": n.get("summary_parent", n["parent"])}
                for n in nodes
                if not n.get("activity_only")
            ]
        self._layout(nodes)

    def update_status(self, value):
        # The index shares its immutable node list until a checkpoint or branch changes.
        # A hold, approval or task result only needs to update the branch controls.
        if value.get("nodes") is not self.source.get("nodes") or self.current != value.get(
            "current"
        ):
            return False
        if {row["session"]: row["node"] for row in value["heads"]} != {
            session: head.node for session, head in self.heads.items()
        }:
            return False
        self._read_heads(value)
        return True

    def _read_heads(self, value):
        self.source = value
        self.current = value.get("current")
        self.heads = {}
        self.at_node = {}
        for item in value.get("heads", ()):
            live = item.get("live") or {}
            head = _Head(
                item["session"],
                item["name"] or item["session"],
                item["node"],
                item["status"],
                live.get("state", ""),
                live.get("task_seq"),
                live.get("instance", ""),
                item.get("run_state", ""),
                item.get("run_detail", ""),
                bool(item.get("can_review")),
                item.get("can_assign", True),
                item.get("run_task", ""),
                item.get("base"),
                item.get("title") or "",
                item.get("display_name") or item.get("title") or item["name"] or item["session"],
            )
            self.heads[head.session] = head
            self.at_node.setdefault(head.node, []).append(head)
        self.head_choices = {}
        for session, head in self.heads.items():
            if not head.parked() and (head.state or head.status == "open" or head.run_state):
                action, enter = ("graph-agent", session, head.controls()), ""
            else:
                action, enter = ("graph-open", session), "open"
            self.head_choices[session] = Choice("head:" + session, action, enter, "head")

        def head_order(h):
            return h.session != self.current, h.name.casefold(), h.session

        self.sorted_heads = sorted(self.heads.values(), key=head_order)
        for tips in self.at_node.values():
            tips.sort(key=head_order)
        self._branch_lists = {}
        self.current_node = self.heads[self.current].node if self.current in self.heads else None
        names = {
            h.session: (h.name.casefold(), h.title.casefold(), h.display_name.casefold())
            for h in self.heads.values()
        }
        if names != getattr(self, "_find_names", None):
            self._find_names = names
            self._find_query = None

    def find(self, query: str) -> tuple[int, ...]:
        """Matching positions in the original graph, cached through redraws and status ticks."""
        query = query.strip().casefold()
        if self._find_query != query:
            if re.fullmatch(r"#[0-9]+", query):
                number = query[1:].lstrip("0") or "0"
                matches = (i for i, n in enumerate(self.order) if str(n.seq) == number)
            elif query:
                branches = {
                    sid for sid, names in self._find_names.items() if any(query in n for n in names)
                }
                tips = {self.heads[sid].node for sid in branches}
                matches = (
                    i
                    for i, n in enumerate(self.order)
                    if query in n.label.casefold() or n.session in branches or n.id in tips
                )
            else:
                matches = ()
            self._find_matches = tuple(matches)
            self._find_query = query
        return self._find_matches

    def branch_list(self, scope):
        """Reuse the branch rows while the reader moves, until head data changes."""
        if scope not in self._branch_lists:
            heads = self.sorted_heads if scope == "*" else self.at_node.get(scope, ())
            self._branch_lists[scope] = heads, [self.head_choices[head.session] for head in heads]
        return self._branch_lists[scope]

    def _layout(self, nodes):
        self.nodes = {}
        for item in nodes:
            node = _Checkpoint(
                **{f: item[f] for f in ("id", "parent", "session", "seq", "label", "ts_ms")}
            )
            self.nodes[node.id] = node
        # A clock can move backwards and several agents can finish in the same millisecond.
        # Keep every child above its parent, breaking ties between ready tips by time.
        children = dict.fromkeys(self.nodes, 0)
        for node in self.nodes.values():
            if node.parent in children:
                children[node.parent] += 1

        def priority(node):
            return -node.ts_ms, -node.seq, node.id

        ready = [priority(n) for n in self.nodes.values() if not children[n.id]]
        heapify(ready)
        self.order = []
        while ready:
            node = self.nodes[heappop(ready)[2]]
            self.order.append(node)
            if node.parent in children:
                children[node.parent] -= 1
                if not children[node.parent]:
                    heappush(ready, priority(self.nodes[node.parent]))
        self.positions = {node.id: i for i, node in enumerate(self.order)}
        self.choices = [
            Choice(
                "checkpoint:" + n.id,
                ("checkpoint", n.id),
                "open" if n.id in self.at_node else "parent" if n.parent in self.positions else "",
                "checkpoint",
            )
            for n in self.order
        ]
        self.lanes = {}
        bounds = {}
        for i, node in enumerate(self.order):
            end = self.positions.get(node.parent, i)
            span = bounds.setdefault(node.session, [i, end])
            span[1] = max(span[1], end)
        roots = [n for n in self.order if n.parent not in self.nodes]
        self.root = min(roots, key=lambda n: (n.ts_ms, n.id)) if roots else None
        main = self.root.session if self.root else None
        busy, free, next_lane = [], [], 1
        if main is not None:
            self.lanes[main] = 0
        for session, (start, end) in sorted(bounds.items(), key=lambda item: item[1][0]):
            if session == main:
                continue
            while busy and busy[0][0] < start:
                heappush(free, heappop(busy)[1])
            if free:
                lane = heappop(free)
            else:
                lane, next_lane = next_lane, next_lane + 1
            self.lanes[session] = lane
            heappush(busy, (end, lane))
        self.colors = {
            session: _LANE_STYLES[crc32(session.encode()) % len(_LANE_STYLES)]
            for session in (*self.lanes, *self.heads)
        }
        if main:
            self.colors[main] = AMBER
        self.lane_count = max(self.lanes.values(), default=0) + 1
        self.spans = [[] for _ in range(self.lane_count)]
        self.joins = {}
        for i, n in enumerate(self.order):
            parent_i = self.positions.get(n.parent)
            if parent_i is None:
                continue
            lane = self.lanes[n.session]
            spans = self.spans[lane]
            if spans and spans[-1][2] == n.session and spans[-1][1] >= i:
                start, end, _ = spans[-1]
                spans[-1] = (start, max(end, parent_i), n.session)
            else:
                spans.append((i + 1, parent_i, n.session))
            if lane != self.lanes[self.nodes[n.parent].session]:
                self.joins.setdefault(parent_i, {})[lane] = n.session
        self.starts = [[s[0] for s in spans] for spans in self.spans]
        self.join_lanes = {row: sorted(joins) for row, joins in self.joins.items()}

    def name(self, session):
        head = self.heads.get(session)
        return head.display_name if head else session or ""

    def main_start(self, head):
        if (
            self.root
            and self.root.parent is None
            and self.root.session == head.session
            and not head.base
            and head.node in self.nodes
        ):
            return head.node
        return None

    def comparison_points(self, head):
        before = head.base
        if (
            before is None
            and self.root
            and self.root.parent is None
            and self.root.session == head.session
        ):
            before = self.root.id
        if before in self.nodes and head.node in self.nodes:
            return before, head.node
        return None

    def initial(self):
        head = self.heads.get(self.current)
        if head and head.node in self.positions:
            return "checkpoint:" + head.node
        return self.choices[0].key if self.choices else None

    def line_session(self, lane, row):
        index = bisect_right(self.starts[lane], row) - 1
        if index >= 0:
            _, end, session = self.spans[lane][index]
            if row <= end:
                return session
        return None

    def gutter(self, row, first, count, plain):
        """The stems and elbows reaching this exact checkpoint, clipped to a lane window."""
        node = self.order[row]
        lane = self.lanes[node.session]
        joins = self.joins.get(row, {})
        join_lanes = self.join_lanes.get(row, ())
        low = min(lane, join_lanes[0]) if join_lanes else lane
        high = max(lane, join_lanes[-1]) if join_lanes else lane

        def branch_color(col):
            # Color each horizontal segment after the branch it actually leads to.
            index = bisect_right(join_lanes, col) - (col < lane)
            return self.colors[joins[join_lanes[index]]]

        parts = []
        for col in range(first, first + count):
            stem = self.line_session(col, row)
            style = self.colors.get(stem or node.session, ACCENT)
            if col == lane:
                active = self.current_node == node.id
                mark = ("@" if active else "o") if plain else ("●" if active else "○")
                style = self.colors[node.session]
            elif low <= col <= high:
                if stem and col not in joins:
                    # A different branch passes this row without joining this parent.
                    mark = "|" if plain else "│"
                elif plain:
                    mark = "+" if stem else "-"
                elif stem and self.line_session(col, row + 1) == stem:
                    mark = "├" if col == low else "┤" if col == high else "┼"
                elif stem:
                    mark = "╰" if col == low else "╯" if col == high else "┴"
                else:
                    mark = "─"
                if not stem:
                    style = branch_color(col)
            else:
                mark = ("|" if plain else "│") if stem else " "
            parts.append((style, mark))
            if col < first + count - 1:
                if low <= col < high:
                    parts.append((branch_color(col), "-" if plain else "─"))
                else:
                    parts.append((style, " "))
        if first:
            marker = "<" if lane < first or low < first <= high else " "
            parts.insert(0, (self.colors[node.session], marker))
        if first + count < self.lane_count:
            marker = ">" if lane >= first + count or low < first + count <= high else " "
            parts.append((self.colors[node.session], marker))
        return parts


@dataclass
class Drawn:
    rows: list
    targets: Targets = field(default_factory=Targets)
    # Every row that can be chosen, top to bottom, those a long page scrolled away too.
    choices: list = field(default_factory=list)
    # A long page's first row shown.
    top: int = 0
    # The note field's cursor (x, y), while one is written.
    cursor: tuple | None = None


@dataclass
class _Row:
    parts: list
    choice: Choice | None = None
    # Words of their own that a click acts on: (start, end, action, key), in text cells.
    words: list = field(default_factory=list)
    cursor: int | None = None
    margin: int | None = None


@dataclass
class _Block:
    rows: list
    keep: int  # higher stays longer when the panel is short
    gap: int | None = None  # an empty row above it, and how long that stays
    bottom: bool = False  # pinned to the bottom
    page: bool = False  # takes what is left, scrolled to its chosen row
    timeline: bool = False  # render only the visible events of the overview


def marks() -> dict:
    """The marks to draw with: the plain set when one of them is not one cell wide."""
    if all(get_cwidth(mark) == 1 for mark in MARKS.values()):
        return MARKS
    return PLAIN


def _span(low: int, high: int) -> str:
    """A usual time: "6–9s", "1:10–2:05"."""
    if high < 60_000:
        return f"{max(0, low) // 1000}–{high // 1000}s"
    return f"{took(low)}–{took(high)}"


def _count(number: int, one: str, many: str) -> str:
    return f"{number} {one if number == 1 else many}"


def _cells(parts) -> int:
    return sum(get_cwidth(part[1]) for part in parts)


def _clean(text, *, preserve=False) -> str:
    """Clean one row. Keep indentation in code and recorded output."""
    if preserve:
        text = str(text or "").expandtabs(4)
    text = _BLOCKS.sub("", _CONTROLS.sub(" ", str(text or "")))
    return text if preserve else " ".join(text.split())


def _unmark(text: str) -> tuple[str, str]:
    """A list item's leading mark ("✗ pytest -q…", "▓ names.py…") and the rest."""
    text = str(text or "")
    if len(text) > 2 and text[1] == " " and not text[0].isalnum():
        return text[0], text[2:]
    return "", text


def _cut(text: str, room: int) -> str:
    """``text`` in ``room`` cells, cut at a word's end with "…" when it can."""
    if get_cwidth(text) <= room:
        return text
    if room <= 1:
        return fit_text(text, room)
    head = fit_text(text, room)[:-1]
    if not text[len(head) : len(head) + 1].isspace() and " " in head:
        space = head.rfind(" ")
        if space > room // 2:
            head = head[:space]
    return head.rstrip(" ·,:") + "…"


def _middle(text: str, room: int) -> str:
    """``text`` in ``room`` cells, cut in its middle: its start and its end stay."""
    if get_cwidth(text) <= room:
        return text
    if room < 3:
        return fit_text(text, room)
    first = fit_text(text, room - (room - 1) // 2)[:-1].rstrip()
    last = fit_text(text, room - get_cwidth(first), keep_end=True)[1:].lstrip()
    return first + "…" + last


def _path_caption(label: str, target: str, room: int) -> str:
    """Keep the action and the closest folders that distinguish this filename."""
    if target and label.endswith(target):
        action, path = label[: -len(target)].rstrip(" ·"), target
    else:
        action, _, path = label.partition(" ")
    folders = path.rstrip("/").split("/")
    filename = folders.pop()
    short_action = action.removeprefix("Subagent · ")
    for prefix in dict.fromkeys((action, short_action)):
        if get_cwidth(prefix + " " + path) <= room:
            return prefix + " " + path
        available = room - get_cwidth(prefix + " …/")
        if get_cwidth(filename) <= available:
            suffix = filename
            for folder in reversed(folders):
                longer = folder + "/" + suffix
                if not folder or get_cwidth(longer) > available:
                    break
                suffix = longer
            return prefix + " …/" + suffix
    available = room - get_cwidth(short_action) - 1
    if available < 3:
        return _cut(short_action, room)
    return short_action + " " + _middle(filename, available)


def _fit(parts, room: int) -> list:
    """Styled parts in ``room`` cells: the part that overflows is cut with "…"."""
    result, used = [], 0
    for style, text in parts:
        cells = get_cwidth(text)
        if used + cells <= room:
            result.append((style, text))
            used += cells
            continue
        if room - used > 0:
            result.append((style, _cut(text, room - used)))
        break
    return result


def _wrap(text: str, room: int, most: int) -> list[str]:
    """``text`` in rows of ``room`` cells, broken between its " · " parts where they fit,
    else between words, at most ``most`` rows; the last is cut with "…" when more is left."""
    parts = text.split(" · ")
    if all(get_cwidth(part) <= room for part in parts):
        rows = []
        while parts and len(rows) < most:
            line = parts.pop(0)
            while parts and get_cwidth(line + " · " + parts[0]) <= room:
                line += " · " + parts.pop(0)
            rows.append(line)
        if parts:
            rows[-1] = _cut(rows[-1] + " · " + " · ".join(parts), room)
        return rows
    rows, words = [], text.split(" ")
    while words and len(rows) < most:
        line = words.pop(0)
        while words and get_cwidth(line + " " + words[0]) <= room:
            line += " " + words.pop(0)
        rows.append(line)
    if words:
        rows[-1] = rows[-1] + " " + " ".join(words)
    return [_cut(row, room) for row in rows]


def _step_actions(activity, event, task_seq, view) -> list[tuple[str | None, str]]:
    if event.job_id:
        if event.running and event.right != "stopping":
            return [("stop-job", "Stop job")]
        return []
    if not view.can_steer or activity.task_ended_ms is not None:
        return []
    if event.parent_call_id:
        # Nested tools are observed individually; the foreground task receives steering.
        return [("note", "Note to main agent")]
    actions = [("note", "Note about this step")]
    state = activity.hold.state if activity.hold else ""
    if (
        state == "held"
        or view.hold_requested
        or event.running
        or event.seq == task_seq
        or (activity.timeline and event is activity.timeline[-1])
    ):
        if state == "held":
            actions += [("step", "Run one step"), ("resume", "Resume task")]
        elif view.hold_requested:
            actions.append((None, "Hold requested"))
        elif state != "stepping":
            actions.append(("hold", "Hold before next step"))
        actions.append(("stop-task", "Stop task"))
    return actions


class _Painter:
    """Draws one frame: the pinned top, what matters or the open page, the bottom."""

    def __init__(self, activity, width: int, now_ms: int, view: View):
        self.a, self.now, self.view = activity, now_ms, view
        graph_page = view.page in TIMELINES_PAGES
        self.overview = view.page is None and not view.chooser
        self.width = width
        self.margin = min(MARGIN, max(0, (width - 1) // 2)) if graph_page else MARGIN
        self.inner = max(1, width - 2 * self.margin)
        self.detail_indent = "  " if self.inner >= 12 else ""
        self.detail_gap = " " if self.inner >= 4 else ""
        self.detail_width = max(1, self.inner - len(self.detail_indent + self.detail_gap) - 1)
        self.m = marks()
        self.graph_encoding = None
        if graph_page:
            encoding = getattr(sys.stdout, "encoding", None) or "utf-8"
            try:
                _GRAPH_MARKS.encode(encoding)
            except LookupError:
                self.graph_encoding, self.m = "ascii", PLAIN
            except UnicodeEncodeError:
                self.graph_encoding, self.m = encoding, PLAIN
            else:
                if self.m is MARKS and any(get_cwidth(mark) != 1 for mark in _GRAPH_MARKS):
                    self.m = PLAIN
        self.plain = self.m is PLAIN
        self.choices: list[Choice] = []
        self.chosen: Choice | None = None
        self._keys: set[str] = set()
        self.listing = None
        self.timed_step = None
        self.events: tuple[tuple[int, Choice], ...] = ()
        self.details: dict[str, _Row] = {}
        self.archive = (
            activity.earlier[view.past]
            if view.page == "track"
            and view.past is not None
            and 0 <= view.past < len(activity.earlier)
            else None
        )
        self.stamp_width = len(
            clock(self.archive.duration_ms if self.archive else activity.elapsed_ms)
        )

    # ------------------------------------------------------------ rows

    def say(self, text, *, preserve=False) -> str:
        """A snapshot's words, cleaned, in this terminal's marks."""
        text = _clean(text, preserve=preserve)
        if self.plain:
            text = text.translate(_PLAIN_WORDS)
        if self.graph_encoding:
            text = text.encode(self.graph_encoding, "replace").decode(self.graph_encoding)
        return text

    def words(self, text, style: str = "") -> list:
        """Words with ✗ in red and ✓ in green."""
        parts = []
        for piece in re.split("([✗✓])", _clean(text)):
            if piece:
                colour = {"✗": FAILED, "✓": PASSED}.get(piece, style)
                parts.append((colour, piece.translate(_PLAIN_WORDS) if self.plain else piece))
        return parts

    def choice(self, key: str, action: tuple, enter="open", kind="", step_ids=(), about=""):
        while key in self._keys:  # two lines can stand for the same step
            key += "+"
        self._keys.add(key)
        return Choice(key, action, enter, kind, tuple(step_ids), about)

    def row(
        self, left=(), right=(), choice=None, lead=False, words=(), gap=1, chevron=True
    ) -> _Row:
        """One row of text: ``left`` from the text's left edge, cut to fit, and
        ``right`` ending on its right edge. A row that can be chosen ends in ›; chosen
        (while the panel has the keyboard) it is in the accent, and a row listed under
        a heading (``lead``) shows › at its start."""
        m = self.m
        chosen = choice is not None and self.view.browsing and choice.key == self.view.chosen
        left = [part for part in left if part[1]]
        right = [part for part in right if part[1]]
        if lead:
            left = [(ACCENT, m["more"] + " ") if chosen else ("", "  "), *left]
        if choice is not None and chevron:
            right = [
                *right,
                *([("", " ")] if right else []),
                (ACCENT if chosen else DIM, m["more"]),
            ]
        if chosen:
            left = [(ACCENT if style == "" else style, text) for style, text in left]
        if _cells(right) > self.inner:
            right = _fit(right, self.inner)
        room = self.inner - _cells(right) - (gap if right and left else 0)
        left = _fit(left, max(0, room))
        pad = self.inner - _cells(left) - _cells(right)
        targets = [
            (start, min(end, self.inner), action, key)
            for start, end, action, key in words
            if 0 <= start < min(end, self.inner)
        ]
        return _Row([*left, ("", " " * pad), *right], choice, targets)

    def blank(self) -> _Row:
        return _Row([("", " " * self.inner)])

    def summary(self, label: str, text: str, choice: Choice, width: int) -> _Row:
        """A name, a short summary in dim and ›: the index rows and a page's summaries."""
        name = label.ljust(width) if len(label) < width else label + " "
        return self.row([("", name), (DIM, self.say(text))], choice=choice)

    def heading(self, name: str, right: str = "") -> _Row:
        return self.row([(ACCENT, name)], [(DIM, right)])

    def key_row(self, pairs) -> _Row:
        """Keys and their words; each pair with an action is a click target. What does
        not fit goes: ↑↓ first, then the last pairs."""

        def size(key, word):
            return get_cwidth(key) + (1 + get_cwidth(word) if word else 0)

        def width(items):
            return sum(size(key, word) for key, word, _ in items) + 3 * (len(items) - 1)

        updown = self.m["up"] + self.m["down"]
        items = list(pairs)
        # The letters after the first go first, then ↑↓, then whatever is last.
        enter = next((n for n, item in enumerate(items) if item[0] == "Enter"), None)
        least = enter + 2 if enter is not None and items[0][0] == "Esc" else 1
        while len(items) > least and width(items) > self.inner:
            items.pop()
        if width(items) > self.inner:
            items = [item for item in items if item[0] != updown]
        while len(items) > 1 and width(items) > self.inner:
            items.pop()
        parts, words, x = [], [], 0
        for index, (key, word, action) in enumerate(items):
            if index:
                parts.append((DIM, " · "))
                x += 3
            parts.append(("", key))
            if word:
                parts.append((DIM, " " + word))
            if action is not None:
                words.append((x, x + size(key, word), action, key))
            x += size(key, word)
        return self.row(parts, words=words)

    # ------------------------------------------------------------ the pinned top

    def header(self) -> _Row:
        a = self.a
        if self.archive is not None:
            total = len(a.earlier) + (a.task_started_ms is not None)
            title = f"Task {self.view.past + 1} of {total}"
            back = "All tasks" if self.inner >= 16 else "Tasks" if self.inner >= 5 else "<"
            right = [(DIM, clock(self.archive.duration_ms)), (RULE, " · "), (ACCENT, back)]
            if _cells(right) + len(title) + 1 > self.inner:
                right = [(ACCENT, back)]
            targets = (
                [(self.inner - len(back), self.inner, ("past", self.view.past), "Esc")]
                if self.inner >= len(back)
                else []
            )
            return self.row([(TITLE, title)], right, words=targets)
        if self.view.page == "plan":
            data = self.view.work.data
            count = "Reading…" if data.loading else ""
            if data.plan and not data.failed:
                done = sum(step["status"] == "done" for step in data.plan)
                count = f"{done} of {len(data.plan)} done"
                if self.inner < len(count) + 8:
                    count = f"{done}/{len(data.plan)}"
            return self.row(
                [(ACCENT, "Plan")],
                [(DIM, count), (ACCENT, " " + self.m["up"])],
                words=[(0, self.inner, ("page", "activity"), "Esc")],
            )
        if self.view.page == "jobs":
            title = "Background commands" if self.inner >= 32 else "Commands"
            return self.row(
                [(ACCENT, title)],
                [(DIM, "Reading…" if self.view.work.data.loading else "Activity " + self.m["up"])],
                words=[(0, self.inner, ("page", "activity"), "Esc")],
            )
        if self.view.page in WORK_PAGES:
            hint = "j/k files"
            if self.view.opened and self.inner >= 34:
                hint += " · n/p hunks"
            if self.view.work.data.loading:
                hint = "Reading…"
            if self.view.work.panel.columns() <= PANEL_COLUMNS + 1:
                return self.row([(TITLE, "Files")], [(DIM, hint)])
            wide = self.width > PANEL_COLUMNS
            key = self.width_shortcut()
            toggle = key + (" Narrow" if wide else " Widen")
            return self.row(
                [(ACCENT, toggle)],
                [(DIM, hint)],
                words=[(0, len(toggle), ("panel-width", not wide), key)],
            )
        facts = []
        if a.task_started_ms is not None:
            if not a.plan and a.step_count:
                facts.append(plural(a.step_count, "tool call"))
            elif a.plan and self.overview and not self.view.follow:
                # The checklist bar gives up its row while the reader reviews history.
                facts.append(f"{a.plan_done}/{len(a.plan)} done")
            if a.task_ended_ms is None or a.time_split is not None:
                elapsed = clock(a.elapsed_ms)
                if facts and len("Activity " + facts[0] + " · " + elapsed) > self.inner:
                    facts.clear()
                if len("Activity " + elapsed) <= self.inner:
                    facts.append(elapsed)
        if self.view.work and self.overview:
            label = {
                "done": "Finished",
                "held": "Paused",
                "keep_an_eye": "Keep an eye",
                "needs_you": "Needs you",
                "stopped": "Stopped",
                "idle": "Ready",
            }.get(a.now.level, "Working")
            if a.now.mark == "failed":
                label = "Last command failed"
            style = {
                "Last command failed": FAILED,
                "Finished": PASSED,
                "Paused": AMBER,
                "Keep an eye": AMBER,
                "Needs you": AMBER,
            }.get(label, ACCENT)
            mark = "▪ " if self.view.work.pixels else ""
            left = [(style, mark + label)]
            words = []
            info = " · ".join(facts)
            right = [(DIM, info)]
            room = self.inner - _cells(left) - len(info) - 3
            if self.view.pause_scope and room >= 5:
                start = self.inner - len(info) - 7
                right.insert(0, (ACCENT, "Pause  "))
                words.append((start, start + 5, ("pause-task", *self.view.pause_scope), "h"))
            elif self.view.browsing and room >= 8:
                left += [(DIM, "  ← → tabs")]
            return self.row(left, right, words=words)
        title = [(TITLE if self.overview else DIM, "Activity")]
        words = []
        if self.overview and self.view.graph_available:
            key = "g" if self.view.browsing else "F4"
            space = self.inner - 10 - (get_cwidth(" · ".join(facts)) + 1 if facts else 0)
            label = next(
                (s for s in (f"{key} Timelines", f"{key} Graph", key) if len(s) <= space), ""
            )
            if label:
                title += [("", "  "), (ACCENT, label)]
                words.append((10, 10 + len(label), ("page", "timelines"), key))
        return self.row(title, [(DIM, " · ".join(facts))], words=words)

    def progress(self) -> _Row:
        """Give each plan item a segment when the available cells can distinguish it."""
        total, done = len(self.a.plan), self.a.plan_done
        count = f"{done} of {total} done"
        label = "Plan"
        cells = self.inner - len(label) - 4 - len(f"{total} of {total} done")
        left = [(ACCENT, label)]
        pixels = self.view.work and self.view.work.pixels and not self.plain
        filled_mark = "▀" if pixels else self.m["heavy"]
        empty_mark = "▀" if pixels else self.m["thin"]
        active_mark = "▀" if pixels else self.m["active"]
        if cells >= 3 * total - 1 and cells >= 4:
            available = cells - total + 1
            # Equal-width segments with a centered remainder for pixel meters.
            width, extra = divmod(available, total)
            left.append(("", " " * (2 + extra // 2 if pixels else 2)))
            for index, item in enumerate(self.a.plan):
                if index:
                    left.append(("", " "))
                size = width + (not pixels and index < extra)
                if item.status == "done":
                    left.append((ACCENT, filled_mark * size))
                elif item.status == "in_progress":
                    left.extend([(ACCENT, active_mark), (RULE, empty_mark * (size - 1))])
                else:
                    left.append((RULE, empty_mark * size))
        elif cells >= 4:
            filled = max(int(done > 0), cells * done // total)
            left.extend(
                [
                    ("", "  "),
                    (ACCENT, filled_mark * filled),
                    (RULE, empty_mark * (cells - filled)),
                ]
            )
        elif self.inner < len(label) + 1 + len(count):
            count = f"{done}/{total}"
        action = ("page", "plan") if self.view.work else ("page", "track", "row:plan")
        plan = self.choice("overview:plan", action, "view plan", "summary")
        return self.row(left, [("", count)], choice=plan, chevron=False)

    def line(self) -> _Row:
        """The grouped event history, current position and forecast."""
        a, m = self.a, self.m
        label = "Timeline  "
        room = max(0, self.inner - len(label))
        if a.task_ended_ms is not None or a.head is None:
            cells = [cell for cell in a.tape if cell.kind != "none"]
            future, active = [], 0
        else:
            cells = list(a.tape[: a.head])
            future, active = list(a.line.future), 1
            while future and not future[-1]:
                future.pop()
        future = future[: max(0, room - active - 1)]
        parts = []
        for mark in _squeeze(cells, room - active - len(future)):
            parts.append(
                {
                    "failed": (FAILED, m["failed"]),
                    "passed": (PASSED, m["passed"]),
                    "you": ("", m["you"]),
                }.get(mark, (ACCENT, m["thin"]))
            )
        if active:
            parts.append((ACCENT, m["active"]))
        # Ahead, ? only in the cell where you are first needed (the model says which);
        # the likely end ◇.
        need = a.line.next_need
        for cell, kind in enumerate(future):
            glyph = m["you"] if cell == need else {"end": m["end"], "": " "}.get(kind, m["future"])
            parts.append((DIM, glyph))
        return self.row([(DIM, label), *_merge(parts)])

    def context_rows(self) -> list:
        """Timing, prior decisions and controls that complement the live conversation."""
        a = self.a
        level = a.now.level
        since = a.now.since_ms
        elapsed = took(self.now - since) if since is not None else ""
        if level == "needs_you":
            history = () if a.now.approval_subject_only else a.now.lines
            return [
                self.row([(STATE, "Approval wait")], [(DIM, elapsed)]),
                *(self.row(self.words(text)) for text in history),
            ]
        if level == "held":
            return [self.row([(STATE, "Time on hold")], [(DIM, elapsed)]), *self.held()]
        if level in ("done", "stopped"):
            return self.finished_timing()
        rows = []
        usual = a.usual
        if usual is not None and usual.high_ms and a.task_started_ms is not None:
            step = next((step for step in reversed(a.steps) if step.running), None)
            if step is not None:
                self.timed_step = step
                spent = self.now - a.task_started_ms - step.at_ms
                duration = f"{took(spent)} · usually {_span(usual.low_ms, usual.high_ms)}"
                rows.append(
                    self.row(
                        [(DIM, "Step time")], [(AMBER if spent > usual.high_ms else DIM, duration)]
                    )
                )
        if a.you.low_ms is not None and a.you.words:
            rows.append(self.row([(DIM, self.say(a.you.words))]))
        return rows

    def held(self) -> list:
        a, hold = self.a, self.a.hold
        rule = next((rule for rule in a.rules if hold and rule.id == hold.rule_id), None)
        rows = []
        if rule is not None and rule.words:
            rows.append(self.row([(DIM, "Rule   "), *self.words(rule.words)]))
        return [*rows, self.held_words()]

    def held_words(self) -> _Row:
        """go on · one step · note · back: each a click target with its letter."""
        items = (
            ("go on", ("resume",), "h"),
            ("one step", ("step",), "."),
            ("note", ("note",), "m"),
            ("back", ("back",), "b"),
        )
        parts, words, x = [], [], 0
        for index, (word, action, key) in enumerate(items):
            if index:
                parts.append((DIM, " · "))
                x += 3
            parts.append(("", word))
            words.append((x, x + len(word), action, key))
            x += len(word)
        return self.row(parts, words=words)

    def finished_timing(self) -> list:
        a = self.a
        split = a.time_split
        if split is not None:
            parts = split.parts()
            if self.view.work and self.view.work.pixels and a.elapsed_ms and self.inner >= 16:
                bar = []
                time = used = 0
                for ms, style in (
                    (split.model_ms, ACCENT),
                    (split.steps_ms, DIM),
                    (split.you_ms, AMBER),
                    (split.unassigned_ms, RULE),
                ):
                    time += ms
                    end = round(time * self.inner / a.elapsed_ms)
                    if end > used:
                        bar.append((style, "▄" * (min(self.inner, end) - used)))
                    used = end
                return [
                    self.row(bar),
                    *(
                        self.row([(DIM, text)])
                        for text in _wrap(" · ".join(parts), self.inner, len(parts))
                    ),
                ]
            return [
                self.row([(DIM, text)]) for text in _wrap(" · ".join(parts), self.inner, len(parts))
            ]
        if a.now.lines and a.now.lines[0].startswith("Time: "):
            words = a.now.lines[0][6:]
            return [
                self.row(
                    [(DIM, "Timing unavailable" if words == "unavailable" else self.say(words))]
                )
            ]
        return []

    # ------------------------------------------------------------ what matters

    def matters(self) -> list:
        """The calm view's rows that show only while they matter, each with how long
        it stays when the panel is short."""
        a = self.a
        started, blocks = a.task_started_ms, []
        if a.away is not None:
            since = a.away.since_ms
            if started is not None and since >= started:
                right = f"since {clock(since - started)}"
            else:
                right = f"{took(self.now - since)} ago"
            summary = _clean(a.away.summary)
            if a.task_ended_ms is not None and a.changes.files:
                # Summarize missed activity in one row after a completed edit.
                words = _wrap(summary, self.inner - 12, 1)[0]
                rows = [self.row([("", "While away  "), *self.words(words)])]
            else:
                rows = [self.row([("", "While you were away")], [(DIM, right)])]
                rows += [self.row(self.words(text)) for text in _wrap(summary, self.inner, 2)]
            blocks.append((rows, 4))
        if a.now.level == "keep_an_eye":
            sign, title, since = a.sign, "Keep an eye", ""
            if sign is not None and sign.kind:
                title += " · " + SIGNS.get(sign.kind, sign.kind)
            if sign is not None and sign.since_ms:
                since = clock(sign.since_ms)
            elif a.now.since_ms is not None and started is not None:
                since = clock(a.now.since_ms - started)
            if self.view.work:
                title = SIGNS.get(sign.kind, sign.kind).capitalize() if sign and sign.kind else ""
            rows = (
                [self.row([(AMBER, title)], [(DIM, f"since {since}")] if since else [])]
                if title
                else []
            )
            reasons = sign.lines if sign is not None and sign.lines else a.now.lines
            if reasons:
                rows.append(self.row(self.words(reasons[0])))
            blocks.append((rows, 7))
        if a.still_open and (a.now.level == "keep_an_eye" or a.task_ended_ms is not None):
            choice = self.choice("row:open", ("page", "track", "row:open"), kind="summary")
            blocks.append(([self.summary("Still open", self.open_words(), choice, 12)], 3))
        reach = a.reach
        if reach.past_fence or reach.cannot_undo:
            words = []
            if reach.past_fence:
                past = reach.past_fence
                words.append(
                    f"{past} past your fence" if reach.fence else f"{past} ran without your yes"
                )
            if reach.cannot_undo:
                words.append(f"{reach.cannot_undo} cannot be undone")
            choice = self.choice("row:reach", ("page", "rules", "row:fence"), kind="summary")
            blocks.append(([self.summary("Reach", " · ".join(words), choice, 12)], 4))
        if a.told:
            fired = [rule.fired_ms for rule in a.rules if rule.action == "tell" and rule.fired_ms]
            right = [(DIM, f"{took(self.now - max(fired))} ago")] if fired else []
            blocks.append(([self.row([("", "Watch".ljust(12)), *self.words(a.told)], right)], 5))
        return blocks

    def open_words(self) -> str:
        _mark, first = _unmark(self.a.still_open[0])
        return f"{len(self.a.still_open)} · {_clean(first)}"

    def page_links(self) -> _Row:
        """Keep the Activity destinations on one line, even in compact panels."""
        links = [
            (page, str(n), "Steps" if page == "activity" else page.title())
            for n, page in self.view.activity_pages
        ]
        width = sum(len(label) for _, _, label in links)
        gaps = len(links) - 1
        # Borrow one cell from each edge when the links almost fit with two spaces.
        margin = self.margin
        if self.view.work and self.inner < width + 2 * gaps <= self.inner + 2:
            margin = max(0, margin - 1)
        room = self.width - 2 * margin
        compact = room < width + gaps
        gap = "  " if room >= (len(links) if compact else width) + gaps * 2 else " "
        numbered = not self.view.work and room >= width + 2 * len(links) + gaps * len(gap)
        # Keep the first link aligned with the header, even when the last
        # link needs one more column on the right.
        spare = max(0, room - width - gaps * len(gap))
        x = spare // 2 if self.view.work else min(self.margin - margin, spare)
        parts, words = [("", " " * x)] if x else [], []
        active = self.view.width_tab
        for page, key, label in links:
            if words:
                parts.append(("", gap))
                x += len(gap)
            start = x
            if numbered:
                parts.append((DIM, key + " "))
                x += 2
            label = key if compact else label
            if x + len(label) > room:
                break
            style = (ACCENT + " bold" if page == active else DIM) if self.view.work else ""
            parts.append((style, label))
            x += len(label)
            words.append((start, x, ("press", f"index:{page}", ("page", page)), key))
        return _Row([*parts, ("", " " * (room - x))], words=words, margin=margin)

    def event_choice(self, event) -> Choice:
        key = f"event:{event.key}"
        return self.choice(
            key,
            ("open", key),
            "fold" if self.view.opened == key else "details",
            "step",
            event.step_ids,
            f"{clock(event.at_ms)}, {event.text}",
        )

    def event_row(self, event, choice: Choice, *, branch="") -> _Row:
        m = self.m
        if event.mark == "failed":
            mark = (FAILED, m["failed"])
        elif event.mark == "passed":
            mark = (PASSED, m["passed"])
        elif event.kind == "you" and event.running:
            mark = (AMBER, m["you"])
        elif event.kind == "you" and event.right == "outcome unknown":
            mark = (AMBER, "!")
        elif event.running:
            mark = (ACCENT, m["active"])
        else:
            mark = (DIM, "·")
        chosen = self.view.browsing and self.view.chosen == choice.key
        pointer = (ACCENT, m["more"] + " ") if chosen else ("", "  ")
        stamp = clock(event.at_ms).rjust(self.stamp_width)
        label = self.say(event.text)
        right = self.say(event.right)
        # The selection arrow lives in the gutter so timestamps and the
        # prompt tree keep their columns when focus moves.
        gutter = self.view.work and self.margin == 2
        left = [(DIM, stamp), ("", " "), mark, ("", " ")]
        if not gutter:
            left.insert(0, pointer)
        elif branch:
            left.insert(0, (DIM, branch + " "))
        if (
            event.mark == "failed"
            and right in _SHORT_FAILURES
            and event.kind in ("read", "edit")
            and event.operation
            and event.operation.subject
            and get_cwidth(label + " " + right) > self.inner - _cells(left)
        ):
            # Keep the specific file in view. Details retain the full rejection.
            label = self.say(event.operation.name.capitalize() + " " + event.operation.subject)
            right = _SHORT_FAILURES[right]
        # Keep the result beside an approval, failure or edit. Elapsed times
        # live in Details, leaving room for filenames and program names.
        show_result = (
            event.kind == "you"
            or event.mark in ("failed", "refused", "retry", "stopped")
            or right == "outcome unknown"
            or right.endswith(" done")
            or right.startswith(("+", "−", "-"))
        )
        result = (
            [(FAILED if event.mark == "failed" else DIM, right)] if show_result and right else []
        )
        gap = 2 if self.view.work and self.inner >= 30 else 1
        if self.view.work:
            if event.kind == "read" and not result and re.fullmatch(r"\d+s", right):
                if _cells(left) + get_cwidth(label + right) + gap <= self.inner:
                    result = [(DIM, right)]
            timed = self.timed_step and (
                set(event.step_ids).intersection(self.timed_step.step_ids)
                or not event.step_ids
                and event.at_ms == self.timed_step.at_ms
            )
            if (
                event.kind == "run"
                and event.running
                and not timed
                and not result
                and right == "running"
            ):
                elapsed = took(max(0, self.a.elapsed_ms - event.at_ms))
                if _cells(left) + get_cwidth(label + elapsed) + gap <= self.inner:
                    result = [(ACCENT, elapsed)]
            if event.kind == "edit" and result and re.fullmatch(r"\+\d+(?: [−-]\d+)?", right):
                add, _, removed = right.partition(" ")
                result = [(PASSED, add)]
                if removed:
                    result.append((FAILED, " " + removed))
        room = max(1, self.inner - _cells(left) - _cells(result) - (gap if result else 0))
        if get_cwidth(label) > room and event.kind == "you":
            # The question mark and outcome already identify an approval.
            label = label.removeprefix("Approval · ")
        if get_cwidth(label) > room and event.kind in ("read", "edit") and "/" in label:
            target = self.say(event.operation.subject) if event.operation else ""
            label = _path_caption(label, target, room)
        elif event.job_id and get_cwidth(label) > room and label.startswith("Background job · "):
            target = label.removeprefix("Background job · ")
            short = "Job · " + target
            label = short if get_cwidth(short) <= room else target
        elif get_cwidth(label) > room and event.parent_call_id:
            label = label.removeprefix("Subagent · ")
        elif get_cwidth(label) > room and label.startswith(("Command ", "Background launch")):
            # Its first word goes before any of the program's name does.
            label = label.partition(" ")[2]
            label = label[:1].upper() + label[1:]
        row = self.row(
            [*left, ("", _middle(label, room))], result, choice=choice, chevron=False, gap=gap
        )
        if gutter:
            row.parts = [pointer, *row.parts, ("", "  ")]
            row.margin = 0
        return row

    def event_details(self, event, parent: Choice, *, read_only=False, receipts=()) -> list[_Row]:
        """Wrapped lines can each take the cursor, including in a very short panel."""
        heading = self.event_row(event, parent).parts
        visible = "".join(text for _, text in heading)
        label, right = self.say(event.text), self.say(event.right)
        # Show a process's recorded identity before its stop control. Ordinary
        # live steps put their controls first, ahead of possibly long receipts.
        rows = [] if event.job_id or read_only else self.event_controls(event, parent)
        room = self.detail_width

        def detail_row(section, parts, *continuations):
            lines = wrap_fragments(parts, room, hang=0, min_width=1)
            for continuation in continuations:
                if continuation:
                    lines += wrap_fragments([("", continuation)], room, hang=0, min_width=1)
            for number, line in enumerate(lines):
                # A running step can gain earlier phases or a longer description while
                # the cursor is inside it. Keep each phase's keyboard target stable.
                choice = self.choice(
                    f"{parent.key}/{section}:{number}",
                    parent.action,
                    "fold",
                    "detail",
                    event.step_ids,
                    parent.about,
                )
                rail = (ACCENT if choice.key == self.view.chosen else RULE, self.m["rule"])
                rows.append(
                    self.row(
                        [("", self.detail_indent), rail, ("", self.detail_gap), *line],
                        choice=choice,
                        chevron=False,
                    )
                )

        target = self.say(event.operation.subject) if event.operation else ""
        if label and label not in visible:
            extra = label
            if event.job_id and label.removeprefix("Background job · ") in visible:
                extra = ""
            if target and label.endswith(target) and event.kind in ("read", "edit"):
                prefix = "Subagent · "
                action = label.removesuffix(target).rstrip(" ·").removeprefix(prefix)
                for _, caption in heading:
                    shown = caption.removeprefix(prefix)
                    if action and (shown == action or shown.startswith(action + " ")):
                        scope = (
                            "Subagent"
                            if event.parent_call_id and not caption.startswith(prefix)
                            else ""
                        )
                        path = target if not caption.endswith(" " + target) else ""
                        extra = " · ".join(part for part in (scope, path) if part)
                        break
            if extra:
                detail_row("label", [("", extra)])
        if target and target not in label and target not in visible:
            detail_row("target", [("", target)])
        # Only the display combines phases. Checkpoints still use the original event.
        phases = [(phase, phase.label, phase.label) for phase in event.phases]
        for receipt in receipts:
            for phase in receipt.phases:
                label = phase.label
                if ":hook:" in receipt.key or receipt.key.startswith("hook:"):
                    label = f"{receipt.text} · {label.lower()}"
                elif label == "Requested":
                    label = "Approval requested"
                phases.append((phase, receipt.key + "/" + phase.label, label))
        if receipts:
            phases.sort(key=lambda item: (item[0].at_ms, item[0].seq or 0))
        phases = [
            (key, f"{clock(phase.at_ms)}.{phase.at_ms % 1000:03d}", self.say(label))
            for phase, key, label in phases
        ]
        # Keep a single aligned label column. Reclaim one cell when that alone
        # fits a full label, as with "Preparing model request 1" at 42 columns.
        gap = (
            " "
            if any(len(stamp) + get_cwidth(text) + 1 == room for _, stamp, text in phases)
            else "  "
        )
        for key, stamp, text in phases:
            tail = ""
            indent = len(stamp) + len(gap)
            if indent + get_cwidth(text) > room:
                head, sep, receipt = text.partition(" · ")
                if sep:
                    text, tail = head, "· " + receipt
                else:
                    words = text.rsplit(" ", 2)
                    if len(words) == 3 and words[-1].isdecimal():
                        text, tail = words[0], " ".join(words[-2:])
                if tail and get_cwidth(text) <= room < indent + get_cwidth(text):
                    # In a split terminal give the complete subject its own row.
                    detail_row(f"phase:{key}", [(DIM, stamp)], text, tail)
                    continue
                if tail and indent + get_cwidth(tail) <= room:
                    tail = " " * indent + tail
            detail_row(f"phase:{key}", [(DIM, stamp), ("", gap + text)], tail)
        words = [self.say(item) for item in event.detail]
        if self.view.work and right and visible.rstrip().endswith(" " + right):
            words = [word for word in words if word != f"Took {right}"]
        for receipt in receipts:
            words.extend(
                self.say(line) + " for your answer"
                for line in receipt.detail
                if line.startswith("Waited ")
            )
        if event.mark == "failed" and right in _SHORT_FAILURES:
            # Find still indexes the recorded code. The inspector uses its readable form.
            words = [word for word in words if word != right.replace(" ", "_")]
        stated_phase = {"queued": "Queued", "running": "Started"}.get(right)
        if (
            right
            and right not in visible
            and not any(word.endswith(right) for word in words)
            and not any(p.label == stated_phase for p in event.phases)
        ):
            words.append(right)
        if not event.phases:
            words.append(f"At {clock(event.at_ms)}.{event.at_ms % 1000:03d}")
        for sentence in dict.fromkeys(filter(None, words)):
            detail_row(f"note:{sentence}", [("", sentence)])
        if (
            not read_only
            and event.mark == "failed"
            and event.result_seq
            and self.view.preview_seq == event.result_seq
            and self.view.preview
        ):
            excerpt, truncated = self.view.preview
            caption = "Output excerpt" + (" · truncated" if truncated else "")
            detail_row("excerpt", [(FAILED, caption)])
            for i, line in enumerate(excerpt.splitlines()):
                detail_row(f"excerpt-{i}", [("", self.say(line, preserve=True))])
        if read_only:
            return rows
        if (
            self.view.work
            and event.operation
            and event.operation.name in ("edit", "write")
            and event.result_seq
            and not event.running
            and event.mark in ("", "passed")
            and any(p.seq == event.result_seq and p.label == "Finished" for p in event.phases)
            and event.operation.subject
            and sum(f.path == event.operation.subject for f in self.a.changes.files) == 1
        ):
            choice = self.choice(
                f"{parent.key}/changes",
                ("step-change", event.operation.subject),
                "go",
                "detail",
            )
            rows.append(self.row([("", "    "), (ACCENT, "View in Changes")], choice=choice))
        if self.view.step_session:
            from .timeline_steps import step_range

            span = step_range(event)
            if span and not self.view.step_has_checkpoint:
                choice = self.choice(
                    f"{parent.key}/timelines", ("page", "timelines"), "open", "detail"
                )
                rows.insert(
                    0,
                    self.row(
                        [("", self.detail_indent), (ACCENT, "Open Timelines to start recording")],
                        choice=choice,
                    ),
                )
            elif span:
                actions = [("after", "View checkpoint after step")]
                if event.step_ids or event.mark == "failed":
                    actions.append(("before", "Create branch before this step"))
                links = []
                for direction, text in actions:
                    action = (
                        "step-checkpoint",
                        self.view.step_session,
                        parent.key,
                        *span,
                        direction,
                    )
                    choice = self.choice(
                        f"{parent.key}/checkpoint-{direction}", action, "go", "detail"
                    )
                    links.append(
                        self.row([("", self.detail_indent), (ACCENT, text)], choice=choice)
                    )
                rows[:0] = links
        if event.job_id:
            rows += self.event_controls(event, parent)
            if self.view.work and self.archive is None:
                link = self.choice(
                    parent.key + "/jobs", ("page", "jobs", "job:" + event.job_id), "open", "detail"
                )
                rows.append(self.row([("", "    "), (ACCENT, "Command output")], choice=link))
        result_seq = event.job_launch_seq if event.job_id else event.result_seq
        can_jump = event.job_id or event.mark != "failed" or self.view.preview_in_chat
        if (result_seq is not None and can_jump) or (
            event.running
            and not event.job_id
            and event.parent_call_id is None
            and event.kind in ("read", "edit", "run")
            and event.step_ids
        ):
            choice = self.choice(
                f"{parent.key}/chat",
                ("jump", event.step_ids, result_seq),
                "go",
                "detail",
                event.step_ids,
                parent.about,
            )
            caption = "Show launch in chat" if event.job_id else "Show in chat"
            rows.append(self.row([("", "    "), (ACCENT, caption)], choice=choice))
        return rows

    def event_controls(self, event, parent: Choice) -> list[_Row]:
        """Actions on the opened observation. A background process can outlive its task."""
        scope = self.view.control_scope
        if self.archive is not None or scope is None:
            return []
        actions = _step_actions(self.a, event, scope[0], self.view)
        rows = []
        for verb, label in actions:
            if verb is None:
                choice = self.choice(
                    f"{parent.key}/hold-requested",
                    parent.action,
                    "fold",
                    "detail",
                    event.step_ids,
                    parent.about,
                )
                rows.append(self.row([("", "    "), (DIM, label)], choice=choice, chevron=False))
                continue
            choices = [(verb, label)]
            if self.view.confirming == (parent.key, verb):
                what = "job" if verb == "stop-job" else "task"
                choices = [
                    ("keep", f"Keep {what} running"),
                    ("confirm-" + verb, f"Yes, stop this {what}"),
                ]
            for operation, caption in choices:
                action = ("step-control", operation, parent.key, *scope)
                if operation in ("step", "resume") and self.a.hold.seq is not None:
                    action += (self.a.hold.seq,)
                choice = self.choice(
                    f"{parent.key}/{operation}",
                    action,
                    _STEP_ENTER.get(operation, operation),
                    "detail",
                    event.step_ids,
                    parent.about,
                )
                rows.append(self.row([("", "  "), (ACCENT, caption)], choice=choice, lead=True))
        return rows

    def prepare_timeline(self, steps) -> None:
        """Reuse navigation for the whole task. Only paint the rows in the viewport."""
        listing = self.view.timeline_listing(steps)
        self.listing, self.events = listing, listing.entries
        index = listing.positions.get(self.view.opened)
        if index is not None:
            event = listing.steps[index]
            choice = self.event_choice(event)
            rows = self.event_details(event, choice, receipts=listing.receipts.get(event.key, ()))
            self.details = {row.choice.key: row for row in rows}
            opened = ((index, choice), *((index, row.choice) for row in rows))
            self.events = self.events[:index] + opened + self.events[index + 1 :]

    def search_row(self, *, checkpoints=False, files=False) -> _Row:
        v = self.view
        exact = v.exact_filter and not (checkpoints or files)
        label = "Filter  " if exact else "Find  "
        clear = (
            ("Close" if checkpoints or files else "Clear")
            if (checkpoints or files or v.search_query) and self.inner >= 19
            else ""
        )
        full = self.inner - (len(clear) + 1 if clear else 0)
        room = max(0, full - len(label))
        pos = v.search_cursor if v.search_editing else len(v.search_query)
        before = fit_text(v.search_query[:pos], max(0, room - 1), keep_end=True)
        after = fit_text(v.search_query[pos:], room - get_cwidth(before))
        if files:
            placeholder = "File path"
            action = ("search",) if v.page == "changes" else ("compare-find",)
        elif checkpoints:
            placeholder, action = "Label, branch or #number", ("graph-find",)
        elif exact:
            placeholder, action = "failed · tool NAME · target X", ("exact-filter",)
        else:
            placeholder, action = "File, action or outcome", ("search",)
        content = [("", before + after)] if v.search_query else [(DIM, placeholder)]
        targets = [(0, full, action, "?" if exact else "/")] if full > 0 else []
        if clear:
            targets.append(
                (
                    self.inner - len(clear),
                    self.inner,
                    ("escape" if files and v.page != "changes" else "search-clear",),
                    "Esc",
                )
            )
        row = self.row([(ACCENT, label), *content], [(DIM, clear)], words=targets)
        if v.search_editing:
            row.cursor = min(self.inner - 1, len(label) + get_cwidth(before))
        return row

    def timeline_heading(self, first: int, last: int, total: int) -> _Row:
        v = self.view
        name = "Timeline"
        filtering = bool(v.search_query)
        interval = str(first) if first == last else f"{first}–{last}"
        if filtering:
            where = _count(total, "match", "matches")
            if total and (first != 1 or last != total):
                where = f"{interval} of {where}"
        else:
            where = (
                f"{interval} of {total}"
                if total and (first != 1 or last != total)
                else plural(total, "step")
            )
        tail, unseen = "", 0
        jump = self.archive is None and not v.follow and v.prompt is None
        if jump:
            unseen = max(0, len(self.a.timeline) - v.review_at) if v.review_at is not None else 0
            tail = f"{unseen} new {self.m['down']}" if unseen else "End latest"
        elif self.archive is None and v.prompt is None and self.a.task_ended_ms is None:
            tail = "Live"

        def fits():
            right = " · ".join(part for part in (where, tail) if part)
            return get_cwidth(name) + (1 + get_cwidth(right) if right else 0) <= self.inner

        if not fits() and first != last:
            where = f"{interval}/{total}"
        if not fits() and tail:
            tail = (f"{self.m['down']}{unseen}" if unseen else "Latest") if jump else ""
        if not fits():
            name = "Steps"
        if not fits():
            where = "" if jump else str(total)
        if not fits() and jump:
            tail = self.m["down"]
        if v.work and not filtering and not v.search_editing:
            if where == plural(total, "step") and not v.everything:
                where = str(total)
            return self.steps_toolbar(where, tail, jump)
        left, targets = [(ACCENT, name)], []
        right = [(DIM, where)] if where else []
        if tail:
            if right:
                right.append((RULE, " · "))
            right.append((ACCENT if jump else DIM, tail))
            if jump:
                targets.append((self.inner - len(tail), self.inner, ("edge", "last"), "End"))
        if not (filtering or v.search_editing) and len(name) + 7 + _cells(right) + 1 <= self.inner:
            left += [("", "   "), (DIM, "Find")]
            targets.append((len(name) + 3, len(name) + 7, ("search",), "/"))
            if _cells(left) + 11 + _cells(right) <= self.inner:
                start = _cells(left) + 2
                left += [("", "  "), (DIM, "? Filter")]
                targets.append((start, start + 8, ("exact-filter",), "?"))
        return self.row(left, right, words=targets)

    def steps_toolbar(self, where="", tail="", jump=False):
        """Keep Find and the view menu reachable, including inside the watch picker."""
        mode = "Everything" if self.view.everything else "Summary"
        label = mode if self.archive else mode + " " + self.m["down"]
        menu = ("listing",) if self.archive else ("page", "step_menu")
        # Compact the range before dropping either control on a busy task.
        budget = self.inner - len("Find   ") - len(label) - 2

        def size():
            return get_cwidth(where) + get_cwidth(tail) + (3 if where and tail else 0)

        if size() > budget and tail == "End latest":
            tail = "Latest"
        if size() > budget:
            where = where.replace(" of ", "/")
        if size() > budget and tail:
            where = ""
        right = [(DIM, where)] if where else []
        targets = []
        if tail:
            if where:
                right.append((RULE, " · "))
            right.append((ACCENT if jump else DIM, tail))
            if jump:
                targets.append((self.inner - get_cwidth(tail), self.inner, ("edge", "last"), "End"))
        left = []
        for text, style, action, shortcut in (
            ("Find", DIM, ("search",), "/"),
            (label, ACCENT, menu, "e" if self.archive else ""),
        ):
            gap = "   " if left else ""
            start = _cells(left) + len(gap)
            if start + len(text) + 2 + _cells(right) <= self.inner:
                left.extend([("", gap), (style, text)])
                targets.append((start, start + len(text), action, shortcut))
        return self.row(left, right, words=targets)

    def timeline_window(self, room: int, *, prompts=()) -> tuple[list, int]:
        """Put the toolbar above all prompts and keep the steps under the open one."""
        room -= len(prompts)
        if room <= 0:
            return [], 0
        if room == 1 and self.view.search_editing:
            return [self.search_row()], self.view.top
        searching = self.view.search_editing or bool(self.view.search_query)
        if not self.events:
            rows = [self.timeline_heading(0, 0, 0)]
            if searching:
                rows.append(self.search_row())
                empty = "No matching steps" if self.view.search_query else "No steps yet"
            else:
                empty = "No steps recorded"
            if prompts and len(rows) + 1 < room:
                rows.append(self.blank())
            rows.extend(prompts)
            rows.append(self.row([(DIM, empty)]))
            return rows[: room + len(prompts)], 0
        failure = self.listing.last_failure if room >= 6 and not self.view.search_editing else None
        headings = min(room - 1, 1 + int(searching) + int(failure is not None))
        height = room - headings
        end = max(0, len(self.events) - height)
        if self.view.follow and self.archive is None:
            top = end
        else:
            top = min(max(0, self.view.top), end)
            selected = self.listing.positions.get(self.view.chosen)
            opened = self.listing.positions.get(self.view.opened)
            if opened is not None and self.details:
                if self.view.chosen in self.details:
                    selected = opened + 1 + tuple(self.details).index(self.view.chosen)
                elif selected is not None and selected > opened:
                    selected += len(self.details)
            if selected is not None:
                last = selected
                if self.view.chosen == self.view.opened:
                    last += min(len(self.details), height - 1)
                elif self.view.confirming and self.view.chosen == self.view.confirming[0] + "/keep":
                    last += int(height > 1)  # Keep the affirmative row visible with the default.
                top = min(selected, max(top, last - height + 1))
        visible = self.events[top : top + height]
        first, last = visible[0][0] + 1, visible[-1][0] + 1
        rows = [self.timeline_heading(first, last, len(self.listing.steps))] if headings else []
        if searching and headings:
            if headings == 1:
                rows = [self.search_row()]
            else:
                rows.append(self.search_row())
        if failure is not None:
            label = "! Last failure" if self.inner >= 14 else "! Failure"
            action = ("last-failure", "event:" + failure.key)
            in_view = self.view.work and any(choice.key == action[1] for _, choice in visible)
            result = "" if in_view else self.say(failure.right)
            rows.append(
                self.row(
                    [(ACCENT, label), (DIM, "" if in_view else "  " + self.say(failure.text))],
                    [(DIM, result)] if get_cwidth(result) + len(label) + 8 <= self.inner else (),
                    words=[(0, self.inner, action, "!")],
                )
            )
        if self.view.work and rows and len(rows) + len(visible) < room:
            rows.append(self.blank())
        rows.extend(prompts)
        for index, choice in visible:
            branch = ""
            if prompts and not self.plain:
                branch = "└" if index == len(self.listing.steps) - 1 else "├"
            rows.append(
                self.details.get(choice.key)
                or self.event_row(self.listing.steps[index], choice, branch=branch)
            )
        return rows, top

    def index(self) -> list:
        """Describe the page destinations before the first timeline entry."""
        browsing = self.view.browsing
        label_width = 8 if browsing else 9
        descriptions = {
            "activity": "Task activity",
            "rules": "Stops and watches",
            "timelines": "Checkpoints and branches",
        }
        rows = []
        for number, page in self.view.activity_pages:
            label = "Steps" if page == "activity" else page.title()
            words = descriptions[page]
            choice = self.choice(f"index:{page}", ("page", page), kind="index")
            key = str(number)
            left = [(DIM, key + " ")] if browsing else []
            left += [("", label.ljust(max(label_width, len(label) + 1))), (DIM, self.say(words))]
            rows.append(self.row(left, choice=choice, lead=browsing))
        return rows

    # ------------------------------------------------------------ the pages

    def step_menu(self) -> list:
        rows = [self.heading("Show steps"), self.blank()]
        for everything, label in enumerate(("Summary", "Everything")):
            selected = self.view.everything == everything
            choice = self.choice("show:" + label, ("show-steps", bool(everything)), "show")
            right = [(ACCENT, self.m["passed"])] if selected else []
            rows.append(self.row([("", label)], right, choice=choice, lead=True, chevron=False))
        rows += [self.blank(), self.heading("Open"), self.blank()]
        for label, shortcut, target in (
            ("Chapters", "v", ("page", "track")),
            ("Background commands", "j", ("page", "jobs")),
        ):
            choice = self.choice("show:" + label, target)
            rows.append(self.row([("", label)], [(DIM, shortcut)], choice=choice, lead=True))
        return rows

    def track(self) -> list:
        a, v = self.a, self.view
        if v.opened == "history":
            return self.folded_tasks()
        right = plural(len(a.chapters), "chapter")
        if v.filter:
            right += " · " + FILTERS[v.filter]
        rows = [self.heading("Chapters", right)]
        if a.task_started_ms is not None:
            rows.append(self.line())
        rows.append(self.blank())
        if not a.chapters:
            rows.append(self.row([(DIM, "Nothing yet")]))
        longest = max((chapter.duration_ms for chapter in a.chapters), default=0)
        shown = None
        if not v.filter:
            if (v.opened or "").startswith("chapter:"):
                shown = v.opened
            else:
                open_ones = [n for n, chapter in enumerate(a.chapters) if chapter.open]
                shown = f"chapter:{open_ones[-1]}" if open_ones else None
                if shown == v.folded_chapter:
                    shown = None
        for number, chapter in enumerate(a.chapters):
            rows.append(self.chapter_row(number, chapter, longest))
            if f"chapter:{number}" == shown:
                steps = chapter.expanded_steps(a.timeline) if v.opened == shown else chapter.lines
                if steps:
                    rows += [self.step_row(step) for step in steps]
                elif v.opened == shown:
                    rows.append(self.row([(DIM, "    No recorded steps")]))
        if v.filter:
            keep = _KEEPS[FILTERS[v.filter]]
            steps = [self.step_row(step) for step in a.steps if keep(step)]
            rows += [self.blank(), *(steps or [self.row([(DIM, "None yet")])])]
        rest = []
        ahead = self.ahead()
        if ahead:
            rest.append(self.summary("Ahead", ahead, self.opens("row:ahead"), 12))
            if v.opened == "row:ahead":
                rest += self.ahead_rows()
        if a.still_open:
            rest.append(self.summary("Still open", self.open_words(), self.opens("row:open"), 12))
            if v.opened == "row:open":
                for item in a.still_open:
                    mark, words = _unmark(item)
                    lead = [(FAILED, self.m["failed"]), ("", " ")] if mark == "✗" else []
                    rest.append(self.row([("", "  "), *lead, *self.words(words)]))
        if a.plan and not v.work:
            count = f"{a.plan_done} of {len(a.plan)} done"
            rest.append(self.summary("Plan", count, self.opens("row:plan"), 12))
            if v.opened == "row:plan":
                rest.extend(self.plan_items())
        board = a.board
        shelves = [
            (name, names)
            for name, names in (
                ("looked", board.looked),
                ("changed", board.changed),
                ("checked", board.checked),
                ("settled", board.settled),
            )
            if names
        ]
        if shelves:
            words = " · ".join(f"{len(names)} {name}" for name, names in shelves)
            rest.append(self.summary("Files", words, self.opens("row:files"), 12))
            if v.opened == "row:files":
                for name, names in shelves:
                    words = " · ".join(
                        self.m["active"] + each[1:] if each.startswith("⚙ ") else each
                        for each in names
                    )
                    rest.append(self.row([("", "  " + name.ljust(9)), *self.words(words)]))
        if rest:
            rows += [self.blank(), *rest]
        return rows

    def opens(self, key: str) -> Choice:
        """A summary row that opens in place on Enter."""
        word = "close" if self.view.opened == key else "open"
        return self.choice(key, ("open", key), word, "summary")

    def chapter_row(self, number: int, chapter, longest: int) -> _Row:
        m = self.m
        glyph, style = {
            "✓": (m["passed"], PASSED),
            "✗": (m["failed"], FAILED),
            "⚙": (m["active"], ACCENT),
        }.get(chapter.mark, (self.say(chapter.mark) or "·", DIM))
        cells = 0
        if longest and chapter.duration_ms:
            cells = max(1, round(CHAPTER_CELLS * chapter.duration_ms / longest))
        title = _cut(self.say(chapter.title), CHAPTER_TITLE - 1)
        title += " " * (CHAPTER_TITLE - get_cwidth(title))
        key = f"chapter:{number}"
        verb = "close" if self.view.opened == key else "open"
        choice = self.choice(
            key, ("open", key), verb, "chapter", chapter.step_ids, self.say(chapter.title)
        )
        left = [(style, glyph), ("", " "), ("", title), (DIM, m["heavy"] * cells)]
        return self.row(left, [(DIM, took(chapter.duration_ms))], choice=choice, lead=True)

    def step_row(self, step) -> _Row:
        """A step: its time, its sentence and what it took; Enter goes to it."""
        ident = step.step_ids[0] if step.step_ids else str(step.at_ms)
        label = step.text
        if step.timeline_key and step.kind in ("read", "edit") and "/" in label:
            room = self.inner - 13 - get_cwidth(step.right)
            if get_cwidth(label) > room:
                label = _path_caption(label, "", room)
        text = self.words(label)
        if step.mark == "failed" and "✗" not in step.text:
            text.append((FAILED, " " + self.m["failed"]))
        about = f"{clock(step.at_ms)}, {_clean(step.text)}"
        at = step.at_ms if step.kind in ("read", "edit", "run") else None
        key = f"track-event:{step.timeline_key}" if step.timeline_key else f"step:{ident}"
        action = ("track-step", tuple(step.step_ids), at, self.a.task_started_ms)
        if step.timeline_key:
            action += (step.timeline_key,)
        choice = self.choice(
            key,
            action,
            "details" if step.timeline_key else "go to it",
            "step",
            step.step_ids,
            about,
        )
        left = [("", "  "), (DIM, clock(step.at_ms)), ("", " "), *text]
        return self.row(left, [(DIM, self.say(step.right))], choice=choice, lead=True)

    def doing(self, forecast) -> str:
        if forecast.kind == "end":
            return "done"
        verb = {
            "think": "thinks",
            "read": "reads",
            "edit": "edits",
            "run": "runs",
            "you": "asks you",
            "step": "a step",
        }.get(forecast.kind, forecast.kind)
        return " ".join(f"{verb} {_clean(forecast.subject)}".split())

    def plan_items(self) -> list[_Row]:
        rows = []
        for index, item in enumerate(self.a.plan, 1):
            style, mark, state = {
                "done": (PASSED, self.m["passed"], "done"),
                "in_progress": (ACCENT, self.m["active"], "in progress"),
            }.get(item.status, (DIM, self.m["watch"], "pending"))
            title = self.say(item.text) or f"Item {index}"
            status = state if self.inner >= 22 else ""
            room = max(1, self.detail_width - (len(status) + 1 if status else 0))
            for line, parts in enumerate(wrap_fragments([("", title)], room, hang=0, min_width=1)):
                key = f"row:plan/{index}:{line}"
                choice = self.choice(key, ("open", "row:plan"), "fold", "detail", about=title)
                marker = (style, mark) if line == 0 else (RULE, self.m["rule"])
                rows.append(
                    self.row(
                        [("", self.detail_indent), marker, ("", self.detail_gap), *parts],
                        [(DIM, status)] if line == 0 else (),
                        choice=choice,
                        chevron=False,
                    )
                )
        return rows

    def ahead(self) -> str:
        """The forecast in a few words: what comes next, and when."""
        a = self.a
        forecast = a.line.forecast
        if forecast:
            later = [each for each in forecast if each.start_ms > a.elapsed_ms]
            if later:
                return f"{self.doing(later[0])} in ~{took(later[0].start_ms - a.elapsed_ms)}"
            return f"{self.doing(forecast[0])} now"
        if a.line.if_yes:
            return "if yes: " + self.doing(a.line.if_yes[0])
        return ""

    def ahead_rows(self) -> list:
        a, rows = self.a, []
        for forecast in a.line.forecast:
            delay = forecast.start_ms - a.elapsed_ms
            when = f"~{took(delay)}" if delay > 0 else "now"
            left = [("", "  " + when.ljust(6)), *self.words(self.doing(forecast))]
            rows.append(self.row(left, [(DIM, forecast.sure)]))
        if not a.line.forecast:
            for forecast in a.line.if_yes:
                rows.append(self.row([("", "  then  "), *self.words(self.doing(forecast))]))
            if a.line.if_no:
                rows.append(self.row([("", "  if no "), *self.words(a.line.if_no)]))
        return rows

    def rule_builder(self, draft):
        v, spec = self.view, draft.spec
        rows = [self.heading("Create custom rule"), self.blank()]
        if draft.choosing:
            rows += [self.row([(DIM, "When")]), self.blank()]
            for item in custom_rules.CONDITIONS:
                choice = self.choice("type:" + item.key, ("builder", "choose", item.key), "choose")
                rows.append(self.row([("", item.label)], choice=choice, lead=True))
            return rows
        if draft.editing:
            label = spec.target if draft.editing == "target" else spec.unit
            rows.append(self.heading(label))
            if label in ("File", "Folder"):
                rows.append(self.row([(DIM, "Exact path from the workspace root")]))
            elif draft.editing == "amount":
                rows.append(self.row([(DIM, f"Whole number from 1 to {spec.maximum}")]))
            else:
                rows.append(self.row([(DIM, "Match the full text")]))
            room = max(1, self.inner - 2)
            before = fit_text(v.search_query[: v.search_cursor], room - 1, keep_end=True)
            after = fit_text(v.search_query[v.search_cursor :], room - get_cwidth(before))
            field = self.row([(ACCENT, "> "), ("", before + after)])
            field.cursor = min(self.inner - 1, 2 + get_cwidth(before))
            return [*rows, self.blank(), field]

        def entry(key, label, value, verb="edit"):
            choice = self.choice("build:" + key, ("builder", key), verb)
            rows.append(self.row([(DIM, label)]))
            lines = _wrap(self.say(value), max(1, self.inner - 4), 5)
            rows.append(self.row([("", lines[0])], choice=choice, lead=True))
            rows.extend(self.row([("", "  " + line)]) for line in lines[1:])
            rows.append(self.blank())

        entry("when", "When", spec.label, "choose")
        if spec.target:
            entry("target", spec.target, draft.target or "Enter " + spec.target.lower())
        if spec.unit:
            entry("amount", spec.unit, draft.amount or "Enter a number")
        action = "Pause the agent" if draft.effect == "hold" else "Notify me"
        if spec.pause and spec.notify:
            entry("effect", "Action", action, "switch")
        else:
            rows += [self.row([(DIM, "Action")]), self.row([("", "  " + action)]), self.blank()]
        if spec.hint:
            rows.extend(self.row([(DIM, text)]) for text in _wrap(spec.hint, self.inner, 3))
        if draft.effect == "tell" and spec.notify != "limit":
            rows.append(self.row([(DIM, "Watch lasts until the session closes.")]))
        if draft.error:
            rows.extend(self.row([(AMBER, part)]) for part in _wrap(draft.error, self.inner, 3))
        rows.append(
            self.row(
                [(ACCENT, "Save rule")],
                choice=self.choice("build:save", ("builder", "save"), "save"),
            )
        )
        rows.append(
            self.row([("", "Cancel")], choice=self.choice("build:cancel", ("escape",), "cancel"))
        )
        return rows

    def rules(self) -> list:
        a, v = self.a, self.view
        if v.rule_draft:
            return self.rule_builder(v.rule_draft)
        if (v.opened or "").startswith("remove:"):
            item = next((r for r in a.rules if "remove:" + r.id == v.opened), None)
            if item is not None:
                rows = [self.heading("Remove this rule?"), self.blank()]
                rows += [
                    self.row([("", line)]) for line in _wrap(self.say(item.display), self.inner, 6)
                ]
                if a.hold and a.hold.state == "held" and a.hold.rule_id == item.id:
                    rows.append(self.row([(DIM, "The task will stay paused.")]))
                keep = self.choice("keep-rule", ("escape",), "keep")
                remove = self.choice("remove-rule", ("remove-rule", item.id, item.kind), "remove")
                return [
                    *rows,
                    self.blank(),
                    self.row([("", "Keep")], choice=keep, lead=True),
                    self.row([("", "Remove")], choice=remove, lead=True),
                ]
        title = "Stops and watches" if v.work else "Rules"
        active = sum(rule.on for rule in a.rules)
        count = f"{active} on" if a.rules else "none set"
        if active < len(a.rules):
            count += f" · {len(a.rules) - active} off"
        rows = [self.heading(title, count), self.blank()]
        for name in ("Stop points", "Limits", "Watches", "Notes"):
            items = [r for r in a.rules if r.group == name]
            if items:
                label = {
                    "Stop points": "Stop points · pause the task",
                    "Watches": "Watches · notify only",
                }.get(name, name)
                rows.append(self.row([(DIM, label)]))
                for item in items:
                    rows.extend(self.rule_rows(item))
                rows.append(self.blank())
        rows.append(
            self.row([("", "Add a stop point")], choice=self.choice("add", ("add",), "add"))
        )
        if not a.rules:
            rows.append(self.row([(DIM, "  Pause on an action or set a fence.")]))
        rows.append(
            self.row(
                [("", "Create custom rule")],
                choice=self.choice("custom", ("builder", "new"), "create"),
            )
        )
        if a.reach.rungs:
            rows.append(self.row([("", "Actions by scope")], choice=self.opens("row:fence")))
            if v.opened == "row:fence":
                rows += self.ladder()
        return rows

    def rule_rows(self, rule) -> list:
        style = "" if rule.on else DIM
        watch = rule.kind == "watch"
        label = self.say(rule.display) or f"{rule.kind} {rule.subject}".strip()
        if watch:
            label = self.m["watch"] + " " + label
        usage = rule.usage(self.a.budgets)
        status = "On" if rule.on else "Off"
        action = "ask-remove" if watch else "rule"
        word = "remove" if watch else "turn off" if rule.on else "turn on"
        choice = self.choice(f"rule:{rule.id}", (action, rule.id), word, "rule")
        lines = _wrap(label, max(1, self.inner - len(status) - 5), 3)
        rows = [self.row([(style, lines[0])], [(DIM, status)], choice=choice, lead=True)]
        rows.extend(self.row([(style, "  " + line)]) for line in lines[1:])
        if usage:
            rows.append(self.row([(DIM, "  " + usage)]))
        hold = self.a.hold
        if hold and hold.state == "held" and hold.rule_id == rule.id:
            rows.append(self.row([(AMBER, "  Task paused here")]))
        return rows

    def ladder(self) -> list:
        """The fence's ladder, widest first: each reach class, its marks and steps."""
        reach, rows = self.a.reach, []
        rungs = {name: (count, found) for name, count, found in reach.rungs}
        for name in ("network", "outside", "protected", "project", "files", "look"):
            count, found = rungs.get(name, (0, ""))
            right = [(DIM, "your fence")] if name == reach.fence else []
            right += [(DIM, (" " if right else "") + str(count))] if count else []
            rows.append(self.row([("", "  " + name.ljust(11)), ("", self.say(found))], right))
        return rows

    @cached_property
    def prompts(self):
        tasks = (*self.a.earlier, self.a) if self.a.task_started_ms is not None else self.a.earlier
        return [
            (n, part) for n, task in enumerate(tasks) for part in range(len(task.followups) + 1)
        ]

    def task_heading(self, number, *, expanded=False, choosing=False):
        """A prompt is the parent of its steps. The ordinal distinguishes repeated prompts."""
        a = self.a
        n, part = self.prompts[number]
        latest = n == len(a.earlier)
        task = a if latest else a.earlier[n]
        title = self.say(task.followups[part - 1][1] if part else task.title) or "Untitled request"
        duration = a.elapsed_ms if latest else task.duration_ms
        live = latest and a.task_ended_ms is None
        if latest:
            outcome = "failed" if a.now.mark == "failed" else a.now.level
        else:
            outcome = task.outcome
        style, mark = {
            "done": (PASSED, self.m["passed"]),
            "failed": (FAILED, self.m["failed"]),
            "stopped": (AMBER, "Stopped"),
        }.get(outcome, (DIM, ""))
        if live:
            style, mark = ACCENT, "Live"
        right = (
            []
            if expanded and latest
            else [(style, mark + " " if mark else ""), (DIM, clock(duration))]
        )
        arrow = ("v" if expanded else ">") if self.plain else ("▾" if expanded else "▸")
        left = [
            (ACCENT if expanded else DIM, f"{arrow} {number + 1}  "),
            (TITLE if expanded else "", title),
        ]
        key = "session:current" if latest else f"past:{n}"
        action = ("current-timeline",) if latest else ("past", n)
        if task.followups:
            # Task-level duration and outcome don't describe an individual prompt.
            right = (
                [(ACCENT, "Live")] if live and not expanded and part == len(task.followups) else []
            )
            key = f"prompt:{n}:{part}"
            action = ("current-timeline", part) if latest else ("past", n, part)
        if choosing:
            choice = self.choice(key, action, "expand", "task")
            return self.row(left, right, choice=choice, lead=True, chevron=False)
        if expanded:
            action = ("history",)
        return self.row(left, right, words=[(0, self.inner, action, "T")])

    def prompt_reader(self):
        text = self.view.reader[2]
        rows = []
        for line in text.split("\n"):
            cleaned = self.say(line, preserve=True)
            for parts in wrap_fragments([("", cleaned)], self.inner, hang=0, min_width=1):
                choice = self.choice(f"prompt-line:{len(rows)}", ("escape",), "", "detail")
                rows.append(self.row(parts, choice=choice, chevron=False))
        return rows

    def folded_tasks(self):
        count = len(self.prompts)
        rows = [self.task_heading(n, choosing=True) for n in range(count)]
        if self.a.task_started_ms is not None:
            export = self.choice("export", ("export",), "export", "export")
            rows += [self.blank(), self.row([("", "Export latest task")], choice=export)]
        return rows

    def task_window(self, room):
        """Keep the expanded prompt visible, with its neighbours around its step list."""
        if not self.view.work or self.a.task_started_ms is None or room < 4:
            return self.timeline_window(room)
        latest = len(self.prompts) - 1
        n = self.view.past if self.archive else len(self.a.earlier)
        active = self.prompts.index((n, self.view.prompt_number(self.archive or self.a)))
        # Bound the number of headings so a long session still leaves room to work.
        slots = min(6, max(1, room - 5))
        first = max(0, min(active - (slots - 1) // 2, latest + 1 - slots))
        last = min(latest + 1, first + slots)
        before = [self.task_heading(n, expanded=n == active) for n in range(first, active + 1)]
        after = [self.task_heading(n) for n in range(active + 1, last)]
        if first or last <= latest:
            label = f"All {latest + 1} prompts"
            before.insert(
                0, self.row([(ACCENT, label)], words=[(0, self.inner, ("history",), "T")])
            )
        steps, top = self.timeline_window(room - len(after), prompts=before)
        if after and len(steps) + len(after) < room:
            steps.append(self.blank())
        return [*steps, *after], top

    def chooser(self) -> list:
        v = self.view
        rows, previous = [], ""
        for number, (words, kind, _subject, _value) in enumerate(v.chooser):
            group = option_heading(kind)
            if group != previous:
                if rows:
                    rows.append(self.blank())
                rows += [self.row([(DIM, group)]), self.blank()]
                previous = group
            choice = self.choice(f"pick:{number}", ("pick", number), "add", "pick")
            rows.append(self.row([("", self.say(words))], choice=choice, lead=True))
        return rows

    # ------------------------------------------------------------ the bottom

    def width_shortcut(self):
        v = self.view
        if v.field is not None or v.search_editing:
            return "Click"
        if v.browsing:
            return "w"
        # Focusing a tab that was wide restores its width by itself.
        return "F3" if v.width_tab in v.wide_tabs else "F3 then w"

    def width_hint(self):
        if not self.view.work or self.view.work.panel.columns() <= PANEL_COLUMNS + 1:
            return None
        wide = self.width > PANEL_COLUMNS
        label = "Narrow" if wide else "Widen"
        key = self.width_shortcut()
        start = self.inner - len(key) - 1 - len(label)
        if start < 0:
            return None
        words = [(start, self.inner, ("panel-width", not wide), key)]
        left = []
        if (
            self.overview
            and self.view.browsing
            and not self.view.search_editing
            and self.view.field is None
            and not self.view.confirming
            and start >= len("t Watch") + 2
            and any(self.view.work.panel._call_of(self.chosen, watching=True)[1:])
        ):
            left = [(DIM, "t "), (ACCENT, "Watch")]
            words.append((0, len("t Watch"), ("watch",), "t"))
        if (
            (self.overview or self.archive)
            and self.a.task_started_ms is not None
            and not self.view.confirming
            and key != "Click"
        ):
            shortcut = "Shift+P " if self.view.browsing else ""
            gap = "   " if left else ""
            offset = _cells(left) + len(gap)
            # Keep the full prompt shortcut readable on the standard 42-column panel.
            if key == "w" and start - offset >= len("T Prompts   Shift+P Full prompt  "):
                left.extend([("", gap), (DIM, "T "), (ACCENT, "Prompts")])
                words.append((offset, offset + len("T Prompts"), ("history",), "T"))
                gap = "   "
                offset = _cells(left) + len(gap)
            available = start - offset - len(shortcut) - 2
            caption = "Full prompt" if available >= len("Full prompt") else "Full"
            if available >= len(caption):
                left.extend([("", gap), (DIM, shortcut), (ACCENT, caption)])
                words.append(
                    (offset, offset + len(shortcut + caption), ("full-prompt",), "Shift+P")
                )
        return self.row(left, right=[(DIM, key + " "), (ACCENT, label)], words=words)

    def keys(self) -> _Row:
        v, m = self.view, self.m
        updown = m["up"] + m["down"]
        if v.field is not None and not v.browsing:
            pairs = [("F3", "edit note", ("browse",))]
        elif v.note_pending is not None:
            pairs = [("Sending…", "", None), ("Esc", "close", ("escape",))]
        elif v.field is not None:
            pairs = [("Enter", "send", ("send",)), ("Esc", "drop", ("escape",))]
        elif v.confirming:
            pairs = [
                ("Esc", "keep", ("escape",)),
                (updown, "choose", None),
                ("Enter", self.chosen.enter if self.chosen else "select", ("activate",)),
            ]
        elif v.search_editing and (
            self.overview or self.archive is not None or v.page == "changes"
        ):
            pairs = [("Enter", "results", ("search-done",)), ("Esc", "clear", ("search-clear",))]
        elif not v.browsing:
            pairs = [
                ("Ctrl-G", "browse", ("browse",)),
                ("F2", "close" if v.overlay else "hide", ("toggle",)),
            ]
            if self.overview and self.a.timeline and self.inner >= 33:
                word = "steps" if self.inner >= 38 + v.overlay else ""
                pairs.insert(0, ("Scroll", word, None))
        elif v.chooser:
            pairs = [
                ("Esc", "back", ("escape",)),
                (updown, "", None),
                ("Enter", "add", ("activate",)),
            ]
        elif v.rule_draft:
            if v.rule_draft.editing:
                pairs = [("Enter", "apply", ("search-done",)), ("Esc", "cancel", ("escape",))]
            else:
                pairs = [
                    ("Esc", "back", ("escape",)),
                    (updown, "", None),
                    ("Enter", self.chosen.enter if self.chosen else "select", ("activate",)),
                ]
        elif v.page == "rules" and self.chosen and self.chosen.kind == "rule":
            pairs = [("Enter", self.chosen.enter, ("activate",))]
            if self.chosen.action[0] == "rule":
                pairs.append(("d", "remove", ("ask-remove", self.chosen.action[1])))
            pairs.append(("Esc", "back", ("escape",)))
        elif v.page in WORK_PAGES:
            pairs = [("Esc", "back", ("escape",)), (updown, "", None)]
            if self.chosen:
                pairs.append(("Enter", self.chosen.enter, ("activate",)))
            if v.page == "changes":
                pairs.append(("/", "find", ("search",)))
            if not self.chosen or self.chosen.key != "refresh":
                pairs.append(("r", "refresh", ("work", "read")))
        elif v.page is None and self.a.now.level == "held" and self.chosen is None:
            pairs = [
                ("h", "go on", ("resume",)),
                (".", "one step", ("step",)),
                ("m", "note", ("note",)),
                ("b", "back", ("back",)),
            ]
        else:
            chosen = self.chosen
            pairs = [("Esc", "back", ("escape",)), (updown, "", None)]
            if chosen is not None and chosen.enter:
                pairs.append(("Enter", chosen.enter, ("activate",)))
            if (self.overview and self.a.timeline) or self.archive is not None:
                pairs.append(
                    ("/", "edit" if v.search_query and not v.exact_filter else "find", ("search",))
                )
                pairs.append(("?", "filter", ("exact-filter",)))
            pairs += self.letters(chosen)
        return self.key_row(pairs)

    def letters(self, chosen) -> list:
        page, kind = self.view.page, chosen.kind if chosen is not None else ""
        if page is None:
            return [("h", "hold", ("hold",))]
        if self.archive is not None:
            return []
        if page == "track" and kind == "step":
            return [
                ("p", "stop", ("stop",)),
                ("m", "note", ("note",)),
                ("t", "watch", ("watch",)),
                ("b", "back", ("back",)),
            ]
        if page == "track" and kind == "chapter":
            return [("p", "stop", ("stop",)), ("m", "note", ("note",)), ("t", "watch", ("watch",))]
        if page == "track" and self.view.opened != "history":
            return [("v", "show", ("filter",))]
        if page == "rules" and not (self.view.opened or "").startswith("remove:"):
            return [("p", "stop", ("stop",))]
        return []

    def field_row(self) -> _Row:
        text = self.view.field or ""
        room = self.inner - 6 - 1
        shown = text if get_cwidth(text) <= room else fit_text(text, room, keep_end=True)
        row = self.row([(DIM, "Note  "), ("", shown)])
        row.cursor = 6 + get_cwidth(shown)
        return row

    # ------------------------------------------------------------ the frame

    def checkpoint_rows(self, caption, graph, point, *, wrap):
        seq = f"#{point.seq}"
        owner_room = max(5, (self.inner - len(caption) - len(seq) - 4) // 2)
        owner = fit_text(self.say(graph.name(point.session)), owner_room)
        label = self.say(point.label)
        heading = [(DIM, caption + " "), (TITLE, f"{owner} {seq}")]
        if wrap and get_cwidth(f"{caption} {owner} {seq} · {label}") > self.inner:
            return [self.row(heading), self.row([("", "  " + label)])]
        return [self.row([*heading, (DIM, " · "), ("", label)])]

    def graph_action_rows(self, selected, height):
        if height < 3:
            return []
        view = self.view
        saving = view.graph_save_task is not None and not view.graph_save_task.done()
        can_save = view.graph_available and not view.graph_scope_blocked
        compact = height < 8 or self.inner < 27
        save = (
            ("Saving…" if compact else "Saving checkpoint…", "", None)
            if saving
            else ("c", "Save" if compact else "Save checkpoint", ("graph-save",))
        )
        if selected is None:
            return [self.key_row([save])] if can_save else []

        start = (
            "t",
            "Start agent" if compact else "Start agent here",
            ("graph-start", selected.id),
        )
        more = ("m", "Less" if view.graph_more else "More", ("graph-more",))
        activity = ("v", "Checkpoint activity", ("graph-steps", selected.id))
        if compact:
            actions = [start, more] + ([save] if can_save else [])
            rows = [self.key_row(actions)]
        else:
            if self.inner < len("t Start agent here · v Checkpoint activity"):
                start = ("t", "Start agent", start[2])
            if self.inner >= len("t Start agent · v Checkpoint activity"):
                rows = [self.key_row([start, activity])]
            else:
                rows = [self.key_row([start]), self.key_row([activity])]
            rows.append(self.key_row(([save] if can_save else []) + [more]))
        if selected.parent in view.graph.nodes:
            label = "Changes since parent" if self.inner >= 22 else "Parent diff"
            if height < 10 and self.inner < len("d Changes since parent · p Parent"):
                label = "Diff"
            actions = [("d", label, ("graph-parent-changes", selected.parent, selected.id))]
            if height < 10:
                # The parent details above the graph need a taller panel.
                actions.append(("p", "Parent", ("graph-parent", selected.parent, selected.id)))
            rows.append(self.key_row(actions))
        if view.graph_more:
            short = self.inner < len("f Create branch · r Create & switch")
            extra = [
                (
                    "f",
                    "Create" if short else "Create branch",
                    ("graph-fork", selected.id, False),
                ),
                (
                    "r",
                    "New & switch" if short else "Create & switch",
                    ("graph-fork", selected.id, True),
                ),
            ]
            rows.append(self.key_row(extra))
            if compact:
                rows.append(self.key_row([activity]))
            if height >= 11:
                rows.append(self.row([(DIM, "Both keep your current branch.")]))
        return rows

    def branch_result_frame(self, height: int) -> Drawn:
        from .terminal_timeline_changes import _encoded, _visible

        head, _ = self.view.branch_result
        detail = _encoded(_visible(head.run_detail), self.graph_encoding)
        lines = wrap_fragments([("", detail)], self.inner, hang=0, min_width=1)
        self.choices = [Choice(f"result-line:{i}", ("result-line",), "") for i in range(len(lines))]
        index = next((i for i, c in enumerate(self.choices) if c.key == self.view.chosen), 0)
        top, bottom = [], []
        if height >= 2:
            back = "Esc Back" if self.inner >= len("Branch result Esc Back") else "Back"
            top.append(
                self.row(
                    [(TITLE, "Branch result")],
                    [(ACCENT, back)],
                    words=[(self.inner - len(back), self.inner, ("escape",), "Esc")],
                )
            )
        if height >= 4:
            top.append(self.row([(DIM, self.say(head.display_name))]))
        room = max(1, height - len(top))
        scroll_hint = height >= 4 and len(lines) > room
        room -= int(scroll_hint)
        start = max(0, min(self.view.top, index, len(lines) - room), index - room + 1)
        end = min(start + room, len(lines))
        if scroll_hint:
            bottom.append(
                self.row(
                    [(DIM, self.m["up"] + self.m["down"] + " scroll")],
                    [(DIM, f"{start + 1}-{end} of {len(lines)}")],
                )
            )
        body = [
            self.row(lines[i], choice=self.choices[i], chevron=False) for i in range(start, end)
        ]
        return self.render_graph(
            top + body + [self.blank() for _ in range(room - len(body))] + bottom, start, height
        )

    def graph_steps_frame(self, height: int) -> Drawn:
        view = self.view
        entries = []
        for i, step in enumerate(view.graph_steps):
            key = f"checkpoint-step:{i}"
            opened = view.opened == key
            choice = self.choice(key, ("checkpoint-step", key), "fold" if opened else "details")
            entries.append((step, choice, None))
            if opened:
                for detail in self.event_details(step, choice, read_only=True):
                    entries.append((step, detail.choice, detail))
        self.choices = [choice for _, choice, _ in entries]
        index = next((i for i, c in enumerate(self.choices) if c.key == view.chosen), 0)
        top, footer = [], []
        if height >= 2:
            back = "Esc Back" if self.inner >= len("Checkpoint activity Esc Back") else "Esc"
            top.append(
                self.row(
                    [(TITLE, "Checkpoint activity")],
                    [(ACCENT, back)],
                    words=[(self.inner - len(back), self.inner, ("escape",), "Esc")],
                )
            )
        if height >= 4 and view.graph is not None:
            node = view.graph.nodes.get((view.graph_anchor or "").removeprefix("checkpoint:"))
            if node is not None:
                top.append(self.row([(DIM, f"#{node.seq}  "), ("", self.say(node.label))]))
        if height >= 5 and entries:
            footer.append(self.key_row([("Enter", self.choices[index].enter, ("activate",))]))
        room = max(1, height - len(top) - len(footer))
        start = max(0, min(view.top, index, len(entries) - room), index - room + 1)
        rows = [
            row or self.event_row(step, choice)
            for step, choice, row in entries[start : start + room]
        ]
        if not rows:
            rows.append(self.row([(DIM, "No completed steps in this checkpoint")]))
        return self.render_graph(
            top + rows + [self.blank() for _ in range(room - len(rows))] + footer, start, height
        )

    def checkpoint_matches_row(self, matches, index: int) -> _Row:
        if not matches:
            return self.row([(DIM, "No matches")])
        rank = bisect_left(matches, index)
        if rank < len(matches) and matches[rank] == index:
            status = f"{rank + 1} of {len(matches)}"
        else:
            status = "1 match" if len(matches) == 1 else f"{len(matches)} matches"
        prev = self.m["up"] + (" Prev" if self.inner >= 22 else "")
        nxt = self.m["down"] + (" Next" if self.inner >= 22 else "")
        controls = prev + "  " + nxt
        start = self.inner - get_cwidth(controls)
        return self.row(
            [(DIM, status)],
            [(ACCENT, controls)],
            words=[
                (start, start + get_cwidth(prev), ("graph-match", -1), "Up"),
                (self.inner - get_cwidth(nxt), self.inner, ("graph-match", 1), "Down"),
            ],
        )

    def graph_frame(self, height: int) -> Drawn:
        v, graph = self.view, self.view.graph
        height = max(0, height)
        if not height:
            return self.render([], 0)
        picking = v.graph_heads is not None and graph is not None
        finding = v.search_editing and not picking
        selected = None
        heads = []
        if picking:
            heads, choices = graph.branch_list(v.graph_heads)
            index = next((i for i, c in enumerate(choices) if c.key == v.chosen), 0)
        else:
            choices = graph.choices if graph else []
            chosen = v.chosen or (graph.initial() if graph else None) or ""
            index = graph.positions.get(chosen.removeprefix("checkpoint:"), 0) if graph else 0
            selected = graph.order[index] if choices else None
        self.choices = choices
        top_rows, bottom = [], []

        if height >= (4 if finding else 2):
            active, other, key = (
                ("Branches", "Checkpoints", "F4") if picking else ("Checkpoints", "Branches", "l")
            )
            room = self.inner - len(active) - 1
            label = f"{key} {other}"
            if len(label) > room:
                label = other if len(other) <= room else key
            prefix = "Timelines  " if not v.work and len("Timelines  " + label) <= room else ""
            if picking:
                left = [(DIM, prefix), (ACCENT, label)]
                right = [(TITLE, fit_text(active, max(0, self.inner - len(label) - 1)))]
                targets = [(len(prefix), len(prefix + label), ("graph-show",), key)]
            else:
                left = [(DIM, prefix), (TITLE, active)]
                right = [(ACCENT, label)]
                targets = [(self.inner - len(label), self.inner, ("graph-heads", "*"), key)]
                if graph and graph.has_activity and not finding:
                    detail = "e Summary" if v.graph_all else "e All"
                    if len(active) + len(detail) + len(label) + 3 <= self.inner:
                        start = len(active) + 2
                        left = [(TITLE, active), (ACCENT, "  " + detail)]
                        targets.append((start, start + len(detail), ("graph-detail",), "e"))
            top_rows.append(self.row(left, right, words=targets))
        if finding:
            top_rows.append(self.search_row(checkpoints=True))
            if height >= 3 and v.search_query.strip():
                matches = graph.find(v.search_query) if graph else ()
                top_rows.append(self.checkpoint_matches_row(matches, index))
        elif height >= 5 and graph:
            name = self.say(graph.name(graph.current))
            if name:
                opener = "/ Find" if not picking and self.inner >= 19 else ""
                words = (
                    [(self.inner - len(opener), self.inner, ("graph-find",), "/")] if opener else []
                )
                top_rows.append(
                    self.row([(DIM, "Working on "), (TITLE, name)], [(ACCENT, opener)], words=words)
                )
        if v.graph_issue and choices and not picking and height >= 10:
            top_rows.extend(
                self.row([(AMBER, line)]) for line in _wrap(self.say(v.graph_issue), self.inner, 2)
            )
        if picking and height >= 6 and v.graph_heads != "*" and v.graph_heads in graph.nodes:
            n = graph.nodes[v.graph_heads]
            top_rows.append(self.row([(DIM, f"At #{n.seq}  "), ("", self.say(n.label))]))

        if selected is not None:
            if height >= 7:
                top_rows.extend(
                    self.checkpoint_rows(
                        "Selected", graph, selected, wrap=height >= 12 and not v.graph_issue
                    )
                )
            parent = graph.nodes.get(selected.parent)
            if parent and height >= 10 and not finding:
                label = self.say(
                    f"Parent #{parent.seq} · {graph.name(parent.session)} · {parent.label}"
                )
                top_rows.append(
                    self.key_row([("p", label, ("graph-parent", parent.id, selected.id))])
                )
            elif not parent and v.graph_more and height >= 12:
                detail = "Earlier checkpoint" if selected.parent else "Root checkpoint"
                bottom.append(self.row([(DIM, "Parent    "), ("", detail)]))
        confirming_stop = False
        if not picking and not finding:
            bottom.extend(self.graph_action_rows(selected, height))
        elif heads:
            focus_head = heads[index]
            confirming_stop = v.graph_stop is not None and any(
                a == v.graph_stop for _, _, a in focus_head.controls()
            )
            comparison = graph.comparison_points(focus_head)
            base = graph.nodes.get(focus_head.base)
            branch_links = []
            if not confirming_stop and height >= 3:
                if base:
                    short = height < 8 or self.inner < 22
                    label = "Try another" if short else "Try another approach"
                    branch_links.append(
                        ("b", label, ("graph-another", focus_head.session, base.id))
                    )
                elif start := graph.main_start(focus_head):
                    label = (
                        "Start agent here" if height >= 8 and self.inner >= 19 else "Start agent"
                    )
                    branch_links.append(
                        ("t", label, ("graph-head-start", focus_head.session, start))
                    )
                if comparison:
                    label = "Compare" if height < 8 or self.inner < 21 else "Compare changes"
                    branch_links.append(
                        ("d", label, ("graph-compare", focus_head.session, *comparison))
                    )
                if (
                    len(branch_links) == 2
                    and sum(len(label) + 2 for _, label, _ in branch_links) + 3 > self.inner
                ):
                    if height < 8:
                        first, second = branch_links
                        bottom.append(
                            self.key_row(
                                [
                                    (first[0], "Try" if base else "Start", first[2]),
                                    (second[0], "Diff", second[2]),
                                ]
                            )
                        )
                    else:
                        bottom.extend(self.key_row([link]) for link in branch_links)
                elif branch_links:
                    bottom.append(self.key_row(branch_links))
            if focus_head.run_detail and not confirming_stop and height >= 3:
                result_link = self.key_row(
                    [("o", "Read result", ("graph-result", focus_head.session))]
                )
                if height - len(top_rows) - len(bottom) >= 2:
                    bottom.append(result_link)
                else:
                    bottom.insert(0, result_link)
            reference = base or graph.nodes.get(graph.main_start(focus_head))
            if reference and height >= 6 and not confirming_stop:
                caption = (
                    "Starts at" if base else "Latest checkpoint" if self.inner >= 32 else "Latest"
                )
                bottom.extend(self.checkpoint_rows(caption, graph, reference, wrap=height >= 12))
            title = focus_head.title or focus_head.display_name
            same_task = focus_head.run_task == title or (
                title.endswith("…") and focus_head.run_task.startswith(title[:-1])
            )
            if focus_head.run_task and not same_task and height >= 10 and not confirming_stop:
                bottom.append(self.row([(DIM, "Task  "), (TITLE, self.say(focus_head.run_task))]))
            if confirming_stop and height >= 5:
                bottom.append(
                    self.row(
                        [
                            (AMBER, f"Stop task #{focus_head.task_seq}?  "),
                            ("", self.say(focus_head.display_name)),
                        ]
                    )
                )
            elif (
                focus_head.run_state in ("completed", "stopped", "failed")
                and focus_head.run_detail
                and height >= 6
            ):
                detail_room = max(0, height - len(top_rows) - len(bottom) - 4)
                for line in (
                    _wrap(self.say(focus_head.run_detail), self.inner, min(7, detail_room))
                    if detail_room
                    else ()
                ):
                    bottom.append(self.row([("", line)]))
            elif focus_head.state and height - len(top_rows) - len(bottom) >= 3:
                task = f"Task #{focus_head.task_seq}  " if focus_head.task_seq else ""
                status = (
                    "Approval requested"
                    if focus_head.can_review
                    else "Answer in its terminal"
                    if focus_head.state == "waiting"
                    else _HEAD_STATUS.get(focus_head.state, self.say(focus_head.status))
                )
                bottom.append(self.row([(DIM, task), ("", status)]))
            actions = list(focus_head.controls())
            if work := focus_head.work(graph.current):
                if work[2][2] != "assign" or not graph.main_start(focus_head):
                    actions.append(work)
            if confirming_stop:
                actions = [
                    ("y", "Stop task", ("graph-stop-confirm", *v.graph_stop[1:])),
                    ("Esc", "Cancel", ("graph-stop-cancel",)),
                ]
            if height >= 3 and actions:
                bottom.append(self.key_row(actions))
        if height >= 7 and not confirming_stop and not finding:
            enter = choices[index].enter if choices else ""
            pairs = [("Esc", "back", ("escape",))]
            if enter and (picking or v.graph_more):
                pairs.append(("Enter", enter, ("activate",)))
            if picking or v.graph_more:
                pairs.append(("g", "refresh", ("graph-refresh",)))
            bottom.append(self.key_row(pairs))
        if v.said and self.now < v.said_until and height >= 6:
            bottom.insert(0, self.row([(AMBER, self.say(v.said))]))

        if (
            selected
            and len(choices) == 1
            and not v.graph_more
            and not v.graph_issue
            and self.inner >= 16
        ):
            intro = _wrap(
                self.say("A checkpoint saves your files and conversation."), self.inner, 4
            )
            if len(top_rows) + len(bottom) + len(intro) + 1 <= height:
                top_rows.extend(self.row([(DIM, line)]) for line in intro)
        room = max(1, height - len(top_rows) - len(bottom))
        start = min(max(0, v.top), max(0, len(choices) - room))
        start = max(0, min(start, index), index - room + 1)
        rows = []
        if not choices:
            status = (
                "No timelines here"
                if picking
                else "Waiting for the next completed step"
                if graph is not None
                else "Loading timelines…"
                if v.graph_available
                else "Timelines unavailable"
            )
            message = (v.graph_issue or v.graph_pending or status) if not picking else status
            for line in _wrap(self.say(message), self.inner, max(1, room)):
                rows.append(self.row([(DIM, line)]))
        elif picking:
            for pos in range(start, min(len(choices), start + room)):
                head = heads[pos]
                marker = self.m["more"] if pos == index else " "
                right = "Current" if head.session == graph.current else self.say(head.status)
                if head.state in _HEAD_STATUS:
                    right = _HEAD_STATUS[head.state]
                    if head.session == graph.current and self.inner >= 26:
                        right = "Current · " + right
                if head.can_review or head.run_state == "approval":
                    right = "Needs input"
                elif head.run_state in _RUN_STATUS and (head.parked() or not head.state):
                    right = _RUN_STATUS[head.run_state]
                rows.append(
                    self.row(
                        [
                            (ACCENT, marker + " "),
                            (graph.colors[head.session], self.say(head.display_name)),
                        ],
                        [(DIM, right)],
                        choice=choices[pos],
                        chevron=False,
                    )
                )
        else:
            lane = graph.lanes[selected.session]
            count = min(graph.lane_count, max(1, min(8, self.inner // 6)))
            first = min(max(0, lane - count + 1), graph.lane_count - count)
            for pos in range(start, min(len(choices), start + room)):
                node = graph.order[pos]
                tips = graph.at_node.get(node.id)
                parts = [(ACCENT, self.m["more"] + " " if pos == index else "  ")]
                parts.extend(graph.gutter(pos, first, count, self.plain))
                parts.append(("", "  "))
                if tips and self.inner >= 19:
                    name = self.say(tips[0].display_name)
                    if len(tips) > 1:
                        name += f" +{len(tips) - 1}"
                    name = fit_text(name, max(4, self.inner // 3))
                    parts.append((graph.colors[tips[0].session], f"[{name}] "))
                if pos == index and height < 7:
                    parts.append((DIM, f"#{node.seq} "))
                parts.append((TITLE if pos == index else "", self.say(node.label)))
                rows.append(self.row(parts, choice=choices[pos], chevron=False))
        if choices:
            focus = rows[index - start]
            focus.parts = [
                ((style + " class:timeline-selected").strip(), text) for style, text in focus.parts
            ]
        out = top_rows + rows + [self.blank() for _ in range(room - len(rows))] + bottom
        return self.render_graph(out, start, height)

    def render_graph(self, rows, start, height):
        drawn = self.render(rows[: max(0, height)], start)
        if self.plain:
            translate = str.maketrans({"…": "~", "·": "."})
            drawn.rows = [[(s, t.translate(translate)) for s, t in row] for row in drawn.rows]
        if self.width <= 0:
            drawn.rows = [[] for _ in drawn.rows]
        return drawn

    def frame(self, height: int) -> Drawn:
        a, v = self.a, self.view
        if v.page == "timelines":
            return self.graph_frame(height)
        if v.page == "branch-result" and v.branch_result:
            return self.branch_result_frame(height)
        if v.page == "checkpoint-steps":
            return self.graph_steps_frame(height)
        if v.page == "timeline-changes" and v.comparison is not None:
            return v.comparison.frame(self, height)
        reviewing = self.overview and (not v.follow or v.search_editing or bool(v.search_query))
        header_keep = 0 if v.search_editing and height <= 2 else NEVER
        blocks = [_Block([self.header()], header_keep, gap=3 if v.work else 1)]
        if v.work and v.page in PAGES and not v.chooser:
            blocks = []
        if self.overview and a.task_started_ms is not None:
            if a.plan and not reviewing and not v.work:
                blocks.append(_Block([self.progress()], 6))
            if a.now.level in ("needs_you", "held"):
                context = self.context_rows()
                blocks.append(_Block(context[:1], 12, gap=2))
                if a.now.level == "held":
                    if not reviewing and len(context) > 2:
                        blocks.append(_Block(context[1:-1], 6))
                    blocks.append(_Block(context[-1:], 10))
                elif not reviewing and len(context) > 1:
                    blocks.append(_Block(context[1:], 5))
            elif not reviewing:
                context = self.context_rows()
                if context:
                    blocks.append(_Block(context, 5, gap=2))
            if v.work and a.plan and not reviewing:
                plan_rows = [self.progress()]
                current = next((step.text for step in a.plan if step.status == "in_progress"), "")
                if current:
                    plan_rows.append(self.row([(DIM, self.say(current))]))
                blocks.append(_Block(plan_rows, 6, gap=3))
        if v.chooser:
            if v.work and v.page is None:
                blocks.append(_Block([self.steps_toolbar()], 9, gap=2))
            blocks.append(_Block(self.chooser(), 3, gap=2, page=True))
        elif self.archive is not None:
            title = self.say(self.archive.title)
            if title and not v.work:
                blocks.append(_Block([self.row([(DIM, title)])], 6))
            self.prepare_timeline(v.prompt_steps(self.archive))
            blocks.append(_Block([], 1, gap=3, page=True, timeline=True))
        elif v.page in WORK_PAGES:
            if v.page == "changes" and (v.search_editing or v.search_query):
                blocks.append(_Block([self.search_row(files=True)], NEVER))
            blocks.append(_Block(work_rows(self), 3, gap=2, page=True))
        elif v.page in PAGES:
            if v.work and v.page == "track" and v.opened == "history":
                blocks.append(_Block([self.steps_toolbar()], 9, gap=2))
            if v.page == "prompt_reader":
                back = "Back"
                blocks.append(
                    _Block(
                        [
                            self.row(
                                [(TITLE, "Full prompt")],
                                [(ACCENT, back)],
                                words=[(self.inner - len(back), self.inner, ("escape",), "Esc")],
                            )
                        ],
                        6,
                        gap=2,
                    )
                )
            blocks.append(_Block(getattr(self, v.page)(), 3, gap=2, page=True))
        else:
            if not reviewing:
                blocks += [_Block(rows, keep, gap=2) for rows, keep in self.matters()]
            if a.timeline or v.search_editing or v.search_query:
                self.prepare_timeline(v.prompt_steps(a))
                blocks.append(_Block([], 1, gap=3, page=True, timeline=True))
                if not v.work:
                    blocks.append(_Block([self.page_links()], 8, gap=3, bottom=True))
            else:
                idle = self.row([(DIM, "No steps yet")])
                if v.work:
                    blocks.append(_Block([self.steps_toolbar()], 9, gap=2))
                blocks.append(_Block([idle], 3, gap=2))
                if not v.work:
                    blocks.append(_Block(self.index(), 5, gap=2, bottom=True))
        gap = 3 if v.work else 2
        if v.said and self.now < v.said_until:
            blocks.append(_Block([self.row([(DIM, self.say(v.said))])], 8, gap=2, bottom=True))
            gap = None
        if v.field is not None:
            if v.note_target:
                blocks.append(
                    _Block(
                        [self.row([(DIM, "About  "), ("", self.say(v.note_target))])],
                        4,
                        gap=gap,
                        bottom=True,
                    )
                )
                gap = None
            blocks.append(_Block([self.field_row()], NEVER, gap=gap, bottom=True))
            gap = None
        self.choices = self.block_choices(blocks)
        self.chosen = next((each for each in self.choices if each.key == v.chosen), None)
        if v.tab == "activity" and height >= 9 and (hint := self.width_hint()):
            blocks.append(_Block([hint], 8, gap=2, bottom=True))
        keys_keep = 0 if v.search_editing and height == 1 else NEVER
        blocks.append(_Block([self.keys()], keys_keep, gap=gap, bottom=True))
        blocks.append(_Block([self.blank()], 1, bottom=True))
        return self.layout(blocks, height)

    def block_choices(self, blocks: list) -> list[Choice]:
        choices = []
        for block in blocks:
            if block.timeline:
                choices.extend(choice for _, choice in self.events)
            else:
                choices.extend(row.choice for row in block.rows if row.choice)
        return choices

    def layout(self, blocks: list, height: int) -> Drawn:
        """Fit the blocks in ``height`` rows: empty rows go first, then the blocks that
        matter least; a page takes what is left and scrolls to its chosen row; the
        index rows and the key row stay at the bottom."""
        page = next((block for block in blocks if block.page), None)
        length = len(page.rows) if page else 0
        least = PAGE_LEAST
        if page and page.timeline:
            search = self.view.search_editing or bool(self.view.search_query)
            length = max(1, len(self.events)) + 1 + int(search)
            if self.view.work and self.a.task_started_ms is not None:
                length += min(7, len(self.prompts))
            if self.listing.last_failure is not None and not self.view.search_editing:
                length += 1
            least = max(5, min(20, (height * 3 + 4) // 5))
            if self.view.work and height >= 18:
                # Keep section gaps on shorter screens while leaving room for history.
                least = min(least, max(8, height // 2 - 2))
            if self.archive is not None or not self.view.follow or search:
                wait_rows = (
                    0 if self.archive else {"held": 2, "needs_you": 1}.get(self.a.now.level, 0)
                )
                least = max(4, height - 4 - wait_rows)

        def fixed():
            rows = sum(len(block.rows) for block in blocks if not block.page)
            return rows + sum(block.gap is not None for block in blocks)

        while fixed() + length > height:
            found = [(block.gap, 0, n) for n, block in enumerate(blocks) if block.gap is not None]
            found += [
                (block.keep, 1, n)
                for n, block in enumerate(blocks)
                if not block.page and block.keep < NEVER
            ]
            if page is not None:
                below = [each for each in found if each[0] < page.keep]
                if not below and height - fixed() >= min(length, least):
                    break
                found = below or found
            if not found:
                break
            _keep, kind, number = min(found, key=lambda each: (each[0], each[1], -each[2]))
            if kind == 0:
                blocks[number].gap = None
            else:
                del blocks[number]
        room, rows, under, top = height - fixed(), [], [], 0
        for block in blocks:
            place = under if block.bottom else rows
            if block.gap is not None:
                place.append(self.blank())
            if block.timeline:
                shown, top = self.task_window(room)
                place += shown
            elif block.page:
                shown, top = self.window(block.rows, room)
                place += shown
            else:
                place += block.rows
        under = under[-height:] if height > 0 else []
        rows = rows[: max(0, height - len(under))]
        rows += [self.blank() for _ in range(height - len(rows) - len(under))] + under
        self.choices = self.block_choices(blocks)
        return self.render(rows, top)

    def window(self, rows: list, room: int) -> tuple[list, int]:
        """A page's rows in ``room`` rows, its chosen row in view; "… N above" and
        "… N more" stand for what is scrolled away."""
        count = len(rows)
        if room <= 0:
            return [], 0
        if count <= room:
            # Space out complete entries only when the entire list still fits.
            if self.view.page in WORK_PAGES and count < room:
                starts = [
                    i
                    for i, row in enumerate(rows)
                    if i
                    and row.choice
                    and row.choice.key.startswith(("plan:", "job:", "file:"))
                    and row.choice.kind in {"row", "file"}
                ]
                if starts and count + len(starts) <= room:
                    rows = rows.copy()
                    for i in reversed(starts):
                        rows.insert(i, self.blank())
            return rows, 0
        top = max(0, min(self.view.top, count - room))
        chosen = next(
            (n for n, row in enumerate(rows) if row.choice and row.choice.key == self.view.chosen),
            None,
        )
        if chosen is not None and room >= 3:
            # Leave space for the first step when expanding a chapter near the bottom.
            if (
                room >= 4
                and self.view.opened == self.view.chosen
                and rows[chosen].choice.kind == "chapter"
            ):
                top = max(top, min(count - room, chosen - room + 3))
            for _ in range(2):
                first = top + (top > 0)
                last = top + room - 1 - (top + room < count)
                if chosen < first:
                    top = max(0, chosen - 1)
                elif chosen > last:
                    top = min(count - room, chosen - room + 2)
        shown = rows[top : top + room]
        if room >= 3:
            if top > 0:
                shown[0] = self.row([(DIM, f"… {top + 1} above")])
            if top + room < count:
                shown[-1] = self.row([(DIM, f"… {count - top - room + 1} more")])
        return shown, top

    def render(self, rows: list, top: int) -> Drawn:
        out, targets, cursor = [], [], None
        for y, row in enumerate(rows):
            inset = self.margin if row.margin is None else row.margin
            margin = ("", " " * inset)
            out.append([margin, *row.parts, margin])
            if row.choice is not None and self.width > inset * 2:
                action = ("press", row.choice.key, row.choice.action)
                targets.append(
                    Target(y, inset, self.width - inset, action, "Enter", row.choice.enter)
                )
            for start, end, action, key in row.words:
                if inset + start < self.width:
                    targets.append(Target(y, inset + start, inset + end, action, key))
            if row.cursor is not None:
                cursor = (inset + row.cursor, y)
        return Drawn(out, Targets(targets), self.choices, top, cursor)


def _squeeze(cells, room: int) -> list[str]:
    """The past's marks in at most ``room`` columns: failed, passed, or you (where a
    wait for you began); "" for the plain line. Squeezed, a column keeps its strongest."""
    found, before = [], None
    for cell in cells:
        if cell.mark in ("failed", "passed"):
            found.append(cell.mark)
        elif cell.kind == "you" and before != "you":
            found.append("you")
        else:
            found.append("")
        before = cell.kind
    if room <= 0:
        return []
    if len(found) <= room:
        return found
    count, squeezed = len(found), []
    for column in range(room):
        group = found[column * count // room : (column + 1) * count // room]
        squeezed.append(next((mark for mark in ("failed", "passed", "you") if mark in group), ""))
    return squeezed


def _merge(parts) -> list:
    merged = []
    for style, text in parts:
        if merged and merged[-1][0] == style:
            merged[-1] = (style, merged[-1][1] + text)
        else:
            merged.append((style, text))
    return merged


def draw(activity, width: int, height: int, now_ms: int, view: View | None = None) -> Drawn:
    """The panel's rows for ``width`` x ``height`` cells at ``now_ms``: exactly
    ``height`` rows, each ``width`` cells wide."""
    view = view or View()
    painter = _Painter(activity, width, now_ms, view)
    if view.work is None:
        return painter.frame(height)
    strip, ranges = tab_strip(width, height, view.tab, view.work.pixels and not painter.plain)
    offset = len(strip)
    if not offset:
        return painter.frame(height)
    targets = [
        Target(y, start, end, ("page", key), "← →", WORK_TABS[key])
        for y in range(offset)
        for start, end, key in ranges
    ]
    if view.tab == "activity" and height >= 12:
        # The second row belongs to Activity even while the graph is open.
        rows = [painter.page_links()]
        if height >= 21:
            rows.insert(0, painter.blank())
        nav = painter.render(rows, 0)
        targets.extend(replace(t, row=t.row + offset) for t in nav.targets)
        strip.extend(nav.rows)
        offset = len(strip)
    footer = []
    if view.page in TIMELINES_PAGES and height >= 12 and (row := painter.width_hint()):
        hint = painter.render([row], 0)
        footer = hint.rows
        targets.extend(replace(t, row=height - 1) for t in hint.targets)
    frame = painter.frame(height - offset - len(footer))
    targets.extend(replace(target, row=target.row + offset) for target in frame.targets)
    cursor = (frame.cursor[0], frame.cursor[1] + offset) if frame.cursor else None
    return Drawn(strip + frame.rows + footer, Targets(targets), frame.choices, frame.top, cursor)


# ---------------------------------------------------------------------- the window

# From this many columns the panel stands beside the conversation; below, F2 opens it
# over the conversation.
WIDE_COLUMNS = 120
# The panel is drawn again at most this often; the gear's tick is as frequent.
REDRAW_SECONDS = 0.25
# An Esc within this long after an Esc left the panel is dropped: a double Esc never
# stops the task.
ESC_DROP_SECONDS = 1.0
GRAPH_SECONDS = 2.5
# A call's words stay this long in the quiet row.
SAID_MS = 6_000
# The wheel moves the chosen row by this many rows on a page.
WHEEL_ROWS = 3
# Call ids and event numbers remembered for the chooser, notes and back.
KEPT_CALLS = 2_000


def _folded(text: str) -> str:
    return unicodedata.normalize("NFC", text).casefold()


def _search_text(step: TimelineStep) -> str:
    words = [step.text, step.kind, step.right, step.mark, *step.detail]
    if step.operation:
        words.extend(
            (step.operation.name, step.operation.subject, *tool_nouns(step.operation.name))
        )
    if step.mark == "failed":
        words.append("error failure")
    elif step.mark == "refused":
        words.append("denied declined rejected")
    elif step.mark == "stopped":
        words.append("cancelled stopped")
    elif step.mark == "passed" or (step.result_seq is not None and step.right != "outcome unknown"):
        words.append("success succeeded")
    words.extend(phase.label for phase in step.phases)
    if step.running:
        words.append("running")
    return _folded(" ".join(words))


def matched_steps(steps, query: str) -> tuple[TimelineStep, ...]:
    """Match every word against the step's public description, details and outcome."""
    terms = _folded(query).split()
    if not terms:
        return tuple(steps)
    return tuple(step for step in steps if _matches(_search_text(step), terms))


def _matches_field(step: TimelineStep, field: str, value: str) -> bool:
    if field == "failed" and not value:
        return step.mark == "failed"
    if not value or step.operation is None:
        return False
    if field == "tool":
        return step.operation.name == value
    return field == "target" and step.operation.subject == value


def _matches(text, terms) -> bool:
    if len(terms) == 1:
        return terms[0] in text
    return all(term in text for term in terms)


@dataclass
class _TimelineListing:
    steps: tuple[TimelineStep, ...]
    entries: tuple[tuple[int, Choice], ...]
    positions: dict[str, int]
    receipts: dict[str, list[TimelineStep]] = field(default_factory=dict)

    @cached_property
    def condensed(self):
        selected, receipts = grouped_steps(self.steps)
        entries = tuple(
            (i, self.entries[self.positions["event:" + row.key]][1])
            for i, row in enumerate(selected)
        )
        return _TimelineListing(
            selected, entries, {choice.key: n for n, choice in entries}, receipts
        )

    def with_step(self, key: str):
        """Include the event selected in Chapters without changing the Steps filter."""
        summary = self.condensed
        if key not in self.positions or key in summary.positions:
            return summary
        position = self.positions[key]
        index = next(
            (n for n, choice in summary.entries if self.positions[choice.key] > position),
            len(summary.steps),
        )
        steps = (*summary.steps[:index], self.steps[position], *summary.steps[index:])
        choices = [choice for _, choice in summary.entries]
        choices.insert(index, self.entries[position][1])
        entries = tuple(enumerate(choices))
        return _TimelineListing(
            steps, entries, {choice.key: n for n, choice in entries}, summary.receipts
        )

    @cached_property
    def last_failure(self) -> TimelineStep | None:
        # Two commands may finish in the opposite order from their timeline rows.
        return max(
            (step for step in reversed(self.steps) if step.mark == "failed"),
            key=lambda step: (
                step.phases[-1].at_ms if step.phases else step.at_ms,
                step.result_seq or step.seq or 0,
            ),
            default=None,
        )


class _TimelineListings:
    """Keep stable keyboard rows and search text for this view's immutable snapshot."""

    def __init__(self):
        self.full = _TimelineListing((), (), {})
        self.texts: tuple[str, ...] | None = None
        self.terms = ()
        self.exact = False
        self.filtered = self.full

    def _replace(self, steps) -> int:
        old, texts = self.full, self.texts
        # Streaming normally appends a step or updates its outcome in place.
        # The unchanged prefix keeps its Choices, search text and coordinates.
        start = min(len(steps), len(old.steps))
        for index, (before, after) in enumerate(zip(old.steps, steps)):
            if before is not after:
                start = index
                break
        entries = list(old.entries[:start])
        positions = old.positions.copy() if start else {}
        if start:
            for _, choice in old.entries[start:]:
                del positions[choice.key]
        updated_texts = list(texts[:start]) if texts is not None else []
        for index in range(start, len(steps)):
            step = steps[index]
            key = f"event:{step.key}"
            before = old.positions.get(key)
            previous = old.steps[before] if before is not None else None
            if previous is not None and (
                previous is step
                or previous.at_ms == step.at_ms
                and previous.text == step.text
                and previous.step_ids == step.step_ids
            ):
                choice = old.entries[before][1]
            else:
                choice = Choice(
                    key,
                    ("open", key),
                    "details",
                    "step",
                    step.step_ids,
                    f"{clock(step.at_ms)}, {step.text}",
                )
            entries.append((index, choice))
            positions[key] = index
            if texts is not None:
                updated_texts.append(texts[before] if previous is step else _search_text(step))
        self.full = _TimelineListing(steps, tuple(entries), positions)
        self.texts = tuple(updated_texts) if texts is not None else None
        return start

    def _filter(self, terms, indices, keep=0, *, exact=False) -> _TimelineListing:
        if exact:
            field, value = terms
            matches = [n for n in indices if _matches_field(self.full.steps[n], field, value)]
        else:
            matches = [n for n in indices if _matches(self.texts[n], terms)]
        previous = self.filtered
        if keep == len(previous.steps) and not matches:
            return previous
        selected, entries = list(previous.steps[:keep]), list(previous.entries[:keep])
        positions = {choice.key: n for n, choice in entries}
        for index in matches:
            position = len(selected)
            choice = self.full.entries[index][1]
            selected.append(self.full.steps[index])
            entries.append((position, choice))
            positions[choice.key] = position
        return _TimelineListing(tuple(selected), tuple(entries), positions)

    def get(self, steps, query, *, exact=False) -> _TimelineListing:
        if exact and query.strip():
            field, _, value = query.lstrip().partition(" ")
            terms = (field.casefold(), value)
        else:
            terms = tuple(_folded(query).split())
        if steps is not self.full.steps:
            old = self.full
            start = self._replace(steps)
            if terms and terms == self.terms and exact == self.exact:
                # A prefix of filtered results still describes the identical steps.
                keep = bisect_left(
                    self.filtered.entries, start, key=lambda row: old.positions[row[1].key]
                )
                self.filtered = self._filter(terms, range(start, len(steps)), keep, exact=exact)
            else:
                self.terms, self.filtered = (), self.full
        if not terms:
            return self.full
        if terms != self.terms or exact != self.exact:
            if not exact and self.texts is None:
                self.texts = tuple(_search_text(step) for step in steps)
            narrowing = (
                not exact
                and not self.exact
                and self.terms
                and all(any(old in term for term in terms) for old in self.terms)
            )
            indices = (
                (self.full.positions[choice.key] for _, choice in self.filtered.entries)
                if narrowing
                else range(len(steps))
            )
            self.filtered = self._filter(terms, indices, exact=exact)
            self.terms, self.exact = terms, exact
        return self.filtered


class PanelControl(UIControl):
    """The panel's rendered rows, selectable through the screen's mouse handler."""

    def __init__(self, panel):
        self.panel = panel
        self.pressed = None
        self._press_cell = None
        self._capture = None
        self._capture_scope = None
        self.selected = self._selection_frame = None

    def create_content(self, width, height):
        drawn = self.panel.drawn(width, height)
        if self._capture is not None and self._scope() != self._capture_scope:
            self.clear_selection()
            self.end_selection()
        rows = drawn.rows
        if self.selected is not None:
            (first, _), (last, _) = self.selected
            if self._capture is not None:
                # The elapsed time and incoming events may change while the mouse
                # is held. Keep the rows the person actually started selecting.
                rows = self._capture.rows
            elif self._selection_frame is not drawn and (
                last >= len(rows)
                or any(
                    self._text(self._selection_frame.rows[i]) != self._text(rows[i])
                    for i in range(first, last + 1)
                )
            ):
                self.selected = self._selection_frame = None
            if self.selected is not None:
                rows = list(rows)
                for i in range(first, last + 1):
                    _, low, high = self._selected_range(i)
                    rows[i] = highlight(rows[i], low, high)
        cursor = Point(*drawn.cursor) if drawn.cursor is not None else None
        return UIContent(
            get_line=lambda index: rows[index],
            line_count=len(rows),
            cursor_position=cursor,
            show_cursor=cursor is not None,
        )

    def is_focusable(self):
        # Only while it has the keyboard: the message box keeps the keys otherwise.
        return self.panel.view.browsing

    def get_key_bindings(self):
        return self.panel.keys

    def _scope(self):
        view = self.panel.view
        return (
            self.panel.session_id,
            id(view),
            view.page,
            view.past,
            view.prompt,
            view.opened,
            view.graph_heads,
            view.comparison,
            self.panel._size,
        )

    def click_context(self, x, y):
        target = self.panel.last.targets.at(x, y) if self.panel.last else None
        return self._scope(), target.action if target else None

    @staticmethod
    def _text(row):
        return "".join(part[1] for part in row)

    def begin_selection(self, x, y):
        self._capture = self.panel.last
        self._capture_scope = self._scope()
        self.pressed = self._capture.targets.at(x, y)

    def end_selection(self):
        self._capture = self._capture_scope = self.pressed = self._press_cell = None
        if self.selected is not None:
            self.panel.app.invalidate()

    def position(self, x, y):
        frame = self._capture or self.panel.last
        if frame is None or not frame.rows:
            return None
        if y < 0:
            return 0, 0
        if y >= len(frame.rows):
            return len(frame.rows) - 1, len(self._text(frame.rows[-1]))
        return y, cell_index(frame.rows[y], max(0, x))

    def unit_at(self, position, unit):
        y, offset = position
        frame = self._capture or self.panel.last
        text = self._text(frame.rows[y])
        if unit == "line":
            return (y, 0), (y, len(text))
        if unit == "word":
            low, high = word_span(text, offset)
            return (y, low), (y, high)
        return position, (y, min(len(text), offset + 1))

    def select(self, start, end):
        if self._capture is not None and self.selected != (start, end):
            self.selected, self._selection_frame = (start, end), self._capture
            self.panel.app.invalidate()

    def clear_selection(self):
        if self.selected is not None:
            self.selected = self._selection_frame = None
            self.panel.app.invalidate()

    def _selected_range(self, y):
        (first, start), (last, end) = self.selected
        row = self._selection_frame.rows[y]
        text = self._text(row)
        # The first fragment is the outer margin. Internal spacing and graph
        # lines are content, while the padding to the right is only layout.
        low = max(len(row[0][1]) if row else 0, start if y == first else 0)
        high = min(len(text.rstrip()), end if y == last else len(text))
        return text, low, high

    def selected_text(self):
        if self.selected is None:
            return ""
        chunks = []
        for y in range(self.selected[0][0], self.selected[1][0] + 1):
            text, low, high = self._selected_range(y)
            chunks.append(text[low:high])
        return "\n".join(chunks).strip("\n")

    def clicked(self, x, y):
        if self._capture is not None and self._scope() != self._capture_scope:
            return
        target = self.panel.last.targets.at(x, y) if self.panel.last else None
        if self.pressed != target:
            return
        if target is not None:
            self.panel.click(target.action)
        elif not self.panel.owns_keyboard():
            # The empty Steps view has few targets. A plain click anywhere inside
            # the panel should give it the keys without activating a row.
            self.panel.enter()

    def mouse_handler(self, event):
        panel, kind = self.panel, event.event_type
        if kind in (MouseEventType.SCROLL_UP, MouseEventType.SCROLL_DOWN):
            self.clear_selection()
            self.end_selection()
            panel.wheel(-1 if kind == MouseEventType.SCROLL_UP else 1)
            return None
        if event.button != MouseButton.LEFT:
            return NotImplemented
        drawn = panel.last
        target = drawn.targets.at(event.position.x, event.position.y) if drawn else None
        if kind == MouseEventType.MOUSE_DOWN:
            self.pressed, self._press_cell = target, event.position
            return None if target is not None else NotImplemented
        if kind == MouseEventType.MOUSE_MOVE and event.position != self._press_cell:
            self.pressed = None
        if kind == MouseEventType.MOUSE_UP:
            if event.position == self._press_cell:
                self.clicked(event.position.x, event.position.y)
            self.pressed = self._press_cell = None
            if target is None:
                return NotImplemented
            return None
        return NotImplemented


class ActivityPanel:
    """The Activity panel of one full-screen session: its model, what the person did
    with it (``View``), and its window beside the conversation, or over it on a
    narrow terminal.

    ``model`` is an ``activity.ActivityModel``; ``conversation`` the screen's
    Conversation, which Enter scrolls to a step; ``composer`` gives the message box's
    window and buffer, where the keys go back. ``controls`` (panel_controls) is the
    way to the runtime; ``may_browse`` says whether the panel may take the keyboard
    (never while a question waits).
    """

    def __init__(
        self,
        app,
        model,
        conversation,
        composer,
        *,
        context_window=None,
        copy_patch=None,
        clock=time.time,
    ):
        self.app = app
        self._controls = None
        self.may_browse = lambda: True
        # The model's window from the terminal's last report, read on the gear's tick.
        self.context_window = context_window
        self.copy_patch = copy_patch
        self._window = None
        self._ticks = 0
        # Something was fed since the panel was last drawn.
        self._dirty = False
        self.model = model
        self.conversation = conversation
        self.composer = composer
        self.clock = clock
        self.view = View()
        self._comparison_task: asyncio.Task | None = None
        # F2 at a wide terminal: None shows the panel there, False hides it; at a narrow
        # one F2 opens it over the conversation. Both last for this session only.
        self.wanted = None
        self.overlay_open = False
        # The conversation's stored line of each step, by call id: Enter goes there.
        self.lines = {}
        # Saved result numbers are unique across tasks, even if a provider reuses an ID.
        self.result_lines = WeakValueDictionary()
        # From the events: each call's tool, command and path; the event number each
        # step finished at (where "back" puts the files); the task's first event.
        self.calls: dict[str, tuple[str, str, str]] = {}
        self.seqs: dict[str, int] = {}
        self.task_seq = None
        self._session_id = None
        self._restored_through = 0
        self.last = None
        self._size = None
        self._snapshot = None
        self._snapshot_at = 0.0
        self._snapshot_dirty = False
        self._model_clock_due = 0.0
        self._drawn_key = None
        self._drawn_at = 0.0
        self._left_by_esc = None
        self._graph_at = None
        self._before_chooser = None
        self._timeline_place = None
        self._other_tab: View | None = None
        self._drawn_listing = None
        self._drawn_query = ""
        self._note_about = ""
        self._note_scope: tuple[int, str] | None = None
        self._back = None
        self.control = PanelControl(self)
        self.window = Window(self.control, width=self.panel_columns)
        rule = Window(
            char=lambda: marks()["focused_rule" if self.owns_keyboard() else "rule"],
            width=1,
            style=lambda: ACCENT if self.owns_keyboard() else RULE,
        )
        self.box = VSplit([rule, self.window])
        self.keys = self._keys()

    @property
    def session_id(self):
        """The session whose events are visible in this panel."""
        return self._session_id

    @property
    def controls(self):
        """The way to the runtime (panel_controls.PanelControls), given by cli.py."""
        return self._controls

    @controls.setter
    def controls(self, controls):
        if self._controls is not None and self._controls is not controls:
            with contextlib.suppress(Exception):
                self._controls.notify = None
        self._controls = controls
        if controls is None:
            self.view.work = None
        elif callable(getattr(getattr(controls, "runtime", None), "inspect_async", None)):
            self.view.work = TerminalWork(self, controls)
            self.view.work.pixels = pixels_available() and marks() is MARKS
        self.view.graph_available = callable(getattr(controls, "timeline_graph", None))
        self.view.step_session = (
            self._session_id if callable(getattr(controls, "step_checkpoint", None)) else None
        )
        self._graph_at = None
        if controls is not None:
            # A note that fails after it was sent says so in the quiet row.
            with contextlib.suppress(Exception):
                controls.notify = self._notified
            if self.view.page == "timelines":
                self.refresh_graph(force=True)

    # ------------------------------------------------------------ where it shows

    def columns(self) -> int:
        return self.app.output.get_size().columns

    def owns_keyboard(self) -> bool:
        return self.app.layout.has_focus(self.window) and self.may_browse()

    def focused_wide_panel(self) -> bool:
        return self.view.width_tab in self.view.wide_tabs and self.owns_keyboard()

    def panel_columns(self) -> int:
        columns = self.columns()
        available = max(1, columns - 1)
        if self.focused_wide_panel():
            room = available // 2 if columns >= WIDE_COLUMNS else available
            return min(WIDE_PANEL_COLUMNS, room)
        return min(PANEL_COLUMNS, available)

    def beside(self) -> bool:
        """Shown beside the conversation: a wide terminal, unless F2 hid it."""
        return self.columns() >= WIDE_COLUMNS and self.wanted is not False

    def over(self) -> bool:
        """Shown over the conversation: a narrow terminal where F2 opened it."""
        editing = self.view.browsing and self.view.search_editing
        return self.columns() < WIDE_COLUMNS and (
            self.overlay_open or editing or self.focused_wide_panel()
        )

    def visible(self) -> bool:
        return self.beside() or self.over()

    def conversation_columns(self) -> int:
        """The conversation's width: what the panel beside it leaves."""
        columns = self.columns()
        return max(1, columns - self.panel_columns() - 1) if self.beside() else columns

    def toggle(self) -> None:
        """F2: show the panel, or hide it."""
        if self.columns() >= WIDE_COLUMNS:
            self.wanted = not self.beside()
        elif self.over():
            self.close_overlay()
            return
        else:
            self.overlay_open = True
        if not self.visible():
            self.leave()
        self.app.invalidate()

    def close_overlay(self, *, by_escape: bool = False) -> bool:
        """Close a narrow terminal's overlay, guarding a repeated Escape from the draft."""
        if not self.over():
            return False
        self.overlay_open = False
        self.leave()
        if by_escape:
            self._left_by_esc = self.clock()
        self.app.invalidate()
        return True

    # ------------------------------------------------------------ drawing

    def snapshot(self, *, refresh=False):
        """The model's snapshot, taken again at most every REDRAW_SECONDS, so the
        status line drawn for each frame of a reply asks for it no more often."""
        now = self.clock()
        expired = now - self._snapshot_at >= REDRAW_SECONDS
        if (
            refresh
            or self._snapshot is None
            or expired
            and (self._snapshot_dirty or now >= self._model_clock_due)
        ):
            snapshot = getattr(self.model, "snapshot_for_terminal", self.model.snapshot)
            self._snapshot = snapshot(int(now * 1000))
            self._snapshot_at = now
            self._snapshot_dirty = False
            self._model_clock_due = self._next_model_clock(self._snapshot)
        return self._snapshot

    def _next_model_clock(self, activity) -> float:
        """When time alone can next change the completed task's activity snapshot."""
        if (
            not isinstance(self.model, ActivityModel)
            or activity.task_started_ms is None
            or activity.task_ended_ms is None
            or activity.told
            or activity.needs_you
            or activity.subagents  # Finished helpers still have a short display timer.
            or any(row.state == "running" for row in activity.background)
        ):
            return 0.0  # The next regular tick.
        seen = self.model.last_key
        if seen is None:
            seen = activity.task_started_ms
        if activity.away is not None or seen >= activity.task_ended_ms and not activity.unseen:
            return float("inf")
        # Mouse-only review keeps the same unread activity. Refresh exactly when
        # the model can first expose its away summary; its age is drawn separately.
        return (seen + AWAY_MS) / 1000

    def now_ms(self) -> int:
        return int(self.clock() * 1000)

    def _view_key(self) -> tuple:
        return tuple(getattr(self.view, each.name) for each in fields(self.view) if each.compare)

    def _prepare_selection(self) -> bool:
        """Anchor the reading position before painting. Return whether it needs checking."""
        view = self.view
        if view.graph_stop is not None:
            _, session, _, _, _ = view.graph_stop
            head = view.graph.heads.get(session) if view.graph is not None else None
            if (
                view.page != "timelines"
                or view.chosen != "head:" + session
                or head is None
                or not any(a == view.graph_stop for _, _, a in head.controls())
            ):
                view.graph_stop = None
        if view.page == "timelines" and view.graph is not None and view.graph_heads is None:
            self._drawn_listing = None
            if view.graph_saved_node in view.graph.positions:
                if not view.search_editing:
                    view.chosen = "checkpoint:" + view.graph_saved_node
                view.graph_saved_node = None
            if (view.chosen or "").removeprefix("checkpoint:") not in view.graph.positions:
                view.chosen = view.graph.initial()
            return False
        if not self.on_timeline():
            self._drawn_listing = None
            return True
        listing = view.timeline_listing(self.timeline_steps(self._snapshot))
        if self.archived():
            view.follow, view.review_at = False, None
        old, old_query = self._drawn_listing, self._drawn_query
        self._drawn_listing, self._drawn_query = listing, view.search_query
        if not listing.entries:
            if view.search_editing or view.search_query or self.archived():
                view.chosen, view.opened, view.top = None, None, 0
                return False
            return True
        # A pending question can resolve while the reader has its details open.
        if view.opened and view.opened not in listing.positions and listing.receipts:
            for key, receipts in listing.receipts.items():
                if any(view.opened == "event:" + receipt.key for receipt in receipts):
                    view.opened = view.chosen = "event:" + key
                    break
        if view.follow:
            if view.browsing or view.chosen is not None:
                view.chosen = listing.entries[-1][1].key
            return False

        # An expanded step can stay open while the reader moves to a later
        # event. Anchor to the chosen event, using its parent for detail lines.
        key = view.chosen if view.chosen in listing.positions else view.opened or view.chosen
        position = listing.positions.get(key)
        previous = (
            old.positions.get(key) if old is not None and old_query == view.search_query else None
        )
        if view.opened not in listing.positions:
            view.opened = None
        if position is None:
            position = min(previous or 0, len(listing.entries) - 1)
            view.chosen, view.opened = listing.entries[position][1].key, None
        elif previous is not None and old is not listing:
            # Entries may arrive out of order, or start matching an active query.
            view.top = max(0, view.top + position - previous)
        # A resize can rewrap expanded details, removing a previously chosen line.
        return view.opened is not None and view.chosen not in listing.positions

    @staticmethod
    def _choice_y(drawn: Drawn, key) -> int | None:
        return next((item.row for item in drawn.targets if item.action[:2] == ("press", key)), None)

    def drawn(self, width: int, height: int) -> Drawn:
        """The rows for this size, drawn again at most every REDRAW_SECONDS unless the
        size or what the person did with the panel changed."""
        previous_size, self._size = self._size, (width, height)
        view = self.view
        view.overlay = self.over()
        if view.overlay and (view.search_editing or self.focused_wide_panel()):
            # Keep the focused panel open when a resize moves it into an overlay.
            self.overlay_open = True
        key = (width, height, self._view_key())
        now = self.clock()
        if self.last is None or key != self._drawn_key or now - self._drawn_at >= REDRAW_SECONDS:
            now_ms = int(now * 1000)
            old_listing, anchored = self._drawn_listing, view.chosen
            anchor_y = (
                self._choice_y(self.last, anchored)
                if view.opened and key == self._drawn_key and self.last is not None
                else None
            )
            # Cursor motion and query editing change the view. They can use the
            # same activity snapshot the status line or timer already requested.
            resized = previous_size is not None and previous_size != self._size
            self.snapshot(refresh=self._snapshot_dirty or resized)
            check_choice = self._prepare_selection()
            self._sync_failure_preview()
            self._sync_step_controls()
            drawn = draw(self._snapshot, width, height, now_ms, view)
            preferred = view.chosen
            if check_choice and view.browsing and drawn.choices:
                if not any(c.key == preferred for c in drawn.choices):
                    if view.page == "changes" and view.opened:
                        # A continuation row may have rejoined its source line.
                        line = (preferred or "").rpartition(":")[0]
                        visible = {c.key for c in drawn.choices}
                        preferred = next(
                            (k for k in (line + ":0", view.opened) if k in visible),
                            drawn.choices[0].key,
                        )
                    else:
                        preferred = (
                            view.opened
                            if self.on_timeline() and view.opened
                            else drawn.choices[0].key
                        )
            if preferred != view.chosen:
                view.chosen = preferred
                drawn = draw(self._snapshot, width, height, now_ms, view)
            elif (
                anchor_y is not None
                and old_listing is not self._drawn_listing
                and anchored == preferred
            ):
                # New phases or wrapped result details can grow an already-open
                # entry above the reader, even without adding a timeline step.
                y = self._choice_y(drawn, anchored)
                if y is not None and y != anchor_y:
                    view.top = max(0, drawn.top + y - anchor_y)
                    drawn = draw(self._snapshot, width, height, now_ms, view)
            view.top = drawn.top
            self.last = drawn
            self._drawn_key, self._drawn_at = (width, height, self._view_key()), now
            self._dirty = False
        return self.last

    def _refresh(self) -> None:
        """After a key or a click: drawn again at once, so the chosen row is known."""
        if self._size is not None:
            self.drawn(*self._size)
        self.app.invalidate()

    def _sync_failure_preview(self):
        """Read one result only when its failed step is expanded, including during replay."""
        view, listing = self.view, self._drawn_listing
        index = listing.positions.get(view.opened) if listing else None
        step = listing.steps[index] if index is not None else None
        seq = step.result_seq if step and step.mark == "failed" else None
        view.preview_in_chat = seq is not None and seq in self.result_lines
        if seq == view.preview_seq:
            return
        view.preview_seq, view.preview = seq, None
        if not seq or not getattr(self.controls, "step_preview", None):
            return
        session, opened = self._session_id, view.opened

        def current():
            return (
                self.view is view
                and self._session_id == session
                and view.opened == opened
                and view.preview_seq == seq
            )

        def received(reply):
            view.preview = reply.value

        self.call("step_preview", seq, then=received, current=current)

    def _sync_step_controls(self):
        """Bind the opened row to current runtime ownership before drawing or acting."""
        view = self.view
        if view.step_session:
            present = getattr(self.controls, "has_step_checkpoints", None)
            view.step_has_checkpoint = present() if present else True
        view.control_scope, view.can_steer, view.hold_requested = None, False, False
        view.pause_scope = None
        if (
            view.page is not None
            or (not view.opened and not view.work)
            or self.controls is None
            or not self._session_id
            or not self.task_seq
            or not self.may_browse()
        ):
            view.confirming = None
            return None
        activity = self.snapshot(refresh=self._snapshot_dirty)
        scope = self.task_seq, self._session_id
        live = getattr(self.controls, "can_control_task", None)
        pending = getattr(self.controls, "hold_requested", None)
        if (
            view.work
            and not view.chooser
            and activity.now.level in ("working", "keep_an_eye")
            and not activity.hold
            and live
            and live(*scope)
            and not (pending and pending(*scope))
        ):
            view.pause_scope = scope
        if not view.opened:
            view.confirming = None
            return None
        listing = view.timeline_listing(view.prompt_steps(activity))
        index = listing.positions.get(view.opened)
        if index is None:
            view.confirming = None
            return None
        event = listing.steps[index]
        if event.job_id:
            owns = getattr(self.controls, "owns_job", None)
            if (
                event.running
                and event.right != "stopping"
                and len(event.step_ids) == 1
                and owns
                and owns(event.job_id, event.step_ids[0], self._session_id)
            ):
                view.control_scope = scope
        elif activity.task_ended_ms is None:
            if live and live(*scope):
                view.control_scope, view.can_steer = scope, True
                view.hold_requested = bool(pending and pending(*scope))
        if view.confirming and (view.control_scope is None or view.confirming[0] != view.opened):
            view.confirming = None
        return event

    def live(self) -> bool:
        """Whether something on the panel moves: a task, a subagent or a command runs,
        something waits, or a quiet row is shown; then the gear's tick draws it again."""
        activity = self.snapshot()
        return bool(
            activity.task_started_ms is not None
            and activity.task_ended_ms is None
            or activity.away is not None
            or activity.told
            or self.view.said
            and self.now_ms() < self.view.said_until
            or any(row.state == "running" for row in activity.subagents)
            or any(row.state == "running" for row in activity.background)
        )

    def tick(self) -> None:
        """The gear's tick: the model's timers move, and a live panel is drawn again.
        Every fourth tick (a second) it reads the context window."""
        had_timed_rows = self._snapshot is not None and bool(
            self._snapshot.told or self._snapshot.subagents
        )
        if self._ticks % 4 == 0:
            window = self.context_window() if self.context_window is not None else None
            if window != self._window:
                self._window = window
                self.model.set_context_window(window)
                self._snapshot_dirty = True
                if self.last is not None or self._snapshot is not None:
                    self._dirty = True
        self._ticks += 1
        self.model.tick(self.now_ms())
        # Active snapshots expire in snapshot(). A key may already have refreshed
        # this tick's frame just before the timer ran. Absolute away deadlines
        # and new events still invalidate immediately, regardless of its age.
        if self._snapshot_dirty or 0 < self._model_clock_due <= self.clock():
            self._snapshot = None
        if self.view.said and self.now_ms() >= self.view.said_until:
            self.view.said = ""
            self._dirty = True
        if self.view.browsing and not self.visible():
            self.leave()  # a resize hid the panel: the keys go back to the message box
        if self.view.work and self.visible() and self.view.page in WORK_PAGES:
            self.view.work.poll()
        if self.view.page == "timelines" and self.visible():
            self.refresh_graph()
        # What was fed since the last drawing shows now, whether or not a timer moves;
        # the status line's item too, while the panel is hidden.
        # (The drawing clears the flag once it has drawn what was fed.)
        if self._dirty or self.visible() and (self.live() or had_timed_rows):
            self.app.invalidate()

    # ------------------------------------------------------------ feeding

    def jobs(self, rows) -> None:
        """The job store's rows, read away from the screen's loop (TerminalScreen)."""
        if self.model.jobs(rows) is not False:
            if self.view.work:
                self.view.work.next_poll = 0
            self._snapshot_dirty = self._dirty = True

    def history(self, model, rows) -> None:
        """Apply a background history read only to the session that requested it."""
        if model is self.model:
            model.history(rows)
            self._snapshot_dirty = self._dirty = True
            self.app.invalidate()

    def restore_session(self, session_id: str, events) -> None:
        """Replace the panel from a saved journal, without invoking runtime controls."""
        # The composer and its keys are live while the first session opens.
        # Keep a visibility or focus choice the user already made there.
        if self._session_id is not None:
            if self.view.page == "timelines" and self.view.browsing:
                # Switching to a checkpoint's branch keeps the graph and its keyboard focus.
                self.view = View(page="timelines", browsing=True)
            else:
                self.leave()
                self.view = View()
                self.wanted, self.overlay_open = None, False
        self.controls = None
        self.model = ActivityModel(self.context_window() if self.context_window else None)
        self.lines.clear()
        self.result_lines.clear()
        self.calls.clear()
        self.seqs.clear()
        self.task_seq = None
        self._timeline_place = self._before_chooser = self._back = self._left_by_esc = None
        self._other_tab = self._drawn_listing = None
        self._drawn_query = ""
        self._note_about = ""
        self._note_scope = None
        self._snapshot = self.last = self._drawn_key = None
        self._session_id, self._restored_through = session_id, 0
        for event in events:
            self._note(event)
            self.model.feed(event)
            self._restored_through = event["seq"]
        self.model.key_pressed(max(self.now_ms(), self.model.now))
        self._snapshot_dirty = self._dirty = True
        self.app.invalidate()

    def feed(self, event: dict) -> bool:
        if self._session_id is not None and "session" in event:
            if event["session"] != self._session_id:
                return False
        kind = event.get("kind", event)
        if isinstance(kind, dict) and kind.get("type") == "timeline_changed":
            self.refresh_graph(force=True)
            return True
        if self._session_id is not None and "session" in event:
            seq = event.get("seq")
            if type(seq) is int and seq <= self._restored_through:
                return False
        if "kind" not in event:
            event = {"seq": None, "ts_ms": self.now_ms(), "kind": event}
        elif "ts_ms" not in event:
            event = {**event, "ts_ms": self.now_ms()}
        self._note(event)
        self.model.feed(event)
        self._snapshot_dirty = self._dirty = True
        return True

    def _note(self, event: dict) -> None:
        """What the panel's own powers need from an event: a call's command or path
        (for the stop points and watches it offers), where a step finished (for back),
        and the task's first event (for export)."""
        kind, seq = event.get("kind"), event.get("seq")
        if not isinstance(kind, dict):
            return
        name = kind.get("type")
        if name == "user_message":
            self._timeline_place = None
            activity = self._other_tab if self.view.page == "changes" else self.view
            if activity is not None:
                activity.folded_chapter = None
                if activity.page == "track" and (activity.opened or "").startswith("chapter:"):
                    activity.opened = None
                activity.confirming = None
                if activity.past is None:
                    activity.prompt = None
                    if not activity.rule_draft:
                        activity.reset_search()
                    self._drawn_listing = None
                    activity.follow, activity.review_at = True, None
                if activity.page is None and not activity.chooser:
                    activity.chosen, activity.opened, activity.top = None, None, 0
            self.task_seq = seq if type(seq) is int and seq > 0 else None
        elif name == "tool_call_requested" and isinstance(kind.get("call"), dict):
            call = kind["call"]
            arguments = call.get("arguments") if isinstance(call.get("arguments"), dict) else {}
            command = arguments.get("command") if isinstance(arguments.get("command"), str) else ""
            path = arguments.get("path") if isinstance(arguments.get("path"), str) else ""
            if isinstance(call.get("id"), str):
                self.calls[call["id"]] = (str(call.get("name") or ""), command, path)
                while len(self.calls) > KEPT_CALLS:
                    self.calls.pop(next(iter(self.calls)))
        elif name == "tool_finished" and isinstance(kind.get("result"), dict):
            call_id = kind["result"].get("call_id")
            if isinstance(call_id, str) and type(seq) is int:
                self.seqs[call_id] = seq
                while len(self.seqs) > KEPT_CALLS:
                    self.seqs.pop(next(iter(self.seqs)))

    def key_pressed(self) -> None:
        self.model.key_pressed(self.now_ms())
        if self._snapshot is None or self._snapshot.unseen or self._snapshot.away is not None:
            # The user's return clears outstanding activity at once. Subsequent
            # keys no longer change any model rows until something new arrives.
            self._snapshot = None
            self._dirty = True

    def status_item(self) -> list:
        """While the panel is hidden: what it would show first, as one short item for the
        status line ("F2 needs you", "F2 activity · 4 new"), or nothing."""
        if self.visible():
            return []
        activity = self.snapshot()
        if activity.needs_you:
            return [("class:hint-key", "F2"), ("class:notice", " needs you")]
        if activity.unseen:
            return [("class:hint-key", "F2"), ("class:hint", f" activity · {activity.unseen} new")]
        return []

    # ------------------------------------------------------------ the keyboard

    def browsing(self) -> bool:
        return self.view.browsing

    def on_timeline(self) -> bool:
        return (self.view.page is None or self.archived()) and not self.view.chooser

    def archived(self) -> bool:
        return self.view.page == "track" and self.view.past is not None

    def timeline_steps(self, snapshot) -> tuple:
        if self.archived():
            past = self.view.past
            return (
                self.view.prompt_steps(snapshot.earlier[past])
                if 0 <= past < len(snapshot.earlier)
                else ()
            )
        return self.view.prompt_steps(snapshot)

    def _review(self) -> None:
        view = self.view
        if not self.archived() and view.review_at is None:
            view.review_at = len(self.snapshot().timeline)
        view.follow = False

    def start_search(self, *, exact=None) -> None:
        """Search the timeline while retaining the place to return to on Escape."""
        if self.view.chooser and self.view.work and self.view.page is None:
            self._close_chooser()
        if self.view.field is not None or self.view.chooser or self._back is not None:
            return
        if not self.may_browse() or not self.enter():
            return
        view = self.view
        if view.page == "timelines":
            if view.graph_heads is None and view.graph_stop is None:
                self._graph_detail(True)
                view.search_editing, view.search_cursor = True, len(view.search_query)
                self._refresh()
            return
        if view.page == "changes":
            if not view.search_editing:
                view.before_search = view.position()
            view.search_editing, view.search_cursor = True, len(view.search_query)
            view.chosen = view.opened or view.chosen
            view.opened = None
            self._refresh()
            return
        if view.page == "track" and view.opened == "history":
            prompt = self.chosen()
            if prompt and prompt.kind == "task":
                self.act(prompt.action)
        if not self.on_timeline():
            view.restore_position(self._timeline_place or (None, None, 0, True, None))
            view.page, view.past, self._timeline_place = None, None, None
        if view.before_search is None:
            view.before_search = view.position()
        self._review()
        if exact is not None and exact != view.exact_filter:
            view.exact_filter, view.search_query = exact, ""
            view.chosen, view.top = None, 0
        view.search_editing, view.search_cursor = True, len(view.search_query)
        view.opened = None
        self._refresh()

    def finish_search(self) -> None:
        if self.view.rule_draft and self.view.rule_draft.editing:
            draft = self.view.rule_draft
            setattr(draft, draft.editing, self.view.search_query.strip())
            self.view.chosen = "build:" + draft.editing
            draft.editing, draft.error = "", ""
            self.view.reset_search()
            self._refresh()
            return
        if self.view.comparison is not None and self.view.comparison.stage == "find":
            self.view.comparison.back(self)
            return
        if self.view.page == "timelines" or not self.view.search_query.strip():
            self.clear_search()
            return
        if self.view.page == "changes":
            self.view.before_search = None
        self.view.search_editing = False
        self._refresh()

    def clear_search(self) -> None:
        if self.view.rule_draft:
            self.view.rule_draft.editing = ""
        if self.view.before_search is not None:
            self.view.restore_position(self.view.before_search)
        self.view.reset_search()
        self._refresh()

    def edit_search(self, text="", *, delete=0) -> None:
        """Insert one line at the caret, or remove the previous/next character."""
        view = self.view
        at, query = view.search_cursor, view.search_query
        start = max(0, at + delete) if delete < 0 else at
        end = min(len(query), at + delete) if delete > 0 else at
        file_find = view.comparison is not None and view.comparison.stage == "find"
        if file_find:
            text = text[: max(0, 4096 - len(query) + end - start)]
        text = " ".join(text.splitlines())
        text = "".join(
            " " if char.isspace() else char for char in text if char.isspace() or char.isprintable()
        )
        updated = query[:start] + text + query[end:]
        if updated != query:
            view.search_query, view.search_cursor = updated, start + len(text)
            if view.rule_draft:
                self._refresh()
                return
            if file_find:
                view.comparison.filter_files(self)
                return
            if view.page == "timelines":
                self.checkpoint_match()
            else:
                view.chosen, view.opened, view.top = None, None, 0
            self._refresh()

    def checkpoint_match(self, direction: int = 0) -> None:
        """Move through matches without opening a branch or filtering its lanes."""
        view, graph = self.view, self.view.graph
        if (
            not graph
            or not view.search_editing
            or view.page != "timelines"
            or view.graph_heads is not None
        ):
            return
        matches = graph.find(view.search_query)
        if not matches:
            return
        index = graph.positions.get((view.chosen or "").removeprefix("checkpoint:"), -1)
        rank = bisect_left(matches, index)
        if direction > 0:
            rank = bisect_right(matches, index) % len(matches)
        elif direction < 0:
            rank -= 1
        elif rank == len(matches) or matches[rank] != index:
            rank = 0
        view.chosen = "checkpoint:" + graph.order[matches[rank]].id

    def search_caret(self, position: int) -> None:
        self.view.search_cursor = min(max(0, position), len(self.view.search_query))
        self._refresh()

    def enter(self) -> bool:
        """Focus the panel for Ctrl-G, F3 or a click. A pending question keeps focus."""
        if not self.may_browse():
            return False
        if not self.visible():
            if self.columns() >= WIDE_COLUMNS:
                self.wanted = None
            else:
                self.overlay_open = True
        view = self.view
        if not view.browsing and view.chosen is None and view.page is None:
            view.chosen = "index:activity"
        view.browsing = True
        self.app.layout.focus(self.window)
        self._refresh()
        return True

    def leave(self) -> None:
        """The keys go back to the message box; an open page stays."""
        view = self.view
        if not view.browsing:
            return
        if view.search_editing:
            self.finish_search()
        if view.work and view.work.confirm:
            view.chosen = "stop:" + view.work.confirm
            view.work.confirm = None
            view.work.changed()
        view.graph_stop = None
        if view.chooser:
            self._close_chooser()
        view.browsing, view.confirming = False, None
        # A resize or approval can take focus. Keep a nonempty draft bound to its task.
        if not view.field or self._note_scope is None:
            self._drop_note()
        self._back = None
        window, _buffer = self.composer()
        if window is not None and self.app.layout.has_focus(self.window):
            with contextlib.suppress(ValueError):
                self.app.layout.focus(window)
        self.app.invalidate()

    def esc_guarded(self) -> bool:
        return self._left_by_esc is not None and self.clock() - self._left_by_esc < ESC_DROP_SECONDS

    def esc_dropped(self) -> bool:
        """Whether an Esc in the message box comes within ESC_DROP_SECONDS of the Esc
        that left the panel: then it is dropped, once, and stops nothing."""
        guarded = self.esc_guarded()
        self._left_by_esc = None
        return guarded

    def escape(self) -> None:
        """Esc: back one level (the note, the chooser, a "back" waiting for its second
        b, an opened row, the page); on the calm view it leaves the panel."""
        view = self.view
        if view.reader:
            self.close_prompt()
        elif view.field is not None:
            self._drop_note()
        elif view.work and view.work.confirm:
            view.chosen = "stop:" + view.work.confirm
            view.work.confirm = None
            view.work.changed()
        elif view.page in WORK_PAGES and view.opened:
            view.work.act("fold", view.opened)
        elif view.page == "timeline-changes" and view.comparison is not None:
            view.comparison.back(self)
        elif view.page == "branch-result" and view.branch_result:
            head, view.top = view.branch_result
            view.page, view.chosen, view.branch_result = "timelines", "head:" + head.session, None
        elif view.page == "checkpoint-steps":
            view.page, view.chosen, view.opened, view.top = "timelines", view.graph_anchor, None, 0
            view.graph_anchor, view.graph_steps = None, ()
        elif view.page == "timelines" and view.search_editing:
            self.clear_search()
            return
        elif view.graph_stop is not None:
            view.graph_stop = None
        elif view.page == "timelines" and view.graph_heads is not None:
            view.chosen, view.graph_heads, view.top = view.graph_anchor, None, 0
        elif view.page == "timelines" and view.graph_more:
            view.graph_more = False
        elif view.confirming:
            key, verb = view.confirming
            view.confirming, view.chosen = None, f"{key}/{verb}"
        elif view.search_editing:
            self.clear_search()
            return
        elif view.rule_draft:
            if view.rule_draft.choosing:
                view.rule_draft.choosing, view.chosen = False, "build:when"
            else:
                view.rule_draft, view.chosen = None, "custom"
            view.top = 0
        elif view.chooser:
            self._close_chooser()
        elif self._back is not None:
            self._back, view.said = None, ""
        elif view.page == "step_menu" and view.menu_prompts is not None:
            position = view.menu_prompts
            self.open_page("track", "history")
            view.restore_position(position)
        elif view.opened == "history":
            self.open_page("activity")
            return
        elif view.opened is not None:
            view.chapter_step = None
            if view.opened.startswith("event:"):
                view.chosen = view.opened
            elif view.page == "rules" and view.opened.startswith("remove:"):
                view.chosen = "rule:" + view.opened.removeprefix("remove:")
            view.opened = None
        elif (self.on_timeline() or view.page == "changes") and view.search_query:
            self.clear_search()
            return
        elif self.archived():
            self.open_past(view.past)
            return
        elif view.page == "changes":
            self.open_page("activity")
            return
        elif view.page is not None:
            if view.work:
                view.work.enter(None)
            view.restore_position(
                self._timeline_place or (f"index:{view.page}", None, 0, True, None)
            )
            view.page, self._timeline_place = None, None
        else:
            if not self.close_overlay():
                self.leave()
            self._left_by_esc = self.clock()
        self._refresh()

    def chosen(self) -> Choice | None:
        drawn = self.last
        if drawn is None:
            return None
        view = self.view
        if view.page == "timelines" and view.graph is not None and view.graph_heads is None:
            position = view.graph.positions.get((view.chosen or "").removeprefix("checkpoint:"))
            return view.graph.choices[position] if position is not None else None
        if self.on_timeline() and self._drawn_listing is not None and self.view.opened is None:
            position = self._drawn_listing.positions.get(self.view.chosen)
            if position is not None:
                return self._drawn_listing.entries[position][1]
        return next((each for each in drawn.choices if each.key == self.view.chosen), None)

    def _navigation_rows(self) -> list[Choice]:
        view = self.view
        if view.page == "timelines" and view.graph is not None and view.graph_heads is None:
            return view.graph.choices
        choices = self.last.choices if self.last else []
        if self.on_timeline():
            events = [c for c in choices if c.kind in ("step", "detail")]
            if events or self.view.search_editing or self.view.search_query:
                return events
        return choices

    def move(self, amount: int, *, scroll: bool = False) -> None:
        """Choose a row, keeping a position in history even while new steps arrive."""
        view = self.view
        listing = self._drawn_listing if self.on_timeline() else None
        if listing is not None and listing.entries and view.opened is None:
            count = len(listing.entries)
            index = count - 1 if view.follow else listing.positions.get(view.chosen)
            if index is None:
                target = 0 if amount > 0 else count - 1
            else:
                target = min(max(0, index + amount), count - 1)
            view.chosen = listing.entries[target][1].key
            timeline = True
        else:
            rows = self._navigation_rows()
            if not rows:
                return
            count = len(rows)
            timeline = self.on_timeline() and rows[0].kind in ("step", "detail")
            if view.page == "timelines" and view.graph is not None and view.graph_heads is None:
                index = view.graph.positions.get((view.chosen or "").removeprefix("checkpoint:"))
            else:
                index = next((n for n, row in enumerate(rows) if row.key == view.chosen), None)
            if timeline and view.follow:
                index = count - 1
            if index is None:
                target = 0 if amount > 0 else count - 1
            else:
                target = max(0, min(count - 1, index + amount))
            view.chosen = rows[target].key
        if timeline:
            if (
                target == count - 1
                and amount > 0
                and view.opened is None
                and not view.search_editing
                and not view.search_query
                and not self.archived()
            ):
                view.follow, view.review_at = True, None
            else:
                self._review()
        if scroll or view.page == "branch-result":
            view.top = max(0, view.top + amount)
        self._refresh()

    def edge(self, destination: str) -> None:
        view = self.view
        steps = self.timeline_steps(self.snapshot()) if self.on_timeline() else ()
        if self.on_timeline() and (
            steps or self.archived() or view.search_editing or view.search_query
        ):
            if destination == "last":
                if not self.archived():
                    self.view.reset_search()
                view.follow, view.review_at = not self.archived(), None
            else:
                self._review()
            listing = view.timeline_listing(steps)
            view.opened = None
            if listing.entries:
                view.chosen = listing.entries[0 if destination == "first" else -1][1].key
            else:
                view.chosen = None
            self._refresh()
            return
        rows = self._navigation_rows()
        if not rows:
            return
        view.chosen = (rows[0] if destination == "first" else rows[-1]).key
        self._refresh()

    def move_page(self, direction: int) -> None:
        if not self.last:
            return
        timeline = self.on_timeline() and self._drawn_listing and self._drawn_listing.entries
        visible = set()
        for target in self.last.targets:
            if target.action[0] == "press" and (
                not timeline or target.action[1].startswith("event:")
            ):
                visible.add(target.row)
        self.move(direction * max(1, len(visible) - 1), scroll=True)

    def traverse(self, direction: int) -> None:
        """Tab moves among rows; Shift-Tab at the first result reopens its field."""
        listing = self._drawn_listing
        if self.on_timeline() and self.view.search_query and listing is not None:
            before_first = not listing.entries or self.view.chosen == listing.entries[0][1].key
            if direction < 0 and before_first:
                self.start_search()
                return
        self.move(direction)

    def wheel(self, direction: int) -> None:
        if self.may_browse() and self.view.field is None:
            self.move(direction * WHEEL_ROWS, scroll=True)

    def _switch_work_tab(self, tab: str) -> None:
        """Keep each tab's navigation local, sharing session data and keyboard focus."""
        old = self.view
        old.confirming = old.graph_stop = None
        self._back = None
        view = self._other_tab or View(page="changes" if tab == "changes" else None)
        self._other_tab, self.view = old, view
        view.work, view.browsing, view.wide_tabs = old.work, old.browsing, old.wide_tabs
        view.graph_available, view.step_session = old.graph_available, old.step_session
        self._drawn_listing = None
        if view.work:
            view.work.enter(view.page)
        if view.page == "timelines":
            self.refresh_graph(force=True)
        elif view.comparison is not None and view.comparison.loading:
            view.comparison.load(self)
        self._refresh()

    def open_prompt(self):
        from .presentation import sanitize

        view = self.view
        if view.reader:
            self.escape()
            return
        if not self.on_timeline() or view.field is not None or view.confirming:
            return
        task = self.snapshot()
        if self.archived():
            task = task.earlier[view.past]
        part = view.prompt_number(task)
        index = task.followups[part - 1][0] if part else 0
        if not task.timeline:
            return
        key = task.timeline[index].key
        read = getattr(self.model, "prompt_text", None)
        text = read(key) if read else None
        if not text:
            self.say("Prompt unavailable")
            return
        view.reader = (view.page, view.position(), sanitize(text))
        view.page = "prompt_reader"
        view.restore_position(("prompt-line:0", None, 0, False, None))
        self._refresh()

    def close_prompt(self):
        view = self.view
        view.page, position, _ = view.reader
        view.reader = None
        view.restore_position(position)

    def open_page(self, page: str, opened: str | None = None) -> None:
        view = self.view
        if view.reader and page != "changes":
            self.close_prompt()
            if page in ("steps", "activity"):
                self._refresh()
                return
        if page in WORK_PAGES and not view.work:
            return
        if view.chooser:
            self._close_chooser()
            self._refresh()
        if page == "changes":
            if view.tab != "changes":
                self._switch_work_tab("changes")
            return
        if view.tab == "changes":
            self._switch_work_tab("activity")
            if page == "activity":
                return
            view = self.view
        if view.rule_draft:
            if page == "rules" and not opened:
                return
            view.rule_draft = None
            view.reset_search()
        view.menu_prompts = (
            view.position()
            if page == "step_menu" and view.page == "track" and view.opened == "history"
            else None
        )
        if view.past is not None:
            view.prompt = None
        if page in ("activity", "steps"):
            if view.page is None and not view.chooser:
                return
            if view.work:
                view.work.enter(None)
            self.view.reset_search()
            view.page, view.chooser, view.past, view.comparison = None, (), None, None
            view.graph_stop = view.graph_heads = view.branch_result = None
            view.restore_position(self._timeline_place or (None, None, 0, True, None))
            self._timeline_place = None
            self._refresh()
            return
        if (
            page == view.page
            and not opened
            and page in ("rules", "timelines")
            and view.graph_heads is None
            and not view.chooser
        ):
            return
        if view.page is None and self.on_timeline():
            if (view.chosen or "").startswith("event:"):
                self._timeline_place = view.position()
            elif view.before_search is not None:
                self._timeline_place = view.before_search
        self.view.reset_search()
        view.page, view.opened, view.top, view.chooser, view.past = page, opened, 0, (), None
        if page == "track":
            view.folded_chapter = None
        if view.work:
            view.work.enter(page)
        view.chosen = opened
        view.graph_heads = view.graph_anchor = view.graph_saved_node = None
        view.branch_result = None
        view.graph_more, view.graph_started_agent = False, None
        view.graph_steps = ()
        view.comparison = None
        if page == "step_menu" and view.everything:
            view.chosen = "show:Everything"
        if page == "timelines":
            view.chosen = view.graph.initial() if view.graph is not None else None
            self.refresh_graph(force=True)
        self._refresh()

    def open_past(self, number: int, part: int | None = None) -> None:
        view = self.view
        if not 0 <= number < len(self.snapshot().earlier):
            return
        if view.page is None:
            self.open_page("track", "history")
        if view.page != "track":
            return
        self.view.reset_search()
        self._drawn_listing = None
        view.opened, view.top, view.review_at = None, 0, None
        if view.past == number and (part is None or part == view.prompt):
            self.act(("history",))
            return
        view.prompt = part
        view.past, view.chosen, view.follow = number, None, False
        self._refresh()

    def click(self, action: tuple) -> None:
        """A click on a target: a row takes the keyboard, is chosen and opens, as Enter
        does; a word does what its key does."""
        if action[0] != "toggle" and not self.may_browse():
            return
        if action[0] == "panel-width":
            if self.owns_keyboard() or self.enter():
                self.act(action)
            return
        if self.view.field is not None and action[0] not in ("send", "escape", "toggle", "browse"):
            return
        if self.view.comparison is not None:
            if (
                action[0] == "press"
                and action[2][0] != "page"
                and not self.view.comparison.accepts(action[2])
            ):
                return
            if (
                action[0] not in _COMPARISON_NAVIGATION
                and action[0] != "press"
                and not action[0].startswith("compare-")
            ):
                return
        if action[0] in (
            "press",
            "page",
            "past",
            "current-timeline",
            "full-prompt",
            "history",
            "search-clear",
            "search-done",
            "last-failure",
            "graph-heads",
            "graph-fork",
            "graph-save",
            "graph-steps",
            "graph-start",
            "graph-more",
            "graph-detail",
            "graph-show",
            "graph-refresh",
            "graph-open",
            "graph-control",
            "graph-stop-confirm",
            "graph-stop-cancel",
            "graph-work",
            "graph-result",
            "graph-compare",
            "graph-parent",
            "graph-parent-changes",
            "graph-another",
            "graph-head-start",
            "compare-with",
            "compare-find",
            "compare-copy",
        ):
            if not self.view.browsing and not self.enter():
                return
        if action[0] == "press":
            # A mouse event can outlive the frame containing its file or job.
            # Check both the row and its action before moving the selection.
            if action[2][0] == "work" and (
                self.view.page not in WORK_PAGES
                or not any(
                    row.key == action[1] and row.action == action[2]
                    for row in self._navigation_rows()
                )
            ):
                return
            if action[2][0] != "page":
                self.view.chosen = action[1]
            if self.view.reader:
                self._refresh()
                return
            if action[2][0] in ("checkpoint", "graph-agent", "graph-open"):
                # A single click selects a row. Opening a branch is a distinct action.
                self._refresh()
                return
            self.act(action[2])
        else:
            self.act(action)

    def act(self, action: tuple) -> None:
        """What a key, a click or Enter on the chosen row does."""
        name, args = action[0], action[1:]
        view = self.view
        if name == "panel-width":
            if self.columns() > PANEL_COLUMNS + 1:
                tab = view.width_tab
                widen = args[0] if args else tab not in view.wide_tabs
                view.wide_tabs = view.wide_tabs | {tab} if widen else view.wide_tabs - {tab}
                self._refresh()
            return
        if view.page == "timelines" and view.search_editing and name != "page":
            if name in ("graph-heads", "graph-show"):
                self.view.reset_search()
            elif name not in ("graph-find", "graph-match", "search-clear", "escape", "toggle"):
                return
        if view.comparison is not None:
            if view.comparison.stage == "find":
                if name == "search-done":
                    view.comparison.open_found(self)
                    return
                if name == "search-clear":
                    self.escape()
                    return
                if name in ("graph-show", "graph-refresh"):
                    return
            if name.startswith("compare-"):
                view.comparison.act(self, action)
                return
            if name not in _COMPARISON_NAVIGATION:
                return
        if name not in ("step-control", "activate", "escape"):
            view.confirming = None
        if name == "toggle":
            self.toggle()
        elif name == "browse":
            self.enter()
        elif name == "graph-find" and view.page == "timelines" and view.graph_heads is None:
            self.start_search()
        elif name == "graph-match":
            self.checkpoint_match(args[0])
        elif name == "show-steps" and view.page == "step_menu":
            if view.menu_prompts is not None:
                view.everything = args[0]
                self.escape()
                return
            self.open_page("activity")
            if view.everything != args[0]:
                view.everything, view.opened = args[0], None
        elif name == "listing" and self.on_timeline():
            view.everything = not view.everything
            view.opened = None
        elif name == "search":
            self.start_search(exact=False)
        elif name == "exact-filter" and self.on_timeline():
            self.start_search(exact=True)
        elif name == "search-done":
            self.finish_search()
        elif name == "search-clear":
            self.clear_search()
        elif name == "last-failure" and self.on_timeline() and self.may_browse():
            listing = view.timeline_listing(self.timeline_steps(self.snapshot()))
            if args:
                position = listing.positions.get(args[0])
                failure = listing.steps[position] if position is not None else None
            else:
                failure = listing.last_failure
            if failure is not None and failure.mark == "failed":
                self._review()
                view.chosen = view.opened = "event:" + failure.key
        elif name == "escape":
            self.escape()
        elif name == "activate":
            if view.search_editing:
                self.finish_search()
                return
            chosen = self.chosen()
            if chosen is not None:
                self.act(chosen.action)
        elif name == "page":
            self.open_page(*args)
        elif name == "step-change" and view.work and view.tab == "activity":
            self.open_page("changes")
            self.view.reset_search()
            self.view.restore_position((None, None, 0, False, None))
            self.view.work.reveal_path = args[0]
            self._refresh()
        elif name == "work" and view.work and view.page in WORK_PAGES:
            if view.page == "changes" and view.search_editing and args[0] == "fold":
                self.view.before_search = None
                view.search_editing = False
            view.work.act(*args)
        elif name == "step-checkpoint":
            self._step_checkpoint(*args)
        elif name in ("graph-show", "graph-refresh"):
            if name == "graph-show" and view.page == "timelines" and view.graph_heads is not None:
                head = view.graph.heads.get((view.chosen or "").removeprefix("head:"))
                view.graph_stop = None
                self.open_page("timelines")
                if head is not None and head.node in view.graph.positions:
                    view.chosen = "checkpoint:" + head.node
            elif name == "graph-show" and view.page == "checkpoint-steps":
                self.escape()
                self.refresh_graph(force=True)
            elif view.page == "timelines":
                self.refresh_graph(force=True)
            else:
                self.open_page("timelines")
        elif name == "graph-save" and view.page == "timelines" and view.graph_heads is None:
            if not view.graph_scope_blocked and (
                view.graph_save_task is None or view.graph_save_task.done()
            ):
                view.graph_save_task = self.call(
                    "save_timeline_checkpoint", then=self._checkpoint_saved
                )
        elif name == "graph-detail" and view.page == "timelines" and view.graph_heads is None:
            self._graph_detail(not view.graph_all)
        elif name == "graph-more" and view.page == "timelines" and view.graph_heads is None:
            view.graph_more = not view.graph_more
        elif name == "graph-start" and view.page == "timelines" and view.graph_heads is None:
            node = args[0] or (view.chosen or "").removeprefix("checkpoint:")
            if view.graph and node in view.graph.positions and view.chosen == "checkpoint:" + node:
                self.call("prepare_timeline_task", node, "start")
        elif name == "graph-steps" and view.page == "timelines" and view.graph_heads is None:
            node = args[0] or (view.chosen or "").removeprefix("checkpoint:")
            if view.graph is not None and node in view.graph.positions:
                self._open_checkpoint_steps(node)
        elif (
            name in ("graph-parent", "graph-parent-changes")
            and view.page == "timelines"
            and view.graph_heads is None
        ):
            graph = view.graph
            node = (
                graph.nodes.get((view.chosen or "").removeprefix("checkpoint:")) if graph else None
            )
            if node and node.parent in graph.nodes and (not args or args == (node.parent, node.id)):
                if name == "graph-parent":
                    view.chosen = "checkpoint:" + node.parent
                else:
                    from .terminal_timeline_changes import TimelineComparison

                    TimelineComparison.open(self, node.parent, node.id)
        elif name == "checkpoint-step" and view.page == "checkpoint-steps":
            view.chosen = args[0]
            view.opened = None if view.opened == view.chosen else view.chosen
        elif name == "graph-heads" and view.graph is not None:
            graph = view.graph
            heads = graph.sorted_heads if args[0] == "*" else graph.at_node.get(args[0], [])
            if view.graph_heads is None:
                view.graph_anchor = view.chosen
            view.graph_more, view.graph_started_agent = False, None
            view.graph_heads = args[0]
            view.chosen = "head:" + heads[0].session if heads else None
            view.top = 0
        elif name == "checkpoint" and view.graph is not None:
            graph = view.graph
            heads, selected = graph.at_node.get(args[0], []), graph.nodes.get(args[0])
            if len(heads) == 1:
                self.act(("graph-open", heads[0].session))
            elif heads:
                self.act(("graph-heads", args[0]))
            elif selected and selected.parent in graph.positions:
                view.chosen = "checkpoint:" + selected.parent
        elif name == "graph-open" and view.graph is not None and args[0] in view.graph.heads:
            if args[0] == view.graph.current:
                self.say("Current timeline")
            else:
                self.call("open_timeline", args[0], then=self._graph_action_done)
        elif (
            name in ("graph-compare-key", "graph-another-key")
            and view.page == "timelines"
            and self.last
        ):
            for target in self.last.targets:
                if target.action[0] == name.removesuffix("-key"):
                    self.act(target.action)
                    return
        elif (
            name in ("graph-another", "graph-head-start")
            and view.page == "timelines"
            and view.graph_heads is not None
        ):
            session, point = args
            graph = view.graph
            head = graph.heads.get(session) if graph else None
            if (
                head
                and view.chosen == "head:" + session
                and not view.graph_stop
                and point in graph.nodes
            ):
                expected = head.base if name == "graph-another" else graph.main_start(head)
                if expected == point:
                    self.call("prepare_timeline_task", point, "start")
        elif name == "graph-compare" and view.page == "timelines" and view.graph_heads is not None:
            session, before, after = args
            graph = view.graph
            head = graph.heads.get(session) if graph else None
            if (
                head
                and view.chosen == "head:" + session
                and graph.comparison_points(head) == (before, after)
            ):
                from .terminal_timeline_changes import TimelineComparison

                TimelineComparison.open(self, before, after, head=head)
        elif name == "graph-work-key" and view.graph_heads is not None and self.last is not None:
            for target in self.last.targets:
                if (
                    target.action[0] == "graph-work"
                    and target.action[2] == args[0]
                    or target.action[0] == "graph-head-start"
                    and args[0] == "assign"
                ):
                    self.act(target.action)
                    return
        elif name == "graph-work" and view.page == "timelines" and view.graph_heads is not None:
            session, verb = args
            head = view.graph.heads.get(session) if view.graph else None
            option = head.work(view.graph.current) if head else None
            if option and option[2] == action and view.chosen == "head:" + session:
                self.call("prepare_timeline_task", session, verb, tell=True)
            else:
                self.say("This branch changed. Check its current status.")
        elif name == "graph-control-key" and view.graph_heads is not None:
            # Use the receipt in the displayed row, even if a newer graph arrived
            # since the last render. The live adapter checks it again at delivery.
            choice = self.chosen()
            if choice is not None and choice.action[0] == "graph-agent":
                for _, _, candidate in choice.action[2]:
                    if candidate[2] == args[0]:
                        self.act(candidate)
                        return
        elif name == "graph-result" and view.page == "timelines" and view.graph_heads is not None:
            session = (view.chosen or "").removeprefix("head:")
            head = view.graph.heads.get(session) if view.graph else None
            if (
                head
                and head.run_detail
                and view.graph_stop is None
                and (not args or args[0] == session)
            ):
                view.branch_result = (head, view.top)
                view.page, view.chosen, view.top = "branch-result", "result-line:0", 0
        elif name == "graph-stop-cancel":
            view.graph_stop = None
        elif name == "graph-stop-key" and view.graph_stop is not None and self.last is not None:
            for target in self.last.targets:
                if target.action[0] == "graph-stop-confirm":
                    self.act(target.action)
                    return
        elif (
            name in ("graph-control", "graph-stop-confirm")
            and view.page == "timelines"
            and view.graph_heads is not None
        ):
            session, verb, task_seq, instance = args
            head = view.graph.heads.get(session) if view.graph is not None else None
            receipt = ("graph-control", *args)
            if (
                (name != "graph-stop-confirm" or view.graph_stop == receipt)
                and view.chosen == "head:" + session
                and head is not None
                and any(candidate == receipt for _, _, candidate in head.controls())
            ):
                if verb == "stop" and name != "graph-stop-confirm":
                    view.graph_stop = receipt
                else:
                    view.graph_stop = None
                    self.call(
                        "control_timeline",
                        session,
                        verb,
                        task_seq,
                        instance,
                        then=self._graph_action_done,
                    )
            else:
                view.graph_stop = None
                self.say("This task changed. Check its current status.")
        elif name == "graph-fork" and view.graph_heads is None and view.graph is not None:
            node_id = args[0] or (view.chosen or "").removeprefix("checkpoint:")
            if (
                view.page == "timelines"
                and node_id in view.graph.positions
                and view.chosen == "checkpoint:" + node_id
            ):
                self.call("fork_timeline", node_id, switch=args[1], then=self._graph_action_done)
        elif name == "full-prompt":
            self.open_prompt()
            return
        elif name == "current-timeline":
            view.prompt = args[0] if args and args[0] < len(self.snapshot().followups) else None
            self.view.reset_search()
            self._timeline_place = None
            view.page, view.past, view.chooser = None, None, ()
            view.restore_position((None, None, 0, True, None))
            self.edge("last")
        elif name == "edge":
            self.edge(args[0])
        elif name == "past":
            self.open_past(*args)
        elif name == "open":
            if self.on_timeline():
                view.search_editing = False
                self._review()
            view.chosen = args[0]
            if view.page == "track" and view.chosen.startswith("chapter:"):
                view.filter = 0
                view.folded_chapter = view.chosen if view.opened == view.chosen else None
            if view.opened == view.chosen:
                view.opened = None
            else:
                view.opened = view.chosen
        elif name == "jump":
            self.jump(args[0], args[1] if len(args) > 1 else None, focus_chat=len(args) > 1)
        elif name == "track-step":
            self.jump_track(*args)
        elif name == "step-control":
            self.control_event(*args)
        elif name == "pause-task":
            if args == view.pause_scope and args == (self.task_seq, self._session_id):
                self.call("control_step", "hold", *args)
                self._drawn_key = None
        elif name == "hold":
            activity = self.snapshot()
            held = activity.now.level == "held" or (
                activity.hold is not None and activity.hold.state == "held"
            )
            self.call("resume" if held else "hold")
        elif name in ("resume", "step"):
            self.call(name)
        elif name == "note":
            self.open_note()
        elif name == "send":
            self.send_note()
        elif name == "back":
            self.back()
        elif name in ("stop", "add"):
            self.open_chooser(watching=False)
        elif name == "watch":
            self.open_chooser(watching=True)
        elif name == "pick":
            self.pick(args[0])
        elif name == "history":
            snapshot = self.snapshot()
            n = view.past if self.archived() else len(snapshot.earlier)
            task = snapshot.earlier[n] if self.archived() else snapshot
            selected = f"past:{n}" if self.archived() else "session:current"
            if task.followups:
                selected = f"prompt:{n}:{view.prompt_number(task)}"
            self.open_page("track", "history")
            view.chosen = selected
        elif name == "filter":
            if view.page != "track" or view.opened == "history":
                self.open_page("track")
                return
            view.filter = (view.filter + 1) % len(FILTERS)
            if (view.opened or "").startswith("chapter:"):
                view.opened = None
        elif name == "builder" and view.page == "rules":
            self.build_rule(*args)
        elif name == "rule":
            self.call("toggle_rule", args[0])
        elif name == "ask-remove" and view.page == "rules" and not view.chooser:
            choice = self.chosen()
            if choice and choice.kind == "rule":
                identifier = args[0] if args else choice.action[1]
                view.opened, view.chosen, view.top = "remove:" + identifier, "keep-rule", 0
        elif name == "remove-rule" and view.page == "rules" and view.opened == "remove:" + args[0]:
            view.opened, view.chosen = None, "add"
            if args[1] != "watch":
                self.call("remove_rule", args[0], tell=True)
            elif self.model.unwatch(args[0]):
                self._snapshot_dirty = self._dirty = True
                self.say("Watch removed")
            else:
                self.say("That watch has ended")
        elif name == "export":
            if self.task_seq is None:
                self.say("No task to save yet")
            else:
                self.call("export_task", self.task_seq, tell=True)
        elif name == "say" and args[0]:
            self.say(args[0])
        self._refresh()

    def control_event(self, operation, key, task_seq, session_id, hold_seq=None) -> None:
        """Run an inspector action only while the same task and observation own it."""
        view = self.view
        if (
            not view.browsing
            or view.field is not None
            or view.opened != key
            or (task_seq, session_id) != (self.task_seq, self._session_id)
        ):
            return
        event = self._sync_step_controls()
        if event is None or view.control_scope is None:
            self.say("This step is no longer active.")
            return
        if operation == "keep":
            if view.confirming:
                view.chosen = f"{key}/{view.confirming[1]}"
                view.confirming = None
            return
        verb = operation.removeprefix("confirm-")
        available = dict(_step_actions(self.snapshot(), event, task_seq, view))
        if verb not in available:
            view.confirming = None
            self.say("This action is no longer available.")
            return
        if verb in ("stop-job", "stop-task"):
            if verb == operation:
                view.confirming, view.chosen = (key, verb), f"{key}/keep"
            elif view.confirming == (key, verb):
                # Default to keeping it running. Only a separate affirmative row stops it.
                view.confirming, view.chosen = None, key
                if verb == "stop-job":
                    self.say("Stopping job…")
                    self.call("stop_job", event.job_id, event.step_ids[0], session_id, tell=True)
                else:
                    self.call("stop_task", task_seq, session_id, tell=True)
            return
        view.confirming = None
        if verb == "note":
            about = f"{clock(event.at_ms)}.{event.at_ms % 1000:03d}, {_clean(event.text)}"
            target = _clean(event.operation.subject) if event.operation else ""
            if target and target not in about:
                about += f" · {target}"
            if event.seq is not None:
                about += f" (event {event.seq})"
            self.open_note(about, (task_seq, session_id))
        else:
            if verb in ("step", "resume") and hold_seq is not None:
                if self.snapshot().hold.seq != hold_seq:
                    self.say("The task has moved to a different hold.")
                    return
                self.call("control_step", verb, task_seq, session_id, hold_seq, tell=True)
            else:
                self.call("control_step", verb, task_seq, session_id, tell=True)

    def jump_track(self, step_ids, at_ms, task_started_ms, source_key=None) -> None:
        """Resolve a grouped step against the current task's individual operations."""
        activity = self.snapshot(refresh=self._snapshot_dirty)
        if self.view.page != "track" or activity.task_started_ms != task_started_ms:
            return
        if source_key is not None:
            self._track_timeline(activity, source_key, expand=True)
            return
        ids = set(step_ids)
        matches = [
            step
            for step in activity.timeline
            if step.parent_call_id is None
            and not ids.isdisjoint(step.step_ids)
            # An approval borrows the underlying operation for its label, and
            # the job store can add a separate, unrecorded process observation.
            and (
                step.result_seq is not None
                or step.operation is not None
                and step.kind == step.operation.kind
                and step.seq is not None
            )
        ]
        individual = len(step_ids) == 1
        if individual and at_ms is not None:
            # A provider can reuse an ID. Prefer the displayed start time, then
            # a uniquely matching lifecycle boundary from older journals.
            timed = [step for step in matches if step.at_ms == at_ms]
            if not timed:
                timed = [step for step in matches if any(p.at_ms == at_ms for p in step.phases)]
            if len(timed) == 1 and timed[0].result_seq is not None:
                self.jump(step_ids, timed[0].result_seq, from_track=True)
                return
            if timed:
                matches = timed
        # Existing grouped or live rows can still scroll directly to chat.
        # A reused individual ID by itself cannot select its older transcript.
        if (not individual or len(matches) <= 1) and self._show_line(
            self.lines.get(step_id) for step_id in step_ids
        ):
            self.close_overlay()
            return
        if not matches:
            self.say("Chat entry unavailable")
            return
        # A group or ambiguous source has no single saved output. Place the
        # reader on its first individual event, with the following steps visible.
        self._track_timeline(activity, matches[0].key)

    def _track_timeline(self, activity, source_key, *, expand=False) -> None:
        self.view.reset_search()
        view = self.view
        key = "event:" + source_key
        view.chapter_step = None
        if activity.followups:
            index = next(
                (i for i, step in enumerate(activity.timeline) if step.key == source_key), None
            )
            if index is None:
                return
            view.prompt = sum(start <= index for start, _ in activity.followups)
            view.chapter_step = key
        top = view.timeline_listing(view.prompt_steps(activity)).positions.get(key)
        if top is None and view.work:
            listing = view._listings.get(view.prompt_steps(activity), "")
            if key in listing.positions:
                view.chapter_step = key
                top = listing.with_step(key).positions[key]
        if top is None:
            return  # The recorded event belongs to a task that is no longer current.
        self._drawn_listing = self._timeline_place = None
        view.page, view.past, view.chooser = None, None, ()
        view.restore_position((key, key if expand else None, top, False, len(activity.timeline)))

    def _show_line(self, lines) -> bool:
        return self.conversation is not None and any(
            line is not None and self.conversation.show_line(line) for line in lines
        )

    def jump(self, step_ids, result_seq=None, *, focus_chat=False, from_track=False) -> None:
        """Show this event's chat line or its immutable saved record."""

        def finish():
            self.close_overlay()
            if focus_chat:
                self.leave()

        if result_seq is None:
            lines = (self.lines.get(step_id) for step_id in step_ids)
        else:
            lines = (self.result_lines.get(result_seq),)
            if from_track and self.seqs.get(step_ids[0]) == result_seq:
                lines += (self.lines.get(step_ids[0]),)
        if self._show_line(lines):
            finish()
            return
        if result_seq is None or self.controls is None or self.conversation is None:
            self.say("Chat entry unavailable")
            return
        view, chosen, controls, task = self.view, self.view.chosen, self.controls, self.task_seq

        def received(result):
            if (
                self.controls is controls
                and self.view is view
                and view.chosen == chosen
                and (not from_track or self.task_seq == task and view.page == "track")
                and view.browsing
                and self.may_browse()
            ):
                self.conversation.show_record(result.value)
                finish()

        self.call("step_details", result_seq, then=received)

    # ------------------------------------------------------------ the runtime

    def say(self, words: str) -> None:
        """One quiet row, for SAID_MS."""
        self.view.said, self.view.said_until = words, self.now_ms() + SAID_MS
        self._dirty = True

    def _notified(self, result) -> None:
        if self._receive_graph(result):
            return
        self.say(str(getattr(result, "words", "") or "That did not work"))
        self.app.invalidate()

    def follow_timeline_agent(self, source, checkpoint, child):
        """Show the agent just started here when its new branch reaches the graph."""
        view = self.view
        if source != self._session_id or view.page != "timelines":
            return
        if view.graph_heads is None:
            if view.chosen != "checkpoint:" + checkpoint:
                return
            view.graph_start_origin = None
        elif view.graph_start_origin != (checkpoint, view.graph_heads, view.chosen):
            return
        view.graph_started_agent = (checkpoint, child)
        if self.columns() < WIDE_COLUMNS and not self.visible():
            self.enter()
        self.refresh_graph(force=True)

    def _graph_detail(self, everything):
        view = self.view
        graph = view.graph
        if not graph or not graph.has_activity or view.graph_all == everything:
            return
        view.graph_all = everything
        view.graph = _CheckpointGraph(graph.source, everything=everything)
        point = (view.chosen or "").removeprefix("checkpoint:")
        while point in graph.nodes and point not in view.graph.nodes:
            point = graph.nodes[point].parent
        view.chosen = "checkpoint:" + point if point in view.graph.nodes else view.graph.initial()
        view.top = 0

    def _receive_graph(self, result):
        data = result if isinstance(result, dict) else getattr(result, "value", None)
        if not isinstance(data, dict) or not {"current", "heads", "nodes"} <= data.keys():
            return False
        view = self.view
        if self._session_id and data["current"] != self._session_id:
            return True
        view.graph_issue = str(data.get("issue") or "")
        view.graph_scope_blocked = bool(data.get("scope_blocked"))
        previous = view.graph
        same = previous is not None and (data is previous.source or data == previous.source)
        if same and view.graph_started_agent is None:
            return True
        if not same and (previous is None or not previous.update_status(data)):
            view.graph = _CheckpointGraph(data, everything=view.graph_all)
        graph = view.graph
        if view.graph_started_agent is not None:
            checkpoint, child = view.graph_started_agent
            if (
                view.search_editing
                or view.page != "timelines"
                or (
                    (view.graph_heads, view.chosen) != view.graph_start_origin[1:]
                    if view.graph_start_origin
                    else view.graph_heads is not None or view.chosen != "checkpoint:" + checkpoint
                )
            ):
                view.graph_started_agent = view.graph_start_origin = None
            elif child in graph.heads:
                view.graph_start_origin = None
                view.graph_anchor, view.graph_heads = "checkpoint:" + checkpoint, "*"
                view.chosen, view.top = "head:" + child, 0
                view.graph_started_agent, view.graph_more = None, False
        if view.page == "timelines":
            if (
                view.graph_heads is None
                and (view.chosen or "").removeprefix("checkpoint:") not in graph.positions
            ):
                view.chosen = graph.initial()
            self._dirty = True
            self.app.invalidate()
        return True

    def refresh_graph(self, *, force=False):
        """The adapter returns its memory cache and schedules disk reads away from the UI."""
        if not self.view.graph_available or self.view.page != "timelines":
            return
        now = self.clock()
        if not force and self._graph_at is not None and now - self._graph_at < GRAPH_SECONDS:
            return
        self._graph_at = now
        try:
            result = self.controls.timeline_graph()
            progress = getattr(self.controls, "timeline_progress", None)
            self.view.graph_pending = progress() if progress else ""
        except Exception as error:
            self.say(f"Could not load timelines ({type(error).__name__})")
            return
        if result is not None:
            if getattr(result, "ok", False):
                self._receive_graph(result)
            else:
                self.say(getattr(result, "words", "") or "Could not load timelines")

    def timeline_task_context(self, target, action):
        """The saved source named beside the separate branch editor."""
        view, graph = self.view, self.view.graph
        if graph is None:
            return ""
        if action == "assign" and target in graph.heads:
            return "Task for " + _clean(graph.name(target))
        point = graph.nodes.get(target)
        if action == "start" and point:
            head = graph.heads.get((view.chosen or "").removeprefix("head:"))
            source = (
                f"From {_clean(graph.name(point.session))} #{point.seq} · {_clean(point.label)}"
            )
            if view.graph_heads is not None and head and head.base == target:
                source += " · Another approach to " + _clean(head.display_name)
            return source
        return ""

    def _graph_action_done(self, result):
        self.refresh_graph(force=True)
        self.say(getattr(result, "words", "") or "Timeline updated")

    def _step_checkpoint(self, session, key, first, last, direction):
        view = self.view
        if not self.on_timeline() or view.opened != key or session != self._session_id:
            return
        before = direction == "before"

        def ready(result):
            if (
                view is not self.view
                or not self.on_timeline()
                or view.opened != key
                or session != self._session_id
            ):
                return
            data = result.value
            self.open_page("timelines")
            self._receive_graph(data["graph"])
            point, child = data["point"], data["child"]
            if point not in view.graph.nodes:
                self._graph_detail(True)
            view.chosen = "checkpoint:" + point
            if child:
                view.graph_anchor, view.graph_heads = view.chosen, point
                view.chosen = "head:" + child
                self.say(result.words)
            self._refresh()

        self.call("step_checkpoint", session, first, last, fork_before=before, then=ready)

    def _checkpoint_saved(self, result):
        if self.view.page == "timelines" and self.view.graph_heads is None:
            # The adapter may still have the earlier graph cached until its disk read completes.
            self.view.graph_saved_node = result.value
        self._graph_action_done(result)

    def _open_checkpoint_steps(self, node):
        view = self.view
        chosen = "checkpoint:" + node
        self.say("Loading checkpoint activity…")

        def received(result):
            if (
                self.view is not view
                or view.page != "timelines"
                or view.chosen != chosen
                or view.graph_heads is not None
                or view.search_editing
            ):
                return
            if not isinstance(result.value, dict) or result.value.get("node") != node:
                self.say("Could not load checkpoint activity")
                return
            view.graph_anchor = chosen
            view.graph_steps = result.value["steps"]
            view.page, view.top, view.opened = "checkpoint-steps", 0, None
            view.chosen = "checkpoint-step:0" if view.graph_steps else None
            view.said = ""

        options = {"grouped": True} if node in view.graph.grouped else {}
        self.call("checkpoint_steps", node, then=received, **options)

    def call(self, name: str, *args, tell: bool = False, then=None, current=None, **kwargs):
        """Ask the runtime (``controls``); its words show in the quiet row when it could
        not, or with ``tell`` when it could. ``then`` gets a Result that went well."""
        controls = self.controls
        method = getattr(controls, name, None) if controls is not None else None
        if method is None:
            self.say("Not available yet.")
            return
        try:
            result = method(*args, **kwargs)
        except Exception as error:
            self.say(f"That did not work ({type(error).__name__})")
            return
        if inspect.isawaitable(result):
            try:
                task = asyncio.ensure_future(result)
            except RuntimeError:
                with contextlib.suppress(Exception):
                    result.close()
                self.say("Not available yet.")
                return

            def answered(task):
                failed = task.cancelled() or task.exception() is not None
                if self.controls is not controls or (current is not None and not current()):
                    return
                if failed:
                    self.say("That did not work")
                else:
                    self._answered(task.result(), tell, then)
                self.app.invalidate()

            task.add_done_callback(answered)
            return task
        self._answered(result, tell, then)

    def _answered(self, result, tell: bool, then) -> None:
        words = str(getattr(result, "words", "") or "")
        if not getattr(result, "ok", False):
            self.say(words or "That did not work")
        elif then is not None:
            then(result)
        elif tell and words:
            self.say(words)
        else:
            self.view.said = ""
        self._dirty = True

    def _call_of(self, choice, *, watching=False) -> tuple[str, str, str]:
        """A watch must target the selected step, including its expanded actions."""
        ids = list(choice.step_ids) if choice is not None else []
        if not ids and self.view.opened and self.on_timeline() and self._drawn_listing:
            position = self._drawn_listing.positions.get(self.view.opened)
            if position is not None and choice and choice.key.startswith(self.view.opened + "/"):
                ids = self._drawn_listing.entries[position][1].step_ids
        if not ids and not watching:
            steps = self.snapshot().steps
            ids = list(steps[-1].step_ids) if steps else []
        return next((self.calls[each] for each in ids if each in self.calls), ("", "", ""))

    def build_rule(self, field, key=None):
        self._drawn_key = None  # The draft can change while the selection stays put.
        view, draft = self.view, self.view.rule_draft
        if field == "new":
            view.rule_draft = custom_rules.Draft()
            view.opened, view.chosen, view.top = None, "build:when", 0
            view.said = ""
            return
        if not draft or draft.editing:
            return
        draft.error = ""
        if field == "when":
            draft.choosing, view.chosen = True, "type:" + draft.condition
        elif field == "choose":
            draft.choose(custom_rules.BY_KEY[key])
            view.chosen = "build:target" if draft.spec.target else "build:amount"
        elif field in ("target", "amount"):
            draft.editing = field
            view.search_query = getattr(draft, field)
            view.search_cursor, view.search_editing = len(view.search_query), True
        elif field == "effect":
            draft.effect = "hold" if draft.effect == "tell" else "tell"
        elif field == "save":
            try:
                kind, subject, value = draft.validate()
            except ValueError as error:
                draft.error = str(error)
                return

            def saved(_result):
                if view.rule_draft is draft:
                    view.rule_draft, view.chosen, view.top = None, "custom", 0
                    self.say("Rule saved")

            if kind == "watch":
                if self.model.watch(
                    {"kind": "watch", "action": "tell", "subject": subject, "value": value}
                ):
                    self._snapshot_dirty = self._dirty = True
                    saved(None)
                else:
                    draft.error = "That watch is already active."
            else:
                self.call("add_rule", kind, subject, value, action=draft.effect, then=saved)

    def open_chooser(self, watching: bool) -> None:
        """p: the stop points that fit the chosen row; t: what to watch it for."""
        if self.view.chooser:
            if self.view.watching == watching:
                self._close_chooser()
                self._refresh()
            return
        _tool, command, path = self._call_of(self.chosen(), watching=watching)
        options = rule_choices(command, path, watching)
        if not options:
            self.say("Choose a command or a file to watch")
            return
        if not self.view.browsing and not self.enter():
            return
        view = self.view
        self._before_chooser = view.position()
        view.chooser, view.watching, view.chosen = tuple(options), watching, "pick:0"
        self._refresh()

    def _close_chooser(self):
        self.view.chooser, self.view.watching = (), False
        if self._before_chooser is not None:
            self.view.restore_position(self._before_chooser)
            self._before_chooser = None

    def pick(self, number: int) -> None:
        view = self.view
        if not 0 <= number < len(view.chooser):
            return
        _words, kind, subject, value = view.chooser[number]
        watching = view.watching
        self._close_chooser()
        if watching:
            rule = {"kind": "watch", "subject": subject, "action": "tell", "value": value}
            if self.model.watch(rule):
                self._snapshot_dirty = self._dirty = True
            else:
                self.say("Could not watch that")
        else:
            self.call("add_rule", kind, subject, value)

    def open_note(self, about=None, scope=None) -> None:
        """m: a one-line note about the chosen step (or the newest one)."""
        if not self.view.browsing and not self.enter():
            return
        if self.view.field is not None:
            return
        view = self.view
        if about is None and self._session_id and self.on_timeline() and not self.archived():
            listing = view.timeline_listing(
                view.prompt_steps(self.snapshot(refresh=self._snapshot_dirty))
            )
            key = view.chosen if view.chosen in listing.positions else view.opened
            if key in listing.positions:
                view.opened = key
                self._review()
                self.control_event("note", key, self.task_seq, self._session_id)
                self._refresh()
                return
        if self._session_id and scope is None:
            live = getattr(self.controls, "can_control_task", None)
            if not live or not self.task_seq or not live(self.task_seq, self._session_id):
                self.say("No running task to send a note to.")
                return
            scope = self.task_seq, self._session_id
        chosen = self.chosen()
        if about is not None:
            self._note_about = about
        elif chosen is not None and chosen.about:
            self._note_about = chosen.about
        else:
            activity = self.snapshot()
            if activity.hold is not None and activity.hold.next_step:
                self._note_about = activity.hold.next_step
            elif activity.steps:
                step = activity.steps[-1]
                self._note_about = f"{clock(step.at_ms)}, {_clean(step.text)}"
            else:
                self._note_about = ""
        self._note_scope = scope
        view.note_target = self._note_about if scope else ""
        view.field = ""
        self._refresh()

    def _drop_note(self) -> None:
        self.view.field, self.view.note_target, self.view.note_pending = None, "", None
        self._note_scope, self._note_about = None, ""

    def send_note(self) -> None:
        view = self.view
        if view.field is None or view.note_pending is not None or not self.may_browse():
            return
        text = view.field
        if not text.strip():
            self.say("Write a note before sending.")
            return
        scope = self._note_scope
        if scope:
            live = getattr(self.controls, "can_control_task", None)
            if scope != (self.task_seq, self._session_id) or not live or not live(*scope):
                self.say("This task has ended. Esc closes the note.")
                return

        # Esc may close this draft and open a new one before the reply arrives.
        token = view.note_pending = object()

        def current():
            return self.view is view and view.note_pending is token

        def accepted(result):
            if view.field == text:
                self._drop_note()
            if scope and result.words:
                self.say(result.words)

        def settled(_task):
            if current():
                view.note_pending = None
                self.app.invalidate()

        if scope:
            task = self.call(
                "note_step", *scope, self._note_about, text, then=accepted, current=current
            )
        else:
            task = self.call("note", self._note_about, text, "next", then=accepted, current=current)
        if task is None:
            settled(None)
        else:
            task.add_done_callback(settled)

    def back(self) -> None:
        """b: the files back as they were right after the chosen step (or the newest
        finished one). It asks once: b again puts them back, Esc keeps them."""
        chosen = self.chosen()
        found = [
            self.seqs[each] for each in (chosen.step_ids if chosen else ()) if each in self.seqs
        ]
        seq = max(found) if found else max(self.seqs.values(), default=None)
        if seq is None:
            self.say("Nothing to go back to yet")
            return
        if self._back == seq:
            self._back = None
            self.call("restore_to", seq, tell=True)
            return

        def ask(result):
            value = result.value if isinstance(result.value, dict) else {}
            files = value.get("files") or []
            self._back = seq
            self.say(f"Put {plural(len(files), 'file')} back? b again · Esc keeps")

        self.call("restore_plan", seq, then=ask)

    def _keys(self) -> KeyBindings:
        keys = KeyBindings()
        writing = Condition(lambda: self.view.field is not None)
        searching = Condition(lambda: self.view.search_editing)
        finding = searching & Condition(lambda: self.view.page == "timelines")
        free = ~writing & ~searching
        shortcuts = free & Condition(
            lambda: self.view.confirming is None and not self.view.rule_draft
        )
        graph = shortcuts & Condition(lambda: self.view.page == "timelines")
        branches = graph & Condition(lambda: self.view.graph_heads is not None)
        comparing = shortcuts & Condition(lambda: self.view.comparison is not None)
        ordinary = (
            shortcuts
            & ~graph
            & Condition(lambda: self.view.page not in WORK_PAGES)
            & ~comparing
            & Condition(
                lambda: self.view.page not in ("checkpoint-steps", "branch-result", "prompt_reader")
            )
        )
        timeline = free & Condition(self.on_timeline)

        def does(action):
            return lambda event: self.act(action)

        builder_input = Condition(
            lambda: bool(self.view.rule_draft and self.view.rule_draft.editing)
        )
        keys.add("up", filter=~writing & ~builder_input)(lambda event: self.move(-1))
        keys.add("down", filter=~writing & ~builder_input)(lambda event: self.move(1))
        keys.add("pageup", filter=~writing & ~builder_input)(lambda event: self.move_page(-1))
        keys.add("pagedown", filter=~writing & ~builder_input)(lambda event: self.move_page(1))
        keys.add("home", filter=free)(does(("edge", "first")))
        keys.add("end", filter=free)(does(("edge", "last")))
        keys.add("c-home", filter=free)(does(("edge", "first")))
        keys.add("c-end", filter=free)(does(("edge", "last")))
        keys.add("c-a", filter=timeline)(does(("edge", "first")))
        keys.add("c-e", filter=timeline)(does(("edge", "last")))
        keys.add(
            "e",
            filter=timeline
            & shortcuts
            & Condition(lambda: self.view.work is not None and not self.view.search_query),
        )(does(("listing",)))
        keys.add("!", filter=timeline & shortcuts)(does(("last-failure",)))
        keys.add("tab", filter=free)(lambda event: self.traverse(1))
        keys.add("s-tab", filter=free)(lambda event: self.traverse(-1))
        keys.add("c-d", filter=free)(lambda event: self.move_page(1))
        keys.add("c-u", filter=free)(lambda event: self.move_page(-1))
        keys.add("c-c", filter=free & ~has_selection)(lambda event: self.leave())
        keys.add("c-j", filter=free)(does(("activate",)))
        keys.add("enter", filter=writing)(does(("send",)))
        keys.add("enter", filter=free)(does(("activate",)))
        changes = shortcuts & Condition(lambda: self.view.page == "changes")
        keys.add(
            "P", filter=shortcuts & (timeline | Condition(lambda: self.view.reader is not None))
        )(does(("full-prompt",)))
        keys.add(
            "T",
            filter=timeline
            & shortcuts
            & Condition(lambda: self.snapshot().task_started_ms is not None),
        )(does(("history",)))
        keys.add("W", filter=free)(does(("panel-width",)))
        keys.add("w", filter=free)(does(("panel-width",)))
        keys.add("/", filter=ordinary | changes)(does(("search",)))
        for key, group, direction in (
            ("j", "file", 1),
            ("k", "file", -1),
            ("n", "hunk", 1),
            ("p", "hunk", -1),
        ):
            keys.add(key, filter=changes)(does(("work", "jump", group, direction)))
        keys.add("?", filter=timeline & shortcuts)(does(("exact-filter",)))
        keys.add("/", filter=graph & ~branches)(does(("graph-find",)))
        graph_available = shortcuts & Condition(lambda: self.view.graph_available)
        keys.add("g", filter=graph_available)(does(("graph-refresh",)))
        keys.add("f4", filter=graph_available)(does(("graph-show",)))
        keys.add("l", filter=graph)(does(("graph-heads", "*")))
        keys.add("p", filter=graph & ~branches)(does(("graph-parent",)))
        rules = shortcuts & Condition(lambda: self.view.page == "rules" and not self.view.chooser)
        for key in ("d", "delete"):
            keys.add(key, filter=rules)(does(("ask-remove",)))
        keys.add("d", filter=graph & ~branches)(does(("graph-parent-changes",)))
        keys.add("d", filter=branches)(does(("graph-compare-key",)))
        keys.add("b", filter=branches)(does(("graph-another-key",)))
        keys.add("o", filter=branches)(does(("graph-result",)))
        keys.add("/", filter=comparing)(does(("compare-find",)))
        keys.add("b", filter=comparing)(does(("compare-with",)))
        keys.add("c", filter=comparing)(does(("compare-copy",)))
        inspecting = comparing | Condition(lambda: self.view.page == "branch-result")
        keys.add(Keys.BracketedPaste, filter=inspecting)(lambda event: None)
        keys.add("t", filter=graph & ~branches)(does(("graph-start", None)))
        keys.add("e", filter=graph & ~branches)(does(("graph-detail",)))
        keys.add("m", filter=graph & ~branches)(does(("graph-more",)))
        keys.add("c", filter=graph)(does(("graph-save",)))
        keys.add("v", filter=graph)(does(("graph-steps", None)))
        keys.add("f", filter=graph)(does(("graph-fork", None, False)))
        keys.add("r", filter=graph & ~branches)(does(("graph-fork", None, True)))
        for key, verb in (("h", "hold"), (".", "step"), ("r", "resume"), ("x", "stop")):
            keys.add(key, filter=branches)(does(("graph-control-key", verb)))
        keys.add("y", filter=branches)(does(("graph-stop-key",)))
        for key, verb in (("t", "assign"), ("a", "review")):
            keys.add(key, filter=branches)(does(("graph-work-key", verb)))
        # These keys belong to this one-line field while it is visible, including
        # keys the main screen normally uses to change modes, submit or stop a task.
        keys.add("enter", filter=searching)(does(("search-done",)))
        keys.add("c-j", filter=searching)(does(("search-done",)))
        keys.add("tab", filter=searching)(does(("search-done",)))
        keys.add("s-tab", filter=searching)(does(("search-done",)))
        keys.add("c-c", filter=searching & ~has_selection)(does(("search-clear",)))
        keys.add("c-d", filter=searching)(lambda event: self.edit_search(delete=1))
        keys.add("delete", filter=searching)(lambda event: self.edit_search(delete=1))
        keys.add("backspace", filter=searching)(lambda event: self.edit_search(delete=-1))
        keys.add("left", filter=searching)(
            lambda event: self.search_caret(self.view.search_cursor - 1)
        )
        keys.add("right", filter=searching)(
            lambda event: self.search_caret(self.view.search_cursor + 1)
        )
        keys.add("home", filter=searching)(lambda event: self.search_caret(0))
        keys.add("c-a", filter=searching)(lambda event: self.search_caret(0))
        keys.add("end", filter=searching)(
            lambda event: self.search_caret(len(self.view.search_query))
        )
        keys.add("c-e", filter=searching)(
            lambda event: self.search_caret(len(self.view.search_query))
        )
        keys.add("c-end", filter=searching)(does(("edge", "last")))
        keys.add(Keys.BracketedPaste, filter=searching)(lambda event: self.edit_search(event.data))
        keys.add("c-u", filter=searching)(
            lambda event: self.edit_search(delete=-self.view.search_cursor)
        )
        for key in ("enter", "c-j", "down", "tab", "pagedown"):
            keys.add(key, filter=finding)(does(("graph-match", 1)))
        for key in ("up", "s-tab", "pageup"):
            keys.add(key, filter=finding)(does(("graph-match", -1)))

        # Notes append at their end. Tab and forward delete have no text to
        # operate on here, and must never change the chat mode or permissions.
        keys.add("c-c", filter=writing & ~has_selection)(lambda event: self.escape())
        for name in ("tab", "s-tab", "c-d", "c-j"):
            keys.add(name, filter=writing)(lambda event: None)

        # Esc never stops the task from here: it goes back one level, and F3 leaves.
        keys.add("escape", eager=True)(lambda event: self.escape())
        keys.add("f3")(lambda event: self.leave())
        keys.add("c-g")(lambda event: self.leave())
        tabs = free & Condition(
            lambda: (
                self.view.work is not None
                and not self.view.chooser
                and self.view.confirming is None
            )
        )

        def switch(direction):
            position = WORK_VIEWS.index(self.view.tab)
            self.act(("page", WORK_VIEWS[(position + direction) % len(WORK_VIEWS)]))

        keys.add("left", filter=tabs)(lambda event: switch(-1))
        keys.add("right", filter=tabs)(lambda event: switch(1))
        keys.add(
            "r", filter=shortcuts & Condition(lambda: self.view.page in ("jobs", "plan", "changes"))
        )(does(("work", "read")))

        keys.add(
            "j",
            filter=ordinary
            & Condition(
                lambda: self.view.work is not None and self.view.page in (None, "step_menu")
            ),
        )(does(("page", "jobs")))

        def go_to_page(number):
            page = dict(self.view.activity_pages).get(number)
            if page is None:
                self.say("Timelines unavailable in this session")
                self._refresh()
            else:
                self.act(("page", "steps" if page == "activity" else page))

        for number in range(1, len(ACTIVITY_PAGES) + 1):
            keys.add(str(number), filter=shortcuts)(lambda event, number=number: go_to_page(number))
        # Letters only while the panel has the keyboard, and never y, s or n: those
        # answer questions.
        letters = {
            "h": ("hold",),
            ".": ("step",),
            "p": ("stop",),
            "m": ("note",),
            "b": ("back",),
            "t": ("watch",),
            "v": ("filter",),
        }
        for letter, action in letters.items():
            # Saved tasks can be inspected without controlling the current run.
            keys.add(letter, filter=ordinary)(
                lambda event, action=action: None if self.archived() else self.act(action)
            )

        @keys.add(Keys.BracketedPaste, filter=writing)
        def paste_note(event):
            text = " ".join(event.data.splitlines())
            self.view.field += "".join(
                " " if ch.isspace() else ch for ch in text if ch.isprintable() or ch.isspace()
            )
            self._refresh()

        @keys.add("backspace", filter=writing)
        def rub(event):
            self.view.field = (self.view.field or "")[:-1]
            self._refresh()

        @keys.add(Keys.Any)
        def typed(event):
            data = event.data
            if self.view.search_editing:
                if data.isprintable():
                    self.edit_search(data)
                return
            if self.view.field is not None:
                if len(data) == 1 and data.isprintable():
                    self.view.field += data
                    self._refresh()
                return
            if self.view.rule_draft:
                return
            if self.view.confirming:
                # A typed answer belongs to this particular local question and
                # must not fall through to the unsent chat draft.
                key, verb = self.view.confirming
                if data.lower() == "n":
                    self.escape()
                elif data.lower() == "y" and self.view.control_scope:
                    self.act(("step-control", "confirm-" + verb, key, *self.view.control_scope))
                return
            if self.view.comparison is not None or self.view.page == "branch-result":
                # Read-only review owns its input until the user returns to the composer.
                return
            # Any other key goes to the message box, as if the keys had stayed there.
            self.leave()
            _window, buffer = self.composer()
            if buffer is not None and len(data) == 1 and data.isprintable():
                buffer.insert_text(data)

        return keys
