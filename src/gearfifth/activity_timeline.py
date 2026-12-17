"""The Activity panel's chronological record of observable actions in one task."""

from __future__ import annotations

import json
import re
import shlex
from dataclasses import dataclass, replace
from operator import attrgetter
from urllib.parse import quote, urlsplit

from .command_lines import public_name
from .runner_reports import valid_counts
from .step_words import step_sentence, step_subject

_PERMISSION_NOTES = {
    "auto": "Permission · Auto",
    "sandbox": "Permission · Sandbox",
    "session": "Permission · Reused session approval",
    "approved_once": "Permission · Approved once",
    "approved_session": "Permission · Approved for this session",
    "trusted_tools": "Permission · Trusted MCP tools",
    "command_rules.allow": "Allowed by command rule",
    "command_rules.ask": "Approved once as required by command rule",
}


def _start_details(event: dict) -> tuple[str, ...]:
    directory = _word(event.get("working_directory"))
    details = ()
    if (
        event.get("tool") in ("shell", "background", "tdd_change_check")
        and 0 < len(directory) <= 1024
        and directory.isprintable()
        and not any(part in ("", ".", "..") for part in directory.split("/"))
    ):
        details = (f"Directory · {directory}",)
    permission = _PERMISSION_NOTES.get(_word(event.get("permission_source")))
    return (*details, permission) if permission else details


def _test_details(record: dict, code) -> tuple[str, ...]:
    counts = record.get("test_counts")
    if (
        record.get("truncated")
        or _error_code(record.get("error")) in ("timeout", "cancelled")
        or not valid_counts(counts, code)
    ):
        return ()
    return tuple(f"{name.title()} · {counts[name]}" for name in ("passed", "failed", "skipped"))


def _rejection_detail(error, code):
    # Show only known policy outcomes. Raw error text can contain private arguments.
    if code == "policy_denied":
        message = _word(_dict(error).get("message"))
        if message == "Blocked by command_rules.deny":
            return ("Blocked by command rule",)
        if message.startswith("command_rules.ask requires approval"):
            return ("Command rule required approval, but prompts were disabled",)
        if message == "Approval required but --deny-unapproved is active":
            return ("Blocked by --deny-unapproved",)
    return (code,) if code else ()


@dataclass(frozen=True, slots=True)
class TimelinePhase:
    """A public lifecycle boundary, at its observed time, without the event payload."""

    label: str
    at_ms: int  # since the task started
    seq: int | None  # absent for an unsaved stream notification or a job-store timestamp


@dataclass(frozen=True, slots=True)
class TimelineStep:
    key: str  # stable through request, execution and result, and across journal replay
    at_ms: int  # since the task started
    kind: str  # think, read, edit, run, you
    text: str
    seq: int | None  # source for the displayed observation, if it was saved
    step_ids: tuple[str, ...] = ()  # associated tool call IDs
    right: str = ""
    mark: str = ""
    running: bool = False
    detail: tuple[str, ...] = ()
    result_seq: int | None = None  # only an inspectable, saved tool or helper result
    phases: tuple[TimelinePhase, ...] = ()
    operation: _Tool | None = None  # public tool name and target, including before execution
    parent_call_id: str | None = None  # parent task-tool call for an individual subagent action
    job_id: str | None = None  # only the process independently observed in the job store
    job_launch_seq: int | None = None  # successful tool receipt, distinct from the process outcome


def _dict(value) -> dict:
    return value if isinstance(value, dict) else {}


def _word(value) -> str:
    return value if isinstance(value, str) else ""


def _source(seq) -> int | None:
    return seq if type(seq) is int and seq > 0 else None


def _error_code(error) -> str:
    value = _word(_dict(error).get("code"))
    return value if re.fullmatch(r"[a-z][a-z0-9_]{0,63}", value) else ""


def validation_reason(code) -> str:
    """The known cause of a failed tool input check, without its freeform message."""
    return code.replace("_", " ") if code in ("path_not_found", "invalid_arguments") else ""


def _duration(ms: int) -> str:
    from .activity import took

    if ms < 0:
        return ""
    if ms < 1000:
        return f"{ms} ms" if ms else "<1 ms"
    return took(ms)


def _waited(ms: int) -> tuple[str, ...]:
    duration = _duration(ms)
    return (f"Waited {duration}",) if duration else ()


_SCRIPT_SUFFIXES = {
    "python": (".py", ".pyw", ".pyz"),
    "node": (".js", ".mjs", ".cjs", ".ts"),
    "ruby": (".rb",),
    "perl": (".pl",),
    "sh": (".sh",),
    "bash": (".sh", ".bash"),
    "zsh": (".sh", ".zsh"),
}


def _command_part(command: str, *, script=False) -> str:
    """The command's public name, or with ``script`` its literal relative interpreter script."""
    if not script:
        return public_name(command)
    words = shlex.shlex(command, posix=True, punctuation_chars=True)
    words.whitespace_split = True
    name = ""
    try:
        for word in words:
            if re.match(r"[A-Za-z_]\w*(?:\[[^]]*\])?\+?=", word):
                continue
            base = word.rsplit("/", 1)[-1]
            if re.fullmatch(r"[\w.+@-]+", base):
                name = base
            break
        if name:
            family = "python" if re.fullmatch(r"python(?:[23](?:\.\d+)*)?", name) else name
            if family in _SCRIPT_SUFFIXES:
                target = next(words, "")
                while family == "python" and re.fullmatch(r"-[BEIOPqSsuv]+", target):
                    target = next(words, "")
                if target == "--":
                    target = next(words, "")
                # Exclude inline code, flags, shell expansions, absolute/parent paths,
                # dot-folders, URLs and all arguments after the script.
                if (
                    len(target) <= 180
                    and target.endswith(_SCRIPT_SUFFIXES[family])
                    and re.fullmatch(r"(?:\./)?(?:[\w][\w. -]*/)*[\w][\w. -]*", target, re.ASCII)
                ):
                    return target
    except ValueError:
        pass
    return ""


def _usage_detail(usage, *, coverage=False) -> tuple[str, ...]:
    usage = _dict(usage)
    lines = [
        f"{usage[key]:,} {word} tokens"
        for key, word in (("input_tokens", "input"), ("output_tokens", "output"))
        if type(usage.get(key)) is int and usage[key] >= 0
    ]
    counts = _dict(usage.get("coverage"))
    attempts = counts.get("attempts")
    if coverage and type(attempts) is int and attempts >= 0:
        incomplete = counts.get("incomplete_attempts")
        if type(incomplete) is int and 0 < incomplete <= attempts:
            lines.append("Token counts are partial" if lines else "Total token usage unknown")
        lines.append(f"{attempts:,} provider attempt" + ("" if attempts == 1 else "s"))
    return tuple(lines)


def _legacy_helper_step(summary: str) -> str:
    # Older sessions saved just the tool summaries. A search or arbitrary message
    # can contain a whole prompt. Keep the identifiable action, file, or executable.
    action, _, target = summary.splitlines()[0].strip().partition(" ")
    if action in {"Read", "List", "Edit", "Write"} and target:
        return f"{action} {target}"
    if action == "Run:":
        program = _command_part(target)
        return "Ran " + program if program else "Ran a command"
    if action in {"Find", "Glob", "Grep", "Search"}:
        return "Searched files"
    return "Reported a tool step"


_TOOL_NOUNS = {
    "read": ("file read", "file reads"),
    "write": ("file write", "file writes"),
    "edit": ("edit", "edits"),
    "list": ("directory listing", "directory listings"),
    "grep": ("text search", "text searches"),
    "glob": ("file search", "file searches"),
    "shell": ("command", "commands"),
    "background": ("background command", "background commands"),
    "update_plan": ("plan update", "plan updates"),
    "web_fetch": ("page fetch", "page fetches"),
    "web_search": ("web search", "web searches"),
    "task": ("subagent", "subagents"),
}


def tool_nouns(name: str) -> tuple[str, str]:
    if name in _TOOL_NOUNS:
        return _TOOL_NOUNS[name]
    label = re.sub("_+", " ", name) if re.fullmatch(r"[\w.-]{1,128}", name) else "tool"
    return label + " call", label + " calls"


@dataclass(frozen=True, slots=True)
class _Tool:
    name: str
    kind: str
    subject: str

    @classmethod
    def describe(cls, call, step=None, tool="", effects=()):
        from .activity import EDIT_TOOLS, INTERNAL_TOOLS, READ_TOOLS

        name = tool or _word(call.get("name"))
        args = _dict(call.get("arguments")) or _dict(call.get("input"))
        if step is not None:
            name, args = step.tool, step.arguments
            kind = step.kind
            path = step.path or _word(args.get("path"))
        else:
            if name in READ_TOOLS:
                kind = "read"
            elif name in EDIT_TOOLS or "write" in effects:
                kind = "edit"
            elif name in INTERNAL_TOOLS:
                kind = "think"
            else:
                kind = "run"
            path = _word(args.get("path"))
        if name in {"shell", "background"}:
            subject = _command_part(_word(args.get("command")) or (step.command if step else ""))
        elif name in {"grep", "glob", "web_search", "docs"}:
            subject = _word(args.get("path"))  # Search terms can repeat the person's whole message.
        elif name == "web_fetch":
            try:
                subject = urlsplit(_word(args.get("url"))).hostname or ""
            except ValueError:
                subject = ""
        elif name == "task":
            # A helper's prompt and description belong to the conversation.
            profile = _word(args.get("profile"))
            subject = profile if re.fullmatch(r"[\w.-]{1,64}", profile) else ""
        else:
            subject = step_subject(name, args, path) if name else ""
        return cls(name, kind, subject)

    def result_label(self, *, confirmed: bool) -> str:
        # A failed or interrupted write establishes neither a change nor its absence.
        if not confirmed and self.name in {"edit", "write"}:
            return self.name.capitalize() + (f" {self.subject}" if self.subject else "")
        return self.label("finished")

    def label(self, phase: str) -> str:
        if self.name in {"shell", "background"}:
            kind = "Background launch" if self.name == "background" else "Command"
            program = self.subject
            if phase == "finished":
                if self.name == "background":
                    return kind + (f" · {program}" if program else "")
                return f"Ran {program}" if program else "Command finished"
            return f"{kind} {phase}" + (f" · {program}" if program else "")
        if phase in {"queued", "proposed"}:
            verb = phase.capitalize()
            if self.name in {"read", "write", "edit", "list"} and self.subject:
                target = self.subject.rstrip("/").rsplit("/", 1)[-1] or self.subject
                return f"{verb} {self.name} · {target}"
            return f"{verb} {self.name or 'tool'} call"
        if phase == "skipped":
            text = "Did not run " + (self.name or "tool")
            return text + (f" · {self.subject}" if self.subject else "")
        if self.name in {"grep", "glob", "web_search", "docs", "task"}:
            wording = {
                "grep": ("Searching files", "Searched files"),
                "glob": ("Finding files", "Listed matching files"),
                "web_search": ("Searching the web", "Searched the web"),
                "docs": ("Searching documents", "Searched documents"),
                "task": ("Running subagent", "Ran subagent"),
            }
            text = wording[self.name][phase == "finished"]
            return text + (f" · {self.subject}" if self.subject and self.subject != "." else "")
        return step_sentence(self.name, self.subject, running=phase == "started")


def _result(result: dict) -> tuple[str, str, tuple[str, ...]]:
    """Outcome, short status and detail. A nonzero exit is a failure even on a successful dispatch."""
    error = _dict(result.get("error"))
    code = result.get("exit_code")
    exit_code = type(code) is int
    detail = (f"Exit code {code}",) if exit_code else ()
    if error.get("code") == "cancelled":
        return "stopped", "stopped", detail
    if error.get("code") == "timeout":
        return "failed", "timed out", detail
    if result.get("status") == "failed" or error or (exit_code and code != 0):
        return "failed", f"exit {code}" if exit_code and code else "failed", detail
    if result.get("status") == "success":
        return "passed" if exit_code else "", "", detail
    return "", "outcome unknown", detail


def launched_job_id(result: dict) -> str | None:
    """A successful background tool receipt names the process the job store can control."""
    raw = _word(result.get("output"))
    if result.get("status") != "success" or _result(result)[0] or not 0 < len(raw) <= 8192:
        return None
    try:
        job_id = _word(_dict(json.loads(raw)).get("id"))
    except (ValueError, RecursionError):
        return None
    return job_id if re.fullmatch(r"job-[A-Za-z0-9_-]{12}", job_id) else None


def _helper_times(value, task_start: int) -> tuple[int, int | None, int] | None:
    """The child's observed queue, optional execution, and end, relative to its task."""
    value = _dict(value)
    queued, ended = value.get("queued_ms"), value.get("ended_ms")
    if type(queued) is not int or type(ended) is not int or not task_start <= queued <= ended:
        return None
    started = value.get("started_ms")
    if "started_ms" in value and (type(started) is not int or not queued <= started <= ended):
        return None
    return (
        queued - task_start,
        started - task_start if started is not None else None,
        ended - task_start,
    )


class TaskTimeline:
    """Keep finished rows compact and immutable and replace open rows by identity."""

    def __init__(self, task_seq: int, started: int):
        from .activity_timeline_models import ModelRequests

        self.task_seq = task_seq
        self.prefix = f"task:{task_seq}:"
        self.started = started
        self.last_recorded_ms = started
        self.task_clock_recorded = True
        self.unclocked: set[int] = set()  # envelope-based boundaries lacking a usable clock
        self.rows: dict[str, TimelineStep] = {}
        self.tool_calls = 0
        # Only the Steps view needs prompt previews. Keep the underlying
        # timeline's public event labels free of message contents.
        self._prompt_titles: dict[str, str] = {}
        self._prompt_text: dict[str, str] = {}
        self._followups: tuple[tuple[int, str], ...] = ()
        self._cached: tuple[TimelineStep, ...] | None = ()
        self._tools: dict[str, _Tool] = {}  # only queued/running calls
        self._call_rows: dict[str, str] = {}  # most recent use of each provider's call ID
        self._reused_ids: dict[
            str, list[tuple[int, str]]
        ] = {}  # populated only for legacy collisions
        # Uncertain outcomes on resume identify the exact start record.
        self._starts: dict[int, str] = {}
        # Track can encounter repeated provider call IDs. Each input failure's
        # receipt keeps its own safe caption and cause, even after a later call.
        self.failed_rejections: dict[int, TimelineStep] = {}
        self._helper_details: set[str] = set()
        self._legacy_children: set[str] = set()  # saved results with an event key and no timing
        self._open_children: dict[str, str] = {}  # child row key to parent call ID
        self._jobs: dict[str, tuple[str, str]] = {}  # job ID to launch row and safe relative script
        self.models = ModelRequests(self)
        self._team_states: dict[str, tuple[str, str]] = {}

    def snapshot(self) -> tuple[TimelineStep, ...]:
        if self._cached is None:
            # Event timestamps may coincide. Dict insertion order preserves journal order
            # among them, including when a queued tool takes its position at execution.
            self._cached = tuple(sorted(self.rows.values(), key=attrgetter("at_ms")))
            if self._prompt_titles:
                self._followups = tuple(
                    (index, self._prompt_titles[row.key])
                    for index, row in enumerate(self._cached)
                    if row.key in self._prompt_titles
                )
        return self._cached

    def prompt_text(self, key: str) -> str | None:
        """Only a user instruction from this timeline is available to the reader."""
        return self._prompt_text.get(key)

    def followups(self) -> tuple[tuple[int, str], ...]:
        """Row offsets in the same snapshot, including equal-time instructions in journal order."""
        self.snapshot()
        return self._followups

    def _put(
        self,
        key,
        at,
        seq,
        kind,
        text,
        *,
        move=False,
        phase="",
        phase_at=None,
        phases=None,
        operation=None,
        **status,
    ):
        previous = self.rows.get(key)
        if previous is None and (key.startswith("call:") or status.get("parent_call_id")):
            # Proposals, starts and results are the same operation. A subagent's
            # individual tool calls count independently of the outer task tool.
            self.tool_calls += 1
        if phases is None:
            phases = previous.phases if previous else ()
        if phase:
            phases = self._phases(phases, phase, at if phase_at is None else phase_at, seq)
        if move:
            self.rows.pop(key, None)
        self.rows[key] = TimelineStep(
            self.prefix + key,
            at,
            kind,
            text,
            _source(seq),
            phases=phases,
            operation=operation or (previous.operation if previous else None),
            **status,
        )
        self._cached = None

    @staticmethod
    def _phases(phases, label, at, seq):
        moment = TimelinePhase(label, at, _source(seq))
        if not phases or phases[-1].at_ms <= at:
            return (*phases, moment)
        # A stored result or a job-store snapshot can reach the display before an
        # earlier boundary. Keep the times that the producer actually recorded.
        return tuple(sorted((*phases, moment), key=attrgetter("at_ms")))

    def _call_key(self, call_id, seq, *, beginning=False):
        key = self._call_rows.get(call_id, f"call:{call_id}")
        attempts = self._reused_ids.get(call_id)
        if attempts and _source(seq) and seq < attempts[-1][0]:
            return next(key for start, key in reversed(attempts) if start <= seq)
        previous = self.rows.get(key)
        if (
            beginning
            and previous is not None
            and not previous.running
            and previous.seq is not None
            and seq > previous.seq
        ):
            # Modern sessions allocate distinct IDs. Imported sessions can reuse an
            # ID after a completed attempt: both attempts must remain inspectable.
            attempts = self._reused_ids.setdefault(call_id, [(0, key)])
            key = f"call:{call_id}@{seq}"
            attempts.append((seq, key))
        self._call_rows[call_id] = key
        return key

    def _note_phase(self, key, label, at, seq, *, once=False):
        row = self.rows.get(key)
        if row is None:
            return False
        if not once or not any(p.label == label for p in row.phases):
            self.rows[key] = replace(row, phases=self._phases(row.phases, label, at, seq))
            self._cached = None
        return True

    def close_open(self, *, stopped=False) -> None:
        """An interrupted journal may end with no tool result or approval answer."""
        for key, row in self.rows.items():
            if not row.running or key.startswith("job:"):
                continue
            if row.parent_call_id:
                self._close_child(key, row, stopped=stopped)
                continue
            right = "closed" if row.kind == "you" else "outcome unknown"
            text = row.text
            if key.startswith("call:") and row.right == "running":
                tool = self._tools[key]
                if tool.name in {"shell", "background"}:
                    text = tool.label("started")
                else:
                    text = f"Started {tool.name}" + (f" · {tool.subject}" if tool.subject else "")
            elif key.startswith("model:"):
                text = "Response interrupted"
            self.rows[key] = replace(
                row, text=text, running=False, right=right, mark="stopped" if stopped else ""
            )
            self._cached = None
        self._tools.clear()

    def observe(self, name, event, ts, seq, task, calls, *, clock_recorded=True):
        if not clock_recorded or ts < self.started:
            if name in {"user_message", "turn_ended"}:
                self.task_clock_recorded = False
            elif seq > 0 and name in {
                "tool_started",
                "tool_finished",
                "approval_requested",
                "approval_resolved",
                "approval_closed",
            }:
                self.unclocked.add(seq)
        if name == "helper_tool_progress":
            self._helper_tool(event)
            return
        if name == "session_resumed" and event.get("stopped_task") == task.seq:
            self.close_open()
            self._put(
                f"event:{seq}",
                self.last_recorded_ms - self.started,
                seq,
                "think",
                "Task interrupted",
                mark="stopped",
                detail=("Task duration ends at its last recorded activity.",),
                phase="Interruption found on resume",
                phase_at=max(0, ts - self.started),
            )
            return
        if (
            clock_recorded
            and seq > 0
            and name
            not in {
                "assistant_delta",
                "tool_output_delta",
                "helper_activity",
                "model_retry",
                "model_request_started",
            }
        ):
            self.last_recorded_ms = max(self.last_recorded_ms, ts)
        at = max(0, ts - self.started)
        key = f"event:{seq}"
        self.models.before(name)
        if name == "user_message":
            from .providers.common import redact_records

            self._prompt_text[self.prefix + key] = redact_records(_word(event.get("text")))
            self._put(key, at, seq, "you", "Task started")
        elif name in self.models.events:
            proposed = self.models.observe(name, event, at, seq)
            if proposed:
                self._proposals(proposed, at, seq)
        elif name in {"tool_call_requested", "tool_started", "tool_finished", "tool_call_rejected"}:
            job = self._tool(name, event, at, seq, task, calls)
            if self._open_children and name in {"tool_finished", "tool_call_rejected"}:
                parent = _word(event.get("call_id")) or _word(
                    _dict(event.get("result")).get("call_id")
                )
                self._close_children(parent, at, seq)
            return job
        elif name == "tool_output_delta" and event.get("chunk"):
            call_id = _word(event.get("call_id"))
            key = self._call_rows.get(call_id)
            row = self.rows.get(key)
            if row and row.running:
                self._note_phase(key, "First output", at, None, once=True)
        elif name in {"approval_requested", "approval_resolved", "approval_closed"}:
            self._approval(name, event, at, seq, task)
        elif name == "plan_updated" and isinstance(event.get("steps"), list):
            call_id = _word(event.get("call_id"))
            plan_key = self._call_key(call_id, seq) if call_id else key
            previous = self.rows.get(plan_key)
            result_seq = previous.result_seq if previous else None
            self._put(
                plan_key,
                at,
                seq,
                "think",
                "Updated plan",
                operation=_Tool("update_plan", "think", ""),
                move=True,
                step_ids=(call_id,) if call_id else (),
                right=f"{sum(item.status == 'done' for item in task.plan)}/{len(task.plan)} done",
                detail=tuple(item.text for item in task.plan),
                result_seq=result_seq,
                phase="Plan updated",
            )
            if result_seq:
                self.rows[plan_key] = replace(self.rows[plan_key], seq=result_seq)
            self._tools.pop(plan_key, None)
        elif name == "helper_tool_finished":
            self._helper_tool(event, at, seq)
        elif name == "helper_activity":
            self._helper_activity(event, key, at)
        elif name == "helper_finished":
            parent = _word(event.get("call_id"))
            self._close_children(parent, at, seq)
            steps = event.get("steps")
            count = event.get("requests")
            right = (
                f"{count} request" + ("" if count == 1 else "s")
                if type(count) is int and count >= 0
                else ""
            )
            self._helper_return(parent, event, key, at, seq, right)
            if parent not in self._helper_details and isinstance(steps, list):
                # Older journals only have the helper's list at the moment it returned.
                for index, step in enumerate(steps):
                    if isinstance(step, str) and step.strip():
                        self._put(
                            f"{key}:{index}",
                            at,
                            seq,
                            "run",
                            "Subagent · " + _legacy_helper_step(step),
                            parent_call_id=parent or None,
                            step_ids=(parent,) if parent else (),
                            detail=("Reported when the subagent finished",),
                        )
        elif name in {"hook_started", "hook_finished"}:
            self._hook(name, event, at, seq)
        elif name == "result_shortened":
            call_id = _word(event.get("call_id"))
            if not self._note_phase(
                self._call_rows.get(call_id), "Shortened result for model", at, seq
            ):
                self._put(
                    key,
                    at,
                    seq,
                    "think",
                    "Shortened tool result",
                    step_ids=(call_id,) if call_id else (),
                )
        elif name == "team_updated":
            from .protocol import TEAM_STATES

            state = _word(event.get("state"))
            team = _word(event.get("team_id"))
            detail = (f"Team {team}",) if re.fullmatch(r"[0-9a-f]{24}", team) else ()
            previous = self._team_states.get(team) if detail else None
            if previous and previous[0] == state:
                self._note_phase(previous[1], "Team update recorded", at, seq)
                return
            if detail:
                self._team_states[team] = (state, key)
            mark = (
                "failed"
                if state in {"failed", "conflicted"}
                else "stopped"
                if state == "cancelled"
                else ""
            )
            self._put(
                key,
                at,
                seq,
                "run",
                "Team update",
                right=state if state in TEAM_STATES else "",
                mark=mark,
                detail=detail,
                phase="Team state recorded",
            )
        elif name == "turn_ended":
            from .activity import FAILED_STOPS, _stopped

            stop = _word(event.get("stop")) or "completed"
            self.models.finish_outstanding(event, seq)
            self.close_open(stopped=stop == "cancelled")
            mark = "failed" if stop in FAILED_STOPS else "" if stop == "completed" else "stopped"
            text = "Task completed" if stop == "completed" else _stopped(stop)
            self._put(
                key,
                at,
                seq,
                "think",
                text,
                mark=mark,
                detail=_usage_detail(event.get("usage"), coverage=True),
            )
        elif name in _ACTIONS:
            if (
                name == "user_steering"
                and event.get("by") == "user"
                and "team" not in event
                and event.get("task") == self.task_seq
                and _source(seq)
            ):
                from .providers.common import redact_records

                message = redact_records(_word(event.get("text")))
                title = next((line.strip() for line in message.splitlines() if line.strip()), "")
                if title:
                    self._prompt_titles[self.prefix + key] = title[:120]
                    self._prompt_text[self.prefix + key] = message
            kind, text = _ACTIONS[name]
            call_id = _word(event.get("call_id"))
            right, mark, detail = _action_details(name, event)
            self._put(
                key,
                at,
                seq,
                kind,
                text,
                step_ids=(call_id,) if call_id else (),
                right=right,
                mark=mark,
                detail=detail,
            )

    def _helper_tool(self, event, at=None, seq=None):
        call, result = _dict(event.get("call")), _dict(event.get("result"))
        parent = _word(event.get("parent_call_id"))
        child = _word(event.get("call_id")) or _word(call.get("id")) or _word(result.get("call_id"))
        if at is None and (not parent or not child):
            return
        key = f"helper:{quote(parent, safe='')}:{quote(child, safe='')}"
        previous = self.rows.get(key)
        if at is None:
            self._helper_progress(event, parent, child, key, previous)
            return

        self._helper_details.add(parent)
        self._open_children.pop(key, None)
        tool = _Tool.describe(call)
        mark, right, detail = _result(result)
        phase = {"failed": "Failed", "stopped": "Stopped"}.get(
            mark, "Finished" if result.get("status") == "success" else "Result recorded"
        )
        skipped = False
        activity = _dict(event.get("activity"))
        timing = _helper_times(activity, self.started)
        phases = previous.phases if previous else ()
        if timing:
            if previous and previous.result_seq and previous.result_seq != _source(seq):
                key = f"{key}@{seq}"
            queued, started, ended = timing
            source = _source(seq)
            phases = (TimelinePhase("Queued", queued, source),)
            if started is not None:
                phases += (TimelinePhase("Started", started, source),)
                duration = _duration(ended - started)
                detail = (f"Took {duration}", *detail)
                right = right or duration
            if activity.get("cancelled") is True or mark == "stopped":
                phase, mark, right = "Stopped", "stopped", "stopped"
                skipped = started is None
            elif started is None and mark == "failed":
                phase, mark, right = "Rejected", "refused", "not run"
                skipped = True
            phases += (TimelinePhase(phase, ended, source),)
            at = started if started is not None else queued
        elif previous:
            # Live progress can coexist with a result from an older writer.
            phases = self._phases(phases, phase, at, seq)
            at = previous.at_ms
        else:
            self._legacy_children.add(key)
            key = f"event:{seq}"
        text = (
            tool.label("skipped") if skipped else tool.result_label(confirmed=phase == "Finished")
        )
        self._put(
            key,
            at,
            seq,
            tool.kind,
            "Subagent · " + text,
            move=timing is not None,
            operation=tool,
            mark=mark,
            right=right,
            detail=detail,
            parent_call_id=parent or None,
            step_ids=(child,) if child else (),
            result_seq=_source(seq),
            phases=phases,
        )

    def _helper_progress(self, event, parent, child, key, previous):
        from .agent_profiles import READ_TOOLS

        name, phase, ts = _word(event.get("tool")), event.get("phase"), event.get("at_ms")
        if (
            phase not in ("queued", "started")
            or type(ts) is not int
            or ts < self.started
            or not re.fullmatch(r"[\w.-]{1,128}", name)
            or key in self._legacy_children
            or previous is not None
            and not previous.running
        ):
            return
        parent_row = self.rows.get(self._call_rows.get(parent))
        if parent_row is not None and (
            not parent_row.running
            or parent_row.phases
            and parent_row.phases[-1].label.startswith("Subagent returned")
        ):
            return
        times = {p.label: p.at_ms for p in previous.phases} if previous else {}
        label = phase.capitalize()
        if label in times:
            return
        times[label] = ts - self.started
        if "Queued" in times and "Started" in times and times["Queued"] > times["Started"]:
            return
        phases = tuple(
            TimelinePhase(p, times[p], None) for p in ("Queued", "Started") if p in times
        )
        args = {"path": _word(event.get("path"))} if name in READ_TOOLS else {}
        tool = _Tool.describe({"name": name, "arguments": args})
        if not tool.subject and previous and previous.operation and previous.operation.name == name:
            tool = previous.operation
        running = "Started" in times
        self._open_children[key] = parent
        self._put(
            key,
            phases[-1].at_ms,
            None,
            tool.kind,
            "Subagent · " + tool.label("started" if running else "queued"),
            operation=tool,
            parent_call_id=parent,
            step_ids=(child,),
            running=True,
            right="running" if running else "queued",
            phases=phases,
        )

    def _close_children(self, parent, at, seq):
        for child, owner in tuple(self._open_children.items()):
            if owner == parent:
                self._close_child(child, self.rows[child], at=at, seq=seq)

    def _close_child(self, key, row, *, stopped=False, at=None, seq=None):
        self._open_children.pop(key, None)
        text, phases = row.text, row.phases
        if row.operation and row.right == "running":
            tool = row.operation
            text = f"Subagent · Started {tool.name}" + (
                f" · {tool.subject}" if tool.subject else ""
            )
        if at is not None:
            phases = self._phases(phases, "Subagent returned without a tool result", at, seq)
        self.rows[key] = replace(
            row,
            text=text,
            right="outcome unknown",
            mark="stopped" if stopped else "",
            running=False,
            phases=phases,
        )
        self._cached = None

    def _helper_return(self, parent, event, key, at, seq, right):
        parent_key = self._call_key(parent, seq) if parent else None
        row = self.rows.get(parent_key)
        label = "Subagent returned" + (f" · {right}" if right else "")
        saved = _dict(event.get("activity")).get("request_preparations_ms")
        preparations = {
            f"Preparing model request {number}": TimelinePhase(
                f"Preparing model request {number}", when - self.started, _source(seq)
            )
            for number, when in enumerate(saved if isinstance(saved, list) else (), 1)
            if type(when) is int and self.started <= when <= self.started + at
        }
        phases = row.phases if row else ()
        if preparations:
            # A new receipt confirms the transient phases' times and gives them
            # a durable source. Keep independently observed or legacy phases.
            phases = [p for p in phases if p.label not in preparations]
            phases = tuple(sorted((*phases, *preparations.values()), key=attrgetter("at_ms")))
            if row and any(not p.label.startswith("Preparing model request ") for p in phases):
                self.rows[parent_key] = replace(row, phases=phases)
            else:
                # A partial journal can contain the helper receipt before its
                # outer tool start/result. Its own observations suffice here.
                self._put(
                    parent_key or key,
                    at,
                    seq,
                    "run",
                    "Subagent returned",
                    move=True,
                    right=right,
                    step_ids=(parent,) if parent else (),
                    phases=phases,
                    phase=label,
                    operation=_Tool("task", "run", ""),
                )
                self._tools.pop(parent_key, None)
                return
        if not self._note_phase(parent_key, label, at, seq) and not event.get("steps"):
            self._put(
                key,
                at,
                seq,
                "run",
                "Subagent returned",
                right=right,
                step_ids=(parent,) if parent else (),
            )

    def _helper_activity(self, event, key, at):
        parent = _word(event.get("parent_call_id"))
        if parent and _word(event.get("child_call_id")):
            # The typed child progress and receipt already identify this action.
            return
        if parent and ("request_number" in event or "prepared_ms" in event):
            number, when = _source(event.get("request_number")), event.get("prepared_ms")
            if number is None or type(when) is not int or when < self.started:
                return
            parent_key = self._call_key(parent, None)
            row = self.rows.get(parent_key)
            label = f"Preparing model request {number}"
            if row is None:
                tool = _Tool("task", "run", "")
                self._tools[parent_key] = tool
                self._put(
                    parent_key,
                    when - self.started,
                    None,
                    tool.kind,
                    tool.label("started"),
                    operation=tool,
                    step_ids=(parent,),
                    right="running",
                    running=True,
                    phase=label,
                )
            elif row.running and not any(
                p.label.startswith("Subagent returned") for p in row.phases
            ):
                self._note_phase(parent_key, label, when - self.started, None, once=True)
            return
        # Legacy notices have only text, possibly the entire private prompt.
        # Team notices name a worker; other activity can be attributed only
        # when exactly one helper is in flight.
        text = _word(event.get("text"))
        if not text.strip():
            return
        team = re.fullmatch(
            r"Team ([A-Za-z0-9_-]{1,32}): (working in a private copy|Yes, for this session|Yes|No|not run(?: \(.*\))?)",
            text,
            re.DOTALL,
        )
        if team:
            worker, notice = team.groups()
            if notice == "working in a private copy":
                self._put(key, at, None, "run", f"Worker started · {worker}")
            else:
                answer = {
                    "Yes": "approved",
                    "Yes, for this session": "approved for session",
                    "No": "declined",
                }.get(notice, "not run")
                self._put(key, at, None, "you", f"Worker approval · {worker}", right=answer)
            return
        helpers = [key for key, tool in self._tools.items() if tool.name == "task"]
        if len(helpers) == 1:
            self._note_phase(helpers[0], "Subagent activity", at, None)
        else:
            self._put(key, at, None, "run", "Subagent activity")

    def _proposals(self, calls, at, seq):
        for call in calls:
            call_id = _word(call.get("id"))
            if not call_id:
                continue
            key = self._call_key(call_id, seq, beginning=True)
            tool = _Tool.describe(call)
            previous = self.rows.get(key)
            if previous and previous.seq and _source(seq) and seq < previous.seq:
                self._note_phase(key, "Proposed", at, seq)
                continue
            self._tools[key] = tool
            self._put(
                key,
                at,
                seq,
                tool.kind,
                tool.label("proposed"),
                operation=tool,
                step_ids=(call_id,),
                running=True,
                right="proposed",
                phase="Proposed",
            )

    def _tool(self, name, event, at, seq, task, calls):
        from .activity import counts

        request, result = _dict(event.get("call")), _dict(event.get("result"))
        call_id = (
            _word(request.get("id")) or _word(event.get("call_id")) or _word(result.get("call_id"))
        )
        if not call_id:
            return
        key = self._call_key(
            call_id, seq, beginning=name in {"tool_call_requested", "tool_started"}
        )
        ids = (call_id,)
        previous = self.rows.get(key)
        step = task.steps.get(call_id)
        start_details = _start_details(event) if name == "tool_started" else ()
        call = request or calls.get(call_id, {})
        if name == "tool_call_requested":
            tool = _Tool.describe(call)
        elif name == "tool_started" or key not in self._tools:
            tool = _Tool.describe(call, step, _word(event.get("tool")), event.get("effects") or ())
        else:
            tool = self._tools[key]
        if name == "tool_started" and _source(seq):
            self._starts[seq] = key
        if (
            previous
            and previous.seq
            and _source(seq)
            and seq < previous.seq
            and name in {"tool_call_requested", "tool_started"}
        ):
            phase = "Started" if name == "tool_started" else "Queued"
            right, detail = previous.right, previous.detail
            if start_details:
                detail = (*detail, *(note for note in start_details if note not in detail))
            if (
                name == "tool_started"
                and previous.result_seq
                and not any(p.label == "Started" for p in previous.phases)
            ):
                finish = next((p for p in previous.phases if p.seq == previous.result_seq), None)
                if finish:
                    duration = _duration(finish.at_ms - at)
                    if duration:
                        right, detail = right or duration, (f"Took {duration}", *detail)
            operation, text = previous.operation, previous.text
            if previous.result_seq and (
                not operation
                or not operation.name
                or (operation.name == tool.name and not operation.subject and tool.subject)
            ):
                # The result can arrive before the request that names the file.
                operation = tool
                confirmed = any(
                    p.seq == previous.result_seq and p.label == "Finished" for p in previous.phases
                )
                text = tool.result_label(confirmed=confirmed)
            self.rows[key] = replace(
                previous,
                kind=operation.kind if operation else previous.kind,
                operation=operation,
                text=text,
                at_ms=at if name == "tool_started" else previous.at_ms,
                right=right,
                detail=detail,
                phases=self._phases(previous.phases, phase, at, seq),
            )
            self._cached = None
        elif name == "tool_call_requested":
            self._tools[key] = tool
            self._put(
                key,
                at,
                seq,
                tool.kind,
                tool.label("queued"),
                operation=tool,
                step_ids=ids,
                running=True,
                right="queued",
                phase="Queued",
            )
        elif name == "tool_started":
            self._tools[key] = tool
            self._put(
                key,
                at,
                seq,
                tool.kind,
                tool.label("started"),
                operation=tool,
                move=True,
                step_ids=ids,
                running=True,
                right="running",
                phase="Started",
                detail=start_details,
            )
        elif name == "tool_call_rejected":
            self._tools.pop(key, None)
            code = _error_code(event.get("error"))
            stopped = code == "cancelled"
            reason = self._approval_reason(event, task, call_id)
            cause = validation_reason(code)
            if cause:
                mark, right = "failed", cause
            elif stopped or reason in {"withdrawn", "cancelled"}:
                mark, right = "stopped", reason or "cancelled"
            else:
                mark, right = "refused", reason or "refused"
            self._put(
                key,
                at,
                seq,
                tool.kind,
                tool.label("skipped"),
                operation=tool,
                move=True,
                step_ids=ids,
                mark=mark,
                right=right,
                detail=_rejection_detail(event.get("error"), code),
                phase="Cancelled" if stopped else "Rejected",
            )
            if cause:
                self.failed_rejections[seq] = self.rows[key]
        else:
            self._tools.pop(key, None)
            mark, right, detail = _result(result)
            if tool.name == "shell" and mark in ("passed", "failed"):
                detail += _test_details(result, result.get("exit_code"))
            elif tool.name == "tdd_change_check":
                detail += _test_details(result, result.get("test_exit_code"))
            phase = {"failed": "Failed", "stopped": "Stopped"}.get(
                mark, "Finished" if result.get("status") == "success" else "Result recorded"
            )
            # Some journals give update_plan a tool_finished after its plan_updated event.
            if tool.name == "update_plan" and previous and previous.text == "Updated plan":
                self.rows[key] = replace(
                    previous,
                    seq=_source(seq) or previous.seq,
                    result_seq=_source(seq) or previous.result_seq,
                    mark=mark,
                    right=right or previous.right,
                    phases=self._phases(previous.phases, phase, at, seq),
                )
                self._cached = None
                return
            begun = previous.at_ms if previous and previous.right == "running" else at
            if previous and previous.right == "running":
                detail = (*detail, *previous.detail)
                duration = _duration(at - begun)
                if duration:
                    right = right or duration
                    detail = (f"Took {duration}", *detail)
            if (
                step is not None
                and step.kind == "edit"
                and result.get("status") == "success"
                and not mark
            ):
                right = counts(step.added, step.removed) or right
            self._put(
                key,
                begun,
                seq,
                tool.kind,
                tool.result_label(confirmed=phase == "Finished"),
                operation=tool,
                step_ids=ids,
                mark=mark,
                right=right,
                detail=detail,
                result_seq=_source(seq),
                phase=phase,
                phase_at=at,
            )
            if tool.name == "background":
                # A successful launch returns a JSON receipt. Its ID ties a global
                # workspace job to this turn, even if other sessions ran the same command.
                job = launched_job_id(result)
                if job:
                    command = (
                        step.command if step else _word(_dict(call.get("arguments")).get("command"))
                    )
                    self._jobs[job] = (key, _command_part(command, script=True))
                    self.rows[key] = replace(self.rows[key], right="accepted")
                    return job

    def update_job(self, record) -> bool:
        """An owned job's independent process can outlive the task that launched it."""
        job = _word(record.get("id"))
        owned = self._jobs.get(job)
        if not owned:
            return False
        launch, script = owned
        source = self.rows[launch]
        program = source.operation.subject if source.operation else ""
        if record.get("call_id") and record["call_id"] not in source.step_ids:
            return False
        state = record.get("state")
        code = record.get("exit_code") if type(record.get("exit_code")) is int else None
        if state not in {
            "starting",
            "running",
            "exited",
            "cancelled",
            "failed",
            "unknown",
            "timed_out",
        }:
            return False
        active = state in {"starting", "running"}
        right = {
            "timed_out": "timed out",
            "unknown": "outcome unknown",
            "cancelled": "stopped",
        }.get(state, state)
        mark = ""
        if active and record.get("stop_requested") is True:
            right = "stopping"
        elif state == "exited" and code is not None:
            right, mark = f"exit {code}", "passed" if code == 0 else "failed"
        elif state in {"failed", "timed_out"}:
            mark = "failed"
        elif state == "cancelled":
            mark = "stopped"
        phases = []
        for field, label in (
            ("created_ms", "Job created"),
            ("started_ms", "Process started"),
            ("ended_ms", "Job ended"),
        ):
            ts = record.get(field)
            if type(ts) is int and ts >= self.started:
                phases.append(TimelinePhase(label, ts - self.started, None))
        launch_details = tuple(
            line
            for line in source.detail
            if line in _PERMISSION_NOTES.values() or line.startswith("Directory · ")
        )
        detail = (f"Job {job}", *launch_details)
        if state == "exited":
            detail += _test_details(record, code)
        if script:
            detail = (f"Command {program} {shlex.quote(script)}", *detail)
        if not active and type(record.get("ended_ms")) is not int:
            detail += ("The job store gives no end time.",)
        key = f"job:{job}"
        target = script.rsplit("/", 1)[-1] if script else program
        row = TimelineStep(
            self.prefix + key,
            phases[0].at_ms if phases else source.phases[-1].at_ms,
            "run",
            "Background job" + (f" · {target}" if target else ""),
            None,
            operation=source.operation,
            job_id=job,
            job_launch_seq=source.result_seq,
            step_ids=source.step_ids,
            right=right,
            mark=mark,
            running=active,
            detail=detail,
            phases=tuple(phases),
        )
        if self.rows.get(key) == row:
            return False
        self.rows[key], self._cached = row, None
        return True

    def record_unknown(self, event, ts, seq) -> bool:
        """On reopening, the acknowledgement names the exact interrupted start record."""
        action = _dict(event.get("action"))
        key = self._starts.get(_source(action.get("started_seq")))
        if key is None:
            return False
        self._note_phase(key, "Outcome unconfirmed on resume", max(0, ts - self.started), seq)
        return True

    def record_recovery(self, name, event, ts, seq):
        kind, label = _ACTIONS[name]
        right, mark, detail = _action_details(name, event)
        self._put(
            f"event:{seq}",
            max(0, ts - self.started),
            seq,
            kind,
            label,
            right=right,
            mark=mark,
            detail=detail,
        )

    def _approval_reason(self, event, task, call_id):
        from .activity import clock
        from .policy import NOT_ASKED, STOPPED, WITHDRAWN

        error = _dict(event.get("error"))
        if error.get("code") != "approval_rejected":
            return ""
        message = _word(error.get("message"))
        reason = {STOPPED: "cancelled", WITHDRAWN: "withdrawn"}.get(message, "")
        if not reason and message.startswith(NOT_ASKED):
            reason = "not asked"
        if not reason:
            return ""
        # A resolved approval records a rejection for a stop or steering too.
        # The following rejected call distinguishes these from a person's No.
        for q in reversed(task.questions.values()):
            if q.call_id != call_id or q.answer != "no" or q.resolved is None:
                continue
            key = f"approval:{q.id}"
            row = self.rows.get(key)
            if row:
                phases = tuple(
                    replace(p, label=reason.capitalize()) if p.seq == row.seq else p
                    for p in row.phases
                )
                detail = (
                    f"{reason.capitalize()} at {clock(q.resolved - self.started)}",
                    *_waited(q.resolved - q.asked),
                )
                self.rows[key] = replace(
                    row, right=reason, mark="stopped", detail=detail, phases=phases
                )
                self._cached = None
            break
        return reason

    def _approval(self, name, event, at, seq, task):
        from .activity import clock

        request_id = _word(_dict(event.get("request")).get("id")) or _word(event.get("request_id"))
        if not request_id:
            return
        question = task.questions.get(request_id)
        key = f"approval:{request_id}"
        previous = self.rows.get(key)
        asked = max(0, question.asked - self.started) if question else at
        running = name == "approval_requested"
        response = _dict(event.get("response"))
        if running:
            status = "waiting"
        elif name == "approval_closed":
            if previous and not previous.running:
                return
            status = "closed"
        elif response.get("decision") == "approve":
            status = "approved for session" if response.get("scope") == "session" else "approved"
        elif response.get("decision") in {"reject", "deny"}:
            status = "declined"
        else:
            status = "outcome unknown"
        subject, ids = "", ()
        if question:
            tool = question.step
            subject = tool.tool.replace("_", " ")
            if tool.tool in {"shell", "background"}:
                whole = _word(tool.arguments.get("command")) or tool.command
                subject = _command_part(whole) or subject
            elif tool.tool in {"read", "write", "edit", "list"}:
                path = tool.path or _word(tool.arguments.get("path"))
                subject = path.rstrip("/").rsplit("/", 1)[-1] or subject
            ids = (question.call_id,) if question.call_id else ()
        text = (
            f"Approval · {subject}" if subject else "Approval requested" if running else "Approval"
        )
        if (
            running
            and previous
            and not previous.running
            and previous.seq
            and _source(seq)
            and seq < previous.seq
        ):
            resolved = previous.phases[-1].at_ms
            self.rows[key] = replace(
                previous,
                text=text,
                step_ids=ids,
                operation=_Tool.describe({}, question.step) if question else previous.operation,
                at_ms=asked,
                phases=self._phases(previous.phases, "Requested", at, seq),
                detail=(
                    f"{previous.right.capitalize()} at {clock(resolved)}",
                    *_waited(resolved - asked),
                ),
            )
            self._cached = None
            return
        self._put(
            key,
            asked,
            None if name == "approval_closed" else seq,
            "you",
            text,
            step_ids=ids,
            operation=_Tool.describe({}, question.step) if question else None,
            running=running,
            right=status,
            mark="refused" if status == "declined" else "",
            phase="Requested" if running else status.capitalize(),
            phase_at=at,
            detail=()
            if running
            else (f"{status.capitalize()} at {clock(at)}",)
            + (_waited(at - asked) if question else ()),
        )

    def _hook(self, name, event, at, seq):
        hook = _word(event.get("hook_id"))
        if not hook:
            return
        key = f"hook:{hook}"
        previous = self.rows.get(key)
        running = name == "hook_started"
        call_id = _word(event.get("call_id"))
        ids = (call_id,) if call_id else previous.step_ids if previous else ()
        failed = event.get("status") == "failed"
        if running and _source(seq):
            self._starts[seq] = key
        self._put(
            key,
            previous.at_ms if previous else at,
            seq,
            "run",
            ("Running hook " if running else "Ran hook ") + (_word(event.get("name")) or hook),
            step_ids=ids,
            running=running,
            mark="failed" if failed else "",
            right="running" if running else "failed" if failed else "done",
            phase="Started" if running else "Failed" if failed else "Finished",
            phase_at=at,
        )


_ACTIONS = {
    "task_held": ("you", "Task put on hold"),
    "task_resumed": ("you", "Task resumed"),
    "user_note": ("you", "You added a note"),
    "user_steering": ("you", "You sent guidance"),
    "steering_applied": ("think", "Applied your guidance"),
    "conversation_compacted": ("think", "Summarized earlier conversation"),
    "compaction_failed": ("think", "Conversation summary failed"),
    "conversation_rewound": ("you", "Rewound conversation"),
    "files_restored": ("edit", "Restored files"),
    "instructions_loaded": ("read", "Loaded project instructions"),
    "checkpoint_saved": ("edit", "Saved checkpoint"),
    "tdd_progress": ("think", "Updated test-driven development progress"),
    "memory_recalled": ("read", "Recalled session memory"),
    "team_message": ("you", "Sent a team message"),
    "team_message_applied": ("think", "Applied a team message"),
    "action_outcome_unknown": ("run", "Action outcome unknown"),
    "warning": ("think", "Warning reported"),
    "thinking_dropped": ("think", "Reset model history"),
    "hold_rules_changed": ("you", "Changed hold rules"),
    "project_memory_changed": ("you", "Updated project memory"),
    "automatic_memory_changed": ("you", "Changed automatic memory"),
    "teams_changed": ("you", "Changed team settings"),
}


def _action_details(name, event):
    """Structured public metadata; the journal's message and output stay in chat."""
    from .activity import plural

    right, mark, detail = "", "", ()
    if name in {"team_message", "team_message_applied", "user_steering"}:
        names = event.get("workers") if name != "team_message_applied" else [event.get("worker")]
        names = names if isinstance(names, list) else []
        workers = [
            name for name in names if isinstance(name, str) and re.fullmatch(r"[\w-]{1,32}", name)
        ]
        detail = ("Workers · " + ", ".join(workers),) if workers else ()
    elif name == "steering_applied" and isinstance(event.get("messages"), list):
        right = plural(len(event["messages"]), "update")
    elif name == "task_held" and event.get("by") in {"you", "rule", "budget"}:
        right = {"you": "manual", "rule": "rule", "budget": "budget"}[event["by"]]
    elif name == "task_resumed" and event.get("how") == "step":
        right = "one step"
    elif name in {"checkpoint_saved", "files_restored"}:
        count = event.get("count")
        if type(count) is not int and isinstance(event.get("files"), list):
            count = len(event["files"])
        if type(count) is int and count > 0:
            right = plural(count, "file")
        if (
            name == "files_restored"
            and event.get("complete") is False
            and not event.get("selected_file")
        ):
            right = "partial"
    elif name == "instructions_loaded" and isinstance(event.get("sources"), list):
        right = plural(len(event["sources"]), "source")
    elif name == "memory_recalled" and isinstance(event.get("source_ids"), list):
        right = plural(len(event["source_ids"]), "source")
    elif name == "hold_rules_changed" and isinstance(event.get("rules"), list):
        right = plural(len(event["rules"]), "rule")
    elif (
        name in {"automatic_memory_changed", "teams_changed"} and type(event.get("enabled")) is bool
    ):
        right = "on" if event["enabled"] else "off"
    elif name == "compaction_failed":
        mark = "failed"
        code = _error_code(event.get("error"))
        detail = (code,) if code else ()
    return right, mark, detail
