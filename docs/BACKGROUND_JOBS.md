# Background commands

In Build mode, ask Gear Fifth to start a command in the background. The approval shows
that it continues after the task or terminal closes. Starting returns a job ID;
it does not establish that the command succeeded.

Inside Gear Fifth:

```text
/jobs
/jobs job-XXXXXXXXXXXX
/jobs job-XXXXXXXXXXXX stderr
/jobs job-XXXXXXXXXXXX stdout 8192
/jobs stop job-XXXXXXXXXXXX
/jobs forget job-XXXXXXXXXXXX
```

Outside a session, from the project directory:

```sh
gearfifth jobs
gearfifth jobs job-XXXXXXXXXXXX
gearfifth jobs job-XXXXXXXXXXXX --stream stderr --offset 0
gearfifth jobs job-XXXXXXXXXXXX --stop
gearfifth --json jobs job-XXXXXXXXXXXX
```

Inspection and user cancellation need no provider connection or model request.
They work across sessions in the same canonical project, under the same local
user's private Gear Fifth storage. A nested or different workspace has its own jobs.
`/jobs forget` removes a finished record; its saved command log has separate
`/details logs` retention. Active records cannot be forgotten or automatically evicted.

## Behavior and limits

- Four active jobs and 32 retained records per project. Starting a new job evicts
  the oldest inactive record when necessary. Job output uses the shared command
  log quota: 32 captures, at most 8 MiB per stream. A full active log store refuses
  the new job before execution. There is no unbounded output spool. A job's folder
  appears with its record in one step and is removed in one step, so a listing in
  another session never sees one half made or half removed; what a Gear Fifth
  stopped midway leaves is removed by the next start.
- The approved working directory, environment allowlist, command timeout and
  execution backend apply unchanged. Background does not extend the configured
  command deadline or enable network access. Seatbelt's exact wrapper, the job's own
  temporary folder and the sandbox's scratch lease are handed to the supervisor; no
  weaker fallback. The job's temporary folder is removed when the job ends.
- A separate Unix session owns the supervisor. Ordinary terminal disconnection,
  completed model turns, Ctrl-C on a later foreground task and `/quit` leave
  accepted jobs running. Use `/jobs stop` to cancel. A stop works also when the
  job's output can no longer be saved, for example on a full disk; the log then
  says what it could not keep. Stopping is a request; inspect
  again until `active=false` to confirm the supervisor finished cleanup.
- Standard input is closed. Interactive PTYs, service restart, reboot recovery,
  remote execution, detached model conversations and job scheduling are not provided.
- stdout and stderr remain separate. While running, the supervisor publishes
  consistent output prefixes about every 250 ms. Reads verify the published
  prefix's SHA-256 and never include unverified appended bytes. Cursor offsets are
  raw bytes; a snapshot's end is not proof that the command has finished.
- The model uses `background`, `jobs` and `job_stop`. Inspection is limited to
  4,096 serialized bytes or the lower configured output budget. Listing and
  cancellation schemas are listed whenever background commands are, so the tool
  list stays the same when the first job starts. The original streams
  stay on disk; they are not added to the conversation again and again.
- Plan only inspects jobs. Background start/stop tools require Build and
  normal exact-action approval. Human cancellation remains available in every
  mode. Previously approved jobs continue across mode changes. TDD takes an
  exclusive project lease for the entire turn; live background jobs hold shared
  leases, so neither can start while the other is executing. TDD's existing file
  hashes and red/green/full-suite rules continue to apply.

## Recovery boundaries

The launch handshake distinguishes a ready supervisor from an accepted command.
The supervisor must hold a live submission reservation, acquires its own job and
sandbox leases, and waits for explicit acceptance. Command/environment data travel
through a bounded private pipe. They are not serialized as a replayable job file.
Metadata retains a bounded command preview, originating call ID and action
fingerprint; the complete approved action is already in the session log.

The supervisor reads the request, at most 1 MiB, from a pipe that only it
inherits, takes its leases, records that it is ready and then waits, at most 10
seconds, for one byte that the start writes as its last step. Only then does it
record `running` and run the command. A start that is cancelled, gives up after
five seconds or is stopped before that byte leaves the job `failed`, with "did
not run" in its `error`; so does a supervisor that cannot prepare, for
example because all command log slots are active or the log store cannot be
written. A record still `starting` without a supervisor means the same. A job
reported as never started therefore never ran; after the start's byte, a failure
says that the command may have run.

Cancellation writes a private marker that the owning supervisor handles. A
stop answers how the job ended: `cancelled` (or `unknown` when it had already
ended by itself), or still active with an `error` that says why it was not
stopped (a process it could not stop, a process of the job that cannot be told
apart, or another Gear Fifth handling the job at that moment). It waits up to a
second for a supervisor to end the command; a supervisor that takes longer still
holds the request, and the answer is then `stop_requested` with the job active.
A request that a supervisor did not see before it went is carried out by the
next look. Two looks, in any number of Gear Fifths, never take each other
for a supervisor: a look tests the supervisor's leases with a shared lock, which
only a holder of the lease (a start, the supervisor, a removal) refuses.
Ordinary cancellation, timeout and shell completion terminate the command's Unix
process group and drain its readers using the existing executor.

If the supervisor is gone, for example killed, a look at the job finds the job's
processes by what the supervisor recorded as the command started: the command's
process ID with its start, which a later process with the same ID does not
share, the run's `GEARFIFTH_RUN` marker, and a descriptor that the job's
processes inherit at a recorded number, of a file in the job's folder, told apart
from the same file opened by name by its position. A process is the job's only
if it is that command, carries the marker or the descriptor, or is in the
command's process group while one of those is; nothing else is ever signalled. A
process whose state cannot be read for a moment, as while it starts a program, is
read again. The job then shows `supervisor: false` and, while its command runs,
`state: running` with the IDs in `processes`; stopping it stops those processes
and records `cancelled`, and a look after its time limit stops them and records
`timed_out`, with the time it did so (`ended_ms`) and how long after the limit.
When nothing of the job runs any more, the state is `unknown`, never success, and
its temporary folder is removed. Nothing of the job counts as gone while a process
still holds the descriptor's file with the lock that the command inherits: such a
process keeps the job active, with nothing removed, even when no rule above tells
it apart. Every route that removes a job's folders follows this rule: the end of
a command, a look, a session that ends or switches isolation (the sandbox folder
goes only once no process holds its lease, which a job's processes hold), and the
clean-up of folders that a stopped Gear Fifth left. One look waits at most a
quarter of a second for each process it cannot read yet, and half a second in all
for another Gear Fifth that handles a job, however many jobs it looks at. The
macOS check that a recorded process is from this start of the system uses
`kern.bootsessionuuid`, which setting the clock does not change.

In the Linux sandbox the job's processes end with its supervisor (bubblewrap's
`--die-with-parent` and a PID namespace of the job's own). A job whose supervisor
is gone is therefore never found running there: a look reports it `unknown`,
saying that the sandbox ended its command with its supervisor, that it is no
longer running and that its folder was removed; how far it got is unknown.
Processes that deliberately leave the job, machine failure and changes made by
other programs running as the same user remain outside this guarantee. An atomic
checkpoint can survive, but unpublished bytes may be lost. No command is
automatically relaunched from a saved record.

## Design and verification

The design keeps process lifetime, bounded output and explicit process handles
apart. A separate supervisor, durable project records, exact Seatbelt handoff,
cancellation markers and TDD exclusion build on that split. Gear Fifth refuses
new work at its active-job cap instead of ending a live job.

Job records live in `src/gearfifth/execution/jobs.py` and the detached supervisor
in `execution/supervisor.py`. Private-folder checks are in `execution/storage.py`
and sandbox scratch leases in `execution/sandbox.py`. The tool registry in
`src/gearfifth/tools/` prepares approvals and bounded model results, and `/jobs` is a
local command in `commands.py`. Tests cover quotas, private files, stale outcomes,
selective recall, sandbox continuity, cancellation, model-tool permissions and
CLI recovery. `scripts/jobs_cli.py`, part of `bash scripts/check.sh`, runs the
background contracts through the CLI with isolated home and project folders and
a deterministic local provider.
