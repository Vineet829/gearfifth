# Contributing to Gear Fifth

Thank you for helping. This guide takes you from a fresh clone to a pull request.
Read it top to bottom once; after that, the command blocks are all you need.

- Client and extension interfaces: [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)
- Release steps: [docs/RELEASING.md](docs/RELEASING.md)
- Questions and bug reports: [GitHub issues](https://github.com/Vineet829/gearfifth/issues)

## Before you start

Open a pull request directly for:

- a documentation fix;
- a bug fix that comes with a test that fails without it;
- a small, self-contained improvement to one module.

Open an issue first, and wait for a maintainer's reply, before you work on:

- a new tool, provider, frontend, mode, command or configuration key;
- a change to approvals, policy, command isolation or the session journal format;
- a change to what the model sees: prompts, tool names, tool descriptions or
  schemas, orchestration, routing or context;
- a new dependency;
- a change that touches many modules.

Describe the problem, what you propose, and what you will not change.

## Set up

This section sets up a clone for working on Gear Fifth. To only use Gear Fifth,
you need no clone: install it with
`uv tool install git+https://github.com/Vineet829/gearfifth`, as the
[README](README.md#install) describes.

Supported contributor platforms are macOS and Linux. Native Windows is not
supported; use WSL.

| Tool | Version | Used by |
| --- | --- | --- |
| Python | 3.12, 3.13 or 3.14 | everything |
| [uv](https://docs.astral.sh/uv/) | tested with 0.12.19 | installing from `uv.lock` |
| Node.js | 20 or newer | editor tests and TDD checks |
| Rust with `cargo` | 1.85 or newer | the Rust TDD check |
| `ps` and `pgrep` | any | signal and background-job checks; part of macOS, package `procps` on Linux |
| git | any recent version | |

Use the dependencies pinned in `uv.lock`; the install script below does this.
It needs uv, and stops with a message when uv is missing. `UV_PYTHON` selects
the Python version, for example `UV_PYTHON=3.12`; uv downloads it when it is
missing.

### macOS

Install uv, Node.js and Rust with the method you prefer (for example Homebrew
for uv and Node.js, and [rustup](https://rustup.rs) for Rust). Then:

```sh
uv --version
node --version
cargo --version
git clone https://github.com/Vineet829/gearfifth.git
cd gearfifth
bash scripts/install.sh
.venv/bin/gearfifth --version
```

`scripts/install.sh` runs `uv sync --frozen`. It creates `.venv` inside the
checkout, with the development tools, and does not touch your Gear Fifth
configuration in `~/.gearfifth`. It writes nothing outside the checkout unless
you add `--link`, which links the checkout's `gearfifth`, `gearfifth-server`
and `gearfifth-acp` into `~/.local/bin` so they run from any
folder without activating `.venv`. That is
also where the one-command install puts its commands; `--link` leaves those in
place and says so, and `uv tool uninstall gearfifth` removes them first.

The optional parts are left out. `uv sync --frozen --extra pdf --extra app` adds
PDF reading and the desktop app's Qt packages to `.venv` (run it again after
`scripts/install.sh`, which syncs without them); the tests that need one of them
skip without it and say why.

### Linux

On Debian or Ubuntu, install the system packages and uv, then the same steps
as macOS. These commands were checked on Debian 13:

```sh
sudo apt-get install git nodejs cargo bubblewrap procps ca-certificates pipx
pipx install uv
export PATH="$HOME/.local/bin:$PATH"
git clone https://github.com/Vineet829/gearfifth.git
cd gearfifth
bash scripts/install.sh
```

Ubuntu 24.04 packages Node.js 18 and Cargo 1.75, which are too old. There,
install Node.js 20 or newer from [nodejs.org](https://nodejs.org) and Rust with
[rustup](https://rustup.rs) instead of the `nodejs` and `cargo` packages.

The command isolation tests need bubblewrap 0.12.0 or newer and a system that
allows unprivileged user namespaces. Without them, the gate skips those tests
and prints the reason; see [Linux isolation](docs/LINUX_WINDOWS.md#checks).

## The inner loop

Run the narrowest check that covers your change. All commands run from the
checkout root. The suite passes however it is started, also under `nohup` or in
the background with `&`. Both hand every child SIGINT, SIGQUIT or SIGHUP as
ignored, so a test that starts Gear Fifth and sends it a signal sets those signals
back to their defaults for the process it starts. Times were measured on an Apple M1 Pro Mac with 10 cores.

```sh
# One test file (under 1 s)
.venv/bin/python -m pytest tests/python/test_config.py

# One test
.venv/bin/python -m pytest "tests/python/test_sdk.py::test_events_commands_and_provider_use_one_runtime_and_close_once"

# Tests whose names match a keyword (about 5 s)
.venv/bin/python -m pytest tests/python -k export

# One case of a CLI suite (1 to 3 s)
.venv/bin/python scripts/features_cli.py --binary .venv/bin/gearfifth --case sessions
.venv/bin/python scripts/smoke_cli.py --binary .venv/bin/gearfifth --case coding

# Lint, and format only the files you changed
.venv/bin/ruff check
.venv/bin/ruff format src/gearfifth/config.py tests/python/test_config.py
```

Python tests live in `tests/python/` and are named after the module they cover,
for example `test_session.py` for `src/gearfifth/session.py`. The CLI suites in
`scripts/*_cli.py` run the installed `gearfifth` against a local fake model server,
with a temporary home and project. Every suite except `scripts/signals_cli.py`
and `scripts/strict_cli.py` accepts `--case`; run a suite with `--help` to list
its cases. A whole suite takes 3 to 85 seconds.

## The full gate

Run the full gate before you open a pull request:

```sh
bash scripts/check.sh
```

The gate first checks that `.venv`, Node.js 20 or newer, Cargo 1.85 or newer,
`ps` and `pgrep` are present, and names each one that is missing. It also
stops when the temporary folder (`TMPDIR`) is inside your home folder, because
the tests run commands only in temporary folders outside it. It puts
`.venv/bin` first on `PATH` for its stages, so every Python it starts, including
the `python3` that tests and TDD fixture projects run, comes from `.venv`. The
gate does not depend on the Python on your `PATH`.

It takes about 15 minutes on an Apple M1 Pro Mac with both extras. pytest takes
about 11 minutes and `scripts/features_cli.py` about 90 seconds. The gate prints the
name of each stage before it runs and its result after. It runs every stage,
even after one fails, and ends with one summary line that names the failed
stages. It runs these stages, in order:

| Stage | What it checks |
| --- | --- |
| `ruff check` | Lint rules E4, E7, E9, F and I (import order) on every Python file |
| `ruff format --check` | Formatting of every Python file |
| `pytest tests/python` | Unit and integration tests of `src/gearfifth`, with temporary homes and scripted providers; also the built package installed with `uv tool install` into temporary folders, as users install it, offline once uv's cache is warm |
| `node --test editors/vscode/test/*.test.js` | The VS Code extension's transport, webview and recovery logic; no `npm install` needed |
| `scripts/smoke_cli.py` | Plan blocking an edit, an approved edit and check, resume, approval timeouts, type-ahead and the REPL |
| `scripts/signals_cli.py` | SIGTERM and SIGHUP while idle, at an approval and during a command; restored terminal settings; exit 141 on a closed pipe |
| `scripts/ui_cli.py` | The terminal screen with real keystrokes: completion, modes, approvals, details, narrow and plain terminals, the composer and the `/model` list |
| `scripts/tdd_cli.py` | TDD mode on real unittest, pytest, Node and Cargo projects |
| `scripts/features_cli.py` | Recovery, undo, guidance, context, sessions, usage, provider edge cases and OS isolation (Seatbelt or bubblewrap) through the CLI |
| `scripts/integrations_cli.py` | MCP servers over HTTP and SSE, denied modes, timeouts, oversized results and live command previews |
| `scripts/memory_cli.py` | Project notes: correction, recall, forgetting, scope and damaged stores |
| `scripts/output_cli.py` | Saved command output: recall, resume, forgetting, unavailable storage and TDD evidence |
| `scripts/jobs_cli.py` | Background commands: reconnect, cancel, timeout, capacity, sandbox scope and damaged output |
| `scripts/risk_cli.py` | Risky agent proposals: deletions, refusals, reaching outside, its own limits, content and web pages, runaway and left-behind processes, stopping, resume, isolation settings and subagents |
| `scripts/approval_cli.py` | The approval box with real keystrokes: each kind of action at several sizes, its keys, what to do instead, the second box of strict checks, stray keys, long actions and plain terminals |
| `scripts/strict_cli.py` | Strict checks on and off with real keystrokes: two questions or one, the second box starting on No, `/undo` of a deletion, resume after a switch, Auto and Sandbox |

Each `scripts/*_cli.py` suite runs the installed `gearfifth` with
`--binary .venv/bin/gearfifth`.

No check needs a model account, an API key or network access to a provider.
Every check uses temporary homes and loopback model servers.

The whole gate passes on a clean checkout on macOS and on Linux, with Python
3.12, 3.13 or 3.14. Checks that need something the machine lacks are skipped
with a reason, not failed: the Seatbelt tests on Linux, and the Linux isolation
tests and isolated CLI cases without bubblewrap 0.12.0 or newer or unprivileged
user namespaces. pytest lists its skips with reasons in its summary; the CLI
suites print `SKIP:` lines. macOS is needed to verify Seatbelt behaviour.

## Continuous integration

Every pull request and every push to `main` runs
[.github/workflows/ci.yml](.github/workflows/ci.yml). It has a lint job, and a
gate job on macOS and on Ubuntu 24.04 for each of Python 3.12, 3.13 and 3.14.
Each gate job installs the tools listed under [Set up](#set-up), then runs
`bash scripts/install.sh` and `bash scripts/check.sh`, the same commands as
above. The workflow has read-only access to the repository and uses no secrets.

CI does not run the Linux isolation tests. They need bubblewrap 0.12.0 or
newer, and Ubuntu 24.04 ships bubblewrap 0.9.0, so on the CI runners the gate
skips `tests/python/test_linux_isolation.py` and the isolated cases of the CLI
suites. Run them on a Linux machine with bubblewrap 0.12.0 or newer that allows
unprivileged user namespaces, for example Debian 13. Set it up as described
under [Linux](#linux), then run the gate with
`GEARFIFTH_LINUX_ISOLATION_REQUIRED=1`, which turns those skips into failures:

```sh
GEARFIFTH_LINUX_ISOLATION_REQUIRED=1 bash scripts/check.sh
```

To run only the isolation tests:

```sh
GEARFIFTH_LINUX_ISOLATION_REQUIRED=1 .venv/bin/python -m pytest tests/python/test_linux_isolation.py
```

With Docker, `scripts/check_linux_isolation.py` runs the same tests in
containers; see [Linux isolation](docs/LINUX_WINDOWS.md#checks).

## Commits

Write one-line [Conventional Commits](https://www.conventionalcommits.org/):

```text
type(scope): summary
```

- Types: `feat`, `fix`, `docs`, `test`, `refactor`, `perf`, `chore`.
- Common scopes: `core`, `cli`, `llm` (providers), `tools`, `session`, `tdd`,
  `terminal`, `protocol`, `config`, `sandbox`, `map`.
- Write the summary in the imperative and in plain words, for example
  `fix(session): keep the partial tail when a resume fails`.
- Make one commit for each coherent, verified change.

## Pull requests

Open the pull request against `main`. In the description, state the problem
and the resulting behaviour, the documentation you updated, how you validated
the change, and its limitations.

Checklist:

- [ ] An issue was agreed first, if the change is in the "open an issue first" list.
- [ ] `bash scripts/check.sh` passes on macOS or Linux, and CI is green.
- [ ] New behaviour and fixed bugs have tests that fail without the change.
- [ ] User-facing changes are described in the "Unreleased" section of
      [CHANGELOG.md](CHANGELOG.md) and in the relevant docs.
- [ ] `ruff format` ran only on the files you changed.
- [ ] Commits follow the commit style above.
- [ ] The description says whether the change alters what the model sees.
- [ ] No credentials, personal paths or real session data appear in code,
      fixtures, logs or the description.

A maintainer reviews every pull request. Expect questions about bounds,
cancellation and failure cases; see the coding standards below.

## Licence of contributions

Gear Fifth is released under the [MIT licence](LICENSE). By submitting a
contribution, you agree that it is licensed under the same MIT licence
(inbound = outbound). There is no contributor licence agreement. Submit only
work you have the right to license this way.

## Where to ask

Use [GitHub issues](https://github.com/Vineet829/gearfifth/issues) for questions,
bug reports and proposals. In a bug report, include:

- the output of `gearfifth --version`;
- your operating system and Python version;
- how you installed Gear Fifth;
- the model server, as `gearfifth models` names it (never an API key);
- the steps, what you expected, and what happened;
- if useful, an excerpt of `--json` output with private content removed;
- the crash record from `~/.gearfifth/crash`, if Gear Fifth printed one; see [crash records](docs/FRONTENDS.md#crash-records).

Report a security problem privately, never in an issue; see
[SECURITY.md](SECURITY.md). The project follows the
[code of conduct](CODE_OF_CONDUCT.md). Report a conduct problem privately with
the same form: open the **Security** tab, choose **Report a vulnerability**, and
start the title with "Conduct report".

## Coding standards

Gear Fifth should be straightforward to read, change and verify. Prefer explicit code
and a small public interface over clever abstractions.

### Structure and naming

- Keep reusable execution, policy, session and tool behaviour in their modules
  under `src/gearfifth/`. The CLI owns presentation and wiring; terminal assumptions
  do not belong in the core. Keep a module focused on one responsibility.
  Separate storage lifecycle, byte capture and retrieval when their invariants
  differ.
- Name types and functions for what they do. Use typed options for operations
  with several independent settings. Keep request validation, side effects and
  output formatting identifiable. Avoid nested expressions that obscure error
  handling.
- Comment invariants and reasons: what must remain true, why an ordering
  matters, or which guarantee a boundary enforces. Do not narrate obvious
  statements. Document public contracts, units, limits and incomplete outcomes.
- Prefer existing dependencies and repository conventions. A new abstraction or
  dependency should remove a concrete problem, with its tradeoff documented.
- Follow DRY for behaviour and invariants: frontends use `runtime.open_runtime`,
  the same local command parser, and the existing policy, execution and session
  paths. Centralize shared validation rather than copying it into each caller.
  Do not abstract unrelated code merely because it looks similar.

### Correctness and recovery

- Use `GearFifthError` and structured error records for external input and I/O.
  Reserve `assert` for an invariant established by the code. Do not silently
  replace an unknown outcome with success, an unavailable backend with weaker
  isolation, or missing usage with zero.
- Bound input, output, retained data and waits. Handle cancellation and dropped
  operations. Keep durable records separate from transient UI events and model
  context; partial records must say what is missing.
- Revalidate prepared actions and stale data at the applicable boundary. Reading
  a saved result must not replay its original side effect. Preserve the existing
  approval, workspace and TDD contracts when adding capabilities.
- Use async I/O for waits and cancellation. Do not offload blocking terminal
  input to a thread that survives a deadline.
- Keep wire and disk dictionaries compatible with the versioned protocol, and
  validate external values before side effects.

### Tests

- During development, run the checks affected by the change first. Run the
  full gate before a completed implementation is merged.
- Test observable behaviour and failure boundaries, rather than mirroring
  private implementation details.
- Keep fixtures deterministic where practical. Use readiness signals instead of
  fixed sleeps for concurrent behaviour.
- Keep test data and credentials separate. Use temporary homes and projects for
  integration checks. Do not put real secrets in source, snapshots or reports.
- The checks in this repository never call a real model.
