# File teams

While a team is running, a normal task correction reaches the parent and active
subagents. `/to NAME MESSAGE` addresses one subagent, including one waiting
on dependencies. The Work panel shows delivery status. See [live corrections](STEERING.md)
for bounds, recovery and the distinction between delivery and model understanding.

A team is an optional group of Build-mode subagents that prepare changes in
private copies.
The parent workspace changes only after an explicit integration request. Subagents
cannot execute commands, use MCP/LSP servers, start background jobs, or load
project memory. Their proposals remain **unverified** until the parent runs the
appropriate checks.

VS Code exposes staged diffs in **Work → Teams**. Select a team and
use **Apply proposal** in idle Build mode. The control uses the same local
`/team integrate ID` command, approvals, stale-file preflight and checkpoints as
the terminal. It leaves the composer's draft intact. Reading the panel does not
apply anything or call a model. Changed baselines, conflicts or unavailable
previews disable the button; refresh after resolving them.

Previews compare current files with the proposed bytes, showing `ready`,
`applied`, `diverged` or `unavailable`. They respect read permissions, protected
paths and symlink restrictions, including a policy check after asynchronous I/O.
At most 50 proposals have file previews per snapshot, with 8 KiB per diff and
64 KiB combined. Omitted previews are labelled; `/team status ID` retains the
proposal metadata. A preview is not a test result.

Enable teams with `/team on`, or in the user's `~/.gearfifth/config.toml`:

```toml
[teams]
enabled = true
max_subagents = 3
max_requests = 8
```

`max_subagents` was `max_workers` in Gear Fifth 0.3.0. That name is still read,
and the session says once: `teams.max_workers is now teams.max_subagents.`

Project configuration cannot enable teams. `/team off` removes the model's team
tool. The setting persists in the current session. Plan and TDD do not allow
writable teams; TDD changes must continue through the normal test cycle.

When enabled, the model can call `team` with named tasks, prompts and exact file
lists. Each task gets its own session and directory containing those files and
relevant folder guidance. New files are supported when their parent directory
already exists in the parent workspace. A subagent can write only its declared
files; it cannot delete files or create arbitrary directories. Ordinary file
approvals and denied-tool rules still apply. Child approvals are serialized so
frontends never need two simultaneous answers.

When independent subagents have the same declared path in their write scopes, the
team approval shows up to three examples with the path and both subagent names.
You can decline an accidental overlap or approve intentional alternatives. A
dependency, including an indirect one, orders a handoff on a shared path.

Tasks may also declare `depends_on`, a list of other subagent names in the same
team. Omit it or use an empty list for independent work. The dependencies must
form an acyclic graph. A dependent subagent starts only after its predecessors
complete successfully. For example, a team tool task list can contain:

```json
[
  {
    "name": "schema",
    "prompt": "Prepare the record schema.",
    "files": ["src/schema.py"]
  },
  {
    "name": "parser",
    "prompt": "Implement the parser using the prepared schema.",
    "files": ["src/schema.py", "src/parser.py"],
    "depends_on": ["schema"]
  }
]
```

An optional `profile` selects a [custom subagent](AGENT_PROFILES.md)
with `kind = "team"`. Its instructions reach only that subagent; its tool list
and request cap narrow the ordinary team limits. Each task still supplies its
prompt and file scope. The selected definition is bound to the initial approval
and rechecked before a waiting subagent starts. Saved status includes `profile`
and `profile_source` provenance, without inserting the instructions into the
parent's model context. Ordinary tasks without profiles keep their existing behavior.

Set `require_output` to `true` on a task whose result is needed by its caller or
dependents. To complete successfully, its subagent must return a nonblank report
or change a declared file relative to the private copy it received. A report can
say that the subagent found nothing to change. A silent subagent that only reads
or passes along existing files fails this check and its dependents stay blocked.
The check uses the recorded result and starts no extra model turn.

Dependents receive direct-prerequisite summaries labeled **unverified**, bounded
to 4 KiB of UTF-8 context in total. Proposed file contents can come from all
completed ancestors, but only for the dependent's exact declared files. A
dependency does not expand file permissions. Handoff keeps the original parent
baseline and stays inside private subagent copies; it does not integrate anything
into the parent workspace.

A descendant's proposal supersedes its ancestor's proposal on the same path.
Divergent independent branches remain conflicts. A join whose declared files
have conflicting ancestor versions is blocked before making provider calls.
Reversions remain in the dependency history, while final content identical to
the parent baseline is omitted from the proposed changes.

An unsuccessful predecessor blocks its descendants without making provider calls.
Cancelling the whole team instead marks unstarted subagents `cancelled`. Independent
branches can continue after another branch fails, within the same shared request allowance. Status includes
each subagent's `depends_on`; blocked subagents also report `blocked_by` and an
`error` explaining the cause. The editor's **Work → Teams** view shows
these dependencies and reasons. Older saved teams without dependency fields keep
their existing independent-subagent behavior.

Inspect proposals with `/team status ID`, then use `/team integrate ID` to apply
them. Integration checks every file and guidance revision before the first write.
Conflicting subagent changes or changes made independently in the parent block
integration. Every accepted change goes through the parent's normal read,
prepared write, approval, hook and checkpoint paths. `/undo` restores the latest
integration task using the same checks as other Gear Fifth edits.

Factory-created subagent providers are owned by their subagent and closed on every
exit path. The fallback wrapper shares the parent provider and never closes it.
Incomplete provider cleanup is reported and prevents another team from starting
until cleanup finishes; a failed cleanup does not become a successful proposal.

Integration is not a filesystem transaction. If approval is rejected, cancellation
arrives, or a file changes during integration, earlier writes remain recorded and
the result reports a partial outcome. Inspect the applied paths before retrying.
An explicit retry recognizes files already at the proposed revision and avoids
writing them again. It does not overwrite unrelated changes.

The shared request allowance is bounded by both `teams.max_requests` and the
parent task's remaining turn budget. A model-initiated team reserves one request
for the parent's final response. Subagents never receive multiplied independent
allowances. Compaction calls use the same allowance. Provider retries retain
their native usage and incomplete-usage markers; they follow the existing
logical-call turn-limit semantics, rather than being counted as separate turns.

Profile activation is rechecked immediately before dispatch, including after
budget persistence or waiting for a shared provider connection. A reservation
that is provably never dispatched is returned to the shared and profile budgets.
Other waiting subagents can use it. The scheduler waits for active reservations to
settle before declaring pending subagents out of requests. A real provider failure
still counts, even if it reports no usage; interrupted or unrecorded dispatches
remain unknown. See [usage accounting](USAGE_ACCOUNTING.md#python-subagent-dispatch).

Team manifests and child logs are private session storage. The session journal
binds each manifest to its content hash, and the previous committed version is
retained across an interrupted save. On resume, status inspection never reruns a
subagent or a file write. Explicit integration can recover proposals from completed
subagents while identifying unfinished subagents. Reserved requests whose usage was
not recorded remain unknown. Forked sessions cannot reach the original session's
private team state.

The reusable interface is:

- `await agent.set_teams_enabled(enabled)`
- `await agent.run_team(tasks, cancel=None)`
- `agent.team_status(team_id=None)`
- `await agent.integrate_team(team_id, cancel=None)`

Frontends can provide `provider_factory` to construct independent subagent model
connections. Embedders providing only one provider get serialized access to that
provider; file work can still proceed concurrently. Use the cancellation event
and await the active operation before closing its session.

This capability has deterministic tests for isolation, permission changes,
approvals, budgets, usage, conflicts, recovery and undo. Those tests do not prove
that teams use fewer model tokens or produce better answers than a single agent;
that requires real-model, whole-task evaluation.
