# Gear Fifth architecture

This document describes the design of the Python application. For a code map
and recipes, see [the architecture guide](docs/ARCHITECTURE.md).

Gear Fifth is a general-purpose terminal agent with a reusable, UI-independent core.

## Package boundaries

| Module in `src/gearfifth` | Responsibility |
| --- | --- |
| `protocol.py` | Structured errors, messages, usage totals and incomplete-attempt accounting |
| `config.py`, `instructions.py`, `skills.py` | Configuration trust, bounded instruction discovery, on-demand skills |
| `providers/` | Anthropic, Chat Completions, Responses, Ollama and compatible adapters; bounded SSE, scoped credentials and startup retries |
| `policy.py` | Exact prepared-action fingerprints, mode restrictions, approvals and permission revisions |
| `tools/` | Validated repository reads, search, maps, stale-safe writes and execution tools |
| `execution/` | Command groups, deadlines, environment filtering, Seatbelt/bubblewrap, saved output and detached job supervisors |
| `repomap.py`, `repomap_scan.py` | Bounded symbol discovery and ranked repository maps |
| `memory.py` | Explicit project notes, revisions and selective lexical recall |
| `mcp.py` | Lazy approved stdio/HTTP integrations with separate credentials and no action replay |
| `session.py` | Locked append-only logs, recovery, transactional forks and file checkpoint blobs |
| `core/` | Agent loop, durable task plans, bounded session memory, compaction, checkpoints, subagents, staged teams and enforced TDD |
| `inspection.py` | Bounded local plan/team views and permission-checked checkpoint diffs, separate from model context |
| `runtime.py`, `runtime_settings.py` | Shared construction, serialized tasks, cancellation, cleanup and resume credential/policy boundaries |
| `cli.py`, `commands.py` | Terminal application wiring and shared local commands |
| `server.py`, `client.py` | Versioned local JSONL API and bounded child transport |
| `hooks.py`, `lsp.py`, `tools/lsp.py` | Trusted tool checks and bounded language-server integrations |
| `terminal.py`, `presentation.py`, `export.py` | Composer, cancellable approvals, safe output, reports and private exports |

The CLI, desktop app and VS Code adapter use `Runtime`, which constructs an
`Agent` with a provider, tool registry, session, event sink and approval callback.
The desktop/editor are thin clients of its child-process API. No model provider or
repository tool imports the terminal interface. HTTP uses `httpx`; terminal
editing uses `prompt_toolkit`. Python `asyncio` owns I/O and cancellation.

## One task

1. Build a request from stable system instructions, the tools permitted in the
   current mode and the retained conversation. Attachments use checked reads.
2. Stream the provider reply. Transient display events are separate from durable
   records and never become duplicate context.
3. Validate each tool call and prepare its exact paths, effects, preconditions
   and execution environment. Newly discovered instructions defer side effects
   until the model can reconsider them.
4. Apply mode, deny rules, isolation and TDD policy. If approval is needed, bind
   the answer to the prepared fingerprint and current policy revision.
5. Save original file contents when applicable, then durably record tool start
   before executing. Check hashes again at execution. Save the result afterwards.
6. Add bounded tool results to context, retaining raw command output separately.
   Finish with a durable stop reason and honest usage coverage.

Unknown outcomes are never success. Interrupted tools are reported on resume
and are not replayed automatically. Startup validates provider credentials,
unenforceable limits, isolation and TDD exclusion before mutating a saved run.

## Independent controls

| Control | Values | Enforcement |
| --- | --- | --- |
| Mode | Plan, Build, TDD, Docs (experimental) | Runtime tool restrictions; TDD also requires verified failing, passing and full-suite evidence; Docs offers its `docs` tool, project notes and skills, nothing else |
| Approval | Ask (Always or Remember), Auto, Sandbox | Exact action approval; remembered grants are scoped to one process and policy revision; Auto asks only before what the fixed rules single out; Sandbox asks nothing and runs every command in the OS sandbox |
| Isolation | Host, macOS Seatbelt or Linux bubblewrap | Host is labelled; sandbox failures stop execution without a host fallback |

Auto runs commands on this computer and asks before destructive actions: what
cannot be undone, changes outside the folder, commands that name protected
files, and what reaches other computers. A program the rules do not know runs
without a question, so Sandbox is the choice that bounds what commands can
do. Any approval inside the OS sandbox is Sandbox, which asks nothing and
refuses what the sandbox cannot hold. Project configuration cannot redirect
provider credentials or weaken the user's rules. MCP actions are Build-only. The
rules cannot check what an MCP server does and the sandbox cannot hold it, so
every use asks first, also under Auto, unless the user allowed that exact tool;
Sandbox refuses it instead.
Read-only subagents have separate context and bounded request budgets.
Team subagents stage writes in private copies and share parent request limits; applying
their proposals uses the parent's approval, stale-hash and checkpoint paths.
Optional dependencies form an acyclic graph. Ready subagents receive bounded,
unverified prerequisite summaries and predecessor changes only for their declared
files. Failed prerequisites block descendants without new provider calls;
independent branches continue. Proposal lineage preserves the parent's original
baseline, detects divergent branches and retains intentional reversions.

Commands run in process groups. Cancellation kills and reaps owned groups,
closes output pipes within bounds and restores terminal settings. Background
supervisors retain the same isolation and a project lease after the client exits.
TDD holds the exclusive project mode lease so background writes cannot invalidate
test evidence.

`Runtime.send` reserves its session before collecting attachments, rejecting
concurrent submissions without leaking their files into a later task. Closing
signals cancellation and joins active work before releasing session storage.
Concurrent close callers share cleanup. A noncooperative extension produces a
bounded incomplete-shutdown error; resources remain owned until cleanup can finish.

## Long sessions and durable data

Version-1 JSONL event envelopes retain session identity, sequence and timestamp.
Transient assistant/command deltas are not written as durable events. File
checkpoints use content-addressed blobs. Forks publish complete selected history
without modifying the parent or copying workspace files.

Repeated results use references or bounded line deltas while the source remains
in context. Compaction expands dependencies before removing their source,
retains bounded user requirements and preserves the newest self-contained task
when it fits. A failed compaction keeps the prior context. Every summary, subagent
and retry contributes to usage; missing native usage stays explicitly unknown.

Saved project memory is an explicit separate store. The user saves or corrects
notes; models recall a small catalogue or selected entries. Optional automatic
session memory archives observed requests and file reads. It projects eligible
older reads into pointers, retrieves bounded exact evidence, and offers a source/
section catalogue. Current tasks, recent results, instructions and visible delta
bases remain in context. The [memory contract](docs/PROJECT_MEMORY.md) records
freshness, policy, byte limits and correction behavior. Semantic extraction and
background consolidation are not part of the application.

## Validation and scope

Run `bash scripts/check.sh` after `bash scripts/install.sh`. It uses temporary
homes and local fixture providers. TDD fixtures require their project runtimes
(Node, Cargo and pytest); these are not Gear Fifth application build dependencies.
No check in the repository calls a real model.

The interactive terminal uses a full-screen view on the terminal's alternate
screen: one dim first line that scrolls away, the conversation at the window's width
with rendered Markdown and each tool step on its own line with one result line,
then a multiline message box between a thin line above and below, over one status
line, Tab mode switching and local
review/recovery commands; leaving restores the shell screen. The desktop app and VS Code
clients share the core; startup/recovery checks cover bounded waiting, retained
drafts and no automatic action replay. The VS Code panel's collapsed Work view inspects task
plans, file changes and staged teams without requesting model responses. Plan
dependencies govern board consistency; owner labels do not schedule subagents and
reported completion does not replace observed test evidence. The VS Code
extension in a real editor host and a real Windows/WSL host have not been
verified. Linux isolation has container checks and deliberately narrower write
semantics, documented in [platform support](docs/LINUX_WINDOWS.md).
