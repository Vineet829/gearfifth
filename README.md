<img align="right" src="docs/images/icon.png" alt="" width="72">

# Gear Fifth

Gear Fifth is an open-source coding agent for the terminal and desktop, on macOS
and Linux. A side panel lists every file it reads, every edit and every command
as it happens, so you can follow the work, pause it or correct it halfway.

It asks before each change and command by default, and `/undo` puts back the
files a task changed. Use a local model, or a key for OpenAI, Anthropic,
OpenRouter, DeepSeek, Groq or Hugging Face.

![Gear Fifth fixes an order filter in the terminal, adds a test and runs the tests while the side panel lists each step](docs/images/demo.gif)

*A real run with Grok 4.7 at normal speed, in Auto so it doesn't stop to ask. The
request was "Orders at exactly the minimum are left out. Fix it and add a test."*

This is the desktop app in Ask, the default. A check has failed and the one-line
fix is waiting for a yes.

![The desktop app asks before changing one line of orders.py, next to the failed check in the Activity panel](docs/images/activity.png)

*Captured by a script, with GPT-6.3 Astra answering through a relay made for the
picture.*

You can also start a second agent from any checkpoint. It works in its own copy
of the project, so you can compare the two results, then copy the changes you
want by hand.
[Checkpoints and branches](docs/UNDO.md#try-another-approach-from-a-checkpoint)

## Install

You need Git and [uv](https://docs.astral.sh/uv/getting-started/installation/).
On Windows, use [WSL2](docs/LINUX_WINDOWS.md#windows-through-wsl2), though that
route hasn't been tested end to end.

```sh
uv tool install git+https://github.com/Vineet829/gearfifth
```

With the desktop app:

```sh
uv tool install --reinstall "gearfifth[app] @ git+https://github.com/Vineet829/gearfifth"
```

The app takes about 700 MB of disk on Linux. It needs macOS 14 or newer, or
Linux with glibc 2.34 (x86-64) or 2.39 (ARM64) or newer. On Ubuntu, install any
of these that are missing: `libnss3 libnspr4 libgbm1 libasound2t64
libxcb-cursor0 libxcb-icccm4 libxkbcommon-x11-0`. Ubuntu 22.04 has `libasound2`
instead of `libasound2t64`.

Both commands install the development version from `main`, and
`uv tool upgrade gearfifth` updates it. For the latest release instead, add
`@v0.3.0` to the end of the URL. It stays on that version until you reinstall.

`uv tool uninstall gearfifth` removes the program but leaves your settings, keys
and sessions in `~/.gearfifth`.

## Start

The model has to support tool calls, with a context window of at least 16,000
tokens. If a provider's key variable is set, such as `OPENAI_API_KEY`, Gear Fifth
uses it. A key you paste is saved unencrypted in `~/.gearfifth`. There's no
spending cap. The built-in providers were tested against local imitations, not
the live services.

```sh
gearfifth connect
cd your-project
gearfifth
```

`gearfifth connect` finds model servers running on your computer, such as Ollama
or LM Studio, and lists the hosted providers. It also takes the address of any
other OpenAI-compatible server. [Models and providers](docs/MODELS.md)

For the desktop app, run `gearfifth-app` instead of `gearfifth`. In a terminal
narrower than 120 columns the side panel starts hidden, and F2 shows it.

## Permissions

| Mode | Asks before | Commands run |
| --- | --- | --- |
| Ask (default) | every change and command | on your computer, as you |
| Auto (`--auto`) | actions it can't undo, unfamiliar programs, changes outside the project, and remote actions such as a push | on your computer, as you |
| Sandbox (`--sandbox`) | nothing | in an OS sandbox that can change only the project folder, with the network on but no Git |

- In Auto, builds and tests run without a question, and the code they run can
  reach files outside the project.
- Gear Fifth reads project files without asking, and a hosted model sees whatever
  it reads. It won't open protected files such as `.env`, but a command it runs
  still can.
- `/undo` can't restore files that Git ignores, or anything outside the project.
- On Linux, Sandbox needs bubblewrap 0.12 or newer, and its commands can't
  create, rename or delete project files. [Linux setup](docs/LINUX_WINDOWS.md)

[Security policy](SECURITY.md) · [Isolation](docs/ISOLATION.md) · [Known limits](docs/KNOWN_LIMITS.md)

## Documentation

- [All guides](docs/README.md)
- [Terminal and desktop app](docs/FRONTENDS.md)
- [MCP servers](docs/MCP.md)
- [VS Code extension](editors/vscode/README.md) and [ACP adapter](docs/ACP.md),
  neither tested end to end in an editor yet

Bug reports and pull requests are welcome. Start with the
[contribution guide](CONTRIBUTING.md), and report security problems
[privately](SECURITY.md#reporting-a-vulnerability). [MIT license](LICENSE)
