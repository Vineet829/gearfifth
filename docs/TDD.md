# TDD mode

Press **Tab** to cycle Plan → Build → TDD, type `/mode tdd`, or launch `gearfifth --mode tdd`. Describe a coding task normally. The same conversation and input area stay in place, and a short status shows the current step.

TDD (test-driven development: write a failing test first, then only the code that makes it pass) works one behavior at a time. Each behavior gets its own cycle:

1. The model states one behavior in one sentence and calls `tdd_cycle` with a test file. Gear Fifth fills in the project's test commands when it finds them.
2. Gear Fifth runs the test file and the project's suite before any change. This is the baseline. Commands that already fail could neither show a failing test nor pass verification, so Gear Fifth refuses that cycle at once.
3. The model writes or extends the test. Gear Fifth runs it. Production edits stay blocked until the test fails.
4. The model changes production code while the failing test stays frozen. After each code edit, Gear Fifth runs the test and then the suite.
5. When both pass, Gear Fifth undoes each changed function, method, class or constant in turn and reruns the test. The cycle turns green only when the test fails without each change. A change the test does not need is rejected.
6. The model starts another cycle for the next behavior.

The core enforces this sequence independently of the model prompt. Gear Fifth runs the commands itself, so a cycle needs no model request per test run. A final answer with unfinished TDD work receives one continuation reminder, then ends with an error if it is still unfinished. Read-only questions do not require tests. Permissions and approvals apply as usual, except that the change check in step 5 asks once for the whole check: the approval names the test command, the folder and every change it will undo and restore. Each of its runs is recorded in the session log and the command log like any other command.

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

The agent receives `command` for red and `verification_command` for green. Verification runs the test first, then the suite with `&&`, so a discovery rule cannot silently skip the test. A passing focused run alone leaves the task unfinished.

Only the registered commands change state in TDD; your hooks run there without write access to the workspace (see [hooks](HOOKS.md)). With OS command isolation, other shell commands run read-only, so the model can look around without changing files. Without isolation, TDD refuses them. Use Build for setup, dependency installation and general commands. The app never switches mode for the model. Inline Rust unit-test editing and multi-file test fixtures remain outside this version's supported workflow. A Cargo integration test can exercise public Rust APIs, and the full Cargo suite also runs existing inline unit tests.

## Baseline

- Before any change, Gear Fifth runs `test_command && suite_command`. For a new test file, it runs only the suite.
- If the baseline fails, Gear Fifth says so right away. When the model chose its own commands and Gear Fifth found others, the message says to leave the commands out. The model then starts a new cycle with commands that pass here, for example a suite without browser tests that this machine cannot run.
- For a new test file, a failing suite is only a warning: a project with no tests yet can fail its suite.
- A suite that passed since production code last changed is not run again.

## Test output

- When a run that Gear Fifth started passes, the model sees only its last 6 lines, because runners print their totals last. The session log keeps the full output.
- A failing run keeps its full output, up to the tool output limit.
- With runner `command`, a run whose output was cut still counts by its exit code.

## What is verified

With runner `command`, red needs a nonzero exit after a passing baseline. With a built-in runner, red needs a nonzero exit and recognized test-failure output. Cargo also accepts missing-symbol/method diagnostics (`E0425`, `E0432`, `E0433`, `E0599`) whose primary location is the registered test, so a test can name an API before it exists. For unittest, a test module that fails to load counts only when it names a missing import, such as `cannot import name 'slugify'`; a missing module or package of the registered test itself (for example, running from the wrong directory) and syntax errors do not count. Pytest requires exit 1 and a failure in its result summary. Unrelated compiler and command errors do not establish red.

Green needs a successful verification exit and a prior red result for the same unchanged test. Built-in runners also need recognized nonempty passing results from both runs and no reported failures. Cancelled, timed-out and zero-test runs cannot establish green; with a built-in runner, truncated output cannot either. All-skipped or expected-failure-only unittest runs are not counted as passing tests. Gear Fifth checks the frozen test again after approval and before execution. Test changes invalidate earlier evidence; tracked implementation changes during a run or after green prevent successful completion until verification runs again.

The change check groups every change since the cycle began by the definition around it: a function, method, class or constant, or a line range outside any definition. It undoes one unit at a time in place, reruns the test and restores the file. A backup under `~/.gearfifth/tdd-check/` survives a crash, and Gear Fifth restores it on its next start in Build or TDD mode in that folder; it never overwrites a file that changed in the meantime. A start in Plan, or in the read-only sandbox, changes no file: a warning names what was left and where Gear Fifth's copy is. A backup that cannot be checked, for a file that became unreadable, a folder or a link, is kept and named in a warning; it never stops a start. A change check holds its folder's lock from the first undo to the last restore: another session opened in the same folder meanwhile leaves the files alone and says that a check is running, and a second check waits up to two seconds, then stops with that reason. A behavior that changes more than 5 units must be split into smaller cycles. Refactors, docs and configuration belong in Build mode.

Each new task, including after resume, starts with fresh TDD evidence. Old session output does not authorize production edits. Session logs and exports retain test commands, results and progress. Current versions read earlier sessions; older Gear Fifth versions need updating to read sessions containing TDD events.

This is a workflow gate. It cannot prove that assertions cover the requested behavior, that reported output is truthful, or that all regressions are caught. The suite command determines what verification covers. Code inside tests and build scripts can have side effects; OS command isolation remains a separate setting. Review test quality and run additional checks such as linting or builds when appropriate.

During the change check, a timeout or missing exit code leaves the cycle unfinished. For pytest, a reverted unit establishes necessity only when the test reports a failure with exit 1. Empty collection, collection errors and incomplete pytest output leave the check inconclusive.

## Verification

`scripts/tdd_cli.py` drives the installed `gearfifth` using temporary projects, a scripted local model and actual unittest, pytest, Node and Cargo runs. Its 14 scenarios cover red → implementation → full-suite green, a new Rust API referenced before it exists, blocked premature edits and unrelated shell commands, frozen assertions, unfinished completion, fresh evidence after resume, external file changes, zero tests, initially passing tests, timeouts, regressions elsewhere in the project, multiple cycles and refactoring. The terminal fixture checks Tab through all three modes without losing the draft.

Python tests in `tests/python/test_tdd.py`, `test_tdd_changes.py`, `test_tdd_check.py`, `test_tdd_commands.py`, `test_workflows.py` and `test_core.py` cover runner `command`, command detection, the baseline, automatic runs, output summaries, the change check and its crash recovery, read-only exploration, empty suites and the single completion reminder.

These are application contract tests. They do not establish broad compatibility with every runner version.
