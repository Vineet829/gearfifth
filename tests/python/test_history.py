import random

from gearfifth.core.delta import condensed, line_diff
from gearfifth.core.history import (
    NOT_RUN,
    UNKNOWN_OUTCOME,
    Conversation,
    answered,
    retention,
    summary_message,
)
from gearfifth.protocol import add_usage, message, recorded_attempt


def events(*kinds):
    return [{"seq": i + 1, "kind": kind} for i, kind in enumerate(kinds)]


def test_every_call_has_one_result_and_uncertainty_survives_resume():
    history = events(
        {"type": "user_message", "text": "work"},
        {
            "type": "assistant_message",
            "content": [
                {"type": "tool_use", "id": name, "name": "shell", "arguments": {}}
                for name in "abcd"
            ],
        },
        {"type": "tool_started", "call_id": "a"},
        {"type": "tool_finished", "result": {"call_id": "a", "status": "success", "output": "ok"}},
        {"type": "tool_call_rejected", "call_id": "b", "error": {"message": "denied"}},
        {"type": "tool_started", "call_id": "c"},
        {"type": "session_resumed", "uncertain": [{"call_id": "c"}]},
        {"type": "user_message", "text": "continue"},
    )
    conversation = Conversation.from_events(history)
    outputs = conversation.messages[2]["content"]
    assert [item["output"] for item in outputs] == [
        "ok",
        "Not run: denied",
        UNKNOWN_OUTCOME,
        NOT_RUN,
    ]
    assert conversation.messages[3] == message("assistant", "(stopped)")
    assert conversation.messages[4] == message("user", "continue")


def test_rewind_restores_notes_and_keeps_prior_tool_results():
    conversation = Conversation()
    conversation.begin_task(1, "one", "one")
    conversation.messages.append(message("assistant", "done"))
    conversation.add_note("files restored")
    conversation.begin_task(4, "two", "two")
    assert conversation.rewind() == 4
    conversation.begin_task(5, "three", "three")
    assert conversation.messages[-1]["content"][0]["text"] == "files restored"


def test_compaction_retains_requests_and_newest_task_without_thinking():
    conversation = Conversation()
    conversation.begin_task(1, "first", "first")
    conversation.messages.append(message("assistant", "done"))
    conversation.begin_task(4, "second", "second")
    conversation.messages.append(
        {
            "role": "assistant",
            "content": [
                {"type": "thinking", "thinking": "h", "signature": "s"},
                {"type": "text", "text": "answer"},
            ],
        }
    )
    conversation.compact("summary", 4)
    assert conversation.messages[0]["content"][1]["text"] == "second"
    assert conversation.messages[1] == message("assistant", "answer")
    assert "1. first" in conversation.messages[0]["content"][0]["text"]
    assert conversation.rewind() == 4
    assert len(conversation.messages) == 1
    assert len(conversation.messages[0]["content"]) == 1


def test_retention_bounds_utf8_and_preserves_first_latest():
    requests = ["é" * 1500] + [str(i) + "z" * 1000 for i in range(30)]
    kept = retention(requests)
    assert kept["shown"][0][2]
    assert kept["shown"][-1][0] == len(requests)
    assert len(summary_message(requests, "s").encode()) < 12500


def test_compaction_keeps_the_start_and_recent_corrections_verbatim():
    task = "Migration requirements\n" + "設計" * 400
    corrections = ["Use the staging database only", "Check these tables:\n" + "表" * 480 + "✅"]
    conversation = Conversation()
    conversation.begin_task(1, task, task + " ATTACHMENT")
    for text in corrections:
        conversation.correct(text)
    conversation.compact("work so far")
    summary = conversation.messages[0]["content"][0]["text"]
    excerpt = summary.split("1. ", 1)[1].split("\n[Your summary", 1)[0]
    assert excerpt.startswith("Migration requirements\n設計")
    assert "\n[Middle of this request omitted]\n" in excerpt
    assert excerpt.endswith(
        "\n\n".join("[User correction during this task]\n" + t for t in corrections)
    )
    assert len(excerpt.encode()) <= 2000
    assert "ATTACHMENT" not in summary
    assert "�" not in excerpt


def test_literal_correction_label_in_a_request_does_not_receive_steering_priority():
    task = "a" * 700 + "opening context" + "b" * 1700
    correction = "c" * 1450
    typed = task + "\n\n[User correction during this task]\n" + correction
    conversation = Conversation()
    conversation.begin_task(1, typed, typed)
    conversation.compact("S")
    literal = conversation.messages[0]["content"][0]["text"]
    assert "opening context" in literal and correction not in literal

    steered = Conversation()
    steered.begin_task(1, task, task)
    steered.correct(correction)
    steered.compact("S")
    assert correction in steered.messages[0]["content"][0]["text"]


def test_steering_after_full_mid_task_compaction_survives_replay_and_rewind():
    task = "🦊" * 601
    history = events(
        {"type": "user_message", "text": task},
        {"type": "conversation_compacted", "summary": "first", "mid_task": True},
        {"type": "user_steering", "task": 1, "text": "Keep the original table."},
        {"type": "steering_applied", "messages": [3]},
        {"type": "turn_ended", "stop": "completed"},
        {"type": "user_message", "text": "a second task"},
        {"type": "user_steering", "task": 6, "text": "Only for the second task."},
        {"type": "steering_applied", "messages": [7]},
        {"type": "turn_ended", "stop": "completed"},
        {"type": "conversation_rewound", "task": 6},
        {"type": "conversation_compacted", "summary": "second"},
    )
    replay = Conversation.from_events(history)
    live = Conversation()
    live.begin_task(1, task, task)
    live.compact("first", mid_task=True)
    live.correct("Keep the original table.")
    live.begin_task(6, "a second task", "a second task")
    live.correct("Only for the second task.")
    assert live.rewind() == 6
    live.compact("second")
    assert replay.messages == live.messages
    summary = replay.messages[0]["content"][0]["text"]
    assert "Keep the original table." in summary and "second task" not in summary
    assert replay.correction_bytes.keys() == {1}


def test_retained_list_counts_middle_and_range_notices_within_its_byte_limit():
    requests = ["界" * 665 + "a" for _ in range(7)]
    kept = retention(requests)
    numbered = summary_message(requests, "S").split("1. ", 1)[1].split("[Your summary", 1)[0]
    assert kept["bytes"] == len(("1. " + numbered).encode()) <= 12000
    assert kept["left_out"] == (2, 3)
    assert kept["shown"][0] == (1, requests[0], False)
    original = "界" * 666 + "ab"
    assert retention([original])["shown"] == [(1, original, False)]
    text = original + "界"
    _, excerpt, cut = retention([text])["shown"][0]
    assert cut and len(excerpt.encode()) <= 2000
    first, last = excerpt.split("\n[Middle of this request omitted]\n")
    assert text.startswith(first) and text.endswith(last)


def test_usage_includes_retries_and_keeps_missing_coverage():
    total = add_usage({}, recorded_attempt({"input_tokens": 999}, False))
    total = add_usage(total, recorded_attempt({"input_tokens": 80, "output_tokens": 20}, True))
    assert total["input_tokens"] + total["output_tokens"] == 1099
    assert total["coverage"] == {"attempts": 2, "incomplete_attempts": 1}
    legacy = add_usage(total, {"input_tokens": 4})
    assert "coverage" not in legacy
    missing = recorded_attempt(None, False)
    assert "input_tokens" not in missing and "output_tokens" not in missing


def test_bounded_myers_scripts_reconstruct_random_inputs():
    rng = random.Random(45)
    for _ in range(300):
        old = [rng.choice("abc") for _ in range(rng.randrange(20))]
        new = [rng.choice("abc") for _ in range(rng.randrange(20))]
        operations = line_diff(old, new, 40)
        assert operations is not None
        reconstructed = [
            new[y] if kind == "insert" else old[x] for kind, x, y in operations if kind != "delete"
        ]
        assert reconstructed == new
    assert line_diff(["x"] * 500, ["y"] * 500, 20) is None


def test_repeat_delta_preserves_line_ending_changes():
    base = "".join(f"{i}: a long source line\n" for i in range(200))
    assert "Same output" in condensed("first", base, base)
    changed = base.replace("100: a long", "100: a changed")
    diff = condensed("first", base, changed)
    assert "-100: a long" in diff and "+100: a changed" in diff
    final = condensed("first", base, base.rstrip("\n"))
    assert "No newline" in final


def test_compaction_mid_task_keeps_unsigned_reasoning_that_replay_needs():
    unsigned = [
        {"type": "thinking", "thinking": f"step {n}", "signature": "", "field": "reasoning_content"}
        for n in (1, 2)
    ]
    signed = {"type": "thinking", "thinking": "bound", "signature": "sig"}
    first = {"type": "tool_use", "id": "a", "name": "read", "arguments": {}}
    second = {"type": "tool_use", "id": "b", "name": "read", "arguments": {}}
    history = events(
        {"type": "user_message", "text": "earlier"},
        {"type": "assistant_message", "content": [{"type": "text", "text": "ok"}]},
        {"type": "turn_ended", "stop": "completed"},
        {"type": "user_message", "text": "work"},
        {"type": "assistant_message", "content": [unsigned[0], signed, first]},
        {"type": "tool_finished", "result": {"call_id": "a", "status": "success", "output": "1"}},
        {"type": "assistant_message", "content": [unsigned[1], second]},
        {"type": "tool_finished", "result": {"call_id": "b", "status": "success", "output": "2"}},
        {"type": "conversation_compacted", "summary": "S", "by": "system", "kept_from": 4},
    )
    messages = Conversation.from_events(history).messages
    # Signed thinking belongs to the old request prefix; unsigned reasoning stays.
    assert messages[1]["content"] == [unsigned[0], first]
    assert messages[3]["content"] == [unsigned[1], second]
    only = Conversation()
    only.messages = [{"role": "assistant", "content": [unsigned[0], signed]}]
    only.strip_thinking()
    assert only.messages[0]["content"] == [unsigned[0], {"type": "text", "text": "(no answer)"}]


def test_a_reply_no_adapter_would_send_gets_the_placeholder_answer():
    placeholder = {"type": "text", "text": "(no answer)"}
    unsigned = {"type": "thinking", "thinking": "plan", "signature": "", "field": "reasoning"}
    signed = {"type": "thinking", "thinking": "plan", "signature": "sig"}
    redacted = {"type": "redacted_thinking", "data": "opaque"}
    call = {"type": "tool_use", "id": "a", "name": "read", "arguments": {}}
    text = {"type": "text", "text": "ok"}
    assert answered([]) == [placeholder]
    assert answered([unsigned]) == [unsigned, placeholder]
    assert answered([{"type": "text", "text": ""}]) == [{"type": "text", "text": ""}, placeholder]
    # Anything an adapter sends keeps the reply as it is, as in 0.3.0.
    for blocks in ([signed], [redacted], [unsigned, call], [unsigned, text]):
        assert answered(blocks) == blocks
