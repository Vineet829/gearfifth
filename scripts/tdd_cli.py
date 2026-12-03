#!/usr/bin/env python3
"""Test TDD through the real CLI, real files and Python's real test runner.

The model is a local scripted HTTP fixture. No provider credentials are used.
"""

import argparse
import json
import shlex
import shutil
import subprocess
import sys
from contextlib import contextmanager
from pathlib import Path

from features_cli import fixture

# Fixture projects run `python3` through Gear Fifth's shell tool. Gear Fifth leaves
# its own environment's folder out of a command's PATH, so their PATH starts with
# a folder of their own whose `python3` runs the interpreter running this suite
# (the checkout's .venv); `python3` has pytest whatever the caller's PATH holds.
PYTHON_BIN = Path(sys.executable).parent


BROKEN = "def add(a, b):\n    return a - b\n"
FIXED = "def add(a, b):\n    return a + b\n"
TEST = (
    "import unittest\nfrom calc import add\n\n"
    "class Addition(unittest.TestCase):\n"
    "    def test_add(self):\n        self.assertEqual(add(2, 3), 5)\n"
)
CYCLE = (
    "tdd_cycle",
    {
        "behavior": "add returns the sum",
        "runner": "unittest",
        "test_file": "test_calc.py",
        "cwd": ".",
    },
)
RUN = ("shell", {"command": "python3 -B -m unittest -- test_calc.py", "cwd": "."})
VERIFY = (
    "shell",
    {
        "command": RUN[1]["command"] + " && python3 -B -m unittest discover -s . -p '*test*.py'",
        "cwd": ".",
    },
)
WRITE = ("write", {"path": "test_calc.py", "content": TEST})
EDIT = ("edit", {"path": "calc.py", "old": "return a - b", "new": "return a + b"})
WRONG = ("edit", {"path": "calc.py", "old": "return a - b", "new": "return a * b"})


@contextmanager
def tdd_fixture(binary):
    with fixture(binary) as f:
        tools = f.home / "project-tools"
        tools.mkdir()
        (tools / "python3").write_text(f'#!/bin/sh\nexec {shlex.quote(sys.executable)} "$@"\n')
        (tools / "python3").chmod(0o755)
        f.env["PATH"] = f"{tools}:/usr/bin:/bin"
        yield f


def require_python():
    python3 = PYTHON_BIN / "python3"
    check = subprocess.run([python3, "-c", "import pytest"], capture_output=True)
    assert check.returncode == 0, (
        f"{python3} must exist and have pytest: run the suite with the checkout's "
        ".venv/bin/python after bash scripts/install.sh"
    )


def kinds(f):
    return [event["kind"] for event in f.events()]


def stops(f):
    return [kind["stop"] for kind in kinds(f) if kind["type"] == "turn_ended"]


def last_result(body):
    return [m["content"] for m in body["messages"] if m["role"] == "tool"][-1]


def script(f, steps, final="Done."):
    replies = iter(steps)

    def respond(body):
        assert any(t["function"]["name"] == "tdd_cycle" for t in body["tools"])
        step = next(replies, final)
        return step(body) if callable(step) else ([step] if isinstance(step, tuple) else step)

    f.server.respond = respond


def happy_and_resume(binary):
    with tdd_fixture(binary) as f:
        source = f.project / "calc.py"
        source.write_text(BROKEN)

        def cycle(body):
            assert "TDD" in last_result(body), last_result(body)
            assert source.read_text() == BROKEN
            return [CYCLE]

        def write(body):
            reply = json.loads(last_result(body))
            assert reply["command"] == RUN[1]["command"] and reply["cwd"] == ".", reply
            assert reply["verification_command"] == VERIFY[1]["command"], reply
            return [WRITE]

        def run_red(body):
            assert "registered test command" in last_result(body)
            assert not (f.project / "outside-cycle.txt").exists()
            return [RUN]

        def weaken(body):
            assert "FAILED (failures=1)" in last_result(body), last_result(body)
            assert "implement the change" in last_result(body)
            return [
                ("edit", {"path": "test_calc.py", "old": "add(2, 3), 5", "new": "add(2, 3), -1"})
            ]

        def implement(body):
            assert "unchanged" in last_result(body)
            assert (f.project / "test_calc.py").read_text() == TEST
            return [WRONG]

        def still_red(body):
            # Gear Fifth ran verification itself after the edit; the test still fails.
            assert "Gear Fifth ran" in last_result(body), last_result(body)
            assert "implement the change" in last_result(body)
            return [CYCLE]

        def fix(body):
            assert "Finish this TDD cycle" in last_result(body)
            return [("edit", {"path": "calc.py", "old": "return a * b", "new": "return a + b"})]

        def done(body):
            assert "tests pass" in last_result(body), last_result(body)
            assert "each change is needed: calc.py: add" in last_result(body)
            return "Added the regression, observed its failure, fixed addition and passed the test."

        script(
            f,
            [
                EDIT,
                cycle,
                write,
                ("shell", {"command": "touch outside-cycle.txt", "cwd": "."}),
                run_red,
                weaken,
                implement,
                still_red,
                fix,
                done,
            ],
        )
        result = f.run("--mode", "tdd", "feature-tdd @calc.py", input="y\n" * 20)
        assert source.read_text() == FIXED
        assert stops(f) == ["completed"], kinds(f)
        executions = [
            k["result"]
            for k in kinds(f)
            if k["type"] == "tool_finished" and "exit_code" in k["result"]
        ]
        # Gear Fifth's red run, the explicit red run, then Gear Fifth's verification after each edit.
        assert [r["exit_code"] for r in executions] == [1, 1, 1, 0], executions
        assert "tdd" in result.stderr and "tests pass" in result.stderr

        # An old passing test/session grants no production-edit access on a fresh task.
        script(f, [("edit", {"path": "calc.py", "old": "a + b", "new": "a * b"})])
        f.run("--mode", "tdd", "--continue", input="feature-tdd-resumed\n/quit\n")
        assert source.read_text() == FIXED
        assert stops(f) == ["completed", "error"], stops(f)
        assert "TDD is unfinished" in json.dumps(kinds(f))
        print(
            "PASS: Test-first, red, frozen test, green, shell gate and fresh TDD state after resume"
        )


def incomplete_cannot_finish(binary):
    with tdd_fixture(binary) as f:
        (f.project / "calc.py").write_text(BROKEN)
        script(f, [CYCLE, WRITE, RUN, WRONG])
        result = f.run(
            "--mode", "tdd", "feature-tdd-incomplete @calc.py", input="y\n" * 20, success=False
        )
        assert result.returncode != 0
        assert stops(f) == ["error"]
        assert "TDD is unfinished" in result.stderr
        assert len(f.server.requests) == 6, "Only one completion reminder is allowed"
        print("PASS: Implementation without a green test cannot finish successfully")


def stale_evidence(binary, change_test):
    with tdd_fixture(binary) as f:
        source = f.project / "calc.py"
        source.write_text(BROKEN)

        def change(_body):
            if change_test:
                (f.project / "test_calc.py").write_text(TEST + "# changed by the user\n")
                return [EDIT]
            source.write_text(FIXED + "# changed after the run\n")
            return "Done."

        steps = [CYCLE, WRITE, RUN]
        if not change_test:
            steps += [EDIT, VERIFY]
        script(f, steps + [change])
        result = f.run(
            "--mode", "tdd", "feature-tdd-stale @calc.py", input="y\n" * 20, success=False
        )
        assert result.returncode != 0 and stops(f) == ["error"]
        if change_test:
            assert source.read_text() == BROKEN
            assert "earlier evidence is no longer valid" in json.dumps(kinds(f))
        else:
            assert source.read_text().endswith("# changed after the run\n")
        print(
            "PASS: External changes invalidate "
            + ("red test evidence" if change_test else "green implementation evidence")
        )


def invalid_runs(binary, reason):
    with tdd_fixture(binary) as f:
        (f.project / "calc.py").write_text(BROKEN)
        test = {
            "empty": "import unittest\n",
            "passing": TEST.replace("add(2, 3), 5", "add(2, 3), -1"),
            "timeout": TEST.replace(
                "import unittest", "import unittest\nimport time\ntime.sleep(1)"
            ),
        }[reason]
        run = RUN if reason != "timeout" else ("shell", {**RUN[1], "timeout_ms": 50})
        if reason == "timeout":
            f.configure(limits={"command_timeout_ms": 50})
        script(f, [CYCLE, ("write", {"path": "test_calc.py", "content": test}), run, EDIT])
        result = f.run(
            "--mode", "tdd", "feature-tdd-invalid @calc.py", input="y\n" * 20, success=False
        )
        assert result.returncode != 0 and stops(f) == ["error"]
        assert (f.project / "calc.py").read_text() == BROKEN
        assert "demonstrate a failing test" in json.dumps(kinds(f))
        print(f"PASS: {reason} test run does not unlock production edits")


def read_only(binary):
    with tdd_fixture(binary) as f:
        script(
            f, ["TDD means writing and running a failing test before implementing the behavior."]
        )
        f.run("--mode", "tdd", "feature-tdd-question")
        assert stops(f) == ["completed"]
        print("PASS: A read-only answer does not require a test cycle")


def full_suite_required(binary):
    with tdd_fixture(binary) as f:
        source = BROKEN + "\ndef subtract(a, b):\n    return a - b\n"
        (f.project / "calc.py").write_text(source)
        existing = (
            "import unittest\nfrom calc import subtract\n"
            "class Subtraction(unittest.TestCase):\n"
            "    def test_subtract(self): self.assertEqual(subtract(7, 2), 5)\n"
        )
        (f.project / "test_existing.py").write_text(existing)
        changed = FIXED + "\ndef subtract(a, b):\n    return a + b\n"
        script(f, [CYCLE, WRITE, RUN, ("write", {"path": "calc.py", "content": changed}), RUN])
        f.run("--mode", "tdd", "feature-tdd-suite @calc.py", input="y\n" * 20, success=False)
        assert stops(f) == ["error"], "A focused pass must not complete an unverified project"
        assert (f.project / "test_existing.py").read_text() == existing
        print("PASS: A focused passing test cannot complete a project with unverified regressions")


def suite_regression_and_repair(binary):
    with tdd_fixture(binary) as f:
        (f.project / "calc.py").write_text(BROKEN + "\ndef subtract(a, b):\n    return a - b\n")
        existing = (
            "import unittest\nfrom calc import subtract\n"
            "class Subtraction(unittest.TestCase):\n"
            "    def test_subtract(self): self.assertEqual(subtract(7, 2), 5)\n"
        )
        (f.project / "test_existing.py").write_text(existing)
        changed = FIXED + "\ndef subtract(a, b):\n    return a + b\n"

        def repair(body):
            assert "FAILED (failures=1)" in last_result(body), last_result(body)
            assert "implement the change" in last_result(body)
            return [
                (
                    "edit",
                    {
                        "path": "calc.py",
                        "old": "def subtract(a, b):\n    return a + b",
                        "new": "def subtract(a, b):\n    return a - b",
                    },
                )
            ]

        script(
            f,
            [
                CYCLE,
                WRITE,
                RUN,
                ("write", {"path": "calc.py", "content": changed}),
                VERIFY,
                repair,
                VERIFY,
            ],
        )
        f.run("--mode", "tdd", "feature-tdd-suite-repair @calc.py", input="y\n" * 20)
        assert stops(f) == ["completed"]
        assert (f.project / "test_existing.py").read_text() == existing
        assert (f.project / "test_calc.py").read_text() == TEST
        print(
            "PASS: Full-suite regression is observed, repaired and verified without weakening either test"
        )


def other_runner(binary, runner):
    with tdd_fixture(binary) as f:
        if runner == "node":
            executable = shutil.which("node")
            assert executable, "Node is required for the Node TDD fixture"
            source, name = "calc.mjs", "add.test.mjs"
            initial = "export function add(a,b) { return a - b; }\n"
            test = (
                "import test from 'node:test';\nimport assert from 'node:assert/strict';\n"
                "import {add} from './calc.mjs';\ntest('addition', () => assert.equal(add(2,3),5));\n"
            )
            command = f"node --test ./{name}"
            suite = "node --test"
            f.env["PATH"] = str(Path(executable).parent) + ":" + f.env["PATH"]
        else:
            source, name = "calc.py", "test_calc.py"
            initial = BROKEN
            test = "from calc import add\ndef test_add():\n    assert add(2,3) == 5\n"
            command = f"python3 -B -m pytest ./{name}"
            suite = "python3 -B -m pytest"
        (f.project / source).write_text(initial)
        steps = [
            (
                "tdd_cycle",
                {
                    "behavior": "add returns the sum",
                    "runner": runner,
                    "test_file": name,
                    "cwd": ".",
                },
            ),
            ("write", {"path": name, "content": test}),
            ("shell", {"command": command, "cwd": "."}),
            ("edit", {"path": source, "old": "a - b", "new": "a + b"}),
            ("shell", {"command": command + " && " + suite, "cwd": "."}),
        ]
        script(f, steps)
        f.run("--mode", "tdd", f"feature-tdd-{runner} @{source}", input="y\n" * 20)
        assert stops(f) == ["completed"]
        assert (f.project / name).read_text() == test
        executions = [
            k["result"]
            for k in kinds(f)
            if k["type"] == "tool_finished" and "exit_code" in k["result"]
        ]
        assert executions[0]["exit_code"] != 0 and executions[-1]["exit_code"] == 0
        assert "full suite verified" in executions[-1]["output"]
        print(f"PASS: Real {runner} red -> implementation -> focused and full-suite verification")


def multiple_cycles_and_refactor(binary):
    with tdd_fixture(binary) as f:
        f.configure(limits={"max_task_duration_ms": 10000})
        (f.project / "calc.py").write_text(BROKEN)
        second = (
            TEST.replace("add", "multiply")
            .replace("Addition", "Multiplication")
            .replace("), 5", "), 6")
        )
        cycle = (
            "tdd_cycle",
            {
                "behavior": "multiply returns the product",
                "runner": "unittest",
                "test_file": "test_multiply.py",
                "cwd": ".",
            },
        )
        command = "python3 -B -m unittest -- test_multiply.py"
        run = ("shell", {"command": command, "cwd": "."})
        verify = (
            "shell",
            {
                "command": command + " && python3 -B -m unittest discover -s . -p '*test*.py'",
                "cwd": ".",
            },
        )
        script(
            f,
            [
                CYCLE,
                WRITE,
                RUN,
                EDIT,
                VERIFY,
                cycle,
                ("write", {"path": "test_multiply.py", "content": second}),
                run,
                (
                    "write",
                    {
                        "path": "calc.py",
                        "content": FIXED + "\ndef multiply(a, b):\n    return a * b\n",
                    },
                ),
                verify,
                ("edit", {"path": "calc.py", "old": "a * b", "new": "b * a"}),
                "Done.",
            ],
        )
        f.run("--mode", "tdd", "feature-tdd-multiple @calc.py", input="y\n" * 20)
        assert stops(f) == ["completed"]
        assert (f.project / "test_calc.py").read_text() == TEST
        assert (f.project / "test_multiply.py").read_text() == second
        progress = [k for k in kinds(f) if k["type"] == "tdd_progress"]
        # Gear Fifth verifies after each code edit, so the refactor is checked without a reminder:
        # two green runs per cycle (Gear Fifth's and the explicit one) plus one after the refactor.
        assert sum("full suite verified" in k["message"] for k in progress) == 5
        assert sum(k["model_feedback"] for k in progress) == 0
        print(
            "PASS: Two test cycles, refactoring and completion reminder all preserve tests and reverify the suite"
        )


def rust_new_api(binary):
    # Use the installed compiler directly so the fixture's temporary HOME needs
    # neither a rustup configuration nor access to Cargo credentials.
    rustup = shutil.which("rustup")
    cargo = (
        subprocess.check_output([rustup, "which", "cargo"], text=True).strip()
        if rustup
        else shutil.which("cargo")
    )
    assert cargo, "Cargo is required for the Rust TDD fixture"
    with tdd_fixture(binary) as f:
        f.env["PATH"] = str(Path(cargo).parent) + ":" + f.env["PATH"]
        f.configure(limits={"max_task_duration_ms": 10000})
        (f.project / "src").mkdir()
        (f.project / "tests").mkdir()
        (f.project / "Cargo.toml").write_text(
            '[package]\nname="calc"\nversion="0.1.0"\nedition="2024"\n'
        )
        (f.project / "src/lib.rs").write_text("// New API goes here.\n")
        test = "use calc::add;\n#[test]\nfn adds() { assert_eq!(add(2, 3), 5); }\n"
        run = ("shell", {"command": "cargo test --offline --test add", "cwd": "."})
        verify = (
            "shell",
            {"command": "cargo test --offline --test add && cargo test --offline", "cwd": "."},
        )

        def implement(body):
            assert "error[E0432]" in last_result(body), last_result(body)
            assert "implement the change" in last_result(body)
            return [
                (
                    "edit",
                    {
                        "path": "src/lib.rs",
                        "old": "// New API goes here.",
                        "new": "pub fn add(a: i32, b: i32) -> i32 { a + b }",
                    },
                )
            ]

        def done(body):
            assert "1 passed" in last_result(body) and "tests pass" in last_result(body)
            return "Implemented add after a failing test, then verified the test passes."

        script(
            f,
            [
                (
                    "tdd_cycle",
                    {
                        "behavior": "add returns the sum",
                        "runner": "cargo",
                        "test_file": "tests/add.rs",
                        "cwd": ".",
                    },
                ),
                ("write", {"path": "tests/add.rs", "content": test}),
                run,
                implement,
                verify,
                done,
            ],
        )
        f.run("--mode", "tdd", "feature-tdd-rust @src/lib.rs", input="y\n" * 20)
        assert stops(f) == ["completed"]
        assert (f.project / "tests/add.rs").read_text() == test
        executions = [
            k["result"]
            for k in kinds(f)
            if k["type"] == "tool_finished" and "exit_code" in k["result"]
        ]
        assert [r["exit_code"] for r in executions] == [101, 101, 0, 0], executions
        print("PASS: Real Cargo test references a missing API, unlocks implementation, then passes")


def main():
    cases = {
        "happy-and-resume": happy_and_resume,
        "incomplete": incomplete_cannot_finish,
        "stale-test": lambda binary: stale_evidence(binary, True),
        "stale-implementation": lambda binary: stale_evidence(binary, False),
        "empty-run": lambda binary: invalid_runs(binary, "empty"),
        "passing-run": lambda binary: invalid_runs(binary, "passing"),
        "timeout-run": lambda binary: invalid_runs(binary, "timeout"),
        "read-only": read_only,
        "rust": rust_new_api,
        "full-suite": full_suite_required,
        "suite-repair": suite_regression_and_repair,
        "pytest": lambda binary: other_runner(binary, "pytest"),
        "node": lambda binary: other_runner(binary, "node"),
        "multiple-cycles": multiple_cycles_and_refactor,
    }
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", default=".venv/bin/gearfifth")
    parser.add_argument("--case", choices=["all", *cases], default="all")
    args = parser.parse_args()
    binary = str(Path(args.binary).resolve(strict=True))
    require_python()
    for name, case in cases.items():
        if args.case in ("all", name):
            case(binary)


if __name__ == "__main__":
    main()
