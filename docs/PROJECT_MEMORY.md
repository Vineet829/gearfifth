# Project instructions and memory

A project reaches the model in two ways: instruction files in the project
folder, and notes that you save with `/memory`. This page describes both, and
what a project folder can change on its own.

## Instructions in AGENTS.md

When a session opens, Gear Fifth reads `~/.gearfifth/AGENTS.md` and the workspace
folder's `AGENTS.md`, or its `CLAUDE.md` when it has no `AGENTS.md`. When a tool
call first targets a subfolder, Gear Fifth also reads the same file in each folder on
the way down to it. A subfolder's file applies to files in that folder and
overrides its parents. Newly discovered guidance defers a write or command so
the model can reconsider it before execution. Attachments include their
applicable guidance and are checked like ordinary reads.

All instruction files share `limits.instructions_max_bytes` (32 KiB by default);
text over it is cut, with a `[truncated]` line, or left out, and a warning when
the session opens names each file that was cut, and each file the shared budget
left out. At start-up, a project instruction file that is a symbolic link or
cannot be read is skipped with a notice; a subfolder's such file is skipped with
one notice in the session when an action first reaches its folder.
Neither stops a session or holds back an action. Your own `~/.gearfifth/AGENTS.md`
is skipped with a notice too when it is a link to a file that does not exist, a
folder, or a file or folder you cannot read; only a missing file means none.
When the workspace holds your own file, for example when it is a link into the
project, it is read once, as yours.
Instructions are text for the model: they cannot change modes, approvals or settings.

## What a project folder can change

Gear Fifth reads these files from the project folder in every session, without
`--trust-project`:

- Instruction files, as described above.
- Skills in `.gearfifth/skills/NAME/SKILL.md`. A project skill whose name is that of
  one of your own skills, ignoring case, is not used: yours comes first, and the
  session says so in one line. Of the 50 skills a session uses, your own come first.
- Custom subagents in `.gearfifth/agents/NAME.toml`. A project one replaces
  yours with the same name, and the session warns that it does.
  They cannot set credentials, hooks, models or permissions; see
  [custom subagents](AGENT_PROFILES.md).

When a session starts, one line says what the project gives the model: the
instruction file it used, if any, and how many skills and profiles, for example
`From this project: AGENTS.md, 3 skills and 2 custom subagents, ...`. When the workspace
is your home folder, its `.gearfifth` folder is your own: its skills and profiles
are yours, not the project's, and no line says that one replaces another.

These files are text for the model. They can steer what the model asks to do,
but every edit and command still goes through your mode and approval settings.
Review them in a project you did not write. File tools cannot write `.gearfifth`,
and command isolation keeps commands out of it; on the host, a command that
writes there still needs your approval.

The project's `.gearfifth/config.toml` loads only with `--trust-project`; without
it, Gear Fifth ignores the file and shows a warning. With it, the file can only:

- change the mode without widening it: Plan cannot become Build or TDD,
  and TDD cannot become Build;
- make `approval` stricter;
- lower numeric `[limits]`, except `instructions_max_bytes`, whose budget also
  holds your own `~/.gearfifth/AGENTS.md`, and set `compact_for` and
  `[limits.prices]`;
- add `denied_tools` or [command restrictions](CLASSIFIER.md#command-rules)
  through `command_rules.ask` and `command_rules.deny`.

A project file that sets the model, the provider, endpoint, `api_key_env`,
isolation, `[shell]`, `[sandbox]`, language servers, hooks, the browser, model roles, teams,
workflows or automatic memory stops Gear Fifth with an error that names the
settings and says to set them in `~/.gearfifth/config.toml` or with command-line
options, even with `--trust-project`: a project cannot choose where your code and
your keys go. MCP servers that a project declares, in `mcp_servers` of its
`.gearfifth/config.toml` or in its `.mcp.json`, are not settings: each one waits
until you have seen it in `/mcp` and said yes for this project, trusted or not;
see [servers that come with a project](MCP.md#servers-that-come-with-a-project). Command-line options still override project settings.
Project notes, plugins and session memory are kept under `~/.gearfifth`, never in
the project folder.

## Project notes

Project notes stay available across Gear Fifth sessions without placing the whole
collection in each model request. Save only what should carry forward.

```text
/memory add The workshop starts October 15. Wheelchair users enter from the north.
/memory
/memory show 1
/memory set 1 The workshop moved to October 16. Wheelchair users enter from the north.
/memory find workshop
/memory forget 1
```

One `/memory` command handles inspection, saving, correction and removal. Notes
are literal user-provided text with a source label, revision, timestamp and
content hash. Gear Fifth does not infer preferences or silently save model claims.
Identical notes reuse their existing ID. Concurrent edits require the current
revision, so a stale write cannot overwrite a newer correction. In the terminal,
`/memory set` and `/memory forget` are refused when the note changed since this
session last showed it, or when another session changed it while this one was open
and it was not shown since; show it again, then repeat the change. The same holds
for a custom subagent's notes with `/agents memory NAME set` and `forget`.

If another session is updating the same notes, wait for it to finish,
review the latest version and retry.

The model can search or browse saved notes and request additional pages.
A search can miss paraphrases. Recall results are limited to 4,096 bytes or
the configured output limit, whichever is smaller. Corrected or deleted
notes can make earlier answers stale.

Memory is scoped to the canonical workspace directory and stored privately in
`~/.gearfifth/memory/<workspace-hash>/memory.json`. Different folders have separate
stores. Invalid scope, damaged data, oversized
stores, symlinks and special files fail visibly: the message names the store's
`memory.json` and says to move it aside to start with no notes, or to restore it.
Gear Fifth does not change the file, and tasks still run. Limits: 2000 entries, 8192 bytes
per note, 4 MiB per store. Moving a project changes its scope; automatic migration
is not provided in this release.

Forgetting removes the entry from future retrieval, including its stored text.
Earlier quotes can remain in session logs and current conversation context;
start a fresh session if that context must be excluded. Session deletion and
project-memory deletion are separate actions. Hashes detect damage; they do not
make memory trusted instructions or protect against arbitrary host code running
as the same user.

## Automatic session recall

An optional exact-source archive now complements explicit project notes. Enable
it with `/memory auto on`; inspect `/memory status` or `/memory recall <query>`.
Use `/memory browse` to list source IDs, then `/memory browse <source-id>` to
inspect a document's section catalogue. The model has the same discovery and
exact-page operations through `session_memory`.
`/memory auto off` removes the automatic packet and recall tool from future model
requests. User configuration can set:

```toml
[automatic_memory]
enabled = true
max_bytes = 4096
max_sources = 8
```

Automatic recall can bring earlier requests and file excerpts from this
session into future model requests. It excludes assistant reasoning and
shell logs. Use `/memory status` to check for omitted sources. A search
can miss relevant text, particularly if you use different wording.

The archive has limits of 8,192 sources, 16 MiB total and 256 KiB per
source. The configured request budget is in bytes. Recall does not make
a file eligible for editing. Files that have changed or become unavailable
or restricted can no longer supply current evidence.

`/memory clear` excludes earlier events from future automatic retrieval; it does
not erase saved session logs or user-owned project notes. Rewinds remove sources
from the rewound tasks. Resumes reconstruct eligibility; conversation forks remain
scoped to their copied history. Session text can contain user or file secrets, so
automatic memory is opt-in and never crosses workspace/session boundaries.
