"""The review pane's two groups: "This session" (Gear Fifth's own changes, from
``inspect changes``) and "Working tree" (what git reports, from ``git_changes``),
read after the app opens, after each task and on Read again."""

import json
import subprocess

import pytest
from app_replay import recording
from loopback_models import chat_chunks, served_in_thread
from test_app_controller import App
from test_app_questions import Live

from gearfifth.app.view_model import ChangedFile
from gearfifth.app.webstate import work_data

DIFF = "--- a/{0}\n+++ b/{0}\n@@ -1 +1 @@\n-old\n+new\n"


def tree_reply(files, **extra):
    return {
        "repository": True,
        "branch": "main",
        "detached": False,
        "commit": "0123456789ab",
        "files": files,
        "staged": sum(1 for item in files if item["area"] == "staged"),
        "unstaged": sum(1 for item in files if item["area"] == "unstaged"),
        "total_files": len(files),
        "truncated": False,
        "notice": "",
        **extra,
    }


def git_row(path, area, letter, *, kind="text", diff=True, omitted=False, status=None):
    return {
        "path": path,
        "area": area,
        "status": status or {"A": "added", "M": "modified", "D": "deleted"}[letter],
        "letter": letter,
        "kind": kind,
        "added": 1 if kind == "text" else None,
        "removed": 1 if kind == "text" else None,
        "diff": DIFF.format(path) if diff and kind == "text" and not omitted else "",
        "truncated": False,
        "omitted": omitted,
        **({"message": "Binary file: not shown."} if kind == "binary" else {}),
    }


def with_tree(name, reply, *, alone=None):
    steps = recording(name)
    if alone is not None:
        path, row = alone
        steps.append(
            {
                "request": {"method": "git_changes", "params": {"path": path}},
                "packets": [{"id": "$self", "result": tree_reply([row])}],
            }
        )
    steps.append(
        {
            "request": {"method": "git_changes", "params": {}},
            "packets": [{"id": "$self", "result": reply}],
        }
    )
    return steps


def finished(app):
    app.start()
    app.type("Make the parser handle blank lines and add tests for empty input")
    while app.controller.approval is not None:
        app.controller.answer(app.controller.approval, "once")
        app.loop.run()
    app.controller.open_work("changes")
    app.loop.run()
    return app


ROWS = [
    git_row("parser.py", "staged", "M"),
    git_row("docs/new.md", "staged", "A"),
    git_row("parser.py", "unstaged", "M"),
    git_row("old.txt", "unstaged", "D"),
    git_row("notes.txt", "unstaged", "A", status="untracked"),
    git_row("logo.png", "unstaged", "M", kind="binary"),
    git_row("big.log", "unstaged", "M", omitted=True),
]


def test_both_groups_are_read_and_shown_with_letters_counts_and_diffs():
    app = finished(App(with_tree("long_task", tree_reply(ROWS))))
    # Read when the session opened and again after the task.
    assert len(app.client.sent("git_changes")) >= 2
    work = app.view.work
    assert work.changes and work.git.repository and work.git.branch == "main"
    data = work_data(app.view)
    session_paths = [item["path"] for item in data["changes"]]
    assert "parser.py" in session_paths
    tree = data["git"]
    assert (tree["staged"], tree["unstaged"], tree["total"]) == (2, 5, 7)
    keys = [item["key"] for item in tree["files"]]
    assert keys[:3] == ["git:staged:parser.py", "git:staged:docs/new.md", "git:unstaged:parser.py"]
    letters = {(item["path"], item["area"]): item["letter"] for item in tree["files"]}
    assert letters[("old.txt", "unstaged")] == "D" and letters[("docs/new.md", "staged")] == "A"
    # The session's first file is selected; a git row is selected by its key.
    assert data["selected"] == session_paths[0]
    app.controller.select_change("git:unstaged:old.txt")
    data = work_data(app.view)
    assert data["selected_path"] == "old.txt"
    rows = data["diff"][0]["rows"]
    assert [row["text"] for row in rows if row["kind"] in {"added", "removed"}] == ["old", "new"]
    # A binary file is listed without contents and says why.
    app.controller.select_change("git:unstaged:logo.png")
    data = work_data(app.view)
    assert data["diff"] == [] and data["diff_note"] == "Binary file: not shown."
    assert next(item for item in tree["files"] if item["path"] == "logo.png")["kind"] == "binary"


def test_a_diff_left_out_of_the_list_is_read_alone_when_selected():
    alone = ("big.log", git_row("big.log", "unstaged", "M"))
    app = finished(App(with_tree("long_task", tree_reply(ROWS), alone=alone)))
    app.controller.select_change("git:unstaged:big.log")
    app.loop.run()
    assert {"path": "big.log"} in app.client.sent("git_changes")
    data = work_data(app.view)
    assert data["selected_path"] == "big.log" and data["diff"]
    assert next(item for item in app.view.work.git.files if item.path == "big.log").omitted is False
    app.controller.refresh_work()
    app.loop.run()
    refreshed = work_data(app.view)
    assert refreshed["selected_path"] == "big.log" and refreshed["diff"]


def test_read_again_reads_the_working_tree_too():
    app = finished(App(with_tree("long_task", tree_reply(ROWS))))
    before = len(app.client.sent("git_changes"))
    app.controller.refresh_work()
    app.loop.run()
    assert len(app.client.sent("git_changes")) == before + 1


def test_outside_a_git_repository_the_working_tree_group_is_absent():
    app = finished(App(with_tree("long_task", {"repository": False, "files": []})))
    assert app.client.sent("git_changes")
    assert work_data(app.view)["git"] is None and not app.view.work.git.repository


def test_an_older_runtime_without_the_method_shows_no_group():
    steps = recording("long_task")
    steps.append(
        {
            "request": {"method": "git_changes", "params": {}},
            "packets": [
                {"id": "$self", "error": {"code": "method_not_found", "message": "Unknown"}}
            ],
        }
    )
    app = finished(App(steps))
    assert work_data(app.view)["git"] is None


def test_no_two_rows_share_a_key_whatever_their_files_are_named():
    names = ["a.txt", "git:staged:a.txt", "git:unstaged:a.txt", "session:a.txt"]
    names += ["session:git:staged:a.txt", "session:session:a.txt"]
    areas = ("", "staged", "unstaged")
    keys = [ChangedFile(path=name, area=area).key for name in names for area in areas]
    assert len(set(keys)) == len(keys) == 18
    # An ordinary name keeps its keys: the path, and git:<area>:<path>.
    assert keys[:3] == ["a.txt", "git:staged:a.txt", "git:unstaged:a.txt"]


def git(folder, *arguments):
    subprocess.run(
        ["git", "-c", "user.email=test@example.invalid", "-c", "user.name=Test", *arguments],
        cwd=folder,
        check=True,
        capture_output=True,
        env={
            "PATH": "/usr/bin:/bin:/usr/local/bin:/opt/homebrew/bin",
            "HOME": str(folder),
            "GIT_CONFIG_NOSYSTEM": "1",
        },
    )


def shown_lines(data):
    """The selected diff's removed and added lines, as the panel shows them."""
    rows = [row for file in data["diff"] for row in file["rows"]]
    return [row["text"] for row in rows if row["kind"] in {"added", "removed"}]


def test_a_session_file_named_like_a_staged_row_keeps_each_row_its_own_diff(tmp_path):
    """A file may be named git:staged:other.txt. The session's edit of it and the
    staged change to other.txt are two rows: each selects its own diff, after a
    refresh, the panel closing and the saved session opening again. The controller
    runs against the real runtime, a real repository and a scripted model."""
    home, project = tmp_path / "home", tmp_path / "project"
    home.mkdir()
    project.mkdir()
    project = project.resolve()
    named = "git:staged:other.txt"
    (project / "other.txt").write_text("staged before\n")
    (project / named).write_text("session before\n")
    git(project, "init", "-q", "-b", "main")
    git(project, "add", "-A")
    git(project, "commit", "-q", "-m", "start")
    (project / "other.txt").write_text("staged after\n")
    git(project, "add", "other.txt")
    edit = {"path": named, "old": "session before\n", "new": "session after\n"}
    replies = [
        chat_chunks(calls=[("read", json.dumps({"path": named}))]),
        chat_chunks(calls=[("edit", json.dumps(edit))]),
        chat_chunks(text="Done."),
    ]
    routes = {
        ("POST", "/v1/chat/completions"): lambda _seen: (
            200,
            replies.pop(0) if replies else chat_chunks(text="Nothing more."),
        ),
        ("GET", "/v1/models"): lambda _seen: (200, {"object": "list", "data": []}),
    }
    staged_lines = ["staged before", "staged after"]
    session_lines = ["session before", "session after"]
    with served_in_thread(routes) as (server,):
        app = Live(home, project, server.url + "/v1")
        controller, view = app.controller, app.view
        try:
            view.draft = f"Change {named}"
            assert controller.submit()
            assert app.until(lambda: controller.approval is not None)
            assert controller.answer(controller.approval, "once")
            assert app.until(lambda: not controller.task_running)
            assert (project / named).read_text() == "session after\n"

            def read(action):
                action()
                assert app.until(lambda: controller.ready and not controller.pending)
                work = view.work
                session = next(item for item in work.changes if item.path == named)
                staged = next(
                    item
                    for item in work.git.files
                    if (item.area, item.path) == ("staged", "other.txt")
                )
                return session, staged

            def select(key):
                controller.select_change(key)
                data = work_data(view)
                return data["selected_path"], shown_lines(data)

            session, staged = read(lambda: controller.open_work("changes"))
            # The session's file is selected first; the staged row shows its own diff.
            assert view.work.selected == session.key
            assert select(staged.key) == ("other.txt", staged_lines)
            assert session.key != staged.key
            read(controller.refresh_work)
            controller.close_work()
            read(lambda: controller.open_work("changes"))
            assert view.work.selected == staged.key
            assert select(staged.key) == ("other.txt", staged_lines)
            assert select(session.key) == (named, session_lines)
            read(controller.refresh_work)
            assert view.work.selected == session.key
            # The saved session again: its file comes back from the journal, same key.
            controller.resume(controller.session_id)
            assert app.until(lambda: controller.ready and not controller.pending)
            again = read(lambda: controller.open_work("changes"))
            assert [item.key for item in again] == [session.key, staged.key]
            assert view.work.selected == session.key
            assert select(staged.key) == ("other.txt", staged_lines)
            # The page gets one key for each row.
            data = work_data(view)
            keys = [row["key"] for row in (*data["changes"], *data["git"]["files"])]
            assert len(keys) == len(set(keys)) == 3
        finally:
            assert None not in app.close(), "a runtime child process was left running"


def test_a_failed_reading_says_so_in_the_group():
    steps = recording("long_task")
    steps.append(
        {
            "request": {"method": "git_changes", "params": {}},
            "packets": [
                {
                    "id": "$self",
                    "error": {"code": "git_timeout", "message": "git did not answer in time"},
                }
            ],
        }
    )
    app = finished(App(steps))
    tree = work_data(app.view)["git"]
    assert tree is not None and "git did not answer in time" in tree["failed"]


def test_failed_single_diff_read_leaves_the_list_and_a_retry_message():
    steps = with_tree("long_task", tree_reply(ROWS))
    # Match the path before the recording's generic git_changes response.
    steps.insert(
        0,
        {
            "request": {"method": "git_changes", "params": {"path": "big.log"}},
            "packets": [{"id": "$self", "error": {"code": "git_timeout", "message": "timeout"}}],
        },
    )
    app = finished(App(steps))
    app.controller.select_change("git:unstaged:big.log")
    app.loop.run()
    data = work_data(app.view)
    assert "Refresh to retry" in data["diff_note"]
    assert len(data["git"]["files"]) == len(ROWS)


def test_second_diff_is_still_read_if_first_diff_fails():
    rows = [*ROWS, git_row("later.log", "unstaged", "M", omitted=True)]
    app = finished(App(with_tree("long_task", tree_reply(rows))))
    app.client.silent = True
    app.client.steps.clear()
    app.controller.select_change("git:unstaged:big.log")
    number = app.client.requests[-1][0]
    app.controller.select_change("git:unstaged:later.log")
    assert app.client.sent("git_changes")[-1] == {"path": "big.log"}
    app.client.receive({"id": number, "error": {"code": "git_timeout", "message": "timeout"}})
    app.loop.run()
    assert app.client.sent("git_changes")[-1] == {"path": "later.log"}
    app.client.receive(
        {
            "id": app.client.requests[-1][0],
            "result": tree_reply([git_row("later.log", "unstaged", "M")]),
        }
    )
    app.loop.run()
    assert work_data(app.view)["selected_path"] == "later.log"
    assert work_data(app.view)["diff"]


@pytest.mark.parametrize(
    "reply",
    [
        {"error": {"code": "busy", "message": "old error"}},
        {"result": {"view": "changes", "data": {"files": []}}},
    ],
)
def test_late_changes_read_cannot_hide_background_commands_or_stop_their_spinner(reply):
    app = App("edit_approved")
    app.start()
    app.client.silent = True
    app.client.steps.clear()
    app.controller.open_work("changes")
    read = next(
        n for n, m, p in reversed(app.client.requests) if m == "inspect" and p["view"] == "changes"
    )
    app.controller.open_work("jobs")
    assert app.view.work.loading
    app.client.receive({"id": read, **reply})
    app.loop.run()
    assert app.view.work.loading and not app.view.work.failed


def test_staging_during_a_lazy_diff_read_keeps_the_file_selected_and_updates_counts():
    alone = ("big.log", git_row("big.log", "staged", "M"))
    app = finished(App(with_tree("long_task", tree_reply(ROWS), alone=alone)))
    app.controller.select_change("git:unstaged:big.log")
    app.loop.run()
    tree = app.view.work.git
    assert app.view.work.selected == "git:staged:big.log"
    assert work_data(app.view)["diff"]
    assert [row.area for row in tree.files if row.path == "big.log"] == ["staged"]
    assert tree.total == len(ROWS)
    assert tree.staged == tree_reply(ROWS)["staged"] + 1
    assert tree.unstaged == tree_reply(ROWS)["unstaged"] - 1


@pytest.mark.parametrize("page", ["plan", "changes"])
def test_disconnection_ends_the_pending_inspection_in_the_panel(page):
    app = App("edit_approved")
    app.start()
    app.client.silent = True
    app.client.steps.clear()
    app.controller.open_work(page)
    assert app.view.work.loading
    app.client.stop()
    app.loop.run()
    assert not app.view.work.loading and app.view.work.message == "Not connected."


def test_disconnection_replaces_the_pending_diff_and_offline_selections_with_a_note():
    rows = [*ROWS, git_row("other.log", "unstaged", "M", omitted=True)]
    app = finished(App(with_tree("long_task", tree_reply(rows))))
    app.client.silent = True
    app.client.steps.clear()
    app.controller.select_change("git:unstaged:big.log")
    assert work_data(app.view)["diff_note"] == "Reading this diff…"
    app.client.stop()
    app.loop.run()
    assert "Could not read" in work_data(app.view)["diff_note"]
    app.controller.select_change("git:unstaged:other.log")
    assert "Could not read" in work_data(app.view)["diff_note"]
    app.controller.select_change("git:staged:parser.py")
    assert work_data(app.view)["diff"]


@pytest.mark.parametrize("page", ["plan", "changes", "jobs"])
def test_a_panel_request_that_cannot_be_sent_reports_a_retryable_failure(page, monkeypatch):
    app = App("edit_approved")
    app.start()

    def broken(method, params=None):
        raise OSError("transport unavailable")

    monkeypatch.setattr(app.client, "request", broken)
    app.controller.open_work(page)
    assert not app.view.work.loading
    assert app.view.work.failed


def test_a_failed_plan_read_gives_changes_priority_over_background_inspections():
    app = finished(App(with_tree("long_task", tree_reply(ROWS))))
    app.client.silent = True
    app.client.steps.clear()
    app.controller.open_work("plan")
    number = app.client.requests[-1][0]
    app.controller._peek("git")
    app.controller.open_work("changes")
    app.client.receive({"id": number, "error": {"code": "busy", "message": "Old read"}})
    app.loop.run()
    assert app.client.requests[-1][1:] == ("inspect", {"view": "changes"})
    assert app.view.work.loading and not app.view.work.failed


def test_busy_git_retries_with_backoff_then_allows_manual_refresh():
    app = finished(App(with_tree("long_task", tree_reply(ROWS))))
    app.client.silent = True
    app.client.steps.clear()
    app.controller._peek("git")

    def busy():
        number, method, params = app.client.requests[-1]
        assert method == "git_changes" and not params
        app.client.receive(
            {"id": number, "error": {"code": "busy", "message": "Inspection in progress"}}
        )
        app.loop.run()

    count = len(app.client.sent("git_changes"))
    busy()
    assert len(app.client.sent("git_changes")) == count
    app.loop.advance(1)
    assert len(app.client.sent("git_changes")) == count + 1
    for retry, delay in enumerate((1, 2), 2):
        busy()
        app.loop.advance(delay)
        assert len(app.client.sent("git_changes")) == count + retry
    busy()
    app.loop.advance(60)
    assert len(app.client.sent("git_changes")) == count + 3
    assert "Inspection in progress" in app.view.work.git.failed
    app.controller._peek("git")
    app.client.receive({"id": app.client.requests[-1][0], "result": tree_reply(ROWS)})
    app.loop.run()
    assert not app.view.work.git.failed


def test_unsent_working_tree_request_explains_the_failure(monkeypatch):
    app = App("edit_approved")
    app.start()

    def broken(method, params=None):
        raise RuntimeError("transport unavailable")

    monkeypatch.setattr(app.client, "request", broken)
    app.controller._peek("git")
    assert "could not read" in app.view.work.git.failed


def test_new_git_read_supersedes_scheduled_retry():
    app = finished(App(with_tree("long_task", tree_reply(ROWS))))
    app.client.silent = True
    app.client.steps.clear()
    app.controller._peek("git")
    app.client.receive({"id": app.client.requests[-1][0], "error": {"code": "busy"}})
    app.loop.run()
    app.controller._peek("git")
    number = app.client.requests[-1][0]
    app.client.receive({"id": number, "result": tree_reply(ROWS)})
    app.loop.run()
    app.loop.advance(60)
    assert app.client.requests[-1][0] == number


def test_git_diff_requests_the_exact_path_even_when_displayed_with_escapes():
    path = "a\tb.txt"
    other = r"a\tb.txt"
    rows = [git_row(name, "unstaged", "M", omitted=True) for name in (path, other)]
    alone = (path, git_row(path, "unstaged", "M"))
    app = finished(App(with_tree("long_task", tree_reply(rows), alone=alone)))
    first, second = app.view.work.git.files
    assert first.key != second.key and first.path != second.path
    assert "\t" not in first.path
    app.controller.select_change(first.key)
    app.loop.run()
    assert {"path": path} in app.client.sent("git_changes")
    first, second = app.view.work.git.files
    assert first.diff and not first.omitted and second.omitted
