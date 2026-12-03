# Sessions and exports

## Saved sessions

Sessions and sibling checkpoint folders are stored in `~/.gearfifth/sessions/`;
input history is in `~/.gearfifth/history`. Session logs contain prompts, model
replies, tool calls and results. Checkpoints contain original file contents.
Gear Fifth creates `~/.gearfifth` and the folders in it with mode 0700 and its files with
mode 0600. When an existing `~/.gearfifth` or `~/.gearfifth/history` that you own is
open to group or other users, as earlier versions left them, Gear Fifth removes that
access at start. Other folders that already exist keep their mode.

`gearfifth sessions` lists the saved sessions, grouped by folder with the
current folder first, newest first within a folder. The newest session is the
one active last, whose log was written last; `--continue` and `export` without
an ID pick the same one, except that `--continue` passes over a session that is
open in another Gear Fifth process. Each line shows the session ID, when the
session was last active (local time), its number of tasks and the first line of
its first task. With `--json`, each entry also has `tasks` and
`first_task`.

Saved sessions are opened with options:

```sh
gearfifth --continue                  # or -c: this folder's newest session
gearfifth --resume                    # or -r: choose one from a list
gearfifth --resume 20261120T1608      # the session this ID names (its start is enough)
gearfifth --continue "next step"      # a task in that session, then exit
gearfifth --resume 20261120T1608 -- "next step"
gearfifth --continue --fork-session   # a new session from a copy of the newest
gearfifth --resume 20261120T1608 --fork-session --after 2
```

`--resume` without an ID, in a terminal, opens a list of this folder's saved
sessions, newest first, each with its title (the first sentence of its first
task, as the app shows it) and when it was last used. Arrows and Enter open one,
typing narrows the list, a digit opens that row, and Esc leaves; it is the same
list as `/model`'s. A damaged session and one open in another Gear Fifth process
are listed below it, with the reason, and cannot be chosen. Without a terminal
(a pipe or `--json`) `--resume` needs an ID, and says so in one line. With no
saved session for the folder, it says that. `/resume` opens the same list in a
running session and switches to the session chosen in place of the open one, in
that session's saved mode; `/resume ID` names one. It is refused while a task
runs.

`--fork-session` goes with `--resume` or `--continue`: it starts a new session
from a copy of that conversation, up to its last finished task or the task that
`--after` names; files are not copied. `gearfifth resume` and `gearfifth fork`,
the commands of Gear Fifth 0.3.0, run nothing now: each says in one line what to
type instead, for example `gearfifth resume is now gearfifth --resume
20261120T1608: run that instead.`

`--resume`, `export` and `sessions --delete` accept the first characters of an ID
when they match exactly one saved session; when they match several, Gear Fifth
names the matches and starts nothing. An interactive resume or fork first shows
the last three tasks of the session, each with how it ended. When the newest
session for the folder cannot be loaded, `--continue` and `gearfifth export`
without an ID use the newest one that loads and print `Gear Fifth: Skipped
damaged session ID (gearfifth sessions shows why)` on standard error for each
newer damaged one. `--continue` also skips a session that another Gear Fifth
process has open, with `Gear Fifth: Skipped session ID: it is open in another
Gear Fifth process`; when every session of the folder is open, it says so and
names the newest for `gearfifth --resume ID --fork-session`. `--fork-session`
and `export` read an open session as it is. Resuming reconstructs completed work
and reports interrupted actions whose outcome is unknown; it does not replay
them. `gearfifth --mode plan --continue` changes the resumed session's mode.
Resume takes the approval and isolation of the session's last switch between
Ask, Auto and Sandbox, or how it started, and never asks less often or isolates
less than that or than your configuration; `--auto`, `--sandbox` and `--strict`
then work as on a new session: `--auto` switches to Auto, `--sandbox` to
Sandbox and `--strict` turns strict checks on. See
[Ask, Auto and Sandbox](ISOLATION.md#ask-auto-and-sandbox). A resumed session keeps its
workspace. Credential settings are used only
for the provider and normalized endpoint they were configured for. To resume an
Anthropic or OpenAI session at a different custom endpoint, first configure that
provider, endpoint and its `api_key_env` in your user configuration; Gear Fifth
refuses to send another endpoint's key there.

A session is open in one Gear Fifth process at a time. Resuming or deleting a
session that another Gear Fifth process has open is refused with a message that says
so.

When the last line of a session log is incomplete or damaged, for example after
a crash during a write, Gear Fifth loads the session up to that line and saves the
line's bytes to a separate `SESSION_ID.partial-*` file next to the log.
Exporting such a session prints a warning and exports the events before that
line. Damage anywhere else makes the session unloadable. `gearfifth sessions` lists
such sessions as damaged, with the line and the reason, instead of hiding them;
with `--json` they appear under `damaged`. A line nested too deeply to read
counts as damage too.

A new session's log is created under a hidden name and is held before it appears
in the folder, so a session that another Gear Fifth process is starting is never
listed, deleted or pruned. A log that holds no complete line has nothing to resume:
Gear Fifth stopped while writing its first line. `gearfifth sessions` lists it under
the damaged sessions as `no saved events: Gear Fifth stopped while writing the first
line`, and `--json` marks it with `"empty": true`. `--resume` refuses it and names
`gearfifth sessions --delete ID`. `--prune DAYS --yes` removes such logs as it
removes idle sessions. It also removes a hidden log that a stopped process left
while it started a session, once that process is gone.

When a session log or an undo copy cannot be written, for example on a full
disk, Gear Fifth stops with the file and the system's words, such as `Cannot write the
session log PATH: No space left on device`, followed by `; resume before
continuing` or `; resume to recover`, and `Cannot save the undo copy in FOLDER: No
space left on device`.
No change runs without its undo copy. Resume after freeing space.

`gearfifth sessions --delete SESSION_ID` removes the log, its undo contents and its
private staged team data; it leaves project files alone. `gearfifth sessions --prune
DAYS --yes` removes sessions idle for that many days, and logs with no saved
events; review `gearfifth sessions` first. Separate partial-line backups are not
removed with their session.

## Exports

`gearfifth export SESSION_ID --output transcript.md` writes a readable transcript to a
new private file and prints `Exported session SESSION_ID to transcript.md` on
standard error. Omitting the session ID selects the newest session for the
current workspace. Existing output files are never overwritten; Gear Fifth
names the file and asks for a new name instead. Exporting uses the saved
journal and requires no model or live workspace reads. The transcript marks a
resume only where something followed it, and a fork by the task number it was
made after. Its header names the permissions the session started with, in the
words of `/status`, for example `Permissions: Ask (commands run on this machine)`,
and each switch between Ask, Auto and Sandbox is one line where it happened, such
as `_Switched to Auto (commands run on this machine)._` or
`_Switched to Sandbox (writes only in this folder, network on)._`, so the
transcript shows which commands ran without a question; any switch into the OS
sandbox, also one saved as Auto before Sandbox existed, reads as Sandbox. A resume
that continued on Ask because the sandbox failed its self-check shows
`_Continued on Ask (...)._`. Where a question offered more than the action, as
for any page of one site, the action names that answer in the question's words,
such as `Offered: Yes, allow any page on https://example.com for this session`.
A resume
lists `Outcome unknown, not run again: ...` for every action still unreported at
that resume, so an action can be listed at more than one resume until a client has
shown it.

Session logs and exports keep tool output as it was recorded, except for the
credentials Gear Fifth reads, which are replaced by `<redacted>` wherever they
appear, also in what a command printed:

- the API key it sends to a model server, from the server's variable or saved,
  for the session's model, its model roles and every server whose models it
  lists, and the header values it reads from `headers_env`;
- every key saved with `gearfifth connect`, also one the session does not use;
- the access tokens, refresh tokens and client secrets of MCP sign-ins, also
  of servers the session does not use;
- the values of the variables an MCP server's `env` and `bearer_token_env`
  name, and of your variables (`${VAR}`) that a project's MCP server passes on;
- the password in the proxy address it connects through (`HTTPS_PROXY` or
  `ALL_PROXY`).

The session log is written with them replaced, so an export shows `<redacted>`
too. An export also replaces every saved key and MCP sign-in, so a log written
before one was saved does not show it either. Only values of 16 characters or
more are replaced, so that ordinary words never change, and one process keeps
the 64 newest. Gear Fifth does not remove other credentials or secrets that a
command printed, or that a file the model read contained, such as the lines of
a `.env` file or the variables that `[shell] pass_env` and a language server's
`env` pass on. Review an export before you share it.

Tool evidence includes the tool, call ID, event number and recorded status.
Subagent observations identify their parent task-tool call. Nested workflow actions
identify their parent workflow call and authored step. These labels distinguish
saved observations from the subagent's final answer or the workflow's selected
result. Exporting them does not insert them into model history or grant permission
to edit files that only a subagent read.

Each saved tool-output preview is limited to 40 lines and 16 KiB of UTF-8 text
after visible control-character escaping. Previewing a long line does not split
or copy the full output. Metadata stays bounded, escaped and on one line; code
fences adapt to backticks inside the preview. Fence and metadata bytes are outside
the preview-text budget, and the complete transcript has no export-size cap.

When the subagent saw shortened text, the transcript identifies that separately;
the preview still comes from the saved tool output. A clipped export preview
points to the complete recorded output in JSONL or `/details N`. A truncated
tool capture is different: omitted source content was never saved in that record
and cannot be recovered by exporting it.

`gearfifth export SESSION_ID --format jsonl` retains every saved event and field,
including full recorded observations and shortening metadata. JSON escaping
preserves field values while keeping terminal controls inert; serialized JSON
spacing need not match the original journal file.

The current CLI loads and renders the transcript before writing it. The session
reader accepts journals up to 512 MiB. Export output is written directly to its
new destination; interrupted writes may leave a partial file. Cooperative streaming
and atomic publication remain separate lifecycle improvements.
