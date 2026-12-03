#!/usr/bin/env python3
"""Offline binary smoke tests. Install Gear Fifth first; no provider key is needed.

Uses a temporary home/project and a loopback-only HTTP model fixture. Leaves the
developer's config, history and repository untouched. Not a model-quality test.
"""

import argparse
import fcntl
import json
import os
import pty
import select
import signal
import subprocess
import tempfile
import termios
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from program_env import program_env

# Run as `sh -c WRAPPER sh STATE_FOLDER COMMAND...`: records `stty -g` before and
# after COMMAND and its exit status. signals_cli.py uses it too.
WRAPPER = 'd="$1"; shift; stty -g > "$d/before"; "$@"; echo $? > "$d/code"; stty -g > "$d/after"'


def settings(stty):
    """`stty -g` output without PENDIN (0x20000000 in lflag). BSD kernels set that state bit
    whenever a terminal switches back to canonical mode; the next read clears it. It is not a
    setting that Gear Fifth left behind."""
    fields = []
    for field in stty.strip().split(":"):
        if field.startswith("lflag="):
            field = f"lflag={int(field[6:], 16) & ~0x20000000:x}"
        fields.append(field)
    return fields


class Model(BaseHTTPRequestHandler):
    def log_message(self, *_args):
        pass

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        messages = body["messages"]
        start = max(
            i
            for i, m in enumerate(messages)
            if m["role"] == "user"
            and isinstance(m.get("content"), str)
            and m["content"].startswith("smoke-")
        )
        task = messages[start]["content"]
        results = sum(m["role"] == "tool" for m in messages[start:])
        if task == "smoke-timeout":
            action = ("shell", {"command": "true"})
        elif task == "smoke-typeahead":
            if results == 0:
                time.sleep(1.0)  # The user types ahead while the model works.
            action = ("shell", {"command": "touch typed-ahead.txt"}) if results == 0 else None
        elif results == 0:
            action = ("read", {"path": "value.txt"})
        elif results == 1:
            action = ("edit", {"path": "value.txt", "old": "broken", "new": "fixed"})
        elif results == 2 and task == "smoke-build":
            action = ("shell", {"command": "sh check.sh"})
        else:
            action = None
        if action:
            name, arguments = action
            delta = {
                "tool_calls": [
                    {
                        "index": 0,
                        "id": f"call-{results}",
                        "type": "function",
                        "function": {"name": name, "arguments": json.dumps(arguments)},
                    }
                ]
            }
            stop = "tool_calls"
        else:
            delta = {"content": "Finished.\u001b[2J"}
            stop = "stop"
        events = [
            {"choices": [{"index": 0, "delta": delta, "finish_reason": None}]},
            {
                "choices": [{"index": 0, "delta": {}, "finish_reason": stop}],
                "usage": {"prompt_tokens": 12, "completion_tokens": 8},
            },
        ]
        payload = "".join("data: " + json.dumps(e) + "\n\n" for e in events)
        payload += "data: [DONE]\n\n"
        data = payload.encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


def configure(home, endpoint, deadline=5000):
    config = home / ".gearfifth" / "config.toml"
    config.parent.mkdir(exist_ok=True)
    config.write_text(
        'provider = "openai-compatible"\nmodel = "offline-fixture"\n'
        f'endpoint = "{endpoint}"\n'
        f"[limits]\nmax_task_duration_ms = {deadline}\n"
    )


class Terminal:
    """Run a command in the foreground of a pseudo-terminal, as a login shell would.

    A small sh is the session leader and holds the terminal as its controlling
    terminal; it records `stty -g` before and after the command. Output is read
    as it arrives. So the terminal behaves the same whichever launcher the
    installer wrote for gearfifth: a direct interpreter line, or the /bin/sh script
    that uv and pip write for a long interpreter path. Without the wrapper, that
    /bin/sh would become the session leader on macOS, and its exit would wait
    until someone read the terminal's output.
    """

    def __init__(self, command, env, state):
        self.state = state
        for name in ("before", "after", "code"):
            (state / name).unlink(missing_ok=True)
        self.master, slave = pty.openpty()

        def controlling_terminal():
            os.setsid()
            fcntl.ioctl(0, termios.TIOCSCTTY, 0)

        try:
            self.process = subprocess.Popen(
                ["/bin/sh", "-c", WRAPPER, "sh", str(state), *command],
                env=env,
                stdin=slave,
                stdout=slave,
                stderr=slave,
                preexec_fn=controlling_terminal,
            )
        finally:
            os.close(slave)
        self.output = bytearray()

    def pump(self, seconds, done):
        """Read output until done() is true or the time runs out. Return done()."""
        deadline = time.monotonic() + seconds
        while not done():
            left = deadline - time.monotonic()
            if left <= 0:
                return False
            if select.select([self.master], [], [], min(left, 0.05))[0]:
                try:
                    chunk = os.read(self.master, 65536)
                except OSError:  # Linux reports EIO once the terminal has no process left.
                    chunk = b""
                if chunk:
                    self.output.extend(chunk)
                else:
                    time.sleep(0.01)
        return True

    def exited(self):
        return self.process.poll() is not None

    def text(self):
        return self.output.decode(errors="replace")

    def code(self):
        return int((self.state / "code").read_text())

    def settings_restored(self):
        before, after = (self.state / "before").read_text(), (self.state / "after").read_text()
        return settings(before) == settings(after)

    def close(self):
        if self.process.poll() is None:
            try:
                os.killpg(self.process.pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass  # The group has already exited.
            self.pump(5, self.exited)
            self.process.wait()
        os.close(self.master)


def sh_launchers(binary, base):
    """Yield the binary, and the same console script as the /bin/sh launcher that
    uv and pip write when the interpreter path is too long for a direct line."""
    yield "installed launcher", binary
    first, _, rest = Path(binary).read_bytes().partition(b"\n")
    interpreter = first[2:].decode(errors="replace").strip()
    if (
        not first.startswith(b"#!/")
        or not Path(interpreter).name.startswith("python")
        or " " in interpreter
        or "'" in interpreter
    ):
        return  # Already a shell launcher, or not a direct Python console script.
    folder = base.joinpath(*["a-deliberately-long-checkout-folder"] * 6)
    folder.mkdir(parents=True)
    launcher = folder / "gearfifth"
    launcher.write_bytes(
        b"#!/bin/sh\n'''exec' '" + interpreter.encode() + b"' \"$0\" \"$@\"\n' '''\n" + rest
    )
    launcher.chmod(0o755)
    yield f"/bin/sh launcher at a {len(str(launcher))}-character path", str(launcher)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", default=".venv/bin/gearfifth")
    parser.add_argument(
        "--case",
        choices=["all", "coding", "timeout", "terminal", "typeahead", "repl"],
        default="all",
    )
    args = parser.parse_args()
    binary = str(Path(args.binary).resolve(strict=True))
    server = ThreadingHTTPServer(("127.0.0.1", 0), Model)
    worker = threading.Thread(target=server.serve_forever, daemon=True)
    worker.start()
    try:
        with tempfile.TemporaryDirectory(prefix="gearfifth-cli-smoke-") as tmp:
            base = Path(tmp)
            home, project, state = base / "home", base / "project", base / "state"
            for folder in (home, project, state):
                folder.mkdir()
            (project / "AGENTS.md").write_text("Run sh check.sh to verify.\n")
            (project / "value.txt").write_text("broken\n")
            (project / "check.sh").write_text('test "$(cat value.txt)" = fixed\n')
            endpoint = f"http://127.0.0.1:{server.server_port}/v1"
            configure(home, endpoint)
            env = program_env(home)
            command = [binary, "--workspace", str(project)]

            if args.case in ("all", "coding"):
                plan = subprocess.run(
                    command + ["--mode", "plan", "--json", "smoke-plan"],
                    env=env,
                    input="",
                    capture_output=True,
                    text=True,
                    timeout=10,
                )
                assert plan.returncode == 0, plan.stderr
                events = [json.loads(line) for line in plan.stdout.splitlines()]
                assert events, "No JSON events"
                assert (project / "value.txt").read_text() == "broken\n"
                assert "mode_forbidden" in plan.stdout, plan.stdout
                print("PASS: JSON stream is parseable; Plan blocks the attempted edit")

                build = subprocess.run(
                    command + ["--mode", "build", "smoke-build"],
                    env=env,
                    input="y\ny\n",
                    capture_output=True,
                    text=True,
                    timeout=10,
                )
                assert build.returncode == 0, build.stdout + build.stderr
                assert (project / "value.txt").read_text() == "fixed\n"
                assert "last command exit 0" in build.stderr, build.stdout + build.stderr
                assert "\x1b" not in build.stdout + build.stderr, (
                    "Untrusted control sequence reached terminal"
                )
                print("PASS: Approved edit and check run through the real binary")

                resume = subprocess.run(
                    command + ["--continue"],
                    env=env,
                    input="/quit\n",
                    capture_output=True,
                    text=True,
                    timeout=10,
                )
                assert resume.returncode == 0, resume.stdout + resume.stderr
                assert "Resumed session" in resume.stdout, resume.stdout
                assert len(list((home / ".gearfifth/sessions").glob("*.jsonl"))) == 2
                print("PASS: Resume finds the newest session without creating another")

            if args.case in ("all", "timeout"):
                configure(home, endpoint, deadline=300)
                started = time.monotonic()
                process = subprocess.Popen(
                    command + ["--mode", "build", "smoke-timeout"],
                    env=env,
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    start_new_session=True,
                )
                try:
                    # Keep stdin OPEN with no answer. communicate() would close it and hide
                    # blocked approval-input threads by turning the wait into immediate EOF.
                    process.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    os.killpg(process.pid, signal.SIGKILL)
                    stdout, stderr = process.communicate()
                    raise AssertionError(
                        "Deadline did not let unanswered approval exit within 3s:\n"
                        + stdout
                        + stderr
                    ) from None
                else:
                    stdout, stderr = process.communicate()
                assert process.returncode == 1, stdout + stderr
                assert "time limit" in stderr, stdout + stderr
                print(
                    f"PASS: Unanswered approval exits at deadline ({time.monotonic() - started:.2f}s)"
                )

            if args.case in ("all", "terminal"):
                configure(home, endpoint, deadline=350)
                for label, launcher in sh_launchers(binary, base):
                    terminal = Terminal(
                        [launcher, "--workspace", str(project), "--mode", "build", "smoke-timeout"],
                        env,
                        state,
                    )
                    try:
                        assert terminal.pump(3, terminal.exited), (
                            "Deadline did not let unanswered approval exit within 3s:\n"
                            + terminal.text()
                        )
                        assert terminal.code() == 1, terminal.text()
                        assert terminal.settings_restored(), (
                            "Deadline left the terminal in raw mode"
                        )
                    finally:
                        terminal.close()
                    print(
                        "PASS: Terminal settings are restored after unanswered approval timeout"
                        f" ({label})"
                    )

            # The next message typed before the question appears, as a whole line and as one key
            # without Enter: neither may approve an action the user has not seen. A whole line is
            # a task correction, which retires the pending action instead of asking about it; a
            # single key stays in the correction draft, which the approval never reads.
            for typed in (
                [b"yes, and then the docs\r", b"s"] if args.case in ("all", "typeahead") else []
            ):
                configure(home, endpoint, deadline=20000)
                terminal = Terminal(command + ["--mode", "build", "smoke-typeahead"], env, state)
                try:
                    time.sleep(0.3)
                    os.write(terminal.master, typed)
                    if typed.endswith(b"\r"):
                        assert terminal.pump(8, terminal.exited), terminal.text()
                        assert terminal.code() == 0, terminal.text()
                        assert b"reconsider this action" in terminal.output, terminal.text()
                        assert b"allow?" not in terminal.output, (
                            "A retired action still asked for approval"
                        )
                        assert not (project / "typed-ahead.txt").exists(), (
                            "Typed-ahead line approved"
                        )
                        print(
                            "PASS: A line typed before an approval corrects the task and approves nothing"
                        )
                        continue
                    assert terminal.pump(8, lambda: b"allow?" in terminal.output), terminal.text()
                    time.sleep(0.5)
                    assert not terminal.exited(), "The approval did not wait for its answer"
                    assert not (project / "typed-ahead.txt").exists(), "Typed-ahead keys approved"
                    os.write(terminal.master, b"n")
                    assert terminal.pump(5, terminal.exited), terminal.text()
                    assert not (project / "typed-ahead.txt").exists()
                    print(
                        f"PASS: Keys typed before an approval question do not answer it ({typed!r})"
                    )
                finally:
                    terminal.close()

            if args.case in ("all", "repl"):
                configure(home, endpoint, deadline=300)
                process = subprocess.Popen(
                    command + ["--mode", "build"],
                    env=env,
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    start_new_session=True,
                )
                try:
                    process.stdin.write(b"smoke-timeout\n")
                    process.stdin.flush()
                    captured = bytearray()
                    deadline = time.monotonic() + 3
                    while b"stopped: time limit" not in captured:
                        remaining = deadline - time.monotonic()
                        assert remaining > 0, "REPL approval did not time out"
                        if select.select([process.stdout], [], [], remaining)[0]:
                            chunk = os.read(process.stdout.fileno(), 65536)
                            assert chunk, captured.decode(errors="replace")
                            captured.extend(chunk)
                    stdout, stderr = process.communicate(b"/help\n/quit\n", timeout=3)
                    assert process.returncode == 0, (stdout + stderr).decode(errors="replace")
                    assert b"/mode plan|build" in stdout, (
                        "Abandoned approval consumed the next REPL command"
                    )
                    print(
                        "PASS: REPL accepts the next command after an unanswered approval timeout"
                    )
                finally:
                    if process.poll() is None:
                        os.killpg(process.pid, signal.SIGKILL)
                        process.communicate()
    finally:
        server.shutdown()
        server.server_close()


if __name__ == "__main__":
    main()
