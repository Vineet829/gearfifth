"""Track's chapters, files board and "Still open" (SPEC-2, section 3), from
hand-written step facts."""

import time
from dataclasses import replace

from gearfifth.activity import Board, clock
from gearfifth.activity_chapters import board, chapters, still_open
from gearfifth.signs import StepFact, is_test_run

S = 1000  # one second, in ms


def read(id, path, at, length=2 * S):
    return StepFact(
        id, "read", key=f"read {path}", tool="read", subject=path, start_ms=at,
        end_ms=at + length, effects=("read",),
    )  # fmt: skip


def edit(id, path, at, *, added=1, removed=0, new=False, length=2 * S, tool="edit"):
    return StepFact(
        id, "edit", key=f"{tool} {path}", tool=tool, subject=path, start_ms=at,
        end_ms=at + length, added=added, removed=removed, new_file=new, effects=("write",),
        can_undo=True,
    )  # fmt: skip


def run(id, command, at, *, ok=True, length=5 * S, running=False, flags=(), can_undo=True):
    return StepFact(
        id, "run", key=f"shell {command}", tool="shell", subject=command, start_ms=at,
        end_ms=None if running else at + length,
        state="running" if running else "done" if ok else "failed",
        exit_code=None if running else 0 if ok else 1, is_test=is_test_run(command),
        effects=("execute",), flags=flags, can_undo=can_undo,
    )  # fmt: skip


def asked(id, command, at, answer="yes", length=5 * S):
    """A question, as StepFact says it: no tool; its subject is what it asks about."""
    return StepFact(
        id, "you", key=f"shell {command}", subject=command, start_ms=at, end_ms=at + length,
        asked=True, answer=answer,
    )  # fmt: skip


def think(id, at, length=2 * S, flags=()):
    return StepFact(id, "think", start_ms=at, end_ms=at + length, flags=flags)


def titles(rows):
    return [(chapter.mark, chapter.title) for chapter in rows]


def example_task():
    """A of SPEC-2 at 0:41: looked around, changed names.py and parser.md, asked
    about pytest -q at 0:30, which runs from 0:36."""
    return (
        read("r1", "src/parser/core.py", 0, 3 * S),
        read("r2", "tests/test_parser.py", 3 * S, 3 * S),
        think("t1", 6 * S),
        edit("e1", "src/parser/names.py", 8 * S, added=14, removed=9, length=4 * S),
        think("t2", 12 * S, 6 * S),
        edit("e2", "docs/parser.md", 18 * S, added=18, new=True, length=4 * S, tool="write"),
        think("t3", 22 * S, 8 * S),
        asked("q1", "pytest -q", 30 * S, length=6 * S),
        run("p1", "pytest -q", 36 * S, running=True),
    )


def test_the_example_task_has_three_chapters_by_the_kind_of_work():
    rows = chapters(example_task(), now_ms=41 * S)
    assert titles(rows) == [
        ("✓", "Looking around"),
        ("✓", "First change"),
        ("⚙", "Running the tests"),
    ]
    looking, change, tests = rows
    assert (looking.at_ms, looking.duration_ms) == (0, 8 * S)
    assert (change.at_ms, change.duration_ms) == (8 * S, 22 * S)
    assert (tests.at_ms, tests.duration_ms, tests.open) == (30 * S, 11 * S, True)
    # The newest closed chapter says its counts; the open one, its steps.
    assert [line.text for line in change.lines] == ["names.py +14 −9 · parser.md new +18"]
    assert [(line.at_ms, line.text, line.running) for line in tests.lines] == [
        (30 * S, "You said yes to pytest -q", False),
        (36 * S, "Running pytest -q", True),
    ]
    assert looking.lines == () and tests.step_ids == ("q1", "p1")


def test_the_example_task_s_files_board_and_what_is_still_open():
    facts = example_task()
    assert board(facts) == Board(
        looked=("core.py", "test_parser.py"),
        changed=(),
        checked=("⚙ names.py",),
        settled=("◦ parser.md",),
        oldest_change_ms=8 * S,
    )
    assert still_open(facts) == ("▓ names.py untested since 0:08",)
    done = (*facts[:-1], run("p1", "pytest -q", 36 * S), think("t4", 41 * S, flags=("reply",)))
    assert board(done, done=True).settled == ("names.py", "◦ parser.md")
    assert still_open(done) == ()


def test_a_chapter_under_three_seconds_joins_its_neighbour():
    facts = (
        edit("e1", "a.py", 0, length=4 * S),
        read("r1", "b.py", 4 * S, length=2 * S),
        edit("e2", "a.py", 6 * S, length=4 * S),
        run("p1", "pytest -q", 10 * S),
    )
    rows = chapters(facts, now_ms=20 * S)
    assert titles(rows) == [("✓", "First change"), ("✓", "Running the tests")]
    assert rows[0].step_ids == ("e1", "r1", "e2") and rows[0].duration_ms == 10 * S


def test_each_title_follows_the_work_before_it():
    facts = (
        read("r1", "a.py", 0, 4 * S),
        edit("e1", "a.py", 4 * S, length=4 * S),
        run("p1", "pytest -q", 8 * S, ok=False),
        edit("e2", "a.py", 13 * S, length=4 * S),
        run("p2", "pytest -q", 17 * S, ok=False),
        read("r2", "b.py", 22 * S, 4 * S),
        edit("e3", "b.py", 26 * S, length=4 * S),
        run("p3", "pytest -q", 30 * S),
    )
    rows = chapters(facts, now_ms=35 * S)
    assert titles(rows) == [
        ("✓", "Looking around"),
        ("✓", "First change"),
        ("✗", "The test run failed"),
        ("✓", "Fixing it"),
        ("✗", "Failed again"),
        ("✓", "Looking again"),
        ("✓", "Fixing it"),
        ("✓", "The tests pass now"),
    ]
    helper = StepFact(
        "h1", "run", key="task find callers", tool="task", subject="Find the callers",
        start_ms=20 * S, end_ms=30 * S, flags=("helper",),
    )  # fmt: skip
    later = (
        edit("e1", "a.py", 0, length=4 * S),
        run("p1", "pytest -q", 4 * S),
        edit("e2", "c.py", 9 * S, length=4 * S),
        run("m1", "npm run build", 13 * S),
        helper,
        # The subagent's own steps stay in its chapter.
        StepFact(
            "h2",
            "read",
            key="read x.py",
            tool="read",
            subject="src/x.py",
            start_ms=22 * S,
            end_ms=24 * S,
            flags=("helper",),
        ),  # fmt: skip
        think("t9", 30 * S, 5 * S, flags=("reply",)),
    )
    assert titles(chapters(later, now_ms=35 * S)) == [
        ("✓", "First change"),
        ("✓", "Running the tests"),
        ("✓", "More changes"),
        ("✓", "Running commands"),
        ("✓", "Helper: Find the callers"),
        ("✓", "Writing the reply"),
    ]


def cycle_task(rounds=40, steps=300):
    """A long task: a look around, then rounds of edits and a cargo test that fails
    until the last round, which is still testing."""
    facts, at, n = [read("r0", "src/lib.rs", 0, 60 * S)], 60 * S, 0
    per_round = max(1, (steps - 1) // rounds - 1)
    for round_ in range(rounds):
        for _ in range(per_round):
            facts.append(edit(f"e{n}", f"src/m{n % 30}.rs", at, length=20 * S))
            at, n = at + 20 * S, n + 1
        last = round_ == rounds - 1
        facts.append(run(f"c{round_}", "cargo test", at, ok=round_ in {4}, running=last))
        at += 60 * S
    return tuple(facts), at


def test_a_long_task_groups_its_chapters_into_rounds_and_keeps_twelve_rows():
    facts, now = cycle_task()
    assert len(facts) >= 280
    started = time.perf_counter()
    rows = chapters(facts, now_ms=now)
    shelves = board(facts)
    opened = still_open(facts, jobs=("npm run dev",))
    took = time.perf_counter() - started
    assert took < 0.25, took
    assert 2 <= len(rows) <= 12
    assert rows[0].title == "Looking around"
    assert rows[1].title.startswith("Rounds 1–") and rows[1].mark == "✗"
    assert rows[1].title.endswith("· 1 passed")
    assert rows[-1].open and rows[-1].title == "Round 40 · testing" and rows[-1].mark == "⚙"
    assert [row.title for row in rows[-4:-1]] == [
        "Round 37 failed",
        "Round 38 failed",
        "Round 39 failed",
    ]
    # The board groups many names by folder; Still open names the failing run, the
    # untested files and the background command.
    assert shelves.checked == ("⚙ src/ 30",) and shelves.changed == ()
    first_failure = next(fact for fact in facts if fact.id == "c5")
    assert opened == (
        f"✗ cargo test: no pass since {clock(first_failure.start_ms)}",
        f"▓ 30 code files untested · oldest {clock(shelves.oldest_change_ms)}",
        "█ npm run dev runs in the background",
    )


def test_a_failed_run_sends_its_files_back_and_docs_settle_without_a_test():
    facts = (
        edit("e1", "a.py", 0),
        edit("e2", "README.md", 2 * S),
        run("p1", "pytest -q", 4 * S, ok=False),
    )
    shelves = board(facts)
    assert shelves.changed == ("✗ a.py",) and shelves.settled == ("◦ README.md",)
    assert still_open(facts) == ("✗ pytest -q: no pass since 0:04", "▓ a.py untested since 0:00")
    # A pass checks it; a plan item done (or the task's end) settles it.
    passed = (*facts, run("p2", "pytest -q", 10 * S))
    assert board(passed).checked == ("a.py",)
    plan = StepFact("u", "other", tool="update_plan", start_ms=16 * S, flags=("plan_done",))
    assert board((*passed, plan)).settled == ("a.py", "◦ README.md")


def test_a_run_whose_status_says_nothing_of_the_tests_passes_and_fails_nothing():
    edited = edit("e1", "a.py", 0, length=4 * S)
    untold = {"pass_told": False, "fail_told": False}
    for ok in (True, False):
        ran = replace(run("p1", "pytest -q | tail", 4 * S, ok=ok), **untold)
        rows = chapters((edited, ran), now_ms=9 * S)
        assert titles(rows) == [("✓", "First change"), ("✓", "Running the tests")]
        assert board((edited, ran)).changed == ("a.py",)
        assert "▓ a.py untested since 0:00" in still_open((edited, ran))


def test_a_command_that_failed_is_not_called_a_test_run():
    facts = (
        edit("e1", "a.py", 0, length=4 * S),
        run("m1", "npm run build", 4 * S, ok=False),
        edit("e2", "a.py", 9 * S, length=4 * S),
        run("m2", "npm run build", 13 * S),
    )
    assert titles(chapters(facts, now_ms=18 * S)) == [
        ("✓", "First change"),
        ("✗", "A command failed"),
        ("✓", "Fixing it"),
        ("✓", "It passes now"),
    ]


def test_still_open_names_a_change_that_cannot_be_undone():
    facts = (run("1", "rm -rf build", 0, can_undo=False),)
    assert still_open(facts) == ("! rm -rf build cannot be undone",)


def test_a_question_or_a_model_turn_never_passes_a_run_or_changes_the_board():
    """A fact of kind "you" or "think" is no command, edit or read, whatever its tool."""
    facts = (edit("e1", "a.py", 0), run("p1", "pytest -q", 4 * S, ok=False))
    for kind in ("you", "think"):
        posing = (
            StepFact(
                "q", kind, key="shell pytest -q", tool="shell", subject="pytest -q",
                start_ms=10 * S, end_ms=11 * S, state="done", exit_code=0, is_test=True,
            ),
            StepFact("x", kind, tool="edit", subject="b.py", start_ms=12 * S, end_ms=13 * S),
            StepFact("y", kind, tool="read", subject="c.py", start_ms=14 * S, end_ms=15 * S),
        )  # fmt: skip
        assert still_open((*facts, *posing)) == still_open(facts), kind
        assert board((*facts, *posing)) == board(facts), kind
