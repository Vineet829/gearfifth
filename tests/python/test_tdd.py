import json

import pytest

from gearfifth.core.tdd import TddState, passing_summary, runner_counts, successful_runs
from gearfifth.protocol import GearFifthError, tool_result

BEHAVIOR = "add returns the sum of two numbers"


def check_results(state, needed):
    changes = state.pending_check["changes"]
    return [(unit, needed) for change in changes for unit in change.units]


def setup(tmp_path):
    state = TddState()
    test = tmp_path / "test_calc.py"
    test.write_text("assert add(2, 3) == 5\n")
    production = tmp_path / "calc.py"
    production.write_text("a - b")
    commands = json.loads(
        state.begin(
            {
                "arguments": {
                    "behavior": BEHAVIOR,
                    "runner": "pytest",
                    "test_file": "test_calc.py",
                    "cwd": ".",
                }
            },
            tmp_path,
        )
    )
    run = {
        "call": {"id": "run", "name": "shell", "arguments": {"command": commands["command"]}},
        "effects": ["execute"],
        "cwd": str(tmp_path),
        "targets": [],
    }
    edit = {
        "call": {"name": "edit"},
        "effects": ["write"],
        "cwd": str(tmp_path),
        "targets": [{"path": str(production), "access": "modify"}],
    }
    return state, run, edit, test, production, commands


def red(state, run):
    evidence = state.before(run)
    state.after(run, tool_result("run", "1 failed", status="failed", exit_code=1), evidence)


def test_observed_red_frozen_test_and_full_suite_required(tmp_path):
    state, run, edit, test, production, commands = setup(tmp_path)
    with pytest.raises(GearFifthError, match="failing"):
        state.before(edit)
    red(state, run)
    state.before(edit)
    production.write_text("a + b")
    state.after(edit, tool_result("edit", "changed", changed_paths=[str(production)]), None)
    evidence = state.before(run)
    state.after(run, tool_result("run", "1 passed", exit_code=0), evidence)
    with pytest.raises(GearFifthError, match="unfinished"):
        state.completion()
    run["call"]["arguments"]["command"] = commands["verification_command"]
    evidence = state.before(run)
    state.after(run, tool_result("run", "1 passed\n3 passed", exit_code=0), evidence)
    assert state.phase == "verify" and state.pending_check
    with pytest.raises(GearFifthError, match="unfinished"):
        state.completion()
    state.finish_check(check_results(state, needed=True))
    state.completion()
    production.write_text("external change")
    with pytest.raises(GearFifthError):
        state.completion()


@pytest.mark.parametrize(
    "outcome",
    [
        {"output": "1 failed", "status": "failed", "exit_code": 1, "truncated": True},
        {"output": "1 failed", "status": "failed"},
        {"output": "1 failed", "status": "success", "exit_code": 0},
        {"output": "1 failed", "status": "failed", "exit_code": 1, "error": {"code": "timeout"}},
        {"output": "collection error", "status": "failed", "exit_code": 1},
        {"output": "0 passed", "status": "success", "exit_code": 0},
    ],
)
def test_incomplete_runs_do_not_unlock_writes(tmp_path, outcome):
    state, run, edit, *_ = setup(tmp_path)
    evidence = state.before(run)
    state.after(run, {"call_id": "run", **outcome}, evidence)
    with pytest.raises(GearFifthError):
        state.before(edit)


def loader_error(module, cause):
    return (
        f"E\n{'=' * 70}\nERROR: {module} (unittest.loader._FailedTest.{module})\n{'-' * 70}\n"
        f"ImportError: Failed to import test module: {module}\nTraceback (most recent call last):\n"
        f"{cause}\n\n{'-' * 70}\nRan 1 test in 0.000s\n\nFAILED (errors=1)\n"
    )


@pytest.mark.parametrize(
    "output,red",
    [
        (loader_error("tests", "ModuleNotFoundError: No module named 'tests'"), False),
        (loader_error("test_slugify", "SyntaxError: invalid syntax"), False),
        (
            loader_error(
                "test_slugify", "ImportError: cannot import name 'slugify' from 'textkit'"
            ),
            True,
        ),
        (loader_error("test_slugify", "ModuleNotFoundError: No module named 'slug'"), True),
        (
            "F\nFAIL: test_slugifies (tests.test_slugify.SlugifyTest.test_slugifies)\n"
            "AssertionError: 'a b' != 'a-b'\n\nRan 1 test in 0.000s\n\nFAILED (failures=1)\n",
            True,
        ),
    ],
    ids=["test-module-not-found", "test-syntax-error", "missing-name", "missing-module", "assert"],
)
def test_unittest_red_requires_the_test_module_to_load_or_fail_on_a_missing_import(
    tmp_path, output, red
):
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests/test_slugify.py").write_text("from textkit import slugify\n")
    production = tmp_path / "textkit.py"
    production.write_text("def word_count(text):\n    return len(text.split())\n")
    state = TddState()
    arguments = {
        "behavior": BEHAVIOR,
        "runner": "unittest",
        "test_file": "tests/test_slugify.py",
        "cwd": ".",
    }
    command = json.loads(state.begin({"arguments": arguments}, tmp_path))["command"]
    run = {
        "call": {"id": "run", "name": "shell", "arguments": {"command": command}},
        "effects": ["execute"],
        "cwd": str(tmp_path),
        "targets": [],
    }
    edit = {
        "call": {"name": "edit"},
        "effects": ["write"],
        "cwd": str(tmp_path),
        "targets": [{"path": str(production), "access": "modify"}],
    }
    evidence = state.before(run)
    state.after(run, tool_result("run", output, status="failed", exit_code=1), evidence)
    if red:
        state.before(edit)
    else:
        with pytest.raises(GearFifthError, match="failing"):
            state.before(edit)


def test_external_test_change_revokes_red_and_inflight_change_revokes_green(tmp_path):
    state, run, edit, test, production, commands = setup(tmp_path)
    red(state, run)
    test.write_text("assert True")
    with pytest.raises(GearFifthError, match="outside"):
        state.before(edit)
    assert state.phase == "test_first"


@pytest.mark.parametrize(
    "runner,file,cwd",
    [
        ("cargo", "src/lib.rs", "."),
        ("pytest", "test_x.py;touch", "."),
        ("node", "../x.test.js", "."),
        ("cargo", "tests/-x.rs", "."),
        ("pytest", "test_x.py", "../other"),
    ],
)
def test_cycle_rejects_shell_injection_and_production_files(tmp_path, runner, file, cwd):
    with pytest.raises(GearFifthError):
        arguments = {"behavior": BEHAVIOR, "runner": runner, "test_file": file, "cwd": cwd}
        TddState().begin({"arguments": arguments}, tmp_path)


def test_skipped_tests_and_empty_suites_do_not_verify():
    assert successful_runs("unittest", "Ran 2 tests in 0.01s\nOK (skipped=2)") == 0
    assert successful_runs("unittest", "Ran 2 tests in 0.01s\nOK (skipped=1)") == 1
    assert runner_counts("cargo", "test result: ok. 0 passed; 0 failed;") == (False, False)
    assert runner_counts("node", "# pass 1\n# fail 1") == (True, True)


def command_cycle(tmp_path, baseline_exit=0, **extra):
    (tmp_path / "test_calc.sh").write_text("sh check_calc\n")
    production = tmp_path / "calc.sh"
    production.write_text("add() {\n  echo $(($1 - $2))\n}\n")
    arguments = {
        "behavior": BEHAVIOR,
        "runner": "command",
        "test_file": "test_calc.sh",
        "cwd": ".",
        "test_command": "sh test_calc.sh",
        "suite_command": "sh run_all_tests.sh",
        **extra,
    }
    state = TddState()
    commands = json.loads(state.begin({"arguments": arguments}, tmp_path))
    run = {
        "call": {"id": "run", "name": "shell", "arguments": {"command": commands["command"]}},
        "effects": ["execute"],
        "cwd": str(tmp_path),
        "targets": [],
    }
    edit = {
        "call": {"name": "edit"},
        "effects": ["write"],
        "cwd": str(tmp_path),
        "targets": [{"path": str(production), "access": "modify"}],
    }
    if baseline_exit is not None:
        # Gear Fifth runs this itself right after tdd_cycle, before the test changes.
        shell_run(state, run, commands["baseline_command"], baseline_exit)
    return state, run, edit, production, commands


def shell_run(state, run, command, exit_code):
    run["call"]["arguments"]["command"] = command
    evidence = state.before(run)
    status = "success" if exit_code == 0 else "failed"
    return state.after(run, tool_result("run", "", status=status, exit_code=exit_code), evidence)


@pytest.mark.parametrize(
    "behavior",
    [None, "", "   ", "first line\nsecond line", "x" * 301],
    ids=["missing", "empty", "blank", "two-lines", "too-long"],
)
def test_each_cycle_states_one_behavior_in_one_sentence(tmp_path, behavior):
    arguments = {"runner": "pytest", "test_file": "test_calc.py", "cwd": "."}
    if behavior is not None:
        arguments["behavior"] = behavior
    with pytest.raises(GearFifthError, match="behavior"):
        TddState().begin({"arguments": arguments}, tmp_path)


@pytest.mark.parametrize(
    "change,message",
    [
        (lambda arguments: arguments.pop("test_command"), "test_command"),
        (lambda arguments: arguments.update(suite_command="  "), "suite_command"),
        (lambda arguments: arguments.update(test_command="sh other.sh"), "test file"),
        (lambda arguments: arguments.update(suite_command="sh a.sh\nsh b.sh"), "one line"),
        (lambda arguments: arguments.update(suite_command="sh test_calc.sh"), "other tests too"),
    ],
    ids=[
        "missing-test-command",
        "blank-suite",
        "unrelated-command",
        "two-lines",
        "suite-is-the-test",
    ],
)
def test_command_runner_needs_one_line_commands_that_run_the_test(tmp_path, change, message):
    arguments = {
        "behavior": BEHAVIOR,
        "runner": "command",
        "test_file": "test_calc.sh",
        "cwd": ".",
        "test_command": "sh test_calc.sh",
        "suite_command": "sh run_all_tests.sh",
    }
    change(arguments)
    with pytest.raises(GearFifthError, match=message):
        TddState().begin({"arguments": arguments}, tmp_path)


def test_built_in_runners_choose_their_own_commands(tmp_path):
    arguments = {
        "behavior": BEHAVIOR,
        "runner": "pytest",
        "test_file": "test_calc.py",
        "cwd": ".",
        "test_command": "pytest test_calc.py",
    }
    with pytest.raises(GearFifthError, match="choose their own commands"):
        TddState().begin({"arguments": arguments}, tmp_path)


@pytest.mark.parametrize(
    "test_file,test_command",
    [
        ("cart/total_test.go", "go test ./cart -run TestTotal"),
        ("src/test/java/shop/CartTest.java", "./gradlew test --tests shop.CartTest"),
        ("src/cart.test.ts", "npx vitest run src/cart.test.ts"),
    ],
)
def test_any_language_command_may_name_the_test_by_path_folder_or_name(
    tmp_path, test_file, test_command
):
    arguments = {
        "behavior": BEHAVIOR,
        "runner": "command",
        "test_file": test_file,
        "cwd": ".",
        "test_command": test_command,
        "suite_command": "make test",
    }
    output = json.loads(TddState().begin({"arguments": arguments}, tmp_path))
    assert output["command"] == test_command
    assert output["verification_command"] == test_command + " && make test"
    assert output["behavior"] == BEHAVIOR


def test_command_runner_takes_red_and_green_from_exit_codes(tmp_path):
    state, run, edit, production, commands = command_cycle(tmp_path)
    for code in (126, 127):
        assert "No completed test result" in shell_run(state, run, commands["command"], code)
        with pytest.raises(GearFifthError, match="failing test"):
            state.before(edit)
    shell_run(state, run, commands["command"], 1)
    state.before(edit)
    production.write_text("add() {\n  echo $(($1 + $2))\n}\n")
    state.after(edit, tool_result("edit", "changed", changed_paths=[str(production)]), None)
    message = shell_run(state, run, commands["verification_command"], 0)
    assert "each change is needed" in message
    assert [unit.label for unit, _ in check_results(state, True)] == ["calc.sh: line 2"]
    assert "full suite verified" in state.finish_check(check_results(state, needed=True))
    state.completion()


def test_green_waits_until_every_change_is_needed_by_the_test(tmp_path):
    state, run, edit, production, commands = command_cycle(tmp_path)
    shell_run(state, run, commands["command"], 1)
    state.before(edit)
    production.write_text("add() {\n  echo $(($1 + $2))\n}\n")
    state.after(edit, tool_result("edit", "changed", changed_paths=[str(production)]), None)
    shell_run(state, run, commands["verification_command"], 0)
    message = state.finish_check(check_results(state, needed=False))
    assert "Not needed" in message and "calc.sh: line 2" in message
    assert state.phase == "verify"
    with pytest.raises(GearFifthError, match="unfinished"):
        state.completion()


def test_a_behavior_that_changes_more_than_five_units_must_be_split(tmp_path):
    state, run, edit, production, commands = command_cycle(tmp_path)
    source = tmp_path / "parts.py"
    source.write_text("".join(f"def f{n}():\n    return {n}\n\n\n" for n in range(6)))
    shell_run(state, run, commands["command"], 1)
    edit["targets"] = [{"path": str(source), "access": "modify"}]
    state.before(edit)
    source.write_text("".join(f"def f{n}():\n    return {n + 1}\n\n\n" for n in range(6)))
    state.after(edit, tool_result("edit", "changed", changed_paths=[str(source)]), None)
    message = shell_run(state, run, commands["verification_command"], 0)
    assert "split" in message and "6" in message
    assert state.pending_check is None and state.phase == "verify"


def test_a_pass_without_any_change_since_red_is_not_green(tmp_path):
    state, run, edit, production, commands = command_cycle(tmp_path)
    shell_run(state, run, commands["command"], 1)
    message = shell_run(state, run, commands["verification_command"], 0)
    assert "without any change" in message
    assert state.pending_check is None and state.phase == "test_first"


def test_commands_that_fail_before_any_change_cannot_show_red(tmp_path):
    state, run, edit, production, commands = command_cycle(tmp_path, baseline_exit=None)
    # The baseline runs the test and the suite: a suite that already fails, for example
    # on tests this machine cannot run, could never verify the cycle.
    assert commands["baseline_command"] == commands["verification_command"]
    message = shell_run(state, run, commands["baseline_command"], 1)
    assert "fail before any change" in message and "pass here now" in message
    assert "cannot show red" in shell_run(state, run, commands["command"], 1)
    with pytest.raises(GearFifthError, match="failing test"):
        state.before(edit)


def test_the_first_run_is_the_baseline_and_a_later_failure_is_red(tmp_path):
    state, run, edit, production, commands = command_cycle(tmp_path, baseline_exit=None)
    assert "passes before any change" in shell_run(state, run, commands["baseline_command"], 0)
    assert state.phase == "test_first"
    shell_run(state, run, commands["command"], 1)
    assert state.phase == "implement"


MISSING = "was not found on PATH (exit 127). Install the project's test tools"


@pytest.mark.parametrize(
    "output, baseline, test",
    [
        ("/bin/sh: 1: python3: not found", f"python3 {MISSING}", f"python3 {MISSING}"),
        ("/bin/sh: line 1: pytest: command not found", f"pytest {MISSING}", f"pytest {MISSING}"),
        ("zsh:1: command not found: cargo", f"cargo {MISSING}", f"cargo {MISSING}"),
        # A missing file, not a missing program: the usual lines.
        ("sh: test_calc.sh: No such file or directory", "before any change", "No completed test"),
    ],
    ids=["dash", "bash", "zsh", "missing-file"],
)
def test_a_test_command_whose_program_is_missing_names_it(tmp_path, output, baseline, test):
    # A project without its own python3 on PATH, for example: commands do not get
    # Gear Fifth's own environment.
    state, run, edit, production, commands = command_cycle(tmp_path, baseline_exit=None)
    for command, shown in ((commands["baseline_command"], baseline), (commands["command"], test)):
        run["call"]["arguments"]["command"] = command
        evidence = state.before(run)
        result = tool_result("run", f"stderr:\n{output}\nexit 127", status="failed", exit_code=127)
        assert shown in state.after(run, result, evidence)
    with pytest.raises(GearFifthError, match="failing test"):
        state.before(edit)


def test_a_new_test_file_gets_the_suite_as_an_advisory_baseline(tmp_path):
    production = tmp_path / "calc.sh"
    production.write_text("add() {\n  echo $(($1 - $2))\n}\n")
    arguments = {
        "behavior": BEHAVIOR,
        "runner": "command",
        "test_file": "test_new.sh",
        "cwd": ".",
        "test_command": "sh test_new.sh",
        "suite_command": "sh run_all_tests.sh",
    }
    state = TddState()
    commands = json.loads(state.begin({"arguments": arguments}, tmp_path))
    assert commands["baseline_command"] == "sh run_all_tests.sh"
    run = {
        "call": {"id": "run", "name": "shell", "arguments": {"command": ""}},
        "effects": ["execute"],
        "cwd": str(tmp_path),
        "targets": [],
    }
    # A project without tests yet may fail its suite; that alone does not block TDD.
    assert "no tests yet, carry on" in shell_run(state, run, commands["baseline_command"], 1)
    (tmp_path / "test_new.sh").write_text("sh check_calc\n")
    shell_run(state, run, commands["command"], 1)
    assert state.phase == "implement"


def test_a_suite_seen_passing_is_not_rerun_until_production_code_changes(tmp_path):
    state, run, edit, production, commands = command_cycle(tmp_path)
    arguments = {
        "behavior": BEHAVIOR,
        "runner": "command",
        "test_file": "test_calc.sh",
        "cwd": ".",
        "test_command": "sh test_calc.sh",
        "suite_command": "sh run_all_tests.sh",
    }
    # The suite passed at this cycle's baseline, so a new cycle only checks its test.
    again = json.loads(state.begin({"arguments": arguments}, tmp_path))
    assert again["baseline_command"] == "sh test_calc.sh"
    shell_run(state, run, again["baseline_command"], 0)
    shell_run(state, run, again["command"], 1)
    state.before(edit)
    production.write_text("add() {\n  echo $(($1 + $2))\n}\n")
    state.after(edit, tool_result("edit", "changed", changed_paths=[str(production)]), None)
    assert not state.passing_suites
    shell_run(state, run, again["verification_command"], 0)
    state.finish_check(check_results(state, needed=True))
    # Green verified the suite against the changed code.
    third = json.loads(state.begin({"arguments": arguments}, tmp_path))
    assert third["baseline_command"] == "sh test_calc.sh"


def test_a_failing_baseline_points_at_the_commands_gearfifth_found(tmp_path):
    (tmp_path / "package.json").write_text(
        json.dumps({"scripts": {"test-unit": "vitest -c vitest.unit.config.ts"}})
    )
    binary = tmp_path / "node_modules/.bin/vitest"
    binary.parent.mkdir(parents=True)
    binary.write_text("")
    (tmp_path / "src").mkdir()
    (tmp_path / "src/cart.test.ts").write_text("test('x', () => {})\n")
    run = {
        "call": {"id": "run", "name": "shell", "arguments": {"command": ""}},
        "effects": ["execute"],
        "cwd": str(tmp_path),
        "targets": [],
    }
    own = {
        "behavior": BEHAVIOR,
        "runner": "command",
        "test_file": "src/cart.test.ts",
        "cwd": ".",
        "test_command": "./node_modules/.bin/vitest -c vitest.config.ts --run src/cart.test.ts",
        "suite_command": "./node_modules/.bin/vitest -c vitest.config.ts --run",
    }
    state = TddState()
    commands = json.loads(state.begin({"arguments": own}, tmp_path))
    message = shell_run(state, run, commands["baseline_command"], 1)
    assert "pass here now" in message and "the ones Gear Fifth found" in message
    # A suite that only reruns the test file gives way to the suite Gear Fifth found.
    narrow = {**own, "suite_command": own["test_command"]}
    commands = json.loads(TddState().begin({"arguments": narrow}, tmp_path))
    assert commands["verification_command"] == (
        own["test_command"] + " && ./node_modules/.bin/vitest -c vitest.unit.config.ts --run"
    )
    assert "Gear Fifth uses the suite it found" in commands["note"]
    # A command left out is filled in from the ones Gear Fifth found.
    partial = {key: value for key, value in own.items() if key != "suite_command"}
    commands = json.loads(TddState().begin({"arguments": partial}, tmp_path))
    assert commands["verification_command"].endswith("vitest.unit.config.ts --run")
    assert "note" not in commands
    # When the found commands themselves fail, there is nothing better to point at.
    found = {key: own[key] for key in ("behavior", "runner", "test_file", "cwd")}
    state = TddState()
    commands = json.loads(state.begin({"arguments": found}, tmp_path))
    message = shell_run(state, run, commands["baseline_command"], 1)
    assert "pass here now" in message and "Gear Fifth found" not in message


def test_command_runner_results_count_even_when_the_output_was_cut(tmp_path):
    state, run, edit, production, commands = command_cycle(tmp_path)
    run["call"]["arguments"]["command"] = commands["command"]
    evidence = state.before(run)
    result = tool_result("run", "...", status="failed", exit_code=1, truncated=True)
    assert state.after(run, result, evidence) == "test failed · implement the change"


def test_a_passing_run_shows_only_its_closing_lines():
    listing = "\n".join(f" ok  file_{n}.spec" for n in range(40)) + "\n\nTests  40 passed\nexit 0"
    summary = passing_summary(listing, keep=3)
    assert (
        summary
        == "[39 lines of passing output omitted]\n ok  file_39.spec\nTests  40 passed\nexit 0"
    )
    assert passing_summary("\n\nTests  1 passed\nexit 0\n") == "Tests  1 passed\nexit 0"


def test_command_runner_uses_the_detected_commands_when_none_are_given(tmp_path):
    (tmp_path / "package.json").write_text(json.dumps({"scripts": {"test": "vitest"}}))
    binary = tmp_path / "node_modules/.bin/vitest"
    binary.parent.mkdir(parents=True)
    binary.write_text("")
    arguments = {
        "behavior": BEHAVIOR,
        "runner": "command",
        "test_file": "src/cart.test.ts",
        "cwd": ".",
    }
    output = json.loads(TddState().begin({"arguments": arguments}, tmp_path))
    assert output["command"] == "./node_modules/.bin/vitest --run src/cart.test.ts"
    assert output["verification_command"] == (
        "./node_modules/.bin/vitest --run src/cart.test.ts && ./node_modules/.bin/vitest --run"
    )


def test_without_detected_commands_the_command_runner_still_needs_both(tmp_path):
    arguments = {"behavior": BEHAVIOR, "runner": "command", "test_file": "t.sh", "cwd": "."}
    with pytest.raises(GearFifthError, match="test_command and suite_command"):
        TddState().begin({"arguments": arguments}, tmp_path)


def test_the_cycle_tool_names_the_detected_commands(tmp_path):
    from gearfifth.core.tdd import tool_spec

    detected = {
        "runner": "command",
        "test_command": "go test ./{folder}",
        "suite_command": "go test ./...",
    }
    description = tool_spec(detected)["description"]
    assert "go test ./{folder}" in description and "go test ./..." in description
    assert "runner pytest" in tool_spec({"runner": "pytest"})["description"]
    assert "This workspace" not in tool_spec(None)["description"]


def test_read_only_commands_are_exploration_not_evidence(tmp_path):
    state = TddState()
    action = {
        "call": {"id": "look", "name": "shell", "arguments": {"command": "ls"}},
        "effects": ["execute"],
        "cwd": str(tmp_path),
        "targets": [],
    }
    assert state.explores(action)
    explored = {**action, "read_only": True}
    assert state.before(explored) is None and not state.attempted
    assert state.after(explored, tool_result("look", "x", exit_code=0), None) is None
    cycle_state, run, *_ = command_cycle(tmp_path)
    assert not cycle_state.explores(run)
