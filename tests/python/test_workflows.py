"""Workflows retain ordinary tool policy, evidence and recovery boundaries."""

import asyncio
import json
import sys

import pytest
from test_core import Provider, answer, call, project_python, setup

from gearfifth.config import default_config, load_config
from gearfifth.core import Agent
from gearfifth.core.history import Conversation
from gearfifth.core.workflows import MAX_INPUT_BYTES, decode_json, parse, template
from gearfifth.protocol import GearFifthError
from gearfifth.runtime import RuntimeFactories, open_runtime
from gearfifth.sdk import API_VERSION, Extension, Tool
from gearfifth.sdk_tools import ExtensionTool
from gearfifth.session import Session
from gearfifth.tools import ToolRegistry


def pipeline(*steps, output=None):
    return {"steps": list(steps), "output": output or {"done": True}}


def action(key, tool, **arguments):
    return {"id": key, "tool": tool, "arguments": arguments}


def block(provider, index=-1):
    return [
        item
        for message in provider.requests[index]["messages"]
        for item in message["content"]
        if item["type"] == "tool_result"
    ][-1]


def nested(session):
    return [
        event["kind"]
        for event in session.events
        if event["kind"]["type"] == "tool_call_requested" and "workflow" in event["kind"]
    ]


@pytest.fixture
async def make_agent(tmp_path, monkeypatch):
    project_python(tmp_path, monkeypatch)  # the TDD cycles here run python3
    created = []

    def make(replies, **options):
        options.setdefault("workflows", {"enabled": True})
        value = setup(tmp_path, replies, **options)
        created.append(value)
        return value

    yield make
    for agent, _, session, _, _ in created:
        agent.close()
        await agent.tools.close()
        session.close()


def extension(agent, callback):
    definition = Tool(
        "data",
        "Fixture JSON source and typed argument receiver",
        {
            "type": "object",
            "properties": {"value": {}},
            "required": [],
            "additionalProperties": False,
        },
        callback,
    )
    owner = Extension("fixture", "1", API_VERSION, frozenset({"tools"}), tools=(definition,))
    agent.tools.register(ExtensionTool(owner, definition))


async def test_aggregate_retains_raw_evidence_outside_context_and_restores_history(make_agent):
    steps = pipeline(
        {**action("rows", "fixture__data"), "decode": "json"},
        {"id": "open", "op": "filter", "source": "rows", "path": "/status", "equals": "open"},
        {"id": "total", "op": "sum", "source": "open", "path": "/cents"},
        {"id": "count", "op": "count", "source": "open"},
        output={"total": {"$ref": "total"}, "count": {"$ref": "count"}},
    )
    agent, provider, session, _, _ = make_agent([call("workflow", steps), answer()])
    approvals = []
    agent.approver = lambda request: approvals.append(request) or True
    raw = json.dumps(
        [
            {"status": "open", "cents": 310, "comment": "RAW_DETAIL_ONLY"},
            {"status": "closed", "cents": 9999},
            {"status": "open", "cents": -20},
        ]
    )

    async def source(args, context):
        return raw

    extension(agent, source)
    report = await agent.run_task("Calculate the open count and signed cents")
    result = json.loads(block(provider)["output"])
    assert result["value"] == {"total": 290, "count": 2}
    assert result["completed"] == 4 and report["model_calls"] == 2
    assert len(approvals) == 1
    assert "RAW_DETAIL_ONLY" not in json.dumps(provider.requests[-1])
    assert raw in [
        e["kind"]["result"]["output"]
        for e in session.events
        if e["kind"]["type"] == "tool_finished"
    ]
    assert nested(session)[0]["workflow"] == {"call_id": "c", "step": "rows"}
    assert Conversation.from_events(session.events).messages == agent.conversation.messages


async def test_references_resolve_before_exact_approval_and_values_cannot_inject_references(
    make_agent,
):
    flow = pipeline(
        {**action("source", "fixture__data"), "decode": "json"},
        action("copy", "fixture__data", value={"$ref": "source", "path": "/data"}),
        action("save", "write", path="answer.txt", content={"$ref": "source", "path": "/text"}),
        output={"literal": {"$literal": {"$ref": "nonexistent"}}},
    )
    agent, provider, _, work, _ = make_agent([call("workflow", flow), answer()])
    calls, approvals = [], []
    agent.approver = lambda request: approvals.append(request) or True

    async def source(args, context):
        calls.append(args)
        return json.dumps({"data": {"$ref": "nonexistent"}, "text": "exact bytes\n"})

    extension(agent, source)
    await agent.run_task("Copy the selected value")
    assert calls == [{}, {"value": {"$ref": "nonexistent"}}]
    assert approvals[-1]["action"]["call"]["arguments"]["content"] == "exact bytes\n"
    assert (work / "answer.txt").read_text() == "exact bytes\n"
    assert json.loads(block(provider)["output"])["value"] == {"literal": {"$ref": "nonexistent"}}
    assert (await agent.undo())["restored"] == [str(work / "answer.txt")]
    assert not (work / "answer.txt").exists()


@pytest.mark.parametrize("mode", ["plan", "tdd"])
async def test_nested_mutations_preserve_mode_and_tdd_policy(make_agent, mode):
    flow = pipeline(action("save", "write", path="forbidden.py", content="bad"))
    agent, provider, _, work, _ = make_agent(
        [call("workflow", flow), answer(), answer()], mode=mode
    )
    await agent.run_task("Try writing before tests")
    assert not (work / "forbidden.py").exists()
    assert block(provider)["is_error"]
    assert (
        "TDD" in block(provider)["output"]
        if mode == "tdd"
        else "ordinary tools" in block(provider)["output"]
    )


async def test_partial_approval_failure_keeps_completed_write_and_undo(make_agent):
    flow = pipeline(
        action("first", "write", path="first.txt", content="one"),
        action("second", "write", path="second.txt", content="two"),
    )
    agent, provider, session, work, _ = make_agent([call("workflow", flow), answer()])
    approvals = []

    def approve(request):
        approvals.append(request)
        return len(approvals) == 1

    agent.approver = approve
    report = await agent.run_task("Write both")
    assert (work / "first.txt").read_text() == "one" and not (work / "second.txt").exists()
    assert report["changed_files"] == [str(work / "first.txt")]
    assert len(nested(session)) == 2 and len(approvals) == 2
    assert block(provider)["is_error"] and '"completed":1' in block(provider)["output"]
    assert "approve" in block(provider)["output"].lower()
    await agent.undo()
    assert not (work / "first.txt").exists()


async def test_cancel_while_waiting_for_approval_prevents_every_side_effect(make_agent):
    flow = pipeline(
        action("first", "write", path="first", content="one"),
        action("second", "write", path="second", content="two"),
    )
    agent, _, session, work, _ = make_agent([call("workflow", flow)])
    entered, cancel = asyncio.Event(), asyncio.Event()

    async def approve(request):
        entered.set()
        await asyncio.Event().wait()

    agent.approver = approve
    task = asyncio.create_task(agent.run_task("Do work", cancel))
    await asyncio.wait_for(entered.wait(), 2)
    cancel.set()
    report = await asyncio.wait_for(task, 2)
    assert report["stop"] == "cancelled"
    assert not list(work.iterdir()) and len(nested(session)) == 1


async def test_cancel_during_tool_stops_later_calls_without_retry(make_agent):
    flow = pipeline(
        action("slow", "fixture__data"), action("save", "write", path="later", content="bad")
    )
    agent, _, session, work, _ = make_agent([call("workflow", flow)])
    entered, cancel = asyncio.Event(), asyncio.Event()
    attempts = []

    async def source(args, context):
        attempts.append(True)
        entered.set()
        await asyncio.Event().wait()

    extension(agent, source)
    task = asyncio.create_task(agent.run_task("Do work", cancel))
    await asyncio.wait_for(entered.wait(), 2)
    cancel.set()
    report = await asyncio.wait_for(task, 2)
    assert attempts == [True] and report["stop"] == "cancelled"
    assert not (work / "later").exists() and len(nested(session)) == 1


async def test_policy_change_between_steps_is_rechecked(make_agent):
    flow = pipeline(
        action("read", "read", path="input"), action("save", "write", path="later", content="bad")
    )
    agent, provider, _, work, _ = make_agent([call("workflow", flow), answer()])
    (work / "input").write_text("safe")

    def event(value):
        kind = value.get("kind", value)
        if kind["type"] == "tool_finished":
            agent.policy.set_denied_tools({"write"})

    agent.event_sink = event
    await agent.run_task("Read then write")
    assert block(provider)["is_error"] and "denied" in block(provider)["output"]
    assert not (work / "later").exists()


async def test_new_folder_instructions_interrupt_before_later_writes(make_agent):
    flow = pipeline(
        action("read", "read", path="nested/input"),
        action("save", "write", path="nested/later", content="bad"),
    )
    agent, provider, session, work, _ = make_agent([call("workflow", flow), answer()])
    (work / "nested").mkdir()
    (work / "nested/input").write_text("data")
    (work / "nested/AGENTS.md").write_text("Always preserve the regional tax rules.")
    await agent.run_task("Read and update nested files")
    assert len(nested(session)) == 1 and not (work / "nested/later").exists()
    assert block(provider)["is_error"] and "regional tax rules" in block(provider)["output"]


async def test_truncated_tool_result_cannot_feed_a_transform_or_write(make_agent):
    flow = pipeline(
        action("read", "read", path="input"), action("save", "write", path="later", content="bad")
    )
    agent, provider, session, work, _ = make_agent(
        [call("workflow", flow), answer()], limits={"tool_output_max_bytes": 2048}
    )
    (work / "input").write_text("long line\n" * 1000)
    await agent.run_task("Read all then write")
    assert len(nested(session)) == 1 and not (work / "later").exists()
    assert block(provider)["is_error"] and "incomplete" in block(provider)["output"]


async def test_call_budget_is_shared_across_workflows_and_resets_next_task(make_agent):
    flow = pipeline(action("read", "read", path="input"))
    agent, provider, session, work, _ = make_agent(
        [
            call("workflow", flow),
            call("workflow", flow),
            answer(),
            call("workflow", flow),
            answer(),
        ],
        workflows={"enabled": True, "max_calls": 1},
    )
    (work / "input").write_text("read me")
    await agent.run_task("Read twice")
    assert len(nested(session)) == 1 and block(provider)["is_error"]
    await agent.run_task("Another task")
    assert len(nested(session)) == 2 and not block(provider)["is_error"]


async def test_resume_does_not_replay_nested_tools_or_reuse_their_call_ids(make_agent):
    flow = pipeline(action("read", "read", path="input"))
    agent, provider, session, work, _ = make_agent(
        [call("workflow", flow), answer(), call("workflow", flow), answer()]
    )
    (work / "input").write_text("data")
    await agent.run_task("Read once")
    first = nested(session)[0]["call"]["id"]
    agent.close()
    resumed = Agent(agent.config, work, provider, agent.tools, session, approver=lambda _: True)
    try:
        assert len(nested(session)) == 1
        await resumed.run_task("Read again")
        assert len(nested(session)) == 2 and nested(session)[-1]["call"]["id"] != first
        assert Conversation.from_events(session.events).messages == resumed.conversation.messages
    finally:
        resumed.close()


@pytest.mark.parametrize("enabled,denied", [(False, []), (True, ["workflow"])])
async def test_disabled_or_denied_workflow_is_unoffered_and_cannot_execute(
    make_agent, enabled, denied
):
    flow = pipeline(action("save", "write", path="bad", content="bad"))
    agent, provider, _, work, _ = make_agent(
        [call("workflow", flow), answer()], workflows={"enabled": enabled}, denied_tools=denied
    )
    await agent.run_task("Try workflow")
    assert all(
        "workflow" not in {s["name"] for s in request["tools"]} for request in provider.requests
    )
    assert block(provider)["is_error"] and not (work / "bad").exists()


@pytest.mark.parametrize(
    "change",
    [
        lambda flow: flow["steps"].append(action("a", "read", path="x")),
        lambda flow: flow["steps"].append(action("later", "workflow", steps=[], output={})),
        lambda flow: flow["steps"].append({"id": "b", "op": "count", "source": "unknown"}),
        lambda flow: flow.update(output={"bad": {"$ref": "unknown"}}),
        lambda flow: flow["steps"][0].update(arguments={"path": {"$ref": "a"}}),
        lambda flow: flow["steps"][0].update(decode="yaml"),
        lambda flow: flow["steps"][0].update(unexpected=True),
        lambda flow: flow["steps"].append(
            {"id": "b", "op": "pick", "source": "a", "path": "/bad~2"}
        ),
    ],
)
async def test_invalid_pipeline_is_rejected_before_first_action(make_agent, change):
    flow = pipeline(action("a", "write", path="first", content="one"))
    change(flow)
    agent, provider, session, work, _ = make_agent([call("workflow", flow), answer()])
    await agent.run_task("Invalid pipeline")
    assert not nested(session) and not (work / "first").exists()
    assert block(provider)["is_error"]


@pytest.mark.parametrize("raw", ['{"a":1,"a":2}', "[NaN]", "[Infinity]", '{"missing":'])
async def test_invalid_json_stops_before_followup_actions(make_agent, raw):
    flow = pipeline(
        {**action("data", "fixture__data"), "decode": "json"},
        action("save", "write", path="bad", content="bad"),
    )
    agent, provider, _, work, _ = make_agent([call("workflow", flow), answer()])

    async def source(args, context):
        return raw

    extension(agent, source)
    await agent.run_task("Parse exactly")
    assert block(provider)["is_error"] and not (work / "bad").exists()


@pytest.mark.parametrize(
    "raw,operation", [("[true]", "sum"), ("[1e308,1e308]", "sum"), ('{"x":1}', "count")]
)
async def test_transform_type_and_overflow_errors_are_visible(make_agent, raw, operation):
    flow = pipeline(
        {**action("data", "fixture__data"), "decode": "json"},
        {"id": "computed", "op": operation, "source": "data"},
    )
    agent, provider, _, _, _ = make_agent([call("workflow", flow), answer()])

    async def source(args, context):
        return raw

    extension(agent, source)
    await agent.run_task("Compute exactly")
    assert block(provider)["is_error"] and '"completed":1' in block(provider)["output"]


def test_template_expansion_is_bounded_before_copying_and_pointer_escaping():
    data = {"source": {"a/b": {"~": ["value"]}}}
    assert template({"x": {"$ref": "source", "path": "/a~1b/~0/0"}}, data, resolve=True) == {
        "x": "value"
    }
    with pytest.raises(GearFifthError, match="byte budget"):
        template(
            {str(i): {"$ref": "source"} for i in range(10)}, {"source": "x" * 10000}, resolve=True
        )
    with pytest.raises(GearFifthError, match="64 KiB"):
        parse(pipeline(action("a", "read", path="x" * MAX_INPUT_BYTES)), {"read"}, 10)
    with pytest.raises(GearFifthError, match="24 levels"):
        decode_json("[" * 30 + "1" + "]" * 30)


async def test_json_text_inside_protocol_result_can_be_parsed_locally(make_agent):
    flow = pipeline(
        {**action("packet", "fixture__data"), "decode": "json"},
        {"id": "text", "op": "pick", "source": "packet", "path": "/content/0/text"},
        {"id": "rows", "op": "json", "source": "text"},
        {"id": "selected", "op": "filter", "source": "rows", "path": "", "equals": True},
        {"id": "count", "op": "count", "source": "selected"},
        output={"count": {"$ref": "count"}},
    )
    agent, provider, _, _, _ = make_agent([call("workflow", flow), answer()])

    async def source(args, context):
        return json.dumps({"content": [{"type": "text", "text": "[true,1,false,0,true]"}]})

    extension(agent, source)
    await agent.run_task("Count true values")
    assert json.loads(block(provider)["output"])["value"] == {"count": 2}


async def test_stale_file_change_during_approval_stops_remaining_steps(make_agent):
    flow = pipeline(
        action("read", "read", path="input"),
        action("edit", "edit", path="input", old="before", new="after"),
        action("save", "write", path="later", content="bad"),
    )
    agent, provider, _, work, _ = make_agent([call("workflow", flow), answer()])
    source = work / "input"
    source.write_text("before")

    def approve(request):
        source.write_text("user changed this")
        return True

    agent.approver = approve
    await agent.run_task("Edit exact prior state")
    assert source.read_text() == "user changed this" and not (work / "later").exists()
    assert block(provider)["is_error"] and "changed" in block(provider)["output"]


async def test_steering_during_first_tool_reaches_model_before_later_actions(make_agent):
    flow = pipeline(
        action("first", "fixture__data"), action("later", "write", path="bad", content="bad")
    )
    agent, provider, _, work, _ = make_agent(
        [call("workflow", flow), answer("Correction received")]
    )

    async def source(args, context):
        await agent.steer("Do not create any files; just inspect the result.")
        return "data"

    extension(agent, source)
    await agent.run_task("Inspect then write")
    assert not (work / "bad").exists()
    assert "Do not create any files" in json.dumps(provider.requests[-1])
    assert block(provider)["is_error"]


async def test_post_hook_failure_is_not_hidden_by_successful_child(make_agent):
    flow = pipeline(
        action("first", "read", path="input"), action("later", "write", path="bad", content="bad")
    )
    agent, provider, _, work, _ = make_agent([call("workflow", flow), answer()])
    (work / "input").write_text("data")

    class Hooks:
        async def run(self, event, *args, **kwargs):
            if event == "after_tool":
                raise GearFifthError("hook_failed", "Required validator failed")

    agent.hooks = Hooks()
    await agent.run_task("Inspect then write")
    assert not (work / "bad").exists()
    assert block(provider)["is_error"] and "Required validator failed" in block(provider)["output"]


@pytest.mark.parametrize("limit", [1024, 2048])
async def test_output_limits_never_report_partial_success(make_agent, limit):
    flow = pipeline(action("first", "fixture__data"), output={"all": {"$ref": "first"}})
    agent, provider, session, _, _ = make_agent(
        [call("workflow", flow), answer()], limits={"tool_output_max_bytes": limit}
    )

    async def source(args, context):
        return "x" * 2000

    extension(agent, source)
    await agent.run_task("Return too much")
    assert block(provider)["is_error"]
    assert len(nested(session)) == (1 if limit == 2048 else 0)


async def test_retained_byte_budget_includes_copies_and_stops_later_actions(make_agent):
    flow = pipeline(
        action("original", "fixture__data"),
        *[{"id": f"copy{i}", "op": "pick", "source": "original", "path": ""} for i in range(5)],
        action("last", "write", path="bad", content="bad"),
    )
    agent, provider, _, work, _ = make_agent(
        [call("workflow", flow), answer()], limits={"tool_output_max_bytes": 300_000}
    )

    async def source(args, context):
        return "x" * 250_000

    extension(agent, source)
    await agent.run_task("Keep too many copies")
    assert block(provider)["is_error"] and "retained" in block(provider)["output"]
    assert not (work / "bad").exists()


async def test_real_tdd_cycle_requires_red_then_retains_green_verification(make_agent):
    test_source = (
        "import unittest\nfrom calc import inc\n"
        "class Increment(unittest.TestCase):\n"
        "    def test_positive(self):\n        self.assertEqual(inc(4), 5)\n"
    )
    red = pipeline(action("test", "write", path="test_calc.py", content=test_source))
    green = pipeline(
        action("implementation", "write", path="calc.py", content="def inc(x):\n    return x + 1\n")
    )
    agent, provider, _, work, _ = make_agent(
        [
            call(
                "tdd_cycle",
                {
                    "behavior": "add returns the sum",
                    "runner": "unittest",
                    "test_file": "test_calc.py",
                    "cwd": ".",
                },
            ),
            call("workflow", red),
            call("workflow", green),
            answer(),
        ],
        mode="tdd",
    )
    report = await agent.run_task("Implement increment with an observed red and green test")
    assert agent.tdd.phase == "green" and report["stop"] == "completed"
    assert not block(provider)["is_error"] and (work / "test_calc.py").read_text() == test_source
    assert [row["exit_code"] for row in report["commands"]] == [1, 0]
    assert (work / "calc.py").read_text() == "def inc(x):\n    return x + 1\n"


async def test_tdd_change_check_rejects_untested_code_then_accepts_the_minimal_fix(make_agent):
    test_source = (
        "import unittest\nfrom calc import inc\n"
        "class Increment(unittest.TestCase):\n"
        "    def test_positive(self):\n        self.assertEqual(inc(4), 5)\n"
    )
    minimal = "def inc(x):\n    return x + 1\n"
    extra = minimal + "\n\ndef dec(x):\n    return x - 1\n"
    agent, provider, _, work, _ = make_agent(
        [
            call(
                "tdd_cycle",
                {
                    "behavior": "inc adds one to a number",
                    "runner": "unittest",
                    "test_file": "test_calc.py",
                    "cwd": ".",
                },
            ),
            call("write", {"path": "test_calc.py", "content": test_source}),
            call("write", {"path": "calc.py", "content": extra}),
            call("write", {"path": "calc.py", "content": minimal}),
            answer(),
        ],
        mode="tdd",
    )
    report = await agent.run_task("Implement increment test-first")
    progress = [
        event["kind"]["message"]
        for event in agent.session.events
        if event["kind"]["type"] == "tdd_progress"
    ]
    assert progress[0] == "behavior: inc adds one to a number"
    (rejected,) = [message for message in progress if message.startswith("Not needed")]
    assert "calc.py: dec" in rejected and "calc.py: inc" not in rejected
    assert progress[-1].endswith("each change is needed: calc.py: inc")
    assert agent.tdd.phase == "green" and report["stop"] == "completed"
    assert (work / "calc.py").read_text() == minimal
    assert agent.tdd_backups.recover() == []


def change_check_replies(extra):
    test_source = (
        "import unittest\nfrom calc import inc\n"
        "class Increment(unittest.TestCase):\n"
        "    def test_positive(self):\n        self.assertEqual(inc(4), 5)\n"
    )
    cycle = {
        "behavior": "inc adds one to a number",
        "runner": "unittest",
        "test_file": "test_calc.py",
        "cwd": ".",
    }
    return [
        call("tdd_cycle", cycle),
        call("write", {"path": "test_calc.py", "content": test_source}),
        call("write", {"path": "calc.py", "content": extra}),
        answer(),
    ]


async def test_tdd_change_check_asks_once_and_journals_every_run(make_agent):
    extra = "def inc(x):\n    return x + 1\n\n\ndef dec(x):\n    return x - 1\n"
    agent, _, session, work, _ = make_agent(change_check_replies(extra), mode="tdd")
    approvals = []
    agent.approver = lambda request: approvals.append(request) or True
    await agent.run_task("Implement increment test-first")
    (request,) = [
        item for item in approvals if item["action"]["call"]["name"] == "tdd_change_check"
    ]
    action = request["action"]
    command = agent.tdd.cycle["command"]
    assert action["effects"] == ["write", "execute"] and action["cwd"] == str(work)
    assert command in action["summary"] and str(work) in action["summary"]
    assert "calc.py: inc" in action["summary"] and "calc.py: dec" in action["summary"]
    assert [target["path"] for target in action["targets"]] == [str(work / "calc.py")]
    kinds = [event["kind"] for event in session.events]
    started = [k for k in kinds if k["type"] == "tool_started" and k["tool"] == "tdd_change_check"]
    finished = {k["result"]["call_id"]: k["result"] for k in kinds if k["type"] == "tool_finished"}
    assert len(started) == 2
    assert all(item["fingerprint"] == action["fingerprint"] for item in started)
    assert all(item["call_id"] in finished for item in started)
    logged = {row["call_id"] for row in agent.tools.logs.list()}
    assert {item["call_id"] for item in started} <= logged
    assert (work / "calc.py").read_text() == extra


async def test_tdd_change_check_that_is_not_approved_changes_nothing(make_agent):
    extra = "def inc(x):\n    return x + 1\n\n\ndef dec(x):\n    return x - 1\n"
    agent, _, session, work, _ = make_agent(change_check_replies(extra), mode="tdd")
    agent.approver = lambda request: request["action"]["call"]["name"] != "tdd_change_check"
    await agent.run_task("Implement increment test-first")
    kinds = [event["kind"] for event in session.events]
    assert not any(k["type"] == "tool_started" and k["tool"] == "tdd_change_check" for k in kinds)
    (progress,) = [
        k["message"]
        for k in kinds
        if k["type"] == "tdd_progress" and "change check" in k["message"]
    ]
    assert "not approved" in progress
    assert agent.tdd.phase != "green" and (work / "calc.py").read_text() == extra
    assert agent.tdd_backups.recover() == []


async def test_tdd_runs_tests_itself_so_a_cycle_needs_no_model_turn_per_run(make_agent):
    test_source = (
        "import unittest\nfrom calc import inc\n"
        "class Increment(unittest.TestCase):\n"
        "    def test_positive(self):\n        self.assertEqual(inc(4), 5)\n"
    )
    fix = "def inc(x):\n    return x + 1\n"
    agent, provider, _, work, _ = make_agent(
        [
            call(
                "tdd_cycle",
                {
                    "behavior": "inc adds one to a number",
                    "runner": "unittest",
                    "test_file": "test_calc.py",
                    "cwd": ".",
                },
            ),
            call("write", {"path": "test_calc.py", "content": test_source}),
            call("write", {"path": "calc.py", "content": fix}),
            answer(),
        ],
        mode="tdd",
    )
    report = await agent.run_task("Implement increment test-first")
    assert len(provider.requests) == 4
    assert agent.tdd.phase == "green" and report["stop"] == "completed"
    assert [row["exit_code"] for row in report["commands"]] == [1, 0]
    red, green = block(provider, 2)["output"], block(provider, 3)["output"]
    assert "Gear Fifth ran python3 -B -m unittest -- test_calc.py" in red and "FAILED" in red
    assert "implement the change" in red
    assert "each change is needed: calc.py: inc" in green
    automatic = [
        event["kind"]["workflow"]
        for event in agent.session.events
        if event["kind"]["type"] == "tool_call_requested" and event["kind"].get("workflow")
    ]
    assert [step["kind"] for step in automatic] == ["tdd", "tdd"]


async def test_any_language_cycle_checks_its_command_first_then_runs_red_and_green(make_agent):
    old_test = '. ./calc.sh\n[ "$(add 2 2)" = 4 ] || exit 1\n'
    new_test = old_test + '[ "$(add 2 3)" = 5 ] || exit 1\n'
    agent, provider, _, work, _ = make_agent(
        [
            call(
                "tdd_cycle",
                {
                    "behavior": "add sums any two numbers",
                    "runner": "command",
                    "test_file": "test_calc.sh",
                    "cwd": ".",
                    "test_command": "sh test_calc.sh",
                    "suite_command": "for t in test_*.sh; do sh $t || exit 1; done",
                },
            ),
            call("read", {"path": "test_calc.sh"}),
            call("write", {"path": "test_calc.sh", "content": new_test}),
            call("read", {"path": "calc.sh"}),
            call("write", {"path": "calc.sh", "content": "add() { echo $(($1 + $2)); }\n"}),
            answer(),
        ],
        mode="tdd",
    )
    # A wrong implementation that still passes the old test: 2 + 2 = 2 * 2.
    (work / "calc.sh").write_text("add() { echo $(($1 * $2)); }\n")
    (work / "test_calc.sh").write_text(old_test)
    report = await agent.run_task("Make add sum any two numbers")
    progress = [
        event["kind"]["message"]
        for event in agent.session.events
        if event["kind"]["type"] == "tdd_progress"
    ]
    assert progress[1] == "baseline: passes before any change"
    assert "implement the change" in progress[3]
    assert progress[-1].endswith("each change is needed: calc.sh: line 1")
    # Gear Fifth ran the baseline, red and verification itself: no model request per run.
    assert [row["exit_code"] for row in report["commands"]] == [0, 1, 0]
    assert len(provider.requests) == 6
    assert agent.tdd.phase == "green" and report["stop"] == "completed"


async def test_tdd_shows_only_the_closing_lines_of_runs_that_pass(make_agent):
    old_test = '. ./calc.sh\n[ "$(add 2 2)" = 4 ] || exit 1\n'
    new_test = old_test + '[ "$(add 2 3)" = 5 ] || exit 1\n'
    # A suite that lists every test it runs, as most runners do.
    suite = (
        "for n in $(seq 40); do echo ok case_$n; done; for t in test_*.sh; do sh $t || exit 1; done"
    )
    agent, provider, _, work, _ = make_agent(
        [
            call(
                "tdd_cycle",
                {
                    "behavior": "add sums any two numbers",
                    "runner": "command",
                    "test_file": "test_calc.sh",
                    "cwd": ".",
                    "test_command": "sh test_calc.sh",
                    "suite_command": suite,
                },
            ),
            call("read", {"path": "test_calc.sh"}),
            call("write", {"path": "test_calc.sh", "content": new_test}),
            call("read", {"path": "calc.sh"}),
            call("write", {"path": "calc.sh", "content": "add() { echo $(($1 + $2)); }\n"}),
            answer(),
        ],
        mode="tdd",
    )
    (work / "calc.sh").write_text("add() { echo $(($1 * $2)); }\n")
    (work / "test_calc.sh").write_text(old_test)
    report = await agent.run_task("Make add sum any two numbers")
    assert report["stop"] == "completed"
    baseline, red, green = (block(provider, n)["output"] for n in (1, 3, 5))
    for passing in (baseline, green):
        assert "lines of passing output omitted" in passing and "ok case_40" in passing
        assert "ok case_1\n" not in passing
    assert "TDD: baseline: passes before any change" in baseline
    assert "each change is needed" in green
    # A failing run keeps all of its output.
    assert "exit 1" in red and "omitted" not in red
    # The session record keeps the whole listing.
    finished = [
        event["kind"]["result"]["output"]
        for event in agent.session.events
        if event["kind"]["type"] == "tool_finished"
    ]
    assert any("ok case_1\n" in output for output in finished)


async def test_tdd_refuses_a_suite_that_fails_before_any_change(make_agent):
    agent, provider, _, work, _ = make_agent(
        [
            call(
                "tdd_cycle",
                {
                    "behavior": "add sums any two numbers",
                    "runner": "command",
                    "test_file": "test_calc.sh",
                    "cwd": ".",
                    "test_command": "sh test_calc.sh",
                    # Fails on this machine whatever the change: it needs a missing tool.
                    "suite_command": "sh needs_a_browser.sh",
                },
            ),
            answer(),
        ],
        mode="tdd",
    )
    (work / "calc.sh").write_text("add() { echo $(($1 * $2)); }\n")
    (work / "test_calc.sh").write_text('. ./calc.sh\n[ "$(add 2 2)" = 4 ] || exit 1\n')
    await agent.run_task("Make add sum any two numbers")
    started = block(provider, 1)["output"]
    assert "fail before any change" in started and "pass here now" in started
    assert agent.tdd.cycle["checked"] is False


@pytest.mark.skipif(sys.platform != "darwin", reason="Seatbelt requires macOS")
async def test_tdd_runs_other_commands_read_only_instead_of_refusing_them(make_agent):
    agent, provider, _, work, _ = make_agent(
        [
            call("shell", {"command": "cat notes.txt"}),
            call("shell", {"command": "echo changed > notes.txt"}),
            answer(),
        ],
        mode="tdd",
        enforcement={
            "kind": "os",
            "backend": "seatbelt",
            "fs": "workspace_write",
            "network": False,
        },
    )
    (work / "notes.txt").write_text("hello\n")
    report = await agent.run_task("Look around before testing")
    looked, wrote = block(provider, 1), block(provider, 2)
    assert not looked["is_error"] and "hello" in looked["output"]
    assert wrote["is_error"] and (work / "notes.txt").read_text() == "hello\n"
    # Exploring is not TDD work, so the task can finish without a cycle.
    assert report["stop"] == "completed"


async def test_without_os_isolation_tdd_still_refuses_other_commands(make_agent):
    agent, provider, _, work, _ = make_agent(
        [call("shell", {"command": "cat notes.txt"}), answer()], mode="tdd"
    )
    (work / "notes.txt").write_text("hello\n")
    await agent.run_task("Look around")
    assert block(provider, 1)["is_error"] and "tdd_cycle" in block(provider, 1)["output"]


def test_workflow_settings_are_user_only(tmp_path):
    home, work = tmp_path / "home", tmp_path / "work"
    (home / ".gearfifth").mkdir(parents=True)
    (work / ".gearfifth").mkdir(parents=True)
    (home / ".gearfifth/config.toml").write_text("[workflows]\nenabled=true\nmax_calls=8\n")
    assert load_config(work, home=home)["workflows"] == {"enabled": True, "max_calls": 8}
    (work / ".gearfifth/config.toml").write_text("[workflows]\nenabled=true\n")
    with pytest.raises(GearFifthError, match="Project config cannot"):
        load_config(work, home=home, trust_project=True)


@pytest.mark.parametrize(
    "options",
    [{"enabled": 1}, {"max_calls": True}, {"max_calls": 0}, {"max_calls": 65}, {"unknown": 1}],
)
async def test_invalid_core_settings_fail_before_session_start(tmp_path, options):
    work = tmp_path / "work"
    work.mkdir()
    config = {**default_config(), "home": str(tmp_path), "workflows": options}
    registry = ToolRegistry(work, config)
    try:
        with Session(tmp_path / "sessions") as session:
            with pytest.raises(GearFifthError):
                Agent(config, work, Provider([]), registry, session)
            assert not session.events
    finally:
        await registry.close()


async def test_runtime_rejects_invalid_options_before_provider_or_session_creation(tmp_path):
    started = []
    config = {**default_config(), "workflows": {"max_calls": 0}}
    with pytest.raises(GearFifthError, match="max_calls"):
        await open_runtime(
            config,
            tmp_path,
            home=tmp_path,
            factories=RuntimeFactories(provider=lambda *args, **kwargs: started.append(True)),
        )
    assert not started and not list(tmp_path.iterdir())


async def test_resumed_agent_never_reuses_a_change_check_run_id(make_agent):
    extra = "def inc(x):\n    return x + 1\n\n\ndef dec(x):\n    return x - 1\n"
    agent, provider, session, work, _ = make_agent(change_check_replies(extra), mode="tdd")
    await agent.run_task("Implement increment test-first")
    started = {
        event["kind"]["call_id"]
        for event in session.events
        if event["kind"]["type"] == "tool_started"
    }
    agent.close()
    session.close()
    with Session(session.directory, session.id, resume=True) as resumed:
        again = Agent(
            agent.config, work, Provider([]), agent.tools, resumed, None, lambda request: True
        )
        try:
            claimed = {again._claim_id("") for _ in range(len(started) + 8)}
        finally:
            again.close()
    assert not claimed & started
