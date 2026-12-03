# Gear Fifth in ACP editors

Gear Fifth exposes an optional local [Agent Client Protocol v1](https://agentclientprotocol.com/protocol/v1/overview)
adapter. It uses the same Python runtime, saved sessions, tools, policy, approvals
and model configuration as the terminal, desktop and Gear Fifth VS Code clients.
It does not start a web service or add a second agent loop.

Install Gear Fifth as the [README](../README.md#install) describes, then
configure your ACP editor to launch `gearfifth-acp`. An editor that is not
started from your shell may not find it on `PATH`; give it the absolute path,
which this command prints:

```sh
echo "$(uv tool dir --bin)/gearfifth-acp"
```

The equivalent isolated Python command is:

```sh
"$(uv tool dir)/gearfifth/bin/python" -I -m gearfifth.acp
```

In a clone set up for working on Gear Fifth, the same commands are
`/absolute/path/to/gearfifth/.venv/bin/gearfifth-acp` and
`/absolute/path/to/gearfifth/.venv/bin/python -I -m gearfifth.acp`.

The editor supplies the absolute workspace path in `session/new` or
`session/load`. Set your provider/model in Gear Fifth's normal user configuration.
The adapter does not start a model server, discover credentials, or implement
editor-managed login.

## Supported behavior

- New and resumed sessions, streamed replies, tool progress and bounded results.
- Warnings from opening a session, such as a home-folder workspace or an
  untrusted project configuration, arrive as agent message text that starts
  with `Gear Fifth warning:`, right after the `session/new` or `session/load`
  response. A session on Auto or on Sandbox gets its line there, before
  its first task, and both responses carry `_meta.gearfifth.approval` (`ask`,
  `auto` or `sandbox`) next to the modes. After the response, an
  `available_commands_update` offers `ask`, `auto` and `sandbox`, each with one
  line that says what it does; a prompt of `/ask`, `/auto` or `/sandbox`
  switches and answers with its line. A resumed session's actions whose outcome is unknown arrive the
  same way, as `Gear Fifth warning: Action outcome unknown; not run again:
  SUMMARY`, and so does a damaged last log line; once sent they are recorded as
  shown. Warning text is escaped for Markdown.
- When a task's conversation is summarized between tool rounds to fit the
  model's window, agent message text says so in a message of its own: `Gear
  Fifth: Summarized the conversation so far to fit the model's context window;
  the task goes on.` A loaded session replays it where it happened. A request
  tried again before any reply is told the same way, as the terminal words it,
  such as `Gear Fifth: Retrying (2 of 3) after HTTP 503`, and so are the
  terminal's other quiet lines: the files a message attached, the answer to a
  permission question (such as `Gear Fifth: → Yes`), TDD progress and
  what subagents do. A failed tool call's content ends with why it failed, in the
  terminal's words. A command's output is in its tool call's content when the
  call ends, not while it runs: an update replaces a call's whole content.
- Complete saved conversation replay on load, including tool evidence and user
  corrections. Loading does not rerun tools, approvals or model requests. Every
  tool call ends in a true state: a call that started and has no result is
  `failed` with `Action outcome unknown; not run again.`, and one that never
  started (for example a question left unanswered when the editor went away) is
  `failed` with `Not run: the session ended before this action ran.`. The same
  holds for any call still open when a task ends. An update is never sent for a
  call the editor was not given: such a call (one refused before it was
  requested, a team subagent's staged action) is created with `tool_call` first.
- Plan, Build and TDD modes with their existing execution restrictions.
  Changing mode during a task stops that task first. If it has not stopped within
  five seconds, the editor receives a busy error and can retry. Ask mode, of Gear
  Fifth 0.3.0 and earlier, is part of Plan now: `ask` selects Plan, with the line
  `Gear Fifth: The old read-only Ask mode is now part of Plan.` Docs mode is not offered: `docs`
  changes nothing and gets the line `Gear Fifth: Docs mode is now turned on and off
  with /docs.`
- **Yes** and **No** choices through the editor's permission interface, the
  words of the terminal and the app.
  The permission request's `toolCall.title` is one plain line that names the
  action and its file, such as `Write notes.md` or `Run a command`, relative to the
  workspace and escaped for Markdown; it never holds file content or a command (ACP
  Tool Calls, "Creating": the title describes what the tool is doing). Its content
  is Gear Fifth's reason (escaped for Markdown) and then the action as the terminal
  shows it (the notice, overview lines and exact action) as literal text in a code
  fence (ACP Content, "Text content": clients should render text as Markdown).
  `rawInput` holds the action itself. Unknown choices, lost connections and late
  replies do not approve. A team subagent's question gets its own call, which ends
  `completed` when approved and `failed` otherwise.
- Text sent to the editor has control characters shown as escapes. Model replies
  and the user's own messages stay Markdown. Tool output, local command output and
  the exact action of a running tool are literal text inside a code fence longer
  than any backtick run in them; tool titles, plan entries, warnings and reasons
  are escaped for Markdown, so no link, emphasis, image, HTML or escape in them
  takes effect.
- Cancellation, session close and process cleanup. Provider failures remain
  errors; usage limits and cancellation are not reported as successful completion.
- Text and resource links. Links stay references for normal, policy-checked tool
  reads; Gear Fifth does not eagerly insert linked documents into model context.
- The shared local slash commands when the prompt is a single line of text.
  For example, `/help`, `/status` and `/memory status` make no model request.
  Commands such as `/review` and `/compact` retain their documented model calls.

The adapter negotiates **protocol version 1**. A client requiring only v2 should
reject that version; v2 changes the prompt lifecycle. Unimplemented capabilities
are not advertised. Embedded resources, image/audio prompts, client filesystem
and terminal delegation, client-managed authentication, model switching, session
listing and forking are not ACP capabilities of this adapter. Gear Fifth's own clients
remain available for their broader local workflows.

An ACP client's stdio MCP server entries must exactly match named servers already
in Gear Fifth's user configuration. Inline environment values and replacement commands
are rejected. Configure credentials through the existing [MCP setup](MCP.md).
The editor cannot add executables or change the backend's authority. Existing
configured integrations remain lazy and use the normal Build/host policy and
action approvals; editor-supplied HTTP/SSE destinations are not advertised.

At most four sessions and 32 requests may be active per connection. Incoming
frames are capped at 1 MiB and replies at 20 MiB, with a five-second writer
deadline. A connection closes after 100,000 requests/notifications; start a new
process and load the saved session. Output is newline-delimited JSON-RPC only;
diagnostics go to stderr.

## Optional live corrections

Editors that implement custom methods can use `_gearfifth/steer` with `sessionId`,
`text`, and an optional `subagent` name (`worker`, its name in Gear Fifth 0.3.0, is
still read). The initialization response advertises it
under `_meta.gearfifth.steer`. It uses the same bounded [live corrections](STEERING.md)
as Gear Fifth's own clients. It is an extension, not a standard ACP method. A second
`session/prompt` while a task is running receives a busy error.

## Validation

```sh
.venv/bin/python -m pytest tests/python/test_acp.py -q
```

Tests use actual Gear Fifth runtime sessions, filesystem tools and policy with an
offline scripted model. They cover framed bidirectional permissions, denied and
late approval replies, cancellation, disconnects, mode changes, startup cleanup,
complete history beyond 100 messages, resource links, MCP restrictions, session
limits, local commands and an isolated stdio child. The same read task produces
identical model requests through ACP and the existing JSONL backend. This is a
request-parity check, not a native token or model-quality claim.

Gear Fifth has not been run inside a native ACP editor host or against an official
schema conformance suite.

The adapter follows the official v1 contracts for
[initialization](https://agentclientprotocol.com/protocol/v1/initialization),
[session setup](https://agentclientprotocol.com/protocol/v1/session-setup),
[prompt turns](https://agentclientprotocol.com/protocol/v1/prompt-turn),
[tool calls and permissions](https://agentclientprotocol.com/protocol/v1/tool-calls),
[modes](https://agentclientprotocol.com/protocol/v1/session-modes),
[content](https://agentclientprotocol.com/protocol/v1/content), and
[stdio transport](https://agentclientprotocol.com/protocol/v1/transports).
