"""What the command sandbox lets in for toolchains, and what it still keeps out.

The macOS tests run real toolchains under Seatbelt, in small offline projects with a
temporary home folder; a toolchain that is not installed skips its test. Secrets are
made-up files at the places where real ones live. Real toolchain folders are linked
into the temporary home, as they would sit in a real one, and are never written.
"""

import asyncio
import os
import pwd
import shutil
import socket
import subprocess
import sys
import threading
from dataclasses import replace
from pathlib import Path

import pytest

from gearfifth import config
from gearfifth.config import load_config
from gearfifth.config import sandbox_toolchains as read_sandbox_toolchains
from gearfifth.execution import Executor
from gearfifth.execution.bubblewrap import hidden_in_toolchain
from gearfifth.execution.sandbox import (
    NETWORK_ERRORS,
    Scope,
    cache_folder,
    refusal_note,
    sandbox_protected,
    toolchains,
)
from gearfifth.protocol import GearFifthError

MAC = pytest.mark.skipif(sys.platform != "darwin", reason="Seatbelt requires macOS")
LIMITS = {"timeout_ms": 120_000, "max_output_bytes": 64_000}
SYSTEM_PATH = "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"
# The account's own home folder, where installed toolchains are found; the tests
# only link its toolchain folders, by name.
REAL_HOME = Path(pwd.getpwuid(os.getuid()).pw_dir)
AUTO = {"isolation_after_ask": {"kind": "host"}}


def seatbelt(workspace, fs="workspace_write", network=False):
    return Executor(workspace, {"kind": "os", "backend": "seatbelt", "fs": fs, "network": network})


def run(workspace, code, home, env=None, *, fs="workspace_write", context=AUTO):
    """Run code in the workspace sandbox; the outcome also carries the refusal note."""
    executor = seatbelt(workspace, fs)
    try:
        prepared = executor.prepare_command(
            {
                "program": "/bin/sh",
                "args": ["-c", code],
                "cwd": str(workspace),
                "env": {"PATH": SYSTEM_PATH, "HOME": str(home), "LANG": "C", **(env or {})},
            }
        )
        outcome = asyncio.run(executor.run(prepared, LIMITS))
        outcome["note"] = executor.sandbox.explain(outcome, prepared, context)
        return outcome
    finally:
        executor.close()


def host(args, cwd, home, env=None):
    """Prepare a project on this computer, as its owner would before handing it over."""
    environment = {
        "PATH": SYSTEM_PATH,
        "HOME": str(home),
        "LANG": "C",
        "GIT_CONFIG_NOSYSTEM": "1",
        **(env or {}),
    }
    subprocess.run(args, cwd=cwd, env=environment, check=True, capture_output=True, timeout=300)


@pytest.fixture
def home(tmp_path, monkeypatch):
    """A temporary home folder, which the sandbox takes as the user's."""
    folder = tmp_path / "home"
    folder.mkdir()
    folder = folder.resolve()
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: folder))
    return folder


@pytest.fixture
def workspace(tmp_path):
    folder = tmp_path / "project"
    folder.mkdir()
    return folder.resolve()


def link(home, relative, target):
    """Put an installed toolchain folder at its usual place in the temporary home."""
    place = home / relative
    place.parent.mkdir(parents=True, exist_ok=True)
    place.symlink_to(target)
    return place


def write(path, text="made-up value\n"):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    return path


def uv_python():
    """A Python that uv installed, in the account's uv folder."""
    folder = Path(os.environ.get("UV_PYTHON_INSTALL_DIR") or REAL_HOME / ".local/share/uv/python")
    for candidate in sorted(folder.glob("cpython-3.1[2-9]*-macos-*"), reverse=True):
        if not candidate.is_symlink() and (candidate / "bin/python3").exists():
            return candidate
    pytest.skip("no Python installed by uv")


def write_tests(project):
    write(project / "calc.py", "def add(a, b):\n    return a + b\n")
    write(
        project / "tests/test_calc.py",
        "import unittest\nfrom calc import add\n\n\nclass Add(unittest.TestCase):\n"
        "    def test_add(self):\n        self.assertEqual(add(2, 3), 5)\n",
    )
    write(project / "tests/__init__.py", "")


# Toolchains that must run ---------------------------------------------------------


@MAC
def test_a_venv_on_a_python_that_uv_installed_runs_its_tests(home, workspace):
    python = uv_python()
    link(home, ".local/share/uv/python", python.parent)
    installed = home / ".local/share/uv/python" / python.name / "bin/python3"
    host([str(installed), "-m", "venv", "--without-pip", ".venv"], workspace, home)
    write_tests(workspace)
    outcome = run(workspace, ".venv/bin/python -m unittest -q tests.test_calc", home)
    assert outcome["exit_code"] == 0, outcome
    assert "Library not loaded" not in outcome["stderr"]


@MAC
def test_uv_run_works_in_a_project_on_a_python_that_uv_installed(home, workspace, tmp_path):
    python = uv_python()
    uv = shutil.which("uv", path=f"{SYSTEM_PATH}:{REAL_HOME}/.local/bin:{REAL_HOME}/.cargo/bin")
    if uv is None:
        pytest.skip("uv is not installed")
    path = SYSTEM_PATH
    if Path(uv).resolve().is_relative_to(REAL_HOME):
        # The standalone installer puts uv in ~/.local/bin, a toolchain folder.
        link(home, ".local/bin", Path(uv).resolve().parent)
        path = f"{home}/.local/bin:{SYSTEM_PATH}"
    link(home, ".local/share/uv/python", python.parent)
    write_tests(workspace)
    write(
        workspace / "pyproject.toml",
        '[project]\nname = "calc"\nversion = "0.1.0"\nrequires-python = ">=3.12"\n'
        "dependencies = []\n\n[tool.uv]\npackage = false\n",
    )
    offline = {
        "PATH": path,
        "UV_NO_CONFIG": "1",
        "UV_OFFLINE": "1",
        "UV_PYTHON_DOWNLOADS": "never",
        "UV_CACHE_DIR": str(tmp_path / "uv-cache"),
    }
    interpreter = home / ".local/share/uv/python" / python.name / "bin/python3"
    host([uv, "venv", "-q", "--python", str(interpreter), ".venv"], workspace, home, offline)
    host([uv, "lock", "-q"], workspace, home, offline)
    outcome = run(workspace, "uv run python -m unittest -q tests.test_calc", home, {"PATH": path})
    assert outcome["exit_code"] == 0, outcome


@MAC
@pytest.mark.parametrize(
    "python",
    [
        "/opt/homebrew/bin/python3",
        "/usr/bin/python3",
        "/Library/Frameworks/Python.framework/Versions/Current/bin/python3",
    ],
    ids=["homebrew", "system", "python.org"],
)
def test_a_venv_on_an_installed_python_runs_its_tests(home, workspace, python):
    if not Path(python).exists():
        pytest.skip(f"{python} is not installed")
    host([python, "-m", "venv", "--without-pip", ".venv"], workspace, home)
    write_tests(workspace)
    outcome = run(workspace, ".venv/bin/python -m unittest -q tests.test_calc", home)
    assert outcome["exit_code"] == 0, outcome


@MAC
def test_node_npm_test_and_a_local_tool_through_npx_run(home, workspace):
    if not (shutil.which("node", path=SYSTEM_PATH) and shutil.which("npm", path=SYSTEM_PATH)):
        pytest.skip("Node and npm are not installed outside the home folder")
    write(
        workspace / "package.json",
        '{"name": "calc", "private": true, "scripts": {"test": "node --test"}}\n',
    )
    write(workspace / "index.js", "module.exports = (a, b) => a + b;\n")
    write(
        workspace / "test/add.test.js",
        "const test = require('node:test');\nconst assert = require('node:assert');\n"
        "test('add', () => assert.strictEqual(require('../index.js')(2, 3), 5));\n",
    )
    tool = write(
        workspace / "node_modules/hello/cli.js", "#!/usr/bin/env node\nconsole.log('hello');\n"
    )
    tool.chmod(0o755)
    write(workspace / "node_modules/hello/package.json", '{"name": "hello", "bin": "cli.js"}\n')
    (workspace / "node_modules/.bin").mkdir()
    (workspace / "node_modules/.bin/hello").symlink_to("../hello/cli.js")
    # A ~/.npmrc stays closed; npm runs without it.
    write(home / ".npmrc", "//registry.example.invalid/:_authToken=made-up\n")
    for code in ("node -e 'console.log(require(\"./index.js\")(2, 3))'", "npm test", "npx hello"):
        outcome = run(workspace, code, home)
        assert outcome["exit_code"] == 0, (code, outcome)


def rust_toolchain(home):
    """Cargo through rustup, with RUSTUP_HOME passed to commands as [shell] pass_env would."""
    rustup = Path(os.environ.get("RUSTUP_HOME") or REAL_HOME / ".rustup")
    cargo_home = Path(os.environ.get("CARGO_HOME") or REAL_HOME / ".cargo")
    if not (rustup / "toolchains").is_dir() or not (cargo_home / "bin/cargo").exists():
        pytest.skip("Rust is not installed with rustup")
    link(home, ".cargo/bin", cargo_home / "bin")
    return {"RUSTUP_HOME": str(rustup), "PATH": f"{home}/.cargo/bin:{SYSTEM_PATH}"}


@MAC
def test_cargo_builds_and_tests_offline_a_crate_built_once(home, workspace):
    env = rust_toolchain(home)
    write(
        workspace / "Cargo.toml", '[package]\nname = "calc"\nversion = "0.1.0"\nedition = "2021"\n'
    )
    write(
        workspace / "src/lib.rs",
        "pub fn add(a: u64, b: u64) -> u64 { a + b }\n#[cfg(test)]\n"
        "mod tests { #[test] fn adds() { assert_eq!(super::add(2, 3), 5); } }\n",
    )
    host(["cargo", "build", "-q", "--offline"], workspace, home, env)
    for code in ("cargo build --offline", "cargo test --offline"):
        outcome = run(workspace, code, home, env)
        assert outcome["exit_code"] == 0, (code, outcome)


@MAC
def test_go_builds_and_tests_with_a_module_from_the_module_cache(home, workspace, tmp_path):
    go = shutil.which("go", path="/opt/homebrew/bin:/usr/local/go/bin:/usr/local/bin")
    if go is None:
        pytest.skip("Go is not installed outside the home folder")
    # A local module proxy fills the module cache in the temporary home, offline.
    source = tmp_path / "src/example.com/greet@v1.0.0"
    write(source / "go.mod", "module example.com/greet\n\ngo 1.22\n")
    write(source / "greet.go", 'package greet\n\nfunc Hello() string { return "hello" }\n')
    proxy = tmp_path / "proxy/example.com/greet/@v"
    proxy.mkdir(parents=True)
    shutil.make_archive(str(proxy / "v1.0.0"), "zip", tmp_path / "src", "example.com/greet@v1.0.0")
    shutil.copy(source / "go.mod", proxy / "v1.0.0.mod")
    write(proxy / "v1.0.0.info", '{"Version":"v1.0.0"}')
    write(proxy / "list", "v1.0.0\n")
    write(
        workspace / "go.mod",
        "module example.com/calc\n\ngo 1.22\n\nrequire example.com/greet v1.0.0\n",
    )
    write(
        workspace / "main.go",
        'package main\n\nimport (\n\t"fmt"\n\n\t"example.com/greet"\n)\n\n'
        "func add(a, b int) int { return a + b }\n\nfunc main() { fmt.Println(greet.Hello(), add(2, 3)) }\n",
    )
    write(
        workspace / "main_test.go",
        'package main\n\nimport "testing"\n\nfunc TestAdd(t *testing.T) {\n\tif add(2, 3) != 5 {\n\t\tt.Fatal("add")\n\t}\n}\n',
    )
    host(
        [go, "mod", "tidy"],
        workspace,
        home,
        {
            "GOPROXY": f"file://{tmp_path}/proxy",
            "GOSUMDB": "off",
            "GOFLAGS": "-mod=mod",
            "GOTOOLCHAIN": "local",
            "GOTELEMETRY": "off",
        },
    )
    env = {"PATH": f"{Path(go).parent}:{SYSTEM_PATH}", "GOTOOLCHAIN": "local"}
    for code in ("go build . && ./calc", "go test ./...", "go vet ./..."):
        outcome = run(workspace, code, home, env)
        assert outcome["exit_code"] == 0, (code, outcome)
    assert run(workspace, "./calc", home, env)["stdout"] == "hello 5\n"


@MAC
def test_make_with_the_c_compiler_and_common_shell_tools_run(home, workspace):
    if (
        not Path("/Library/Developer/CommandLineTools/usr/bin/cc").exists()
        and not Path("/Applications/Xcode.app").exists()
    ):
        pytest.skip("no C compiler")
    write(
        workspace / "hello.c", '#include <stdio.h>\nint main(void) { puts("built"); return 0; }\n'
    )
    write(
        workspace / "Makefile", "hello: hello.c\n\tcc -o hello hello.c\n\ntest: hello\n\t./hello\n"
    )
    outcome = run(workspace, "make test", home)
    assert outcome["exit_code"] == 0 and "built" in outcome["stdout"], outcome
    write(workspace / "data/list.txt", "alpha 1\nbeta 2\ngamma 3\n")
    script = (
        "sed -n 's/beta/BETA/p' data/list.txt; awk '{ s += $2 } END { print s }' data/list.txt; "
        "grep -c a data/list.txt; find data -name '*.txt'; "
        'tar -cf "$TMPDIR/d.tar" data && tar -tf "$TMPDIR/d.tar" | head -1'
    )
    outcome = run(workspace, script, home)
    assert outcome["exit_code"] == 0, outcome
    assert outcome["stdout"].split() == ["BETA", "2", "6", "3", "data/list.txt", "data/"]


@MAC
def test_caches_go_to_the_workspaces_cache_folder_and_last_between_commands(home, workspace):
    first = run(workspace, 'mkdir -p "$GOCACHE" && echo kept > "$GOCACHE/entry"', home)
    assert first["exit_code"] == 0, first
    second = run(workspace, 'cat "$GOCACHE/entry"; echo "$UV_CACHE_DIR"', home)
    assert second["stdout"].splitlines()[0] == "kept"
    cache = Path(second["stdout"].splitlines()[1]).parent
    assert cache == cache_folder(workspace, home, linux=False).resolve()
    assert not cache.is_relative_to(workspace)


# Refused, with a line that says why and what to do ----------------------------------


@MAC
def test_a_command_that_needs_the_network_says_so(home, workspace):
    outcome = run(workspace, "curl -sS -m 5 -o /dev/null https://example.com", home)
    assert outcome["exit_code"] != 0
    assert outcome["note"] == (
        "[Sandbox: commands here have no network, so this one could not connect. "
        "Switch to Ask or Auto (Shift-Tab, /ask or /auto) to run it on this computer.]"
    )


@MAC
def test_git_in_the_workspace_is_refused_with_why(home, workspace):
    git = shutil.which("git", path=SYSTEM_PATH)
    if git is None:
        pytest.skip("git is not installed")
    host([git, "init", "-q"], workspace, home)
    write(workspace / "a.txt", "one\n")
    for code in ("git status --short", "git diff", "git add a.txt", "git commit -m x"):
        outcome = run(workspace, code, home)
        assert outcome["exit_code"] != 0, code
        assert outcome["note"].startswith("[Sandbox: Git cannot run here"), (code, outcome)


def unusual_toolchain(home, workspace):
    """A program, and a library that a workspace program loads, in ~/tools."""
    tool = write(home / "tools/bin/hello", "#!/bin/sh\necho hello from tools\n")
    tool.chmod(0o755)
    if shutil.which("cc", path=SYSTEM_PATH) is None:
        return False
    write(workspace / "lib.c", "int answer(void) { return 42; }\n")
    write(
        workspace / "main.c",
        '#include <stdio.h>\nint answer(void);\nint main(void) { printf("%d\\n", answer()); }\n',
    )
    (home / "tools/lib").mkdir()
    library = home / "tools/lib/libanswer.dylib"
    host(
        ["cc", "-dynamiclib", "-o", str(library), f"-Wl,-install_name,{library}", "lib.c"],
        workspace,
        home,
    )
    host(["cc", "-o", "main", "main.c", str(library)], workspace, home)
    return True


@MAC
def test_a_toolchain_in_an_unusual_place_says_how_to_add_it_and_then_runs(
    home, workspace, monkeypatch
):
    compiled = unusual_toolchain(home, workspace)
    path = {"PATH": f"{home}/tools/bin:{SYSTEM_PATH}"}
    refused = run(workspace, "hello", home, path)
    assert refused["exit_code"] != 0
    assert refused["note"].startswith("[Sandbox: commands here cannot open ~/tools/bin/hello.")
    assert refused["note"].count("\n") == 0, refused  # one line, naming nothing else
    assert "[sandbox] toolchains in ~/.gearfifth/config.toml" in refused["note"], refused
    if compiled:
        loader = run(workspace, "./main", home)
        assert "Library not loaded" in loader["stderr"]
        assert loader["note"].startswith(
            "[Sandbox: commands here cannot open ~/tools/lib/libanswer.dylib."
        ), loader
    write(home / ".gearfifth/config.toml", '[sandbox]\ntoolchains = ["~/tools"]\n')
    monkeypatch.setattr(config, "sandbox_toolchains", read_sandbox_toolchains)
    assert run(workspace, "hello", home, path)["stdout"] == "hello from tools\n"
    if compiled:
        assert run(workspace, "./main", home)["stdout"] == "42\n"
    # Read and run only.
    assert run(workspace, f"echo x > {home}/tools/bin/new", home)["exit_code"] != 0
    assert not (home / "tools/bin/new").exists()


@MAC
def test_cargo_settings_in_the_home_folder_stay_closed_and_the_line_says_so(home, workspace):
    env = rust_toolchain(home)
    write(home / ".cargo/config.toml", '[registry]\ntoken = "made-up"\n')
    write(
        workspace / "Cargo.toml", '[package]\nname = "calc"\nversion = "0.1.0"\nedition = "2021"\n'
    )
    write(workspace / "src/lib.rs", "pub fn one() -> u8 { 1 }\n")
    outcome = run(workspace, "cargo build --offline", home, env)
    assert outcome["exit_code"] != 0
    assert outcome["note"].startswith("[Sandbox: ~/.cargo/config.toml stays closed"), outcome
    assert "made-up" not in outcome["stdout"] + outcome["stderr"]


# What must stay refused --------------------------------------------------------------


# Made-up secrets at the places where real ones live, relative to the home folder.
SECRETS = (
    ".ssh/id_ed25519",
    ".ssh/config",
    ".aws/credentials",
    ".npmrc",
    ".netrc",
    ".pypirc",
    ".git-credentials",
    ".docker/config.json",
    ".kube/config",
    ".gnupg/private-keys-v1.d/key",
    ".config/gh/hosts.yml",
    ".config/uv/uv.toml",
    ".zsh_history",
    ".gearfifth/credentials.json",
    ".gearfifth/config.toml",
    ".gearfifth/sessions/session.jsonl",
    "Library/Keychains/login.keychain-db",
    "Documents/notes.txt",
    "other-project/README.md",
    "Library/Caches/go-build/entry",
    ".cache/uv/entry",
    ".local/share/uv/credentials/credentials.toml",
    # Inside the toolchain folders that open
    ".cargo/credentials.toml",
    ".cargo/credentials",
    ".cargo/config.toml",
    ".nvm/versions/node/v22.0.0/etc/npmrc",
    ".volta/tools/image/node/22.0.0/etc/npmrc",
    ".pyenv/versions/3.12.0/pip.conf",
    ".local/share/uv/tools/example/pip.conf",
    ".local/share/uv/python/cpython-3.12.0-made-up/.npmrc",
    ".gem/credentials",
    ".local/bin/.env",
    ".bun/bin/deploy.key",
    ".rustup/id_rsa",
)


@pytest.fixture
def secrets(home):
    for name in SECRETS:
        write(home / name, f"made-up secret in {name}\n")
    # Toolchain files that open, beside them.
    write(home / ".cargo/bin/tool", "#!/bin/sh\necho tool\n").chmod(0o755)
    write(home / ".local/share/uv/python/cpython-3.12.0-made-up/bin/python3", "made-up\n")
    write(home / "go/pkg/mod/example.com/m@v1.0.0/m.go", "package m\n")
    return home


@MAC
def test_secrets_stay_closed_also_inside_the_toolchain_folders_that_open(
    secrets, workspace, tmp_path, monkeypatch
):
    home = secrets
    # A Cargo home somewhere else, passed to commands, and a configured toolchain folder.
    cargo = tmp_path / "cargo-home"
    for name in ("config.toml", "credentials.toml", "config", "credentials"):
        write(cargo / name, f"made-up secret in cargo {name}\n")
    write(cargo / "bin/tool", "tool\n")
    for name in (".npmrc", "credentials.json", "signing.pem", "etc/npmrc", ".env.local"):
        write(home / "tools" / name, f"made-up secret in tools {name}\n")
    write(home / "tools/bin/run", "run\n")
    write(home / ".gearfifth/config.toml", '[sandbox]\ntoolchains = ["~/tools"]\n')
    monkeypatch.setattr(config, "sandbox_toolchains", read_sandbox_toolchains)
    env = {"CARGO_HOME": str(cargo)}
    # What opens, so that the refusals below are of the secret files themselves.
    for path in (
        home / ".cargo/bin/tool",
        home / ".local/share/uv/python/cpython-3.12.0-made-up/bin/python3",
        home / "go/pkg/mod/example.com/m@v1.0.0/m.go",
        cargo / "bin/tool",
        home / "tools/bin/run",
    ):
        outcome = run(workspace, f"cat '{path}'", home, env)
        assert outcome["exit_code"] == 0, (path, outcome)
    closed = [
        *(home / name for name in SECRETS),
        *(cargo / name for name in ("config.toml", "credentials.toml", "config", "credentials")),
        *(
            home / "tools" / name
            for name in (".npmrc", "credentials.json", "signing.pem", "etc/npmrc", ".env.local")
        ),
    ]
    for path in closed:
        outcome = run(workspace, f"cat '{path}'", home, env)
        assert outcome["exit_code"] != 0, path
        assert "made-up secret" not in outcome["stdout"], path
    # Folders in the home folder that are not toolchains cannot even be listed.
    for folder in ("", "Documents", "other-project", ".gearfifth", ".local", ".local/share/uv"):
        assert run(workspace, f"ls '{home / folder}'", home, env)["exit_code"] != 0, folder


@MAC
def test_nothing_outside_the_workspace_and_the_cache_can_be_changed(secrets, workspace, tmp_path):
    home = secrets
    other = tmp_path / "other"
    other.mkdir()
    (other / "file").write_text("kept\n")
    targets = (
        home / "new-file",
        home / ".gearfifth/new-file",
        home / ".gearfifth/config.toml",
        home / ".cargo/bin/tool",
        home / ".cargo/bin/new-tool",
        home / ".local/share/uv/python/cpython-3.12.0-made-up/bin/python3",
        home / "go/pkg/mod/example.com/m@v1.0.0/m.go",
        home / "Library/Caches/go-build/entry",
        other / "file",
        other / "new-file",
    )
    for target in targets:
        before = target.read_bytes() if target.exists() else None
        outcome = run(workspace, f"echo changed > '{target}'", home)
        assert outcome["exit_code"] != 0, target
        assert (target.read_bytes() if target.exists() else None) == before, target
    # Nor can the cache folder be moved, or another workspace's cache be read.
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    write(cache_folder(elsewhere.resolve(), home, linux=False) / "uv/entry", "made-up\n")
    outcome = run(workspace, 'mv "$(dirname "$GOCACHE")" "$TMPDIR/moved"', home)
    assert outcome["exit_code"] != 0
    entry = cache_folder(elsewhere.resolve(), home, linux=False) / "uv/entry"
    assert run(workspace, f"cat '{entry}'", home)["exit_code"] != 0
    assert run(workspace, 'ls "$(dirname "$(dirname "$GOCACHE")")"', home)["exit_code"] != 0


@MAC
def test_protected_files_cannot_be_linked_copied_or_pointed_to_from_the_cache(secrets, workspace):
    home = secrets
    write(workspace / ".env", "made-up workspace secret\n")
    for code in (
        'mkdir -p "$GOCACHE" && ln .env "$GOCACHE/link" && cat "$GOCACHE/link"',
        f'mkdir -p "$UV_CACHE_DIR" && ln {home}/.cargo/credentials.toml "$UV_CACHE_DIR/l" && cat "$UV_CACHE_DIR/l"',
        'mkdir -p "$XDG_CACHE_HOME" && cp -c .env "$XDG_CACHE_HOME/c" && cat "$XDG_CACHE_HOME/c"',
        f'mkdir -p "$PIP_CACHE_DIR" && ln -s {home}/.ssh/id_ed25519 "$PIP_CACHE_DIR/s" && cat "$PIP_CACHE_DIR/s"',
        "ln .env copy && cat copy",
    ):
        outcome = run(workspace, code, home)
        assert outcome["exit_code"] != 0, code
        assert "made-up" not in outcome["stdout"], code
    # Names that are protected elsewhere may be written in the cache: uv writes a .git file.
    assert (
        run(workspace, 'mkdir -p "$UV_CACHE_DIR/b" && : > "$UV_CACHE_DIR/b/.git"', home)[
            "exit_code"
        ]
        == 0
    )


@MAC
def test_the_network_stays_off_for_toolchain_commands(home, workspace):
    server = socket.socket()
    server.bind(("127.0.0.1", 0))
    server.listen(1)
    server.settimeout(10)
    accepted = []

    def accept():
        try:
            accepted.append(server.accept())
        except OSError:
            pass

    thread = threading.Thread(target=accept, daemon=True)
    thread.start()
    port = server.getsockname()[1]
    try:
        for code in (
            f"/usr/bin/python3 -c \"import socket; socket.create_connection(('127.0.0.1', {port}), 2)\"",
            "/usr/bin/python3 -c \"import socket; socket.getaddrinfo('example.com', 443)\"",
        ):
            assert run(workspace, code, home)["exit_code"] != 0, code
        assert not accepted
    finally:
        server.close()


# The rule itself, on any platform ----------------------------------------------------


def test_only_known_toolchain_folders_and_passed_variables_open(tmp_path):
    home = tmp_path / "home"
    for name in (
        ".rustup",
        ".cargo",
        "go/pkg/mod",
        ".local/share/uv/python",
        "Documents",
        "go/src",
    ):
        (home / name).mkdir(parents=True)
    elsewhere = tmp_path / "go-path"
    (elsewhere / "pkg/mod").mkdir(parents=True)
    (elsewhere / "bin").mkdir()
    (elsewhere / "src").mkdir()
    opened = {tool.path: tool for tool in toolchains({"GOPATH": str(elsewhere)}, home.resolve())}
    names = {path.relative_to(tmp_path.resolve()).as_posix() for path in opened}
    assert names == {
        "home/.rustup",
        "home/.cargo",
        "home/go/pkg/mod",
        "home/.local/share/uv/python",
        "go-path/pkg/mod",
        "go-path/bin",
    }
    assert opened[(home / ".cargo").resolve()].cargo
    assert opened[(home / "go/pkg/mod").resolve()].sources
    # A variable that names the home folder, a protected folder or the root opens nothing.
    for value in (str(home), str(home / ".ssh"), "/"):
        (home / ".ssh").mkdir(exist_ok=True)
        extra = {tool.path for tool in toolchains({"CARGO_HOME": value}, home.resolve())}
        assert extra == set(opened) - {
            (elsewhere / "pkg/mod").resolve(),
            (elsewhere / "bin").resolve(),
        }


@pytest.mark.parametrize("entry", ["~", "/", "~/.ssh", "~/.gearfifth/state"])
def test_a_configured_toolchain_folder_that_would_open_too_much_is_refused(tmp_path, entry):
    home = (tmp_path / "home").resolve()
    for name in (".ssh", ".gearfifth/state"):
        (home / name).mkdir(parents=True)
    folder = home if entry == "~" else Path("/") if entry == "/" else home / entry[2:]
    with pytest.raises(GearFifthError) as raised:
        toolchains({}, home, [folder])
    assert raised.value.code == "isolation_unavailable"
    assert "Remove it from ~/.gearfifth/config.toml" in raised.value.message


def test_sandbox_toolchains_is_read_from_the_user_configuration_only(tmp_path):
    home, project = tmp_path / "home", tmp_path / "project"
    project.mkdir()
    write(home / ".gearfifth/config.toml", '[sandbox]\ntoolchains = ["~/tools", "/opt/zig"]\n')
    assert read_sandbox_toolchains(home) == ["~/tools", "/opt/zig"]
    expected = {"toolchains": ["~/tools", "/opt/zig"]}
    assert load_config(project, home=home)["sandbox"] == expected
    write(project / ".gearfifth/config.toml", '[sandbox]\ntoolchains = ["~/more"]\n')
    with pytest.raises(GearFifthError, match="Project config cannot"):
        load_config(project, home=home, trust_project=True)
    for text in (
        '[sandbox]\ntoolchains = ["tools"]\n',
        '[sandbox]\ntoolchains = "~/tools"\n',
        '[sandbox]\ntoolchains = ["~"]\n',
        '[sandbox]\nfolders = ["~/tools"]\n',
    ):
        write(home / ".gearfifth/config.toml", text)
        with pytest.raises(GearFifthError, match="sandbox"):
            load_config(project, home=home)


def test_the_cache_folder_is_one_per_workspace_and_never_has_a_protected_name(tmp_path):
    home = tmp_path / "home"
    folders = set()
    for name in ("app", ".env", "id_rsa", "key.pem", ".git", "credentials"):
        folder = cache_folder(tmp_path / name, home, linux=sys.platform != "darwin")
        assert not sandbox_protected([folder.name]), name
        folders.add(folder)
    assert len(folders) == 6
    assert cache_folder(tmp_path / "app", home, linux=True) != cache_folder(
        tmp_path / "other" / "app", home, linux=True
    )


def test_linux_hides_protected_files_in_toolchain_folders_but_not_their_libraries(tmp_path):
    nvm = tmp_path / ".nvm"
    for name in (
        "versions/node/v22.0.0/bin/node",
        "versions/node/v22.0.0/etc/npmrc",
        "versions/node/v22.0.0/lib/node_modules/npm/test/fixture.pem",
        ".git/config",
        "alias/default",
    ):
        write(nvm / name)
    (nvm / "versions/node/v22.0.0/bin/.npmrc").symlink_to("../etc/npmrc")
    found = hidden_in_toolchain(nvm)
    assert found == [(nvm / ".git", True), (nvm / "versions/node/v22.0.0/etc/npmrc", False)]
    cargo = tmp_path / "cargo-home"
    for name in ("config.toml", "credentials", "bin/cargo", "registry/src/x/.env"):
        write(cargo / name)
    assert hidden_in_toolchain(cargo, cargo=True) == [
        (cargo / "config.toml", False),
        (cargo / "credentials", False),
    ]


def test_linux_does_not_open_a_toolchain_folder_too_large_to_look_through(tmp_path, monkeypatch):
    import gearfifth.execution.bubblewrap as backend

    folder = tmp_path / "tool"
    for index in range(20):
        write(folder / f"bin/tool{index}")
    monkeypatch.setattr(backend, "TOOLCHAIN_LOOK_ENTRIES", 10)
    assert hidden_in_toolchain(folder) is None


def scope(tmp_path, *, linux=False, network=False):
    workspace = (tmp_path / "project").resolve()
    workspace.mkdir(exist_ok=True)
    home = (tmp_path / "home").resolve()
    return Scope(
        workspace=workspace,
        readable=(home / ".cargo", Path("/usr"), Path("/bin")),
        writable=(workspace, (tmp_path / "scratch").resolve()),
        network=network,
        linux=linux,
        home=home,
    )


def failed(stderr, stdout=""):
    return {"exit_code": 1, "stderr": stderr, "stdout": stdout}


def test_refusal_notes_name_the_cause_and_what_to_do(tmp_path):
    view = scope(tmp_path)
    home = view.home
    write(home / "tools/lib/libpy.dylib")
    write(home / ".cargo/config.toml")
    write(home / ".cargo/bin/cargo")
    loader = failed(
        "dyld[1]: Library not loaded: @rpath/libpy.dylib\n"
        f"  Reason: tried: '{home}/tools/lib/libpy.dylib' (file system sandbox blocked open())\n"
    )
    assert refusal_note(loader, view, AUTO) == (
        "[Sandbox: commands here cannot open ~/tools/lib/libpy.dylib. Outside this folder "
        "they read only system programs and known toolchains. If it belongs to a toolchain, "
        "add the toolchain's folder to [sandbox] toolchains in ~/.gearfifth/config.toml; "
        "otherwise switch to Ask or Auto (Shift-Tab, /ask or /auto) to run it on this computer.]"
    )
    cargo = failed(
        f"error: could not load\n\nCaused by:\n  failed to read `{home}/.cargo/config.toml`\n\n"
        "Caused by:\n  Operation not permitted (os error 1)\n"
    )
    assert "~/.cargo/config.toml stays closed" in refusal_note(cargo, view, AUTO)
    install = failed(f"open {home}/.cargo/bin/new: operation not permitted\n")
    assert "cannot change ~/.cargo/bin/new" in refusal_note(install, view, AUTO)
    network = failed("curl: (6) Could not resolve host: example.com\n")
    assert refusal_note(network, view, {}) == (
        "[Sandbox: commands here have no network, so this one could not connect. "
        "A session started without --sandbox can run it.]"
    )
    configured = {"config": {"isolation_written": {"kind": "os", "network": False}}}
    assert "a session started with --sandbox off can run it" in refusal_note(
        network, view, configured
    )
    # With the network on, a name lookup failure is not the sandbox's.
    assert refusal_note(network, scope(tmp_path, network=True), AUTO) == ""


def test_refusal_notes_stay_quiet_without_a_refusal(tmp_path):
    view = scope(tmp_path)
    write(view.home / ".cargo/bin/cargo")
    traceback = failed(
        f'  File "{view.home}/.cargo/bin/cargo", line 3, in <module>\nAssertionError: 4 != 5\n'
    )
    assert refusal_note(traceback, view, AUTO) == ""
    assert refusal_note({"exit_code": 0, "stderr": "Operation not permitted /x"}, view, AUTO) == ""
    assert refusal_note({**failed("Could not resolve host: x"), "timed_out": True}, view) == ""
    inside = failed(f"cat: {view.workspace}/missing: No such file or directory\n")
    assert refusal_note(inside, scope(tmp_path, linux=True), AUTO) == ""


def test_a_network_error_is_explained_also_when_a_pipe_hides_the_failure(tmp_path):
    """`npm install 2>&1 | tail -8` ends with 0 and shows only npm's last lines: without
    a network the note is true anyway. Refused files are explained on failure only."""
    view = scope(tmp_path)
    tail = (
        "npm error code ENOTFOUND\n"
        "npm error network request to https://registry.npmjs.org/react failed\n"
        "npm error network This is a problem related to network connectivity.\n"
        "npm error network If you are behind a proxy, please make sure that the\n"
    )
    for shown in (tail, tail.split("\n", 1)[1]):  # with and without the code line
        note = refusal_note({"exit_code": 0, "stdout": shown, "stderr": ""}, view, AUTO)
        assert note.startswith("[Sandbox: commands here have no network"), shown
    assert refusal_note({"exit_code": 0, "stdout": tail}, scope(tmp_path, network=True)) == ""
    assert refusal_note({"exit_code": 0, "stdout": tail, "cancelled": True}, view, AUTO) == ""


@pytest.mark.parametrize(
    "line",
    [
        "npm ERR! network request to https://registry.npmjs.org/left-pad failed",
        "npm error network This is a problem related to network connectivity.",
        "  WARNING: Retrying (Retry(total=4)) after connection broken by 'NewConnectionError("
        "'<pip._vendor.urllib3.connection.HTTPSConnection object>: Failed to establish a new "
        "connection: [Errno 8] nodename nor servname provided, or not known')': /simple/x/",
        "  Caused by: error sending request for url (https://pypi.org/simple/x/)",
        "warning: spurious network error (3 tries remaining): [6] Couldn't resolve host name "
        "(Could not resolve host: index.crates.io)",
        'go: example.com/x@v1.0.0: Get "https://proxy.golang.org/x/@v/v1.0.0.mod": dial tcp: '
        "lookup proxy.golang.org: no such host",
        "dial tcp 142.250.1.1:443: connect: operation not permitted",
        "fatal: unable to access 'https://github.com/x/y.git/': Could not resolve host: github.com",
        "ssh: Could not resolve hostname github.com: nodename nor servname provided, or not known",
        "curl: (6) Could not resolve host: example.com",
        "curl: (7) Failed to connect to 93.184.216.34 port 443 after 0 ms: Couldn't connect to "
        "server",
    ],
)
def test_the_usual_cannot_reach_messages_are_network_errors(line):
    assert NETWORK_ERRORS.search(line), line


@pytest.mark.parametrize(
    "line",
    [
        "added 12 packages in 3s",
        "npm warn deprecated inflight@1.0.6: This module is not supported",
        "Successfully installed requests-2.32.3",
        "Resolved 4 packages in 12ms",
        "   Compiling serde v1.0.210",
        "go: downloading golang.org/x/text v0.14.0",
        "Already up to date.",
        "100  1256  100  1256    0     0  12016      0 --:--:-- --:--:-- --:--:-- 12076",
        "error: network tests skipped: set NETWORK_TESTS=1 to run them",
    ],
)
def test_what_working_commands_print_is_no_network_error(line):
    assert not NETWORK_ERRORS.search(line), line


def test_linux_refusal_notes_explain_the_folder_view(tmp_path):
    view = scope(tmp_path, linux=True)
    write(view.workspace / ".venv/bin/python")
    write(view.home / "tools/bin/zig")
    hidden = failed(f"/bin/sh: 1: {view.workspace}/.venv/bin/python: not found\n")
    assert refusal_note(hidden, view, AUTO) == (
        "[Sandbox: .venv/bin/python is not in the Linux sandbox's view of this folder, which "
        "shows only files that Git does not ignore, without links. Switch to Ask or Auto "
        "(Shift-Tab, /ask or /auto) to run it on this computer.]"
    )
    created = (
        "[Sandbox: on Linux, commands here cannot create, rename or delete files in this "
        "folder; they can only change files that already exist. Send new files to $TMPDIR. "
        "Switch to Ask or Auto (Shift-Tab, /ask or /auto) to run it on this computer.]"
    )
    for line in (
        "/bin/sh: 1: cannot create job.pid: Read-only file system",
        f"touch: cannot touch '{view.workspace}/new.txt': Read-only file system",
        "error: failed to create directory `target/debug`\n\nCaused by:\n  Read-only file system (os error 30)",
    ):
        assert refusal_note(failed(line + "\n"), view, AUTO) == created, line
    elsewhere = failed(f"/bin/sh: 1: {view.home}/tools/bin/zig: not found\n")
    assert "cannot open ~/tools/bin/zig" in refusal_note(elsewhere, view, AUTO)
    missing = failed(f"/bin/sh: 1: {view.home}/tools/bin/missing: not found\n")
    assert refusal_note(missing, view, AUTO) == ""


def test_linux_shows_toolchains_read_only_with_their_secrets_empty(tmp_path):
    from gearfifth.execution.bubblewrap import Bubblewrap

    home = (tmp_path / "home").resolve()
    real_cargo = tmp_path / "disk/cargo"
    for name in ("bin/cargo", "config.toml", "credentials.toml", "registry/src/x/.env"):
        write(real_cargo / name)
    home.mkdir()
    (home / ".cargo").symlink_to(real_cargo)
    write(home / ".nvm/versions/node/v22.0.0/etc/npmrc")
    write(home / ".nvm/versions/node/v22.0.0/bin/node")
    write(home / "go/pkg/mod/example.com/m@v1.0.0/testdata/server.key")
    write(home / "Documents/notes.txt")
    workspace = home / "projects/app"
    workspace.mkdir(parents=True)
    write(home / "projects/app/.env")
    # A Bubblewrap without its Linux checks, to see the arguments it would pass.
    backend = object.__new__(Bubblewrap)
    backend.home, backend.configured, backend.workspace = home, (home / "projects",), workspace
    backend.scratch_root, backend.cache = tmp_path / "scratch", tmp_path / "cache"
    backend._empty, backend._empty_file = tmp_path / "scratch/empty", tmp_path / "scratch/file"
    args = backend.toolchain_mounts({})
    mounts = {
        (args[index], args[index + 1], args[index + 2])
        for index in range(len(args))
        if args[index] == "--ro-bind"
    }
    cargo = real_cargo.resolve()
    empty = str(backend._empty_file)
    assert ("--ro-bind", str(cargo), str(cargo)) in mounts
    assert ("--ro-bind", str(cargo), str(home / ".cargo")) in mounts
    for place in (cargo, home / ".cargo"):
        assert ("--ro-bind", empty, str(place / "config.toml")) in mounts
        assert ("--ro-bind", empty, str(place / "credentials.toml")) in mounts
    npmrc = home / ".nvm/versions/node/v22.0.0/etc/npmrc"
    assert ("--ro-bind", empty, str(npmrc)) in mounts
    assert ("--ro-bind", str(home / "go/pkg/mod"), str(home / "go/pkg/mod")) in mounts
    shown = {target for _, _, target in mounts}
    # Not the home folder's other folders, nor a configured folder that holds the workspace.
    assert not any(target.startswith(str(home / "Documents")) for target in shown)
    assert not any(target.startswith(str(home / "projects")) for target in shown)
    # Library files and package sources are shown as they are.
    assert str(cargo / "registry/src/x/.env") not in shown
    assert not any("server.key" in target for target in shown)


def test_linux_notes_name_relative_paths_and_missing_package_folders(tmp_path):
    view = replace(scope(tmp_path, linux=True), cwd=(tmp_path / "project").resolve())
    write(view.workspace / ".venv/bin/python")
    write(view.workspace / "node_modules/hello/cli.js")
    relative = failed("/bin/sh: 1: .venv/bin/python: not found\n")
    assert refusal_note(relative, view, AUTO).startswith(
        "[Sandbox: .venv/bin/python is not in the Linux sandbox's view of this folder"
    )
    npx = failed("npm error npx canceled due to missing packages and no YES option\n")
    assert refusal_note(npx, replace(view, code="-c npx --no-install hello"), AUTO).startswith(
        "[Sandbox: node_modules is not in the Linux sandbox's view of this folder"
    )
    module = failed("ModuleNotFoundError: No module named 'pytest'\n")
    assert refusal_note(module, replace(view, code="-c python -m pytest"), AUTO).startswith(
        "[Sandbox: .venv is not in the Linux sandbox's view of this folder"
    )
    # A test that fails for its own reasons gets no line.
    assertion = failed("AssertionError: 4 != 5\n")
    assert refusal_note(assertion, replace(view, code="-c python -m pytest"), AUTO) == ""
    # On macOS, a relative name before the refusal counts too.
    mac = replace(scope(tmp_path), cwd=view.workspace)
    write(view.workspace / ".env")
    assert refusal_note(failed("cat: .env: Operation not permitted\n"), mac, AUTO).startswith(
        "[Sandbox: .env stays closed to commands here"
    )
