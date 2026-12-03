"""API keys the user saved, in one private file: ``~/.gearfifth/credentials.json``.

The file holds one JSON object that maps service names to keys, and nothing else::

    {
      "openrouter": "KEY"
    }

A service is the name a model server has in Gear Fifth: a built-in server name
from ``gearfifth.providers.presets``, or a name the user declared under
``[providers.NAME]``. Which connections may send a saved key, and where to, is
decided by ``gearfifth.providers.registry.saved_key_service``; a key variable
that is set always comes first.

What this module guarantees:

- Only ``save_key`` creates the file, and only ``save_key`` and ``forget_key``
  change it. It is read only from the home folder's state folder, never from a
  project folder.
- The state folder is created 0700 and the file 0600. Group or other access found
  on either, in the mode or (on macOS) in an access-control list, is removed, and
  the access is read back. ``take_notices`` says once what was removed, or that the
  file cannot be made private there and why. A notice about access stays in the
  state folder until a session shows it, so one that a command such as
  ``gearfifth connect --list`` did not show is said by the next session.
- A save writes the whole file to a temporary file in the same folder and renames
  it into place, so a reader sees the old file or the new one, never a part.
  Writers hold a lock on the folder, so two saves at once keep both keys. A
  temporary file that a stopped save left behind is removed by the next save or
  forget.
- A symbolic link, a file or folder that another user owns, a file with a second
  hard link, or anything but a regular file is refused, never read or changed.
  ``saved_key(..., needed=False)``, for a connection that can start without a
  saved key, returns None instead, with one notice that says why.
- A key is the text an HTTP header can carry (``registry.header_text``), without
  the whitespace around it; an empty key is refused. No message holds a key.

The keys are not encrypted: anyone who can read the user's files can read them.
"""

from __future__ import annotations

import errno
import fcntl
import json
import os
import secrets
import stat
import sys
import time
from pathlib import Path

from .protocol import GearFifthError

STATE_FOLDER = ".gearfifth"
FILE_NAME = "credentials.json"
# In the state folder, never holding a key: notices no session has shown yet, and
# the warning already given that the file cannot be made private.
NOTICE_FILE = f".{FILE_NAME}.notices"
WARNED_FILE = f".{FILE_NAME}.warned"
MAX_FILE_BYTES = 1024 * 1024
MAX_KEY_BYTES = 8 * 1024
MAX_NOTICE_BYTES = 16 * 1024
LOCK_SECONDS = 5.0
MAX_NOTICES = 8
# How to start over after a refusal; never names a key.
_AGAIN = "then save each key again with: gearfifth connect SERVICE"

_notices: list[str] = []


def default_home() -> Path:
    """The home folder used when a caller passes none. Tests replace it."""
    return Path.home()


def credentials_path(home: Path | None = None) -> Path:
    """Where the saved keys are kept for ``home``; nothing is read or created."""
    return Path(default_home() if home is None else home) / STATE_FOLDER / FILE_NAME


def take_notices(home: Path | None = None) -> list[str]:
    """What this module had to tell the user since the last call, such as access
    it removed from the file; each notice is returned once.

    Notices about access that other Gear Fifth processes left in the state folder
    of ``home`` are returned too, and removed there.
    """
    try:
        folder = _open_folder(credentials_path(home), create=False)
    except GearFifthError:
        folder = None
    kept = []
    if folder is not None:
        try:
            kept = _take_kept(folder)
        finally:
            os.close(folder)
    notices = _notices[:]
    _notices.clear()
    return notices + [text for text in kept if text not in notices]


def saved_key(service: str, home: Path | None = None, *, needed: bool = True) -> str | None:
    """The key saved for ``service``, or None when there is none.

    A file of saved keys that cannot be used is refused. With ``needed`` false,
    for a connection that can start without a saved key, it is not: the result is
    None, and ``take_notices`` says why in one line. A linked state folder, where
    no key is ever saved, is then said only when a file of saved keys is behind it.
    """
    name = _service(service)
    path = credentials_path(home)
    try:
        folder = _open_folder(path, create=False)
        if folder is None:
            return None
        try:
            return _read(folder, path).get(name)
        finally:
            os.close(folder)
    except GearFifthError as error:
        if needed:
            raise
        if not (path.parent.is_symlink() and not os.path.lexists(path)):
            _notice(f"Gear Fifth did not use saved API keys: {error.message}")
        return None


def save_key(service: str, key: str, home: Path | None = None) -> Path:
    """Save ``key`` for ``service``, replacing an earlier one; returns the file written."""
    name, value = _service(service), _key(key)
    path = credentials_path(home)
    folder = _open_folder(path, create=True)
    try:
        _lock(folder, path)
        _remove_leftovers(folder)
        keys = _read(folder, path)
        keys[name] = value
        _write(folder, keys, path)
    except OSError as error:
        raise _io(path, error) from None
    finally:
        os.close(folder)
    return path


def forget_key(service: str, home: Path | None = None) -> bool:
    """Remove the key saved for ``service``; True when there was one.

    The file is removed with its last key.
    """
    name = _service(service)
    path = credentials_path(home)
    folder = _open_folder(path, create=False)
    if folder is None:
        return False
    try:
        _lock(folder, path)
        _remove_leftovers(folder)
        keys = _read(folder, path)
        if name not in keys:
            return False
        del keys[name]
        if keys:
            _write(folder, keys, path)
        else:
            os.unlink(FILE_NAME, dir_fd=folder)
            os.fsync(folder)
            _report_access(folder, path, None)
    except OSError as error:
        raise _io(path, error) from None
    finally:
        os.close(folder)
    return True


def saved_services(home: Path | None = None) -> list[str]:
    """The names of the services that have a saved key, sorted."""
    path = credentials_path(home)
    folder = _open_folder(path, create=False)
    if folder is None:
        return []
    try:
        return sorted(_read(folder, path))
    finally:
        os.close(folder)


def hide_saved_keys(home: Path | None = None) -> None:
    """Keep every saved key out of the records this process writes, also the keys it
    does not send: a command could still print the file (see hide_in_records)."""
    from .providers.common import hide_in_records

    try:
        for service in saved_services(home):
            hide_in_records(saved_key(service, home))
    except GearFifthError:
        pass  # A file that cannot be read gives this process no key.


# ------------------------------------------------------------------ checks


def _invalid(message: str) -> GearFifthError:
    return GearFifthError("invalid_arguments", message)


def _refused(path: Path, reason: str, fix: str) -> GearFifthError:
    return GearFifthError("io", f"{path} {reason}, so Gear Fifth does not read or change it; {fix}")


def _refused_folder(folder: Path, reason: str) -> GearFifthError:
    # Gear Fifth still reads its settings there; only saved keys are refused.
    return GearFifthError(
        "io",
        f"{folder} {reason}, so Gear Fifth keeps no saved keys in it: to save keys, replace "
        "it with a real folder that you own, or set the service's key variable instead",
    )


def _io(path: Path, error: OSError) -> GearFifthError:
    reason = error.strerror or type(error).__name__
    return GearFifthError("io", f"cannot use the saved keys in {path}: {reason}")


def _notice(text: str, folder: int | None = None) -> None:
    """Say ``text`` once; with the state folder's descriptor, it is also kept there
    until ``take_notices`` returns it, in this process or a later one."""
    if text in _notices or len(_notices) >= MAX_NOTICES:
        return
    _notices.append(text)
    if folder is None:
        return
    line = (json.dumps(text) + "\n").encode()
    try:
        fd = os.open(
            NOTICE_FILE,
            os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC,
            0o600,
            dir_fd=folder,
        )
    except OSError:
        return
    try:
        info = os.fstat(fd)
        if stat.S_ISREG(info.st_mode) and info.st_size + len(line) <= MAX_NOTICE_BYTES:
            os.write(fd, line)
    except OSError:
        pass
    finally:
        os.close(fd)


def _take_kept(folder: int) -> list[str]:
    """The notices kept in the state folder, which are removed there."""
    try:
        fd = os.open(
            NOTICE_FILE, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=folder
        )
    except OSError:
        return []
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid():
            return []
        data = os.read(fd, MAX_NOTICE_BYTES)
    except OSError:
        return []
    finally:
        os.close(fd)
    try:
        os.unlink(NOTICE_FILE, dir_fd=folder)
    except OSError:
        pass
    texts = []
    for line in data.decode("utf-8", "replace").splitlines():
        try:
            text = json.loads(line)
        except (ValueError, RecursionError):
            continue
        if isinstance(text, str) and text not in texts and len(texts) < MAX_NOTICES:
            texts.append(text)
    return texts


def _service(service: object) -> str:
    from .providers.registry import PROVIDER_NAME

    if not isinstance(service, str) or not PROVIDER_NAME.fullmatch(service):
        raise _invalid(
            "a service name uses letters, digits, dots, dashes and underscores (up to 64), "
            "and starts with a letter or digit"
        )
    if service == "scripted":
        raise _invalid("the scripted provider takes no key")
    return service


def _key(key: object) -> str:
    """The key without surrounding whitespace, checked as header text; never shown."""
    from .providers.registry import header_text

    if not isinstance(key, str):
        raise _invalid("the key must be text")
    value = key.strip()
    if not value:
        raise _invalid("the key is empty; paste the whole key")
    if len(value.encode()) > MAX_KEY_BYTES:
        raise _invalid(f"the key is longer than {MAX_KEY_BYTES // 1024} KiB")
    if not header_text(value):
        raise _invalid(
            "the key holds characters an HTTP header cannot carry; use printable ASCII only"
        )
    return value


# Access-control lists of macOS (sys/acl.h), reached through the C library.
_ACL_TYPE_EXTENDED = 0x100
_ACL_EXTENDED_ALLOW = 1
_MAX_ACL_ENTRIES = 256
_acl_library = None
# Why a file stays open to others after Gear Fifth tried to make it private.
_NO_PERMISSIONS = "the disk it is on does not keep file permissions"
_ACL_LEFT = "an access-control list that gives others access could not be removed"


def _acl():
    """ctypes and the C library with the access-control list calls; None off macOS."""
    global _acl_library
    if _acl_library is None:
        _acl_library = False
        if sys.platform == "darwin":
            try:
                import ctypes
                import ctypes.util

                library = ctypes.CDLL(ctypes.util.find_library("c"), use_errno=True)
                pointer, number = ctypes.c_void_p, ctypes.c_int
                for name, result, arguments in (
                    ("acl_get_fd_np", pointer, [number, number]),
                    ("acl_get_entry", number, [pointer, number, ctypes.POINTER(pointer)]),
                    ("acl_get_tag_type", number, [pointer, ctypes.POINTER(number)]),
                    ("acl_init", pointer, [number]),
                    ("acl_set_fd_np", number, [number, pointer, number]),
                    ("acl_free", number, [pointer]),
                ):
                    call = getattr(library, name)
                    call.restype, call.argtypes = result, arguments
                _acl_library = (ctypes, library)
            except (OSError, AttributeError, TypeError):
                pass
    return _acl_library or None


def _acl_allows(fd: int) -> bool:
    """True when an access-control list on the descriptor's file or folder allows
    someone access; False when it has none, or off macOS."""
    found = _acl()
    if found is None:
        return False
    ctypes, library = found
    acl = library.acl_get_fd_np(fd, _ACL_TYPE_EXTENDED)
    if not acl:
        return False
    try:
        entry, tag, which = ctypes.c_void_p(), ctypes.c_int(), 0  # ACL_FIRST_ENTRY
        for _ in range(_MAX_ACL_ENTRIES):
            if library.acl_get_entry(acl, which, ctypes.byref(entry)) != 0:
                return False
            which = -1  # ACL_NEXT_ENTRY
            if library.acl_get_tag_type(entry, ctypes.byref(tag)) != 0:
                return True
            if tag.value == _ACL_EXTENDED_ALLOW:
                return True
        return True
    finally:
        library.acl_free(acl)


def _clear_acl(fd: int) -> None:
    """Replace the descriptor's access-control list with an empty one (``chmod -N``)."""
    ctypes, library = _acl()
    empty = library.acl_init(0)
    if not empty:
        raise OSError(ctypes.get_errno(), os.strerror(ctypes.get_errno()))
    try:
        if library.acl_set_fd_np(fd, empty, _ACL_TYPE_EXTENDED) != 0:
            raise OSError(ctypes.get_errno(), os.strerror(ctypes.get_errno()))
    finally:
        library.acl_free(empty)


def _tighten(fd: int, info: os.stat_result, mode: int) -> tuple[list[str], str | None]:
    """Remove group and other access from a descriptor's file or folder, then read
    the access back.

    Returns the commands the change amounts to, and why others can still reach
    it, or None when they cannot.
    """
    done = []
    try:
        if stat.S_IMODE(info.st_mode) & 0o077:
            os.fchmod(fd, stat.S_IMODE(info.st_mode) & ~0o077)
            done.append(f"chmod {mode:o}")
        if _acl_allows(fd):
            _clear_acl(fd)
            done.append("chmod -N")
        info = os.fstat(fd)
    except OSError as error:
        return done, f"changing its permissions failed ({error.strerror or type(error).__name__})"
    if stat.S_IMODE(info.st_mode) & 0o077:
        return done, _NO_PERMISSIONS
    if _acl_allows(fd):
        return done, _ACL_LEFT
    return done, None


def _private(fd: int, path: Path, info: os.stat_result, mode: int, folder: int) -> str | None:
    """Remove group and other access from a descriptor's file or folder, and say so once.

    Returns why others can still reach it, or None when they cannot.
    """
    done, left = _tighten(fd, info, mode)
    if done and left is None:
        what = "your saved API keys" if mode == 0o600 else "Gear Fifth's settings and saved keys"
        _notice(
            f"{path}, which holds {what}, could be read by other users of this computer; "
            f"Gear Fifth made it private to you ({' and '.join(done)})",
            folder,
        )
    return left


def _report_access(folder: int, path: Path, left: str | None) -> None:
    """Say once that the file of saved keys cannot be made private, and why.

    The warning is kept in the state folder, so a later start does not repeat
    it; it is forgotten when the file is private again or removed.
    """
    if left is None:
        try:
            os.unlink(WARNED_FILE, dir_fd=folder)
        except OSError:
            pass
        return
    fix = {
        _NO_PERMISSIONS: "keep the home folder on a disk that keeps file permissions",
        _ACL_LEFT: f"remove the list with: chmod -N {path}",
    }.get(left, f"make it private with: chmod 600 {path}")
    text = (
        f"{path}, which holds your saved API keys, can be read by other users of this "
        f"computer: Gear Fifth could not make it private, because {left}; {fix}, or set "
        "each service's key variable instead of saving its key"
    )
    data = text.encode()
    flags = os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
    try:
        fd = os.open(WARNED_FILE, os.O_RDONLY | flags, dir_fd=folder)
        try:
            if os.read(fd, len(data) + 1) == data:
                return
        finally:
            os.close(fd)
    except OSError:
        pass
    _notice(text, folder)
    try:
        fd = os.open(
            WARNED_FILE, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | flags, 0o600, dir_fd=folder
        )
        try:
            os.write(fd, data)
        finally:
            os.close(fd)
    except OSError:
        pass


def _open_folder(path: Path, *, create: bool) -> int | None:
    """A checked descriptor of the state folder, or None when it is missing and not created.

    The home folder is opened as given; the state folder never through a link.
    """
    folder = path.parent
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    try:
        home = os.open(folder.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    except FileNotFoundError:
        if create:
            raise GearFifthError("io", f"the home folder {folder.parent} does not exist") from None
        return None
    except OSError as error:
        raise _io(path, error) from None
    try:
        try:
            fd = os.open(STATE_FOLDER, flags, dir_fd=home)
        except FileNotFoundError:
            if not create:
                return None
            try:
                os.mkdir(STATE_FOLDER, 0o700, dir_fd=home)
            except FileExistsError:
                pass
            fd = os.open(STATE_FOLDER, flags, dir_fd=home)
    except OSError as error:
        try:
            link = stat.S_ISLNK(os.lstat(STATE_FOLDER, dir_fd=home).st_mode)
        except OSError:
            link = False
        if link:
            raise _refused_folder(folder, "is a symbolic link") from None
        if error.errno in (errno.ENOTDIR, errno.ELOOP):
            raise _refused_folder(folder, "is not a folder") from None
        raise _io(path, error) from None
    finally:
        os.close(home)
    try:
        info = os.fstat(fd)
        if info.st_uid != os.getuid():
            raise _refused_folder(folder, "belongs to another user")
        # A folder that stays open to others is not refused: the file's own check
        # says whether the keys are private.
        _private(fd, folder, info, 0o700, fd)
    except OSError as error:
        os.close(fd)
        raise _io(path, error) from None
    except BaseException:
        os.close(fd)
        raise
    return fd


def _lock(folder: int, path: Path) -> None:
    """Hold the folder's lock until the descriptor closes; waits at most LOCK_SECONDS."""
    deadline = time.monotonic() + LOCK_SECONDS
    while True:
        try:
            fcntl.flock(folder, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return
        except BlockingIOError:
            if time.monotonic() >= deadline:
                raise GearFifthError(
                    "busy", f"another Gear Fifth is changing {path}; try again"
                ) from None
            time.sleep(0.01)


def _read(folder: int, path: Path) -> dict[str, str]:
    """The saved keys by service, {} when the file is missing; refuses unsafe files."""
    try:
        fd = os.open(
            FILE_NAME, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=folder
        )
    except FileNotFoundError:
        return {}
    except OSError as error:
        if error.errno == errno.ELOOP:
            raise _refused(path, "is a symbolic link", f"remove the link, {_AGAIN}") from None
        raise _io(path, error) from None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise _refused(path, "is not a regular file", f"remove it, {_AGAIN}")
        if info.st_uid != os.getuid():
            raise _refused(path, "belongs to another user", f"remove it, {_AGAIN}")
        if info.st_nlink != 1:
            raise _refused(path, "has a second name (a hard link)", f"delete both, {_AGAIN}")
        _report_access(folder, path, _private(fd, path, info, 0o600, folder))
        raw = bytearray()
        while len(raw) <= MAX_FILE_BYTES:
            chunk = os.read(fd, 64 * 1024)
            if not chunk:
                break
            raw.extend(chunk)
    except OSError as error:
        raise _io(path, error) from None
    finally:
        os.close(fd)
    damaged = GearFifthError(
        "io",
        f"{path} is not a valid file of saved keys; delete it, {_AGAIN}",
    )
    if len(raw) > MAX_FILE_BYTES:
        raise damaged
    try:
        value = json.loads(raw.decode("utf-8"))
    except (UnicodeError, ValueError, RecursionError):
        raise damaged from None
    if not isinstance(value, dict):
        raise damaged
    keys = {}
    for name, key in value.items():
        try:
            keys[_service(name)] = _key(key)
        except GearFifthError:
            raise damaged from None
    return keys


def _remove_leftovers(folder: int) -> None:
    """Remove the temporary files of saves that stopped before their rename.

    Called with the folder's lock held: no save is writing one then.
    """
    try:
        names = os.listdir(folder)
    except OSError:
        return
    for name in names:
        if name.startswith(f".{FILE_NAME}.") and name.endswith(".tmp"):
            try:
                os.unlink(name, dir_fd=folder)
            except OSError:
                pass


def _write(folder: int, keys: dict[str, str], path: Path) -> None:
    """Replace the file with ``keys``: a private temporary file, then one rename."""
    data = (json.dumps(dict(sorted(keys.items())), indent=2) + "\n").encode()
    temporary = f".{FILE_NAME}.{os.getpid()}.{secrets.token_hex(4)}.tmp"
    fd = os.open(
        temporary,
        os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
        0o600,
        dir_fd=folder,
    )
    try:
        try:
            os.fchmod(fd, 0o600)
            # Before any key is written: an inherited access-control list is
            # removed, and what is left is said once the file is in place.
            left = _tighten(fd, os.fstat(fd), 0o600)[1]
            view = memoryview(data)
            while view:
                view = view[os.write(fd, view) :]
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(temporary, FILE_NAME, src_dir_fd=folder, dst_dir_fd=folder)
    except BaseException:
        try:
            os.unlink(temporary, dir_fd=folder)
        except OSError:
            pass
        raise
    os.fsync(folder)
    _report_access(folder, path, left)
