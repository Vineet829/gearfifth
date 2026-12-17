"""The Activity panel's controls reach the hold gate, the rules, notes, the agent's
facts and a task's record. Every model reply comes from test_core's scripted provider;
no test reaches a model server or the network."""

import asyncio
import os
import stat
import threading

from test_agent_hold import kinds, until, write
from test_core import answer, setup

from gearfifth.activity import ActivityModel
from gearfifth.core import Agent
from gearfifth.panel_controls import PanelControls
from gearfifth.runtime import Runtime


def runtime_for(agent, session):
    """The session's runtime around an agent made by test_core.setup."""
    runtime = object.__new__(Runtime)
    runtime._closed, runtime.agent, runtime.session = False, agent, session
    runtime.config, runtime.tools = agent.config, agent.tools
    runtime.warnings, runtime.notices, runtime.extensions = [], [], None
    return runtime


def held_in_first_reply(agent, provider, act):
    original = provider.stream

    async def stream(request, cancel=None):
        if not provider.requests:
            act()
        async for event in original(request, cancel):
            yield event

    provider.stream = stream


async def test_a_hold_through_the_panel_holds_the_agent_and_the_model_shows_it(tmp_path):
    agent, provider, session, workspace, _ = setup(
        tmp_path, [write("a.txt", "c1"), write("b.txt", "c2"), answer()]
    )
    model = ActivityModel()
    agent.event_sink = model.feed
    controls = PanelControls(runtime_for(agent, session))
    assert controls.hold().words == "Nothing is running"
    results = []
    held_in_first_reply(agent, provider, lambda: results.append(controls.hold()))
    task = asyncio.create_task(agent.run_task("write two"))
    await until(session, "task_held")
    assert results[0].ok and results[0].words == "Holds once the running step ends."
    hold = model.snapshot(model_now(session)).hold
    assert hold is not None and hold.state == "held" and hold.by == "you"
    stepped = controls.step()
    assert stepped.ok and stepped.words == "One step, then it holds again."
    await until(session, "task_held", 2)
    assert (workspace / "a.txt").exists() and not (workspace / "b.txt").exists()
    went = controls.resume()
    assert went.ok and went.words == "Going on."
    assert (await asyncio.wait_for(task, 3))["stop"] == "completed"
    assert model.snapshot(model_now(session)).hold is None
    assert controls.resume().words == "Nothing is held"
    session.close()


def model_now(session):
    return session.events[-1]["ts_ms"] + 1


async def test_a_question_open_keeps_hold_and_step_from_the_panel(tmp_path):
    agent, _, session, _, _ = setup(tmp_path, [write("a.txt", "c1"), answer()])
    controls = PanelControls(runtime_for(agent, session))
    asked, release = asyncio.Event(), asyncio.Event()

    async def approve(request):
        asked.set()
        await release.wait()
        return {"decision": "approve", "scope": "once"}

    agent.approver = approve
    task = asyncio.create_task(agent.run_task("write a"))
    await asyncio.wait_for(asked.wait(), 2)
    for refused in (controls.hold(), controls.step()):
        assert not refused.ok and refused.words == "A question is open: answer it first"
    release.set()
    assert (await asyncio.wait_for(task, 3))["stop"] == "completed"
    assert not kinds(session, "task_held")
    session.close()


async def test_rules_are_added_turned_off_and_removed_and_the_runtime_keeps_them(tmp_path):
    agent, _, session, _, _ = setup(tmp_path, [])
    model = ActivityModel()
    agent.event_sink = model.feed
    controls = PanelControls(runtime_for(agent, session))
    added = controls.add_rule("change_file", "src/names.py")
    assert added.ok and added.words == "Holds before any change to src/names.py."
    second = controls.add_rule("fails", "pytest -q")
    assert second.words == "Holds when pytest -q fails 2 times."
    await until(session, "hold_rules_changed", 2)
    first_id = added.value["id"]
    assert [rule["kind"] for rule in agent.holds.rules] == ["change_file", "fails"]
    off = controls.toggle_rule(first_id)
    assert off.ok and off.words == "Off: holds before any change to src/names.py."
    assert agent.holds.rules[0]["on"] is False
    gone = controls.remove_rule(second.value["id"])
    assert gone.ok and gone.words == "Removed: holds when pytest -q fails 2 times."
    assert not controls.remove_rule("nothing-like-it").ok
    bad = controls.add_rule("teleport", "x")
    assert not bad.ok and "Unknown hold rule kind" in bad.words
    await until(session, "hold_rules_changed", 4)
    assert [kind["revision"] for kind in kinds(session, "hold_rules_changed")] == [1, 2, 3, 4]
    assert agent.holds.revision == 4 and controls.set_rules([]).value == 5
    await until(session, "hold_rules_changed", 5)
    # The model learns the rules from the events, as the runtime has them.
    assert [rule.id for rule in model.snapshot(model_now(session)).rules] == []
    session.close()


async def test_removing_the_fence_does_not_approve_a_waiting_edit(tmp_path):
    from gearfifth.hold_rules import register

    agent, _, session, workspace, _ = setup(tmp_path, [write("a.txt", "c1"), answer()])
    register(agent.holds)
    controls = PanelControls(runtime_for(agent, session))
    rule = controls.add_rule("fence", "look").value["id"]
    task = asyncio.create_task(agent.run_task("write a file"))
    await until(session, "task_held")
    assert kinds(session, "task_held")[0]["rule"] == rule
    assert controls.remove_rule(rule).ok
    await until(session, "hold_rules_changed", 2)
    assert not (workspace / "a.txt").exists() and not kinds(session, "task_resumed")
    assert controls.resume().ok
    assert (await asyncio.wait_for(task, 3))["stop"] == "completed"
    assert (workspace / "a.txt").exists()
    session.close()


async def test_fence_tracks_the_enabled_rule_and_removal_survives_reopening(tmp_path):
    agent, provider, session, workspace, _ = setup(tmp_path, [])
    model = ActivityModel()
    agent.event_sink = model.feed
    controls = PanelControls(runtime_for(agent, session))
    first = controls.add_rule("fence", "look").value["id"]
    await until(session, "hold_rules_changed", 1)
    assert model.snapshot(model_now(session)).reach.fence == "look"
    assert not controls.add_rule("fence", "files").ok
    assert controls.toggle_rule(first).ok
    await until(session, "hold_rules_changed", 2)
    assert not model.snapshot(model_now(session)).reach.fence
    second = controls.add_rule("fence", "files").value["id"]
    assert not controls.toggle_rule(first).ok
    assert controls.remove_rule(second).ok
    assert controls.remove_rule(first).ok
    third = controls.add_rule("fence", "outside").value["id"]
    assert third not in {first, second}
    assert not controls.remove_rule(first).ok
    assert controls.remove_rule(third).ok
    await until(session, "hold_rules_changed", 7)
    assert not model.snapshot(model_now(session)).rules
    agent.close()
    resumed = Agent(
        agent.config, workspace, provider, agent.tools, session, None, lambda request: True
    )
    await resumed.initialize()
    assert resumed.holds.revision == 7 and not resumed.holds.rules
    resumed.close()


async def test_a_note_reaches_the_agent_as_a_correction_with_its_step_in_front(tmp_path):
    agent, provider, session, _, _ = setup(tmp_path, [write("a.txt", "c1"), answer()])
    controls = PanelControls(runtime_for(agent, session))
    assert controls.note("0:22, Edited names.py +14 −9", "Keep the old name").words == (
        "Nothing is running"
    )
    sent = []
    held_in_first_reply(
        agent,
        provider,
        lambda: sent.append(controls.note("0:22, Edited names.py +14 −9", "Keep the old name")),
    )
    assert (await agent.run_task("rename"))["stop"] == "completed"
    assert sent[0].ok and sent[0].words == (
        "Sent to the agent as a correction; it reads it before its next step."
    )
    (steering,) = kinds(session, "user_steering")
    assert (
        steering["text"] == "[Note from you about 0:22, Edited names.py +14 −9] Keep the old name"
    )
    assert "Keep the old name" in str(provider.requests[-1]["messages"])
    session.close()


async def test_the_controls_answer_from_another_thread_too(tmp_path):
    agent, _, session, _, _ = setup(tmp_path, [])
    controls = PanelControls(runtime_for(agent, session))
    results = []
    thread = threading.Thread(target=lambda: results.append(controls.add_rule("before_end", "")))
    thread.start()
    while thread.is_alive():
        await asyncio.sleep(0.01)
    assert results[0].ok and agent.holds.rules[0]["kind"] == "before_end"
    session.close()


async def test_the_agents_facts_are_short_words_and_cheap(tmp_path):
    agent, _, session, _, _ = setup(tmp_path, [answer()])
    controls = PanelControls(runtime_for(agent, session))
    await agent.run_task("hello")
    facts = controls.agent_facts()
    assert facts.ok
    value = facts.value
    assert value["model"] == "scripted/test" and value["mode"] == "Build"
    assert value["permissions"] == "Ask" and value["strict"] == "off"
    assert value["sandbox"] == "not in use" and value["limits"] == "50 model calls · 30:00"
    assert value["context"] == "100 of 100k tokens (0%)"
    assert value["tools"].startswith(str(len(value["tool_names"])) + " ")
    for key in ("mcp", "language_servers", "skills", "hooks", "instructions", "subagents"):
        assert isinstance(value[key], list), key
    assert value["memory"] in {"on · 0 sources", "off"}
    assert all(isinstance(item, (str, list)) for item in value.values())
    session.close()


async def test_a_tasks_record_is_written_beside_the_session_without_output(tmp_path):
    agent, _, session, workspace, _ = setup(
        tmp_path,
        [
            [
                {
                    "type": "tool_call",
                    "call": {
                        "id": "s",
                        "name": "shell",
                        "arguments": {"command": "echo SECRET-$((40+2))"},
                    },
                },
                {"type": "done", "stop": {"kind": "tool_use"}},
            ],
            write("a.txt", "w"),
            answer("All done"),
        ],
    )
    controls = PanelControls(runtime_for(agent, session))
    await agent.run_task("Say something and write a")
    task_seq = kinds_with_seq(session, "user_message")[0]
    saved = controls.export_task(task_seq)
    assert saved.ok, saved.words
    path = saved.value
    assert os.path.dirname(path) == str(session.path.parent)
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
    text = open(path, encoding="utf-8").read()
    assert text.startswith("# Say something and write a\n")
    assert "Run: echo SECRET-$((40+2))" in text and "Write a.txt · done" in text
    # Neither the command's output, the file's content nor the reply is in the record.
    assert "SECRET-42" not in text and "a.txt\n" not in text and "All done" not in text
    again = controls.export_task(task_seq)
    assert again.ok and again.value != path
    assert not controls.export_task(99999).ok
    session.close()


def kinds_with_seq(session, name):
    return [event["seq"] for event in session.events if event["kind"]["type"] == name]


async def test_what_comes_later_says_so(tmp_path):
    agent, _, session, _, _ = setup(tmp_path, [])
    controls = PanelControls(runtime_for(agent, session))
    for result in (
        await controls.compare(1),
        await controls.show_compare(1, "a.txt"),
        await controls.restore_plan(1),
        await controls.restore_to(1),
    ):
        assert not result.ok and result.words == "Not available yet."
    session.close()
