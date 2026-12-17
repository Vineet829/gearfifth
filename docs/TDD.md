# TDD mode

Press **Tab** to cycle Plan → Build → TDD, type `/mode tdd`, or launch `gearfifth --mode tdd`. Describe a coding task normally. The same conversation and input area stay in place, and a short status shows the current step.

Use test-driven development for one behavior at a time. For example, ask
the agent to include orders at the minimum price and cover that case with
a regression test.

1. Check the existing test results.
2. Add a test that demonstrates the problem. Production edits stay blocked
   until a failing test establishes the problem.
3. Make the change and check both the focused test and the project suite.
4. Review the change check before approving it. It can temporarily modify
   the listed files and run tests several times. One approval covers the
   entire check.

The task stays unfinished if verification fails. Use Build for setup,
dependency changes, documentation and larger refactors.

## Supported projects

The project and its test runner must already be installed.

**Any language.** With runner `command`, the model gives `test_command`, which runs the test file, and `suite_command`, which runs the project's tests that can run here. Red and green come from exit codes. Exit 126 and 127 mean the command could not run, so they count as neither. Gear Fifth finds the commands for common projects, so the model can leave them out:

| Project file | Test file command | Suite command |
|---|---|---|
| `go.mod` | `go test ./FOLDER` | `go test ./...` |
| `pom.xml` | `mvn -q test -Dtest=NAME` | `mvn -q test` |
| `gradlew` with `build.gradle` or `build.gradle.kts` | `./gradlew test --tests NAME` | `./gradlew test` |
| `package.json` with a `test:unit`, `test-unit`, `unit` or `test` script that runs vitest, jest or mocha | the local runner in `node_modules/.bin` with the script's options exactly as written (quotes included) and the test file | the same without the test file |

A script that is more than one plain command, with `;`, `&`, `|`, `<`, `>`, a backquote or a line break, is not reused: give `test_command` and `suite_command` yourself.

A Cargo project gets runner `cargo`. A project with pytest settings gets runner `pytest`. A command left out is filled in from the ones Gear Fifth found. When the model's `suite_command` only reruns the test file, Gear Fifth uses the suite it found and says so; without found commands, it refuses that suite.

**Built-in runners.** These read test counts from the runner's output:

| Runner | Test file, relative to the project folder | Regression command | Full suite |
|---|---|---|---|
| Cargo | `tests/NAME.rs` | `cargo test --offline --test NAME` | `cargo test --offline` |
| pytest | `test_*.py` or `*_test.py` | `python3 -B -m pytest ./PATH` | `python3 -B -m pytest` |
| unittest | `test_*.py` or `*_test.py` | `python3 -B -m unittest -- PATH` | `python3 -B -m unittest discover -s . -p '*test*.py'` |
| Node | `*.test.js`, `*.test.mjs`, `*.test.cjs`, `*.test.ts` | `node --test ./PATH` | `node --test` |

Full-suite execution is scoped to the chosen project directory and its runner's discovery configuration. TypeScript with the Node runner requires a Node version that can execute the project's test directly. Cargo dependencies must be available offline. The commands find `python3`, `node` and `cargo` on your `PATH`, never in Gear Fifth's own environment, so the project needs its own; when the shell finds no such program (exit 127), the run counts as neither red nor green and Gear Fifth names the program that is missing. A subproject can use its own workspace-relative directory. Paths accept letters, digits, `_`, `-`, `/` and `.`; absolute paths and `..` are rejected.

A focused test alone cannot complete a cycle. Use Build for general shell
commands. In TDD, other shell commands require read-only isolation. Keep
your test commands and project dependencies available on the project PATH.
Use Cargo integration tests for Rust. Inline Rust unit-test editing and
multi-file test fixtures are outside the supported workflow.

## Baseline

A pre-existing failure can block a cycle. Check the project environment and
run the suite manually if the command fails. For a new test file, a failing
baseline suite can be a warning because the project may have no tests yet.

## Test output

Successful runs show a short summary. You can review the recorded command
and output in the session history, subject to [output limits](COMMAND_LOGS.md).
For a custom `command` runner, check the exit code even when output is cut.

## What is verified

A passing cycle needs a failing test followed by successful verification
with that test unchanged. Cancelled or incomplete checks can leave a cycle
unfinished. Built-in runners require recognizable results with passing tests.
A new task starts with fresh evidence, including after a resume.

The change check can reject unnecessary edits. Split a behavior that changes
more than five units into smaller tasks. Avoid simultaneous edits during a
check. After an interruption, look for a recovery notice and backups in
`~/.gearfifth/tdd-check/`. Build or TDD can recover an unchanged file on
restart. Plan and read-only sessions leave recovery to you. Review any
warning before touching a file that changed during recovery.

Passing tests only cover the cases the suite exercises. Review the assertions
and run any additional checks the project needs. Tests and build scripts can
have side effects. [Command isolation](ISOLATION.md) is a separate setting.
