# Bounded tool workflows

Gear Fifth can run a short, model-authored sequence of ordinary tools and JSON
calculations, returning only the selected results to the model. Each nested tool
still uses the same preparation, permissions, exact approval, hooks, file
checkpoints and execution path as a direct call. Terminal, desktop, VS Code and
ACP share this implementation.

This optional capability is **off by default**. The interpreter
supports the sequential tool calls and bounded calculations listed below.

## Enable

Add a separate table to **user** configuration, `~/.gearfifth/config.toml`, and reopen
the session:

```toml
[workflows]
enabled = true
max_calls = 32
```

`max_calls` permits 1–64 nested tool attempts per agent task, shared across all
workflows in that task. It resets for the next user task. Project configuration
cannot enable or configure workflows. `denied_tools = ["workflow"]` disables the
route; individual denials still apply to each nested tool. Existing model request
and task duration limits remain in force. Calculations make no model requests.

Workflows are available in Build, Plan and TDD, with the current mode's
ordinary tools. Plan cannot write or execute. TDD still requires an
observed failing test before implementation and full verification before
completion. A red test stops its workflow and returns the failure to the model;
implementation can follow in another request. Read-only subagents and `/review`
do not receive the workflow tool. An isolated team subagent retains its existing
file scope and parent policy.

## Format

Every step has a unique `id`: 1–32 letters, digits or underscores, starting with a
letter. A tool step supplies `tool`, `arguments` and optional `decode`, either
`text` (default) or `json`. Only currently offered ordinary tools are eligible.
Discover a deferred tool before using it in a workflow. Core controls such as
`task`, `team`, `tdd_cycle`, `skill` and another `workflow` cannot be nested.

Inside `arguments` and `output`, `{"$ref":"ID","path":"/field"}` copies a
previous step's value. Omit `path` to copy the whole value. These are typed JSON
values, not string interpolation. `{"$literal":VALUE}` escapes reserved keys.
Returned tool data is never reinterpreted as references or executable code.
Missing paths, forward references and ambiguous reference objects are errors.

Transforms take `id`, `op` and `source`, the ID of an earlier step:

| Operation | Other fields | Result |
| --- | --- | --- |
| `pick` | `path` | Selected JSON value |
| `filter` | `path`, scalar `equals` | Array items whose selected value equals the scalar; booleans remain distinct from numbers |
| `sum` | Optional `path` per array item | Sum of finite numbers; use integer cents for exact money arithmetic |
| `count` | None | Array length |
| `json` | None | Parse a text value as complete JSON, including text selected from an MCP result |

Paths use JSON pointers: `""` is the root, `/items/0/name` selects an array item,
`~1` escapes `/` and `~0` escapes `~`. Missing fields do not silently count as zero
or disappear during filtering. Duplicate JSON fields, nonfinite numbers, numeric
overflow and booleans in a sum are rejected. Floating point arithmetic uses
Python's floating point behavior; this is not an arbitrary-precision decimal API.

For example, with an explicitly supplied SDK tool `ledger__fetch` that returns a
JSON array containing `active` and `cents` fields:

```json
{
  "steps": [
    {"id":"rows","tool":"ledger__fetch","arguments":{},"decode":"json"},
    {"id":"active","op":"filter","source":"rows","path":"/active","equals":true},
    {"id":"count","op":"count","source":"active"},
    {"id":"total","op":"sum","source":"active","path":"/cents"}
  ],
  "output": {"count":{"$ref":"count"},"cents":{"$ref":"total"}}
}
```

`ledger__fetch` is an example integration, not a built-in Gear Fifth tool. The built-in
`read` result includes line annotations; do not try to parse that rendered text
as raw JSON. Use the documented format of the selected tool.

Success returns a JSON object containing `state`, `completed`, `calls` (step to
real call-ID mapping), and `value`. `completed` counts steps that produced a
usable value; a tool may have executed before parsing its result failed. Consult
its call ID for the actual outcome. Failures include the completed prefix, failed
step and explanation; a stopped result may contain text as well as JSON.

## Limits and recovery

- At most 16 steps per call; 64 KiB authored input and resolved tool arguments;
  24 JSON nesting levels; JSON pointers of at most 512 characters.
- At most 1 MiB of retained serialized intermediate values, including copies.
  This bounds serialized data, not the Python process's total resident memory.
  Reference expansion is budgeted before copying, including repeated references.
- The final result must fit `tool_output_max_bytes`, which must be at least
  2,048 for workflows. Oversized or truncated results stop the sequence and are
  never returned as successful aggregates. Nested tools retain their own limits.
- Stop, task deadline, user steering, denial, stale source, failed tool, failed
  hook, invalid calculation, or newly discovered folder guidance stops later
  steps. New guidance is returned in full using the existing instruction budget.
  Data-dependent argument errors are checked when their step is prepared.
- Completed actions stay completed. There is no transaction rollback or retry.
  `/undo` retains the ordinary file-tool checkpoints and stale-file checks.
  Arbitrary shell/SDK/MCP side effects are not automatically reversible, and a
  successfully started background job keeps its ordinary lifetime semantics.

Every nested request records a `workflow` link with the parent `call_id` and
authored `step`. Exact prepared arguments, approvals, starts, results and file
checkpoints remain in the session. `/details` shows recent bounded outputs;
`gearfifth export SESSION_ID --format jsonl` exports the durable evidence. A workflow
does not erase intermediate data from the local log; it keeps that data out of the
ordinary model conversation. Optional session memory may later recall eligible
file observations through its existing policy and budgets.

Resume reconstructs the selected outer result without replaying the nested
actions or inserting their unselected outputs into model context. Interrupted
outer calls remain uncertain. Nested call IDs remain reserved after resume so
subsequent actions cannot overwrite their provenance.
