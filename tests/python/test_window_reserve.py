"""Compare reply headroom with outgoing request bodies, without contacting a model."""

import pytest
from test_core import setup

from gearfifth.protocol import GearFifthError
from gearfifth.providers.anthropic import AnthropicProvider
from gearfifth.providers.common import ModelOptions
from gearfifth.providers.ollama import OllamaProvider
from gearfifth.providers.openai import OpenAiCompatProvider
from gearfifth.providers.responses import ResponsesProvider
from gearfifth.providers.scripted import ScriptedProvider, text_reply


@pytest.fixture
def agent(tmp_path):
    agent, *_ = setup(tmp_path, [])
    try:
        yield agent
    finally:
        agent.close()


@pytest.mark.parametrize(
    ("adapter", "field"),
    [
        (OpenAiCompatProvider, "max_tokens"),
        (ResponsesProvider, "max_output_tokens"),
        (OllamaProvider, "num_predict"),
    ],
)
@pytest.mark.parametrize("configured", [None, 5500])
def test_input_limit_uses_the_cap_each_adapter_sends(agent, adapter, field, configured):
    options = ModelOptions(context_window=8000, max_output_tokens=configured)
    provider = agent.provider = adapter(
        "local", "http://localhost:1234", None, "m", options=options
    )
    request = {
        "model": "m",
        "system": "",
        "tools": [],
        "messages": [{"role": "user", "content": [{"type": "text", "text": "a" * 8100}]}],
    }
    body = provider.body(request)
    assert body.get("options", body).get(field) == configured
    assert agent._input_limit(request) == 8000 - (configured or 2000)
    request["max_output_tokens"] = 6000
    body = provider.body(request)
    assert body.get("options", body)[field] == 6000
    assert agent._input_limit(request) == 2000
    assert agent.request_overflows(request)
    assert not agent.request_overflows({**request, "max_output_tokens": 3000})


@pytest.mark.parametrize(("window", "expected"), [(16_000, 8192), (1_000_000, 32_000)])
def test_anthropic_reserves_its_default_wire_cap(agent, window, expected):
    options = ModelOptions(context_window=window)
    provider = agent.provider = AnthropicProvider(None, "m", options=options)
    request = {"model": "m", "messages": []}
    assert provider.body(request)["max_tokens"] == expected
    assert agent._input_limit(request) == window - expected


@pytest.mark.parametrize(("window", "expected"), [(None, None), (8000, 6000), (64_000, 55_808)])
def test_only_an_advertised_output_ceiling_keeps_the_fallback(agent, window, expected):
    agent.provider = ScriptedProvider(
        [], capabilities={"context_window": window, "max_output_tokens": 6000}
    )
    assert agent._input_limit({}) == expected


@pytest.mark.parametrize("cap", [8000, 9000])
async def test_no_input_room_skips_summary_requests_and_surfaces_the_server_rejection(agent, cap):
    prior = text_reply("previous response")
    prior.insert(-1, {"type": "usage", "usage": {"input_tokens": 7000, "output_tokens": 8}})
    error = GearFifthError("provider_context_too_long", "No room for input")
    provider = agent.provider = ScriptedProvider(
        [prior, error], capabilities={"context_window": 8000}
    )
    assert (await agent.run_task("earlier task"))["stop"] == "completed"
    agent.config["max_output_tokens"] = cap
    assert agent._input_limit(agent._request()) == 0
    report = await agent.run_task("next task")
    assert report["stop"] == "provider_error"
    assert "No room for input" in report["unresolved"]
    assert report["model_calls"] == 1
    assert len(provider.requests()) == 2
    assert not any(
        e["kind"]["type"].startswith(("compaction_", "conversation_compacted"))
        for e in agent.session.events
    )


async def test_requested_summary_with_no_input_room_gets_one_attempt(agent):
    error = GearFifthError("provider_context_too_long", "No room for a summary")
    provider = agent.provider = ScriptedProvider(
        ["findings " * 2000, error], capabilities={"context_window": 8000}
    )
    assert (await agent.run_task("earlier task"))["stop"] == "completed"
    agent.config["max_output_tokens"] = 8000
    with pytest.raises(GearFifthError, match="No room for a summary"):
        await agent.compact()
    assert len(provider.requests()) == 2
    (failed,) = [
        e["kind"] for e in agent.session.events if e["kind"]["type"] == "compaction_failed"
    ]
    assert failed["by"] == "user"
