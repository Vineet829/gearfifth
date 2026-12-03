"""The review pane's two groups: "This session" (Gear Fifth's own changes, from
``inspect changes``) and "Working tree" (what git reports, from ``git_changes``),
read after the app opens, after each task and on Read again."""

import json
import subprocess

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
