# Recoverable command output

Gear Fifth saves stdout and stderr as original bytes outside the conversation. Large
command results still show a bounded beginning and end, followed by a log ID. The
model can use the `output` tool to find a literal string or read another page,
without executing the command again. This works with host and Seatbelt execution.

Inside a session:

```text
/details logs
/details logs cmd-XXXXXXXXXXXX stdout
/details logs cmd-XXXXXXXXXXXX stderr 8192
/details logs forget cmd-XXXXXXXXXXXX
```

Use the actual ID from `/details logs` or `/details`. (`/logs`, which did this before
Gear Fifth 0.3.1, now says in one line that it is part of `/details`.) The optional offset is a byte
position, not a line number; follow the next-page command printed by Gear Fifth.
These commands run locally and do not call a model. `/details N` shows the final
bounded tool result of a step of the latest task; `/details logs` can recover output
omitted there.

For an active [background command](BACKGROUND_JOBS.md), use `/jobs <id>` or the
model's `jobs` tool. Its supervisor publishes verified prefixes while the command
runs. The normal `/details logs` listing includes the capture once its recording lease is
released. Both foreground and background output share the same disk quota.

The model's `output` tool takes `id`, optional `stream` (`stdout` by default),
optional `query` (case-sensitive literal search), `offset`, and `max_matches`. It returns at most
4,096 serialized UTF-8 bytes, including metadata and escaping, or the session's
smaller output allowance. This is a byte bound, not a provider token count.
Results include the retained stream's SHA-256, byte counts, match position,
`next_offset`, `capture_complete`, and command termination. Search operates on the same verified byte snapshot as a plain read.
Only selected pages enter model context. Small successful captures do not add a
log hint to otherwise complete command results. The tool schema is listed whenever
shell commands are, so the tool list, and with it the cached start of every model
request, stays the same when the first log appears.

To compare several occurrences, pass a query and `max_matches` from 1 through 4.
For example, `{"id":"cmd-XXXXXXXXXXXX","query":"parcel=PG-044","max_matches":4}`
can return both the preview and the committed receipt. This mode returns a `matches`
array in source order. Each entry gives the original byte position of the literal
(`match_offset`), the excerpt's half-open byte range (`offset`, `end_offset`), its
`text`, and a `utf8_lossy` flag. Repeated or overlapping occurrences on one line
have separate positions. The tool shortens surrounding context first to fit the
byte allowance. If more hits remain, pass `next_match_offset` as the next `offset`
with the same query and stream. A null cursor means the retained snapshot has no
further hits. An empty array with `capture_complete=false` leaves uncaptured
output unknown. Without `max_matches`, the tool continues to return a single
`text` page and `next_offset` for ordinary byte paging.

## Retention and failures

- Files live under `~/.gearfifth/output/<canonical-workspace-hash>/<id>/` with private
  directory/file permissions. Different workspaces cannot recall one another's
  IDs. Moving a workspace changes its scope. Logs survive ordinary session resume
  and fork within that workspace.
- Keep at most **32 captures per workspace**, including active captures. Before
  a new capture, remove the oldest inactive captures as necessary. A reader holds
  a lease so its log cannot be pruned mid-read. Logs are project scoped and have
  a lifecycle separate from session deletion. `/details logs forget <id>` deletes one;
  earlier excerpts already saved in conversations remain.
- Each stream retains its first **8 MiB**, allowing at most **512 MiB of raw logs
  per workspace**, plus small metadata. Once full, it keeps draining the child
  without saving additional bytes. When `observed_bytes` exceeds `stored_bytes`,
  at least that difference was observed but not retained. Equal counts on an
  incomplete capture leave byte loss unknown. For example, a running command may
  have saved every byte seen so far while its stream is still open. A complete
  capture covers the entire stream. A search miss on an incomplete capture
  covers only the retained bytes. There is no global quota across all workspaces.
- Foreground logging failure does not prevent or repeat an approved command. Its result
  says when no recoverable log is available. Metadata is published atomically
  after capture, with flushed raw files. Integrity checks refuse altered content;
  symlinks, hard links and nonregular files are rejected. These checks cannot stop
  another process running as the same user from changing the store.
- Cancellation and timeout preserve output already read from the pipes. A dropped
  caller finalizes its capture when the surviving cleanup thread releases it;
  command termination stays `unknown` unless the caller recorded its outcome.
  `capture_complete=true` means all observed bytes reached EOF and were retained;
  it does **not** mean the command succeeded.
- Abrupt process or machine termination can leave an unpublished capture. It is
  omitted from `/details logs` and may be pruned later. So is a capture still being
  recorded, until its recording lease is released, and a damaged or half-made
  log folder: `/details logs` lists the others. This does not promise crash-proof
  recovery of every byte. Expired or damaged IDs produce an error and never rerun
  a command automatically.
- Raw bytes stay exact on disk. Text pages mark `utf8_lossy=true` if binary or
  malformed UTF-8 requires replacement characters. Normal Unicode pages can be
  reconstructed without splitting characters by following `next_offset`.

The parent process owns recording. Sandboxed children receive no extra file
permissions to reach the log store. Recalled output never substitutes for the
fresh failing test and full-suite verification required by TDD mode.

## Verification

`tests/python/test_execution.py` covers offloaded originals and selective
recall without re-execution, log bounds and incomplete captures, capacity limits
on active captures, private parent folders and damaged log metadata.
`scripts/output_cli.py` exercises host and Seatbelt execution through the actual
CLI, selective recall, resume, human log browsing, forgetting, unavailable
storage, and TDD evidence isolation.

These establish recovery contracts. They are not a head-to-head token-saving
benchmark or proof that every real model will choose an optimal search.

The store lives in `src/gearfifth/execution/logs.py`: `LogStore` handles scope,
retention, integrity checks, search and paging, and `Recording` handles raw
capture and atomic publication. Private-folder checks are in
`execution/storage.py`. The `output` tool is part of the tool registry in
`src/gearfifth/tools/`, and `/details logs` is a local command in `commands.py`; the store
does not depend on the terminal UI.
