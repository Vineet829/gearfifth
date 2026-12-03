"""Holding a running task: the person's hold, one step, rules that hold, and what a hold
never does. Every model reply comes from the scripted provider of test_core; no test
reaches a model server or the network."""

import asyncio

import pytest
from test_core import answer, call, setup

from gearfifth.core import Agent
from gearfifth.protocol import GearFifthError


def kinds(session, name):
    return [event["kind"] for event in session.events if event["kind"]["type"] == name]


async def until(session, name, count=1, timeout=3.0):
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while len(kinds(session, name)) < count:
        assert loop.time() < deadline, [event["kind"]["type"] for event in session.events]
        await asyncio.sleep(0.01)


def write(name, identifier):
    return call("write", {"path": name, "content": name}, identifier)


def shell(command, identifier):
    return call("shell", {"command": command}, identifier)


def hold_during_first_reply(agent, provider):
    """Ask for a hold while the model's first reply is still coming."""
    original = provider.stream

    async def stream(request, cancel=None):
        if not provider.requests:
            agent.hold()
        async for event in original(request, cancel):
            yield event

    provider.stream = stream


def go_on_at_each_hold(agent):
    """Record each hold and go on at once, as a person pressing go on would."""
    holds = []

    def sink(event):
        kind = event.get("kind", event)
        if kind.get("type") == "task_held":
            holds.append(kind)
            asyncio.get_running_loop().call_soon(agent.go_on)

    agent.event_sink = sink
    return holds


def started(session):
    return [kind["call_id"] for kind in kinds(session, "tool_started")]


async def test_a_hold_lets_the_running_step_end_and_nothing_new_starts_until_go_on(tmp_path):
    agent, provider, session, workspace, _ = setup(tmp_path, [write("a.txt", "c1"), answer()])
    hold_during_first_reply(agent, provider)
    task = asyncio.create_task(agent.run_task("write a"))
    await until(session, "task_held")
    (held,) = kinds(session, "task_held")
    assert held["point"] == "call" and held["by"] == "you" and held["call_id"] == "c1"
    assert held["next"] == "Write a.txt" and held["rule"] == ""
    assert held["not_held"] == ["subagents", "background commands"]
    await asyncio.sleep(0.1)
    assert not (workspace / "a.txt").exists() and len(provider.requests) == 1
    agent.go_on()
    report = await asyncio.wait_for(task, 3)
    assert report["stop"] == "completed" and (workspace / "a.txt").read_text() == "a.txt"
    assert kinds(session, "task_resumed") == [{"type": "task_resumed", "how": "go_on"}]
    session.close()


async def test_esc_while_held_stops_the_task_at_once(tmp_path):
    agent, provider, session, workspace, _ = setup(tmp_path, [write("a.txt", "c1"), answer()])
    hold_during_first_reply(agent, provider)
    cancel = asyncio.Event()
    task = asyncio.create_task(agent.run_task("write a", cancel))
    await until(session, "task_held")
    cancel.set()
    report = await asyncio.wait_for(task, 1)
    assert report["stop"] == "cancelled" and not (workspace / "a.txt").exists()
    assert not kinds(session, "task_resumed") and started(session) == []
    session.close()


async def test_one_step_runs_exactly_one_call_and_holds_again(tmp_path):
    two = [
        {
            "type": "tool_call",
            "call": {"id": "b", "name": "write", "arguments": {"path": "b.txt", "content": "b"}},
        },
        {
            "type": "tool_call",
            "call": {"id": "c", "name": "write", "arguments": {"path": "c.txt", "content": "c"}},
        },
        {"type": "done", "stop": {"kind": "tool_use"}},
    ]
    agent, provider, session, workspace, _ = setup(tmp_path, [write("a.txt", "a"), two, answer()])
    hold_during_first_reply(agent, provider)
    task = asyncio.create_task(agent.run_task("write three files"))
    await until(session, "task_held")
    agent.step()
    # a runs; the next model turn is due, so it holds before that turn.
    await until(session, "task_held", 2)
    assert started(session) == ["a"] and len(provider.requests) == 1
    assert kinds(session, "task_held")[1]["point"] == "turn"
    agent.step()
    # The model turn before the call, then exactly one call: b, not c.
    await until(session, "task_held", 3)
    third = kinds(session, "task_held")[2]
    assert started(session) == ["a", "b"] and third["point"] == "call" and third["call_id"] == "c"
    assert not (workspace / "c.txt").exists()
    agent.go_on()
    report = await asyncio.wait_for(task, 3)
    assert report["stop"] == "completed" and started(session) == ["a", "b", "c"]
    assert [kind["how"] for kind in kinds(session, "task_resumed")] == [
        "one_step",
        "one_step",
        "go_on",
    ]
    session.close()


RULES = {
    "next_command": (
        {"kind": "next_command"},
        [write("a.txt", "w"), shell("echo hi", "s1"), shell("echo again", "s2")],
        [("call", "s1", "rule")],
    ),
    "command_again": (
        {"kind": "command_again", "subject": "echo hi"},
        [shell("echo other", "s1"), shell("echo  hi", "s2")],
        [("call", "s2", "rule")],
    ),
    "change_file": (
        {"kind": "change_file", "subject": "a.txt"},
        [call("read", {"path": "a.txt"}, "r"), write("b.txt", "w1"), write("a.txt", "w2")],
        [("call", "w2", "rule")],
    ),
    "change_folder": (
        {"kind": "change_folder", "subject": "src"},
        [write("top.txt", "w1"), write("src/x.py", "w2")],
        [("call", "w2", "rule")],
    ),
    "fails": (
        {"kind": "fails", "subject": "false", "value": 2},
        [shell("false", "f1"), shell("echo ok", "o"), shell("false", "f2"), write("a.txt", "w")],
        [("turn", "", "rule")],
    ),
    "before_end": ({"kind": "before_end"}, [write("a.txt", "w")], [("end", "", "rule")]),
    "budget_steps": (
        {"kind": "budget_steps", "value": 2},
        [write("x1.txt", "w1"), write("x2.txt", "w2"), write("x3.txt", "w3")],
        [("call", "w3", "budget")],
    ),
    "budget_calls": (
        {"kind": "budget_calls", "value": 2},
        [write("a.txt", "w1"), write("b.txt", "w2")],
        [("turn", "", "budget")],
    ),
}


@pytest.mark.parametrize("name", list(RULES))
async def test_each_rule_kind_holds_at_the_right_point_and_not_before(tmp_path, name):
    rule, replies, expected = RULES[name]
    agent, _, session, workspace, _ = setup(tmp_path, [*replies, answer()])
    (workspace / "a.txt").write_text("old")
    (workspace / "src").mkdir()
    holds = go_on_at_each_hold(agent)
    revision = await agent.set_hold_rules([{"id": "r1", **rule}])
    assert revision == 1
    (changed,) = kinds(session, "hold_rules_changed")
    assert changed["revision"] == 1 and changed["rules"][0]["kind"] == rule["kind"]
    report = await agent.run_task("work")
    assert report["stop"] == "completed", report
    assert [(hold["point"], hold["call_id"], hold["by"]) for hold in holds] == expected
    assert all(hold["rule"] == "r1" for hold in holds)
    # Held before that call: the calls before it ran, it had not started.
    held = holds[0]["call_id"]
    if held:
        position = started(session).index(held)
        assert [kind["call_id"] for kind in kinds(session, "task_held")] == [held]
        assert started(session)[:position] == [
            reply[0]["call"]["id"] for reply in replies[:position]
        ]
    session.close()


async def test_a_budget_of_agent_time_holds_once_it_is_spent(tmp_path):
    agent, provider, session, _, _ = setup(tmp_path, [write("a.txt", "w1"), write("b.txt", "w2")])
    original = provider.stream

    async def slow(request, cancel=None):
        await asyncio.sleep(0.08)
        async for event in original(request, cancel):
            yield event

    provider.stream = slow
    holds = go_on_at_each_hold(agent)
    await agent.set_hold_rules([{"id": "t", "kind": "budget_time", "value": 50}])
    assert (await agent.run_task("work"))["stop"] == "completed"
    assert [(hold["point"], hold["call_id"], hold["by"], hold["rule"]) for hold in holds] == [
        ("call", "w1", "budget", "t")
    ]
    session.close()


async def test_rules_that_need_signs_ask_the_checker_they_were_given(tmp_path):
    agent, _, session, _, _ = setup(
        tmp_path, [write("a.txt", "w1"), write("b.txt", "w2"), write("c.txt", "w3"), answer()]
    )
    holds = go_on_at_each_hold(agent)
    seen = []

    def untested(rule):
        def check(action, counts):
            seen.append((counts.point, counts.calls))
            if action is not None and len(counts.changed) >= rule["value"]:
                return f"{len(counts.changed)} files changed with no test run since"
            return None

        return check

    agent.holds.checkers["untested"] = untested
    await agent.set_hold_rules([{"id": "u", "kind": "untested", "value": 2}])
    assert (await agent.run_task("work"))["stop"] == "completed"
    assert [(hold["point"], hold["call_id"], hold["by"]) for hold in holds] == [
        ("call", "w3", "untested")
    ]
    assert holds[0]["why"] == "2 files changed with no test run since"
    assert ("call", 2) in seen
    session.close()


async def test_held_time_does_not_count_toward_the_task_time_limit(tmp_path):
    agent, provider, session, workspace, _ = setup(
        tmp_path, [write("a.txt", "c1"), answer()], limits={"max_task_duration_ms": 400}
    )
    hold_during_first_reply(agent, provider)
    task = asyncio.create_task(agent.run_task("write a"))
    await until(session, "task_held")
    await asyncio.sleep(0.8)
    assert not task.done()
    agent.go_on()
    report = await asyncio.wait_for(task, 3)
    assert report["stop"] == "completed" and (workspace / "a.txt").exists()
    session.close()


async def test_a_question_open_when_a_hold_is_asked_for_finishes_first(tmp_path):
    agent, _, session, workspace, _ = setup(
        tmp_path, [write("a.txt", "c1"), write("b.txt", "c2"), answer()]
    )
    asked, answer_now = asyncio.Event(), asyncio.Event()

    async def approve(request):
        asked.set()
        await answer_now.wait()
        return {"decision": "approve", "scope": "once"}

    agent.approver = approve
    task = asyncio.create_task(agent.run_task("write two"))
    await asyncio.wait_for(asked.wait(), 2)
    agent.hold()
    await asyncio.sleep(0.1)
    # The question stays open, unanswered and not withdrawn; nothing holds yet.
    assert not kinds(session, "task_held") and not kinds(session, "approval_resolved")
    answer_now.set()
    await until(session, "task_held")
    (held,) = kinds(session, "task_held")
    assert held["point"] == "turn" and (workspace / "a.txt").exists()
    assert not (workspace / "b.txt").exists()
    (resolved,) = kinds(session, "approval_resolved")
    assert resolved["response"]["decision"] == "approve"
    agent.go_on()
    assert (await asyncio.wait_for(task, 3))["stop"] == "completed"
    session.close()


async def test_holds_never_count_as_declines_and_declines_count_as_before(tmp_path):
    replies = [write(f"{name}.txt", name) for name in "abcd"]
    agent, _, session, workspace, _ = setup(tmp_path, [*replies, answer()])
    agent.approver = lambda request: False
    holds = go_on_at_each_hold(agent)
    await agent.set_hold_rules([{"id": "all", "kind": "change_folder", "subject": "."}])
    report = await agent.run_task("write four")
    # Each write held first; the person went on; the question was then declined.
    assert report["stop"] == "declined"
    assert [hold["call_id"] for hold in holds] == ["a", "b", "c"]
    rejected = [
        kind
        for kind in kinds(session, "approval_resolved")
        if kind["response"]["decision"] == "reject"
    ]
    assert len(rejected) == 3 and not any((workspace / f"{name}.txt").exists() for name in "abcd")
    session.close()


async def test_hold_rules_are_checked_and_each_change_has_a_revision(tmp_path):
    agent, _, session, _, _ = setup(tmp_path, [])
    for bad in (
        [{"id": "x", "kind": "teleport"}],
        [{"id": "", "kind": "before_end"}],
        [{"id": "x", "kind": "fails", "value": 0}],
        [{"id": "x", "kind": "before_end"}, {"id": "x", "kind": "next_command"}],
        [{"id": "x", "kind": "before_end", "action": "explode"}],
    ):
        with pytest.raises(GearFifthError) as refused:
            await agent.set_hold_rules(bad)
        assert refused.value.code == "invalid_arguments"
    assert await agent.set_hold_rules([{"id": "a", "kind": "before_end"}]) == 1
    assert await agent.set_hold_rules([]) == 2
    assert [kind["revision"] for kind in kinds(session, "hold_rules_changed")] == [1, 2]
    rules = kinds(session, "hold_rules_changed")[0]["rules"]
    assert rules == [
        {
            "id": "a",
            "kind": "before_end",
            "subject": "",
            "action": "hold",
            "value": None,
            "on": True,
        }
    ]
    with pytest.raises(GearFifthError) as refused:
        agent.hold()
    assert refused.value.code == "busy"
    session.close()


async def test_a_session_saved_while_held_resumes_not_held_with_a_notice(tmp_path):
    agent, provider, session, workspace, _ = setup(tmp_path, [answer()])
    await agent.set_hold_rules([{"id": "end", "kind": "before_end"}])
    # As if Gear Fifth ended while a task was held: the journal stops at the hold.
    start = session.append({"type": "user_message", "text": "write a"})
    session.append(
        {"type": "task_held", "point": "turn", "by": "you", "rule": "", "call_id": "", "next": ""}
    )
    assert start["seq"] > 0
    agent.close()
    resumed = Agent(
        agent.config, workspace, provider, agent.tools, session, None, lambda request: True
    )
    await resumed.initialize()
    (after,) = kinds(session, "task_resumed")
    assert after == {"type": "task_resumed", "how": "go_on", "after": "session_resumed"}
    assert "was held when it was saved" in kinds(session, "warning")[-1]["message"]
    assert resumed.holds.held is None and not resumed.holds.requested
    # Rules last for the session, so they come back with it.
    assert [rule["id"] for rule in resumed.holds.rules] == ["end"]
    assert resumed.holds.revision == 1
    resumed.close()
    session.close()


async def test_the_runtime_routes_hold_go_on_step_and_rules_to_the_session(tmp_path):
    from gearfifth.runtime import Runtime

    agent, provider, session, workspace, _ = setup(tmp_path, [write("a.txt", "c1"), answer()])
    runtime = object.__new__(Runtime)
    runtime._closed, runtime.agent = False, agent
    assert await runtime.set_rules([{"id": "n", "kind": "next_command"}]) == 1
    original = provider.stream

    async def stream(request, cancel=None):
        if not provider.requests:
            runtime.hold()
        async for event in original(request, cancel):
            yield event

    provider.stream = stream
    task = asyncio.create_task(agent.run_task("write a"))
    await until(session, "task_held")
    runtime.step()
    await until(session, "task_held", 2)  # the one call ran; it holds again
    runtime.resume()
    assert (await asyncio.wait_for(task, 3))["stop"] == "completed"
    assert [kind["how"] for kind in kinds(session, "task_resumed")] == ["one_step", "go_on"]
    runtime.resume()  # nothing holds: nothing happens
    runtime._closed = True
    with pytest.raises(GearFifthError) as refused:
        runtime.hold()
    assert refused.value.code == "session_closed" and (workspace / "a.txt").exists()
    session.close()
