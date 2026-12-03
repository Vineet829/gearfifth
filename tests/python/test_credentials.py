"""The file of saved keys: private, written whole, never through a link, never shown."""

import errno
import json
import os
import stat
import subprocess
import sys
import textwrap
import threading

import pytest

from gearfifth import credentials
from gearfifth.credentials import (
    credentials_path,
    forget_key,
    save_key,
    saved_key,
    saved_services,
    take_notices,
)
from gearfifth.protocol import GearFifthError

# Made up; the two halves are searched for separately.
KEY = "mk1-Zq81Xw0L-Rr4Kp9Tv"


def mode(path):
    return stat.S_IMODE(os.lstat(path).st_mode)


@pytest.fixture
def home(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    take_notices()
    yield home
    take_notices()


def test_a_key_is_saved_private_replaced_listed_and_forgotten(home):
    path = save_key("openrouter", f" \t{KEY}\r\n", home)
    assert path == home / ".gearfifth" / "credentials.json" == credentials_path(home)
    assert mode(path) == 0o600 and mode(path.parent) == 0o700
    assert json.loads(path.read_text()) == {"openrouter": KEY}
    assert saved_key("openrouter", home) == KEY
    save_key("groq", "made-up-groq-key", home)
    save_key("openrouter", "made-up-replacement", home)
    assert json.loads(path.read_text()) == {
        "groq": "made-up-groq-key",
        "openrouter": "made-up-replacement",
    }
    assert saved_services(home) == ["groq", "openrouter"]
    # No temporary file stays behind.
    assert os.listdir(path.parent) == ["credentials.json"]
    assert forget_key("openrouter", home) is True
    assert forget_key("openrouter", home) is False
    assert saved_key("openrouter", home) is None and mode(path) == 0o600
    assert forget_key("groq", home) is True
    # The last key takes the file with it.
    assert not path.exists() and saved_services(home) == []
    assert take_notices() == []


def test_reading_and_forgetting_create_nothing(home):
    assert saved_key("openrouter", home) is None
    assert saved_services(home) == []
    assert forget_key("openrouter", home) is False
    assert not (home / ".gearfifth").exists()


def test_without_a_home_the_default_home_is_used(home, monkeypatch):
    monkeypatch.setattr(credentials, "default_home", lambda: home)
    assert save_key("anthropic", KEY) == home / ".gearfifth/credentials.json"
    assert saved_key("anthropic") == KEY and saved_services() == ["anthropic"]
    assert forget_key("anthropic") is True


def test_a_new_folder_and_file_are_private_whatever_the_umask(home):
    previous = os.umask(0)
    try:
        path = save_key("openrouter", KEY, home)
    finally:
        os.umask(previous)
    assert mode(path.parent) == 0o700 and mode(path) == 0o600


def test_the_temporary_file_is_private_from_the_start_and_in_the_same_folder(home, monkeypatch):
    real = os.replace
    seen = []

    def replace(source, target, *, src_dir_fd=None, dst_dir_fd=None):
        info = os.stat(source, dir_fd=src_dir_fd)
        seen.append((source, stat.S_IMODE(info.st_mode), src_dir_fd == dst_dir_fd))
        return real(source, target, src_dir_fd=src_dir_fd, dst_dir_fd=dst_dir_fd)

    monkeypatch.setattr(credentials.os, "replace", replace)
    save_key("openrouter", KEY, home)
    ((name, temporary_mode, same_folder),) = seen
    assert name.startswith(".credentials.json.") and "/" not in name
    assert temporary_mode == 0o600 and same_folder


def test_a_failed_save_keeps_the_earlier_file_whole(home, monkeypatch):
    path = save_key("openrouter", KEY, home)

    def full(*_args, **_kwargs):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(credentials.os, "replace", full)
    with pytest.raises(GearFifthError, match="No space left on device") as caught:
        save_key("groq", "made-up-groq-key", home)
    assert "made-up-groq-key" not in caught.value.message
    assert json.loads(path.read_text()) == {"openrouter": KEY}
    assert os.listdir(path.parent) == ["credentials.json"]


def test_saves_at_the_same_time_keep_every_key(home):
    names = [f"server{number}" for number in range(12)]
    failures = []

    def save(name):
        try:
            save_key(name, f"made-up-key-{name}", home)
        except Exception as error:  # pragma: no cover - reported below
            failures.append(error)

    threads = [threading.Thread(target=save, args=(name,)) for name in names]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(10)
    assert failures == []
    assert saved_services(home) == sorted(names)
    assert all(saved_key(name, home) == f"made-up-key-{name}" for name in names)


@pytest.mark.parametrize(
    "key",
    ["", "  \n\t ", "made-up\x00key", "made-up\nkey", "café-made-up", "x" * (8 * 1024 + 1)],
)
def test_a_key_an_http_header_cannot_carry_is_refused_without_being_shown(home, key):
    with pytest.raises(GearFifthError) as caught:
        save_key("openrouter", key, home)
    assert caught.value.code == "invalid_arguments"
    if key.strip():
        assert key.strip()[:6] not in caught.value.message.replace("printable", "")
    assert not (home / ".gearfifth").exists()


@pytest.mark.parametrize("service", ["", "../x", "a/b", " openrouter", "x" * 65, "scripted", 7])
def test_service_names_are_checked_before_anything_is_written(home, service):
    with pytest.raises(GearFifthError) as caught:
        save_key(service, KEY, home)
    assert caught.value.code == "invalid_arguments" and KEY not in caught.value.message
    with pytest.raises(GearFifthError):
        saved_key(service, home)
    assert not (home / ".gearfifth").exists()


def test_access_for_others_is_removed_and_said_once(home):
    path = save_key("openrouter", KEY, home)
    os.chmod(path, 0o644)
    os.chmod(path.parent, 0o755)
    assert saved_key("openrouter", home) == KEY
    assert mode(path) == 0o600 and mode(path.parent) == 0o700
    notices = take_notices()
    assert len(notices) == 2
    assert str(path.parent) in notices[0] and "chmod 700" in notices[0]
    assert str(path) in notices[1] and "chmod 600" in notices[1]
    assert all(KEY not in notice for notice in notices)
    assert saved_key("openrouter", home) == KEY and take_notices() == []
    os.chmod(path, 0o640)
    save_key("groq", "made-up-groq-key", home)
    assert mode(path) == 0o600 and len(take_notices()) == 1


def test_a_linked_file_is_refused_and_its_target_left_alone(home, tmp_path):
    target = tmp_path / "elsewhere.json"
    target.write_text(json.dumps({"openrouter": KEY}))
    target.chmod(0o600)
    (home / ".gearfifth").mkdir(mode=0o700)
    link = home / ".gearfifth/credentials.json"
    link.symlink_to(target)
    for call in (
        lambda: saved_key("openrouter", home),
        lambda: saved_services(home),
        lambda: save_key("groq", "made-up-groq-key", home),
        lambda: forget_key("openrouter", home),
    ):
        with pytest.raises(GearFifthError, match="is a symbolic link") as caught:
            call()
        assert KEY not in caught.value.message and "remove the link" in caught.value.message
    assert link.is_symlink() and json.loads(target.read_text()) == {"openrouter": KEY}


def test_a_linked_state_folder_is_refused(home, tmp_path):
    real = tmp_path / "real"
    real.mkdir(mode=0o700)
    (real / "credentials.json").write_text(json.dumps({"openrouter": KEY}))
    (real / "credentials.json").chmod(0o600)
    (home / ".gearfifth").symlink_to(real)
    for call in (
        lambda: saved_key("openrouter", home),
        lambda: save_key("openrouter", "made-up-other", home),
    ):
        with pytest.raises(GearFifthError, match="is a symbolic link"):
            call()
    assert json.loads((real / "credentials.json").read_text()) == {"openrouter": KEY}


def test_a_folder_or_file_of_another_user_is_refused(home, monkeypatch):
    path = save_key("openrouter", KEY, home)
    real_fstat = os.fstat

    def other_owner(kinds):
        def fstat(fd):
            info = real_fstat(fd)
            if stat.S_IFMT(info.st_mode) in kinds:
                values = list(info)
                values[stat.ST_UID] = info.st_uid + 1
                return os.stat_result(values)
            return info

        return fstat

    monkeypatch.setattr(credentials.os, "fstat", other_owner({stat.S_IFREG}))
    with pytest.raises(GearFifthError, match="credentials.json belongs to another user"):
        saved_key("openrouter", home)
    with pytest.raises(GearFifthError, match="belongs to another user"):
        save_key("openrouter", "made-up-other", home)
    monkeypatch.setattr(credentials.os, "fstat", other_owner({stat.S_IFDIR}))
    with pytest.raises(GearFifthError, match=r"\.gearfifth belongs to another user"):
        saved_key("openrouter", home)
    monkeypatch.undo()
    assert json.loads(path.read_text()) == {"openrouter": KEY}


def test_a_fifo_or_folder_in_its_place_is_refused_without_waiting(home):
    (home / ".gearfifth").mkdir(mode=0o700)
    os.mkfifo(home / ".gearfifth/credentials.json", 0o600)
    with pytest.raises(GearFifthError, match="is not a regular file"):
        saved_key("openrouter", home)
    os.unlink(home / ".gearfifth/credentials.json")
    (home / ".gearfifth/credentials.json").mkdir()
    with pytest.raises(GearFifthError, match="is not a regular file"):
        saved_key("openrouter", home)


def test_a_file_with_a_second_hard_link_is_refused(home, tmp_path):
    path = save_key("openrouter", KEY, home)
    os.link(path, tmp_path / "second-name.json")
    with pytest.raises(GearFifthError, match="hard link") as caught:
        saved_key("openrouter", home)
    assert KEY not in caught.value.message


@pytest.mark.parametrize(
    "content",
    [
        b"{",
        b"[]",
        b'{"openrouter": 7}',
        b'{"../escape": "made-up"}',
        b'{"openrouter": "made-up\\u0000Zq81Xw0L"}',
        b'{"openrouter": ""}',
        b"\xff\xfe",
        b'{"openrouter": "' + b"Zq81Xw0L" * 140_000 + b'"}',
    ],
)
def test_a_damaged_file_is_refused_without_quoting_it(home, content):
    folder = home / ".gearfifth"
    folder.mkdir(mode=0o700)
    descriptor = os.open(folder / "credentials.json", os.O_WRONLY | os.O_CREAT, 0o600)
    os.write(descriptor, content)
    os.close(descriptor)
    with pytest.raises(GearFifthError, match="is not a valid file of saved keys") as caught:
        saved_key("openrouter", home)
    assert "Zq81Xw0L" not in caught.value.message and "made-up" not in caught.value.message
    assert "gearfifth connect" in caught.value.message


def test_a_project_folder_of_the_same_shape_is_never_read(home, tmp_path, monkeypatch):
    project = tmp_path / "project"
    (project / ".gearfifth").mkdir(parents=True)
    (project / ".gearfifth/credentials.json").write_text(json.dumps({"openrouter": KEY}))
    monkeypatch.chdir(project)
    monkeypatch.setattr(credentials, "default_home", lambda: home)
    assert saved_key("openrouter") is None and saved_key("openrouter", home) is None
    assert saved_services() == []


def ignore_permissions(monkeypatch):
    """Imitate a disk that does not keep permissions (FAT, exFAT, some network shares):
    changing a mode does nothing, and every file and folder reads back as 0777."""
    real_fstat = os.fstat

    def fstat(fd):
        values = list(real_fstat(fd))
        values[stat.ST_MODE] = stat.S_IFMT(values[stat.ST_MODE]) | 0o777
        return os.stat_result(values)

    monkeypatch.setattr(credentials.os, "fchmod", lambda _fd, _mode: None)
    monkeypatch.setattr(credentials.os, "fstat", fstat)


def test_a_disk_that_ignores_permissions_is_said_once_and_never_called_private(home, monkeypatch):
    ignore_permissions(monkeypatch)
    path = save_key("openrouter", KEY, home)
    (warning,) = take_notices(home)
    assert warning.startswith(f"{path}, which holds your saved API keys, can be read by other")
    assert "because the disk it is on does not keep file permissions" in warning
    assert "made it private" not in warning and KEY not in warning
    # Later starts and saves read the same access back and do not repeat it.
    for _ in range(2):
        assert saved_key("openrouter", home) == KEY and take_notices(home) == []
    save_key("groq", "made-up-groq-key", home)
    assert take_notices(home) == []
    # On a disk that keeps permissions the file is private, and the warning is forgotten,
    monkeypatch.undo()
    assert saved_key("openrouter", home) == KEY and take_notices(home) == []
    assert sorted(os.listdir(path.parent)) == ["credentials.json"]
    # so that the same file on such a disk again is said again.
    ignore_permissions(monkeypatch)
    assert saved_key("openrouter", home) == KEY and len(take_notices(home)) == 1


def test_access_that_cannot_be_changed_is_said_with_the_reason(home, monkeypatch):
    path = save_key("openrouter", KEY, home)
    os.chmod(path, 0o644)

    def refuse(_fd, _mode):
        raise PermissionError(errno.EPERM, "Operation not permitted")

    monkeypatch.setattr(credentials.os, "fchmod", refuse)
    assert saved_key("openrouter", home) == KEY
    (warning,) = take_notices(home)
    assert "because changing its permissions failed (Operation not permitted)" in warning
    assert f"make it private with: chmod 600 {path}" in warning
    assert saved_key("openrouter", home) == KEY and take_notices(home) == []


@pytest.mark.skipif(
    not hasattr(os, "chflags") or not hasattr(stat, "UF_IMMUTABLE"),
    reason="needs BSD file flags (os.chflags) to make a folder whose mode cannot change",
)
def test_a_state_folder_whose_mode_cannot_change_gives_no_raw_error(home):
    path = save_key("openrouter", KEY, home)
    path.parent.chmod(0o755)
    os.chflags(path.parent, stat.UF_IMMUTABLE)
    try:
        assert saved_key("openrouter", home) == KEY
        assert saved_services(home) == ["openrouter"]
        assert forget_key("groq", home) is False
        with pytest.raises(GearFifthError) as caught:
            save_key("groq", "made-up-groq-key", home)
        assert caught.value.message == (
            f"cannot use the saved keys in {path}: Operation not permitted"
        )
        assert not any("made it private" in notice for notice in take_notices(home))
    finally:
        os.chflags(path.parent, 0)


def access_list(path):
    """The access-control entries that the system's own ls shows for path."""
    shown = subprocess.run(
        ["/bin/ls", "-led", str(path)], capture_output=True, text=True, check=True
    ).stdout
    return [line.strip() for line in shown.splitlines()[1:]]


def grant(path, entry):
    result = subprocess.run(["/bin/chmod", "+a", entry, str(path)], capture_output=True, text=True)
    if result.returncode != 0:
        pytest.skip(f"chmod +a is refused here: {result.stderr.strip()}")


@pytest.fixture
def lists_removed_afterwards(home):
    """Remove every access-control list under home after the test, so it can be deleted."""
    yield
    for path in [home, *home.rglob("*")]:
        subprocess.run(["/bin/chmod", "-N", str(path)], capture_output=True)


@pytest.mark.skipif(sys.platform != "darwin", reason="access-control lists are checked on macOS")
def test_an_access_control_list_that_lets_others_read_is_removed_and_read_back(
    home, monkeypatch, lists_removed_afterwards
):
    folder = home / ".gearfifth"
    folder.mkdir(mode=0o700)
    grant(folder, "group:staff allow list,search,read,file_inherit,directory_inherit")
    assert access_list(folder)
    path = save_key("openrouter", KEY, home)
    # The folder's list went first, so the new file inherited nothing.
    assert access_list(folder) == [] and access_list(path) == []
    assert mode(path) == 0o600
    (notice,) = take_notices(home)
    assert notice.startswith(f"{folder}, which holds Gear Fifth's settings and saved keys")
    assert notice.endswith("Gear Fifth made it private to you (chmod -N)")
    # A list added to the file later is removed by the next read and said once.
    grant(path, "group:staff allow read")
    assert saved_key("openrouter", home) == KEY and access_list(path) == []
    (notice,) = take_notices(home)
    assert notice.startswith(str(path)) and notice.endswith("(chmod -N)")
    # A list that only denies is not access for others, and is left alone.
    grant(path, "user:nobody deny read")
    assert saved_key("openrouter", home) == KEY and take_notices(home) == []
    assert len(access_list(path)) == 1
    # A list that cannot be removed is said, with the command that removes it.
    monkeypatch.setattr(credentials, "_clear_acl", lambda _fd: None)
    grant(path, "group:staff allow read")
    assert saved_key("openrouter", home) == KEY
    (warning,) = take_notices(home)
    assert "an access-control list that gives others access could not be removed" in warning
    assert f"remove the list with: chmod -N {path}" in warning


STALLED_SAVE = """
import os, sys, time
from pathlib import Path
from gearfifth import credentials

def stall(*_args, **_kwargs):
    print("written", flush=True)
    time.sleep(60)

os.replace = stall
credentials.save_key("new", "made-up-new-key-9999", Path(sys.argv[1]))
"""


@pytest.mark.parametrize("change", ["save", "forget"])
def test_a_save_stopped_before_its_rename_leaves_no_copy_after_the_next_change(
    home, tmp_path, change
):
    save_key("old", "made-up-old-key-1111", home)
    child = subprocess.Popen(
        [sys.executable, "-c", textwrap.dedent(STALLED_SAVE), str(home)],
        stdout=subprocess.PIPE,
        text=True,
        env={**os.environ, "HOME": str(tmp_path)},
    )
    try:
        assert child.stdout.readline().strip() == "written"
    finally:
        child.kill()
        child.wait()
        child.stdout.close()
    folder = home / ".gearfifth"
    (left,) = [name for name in os.listdir(folder) if name.endswith(".tmp")]
    assert "made-up-new-key-9999" in (folder / left).read_text()
    assert json.loads((folder / "credentials.json").read_text()) == {"old": "made-up-old-key-1111"}
    if change == "save":
        save_key("other", "made-up-other-key", home)
        assert os.listdir(folder) == ["credentials.json"]
    else:
        assert forget_key("old", home) is True
        assert os.listdir(folder) == []


def test_access_notices_wait_in_the_state_folder_until_they_are_taken(home):
    path = save_key("openrouter", KEY, home)
    os.chmod(path, 0o644)
    assert saved_services(home) == ["openrouter"]
    # The process that made the change ends without showing it.
    credentials._notices.clear()
    (notice,) = take_notices(home)
    assert str(path) in notice and "chmod 600" in notice and KEY not in notice
    assert take_notices(home) == [] and os.listdir(path.parent) == ["credentials.json"]


@pytest.mark.parametrize("damage", ["invalid", "linked"])
def test_a_key_file_that_cannot_be_used_is_refused_only_where_a_key_is_needed(
    home, tmp_path, damage
):
    folder = home / ".gearfifth"
    if damage == "linked":
        real = tmp_path / "dotfiles"
        real.mkdir(mode=0o700)
        folder.symlink_to(real)
        assert saved_key("openrouter", home, needed=False) is None
        # Nothing is behind the link: there is nothing to say.
        assert take_notices(home) == []
        (real / "credentials.json").write_text(json.dumps({"openrouter": KEY}))
        reason = "is a symbolic link, so Gear Fifth keeps no saved keys in it"
    else:
        folder.mkdir(mode=0o700)
        (folder / "credentials.json").write_text('{"openrouter": "made-up",}\n')
        (folder / "credentials.json").chmod(0o600)
        reason = "is not a valid file of saved keys"
    with pytest.raises(GearFifthError, match=reason):
        saved_key("openrouter", home)
    assert saved_key("openrouter", home, needed=False) is None
    (notice,) = take_notices(home)
    assert notice.startswith("Gear Fifth did not use saved API keys: ") and reason in notice
    assert KEY not in notice and "made-up" not in notice
