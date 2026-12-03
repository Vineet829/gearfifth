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
- add `denied_tools`.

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

Mutations wait up to 500 ms for a busy cross-process lock, then report a conflict
without changing notes. Async frontend paths keep this bounded transaction off
the event loop; a transaction already writing finishes atomically.

The model can search a small catalogue and then fetch exact notes by ID. Recall
responses are capped at **4096 UTF-8 bytes**, or the smaller configured output
limit, including JSON/provenance. This is a byte bound, not a tokenizer-independent
token count. Long notes have an explicit `next_offset`; Unicode and escaped text
reconstruct exactly across pages. Search is lexical; the model can browse the
catalogue when a paraphrase misses. No claim of semantic completeness is made.
Before the first note is saved, the memory tool adds no schema to the prompt.

When you correct or forget a note, a small durable notice tells the model that
previous recalls and summaries may be stale. Repeated edits before a task share
one notice. Resuming preserves this notice without creating fake user tasks.
Recalls reload the current store, including edits made in another process.

Memory is scoped to the canonical workspace directory and stored privately in
`~/.gearfifth/memory/<workspace-hash>/memory.json`. Different folders have separate
stores. Writes are locked and atomic. Invalid scope, hash damage, oversized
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

The archive is derived from this session's saved user requests and successful
bounded file reads. It does not archive assistant reasoning or shell logs. It
keeps exact source sequence IDs, content hashes and byte spans. Lexical matching
ranks chunks, paths and headings, discounts terms repeated throughout a source,
and includes neighboring whole lines when they fit. Source IDs allow exact UTF-8
paging. Identical observations of the same file revision are deduplicated during
query selection; explicit source IDs preserve access to each retained observation.
Arbitrary paraphrases can still miss a lexical match. The bounded source/section
catalogue gives the model another way to discover evidence without an embedding
service or a separate selector model.

Before each model request, eligible older reads of at least 2 KiB are replaced
with small recall pointers. The original conversation and durable log stay intact.
The current task, newest two tool-result rounds, errors, instruction carriers,
visible delta bases and modified/shortened outputs remain in the request. A read
is offloaded only while its exact source remains retained, current and permitted
by policy. Disabling or clearing memory therefore leaves no dangling pointers in
saved history. Subagents and explicit compaction requests keep their own context.

Automatic retrieval runs against the projected request, so an offloaded document
can contribute relevant passages immediately. Whole sources already visible are
excluded. After compaction, the archive can also supply evidence from earlier
reads. Model-directed browsing uses ordinary tool turns and is included in the
same request limits, cancellation and usage accounting; it has no hidden model
calls. No background extraction or consolidation model is enabled.

The in-memory archive is capped at 8,192 sources and 16 MiB, with at most 256 KiB
per source. `/memory status` exposes omitted-source counts. The durable session
log remains the source of truth; these bounds are not a claim of unlimited recall.

File evidence is rechecked against the current workspace and read policy.
Deleted, changed, protected or inaccessible sources are identified as stale and
excluded. Recall never grants read-before-edit authority. Model requests receive
an automatic packet of at most the configured UTF-8 JSON byte budget, including
provenance; this is not
a fixed token count. At the default setting a repeated 1,000-line document recall
can provide up to a 4 KiB evidence packet, rather than recopying the document.
The model can request further exact pages when needed.

`/memory clear` excludes earlier events from future automatic retrieval; it does
not erase saved session logs or user-owned project notes. Rewinds remove sources
from the rewound tasks. Resumes reconstruct eligibility; conversation forks remain
scoped to their copied history. Session text can contain user or file secrets, so
automatic memory is opt-in and never crosses workspace/session boundaries.

This combines small working context, durable source records, bounded catalogues
and on-demand retrieval. It does not claim the best market-wide result.
Retrieval quality and complete model usage must be measured together.
Background observation, consolidation and semantic routing are not part of the
app.

Python verification includes `tests/python/test_session_memory.py`, project-memory
tests and `scripts/memory_cli.py`; the archive tests include a 2,200-record history,
long-document paging, stale files, policy changes, cancellation and recovery.
