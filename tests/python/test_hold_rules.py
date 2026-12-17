"""The hold rules that need the signs (SPEC-2, section 4): fence, untested, sign, new
and budget_context, each a checker that core/holds.HoldGate asks at its gate points.
Built on hand-written prepared actions and step facts; then each kind through the real
gate with the scripted model of test_core (no model server, no network)."""

import asyncio
import dataclasses

from test_core import answer, call, setup

from gearfifth.core.holds import Counts, HoldGate
from gearfifth.hold_rules import CHECKERS, register
from gearfifth.signs import StepFact, fact_of

WORKSPACE = "/work/project"
S = 1000


def action(name, *, path=None, command=None, effects=(), access="write", **extra):
    arguments = {}
    targets = []
    if path is not None:
        full = path if path.startswith("/") else f"{WORKSPACE}/{path}"
        arguments["path"] = full
        targets.append({"path": full, "access": access})
    if command is not None:
        arguments["command"] = command
    return {
        "call": {"id": "c", "name": name, "arguments": arguments},
        "effects": list(effects),
        "targets": targets,
        "cwd": WORKSPACE,
        "summary": extra.pop("summary", ""),
        **extra,
    }


def write(path):
    return action("write", path=path, effects=["write"])


def shell(command):
    return action("shell", command=command, effects=["execute"])


def read(path):
    return action("read", path=path, effects=["read"], access="read")


@dataclasses.dataclass(frozen=True)
class WithFacts(Counts):
    """Counts as the gate gives them once its steps are kept (Counts.facts)."""

    facts: tuple = ()


def checker(kind, subject="", value=None):
    rule = {"id": "r", "kind": kind, "subject": subject, "action": "hold", "value": value}
    gate = HoldGate(workspace=WORKSPACE)
    register(gate)
    return gate.checkers[kind](rule)


# The step facts the gate keeps ------------------------------------------------------


def test_a_step_that_ran_becomes_a_fact_the_signs_read():
    fact = fact_of("w1", write("src/a.py"), "success", at_ms=4 * S, workspace=WORKSPACE)
    assert fact == StepFact(
        "w1", "edit", key="write src/a.py", tool="write", subject="src/a.py", start_ms=4 * S,
        end_ms=4 * S, state="done", effects=("write",),
    )  # fmt: skip
    test = fact_of("t1", shell("pytest -q"), "failed", at_ms=9 * S, workspace=WORKSPACE)
    assert (test.kind, test.key, test.state, test.is_test) == (
        "run",
        "shell pytest -q",
        "failed",
        True,
    )
    assert "runs_code" in test.flags
    assert "safe" in fact_of("l", shell("ls -la"), "success", at_ms=0, workspace=WORKSPACE).flags
    unknown = fact_of("d", shell("./deploy.sh"), "success", at_ms=0, workspace=WORKSPACE)
    assert "unknown" in unknown.flags
    push = fact_of("p", shell("git push"), "success", at_ms=0, workspace=WORKSPACE)
    assert {"history", "network"} <= set(push.flags)
    outside = fact_of("o", write("/etc/hosts"), "success", at_ms=0, workspace=WORKSPACE)
    assert outside.subject == "/etc/hosts" and "outside" in outside.flags
    looked = fact_of("r", read("src/a.py"), "success", at_ms=0, workspace=WORKSPACE)
    assert (looked.kind, looked.tool, looked.subject) == ("read", "read", "src/a.py")


def test_every_checker_kind_is_registered():
    gate = HoldGate(workspace=WORKSPACE)
    register(gate)
    assert set(gate.checkers) == set(CHECKERS) == {
        "fence", "untested", "sign", "new", "budget_context",
    }  # fmt: skip


# fence ------------------------------------------------------------------------------


def test_a_class_fence_holds_before_a_step_that_reaches_past_it():
    check = checker("fence", "files")
    counts = Counts(point="call")
    assert check(write("src/a.py"), counts) is None
    assert check(read("src/a.py"), counts) is None
    assert check(shell("ls -la"), counts) is None  # a command that only reads looks
    assert check(shell("make"), counts) == "held at your fence: make reaches project"
    # An unknown command counts as outside.
    assert check(shell("./deploy.sh"), counts) == "held at your fence: ./deploy.sh reaches outside"
    long = "pip install " + " ".join(f"package{n}" for n in range(20))
    assert check(shell(long), counts).startswith("held at your fence: pip install package0 ")
    assert check(shell(long), counts).endswith("… reaches project")
    # A wider fence lets them go; no action (a turn or the end) never holds.
    assert checker("fence", "project")(shell("make"), counts) is None
    assert check(None, Counts(point="turn")) is None


def test_each_panel_fence_pauses_at_its_first_trigger_and_all_wider_actions():
    from gearfifth.work_panel import rule_choices

    options = [subject for _, kind, subject, _ in rule_choices("", "", False) if kind == "fence"]
    assert options == ["look", "files", "project", "protected", "outside"]
    actions = [
        read("notes.txt"),
        write("notes.txt"),
        shell("make"),
        shell("git commit -m update"),
        shell("./custom.sh"),
        action("web_fetch", effects=["network"]),
    ]
    counts = Counts(point="call")
    for allowed, boundary in enumerate(options):
        check = checker("fence", boundary)
        for index, step in enumerate(actions):
            assert bool(check(step, counts)) == (index > allowed), (boundary, step)
    mixed = action("shell", command="./custom.sh", effects=["execute", "network"])
    assert checker("fence", "outside")(mixed, counts)


def test_a_path_fence_holds_before_a_change_outside_its_folders():
    check = checker("fence", "src/ tests/")
    counts = Counts(point="call")
    assert check(write("src/a.py"), counts) is None
    assert check(write("tests/test_a.py"), counts) is None
    assert check(write("docs/a.md"), counts) == (
        "held at your fence: Write docs/a.md reaches outside src/ and tests/"
    )
    assert check(shell("./deploy.sh"), counts) == (
        "held at your fence: ./deploy.sh reaches outside src/ and tests/"
    )
    assert check(shell("pytest -q"), counts) is None and check(read("docs/a.md"), counts) is None
    # A step that reaches outside the folder or the network is outside any path fence.
    assert check(shell("git push"), counts) == (
        "held at your fence: git push reaches outside src/ and tests/"
    )
    assert check(shell("pip install --user x"), counts) is not None
    assert checker("fence", "project")(shell("pip install --user x"), counts) == (
        "held at your fence: pip install --user x reaches outside"
    )


# untested ---------------------------------------------------------------------------


def facts_of(*steps):
    return tuple(
        fact_of(f"s{n}", step, status, at_ms=n * S, workspace=WORKSPACE)
        for n, (step, status) in enumerate(steps)
    )


def test_untested_holds_before_a_further_file_once_n_files_wait_for_a_passing_test_run():
    check = checker("untested", value=2)
    two = facts_of((write("a.py"), "success"), (write("b.py"), "success"))
    counts = WithFacts(point="call", facts=two)
    assert check(write("c.py"), counts) == (
        "held: 2 code files changed with no passing test run since · next: c.py"
    )
    # The same files and the test runs still go; documents are no code.
    assert check(write("a.py"), counts) is None and check(shell("pytest -q"), counts) is None
    with_doc = facts_of((write("a.py"), "success"), (write("README.md"), "success"))
    assert check(write("c.py"), WithFacts(point="call", facts=with_doc)) is None
    # A passing test run since: nothing waits.
    passed = (*two, *facts_of((shell("pytest -q"), "success")))
    assert check(write("c.py"), WithFacts(point="call", facts=passed)) is None
    failed = (*two, *facts_of((shell("pytest -q"), "failed")))
    assert check(write("c.py"), WithFacts(point="call", facts=failed)) is not None
    # Before the end only when the rule asks for it.
    end = WithFacts(point="end", facts=two)
    assert check(None, end) is None
    assert checker("untested", "end", 2)(None, end) == (
        "held: 2 code files changed with no passing test run since"
    )
    # Without the gate's facts it never holds.
    assert check(write("c.py"), Counts(point="call")) is None


# sign -------------------------------------------------------------------------------


def slipping():
    return facts_of(
        (read("names.py"), "success"),
        (write("names.py"), "success"),
        (shell("pytest -q"), "failed"),
        (read("names.py"), "success"),
        (write("names.py"), "success"),
        (shell("pytest -q"), "failed"),
    )


def test_sign_holds_once_when_the_task_starts_slipping_or_going_in_circles():
    check = checker("sign")
    facts = slipping()
    assert check(None, WithFacts(point="turn", facts=facts[:5])) is None
    why = check(None, WithFacts(point="turn", facts=facts))
    assert why == "held: it is slipping · pytest -q failed twice since 0:02"
    # The same sign holds once; a later one, after a result, holds again.
    assert check(None, WithFacts(point="call", facts=facts)) is None
    again = (*facts, *facts_of((shell("pytest -q"), "success")))
    assert check(None, WithFacts(point="turn", facts=again)) is None
    later = tuple(
        dataclasses.replace(fact, id=f"later{n}", start_ms=fact.start_ms + 60 * S, end_ms=None)
        for n, fact in enumerate(facts)
    )
    assert check(None, WithFacts(point="turn", facts=(*again, *later))) is not None
    # A new task starts its steps again: the same sign holds in it too.
    assert check(None, WithFacts(point="turn", facts=facts[:1])) is None
    assert check(None, WithFacts(point="turn", facts=facts)) == why
    # A rule for one sign leaves the other alone.
    assert checker("sign", "circles")(None, WithFacts(point="turn", facts=facts)) is None


# new --------------------------------------------------------------------------------


def test_new_holds_before_a_change_to_a_file_not_read_and_a_command_new_to_the_session():
    check = checker("new")
    counts = Counts(
        point="call",
        read=frozenset({f"{WORKSPACE}/src/a.py"}),
        changed=frozenset({f"{WORKSPACE}/src/c.py"}),
        commands=frozenset({"pytest -q"}),
    )
    assert check(write("src/a.py"), counts) is None
    assert check(write("src/c.py"), counts) is None  # changed already, after a first hold
    assert (
        check(write("src/b.py"), counts)
        == "held: a change to src/b.py, which this task has not read"
    )
    assert check(shell("pytest -q"), counts) is None
    assert (
        check(shell("pip install x"), counts)
        == "held: a command new to this session: pip install x"
    )
    assert checker("new", "commands")(write("src/b.py"), counts) is None
    assert checker("new", "files")(shell("pip install x"), counts) is None


# budget_context ---------------------------------------------------------------------


def test_budget_context_holds_once_per_task_at_its_percentage():
    check = checker("budget_context", value=80)
    assert check(None, Counts(point="turn", model_calls=3, context_percent=79)) is None
    assert check(None, Counts(point="turn", model_calls=4, context_percent=85)) == (
        "held: the context is 85% full (your limit: 80%)"
    )
    assert check(None, Counts(point="turn", model_calls=5, context_percent=90)) is None
    # A new task (its model calls count from 0 again) can hold again.
    assert check(None, Counts(point="turn", model_calls=1, context_percent=91)) is not None
    assert check(None, Counts(point="turn", model_calls=2, context_percent=None)) is None


# Through the real gate ----------------------------------------------------------------


def kinds(session, name):
    return [event["kind"] for event in session.events if event["kind"]["type"] == name]


def go_on_at_each_hold(agent):
    holds = []

    def sink(event):
        kind = event.get("kind", event)
        if kind.get("type") == "task_held":
            holds.append(kind)
            asyncio.get_running_loop().call_soon(agent.go_on)

    agent.event_sink = sink
    return holds


async def run_with(tmp_path, rule, replies, *, before=None):
    agent, provider, session, workspace, _ = setup(tmp_path, [*replies, answer()])
    (workspace / "src").mkdir()
    (workspace / "src/a.py").write_text("a = 1\n")
    if before is not None:
        before(agent, provider, workspace)
    register(agent.holds)
    holds = go_on_at_each_hold(agent)
    await agent.set_hold_rules([{"id": "r1", **rule}])
    report = await agent.run_task("work")
    session.close()
    return report, holds


async def test_fence_holds_through_the_gate(tmp_path):
    replies = [call("write", {"path": "src/b.py", "content": "b"}, "w1"),
               call("shell", {"command": "./deploy.sh"}, "d1")]  # fmt: skip
    report, holds = await run_with(tmp_path, {"kind": "fence", "subject": "files"}, replies)
    assert report["stop"] == "completed", report
    assert [(hold["call_id"], hold["by"], hold["why"]) for hold in holds] == [
        ("d1", "fence", "held at your fence: ./deploy.sh reaches outside")
    ]


async def test_new_holds_through_the_gate(tmp_path):
    replies = [call("read", {"path": "src/a.py"}, "r1"),
               call("write", {"path": "src/a.py", "content": "a = 2\n"}, "w1"),
               call("write", {"path": "src/b.py", "content": "b"}, "w2")]  # fmt: skip
    report, holds = await run_with(tmp_path, {"kind": "new", "subject": "files"}, replies)
    assert report["stop"] == "completed", report
    assert [(hold["call_id"], hold["why"]) for hold in holds] == [
        ("w2", "held: a change to src/b.py, which this task has not read")
    ]


async def test_budget_context_holds_through_the_gate(tmp_path):
    def small_window(agent, provider, workspace):
        provider.capabilities = lambda: {
            "tool_calls": True,
            "streaming": True,
            "context_window": 100,
        }

    replies = [call("read", {"path": "src/a.py"}, "r1")]
    report, holds = await run_with(
        tmp_path, {"kind": "budget_context", "value": 50}, replies, before=small_window
    )
    assert report["stop"] == "completed", report
    # The first gate point that knows the context is the call of the first reply.
    assert [(hold["point"], hold["call_id"], hold["by"]) for hold in holds] == [
        ("call", "r1", "budget")
    ]
    assert holds[0]["why"] == "held: the context is 100% full (your limit: 50%)"


async def test_untested_holds_through_the_gate(tmp_path):
    replies = [call("write", {"path": "src/n.py", "content": "n = 1\n"}, "w1"),
               call("write", {"path": "src/b.py", "content": "b = 1\n"}, "w2"),
               call("write", {"path": "src/c.py", "content": "c = 1\n"}, "w3")]  # fmt: skip
    report, holds = await run_with(tmp_path, {"kind": "untested", "value": 2}, replies)
    assert report["stop"] == "completed", report
    assert [(hold["call_id"], hold["by"]) for hold in holds] == [("w3", "untested")]


def failing_script(agent, provider, workspace):
    (workspace / "run_tests.sh").write_text("exit 1\n")


async def test_a_test_run_behind_cd_that_fails_twice_holds_through_the_gate(tmp_path):
    tests = "cd src && sh ../run_tests.sh"
    replies = [call("shell", {"command": tests}, "t1"),
               call("shell", {"command": tests}, "t2"),
               call("read", {"path": "src/a.py"}, "r1")]  # fmt: skip
    rule = {"kind": "fails", "value": 2}
    report, holds = await run_with(tmp_path, rule, replies, before=failing_script)
    assert report["stop"] == "completed", report
    assert [(hold["by"], hold["rule"]) for hold in holds] == [("rule", "r1")]


async def test_a_line_whose_status_says_nothing_of_the_tests_never_counts_as_a_failed_run(tmp_path):
    untold = "sh run_tests.sh | cat; exit 1"
    replies = [call("shell", {"command": untold}, "t1"),
               call("shell", {"command": untold}, "t2"),
               call("read", {"path": "src/a.py"}, "r1")]  # fmt: skip
    rule = {"kind": "fails", "value": 2}
    report, holds = await run_with(tmp_path, rule, replies, before=failing_script)
    assert report["stop"] == "completed", report
    assert holds == []


async def test_a_passing_test_run_behind_cd_settles_what_waits_for_one(tmp_path):
    def passing_script(agent, provider, workspace):
        (workspace / "run_tests.sh").write_text("exit 0\n")

    replies = [call("write", {"path": "src/n.py", "content": "n = 1\n"}, "w1"),
               call("write", {"path": "src/b.py", "content": "b = 1\n"}, "w2"),
               call("shell", {"command": "cd src\nsh ../run_tests.sh"}, "t1"),
               call("write", {"path": "src/c.py", "content": "c = 1\n"}, "w3")]  # fmt: skip
    rule = {"kind": "untested", "value": 2}
    report, holds = await run_with(tmp_path, rule, replies, before=passing_script)
    assert report["stop"] == "completed", report
    assert holds == []


async def test_sign_holds_through_the_gate(tmp_path):
    failing = "python3 -c 'import sys; sys.exit(1)'"
    replies = [call("read", {"path": "src/a.py"}, "r1"),
               call("write", {"path": "src/a.py", "content": "a = 2\n"}, "w1"),
               call("shell", {"command": failing}, "t1"),
               call("read", {"path": "src/a.py"}, "r2"),
               call("write", {"path": "src/a.py", "content": "a = 3\n"}, "w2"),
               call("shell", {"command": failing}, "t2"),
               call("read", {"path": "src/a.py"}, "r3")]  # fmt: skip
    report, holds = await run_with(tmp_path, {"kind": "sign"}, replies)
    assert report["stop"] == "completed", report
    assert [hold["by"] for hold in holds] == ["rule"]
    assert holds[0]["why"].startswith("held: it is slipping · ")
