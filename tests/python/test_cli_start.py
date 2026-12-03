"""Starting Gear Fifth with missing streams or broken folders: it works, or it stops with
one plain line that says what is wrong and what to do; never a Python error name."""

import json
import os
import re
import subprocess
import sys

import pytest
from loopback_models import chat_chunks, reply, served_in_thread

PYTHON_ERROR = re.compile(r"Traceback|\[Errno|\b[A-Z][A-Za-z]*(Error|Exception)\b|internal error")


@pytest.fixture
def model():
    routes = {("POST", "/v1/chat/completions"): reply(200, chat_chunks(text="FIXTURE_ANSWER"))}
    with served_in_thread(routes) as (server,):
        yield server.url + "/v1"


def folders(tmp_path, endpoint):
    home, work = tmp_path / "home", tmp_path / "work"
    (home / ".gearfifth").mkdir(parents=True)
    work.mkdir()
    (home / ".gearfifth/config.toml").write_text(
        f'provider = "openai-compatible"\nmodel = "m"\nendpoint = "{endpoint}"\n'
    )
    return home, work


def start(home, cwd, *args, closed=(), shell_prefix=None, env=None, launch=None, stdout=None):
    def close_streams():
        for fd in closed:
            os.close(fd)

    command = [sys.executable, *(launch or ["-m", "gearfifth"]), *args]
    if shell_prefix:
        command = [*shell_prefix, *command]
    return subprocess.run(
        command,
        cwd=cwd,
        env={"HOME": str(home), "PATH": os.environ["PATH"], "TERM": "dumb", **(env or {})},
        stdin=None if 0 in closed else subprocess.DEVNULL,
        stdout=stdout or (None if 1 in closed else subprocess.PIPE),
        stderr=None if 2 in closed else subprocess.PIPE,
        preexec_fn=close_streams,
        timeout=60,
    )


@pytest.mark.parametrize("closed", [(0,), (0, 2), (1,), (2,), (1, 2), (0, 1, 2)])
@pytest.mark.parametrize("task", [True, False])
def test_a_closed_standard_stream_is_read_or_written_as_dev_null(tmp_path, model, closed, task):
    home, work = folders(tmp_path, model)
    result = start(home, work, *(["say hi"] if task else []), closed=closed)
    out = (result.stdout or b"").decode(errors="replace")
    err = (result.stderr or b"").decode(errors="replace")
    assert result.returncode == 0, out + err
    assert not PYTHON_ERROR.search(out + err), out + err
    if task and 1 not in closed:
        assert "FIXTURE_ANSWER" in out
    assert not (home / ".gearfifth/crash").exists()


# Gear Fifth started as `python -m gearfifth` with one change: as its command loads the
# first module from outside Gear Fifth, a file is opened and kept, as a library that
# keeps a file of its own does. A new file takes the lowest free number, a closed
# stream's unless that number is /dev/null by then. The record says which number the
# file got and which standard numbers were /dev/null, for commands too, at that moment.
HOLD = """
import json, os, runpy, sys

held, record = sys.argv[1:3]
del sys.argv[1:3]
armed = []


def hold():
    fd = os.open(held, os.O_RDONLY)
    null, ready = os.stat(os.devnull), []
    for number in (0, 1, 2):
        try:
            if os.path.samestat(os.fstat(number), null) and os.get_inheritable(number):
                ready.append(number)
        except OSError:
            pass
    with open(record, "w") as out:
        json.dump({"held": fd, "dev_null": ready}, out)


def as_modules_load(event, args):
    if event != "import" or len(armed) > 1:
        return
    if args[0] == "gearfifth.cli":
        armed.append(True)
    elif armed and not args[0].startswith("gearfifth") and args[0] != "__future__":
        armed.append(True)
        hold()


sys.addaudithook(as_modules_load)
runpy.run_module("gearfifth", run_name="__main__", alter_sys=True)
"""


@pytest.mark.parametrize("closed", [(0,), (1,), (2,), (0, 1, 2)])
@pytest.mark.parametrize("task", [True, False])
def test_a_file_a_library_opens_as_gear_fifth_starts_never_takes_a_closed_stream(
    tmp_path, model, closed, task
):
    home, work = folders(tmp_path, model)
    held, record = tmp_path / "held.txt", tmp_path / "held.json"
    held.write_text("a task that only the held file holds\n")
    arguments = [str(held), str(record), *(["say hi"] if task else [])]
    result = start(home, work, *arguments, closed=closed, launch=["-c", HOLD])
    out = (result.stdout or b"").decode(errors="replace")
    err = (result.stderr or b"").decode(errors="replace")
    assert result.returncode == 0, out + err
    assert not PYTHON_ERROR.search(out + err), out + err
    if 1 not in closed:
        # Only the task given is answered: the held file is not read as input.
        assert ("FIXTURE_ANSWER" in out) == task, out + err
    numbers = json.loads(record.read_text())
    assert numbers["held"] > 2 and set(closed) <= set(numbers["dev_null"]), numbers
    assert not (home / ".gearfifth/crash").exists()


@pytest.mark.parametrize("task", [True, False])
def test_an_output_that_cannot_be_written_stops_with_one_plain_line(tmp_path, model, task):
    home, work = folders(tmp_path, model)
    (tmp_path / "read-only").write_text("")
    with open(tmp_path / "read-only", "rb") as output:
        result = start(home, work, *(["say hi"] if task else []), stdout=output)
    err = result.stderr.decode(errors="replace")
    assert result.returncode == 2, err
    assert err.strip().splitlines()[-1].startswith("Gear Fifth: "), err
    assert not PYTHON_ERROR.search(err), err


def test_with_standard_input_closed_and_no_model_the_line_says_to_run_connect(tmp_path):
    home, work = tmp_path / "home", tmp_path / "work"
    home.mkdir()
    work.mkdir()
    result = start(home, work, "say hi", closed=(0,))
    err = result.stderr.decode()
    assert result.returncode == 2, err
    assert err.startswith("Gear Fifth: No model is set. Run: gearfifth connect"), err
    assert not PYTHON_ERROR.search(err), err


def broken(tmp_path, home, work, kind):
    """Break one thing a start reads or writes; return extra arguments and a shell prefix."""
    state = home / ".gearfifth"
    if kind == "deleted current folder":
        gone = tmp_path / "gone"
        gone.mkdir()
        return [], ["/bin/sh", "-c", 'cd "$1" && rmdir "$1" && shift && exec "$@"', "sh", str(gone)]
    if kind == "home does not exist":
        return ["__HOME__", str(tmp_path / "no-such-home")], None
    if kind == "home is empty":
        return ["__HOME__", ""], None
    if kind == "state folder is a file":
        config = (state / "config.toml").read_text()
        for item in state.iterdir():
            item.unlink()
        state.rmdir()
        state.write_text(config)
        return [], None
    if kind == "home cannot be written":
        for item in state.iterdir():
            item.unlink()
        state.rmdir()
        home.chmod(0o555)
        return [], None
    if kind == "state folder cannot be read":
        state.chmod(0)
        return [], None
    if kind == "settings cannot be read":
        (state / "config.toml").chmod(0)
        return [], None
    if kind == "sessions cannot be written":
        (state / "sessions").mkdir()
        (state / "sessions").chmod(0o555)
        return [], None
    if kind == "sessions is a file":
        (state / "sessions").write_text("x")
        return [], None
    if kind == "workspace cannot be read":
        locked = work / "locked"
        locked.mkdir()
        locked.chmod(0)
        return ["--workspace", str(locked)], None
    raise AssertionError(kind)


EXPECTED = {
    "deleted current folder": "The current folder no longer exists",
    "home does not exist": "does not exist. Set HOME to your home folder.",
    "home is empty": "HOME is '', not a folder. Set HOME to your home folder.",
    "state folder is a file": "is not a folder. Move it away",
    "home cannot be written": "cannot be written. Make it writable, or set HOME",
    "state folder cannot be read": "permission denied. Give it back to your user",
    "settings cannot be read": "config.toml: permission denied. Give it back",
    "sessions cannot be written": "sessions: permission denied. Give it back",
    "sessions is a file": "sessions is not a folder. Move it away",
    "workspace cannot be read": "permission denied. Start in a folder you can read.",
}


@pytest.mark.parametrize("kind", sorted(EXPECTED))
@pytest.mark.parametrize("task", [True, False])
def test_a_broken_folder_at_start_stops_with_one_plain_line(tmp_path, model, kind, task):
    if os.geteuid() == 0 and "read" in kind or os.geteuid() == 0 and "written" in kind:
        pytest.skip("the superuser reads and writes every folder")
    home, work = folders(tmp_path, model)
    args, prefix = broken(tmp_path, home, work, kind)
    env = {}
    if args[:1] == ["__HOME__"]:
        env, args = {"HOME": args[1]}, []
    try:
        result = start(
            home, work, *args, *(["say hi"] if task else []), shell_prefix=prefix, env=env
        )
    finally:
        for path in (
            home,
            home / ".gearfifth",
            home / ".gearfifth/config.toml",
            home / ".gearfifth/sessions",
            work / "locked",
        ):
            if path.exists() or path.is_symlink():
                path.chmod(0o700)
    err = result.stderr.decode()
    lines = err.strip().splitlines()
    assert result.returncode == 2, err
    assert len(lines) == 1 and lines[0].startswith("Gear Fifth: "), err
    assert EXPECTED[kind] in lines[0], err
    assert not PYTHON_ERROR.search(err), err
