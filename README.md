<div align="center">

<img src="docs/images/icon.png" alt="" width="96">

# Gear Fifth

**Keep up with your coding agent.**

Gear Fifth is an open-source AI coding agent for the terminal and desktop.
Follow each prompt through file edits and test runs, pause before a change,
or try another approach from a checkpoint. Use a local model or a hosted provider.

[![Release 0.3.0](https://img.shields.io/badge/release-0.3.0-1f6fd1)](CHANGELOG.md)
[![MIT license](https://img.shields.io/badge/license-MIT-2ea44f)](LICENSE)
[![Python 3.12+](https://img.shields.io/badge/python-3.12%2B-3776ab)](pyproject.toml)
[![macOS, Linux, WSL2](https://img.shields.io/badge/runs%20on-macOS%20%C2%B7%20Linux%20%C2%B7%20WSL2-555)](docs/LINUX_WINDOWS.md)

[Install](#install) · [Getting started](#getting-started) · [Activity and Changes](#activity-and-changes) · [Desktop app](#desktop-app) · [Features](#features) · [Documentation](#documentation)

<img src="docs/images/terminal.png" alt="Gear Fifth in the terminal. The agent adds a test for an order at the minimum total, changes the filter from greater than to greater than or equal, and runs two tests. Steps groups these actions under the original prompt." width="100%">

</div>

## Install

Gear Fifth runs on macOS, Linux and Windows through WSL2. Install Git and
[uv](https://docs.astral.sh/uv/getting-started/installation/). uv can install
Python 3.12 or newer for you.

**Terminal**

```sh
uv tool install git+https://github.com/Vineet829/gearfifth
```

**Terminal and desktop app**

```sh
uv tool install --reinstall "gearfifth[app] @ git+https://github.com/Vineet829/gearfifth"
```

<details>
<summary>Desktop requirements, PDF support and updates</summary>

The desktop app uses Qt for Python. It requires macOS 14 or newer on Apple
silicon or Intel, or Linux with glibc 2.34 or newer on x86_64 or 2.39 or newer
on ARM64. The Qt packages take about 1.2 GB on disk on macOS.

To read PDFs, use `gearfifth[pdf]` or `gearfifth[app,pdf]` in the second
command. Run `uv tool upgrade gearfifth` to update or `uv tool uninstall gearfifth`
to uninstall. Your settings and sessions stay in `~/.gearfifth`.

</details>

Working from a checkout? Follow the [local setup guide](CONTRIBUTING.md#set-up).

## Getting started

```sh
cd your-project
gearfifth
```

On first launch, Gear Fifth looks for a running local model server. Run
`gearfifth connect` to choose a model or switch providers.
[See supported models and setup instructions](docs/MODELS.md).

Use `Tab` to choose a mode. In a project with an order filter, you could try
these two prompts in the same session.

1. **Plan** — Where does this project filter orders, and which tests cover it?
2. **Build** — Include orders equal to the minimum total. Add a regression test
   and run the suite.

## Activity and Changes

Both interfaces have two main tabs. **Activity** shows what the agent did.
**Changes** shows the resulting file diffs. Switching tabs keeps your place.

| View | What you can inspect |
| --- | --- |
| **Activity → Steps** | Open a prompt to review actions, approvals and test results. |
| **Activity → Timelines** | Review a checkpoint, compare changes or try another approach in a separate workspace. |
| **Activity → Rules** | Choose when the agent should pause or notify you. |
| **Changes** | Review session edits and Git's staged and unstaged changes. |

The screenshots show a demo project. **Steps** shows when the agent ran
the tests. **Changes** shows the fix in `orders.py`, where `>` became `>=`.

### Terminal shortcuts

| Key | Action |
| --- | --- |
| `Tab` | Cycle through Plan, Build and TDD |
| `Shift+Tab` | Switch between Ask and Auto |
| `Enter` during a task | Send a follow-up instruction |
| `F2` | Show or hide the side panel |
| `F3` or `Ctrl+G` | Move focus between the message box and the panel |
| `F4` | Open Timelines directly |
| `Esc` | Go back in the panel, or stop a running task from the message box |
| `/help` in the message box | List commands and shortcuts |

## Desktop app

Run `gearfifth-app` from your project folder. The same modes and permissions
apply in both interfaces.

<img src="docs/images/desktop-app.png" alt="Gear Fifth desktop app with the session list, the completed order filter task and the Changes tab showing the one-line fix in orders.py." width="100%">

## Features

- **Step controls.** Pause a task, advance one step or resume. Open a
  background command to read its output or request a stop.
- **[Test-driven development](docs/TDD.md).** TDD mode requires a failing test
  before production edits. Gear Fifth then runs the focused test and the suite.
- **[Permissions](docs/ISOLATION.md).** Ask and Auto run commands on the host.
  Auto prompts for unrecognized programs and other flagged actions. Use
  `/sandbox` for operating-system isolation on supported systems.
- **[Session history and undo](docs/UNDO.md).** Run `gearfifth --continue` to
  reopen the latest session in this folder or `gearfifth --resume` to choose
  one. Use `/undo list` to review what you can restore.
- **[Tools and integrations](docs/MCP.md).** Connect MCP servers, work with
  [documents](docs/DOCS_MODE.md), or use Gear Fifth through
  [VS Code](editors/vscode/README.md) or an [ACP client](docs/ACP.md).

## Documentation

| Guide | What it covers |
| --- | --- |
| [Connecting models](docs/MODELS.md) | Local servers, hosted providers and keys |
| [Terminal and desktop](docs/FRONTENDS.md) | Controls, panels, shortcuts and settings |
| [Background commands](docs/BACKGROUND_JOBS.md) | Running commands, logs and stopping a job |
| [Command isolation](docs/ISOLATION.md) | Approval policies and sandbox boundaries |
| [Undo and checkpoints](docs/UNDO.md) | Recovery, branches and comparisons |
| [Known limits](docs/KNOWN_LIMITS.md) | Limitations and unverified workflows |
| [Changelog](CHANGELOG.md) | Released and unreleased changes |
| [All guides](docs/README.md) | Complete documentation index |

## Contributing

See the [contribution guide](CONTRIBUTING.md), [security policy](SECURITY.md)
and [code of conduct](CODE_OF_CONDUCT.md).

## License

[MIT](LICENSE)
