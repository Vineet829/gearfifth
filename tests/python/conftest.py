"""Shared test settings.

A test that builds a model connection without naming a home would look for saved
keys in the real home folder. Every test uses an empty temporary home instead, as
HOME too, so that no test reads or writes the real ~/.gearfifth, ~/.gear5 or
~/.ollama; tests of a home pass their own. No test reaches a model server that runs
on this computer (local_servers). Every test also finds stand-in clipboard programs
first on PATH, so that nothing a test copies reaches the real clipboard.
"""

import os
import shutil
import subprocess

import pytest
from local_servers import refuse_local_servers

from gearfifth import config, credentials
from gearfifth.execution import sandbox

CLIPBOARD_PROGRAMS = ("pbcopy", "wl-copy", "xclip", "xsel", "clip.exe")


def fake_clipboard(folder, log):
    """Stand-ins for the system's clipboard programs in ``folder``: each appends what
    it is given to ``log``, then a record separator (0x1e)."""
    folder.mkdir(parents=True, exist_ok=True)
    for name in CLIPBOARD_PROGRAMS:
        program = folder / name
        program.write_text(f"#!/bin/sh\ncat >> '{log}'\nprintf '\\036' >> '{log}'\n")
        program.chmod(0o755)
    return folder


@pytest.fixture(autouse=True, scope="session")
def _no_saved_keys_from_the_real_home(tmp_path_factory):
    home = tmp_path_factory.mktemp("no-saved-keys")
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(credentials, "default_home", lambda: home)
        yield


@pytest.fixture(autouse=True, scope="session")
def _sandbox_caches_and_settings_outside_the_real_home(tmp_path_factory):
    """Sandboxed commands keep their caches in a temporary folder, and no test reads
    [sandbox] from the real configuration; tests of these pass their own."""
    caches = tmp_path_factory.mktemp("sandbox-caches")
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(sandbox, "cache_base", lambda home, linux: caches)
        patch.setattr(config, "sandbox_toolchains", lambda home: [])
        yield


@pytest.fixture(autouse=True, scope="session")
def _no_copy_reaches_the_real_clipboard(tmp_path_factory):
    folder = tmp_path_factory.mktemp("clipboard")
    fake_clipboard(folder / "bin", folder / "copied")
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("PATH", f"{folder / 'bin'}{os.pathsep}{os.environ.get('PATH', '')}")
        yield


@pytest.fixture(autouse=True, scope="session")
def _no_real_ollama_models(tmp_path_factory):
    """No test reads the models Ollama downloaded here; tests of them pass their own."""
    folder = tmp_path_factory.mktemp("ollama-models")
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("OLLAMA_MODELS", str(folder))
        yield


@pytest.fixture(autouse=True, scope="session")
def _no_local_model_server_is_reached():
    refuse_local_servers()


@pytest.fixture(autouse=True, scope="session")
def _uv_keeps_its_own_cache():
    """uv finds its cache in the home folder; with a temporary home it keeps the user's
    own, so test_check_wheel works offline as before."""
    if "UV_CACHE_DIR" in os.environ or shutil.which("uv") is None:
        yield
        return
    found = subprocess.run(["uv", "cache", "dir"], capture_output=True, text=True, check=False)
    with pytest.MonkeyPatch.context() as patch:
        if found.returncode == 0 and found.stdout.strip():
            patch.setenv("UV_CACHE_DIR", found.stdout.strip())
        yield


@pytest.fixture(autouse=True)
def _an_empty_temporary_home(_uv_keeps_its_own_cache, tmp_path_factory, monkeypatch):
    """Each test starts with an empty temporary home folder, also for the programs it
    starts that keep HOME."""
    monkeypatch.setenv("HOME", str(tmp_path_factory.mktemp("home")))


@pytest.fixture(autouse=True)
def _no_notices_left_by_another_test():
    """The store's notices are said once per process; each test starts without any."""
    credentials.take_notices()
