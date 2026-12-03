"""Record real protocol conversations for the desktop app's tests.

Runs the real ``gearfifth.server`` child process through ``BackendClient`` against a
scripted model on loopback, with a temporary home and project, and writes each
conversation as a list of steps: one request and the packets that arrived until
the next request. Temporary paths, the loopback port and the request numbers are
replaced by stable placeholders, so the files do not depend on the machine.

Regenerate the fixtures with:

    HOME=/a/temporary/folder .venv/bin/python tests/python/app_record.py

Nothing leaves the machine: the model server listens on 127.0.0.1 only.
"""

from __future__ import annotations

import json
import os
import queue
import signal
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from loopback_models import chat_chunks, served_in_thread  # noqa: E402

from gearfifth.client import BackendClient  # noqa: E402

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "app"
PROJECT, HOME = "/work/project", "/work/home"
ENDPOINT = "http://127.0.0.1:8000/v1"
ANSWER = (
    "## Changed\n\nThe file `value.txt` now holds **new**. Check it with:\n\n"
    "```python\nfrom pathlib import Path\n\nprint(Path('value.txt').read_text())\n```\n\n"
    "- one edit, approved once\n- no commands ran\n"
)


def streamed(text, pieces=6):
    """Chat chunks that stream ``text`` in several deltas."""
    size = max(1, len(text) // pieces + 1)
    chunks = [
        {"choices": [{"delta": {"content": text[start : start + size]}}]}
        for start in range(0, len(text), size)
    ]
    chunks.append({"choices": [{"delta": {}, "finish_reason": "stop"}]})
    chunks.append({"choices": [], "usage": {"prompt_tokens": 1200, "completion_tokens": 60}})
    return chunks


# The server child, with one change: its search for model servers running on this
# computer asks only the addresses in RECORD_LOCAL, never the default ports, and
# runtimes installed here are looked for only in RECORD_PROGRAMS. So a recording
# never reaches a model runtime of the machine that makes it.
SERVER = (
    "import json, os\n"
    "import gearfifth.model_setup as setup\n"
    "setup.default_local_candidates = lambda: [tuple(pair) for pair in"
    " json.loads(os.environ.get('RECORD_LOCAL', '[]'))]\n"
    "setup.default_program_path = lambda: os.environ.get('RECORD_PROGRAMS', '')\n"
    "from gearfifth.server import main\n"
    "main()\n"
)


class Recorder:
    def __init__(self, home, env):
        self.inbox = queue.Queue()
        self.steps = []
        self.client = BackendClient(
            self.inbox.put,
            command=[sys.executable, "-I", "-c", SERVER],
            env={**env, "HOME": str(home)},
        )

    def call(self, method, params=None, *, answer=None, until=None):
        """Send one request and keep what arrives until its reply, or until ``until``.

        With ``answer``, every question is answered so; what arrives after an answer
        is kept with that answer's step, as a client would see it.
        """
        identifier = self.client.request(method, params)
        self.steps.append(
            {"request": {"id": identifier, "method": method, "params": params or {}}, "packets": []}
        )
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            item = self.inbox.get(timeout=30)
            self.steps[-1]["packets"].append(item)
            if "approval" in item and answer is not None:
                request_id = item["approval"]["request_id"]
                params = {"request_id": request_id, "response": answer}
                number = self.client.request("approve", params)
                self.steps.append(
                    {
                        "request": {"id": number, "method": "approve", "params": params},
                        "packets": [],
                    }
                )
                continue
            if until is not None:
                if until(item):
                    return item
            elif item.get("id") == identifier:
                return item
            if "transport_closed" in item:
                return item
        raise TimeoutError(method)

    def close(self):
        self.client.close()


def normalized(steps, base, port, ports=None, folders=("project", "home")):
    """Steps with stable paths, ports and symbolic request numbers."""
    text = json.dumps(steps, ensure_ascii=False)
    project, home = folders
    for name, shown in ((project, PROJECT), (home, HOME), ("tmp", "/work/tmp")):
        text = text.replace(str((base / name).resolve()), shown)
        text = text.replace(str(base / name), shown)
    for real, stable in {port: 8000, **(ports or {})}.items():
        text = text.replace(f"127.0.0.1:{real}", f"127.0.0.1:{stable}")
    steps = json.loads(text)
    # A reply names its request as "$self" (this step's request) or "$METHOD" (the
    # latest request of that method), so a replay can give it the client's numbers.
    latest = {}
    for step in steps:
        request = step["request"]
        latest[request["method"]] = request.pop("id")
        for packet in step["packets"]:
            if isinstance(packet.get("id"), int):
                method = next(name for name, number in latest.items() if number == packet["id"])
                packet["id"] = "$self" if method == request["method"] else "$" + method
    return steps


def record(base):
    home, project = base / "home", base / "project"
    home.mkdir()
    project.mkdir()
    (project / "value.txt").write_text("old\n")
    replies = [
        chat_chunks(calls=[("read", json.dumps({"path": "value.txt"}))]),
        chat_chunks(
            calls=[("edit", json.dumps({"path": "value.txt", "old": "old\n", "new": "new\n"}))]
        ),
        streamed(ANSWER),
        chat_chunks(calls=[("shell", json.dumps({"command": "sleep 5"}))]),
    ]

    def chat(_seen):
        return 200, replies.pop(0) if replies else chat_chunks(text="Nothing more.")

    models = {"object": "list", "data": [{"id": "offline-fixture"}, {"id": "other-model"}]}
    routes = {
        ("POST", "/v1/chat/completions"): chat,
        ("GET", "/v1/models"): lambda _seen: (200, models),
    }
    # Only what the runtime needs, so the recorded command environments hold no
    # paths of the machine that made them.
    (base / "tmp").mkdir()
    env = {"PATH": "/usr/bin:/bin", "TMPDIR": str(base / "tmp"), "LANG": "C.UTF-8"}
    written = {}
    with served_in_thread(routes) as (server,):
        opening = {
            "workspace": str(project),
            "provider": "openai-compatible",
            "model": "offline-fixture",
            "endpoint": server.url + "/v1",
            "mode": "build",
        }
        # 1. A new session: a task with an edit that is asked and approved.
        first = Recorder(home, env)
        opened = first.call("open", opening)
        session = opened["result"]["session_id"]
        first.call("history")
        first.call("command", {"text": "/mode"})
        first.call(
            "send",
            {"text": "Change value.txt to new"},
            answer={"decision": "approve", "scope": "once"},
        )
        first.call("models")
        first.call("command", {"text": "/model other-model"})
        first.call("status")
        first.call("command", {"text": "/auto"})
        first.call("status")
        first.call("command", {"text": "/sandbox"})
        first.call("status")
        first.call("command", {"text": "/ask"})
        first.call("status")
        first.call("command", {"text": "/connect"})
        first.call("mode", {"mode": "plan"})
        first.close()
        written["edit_approved"] = normalized(first.steps, base, server.port)

        # 2. Resume that session.
        second = Recorder(home, env)
        second.call("open", {"workspace": str(project), "session_id": session})
        history = second.call("history")
        second.call("command", {"text": "/mode"})
        # The app reads each resumed step's saved record to name it.
        for row in history["result"]["items"]:
            if row["role"] == "tool":
                second.call("inspect", {"view": "details", "event_seq": row["seq"]})
        second.close()
        written["resume"] = normalized(second.steps, base, server.port)

        # 3. A runtime that stops while a command runs; its outcome is unknown on resume.
        third = Recorder(home, env)
        opened = third.call("open", opening)
        stopped_session = opened["result"]["session_id"]
        third.call("history")
        third.call(
            "send", {"text": "Run the slow check"}, answer=None, until=lambda p: "approval" in p
        )
        request_id = third.steps[-1]["packets"][-1]["approval"]["request_id"]
        third.call(
            "approve",
            {"request_id": request_id, "response": {"decision": "approve", "scope": "once"}},
            until=lambda p: p.get("event", {}).get("kind", {}).get("type") == "tool_started",
        )
        os.killpg(third.client.process.pid, signal.SIGKILL)
        packets = third.steps[-1]["packets"]
        while not packets or "transport_closed" not in packets[-1]:
            packets.append(third.inbox.get(timeout=20))
        third.close()
        written["runtime_stopped"] = normalized(third.steps, base, server.port)

        fourth = Recorder(home, env)
        fourth.call("open", {"workspace": str(project), "session_id": stopped_session})
        fourth.call("history")
        fourth.close()
        written["resume_unknown"] = normalized(fourth.steps, base, server.port)

    written["long_task"] = record_long_task(base, env)
    written["servers"] = record_servers(base, env)

    # 4. No model set: the runtime refuses to open.
    empty = base / "empty-home"
    empty.mkdir()
    fifth = Recorder(empty, env)
    fifth.call("open", {"workspace": str(project)})
    fifth.close()
    written["no_model"] = normalized(fifth.steps, base, 0)
    return written


PARSER = (
    '"""Split a line of text into lower-case words."""\n\n\n'
    "def parse(text):\n"
    "    if not text:\n"
    "        return []\n"
    "    return [word.lower() for word in text.split()]\n"
)
PARSER_TEST = (
    "from parser import parse\n\n\n"
    "def test_words_are_split_and_lowered():\n"
    '    assert parse("Hello World") == ["hello", "world"]\n\n\n'
    "def test_empty_input_has_no_words():\n"
    '    assert parse("") == []\n\n\n'
    "def test_blank_input_has_no_words():\n"
    '    assert parse("   ") == []\n'
)
LONG_ANSWER = """## What changed

`parse` now treats a line that holds only spaces like an empty line, and the new
tests cover both cases.

| Case | Input | Before | Now |
| --- | --- | --- | --- |
| Words | `"Hello World"` | `["hello", "world"]` | `["hello", "world"]` |
| Empty | `""` | `[]` | `[]` |
| Blank | `"   "` | `[]` (by luck) | `[]` (on purpose) |
| Tabs | `"\\t"` | `[]` | `[]` |

> `str.split()` with no argument already drops runs of spaces, so the old code
> returned `[]` for blank input too; the check now says so explicitly.

### The tests

```python
from parser import parse


def test_words_are_split_and_lowered():
    assert parse("Hello World") == ["hello", "world"]


def test_empty_input_has_no_words():
    assert parse("") == []


def test_blank_input_has_no_words():
    assert parse("   ") == []


def test_tabs_and_newlines_are_spaces():
    assert parse("one\\ttwo\\nthree") == ["one", "two", "three"]


def test_punctuation_stays_with_its_word():
    assert parse("Hi, there!") == ["hi,", "there!"]


def test_case_is_folded_for_every_letter():
    assert parse("ÉCOLE Straße") == ["école", "straße"]


def test_a_long_line_keeps_its_order():
    words = [f"w{number}" for number in range(1000)]
    assert parse(" ".join(words)) == words


def test_none_is_not_text():
    try:
        parse(None)
    except AttributeError:
        pass
    else:
        raise AssertionError("parse(None) should fail")
```

### Next steps

1. Run the tests with `python3 -m pytest tests` in your environment.
2. Decide whether `None` should return `[]` instead of failing.
3. Keep punctuation rules in one place if more cases appear.
"""


def _plan_call(done):
    """An update_plan call with ``done`` steps finished and the next one in progress."""
    texts = [
        "Read the parser",
        "Add tests for empty and blank input",
        "Make blank input explicit in parse",
        "Check the files",
    ]
    steps = [
        {
            "text": text,
            "status": "done" if index < done else "in_progress" if index == done else "pending",
        }
        for index, text in enumerate(texts)
    ]
    return ("update_plan", json.dumps({"steps": steps}))


def record_long_task(base, env):
    """A longer task: a plan, reads, a search, a new file, an edit, a command and a
    long answer with a table and a code block; then the work views."""
    home, project = base / "long-home", base / "long-project"
    home.mkdir()
    (project / "tests").mkdir(parents=True)
    (project / "parser.py").write_text(PARSER)
    edit = {
        "path": "parser.py",
        "old": "    if not text:\n",
        "new": "    if not text or not text.strip():\n",
    }
    replies = [
        chat_chunks(calls=[_plan_call(0)]),
        chat_chunks(calls=[("read", json.dumps({"path": "parser.py"}))]),
        chat_chunks(calls=[("grep", json.dumps({"pattern": "def parse", "path": "."}))]),
        chat_chunks(calls=[_plan_call(1)]),
        chat_chunks(
            calls=[("write", json.dumps({"path": "tests/test_parser.py", "content": PARSER_TEST}))]
        ),
        chat_chunks(calls=[_plan_call(2)]),
        chat_chunks(calls=[("edit", json.dumps(edit))]),
        chat_chunks(calls=[_plan_call(3)]),
        chat_chunks(calls=[("shell", json.dumps({"command": "ls -1 tests && wc -l parser.py"}))]),
        chat_chunks(calls=[_plan_call(4)]),
        streamed(LONG_ANSWER, pieces=12),
    ]

    def chat(_seen):
        return 200, replies.pop(0) if replies else chat_chunks(text="Nothing more.")

    models = {"object": "list", "data": [{"id": "offline-fixture"}]}
    routes = {
        ("POST", "/v1/chat/completions"): chat,
        ("GET", "/v1/models"): lambda _seen: (200, models),
    }
    with served_in_thread(routes) as (server,):
        recorder = Recorder(home, env)
        recorder.call(
            "open",
            {
                "workspace": str(project),
                "provider": "openai-compatible",
                "model": "offline-fixture",
                "endpoint": server.url + "/v1",
                "mode": "build",
            },
        )
        recorder.call("history")
        recorder.call("command", {"text": "/mode"})
        recorder.call(
            "send",
            {"text": "Make the parser handle blank lines and add tests for empty input"},
            answer={"decision": "approve", "scope": "once"},
        )
        recorder.call("inspect", {"view": "plan"})
        recorder.call("inspect", {"view": "changes"})
        recorder.call("jobs", {"action": "list"})
        recorder.call("command", {"text": "/details context"})
        recorder.close()
        port = server.port
    return normalized(recorder.steps, base, port, folders=("long-project", "long-home"))


def record_servers(base, env):
    """The model list: two model servers declared in the configuration, one that does
    not answer, model roles, a runtime running here that is not set up yet (with a
    model loaded partly on the CPU), and one installed here that is not running."""
    home, project = base / "servers-home", base / "servers-project"
    (home / ".gearfifth").mkdir(parents=True)
    project.mkdir()
    programs = base / "servers-programs"
    programs.mkdir()
    (programs / "llama-server").write_text("#!/bin/sh\nexit 1\n")
    (programs / "llama-server").chmod(0o755)
    ollama = {
        ("GET", "/api/version"): lambda _seen: (200, {"version": "0.12.6"}),
        ("GET", "/api/tags"): lambda _seen: (
            200,
            {"models": [{"name": name} for name in ("qwen3:8b", "llama3.2:3b", "gemma3:12b")]},
        ),
        ("GET", "/api/ps"): lambda _seen: (
            200,
            {
                "models": [
                    {
                        "name": "qwen3:8b",
                        "size": 6_000_000_000,
                        "size_vram": 3_120_000_000,
                        "context_length": 40960,
                    }
                ]
            },
        ),
        ("POST", "/api/show"): lambda _seen: (200, {"capabilities": ["completion", "tools"]}),
    }
    first = {
        "object": "list",
        "data": [
            {"id": "coder-30b", "max_model_len": 65536},
            {"id": "coder-7b", "max_model_len": 32768},
        ],
    }
    second = {
        "object": "list",
        "data": [
            {"id": "llama-3.1-8b-instruct"},
            {"id": "qwen2.5-14b-instruct"},
            {"id": "mistral-small-24b"},
        ],
    }
    routes = [
        {("GET", "/v1/models"): lambda _seen: (200, first)},
        {("GET", "/v1/models"): lambda _seen: (200, second)},
        ollama,
    ]
    with served_in_thread(*routes) as (vllm, lmstudio, here):
        (home / ".gearfifth/config.toml").write_text(
            'model = "vllm/coder-30b"\n\n'
            f'[providers.vllm]\nendpoint = "{vllm.url}/v1"\n\n'
            f'[providers.lmstudio]\nendpoint = "{lmstudio.url}/v1"\n\n'
            '[providers.office]\nendpoint = "http://127.0.0.1:9/v1"\n\n'
            '[model_roles.subagent]\nmodel = "vllm/coder-7b"\neffort = "low"\n\n'
            '[model_roles.reviewer]\nmodel = "lmstudio/qwen2.5-14b-instruct"\n'
        )
        local = json.dumps([["ollama", here.url + "/v1"]])
        recorder = Recorder(home, {**env, "RECORD_LOCAL": local, "RECORD_PROGRAMS": str(programs)})
        recorder.call("open", {"workspace": str(project), "mode": "build"})
        recorder.call("history")
        recorder.call("command", {"text": "/mode"})
        recorder.call("models")
        recorder.close()
        ports = {vllm.port: 8001, lmstudio.port: 1234, here.port: 11434}
    return normalized(recorder.steps, base, 0, ports, folders=("servers-project", "servers-home"))


def main():
    FIXTURES.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="app-record-") as folder:
        for name, steps in record(Path(folder)).items():
            path = FIXTURES / f"{name}.json"
            path.write_text(json.dumps(steps, indent=1, ensure_ascii=False) + "\n")
            print(f"wrote {path.name}: {len(steps)} steps")


if __name__ == "__main__":
    main()
