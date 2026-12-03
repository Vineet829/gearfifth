#!/usr/bin/env python3
"""Verify Linux isolation in disposable containers containing only source snapshots."""

from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import subprocess
import tempfile
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TESTS = (
    "tests/python/test_execution.py",
    "tests/python/test_linux_isolation.py",
)


def capture(arguments: list[str], *, timeout=120) -> dict:
    completed = subprocess.run(arguments, capture_output=True, text=True, timeout=timeout, cwd=ROOT)
    return {
        "arguments": arguments,
        "exit_code": completed.returncode,
        "stdout": completed.stdout,
        "stderr": completed.stderr,
    }


def snapshot(destination: Path) -> dict:
    hashes = {}
    sources = [*sorted((ROOT / "src/gearfifth").rglob("*.py")), *[ROOT / name for name in TESTS]]
    for source in sources:
        if source.is_symlink() or any(p.is_symlink() for p in source.parents if p != ROOT):
            raise RuntimeError(f"Snapshot refuses symlinks: {source}")
        relative = source.relative_to(ROOT)
        data = source.read_bytes()
        target = destination / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        hashes[str(relative)] = hashlib.sha256(data).hexdigest()
    return hashes


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--image", default="gearfifth-linux-isolation:local")
    parser.add_argument("--skip-build", action="store_true")
    parser.add_argument(
        "--default-available",
        action="store_true",
        help="Expect namespace creation with the daemon's default container policy",
    )
    options = parser.parse_args()
    report = {
        "created_utc": datetime.now(timezone.utc).isoformat(),
        "source_commit": capture(["git", "rev-parse", "HEAD"])["stdout"].strip(),
        "docker": capture(["docker", "version", "--format", "{{.Server.Os}}/{{.Server.Arch}}"]),
        "default_expected_available": options.default_available,
        "checks": [],
    }
    with tempfile.TemporaryDirectory(prefix="gearfifth-linux-check-") as directory:
        root = Path(directory)
        context, source = root / "image", root / "snapshot"
        context.mkdir()
        source.mkdir()
        shutil.copyfile(ROOT / "scripts/linux_isolation.Dockerfile", context / "Dockerfile")
        if not options.skip_build:
            build = capture(["docker", "build", "-t", options.image, str(context)], timeout=600)
            if build["exit_code"]:
                print(build["stderr"])
                return 1
        report["image"] = capture(
            ["docker", "image", "inspect", options.image, "--format", "{{.Id}}"]
        )
        report["source_sha256"] = snapshot(source)
        base = [
            "docker",
            "run",
            "--rm",
            "--read-only",
            "--network",
            "none",
            "--cpus",
            "2",
            "--memory",
            "512m",
            "--tmpfs",
            "/tmp:rw,exec,nosuid,size=256m",
            "--mount",
            f"type=bind,source={source},target=/snapshot,readonly",
            "-e",
            "PYTHONPATH=/snapshot/src",
            "-e",
            "HOME=/tmp",
        ]
        # Without these variables the tests would skip, not fail, when isolation
        # is unavailable.
        if not options.default_available:
            default = [*base, "-e", "GEARFIFTH_LINUX_EXPECT_UNAVAILABLE=1"]
        else:
            default = [*base, "-e", "GEARFIFTH_LINUX_ISOLATION_REQUIRED=1"]
        report["checks"].append(
            capture(
                [
                    *default,
                    options.image,
                    "python",
                    "-m",
                    "pytest",
                    "-p",
                    "no:cacheprovider",
                    "-o",
                    "asyncio_default_fixture_loop_scope=function",
                    "/snapshot/tests/python/test_linux_isolation.py::test_linux_namespace_capability",
                    "-q",
                    "-s",
                ]
            )
        )
        enabled = [
            *base,
            "-e",
            "GEARFIFTH_LINUX_ISOLATION_REQUIRED=1",
            "--cap-add",
            "SYS_ADMIN",
            "--security-opt",
            "seccomp=unconfined",
            "--security-opt",
            "apparmor=unconfined",
            "--security-opt",
            "systempaths=unconfined",
        ]
        report["environment"] = capture(
            [
                *base,
                options.image,
                "sh",
                "-c",
                "uname -srmo; python --version; bwrap --version; id; python -m pip freeze",
            ]
        )
        report["checks"].append(
            capture(
                [
                    *enabled,
                    options.image,
                    "python",
                    "-W",
                    "error",
                    "-m",
                    "pytest",
                    "-p",
                    "no:cacheprovider",
                    "-o",
                    "asyncio_default_fixture_loop_scope=function",
                    *["/snapshot/" + name for name in TESTS],
                    "-q",
                ]
            )
        )
    options.output.parent.mkdir(parents=True, exist_ok=True)
    options.output.write_text(json.dumps(report, indent=2) + "\n")
    for check in report["checks"]:
        print(check["stdout"], end="")
        print(check["stderr"], end="")
    print(f"Evidence: {options.output}")
    return int(any(check["exit_code"] for check in report["checks"]))


if __name__ == "__main__":
    raise SystemExit(main())
