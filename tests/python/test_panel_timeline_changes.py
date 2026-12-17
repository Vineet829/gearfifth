import asyncio
from copy import deepcopy
from types import SimpleNamespace

import pytest
from prompt_toolkit.utils import get_cwidth
from test_panel_timeline_graph import head, node, panel_with, source
from test_terminal_panel import press, texts

from gearfifth import terminal_panel
from gearfifth.panel_controls import Result


def opened():
    data = source()
    data["heads"][1].update(base="root", name="Menu work", status="closed", run_state="completed")
    data["heads"][2].update(base="read", name="Sibling")
    data["heads"].append(head("empty", None))
    panel, controls, _ = panel_with(data)
    press(panel, "l")
    return panel, controls


def choose_branch(panel, session):
    drawn = panel.drawn(42, 18)
    target = next(t for t in drawn.targets if t.action[:2] == ("press", "head:" + session))
    panel.click(target.action)


def contents(panel, width=42, height=16):
    return "\n".join(texts(panel.drawn(width, height)))


async def read(panel):
    await panel._comparison_task


odd_path = "nested/a\tb\nc\udcff\x1b]8;;bad\x07"
files = [
    {"path": "new.txt", "status": "added"},
    {"path": odd_path, "status": "modified"},
    {"path": "missing.txt", "status": "deleted"},
    {"path": "link", "status": "type changed"},
    {"path": "run", "status": "mode changed"},
]


def provider(controls):
    calls = []

    async def changes(before, after, path=None):
        calls.append((before, after, path))
        data = {"before": before, "after": after}
        if path is None:
            data["files"] = files
        else:
            data.update(
                path=path,
                status="modified",
                lines=("@@ -1 +1 @@", "-old", "+new", *[f" line {n}" for n in range(40)]),
                notice="End of preview.",
            )
        return Result(True, "", data)

    controls.timeline_changes = changes
    return calls


async def test_completed_branch_file_review_keeps_exact_safe_paths_and_returns_to_the_same_file_and_branch():
    panel, controls = opened()
    calls = provider(controls)
    choose_branch(panel, "blue")
    assert "d Compare changes" in contents(panel)
    panel.click(next(t.action for t in panel.last.targets if t.action[0] == "graph-compare"))
    await read(panel)
    listing = contents(panel)
    assert "Compare changes" in listing and "From  Starting checkpoint #1" in listing
    assert "To    Menu work #5" in listing and "b Compare with…" in listing
    assert all(
        label in listing
        for label in ("Added", "Modified", "Deleted", "Type changed", "Mode changed")
    )
    assert (
        "\\t" in listing
        and "\\xff" in listing
        and "\x1b" not in listing
        and "\udcff" not in listing
    )
    target = next(t for t in panel.last.targets if t.action[:2] == ("press", "compare-file:1"))
    panel.click(target.action)
    await read(panel)
    assert calls == [("root", "keys", None), ("root", "keys", odd_path)]
    assert "File changes" in contents(panel) and "+new" in contents(panel)
    panel.wheel(1)
    assert panel.view.chosen != "compare-line:0"
    press(panel, "end")
    assert "End of preview." in contents(panel)
    press(panel, "home", "escape")
    assert panel.view.chosen == "compare-file:1" and "b Compare with…" in contents(panel)
    press(panel, "escape")
    assert panel.view.page == "timelines" and panel.view.chosen == "head:blue"
    assert controls.actions == []


async def test_sibling_choice_pins_checkpoint_direction_even_when_heads_move_and_can_return_to_start():
    panel, controls = opened()
    calls = provider(controls)
    choose_branch(panel, "blue")
    press(panel, "d")
    await read(panel)
    updated = deepcopy(controls.data)
    updated["nodes"].append(node("newest", "keys", "blue", 12, 12, "Later change"))
    updated["heads"][1]["node"] = "newest"
    controls.notify(Result(True, "", updated))
    press(panel, "down", "b")
    assert "Starting checkpoint #1" in contents(panel) and "Sibling #9" in contents(panel)
    press(panel, "escape")
    assert panel.view.chosen == "compare-file:1"
    press(panel, "b")
    sibling = next(
        t for t in panel.last.targets if t.action[0] == "press" and t.action[2][-1] == "redo"
    )
    panel.click(sibling.action)
    await read(panel)
    assert calls[-1] == ("redo", "keys", None)
    assert "From  Sibling #9" in contents(panel) and "To    Menu work #5" in contents(panel)
    press(panel, "enter")
    await read(panel)
    assert calls[-1] == ("redo", "keys", "new.txt")
    press(panel, "escape", "b", "home", "enter")
    await read(panel)
    assert calls[-1] == ("root", "keys", None)


async def test_first_checkpoint_on_main_is_valid_and_headless_branches_cannot_compare():
    panel, controls = opened()
    calls = provider(controls)
    choose_branch(panel, "empty")
    assert "Compare changes" not in contents(panel)
    press(panel, "d")
    assert panel.view.comparison is None
    choose_branch(panel, "main")
    press(panel, "d")
    await read(panel)
    assert calls == [("root", "fix", None)]


async def test_binary_notice_error_and_no_changes_preserve_navigation():
    panel, controls = opened()
    choose_branch(panel, "blue")

    async def changes(before, after, path=None):
        result = {"before": before, "after": after}
        if before == "fix":
            return Result(True, "", {**result, "files": []})
        if path is None:
            return Result(
                True, "", {**result, "files": [{"path": "logo.png", "status": "modified"}]}
            )
        return Result(
            True,
            "",
            {
                **result,
                "path": path,
                "status": "modified",
                "lines": (),
                "notice": "Binary file. No text preview.",
            },
        )

    controls.timeline_changes = changes
    press(panel, "d")
    await read(panel)
    press(panel, "enter")
    await read(panel)
    assert "Modified  logo.png" in contents(panel) and "Binary file" in contents(panel)
    press(panel, "escape", "b", "down", "enter")
    await read(panel)
    assert "No changes between these checkpoints" in contents(panel)
    assert "Enter view" not in contents(panel)
    controls.timeline_changes = lambda *args: Result(False, "Checkpoint unavailable")
    press(panel, "b", "home", "enter")
    await read(panel)
    assert "Checkpoint unavailable" in contents(panel)
    press(panel, "b", "escape")
    assert "Checkpoint unavailable" in contents(panel)


async def test_ascii_display_escapes_wide_names_and_hunk_controls_without_changing_the_lookup(
    monkeypatch,
):
    panel, controls = opened()
    choose_branch(panel, "blue")
    calls = []
    raw = "界\\n\tfile"

    async def changes(before, after, path=None):
        calls.append(path)
        result = {"before": before, "after": after}
        if path is None:
            return Result(True, "", {**result, "files": [{"path": raw, "status": "added"}]})
        return Result(
            True,
            "",
            {
                **result,
                "path": raw,
                "status": "added",
                "lines": ("+界\x1b[2J\u202e",),
                "notice": "",
            },
        )

    controls.timeline_changes = changes
    monkeypatch.setattr(
        terminal_panel, "sys", SimpleNamespace(stdout=SimpleNamespace(encoding="ascii"))
    )
    press(panel, "d")
    await read(panel)
    assert "\\u754c" in contents(panel) and contents(panel).isascii()
    press(panel, "enter")
    await read(panel)
    shown = contents(panel)
    assert "\\x1b[2J\\u202e" in shown and shown.isascii()
    assert calls == [None, raw]


async def test_copy_patch_preserves_original_lines_and_reports_clipboard_failure(monkeypatch):
    from prompt_toolkit import PromptSession
    from prompt_toolkit.input import DummyInput
    from prompt_toolkit.output import DummyOutput
    from test_panel_timeline_graph import Controls

    from gearfifth import clipboard
    from gearfifth.terminal_screen import TerminalScreen

    written, feedback = [], []
    monkeypatch.setattr(clipboard, "run_program", lambda text, env: written.append(text) or False)
    monkeypatch.setattr(clipboard, "terminal_takes_it", lambda env: False)
    screen = TerminalScreen(
        PromptSession(input=DummyInput(), output=DummyOutput()),
        lambda: None,
        notice=lambda line, *, quiet: feedback.append((line, quiet)),
    )
    panel = screen.panel
    controls = Controls(source())
    panel.controls = controls
    assert panel.enter()
    press(panel, "g", "l")
    choose_branch(panel, "main")
    raw = ("@@ -1 +1 @@", "-old", "+\t界" + "a" * 60)
    file_lines = {"a.txt": raw, "b.png": (), "c.txt": ("+hidden\u202e\x1b[0m\r",)}

    def changes(before, after, path=None):
        data = {"before": before, "after": after}
        if path is None:
            data["files"] = [{"path": name, "status": "modified"} for name in file_lines]
        else:
            data.update(
                path=path,
                status="modified",
                lines=file_lines[path],
                notice="End of preview.",
            )
        return Result(True, "", data)

    controls.timeline_changes = changes
    press(panel, "d")
    await read(panel)
    press(panel, "enter", "c")
    assert "Copy patch" not in contents(panel)
    await read(panel)
    assert "c Copy patch" in contents(panel) and "\\t" in contents(panel)
    press(panel, "c")
    assert "Copy patch" not in contents(panel)
    press(panel, "c")
    await asyncio.gather(*screen._copies)
    assert written == ["\n".join(raw)]
    assert len(feedback) == 1 and feedback[0][0].startswith("Not copied:") and not feedback[0][1]
    assert "c Copy patch" in contents(panel)
    press(panel, "escape", "down", "enter")
    await read(panel)
    assert "End of preview." in contents(panel) and "Copy patch" not in contents(panel)
    press(panel, "c")
    assert not screen._copies and len(written) == 1
    press(panel, "escape", "down", "enter")
    await read(panel)
    press(panel, "c")
    await asyncio.gather(*screen._copies)
    assert len(written) == 1 and feedback[-1][1] is False
    assert "control characters the clipboard would change" in feedback[-1][0]


async def test_delayed_lists_and_details_cannot_replace_another_selection_or_write_to_a_session():
    panel, controls = opened()
    requests = []
    second_started = asyncio.Event()

    def later(before, after, path=None):
        future = asyncio.get_running_loop().create_future()
        requests.append(future)
        if len(requests) == 2:
            second_started.set()
        return future

    controls.timeline_changes = later
    choose_branch(panel, "blue")
    press(panel, "d")
    original = panel._comparison_task
    await asyncio.sleep(0)
    press(panel, "b", "down", "enter")
    second = panel._comparison_task
    await asyncio.sleep(0)
    requests[0].set_result(Result(False, "Unrelated late problem"))
    await original
    await asyncio.wait_for(second_started.wait(), timeout=2)
    assert "Unrelated late problem" not in contents(panel)
    requests[1].set_result(Result(True, "", {"before": "fix", "after": "keys", "files": files}))
    await second
    press(panel, "enter")
    detail = panel._comparison_task
    await asyncio.sleep(0)
    press(panel, "escape", "escape")
    requests[2].set_result(
        Result(
            True,
            "",
            {
                "before": "fix",
                "after": "keys",
                "path": "new.txt",
                "status": "added",
                "lines": ("Stray patch",),
                "notice": "",
            },
        )
    )
    await detail
    assert panel.view.chosen == "head:blue" and "Stray patch" not in contents(panel)
    provider(controls)
    press(panel, "d")
    await read(panel)
    press(panel, "h", "f", "r", "t", "x", "c", ".")
    panel.click(("graph-fork", "keys", True))
    panel.act(("hold",))
    assert controls.actions == [] and panel.view.page == "timeline-changes"
    assert not panel.composer_stub.typed and panel.app.has_focus(panel.window)


async def test_read_completion_keeps_the_composer_focused_when_the_user_has_returned_to_their_draft():
    panel, controls = opened()
    future = asyncio.get_running_loop().create_future()
    controls.timeline_changes = lambda *args: future
    choose_branch(panel, "blue")
    press(panel, "d")
    await asyncio.sleep(0)
    press(panel, "c-g")
    panel.composer_stub.insert_text("My unsent draft")
    future.set_result(Result(True, "", {"before": "root", "after": "keys", "files": files}))
    await read(panel)
    panel.click(("graph-fork", "keys", True))
    assert not panel.view.browsing and panel.app.has_focus(panel.composer_stub.window)
    assert panel.composer_stub.typed == ["My unsent draft"] and not controls.actions


async def test_rapid_baseline_switching_reads_only_the_first_and_latest_checkpoint_pair():
    panel, controls = opened()
    entered, release = asyncio.Event(), asyncio.Event()
    calls = []
    active = 0

    async def changes(before, after, path=None):
        nonlocal active
        calls.append((before, after, path))
        active += 1
        assert active == 1
        try:
            entered.set()
            await release.wait()
            return Result(True, "", {"before": before, "after": after, "files": files})
        finally:
            active -= 1

    controls.timeline_changes = changes
    choose_branch(panel, "blue")
    press(panel, "d")
    await entered.wait()
    for _ in range(4):
        press(panel, "b", "end", "enter", "b", "home", "enter")
        await asyncio.sleep(0)
    press(panel, "b", "end", "enter")
    assert "From  Sibling #9" in contents(panel) and calls == [("root", "keys", None)]
    release.set()
    await asyncio.wait_for(read(panel), timeout=2)
    assert calls == [("root", "keys", None), ("redo", "keys", None)]
    assert "new.txt" in contents(panel) and active == 0


@pytest.mark.parametrize("width,height", [(42, 12), (23, 8), (10, 4), (0, 0)])
async def test_running_head_has_an_independent_compare_target_and_content_fits_small_panels(
    width, height
):
    panel, controls = opened()
    graph = deepcopy(controls.data)
    graph["heads"][1].update(
        status="open",
        run_state="running",
        live={"state": "held", "task_seq": 8, "instance": "test"},
    )
    controls.notify(Result(True, "", graph))
    choose_branch(panel, "blue")
    shown = contents(panel, 42, 10)
    assert "d Compare changes" in shown and "Step" in shown and "Resume" in shown
    provider(controls)
    press(panel, "d")
    await read(panel)
    drawn = panel.drawn(width, height)
    assert len(drawn.rows) <= height
    assert all(get_cwidth(row) <= width for row in texts(drawn))


async def test_resizing_a_saved_patch_keeps_the_selected_source_word_on_screen():
    panel, controls = opened()
    choose_branch(panel, "blue")
    tokens = [f"w{i:03}界" for i in range(78)]
    line = "+" + " ".join(tokens)

    def changes(before, after, path=None):
        data = {"before": before, "after": after}
        if path is None:
            data["files"] = [{"path": "rules.txt", "status": "added"}]
        else:
            data.update(path=path, status="added", lines=(line,), notice="")
        return Result(True, "", data)

    controls.timeline_changes = changes
    press(panel, "d")
    await read(panel)
    press(panel, "enter")
    await read(panel)

    def highlighted(width):
        drawn = panel.drawn(width, 36)
        return "".join(
            text for row in drawn.rows for style, text in row if "timeline-selected" in style
        ).strip()

    first = panel.drawn(42, 36)
    y = next(y for y, row in enumerate(texts(first)) if "w028" in row)
    panel.click(first.targets.at(4, y).action)
    original = highlighted(42)
    marker = original.split()[0]
    assert marker in tokens
    for width in (79, 51, 66, 42):
        assert marker in highlighted(width)
    panel.move(1)
    assert marker not in highlighted(42)
    panel.move(-1)
    assert highlighted(42) == original


async def test_find_changed_file_uses_visible_matches_and_pinned_pair_before_repaint(monkeypatch):
    from prompt_toolkit.keys import Keys
    from test_terminal_timeline_browse import key

    panel, controls = opened()
    paths = ["core/route.py", "tests/route.py", "nested/a\\b.py"]
    monkeypatch.setitem(globals(), "files", [{"path": p, "status": "modified"} for p in paths])
    calls = provider(controls)
    choose_branch(panel, "blue")
    press(panel, "d")
    await read(panel)
    contents(panel)
    stale = next(
        t.action for t in panel.last.targets if t.action[:2] == ("press", "compare-file:0")
    )
    press(panel, "/")
    key(panel, Keys.BracketedPaste, "TESTS/route")
    assert "core/route.py" not in contents(panel)
    panel.click(stale)
    assert calls == [("root", "keys", None)] and panel.view.comparison.stage == "find"

    # One paste followed by Enter before repaint must read only the new match.
    key(panel, Keys.ControlU)
    key(panel, Keys.BracketedPaste, "a\\b.py")
    key(panel, Keys.ControlM)
    await read(panel)
    assert calls[-1] == ("root", "keys", paths[2])
    assert "File changes" in contents(panel)

    press(panel, "escape", "b")
    contents(panel)
    sibling = next(
        target
        for target in panel.last.targets
        if target.action[0] == "press" and target.action[2][-1] == "redo"
    )
    panel.click(sibling.action)
    await read(panel)
    press(panel, "/")
    panel.click(stale)
    assert calls[-1] == ("redo", "keys", None)
    key(panel, Keys.BracketedPaste, "ROUTE")
    contents(panel)
    key(panel, Keys.Down)
    key(panel, Keys.ControlM)
    await read(panel)
    assert calls[-1] == ("redo", "keys", paths[1]) and not controls.actions


async def test_cancel_file_find_restores_query_and_position_without_reading_or_acting():
    from prompt_toolkit.buffer import Buffer
    from prompt_toolkit.document import Document
    from prompt_toolkit.keys import Keys
    from test_terminal_timeline_browse import key

    panel, controls = opened()
    calls = provider(controls)
    choose_branch(panel, "blue")
    press(panel, "d")
    await read(panel)
    press(panel, "down", "down")
    location = panel.view.chosen, panel.view.top
    panel.view.search_query, panel.view.search_cursor = "earlier query", 3
    draft = Document("unsent draft", cursor_position=4)
    panel.composer_stub.buffer = Buffer(document=draft)
    press(panel, "/")
    key(panel, Keys.BracketedPaste, "x" * 5000)
    assert len(panel.view.search_query) == 4096
    assert "No matching files" in contents(panel)
    key(panel, Keys.ControlM)
    assert panel.view.comparison.stage == "find" and calls == [("root", "keys", None)]
    key(panel, Keys.ControlU)
    key(panel, Keys.BracketedPaste, "MISSING")
    for width, height in ((1, 1), (7, 2), (24, 4), (72, 15)):
        drawn = panel.drawn(width, height)
        assert len(drawn.rows) <= height
        assert all(get_cwidth("".join(text for _, text in row)) <= width for row in drawn.rows)
    key(panel, Keys.Escape)
    assert location == (panel.view.chosen, panel.view.top)
    assert (panel.view.search_query, panel.view.search_cursor) == ("earlier query", 3)
    press(panel, "/")
    key(panel, Keys.BracketedPaste, "rxb")
    panel.leave()
    assert not panel.view.search_editing and panel.view.comparison.stage == "files"
    assert panel.composer_stub.buffer.document == draft and not controls.actions


@pytest.mark.parametrize("find", [True, False])
async def test_activity_links_still_work_inside_a_saved_comparison(find):
    from gearfifth.terminal_work import TerminalWork

    panel, controls = opened()
    provider(controls)
    choose_branch(panel, "blue")
    press(panel, "d")
    await read(panel)
    panel.view.work = TerminalWork(panel, controls)
    if find:
        press(panel, "/")
        assert panel.view.search_editing
    target = next(
        t for t in panel.drawn(42, 24).targets if t.action[:2] == ("press", "index:rules")
    )
    panel.click(target.action)
    assert panel.view.page == "rules"
    assert panel.view.comparison is None and not panel.view.search_editing
