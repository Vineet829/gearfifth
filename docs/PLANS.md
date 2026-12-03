# Durable task plans

The task plan is drawn in the conversation as a checklist as it changes, and the
desktop app's work panel has a Plan tab; clients read it with the line protocol's
`inspect` method (view `plan`). Reading it is local: it makes no model request and
does not append a session event. The board includes step status, stable
identifiers, dependencies, owner labels and optional evidence. `/details changes`
separately inspects recorded file changes.

`/plan`, like `/mode plan`, switches the agent into read-only Plan mode, and takes
nothing after it; Tab still cycles Plan, Build and TDD in the composer. (Before
Gear Fifth 0.3.1, `/plan` printed the board; typed with words after it, it now says
where the plan is shown.)

The model records the complete board with `update_plan`. Existing calls containing
only `text` and `status` continue to work. Additional fields are optional:

```json
{
  "steps": [
    {
      "id": "inspect",
      "text": "Read the routing rules",
      "status": "done",
      "owner": "researcher",
      "evidence": [{"call_id": "read-rules"}]
    },
    {
      "id": "update",
      "text": "Update the procedure",
      "status": "in_progress",
      "depends_on": ["inspect"]
    },
    {
      "id": "review",
      "text": "Review the updated procedure",
      "status": "pending",
      "depends_on": ["update"]
    }
  ]
}
```

Explicit IDs preserve identity when wording or order changes. Without IDs, Gear Fifth
reuses an unchanged step's previous ID where possible and otherwise generates
`step-N`. For dependencies across updates, supply explicit IDs. Sending an empty
list clears the board. Whole-board replacement permits changed requirements;
earlier boards remain in the session log.

Each new update returns a `version` alongside its acknowledgement. When revising a
board created in the current user task, pass that version as `if_version` with
`steps`. Gear Fifth checks the condition when it writes the journal event. If two
proposals use the same version, the first successful update wins. A clear also
issues a new version. An expired condition leaves the board intact, including
when the user starts another task. Old callers can still submit `steps` alone.
A later user task starts its own board with an unconditional update.

Duplicate IDs, unknown dependencies, dependency cycles and repeated dependencies
are rejected before the board changes. A step may enter `in_progress` or `done`
only when all its dependencies are `done` in that update. Independent steps may
be in progress together. These checks govern plan consistency; execution mode,
approvals and TDD independently govern actual tool use. Owner names are labels,
not subagent creation or delegated permissions.

## Evidence and limits

Step status and ownership are model-reported. A `done` label alone does not verify
completion. Evidence accepts exactly one of:

- `{"text": "Reviewed the procedure"}`: explicitly labelled **model-reported**.
- `{"call_id": "check-1"}`: references a real completed tool result on the active
  session timeline. Inspection supplies its event sequence, call ID, observed
  success/failure status and exit code when present. Failed outcomes remain failed.

Recorded results are historical observations, not proof that the task is correct
or that files have remained unchanged. Gear Fifth does not infer passing tests from an
evidence string. Unknown, incomplete or rewound tool calls cannot be cited. Text
claims remain optional, including for legacy completed steps.

A board has at most 30 steps and 32 KiB of normalized JSON in UTF-8. Step text is
limited to 200 characters; owner labels to 64; each step has at most four evidence
items with text claims of at most 400 characters. IDs use 1–32 letters, digits,
underscores or hyphens, beginning with a letter. Strings reject NUL. The aggregate
byte bound also applies when individual fields fit their character limits.

## Persistence and API

`plan_updated` is an existing version-1 session event. Current updates retain the
normalized board in that event; older `{text,status}` events still load. Resume
reconstructs the board without replaying tools. A fork reconstructs the board from
its selected completed-task prefix. Rewind removes updates and evidence sources
from the rewound task; the preceding board becomes current. Compaction shortens
model context while leaving the durable board intact.

`agent.plan_status()` returns an independent dictionary:

```text
{
  steps: [{id, text, status, depends_on, owner, evidence}],
  revision: latest active plan_updated event sequence, or null,
  task: originating user_message event sequence, or null,
  version: opaque string on boards written with conditional-update support,
  notice: explanation of model claims and historical observations
}
```

Each evidence entry is either `{kind: "model_reported", text}` or
`{kind: "observed", event_seq, call_id, status, exit_code?}`. Absent owners are
`null`; an absent board has `steps: []`. Reading or modifying the returned
dictionary cannot alter the live board. The board does not add itself to prompts
or make background model requests.

## Validation and request overhead

`tests/python/test_plans.py` checks legacy calls, stable IDs after reordering,
atomic rejection, dependency validation, truthful failed-tool evidence, aggregate
UTF-8 bounds, local commands, compaction, resume, fork and rewind. It uses scripted
model replies and a real local command result; no native model was called.

The base `update_plan` definition is 721 bytes of canonical JSON. While the current
task has a versioned board, the optional condition brings this to 848 bytes.
A new success receipt includes 33 bytes for its version. Older journal receipts
replay their original text. Inspection makes zero model calls.
