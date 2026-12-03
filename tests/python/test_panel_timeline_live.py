"""Branch controls carry the exact instance and task that the user saw."""

from copy import deepcopy

import pytest
from test_panel_timeline_graph import Controls, source
from test_terminal_panel import ALL, find, panel_for, press, texts

from gearfifth.panel_controls import Result


class LiveControls(Controls):
    def control_timeline(self, session, verb, task, instance):
        self.actions.append((session, verb, task, instance))
        return Result(True, "Requested")

    def prepare_timeline_task(self, session, action):
        self.actions.append((session, action))
        return Result(True, "Prepared")


def publish(controls, *, state, task=17, instance="agent-blue"):
    graph = deepcopy(controls.data)
    head = next(h for h in graph["heads"] if h["session"] == "blue")
    head.update(status="open", live={"state": state, "task_seq": task, "instance": instance})
    controls.data = graph
    controls.notify(Result(True, "", graph))


def branches():
    controls = LiveControls(source())
    panel, _, _, _ = panel_for(ALL["idle"], controls=controls)
    panel.enter()
    press(panel, "g", "l")
    publish(controls, state="running")
    frame = panel.drawn(42, 16)
    panel.click(frame.targets.at(8, find(frame, "blue")).action)
    return panel, controls


def test_controls_act_only_on_the_selected_live_instance_and_parked_heads_still_open():
    panel, controls = branches()
    assert panel.view.chosen == "head:blue" and not controls.actions
    frame = panel.drawn(42, 16)
    assert "Task #17  Running" in "\n".join(texts(frame))
    panel.click(frame.targets.at(4, find(frame, "h Hold")).action)
    publish(controls, state="held")
    frame = panel.drawn(42, 16)
    assert ". Step" in "\n".join(texts(frame)) and "r Resume" in "\n".join(texts(frame))
    press(panel, ".", "r")
    assert controls.actions == [
        ("blue", "hold", 17, "agent-blue"),
        ("blue", "step", 17, "agent-blue"),
        ("blue", "resume", 17, "agent-blue"),
    ]
    press(panel, "down", "enter")
    assert controls.actions[-1] == ("open", "pink")


def test_parked_and_managed_approval_actions_can_be_clicked_or_selected_with_the_keyboard():
    panel, controls = branches()
    press(panel, "down")
    frame = panel.drawn(42, 16)
    panel.click(frame.targets.at(4, find(frame, "t Assign task")).action)
    assert controls.actions == [("pink", "assign")]
    graph = deepcopy(controls.data)
    blue = graph["heads"][1]
    blue.update(run_state="approval", can_review=True)
    controls.data = graph
    controls.notify(Result(True, "", graph))
    press(panel, "up", "a", "h")
    frame = panel.drawn(42, 16)
    assert "a Review approval" in "\n".join(texts(frame))
    assert controls.actions == [("pink", "assign"), ("blue", "review")]
    done = deepcopy(graph)
    done["heads"][1].update(
        live=None,
        status="saved",
        can_review=False,
        run_state="completed",
        run_task="Try a smaller sidebar",
        run_detail="Updated the sidebar and wrote its tests.",
    )
    controls.data = done
    controls.notify(Result(True, "", done))
    frame = panel.drawn(42, 16)
    assert "Completed" in "\n".join(texts(frame)) and "Updated the sidebar" in "\n".join(
        texts(frame)
    )
    assert "Try a smaller sidebar" in "\n".join(texts(frame))
    assert "t Assign task" in "\n".join(texts(frame))


def test_pending_hold_can_resume_and_stop_requires_confirmation_for_the_same_turn():
    panel, controls = branches()
    publish(controls, state="holding")
    press(panel, "r", "x")
    frame = panel.drawn(42, 16)
    assert "Stop task #17?" in "\n".join(texts(frame))
    confirm = frame.targets.at(3, find(frame, "y Stop task")).action
    assert controls.actions == [("blue", "resume", 17, "agent-blue")]
    press(panel, "escape")
    assert panel.view.graph_heads == "*" and panel.view.graph_stop is None
    panel.click(confirm)
    assert len(controls.actions) == 1
    press(panel, "x")
    publish(controls, state="running", task=24)
    panel.click(confirm)
    assert len(controls.actions) == 1
    press(panel, "x", "y")
    assert controls.actions[-1] == ("blue", "stop", 24, "agent-blue")


@pytest.mark.parametrize(
    ("next_state", "next_task", "next_instance"),
    [("running", 23, "agent-blue"), ("running", 17, "new-agent"), ("waiting", 17, "agent-blue")],
)
def test_stale_buttons_and_keyboard_receipts_cannot_act_on_the_next_turn_or_an_approval(
    next_state, next_task, next_instance
):
    panel, controls = branches()
    frame = panel.drawn(42, 16)
    old = frame.targets.at(4, find(frame, "h Hold")).action
    publish(controls, state=next_state, task=next_task, instance=next_instance)
    # The data reached the panel between the render and the key press / button release.
    panel.act(("graph-control-key", "hold"))
    panel.click(old)
    assert not controls.actions
    frame = panel.drawn(42, 16)
    if next_state == "waiting":
        assert "Answer in its terminal" in "\n".join(texts(frame))
        assert not any(target.action[0] == "graph-control" for target in frame.targets)
        press(panel, "h", ".", "r")
        assert not controls.actions
    else:
        press(panel, "h")
        assert controls.actions == [("blue", "hold", next_task, next_instance)]
