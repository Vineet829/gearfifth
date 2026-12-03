# Architecture for contributors

This page maps the code under `src/gearfifth` for people who want to change it. It
covers the path of one request, what each module does, the rules that the code
follows but does not state, the contract a model adapter must meet, and three
recipes. [DESIGN.md](../DESIGN.md) explains the design goals;
[CONTRIBUTING.md](../CONTRIBUTING.md) explains the workflow.

Start reading at `Agent.run_task` and `Agent._tool` in `src/gearfifth/core/agent.py`.
Most behaviour passes through these two methods.

## The path of one request

This is what happens when a user types a task into `gearfifth`. The desktop app,
the VS Code extension and ACP editors take the same path from step 3 on.

1. **Entry point.** `gearfifth` runs `main` in `src/gearfifth/cli.py`, which reads the
   arguments with `parser` from `src/gearfifth/cli_arguments.py` and calls `run`.
   `run` handles local commands such as `gearfifth sessions` or `gearfifth export`
   without a model.
2. **Settings.** `run` in `src/gearfifth/cli.py` builds the configuration with
   `new_session_config` in `src/gearfifth/runtime_settings.py`, which calls
   `load_config` in `src/gearfifth/config.py`. A resumed session restores its saved
   settings from the session journal instead.
3. **Runtime.** `open_runtime` in `src/gearfifth/runtime.py` builds everything a
   session needs, in this order: extensions, the provider
   (`create_provider` in `src/gearfifth/providers/__init__.py`), instructions and
   skills, the `ToolRegistry` (`src/gearfifth/tools/__init__.py`) with MCP, browser,
   LSP and extension tools, the `Session` (`src/gearfifth/session.py`) and the
   `Agent` (`src/gearfifth/core/agent.py`). Each frontend passes two callbacks: an
   `event_sink` that receives every event, and an `approver` that asks the user.
4. **Task.** `Runtime.send` calls `Agent.run_task`. The agent records a
   `user_message` event, then loops:
   1. `Agent._request` builds the model request: system prompt, messages and the
      tool list for the current mode.
   2. `Agent._model_reply` streams the reply from the provider through
      `GuardedStream` (`src/gearfifth/core/dispatch.py`). Text deltas go to the event
      sink as they arrive.
   3. `Agent._store_reply` records the reply as an `assistant_message` event.
   4. If the reply has tool calls, `Agent._tool` handles each call in order, and
      the results go back to the model in the next request.

   The loop ends when the model answers without tool calls, when the user
   stops the task, or on a time limit, a turn limit or an error. A `turn_ended` event closes the task.
5. **One tool call.** `Agent._tool`:
   1. records `tool_call_requested`;
   2. checks that the current mode offers the tool;
   3. prepares the call. `ToolRegistry.prepare` validates the arguments and
      returns a *prepared action*: the exact call, its effects, working
      directory, file targets, command and a summary, sealed by a SHA-256
      `fingerprint` (`prepared` and `fingerprint` in `src/gearfifth/policy.py`);
   4. refuses an action with effects other than `read` once, when its folder
      has guidance files the model has not seen yet
      (`src/gearfifth/core/guidance.py`);
   5. asks for approval. `PolicyState.evaluate` in `src/gearfifth/policy.py` denies
      what the mode or isolation forbids, and allows read-only actions and
      actions the permissions already allow. Otherwise the agent records
      `approval_requested` and calls the frontend's `approver`. The answer is
      recorded as `approval_resolved`, and `PolicyState.resolve` checks it
      against the same action and policy revision;
   6. runs `before_tool` hooks (`src/gearfifth/hooks.py`), saves file checkpoints
      and records `tool_started`;
   7. runs the tool. `ToolRegistry.execute` prepares the call again and refuses
      it if the fingerprint changed, for example because a file changed after
      it was read. Commands run through `Executor` in
      `src/gearfifth/execution/__init__.py`, inside Seatbelt or bubblewrap when OS
      isolation is on;
   8. records `tool_finished` with the full result. The model may receive a
      shorter text (`src/gearfifth/core/observations.py`); the journal keeps all of it.

   Whatever one call raises fails only that call, never the task
   (`Agent._tool` around `Agent._run_tool`): before `tool_started` it is
   refused, after it the call finishes as failed, and after `tool_finished` its
   saved result stands and a warning names what failed. A `GearFifthError` that
   is not the call's own outcome, such as a stop or a journal that cannot be
   written, still ends the task.
6. **Journal.** Every durable event goes through `Agent._record` to
   `Session.append` in `src/gearfifth/session.py`. It appends one JSON line to
   `<home>/.gearfifth/sessions/<session id>.jsonl`, under an exclusive lock. Before a
   tool with effects other than `read` starts, the log is synced to disk.
   The event sink receives live `model_request_started`, `assistant_delta`,
   `tool_output_delta`, `helper_activity` and `model_retry` notifications.
   A main request's saved reply or error carries its dispatch time, first
   visible text time, retry counters and finish time. The turn-ending record
   carries these timings for requests that ended without a reply or error record.
7. **Output.** The terminal shows events through `Presenter`
   (`src/gearfifth/presentation.py`) and asks for approval through `Terminal.approve`
   (`src/gearfifth/terminal.py`). Other frontends receive the same events over JSONL
   or ACP.

## Module map

Paths are relative to `src/gearfifth`. Tests are in `tests/python`.

| Modules | Responsibility | Main tests |
| --- | --- | --- |
| `__init__.py`, `__main__.py` | The version string (its only copy); `python -m gearfifth` | none |
| `cli.py`, `cli_arguments.py`, `standard_streams.py` | The `gearfifth` command: arguments, local commands, terminal wiring; a standard stream closed at start reads or writes /dev/null | `test_cli_arguments.py`, `test_cli_recovery.py`, `test_cli_start.py` |
| `first_start.py`, `models_command.py`, `model_setup.py` | The first start without a model, `gearfifth models`; finding model servers, listing their models, saving a choice, `/model` switches; the `/model` list for every frontend (`ModelMenu`) | `test_first_start.py`, `test_model_setup.py`, `test_server_models.py` |
| `connect_command.py` | `gearfifth connect` (also run as `gearfifth setup`) and `/connect`: choosing a service or a server on this computer, checking a pasted key or using a set or saved one, saving it and the model choice; the first start when nothing is found | `test_connect_command.py`, `test_first_minute.py` |
| `session_recap.py` | Recaps of a saved session's tasks for resume and fork | `test_session_recap.py` |
| `terminal.py`, `terminal_screen.py`, `terminal_style.py`, `terminal_picker.py`, `terminal_markdown.py`, `presentation.py` | Terminal composer, viewport, lists to choose from, colours, replies' Markdown drawn for the terminal, safe text, each tool step on its own line with its result line, and task reports | `test_terminal_*.py`, `test_model_picker.py`, `test_presentation.py` |
| `terminal_approval.py` | The approval box of the full-screen terminal and the one timing rule for answers (`AnswerGuard`) | `test_terminal_approval.py`, `test_answer_words.py` |
| `terminal_select.py`, `clipboard.py` | Selecting text with the mouse, the `copy` labels, and putting text on the clipboard (OSC 52 and the system's clipboard program) | `test_terminal_copy.py` |
| `commands.py` | Slash commands shared by every frontend (`SessionCommands`) | `test_commands.py`, `test_extension_commands.py` |
| `server.py`, `client.py` | JSONL child-process backend (`gearfifth-server`) and its Python client | `test_runtime_server.py`, `test_frontend_client.py` |
| `app/` | The desktop app (`gearfifth-app`, the `app` extra): a web page (`app/web/`) in a Qt window (`webapp.py`, `qtsupport.py`) over `client.py`; what it shows is decided by `controller.py` and held in `view_model.py`, and `webstate.py` turns it into the page's data; `launch.py` starts it on its own from a terminal | `test_app_*.py` |
| `acp.py`, `acp_content.py`, `acp_transport.py` | ACP v1 editor adapter (`gearfifth-acp`) | `test_acp.py` |
| `runtime.py`, `runtime_settings.py` | `open_runtime` for every frontend; session selection and resume settings | `test_runtime_lifecycle.py`, `test_runtime_settings.py` |
| `config.py`, `feature_settings.py` | Layered user and project configuration; limits of optional features | `test_config.py`, `test_feature_settings.py` |
| `credentials.py` | The file of saved API keys: reading, saving and removing them, private and never through a link | `test_credentials.py`, `test_saved_key_use.py`, `test_saved_key_routes.py` |
| `instructions.py`, `skills.py`, `agent_profiles.py`, `model_roles.py` | Guidance files, skills, custom subagents, per-role models | `test_agent_profiles.py`, `test_model_roles.py` |
| `core/__init__.py`, `core/agent.py`, `core/prompt.py`, `core/history.py`, `core/dispatch.py` | The agent loop: requests, model replies, tool calls, prompts, history | `test_core.py`, `test_dispatch_provider.py` |
| `core/observations.py`, `core/delta.py`, `core/guidance.py`, `core/memory*.py` | Model context: shortened repeats, folder guidance, session memory | `test_list_shortening.py`, `test_session_memory.py` |
| `core/plan.py`, `core/steering.py`, `core/review.py` | Task plans, mid-task corrections, read-only review | `test_plans.py`, `test_steering.py`, `test_review.py` |
| `core/checkpoints.py`, `core/undo.py`, `core/workspace_saves.py`, `undo_commands.py` | Undo: journal timeline, saved workspace states, guarded restore, `/undo` | `test_undo.py`, `test_workspace_saves.py`, `test_undo_commands.py` |
| `core/text_calls.py` | Tool calls that a model wrote as text, read back as calls, and the corrections sent when one cannot be read | `test_text_calls.py` |
| `core/tdd*.py` | TDD mode: cycles, test command detection, the change check | `test_tdd*.py` |
| `core/teams.py`, `core/team_*.py`, `core/workflows.py` | Staged file teams and declarative tool workflows | `test_teams.py`, `test_team_*.py`, `test_workflows.py` |
| `policy.py` | Prepared actions, fingerprints, modes and approvals | `test_core.py`, `test_tools.py` |
| `classifier.py` | Fixed rules that label each action safe, change, destructive or unknown, with no model call ([CLASSIFIER.md](CLASSIFIER.md)) | `test_classifier.py`, `test_strict_checks.py` |
| `command_lines.py` | What a command line says of itself: whether it runs tests, what its exit status tells of them, and the public name a timeline gives it | `test_signs.py`, `test_activity_timeline.py` |
| `tools/` | `ToolRegistry`, built-in tool schemas (`tools/specs.py`), file, search, memory, discovery and LSP tools; documents for `read` and `grep` (`tools/documents.py`); web pages (`tools/web.py`, `tools/urls.py`, `tools/charset.py`, `tools/html_text.py`); bounds on search patterns (`tools/regex_cost.py`) | `test_tools.py`, `test_tool_discovery.py`, `test_lsp.py`, `test_edit_matching.py`, `test_docs_in_sessions.py`, `test_web.py`, `test_urls.py`, `test_charset.py` |
| `repomap.py`, `repomap_scan.py` | The repository map behind the `map` tool | `test_repomap.py`, `test_repomap_parity.py` |
| `execution/` | Subprocesses, Seatbelt and bubblewrap isolation, toolchains in the sandbox, finding a configured program (`execution/programs.py`), command logs, background jobs | `test_execution.py`, `test_linux_isolation.py`, `test_sandbox.py` |
| `providers/` | Model adapters, HTTP and SSE streaming, retries, the provider factory, which takes the key from its variable or else the key saved for the server (`registry.saved_key_service`), known servers (`presets.py`) and declared servers (`registry.py`); Ollama's own chat API (`ollama.py`); the context window a local server runs with (`window.py`) | `test_providers.py`, `test_model_registry.py`, `test_ollama.py`, `test_window.py` |
| `network.py` | Proxy and certificate settings for provider and MCP HTTP clients; loopback goes direct | `test_network.py` |
| `crash.py`, `platform_check.py`, `tasks.py` | Crash records for every entry point, the native Windows stop, waiting for a task without cancelling it | `test_cli_recovery.py`, `test_wsl_launcher.py`, `test_tasks.py` |
| `session.py` | Append-only journal, recovery, forks, file checkpoint blobs | `test_session.py` |
| `memory.py` | User-owned project memory | `test_memory.py` |
| `modes.py` | The one table of modes: what each may do, its prompt line and how it is shown | `test_docs_mode.py` |
| `docs_mode.py`, `docs_meaning.py` | Docs mode in the terminal: the first minute, the index's refresh, `/docs`, sources; search by meaning's offer and its background build | `test_docs_mode.py`, `test_docs_meaning.py` |
| `docstore/` | A folder's documents found, read in a bounded reader process, cut into passages and kept in a private SQLite index; keyword search (FTS5), vectors and merged search (`vectors.py`); no model, no network | `test_docstore_*.py` |
| `embeddings.py`, `core/docs.py`, `tools/docs.py` | Embedding models on the user's own server on this computer; each question's passages and sources; the `docs` tool | `test_docs_meaning.py`, `test_docs_mode.py` |
| `mcp.py`, `browser.py`, `lsp.py`, `hooks.py` | MCP servers (one connection layer for stdio, Streamable HTTP and the older HTTP+SSE transport, with repairs, the server's own requests and the capabilities it declared), browser tasks over MCP, language servers, tool hooks | `test_mcp.py`, `test_mcp_transport.py`, `test_mcp_transport_repair.py`, `test_browser.py`, `test_lsp.py`, `test_hooks.py` |
| `mcp_auth.py` | Signing in to MCP servers (OAuth with PKCE), the token file, renewals; the connection sends the token through `_Connection._headers` and hands each refusal to it | `test_mcp_auth.py`, `test_mcp_auth_session.py`, `test_mcp_auth_transport.py` |
| `mcp_content.py`, `mcp_elicitation.py` | MCP resources and prompts; a server's questions to the user (elicitation, form mode) in the full-screen terminal | `test_mcp_content.py`, `test_mcp_content_prompts.py`, `test_mcp_elicitation.py` |
| `mcp_sources.py`, `terminal_mcp.py`, `mcp_commands.py` | Where a session's MCP servers come from (the user, plugins, a project's `.mcp.json`) and their states; `/mcp` in the full-screen terminal; `gearfifth mcp` | `test_mcp_policy.py`, `test_mcp_resources_policy.py`, `test_mcp_project.py`, `test_mcp_project_view.py`, `test_mcp_project_screens.py`, `test_mcp_view_sign_in.py`, `test_mcp_commands.py` |
| `sdk.py`, `sdk_tools.py` | The Python extension SDK ([EXTENSIONS.md](EXTENSIONS.md)) | `test_sdk.py` |
| `plugins.py`, `plugin_package.py`, `plugin_commands.py` | Declarative plugin bundles ([PLUGINS.md](PLUGINS.md)) | `test_plugins.py`, `test_plugin_runtime.py` |
| `inspection.py`, `details.py`, `approval_review.py`, `export.py` | Read-only views of saved evidence, approval detail pages, exports | `test_inspection.py`, `test_details.py`, `test_export_evidence.py` |
| `protocol.py` | `GearFifthError`, usage accounting, message and tool-result dictionaries | `test_core.py`, `test_providers.py` |

The offline CLI suites in `scripts/*_cli.py` test the installed `gearfifth` end to
end; see [CONTRIBUTING.md](../CONTRIBUTING.md#the-inner-loop).

## Conventions

These rules hold across the code. Most are not written down anywhere else.

**Plain dictionaries on the wire and on disk.** Requests, events, tool calls,
results and usage are ordinary `dict` values, not classes
(`src/gearfifth/protocol.py`). Saved sessions from older versions must stay
readable, so add keys rather than renaming or removing them.

**The journal format is versioned.** Each line is an envelope with `v`,
`session`, `seq`, `ts_ms` and `kind`. `Session.append` checks every event
against `KNOWN_EVENTS` and `REQUIRED_FIELDS` in `src/gearfifth/session.py`. A new
durable event type must be added there, and an older Gear Fifth then refuses to open
logs that contain it. Treat a new event type as a format change and open an
issue first. Streaming updates are listed in `TRANSIENT` and are never written.

**Errors carry a stable code.** Raise `GearFifthError(code, message)` from
`src/gearfifth/protocol.py` for external input and I/O. Frontends and tests match on
codes such as `invalid_arguments`, `mode_forbidden`, `policy_denied`,
`approval_rejected`, `stale_read`, `cancelled` and the `provider_*` codes, so do
not change an existing code. `side_effect="possible"` marks an outcome that is
not known; never report it as success. Keep credentials out of error text;
providers pass their errors through `redact_error`.

**Unknown usage is absent, never zero.** Token counts that a provider did not
report are left out. `add_usage` and `recorded_attempt` in
`src/gearfifth/protocol.py` track how many attempts were incomplete.

**Effects decide policy.** Every tool declares effects from `EFFECT_ORDER` in
`src/gearfifth/policy.py`: `read`, `write`, `execute`, `network`, `external`,
`background`. Plan mode offers only `read` tools. `background` needs
Build mode. `external` needs Build mode and host execution, except an MCP call, which is
asked in an OS sandbox instead. Any effect other
than `read` needs an approval unless the permissions allow it. A writable
file target needs the `write` effect, and an `execute` effect needs an exact
command.

**Approval is bound to the exact action.** Anything that changes what a tool
does must be part of the prepared action, so that it is part of the fingerprint.
A tool must check the fingerprint again before it acts.

**Stop requests travel as an event.** Long operations take a `cancel`
argument, an `asyncio.Event`, and return promptly when it is set. Providers,
tools and extension callbacks all follow this. Blocking file work runs in
`asyncio.to_thread`. To wait for a task that must keep running when the waiter
is cancelled or times out, use `wait_for_task` from `src/gearfifth/tasks.py`, not
`asyncio.shield`: since Python 3.14, `shield` can print an error on stderr that
the task's owner has already handled.

**Everything is bounded.** Inputs, outputs, waits and retained data have limits.
Shared limits live in the `limits` table of the configuration
(`default_config` in `src/gearfifth/config.py`), for example `tool_output_max_bytes`.

**Home is a parameter.** State lives under `<home>/.gearfifth`. Code that reads or
writes that state takes `home` from its configuration or a parameter, and uses
`Path.home()` only as a default, so tests can pass a temporary folder.

**The tool list stays stable within a task.** `ToolRegistry.definitions` returns
tools in a fixed order and offers related tools together, because a tool list
that changes during a task invalidates the provider's cached request prefix.

**Some imports must stay inside functions.** These imports break import cycles.
Moving them to the top of the module can fail with an `ImportError`:

| Cycle | Where the import is deferred |
| --- | --- |
| `core/agent.py` and `core/teams.py` | `core/teams.py`, inside functions |
| `sdk.py` and `sdk_tools.py` | `ExtensionSet.__init__` in `sdk.py` |
| `acp.py` and `acp_transport.py` | `main` in `acp.py` |
| `tools/__init__.py`, `tools/memory.py` and `tools/discovery.py` | `ToolRegistry.__init__` and `ToolRegistry.register`; `MemoryTool` methods |
| `core/memory.py` and `core/memory_index.py` | an `if TYPE_CHECKING:` block in `core/memory_index.py` |

**Lint and format cover every Python file, `scripts/` included.** Run
`ruff format` only on the files you change.

**Scripts.** `scripts/check.sh` names the scripts that are part of the gate:
the twelve `scripts/*_cli.py` suites. Other files in `scripts/` are optional
checks for maintainers and are never needed for a pull request. Some tests in `tests/python` import modules from `scripts/`, so a
change there can fail pytest.

**Tests find Node in Homebrew paths.** Two tests in
`tests/python/test_execution.py` look for `node` only in `/opt/homebrew/bin`
and `/usr/local/bin`, and skip when it is not there.

## The provider contract

A provider adapter implements the `Provider` protocol in
`src/gearfifth/providers/common.py`. Its docstring is the reference; this section
summarizes it. `ScriptedProvider` in `src/gearfifth/providers/scripted.py` is the
smallest complete example, and `Agent._model_reply` in
`src/gearfifth/core/agent.py` is the consumer.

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

Rules:

- A stream that ends without `done` is a `provider_protocol` failure.
- The text a reply showed (`text_delta`) is the text that is saved. When an adapter's
  `content` blocks hold other text than it streamed, the agent keeps the streamed text and
  fails the reply with "the server's finished reply does not match the text it streamed".
  The Responses adapter accepts a finished text that differs from the streamed text only
  by trailing whitespace, and saves the streamed text.
- A tool call is run only with the arguments the server finished sending, and a call the
  server began is never dropped without an error. Anthropic: a content block still open at
  `message_stop`, a delta for a block that is not open, or a block started again that is
  already closed, or that brings content of its own, fails the reply. A block that is still
  open and is started again empty, with the same kind (and the same id and name for
  `tool_use`), changes nothing: llama.cpp's last chunk does this. Responses: a function
  call that was begun (`output_item.added` or an argument delta) and is missing from the
  finished output fails the reply. Chat Completions: a call ends with the stream, so a call
  whose arguments are incomplete JSON at `[DONE]` is not a failed reply. It is rejected
  with "Arguments must be an object" and never run. Every adapter: a reply that says it
  ends with a tool call (`tool_use`, `tool_calls`) but holds none is an error.
- Adapters check the kind of every field they read (`check_shape` in
  `src/gearfifth/providers/common.py`). A field of the wrong kind fails the reply with
  one message that names it, for example: "the server sent a reply Gear Fifth could not
  read: choices[0].delta in a Chat Completions event is text, not an object". Token
  counts of the wrong kind count as unknown and are not an error (see USAGE_ACCOUNTING.md).
  Some shapes that servers document are accepted: tool-call arguments sent as a JSON
  object, and a `content` sent as a list of `text` and `thinking` parts (Mistral's
  reasoning models; the thinking goes to the reasoning). A part of any other type is
  refused with the plain message.
- A successful reply that is not an event stream is read whole by `whole_reply` in
  `src/gearfifth/providers/http.py`. An adapter that defines `complete(data)` turns a
  whole JSON answer into the same items as a stream.
- An exception that escapes an adapter is a fault in Gear Fifth, not in the server. The
  reply fails with "Gear Fifth could not read the reply because of an error of its own
  (TYPE); details are in FILE; please report it", and FILE is a crash record in
  `~/.gearfifth/crash` (`own_fault` in `src/gearfifth/providers/common.py`).
- The journal accepts only the five stop kinds above. Map other native stop
  reasons to `other`; `stop` in `src/gearfifth/providers/common.py` does this.
- Raise `GearFifthError` with a `provider_*` code for failures, or `cancelled` when
  stopped (`cancelled()` in `src/gearfifth/providers/common.py`). Pass error text
  through `redact_error` so the API key never appears.
- When `cancel` is set, stop promptly. The agent still reads up to two `usage`
  or `retry_usage` events, so buffered counts are not lost.
- A request is sent again only when nothing of its reply has been shown or acted on: the
  connection failed, the server said it is busy or over its rate limit, or the reply ended
  before its first event (an empty body, or keep-alive comments only). A reply that
  delivered anything is never sent again: text, a tool call, a whole JSON answer, an error
  body or a web page. `open_stream` in `src/gearfifth/providers/http.py` implements this.
- Tests: `tests/python/test_providers.py` covers wire formats, stream mapping,
  retries, usage and cancellation. `tests/python/test_server_shapes.py` holds the shapes
  documented servers send, each row named with its source. `tests/python/test_stream_endings.py` leaves out,
  doubles or swaps each event, or cuts the stream after it, through the real agent, for
  every adapter; `tests/python/test_reply_shapes.py` sets every field to every wrong
  kind; `tests/python/test_whole_replies.py` covers replies that are not streams. The `Provider` class in
  `tests/python/test_core.py` shows a fake provider driving the real agent.

## Recipe: add a built-in tool

A new tool is easiest to add as a *tool object* that the registry holds, like
`MemoryTool` in `src/gearfifth/tools/memory.py`. The file, search and command tools
(`read`, `list`, `glob`, `grep`, `map`, `write`, `edit`, `shell`, `background`,
`output`, `jobs`, `job_stop`) are instead coded into `BUILTINS` in
`src/gearfifth/tools/specs.py` and into `ToolRegistry._prepare` and
`ToolRegistry.execute`. Tools that the agent itself handles, such as
`update_plan` or `task`, are listed in `CORE_TOOLS` in `src/gearfifth/core/agent.py`.

Open an issue first: a new tool changes what the model sees.

1. **Create the module**, for example `src/gearfifth/tools/<name>.py`, with a class
   that has three methods:
   - `spec()` returns the schema. Build it with `spec(name, description,
     properties, required, effects)` from `src/gearfifth/tools/specs.py`. Choose the
     smallest set of effects that is true.
   - `async prepare(call, context)` checks the arguments with
     `validate_arguments(call, self.spec())` from `src/gearfifth/tools/__init__.py`,
     plus any bounds of its own. It returns `prepared(call, effects, cwd,
     targets, execution, summary)` from `src/gearfifth/policy.py`. Put every value
     that decides what the tool will do into the prepared action.
   - `async execute(action, context)` checks
     `action["fingerprint"] == fingerprint(action)`, does the work, and returns
     `success(call_id, output)` or `failure(call_id, GearFifthError(...))` from
     `src/gearfifth/tools/__init__.py`. Bound the output.

   Import from `gearfifth.tools` inside the methods, as `MemoryTool` does, to avoid
   an import cycle.
2. **Optional attributes.** `modes` (a set of modes that offer the tool),
   `available()` (hide the tool when it has nothing to offer) and
   `defer_loading` (keep the schema out of requests until `tool_search` finds
   it). `ToolRegistry.definitions` reads all three.
3. **Register it.** For a tool that is always present, call `self.register(...)`
   in `ToolRegistry.__init__`, as for `MemoryTool`. For a tool that depends on
   configuration, register it in `open_runtime` in `src/gearfifth/runtime.py`, as
   for `LspTool`. Names must be unique; `register` refuses duplicates.
4. **Name lists.** Add the name where it applies:
   - `READ_TOOLS` in `src/gearfifth/agent_profiles.py` and `ToolRegistry.fork_read_only`
     in `src/gearfifth/tools/__init__.py`, if read-only subagents may use it;
   - `REUSABLE_TOOLS` in `src/gearfifth/core/observations.py`, if repeated
     identical results may be shortened in the model context;
   - `tool_kind` in `src/gearfifth/acp_content.py`, to give ACP editors the right
     kind.
5. **Tests.** Unit-test `prepare` and `execute` in a new
   `tests/python/test_<name>.py`. Add an agent test that drives the tool through
   a scripted reply, like the tests in `tests/python/test_core.py`, and include a
   denied and a stale case if the tool has effects other than `read`.
6. **Docs.** Describe the tool in the relevant page under `docs/` and add a
   line to the "Unreleased" section of [CHANGELOG.md](../CHANGELOG.md).

## Recipe: add a provider

Open an issue first. Name the API, its streaming format, and how usage is
reported.

1. **Create the adapter** in `src/gearfifth/providers/<name>.py`. For an HTTP API
   with server-sent events, follow `src/gearfifth/providers/openai.py`:
   - a `request_body(request)` function that maps the request dictionary to the
     API's JSON body;
   - a stream mapper class with `done`, `event_limit`, `on_event(event)` and
     `on_end()`, which turns each SSE event into a list of Gear Fifth events (see
     `StreamMapper` in `src/gearfifth/providers/http.py`);
   - a provider class with `info()`, `capabilities()` and `stream()`. `stream`
     calls `open_stream` from `src/gearfifth/providers/http.py`, which handles
     retries before content, usage from failed attempts, byte limits and
     key redaction.

   Use the functions in `src/gearfifth/providers/common.py`: `tool_arguments` and
   `replayed_arguments` for tool argument JSON, `stop` for stop reasons,
   `status_error` for HTTP errors and `check_effort` for effort levels.
2. **Register it** in `src/gearfifth/providers/__init__.py`: add a branch to
   `create_provider`, a default endpoint to `default_endpoint` if the service
   has one, the class to `__all__`, and the name to the "unknown provider"
   message. Take the key from `create_provider`: it reads only the selected
   connection's variable, or else the key saved for that server, and gives the
   adapter the key and where it came from (`ModelOptions.key_variable` or
   `key_service`) for its error messages.
3. **Tests.** Add wire-format and stream-mapping cases to
   `tests/python/test_providers.py`: text, a tool call, usage, every stop
   reason, an error response, retries before content and cancellation. Use an
   `httpx` mock transport; tests never call a real service.
4. **Docs.** Add the provider to the configuration section of
   [README.md](../README.md) and to [CHANGELOG.md](../CHANGELOG.md). A
   maintainer may try the provider with a live model before merge.

An embedding application can also supply a provider without changing Gear Fifth,
through the `provider` field of an SDK `Extension`; see
[EXTENSIONS.md](EXTENSIONS.md#providers-and-events).

## Recipe: add a frontend

A frontend presents events and asks the user for approvals. It never decides
policy itself. Pick one of three routes.

**A separate program (any language).** Start `gearfifth-server` as a child process
and speak the JSONL protocol in [FRONTEND_PROTOCOL.md](FRONTEND_PROTOCOL.md).
This is how the desktop app and the VS Code extension work.

1. Launch `gearfifth-server` with the user's environment, so provider keys stay in
   the backend. The backend reads saved keys itself, from the user's home folder.
2. Send `open` with the workspace, then `send` with the user's text.
3. Show each `{"event": ...}` notification. Event text, tool output and model
   content are data; never treat them as commands or approvals.
4. For each `{"approval": request}` notification, show the prepared action and
   reply with `approve`, passing the user's explicit choice.
5. Send slash commands with the `command` method, not as model input. Use
   `cancel` for Stop and `close` on exit.

Reference clients: `BackendClient` in `src/gearfifth/client.py` (used by
`src/gearfifth/app/`) and `editors/vscode/transport.js`. Tests to copy:
`tests/python/test_frontend_client.py`, `tests/python/test_runtime_server.py`
and `editors/vscode/test/transport.test.js`.

**An editor with ACP support.** Run `gearfifth-acp`; see [ACP.md](ACP.md). The
adapter is `src/gearfifth/acp.py`, tested in `tests/python/test_acp.py`.

**An in-process Python frontend.** Follow `JsonServer` in
`src/gearfifth/server.py`, which does exactly this:

1. Pass the user's choices to `resolve_open` in
   `src/gearfifth/runtime_settings.py`, for example
   `resolve_open({"workspace": path, "mode": "plan"}, home=home)`. It accepts the
   same settings as the JSONL `open` method and returns the arguments for
   `open_runtime`.
2. Call `open_runtime(**settings, event_sink=..., approver=...)` from
   `src/gearfifth/runtime.py`. The `approver` receives the approval request and
   returns `{"decision": "approve" | "reject", "scope": ...}`, with a scope from
   `request["scopes"]`.
3. Call `await runtime.send(text, cancel=...)` for each task. Route slash
   commands through `SessionCommands` in `src/gearfifth/commands.py`, as
   `JsonServer` does for its `command` method.
4. Always `await runtime.close()`, including after errors and cancellation.

Whatever the route, do not build a second approval loop, a second command
parser or a separate path to tools or providers.
