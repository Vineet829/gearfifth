"""The change check reverts one unit at a time in place and always restores the file."""

import asyncio

import pytest

from gearfifth.core.tdd_changes import FileChange
from gearfifth.core.tdd_check import Backups, check_units
from gearfifth.protocol import GearFifthError

BEFORE = b"def add(a, b):\n    return a - b\n\n\ndef label():\n    return 'x'\n"
AFTER = b"def add(a, b):\n    return a + b\n\n\ndef label():\n    return 'y'\n"


@pytest.fixture
def project(tmp_path):
    source = tmp_path / "project" / "calc.py"
    source.parent.mkdir()
    source.write_bytes(AFTER)
    return source, Backups(tmp_path / "backups")


async def test_each_unit_is_reverted_alone_then_restored(project):
    source, backups = project
    change = FileChange(source, BEFORE, AFTER)
    seen = {}

    async def run(unit):
        seen[unit.label] = source.read_bytes()
        return unit.label.endswith("label")  # the test only depends on add

    results = await check_units([change], backups, run)
    assert [(unit.label, needed) for unit, needed in results] == [
        ("calc.py: add", True),
        ("calc.py: label", False),
    ]
    assert seen["calc.py: add"] == AFTER.replace(b"a + b", b"a - b")
    assert seen["calc.py: label"] == AFTER.replace(b"'y'", b"'x'")
    assert source.read_bytes() == AFTER
    assert backups.recover() == []


async def test_a_new_file_is_removed_while_its_unit_is_checked(project):
    source, backups = project
    created = source.with_name("extra.py")
    created.write_bytes(b"def extra():\n    return 1\n")
    change = FileChange(created, None, created.read_bytes())

    async def run(unit):
        return created.exists()

    assert [needed for _, needed in await check_units([change], backups, run)] == [True]
    assert created.read_bytes() == b"def extra():\n    return 1\n"


async def test_stop_during_a_run_restores_the_file(project):
    source, backups = project

    async def run(unit):
        raise asyncio.CancelledError

    with pytest.raises(asyncio.CancelledError):
        await check_units([FileChange(source, BEFORE, AFTER)], backups, run)
    assert source.read_bytes() == AFTER
    assert backups.recover() == []


async def test_a_file_edited_during_the_check_is_never_overwritten(project):
    source, backups = project

    async def run(unit):
        source.write_bytes(b"# edited by you\n")
        return False

    with pytest.raises(GearFifthError, match="changed while Gear Fifth"):
        await check_units([FileChange(source, BEFORE, AFTER)], backups, run)
    assert source.read_bytes() == b"# edited by you\n"
    (note,) = backups.recover()
    assert "kept" in note and source.name in note


async def test_a_file_changed_before_the_check_is_refused(project):
    source, backups = project
    source.write_bytes(b"# changed\n")

    async def run(unit):
        raise AssertionError("must not run")

    with pytest.raises(GearFifthError, match="changed before"):
        await check_units([FileChange(source, BEFORE, AFTER)], backups, run)
    assert source.read_bytes() == b"# changed\n"


def test_an_interrupted_check_is_repaired_on_the_next_start(project):
    source, backups = project
    change = FileChange(source, BEFORE, AFTER)
    unit = change.units[0]
    backups.save(source, AFTER, change.reverted(unit))
    source.write_bytes(change.reverted(unit))  # Gear Fifth stopped mid-check
    (note,) = backups.recover()
    assert "Restored" in note
    assert source.read_bytes() == AFTER
    assert backups.recover() == []


def test_backups_create_private_folders_and_files_under_a_permissive_umask(tmp_path):
    import os

    source = tmp_path / "project" / "calc.py"
    source.parent.mkdir()
    source.write_bytes(AFTER)
    root = tmp_path / "home" / ".gearfifth" / "tdd-check" / "scope"
    (tmp_path / "home").mkdir()
    previous = os.umask(0o022)
    try:
        record = Backups(root).save(source, AFTER, BEFORE)
    finally:
        os.umask(previous)
    for path in (root.parent.parent, root.parent, root):
        assert path.stat().st_mode & 0o777 == 0o700, path
    for path in (record, record.with_suffix(".bak")):
        assert path.stat().st_mode & 0o777 == 0o600, path


async def test_a_second_session_never_puts_a_file_back_under_a_running_check(project):
    """B7-1: another session's start finds the check's record while the check runs."""
    source, backups = project
    change = FileChange(source, BEFORE, AFTER)
    other = Backups(backups.root)  # the second session opens its own lock
    seen = {}

    async def run(unit):
        notes = other.recover()
        seen.setdefault(unit.label, (notes, source.read_bytes()))
        return False

    await check_units([change], backups, run)
    for label, (notes, during) in seen.items():
        (note,) = notes
        assert "running in another Gear Fifth session" in note and str(source) in note, label
        assert during != AFTER, label  # the undone unit stayed undone while the test ran
    assert source.read_bytes() == AFTER
    assert backups.recover() == [] and other.recover() == []


async def test_two_checks_in_one_folder_never_interleave(project):
    source, backups = project
    other = Backups(backups.root)
    started, release = asyncio.Event(), asyncio.Event()

    async def slow(unit):
        started.set()
        await release.wait()
        return False

    first = asyncio.create_task(check_units([FileChange(source, BEFORE, AFTER)], backups, slow))
    await started.wait()
    with pytest.raises(GearFifthError, match="another Gear Fifth session is running"):
        async with other.checking([source], wait=0.1):
            raise AssertionError("must not enter")
    release.set()
    await first
    async with other.checking([source], wait=0.1):
        pass
    assert source.read_bytes() == AFTER


async def test_a_backup_removed_during_the_check_gives_a_plain_reason(project):
    source, backups = project

    async def run(unit):
        for path in backups.root.glob("*.*"):
            if path.suffix in {".json", ".bak"}:
                path.unlink()
        return False

    with pytest.raises(GearFifthError) as caught:
        await check_units([FileChange(source, BEFORE, AFTER)], backups, run)
    assert caught.value.code == "tdd_check"
    assert "could not be put back" in caught.value.message
    assert "Errno" not in caught.value.message


@pytest.mark.parametrize("state", ["unreadable", "folder", "link"])
def test_a_leftover_backup_never_blocks_a_start(project, state, tmp_path):
    """B7-9: one note, no raw error, and the copy stays for the user."""
    source, backups = project
    change = FileChange(source, BEFORE, AFTER)
    record = backups.save(source, AFTER, change.reverted(change.units[0]))
    if state == "unreadable":
        source.chmod(0)
    elif state == "folder":
        source.unlink()
        source.mkdir()
    else:
        source.unlink()
        (tmp_path / "elsewhere.py").write_bytes(AFTER)
        source.symlink_to(tmp_path / "elsewhere.py")
    try:
        (note,) = backups.recover()
    finally:
        if state == "unreadable":
            source.chmod(0o600)
    assert note.startswith(f"Could not check {source} after an interrupted TDD change check (")
    assert "Errno" not in note and str(record.with_suffix(".bak")) in note
    assert record.exists() and record.with_suffix(".bak").read_bytes() == AFTER


def test_a_read_only_session_reports_a_leftover_backup_without_changing_files(project):
    """B7-15: Ask, Plan and a read-only sandbox only say what is left and how to fix it."""
    source, backups = project
    change = FileChange(source, BEFORE, AFTER)
    undone = change.reverted(change.units[0])
    record = backups.save(source, AFTER, undone)
    source.write_bytes(undone)
    (note,) = backups.recover(restore=False)
    assert "with a change undone" in note and "start Gear Fifth in Build or TDD mode" in note
    assert source.read_bytes() == undone and record.exists()
    (note,) = backups.recover()
    assert note.startswith("Restored") and source.read_bytes() == AFTER


@pytest.mark.parametrize("mode", ["plan", "build"])
def test_a_session_restores_a_leftover_backup_only_in_a_writable_mode(tmp_path, mode):
    import hashlib

    from test_core import setup

    workspace, home = tmp_path / "project", tmp_path / "home"
    workspace.mkdir()
    home.mkdir()
    source = workspace / "calc.py"
    source.write_bytes(AFTER)
    change = FileChange(source, BEFORE, AFTER)
    undone = change.reverted(change.units[0])
    scope = hashlib.sha256(str(workspace.resolve()).encode()).hexdigest()[:16]
    Backups(home / ".gearfifth" / "tdd-check" / scope).save(source.resolve(), AFTER, undone)
    source.write_bytes(undone)
    agent, _, session, _, _ = setup(tmp_path, [], mode=mode)
    try:
        (note,) = agent.tdd_recovery
        if mode == "build":
            assert note.startswith("Restored") and source.read_bytes() == AFTER
        else:
            assert "does not change files" in note and source.read_bytes() == undone
    finally:
        agent.close()
        session.close()


@pytest.mark.parametrize(
    "text",
    ["[" * 200000 + "]" * 200000, '{"path": [[["x"]]], "current": 1, "reverted": 2, "mode": "x"}'],
)
def test_a_deeply_nested_or_wrong_backup_record_is_reported_not_used(project, text):
    source, backups = project
    backups.root.mkdir(parents=True)
    record = backups.root / "0123456789abcdef.json"
    record.write_text(text)
    (note,) = backups.recover()
    assert note.startswith("An interrupted TDD change check left a damaged record at ")
    assert record.exists() and source.read_bytes() == AFTER


def _shared(tmp_path, workspace):
    return Backups(tmp_path / "home/.gearfifth/tdd-check", workspace)


@pytest.mark.parametrize("how", ["link", "parent"])
async def test_a_check_waits_for_the_same_files_reached_another_way(tmp_path, how):
    """V7-6: the lock belongs to the file, not to the text of the workspace path."""
    folder = tmp_path / "Proj"
    (folder / "pkg").mkdir(parents=True)
    target = folder / "pkg/calc.py"
    target.write_bytes(AFTER)
    if how == "link":
        (tmp_path / "alias").symlink_to(folder)
        first, second, other = folder, tmp_path / "alias", tmp_path / "alias/pkg/calc.py"
    else:
        first, second, other = folder / "pkg", folder, folder / "pkg/calc.py"
    started, release = asyncio.Event(), asyncio.Event()

    async def slow(unit):
        started.set()
        await release.wait()
        return False

    task = asyncio.create_task(
        check_units([FileChange(target, BEFORE, AFTER)], _shared(tmp_path, first), slow)
    )
    await started.wait()
    with pytest.raises(GearFifthError, match="another Gear Fifth session is running"):
        async with _shared(tmp_path, second).checking([other], wait=0.1):
            raise AssertionError("must not enter")
    (note,) = _shared(tmp_path, second).recover()
    assert "running in another Gear Fifth session" in note
    release.set()
    await task
    assert target.read_bytes() == AFTER


def test_a_leftover_is_restored_by_a_session_that_reaches_the_folder_another_way(tmp_path):
    folder = tmp_path / "Proj"
    folder.mkdir()
    (tmp_path / "alias").symlink_to(folder)
    target = folder / "calc.py"
    target.write_bytes(AFTER)
    change = FileChange(target, BEFORE, AFTER)
    undone = change.reverted(change.units[0])
    _shared(tmp_path, folder).save(target, AFTER, undone)
    target.write_bytes(undone)
    elsewhere = tmp_path / "Other"
    elsewhere.mkdir()
    assert _shared(tmp_path, elsewhere).recover() == []  # not this folder's file
    (note,) = _shared(tmp_path, tmp_path / "alias").recover()
    assert note.startswith("Restored") and target.read_bytes() == AFTER


@pytest.mark.parametrize("number", ["ENOLCK", "EOPNOTSUPP", "ENOSYS"])
async def test_where_flock_is_not_supported_a_lock_file_is_used_and_said(
    tmp_path, project, monkeypatch, number
):
    """V7-7: never a raw error number; one line says how the check is locked."""
    import errno
    import fcntl
    import os
    import types

    from gearfifth.core import tdd_check

    def refused(fd, operation):
        # What a folder without lock support answers, such as a network or FUSE one.
        code = getattr(errno, number)
        raise OSError(code, os.strerror(code))

    # Only the check's own locks are refused: the module's flock, on every system.
    monkeypatch.setattr(
        tdd_check,
        "fcntl",
        types.SimpleNamespace(LOCK_EX=fcntl.LOCK_EX, LOCK_NB=fcntl.LOCK_NB, flock=refused),
    )
    source, _ = project
    backups = _shared(tmp_path, source.parent)
    locks = backups.root / "locks"
    change = FileChange(source, BEFORE, AFTER)
    backups.save(source, AFTER, change.reverted(change.units[0]))
    source.write_bytes(change.reverted(change.units[0]))
    notes = backups.recover()
    assert notes[0].startswith("File locks are not supported in") and "Errno" not in notes[0]
    assert notes[1].startswith("Restored") and source.read_bytes() == AFTER

    async def run(unit):
        return False

    results = await check_units([change], _shared(tmp_path, source.parent), run)
    assert len(results) == 2 and source.read_bytes() == AFTER
    assert not list(locks.glob("*.pid"))


def test_leftover_notes_say_why_nothing_was_changed_and_where_the_copy_is(project):
    """V7-13: the reason for a read-only start, unreadable files, and new files."""
    source, backups = project
    change = FileChange(source, BEFORE, AFTER)
    backups.save(source, AFTER, change.reverted(change.units[0]))
    source.chmod(0)
    try:
        (note,) = backups.recover(restore=False, reason="This session uses the read-only sandbox")
    finally:
        source.chmod(0o600)
    assert "in a state Gear Fifth cannot read" in note
    assert "This session uses the read-only sandbox: start Gear Fifth in Build or TDD mode" in note
    created = source.with_name("extra.py")
    created.write_bytes(b"x = 1\n")
    backups.save(created, None, b"y = 2\n")
    created.write_bytes(b"changed by you\n")
    notes = backups.recover()
    assert any("no copy was needed: the file did not exist before the check" in n for n in notes)
