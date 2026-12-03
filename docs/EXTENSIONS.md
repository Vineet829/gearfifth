# Python extension SDK v1

`gearfifth.sdk` is the public API for explicitly composed Python applications.
An extension declares its name, release version, required API version and exact
capabilities: `tools`, `providers`, `events`, and/or `commands`. Gear Fifth checks all
manifests before starting providers or opening a session. An incompatible API
version fails with the required and supported versions in the error.

Pass extension objects to the existing `open_runtime(..., extensions=(... ,))`.
This is an embedding API. Gear Fifth does not scan project folders or import Python
plugins from configuration. The separate [local plugin manager](PLUGINS.md)
installs reviewed declarative bundles, not executable SDK extensions.
Ordinary terminal, desktop and editor use
does not need extension setup. The normal runtime and JSONL/ACP adapters remain
the execution path for applications that explicitly supply extensions.

## An extension

```python
from gearfifth.sdk import API_VERSION, Command, Extension, Tool


def make_extension():
    async def double(arguments, context):
        return str(arguments["value"] * 2)

    async def location(argument, context):
        return f"{context.workspace} · {context.mode}"

    return Extension(
        name="example",
        version="1.0.0",
        api_version=API_VERSION,
        capabilities=frozenset({"tools", "commands"}),
        tools=(Tool(
            name="double",
            description="Double a number.",
            input_schema={
                "type": "object",
                "properties": {"value": {"type": "number"}},
                "required": ["value"],
                "additionalProperties": False,
            },
            execute=double,
        ),),
        commands=(Command("location", "Show the local workspace", location),),
    )
```

The model-visible name is `example__double`; the local command is
`/example:location`. Namespacing prevents replacing built-in tools and commands.
The shared `/help` includes registered commands. Each callback receives a frozen
`Context` containing workspace, mode, session ID and a cancellation event.
Commands receive the remaining command text; tools receive validated arguments.
Return text, not terminal escapes, HTML, protocol packets or a fake tool result.

Create a fresh extension for each runtime when it owns mutable state or resources.
Always close the runtime, including on exceptions and cancelled tasks:

```python
from gearfifth.runtime import open_runtime

runtime = await open_runtime(
    config, workspace, home=home,
    extensions=(make_extension(),),
    approver=your_approval_callback,
    event_sink=your_event_sink,
)
try:
    report = await runtime.send("Double 21")
finally:
    await runtime.close()
```

`config`, `workspace` and `home` use the existing runtime/settings contracts.
For a frontend backend, pass a factory that calls `open_runtime` with the desired
extensions to `JsonServer`, JSONL `serve`, or `AcpConnection`/ACP `serve`. Use
the shared `command` method to invoke local commands. Do not implement another
approval loop or write directly to the frontend's stdout.

## Tools and commands

SDK tools use the existing **external action** classification. They require
Build mode, host execution and an exact approval, including version/schema
binding. Plan, TDD, isolated sessions and subagents, read-only or in a team,
cannot run them. They are unavailable to the read-only review. These restrictions
apply even if an extension describes itself as read-only. Use built-in file
tools for policy-checked repository access and MCP for separate external services.

Tool schemas must be closed JSON objects with `properties` and optional
`required`, at most 16 KiB including the tool definition. Gear Fifth validates the
top-level argument names, primitive types, enums, declared numeric minimum/maximum,
string length and array size bounds; callbacks
must validate their nested structures and domain constraints. This is not a full
JSON Schema validator. An optional property the model sends as `null` is left out
of the arguments the callback receives. During registration Gear Fifth checks declared
top-level defaults against these same argument rules. Type unions, nested defaults
and constraints owned by the callback are outside this check. A default is an
annotation for the model. Omitting an optional argument leaves it absent in the callback.
Inputs are capped at 64 KiB, callback text at 1 MiB, and
visible tool output at the ordinary session output limit with explicit truncation.

For a tool that returns long reports, pass `retain_output=True` to `Tool`.
Its approval explains that large results can be saved. A clipped successful
result then includes an `ext-` ID. In the same Build session, the model can call
`output` with that ID and a literal `query` or a byte `offset`. A normal page
contains `text` and `next_offset`. A search also returns `query_found`.
The next offset points into the redacted UTF-8 text. The original callback runs
once. Small results and tools using the default create no capture.

Up to eight clipped reports are kept per session, each at most the SDK's 1 MiB
result limit plus its scope and integrity metadata. A session folder is private
to its OS user. Keys known to Gear Fifth are redacted before writing, and pages
are checked again for keys recognized later. Other sensitive text is retained as
returned. The newest eight distinct snapshots can be read after resume in the
original workspace with the same enabled tool and binding. Forks have their own
scope. A killed write can leave one private unpublished or expired body and
a temporary file until the next capture or session deletion. When storage is unavailable,
the approved callback still returns its usual bounded preview.

Commands are local application callbacks, listed in `/help`; they do not create
a user turn or call a model automatically. Use them for local presentation and
extension controls. They receive no raw agent, policy or session object. Command
output is capped at 64 KiB. Mutating/model-backed operations should go through
the existing runtime/approved tool paths rather than going around them in callbacks.

Callbacks must be cooperative async functions. A tool defaults to a 30-second
deadline (also capped by the session command limit); a command defaults to five
seconds. An explicit timeout must be 1–300,000 ms. Stop cancels the callback;
timeouts and cancellation are not retried. A failed started tool records that
effects may remain. Existing runtime cleanup owns incomplete shutdowns.

## Deferred tool discovery

Set `defer_loading=True` on a `Tool` to keep its schema out of the default
request. This is optional and defaults to `False`, preserving existing SDK use.
When any tools are deferred, Build mode offers one `tool_search` tool. The model
can search names, descriptions and parameter names, or browse with an empty
query. Returned names have their complete schemas available on the next request;
the model then calls them through the ordinary execution and approval path.

Search uses local lexical ranking, with exact names taking precedence. It does
not import code, run callbacks, query embeddings or call another model. A page
loads up to five matches and includes `next_cursor` when more remain. Responses
fit the configured tool-output byte limit without splitting JSON or schemas.
At most eight discovered schemas and 32 KiB remain active; older discoveries
are evicted first. New tasks and resumed runtimes start with an empty discovery
cache. Saved tool results and session history are unchanged.

Discovery is not an authorization mechanism. A known tool can still be requested
after eviction or resume; ordinary mode, policy, version binding and exact
approval checks apply. Denied tools are excluded from search results, and subagents,
Plan, TDD and review cannot use discovery to access extension callbacks.

An additional search turn can cost more than keeping a small library loaded.
Prefer
deferral for large optional libraries, and measure the workloads you actually
run.

## Providers and events

Set `provider` to a synchronous factory accepting `(config, *, effort=None)` and
returning the public `Provider` protocol: `info()`, `capabilities()` and async
`stream(request, cancel)`. It replaces the provider factory for the runtime,
including configured roles and fresh providers for team subagents. Only one extension may
supply it. Normal task limits, usage accounting and tool policy still apply.
Provider events and request dictionaries use Gear Fifth's existing provider contract;
unknown token counts stay absent. Factories must create independently usable
provider instances. The runtime owns its primary and role adapters. Fresh subagent
adapters transfer to the team subagent, leave the SDK's retained list and close when
that subagent finishes. Reusing a currently owned adapter for a subagent is rejected.
Instances with `aclose()` or `close()` close once; runtime shutdown waits for any
incomplete subagent cleanup before releasing the session.

`on_event` receives a separate copy of each existing durable event or transient
stream update, after the frontend receives it. Mutating that copy cannot alter
the journal or another observer. Observers must complete within one second;
failure stops the operation with an extension error rather than silently losing
a required observer. They see session content, including raw saved events;
handle it as private data. Passive observers add no prompt or model request.

An optional `close` callback releases extension-owned resources on normal exit,
failed startup or cancellation. Cleanup runs even when another callback fails.
At most 16 extensions, each with 16 tools and 16 commands, are accepted.

These are **trusted Python extensions**, running with the application's process
authority. Capability declarations enforce API compatibility and routing, not
Python isolation. Synchronous blocking code or a callback that suppresses
cancellation cannot be made safe by an async deadline. The embedding application
chooses and reviews its code; no project or model can enable it through this API.

## Verification and design sources

```sh
.venv/bin/python -m pytest tests/python/test_sdk.py -q
```

Tests use the actual runtime/server and scripted providers: version rejection
before session effects, policy and exact approvals, stale actions, finite numeric
arguments, bounded output, observer copies, provider ownership, startup failure,
command deadlines, cancellation and next-task recovery. A passive observer sends
identical model requests to the default runtime on the paired fixture. Custom
tools deliberately add their declared schemas when enabled; no universal token
or quality improvement is claimed.

The API is a small, explicit extension surface that keeps Gear Fifth's shared
runtime as the only built-in execution path. Package installation, marketplace
discovery and automatic project plugin loading are outside this SDK.
