"""Checkpoint graph geometry, input and the asynchronous panel cache boundary."""

from copy import deepcopy
from types import SimpleNamespace

import pytest
from prompt_toolkit.buffer import Buffer
from prompt_toolkit.document import Document
from prompt_toolkit.utils import get_cwidth
from test_terminal_panel import ALL, cells_of, click, find, panel_for, press, texts

from gearfifth import terminal_panel as panel_ui
from gearfifth.panel_controls import Result
from gearfifth.terminal_style import screen_styles


def node(key, parent, session, seq, stamp, label):
    return {
        "id": key,
        "parent": parent,
        "session": session,
        "seq": seq,
        "ts_ms": stamp,
        "label": label,
    }


def head(session, checkpoint, name=None):
    return {"session": session, "node": checkpoint, "name": name or session, "status": "parked"}


def source():
    return {
        "current": "main",
        "nodes": [
            node("root", None, "main", 1, 1, "Plan work"),
            node("read", "root", "main", 4, 4, "Read sidebar"),
            node("fix", "read", "main", 8, 8, "Fix sidebar"),
            node("draft", "root", "blue", 2, 2, "Try a new menu"),
            node("keys", "draft", "blue", 5, 5, "Wire shortcuts"),
            node("redo", "read", "pink", 9, 9, "Simplify menu"),
        ],
        "heads": [head("main", "fix"), head("blue", "keys"), head("pink", "redo")],
    }


class Controls:
    def __init__(self, graph):
        self.data = graph
        self.reads = 0
        self.actions = []

    def timeline_graph(self):
        self.reads += 1
        return Result(True, "", self.data) if self.data is not None else None

    def fork_timeline(self, checkpoint, *, switch):
        self.actions.append(("fork", checkpoint, switch))
        return Result(True, "Created timeline")

    def open_timeline(self, session):
        self.actions.append(("open", session))
        return Result(True, "Opened timeline")


def panel_with(data):
    controls = Controls(data)
    panel, app, model, clock = panel_for(ALL["idle"], controls=controls)
    panel.enter()
    press(panel, "g")
    return panel, controls, clock


def test_agent_controls_change_without_laying_out_the_same_checkpoints_again():
    data = source()
    panel, _, _ = panel_with(data)
    graph = panel.view.graph
    geometry = graph.order
    status = {"state": "held", "task_seq": 7, "instance": "7" * 32}
    heads = [
        {**h, "status": "open", "live": status} if h["session"] == "blue" else h
        for h in data["heads"]
    ]
    panel._receive_graph({**data, "heads": heads})
    assert panel.view.graph.order is geometry
    assert panel.view.graph.heads["blue"].state == "held"
    assert any(action[2] == "resume" for _, _, action in panel.view.graph.heads["blue"].controls())


def test_edges_join_the_exact_parent_and_lane_colors_survive_a_refresh():
    data = source()
    graph = panel_ui._CheckpointGraph(data)
    assert [n.id for n in graph.order] == ["redo", "fix", "keys", "read", "draft", "root"]

    def gutter(g, key, *, plain=False):
        return "".join(text for _, text in g.gutter(g.positions[key], 0, g.lane_count, plain))

    assert gutter(graph, "read") == "○─╯ │"
    assert gutter(graph, "root") == "○───╯"
    assert gutter(graph, "fix") == "● │  "
    assert gutter(graph, "root", plain=True) == "o---+"
    assert graph.gutter(graph.positions["root"], 0, 3, False)[1:] == [
        (graph.colors["blue"], mark) for mark in "───╯"
    ]
    data["heads"].insert(0, head("another", "later"))
    data["nodes"].append(node("later", "root", "another", 1, 20, "Another approach"))
    refreshed = panel_ui._CheckpointGraph(data)
    assert all(refreshed.colors[s] == style for s, style in graph.colors.items())
    # A newer parent timestamp can arise even when both records themselves are valid.
    for item in data["nodes"]:
        if item["id"] == "root":
            item["ts_ms"] = 100
    assert panel_ui._CheckpointGraph(data).order[-1].id == "root"


def test_keyboard_and_mouse_select_without_opening_then_fork_rewind_and_open():
    panel, controls, _ = panel_with(source())
    assert panel.view.page == "timelines"
    assert panel.view.chosen == "checkpoint:fix"
    drawn = panel.drawn(42, 18)
    assert "Working on main" in "\n".join(texts(drawn))
    row = find(drawn, "Wire shortcuts")
    panel.click(drawn.targets.at(10, row).action)
    assert panel.view.chosen == "checkpoint:keys" and not controls.actions
    press(panel, "m")
    drawn = panel.drawn(42, 18)
    assert "r Create & switch" in "\n".join(texts(drawn))
    row = find(drawn, "Create branch")
    panel.click(drawn.targets.at(6, row).action)
    press(panel, "r", "enter")
    assert controls.actions == [("fork", "keys", False), ("fork", "keys", True), ("open", "blue")]
    press(panel, "down", "f")
    assert controls.actions[-1] == ("fork", "read", False)
    press(panel, "enter")
    assert panel.view.chosen == "checkpoint:root"


def test_branch_picker_opens_parked_heads_sharing_a_checkpoint_and_heads_without_edits():
    data = source()
    data["heads"].extend([head("alternative", "fix"), head("empty", None)])
    panel, controls, _ = panel_with(data)
    press(panel, "enter")
    assert panel.view.graph_heads == "fix" and panel.view.chosen == "head:main"
    press(panel, "down", "enter")
    assert controls.actions[-1] == ("open", "alternative")
    press(panel, "escape", "l")
    shown = panel.drawn(42, 18)
    row = find(shown, "empty")
    panel.click(shown.targets.at(10, row).action)
    assert panel.view.chosen == "head:empty"
    press(panel, "enter")
    assert controls.actions[-1] == ("open", "empty")
    press(panel, "escape")
    assert panel.view.chosen == "checkpoint:fix"


def test_f4_shows_the_graph_at_the_selected_branch_tip():
    panel, _, _ = panel_with(source())
    press(panel, "l", "down", "f4")
    assert panel.view.graph_heads is None
    assert panel.view.chosen == "checkpoint:keys"
    assert "Wire shortcuts" in "\n".join(texts(panel.drawn(42, 20)))


def click_label(panel, width, label):
    drawn = panel.drawn(width, 20)
    row = find(drawn, label)
    click(panel, cells_of(drawn.rows[row], label)[0], row)


@pytest.mark.parametrize("width", [26, 42])
def test_parent_follows_the_selected_branch_head_to_the_root_without_switching(width):
    panel, controls, _ = panel_with(source())
    draft = Document("Unsent draft", cursor_position=3)
    panel.composer_stub.buffer = Buffer(document=draft)
    press(panel, "down")
    assert panel.view.chosen == "checkpoint:keys"
    click_label(panel, width, "p Parent")
    assert panel.view.chosen == "checkpoint:draft"
    press(panel, "p")
    assert panel.view.chosen == "checkpoint:root"
    assert not any(target.key == "p" for target in panel.drawn(width, 20).targets)
    press(panel, "p")
    assert panel.view.chosen == "checkpoint:root" and panel.browsing()
    assert panel.view.graph.current == "main" and not controls.actions
    assert panel.composer_stub.buffer.document == draft


@pytest.mark.parametrize("width", [26, 42])
def test_back_returns_to_the_browsed_point_and_checkpoints_opens_the_selected_branch_tip(width):
    panel, controls, _ = panel_with(source())
    press(panel, "p")
    assert panel.view.chosen == "checkpoint:read"
    click_label(panel, width, "Branches")
    press(panel, "down")
    assert panel.view.chosen == "head:blue"
    press(panel, "escape")
    assert panel.view.graph_heads is None and panel.view.chosen == "checkpoint:read"
    press(panel, "l", "down")
    assert panel.view.chosen == "head:blue"
    click_label(panel, width, "Checkpoints")
    assert panel.view.graph_heads is None and panel.view.chosen == "checkpoint:keys"
    assert panel.view.graph.current == "main" and not controls.actions


def test_late_branch_receipt_keeps_the_checkpoint_the_operator_selected():
    panel, _, _ = panel_with(source())
    panel.restore_session("main", [])
    controls = Controls(source())
    panel.controls = controls
    panel.follow_timeline_agent("main", "fix", "new")
    assert panel.view.graph_started_agent == ("fix", "new")
    press(panel, "down")
    chosen = panel.view.chosen
    assert chosen != "checkpoint:fix"
    data = source()
    data["heads"].append(head("new", "fix", "Timeline 4"))
    controls.notify(Result(True, "", data))
    assert panel.view.chosen == chosen and panel.view.graph_heads is None


def test_cache_loads_from_events_and_a_throttled_tick_never_from_drawing():
    panel, controls, clock = panel_with(None)
    assert "Loading timelines" in "\n".join(texts(panel.drawn(42, 14)))
    initial = controls.reads
    data = source()
    controls.data = data
    controls.notify(Result(True, "", data))
    assert panel.view.chosen == "checkpoint:fix"
    for _ in range(5):
        panel.drawn(42, 20)
        panel.tick()
    assert controls.reads == initial
    clock[0] += panel_ui.GRAPH_SECONDS + 0.1
    panel.tick()
    assert controls.reads == initial + 1
    newer = deepcopy(data)
    newer["nodes"].append(node("new", "fix", "main", 10, 10, "Next edit"))
    newer["heads"][0]["node"] = "new"
    controls.data = newer
    assert panel.feed({"kind": {"type": "timeline_changed"}})
    assert controls.reads == initial + 2 and panel.view.chosen == "checkpoint:fix"
    assert "new" in panel.view.graph.nodes
    press(panel, "escape")
    before = controls.reads
    panel.tick()
    panel.feed({"type": "timeline_changed"})
    assert controls.reads == before


def test_switching_branches_keeps_graph_focus_and_discards_the_previous_sessions_notification():
    panel, _, _ = panel_with(source())
    panel.restore_session("main", [])
    controls = Controls(source())
    panel.controls = controls
    late_notification = controls.notify
    panel.restore_session("blue", [])
    assert controls.notify is None and panel.view.browsing and panel.view.page == "timelines"
    data = source()
    data["current"] = "blue"
    panel.controls = Controls(data)
    assert panel.view.graph.current == "blue" and panel.view.chosen == "checkpoint:keys"
    late_notification(Result(True, "", source()))
    assert panel.view.graph.current == "blue"
    assert "Working on blue" in "\n".join(texts(panel.drawn(42, 14)))


def test_uses_ascii_graph_marks_for_a_terminal_with_ascii_output(monkeypatch):
    monkeypatch.setattr(panel_ui, "sys", SimpleNamespace(stdout=SimpleNamespace(encoding="ascii")))
    data = source()
    data["nodes"][0]["label"] = "Résumé 確認"
    panel, _, _ = panel_with(data)
    rows = texts(panel.drawn(42, 18))
    assert all(row.isascii() for row in rows)
    assert all(get_cwidth(row) == 42 for row in rows)
    assert any("@ |" in row for row in rows)


@pytest.mark.parametrize("width", [3, 10, 18, 26, 42, 80])
def test_narrow_and_wide_layout_keep_the_selected_lane_visible_and_offer_ascii(monkeypatch, width):
    data = source()
    for i in range(100):
        session = f"branch-{i}"
        data["nodes"].append(node(session, "root", session, 20, 100 + i, f"Edit {i}"))
        data["heads"].append(head(session, session))
    model = panel_ui._CheckpointGraph(data)
    monkeypatch.setattr(panel_ui, "marks", lambda: panel_ui.PLAIN)
    view = panel_ui.View(page="timelines", browsing=True, graph=model, chosen="checkpoint:branch-0")
    output = panel_ui.draw(ALL["idle"], width, 14, 0, view)
    assert len(output.rows) == 14
    assert all(get_cwidth(row) == width for row in texts(output))
    assert all(row.isascii() for row in texts(output))
    selected = next(t for t in output.targets if t.action[:2] == ("press", "checkpoint:branch-0"))
    assert output.targets.at(width // 2, selected.row) == selected
    assert all(0 <= t.start < t.end <= width for t in output.targets)
    if width >= 10:
        assert "o" in texts(output)[selected.row]
    assert all(
        style.removeprefix("class:") in screen_styles(False) for style in model.colors.values()
    )


def test_summary_toggle_and_find_keep_exact_checkpoint_ids():
    data = source()
    data["nodes"][1]["activity_only"] = True
    data["nodes"][2]["summary_parent"] = "root"
    panel, _, _ = panel_with(data)
    assert panel.view.graph.nodes["fix"].parent == "root"
    assert "read" not in panel.view.graph.nodes
    assert "e All" in "\n".join(texts(panel.drawn(42, 18)))
    press(panel, "e")
    assert panel.view.graph.nodes["fix"].parent == "read"
    panel.view.chosen = "checkpoint:read"
    press(panel, "e")
    assert panel.view.chosen == "checkpoint:root"
    press(panel, "/", "#", "4", "escape")
    assert panel.view.chosen == "checkpoint:read"
