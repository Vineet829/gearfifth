# Scripts

Developer scripts for working on Gear Fifth in a clone. To only use Gear Fifth,
install it with one command instead; see the [README](../README.md#install).
None of them needs a model account or an API key, and none
needs a running model: the checks use temporary home folders and local fixture
model servers. A model server that runs on your computer is never asked: the
programs the gate starts refuse the default addresses of Ollama, LM Studio and
the other local servers (`program_env.py`). Run `bash scripts/install.sh` first; it
creates `.venv`.

`bash scripts/check.sh` is the gate. It runs Ruff, the Python tests, the VS Code
extension tests and the twelve `*_cli.py` suites marked "yes" below. The Python
tests include `tests/python/test_check_wheel.py`, which installs the built
package with `uv tool install` into temporary folders, as users install it, and
starts it from another folder; it is skipped when uv is missing. Every suite
except `signals_cli.py` and `strict_cli.py` accepts `--case NAME` to run one
case; `--help` lists the names.

| Script | What it is for | Network or model account | Run by the gate |
|---|---|---|---|
| `check.sh` | The offline gate. It first checks for `.venv`, Node.js 20 or newer, Cargo 1.85 or newer, `ps` and `pgrep`, and names anything missing, and stops when `TMPDIR` is inside the home folder. Then: Ruff lint and format check of every Python file, `pytest tests/python`, `node --test` for the VS Code extension, and the CLI suites below. It runs every stage, prints each stage's name and result, and ends with a one-line summary. | None | It is the gate |
| `install.sh` | Sets up a clone for working on Gear Fifth; its help and last lines name the one-command install for using it. Creates `.venv` with `uv sync --frozen`, so the versions in `uv.lock` are installed. Stops with a message when uv is missing. `UV_PYTHON` selects the Python version. Does not replace your Gear Fifth configuration, and writes nothing outside the checkout unless you pass `--link`: then it links the `gearfifth` commands into `~/.local/bin`, never replaces a file there that is not its own link, and says when that folder is not on `PATH`. Its last lines print the command to run next. | Network to download packages unless they are cached; no model account | No (run it before the gate) |
| `smoke_cli.py` | Basic end-to-end checks of the installed `gearfifth` command against a local fixture model. | None | Yes |
| `signals_cli.py` | SIGTERM and SIGHUP stop Gear Fifth cleanly at the prompt, at an approval and during a command. | None | Yes |
| `ui_cli.py` | Drives the terminal UI with real keystrokes through a pseudo-terminal. | None | Yes |
| `tdd_cli.py` | TDD mode through the real CLI, real files and Python's test runner. | None | Yes |
| `features_cli.py` | Recovery, context, resume and isolation cases through the real CLI. Other suites import its fixture functions. Cases that need command isolation print `SKIP` with the reason when Linux lacks bubblewrap 0.12.0 or newer or unprivileged user namespaces. | None | Yes |
| `program_env.py` | The environment of the programs the CLI suites start: their own home folder, a plain PATH, and the refusal of the default addresses of local model servers (`tests/python/local_servers.py`), so that no suite reaches one that runs on this computer. `tests/python/test_local_servers.py` checks it. | None | Used by every suite |
| `integrations_cli.py` | MCP servers and live command output through the real CLI. | None | Yes |
| `memory_cli.py` | User-owned memory through the real CLI. | None | Yes |
| `output_cli.py` | Recoverable command output through the real CLI. | None | Yes |
| `jobs_cli.py` | Background commands through the real CLI. | None | Yes |
| `risk_cli.py` | Risky agent proposals through the real CLI: deletions, refusals, reaching outside the workspace and protected files under Auto on this computer and in the sandbox of Sandbox, and left-behind processes. | None | Yes |
| `approval_cli.py` | Drives the approval box with real keystrokes through a pseudo-terminal: each kind of action at several sizes, its keys, what to do instead, the second box of strict checks, stray keys, long actions and plain terminals. `--screens FOLDER` saves the rendered screens there as text. | None | Yes |
| `strict_cli.py` | Strict checks on and off and `/undo` in the terminal with real keystrokes: strict asks twice and its second box starts on No, strict off asks once, `/undo` puts back a deletion, resume keeps the last switch, Auto asks before what cannot be undone, and Sandbox asks nothing. `--screens FOLDER` saves the rendered screens there as text. | None | Yes |
| `check_wheel.py` | Builds a wheel, installs it outside the checkout in a fresh virtual environment with the locked dependencies, then runs selected tests and a CLI smoke case against it. Then it installs the same wheel with `uv tool install` into temporary tool folders and runs `gearfifth --version` and a first start from another folder. Needs `uv`. | Network to download packages unless they are cached; no model account | The `uv tool install` part, through `tests/python/test_check_wheel.py` in `pytest` |
| `check_webview.py` | Checks the VS Code extension's webview assets in Chromium with a fixture editor API. It waits for the answer delay before pressing Approve or Deny and sends approvals with `display`, as the server does. Run with `uv run --no-project --with playwright python scripts/check_webview.py --output NEW_DIRECTORY`. | Network to fetch Playwright unless cached; needs an installed Chromium or Chrome; no model account | No |
| `check_extension_host.py` | Runs the VS Code extension tests inside a real VS Code with isolated user data. Needs VS Code installed. | None | No |
| `check_linux_isolation.py` | Runs the Linux isolation tests in disposable Docker containers built from `linux_isolation.Dockerfile`, where they must run rather than skip; the containers run without a network. Needs Docker. | Network to pull the base image and packages when the image is built; no model account | No (on Linux, `pytest` in the gate runs the same tests when the system allows them) |
| `linux_isolation.Dockerfile` | The container image used by `check_linux_isolation.py`. | See `check_linux_isolation.py` | No |
| `gearfifth_wsl.py` | Windows launcher that runs a Gear Fifth installation and project inside WSL2. Standard library only. | None | Its unit tests run in `pytest` (`tests/python/test_wsl_launcher.py`) |
| `runtime_provenance.py` | Records which Gear Fifth sources, interpreter and dependency versions a check ran against. Used by `check_wheel.py`. | None | Its unit tests run in `pytest` (`tests/python/test_runtime_provenance.py`) |
