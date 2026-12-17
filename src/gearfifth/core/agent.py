"""UI-independent agent orchestration with durable policy and usage boundaries."""

from __future__ import annotations

import asyncio
import copy
import hashlib
import inspect
import json
import re
import time
from pathlib import Path
from secrets import token_hex
from typing import Any

from gearfifth import __version__
from gearfifth.agent_profiles import CATALOGUE_SPEC, READ_TOOLS, ProfileCatalogue
from gearfifth.command_lines import report_runner
from gearfifth.config import DEFAULT_LIMITS
from gearfifth.execution import environment, leftovers, passed_variables, sandbox_isolation
from gearfifth.feature_settings import text_tool_call_settings
from gearfifth.hooks import HookRunner
from gearfifth.model_roles import role_for_mode
from gearfifth.modes import MODES
from gearfifth.policy import (
    ASK_INSTEAD,
    DECLINE_LIMIT,
    DECLINED,
    DECLINED_EARLIER,
    MODE_NAMES,
    NOT_ASKED,
    STOPPED,
    WITHDRAWN,
    PolicyState,
    approval_mode,
    prepared,
    response_decision,
    validate_approval,
)
from gearfifth.protocol import GearFifthError, add_usage, message, recorded_attempt, tool_result
from gearfifth.providers.common import looks_like_tool_markup, own_fault
from gearfifth.providers.presets import GENERIC_TOOL_HINT, PRESETS
from gearfifth.runner_reports import reported_counts
from gearfifth.tasks import wait_for_task
from gearfifth.timelines import TIMELINE_ERRORS
from gearfifth.tools import unknown_tool_message, validate_arguments

from . import docs as docs_passages
from .checkpoints import Checkpoints
from .dispatch import GuardedStream, RequestNotStarted
from .guidance import Guidance
from .history import (
    Conversation,
    answered,
    close_stopped_tool_round,
    conversation_bytes,
    cut_bytes,
    push_user_text,
    retention,
    shrink_summary_input,
    user_text,
)
from .holds import HELD_NOTICE, HoldGate, command_of
from .memory import SPEC as MEMORY_SPEC
from .memory import SessionMemory
from .memory import encode as encode_memory
from .memory_working_set import prepare_working_set
from .observations import REUSABLE_TOOLS, shorten_observation
from .plan import PlanBoard, update_receipt
from .prompt import (
    HELPER_SPEC,
    PLAN_SPEC,
    SKILL_SPEC,
    approval_rule,
    helper_prompt,
    system_prompt,
)
from .steering import SteeringInbox
from .tdd import TddState, change_check_passed, passing_summary
from .tdd import tool_spec as tdd_spec
from .tdd_check import Backups, check_units
from .tdd_commands import detect as detect_test_commands
from .teams import SPEC as TEAM_SPEC
from .teams import TeamCoordinator
from .text_calls import StreamHold, has_markup, quoted, read_calls, unread_call
from .workflows import SPEC as WORKFLOW_SPEC
from .workflows import Workflow

# A task ends after this many identical calls in a row fail the same way.
REPEATED_FAILURES = 3
# How often in one task a model is told why its tool call written as text was not read.
CALL_CORRECTIONS = 2
FINAL_TURN_NOTICE = (
    "This is the last model turn available for this task. If you use a tool now, "
    "there will be no further turn to explain its result."
)
CALL_HOWTO = (
    'To use a tool, reply with only the call, as {"name": "TOOL", "arguments": {...}} '
    "with one of the offered tools; to answer without a tool, reply in plain text."
)
# Saved-output hints name a new log for every run; they do not make two failures differ.
SAVED_OUTPUT_HINT = re.compile(r"\n?\[saved output id=[^\]\n]*\]")
# Rejections decided by the user, a stop or new instructions are not failures to repeat.
NOT_REPEATED_FAILURES = frozenset(
    {"approval_rejected", "cancelled", "task_updated", "instructions_first"}
)
COMPACT_INSTRUCTION = "Write a summary of this session so far, for yourself: you will continue from only this summary and the user's messages. Include key decisions and why, the files you read or changed (with paths), the commands you ran and their results, what you found, and what is still open. Be concise: short bullet points. Do not call tools."
CORE_TOOLS = frozenset(
    {"update_plan", "tdd_cycle", "skill", "task", "session_memory", "team", "agents", "workflow"}
)


def _fixed_request_bytes(request: dict) -> int:
    return len(request["system"].encode()) + len(
        json.dumps(request["tools"], ensure_ascii=False).encode()
    )


def _measured_prefix(kind: dict) -> dict | None:
    """Older assistant records can have native usage without request provenance."""
    anchor = kind.get("context_anchor")
    if (
        isinstance(anchor, dict)
        and all(isinstance(anchor.get(key), str) for key in ("provider", "model"))
        and all(
            type(anchor.get(key)) is int and anchor[key] >= 0
            for key in ("fixed_bytes", "history_bytes")
        )
    ):
        return anchor
    return None


async def maybe_await(value: Any) -> Any:
    return await value if inspect.isawaitable(value) else value


def retry_note(failure: GearFifthError, waiting: dict | None) -> str | None:
    """What a stop after a retry left behind: the attempts sent, and one under way."""
    retry = failure.details.get("retry") if isinstance(failure.details, dict) else None
    if retry is None:
        if waiting is None:
            return None
        # The provider did not answer the stop in time to say more.
        of, next_attempt = waiting.get("of"), waiting.get("attempt")
        return (
            f"Stopped after {waiting.get('reason') or 'an error'}: attempt "
            f"{(next_attempt or 2) - 1} of {of} of the model request was sent; whether "
            f"attempt {next_attempt} was sent is not known"
        )
    sent, of, after = retry["sent"], retry["of"], retry.get("after") or "an error"
    if not retry["under_way"]:
        return (
            f"Stopped while waiting to send the model request again after {after}: "
            f"{sent} of {of} attempts {'was' if sent == 1 else 'were'} sent, and attempt "
            f"{sent + 1} was not sent"
        )
    state = (
        "the server had begun its reply, and none of it was shown"
        if retry["answered"]
        else "no reply had arrived"
    )
    return (
        f"Stopped during attempt {sent} of {of} of the model request, sent again after "
        f"{after}: {sent} attempts were sent, and the last one was under way ({state})"
    )


def check_settings(config: dict) -> None:
    """Validate enforceable settings before creating or resuming a durable log."""
    if config.get("limits", {}).get("max_spend_usd") is not None:
        raise GearFifthError(
            "invalid_arguments",
            "A spending limit is set, but Gear Fifth has no price data yet, so it cannot enforce it; remove the limit",
        )
    validate_approval(config.get("approval", "always"), config.get("enforcement", {"kind": "host"}))


def compaction_pays(context: int, unread: int, kept: int, prices: dict, horizon: float) -> bool:
    read, write, output = (prices[key] for key in ("cache_read", "cache_write", "output"))
    cost = read * (context - unread) + (output + write) * 3000 + max(0, write - read) * kept
    saving = horizon * read * (context - 3000 - kept)
    return context - kept > 3000 and saving > 0 and saving >= 3 * cost


def _blank_report(window: int | None) -> dict:
    return {
        "stop": None,
        "final_text": "",
        "changed_files": [],
        "commands": [],
        "unresolved": [],
        "usage": {},
        "model_calls": 0,
        "context_tokens": None,
        "context_window": window,
        "plan": [],
    }


class Agent:
    """One serialized session. Front ends provide event and approval callbacks.

    Durable callbacks receive the event envelope. Streaming callbacks receive a
    kind dictionary. Call ``close`` when leaving a session to release its TDD lease.
    ``startup_mode`` applies an explicit user override before acquiring a lease;
    resumed mode changes are recorded and emitted by ``initialize``.
    """

    def __init__(
        self,
        config: dict,
        workspace: Path | str,
        provider: Any,
        tools: Any,
        session: Any,
        event_sink: Any = None,
        approver: Any = None,
        *,
        startup_lease: Any = None,
        startup_mode: str | None = None,
        provider_factory: Any = None,
        request_budget: Any = None,
    ) -> None:
        check_settings(config)
        if startup_mode is not None and startup_mode not in MODES:
            raise GearFifthError("invalid_arguments", "Unknown startup mode")
        self.config = copy.deepcopy(config)
        self.workspace = Path(workspace).resolve(strict=True)
        self.provider, self.tools, self.session = provider, tools, session
        self.provider_factory, self.request_budget = provider_factory, request_budget
        self._task_model_driven = True
        self._reviewing = False
        self.hooks = (
            HookRunner(
                self.workspace, config["hooks"], tools.executor, pass_env=passed_variables(config)
            )
            if config.get("hooks")
            else None
        )
        self.event_sink, self.approver = event_sink, approver
        previous_mode = config.get("mode", "build")
        self.mode = startup_mode if startup_mode is not None else previous_mode
        self.config["mode"] = self.mode
        self.limits = {**DEFAULT_LIMITS, **config.get("limits", {})}
        self.policy = PolicyState(
            self.workspace,
            previous_mode,
            config.get("approval", "always"),
            config.get("enforcement"),
            command_rules=config.get("command_rules"),
            deny_unapproved=config.get("deny_unapproved", False),
        )
        if self.mode != previous_mode:
            self.policy.set_mode(self.mode)
        self.policy.denied_tools = set(config.get("denied_tools", []))
        self.policy.strict = bool(config.get("strict"))
        # How Ask asks after /ask: as the session asked on Ask, else as the configuration
        # says, every time when it says so.
        if self.policy.approval in {"always", "remember"}:
            self._ask = self.policy.approval
        elif config.get("ask_approval") in {"always", "remember"}:
            self._ask = config["ask_approval"]
        else:
            self._ask = "always" if config.get("approval_written") == "always" else "remember"
        # The sandbox that /sandbox turns on: the session's own (--sandbox), else the
        # one the configuration names, else workspace writes with the network on.
        written = config.get("isolation_written") or {"kind": "host"}
        self._sandbox = (
            copy.deepcopy(self.policy.enforcement)
            if self.policy.enforcement.get("kind") == "os"
            else written
            if written.get("kind") == "os"
            else None
        )
        self.instructions = config.get("instructions", "")
        self.instruction_sources = config.get("instruction_sources", [])
        self.skills = config.get("skills", [])
        self.plugins = None
        self.helper_requests = config.get("helper_requests", 0)
        self.profiles = ProfileCatalogue(self.workspace, Path(config.get("home", Path.home())))
        self.conversation = Conversation.from_events(session.events)
        self.plans = PlanBoard(session.events)
        self.steering = SteeringInbox()
        self.session_memory = SessionMemory(
            self.workspace,
            session.id,
            session.events,
            config.get("automatic_memory"),
            check_read=self._memory_read_check,
        )
        self._memory_packet = None
        self._memory_messages = None
        self.teams = TeamCoordinator(self)
        self.workflow = Workflow(config)
        self.checkpoints = Checkpoints(session.events)
        self.timelines = None
        self.guidance = Guidance(
            self.workspace,
            self.limits["instructions_max_bytes"],
            self.instruction_sources,
            session.events,
        )
        self.context_tokens = None
        self._context_anchor = None
        self._context_model = None
        self.compact_failed_at = None
        self.attachments: list[str] = []
        self._attachment_sources: list[tuple[str, list[dict]]] = []
        self.tdd = TddState()
        # A TDD change check stopped by a crash leaves its backups here; restore them first.
        # Records and locks are shared by the user's sessions and tied to each file itself.
        home = Path(config.get("home", Path.home()))
        self.tdd_backups = Backups(home / ".gearfifth" / "tdd-check", self.workspace)
        # Plan and a read-only sandbox do not change files: they only say what is left.
        read_only = self.policy.enforcement.get("fs") == "read_only"
        self.tdd_recovery = self.tdd_backups.recover(
            restore=self.mode in {"build", "tdd"} and not read_only,
            reason="This session uses the read-only sandbox"
            if read_only
            else f"This session is in {self.mode.capitalize()} mode, which does not change files",
        )
        self._lease = startup_lease
        self._busy = False
        self._broken = False
        self._seen_ids: set[str] = set()
        self._next_id = 0
        self._last_report = _blank_report(self._caps().get("context_window"))
        self._pending_events: list[dict] = []
        self._prefix = None
        self._report = None
        self._task_cancel = None
        # Set when the task stopped because the user declined DECLINE_LIMIT questions.
        self._declined_stop = False
        # The person's holds and the rules that hold the main task loop (holds.py).
        self.holds = HoldGate(self._record, str(self.workspace))
        held_when_saved = False
        self._reply_folders: set[Path] = set()
        # One notice per session for a chat-only model and for tool calls written as text.
        self._notices: set[str] = set()
        usage_model = None
        for event in session.events:
            kind = event["kind"]
            if kind["type"] == "assistant_message":
                self._seen_ids.update(
                    block["id"] for block in kind["content"] if block["type"] == "tool_use"
                )
                native = kind.get("usage", {})
                self._context_model = usage_model
                if native.get("input_tokens") is not None:
                    self.context_tokens = native["input_tokens"] + native.get("output_tokens", 0)
                    self._context_anchor = _measured_prefix(kind)
                    if self._context_anchor is not None:
                        self._context_model = {
                            key: self._context_anchor[key] for key in ("provider", "model")
                        }
                else:
                    self.context_tokens = None
                    self._context_anchor = None
            elif kind["type"] in {
                "conversation_compacted",
                "conversation_rewound",
                "model_changed",
            }:
                self.context_tokens, self.compact_failed_at = None, None
                self._context_anchor = None
                if kind["type"] == "model_changed":
                    usage_model = None
            elif kind["type"] == "compaction_failed" and kind.get("by", "system") == "system":
                self.compact_failed_at = (
                    kind.get("context_tokens", self.context_tokens),
                    kind.get("conversation_bytes"),
                )
            elif kind["type"] == "model_usage" and kind["role"] not in {"subagent", "team"}:
                usage_model = kind["model"]
            elif kind["type"] in {"tool_call_requested", "helper_tool_finished"}:
                self._seen_ids.add(kind["call"]["id"])
                if kind["type"] == "tool_call_requested":
                    command = command_of(kind["call"])
                    if command is not None:
                        self.holds.commands.add(command)
            elif kind["type"] == "hold_rules_changed":
                # Rules last for the session, so they come back with it.
                self.holds.restore(kind["rules"], kind["revision"])
            elif kind["type"] in {"task_held", "task_resumed", "turn_ended"}:
                held_when_saved = kind["type"] == "task_held"
            elif kind["type"] == "tool_started":
                # Gear Fifth's own runs, such as the TDD change check, have no request event;
                # a reused ID would make the journal refuse a second start.
                self._seen_ids.add(kind["call_id"])
        if hasattr(tools, "restore"):
            tools.restore(session.events)
        # A startup override selects the lease before any mode is recorded. In
        # particular, leaving saved TDD must not need a TDD lease first.
        try:
            if self.mode == "tdd":
                self._acquire_tdd()
            if not session.events:
                event = session.append(
                    {
                        "type": "session_started",
                        "workspace": str(self.workspace),
                        "model": provider.info(),
                        "mode": self.mode,
                        "approval": self.policy.approval,
                        "enforcement": self.policy.enforcement,
                        "strict": self.policy.strict,
                        "limits": self.limits,
                        "instructions": self.instruction_sources,
                        "gearfifth_version": __version__,
                    }
                )
                self._pending_events.append(event)
            elif self.mode != previous_mode:
                event = session.append(
                    {"type": "mode_changed", "from": previous_mode, "to": self.mode, "by": "user"}
                )
                self._pending_events.append(event)
            unavailable = config.pop("sandbox_unavailable", None)
            if unavailable is not None and session.events:
                # A resumed Sandbox session continues on Ask because its sandbox failed
                # the self-check. Recorded, so that the next resume is on Ask as well.
                event = session.append(
                    {
                        "type": "policy_changed",
                        "revision": self.policy.revision,
                        "by": "system",
                        "summary": "Sandbox not available; continued on Ask",
                        "approval": self.policy.approval,
                        "enforcement": copy.deepcopy(self.policy.enforcement),
                        "previous": unavailable,
                    }
                )
                self._pending_events.append(event)
            if held_when_saved:
                # A session saved while a task was held resumes not held, and says so.
                for kind in (
                    {"type": "task_resumed", "how": "go_on", "after": "session_resumed"},
                    {"type": "warning", "message": HELD_NOTICE},
                ):
                    self._pending_events.append(session.append(kind))
        except Exception:
            # The caller retains ownership of a passed lease until construction
            # succeeds; internally acquired leases must be released here.
            if startup_lease is None:
                self.close()
            raise

    def _caps(self, role: str | None = None) -> dict:
        provider = self._provider_for(role)
        return provider.capabilities() if hasattr(provider, "capabilities") else {}

    def _chat_only(self, role: str | None = None) -> bool:
        """A model declared or found without tool calls gets no tool schemas."""
        return self._caps(role).get("tool_calls") is False

    def _local_model(self, role: str | None = None) -> bool:
        """Whether the model runs on a server of a local preset, such as Ollama."""
        options = getattr(self._provider_for(role), "options", None)
        preset = PRESETS.get(getattr(options, "preset", None) or "")
        return preset is not None and preset.local

    def _model_label(self) -> str:
        info = self._provider_for().info()
        return f"{info.get('provider', 'provider')}/{info.get('model', 'model')}"

    async def _notice_once(self, key: str, text: str) -> None:
        if key not in self._notices:
            self._notices.add(key)
            await self._record({"type": "warning", "message": text})

    async def _skipped_instructions(self, guidance: Guidance) -> None:
        """Name, once in the session, each folder's instruction file that could not be
        used; the action that reached its folder goes on."""
        lines, guidance.skipped = guidance.skipped, []
        for line in lines:
            await self._notice_once("instructions:" + line, line)

    async def _check_chat_only(self) -> None:
        if not self._chat_only() or self._reviewing:
            return
        label = self._model_label()
        if self.mode == "tdd":
            raise GearFifthError(
                "invalid_arguments",
                f"TDD mode needs a model that makes tool calls, and {label} cannot use tools. "
                "Use Plan mode, which answers from the conversation only, or choose a model "
                "with tool calls.",
            )
        if self.mode == "docs":
            await self._notice_once(
                "chat_only",
                f"{label} is chat-only: in docs mode it answers from the passages Gear Fifth "
                "sends with each question, and cannot search the documents again.",
            )
        if self.mode == "plan":
            # Plan is the mode for such a model: it answers, without reading the files.
            await self._notice_once(
                "chat_only",
                f"{label} cannot use tools, so Plan answers from the conversation only and "
                "cannot read your files.",
            )
        if self.mode == "build":
            await self._notice_once(
                "chat_only",
                f"{label} is chat-only: it answers from the conversation and attached files, "
                "and cannot read, change or run anything. Build mode needs a model with tool "
                "calls.",
            )

    async def _check_tool_markup(self, request: dict, reply: dict) -> None:
        """Say once when a model wrote a tool call as text; makes no model call."""
        if reply["calls"] or not request.get("tools"):
            return
        if not looks_like_tool_markup(reply["text"], {tool["name"] for tool in request["tools"]}):
            return
        await self._unread_call_line(0)

    async def _unread_call_line(self, corrections: int) -> None:
        """The line for the person when a tool call written as text was not run.

        The server's own setting is named only when the server does not report
        tool calls for this model; when it does, the model wrote the call wrong.
        After corrections the line comes every time, else once per session.
        """
        reports = getattr(self._provider_for(), "reports_tools", None)
        tools = await reports() if callable(reports) else None
        if tools:
            after = (
                ""
                if not corrections
                else " after one correction"
                if corrections == 1
                else f" after {corrections} corrections"
            )
            text = (
                "The model wrote a tool call as text that Gear Fifth could not read"
                + (", also" + after if after else "")
                + ", so nothing was run; another model, or a larger variant of this one, "
                "usually makes tool calls reliably."
            )
        else:
            hint = getattr(self._provider_for(), "tool_call_hint", None)
            hint = hint() if callable(hint) else GENERIC_TOOL_HINT
            text = (
                "The model wrote a tool call as text, so nothing was run. To fix this, "
                + hint
                + "."
            )
        if corrections:
            await self._record({"type": "warning", "message": text})
        else:
            await self._notice_once("tool_markup", text)

    def _call_feedback(self, request: dict, reply: dict) -> str | None:
        """What to tell the model when its reply is shaped as a tool call that was not read.

        None when the reply is not shaped as one (``text_calls.unread_call``), when
        it is an example or a quote, or when reading calls from text is off.
        """
        if (
            reply["calls"]
            or reply["error"] is not None
            or reply["stop"]["kind"] not in {"end_turn", "tool_use"}
            or not request.get("tools")
            or not text_tool_call_settings(self.config.get("text_tool_calls", {}))["enabled"]
        ):
            return None
        text = reply["text"]
        if not text.strip():
            reasoning = [
                block["thinking"]
                for block in reply["blocks"]
                if block["type"] == "thinking"
                and not block.get("signature")
                and isinstance(block.get("thinking"), str)
            ]
            text = reasoning[-1] if reasoning else ""
        specs = {tool["name"]: tool for tool in request["tools"]}
        unread = unread_call(
            text, {name: spec.get("input_schema") or {} for name, spec in specs.items()}
        )
        if unread is None:
            return None
        problems = [unread.reason] if unread.reason else []
        call = unread.call
        if call is not None and call["name"] not in specs:
            problems.append(unknown_tool_message(call["name"], list(specs)))
        elif call is not None:
            try:
                validate_arguments(call, specs[call["name"]])
            except GearFifthError as error:
                problems.append(error.message)
            except (KeyError, TypeError, ValueError, AttributeError):
                problems.append("its arguments do not match the tool's parameters")
        if not problems:
            problems.append("it could not be read as a call")
        sentences = " ".join(
            problem[:1].upper() + problem[1:].rstrip(". ") + "." for problem in problems
        )
        return f"The tool call in your last reply was not run. {sentences} {CALL_HOWTO}"

    def _read_text_calls(self, request: dict, reply: dict) -> bool:
        """Turn tool calls the model wrote as text in its own format into those calls.

        Only for a finished reply without calls of its own, and only for the tools
        offered in ``request``; ``text_calls`` holds the formats and their rules.
        The calls end the reply text or, in a reply without text, its unsigned
        reasoning, where some servers leave a call. A call the model copied from
        what it was shown is a quote and stays text. From here on a recovered call
        is an ordinary tool_use block: it gets the same checks, approval and
        journal as any other. Nothing is added to a request. Returns whether calls
        were recovered; the reply then records ``recovered_from``.
        """
        if (
            reply["calls"]
            or reply["error"] is not None
            or reply["stop"]["kind"] not in {"end_turn", "tool_use"}
            or not request.get("tools")
            or not text_tool_call_settings(self.config.get("text_tool_calls", {}))["enabled"]
        ):
            return False
        blocks = reply["blocks"]
        texts = [i for i, block in enumerate(blocks) if block["type"] == "text"]
        if reply["text"].strip():
            index, key, source = texts[-1], "text", "text"
            if any(has_markup(blocks[i]["text"]) for i in texts[:-1]):
                return False
        else:
            reasoning = [
                i
                for i, block in enumerate(blocks)
                if block["type"] == "thinking"
                and not block.get("signature")
                and isinstance(block.get("thinking"), str)
            ]
            if not reasoning:
                return False
            index, key, source = reasoning[-1], "thinking", "reasoning"
        tools = {tool["name"]: tool.get("input_schema") or {} for tool in request["tools"]}
        found = read_calls(blocks[index][key], tools)
        if found is None:
            return False
        shown = [request.get("system") or ""]
        for item in request.get("messages", []):
            if item.get("role") == "user":
                shown.extend(
                    block.get("text") if block.get("type") == "text" else block.get("output")
                    for block in item.get("content", [])
                )
        if quoted(found.markup, shown):
            return False
        kept = [{**blocks[index], key: found.text}] if found.text.strip() else []
        calls = [{"id": "", **call} for call in found.calls]
        reply["blocks"] = [
            *blocks[:index],
            *kept,
            *blocks[index + 1 :],
            *({"type": "tool_use", **call} for call in calls),
        ]
        reply["calls"] = calls
        reply["text"] = "".join(
            block.get("text", "") for block in reply["blocks"] if block["type"] == "text"
        )
        reply["stop"] = {"kind": "tool_use"}
        reply["recovered_from"] = {"format": found.format, "from": source}
        return True

    async def _text_calls_notice(self) -> None:
        await self._notice_once(
            "text_calls",
            "The model wrote its tool call as text; Gear Fifth read it as a tool call, "
            "with the usual checks and approvals.",
        )

    def _model_role(self) -> str:
        return (
            "reviewer"
            if self._reviewing
            else self.config.get("model_role") or role_for_mode(self.mode)
        )

    def _provider_for(self, role: str | None = None):
        if hasattr(self.provider, "for_role"):
            return self.provider.for_role(role or self._model_role())
        return self.provider

    async def _tdd_progress(self, result: dict, progress: str) -> None:
        result["output"] += "\n\nTDD: " + progress
        await self._record({"type": "tdd_progress", "message": progress, "model_feedback": False})

    async def _run_tdd_command(self, command, call, report, cancel, result) -> None:
        """Run the cycle's registered command as Gear Fifth's own step instead of a model turn."""
        cwd = Path(self.tdd.cycle["cwd"]).relative_to(self.workspace).as_posix() or "."
        nested = {
            "id": self._claim_id(""),
            "name": "shell",
            "arguments": {"command": command, "cwd": cwd},
        }
        step = {"call_id": call["id"], "step": "tdd", "kind": "tdd"}
        outcome = await self._tool(nested, report, cancel, workflow=step)
        output, *notes = outcome["output"].split("\n\nTDD: ")
        if not outcome["is_error"]:
            output = passing_summary(output)
        notes = "".join("\n\nTDD: " + note for note in notes)
        result["output"] += f"\n\nGear Fifth ran {command}:\n{output}{notes}"

    async def _check_tdd_changes(self, cancel) -> str:
        """Undo each changed definition in turn and rerun the cycle's test where it lives."""
        plan = self.tdd.pending_check
        executor = getattr(self.tools, "executor", None)
        if executor is None:
            return self.tdd.check_failed("these tools cannot run the test command")
        limits = {"timeout_ms": self.limits["command_timeout_ms"], "max_output_bytes": 64 << 10}
        folder = Path(plan["cwd"])
        labels = [unit.label for change in plan["changes"] for unit in change.units]
        try:
            command = executor.prepare_command(
                {
                    "program": "/bin/sh",
                    "args": ["-c", plan["command"]],
                    "cwd": str(folder),
                    "env": environment(passed_variables(self.config)),
                }
            )
            # One approval covers the whole check: the user sees the command, the
            # folder and every unit that will be undone in place and then restored.
            action = prepared(
                {
                    "id": self._claim_id(""),
                    "name": "tdd_change_check",
                    "arguments": {"command": plan["command"], "cwd": str(folder), "units": labels},
                },
                ["write", "execute"],
                folder,
                [{"path": str(change.path), "access": "write"} for change in plan["changes"]],
                {"command": command, "enforcement": executor.enforcement, "limits": limits},
                "\n".join(
                    [
                        f"TDD change check in {folder}",
                        f"Run: {plan['command']}",
                        "Undo each change in turn for one run, then restore it:",
                        *(f"  {label}" for label in labels),
                    ]
                ),
            )
            check_context = self._context(cancel)
            await self._approve(
                action,
                {"name": "tdd_change_check", "effects": action["effects"]},
                check_context,
            )
        except GearFifthError as error:
            refused = error.code == "approval_rejected"
            return self.tdd.check_failed("it was not approved" if refused else error.message)
        logs = getattr(self.tools, "logs", None)

        async def run(unit) -> bool:
            call_id = self._claim_id("")
            await self._record(
                {
                    "type": "tool_started",
                    "call_id": call_id,
                    "tool": "tdd_change_check",
                    **self._command_directory(action),
                    "permission_source": check_context["permission_source"],
                    "fingerprint": action["fingerprint"],
                    "effects": action["effects"],
                    "summary": f"Undo {unit.label}, then run: {plan['command']}",
                }
            )
            recording = outcome = None
            try:
                recording = logs.begin(call_id) if logs is not None else None
            except (OSError, GearFifthError):
                recording = None
            try:
                outcome = await executor.run(command, limits, cancel, None, recording)
            except GearFifthError as error:
                result = tool_result(call_id, error.message, status="failed", error=error)
                await self._record({"type": "tool_finished", "result": result})
                raise
            finally:
                if recording is not None:
                    try:
                        recording.finish(outcome)
                    except (OSError, GearFifthError):
                        pass
            reference = (
                f"\n[saved output id={recording.id}; /details logs {recording.id}]"
                if recording
                else ""
            )
            try:
                if outcome["cancelled"]:
                    raise GearFifthError(
                        "cancelled", "the task was stopped", side_effect="possible"
                    )
                passed = change_check_passed(self.tdd.cycle["runner"], outcome)
            except GearFifthError as error:
                text = f"Without {unit.label}: {error.message}{reference}"
                result = tool_result(call_id, text, status="failed", error=error)
                await self._record({"type": "tool_finished", "result": result})
                raise
            conclusion = "still passes" if passed else "fails"
            text = f"Without {unit.label} the test {conclusion} (exit {outcome['exit_code']}){reference}"
            result = tool_result(call_id, text)
            counts = reported_counts(report_runner(plan["command"]), outcome)
            if counts:
                # The check can succeed precisely because the reverted tests failed.
                result.update(test_counts=counts, test_exit_code=outcome["exit_code"])
            await self._record({"type": "tool_finished", "result": result})
            return passed

        try:
            results = await check_units(plan["changes"], self.tdd_backups, run)
        except GearFifthError as error:
            return self.tdd.check_failed(error.message)
        return self.tdd.finish_check(results)

    def _acquire_tdd(self) -> None:
        if self._lease is None and hasattr(self.tools, "tdd_lease"):
            lease = self.tools.tdd_lease()
            lease.__enter__()
            self._lease = lease

    def close(self) -> None:
        if self._lease is not None:
            self._lease.__exit__(None, None, None)
            self._lease = None

    async def _emit(self, event: dict) -> None:
        if self.event_sink is not None:
            await maybe_await(self.event_sink(event))

    async def initialize(self) -> None:
        for event in self._pending_events:
            await self._emit(event)
        self._pending_events.clear()

    def _write_failure(
        self, cause: str = "Session write failed", then: str = "resume before continuing"
    ) -> GearFifthError:
        """The refusal to write after a failed session write, with that write's cause."""
        cause = getattr(self.session, "write_error", None) or cause
        return GearFifthError("session_io", f"{cause}; {then}")

    def _append_event(self, kind: dict) -> dict:
        if self._broken:
            raise self._write_failure()
        try:
            event = self.session.append(kind)
        except GearFifthError:
            self._broken = True
            raise
        self.checkpoints.observe(event)
        self.guidance.observe(event)
        self.session_memory.observe(event)
        self.plans.observe(event)
        self.steering.observe(event)
        self.teams.mailbox.observe(event)
        # A projected request is valid only until the next durable change.
        self._memory_messages = None
        self._memory_packet = None
        return event

    async def _record(self, kind: dict) -> dict:
        event = self._append_event(kind)
        notice = None
        if self.timelines is not None and self.timelines.requested:
            notice = await self._update_timeline(event)
        await self._emit(event)
        if notice:
            await self._emit(notice)
        return event

    async def save_timeline_checkpoint(
        self, label: str | None = None, *, whole_workspace: bool = False
    ) -> str:
        """Save current files and the exact conversation position without starting a task."""
        recorder = self.timelines
        if self._busy or (recorder is not None and recorder.task_reserved):
            raise GearFifthError(
                "busy", "Finish or stop the active task before saving a checkpoint."
            )
        if self._broken:
            raise self._write_failure()
        if recorder is None:
            raise GearFifthError("session_io", "Timeline storage is unavailable in this session.")
        if type(whole_workspace) is not bool:
            raise GearFifthError(
                "invalid_arguments", "Choose whether to checkpoint the whole workspace."
            )
        recorder.require_workspace(whole_workspace=whole_workspace)
        event = None

        def append(kind):
            nonlocal event
            event = self._append_event(kind)
            return event

        self._busy = True
        try:
            return await recorder.manual(label, append)
        finally:
            self._busy = False
            if event is not None:
                await self._emit(event)
                if (
                    recorder.branch
                    and recorder.branch["head"] == f"{self.session.id}:{event['seq']}"
                ):
                    await self._emit({"type": "timeline_changed"})

    async def _update_timeline(self, event=None):
        recorder = self.timelines
        try:
            if event is None:
                await recorder.start(idle=True)
            elif await recorder.observe(event):
                return {"type": "timeline_changed"}
        except TIMELINE_ERRORS as error:
            if recorder.failed(error):
                return {
                    "type": "warning",
                    "message": f"Could not save timeline checkpoint. {error}",
                }
        return None

    def _claim_id(self, proposed: str) -> str:
        if (
            isinstance(proposed, str)
            and re.fullmatch(r"[A-Za-z0-9_-]{1,64}", proposed)
            and proposed not in self._seen_ids
        ):
            self._seen_ids.add(proposed)
            return proposed
        while True:
            self._next_id += 1
            generated = f"g5_call_{self._next_id}"
            if generated not in self._seen_ids:
                self._seen_ids.add(generated)
                return generated

    def available_skills(self) -> list[dict]:
        active_plugins = self.plugins.active_names() if self.plugins is not None else set()
        return [
            skill
            for skill in self.skills
            if not skill.get("plugin") or skill["plugin"]["name"] in active_plugins
        ]

    def _unavailable_skill(self, name: object) -> GearFifthError:
        """Why a skill call cannot load ``name``: its plugin was disabled, or no such skill."""
        shown = str(name)[:128]
        if isinstance(name, str) and name in self.config.get("ambiguous_skills", []):
            return GearFifthError(
                "invalid_arguments", f"Skill {name} is ambiguous; it was not loaded."
            )
        known = next((skill for skill in self.skills if skill["name"] == name), None)
        if known is not None and known.get("plugin"):
            return GearFifthError(
                "invalid_arguments",
                f"Skill {shown} is no longer available: its plugin "
                f"{known['plugin']['name']} was disabled",
            )
        available = [skill["name"] for skill in self.available_skills()]
        if not available:
            return GearFifthError(
                "invalid_arguments", f"Skill {shown} is not available: this session has no skills"
            )
        return GearFifthError(
            "invalid_arguments", "Unknown skill; available: " + ", ".join(available)
        )

    def _profile_kinds(self, mode: str | None = None) -> set[str]:
        kinds = set()
        if self.helper_requests and "task" not in self.policy.denied_tools:
            kinds.add("subagent")
        if (
            self.teams.options["enabled"]
            and (mode or self.mode) == "build"
            and "team" not in self.policy.denied_tools
        ):
            kinds.add("team")
        return kinds

    def tool_specs(self, mode: str | None = None, *, helper: bool = False) -> list[dict]:
        mode = "plan" if self._reviewing else mode or self.mode
        specs = list(self.tools.definitions(mode))
        if helper or self._reviewing:
            return [
                spec
                for spec in specs
                if set(spec.get("effects", [])) <= {"read"}
                and spec["name"] in READ_TOOLS
                and spec["name"] not in self.policy.denied_tools
            ]
        plan = copy.deepcopy(PLAN_SPEC)
        if self.plans.active_version:
            plan["input_schema"]["properties"]["if_version"] = {
                "type": "string",
                "description": "When revising a plan from this task, pass the version you based these steps on.",
            }
        specs.append(plan)
        if self.workflow.options["enabled"]:
            specs.append(copy.deepcopy(WORKFLOW_SPEC))
        if mode == "tdd":
            if not hasattr(self, "_tdd_commands"):
                self._tdd_commands = detect_test_commands(self.workspace)
            specs.append(tdd_spec(self._tdd_commands))
        profiles = self.profiles.available(self._profile_kinds(mode))
        profile_kinds = {profile.kind for profile in profiles}
        if self.teams.options["enabled"] and mode == "build":
            team_spec = copy.deepcopy(TEAM_SPEC)
            if "team" in profile_kinds:
                task_schema = team_spec["input_schema"]["properties"]["tasks"]["items"]
                task_schema["properties"]["profile"] = {"type": "string"}
                team_spec["description"] += (
                    " Optionally select each subagent's profile from agents."
                )
            specs.append(team_spec)
        if self.session_memory.enabled:
            specs.append(copy.deepcopy(MEMORY_SPEC))
        if self.helper_requests:
            helper_spec = copy.deepcopy(HELPER_SPEC)
            if "subagent" in profile_kinds:
                helper_spec["input_schema"]["properties"]["profile"] = {"type": "string"}
                helper_spec["description"] += (
                    " Optionally select a profile from the agents catalogue."
                )
            specs.append(helper_spec)
        if profiles:
            catalogue_spec = copy.deepcopy(CATALOGUE_SPEC)
            if "team" in profile_kinds:
                catalogue_spec["description"] = (
                    "List custom subagents without loading their instructions. "
                    "Those with kind=team use team tasks with profile=name and exact files. "
                    "Others use task(profile=name, prompt=...). Follow next_cursor."
                )
            # Keep the existing tool order without team subagents stable.
            index = next((i for i, spec in enumerate(specs) if spec["name"] == "task"), len(specs))
            specs.insert(index, catalogue_spec)
        if self.available_skills():
            specs.append(copy.deepcopy(SKILL_SPEC))
        allowed = MODES[mode].tools if mode in MODES else None
        return [
            spec
            for spec in specs
            if spec["name"] not in self.policy.denied_tools
            and (allowed is None or spec["name"] in allowed)
        ]

    def _offline_way_out(self) -> str | None:
        """When this mode's commands run in a sandbox with no network: how to run one
        outside it, as the sandbox's notes say it (sandbox.refusal_note)."""
        isolation = self.policy.enforcement
        allowed = MODES[self.mode].tools if self.mode in MODES else None
        if isolation.get("kind") != "os" or isolation.get("network"):
            return None
        if allowed is not None and "shell" not in allowed:
            return None
        from ..execution.sandbox import way_out

        context = {"isolation_after_ask": self.isolation_after_ask(), "config": self.config}
        return way_out(context, network=True)

    def _request(self, messages: list[dict] | None = None, *, helper: bool = False) -> dict:
        system = (
            helper_prompt(self.workspace, self.instructions)
            if helper
            else system_prompt(
                self.mode,
                self.workspace,
                self.instructions,
                local=self._local_model(),
                offline=self._offline_way_out(),
                approval=""
                if MODES[self.mode].read_only
                else approval_rule(self.policy.approval, self.policy.enforcement),
            )
        )
        if self._reviewing:
            from .review import review_prompt

            system = review_prompt(self.workspace, self.instructions)
        skills = self.available_skills() if not helper and not self._reviewing else []
        if skills:
            system += (
                "\n\nSkills: when a task matches one, load it with the skill tool before you start."
            )
            system += "".join(f"\n- {skill['name']}: {skill['description']}" for skill in skills)
        selected = self.conversation.messages if messages is None else messages
        if messages is None and not helper and self._memory_messages is not None:
            selected = self._memory_messages
        role = "subagent" if helper else None
        request = {
            "model": self._provider_for(role).info()["model"],
            "system": system,
            "messages": copy.deepcopy(selected),
            "tools": []
            if self._chat_only(role)
            else self.tool_specs("plan" if helper else None, helper=helper),
        }
        if messages is None and not helper and self._memory_packet is not None:
            push_user_text(
                request["messages"], "Session memory:\n" + encode_memory(self._memory_packet)
            )
        if self.config.get("max_output_tokens") is not None:
            request["max_output_tokens"] = self.config["max_output_tokens"]
        return request

    async def _model_reply(
        self,
        request: dict,
        cancel: asyncio.Event,
        *,
        quiet: bool = False,
        role: str | None = None,
        source_check=None,
        activity_number: int | None = None,
    ) -> dict:
        provider = self._provider_for(role)
        if self.request_budget is not None and not await self.request_budget.reserve():
            return {
                "text": "",
                "calls": [],
                "blocks": [],
                "native_usage": None,
                "usage": {},
                "stop": {"kind": "other", "reason": "request_limit"},
                "error": GearFifthError(
                    "request_limit", "The team's shared request budget is exhausted"
                ),
                "started": False,
                "attempted": False,
            }
        text, calls, blocks, native, retries, stop = "", [], None, None, {}, None
        started, completed, failure, attempted = False, False, None, True
        # Text that may become a tool call written as text is not shown while it
        # streams; _store_reply shows it once the reply is not read as a call.
        hold = (
            StreamHold(tool["name"] for tool in request["tools"])
            if not quiet
            and request.get("tools")
            and text_tool_call_settings(self.config.get("text_tool_calls", {}))["enabled"]
            else None
        )
        # The provider's notice of a retry it is waiting to send, until a reply starts.
        waiting = None
        stream = None
        cancelled = asyncio.create_task(cancel.wait())
        pending = None
        drain_remaining = 2
        dispatch_time = (
            asyncio.get_running_loop().create_future() if activity_number is not None else None
        )
        dispatch_notice = dispatch_time
        first_text_ms = None
        retry_times = []
        try:
            stream = GuardedStream(
                provider, request, cancel, source_check=source_check, dispatch_time=dispatch_time
            )
            while True:
                draining = cancel.is_set()
                if draining and drain_remaining <= 0:
                    raise GearFifthError("cancelled", "Task stopped")
                pending = asyncio.create_task(anext(stream))
                try:
                    if draining:
                        # Providers may have already metered failed attempts or queued
                        # the native usage tail when cancellation arrived. Drain only
                        # two accounting items, with a bounded cooperative shutdown.
                        event = await wait_for_task(pending, 0.1)
                    else:
                        watched = {pending, cancelled}
                        if dispatch_notice is not None:
                            watched.add(dispatch_notice)
                        ready, _ = await asyncio.wait(watched, return_when=asyncio.FIRST_COMPLETED)
                        if dispatch_notice in ready:
                            await self._emit(
                                {
                                    "type": "model_request_started",
                                    "number": activity_number,
                                    "requested_ms": dispatch_notice.result(),
                                }
                            )
                            dispatch_notice = None
                            if pending not in ready and cancelled not in ready:
                                ready, _ = await asyncio.wait(
                                    {pending, cancelled}, return_when=asyncio.FIRST_COMPLETED
                                )
                        if pending in ready:
                            event = pending.result()
                        else:
                            draining = True
                            event = await wait_for_task(pending, 0.1)
                except StopAsyncIteration:
                    break
                except TimeoutError:
                    raise GearFifthError("cancelled", "Task stopped") from None
                kind = event["type"]
                if draining:
                    drain_remaining -= 1
                    if kind not in {"usage", "retry_usage"}:
                        raise GearFifthError("cancelled", "Task stopped")
                if kind in {"text_delta", "tool_call", "content", "done"}:
                    waiting = None
                if kind == "text_delta":
                    text += event["text"]
                    started = True
                    shown = event["text"] if hold is None else hold.add(event["text"])
                    if not quiet and shown:
                        if activity_number is not None and first_text_ms is None:
                            first_text_ms = time.time_ns() // 1_000_000
                        await self._emit({"type": "assistant_delta", "text": shown})
                elif kind == "tool_call":
                    calls.append(copy.deepcopy(event["call"]))
                    started = True
                elif kind == "content":
                    blocks = copy.deepcopy(event["blocks"])
                    started |= bool(blocks)
                elif kind == "usage":
                    native = copy.deepcopy(event["usage"])
                elif kind == "retry_usage":
                    retries = add_usage(retries, event["usage"])
                elif kind == "retrying":
                    waiting = event
                    if not quiet:
                        # Save only timing and counters. The reason can carry provider text.
                        if activity_number is not None:
                            retry_times.append(
                                {
                                    "at_ms": time.time_ns() // 1_000_000,
                                    **{
                                        k: event[k]
                                        for k in ("attempt", "of")
                                        if type(event.get(k)) is int and event[k] > 0
                                    },
                                }
                            )
                        await self._emit(
                            {
                                "type": "model_retry",
                                "attempt": event.get("attempt"),
                                "of": event.get("of"),
                                "reason": event.get("reason"),
                            }
                        )
                elif kind == "done":
                    stop = event["stop"]
                    completed = True
                    break
                elif kind == "error":
                    raise GearFifthError.from_dict(event["error"])
            if not completed:
                failure = (
                    GearFifthError("cancelled", "Task stopped")
                    if cancel.is_set()
                    else GearFifthError(
                        "provider_protocol", "Provider stream ended before a completion event"
                    )
                )
        except RequestNotStarted as error:
            if not isinstance(stream, GuardedStream) or stream.dispatched:
                failure = GearFifthError(
                    "provider_protocol", "Provider reported a dispatch refusal after starting"
                )
            else:
                failure = error.error
        except GearFifthError as error:
            failure = error
        except asyncio.CancelledError:
            failure = GearFifthError("cancelled", "Task stopped")
        except Exception as error:
            # An adapter that fails on its own error: kept in a crash record, said so.
            failure = own_fault(error)
        finally:
            ended_ms = time.time_ns() // 1_000_000
            cancelled.cancel()
            if pending is not None and not pending.done():
                pending.cancel()
            await asyncio.gather(cancelled, *([pending] if pending else []), return_exceptions=True)
            if hasattr(stream, "aclose"):
                try:
                    await asyncio.wait_for(stream.aclose(), timeout=1)
                except (Exception, asyncio.CancelledError):
                    pass
        # Only our dispatch guard can prove no underlying request started. A
        # provider failure without usage remains an attempted, unknown-cost call.
        attempted = not isinstance(stream, GuardedStream) or stream.dispatched
        if blocks is not None and text:
            final = "".join(block.get("text", "") for block in blocks if block["type"] == "text")
            if final != text:
                # What the user was shown is what is saved: never the adapter's other text.
                failure = failure or GearFifthError(
                    "provider_protocol",
                    "the server's finished reply does not match the text it streamed",
                )
                blocks = None
        if blocks is None:
            blocks = ([{"type": "text", "text": text}] if text else []) + [
                {"type": "tool_use", **call} for call in calls
            ]
        else:
            text = "".join(block.get("text", "") for block in blocks if block["type"] == "text")
            calls = [
                {key: value for key, value in block.items() if key != "type"}
                for block in blocks
                if block["type"] == "tool_use"
            ]
        if failure is not None and failure.code == "cancelled" and not self._broken:
            # A stop or the time limit after a retry: the journal says which attempts were sent.
            note = retry_note(failure, waiting)
            if note:
                await self._record({"type": "warning", "message": note})
        total = (
            add_usage(retries, recorded_attempt(native, completed and failure is None))
            if attempted
            else {}
        )
        if self.request_budget is not None:
            if attempted:
                await maybe_await(self.request_budget.finish(total))
            else:
                await self.request_budget.release()
        # The normal task can rebuild a request superseded before dispatch. Its
        # reservation was released and there is no provider activity to publish.
        corrected_before_dispatch = (
            activity_number is not None
            and not attempted
            and failure is not None
            and failure.code == "task_updated"
            and self.steering.has_pending
        )
        if not corrected_before_dispatch and (
            self.config.get("model_roles") or self.config.get("model_role") or self._reviewing
        ):
            selected_role = role or self._model_role()
            await self._record(
                {
                    "type": "model_usage",
                    "role": selected_role,
                    "model": {key: provider.info()[key] for key in ("provider", "model")},
                    "effort": self.config.get("model_roles", {})
                    .get(selected_role, {})
                    .get("effort", self.config.get("effort")),
                    "usage": total,
                    **({"attempted": False, "error": failure.to_dict()} if not attempted else {}),
                }
            )
        activity = None
        if dispatch_time is not None and dispatch_time.done():
            activity = {
                "number": activity_number,
                "requested_ms": dispatch_time.result(),
                "ended_ms": ended_ms,
                "state": (
                    "received"
                    if failure is None
                    else "stopped"
                    if failure.code == "cancelled"
                    else "failed"
                ),
            }
            if first_text_ms is not None:
                activity["first_text_ms"] = first_text_ms
            if retry_times:
                activity["retries"] = retry_times
        return {
            "text": text,
            "calls": calls,
            "blocks": blocks,
            "native_usage": native,
            "usage": total,
            "stop": stop or {"kind": "other", "reason": "interrupted"},
            "error": failure,
            "started": started,
            "attempted": attempted,
            "corrected_before_dispatch": corrected_before_dispatch,
            **({"activity": activity} if activity else {}),
            # The streamed text not shown yet, and how much of it was shown.
            "held": hold.rest() if hold is not None else "",
            "shown": hold.shown if hold is not None else len(text),
        }

    def _call_label(self, call: dict) -> str:
        """Name a tool call by its action, such as ``Run: pytest -q`` or ``Edit notes.txt``."""
        name = str(call.get("name") or "tool")
        arguments = call.get("arguments") if isinstance(call.get("arguments"), dict) else {}
        command, path = arguments.get("command"), arguments.get("path")
        if name in {"shell", "background"} and isinstance(command, str) and command.strip():
            return "Run: " + command.strip().split("\n")[0][:200]
        if isinstance(path, str) and path.strip():
            try:
                path = str(Path(path).relative_to(self.workspace))
            except ValueError:
                pass
            return f"{name.title()} {path[:200]}"
        return name

    async def _reject(self, call: dict, error: GearFifthError, report: dict | None = None) -> dict:
        await self._record(
            {"type": "tool_call_rejected", "call_id": call["id"], "error": error.to_dict()}
        )
        if report is not None and error.code != "instructions_first":
            reason = error.message.splitlines()[0] if error.message else error.code
            if error.code == "approval_rejected" and reason.startswith(NOT_ASKED):
                reason = "no one could be asked to approve it" + reason[len(NOT_ASKED) :]
                reason = reason.rstrip(".")
            elif error.code == "approval_rejected":
                reason = {
                    DECLINED: "you declined it",
                    "Not approved by the user": "you declined it",
                    DECLINED_EARLIER: "you declined it earlier in this task",
                    STOPPED: "the task stopped before you answered",
                    WITHDRAWN: "your correction withdrew the question",
                }.get(reason, reason)
            report["unresolved"].append(f"{self._call_label(call)} not run: {reason}")
        return {
            "type": "tool_result",
            "call_id": call["id"],
            "output": "Not run: " + error.message,
            "is_error": True,
        }

    def _command_directory(self, action: dict) -> dict:
        """Record the resolved start folder, without saving a machine-specific root."""
        if action["call"]["name"] not in {"shell", "background", "tdd_change_check"}:
            return {}
        folder = Path(action["cwd"])
        if folder == self.workspace or not folder.is_relative_to(self.workspace):
            return {}
        return {"working_directory": folder.relative_to(self.workspace).as_posix()}

    def _context(self, cancel: asyncio.Event, *, mode: str | None = None) -> dict:
        return {
            "mode": "plan" if self._reviewing else mode or self.mode,
            "config": self.config,
            "cancel": cancel,
            "emit": self._emit,
            "session": self.session,
            "approved": False,
            "policy": self.policy,
            # Tools refused in the sandbox say whether /ask would make them usable.
            "isolation_after_ask": self.isolation_after_ask(),
            "workspace": self.workspace,
            "limits": self.limits,
            "context_window": self._caps().get("context_window"),
        }

    async def _approve(
        self, action: dict, spec: dict, context: dict, *, proposed: bool = False
    ) -> None:
        """Ask about an action unless policy allows or refuses it; raise when not approved.

        ``proposed`` marks the model's own call: a decline then also tells the model
        to ask the user. Declined hooks and checks that Gear Fifth runs count toward
        the task's limit too.
        """
        restorable = await self._restorable(action, spec, context)
        decision = self.policy.evaluate(action, spec, restorable=restorable, include_source=True)
        if decision["decision"] == "deny":
            raise GearFifthError.from_dict(decision["error"])
        request = decision["request"] if decision["decision"] == "ask" else None
        source = decision.get("permission_source")
        # Strict mode asks a destructive action a second time (policy.confirmation).
        while request is not None:
            await self._record({"type": "approval_requested", "request": request})
            answered = withdrawn = False
            if self.approver:
                approval = asyncio.create_task(maybe_await(self.approver(request)))
                stopped = asyncio.create_task(context["cancel"].wait())
                updated = asyncio.create_task(self.steering.changed.wait())
                try:
                    with self.holds.asking():
                        ready, _ = await asyncio.wait(
                            {approval, stopped, updated}, return_when=asyncio.FIRST_COMPLETED
                        )
                    if stopped in ready or updated in ready:
                        response, withdrawn = {"decision": "reject"}, stopped not in ready
                    else:
                        response, answered = approval.result(), True
                finally:
                    approval.cancel()
                    stopped.cancel()
                    updated.cancel()
                    await asyncio.gather(approval, stopped, updated, return_exceptions=True)
            else:
                response = {"decision": "reject"}
            if isinstance(response, bool):
                response = {"decision": "approve" if response else "reject", "scope": "once"}
            await self._record(
                {
                    "type": "approval_resolved",
                    "request_id": request["id"],
                    "fingerprint": action["fingerprint"],
                    "policy_revision": request["policy_revision"],
                    "response": response,
                    "by": "user",
                }
            )
            try:
                self.policy.resolve(request["id"], action, response)
            except GearFifthError as error:
                if response_decision(response) == "approve":
                    raise
                # Say what happened: the user declined, the task stopped, a correction
                # withdrew the question, or no one could be asked. Only the first
                # counts as a decline.
                note = response.get("note")
                if context["cancel"].is_set():
                    text = STOPPED
                elif withdrawn:
                    text = WITHDRAWN
                elif not answered:
                    text = NOT_ASKED + "."  # no frontend to ask
                elif note not in {None, "User declined"}:
                    # An answer Gear Fifth gave for the user, such as in JSON mode.
                    reason = str(note).rstrip(".")
                    text = f"{NOT_ASKED}: {reason[:1].lower() + reason[1:]}."
                else:
                    await self._declined(action)
                    label = request.get("classification") or {}
                    text = (
                        f"The user declined a destructive action ({label['reason']})."
                        if label.get("label") == "destructive"
                        else DECLINED
                    ) + ("\n" + ASK_INSTEAD if proposed else "")
                raise GearFifthError("approval_rejected", text) from error
            if source != "command_rules.ask":
                source = (
                    "approved_session" if response.get("scope") == "session" else "approved_once"
                )
            request = self.policy.confirmation(request)
        if source:
            context["permission_source"] = source
        context.update(approved=True, approval_fingerprint=action["fingerprint"])

    async def _restorable(self, action: dict, spec: dict, context: dict):
        """For a command the rules call destructive: save the workspace and return the
        check of which paths /undo can put back (policy.evaluate), else None. The
        label is kept in ``context`` for the journal."""
        verdict = self.policy.classify(action)
        if verdict is None:
            return None
        context["classification"] = verdict.label
        if verdict.label != "destructive" or "execute" not in action["effects"]:
            return None
        try:
            self.policy.check(action, spec)
        except GearFifthError:
            return None  # evaluate refuses it; nothing to save
        restorable = await self.checkpoints.restorable(self, action)
        if restorable is not None:
            context["classification"] = self.policy.classify(action, restorable).label
        return restorable

    async def _declined(self, action: dict) -> None:
        """Count a declined question; the third in one task ends the task.

        Each question is a chance to approve by fatigue, so after DECLINE_LIMIT the
        task stops with the stop reason "declined" and one line for the user.
        """
        if self.policy.decline(action) < DECLINE_LIMIT or self._task_cancel is None:
            return
        if not self._declined_stop:
            self._declined_stop = True
            await self._record(
                {
                    "type": "warning",
                    "message": f"You declined {DECLINE_LIMIT} actions, so this task stopped. "
                    "Tell the agent what you want instead.",
                }
            )
        self._task_cancel.set()

    async def _save_checkpoint(self, action: dict) -> None:
        files = []
        for target in action.get("targets", []):
            if target["access"] == "read":
                continue
            data = await maybe_await(self.tools.checkpoint_read(Path(target["path"])))
            files.append(
                {
                    "path": target["path"],
                    "before": self.session.put_blob(data) if data is not None else None,
                }
            )
        if files:
            await self._record(
                {"type": "checkpoint_saved", "call_id": action["call"]["id"], "files": files}
            )

    def plan_status(self) -> dict:
        """Return the active durable board without a model call or a state change."""
        return self.plans.status()

    async def review(self, focus: str = "", cancel: asyncio.Event | None = None) -> dict:
        from .review import run_review

        return await run_review(self, focus, cancel)

    async def steer(self, text: str, *, worker: str | None = None) -> dict:
        """Queue a real user's correction; models cannot call this control route."""
        if (
            not self._busy
            or not self._task_model_driven
            and self.teams.mailbox.manifest is None
            or self._task_cancel is None
            or self._task_cancel.is_set()
        ):
            raise GearFifthError(
                "busy", "No running task can receive a correction; send a new message"
            )
        if worker is not None or not self._task_model_driven:
            kind = self.teams.mailbox.address(
                {"type": "team_message", "text": text, "by": "user"}, worker
            )
        else:
            kind = self.steering.prepare(text)
            if self.teams.mailbox.manifest is not None:
                kind = self.teams.mailbox.address(kind)
        event = await self._record(kind)
        if "team" in kind:
            await self.teams.save_mailbox(kind["team"])
        return {
            "accepted": True,
            "seq": event["seq"],
            "state": "queued",
            **({"subagents": kind["workers"], "team": kind["team"]} if "team" in kind else {}),
        }

    def _holdable(self, verb: str) -> None:
        if (
            not self._busy
            or not self._task_model_driven
            or self._task_cancel is None
            or self._task_cancel.is_set()
        ):
            raise GearFifthError("busy", f"No running task to {verb}")

    def hold(self) -> None:
        """The person's hold: the running step ends, and nothing new starts until go on.
        Only the main task loop holds; subagents and background commands go on."""
        self._holdable("hold")
        self.holds.request()

    def go_on(self) -> None:
        """End a hold, the person's or a rule's; nothing when nothing holds."""
        self.holds.resume()

    def step(self) -> None:
        """Let one tool call run (with the model turn before it when one is due), then hold."""
        self._holdable("step")
        self.holds.step()

    async def set_hold_rules(self, rules: list[dict]) -> int:
        """Replace the rules that hold the task; returns their revision. Rules last for
        the session."""
        kept, revision = self.holds.set_rules(rules)
        await self._record({"type": "hold_rules_changed", "rules": kept, "revision": revision})
        return revision

    async def _gate(
        self,
        point: str,
        cancel: asyncio.Event,
        report: dict,
        *,
        action: dict | None = None,
        call: dict | None = None,
    ) -> None:
        """A gate point of the main task loop: hold here when asked (holds.HoldGate)."""
        window = self._caps().get("context_window")
        percent = (
            int(100 * self.context_tokens / window) if self.context_tokens and window else None
        )
        counts = self.holds.counts(point, report["model_calls"], percent)
        await self.holds.point(
            point,
            cancel,
            counts,
            action=action,
            call_id=call["id"] if call else "",
            next_step=self._call_label(call) if call else "",
        )

    async def _apply_steering(self) -> None:
        while self.steering.incoming:
            await self._record(self.steering.materialize())
        messages = self.steering.take()
        if messages:
            for event in messages:
                self.conversation.correct(event["kind"]["text"])
            await self._record(
                {"type": "steering_applied", "messages": [event["seq"] for event in messages]}
            )

    async def _tool(
        self, call: dict, report: dict, cancel: asyncio.Event, *, workflow: dict | None = None
    ) -> dict:
        """Run one tool call. Whatever it raises fails only that call, never the task.

        A GearFifthError that reaches here, such as a stop or a journal that cannot
        be written, still ends the task: it is not the call's own outcome.
        """
        try:
            return await self._run_tool(call, report, cancel, workflow=workflow)
        except GearFifthError:
            raise
        except Exception as error:
            return await self._tool_crashed(call, error, report)

    def _call_progress(self, call_id: str) -> tuple[str, dict | None]:
        """How far the journal has the call: requested, rejected, started or finished."""
        for event in reversed(getattr(self.session, "events", [])):
            kind = event["kind"]
            if kind["type"] == "tool_finished" and kind["result"].get("call_id") == call_id:
                return "finished", kind["result"]
            if kind["type"] == "tool_call_rejected" and kind.get("call_id") == call_id:
                return "rejected", kind["error"]
            if kind["type"] == "tool_started" and kind.get("call_id") == call_id:
                return "started", None
            if kind["type"] == "tool_call_requested" and kind["call"].get("id") == call_id:
                break
        return "requested", None

    async def _tool_crashed(self, call: dict, error: Exception, report: dict) -> dict:
        """End a call that raised something unexpected, as far as it got.

        Before it started, it is refused; once started, it finishes as failed, so the
        journal never keeps a started call without its end; once finished, its saved
        result stands and a warning names what failed after it.
        """
        failure = GearFifthError(
            "internal",
            f"Gear Fifth could not finish this call: {type(error).__name__}: {error}",
            side_effect="possible",
        )
        progress, saved = self._call_progress(call["id"])
        if progress == "requested":
            return await self._reject(call, failure, report)
        if progress == "rejected":
            output, failed = "Not run: " + str(saved.get("message", "")), True
        elif progress == "started":
            result = tool_result(call["id"], failure.message, status="failed", error=failure)
            await self._record({"type": "tool_finished", "result": result})
            report["unresolved"].append(f"{self._call_label(call)}: {failure.message}")
            output, failed = result["output"], True
        else:
            await self._record(
                {"type": "warning", "message": f"After {self._call_label(call)}: {failure.message}"}
            )
            output, failed = saved["output"], saved["status"] != "success"
        return {"type": "tool_result", "call_id": call["id"], "output": output, "is_error": failed}

    async def _run_tool(
        self, call: dict, report: dict, cancel: asyncio.Event, *, workflow: dict | None = None
    ) -> dict:
        await self._record(
            {
                "type": "tool_call_requested",
                "call": call,
                **({"workflow": workflow} if workflow else {}),
            }
        )
        context = self._context(cancel)
        try:
            if self._reviewing and call["name"] not in {item["name"] for item in self.tool_specs()}:
                raise GearFifthError(
                    "mode_forbidden", "Review can only read and search project files"
                )
            spec = next((item for item in self.tool_specs() if item["name"] == call["name"]), None)
            if spec is None:
                if call["name"] in self.policy.denied_tools:
                    raise GearFifthError("policy_denied", "Tool is explicitly denied")
                # Saved references can expire after their schema was offered. Let
                # the registered tool return its precise stale/expired diagnosis.
                # Mode and side-effect policy still run on the prepared action.
                if hasattr(self.tools, "spec") and call["name"] not in CORE_TOOLS:
                    try:
                        spec = self.tools.spec(call["name"])
                    except GearFifthError as error:
                        if error.code != "unknown_tool":
                            raise
                        offered = [item["name"] for item in self.tool_specs()]
                        message = unknown_tool_message(call["name"], offered)
                        raise GearFifthError("unknown_tool", message) from None
                elif call["name"] == "skill":
                    # The last skill went, such as with its plugin: say so, not the mode.
                    arguments = call.get("arguments")
                    raise self._unavailable_skill(
                        arguments.get("name") if isinstance(arguments, dict) else None
                    )
                else:
                    raise GearFifthError(
                        "mode_forbidden",
                        f"Tool {call['name']} is not available in {self.mode} mode",
                    )
            core_tool = call["name"] in CORE_TOOLS
            if core_tool:
                if call["name"] == "update_plan" and not self.plans.active_version:
                    # A stale caller can still send a condition from the previous task.
                    self.plans.check_version(call.get("arguments"))
                validate_arguments(call, spec)
            if call["name"] == "workflow":
                allowed = {item["name"] for item in self.tool_specs()} - CORE_TOOLS
                arguments = self.workflow.prepare(
                    call["arguments"], allowed, self.limits["tool_output_max_bytes"]
                )
                call = {**call, "arguments": arguments}
            team_profiles = None
            bindings = None
            summary = call["name"]
            if call["name"] == "team":
                self.teams.require_enabled()
                tasks = self.teams.validate_tasks(call["arguments"]["tasks"])
                team_profiles = self.teams.select_profiles(tasks)
                if team_profiles:
                    bindings = {
                        "profiles": {
                            name: profile.provenance() for name, profile in team_profiles.items()
                        }
                    }
                    summary = "Stage team with custom subagents: " + "; ".join(
                        f"{name}: {profile.name} ({profile.scope}, {profile.sha256[:12]})"
                        for name, profile in team_profiles.items()
                    )
                notice = self.teams.shared_write_notice(tasks, team_profiles)
                if notice:
                    summary = summary + "\n" + notice if team_profiles else notice
            action = (
                prepared(
                    call,
                    spec["effects"],
                    self.workspace,
                    summary=summary,
                    bindings=bindings,
                )
                if core_tool
                else await maybe_await(self.tools.prepare(call, context))
            )
            if action["call"]["id"] != call["id"] or action["call"]["name"] != call["name"]:
                raise GearFifthError(
                    "invalid_arguments", "Prepared action does not match the requested tool call"
                )
            if self.mode == "tdd" and not self._reviewing and self.tdd.explores(action):
                # A command TDD would refuse runs read-only instead: it can look, not change.
                explored = getattr(self.tools, "read_only", lambda _: None)(action)
                action = explored if explored is not None else action
            evidence = (
                self.tdd.before(action) if self.mode == "tdd" and not self._reviewing else None
            )
            instructions = [] if core_tool else self.guidance.discover(action)
            await self._skipped_instructions(self.guidance)
            touched = {
                Path(action["cwd"]),
                *(Path(target["path"]).parent for target in action.get("targets", [])),
            }
            same_reply_guidance = any(
                path.is_relative_to(folder) for path in touched for folder in self._reply_folders
            )
            if any(effect != "read" for effect in action["effects"]) and (
                instructions or same_reply_guidance
            ):
                text = "this folder has instructions you had not seen, so the action was not run. Check it against them, then call it again if it still fits."
                text += "".join(block for _, block in instructions)
                result = await self._reject(
                    call, GearFifthError("instructions_first", text), report
                )
                if instructions:
                    await self._record(
                        {
                            "type": "instructions_loaded",
                            "call_id": call["id"],
                            "sources": [source for source, _ in instructions],
                        }
                    )
                    self._reply_folders.update(
                        Path(source["path"]).parent for source, _ in instructions
                    )
                if workflow and instructions:
                    result["instructions"] = text
                return result
            if self._task_model_driven and self._task_cancel is not None:
                # A hold, by the person or a rule, before the prepared call is approved or run.
                await self._gate("call", cancel, report, action=action, call=call)
                if cancel.is_set():
                    raise GearFifthError("cancelled", "Task stopped before tool execution")
            await self._approve(action, spec, context, proposed=True)
            self.steering.check_action()
            if self.hooks and not core_tool:
                await self.hooks.run(
                    "before_tool", action, context, approve=self._approve, record=self._record
                )
                # Hooks may change the workspace or policy. The original tool
                # still verifies its exact approval and source revisions.
                self.policy.check(action, spec)
            if cancel.is_set():
                raise GearFifthError("cancelled", "Task stopped before tool execution")
            self.steering.check_action()
            if self.mode == "tdd" and not self._reviewing:
                evidence = self.tdd.before(action)
            if call["name"] == "update_plan":
                steps = self.plans.parse(call["arguments"])
                # The single journal writer appends before yielding to any observer.
                event = await self._record(
                    {
                        "type": "plan_updated",
                        "call_id": call["id"],
                        "steps": steps,
                        "version": token_hex(12),
                    }
                )
                report["plan"] = self.plan_status()["steps"]
                return {
                    "type": "tool_result",
                    "call_id": call["id"],
                    "output": update_receipt(event["kind"]),
                    "is_error": False,
                }
            output = None
            if call["name"] == "agents":
                output = self.profiles.page(
                    **call["arguments"],
                    budget=min(4096, self.limits["tool_output_max_bytes"]),
                    kinds=self._profile_kinds(),
                )
            elif call["name"] == "session_memory":
                output = encode_memory(await self.memory_recall(**call["arguments"]))
            elif call["name"] == "tdd_cycle":
                output = self.tdd.begin(call, self.workspace)
                behavior = f"behavior: {self.tdd.cycle['behavior']}"
                await self._record(
                    {"type": "tdd_progress", "message": behavior, "model_feedback": False}
                )
            elif call["name"] == "skill":
                selected = next(
                    (
                        skill
                        for skill in self.available_skills()
                        if skill["name"] == call["arguments"].get("name")
                    ),
                    None,
                )
                if selected is None:
                    raise self._unavailable_skill(call["arguments"].get("name"))
                if selected.get("plugin"):
                    if self.plugins is None:
                        raise GearFifthError("policy_denied", "Plugin skill is unavailable")
                    self.plugins.check_skill(selected)
                output = f"Skill {selected['name']}:\n{selected['body']}" + (
                    "\n[cut at the skill size limit]" if selected.get("truncated") else ""
                )
            elif call["name"] == "task" and not call["arguments"]["prompt"].strip():
                raise GearFifthError(
                    "invalid_arguments", "prompt is required: say what the subagent should find"
                )
            await self._save_checkpoint(action)
            await self.checkpoints.before_command(self, action)
            await self._record(
                {
                    "type": "tool_started",
                    "call_id": call["id"],
                    "tool": call["name"],
                    "fingerprint": action["fingerprint"],
                    **self._command_directory(action),
                    "effects": action["effects"],
                    "summary": action["summary"],
                    **(
                        {"permission_source": context["permission_source"]}
                        if context.get("permission_source")
                        else {}
                    ),
                    **({"read_only": True} if action.get("read_only") else {}),
                    **(
                        {"classification": {"label": context["classification"]}}
                        if context.get("classification")
                        else {}
                    ),
                }
            )
        except GearFifthError as error:
            return await self._reject(call, error, report)
        try:
            self.steering.check_action()
            if output is not None:
                result = tool_result(call["id"], output)
            elif call["name"] == "task":
                result = await self._helper(call, report, cancel)
            elif call["name"] == "workflow":

                async def execute_step(step, arguments):
                    nested = {
                        "id": self._claim_id(""),
                        "name": step["tool"],
                        "arguments": arguments,
                    }
                    return await self._tool(
                        nested,
                        report,
                        cancel,
                        workflow={"call_id": call["id"], "step": step["id"]},
                    )

                result = await self.workflow.run(
                    call,
                    execute=execute_step,
                    check=self.steering.check_action,
                    cancel=cancel,
                    output_limit=self.limits["tool_output_max_bytes"],
                )
            elif call["name"] == "team":
                staged = await self.teams.run(
                    call["arguments"]["tasks"],
                    cancel,
                    report,
                    reserve_parent_reply=self._task_model_driven,
                    profiles=team_profiles,
                )
                # Detailed source hashes and all paths remain inspectable with
                # /team status ID; the model receives a bounded working result.
                shown = copy.deepcopy(staged)
                shown["changes"] = shown["changes"][:32]
                shown["omitted_changes"] = max(0, len(staged["changes"]) - 32)
                text = json.dumps(shown, ensure_ascii=False)
                if len(text.encode()) > self.limits["tool_output_max_bytes"]:
                    shown = {key: staged[key] for key in ("id", "state", "requests", "unverified")}
                    shown["notice"] = "Detailed team state is available through /team status ID."
                    text = json.dumps(shown)
                result = tool_result(call["id"], text)
            else:
                result = await maybe_await(self.tools.execute(action, context))
        except GearFifthError as error:
            result = tool_result(call["id"], error.message, status="failed", error=error)
        except Exception as error:
            info = GearFifthError(
                "internal", f"Tool execution failed: {error}", side_effect="possible"
            )
            result = tool_result(call["id"], info.message, status="failed", error=info)
        if self.mode == "tdd" and not self._reviewing:
            progress = self.tdd.after(action, result, evidence)
            if progress and self.tdd.pending_check is not None:
                await self._tdd_progress(result, progress)
                progress = await self._check_tdd_changes(cancel)
            if progress:
                await self._tdd_progress(result, progress)
            command = self.tdd.automatic_run(action, result)
            if command is not None:
                await self._run_tdd_command(command, call, report, cancel, result)
        result["output"] += "".join(block for _, block in instructions)
        await self._record({"type": "tool_finished", "result": result})
        if isinstance(result.get("notice"), str):
            # What the person should know about the result, such as PDFs left unsearched.
            await self._notice_once("tool:" + result["notice"], result["notice"])
        hook_error = None
        if self.hooks and not core_tool:
            try:
                await self.hooks.run(
                    "after_tool",
                    action,
                    context,
                    approve=self._approve,
                    record=self._record,
                    result=result,
                )
            except GearFifthError as error:
                # The original outcome is already durable, even when a user
                # stops while a post-hook is waiting for approval or running.
                await self._record({"type": "warning", "message": error.message})
                hook_error = error.message
        if instructions:
            await self._record(
                {
                    "type": "instructions_loaded",
                    "call_id": call["id"],
                    "sources": [source for source, _ in instructions],
                }
            )
            self._reply_folders.update(Path(source["path"]).parent for source, _ in instructions)
        report["changed_files"] = sorted(
            set(report["changed_files"]) | set(result.get("changed_paths", []))
        )
        if self._reviewing and result["status"] == "success":
            observed = {row["path"] for row in result.get("observed", [])}
            combined = sorted(set(report["reviewed_files"]) | observed)
            report["reviewed_files"] = combined[:100]
            report["reviewed_files_truncated"] |= len(combined) > 100
        if "execute" in action["effects"]:
            report["commands"].append(
                {
                    "summary": action["summary"],
                    "status": result["status"],
                    "exit_code": result.get("exit_code"),
                }
            )
        shown = result["output"]
        if not instructions and workflow is None:
            shown = await self._shorten(call, result)
        return {
            "type": "tool_result",
            "call_id": call["id"],
            "output": shown,
            "is_error": result["status"] != "success",
            **(
                {
                    "truncated": result.get("truncated", False),
                    "instructions": "".join(block for _, block in instructions),
                    "hook_error": hook_error,
                }
                if workflow is not None
                else {}
            ),
        }

    async def _shorten(self, call: dict, result: dict) -> str:
        if call["name"] not in REUSABLE_TOOLS or result["status"] != "success":
            return result["output"]
        own = (
            self.tools.model_text(call, result["output"])
            if hasattr(self.tools, "model_text")
            else None
        )
        shortened = shorten_observation(
            call,
            result,
            self.conversation.messages,
            (event["kind"] for event in self.session.events),
            model_text=own,
        )
        if shortened is not None:
            await self._record(shortened)
            return shortened["text"]
        return result["output"]

    def _helper_output(
        self, call: dict, result: dict, messages: list[dict], events: list[dict]
    ) -> dict | None:
        return shorten_observation(call, result, messages, events)

    @staticmethod
    def _helper_tool_notice(parent_id: str, call: dict, phase: str, at_ms: int) -> dict:
        """Identify a pending child action without sending its prompt, query or arguments."""
        notice = {
            "type": "helper_tool_progress",
            "phase": phase,
            "parent_call_id": parent_id,
            "call_id": call["id"],
            "tool": call["name"],
            "at_ms": at_ms,
        }
        arguments = call.get("arguments")
        if call["name"] in READ_TOOLS and isinstance(arguments, dict):
            path = arguments.get("path")
            if isinstance(path, str) and path:
                notice["path"] = path
        return notice

    async def _helper(self, call: dict, report: dict, cancel: asyncio.Event) -> dict:
        args = call["arguments"]
        profile = (
            self.profiles.select(args["profile"], kind="subagent")
            if args.get("profile") is not None
            else None
        )
        messages = [message("user", args["prompt"].strip())]
        observations = []
        request_preparations_ms = []
        allowed = min(self.helper_requests, self.limits["max_turns"] - report["model_calls"] - 1)
        usage, steps, answer, error, count, cut = {}, [], "", None, 0, False
        helper_tools = (
            self.tools.fork_read_only()
            if hasattr(self.tools, "fork_read_only")
            else copy.copy(self.tools)
        )
        if not hasattr(self.tools, "fork_read_only") and hasattr(helper_tools, "reads"):
            helper_tools.reads = {}
        if profile:
            if not hasattr(self.tools, "fork_read_only"):
                raise GearFifthError(
                    "mode_forbidden", "Custom subagents require a scoped read-only registry"
                )
            allowed = min(allowed, profile.max_requests)
            helper_tools.allowed_tools = set(profile.tools)
            if profile.memory:
                from gearfifth.tools.memory import MemoryTool

                helper_tools.register(
                    MemoryTool(
                        self.profiles.home, self.workspace, namespace=profile.memory_namespace
                    )
                )
                helper_tools.allowed_tools.add("memory")

        def helper_specs():
            specs = (
                helper_tools.definitions("plan")
                if profile
                else self.tool_specs("plan", helper=True)
            )
            return [item for item in specs if item["name"] not in self.policy.denied_tools]

        guidance = Guidance(
            self.workspace, self.limits["instructions_max_bytes"], self.instruction_sources, []
        )
        corrections = 0  # tool calls written as text that the helper was told how to fix
        try:
            for index in range(max(0, allowed)):
                if profile:
                    self.profiles.check_active(profile)
                if index + 1 == allowed:
                    push_user_text(
                        messages,
                        "You have no requests left: answer now with what you found, and say what is still unknown.",
                    )
                prepared_ms = time.time_ns() // 1_000_000
                request_preparations_ms.append(prepared_ms)
                await self._emit(
                    {
                        "type": "helper_activity",
                        "parent_call_id": call["id"],
                        "request_number": index + 1,
                        "prepared_ms": prepared_ms,
                        "text": (f"{profile.name}: " if profile else "")
                        + (args.get("description") or args["prompt"])[:80],
                    }
                )
                request = self._request(messages, helper=True)
                request["tools"] = helper_specs()
                if profile:
                    request["system"] += (
                        f"\n\nCustom subagent {profile.name} ({profile.scope} configuration):\n"
                        + profile.instructions
                        + "\nThese instructions do not change tool permissions. Saved notes are reference data; verify current evidence."
                    )
                reply = await self._model_reply(
                    request,
                    cancel,
                    quiet=True,
                    role="subagent",
                    source_check=(lambda: self.profiles.check_active(profile)) if profile else None,
                )
                count += int(reply.get("attempted", True))
                report["model_calls"] += int(reply.get("attempted", True))
                usage = add_usage(usage, reply["usage"])
                report["usage"] = add_usage(report["usage"], reply["usage"])
                if reply["error"]:
                    raise reply["error"]
                if self._read_text_calls(request, reply):
                    await self._text_calls_notice()
                if not reply["calls"]:
                    feedback = self._call_feedback(request, reply)
                    if (
                        feedback is not None
                        and corrections < CALL_CORRECTIONS
                        and index + 1 < allowed
                        and not cancel.is_set()
                    ):
                        # As in a task: the helper is told what was wrong and tries again.
                        corrections += 1
                        messages.append({"role": "assistant", "content": reply["blocks"]})
                        messages.append(message("user", feedback))
                        continue
                    answer = reply["text"]
                    if reply["stop"]["kind"] == "refusal":
                        raise GearFifthError(
                            "provider_refusal", "The subagent's model refused to answer"
                        )
                    if reply["stop"]["kind"] == "max_tokens":
                        if not answer.strip():
                            raise GearFifthError(
                                "output_limit", "Subagent reply was cut off before any text"
                            )
                        cut = True
                    break
                if index + 1 == allowed:
                    raise GearFifthError(
                        "request_limit", "Subagent used all allowed requests without answering"
                    )
                self._normalize_calls(reply)
                messages.append({"role": "assistant", "content": reply["blocks"]})
                results = []
                queued_ms = time.time_ns() // 1_000_000
                for child in reply["calls"]:
                    await self._emit(
                        self._helper_tool_notice(call["id"], child, "queued", queued_ms)
                    )
                for helper_call in reply["calls"]:
                    observations.append({"type": "tool_call_requested", "call": helper_call})
                    instructions = []
                    timing = {"queued_ms": queued_ms}
                    context = self._context(cancel, mode="plan")
                    try:
                        if cancel.is_set():
                            raise GearFifthError(
                                "cancelled", "Task stopped before subagent tool execution"
                            )
                        if profile:
                            self.profiles.check_active(profile)
                        spec = next(
                            (
                                item
                                for item in helper_specs()
                                if item["name"] == helper_call["name"]
                            ),
                            None,
                        )
                        if spec is None:
                            raise GearFifthError(
                                "mode_forbidden", "Subagents only use registered read-only tools"
                            )
                        action = await maybe_await(helper_tools.prepare(helper_call, context))
                        if set(action["effects"]) != {"read"}:
                            raise GearFifthError(
                                "mode_forbidden", "Subagents cannot perform side effects"
                            )
                        # Preparation can await user code. Recheck at execution,
                        # just as queued model requests recheck at dispatch.
                        if cancel.is_set():
                            raise GearFifthError(
                                "cancelled", "Task stopped before subagent tool execution"
                            )
                        if profile:
                            self.profiles.check_active(profile)
                        self.policy.check(action, spec)
                        # A helper's tool call is checked by the same hooks as the
                        # parent's; its notes tool is internal memory, like CORE_TOOLS.
                        hooked = self.hooks and helper_call["name"] not in CORE_TOOLS | {"memory"}
                        if hooked:
                            await self.hooks.run(
                                "before_tool",
                                action,
                                context,
                                approve=self._approve,
                                record=self._record,
                            )
                            self.policy.check(action, spec)
                        instructions = guidance.discover(action)
                        await self._skipped_instructions(guidance)
                        timing["started_ms"] = max(queued_ms, time.time_ns() // 1_000_000)
                        started = self._helper_tool_notice(
                            call["id"], helper_call, "started", timing["started_ms"]
                        )
                        # Enter execution without an extra suspension after the checks.
                        # A slow tool's start still reaches the screen before its result.
                        publishing = asyncio.create_task(self._emit(started))
                        try:
                            result = await maybe_await(helper_tools.execute(action, context))
                        finally:
                            timing["ended_ms"] = max(
                                timing["started_ms"], time.time_ns() // 1_000_000
                            )
                            await publishing
                        if hooked:
                            try:
                                await self.hooks.run(
                                    "after_tool",
                                    action,
                                    context,
                                    approve=self._approve,
                                    record=self._record,
                                    result=result,
                                )
                            except GearFifthError as error:
                                await self._record({"type": "warning", "message": error.message})
                        result["output"] += "".join(text for _, text in instructions)
                        if instructions:
                            guidance.observe(
                                {
                                    "kind": {
                                        "type": "instructions_loaded",
                                        "sources": [source for source, _ in instructions],
                                    }
                                }
                            )
                        steps.append(action["summary"])
                        await self._emit(
                            {
                                "type": "helper_activity",
                                "parent_call_id": call["id"],
                                "child_call_id": helper_call["id"],
                                "text": action["summary"],
                            }
                        )
                    except GearFifthError as issue:
                        if "ended_ms" not in timing:
                            timing["ended_ms"] = max(queued_ms, time.time_ns() // 1_000_000)
                        if issue.code == "cancelled":
                            timing["cancelled"] = True
                        result = tool_result(
                            helper_call["id"], "Not run: " + issue.message, status="failed"
                        )
                    observations.append({"type": "tool_finished", "result": result})
                    sources = [source for source, _ in instructions]
                    if sources:
                        observations.append(
                            {"type": "instructions_loaded", "call_id": helper_call["id"]}
                        )
                    shortened = (
                        self._helper_output(helper_call, result, messages, observations)
                        if not sources
                        else None
                    )
                    if shortened is not None:
                        observations.append(shortened)
                    shown = shortened["text"] if shortened is not None else result["output"]
                    # Child evidence never enters parent replay or grants the
                    # parent permission to edit a file that only the helper read.
                    evidence = {
                        "type": "helper_tool_finished",
                        "parent_call_id": call["id"],
                        "call": helper_call,
                        "result": result,
                        "activity": timing,
                    }
                    if sources:
                        evidence["instruction_sources"] = sources
                    if shortened is not None:
                        evidence["model_output"] = shown
                        if shortened.get("refers_to"):
                            evidence["refers_to"] = shortened["refers_to"]
                    await self._record(evidence)
                    results.append(
                        {
                            "type": "tool_result",
                            "call_id": helper_call["id"],
                            "output": shown,
                            "is_error": result["status"] != "success",
                        }
                    )
                messages.append({"role": "user", "content": results})
            else:
                raise GearFifthError(
                    "request_limit", "No subagent requests remain; main agent must finish"
                )
        except GearFifthError as issue:
            error = issue
        await self._record(
            {
                "type": "helper_finished",
                "call_id": call["id"],
                "requests": count,
                "usage": usage,
                "steps": steps,
                **(
                    {"activity": {"request_preparations_ms": request_preparations_ms}}
                    if request_preparations_ms
                    else {}
                ),
                **({"profile": profile.provenance()} if profile else {}),
            }
        )
        if error:
            return tool_result(
                call["id"],
                cut_bytes(
                    "The subagent stopped: " + error.message, self.limits["tool_output_max_bytes"]
                ),
                status="failed",
                error=error,
            )
        if not answer.strip():
            answer = "The subagent gave no answer."
        maximum = self.limits["tool_output_max_bytes"]
        truncated = len(answer.encode()) > maximum or cut
        if truncated:
            ending = "\n[The subagent's answer was cut here.]"
            answer = cut_bytes(answer, maximum - len(ending.encode())) + ending
        return tool_result(call["id"], answer.strip(), truncated=truncated)

    def attach(self, path: str) -> None:
        """Queue each lexical file path once, without resolving untrusted links."""
        normalized = str(self.workspace / path)
        if normalized not in self.attachments:
            self.attachments.append(normalized)

    async def _attachments(self, cancel: asyncio.Event) -> list[dict]:
        attachments, paths = [], self.attachments
        self.attachments = []
        self._attachment_sources = []
        for index, path in enumerate(paths[:10]):
            try:
                call = {
                    "id": self._claim_id(f"attachment_{self.session.last_seq}_{index}"),
                    "name": "read",
                    "arguments": {"path": str(path)},
                }
                context = self._context(cancel)
                action = await maybe_await(self.tools.prepare(call, context))
                spec = next(
                    spec for spec in self.tools.definitions(self.mode) if spec["name"] == "read"
                )
                self.policy.check(action, spec)
                # An attached file is a read: the person's read hooks check it as they
                # check one the model asks for.
                if self.hooks:
                    await self.hooks.run(
                        "before_tool", action, context, approve=self._approve, record=self._record
                    )
                    self.policy.check(action, spec)
                outcome = await maybe_await(self.tools.execute(action, context))
                if self.hooks:
                    try:
                        await self.hooks.run(
                            "after_tool",
                            action,
                            context,
                            approve=self._approve,
                            record=self._record,
                            result=outcome,
                        )
                    except GearFifthError as error:
                        await self._record({"type": "warning", "message": error.message})
                if outcome["status"] != "success":
                    raise GearFifthError("io", outcome["output"])
                instructions = self.guidance.discover(action)
                await self._skipped_instructions(self.guidance)
                outcome["output"] += "".join(block for _, block in instructions)
                if instructions:
                    self._attachment_sources.append(
                        (call["id"], [source for source, _ in instructions])
                    )
            except GearFifthError as error:
                await self._record(
                    {"type": "warning", "message": f"Could not attach {path}: {error.message}"}
                )
                continue
            attachments.append(
                {
                    "path": action["targets"][0]["path"],
                    "text": outcome["output"],
                    "truncated": outcome.get("truncated", False),
                    "observed": outcome.get("observed", []),
                }
            )
        if len(paths) > 10:
            await self._record(
                {"type": "warning", "message": "Only the first 10 attachments were included"}
            )
        return attachments

    async def run_task(self, prompt: str, cancel: asyncio.Event | None = None) -> dict:
        if self._busy:
            raise GearFifthError("internal", "A task is already running")
        if self._broken:
            raise self._write_failure("Session log failed", "resume to recover")
        identity = {key: self._provider_for().info()[key] for key in ("provider", "model")}
        if self._context_model is not None and identity != self._context_model:
            self.context_tokens, self.compact_failed_at, self._prefix = None, None, None
            self._context_anchor = None
        self._context_model = identity
        report = _blank_report(self._caps().get("context_window"))
        if self._reviewing:
            report.update(review=True, reviewed_files=[], reviewed_files_truncated=False)
        self._busy = True
        self.tdd = TddState()
        self._report = report
        local_cancel = asyncio.Event()
        self._task_cancel = local_cancel
        self._declined_stop = False
        self.policy.begin_task()
        self.holds.begin_task()
        timed_out = False
        request_number = 0
        unsaved_requests = {}

        def stopped() -> str:
            """Why a stopped task stopped: declines, the time limit, or the user's stop."""
            return "declined" if self._declined_stop else "time_limit" if timed_out else "cancelled"

        async def watch_timeout() -> None:
            nonlocal timed_out
            # Held time does not count toward the limit.
            await self.holds.sleep_active(self.limits["max_task_duration_ms"] / 1000)
            timed_out = True
            local_cancel.set()

        async def watch_cancel() -> None:
            if cancel is not None:
                await cancel.wait()
                local_cancel.set()

        watchers = [asyncio.create_task(watch_timeout()), asyncio.create_task(watch_cancel())]
        if cancel is not None and cancel.is_set():
            local_cancel.set()
        reminder, context_recovered, thinking_retried = False, False, False
        corrections = 0  # tool calls written as text that the model was told how to fix
        # Summaries made because the next request would not fit: in a row since the
        # last reply, and whether one failed in this task.
        sizing = {"in_a_row": 0, "failed": False}
        # The latest failure and how many identical calls in a row ended in it.
        streak: tuple[tuple | None, int] = (None, 0)
        try:
            await self.initialize()
            if self.timelines is not None and self.timelines.requested:
                notice = await self._update_timeline()
                if notice:
                    await self._emit(notice)
            await self._check_chat_only()
            if hasattr(self.tools, "begin_task"):
                self.tools.begin_task()
            self.workflow.begin_task()
            await self._prepare_window(local_cancel, report)
            if self.needs_compaction() and not local_cancel.is_set():
                await self._compact(cancel=local_cancel, by="system", report=report)
            packet = (
                await self._docs_packet(prompt, local_cancel)
                if self.mode == "docs" and not self._reviewing
                else None
            )
            attachments = await self._attachments(local_cancel)
            event = await self._record(
                {
                    "type": "user_message",
                    "text": prompt,
                    **({"attachments": attachments} if attachments else {}),
                    **({"docs": packet} if packet is not None else {}),
                }
            )
            self.conversation.begin_task(
                event["seq"], prompt, user_text(prompt, attachments, packet)
            )
            for call_id, sources in self._attachment_sources:
                await self._record(
                    {"type": "instructions_loaded", "call_id": call_id, "sources": sources}
                )
            while report["model_calls"] < self.limits["max_turns"]:
                if local_cancel.is_set():
                    report["stop"] = stopped()
                    break
                # One tool round has finished and nothing is in flight: a hold waits here.
                await self._gate("turn", local_cancel, report)
                if local_cancel.is_set():
                    report["stop"] = stopped()
                    break
                await self._apply_steering()
                current_prompt = (
                    self.conversation.marks[-1]["text"] if self.conversation.marks else prompt
                )
                await self._refresh_memory(current_prompt, event["seq"])
                if self.steering.has_pending:
                    continue
                request = self._request()
                prefix = hashlib.sha256(
                    json.dumps(
                        {key: request[key] for key in ("model", "system", "tools")}, sort_keys=True
                    ).encode()
                ).hexdigest()
                # Signed thinking is bound to the earlier request prefix. Unsigned
                # reasoning from Chat Completions servers is not, and some servers
                # require it back on every later request, so it stays.
                if prefix != self._prefix and any(
                    block["type"] == "redacted_thinking"
                    or block["type"] == "thinking"
                    and block.get("signature")
                    for item in self.conversation.messages
                    for block in item["content"]
                ):
                    error = GearFifthError(
                        "provider_thinking_mismatch",
                        "Request prefix changed; dropping old thinking blocks",
                    )
                    await self._record({"type": "thinking_dropped", "error": error.to_dict()})
                    self.conversation.strip_thinking()
                    await self._refresh_memory(prompt, event["seq"])
                    request = self._request()
                self._prefix = prefix
                if self.steering.has_pending:
                    continue
                if await self._fit_window(request, local_cancel, report, sizing):
                    continue
                if request["tools"] and report["model_calls"] + 1 == self.limits["max_turns"]:
                    last = request["messages"][-1]
                    if last["role"] == "user":
                        # This applies only to this request. Keep the tool results first
                        # and leave the journal and cacheable provider prefix unchanged.
                        last["content"].append({"type": "text", "text": FINAL_TURN_NOTICE})
                        if self.request_overflows(request):
                            last["content"].pop()
                reply = await self._model_reply(
                    request,
                    local_cancel,
                    source_check=self.steering.check_action,
                    activity_number=request_number + 1,
                )
                if reply.get("corrected_before_dispatch"):
                    continue
                request_number += 1
                sizing["in_a_row"] = 0
                report["model_calls"] += int(reply.get("attempted", True))
                report["usage"] = add_usage(report["usage"], reply["usage"])
                error = reply["error"]
                if error:
                    if "activity" in reply:
                        # A cancelled or internally retried request can finish
                        # without an assistant message or a terminal error record.
                        unsaved_requests[request_number] = reply["activity"]
                    if (
                        error.code == "provider_context_too_long"
                        and not reply["started"]
                        and not context_recovered
                        and self._summary_wait_over()
                    ):
                        context_recovered = True
                        if await self._compact(
                            cancel=local_cancel, by="system", report=report, mid_task=True
                        ):
                            continue
                    if error.code == "provider_thinking_mismatch" and not reply["started"]:
                        self.conversation.strip_thinking()
                        await self._record({"type": "thinking_dropped", "error": error.to_dict()})
                        if (
                            not thinking_retried
                            and report["model_calls"] < self.limits["max_turns"]
                        ):
                            thinking_retried = True
                            continue
                    if reply["blocks"]:
                        await self._store_reply(reply)
                        unsaved_requests.pop(request_number, None)
                        results = [
                            await self._reject(
                                call,
                                GearFifthError(
                                    "cancelled", "Provider stopped before tools could run"
                                ),
                                report,
                            )
                            for call in reply["calls"]
                        ]
                        if results:
                            self.conversation.messages.append({"role": "user", "content": results})
                    report["stop"] = (
                        stopped()
                        if error.code == "cancelled"
                        else "turn_limit"
                        if error.code == "request_limit"
                        else "provider_error"
                    )
                    report["unresolved"].append(error.message)
                    if error.code != "cancelled":
                        failed = {"type": "error", "error": error.to_dict()}
                        remaining = unsaved_requests.pop(request_number, None)
                        if remaining is not None:
                            failed["activity"] = remaining
                        await self._record(failed)
                    break
                await self._store_reply(reply, request)
                report["final_text"] = reply["text"]
                native = reply["native_usage"] or {}
                self.context_tokens = (
                    native["input_tokens"] + native.get("output_tokens", 0)
                    if native.get("input_tokens") is not None
                    else None
                )
                report["context_tokens"] = self.context_tokens
                if reply["stop"]["kind"] in {"max_tokens", "refusal"}:
                    report["stop"] = (
                        "output_limit" if reply["stop"]["kind"] == "max_tokens" else "refused"
                    )
                    results = [
                        await self._reject(
                            call,
                            GearFifthError("output_limit", "Incomplete reply; tool call not run"),
                            report,
                        )
                        for call in reply["calls"]
                    ]
                    if results:
                        self.conversation.messages.append({"role": "user", "content": results})
                    break
                if not reply["calls"]:
                    feedback = self._call_feedback(request, reply)
                    if feedback is None:
                        await self._check_tool_markup(request, reply)
                    elif (
                        corrections < CALL_CORRECTIONS
                        and report["model_calls"] < self.limits["max_turns"]
                        and not local_cancel.is_set()
                    ):
                        # The model is told what was wrong and tries again in this task.
                        corrections += 1
                        await self._record(
                            {
                                "type": "tdd_progress",
                                "message": feedback,
                                "model_feedback": True,
                                "reason": "text_call",
                            }
                        )
                        self.conversation.messages.append(message("user", feedback))
                        continue
                    else:
                        await self._unread_call_line(corrections)
                    if self.steering.has_pending:
                        continue
                    # Before it finishes: a hold here, and a correction made while held,
                    # keeps the task going.
                    await self._gate("end", local_cancel, report)
                    if local_cancel.is_set():
                        report["stop"] = stopped()
                        break
                    if self.steering.has_pending:
                        continue
                    try:
                        if self.mode == "tdd" and not self._reviewing:
                            self.tdd.completion()
                        report["stop"] = "completed"
                        break
                    except GearFifthError as issue:
                        if reminder:
                            report["stop"] = "error"
                            report["unresolved"].append(issue.message)
                            await self._record({"type": "error", "error": issue.to_dict()})
                            break
                        reminder = True
                        await self._record(
                            {
                                "type": "tdd_progress",
                                "message": issue.message,
                                "model_feedback": True,
                            }
                        )
                        self.conversation.messages.append(message("user", issue.message))
                        continue
                results = []
                self._reply_folders.clear()
                repeated = None
                for call in reply["calls"]:
                    if local_cancel.is_set():
                        reason = (
                            f"Task stopped after the user declined {DECLINE_LIMIT} actions"
                            if self._declined_stop
                            else "Task stopped before tool execution"
                        )
                        results.append(
                            await self._reject(call, GearFifthError("cancelled", reason), report)
                        )
                    elif repeated is not None:
                        results.append(
                            await self._reject(
                                call,
                                GearFifthError(
                                    "cancelled",
                                    "Task stopped: the same call failed the same way "
                                    f"{REPEATED_FAILURES} times in a row",
                                ),
                                report,
                            )
                        )
                    else:
                        if self.steering.has_pending:
                            results.append(
                                await self._reject(
                                    call,
                                    GearFifthError(
                                        "task_updated",
                                        "The user corrected this task; reconsider this action",
                                    ),
                                    report,
                                )
                            )
                        else:
                            results.append(await self._tool(call, report, local_cancel))
                            progress, saved = self._call_progress(call["id"])
                            self.holds.after_call(
                                call["id"], saved.get("status") if progress == "finished" else None
                            )
                        failure = self._failure_key(call)
                        count = streak[1] + 1 if failure is not None and failure == streak[0] else 1
                        streak = (failure, count if failure is not None else 0)
                        if streak[1] >= REPEATED_FAILURES:
                            repeated = call
                self.conversation.messages.append({"role": "user", "content": results})
                if repeated is not None:
                    text = (
                        f"Stopped the task: the same call failed the same way {REPEATED_FAILURES} "
                        f"times in a row ({self._call_label(repeated)})"
                    )
                    report["stop"] = "repeated_failure"
                    report["unresolved"].append(text)
                    await self._record({"type": "warning", "message": text})
                    break
            if report["stop"] is None:
                report["stop"] = stopped() if local_cancel.is_set() else "turn_limit"
        except GearFifthError as error:
            if self._broken:
                raise
            report["stop"] = stopped() if error.code == "cancelled" else "error"
            report["unresolved"].append(error.message)
            await self._record({"type": "error", "error": error.to_dict()})
        finally:
            self._busy = False
            self._report, self._task_cancel = None, None
            self.holds.end_task()
            for watcher in watchers:
                watcher.cancel()
            await asyncio.gather(*watchers, return_exceptions=True)
            if not self._broken:
                await self._apply_steering()
            self.steering.task = None
        if self.mode == "docs":
            # The embedding requests of this question and its docs searches, from the
            # packet and the tool results the journal holds.
            embedding = docs_passages.embedding_usage(self.session.events)
            if embedding is not None:
                report["embedding"] = embedding
        if not self._broken:
            ended = {"type": "turn_ended", "stop": report["stop"], "usage": report["usage"]}
            if unsaved_requests:
                ended["activity"] = {"model_requests": list(unsaved_requests.values())}
            await self._record(ended)
        self._last_report = copy.deepcopy(report)
        return report

    def _failure_key(self, call: dict) -> tuple | None:
        """The call and how it failed, from the journal; None when it did not fail, or
        when the user's answer, a stop or new instructions decided its outcome."""
        for event in reversed(getattr(self.session, "events", [])[-64:]):
            kind = event["kind"]
            if kind["type"] == "tool_finished" and kind["result"].get("call_id") == call["id"]:
                result = kind["result"]
                if result.get("status") == "success":
                    return None
                code = (result.get("error") or {}).get("code")
                # What the command did, without the IDs Gear Fifth's own lines carry.
                output = SAVED_OUTPUT_HINT.sub("", str(result.get("output", "")))
                output = leftovers.without_ids(output)
                outcome = ("failed", code, result.get("exit_code"), output)
                break
            if kind["type"] == "tool_call_rejected" and kind.get("call_id") == call["id"]:
                code = kind["error"].get("code")
                if code in NOT_REPEATED_FAILURES:
                    return None
                outcome = ("not run", code, kind["error"].get("message"))
                break
        else:
            return None
        arguments = json.dumps(call.get("arguments"), sort_keys=True, default=str)
        return (call["name"], arguments, *outcome)

    def _normalize_calls(self, reply: dict) -> None:
        """Give tool observations unambiguous IDs in parent and helper conversations."""
        calls = []
        for block in reply["blocks"]:
            if block["type"] == "tool_use":
                block["id"] = self._claim_id(block.get("id", ""))
                calls.append({key: value for key, value in block.items() if key != "type"})
        reply["calls"] = calls

    async def _store_reply(self, reply: dict, request: dict | None = None) -> None:
        """Record a reply; with its ``request``, tool calls written as text are read first."""
        recovered = request is not None and self._read_text_calls(request, reply)
        held, shown = reply.get("held", ""), reply.get("shown", 0)
        # A call read from the text is shown as its tool line, not as the model's words;
        # text before it, and any text not read as a call, is shown now.
        rest = reply["text"][shown:] if recovered else held
        if rest:
            if (activity := reply.get("activity")) is not None and "first_text_ms" not in activity:
                activity["first_text_ms"] = time.time_ns() // 1_000_000
                activity["ended_ms"] = max(activity["ended_ms"], activity["first_text_ms"])
            await self._emit({"type": "assistant_delta", "text": rest})
        self._normalize_calls(reply)
        reply["blocks"] = answered(reply["blocks"])
        kind = {"type": "assistant_message", "content": reply["blocks"], "stop": reply["stop"]}
        if "activity" in reply:
            kind["activity"] = reply["activity"]
        if reply["native_usage"] is not None:
            kind["usage"] = reply["native_usage"]
            if request is not None and reply["native_usage"].get("input_tokens") is not None:
                # Count the actual projected request and its stored reply. Replaying the
                # journal cannot reconstruct an earlier memory packet or tool catalogue.
                provider = self._provider_for().info()
                kind["context_anchor"] = {
                    "provider": provider["provider"],
                    "model": request.get("model", provider["model"]),
                    "fixed_bytes": _fixed_request_bytes(request),
                    "history_bytes": self._sent_bytes(request["messages"])
                    + self._sent_bytes([{"role": "assistant", "content": reply["blocks"]}]),
                }
        if recovered:
            kind["recovered_from"] = reply["recovered_from"]
        await self._record(kind)
        self._context_anchor = kind.get("context_anchor")
        self.conversation.messages.append(
            {"role": "assistant", "content": copy.deepcopy(reply["blocks"])}
        )
        if recovered:
            await self._text_calls_notice()

    def needs_compaction(self) -> bool:
        used, window = self.context_tokens, self._caps().get("context_window")
        if used is None:
            return False
        if not self._summary_wait_over():
            return False
        if window and used * 100 >= window * 80:
            return True
        strategy = self.limits.get("compact_for", "window")
        prices = (
            {"cache_read": 1000, "cache_write": 1000, "output": 1000}
            if strategy == "tokens"
            else self.limits.get("prices")
            if strategy == "cost"
            else None
        )
        tasks = sum(event["kind"]["type"] == "turn_ended" for event in self.session.events)
        requests = sum(
            event["kind"]["type"] == "assistant_message" for event in self.session.events
        )
        if used < 64000 or tasks < 3 or not prices:
            return False
        unread, kept = self._kept_tokens(used)
        return compaction_pays(used, unread, kept, prices, requests / tasks)

    async def _prepare_window(self, cancel: asyncio.Event, report: dict) -> None:
        """Before the first request with a model, learn the window its server runs with.

        The adapter reads it once, where the runtime reports it, and never fails;
        a small window is then said once, with the setting that fixes it.
        """
        prepare = getattr(self._provider_for(), "prepare", None)
        if callable(prepare) and not cancel.is_set():
            await prepare(cancel)
        report["context_window"] = self._caps().get("context_window")
        await self._window_notice()

    async def _window_notice(self) -> None:
        notice = getattr(self._provider_for(), "window_notice", None)
        text = notice() if callable(notice) else None
        if text:
            await self._notice_once("window " + self._model_label(), text)

    def window_status(self) -> dict:
        """The window in use and where it comes from, for /status; no I/O."""
        status = getattr(self._provider_for(), "window_status", None)
        return status() if callable(status) else {"window": self._caps().get("context_window")}

    def next_request_tokens(self, request: dict) -> int:
        """Estimate the request using native usage and subsequent growth at 3 bytes/token."""
        messages = request["messages"]
        last = next(
            (i for i in range(len(messages) - 1, -1, -1) if messages[i]["role"] == "assistant"),
            None,
        )
        fixed = _fixed_request_bytes(request)
        if self.context_tokens is None or last is None:
            return (fixed + self._sent_bytes(messages)) // 3
        tail = self._sent_bytes(messages[last + 1 :])
        history = self._sent_bytes(messages[: last + 1])
        anchor = self._context_anchor
        if anchor is None:
            # A legacy native count may include expensive cached input; its
            # schema size is unknown. Either estimate can be the larger one.
            return max(self.context_tokens + tail // 3, (fixed + history + tail) // 3)
        model = self._provider_for().info()
        if anchor["provider"] != model["provider"] or anchor["model"] != request.get(
            "model", model["model"]
        ):
            return (fixed + history + tail) // 3
        growth = max(0, fixed - anchor["fixed_bytes"]) + max(0, history - anchor["history_bytes"])
        return self.context_tokens + (growth + tail) // 3

    def _sent_bytes(self, messages: list[dict]) -> int:
        # Reasoning counts too: local servers get the current turn's reasoning back.
        return self._messages_bytes(messages) + sum(
            len(block.get("thinking", "").encode())
            for item in messages
            for block in item["content"]
            if block["type"] == "thinking"
        )

    def _input_limit(self, request: dict) -> int | None:
        """Tokens available after reserving room for the reply in a known window."""
        window = self._caps().get("context_window")
        if not window:
            return None
        room = request.get("max_output_tokens")
        if room is None:
            # Anthropic sends its own default; the other wire adapters send the
            # configured model option, if any. A capability alone is only a ceiling.
            provider = self._provider_for()
            room = getattr(provider, "max_output_tokens", None)
            if room is None:
                room = getattr(getattr(provider, "options", None), "max_output_tokens", None)
        if room is None:
            room = min(8192, window // 4)
        return max(0, window - room)

    def request_overflows(self, request: dict) -> bool:
        limit = self._input_limit(request)
        return limit is not None and self.next_request_tokens(request) > limit

    async def _fit_window(
        self, request: dict, cancel: asyncio.Event, report: dict, sizing: dict
    ) -> bool:
        """Summarize between tool rounds when ``request`` would not fit the window.

        This is the summary a context overflow already starts within a task, made
        before the server cuts or refuses the request. It needs a reply to
        summarize; at most two run before the next reply (the second one covers
        the current task too), and after one fails the task goes on without.
        True when one ran: the caller builds the request again.
        """
        report["context_window"] = self._caps().get("context_window")
        await self._window_notice()
        if (
            not self.limits.get("compact_within_task", True)
            or sizing["failed"]
            or sizing["in_a_row"] >= 2
            or cancel.is_set()
            or not any(item["role"] == "assistant" for item in self.conversation.messages)
            or not self._summary_wait_over()
            or not self.request_overflows(request)
        ):
            return False
        sizing["in_a_row"] += 1
        if not await self._compact(cancel=cancel, by="system", report=report, mid_task=True):
            sizing["failed"] = True
        return True

    def _kept_tokens(self, used: int) -> tuple[int, int]:
        total = self._messages_bytes(self.conversation.messages)
        if total == 0:
            return 0, 0
        apart = self.conversation.newest_task_apart()
        now, expanded = 0, 0
        keep = False
        if apart:
            expanded = self._messages_bytes(
                self.conversation.messages[apart[1] :], expand_dependencies=True
            )
            keep = expanded * 4 <= total
            if keep:
                now = self._messages_bytes(self.conversation.messages[apart[1] :])
            else:
                expanded = 0
        requests = self.conversation.requests + [
            mark["text"]
            for mark in (self.conversation.marks[:-1] if keep else self.conversation.marks)
        ]
        retained_bytes = retention(requests, self.conversation.correction_bytes)["bytes"]
        return int(used * min(1.0, now / total)), int(
            used * min(1.0, (expanded + retained_bytes) / total)
        )

    def _summary_wait_over(self) -> bool:
        if self.compact_failed_at is None:
            return True
        tokens, size = self.compact_failed_at
        if size is None:
            # Legacy failures did not record the size of the input. A reported
            # token count can stay fixed while new input grows. Let the next
            # attempt establish a baseline that accounts for both.
            return True
        window = self._caps().get("context_window")
        if tokens is not None and self.context_tokens is not None:
            if self.context_tokens >= tokens + max(1, (window or tokens) // 10):
                return True
        # A new user message or tool result can outgrow the window before the
        # provider reports it. Compare the conversation with its saved byte size.
        token_scale = window or tokens
        growth = (token_scale * 3 if token_scale else size) // 10
        return conversation_bytes(self.conversation.messages) >= size + max(1, growth)

    def _expanded_results(self, messages: list[dict]) -> dict[str, str]:
        """Full results needed by a retained delta whose base leaves the conversation."""
        kept = {
            block["call_id"]
            for item in messages
            for block in item["content"]
            if block["type"] == "tool_result"
        }
        full, references = {}, {}
        for event in self.session.events:
            kind = event["kind"]
            if kind["type"] == "tool_finished":
                full[kind["result"]["call_id"]] = kind["result"]["output"]
            elif kind["type"] == "result_shortened":
                references[kind["call_id"]] = kind.get("refers_to")
        return {
            call_id: output
            for call_id, output in full.items()
            if call_id in kept and references.get(call_id) and references[call_id] not in kept
        }

    def _messages_bytes(self, messages: list[dict], *, expand_dependencies: bool = False) -> int:
        expanded = self._expanded_results(messages) if expand_dependencies else {}
        size = 0
        for item in messages:
            visible = [
                block
                for block in item["content"]
                if block["type"] not in {"thinking", "redacted_thinking"}
            ]
            if not visible:
                size += len("(no answer)")
            for block in visible:
                if block["type"] == "tool_use":
                    size += len(block["name"].encode()) + len(
                        json.dumps(
                            block["arguments"], ensure_ascii=False, separators=(",", ":")
                        ).encode()
                    )
                elif block["type"] == "tool_result":
                    text = expanded.get(block["call_id"], block["output"])
                    size += len(text.encode())
                else:
                    size += len(block.get("text", "").encode())
        return size

    def _compacted_bytes(
        self, summary: str, kept_from: int | None, mid_task: bool, expanded: dict[str, str]
    ) -> int:
        candidate = copy.deepcopy(self.conversation)
        candidate.compact(summary, kept_from, mid_task)
        for call_id, output in expanded.items():
            candidate.replace_result(call_id, output)
        return conversation_bytes(candidate.messages)

    async def _compact(
        self,
        *,
        cancel: asyncio.Event,
        by: str,
        report: dict | None = None,
        focus: str = "",
        mid_task: bool = False,
    ) -> dict | None:
        before = self.context_tokens
        if by == "system" and self._input_limit(self.config) == 0:
            # Even an empty history leaves no room for input. Let the provider
            # answer or explain its limit without using requests on summaries.
            return None
        if not self.conversation.messages:
            raise GearFifthError("invalid_arguments", "Nothing to compact")
        apart = self.conversation.newest_task_apart()
        if apart and not mid_task:
            kept_bytes = self._messages_bytes(
                self.conversation.messages[apart[1] :], expand_dependencies=True
            )
            if kept_bytes * 4 > self._messages_bytes(self.conversation.messages):
                apart = None
        size_before = conversation_bytes(self.conversation.messages) if by == "system" else None
        expanded = self._expanded_results(self.conversation.messages[apart[1] :]) if apart else {}
        if (
            size_before is not None
            and apart
            and self._compacted_bytes("", apart[0], mid_task, expanded) >= size_before
        ):
            # Even an empty summary with the full tail would grow the conversation.
            # The active task can still be summarized in the same model request.
            apart, expanded = None, {}
        source = self.conversation.messages[: apart[1]] if apart else self.conversation.messages
        messages = copy.deepcopy(source)
        close_stopped_tool_round(messages)
        requests = self.conversation.requests + [
            mark["text"]
            for mark in (self.conversation.marks[:-1] if apart else self.conversation.marks)
        ]
        retained = retention(requests, self.conversation.correction_bytes)
        instruction = COMPACT_INSTRUCTION
        cut = [str(number) for number, _, shortened in retained["shown"] if shortened]
        if cut or retained["left_out"]:
            instruction += f" Some user requests are cut ({', '.join(cut)}) or left out ({retained['left_out']}); include their important requirements."
        else:
            instruction += " The user's messages are kept word for word after your summary, so do not repeat them."
        if focus.strip():
            instruction += " Keep in particular: " + focus.strip()
        push_user_text(messages, instruction)
        usage, error, summary = {}, None, ""
        for attempt in range(2):
            if report is not None and report["model_calls"] >= self.limits["max_turns"]:
                error = GearFifthError("request_limit", "No model requests remain for compaction")
                break
            request = self._request(messages)
            reply = await self._model_reply(request, cancel, quiet=True)
            usage = add_usage(usage, reply["usage"])
            if report is not None:
                report["usage"] = add_usage(report["usage"], reply["usage"])
                report["model_calls"] += int(reply.get("attempted", True))
            error = reply["error"]
            if error is not None:
                if (
                    attempt == 0
                    and error.code == "provider_context_too_long"
                    and not reply["started"]
                ):
                    limit = self._input_limit(request)
                    budget = None
                    if limit is not None:
                        budget = limit * 3 - _fixed_request_bytes(request)
                    if limit != 0 and shrink_summary_input(
                        messages, self.session.events, message_budget=budget
                    ):
                        continue
                break
            if reply["calls"] or reply["stop"]["kind"] != "end_turn" or not reply["text"].strip():
                error = GearFifthError(
                    "provider_protocol",
                    "The model did not write a usable summary; conversation unchanged",
                )
                break
            summary = reply["text"].strip()
            break
        if (
            not error
            and size_before is not None
            and self._compacted_bytes(summary, apart[0] if apart else None, mid_task, expanded)
            >= size_before
        ):
            error = GearFifthError(
                "compaction_no_savings",
                "The automatic summary would not shorten the conversation.",
            )
        if error:
            position = {}
            if size_before is not None:
                self.compact_failed_at = (before, size_before)
                position = {"context_tokens": before, "conversation_bytes": size_before}
            if by != "system" or error.code != "cancelled":
                await self._record(
                    {
                        "type": "compaction_failed",
                        "error": error.to_dict(),
                        "by": by,
                        "usage": usage,
                        **position,
                    }
                )
            if by == "user":
                raise error
            return None
        for call_id, output in expanded.items():
            await self._record({"type": "result_shortened", "call_id": call_id, "text": output})
            self.conversation.replace_result(call_id, output)
        event = {"type": "conversation_compacted", "summary": summary, "by": by, "usage": usage}
        if apart:
            event["kept_from"] = apart[0]
        if mid_task:
            event["mid_task"] = True  # between tool rounds: the session shows a line
        await self._record(event)
        self.conversation.compact(summary, apart[0] if apart else None, mid_task)
        self.context_tokens, self.compact_failed_at = None, None
        self._context_anchor = None
        if not mid_task:
            self._prefix = None
        return {"before": before, "usage": usage}

    async def compact(self, cancel: asyncio.Event | None = None, focus: str = "") -> dict:
        if self._busy:
            raise GearFifthError("invalid_arguments", "Wait for the active task before compacting")
        if self._broken:
            raise self._write_failure("Session log failed", "resume to recover")
        self._busy = True
        try:
            return await self._compact(cancel=cancel or asyncio.Event(), by="user", focus=focus)
        finally:
            self._busy = False

    async def set_mode(self, mode: str) -> None:
        if self._busy:
            raise GearFifthError("invalid_arguments", "Stop the active task before changing mode")
        if mode == self.mode:
            return
        if mode == "tdd":
            self._acquire_tdd()
        previous = self.mode
        try:
            self.policy.set_mode(mode)
            await self._record({"type": "mode_changed", "from": previous, "to": mode, "by": "user"})
        except Exception:
            if mode == "tdd":
                self.close()
            raise
        self.mode = mode
        self.config["mode"] = mode
        if previous == "docs":
            self.conversation.add_note(docs_passages.LEFT_DOCS, once=True)
        if mode != "tdd":
            self.close()

    def docs_destination(self) -> dict:
        """Where docs passages go: the model server's host when it is not this
        computer (else None), the provider's name and the bytes sent per question."""
        provider = self._provider_for()
        return {
            "host": docs_passages.remote_host(provider),
            "provider": provider.info().get("provider", "the model server"),
            "budget": docs_passages.budget(self._caps().get("context_window")),
        }

    async def _docs_packet(self, prompt: str, cancel: asyncio.Event) -> dict:
        """The passages for one docs question, after a refresh of changed files.

        Nothing goes to a model server elsewhere before the user agreed once for
        this folder; the terminal asks, and other clients are refused here.
        """
        tool = getattr(self.tools, "integrations", {}).get("docs")
        if tool is None:
            raise GearFifthError("unavailable", "This session has no docs tool")
        destination = self.docs_destination()
        home = Path(self.config.get("home", Path.home()))
        if destination["host"] is not None and not docs_passages.notice_accepted(
            home, self.workspace, destination["host"]
        ):
            raise GearFifthError(
                "docs_notice",
                f"Docs mode would send passages of {tool.label} to {destination['host']}; "
                "answer its notice once in the terminal (/docs in gearfifth) first",
            )
        previous = next(
            (
                event["kind"]["text"]
                for event in reversed(self.session.events)
                if event["kind"]["type"] == "user_message" and "docs" in event["kind"]
            ),
            None,
        )
        packet, note = await tool.packet(prompt, destination["budget"], previous, cancel)
        if note:
            await self._record({"type": "warning", "message": note})
        failed = (packet.get("meaning") or {}).get("error")
        if failed:
            # One plain line for each reason in a session; the packet keeps it for each question.
            await self._notice_once(
                "meaning: " + failed,
                f"Search by meaning was not used: {failed}. Keyword search answered.",
            )
        return packet

    def isolation_after_ask(self) -> dict:
        """The isolation commands run in on Ask: this computer, without a sandbox."""
        return {"kind": "host"}

    async def set_approval(self, approval: str) -> dict:
        """Switch between Ask, Auto and Sandbox mode between tasks, as the user asked.

        ``approval`` is "ask", "auto" or "sandbox". Ask and Auto run commands on this
        computer: Ask asks as the session asked before, Auto only before what the
        rules single out (policy.PolicyState.evaluate). Sandbox mode asks nothing and
        runs commands in the session's sandbox (--sandbox or the configuration's), or
        in the one that execution.sandbox_isolation names, once its self-check passes.
        A refused switch raises and changes nothing. Commands prepared from now on use
        the new isolation; running background jobs keep theirs.

        The switch is journaled as a policy_changed event with the new
        ``approval`` and ``enforcement`` and the ``previous`` ones. Returns those
        three and ``changed``, False when the session was already there.
        """
        if approval not in {"ask", "auto", "sandbox"}:
            raise GearFifthError("invalid_arguments", "Choose ask, auto or sandbox")
        if self._broken:
            raise self._write_failure("Session log failed", "resume to recover")
        if self._busy:
            raise GearFifthError(
                "busy", "Stop the active task before switching between Ask, Auto and Sandbox"
            )
        current = {
            "approval": self.policy.approval,
            "enforcement": copy.deepcopy(self.policy.enforcement),
        }
        if approval == approval_mode(current["approval"], current["enforcement"]):
            return {**current, "previous": copy.deepcopy(current), "changed": False}
        host = {"kind": "host"}
        if approval == "sandbox":
            # The approval stays as it was: in the sandbox it only says how /ask asks.
            target = {
                "approval": current["approval"],
                "enforcement": sandbox_isolation(self._sandbox or host),
            }
        elif approval == "auto":
            target = {"approval": "auto", "enforcement": host}
        else:
            ask = current["approval"] if current["approval"] != "auto" else self._ask
            target = {"approval": ask, "enforcement": host}
        validate_approval(target["approval"], target["enforcement"])
        check = getattr(self.tools, "check_isolation", None)
        use = getattr(self.tools, "use_isolation", None)
        isolate = target["enforcement"] != current["enforcement"]
        if isolate and (check is None or use is None):
            raise GearFifthError("isolation_unavailable", "these tools cannot change isolation")
        candidate = None
        # Busy keeps a task from starting while the self-check runs.
        self._busy = True
        try:
            if isolate:
                candidate = await check(target["enforcement"])
            # From here nothing can fail: the new isolation passed its self-check.
            if use is not None:
                use(target["approval"], candidate)
            self.policy.enforcement = copy.deepcopy(target["enforcement"])
            self.policy.set_approval(target["approval"])
            self.config["approval"] = target["approval"]
            self.config["enforcement"] = copy.deepcopy(target["enforcement"])
            if current["approval"] in {"always", "remember"}:
                self._ask = current["approval"]
            if target["enforcement"].get("kind") == "os":
                self._sandbox = copy.deepcopy(target["enforcement"])
            await self._record(
                {
                    "type": "policy_changed",
                    "revision": self.policy.revision,
                    "by": "user",
                    "summary": f"Switched to {MODE_NAMES[approval]}",
                    "approval": target["approval"],
                    "enforcement": target["enforcement"],
                    "previous": current,
                }
            )
        finally:
            self._busy = False
        return {**copy.deepcopy(target), "previous": copy.deepcopy(current), "changed": True}

    async def set_strict(self, strict: bool) -> bool:
        """Turn strict mode on or off between tasks; return whether it changed.

        Strict asks a destructive action twice. The switch is journaled as a
        policy_changed event with ``strict``, which a resume follows.
        """
        if self._busy:
            raise GearFifthError("busy", "Stop the active task before switching strict mode")
        strict = bool(strict)
        if strict == self.policy.strict:
            return False
        self.policy.set_strict(strict)
        self.config["strict"] = strict
        await self._record(
            {
                "type": "policy_changed",
                "revision": self.policy.revision,
                "by": "user",
                "summary": "Strict checks on" if strict else "Strict checks off",
                "strict": strict,
            }
        )
        return True

    async def set_model(self, provider, config: dict) -> None:
        """Use another model adapter from the next request on, and record the switch.

        ``config`` is the session configuration for the new model, as
        ``model_setup.choose_session_model`` returns it; model roles no longer apply.
        """
        if self._busy:
            raise GearFifthError("busy", "Stop the active task before changing the model")
        capabilities = provider.capabilities() if hasattr(provider, "capabilities") else {}
        if self.mode == "tdd" and capabilities.get("tool_calls") is False:
            raise GearFifthError(
                "invalid_arguments",
                "TDD mode needs a model that makes tool calls; switch the mode first",
            )
        await self._record(
            {
                "type": "model_changed",
                "from": self.provider.info(),
                "to": provider.info(),
                "by": "user",
            }
        )
        self.provider = provider
        self.context_tokens = self._context_anchor = self._context_model = None
        self.compact_failed_at = self._prefix = None
        self.config["model"] = copy.deepcopy(config["model"])
        self.config["model_roles"] = {}
        if config.get("api_key_env"):
            self.config["api_key_env"] = config["api_key_env"]
        else:
            self.config.pop("api_key_env", None)
        # A notice about the earlier model's limits does not describe this one.
        self._notices -= {"chat_only", "tool_markup", "text_calls"}

    async def rewind(self, cancel: asyncio.Event | None = None) -> dict:
        if self._busy or not self.conversation.marks:
            raise GearFifthError("invalid_arguments", "No idle task to rewind")
        if cancel is not None and cancel.is_set():
            raise GearFifthError("cancelled", "Rewind stopped before changing the conversation")
        self._busy = True
        try:
            return await self._rewind_to(None)
        finally:
            self._busy = False

    async def _rewind_to(self, before: int | None) -> dict:
        """Remove the latest task, or task ``before`` and every later one, from the conversation."""
        tasks = [mark["task"] for mark in self.conversation.marks]
        task = tasks[-1] if before is None else before
        if task not in tasks:
            raise GearFifthError("invalid_arguments", "That task is no longer in the conversation")
        mark = self.conversation.marks[tasks.index(task)]
        report = {"title": mark["title"], "changed_files": self.checkpoints.not_undone(task)}
        # Once journaled, complete this atomic history change even if Stop arrives.
        await self._record({"type": "conversation_rewound", "task": task})
        while self.conversation.marks and self.conversation.marks[-1]["task"] >= task:
            self.conversation.rewind()
        self.context_tokens, self.compact_failed_at, self._prefix = None, None, None
        self._context_anchor = None
        return report

    async def undo(
        self,
        cancel: asyncio.Event | None = None,
        *,
        choice: int | None = None,
        restore: str = "files",
        selected_file: str | None = None,
    ) -> dict:
        """Go back to before a task: its files, its place in the conversation, or both.

        Without ``choice`` this is the latest task whose files are not yet put back.
        ``choice`` is a number from ``undo_choices``; ``restore`` is "files",
        "conversation" or "both". See core.undo for what is covered.
        """
        if restore not in {"files", "conversation", "both"}:
            raise GearFifthError("invalid_arguments", "Restore files, conversation or both")
        if selected_file is not None and (
            not isinstance(selected_file, str)
            or not selected_file
            or choice is None
            or restore != "files"
        ):
            raise GearFifthError("invalid_arguments", "Use /undo NUMBER file PATH")
        if self._busy:
            raise GearFifthError("invalid_arguments", "Wait for the active task before undoing")
        if restore != "conversation":
            if self.mode != "build":
                raise GearFifthError(
                    "mode_forbidden", "/undo changes files and requires idle Build mode"
                )
            if (
                self.policy.enforcement.get("kind") == "os"
                and self.policy.enforcement.get("fs") == "read_only"
            ):
                raise GearFifthError(
                    "policy_denied", "This session is read-only, so /undo cannot change files"
                )
        self._busy = True
        try:
            undo = self.checkpoints.attach(self)
            return await undo.undo(
                cancel or asyncio.Event(), choice, restore, self._rewind_to, selected_file
            )
        finally:
            self._busy = False

    async def undo_choices(self) -> list[dict]:
        """The numbered undo list, newest first; read-only."""
        if self._busy:
            raise GearFifthError("invalid_arguments", "Wait for the active task before undoing")
        return await self.checkpoints.attach(self).choices()

    def team_status(self, team_id: str | None = None) -> dict:
        return self.teams.status(team_id)

    async def set_teams_enabled(self, enabled: bool) -> dict:
        if self._busy or type(enabled) is not bool:
            raise GearFifthError("invalid_arguments", "Change teams while no task is running")
        await self._record({"type": "teams_changed", "enabled": enabled})
        self.teams.options["enabled"] = enabled
        return self.team_status()

    async def _team_integration_call(self, call: dict, report: dict, cancel: asyncio.Event) -> dict:
        content = [{"type": "tool_use", **copy.deepcopy(call)}]
        await self._record(
            {"type": "assistant_message", "content": content, "stop": {"kind": "tool_use"}}
        )
        self.conversation.messages.append({"role": "assistant", "content": content})
        self._reply_folders.clear()
        result = await self._tool(call, report, cancel)
        self.conversation.messages.append({"role": "user", "content": [result]})
        return result

    async def _team_command(self, prompt: str, operation, cancel: asyncio.Event | None) -> dict:
        if self._busy or self._broken:
            raise GearFifthError(
                "invalid_arguments", "Wait for the active task or resume the session"
            )
        self.teams.require_enabled()
        await self.initialize()
        local_cancel = asyncio.Event()
        if cancel is not None and cancel.is_set():
            local_cancel.set()

        expires = asyncio.get_running_loop().time() + self.limits["max_task_duration_ms"] / 1000

        async def deadline():
            await asyncio.sleep(max(0, expires - asyncio.get_running_loop().time()))
            local_cancel.set()

        async def cancelled():
            if cancel is not None:
                await cancel.wait()
                local_cancel.set()

        watchers = [asyncio.create_task(deadline()), asyncio.create_task(cancelled())]
        report = _blank_report(self._caps().get("context_window"))
        self._busy, self._task_model_driven = True, False
        self._report, self._task_cancel = report, local_cancel
        self._declined_stop = False
        self.policy.begin_task()
        try:
            event = await self._record({"type": "user_message", "text": prompt})
            self.conversation.begin_task(event["seq"], prompt, prompt)
            result = await operation(report, local_cancel)
            report["stop"] = (
                "declined"
                if self._declined_stop
                else "cancelled"
                if local_cancel.is_set()
                else "completed"
                if result["state"] in {"ready", "integrated"}
                else "error"
            )
            report["final_text"] = (
                f"Team {result['id']}: {result['state']}. Proposed changes are unverified."
            )
            return result
        except asyncio.CancelledError:
            local_cancel.set()
            report["stop"] = "cancelled"
            raise
        except Exception as original:
            error = (
                original
                if isinstance(original, GearFifthError)
                else GearFifthError(
                    "internal", f"Team operation failed: {original}", side_effect="possible"
                )
            )
            report["stop"] = "cancelled" if error.code == "cancelled" else "error"
            report["unresolved"].append(error.message)
            if not self._broken:
                await self._record({"type": "error", "error": error.to_dict()})
            raise error from original
        finally:
            for watcher in watchers:
                watcher.cancel()
            await asyncio.gather(*watchers, return_exceptions=True)
            self._busy, self._task_model_driven = False, True
            self._report, self._task_cancel = None, None
            self._last_report = copy.deepcopy(report)
            if not self._broken:
                await self._record(
                    {
                        "type": "turn_ended",
                        "stop": report["stop"] or "error",
                        "usage": report["usage"],
                    }
                )

    async def run_team(self, tasks: list[dict], cancel: asyncio.Event | None = None) -> dict:
        self.teams.require_enabled()
        tasks = self.teams.validate_tasks(tasks)

        async def operation(report, stopped):
            call = {"id": self._claim_id(""), "name": "team", "arguments": {"tasks": tasks}}
            result = await self._team_integration_call(call, report, stopped)
            if result["is_error"]:
                raise GearFifthError("team_failed", result["output"])
            return self.teams.status(json.loads(result["output"])["id"])

        return await self._team_command(
            "Stage team: " + ", ".join(task["name"] for task in tasks), operation, cancel
        )

    async def integrate_team(self, team_id: str, cancel: asyncio.Event | None = None) -> dict:
        return await self._team_command(
            "Integrate team " + team_id,
            lambda report, stopped: self.teams.integrate(team_id, stopped, report),
            cancel,
        )

    def _memory_read_check(self, path: Path) -> None:
        action = prepared(
            {"id": "memory-validation", "name": "read", "arguments": {"path": str(path)}},
            ["read"],
            self.workspace,
            [{"path": str(path), "access": "read", "precondition": {"kind": "none"}}],
        )
        self.policy.check(action, self.tools.spec("read"))

    def memory_status(self) -> dict:
        return self.session_memory.status()

    async def set_automatic_memory(self, enabled: bool) -> dict:
        if self._busy or type(enabled) is not bool:
            raise GearFifthError(
                "invalid_arguments", "Change session memory while no task is running"
            )
        await self._record(
            {
                "type": "automatic_memory_changed",
                "enabled": enabled,
                "cleared_through": self.session_memory.cleared_through,
            }
        )
        # Explicitly enabling may index earlier observed evidence in this same
        # session. The existing log remains the only durable archive.
        options = {**self.session_memory.options, "enabled": enabled}
        self.session_memory = SessionMemory(
            self.workspace,
            self.session.id,
            self.session.events,
            options,
            check_read=self._memory_read_check,
        )
        self._memory_packet = None
        return self.memory_status()

    async def clear_automatic_memory(self) -> dict:
        if self._busy:
            raise GearFifthError(
                "invalid_arguments", "Wait for the active task before clearing memory"
            )
        await self._record(
            {
                "type": "automatic_memory_changed",
                "enabled": self.session_memory.enabled,
                "cleared_through": self.session.last_seq,
            }
        )
        self._memory_packet = None
        return self.memory_status()

    async def memory_recall(
        self,
        query: str = "",
        source_ids: list[str] | None = None,
        *,
        offset: int = 0,
        max_bytes: int | None = None,
        cancel: asyncio.Event | None = None,
        view: str = "evidence",
        cursor: str | None = None,
    ) -> dict:
        action = prepared(
            {"id": "memory-recall", "name": "session_memory", "arguments": {}},
            MEMORY_SPEC["effects"],
            self.workspace,
        )
        self.policy.check(action, MEMORY_SPEC)
        packet = await asyncio.to_thread(
            self.session_memory.recall,
            query,
            source_ids,
            offset=offset,
            max_bytes=max_bytes,
            cancel=cancel or self._task_cancel,
            view=view,
            cursor=cursor,
        )
        await self._record(
            {
                "type": "memory_recalled",
                "query": query,
                "source_ids": list(
                    dict.fromkeys(item["id"] for item in packet.get("entries", packet["evidence"]))
                ),
                "partial": packet["partial"],
            }
        )
        return packet

    async def _refresh_memory(self, query: str, task: int) -> None:
        self._memory_packet = None
        self._memory_messages = None
        if not self.session_memory.enabled or "session_memory" in self.policy.denied_tools:
            return
        messages, packet, _ = await asyncio.to_thread(
            prepare_working_set,
            self.session_memory,
            self.conversation.messages,
            self.session.events,
            query,
            task,
            self._task_cancel,
        )
        if self._task_cancel is not None and self._task_cancel.is_set():
            raise GearFifthError("cancelled", "Session recall stopped")
        self._memory_messages, self._memory_packet = messages, packet

    def context(self) -> dict:
        request = self._request()
        return {
            "context_tokens": self.context_tokens,
            "context_window": self._caps().get("context_window"),
            "messages": len(request["messages"]),
            "tools": len(request["tools"]),
            "system_bytes": len(request["system"].encode()),
            "conversation_bytes": len(json.dumps(request["messages"], ensure_ascii=False).encode()),
            "tools_bytes": len(json.dumps(request["tools"], ensure_ascii=False).encode()),
            "mode": self.mode,
        }

    def report(self) -> dict:
        return copy.deepcopy(self._last_report)

    async def project_memory_changed(self) -> None:
        text = "[Project memory was changed by the user. Previously recalled entries may be stale. Use the memory tool to search relevant saved notes again.]"
        await self._record({"type": "project_memory_changed", "message": text})
        self.conversation.add_note(text, once=True)


def render_report(report: dict) -> str:
    lines = [f"Task {report.get('stop') or 'not finished'}."]
    files = report.get("changed_files", [])
    lines.append("Changed files: " + (", ".join(files) if files else "none."))
    if not report.get("commands"):
        lines.append("Commands run: none. No checks were run.")
    else:
        lines.append("Commands run:")
        for command in report["commands"]:
            status = "FAILED, " if command["status"] != "success" else ""
            lines.append(
                f"  {command['summary']} -> {status}exit {command.get('exit_code', 'unknown')}"
            )
    if report.get("plan"):
        lines.append(
            f"Plan: {sum(step['status'] == 'done' for step in report['plan'])} of {len(report['plan'])} steps done."
        )
    if report.get("unresolved"):
        lines.append("Unresolved: " + "; ".join(report["unresolved"]))
    usage = report.get("usage", {})
    lines.append(
        f"Model calls: {report.get('model_calls', 0)}. Tokens read: {usage.get('input_tokens', 'unknown')}, written: {usage.get('output_tokens', 'unknown')}."
    )
    embedding = report.get("embedding")
    if embedding:
        lines.append(docs_passages.embedding_line(embedding))
    coverage = usage.get("coverage")
    if coverage:
        lines.append(f"Provider attempts: {coverage['attempts']}.")
        if coverage["incomplete_attempts"]:
            lines.append(
                f"Usage incomplete: {coverage['incomplete_attempts']} attempt(s) failed, stopped, or lacked token counts; displayed counts are partial."
            )
    return "\n".join(lines)
