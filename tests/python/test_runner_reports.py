"""Only display complete final reports for a single test command."""

import json

import pytest

from gearfifth.command_lines import report_runner
from gearfifth.runner_reports import reported_counts, valid_counts, without_report

MIXED = {"passed": 47, "failed": 3, "skipped": 2}
SUMMARY = "3 failed, 47 passed, 2 skipped, 1 warning in 4.20s"


def counts(command, output, code=1, **flags):
    return reported_counts(report_runner(command), dict(stdout=output, exit_code=code, **flags))


@pytest.mark.parametrize("command", ["pytest", "python3 -m pytest -q", "uv run pytest", "pytest\n"])
def test_pytest_final_counts(command):
    assert counts(command, f"progress\n=== \033[31m{SUMMARY}\033[0m ===\n") == MIXED
    assert counts(command, "1 passed, 3 deselected in 0.10s", 0) == dict(
        passed=1, failed=0, skipped=0
    )


@pytest.mark.parametrize(
    "command",
    [
        "echo pytest",
        "python3 test.py",
        "pytest -q | cat",
        "pytest && pytest",
        "pytest --collect-only",
        "pytest; pytest",
        "npm test",
        "pytest || true",
    ],
)
def test_unrelated_or_compound_commands_do_not_get_pytest_counts(command):
    assert counts(command, SUMMARY) is None


@pytest.mark.parametrize(
    "output",
    [
        f"{SUMMARY}\n{SUMMARY}",
        f"{SUMMARY}\nmore",
        "3 failed, 47 passed, 2 skipped",
        "1 failed, 1 xfailed in 1.0s",
        "1 failed, 1 error in 1.0s",
        "2 failed, 1 failed in 1.0s",
        "1 passed in 0.01s",
        "1 FAILED in 0.01s",
        "2 failed in 0.1s (partial)",
    ],
)
def test_ambiguous_partial_or_inconsistent_summaries_are_omitted(output):
    assert counts("pytest", output) is None


@pytest.mark.parametrize(
    "flags",
    [
        {"truncated": True},
        {"timed_out": True},
        {"cancelled": True},
        {"capture_complete": False},
        {"stderr": "1 passed in 0.01s"},
        {"code": 0},
        {"code": 2},
        {"code": None},
    ],
)
def test_incomplete_runs_and_exit_mismatches_are_omitted(flags):
    assert counts("pytest", SUMMARY, **flags) is None


@pytest.mark.parametrize("marker", ["#", "ℹ"])
def test_complete_node_test_footer(marker):
    fields = (
        "tests 52",
        "suites 0",
        "pass 47",
        "fail 3",
        "cancelled 0",
        "skipped 2",
        "todo 0",
        "duration_ms 4.2",
    )
    footer = "\n".join(f"{marker} {field}" for field in fields)
    assert counts("node --test", footer) == MIXED
    assert counts("npm test", footer, stderr=footer) is None
    assert counts("npm test", SUMMARY + "\n" + footer) is None
    excerpt = ["AssertionError", *footer.splitlines(), "exit 1"]
    assert without_report(excerpt, MIXED) == ["AssertionError", "exit 1"]
    assert counts("npm test", "> test\n> node --test\n" + footer) == MIXED
    assert counts("npm test", footer + "\n" + footer) is None
    assert counts("node --test", footer.replace("tests 52", "tests 53")) is None
    assert counts("node --test", footer.replace("todo 0", "todo 1")) is None
    assert counts("node --test", footer.replace("cancelled 0", "cancelled 1")) is None
    if marker == "ℹ":
        assert counts("node --test", footer + "\n\n✖ failing tests:\n...") == MIXED


@pytest.mark.parametrize("command", ["npx jest --json", "vitest run --reporter=json", "npm test"])
def test_complete_json_report(command):
    report = dict(
        numPassedTests=47,
        numFailedTests=3,
        numPendingTests=2,
        numTodoTests=0,
        numTotalTests=52,
        success=False,
        testResults=[{}],
    )
    assert counts(command, json.dumps(report)) == MIXED
    for change in (
        dict(numPendingTests=None),
        dict(numTotalTests=51),
        dict(numTodoTests=1),
        dict(success=True),
        dict(testResults=[]),
    ):
        assert counts(command, json.dumps({**report, **change})) is None
    assert counts(command, json.dumps(report)[:-1]) is None


def test_invalid_recorded_metadata_is_ignored():
    for change in (dict(passed=True), dict(failed=-1), dict(skipped="2"), dict(other=1)):
        assert not valid_counts({**MIXED, **change}, 1)
    assert not valid_counts(MIXED, True)
    assert not valid_counts({"passed": 0, "failed": 0, "skipped": 0}, 0)
