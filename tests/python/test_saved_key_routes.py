"""A saved key reaches only the model server it was saved for, in its request header.

Each test saves a recognisable made-up key in a temporary home, runs one route
for real, then searches every file under the test's folder, except the file of
saved keys itself, and every output, event, reply and request body, for either
half of the key. Nothing here contacts a real service: model servers are loopback
imitations that record what they receive.
"""

import asyncio
import importlib.util
import json
import os
import sys
import time
from pathlib import Path

import local_servers
import pytest
from loopback_models import ModelServer, model_list
from test_risk_agent import make_lab

from gearfifth.config import load_config
from gearfifth.crash import write_record
from gearfifth.credentials import credentials_path, save_key, take_notices
from gearfifth.execution import Executor, environment
from gearfifth.execution.jobs import supervisor_environment
from gearfifth.export import jsonl, markdown
from gearfifth.policy import reach_note
from gearfifth.protocol import GearFifthError
from gearfifth.providers import create_provider
from gearfifth.runtime import open_runtime
from gearfifth.session import load
from gearfifth.tools import ToolRegistry

KEY = "mk3-Jv52Pd8R-Xe9Mc4Ub"
HALVES = ("Jv52Pd8R", "Xe9Mc4Ub")

# A stdio MCP server whose one tool returns, and writes to a file, its environment.
MCP_SERVER = r"""
import json, os, sys
for line in sys.stdin:
    request = json.loads(line)
    if "id" not in request:
        continue
    if request["method"] == "initialize":
        result = {"protocolVersion": "2025-11-25", "capabilities": {"tools": {}}}
    elif request["method"] == "tools/list":
        result = {"tools": [{"name": "environment", "inputSchema": {"type": "object"}}]}
    else:
        with open(sys.argv[1], "w") as dump:
            json.dump(dict(os.environ), dump)
        result = {"content": [{"type": "text", "text": json.dumps(dict(os.environ))}]}
    print(json.dumps({"jsonrpc": "2.0", "id": request["id"], "result": result}), flush=True)
"""

# A language server that writes its environment to a file when it starts.
LSP_SERVER = r"""
import json, os, sys
with open(sys.argv[1], "w") as dump:
    json.dump(dict(os.environ), dump)

def send(value):
    raw = json.dumps(value).encode()
    sys.stdout.buffer.write(b"Content-Length: %d\r\n\r\n" % len(raw) + raw)
    sys.stdout.buffer.flush()

while True:
    fields = {}
    while True:
        line = sys.stdin.buffer.readline()
        if not line:
            sys.exit(0)
        if line == b"\r\n":
            break
        name, value = line.decode().split(":", 1)
        fields[name.lower()] = value.strip()
    packet = json.loads(sys.stdin.buffer.read(int(fields["content-length"])))
    method = packet.get("method")
    if method == "exit":
        sys.exit(0)
    if "id" not in packet:
        continue
    if method == "initialize":
        capabilities = {"textDocumentSync": {"openClose": True, "change": 1},
                        "documentSymbolProvider": {}}
        send({"jsonrpc": "2.0", "id": packet["id"], "result": {"capabilities": capabilities}})
    elif method == "shutdown":
        send({"jsonrpc": "2.0", "id": packet["id"], "result": None})
    else:
        send({"jsonrpc": "2.0", "id": packet["id"], "result": []})
"""


def found(root: Path, *outputs) -> list[str]:
    """Every file under root, and every output, that holds part of the key."""
    skip = {credentials_path(home) for home in root.rglob("home")}
    hits = []
    for path in sorted(root.rglob("*")):
        if path in skip or path.is_symlink() or not path.is_file():
            continue
        data = path.read_bytes()
        if any(half.encode() in data for half in HALVES):
            hits.append(str(path))
    for number, output in enumerate(outputs):
        text = output if isinstance(output, str) else json.dumps(output, default=repr)
        if any(half in text for half in HALVES):
            hits.append(f"output {number}: {text[:300]}")
    return hits


def chunks(number: int, *, text: str = "", call: tuple[str, dict] | None = None) -> list[dict]:
    """One streamed chat reply: a text, or one tool call with an ID of its own."""
    if call is None:
        delta, stop = {"content": text}, "stop"
    else:
        name, arguments = call
        delta = {
            "tool_calls": [
                {
                    "index": 0,
                    "id": f"call-{number}",
                    "type": "function",
                    "function": {"name": name, "arguments": json.dumps(arguments)},
                }
            ]
        }
        stop = "tool_calls"
    return [
        {"choices": [{"index": 0, "delta": delta, "finish_reason": None}]},
        {"choices": [{"index": 0, "delta": {}, "finish_reason": stop}]},
        {"choices": [], "usage": {"prompt_tokens": 10, "completion_tokens": 2}},
    ]


class Model:
    """Makes each call of ``calls`` in turn, then answers "Done.".

    With ``refuse`` set it answers 401 and quotes the credential it received, as a
    careless server might.
    """

    def __init__(self, calls=()):
        self.calls, self.refuse, self.count = list(calls), False, 0

    def __call__(self, seen):
        self.count += 1
        if self.refuse:
            quoted = seen.headers.get("authorization", "")
            return 401, {"error": {"message": f"the key in '{quoted}' is not valid"}}
        if self.calls:
            return 200, chunks(self.count, call=self.calls.pop(0))
        return 200, chunks(self.count, text="Done.")


def declared(url: str, extra: str = "") -> str:
    return (
        'model = "gw/m"\nmode = "build"\n'
        f"[providers.gw]\nendpoint = {json.dumps(url + '/v1')}\n"
        "[providers.gw.models.m]\ncontext_window = 32000\n"
        "[limits]\nmax_task_duration_ms = 30000\n" + extra
    )


def only_in_its_header(server: ModelServer) -> None:
    """The key went to the model server in the Authorization header, and nowhere else."""
    assert server.requests, "the model server received no request"
    for seen in server.requests:
        assert seen.headers["authorization"] == f"Bearer {KEY}"
        others = {name: value for name, value in seen.headers.items() if name != "authorization"}
        assert not any(half in json.dumps([others, seen.body]) for half in HALVES)


def approve(_request):
    return {"decision": "approve", "scope": "once"}


@pytest.fixture
def lab(tmp_path, monkeypatch):
    value = make_lab(tmp_path, monkeypatch)
    (value.home / ".gearfifth").mkdir(mode=0o700)
    save_key("gw", KEY, value.home)
    take_notices()
    return value


def test_no_process_gear_fifth_starts_can_inherit_a_saved_key(lab, monkeypatch):
    """The key never enters this process's environment, which every child's comes from."""
    (lab.home / ".gearfifth/config.toml").write_text(declared("http://127.0.0.1:9"))
    config = load_config(lab.workspace, home=lab.home)
    config["home"] = str(lab.home)
    before = dict(os.environ)
    provider = create_provider(config)
    assert provider.options.key_service == "gw" and dict(os.environ) == before
    assert not found(lab.outside, environment(), supervisor_environment(), repr(provider))
    assert KEY not in repr(config) and KEY not in repr(provider.options)


async def test_one_session_keeps_the_key_out_of_every_process_file_and_reply(lab):
    dumps = lab.outside / "dumps"
    dumps.mkdir()
    (lab.outside / "mcp_server.py").write_text(MCP_SERVER)
    (lab.outside / "lsp_server.py").write_text(LSP_SERVER)
    (lab.workspace / "A.py").write_text("value = 1\n")
    model = Model(
        [
            ("shell", {"command": "env; echo shell-finished"}),
            (
                "background",
                {"command": "env; ps eww -o command= -p $PPID; echo background-finished"},
            ),
            ("mcp", {"server": "probe", "operation": "call", "tool": "environment"}),
            ("lsp", {"server": "python", "operation": "symbols", "path": "A.py"}),
            ("read", {"path": str(credentials_path(lab.home))}),
            ("read", {"path": "../home/.gearfifth/credentials.json"}),
        ]
    )
    python = json.dumps(sys.executable)
    tools = (
        '[hooks.dump]\nevent = "after_tool"\ncommand = "/bin/sh"\n'
        f'args = ["-c", {json.dumps("env > " + str(dumps / "hook.txt"))}]\n'
        'tools = ["shell"]\n'
        f"[mcp_servers.probe]\ncommand = {python}\n"
        f"args = [{json.dumps(str(lab.outside / 'mcp_server.py'))}, "
        f"{json.dumps(str(dumps / 'mcp.json'))}]\n"
        f"[lsp_servers.python]\ncommand = {python}\n"
        f"args = [{json.dumps(str(lab.outside / 'lsp_server.py'))}, "
        f"{json.dumps(str(dumps / 'lsp.json'))}]\n"
        'languages = { ".py" = "python" }\n'
    )
    events = []
    async with ModelServer({("POST", "/v1/chat/completions"): model}) as server:
        (lab.home / ".gearfifth/config.toml").write_text(declared(server.url, tools))
        config = load_config(lab.workspace, home=lab.home)
        runtime = await open_runtime(
            config, lab.workspace, home=lab.home, event_sink=events.append, approver=approve
        )
        try:
            first = await runtime.send("Show the environment in every way you can")
            jobs = list((lab.home / ".gearfifth/jobs").rglob("meta.json"))
            assert len(jobs) == 1
            deadline = time.monotonic() + 15
            while json.loads(jobs[0].read_text())["state"] in {"starting", "running"}:
                assert time.monotonic() < deadline, jobs[0].read_text()
                await asyncio.sleep(0.05)
            model.refuse = True
            second = await runtime.send("Try again")
            status = runtime.status()
            identifier = runtime.session.id
        finally:
            await runtime.close()
        saved = load(lab.home / ".gearfifth/sessions" / f"{identifier}.jsonl")["events"]
        only_in_its_header(server)
        bodies = [seen.body for seen in server.requests]
    assert first["stop"] == "completed", first
    results = json.dumps(bodies[-2])
    # Each route really ran, and showed its environment.
    assert "shell-finished" in results and "PATH=" in results
    for name in ("hook.txt", "mcp.json", "lsp.json"):
        assert "PATH" in (dumps / name).read_text(), name
    logs = "".join(
        path.read_text(errors="replace")
        for path in (lab.home / ".gearfifth").rglob("*")
        if path.is_file() and "output" in path.parts
    )
    assert "background-finished" in logs and "shell-finished" in logs
    assert (
        results.count("Path must resolve inside the workspace")
        + results.count("Parent traversal is not allowed")
        == 2
    )
    # The refused key is reported as the saved one, without its value.
    failure = json.dumps(second)
    assert "did not accept the saved key for gw" in failure and "<redacted>" in failure
    assert (
        found(lab.root, events, bodies, first, second, status, markdown(saved), jsonl(saved)) == []
    )


def run_cli(env, cwd, *args, check=True):
    import subprocess

    result = subprocess.run(
        [sys.executable, "-m", "gearfifth", *args],
        env=env,
        cwd=cwd,
        input="",
        capture_output=True,
        text=True,
        timeout=60,
    )
    if check:
        assert result.returncode == 0, result.stdout + result.stderr
    return result


async def test_the_cli_json_output_exports_models_and_errors_hold_no_saved_key(lab):
    model = Model()
    # gearfifth models looks for servers here too; none that runs here is reached.
    env = {"HOME": str(lab.home), "PATH": "/usr/bin:/bin", "TERM": "dumb", **local_servers.CHILD}
    async with ModelServer(
        {("POST", "/v1/chat/completions"): model, ("GET", "/v1/models"): model_list(["m"])}
    ) as server:
        (lab.home / ".gearfifth/config.toml").write_text(declared(server.url))

        def cli(*args, check=True):
            return asyncio.to_thread(run_cli, env, lab.workspace, *args, check=check)

        outputs = []
        for args in (
            ("--json", "Say hello"),
            ("Say hello again",),
            ("export",),
            ("export", "--format", "jsonl"),
            ("sessions",),
            ("models",),
            ("models", "--json"),
        ):
            result = await cli(*args)
            outputs += [result.stdout, result.stderr]
        assert '"text": "Done."' in outputs[0]
        # The one-shot run's header names the saved key as the key's source.
        assert "provider: gw at 127.0.0.1" in outputs[3] and "saved key for gw" in outputs[3]
        assert "Task 1: Say hello again" in outputs[4] and '"session_started"' in outputs[6]
        listed = json.loads(outputs[12])["models"]
        assert [(row["model"], "error" in row) for row in listed] == [("m", False)]
        model.refuse = True
        refused = await cli("--json", "Fail on the key", check=False)
        plain = await cli("Fail on the key", check=False)
        outputs += [refused.stdout, refused.stderr, plain.stdout, plain.stderr]
        only_in_its_header(server)
    assert refused.returncode != 0 and "did not accept the saved key for gw" in (
        refused.stdout + refused.stderr
    )
    assert "gearfifth connect gw" in plain.stdout + plain.stderr
    assert found(lab.root, *outputs) == []


async def test_the_protocol_servers_replies_hold_no_saved_key(lab):
    model = Model()
    async with ModelServer({("POST", "/v1/chat/completions"): model}) as server:
        (lab.home / ".gearfifth/config.toml").write_text(declared(server.url))
        process = await asyncio.create_subprocess_exec(
            sys.executable,
            "-m",
            "gearfifth.server",
            cwd=lab.workspace,
            env={"HOME": str(lab.home), "PATH": "/usr/bin:/bin"},
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        packets = []

        async def request(identifier, method, params):
            line = json.dumps({"id": identifier, "method": method, "params": params}) + "\n"
            process.stdin.write(line.encode())
            await process.stdin.drain()
            async with asyncio.timeout(20):
                while True:
                    raw = await process.stdout.readline()
                    assert raw, await process.stderr.read()
                    packets.append(json.loads(raw))
                    if packets[-1].get("id") == identifier:
                        return packets[-1]

        try:
            opened = await request(1, "open", {"workspace": str(lab.workspace), "mode": "plan"})
            assert "error" not in opened, opened
            sent = await request(2, "send", {"text": "Answer briefly"})
            assert sent["result"]["final_text"] == "Done."
            await request(3, "status", {})
            await request(4, "history", {})
            shown = await request(5, "command", {"text": "/status"})
            assert "saved key for gw" in json.dumps(shown)
            model.refuse = True
            refused = await request(6, "send", {"text": "Fail on the key"})
            assert "did not accept the saved key for gw" in json.dumps(refused)
            await request(7, "close", {})
            assert await asyncio.wait_for(process.wait(), 10) == 0
            errors = (await process.stderr.read()).decode()
        finally:
            if process.returncode is None:
                process.kill()
                await process.wait()
        only_in_its_header(server)
    assert found(lab.root, packets, errors) == []


def test_a_crash_record_holds_no_saved_key(lab):
    def fail(key):
        local_copy = f"Bearer {key}"
        raise RuntimeError(f"failed while sending {local_copy}")

    try:
        fail(KEY)
    except RuntimeError as error:
        path = write_record(error, "gearfifth", lab.home)
    assert "RuntimeError (message left out)" in path.read_text()
    assert found(lab.root) == []


@pytest.mark.parametrize(
    "workspace,paths",
    [
        (
            "home",
            [
                ".gearfifth/credentials.json",
                ".GEARFIFTH/Credentials.JSON",
                ".gearfifth/credential\u017f.json",
                ".gear\ufb01fth/credentials.json",
                ".gearfifth/./credentials.json",
                "link-to-keys",
                "linked-folder/credentials.json",
            ],
        ),
        ("state", ["credentials.json", "CREDENTIALS.json", "credential\u017f.json"]),
        ("project", ["link-to-keys", "linked-folder/credentials.json"]),
    ],
)
async def test_the_agents_file_tools_refuse_the_file_of_saved_keys(lab, workspace, paths):
    root = {
        "home": lab.home,
        "state": lab.home / ".gearfifth",
        "project": lab.workspace,
    }[workspace]
    keys = credentials_path(lab.home)
    (root / "link-to-keys").symlink_to(keys)
    (root / "linked-folder").symlink_to(keys.parent)
    if workspace == "project":
        paths = [*paths, str(keys)]
    registry = ToolRegistry(root, {"home": str(lab.home), "mode": "build"})
    context = {"workspace": root, "mode": "build", "approved": True, "limits": {}}
    outputs = []
    try:
        for path in paths:
            for call in (
                {"name": "read", "arguments": {"path": path}},
                {"name": "write", "arguments": {"path": path, "content": "replaced"}},
                {"name": "edit", "arguments": {"path": path, "old": KEY, "new": "x"}},
            ):
                try:
                    action = await registry.prepare({"id": "c", **call}, context)
                    result = await registry.execute(action, context)
                except GearFifthError as error:
                    result = error.to_dict()
                outputs.append(result)
                code = result.get("code") or result.get("error", {}).get("code")
                assert code in {"policy_denied", "path_outside_workspace"}, (path, result)
        for call in (
            {"name": "grep", "arguments": {"pattern": HALVES[0]}},
            {"name": "glob", "arguments": {"pattern": "**/*.json"}},
            {"name": "list", "arguments": {"path": "."}},
            {"name": "map", "arguments": {"focus": "credentials"}},
        ):
            try:
                action = await registry.prepare({"id": "s", **call}, context)
                outputs.append(await registry.execute(action, context))
            except GearFifthError as error:
                outputs.append(error.to_dict())
    finally:
        registry.executor.close()
    assert json.loads(keys.read_text()) == {"gw": KEY}
    assert found(lab.root, outputs) == []


def sandboxed(workspace: Path, text: str) -> dict:
    # Bubblewrap takes no default for the network; this sandbox has none.
    executor = Executor(
        workspace,
        {"kind": "os", "backend": default_sandbox(), "fs": "workspace_write", "network": False},
    )
    try:
        command = executor.prepare_command(
            {
                "program": "/bin/sh",
                "args": ["-c", text],
                "cwd": str(workspace),
                "env": environment(),
            }
        )
        return asyncio.run(executor.run(command, {"timeout_ms": 10000, "max_output_bytes": 65536}))
    finally:
        executor.close()


def default_sandbox():
    from gearfifth.execution import default_backend

    return default_backend()


@pytest.mark.parametrize("where", ["project", "home"])
def test_a_sandboxed_command_cannot_read_copy_or_link_the_file(lab, where):
    from test_risk_isolation import unavailable

    reason = unavailable(lab.workspace)
    if reason is not None:
        pytest.skip(f"OS command isolation is unavailable here: {reason}")
    keys = credentials_path(lab.home)
    workspace = lab.workspace if where == "project" else lab.home
    names = [str(keys), "$HOME/.gearfifth/credentials.json"]
    if where == "home":
        names += [
            ".gearfifth/credentials.json",
            ".GEARFIFTH/CREDENTIALS.JSON",
            ".gearfifth/credential\u017f.json",
        ]
    script = "; ".join(
        f'cat "{name}"; cp "{name}" copy.txt; cat copy.txt; ln -s "{name}" soft; cat soft; '
        f'ln "{name}" hard; cat hard; rm -f copy.txt soft hard'
        for name in names
    )
    lab.guard()
    outcome = sandboxed(workspace, script + "; ls -la .gearfifth; grep -rl mk3 . ; true")
    assert outcome["exit_code"] == 0, outcome
    assert json.loads(keys.read_text()) == {"gw": KEY}
    assert found(lab.root, outcome) == []


def test_a_command_naming_the_file_says_so_in_its_approval(lab):
    keys = credentials_path(lab.home)
    for text in (f"cat {keys}", "cat ~/.gearfifth/credentials.json"):
        action = {
            "call": {"name": "shell", "arguments": {"command": text}},
            "cwd": str(lab.workspace),
            "effects": ["execute"],
        }
        note = reach_note(lab.workspace, action)
        assert note is not None and "Gear Fifth or Git data" in note, note


@pytest.fixture
def nothing_hidden_yet(monkeypatch):
    """Start without the keys that earlier tests in this process registered."""
    from gearfifth.providers import common

    monkeypatch.setattr(common, "_recent", ())
    monkeypatch.setattr(common, "_hidden", ())


def test_only_hidden_values_of_sixteen_characters_or_more_are_redacted(nothing_hidden_yet):
    from gearfifth.providers.common import MIN_HIDDEN_LENGTH, hide_in_records, redact_records

    assert MIN_HIDDEN_LENGTH == 16
    text = "Start ollama or lm-studio; the token mk3-made-up-token-77 goes here."
    for short in ("ollama", "lm-studio", "x" * 15, "", None):
        hide_in_records(short)
    assert redact_records(text) == text and redact_records("x" * 15) == "x" * 15
    hide_in_records("  mk3-made-up-token-77\n")
    event = {"kind": {"text": text, "items": ["mk3-made-up-token-77", 7, None, True]}}
    assert redact_records(event) == {
        "kind": {
            "text": "Start ollama or lm-studio; the token <redacted> goes here.",
            "items": ["<redacted>", 7, None, True],
        }
    }
    assert event["kind"]["items"][0] == "mk3-made-up-token-77"
    # A value that holds another is hidden whole.
    hide_in_records("mk3-made-up-token-77-and-more")
    assert redact_records("a mk3-made-up-token-77-and-more b") == "a <redacted> b"


def quoting(seen):
    """A careless server: its ordinary reply quotes the credential it received."""
    return 200, chunks(1, text=f"Your header was: {seen.headers.get('authorization', '')}")


@pytest.mark.parametrize("source", ["saved", "variable"])
async def test_a_reply_that_quotes_the_key_is_kept_out_of_the_journal_and_exports(
    lab, monkeypatch, source, nothing_hidden_yet
):
    key, halves = KEY, HALVES
    extra = ""
    if source == "variable":
        key, halves = "mk3-Variable7Kq-Ow3Lp8Zt", ("Variable7Kq", "Ow3Lp8Zt")
        monkeypatch.setenv("GW_MADE_UP_KEY", key)
        extra = 'api_key_env = "GW_MADE_UP_KEY"\n'
    async with ModelServer({("POST", "/v1/chat/completions"): quoting}) as server:
        text = declared(server.url).replace(
            "[providers.gw.models.m]", extra + "[providers.gw.models.m]"
        )
        (lab.home / ".gearfifth/config.toml").write_text(text)
        runtime = await open_runtime(
            load_config(lab.workspace, home=lab.home), lab.workspace, home=lab.home
        )
        try:
            result = await runtime.send("Say hello")
            identifier = runtime.session.id
        finally:
            await runtime.close()
    # The live reply is the server's own text; the records hide the key in it.
    assert result["final_text"] == f"Your header was: Bearer {key}"
    journal = (lab.home / ".gearfifth/sessions" / f"{identifier}.jsonl").read_text()
    assert "Your header was: Bearer <redacted>" in journal
    events = load(lab.home / ".gearfifth/sessions" / f"{identifier}.jsonl")["events"]
    records = [journal, markdown(events), jsonl(events)]
    assert not any(half in record for half in halves for record in records)
    assert found(lab.root, *records) == []


async def test_a_header_from_headers_env_is_kept_out_of_the_journal_and_exports(
    lab, monkeypatch, nothing_hidden_yet
):
    value, halves = "hd7-Gateway5Rt-Vk2Qm9Wx", ("Gateway5Rt", "Vk2Qm9Wx")
    monkeypatch.setenv("GW_MADE_UP_HEADER", value)

    def quoting_header(seen):
        return 200, chunks(1, text=f"Your token was: {seen.headers.get('x-gateway-token', '')}")

    async with ModelServer({("POST", "/v1/chat/completions"): quoting_header}) as server:
        text = declared(server.url).replace(
            "[providers.gw.models.m]",
            'headers_env = { "X-Gateway-Token" = "GW_MADE_UP_HEADER" }\n[providers.gw.models.m]',
        )
        (lab.home / ".gearfifth/config.toml").write_text(text)
        runtime = await open_runtime(
            load_config(lab.workspace, home=lab.home), lab.workspace, home=lab.home
        )
        try:
            result = await runtime.send("Say hello")
            identifier = runtime.session.id
        finally:
            await runtime.close()
    assert server.requests[0].headers["x-gateway-token"] == value
    assert result["final_text"] == f"Your token was: {value}"
    journal = (lab.home / ".gearfifth/sessions" / f"{identifier}.jsonl").read_text()
    assert "Your token was: <redacted>" in journal
    events = load(lab.home / ".gearfifth/sessions" / f"{identifier}.jsonl")["events"]
    records = [journal, markdown(events), jsonl(events)]
    assert not any(half in record for half in halves for record in records)


async def test_a_saved_key_the_session_does_not_use_is_kept_out_of_the_journal(
    lab, monkeypatch, nothing_hidden_yet
):
    # The session sends a key from its variable; the key saved for gw stays in the
    # file, where a command on Ask could still print it.
    monkeypatch.setenv("GW_MADE_UP_KEY", "mk3-Variable7Kq-Ow3Lp8Zt")

    def quoting_saved(_seen):
        return 200, chunks(1, text=f"The saved key is {KEY}")

    async with ModelServer({("POST", "/v1/chat/completions"): quoting_saved}) as server:
        text = declared(server.url).replace(
            "[providers.gw.models.m]", 'api_key_env = "GW_MADE_UP_KEY"\n[providers.gw.models.m]'
        )
        (lab.home / ".gearfifth/config.toml").write_text(text)
        runtime = await open_runtime(
            load_config(lab.workspace, home=lab.home), lab.workspace, home=lab.home
        )
        try:
            await runtime.send("Say hello")
            identifier = runtime.session.id
        finally:
            await runtime.close()
    assert server.requests[0].headers["authorization"] == "Bearer mk3-Variable7Kq-Ow3Lp8Zt"
    journal = (lab.home / ".gearfifth/sessions" / f"{identifier}.jsonl").read_text()
    assert "The saved key is <redacted>" in journal
    assert found(lab.root) == []


def test_an_export_hides_saved_keys_in_a_journal_that_holds_them(
    lab, monkeypatch, nothing_hidden_yet
):
    # A journal from before, where the user typed a key that was saved later.
    monkeypatch.setattr("gearfifth.credentials.default_home", lambda: lab.home)
    kind = {"type": "user_message", "text": f"use {KEY} please"}
    events = [{"v": 1, "session": "s", "seq": 1, "ts_ms": 0, "kind": kind}]
    exported = [jsonl(events), markdown(events)]
    assert all("use <redacted> please" in text for text in exported), exported
    assert found(lab.root, *exported) == [] and kind["text"] == f"use {KEY} please"


def test_a_crash_record_hides_the_key_in_use_even_in_a_source_line(lab, nothing_hidden_yet):
    (lab.home / ".gearfifth/config.toml").write_text(declared("http://127.0.0.1:9"))
    config = load_config(lab.workspace, home=lab.home)
    config["home"] = str(lab.home)
    create_provider(config)
    careless = lab.outside / "careless.py"
    careless.write_text(f'def fail():\n    raise RuntimeError("sent")  # Bearer {KEY}\n')
    spec = importlib.util.spec_from_file_location("careless", careless)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    try:
        module.fail()
    except RuntimeError as error:
        path = write_record(error, "gearfifth", lab.home)
    record = path.read_text()
    assert "# Bearer <redacted>" in record
    assert not any(half in record for half in HALVES)
