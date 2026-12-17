# Action checks and approvals

Check the action, target and reason before you approve. You can review a
recorded decision in **Activity → Steps**. Older sessions may lack this
information.

## The labels

| Label | What it means for you |
| --- | --- |
| `safe` | The action looks read-only. Check what it can read. |
| `change` | The action may modify files or run project code. |
| `destructive` | The action could lose data or affect something Gear Fifth cannot restore. |
| `unknown` | Gear Fifth could not determine what the command or target does. Review it before proceeding. |

Some file changes, including deletions, can run under Auto when Gear Fifth
can restore the files. A saved copy cannot reverse external actions.
Review [what undo covers](UNDO.md#what-undo-covers).

## Ask, Auto and Sandbox

- **Ask** prompts for new changes and commands by default. Choose a one-time
  decision or a session grant where offered. Set `approval = "always"` to
  require a fresh decision each time.
- **Auto** runs commands on the host. Expect prompts for destructive actions,
  unrecognized programs, protected files and changes that could cause code to
  run later. A recognized build or test can run project code without a prompt.
- **Sandbox** runs permitted actions without interactive approval. Review the
  [platform restrictions and network settings](ISOLATION.md) before starting.

For example, if you want to review each dependency installation, use an
`ask` rule for that command. Activity stop points can pause a task but do
not grant permission.

## Command rules

To customize approvals in the app and TUI, add a table to
`~/.gearfifth/config.toml` and restart Gear Fifth. The default lists are empty.
These settings apply across workspaces. Only grant commands you trust in
every project, including the code and configuration those commands may load.

```toml
[command_rules]
allow = ["git status"]
ask = ["npm install"]
deny = ["git push"]
```

| Rule | Effect in this example |
| --- | --- |
| `deny` | Blocks `git push origin main`, including in `git status && git push origin main`. |
| `ask` | Requires fresh approval for `npm install lodash`, even under Auto. Sandbox refuses it because Sandbox never prompts. |
| `allow` | On default Ask, `git status` can run without a question. `git status --short` and `git status > log` still follow normal policy. |

Existing prohibitions apply first. Among matching rules, **deny wins over
ask, and ask wins over allow**. A trusted project's `.gearfifth/config.toml`
can add ask and deny entries. It cannot grant permissions or clear your
restrictions. The Activity panel's monitoring rules are separate.

Use literal words separated by single spaces. Quotes, wildcards, variables
and shell operators are invalid in the configuration. Ask and deny match
whole starting words of commands the parser recognizes, including commands
inside pipelines and supported wrappers. A bare program name also matches
a path ending in that name. Program names ignore case, arguments respect it.
An unresolved command can trigger a restriction conservatively. The parser
cannot see every operation inside a program, script or alias. Use OS
[isolation](ISOLATION.md) to limit what launched programs can actually do.

Allow requires the entire command text to match, in the foreground at the
workspace root, on the host with `approval = "remember"`. It cannot authorize
background jobs, override `approval = "always"`, or skip required checks for
destructive actions, unknown programs or protected files. Auto and Sandbox
keep their existing permissions, subject to ask and deny restrictions.

For an unattended run, use `gearfifth --deny-unapproved --mode build "Run the checks"`.
An action that would need an approval prompt is refused immediately. Already
permitted actions can still run. This flag applies to tool approvals only.

Expand a command in **Activity → Steps** to see a recorded rule decision.
The session journal records the permission source on command starts and
the reason on refusals. Older sessions without this information stay unlabeled.

## Strict checks off and on

In Ask and Auto, strict checks add a second confirmation for destructive
actions. Review the stated consequence. Enter alone declines the second
request in the terminal. Strict checks do not turn on prompts in Sandbox.

Use `gearfifth --strict` at startup, set `strict = true` in your user
configuration or toggle `/strict` between tasks. Check `/status` to see the
current setting. Resumed sessions retain their setting. A trusted project
can enable strict checks but cannot turn them off.

## Limits

Approval checks help prevent mistakes. Commands run with your host access
unless you choose [OS isolation](ISOLATION.md).

- A familiar command name does not guarantee a trustworthy executable.
  Scripts, dependencies, aliases, database statements and remote services
  can have effects that the prompt does not describe.
- Files and settings can change after review. Archive extraction and package
  installation can overwrite files or affect other environments.
- Review the working directory and active environment. Keep backups for
  important files, including ignored files and files outside the workspace.
- Decline unfamiliar actions if you cannot verify their effects. For an
  unattended run, consider `--deny-unapproved` and check which actions
  already have permission.
