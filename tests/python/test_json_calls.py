"""Tool calls written as a bare JSON object, corrections for a call that does not
read, and what a model on a local server is told.

The case behind these tests: asked "hi", qwen2.5-coder:7b-instruct-q4_K_M on Ollama
answered with a call to ``shell`` written as a bare JSON object. Ollama's parser for
that model expects ``<tool_call>`` tags, so it passed the object on as text, and
Gear Fifth ended the turn with "nothing was run" and a hint about the model's
template, although Ollama lists tools among the model's capabilities. Every server
here is a loopback imitation; no model or runtime is contacted.
"""

import asyncio
import hashlib
import io
import json

import pytest
from loopback_models import ModelServer, OllamaImitation
from test_text_calls import NOT_RUN, NOTICE, TOOLS, Lab, text

from gearfifth.config import load_config
from gearfifth.core.agent import CALL_HOWTO
from gearfifth.core.history import Conversation
from gearfifth.core.prompt import LOCAL_RULE, approval_rule, offline_rule, system_prompt
from gearfifth.core.text_calls import read_calls, unread_call
from gearfifth.execution import Executor, default_backend
from gearfifth.modes import MODES
from gearfifth.presentation import Presenter
from gearfifth.protocol import GearFifthError
from gearfifth.providers.common import MAX_TOOL_ARGUMENTS_BYTES, ModelOptions
from gearfifth.providers.presets import GENERIC_TOOL_HINT, PRESETS
from gearfifth.runtime import open_runtime
from gearfifth.session import load
from gearfifth.tools import unknown_tool_message

# The reply to "hi", as the person saw it on the screen.
HELLO = '{\n  "name": "shell",\n  "arguments": {\n    "command": "echo \'Hello!\'"\n  }\n}'
HELLO_CALL = {"name": "shell", "arguments": {"command": "echo 'Hello!'"}}
READ_A = {"name": "read", "arguments": {"path": "a.txt"}}
LIST = {"name": "list", "arguments": {}}
MODEL = "qwen2.5-coder:7b-instruct-q4_K_M"
TEMPLATE_HINT = "use a model whose Ollama template supports tools"
READ_ANYWAY = (
    "The model wrote a tool call as text that Gear Fifth could not read, also after "
    "2 corrections, so nothing was run; another model, or a larger variant of this one, "
    "usually makes tool calls reliably."
)


def call_text(value) -> str:
    return json.dumps(value)


ACCEPTED = {
    "the reply to hi": (HELLO, [HELLO_CALL]),
    "white space around it": ("\n\n  " + call_text(READ_A) + "  \n", [READ_A]),
    "parameters for the arguments": (
        call_text({"name": "read", "parameters": {"path": "a.txt"}}),
        [READ_A],
    ),
    "the arguments as a JSON string": (
        call_text({"name": "read", "arguments": json.dumps({"path": "a.txt"})}),
        [READ_A],
    ),
    "the function wrapper": (call_text({"type": "function", "function": READ_A}), [READ_A]),
    "the function wrapper with parameters": (
        call_text(
            {"type": "function", "function": {"name": "read", "parameters": READ_A["arguments"]}}
        ),
        [READ_A],
    ),
    "a list of calls": (call_text([READ_A, LIST]), [READ_A, LIST]),
    "one fenced block": ("```json\n" + call_text(READ_A) + "\n```", [READ_A]),
    "one fenced block without a language": ("```\n" + HELLO + "\n```\n", [HELLO_CALL]),
    "one tilde block": ("~~~\n" + call_text(READ_A) + "\n~~~", [READ_A]),
    "an optional argument left null": (
        call_text({"name": "read", "arguments": {"path": "a.txt", "max_lines": None}}),
        [{"name": "read", "arguments": {"path": "a.txt", "max_lines": None}}],
    ),
}


@pytest.mark.parametrize(("reply", "calls"), ACCEPTED.values(), ids=ACCEPTED.keys())
def test_a_reply_that_is_only_a_call_written_as_json_is_read(reply, calls):
    found = read_calls(reply, TOOLS)
    assert found.format == "json" and found.calls == calls and found.text == ""
    assert unread_call(reply, TOOLS) is None


REFUSED = {
    "text before it": "Hello! " + HELLO,
    "text after it": HELLO + "\nThis prints a greeting.",
    "another key": call_text({**READ_A, "id": "c1"}),
    "another key in the wrapper": call_text({"type": "function", "function": READ_A, "id": "c1"}),
    "a wrapper that is not a function": call_text({"type": "tool", "function": READ_A}),
    "both arguments and parameters": call_text({**READ_A, "parameters": {"path": "a.txt"}}),
    "a tool that was not offered": call_text({"name": "bash", "arguments": {"command": "ls"}}),
    "an argument the tool does not have": call_text({"name": "read", "arguments": {"file": "a"}}),
    "a required argument missing": call_text({"name": "read", "arguments": {}}),
    "an argument of the wrong type": call_text({"name": "read", "arguments": {"path": 7}}),
    "arguments that are not an object": call_text({"name": "read", "arguments": ["a.txt"]}),
    "an argument string that is not JSON": call_text({"name": "read", "arguments": "path=a"}),
    "an argument string with more after it": call_text(
        {"name": "read", "arguments": '{"path": "a.txt"} and more'}
    ),
    "an empty list": "[]",
    "a list with something else in it": call_text([READ_A, "and then"]),
    "a fenced block followed by text": "```json\n" + call_text(READ_A) + "\n```\nThat reads it.",
    "a fenced block after text": "To read it:\n```json\n" + call_text(READ_A) + "\n```",
    "an example in a sentence": "Call it like " + call_text(READ_A) + " and wait.",
    "inline code": "`" + call_text(READ_A) + "`",
    "two fenced blocks": "```\n{}\n```\n```\n" + call_text(READ_A) + "\n```",
    "NaN in the arguments": '{"name": "read", "arguments": {"path": "a", "max_lines": NaN}}',
    "a trailing comma": '{"name": "read", "arguments": {"path": "a.txt",}}',
    "JSON data that is not a call": '{"name": "Ada", "age": 36}',
    "arguments over the size limit": call_text(
        {"name": "write", "arguments": {"path": "a", "content": "x" * MAX_TOOL_ARGUMENTS_BYTES}}
    ),
}


@pytest.mark.parametrize("reply", REFUSED.values(), ids=REFUSED.keys())
def test_anything_else_stays_text(reply):
    assert read_calls(reply, TOOLS) is None


def test_arguments_nested_too_deep_stay_text():
    deep = {"path": "a"}
    for _ in range(70):
        deep = {"nested": deep}
    tools = {"deep": {"type": "object", "properties": {"nested": {"type": "object"}}}}
    assert read_calls(call_text({"name": "deep", "arguments": deep}), tools) is None
    assert read_calls("[" * 100000, TOOLS) is None


def test_why_a_call_shaped_reply_was_not_read():
    before = unread_call("Hello! " + HELLO, TOOLS)
    assert before.reason.startswith("there was text before the call")
    assert before.call == HELLO_CALL
    assert unread_call(HELLO + "\nThis prints it.", TOOLS).reason.startswith(
        "the reply went on after the call"
    )
    assert unread_call(REFUSED["another key"], TOOLS).reason == (
        'it has keys other than "name" and "arguments": "id"'
    )
    assert unread_call(REFUSED["a tool that was not offered"], TOOLS).call == {
        "name": "bash",
        "arguments": {"command": "ls"},
    }
    assert unread_call(REFUSED["a trailing comma"], TOOLS).reason.startswith(
        "the call is not valid JSON: "
    )
    # Examples, quotes of data and plain answers are not shaped as calls.
    for name in (
        "a fenced block followed by text",
        "a fenced block after text",
        "an example in a sentence",
        "inline code",
        "JSON data that is not a call",
    ):
        assert unread_call(REFUSED[name], TOOLS) is None, name
    assert unread_call("Hello! How can I help?", TOOLS) is None
    assert unread_call("Calls go inside <tool_call> tags, one per call.", TOOLS) is None
    tagged = '<tool_call>\n{"name": "bash", "arguments": {}}\n</tool_call>'
    assert unread_call(tagged, TOOLS).call == {"name": "bash", "arguments": {}}
    assert unread_call(
        "I will look.\n" + tagged.replace("bash", "read") + "\nDone.", TOOLS
    ).reason == ("the reply went on after the call; send the call alone as the whole reply")
    assert unread_call(HELLO, {}) is None


# Corrections within a task


async def yes(cancel=None):
    return True


def feedback_of(lab) -> list[str]:
    return [kind["message"] for kind in lab.kinds("tdd_progress") if kind.get("reason")]


def test_a_call_that_does_not_read_is_explained_twice_then_the_person_is_told(tmp_path):
    bad = call_text({"name": "bash", "arguments": {"command": "echo hi"}})
    lab = Lab(tmp_path, [text(bad)] * 3)
    report = lab.run("hi")
    assert report["stop"] == "completed"
    requests = lab.provider.requests()
    assert len(requests) == 3
    offered = [spec["name"] for spec in requests[0]["tools"]]
    told = (
        "The tool call in your last reply was not run. "
        + unknown_tool_message("bash", offered)
        + ". "
        + CALL_HOWTO
    )
    assert feedback_of(lab) == [told, told]
    for request in requests[1:]:
        assert request["messages"][-1] == {
            "role": "user",
            "content": [{"type": "text", "text": told}],
        }
        assert request["messages"][-2]["content"] == [{"type": "text", "text": bad}]
    # The server reports nothing about tools here, so its own setting is named.
    assert lab.warnings() == [NOT_RUN + " To fix this, " + GENERIC_TOOL_HINT + "."]
    assert not lab.kinds("tool_call_requested")
    # A resumed session rebuilds the same conversation, corrections included.
    rebuilt = Conversation.from_events(load(lab.session.path)["events"])
    assert rebuilt.messages == lab.agent.conversation.messages


def test_the_last_line_does_not_blame_the_template_when_the_server_reports_tools(tmp_path):
    bad = call_text({"name": "read", "arguments": {"file": "a.txt"}})
    lab = Lab(tmp_path, [text(bad)] * 3)
    lab.provider.reports_tools = yes
    lab.run("read a.txt")
    told = (
        "The tool call in your last reply was not run. "
        'Unknown argument "file" and missing required argument "path". '
        "Arguments for read: path (required), start_line, max_lines. " + CALL_HOWTO
    )
    assert feedback_of(lab) == [told, told]
    assert lab.warnings() == [READ_ANYWAY]
    assert "template" not in READ_ANYWAY


def test_a_corrected_call_runs(tmp_path):
    lab = Lab(
        tmp_path,
        [text("Sure!\n" + call_text(READ_A)), text(call_text(READ_A)), text("It says alpha.")],
    )
    (lab.workspace / "a.txt").write_text("alpha")
    report = lab.run("what is in a.txt?")
    assert report["stop"] == "completed" and report["final_text"] == "It says alpha."
    assert feedback_of(lab) == [
        "The tool call in your last reply was not run. There was text before the call; "
        "send the call alone as the whole reply. " + CALL_HOWTO
    ]
    finished = lab.kinds("tool_finished")
    assert (
        finished[0]["result"]["status"] == "success" and "alpha" in finished[0]["result"]["output"]
    )
    assert lab.warnings() == [NOTICE]
    assert lab.kinds("assistant_message")[1]["recovered_from"] == {"format": "json", "from": "text"}


def test_corrections_are_counted_per_task(tmp_path):
    bad = call_text({"name": "bash", "arguments": {}})
    lab = Lab(tmp_path, [text(bad)] * 6)
    lab.provider.reports_tools = yes
    try:
        for prompt in ("one", "two"):
            assert asyncio.run(lab.agent.run_task(prompt))["stop"] == "completed"
    finally:
        lab.agent.close()
    assert len(feedback_of(lab)) == 4 and lab.warnings() == [READ_ANYWAY, READ_ANYWAY]


def test_a_quoted_call_and_an_example_get_no_correction(tmp_path):
    lab = Lab(
        tmp_path,
        [text(call_text({"name": "read", "arguments": {"path": "notes.md"}})), text(HELLO)],
    )
    (lab.workspace / "notes.md").write_text("Example reply:\n" + HELLO + "\n")
    lab.run("what do the notes say?")
    assert [kind["call"]["name"] for kind in lab.kinds("tool_call_requested")] == ["read"]
    assert not lab.asked and not feedback_of(lab)
    lab = Lab(tmp_path / "example", [text(REFUSED["a fenced block after text"])])
    lab.run("how is a call written?")
    assert not feedback_of(lab) and not lab.kinds("tool_call_requested")


def test_with_text_calls_off_nothing_is_read_or_corrected(tmp_path):
    lab = Lab(tmp_path, [text(HELLO)], text_tool_calls={"enabled": False})
    lab.run("hi")
    assert not lab.kinds("tool_call_requested") and not feedback_of(lab)
    assert lab.warnings()[0].startswith(NOT_RUN)


def test_the_person_sees_one_line_for_a_correction():
    output = io.StringIO()
    Presenter(output=output).event(
        {
            "type": "tdd_progress",
            "message": "For the model.",
            "model_feedback": True,
            "reason": "text_call",
        }
    )
    assert output.getvalue() == (
        "  Gear Fifth could not read the model's tool call; it told the model what was wrong "
        "and asked again.\n"
    )


# What a model is told


# The system prompt of each mode, for workspace "/w" and one line of project
# instructions. Hosted models must keep getting exactly this. (Its second line no
# longer names a product as an example of a connection's branding.)
PINNED = {
    "plan": "8a51c227747708b4e470c361a8cba70d0d3d210c52eb0d96aaf759b8038c5397",
    "build": "fe56f0352e8dbd5a2e1162cad41a0a54e399eae5f0a6a94e0a10923a5c697117",
    "tdd": "536015ce7b9173a38d67615189442606fbc87965b932774fbd2e8fa894ebb19f",
    "docs": "ada998535fcaefd5aa9eb57c9e0f346a67d9cf91048936b964cb46491271d399",
}


def test_hosted_models_get_the_same_prompt_and_local_ones_one_sentence_more(tmp_path):
    assert set(PINNED) == set(MODES)
    # The model is told that a connection's branding is not this app, naming no product.
    assert (
        "Provider or gateway branding describes the model connection, not this app. "
        in system_prompt("build", "/w")
    )
    for mode, digest in PINNED.items():
        hosted = system_prompt(mode, "/w", "Use tabs.")
        assert hashlib.sha256(hosted.encode()).hexdigest() == digest, mode
        local = system_prompt(mode, "/w", "Use tabs.", local=True)
        assert local.replace(LOCAL_RULE, "", 1) == hosted and local.count(LOCAL_RULE) == 1
    for preset in (
        "openai",
        "anthropic",
        "openrouter",
        "groq",
        None,
        "ollama",
        "llamacpp",
        "lmstudio",
        "vllm",
        "sglang",
        "mlx",
    ):
        local = preset is not None and PRESETS[preset].local
        lab = Lab(tmp_path / str(preset), [text("Hello!")])
        lab.provider.options = ModelOptions(preset=preset)
        lab.run("hi")
        system = lab.provider.requests()[0]["system"]
        # On Ask, the model is told that its commands run after the user approves each.
        ask = approval_rule("remember", {"kind": "host"})
        assert system == system_prompt("build", lab.workspace, local=local, approval=ask), preset


def test_a_session_whose_commands_have_no_network_is_told_so_in_one_sentence(tmp_path):
    """In a sandbox without network the model is told what to do when a command needs it,
    instead of working around a missing package; other sessions get the prompt as before."""
    way = "Switch to Ask or Auto (Shift-Tab, /ask or /auto) to run it on this computer."
    rule = offline_rule(way)
    assert rule.count(". ") == 0 and "Shift-Tab, /ask or /auto" in rule and rule.startswith("- ")
    for mode in MODES:
        hosted = system_prompt(mode, "/w", "Use tabs.")
        offline = system_prompt(mode, "/w", "Use tabs.", offline=way)
        assert offline.replace(rule, "", 1) == hosted and offline.count(rule) == 1, mode
    # The instructions follow the session's isolation; no command runs here, so the
    # sandbox itself is not needed and this holds where it cannot run.
    for network, told in ((False, True), (True, False), (None, False)):
        lab = Lab(tmp_path / str(network), [text("Hello!")])
        if network is not None:
            isolation = {"kind": "os", "fs": "workspace_write", "network": network}
            lab.agent.policy.enforcement = {"backend": "bubblewrap", **isolation}
        lab.run("hi")
        system = lab.provider.requests()[0]["system"]
        assert ("Commands run in a sandbox with no network" in system) is told, system


# Every local route, through the real adapters


def ollama_config(home, url, *, api="ollama", approval=None):
    (home / ".gearfifth").mkdir(parents=True, exist_ok=True)
    (home / ".gearfifth/config.toml").write_text(
        f'model = "ollama/{MODEL}"\n'
        + (f'approval = "{approval}"\n' if approval else "")
        + (
            f'[isolation]\nkind = "os"\nbackend = "{default_backend()}"\n'
            'fs = "workspace_write"\nnetwork = false\n'
            if approval == "auto"
            else ""
        )
        + f'[providers.ollama]\napi = "{api}"\nendpoint = "{url}/v1"\n'
    )


async def run_hi(tmp_path, routes, config, approve=True):
    home, workspace = tmp_path / "home", tmp_path / "work"
    workspace.mkdir(exist_ok=True)
    asked = []

    async def approver(request):
        asked.append(request["action"]["summary"])
        return {"decision": "approve" if approve else "reject", "scope": "once"}

    async with ModelServer(routes) as server:
        config(home, server.url)
        settings = load_config(workspace, home=home)
        runtime = await open_runtime(settings, workspace, home=home, approver=approver)
        try:
            report = await runtime.send("hi")
            events = [event["kind"] for event in runtime.session.events]
        finally:
            await runtime.close()
    return report, events, asked, server


def warnings(events):
    return [kind["message"] for kind in events if kind["type"] == "warning"]


def greeting_then_answer(thinking=""):
    def respond(kept, _body):
        if any(item["role"] == "tool" for item in kept):
            return {"text": "Hello! How can I help?"}
        return {"text": HELLO, "thinking": thinking}

    return respond


@pytest.mark.parametrize("thinking", ["", "The user says hi. I will greet them."])
async def test_on_ollamas_own_route_the_reply_to_hi_is_read_and_asked_about(tmp_path, thinking):
    imitation = OllamaImitation(greeting_then_answer(thinking), model=MODEL)
    report, events, asked, server = await run_hi(tmp_path, imitation.routes(), ollama_config)
    assert asked == ["Run: echo 'Hello!'"]
    finished = [kind["result"] for kind in events if kind["type"] == "tool_finished"]
    assert finished[0]["status"] == "success" and "Hello!" in finished[0]["output"]
    assert report["stop"] == "completed" and report["final_text"] == "Hello! How can I help?"
    assert warnings(events) == [NOTICE]
    chats = [seen.body for seen in server.requests if seen.path == "/api/chat"]
    # The call goes back as a call, and the model on this computer got the local rule.
    assert chats[1]["messages"][-2]["tool_calls"][0]["function"]["name"] == "shell"
    assert LOCAL_RULE in chats[0]["messages"][0]["content"]


async def test_declined_the_greeting_command_does_not_run(tmp_path):
    imitation = OllamaImitation(greeting_then_answer(), model=MODEL)
    report, events, asked, _ = await run_hi(
        tmp_path, imitation.routes(), ollama_config, approve=False
    )
    assert asked == ["Run: echo 'Hello!'"]
    assert not [kind for kind in events if kind["type"] == "tool_started"]


def sandbox_unavailable(workspace) -> str | None:
    if default_backend() is None:
        return "this platform has no OS isolation backend"
    executor = None
    try:
        executor = Executor(
            workspace,
            {"kind": "os", "backend": default_backend(), "fs": "workspace_write", "network": False},
        )
        asyncio.run(executor.probe())
    except GearFifthError as error:
        return error.message
    finally:
        if executor is not None:
            executor.close()
    return None


def test_under_auto_the_greeting_command_runs_in_the_sandbox_without_a_question(tmp_path):
    (tmp_path / "probe").mkdir()
    reason = sandbox_unavailable(tmp_path / "probe")
    if reason is not None:
        pytest.skip(f"OS command isolation is unavailable here: {reason}")
    imitation = OllamaImitation(greeting_then_answer(), model=MODEL)

    def config(home, url):
        ollama_config(home, url, approval="auto")

    report, events, asked, _ = asyncio.run(run_hi(tmp_path, imitation.routes(), config))
    assert asked == []
    started = [kind for kind in events if kind["type"] == "tool_started"]
    assert started and started[0]["tool"] == "shell"
    # The session runs its commands in the OS sandbox, as its journal records.
    recorded = [kind["enforcement"] for kind in events if "enforcement" in kind]
    assert recorded and recorded[-1]["kind"] == "os" and recorded[-1]["network"] is False
    finished = [kind["result"] for kind in events if kind["type"] == "tool_finished"]
    assert finished[0]["status"] == "success" and "Hello!" in finished[0]["output"]


async def test_ollama_whole_reply_is_read_too(tmp_path):
    calls = []

    def chat(seen):
        calls.append(seen.body)
        if any(item["role"] == "tool" for item in seen.body["messages"]):
            content = "Hello! How can I help?"
        else:
            content = HELLO
        return 200, {
            "model": MODEL,
            "message": {"role": "assistant", "content": content},
            "done": True,
            "done_reason": "stop",
        }

    imitation = OllamaImitation(greeting_then_answer(), model=MODEL)
    routes = {**imitation.routes(), ("POST", "/api/chat"): chat}
    report, events, asked, _ = await run_hi(tmp_path, routes, ollama_config)
    assert asked == ["Run: echo 'Hello!'"] and report["final_text"] == "Hello! How can I help?"


@pytest.mark.parametrize(
    ("capabilities", "line"), [(["completion", "tools"], READ_ANYWAY), (["completion"], None)]
)
async def test_the_last_line_follows_what_ollama_reports_for_the_model(
    tmp_path, capabilities, line
):
    bad = call_text({"name": "bash", "arguments": {"command": "echo hi"}})
    imitation = OllamaImitation(
        lambda kept, body: {"text": bad}, model=MODEL, capabilities=capabilities
    )
    report, events, asked, server = await run_hi(tmp_path, imitation.routes(), ollama_config)
    assert len([seen for seen in server.requests if seen.path == "/api/chat"]) == 3
    assert len([kind for kind in events if kind.get("reason") == "text_call"]) == 2
    if line is None:
        assert warnings(events) == [NOT_RUN + " To fix this, " + PRESETS["ollama"].tool_hint + "."]
    else:
        assert warnings(events) == [line] and TEMPLATE_HINT not in line


async def test_ollamas_openai_route_asks_ollama_about_tools_only_for_the_last_line(tmp_path):
    bad = call_text({"name": "bash", "arguments": {"command": "echo hi"}})
    imitation = OllamaImitation(lambda kept, body: {"text": bad}, model=MODEL)

    def config(home, url):
        ollama_config(home, url, api="chat")

    report, events, asked, server = await run_hi(tmp_path, imitation.routes(), config)
    # The other line is the imitation's 4,096-token window on this route.
    assert warnings(events)[-1] == READ_ANYWAY and len(warnings(events)) == 2
    assert [seen.path for seen in server.requests].count("/api/show") == 1


def chat_chunks(content):
    return [
        {"choices": [{"delta": {"content": content[:25]}}]},
        {"choices": [{"delta": {"content": content[25:]}}]},
        {"choices": [{"delta": {}, "finish_reason": "stop"}]},
        {"choices": [], "usage": {"prompt_tokens": 50, "completion_tokens": 9}},
    ]


def chat_whole(content):
    return {
        "object": "chat.completion",
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": content},
                "finish_reason": "stop",
            }
        ],
        "usage": {"prompt_tokens": 50, "completion_tokens": 9},
    }


@pytest.mark.parametrize("preset", ["llamacpp", "lmstudio", "vllm"])
@pytest.mark.parametrize("shape", [chat_chunks, chat_whole], ids=["streamed", "whole"])
async def test_on_openai_compatible_local_routes_the_reply_to_hi_is_read(tmp_path, preset, shape):
    bodies = []

    def chat(seen):
        bodies.append(seen.body)
        done = any(item["role"] == "tool" for item in seen.body["messages"])
        return 200, shape("Hello! How can I help?" if done else HELLO)

    def config(home, url):
        (home / ".gearfifth").mkdir(parents=True, exist_ok=True)
        (home / ".gearfifth/config.toml").write_text(
            f'model = "{preset}/m"\n[providers.{preset}]\nendpoint = "{url}/v1"\n'
        )

    report, events, asked, _ = await run_hi(
        tmp_path, {("POST", "/v1/chat/completions"): chat}, config
    )
    assert asked == ["Run: echo 'Hello!'"]
    assert report["stop"] == "completed" and report["final_text"] == "Hello! How can I help?"
    assert warnings(events) == [NOTICE]
    assert LOCAL_RULE in bodies[0]["messages"][0]["content"]
    assistant = next(m for m in bodies[1]["messages"] if m["role"] == "assistant")
    assert assistant["tool_calls"][0]["function"]["name"] == "shell"


def test_a_call_read_from_json_that_raises_fails_only_that_call(tmp_path, monkeypatch):
    """A call recovered from a bare JSON reply runs through the same place as any
    call: an unexpected error in its tool fails that call, and the task goes on."""
    lab = Lab(tmp_path, [text(call_text(READ_A)), text("The read failed.")])
    (lab.workspace / "a.txt").write_text("alpha")

    async def broken(*args, **kwargs):
        raise RuntimeError("a fault inside the tool")

    monkeypatch.setattr(lab.agent.tools, "execute", broken)
    report = lab.run("what is in a.txt?")
    assert report["stop"] == "completed" and report["final_text"] == "The read failed."
    (finished,) = lab.kinds("tool_finished")
    assert finished["result"]["status"] == "failed"
    assert lab.kinds("assistant_message")[0]["recovered_from"] == {"format": "json", "from": "text"}


TOOL_REPORTS = [
    (
        "llamacpp",
        ("GET", "/props"),
        {"chat_template_caps": {"supports_tools": True, "supports_tool_calls": True}},
        True,
    ),
    (
        "llamacpp",
        ("GET", "/props"),
        {"chat_template_caps": {"supports_tools": False, "supports_tool_calls": True}},
        False,
    ),
    ("llamacpp", ("GET", "/props"), {"default_generation_settings": {"n_ctx": 4096}}, None),
    (
        "lmstudio",
        ("GET", "/api/v1/models"),
        {"models": [{"key": "m", "capabilities": {"trained_for_tool_use": True}}]},
        True,
    ),
    (
        "lmstudio",
        ("GET", "/api/v1/models"),
        {"models": [{"key": "m", "capabilities": {"trained_for_tool_use": False}}]},
        False,
    ),
    (
        "lmstudio",
        ("GET", "/api/v1/models"),
        {"models": [{"key": "other", "capabilities": {"trained_for_tool_use": True}}]},
        None,
    ),
    ("vllm", ("GET", "/v1/models"), {"data": [{"id": "m"}]}, None),
]


@pytest.mark.parametrize(("preset", "route", "body", "expected"), TOOL_REPORTS)
async def test_llamacpp_and_lm_studio_say_whether_a_model_makes_tool_calls(
    tmp_path, preset, route, body, expected
):
    bad = call_text({"name": "bash", "arguments": {"command": "echo hi"}})

    def chat(seen):
        return 200, [
            {"choices": [{"delta": {"content": bad}}]},
            {"choices": [{"delta": {}, "finish_reason": "stop"}]},
        ]

    def config(home, url):
        (home / ".gearfifth").mkdir(parents=True, exist_ok=True)
        (home / ".gearfifth/config.toml").write_text(
            f'model = "{preset}/m"\n[providers.{preset}]\nendpoint = "{url}/v1"\n'
        )

    routes = {("POST", "/v1/chat/completions"): chat, route: lambda seen: (200, body)}
    report, events, asked, server = await run_hi(tmp_path, routes, config)
    line = [message for message in warnings(events) if message.startswith("The model wrote")]
    if expected:
        assert line == [READ_ANYWAY]
    else:
        assert line == [NOT_RUN + " To fix this, " + PRESETS[preset].tool_hint + "."]
