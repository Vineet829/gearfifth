#!/usr/bin/env python3
"""Background-command contracts through the real CLI and a deterministic local provider."""

import argparse
import json
import subprocess
import sys
import time
from contextlib import contextmanager
from pathlib import Path

from features_cli import ISOLATION_NAME, current, fixture, skip_without_isolation


def eventually(check, timeout=6):
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        last = check()
        if last:
            return last
        time.sleep(0.04)
    raise AssertionError(f"Condition did not become true: {last!r}")


def local(f, *args, success=True):
    result = subprocess.run(
        f.command + ["--json", "jobs", *args],
        env=f.env,
        capture_output=True,
        text=True,
        timeout=8,
    )
    if success:
        assert result.returncode == 0, result.stdout + result.stderr
        return json.loads(result.stdout)
    return result


@contextmanager
def job_fixture(binary):
    with fixture(binary) as f:
        scratch = f.home / "tmp"
        scratch.mkdir()
        f.env["TMPDIR"] = str(scratch) + "/"
        try:
            yield f
        finally:
            # A failed assertion must not leave the fixture's commands running.
            try:
                entries = local(f)["jobs"]
                for entry in entries:
                    if entry["active"]:
                        local(f, entry["id"], "--stop")
                eventually(lambda: not any(j["active"] for j in local(f)["jobs"]))
            except (AssertionError, OSError, subprocess.TimeoutExpired):
                # Every test job also has its own bounded execution deadline.
                pass


def start(f, command, *, timeout=12000, sandbox=False, approve=True):
    selected = []

    def respond(body):
        _, results = current(body)
        if not results:
            return [("background", {"command": command, "timeout_ms": timeout})]
        selected.append(results[-1]["content"])
        return "Background request handled."

    f.server.respond = respond
    # Not --json: under Auto a command that cannot be undone (such as a write outside
    # the folder) is asked too, and the answer comes on standard input.
    flags = ["--sandbox"] if sandbox else []
    f.run(*flags, "feature-background-start", input="y\n" if approve else "n\n")
    assert len(selected) == 1, selected
    try:
        return json.loads(selected[0])
    except json.JSONDecodeError:
        return {"error": selected[0]}


def reconnect_preserves_exact_output_and_does_not_replay(binary):
    for sandbox in [False, True]:
        if sandbox and skip_without_isolation(binary, "reconnect to an isolated job"):
            continue
        with job_fixture(binary) as f:
            rows = [f"item-{i:04d} value-{i * 7919}\n" for i in range(1000)]
            (f.project / "payload").write_text("".join(rows))
            # Linux shell commands may change existing files but not create new
            # ones, and see no file created after they start: the job waits for
            # `release` to become non-empty.
            (f.project / "count").write_text("")
            (f.project / "release").write_text("")
            result = start(
                f,
                "printf 'once\\n' >> count; printf 'ready\\n'; "
                "while [ ! -s release ]; do sleep 0.05; done; "
                'printf \'scratch-ok\\n\' > "$TMPDIR/proof"; cat "$TMPDIR/proof" >&2; cat payload',
                sandbox=sandbox,
            )
            # Host fixtures provide their own private temporary directory too.
            job_id = result["id"]
            live = eventually(
                lambda: (p := local(f, job_id)).get("output", {}).get("text") == "ready\n" and p
            )
            assert live["job"]["active"] and not live["output"]["capture_complete"]
            before = len(f.server.requests)
            shown = f.run("--continue", input="/jobs\n/quit\n")
            assert job_id in shown.stdout and len(f.server.requests) == before
            denied = f.run("--mode", "tdd", "feature-tdd-while-active", success=False)
            assert denied.returncode != 0 and len(f.server.requests) == before
            assert "background jobs" in denied.stdout + denied.stderr
            (f.project / "release").write_text("go\n")
            finished = eventually(lambda: local(f, job_id) if not p_active(f, job_id) else None)
            assert finished["job"]["state"] == "exited" and finished["job"]["exit_code"] == 0, (
                finished
            )
            assert local(f, job_id, "--stream", "stderr")["output"]["text"] == "scratch-ok\n"
            combined, offset = "", 0
            while True:
                page = local(f, job_id, "--offset", str(offset))["output"]
                combined += page["text"]
                if page["next_offset"] is None:
                    break
                offset = page["next_offset"]
            assert combined == "ready\n" + "".join(rows)
            assert (f.project / "count").read_text() == "once\n"

            def recall(body):
                _, results = current(body)
                if not results:
                    return [("jobs", {"id": job_id, "query": "item-0500"})]
                packet = json.loads(results[-1]["content"])
                assert rows[500].strip() in packet["output"]["text"]
                assert len(results[-1]["content"].encode()) <= 4096
                return "Recalled the saved row."

            f.server.respond = recall
            f.run("--mode", "plan", "feature-recall-job")
            assert (f.project / "count").read_text() == "once\n"
            print(
                f"PASS: job survives client exit, retains sandbox scratch, pages and recalls once ({sandbox=})",
                flush=True,
            )


def p_active(f, job_id):
    return local(f, job_id)["job"]["active"]


def cancel_timeout_scope_and_retention(binary):
    with job_fixture(binary) as f:
        result = start(f, "sleep 30 & echo $! > child.pid; printf ready; wait")
        job_id = result["id"]
        eventually(lambda: (f.project / "child.pid").exists())
        child_pid = int((f.project / "child.pid").read_text())
        assert local(f, job_id, "--forget", success=False).returncode != 0
        other = f.project / "other"
        other.mkdir()
        args = [binary, "--workspace", str(other), "--json", "jobs", job_id, "--stop"]
        denied = subprocess.run(args, env=f.env, capture_output=True, text=True, timeout=8)
        assert denied.returncode != 0 and p_active(f, job_id)

        def stop(body):
            _, results = current(body)
            if not results:
                return [("job_stop", {"id": job_id})]
            assert json.loads(results[-1]["content"])["job"]["stop_requested"]
            return "Cancellation requested."

        f.server.respond = stop
        f.run("feature-stop-job", input="y\n")
        eventually(lambda: not p_active(f, job_id))
        assert local(f, job_id)["job"]["state"] == "cancelled"

        def stopped():
            state = subprocess.run(
                ["ps", "-o", "stat=", "-p", str(child_pid)],
                capture_output=True,
                text=True,
            )
            return not state.stdout.strip() or state.stdout.strip().startswith("Z")

        eventually(stopped)
        local(f, job_id, "--forget")
        assert local(f, job_id, success=False).returncode != 0
        timed = start(f, "printf timed; sleep 30", timeout=300)
        eventually(lambda: not p_active(f, timed["id"]))
        assert local(f, timed["id"])["job"]["state"] == "timed_out"
        print(
            "PASS: model cancellation, child cleanup, deadline, project scope and active deletion guard",
            flush=True,
        )


def approval_modes_and_capacity(binary):
    with job_fixture(binary) as f:
        denied = start(f, "touch forbidden", approve=False)
        assert "error" in denied and not (f.project / "forbidden").exists()
        assert local(f)["jobs"] == []
        for mode in ["plan", "tdd"]:

            def respond(body):
                _, results = current(body)
                names = [s["function"]["name"] for s in body["tools"]]
                assert "background" not in names and "job_stop" not in names
                if not results:
                    return [("background", {"command": "touch forbidden"})]
                return "Denied."

            f.server.respond = respond
            f.run("--mode", mode, f"feature-denied-{mode}", success=False)
            assert not (f.project / "forbidden").exists() and local(f)["jobs"] == []
        ids = []
        for _ in range(4):
            ids.append(start(f, "while [ ! -f release ]; do sleep 0.05; done")["id"])
        fifth = start(f, "touch forbidden")
        assert "Four jobs" in fifth["error"] and not (f.project / "forbidden").exists()
        (f.project / "release").touch()
        eventually(lambda: all(not p_active(f, job_id) for job_id in ids))
        print(
            "PASS: explicit approval, read-only/TDD refusal, and four-job quota",
            flush=True,
        )


def sandbox_cannot_widen_and_raw_output_is_bounded(binary):
    if skip_without_isolation(binary, "isolated job scope and output cap"):
        return
    with job_fixture(binary) as f:
        f.env["GEARFIFTH_FIXTURE_SECRET"] = "must-not-reach-worker-command"
        # Linux shell commands may change existing files but not create new ones.
        for name in ("inside", "env-check"):
            (f.project / name).write_text("")
        command = (
            "printf allowed > inside; printf forbidden > ../outside; "
            "printf '%s' \"${GEARFIFTH_FIXTURE_SECRET-unset}\" > env-check; "
            "printf done; exit 7"
        )
        job_id = start(f, command, sandbox=True)["id"]
        eventually(lambda: not p_active(f, job_id))
        info = local(f, job_id)
        assert info["job"]["enforcement"]["kind"] == "os"
        assert info["job"]["exit_code"] == 7 and info["job"]["state"] == "exited"
        assert not (f.project.parent / "outside").exists()
        assert (f.project / "inside").read_text() == "allowed"
        assert (f.project / "env-check").read_text() == "unset"
        denied = {"darwin": "Operation not permitted", "linux": "Read-only file system"}
        assert denied[sys.platform] in local(f, job_id, "--stream", "stderr")["output"]["text"]
        large = start(f, "dd if=/dev/zero bs=1048576 count=10 2>/dev/null", sandbox=True)["id"]
        eventually(lambda: not p_active(f, large))
        packet = local(f, large)
        assert packet["output"]["stored_bytes"] == 8 * 1024 * 1024
        assert packet["output"]["observed_bytes"] == 10 * 1024 * 1024
        assert not packet["output"]["capture_complete"]
        print(
            f"PASS: inherited {ISOLATION_NAME}, environment allowlist, nonzero exit, and 8 MiB stream cap",
            flush=True,
        )


def corrupt_output_and_replay_refusal(binary):
    with job_fixture(binary) as f:
        job_id = start(f, "printf once >> count; printf original")["id"]
        eventually(lambda: not p_active(f, job_id))
        info = local(f, job_id)["job"]
        stream = next((f.home / ".gearfifth/output").glob(f"*/{info['log_id']}/stdout"))
        stream.write_bytes(b"altered")
        packet = local(f, job_id)
        assert packet["job"]["exit_code"] == 0 and "integrity" in packet["output_error"]

        def respond(body):
            _, results = current(body)
            if not results:
                return [("jobs", {"id": job_id})]
            packet = json.loads(results[-1]["content"])
            assert packet["job"]["state"] == "exited" and "integrity" in packet["output_error"]
            return "Original output was damaged."

        f.server.respond = respond
        f.run("feature-corrupt-job")
        request = {
            "home": str(f.home),
            "workspace": str(f.project),
            "id": job_id,
            "launch": {
                "command": {
                    "program": "/bin/sh",
                    "args": ["-c", "printf replay >> count"],
                    "cwd": str(f.project),
                    "env": {},
                },
                "scratch": None,
            },
            "limits": {"timeout_ms": info["timeout_ms"], "max_output_bytes": 4096},
        }
        replay = subprocess.run(
            [binary, "job-worker"],
            input=json.dumps(request) + "\nGO\n",
            env=f.env,
            capture_output=True,
            text=True,
            timeout=8,
        )
        assert replay.returncode != 0 and (f.project / "count").read_text() == "once"
        print(
            "PASS: damaged output retains job status; saved metadata cannot replay a command",
            flush=True,
        )


def main():
    tests = [
        reconnect_preserves_exact_output_and_does_not_replay,
        cancel_timeout_scope_and_retention,
        approval_modes_and_capacity,
        sandbox_cannot_widen_and_raw_output_is_bounded,
        corrupt_output_and_replay_refusal,
    ]
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--binary",
        default=str(Path(__file__).resolve().parents[1] / ".venv/bin/gearfifth"),
    )
    parser.add_argument(
        "--case", choices=["all", *(test.__name__ for test in tests)], default="all"
    )
    args = parser.parse_args()
    binary = str(Path(args.binary).resolve())
    for test in tests:
        if args.case in ("all", test.__name__):
            test(binary)


if __name__ == "__main__":
    main()
