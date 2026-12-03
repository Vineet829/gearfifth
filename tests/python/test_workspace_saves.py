"""Saved workspace states: what a save holds, what it leaves out, and its bounds."""

import json
import os
import stat
import subprocess
import time

import pytest

from gearfifth.core.workspace_saves import SaveStopped, WorkspaceSaves, state_of


def git(folder, *arguments, home):
    env = {
        "PATH": os.environ["PATH"],
        "HOME": str(home),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
    }
    subprocess.run(
        ["git", *arguments],
        cwd=folder,
        env=env,
        check=True,
        capture_output=True,
    )


def settle(*paths):
    """Give files times in the past, as files untouched for a while have."""
    old = time.time_ns() - 60 * 10**9
    for path in paths:
        os.utime(path, ns=(old, old), follow_symlinks=False)


@pytest.fixture
def project(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    work = tmp_path / "project"
    work.mkdir()
    (work / "notes.txt").write_text("notes\n")
    (work / "run.sh").write_text("echo run\n")
    (work / "run.sh").chmod(0o755)
    (work / "secret.key").write_text("not saved\n")
    (work / ".env").write_text("TOKEN=not saved\n")
    (work / ".gitignore").write_text("build/\n*.log\n")
    (work / "build").mkdir()
    (work / "build" / "out.o").write_bytes(b"\0" * 10)
    (work / "app.log").write_text("log\n")
    (work / "docs").mkdir()
    (work / "docs" / "guide.md").write_text("guide\n")
    os.symlink("notes.txt", work / "link")
    git(work, "init", "-q", home=home)
    git(work, "add", "notes.txt", "run.sh", ".gitignore", home=home)
    nested = work / "vendor"
    nested.mkdir()
    (nested / ".gitignore").write_text("cache/\n")
    (nested / "cache").mkdir()
    (nested / "cache" / "big.bin").write_bytes(b"x" * 100)
    (nested / "lib.py").write_text("lib\n")
    git(nested, "init", "-q", home=home)
    return work, tmp_path / "state" / "s.checkpoints" / "workspace", home


def snapshot(folder):
    """Bytes and modification times of every file under folder."""
    result = {}
    for root, _, files in os.walk(folder):
        for name in files:
            path = os.path.join(root, name)
            info = os.lstat(path)
            with open(path, "rb") as stream:
                result[path] = (stream.read(), info.st_mtime_ns, info.st_mode)
    return result


def test_a_save_leaves_out_git_data_ignored_and_protected_files(project, monkeypatch):
    work, folder, home = project
    # The user's own git settings and variables must not change what is saved.
    (home / ".gitconfig").write_text(f"[core]\n\texcludesFile = {home / 'ignore'}\n")
    (home / "ignore").write_text("*.txt\n")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("GIT_DIR", str(work / ".git"))
    before = snapshot(work / ".git")
    saves = WorkspaceSaves(folder, work)
    saves.save("before", "c1")
    assert set(saves.cache) == {
        "notes.txt",
        "run.sh",
        ".gitignore",
        "docs",
        "docs/guide.md",
        "link",
        "vendor",
        "vendor/.gitignore",
        "vendor/lib.py",
    }
    assert saves.cache["run.sh"][1] == 0o755
    assert saves.cache["link"] == ("l", "notes.txt")
    assert snapshot(work / ".git") == before
    # Every saved folder is private to the user, and every saved file too.
    for root, folders, files in os.walk(folder):
        assert stat.S_IMODE(os.stat(root).st_mode) == 0o700
        for name in files:
            assert stat.S_IMODE(os.stat(os.path.join(root, name)).st_mode) == 0o600
    assert not any(name.endswith(".tmp") for name in os.listdir(folder))


def test_later_saves_record_only_what_changed_and_keep_earlier_states(project):
    work, folder, _ = project
    saves = WorkspaceSaves(folder, work)
    first = saves.save("before", "c1")
    (work / "notes.txt").write_text("changed\n")
    (work / "docs" / "guide.md").unlink()
    (work / "docs" / "new.md").write_text("new\n")
    (work / "run.sh").chmod(0o700)
    second = saves.save("after", "c1")
    assert saves.changed_between(first, second) == {
        "notes.txt",
        "docs/guide.md",
        "docs/new.md",
        "run.sh",
    }
    assert state_of(saves.state_at(first, "docs/new.md")) is None
    assert state_of(saves.state_at(second, "docs/guide.md")) is None
    old = saves.state_at(first, "notes.txt")
    assert saves.read_blob(old[2]) == b"notes\n"
    assert saves.state_at(second, "run.sh")[1] == 0o700
    # A second store reads the same history back from the private log.
    again = WorkspaceSaves(folder, work)
    again.load()
    assert again.state_at(first, "notes.txt") == old
    assert again.changed_between(first, second) == saves.changed_between(first, second)


def test_the_write_tools_temporary_file_is_never_saved(project):
    """The write tool keeps a file's new content in a temporary file beside it until
    it renames it into place. A save that scans the workspace meanwhile, such as a
    command's save after it ran, leaves that file out, so /undo never lists it as a
    file it put back."""
    from gearfifth.tools.filesystem import TEMPORARY

    work, folder, _ = project
    saves = WorkspaceSaves(folder, work)
    first = saves.save("before", "c1")
    for place in (work, work / "docs"):
        name = ".gearfifth-write-" + "a1" * 16
        assert TEMPORARY.fullmatch(name)
        (place / name).write_text("new content on its way\n")
    second = saves.save("after", "c1")
    assert saves.changed_between(first, second) == set()
    assert not any(".gearfifth-write-" in path for path in saves.cache)


def test_unchanged_files_are_not_read_or_stored_again(project):
    work, folder, _ = project
    settle(*(work / name for name in ("notes.txt", "run.sh", ".gitignore")))
    settle(work / "docs" / "guide.md", work / "vendor" / "lib.py", work / "vendor" / ".gitignore")
    saves = WorkspaceSaves(folder, work)
    saves.save("before", "c1")
    packs = sorted(name for name in os.listdir(folder) if name.endswith(".pack"))
    used = saves.used
    number = saves.save("after", "c1")
    assert saves.saves[number]["changed"] == []
    assert sorted(name for name in os.listdir(folder) if name.endswith(".pack")) == packs
    # Only the new log line was added; no content was stored again.
    assert saves.used - used < 400


PROJECT_FOLDER = "Start Gear Fifth in your project's folder instead."
GITIGNORE = (
    "List large generated folders in .gitignore, or start Gear Fifth in your project's folder."
)


def test_saves_stop_at_their_limits_without_leaving_partial_state(project):
    work, folder, _ = project
    (work / "large.bin").write_bytes(os.urandom(4096))
    small = WorkspaceSaves(folder, work, max_bytes=1024)
    with pytest.raises(SaveStopped) as stopped:
        small.save("before", "c1")
    # The first copy of the folder does not fit: the folder itself is too big.
    assert stopped.value.lasting
    assert stopped.value.message == "this folder is too big to keep a copy of (more than 1 KiB)"
    assert stopped.value.advice == PROJECT_FOLDER
    assert not any(name.endswith(".pack") for name in os.listdir(folder))
    assert not (folder / "log.jsonl").exists()
    # Saving stays off for the session: the next save stops at once with the same reason.
    with pytest.raises(SaveStopped, match="too big") as again:
        small.save("before", "c2")
    assert again.value.advice == PROJECT_FOLDER
    crowded = WorkspaceSaves(folder, work, max_entries=3)
    with pytest.raises(SaveStopped) as stopped:
        crowded.save("before", "c1")
    assert stopped.value.message == (
        "this folder has more than 3 files and folders that .gitignore does not list"
    )
    assert stopped.value.advice == GITIGNORE
    slow = WorkspaceSaves(folder, work, seconds=0)
    with pytest.raises(SaveStopped) as stopped:
        slow.save("before", "c1")
    assert stopped.value.message == "copying this folder took longer than 0 seconds"
    assert stopped.value.advice == GITIGNORE


def test_copies_that_add_up_over_the_session_say_so_and_that_a_new_session_starts_fresh(
    project,
):
    work, folder, _ = project
    (work / "small.txt").write_text("small\n")
    saves = WorkspaceSaves(folder, work, max_bytes=4096)
    saves.save("before", "c1")
    (work / "grown.bin").write_bytes(os.urandom(4096))
    with pytest.raises(SaveStopped) as stopped:
        saves.save("after", "c1")
    assert stopped.value.lasting
    assert stopped.value.message == "the copies kept for undo in this session reached 4 KiB"
    assert stopped.value.advice == "A new session starts with none."


def test_an_unfinished_log_line_is_dropped_and_a_damaged_log_turns_saving_off(project):
    work, folder, _ = project
    saves = WorkspaceSaves(folder, work)
    saves.save("before", "c1")
    log = folder / "log.jsonl"
    complete = log.read_bytes()
    with open(log, "ab") as stream:
        stream.write(b'{"n": 2, "kind"')
    (folder / "2.pack").write_bytes(b"left over")
    again = WorkspaceSaves(folder, work)
    again.load()
    assert again.last == 1 and not again.off
    assert log.read_bytes() == complete
    assert not (folder / "2.pack").exists()
    log.write_bytes(complete + json.dumps({"n": 7}).encode() + b"\n")
    damaged = WorkspaceSaves(folder, work)
    with pytest.raises(SaveStopped, match="damaged"):
        damaged.save("before", "c2")
