"""Reconstruct complete model turns without replaying any side effect."""

from __future__ import annotations

import copy
import json
from pathlib import Path

from gearfifth.protocol import message

from .docs import LEFT_DOCS
from .docs import message_text as docs_message
from .observations import protected_results
from .plan import update_receipt
from .steering import correction_text

UNKNOWN_OUTCOME = (
    "Gear Fifth stopped while this tool call was running, so its outcome is unknown. "
    "It was not run again. Check the current state before you retry it."
)
NOT_RUN = "This tool call was not run: the session ended before it started."
STOPPED = "(stopped)"
NO_REPLY_TEXT = "(no answer)"


def cut_bytes(text: str, limit: int) -> str:
    return text.encode()[: max(0, limit)].decode("utf-8", "ignore")


def bound_thinking(block: dict) -> bool:
    """Signed or redacted thinking: valid only with the request prefix it came from."""
    return block["type"] == "redacted_thinking" or (
        block["type"] == "thinking" and bool(block.get("signature"))
    )


def answered(blocks: list[dict]) -> list[dict]:
    """An assistant turn that every adapter sends, so that turns keep alternating.

    Adapters send unsigned reasoning back only when asked to, and never send empty
    text. A reply that holds nothing else would drop out of later requests and
    leave two user turns in a row, so it gets the placeholder text, as an empty
    reply always has.
    """
    if any(
        block["type"] == "tool_use"
        or (block["type"] == "text" and block.get("text"))
        or bound_thinking(block)
        for block in blocks
    ):
        return blocks
    return [*blocks, {"type": "text", "text": NO_REPLY_TEXT}]


def push_user_text(messages: list[dict], text: str) -> None:
    if messages and messages[-1]["role"] == "user":
        messages[-1]["content"].append({"type": "text", "text": text})
    else:
        messages.append(message("user", text))


def close_stopped_tool_round(messages: list[dict]) -> None:
    if (
        messages
        and messages[-1]["role"] == "user"
        and any(block["type"] == "tool_result" for block in messages[-1]["content"])
    ):
        messages.append(message("assistant", STOPPED))


def user_text(text: str, attachments: list[dict], docs: dict | None = None) -> str:
    """What the model reads for a user's message; a docs question has its passages first."""
    text += "".join("\n\nAttached file: " + item["text"].rstrip() for item in attachments)
    return text if docs is None else docs_message(text, docs)


_REQUEST_BYTES = 2000
_REQUEST_LIST_BYTES = 12000
_MIDDLE_OMITTED = "\n[Middle of this request omitted]\n"


def _request_excerpt(text: str, correction_bytes: int) -> tuple[str, bool]:
    data = text.encode()
    if len(data) <= _REQUEST_BYTES:
        return text, False
    room = _REQUEST_BYTES - len(_MIDDLE_OMITTED.encode())
    # Normally show both ends equally. Give applied steering more of the space
    # when needed, while keeping the opening of the original task recognizable.
    head = min(room // 2, max(128, room - correction_bytes))
    first = data[:head].decode("utf-8", "ignore")
    last = data[-(room - head) :].decode("utf-8", "ignore")
    return first + _MIDDLE_OMITTED + last, True


def _omitted_requests(end: int) -> str:
    return f"[Requests 2 to {end} are left out.]\n" if end > 1 else ""


def retention(requests: list[str], correction_bytes: dict[int, int] | None = None) -> dict:
    if not requests:
        return {"shown": [], "left_out": None, "bytes": 0}
    corrections = correction_bytes or {}

    def entry(number):
        text, cut = _request_excerpt(requests[number - 1], corrections.get(number, 0))
        return (number, text, cut), len(f"{number}. {text}\n".encode())

    first, size = entry(1)
    recent = []
    start = len(requests)
    while start > 1:
        item, width = entry(start)
        if size + width > _REQUEST_LIST_BYTES:
            break
        recent.append((item, width))
        size += width
        start -= 1
    # Count the omitted-range notice against the same budget as the numbered entries.
    while size + len(_omitted_requests(start).encode()) > _REQUEST_LIST_BYTES:
        _, width = recent.pop()
        size -= width
        start += 1
    return {
        "shown": [first, *(item for item, _ in reversed(recent))],
        "left_out": (2, start) if start > 1 else None,
        "bytes": size + len(_omitted_requests(start).encode()),
    }


def summary_message(
    requests: list[str], summary: str, correction_bytes: dict[int, int] | None = None
) -> str:
    out = "[This conversation was shortened to save tokens.]\n"
    kept = retention(requests, correction_bytes)
    if kept["shown"]:
        if kept["left_out"] or any(cut for _, _, cut in kept["shown"]):
            out += (
                "[User requests in order. Excerpts preserve the original wording. "
                "Where requests or corrections disagree, the later one wins.]\n"
            )
        else:
            out += (
                "[What the user asked, word for word and in order; where messages disagree, "
                "the later one wins:]\n"
            )
        for index, (number, text, _) in enumerate(kept["shown"]):
            out += f"{number}. {text}\n"
            if index == 0 and kept["left_out"]:
                out += _omitted_requests(kept["left_out"][1])
    return out + "[Your summary of the work so far:]\n" + summary.strip()


def undo_note(files: list[str], workspace: str | None = None) -> str:
    names = []
    for file in files:
        try:
            names.append(str(Path(file).relative_to(workspace)) if workspace else file)
        except ValueError:
            names.append(file)
    return (
        "[The user ran /undo. Your changes to these files are gone; they are back to an earlier "
        f"state: {', '.join(names)}. Read them again before you change them.]"
    )


class Conversation:
    def __init__(self) -> None:
        self.messages: list[dict] = []
        self.marks: list[dict] = []
        self.notes: list[str] = []
        self.requests: list[str] = []
        self.correction_bytes: dict[int, int] = {}  # numbered request -> appended steering bytes

    @classmethod
    def from_events(cls, events: list[dict]) -> Conversation:
        result = cls()
        calls, started, results = [], set(), {}
        workspace, task_open = None, False
        corrections = {}

        def flush() -> None:
            if calls:
                blocks = []
                for call_id in calls:
                    output, error = results.get(
                        call_id, (UNKNOWN_OUTCOME if call_id in started else NOT_RUN, True)
                    )
                    blocks.append(
                        {
                            "type": "tool_result",
                            "call_id": call_id,
                            "output": output,
                            "is_error": error,
                        }
                    )
                result.messages.append({"role": "user", "content": blocks})
            calls.clear()
            started.clear()
            results.clear()

        def apply_corrections(sequences=None):
            flush()
            for seq in list(corrections) if sequences is None else sequences:
                if seq in corrections:
                    result.correct(corrections.pop(seq))

        for event in events:
            kind = event["kind"]
            match kind["type"]:
                case "session_started":
                    workspace = kind["workspace"]
                case "user_message":
                    apply_corrections()
                    task_open = True
                    result.begin_task(
                        event["seq"],
                        kind["text"],
                        user_text(kind["text"], kind.get("attachments", []), kind.get("docs")),
                    )
                case "assistant_message":
                    flush()
                    calls.extend(
                        block["id"] for block in kind["content"] if block["type"] == "tool_use"
                    )
                    result.messages.append(
                        {"role": "assistant", "content": copy.deepcopy(kind["content"])}
                    )
                case "user_steering":
                    corrections[event["seq"]] = kind["text"]
                case "steering_applied":
                    apply_corrections(kind["messages"])
                case "tool_started":
                    started.add(kind["call_id"])
                case "tool_finished":
                    outcome = kind["result"]
                    results[outcome["call_id"]] = (
                        outcome["output"],
                        outcome["status"] != "success",
                    )
                case "tool_call_rejected":
                    results[kind["call_id"]] = ("Not run: " + kind["error"]["message"], True)
                case "plan_updated":
                    results[kind["call_id"]] = (update_receipt(kind), False)
                case "result_shortened":
                    if kind["call_id"] in results:
                        results[kind["call_id"]] = (kind["text"], results[kind["call_id"]][1])
                    else:
                        result.replace_result(kind["call_id"], kind["text"])
                case "action_outcome_unknown":
                    results.setdefault(kind["action"]["call_id"], (UNKNOWN_OUTCOME, True))
                case "session_resumed":
                    apply_corrections()
                    task_open = False
                    for action in kind.get("uncertain", []):
                        results.setdefault(action["call_id"], (UNKNOWN_OUTCOME, True))
                case "files_restored":
                    result.add_note(undo_note(kind["files"], workspace))
                case "project_memory_changed":
                    result.add_note(kind["message"], once=True)
                case "mode_changed" if kind["from"] == "docs" and kind["to"] != "docs":
                    result.add_note(LEFT_DOCS, once=True)
                case "conversation_rewound":
                    flush()
                    while result.marks and result.marks[-1]["task"] >= kind["task"]:
                        result.rewind()
                case "thinking_dropped":
                    flush()
                    result.strip_thinking()
                case "conversation_compacted":
                    flush()
                    result.compact(kind["summary"], kind.get("kept_from"), task_open)
                case "tdd_progress" if kind.get("model_feedback"):
                    flush()
                    result.messages.append(message("user", kind["message"]))
                case "turn_ended":
                    apply_corrections()
                    task_open = False
        apply_corrections()
        return result

    def correct(self, text: str) -> None:
        """Retain corrections with their task for compaction and atomic rewind."""
        rendered = correction_text(text)
        push_user_text(self.messages, rendered)
        number = len(self.requests) + len(self.marks)
        if number:
            suffix = "\n\n" + rendered
            if self.marks:
                self.marks[-1]["text"] += suffix
            else:
                # Full compaction can move a still-running task into the saved requests.
                self.requests[-1] += suffix
            self.correction_bytes[number] = self.correction_bytes.get(number, 0) + len(
                suffix.encode()
            )

    def begin_task(self, task: int, typed: str, model_text: str) -> None:
        trailing_user = bool(self.messages and self.messages[-1]["role"] == "user")
        unanswered = bool(self.marks and trailing_user)
        self.marks.append(
            {
                "task": task,
                "title": typed.splitlines()[0] if typed else "",
                "text": typed,
                "len": len(self.messages),
                "blocks": len(self.messages[-1]["content"]) if trailing_user else None,
                "notes": self.notes[:],
            }
        )
        close_stopped_tool_round(self.messages)
        if unanswered and self.messages[-1]["role"] == "user":
            self.messages.append(message("assistant", STOPPED))
        for note in self.notes:
            push_user_text(self.messages, note)
        self.notes.clear()
        push_user_text(self.messages, model_text)

    def add_note(self, note: str, *, once: bool = False) -> None:
        if not once or note not in self.notes:
            self.notes.append(note)

    def rewind(self) -> int | None:
        if not self.marks:
            return None
        self.correction_bytes.pop(len(self.requests) + len(self.marks), None)
        mark = self.marks.pop()
        del self.messages[mark["len"] :]
        if mark["blocks"] is not None and self.messages:
            del self.messages[-1]["content"][mark["blocks"] :]
        self.notes = mark["notes"] + self.notes
        return mark["task"]

    def replace_result(self, call_id: str, text: str) -> None:
        for item in self.messages:
            for block in item["content"]:
                if block["type"] == "tool_result" and block["call_id"] == call_id:
                    block["output"] = text
                    return

    def strip_thinking(self) -> None:
        """Drop signed and redacted thinking, which is bound to the request it came from.

        Unsigned reasoning, which a Chat Completions server returned in a separate
        field, is kept: it is bound to nothing, adapters that cannot use it never
        send it, and a server that needs it back (``replay_reasoning``) refuses a
        later request in the same task without it.
        """
        for item in self.messages:
            kept = [block for block in item["content"] if not bound_thinking(block)]
            if not any(block["type"] != "thinking" for block in kept):
                kept.append({"type": "text", "text": NO_REPLY_TEXT})
            item["content"] = kept

    def newest_task_apart(self) -> tuple[int, int] | None:
        if not self.marks or self.marks[-1]["len"] == 0:
            return None
        mark = self.marks[-1]
        start = mark["len"]
        if mark["blocks"] is not None:
            if len(self.messages) <= start or self.messages[start] != message("assistant", STOPPED):
                return None
            start += 1
        if len(self.messages) > start and self.messages[start]["role"] == "user":
            return mark["task"], start
        return None

    def compact(self, summary: str, kept_from: int | None = None, mid_task: bool = False) -> None:
        apart = self.newest_task_apart()
        if kept_from is not None and apart and apart[0] == kept_from:
            mark = self.marks[-1]
            self.requests.extend(item["text"] for item in self.marks[:-1])
            self.messages = self.messages[apart[1] :]
            # The active Anthropic tool round requires its original thinking blocks.
            preserve = None
            if (
                mid_task
                and len(self.messages) >= 2
                and any(block["type"] == "tool_use" for block in self.messages[-2]["content"])
            ):
                preserve = self.messages[-2]
            saved = copy.deepcopy(preserve) if preserve else None
            self.strip_thinking()
            if saved:
                self.messages[-2] = saved
            self.messages[0]["content"].insert(
                0,
                {
                    "type": "text",
                    "text": summary_message(self.requests, summary, self.correction_bytes),
                },
            )
            mark.update(len=1, blocks=1)
            self.marks = [mark]
        else:
            self.requests.extend(mark["text"] for mark in self.marks)
            self.marks.clear()
            self.messages = [
                message("user", summary_message(self.requests, summary, self.correction_bytes))
            ]


def rebuild_conversation(events: list[dict]) -> list[dict]:
    return Conversation.from_events(events).messages


def conversation_bytes(messages: list[dict]) -> int:
    """Size of the shared message JSON, including block framing and reasoning."""
    return len(json.dumps(messages, ensure_ascii=False, separators=(",", ":")).encode())


def _summary_excerpt(raw: bytes, limit: int, subject: str) -> str:
    """Keep both ends and count omitted UTF-8 bytes, including the marker in the limit."""
    marker = "\n[... {} bytes omitted from this " + subject + " for the summary ...]\n"
    available = max(0, limit - len(marker.format(len(raw)).encode()))
    half = available // 2
    first = raw[: available - half].decode("utf-8", "ignore")
    last = raw[-half:].decode("utf-8", "ignore") if half else ""
    omitted = len(raw) - len(first.encode()) - len(last.encode())
    return first + marker.format(omitted) + last


def cut_final_answer(messages: list[dict], keep: int = 4000) -> bool:
    for item in reversed(messages):
        if item["role"] != "assistant":
            continue
        if any(block["type"] == "tool_use" for block in item["content"]):
            return False
        text = "".join(
            block.get("text", "") for block in item["content"] if block["type"] == "text"
        )
        thinking = any(
            block["type"] in {"thinking", "redacted_thinking"} for block in item["content"]
        )
        if len(text.encode()) <= keep and not thinking:
            return False
        if len(text.encode()) > keep:
            text = _summary_excerpt(text.encode(), keep, "answer")
        item["content"] = [{"type": "text", "text": text or NO_REPLY_TEXT}]
        return True
    return False


def shrink_summary_input(
    messages: list[dict], events: list[dict], *, message_budget: int | None
) -> bool:
    """Shorten only a rejected summary request's private copy before its one retry."""
    changed = cut_final_answer(messages)
    results = [
        block for item in messages for block in item["content"] if block["type"] == "tool_result"
    ]
    if not results:
        return changed
    protected = protected_results(events, {block["call_id"] for block in results})
    protected.update(
        block["id"]
        for item in messages
        for block in item["content"]
        if block["type"] == "tool_use" and block["name"] == "skill"
    )
    candidates = [
        (block["output"].encode(), block) for block in results if block["call_id"] not in protected
    ]
    # Share the allowance across a parallel batch as well as across rounds. Small
    # results use only their actual size, leaving more evidence in longer outputs.
    remaining = 16_000
    if message_budget is not None:
        excess = max(0, conversation_bytes(messages) - message_budget)
        remaining = min(remaining, sum(len(raw) for raw, _ in candidates) - excess)
    candidates.sort(key=lambda item: len(item[0]))
    for index, (raw, block) in enumerate(candidates):
        # Even a window filled by instructions should retain a diagnostic from
        # each tool result. Its call, status and position are always kept.
        limit = max(256, min(4000, remaining // (len(candidates) - index)))
        if len(raw) > limit:
            block["output"] = _summary_excerpt(raw, limit, "tool result")
            changed = True
        remaining -= len(block["output"].encode())
    return changed
