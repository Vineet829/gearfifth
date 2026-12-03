"""Pytest results used by the TDD gate reflect the outcome of actual tests."""

import pytest
from test_core import answer, call, project_python, setup
from test_tdd import setup as tdd_state

from gearfifth.protocol import GearFifthError, tool_result


@pytest.mark.parametrize("exit_code", [2, 5])
def test_pytest_collection_diagnostics_do_not_establish_red(tmp_path, exit_code):
    state, run, edit, _, _, _ = tdd_state(tmp_path)
    observation = tool_result(
        "run",
        "Importing the historical report: 1 failed record",
        status="failed",
        exit_code=exit_code,
    )
    state.after(run, observation, state.before(run))
    with pytest.raises(GearFifthError, match="failing test"):
        state.before(edit)


@pytest.mark.asyncio
async def test_reverted_unit_with_no_collected_pytest_test_is_inconclusive(tmp_path, monkeypatch):
    project_python(tmp_path, monkeypatch)
    before = "def total(a, b):\n    return a - b\n\n\ndef allow_archived():\n    return False\n"
    after = before.replace("a - b", "a + b").replace("False", "True")
    test = "from calc import total\n\ndef test_total():\n    assert total(2, 3) == 5\n"
    select = (
        "def pytest_collection_modifyitems(items):\n"
        "    from calc import total, allow_archived\n"
        "    if total(2, 3) == 5 and not allow_archived():\n"
        "        items.clear()\n"
    )
    agent, _, session, workspace, _ = setup(
        tmp_path,
        [
            call(
                "tdd_cycle",
                {
                    "behavior": "Total adds its arguments.",
                    "runner": "pytest",
                    "test_file": "test_calc.py",
                    "cwd": ".",
                },
                "cycle",
            ),
            call("write", {"path": "test_calc.py", "content": test}, "write-test"),
            call("read", {"path": "calc.py"}, "read-code"),
            call("edit", {"path": "calc.py", "old": before, "new": after}, "edit-code"),
            answer(),
            answer(),
        ],
        mode="tdd",
    )
    (workspace / "calc.py").write_text(before)
    (workspace / "conftest.py").write_text(select)
    try:
        report = await agent.run_task("Fix total using a test-first cycle.")
        assert report["stop"] == "error"
        assert not agent.tdd.verified
        assert (workspace / "calc.py").read_text() == after
        assert any(
            "pytest" in e["kind"].get("message", "") and "exit 5" in e["kind"]["message"]
            for e in session.events
            if e["kind"]["type"] == "tdd_progress"
        )
    finally:
        agent.close()
        await agent.tools.close()
        session.close()


@pytest.mark.parametrize(
    ("output", "expected"),
    [
        ("archive: 1 passed record\n1 skipped in 0.1s", (False, False)),
        ("1 passed record\n1 skipped in 0.1s", (False, False)),
        ("1 passed in earlier runs\n1 skipped in 0.1s", (False, False)),
        ("log: 2 failed\n=== 12 passed, 2 warnings in 0.12s ===", (True, False)),
        ("\x1b[31m1 failed\x1b[0m, 2 passed in 0.12s", (True, True)),
    ],
)
def test_pytest_counts_recognize_summary_lines(output, expected):
    from gearfifth.core.tdd import runner_counts

    assert runner_counts("pytest", output) == expected
