"""Ready ``Activity`` snapshots for drawing the panel, made by the model itself from
recorded event lists, and the event lists for the model's tests.

``snapshots()`` returns one snapshot per moment of the spec's example task (3 reads, a
search, 2 edits, a test run that fails after a question, 1 more edit, a passing run
after a second question) and a few more, keyed by name:

    idle, mid_work, keep_an_eye, needs_you, away, done, stopped, long_task, helpers,
    held, slipping, no_history, watch_fired

``stopped`` is the same task stopped by the person at 0:50; ``long_task`` is it at three
times the length (8 s cells); ``helpers`` is mid_work with two subagents and two
background commands. ``held`` is the task held at 0:54 by a stop point set at 0:50; ``slipping`` a slower
run where the agent goes back to names.py; ``no_history`` the first task ever in this
folder (no record yet, so no forecast); ``watch_fired`` the task at 1:25, a second after
a watch on pytest -q passing told so. The model fills SPEC-2's fields from the
events and this folder's history (``HISTORY``, five earlier runs of the task).

The task starts at ``T0`` (absolute, on the events' clock). Its timeline, in seconds:
0 request · 4-7 three reads · 12 a search · 21-22 question, yes · 22 edit names.py ·
30-31 question, yes · 31 write parser.md · 33 plan · 34-38 question, yes · 38-46 pytest -q
fails · 54-55 question, yes · 55 edit names.py · 60-76 question, yes · 76-84 pytest -q
passes · 86 plan done · 90 done. Under Ask every edit and run is asked. Keys: 0 and 0:40.
"""

from __future__ import annotations

from gearfifth.activity import (
    Activity,
    ActivityModel,
)

T0 = 1_800_000_000_000
TITLE = "Lower the names in the parser and add notes"
# The model's window in the fixtures: 9.3k tokens of 80k is "12% of context used".
WINDOW = 80_000


def at(seconds: float) -> int:
    return T0 + int(round(seconds * 1000))


# ------------------------------------------------------------------ recorded events
#
# The runtime's envelopes for the same task, as the session records them: the model's
# replies with their tool calls, each step's start, output and end, the checkpoints
# taken before edits and commands, the questions and their answers, the plan.

WORKSPACE = "/work/project"


def diff(path: str, old_start: int, before: int, removed: int, added: int) -> str:
    """An edit's summary as the runtime writes it: its line, then a unified diff."""
    if old_start == 0:
        body = "".join(f"+line {n}\n" for n in range(added))
        header = f"@@ -0,0 +1,{added} @@\n"
        return f"Write {path}\n--- {path}\n+++ {path}\n{header}{body}"
    context = "".join(f" keep {n}\n" for n in range(before))
    gone = "".join(f"-    return value.upper()  # {n}\n" for n in range(removed))
    new = "".join(f"+    return value.lower()  # {n}\n" for n in range(added))
    header = f"@@ -{old_start},{before + removed} +{old_start},{before + added} @@\n"
    return f"Edit {path}\n--- {path}\n+++ {path}\n{header}{context}{gone}{new}"


class Recorder:
    """Builds a session's event list; times are seconds since ``start``."""

    def __init__(self, start: int = T0, session: str = "20261123T0600Z-activity"):
        self.start, self.session, self.seq, self.events = start, session, 0, []
        self.calls = 0

    def add(self, at_s: float, kind: dict) -> dict:
        self.seq += 1
        event = {
            "v": 1,
            "session": self.session,
            "seq": self.seq,
            "ts_ms": self.start + int(round(at_s * 1000)),
            "kind": kind,
        }
        self.events.append(event)
        return event

    def session_started(self, at_s=-5.0, mode="build", approval="ask"):
        self.add(
            at_s,
            {
                "type": "session_started",
                "workspace": WORKSPACE,
                "model": {"provider": "openai-compatible", "model": "coder"},
                "mode": mode,
                "approval": approval,
                "enforcement": {},
                "strict": False,
            },
        )

    def ask(self, at_s, text):
        self.add(at_s, {"type": "user_message", "text": text})

    def model(self, at_s, calls=(), text="", tokens=9_000):
        """The model's reply: its words and the tool calls it asks for."""
        self.calls += 1
        content = [{"type": "text", "text": text}] if text else []
        content += [
            {"type": "tool_use", "id": call_id, "name": name, "input": arguments}
            for call_id, name, arguments in calls
        ]
        self.add(
            at_s,
            {
                "type": "assistant_message",
                "content": content,
                "usage": {"input_tokens": tokens, "output_tokens": 300},
            },
        )
        for call_id, name, arguments in calls:
            self.add(
                at_s,
                {
                    "type": "tool_call_requested",
                    "call": {"id": call_id, "name": name, "arguments": arguments},
                },
            )

    def started(self, at_s, call_id, tool, summary, effects=("read",), fingerprint=None):
        self.add(
            at_s,
            {
                "type": "tool_started",
                "call_id": call_id,
                "tool": tool,
                "summary": summary,
                "effects": list(effects),
                "fingerprint": fingerprint or f"fp-{call_id}",
            },
        )

    def output(self, at_s, call_id, chunk):
        self.add(at_s, {"type": "tool_output_delta", "call_id": call_id, "chunk": chunk})

    def finished(self, at_s, call_id, status="success", output="", exit_code=None, **result):
        body = {"call_id": call_id, "status": status, "output": output, **result}
        if exit_code is not None:
            body["exit_code"] = exit_code
        self.add(at_s, {"type": "tool_finished", "result": body})

    def edit(self, start, end, call_id, path, summary, *, new=False):
        absolute = f"{WORKSPACE}/{path}"
        self.add(
            start,
            {
                "type": "checkpoint_saved",
                "call_id": call_id,
                "files": [{"path": absolute, "before": None if new else f"sha-before-{call_id}"}],
            },
        )
        tool = "write" if new else "edit"
        self.started(start, call_id, tool, summary, effects=("write",))
        self.finished(
            end,
            call_id,
            output=f"Updated {path}",
            changed_paths=[absolute],
            observed=[{"path": absolute, "sha256": f"sha-after-{call_id}"}],
        )

    def read(self, start, end, call_id, path, tool="read", output=None):
        self.started(start, call_id, tool, f"{tool.title()} {path}")
        self.finished(end, call_id, output=f"{path} (40 lines)" if output is None else output)

    def question(self, at_s, request_id, call, summary, fingerprint, effects=("execute",)):
        self.add(
            at_s,
            {
                "type": "approval_requested",
                "request": {
                    "id": request_id,
                    "action": {
                        "call": call,
                        "effects": list(effects),
                        "cwd": WORKSPACE,
                        "targets": [],
                        "summary": summary,
                        "fingerprint": fingerprint,
                    },
                    "policy_revision": 0,
                    "reason": "This action can change files, run a command, or access the network",
                    "scopes": ["once", "session"],
                    "classification": {"label": "change"},
                },
            },
        )

    def answer(self, at_s, request_id, fingerprint, decision="approve", scope="once"):
        response = {"decision": decision, **({"scope": scope} if decision == "approve" else {})}
        self.add(
            at_s,
            {
                "type": "approval_resolved",
                "request_id": request_id,
                "fingerprint": fingerprint,
                "policy_revision": 0,
                "response": response,
                "by": "user",
            },
        )

    def run(self, start, end, call_id, command, chunks=(), exit_code=0, save=1):
        self.add(
            start,
            {"type": "checkpoint_saved", "call_id": call_id, "files": [], "workspace": save},
        )
        self.started(
            start,
            call_id,
            "shell",
            f"Run: {command}",
            effects=("execute",),
            fingerprint="fp-pytest",
        )
        for at_s, chunk in chunks:
            self.output(at_s, call_id, chunk)
        failed = exit_code != 0
        self.finished(
            end,
            call_id,
            status="failed" if failed else "success",
            output="".join(chunk for _, chunk in chunks),
            exit_code=exit_code,
            **(
                {"error": {"code": "command_failed", "message": f"exit {exit_code}"}}
                if failed
                else {}
            ),
        )

    def plan(self, at_s, call_id, steps):
        self.started(at_s, call_id, "update_plan", "update_plan", effects=())
        self.add(at_s, {"type": "plan_updated", "call_id": call_id, "steps": list(steps)})
        self.finished(at_s, call_id, output="Plan updated.")

    def ended(self, at_s, stop="completed"):
        self.add(at_s, {"type": "turn_ended", "stop": stop, "usage": {"input_tokens": 9_000}})


EDIT_NAMES = diff("src/parser/names.py", 10, 3, 9, 14)
WRITE_NOTES = diff("docs/parser.md", 0, 0, 0, 18)
EDIT_AGAIN = diff("src/parser/names.py", 30, 3, 1, 2)
FAILING = (
    (40.0, "..F"),
    (41.0, ".....  [ 70%]\n"),
    (44.0, "..  [100%]\nsrc/parser/names.py:15: AssertionError in test_lower\n"),
    (45.5, "1 failed, 7 passed in 0.41s\n"),
)
PASSING = ((78.0, "........  [100%]\n"), (83.0, "8 passed in 0.38s\n"))
# What the search found, as grep's tool prints it: file:line:text.
SEARCH_HITS = (
    "src/parser/names.py:14:    return value.upper()\n"
    "src/parser/cli.py:30:    print(name.upper())\n"
)
PLAN_STEPS = [
    {"text": "Lower the names in the parser", "status": "done"},
    {"text": "Add notes", "status": "done"},
    {"text": "Update the tests", "status": "in_progress"},
]


def asked_edit(record: Recorder, at_s: float, call_id: str, tool: str, path: str) -> None:
    """The model asks for an edit at ``at_s``; Ask asks you, and you say yes a second
    later."""
    call = {"id": call_id, "name": tool, "arguments": {"path": path}}
    record.model(at_s, [(call_id, tool, call["arguments"])])
    request = f"approval-{call_id}"
    summary = f"{tool.title()} {path}"
    record.question(at_s, request, call, summary, f"fp-{call_id}", effects=("write",))
    record.answer(at_s + 1, request, f"fp-{call_id}")


def example_events() -> list[dict]:
    """The spec's example task, start to end: 3 reads, a search, 2 edits, a question
    and a test run that fails, 1 more edit, a second question and a passing run."""
    record = Recorder()
    record.session_started()
    record.ask(0, TITLE + "\n\nKeep the old names working.")
    record.model(
        4,
        [
            (f"r{n}", "read", {"path": path})
            for n, path in enumerate(
                ("src/parser/names.py", "src/parser/core.py", "src/parser/util.py"), 1
            )
        ],
    )
    record.read(4, 5, "r1", "src/parser/names.py")
    record.read(5, 6, "r2", "src/parser/core.py")
    record.read(6, 7, "r3", "src/parser/util.py")
    record.model(12, [("g1", "grep", {"pattern": "upper(", "path": "src"})])
    record.read(12, 13, "g1", "src", tool="grep", output=SEARCH_HITS)
    # Under Ask every edit and command is asked first (the reads are not).
    asked_edit(record, 21, "e1", "edit", "src/parser/names.py")
    record.edit(22, 23, "e1", "src/parser/names.py", EDIT_NAMES)
    asked_edit(record, 30, "w1", "write", "docs/parser.md")
    record.edit(31, 32, "w1", "docs/parser.md", WRITE_NOTES, new=True)
    record.model(33, [("p1", "update_plan", {"steps": PLAN_STEPS})])
    record.plan(33, "p1", PLAN_STEPS)
    call = {"id": "s1", "name": "shell", "arguments": {"command": "pytest -q"}}
    record.model(34, [("s1", "shell", {"command": "pytest -q"})])
    record.question(34, "approval-1", call, "Run: pytest -q", "fp-pytest")
    record.answer(38, "approval-1", "fp-pytest")
    record.run(38, 46, "s1", "pytest -q", FAILING, exit_code=1)
    asked_edit(record, 54, "e2", "edit", "src/parser/names.py")
    record.edit(55, 56, "e2", "src/parser/names.py", EDIT_AGAIN)
    call = {"id": "s2", "name": "shell", "arguments": {"command": "pytest -q"}}
    record.model(60, [("s2", "shell", {"command": "pytest -q"})])
    record.question(60, "approval-2", call, "Run: pytest -q", "fp-pytest")
    record.answer(76, "approval-2", "fp-pytest")
    record.run(76, 84, "s2", "pytest -q", PASSING, exit_code=0, save=2)
    done = [dict(step, status="done") for step in PLAN_STEPS]
    record.model(86, [("p2", "update_plan", {"steps": done})])
    record.plan(86, "p2", done)
    record.add(87, {"type": "assistant_delta", "text": "The parser now lowers names."})
    record.model(89, text="The parser now lowers names.")
    record.ended(90)
    return record.events


# The person's keys in the example: Enter on the request, then typing at 0:40.
EXAMPLE_KEYS = (0.0, 40.0)


def history_rows() -> list[dict]:
    """This folder's history (activity_history.py's rows): five earlier runs of the same
    task under Ask. Each reads names.py, core.py and util.py, searches src, edits
    names.py and runs pytest -q, the edit and the run each asked (yes); three of them fail
    first, edit names.py again and run the tests again. Model turns take 5, 6 or 7 s;
    pytest -q took 7, 7, 8, 8, 6, 9, 8 and 7 s. The agent works 38–42 s before the first
    question, 8–9 s between the later ones and 12–16 s from the last answer to the end."""
    rows, turns = [], iter([5_000, 6_000, 7_000] * 20)
    runs = [(7_000, 7_000), (8_000, 8_000), (6_000, 9_000), (8_000,), (7_000,)]
    at = T0 - 3_600_000
    for number, durations in enumerate(runs):
        task = f"earlier:{number}"

        def step(tool, subject, kind, duration, after, asked=False, exit_code=None):
            nonlocal at
            rows.append(
                {
                    "type": "model",
                    "task": task,
                    "ts_ms": at,
                    "model": "coder",
                    "duration_ms": next(turns),
                }
            )
            rows.append(
                {
                    "type": "step",
                    "task": task,
                    "ts_ms": at,
                    "tool": tool,
                    "subject": subject,
                    "kind": kind,
                    "duration_ms": duration,
                    "asked": asked,
                    "answer": "yes" if asked else "",
                    "exit_code": exit_code,
                    "failed": bool(exit_code),
                    "after": after,
                    "permission": "ask",
                }
            )
            at += 10_000

        def stretch(duration, ended_by="question"):
            rows.append(
                {
                    "type": "stretch",
                    "task": task,
                    "ts_ms": at,
                    "permission": "ask",
                    "duration_ms": duration,
                    "ended_by": ended_by,
                }
            )

        step("read", "src/parser/names.py", "read", 1_000, "start")
        step("read", "src/parser/core.py", "read", 1_000, "read")
        step("read", "src/parser/util.py", "read", 1_000, "read")
        step("grep", "src", "read", 1_000, "read")
        stretch(38_000 + 1_000 * number)
        step("edit", "src/parser/names.py", "edit", 1_000, "read", True)
        stretch(8_000)
        failed = len(durations) == 2
        step("shell", "pytest -q", "run", durations[0], "edit", True, 1 if failed else 0)
        if failed:
            stretch(9_000)
            step("edit", "src/parser/names.py", "edit", 1_000, "test_failed", True)
            stretch(8_000)
            step("shell", "pytest -q", "run", durations[1], "edit", True, 0)
        rows.append(
            {
                "type": "end",
                "task": task,
                "ts_ms": at,
                "after": "test_passed",
                "stop": "completed",
                "permission": "ask",
            }
        )
        stretch(12_000 + 1_000 * number, "end")
        at += 600_000
    return rows


HISTORY = history_rows()


def fed(
    events, seconds, keys=EXAMPLE_KEYS, window=WINDOW, jobs=None, history=True, watches=()
) -> ActivityModel:
    """A model fed ``events`` up to ``seconds``, with the person's keys among them and
    ``watches`` set before the first event."""
    model = ActivityModel(context_window=window)
    if history:
        model.history(HISTORY)
    for rule in watches:
        model.watch(dict(rule))
    pending = sorted(at(key) for key in keys)
    for event in events:
        if event["ts_ms"] > at(seconds):
            break
        while pending and pending[0] <= event["ts_ms"]:
            model.key_pressed(pending.pop(0))
        model.feed(event)
    for key in pending:
        if key <= at(seconds):
            model.key_pressed(key)
    if jobs is not None:
        model.jobs(jobs)
    model.tick(at(seconds))
    return model


def moment(
    seconds, events=None, keys=EXAMPLE_KEYS, window=WINDOW, jobs=None, history=True, watches=()
) -> Activity:
    """The snapshot at ``seconds`` into the task (the example task by default), with this
    folder's history (HISTORY) unless ``history`` is False."""
    events = example_events() if events is None else events
    return fed(events, seconds, keys, window, jobs, history, watches).snapshot(at(seconds))


def renumbered(events: list[dict]) -> list[dict]:
    events = sorted(events, key=lambda event: event["ts_ms"])
    return [dict(event, seq=number) for number, event in enumerate(events, 1)]


def stopped_events() -> list[dict]:
    """The example task, stopped by the person at 0:50, after the failed run."""
    events = [event for event in example_events() if event["ts_ms"] <= at(46)]
    record = Recorder()
    record.seq, record.events = len(events), events
    record.ended(50, stop="cancelled")
    return record.events


def long_events() -> list[dict]:
    """The example task at three times its length."""
    return [dict(event, ts_ms=T0 + (event["ts_ms"] - T0) * 3) for event in example_events()]


def helper_events() -> list[dict]:
    """The example task with two subagents: one done at 0:35, one running since 0:30."""
    extra = Recorder()
    extra.model(20, [("t1", "task", {"prompt": "Check the docs", "description": "check the docs"})])
    extra.started(20, "t1", "task", "task")
    extra.add(21, {"type": "helper_activity", "text": "Read docs/parser.md"})
    for number, at_s in enumerate((22, 24, 26), 1):
        extra.add(
            at_s,
            {
                "type": "helper_tool_finished",
                "parent_call_id": "t1",
                "call": {"id": f"h{number}", "name": "read"},
                "result": {"call_id": f"h{number}", "status": "success", "output": ""},
            },
        )
    extra.add(
        35, {"type": "helper_finished", "call_id": "t1", "requests": 3, "steps": ["a", "b", "c"]}
    )
    extra.finished(35, "t1", output="The docs say nothing about case.")
    extra.model(
        30,
        [
            (
                "t2",
                "task",
                {"prompt": "Find callers of upper", "description": "find callers of upper"},
            )
        ],
    )
    extra.started(30, "t2", "task", "task")
    for number, at_s in enumerate((32, 36, 39, 41), 4):
        extra.add(at_s, {"type": "helper_activity", "text": f"Grep upper( in src/part{number}"})
        extra.add(
            at_s,
            {
                "type": "helper_tool_finished",
                "parent_call_id": "t2",
                "call": {"id": f"h{number}", "name": "grep"},
                "result": {"call_id": f"h{number}", "status": "success", "output": ""},
            },
        )
    return renumbered(example_events() + extra.events)


# The job store's rows, as /jobs gives them.
JOBS = [
    {
        "id": "j1",
        "command": "npm run dev",
        "state": "running",
        "active": True,
        "created_ms": at(-190),
    },
    {
        "id": "j2",
        "command": "python -m http.server",
        "state": "exited",
        "active": False,
        "exit_code": 1,
        "created_ms": at(-60),
    },
]


# ------------------------------------------------------------------ the line ahead
#
# SPEC-2's pieces at each moment. The forecast (line, You row, usual, scores) is the
# model's from phase 1; what other parts of phase 1 and later phases supply (sign,
# reach, chapters, board, still open, holds, rules) is set here by hand until then.


RULE = {
    "id": "r1",
    "kind": "change_file",
    "subject": "src/parser/names.py",
    "action": "hold",
    "value": None,
    "on": True,
}


def held_events() -> list[dict]:
    """After the failed test run the person sets a stop point before any change to
    names.py (0:50); the agent's next call edits it, so the task holds there (0:54),
    before Ask would ask about it."""
    events = [event for event in example_events() if event["ts_ms"] < at(54)]
    record = Recorder()
    record.seq, record.events = len(events), events
    record.add(50, {"type": "hold_rules_changed", "rules": [RULE], "revision": 1})
    record.model(54, [("e2", "edit", {"path": "src/parser/names.py"})])
    record.add(
        54,
        {
            "type": "task_held",
            "point": "call",
            "by": "rule",
            "rule": "r1",
            "call_id": "e2",
            "next": "Edit src/parser/names.py",
            "not_held": ["subagents", "background commands"],
        },
    )
    return record.events


def slipping_events() -> list[dict]:
    """A slower run of the example: the second test run fails too, and the agent goes
    back to names.py twice more."""
    events = [event for event in example_events() if event["ts_ms"] < at(76)]
    record = Recorder()
    record.seq, record.events = len(events), events
    record.answer(76, "approval-2", "fp-pytest")
    record.run(76, 84, "s2", "pytest -q", FAILING, exit_code=1, save=2)
    for number, start in enumerate((100, 120), 3):
        record.model(start, [(f"r{number + 3}", "read", {"path": "src/parser/names.py"})])
        record.read(start, start + 1, f"r{number + 3}", "src/parser/names.py")
        asked_edit(record, start + 7, f"e{number}", "edit", "src/parser/names.py")
        record.edit(start + 8, start + 9, f"e{number}", "src/parser/names.py", EDIT_AGAIN)
    return record.events


# A watch set before the task: it tells when pytest -q passes (1:24).
WATCH = {"id": "w1", "kind": "watch", "subject": "pytest -q", "action": "tell", "value": "passes"}


def snapshots() -> dict[str, Activity]:
    """Every moment, by name; see the module's docstring."""
    plain = {
        "idle": ActivityModel(context_window=WINDOW).snapshot(at(0)),
        "mid_work": moment(43),
        "keep_an_eye": moment(50),
        "needs_you": moment(70),
        "away": moment(65),
        "done": moment(95),
        "stopped": moment(52, stopped_events()),
        "long_task": moment(200, long_events(), keys=(0.0, 120.0)),
        "helpers": moment(43, helper_events(), jobs=JOBS),
    }
    shots = dict(plain)
    shots["held"] = moment(58, held_events())
    shots["slipping"] = moment(150, slipping_events())
    shots["no_history"] = moment(43, history=False)
    shots["watch_fired"] = moment(85, watches=[WATCH])
    return shots
