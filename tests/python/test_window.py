"""The window guarantee: the window is known before the first task, a small one is
said with its fix, and the conversation is summarized before a request would not
fit, between tool rounds as well as at the start of a task.

End-to-end cases run Gear Fifth against the loopback imitation of Ollama, which
drops the oldest messages over the window as the real one does, so a test can
show whether the user's task is still in view.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest
from loopback_models import ModelServer, OllamaImitation, chat_chunks, llamacpp_router, reply

from gearfifth.config import default_config, load_config
from gearfifth.core import Agent
from gearfifth.presentation import window_line
from gearfifth.protocol import GearFifthError
from gearfifth.providers.common import ModelOptions
from gearfifth.providers.openai import OpenAiCompatProvider
from gearfifth.providers.window import small_window_notice
from gearfifth.runtime import open_runtime
from gearfifth.session import Session
from gearfifth.tools import ToolRegistry

MARKER = "TASK-7Q"
PATHS = [f"part{number}.txt" for number in range(1, 5)]
SUMMARY_ASK = "Write a summary of this session"


def reading_model(*, think: bool = False):
    """Reads each part while the task is in view, then answers; says when it lost it."""
    state = {"next": 0}

    def respond(kept, _body):
        last = kept[-1].get("content") or ""
        if SUMMARY_ASK in last:
            return {"text": "Read some parts; read the remaining parts, then answer."}
        if MARKER not in json.dumps(kept):
            return {"text": "LOST: the task is not in view."}
        if state["next"] < len(PATHS):
            path = PATHS[state["next"]]
            state["next"] += 1
            return {
                "calls": [("read", {"path": path})],
                **({"thinking": f"next {path}"} if think else {}),
            }
        return {"text": f"DONE {MARKER}", **({"thinking": "all read"} if think else {})}

    return respond


def folders(tmp_path: Path) -> tuple[Path, Path]:
    home, workspace = tmp_path / "home", tmp_path / "work"
    (home / ".gearfifth").mkdir(parents=True)
    workspace.mkdir()
    for path in PATHS:
        lines = [f"{path} line {number}: " + "words of the part " * 3 for number in range(100)]
        (workspace / path).write_text("\n".join(lines) + "\n")
    return home, workspace


async def run_task(tmp_path: Path, imitation: OllamaImitation, table: str, extra: str = ""):
    home, workspace = folders(tmp_path)
    async with ModelServer(imitation.routes()) as server:
        (home / ".gearfifth/config.toml").write_text(
            f'model = "ollama/m"\n{extra}[providers.ollama]\nendpoint = "{server.url}/v1"\n' + table
        )
        runtime = await open_runtime(load_config(workspace, home=home), workspace, home=home)
        try:
            report = await runtime.send(f"Read {', '.join(PATHS)} and report. {MARKER}")
            status = runtime.agent.window_status()
            events = [event["kind"] for event in runtime.session.events]
        finally:
            await runtime.close()
    return report, status, events, server


def warnings(events: list[dict]) -> list[str]:
    return [kind["message"] for kind in events if kind["type"] == "warning"]


def task_requests(imitation: OllamaImitation) -> list[list[dict]]:
    """What the model saw in each request of the task, leaving out summary requests."""
    return [kept for kept in imitation.kept if SUMMARY_ASK not in (kept[-1].get("content") or "")]


# ------------------------------------------------------- end to end, Ollama


async def test_without_summaries_ollamas_default_window_loses_the_task(tmp_path):
    """Today's route with the new behaviour turned off: the task falls out of view."""
    imitation = OllamaImitation(reading_model())
    report, _, events, _ = await run_task(
        tmp_path, imitation, "", extra="[limits]\ncompact_within_task = false\n"
    )
    assert report["final_text"].startswith("LOST")
    assert imitation.truncated >= 1 and imitation.loaded == 4096
    assert not any(kind["type"] == "conversation_compacted" for kind in events)
    # The window was read after the first reply and said, with Ollama's fix.
    (notice,) = warnings(events)
    assert notice.startswith("ollama/m runs with a 4,096-token context window;")
    assert notice.endswith(
        "To fix it, start Ollama with OLLAMA_CONTEXT_LENGTH=32768 ollama serve, or raise the "
        "context length in the Ollama app's settings."
    )


async def test_summaries_between_tool_rounds_keep_the_task_at_the_default_window(tmp_path):
    imitation = OllamaImitation(reading_model())
    report, status, events, _ = await run_task(tmp_path, imitation, "")
    assert report["final_text"] == f"DONE {MARKER}"
    assert sum(kind["type"] == "conversation_compacted" for kind in events) >= 1
    # Every request the task sent after a summary had the user's request in view.
    assert all(MARKER in json.dumps(kept) for kept in task_requests(imitation))
    assert status["window"] == 4096 and status["reported"] == 4096


async def test_ollamas_own_route_sets_the_window_so_nothing_is_cut(tmp_path):
    imitation = OllamaImitation(reading_model(), trained=131072)
    report, status, events, server = await run_task(tmp_path, imitation, 'api = "ollama"\n')
    assert report["final_text"] == f"DONE {MARKER}"
    assert "POST /v1/chat/completions" not in server.paths()
    # The same window on every request: one load, nothing dropped, no summary needed.
    assert imitation.options == [{"num_ctx": 32768}] * (len(PATHS) + 1)
    assert imitation.loads == 1 and imitation.truncated == 0
    assert not any(kind["type"] == "conversation_compacted" for kind in events)
    assert warnings(events) == []
    assert report["context_window"] == 32768
    assert window_line(status) == (
        "context window: 32,768 tokens · Gear Fifth asked Ollama for 32,768, and Ollama "
        "reports 32,768"
    )


async def test_a_small_trained_window_is_said_and_summaries_keep_the_task_inside_it(tmp_path):
    imitation = OllamaImitation(reading_model(), trained=8192)
    report, status, events, _ = await run_task(tmp_path, imitation, 'api = "ollama"\n')
    assert report["final_text"] == f"DONE {MARKER}"
    assert imitation.options[0] == {"num_ctx": 8192}
    # Gear Fifth summarized before Ollama had to cut anything, and between tool rounds.
    assert imitation.truncated == 0
    kinds = [kind["type"] for kind in events]
    first = kinds.index("conversation_compacted")
    assert "tool_finished" in kinds[:first] and "turn_ended" in kinds[first:]
    assert all(MARKER in json.dumps(kept) for kept in task_requests(imitation))
    (notice,) = warnings(events)
    assert kinds.index("warning") < kinds.index("user_message")  # said before the task
    assert notice.endswith(
        "The model was trained for only 8,192 tokens; choose one with a larger window."
    )
    assert window_line(status).endswith("below 16,000, so the conversation is summarized often")


async def test_reasoning_of_the_current_turn_goes_back_and_each_request_only_grows(tmp_path):
    imitation = OllamaImitation(reading_model(think=True), trained=131072)
    home, workspace = folders(tmp_path)
    async with ModelServer(imitation.routes()) as server:
        (home / ".gearfifth/config.toml").write_text(
            f'model = "ollama/m"\n[providers.ollama]\napi = "ollama"\n'
            f'endpoint = "{server.url}/v1"\n'
        )
        runtime = await open_runtime(load_config(workspace, home=home), workspace, home=home)
        try:
            await runtime.send(f"Read {', '.join(PATHS)} and report. {MARKER}")
            await runtime.send(f"Thanks. Once more: {MARKER}")
        finally:
            await runtime.close()
        bodies = [seen.body["messages"] for seen in server.requests if seen.path == "/api/chat"]
    first_task, second = bodies[: len(PATHS) + 1], bodies[len(PATHS) + 1]
    for before, after in zip(first_task, first_task[1:]):
        assert after[: len(before)] == before  # appended to, never changed
    sent = [item for item in first_task[-1] if item["role"] == "assistant"]
    assert [item["thinking"] for item in sent] == [f"next {path}" for path in PATHS]
    # After the next user message, earlier reasoning is no longer sent.
    assert not any("thinking" in item for item in second if item["role"] == "assistant")


async def test_replay_reasoning_false_sends_no_reasoning_back(tmp_path):
    imitation = OllamaImitation(reading_model(think=True), trained=131072)
    report, _, _, server = await run_task(
        tmp_path,
        imitation,
        'api = "ollama"\n[providers.ollama.models.m]\nreplay_reasoning = false\n',
    )
    assert report["final_text"] == f"DONE {MARKER}"
    bodies = [seen.body["messages"] for seen in server.requests if seen.path == "/api/chat"]
    assert not any("thinking" in item for body in bodies for item in body)


# -------------------------------------------- other local runtimes' windows


@pytest.mark.parametrize(
    ("preset", "route", "answer", "fix"),
    [
        (
            "llamacpp",
            ("GET", "/props"),
            {"default_generation_settings": {"n_ctx": 4096}},
            "To fix it, start llama-server with -c 32768.",
        ),
        (
            "lmstudio",
            ("GET", "/api/v1/models"),
            {
                "models": [
                    {"key": "other", "loaded_instances": [{"config": {"context_length": 99}}]},
                    {"key": "m", "loaded_instances": [{"config": {"context_length": 4096}}]},
                ]
            },
            "To fix it, load the model in LM Studio again with a context length of 32768.",
        ),
        (
            "vllm",
            ("GET", "/v1/models"),
            {"data": [{"id": "m", "max_model_len": 4096}]},
            "To fix it, start vLLM with --max-model-len 32768.",
        ),
        (
            "sglang",
            ("GET", "/v1/models"),
            {"data": [{"id": "m", "max_model_len": 4096}]},
            "To fix it, start SGLang with --context-length 32768.",
        ),
    ],
)
async def test_local_runtimes_report_their_window_before_the_first_task(preset, route, answer, fix):
    async with ModelServer({route: reply(200, answer)}) as server:
        provider = OpenAiCompatProvider(
            preset, server.url + "/v1", "k", "m", options=ModelOptions(preset=preset)
        )
        await provider.prepare()
        await provider.prepare()  # once
        assert server.paths() == [f"{route[0]} {route[1]}"]
        assert server.requests[0].headers["authorization"] == "Bearer k"
    assert provider.capabilities()["context_window"] == 4096
    assert provider.window_notice().endswith(fix)
    status = provider.window_status()
    assert window_line(status).startswith("context window: 4,096 tokens, as ")


async def test_llamacpp_in_router_mode_reports_each_models_own_window():
    # llama-server without -m serves several models; its own /props has no window, and
    # /props?model=ID (URL-encoded) is that model's instance's (tools/server/README.md:
    # "GET endpoints: The router uses the model query parameter"). autoload=false never
    # loads a model only to read its window.
    statuses = {"org/m:Q4": "unloaded", "other": "loaded"}
    routes = llamacpp_router(statuses, {"org/m:Q4": 32768, "other": 2048})
    routes[("POST", "/v1/chat/completions")] = reply(200, chat_chunks(text="Hi."))
    async with ModelServer(routes) as server:
        provider = OpenAiCompatProvider(
            "llamacpp",
            server.url + "/v1",
            None,
            "org/m:Q4",
            options=ModelOptions(preset="llamacpp"),
        )
        await provider.prepare()
        assert server.paths() == ["GET /props", "GET /props"]
        assert server.requests[1].query == "model=org%2Fm%3AQ4&autoload=false"
        # Not loaded yet: unknown, and /status says why in plain words.
        assert "context_window" not in provider.capabilities()
        assert window_line(provider.window_status()) == (
            "context window: not known yet; llama.cpp server in router mode reports a "
            "model's window once it has loaded it, and Gear Fifth reads it when the first "
            "reply starts"
        )
        # The first reply loads the model; then its own window is read.
        statuses["org/m:Q4"] = "loaded"
        events = [
            event
            async for event in provider.stream(
                {
                    "model": "org/m:Q4",
                    "system": "",
                    "messages": [{"role": "user", "content": [{"type": "text", "text": "hi"}]}],
                }
            )
        ]
        assert any(event["type"] == "text_delta" for event in events)
    assert provider.capabilities()["context_window"] == 32768
    assert window_line(provider.window_status()) == (
        "context window: 32,768 tokens, as llama.cpp server reports"
    )


async def test_a_declared_window_or_an_unknown_server_is_not_asked():
    async with ModelServer({}) as server:
        declared = OpenAiCompatProvider(
            "llamacpp",
            server.url + "/v1",
            None,
            "m",
            options=ModelOptions(preset="llamacpp", context_window=8192),
        )
        await declared.prepare()
        unknown = OpenAiCompatProvider("local", server.url + "/v1", None, "m")
        await unknown.prepare()
        assert server.paths() == []
    assert declared.window_notice().endswith(
        "To fix it, start llama-server with -c 32768, then set context_window = 32768 for "
        "this model."
    )
    assert window_line(declared.window_status()).startswith(
        "context window: 8,192 tokens (context_window in your configuration)"
    )
    assert unknown.window_notice() is None
    assert window_line(unknown.window_status()).startswith("context window: unknown;")


async def test_a_server_that_does_not_answer_the_probe_stays_unknown():
    async with ModelServer({("GET", "/props"): reply(500, {"error": "busy"})}) as server:
        provider = OpenAiCompatProvider(
            "llamacpp", server.url + "/v1", None, "m", options=ModelOptions(preset="llamacpp")
        )
        await provider.prepare()
    assert "context_window" not in provider.capabilities()
    assert provider.window_notice() is None


def test_the_notice_is_one_line_only_below_sixteen_thousand():
    assert small_window_notice({"window": 16000, "runtime": "ollama"}) is None
    assert small_window_notice({"window": None}) is None
    line = small_window_notice({"window": 12000, "runtime": "mlx", "label": "mlx/m"})
    assert "\n" not in line and line.startswith("mlx/m runs with a 12,000-token context window;")
    assert line.endswith("To fix it, run the server with a 32768-token window.")


def test_status_says_when_the_window_is_not_read_yet_and_how_much_is_on_the_gpu():
    assert window_line({"runtime": "ollama", "read": False}) == (
        "context window: not read yet; Gear Fifth asks Ollama before the first task"
    )
    line = window_line(
        {
            "window": 32768,
            "requested": 32768,
            "reported": None,
            "memory": (3, 4),
            "runtime": "ollama",
        }
    )
    assert line == (
        "context window: 32,768 tokens · Gear Fifth asked Ollama for 32,768; Ollama reports "
        "the window it loaded after the first reply · 75% in GPU memory, so replies are slower"
    )


# ------------------------------------------------ sizing between tool rounds


class SizedModel:
    """A model with a known window that reports native counts, scripted per request."""

    def __init__(self, window: int, replies: list):
        self.window, self.replies, self.requests = window, list(replies), []

    def info(self):
        return {"provider": "scripted", "model": "sized"}

    def capabilities(self):
        return {"tool_calls": True, "streaming": True, "context_window": self.window}

    async def stream(self, request, cancel=None):
        self.requests.append(request)
        answer = self.replies.pop(0)
        events = answer(request) if callable(answer) else answer
        for event in events:
            yield event


def usage(tokens: int) -> dict:
    return {"type": "usage", "usage": {"input_tokens": tokens, "output_tokens": 10}}


def read_call(number: int) -> list[dict]:
    return [
        usage(1000 * number),
        {
            "type": "tool_call",
            "call": {"id": f"c{number}", "name": "read", "arguments": {"path": "big.txt"}},
        },
        {"type": "done", "stop": {"kind": "tool_use"}},
    ]


def text(value: str, tokens: int = 500) -> list[dict]:
    return [
        usage(tokens),
        {"type": "text_delta", "text": value},
        {"type": "done", "stop": {"kind": "end_turn"}},
    ]


def sized_agent(tmp_path: Path, model: SizedModel, limits: dict | None = None) -> Agent:
    workspace = tmp_path / "work"
    workspace.mkdir()
    (workspace / "big.txt").write_text(("x" * 79 + "\n") * 150)  # 12,000 bytes
    home = tmp_path / "home"
    home.mkdir()
    config = default_config()
    config.update(mode="build", home=str(home))
    config["limits"].update(limits or {})
    session = Session(home / "sessions")
    return Agent(
        config, workspace, model, ToolRegistry(workspace, config), session, None, lambda r: True
    )


def summaries(agent: Agent) -> list[dict]:
    return [
        e["kind"] for e in agent.session.events if e["kind"]["type"] == "conversation_compacted"
    ]


def test_a_summary_runs_between_tool_rounds_when_the_next_request_would_not_fit(tmp_path):
    # A 9,000-token window: the 12,000-byte read after a 6,000-token request does not fit.
    model = SizedModel(9000, [read_call(6), text("summary of the reads"), text("done")])
    agent = sized_agent(tmp_path, model)
    report = asyncio.run(agent.run_task("check big.txt"))
    assert report["stop"] == "completed" and report["final_text"] == "done"
    (summary,) = summaries(agent)
    assert summary["by"] == "system"
    # The summary request is the existing one, and the task then continued from it.
    assert SUMMARY_ASK in json.dumps(model.requests[1]["messages"][-1])
    assert "check big.txt" in json.dumps(model.requests[2]["messages"])
    # The session says so in one line (found in a live run: nothing was shown).
    import io

    from gearfifth.presentation import MID_TASK_SUMMARY, Presenter

    output = io.StringIO()
    presenter = Presenter(output=output)
    for event in agent.session.events:
        presenter.event(event)
    assert output.getvalue().count(MID_TASK_SUMMARY) == 1
    # ACP editors and the VS Code panel say it too, in the same words.
    from gearfifth.acp_content import EventAdapter

    adapter = EventAdapter()
    updates = [update for event in agent.session.events for update in adapter.updates(event)]
    said = [u["content"]["text"] for u in updates if u["sessionUpdate"] == "agent_message_chunk"]
    assert said.count(f"Gear Fifth: {MID_TASK_SUMMARY}") == 1
    panel = Path(__file__).resolve().parents[2] / "editors/vscode/media/app.js"
    assert json.dumps(MID_TASK_SUMMARY) in panel.read_text()


def test_no_summary_when_the_next_request_fits(tmp_path):
    model = SizedModel(200_000, [read_call(6), text("done")])
    agent = sized_agent(tmp_path, model)
    assert asyncio.run(agent.run_task("check big.txt"))["final_text"] == "done"
    assert summaries(agent) == [] and len(model.requests) == 2


def test_compact_within_task_false_turns_the_summary_off(tmp_path):
    model = SizedModel(9000, [read_call(6), text("done")])
    agent = sized_agent(tmp_path, model, {"compact_within_task": False})
    assert asyncio.run(agent.run_task("check big.txt"))["final_text"] == "done"
    assert summaries(agent) == [] and len(model.requests) == 2


def test_a_failed_summary_is_not_tried_again_in_the_task(tmp_path):
    refused = [usage(100), {"type": "done", "stop": {"kind": "end_turn"}}]  # no text
    model = SizedModel(9000, [read_call(6), refused, read_call(7), text("done")])
    agent = sized_agent(tmp_path, model)
    assert asyncio.run(agent.run_task("check big.txt"))["final_text"] == "done"
    failed = [e["kind"] for e in agent.session.events if e["kind"]["type"] == "compaction_failed"]
    assert len(failed) == 1 and summaries(agent) == []
    assert len(model.requests) == 4
    from test_presentation import plain_presenter

    from gearfifth.acp_content import EventAdapter

    presenter, output = plain_presenter()
    for event in agent.session.events:
        presenter.event(event)
    notice = "Conversation summary failed (unusable model response). Original messages were kept."
    assert output.getvalue().count(notice) == 1
    adapter = EventAdapter()
    assert notice in next(adapter.updates(failed[0]))["content"]["text"]
    assert not list(adapter.updates(failed[0], replay=True))


def test_at_most_two_summaries_run_before_the_next_reply(tmp_path):
    # Too small a window for the current task: the first summary keeps the task's
    # rounds, the second covers them too, and then the request is sent.
    model = SizedModel(
        1200,
        [
            text("old findings " * 100, tokens=100),
            read_call(2),
            text("first summary"),
            text("second summary"),
            text("done"),
        ],
    )
    agent = sized_agent(tmp_path, model)
    assert asyncio.run(agent.run_task("prior task"))["final_text"] == "old findings " * 100
    assert asyncio.run(agent.run_task("check big.txt"))["final_text"] == "done"
    first, second = summaries(agent)
    assert "kept_from" in first and "kept_from" not in second
    assert len(model.requests) == 5


def test_a_short_prefix_and_long_active_read_are_summarized_together_once(tmp_path):
    model = SizedModel(
        1200, [text("one", tokens=100), read_call(2), text("read the file"), text("done")]
    )
    agent = sized_agent(tmp_path, model)
    assert asyncio.run(agent.run_task("say one"))["final_text"] == "one"
    assert asyncio.run(agent.run_task("check big.txt"))["final_text"] == "done"
    (summary,) = summaries(agent)
    assert "kept_from" not in summary
    assert "check big.txt" in json.dumps(model.requests[2]["messages"])
    assert len(model.requests) == 4


async def test_expanded_delta_is_counted_before_automatic_compaction_changes_history(tmp_path):
    model = SizedModel(
        100_000,
        [
            read_call(1),
            text("Old findings. " * 100),
            read_call(110),
            text("A verbose summary. " * 180),
            text("done"),
        ],
    )
    agent = sized_agent(tmp_path, model)
    try:
        await agent.run_task("Inspect the file")
        report = await agent.run_task("Check the result again")
        assert report["final_text"] == "done" and report["model_calls"] == 3
        assert report["usage"]["input_tokens"] == 111000
        assert "Check the result again" not in json.dumps(model.requests[3]["messages"])
        assert summaries(agent) == []
        events = [event["kind"] for event in agent.session.events]
        (failed,) = [kind for kind in events if kind["type"] == "compaction_failed"]
        assert failed["error"]["code"] == "compaction_no_savings"
        assert failed["usage"]["input_tokens"] == 500
        (delta,) = [kind for kind in events if kind["type"] == "result_shortened"]
        assert delta["call_id"] == "c110" and delta["refers_to"] == "c1"
        assert delta["text"] == model.requests[-1]["messages"][-1]["content"][0]["output"]
        from gearfifth.core.history import Conversation

        assert (
            Conversation.from_events(agent.session.events).messages == agent.conversation.messages
        )
    finally:
        agent.close()
        await agent.tools.close()
        agent.session.close()


async def test_automatic_compaction_counts_retained_requests_and_backs_off_without_usage(tmp_path):
    # The summary text alone is shorter than this request; the retained verbatim
    # request plus the summary would actually be larger than the current conversation.
    prompt = "Keep the café settings. " * 40

    def unmetered(value):
        return [event for event in text(value) if event["type"] != "usage"]

    model = SizedModel(
        20_000,
        [
            text("ok"),
            unmetered("ok"),
            text("Summary sentence. " * 12),
            unmetered("Later findings. " * 500),
            text("Manual summary. " * 1000),
        ],
    )
    agent = sized_agent(tmp_path, model)
    try:
        await agent.run_task("Earlier task")
        await agent.run_task(prompt)
        original = json.dumps(vars(agent.conversation))
        assert agent.context_tokens is None
        assert await agent._compact(cancel=asyncio.Event(), by="system") is None
        assert json.dumps(vars(agent.conversation)) == original
        assert not agent._summary_wait_over()
        restored = Agent(agent.config, agent.workspace, model, agent.tools, agent.session)
        try:
            assert restored.context_tokens is None
            assert not restored._summary_wait_over()
            await restored.run_task("Collect additional information")
            assert restored._summary_wait_over()
            assert await restored.compact(focus="Summarize the settings")
            assert restored._summary_wait_over() and summaries(restored)[0]["by"] == "user"
        finally:
            restored.close()
    finally:
        agent.close()
        await agent.tools.close()
        agent.session.close()


async def test_resumed_legacy_compaction_failure_recovers_after_unmetered_growth(tmp_path):
    def overflow(_request):
        raise GearFifthError("provider_context_too_long", "Context full")

    model = SizedModel(
        100_000,
        [
            text("Measured reply", tokens=90),
            [event for event in text("Unmetered findings. " * 1000) if event["type"] != "usage"],
            overflow,
            text("Earlier findings summarized"),
            text("Finished"),
        ],
    )
    agent = sized_agent(tmp_path, model)
    try:
        await agent.run_task("First task")
        assert agent.context_tokens == 100
        # Legacy failures did not include a byte baseline.
        agent.session.append(
            {
                "type": "compaction_failed",
                "by": "system",
                "error": GearFifthError("provider_protocol", "Empty summary").to_dict(),
            }
        )
        await agent.run_task("Collect findings")
        restored = Agent(agent.config, agent.workspace, model, agent.tools, agent.session)
        try:
            assert restored.context_tokens is None
            report = await restored.run_task("Finish the work")
            assert report["stop"] == "completed" and report["final_text"] == "Finished"
            assert report["model_calls"] == 3
            assert [item["summary"] for item in summaries(restored)] == [
                "Earlier findings summarized"
            ]
        finally:
            restored.close()
    finally:
        agent.close()
        await agent.tools.close()
        agent.session.close()


@pytest.mark.parametrize("legacy", [False, True], ids=["recorded-size", "legacy"])
async def test_large_new_prompt_reopens_compaction_before_native_usage_advances(tmp_path, legacy):
    def summarize(request):
        if SUMMARY_ASK not in json.dumps(request["messages"]):
            raise GearFifthError("provider_context_too_long", "Context full")
        return text("Collected the pasted findings")

    model = SizedModel(12_000, [text("ok", tokens=110)])
    agent = sized_agent(tmp_path, model)
    try:
        await agent.run_task("First task")
        if legacy:
            agent.session.append(
                {
                    "type": "compaction_failed",
                    "by": "system",
                    "error": {"code": "provider_context_too_long", "message": "Context full"},
                }
            )
            agent.close()
            agent = Agent(agent.config, agent.workspace, model, agent.tools, agent.session)
        else:
            model.replies.append(text("Summary"))
            assert await agent._compact(cancel=asyncio.Event(), by="system") is None
            assert not agent._summary_wait_over()
        assert agent.context_tokens == 120
        model.replies.extend([summarize, text("Done")])
        report = await agent.run_task("Process the attached text: " + "findings " * 6000)
        assert report["stop"] == "completed" and report["final_text"] == "Done"
        assert report["model_calls"] == 2
        assert [item["summary"] for item in summaries(agent)] == ["Collected the pasted findings"]
    finally:
        agent.close()
        await agent.tools.close()
        agent.session.close()


def test_nothing_is_summarized_before_the_first_reply(tmp_path):
    # Smaller than the bare request: it is sent as it is, and nothing is refused.
    model = SizedModel(500, [text("done")])
    agent = sized_agent(tmp_path, model)
    assert asyncio.run(agent.run_task("hello"))["final_text"] == "done"
    assert summaries(agent) == [] and len(model.requests) == 1


def test_the_estimate_uses_the_native_count_and_bytes_after_it(tmp_path):
    agent = sized_agent(tmp_path, SizedModel(9000, []))
    agent.context_tokens = 5000
    request = {
        "system": "s",
        "tools": [],
        "messages": [
            {"role": "user", "content": [{"type": "text", "text": "x"}]},
            {"role": "assistant", "content": [{"type": "text", "text": "y" * 300}]},
            {
                "role": "user",
                "content": [{"type": "tool_result", "call_id": "c", "output": "z" * 3000}],
            },
        ],
    }
    assert agent.next_request_tokens(request) == 5000 + 1000
    agent.context_tokens = None
    assert agent.next_request_tokens(request) == (1 + 2 + 1 + 300 + 3000) // 3
    assert agent.request_overflows({**request, "max_output_tokens": 4000}) is False
    agent.context_tokens = 5000
    assert agent.request_overflows({**request, "max_output_tokens": 4000}) is True


def test_the_chat_route_sends_back_the_current_turns_reasoning_in_the_servers_field():
    from gearfifth.providers.openai import request_body

    def thought(text):
        return {"type": "thinking", "thinking": text, "signature": "", "field": "reasoning_content"}

    history = [
        {"role": "user", "content": [{"type": "text", "text": "first"}]},
        {"role": "assistant", "content": [thought("old"), {"type": "text", "text": "a"}]},
        {"role": "user", "content": [{"type": "text", "text": "second"}]},
        {
            "role": "assistant",
            "content": [
                thought("now"),
                {"type": "tool_use", "id": "c", "name": "read", "arguments": {}},
            ],
        },
        {"role": "user", "content": [{"type": "tool_result", "call_id": "c", "output": "x"}]},
    ]
    sent = request_body({"model": "m", "messages": history}, task_reasoning=True)["messages"]
    assert sent[1] == {"role": "assistant", "content": "a"}
    assert sent[3]["reasoning_content"] == "now"
    assert (
        "reasoning_content" not in request_body({"model": "m", "messages": history})["messages"][3]
    )
