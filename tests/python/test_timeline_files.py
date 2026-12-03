import concurrent.futures
import os
import shutil
import stat
import subprocess
import sys
import threading

import pytest

from gearfifth import timeline_files
from gearfifth.timeline_files import TimelineFiles


def workspace(tmp_path):
    work = tmp_path / "project"
    work.mkdir()
    return work, TimelineFiles(tmp_path / "private", work)


def test_restores_file_directory_modes_links_and_unusual_names_from_git(tmp_path):
    work, files = workspace(tmp_path)
    (work / "empty").mkdir(mode=0o751)
    (work / "run script").write_bytes(b"line\r\n\x00")
    (work / "run script").chmod(0o751)
    unusual = (
        os.fsdecode(b'unusual-\xff-"\\\n')
        if sys.platform.startswith("linux")
        else 'unusual-µ-"\\\n'
    )
    (work / unusual).write_bytes(b"unusual")
    (work / "link").symlink_to("../elsewhere")
    marker = work / ".gearfifth-write-0123456789abcdef0123456789abcdef"
    marker.write_text("partial")
    (work / ".gitattributes").write_text("* text eol=lf\n")
    root = files.capture(None)
    shutil.rmtree(work)  # The saved state alone must suffice.
    dest = tmp_path / "restored"
    files.materialize(root, dest)
    assert (dest / "run script").read_bytes() == b"line\r\n\x00"
    assert stat.S_IMODE((dest / "run script").stat().st_mode) == 0o751
    assert stat.S_IMODE((dest / "empty").stat().st_mode) == 0o751
    assert os.readlink(dest / "link") == "../elsewhere"
    assert (dest / unusual).read_text() == "unusual"
    assert not (dest / marker.name).exists()
    assert TimelineFiles(files.store, dest).capture(None) == root


def test_known_paths_share_unreported_state_and_reuse_any_root(tmp_path):
    work, files = workspace(tmp_path)
    (work / "src").mkdir()
    a, b = work / "src/a", work / "b"
    a.write_bytes(b"before")
    b.write_bytes(b"stable")
    first = files.capture(None)
    a.write_bytes(b"left")
    b.write_bytes(b"unreported")
    left = files.capture(first, [a])
    a.write_bytes(b"right")
    right = files.capture(first, ["src/a"])
    assert len({first, left, right}) == 3
    assert files.capture(left, []) == left
    a.unlink()
    deleted = files.capture(right, [a])
    for i, (root, value) in enumerate(
        ((first, b"before"), (left, b"left"), (right, b"right"), (deleted, None))
    ):
        dest = tmp_path / str(i)
        files.materialize(root, dest)
        assert (dest / "b").read_bytes() == b"stable"
        assert ((dest / "src/a").read_bytes() if (dest / "src/a").exists() else None) == value
    assert files.capture(deleted) != deleted
    with pytest.raises(ValueError):
        files.capture(first, [work / "../not-here"])
    with pytest.raises(ValueError):
        files.capture(first, [tmp_path / "other"])


def test_root_and_nested_ignore_rules_protection_and_symlink_ancestors(tmp_path):
    work, files = workspace(tmp_path)
    secrets = tmp_path / "outside"
    secrets.mkdir()
    (secrets / "file").write_bytes(b"outside-content-never-saved")
    (work / ".gitignore").write_text("build/\nouter-only\n")
    (work / "build").mkdir()
    (work / "build/output").write_text("ignored")
    for name in ("credentials.json", ".Env.local", "client.pem"):
        (work / name).write_text("protected")
    (work / ".env.example").write_text("example")
    (work / ".config/gh").mkdir(parents=True)
    (work / ".config/gh/hosts.yml").write_text("private credential")
    nested = work / "nested"
    nested.mkdir()
    subprocess.run(["git", "init", "--quiet", str(nested)], check=True)
    (nested / ".gitignore").write_text("ignore-me\n")
    (nested / "ignore-me").write_text("ignored")
    (nested / "keep").write_text("include")
    (nested / "outer-only").write_text("eligible inside the nested repository")
    (work / "link").symlink_to(secrets, target_is_directory=True)
    first = files.capture(None)
    for touched in (
        nested / "ignore-me",
        nested / "outer-only",
        work / "link/file",
        work / ".config/gh/hosts.yml",
        work / "build/output",
        work / "build/absent",
    ):
        assert files.capture(first, [touched]) == first
    (nested / ".gitignore").write_text("keep\n")
    changed = files.capture(first, [nested / ".gitignore"])
    assert changed == files.capture(None)
    (work / ".gitignore").write_text("")
    final = files.capture(changed, [work / ".gitignore"])
    assert final == files.capture(None)
    archived = tmp_path / "archived"
    files.materialize(changed, archived)
    assert set(p.name for p in (archived / "nested").iterdir()) == {
        ".gitignore",
        "ignore-me",
        "outer-only",
    }
    assert set(p.name for p in archived.iterdir()) == {
        ".gitignore",
        ".config",
        ".env.example",
        "nested",
        "link",
    }
    assert list((archived / ".config").iterdir()) == []
    assert os.readlink(archived / "link") == str(secrets)
    oid = subprocess.check_output(
        ["git", "hash-object", "--stdin"], input=b"outside-content-never-saved"
    ).strip()
    assert (
        subprocess.run(
            ["git", f"--git-dir={files.repo}", "cat-file", "-e", oid], capture_output=True
        ).returncode
        != 0
    )


def test_type_transitions_chmod_and_mode_sidecar_removal(tmp_path):
    work, files = workspace(tmp_path)
    path = work / "changed"
    path.write_text("file")
    path.chmod(0o604)
    saved = files.capture(None)
    path.unlink()
    path.mkdir(mode=0o710)
    (path / "new").write_text("new")
    saved = files.capture(saved, [path / "new"])
    assert saved == files.capture(None)
    shutil.rmtree(path)
    path.symlink_to(tmp_path, target_is_directory=True)
    saved = files.capture(saved, ["changed/arbitrary"])
    assert saved == files.capture(None)
    path.unlink()
    path.write_text("again")
    path.chmod(0o620)
    saved = files.capture(saved, [path])
    assert saved == files.capture(None)
    path.chmod(0o644)
    saved = files.capture(saved, [path])
    assert saved == files.capture(None)


def test_concurrent_store_init_capture_no_overwrite_and_partial_failure(tmp_path, monkeypatch):
    work = tmp_path / "workspace"
    work.mkdir()
    (work / "hello").write_text("world")
    barrier = threading.Barrier(6)

    def capture(_):
        barrier.wait(timeout=10)
        return TimelineFiles(tmp_path / "private", work).capture(None)

    with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
        roots = list(pool.map(capture, range(6)))
    assert len(set(roots)) == 1
    files = TimelineFiles(tmp_path / "private", work)
    dest = tmp_path / "one"

    def publish(_):
        try:
            files.materialize(roots[0], dest)
            return True
        except FileExistsError:
            return False

    with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
        assert sum(pool.map(publish, range(6))) == 1
    assert (dest / "hello").read_text() == "world"
    for existing in (tmp_path / "empty", tmp_path / "symlink"):
        if existing.name == "symlink":
            existing.symlink_to(tmp_path / "absent")
        else:
            existing.mkdir()
        with pytest.raises(FileExistsError):
            files.materialize(roots[0], existing)

    def fail(*args):
        raise OSError("publication failed")

    monkeypatch.setattr(timeline_files, "_publish_directory", fail)
    with pytest.raises(OSError, match="publication failed"):
        files.materialize(roots[0], tmp_path / "interrupted")
    assert not (tmp_path / "interrupted").exists()
    assert not list(tmp_path.glob(".gearfifth-materialize-*"))


def test_packing_pins_and_releasing_one_shared_state(tmp_path, monkeypatch):
    work, files = workspace(tmp_path)
    monkeypatch.setattr(timeline_files, "_PACK_AFTER", 3)
    path = work / "module"
    roots = []
    for i in range(7):
        path.write_text("common\n" * 500 + str(i))
        roots.append(files.capture(roots[-1] if roots else None, [path]))
    assert list((files.repo / "objects/pack").glob("*.pack"))
    files.release(roots[2])
    files.release(roots[2])
    subprocess.run(["git", f"--git-dir={files.repo}", "gc", "--quiet", "--prune=now"], check=True)
    with pytest.raises(OSError):
        files.materialize(roots[2], tmp_path / "released")
    for index in (0, 4, 6):
        dest = tmp_path / f"restored-{index}"
        files.materialize(roots[index], dest)
        assert (dest / "module").read_text().endswith(str(index))


def test_private_git_isolated_from_project_and_environment(tmp_path, monkeypatch):
    work, files = workspace(tmp_path)
    subprocess.run(["git", "init", "-q", str(work)], check=True)
    private_index = tmp_path / "redirected-index"
    for key, value in (
        ("GIT_INDEX_FILE", str(private_index)),
        ("GIT_DIR", str(work / ".git")),
        ("GIT_OBJECT_DIRECTORY", str(tmp_path / "elsewhere")),
        ("GIT_CONFIG_COUNT", "1"),
        ("GIT_CONFIG_KEY_0", "core.bare"),
        ("GIT_CONFIG_VALUE_0", "true"),
    ):
        monkeypatch.setenv(key, value)
    (work / ".gitattributes").write_text("*.txt text eol=lf\n")
    (work / "a.txt").write_bytes(b"a\r\nb\r\n")
    root = TimelineFiles(files.store, work).capture(None)
    dest = tmp_path / "copy"
    files.materialize(root, dest)
    assert (dest / "a.txt").read_bytes() == b"a\r\nb\r\n"
    assert not private_index.exists()
    assert not (work / ".git/index").exists()
    assert not (dest / ".git").exists()


def test_forks_working_files_of_a_real_repo_with_staged_and_untracked_work(tmp_path):
    work, files = workspace(tmp_path)
    env = dict(
        os.environ, GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1", GIT_OPTIONAL_LOCKS="0"
    )

    def git(*args):
        return subprocess.check_output(
            [
                "git",
                "-C",
                str(work),
                "-c",
                "core.hooksPath=/dev/null",
                "-c",
                "user.name=Timeline Test",
                "-c",
                "user.email=test@example.invalid",
                "-c",
                "commit.gpgsign=false",
                *args,
            ],
            env=env,
        )

    git("init", "--quiet", "-b", "main")
    (work / "code").write_text("committed\n")
    (work / ".gitignore").write_text("build/\n")
    git("add", ".")
    git("commit", "--quiet", "-m", "Starting point")
    git("switch", "--quiet", "-c", "feature/checkpoints")
    (work / "code").write_text("only in the index\n")
    git("add", "code")
    (work / "code").write_text("working version\n")
    (work / "notes").write_text("untracked working file\n")
    (work / "build").mkdir()
    (work / "build/output").write_text("ignored")

    def project_state():
        return (
            git("symbolic-ref", "HEAD"),
            git("for-each-ref", "--format=%(refname) %(objectname)"),
            git("status", "--porcelain=v1", "-z"),
            git("show", ":code"),
            (work / ".git/index").read_bytes(),
        )

    before = project_state()
    assert before[0] == b"refs/heads/feature/checkpoints\n"
    assert before[2] == b"MM code\0?? notes\0"
    assert before[3] == b"only in the index\n"
    checkpoint = files.capture(None)
    child = tmp_path / "fork"
    files.materialize(checkpoint, child)
    assert (child / "code").read_text() == "working version\n"
    assert (child / "notes").read_text() == "untracked working file\n"
    assert not (child / ".git").exists()
    assert not (child / "build").exists()
    (child / "code").write_text("independent approach\n")
    fork = TimelineFiles(files.store, child)
    next_point = fork.capture(checkpoint, ["code"])
    another = tmp_path / "nested"
    fork.materialize(next_point, another)
    assert (another / "code").read_text() == "independent approach\n"
    assert (work / "code").read_text() == "working version\n"
    assert project_state() == before
