"""Where the app shows a change, in its real window on the offscreen platform: the
start of each edit under a finished task's line, the diff's two line-number columns
and its gaps in words, a deleted file by its own name, and sizes kept readable.

No window is ever shown on the display. Skipped without the app's Qt packages.
"""

import os

os.environ["QT_QPA_PLATFORM"] = "offscreen"

import json  # noqa: E402

import pytest  # noqa: E402

pytest.importorskip("PySide6.QtWebEngineWidgets", reason="the app's Qt packages are not installed")

from app_qt import dispose, run_js, wait_for, web_window  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from gearfifth.app.diffs import parse_diff, preview  # noqa: E402
from gearfifth.presentation import commands_note, edit_counts, edited_counts  # noqa: E402
from gearfifth.presentation import summary as outcome  # noqa: E402

SMALL = (
    "Edit src/parser.py\n--- src/parser.py\n+++ src/parser.py\n@@ -12,7 +12,7 @@\n"
    "     if not value:\n         return None\n     # Spaces are not part of a name.\n"
    "-    return value.strip()\n+    return value.strip().lower()\n \n \n def parse_all(values):\n"
)
LONG_PATH = "src/gearfifth/settings/loaders/configuration_loader_for_project_files.py"
LONG = (
    f"Edit {LONG_PATH}\n--- {LONG_PATH}\n+++ {LONG_PATH}\n@@ -40,12 +40,14 @@\n"
    "     path = settings.path\n-    text = path.read_text()\n"
    '+    text = path.read_text(encoding="utf-8")\n+    if not text.strip():\n'
    "+        return Settings()\n"
    + "".join(f"     option_{n} = {n}\n" for n in range(1, 9))
    + "-    timeout = 30\n+    timeout = 30.0\n     return Settings(timeout=timeout)\n"
)
NEW = (
    "Write docs/NOTES.md\n--- docs/NOTES.md\n+++ docs/NOTES.md\n@@ -0,0 +1,3 @@\n"
    "+# Parser notes\n+\n+Names are compared in lower case.\n"
)
# What the command deleted, as Git reports it: Gear Fifth's own list never has it.
DELETED = (
    "--- a/src/old_helpers.py\n+++ /dev/null\n@@ -1,2 +0,0 @@\n"
    "-def strip_all(values):\n-    return [value.strip() for value in values]\n"
)


def changes_view(summary, created=False):
    lines = summary.split("\n")[1:]
    path = lines[0][4:]
    lines[0] = "--- /dev/null" if created else f"--- before/{path}"
    lines[1] = f"+++ current/{path}"
    return "\n".join(lines)


CHANGES = [
    {"path": "src/parser.py", "state": "changed", "diff": changes_view(SMALL)},
    {"path": LONG_PATH, "state": "changed", "diff": changes_view(LONG)},
    {"path": "docs/NOTES.md", "state": "created", "diff": changes_view(NEW, created=True)},
]
GIT = {
    "repository": True,
    "branch": "main",
    "staged": 1,
    "unstaged": 3,
    "total_files": 4,
    "files": [
        {
            "path": "src/old_helpers.py",
            "area": "staged",
            "letter": "D",
            "status": "deleted",
            "kind": "text",
            "added": 0,
            "removed": 2,
            "diff": DELETED,
        },
        *(
            {
                "path": item["path"],
                "area": "unstaged",
                "letter": letter,
                "status": "modified",
                "kind": "text",
                "added": added,
                "removed": removed,
                "diff": item["diff"]
                .replace("--- before/", "--- a/")
                .replace("+++ current/", "+++ b/"),
            }
            for item, letter, added, removed in zip(
                CHANGES, ("M", "M", "A"), (1, 4, 3), (1, 2, 0), strict=True
            )
        ),
    ],
}


@pytest.fixture
def session(tmp_path):
    """A finished task that edited two files, wrote one and ran one command, in a
    folder with Git: the command's deletion is Git's to show."""
    window = open_session(tmp_path, git=True)
    yield window
    dispose(window)


def open_session(tmp_path, git):
    window, clients = web_window(
        "edit_approved", size=(1728, 1117), settings_path=tmp_path / f"app-{git}.json"
    )
    window.start()
    assert wait_for(lambda: window.view.controls.ready)
    client = clients[-1]
    client.silent = True
    default = client._default

    def answer(identifier, method):
        last = client.requests[-1][2]
        if method == "inspect" and last.get("view") == "changes":
            data = {"files": CHANGES, "commands": 1}
            return {"id": identifier, "result": {"view": "changes", "data": data}}
        if method == "inspect" and last.get("view") == "plan":
            return {"id": identifier, "result": {"view": "plan", "data": {"steps": []}}}
        if method == "git_changes":
            return {"id": identifier, "result": GIT if git else {"repository": False}}
        return default(identifier, method)

    client._default = answer
    window._intent('{"type": "send", "text": "Lower the names and add notes"}')
    for call, tool, arguments, summary, output in (
        ("e1", "edit", {"path": "src/parser.py"}, SMALL, "Updated src/parser.py"),
        ("e2", "edit", {"path": LONG_PATH}, LONG, f"Updated {LONG_PATH}"),
        ("w1", "write", {"path": "docs/NOTES.md"}, NEW, "Created docs/NOTES.md"),
        ("s1", "shell", {"command": "git rm -q src/old_helpers.py"}, "Run: git rm", ""),
    ):
        for kind in (
            {
                "type": "tool_call_requested",
                "call": {"id": call, "name": tool, "arguments": arguments},
            },
            {"type": "tool_started", "call_id": call, "tool": tool, "summary": summary},
            {
                "type": "tool_finished",
                "result": {"call_id": call, "status": "success", "output": output},
            },
        ):
            client.receive({"event": {"kind": kind}})
    client.receive({"event": {"kind": {"type": "assistant_delta", "text": "Done."}}})
    client.silent = False
    changed = [{"path": f"/work/project/{item['path']}"} for item in CHANGES]
    client.receive(
        {"id": client._ids["send"], "result": {"stop": "completed", "changed_files": changed}}
    )
    assert wait_for(lambda: any(item.kind == "notice" for item in window.view.items))
    group = next(item for item in window.view.items if item.kind == "steps")
    assert wait_for(lambda: group.done and group.folded)
    QApplication.processEvents()
    return window


def js(window, script):
    return json.loads(run_js(window, f"JSON.stringify({script})"))


def changes_shown(window):
    return js(
        window,
        "[...document.querySelectorAll('.item.work .change')].map(n => ({"
        " row: n.querySelector('.step-row .subject').textContent,"
        " counts: n.querySelector('.step-row .counts')?.textContent || '',"
        " rows: [...n.querySelectorAll('.diff.preview .drow')].map(r => r.className.replace('drow ', '')),"
        " more: n.querySelector('.diff.preview .more-lines')?.textContent || ''}))",
    )


def test_a_finished_task_shows_the_start_of_each_edit_under_its_line(session):
    window = session
    # The task's line stays one line; each change shows under it, the command does not.
    assert wait_for(lambda: len(changes_shown(window)) == 3)
    small, long, new = changes_shown(window)
    assert (small["row"], small["counts"]) == ("src/parser.py", "+1−1")
    assert (
        small["rows"] == ["context", "removed", "added", "context"]
        and small["more"] == "… +4 lines"
    )
    shown = preview(parse_diff(LONG)[0].rows)
    assert long["more"] == f"… +{shown[2]} lines" and len(long["rows"]) == 6
    assert new["rows"] == ["added"] * 3 and new["more"] == ""
    assert not js(window, "!!document.querySelector('.item.work .step-row .subject.mono')")
    # One click on the rest shows the whole change in place.
    run_js(window, "document.querySelectorAll('.item.work .change .more-lines')[1].click(); 1")
    assert wait_for(
        lambda: (
            js(
                window,
                "document.querySelectorAll('.item.work .step-detail .diff:not(.preview) .drow.removed').length",
            )
            == 2
        )
    )
    assert js(
        window,
        "document.querySelectorAll('.item.work .change')[1].querySelector('.diff.preview') === null",
    )
    # Its one-line confirmation is not repeated under the diff.
    assert not js(window, "!!document.querySelector('.item.work .step-detail .output')")
    assert window.page.console == []


def test_line_numbers_stand_in_two_columns_and_gaps_are_said_in_words(session):
    window = session
    assert wait_for(lambda: len(changes_shown(window)) == 3)
    run_js(window, "document.querySelector('.item.work .change .step-row').click(); 1")
    detail = ".item.work .step-detail .diff:not(.preview)"
    assert wait_for(lambda: js(window, f"!!document.querySelector('{detail}')"))
    rows = js(
        window,
        f"[...document.querySelectorAll('{detail} .drow')].map(r => [r.className.replace('drow ', ''),"
        " r.querySelector('.old')?.textContent ?? null, r.querySelector('.new')?.textContent ?? null,"
        " r.querySelector('.text')?.textContent ?? ''])",
    )
    kinds = {kind: (old, new) for kind, old, new, _ in rows if kind in ("removed", "added")}
    assert kinds == {"removed": ("15", ""), "added": ("", "15")}
    assert ["context", "14", "14", "    # Spaces are not part of a name."] in rows
    hunk = next(row for row in rows if row[0].startswith("hunk"))
    assert hunk[3] == "11 unchanged lines"
    cursor = js(window, f"getComputedStyle(document.querySelector('{detail} .drow.hunk')).cursor")
    assert cursor != "pointer"


def test_the_panel_names_a_deleted_file_and_cuts_long_folders_at_a_folder(session):
    window = session
    window._intent('{"type": "work", "view": "changes"}')
    assert wait_for(lambda: js(window, "document.querySelectorAll('#work .file').length") == 7)
    window._intent(json.dumps({"type": "change", "path": "git:staged:src/old_helpers.py"}))
    head = "#work .diff.pinned .diff-head"
    assert wait_for(
        lambda: (
            js(window, f"document.querySelector('{head} .name')?.textContent || ''")
            == "old_helpers.py"
        )
    )
    assert js(window, f"document.querySelector('{head} .dir').textContent") == "src/"
    assert js(
        window, f"[...document.querySelectorAll('{head} .pill')].map(n => n.textContent)"
    ) == ["Deleted"]
    # A long folder in the list loses whole folders from its start, never half a name.
    QApplication.processEvents()
    folder, cut = js(
        window,
        "(n => [n.textContent, n.scrollWidth > n.clientWidth + 1])([...document.querySelectorAll('#work .file')]"
        ".find(n => n.dataset.path.includes('loaders')).querySelector('.dir'))",
    )
    assert folder.startswith("…/") and not cut
    assert "src/gearfifth/settings/loaders/".endswith(folder[2:])
    assert folder[2:] == "" or folder.endswith("loaders/")
    # The selected file's header gives its name the room.
    window._intent(json.dumps({"type": "change", "path": LONG_PATH}))
    assert wait_for(
        lambda: js(window, f"document.querySelector('{head} .name')?.textContent || ''").startswith(
            "configuration"
        )
    )
    QApplication.processEvents()
    assert js(
        window, f"(n => n.scrollWidth <= n.clientWidth)(document.querySelector('{head} .name'))"
    )


def test_a_session_file_named_like_a_git_row_is_a_row_of_its_own(session):
    from test_app_web import click

    from gearfifth.app.view_model import ChangedFile

    window = session
    window._intent('{"type": "work", "view": "changes"}')
    assert wait_for(lambda: js(window, "document.querySelectorAll('#work .file').length") == 7)
    # A file may be named like the staged row's key; each row selects only itself.
    named = "git:staged:src/old_helpers.py"
    diff = f"--- before/{named}\n+++ current/{named}\n@@ -1 +1 @@\n-kept\n+named\n"
    named_file = ChangedFile(path=named, state="changed", diff=diff, added=1, removed=1)
    window.view.set_work(changes=[*window.view.work.changes, named_file])
    assert wait_for(lambda: js(window, "document.querySelectorAll('#work .file').length") == 8)
    shown = (
        "({on: [...document.querySelectorAll('#work .file.on')].map(n => n.dataset.path),"
        " scope: document.querySelector('.change-scope')?.textContent,"
        " path: document.querySelector('.change-inspector .diff')?.dataset.path})"
    )
    session_row = f'.files[aria-label="Files changed in this session"] .file[data-path="{named}"]'
    rows = (
        ('#work .files[aria-label="Staged changes"] .file', "Staged change", "src/old_helpers.py"),
        (f"#work {session_row}", "Session edit", named),
    )
    for selector, scope, path in rows:
        run_js(window, f"document.querySelector({json.dumps(selector)}).scrollIntoView(); 1")
        click(window, selector)
        wanted = {"on": [path], "scope": scope, "path": path}
        assert wait_for(lambda: js(window, shown) == wanted), js(window, shown)


def test_counts_zeros_and_sizes_stay_readable(session):
    window = session
    window._intent('{"type": "work", "view": "changes"}')
    assert wait_for(lambda: js(window, "document.querySelectorAll('#work .file').length") == 7)
    window._intent(json.dumps({"type": "change", "path": LONG_PATH}))
    assert wait_for(
        lambda: js(window, "!!document.querySelector('#work .diff.pinned .drow.added')")
    )
    # A count of nothing is there, quieter.
    zeros = js(
        window,
        "[...document.querySelectorAll('#work .file .counts .zero')].map(n => n.textContent)",
    )
    assert sorted(zeros) == ["+0", "−0", "−0"]
    sizes = js(
        window,
        "Object.fromEntries(Object.entries({code: '.drow.added .text', file: '#work .file .name',"
        " folder: '#work .file .dir', head: '#work .diff-head .name', counts: '#work .file .counts',"
        " facts: '.actions-bar .facts', step: '.item.work .step-row .subject'})"
        ".map(([k, s]) => [k, parseFloat(getComputedStyle(document.querySelector(s)).fontSize)]))",
    )
    assert all(size >= 14 for size in sizes.values()), sizes
    # The facts that open the changes say so with a mark.
    assert js(window, "!!document.querySelector('.actions-bar .facts.opens .icon')")


@pytest.mark.parametrize("git", [True, False])
def test_the_panel_says_what_the_command_changed_only_where_it_is_true(tmp_path, git):
    window = open_session(tmp_path, git=git)
    try:
        window._intent('{"type": "work", "view": "changes"}')
        rows = 7 if git else 3
        assert wait_for(
            lambda: js(window, "document.querySelectorAll('#work .file').length") == rows
        )
        # Gear Fifth's own list: the three files it edited, never the command's deletion.
        title = js(window, "document.querySelector('#work .work-title span').textContent")
        assert title == "3 files edited"
        session = js(
            window,
            "[...document.querySelectorAll('#work .files')][0].querySelectorAll('.file').length",
        )
        assert session == 3
        notes = js(
            window, "[...document.querySelectorAll('#work .work-callout')].map(n => n.textContent)"
        )
        assert notes == [commands_note(1, git=git)]
        if git:
            deleted = js(
                window,
                "[...document.querySelectorAll('#work .file')].filter(n => n.dataset.key"
                ".startsWith('git:')).map(n => n.dataset.path + ' ' + n.querySelector('.letter').textContent)",
            )
            assert "src/old_helpers.py D" in deleted
    finally:
        dispose(window)


def test_the_task_line_and_the_facts_count_the_same_files_in_the_same_words(session):
    window = session
    line = js(window, "document.querySelector('.item.work .line .title').textContent")
    assert line == "Edited 3 files and ran 1 command"
    facts = js(window, "document.querySelector('.actions-bar .facts').textContent")
    # The terminal's end line, for the same task and edits, says the same.
    report = {"stop": "completed", "changed_files": ["a", "b", "c"]}
    added = sum(
        edit_counts(tool, text)[0]
        for tool, text in (("edit", SMALL), ("edit", LONG), ("write", NEW))
    )
    removed = sum(
        edit_counts(tool, text)[1]
        for tool, text in (("edit", SMALL), ("edit", LONG), ("write", NEW))
    )
    terminal = edited_counts(outcome(report, context=False).strip(), added, removed, True)
    assert terminal == f"done · 3 files edited +{added} −{removed}"
    assert facts == f"3 files edited +{added} −{removed}"


ASKED = (
    "Edit tests/test_parser.py\n--- tests/test_parser.py\n+++ tests/test_parser.py\n"
    '@@ -1,2 +1,2 @@\n def test_a_name():\n-    assert parse(" Ada ") == "Ada"\n'
    '+    assert parse(" Ada ") == "ada"\n'
)


def test_an_approval_card_names_the_file_and_its_counts_once(session):
    window = session
    client = window.controller.client
    client.silent = True
    window._intent('{"type": "send", "text": "Update the tests too"}')
    target = "/work/project/tests/test_parser.py"
    request = {
        "id": "approval-1",
        "action": {
            "call": {"id": "e9", "name": "edit", "arguments": {"path": target}},
            "effects": ["write"],
            "cwd": "/work/project",
            "targets": [{"path": target, "access": "modify"}],
            "summary": ASKED,
        },
        "policy_revision": 0,
        "reason": "This action can change files, run a command, or access the network",
        "scopes": ["once", "session"],
        "classification": {
            "label": "change",
            "reason": "edits a file",
            "part": "tests/test_parser.py",
        },
    }
    client.receive(
        {"event": {"kind": {"type": "tool_call_requested", "call": request["action"]["call"]}}}
    )
    client.receive({"event": {"kind": {"type": "approval_requested", "request": request}}})
    display = {"overview": ["modify: tests/test_parser.py"], "summary": ASKED, "notes": []}
    client.receive({"approval": {**request, "request_id": "approval-1", "display": display}})
    card = ".question[data-question]"
    assert wait_for(lambda: js(window, f"!!document.querySelector('{card} .diff')"))
    seen = js(
        window,
        f"(c => ({{what: c.querySelector('.what')?.textContent ?? null,"
        f" facts: c.querySelector('.facts')?.textContent ?? null,"
        f" heads: [...c.querySelectorAll('.diff-head')].map(h => h.textContent)}}))(document.querySelector('{card}'))",
    )
    assert seen["what"] is None and seen["facts"] is None
    assert len(seen["heads"]) == 1 and seen["heads"][0].startswith("test_parser.py")


def test_selected_patch_and_next_file_stay_visible_in_a_long_changes_list(session):
    from PySide6.QtCore import Qt
    from PySide6.QtTest import QTest
    from test_app_web import centre, click, proxy

    from gearfifth.app.view_model import ChangedFile

    def settled(selector):
        # The columns ease to the panel's new width after the list changes:
        # a click aimed while a row still moves can land on its neighbour.
        before = centre(window, selector)
        QTest.qWait(60)
        return centre(window, selector) == before

    window = session
    window.resize(1080, 720)
    window._intent('{"type": "work", "view": "changes"}')
    assert wait_for(lambda: js(window, "document.querySelectorAll('#work .file').length") == 7)
    edits = window.view.work.changes
    window.view.set_work(
        changes=[
            *edits,
            *(ChangedFile(path=f"reports/receipt-{i}.csv", state="created") for i in range(35)),
        ]
    )
    assert wait_for(lambda: js(window, "document.querySelectorAll('#work .file').length") == 42)
    assert wait_for(lambda: settled('#work .file[data-key="src/parser.py"]'))
    click(window, '#work .file[data-key="src/parser.py"]')

    def visible(selector):
        return js(
            window,
            f"(e => {{ if (!e) return false; const r = e.getBoundingClientRect();"
            " return e.contains(document.elementFromPoint(r.x + r.width / 2, r.y + r.height / 2));"
            f" }})(document.querySelector({json.dumps(selector)}))",
        )

    assert wait_for(lambda: visible(".change-inspector .drow.added .text"))
    assert visible(f'.file[data-key="{LONG_PATH}"]')
    assert js(window, "document.querySelector('.change-scope').textContent") == "Session edit"
    QTest.keyClick(proxy(window), Qt.Key.Key_J)
    assert wait_for(lambda: js(window, "document.activeElement.dataset.key || ''") == LONG_PATH)
    assert js(window, "document.querySelector('.change-inspector .diff').dataset.path") == LONG_PATH

    staged = "git:staged:src/old_helpers.py"
    selector = f'.file[data-key="{staged}"]'
    run_js(window, f"document.querySelector({json.dumps(selector)}).scrollIntoView(); 1")
    assert wait_for(lambda: settled(selector))
    click(window, selector)
    assert wait_for(
        lambda: js(window, "document.querySelector('.change-scope').textContent") == "Staged change"
    )
    assert (
        js(window, "document.querySelector('.change-inspector .diff').dataset.path")
        == "src/old_helpers.py"
    )
    QTest.keyClick(proxy(window), Qt.Key.Key_Down)
    assert wait_for(
        lambda: (
            js(window, "document.activeElement.dataset.key || ''") == "git:unstaged:src/parser.py"
        )
    )
    assert js(window, "document.querySelector('.change-scope').textContent") == "Unstaged change"
    assert visible(".change-inspector .drow.added .text")
    QTest.keyClick(proxy(window), Qt.Key.Key_Backtab, Qt.KeyboardModifier.ShiftModifier)
    assert wait_for(lambda: js(window, "document.activeElement.dataset.key || ''") == staged)
    window.view.set_work(changes=edits)
    assert wait_for(lambda: js(window, "document.querySelectorAll('#work .file').length") == 7)
    assert js(window, "document.activeElement.dataset.key") == staged
    assert js(window, "document.querySelector('.change-inspector').dataset.key") == (
        "git:unstaged:src/parser.py"
    )


def test_filter_changed_paths_keeps_source_scope_and_selected_diff(session):
    from PySide6.QtCore import Qt
    from PySide6.QtTest import QTest
    from test_app_web import click, proxy

    from gearfifth.app.view_model import ChangedFile

    window = session
    window._intent('{"type": "work", "view": "changes"}')
    assert wait_for(lambda: js(window, "document.querySelectorAll('#work .file').length") == 7)
    original = list(window.view.work.changes)
    window.view.set_work(
        changes=[*original, *(ChangedFile(path=f"archive/{n}/record.csv") for n in range(12))]
    )
    field = ".change-find input"
    assert wait_for(lambda: js(window, f"document.querySelector('{field}').offsetWidth > 0"))
    click(window, field)
    QTest.keyClicks(proxy(window), "PARSER")
    matches = "[...document.querySelectorAll('.change-matches .file')].map(e=>e.dataset.key)"
    assert wait_for(lambda: js(window, matches) == ["src/parser.py", "git:unstaged:src/parser.py"])
    click(window, '.change-matches .file[data-key="git:unstaged:src/parser.py"]')
    assert wait_for(
        lambda: (
            js(window, "document.querySelector('.change-scope').textContent") == "Unstaged change"
        )
    )
    window.view.set_work(commands=4)
    assert js(window, f"document.querySelector('{field}').value") == "PARSER"
    assert (
        js(window, "document.querySelector('.change-inspector').dataset.key")
        == "git:unstaged:src/parser.py"
    )
    QTest.keyClick(proxy(window), Qt.Key.Key_Escape)
    assert wait_for(lambda: js(window, f"document.querySelector('{field}').value") == "")
    assert window.view.work.open
    click(window, field)
    QTest.keyClicks(proxy(window), "never-matches")
    assert wait_for(lambda: js(window, matches) == [])
    QTest.keyClick(proxy(window), Qt.Key.Key_Return)
    assert window.view.work.selected == "git:unstaged:src/parser.py"
    QTest.keyClick(proxy(window), Qt.Key.Key_Escape)
    window.view.set_work(changes=original)
    assert wait_for(lambda: js(window, "document.querySelector('.change-find').hidden"))
    from dataclasses import replace

    from PySide6.QtGui import QGuiApplication

    # A filename from a decomposing filesystem still matches composed keyboard input.
    path = "notes/cafe\u0301.md"
    tree = window.view.work.git
    new = ChangedFile(path=path, area="unstaged", letter="A", state="untracked")
    window.view.set_work(git=replace(tree, files=[*tree.files, new]))
    assert wait_for(
        lambda: js(window, "document.querySelectorAll('.change-index .file').length") == 8
    )
    run_js(window, "document.getElementById('work-tab-changes').focus(); 1")
    QTest.keyClick(proxy(window), Qt.Key.Key_Slash)
    assert wait_for(lambda: js(window, f"document.activeElement.matches('{field}')"))
    QGuiApplication.clipboard().setText("CAFÉ")
    window.edit_action("paste")
    assert wait_for(lambda: js(window, matches) == ["git:unstaged:" + path])
    assert js(window, "document.querySelector('.change-matches .letter').dataset.tip") == (
        "New, not yet added to git"
    )


def test_keyboard_moves_from_the_focused_file_even_if_another_diff_is_open(session):
    from PySide6.QtCore import Qt
    from PySide6.QtTest import QTest
    from test_app_web import proxy

    window = session
    window._intent('{"type":"work","view":"changes"}')
    files = "document.querySelectorAll('.change-index .file')"
    assert wait_for(lambda: js(window, files + ".length") == 7)
    keys = js(window, f"[...{files}].map(row => row.dataset.key)")
    assert window.view.work.selected != keys[3]
    run_js(window, f"{files}[3].focus(); 1")
    QTest.keyClick(proxy(window), Qt.Key.Key_Down)
    assert wait_for(lambda: window.view.work.selected == keys[4])
    assert js(window, "document.activeElement.dataset.key") == keys[4]


def test_failed_tree_refresh_keeps_the_open_patch_and_labels_old_rows(session):
    from dataclasses import replace

    window = session
    window._intent('{"type":"work","view":"changes"}')
    assert wait_for(
        lambda: js(window, "document.querySelectorAll('.change-index .file').length") == 7
    )
    key = "git:unstaged:src/parser.py"
    window.controller.select_change(key)
    assert wait_for(
        lambda: js(window, "document.querySelector('.change-inspector').dataset.key") == key
    )
    window.view.set_work(git=replace(window.view.work.git, failed="Git timed out"))
    assert wait_for(
        lambda: js(
            window, "document.querySelector('.change-index').innerText.includes('Git timed out')"
        )
    )
    assert js(window, "document.querySelector('.change-index .file.on')?.dataset.key || ''") == key
    assert js(
        window, "document.querySelector('.change-index').innerText.includes('last successful')"
    )
    assert js(window, "document.querySelector('.change-inspector').dataset.key") == key
