# Reviewed local plugins

Gear Fifth can install a local bundle of skills, custom subagents and MCP
server declarations. Installation copies the reviewed text into private storage;
later edits to the source directory cannot silently replace it. This is an
optional feature and requires no setup for ordinary use.

## Install and manage

Run these from the workspace that should use the plugin. `SHA256` means the exact
64-character digest returned by `inspect`, not a version label.

```sh
gearfifth plugins inspect /path/to/audit-kit
gearfifth plugins install /path/to/audit-kit SHA256
gearfifth plugins show audit-kit
gearfifth plugins read audit-kit skills/check/SKILL.md
gearfifth plugins enable audit-kit SHA256
```

Review the source files before installing, or read the installed snapshot before
enabling it. `read` returns up to 4,096 UTF-8 bytes and a `next_offset`; pass that
offset as a fourth argument to continue. Inspection shows all declared MCP
commands, arguments, URLs and credential **variable names**, as well as component
metadata, file sizes and hashes. Do not embed credentials in arguments or files.

Installation is disabled by default. Reopen Gear Fifth to load newly enabled
components. `gearfifth plugins list`, `disable NAME` and `remove NAME` work without
opening a model or session, even when model configuration is broken. Use
`--json` for structured output. Every action is also available through `/plugins`
in the shared terminal, desktop, editor and ACP command parser while idle.

For upgrades, inspect the new directory, then run `upgrade PATH SHA256`.
Its numeric `major.minor.patch` version must be strictly newer. Upgrades replace
the selection in a locked atomic registry update, disable the new version and
require a new exact-digest enable. A failed registry write preserves the old
selection; an inactive snapshot may remain if cleanup fails.

Disabling, removal or replacement blocks subsequent skill loads, custom subagent
requests/tool actions and MCP calls in an already open session. Disabled
components disappear from discovery. The local `/plugins` command also closes
that session's matching MCP connections. An operation already underway may finish;
use Stop to interrupt it. Other running Gear Fifth processes check revocation before
their next component use and close idle connections when their sessions end.
Previously loaded conversation text and user-managed custom subagent notes remain.

## Bundle format

The directory contains `gearfifth-plugin.json` and the declared text files:

```json
{
  "schema": 1,
  "name": "audit-kit",
  "version": "1.0.0",
  "description": "Document audit tools",
  "capabilities": ["skills", "agents", "mcp"],
  "skills": ["skills/check/SKILL.md"],
  "agents": ["agents/auditor.toml"],
  "mcp_servers": {
    "records": {
      "command": "/absolute/path/to/records-server",
      "args": [],
      "allowed_tools": ["lookup"]
    }
  }
}
```

Omit unused component fields and omit their corresponding capabilities. The
capability list must match the actual nonempty components. Skill files use the
ordinary `name`/`description` frontmatter and body; their name must match the
directory. Profiles use the [existing TOML contract](AGENT_PROFILES.md). These
become `audit-kit:check`, `audit-kit:auditor` and `plugin_audit-kit__records`.
Read-only custom subagents still require `--subagents`. Explicit `kind = "team"`
ones require teams enabled in Build mode and prepare only scoped, staged changes;
enabling a plugin cannot enable teams or grant file permissions. A team subagent's
selected digest is bound to its team approval. Disabling the plugin stops subsequent
reservations, queued provider dispatches and file actions; already dispatched
requests may finish. Read-only subagents' notes belong to the workspace,
plugin name and profile name; reviewed upgrades retain them. They do not share
the ordinary workspace or standalone-profile memory store. Team subagents cannot
access these notes.

MCP uses the existing [integration configuration](MCP.md). Enabling a
plugin never starts a server. External actions retain exact approval and require
Build mode; in an OS sandbox they are asked like any MCP call. The digest pins the configuration and packaged
text, **not the external executable or remote service**. Those dependencies must
already exist; Gear Fifth does not install or update them.

## Scope and limits

Selections live under `~/.gearfifth/plugins/WORKSPACE_HASH/` in private, owned files.
Project folders do not activate plugins automatically. There is no download,
marketplace, signature-verification system, arbitrary Python import, hook,
installer, dependency resolver or automatic update in this format. Extra source
files are neither copied nor executed. Skills cannot load bundled code/assets.

Each workspace permits 16 installed bundles; each bundle permits eight skills,
eight profiles and eight MCP declarations. The manifest is limited to 64 KiB,
each skill to 64 KiB, each profile to 16 KiB and the bundle to 1 MiB of raw text
(2 MiB serialized). Unknown fields, duplicate JSON keys, path traversal,
symlinked descendants, hard-linked files and nonregular files are rejected; a
refused link, hard-linked, missing, oversized, non-UTF-8 or nonregular file is
named, with the reason. A plugin server whose `env` names
`ANTHROPIC_API_KEY`, `OPENAI_API_KEY` or a configured model's key variable is
skipped with a warning. A plugin server's `command` is a full path or a program
name; a relative path, or one that starts with `~`, is refused, because it would
run that file of the project you are in.
The existing total limits of 50 skills, 32 profiles and 32 MCP servers still
apply. Standalone resources have priority; an incompatible or corrupt bundle is
skipped as a whole with a warning, leaving the base app usable.

## Tests and tradeoffs

`tests/python/test_plugins.py` and `tests/python/test_plugin_runtime.py` cover
digest-bound review, install, enable, upgrade, disable and removal; source
changes after review; invalid, linked, oversized and incompatible bundles;
scoped notes; lazy, exactly approved MCP servers; and revocation during a task.
Installed but disabled bundles add nothing to model requests. Enabled bundles
add their skill and custom subagent metadata to the catalogue, which costs request
bytes even when a task does not use them. The effect on native token counts and
model quality has not been measured.

The design rests on versioned bundles, namespaces and explicit lifecycle
actions (install, enable, disable, upgrade, remove). It is Gear Fifth's own
format and makes no claim of compatibility with other plugin formats or of a
quality or efficiency gain.
