"""Gear Fifth finds a project's test commands in code, so the model does not guess them."""

import json

import pytest

from gearfifth.core.tdd_commands import detect


def package(tmp_path, scripts, binaries=()):
    (tmp_path / "package.json").write_text(json.dumps({"scripts": scripts}))
    for name in binaries:
        binary = tmp_path / "node_modules/.bin" / name
        binary.parent.mkdir(parents=True, exist_ok=True)
        binary.write_text("")


def test_vitest_unit_script_runs_once_through_the_local_binary(tmp_path):
    package(
        tmp_path, {"test": "vitest", "test-unit": "vitest -c vitest.unit.config.ts"}, ["vitest"]
    )
    found = detect(tmp_path)
    assert found == {
        "runner": "command",
        "test_command": "./node_modules/.bin/vitest -c vitest.unit.config.ts --run {file}",
        "suite_command": "./node_modules/.bin/vitest -c vitest.unit.config.ts --run",
    }


@pytest.mark.parametrize(
    "script,test_command,suite_command",
    [
        (
            "jest --coverage",
            "./node_modules/.bin/jest --coverage {file}",
            "./node_modules/.bin/jest --coverage",
        ),
        (
            "TZ=UTC jest",
            "TZ=UTC ./node_modules/.bin/jest {file}",
            "TZ=UTC ./node_modules/.bin/jest",
        ),
    ],
)
def test_other_javascript_runners(tmp_path, script, test_command, suite_command):
    package(tmp_path, {"test": script}, ["jest", "mocha"])
    found = detect(tmp_path)
    assert (found["test_command"], found["suite_command"]) == (test_command, suite_command)


def test_unknown_or_missing_javascript_runners_are_not_guessed(tmp_path):
    package(tmp_path, {"test": "vitest"})  # not installed
    assert detect(tmp_path) is None
    package(tmp_path, {"test": "./run-everything.sh"}, ["vitest"])
    assert detect(tmp_path) is None


def test_go_modules_test_the_package_then_everything(tmp_path):
    (tmp_path / "go.mod").write_text("module example.com/x\n")
    assert detect(tmp_path) == {
        "runner": "command",
        "test_command": "go test ./{folder}",
        "suite_command": "go test ./...",
    }


@pytest.mark.parametrize(
    "files,found",
    [
        ({"Cargo.toml": "[package]\n"}, {"runner": "cargo"}),
        ({"pyproject.toml": "[tool.pytest.ini_options]\n"}, {"runner": "pytest"}),
        ({"pytest.ini": "[pytest]\n"}, {"runner": "pytest"}),
        (
            {"pom.xml": "<project/>"},
            {
                "runner": "command",
                "test_command": "mvn -q test -Dtest={name}",
                "suite_command": "mvn -q test",
            },
        ),
        (
            {"gradlew": "", "build.gradle": ""},
            {
                "runner": "command",
                "test_command": "./gradlew test --tests {name}",
                "suite_command": "./gradlew test",
            },
        ),
        (
            {"Makefile": "test:\n\techo ok\n"},
            None,
        ),
    ],
)
def test_other_ecosystems(tmp_path, files, found):
    for name, text in files.items():
        (tmp_path / name).write_text(text)
    assert detect(tmp_path) == found


def test_detected_templates_fill_a_test_file(tmp_path):
    from gearfifth.core.tdd_commands import fill

    template = "go test ./{folder} -run X && echo {file} {name}"
    assert (
        fill(template, "cart/total_test.go")
        == "go test ./cart -run X && echo cart/total_test.go total_test"
    )
    assert fill("go test ./{folder}", "total_test.go") == "go test ./."


@pytest.mark.parametrize(
    "script,suite",
    [
        # B7-8: the script's words are reused as written; quoted text stays quoted text.
        (
            "jest --testNamePattern 'adds two numbers'",
            "./node_modules/.bin/jest --testNamePattern 'adds two numbers'",
        ),
        (
            "vitest run --outputFile '$(touch marker)'",
            "./node_modules/.bin/vitest run --outputFile '$(touch marker)'",
        ),
        (
            "NAME='$(touch marker)' jest --reporters=\"a b\"",
            "NAME='$(touch marker)' ./node_modules/.bin/jest --reporters=\"a b\"",
        ),
    ],
)
def test_script_words_keep_their_quoting(tmp_path, script, suite):
    import subprocess

    package(tmp_path, {"test": script}, ["vitest", "jest", "mocha"])
    for name in ("vitest", "jest", "mocha"):
        binary = tmp_path / "node_modules/.bin" / name
        binary.write_text(
            '#!/bin/sh\nprintf "<%s>" "$NAME"; for a in "$@"; do printf "[%s]" "$a"; done\n'
        )
        binary.chmod(0o755)
    found = detect(tmp_path)
    assert found["suite_command"] == suite
    # Gear Fifth's command gives the runner the same arguments the script gives it.
    ours = subprocess.run(["/bin/sh", "-c", suite], cwd=tmp_path, capture_output=True, text=True)
    assert ours.returncode == 0
    assert "$(touch marker)" in ours.stdout or "marker" not in script
    assert not (tmp_path / "marker").exists()


@pytest.mark.parametrize(
    "script",
    ["jest > out.txt", "jest & sleep 1", "jest `touch x`", "jest 'unclosed", "jest\nrm -rf x"],
)
def test_scripts_that_are_more_than_one_plain_command_are_not_reused(tmp_path, script):
    package(tmp_path, {"test": script}, ["jest"])
    assert detect(tmp_path) is None


def test_a_deeply_nested_package_json_is_not_read_and_ends_nothing(tmp_path):
    (tmp_path / "package.json").write_text("[" * 200000 + "]" * 200000)
    assert detect(tmp_path) is None


@pytest.mark.parametrize(
    "scripts,reason",
    [
        # V7-8: the single-file command must be the script's words, unchanged.
        ({"test": "mocha --require ts-node/register 'test/**/*.spec.ts'"}, "mocha script"),
        ({"test": "mocha --timeout 10000 test/"}, "mocha script"),
        ({"test": "jest --config jest.config.js #unit"}, "has a comment"),
        ({"test": "vitest --reporter dot # watch"}, "has a comment"),
        ({"test": "jest --watchAll"}, "in watch mode"),
        ({"test": "vitest watch"}, "in watch mode"),
        # Lead: npm runs pretest and posttest around the script; the runner alone would not.
        ({"test": "jest", "pretest": "tsc -p ."}, "pretest steps"),
        ({"test": "jest", "posttest": "node report.js"}, "posttest steps"),
    ],
)
def test_scripts_whose_words_cannot_be_reused_unchanged_are_not_reused(tmp_path, scripts, reason):
    from gearfifth.core.tdd_commands import why_not_detected

    package(tmp_path, scripts, ["jest", "mocha", "vitest"])
    assert detect(tmp_path) is None
    assert reason in why_not_detected(tmp_path)


def test_the_script_words_are_kept_and_only_the_test_file_follows(tmp_path):
    package(tmp_path, {"test": "jest --config jest.config.js --coverage"}, ["jest"])
    found = detect(tmp_path)
    assert (
        found["test_command"]
        == "./node_modules/.bin/jest --config jest.config.js --coverage {file}"
    )
    package(tmp_path, {"test": "vitest run -c vitest.unit.config.ts"}, ["vitest"])
    assert (
        detect(tmp_path)["suite_command"]
        == "./node_modules/.bin/vitest run -c vitest.unit.config.ts"
    )


@pytest.mark.parametrize("kind", ["link", "fifo", "large"])
def test_package_json_is_read_only_when_it_is_a_small_regular_file(tmp_path, kind):
    """Lead: a linked, piped or huge package.json is never read without bound."""
    import os

    from gearfifth.core.tdd_commands import why_not_detected

    (tmp_path / "node_modules/.bin").mkdir(parents=True)
    (tmp_path / "node_modules/.bin/jest").write_text("")
    target = tmp_path / "package.json"
    if kind == "link":
        (tmp_path / "elsewhere.json").write_text(json.dumps({"scripts": {"test": "jest"}}))
        target.symlink_to(tmp_path / "elsewhere.json")
    elif kind == "fifo":
        os.mkfifo(target)
    else:
        target.write_text(json.dumps({"scripts": {"test": "jest"}, "pad": "x" * (2 << 20)}))
    assert detect(tmp_path) is None
    assert "not a small regular file" in why_not_detected(tmp_path)


def test_the_tdd_tool_says_why_no_command_was_derived(tmp_path):
    from gearfifth.core.tdd import TddState
    from gearfifth.protocol import GearFifthError

    package(tmp_path, {"test": "mocha test/"}, ["mocha"])
    arguments = {"behavior": "adds", "runner": "command", "test_file": "test/a.spec.js", "cwd": "."}
    (tmp_path / "test").mkdir()
    with pytest.raises(GearFifthError, match="found no test command here \\(a mocha script"):
        TddState().begin({"arguments": arguments}, tmp_path)
