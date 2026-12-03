"""The Activity timeline's public model request, streaming and retry records."""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, replace
from operator import attrgetter

from .activity_timeline import (
    TimelinePhase,
    _dict,
    _error_code,
    _source,
    _usage_detail,
    _word,
    tool_nouns,
)


@dataclass(frozen=True, slots=True)
class _RequestClock:
    number: int
    requested: int  # all times are relative to the task
    ended: int
    state: str
    first_text: int | None
    retries: tuple[tuple[int, int, int], ...]

    @classmethod
    def read(cls, value, started):
        """Treat optional metadata on older or partial records as independently optional."""
        value = _dict(value)
        number = _source(value.get("number"))
        requested, ended = value.get("requested_ms"), value.get("ended_ms")
        state = value.get("state")
        if (
            number is None
            or type(requested) is not int
            or type(ended) is not int
            or not started <= requested <= ended
            or state not in ("received", "failed", "stopped")
        ):
            return None
        first = value.get("first_text_ms")
        first = first - started if type(first) is int and requested <= first <= ended else None
        retries = []
        observed = value.get("retries")
        for notice in observed if isinstance(observed, list) else ():
            notice = _dict(notice)
            at, attempt, total = notice.get("at_ms"), notice.get("attempt"), notice.get("of")
            if (
                type(at) is int
                and requested <= at <= ended
                and type(attempt) is int
                and type(total) is int
                and 0 < attempt <= total
            ):
                retries.append((at - started, attempt, total))
        return cls(number, requested - started, ended - started, state, first, tuple(retries))


class ModelRequests:
    """Follow each main request live and recover the same identity from its saved timing."""

    events = {
        "model_request_started",
        "assistant_delta",
        "assistant_message",
        "model_retry",
        "model_usage",
        "error",
    }

    def __init__(self, timeline):
        self.timeline = timeline
        self._model_number = 0
        self._pending_model: str | None = None
        self._request_number: int | None = None
        self._retry_counts: dict[int, int] = {}
        self._role_token_fields: set[str] | None = None

    def _model_key(self):
        if self._pending_model is None:
            self._model_number += 1
            self._pending_model = f"model:{self._model_number}"
        return self._pending_model

    def _numbered_model(self, number, *, adopt_usage=True):
        key = f"model:request:{number}"
        provisional = self._pending_model
        if (
            adopt_usage
            and provisional != key
            and provisional in self.timeline.rows
            and self._role_token_fields is not None
            and self._request_number is None
        ):
            # During replay a role-usage record can precede the first durable record
            # with this request number. Attach its public metadata to the same action.
            row = self.timeline.rows.pop(provisional)
            self.timeline.rows[key] = replace(row, key=self.timeline.prefix + key)
            self.timeline._cached = None
        self._pending_model, self._request_number = key, number
        return key

    def _finish_request(self, timing, seq, text, *, mark="", detail=(), adopt_usage=True):
        key = self._numbered_model(timing.number, adopt_usage=adopt_usage)
        prior = self.timeline.rows.get(key)
        source = _source(seq)
        phases = [TimelinePhase("Request sent", timing.requested, source)]
        if timing.first_text is not None:
            phases.append(TimelinePhase("First response text", timing.first_text, source))
        if prior:
            phases.extend(
                p
                for p in prior.phases
                if p.label
                not in {
                    "Request sent",
                    "First response text",
                    "Response received",
                    "Request failed",
                    "Request stopped",
                }
            )
        end = {
            "received": "Response received",
            "failed": "Request failed",
            "stopped": "Request stopped",
        }[timing.state]
        phases.append(TimelinePhase(end, timing.ended, source))
        for index, (at, attempt, total) in enumerate(timing.retries, 1):
            self.timeline._put(
                f"retry:{timing.number}:{index}",
                at,
                seq,
                "think",
                "Retrying model request",
                right=f"{attempt}/{total}",
                mark="retry",
            )
        if self._role_token_fields is not None and prior and prior.detail:
            detail = tuple(dict.fromkeys((*prior.detail, *detail)))
        self.timeline._put(
            key,
            timing.ended,
            seq,
            "think",
            text,
            move=True,
            mark=mark or {"failed": "failed", "stopped": "stopped"}.get(timing.state, ""),
            detail=detail,
            # Wall clocks resolve to milliseconds. For ties, show dispatch before
            # stream/usage evidence and the terminal outcome last.
            phases=tuple(sorted(phases, key=attrgetter("at_ms"))),
        )
        self._pending_model, self._request_number, self._role_token_fields = None, None, None

    def before(self, name):
        if self._role_token_fields is not None and name not in {
            "assistant_message",
            "assistant_delta",
            "model_retry",
            "tool_output_delta",
            "helper_activity",
            "error",
            "turn_ended",
        }:
            # Main-model usage directly precedes its reply. An intervening durable
            # operation means the usage belonged to another, already-accounted call.
            self._pending_model, self._request_number, self._role_token_fields = None, None, None

    def observe(self, name, event, at, seq):
        key = f"event:{seq}"
        if name == "model_request_started":
            number, when = _source(event.get("number")), event.get("requested_ms")
            if number is None or type(when) is not int or when < self.timeline.started:
                return
            model = self._numbered_model(number)
            if model not in self.timeline.rows:
                self.timeline._put(
                    model,
                    when - self.timeline.started,
                    None,
                    "think",
                    "Model request sent",
                    right="waiting",
                    running=True,
                    phase="Request sent",
                )
        elif name == "assistant_delta" and event.get("text"):
            model = self._model_key()
            if self.timeline._note_phase(model, "First response text", at, None, once=True):
                row = self.timeline.rows[model]
                if row.running and row.right == "waiting":
                    self.timeline.rows[model] = replace(
                        row, text="Writing a response", right="writing"
                    )
                    self.timeline._cached = None
            else:
                self.timeline._put(
                    model,
                    at,
                    None,
                    "think",
                    "Writing a response",
                    running=True,
                    phase="First response text",
                )
        elif name == "assistant_message":
            return self._model_message(event, at, seq)
        elif name == "model_retry":
            attempt, total = event.get("attempt"), event.get("of")
            right = f"{attempt}/{total}" if type(attempt) is int and type(total) is int else ""
            if self._request_number is not None:
                number = self._request_number
                self._retry_counts[number] = self._retry_counts.get(number, 0) + 1
                key = f"retry:{number}:{self._retry_counts[number]}"
            self.timeline._put(
                key, at, None, "think", "Retrying model request", right=right, mark="retry"
            )
        elif name == "error":
            code = _error_code(event.get("error"))
            # The detailed provider message belongs in chat and can include endpoint
            # and account information. Keep only the machine-readable failure reason.
            text = "Provider authentication failed" if code == "provider_auth" else "Error reported"
            timing = _RequestClock.read(event.get("activity"), self.timeline.started)
            if timing:
                self._finish_request(
                    timing, seq, text, mark="failed", detail=(code,) if code else ()
                )
            else:
                self.timeline._put(
                    key, at, seq, "think", text, mark="failed", detail=(code,) if code else ()
                )
        elif name == "model_usage":
            role = _word(event.get("role"))
            title = {
                "editor": "Editor",
                "planner": "Planner",
                "reviewer": "Reviewer",
                "subagent": "Subagent",
                "helper": "Subagent",
                "team": "Team",
                "worker": "Team",
            }.get(role, "Model")
            skipped = event.get("attempted") is False
            usage = _dict(event.get("usage"))
            detail = _usage_detail(usage, coverage=True)
            if title != "Model":
                detail = (f"Model role · {title.lower()}", *detail)
            if role in {"editor", "planner", "reviewer"} and not skipped:
                key = self._model_key()
                self._role_token_fields = {
                    field
                    for field in ("input_tokens", "output_tokens")
                    if type(usage.get(field)) is int and usage[field] >= 0
                }
            code = _error_code(event.get("error"))
            self.timeline._put(
                key,
                at,
                seq,
                "think",
                title + " request",
                right="not sent" if skipped else "",
                mark="failed" if skipped else "",
                detail=(*detail, code) if code else detail,
                phase="Usage recorded",
            )

    def finish_outstanding(self, event, seq):
        outstanding = _dict(event.get("activity")).get("model_requests")
        for item in outstanding if isinstance(outstanding, list) else ():
            timing = _RequestClock.read(item, self.timeline.started)
            if timing is None:
                continue
            row = self.timeline.rows.get(f"model:request:{timing.number}")
            if (
                row
                and row.seq
                and any(
                    p.label in {"Response received", "Request failed", "Request stopped"}
                    for p in row.phases
                )
            ):
                continue
            label = {
                "received": "Model response received",
                "failed": "Model request failed",
                "stopped": "Model request stopped",
            }[timing.state]
            self._finish_request(timing, seq, label, adopt_usage=False)

    def _model_message(self, event, at, seq):
        blocks = event.get("content")
        blocks = blocks if isinstance(blocks, list) else ()
        calls = [block for block in blocks if _dict(block).get("type") == "tool_use"]
        if calls:
            names = []
            for name, count in Counter(_word(call.get("name")) for call in calls).items():
                one, many = tool_nouns(name)
                article = "an" if one[0] in "aeiou" else "a"
                names.append(f"{article} {one}" if count == 1 else f"{count} {many}")
            text = (
                "Model requested "
                + (", ".join(names[:-1]) + " and " if len(names) > 1 else "")
                + names[-1]
            )
        elif _dict(event.get("stop")).get("kind") == "refusal":
            text = "Model declined the request"
        elif any(
            _dict(block).get("type") == "text" and _word(block.get("text")).strip()
            for block in blocks
        ):
            text = "Model replied"
        else:
            text = "Received model response"
        # Role accounting covers every attempt. The native response can fill a
        # missing counter, but its last-attempt value would repeat an existing total.
        usage = _dict(event.get("usage"))
        if self._role_token_fields:
            usage = {
                field: value
                for field, value in usage.items()
                if field not in self._role_token_fields
            }
        detail = _usage_detail(usage)
        timing = _RequestClock.read(event.get("activity"), self.timeline.started)
        if timing:
            if not calls and timing.state != "received":
                text = "Partial model response"
            self._finish_request(timing, seq, text, detail=detail)
        else:
            # With older journals the message's saved time is the response clock.
            key = self._model_key()
            prior = self.timeline.rows.get(key)
            self.timeline._put(
                key,
                at,
                seq,
                "think",
                text,
                move=True,
                detail=(*prior.detail, *detail)
                if self._role_token_fields is not None and prior
                else detail,
                phase="Response received",
            )
            self._pending_model, self._request_number, self._role_token_fields = None, None, None
        return calls
