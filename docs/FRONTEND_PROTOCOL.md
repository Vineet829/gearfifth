# Local frontend backend

Gear Fifth's terminal, desktop and editor interfaces use the same `open_runtime`
factory, Agent, ToolRegistry, durable sessions, trusted user extensions and
execution policy. `gearfifth-server` (or `python -m gearfifth.server`) exposes that
runtime over its child process's standard input/output. It listens on no network
port. The frontend launches the backend with the intended user's environment;
provider credentials stay in the backend and are never configuration fields in
this protocol.

The current transport requires POSIX pipes. Windows users run the Python backend
inside WSL; on native Windows, `gearfifth-server` stops at startup with a message
that names WSL. The server does not install models or language servers.

## Messages

Send one UTF-8 JSON object followed by a newline. Each request has exactly these
fields, with a unique nonnegative integer ID no larger than JavaScript's safe
integer maximum:

```json
{"id":1,"method":"open","params":{"workspace":"/absolute/project","mode":"plan"}}
{"id":2,"method":"send","params":{"text":"Explain the project"}}
```

Responses are `{ "id": 1, "result": ... }` or
`{ "id": 1, "error": { "code": "...", "message": "...", ... } }`.
The `send` response arrives after the task finishes and contains the existing
Gear Fifth task report, including its stop reason and usage completeness. A successful
transport response does not imply a completed task: inspect `report.stop`.

Every status result, from `open`, `mode` and `status`, includes
`protocol_version: 1`. Clients check it in the `open` result: the desktop app
and the VS Code extension refuse a backend that reports another version and ask
the user to update the Python installation and the client together.

While a request is pending, notifications carry `{ "event": event }`, where
`event` is the existing durable event envelope or a transient event kind. Saved
session logs remain canonical. Never interpret event text, tool output, or model
content as a frontend command or an approval.

A live `model_request_started` notification identifies the main model request by
its one-based `number` within the task and its Unix timestamp `requested_ms`.
New `assistant_message` and `error` records can include an `activity` object
with that number, `requested_ms`, `ended_ms` and `state`. Optional
`first_text_ms` and `retries` describe visible text and retry notices. A retry
has `at_ms` and the available `attempt` and `of` counters. A request ending
without its own reply or error record can appear in `turn_ended.activity.model_requests`.

While a subagent works, `helper_tool_progress` identifies each queued or
started child tool by `parent_call_id`, `call_id`, `tool`, `phase` and the
Unix timestamp `at_ms`. A file operation can include its `path`.
Read-only subagent observations use the event `helper_tool_finished` (its name
since Gear Fifth 0.3.0), with `parent_call_id`, the normalized child `call`, and its
full `result`. The optional `activity` object records `queued_ms` and `ended_ms`.
It includes `started_ms` when the tool entered execution and can include
`cancelled: true` when the subagent was stopped. The existing `helper_activity`
notices identify a parent and either a child tool or a numbered request in preparation.
The parent’s `helper_finished.activity.request_preparations_ms` retains those
preparation times in request order. Optional `model_output` and `refers_to` on
`helper_tool_finished` describe the shorter text
shown inside that subagent; optional
`instruction_sources` identifies loaded guidance. These are inspection records,
not parent tool completions. They do not enter parent history, restore parent
read authority, or request a frontend action. JSONL exports retain them. Older
Gear Fifth builds that do not recognize this event require an update to open such logs.

Approval notifications contain `{ "approval": request }`. This retains the
existing prepared action, fingerprint, offered scopes and policy revision. Both
`request.id` and `request.request_id` identify the approval. Display its action to
the user; return their explicit choice:

```json
{"id":3,"method":"approve","params":{"request_id":"approval-...","response":{"decision":"approve","scope":"once"}}}
```

Each approval notification includes `display`. The `display.overview` field contains the
overview lines (`Tool: … · Effects: …`, `Directory: …` when it is not the workspace,
the file targets), each with control characters escaped and shortened past 240
characters as the terminal shortens it; `display.summary` is the exact action with
control and invisible formatting characters, a lone carriage return included, shown
as escapes (`\x0d`, `\x1b`, `\u{202e}`); `display.notice` is `Control characters
are shown as escapes in this exact action.` when the summary needed escapes,
otherwise `null`; `display.notes` holds up to four notes, one escaped line each;
`display.reason` is the escaped reason. Clients show these strings, in the order
notice, overview, summary, then the notes, and not `action.summary`, `notes` or
`reason`.

A request also carries `classification`, the verdict of the
[destructive-action checks](CLASSIFIER.md) (`label`, `reason`, `part`, `effect`),
when the action was checked. With strict checks on, the first question of a pair has
`strict: true`; after it is approved, the server sends a second, separate
request with `confirm: true` whose `reason` and only note state the
consequence. The label's line is among the notes, so a client that ignores these
fields still shows it and still asks twice. A request for an action that cannot
be undone or could not be checked offers only the `once` scope.

When a question stops being open (answered, withdrawn by Stop or a correction, or
refused when the connection closes) the server sends the event
`{"type": "approval_closed", "request_id": ...}`. It also covers questions that
leave no `approval_resolved` on the session's stream, such as a team subagent's,
which the subagent's own log records. Clients hide the question when either event
names it, and a question closed this way is never shown again.

Prepared team actions may include `bindings.profiles`, mapping subagent names to
the selected profile's name, scope, source path and SHA-256. This metadata is part
of the approval fingerprint. The summary identifies these selections; clients
must preserve the backend action and never drop or rewrite a binding. Ordinary
actions omit this optional field and keep their existing fingerprints.

The terminal shows tool, effects, directory and a bounded file-scope overview.
While approval is pending, `d` pages through the complete prepared action as
escaped JSON, including arguments beyond an edit's shortened diff preview,
execution context and custom subagent bindings. `r` starts the review again. A
page of ASCII rows uses the terminal's width and the rows that keep the
question in view; after a resize, the next page follows the new size. Each page
says whether more remains.
Review keys never approve or mutate an action; y/s/n retain their offered scopes
and Esc/Stop remains available. The desktop app and VS Code retain their existing full
action-details controls. This display does not enter model context.

Use `decision: "deny"` to refuse; `approve` and `deny` are the only decisions. A
`deny` refuses that question only: its `scope` may be `once` or `session` and
changes nothing. An `approve` with `scope: "session"` is accepted only when offered
by that exact request. An answer for an unknown, expired or already answered
question is refused with `approval_rejected`. A malformed answer to a question that
is still open (a missing or unknown field, another decision, an unoffered scope) is
refused with `invalid_arguments`, `question_open: true` and the question's
`request_id`, and the message ends `The question is still open; answer it again.`;
the question stays open, and a client shows it again. Expired, repeated, unknown or
changed approvals cannot authorize a tool.

## Methods

| Method | Parameters | Result |
| --- | --- | --- |
| `open` | `workspace`; optional settings below | Status with `protocol_version`, `session_id`, workspace, mode, public provider/model identity, approval, enforcement, `strict` (whether strict checks ask twice before what cannot be undone), limits, warnings and integration status |
| `send` | `text` | Existing task report after completion; in docs mode it adds `docs_sources` |
| `steer` | `text` (up to 8 KiB); optional `subagent` (`worker` is still read) | `{accepted,seq,state:"queued"}` and, for a team, `team` and the recipients in `subagents`; correct the active task or one subagent |
| `approve` | `request_id`, `response` | `{accepted:true}` after resolving the exact pending approval |
| `acknowledge` | `uncertain`: call IDs from the `open` reply's `uncertain` list | `{acknowledged, uncertain}`; records that the client has shown the user these unknown outcomes |
| `cancel` | none | `{cancelled:boolean}`; active work stops through shared cancellation |
| `mode` | `mode`: plan, build or tdd (docs mode is turned on with `docs`; see [Docs mode](#docs-mode)) | Updated status; existing workflow and lease restrictions apply |
| `status` | none | Status and `busy`; no model request |
| `history` | optional `limit` (1–100), `max_bytes` (512–262144) | `{items:[{seq,role,text,...}],truncated,total_visible,through_seq}` in chronological order. `through_seq` is the last journal sequence covered by the snapshot, including hidden or truncated rows. |
| `inspect` | `view`: plan, changes, teams, artifacts or details; Details alone accepts `event_seq`, `offset`, or `before_seq` | `{view,data}`; bounded local work evidence, available during a task, with no model request |
| `artifact` | `path`; optional `offset` (UTF-8 bytes), `sha256` | Local file page with path, size, revision, kind, text, starting line and next offset |
| `git_changes` | optional `path` (relative to the workspace) | The working tree's changes as git reports them; see [Working tree](#working-tree) |
| `jobs` | `action`: `list`, `output` (`id`, `stream`: stdout or stderr; optional `offset` in bytes) or `stop` (`id`) | The folder's background commands, available during a task; see [Background commands](#background-commands) |
| `timelines` | `action` and the fields for that action | Checkpoints, parallel agents and comparisons in the open session's timeline family |
| `activity` | `open` (boolean); optional `task` (an earlier task's number) | The session's activity record as packets; see [Activity](#activity) |
| `control` | `action`, `session` and the fields for that action | `{ok,words}`: the running task held, stepped, resumed or sent a note, or a background job stopped; see [Task control](#task-control) |
| `command` | `text`: one local slash command | `{text,continue,truncated}` from the terminal's existing local command parser |
| `docs` | `action`: `preview`, `build`, `on` or `off` | Docs mode turned on and off, as `/docs` does, and its first minute as fields; see [Docs mode](#docs-mode) |
| `models` | optional `watch` (boolean) | `{menu,stopped}`: the `/model` list as data, with `model_menu` events while it fills; see [Model list](#model-list) |
| `compact` | optional `focus` | Existing compaction result; may call a model |
| `undo`, `rewind` | none | Existing recovery result; undo retains Build-mode, isolation and stale-file checks |
| `memory` | `action` and action-specific fields below | Existing memory result |
| `team` | `action` and action-specific fields below | Existing team result |
| `close` | none | `{closed:true}` after cancellation and resource cleanup |

The `open` reply's `uncertain` lists the actions that started and never finished
(`call_id`, `summary`, ...): their outcome is unknown and they are not run again.
`resume_notices` holds the lines to show for them and for `partial_tail_saved_to`,
exactly as the terminal prints them (`protocol.resume_notices`): `Action outcome
unknown; not run again: SUMMARY` (with the call's `call_id`) and `The last line of
the session log was incomplete or damaged; loaded the session up to it and saved its
bytes to PATH`. A client shows them after the saved history, where they are in view,
and only then sends `acknowledge` with those call IDs; until a client does, or the
terminal prints them, every resume lists them again. `acknowledge` is available at any
time.

The `open` reply's `notices` holds lines that only inform, such as what the project gives
the model; a client shows them as written, with the warnings but without a warning label.

Ask mode, of Gear Fifth 0.3.0 and earlier, is part of Plan now. `ask` as the `mode` of
`open` or of `mode`, a session saved in Ask mode and `mode = "ask"` in a configuration
file select Plan, and that reply's `notices` then holds `The old read-only Ask mode is now part of Plan.`
once; later replies do not repeat it.

Docs mode is turned on and off with the `docs` method only. `docs` as the `mode` of
`open` or of `mode`, a session saved in docs mode and `mode = "docs"` in a
configuration file leave the session in its usual mode (a saved one in the mode it
came from), and that reply's `notices` holds `Docs mode is now turned on and off with
/docs.` once.

In the `history` reply, the last item of a task that stopped before it finished (stopped
by the user or a closed window, or left when Gear Fifth stopped, which the next start
records) has `stopped`: the line to show after it, `Stopped before the task finished`.

`command` exposes all existing local controls, including `/help`, `/status`,
`/plan`, `/artifacts`, `/details`, `/jobs`, `/memory`, `/mcp`, `/team`, `/mode`,
`/strict`, `/review`, `/compact`, `/undo` and `/quit`. A command that went in Gear
Fifth 0.3.1 (`/rewind`, `/normal`, `/lsp`, `/hooks`, `/browser`, `/skills`, `/context`,
`/logs`, `/artifact`, `/report`, `/changes`) answers with one line that says where its
job is now.
Frontends route a user's slash command here, rather than sending it as model
input. `continue:false` means the frontend should close the session. Command
errors retain the terminal's human-readable rendering. Output is capped at
256 KiB and reports truncation. `/details` shows what the last task did (its
result, commands and checks, changed files, model calls and usage) and lists its
steps by event number, short. `/details N [BYTE_OFFSET]` pages one step's saved
output, with its action and any sandbox note; `/details before N` lists up to 20
older recorded parent and subagent tool outputs, with event numbers, scope, status,
byte count and capture truncation; `/details changes` shows the recorded file
changes; `/details logs` and `/details context` show saved command output and what
fills the context. Inspection remains available after
resume and after a new task. It includes historical journal evidence, not just
observations currently retained in model context.

VS Code exposes the same records in Work → Details, including Open
output, Next page and Older controls. The Details `inspect` catalogue returns
`records` and `next_before`; pass that cursor as `before_seq` for the next older
catalogue. An `event_seq` selects recorded output and an optional `offset` starts
at a UTF-8 byte boundary. The response returns `record`, `text`, `offset` and
`next_offset`. Output pages contain at most 16 KiB of raw UTF-8. Catalogue and page
responses identify the session. Metadata labels are bounded; truncated labels
end with an ellipsis. `capture_truncated` describes the original tool capture,
independently of page boundaries. A subagent's `model_bytes`/`refers_to` describe
its shortened context; the page always shows the full *recorded* output.

For a failed result the first page can include `failure_excerpt`. It contains
up to three nonempty lines of redacted, display-safe output, each capped at
120 characters. It is separate from the paged `text` and does not affect byte
offsets. Activity clients request it only for an expanded failure.

Next-page and older-record requests keep the last accepted evidence and cursor
until a replacement arrives. A failed request shows an error alongside that
evidence, so the same navigation can be retried. Refresh, a different record,
view changes and disconnects still clear the corresponding navigation state.

Details scans use the same single read-only reader as file inspection.
Status, approval and Stop routes remain available while a scan runs. Another
inspection can return `busy` until that reader finishes, even if its original
caller cancelled. Closing the connection cancels inspection waiters without
waiting for detached reads; a closed runtime rejects late results. Embedding
clients should use `inspect_async` for this behavior; `Runtime.inspect` remains
synchronous.

Details inspection reads journal entries already loaded by the session. It does
not reread workspace files, call providers or tools, replay subagent observations,
change model context, or grant parent edit authority. The read-only `inspect`
route remains available during active work. An open output page stays stable
until the user opens another record, changes view, refreshes or disconnects;
background events do not replace it.

Optional [tool workflows](WORKFLOWS.md) reuse ordinary tool and approval events.
A nested `tool_call_requested` includes `workflow: {call_id, step}` identifying its
outer call and authored step. Each action has its own unique call ID, exact
approval, result and applicable checkpoint. Stop and task corrections interrupt
subsequent steps. The model receives the selected outer result; recent nested
outputs remain available through `/details` and durable JSONL export. Frontends
do not execute a workflow themselves or approve a batch on behalf of its steps.

`open` additionally accepts `provider`, `model`, `endpoint`, `api_key_env` (a
variable name, never its value), `effort`, `approval`, `subagents`, `trust_project`
and `sandbox` (`off`, `read-only`, `workspace`); `read-only` and `workspace` open in
Sandbox. `helpers`, the name of `subagents` in Gear Fifth 0.3.0, is still read,
and the reply's `notices` say once: `helpers is now subagents.` `sandbox_network` is
no longer needed: it is accepted, and the reply's `notices` say once `Sandbox has
the network on; --sandbox-network is no longer needed.` Extension
configuration is read only through the shared trusted configuration loader. A
`session_id` resumes saved state; `fork:true` creates a conversation fork, with
optional positive task number `after`. Resuming recovers the saved workspace,
takes the approval and isolation of the last switch between Ask, Auto and
Sandbox (or of the start), never less strict than the session or the
configuration, applies the stricter saved/current limits, and checks credential
scope before constructing a provider. A session that ran in the sandbox opens in
Sandbox after its sandbox's self-check; when that fails for a session that
switched into the sandbox during the session, it opens on Ask with the setting
from before, and `warnings` says why. A fork never asks less often or isolates
less than its session does when it is forked. When the session opens on Auto,
new or resumed, the `open` reply's `warnings` end with the Auto line the terminal
prints, and on Sandbox its `notices` end with the Sandbox line, so that a
client says so before the first task; later `status` replies carry `approval`
and `enforcement` only. A client shows the mode next to the agent's mode:
`enforcement.kind` `os` is Sandbox, whatever `approval` says; otherwise `auto` is
Auto, and `remember` and `always` are Ask. The `command` method answers `/ask`,
`/auto` and `/sandbox` with their line in `text`. See
[Ask, Auto and Sandbox](ISOLATION.md#ask-auto-and-sandbox). The workspace must
be an existing folder. A workspace that is the home folder, `/` or a folder that
contains the home folder opens with a warning in `warnings`, because reads inside
the workspace run without approval. Startup settings,
provider configuration, sandbox availability and the TDD lease are checked before
creating a new log or publishing a fork. Configured tool hooks retain their own
approved actions and durable events when later tool calls trigger them.

Structured `memory` actions are `status`,
`recall {query?,view?,source_ids?,offset?,cursor?}`, `auto {enabled}`,
`clear`, `list {query?}`, `show {id}`, `add {text}`, `set {id,revision,text}` and
`forget {id,revision}`. Mutations preserve shared revision and user-ownership
checks. Structured `team` actions are `status {id?}`, `enable {enabled}` and
`integrate {id}`. `/memory` and `/team` are also available through `command`.

Both structured and slash-command `undo`/`rewind` honor Stop. Undo stops between
individual atomic file operations and records any restored prefix; retrying
continues from the remaining files. Rewind checks cancellation before beginning
and finishes an already journaled history change atomically. The selected-model
status omits `effort` when none is configured.

Memory recall is local inspection and does not call a model. `query` defaults to
`""`, `view` to `"evidence"`, and `offset` to `0`. Evidence can be searched by query
or paged exactly with one `source_ids` entry and the returned `next_offset`.
Offsets are UTF-8 byte offsets. Set `view:"catalogue"` to browse source metadata
and exact previews; add one source ID to browse its headings and byte spans.
Follow `next_cursor` by passing it as `cursor` with the same catalogue scope.
Catalogue cursors are not evidence byte offsets; nonzero `offset` is invalid for
catalogues, and `cursor` is invalid for evidence. The shared memory core validates
IDs, parameter types, cursor scope and UTF-8 boundaries. Both views enforce the
same current read permissions and configured packet/source bounds.

The existing command interface exposes `/memory browse` for the source catalogue,
`/memory browse <source-id>` for its sections, and
`/memory browse [source-id] <next_cursor>` for the next page. A cursor alone pages
the source catalogue. `/memory recall <query>` continues to search evidence.

## Model list

`models` gives a client the list the full-screen terminal's `/model` shows, from
the same collector (`model_setup.ModelMenu`): every configured server, every
hosted service with a key, and every model server running on this computer that
is not set up yet, asked side by side. It makes no model request. While it
fills, each change arrives as a transient event with the whole list:

```json
{"id":12,"method":"models","params":{"watch":true}}
{"event":{"type":"model_menu","menu":{"current":"vllm/coder-30b","groups":[...],"pinned":[...],"roles":[...],"filling":true}}}
```

`menu` holds:

- `current`: the reference of the model in use; `in_use_name` names it in words.
- `groups`, one per source in the terminal's order: `name` (what `NAME/MODEL`
  uses), `heading` (the terminal's group line), `kind` (`configured`,
  `connected`, `found` for a server running here that is not set up yet,
  `stopped` for Ollama installed here and not running, whose downloaded models
  are listed, or `session`), `label` (the server's kind, such as `Ollama`), `address` (a
  local server's address, else empty), `state` (`asking`, `listed`, `failed`,
  `loading` while the server loads its model, `unlisted` when it gives no list,
  `empty` when a running server has no models, `stopped` when the rows are
  Ollama's downloaded models while it does not run), `tone` and `line` (the
  terminal's status line for that source, or empty), and `rows`. Each row has
  `reference` (what `/model` takes), `model`, `details` (the terminal's short
  words, such as `32K context`, `loaded, 48% on the CPU`, `chat only`, `in
  use`), `context_window`, `memory` (`loaded`, `loading`, `loaded, N% on the
  CPU` or empty), `loaded`, `loading`, `cpu_share`, `chat_only`, `not_running`
  (a model Ollama downloaded while it does not run; choosing it with `/model
  NAME` starts `ollama serve` first, which Gear Fifth never stops) and `in_use`.
- `status`: the terminal's status lines as `{tone, text, source}`; `source` is
  empty for the line that says this computer is being searched.
- `pinned`: at most two `{text, command}` lines that say how to see more
  models, such as `Ollama is installed but not running. Start it with: ollama
  serve`, with the command alone in `command` (empty for a line that sums up
  several).
- `roles`: the configured model roles as `{role, model, effort, where}`, where
  `where` is the server and address the role's requests go to (`SERVER at URL`)
  or why they cannot go anywhere, and `roles_heading`; choosing a model ends
  them for the session.
- `searching` (this computer is still being searched) and `filling` (some
  rows may still come).

Without `watch`, the reply comes once every source answered or gave up
(`LIST_SECONDS` each). With `watch: true` the list stays open, looks again every
two seconds for the runtimes named in `pinned` and adds one that starts
answering, until `cancel`, `close`, or a request that uses the session (such as
`send`, `mode` or `command`) closes it; the reply is then the last list with
`stopped: true`. To switch, send `command` with `/model REFERENCE`: it closes
the list first, and a model of a server that is not set up yet is reached for
this session as the terminal reaches it. `models` during a task answers `busy`.

## Timelines

Use `{"action":"graph"}` with the `timelines` method to read the current
session, checkpoint nodes and branch heads. Each node has an `id` and a
`parent`. Each head names its `session`, latest `node` and starting checkpoint
`base`. The head's `name` is its stable name such as `Main` or `Timeline 2`.
`title` holds the first task on a branch when available. Use `display_name`
for labels, or `name` when reading an older response. Send the current
session ID as `source_session` with later actions so
that a delayed click cannot act on a different session.

| Action | Additional fields | Result |
| --- | --- | --- |
| `save` | Optional `label` | Saved checkpoint ID |
| `fork` | `checkpoint` | New parked branch ID |
| `start`, `run` | `checkpoint` for a new branch or `branch` for an existing fork, plus `task` | Branch ID and launch status |
| `open` | `branch`, optional `activate` | Prepared workspace. With `activate: true` the foreground switches and the reply includes normal open status. Other running branches stay under the same server. |
| `steps`, `step_checkpoint` | `checkpoint` for steps, or `result_seq` and optional `task_seq` for a step in the active session | Steps since the parent checkpoint, or the saved points before and after the step |
| `compare` | `before`, `after`, optional `path` | Changed paths and statuses, or a bounded patch and preview notice for one path |
| `control` | `branch`, `command`, `task_seq`, `instance` | State after a hold, single step, resume or stop |
| `review` | `branch` | Current approval for a task owned by this server. Answer using the same request ID, token, task number and runtime instance with the decision and scope. |

A `timelines_changed` event names the open session when an agent this server
started needs attention or finishes. A fresh graph also picks up live controls
for branches running in other Gear Fifth processes. A comparison refers to
the two checkpoint IDs originally selected, including when a branch advances.

## Activity

`activity` with `open: true` follows the steps of the session's latest task, or of the
earlier task `task` (0 is the oldest). The record is the terminal's Activity panel's: the
same model, made from the journal at the first request and fed each of the session's
events after it. The reply is the first packet; later ones come without an `id`, as
`{"activity": packet}`, at most one in 250 ms and only when something changed. Every
packet has `session`, `view`, which grows with each `activity` request, and `count`, the
record's length; a frontend drops a packet whose `view` is not its own. The other fields
come when they changed: `rows`, `[[index, row], …]` in ascending order, where a row
replaces what was at its index and rows at or past `count` are gone; `task`, `{number,
seq, title, started_ms, ended_ms, steps}` or null; `earlier`, the tasks before the latest as
`{number, title, duration_ms, steps, outcome, files, added, removed}`, oldest first; and
`now`, null for an earlier task. When viewing an earlier task, `latest` carries the latest
task in the same format as `task` so its folded heading can stay up to date.
Each task can also include `followups`, a list of `[row_index, title]` pairs for
user instructions sent during the run. Each index points to the corresponding
guidance row in the task's full record. The client can split Steps at those
indices without changing task identities or control requests. If the list
exceeds its 64 KiB allowance, it retains the newest previews.
A `reset: true` packet replaces the record when a new task or session starts. A packet holds at most 400 rows
and 512 KiB, the newest first; older rows follow, 50 ms apart.

Each row includes `in_steps`, which indicates whether the default Steps list
shows it. Both frontends group a background launch with its job when both are
present. Everything and search include the whole record.

For a tool step, `detail` can include the permission source recorded at
`tool_started`. A missing or unrecognized `permission_source` is left unlabeled.
The current permission mode does not determine the label for an older step.

On command steps, `detail` can also include the optional `working_directory`
from `tool_started`. It is relative to the workspace and omitted at the root.
Completed commands and exited jobs can carry `test_counts` with the integer
fields `passed`, `failed` and `skipped`. A TDD change check records the test
process's `test_exit_code` separately because a failing test can confirm a
successful check. The activity model validates these values before producing
the three detail lines. Missing counts do not imply zero tests.

A row has `key` (its identity through request, execution, result and replay), `at` (ms
since the task started), `kind` (`think`, `read`, `edit`, `run` or `you`) and `text`; the
rest only when it is not empty: `ended` (ms, when its phases say how it ended), `right` (its outcome in a
word), `mark` (`failed`, `passed`, `refused`, `retry` or `stopped`), `running`, `detail`
(sentences), `phases` (`[label, ms]`), `seq` and `result` (journal numbers; `result` is
what `inspect` `details` shows), `calls` (tool call IDs), `tool`, `target`, `command` (on
one line, at most 240 characters), `parent` (the call of the subagent's task), `job` and
`launch` (a background process and the saved result of its launch). Text is redacted and
escaped. `now` has `level`, `headline`, `lines`, `since_ms`, `mark`, `hold`
(`{state, by, words, next, since_ms, seq}` or null), `holding` (a hold waits for the
running step), `can_control`, `usual` (`{low_ms, high_ms, runs}` or null), `you`, `eye`,
`still_open`, `plan` (`{done, total, current}` or null), `time` (`{model, steps, you,
rest}` in ms or null), `rules` (`{id, kind, subject, value, words, on}`), and
`told` while a watch notice is visible. The server sends a replacement `now`
without `told` when the notice expires. `holding` and `can_control` are exact in
every packet. The remaining snapshot is made again at once when the level
can have changed and otherwise no sooner than 20 times what it took. `open: false` ends
the packets and returns `{session, view}`; the record goes on, so nothing is lost when it
opens again. A frontend that sends it once after `open` has a record from the session's
start. A record that fails never reaches the task: it is dropped, the frontend gets one
packet (or reply) `{session, view, failed: true}`, and the next request makes it again
from the journal, once. A request that waits while the session closes or another one is
opened ends with `session_closed`. Without an `activity` request none of this exists.

## Task control

`control` acts on the running task as the terminal's panel does, with the same checks:
the reply is `{"ok": boolean, "words": "…"}`, and a refusal in words, such as `This task is
no longer running`, `A question is open: answer it first` or `That hold has already
ended`, is a normal reply. Wrong fields are an error. Each request names the `session`
its frontend shows. `hold`, `step` and `resume` take `task_seq` (`task.seq`); `step` also
the `hold_seq` that was shown (`now.hold.seq`), and so does `resume` of a held task;
without it, `resume` takes back a hold that waits for the running step, and is refused
once the task is held. `note` takes `task_seq`, `text` (at
most 4,000 characters) and optional `about` (at most 400), the step it is about: the
agent reads it before its next step. `stop_job` takes the `job` and `call` of a background
process's row and stops it only when this session launched it with that call.
`stop_task` requires `task_seq` and `confirmed: true` and requests cancellation of that foreground task
only if it still belongs to the displayed session. The panel asks for confirmation
and defaults to keeping the task running.

While Activity shows the current task, `control` also accepts `section` with a
`page` of `chapters`, `rules` or `history`. A successful read returns
`{ok, page, data}`. The Rules page can include a step `key` to request actions
for that step. If the step is gone, `data.step_missing` is true and the options
apply to the whole task. Clear the stored key before using those options.
`rule_option` takes the zero-based `option` and the step key for a step-specific
action. The runtime resolves its command or file in the current task and
refuses writes that name a stale key. The optional `option_groups` labels follow
the same order as `options`, including the fence presets. Each `rule_meta` entry
pairs a group and a watch flag with the corresponding row in `rules`.
For a limit, `rule_meta` also includes `usage` when measured.
During a pause, `held_rule` identifies the rule that caused it, if any.

The Rules section's `builder` lists supported conditions, field labels, default
and maximum whole-number thresholds, and available actions. To save one, send
`custom_rule` with `condition` (a listed key), `effect` (`hold` or `tell`), and
only the applicable `target` and `amount` strings. Targets are single lines
of up to 256 characters. Paths are relative to the workspace. Time is entered
in minutes, context as a percentage. A command is match text. The runtime
validates the combination before changing any rules.
For example, `{"action":"custom_rule","session":"…","condition":"consecutive_fails","effect":"hold","target":"pytest -q","amount":"2"}`
pauses after the second consecutive failure of the named command. The
optional `hint` explains when the runtime’s automatic stop takes precedence.

`toggle_rule` changes a saved rule’s enabled state. `remove_rule` deletes a
saved rule and `unwatch` ends a notification watch. All three take a `rule` ID.
`export_task` takes the current `task_seq`.
Earlier tasks open through `activity` and are read-only.

For both earlier and current tasks, the `prompt` section takes the `key` of
the task start or a user instruction in the open record. It returns
`{ok, page, data: {key, text}}` with the complete display text on demand.
Keys from other tasks and non-prompt events are rejected.

## Working tree

`git_changes` lists what `git status` reports inside the workspace, so a client
can show the whole repository's changes beside the session's own (`inspect`
`changes`). It makes no model request, changes nothing and is available during a
task, sharing the single read-only reader of file inspection (another inspection
answers `busy` until it ends).

```json
{"id":14,"method":"git_changes","params":{}}
```

Outside a git repository (or without git) the reply is `{"repository": false,
"files": []}`. Inside one it holds `repository: true`, `branch` (null when
`detached`; `commit` is the first 12 characters of the commit), `files`,
`staged` and `unstaged` (rows in each area), `total_files`, `truncated` and
`notice`. Each row has:

- `path`, relative to the workspace (only files inside it are listed);
- `area`: `staged` (HEAD to the index) or `unstaged` (the index to the file on
  disk); a file changed in both has a row in each, staged rows first;
- `letter` (`A`, `M`, `D`, `T` for a type change, `U` for a merge conflict) and
  `status` (`added`, `modified`, `deleted`, `type_changed`, `unmerged`, or
  `untracked` for a new file git does not track, with letter `A`);
- `kind`: `text`, or a summary without contents: `binary`, `large` (over 64 KiB
  or 4,000 lines combined), `protected` (refused by the read rules, with their
  message), `link`, `submodule` or `unavailable`; `message` says why;
- `added` and `removed` line counts (null without text), and `diff`, `truncated`
  and `omitted`.

Diffs are made by Python from the blobs git stores and the bytes on disk, with
the bounds of change previews: at most 8 KiB each and 64 KiB together; a text
row past the combined bound has `omitted: true`, its counts and no diff, and
`path` asks for that file's rows alone. At most 200 rows are listed
(`total_files` counts them all).

Every path passes the protected-path and read rules of the read tool before any
of its bytes are read, and again before the reply is returned. Git runs
read-only, with one time bound of 10 seconds for all its commands (`git_timeout`
past it) and bounded output: no optional locks (the index is never rewritten),
no file-system monitor, every clean, smudge and process filter turned off, no
external diff or text conversion, no lazy fetch and `protocol.allow=never`, so
nothing reaches the network and no other program runs. `GIT_*` variables of the
environment are not passed on. Nothing is staged, committed or applied.

## Background commands

`jobs` reads the folder's [background commands](BACKGROUND_JOBS.md), of every session,
from the store behind `/jobs`, without holding the session: one reading at a time, away
from the event loop, so it answers during a task and never `busy` for another reading.
`list` returns `{jobs,truncated,unreadable}`, newest first. Each job has `id`, `call_id`,
`command` (its first 512 characters), `state` (`starting`, `running`, `exited`, `failed`,
`cancelled`, `timed_out`, `unknown`), `active`, `supervisor`, `stop_requested`,
`exit_code`, `error`, `log_id`, `timeout_ms`, `created_ms`, `started_ms` and `ended_ms`
(Unix timestamps, null until they are known). Past 256 KiB of JSON the oldest that ended
are left out (`truncated`); a record that cannot be read, or lacks a field, is counted
in `unreadable`.
`output` returns `{job,output}`, the page that `/jobs ID STREAM OFFSET` prints: at most
4 KiB of JSON with `text`, `offset`, `next_offset` (null at the end), `stored_bytes`,
`observed_bytes`, `capture_complete` and `utf8_lossy`. Reading a running command's last
page again from its `offset` gives what it printed since; a page with a `next_offset` no
longer changes. The values that Gear Fifth keeps out of its records are `<redacted>` in
every reply: a page splits neither such a value nor a UTF-8 character, and what may
still become one at the end of a running command's output comes when that page is read
again. `stop` does what `/jobs stop ID` does, with its checks and words, and returns
`{job}`: how it ended, or still active with `stop_requested` or an `error`.

## Docs mode

[Docs mode](DOCS_MODE.md) is turned on and off as `/docs` does in the terminal, with
`docs` between tasks. It needs the folder's index; `docs` makes it, as the terminal's
first minute does:

- `{"action":"preview"}` reads the folder's file names and sizes and no document,
  saves nothing, and returns what the terminal shows before its one question:
  `indexed: false`, `folder`, `intro` (two sentences), `experimental`,
  `documents`, `bytes`, `size`, `kinds` (`[{kind, count}]`), `found_line`,
  `left_out` (at most 20 `{file, reason}`), `left_out_count`, `left_out_line`,
  `search` (`keywords`; the terminal also offers search by meaning) and
  `search_line`, `index_folder`, `estimate`, `question` (`Make a private index in
  ~/.gearfifth/docs (about 77 KB)?`) and `choices` (`[{answer, key, label}]`,
  empty when there is nothing to read). For a folder with an index it returns
  `indexed: true`, `documents`, `passages` and `line`.
- `{"action":"build"}` makes the index on this computer, sending `{"type":
  "docs_progress", "done", "total", "current"}` events while it reads, then
  switches the session to docs mode and returns the status with `documents`,
  `passages`, `seconds`, `line` (`Read 2 documents · 9 passages in 0.2 s · you
  can ask now`) and `left_out_line`. `cancel` stops it and keeps nothing
  (`cancelled`). No model is asked; search by meaning is added from the terminal
  (`/docs meaning`).
- `{"action":"on"}` switches to docs mode when the folder has its index, else
  answers `docs_index_missing`; `{"action":"off"}` leaves docs mode for the mode the
  session was in before it (and changes nothing when docs mode is off). Each returns
  the status.

In docs mode the `send` report adds `docs_sources`, the sources the terminal
prints under the answer: `cited` (`[{n, file, location}]`, only passages that
were sent), `unknown` (numbers the answer cites that name no passage sent),
`passages` and `size` (what was sent), `searched` (the queries) and `lines` (the
terminal's own lines as `{text, role}`).

## Concurrency, bounds and cleanup

A connection opens one session and serializes state-changing operations.
`approve`, `acknowledge`, `cancel`, `status`, `history`, `inspect`, `artifact`, `git_changes`, `jobs`, `activity`, `control` and `steer` remain available during a task;
`models` runs between tasks and does not hold the session.
`send`, `command`, `mode`, memory/team mutations and recovery requests return
`busy` when another operation owns the session. `open` can be retried after a
failed attempt, but a successfully opened connection cannot open another session.

Requests are at most 1 MiB; outbound packets are at most 20 MiB. There are at most
32 pending requests and 100,000 unique request IDs per connection. Invalid JSON,
duplicate IDs, unknown envelope fields, incomplete framing and excessive request
sizes produce an error with `id:null` and close the connection. Ordinary method
errors retain the request ID. Stalled output drains time out after five seconds
and initiate cleanup. Every task's own existing limits still apply.

History includes only user/assistant plaintext and tool completion summaries,
excluding saved configuration, approval/environment records, reasoning blocks
and raw tool output. It caps each text at 16 KiB and the whole reply at the
requested byte bound. Explicit truncation means older or longer content is
omitted; saved logs are not rewritten.

`inspect` supports five local views: `plan`, `changes`, `teams`, `artifacts`
and `details`, which is described above. `artifacts` lists recorded file paths and
their current availability, plus the configured browser output folder when
enabled. `total_files_at_least:true` means a bounded browser scan or catalogue
omitted entries; `total_files` is then a lower bound. `artifact` pages one file
using the same shared reader and read policy. See [artifact previews](ARTIFACTS.md) for exact bounds,
revision checks and terminal commands. `plan` returns the durable task board with
dependencies, owners and explicitly labelled evidence; see [task plans](PLANS.md).
`teams` returns existing team summaries and proposal status: each team lists its
subagents in `subagents` (named `workers` before Gear Fifth 0.3.1), and each proposed
change names its subagents in `subagents`. A subagent's summary may include
`depends_on`, a list of predecessor subagent names. A subagent with state `blocked`
also includes `blocked_by` and an `error` describing why it could not start. Clients
must accept older summaries without these optional fields. These are inspection
fields; inspecting a blocked subagent neither starts it nor
integrates its proposals. `changes`
returns up to 50 files, newest recorded checkpoint per path, compared with current
workspace bytes. Its states are `changed`, `restored`, `diverged`, `unknown` and
`unavailable`. A conversation rewind does not undo a file change. An unknown tool
outcome is never labelled successful merely because the current bytes can be read.

File previews enforce current read permissions, protected paths and no-symlink
workspace access before reading either the current file or its saved checkpoint.
Each read is bounded by both the configured limit and 256 KiB. Text diffs accept
at most 64 KiB per input and 4,000 combined lines; each diff is at most 8 KiB and
combined diff content at most 64 KiB. Complete JSON inspection data is capped at
256 KiB, with truncation reported. Binary, oversized, missing or damaged evidence
is identified explicitly. These previews describe observed Gear Fifth file actions;
they are not a complete repository diff or a record of every command side effect.
Inspection never performs an undo, changes a plan, integrates a proposal or
adds data to the model's context.

Team `changes` entries also include `preview_state`, `diff`, `truncated` and
optional `message`. These compare current workspace contents with staged bytes,
using the same read policy, file limits and combined diff bounds. Older clients
can ignore them. New clients accept entries without them and disable graphical
integration until a usable preview is available. **Apply proposal** invokes the
existing `/team integrate ID` command; the backend rechecks its actual baseline
and approvals independently of the preview.

File and team inspection captures bounded session metadata on the event loop,
then reads detached snapshots in one background reader per runtime. It does not
block status, cancellation or approval decisions. Another file/team inspection
returns `busy` until that reader finishes; cancelling its caller does not start
additional readers. `/details changes` shares this path and can be cancelled. Current
read policy is checked again before returning file contents. Closing the runtime
discards late results and does not wait for a stalled filesystem read; the
read-only daemon cannot keep the backend process alive. Embedders should use
`await runtime.inspect_async(view)` for responsive applications; the synchronous
`runtime.inspect(view)` remains available for callers managing their own waits.

EOF, `close`, SIGINT and SIGTERM cancel work and close integrations, the shared
executor and the session lock. Pending approvals are refused. LSP processes are
reaped before their query returns; managed background jobs retain the same
explicit lifecycle as in the terminal. Interrupted or unknown tool outcomes stay
in the durable log and are not automatically replayed on resume.

## Verification

Check your client against the server version you will run. Test approval,
cancellation and reconnect behavior in a temporary workspace before using
it with a real project. See [known limits](KNOWN_LIMITS.md).
