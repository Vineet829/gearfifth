#!/usr/bin/env python3
"""Windows launcher for a Gear Fifth installation and project inside WSL2.

Only Python's standard library is imported on Windows. The application,
providers, private storage and subprocess isolation all run in Linux.
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
from pathlib import PurePosixPath


def wsl_executable() -> str:
    # Avoid a project-local wsl.exe shadowing the Windows system executable.
    return os.environ.get("SystemRoot", r"C:\Windows").rstrip("\\/") + r"\System32\wsl.exe"


def linux_path(value: str) -> str:
    path = PurePosixPath(value)
    if not value.startswith("/") or ".." in path.parts or "\0" in value or "\\" in value:
        raise argparse.ArgumentTypeError("Use an absolute Linux path without parent traversal")
    return str(path)


def launch_arguments(
    distribution: str, root: str, workspace: str, arguments: list[str]
) -> list[str]:
    if not distribution or distribution.startswith("-") or any(c in distribution for c in "\r\n\0"):
        raise ValueError("Expected a WSL distribution name")
    executable = str(PurePosixPath(linux_path(root)) / ".venv/bin/gearfifth")
    workspace = linux_path(workspace)
    return [
        wsl_executable(),
        "--distribution",
        distribution,
        "--cd",
        workspace,
        "--exec",
        executable,
        # The launcher requires a workspace, so Gear Fifth treats it as chosen, not as
        # its current folder by default; a chosen home folder is then warned about.
        "--workspace",
        workspace,
        *arguments,
    ]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--distribution", default="Ubuntu")
    parser.add_argument("--gearfifth-root", required=True, type=linux_path)
    parser.add_argument("--workspace", required=True, type=linux_path)
    parser.add_argument("arguments", nargs=argparse.REMAINDER)
    options = parser.parse_args(argv)
    if os.name != "nt":
        parser.error("This launcher runs on Windows; inside WSL use .venv/bin/gearfifth directly")
    arguments = options.arguments
    if arguments[:1] == ["--"]:
        arguments = arguments[1:]
    try:
        command = launch_arguments(
            options.distribution, options.gearfifth_root, options.workspace, arguments
        )
        probe = subprocess.run(
            [
                wsl_executable(),
                "--distribution",
                options.distribution,
                "--exec",
                "/bin/uname",
                "-r",
            ],
            capture_output=True,
            timeout=30,
            check=True,
        )
        kernel = probe.stdout.decode("utf-8", errors="replace").lower()
        if "wsl2" not in kernel:
            print(
                "Gear Fifth's Windows launcher requires a standard WSL2 kernel. Run: wsl --set-version <distribution> 2",
                file=sys.stderr,
            )
            return 2
        # No shell interpolation: model prompts and paths remain distinct arguments.
        return subprocess.call(command)
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        print(f"Cannot launch Gear Fifth in WSL2: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
