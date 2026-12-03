#!/usr/bin/env python3
"""Offline signal tests for the gearfifth binary. Install Gear Fifth first; no provider key is needed.

SIGTERM and SIGHUP (a closed terminal window) must stop Gear Fifth cleanly in three states: idle at
the prompt, waiting at an approval, and while a command runs. Each case checks the exit code
(128 plus the signal), that the terminal settings are exactly as before, and that the running
command was killed. A small sh holds the pseudo-terminal as session leader, like a login shell,
and runs gearfifth in the foreground; it records `stty -g` before and after gearfifth.

A reader that closes the pipe early (`gearfifth --json ... | head -1`) must stop Gear Fifth cleanly too:
no panic, the task's end in the session log, and exit 141 as for SIGPIPE.
"""

import argparse
import fcntl
import json
import os
import pty
import secrets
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
from smoke_cli import WRAPPER, settings

# Made at run time, so only the slow command has it on its command line.
MARKER = f"gearfifth-signal-test-{secrets.token_hex(6)}"


class Model(BaseHTTPRequestHandler):
    """Asks to run a slow command, then answers with text once the command's result is in,
    after `delay` seconds."""

    delay = 0.0

    def log_message(self, *_args):
        pass

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if body["messages"][-1]["role"] == "tool":
            time.sleep(Model.delay)
            chunks = [{"choices": [{"delta": {"content": "done"}}]}]
            finish = "stop"
        else:
            arguments = json.dumps({"command": f"sleep 30; : {MARKER}"})
            call = {
                "index": 0,
                "id": "call_1",
                "type": "function",
                "function": {"name": "shell", "arguments": arguments},
            }
            chunks = [{"choices": [{"delta": {"tool_calls": [call]}}]}]
            finish = "tool_calls"
        chunks.append({"choices": [{"delta": {}, "finish_reason": finish}]})
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        for chunk in chunks:
            self.wfile.write(f"data: {json.dumps(chunk)}\n\n".encode())
        self.wfile.write(b"data: [DONE]\n\n")


def leftover():
    found = subprocess.run(["pgrep", "-f", MARKER], capture_output=True, text=True).stdout.split()
    return [int(pid) for pid in found if int(pid) != os.getpid()]


def run_case(binary, env, project, state, endpoint, signum, name, until, answer=None, after=None):
    for file in ("before", "after", "code"):
        (state / file).unlink(missing_ok=True)
    master, slave = pty.openpty()

    def controlling_terminal():
        os.setsid()
        fcntl.ioctl(0, termios.TIOCSCTTY, 0)

    command = [
        binary,
        "--mode",
        "build",
        "--provider",
        "openai-compatible",
        "--endpoint",
        endpoint,
        "--model",
        "fake",
    ]
    shell = subprocess.Popen(
        ["sh", "-c", WRAPPER, "sh", str(state), *command],
        cwd=project,
        env=env,
        stdin=slave,
        stdout=slave,
        stderr=slave,
        preexec_fn=controlling_terminal,
    )
    output = bytearray()

    def pump(seconds, done):
        deadline = time.monotonic() + seconds
        while not done():
            left = deadline - time.monotonic()
            if left <= 0:
                return False
            if select.select([master], [], [], min(left, 0.1))[0]:
                try:
                    output.extend(os.read(master, 65536))
                except OSError:
                    pass
        return True

    try:
        assert pump(8, lambda: "› ".encode() in output), f"no prompt: {bytes(output[-300:])!r}"
        children = subprocess.run(
            ["pgrep", "-P", str(shell.pid)], capture_output=True, text=True
        ).stdout.split()
        assert len(children) == 1, f"gearfifth is not running under sh: {children}"
        gearfifth = int(children[0])
        if until:
            os.write(master, b"run the slow command\r")
            assert pump(8, lambda: until.encode() in output), f"never saw {until!r}"
        if answer:
            # A key pressed as the question appears is ignored (terminal_approval.AnswerGuard).
            pump(0.45, lambda: False)
            os.write(master, answer)
            assert pump(8, lambda: after.encode() in output), f"never saw {after!r}"
        pump(0.3, lambda: False)
        started = time.monotonic()
        os.kill(gearfifth, signum)
        assert pump(6, lambda: (state / "after").exists()), "gearfifth did not exit within 6 s"
        took = time.monotonic() - started
        code = (state / "code").read_text().strip()
        assert code == str(128 + signum), f"exit code {code}"
        before, after = (state / "before").read_text(), (state / "after").read_text()
        assert settings(before) == settings(after), f"terminal settings changed:\n{before}{after}"
        assert not leftover(), "the running command was not stopped"
        print(f"PASS: {signal.Signals(signum).name} {name}: exit {code} in {took:.2f}s")
    finally:
        for pid in leftover():
            os.kill(pid, signal.SIGKILL)
        if shell.poll() is None:
            os.killpg(shell.pid, signal.SIGKILL)
            shell.wait()
        os.close(master)
        os.close(slave)


def run_pipe_case(binary, env, project, endpoint, shared):
    command = [
        binary,
        "--mode",
        "build",
        "--provider",
        "openai-compatible",
        "--endpoint",
        endpoint,
        "--model",
        "fake",
        "--json",
        "run the slow command",
    ]
    # The answer comes after the reader has gone, so Gear Fifth still has output to write.
    Model.delay = 1.0
    gearfifth = subprocess.Popen(
        command,
        cwd=project,
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT if shared else subprocess.PIPE,
    )
    try:
        gearfifth.stdout.readline()
        gearfifth.stdout.close()  # like `| head -1`
        _, stderr = gearfifth.communicate(timeout=20)
    finally:
        Model.delay = 0.0
        if gearfifth.poll() is None:
            gearfifth.kill()
            gearfifth.wait()
    stderr = stderr or b""
    assert b"panicked" not in stderr, stderr.decode(errors="replace")
    assert gearfifth.returncode == 141, f"exit {gearfifth.returncode}: {stderr[-300:]!r}"
    sessions = Path(env["HOME"]) / ".gearfifth" / "sessions"
    log = max(sessions.glob("*.jsonl"), key=lambda path: path.stat().st_mtime)
    last = json.loads(log.read_text().splitlines()[-1])
    assert last["kind"]["type"] == "turn_ended", f"the log ends with {last['kind']['type']}"
    which = "stdout and stderr" if shared else "stdout"
    print(f"PASS: a reader that closes the --json pipe ({which}) stops the task cleanly: exit 141")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", default=".venv/bin/gearfifth")
    args = parser.parse_args()
    binary = str(Path(args.binary).resolve(strict=True))
    server = ThreadingHTTPServer(("127.0.0.1", 0), Model)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        with tempfile.TemporaryDirectory(prefix="gearfifth-cli-signals-") as tmp:
            base = Path(tmp)
            home, project, state = base / "home", base / "project", base / "state"
            for folder in (home, project, state):
                folder.mkdir()
            # A fixed environment: the caller's colour settings would put styling between
            # the prompt mark and the space this check waits for.
            env = program_env(home, TERM="xterm-256color", NO_COLOR="1")
            endpoint = f"http://127.0.0.1:{server.server_port}/v1"
            for signum in (signal.SIGTERM, signal.SIGHUP):
                context = (binary, env, project, state, endpoint, signum)
                run_case(*context, "at the idle prompt", None)
                run_case(*context, "at an approval prompt", "Run this command?")
                # The approved command's step: its own line, the action and its command.
                run_case(
                    *context, "while a command runs", "Run this command?", b"y", "Running sleep"
                )
            for shared in (False, True):
                run_pipe_case(binary, env, project, endpoint, shared)
    finally:
        server.shutdown()
        server.server_close()


if __name__ == "__main__":
    main()
