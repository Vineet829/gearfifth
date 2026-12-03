"""Observed red/green test cycles. Model assertions never grant write access."""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path

from gearfifth.core.tdd_changes import FileChange, Unit
from gearfifth.core.tdd_commands import detect, fill, why_not_detected
from gearfifth.protocol import GearFifthError

# A behavior that changes more definitions than this is too big for one cycle.
MAX_UNITS = 5
# Closing lines kept from a passing run Gear Fifth started: runners print their totals last.
SUMMARY_LINES = 6

LABELS = {
    "test_first": "write a failing test",
    "implement": "test failed · implement the change",
    "verify": "verify the test and full suite",
    "green": "tests pass · full suite verified",
}


def tool_spec(detected: dict | None = None) -> dict:
    return {
        "name": "tdd_cycle",
        "description": _workspace_hint(detected)
        + "Start a test-first cycle for one behavior, stated in one sentence. Use a built-in runner, or runner command with your own test_command (runs the test file) and suite_command (runs the project's tests that can run here) for any language. Returns command for the failing test and verification_command for that test plus the suite. Gear Fifth first checks that the commands pass before any change, then runs command after you write the test and verification_command after each code edit. Keep the test frozen between red and green. Before green, Gear Fifth undoes each changed function, method or constant in turn and reruns the test: every change must be needed.",
        "input_schema": {
            "type": "object",
            "properties": {
                "behavior": {"type": "string", "maxLength": 300},
                "runner": {
                    "type": "string",
                    "enum": ["cargo", "pytest", "unittest", "node", "command"],
                },
                "test_file": {"type": "string"},
                "cwd": {"type": "string"},
                "test_command": {"type": "string", "maxLength": 2000},
                "suite_command": {"type": "string", "maxLength": 2000},
            },
            "required": ["behavior", "runner", "test_file", "cwd"],
            "additionalProperties": False,
        },
        "effects": ["read"],
    }


def _workspace_hint(detected: dict | None) -> str:
    """Name the commands Gear Fifth found, so the model does not spend turns finding them."""
    if not detected:
        return ""
    if detected["runner"] != "command":
        return f"This workspace: use runner {detected['runner']}. "
    return (
        "This workspace: runner command fills in test_command "
        f"`{detected['test_command']}` and suite_command `{detected['suite_command']}` "
        "when you leave them out. "
    )


def passing_summary(output: str, keep: int = SUMMARY_LINES) -> str:
    """Shorten a passing run to its closing lines: the listing above them tells the model
    nothing, while every later request would carry it."""
    lines = [line for line in output.splitlines() if line.strip()]
    if len(lines) <= keep:
        return "\n".join(lines)
    return f"[{len(lines) - keep} lines of passing output omitted]\n" + "\n".join(lines[-keep:])


def _blocked(text: str) -> GearFifthError:
    return GearFifthError("mode_forbidden", text)


def _relative(text: str, allow_dot: bool = False) -> Path:
    if not isinstance(text, str) or not re.fullmatch(r"[A-Za-z0-9_./-]{1,400}", text):
        raise GearFifthError(
            "invalid_arguments", "TDD paths use relative letters, digits, _, -, / and ."
        )
    path = Path(text)
    if path.is_absolute() or ".." in path.parts or (path == Path(".") and not allow_dot):
        raise GearFifthError(
            "invalid_arguments", "TDD paths must name a separate test inside the workspace"
        )
    return path


def _content(path: Path) -> bytes | None:
    try:
        if path.is_symlink():
            raise _blocked("TDD evidence cannot use a symlink")
        data = path.read_bytes()
        if len(data) > 16 << 20:
            raise _blocked("TDD evidence exceeds 16 MiB")
        return data
    except FileNotFoundError:
        return None


def _hash(path: Path) -> str | None:
    data = _content(path)
    return None if data is None else hashlib.sha256(data).hexdigest()


PYTEST_COUNTS = re.compile(r"\d+ [a-zA-Z][a-zA-Z -]*(?:,\s*\d+ [a-zA-Z][a-zA-Z -]*)*")
PYTEST_ELAPSED = re.compile(r"\d+(?:\.\d+)?s(?: \([\d:]+\))?")
PYTEST_COLOR = re.compile(r"\x1b\[[0-9;]*m")


def _pytest_runs(output: str, status: str) -> int:
    count = 0
    for line in output.splitlines():
        summary = PYTEST_COLOR.sub("", line).strip().strip("=").strip()
        counts, separator, elapsed = summary.partition(" in ")
        if separator and not PYTEST_ELAPSED.fullmatch(elapsed):
            continue
        if PYTEST_COUNTS.fullmatch(counts) and any(
            re.fullmatch(r"[1-9]\d* " + status, part.strip()) for part in counts.split(",")
        ):
            count += 1
    return count


def successful_runs(runner: str, output: str) -> int:
    if runner == "unittest":
        ran, successes = 0, 0
        for line in output.splitlines():
            line = line.strip()
            match = re.match(r"Ran (\d+) tests?", line)
            if match:
                ran = int(match[1])
            elif line == "OK" or line.startswith("OK ("):
                excluded = sum(
                    int(value) for value in re.findall(r"(?:skipped|expected failures)=(\d+)", line)
                )
                successes += int(ran > excluded)
                ran = 0
            elif line.startswith("FAILED ("):
                ran = 0
        return successes
    if runner == "pytest":
        return _pytest_runs(output, "passed")
    patterns = {
        "cargo": r"test result: ok\..*?\b([1-9]\d*) passed",
        "node": r"^(?:#|ℹ) pass\s+([1-9]\d*)\s*$",
    }
    return len(re.findall(patterns[runner], output, re.MULTILINE))


def runner_counts(runner: str, output: str) -> tuple[bool, bool]:
    passed = successful_runs(runner, output) > 0
    if runner == "unittest":
        failed = bool(
            re.search(r"Ran [1-9]\d* tests?", output)
            and re.search(r"^FAILED \(", output, re.MULTILINE)
        )
    elif runner == "cargo":
        failed = bool(re.search(r"test result: FAILED\..*?\b[1-9]\d* failed", output))
    elif runner == "pytest":
        failed = _pytest_runs(output, "failed") > 0
    else:
        failed = bool(re.search(r"^(?:#|ℹ) fail\s+[1-9]\d*\s*$", output, re.MULTILINE))
    return passed, failed


def change_check_passed(runner: str, outcome: dict) -> bool:
    """A reverted change is needed only if its test actually ran and failed."""
    code = outcome["exit_code"]
    if outcome["timed_out"]:
        raise GearFifthError("tdd_check", "the test timed out before a result was available")
    if code is None:
        raise GearFifthError("tdd_check", "the test stopped without an exit code")
    if runner == "pytest":
        output = outcome["stdout"] + "\n" + outcome["stderr"]
        passed, failed = runner_counts(runner, output)
        if not outcome["truncated"] and ((code == 0 and passed) or (code == 1 and failed)):
            return code == 0
        raise GearFifthError(
            "tdd_check", f"pytest did not report a completed test result (exit {code})"
        )
    return code == 0


def unittest_red(output: str, test: Path, cwd: Path) -> bool:
    """A test module unittest could not load is red only when an import it names is missing.

    If the registered test's own module or package is missing, the command ran in the wrong
    place; a syntax error is a broken test. Neither shows the new behavior failing.
    """
    headers = re.findall(r"^(?:FAIL|ERROR): .*$", output, re.MULTILINE)
    if any("(unittest.loader._FailedTest." not in header for header in headers):
        return True
    parts = test.relative_to(cwd).with_suffix("").parts
    own = {".".join(parts[:end]) for end in range(1, len(parts) + 1)} | {parts[-1]}
    missing = re.findall(r"No module named '([^']+)'", output)
    if any(name in own for name in missing):
        return False
    return bool(missing) or "ImportError: cannot import name" in output


# A shell's line for a program it cannot find: dash and bash, then zsh.
NOT_FOUND = re.compile(r": ([^\s:]+): (?:command )?not found$|command not found: (\S+)$", re.M)


def not_started(result: dict) -> str | None:
    """The program a test command could not start because its shell did not find it."""
    found = NOT_FOUND.search(result.get("output") or "")
    if result.get("exit_code") != 127 or found is None:
        return None
    program = (found.group(1) or found.group(2))[:200]
    return (
        f"The test command could not run: {program} was not found on PATH (exit 127). "
        "Install the project's test tools, or start Gear Fifth with them on PATH; "
        "commands for the project do not use Gear Fifth's own Python or tools"
    )


def _own_commands(args: dict, file: Path, cwd: Path) -> tuple[str, str, str]:
    """Return the test and suite commands for runner command, and a note when Gear Fifth used
    the suite it found in place of the model's."""
    keys = ("test_command", "suite_command")
    found = _found(cwd, file)
    if found is None and not any(key in args for key in keys):
        detected = detect(cwd)
        reason = why_not_detected(cwd)
        raise GearFifthError(
            "invalid_arguments",
            "Gear Fifth found no test command here"
            + (f" ({reason})" if reason else "")
            + "; give test_command and suite_command"
            + (f", or use runner {detected['runner']}" if detected else ""),
        )
    commands = []
    for index, key in enumerate(keys):
        # Gear Fifth fills in any command left out from the ones it found.
        value = args.get(key) if key in args or found is None else found[index]
        if not isinstance(value, str) or not value.strip():
            raise GearFifthError("invalid_arguments", f"Runner command needs {key}")
        if "\n" in value or "\r" in value or len(value) > 2000:
            raise GearFifthError(
                "invalid_arguments", f"Keep {key} on one line within 2000 characters"
            )
        commands.append(value.strip())
    test, suite = commands
    names = {str(file), file.name}
    if file.parent != Path("."):
        names.add(str(file.parent))
    if len(file.stem) >= 3:
        names.add(file.stem)
    if not any(name in test for name in names):
        raise GearFifthError(
            "invalid_arguments",
            "test_command must run the test file: name its path, folder or file name",
        )
    # Verification promises the suite; a suite that names the test file is not one.
    if str(file) in suite or file.name in suite:
        if found is None:
            raise GearFifthError(
                "invalid_arguments",
                "suite_command must run the project's other tests too, not only the "
                "registered test file",
            )
        return (
            test,
            found[1],
            "suite_command only reran the test file; Gear Fifth uses the suite it found",
        )
    return test, suite, ""


def _found(cwd: Path, file: Path) -> tuple[str, str] | None:
    """The test and suite commands Gear Fifth detected for this test file, if any."""
    detected = detect(cwd)
    if not detected or detected["runner"] != "command":
        return None
    return fill(detected["test_command"], file.as_posix()), detected["suite_command"]


def _use_found(cwd: Path, file: Path, used: tuple[str, str] | None = None) -> str:
    """Point a refused model at the commands Gear Fifth found instead of more guessing."""
    found = _found(cwd, file)
    if found is None or found == used:
        return ""
    return "; leave test_command and suite_command out to use the ones Gear Fifth found"


class TddState:
    def __init__(self) -> None:
        self.phase = "test_first"
        self.cycle: dict | None = None
        self.attempted = False
        self.dirty = False
        self.changed: set[str] = set()
        self.verified: dict | None = None
        # Set when the test and suite pass; the agent then runs the change check.
        self.pending_check: dict | None = None
        # Suites (command, cwd) seen passing since production code last changed.
        self.passing_suites: set[tuple[str, Path]] = set()

    def begin(self, call: dict, workspace: Path | str) -> str:
        if self.dirty:
            raise _blocked(
                "Finish this TDD cycle: rerun its unchanged test before starting another"
            )
        args = call.get("arguments", {})
        commands = {"test_command", "suite_command"}
        if not isinstance(args, dict) or not (
            {"behavior", "runner", "test_file", "cwd"}
            <= set(args)
            <= {"behavior", "runner", "test_file", "cwd"} | commands
        ):
            raise GearFifthError(
                "invalid_arguments",
                "Expected behavior, runner, test_file and cwd, plus test_command and suite_command for runner command",
            )
        behavior = args["behavior"]
        if not isinstance(behavior, str) or not behavior.strip() or "\n" in behavior:
            raise GearFifthError(
                "invalid_arguments", "State the behavior in one sentence on one line"
            )
        if len(behavior) > 300:
            raise GearFifthError(
                "invalid_arguments", "State the behavior in at most 300 characters"
            )
        file = _relative(args["test_file"])
        workspace = Path(workspace).resolve()
        cwd = workspace / _relative(args["cwd"], True)
        if not cwd.resolve().is_relative_to(workspace) or not (cwd / file).resolve().is_relative_to(
            workspace
        ):
            raise _blocked("TDD paths must remain inside the workspace")
        runner, name = args["runner"], file.name
        if runner != "command" and commands & set(args):
            raise GearFifthError(
                "invalid_arguments",
                "Built-in runners choose their own commands; use runner command for your own",
            )
        note = ""
        if runner == "command":
            command, suite, note = _own_commands(args, file, cwd)
        elif (
            runner == "cargo"
            and file.parent == Path("tests")
            and file.suffix == ".rs"
            and not file.stem.startswith("-")
        ):
            command, suite = f"cargo test --offline --test {file.stem}", "cargo test --offline"
        elif (
            runner in {"pytest", "unittest"}
            and name.endswith(".py")
            and (name.startswith("test_") or name.endswith("_test.py"))
        ):
            if runner == "pytest":
                command, suite = f"python3 -B -m pytest ./{file}", "python3 -B -m pytest"
            else:
                command = f"python3 -B -m unittest -- {file}"
                suite = "python3 -B -m unittest discover -s . -p '*test*.py'"
        elif runner == "node" and name.endswith((".test.js", ".test.mjs", ".test.cjs", ".test.ts")):
            command, suite = f"node --test ./{file}", "node --test"
        else:
            raise GearFifthError(
                "invalid_arguments",
                "Choose cargo tests/NAME.rs, Python test_*.py/*_test.py, Node *.test.js/.mjs/.cjs/.ts, or runner command with your own commands",
            )
        baseline, new_test = None, not (cwd / file).is_file()
        if runner == "command":
            # Exit codes are the only evidence, so first prove the commands pass before any
            # change: a suite that already fails could never verify this cycle.
            parts = [] if new_test else [command]
            if (suite, cwd) not in self.passing_suites:
                parts.append(suite)
            baseline = " && ".join(parts) or None
        self.cycle = {
            "baseline_command": baseline,
            # None: baseline not run yet; True: the commands work; False: they are broken.
            "checked": None if baseline else True,
            "new_test": new_test,
            "suite": suite,
            "behavior": behavior.strip(),
            "baseline": {},
            "test": cwd / file,
            "cwd": cwd,
            "command": command,
            "verification_command": command + " && " + suite,
            "runner": runner,
            "frozen": None,
        }
        self.phase, self.attempted, self.verified = "test_first", True, None
        self.pending_check = None
        return json.dumps(
            {
                **({"baseline_command": baseline} if baseline else {}),
                "behavior": self.cycle["behavior"],
                "step": LABELS[self.phase],
                "command": command,
                "verification_command": self.cycle["verification_command"],
                "cwd": str(cwd.relative_to(workspace)),
                "test_file": str(file),
                **({"note": note} if note else {}),
            }
        )

    def _implementation(self) -> dict:
        return {path: _hash(Path(path)) for path in sorted(self.changed)}

    def _test_hash(self) -> str:
        digest = _hash(self.cycle["test"])
        if digest is None:
            raise _blocked("Write the test file before running the test command")
        return digest

    def explores(self, action: dict) -> bool:
        """Whether TDD would refuse this command, so Gear Fifth may run it read-only instead."""
        call = action.get("call", action)
        if call.get("name") != "shell" or "execute" not in action.get("effects", []):
            return False
        cycle = self.cycle
        if not cycle:
            return True
        allowed = {cycle["command"], cycle["verification_command"]}
        if cycle["checked"] is None and cycle["baseline_command"]:
            allowed.add(cycle["baseline_command"])
        command = call.get("arguments", {}).get("command")
        return command not in allowed or Path(action.get("cwd", cycle["cwd"])) != cycle["cwd"]

    def before(self, action: dict) -> dict | None:
        if action.get("read_only"):
            return None  # exploration cannot change files, so it is never evidence
        effects = set(action.get("effects", []))
        if effects <= {"read"}:
            return None
        self.attempted = True
        if not self.cycle:
            raise _blocked(
                "TDD: use tdd_cycle, write a failing test and run it before changing implementation"
            )
        cycle = self.cycle
        if cycle["frozen"] is not None and _hash(cycle["test"]) != cycle["frozen"]:
            self.phase, cycle["frozen"] = "test_first", None
            raise _blocked(
                "The test changed outside the TDD cycle. Review it and demonstrate a failing test again; earlier evidence is no longer valid"
            )
        call = action.get("call", action)
        if "execute" in effects:
            command = call.get("arguments", {}).get("command")
            baseline = cycle["checked"] is None and command == cycle["baseline_command"]
            verification = not baseline and command == cycle["verification_command"]
            cwd = Path(action.get("cwd", cycle["cwd"]))
            if (
                call["name"] != "shell"
                or (
                    command not in {cycle["command"], cycle["verification_command"]}
                    and not baseline
                )
                or cwd != cycle["cwd"]
            ):
                raise _blocked(
                    f"TDD only runs the registered test command: {cycle['command']}, or verification command: {cycle['verification_command']} (in {cycle['cwd']}). Use Build for setup"
                )
            if verification and cycle["frozen"] is None:
                raise _blocked("Demonstrate red before full-suite verification")
            return {
                "baseline": baseline,
                "test": _hash(cycle["test"]) if baseline else self._test_hash(),
                "implementation": self._implementation(),
                "verification": verification,
            }
        targets = [
            Path(target["path"])
            for target in action.get("targets", [])
            if target.get("access") != "read"
        ]
        if call["name"] not in {"write", "edit"} or not targets:
            raise _blocked("This mutating tool is not part of the TDD workflow")
        if self.phase == "test_first" and any(path != cycle["test"] for path in targets):
            raise _blocked("TDD: demonstrate a failing test before changing production files")
        if self.phase in {"implement", "verify"} and cycle["test"] in targets:
            raise _blocked("Keep the failing test unchanged while implementing")
        for path in targets:
            if path != cycle["test"]:
                cycle["baseline"].setdefault(str(path), _content(path))
        return None

    def after(self, action: dict, result: dict, before: dict | None) -> str | None:
        if not self.cycle or action.get("read_only"):
            return None
        cycle = self.cycle
        if "execute" in action.get("effects", []):
            self.verified = None
            self.pending_check = None
            if before is None or _hash(cycle["test"]) != before["test"]:
                self.phase, cycle["frozen"] = "test_first", None
                return "Test file changed while the runner was executing; this result cannot validate the cycle"
            if self._implementation() != before["implementation"]:
                if self.phase != "test_first":
                    self.phase = "verify"
                return "Implementation files changed while the runner was executing; rerun tests"
            stopped = (result.get("error") or {}).get("code") in {"timeout", "cancelled"}
            # Built-in runners count results in the output; runner command uses the exit code.
            if stopped or (result.get("truncated") and cycle["runner"] != "command"):
                if self.phase != "test_first":
                    self.phase = "verify"
                return "Test execution was incomplete; rerun to get a complete result"
            exit_code = result.get("exit_code")
            missing = not_started(result)
            if before.get("baseline"):
                recorded = self._record_baseline(
                    exit_code == 0 and result.get("status") == "success"
                )
                return missing or recorded
            if cycle["runner"] == "command":
                # Exit 126 and 127 mean the command could not run at all.
                passed, failed = exit_code == 0, exit_code not in (None, 0, 126, 127)
            else:
                passed, failed = runner_counts(cycle["runner"], result["output"])
                if cycle["runner"] == "pytest":
                    # Only exit 1 indicates failed tests; e.g. 5 means none were collected.
                    failed = exit_code == 1 and failed
            if cycle["runner"] == "unittest" and failed:
                failed = unittest_red(result["output"], cycle["test"], cycle["cwd"])
            if cycle["runner"] == "cargo":
                locations = [str(cycle["test"]), str(cycle["test"].relative_to(cycle["cwd"]))]
                for diagnostic in result["output"].split("error[")[1:]:
                    if diagnostic.startswith(("E0425]", "E0432]", "E0433]", "E0599]")):
                        failed |= any(
                            re.search(r"^\s*--> " + re.escape(path) + ":", diagnostic, re.MULTILINE)
                            for path in locations
                        )
            if exit_code is not None and exit_code != 0 and failed and cycle["checked"] is not True:
                return (
                    "Gear Fifth has not yet run the baseline for this cycle"
                    if cycle["checked"] is None
                    else "This cycle's commands failed before any change, so it cannot show "
                    "red. Start a new tdd_cycle with commands that pass here now"
                )
            if exit_code is not None and exit_code != 0 and failed:
                cycle["frozen"] = before["test"]
                self.phase = "implement"
            elif exit_code == 0 and result.get("status") == "success" and passed and not failed:
                if cycle["frozen"] is None:
                    return "The test already passes. Add a failing regression before changing production code"
                runs = (
                    2
                    if cycle["runner"] == "command"
                    else successful_runs(cycle["runner"], result["output"])
                )
                if before["verification"] and runs >= 2:
                    return self._plan_check()
                else:
                    self.phase = "verify"
                    return "Focused test passes · run the full test suite before completion"
            else:
                if self.phase != "test_first":
                    self.phase = "verify"
                return (
                    missing
                    or "No completed test result was recognized. Command errors or zero tests do not establish red or green"
                )
        elif result.get("changed_paths"):
            self.verified = None
            paths = {str(Path(path)) for path in result["changed_paths"]}
            if paths <= {str(cycle["test"])}:
                cycle["frozen"], self.phase = None, "test_first"
            else:
                self.dirty, self.phase = True, "verify"
                self.changed.update(paths - {str(cycle["test"])})
                self.passing_suites.clear()
        else:
            return None
        return LABELS[self.phase]

    def automatic_run(self, action: dict, result: dict) -> str | None:
        """Return the registered command Gear Fifth runs itself after this edit, if any.

        Running the test right after the test is written, and verification right after
        a code edit, saves the model a request for each run.
        """
        cycle = self.cycle
        name = action.get("call", action).get("name")
        if not cycle or result.get("status") != "success":
            return None
        if name == "tdd_cycle":
            return cycle["baseline_command"] if cycle["checked"] is None else None
        if name not in {"write", "edit"}:
            return None
        paths = {Path(path) for path in result.get("changed_paths", [])}
        if self.phase == "test_first" and paths == {cycle["test"]}:
            return cycle["command"]
        if (
            self.phase in {"implement", "verify"}
            and paths
            and cycle["frozen"] is not None
            and cycle["test"] not in paths
        ):
            return cycle["verification_command"]
        return None

    def _record_baseline(self, passed: bool) -> str:
        cycle = self.cycle
        cycle["checked"] = passed or cycle["new_test"]
        if passed:
            self.passing_suites.add((cycle["suite"], cycle["cwd"]))
            return "baseline: passes before any change"
        hint = _use_found(
            cycle["cwd"],
            cycle["test"].relative_to(cycle["cwd"]),
            (cycle["command"], cycle["suite"]),
        )
        if cycle["new_test"]:
            # A project without tests yet may fail its suite; that alone does not block TDD.
            return (
                "The suite fails before any change. If the project already has tests, "
                "verification cannot pass: start a new tdd_cycle with a suite_command that "
                f"passes here now{hint}. If it has no tests yet, carry on"
            )
        return (
            "These commands fail before any change, so this cycle could neither show red "
            f"nor pass verification. Start a new tdd_cycle with commands that pass here now{hint}"
        )

    def _plan_check(self) -> str:
        """Prepare the change check that must pass before the cycle turns green."""
        cycle = self.cycle
        changes = [
            FileChange(Path(path), before, _content(Path(path)))
            for path, before in cycle["baseline"].items()
        ]
        changes = [change for change in changes if change.units]
        units = [unit.label for change in changes for unit in change.units]
        self.phase = "verify"
        if not units:
            self.phase, cycle["frozen"] = "test_first", None
            return "The test now passes without any change since it failed, so its failure did not come from missing code. Make the test fail for this behavior first"
        if len(units) > MAX_UNITS:
            return (
                f"This behavior changed {len(units)} functions or blocks (limit {MAX_UNITS}): "
                f"{', '.join(units)}; split it into smaller behaviors, one cycle each"
            )
        self.pending_check = {
            "changes": changes,
            "command": cycle["command"],
            "cwd": cycle["cwd"],
            "implementation": self._implementation(),
        }
        return f"tests pass · checking that each change is needed ({len(units)} to check)"

    def finish_check(self, results: list[tuple[Unit, bool]]) -> str:
        """Turn green only when the test fails with any single change undone."""
        plan, self.pending_check = self.pending_check, None
        unneeded = [unit.label for unit, needed in results if not needed]
        if plan is None or unneeded:
            self.phase, self.verified = "verify", None
            return (
                "Not needed by this behavior's test (it still passes without them): "
                f"{', '.join(unneeded)}. Remove them, or test them in a later cycle, "
                "then run verification_command again"
            )
        if self._implementation() != plan["implementation"]:
            self.phase = "verify"
            return (
                "Implementation files changed during the change check; rerun verification_command"
            )
        self.phase, self.dirty, self.verified = "green", False, plan["implementation"]
        self.passing_suites.add((self.cycle["suite"], self.cycle["cwd"]))
        checked = ", ".join(unit.label for unit, _ in results)
        return f"{LABELS['green']} · each change is needed: {checked}"

    def check_failed(self, message: str) -> str:
        self.pending_check, self.phase, self.verified = None, "verify", None
        return f"The change check could not finish: {message}. Rerun verification_command"

    def completion(self) -> None:
        if not self.attempted:
            return
        valid = (
            self.phase == "green"
            and self.verified is not None
            and self._implementation() == self.verified
            and self.cycle
            and self.cycle["frozen"] is not None
            and _hash(self.cycle["test"]) == self.cycle["frozen"]
        )
        if not valid:
            raise _blocked(
                "TDD is unfinished. Demonstrate red, implement, and run verification_command: the unchanged test and full suite must pass before completion"
            )


State = TddState
