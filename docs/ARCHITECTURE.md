# Client and extension interfaces

## Overview

Every interface runs on the same Python core, so sessions, approvals and tools
behave the same wherever you use them.

```mermaid
flowchart LR
    T[Terminal] --> C
    D[Desktop app] --> C
    V[VS Code] --> C
    A[ACP editors] --> C
    C["Python core<br>sessions · approvals · tools"] --> M[Local or hosted models]
    C --> W[Your files and commands]
    C --> P[MCP servers]
```

- **Approvals are exact.** An approval covers the one action you were shown. If
  the action changes, Gear Fifth asks again.
- **Commands can be isolated.** Optional isolation uses the operating system's
  own tools: Seatbelt on macOS and Bubblewrap on Linux.
- **Sessions survive a crash.** Each action is written to a local journal before
  it runs, so you can resume an interrupted session.
- **Few dependencies.** The terminal version needs five Python packages.
- **Tested offline.** More than 9,600 automated tests run against local stand-in
  model servers, with no account or API key.

## Choose an interface

Choose an interface based on what you want to add.

| Goal | Guide |
| --- | --- |
| Use an existing editor | [VS Code](../editors/vscode/README.md) or [ACP](ACP.md) |
| Connect a custom client | [Server protocol](FRONTEND_PROTOCOL.md) |
| Embed Gear Fifth or supply tools and providers | [Python extensions](EXTENSIONS.md) |
| Connect an external tool server | [MCP](MCP.md) |
| Run a trusted check around a tool call | [Hooks](HOOKS.md) |
| Share a local collection of skills and agents | [Plugins](PLUGINS.md) |

## The provider contract

For a server that already supports a compatible API, start with the
[model setup guide](MODELS.md). For a custom Python provider, use the
following public interface.

- `info()` returns at least `{"provider": ..., "model": ...}`.
- `capabilities()` returns a dictionary. The core reads `context_window` in
  tokens. Leave out values that are not known.
- `stream(request, cancel)` returns an async iterator over one reply.

The request holds `model`, `system`, `messages`, `tools` and, when configured,
`max_output_tokens`. A message is `{"role": ..., "content": [blocks]}`. Block
types are `text`, `tool_use` (`id`, `name`, `arguments`), `tool_result`
(`call_id`, `output`, optional `is_error`), `thinking` (`thinking`,
`signature`) and `redacted_thinking` (`data`). A tool has `name`,
`description` and `input_schema`.

The stream yields dictionaries keyed by `type`:

| `type` | Fields | Meaning |
| --- | --- | --- |
| `text_delta` | `text` | Reply text, in order |
| `tool_call` | `call`: `id`, `name`, `arguments` | One complete tool call |
| `content` | `blocks` | Optional. The complete ordered reply blocks; they replace the blocks built from deltas and calls, for example to keep thinking blocks for replay |
| `usage` | `usage` | Native counts for this attempt: `input_tokens` (including cached input), `output_tokens`, `cache_read_tokens`, `cache_write_tokens`. Each event replaces the previous one. Leave out what was not reported |
| `retry_usage` | `usage` | Counts from failed attempts that were retried before any content |
| `retrying` | `attempt`, `of`, `reason` | Optional. The request is tried again before any content; the agent passes it on as the transient `model_retry` event |
| `done` | `stop` | Ends the reply. `stop["kind"]` is `end_turn`, `tool_use`, `max_tokens`, `refusal`, or `other` with a `reason` |
| `error` | `error` | A `GearFifthError.to_dict()` record; ends the reply |

A successful stream ends with `done`. Report incomplete replies as errors.
Return complete tool arguments, keep streamed and final text consistent,
and respect cancellation. Omit usage counts that the service did not report.
See [usage accounting](USAGE_ACCOUNTING.md) for field definitions.

## Compatibility

Use the documented client and extension interfaces. Keep existing session
formats readable, handle missing optional fields and show approval requests
before proceeding. An approval covers the specific action presented to the
user. A changed action needs a fresh decision.

For setup, testing and pull requests, see [Contributing](../CONTRIBUTING.md).
