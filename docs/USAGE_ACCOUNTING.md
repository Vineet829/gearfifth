# Model usage accounting

Gear Fifth includes observed token usage from startup attempts that it retries, along
with the final attempt. The same accounting applies to main replies, subagents,
automatic compaction and manual compaction. It does not change which errors are
retried, the retry cap, tool behavior or model-facing instructions.

For example, when an attempt reports 999 input tokens and then fails with an
overload, and the retry succeeds with 100 input tokens, the task records
**1,099 observed input tokens**. The conversation still uses the last reply's
100 input tokens plus its output; the failed attempt does not inflate context
size or trigger compaction. Resume preserves this distinction.

## Saved usage for one workspace

Run `gearfifth sessions --usage 2026-11` to see this folder's observed input and
output tokens for a UTC calendar month. A date such as `2026-11-26` selects one
UTC day. Use `all` for all saved time, `--workspace PATH` to choose the folder,
or `--json` for the counters. Each finished task counts on the date its final
usage was recorded. Manual compaction, including a failed attempt, counts on
its own completion date. Startup retries, subagents and automatic compactions
are already included in the task's aggregate. Shared history counts in the
original saved session and a fork contributes its own new work.

An unavailable token count is `null` in JSON. `partial_records` counts aggregates
with a missing field, a partial provider attempt or unknown legacy coverage.
The report identifies unreadable matching logs and incomplete final lines across
the workspace. It covers finalized records in saved sessions with an identifiable
workspace. A running task, a deleted session or work lost before the final journal
write can be absent.

## What the fields mean

- `input_tokens` includes cached input. Cache read/write fields are subsets and
  must not be added to input again. Output is reported separately.
- A native `Usage` stream event is the latest cumulative snapshot of the current
  attempt. Later snapshots replace earlier ones rather than being summed.
- `RetryUsage` carries the latest observed counts from earlier attempts, summed
  once, with their accounting coverage. This provider event is not model context.
- Aggregate `Usage.coverage.attempts` counts observed provider invocations.
  `incomplete_attempts` counts failed/stopped attempts and completed attempts
  without both input and output counts. Failure snapshots may precede final token
  consumption, so these counts are conservatively partial even if both fields
  were present. `/details` makes that limitation visible.
- An absent token field remains unknown. An unmetered attempt still contributes
  to coverage. Combining known and unknown attempts retains observed tokens and
  cannot produce a claim of complete usage.
- `model_calls` remains the logical turn budget. Provider startup retries are
  additional attempts within those calls. `/details` shows both counts.

Task totals are stored in `TurnEnded.usage`, read-only subagent totals in
`HelperFinished.usage`,
and compaction totals in the existing compaction events. `AssistantMessage.usage`
continues to describe the final native reply, for context reconstruction. Do not
sum assistant-message usage alone to calculate a task's total: it omits retries,
subagents and compaction. Automatic compaction is already included in its task;
manual compaction is separate and should be counted once outside task totals.

Old records without `coverage` still load, but their coverage is unknown. Combining
legacy observations with new aggregates does not invent coverage for the old data.
Counts saturate at integer limits instead of wrapping.

## Cancellation and limits

Retry observations survive a later HTTP error, retry exhaustion, cancellation
during backoff, and cancellation while awaiting the reply. At most two already-ready
usage events are drained on stop: the retry aggregate and the current snapshot.
An always-ready provider cannot delay cancellation with unlimited usage events.
Nothing after visible reply content is retried.

When a stop or the task's time limit comes after a request was sent again, the
journal holds a warning that says which attempts were sent. Examples: "Stopped while
waiting to send the model request again after HTTP 429: 1 of 3 attempts was sent, and
attempt 2 was not sent". And "Stopped during attempt 2 of 3 of the model request, sent
again after HTTP 429: 2 attempts were sent, and the last one was under way (no reply had
arrived)". When the provider does not answer the stop in time to say more, the warning
says that whether the next attempt was sent is not known.

These are observed provider counts, not a billing reconciliation. A cancelled
invocation may not have reached the server. Hidden provider-side retries and
unreported work are not measurable here. Hard process termination or a failed
session write may lose in-flight observations. A controlled efficiency comparison
needs the provider's own records as well, and no efficiency ratio can be stated
when usage is unknown.

## Python subagent dispatch

File teams reserve logical requests before asynchronously recording their state
and, for a shared provider, waiting for its dispatch lock. A named profile is
checked again immediately before entering the underlying provider stream. This
prevents a queued request from starting after its plugin is disabled.

An internal dispatch marker distinguishes a reservation from an entered provider
stream. A known refusal or cancellation before dispatch returns that reservation
to the parent and the custom subagent's allowance. It contributes no model call or
native-usage observation. The subagent's `model_usage` record has `attempted: false`
and the guard/cancellation error. Independent subagents can use the released slot;
pending subagents are not marked exhausted while active reservations can return.

After dispatch, provider errors and missing usage remain attempted calls with
incomplete coverage. A provider reporting a refusal after starting cannot erase
that attempt or its metered events. Stopping an in-flight request still preserves
available partial usage. If a process or persistence operation fails before its
reservation can be reconciled, the durable outstanding reservation remains
unknown; resume does not assume it was free or retry its original work.

Read-only subagents now use the same trusted dispatch marker after selecting their
configured role provider. A Stop or plugin revocation during awaited activity
delivery cannot start another subagent request. A refusal before dispatch adds no
call or usage observation; an entered provider still counts if it fails or returns
no usage. `helper_finished.requests` and the parent report retain that distinction.
When role attribution is enabled, an undispatched `model_usage` event also carries
`attempted: false`. Subagent tool journals and output shortening add no model calls.

The same boundary now guards main replies, reviews and both forms of compaction.
All built-in dispatch locks are acquired before checking Stop and profile
activation; repeated references to one lock acquire it only once. Cancellation
during steering, reservation persistence or a lock wait cannot start a later
request. Custom provider adapters retain their hooks, and entering one counts as
an attempted call even if it subsequently refuses execution.

Manual compaction owns the session's busy state until completion or failure, so
another task, compaction or mode change cannot race its history replacement.
Failed initialization also releases the busy state and cancellation watchers,
allowing a later retry. Failed or stopped compaction preserves existing history
and any usage from requests that actually started.

## Context and compaction

Gear Fifth shortens repeated tool results and repeated command lines in the model's
context while keeping raw results in the session log; tools still run on each
call (see [repeated tool observations](OUTPUT_SHORTENING.md)). The base prompt
and tool descriptions are kept small, tool outputs are bounded, and Anthropic
requests include prompt-cache hints for eligible prefixes.

Between tasks, compaction can keep the newest task when its self-contained
contents fit within a quarter of the conversation. During a task, Gear Fifth
first tries to summarize the preceding history while keeping the active task.
If the retained material alone would use as much space as the original, it
includes the active task in the summary. References to older results expand
before their originals leave the conversation. Resume reconstructs the same
context from the journal.

Summarized tasks also retain what you typed, in order, with newer corrections
taking precedence. Each request has a 2,000-byte UTF-8 allowance. Longer entries
keep their opening and their latest text with a marker where the middle was
omitted. A correction sent while the agent was working gets priority at the
end of that entry, including when the task spans multiple summaries. The
numbered entries and omission notices share 12,000 bytes. When they exceed that
budget, Gear Fifth keeps the first request and the most recent requests that fit.
Attachment contents stay outside this copy. Raw requests remain in the session
log. After compaction, `/details context` uses an estimate until the next model
reply reports usage.

If the provider rejects the summary request for size before it starts answering,
Gear Fifth can retry once with excerpts of large tool results and the final
answer. Each excerpt keeps the beginning and end and marks the omitted byte
count. The retry keeps tool calls paired with their results, including their
error status. Skill text, folder-instruction results and earlier outputs needed
to interpret a visible reference stay intact. The session log retains the
original results.

Before applying an automatic summary, Gear Fifth measures the rebuilt
conversation in serialized UTF-8 bytes, including retained user requests and
any results that need expanding. It keeps the original conversation when the
replacement would take the same space or more and records the attempt's usage.
After a failed automatic summary, new input can trigger another attempt once
the conversation has grown, even if the provider has yet to report a new token
count.
An explicit `/compact [focus]` can still keep a longer summary you requested.

Automatic compaction defaults to `compact_for = "window"` in `[limits]`, which
checks the last reported context size against 80% of a known window at task
start. Between tool rounds, Gear Fifth estimates the next input and reserves
the full output limit the adapter will send. When the adapter leaves the reply
limit to the server, Gear Fifth reserves a quarter of the window, up to 8,192
tokens. If the reply limit alone fills the known window, Gear Fifth sends the
task request directly and lets the server answer or report the limit.

After a metered reply, Gear Fifth records the provider, model and byte sizes
of the system prompt, tool definitions and conversation covered by that
reply. When new tools become available or more history is included, it adds
the growth to the previous native count when estimating the next request.
The estimate also works after a session is reopened. The usage report keeps
the provider's original measurement.

To also consider earlier compaction based on expected token savings, set:

```toml
[limits]
compact_for = "tokens"
```

`compact_for = "cost"` instead requires all three fields in `[limits.prices]`:
`cache_read`, `cache_write` and `output`. Supply ratios relative to one uncached
input token priced at `1.0`, using your model's rates. Values must be finite,
from 0 to 1000, and are rounded to 0.001. These are explicit assumptions saved
with the session; Gear Fifth does not fetch live prices. The cache-write ratio is the
full write rate, not an extra surcharge.

Early compaction uses the observed model replies per task after at least three
finished tasks and a context of at least 64,000 tokens. It requires positive
estimated savings of at least three times the summary cost. This is a forecast:
summary length, cache reuse, future task length and retained information can
differ from the assumptions. The summary request itself consumes tokens. The
default window setting keeps this forecast disabled.

## Tests

Offline tests in `tests/python/test_providers.py`, `test_core.py`,
`test_helper_dispatch.py` and `test_worker_dispatch.py` cover cumulative
snapshots, retry costs kept through later errors, unknown and legacy coverage,
cancellation with ready usage events, and dispatch reservations. They use local
fixtures, consume no model quota and do not establish token savings.
