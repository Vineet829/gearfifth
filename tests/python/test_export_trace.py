"""Selected historical tool outcomes omit every free-text payload."""

import pytest

from gearfifth.export import tool_trace
from gearfifth.protocol import GearFifthError


def event(seq, name, **fields):
    return {"seq": seq, "kind": {"type": name, **fields}}


def test_trace_keeps_step_numbers_helper_scope_and_no_private_payloads():
    prefix = [
        event(1, "user_message", text="PRIVATE request"),
        event(
            2,
            "tool_call_requested",
            call={"id": "p", "name": "task", "arguments": {"prompt": "PRIVATE input"}},
        ),
        event(3, "tool_started", call_id="p", tool="task", summary="PRIVATE summary"),
        event(
            4,
            "helper_tool_finished",
            parent_call_id="p",
            call={"id": "h", "name": "read"},
            result={"call_id": "h", "status": "success", "output": "PRIVATE result"},
        ),
        event(
            5,
            "tool_finished",
            result={"call_id": "p", "status": "success", "output": "PRIVATE parent"},
        ),
        event(6, "user_message", text="PRIVATE other task"),
        event(7, "tool_started", call_id="r", tool="run"),
        event(
            8,
            "tool_finished",
            result={
                "call_id": "r",
                "status": "success",
                "exit_code": 2,
                "output": "PRIVATE stderr",
            },
        ),
    ]
    assert tool_trace("demo", prefix, [8, 4, 8]) == (
        "# Tool trace for demo\n\n- Step 4 · task 1 · helper · read · success\n"
        "- Step 8 · task 2 · main · run · failed · exit 2\n"
    )
    assert "Step 5 · task 1 · main · task · success" in tool_trace("demo", prefix)
    with pytest.raises(GearFifthError, match="No recorded tool result at step 3, 9"):
        tool_trace("demo", prefix, [3, 4, 9])


def test_trace_marks_partial_and_legacy_facts_without_inventing_a_result():
    events = [
        event(1, "tool_started", call_id="old", tool=""),
        event(2, "tool_started", call_id="ongoing", tool="pending"),
    ]
    assert "No completed tool steps were recorded" in tool_trace("legacy", events)
    events.append(
        event(
            3,
            "tool_finished",
            result={
                "call_id": "old",
                "status": "failed",
                "output": "",
                "error": {"code": "timeout"},
            },
        )
    )
    assert (
        tool_trace("legacy", events)
        == "# Tool trace for legacy\n\n- Step 3 · task unknown · main · unknown · timed out\n"
    )
