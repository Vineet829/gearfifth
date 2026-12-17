#!/usr/bin/env python3
"""Build and test a fresh wheel outside the checkout with pinned validation deps, and
install it as a uv tool, as users install it."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import tempfile
import time
import zipfile
from pathlib import Path

from runtime_provenance import package_manifest, runtime_provenance


def sha256(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def source_commit(root):
    """The commit of the git checkout at ``root``, or None outside one, as in an export
    or the sdist; source_before identifies the source files either way."""
    try:
        found = subprocess.run(
            ["git", "rev-parse", "--show-toplevel", "HEAD"],
            cwd=root,
            capture_output=True,
            text=True,
        )
    except OSError:
        return None
    lines = found.stdout.split()
    if found.returncode != 0 or len(lines) != 2 or Path(lines[0]).resolve() != root:
        return None
    return lines[1]


def source_version(root):
    """The version in ``src/gearfifth/__init__.py``, which the package metadata uses."""
    text = (Path(root) / "src/gearfifth/__init__.py").read_text()
    return re.search(r'^__version__ = "([^"]+)"$', text, re.MULTILINE).group(1)


def check_tool_install(root, base, *, uv="uv", python=sys.executable, wheel=None):
    """Install the package as a uv tool, as users install it, and use it from another folder.

    Builds a wheel of ``root`` unless ``wheel`` is given, installs it with ``uv tool
    install`` and the versions in uv.lock, runs ``gearfifth --version`` and a first
    start without a terminal from a folder outside the checkout, then removes it.
    uv's tool and executable folders and the home folder are inside ``base``, so the
    user's own tools, configuration and PATH are not touched; uv's cache is the
    user's own, so the check works offline once that cache holds the packages: each
    uv step that may download is tried offline first. Returns one record per step;
    raises AssertionError with the step's output when one fails.
    """
    root, base = Path(root).resolve(), Path(base)
    tools, commands, home, elsewhere = (
        base / name for name in ("tools", "bin", "home", "elsewhere")
    )
    for folder in (home, elsewhere):
        folder.mkdir(parents=True)
    # The tool's environment must not come from a checkout or a project.
    drop = {"VIRTUAL_ENV", "PYTHONPATH", "PYTHONHOME", "UV_PROJECT_ENVIRONMENT", "CONDA_PREFIX"}
    uv_env = {key: value for key, value in os.environ.items() if key not in drop}
    uv_env.update(
        UV_TOOL_DIR=str(tools), UV_TOOL_BIN_DIR=str(commands), UV_PYTHON_DOWNLOADS="never"
    )
    # Gear Fifth runs as a user starts it: from another folder, with a new home
    # folder and only uv's executable folder and the system folders on PATH.
    user_env = {"HOME": str(home), "PATH": f"{commands}:/usr/bin:/bin", "TERM": "dumb"}
    user_env.update({key: os.environ[key] for key in ("TMPDIR", "LANG") if key in os.environ})
    steps = []

    def run(name, command, *, env, offline=False, expect=0):
        command = [str(item) for item in command]
        attempts = [[command[0], "--offline", *command[1:]], command] if offline else [command]
        for attempt in attempts:
            result = subprocess.run(
                attempt,
                cwd=elsewhere,
                env=env,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=180,
            )
            if result.returncode == expect:
                break
        steps.append(
            {
                "name": name,
                "command": attempt,
                "exit_code": result.returncode,
                "stdout": result.stdout[-8192:],
                "stderr": result.stderr[-8192:],
            }
        )
        assert result.returncode == expect, steps[-1]
        return result

    if wheel is None:
        build = [uv, "build", "--wheel", "--out-dir", base / "dist", root]
        run("build wheel", build, env=uv_env, offline=True)
        (wheel,) = (base / "dist").glob("gearfifth-*.whl")
    locked = base / "locked.txt"
    export = [uv, "export", "--frozen", "--no-dev", "--no-hashes", "--no-emit-project"]
    run("export locked versions", [*export, "--project", root, "-o", locked], env=uv_env)
    install = [uv, "tool", "install", "--python", python, "--constraints", locked, wheel]
    run("uv tool install", install, env=uv_env, offline=True)
    shown = run("gearfifth --version", ["gearfifth", "--version"], env=user_env).stdout
    assert shown == f"gearfifth {source_version(root)}\n", steps[-1]
    first = run("first start without a terminal", ["gearfifth"], env=user_env, expect=2)
    assert first.stderr.startswith("Gear Fifth: No model is set. Run: gearfifth connect\n"), steps[
        -1
    ]
    where = "import gearfifth; print(gearfifth.__file__)"
    found = run("package origin", [tools / "gearfifth/bin/python", "-I", "-c", where], env=user_env)
    assert Path(found.stdout.strip()).resolve().is_relative_to(tools.resolve()), steps[-1]
    run("uv tool uninstall", [uv, "tool", "uninstall", "gearfifth"], env=uv_env)
    assert not any(commands.glob("gearfifth*")), "uv tool uninstall left commands behind"
    return steps


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--python", default=sys.executable)
    parser.add_argument("--uv", default="uv")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    root = Path(__file__).resolve().parents[1]
    output = args.output.expanduser().absolute()
    output.parent.mkdir(parents=True, exist_ok=True)
    if output.exists():
        raise SystemExit("Use a new report path; historical evidence is not overwritten")
    report = {
        "schema": 1,
        "kind": "isolated-installed-wheel",
        "platform": platform.platform(),
        "source_commit": source_commit(root),
        "source_before": package_manifest(root / "src/gearfifth"),
        "pyproject_sha256": sha256(root / "pyproject.toml"),
        "dependency_lock_sha256": sha256(root / "uv.lock"),
        "runner_sha256": sha256(__file__),
        "checks": [],
        "passed": False,
    }
    with tempfile.TemporaryDirectory(prefix="gearfifth-wheel-check-") as temp:
        base = Path(temp)
        home, work, dist, venv = [
            base / name for name in ("home", "outside-checkout", "dist", "venv")
        ]
        home.mkdir()
        work.mkdir()
        env = {**os.environ, "HOME": str(home), "PYTHONNOUSERSITE": "1"}
        env.pop("PYTHONPATH", None)
        env.pop("PYTHONHOME", None)

        def run(name, command, *, cwd=work, timeout=120):
            start = time.monotonic()
            result = subprocess.run(
                [str(item) for item in command],
                cwd=cwd,
                env=env,
                capture_output=True,
                text=True,
                timeout=timeout,
            )
            report["checks"].append(
                {
                    "name": name,
                    "command": [str(item) for item in command],
                    "cwd": str(cwd),
                    "exit_code": result.returncode,
                    "seconds": time.monotonic() - start,
                    "stdout": result.stdout[-32768:],
                    "stderr": result.stderr[-32768:],
                }
            )
            output.write_text(json.dumps(report, indent=2) + "\n")
            if result.returncode:
                raise RuntimeError(f"{name} failed with exit {result.returncode}")
            return result.stdout

        try:
            run("build wheel", [args.uv, "build", "--wheel", "--out-dir", dist, root])
            (wheel,) = dist.glob("gearfifth-*.whl")
            report["wheel"] = {
                "filename": wheel.name,
                "sha256": sha256(wheel),
                "bytes": wheel.stat().st_size,
            }
            with zipfile.ZipFile(wheel) as archive:
                report["wheel"]["manifest"] = [
                    {
                        "path": name,
                        "bytes": len(archive.read(name)),
                        "sha256": hashlib.sha256(archive.read(name)).hexdigest(),
                    }
                    for name in sorted(archive.namelist())
                    if not name.endswith("/")
                ]
            run("isolated venv", [args.uv, "venv", "--python", args.python, venv])
            python = venv / "bin/python"
            requirements = base / "requirements.txt"
            run(
                "export locked validation dependencies",
                [
                    args.uv,
                    "export",
                    "--frozen",
                    "--no-emit-project",
                    "--output-file",
                    requirements,
                    "--project",
                    root,
                ],
            )
            run(
                "install locked validation dependencies",
                [
                    args.uv,
                    "pip",
                    "install",
                    "--python",
                    python,
                    "--require-hashes",
                    "-r",
                    requirements,
                ],
            )
            run(
                "install built wheel",
                [args.uv, "pip", "install", "--python", python, "--no-deps", wheel],
            )
            imported = json.loads(
                run(
                    "verify installed import origins",
                    [
                        python,
                        "-I",
                        "-c",
                        "import gearfifth,json,sys; from pathlib import Path; print(json.dumps({'package':str(Path(gearfifth.__file__).resolve()),'sys_path':sys.path,'python':sys.version}))",
                    ],
                )
            )
            assert Path(imported["package"]).is_relative_to(venv.resolve()), imported
            assert all(
                not Path(item).is_relative_to(root) for item in imported["sys_path"] if item
            ), imported
            report["import_origins"] = imported
            for name in ("gearfifth", "gearfifth-server", "gearfifth-acp"):
                run(f"{name} help", [venv / "bin" / name, "--help"])
            run(
                "installed wheel ACP session and stdio tests",
                [python, "-I", "-m", "pytest", "-q", root / "tests/python/test_acp.py"],
                timeout=60,
            )
            run(
                "installed wheel Python extension SDK tests",
                [python, "-I", "-m", "pytest", "-q", root / "tests/python/test_sdk.py"],
                timeout=60,
            )
            run(
                "installed wheel browser profile and evidence tests",
                [python, "-I", "-m", "pytest", "-q", root / "tests/python/test_browser.py"],
                timeout=60,
            )
            run(
                "installed wheel CLI coding/policy smoke",
                [
                    python,
                    # Ignore user packages and environment overrides, but let the
                    # smoke script import program_env from its own directory.
                    "-Es",
                    root / "scripts/smoke_cli.py",
                    "--binary",
                    venv / "bin/gearfifth",
                    "--case",
                    "coding",
                ],
            )
            run(
                "installed wheel stdio approval and session cleanup tests",
                [
                    python,
                    "-I",
                    "-m",
                    "pytest",
                    "-q",
                    root / "tests/python/test_runtime_server.py",
                    root / "tests/python/test_session.py",
                    "-k",
                    "real_stdio or eof_refuses or protocol_approval or local_commands_reuse_parser or delete_ or cli_prune_accepts_macos_system_alias",
                ],
                timeout=60,
            )
            # The same wheel installed as users install it: as a uv tool.
            report["tool_install"] = check_tool_install(
                root, base / "tool", uv=args.uv, python=args.python, wheel=wheel
            )
            output.write_text(json.dumps(report, indent=2) + "\n")
            # The provenance inspector runs the target entrypoint's interpreter.
            saved_pythonpath = os.environ.pop("PYTHONPATH", None)
            saved_pythonhome = os.environ.pop("PYTHONHOME", None)
            try:
                report["runtime_provenance"] = {
                    name: runtime_provenance(venv / "bin" / name)
                    for name in (
                        "gearfifth",
                        "gearfifth-server",
                        "gearfifth-acp",
                    )
                }
            finally:
                if saved_pythonpath is not None:
                    os.environ["PYTHONPATH"] = saved_pythonpath
                if saved_pythonhome is not None:
                    os.environ["PYTHONHOME"] = saved_pythonhome
            installed = report["runtime_provenance"]["gearfifth"]["source_manifest"]
            assert installed == report["source_before"], (
                "Installed package differs from measured source tree"
            )
            required = {
                "acp.py",
                "acp_content.py",
                "acp_transport.py",
                "sdk.py",
                "sdk_tools.py",
                "browser.py",
                "lsp.py",
                "tools/lsp.py",
                "runtime.py",
                "runtime_settings.py",
                "server.py",
                "client.py",
                "core/teams.py",
                "core/team_storage.py",
                "core/team_worker.py",
                "hooks.py",
            }
            assert required <= {entry["path"] for entry in installed}
            for identity in report["runtime_provenance"].values():
                if identity.get("wheel_sha256") is not None:
                    assert identity["wheel_sha256"] == report["wheel"]["sha256"]
            wheel_sources = {
                item["path"].removeprefix("gearfifth/"): item["sha256"]
                for item in report["wheel"]["manifest"]
                if item["path"].startswith("gearfifth/")
            }
            assert wheel_sources == {item["path"]: item["sha256"] for item in installed}
            report["wheel"]["installed_file_hashes_match"] = True
            report["wheel"]["installer_digest_available"] = all(
                item.get("wheel_sha256") is not None
                for item in report["runtime_provenance"].values()
            )
            report["source_after"] = package_manifest(root / "src/gearfifth")
            assert report["source_before"] == report["source_after"], (
                "Sources changed during validation; rerun after source freeze"
            )
            assert sha256(root / "pyproject.toml") == report["pyproject_sha256"]
            assert sha256(root / "uv.lock") == report["dependency_lock_sha256"]
            report["passed"] = True
            artifacts = output.with_suffix(".artifacts")
            artifacts.mkdir()
            shutil.copy2(wheel, artifacts / wheel.name)
            report["wheel"]["retained_path"] = str(artifacts / wheel.name)
        except BaseException as error:
            report["error"] = {"type": type(error).__name__, "message": str(error)}
        finally:
            output.write_text(json.dumps(report, indent=2) + "\n")
    print(
        json.dumps(
            {"passed": report["passed"], "checks": len(report["checks"]), "report": str(output)}
        )
    )
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
