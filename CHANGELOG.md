# Changelog

All notable changes to Gear Fifth are recorded in this file.
The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/).
Versions released from this repository have a Git tag of the form `vX.Y.Z`.

## [Unreleased]

### Added

- **Timelines opens directly from a draft.** Click **Timelines** above the
  terminal composer or in the desktop top bar. You can inspect a checkpoint,
  choose **Changes since parent** to review its saved edits, and return to your
  draft at the same cursor position.
- **Find checkpoints in both clients.** Search the graph by title, branch or
  exact checkpoint number. Terminal Timelines expands on wide screens and
  lets you follow a parent, read a branch's full result summary and copy a text patch.
- **Jump to the work that needs attention.** Terminal Activity opens the most
  recent failure in the current view. The desktop Plan panel shows the current
  task and operation and links directly to a running step or pending approval.
- **Activity in the desktop app.** The work panel's first tab lists every step of
  the agent with its time and outcome, live and in reopened sessions. Pause the
  task after the running step, run one step, resume it, or send a note about a
  step; find steps, open the last failure, and go from a step to its place in the
  conversation.
- **Jobs stay current while the agent works.** The desktop app lists background
  commands, their times and their output during a task, and can stop one.
- **Work panel: find, cite, resize.** In the desktop app, `/` finds a changed
  file by its path, **Add this line to draft** puts a changed line with its file
  and number into your message, a long plan has a shortcut to the step in
  progress, and the panel's edge moves with the arrow keys.
- **The Activity panel.** The main view follows each model request, file read,
  edit, command and approval in chronological order. Scroll to review earlier
  steps while the agent works. Click a step or press Enter for details. Ctrl-G
  or F3 focuses the timeline, Home selects the first step, and End resumes
  following the latest. The panel shows approval wait times, plan completion
  and recorded outcomes. Session keeps separate entries for attempts with
  the same title. F2 toggles the panel, including on narrow terminals.
- **Main chat loading indicator.** Three dots pulse beside the current action.
  The label stays in place as they move. The pulse also works in monochrome
  and on ASCII terminals, and pauses when a question needs your attention.
- **Expandable edit previews.** Click the line count under a diff to see all
  its recorded changes. Ctrl + letter O expands or folds step output from
  either pane.
- **It looks ahead.** From this folder's last 200 tasks the panel learns how
  long each command usually takes and what usually comes next, says when you
  will be needed as a range, and keeps score of how often that was right; with
  too little history it says so instead of guessing.
- **Hold, step and stop points.** From the panel you can hold the task after
  the running step and let it go on, let it take one step at a time, and set
  rules that hold it: before the next command, before a change to a file or a
  folder, when a test run fails twice, at a fence on how far a step may reach,
  when too many files are untested, when it is slipping or going in circles,
  before something new, and at a time, step or context budget. A hold is not a
  question and never counts as a no; Esc still stops a held task.
- **Watches and notes.** A watch tells you when a file is read or changed, a
  command passes, fails or ends, or a step runs longer than usual. A note about
  a step reaches the agent as a correction.
- **Outside the panel.** The terminal's tab title, its progress report (where
  the terminal has one) and one bell when you are away show how a task goes
  while you are in another tab.
- **Sandbox**, a third permission next to Ask and Auto (`--sandbox`, `/sandbox`):
  it asks nothing, and
  every command runs in the OS sandbox with the network on. Only the project
  folder can change and protected files stay hidden. On Linux, commands in the
  sandbox still cannot create, rename or delete files in the folder.
- **Zoom in the desktop app.** View → Zoom In, Zoom Out and Actual Size
  (Cmd/Ctrl+=, Cmd/Ctrl+− and Cmd/Ctrl+0) and Settings → Zoom make the whole
  window larger or smaller in a browser's steps, from 67 % to 200 %; 100 % is the
  app's usual size. The app keeps the zoom between starts.
- **The desktop app's sidebar lists the folder's sessions** under Today,
  Yesterday, Previous 7 days and Older, newest first, with the open session
  selected and a running one marked by a small turning gear. It has a New session
  row (Cmd/Ctrl+N), search (Cmd/Ctrl+F) and a folder menu with the folder's full
  path.

### Changed

- **Long sessions keep more of your latest corrections.** When shortening a
  long request, Gear Fifth keeps the opening and the latest text, giving
  corrections priority. If a summary request is too large, it can retry once
  with shorter tool excerpts. An automatic summary replaces history only when
  the rebuilt conversation is smaller in bytes. [Context and compaction](docs/USAGE_ACCOUNTING.md#context-and-compaction)
- **Context sizing includes new tool definitions and reply space.** The next
  request's estimate accounts for a growing system prompt or tool list after
  a metered reply, including after resume. It also reserves the output limit
  the selected provider actually sends.
- **The terminal draws a change as the app does:** "Edited path +N −M", old and
  new line numbers, red and green bands with the changed words marked, syntax
  colours, wrapped lines and "⋯ N unchanged lines", in steps, the approval
  question and `/details changes`.
- On a light terminal, all of the terminal's own colours come from a light set
  that reads on white.
- **Ask, Auto and Sandbox are called permissions** wherever you read them:
  help, `/help`, `/status`, the status line and the app. Plan, Build, TDD and
  Docs stay modes. `/mode ask` and `--mode ask` change nothing and say that Ask
  is a permission (`/ask` or Shift-Tab); a session saved in the old read-only
  Ask mode still opens in Plan.
- **One set of answers to an approval question** in the terminal, the app, the
  VS Code panel and ACP editors: Yes (y), Yes, for this session (s) and No (n),
  with d for the full details. With strict checks on, the second question says
  what its Yes does: Yes, run it; Yes, change it; Yes, create it.
- **One word, provider, for where the model comes from:** `connect [PROVIDER]`,
  `--provider`, `--endpoint` (the provider's address), `--api-key-env` (the
  variable that holds the provider's key) and `/status`.
- The app's `/` menu and command palette leave out `/connect` and list each
  action once; its shortcut list is grouped by where the keys apply.
- **The terminal shows code changes.** An edit's change shows under its step:
  numbered lines, removed in red with "-", added in green with "+", changed
  words marked. Folded, it shows the change itself with one line around it;
  Ctrl-O shows more. Plain output and one-shot runs show the same numbered
  lines, and the approval question shows them the same way, plain output
  included, with changed words marked. A change the
  approval question just showed is not shown twice. `/details changes` lists each changed file with its
  +N −M and numbered diff instead of raw data, and the end-of-task line names
  how many files changed and how many lines were added and removed.
- **The desktop app keeps a task's changes in view.** Each edit shows its
  counts and first rows under the task's line, as the terminal does; `… +N
  lines` or Ctrl+O opens the whole diff. Diffs show old and new line numbers in
  two columns and the unchanged lines between changes in words ("39 unchanged
  lines"); the Changes view keeps whole folder names and a deleted file shows
  its own path with a Deleted mark.
- **A task's lines count one thing, in the same words, in every client:** the
  files Gear Fifth edited ("Edited 3 files and ran 1 command", "3 files edited
  +15 −5"). What a command changed is not counted there; the Changes view and
  `/details changes` say so only when a command ran, and with Git point to the
  working tree, which shows every change Git sees. An approval card names its
  one file and its counts once.
- **The same keys mean the same thing in the terminal and the app.** In the
  app, Ctrl+O (⌃O on a Mac) expands or folds the output of steps, Ctrl+J is a
  new line, and Ctrl+C stops the task or clears the draft, as in the terminal.
  The app's own actions moved on Linux: Open a folder to Ctrl+Shift+O, the
  work panel to Ctrl+Shift+J, Copy to Ctrl+Insert (Ctrl+C still copies
  selected text); on a Mac they stay ⌘O, ⌘J and ⌘C.
- **Saved sessions open with options.**
  `--continue` (`-c`) opens this folder's newest session, `--resume ID` (`-r`)
  the one an ID names, and `--resume` alone opens a list of the folder's
  sessions with their titles and when each was last used; both take a task
  after them. `--fork-session`, with either, starts a new session from a copy.
  `/resume` opens the same list inside a session and switches to the chosen one
  (not while a task runs). `--auto`, `--sandbox` and `--strict` work with all
  of them.
- **Downloads work in Sandbox.** With the network on, the sandbox reads the
  system's and the package managers' public certificate bundles, so `https`
  downloads (`curl`, `npm`, `uv`, `git` and the like) work, and Go's and Cargo's
  download caches move into the sandbox's own cache folder.
- **`gearfifth connect` is the one way to choose a model.** It finds model
  servers on this computer, names installed ones that are not running with how
  to start them, and can look again; it connects a hosted service with the key
  already in its variable (no key saved) or a saved key (use it or paste a new
  one); "Another server address" also takes a runtime's name, such as
  `ollama`; and it checks the settings file before asking anything.
- **The desktop app has its own icon**: Gear Fifth's gear in the terminal's
  blue on a dark rounded tile, drawn for each size, in the Dock, the app
  switcher, its windows and its notifications. On macOS the app names itself
  "Gear Fifth" rather than Python.
- **Auto runs commands on this computer** and asks only before destructive
  actions: what cannot be undone, changes outside the project folder, protected
  files, and effects outside this computer (pushing, publishing, deploying,
  sending data, raw connections, mail and sign-ins). A program the rules do not
  know, such as a build script, runs without a question. Shift-Tab switches
  between Ask and Auto; Sandbox is turned on only by name.
- `--approval`, `--sandbox VALUE` and `--sandbox-network` are replaced by
  `--auto` and `--sandbox`. Old forms keep their meaning and say once what to
  use; `--sandbox read-only` stops with a line that points to `--mode plan`.
- **`/details` is the one command for what happened.** Alone it shows what the
  last task did and its steps by number; `/details N` shows a step in full with
  what the sandbox refused; `/details changes` shows the recorded file changes.
  `/strict` sits next to `/ask` and `/auto` in `/help`, and `--subagents` says
  in plain words what it does.
- **Plan answers questions too.** It answers a question directly and gives a
  short numbered plan for a task; its message box says "Ask a question or
  describe a task to plan…". With a model that cannot use tools, Plan answers
  from the conversation only and says so once.
- **One name for the agents Gear Fifth starts: subagents.** `--subagents` (was
  `--helpers`) lets it start read-only ones; `/team` runs subagents that each
  change their own files and propose the result; saved setups in
  `.gearfifth/agents/` are custom subagents, listed by `/agents`, with
  `kind = "team"` (was `"worker"`; the default `"subagent"` was `"helper"`);
  `/to NAME MESSAGE` messages one. Renamed settings and fields:
  `teams.max_subagents` (was `max_workers`), `model_roles.subagent` and `team`
  (were `helper` and `worker`), the protocol's `open.subagents` (was `helpers`)
  and `steer.subagent` (was `worker`). Old names are still read, and the session
  says once, for example "--helpers is now --subagents."
- **Fewer commands.** `/plan` switches to Plan mode, as `/mode plan` does; the
  task plan stays drawn in the conversation and in the app's Plan tab. `/strict`
  turns strict checks on or off. `/status` also lists language servers, hooks,
  the browser, skills and the context estimate. `/details logs` and
  `/details context` show saved command output and what fills the context,
  `/artifacts PATH` previews a file, and `/undo 1 conversation` takes the last
  task out of the conversation.
- **Docs mode is turned on and off with `/docs`.** `/docs` shows what it would
  read and asks once before it makes the private index, then answers with
  numbered sources; `/docs` again goes back to the mode you were in. `/docs` is
  in every session's help and `/` menu, `/docs status` shows the index's
  details, and in the desktop app you type `/docs` in the message box, whose
  "Leave docs mode" button does the same as `/docs` off. `/mode docs`,
  `--mode docs`, `mode = "docs"` in a settings file and a protocol or ACP
  request for docs mode leave the session in its usual mode and say once "Docs
  mode is now turned on and off with /docs."; a session saved in docs mode
  resumes in the mode it came from.
- **The desktop app has Gear Fifth's own look.** The gear is its mark and its
  working sign: it pulses on the working line, as in the terminal, and turns on
  running steps and sessions. The accent is the terminal's blue, and the start
  screen asks "What needs doing in FOLDER?".
- **Plainer words.** The terminal's status line, the app's message box and a
  task's outcome line give the context as "3.4k of 1M tokens", and `/status`
  and `/details context` say what that count means. A question waiting for you
  reads "Waiting for your answer" everywhere, also in the app's notification.
  The desktop app has one size control, Zoom: a text size saved earlier becomes
  the zoom once (small 90 %, large 110 %), unless a zoom was already saved.
  `/help`, `/status`, `/strict` (now on or off), `connect`, `plugins` and
  `gearfifth-app --help` say things more plainly, and a stopped first start
  says one line.
- **The desktop app is calmer and easier to read.** All its text meets the
  contrast and size rules in both themes; the message box has one quiet edge and
  send is its only strong control; an approval shows the change count at the
  diff's edge; a new session is named by its first message as soon as it is
  sent; a stop reads "Stopped by you"; and "N files changed" under a reply opens
  the Changes view.
- `gearfifth export` names the permissions in today's words (Permissions: Ask;
  Sandbox, writes only in this folder) and the wider Yes a question offered.
- `gearfifth export --help` warns that an export keeps secrets that a command
  printed or a file held.
- The start line "From this project: …" also counts the project's custom
  subagents, for example "AGENTS.md, 3 skills and 2 custom subagents".
- The gate (`scripts/check.sh`) also runs `scripts/approval_cli.py` and
  `scripts/strict_cli.py`, so it has 16 stages.

### Removed

- `gearfifth resume` and `gearfifth fork`: each now says in one line what to
  type instead (`gearfifth --resume ID`, `gearfifth --continue --fork-session`)
  and runs nothing.
- `gearfifth setup`. Typing it says "gearfifth setup is now gearfifth connect."
  and runs `gearfifth connect`; `gearfifth models` still lists the models.
- `gearfifth-desktop`, the small Tk window. Use the desktop app, `gearfifth-app`,
  instead: it takes the same launch options; install it with the `app` extra
  (`uv tool install --reinstall "gearfifth[app] @ git+https://github.com/Vineet829/gearfifth"`).
  Python's `tkinter` is no longer needed.
- **Ask mode.** It differed from Plan only in one line of the model's
  instructions and was not in the Tab cycle. A session saved in Ask mode resumes
  in Plan; `--mode ask`, `/mode ask`, `mode = "ask"` in a settings file, the
  app's saved default and a protocol or ACP request for `ask` select Plan and
  say once: "Ask mode is now part of Plan." The Ask approval setting (`/ask`,
  Shift-Tab) is unchanged.
- Docs mode in the desktop app's mode menu and command palette, the VS Code
  panel's disabled Docs entry, and one-shot docs questions
  (`gearfifth --mode docs "question"`): docs mode is reached with `/docs` only.
- `/rewind`, `/normal`, `/lsp`, `/hooks`, `/browser`, `/skills`, `/context`,
  `/logs` and `/artifact`. Their jobs moved to commands that already exist, and
  each name typed anywhere says in one line where its job is now.

- `/report` and `/changes`: each says in one line where its job is now
  (`/details`, `/details changes`).

### Fixed

- **Test runs are recognised however they are written.** `cd web && npm test`,
  `PYTHONPATH=src pytest`, `.venv/bin/python -m pytest`, `uv run pytest` and
  `python3 -m unittest` count as test runs in the Activity panel and for the stop
  points. `pytest --version` and `grep pytest` do not, and a line whose exit status
  says nothing of the tests (`pytest | tail`) counts neither as passed nor as failed.
- **Commands stay apart in the Activity timeline.** A row says `Ran npm run build`
  or `Ran python3 -m unittest` where it said `Ran npm` or `Ran python3`.
- On a busy computer, `grep` could refuse an ordinary pattern such as `a{100000}`
  as "too costly to compile": its 1-second trial counted time the trial spent
  waiting for the processor. It now counts only the trial's own processor time.
- The warning when `/undo` cannot put back what commands change now says it
  plainly: why (the folder is too big to keep a copy of, the copies reached
  2 GiB, copying took too long, too many files), that Gear Fifth's own edits can
  still be undone, and what to do, such as starting in the project's folder.
- `--help` shows `-r, --resume [SESSION]` the same way on Python 3.12.
- In the desktop app, a deleted file's header read "null /dev/" instead of its
  path.
- A key variable named with `--api-key-env` that is not set now says to set it
  to the provider's key, instead of pointing to `gearfifth connect`.
- In the app, closing a step while it was still folding away recorded the
  choice late, so a quick second toggle could leave it in the wrong state.
- Under Auto, a write next to a project folder that sits inside a temporary
  folder (such as `cp a.txt ../copy.txt`) counted as a scratch file and ran
  without a question; it now asks, as any write outside the folder does.
- A mistyped option is suggested only from the options of the command being
  run (`--resume` on 0.3.0 suggested `sessions`' `--prune`).
- A removed command typed while a task runs says where its job is now, instead
  of "Unknown command".
- The macOS sandbox resolves host names when its network is on.
- `/docs` typed while a task runs no longer holds back the commands typed after
  it: it says it can be used when the task ends.
- The desktop app shows the terminal's line when the model's tool call could not
  be read, not the message meant for the model.
- The VS Code panel and ACP editors show the terminal's
  lines for attached files, answered questions, failed steps, command output
  (ACP: when the step ends), TDD progress and what subagents do, and show warnings
  in amber, not in the error colour.
- A resumed session in the terminal records that it showed "Action outcome
  unknown", so the next resume does not show it again; a `--json` run leaves it
  listed.
- `grep` no longer gives up on a document that takes longer than its 10 seconds
  to read: the read goes on in the background within the reader's limits, and a
  later `grep` searches it. Hits inside a document are listed by line number,
  also in a file whose name holds a colon.
- Session logs, exports and crash records now replace every credential Gear
  Fifth reads, also when a command prints it: all saved keys, `headers_env`
  values, the key and headers sent to list a server's models, MCP `env` and
  `bearer_token_env` values, your variables that a project's MCP server passes
  on, every stored MCP sign-in, and a proxy password.
- The desktop app, the VS Code panel and ACP editors show
  the terminal's line when a task's conversation is summarized between tool
  rounds, and its "Retrying (2 of 3) after …" line.
- A project profile with the name of one of your own now says so: "Project
  profile NAME used instead of your own profile with that name".
- With your home folder as the workspace, your skills no longer get a wrong
  "Project skill … not used" warning, your skills and profiles no longer count as
  the project's, and your own `~/.gearfifth/AGENTS.md` is read once, also when it
  links into the project.
- `gearfifth mcp test` started with SIGHUP or SIGTERM ignored, as under `nohup`,
  leaves them ignored, so closing the terminal no longer stops it.
- A key held down while Gear Fifth was busy for a moment can no longer answer a
  question in the terminal: approvals, every other one-key question and every
  list chosen with one key, such as `/model`'s, ignore repeats that arrive
  together after a pause.
- Full-screen one-key questions, such as docs mode's index question, take
  letters again, not only Enter.
- What the sandbox refused a command, and how to run it, shows under the
  command's step in the terminal and the other clients, not only to the model.
- In a sandbox without network, a command that could not connect is explained
  also when a pipe hid the failure, npm's network errors are recognised, and the
  model is told to say so instead of working around a missing package.
- The tests no longer reach a model server that runs on the computer that runs
  them (Ollama, LM Studio, llama.cpp, vLLM, SGLang at their usual addresses), and
  every test starts with an empty temporary home folder, so none reads the real
  `~/.gearfifth`, `~/.gear5` or `~/.ollama`.
- Two tests that could fail on a busy machine wait for what they check instead
  of a fixed time.

## [0.3.0] - 2026-11-22

First public release. Earlier versions were not published; this entry describes
what is new or different compared with 0.2.0. If you used an earlier build, read
the first entries under "Changed" and the list under "Removed".

### Added

- **One-command install.** `uv tool install git+https://github.com/Vineet829/gearfifth`
  installs Gear Fifth in an environment of its own and puts `gearfifth`,
  `gearfifth-app`, `gearfifth-desktop`, `gearfifth-server` and `gearfifth-acp`
  on `PATH`;
  `uv tool upgrade gearfifth` and `uv tool uninstall gearfifth` update and
  remove it. The optional `pdf` extra adds PDF reading. A clone set up with
  `bash scripts/install.sh` is for working on Gear Fifth, and
  `bash scripts/install.sh --link` links its commands other than `gearfifth-app`
  into `~/.local/bin`.
- **Choosing a model without editing a file.** With no model set, `gearfifth`
  in a terminal finds one before the session opens and asks only what it
  cannot decide: one server or service and one model are taken without a
  question, and when nothing is found it shows the three ways to connect one (a
  hosted service with its key, a model on this computer, another server
  address). `gearfifth setup` asks the same two questions at any time and saves
  the choice in `~/.gearfifth/config.toml`. Without a terminal, Gear Fifth stops
  with `No model is set. Run: gearfifth setup`.
- **`gearfifth connect`** connects a hosted service (Anthropic, OpenAI,
  OpenRouter, Groq, DeepSeek, Together AI, Fireworks AI, Hugging Face Inference
  Providers) with its API key, pasted once: the key is never echoed, checked
  with one request for the service's model list, and saved with the chosen
  model, so stopping at any step saves nothing. Keys are kept in
  `~/.gearfifth/credentials.json`, readable only by you; a key variable that is
  set is used first. `--list` shows how each service is connected and
  `--forget SERVICE` removes a key. A key is never read from the command line
  or a pipe. `/connect` does the same in the full-screen terminal.
- **The desktop app.** `gearfifth-app`, with the optional `app` extra (Qt for
  Python with its web engine), is a window onto the same runtime: the
  conversation with rendered Markdown, the questions with their checks and
  strict mode's second question, the folder's sessions, the model list that
  `/model` shows, a work panel with the plan, the changed files' diffs and
  background commands, undo, and docs mode with its sources. In a git
  repository its Changes view also shows the whole working tree, staged and not
  staged, read-only. While the window is not in front, a system notification
  says when a task finishes or a question waits. Typed in a
  terminal it gives the prompt back once the window is up; what it prints goes
  to `~/.gearfifth/logs/app.log`. The extra installs on macOS 14 or newer and on
  Linux with glibc 2.34 (x86_64) or 2.39 (ARM64) or newer. The line protocol
  gives every client the same data: `models` sends the `/model` list from the
  collector the terminal draws too, `docs` gives docs mode's first question and
  makes the index, a docs-mode `send` report carries the numbered sources, and
  `status` names `strict`. See docs/FRONTENDS.md and docs/FRONTEND_PROTOCOL.md.
- **`/model` menu.** `/model` in the full-screen terminal opens a menu of every
  model you can use now: those of your servers, of the services you connected
  and of servers running on this computer that are not set up yet, grouped by
  server with each model's context window and state, and your model roles
  below. Arrows, a digit or Enter choose; typing narrows the list; keys typed
  before it opened choose nothing. `/model NAME` switches by name everywhere,
  and the `/` menu suggests names after `/model `. `gearfifth models` (with
  `--json`) prints the same lists in the shell. A switch is kept when you
  resume the session.
- **Model servers by name.** `[providers.NAME]` tables declare servers, and
  `model = "NAME/MODEL"` chooses one. `ollama`, `lmstudio`, `llamacpp`, `vllm`,
  `mlx`, `sglang`, `openrouter`, `deepseek`, `groq`, `together`, `fireworks`,
  `huggingface`, `openai` and `anthropic` know their usual address and key
  variable; `--provider` takes the same names for one run. Per-model settings
  (`context_window`, `max_output_tokens`, `temperature`, `effort`, `tools`,
  `replay_reasoning`, `send_effort`, `parallel_tool_calls`) and server settings
  for unusual servers (`headers`, `headers_env`, `stream_usage`,
  `max_tokens_field`, `auth`, `keep_alive`) are checked when the configuration
  loads. A model with `tools = false` runs chat-only. See docs/MODELS.md.
- **Local models found and set up.** Setup, `gearfifth models`, the `/model`
  menu and a first start ask the default addresses of Ollama, LM Studio,
  llama.cpp, vLLM, SGLang and mlx-lm, in at most 2 seconds in all. A runtime
  that is installed but not running is named with the line from its own
  documentation that starts it (Gear Fifth only looks its program up on the
  `PATH` and starts nothing); a server without models is named with its own
  command for getting one; a model that is still loading, or partly held in
  system memory, is shown as such. Gear Fifth names no model and downloads
  nothing.
- **The context window is known before the first task.** Gear Fifth reads it
  where a local server reports it, says in one line when it is below the 16,000
  tokens tool work needs, with the setting that fixes it for that server, and
  refuses nothing. `/status` shows the window and where it comes from.
- **Ollama's own chat API** (`api = "ollama"`) for Ollama at its usual address:
  Gear Fifth sets the window with every request (the model's trained window, up
  to 32,768 tokens, or your `context_window`), turns an effort into Ollama's
  `think` setting, and sends `keep_alive` only when you set it. `api = "chat"`
  keeps the OpenAI-compatible route.
- **Summaries within a task.** The conversation is summarised when the next
  request would not fit the known window, also between the tool rounds of one
  task, with one line in the session; `[limits] compact_within_task = false`
  summarises only at the start of a task.
- **Tool calls written as text are read.** When a server passes a model's tool
  call on as reply text (the Hermes and Qwen JSON form, the Qwen XML form, the
  Mistral form, the gpt-oss form, or a bare JSON object for an offered tool),
  Gear Fifth runs it with the usual checks and approvals and says so once per
  session. A call that cannot be read is explained to the model up to twice in
  the same task. `[text_tool_calls] enabled = false` turns this off.
- **Edits that allow small differences.** When an edit's old text occurs
  nowhere exactly, it is compared once more with line ends, trailing spaces and
  typographic quotes set aside, and made only when exactly one place matches;
  the approval shows the real diff. `[tolerant_edits] enabled = false` restores
  exact matching.
- **Ask and Auto.** Ask, the default, asks before every change or command and
  offers to allow the same action until you exit. Auto runs without asking,
  inside the workspace sandbox with the network off, after a self-check; a
  computer that cannot provide the sandbox refuses Auto and stays on Ask. Start
  with `gearfifth --auto`, or switch between tasks with Shift-Tab, `/auto` and
  `/ask`. MCP calls still ask under Auto. The desktop app and client, the VS Code
  panel and ACP editors show which one is on.
- **The approval box.** In the full-screen terminal a question is a box: its
  title names the kind of action, it shows the command in full, a change as a
  numbered diff or a new file's first lines, then one plain question and
  numbered answers, `❯` before the selected one, chosen with the arrows and
  Enter, a number, or `y`, `s` and `n`. The last answer, "No, and tell Gear Fifth what to do instead", sends
  what you type to the model with the refusal. A key pressed as the box
  appears, a held key, a paste and a click never answer. `d` shows the exact
  action. Pipes and `TERM=dumb` keep the one-line question.
- **Checks for what cannot be undone.** Fixed rules, with no model call, label
  every action before approval. An action Gear Fifth cannot undo, such as
  deleting an ignored folder, `git reset --hard`, `git push --force` or a write
  outside the workspace, is marked "Cannot be undone" with its reason and is
  asked every time, also under Auto. A command the rules cannot see through,
  such as `eval "$CMD"`, is asked once. Strict mode (`--strict`,
  `strict = true` or `/strict`) asks a second, separate question that states
  the consequence; `/normal` turns it off, the status line and `/status` show
  `strict`, and a resumed session follows its last switch. Under a read-only
  sandbox, deleting or replacing files in the workspace is not "Cannot be
  undone": the sandbox refuses those writes, Auto runs the command, and Ask's
  question says so. See docs/CLASSIFIER.md.
- **Undo of what commands change.** `/undo` also puts back what a task's
  commands changed inside the workspace: deleted, overwritten and rewritten
  files, permissions, links, new files and folders, and work a Git command
  threw away. Gear Fifth saves the workspace privately before and after each
  command that can change files (at most 15 seconds a save, 2 GiB a session,
  100,000 files). A deletion or overwrite that `/undo` can put back counts as
  an ordinary change. `/undo list` goes back to an earlier task, in files, in
  the conversation or both; an undo is itself on the list. When undo would
  overwrite a later change, it lists the files and asks once. See
  docs/UNDO.md.
- **Documents in every mode that reads.** `read` opens PDF (with the `pdf`
  extra), Word, Excel, PowerPoint, OpenDocument, EPUB and email files as text,
  with a line such as `[page 12]` where each place starts, and `grep` searches
  inside them. Each document is parsed in a separate reader process with no
  file or network access, a time limit and a memory limit; a damaged or
  oversized file is reported in words. The text is kept in a private cache of
  at most 256 MB.
- **Docs mode (experimental).** `gearfifth --mode docs` or `/mode docs` answers
  only from the documents in a folder and lists the passages it used under the
  answer; it cannot change files, run commands or use the network. The first
  time, it shows what it found and what it leaves out, and asks once before it
  makes the folder's private index in `~/.gearfifth/docs`. Keyword search uses
  SQLite's full-text search; search by meaning uses an embedding model on your
  own model server on this computer, never a hosted one. `/docs` and its
  `sources`, `refresh`, `meaning` and `forget` exist only in this mode and only
  in the terminal for now; the desktop app also offers the mode. See
  docs/DOCS_MODE.md.
- **Copying text in the full-screen terminal.** Drag with the mouse to copy; a
  double click selects a word and a triple click a line. A wrapped paragraph is
  copied as one line, and code without its frame. A dim `copy` label on a code
  block's top edge, and on the line that ends a task, copies the block's code
  or the answer as written. The text goes to the clipboard through the
  terminal's clipboard sequence (also over SSH and in tmux or screen) and the
  system's clipboard program. Hold Shift (Option in iTerm2, Fn in Terminal on
  macOS) for the terminal's own selection.
- **The `/` menu and `/help`.** Typing `/` at the start of a draft opens the
  command menu under the message line, with a description of each command;
  Tab completes and Enter runs the highlighted one. `/help` lists every command
  and, in the full-screen terminal, the keys, in aligned columns. The `/model`
  and `/connect` lists mark the current row with `❯`, number the rows and show
  descriptions dim in a second column.
- **MCP servers.** `gearfifth mcp add`, `list`, `test`, `remove`, `login` and
  `logout` set up servers without editing the configuration. Gear Fifth speaks
  stdio, Streamable HTTP and the older HTTP+SSE transport, signs in with OAuth
  in the browser (tokens kept in `~/.gearfifth/mcp-tokens.json`, readable only
  by you), lets the model list and read a server's resources, runs a server's
  prompts after you fill them in and check them, and shows a server's questions
  during a call you allowed. `/mcp` lists each server's state and, in the
  full-screen terminal, connects, signs in, opens prompts, turns a server off
  for the session, removes and adds servers. A project's servers, in its
  `.mcp.json` or `.gearfifth/config.toml`, start only after you have seen the
  whole declaration and said yes for that project. A connection that broke is
  repaired on next use without sending a tool call twice. Sign-in tokens are
  replaced by `<redacted>` in a server's results, resources, prompts and errors.
  See docs/MCP.md.
- **Web pages.** `web_fetch` reads one page as text in Build mode, with your
  approval for each fetch and the exact address shown. It sends one GET request
  with fixed headers and no cookies or credentials, only to `https://`
  addresses (plain `http://` only to this computer) and only to public
  addresses unless you typed the URL, receives at most 5 MiB in at most
  30 seconds, and marks the page as untrusted content. It is off under Auto.
  See docs/WEB.md.
- **Toolchains in the sandbox.** Sandboxed commands can read and run, never
  change, the Pythons that uv installed, python.org's Python and toolchains in
  the usual places of the home folder (rustup and Cargo, Go, nvm, Volta, pyenv,
  SDK managers and more); `[sandbox] toolchains` opens other folders. Common
  caches go to a folder of the sandbox's own, one per workspace. A failed
  command's result says in one line what the sandbox refused. See
  docs/ISOLATION.md.
- **TDD mode** works with any language through runner `command`, finds the test
  commands of Go, Maven, Gradle wrapper, npm (vitest, jest, mocha), Cargo and
  pytest projects, states each cycle's behaviour in one sentence, runs the test
  and the suite after each code edit, refuses a cycle whose baseline fails, and
  undoes each changed function in turn before green to reject changes the test
  does not need.
- **Sessions.** An interactive `gearfifth resume` or `gearfifth fork` first
  shows the session's last three tasks and how each ended. A session whose last
  task ended before it finished (its window closed, Gear Fifth stopped) says
  `Stopped before the task finished` where that task ends, in the terminal, the
  desktop app and client, the VS Code panel, ACP editors and the Markdown
  export. `resume`, `fork`,
  `export` and `sessions --delete` accept the first characters of a session
  ID. `gearfifth sessions` lists damaged sessions with the reason.
- **Command line.** `gearfifth help` and `gearfifth help COMMAND`; each
  command's help lists only its own options. Words that look like a mistyped
  command start nothing and suggest the command, and everything after `--` is
  a task.
- `[shell] pass_env` in your user configuration passes more environment
  variables to commands, hooks, language servers and background jobs.
- Connections to model and MCP servers on other hosts use the standard proxy
  variables and `SSL_CERT_FILE` or `SSL_CERT_DIR`; loopback addresses always go
  direct.
- An unexpected internal error saves a private crash record in
  `~/.gearfifth/crash`, without exception messages or local values, and prints
  its path.
- `/status` shows the connection, the context window, Ask or Auto, `strict`
  while it is on and how many environment variables commands receive. A message that attaches files with
  `@` lists them. Leaving Gear Fifth lists the background jobs still running,
  with the command that stops each.
- When Ollama is installed but not running, the `/model` menu, `gearfifth
  models` and the protocol's `models` method list the models it has downloaded,
  read from its models folder and marked `not running`; choosing one, or
  starting with `--model` on one, starts `ollama serve` in the background and
  switches to it; its output goes to `~/.gearfifth/ollama.log`. Nothing starts
  without such a choice, and Gear Fifth never stops that server.

### Changed

- **The app is called Gear Fifth.** The package and its commands are
  `gearfifth`, `gearfifth-desktop`, `gearfifth-server` and `gearfifth-acp`, the
  state folder is `~/.gearfifth` and the environment variables are
  `GEARFIFTH_*`. If you used an earlier build, move `~/.gear5` to
  `~/.gearfifth`, and a project's `.gear5` folder to `.gearfifth`, to keep your
  settings and sessions.
- The default approval is Ask with "same action until exit" (`remember`);
  0.2.0 asked every time. `--approval always` or `approval = "always"` keeps
  asking every time.
- Shift-Tab switches between Ask and Auto instead of completing a command; in
  the command menu, Tab completes.
- Started without `--workspace` in the home folder, in `/`, in a folder that
  contains the home folder or in a protected folder, Gear Fifth in a terminal
  says where you are and asks `Work in this folder? [Y/n]`; without a terminal,
  or with a task on the command line, it does not start there.
- A command no longer leaves processes running after it ends or is stopped:
  Gear Fifth stops the processes that carry its marker. Use `background` for
  work that must keep running. See docs/KNOWN_LIMITS.md for what it cannot
  find.
- A task ends after the same call fails the same way three times in a row, or
  after your third declined question, each with one line that says so. When
  you decline an action, the model is told to ask you rather than reach the same
  result another way, and the identical action is not asked again in that task.
  Only your own answer counts as declining.
- A slash command typed while a task runs is never sent to the model: `/ask`,
  `/auto`, `/strict`, `/normal` and `/model` switch nothing until the task ends,
  `/connect` and `/mcp` say they cannot be used now, `/undo` and `/rewind` say
  to press Esc first, and other commands run when the task ends.
- With standard output redirected or piped, a task given on the command line
  writes only the answer there; status lines, questions and errors go to
  standard error. `--json` prints the warnings a session opens with as
  transient events.
- The full-screen terminal is calmer. The message box sits between a thin line
  above and a thin line below across the window, with no sides (only the line
  above on a screen of fewer than 14 rows), with one dim status line under it:
  `ask` or `auto`, the `strict` sign, the
  model and the context, and up to three keys while the box is empty. The mode
  stays at the start of the message line, as in plain output. A reply's
  Markdown is shown rendered (emphasis, inline code, links, headings, lists,
  quotations, tables and framed code), prose wraps at the window's width, and a
  message you send sits on a dim band. The parts of a turn are one empty line
  apart and turns two. Plain output, `TERM=dumb` and `--json` are unchanged.
- The full-screen conversation: it opens with one dim line, the mark and the
  name, the folder and `/help for commands`, which scrolls away; the model and
  Ask or Auto are in the status line, the rest in `/status`. Each block of a reply starts
  with a `●` bullet. Each tool step shows on its own line as it happens, such as
  `● Read(notes.md)`, with one dim `⎿` result line under it; reads and searches
  in a row are one `● Explored` step, a command shows its first lines with
  `… +N lines (Ctrl-O to expand)`, and **Ctrl-O** shows each step's output. A
  plan shows as a checklist (`☐` open, `☒` done, the current step bold). While a
  task runs, one working line above the message box says so, such as
  `⚙ Working… (12s · Esc to stop)`, its gear pulsing.
- The approval box sits between the message box's quiet lines, with no sides,
  and has a bulleted title (red for what cannot be undone and for strict mode's
  second question, which says `strict mode`) and its keys under the lower line.
- The full-screen terminal wraps long lines between words, follows a resize in
  both directions, shows an edit's line counts under its step, records the
  answer below each question, names the last command's exit status in the
  outcome line, and keeps a draft cleared with Ctrl-C until you exit.
- Messages name what to check: a missing or refused key names the server and
  the variable, a connection failure the address, a configuration error the
  file, the field and the closest known one, and an MCP failure the server and
  what went wrong. A model server's error page is shown as one line, never its
  markup, and HTTP 501 is not sent again.
- A model server that answers with one whole JSON reply instead of a stream
  works, and a reply that ends before its first event is tried again as after a
  dropped connection. For a server at a loopback address Gear Fifth waits up to
  30 minutes for a reply to begin or go on (5 for others), so a model loading on
  slow hardware is not cut off.
- Local servers (Ollama, llama.cpp, LM Studio, vLLM, SGLang, mlx-lm) get back
  the reasoning of the replies since your last message, so each request of a
  task only adds to the one before; `replay_reasoning = false` sends none.
  Hosted services are unchanged.
- The `llamacpp` server's default address is `http://127.0.0.1:9931/v1`,
  llama.cpp's own default; setup and the first start also look on port 8080
  and save that address when they find a server there. A configuration for
  llama-server on 8080 without an `endpoint` line needs
  `endpoint = "http://127.0.0.1:8080/v1"`.
- `gearfifth setup` no longer saves the window Ollama has loaded as
  `context_window` for Ollama at its usual address, since Gear Fifth sets it.
- A hook runs like a command: under Auto in Auto's sandbox, on Ask after a
  question that shows its program. A hook's or a language server's program is
  looked up only in the absolute folders on `PATH`.
- A trusted project's `.gearfifth/config.toml` cannot choose the model or its
  server; it may only make the mode, approval and limits stricter, change
  compaction settings, set prices and deny more tools.
- Only a missing configuration file means no configuration: a file that is
  there but cannot be read or does not parse stops Gear Fifth with one line
  that names it.
- `gearfifth sessions` groups sessions by folder, the current folder first, and
  the newest session is the one active last.
- `limits.max_spend_usd` is refused when the configuration loads, because Gear
  Fifth has no price data to enforce it.
- On native Windows, every command stops at once with one message that points
  to WSL2.
- Commands for a folder outside the Gear Fifth checkout, or outside the
  environment `uv tool install` made, no longer find Gear Fifth's own Python
  first on `PATH`.

### Removed

These were in builds before this release:

- `/model` with nothing after it now lists every model, and `gearfifth
  models` does so in the shell.
- `/copy`: drag with the mouse, or click a `copy` label, to copy text.
- The terminal's mouse setting: the full-screen terminal always reads the mouse;
  hold Shift (Option in iTerm2, Fn in Terminal on macOS) for the terminal's own
  selection.
- `/docs` outside docs mode: it exists only in docs mode.

### Fixed

- An edit's approval for a file without a final newline showed the removed and
  the added last line joined; each now has its own line, followed by
  `\ No newline at end of file`.
- Tabs in the conversation show as spaces instead of `^I`, and a resize while
  reading earlier messages keeps the same text at the top.
- A damaged mouse report no longer types characters into the draft, stops a
  task or answers a question.
- A second Ctrl-C during a stop left the terminal with line wrap turned off; it
  now restores the terminal fully before it exits.
- An MCP tool on a Streamable HTTP server that took longer than 10 seconds
  failed even when its `timeout_ms` allowed more. A stdio MCP server that
  printed a line that is not JSON, such as a start-up banner, failed every
  request. MCP servers and language servers were told version `0.2.0`.
- A fork's start line and its export named an internal event number instead of
  the task it was made after.
- A missing session, a removed session folder or an existing export file is
  reported in one sentence without `[Errno …]` text. A session whose last line
  is unreadable loads up to that line.
- The WSL launcher did not pass `--workspace` on.
- On Python 3.14, an error that Gear Fifth had already handled was printed
  after a stop or a time-out.
- In macOS Seatbelt isolation, Node and Python can read Homebrew's OpenSSL
  configuration, and `localhost` resolves with the network off.
- A superscript digit typed at a setup question ended setup with an internal
  error.
- The desktop client and the VS Code panel showed a lone carriage return as a
  line break and dropped colour codes in an approval; both show the exact
  action now.
- With `api = "responses"`, a reply that held only reasoning was sent back
  with nothing after it; it is now followed by `(no answer)`.
- A background job that ended while another command opened or closed its log
  was reported as `unknown`, and a look at a job while it started could make it
  fail to start.

### Security

- A key saved with `gearfifth connect` is sent only in the key header of the
  server it was saved for and never enters the environment, so commands, hooks,
  MCP and language servers and background jobs cannot receive it; the agent's
  file tools and sandboxed commands cannot read its file. The file is not
  encrypted; see SECURITY.md.
- The key variable of the model in use, the key variable of every model server
  in the server table of docs/MODELS.md (such as `ANTHROPIC_API_KEY`,
  `OPENAI_API_KEY` and `GROQ_API_KEY`), and the key and header variables of
  every configured model server are kept from commands, hooks, MCP servers,
  plugins' servers and language servers; a configuration that passes one to them
  is refused.
- `gearfifth resume` and `gearfifth fork` never ask less often or isolate less
  than the session's last setting or your configuration. Editing the session
  file can no longer move a sandboxed session's commands onto this machine.
- A change to a file that your other tools run later, such as
  `.vscode/tasks.json`, a Git hook or a `package.json` install script, is
  asked under every setting, also under Auto, with a line saying why.
- A remembered approval for a command that runs a workspace script covers that
  script's content only: after the script changes, the next run is asked again.
- Where nothing else marks an approval question (pipes, `TERM=dumb`,
  `NO_COLOR`), text from the model or a command that looks like the question's
  own line is shown escaped, so it cannot pass for the question.
- A background job's supervisor starts with only what it needs to run Python,
  so it holds no model key, and no longer imports Python files from the folder
  Gear Fifth runs in.
- File tools, search and the sandboxes refuse more credential files (shell and
  REPL histories, keychains, credential stores, `credentials.json`, `.pgpass`,
  `.azure`, `.vault-token`, `.s3cfg`, `.boto`, `.my.cnf` and others), also when
  a path spells a protected name in another case or Unicode form.
- Gear Fifth creates `~/.gearfifth` and each folder in it with mode 0700, and
  its files with mode 0600, and removes group and other access from an existing
  `~/.gearfifth` and its input history.
- The locked `certifi` is now 2026.10.23. The earlier 2026.7.22 bundle still
  trusted a root certificate that this release removes (PYSEC-2026-4320).

## 0.2.0 - 2026-10-12

First release of the Python application. It predates this repository's public
history, so it has no tag here.

### Added

- The `gear5` terminal app, the `gear5-desktop` client, the `gear5-server`
  JSONL backend and the `gear5-acp` editor adapter, all over one Python runtime.
- Providers for Anthropic, OpenAI Chat Completions, OpenAI Responses, Ollama and
  OpenAI-compatible servers.
- Ask, Plan, Build and TDD modes, with approvals for edits and commands.
- Resumable sessions with undo, rewind, forks and exports.
- Saved command output, background jobs, project memory, MCP servers, language
  servers, hooks, plugins, skills and the Python extension SDK.
- Helpers, workflows and staged file teams.
- Command isolation with Seatbelt on macOS and bubblewrap on Linux.

[Unreleased]: https://github.com/Vineet829/gearfifth/compare/v0.3.0...HEAD
[0.3.0]: https://github.com/Vineet829/gearfifth/releases/tag/v0.3.0
