# Known limits

What Gear Fifth 0.3.0 does not do, or does only in part. Each item names the
guide with the details.

## What was not verified

- The tests run offline. They drive Gear Fifth against scripted local models,
  so how well it works with a real model depends on that model.
- The built-in model servers were written from each service's documentation
  and tested against local imitations of those services, not against the live
  services. Ollama's own chat API, the window Gear Fifth asks it for (32,768
  tokens at most) and sending reasoning back within a task are tested the same
  way, not yet in a measured trial with real models.
- MCP was tried against real MCP servers on macOS only.
- The desktop app is checked in an offscreen window against the real runtime
  and a scripted model. The VS Code extension in a real editor, the ACP adapter
  in an editor and the WSL route have not been verified end to end. On native Windows, every command stops with a message that points
  to WSL2.
- The desktop app's `app` extra cannot be installed on macOS 13 or older, on
  Linux with a glibc older than 2.34 (x86_64) or 2.39 (ARM64), or on native
  Windows; the terminal works there without it.

## Auto and Sandbox

- Auto runs commands on this computer and asks only before what the rules
  single out. A program the rules do not know, such as what `make` or `npm run` starts, runs without a question and can change anything you can
  change, inside the folder and outside it, and read any file you can read. The
  rules know common commands; they guard against accidents and are not a
  security boundary. Use Auto where your work is committed or backed up, or use
  Sandbox. See [destructive-action checks](CLASSIFIER.md#limits).
- Under Auto, a command that names a protected file or a file that runs later
  is asked; one that reaches such a file without naming it, such as a script
  that writes it, is not.
- Under Auto, a command runs without a question when the rules find nothing that
  cannot be undone, including one that deletes or overwrites files `/undo` can
  put back.
- On Sandbox nothing is asked, and the network is on: a command can
  download, and can upload what it can read, which is the folder and the
  toolchains, never the protected files. `network = false` in `[isolation]`
  turns the network off.
- On Sandbox, a command in the sandbox can still write a file that another
  tool runs later, such as `.husky/pre-commit`, without a question; the file
  tools refuse such a change there. See
  [files that run later](ISOLATION.md#files-that-run-later).
- On Linux, commands in the sandbox cannot create, rename or delete files in the
  folder, and do not see files that Git ignores or links, such as `.venv` and
  `node_modules`. On Sandbox there, a build that writes into the folder, a
  Python venv or installed Node packages, and Git do not run; the command's
  result and its step say why in one line, and Ask or Auto (Shift-Tab, `/ask` or
  `/auto`) runs it on this computer. Cargo, Go's tests and Python without a venv run. See
  [Linux isolation](LINUX_WINDOWS.md).
- On Sandbox, Git does not run on either platform: the folder's `.git`
  stays closed to sandboxed commands. Cargo's settings files
  (`~/.cargo/config.toml`, the project's `.cargo/config.toml`) stay closed too,
  because they can hold registry tokens: on macOS, Cargo then does not run and
  the result says why; on Linux, Cargo runs without those settings.
- Commands have no file-size or process-count limit of their own. Until a
  command reaches its time limit, it can fill the disk or start many processes.

## Checks and undo

- Before it asks about a command that looks destructive, Gear Fifth saves the
  workspace (for at most 15 seconds), so in a large folder the first such
  question can take a few seconds to appear. See [undo](UNDO.md#limits).
- An MCP or extension tool whose name contains a word such as delete, remove or
  reset counts as one that cannot be undone, so it is asked every time, also
  when `trusted_tools` allows it.
- Undo does not bring back files that `.gitignore` lists, protected files, Git
  history or anything outside the workspace. See
  [what undo cannot bring back](UNDO.md#what-undo-cannot-bring-back).

## Processes

- Gear Fifth finds the processes a command left running by two markers that
  they inherit, a descriptor and the `GEARFIFTH_RUN` variable, and stops them
  when the command ends. A process that closes the descriptor and drops or
  hides the variable keeps running. On macOS the variable of system programs,
  such as `/bin/sh`, `/bin/sleep` and `perl`, cannot be read, so they are found
  by the descriptor only: such a program that another program starts in a new
  session with its descriptors closed, as Python's `subprocess` and Node's
  `child_process` do, keeps running, and the result does not mention it. On
  Linux the variable is read from `/proc`, so system programs are found too,
  and in the Linux sandbox everything a command starts ends with it. A process
  whose markers cannot be read for a moment, as while it starts a program, is
  read again, once per look however many jobs it looks at. A Gear Fifth that a
  command runs passes that command's markers on to its own commands, MCP servers
  and language servers, so they end with the outer command too.
- Programs that a command starts to serve later commands, such as a key agent,
  a terminal multiplexer's server or an editor's server, are stopped with that
  command too when they keep its markers: no rule spares them, because any rule
  that told them apart, such as their name, could be used by any command to keep
  running. Start such programs outside Gear Fifth.
- If Gear Fifth itself is killed outright (SIGKILL), or the computer stops, the
  command or hook it was running keeps running, without its time limit, since
  nothing is left to stop it. Resuming the session reports that action as one
  whose outcome is unknown and does not run it again. In the Linux sandbox the
  command ends with Gear Fifth. SIGTERM, SIGHUP and Ctrl-C stop the command or
  hook as Esc does.
- A background job whose supervisor is stopped, for example killed, is still
  found and can be stopped as any job: `gearfifth jobs` says that its
  supervisor is gone and whether its command still runs, with the processes'
  IDs. Its time limit is applied only when the job is next looked at, by
  `gearfifth jobs`, `/jobs`, the model's `jobs` tool or an interactive Gear
  Fifth's exit, so between two looks it can run past it, and the record says how
  long. Its processes are found by the same markers as above, so the same
  processes are missed. In the Linux sandbox its command ends with its
  supervisor, and a look says so. See [background commands](BACKGROUND_JOBS.md).

## Models

- There is no spending cap, and `max_spend_usd` is refused.
- Automatic summarising needs a known context window. Local servers that do
  not report one (mlx-lm, and other servers at `openai-compatible`) need a
  declared `context_window`; without token counts from the server, Gear Fifth
  sizes each request at about 3 bytes a token. `/compact` summarises on
  request either way. See [context window](MODELS.md#context-window).
- Local servers get back the reasoning of the replies since your last message;
  all earlier reasoning, which some hosted services ask for, is a per-model
  setting that no hosted service's preset turns on, and it is not yet verified
  against the live services. See [reasoning](MODELS.md#reasoning).

## Clients, documents and MCP

- Docs mode is experimental: it has not been measured on a set of real
  questions, and it works in the full-screen and plain terminal and in the
  desktop app (which makes a keyword index; search by meaning is set up in the
  terminal), not in the VS Code panel or ACP editors. PDF
  needs the optional
  `pdf` extra; older Office formats (`.doc`, `.xls`, `.ppt`) and RTF are left
  out. See [docs mode](DOCS_MODE.md#limits-of-this-version).
- `/connect` works only in the full-screen terminal; elsewhere it points to
  `gearfifth connect`, which needs a terminal.
- MCP: a resource cannot be attached to your own message, MCP prompts are
  chosen and a server's questions answered only in the full-screen terminal
  (elsewhere a server's question is declined), sign-in needs a sign-in service
  that registers apps or a client ID you registered, and a server that speaks
  only MCP revision `2026-07-28` is refused. See
  [MCP](MCP.md#not-included-in-this-release).

## Keys and private data

- Keys saved with `gearfifth connect` are kept unencrypted in
  `~/.gearfifth/credentials.json`, and tokens from `gearfifth mcp login` in
  `~/.gearfifth/mcp-tokens.json`. The files are private to your user account,
  but anyone or anything that can read your files can read them: an
  administrator, a program you run, or a command you approve that runs on this
  computer outside the sandbox, which runs as you. A backup or copy of your
  home folder contains them. Where that matters, use a key variable instead.
  See [saving a key](MODELS.md#saving-a-key).
- Gear Fifth recognises credential files by name, not by their contents. What
  the model reads is sent to its server, and session logs and exports keep
  command output as printed, including any credential that a command printed.
  Review an export before you share it. See [sessions and exports](EXPORT.md).
