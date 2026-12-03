<div align="center">

<img src="docs/images/icon.png" alt="" width="96">

# Gear Fifth

**Keep up with your coding agent.**

An open-source AI coding agent for the terminal and desktop, with real-time
visibility into every step, step-level control and parallel timelines.
It runs on local open-weight models and on hosted providers.

[![Release 0.3.0](https://img.shields.io/badge/release-0.3.0-1f6fd1)](https://github.com/Vineet829/gearfifth/blob/main/CHANGELOG.md)
[![MIT license](https://img.shields.io/badge/license-MIT-2ea44f)](https://github.com/Vineet829/gearfifth/blob/main/LICENSE)
[![Python 3.12+](https://img.shields.io/badge/python-3.12%2B-3776ab)](https://github.com/Vineet829/gearfifth/blob/main/pyproject.toml)
[![macOS, Linux, WSL2](https://img.shields.io/badge/runs%20on-macOS%20%C2%B7%20Linux%20%C2%B7%20WSL2-555)](https://github.com/Vineet829/gearfifth/blob/main/docs/LINUX_WINDOWS.md)

[Install](#install) · [Getting started](#getting-started) · [Features](#features) · [Documentation](#documentation) · [Contributing](#contributing)

<img src="docs/images/terminal.png" alt="Gear Fifth in a terminal: the conversation on the left, and the Activity panel on the right with each step's time and outcome, a failed test run marked and the plan's progress" width="100%">

</div>

## Install

Gear Fifth runs on macOS and Linux, and on Windows inside WSL2. It needs git and
[uv](https://docs.astral.sh/uv/getting-started/installation/), which also
provides Python 3.12 or newer when needed.

```sh
uv tool install git+https://github.com/Vineet829/gearfifth
```

To include the desktop app:

```sh
uv tool install --reinstall "gearfifth[app] @ git+https://github.com/Vineet829/gearfifth"
```

<details>
<summary>Desktop app requirements</summary>

The `app` extra adds Qt for Python with its web engine (PySide6-Essentials,
PySide6-Addons and PySide6-WebEngine): about 460 MB to download and 1.2 GB on
disk on macOS, about 260 MB to download on Linux. It installs on macOS 14 or
newer (Apple silicon and Intel), Linux x86_64 with glibc 2.34 or newer and Linux
ARM64 with glibc 2.39 or newer; it cannot be installed on macOS 13 or older or on
older Linux systems (for example Ubuntu 22.04 on ARM64), and Gear Fifth does not
run on native Windows. Without it, `gearfifth-app` says how to add it. Every
document format other than PDF needs nothing extra. Sandbox on Linux needs
bubblewrap 0.12.0 or newer; macOS has its sandbox built in.

</details>

`uv tool upgrade gearfifth` updates Gear Fifth and `uv tool uninstall gearfifth`
removes it; settings and sessions in `~/.gearfifth` are kept. For PDF reading,
install `gearfifth[pdf]` the same way. To work on Gear Fifth itself, see
[contributing](https://github.com/Vineet829/gearfifth/blob/main/CONTRIBUTING.md#set-up).

## Getting started

```sh
cd your-project
gearfifth
```

On first start, Gear Fifth looks for a model server on your machine: Ollama,
LM Studio, llama.cpp, vLLM, SGLang or mlx-lm. To use a hosted provider, set its
key (`export OPENROUTER_API_KEY=...`) or run `gearfifth connect`. Then describe a
task and press Enter. `gearfifth-app` opens the desktop app in the current folder.

| Key | Action |
| --- | --- |
| `Tab` | Switch between Plan, Build and TDD |
| `Shift-Tab` | Switch between Ask and Auto |
| `Enter` during a task | Send a correction that the agent reads before its next step |
| `Esc` | Stop the running task |
| `F2` | Show or hide the Activity panel |
| `Ctrl-\` or `F4` | Open Timelines |
| `/` | Open the command menu; `/help` lists every command and key |

```sh
gearfifth --continue          # continue this folder's newest session
gearfifth --resume            # choose a saved session
gearfifth --mode plan "Summarise notes.txt" > answer.md
gearfifth mcp add files -- npx -y @modelcontextprotocol/server-filesystem ~/notes
```

## Features

- **Real-time activity panel.** Every read, edit, command and approval appears
  with its timing and outcome. The panel flags failed tests, slow or silent
  commands and stalled work, and estimates when your input will next be needed.
- **Checkpoints and parallel timelines.** With Timelines open, every step is
  saved as a checkpoint. Start a second agent from any checkpoint to try another
  approach, then compare the two results line by line.
- **Step-level control.** Pause the agent, run it one step at a time, or set
  breakpoint-style stop points, for example before a command runs again or when
  a test run fails twice.
- **Local-first models.** Local model servers are detected automatically, and the
  agent handles what smaller models get wrong, such as tool calls written as
  plain text. Anthropic, OpenAI, OpenRouter, Groq, DeepSeek, Together AI,
  Fireworks AI and Hugging Face are preconfigured.
- **Context management.** The conversation stays whole until it nears the
  model's window. Large command output stays outside the context but remains
  searchable, and a summary is accepted only when it actually shortens the
  history.
- **Enforced test-driven development.** In TDD mode, production edits stay blocked
  until a test fails, and changes the test does not require are rejected.
- **Undo for commands.** `/undo` also restores files that the agent's commands
  deleted or rewrote.
- **Safeguards in code.** Ask, Auto and operating-system sandbox modes.
  Irreversible actions require confirmation, also under Auto. See
  [command isolation](https://github.com/Vineet829/gearfifth/blob/main/docs/ISOLATION.md).
- **One runtime, every client.** The terminal, the [desktop app](#desktop-app), a
  [VS Code extension](https://github.com/Vineet829/gearfifth/blob/main/editors/vscode/README.md) and
  [ACP-compatible editors](https://github.com/Vineet829/gearfifth/blob/main/docs/ACP.md).
- **MCP, documents and sessions.** [MCP servers](https://github.com/Vineet829/gearfifth/blob/main/docs/MCP.md), PDF and Office
  documents, and sessions you can resume, fork or export.

## Desktop app

<img src="docs/images/desktop-app.png" alt="The Gear Fifth desktop app: the conversation in the middle, and the Activity tab on the right with a paused task, Run one step and Resume, and each step's time and outcome" width="100%">

`gearfifth-app` opens the same agent in a window, with the same rules and keys.
Its work panel shows Activity, Plan, Changes, Timelines, background Jobs and
Usage. See [clients](https://github.com/Vineet829/gearfifth/blob/main/docs/FRONTENDS.md).

## Documentation

| Guide | What it covers |
| --- | --- |
| [Connecting models](https://github.com/Vineet829/gearfifth/blob/main/docs/MODELS.md) | Local servers, hosted services and keys |
| [Clients](https://github.com/Vineet829/gearfifth/blob/main/docs/FRONTENDS.md) | The terminal, the Activity panel, the desktop app and editors |
| [Command isolation](https://github.com/Vineet829/gearfifth/blob/main/docs/ISOLATION.md) | Ask, Auto and Sandbox |
| [Undo and checkpoints](https://github.com/Vineet829/gearfifth/blob/main/docs/UNDO.md) | `/undo`, Timelines and trying another approach |
| [Changelog](https://github.com/Vineet829/gearfifth/blob/main/CHANGELOG.md) | What this release contains |
| [Known limits](https://github.com/Vineet829/gearfifth/blob/main/docs/KNOWN_LIMITS.md) | What this release does not do, and what has not been verified end to end |
| [All documentation](https://github.com/Vineet829/gearfifth/blob/main/docs/README.md) | Every guide and reference, one line each |

## Contributing

See [contributing](https://github.com/Vineet829/gearfifth/blob/main/CONTRIBUTING.md),
the [security policy](https://github.com/Vineet829/gearfifth/blob/main/SECURITY.md) and
the [code of conduct](https://github.com/Vineet829/gearfifth/blob/main/CODE_OF_CONDUCT.md).

## License

[MIT](https://github.com/Vineet829/gearfifth/blob/main/LICENSE)
