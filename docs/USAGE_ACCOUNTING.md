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

Reported usage can include earlier attempts even after a cancellation or
error. Counts for an interrupted attempt may be incomplete.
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

Use `helper_finished.requests` and the parent usage report to review
subagent requests. A refusal or cancellation before a provider request
starts does not count as a model call. Where available, `attempted: false`
identifies this case in `model_usage`.

Once a request starts, it counts as an attempt even if it fails or stops.
Reported partial usage remains visible. Unreported usage stays unknown.
Do not assume an interrupted request was free or that resume will retry it.

Manual compaction occupies the session until it finishes. A failed or
cancelled compaction preserves the existing history and any reported usage.

## Context and compaction

Gear Fifth can [shorten repeated results](OUTPUT_SHORTENING.md) and summarize
long conversations to stay within a model's context window. The session log
retains the original messages and recorded tool results. A summary can omit
details. Restate important constraints or ask the agent to reopen the source.

Use `/details context` to inspect current usage. Estimates may differ from
provider counts, especially after resuming or compacting a session. Run
`/compact [focus]` to request a summary with an optional focus. A summary
request consumes tokens even if Gear Fifth keeps the original conversation.

The default `compact_for = "window"` in `[limits]` uses the model's context
window. To allow earlier summaries based on estimated token savings, set
the following in your configuration.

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

Estimated savings depend on future tasks, summary length and cache reuse.
Actual costs may differ. The default window setting leaves early compaction
based on savings off.
