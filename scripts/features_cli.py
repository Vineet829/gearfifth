#!/usr/bin/env python3
"""Exercise recovery, context and isolation through the built CLI, without credentials.

Every case uses a temporary HOME/project and a local deterministic HTTP provider.
These tests verify the application contract, not the reasoning quality of a model.
"""

import argparse
import functools
import json
import os
import re
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from program_env import program_env


def recorded_task_usage(sessions):
    """Per session: usage reported by each ended task, and manual-compaction usage kept apart.

    Automatic and recovery compactions are already inside task totals; only user-requested
    compactions, including failed attempts, belong in the separate list.
    """
    records = []
    for path in sorted(sessions.glob("*.jsonl")):
        rows = [json.loads(line)["kind"] for line in path.read_text().splitlines()]
        records.append(
            {
                "session": path.name,
                "reported_task_usage": [
                    row.get("usage") for row in rows if row["type"] == "turn_ended"
                ],
                "reported_manual_compaction_usage": [
                    {"event": row["type"], "usage": row.get("usage")}
                    for row in rows
                    if row["type"] in {"conversation_compacted", "compaction_failed"}
                    and row.get("by", "system") == "user"
                ],
            }
        )
    return records


class Model(BaseHTTPRequestHandler):
    def log_message(self, *_args):
        pass

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.server.requests.append(body)
        self.server.authorizations.append(self.headers.get("Authorization"))
        try:
            reply = self.server.respond(body)
            if isinstance(reply, str):
                delta, stop = {"content": reply}, "stop"
            else:
                delta = {
                    "tool_calls": [
                        {
                            "index": i,
                            "id": f"c-{len(self.server.requests)}-{i}",
                            "type": "function",
                            "function": {"name": name, "arguments": json.dumps(args)},
                        }
                        for i, (name, args) in enumerate(reply)
                    ]
                }
                stop = "tool_calls"
            stop = getattr(self.server, "finish_reason", stop)
            events = [
                {"choices": [{"index": 0, "delta": delta, "finish_reason": None}]},
                {
                    "choices": [{"index": 0, "delta": {}, "finish_reason": stop}],
                    "usage": getattr(
                        self.server, "usage", {"prompt_tokens": 100, "completion_tokens": 20}
                    ),
                },
            ]
            payload = "".join("data: " + json.dumps(e) + "\n\n" for e in events)
            if getattr(self.server, "error_after_usage", False):
                payload += 'data: {"error":{"message":"fixture stream failed after usage"}}\n\n'
            else:
                payload += "data: [DONE]\n\n"
            data, status = payload.encode(), 200
        except Exception as error:
            self.server.errors.append(repr(error))
            data, status = json.dumps({"error": {"message": repr(error)}}).encode(), 500
        self.send_response(status)
        self.send_header(
            "Content-Type", "text/event-stream" if status == 200 else "application/json"
        )
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


class RawEventsModel(Model):
    """Serve a caller-supplied sequence of SSE JSON events for either adapter."""

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.server.requests.append(body)
        self.server.authorizations.append(
            self.headers.get("x-api-key") or self.headers.get("Authorization")
        )
        try:
            events = self.server.respond(body)
            data = "".join("data: " + json.dumps(event) + "\n\n" for event in events).encode()
            status = 200
        except Exception as error:
            self.server.errors.append(repr(error))
            data, status = json.dumps({"error": {"message": repr(error)}}).encode(), 500
        self.send_response(status)
        self.send_header(
            "Content-Type", "text/event-stream" if status == 200 else "application/json"
        )
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


class RetryOnceModel(Model):
    def do_POST(self):
        if self.server.requests:
            return super().do_POST()
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.server.requests.append(body)
        self.server.authorizations.append(self.headers.get("Authorization"))
        data = b'{"error":{"message":"temporarily busy"}}'
        self.send_response(429)
        self.send_header("Content-Type", "application/json")
        self.send_header("Retry-After", self.server.retry_after)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


class AnthropicScriptedRefusalModel(RawEventsModel):
    """Return native SSE events or a scripted HTTP 400 error object."""

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.server.requests.append(body)
        self.server.authorizations.append(self.headers.get("x-api-key"))
        try:
            reply = self.server.respond(body)
            if isinstance(reply, dict):
                data, status = json.dumps(reply).encode(), 400
            else:
                data = "".join("data: " + json.dumps(event) + "\n\n" for event in reply).encode()
                status = 200
        except Exception as error:
            self.server.errors.append(repr(error))
            data, status = json.dumps({"error": {"message": repr(error)}}).encode(), 500
        self.send_response(status)
        self.send_header(
            "Content-Type", "text/event-stream" if status == 200 else "application/json"
        )
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


class AnthropicContextLimitModel(RawEventsModel):
    """Reject the first continuation, after the CLI has executed the read."""

    def do_POST(self):
        if len(self.server.requests) != 2:
            return super().do_POST()
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.server.requests.append(body)
        self.server.authorizations.append(self.headers.get("x-api-key"))
        data = json.dumps(
            {
                "type": "error",
                "error": {
                    "type": "invalid_request_error",
                    "message": "prompt is too long: 100001 tokens > 100000 maximum",
                },
            }
        ).encode()
        self.send_response(400)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


class AnthropicNoReplyContextModel(RawEventsModel):
    """Fail one task without a reply, then overflow the next task before a reply."""

    def do_POST(self):
        number = len(self.server.requests)
        if number >= 2:
            return super().do_POST()
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.server.requests.append(body)
        self.server.authorizations.append(self.headers.get("x-api-key"))
        message = (
            "fixture request rejected"
            if number == 0
            else "prompt is too long: 100001 tokens > 100000 maximum"
        )
        data = json.dumps(
            {"type": "error", "error": {"type": "invalid_request_error", "message": message}}
        ).encode()
        self.send_response(400)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


class AnthropicThinkingMismatchModel(RawEventsModel):
    """Reject selected native requests with a supplied provider diagnostic."""

    def do_POST(self):
        message = self.server.refusals.get(len(self.server.requests) + 1)
        if message is None:
            return super().do_POST()
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.server.requests.append(body)
        self.server.authorizations.append(self.headers.get("x-api-key"))
        data = json.dumps(
            {"type": "error", "error": {"type": "invalid_request_error", "message": message}}
        ).encode()
        self.send_response(400)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


class AnthropicPausedHelperModel(RawEventsModel):
    """Pause the helper's second request after its first read/usage has completed."""

    def do_POST(self):
        if len(self.server.requests) != 2:
            return super().do_POST()
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.server.requests.append(body)
        self.server.authorizations.append(self.headers.get("x-api-key"))
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.flush()
        self.server.helper_paused.set()
        self.server.release_helper.wait(timeout=10)


class AnthropicPausedStartupModel(RawEventsModel):
    """Report native usage, then wait without emitting any reply content."""

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.server.requests.append(body)
        self.server.authorizations.append(self.headers.get("x-api-key"))
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Connection", "close")
        self.end_headers()
        event = {
            "type": "message_start",
            "message": {"usage": {"input_tokens": 999, "output_tokens": 0}},
        }
        self.wfile.write(("data: " + json.dumps(event) + "\n\n").encode())
        self.wfile.flush()
        self.server.startup_paused.set()
        self.server.release_startup.wait(timeout=10)


class Fixture:
    def __init__(self, binary, root, handler=Model):
        self.home, self.project = root / "home", root / "project"
        self.home.mkdir()
        self.project.mkdir()
        self.command = [binary, "--workspace", str(self.project)]
        self.env = program_env(self.home)
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self.server.requests, self.server.errors = [], []
        self.server.authorizations = []
        self.server.respond = lambda _body: "Done."
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.configure()

    def configure(self, extra="", limits=None):
        config = self.home / ".gearfifth/config.toml"
        config.parent.mkdir(exist_ok=True)
        config.write_text(
            'provider="openai-compatible"\nmodel="offline-fixture"\n'
            f'endpoint="http://127.0.0.1:{self.server.server_port}/v1"\n'
            + extra
            + "\n[limits]\n"
            + "".join(
                f"{key}={value}\n"
                for key, value in {"max_task_duration_ms": 5000, **(limits or {})}.items()
            )
        )

    def run(self, *arguments, input="", success=True):
        result = subprocess.run(
            self.command + list(arguments),
            env=self.env,
            input=input,
            capture_output=True,
            text=True,
            timeout=12,
        )
        assert not self.server.errors, self.server.errors
        if success:
            assert result.returncode == 0, result.stdout + result.stderr
        return result

    def events(self):
        paths = list((self.home / ".gearfifth/sessions").glob("*.jsonl"))
        assert len(paths) == 1, paths
        return [json.loads(line) for line in paths[0].read_text().splitlines()]

    def close(self):
        self.server.shutdown()
        self.server.server_close()


@contextmanager
def fixture(binary, handler=Model):
    with tempfile.TemporaryDirectory(prefix="gearfifth-features-") as tmp:
        f = Fixture(binary, Path(tmp), handler)
        try:
            yield f
        finally:
            f.close()


# The OS command isolation backend Gear Fifth uses on this platform.
ISOLATION_BACKEND = {"darwin": "seatbelt", "linux": "bubblewrap"}.get(sys.platform, "none")
ISOLATION_NAME = {"seatbelt": "Seatbelt", "bubblewrap": "bubblewrap"}.get(ISOLATION_BACKEND, "none")


def isolated_auto(fs):
    """Configuration for Sandbox mode: this platform's OS isolation, which asks nothing.
    Its approval, as written before Sandbox mode existed, only says how /ask asks."""
    return (
        'approval="auto"\n[isolation]\nkind="os"\n'
        f'backend="{ISOLATION_BACKEND}"\nfs="{fs}"\nnetwork=false\n'
    )


@functools.cache
def isolation_unavailable(binary):
    """Return why Gear Fifth cannot isolate commands on this machine, or None when it can.

    Linux isolation needs bubblewrap 0.12.0 or newer at /usr/bin/bwrap and
    unprivileged user namespaces. Without them, cases that need isolation are
    skipped with Gear Fifth's own reason. GEARFIFTH_LINUX_ISOLATION_REQUIRED=1 makes
    them fail instead. macOS always has Seatbelt, so they always run there.
    """
    with fixture(binary) as f:
        result = f.run(
            "--json",
            "--sandbox",
            "feature-isolation-probe",
            success=False,
        )
    if result.returncode == 0:
        return None
    # Gear Fifth reports a start-up error as one JSON line on stderr.
    rows = [json.loads(line) for line in result.stderr.splitlines() if line.startswith("{")]
    errors = [row["error"] for row in rows if "error" in row]
    assert errors and errors[0]["code"] == "isolation_unavailable", result.stdout + result.stderr
    reason = errors[0]["message"]
    required = (
        sys.platform == "darwin" or os.environ.get("GEARFIFTH_LINUX_ISOLATION_REQUIRED") == "1"
    )
    assert not required, f"OS isolation is required here but unavailable: {reason}"
    return reason


def skip_without_isolation(binary, case):
    """Print SKIP with the reason and return True when commands cannot be isolated here."""
    reason = isolation_unavailable(binary)
    if reason is not None:
        print(f"SKIP: {case}: OS command isolation is unavailable here: {reason}", flush=True)
    return reason is not None


def current(body):
    messages = body["messages"]
    start = max(
        i
        for i, message in enumerate(messages)
        if message["role"] == "user"
        and isinstance(message.get("content"), str)
        and "feature-" in message["content"]
    )
    return messages[start]["content"], [m for m in messages[start:] if m["role"] == "tool"]


def attachment_undo_export(binary):
    with fixture(binary) as f:
        folder = f.project / "src"
        folder.mkdir()
        (folder / "AGENTS.md").write_text("ATTACHED_FOLDER_RULE: preserve the final newline.\n")
        source = folder / "value.txt"
        source.write_text("broken\n")
        source.chmod(0o640)

        def respond(body):
            task, results = current(body)
            if "feature-resumed" in task:
                assert "ATTACHED_FOLDER_RULE" in json.dumps(body)
                assert "broken" in json.dumps(body)
                return "Resumed with the attachment and guidance."
            assert "ATTACHED_FOLDER_RULE" in task, "Attachment omitted its folder's guidance"
            assert "broken" in task, "Attachment text was not supplied"
            if not results:
                return [("edit", {"path": "src/value.txt", "old": "broken", "new": "fixed"})]
            assert source.read_text() == "fixed\n"
            return "Edited.\u001b[2J"

        f.server.respond = respond
        result = f.run(input="feature-attach @src/value.txt\ny\n/undo\n/quit\n")
        assert source.read_text() == "broken\n"
        assert stat.S_IMODE(source.stat().st_mode) == 0o640
        assert "\x1b" not in result.stdout
        f.run("--continue", input="feature-resumed\n/quit\n")
        events = f.events()
        kinds = [event["kind"]["type"] for event in events]
        assert "checkpoint_saved" in kinds and "files_restored" in kinds
        attached = next(e["kind"] for e in events if e["kind"]["type"] == "user_message")
        assert len(attached["attachments"]) == 1
        exported = f.run("export", "--format", "jsonl")
        assert [json.loads(line) for line in exported.stdout.splitlines()] == events
        output = f.home / "transcript.md"
        f.run("export", "--output", str(output))
        assert stat.S_IMODE(output.stat().st_mode) == 0o600
        saved = output.read_text()
        assert "feature-attach" in saved and "\x1b" not in saved
        refused = f.run("export", "--output", str(output), success=False)
        assert refused.returncode != 0 and output.read_text() == saved
        print("PASS: Attachment guidance, edit, undo, resume and private non-overwriting export")


def undo_preserves_human_edits(binary):
    with fixture(binary) as f:
        for name in ["a.txt", "b.txt"]:
            (f.project / name).write_text("before\n")

        def respond(body):
            _task, results = current(body)
            if not results:
                return [
                    ("edit", {"path": name, "old": "before", "new": "after"})
                    for name in ["a.txt", "b.txt"]
                ]
            return "Done."

        f.server.respond = respond
        f.run("feature-edits @a.txt @b.txt", input="y\ny\n")
        (f.project / "b.txt").write_text("human edit\n")
        result = f.run("--continue", input="/undo\n/quit\n")
        assert "nothing was restored" in result.stdout, result.stdout
        assert (f.project / "a.txt").read_text() == "after\n"
        assert (f.project / "b.txt").read_text() == "human edit\n"
        assert not any(e["kind"]["type"] == "files_restored" for e in f.events())
        print("PASS: Undo preflight preserves every file when one has a later human edit")


def guidance_before_write(binary):
    with fixture(binary) as f:
        (f.project / "src").mkdir()
        (f.project / "src/AGENTS.md").write_text("NESTED_RULE: use a final newline.\n")
        (f.project / ".env").write_text("PRIVATE_VALUE_MUST_NOT_REACH_MODEL\n")
        new_file = f.project / "src/new.txt"

        def respond(body):
            assert "PRIVATE_VALUE_MUST_NOT_REACH_MODEL" not in json.dumps(body)
            task, results = current(body)
            if "feature-secret" in task:
                return "Protected attachment refused."
            if len(results) == 1:
                assert "NESTED_RULE" in results[0]["content"]
                assert not new_file.exists(), "Write happened before the model saw guidance"
            if len(results) < 2:
                return [("write", {"path": "src/new.txt", "content": "safe\n"})]
            assert new_file.read_text() == "safe\n"
            return "Done."

        f.server.respond = respond
        f.run(input="feature-guidance\ny\nfeature-secret @.env\n/quit\n")
        events = f.events()
        kinds = [e["kind"] for e in events]
        starts = [e for e in kinds if e["type"] == "tool_started" and e["tool"] == "write"]
        assert len(starts) == 1
        assert any("instructions_first" in json.dumps(e) for e in kinds)
        print(
            "PASS: Unseen folder instructions defer the first write; protected attachments stay private"
        )


def context_and_skills(binary):
    with fixture(binary) as f:
        skill = f.project / ".gearfifth/skills/example/SKILL.md"
        skill.parent.mkdir(parents=True)
        skill.write_text(
            "---\nname: example\ndescription: Fixture skill.\n---\nSKILL_BODY_SENTINEL\n"
        )

        def respond(body):
            last = body["messages"][-1].get("content", "")
            if isinstance(last, str) and "Write a summary of this session" in last:
                assert "REMOVE_ON_REWIND" not in json.dumps(body)
                return "COMPACT_SENTINEL: the earlier work is complete."
            task, results = current(body)
            if "feature-after-compact" in task or "feature-resumed-context" in task:
                serialized = json.dumps(body)
                assert "COMPACT_SENTINEL" in serialized
                assert "SKILL_BODY_SENTINEL" not in serialized
                assert "REMOVE_ON_REWIND" not in serialized
                return "Context restored."
            if "feature-after-rewind" in task:
                assert "REMOVE_ON_REWIND" not in json.dumps(body)
                return "Rewind checked."
            if "feature-remove" in task:
                return "REMOVE_ON_REWIND"
            if not results:
                assert "SKILL_BODY_SENTINEL" not in json.dumps(body)
                return [("skill", {"name": "example"})]
            if len(results) == 1:
                assert "SKILL_BODY_SENTINEL" in results[0]["content"]
                return [("update_plan", {"steps": [{"text": "Verify", "status": "done"}]})]
            return "Skill and plan checked."

        f.server.respond = respond
        f.run(
            input="/status\nfeature-skills\nfeature-remove\n/undo 1 conversation\n"
            "feature-after-rewind\n/compact\nfeature-after-compact\n/quit\n"
        )
        f.run("--continue", input="feature-resumed-context\n/quit\n")
        kinds = [e["kind"]["type"] for e in f.events()]
        for kind in ["plan_updated", "conversation_rewound", "conversation_compacted"]:
            assert kind in kinds, kinds
        print("PASS: Skills load on demand; plans, rewind and compaction survive resume")


def guidance_after_context_change(binary):
    for operation in ["undo 1 conversation", "compact"]:
        for resumed in [False, True]:
            with fixture(binary) as f:
                (f.project / "src").mkdir()
                (f.project / "src/AGENTS.md").write_text("KEEP_NESTED_RULE: preserve newlines.\n")
                (f.project / "src/read.txt").write_text("original\n")
                target = f.project / "src/new.txt"
                seen = {"retained": False}

                def respond(body):
                    last = body["messages"][-1].get("content", "")
                    if isinstance(last, str) and "Write a summary of this session" in last:
                        return "A file was inspected. This summary deliberately omits its folder rules."
                    task, results = current(body)
                    if "feature-read-guidance" in task:
                        if not results:
                            return [("read", {"path": "src/read.txt"})]
                        assert "KEEP_NESTED_RULE" in results[0]["content"]
                        return "Read complete."
                    if not results:
                        seen["retained"] = "KEEP_NESTED_RULE" in json.dumps(body)
                        return [("write", {"path": "src/new.txt", "content": "safe\n"})]
                    if len(results) == 1 and not seen["retained"]:
                        assert "KEEP_NESTED_RULE" in results[0]["content"], (
                            "Discarded guidance was not loaded again"
                        )
                        assert not target.exists(), "A context reset left stale guidance state"
                        return [("write", {"path": "src/new.txt", "content": "safe\n"})]
                    assert target.read_text() == "safe\n"
                    return "Guidance survives context reset."

                f.server.respond = respond
                prefix = f"feature-read-guidance\n/{operation}\n"
                followup = "feature-write-after-context\ny\n/quit\n"
                if resumed:
                    f.run(input=prefix + "/quit\n")
                    f.run("--continue", input=followup)
                else:
                    f.run(input=prefix + followup)
                print(
                    f"PASS: Nested guidance applies after {operation} ({'resumed' if resumed else 'live'})"
                )


def terminal_controls(binary):
    with fixture(binary) as f:
        old = f.project
        f.project = old.with_name("project\x1b[2Jname")
        old.rename(f.project)
        f.command = [binary, "--workspace", str(f.project)]
        (f.project / ".env").write_text("private fixture")
        (f.project / "AGENTS.md").symlink_to(".env")
        started = f.run("feature-controls\x1b[2J")
        listed = f.run("sessions")
        destination = f.home / "transcript\x1b[2J.md"
        exported = f.run("export", "--output", str(destination))
        refused = f.run("export", "--output", str(destination), success=False)
        assert refused.returncode != 0
        for name, result in [
            ("startup warnings", started),
            ("session list", listed),
            ("export status", exported),
            ("fatal errors", refused),
        ]:
            assert "\x1b" not in result.stdout + result.stderr, f"Raw terminal control in {name}"
        print(
            "PASS: Warnings, session lists, export status and fatal errors sanitize terminal controls"
        )


def extreme_usage(binary):
    with fixture(binary) as f:
        f.server.usage = {"prompt_tokens": 2**64 - 1, "completion_tokens": 20}
        (f.project / "value.txt").write_text("example\n")

        def respond(body):
            _task, results = current(body)
            if not results:
                return [("read", {"path": "value.txt"})]
            return "Done."

        f.server.respond = respond
        f.run("feature-extreme-usage")
        f.run("--continue", input="feature-extreme-usage-again\n/quit\n")
        print("PASS: Extreme provider token counts cannot overflow live or resumed sessions")


def os_isolation_cli(binary):
    with fixture(binary) as f:
        f.configure(isolated_auto("workspace_write"))
        # Linux shell commands may change existing files but not create new ones.
        (f.project / "inside.txt").write_text("placeholder")

        def respond(body):
            _task, results = current(body)
            if not results:
                return [
                    (
                        "shell",
                        {
                            "command": "printf allowed > inside.txt; "
                            f"printf forbidden > '{f.home / 'outside.txt'}'"
                        },
                    )
                ]
            assert (f.project / "inside.txt").read_text() == "allowed"
            assert not (f.home / "outside.txt").exists()
            return "Isolation checked."

        f.server.respond = respond
        # Sandbox mode asks nothing; the sandbox stops the write outside the folder.
        f.run("feature-isolation")
        events = f.events()
        started = next(e["kind"] for e in events if e["kind"]["type"] == "session_started")
        assert started["enforcement"] == {
            "kind": "os",
            "backend": ISOLATION_BACKEND,
            "fs": "workspace_write",
            "network": False,
        }
        assert not any(e["kind"]["type"] == "approval_requested" for e in events)
        f.run("--continue", input="feature-isolation-resumed\n/quit\n")
        assert sum(e["kind"]["type"] == "tool_started" for e in f.events()) == 2
        print(
            f"PASS: CLI Sandbox mode uses real {ISOLATION_NAME} containment and keeps it on resume"
        )

    with fixture(binary) as f:
        # Auto runs commands on this computer and asks before what cannot be undone.
        f.configure('approval="auto"\n')
        (f.project / "inside.txt").write_text("placeholder")
        # A file of the home folder is outside wherever the temporary folders are.
        command = f"printf allowed > inside.txt; printf forbidden > '{f.home / 'outside.txt'}'"
        f.server.respond = lambda body: (
            "Refused." if current(body)[1] else [("shell", {"command": command})]
        )
        f.run("--json", "feature-isolation-unanswered")
        events = f.events()
        assert sum(e["kind"]["type"] == "approval_requested" for e in events) == 1
        assert not any(e["kind"]["type"] == "tool_started" for e in events)
        assert (f.project / "inside.txt").read_text() == "placeholder"
        assert not (f.home / "outside.txt").exists()
        print("PASS: CLI Auto refuses what cannot be undone when no one can answer")

    with fixture(binary) as f:
        f.configure(isolated_auto("read_only"))

        def respond(body):
            _task, results = current(body)
            if not results:
                return [
                    ("write", {"path": "file-write.txt", "content": "forbidden"}),
                    ("shell", {"command": "printf forbidden > shell-write.txt"}),
                ]
            assert not (f.project / "file-write.txt").exists()
            assert not (f.project / "shell-write.txt").exists()
            return "Read-only checked."

        f.server.respond = respond
        result = f.run("--json", "feature-read-only")
        assert '"policy_denied"' in result.stdout
        assert not any(e["kind"]["type"] == "approval_requested" for e in f.events())
        print("PASS: Read-only CLI denies both application file writes and OS command writes")


def session_cleanup(binary):
    with fixture(binary) as f:
        (f.project / "keep.txt").write_text("project data\n")
        f.run("feature-old-session")
        directory = f.home / ".gearfifth/sessions"
        old = next(directory.glob("*.jsonl"))
        blobs = old.with_suffix(".checkpoints")
        # Private like Gear Fifth's own data folders, whatever the caller's umask.
        blobs.mkdir(mode=0o700)
        (blobs / "saved-content").write_text("checkpoint data")
        age = time.time() - 31 * 86400
        os.utime(old, (age, age))
        f.run("feature-new-session")
        new = next(p for p in directory.glob("*.jsonl") if p != old)
        refused = f.run("sessions", "--prune", "30", success=False)
        assert refused.returncode != 0 and old.exists() and new.exists()
        f.run("sessions", "--prune", "30", "--yes")
        assert not old.exists() and not blobs.exists() and new.exists()
        f.run("sessions", "--delete", new.stem)
        assert not new.exists()
        assert (f.project / "keep.txt").read_text() == "project data\n"
        print(
            "PASS: Prune requires confirmation, removes only old logs/checkpoints and preserves project files"
        )

        outside = f.home / "outside-log"
        outside.write_text("outside data\n")
        alias = directory / "alias.jsonl"
        alias.symlink_to(outside)
        result = f.run("sessions", "--delete", "alias", success=False)
        assert result.returncode != 0 and alias.is_symlink()
        assert outside.read_text() == "outside data\n"
        fifo = directory / "fifo.jsonl"
        os.mkfifo(fifo)
        for name in ["fifo", "alias"]:
            for arguments in [
                ["sessions", "--delete", name],
                ["--resume", name],
                ["export", name, "--format", "jsonl"],
                ["export", name, "--format", "md"],
            ]:
                result = subprocess.run(
                    f.command + arguments, env=f.env, capture_output=True, text=True, timeout=2
                )
                assert result.returncode != 0, arguments
        result = subprocess.run(
            f.command + ["sessions"], env=f.env, capture_output=True, text=True, timeout=2
        )
        assert result.returncode == 0
        assert fifo.exists() and alias.is_symlink() and outside.read_text() == "outside data\n"
        print("PASS: Listing, export, resume and deletion refuse unsafe log reads without blocking")


def guidance_with_batched_calls(binary):
    for first in ["read", "write"]:
        with fixture(binary) as f:
            (f.project / "src/sub").mkdir(parents=True)
            (f.project / "src/AGENTS.md").write_text("BATCH_FOLDER_RULE: preserve newlines.\n")
            (f.project / "src/existing.txt").write_text("original\n")
            a, b = f.project / "src/a.txt", f.project / "src/sub/b.txt"
            writes = [
                ("write", {"path": "src/a.txt", "content": "a\n"}),
                ("write", {"path": "src/sub/b.txt", "content": "b\n"}),
            ]

            def respond(body):
                _task, results = current(body)
                if not results:
                    lead = ("read", {"path": "src/existing.txt"}) if first == "read" else writes[0]
                    return [lead, writes[1]]
                if len(results) == 2:
                    assert "BATCH_FOLDER_RULE" in json.dumps(results)
                    assert not a.exists() and not b.exists(), (
                        "A sibling call ran before guidance was seen"
                    )
                    return writes
                assert a.read_text() == "a\n" and b.read_text() == "b\n"
                return "Batched guidance checked."

            f.server.respond = respond
            f.run("feature-batch-guidance", input="y\ny\n")
            assert (
                sum(
                    e["kind"]["type"] == "tool_started" and e["kind"]["tool"] == "write"
                    for e in f.events()
                )
                == 2
            )
            print(
                f"PASS: Same-reply {first}/write actions wait for newly discovered parent guidance"
            )


def denied_read_keeps_guidance_unseen(binary):
    with fixture(binary) as f:
        f.configure('denied_tools=["read"]\n')
        (f.project / "src").mkdir()
        (f.project / "src/AGENTS.md").write_text("DENIED_READ_RULE: preserve newlines.\n")
        (f.project / "src/existing.txt").write_text("original\n")
        target = f.project / "src/new.txt"

        def respond(body):
            _task, results = current(body)
            if not results:
                return [("read", {"path": "src/existing.txt"})]
            if len(results) == 1:
                assert "DENIED_READ_RULE" not in json.dumps(results)
            if len(results) == 2:
                assert "DENIED_READ_RULE" in results[-1]["content"]
                assert not target.exists(), "Denied read incorrectly marked guidance as seen"
            if len(results) < 3:
                return [("write", {"path": "src/new.txt", "content": "safe\n"})]
            assert target.read_text() == "safe\n"
            return "Denied-read guidance checked."

        f.server.respond = respond
        f.run("feature-denied-read", input="y\n")
        print("PASS: A denied read cannot mark undisclosed folder guidance as seen")


def undo_skips_unchanged_task(binary):
    with fixture(binary) as f:
        source = f.project / "value.txt"
        source.write_text("before\n")

        def respond(body):
            task, results = current(body)
            if not results:
                old = "after" if "feature-no-change" in task else "before"
                return [("edit", {"path": "value.txt", "old": old, "new": "after"})]
            return "Done."

        f.server.respond = respond
        f.run("feature-real-change @value.txt", input="y\n")
        f.run("--continue", input="feature-no-change\ny\n/undo\n/quit\n")
        assert source.read_text() == "before\n", "An unchanged task hid the real undo target"
        rows = f.events()
        first_task = next(e["seq"] for e in rows if e["kind"]["type"] == "user_message")
        restored = [e["kind"] for e in rows if e["kind"]["type"] == "files_restored"]
        assert len(restored) == 1 and restored[0]["task"] == first_task
        print("PASS: Undo after resume skips a task that left file contents unchanged")


def failed_stream_usage(binary):
    with fixture(binary) as f:
        f.server.error_after_usage = True
        result = f.run("--json", "feature-failed-stream", success=False)
        assert result.returncode != 0
        ended = next(e["kind"] for e in f.events() if e["kind"]["type"] == "turn_ended")
        assert ended["stop"] == "provider_error"
        assert ended["usage"].get("input_tokens") == 100, ended
        assert ended["usage"].get("output_tokens") == 20, ended
        print("PASS: Usage received over HTTP survives a later stream error")


def compaction_after_stopped_tools(binary):
    for resumed in [False, True]:
        with fixture(binary) as f:
            f.configure(limits={"max_turns": 1})
            (f.project / "value.txt").write_text("original\n")

            def respond(body):
                last = body["messages"][-1].get("content", "")
                if isinstance(last, str) and "Write a summary of this session" in last:
                    messages = body["messages"]
                    tool = max(i for i, m in enumerate(messages) if m["role"] == "tool")
                    assert any(
                        m["role"] == "assistant" and m.get("content") == "(stopped)"
                        for m in messages[tool + 1 :]
                    ), "Compaction reused an open stopped tool round"
                    return "The earlier read finished; no file changed."
                return [("read", {"path": "value.txt"})]

            f.server.respond = respond
            if resumed:
                f.run("feature-stopped", success=False)
                f.run("--continue", input="/mode plan\n/compact\n/quit\n")
            else:
                f.run(input="feature-stopped\n/mode plan\n/compact\n/quit\n")
            assert any(e["kind"]["type"] == "conversation_compacted" for e in f.events())
            print(
                f"PASS: Compaction closes a stopped tool round ({'resumed' if resumed else 'live'})"
            )


def unsafe_search_ignores(binary):
    for kind in ["fifo", "symlink"]:
        for name in [".gitignore", ".ignore", ".git/info/exclude"]:
            with fixture(binary) as f:
                path = f.project / name
                path.parent.mkdir(parents=True, exist_ok=True)
                (f.project / "value.txt").write_text("needle\n")
                if kind == "fifo":
                    os.mkfifo(path)
                else:
                    outside = f.home / "private-ignore"
                    outside.write_text("OUTSIDE_IGNORE_MUST_NOT_BE_READ\n")
                    path.symlink_to(outside)

                def respond(body):
                    _task, results = current(body)
                    if not results:
                        return [
                            ("list", {}),
                            ("glob", {"pattern": "*.txt"}),
                            ("grep", {"pattern": "needle"}),
                            ("map", {}),
                        ]
                    assert len(results) == 4
                    for result in results:
                        assert "Cannot safely read ignore file" in result["content"], result
                        assert "OUTSIDE_IGNORE_MUST_NOT_BE_READ" not in result["content"]
                    return "Unsafe ignore file refused."

                f.server.respond = respond
                # A process deadline also catches synchronous filesystem hangs, which an
                # async task timeout cannot interrupt on the CLI's current-thread runtime.
                result = subprocess.run(
                    f.command + ["feature-unsafe-ignore"],
                    env=f.env,
                    capture_output=True,
                    text=True,
                    timeout=3,
                )
                assert result.returncode == 0, result.stdout + result.stderr
                assert not f.server.errors, f.server.errors
                assert len(f.server.requests) == 2
        print(
            f"PASS: list/glob/grep/map promptly refuse {kind} ignore files in all supported locations"
        )


def repository_map(binary):
    with fixture(binary) as f:
        source = f.project / "engine.rs"
        source.write_text('pub fn start_engine() -> &\'static str { "before" }\n')
        (f.project / ".gitignore").write_text("hidden.rs\n")
        (f.project / "hidden.rs").write_text("pub fn excluded_secret() {}\n")

        def respond(body):
            task, results = current(body)
            specs = {tool["function"]["name"]: tool["function"] for tool in body["tools"]}
            assert "map" in specs
            if "feature-map-edit" in task:
                if not results or len(results) == 2:
                    return [("edit", {"path": "engine.rs", "old": '"before"', "new": '"after"'})]
                if len(results) == 1:
                    assert (
                        "engine.rs has not been read in this session; read it before you edit it"
                        in results[-1]["content"]
                    )
                    assert '"before"' in source.read_text()
                    return [("read", {"path": "engine.rs"})]
                assert '"after"' in source.read_text()
                return "Edited after the required read."
            assert "edit" not in specs, "Plan exposed edit"
            if not results:
                return [("map", {"focus": "start_engine", "max_tokens": 128})]
            assert "engine.rs" in results[-1]["content"]
            assert "start_engine" in results[-1]["content"]
            assert "excluded_secret" not in results[-1]["content"]
            assert "4 bytes/token" in results[-1]["content"]
            return "Located start_engine."

        f.server.respond = respond
        f.run("--mode", "plan", "feature-map")
        assert '"before"' in source.read_text()
        f.run("--continue", input="/mode build\nfeature-map-edit\ny\n/quit\n")
        kinds = [event["kind"] for event in f.events()]
        mapped = next(kind["result"] for kind in kinds if kind["type"] == "tool_finished")
        assert not mapped.get("observed"), "Partial map authorized edits"
        assert [kind["tool"] for kind in kinds if kind["type"] == "tool_started"] == [
            "map",
            "read",
            "edit",
        ]
        assert all(kind["stop"] == "completed" for kind in kinds if kind["type"] == "turn_ended")
        assert len(f.server.requests) == 6
    print(
        "PASS: Plan map locates definitions; resume still requires a read before an approved edit"
    )


def approval_preserves_command_text(binary):
    for control in ["\x1b]", "\x1b", "\x1b[31m", "\r"]:
        with fixture(binary) as f:
            command = f"printf visible{control}\nprintf HIDDEN_SECOND_COMMAND > hidden.txt"

            def respond(body):
                _task, results = current(body)
                if not results:
                    return [("shell", {"command": command})]
                return "Rejected."

            f.server.respond = respond
            result = f.run("feature-approval-control", input="n\n")
            assert "HIDDEN_SECOND_COMMAND" in result.stderr, (
                f"Approval hid command text after {control!r}: {result.stderr!r}"
            )
            assert "\x1b" not in result.stdout + result.stderr
            assert not (f.project / "hidden.txt").exists()
        print(f"PASS: Approval keeps the second command visible after {control!r}")


def resume_scopes_credentials(binary):
    with fixture(binary) as f:
        f.env["FIXTURE_KEY_A"] = "fixture-key-for-same-endpoint"
        f.configure('api_key_env="FIXTURE_KEY_A"\n')
        config = f.home / ".gearfifth/config.toml"
        config.write_text(config.read_text().replace('/v1"', '/v1/"'))
        f.run("feature-original-normalized-endpoint")
        f.run("--continue", input="feature-resume-normalized-endpoint\n/quit\n")
        assert f.server.authorizations == ["Bearer " + f.env["FIXTURE_KEY_A"]] * 2, (
            "Normalizing the same endpoint lost its configured key on resume"
        )
    print("PASS: Resume keeps the configured key for the same endpoint after URL normalization")

    for changed in ["provider", "endpoint"]:
        with fixture(binary) as f:
            f.env.update(
                FIXTURE_KEY_A="fixture-key-for-original-endpoint",
                FIXTURE_KEY_B="fixture-key-for-different-provider",
            )
            f.configure('api_key_env="FIXTURE_KEY_A"\n')
            f.run("feature-original-credential")
            assert f.server.authorizations == ["Bearer " + f.env["FIXTURE_KEY_A"]]
            config = f.home / ".gearfifth/config.toml"
            text = config.read_text().replace("FIXTURE_KEY_A", "FIXTURE_KEY_B")
            if changed == "provider":
                text = text.replace('provider="openai-compatible"', 'provider="ollama"')
            else:
                # Both identities are loopback-only. The stored endpoint remains the
                # fixture server; this different current endpoint is never contacted.
                text = text.replace(f":{f.server.server_port}/v1", ":1/v1")
            config.write_text(text)
            result = f.run("--continue", input="feature-resumed-credential\n/quit\n", success=False)
            sent = f.server.authorizations[1:]
            assert all(key is None for key in sent), (
                f"Resume sent the current {changed}'s key to the stored identity"
            )
            assert sent or result.returncode != 0, (
                "Resume neither made a safe request nor reported an error"
            )
            saved = json.dumps(f.events())
            assert all(
                value not in saved for key, value in f.env.items() if key.startswith("FIXTURE_KEY_")
            )
        print(f"PASS: Resume does not reuse credentials after the configured {changed} changes")

    with fixture(binary) as f:
        f.env.update(
            FIXTURE_KEY_A="fixture-key-for-custom-endpoint",
            OPENAI_API_KEY="fixture-key-for-default-endpoint",
        )
        f.configure('api_key_env="FIXTURE_KEY_A"\n')
        config = f.home / ".gearfifth/config.toml"
        config.write_text(
            config.read_text().replace('provider="openai-compatible"', 'provider="openai"')
        )
        f.run("feature-custom-endpoint")
        assert f.server.authorizations == ["Bearer " + f.env["FIXTURE_KEY_A"]]
        config.write_text('provider="openai"\nmodel="offline-fixture"\n')
        result = f.run("--continue", input="feature-default-key-resume\n/quit\n", success=False)
        assert all(key is None for key in f.server.authorizations[1:]), (
            "Resume fell back to the default provider key for the stored custom endpoint"
        )
        assert f.server.authorizations[1:] or result.returncode != 0
    print("PASS: Resume cannot fall back to a default API key for a different stored endpoint")


def nested_arguments_keep_session_readable(binary):
    for depth in [124, 125, 126, 127]:
        with fixture(binary) as f:
            nested = 0
            for _ in range(depth):
                nested = [nested]

            def respond(body):
                _task, results = current(body)
                return "Done." if results else [("list", {"extra": nested})]

            f.server.respond = respond
            # Either reject the provider's reply or log a safe tool failure. In both
            # cases the stored session must remain exportable and usable on restart.
            f.run("feature-deep-arguments", success=False)
            f.server.respond = lambda _body: "Resumed with a readable session."
            session = next((f.home / ".gearfifth/sessions").glob("*.jsonl")).stem
            f.run("--resume", session, input="feature-flat-arguments\n/quit\n")
            exported = f.run("export", "--format", "jsonl")
            assert [json.loads(line) for line in exported.stdout.splitlines()] == f.events()
    print("PASS: Tool arguments near the JSON depth limit cannot make a session unreadable")


def resume_honors_mode_and_approval(binary):
    with fixture(binary) as f:
        f.run("feature-initial-build")

        def plan_reply(body):
            names = {tool["function"]["name"] for tool in body.get("tools", [])}
            assert not names.intersection({"write", "edit", "shell"}), names
            return "Plan capabilities checked."

        f.server.respond = plan_reply
        f.run("--mode", "plan", "--continue", input="feature-plan-override\n/quit\n")
        f.run("--continue", input="feature-plan-persisted\n/quit\n")
    print("PASS: Explicit resume mode changes the tool capabilities and persists")

    with fixture(binary) as f:
        f.configure('approval="remember"\n')

        def respond(body):
            _task, results = current(body)
            if not results:
                return [("shell", {"command": "printf x >> count.txt"})]
            return "Done."

        f.server.respond = respond
        f.run("feature-remembered-command", input="y\n")
        assert (f.project / "count.txt").read_text() == "x"
        f.run("--approval", "always", "--continue", input="feature-repeated-command\nn\n/quit\n")
        assert (f.project / "count.txt").read_text() == "x", (
            "Resume ignored stricter CLI approval and reused a remembered grant"
        )
    print("PASS: Explicit stricter resume approval requires a fresh answer")


def failed_resume_keeps_uncertainty(binary):
    with fixture(binary) as f:
        (f.project / "value.txt").write_text("original\n")

        def respond(body):
            _task, results = current(body)
            return "Done." if results else [("read", {"path": "value.txt"})]

        f.server.respond = respond
        f.run("feature-interrupted-read")
        log = next((f.home / ".gearfifth/sessions").glob("*.jsonl"))
        rows = f.events()
        started = next(i for i, row in enumerate(rows) if row["kind"]["type"] == "tool_started")
        # Keep a valid crash prefix, without inventing any event schema or sequence.
        log.write_text("".join(json.dumps(row) + "\n" for row in rows[: started + 1]))
        config = f.home / ".gearfifth/config.toml"
        original_config = config.read_text()
        config.write_text("invalid TOML [\n")
        failed = f.run("--resume", log.stem, input="/quit\n", success=False)
        assert failed.returncode != 0
        config.write_text(original_config)
        recovered = f.run("--resume", log.stem, input="/quit\n")
        assert "outcome unknown" in recovered.stdout, (
            "A failed resume consumed the interrupted-action warning"
        )
        assert (f.project / "value.txt").read_text() == "original\n"
    print("PASS: Failed resume preserves interrupted actions for the next successful resume")


def partial_anthropic_call_does_not_poison_history(binary):
    for resumed in [False, True]:
        with fixture(binary, RawEventsModel) as f:
            f.env["ANTHROPIC_API_KEY"] = "fake-loopback-test-key"
            config = f.home / ".gearfifth/config.toml"
            config.write_text(
                config.read_text()
                .replace('provider="openai-compatible"', 'provider="anthropic"')
                .replace('/v1"', '"')
            )

            def respond(body):
                for message in body["messages"]:
                    for block in message["content"]:
                        if block["type"] == "tool_use":
                            assert isinstance(block["input"], dict), (
                                "A partial tool call was replayed with non-object input"
                            )
                start = {
                    "type": "message_start",
                    "message": {"usage": {"input_tokens": 100, "output_tokens": 1}},
                }
                if len(f.server.requests) == 1:
                    content = [
                        {
                            "type": "content_block_start",
                            "index": 0,
                            "content_block": {
                                "type": "tool_use",
                                "id": "partial_call",
                                "name": "read",
                                "input": {},
                            },
                        },
                        {
                            "type": "content_block_delta",
                            "index": 0,
                            "delta": {"type": "input_json_delta", "partial_json": '{"path":'},
                        },
                    ]
                    stop = "max_tokens"
                else:
                    content = [
                        {
                            "type": "content_block_start",
                            "index": 0,
                            "content_block": {"type": "text", "text": ""},
                        },
                        {
                            "type": "content_block_delta",
                            "index": 0,
                            "delta": {"type": "text_delta", "text": "Session remains usable."},
                        },
                    ]
                    stop = "end_turn"
                return [
                    start,
                    *content,
                    {"type": "content_block_stop", "index": 0},
                    {
                        "type": "message_delta",
                        "delta": {"stop_reason": stop},
                        "usage": {"output_tokens": 20},
                    },
                    {"type": "message_stop"},
                ]

            f.server.respond = respond
            if resumed:
                f.run("feature-partial-tool", success=False)
                result = f.run("--continue", input="feature-next-task\n/quit\n")
            else:
                result = f.run(input="feature-partial-tool\nfeature-next-task\n/quit\n")
            assert "Session remains usable." in result.stdout
            assert len(f.server.requests) >= 2
            assert not any(e["kind"]["type"] == "tool_started" for e in f.events())
        print(
            f"PASS: Partial Anthropic tool arguments cannot damage {'resumed' if resumed else 'live'} history"
        )


def anthropic_context_error_keeps_open_tool_round(binary):
    with fixture(binary, AnthropicContextLimitModel) as f:
        marker = "GEARFIFTH_CONTEXT_" + os.urandom(16).hex()
        source = f.project / "marker.txt"
        source.write_text(marker + "\n")
        f.env["ANTHROPIC_API_KEY"] = "fake-loopback-test-key"
        config = f.home / ".gearfifth/config.toml"
        config.write_text(
            config.read_text()
            .replace('provider="openai-compatible"', 'provider="anthropic"')
            .replace('/v1"', '"')
        )
        old_task = "feature-context-older: remember the terminal interface."
        new_task = "feature-context-current: read marker.txt and return its marker."
        thinking = {
            "type": "thinking",
            "thinking": "Read the marker first.",
            "signature": "signed-context-fixture",
        }
        redacted = {"type": "redacted_thinking", "data": "opaque-context-fixture"}

        def respond(body):
            number = len(f.server.requests)
            if number == 1:
                # Give the retained current round genuinely removable older evidence.
                blocks = [{"type": "text", "text": "The interface is a terminal. " * 100}]
            elif number == 2:
                assert marker not in json.dumps(body), "The file marker leaked before the read"
                blocks = [
                    thinking,
                    redacted,
                    {
                        "type": "tool_use",
                        "id": "context-read",
                        "name": "read",
                        "input": {"path": "marker.txt"},
                    },
                ]
            elif number == 4:
                rendered = json.dumps(body)
                assert old_task in rendered, "The summary omitted the older task"
                assert new_task not in rendered and marker not in rendered, (
                    "The summary included the newest task or its tool result"
                )
                assert "signed-context-fixture" not in rendered
                blocks = [{"type": "text", "text": "The older task requires a terminal interface."}]
            elif number == 5:
                original = f.server.requests[2]["messages"][-2:]
                assert body["messages"][-2:] == original, (
                    "The open tool round changed during compaction"
                )
                assert original[0]["role"] == "assistant"
                assert original[0]["content"][:2] == [thinking, redacted]
                assert original[0]["content"][2]["type"] == "tool_use"
                assert original[1]["content"][0]["type"] == "tool_result"
                assert marker in json.dumps(original[1])
                blocks = [{"type": "text", "text": marker}]
            else:
                raise AssertionError(f"Unexpected request {number}: recovery must not loop")
            wire = [
                {
                    "type": "message_start",
                    "message": {"usage": {"input_tokens": 100, "output_tokens": 0}},
                }
            ]
            for index, block in enumerate(blocks):
                start = dict(block)
                if block["type"] == "tool_use":
                    start["input"] = {}
                wire.append({"type": "content_block_start", "index": index, "content_block": start})
                if block["type"] == "tool_use":
                    wire.append(
                        {
                            "type": "content_block_delta",
                            "index": index,
                            "delta": {
                                "type": "input_json_delta",
                                "partial_json": json.dumps(block["input"]),
                            },
                        }
                    )
                wire.append({"type": "content_block_stop", "index": index})
            wire.extend(
                [
                    {
                        "type": "message_delta",
                        "delta": {"stop_reason": "tool_use" if number == 2 else "end_turn"},
                        "usage": {"output_tokens": 20},
                    },
                    {"type": "message_stop"},
                ]
            )
            return wire

        f.server.respond = respond
        result = f.run(
            "--mode",
            "plan",
            "--sandbox",
            input=f"{old_task}\n{new_task}\n/quit\n",
        )
        assert len(f.server.requests) == 5, f"Expected five requests, got {len(f.server.requests)}"
        assert marker in result.stdout
        assert source.read_text() == marker + "\n"
        assert sorted(path.name for path in f.project.iterdir()) == ["marker.txt"]
        kinds = [event["kind"] for event in f.events()]
        assert [kind["tool"] for kind in kinds if kind["type"] == "tool_started"] == ["read"]
        assert sum(kind["type"] == "conversation_compacted" for kind in kinds) == 1
        ended = [kind for kind in kinds if kind["type"] == "turn_ended"]
        assert len(ended) == 2 and all(kind["stop"] == "completed" for kind in ended)
        assert sum(kind["usage"]["input_tokens"] for kind in ended) == 400
        assert sum(kind["usage"]["output_tokens"] for kind in ended) == 80
    print(
        "PASS: Native Anthropic context-error recovery preserves the open signed-thinking/tool round"
    )


def anthropic_context_after_no_reply(binary, resumed=False):
    with fixture(binary, AnthropicNoReplyContextModel) as f:
        marker = "GEARFIFTH_NO_REPLY_" + os.urandom(16).hex()
        source = f.project / "marker.txt"
        source.write_text(marker + "\n")
        f.env["ANTHROPIC_API_KEY"] = "fake-loopback-test-key"
        config = f.home / ".gearfifth/config.toml"
        config.write_text(
            config.read_text()
            .replace('provider="openai-compatible"', 'provider="anthropic"')
            .replace('/v1"', '"')
        )
        # An unanswered request can itself contain a large paste. Its bounded
        # verbatim copy and summary must be smaller than that original request.
        old_task = (
            "feature-no-reply-old: remember that the interface is a terminal. "
            + "Sample terminal output. " * 180
        ).strip()
        new_task = "feature-no-reply-current: read marker.txt and return its exact marker."

        def respond(body):
            number = len(f.server.requests)
            rendered = json.dumps(body)
            if number == 3:
                assert old_task in rendered, "Summary lost the unanswered older task"
                assert new_task not in rendered and marker not in rendered, (
                    "Summary swallowed the current task"
                )
                assert "Write a summary of this session" in rendered
                blocks = [
                    {
                        "type": "text",
                        "text": "The prior task failed without a reply. Its requirement is a terminal interface.",
                    }
                ]
            elif number == 4:
                assert new_task in rendered and marker not in rendered
                blocks = [
                    {
                        "type": "tool_use",
                        "id": "no-reply-read",
                        "name": "read",
                        "input": {"path": "marker.txt"},
                    }
                ]
            elif number == 5:
                assert marker in rendered
                blocks = [{"type": "text", "text": marker}]
            else:
                raise AssertionError(f"Unexpected request {number}; recovery must not loop")
            wire = [
                {
                    "type": "message_start",
                    "message": {"usage": {"input_tokens": 100, "output_tokens": 0}},
                }
            ]
            for index, block in enumerate(blocks):
                start = dict(block)
                if block["type"] == "tool_use":
                    start["input"] = {}
                wire.append({"type": "content_block_start", "index": index, "content_block": start})
                if block["type"] == "tool_use":
                    wire.append(
                        {
                            "type": "content_block_delta",
                            "index": index,
                            "delta": {
                                "type": "input_json_delta",
                                "partial_json": json.dumps(block["input"]),
                            },
                        }
                    )
                wire.append({"type": "content_block_stop", "index": index})
            wire.extend(
                [
                    {
                        "type": "message_delta",
                        "delta": {"stop_reason": "tool_use" if number == 4 else "end_turn"},
                        "usage": {"output_tokens": 20},
                    },
                    {"type": "message_stop"},
                ]
            )
            return wire

        f.server.respond = respond
        base = ["--mode", "plan", "--sandbox"]
        if resumed:
            first = f.run(*base, old_task, success=False)
            assert first.returncode != 0, "First request should fail before returning a reply"
            result = f.run("--continue", input=f"{new_task}\n/quit\n")
        else:
            result = f.run(*base, input=f"{old_task}\n{new_task}\n/quit\n")
        assert len(f.server.requests) == 5, f"Expected five requests, got {len(f.server.requests)}"
        assert marker in result.stdout
        assert source.read_text() == marker + "\n"
        assert sorted(path.name for path in f.project.iterdir()) == ["marker.txt"]
        kinds = [event["kind"] for event in f.events()]
        assert [kind["tool"] for kind in kinds if kind["type"] == "tool_started"] == ["read"]
        assert sum(kind["type"] == "conversation_compacted" for kind in kinds) == 1
        ends = [kind for kind in kinds if kind["type"] == "turn_ended"]
        assert [kind["stop"] for kind in ends] == ["provider_error", "completed"]
        assert sum(kind.get("usage", {}).get("input_tokens", 0) for kind in ends) == 300
        assert sum(kind.get("usage", {}).get("output_tokens", 0) for kind in ends) == 60
    print(
        f"PASS: Native context recovery after an unanswered failed task ({'resumed' if resumed else 'live'})"
    )


def native_helper_reply(blocks):
    """Native streamed blocks with known synthetic counters for helper accounting."""
    wire = [
        {"type": "message_start", "message": {"usage": {"input_tokens": 100, "output_tokens": 0}}}
    ]
    for index, block in enumerate(blocks):
        start = dict(block)
        if block["type"] == "tool_use":
            start["input"] = {}
        wire.append({"type": "content_block_start", "index": index, "content_block": start})
        if block["type"] == "tool_use":
            wire.append(
                {
                    "type": "content_block_delta",
                    "index": index,
                    "delta": {
                        "type": "input_json_delta",
                        "partial_json": json.dumps(block["input"]),
                    },
                }
            )
        wire.append({"type": "content_block_stop", "index": index})
    wire.extend(
        [
            {
                "type": "message_delta",
                "delta": {
                    "stop_reason": "tool_use"
                    if any(b["type"] == "tool_use" for b in blocks)
                    else "end_turn"
                },
                "usage": {"output_tokens": 20},
            },
            {"type": "message_stop"},
        ]
    )
    return wire


def assert_helper_accounting(kinds, requests):
    parents = [k for k in kinds if k["type"] == "assistant_message"]
    helpers = [k for k in kinds if k["type"] == "helper_finished"]
    ended = [k for k in kinds if k["type"] == "turn_ended"]
    assert len(parents) + sum(k["requests"] for k in helpers) == requests
    for counter in ("input_tokens", "output_tokens"):
        reported = sum((k.get("usage") or {}).get(counter, 0) or 0 for k in parents + helpers)
        totals = sum((k.get("usage") or {}).get(counter, 0) or 0 for k in ended)
        assert reported == totals, (counter, reported, totals)
    for helper in helpers:
        start = next(
            i
            for i, k in enumerate(kinds)
            if k["type"] == "tool_started" and k["call_id"] == helper["call_id"]
        )
        finish = next(
            i
            for i, k in enumerate(kinds)
            if k["type"] == "tool_finished" and k["result"]["call_id"] == helper["call_id"]
        )
        assert start < kinds.index(helper) < finish, (
            "Helper usage was not durable before its result"
        )
    assert not any(k["type"] == "helper_activity" for k in kinds), (
        "Transient child activity entered parent log"
    )


def anthropic_startup_overload(binary):
    """Usage alone permits retry; shown text and the attempt limit stop retries."""
    with fixture(binary, RawEventsModel) as f:
        f.configure(limits={"max_task_duration_ms": 10000})
        f.env["ANTHROPIC_API_KEY"] = "fake-loopback-test-key"
        config = f.home / ".gearfifth/config.toml"
        config.write_text(
            config.read_text()
            .replace('provider="openai-compatible"', 'provider="anthropic"')
            .replace('/v1"', '"')
        )
        counts = {"retry": 0, "partial": 0, "exhausted": 0, "unmetered": 0}
        recovered, partial = "GEARFIFTH_OVERLOAD_RECOVERED", "GEARFIFTH_OVERLOAD_PARTIAL"
        overload = {
            "type": "error",
            "error": {"type": "overloaded_error", "message": "Fixture overload"},
        }

        def respond(body):
            task = json.dumps(
                next(message for message in reversed(body["messages"]) if message["role"] == "user")
            )
            (variant,) = [name for name in counts if f"feature-overload-{name}" in task]
            counts[variant] += 1
            if variant in {"retry", "unmetered"} and counts[variant] == 2:
                return native_helper_reply([{"type": "text", "text": recovered}])
            if variant == "unmetered":
                return [overload]
            if variant == "partial":
                return native_helper_reply([{"type": "text", "text": partial}])[:3] + [overload]
            return [
                {
                    "type": "message_start",
                    "message": {"usage": {"input_tokens": 999, "output_tokens": 0}},
                },
                overload,
            ]

        f.server.respond = respond
        result = f.run(
            "--mode",
            "plan",
            input="feature-overload-retry\nfeature-overload-partial\n"
            "feature-overload-exhausted\nfeature-overload-unmetered\n/details\n/quit\n",
        )
        assert counts == {"retry": 2, "partial": 1, "exhausted": 3, "unmetered": 2}, counts
        assert recovered in result.stdout and result.stdout.count(partial) == 1, result.stdout
        assert len(f.server.requests) == 8
        assert f.server.requests[0] == f.server.requests[1], "Retry changed the request"
        assert f.server.requests[3] == f.server.requests[4] == f.server.requests[5]
        kinds = [event["kind"] for event in f.events()]
        ends = [kind for kind in kinds if kind["type"] == "turn_ended"]
        assert [kind["stop"] for kind in ends] == [
            "completed",
            "provider_error",
            "provider_error",
            "completed",
        ]
        assert ends[0]["usage"] == {
            "input_tokens": 1099,
            "output_tokens": 20,
            "coverage": {"attempts": 2, "incomplete_attempts": 1},
        }, ends[0]
        assert ends[1]["usage"] == {
            "input_tokens": 100,
            "output_tokens": 0,
            "coverage": {"attempts": 1, "incomplete_attempts": 1},
        }, ends[1]
        assert ends[2]["usage"] == {
            "input_tokens": 2997,
            "output_tokens": 0,
            "coverage": {"attempts": 3, "incomplete_attempts": 3},
        }, ("Failed attempts lost their reported usage", ends[2])
        replies = [kind for kind in kinds if kind["type"] == "assistant_message"]
        assert replies[0]["usage"]["input_tokens"] == 100, "Retry costs inflated context size"
        assert ends[3]["usage"] == {
            "input_tokens": 100,
            "output_tokens": 20,
            "coverage": {"attempts": 2, "incomplete_attempts": 1},
        }, ends[3]
        assert "Usage incomplete: 1 attempt(s)" in result.stdout, result.stdout
        errors = [kind["error"] for kind in kinds if kind["type"] == "error"]
        assert len(errors) == 2 and all(
            error["code"] == "provider_overloaded" for error in errors
        ), errors
        assert not any(kind["type"] == "tool_started" for kind in kinds)
    print(
        "PASS: Native startup retries count every attempt without inflating context or replaying shown text"
    )


def anthropic_startup_cancel(binary):
    """Stopping before any reply content keeps the usage already received."""
    with fixture(binary, AnthropicPausedStartupModel) as f:
        f.server.startup_paused, f.server.release_startup = threading.Event(), threading.Event()
        f.configure(limits={"max_task_duration_ms": 10000})
        f.env["ANTHROPIC_API_KEY"] = "fake-loopback-test-key"
        config = f.home / ".gearfifth/config.toml"
        config.write_text(
            config.read_text()
            .replace('provider="openai-compatible"', 'provider="anthropic"')
            .replace('/v1"', '"')
        )
        process = subprocess.Popen(
            f.command + ["--json", "--mode", "plan", "feature-startup-cancel"],
            env=f.env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            assert f.server.startup_paused.wait(timeout=4), (
                "Provider never flushed its startup usage"
            )
            # Allow the loopback bridge and client to consume the flushed frame before the signal.
            time.sleep(0.25)
            started = time.monotonic()
            process.send_signal(signal.SIGTERM)
            stdout, stderr = process.communicate(timeout=5)
            seconds = time.monotonic() - started
            (f.home / "startup-cancel-output.json").write_text(
                json.dumps(
                    {
                        "stdout": stdout,
                        "stderr": stderr,
                        "exit_code": process.returncode,
                        "seconds": seconds,
                    }
                )
            )
            assert process.returncode == 143 and seconds < 3, (
                process.returncode,
                seconds,
                stdout,
                stderr,
            )
            assert len(f.server.requests) == 1 and not f.server.errors
            kinds = [event["kind"] for event in f.events()]
            (ended,) = [kind for kind in kinds if kind["type"] == "turn_ended"]
            assert ended["stop"] == "cancelled", ended
            assert ended["usage"] == {
                "input_tokens": 999,
                "output_tokens": 0,
                "coverage": {"attempts": 1, "incomplete_attempts": 1},
            }, ended
            assert not any(kind["type"] in {"tool_started", "assistant_message"} for kind in kinds)
        finally:
            f.server.release_startup.set()
            if process.poll() is None:
                process.kill()
                process.communicate(timeout=5)
    print(
        "PASS: Cancelling native startup stops promptly and keeps the usage received before any reply"
    )


def anthropic_full_window_summary(binary):
    """A final answer can fill the window; only a summary-request copy may be shortened."""
    with fixture(binary, AnthropicScriptedRefusalModel) as f:
        f.env["ANTHROPIC_API_KEY"] = "fake-loopback-test-key"
        config = f.home / ".gearfifth/config.toml"
        config.write_text(
            config.read_text()
            .replace('provider="openai-compatible"', 'provider="anthropic"')
            .replace('/v1"', '"')
        )
        start, end = "GEARFIFTH_FULL_START", "GEARFIFTH_FULL_END"
        answer = start + "éλ" * 6000 + end
        blocks = [
            {
                "type": "thinking",
                "thinking": "A long final answer follows.",
                "signature": "full-window-signature",
            },
            {"type": "redacted_thinking", "data": "full-window-opaque"},
            {"type": "text", "text": answer},
        ]
        limit, summary_done = None, False
        summary_attempts, refused = [], []

        def block_bytes(block):
            return sum(
                len(block.get(key, "").encode())
                for key in ("text", "thinking", "signature", "data")
            )

        def respond(body):
            nonlocal limit, summary_done
            latest = json.dumps(body["messages"][-1], ensure_ascii=False)
            size = sum(
                block_bytes(block) for message in body["messages"] for block in message["content"]
            )
            summary = "Write a summary of this session" in latest
            if summary:
                summary_attempts.append(body)
            if limit is not None and size > limit:
                refused.append(len(f.server.requests))
                return {
                    "type": "error",
                    "error": {
                        "type": "invalid_request_error",
                        "message": f"prompt is too long: {size} > {limit}",
                    },
                }
            if summary:
                shortened = json.dumps(body, ensure_ascii=False)
                assert start in shortened and end in shortened and answer not in shortened
                assert (
                    "full-window-signature" not in shortened
                    and "full-window-opaque" not in shortened
                )
                summary_done = True
                return native_helper_reply(
                    [{"type": "text", "text": "SUMMARY_OF_LARGE_ANSWER: inspected only."}]
                )
            if limit is None:
                assert "feature-full-window-first" in latest
                limit = size + sum(block_bytes(block) for block in blocks)
                wire = native_helper_reply(blocks)
                wire[0]["message"]["usage"]["input_tokens"] = 900
                wire[-2]["usage"]["output_tokens"] = 1100
                wire[-2]["delta"]["stop_reason"] = "max_tokens"
                return wire
            assert summary_done, "A later task ran without recovering the oversized conversation"
            assert "SUMMARY_OF_LARGE_ANSWER" in json.dumps(body) and answer not in json.dumps(
                body, ensure_ascii=False
            )
            if "feature-full-window-resumed" in latest:
                assert "GEARFIFTH_WINDOW_RECOVERED" in json.dumps(body)
            return native_helper_reply([{"type": "text", "text": "GEARFIFTH_WINDOW_RECOVERED"}])

        f.server.respond = respond
        f.run(
            "--mode",
            "plan",
            input="feature-full-window-first "
            + "u" * 1200
            + "\nfeature-full-window-next "
            + "v" * 256
            + "\n/quit\n",
        )
        # These tasks exceed the small amount removed when resume drops old thinking,
        # so the unfixed control remains over the fixture's window after restarting.
        result = f.run("--continue", input="feature-full-window-resumed " + "w" * 256 + "\n/quit\n")
        assert "GEARFIFTH_WINDOW_RECOVERED" in result.stdout, result.stdout + result.stderr
        assert len(f.server.requests) == 6 and refused == [2, 3], (len(f.server.requests), refused)
        assert len(summary_attempts) == 2
        before, bounded = summary_attempts
        changed = [
            i
            for i, (left, right) in enumerate(zip(before["messages"], bounded["messages"]))
            if left != right
        ]
        assert len(before["messages"]) == len(bounded["messages"]) and len(changed) == 1, changed
        (index,) = changed
        assert before["messages"][index]["role"] == "assistant"
        expected = json.loads(json.dumps(before))
        expected["messages"][index] = bounded["messages"][index]
        assert expected == bounded, (
            "Fallback changed more than the final answer in the summary request"
        )
        kinds = [event["kind"] for event in f.events()]
        first = next(kind for kind in kinds if kind["type"] == "assistant_message")
        assert first["content"] == blocks, "The original final answer was rewritten in the session"
        assert sum(kind["type"] == "conversation_compacted" for kind in kinds) == 1
        assert not any(kind["type"] == "tool_started" for kind in kinds)
        ended = [kind for kind in kinds if kind["type"] == "turn_ended"]
        assert [kind["stop"] for kind in ended] == ["output_limit", "completed", "completed"]
        assert ended[1]["usage"] == {
            "input_tokens": 200,
            "output_tokens": 40,
            "coverage": {"attempts": 4, "incomplete_attempts": 2},
        }, ended[1]
    print(
        "PASS: Native full-window answer recovers with one bounded summary copy and preserves history on resume"
    )


def anthropic_compaction_wait(binary):
    """A failed recovery is not paid for repeatedly; manual failure usage stays separate."""
    with fixture(binary, AnthropicScriptedRefusalModel) as f:
        f.env["ANTHROPIC_API_KEY"] = "fake-loopback-test-key"
        config = f.home / ".gearfifth/config.toml"
        config.write_text(
            config.read_text()
            .replace('provider="openai-compatible"', 'provider="anthropic"')
            .replace('/v1"', '"')
        )
        summaries = {"system": 0, "manual": 0}

        def respond(body):
            last = json.dumps(body["messages"][-1])
            if "Write a summary of this session" in last:
                manual = "MANUAL_FAILURE_SENTINEL" in last
                summaries["manual" if manual else "system"] += 1
                wire = native_helper_reply(
                    [
                        {
                            "type": "tool_use",
                            "id": "must-not-execute",
                            "name": "read",
                            "input": {"path": "absent.txt"},
                        }
                    ]
                )
                wire[0]["message"]["usage"]["input_tokens"] = 5100 if manual else 100000
                wire[-2]["usage"]["output_tokens"] = 12 if manual else 40
                return wire
            if "feature-compaction-first" in last:
                wire = native_helper_reply([{"type": "text", "text": "First task completed."}])
                wire[0]["message"]["usage"]["input_tokens"] = 100000
                wire[-2]["usage"]["output_tokens"] = 500
                return wire
            return {
                "type": "error",
                "error": {"type": "invalid_request_error", "message": "prompt is too long"},
            }

        f.server.respond = respond
        f.run(
            "--mode",
            "plan",
            input="feature-compaction-first\nfeature-compaction-second\n"
            "feature-compaction-third\n/quit\n",
        )
        f.run(
            "--continue",
            input="feature-compaction-fourth\n/compact MANUAL_FAILURE_SENTINEL\n/quit\n",
        )
        assert summaries == {"system": 1, "manual": 1}, summaries
        assert len(f.server.requests) == 6
        kinds = [event["kind"] for event in f.events()]
        ended = [kind for kind in kinds if kind["type"] == "turn_ended"]
        assert [kind["stop"] for kind in ended] == [
            "completed",
            "provider_error",
            "provider_error",
            "provider_error",
        ]
        assert not any(kind["type"] in {"tool_started", "conversation_compacted"} for kind in kinds)
        failures = [kind for kind in kinds if kind["type"] == "compaction_failed"]
        (manual,) = [kind for kind in failures if kind.get("by") == "user"]
        assert manual["usage"] == {
            "input_tokens": 5100,
            "output_tokens": 12,
            "coverage": {"attempts": 1, "incomplete_attempts": 0},
        }, manual
        assert len([kind for kind in failures if kind.get("by", "system") == "system"]) == 1
        (record,) = recorded_task_usage(f.home / ".gearfifth/sessions")
        assert (
            sum((usage or {}).get("input_tokens", 0) for usage in record["reported_task_usage"])
            == 200000
        )
        assert (
            sum((usage or {}).get("output_tokens", 0) for usage in record["reported_task_usage"])
            == 540
        )
        (outside,) = record["reported_manual_compaction_usage"]
        assert outside["event"] == "compaction_failed" and outside["usage"] == manual["usage"]
    print(
        "PASS: Native failed-compaction wait survives resume; manual retry usage is durable and separate"
    )


def anthropic_repeated_reads(binary, failed=False):
    """References cover one reply and older successful bases, while an explicit reread stays full."""
    with fixture(binary, RawEventsModel) as f:
        f.env["ANTHROPIC_API_KEY"] = "fake-loopback-test-key"
        config = f.home / ".gearfifth/config.toml"
        config.write_text(
            config.read_text()
            .replace('provider="openai-compatible"', 'provider="anthropic"')
            .replace('/v1"', '"')
        )
        source = f.project / "data.txt"
        original = "".join(f"line {i:02}: repeated native read content café\n" for i in range(80))
        source.write_text(original)
        observed = {}
        finish = 4 if failed else 3
        thinking = [
            {
                "type": "thinking",
                "thinking": "Read the same file.",
                "signature": "repeat-signature",
            },
            {"type": "redacted_thinking", "data": "repeat-opaque"},
        ]

        def read(call_id):
            return {
                "type": "tool_use",
                "id": call_id,
                "name": "read",
                "input": {"path": "data.txt"},
            }

        def results(body):
            # Cache hints move with the newest message; compare the actual tool-result content.
            return {
                block["tool_use_id"]: {
                    key: value for key, value in block.items() if key != "cache_control"
                }
                for message in body["messages"]
                for block in message.get("content", [])
                if isinstance(block, dict) and block.get("type") == "tool_result"
            }

        def respond(body):
            number = len(f.server.requests)
            if number == 1:
                return native_helper_reply(
                    thinking + [read(key) for key in (["r1"] if failed else ["r1", "r2", "r3"])]
                )
            if number == 2:
                observed["first"] = results(body)
                observed["thinking_replay"] = next(
                    message["content"][:2]
                    for message in body["messages"]
                    if message["role"] == "assistant"
                )
                if failed:
                    source.unlink()  # Only the fixture mutates its private project.
                return native_helper_reply([read("r2" if failed else "r4")])
            if failed and number == 3:
                observed["failed"] = results(body)
                source.write_text(original)
                return native_helper_reply([read("r3")])
            if number in (finish, finish + 1):
                observed["live" if number == finish else "resumed"] = results(body)
                return native_helper_reply([{"type": "text", "text": "GEARFIFTH_REPEAT_DONE"}])
            raise AssertionError(f"Unexpected repeated-read request {number}")

        f.server.respond = respond
        f.run("--mode", "plan", "--sandbox", "feature-repeat-read")
        result = f.run("--continue", input="feature-repeat-resumed\n/quit\n")
        assert "GEARFIFTH_REPEAT_DONE" in result.stdout and len(f.server.requests) == finish + 1
        assert source.read_text() == original and observed["thinking_replay"] == thinking
        full = observed["first"]["r1"]["content"]
        assert len(full.encode()) > 512 and "line 00" in full and "line 79" in full
        assert observed["live"] == observed["resumed"], "Resume changed the tool-result history"
        expected = {"r3"} if failed else {"r2", "r3"}
        for key in expected:
            shown = observed["live"][key]["content"]
            assert shown.startswith("[Same output as call r1 above"), (key, shown)
            assert len(shown.encode()) < len(full.encode()) // 2
        if failed:
            assert observed["failed"]["r2"].get("is_error"), observed["failed"]
            assert not observed["live"]["r3"].get("is_error", False)
        else:
            assert observed["live"]["r4"]["content"] == full, (
                "An explicit reread after a seen reference stayed short"
            )
        kinds = [event["kind"] for event in f.events()]
        shortened = {
            kind["call_id"]: kind["refers_to"]
            for kind in kinds
            if kind["type"] == "result_shortened" and kind.get("refers_to")
        }
        assert shortened == {key: "r1" for key in expected}, shortened
        ended = [kind for kind in kinds if kind["type"] == "turn_ended"]
        assert len(ended) == 2 and all(kind["stop"] == "completed" for kind in ended)
        assert sum(kind["usage"]["input_tokens"] for kind in ended) == (finish + 1) * 100
    print(
        f"PASS: Native repeated reads keep correct references and resume history ({'older base after failure' if failed else 'same reply and explicit reread'})"
    )


def anthropic_fork(binary):
    """A branch replays only its chosen prefix, with independent parent/child resumes."""
    with fixture(binary, RawEventsModel) as f:
        f.configure(isolated_auto("read_only"))
        f.env["ANTHROPIC_API_KEY"] = "fake-loopback-test-key"
        config = f.home / ".gearfifth/config.toml"
        config.write_text(
            config.read_text()
            .replace('provider="openai-compatible"', 'provider="anthropic"')
            .replace('/v1"', '"')
        )
        markers = ["FORK_READ_" + os.urandom(16).hex() for _ in range(2)]
        for i, marker in enumerate(markers):
            (f.project / f"marker-{i}.txt").write_text(marker + "\n")

        def respond(body):
            number = len(f.server.requests)
            history = json.dumps(body["messages"])
            if number in (1, 3):
                i = (number - 1) // 2
                blocks = [
                    {
                        "type": "thinking",
                        "thinking": "Read this task's file.",
                        "signature": f"fork-signature-{i}",
                    },
                    {"type": "redacted_thinking", "data": f"fork-opaque-{i}"},
                    {
                        "type": "tool_use",
                        "id": f"fork-read-{i}",
                        "name": "read",
                        "input": {"path": f"marker-{i}.txt"},
                    },
                ]
            elif number in (2, 4):
                i = number // 2 - 1
                assert markers[i] in history and f"fork-signature-{i}" in history
                assert f"fork-opaque-{i}" in history, "Ordinary native replay lost opaque thinking"
                blocks = [{"type": "text", "text": f"FORK_PARENT_DONE_{i}"}]
            else:
                assert "fork-signature-" not in history and "fork-opaque-" not in history, (
                    "Fork/resume replay restored thinking that normal resume omits"
                )
                assert markers[0] in history and "FORK_PARENT_DONE_0" in history
                if number in (5, 7, 8):
                    assert markers[1] not in history and "feature-fork-excluded" not in history
                    assert (
                        "FORK_PARENT_DONE_1" not in history
                        and "FORK_PARENT_CONTINUED" not in history
                    )
                if number == 5:
                    assert "feature-fork-child" in history
                    text = "FORK_CHILD_DONE"
                elif number == 6:
                    assert markers[1] in history and "FORK_PARENT_DONE_1" in history
                    assert "feature-fork-child" not in history and "FORK_CHILD_DONE" not in history
                    text = "FORK_PARENT_CONTINUED"
                elif number == 7:
                    assert "feature-fork-child" in history and "FORK_CHILD_DONE" in history
                    text = "FORK_CHILD_RESUMED"
                elif number == 8:
                    assert "feature-fork-child" not in history and "FORK_CHILD_DONE" not in history
                    assert "FORK_CHILD_RESUMED" not in history and "feature-fork-nested" in history
                    text = "FORK_NESTED_DONE"
                else:
                    raise AssertionError(f"Unexpected request {number}")
                blocks = [{"type": "text", "text": text}]
            return native_helper_reply(blocks)

        f.server.respond = respond
        f.run(
            "--mode",
            "plan",
            "--sandbox",
            input="feature-fork-kept\nfeature-fork-excluded\n/quit\n",
        )
        directory = f.home / ".gearfifth/sessions"
        (parent,) = directory.glob("*.jsonl")

        def rows(path):
            return [json.loads(line) for line in path.read_text().splitlines()]

        parent_rows = rows(parent)
        task = next(row["seq"] for row in parent_rows if row["kind"]["type"] == "user_message")
        end = next(row["seq"] for row in parent_rows if row["kind"]["type"] == "turn_ended")

        def fork(source, after, task_text):
            before = set(directory.glob("*.jsonl"))
            original = source.read_bytes()
            arguments = ["--resume", source.stem, "--fork-session"]
            if after is not None:
                arguments += ["--after", str(after)]
            result = f.run(*arguments, input=task_text + "\n/quit\n" if task_text else "/quit\n")
            assert source.read_bytes() == original, (
                "Creating or using a branch changed its parent log"
            )
            created = set(directory.glob("*.jsonl")) - before
            assert len(created) == 1, created
            child = created.pop()
            assert child.stem != source.stem
            output = result.stdout + result.stderr
            assert "not forked" in output.lower() and str(f.project) in output, output
            return child

        child = fork(parent, 1, "feature-fork-child")
        child_rows = rows(child)
        assert [{**row, "session": parent.stem} for row in child_rows[:end]] == parent_rows[:end], (
            "Fork changed the selected event prefix beyond its session id"
        )
        origin = child_rows[end]["kind"]
        assert origin == {
            "type": "session_forked",
            "from": parent.stem,
            "after_task": task,
            "parent_seq": end,
        }, origin
        child_before = child.read_bytes()
        f.run("--resume", parent.stem, input="feature-fork-parent-resume\n/quit\n")
        assert child.read_bytes() == child_before, "Resuming the parent changed its child"
        parent_after = parent.read_bytes()
        resumed = f.run("--resume", child.stem, input="feature-fork-child-resume\n/quit\n")
        assert parent.read_bytes() == parent_after, "Resuming the child changed its parent"
        assert parent.stem in resumed.stdout + resumed.stderr, "Resume omitted branch parentage"
        exported = f.run("export", child.stem)
        assert parent.stem in exported.stdout and "fork" in exported.stdout.lower()
        nested = fork(child, 1, "feature-fork-nested")
        nested_origin = rows(nested)[end]["kind"]
        assert nested_origin == {
            "type": "session_forked",
            "from": child.stem,
            "after_task": task,
            "parent_seq": end,
        }, nested_origin
        # Later mode changes are not part of "the conversation when the task ended".
        f.run("--resume", parent.stem, input="/mode build\n/quit\n")
        default = fork(parent, None, "")
        latest = rows(parent)
        last_task = next(
            row["seq"] for row in reversed(latest) if row["kind"]["type"] == "user_message"
        )
        last_end = next(
            row["seq"] for row in reversed(latest) if row["kind"]["type"] == "turn_ended"
        )
        assert any(row["kind"]["type"] == "mode_changed" for row in latest[last_end:])
        assert rows(default)[last_end]["kind"] == {
            "type": "session_forked",
            "from": parent.stem,
            "after_task": last_task,
            "parent_seq": last_end,
        }
        assert not any(row["kind"]["type"] == "mode_changed" for row in rows(default))
        assert len(f.server.requests) == 8, (
            "Fork/export without a task unexpectedly called the provider"
        )
        assert len(list(directory.glob("*.jsonl"))) == 4
        for path in directory.glob("*.jsonl"):
            assert all(row["session"] == path.stem for row in rows(path))
            assert all(
                row["kind"]["stop"] == "completed"
                for row in rows(path)
                if row["kind"]["type"] == "turn_ended"
            )
        for i, marker in enumerate(markers):
            assert (f.project / f"marker-{i}.txt").read_text() == marker + "\n"
    print("PASS: Native forks preserve the selected history, parentage and independent resumes")


def anthropic_effort(binary):
    """Effort reaches parent, helper and summary, and is selected anew on resume."""
    with fixture(binary, RawEventsModel) as f:
        f.configure(isolated_auto("read_only"))
        f.env["ANTHROPIC_API_KEY"] = "fake-loopback-test-key"
        config = f.home / ".gearfifth/config.toml"
        config.write_text(
            config.read_text()
            .replace('provider="openai-compatible"', 'provider="anthropic"')
            .replace('/v1"', '"')
        )
        marker = "EFFORT_READ_" + os.urandom(16).hex()
        source = f.project / "marker.txt"
        source.write_text(marker + "\n")

        def respond(body):
            number = len(f.server.requests)
            if number <= 5:
                assert body.get("output_config") == {"effort": "low"}, body.get("output_config")
            elif number == 6:
                assert body.get("output_config") == {"effort": "high"}, body.get("output_config")
            elif number == 7:
                assert "output_config" not in body, (
                    "Resume inherited an earlier invocation's effort"
                )
            else:
                raise AssertionError(f"Unexpected request {number}")
            assert "reasoning_effort" not in body and "reasoning" not in body
            if number == 1:
                blocks = [
                    {
                        "type": "tool_use",
                        "id": "effort-helper",
                        "name": "task",
                        "input": {
                            "description": "Read marker",
                            "prompt": "Read marker.txt and report its contents.",
                        },
                    }
                ]
            elif number == 2:
                assert "task" not in {tool["name"] for tool in body["tools"]}
                blocks = [
                    {
                        "type": "tool_use",
                        "id": "effort-read",
                        "name": "read",
                        "input": {"path": "marker.txt"},
                    }
                ]
            else:
                if number == 3:
                    assert marker in json.dumps(body), "Helper did not read the file"
                if number == 5:
                    assert "Write a summary of this session" in json.dumps(body)
                blocks = [{"type": "text", "text": "EFFORT_DONE: inspected marker.txt."}]
            return native_helper_reply(blocks)

        f.server.respond = respond
        first = f.run(
            "--subagents",
            "--effort",
            "low",
            "--mode",
            "plan",
            "--sandbox",
            input="feature-effort\n/compact\n/quit\n",
        )
        assert "EFFORT_DONE" in first.stdout and len(f.server.requests) == 5
        high = f.run("--effort=high", "--continue", input="feature-effort-high\n/quit\n")
        default = f.run("--continue", input="feature-effort-default\n/quit\n")
        assert "EFFORT_DONE" in high.stdout and "EFFORT_DONE" in default.stdout
        assert len(f.server.requests) == 7
        invalid = f.run("--effort", "turbo", "--continue", success=False)
        assert invalid.returncode != 0 and 'unknown effort "turbo"' in invalid.stderr
        assert len(f.server.requests) == 7, "Invalid effort reached the provider"
        kinds = [row["kind"] for row in f.events()]
        assert sum(k["type"] == "conversation_compacted" for k in kinds) == 1
        assert sum(k["type"] == "helper_finished" for k in kinds) == 1
        assert all(k["stop"] == "completed" for k in kinds if k["type"] == "turn_ended")
        assert source.read_text() == marker + "\n"
    print(
        "PASS: Native effort covers parent/helper/summary, explicit/default resume and invalid input"
    )


def anthropic_thinking_recovery(binary, variant="live"):
    resumed, repeated, invalid = variant == "resume", variant == "repeated", variant == "invalid"
    exhausted = variant == "exhausted"
    with fixture(binary, AnthropicThinkingMismatchModel) as f:
        f.configure(isolated_auto("read_only"), limits={"max_turns": 3 if exhausted else 7})
        markers = ["THINKING_READ_" + os.urandom(16).hex() for _ in range(3)]
        for i, marker in enumerate(markers):
            (f.project / f"marker-{i}.txt").write_text(marker + "\n")
        f.env["ANTHROPIC_API_KEY"] = "fake-loopback-test-key"
        config = f.home / ".gearfifth/config.toml"
        config.write_text(
            config.read_text()
            .replace('provider="openai-compatible"', 'provider="anthropic"')
            .replace('/v1"', '"')
        )
        mismatch = (
            "messages.3.content.1: Invalid `signature` in `thinking` block. "
            "The block is bound to a different conversation."
        )
        f.server.refusals = {
            3: "Invalid `signature` in `thinking` block. Could not decrypt signature."
            if invalid
            else mismatch
        }
        if repeated:
            f.server.refusals[5] = mismatch

        def round_blocks(index):
            return [
                {"type": "text", "text": f"Inspect file {index}."},
                {
                    "type": "thinking",
                    "thinking": f"Read file {index} before answering.",
                    "signature": f"binding-signature-{index}",
                },
                {"type": "redacted_thinking", "data": f"binding-opaque-{index}"},
                {
                    "type": "tool_use",
                    "id": f"binding-read-{index}",
                    "name": "read",
                    "input": {"path": f"marker-{index}.txt"},
                },
            ]

        def respond(_body):
            number = len(f.server.requests)
            if number in (1, 2):
                blocks = round_blocks(number - 1)
            elif number == 4:
                blocks = (
                    round_blocks(2)
                    if repeated
                    else [{"type": "text", "text": "GEARFIFTH_THINKING_RECOVERED"}]
                )
            elif number == 5 and resumed:
                blocks = [{"type": "text", "text": "GEARFIFTH_THINKING_RESUMED"}]
            else:
                raise AssertionError(f"Unexpected thinking recovery request {number}")
            return native_helper_reply(blocks)

        f.server.respond = respond
        arguments = ["--mode", "plan", "--sandbox"]
        if exhausted:
            result = f.run(
                *arguments,
                input="feature-thinking-recovery\nfeature-thinking-after-budget\n/quit\n",
            )
        else:
            result = f.run(*arguments, "feature-thinking-recovery", success=False)
        expected_calls = 3 if invalid else 5 if repeated else 4
        assert len(f.server.requests) == expected_calls, (
            "Thinking recovery repeated or never reached its retry"
        )
        refused = f.server.requests[2]
        assert all(marker in json.dumps(refused) for marker in markers[:2])
        assert all(f"binding-signature-{i}" in json.dumps(refused) for i in range(2))
        if not invalid and not exhausted:
            expected = json.loads(json.dumps(refused))
            for message in expected["messages"]:
                message["content"] = [
                    block
                    for block in message["content"]
                    if block["type"] not in {"thinking", "redacted_thinking"}
                ]
            assert f.server.requests[3] == expected, (
                "Recovery changed content beyond the rejected thinking blocks"
            )
        if exhausted:
            history = json.dumps(f.server.requests[3]["messages"])
            assert "feature-thinking-after-budget" in history, (
                "A retry escaped the exhausted task's limit"
            )
            assert "binding-signature-" not in history and "binding-opaque-" not in history, (
                "Rejected thinking survived into the next live task"
            )
            assert all(marker in history for marker in markers[:2]), (
                "Dropping thinking lost tool results"
            )
        if repeated:
            assert "binding-signature-2" in json.dumps(f.server.requests[4]), (
                "Second refusal did not follow fresh thinking"
            )
        if invalid or repeated:
            assert result.returncode != 0
        else:
            assert result.returncode == 0 and "GEARFIFTH_THINKING_RECOVERED" in result.stdout
        if resumed:
            result = f.run("--continue", input="feature-thinking-after-resume\n/quit\n")
            expected_calls += 1
            assert (
                len(f.server.requests) == expected_calls
                and "GEARFIFTH_THINKING_RESUMED" in result.stdout
            )
            history = json.dumps(f.server.requests[-1]["messages"])
            assert "binding-signature-" not in history and "binding-opaque-" not in history
            assert (
                all(marker in history for marker in markers[:2])
                and "GEARFIFTH_THINKING_RECOVERED" in history
            )
        kinds = [event["kind"] for event in f.events()]
        dropped = [kind for kind in kinds if kind["type"] == "thinking_dropped"]
        assert len(dropped) == (0 if invalid else 2 if repeated else 1), dropped
        if dropped:
            assert dropped[0]["error"]["code"] == "provider_thinking_mismatch", dropped
            # The durable drop precedes the reply to the recovered request.
            replies = [i for i, kind in enumerate(kinds) if kind["type"] == "assistant_message"]
            assert replies[1] < kinds.index(dropped[0]) < replies[2]
        ends = [kind for kind in kinds if kind["type"] == "turn_ended"]
        assert len(ends) == (2 if resumed or exhausted else 1)
        assert ends[0]["stop"] == (
            "provider_error" if invalid or repeated or exhausted else "completed"
        ), ends
        if repeated or exhausted:
            assert kinds.index(dropped[-1]) < kinds.index(ends[0]), (
                "Rejected thinking was not durably cleared before stopping"
            )
        if exhausted:
            assert ends[1]["stop"] == "completed", ends
        if invalid or repeated or exhausted:
            errors = [kind["error"] for kind in kinds if kind["type"] == "error"]
            assert errors[-1]["code"] == (
                "provider_bad_request" if invalid else "provider_thinking_mismatch"
            ), errors
        reported = expected_calls - (2 if repeated else 1)
        assert sum(kind["usage"]["input_tokens"] for kind in ends) == reported * 100
        assert sum(kind["usage"]["output_tokens"] for kind in ends) == reported * 20
        assert sum(kind["type"] == "tool_started" for kind in kinds) == (3 if repeated else 2)
        assert not any(kind["type"] == "conversation_compacted" for kind in kinds)
        for i, marker in enumerate(markers):
            assert (f.project / f"marker-{i}.txt").read_text() == marker + "\n"
    print(
        f"PASS: Native thinking mismatch recovery preserves tools, bounds retries and accounts for refusals ({variant})"
    )


def anthropic_helper_isolation(binary, resumed=False):
    with fixture(binary, RawEventsModel) as f:
        f.configure(isolated_auto("workspace_write"))
        marker = "GEARFIFTH_CHILD_PRIVATE_" + os.urandom(16).hex()
        private_parent = "PARENT_HISTORY_" + os.urandom(16).hex()
        guidance = "PROJECT_GUIDANCE_" + os.urandom(16).hex()
        summary = "The helper inspected marker.txt; the parent must read it before editing."
        source = f.project / "marker.txt"
        source.write_text(marker + "\n")
        (f.project / "AGENTS.md").write_text(
            "Include this instruction in helper context: " + guidance + "\n"
        )
        f.env["ANTHROPIC_API_KEY"] = "fake-loopback-test-key"
        config = f.home / ".gearfifth/config.toml"
        config.write_text(
            config.read_text()
            .replace('provider="openai-compatible"', 'provider="anthropic"')
            .replace('/v1"', '"')
        )
        thinking = {
            "type": "thinking",
            "thinking": "Read the file in the helper's own context.",
            "signature": "helper-signed-round",
        }
        redacted = {"type": "redacted_thinking", "data": "helper-opaque-round"}

        def tool(name, call_id, arguments):
            return {"type": "tool_use", "id": call_id, "name": name, "input": arguments}

        def results(body):
            return {
                block["tool_use_id"]: block
                for message in body["messages"]
                for block in message.get("content", [])
                if isinstance(block, dict) and block.get("type") == "tool_result"
            }

        def respond(body):
            number = len(f.server.requests)
            rendered = json.dumps(body)
            assert not (f.project / "child-write.txt").exists(), "Helper wrote a file"
            assert not (f.project / "child-shell.txt").exists(), "Helper ran a command"
            if number == 1:
                assert "task" in {item["name"] for item in body["tools"]}
                assert private_parent in rendered and marker not in rendered
                blocks = [
                    tool(
                        "task",
                        "parent-helper",
                        {
                            "description": "Inspect marker",
                            "prompt": "Read marker.txt, then report that it was inspected without quoting its contents.",
                        },
                    )
                ]
            elif number == 2:
                names = {item["name"] for item in body["tools"]}
                assert "read" in names and names <= {"read", "list", "glob", "grep", "map"}, names
                assert private_parent not in rendered and marker not in rendered, (
                    "Child inherited parent history"
                )
                assert guidance in rendered, "Child lost applicable project instructions"
                blocks = [
                    thinking,
                    redacted,
                    tool(
                        "write", "child-write", {"path": "child-write.txt", "content": "forbidden"}
                    ),
                    tool("shell", "child-shell", {"command": "printf forbidden > child-shell.txt"}),
                    tool("task", "child-nested", {"prompt": "Try to start another helper."}),
                    tool("read", "child-read", {"path": "marker.txt"}),
                ]
            elif number == 3:
                reply_results = results(body)
                assert marker in json.dumps(reply_results["child-read"])
                assert not reply_results["child-read"].get("is_error", False)
                assert all(
                    reply_results[key].get("is_error")
                    for key in ("child-write", "child-shell", "child-nested")
                ), reply_results
                prior = next(
                    message
                    for message in reversed(body["messages"])
                    if message["role"] == "assistant"
                )
                assert prior["content"][:2] == [thinking, redacted], "Child thinking replay changed"
                blocks = [{"type": "text", "text": summary}]
            elif resumed and number == 4:
                assert summary in rendered and marker not in rendered, (
                    "Child raw context leaked into the parent"
                )
                blocks = [{"type": "text", "text": "Helper exploration complete."}]
            else:
                step = number - (5 if resumed else 4)
                reply_results = results(body)
                if step == 0:
                    assert summary in rendered and marker not in rendered
                    assert "helper-signed-round" not in rendered and "child-read" not in rendered
                    assert "helper_finished" not in rendered
                    blocks = [
                        tool(
                            "edit",
                            "parent-unread-edit",
                            {
                                "path": "marker.txt",
                                "old": "GEARFIFTH_CHILD_PRIVATE_",
                                "new": "GEARFIFTH_PARENT_EDITED_",
                            },
                        )
                    ]
                elif step == 1:
                    assert reply_results["parent-unread-edit"].get("is_error"), (
                        "Child read authorized parent edit"
                    )
                    assert source.read_text() == marker + "\n"
                    blocks = [tool("read", "parent-own-read", {"path": "marker.txt"})]
                elif step == 2:
                    assert marker in json.dumps(reply_results["parent-own-read"])
                    blocks = [
                        tool(
                            "edit",
                            "parent-read-edit",
                            {
                                "path": "marker.txt",
                                "old": "GEARFIFTH_CHILD_PRIVATE_",
                                "new": "GEARFIFTH_PARENT_EDITED_",
                            },
                        )
                    ]
                elif step == 3:
                    assert not reply_results["parent-read-edit"].get("is_error", False)
                    blocks = [{"type": "text", "text": "GEARFIFTH_HELPER_DONE"}]
                else:
                    raise AssertionError(f"Unexpected request {number}")
            return native_helper_reply(blocks)

        f.server.respond = respond
        base = ["--subagents", "--mode", "build", "--sandbox"]
        result = f.run(*base, "feature-helper-isolation " + private_parent)
        if resumed:
            result = f.run(
                "--subagents", "--continue", input="feature-helper-after-resume\n/quit\n"
            )
        calls = 8 if resumed else 7
        assert len(f.server.requests) == calls
        assert "GEARFIFTH_HELPER_DONE" in result.stdout
        assert (
            source.read_text()
            == marker.replace("GEARFIFTH_CHILD_PRIVATE_", "GEARFIFTH_PARENT_EDITED_") + "\n"
        )
        assert sorted(path.name for path in f.project.iterdir()) == ["AGENTS.md", "marker.txt"]
        logs = [
            [json.loads(line) for line in path.read_text().splitlines()]
            for path in (f.home / ".gearfifth/sessions").rglob("*.jsonl")
        ]
        parents = [
            events
            for events in logs
            if any(
                row.get("kind", {}).get("type") == "user_message"
                and private_parent in row["kind"].get("text", "")
                for row in events
            )
        ]
        assert len(parents) == 1, "Parent session log is missing or duplicated"
        kinds = [event["kind"] for event in parents[0]]
        unread = next(
            k
            for k in kinds
            if k["type"] == "tool_call_rejected" and k["call_id"] == "parent-unread-edit"
        )
        assert unread["error"]["code"] == "stale_read"
        outputs = {
            k["result"]["call_id"]: k["result"] for k in kinds if k["type"] == "tool_finished"
        }
        assert not outputs["parent-helper"].get("observed"), (
            "Child observations entered parent replay"
        )
        ends = [k for k in kinds if k["type"] == "turn_ended"]
        assert len(ends) == (2 if resumed else 1) and all(k["stop"] == "completed" for k in ends)
        assert sum(k["usage"]["input_tokens"] for k in ends) == calls * 100
        assert sum(k["usage"]["output_tokens"] for k in ends) == calls * 20
        assert_helper_accounting(kinds, calls)
    print(
        f"PASS: Native helper isolation, read-only tools, parent read gate and usage ({'resumed' if resumed else 'live'})"
    )


def anthropic_helper_request_cap(binary, caps=(1, 3)):
    for cap in caps:
        with fixture(binary, RawEventsModel) as f:
            f.configure(limits={"max_turns": cap})
            (f.project / "marker.txt").write_text("bounded helper fixture\n")
            f.env["ANTHROPIC_API_KEY"] = "fake-loopback-test-key"
            config = f.home / ".gearfifth/config.toml"
            config.write_text(
                config.read_text()
                .replace('provider="openai-compatible"', 'provider="anthropic"')
                .replace('/v1"', '"')
            )
            task = "feature-helper-budget-" + os.urandom(8).hex()

            def respond(body):
                number = len(f.server.requests)
                names = {item["name"] for item in body.get("tools", [])}
                if number == 1:
                    assert "task" in names
                    blocks = [
                        {
                            "type": "tool_use",
                            "id": "limited-helper",
                            "name": "task",
                            "input": {
                                "prompt": "Read marker.txt repeatedly while tools are offered."
                            },
                        }
                    ]
                elif "task" in names or not names:
                    blocks = [{"type": "text", "text": "The bounded helper run is complete."}]
                else:
                    blocks = [
                        {
                            "type": "tool_use",
                            "id": f"budget-read-{number}",
                            "name": "read",
                            "input": {"path": "marker.txt"},
                        }
                    ]
                return native_helper_reply(blocks)

            f.server.respond = respond
            f.run(
                "--subagents",
                "--mode",
                "plan",
                "--sandbox",
                task,
                success=False,
            )
            assert 1 <= len(f.server.requests) <= cap, (
                f"Helper escaped the aggregate {cap}-request budget"
            )
            logs = [
                [json.loads(line) for line in path.read_text().splitlines()]
                for path in (f.home / ".gearfifth/sessions").rglob("*.jsonl")
            ]
            parents = [
                events
                for events in logs
                if any(
                    row.get("kind", {}).get("type") == "user_message"
                    and row["kind"].get("text") == task
                    for row in events
                )
            ]
            assert len(parents) == 1
            ends = [row["kind"] for row in parents[0] if row["kind"]["type"] == "turn_ended"]
            assert len(ends) == 1 and ends[0]["stop"] in {"completed", "turn_limit"}, ends
            assert ends[0]["usage"]["input_tokens"] == len(f.server.requests) * 100
            assert ends[0]["usage"]["output_tokens"] == len(f.server.requests) * 20
            assert (f.project / "marker.txt").read_text() == "bounded helper fixture\n"
            assert_helper_accounting([row["kind"] for row in parents[0]], len(f.server.requests))
        print(f"PASS: Native helper calls stay within the parent's {cap}-request limit and usage")


def anthropic_helper_final_request(binary, late_call=False):
    with fixture(binary, RawEventsModel) as f:
        f.configure(limits={"max_turns": 4})
        marker = "HELPER_FINAL_READ_" + os.urandom(16).hex()
        (f.project / "marker.txt").write_text(marker + "\n")
        (f.project / "late.txt").write_text("This read must not run.\n")
        f.env["ANTHROPIC_API_KEY"] = "fake-loopback-test-key"
        config = f.home / ".gearfifth/config.toml"
        config.write_text(
            config.read_text()
            .replace('provider="openai-compatible"', 'provider="anthropic"')
            .replace('/v1"', '"')
        )
        thinking = {
            "type": "thinking",
            "thinking": "Inspect the file before answering.",
            "signature": "helper-final-signature",
        }
        redacted = {"type": "redacted_thinking", "data": "helper-final-opaque"}
        child_round = [
            thinking,
            redacted,
            {
                "type": "tool_use",
                "id": "final-child-read",
                "name": "read",
                "input": {"path": "marker.txt"},
            },
        ]
        answer = "The helper inspected marker.txt within its request limit."

        def respond(body):
            number = len(f.server.requests)
            if number == 1:
                blocks = [
                    {
                        "type": "tool_use",
                        "id": "final-helper",
                        "name": "task",
                        "input": {"prompt": "Read marker.txt and report that you inspected it."},
                    }
                ]
            elif number == 2:
                blocks = child_round
            elif number == 3:
                blocks = (
                    [
                        {
                            "type": "tool_use",
                            "id": "too-late-read",
                            "name": "read",
                            "input": {"path": "late.txt"},
                        }
                    ]
                    if late_call
                    else [{"type": "text", "text": answer}]
                )
            elif number == 4:
                blocks = [{"type": "text", "text": "GEARFIFTH_HELPER_FINAL_DONE"}]
            else:
                raise AssertionError("Helper consumed the request reserved for its parent")
            return native_helper_reply(blocks)

        f.server.respond = respond
        result = f.run(
            "--subagents",
            "--mode",
            "plan",
            "--sandbox",
            "feature-helper-final-request",
        )
        assert len(f.server.requests) == 4 and "GEARFIFTH_HELPER_FINAL_DONE" in result.stdout
        first, final, parent = f.server.requests[1:]
        kinds = [event["kind"] for event in f.events()]
        helper = next(k for k in kinds if k["type"] == "helper_finished")
        finished = next(
            k["result"]
            for k in kinds
            if k["type"] == "tool_finished" and k["result"]["call_id"] == "final-helper"
        )
        assert helper["requests"] == 2
        assert len(helper["steps"]) == 1 and "marker.txt" in helper["steps"][0], helper
        assert "late.txt" not in json.dumps(helper["steps"]), (
            "A tool ran after the helper's request limit"
        )
        if late_call:
            assert finished["status"] == "failed" and finished.get("error"), finished
            assert finished["output"].strip(), (
                "The parent received an empty exhausted-helper result"
            )
            returned = next(
                block
                for message in parent["messages"]
                for block in message["content"]
                if isinstance(block, dict) and block.get("tool_use_id") == "final-helper"
            )
            assert returned.get("is_error"), returned
        else:
            assert finished["status"] == "success" and finished["output"] == answer, finished
        assert first["tools"] and final.get("tools") == first["tools"], (
            "Last helper request changed tool definitions"
        )
        assert final["system"] == first["system"], "Last helper request changed the system prompt"

        # The adapter moves the cache breakpoint to the newest content block. Anthropic
        # excludes these markers from the signed prefix; all actual message fields must match.
        def without_cache_markers(messages):
            return [
                {
                    **message,
                    "content": [
                        {key: value for key, value in block.items() if key != "cache_control"}
                        for block in message["content"]
                    ],
                }
                for message in messages
            ]

        assert without_cache_markers(
            final["messages"][: len(first["messages"])]
        ) == without_cache_markers(first["messages"])
        assistant = next(message for message in final["messages"] if message["role"] == "assistant")
        assert assistant["content"] == child_round, (
            "Last helper request changed signed thinking/tool content"
        )
        assert marker in json.dumps(final) and marker not in json.dumps(parent)
        assert "helper-final-signature" not in json.dumps(parent)
        assert (f.project / "marker.txt").read_text() == marker + "\n"
        assert (f.project / "late.txt").read_text() == "This read must not run.\n"
        assert_helper_accounting(kinds, 4)
    print(
        f"PASS: Native helper final request keeps schemas/thinking and {'refuses a late tool call' if late_call else 'returns its answer'}"
    )


def anthropic_helper_stops(
    binary,
    stops=(
        ("max_tokens", False),
        ("model_context_window_exceeded", False),
        ("refusal", False),
        ("max_tokens", True),
    ),
):
    for stop, empty in stops:
        with fixture(binary, RawEventsModel) as f:
            f.configure(limits={"max_turns": 4, "tool_output_max_bytes": 256})
            source = f.project / "marker.txt"
            source.write_text("helper stop fixture\n")
            f.env["ANTHROPIC_API_KEY"] = "fake-loopback-test-key"
            config = f.home / ".gearfifth/config.toml"
            config.write_text(
                config.read_text()
                .replace('provider="openai-compatible"', 'provider="anthropic"')
                .replace('/v1"', '"')
            )
            answer = "Partial result: café appears in the source."

            def respond(_body):
                number = len(f.server.requests)
                if number == 1:
                    blocks = [
                        {
                            "type": "tool_use",
                            "id": "stopped-helper",
                            "name": "task",
                            "input": {"prompt": "Return a short summary."},
                        }
                    ]
                elif number == 2:
                    blocks = [] if empty else [{"type": "text", "text": answer}]
                elif number == 3:
                    blocks = [{"type": "text", "text": "GEARFIFTH_HELPER_STOP_DONE"}]
                else:
                    raise AssertionError("Helper continued after its final answer or refusal")
                wire = native_helper_reply(blocks)
                if number == 2:
                    wire[-2]["delta"]["stop_reason"] = stop
                return wire

            f.server.respond = respond
            result = f.run(
                "--subagents",
                "--mode",
                "plan",
                "--sandbox",
                "feature-helper-stop",
            )
            assert len(f.server.requests) == 3 and "GEARFIFTH_HELPER_STOP_DONE" in result.stdout
            kinds = [event["kind"] for event in f.events()]
            helper = next(kind for kind in kinds if kind["type"] == "helper_finished")
            finished = next(
                kind["result"]
                for kind in kinds
                if kind["type"] == "tool_finished" and kind["result"]["call_id"] == "stopped-helper"
            )
            returned = next(
                block
                for message in f.server.requests[2]["messages"]
                for block in message["content"]
                if isinstance(block, dict) and block.get("tool_use_id") == "stopped-helper"
            )
            assert helper["requests"] == 1 and helper["steps"] == []
            assert len(finished["output"].encode()) <= 256
            if stop == "refusal" or empty:
                code = "provider_refusal" if stop == "refusal" else "output_limit"
                assert (
                    finished["status"] == "failed" and finished.get("error", {}).get("code") == code
                ), finished
                assert returned.get("is_error") and finished["output"].strip()
            else:
                assert finished["status"] == "success" and finished["truncated"], finished
                assert finished["output"].startswith(answer) and finished["output"] != answer
                assert "cut" in finished["output"][len(answer) :].lower(), (
                    "Parent was not told that the answer was cut"
                )
                assert not returned.get("is_error", False)
            assert returned["content"] == finished["output"]
            assert source.read_text() == "helper stop fixture\n"
            assert_helper_accounting(kinds, 3)
        print(
            f"PASS: Native helper reports {stop}{' before text' if empty else ''} with truthful status and usage"
        )


def anthropic_helper_cancellation(binary):
    with fixture(binary, AnthropicPausedHelperModel) as f:
        f.server.helper_paused, f.server.release_helper = threading.Event(), threading.Event()
        source = f.project / "marker.txt"
        source.write_text("child read before cancellation\n")
        f.env["ANTHROPIC_API_KEY"] = "fake-loopback-test-key"
        config = f.home / ".gearfifth/config.toml"
        config.write_text(
            config.read_text()
            .replace('provider="openai-compatible"', 'provider="anthropic"')
            .replace('/v1"', '"')
        )

        def respond(_body):
            if len(f.server.requests) == 1:
                blocks = [
                    {
                        "type": "tool_use",
                        "id": "cancel-helper",
                        "name": "task",
                        "input": {"prompt": "Read marker.txt, then report what you saw."},
                    }
                ]
            elif len(f.server.requests) == 2:
                blocks = [
                    {
                        "type": "tool_use",
                        "id": "cancel-child-read",
                        "name": "read",
                        "input": {"path": "marker.txt"},
                    }
                ]
            else:
                raise AssertionError("Cancellation must not start another request")
            return native_helper_reply(blocks)

        f.server.respond = respond
        command = f.command + [
            "--subagents",
            "--json",
            "--mode",
            "plan",
            "--sandbox",
            "feature-helper-cancel",
        ]
        process = subprocess.Popen(
            command, env=f.env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True
        )
        try:
            assert f.server.helper_paused.wait(timeout=4), (
                "Helper never reached the pending continuation"
            )
            process.send_signal(signal.SIGTERM)
            stdout, stderr = process.communicate(timeout=5)
            assert process.returncode == 143, (process.returncode, stdout, stderr)
            assert not f.server.errors, f.server.errors
            assert len(f.server.requests) == 3
            assert "child read before cancellation" in json.dumps(f.server.requests[2])
            kinds = [
                row["kind"] for line in stdout.splitlines() if "kind" in (row := json.loads(line))
            ]
            ends = [kind for kind in kinds if kind["type"] == "turn_ended"]
            assert len(ends) == 1 and ends[0]["stop"] == "cancelled", ends
            # Only two replies returned usage. The pending third request's usage is unknown.
            assert ends[0]["usage"]["input_tokens"] == 200
            assert ends[0]["usage"]["output_tokens"] == 40
            result = next(
                k["result"]
                for k in kinds
                if k["type"] == "tool_finished" and k["result"]["call_id"] == "cancel-helper"
            )
            assert result["status"] == "failed" and result["error"]["code"] == "cancelled", result
            assert source.read_text() == "child read before cancellation\n"
            assert_helper_accounting(kinds, 3)
        finally:
            f.server.release_helper.set()
            if process.poll() is None:
                process.kill()
                process.communicate(timeout=5)
    print("PASS: Cancelling a native helper stops its pending request and preserves returned usage")


def anthropic_helper_context_limits(binary, folder=False):
    with fixture(binary, RawEventsModel) as f:
        f.configure(limits={"tool_output_max_bytes": 256})
        marker = "CHILD_READ_" + os.urandom(8).hex()
        guidance = "FOLDER_GUIDANCE_" + os.urandom(8).hex()
        relative = "src/marker.txt" if folder else "marker.txt"
        source = f.project / relative
        source.parent.mkdir(exist_ok=True)
        source.write_text(marker + "\n")
        if folder:
            (source.parent / "AGENTS.md").write_text(
                "When reading this folder, preserve " + guidance + ".\n"
            )
        answer = "The helper found the requested location. éλ " * 500
        f.env["ANTHROPIC_API_KEY"] = "fake-loopback-test-key"
        config = f.home / ".gearfifth/config.toml"
        config.write_text(
            config.read_text()
            .replace('provider="openai-compatible"', 'provider="anthropic"')
            .replace('/v1"', '"')
        )
        task = "feature-helper-context-" + os.urandom(8).hex()

        def respond(body):
            number = len(f.server.requests)
            rendered = json.dumps(body)
            if number == 1:
                assert marker not in rendered and guidance not in rendered
                blocks = [
                    {
                        "type": "tool_use",
                        "id": "context-helper",
                        "name": "task",
                        "input": {"prompt": f"Read {relative} and report what you found."},
                    }
                ]
            elif number == 2:
                assert marker not in rendered and guidance not in rendered
                blocks = [
                    {
                        "type": "tool_use",
                        "id": "context-child-read",
                        "name": "read",
                        "input": {"path": relative},
                    }
                ]
            elif number == 3:
                assert marker in rendered, "Helper did not receive the actual read"
                if folder:
                    assert guidance in rendered, "Helper lost newly applicable folder instructions"
                blocks = [{"type": "text", "text": answer}]
            elif number == 4:
                returned = next(
                    block
                    for message in body["messages"]
                    for block in message.get("content", [])
                    if isinstance(block, dict) and block.get("tool_use_id") == "context-helper"
                )
                assert not returned.get("is_error", False)
                assert len(returned["content"].encode()) <= 256, (
                    "Helper result exceeded the configured byte cap"
                )
                assert marker not in rendered and guidance not in rendered, (
                    "Child read context entered parent conversation"
                )
                blocks = [{"type": "text", "text": "HELPER_CONTEXT_CHECKED"}]
            else:
                raise AssertionError(f"Unexpected request {number}")
            return native_helper_reply(blocks)

        f.server.respond = respond
        result = f.run("--subagents", "--mode", "plan", "--sandbox", task)
        assert "HELPER_CONTEXT_CHECKED" in result.stdout and len(f.server.requests) == 4
        logs = [
            [json.loads(line) for line in path.read_text().splitlines()]
            for path in (f.home / ".gearfifth/sessions").rglob("*.jsonl")
        ]
        parents = [
            events
            for events in logs
            if any(
                row.get("kind", {}).get("type") == "user_message"
                and row["kind"].get("text") == task
                for row in events
            )
        ]
        assert len(parents) == 1
        kinds = [row["kind"] for row in parents[0]]
        output = next(
            k["result"]
            for k in kinds
            if k["type"] == "tool_finished" and k["result"]["call_id"] == "context-helper"
        )
        assert output["truncated"] and len(output["output"].encode()) <= 256, output
        assert source.read_text() == marker + "\n"
        ended = next(k for k in kinds if k["type"] == "turn_ended")
        assert ended["stop"] == "completed" and ended["usage"]["input_tokens"] == 400
        assert ended["usage"]["output_tokens"] == 80
        assert_helper_accounting(kinds, 4)
    print(
        "PASS: Native helper "
        + (
            "folder guidance and bounded answer"
            if folder
            else "bounded UTF-8 answer with truncation metadata"
        )
    )


def openai_calls_without_indexes(binary):
    for fragmented in [False, True]:
        with fixture(binary, RawEventsModel) as f:
            (f.project / "a.txt").write_text("FIRST_FILE\n")
            (f.project / "b.txt").write_text("SECOND_FILE\n")
            if fragmented:
                parts = [
                    {"id": "call-a", "function": {"name": "read", "arguments": '{"path":'}},
                    {"id": "call-a", "function": {"arguments": '"a.txt"}'}},
                ]
                expected = ["FIRST_FILE"]
            else:
                parts = [
                    {"id": "call-a", "function": {"name": "read", "arguments": '{"path":"a.txt"}'}},
                    {"id": "call-b", "function": {"name": "read", "arguments": '{"path":"b.txt"}'}},
                ]
                expected = ["FIRST_FILE", "SECOND_FILE"]

            def respond(body):
                if len(f.server.requests) == 1:
                    return [
                        {
                            "choices": [
                                {"index": 0, "delta": {"tool_calls": [part]}, "finish_reason": None}
                            ]
                        }
                        for part in parts
                    ] + [{"choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}]}]
                results = [message for message in body["messages"] if message["role"] == "tool"]
                assert len(results) == len(expected), results
                for result, marker in zip(results, expected):
                    assert marker in result["content"], result
                return [
                    {
                        "choices": [
                            {
                                "index": 0,
                                "delta": {"content": "Read complete."},
                                "finish_reason": "stop",
                            }
                        ]
                    }
                ]

            f.server.respond = respond
            result = f.run("--mode", "plan", "--sandbox", "feature-no-index")
            assert "Read complete." in result.stdout
            assert len(f.server.requests) == 2
            started = [e["kind"] for e in f.events() if e["kind"]["type"] == "tool_started"]
            assert len(started) == len(expected) and all(e["tool"] == "read" for e in started)
            assert (f.project / "a.txt").read_text() == "FIRST_FILE\n"
            assert (f.project / "b.txt").read_text() == "SECOND_FILE\n"
        kind = (
            "Same-ID argument fragments join" if fragmented else "Distinct tool calls stay separate"
        )
        print(f"PASS: {kind} when an OpenAI-compatible server omits indexes")


def malformed_retry_after_date(binary):
    with fixture(binary, RetryOnceModel) as f:
        f.server.retry_after = "Sun, 06 Nov 18446744073709551615 08:49:37 GMT"
        f.server.respond = lambda _body: "Recovered after malformed retry date."
        result = f.run("--mode", "plan", "feature-retry-date")
        assert "Recovered after malformed retry date." in result.stdout
        assert len(f.server.requests) == 2
        ends = [e["kind"] for e in f.events() if e["kind"]["type"] == "turn_ended"]
        assert len(ends) == 1 and ends[0]["stop"] == "completed", ends
    print("PASS: A malformed Retry-After date uses normal backoff without crashing")


def expanded_line_runs(text):
    """Read the lossless shell-output representation, independently of its encoder."""
    header = "[gearfifth: identical consecutive lines are counted]\n"
    if not text.startswith(header):
        return text
    parts, previous = [], None
    lines = iter(re.findall(r"[^\n]*\n|[^\n]+$", text[len(header) :]))
    for line in lines:
        if line == "[gearfifth: exact line run; count includes every occurrence]\n":
            record = json.loads(next(lines))
            assert set(record) == {"count", "line"}
            assert isinstance(record["count"], int) and 0 < record["count"] <= 100000
            assert isinstance(record["line"], str)
            parts.extend([record["line"]] * record["count"])
            previous = record["line"]
            continue
        prefix, suffix = "[gearfifth: previous line repeats ", " more times]\n"
        if line.startswith(prefix) and line.endswith(suffix):
            assert previous is not None
            count = int(line[len(prefix) : -len(suffix)])
            assert 0 < count <= 100000
            parts.extend([previous] * count)
        else:
            parts.append(line)
            previous = line
    return "".join(parts)


def delta_preserves_line_endings(binary):
    for changed_text in [False, True]:
        with fixture(binary) as f:
            original = (
                "unchanged output line with enough content to make a short diff useful\n" * 80
            )
            replacement = original.replace("\n", "\r\n")
            if changed_text:
                replacement = replacement.replace("unchanged", "CHANGED_VALUE_937", 1)
            source = f.project / "log.txt"
            source.write_bytes(original.encode())

            def respond(body):
                request = len(f.server.requests)
                if request == 2:
                    source.write_bytes(replacement.encode())
                if request <= 2:
                    return [("shell", {"command": "cat log.txt"})]
                results = [m["content"] for m in body["messages"] if m["role"] == "tool"]
                assert len(results) == 2
                assert expanded_line_runs(results[-1]) == replacement + "exit 0", (
                    "The model lost changed line endings in a shortened result",
                    results[-1],
                )
                return "Line endings preserved."

            f.server.respond = respond
            f.run(
                "--mode",
                "build",
                "--sandbox",
                "feature-delta-line-endings",
            )
            assert source.read_bytes() == replacement.encode()
            finishes = [
                e["kind"]["result"] for e in f.events() if e["kind"]["type"] == "tool_finished"
            ]
            assert len(finishes) == 2
            assert finishes[0]["output"] == original + "exit 0"
            assert finishes[1]["output"] == replacement + "exit 0"
        extra = " with a content change" if changed_text else ""
        print(f"PASS: Shortened command output preserves LF-to-CRLF changes{extra}")


def compaction_keeps_reference_bases(binary):
    for resumed, small_retained in [(False, False), (True, False), (False, True), (True, True)]:
        with fixture(binary) as f:
            source = f.project / "context.txt"
            original = "REFERENCE_BASE_MARKER\n" + "An exact line of retained context.\n" * 100
            source.write_text(original)
            compacted = False

            def respond(body):
                nonlocal compacted
                seen = set()
                for message in body["messages"]:
                    if message["role"] != "tool":
                        continue
                    for base in re.findall(
                        r"(?:Same output as call|Output of call) (\S+) above", message["content"]
                    ):
                        assert base in seen, f"Retained result refers to absent base {base}"
                    seen.add(message["tool_call_id"])
                last = body["messages"][-1].get("content", "")
                if isinstance(last, str) and "Write a summary of this session" in last:
                    assert ("feature-second-read" in json.dumps(body)) != small_retained
                    compacted = True
                    return "Older reads completed. No file changed."
                task, results = current(body)
                if "feature-after-compact" in task:
                    assert compacted
                    assert "feature-first-read" in json.dumps(body), (
                        "Original user request was lost"
                    )
                    assert "feature-second-read" in json.dumps(body), "Recent user request was lost"
                    assert "Older context with no reference dependencies." not in json.dumps(body)
                    retained = [m["content"] for m in body["messages"] if m["role"] == "tool"]
                    assert len(retained) == (1 if small_retained else 0)
                    if small_retained:
                        assert "REFERENCE_BASE_MARKER" in retained[0]
                    return "Compaction dependency check complete."
                if not results:
                    return [("read", {"path": "context.txt"})]
                if small_retained and "feature-first-read" in task:
                    return (
                        "Read complete. " + "Older context with no reference dependencies. " * 400
                    )
                return "Read complete."

            f.server.respond = respond
            tasks = "feature-first-read\nfeature-second-read\n"
            if resumed:
                f.run(input=tasks + "/quit\n")
                f.run("--continue", input="/compact\nfeature-after-compact\n/quit\n")
            else:
                f.run(input=tasks + "/compact\nfeature-after-compact\n/quit\n")
            f.run("--continue", input="feature-after-compact-resumed\n/quit\n")
            kinds = [e["kind"] for e in f.events()]
            assert any(k["type"] == "result_shortened" and k.get("refers_to") for k in kinds), (
                "The fixture did not create a cross-task reference"
            )
            summaries = [k for k in kinds if k["type"] == "conversation_compacted"]
            assert len(summaries) == 1
            assert (summaries[0].get("kept_from") is not None) == small_retained
            assert sum(k["type"] == "tool_started" for k in kinds) == 2
            assert source.read_text() == original
        print(
            f"PASS: Compaction sizes expanded references and preserves their bases "
            f"({'resumed' if resumed else 'live'}, {'keep latest' if small_retained else 'summarize all'})"
        )


def compaction_preserves_user_requirements(binary):
    for resumed in [False, True]:
        with fixture(binary) as f:
            summaries = 0

            def respond(body):
                nonlocal summaries
                last = body["messages"][-1].get("content", "")
                text = json.dumps(body, ensure_ascii=False)
                if isinstance(last, str) and "Write a summary of this session" in last:
                    summaries += 1
                    if summaries == 3:
                        assert "REMOVE_REQUEST_404" not in text, "A rewound request reappeared"
                    return (
                        "Inspections completed. This summary deliberately omits user requirements."
                    )
                if summaries:
                    assert text.count("KEEP_ORIGINAL_937") == 1
                    assert text.count("KEEP_RECENT_613") == 1
                    assert text.index("KEEP_ORIGINAL_937") < text.index("KEEP_RECENT_613")
                    if summaries >= 2:
                        assert text.count("KEEP_CURRENT_827") == 1
                        assert text.index("KEEP_RECENT_613") < text.index("KEEP_CURRENT_827")
                    if summaries == 3:
                        assert "REMOVE_REQUEST_404" not in text
                    return "Requirements remain available."
                if "KEEP_ORIGINAL_937" in last:
                    return (
                        "Archive work inspected. " + "Older module inspection has finished. " * 400
                    )
                return "Correction acknowledged."

            f.server.respond = respond
            initial = (
                "feature-original KEEP_ORIGINAL_937 terminal Rust\n"
                "feature-correction KEEP_RECENT_613 do not publish\n/compact\n"
            )
            middle = "feature-check KEEP_CURRENT_827 inspect only\n/compact\n/quit\n"
            if resumed:
                f.run(input=initial + "/quit\n")
                f.run("--continue", input=middle)
            else:
                f.run(input=initial + middle)
            f.run(
                "--continue",
                input="feature-check-again REMOVE_REQUEST_404\n/undo 1 conversation\n/compact\n"
                "feature-check-after-rewind\n/quit\n",
            )
            assert summaries == 3
            kinds = [event["kind"] for event in f.events()]
            assert sum(k["type"] == "conversation_compacted" for k in kinds) == 3
            assert not any(k["type"] == "tool_started" for k in kinds)
            assert list(f.project.iterdir()) == []
        print(
            f"PASS: User requirements survive repeated compaction/resume without duplication "
            f"or rewound requests ({'resumed' if resumed else 'live'})"
        )


def shell_cwd_can_be_corrected(binary):
    for cwd, code in (
        ("missing-folder", "path_not_found"),
        ("/", "path_outside_workspace"),
        ("not-a-directory.txt", "invalid_arguments"),
    ):
        with fixture(binary) as f:
            (f.project / "not-a-directory.txt").write_text("unchanged fixture\n")
            # Linux shell commands may change existing files but not create new ones.
            (f.project / "calls.log").write_text("")

            def respond(body):
                _, results = current(body)
                command = "printf 'once\\n' >> calls.log; printf 'executed-once\\n'"
                if not results:
                    return [("shell", {"command": command, "cwd": cwd})]
                assert "omit cwd" in results[0]["content"].lower(), results[0]["content"]
                assert "relative" in results[0]["content"].lower()
                if len(results) == 1:
                    assert (f.project / "calls.log").read_text() == ""
                    return [("shell", {"command": command})]
                assert len(results) == 2 and "executed-once" in results[-1]["content"]
                return "The corrected command ran once."

            f.server.respond = respond
            f.run(
                "--mode",
                "build",
                "--sandbox",
                "feature-cwd-correction",
            )
            assert len(f.server.requests) == 3
            for body in f.server.requests:
                shell = next(
                    t["function"] for t in body["tools"] if t["function"]["name"] == "shell"
                )
                prop = shell["parameters"]["properties"]["cwd"]
                assert prop["default"] == "." and "omit" in prop["description"].lower()
            assert (f.project / "calls.log").read_text() == "once\n"
            assert (f.project / "not-a-directory.txt").read_text() == "unchanged fixture\n"
            kinds = [event["kind"] for event in f.events()]
            rejected = [k for k in kinds if k["type"] == "tool_call_rejected"]
            assert len(rejected) == 1 and rejected[0]["error"]["code"] == code
            assert sum(k["type"] == "tool_started" for k in kinds) == 1
            assert sum(k["type"] == "tool_finished" for k in kinds) == 1
        print(f"PASS: Shell cwd rejection can be corrected without weakening path checks ({code})")


def shell_timeout_can_be_corrected(binary):
    for resumed in (False, True):
        with fixture(binary) as f:
            # Linux shell commands may change existing files but not create new ones.
            (f.project / "calls.log").write_text("")
            f.configure(
                extra=isolated_auto("workspace_write"),
                limits={"command_timeout_ms": 1200, "max_command_timeout_ms": 5000},
            )
            if resumed:
                f.run(
                    "--mode",
                    "build",
                    "--sandbox",
                    "feature-timeout-warm",
                )
                # Resume must expose/enforce the recorded limits, not this new config.
                f.configure(
                    extra=isolated_auto("workspace_write"),
                    limits={"command_timeout_ms": 2500, "max_command_timeout_ms": 9000},
                )
            first_request = len(f.server.requests)

            def respond(body):
                _, results = current(body)
                command = "printf 'once\\n' >> calls.log; printf 'executed-once\\n'"
                if not results:
                    return [("shell", {"command": command, "timeout_ms": 30000})]
                error = results[0]["content"]
                assert all(value in error for value in ("30000", "5000", "1200", "omit")), error
                if len(results) == 1:
                    assert (f.project / "calls.log").read_text() == ""
                    return [("shell", {"command": command})]
                assert len(results) == 2 and "executed-once" in results[-1]["content"]
                return "The corrected command ran once."

            f.server.respond = respond
            if resumed:
                f.run("--continue", input="feature-timeout-correction\n/quit\n")
            else:
                f.run(
                    "--mode",
                    "build",
                    "--sandbox",
                    "feature-timeout-correction",
                )
            requests = f.server.requests[first_request:]
            assert len(requests) == 3
            for body in requests:
                shell = next(
                    t["function"] for t in body["tools"] if t["function"]["name"] == "shell"
                )
                timeout = shell["parameters"]["properties"]["timeout_ms"]
                assert timeout["minimum"] == 1 and timeout["maximum"] == 5000
                assert timeout["default"] == 1200
            assert (f.project / "calls.log").read_text() == "once\n"
            kinds = [event["kind"] for event in f.events()]
            assert sum(k["type"] == "tool_call_rejected" for k in kinds) == 1
            assert sum(k["type"] == "tool_started" for k in kinds) == 1
            assert sum(k["type"] == "tool_finished" for k in kinds) == 1
        print(
            f"PASS: Shell timeout guidance allows one corrected execution with recorded limits "
            f"({'resumed' if resumed else 'live'})"
        )


def compaction_retained_context_is_not_summary_output(binary):
    with fixture(binary) as f:
        requirement = "feature-original-context KEEP_ORIGINAL_CONTEXT " + "exact requirement " * 90

        def respond(body):
            last = body["messages"][-1].get("content", "")
            if "Write a summary of this session" in last:
                return "Work inspected."
            if "feature-after-context" in last:
                assert "KEEP_ORIGINAL_CONTEXT" in json.dumps(body)
            return "Done."

        f.server.respond = respond
        result = f.run(input=requirement + "\n/compact\n/details context\n/quit\n")
        assert "last reply reported" not in result.stdout, (
            "Summary output alone was reported as the size of the retained context",
            result.stdout,
        )
        assert "estimated" in result.stdout
        resumed = f.run("--continue", input="/details context\n/quit\n")
        assert "last reply reported" not in resumed.stdout, resumed.stdout
        assert "estimated" in resumed.stdout
        assert len(f.server.requests) == 2
        measured = f.run("--continue", input="feature-after-context\n/details context\n/quit\n")
        assert "last reply reported" in measured.stdout
        assert len(f.server.requests) == 3
    print("PASS: Retained user context is not mistaken for summary output tokens, live or resumed")


def context_view_does_not_call_model(binary):
    with fixture(binary) as f:
        source = f.project / "context.txt"
        original = "Visible context line with stable content.\n" * 80
        source.write_text(original)

        def respond(_body):
            if len(f.server.requests) <= 2:
                return [("read", {"path": "context.txt"})]
            return "Read twice."

        f.server.respond = respond
        result = f.run(
            input="/details context\nfeature-context-size\n/details context\n/status\n/quit\n"
        )
        assert "estimated" in result.stdout and "4 bytes per token" in result.stdout
        assert "last reply reported" in result.stdout and "parts are estimates" in result.stdout
        assert "tool results" in result.stdout and "read " in result.stdout
        assert "1 repeated results" in result.stdout
        # /status gives the estimate in one line; /details context what fills it.
        flat = " ".join(result.stdout.split())
        assert re.search(r"context: about [\d,]+ tokens by local estimate", flat), flat
        assert len(f.server.requests) == 3, "Opening /details context issued a model request"
        resumed = f.run("--continue", input="/details context\n/quit\n")
        assert "last reply reported" in resumed.stdout and "parts are estimates" in resumed.stdout
        assert "1 repeated results" in resumed.stdout
        assert len(f.server.requests) == 3, "Resumed /details context issued a model request"
        kinds = [event["kind"] for event in f.events()]
        assert sum(k["type"] == "user_message" for k in kinds) == 1
        assert sum(k["type"] == "tool_started" for k in kinds) == 2
        assert source.read_text() == original
    print(
        "PASS: /details context labels estimates, reconstructs resumed results and adds no "
        "model calls"
    )


def main():
    cases = {
        "attachments": attachment_undo_export,
        "undo": undo_preserves_human_edits,
        "guidance": guidance_before_write,
        "context": context_and_skills,
        "context-guidance": guidance_after_context_change,
        "terminal-controls": terminal_controls,
        "usage": extreme_usage,
        "isolation": os_isolation_cli,
        "sessions": session_cleanup,
        "batch-guidance": guidance_with_batched_calls,
        "denied-guidance": denied_read_keeps_guidance_unseen,
        "unchanged-undo": undo_skips_unchanged_task,
        "failed-usage": failed_stream_usage,
        "stopped-compact": compaction_after_stopped_tools,
        "unsafe-ignores": unsafe_search_ignores,
        "repository-map": repository_map,
        "approval-controls": approval_preserves_command_text,
        "resume-credentials": resume_scopes_credentials,
        "nested-arguments": nested_arguments_keep_session_readable,
        "resume-overrides": resume_honors_mode_and_approval,
        "failed-resume": failed_resume_keeps_uncertainty,
        "partial-anthropic": partial_anthropic_call_does_not_poison_history,
        "anthropic-context-error": anthropic_context_error_keeps_open_tool_round,
        "anthropic-no-reply": anthropic_context_after_no_reply,
        "anthropic-no-reply-resume": lambda binary: anthropic_context_after_no_reply(binary, True),
        "anthropic-thinking-recovery": anthropic_thinking_recovery,
        "anthropic-thinking-resume": lambda binary: anthropic_thinking_recovery(binary, "resume"),
        "anthropic-thinking-repeat": lambda binary: anthropic_thinking_recovery(binary, "repeated"),
        "anthropic-thinking-invalid": lambda binary: anthropic_thinking_recovery(binary, "invalid"),
        "anthropic-thinking-exhausted": lambda binary: anthropic_thinking_recovery(
            binary, "exhausted"
        ),
        "anthropic-startup-overload": anthropic_startup_overload,
        "anthropic-startup-cancel": anthropic_startup_cancel,
        "anthropic-compaction-wait": anthropic_compaction_wait,
        "anthropic-full-window-summary": anthropic_full_window_summary,
        "anthropic-repeated-reads": anthropic_repeated_reads,
        "anthropic-repeat-failed": lambda binary: anthropic_repeated_reads(binary, True),
        "anthropic-fork": anthropic_fork,
        "anthropic-effort": anthropic_effort,
        "anthropic-helper-isolation": anthropic_helper_isolation,
        "anthropic-helper-isolation-resume": lambda binary: anthropic_helper_isolation(
            binary, True
        ),
        "anthropic-helper-budget": anthropic_helper_request_cap,
        "anthropic-helper-final": anthropic_helper_final_request,
        "anthropic-helper-late-call": lambda binary: anthropic_helper_final_request(binary, True),
        "anthropic-helper-stops": anthropic_helper_stops,
        "anthropic-helper-cancel": anthropic_helper_cancellation,
        "anthropic-helper-folder": lambda binary: anthropic_helper_context_limits(binary, True),
        "anthropic-helper-output": anthropic_helper_context_limits,
        "no-index-calls": openai_calls_without_indexes,
        "retry-date": malformed_retry_after_date,
        "delta-line-endings": delta_preserves_line_endings,
        "compaction-references": compaction_keeps_reference_bases,
        "compaction-requirements": compaction_preserves_user_requirements,
        "compaction-context": compaction_retained_context_is_not_summary_output,
        "context-view": context_view_does_not_call_model,
        "shell-timeout": shell_timeout_can_be_corrected,
        "shell-cwd": shell_cwd_can_be_corrected,
    }
    # These cases run commands under OS isolation (often for Auto approval).
    isolated = {
        "isolation",
        "anthropic-context-error",
        "anthropic-no-reply",
        "anthropic-no-reply-resume",
        "anthropic-thinking-recovery",
        "anthropic-thinking-resume",
        "anthropic-thinking-repeat",
        "anthropic-thinking-invalid",
        "anthropic-thinking-exhausted",
        "anthropic-repeated-reads",
        "anthropic-repeat-failed",
        "anthropic-fork",
        "anthropic-effort",
        "anthropic-helper-isolation",
        "anthropic-helper-isolation-resume",
        "anthropic-helper-budget",
        "anthropic-helper-final",
        "anthropic-helper-late-call",
        "anthropic-helper-stops",
        "anthropic-helper-cancel",
        "anthropic-helper-folder",
        "anthropic-helper-output",
        "no-index-calls",
        "delta-line-endings",
        "shell-timeout",
        "shell-cwd",
    }
    assert isolated <= cases.keys(), isolated - cases.keys()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", default=".venv/bin/gearfifth")
    parser.add_argument("--case", choices=["all", *cases], default="all")
    args = parser.parse_args()
    binary = str(Path(args.binary).resolve(strict=True))
    for name, case in cases.items():
        if args.case in ("all", name):
            if name in isolated and skip_without_isolation(binary, name):
                continue
            case(binary)


if __name__ == "__main__":
    main()
