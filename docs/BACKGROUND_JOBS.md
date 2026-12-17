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

In **Activity → Steps**, open **Background commands** to see running
and completed commands. In the terminal, focus Steps and press `j`.
Select a job to see standard output or standard error, or request a stop.

- Accepted jobs can keep running after you close the app, exit the terminal
  or change modes. The original permissions, isolation and timeout still
  apply. They have no interactive input.
- Plan can inspect jobs. The agent needs Build mode to start or stop a
  background command. You can request a stop in any mode. Finish or stop
  active jobs before starting TDD work in the same project.
- A project can have four active jobs and 32 saved job records. Older
  inactive records may be removed. The [command log limits](COMMAND_LOGS.md)
  also apply, including 8 MiB per stream. A full active log store can block
  new jobs.
- Output offsets are bytes. The end of the available output does not mean
  the job is finished. Check its state and exit code.

## Recovery boundaries

| What you see | What to do |
| --- | --- |
| `stop_requested` or `active: true` | Check the job again. Wait for `active: false` before assuming it has stopped. |
| `failed` | Read the error. Check whether it says the command ran before retrying. |
| `unknown` or `supervisor: false` | Inspect the job, its output and the workspace. Do not assume success or start a duplicate. |
| `timed_out` or `cancelled` | Check for partial changes before starting over. |

You can request a stop even if log recording fails. If Gear Fifth cannot
confirm that a running process belongs to the job, it can leave the job
active and report an error. Check the system directly if you cannot
confirm that a command stopped.

A crash can leave output incomplete. A saved record never automatically
restarts a command. Background commands provide no scheduling, service
restart, remote execution or reboot recovery.
