"""Exact Activity filters keep literal search and chronological identities intact."""

from dataclasses import replace

from test_terminal_panel import ALL, WIDTH, panel_for
from test_terminal_timeline_browse import timeline

from gearfifth.activity_timeline import _Tool
from gearfifth.terminal_panel import View


def test_exact_fields_survive_empty_old_and_incrementally_updated_histories():
    view = View(exact_filter=True, search_query="failed")
    assert view.timeline_listing(()).steps == ()
    steps = list(timeline(2_500))
    name = "tool failed | ? /"
    target = "pkg Dir/Ünicode.py"
    tool = _Tool(name, "edit", target)
    steps[499] = replace(steps[499], text="failed", operation=tool)
    steps[501] = replace(steps[501], text="Recorded error", mark="failed")
    steps[1500] = replace(steps[1500], operation=replace(tool, name=name + "_more"))
    steps[1501] = replace(steps[1501], operation=replace(tool, subject=target.swapcase()))
    original = tuple(steps)
    assert view.timeline_listing(original).steps == (original[501],)
    # Replace an earlier receipt, resolve a new failure, and append an action.
    steps[501] = replace(steps[501], mark="")
    steps[874] = replace(steps[874], mark="failed")
    updated = (*steps, replace(steps[874], key="another"))
    assert view.timeline_listing(updated).steps == (updated[874], updated[-1])
    view.search_query = "tool " + name
    assert view.timeline_listing(updated).steps == (updated[499], updated[1501])
    view.search_query = "target " + target
    assert view.timeline_listing(updated).steps == (updated[499], updated[1500])
    for query in ("target", "tool", "tool ", "target ", "typo value", "failed unexpected"):
        view.search_query = query
        assert view.timeline_listing(updated).steps == ()
    view.search_query = "failed"
    view.exact_filter = False
    assert updated[499] in view.timeline_listing(updated).steps
    view.exact_filter = True
    assert updated[499] not in view.timeline_listing(updated).steps
    assert view.timeline_listing(updated[:0]).steps == ()


def test_exact_search_scope_caret_and_switching_back_to_literal():
    panel, _, _, _ = panel_for(ALL["done"])
    panel.enter()
    panel.drawn(WIDTH, 16)
    original = panel.view.position()
    panel.act(("exact-filter",))
    panel.edit_search("tool sh?ell")
    panel.search_caret(8)
    panel.edit_search(delete=-1)
    assert panel.view.search_query == "tool shell"
    panel.finish_search()
    assert panel.view.exact_filter
    panel.drawn(WIDTH, 16)
    assert all(s.operation.name == "shell" for s in panel._drawn_listing.steps)
    panel.start_search()
    assert panel.view.search_query == "tool shell" and panel.view.exact_filter
    panel.act(("search",))
    assert not panel.view.exact_filter and panel.view.search_query == ""
    panel.edit_search("?target:failed")
    assert panel.view.search_query == "?target:failed"
    panel.clear_search()
    assert panel.view.position() == original


def test_switching_from_failure_words_to_an_exact_field_keeps_existing_literal_spellings():
    steps = timeline(1)
    step = replace(steps[0], text="failed tool literal lookup? target folder")
    items = (step,)
    view = View(search_query="failed")
    assert view.timeline_listing(items).steps == items
    view.exact_filter = True
    assert view.timeline_listing(items).steps == ()
    view.exact_filter = False
    view.search_query = "lookup?"
    assert view.timeline_listing(items).steps == items
