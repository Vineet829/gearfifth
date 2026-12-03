# Corrections while a task is running

In the terminal, type a correction while Gear Fifth is working and press Enter. The
activity line previews the draft. Backspace edits it; Ctrl-U clears it. Bracketed
paste stays in the draft until Enter. Esc or Ctrl-C still stops the task. A line that starts with a command is not a correction; see [terminal keys](FRONTENDS.md#terminal-keys). An
unsent draft returns to the normal composer when the task ends. Approvals retain
their own input: keys typed for a correction cannot approve a tool.

VS Code changes Send to **Update task** while a model task is active.
The existing composer sends the correction. Mode changes and local slash commands
wait until the task finishes or is stopped. Failed submissions restore their
text, including when the task finished just before the update arrived.

The local JSONL API accepts `steer {text, subagent?}` during `send`. The response contains
`accepted`, a durable event `seq`, and `state: "queued"`; for a team, also `team` and
the recipients in `subagents`. No caller can supply a
sender name. This is a frontend control; it is never a model tool. A correction
does not authorize tools, change permissions, undo edits, or change the mode.

Corrections enter context before the next model request. When a request is waiting
for a shared provider or a request reservation, Gear Fifth rebuilds it with the
correction and spends the turn on the updated instructions. A reply based on older
instructions cannot run its remaining tool calls. Corrections also retire a
pending approval; previously approved actions are checked again before execution.
An operation already executing can finish and retains its actual outcome. Stopping
is still the control for cancelling active work. A general correction is also
delivered to the active team's pending and running subagents. A correction during
file staging returns control to the parent before subagents start with stale
instructions.

To address one subagent, type `/to NAME MESSAGE` in the running task's composer,
or pass `subagent` to the JSONL control (`subagent`, its name in Gear Fifth 0.3.0, is
still read). Find names in **Work → Teams** or `/team`.
Targeted text enters only the recipient's model context; the parent retains its
durable message and delivery status. Waiting subagents receive it before their
first request. Finished subagents cannot receive updates. A running team has a
combined allowance of 16 messages and 64 KiB, including broadcasts and targeted
messages; the same 8 KiB per-message limit applies. Messages cannot expand file
scopes, permissions, deadlines or request budgets.

The parent journal records acceptance before asynchronous publication, and each
subagent records a local user correction before adding it to working context.
**Work → Teams** distinguishes queued messages, messages added to context, and
undelivered messages. After interruption, a missing receipt is **unknown**, not
assumed delivered. Recovery never restarts a subagent or replays a message. These
mailboxes carry real user corrections; subagents cannot impersonate a user
or use them as a side channel to other subagents. Dependency handoffs remain the
separate, explicitly scoped path for predecessor results.

The journal records `user_steering {task,text,by:"user"}` and
`steering_applied {messages:[event_seq,...]}`. Applied means added to working
context, not proof that the model understood it. Recovery retains queued
corrections without replaying tools. Compaction preserves them with their user
task, and rewind removes that task and its corrections together. Plaintext
history, Markdown/JSONL export and optional session recall include corrections.

Each correction allows 8 KiB of UTF-8 text; a task accepts at most 16 corrections
and 64 KiB combined. The original deadline and request allowance remain in force.
With no corrections, the feature adds no prompt, schema, or model requests.

Offline tests cover the real terminal loop, paste and stop ownership, approvals,
stale tools, recovery, rewind, limits, the JSON control route, and desktop/editor
draft handling. These checks demonstrate delivery and enforcement, not native
model quality or token savings.
