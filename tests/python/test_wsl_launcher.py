import argparse
import importlib.util
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

spec = importlib.util.spec_from_file_location(
    "gearfifth_wsl", Path(__file__).resolve().parents[2] / "scripts/gearfifth_wsl.py"
)
launcher = importlib.util.module_from_spec(spec)
spec.loader.exec_module(launcher)


def test_paths_and_prompts_remain_literal_arguments():
    prompt = 'review "spaces"; $(touch /tmp/should-not-run)'
    command = launcher.launch_arguments(
        "Ubuntu", "/home/user/gear fifth", "/home/user/my project", ["chat", prompt]
    )
    assert command == [
        launcher.wsl_executable(),
        "--distribution",
        "Ubuntu",
        "--cd",
        "/home/user/my project",
        "--exec",
        "/home/user/gear fifth/.venv/bin/gearfifth",
        "--workspace",
        "/home/user/my project",
        "chat",
        prompt,
    ]


def test_the_required_workspace_reaches_gearfifth_as_a_chosen_workspace():
    # Gear Fifth refuses a home folder that is only its current folder; --workspace chooses it.
    command = launcher.launch_arguments("Ubuntu", "/home/u/gearfifth", "/home/u", ["Summarize"])
    assert command[command.index("--exec") + 2 :] == ["--workspace", "/home/u", "Summarize"]


@pytest.mark.parametrize("path", ["C:\\project", "relative", "/home/../etc", "/bad\0path"])
def test_non_linux_paths_are_rejected(path):
    with pytest.raises(argparse.ArgumentTypeError):
        launcher.linux_path(path)


@pytest.mark.parametrize("distribution", ["", "--exec", "Ubuntu\n--exec"])
def test_distribution_cannot_supply_flags(distribution):
    with pytest.raises(ValueError):
        launcher.launch_arguments(distribution, "/app", "/project", [])


@pytest.mark.parametrize(
    "kernel, expected", [(b"6.6.87-microsoft-standard-WSL2", 7), (b"4.4.0-Microsoft", 2)]
)
def test_launcher_requires_wsl2_and_preserves_application_exit(monkeypatch, kernel, expected):
    invoked = []
    monkeypatch.setattr(
        launcher, "os", SimpleNamespace(name="nt", environ={"SystemRoot": r"C:\Windows"})
    )
    monkeypatch.setattr(
        launcher,
        "subprocess",
        SimpleNamespace(
            run=lambda args, **kwargs: SimpleNamespace(stdout=kernel),
            call=lambda args: invoked.append(args) or 7,
            SubprocessError=subprocess.SubprocessError,
        ),
    )
    result = launcher.main(
        ["--gearfifth-root", "/app", "--workspace", "/project", "--", "--sandbox", "read-only"]
    )
    assert result == expected
    if expected == 7:
        assert invoked[0][-2:] == ["--sandbox", "read-only"]
    else:
        assert not invoked


WINDOWS_MESSAGE = "Native Windows is not supported"


@pytest.mark.parametrize("module", ["gearfifth.cli", "gearfifth.server", "gearfifth.acp"])
def test_entry_points_stop_with_one_message_where_posix_modules_are_missing(module):
    # The same import failure native Windows gives: no fcntl and no termios.
    code = (
        "import sys\n"
        "sys.modules['fcntl'] = sys.modules['termios'] = None\n"
        f"from {module} import main\n"
        "sys.argv = ['gearfifth', '--help']\n"
        "main()\n"
    )
    import sys

    result = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, timeout=30
    )
    assert result.returncode == 2
    assert "Traceback" not in result.stderr and result.stdout == ""
    assert result.stderr.count("\n") == 1 and WINDOWS_MESSAGE in result.stderr
    assert "WSL" in result.stderr


def test_platform_check_names_wsl_when_the_platform_is_windows(monkeypatch, capsys):
    import importlib
    import os

    import gearfifth.platform_check as check

    monkeypatch.setattr(os, "name", "nt")
    with pytest.raises(SystemExit) as stopped:
        importlib.reload(check)
    assert stopped.value.code == 2
    assert WINDOWS_MESSAGE in capsys.readouterr().err
