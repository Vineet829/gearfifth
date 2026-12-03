# Model roles and optional review

By default every task uses the model you selected. To choose different models for
particular work, add roles to your user `~/.gearfifth/config.toml`:

```toml
[model_roles.planner]
model = "YOUR_PLANNING_MODEL"

[model_roles.editor]
model = "YOUR_EDITING_MODEL"

[model_roles.subagent]
model = "YOUR_SMALL_MODEL"
effort = "low"

[model_roles.team]
model = "YOUR_TEAM_MODEL"

[model_roles.reviewer]
model = "YOUR_REVIEW_MODEL"
```

A plain model ID is a model on the session's server, with its endpoint and key
variable. A `NAME/MODEL` reference selects a model on another server you
declared under `[providers.NAME]` (see [Connecting models](MODELS.md)), with
that server's declared endpoint, key variable and model settings. A role never
names an endpoint or a key variable itself. Unspecified roles use the default
model and effort; a role without `effort` uses `--effort`, else the effort
declared for its model. Model roles do not enable subagents or teams: those
retain their existing opt-in controls.

Plan uses `planner`, Build/TDD use `editor`, read-only subagents (the `task` tool)
use `subagent`, subagents in a team use `team`, and `/review` uses `reviewer`.
Gear Fifth 0.3.0 named the subagent roles `helper` and `worker`. Those names are
still read, and the session says once, for example
`model_roles.helper is now model_roles.subagent.` The
full-screen `/model` list shows the configured roles below the models, each with
the server and the address its requests go to, without a model call. `/status` and frontend
status show the main role's selected model. Project configuration cannot set
`model_roles`, even with `--trust-project`. Switching provider/endpoint clears
roles inherited from the old connection, including when resuming a session on a
different connection. Switching models in a session with `/model` also ends the
configured roles for that session, and resuming it keeps them off.

`gearfifth connect`, `/connect` or the first start may save a model on another
server than before. A role with a plain model ID would then send the earlier
server's model ID to the new server, so they name those roles and offer to
remove them (the first start asks `Remove them? [Y/n]`); Enter removes them.
Roles that name a declared server with `NAME/MODEL` stay. For roles written as
an inline table, the roles stay in place and one line names them.

There is no automatic routing or permission change. Adapters are created before
the session opens, without contacting their servers, and reused by role; team
subagents still receive separate adapters. A role whose model ID is close to a declared
server's name gets a warning that names where it goes; a role whose server is
down fails at its first request with the connection error.
Native usage from every role contributes to the existing task total, including
failed attempts. `model_usage` journal records identify role, model, effort and
known usage; unknown counts remain unknown. Team subagents' usage records stay in their
private child logs and totals also appear in the parent's team report. These are
observations, not a prediction of model price or quality.

## Review

Run `/review [focus]` in any client. For example:

```text
/review Check rounding errors and empty-input handling
```

Review is an optional model task, limited to eight requests or the smaller
configured task allowance, using the normal deadline and cancellation. It reads
and searches current files and is asked for concrete paths, locations, triggering
cases and evidence. It cannot edit, run commands, delegate, or change the plan.
The active mode and its permissions return afterward, including TDD. Required
hooks still apply: a hook that covers a read is asked about and runs, as in
Plan, and a hook that fails or is declined refuses the read it guards.

Review has the session's prior context and a bounded description of recent work.
It is not a statistically independent judge. Findings are model claims requiring
human or deterministic verification. Gear Fifth does not treat an empty review as
proof of correctness or automatically spend tokens on reviews after every task.
The review and its known usage remain in the saved conversation and in the
exported session; `/details` shows them until the next task in the same
process, and starts empty in a resumed session.
The report lists files actually read during that review separately from the
model's findings. Earlier context and a statement of confidence do not count as
recorded source reads.

Offline tests cover routing, shared usage, endpoint isolation, preflight failure,
cleanup, actual file reads, forbidden tools, hooks, cancellation and mode restore.
Default requests acquire no additional schemas or prompts. Review and routing
quality have not been established by native model comparisons here, and this
capability makes no token-saving claim.
