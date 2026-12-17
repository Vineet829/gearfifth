# Terminal, desktop and editor clients

The terminal, the desktop app and the editor use the same
Python runtime, provider adapters, session log, policy and tools. The desktop app
and the editor communicate with a private child process over the
[versioned JSONL interface](FRONTEND_PROTOCOL.md). No local web server or extra
model calls are needed for the interface.

Other editors can launch the optional `gearfifth-acp` stdio adapter. See the
[ACP guide](ACP.md) for version negotiation, setup and capability limits.

## Terminal command line

Run the installed `gearfifth` command from your project folder:

```sh
gearfifth                                  # interactive session
gearfifth connect                          # choose a provider and save its model
gearfifth models                           # the model in use and the others available
gearfifth connect --list                   # which services are connected, and how
gearfifth --mode plan "Find why the check fails"
gearfifth --mode plan --json "Explain what this folder contains" > events.jsonl
gearfifth --continue                       # newest session for this folder (-c)
gearfifth --resume                         # choose a saved session from a list (-r)
gearfifth --resume 20261120T1608           # the first characters of an ID are enough
gearfifth --resume SESSION_ID --fork-session  # a new session from a copy of that one
gearfifth sessions
gearfifth sessions --delete SESSION_ID      # remove that session and its saved file contents
gearfifth sessions --prune 30 --yes         # remove sessions idle for 30 days
gearfifth "Fix @src/lib.rs"                 # attach a file through the checked read tool
gearfifth export --output transcript.md     # export the newest session to a new file
gearfifth export SESSION_ID --format jsonl
```

`gearfifth --help` lists the commands and the options of a task;
`gearfifth COMMAND --help`, or `gearfifth help COMMAND`, lists only that command's
options. `gearfifth connect` and `gearfifth models` are described in
[connecting models](MODELS.md#quick-start), and saving a key with `gearfifth
connect` in [saving a key](MODELS.md#saving-a-key). `gearfifth setup`, its name
before, still runs `gearfifth connect` and says so in one line. Local
commands reject missing targets, extra arguments and options belonging to another
command before changing saved state. For example, `gearfifth jobs --stop` asks for a
job ID; `gearfifth jobs JOB_ID --stop` stops that job. Saved sessions, resume and
exports are described in [sessions and exports](EXPORT.md).

Words that look like a mistyped command start nothing: `gearfifth sesions`
answers `Did you mean "gearfifth sessions"?`. Words that a command does not
take, such as `gearfifth models are slow`, stop with the line that sends them
as a task: `gearfifth -- models are slow`. Everything after `--` is a task,
for example `gearfifth -- refactor`. `gearfifth help` followed by words that are
not a command is a task, as in `gearfifth help me fix the failing test`, and a
misspelt command name, such as `gearfifth help conect`, stops with `Did you mean
…`.

Gear Fifth stops with one line that says what to do when it cannot start: when
the current folder was deleted, when `HOME` is empty, relative or names a folder
that does not exist, when `~/.gearfifth` or `~/.gearfifth/sessions` is a file or
cannot be written, when `~/.gearfifth/config.toml` cannot be read, or when the
workspace cannot be read. A closed standard input, output or error reads or
writes nothing, as `/dev/null` does.

Started in your home folder, in `/`, in a folder above home or in a protected
folder, `gearfifth` in a terminal says where you are and what working there
means, and asks `Work in this folder? [Y/n]`; see [the start folder](ISOLATION.md).

SIGTERM and SIGHUP cancel work and restore the foreground terminal. Started with
SIGHUP or SIGTERM ignored, as `nohup` and some service managers start programs,
Gear Fifth leaves them ignored, so `nohup gearfifth "task" &` goes on when the
terminal closes. Started with Ctrl-C's signal ignored, as a script's background job
is, a session or the questions of the first start and `connect` on a terminal still stop
on Ctrl-C. A task given on the command line keeps the signal ignored. Commands that
Gear Fifth runs are stopped on exit however it was started. A closed
output pipe, such as `gearfifth --json "task" | head -1`, cancels the task and exits
with status 141.

## Settings

Settings come from `~/.gearfifth/config.toml`, then a trusted project's
`.gearfifth/config.toml`, then command-line options. Pass `--trust-project` to load
the project file; [what a project folder can change](PROJECT_MEMORY.md#what-a-project-folder-can-change)
lists what it may set. Only a missing file means no configuration. A
configuration file that is there but cannot be read, such as a link to a file
that does not exist, a file you cannot read, a folder or another special file,
text that is not UTF-8 TOML (a leading byte-order mark is accepted), or values
nested more than 32 levels deep, stops
Gear Fifth with one line naming the file and what is wrong, also when the model
is given on the command line: skipping it would drop settings that restrict,
such as `approval` and `denied_tools`. A trusted project's file is held to the
same rule, and so is your file for the `gearfifth mcp` commands.

Use [command rules](CLASSIFIER.md#command-rules) to allow, ask about or block
individual commands in both interfaces.

`denied_tools` and each hook's `tools` take tool names. A name that is not a
tool of the session stops Gear Fifth with the list of tool names and the
closest one, since a misspelt name would deny or guard nothing; letter case
counts. Names are checked when the configuration is read and again when the
session opens, against the tools it then has, including the tools an embedding
application adds through the SDK (named `EXTENSION__TOOL`). An MCP server's
own tools are not tool names here: limit them with
`mcp_servers.NAME.allowed_tools`, or deny all MCP servers with `"mcp"`.

By default, each task is limited to 50 model calls or 30
minutes; adjust these in the configuration's `[limits]` table. Guidance in
`AGENTS.md` files is described in
[project instructions](PROJECT_MEMORY.md#instructions-in-agentsmd).

Warnings found while opening a session, such as a workspace that is your home
folder or a project configuration that was not loaded, appear in every client.
The terminal shows them when the session opens, the desktop app under its start
screen's question or after the restored conversation, the VS Code panel after it as
`Warning: ...` lines, and
[ACP editors](ACP.md) as agent text that starts with `Gear Fifth warning:`.
A line that only informs, such as what the project gives the model, is shown with
them but without the warning label. Every client shows warnings in amber and
keeps red for errors; a call that was not run is the model's to fix and is quiet.
A `--json` run prints each of them as a transient event,
`{"transient": {"type": "warning", "message": "..."}}`, before the task's
events: after the `session_started` event in a new session, first in a resume or
a fork, which print no `session_started`.

### Command environment

Commands, hooks, language servers, background jobs and the TDD change check
receive only `PATH`, `HOME`, `TMPDIR`, `LANG`, `LC_ALL`, `LC_CTYPE`, `TERM`,
`USER` and `LOGNAME` from Gear Fifth's environment, and Gear Fifth's
`GEARFIFTH_RUN` marker; a hook also gets its input variables, a language
server the names in its own `env` list. Gear Fifth's own
environment, the `.venv` of its checkout or the environment that
`uv tool install` or `uvx` made for it, can be on `PATH`, for example after
activating it or under `uvx`. Commands for a folder outside the folder that
holds it then receive `PATH` without its `bin` folder, and no `VIRTUAL_ENV`
that names it. Gear Fifth installed into another environment, such as a
project's own, leaves that environment on `PATH`. To pass more, list the
names in your **user** configuration:

```toml
[shell]
pass_env = ["JAVA_HOME", "VIRTUAL_ENV", "GOPATH"]
```

The list holds up to 64 names. Project configuration cannot set `[shell]`, even
with `--trust-project`. Gear Fifth refuses a list that names a model provider key
(the key variable of any model server in [the server table](MODELS.md), such as
`ANTHROPIC_API_KEY`, `OPENAI_API_KEY` or `GROQ_API_KEY`, or your `api_key_env`),
and never passes those variables, even when a key variable is chosen later on the
command line.
A key saved with `gearfifth connect` is never in the environment, so no command
receives it. Passed values are bound into each command's approval, and
approval requests saved in the session log include them, as they include the
default variables.
Do not list variables that hold secrets. `/status` shows how many variables
commands receive and how many are withheld. MCP servers have their own `env`
list; see [MCP](MCP.md). Commands in the sandbox also receive the variables that
point toolchain caches into the sandbox's cache folder, and on Linux the
variables that name the toolchains in your home folder; see
[toolchains in the sandbox](ISOLATION.md#toolchains).

### Toolchains in the sandbox

Commands in the OS sandbox, which Sandbox uses, can read and run the
toolchains in the usual places of your home folder; see
[toolchains](ISOLATION.md#toolchains). For a toolchain installed somewhere else,
list its folder in your **user** configuration:

```toml
[sandbox]
toolchains = ["~/tools/zig", "/opt/toolchains"]
```

Each entry is an absolute path or starts with `~/`; up to 64 entries. The
folders open for reading and running, never for changes, and files with
protected names in them stay closed. The root folder, your home folder, a folder
that holds it and protected folders are refused. A project's
`.gearfifth/config.toml` cannot set `[sandbox]`, even with `--trust-project`.
Passing a toolchain's own variable, such as `CARGO_HOME`, with `[shell]
pass_env` opens the folder it names in the same way.

### Proxies and certificates

Connections to model providers and MCP servers on other hosts use the standard
proxy variables `HTTPS_PROXY`, `HTTP_PROXY`, `ALL_PROXY` and `NO_PROXY` (upper
or lower case; lower case wins) and the certificate variables `SSL_CERT_FILE`
and `SSL_CERT_DIR`.

- A certificate variable replaces the bundled certificate authorities, as in
  curl and OpenSSL, so the file must also hold any public authorities you still
  need.
- A proxy value without a scheme is an HTTP proxy. A SOCKS proxy works only
  when the optional `socksio` package is installed in Gear Fifth's Python
  environment; otherwise the connection fails with a message that names it.
  For the one-command install, install Gear Fifth again with it:
  `uv tool install --with socksio git+https://github.com/Vineet829/gearfifth`.
- Connections to `localhost`, `127.0.0.1` and other loopback addresses always
  go direct and ignore all six variables, so a local model server keeps working.
- A password in the proxy address Gear Fifth connects through is replaced by
  `<redacted>` in session journals, exports and crash records, as an API key is.

Gear Fifth reads no other network settings: not `~/.netrc` and not the macOS system
proxy. Remote endpoints must use HTTPS, so a proxy relays an encrypted tunnel
and does not see your API key. When a connection fails with a proxy, TLS or
certificate error, the message lists which of these variables are set and what
to check.

## Terminal screen

Interactive Gear Fifth opens in a dedicated terminal screen, hiding the preceding
shell output. Leaving Gear Fifth restores that screen and prints the resume command.
One-shot tasks, JSON, pipes and `TERM=dumb` keep their output in the normal
terminal. When standard output is not a terminal, a one-shot task writes only
the answer there and everything else to standard error. A one-shot task's
first line leaves out the `/help` hint, which applies only to a session. Warnings found when the session opens are marked `!` on the screen,
and `Warning:` in plain output; a line that only informs, such as
`From this project: AGENTS.md, ...`, has no mark.

The screen opens with one dim line and nothing around it: the mark and `Gear
Fifth`, the workspace (shown as `~` or `~/...` when it is your home folder or
inside it, its end kept when it is long) and `/help for commands`, for example
`⚙ Gear Fifth · ~/papers · /help for commands`; a long folder is shortened,
keeping its end, and a narrow window leaves out the hint. A blank row follows, then the conversation, and
the line scrolls away with it. The model and Ask, Auto or Sandbox are in the status line
under the message box; the model's address, the sandbox and the rest are in
`/status`. Warnings and project notices print under the line. A resumed session
opens with the same line and its recap; when its last task ended before it
finished (the window closed, Gear Fifth was stopped), the line under `Resumed
session ID` says `Stopped before the task finished`.

```text
  ⚙ Gear Fifth · ~/papers · /help for commands

  › Question one. In the workshop rental agreement, what is the notice period
    and how much is the deposit?

  ● I'll search for the workshop rental agreement.

  ● Explored
    ⎿  Search “notice period”
       Read lease/agreement.pdf

  ● Both facts are in lease/agreement.pdf:
    • Notice period: 60 days of written notice (page 2).
    • Deposit: 1,680 euros (page 2).

  ✓ done · 5s                                                             copy


  ────────────────────────────────────────────────────────────────────────────
  build › Describe what to build or change…
  ────────────────────────────────────────────────────────────────────────────
  ask · large-coder · 3.9k of 128k tokens               Tab mode · / commands
```

A message you send is set apart by a dim band, after the message box's mark
`›`, with an empty line above and below it. Each block of a reply starts with
`● `, and its later lines hang two columns in. The parts of a turn (your message,
the reply's paragraphs, its steps and the closing line) are one empty line
apart, and turns are two empty lines apart. Every line starts at the same
two-column margin. Each block of a reply starts with a `●` bullet, and its text
wraps under the text after the bullet. There is no heading per reply: while Gear
Fifth works, the line above the message box shows the current action and elapsed
time, for example `Waiting for the model · 12s`. One text cell beside the
action shows a turning wheel. Terminals with a limited character set use an ASCII spinner.
The line keeps the same height during work, shows a still message during an
approval or hold, and clears when the turn ends. The footer shows the active
Escape shortcut, including while you have a draft.

The reply's Markdown is shown rendered, without its marks: bold, italics,
struck text, inline code in its own colour, links as their text and address,
headings, numbered and bulleted lists, block quotes behind a bar, rules, tables
with their columns lined up, and framed code blocks in a VS Code-style syntax
palette. A table too wide for the terminal shows each row's cells in order,
wrapped. Code blocks and tables stand one empty line apart from the text around
them. The line being written shows as it arrives; a table shows once it is
complete. Saved messages keep the Markdown as the model wrote it. With
`NO_COLOR`, replies show their Markdown as written.

Prose wraps at the window's width, two columns before the edge, as code, tables
and command output do. The lines above and below the message box and the status
line under it span the window.

Each tool step shows on its own line as it happens, in the words of the Activity
panel and the desktop app: a bullet and what it did,
such as `● Read notes.md`, `● Searched "strip(" in src`, `● Ran pytest -q`,
`● Started in background: python3 dev_server.py` or `● Ran a subagent: Find
the callers of parse`; while it runs, `● Running pytest -q`, `● Reading notes.md`;
a step that did not run, `● Did not run …`. The step is dim while it runs; when it
ends the bullet is green, or red if it failed. A subagent's activity lines sit
under its step, indented as a step's output. Under it, one dim result line starts with `⎿`, such as `⎿  42 lines`,
an edit's line counts (`⎿  +1 −1`) or the first line of an error. Long file
paths keep their file name visible, and a newline in a file name shows as `\n`.
The counts come from the diff's hunks, so a changed line that begins with `--`
or `++` counts like any other. A command shows the first lines of its output
and, when there is more, `… +37 lines (Ctrl + letter O to expand)`. A background
command's step shows one line, `Running in the background · stop with /jobs`. An edit or a write shows its change
as the desktop app does, in Ask, Auto and Sandbox mode alike. Its row says what it
did, `Edited src/parser.py +1 −1` (`Wrote` for a write): the folder dim, the file
name bold, `+N` green and `−M` red, a count of nothing dim. Under it, each line of
the change has its old and its new line number in two dim columns, `−` or `+`, and
the code in its syntax colours (the language comes from the file name); a removed
line sits on a soft red band and an added one on a soft green band, with a coloured
edge at the left, and the words that changed in a line on a stronger band. Long
lines wrap under the code. Unchanged lines between changes are said in words, `⋯
39 unchanged lines`, as in the app. Folded, its six rows go to the change itself:
at most one unchanged line before the first changed line, the change, and one
unchanged line after it when there is room (a new file shows its first lines),
then `Show 5 more lines · click or Ctrl + letter O`. Click the line count to
expand that edit. Ctrl + letter O expands step output across the conversation.
The open diff contains every recorded change and has a **Fold diff** control.
When the approval
question just above showed the change, the step keeps only its row:

```text
● Edited calc.py +3 −2
    4  4   line 4
  ▎ 5    − line 5
  ▎ 6    − line 6
  ▎    5 + line 5 changed
  ▎    6 + line 6 changed
  ▎    7 + added line
           Show 5 more lines · click or Ctrl + letter O
```

The approval question, an edit's step and `/details changes` draw a change alike;
the question and `/details changes` start each file with its header row: its name,
its folder dim, `New` or `Deleted`, and its counts. The colours are the app's, for
a dark terminal or, when the terminal's `COLORFGBG` says its background is light,
for a light one; every cell of a change has its own background and text colour,
so it stays readable on either. They use 24-bit colour where the terminal's
`COLORTERM` says it has it, 256 colours otherwise. Without colour (`NO_COLOR`,
`TERM=dumb`, a pipe) the rows keep plain markers, `-` and `+`. Where nothing can be
expanded, in plain output and in a run that does one task, an edit's line is
followed by up to twenty rows of its change, then `… +N lines`; `(/details changes
shows all)` is added only where `/details` can still be typed. Reads and searches in a row are
grouped as one `● Explored` step, with one line each under it. **Ctrl-O** shows
each step's output where it is, as far as it is kept, and Ctrl-O again folds
it; the status line says which. `/details` numbers the last task's steps, and
`/details N` shows a step's recorded action, including an edit's diff, above its
whole recorded output. A step that did not run, usually because the model asked
for something that does not exist or is not allowed in the current mode, shows
the reason on its result line. A failure
that may have had effects, such as a time-out, also shows as its own line. When
the sandbox refused something a command needed, its step ends with Gear Fifth's line
that says what and what to do, in the warning colour and in full, for example
`Sandbox: on Linux, commands here cannot create, rename or delete files in this
folder; …`; the plain output, the VS Code panel and ACP editors
show it after the exit status too. The closing line names the last command's exit status, for example `✓ done · last
command exit 3 · 2s`, and the files Gear Fifth edited with the lines its edits
added and removed, for example `✓ done · 2 files edited +14 −3 · /details changes
shows them · 9s` (the hint only where `/details` can still be typed). What a
command changed is not counted there; the app's line under a reply says the same.

A plan shows as a checklist under `● Plan`: `☐` before a step still open, `☒`
before a done one, and the step in progress in bold.

Text wraps between words. A paragraph of the reply, a list item and a quotation
continue under their own text; other lines continue indented under their first
row. Paths inside the workspace are shown relative to it in approvals,
`/details`, `/review` and `/undo`; paths outside it stay absolute. When a message
attaches files with `@`, a muted line lists them and names any `@path` that was
not found and so was not attached.

Approval questions show the complete action. While Gear Fifth waits for the
model, the activity line says **Waiting for the model…** with the seconds so
far and `Esc to stop`; after 30 seconds without a reply it says **Still waiting
for the model…**, and Esc still stops the task. When the request is tried again before any reply, for example after a busy
server's HTTP 503, a muted line says so, such as `Retrying (2 of 3) after HTTP
503`. The desktop app, the VS Code panel and
[ACP editors](ACP.md) show these quiet lines in the same words: the files a
message attached, the answer under a question (such as `→ Yes`), why a
step failed, a command's output as it comes (ACP editors get it when the step
ends), TDD progress, what subagents do and the retry line. Each task ends with one dim line: its outcome, what it changed and how
long it took.

The message box stays at the bottom while the conversation scrolls above it,
between a quiet line above and one below across the window, with no sides or
corners: the message line and the draft growing between them start at the
margin, where the lines start. One empty row keeps it from the conversation,
and one dim status line sits directly under the lower line; a screen of fewer
than 14 rows shows only the line above, so its rows hold text. The command menu
opens under the lower line, in the status line's place. The message line
starts with the mode (`plan ›`, `build ›`, `tdd ›` or `docs ›`), which
Tab changes, or `Update ›` while what you type corrects the running task; the
placeholder changes with the mode. The status line shows the permissions, `ask`,
`auto` or `sandbox`, the `strict` sign when it is on, the model and the context;
while the box is empty it also names up to four keys at its right end, such as
`Tab mode · / commands · Shift-Tab permissions · Ctrl-J new line` (`Ctrl-O
steps` once a task has had steps, `Enter update ·
Esc stop` while one runs), and fewer as the terminal narrows; `/help` lists
every key. As the terminal narrows, the keys go first, from the last down to
one, then the model, then that key; `ask`, `auto` or `sandbox` and the `strict` sign stay at every width. The status line
shows the context in plain words, such as **3.9k of 128k tokens** (or **3.9k
tokens** when the model's window is not known): what the last task's reply
reported, excluding the new draft; the desktop app's message box says the same,
and `/status` explains it in a sentence. A new session shows **context: none yet**.
Without a reported count after that, as in a resumed session or after a stopped
task, it shows **context: unknown**. A notice, such as `Copied 214 characters`,
takes the status line for a few seconds. Multiline input grows upward to a
quarter of the terminal's rows, and the `/` command menu drops down under the
message line in the status line's place, using up to half of them. After a
resize, rules, code block edges, shortened tool lines and the labels at the
right edge are laid out again for the new width. The animation stays on the same
line at every window size, so starting or finishing a step leaves the same space
for the conversation. The typing area stays available during a task for corrections.
Read-only commands that do not accept corrections keep your draft for the next
task instead.

Page Up/Page Down or the mouse wheel browse earlier output without sending a
message or moving the composer. New output follows the bottom until you scroll
up; Ctrl-End returns to the latest reply. Sending a message, stopping work or
answering an approval also returns to the latest output. A resize while you
read earlier output keeps the same text at the top. A damaged mouse report,
such as one whose coordinates the terminal wrote as `NaN`, is ignored, and so is an
escape sequence that no key sends, such as an unknown function key, a focus report
or a terminal's answer to a colour query. These type nothing, stop nothing and
answer nothing. Tabs show as spaces up to
the next tab stop; stops are four columns apart. The viewport retains
up to 2,000 logical lines and 262,144 text characters, with an explicit notice
when older display text is omitted. Saved messages retain their original
contents, and the complete session remains available through `gearfifth export`.
The shell's original screen and scrollback are preserved.

When the terminal's `COLORFGBG` says its background is light, every colour the
terminal draws (replies and their code, steps, the approval box, lists and their
chosen row, a sent message's band, the message line and the status line) comes
from a light set: text reads at 4.5:1 or more on white and near-white, quiet text
at 3:1 or more. On a dark terminal the colours are as before.
`NO_COLOR=1` disables colors but keeps the activity animation; `TERM=dumb`,
redirected output and `--json` stay plain. These display features do not add
tokens to model requests.

### Activity panel

On a terminal 120 columns wide or more, Activity opens in a 42-column panel
beside the conversation. Focusing Timelines gives the graph about half the
terminal width, up to 96 columns. On smaller screens it opens over the chat,
using the available width up to the same limit. Each tab remembers its width
while you browse. To widen Steps on startup, press **F3** then **w**, or
click **Widen**. Clicking empty space in the panel also gives it keyboard
focus. With the panel focused, **w** or **Shift+W** toggles the current
tab's width. While typing in Find or a note, use the clickable width control.
In Steps, **t** opens Watch for the selected command
or file. Press it again or press Esc to return to the same step. Find and
the Summary or Everything menu stay available during Watch.
Returning to the composer restores the usual Activity width.

Use **←** or **→** while browsing to switch between **Activity** and
**Changes**. Each tab keeps its selection, scroll position and filter.
For example, if you leave **Rules** to inspect a diff, the next arrow
returns you to **Rules**. Press **1** to go directly to **Steps**.

In the desktop app, the arrows beside Close widen the panel across all views.
Click again to restore its previous width. The divider still sets the saved
width. The arrows hide when there is no room to resize beside the chat. The message box, status line and approval
box keep the full width.

A heavier divider shows when the panel has keyboard focus. **Last failure**
(`!`) in the step list opens the most recently completed failure in the
current search or task. Pending approvals keep their amber question marker.
Answered approvals show their recorded decision beside a neutral dot.

Click **Timelines** above the message box or press **Ctrl-\\** to open the
checkpoint graph. **F4** also opens it. **Ctrl-G** returns to the same place in
your unsent draft. Select a checkpoint and choose **Parent** (`p`) to follow
its history, **Checkpoint activity** (`v`) to review completed steps since its
parent, or **Changes since parent** (`d`) to inspect its edits. To start
an agent there, choose **Start agent here**, type the task and press **Enter**. The panel
selects the branch named for that task. Under **More**, **Create branch**
saves a copy for later. **Create & switch** creates a copy and opens it.

**Checkpoints** starts in Summary. Reads, plan updates and commands that leave
the files unchanged appear in **Checkpoint activity** at the next visible point.
For example, select the task end and press `v` to see the final test run.
Press `e` to switch between Summary and All. The app offers **Show all** and
**Summary**. Find opens the full history and keeps it open on the result.

Click **Find** or press `/` to locate a checkpoint by
title, branch name or sequence number such as `#12`. Matches stay in the
graph alongside their neighbors.
**Enter** or **Down** selects the next match, **Up** selects the previous one,
and **Esc** closes Find at the selected checkpoint.

Press **l** for Branches. Click a branch or use the arrows to select it.
On **Main**, press **t** to start an agent at its latest checkpoint.
Choose **Try another approach** or press **b** to start writing a task for
a second agent at that branch's original checkpoint.
**Enter** opens a saved branch. Press **t** on a saved fork to **Assign task**.
The editor shows which branch will receive your words. **Enter** assigns the
task. **Esc** returns to the selected branch. Your chat draft is preserved.
A running branch offers **h** to hold after its
current step. At a hold, **.** runs one step and **r** resumes. If a task
has a hold pending, **r** cancels that request. To stop the selected task,
press **x** and confirm with **y**. **Esc** cancels the stop. If a task
launched here needs approval, **a** opens the request for review. Select the
branch again to see its result after it finishes. **Read result** (`o`)
opens the complete branch summary supplied by the runtime, up to 400
characters. Scroll with the arrow keys or go straight to the end with
**End**. **Esc** returns to the same branch. Click **Compare changes**
to see the files it changed. Open a text diff and choose **Copy patch** (`c`)
to copy the displayed hunk with its original line breaks. Choose
**Compare with…** to compare two agents' work. Click **Checkpoints** or press
**F4** on a branch to see its latest checkpoint on the graph.
[Checkpoint controls and storage](UNDO.md#try-another-approach-from-a-checkpoint)

The first row holds **Activity** and **Changes**. Click a label or the line beneath
it to switch tabs. Short panels omit the lines. In color terminals the plan
meter uses equal-width pixel segments when there is space for each step.

```text
│       Activity            Changes
│  ━━━━━━━━━━━━━━━━━━ ───────────────────
│
│         Steps  Timelines  Rules
│
│  ▪ Working                  Pause  0:43
│
│  Step time            5s · usually 6–9s
│  Needs you within about 15s
│
│  Plan   ▀▀▀▀▀ ▀▀▀▀▀ ▀▀▀▀▀   2 of 3 done
│  Update the tests
│
│  Find   Summary ↓              8 · Live
│
│  0:00 · Task started
│  0:04 · Read src/parser/names.py     1s
│  0:05 · Read src/parser/core.py      1s
│  0:06 · Read src/parser/util.py      1s
│  0:12 · Searched files · src         1s
│  0:22 · Edited …/names.py        +14 −9
│  0:31 · Wrote docs/parser.md        +18
│  0:38 • Command started · pytest
│
│
│
│
│  Scroll steps · Ctrl-G browse · F2 hide
```

In **Steps**, each tool has one row from proposal through execution to its
result. Open the row to see when you approved it and how long it waited.
If you decline a request, the refused action shows the decision in its details.
Pending requests and session-wide approvals keep their own rows.
Press **e** to see **Everything**, including individual approvals and plan
updates. Scroll over the panel to read earlier entries while
the agent continues. The range shows where you are, and a clickable count
shows how many new steps have arrived since you started reading. **Home** or
**Ctrl-A** goes to the first step. **End**, **Ctrl-E** or a click on **End latest**
resumes following the current task. While typing a search, **Ctrl-A** and
**Ctrl-E** move the caret to the beginning and end of the query.
Click **Find**, or focus Activity with **Ctrl-G** and press **/**, to search by
file, action, outcome or phase. For an exact filter, press **?** while browsing
Activity and enter `failed`, `tool NAME`, or `target PATH`. The last two
compare the recorded public tool name or target, including spaces and case.
**Enter** browses the matches. Use the arrow keys to select the next or previous match. **Esc** clears
the search and brings back your place. Click a step or press **Enter** to see
its recorded phase times, duration, exit code or approval decision.
A command's row names its program and, when it is a plain word, the sub-command,
script, target or Python module that tells it apart: `git commit`, `npm run build`,
`python3 -m unittest`. Paths, addresses, options and quoted text stay out.
**Show in chat** opens the command and its output and gives scrolling to the
conversation. In a reopened session it can display the saved result, including
the recorded change for an edit.

During a run, open a step and choose **Note about this step** to send a
correction with that step as context. Your chat draft stays in the composer.
On the current step, **Hold before next step** lets the work in progress finish.
Once the task is held, **Run one step** releases one step and holds again, and
**Resume task** lets the task continue. **Stop task** asks you to confirm ending
the foreground task. A running background process has a separate **Stop job**
action for that process. Use the arrow keys and **Enter**, or click the action.

Opening a saved session rebuilds its timeline from the journal. New runs save
when the main model request was sent, when its first text was shown, any retry
notices and when it finished. A subagent’s file read, search or other tool also
appears while it is queued or running. Its recorded result opens from the
same row. Earlier sessions show the timings they recorded.

The request, full replies, commands and approval prompts appear in the main
conversation. When the agent makes a short plan, each item gets a segment.
A heavy segment marks a finished item, and a dot marks the item in progress.
Longer plans use a continuous bar. The count gives the exact number completed.
Click the bar to read the full checklist. **Esc** goes back one level. Without a
plan, the header shows elapsed time and the number of tool steps recorded so far.
When past runs provide a usual duration, the sidebar compares it with the
running step. A forecast can also say when the agent expects to need you.

During an approval the sidebar shows the wait time and any matching past
decisions or outcomes. A hold shows its duration, the rule and controls to
continue. A finished task shows elapsed time covered by recorded main-model
requests, tool executions and approval waits. Overlapping intervals count once.
An approval wait takes precedence over a tool, and a tool takes precedence over
a model request. **Unassigned** covers gaps and actions missing a recorded start
or end. Older sessions can therefore show more unassigned time.
The chat's completion line summarizes file changes.

A command counts as a test run when its text says so: a runner such as `pytest`,
`jest`, `vitest`, `rspec` or `ctest`, `python -m unittest`, `npm test`, `npm run
test:unit`, `cargo test`, `go test`, `make check` and the like, or a script named
`run_tests.sh` or `bin/test`. It may stand behind `cd … &&`, variables, `env`,
`time`, `timeout` or a launcher such as `uv run` or `npx`. When the line's exit
status does not say how the tests went (`pytest | tail`, `pytest || true`,
`pytest; echo done`), the run counts neither as passed nor as failed.

A row appears only while it matters: `While you were away` and what happened, when
nothing was pressed for 20 seconds (one row under a finished task's result); `Keep an eye` and its reason (a failed run, a
command running long or silent, the task slipping or going in circles); `Still open`
with a count, once the task ended or while you keep an eye; `Reach`, when a step went
past your fence or cannot be undone; a watch that fired, for 10 seconds. The row below **Activity**
switches between **Steps**, **Timelines** and **Rules**.

The panel uses the terminal’s background, a soft divider and a single accent for
navigation and progress. Amber draws attention to a wait or warning. Red and
green mark outcomes. The count stays readable in monochrome. A terminal that
draws a mark wider than one cell gets the plain character set.

In **Steps**, open the **Summary** menu. Choose **Everything** for the whole
record or press **e** to switch between these two views. The menu also opens
**Chapters** and **Background commands**.

Expand a step in either interface to see how Gear Fifth allowed it, when the
session recorded that decision. A session approval and a later use of that
approval have different labels. Older steps keep their original evidence.

Expand a command to see **Directory** when it started in a workspace subfolder,
such as `packages/backend`. A later `cd` inside the command does not change
that starting directory.

For a completed test run, **Passed**, **Failed** and **Skipped** show the
runner's reported counts. Gear Fifth recognizes pytest summaries, Node's
test runner footers and Jest or Vitest JSON reports. Counts stay hidden for
incomplete or ambiguous output, unsupported outcomes and conflicting exit codes.
For example, `3 failed, 47 passed, 2 skipped in 4.20s` shows 47 passed,
3 failed and 2 skipped on the expanded step.

For a failed step, **Output excerpt** shows up to three lines from the end
of its saved output. If the step is still in the conversation, use **Show in
chat** in the terminal or **Show in conversation** in the app to return to it.
Background jobs have their own **Command output** action.

- **Chapters** (**v**) groups the steps under a timeline. An accent dot marks the present.
  A question mark in the past marks an approval, a cross marks a failed run, and
  a check marks a run that passed after failing. The dotted forecast can mark
  the next likely approval with `?` and a likely end with `◇`.
  The page lists the task's chapters (Looking around, First change, Running the tests,
  …), each with a thin line for its length. The running chapter previews recent steps.
  Press **Enter** on a chapter to show its recorded steps, even when a filter
  is active. Press **Enter** on the same heading again to collapse it.
  Use **↓** to select a step and **Enter** to see its details in Steps. `Ahead`,
  `Still open` and `Files` are one row each and open in place. **v** shows only the
  edits, the runs, the failures or your turns. Opening a saved command shows its
  original output. Opening a group of saved reads takes you to its first
  individual read in the timeline.
- **Rules** groups stop points, limits, watches and notes. Stop points pause the
  task. Watches only notify you. **Enter** toggles a saved rule. Use **d** or
  **Delete** to remove it. **Keep** is selected first, and **Esc** cancels.
  **Enter** on a watch also opens its removal confirmation. In the app, use
  **Turn off**, **Turn on** or **Remove** beside the rule. **Task paused here**
  identifies the rule responsible for a pause. Removing it leaves the task
  paused until you resume it.
  Under **Add a stop point**, a **Fence** pauses at the level you choose and
  every higher level. For example, **File edits** lets ordinary reads proceed
  and pauses before editing a file or running a build. **Network access**
  pauses before a recognized network action. These checks leave permission
  prompts in place. Turn off the current fence before enabling another one.
  **Actions by scope** expands the task’s counts and marks for each level.
  To set your own condition, select **Create custom rule**. Use **↑** and **↓**
  to choose a row and **Enter** to open it. In a field, type the value and press
  **Enter** to apply it. **Esc** cancels that edit. Choose **Save rule** to
  activate the rule. For example, choose **Consecutive command failures**, enter
  `pytest -q`, and keep **Failures** at the default of `2`. A successful run
  of that command resets the count. Other commands leave it unchanged.
  Three identical failures in a row automatically stop the task before
  another pause can occur. **Test failures in a task**
  counts failures across test runs, including ones separated by successful runs.
- **Background commands** (**j** in Steps) lists running and completed commands.
  Select a command to inspect its output or request a stop. In a step's details,
  **Command output** opens that command directly.
- **Steps** numbers each prompt in the order you sent it, including instructions
  sent during a run. Each group shows the steps recorded from that instruction
  until the next one. The latest prompt starts expanded. Click an earlier prompt
  to read its steps or the open prompt to fold it. Click **Full prompt** or
  press **Shift+P** with Steps focused to read the entire selected instruction.
  Use the arrow keys or Page Up and Page Down to scroll. **Esc** returns to the same step.
  With Steps focused, press **Shift+T** to list all prompts. Choose one with the
  arrow keys and **Enter**, or select **Export latest task**. Numbers distinguish
  repeated prompts. Find searches the expanded prompt. Export covers the entire
  latest task, including any follow-up instructions.

**Changes** groups the session's edits and Git's staged and unstaged files.
When one complete Git patch matches the session patch, the Git row is marked
**Session**. A partially staged file keeps both comparisons. The green and red
segments show the share of lines added and removed. Press **/** to find a path,
**Enter** to expand it, **j** or **k** to change files, and **n** or **p** to
jump between hunks. Removed lines use their old numbers. Other lines use the
new numbers. Press **r** to refresh.

**F2** shows or hides the panel. On a narrower terminal it opens over the right
of the conversation. **Ctrl-G** or **F3** opens it and switches keyboard focus
between the panel and the message box. Clicking the draft returns focus there.
While the panel is hidden, the status line can show `Ctrl-G timeline`,
`F2 needs you` or a count of new activity.
**Up** and **Down** choose a
row (in the accent; a row listed under a heading also gets `›` at its start),
**Enter** opens it, **1**, **2** and **3** open Steps, Timelines and Rules.
If Timelines is unavailable, **2** reports that it cannot open. **PgUp** and
**PgDn** move further. Use
**Esc** goes back one step at a time: the note or list you opened, the row opened in
place, the page, then the message box. Esc in the panel never stops the task, and an
Esc within a second of the one that gave the keys back is dropped, so a double Esc
stops nothing. While the panel has the keys, **h** holds the task at its next step or
lets it go on, **.** lets it take one step and hold again, **p** adds a stop point
for the chosen step or chapter (a short list of what fits: before that command runs
again, when it fails twice, before any change to that file or its folder, before the
next command, …), **t** watches it (a command passes, fails, ends or runs longer than
usual; a file is read or changes), **m** writes a one-line note to the agent about it
(Enter sends, Esc drops it), and **v** filters chapters. **b** is to put the files back
as they were after the chosen step and for now says it is not available yet. Any
other key, `y`, `s` and `n` too, goes to the message box, and while a question waits
the panel takes no key. Every row that ends in `›` is a click target, as are the
bottom row's keys and the held card's words; a click acts when the button is released
on what it was pressed on. When the session cannot do what was asked, the reason
shows in one quiet row. Plain output, pipes, `--json` and one-shot runs have no
panel.

Outside the panel, the terminal's title says how the task goes, so another tab or
window shows it, in at most 30 characters: `⚙ Lower the names in the pars…` while it
works (`⚙ 3m · …` from a minute), `? Needs you · …`, `‖ Held · …`, `✓ Done 1:46 · …`
or `✗ Stopped · …`. The title the terminal had is saved first and put back after
your first key once the task has ended, and when Gear Fifth exits. Windows
Terminal, ConEmu, Ghostty, iTerm2 and WezTerm also show the task's progress (the
plan's share done, or busy without a plan; paused while it needs you; red when it
stopped or its last command failed) until that key; inside tmux or screen they do
not. When nothing was pressed for 20 seconds, the bell rings once as a question
opens, a rule holds the task, the task ends or a watch fires, at most once in 30
seconds and never while it simply works. `NO_COLOR` changes none of these; plain
output, pipes, `--json` and one-shot runs write none of them.

Timing estimates use recent saved sessions in this folder. They may be
unavailable with limited history. Treat estimates as guidance. Check the
recorded outcome of a step to see what actually happened.

### Copying text

Drag across text in the conversation or Activity panel. The selected text
highlights as you drag and copies to the clipboard on release. The status line
briefly shows how much was copied, such as `Copied 214 characters`. A double
click selects a word
(a path or an address counts as one word), a triple click the whole line or
paragraph, and dragging after either extends by words or lines. Dragging above
the top row or below the conversation scrolls it and extends the selection.
A plain click in the conversation clears the selection. Approval questions
take keyboard input. In Activity, a single click on a panel control activates
it. Dragging across that same control selects its text. The panel copies the
visible rows, including timeline lanes, and leaves out the outer margins.
In the conversation, a paragraph the screen wrapped copies as one line, without the
indentation of its later rows or the two-space margin, and a code block's lines
keep their own indentation without the frame around them. The same works in an
open list, such as `/model` or `/connect`, where the copy leaves out the `❯`
mark, and in the message box, where what you select in your draft is copied.

A dim `copy` sits at the right end of each code block's top edge and of the
line that ends each task, such as `✓ done · 3s`. A click on it copies that
block's code, or that task's answer as the model wrote it (Markdown), and the
status line says how much. A press that moves is a drag, never a click on it, and
the label is never part of copied text. A conversation narrower than 60
columns leaves the labels out.

Gear Fifth puts the text on the clipboard two ways at once: with the terminal's
own clipboard sequence (OSC 52, which also works over SSH, and inside tmux or
GNU screen; up to about 74 KB of text), and with the system's clipboard
program when there is one: `pbcopy` on macOS, `wl-copy`, `xclip` or `xsel` on
Linux and `clip.exe` under WSL (none over SSH, unless a display is forwarded).
Only the text goes there, without colors or control characters, and at most
1,000,000 characters. When neither way can work, as in GNOME Terminal without
`wl-copy` or `xclip` installed, the status line says so and names the key that makes
a drag the terminal's own selection. Over SSH, Gear Fifth knows the terminal
only when its name comes through in the environment (`TERM_PROGRAM` or
`VTE_VERSION`); then a terminal that ignores the clipboard sequence gets the same
status line instead of `Copied`. Inside tmux, the clipboard sequence needs its
`set-clipboard` option on, or `allow-passthrough`.

**Copy patch** copies the hunk supplied by the file preview, preserving its
tabs and line breaks across wrapped rows. The preview marks shortened
comparisons. If clipboard filtering or the size limit would change the copied
text, the panel explains why copying stopped.

To use your terminal's own selection instead, hold Shift while you drag (Option
in iTerm2, Fn in Terminal on macOS).

## Terminal keys

- **Enter** sends; **Ctrl-J** or **Alt-Enter** adds a line. Bracketed paste stays
  in the draft until you send it.
- **Tab** cycles **Plan / Build / TDD** without losing your draft.
- **Shift-Tab** switches the permissions between **Ask** and **Auto**, and from
  **Sandbox** back to **Ask**, without losing your draft; Sandbox is turned on by
  name with `/sandbox`; see [Ask, Auto and Sandbox](#ask-auto-and-sandbox).
  While a task runs or a question is
  open it switches nothing, and the status line says so for a few seconds.
- Typing `/` at the start of a draft opens the command menu under the message
  line, with a description of each command, and narrows it as you type:

  ```text
    ────────────────────────────────────────────────────────────────────────────
    build › /mo
      /mode    Choose plan, build or tdd
      /model   Choose the model for this session
    ↑↓ move · Tab complete · Enter run · Esc close
  ```

  **Up** and **Down** highlight a command, **Tab** completes the highlighted one
  (or the next match), **Enter** runs the highlighted one, and **Esc** closes
  the menu and keeps the draft. With nothing highlighted, Enter runs what is
  typed when it is a whole command, such as `/mode` while `/model` also
  matches, and runs the only command that matches a part, such as `/sta`;
  anything else is sent as typed, so Enter always does something. A long menu
  counts the commands above and below the part in view at the end of its key
  line. After `/mode `, the menu offers the modes the same way, and after
  `/model ` the model names that contain what you type (see below).
- The arrow keys browse input history, and **Ctrl-R** searches it. Windows that
  save the history at the same moment never mix their entries. A history file that
  was damaged, for example cut off when a computer stopped, is read as far as it is
  good.
- **Ctrl-O** shows each step's output where it is, or folds it again to its
  first lines; see [Terminal screen](#terminal-screen). It answers, sends and stops
  nothing.
- **F2** shows or hides the Activity panel. **Ctrl-G** or **F3** switches focus
  between the timeline and the draft. [Activity panel](#activity-panel)
- Dragging with the mouse copies text; see [Copying text](#copying-text).
- While Gear Fifth is working, type a correction and press Enter. Corrections reach
  the next step without starting another task; see
  [live corrections](STEERING.md). A one-line draft that starts with a command is
  never sent as a correction. `/to NAME MESSAGE` goes to that subagent at once.
  `/ask`, `/auto`, `/sandbox`, `/strict` and `/model` switch nothing, and `/connect`, `/mcp`
  and `/docs`, which open screens or a question of their own, say `… cannot be used
  now`; the draft stays for after the task. `/undo` says `… cannot be used while
  a task runs: press Esc to stop it first.`, and the draft stays; `/undo list`
  waits. Every other command waits: the status line says `/NAME runs when the task ends;
  Esc stops the task now.`, and the command runs when the task ends, in the order
  typed. A first word that only looks like a command, such as `/qiut`, is refused as
  an unknown command, and the draft stays. A first word that is a path, such as
  `/usr/bin/python` or a folder that exists, makes the line a correction, as does a
  draft of several lines. The same commands typed while a question is open wait for
  the answer.
- **Esc** or **Ctrl-C** stops a running task. Gear Fifth acknowledges the request and
  returns to the composer after active work stops; the session stays open for
  the next task and your draft is kept. Stopping does not undo completed edits;
  use `/details changes` to inspect them and `/undo` when appropriate. A second
  **Ctrl-C** while the task is stopping, or two presses at once, quits without
  waiting for the stop. Before it exits, Gear Fifth kills the command that is running
  with its process group, puts back any file that a TDD change check has changed
  for its test run, and restores the terminal, including mouse reporting, line
  wrap and the cursor shape. On every way out (`/quit`, Ctrl-D, Ctrl-C twice,
  SIGTERM, SIGHUP or an internal error), Gear Fifth switches off bracketed paste and
  mouse reporting, shows the cursor, turns echo back on and leaves the alternate
  screen, also when Python runs unbuffered (`PYTHONUNBUFFERED`). Putting files back gets at most 2 seconds; when it takes longer,
  Gear Fifth exits anyway, says so, and puts the files back the next time it starts
  in that workspace. A file that cannot be put back is named on exit. Unfinished
  actions show as outcome unknown when you resume the session, in every client and in
  the same words; each resume lists them again until a client has shown them. The
  terminal records them as shown once it has printed them; a `--json` run does not,
  since its events go to a program that may show them to no one.
- With no task running, **Ctrl-C** clears the input and keeps it in memory, so
  the Up arrow brings it back until you exit; a short notice says so and that
  **Ctrl-D** quits. A cleared draft is not written to the input history file;
  messages you send are. **Ctrl-D** or `/quit` leaves; the session can be resumed.

Unsent drafts survive cancellation and approval prompts. An interrupted update
with unknown delivery is restored with a notice before you resend it.

### Choosing a model

`/model`, with nothing after it, opens a menu in the message box's place,
directly under the conversation. It lists every model you can use now:

```text
  ── Choose a model ───────────────────────────────────────────────── 5 models
  Filter: type part of a name, or a whole model name
  sglang offers only this model.
  local · vLLM at http://127.0.0.1:8000/v1 ───────────────────────────────────
  ❯ 1. local/coder-small           32K context · in use
    2. local/coder-large           32K context
  hosted · vLLM at http://127.0.0.1:8001/v1 ──────────────────────────────────
    3. hosted/vendor/chat-model    chat only
    4. hosted/vendor/tools-model   128K context
  sglang · SGLang at http://127.0.0.1:30000/v1 · running here, not set up yet
    5. sglang/qwen2.5-coder-7b
       Type a model name to use one not listed
  Roles · choosing a model ends them for this session ────────────────────────
    planner   hosted/vendor/tools-model · effort high
    reviewer  local/coder-large
  ↑↓ move · Enter choose · 1-9 pick · type to narrow · Esc close
```

- The models come from the same places as `gearfifth models`: each server your
  configuration declares (the models it declares and the ones the server
  lists), each hosted service whose key is saved with `gearfifth connect` or
  set in its variable, and each model server running on this computer that is
  not set up yet. They are grouped under each server's name and address, the
  server in use first, with a thin rule after each heading; a single server
  gets no heading, and its name is shown on each row instead.
- Each row is the name `/model NAME` takes, with what is known about it in
  dimmer text: the context window, `loaded` for a local model in memory,
  `chat only` for a model that makes no tool calls, and `in use`. `❯` marks
  the current row, which starts on the model in use. The title counts the models.
- **Up** and **Down** move and wrap at the ends, **PgUp** and **PgDn** move a
  page, **Home** and **End** jump to the first and last row, **Enter** chooses,
  and **Esc** or **Ctrl-C** closes the menu without a change. While nothing is
  typed, the digits **1** to **9** choose the numbered rows at once.
- Typing narrows the list to the names that contain the typed text, ignoring
  case, across all servers, and **Backspace** widens it again; the title counts
  the matches. The last row always offers the typed text as the exact model
  name, for a model a server accepts but does not list; with nothing typed it
  says that a name can be typed.
- Choosing prints the same line as `/model NAME`, such as `Switched to
  local/coder-large. The session keeps this model when you resume it.`
  Choosing a model of a server that is not set up yet uses that server for the
  session at once and adds `gearfifth connect saves it for new sessions.`
  Choosing the model in use changes nothing and says so; closing the menu says
  `Model unchanged: local/coder-small.`
- The menu opens at once with the model in use and the models your
  configuration declares; every source is asked side by side, for at most
  8 seconds each, and its models are added when it answers. Until then a quiet
  line says `Asking hosted for its models…`, and every key still works. A
  source that cannot be read or does not answer gets one line, such as
  `local: could not list models at http://127.0.0.1:11434/v1 (ConnectError); is
  the model server running?`, or `NAME: URL could not give its model list (HTTP
  500)` for a server that answers with an error, and the other models stay
  selectable. A server
  that lists exactly one model says `NAME offers only this model.`; one that
  lists none, such as a bridge in front of one hosted model, still shows the
  model in use and says `NAME lists no other models.` A server of a built-in
  kind at another address, such as `--provider anthropic --endpoint URL` for a
  local gateway, is asked for its list the way its chat requests go. When the
  model in use has already answered in the session and its server refuses the
  list, the menu says `NAME does not give a list of its models; the model in
  use works.` instead of blaming the key. A model's state shows in its row:
  `loaded`, `loading` or `loaded, 48% on the CPU`. Closing the menu stops the
  requests that are still waiting.
- What you must do to see more models is pinned under the filter, in at most
  two rows that stay in view while the models scroll beneath them: one plain
  sentence per runtime installed here but not running, such as `Ollama is
  installed but not running. Start it with: ollama serve`, and a running
  server's own line when it has no models yet, as `gearfifth models` words it.
  When Ollama is installed and does not answer, its downloaded models are listed
  in an `ollama` group, each marked `not running`, and its row says `Ollama is
  installed but not running; choosing one of its models starts it.`; choosing
  one starts `ollama serve` in the background and switches (docs/MODELS.md).
  Three or more become one row that names them and points to `gearfifth models`.
  While the menu is open it asks those runtimes' own loopback addresses again
  every 2 seconds; one that starts answering gets its group and its row goes,
  without reopening. The plain-text `/model` list ends with the same sentences.
- Every server the session has used or started with stays in the menu for the
  whole session, with its address and key variable as given, such as a
  `--provider anthropic --endpoint URL --api-key-env VARIABLE` server after a
  switch to a configured one; choosing one of its models switches back to it as
  it was. The lists of the session are kept: opening the menu again shows them
  at once and asks every server again behind them, updating rows in place
  without moving the highlighted one; a server that failed is asked again.
- While a server is still being asked, Enter on typed text that matches no
  listed model waits, and the key line says the list is still filling; it
  chooses once the answers are in (the match that came, or the typed name when
  none did). Rows chosen with the arrow keys or digits are taken at once.
- When your configuration sets [model roles](MODEL_ROLES.md), the menu ends
  with them: one dim row per role and the model it uses. They cannot be
  chosen; choosing a model ends them for the session.
- `/model ` followed by part of a name drops the matching names down under the
  message line, as the command menu does; **Down** highlights one and **Enter**
  switches to it. With no name highlighted, Enter sends the name as typed. The
  names come from the same sources, asked in the background at most once a
  minute.
- The menu uses up to two thirds of the rows and the full width, scrolls when
  it is longer, counts the rows above and below the part in view at the end of
  its key line, follows a resize and always keeps its key line at the bottom.
  Every key goes to the menu while it is open; your draft is hidden and comes
  back unchanged.
- While a task runs or a question is open, `/model` and `/model NAME` switch
  nothing and do not open the menu; the status line says so for a few seconds, as
  for Shift-Tab, and the draft stays for after the task.

### Connecting a provider

`/connect`, or `/connect PROVIDER`, opens the steps of `gearfifth connect`
in place of the composer:

```text
  ── Connect a provider ─────────────────────────────────────────── 10 choices
  Filter: type to narrow the list
  Hosted services (a key from your account)
  › Anthropic
    OpenAI
    OpenRouter
    ...
  On this computer or at another address
    A model on this computer           no key needed
    Another address
  ↑↓ move · PgUp PgDn page · Home End first, last · Enter choose · Esc close
```

- The provider list and the model list are the lists of `/model`, with the
  same keys. The key goes in a masked field that shows one dot per character:

  ```text
    ── OpenRouter key ──────────────────────────────────────────────────────────
    Key: ••••••••••••••••••••••••••
    Paste your OpenRouter API key. It is not shown, and it is kept only on this
      computer.
    Enter check · Esc cancel
  ```

- Enter checks the key with one request for the model list; the field stays
  open meanwhile, typing does nothing and Esc cancels the request. A refused
  key empties the field with one line, such as `Groq did not accept this key.
  Paste another key, or Esc to cancel.` When the service cannot be reached,
  the field keeps the key and Enter saves it without the check; editing it
  asks for a check again.
- A service whose key variable is set opens its model list with that key and
  saves no key. One with a saved key first offers `Use the saved key` and
  `Paste a new key`.
- Esc or Ctrl-C cancels at every step and changes nothing, and says
  `Connect stopped; nothing changed.` Every key goes to the list or the field
  while it is open; the draft, the mode and Ask or Auto stay as they were.
- When it finishes, the session switches to the chosen model as `/model`
  does, and at most three lines name the service and the model in use, where
  the key is kept and how to remove it.
- While a task runs, `/connect` opens nothing and says
  `/connect cannot be used now: a task is running; use it when the task ends.`
  While a question is open, the status line asks you to answer it first, as it does
  for anything typed then.

## Approvals

In the full-screen terminal a question opens in a box where the message box
was. Its title names the kind of action (`Run a command`, `Change a file`,
`Create a file`, `Fetch from the web`, `Use a tool of SERVER` and so on). The
box shows the action itself: a command in full, wrapped at the box's width; a
change as a diff with line numbers; a new file as its first 12 lines and
`… N more lines`. A long action scrolls inside the box with PgUp and PgDn (or
the mouse wheel), and `d` shows the exact action in the same place, `d` again
the action. The line of the [destructive-action checks](CLASSIFIER.md) follows:
`✖ Cannot be undone: …`, `↺ Can be put back with /undo: …` or
`? Could not be checked: …`. Then one plain question, such as `Run this
command?` or `Make this change to index.html?`, and numbered answers:

```text
  ────────────────────────────────────────────────────────────────────────────
  ● Run a command

    rm -rf build

  ✖ Cannot be undone: deletes files

  Run this command?
    1. Yes
  ❯ 2. No
  ────────────────────────────────────────────────────────────────────────────
  ↑↓ move · Enter choose · y n answer · d details · Esc stops the task
```

The answers are the desktop app's, in the same words and with the same keys
(`y`, `s` and `n`). `Yes` allows the action once. `Yes, for this session`
allows the same action again without asking until you exit; it is left out for
an action that cannot be undone or could not be checked, and with `approval =
"always"` in your configuration. When it covers more than the action, as for any page of one site, it
says so (`Yes, allow any page on https://example.com for this session`).
After `No`, while a task runs, the message box asks
`Say what to do instead, or press Enter to just decline.`: what you
type there reaches the model with the refusal, as a task update does, and an
empty Enter declines. Up and Down move and stop at the ends, Enter chooses, a
number chooses at once, and `y`, `s` and `n` choose the answers they always
chose. Esc stops the task and Ctrl-C interrupts it at once; Ctrl-D declines. The
highlight starts on `Yes`, and on the last answer for an action that cannot be
undone or could not be checked, so a stray Enter declines. With strict checks
on, the second question is a second box that states the consequence, with `1. No`
highlighted and a Yes that says what it does: `2. Yes, run it` for a command,
`Yes, change it` or `Yes, create it` for a file, `Yes, go ahead` for anything
else, in the same words in the desktop app, the VS Code panel and ACP editors.

Keys never answer by accident. Keys typed before the box was on screen go to
your draft, which stays as it was. A key answers only once the box has been
shown for 0.3 seconds and no other key came in the 0.15 seconds before it; a key
held down, a burst of typing and a paste never answer, also when Gear Fifth was
busy for a moment (on a slow computer or connection) and the repeats come in
together. The box says once
`A key pressed as the question appeared was ignored; press it again to answer.`
A click never chooses an answer. The box sits between the same quiet lines as
the message box, with no sides; its title has a bullet, red for an action that
cannot be undone and for the second box of strict checks. Below 60 columns or 14 rows
the box drops its lines and blank rows, then lines of the action, but never the question and its
answers. Pipes, `TERM=dumb` and one-shot runs keep the one-line question below.

Approval prompts show the proposed edit or command, tool, working directory and
file scope, escaping control and invisible formatting characters. An edit or a
new file shows every row of its change, numbered as in the full-screen box and
the steps (colour only where colour is on); a last line without a final newline
is marked `No newline at end of file`, as `diff -u` marks it. The working directory is left out when it is the workspace. A
path is quoted only when quotes are needed to read it exactly. Press `d` to
page through the exact action, including full arguments and custom subagent
bindings; `r` restarts its details. Viewing details keeps approval pending.
Press `y`, `s` when offered, or `n` without Enter. An answer typed as its whole
word, such as `yes` and Enter, answers with its first letter. The rest of the word
and its Enter answer nothing more: they reach neither the draft, the model nor the
next question. The question closes with the key that answers it, so keys typed in
the same moment go to the composer as typed. At an approval, Esc stops the
task and `n` declines that action; while a task runs, the box then asks what to
do instead, and an empty Enter just declines. The answer is recorded below the
question in the words the question offered: `→ Yes`, `→ Yes, for this session` or
`→ No`, or `→ not run` when the task was stopped. While the question is open, the composer asks you to answer
it instead of offering a task update. Approval questions pause the activity
animation. Arrow keys and bracketed paste cannot answer them; pasted text cannot
approve an action. Keys typed before a question opens answer nothing; the
question then says `Keys typed before this question were ignored.`, in the
full-screen and the plain terminal alike. A key answers a question only once the
question has been on screen for 0.3 seconds, and not while keys keep arriving less
than 0.15 seconds apart, also when Gear Fifth was busy for a moment and they came in
together. So a `y` held down (the keyboard repeats it) or pressed
twice quickly answers only the question it was meant for, not the next one. Such a
key is ignored, not kept for later. The status line (or, in plain output, one line) says
`A key pressed as the question appeared was ignored; press it again to answer.` Esc
and Ctrl-C stop at once, as always. The same holds for the second question of
strict checks, where any key but `y` declines, for the document mode's one-key
questions, and for the digits and Enter of the `/model` list and the keys and Enter
of a list with a key for each answer, such as an MCP server's yes-or-no questions,
which keys typed before it opened never choose in. The Enter that answers `Work in this folder?
[Y/n]` follows the same rule, without the line.

In the VS Code panel an answer counts only when the question
has been visible for at least 0.6 seconds (time while the panel is
hidden does not count) and the press that gives it began after that: a mouse button
going down, or Enter or Space going down anew; a held key's auto-repeat is not a new
press. An activation that comes with no key or button press, as from a screen reader
or voice control, counts once the question has been visible that long while no key or
button is held. When a new question appears, keyboard focus leaves the Yes and
No buttons. A press that does not count answers nothing: the line `Not taken: that
click or key press began before this question could be read. Read it, then press
Yes or No again.` appears next to the buttons and in the status line. This
stops the second click of a double click, or a held key, from answering the next
question, which can replace the answered one within milliseconds. An answered question
is hidden at once. It is shown again only when the answer was not delivered or the
backend refused it while the question is still open; a question the backend has
closed never comes back. The terminal follows its own rule, described above: keys
typed before a question opens answer nothing, and a key answers only after 0.3
seconds.

A question can carry one line, marked `!` on the screen and `Warning:` in plain
output, about what the action reaches:

- `Runs later outside Gear Fifth: …` for a file that your other tools run later,
  such as `.vscode/tasks.json` or a Git hook folder; see
  [files that run later](ISOLATION.md#files-that-run-later).
- `Names paths outside the workspace: …`, `Names credential files: …` or
  `Names Gear Fifth or Git data: …` for a command whose words name such paths:
  absolute paths, `~`, `$HOME` and `..` that resolve outside the workspace, and
  the protected names listed in [command isolation](ISOLATION.md). This is a
  word scan, not a shell parser: variables other than `HOME`, globs and command
  substitutions are not expanded, and `/dev/null` and programs run from the
  system's program folders are not mentioned.

The line is information only; ordinary questions have none. The approval
request carries the same lines as `notes` and adds them to its `reason`; the
VS Code panel shows them below the action's summary.

Where a question can appear and nothing else marks it (pipes, `TERM=dumb` and
terminals with `NO_COLOR`), text from the model or a command that holds the
question's own `allow? [` is shown with `allow? \[`. So are its common
look-alikes: other spaces and question marks, fullwidth and mathematical
letters, letters of other alphabets that look the same, and characters that show
nothing. When an exact action contains such text, the question says so.
Elsewhere text is shown as written: in colour the question has its own colour,
the full screen asks in its own box in place of the message box, a one-shot answer on standard output
never holds a question, and the VS Code panel asks in
its own dialogs.

When you decline an action, the model is told that you declined it and that it
should ask you rather than reach the same result another way. Within one task,
an action identical to one you declined is not asked again: it is refused with
`not run: The user declined to approve this exact action earlier in this task`.
After the third declined question in one task, the task stops with the line
`You declined 3 actions, so this task stopped. Tell the agent what you want
instead.` and the stop reason `declined` (`stopped: you declined 3 actions`). A
new task starts counting again.

Only your own answer counts as declining. When a task stops at a question, when
a correction withdraws it, or when no one can be asked (as in `--json` runs,
when standard input ends, or with no frontend attached), the model is told exactly that, `/details` says so
(for example `the task stopped before you answered`), and nothing is counted or
remembered as declined.

The question offers `Yes, for this session` (`s`), which allows an identical
action for the rest of the current process. When `s` covers more than the action
itself, such as any page of one site for [`web_fetch`](WEB.md), the line above
the question says what it allows, and the answer names it (`Yes, allow any page
on https://example.com for this session`; in plain output `s yes, for this
session`). A remembered command that runs a
workspace script, such as `sh build.sh`, `./build.sh`, `bash -e build.sh`,
`python3 -W ignore tool.py`, `timeout 5 sh build.sh` or `sh -c 'sh build.sh'`,
covers that script's content only: once the script changes, by an edit or by a
command, the next run is a question again. A command whose script cannot be read
from its words, such as `sh $SCRIPT`, `./*.sh` or `curl ... | sh`, is not offered
`s`. A command that runs files it does not name, such as `make`, `npm run`,
`python3 -m`, `uv run` or `xargs`, is not tied to their content. `approval = "always"`
in your configuration asks every time and leaves `s` out.
Headless `--json` runs reject actions that need interactive approval; use
`--auto` for them, where a destructive action is then refused, or `--sandbox`,
where nothing is asked.

### Ask, Auto and Sandbox

**Ask**, the default, asks before every change or command; commands run on this
computer. **Auto** runs commands on this computer and asks about destructive
or unknown actions, protected files and certain network operations. A build
or test can run project code with your permissions. Use Auto where your work
is committed or backed up, or use Sandbox. **Sandbox** asks nothing and runs
every command inside the OS sandbox, which lets commands change only this folder
and keeps protected files and `.git` closed; the network is on there. On Linux,
commands in the sandbox cannot create, rename or delete files in the folder.
These three are the session's permissions. Start with `gearfifth --auto` or
`gearfifth --sandbox`, or change them in a session with `/ask`, `/auto` and `/sandbox`; Shift-Tab
switches between Ask and Auto, and from Sandbox back to Ask. The status line under the message box starts with `ask`, `auto`
or `sandbox`, at every width, and a new session's first-screen line about
approval and isolation is redrawn after a switch. Each switch prints one line:

```text
Auto: runs on this computer without asking, except before what cannot be undone, changes outside this folder or to protected files, and what reaches other computers. It also asks about unrecognized commands. Builds and tests can run project code with your permissions.
Sandbox: runs without asking inside the folder's sandbox, with the network on. This includes deleting files in this folder; protected files and .git stay closed.
Ask: asks before every change or command. Commands run on this computer again, without the sandbox.
```

When this computer cannot provide the sandbox, Sandbox is refused with one
line, such as `Sandbox is not available: the sandbox failed its self-check
(...). Still on Ask.`, and the session stays as it was. `/status` names the
permissions (`permissions: Auto, asks about destructive or unknown actions`) and, on
Sandbox, whether the network is on, that the browser is off
and that MCP calls run only for `trusted_tools`; its browser line and a refused call
say what makes the browser usable. What each of them allows on each platform, and
what happens to running background jobs, is in
[command isolation](ISOLATION.md#ask-auto-and-sandbox).

## Terminal commands

`/help` lists every command with a short description, the same text the command
menu shows, grouped as session, permissions, review, files and output,
integrations and recovery, each name in one aligned column and its description
in the next. In
the full-screen terminal it also lists the keys. An unknown command
suggests the closest one, and `/mode` without a mode shows the current one and
the choices. A command that expects a number, such as `/details N`, shows its
usage when it gets a word instead. Commands that went in Gear Fifth 0.3.1 each say
in one line where their job is now, in every client: `/rewind` (`/undo`),
`/normal` (`/strict`), `/lsp`, `/hooks`, `/browser`, `/skills` and `/context`
(`/status`), `/logs` (`/details logs`), `/artifact` (`/artifacts PATH`), `/report`
(`/details`) and `/changes` (`/details changes`).

- `/ask`, `/auto` and `/sandbox` change the permissions to Ask, Auto and
  Sandbox; they work in plain output too. Ask is a permission,
  not a mode: `/mode ask` and `--mode ask` change nothing and say
  `Ask is a permission setting: /ask (or Shift-Tab) turns it on; Plan only reads.`
  Ask mode, of Gear Fifth 0.3.0 and earlier, is part of Plan now:
  `mode = "ask"` in a configuration file and a session saved in Ask mode select
  Plan, with the line `The old read-only Ask mode is now part of Plan.`
- `/strict` turns strict checks on or off: on, an action that cannot be undone is
  asked twice; off, once. It prints one line that says which it is now, and the
  status line shows `strict` while it is on. Strict checks apply on Ask and Auto;
  on Sandbox nothing is asked, and the line says so. See
  [destructive-action checks](CLASSIFIER.md).
- `/model` in the full-screen terminal opens a menu of every model you can use
  now, in the message box's place; see [choosing a model](#choosing-a-model). In plain output (a pipe or
  `TERM=dumb`) and the VS Code panel, `/model` shows the
  model in use and numbers the models instead. `/model NUMBER` or `/model NAME`
  (`SERVER/MODEL` for a declared server, or a model name on the current one)
  switches between tasks everywhere. The switch is saved in the session, so
  resuming it keeps the model; model roles from your configuration no longer
  apply to that session. The VS Code panel accepts
  `/model NAME` in its command box.
- `/connect` in the full-screen terminal connects a provider, with its key
  when it needs one, and keeps its model for every start; see
  [connecting a provider](#connecting-a-provider). In plain output (a
  pipe or `TERM=dumb`), the VS Code panel and the desktop app it answers
  with one line that points to `gearfifth connect` in a terminal; the app's `/`
  menu and command palette do not offer it.
- `/status` shows the session ID, the folder, model, effort, the permissions
  (Ask, Auto or Sandbox), isolation and effective limits (model calls and time
  per task), including stricter limits applied on resume. When an endpoint or key
  variable is set, it shows the provider as `provider: PROVIDER at HOST · key from
  VAR`, or `provider: PROVIDER at HOST · saved key for PROVIDER` when the session
  uses a saved key.
  In the terminal, after the first task, it also lists tasks, model calls and
  input and output tokens counted since opening this session. Missing usage
  reports are marked as partial.
  It also shows how many environment variables commands receive and how many
  are withheld, then one line each for what else is set up: the
  [language servers](LSP.md), the [hooks](HOOKS.md), the optional
  [browser](BROWSER.md) (with why the sandbox keeps it off), the skills by name,
  and the context: its estimated size, measured here without a model request,
  and the size the last reply reported. A part with nothing set up is left out;
  the context line is always there.
- `/details` is the one command for what happened. Alone, it shows what the
  last task did: its result, the changed files, the commands it ran (or that no
  checks were run), model calls, usage and anything left unresolved, then its
  steps by number, short. `/details N` shows one step in full: what it ran, its
  recorded output and, when the sandbox stopped a command from doing something,
  the sandbox's note; `/details before N` lists older steps. `/details changes`
  lists the files Gear Fifth edited in the session: a line with the total (`2 files
  edited +14 −3`), then each file's diff against the file as it is now, drawn as an
  edit's step draws it, under its header row (name, folder, `New` or `Deleted`,
  counts). A
  file too large to show, or one that cannot be read, says so in one line. When
  commands ran, the list ends by saying that what they changed is not in it
  (`1 command ran too; what it changed is not listed here.`), as the app's
  Changes panel does. Plain output gets the same text without colour.
  `/details logs` browses
  [saved command output](COMMAND_LOGS.md), including parts omitted from a large
  result; the model can search these logs and recall small pages. `/details
  context` shows what fills the context: the estimated size of system
  instructions, tool definitions, your messages, replies and results by tool,
  with the last reported total when there is one; it makes no model request,
  also after resume. `/jobs` lists
  [background commands](BACKGROUND_JOBS.md).
- `/plan` switches to Plan mode, as `/mode plan` does, and takes nothing after
  it. The [task plan](PLANS.md) is drawn in the conversation as it changes, and
  the checklist opens from Activity in both clients. `/artifacts` lists and `/artifacts PATH` previews
  [local files](ARTIFACTS.md) without sending them to the model.
- `/resume` opens the list of this folder's other saved sessions that
  `gearfifth --resume` shows, and opens the one chosen in place of this one;
  `/resume ID` names one. It is refused while a task runs. In the desktop app and
  the editors, which list sessions themselves, it says so in one line.
- `/undo` puts back what the latest task changed: edit-tool changes and what its
  commands changed inside the workspace. `/undo list` shows the last tasks,
  newest first; type a number, then `1` files, `2` conversation or `3` both.
  Without a terminal, type `/undo NUMBER [files|conversation|both]`. When a
  file changed later, by you or by a later task, undo lists it and asks once.
  Undoing files requires Build mode and writable enforcement; going back in the
  conversation alone does not, and leaves files as they are: `/undo 1
  conversation` removes the latest task from the conversation when it is the
  newest entry of `/undo list`. See [undo](UNDO.md).
- `/compact [focus]` asks the model for a summary and replaces the conversation
  only if that request succeeds. It reports the estimated size before and after,
  for example `Conversation compacted: about 12k → 2.5k tokens (estimate).` It uses the task deadline and also runs
  automatically when a known context window approaches its limit; see
  [context and compaction](USAGE_ACCOUNTING.md#context-and-compaction).
- `/review [focus]` runs an optional read-only model review of recent work.
  Explicit planning, editing, subagent, team and reviewer model choices from user
  configuration are listed under Roles in the `/model` list; see
  [roles and review](MODEL_ROLES.md).
- Skills come from `~/.gearfifth/skills/<name>/SKILL.md` and
  `.gearfifth/skills/<name>/SKILL.md`, and `/status` names them. The model
  receives short descriptions and loads bodies on demand. Skill text grants no
  permission to execute commands.
- `/agents` lists optional [custom subagents](AGENT_PROFILES.md). `--subagents`
  lets Gear Fifth hand look-ups to read-only subagents: each reads and searches the
  files on its own and reports back briefly; subagents cannot change files or run
  commands. Use `/team on` in Build mode for
  explicit `kind = "team"` ones that stage scoped changes. Only the
  selected subagent receives its instructions. Their notes remain separate
  and user-managed; `/agents reload` refreshes edited definitions.
- `/plugins` manages optional [reviewed local bundles](PLUGINS.md) of skills,
  custom subagents and MCP declarations. Install disabled, review the snapshot,
  enable its exact digest and reopen Gear Fifth. The same actions work through
  `gearfifth plugins` without a model.
- `/memory` manages [project notes and optional session recall](PROJECT_MEMORY.md#project-notes).
  Notes remain explicitly user-owned. `/memory auto on` enables bounded recall
  and moves eligible older reads out of the working prompt; `/memory browse`,
  `/memory recall <query>`, `/memory status` and `/memory clear` inspect or
  control it. Automatic recall is off by default.
- `/mcp` shows configured [external integrations](MCP.md), their states and
  sign-ins; in the full-screen terminal it connects, signs in, opens prompts
  and allows a project's servers, and `/mcp login NAME` and
  `/mcp prompts [SERVER]` open those flows directly. Tool schemas load on
  demand; calls go through the approval policy. `/status` shows the optional
  [browser profile](BROWSER.md), the [language servers](LSP.md) and the
  [trusted tool checks](HOOKS.md), all configured only in user settings.
- `/team on` enables [file teams](TEAMS.md) of subagents in Build. Tasks can declare
  dependencies and build on scoped predecessor changes. Inspect staged
  proposals with `/team status ID`; `/team integrate ID` applies them through
  the parent's normal approvals and checkpoints.

Use `/mode tdd`, or start with `gearfifth --mode tdd`, for test-driven coding; see
[TDD mode](TDD.md).

## Desktop app

```sh
uv tool install --reinstall "gearfifth[app] @ git+https://github.com/Vineet829/gearfifth"
cd /path/to/project
gearfifth-app
```

`gearfifth-app` is a window onto the same runtime as the terminal: a web page
inside Gear Fifth, drawn by Qt's web engine, that uses no network of its own. It
needs the `app` extra; the [README](../README.md#install) gives its size and the
systems it installs on, and without it the command says how to add it. In a
clone, `uv sync --extra app` adds it and `.venv/bin/gearfifth-app` starts it.
The app starts `gearfifth-server` as a private child process and uses the
[line protocol](FRONTEND_PROTOCOL.md): everything that is allowed, asked or
refused is decided by that runtime, and a runtime that stops is said in words
with a way to start it again.

In **Activity**, click **Timelines** to see checkpoints and branches. Choose
**Checkpoint activity** to see completed steps since a checkpoint’s parent.
Choose **Steps** to return to the live list. The top bar, **View → Timelines** and
**F4** also open the graph. If you open the graph while
writing a message, closing the inspector returns you to your draft and text
selection. Click **Find** in Checkpoints or press `/` on a graph row. Search
by title, branch or an exact number such as `#12`. **Enter** and **Shift+Enter**
cycle through matches across pages. **Esc** returns focus to the selected
checkpoint. Use **Changes since parent** to inspect its saved edits, or choose
**Start agent here**. Its first task names the branch.
In **Branches**, **Try another approach** starts a second
agent from the same checkpoint once you enter a task. Each agent works in
its own copy of the project.

Open **Branches** to see each agent's task and progress. You can pause an
agent after its current step, run one step, resume it or review an approval.
Choose **Compare changes** to see the files that branch changed. Pick another
branch as the **From** version to compare the two results line by line. Opening
a saved branch lets you continue working there. [Checkpoint guide](UNDO.md)

**Activity** is the work panel's first tab: what the agent does, step by step,
while it works and afterwards. A row has the time since the task began, the step
and how it went: the lines an edit added and removed, the exit code of a command
that failed, `passed` for one that failed before, and how long it took. Above the
list one line says how the task goes, another what deserves a look (a failed test
run, a command that takes longer than usual, what you are needed for next), and a
thin bar how far the plan is. A finished task shows where its time went: the
model, the steps and your answers.

**Pause** stops the task once its running step has ended. While it is paused,
**Run one step** lets one step through and **Resume** goes on; **Cancel** takes
back a pause that has not begun. While a question waits, **Review request** goes
to it.

Click a step, or press Enter on it, for its recorded times and results. **Show in
conversation** opens the same step there. **Note about this step** sends the agent
a correction that names the step, and your draft stays in the message box. A
background process has **Stop job**. **Find steps** (`/`) matches the same words
as the terminal's find, and **Last failure** (`!`) opens the step that failed
last. In **Steps**, a one-time approval appears in the corresponding action’s
details. A refused action also keeps the decision in its details.
Pending requests and session-wide approvals keep their own rows.
**Everything** and search include the original approvals, plan
updates, model requests and checkpoints. The list follows the latest step until you
scroll up or open one. It then stays where you read, and the button at its end
says how many steps are new and takes you back. With the list focused, the arrow
keys, **Home** and **End** move, **h** pauses or resumes, **.** runs one step and
**M** writes a note and **E** switches between Summary and Everything.
**1**, **2** and **3** open Steps, Timelines and Rules. Steps opens the latest
prompt by default. Instructions sent during a run have their own numbered rows
alongside the original prompt. Click a prompt to expand or fold its steps.
Click **Full prompt** beside the expanded title to read it in a scrollable view.
**Back to steps** or **Esc** returns to the selected prompt.
**Export this task** in the Steps filter menu includes the follow-ups in that task.

In **Rules**, choose **Create custom rule**. Select a condition and enter
the requested values. Use an exact workspace-relative path such as
`src/main.py` or a command such as `pytest -q`. Selecting a command only
matches future runs. Saving a rule never runs that command. Where both actions
are available, choose **Pause the agent** or **Notify me**, then **Save rule**.

Both interfaces keep stop points and usage alerts with the saved session.
File, command and agent watches last until the live session closes.
Background command watches use the job’s exit result. A one-time completion
watch switches off after it fires. Usage alerts fire once per task. For example, **Tool steps** set to `20` with
**Notify me** reports the threshold without pausing work. Context rules
require the model’s context window and token usage. Pause rules apply at
the next matching point in the main task and leave approval requests in place.

When the agent creates a plan, click the progress bar in **Activity** to open
the checklist. Click the **Plan** heading or press **Esc** to return to the
steps. During a run the checklist also shows the current task and operation. **Show in conversation** opens the corresponding message
or running step. When the agent needs approval, **Review request** takes you
to the original question.
In a long plan, the line above the list names the step in progress, or the
first pending one. Click it to go to that step.

In **Changes**, press `/` to find a changed file by its path; a longer list
always shows the field. **J** and **K** go from file to file, **N** and **P**
from change to change. **Add this line to draft**, in a changed line's context
menu, puts the file, the line number and the line into your message where the
cursor is. **Add a changed line to draft**, above the diff, lists the changed
lines to choose from.

From **Steps**, choose **Background commands** from the **Summary** or
**Everything** menu. The list shows running commands first and
stays current while the agent works. A row opens to the whole command and its
output, error output first when it failed; **Next part** reads on in a long one.
**Stop** ends a running command, after you confirm it in the row.

Click the token count by the message box for context and usage details.
You can also open **Context and usage** from the command palette.

Drag the panel's edge to set its width. With the edge focused (Shift+Tab from
the tabs), the left and right arrow keys move it, **Home** and **End** choose
the narrowest and the widest, and **0** or a double click goes back to the usual
width. In a narrow window the panel opens over the conversation with its tab
focused, and **Esc** closes it. In the session sidebar, **Esc** clears search or
returns focus to the message box. Press **Esc** from the message box to stop a
running task.

The backend uses the selected installed Python in isolated mode (`-I`), so a
project package named `gearfifth` or a `PYTHONPATH` value cannot replace the app.
Use the documented virtual environment or install Gear Fifth into that interpreter;
a package available only through `PYTHONPATH` or Python's user site is insufficient.

Typed in a terminal, `gearfifth-app` starts the app as its own process and
gives the prompt back as soon as the window is up, printing nothing; what the
app prints goes to `~/.gearfifth/logs/app.log` (private to you, emptied past
1 MB). When the app ends before its window is up, one line says so and points
to that log. Started any other way, such as from a script, it runs in the
foreground.

- **The conversation.** Your messages and the replies, with their Markdown
  rendered; a task's steps as one line that opens, led while it works by Gear
  Fifth's gear, its glow pulsing (a small turning gear marks a
  running step; with reduced motion, from the system or Settings → Motion, it
  stays still); what the task changed stays in view under that line: each edit
  with its counts and its first six rows, from one unchanged line before the
  change, as the terminal shows them, and `… +N lines`, which opens the whole
  diff, as a click on the edit or Ctrl+O does; a command that failed in the sandbox shows, under its output,
  what the sandbox refused and what to do, in the terminal's words; the question with the
  runtime's line about what cannot be undone and the second question of strict
  checks as a step of its own; the answers are the terminal's, `Yes`,
  `Yes, for this session` and `No`, chosen with Y, S and N, and D shows the full
  details; under the last reply, copy, copy as Markdown and Undo
  for the latest task that changed files, with the task's outcome; the count of
  changed files there opens them in the work panel.
- **The message box.** The mode (Plan, Build or TDD; Docs while docs mode is
  on), the permissions chooser with Strict, the model chooser and the context.
  The permissions chooser offers Ask, Auto and Sandbox, each with one line that
  says what it does; Auto, which asks least on this computer, has the warning
  colour. Shift+Tab switches between Ask and Auto; Sandbox is chosen in the menu. The chooser shows the list that `/model` shows in the terminal,
  from the same collector: servers by group, each model's state, runtimes that
  are installed but not running with the line that starts them, servers that
  did not answer, and the model roles with where their requests go.
- **The sidebar and the work panel.** The sidebar shows the folder (its full
  path in its tooltip and its menu, which also opens another folder), a New
  session row, the search, and the folder's sessions under Today, Yesterday,
  Previous 7 days and Older, newest first, one line each with its time. A
  session's title is the first sentence (or first line) of its first message, cut
  after a whole word when it is too long; the top bar and the window's title say
  the same. The open
  session is always listed and selected; while its task runs, a small turning
  gear marks its row, and an amber dot while a question waits. A session opens
  with a click or Enter; its menu (⋯) opens a copy or copies its ID, export or
  delete command. The work panel has two tabs, **Activity** and **Changes**.
  **Steps**, **Timelines** and **Rules** all open within **Activity**. In **Changes**, a diff gives each line its old and its new line
  number, says the unchanged lines between changes in words (`39 unchanged
  lines`), and marks a new file New and a deleted one Deleted. In a git repository, Changes has two groups:
  **This session** (the files Gear Fifth changed) and **Working tree** (what git
  reports, staged and not staged, new and deleted files, with letters, counts
  and the selected file's diff; binary, large and protected files are listed
  without contents). It is read after each task and with Read again, through the
  runtime's read-only `git_changes`; nothing is staged or committed from here.
- **Notifications.** When a task finishes, fails or stops, or a question waits,
  while the window is not in front, the system shows one line (`Task finished in
  project`, `Gear Fifth is waiting for your answer`); clicking it brings the window back on
  that session. Qt's tray support shows it: the notification centre on macOS, the
  desktop's notification service on Linux where a tray or status-notifier host
  runs; the system's own notification settings apply. The window also asks for
  attention (the Dock icon bounces, the taskbar entry is marked).
- **Docs mode**, turned on and off by typing `/docs` in the message box: the same
  first question as the terminal before the index is made, a keyword index, and
  the numbered sources under each answer. While it is on, **Leave docs mode**
  next to the mode goes back to the mode you were in, as `/docs` does. The mode
  menu and the command palette do not offer it.
- **Opening a session.** A new session opens on the start screen: Gear Fifth's
  gear, one question (`What needs doing in project?`) and the message box with
  the folder. What the session opened with,
  such as what the project gives the model or a warning, is a quiet line under
  the question (a warning in its own colour); the conversation begins with your
  first message. A saved session shows its conversation, then
  `Stopped before the task finished` where a task ended before it finished, the
  lines that only inform and the warnings.

- **Keys.** A key means what it means in the terminal. **Ctrl+O** shows each
  step's output, in every task and in the tasks that follow, and folds it again
  to one line each (a single step still opens and closes with a click).
  **Ctrl+J** in the message box is a new line, as Shift+Enter is. **Ctrl+C**
  stops the running task, as Esc does; with no task running it clears the
  message box, and Up brings the text back. On macOS these are the Control key
  (⌃O, ⌃J, ⌃C), and the app's own actions use ⌘: ⌘O opens another folder and
  ⌘J the work panel. Elsewhere those two are Ctrl+Shift+O and Ctrl+Shift+J, and
  Ctrl+C copies when text is selected. The keyboard shortcuts list (⌘/ or
  Ctrl+/) shows them all.
- **Zoom.** View → Zoom In, Zoom Out and Actual Size (Cmd/Ctrl+=, Cmd/Ctrl+−
  and Cmd/Ctrl+0; plus works with or without Shift) make everything in the
  window larger or smaller in a browser's steps, from 67 % to 200 %, and show the
  new percent for a moment. Settings → Zoom has the same steps; a click on its
  number goes back to 100 %. The zoom is kept in the app's own settings file,
  `~/.gearfifth/app.json`, and set before the window is drawn. It is the only size
  control: a text size saved by an earlier version becomes the zoom once (small
  90 %, large 110 %), unless a zoom other than 100 % was saved too. At a larger
  zoom the window keeps room for the page:
  it cannot be made smaller than the page's smallest layout at that zoom, within
  the screen. A window too narrow for the session list beside the conversation
  folds the list into the rail, whose Sessions button shows it over the
  conversation.
- **New sessions.** Settings → Permissions chooses what new sessions start on:
  Ask, Auto or Sandbox, each described in one line. A "Start in Auto" saved by
  an earlier version, which was Auto inside the sandbox, becomes Sandbox and the
  next session says so once.

The app has its own icon, Gear Fifth's gear in the terminal's blues on a dark
rounded tile, drawn for each size: the Dock, the app switcher, the taskbar, its
windows, its notifications and About show it. On macOS the app names itself Gear
Fifth for the menu bar before Qt starts (a process started from Python is
otherwise named after Python).

On macOS the window's buttons sit on the sidebar;
`GEARFIFTH_APP_TITLE_BAR=standard gearfifth-app`, or Settings → Title bar,
keeps the system's title bar. `gearfifth-app` takes `--workspace`,
`--session-id`, `--mode` (plan, build or tdd), `--provider`, `--model`,
`--effort`, `--endpoint`, `--api-key-env`, `--auto`, `--sandbox`, `--subagents`
and `--trust-project` for one run, each described as in `gearfifth --help`.
The options that these permissions replaced keep
what they meant and say once what to use now, as in the terminal (see
[options that the permissions replaced](ISOLATION.md#options-that-the-permissions-replaced)).
`--helpers`, its name for `--subagents` in Gear Fifth 0.3.0, is still taken,
and the app says once: `--helpers is now --subagents.` Without
`--workspace` it uses the current folder and, like the terminal, does not
connect when that folder is your home folder, `/`, a folder above home or a
protected folder such as `~/.aws`; choose a project folder instead.

## VS Code

The thin extension lives in [`editors/vscode`](../editors/vscode). Its small
JavaScript layer is required by VS Code's extension host; all agent behavior stays
in Python. It has no runtime npm dependencies.

For local development:

```sh
code --extensionDevelopmentPath=/absolute/path/to/gearfifth/editors/vscode /path/to/project
```

In that window's **user** settings, set `gearfifth.pythonPath` to the absolute Python
executable with Gear Fifth installed: for the one-command install, the path that
`echo "$(uv tool dir)/gearfifth/bin/python"` prints, and in a clone,
`/path/to/gearfifth/.venv/bin/python`.
Run **Gear Fifth: Open** from the command palette. **Gear Fifth: Resume Session** accepts a
saved session ID, and **Gear Fifth: Add Selection to Draft** copies the selected text
without sending it. The panel has mode shortcuts (Tab cycles Plan, Build and TDD),
approvals with Yes and No buttons, a Stop button, a local Work inspector
and slash commands. The Work inspector uses a compact view menu that also fits narrow
editor panels. A question shows the terminal's lines for it, sent by the backend: the
notice when the action needed escapes, the overview lines (tool, effects, directory,
file targets) and the exact action. On resume the panel shows, after the saved
history, each action whose outcome is unknown and a damaged last log line, in the
terminal's words, and reports them shown once they are there. Slash commands use the
terminal's parser rather than being sent as user tasks. The approval list next to
the mode offers Ask, Auto and Sandbox with one line each; `/ask`, `/auto` and
`/sandbox` switch the same way, and the `status` reply carries the new `approval`
and `enforcement`. Inspection commands such as
`/help`, `/details` and `/memory status` are local; model-backed commands such as
`/compact` make their documented requests.

Expand **Work** to inspect the current **Plan**, recorded **Changes**, **Teams**, or **Artifacts**
without adding messages to the conversation. Refresh reads the local session; it
makes no model request and remains available while a task runs. The visible view
also refreshes after relevant session events. A collapsed Work panel makes no
inspection requests. Plan evidence distinguishes observed results from model
reports. Changes show bounded previews of Gear Fifth's recorded file checkpoints,
including diverged or unknown outcomes; they are not a complete Git diff or a
record of every command's side effects. Team proposals remain separate from
applied files and conflicts. Each subagent shows its declared dependencies; blocked
subagents show the predecessors and recorded reason preventing them from starting.
Inspecting a proposal does not integrate it.
The Teams view includes staged diffs and an **Apply proposal** button for
an idle Build session. Applying uses the shared command, normal approvals and
fresh baseline checks; an intervening human edit blocks it. The composer keeps
its draft. Details and preview bounds are in [File teams](TEAMS.md).

In **Artifacts**, choose a recorded file or type a workspace path, select
**Preview**, then use **Next page** for longer text. Previews are local and keep
the message draft intact. A file change between pages asks you to reopen its
first page. Artifact paths are shown and suggested with control and formatting
characters as escapes; the preview requests the recorded path. See
[artifact previews](ARTIFACTS.md) for binary files and size limits.
An optional [browser profile](BROWSER.md) adds its saved output files to this
same view. `/status` shows the browser's connection and setup without starting the service.

Input becomes available after history loads. Startup deadlines pause for pending
approvals, and connection failures show Python settings and diagnostic output.
Close the failed panel and open it again to recover its workspace's draft. An
interrupted task resumes its saved session with a warning; it is never sent
automatically. Draft handoff is bounded and held only in extension memory, so it
does not survive an editor restart. See the [editor guide](../editors/vscode/README.md)
for recovery limits and setup details.

Only trusted, filesystem workspaces are supported. Interpreter configuration is
machine-scoped. The webview loads extension-owned assets under a restrictive
content security policy and displays model/tool text as text, not HTML. The
extension host accepts from the page only these requests, each with only its own
fields: `send` and `steer` (`text`, at most 1 MiB, no NUL), `command` (`text`: one
line starting with `/`), `mode` (`plan`, `build` or `tdd`), `cancel`,
`status` and `history` (no fields), `acknowledge` (`uncertain`: call IDs from the
last open reply), `approve` (`request_id`, `response` with `decision` `approve` or
`deny` and `scope` `once`), plus the checked `inspect` and `artifact` requests. Any
other request, or one it cannot deliver, is answered with the reason, which the panel
shows; a refused task or correction is put back in the composer. An `approve` is
forwarded only for the question the host last posted to the page, once, and only when
the panel has been visible for at least 0.6 seconds since it was posted; an answer
that could not be delivered leaves the question answerable. The page cannot choose a
workspace, interpreter, endpoint or session. See the
official [webview](https://code.visualstudio.com/api/extension-guides/webview) and
[workspace trust](https://code.visualstudio.com/api/extension-guides/workspace-trust)
contracts used by this adapter. On Windows, open the project through VS Code's
WSL extension so Gear Fifth runs in Linux.

The panel uses the current user provider configuration. It does not discover
credentials or start a model server.

## Crash records

If `gearfifth`, `gearfifth-server`, `gearfifth-acp` or `gearfifth-app` stops on an
unexpected internal error, it prints one line with the error type and the path
of a crash record in `~/.gearfifth/crash`, then exits with an error status. With
`--json`, `gearfifth` prints this line as a JSON error with code `internal`.

The record is private to your user: a 0600 file in a 0700 folder. It holds the
time, Gear Fifth version, entry point, Python version, platform and the traceback:
file paths, line numbers, source lines and exception types. Exception messages
and local values are left out, so it holds no prompt text, file contents or
environment values. The file paths show where Python and Gear Fifth are installed,
which can include your user name. Attach the record to a bug report. Gear Fifth keeps
the 20 newest records. If the record cannot be saved, Gear Fifth prints the traceback
instead.

## Checks

See [known limits](KNOWN_LIMITS.md) for current verification coverage and
[contributing](../CONTRIBUTING.md) for the development checks.
