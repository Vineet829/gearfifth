# Repeated tool results

Gear Fifth can shorten repeated file reads, directory listings and search
results in the model's conversation. This happens automatically. Asking for
a fresh listing still runs the tool under your current permissions.

The session log retains the recorded results. Shortening does not extend
[command recording limits](COMMAND_LOGS.md). Treat session logs and exports
as sensitive because they can contain your files and command output.

## Subagent observations

Each read-only subagent has its own history. The parent receives the
subagent's answer. The subagent's tool results can still appear in session
exports. A subagent reading a file does not grant the parent permission to
edit it. See [subagent usage](AGENT_PROFILES.md#context-cost-and-verification).
