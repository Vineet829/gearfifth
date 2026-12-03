# Language-server queries

Gear Fifth can query a locally installed language server for diagnostics, document
symbols, and references. Configure the server in `~/.gearfifth/config.toml`; project
configuration cannot add or change an LSP process, including with
`--trust-project`.

```toml
[lsp_servers.clangd]
command = "clangd"
args = ["--background-index=false"]
languages = { ".c" = "c", ".h" = "c", ".cpp" = "cpp" }
timeout_ms = 30000
```

Use an executable already installed on your machine. `command` may be an
executable name or a path. A name is looked up only in the absolute folders on
`PATH`: a relative entry such as `bin` or `./node_modules/.bin` would find a file
in the project, so it is skipped. A path that is not absolute is based on the
workspace, so it names a file of the project you work in; the question before
each query shows the program that will start, with its arguments.
Gear Fifth does not download language servers. `/status` reports configured servers and
executable availability without starting them. Missing servers or unsupported
capabilities produce an explicit failed tool result; ordinary read, search, and
map tools remain available.

Optional settings are `env`, an explicit list of additional environment-variable
names, and `initialization_options`, a JSON-compatible table sent during
initialization. The normal
[command environment](FRONTENDS.md#command-environment), including
`[shell] pass_env`, is retained; unrelated API keys are not inherited. Explicit
environment values are kept out of approval and session records and are bound
through a configuration digest. Neither the configured model's key variables nor
the key variable of any model server in [the server table](MODELS.md), such as
`ANTHROPIC_API_KEY`, `OPENAI_API_KEY` or `GROQ_API_KEY`, can be forwarded to a
language server; a configuration that names one is refused with an error.

## Approval and lifetime

The `lsp` tool is available in **Build** mode. Its `read` and `execute` effects
use the normal approval boundary and the same command executor and sandbox as
other commands. It is excluded from Plan, TDD, and read-only subagents. An LSP
query never substitutes for the explicit file read required before an edit.

Each approved operation starts one server, initializes it, synchronizes the
requested document when supported, performs one query, and shuts the process
down before returning. Processes the server started carry Gear Fifth's
`GEARFIFTH_RUN` marker and are stopped with it, also when they started a new
session. A Gear Fifth that a command runs gives its language servers that command's
markers too, so they end with the outer command. As for commands ([known limits](KNOWN_LIMITS.md#processes)), one
that drops the marker and closes its descriptors keeps running; on macOS that
includes system programs such as `/bin/sleep`, whose environment cannot be read.
Connections are not kept as hidden background jobs.
This repeats initialization work, but avoids changing existing mode, approval,
and background-process rules. A configured server is executable code; its
filesystem/network access follows the selected execution backend. Gear Fifth never
falls back from requested isolation to host execution.

The transport supports Content-Length frames, `initialize`/`initialized`,
document open/close notifications, `shutdown`/`exit`, cancellation notifications,
and unsolicited diagnostics. Those are standard LSP lifecycle and framing
messages. [Official LSP specification](https://microsoft.github.io/language-server-protocol/specifications/lsp/3.17/specification/)

Server requests to apply edits are refused. Gear Fifth does not execute commands
requested by a server or dynamically install extra capabilities. Server-provided
descriptions and diagnostics are data, not instructions.

## Results and bounds

The tool arguments are `server`, `operation` (`diagnostics`, `symbols`, or
`references`), and a workspace `path`. The document must be UTF-8 text; another
encoding is refused with `PATH is not UTF-8 text; a language server query needs
UTF-8`. References also take `line` and `column`, both one-based Unicode character
positions, as `read` and `grep` number them: lines end at a line feed. Gear Fifth
converts that place to the server's position, which counts UTF-16 units and also
ends a line at a lone carriage return, so a line and column always name the place
`read` shows. Returned ranges are in the server's coordinates, as labelled; in a
file with lone carriage returns, their line numbers count those line ends too.
`include_declaration` defaults to true. `max_results` defaults to 100 and is
limited to 500. Returned ranges preserve zero-based UTF-16 LSP coordinates,
which the result explicitly labels.

Diagnostics use a pull request when the server advertises support. Otherwise,
Gear Fifth waits for the first diagnostic publication for the opened document,
ignoring stale versions. A push snapshot reports
`completion="first_published_snapshot"` and `complete=false`: it does not prove
the server has finished all analysis. An empty snapshot means that publication
contained no diagnostics. No publication before the timeout is a failure, never
a claim that the file is clean. A complete pull response uses
`completion="pull_report"`. Omitted results or excluded locations also make
`complete` false.

Queries respect shared file-read, command-timeout, and tool-output limits.
Source hashes are rechecked before startup and after analysis. Reference paths
outside the workspace, protected paths, symlinks, and non-file URIs are excluded
and counted. Results retain valid JSON within the output budget, or fail
explicitly if even the metadata cannot fit.

Transport limits are 8 KiB of headers, 2 MiB per frame, 16 MiB received per
operation, and 1,024 incoming messages. Initialization options are limited to
64 KiB. Responses contain at most 10,000 raw items; symbol nesting is limited
to 32 levels. Timeout and cancellation stop the server process group; ordinary
completion attempts the protocol shutdown sequence first. Cleanup is bounded
and stderr is discarded so server errors cannot dump credentials into Gear Fifth.

## Verification

Run `python -m pytest tests/python/test_lsp.py`. The tests exercise actual framed
subprocesses, policy approval, source changes, private environment selection,
UTF-16 conversion, pull/push diagnostics, unsafe reference filtering, rejected
server edits/commands, bounded malformed streams, and process cleanup. A whole
scripted-agent task checks approval and replay of the query result. This is
functional evidence; it makes no model-quality or token-saving claim.
