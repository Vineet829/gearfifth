#!/usr/bin/env python3
"""Start real VS Code extension tests with isolated user data and no model calls."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--code",
        default=(
            "/Applications/Visual Studio Code.app/Contents/MacOS/Code"
            if sys.platform == "darwin"
            else "code"
        ),
    )
    parser.add_argument("--python", type=Path, default=Path(sys.executable))
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    root = Path(__file__).resolve().parents[1]
    output = args.output.expanduser().absolute()
    output.parent.mkdir(parents=True, exist_ok=True)
    if output.exists():
        raise SystemExit("Use a fresh output path to retain previous validation evidence")
    python = args.python.expanduser().absolute()
    with tempfile.TemporaryDirectory(prefix="g5ext-", dir="/tmp") as temp:
        base = Path(temp)
        home, workspace, user_data, extensions = [
            base / name for name in ("home", "workspace", "user-data", "extensions")
        ]
        for folder in (home, workspace, user_data / "User", extensions):
            folder.mkdir(parents=True)
        (home / ".gearfifth").mkdir()
        (home / ".gearfifth/config.toml").write_text(
            'provider="openai-compatible"\nmodel="offline-extension-host-fixture"\n'
            'endpoint="http://127.0.0.1:1/v1"\nmode="plan"\n'
        )
        (workspace / "README.md").write_text("Isolated Gear Fifth extension startup fixture.\n")
        (user_data / "User/settings.json").write_text(
            json.dumps(
                {
                    "gearfifth.pythonPath": str(python),
                    "telemetry.telemetryLevel": "off",
                    "workbench.startupEditor": "none",
                    "extensions.autoUpdate": False,
                    "update.mode": "none",
                    "security.workspace.trust.enabled": False,
                }
            )
        )
        command = [
            args.code,
            "--new-window",
            "--verbose",
            "--user-data-dir",
            str(user_data),
            "--extensions-dir",
            str(extensions),
            "--disable-extensions",
            "--disable-workspace-trust",
            "--skip-welcome",
            "--skip-release-notes",
            "--extensionDevelopmentPath",
            str(root / "editors/vscode"),
            "--extensionTestsPath",
            str(root / "editors/vscode/test/extension-host.js"),
            str(workspace),
        ]
        env = {**os.environ, "HOME": str(home), "GEARFIFTH_EXTENSION_REPORT": str(output)}
        env.pop("PYTHONPATH", None)
        env.pop("PYTHONHOME", None)
        started = time.monotonic()
        process = subprocess.Popen(
            command,
            env=env,
            cwd=workspace,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            start_new_session=True,
        )
        try:
            stdout, stderr = process.communicate(timeout=45)
        except subprocess.TimeoutExpired:
            os.killpg(process.pid, signal.SIGKILL)
            stdout, stderr = process.communicate(timeout=5)
            if not output.exists():
                output.write_text(json.dumps({"passed": False, "error": "Extension host timeout"}))
        report = (
            json.loads(output.read_text())
            if output.exists()
            else {"passed": False, "error": "Extension host wrote no report"}
        )
        logs = {}
        for pattern in ("logs/**/renderer.log", "logs/**/exthost.log", "logs/**/main.log"):
            for log in user_data.glob(pattern):
                logs[str(log.relative_to(user_data))] = log.read_text(errors="replace")[-32768:]
        report["editor_logs"] = logs
        report.update(
            command=command,
            code_exit=process.returncode,
            elapsed_seconds=time.monotonic() - started,
            stdout=stdout[-32_768:],
            stderr=stderr[-32_768:],
            runner_sha256=hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
            python=str(python),
            isolated_home=True,
            isolated_user_data=True,
        )
        report["passed"] = report["passed"] and process.returncode == 0
        output.write_text(json.dumps(report, indent=2) + "\n")
        print(
            json.dumps(
                {
                    "passed": report["passed"],
                    "checks": report.get("checks", []),
                    "report": str(output),
                }
            )
        )
        return 0 if report["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
