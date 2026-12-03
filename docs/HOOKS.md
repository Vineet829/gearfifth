# Tool hooks

Gear Fifth can run trusted checks before a tool and optional notifications after it.
Hooks are disabled by default. Configure them in your user `config.toml`; project
configuration cannot enable programs. Hooks use Gear Fifth's existing command backend,
approval policy, cancellation and command deadlines, and run in the same sandbox as
commands when one is on.

```toml
[hooks.validate]
event = "before_tool"
command = "/absolute/path/to/python3"
args = ["/absolute/path/to/check.py"]
tools = ["write", "edit"]
required = true
timeout_ms = 5000
```

`event` defaults to `before_tool`. `tools` defaults to `["write", "edit", "shell",
"background"]`, the file tools and the tools that run the model's commands; reads, `lsp`,
MCP and browser calls and SDK tools are checked only when a hook names them, or names
`"*"`. A name in `tools` that is not a tool of the session stops Gear Fifth with the
closest tool name, since the hook would guard nothing; letter case counts. `required` defaults to true for `before_tool` and must be false for `after_tool`.
`timeout_ms` defaults to 5000, from 1 to 60000, and never more than
`[limits] max_command_timeout_ms`. At most 16 hooks; `/status` lists them in one line,
each with its event, its tools and whether it is required. `command` is an absolute path or a
program name, which is looked up only in the absolute folders on `PATH`; a relative
path such as `./check.sh`, and a path that starts with `~`, are refused. Arguments are
passed as written and resolve in the project folder, so `command = "/bin/sh"` with
`args = ["scripts/check.sh"]` runs the check script of the project you are in: that
script is the project's file.

The command receives UTF-8 JSON through `GEARFIFTH_HOOK_INPUT`: protocol `version: 1`,
event, workspace, call ID, tool, arguments, effects and targets. An input larger than
128,000 bytes, which Linux cannot pass in one environment variable, is written to a
private file named in `GEARFIFTH_HOOK_INPUT_FILE` (in the sandbox's temporary folder
when the hook runs in one), and `GEARFIFTH_HOOK_INPUT` then holds only
`{"version":1,"input_file":PATH,"input_bytes":N}`; the file is removed when the hook
ends. An input over 64 MiB refuses the action with its size, the limit and what to do.
A post-hook also receives result status, exit code, an 8 KiB output preview and a
truncation flag. Arguments are data, never interpolated into a shell command. The
ordinary [command environment](FRONTENDS.md#command-environment) applies, including
names added with `[shell] pass_env`, plus `GEARFIFTH_HOOK_INPUT` (and
`GEARFIFTH_HOOK_INPUT_FILE` for a large input) and the `GEARFIFTH_RUN` marker that every
command gets; model credentials are never passed. Hook input may itself contain
sensitive user or workspace text, so configure only programs you trust.

A required pre-hook failure prevents the original tool. Optional failures are
visible warnings. Post-hooks cannot veto or rewrite an outcome that already
happened; the tool result is recorded before post-hooks start. Programs may have
side effects of their own. A hook runs like a command: under Auto it runs on this
machine without a question, and on Sandbox it runs in the sandbox without a
question, and a hook that fails there says that it ran in the sandbox (with the
network on and writes only in this folder) and that on Ask or Auto hooks run on this
machine. The sandbox reads system programs, libraries and toolchains but not your
other files (see [command isolation](ISOLATION.md)), so a hook program kept elsewhere
in your home folder cannot start there. On Ask, each hook run is
a question that shows the hook's program and arguments. With the default
`approval = "remember"`, `s` allows that exact hook command until Gear Fifth exits,
whatever its input, while every project file it names (such as `scripts/check.sh`)
keeps its content; after such a file changes, the hook is asked about again. When Gear
Fifth cannot tell which files the command runs, `s` is not offered, as for commands,
and under `approval = "always"` it is never offered. Where no one can answer (`--json`
without `--auto` or `--sandbox`, or input that has ended), a required hook refuses the
tool it guards with a line that names the hook and says to run where you can answer, to
use `--auto`, or to set `required = false`.

In Plan, which refuses the model's edits and commands, a hook runs for the reads
it covers, after the same question as in Build; that question does not change the
session's mode, so everything else is judged as before. In TDD, where only the
registered test commands change files, every hook runs without write access to the
workspace: in the session's sandbox with read-only files, or, when commands run on this
machine, in this system's sandbox (macOS Seatbelt, Linux bubblewrap) with read-only
files, the network on and the sandbox's limits on what it may read. Its writes fail, and
a hook that fails there says so. On a system without such a sandbox, a required hook
refuses the tool it guards in TDD. A required hook that cannot run refuses the tool it
guards with a line that names the hook and says how to use the tool without it. A
failure names the exit status or signal when the program printed nothing.

Hook starts are synced to the session log before execution. An interrupted hook
is shown as an uncertain action on recovery and is never silently replayed.
Hooks do not recursively trigger other hooks. They run for every tool call of the
main agent, of its read-only subagents, of workflow steps and of SDK tools, from every
client. A team subagent's reads of its private copies run the hooks that cover reads,
for the original files: their input names the workspace and the original paths. A
subagent's edits reach the workspace only through integration, which runs the write
hooks. The file the TDD change check writes while it puts a file back is checked as
the file it stands for, and a file the user attaches to a message as a read. Hooks do
not run for a team subagent's edits of its copies, for internal memory, planning and
subagent coordination (`task`, `team`, `agents`, `skill`, notes), or for the TDD change
check, which reruns the registered test command after its first run went through
`shell`.

Validation: `tests/python/test_hooks.py` and `test_hook_integration.py` exercise
real child processes, required/optional failures, timeouts, cancellation, missing
or changed approvals, environment filtering and durable crash recovery.
`test_hook_integration.py::test_every_tool_execution_path_is_listed` fails when a new
tool-execution path is added without a hook test.
