# Gear Fifth for VS Code

This editor interface uses Gear Fifth's installed Python runtime. Sessions, modes,
permissions, tools and model calls follow the same implementation as the terminal
and desktop app. There are no runtime npm dependencies. The extension's version in
`package.json` is its own; a bug report names Gear Fifth's from `gearfifth --version`.

## Open Gear Fifth

1. Install Gear Fifth as the [README](../../README.md#install) describes. The
   extension itself is in this folder of the repository, so clone the
   repository as well.
2. Launch a development window:

   ```sh
   code --extensionDevelopmentPath=/absolute/path/to/gearfifth/editors/vscode /path/to/project
   ```

3. Set the **user** setting `gearfifth.pythonPath` to the Python of your Gear
   Fifth install. For the one-command install, this command prints it:

   ```sh
   echo "$(uv tool dir)/gearfifth/bin/python"
   ```

   In a clone set up with `bash scripts/install.sh` for working on Gear Fifth,
   it is `/absolute/path/to/gearfifth/.venv/bin/python`.
4. Run **Gear Fifth: Open** in the command palette.

Only trusted filesystem workspaces are supported. On Windows, open the workspace
with VS Code's WSL extension. Configure the provider in Gear Fifth's normal user
configuration; the extension does not discover credentials or start a model
server.

Enter sends a task; Shift+Enter adds a newline. Tab cycles Plan, Build and TDD.
The approval list next to the mode offers Ask (asks before every change or
command), Auto (runs on this computer and asks only before destructive actions)
and Sandbox (never asks; commands run in the OS sandbox, which can change only
this folder); each option's tooltip says so. Stop or Escape cancels active work. Slash
commands use Gear Fifth's shared parser. **Gear Fifth: Add Selection to Draft** copies the
editor selection into the composer without submitting it. **Gear Fifth: Resume
Session** reopens a saved session after the current Gear Fifth panel is closed.

The composer becomes available after saved history has loaded, so a new task
cannot appear before the conversation it continues.

## Work inspector

Open **Work** above the conversation to inspect the current **Plan**, recorded
**Changes**, or **Teams**. These views read the session without sending a model
request or adding messages to the conversation. They remain available while a
task runs. Relevant session events refresh the open view; the collapsed panel
does no polling. **Refresh** checks again on demand.

Plan evidence distinguishes model reports from observed tool events. Changes
shows bounded diffs from Gear Fifth’s recorded checkpoints; it is not a complete Git
diff or a record of every command side effect. Teams distinguishes proposals,
conflicts and applied files. Subagents show their dependencies and, when blocked,
the dependencies that prevented them from running and the recorded reason.
Long output is truncated visibly. A lost backend
connection clears the inspector until the panel is reopened.

## Startup and recovery

Each startup stage—editor page, Python backend and saved history—has a 30-second
deadline. A pending approval pauses that deadline until the decision is resolved.
Active tasks have their normal Gear Fifth limits; the startup deadline does not time
out a working task.

A failed startup or lost connection stops the owned backend and shows one error
with **Show Output** and **Python Settings** actions. Gear Fifth's output channel keeps
the last 8 KiB of backend diagnostics for that failure. Missing modules usually
mean the configured interpreter does not have Gear Fifth installed. Use the Python
path from the installation above. The installed backend starts with Python's
`-I` option: workspace packages and `PYTHONPATH` cannot replace it. Editable
installations in the selected interpreter still work.

Close the failed panel and run **Gear Fifth: Open** again. Gear Fifth waits for the previous
backend to stop before opening its replacement. Drafts survive panel replacement
in the same workspace without being submitted. An interrupted task resumes its
saved session and restores its draft with a warning that the task may already
have run. Review the saved conversation before sending again. The resumed panel
lists actions whose outcome is unknown (`Action outcome unknown; not run again:
...`) and a damaged last log line after the saved conversation.

The extension host accepts from the page only the requests the panel needs, each
with only its own fields; any other request is answered with the reason, which the
panel shows. An answer to a question is forwarded only for the question the host
last posted, once, and only when the panel has been visible for at least 0.6
seconds since it was posted. The page cannot choose a workspace, interpreter,
endpoint or session. See [frontends](../../docs/FRONTENDS.md) for the list.

Draft handoff is held only in extension memory, for at most eight workspaces;
it does not survive an editor restart. Each unsent and pending draft is limited
to 1 MiB for recovery. Oversized drafts show a warning and are not silently
replaced by an earlier version. Text from another workspace is never restored
into the current panel. An incompatible backend protocol is rejected before
history or input is enabled.

## Verification

Run from the repository root:

```sh
node --test editors/vscode/test/*.test.js
uv run --no-project --with playwright python scripts/check_webview.py --output NEW_DIRECTORY
```

The Node tests cover a real isolated Python process, startup failures, approval
timing, draft recovery, transport cleanup and history ordering, read-only
inspection, stale replies and coalesced refreshes. The browser fixture checks the
actual webview assets, keyboard shortcuts, streaming, approval actions, local
commands, safe text display, the Work views and a 360-pixel layout. It uses a
fixture VS Code API and no model calls.

These checks do not replace a run in a real VS Code extension host. A full
startup there, with the webview reporting ready, has not been verified. See
[the client checks](../../docs/FRONTENDS.md#checks) for the extension-host check
and the other client checks.
