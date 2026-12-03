"""The hold gate on its own: what holds, what is recorded, and time while held."""

import asyncio

from gearfifth.core.holds import HoldGate


def gate_with_journal():
    recorded = []

    async def record(kind):
        recorded.append(kind)
        return {"kind": kind}

    return HoldGate(record), recorded


async def test_held_time_is_left_out_of_agent_time_and_of_the_time_limit():
    gate, recorded = gate_with_journal()
    gate.begin_task()
    gate.request()
    cancel = asyncio.Event()
    loop = asyncio.get_running_loop()
    began = loop.time()
    limit = asyncio.create_task(gate.sleep_active(0.15))
    holding = asyncio.create_task(gate.point("turn", cancel, gate.counts("turn")))
    await asyncio.sleep(0.3)
    assert gate.held is not None and not limit.done()
    gate.resume()
    await holding
    await limit
    # 0.3 s held, then 0.15 s of agent time.
    assert loop.time() - began >= 0.44
    assert gate.active_ms() < 250
    assert [kind["type"] for kind in recorded] == ["task_held", "task_resumed"]
    gate.end_task()


async def test_a_stop_while_held_ends_the_hold_without_going_on():
    gate, recorded = gate_with_journal()
    gate.begin_task()
    gate.request()
    cancel = asyncio.Event()
    holding = asyncio.create_task(gate.point("turn", cancel, gate.counts("turn")))
    await asyncio.sleep(0.05)
    cancel.set()
    await asyncio.wait_for(holding, 1)
    assert gate.held is None and [kind["type"] for kind in recorded] == ["task_held"]
    gate.end_task()
    assert not gate.requested and gate.credits == 0


async def test_rules_are_normalized_and_spent_rules_stay_spent_while_unchanged():
    gate, _ = gate_with_journal()
    rules, revision = gate.set_rules(
        [{"id": "n", "kind": "next_command"}, {"id": "f", "kind": "fails", "subject": "pytest"}]
    )
    assert revision == 1
    assert rules[1] == {
        "id": "f",
        "kind": "fails",
        "subject": "pytest",
        "action": "hold",
        "value": 2,
        "on": True,
    }
    gate.begin_task()
    cancel = asyncio.Event()
    action = {"call": {"id": "c", "name": "shell", "arguments": {"command": "ls"}}}
    action.update(effects=["execute"], targets=[])
    asyncio.get_running_loop().call_later(0.05, gate.resume)
    await gate.point("call", cancel, gate.counts("call"), action=action, call_id="c")
    gate.set_rules([*rules, {"id": "t", "kind": "before_end"}])
    # Sent again unchanged, the next-command rule stays spent.
    await asyncio.wait_for(
        gate.point("call", cancel, gate.counts("call"), action=action, call_id="d"), 0.5
    )
    gate.end_task()


def test_a_sessions_tasks_may_run_on_different_event_loops():
    gate, _ = gate_with_journal()

    async def task():
        gate.begin_task()
        await asyncio.wait_for(gate.sleep_active(0.01), 1)
        gate.end_task()

    asyncio.run(task())
    asyncio.run(task())


async def test_the_steps_reach_the_checkers_in_order_with_their_states():
    gate, _ = gate_with_journal()
    gate.begin_task()
    cancel = asyncio.Event()

    def action(call_id, command):
        call = {"id": call_id, "name": "shell", "arguments": {"command": command}}
        return {"call": call, "effects": ["execute"], "targets": []}

    async def ran(call_id, command, status):
        counts = gate.counts("call")
        await gate.point("call", cancel, counts, action=action(call_id, command), call_id=call_id)
        gate.after_call(call_id, status)

    await ran("c1", "pytest -q", "failed")
    await ran("c2", "ls", "success")
    gate.after_call("c3", "success")  # never prepared: not a step of this task
    facts = gate.counts("turn").facts
    assert [(fact.id, fact.state, fact.is_test) for fact in facts] == [
        ("c1", "failed", True),
        ("c2", "done", False),
    ]
    # The count of failed test runs takes only what a status says of the tests.
    assert gate.counts("call").failures["tests"] == 1
    await ran("t1", "cd web\nnpm test", "failed")
    assert gate.counts("call").failures["tests"] == 2
    await ran("t2", "pytest | tail", "failed")
    assert gate.counts("call").failures["tests"] == 2
    for number in range(450):
        await ran(f"n{number}", "ls", "success")
    facts = gate.counts("turn").facts
    assert len(facts) == 400 and facts[-1].id == "n449" and facts[0].id == "n50"
    gate.begin_task()
    assert gate.counts("turn").facts == ()
