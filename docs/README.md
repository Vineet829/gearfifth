# Gear Fifth documentation

Start with the [project README](../README.md) for what Gear Fifth is, how to
install it and the first minute. Every document of the repository is listed
below, one line each.

## Using Gear Fifth

- [Known limits](KNOWN_LIMITS.md): what this release does not do, or does only in part.
- [Connecting models](MODELS.md): `gearfifth connect`, `gearfifth models` and `/model`; local servers, hosted services, saved keys, the context window and provider settings.
- [Terminal, desktop and editor clients](FRONTENDS.md): the command line, the terminal screen (its first line, step lines, message box and status line, Ctrl-O for long output), keys, commands, approvals, copying text, settings, the command environment, proxies, crash records, the desktop app (`gearfifth-app`) and VS Code.
- [Sessions and exports](EXPORT.md): where sessions are saved; resuming, forking, deleting and exporting them.
- [Undo](UNDO.md): putting back what a task and its commands changed, going back to an earlier task, and what undo cannot bring back.
- [Destructive-action checks](CLASSIFIER.md): how each action is labelled before approval, strict checks off and on, and the rules' limits.
- [Command isolation](ISOLATION.md): Ask and Auto, what the Seatbelt and bubblewrap sandboxes allow, toolchains, files that run later, and the file-tool boundaries.
- [Linux isolation and Windows through WSL2](LINUX_WINDOWS.md): bubblewrap setup and running Gear Fifth on Windows.
- [Docs mode](DOCS_MODE.md): answers from a folder's documents with sources (experimental); documents in ordinary sessions.
- [TDD mode](TDD.md): the test-first workflow, supported projects and its limits.
- [Reading web pages](WEB.md): the `web_fetch` tool, its approvals and what it sends.
- [External tools through MCP](MCP.md): setting up MCP servers, sign-in, project servers, resources, prompts and a server's questions.
- [Project instructions and memory](PROJECT_MEMORY.md): `AGENTS.md` files, what a project folder can change, user-owned notes and optional session recall.
- [Corrections while a task is running](STEERING.md): sending corrections without starting a new task.
- [Durable task plans](PLANS.md): the task board, dependencies and evidence.
- [Recoverable command output](COMMAND_LOGS.md): saved command output and `/details logs`.
- [Background commands](BACKGROUND_JOBS.md): jobs that keep running after the client exits.
- [Repository maps](REPOSITORY_MAP.md): the ranked `map` tool.
- [Repeated tool observations](OUTPUT_SHORTENING.md): how repeated results are shortened in model context.
- [Model usage accounting](USAGE_ACCOUNTING.md): token usage fields, retries, context and compaction settings.
- [Model roles and optional review](MODEL_ROLES.md): choosing models per role and `/review`.
- [Custom subagents](AGENT_PROFILES.md): saved setups for read-only and team subagents.
- [File teams](TEAMS.md): subagents that stage writes, and checked integration.
- [Bounded tool workflows](WORKFLOWS.md): optional chains of tools and JSON calculations.
- [Language-server queries](LSP.md): diagnostics, symbols and references from language servers.
- [Tool hooks](HOOKS.md): trusted checks that run around tool calls.
- [Reviewed local plugins](PLUGINS.md): bundles of skills, custom subagents and MCP declarations.
- [Browser tasks and saved evidence](BROWSER.md): the optional browser profile.
- [Local artifact previews](ARTIFACTS.md): previewing files without sending them to the model.
- [Gear Fifth in ACP editors](ACP.md): the `gearfifth-acp` adapter.
- [Gear Fifth for VS Code](../editors/vscode/README.md): setting up and using the extension.
- [Security policy](../SECURITY.md): supported versions, how to report a vulnerability, and documented limits.
- [Changelog](../CHANGELOG.md): changes by version.

## Working on Gear Fifth

- [Contributing](../CONTRIBUTING.md): setup, tests, the gate, commits and pull requests.
- [Code of conduct](../CODE_OF_CONDUCT.md): expected behaviour in the project.
- [Scripts](../scripts/README.md): the developer scripts and the gate's stages.
- [Architecture for contributors](ARCHITECTURE.md): code map, conventions and recipes.
- [Design](../DESIGN.md): package boundaries, one task's path and the independent controls.
- [Local frontend backend](FRONTEND_PROTOCOL.md): the JSON-lines protocol of `gearfifth-server`.
- [Python extension SDK](EXTENSIONS.md): tools, providers, observers and commands for embedding applications.
- [Python runtime provenance](RUNTIME_PROVENANCE.md): identifying the exact code that ran.
- [Releasing](RELEASING.md): the manual release steps.
