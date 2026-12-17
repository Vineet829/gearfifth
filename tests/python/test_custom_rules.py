"""Rules created by the panels must have real, matching runtime behavior."""

import asyncio

import pytest

from gearfifth.activity import ActivityModel
from gearfifth.core.holds import HoldGate, normalize_rules
from gearfifth.custom_rules import CONDITIONS, Draft


@pytest.mark.parametrize("spec", CONDITIONS, ids=lambda spec: spec.key)
def test_every_offered_condition_produces_a_supported_rule(spec):
    draft = Draft()
    draft.choose(spec)
    draft.target = "src/a.py" if spec.target else ""
    for effect in ("hold", "tell"):
        draft.effect = effect
        if not (spec.pause if effect == "hold" else spec.notify):
            with pytest.raises(ValueError):
                draft.validate()
            continue
        kind, subject, value = draft.validate()
        rule = dict(id="r", action=effect, kind=kind, subject=subject, value=value)
        if kind == "watch":
            assert ActivityModel().watch(rule)
        else:
            assert normalize_rules([rule])[0]["value"] == value


@pytest.mark.parametrize(
    "target", ["", " ", "/tmp/a", "../a", "./src/../a", "*", "a\nb", "a" * 257]
)
def test_file_targets_are_exact_workspace_paths(target):
    with pytest.raises(ValueError):
        Draft(target=target).validate()


async def test_consecutive_failure_streak_resets_on_success_and_holds_only_at_threshold():
    gate = HoldGate()
    gate.set_rules([dict(id="streak", kind="consecutive_fails", subject="pytest", value=2)])
    gate.begin_task()
    cancel = asyncio.Event()
    for index, (command, status) in enumerate(
        [
            ("pytest", "failed"),
            ("pytest", "success"),
            ("pytest", "failed"),
            ("ls", "success"),
            ("pytest", "failed"),
        ]
    ):
        call = {"name": "shell", "arguments": {"command": command}, "id": str(index)}
        action = {"call": call, "effects": ["execute"], "targets": []}
        await asyncio.wait_for(
            gate.point("call", cancel, gate.counts("call"), action=action, call_id=str(index)), 1
        )
        gate.after_call(str(index), status)
    waiting = asyncio.create_task(gate.point("turn", cancel, gate.counts("turn")))
    await asyncio.sleep(0)
    assert gate.held["rule"] == "streak"
    gate.resume()
    await asyncio.wait_for(waiting, 1)
    await asyncio.wait_for(gate.point("turn", cancel, gate.counts("turn")), 1)
    gate.end_task()


@pytest.mark.parametrize(
    "kind,limit",
    [("budget_steps", 1), ("budget_time", 60000), ("budget_calls", 1), ("budget_context", 80)],
)
def test_limit_notifications_fire_once_each_task_without_pausing(kind, limit):
    model = ActivityModel()
    model.set_context_window(100)
    rule = dict(id="limit", action="tell", kind=kind, value=limit)
    model.feed({"seq": 1, "ts_ms": 1, "kind": {"type": "hold_rules_changed", "rules": [rule]}})
    for n in range(2):
        start = n * 100000 + 1000
        model.feed(
            {"seq": 2 + n * 3, "ts_ms": start, "kind": {"type": "user_message", "text": "go"}}
        )
        event = (
            {"type": "tool_finished", "result": {"call_id": "1", "status": "success"}}
            if kind == "budget_steps"
            else {"type": "assistant_message", "usage": {"input_tokens": 80}}
        )
        now = start + (60000 if kind == "budget_time" else 100)
        model.feed({"seq": 3 + n * 3, "ts_ms": now, "kind": event})
        shot = model.snapshot(now)
        assert shot.told.startswith("Reached ") and not shot.hold
        model.snapshot(now + 1)
        assert len(model.fires) == n + 1
        model.feed({"seq": 4 + n * 3, "ts_ms": now + 2, "kind": {"type": "turn_ended"}})


def test_reselecting_the_condition_preserves_edited_threshold_and_action():
    draft = Draft(condition="budget_steps", effect="tell", amount="42", choosing=True)
    draft.choose(draft.spec)
    assert not draft.choosing
    assert draft.effect == "tell" and draft.validate() == ("budget_steps", "", 42)


async def test_default_failure_threshold_pauses_before_the_runtime_repetition_stop(tmp_path):
    from test_agent_hold import go_on_at_each_hold, shell
    from test_core import answer, setup

    from gearfifth.custom_rules import BY_KEY

    draft = Draft()
    draft.choose(BY_KEY["consecutive_fails"])
    draft.target = "false"
    kind, subject, value = draft.validate()
    agent, _, session, *_ = setup(tmp_path, [shell("false", str(n)) for n in range(3)] + [answer()])
    try:
        holds = go_on_at_each_hold(agent)
        await agent.set_hold_rules([dict(id="limit", kind=kind, subject=subject, value=value)])
        report = await asyncio.wait_for(agent.run_task("run a failing command"), 5)
        assert [hold["rule"] for hold in holds] == ["limit"]
        assert report["stop"] == "repeated_failure"
    finally:
        agent.close()


def test_context_alert_and_limit_use_the_runtime_threshold_without_rounding_up():
    model = ActivityModel(context_window=1000)
    rule = dict(id="limit", action="tell", kind="budget_context", value=80)
    model.feed({"seq": 1, "ts_ms": 1, "kind": {"type": "hold_rules_changed", "rules": [rule]}})
    model.feed({"seq": 2, "ts_ms": 2, "kind": {"type": "user_message", "text": "go"}})
    for seq, used in enumerate((796, 799, 800), 3):
        model.feed(
            {
                "seq": seq,
                "ts_ms": seq,
                "kind": {"type": "assistant_message", "usage": {"input_tokens": used}},
            }
        )
        shot = model.snapshot(seq)
        assert shot.budgets[0].used == used // 10
        assert bool(shot.told) == (used == 800)
