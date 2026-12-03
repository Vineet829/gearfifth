"""Review saved Git trees after their original workspace and links are gone."""

import os
import shutil
import subprocess
import sys
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest

from gearfifth import timeline_files
from gearfifth.timeline_files import TimelineFiles


def archive(tmp_path):
    work = tmp_path / "project"
    work.mkdir()
    return work, TimelineFiles(tmp_path / "private", work)


def stored_state(files):
    return {
        p.relative_to(files.store): (p.stat().st_size, p.stat().st_mtime_ns)
        for p in files.store.rglob("*")
        if p.is_file()
    }


def test_saved_contents_modes_and_replacements_are_inspectable_without_a_checkout(
    tmp_path, monkeypatch
):
    work, files = archive(tmp_path)
    unusual = os.fsdecode(b"p61\xff\nq") if sys.platform.startswith("linux") else "p61µ\nq"
    (work / "stable/sub").mkdir(parents=True)
    (work / "stable/sub/large").write_text("unchanged\n" * 2000)
    (work / "folder").mkdir(mode=0o700)
    (work / "script").write_text("run")
    (work / "script").chmod(0o751)
    (work / "executable").write_text("standard mode")
    (work / "executable").chmod(0o644)
    (work / "replace").write_text("file becomes a directory")
    (work / "removed/sub").mkdir(parents=True)
    (work / "removed/sub/deep").write_text("last line")
    (work / "link").symlink_to(tmp_path / "target")
    (work / "old-dir").mkdir()
    (work / "old-dir/leaf").write_text("removed")
    (work / unusual).write_bytes(b"common\nold\nend\n")
    (work / ".gitattributes").write_text("* diff=untrusted filter=untrusted\n")
    (work / "m").write_text("named like a directory mode marker")
    work.chmod(0o755)
    first = files.capture(None)
    with timeline_files._Objects(files) as obj:
        _, children, _ = timeline_files._tree(obj.read(first, b"tree"))
        stable = children["stable"][1]
    work.chmod(0o750)
    (work / "folder").chmod(0o711)
    (work / "script").chmod(0o741)
    (work / "executable").chmod(0o755)
    (work / "replace").unlink()
    (work / "replace").mkdir()
    (work / "replace/new file").write_text("new\n")
    (work / "empty").mkdir()
    (work / "added-empty-file").touch()
    shutil.rmtree(work / "removed")
    shutil.rmtree(work / "old-dir")
    (work / "old-dir").symlink_to(tmp_path, target_is_directory=True)
    (work / "link").unlink()
    (work / "link").symlink_to(tmp_path / "different")
    (work / unusual).write_bytes(b"common\nnew\nend\n")
    (work / "m").unlink()
    second = files.capture(first)
    shutil.rmtree(work)
    files._git("config", "diff.external", "false")
    files._git("config", "diff.untrusted.textconv", "false")
    (files.repo / "info").mkdir(exist_ok=True)
    (files.repo / "info/attributes").write_text("* diff=untrusted\n")
    before = stored_state(files)

    observed = []
    read = timeline_files._Objects.read

    def observing(self, oid, *args, **kwargs):
        observed.append(oid)
        return read(self, oid, *args, **kwargs)

    monkeypatch.setattr(timeline_files._Objects, "read", observing)
    changes = files.changed_paths(first, second)
    assert stable not in observed
    expected = {
        ".": "mode changed",
        "added-empty-file": "added",
        "empty": "added",
        "executable": "mode changed",
        "folder": "mode changed",
        "link": "modified",
        "m": "deleted",
        "old-dir": "type changed",
        "old-dir/leaf": "deleted",
        unusual: "modified",
        "removed/sub/deep": "deleted",
        "replace": "type changed",
        "replace/new file": "added",
        "script": "mode changed",
    }
    assert changes == [
        {"path": name, "status": status} for name, status in sorted(expected.items())
    ]
    previews = {r["path"]: files.file_diff(first, second, r["path"]) for r in changes}
    for path, preview in previews.items():
        assert preview["path"] == path and preview["status"] == expected[path]
        assert isinstance(preview["lines"], tuple) and isinstance(preview["notice"], str)
        assert preview["lines"] or preview["notice"]
        assert all(line.startswith(("+", "-", " ", "@@")) for line in preview["lines"])
    assert previews[unusual]["lines"] == ("@@ -1,3 +1,3 @@", " common", "-old", "+new", " end")
    assert previews["replace/new file"]["lines"] == ("@@ -0,0 +1 @@", "+new")
    assert previews["removed/sub/deep"]["lines"] == ("@@ -1 +0,0 @@", "-last line")
    assert "final newline" in previews["removed/sub/deep"]["notice"]
    assert "0751 to 0741" in previews["script"]["notice"]
    assert "0644 to 0755" in previews["executable"]["notice"]
    assert "0700 to 0711" in previews["folder"]["notice"]
    assert "0755 to 0750" in previews["."]["notice"]
    assert previews["link"]["notice"] == "Symbolic link target changed."
    assert previews["empty"]["notice"] == "Directory added."
    assert previews["added-empty-file"]["notice"] == "Empty file added."
    assert "directory to symbolic link" in previews["old-dir"]["notice"]
    assert "file to directory" in previews["replace"]["notice"]
    assert stored_state(files) == before and not work.exists()
    assert files.changed_paths(second, second) == []
    assert files.file_diff(second, first, unusual)["lines"] == (
        "@@ -1,3 +1,3 @@",
        " common",
        "-new",
        "+old",
        " end",
    )
    with pytest.raises(ValueError, match="no entry change"):
        files.file_diff(first, second, "stable/sub/large")
    for bad in ("", "/etc/passwd", "../outside", "old-dir/../link", "a//b", "a/./b", "name\0x"):
        with pytest.raises(ValueError, match="relative"):
            files.file_diff(first, second, bad)
    with pytest.raises(OSError):
        files.changed_paths(first, "0" * 40)


def test_binary_large_text_truncation_private_values_and_diff_time_limit(tmp_path, monkeypatch):
    work, files = archive(tmp_path)
    for name in ("huge", "binary", "invalid", "many", "long", "secret", "newline"):
        (work / name).write_text("before\n")
    first = files.capture(None)
    (work / "huge").write_bytes(b"x" * (256 * 1024 + 1))
    (work / "binary").write_bytes(b"\0saved bytes")
    (work / "invalid").write_bytes(b"\xfe\xff")
    (work / "many").write_text("insert\n" * 7000)
    (work / "long").write_text(("ç" * 3000 + "\n") * 40)
    (work / "secret").write_text("simulated-sensitive-value\x1b[31m\r\n")
    (work / "newline").write_bytes(b"before")
    second = files.capture(first)
    (work / "huge").write_text("the live file is small now")
    (work / "many").write_text("the live version is different")
    from gearfifth.providers import common

    monkeypatch.setattr(common, "_hidden", ("simulated-sensitive-value",))
    with timeline_files._Objects(files) as obj:
        huge = timeline_files._tree(obj.read(second, b"tree"))[1]["huge"][1]
    read = timeline_files._Objects.read

    def bounded(self, oid, *args, **kwargs):
        assert oid != huge, "oversized blobs must be rejected before requesting their bodies"
        return read(self, oid, *args, **kwargs)

    monkeypatch.setattr(timeline_files._Objects, "read", bounded)
    for name, text in (("huge", "256 KiB"), ("binary", "Binary"), ("invalid", "UTF-8")):
        result = files.file_diff(first, second, name)
        assert result["lines"] == () and text in result["notice"]
    for name in ("many", "long"):
        result = files.file_diff(first, second, name)
        assert "shortened" in result["notice"] and len(result["lines"]) <= 240
        assert len("\n".join(result["lines"]).encode()) <= 32 * 1024
        assert max(map(len, result["lines"])) <= 2048
    safe = "\n".join(files.file_diff(first, second, "secret")["lines"])
    assert "simulated-sensitive-value" not in safe and "<redacted>" in safe and "\x1b" not in safe
    diff = files.file_diff(first, second, "newline")
    assert "final newline" in diff["notice"] and diff["lines"][-2:] == ("-before", "+before")
    call = files._git

    def delayed(*args, **kwargs):
        if "diff" in args:
            assert "--no-ext-diff" in args and "--no-textconv" in args and kwargs["timeout"] > 0
            raise subprocess.TimeoutExpired("git diff", kwargs["timeout"])
        return call(*args, **kwargs)

    monkeypatch.setattr(files, "_git", delayed)
    timed = files.file_diff(first, second, "newline")
    assert not timed["lines"] and "time limit" in timed["notice"]


def test_credential_paths_and_home_keychains_stay_private_but_project_names_remain_viewable(
    tmp_path, monkeypatch
):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    user_keys = home / "Library/Keychains/example"
    user_keys.parent.mkdir(parents=True)
    user_keys.write_text("private")
    (home / ".config/gh").mkdir(parents=True)
    credential = home / ".config/gh/hosts.yml"
    credential.write_text("secret")
    project = home / "project"
    source = project / "Library/Keychains/sample"
    source.parent.mkdir(parents=True)
    source.write_text("normal source")
    broad = TimelineFiles(tmp_path / "home-store", home)
    narrow = TimelineFiles(tmp_path / "project-store", project)
    h1, p1 = broad.capture(None), narrow.capture(None)
    user_keys.write_text("another private value")
    credential.write_text("another secret")
    source.write_text("changed project source")
    h2, p2 = broad.capture(h1), narrow.capture(p1)
    assert broad.changed_paths(h1, h2) == [
        {"path": "project/Library/Keychains/sample", "status": "modified"}
    ]
    for hidden in ("Library/Keychains/example", ".config/gh/hosts.yml"):
        with pytest.raises(PermissionError):
            broad.file_diff(h1, h2, hidden)
    assert narrow.changed_paths(p1, p2) == [
        {"path": "Library/Keychains/sample", "status": "modified"}
    ]
    assert (
        "+changed project source" in narrow.file_diff(p1, p2, "Library/Keychains/sample")["lines"]
    )


def test_active_preview_keeps_both_pins_while_another_worker_prunes(tmp_path, monkeypatch):
    work, files = archive(tmp_path)
    path = work / "example"
    path.write_text("before")
    old = files.capture(None)
    path.write_text("after")
    new = files.capture(old)
    reading, release, pruning, complete = (threading.Event() for _ in range(4))
    read = timeline_files._Objects.read

    def paused(self, oid, *args, **kwargs):
        if oid == old:
            reading.set()
            assert release.wait(5)
        return read(self, oid, *args, **kwargs)

    def prune():
        pruning.set()
        files.prune_unused([new])
        complete.set()

    monkeypatch.setattr(timeline_files._Objects, "read", paused)
    with ThreadPoolExecutor(2) as workers:
        review = workers.submit(files.file_diff, old, new, "example")
        try:
            assert reading.wait(5)
            garbage = workers.submit(prune)
            assert pruning.wait(5) and not complete.wait(0.05)
        finally:
            release.set()
        assert "+after" in review.result(timeout=5)["lines"]
        garbage.result(timeout=5)
    with pytest.raises(OSError):
        files.file_diff(old, new, "example")
