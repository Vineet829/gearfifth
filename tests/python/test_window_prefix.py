import copy

import pytest
from test_window import SizedModel, sized_agent, summaries, text

from gearfifth.core import Agent
from gearfifth.protocol import message
from gearfifth.session import Session


@pytest.mark.parametrize("resume", [False, True])
async def test_native_coverage_tracks_fixed_prefix_history_growth_and_tail(tmp_path, resume):
    model = SizedModel(100_000, [text("Measured output " * 500, tokens=230)])
    agent = sized_agent(tmp_path, model)
    session = agent.session
    try:
        report = await agent.run_task("Original request")
        assert report["context_tokens"] == 240
        if resume:
            agent.close()
            session.close()
            session = Session(session.directory, session.id, resume=True)
            agent = Agent(agent.config, agent.workspace, model, agent.tools, session)
        request = agent._request()
        # The unchanged long history is already included in the provider's native count.
        assert agent.next_request_tokens(request) == 240
        # Another model cannot inherit this unusually low native measurement.
        assert agent.next_request_tokens({**request, "model": "different"}) > 2400
        request["system"] += "中" * 7000
        assert agent.next_request_tokens(request) == 7240
        # A projected read can reappear in the part of history preceding the last reply.
        request["messages"][0]["content"][0]["text"] += "y" * 1200
        request["messages"].append(message("user", "z" * 900))
        assert agent.next_request_tokens(request) == 7940
        assert agent.context_tokens == 240
    finally:
        agent.close()
        await agent.tools.close()
        session.close()


async def test_schema_growth_triggers_compaction_through_the_task_loop(tmp_path, monkeypatch):
    model = SizedModel(
        12_000, [text("Earlier findings. " * 1000, tokens=3000), text("Summary"), text("Done")]
    )
    agent = sized_agent(tmp_path, model)
    try:
        await agent.run_task("Inspect the project")
        original = agent.tool_specs

        def expanded(*args, **kwargs):
            return [
                *original(*args, **kwargs),
                {"name": "extra", "description": "x" * 21_000, "input_schema": {"type": "object"}},
            ]

        monkeypatch.setattr(agent, "tool_specs", expanded)
        report = await agent.run_task("Continue")
        assert report["stop"] == "completed" and report["final_text"] == "Done"
        assert report["model_calls"] == 2 and report["usage"]["input_tokens"] == 1000
        assert len(summaries(agent)) == 1
    finally:
        agent.close()
        await agent.tools.close()
        agent.session.close()


async def test_legacy_native_usage_is_a_lower_bound_and_large_current_prefix_is_counted(tmp_path):
    model = SizedModel(12_000, [text("Done", tokens=100)])
    agent = sized_agent(tmp_path, model)
    try:
        await agent.run_task("Earlier task")
        with Session(agent.session.directory) as legacy:
            for event in agent.session.events:
                kind = copy.deepcopy(event["kind"])
                kind.pop("context_anchor", None)
                legacy.append(kind)
            restored = Agent(agent.config, agent.workspace, model, agent.tools, legacy)
            try:
                request = restored._request()
                request["system"] += "s" * 42_000
                assert restored.next_request_tokens(request) > 14_000
                assert restored.request_overflows(request)
                request.update(system="s", tools=[])
                assert restored.next_request_tokens(request) == 110
            finally:
                restored.close()
    finally:
        agent.close()
        await agent.tools.close()
        agent.session.close()


@pytest.mark.parametrize("operation", ["model", "compact", "rewind", "unmetered"])
async def test_measured_prefix_expires_with_its_native_count(tmp_path, operation):
    unmetered = [event for event in text("Unmetered") if event["type"] != "usage"]
    model = SizedModel(100_000, [text("First reply"), unmetered])
    agent = sized_agent(tmp_path, model)
    try:
        await agent.run_task("First request")
        assert agent.context_tokens == 510
        if operation == "model":
            await agent.set_model(SizedModel(100_000, []), agent.config)
        elif operation == "compact":
            await agent.compact()
        elif operation == "rewind":
            await agent.rewind()
        else:
            await agent.run_task("Second request")
        assert agent.context_tokens is None and agent._context_anchor is None
        restored = Agent(agent.config, agent.workspace, model, agent.tools, agent.session)
        try:
            assert restored.context_tokens is None and restored._context_anchor is None
        finally:
            restored.close()
    finally:
        agent.close()
        await agent.tools.close()
        agent.session.close()
