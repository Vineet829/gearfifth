"""scripts/install.sh writes outside the checkout only with --link, and only its own links."""

import os
import shutil
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "scripts/install.sh"
COMMANDS = ("gearfifth", "gearfifth-server", "gearfifth-acp")


@pytest.fixture
def checkout(tmp_path):
    """A checkout layout with stub commands and a stub uv, so no package is installed."""
    root = tmp_path / "checkout"
    (root / "scripts").mkdir(parents=True)
    shutil.copy2(SCRIPT, root / "scripts/install.sh")
    bin_folder = root / ".venv/bin"
    bin_folder.mkdir(parents=True)
    tools = tmp_path / "tools"
    tools.mkdir()
    # uv sync makes gearfifth-app too, also without the app extra.
    for path in [*(bin_folder / name for name in (*COMMANDS, "gearfifth-app")), tools / "uv"]:
        path.write_text("#!/bin/sh\nexit 0\n")
        path.chmod(0o755)
    home = tmp_path / "home"
    home.mkdir()

    def install(*arguments, path=f"{tools}:/usr/bin:/bin", cwd=root, at=root):
        return subprocess.run(
            ["/bin/bash", str(at / "scripts/install.sh"), *arguments],
            cwd=cwd,
            env={"HOME": str(home), "PATH": path},
            capture_output=True,
            text=True,
            timeout=30,
        )

    return root, home, tools, install


def test_install_without_link_writes_nothing_outside_and_names_the_next_command(checkout):
    root, home, _, install = checkout
    result = install()
    assert result.returncode == 0, result.stderr
    assert list(home.iterdir()) == []
    lines = result.stdout.splitlines()
    # It says what the checkout is for, and how to install Gear Fifth only to use it.
    assert lines[:3] == [
        f"This checkout is set up for working on Gear Fifth, in {root.resolve()}/.venv.",
        "To use Gear Fifth without a checkout, install it with one command instead:",
        "  uv tool install git+https://github.com/Vineet829/gearfifth",
    ]
    assert "  bash scripts/install.sh --link" in lines
    assert lines[-1] == "  .venv/bin/gearfifth --version"
    elsewhere = install(cwd=home).stdout.splitlines()
    assert f"  bash {root}/scripts/install.sh --link" in elsewhere
    assert elsewhere[-1] == f"  {root}/.venv/bin/gearfifth --version"
    assert list(home.iterdir()) == []


def test_link_creates_the_folder_links_every_command_and_says_when_it_is_not_on_path(checkout):
    root, home, _, install = checkout
    result = install("--link")
    assert result.returncode == 0, result.stderr
    folder = home / ".local/bin"
    for name in COMMANDS:
        assert os.readlink(folder / name) == str(root.resolve() / ".venv/bin" / name)
    # The setup leaves out the app extra; .venv/bin/gearfifth-app starts the app once it is added.
    assert not os.path.lexists(folder / "gearfifth-app")
    assert f"{folder} is not on your PATH" in result.stdout
    assert result.stdout.splitlines()[-1] == f"  {folder}/gearfifth --version"

    again = install("--link")
    assert again.returncode == 0, again.stderr
    assert again.stdout.count("Already linked") == len(COMMANDS)


def test_link_on_path_ends_with_the_plain_command(checkout):
    _, home, tools, install = checkout
    result = install("--link", path=f"{tools}:{home}/.local/bin:/usr/bin:/bin")
    assert result.returncode == 0, result.stderr
    assert "not on your PATH" not in result.stdout
    assert result.stdout.splitlines()[-1] == "  gearfifth --version"


def test_link_never_replaces_a_file_that_is_not_its_own_link(checkout, tmp_path):
    root, home, _, install = checkout
    folder = home / ".local/bin"
    folder.mkdir(parents=True)
    (folder / "gearfifth").write_text("someone else's command\n")
    elsewhere = tmp_path / "elsewhere"
    elsewhere.write_text("another program\n")
    (folder / "gearfifth-acp").symlink_to(elsewhere)
    result = install("--link")
    assert result.returncode == 1
    assert (folder / "gearfifth").read_text() == "someone else's command\n"
    assert os.readlink(folder / "gearfifth-acp") == str(elsewhere)
    assert f"{folder / 'gearfifth'} already exists" in result.stderr
    assert f"{folder / 'gearfifth-acp'} already exists" in result.stderr
    assert os.readlink(folder / "gearfifth-server") == str(
        root.resolve() / ".venv/bin/gearfifth-server"
    )
    assert "remove the files named above" in result.stdout
    assert "uv tool uninstall gearfifth removes the ones that uv tool install made" in (
        result.stdout
    )


def test_link_knows_its_own_links_under_another_spelling_of_the_checkout(checkout, tmp_path):
    root, home, _, install = checkout
    assert install("--link").returncode == 0
    alias = tmp_path / "alias"
    alias.symlink_to(root)
    again = install("--link", at=alias, cwd=alias)
    assert again.returncode == 0, again.stderr
    assert again.stdout.count("Already linked") == len(COMMANDS)
    assert not again.stderr


def test_link_replaces_its_links_to_a_checkout_that_was_moved(checkout, tmp_path):
    root, home, _, install = checkout
    assert install("--link").returncode == 0
    moved = tmp_path / "moved"
    root.rename(moved)
    folder = home / ".local/bin"
    assert not (folder / "gearfifth").exists()  # the old links name the old place
    result = install("--link", at=moved, cwd=moved)
    assert result.returncode == 0, result.stderr
    for name in COMMANDS:
        assert os.readlink(folder / name) == str(moved.resolve() / ".venv/bin" / name)
    assert result.stdout.count("no longer there") == len(COMMANDS)


def test_link_keeps_other_links_even_when_they_name_nothing(checkout, tmp_path):
    root, home, _, install = checkout
    folder = home / ".local/bin"
    folder.mkdir(parents=True)
    (folder / "gearfifth").symlink_to(tmp_path / "removed-program")
    other = tmp_path / "other-checkout/.venv/bin"
    other.mkdir(parents=True)
    (other / "gearfifth-acp").write_text("#!/bin/sh\nexit 0\n")
    (folder / "gearfifth-acp").symlink_to(other / "gearfifth-acp")
    result = install("--link")
    assert result.returncode == 1
    assert os.readlink(folder / "gearfifth") == str(tmp_path / "removed-program")
    assert os.readlink(folder / "gearfifth-acp") == str(other / "gearfifth-acp")
    assert result.stderr.count("already exists and is not a link to this checkout") == 2


def test_help_says_the_script_is_for_working_on_gear_fifth(checkout):
    _, home, _, install = checkout
    result = install("--help")
    assert result.returncode == 0
    assert result.stdout.splitlines() == [
        "Usage: bash scripts/install.sh [--link]",
        "Sets up this checkout in .venv for working on Gear Fifth.",
        "  --link  also link the gearfifth commands into ~/.local/bin",
        "",
        "To use Gear Fifth without a checkout, install it with one command instead:",
        "  uv tool install git+https://github.com/Vineet829/gearfifth",
    ]
    assert list(home.iterdir()) == []


def test_unknown_option_stops_before_installing(checkout):
    _, home, _, install = checkout
    result = install("--lnk")
    assert result.returncode == 2
    assert "unknown option --lnk" in result.stderr
    assert list(home.iterdir()) == []
