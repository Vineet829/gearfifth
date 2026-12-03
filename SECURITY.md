# Security policy

## Supported versions

The supported version is the latest release. A fix ships in a new release;
older releases do not get backports.

| Version | Supported |
| --- | --- |
| Latest release | Yes |
| Older releases | No |

## Reporting a vulnerability

Report a vulnerability privately through GitHub: open the repository's
**Security** tab and choose **Report a vulnerability**, or go straight to
<https://github.com/Vineet829/gearfifth/security/advisories/new>. The report is
visible only to you and the maintainers.

Do not report a vulnerability in a public issue, pull request or discussion.

Include what you can of the following:

- the output of `gearfifth --version` and how you installed Gear Fifth: the
  `uv tool install` command you ran, or, for a clone, its commit
  (`git rev-parse HEAD` in the clone);
- your operating system and its version, and your Python version;
- the provider type and endpoint kind (never an API key or token);
- the mode, approval and isolation settings in use (`--mode`, `approval`,
  `--sandbox`);
- the steps to reproduce it, ideally with a small project;
- what happened, what you expected, and the impact you see;
- relevant `--json` output or session log lines, with secrets and private
  content removed.

The maintainer may ask follow-up questions in the private report. Please keep
the details private until the fix is on `main` or, after the first tagged
release, in a release.

The same form also takes private reports under the
[code of conduct](CODE_OF_CONDUCT.md#enforcement). Mark such a report as a
conduct report by starting its title with "Conduct report".

## Scope

In scope is the code in this repository: approval and policy enforcement,
protected paths, command isolation with Seatbelt and bubblewrap, credential
handling, session storage, the local JSONL and ACP interfaces, and the VS Code
extension.

These are documented limits, not vulnerabilities:

- Commands run on the host by default, after approval. See
  [command isolation](docs/ISOLATION.md).
- Under Auto, commands run on the host without a question unless the fixed rules
  single them out. A program the rules do not know, such as what `make` or `npm run` starts, can
  change or read anything your user account can. See
  [destructive-action checks](docs/CLASSIFIER.md#limits).
- On Sandbox the sandbox has the network on, so a command can download,
  and can upload what the sandbox lets it read. `network = false` in
  `[isolation]` turns it off. See [command isolation](docs/ISOLATION.md).
- Reads inside the workspace run without approval, except protected paths.
- Session logs and exports keep command output as printed, including any
  credential that a command printed. See [sessions and exports](docs/EXPORT.md).
- Keys saved with `gearfifth connect` are kept unencrypted in
  `~/.gearfifth/credentials.json`, readable only by your user account. Anyone
  who can read your files can read them, for example an administrator, a
  program you run, or a command you approve on the host, which runs as you,
  and a backup of your home folder contains them. See
  [Saving a key](docs/MODELS.md#saving-a-key).
- Tokens from `gearfifth mcp login` are kept unencrypted in
  `~/.gearfifth/mcp-tokens.json`, readable only by your user account, with the
  same limits as saved keys. See
  [Where sign-ins are kept](docs/MCP.md#where-sign-ins-are-kept).
- What an MCP server does once you allow a call, or a tool with `s` or
  `trusted_tools`: it runs outside Gear Fifth's sandbox. A project's server
  starts only after your yes for that exact declaration; see
  [servers that come with a project](docs/MCP.md#servers-that-come-with-a-project).
- What an MCP server does with the answers you send to its questions, and with
  the text of a prompt you send.
- What a model chooses to do with the actions you approve.

Report problems in a model provider, Ollama, an MCP server, a language server
or another third-party tool to that project.
