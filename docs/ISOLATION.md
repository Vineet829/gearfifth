# Command isolation and file boundaries

Gear Fifth separates permission to perform an action from the mechanism that contains a command. Every action passes through runtime policy. A user approval does not change the command's filesystem or network boundary.

| Backend | Shell access to files | Network | Permissions |
| --- | --- | --- | --- |
| Host (default) | The operating-system user's access | The host's access | Ask or Auto |
| macOS Seatbelt, read-only | Workspace and developer-tool reads; private scratch writes | On, unless `[isolation]` turns it off | Sandbox |
| macOS Seatbelt, workspace-write | As above, plus workspace writes | On, unless `[isolation]` turns it off | Sandbox |
| Linux bubblewrap, read-only | Reads of admitted existing project files; private scratch writes | On, unless `[isolation]` turns it off | Sandbox |
| Linux bubblewrap, workspace | As above, plus in-place changes to admitted existing files; no new, renamed or removed project paths | On, unless `[isolation]` turns it off | Sandbox |

There are three permissions. **Ask** (the default) asks before every change or command, and commands run on this computer. **Auto** runs commands on this computer too and asks only before destructive actions. **Sandbox** asks nothing and runs every command inside the OS sandbox. See [Ask, Auto and Sandbox](#ask-auto-and-sandbox).

Each platform has one OS backend: Seatbelt on macOS and bubblewrap on Linux. Any other backend, or OS isolation with full filesystem access, is refused. Native Windows is not supported; see [Linux and Windows](LINUX_WINDOWS.md). No backend failure silently switches to Host.

## Turning isolation on

Commands use the host by default, with approval before changes. Sandbox runs them inside OS isolation. To start every session on Sandbox, add this to your **user** configuration (before any `[limits]` table), with `backend = "bubblewrap"` on Linux:

```toml
[isolation]
kind = "os"
backend = "seatbelt"
fs = "workspace_write"
```

The sandbox has the network on, so a command can download and upload. Add `network = false` to turn it off; this also holds when `--sandbox` or `/sandbox` turns the sandbox on. Without `network = false`, web pages (`web_fetch`) work on Sandbox too, without a question.

You choose the permissions with nothing (Ask), `--auto` (Auto) or `--sandbox` (Sandbox), for example `gearfifth --sandbox "task"`. During a session, only switching between Ask, Auto and Sandbox changes isolation; resuming a session never isolates less than the session last recorded, nor less than your configuration.

Use `fs = "read_only"` to deny repository writes. Each command, and each background job, gets a writable temporary folder of its own in either mode, as `TMPDIR` (on Linux also as `HOME`). No other command or job sees it, and it is removed when the command or job ends, once nothing that the command started still holds it (a background job's processes hold the job's anchor and the sandbox folder's lease, so a session that ends, or switches isolation, leaves both folders to such a job until it ends). Each language-server query starts its own server, whose folder lasts as long as that server and is removed once the server has ended. The sandbox is tested before a session starts; failure never falls back to host execution. The status line and session events report the actual backend.

For unattended tasks, pass `--auto`, for example `gearfifth --auto --json "task"`, or `--sandbox` for a run that asks nothing. A question that no one can answer in a JSON run is refused, so under Auto a destructive action is not done. `approval = "auto"` at the top level of your configuration selects Auto; with OS isolation in `[isolation]` it is Sandbox. Project configuration cannot select or weaken isolation, and can only make approval stricter.

### Options that the permissions replaced

`--approval`, the values of `--sandbox` and `--sandbox-network` are no longer needed. Given anyway, as by a script or a launcher, each keeps what it meant, never more, and the session says once what to use now:

| Given | Gives | The line |
| --- | --- | --- |
| `--sandbox workspace` | Sandbox | `--sandbox takes no value now; use --sandbox.` |
| `--sandbox off` | Ask (or Auto with `--auto`) | `--sandbox off is no longer needed: Ask is the default.` |
| `--sandbox read-only` | refused, exit code 2 | `--sandbox read-only is no longer available; use --mode plan for a session that changes nothing.` |
| `--approval remember` | Ask | `--approval remember is no longer needed: Ask is the default.` |
| `--approval always` | Ask without the answer that allows an action for the whole session | `--approval always is no longer needed: this session is on Ask without the answer that allows an action for the whole session; approval = "always" in your settings does the same.` |
| `--approval auto` | Sandbox (it was Auto inside the sandbox) | `--approval auto now starts on Sandbox; use --sandbox, or --auto for Auto on this computer.` |
| `--sandbox-network` | nothing more: the sandbox has the network on | `Sandbox has the network on; --sandbox-network is no longer needed.` |

`gearfifth-app` takes the same. The settings in your configuration file keep working: `approval = "remember"` or `"always"` is Ask; `approval = "auto"` is Auto on this computer, which before could not start without OS isolation; any approval with `[isolation]` `kind = "os"` is Sandbox, read-only when `fs = "read_only"`, with the network on unless `network = false`; `kind = "host"` leaves commands on this computer. The desktop app's saved "Start in Auto", which was Auto inside the sandbox, now starts Sandbox and says so once.

### Files that run later

Some workspace files are run later by your other tools, outside Gear Fifth's approvals and sandbox. A file-tool change to one of them is always a question, also under Auto, and a remembered answer never covers it (only `y` is offered); Sandbox, which asks nothing, refuses it with the same line. Under Auto, a command whose words name such a file is asked too. The question has one line saying why, starting `Runs later outside Gear Fifth:`; with `approval = "always"`, that line is the only difference. The list is short, because these files are rarely edited in everyday work:

| Place | Run by |
| --- | --- |
| `.vscode/tasks.json`, `.vscode/launch.json` | the editor: tasks, some when the folder opens, and debug launches |
| a `.husky` or `.githooks` folder | Git, as hooks |
| `.pre-commit-config.yaml` or `.pre-commit-config.yml` | pre-commit, on commit |
| `lefthook.yml`, `.lefthook.yml`, `lefthook-local.yml` and the same names ending in `.yaml`, `.json`, `.jsonc` or `.toml` | lefthook, from the Git hooks it installs, such as on commit |
| a `.devcontainer` folder, `.devcontainer.json` | development container tools, when the container is built or opened |
| `package.json`, only when the change adds or changes a `preinstall`, `install`, `postinstall`, `prepublish`, `preprepare`, `prepare`, `postprepare`, `dependencies` or `pnpm:devPreinstall` script | package managers, on install; npm runs `dependencies` whenever a command changes `node_modules` |
| `binding.gyp` | npm, which builds it with node-gyp on install |
| `.pnpmfile.cjs` | pnpm, on install |
| `.yarnrc.yml`, `.yarnrc`, and the `.yarn/releases` and `.yarn/plugins` folders | Yarn, on every command: these name or hold the Yarn program and its plugins |
| the `hooks` folder of a Git directory, and its `config` and `config.worktree` files, for example in a bare repository `site.git` | Git: hooks on commit, push and receive; commands that the configuration names |
| `package.yaml`, `package.json5` | pnpm, which reads them in place of `package.json` |
| every file of the Git configuration in effect for the repository that holds the file: the system file (`GIT_CONFIG_SYSTEM`, or `/etc/gitconfig`, Homebrew's, Apple's Command Line Tools' or Xcode's), yours (`GIT_CONFIG_GLOBAL`, or `~/.config/git/config` and `~/.gitconfig`), the repository's `config` and `config.worktree`, and every file they include with `include.path` or `includeIf`, whatever its condition, also one that does not exist yet | Git, which runs the commands that a configuration names: `core.fsmonitor`, `core.pager`, `pager.*`, editors, `core.sshCommand`, `core.askPass`, credential helpers, diff, merge and filter drivers, merge and diff tools, `gpg.program`, `hook.*.command`, aliases that start with `!`, and others |
| the folders that `core.hooksPath` and `init.templateDir` (its `hooks`) name in that configuration | Git, as hooks |
| a file that a command setting of that configuration names by a path, such as `core.fsmonitor = scripts/monitor.sh` or an alias `!scripts/deploy.sh` | Git, as that command |
| `.gitattributes`, the file that `core.attributesFile` names and `~/.config/git/attributes`, when the change selects a `filter`, `diff` or `merge` driver for more files; `.gitmodules`, when the new text has an `update = !command` or an `ext::` URL | Git, through the drivers and commands they select |

A Git directory is recognised by what it holds (`HEAD`, `objects` and `refs`), whatever its name; a file named `config` in a worktree kept inside a bare repository is an ordinary file. Git's configuration is read as Git reads it (continued lines, quotes, escapes) within Git's include depth of 10, at most 64 files and 256 KiB for one change (an include repeated adds nothing); a configuration that does not fit makes every change in that repository a question.

Places match at any folder depth and in any letter case, also when Gear Fifth starts inside one of them or below it, for example in `.husky`, in `.devcontainer/rust` or in `.vscode`: the workspace's own folders count, by the names they resolve to, so a workspace reached through a symbolic link counts by its real folders. A change is judged by the file that will run, whatever name the write uses: a file that a symbolic link leads to, directly or through a chain of links or a linked folder, counts as the place where the link sits, when the link is a place itself or lies inside a place folder. This holds for links in the places of every folder from the root down to the file (such as `.husky/pre-commit -> ../scripts/check.sh`, `.vscode/tasks.json -> ../shared/tasks.json` or a linked `.vscode` folder) and in the hooks folders of its repository (`.git/hooks -> ../scripts/git-hooks`, or one linked hook). It is judged when each change is prepared, so a link that a command made earlier in the same task counts. Places are looked up by name, so the size of the folders above a file does not matter; Gear Fifth lists only place and hooks folders, at most 4,096 entries for one change, and a change that would need more is asked. `package.json` is judged from the change itself: other edits, such as a new dependency or a `test` script, stay as quiet as before. Lock files, `pnpm-workspace.yaml` and the `.yarn/cache` folder are not on the list. A change that cannot be read as JSON but names one of those scripts, quoted or not and also when written with escapes such as `post\u0069nstall`, a `package.json` nested too deeply to read, or a file that changed since the action was prepared, counts as a script change. Commands are judged by the words they name, not by what they do: a program that writes such a file without naming it runs under Auto without a question, and on Sandbox a command in the sandbox can still write these files.

On Linux, the command view permits writes only to existing admitted regular files; new command output belongs in `TMPDIR`, and Gear Fifth's checked file tools can still create files. See [Linux isolation](LINUX_WINDOWS.md#linux-filesystem-contract) for the details.

## Ask, Auto and Sandbox

**Ask** is the default. Gear Fifth asks before every change or command, and commands run on this computer; the question offers `Yes` (`y`), `Yes, for this session` (`s`: the same action until exit) and `No` (`n`), so an identical action is not asked twice. `approval = "always"` in your configuration drops `s` and asks every time.

**Auto** runs commands on this computer, as Ask does, and asks only before destructive actions: what the fixed rules single out (see [destructive-action checks](CLASSIFIER.md)). Turn it on with `--auto` at the start, or with Shift-Tab or `/auto` in a session. It asks before:

- an action that cannot be undone: deleting or overwriting files that `/undo` cannot put back, discarding uncommitted work, rewriting Git history and the like;
- a change to files outside the folder, including installing software and changing settings outside it, such as `npm install -g`, `git config --global` or signing in with `gh auth login` or `docker login`;
- a command that names a protected file: keys, credentials, `.env` files, shell histories, Gear Fifth's own files such as the session log, Git's hooks and configuration (`.git/hooks`, `.git/config`), and files that other tools run later (see [Files that run later](#files-that-run-later)), also when it only reads them; and a command that installs Git hooks (`pre-commit install`, `husky`), sets a Git setting that runs a program (`core.hooksPath`, an alias that starts with `!`) or an install script of `package.json`;
- what reaches other computers: pushing, publishing, deploying, cloud and remote changes, and sending data with a request that writes, such as `curl -X POST`, `nc` or `mail`;
- each MCP call, unless you allowed that tool (see [when MCP tools can be used](MCP.md#when-mcp-tools-can-be-used)).

Everything else runs without a question: builds, tests, installs into the folder, file edits, reading web pages. Its one real risk: a program the rules do not know, such as what `make` or `npm run` starts, runs without a question and can change anything you can change, inside the folder and outside it. Use Auto where your work is committed or backed up, or use Sandbox. The workspace saves that let `/undo` put files back are taken before risky commands, as on Ask.

**Sandbox** runs everything without a question, with every command inside the OS sandbox. Turn it on with `--sandbox` at the start, or with `/sandbox` in a session. Commands can change files only in the folder, their own temporary folder and the sandbox's cache; protected files and folders stay hidden or closed, and `.git` stays closed, so Git does not run. On Linux, commands can change existing files in the folder in place, but cannot create, rename or delete them; such a command says so in one line, and Ask or Auto runs it on this computer. The network is on, so a command can download and upload; `network = false` in `[isolation]` turns it off. What the sandbox cannot hold is refused instead of asked, with the line `Sandbox asks nothing, so this was not done. Switch to Ask or Auto (Shift-Tab, /ask or /auto) to be asked first.`: an MCP call (unless `trusted_tools` allows that tool), a change by the file tools to a file that another tool runs later, and stopping a background job that runs outside the sandbox. The browser and extension tools are off. Strict mode has nothing to ask twice there; `/strict` says so.

Shift-Tab switches between Ask and Auto, and from Sandbox back to Ask; Sandbox is turned on only by name. The status line under the message box shows `ask`, `auto` or `sandbox`, and each switch prints one line that says what it allows, for example:

```text
Auto: runs on this computer without asking, except before what cannot be undone, changes outside this folder or to protected files, and what reaches other computers. A program the rules do not know, such as what `make` or `npm run` starts, can change anything you can.
Sandbox: runs without asking inside the workspace sandbox, with the network on. This includes deleting files in this folder; protected files and .git stay closed. Only MCP tools in trusted_tools run, and the browser is off.
Ask: asks before every change or command. Commands run on this computer again, without the sandbox.
```

Sandbox uses the sandbox the session started with (`[isolation]` in your configuration, which can be read-only), or else the workspace profile with the network on. Before Sandbox is confirmed, the sandbox runs its self-check. If this computer cannot provide it, Sandbox is refused with one line that says why, for example `Sandbox is not available: the sandbox failed its self-check (...). Still on Ask.`, and nothing changes. `/ask` asks as the session asked on Ask before, every time when `approval = "always"` is written in your configuration.

Settings and sessions saved before Sandbox existed map to the three permissions: Auto with OS isolation, and Ask with OS isolation (`--sandbox`, or `[isolation]`), are Sandbox; Ask on this computer stays Ask; `approval = "auto"` without OS isolation, refused before, is Auto. A session never leaves the sandbox it ran in by itself.

Resuming a session takes its last switch, or how it started when it has none. It never asks less often or isolates less than that, nor than an approval or isolation written in your configuration, and a line says so when they differ, for example `This session was last set to Auto; your configuration asks for Ask every time; using Ask every time`. A session that ran in the sandbox resumes on Sandbox, whatever its approval, after the same self-check, and prints the Sandbox line; a session on Auto resumes on Auto and prints the Auto line. When the self-check fails for a session that switched into the sandbox during the session, it continues on Ask with the isolation it had before, and one line says why, for example `Sandbox is not available: the sandbox failed its self-check (...). This session continues on Ask, with commands on this machine (no sandbox).`; a JSON run stops instead. That fallback is recorded in the journal as a `policy_changed` event by `system`, so the session resumes on Ask from then on. Sessions saved by Gear Fifth 0.2.0 asked every time by default, and resume that way; `--auto` or `/auto` switches them to Auto.

Forking a session takes the switch in force when the forked task ended, held to the same rules. It also never asks less often or isolates less than the session does at the moment of forking, so a switch made after that task counts too, and a line says so, for example `The session was on Auto after this task and is on Ask now; using Ask`.

The desktop app, the VS Code panel and ACP editors offer Ask, Auto and Sandbox, each with one line that says what it does; the app shows Auto, the one that asks least on this computer, in its warning colour. A session that opens on Auto or on Sandbox, new or resumed, shows its line before its first task. `/ask`, `/auto` and `/sandbox` answer there with their line too.

What the saved session can and cannot change: the journal decides the approval and isolation a resumed session starts with, within the limits above. The built-in default is not a limit: with no `approval` written in your configuration, a session whose journal says it was last on Auto resumes on Auto and prints the Auto line. This is deliberate, so that Auto survives a resume. The journal cannot take a session out of the OS isolation that your configuration selects, turn the network on in a sandbox whose network your configuration turns off, or skip the self-check. The journal is your own file in `~/.gearfifth`: file tools refuse it in every position, the sandbox denies it to commands, and under Auto a command that names it is asked; a program the rules do not know can still change it under Auto. To hold every resumed session to Ask, write `approval = "remember"` or `approval = "always"` in your user configuration; a session that ran in the sandbox still resumes on Sandbox.

A switch applies to the commands prepared after it, including hooks and language servers. Running [background jobs](BACKGROUND_JOBS.md) keep the isolation they started with until they end, and answers given with `s` are forgotten. With the network off in the sandbox, `web_fetch` is not offered. The browser is refused in the OS sandbox, also when the model reaches the browser's server (`[browser] server`) through the `mcp` tool; a refused browser call and the browser's line in `/status` say in one line that Shift-Tab, `/ask` or `/auto` makes it usable. No switch happens while a task runs or a question is open; the status line says so for a few seconds instead.

Only you can switch: the model, tool results, hooks and project files cannot. Each switch is recorded in the session journal as a `policy_changed` event with the new `approval` and `enforcement`, and the `previous` ones.

## macOS profile

The executor invokes `/usr/bin/sandbox-exec` by absolute path, using a deny-by-default profile. It passes workspace, scratch and toolchain roots as profile parameters, so path text can never become part of the profile's code. Startup probes the exact profile before reporting the session as isolated. Every child inherits the profile.

Readable paths include the workspace, a private temporary directory, standard system binaries and libraries, Apple developer tools, `/Library/Frameworks` (where python.org installs Python), Go's own installer at `/usr/local/go`, Homebrew and MacPorts programs and libraries, Homebrew's OpenSSL configuration, Nix's store, and the [toolchain folders](#toolchains). `/private/etc/hosts` is readable so `localhost` resolves. There is no blanket read grant for the home directory, global temporary directories, the rest of `/private/etc`, or `/System/Volumes/Data`. Metadata queries are allowed more broadly so programs can inspect paths. `TMPDIR` and the cache variables are set before the command is fingerprinted and approved; the executor refuses a command missing that preparation. When the command starts, `TMPDIR` names a new folder of its own next to that scratch folder, in the session's sandbox folder, and its profile opens only that folder, so an approved action stays the same action each time it runs.

Workspace-write permits changes inside the canonical workspace. Both modes permit changes in the command's own temporary folder. The workspace and that folder themselves cannot be renamed or removed by the command, and the workspace cannot be `/`. Known credential and configuration names are excluded at every directory depth: `.git`, `.gearfifth`, `.ssh`, `.aws`, `.env*`, `.npmrc`, `.netrc`, `.git-credentials`, `.pypirc`, `.docker`, `.kube`, `.gnupg`, `.config`, `.azure`, `.pgpass`, `.my.cnf`, `.s3cfg`, `.boto`, `.vault-token`, `.terraform.d/credentials.tfrc.json`, `.local/share/keyrings`, shell and REPL histories (`.*_history`, `.zhistory`, `.histfile`, `.zsh_sessions`, `fish_history`), private-key names, `.pem`/`.key` files, files named `credentials`, `credentials.toml` or `credentials.json`, and `pip.conf`, `pip.ini` and `etc/npmrc`. Cargo's configuration and saved tokens are excluded as well, in `~/.cargo` and in a Cargo home that `CARGO_HOME` names, and so is `~/Library/Keychains` when it lies inside the workspace. Seatbelt matches these names against the path the kernel reports for the opened file, which uses the names stored on disk, so another spelling of a protected name is refused too. bubblewrap exposes workspace files one by one under their stored names, so a protected file is absent inside the sandbox under any spelling.

These exclusions are intentionally strict. Commands that read Git configuration, `.env.example`, public PEM files other than the certificate bundles below, or Cargo configuration fail in the sandbox; when a failed command shows such a refusal, Gear Fifth adds one line to its result that names the file and says what to do, and shows it under the command's step, for example `[Sandbox: ~/.cargo/config.toml stays closed to commands here, because files with that name can hold credentials or tokens. Switch to Ask or Auto (Shift-Tab, /ask or /auto) to run it on this computer.]`. File tools can still read allowed `.env.example`/`.env.sample` files through their own checks. A denied command never gains more access by itself.

With the network on, the default, IP connections and name lookups (through the system resolver's socket) are allowed; other Unix sockets and Mach services stay closed, except the one that checks certificates for the Security framework (`com.apple.trustd.agent`), which Go, Swift and pip ask. Commands then also read, and only read, the public certificate bundles that TLS clients use for their trust store, although `.pem` names are otherwise closed: `/etc/ssl/cert.pem` and `/etc/ssl/certs`, which curl, Git and Python read; Homebrew's, under `/opt/homebrew/etc` and `/usr/local/etc` (`ca-certificates`, each `openssl*` folder's `cert.pem` and `certs`, `libressl` and `gnutls`), which Homebrew's Python and OpenSSL read; MacPorts' and python.org's Python's, each with the file its link names; and certifi's `cacert.pem` wherever commands may read, as in a virtual environment of the workspace or pip's own. Sandboxed commands run Git with `GIT_CONFIG_NOSYSTEM=1`, because Homebrew's Git stops when it cannot read its system configuration, which stays closed. With `network = false`, IP connections and local Unix sockets are denied, and name lookups other than `localhost` fail. Provider HTTP requests run in Gear Fifth itself, outside the command sandbox; the model still needs its configured provider connection.

## Toolchains

Commands in the sandbox may read and run installed toolchains, never change
them. In the home folder, these folders open when they exist, and nothing else:
`~/.local/share/uv/python` and `~/.local/share/uv/tools` (uv's Pythons and
tools), `~/.local/bin`, `~/.local/pipx` and `~/.local/share/pipx`, `~/.pyenv`,
`~/miniconda3`, `~/miniforge3`, `~/anaconda3`, `~/mambaforge`, `~/micromamba`,
`~/opt/anaconda3` and `~/opt/miniconda3`, `~/.rustup` and `~/.cargo`, `~/go/bin`
and `~/go/pkg/mod` (Go's installed commands and module cache) and `~/sdk` (Go
versions from golang.org/dl), `~/.nvm`, `~/.volta`, `~/.fnm`,
`~/.local/share/fnm` and `~/Library/Application Support/fnm`, `~/.bun`,
`~/.deno`, `~/Library/pnpm` and `~/.local/share/pnpm`, `~/.cache/node/corepack`,
`~/.sdkman/candidates`, `~/.asdf`, `~/.local/share/mise`,
`~/Library/Java/JavaVirtualMachines` and `~/.jdks`, `~/.rbenv`, `~/.rubies`,
`~/.gem`, `~/Library/Developer/Toolchains`, `~/.ghcup`, `~/.elan` and
`~/.dotnet`.

A toolchain installed elsewhere opens in two ways. When you pass its own
variable to commands with `[shell] pass_env`, the folder it names opens like the
default one: `CARGO_HOME`, `RUSTUP_HOME`, `GOROOT`, `GOPATH` (its `bin` and
`pkg/mod`), `GOMODCACHE`, `UV_PYTHON_INSTALL_DIR`, `UV_TOOL_DIR`,
`UV_TOOL_BIN_DIR`, `PYENV_ROOT`, `PIPX_HOME`, `PIPX_BIN_DIR`, `NVM_DIR`,
`VOLTA_HOME`, `FNM_DIR`, `BUN_INSTALL`, `DENO_INSTALL`, `PNPM_HOME`, `SDKMAN_DIR`
(its `candidates`), `ASDF_DATA_DIR`, `MISE_DATA_DIR` and `JAVA_HOME`. Or list the
folder in your user configuration:

```toml
[sandbox]
toolchains = ["~/tools/zig", "/opt/toolchains"]
```

A folder never opens when it is the root folder, your home folder or a folder
that holds it, or a protected folder such as `~/.ssh`, `~/.config` or
`~/.gearfifth`; a listed one of these stops the sandbox's self-check with a line
that says which and why. Inside every toolchain folder, files with a protected
name stay closed, as anywhere else.

When a command fails because the sandbox refused something, Gear Fifth adds one
or two lines to its result, and shows them under the command's step. A program in a folder that is not open says, for
example, `[Sandbox: commands here cannot open ~/tools/bin/zig. Outside this folder they read only system programs and known toolchains. If it belongs to a toolchain, add the toolchain's folder to [sandbox] toolchains in ~/.gearfifth/config.toml; otherwise switch to Ask or Auto (Shift-Tab, /ask or /auto) to run it on this computer.]`.
Where `network = false` turns the sandbox's network off, a command that needs
the network says
`[Sandbox: commands here have no network, so this one could not connect. Switch to Ask or Auto (Shift-Tab, /ask or /auto) to run it on this computer.]`,
also when the command ended with 0, as one piped into `tail` does. In a session
whose commands have no network, the model is also told to say so when a command
needs it, and how to run it, instead of working around a missing package.
Git says
`[Sandbox: Git cannot run here, because the folder's .git and Git's settings stay closed to commands in the sandbox: they can hold credentials, and Git's hooks run later outside the sandbox. ...]`.
The lines are added to shell results; a background job's output does not carry
them.

### Caches

Commands keep their caches in one folder per workspace that Gear Fifth makes in
your cache folder: `~/Library/Caches/gearfifth/sandbox/` on macOS, and
`$XDG_CACHE_HOME/gearfifth/sandbox/` (by default `~/.cache/gearfifth/sandbox/`)
on Linux, readable only by you. Gear Fifth points the toolchains at it with
their own variables: `XDG_CACHE_HOME`, `UV_CACHE_DIR`, `PIP_CACHE_DIR`,
`npm_config_cache`, `YARN_CACHE_FOLDER` and `GOCACHE`, and on Linux, where
commands cannot create files in the folder, also `CARGO_TARGET_DIR`,
`PYTHONPYCACHEPREFIX`, `RUFF_CACHE_DIR` and `MYPY_CACHE_DIR`. With the network
on, package downloads go there too: `GOMODCACHE` and `GOPATH` for Go (Go keeps
its checksum database's state in `GOPATH/pkg/sumdb`), and `CARGO_HOME` for
Cargo's registry and Git checkouts. So `go install` without `GOBIN` and
`cargo install` put programs in the cache folder too, and Cargo reads no
settings or saved tokens from `~/.cargo`, which stay closed anyway. Without the
network, commands read the module caches in `~/go/pkg/mod` and `~/.cargo` as
before. These replace values that `[shell] pass_env` passes. The folder lasts between commands and
sessions, so builds stay fast; delete it at any time. It is never a cache that
commands outside the sandbox use, such as `~/Library/Caches/go-build` or
`~/.cache/uv`: a sandboxed command could leave a changed build result or
package there, and a later command outside the sandbox would run it. One
workspace's commands cannot read or change another workspace's cache. Files
with protected names may be written inside the cache folder (uv, for one,
writes a `.git` file in its cache), but a protected file elsewhere cannot be
linked, copied or pointed to from it. When Gear Fifth cannot make the cache
folder, commands use one in the session's temporary folder, for that session.

## File tools and cancellation

File tools resolve targets inside the workspace, reject protected paths, and require an observed whole-file hash before replacing an existing file. Edits fail if the file changed before execution. An edit's old text must match one place exactly, or, when it matches nowhere exactly, one place once line ends, trailing whitespace and quote styles are set aside; the approval shows the diff against the file ([edits that allow small differences](MODELS.md#edits-that-allow-small-differences)). Reads return 200 lines unless the model asks for a range, up to `file_read_max_lines` (2,000 by default). A file over `limits.file_read_max_bytes` (256 KiB by default) can still be read as a line range with `start_line` and `max_lines`, and `grep` searches it. Both stream the file: a read scans at most its first 256 MiB, and one search scans at most 256 MiB of such files in total, then reports that its limit was reached. A `grep` with `literal=false` is first compiled in a separate process, stopped when it needs more than 64 MB or 1 second of processor time (a wait for the processor on a busy computer does not count), because the regex module builds counted repeats such as `a{1000000000}` out, however they are written; such a pattern is refused with a line that says so, and nothing is searched. Lines end at a line feed; a line longer than 1 MiB is shortened. This holds for files of every size: a form feed, a lone carriage return or a Unicode line separator (U+2028) stays inside its line, so `read` and `grep` number a file the same way before and after it grows past the whole-file limit. Such a partial read does not count as reading the file, and a file over the limit cannot be edited. Reads and mutations open directory components without following symlinks and use the resulting parent handle for the final read, rename or unlink. A parent-directory symlink swap cannot redirect the operation to an outside path. New files use exclusive creation; replaced files retain their permissions. A new file's folder must already exist: file tools create files, not folders, and say so when the folder is missing. File data and directory entries are synced when a mutation succeeds. A file that changes, disappears, becomes unreadable or is replaced by a folder or a link between the question and the answer is not changed, and the model is told why. If Gear Fifth is killed while it writes a file, the file keeps its earlier content; a temporary file named `.gearfifth-write-` followed by 32 hexadecimal digits may remain in the same folder. The next write that Gear Fifth makes in that folder removes it once it is a minute old and no write holds it; you can also delete it. A tool call whose arguments nest more than 64 levels deep is refused before anything runs, as model replies with deeper arguments already are.

Protected paths for file tools and search are `.git`, `.gearfifth`, `.ssh`, `.aws`, `.azure`, `.npmrc`, `.netrc`, `.git-credentials`, `.pypirc`, `.pgpass`, `.my.cnf`, `.s3cfg`, `.boto`, `.vault-token`, `.docker`, `.kube` and `.gnupg`; `.env` files other than `.env.example` and `.env.sample`; `.pem` and `.key` files and private-key names other than `.pub` files; shell and REPL histories; files named `credentials.json`; the credential stores `.config/gh`, `.config/gcloud`, `.config/hub`, `.config/glab-cli`, `.config/github-copilot`, `.config/git/credentials`, `.config/rclone`, `.cargo/credentials`, `.cargo/credentials.toml`, `.terraform.d/credentials.tfrc.json` and `.local/share/keyrings`; and your own `~/Library/Keychains`. `.git` and `.gearfifth` count in the workspace's own folders too, as every other protected name does: a workspace that is, or lies in, a `.git` folder or `~/.gearfifth` is a protected folder (see below). The only workspaces inside the state folder are Gear Fifth's own staged copies for team subagents, the folders named `workspace` under `~/.gearfifth/sessions/teams`. A folder named `Library/Keychains` inside a project is an ordinary folder. A store is protected even when the workspace is the folder that holds it, for example `~/Library`. Names are compared the way a case-insensitive file system compares them: after Unicode NFKC normalization and case folding, so `.SSH` and `.ssh` spelled with a long s (U+017F) are refused like `.ssh`. File tools also check each existing folder and file of a path under the name its folder stores on disk, so any other spelling that the volume accepts for a protected name is refused as well. Ordinary files still open through such spellings, for example `readme.md` for `README.md` on the default macOS volume.

The file of saved keys, `~/.gearfifth/credentials.json`, is covered twice, by the folder name `.gearfifth` and by the file name `credentials.json`: file tools and search refuse it under any spelling and through a symbolic link, the Seatbelt profile denies reading, copying or linking it, also when the workspace is the home folder, and bubblewrap does not mount it. A command that runs on the host after your approval runs as you and can read it, as it can read any of your files; its approval names it under "Gear Fifth or Git data".

Without `--workspace`, Gear Fifth does not start in the home folder, in `/`, in a folder that contains the home folder, or in a protected folder or a folder inside one, such as `~/.aws`, `~/.ssh` or `~/.config/gh`. In a terminal it says in two lines where you are and what working there means, for example `You are in your home folder. Gear Fifth can read the files in it without asking.` and `Changes and commands still ask first; keys and credentials stay closed.`, and asks `Work in this folder? [Y/n]`. Enter or `y` starts there, as `--workspace` with that folder does; `n`, Esc or Ctrl-C leaves with `Not started. cd into a folder first, or run: gearfifth --workspace FOLDER`. Keys typed before the question do not answer it. Without a terminal, with `--json` or with a task on the command line, it stops with a message that starts `Not starting in` and ends with an example: `gearfifth --workspace ~/projects/site "your task"`. `--workspace` without a folder says that it needs one, with the same example. A folder chosen with `--workspace` starts with one warning line. For a home or wider folder the warning says that reads inside the workspace run without approval and only protected paths stay closed. For a protected folder it says that file tools and commands refuse every path in it: protected names count in the workspace itself and in the folders above it, so its files stay refused.

Search loads `.ignore`, `.gitignore` and in-workspace `.git/info/exclude` through bounded regular-file reads without following symlinks. `.ignore` takes precedence over Git rules; deeper directories override ancestors within each category. Ancestors outside the workspace, global Git configuration and worktree Git-directory pointers are not loaded. Unsafe, unreadable, malformed or oversized ignore files fail the search instead of silently discarding exclusions. Each ignore file is limited to 64 KiB, and one search loads at most 1 MiB and 8,192 lines of rules. Traversal stops after 10,000 entries (including ignored entries) or 64 directory levels; result truncation is reported.

Hash checks detect stale edits; they are not a lock against a separate program continuously changing the same file. A file already deliberately hard-linked into an allowed read root is part of that root's readable data. The harness cannot identify arbitrary secrets from their contents. Treat repository contents returned to a provider as data shared with that provider.

Commands run in dedicated Unix process groups. Timeouts, cancellation, and dropped foreground callers terminate the group and reap the command, including ordinary background children. Explicit [background jobs](BACKGROUND_JOBS.md) have a separate supervisor, the same approved timeout and exact sandbox wrapper, and temporary-directory leases that survive client exit. Cancellation targets the supervisor's job marker. A job whose supervisor was stopped is still found by what the supervisor recorded, and stopping it signals only processes proven to be the job's (see [background jobs](BACKGROUND_JOBS.md)). Deliberately escaped process groups and machine crashes remain outside the cleanup guarantee, and so does a command or hook running when Gear Fifth itself is killed outright (SIGKILL): it keeps running without its time limit, and a resume reports its outcome as unknown; in the Linux sandbox, bubblewrap ends it with Gear Fifth. Seatbelt restrictions continue to apply to descendants even if they detach.

## Verification

On macOS, `tests/python/test_execution.py` runs real Seatbelt commands: workspace-write and read-only scope, writes outside the workspace, protected names, shell histories and credential stores, Homebrew OpenSSL configuration reads, and `localhost` resolution with the network off. `tests/python/test_core_approval.py` switches a session between Ask, Auto and Sandbox with real isolation, including background jobs that started before a switch, and checks that a failed self-check changes nothing; `scripts/ui_cli.py` does the same with real keys. `scripts/features_cli.py` checks through the CLI that Sandbox uses the platform's backend (Seatbelt or bubblewrap) and that resume keeps it. `tests/python/test_approval_modes.py` checks what Auto asks about on this computer, and that Sandbox asks nothing and refuses what its sandbox cannot hold. On Linux, `tests/python/test_linux_isolation.py` checks bubblewrap. The gate runs these Linux checks when the system has bubblewrap 0.12.0 or newer and allows unprivileged user namespaces, and skips them with the reason otherwise. `scripts/check_linux_isolation.py` runs them in a container where they must run; see [Linux isolation](LINUX_WINDOWS.md#checks).

`tests/python/test_sandbox.py` runs real toolchains under Seatbelt in small
offline projects: a venv on a Python that uv installed, `uv run`, venvs on the
Homebrew, system and python.org Pythons, `node`, `npm test` and `npx` of a local
tool, `cargo build` and `cargo test` offline, `go build`, `go test` and `go vet`
with a module from the module cache, `make` with the C compiler and common shell
tools; each is skipped when its toolchain is not installed. It also tries, from
inside the sandbox, to read made-up secrets at the places where real ones live,
also inside the toolchain folders that open, to write outside the workspace and
the cache, to change a toolchain's files, to link or copy a protected file into
the cache and to reach the network.

Gear Fifth maintains its own small Seatbelt profile; the tests above check its syntax and its behaviour on the platform.
