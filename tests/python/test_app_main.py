"""``gearfifth-app``'s command line, which works without the optional Qt package."""

import pytest

from gearfifth.app import main as app_main


def test_the_app_takes_its_launch_options():
    options = app_main.app_parser().parse_args(
        ["--workspace", "/work/project", "--session-id", "20261121T1608", "--mode", "plan"]
    )
    assert str(options.workspace) == "/work/project"
    assert (options.session_id, options.mode, options.approval) == ("20261121T1608", "plan", None)


def test_mode_ask_is_taken_and_changes_nothing_and_the_help_lists_only_the_modes():
    """Ask is a permission, not a mode: --mode ask sends no mode, and the session the app
    opens says so in one line."""
    from gearfifth.modes import ASK_IS_PERMISSION

    options = app_main.app_parser().parse_args(["--mode", "ask"])
    assert (options.mode, options.old_option_lines) == (None, [ASK_IS_PERMISSION])
    assert "--mode {plan,build,tdd}" in app_main.app_parser().format_help()


@pytest.mark.parametrize("terminal", [False, True])
def test_without_the_qt_package_the_app_says_how_to_install_it(monkeypatch, capsys, terminal):
    from gearfifth.app import launch

    # Typed in a terminal or not: the hint comes before anything is started.
    monkeypatch.setattr(launch, "from_terminal", lambda: terminal)
    monkeypatch.setattr(app_main, "qt_available", lambda: False)
    monkeypatch.setattr(app_main, "qt_installed", lambda: False)
    monkeypatch.setattr(launch, "start_detached", lambda argv: pytest.fail("started"))
    with pytest.raises(SystemExit) as stopped:
        app_main.main(["--workspace", "/work/project"])
    assert stopped.value.code == 2
    error = capsys.readouterr().err
    assert error.startswith("gearfifth-app needs the optional Qt packages, PySide6-Essentials")
    assert 'uv tool install --reinstall "gearfifth[app] @ git+' in error
    assert "uv sync --extra app" in error


# gearfifth-app started with standard streams closed (by a launcher): as its command
# loads the first module from outside Gear Fifth, a file is opened and kept, as a
# library that keeps a file of its own does. A new file takes the lowest free number,
# a closed stream's unless that number is /dev/null by then (see test_cli_start.py).
HOLD = """
import json, os, sys

held, record = sys.argv[1:3]
del sys.argv[1:3]
armed = []


def as_modules_load(event, args):
    if event != "import" or len(armed) > 1:
        return
    if args[0] == "gearfifth.app.main":
        armed.append(True)
    elif armed and not args[0].startswith("gearfifth") and args[0] != "__future__":
        armed.append(True)
        fd = os.open(held, os.O_RDONLY)
        null, ready = os.stat(os.devnull), []
        for number in (0, 1, 2):
            try:
                if os.path.samestat(os.fstat(number), null):
                    ready.append(number)
            except OSError:
                pass
        with open(record, "w") as out:
            json.dump({"held": fd, "dev_null": ready}, out)


sys.addaudithook(as_modules_load)
from gearfifth.app.main import main

main(sys.argv[1:])
"""


@pytest.mark.parametrize("closed", [(0,), (1,), (2,), (0, 1, 2)])
def test_a_file_opened_as_the_app_starts_never_takes_a_closed_stream(tmp_path, closed):
    import json
    import os
    import subprocess
    import sys

    held, record = tmp_path / "held.txt", tmp_path / "held.json"
    held.write_text("not input\n")

    def close_streams():
        for fd in closed:
            os.close(fd)

    result = subprocess.run(
        [sys.executable, "-c", HOLD, str(held), str(record), "--help"],
        env={"HOME": str(tmp_path), "PATH": os.environ["PATH"]},
        stdin=None if 0 in closed else subprocess.DEVNULL,
        stdout=None if 1 in closed else subprocess.PIPE,
        stderr=None if 2 in closed else subprocess.PIPE,
        preexec_fn=close_streams,
        timeout=60,
    )
    assert result.returncode == 0
    numbers = json.loads(record.read_text())
    assert numbers["held"] > 2 and set(closed) <= set(numbers["dev_null"]), numbers
