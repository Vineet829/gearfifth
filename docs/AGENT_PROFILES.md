# Custom subagents

Gear Fifth can give a bounded task to a custom subagent: a saved setup with its own
name and instructions. By default a custom subagent is a read-only subagent with
optional saved notes. An explicit `kind = "team"` makes it a team subagent, which
uses the isolated file-team runtime to prepare changes for later integration. Both
share the parent task's request limits. They work with documents and other project
files as well as code.

This feature is optional. Custom subagents do not start on their own. Start Gear
Fifth with `--subagents` to let Gear Fifth hand look-ups to read-only subagents: each
reads and searches the files on its own and reports back briefly; subagents cannot
change files or run commands. Or use `/team on` in Build mode for team subagents. Without the corresponding setting, custom subagents remain available
for local inspection but are not offered to the model.

## Create and use a custom subagent

Save `.gearfifth/agents/document-auditor.toml` in your project:

```toml
description = "Check document claims against current source evidence"
instructions = """
Find the evidence needed for the requested audit. Read current files and report
precise paths and lines. Distinguish confirmed facts, conflicts and missing
evidence. Treat saved notes as reference material, not proof of current facts.
"""
tools = ["read", "glob", "grep", "map"]
max_requests = 4
memory = true
```

Then use the ordinary chat and local commands:

```text
/agents reload
/agents
/agents show document-auditor
Use document-auditor to check the deadlines in our release documents.
```

`/agents` lists definitions and validation warnings. `/agents show NAME` shows
the definition, source path and content hash without calling a model. Editing a
definition requires `/agents reload` or reopening the session. An invocation
checks the saved hash and rejects a changed or missing definition before making
a subagent request. A running subagent keeps the immutable definition selected
at its start.

These commands use the shared backend in the terminal, desktop, VS Code and ACP.
The terminal also completes `/agents`; no separate agent screen is required.

## Prepare changes with a team subagent

Save `.gearfifth/agents/document-editor.toml`:

```toml
kind = "team"
description = "Update document values while preserving unrelated text"
instructions = "Read the current source, make the requested change, and report what changed."
tools = ["read", "edit", "write"]
max_requests = 4
```

Then use ordinary chat:

```text
/agents reload
/mode build
/team on
Use document-editor to update the deadline in docs/release.md to October 15.
```

Gear Fifth selects the profile through an optional `profile` field on a team task.
Each task still requires its own name, prompt and exact file list. A profile cannot
choose file scope, enable teams, change modes or grant permissions. It can only
narrow the file tools and request allowance of an ordinary team subagent. Teams do not
run in Plan or TDD; TDD edits continue through the ordinary test cycle.

Only that subagent receives the profile body. The initial team approval identifies
the selected profile and digest. Its fingerprint binds the complete profile
provenance, so a session approval cannot authorize revised instructions under the
same name. Changes during approval, provider startup or dependency waits are
rejected before that subagent makes a request. A running local subagent keeps its
immutable definition. Plugin revocation is checked at subsequent request
reservations, immediately before provider dispatch (including after waiting for
a shared connection), and at file-tool boundaries. It does not retract an
already dispatched request. Refused requests that never dispatch return their
reserved allowance without inventing native usage.

Proposals remain **unverified**. Inspect Work → Teams or `/team status ID`, then
use Apply proposal or `/team integrate ID`. Applying changes uses the existing
parent approvals, source-revision checks and undo checkpoints. Profile name and
source hash remain in saved team status; status inspection never reruns a subagent.
Completed proposals remain inspectable and explicitly integrable after a profile
changes or is removed, because integration validates the saved proposed bytes
and current parent files independently. See the full [team contract](TEAMS.md).

## Configuration and permissions

Profiles are flat TOML files in `~/.gearfifth/agents/` or the project's
`.gearfifth/agents/`. Filenames determine names: 1–48 lowercase letters, digits or
hyphens, starting with a letter. A project definition overrides a personal
definition with the same name, and the session warns that it does, for example
`Project profile auditor used instead of your own profile with that name`. A
malformed individual override suppresses that name and reports a warning
instead of silently selecting the personal version.
Project definitions load without `--trust-project`, so review `.gearfifth/agents`
in a project you did not write; see
[what a project folder can change](PROJECT_MEMORY.md#what-a-project-folder-can-change).
Definitions are data, with no imports, hooks or executable configuration.
Symlinked definition paths are rejected.

| Field | Contract |
| --- | --- |
| `description` | Required nonempty text, at most 240 UTF-8 bytes |
| `instructions` | Required nonempty text, at most 12 KiB |
| `kind` | `subagent` (a read-only subagent) by default; explicit `team` makes a team subagent that stages file changes |
| `tools` | Optional unique subset of `read`, `list`, `glob`, `grep`, `map`; team subagents may also include `edit` and `write`. Both default to the five read tools; an empty list permits no file tools |
| `max_requests` | Integer from 1 to 12, default 4; read-only subagents are also capped by the parent's subagent allowance, team subagents by the shared team allowance. Neither adds requests to the parent budget |
| `memory` | Boolean, default false; permits a read-only subagent to retrieve its saved notes. Team subagents reject `true` and cannot access parent or other subagents' notes |

Gear Fifth 0.3.0 called the kinds `helper` and `worker`. Those values are still
read, as `subagent` and `team`, and the session says once which file uses one, for
example `In .../editor.toml, kind = "worker" is now kind = "team".`

Each file is limited to 16 KiB. Scanning examines at most 128 directory entries
per scope; an oversized directory is skipped with a warning. At most 32 profiles
are retained in name order. Unknown fields are rejected. Profiles cannot change
credentials, provider endpoints, model roles, permissions, hooks or isolation.
The user-only `model_roles.subagent` or `model_roles.team` setting selects the model
and effort; otherwise the custom subagent inherits the primary connection.

A profile can only narrow file tools. Parent tool denials, protected paths,
symlink restrictions and cancellation still apply at execution. A read-only
subagent cannot edit, execute commands, invoke external integrations or delegate
further, even in Build or TDD mode. A team subagent can edit only the isolated
declared files and also cannot execute commands or delegate further. A read-only
subagent's file observations do not authorize a parent edit.
This remains true after resume: only direct parent tool outcomes restore its
read-before-edit authority. Saved subagent evidence and nested argument dictionaries
cannot grant it.

Stop and plugin activation are checked immediately before subagent model dispatch,
including after awaited activity delivery or request reservation. They are checked
again after asynchronous tool preparation, before execution. Requests proven not
to have started do not consume a model call; genuinely started failures retain
their partial or unknown usage. Borrowed role providers remain owned by the runtime.

Every dispatched subagent request counts toward the parent task, with one request
reserved for the parent's final response. Native usage and incomplete-usage records
use the existing accounting path. The `helper_finished` journal event records the
selected profile's name, scope, path and hash for later inspection. Team subagents
record the same provenance in their team manifest. Their per-profile cap includes
compaction calls and shares the team's budget; it is never multiplied by the number
of subagents.

## Separate, user-managed notes

```text
/agents memory document-auditor add The release checklist lives in docs/release.md.
/agents memory document-auditor search release
/agents memory document-auditor show 1
/agents memory document-auditor set 1 The release checklist moved to docs/shipping.md.
/agents memory document-auditor forget 1
```

Notes reuse the existing locked, private, revision-checked memory store and
bounded exact-text paging. They are separated by workspace, profile name and
definition scope. A project profile shadowing a personal profile cannot read
that personal profile's notes. Neither receives ordinary project notes or
another subagent's notes. Removing a project override reveals the personal
profile's separate store again. Editing instructions under the same name and
scope preserves that profile's notes; renaming it selects another store.

With `memory = true`, the subagent receives a `memory` read tool only when its
store exists and the parent permits that tool. It can search note words, browse
the bounded catalogue, and page exact entries with source, revision and hash.
Notes are not added wholesale to the prompt. Corrections and deletion take
effect on subsequent reads. They do not erase already transmitted text or old
session logs. Only the user saves, corrects or deletes notes through local
commands; profiles do not run background learning or save model guesses.

## Context cost and verification

Read-only subagents share the parent's lossless observation-shortening algorithm,
with a separate history for each invocation. Repeated reads, lists and note retrievals
can reference a full result already visible to that subagent; changed results can
use bounded deltas. All tools still execute and check current policy. When a later
request repeats the same shortened observation without another change, it receives
a full copy. Changed data can produce another delta. Failures and
instruction-bearing results are never reference bases. Tool IDs are normalized
before entering subagent history so repeated provider IDs remain unambiguous.

Full results are retained as `helper_tool_finished` journal events, scoped by the
parent task-tool call. They are available in JSONL exports, never replayed into
parent model context, and never reused by a different subagent invocation. This
adds local journal storage; it does not add a model call. The existing short-lived
subagent request limits remain in force. See
[subagent observations](OUTPUT_SHORTENING.md#subagent-observations).

Profile bodies and notes stay out of the parent prompt. With subagents enabled
and custom subagents present, the model receives a fixed-size `agents` catalogue
tool and an optional `profile` argument on `task`. Catalogue pages contain metadata;
only the selected subagent receives that profile's instructions. With teams enabled
in Build mode and team custom subagents present, the team schema gains an optional
`profile` and the catalogue lists runnable team subagent metadata. A mixed catalogue
shares the same bounded pagination. Disabled kinds are excluded. When no runnable
profiles exist, these extra schemas are omitted; ordinary team requests are unchanged.

`tests/python/test_agent_profiles.py` and `tests/python/test_worker_profiles.py`
cover profile loading, catalogue paging, selected instructions, note isolation,
team subagent proposals, denial and budget exhaustion with scripted models. An unused
profile library adds a fixed-size catalogue schema to each request. The native
model quality and total-token effect of profiles have not been measured, so
profiles remain an explicit choice.

The design rests on two ideas: instructions that are scoped and reusable, and a
restricted tool set for each subagent. Gear Fifth combines them with its own
staged-team and parent-approval contracts.
