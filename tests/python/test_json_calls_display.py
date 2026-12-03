"""A reply read as a tool call is shown as its tool line, never as the model's raw
call text: while it streams, in the full-screen and the plain terminal, and in the
events that ``--json`` prints. Ordinary text, also text that starts with a brace,
is shown as it streams. Every server is a loopback imitation.
"""

import asyncio
import json
import os
import re
import subprocess
import sys
import time

import pytest
from loopback_models import Ndjson, OllamaImitation, served_in_thread
from test_json_calls import HELLO, MODEL
from test_terminal_interactive import PtyClient
from test_text_calls import NOTICE, Lab, structured, text

from gearfifth.config import default_config
from gearfifth.core import Agent
from gearfifth.core.text_calls import StreamHold, may_be_bare_call
from gearfifth.providers.scripted import ScriptedProvider
from gearfifth.session import Session
from gearfifth.tools import ToolRegistry
from gearfifth.tools.specs import BUILTINS

NAMES = list(BUILTINS)
ANSWER = "Hello! How can I help?"
PROSE = "{x} is a set with one item in Python, and {} is an empty dict."
ESCAPES = re.compile(rb"\x1b\[[0-9;?:<=>]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b[@-_]")


def pieces(value: str, size: int = 4) -> list[str]:
    return [value[index : index + size] for index in range(0, len(value), size)]


def streamed(value: str, size: int = 4) -> list[tuple[str, str]]:
    hold = StreamHold(NAMES)
    return [(piece, hold.add(piece)) for piece in pieces(value, size)] + [("", hold.rest())]


def test_a_call_is_held_from_its_first_brace_to_the_end():
    shown = streamed(HELLO, 1)
    assert all(out == "" for _, out in shown[:-1]) and shown[-1][1] == HELLO
    fenced = "```json\n" + HELLO + "\n```"
    assert "".join(out for _, out in streamed(fenced)[:-1]) == ""
    listed = json.dumps([{"name": "read", "arguments": {"path": "a"}}])
    assert "".join(out for _, out in streamed(listed)[:-1]) == ""


@pytest.mark.parametrize(
    "value",
    [
        PROSE,
        '{"name": "Ada", "age": 36}',
        '{"answer": 42}',
        '{"type": "object", "properties": {}}',
        "[1] First\n[2] Second",
        "```python\nprint({'a': 1})\n```",
        "Use `<tool_call>` tags around a call.",
        "a <b> and c <| d",
    ],
)
def test_ordinary_text_is_shown_within_a_few_characters(value):
    shown = streamed(value, 1)
    # At most the first characters of a key or a marker wait for the next piece.
    first = next(index for index, (_, out) in enumerate(shown) if out)
    assert first < 12, value
    assert "".join(out for _, out in shown) == value


def test_a_tagged_call_is_held_from_its_marker():
    reply = (
        'I will read it.\n<tool_call>\n{"name": "read", "arguments": {"path": "a"}}\n</tool_call>'
    )
    shown = streamed(reply)
    before = "".join(out for _, out in shown[:-1])
    assert before == "I will read it.\n" and shown[-1][1] == reply[len(before) :]
    mistral = 'Reading it now.[TOOL_CALLS]read[ARGS]{"path": "a"}'
    assert "".join(out for _, out in streamed(mistral, 1)[:-1]) == "Reading it now."
    harmony = '<|channel|>commentary to=functions.read <|constrain|>json<|message|>{"path": "a"}'
    assert "".join(out for _, out in streamed(harmony, 1)[:-1]) == ""


def test_the_start_of_a_bare_call_is_recognised_by_its_first_key_and_tool():
    for start in (
        "",
        " \n",
        "{",
        '{"',
        '{"na',
        '{"name": "sh',
        '{"name": "shell"',
        "[",
        "```",
        "```js",
    ):
        assert may_be_bare_call(start, NAMES), start
    for start in (
        "{x",
        '{"nope',
        '{"name": "bash"',
        '{"name": 7',
        '{"type": "obj',
        "```py",
        "Hi {",
    ):
        assert not may_be_bare_call(start, NAMES), start
    assert not may_be_bare_call("{" + " " * 2_000_000, NAMES)


# Through the agent: what the frontends are sent


def run_agent(tmp_path, replies, **options):
    workspace, home = tmp_path / "project", tmp_path / "home"
    workspace.mkdir(parents=True)
    home.mkdir()
    config = default_config()
    config.update(mode="build", home=str(home), **options)
    provider = ScriptedProvider(replies)
    session = Session(home / "sessions")
    emitted = []
    agent = Agent(
        config,
        workspace,
        provider,
        ToolRegistry(workspace, config),
        session,
        emitted.append,
        lambda request: {"decision": "approve", "scope": "once"},
    )
    try:
        asyncio.run(agent.run_task("hi"))
    finally:
        agent.close()
        session.close()
    deltas = [item["text"] for item in emitted if item.get("type") == "assistant_delta"]
    kinds = [item.get("kind", {}) for item in emitted]
    return deltas, kinds, emitted


def test_a_call_read_from_text_is_never_sent_as_the_models_words(tmp_path):
    deltas, kinds, _ = run_agent(tmp_path, [text(*pieces(HELLO)), text(ANSWER)])
    assert deltas == [ANSWER]
    messages = [kind for kind in kinds if kind.get("type") == "assistant_message"]
    assert [block["type"] for block in messages[0]["content"]] == ["tool_use"]
    assert NOTICE in [kind.get("message") for kind in kinds if kind.get("type") == "warning"]


def test_text_that_was_held_but_not_read_is_shown_before_its_message(tmp_path):
    # An offered tool, so it may be a call until its arguments turn out not to fit.
    bad = json.dumps({"name": "read", "arguments": {"file": "a.txt"}})
    deltas, _, emitted = run_agent(tmp_path, [text(*pieces(bad)), text(ANSWER)])
    assert deltas == [bad, ANSWER]
    # A tool that was not offered can never be read, so it is shown as it streams.
    other = json.dumps({"name": "bash", "arguments": {}})
    deltas, _, _ = run_agent(tmp_path / "other", [text(*pieces(other)), text(ANSWER)])
    assert "".join(deltas) == other + ANSWER and len(deltas) > 2
    order = [item.get("type") or item["kind"]["type"] for item in emitted]
    assert order.index("assistant_delta") < order.index("assistant_message")


def test_prose_that_starts_with_a_brace_streams_as_it_comes(tmp_path):
    deltas, _, _ = run_agent(tmp_path, [text(*pieces(PROSE))])
    assert "".join(deltas) == PROSE
    assert deltas[0] == "{x} " and len(deltas) >= len(pieces(PROSE)) - 1


def test_text_before_a_tagged_call_is_shown_and_the_call_is_not(tmp_path):
    reply = 'I will read it.\n<tool_call>\n{"name": "read", "arguments": {"path": "a.txt"}}\n</tool_call>'
    lab_deltas, _, _ = run_agent(tmp_path, [text(*pieces(reply)), text("Done.")])
    assert "".join(lab_deltas) == "I will read it.\nDone."


def test_with_text_calls_off_every_piece_streams_as_before(tmp_path):
    deltas, _, _ = run_agent(tmp_path, [text(*pieces(HELLO))], text_tool_calls={"enabled": False})
    assert deltas == pieces(HELLO)


def test_a_helper_gets_the_same_corrections(tmp_path):
    bad = json.dumps({"name": "bash", "arguments": {"command": "ls"}})
    lab = Lab(
        tmp_path,
        [
            structured("task", {"prompt": "find alpha"}, "t1"),
            text(bad),
            text(json.dumps({"name": "read", "arguments": {"path": "a.txt"}})),
            text("a.txt holds alpha"),
            text("Done."),
        ],
        helper_requests=4,
    )
    (lab.workspace / "a.txt").write_text("alpha")
    assert lab.run()["stop"] == "completed"
    helper_requests = lab.provider.requests()[1:4]
    told = helper_requests[1]["messages"][-1]["content"][0]["text"]
    assert told.startswith('The tool call in your last reply was not run. Unknown tool "bash"')
    assert [row["call"]["name"] for row in lab.kinds("helper_tool_finished")] == ["read"]
    assert lab.kinds("tool_finished")[-1]["result"]["output"] == "a.txt holds alpha"


# Real rendered screens


def ndjson_route(content, size=4):
    """Ollama's /api/chat streaming ``content`` in small pieces, then the answer."""

    def chat(seen):
        if any(item["role"] == "tool" for item in seen.body["messages"]):
            content_now = ANSWER
        else:
            content_now = content
        lines = [
            {"message": {"role": "assistant", "content": piece}, "done": False}
            for piece in pieces(content_now, size)
        ]
        lines.append(
            {"message": {"role": "assistant", "content": ""}, "done": True, "done_reason": "stop"}
        )
        return 200, Ndjson(lines)

    return chat


def ollama_whole_route(content):
    def chat(seen):
        done = any(item["role"] == "tool" for item in seen.body["messages"])
        message = {"role": "assistant", "content": ANSWER if done else content}
        return 200, {"model": MODEL, "message": message, "done": True, "done_reason": "stop"}

    return chat


def sse_route(content, size=4):
    def chat(seen):
        done = any(item["role"] == "tool" for item in seen.body["messages"])
        chunks = [
            {"choices": [{"delta": {"content": piece}}]}
            for piece in pieces(ANSWER if done else content, size)
        ]
        chunks.append({"choices": [{"delta": {}, "finish_reason": "stop"}]})
        return 200, chunks

    return chat


def chat_whole_route(content):
    def chat(seen):
        done = any(item["role"] == "tool" for item in seen.body["messages"])
        message = {"role": "assistant", "content": ANSWER if done else content}
        return 200, {
            "object": "chat.completion",
            "choices": [{"index": 0, "message": message, "finish_reason": "stop"}],
        }

    return chat


def ollama_routes(chat):
    return {
        **OllamaImitation(lambda kept, body: {}, model=MODEL).routes(),
        ("POST", "/api/chat"): chat,
    }


def llamacpp_routes(chat):
    return {("POST", "/v1/chat/completions"): chat}


def config_for(route, url):
    if route == "ollama":
        return (
            f'model = "ollama/{MODEL}"\n[providers.ollama]\napi = "ollama"\nendpoint = "{url}/v1"\n'
        )
    return f'model = "llamacpp/m"\n[providers.llamacpp]\nendpoint = "{url}/v1"\n'


DRIVER = r"""
import os
import sys
from pathlib import Path
home = Path(os.environ["HOME"])
(home / ".gearfifth").mkdir(parents=True, exist_ok=True)
(home / ".gearfifth/config.toml").write_text(CONFIG)
import gearfifth.cli as cli
sys.argv = ["gearfifth"]
cli.main()
"""


def shown_text(client) -> str:
    return ESCAPES.sub(b"", bytes(client.output)).decode(errors="replace").replace("\r", "")


def on_screen(client, text) -> str:
    """The screen the full-screen view drew, once it shows ``text``."""
    client.until_condition(lambda: text in "\n".join(client.screen()))
    return "\n".join(client.screen())


# Each step waits a moment once it has started, so a frame draws it while it runs.
HELD_STEPS = r"""
import asyncio
from gearfifth.core.agent import Agent
_record = Agent._record
async def _held(self, kind):
    event = await _record(self, kind)
    if kind.get("type") == "tool_started":
        await asyncio.sleep(0.3)
    return event
Agent._record = _held
"""


def session(tmp_path, routes, route, plain="", reply_to=None, driver=DRIVER):
    """Say "hi" in the real terminal; allow the question if one comes. Returns what it
    wrote, as text, and the screens the full-screen view drew: as the question showed and
    at the end. A word is looked for on a screen, as the full screen writes only the cells
    that changed: a step line drawn while it ran and again when it ended reads
    "●Ran echo" in the output, its space unchanged."""
    screens = []
    with served_in_thread(routes) as (server,):
        driver = driver.replace("CONFIG", repr(config_for(route, server.url)))
        client = PtyClient(tmp_path, plain, driver=driver)
        try:
            client.until("Tab mode" if not plain else "›")
            start = len(client.output)
            client.send("hi\r")
            if reply_to is None:
                # The full-screen view asks in a box; a key pressed as it appears is
                # ignored (terminal_approval.AnswerGuard), so answer as a person would.
                client.until("allow?" if plain else "Run this command?", start)
                if not plain:
                    screens.append(on_screen(client, "Run this command?"))
                time.sleep(0.45)
                client.send(b"y")
                client.until(ANSWER, start)
            else:
                client.until(reply_to, start)
            client.until("done", start)
            if not plain:
                screens.append(on_screen(client, reply_to or ANSWER))
            client.send(b"/quit\r")
            client.until("Saved.")
            client.wait(timeout=10)
        finally:
            client.close()
    return shown_text(client), screens


CASES = {
    "ollama streamed": ("ollama", ollama_routes, ndjson_route),
    "ollama whole": ("ollama", ollama_routes, ollama_whole_route),
    "llama.cpp streamed": ("llamacpp", llamacpp_routes, sse_route),
    "llama.cpp whole": ("llamacpp", llamacpp_routes, chat_whole_route),
}


@pytest.mark.parametrize(("route", "routes", "chat"), CASES.values(), ids=CASES.keys())
def test_the_screen_shows_the_tool_line_and_question_not_the_call_text(
    tmp_path, route, routes, chat
):
    shown, (asked, end) = session(tmp_path, routes(chat(HELLO)), route)
    for text_shown in (shown, asked, end):
        assert '"arguments"' not in text_shown and '"name"' not in text_shown
    # The step is its own line on the screen: its bullet, its name and its command.
    assert "Run this command?" in asked and "● Ran echo 'Hello!'" in end
    assert "The model wrote its tool call as text; Gear Fifth read it as a tool call" in end
    assert ANSWER in end


def test_a_step_drawn_while_it_runs_shows_its_ended_line(tmp_path):
    """The line of a step drawn while it ran is drawn again, changed cells only, when it
    ends; the screen shows the ended line whole."""
    driver = DRIVER.replace(
        "import gearfifth.cli as cli", HELD_STEPS + "import gearfifth.cli as cli"
    )
    shown, (_asked, end) = session(
        tmp_path, ollama_routes(ndjson_route(HELLO)), "ollama", driver=driver
    )
    assert "Running echo 'Hello!'" in shown and "● Ran echo 'Hello!'" in end


def test_the_plain_terminal_does_not_show_the_call_text_either(tmp_path):
    shown, _ = session(tmp_path, ollama_routes(ndjson_route(HELLO)), "ollama", plain="dumb")
    assert '"arguments"' not in shown and "Run: echo 'Hello!'" in shown and ANSWER in shown


@pytest.mark.parametrize("route", ["ollama", "llamacpp"])
def test_prose_starting_with_a_brace_appears_on_the_screen(tmp_path, route):
    chat = ndjson_route(PROSE) if route == "ollama" else sse_route(PROSE)
    routes = ollama_routes(chat) if route == "ollama" else llamacpp_routes(chat)
    shown, (screen,) = session(tmp_path, routes, route, reply_to="an empty dict.")
    assert PROSE in shown.replace("\n", " ") or PROSE in screen.replace("\n", "")
    assert "allow?" not in shown


def test_json_output_carries_no_call_text(tmp_path):
    home, work = tmp_path / "home", tmp_path / "work"
    (home / ".gearfifth").mkdir(parents=True)
    work.mkdir()
    with served_in_thread(ollama_routes(ndjson_route(HELLO))) as (server,):
        (home / ".gearfifth/config.toml").write_text(config_for("ollama", server.url))
        result = subprocess.run(
            [sys.executable, "-m", "gearfifth", "--json", "hi"],
            cwd=work,
            env={"HOME": str(home), "PATH": os.environ["PATH"]},
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=60,
        )
    events = [json.loads(line) for line in result.stdout.splitlines() if line.strip()]
    kinds = [event.get("kind") or event.get("transient") for event in events]
    deltas = "".join(
        kind.get("text", "") for kind in kinds if kind.get("type") == "assistant_delta"
    )
    assert '"arguments"' not in deltas, result.stderr
    requested = [kind["call"] for kind in kinds if kind.get("type") == "tool_call_requested"]
    assert requested and requested[0]["name"] == "shell", result.stderr
