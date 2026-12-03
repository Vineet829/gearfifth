from copy import deepcopy

import pytest
from prompt_toolkit.buffer import Buffer
from prompt_toolkit.document import Document
from prompt_toolkit.keys import Keys
from test_panel_timeline_graph import head, node, panel_with, source
from test_terminal_panel import cells_of, click, find, texts
from test_terminal_timeline_browse import key


def click_label(panel, width, label):
    drawn = panel.drawn(width, 12)
    row = find(drawn, label)
    click(panel, cells_of(drawn.rows[row], label)[0], row)


@pytest.mark.parametrize("width", [26, 70])
def test_find_keeps_lanes_and_cycles_across_visible_pages_without_opening_branches(width):
    data = source()
    for i in range(10, 35):
        parent = f"extra-{i - 1}" if i > 10 else "fix"
        data["nodes"].append(node(f"extra-{i}", parent, "main", i, i, f"Extra {i}"))
    data["nodes"][-1]["label"] = "Investigate sidebar"
    panel, controls, _ = panel_with(data)
    draft = Document("Keep the unsent Main draft", cursor_position=6)
    panel.composer_stub.buffer = Buffer(document=draft)
    graph = panel.view.graph
    order, spans = graph.order, graph.spans
    click_label(panel, width, "/ Find")
    key(panel, Keys.BracketedPaste, "SIDEBAR")
    assert panel.view.chosen == "checkpoint:fix"
    assert "2 of 3" in "\n".join(texts(panel.drawn(width, 12)))
    click_label(panel, width, "Prev")
    assert panel.view.chosen == "checkpoint:extra-34"
    key(panel, Keys.Up)
    assert panel.view.chosen == "checkpoint:read"
    click_label(panel, width, "Next")
    assert panel.view.chosen == "checkpoint:extra-34"
    key(panel, Keys.ControlM)
    assert panel.view.chosen == "checkpoint:fix"
    key(panel, Keys.ControlU)
    key(panel, Keys.BracketedPaste, "unmatched")
    assert "No matches" in "\n".join(texts(panel.drawn(width, 12)))
    key(panel, Keys.Down)
    key(panel, Keys.Escape)
    assert panel.view.chosen == "checkpoint:fix" and not panel.view.search_editing
    assert panel.view.page == "timelines" and graph.current == "main"
    assert graph.order is order and graph.spans is spans
    assert panel.composer_stub.buffer.document == draft and not controls.actions


def test_exact_sequence_branch_aliases_and_stable_selection_on_refresh():
    data = source()
    data["nodes"][3]["seq"] = 8
    data["heads"][1].update(name="Timeline 2", title="Palette", display_name="Menu design")
    data["heads"].append(head("alternative", "fix", "Shared tip"))
    panel, _, _ = panel_with(data)
    key(panel, "/")
    key(panel, Keys.BracketedPaste, "#008")
    assert panel.view.chosen == "checkpoint:fix"
    key(panel, Keys.ControlM)
    assert panel.view.chosen == "checkpoint:draft"
    key(panel, Keys.ControlU)
    key(panel, Keys.BracketedPaste, "tImElInE 2")
    assert panel.view.chosen == "checkpoint:draft"
    key(panel, Keys.Up)
    assert panel.view.chosen == "checkpoint:keys"
    graph = panel.view.graph
    cached = graph.find("Timeline 2")
    for _ in range(3):
        panel.drawn(72, 20)
        assert graph.find("Timeline 2") is cached
    # Status updates keep the search cache. A renamed branch changes the results
    # while leaving the selected checkpoint and working session in place.
    panel._receive_graph({**data, "heads": [{**h, "status": "open"} for h in data["heads"]]})
    assert graph.find("Timeline 2") is cached
    refreshed = deepcopy(data)
    refreshed["heads"][1]["name"] = "Timeline 3"
    panel._receive_graph(refreshed)
    assert "No matches" in "\n".join(texts(panel.drawn(42, 12)))
    assert panel.view.chosen == "checkpoint:keys"
    for query, expected in [("palette", "keys"), ("DESIGN", "keys"), ("shared tip", "fix")]:
        key(panel, Keys.ControlU)
        key(panel, Keys.BracketedPaste, query)
        assert panel.view.chosen == "checkpoint:" + expected
    key(panel, Keys.Escape)
    assert panel.view.chosen == "checkpoint:fix" and not panel.view.search_query


def test_find_field_owns_graph_shortcuts_and_exits_without_activity_search():
    panel, controls, _ = panel_with(source())
    key(panel, "/")
    for char in "fprtl123":
        key(panel, char)
    assert panel.view.search_query == "fprtl123" and panel.view.page == "timelines"
    assert panel.view.graph_heads is None and not controls.actions
    key(panel, Keys.Home)
    key(panel, Keys.Delete)
    assert panel.view.search_query == "prtl123"
    key(panel, Keys.Escape)
    key(panel, "l")
    assert panel.view.graph_heads == "*" and not panel.view.search_editing
