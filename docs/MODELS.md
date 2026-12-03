# Connecting models

Gear Fifth works with any model server that speaks the OpenAI Chat Completions
API, the OpenAI Responses API or the Anthropic Messages API, and with Ollama's
own chat API. That covers the common local runtimes (Ollama, llama.cpp, LM
Studio, vLLM, mlx-lm, SGLang) and hosted services such as OpenRouter, DeepSeek,
Groq, Together AI, Fireworks AI, Hugging Face Inference Providers, OpenAI and
Anthropic.

A model needs two things to do work for you:

- **Tool calls.** Gear Fifth reads files, makes changes and runs commands only
  through the model's tool calls. A model without them can still answer
  questions about the conversation and the files you attach with `@file`; Gear
  Fifth then runs it as a chat-only model.
- **Enough context.** The context window decides how much of the conversation
  the model sees at once. Tool work needs at least 16,000 tokens. Before the
  first task, Gear Fifth reads the window from a local server, and says in one
  line when it is smaller, with the setting that fixes it (see
  [Context window](#context-window)). It summarizes the conversation before a
  request would no longer fit, also in the middle of a task. For Ollama, Gear
  Fifth sets the window itself (see [Ollama](#ollama)).

## Quick start

**The quickest way.** Run `gearfifth connect`. It lists the hosted services,
marking those whose key you have set or saved, then the model servers on this
computer and other addresses. It lists the models the chosen server offers and
saves your choice in `~/.gearfifth/config.toml`; other settings in that file
stay as they are, and no key is written to it. Before it asks anything, it
checks that it can rewrite that file: a symbolic link, which it does not
rewrite, or a file that cannot be read or does not load is named at once, and
nothing is asked. `gearfifth setup`, its name before, still works: it says
`gearfifth setup is now gearfifth connect.` and runs `gearfifth connect`.

"A model on this computer" finds the model servers running here and suggests
the first; the model list suggests one too, and Enter accepts each suggestion:

```text
On this computer or at another address
   9. A model on this computer          no key needed
  10. Another address
Provider (a number or a name; Enter stops): 9
Looking for model servers on this computer…

Choose a model server on this computer
   1. LM Studio  http://127.0.0.1:1234/v1
Server [1]:
Asking LM Studio for its models…

Choose a model on LM Studio
   1. qwen3-8b     32768 tokens · loaded
   2. other-model
Model [1]:
Connected to LM Studio at http://127.0.0.1:1234/v1. Model in use: lmstudio/qwen3-8b
```

When no server answers, it names each runtime installed here with its start
line and offers `Look again`: start the server, then choose it. A server
without models is named with its own command for getting one. "Another server
address" takes an address, or a runtime's name, such as `ollama`, for its
usual address, also before that server runs. A model that can only chat is
suggested only when every model of the server is one. If your configuration
gives [model roles](MODEL_ROLES.md) models of the server you used before,
connect names those roles and offers to remove them; Enter removes them.

**A hosted service.** A service whose key variable is set in your shell uses
that key: its model list opens at once, and no key is saved. A service whose
key is saved offers `Use the saved key` or `Paste a new key`. Any other asks
for the key once, checks it with one request for the service's model list,
and saves the key in `~/.gearfifth/credentials.json`; see
[Connecting a service](#connecting-a-service) and
[Saving a key](#saving-a-key).

**The first start.** When no model is set yet, `gearfifth` in a terminal
chooses one before the session opens, and asks only what it cannot decide:

- One server that answers on this computer, or one hosted service whose key
  variable is set or whose key is saved, is used without a question. With
  several, it asks which one.
- The server's only model, or its only model loaded in memory, is used
  without a question, unless it can only chat while another model of the
  server can call tools. Otherwise it asks which model.

Two lines then name the model, so the common case, one local server with one
model loaded, looks like this:

```text
Found Ollama at http://localhost:11434/v1.
Using ollama/qwen3:8b (saved).
Change it with gearfifth connect, or /model for one session.
```

When the only model can only chat, the first of them says so. When no server
answers and no key is set or saved, Gear Fifth shows the three ways to connect
a model and runs the steps of `gearfifth connect`:

```text
No model is set yet. Connect one, and Gear Fifth keeps it for every start:
a hosted service with its key, a model on this computer, or another address.

Connect a provider
Hosted services (a key from your account)
   1. Anthropic
   ...
On this computer or at another address
   9. A model on this computer          no key needed
  10. Another address
Provider (a number or a name; Enter stops):
```

Enter, Esc and Enter, or Ctrl-D at that question, or at any later step, stops.
Nothing is saved, and Gear Fifth ends with exit status 1 after this one line
(130 after Ctrl-C), as the lines above already named the ways to connect:

```text
Stopped; nothing was saved. Run gearfifth connect when you are ready.
```

### Finding model servers on this computer

`gearfifth connect` (under "A model on this computer"), `gearfifth models`, the `/model` menu
and a first start without a model look for model servers on this computer; a start with a model
set does not. They ask each runtime's default address, all at the same time. A
port with nothing listening is noticed at once, and an address that does not
answer is given up on within 2 seconds, so the whole search takes at most
2 seconds.

| Runtime | Ports asked | Program looked for | Start line shown | Its command for a model |
| --- | --- | --- | --- | --- |
| Ollama | 11434 | `ollama` | `ollama serve` | `ollama pull MODEL` |
| LM Studio | 1234 | `lms` | `lms server start` | `lms get MODEL` |
| llama.cpp | 9931, then 8080 | `llama-server`, or the `llama` launcher | `llama-server -m MODEL.gguf`, or `llama serve -hf USER/MODEL` | `llama-server -hf USER/MODEL:TAG` |
| vLLM | 8000 | `vllm` | `vllm serve MODEL` | none |
| SGLang | 30000 | `sglang` | `sglang serve --model-path MODEL` | none |
| mlx-lm | 8080 | `mlx_lm.server` | `mlx_lm.server --model MODEL` | none |

The lines come from each runtime's own documentation. MODEL and the like are
yours to fill in: Gear Fifth names no model and downloads nothing.

- **Installed but not running.** `gearfifth connect`, `gearfifth models`, the `/model` menu
  (pinned under its filter, as `Ollama is installed but not running. Start it
  with: ollama serve`) and a first start that finds no server name each runtime whose program is on your `PATH` but
  that does not answer, with its start line. The program is looked up by name
  only; nothing is started:

  ```text
  Installed here but not running; start one with its line:
    Ollama: ollama serve
  ```

- **Ollama's downloaded models while it does not run.** When Ollama is
  installed and does not answer, `gearfifth models`, the `/model` menu and the
  desktop app's model list also list the models it has downloaded, each marked `not running`, read from its
  models folder without starting anything: the folder in `OLLAMA_MODELS`, or
  else `.ollama/models` in your home folder (on macOS, Linux and Windows alike,
  as `ollama serve` reads it; the Linux service's `/usr/share/ollama` folder is
  not read, because a server you start does not use it). Only the small
  manifest files under `manifests/` are read, never model data. The menu then
  pins `Ollama is installed but not running; choosing one of its models starts
  it.` Choosing one, or starting with `--model` on one of them, runs `ollama
  serve` in the background (in its own session, reading nothing, its output in
  `~/.gearfifth/ollama.log`, readable only by you), shows `Starting Ollama…`,
  waits up to 15 seconds for it to answer and switches; when it does not come
  up, one line says so with the log's path. Gear Fifth never stops that server:
  it keeps running as when you start it yourself. Nothing is started without
  your choice, and nothing when `OLLAMA_HOST` moves Ollama off its default
  address.

- **No models yet.** A server that answers and lists no models is named with
  its own command for getting one. Press Enter to ask the server again once
  the model is there:

  ```text
  Ollama has no models yet. Download one with: ollama pull MODEL
  ```

- **Still loading.** While llama.cpp loads its model it answers every request
  with "Loading model". The server is then shown as `(loading its model)`, and
  Enter asks again. In router mode (llama-server started without a model) each
  model shows its own state, such as `loaded` or `loading`; listing never loads
  a model. A first start that takes a model still loading says that the first
  reply waits until it is ready.
- **Partly outside video memory.** Ollama reports how much of a loaded model
  it keeps in system memory instead of video memory. The list shows
  `loaded, 48% on the CPU`, and a first start says
  `Ollama holds 48% of it outside video memory, so replies are slower.`
- **A slow first reply.** On slow hardware a model on this computer can take
  minutes to load and read the prompt before it answers. For a server at a
  loopback address Gear Fifth waits up to 30 minutes for a reply to begin or
  go on (5 minutes for other servers). Meanwhile the terminal shows
  "Waiting for the model", and after 30 seconds "Still waiting for the model",
  with the seconds; Esc stops. The task's time limit
  (`limits.max_task_duration_ms`, 30 minutes by default) still applies.

`gearfifth models` lists the model in use, the models your servers offer, the
models of each hosted service whose key is saved or set, and servers running
here that are not set up yet. In a session in the full-screen terminal,
`/model` opens the same models as a menu, collected by the same code: move with
the arrow keys or press a row's digit, type part of a name to narrow it, and
press Enter to switch, or Esc to keep the model; see
[choosing a model](FRONTENDS.md#choosing-a-model). In plain output
and the other clients, `/model` shows the list with numbers. `/model NUMBER` or
`/model NAME` switches models between tasks everywhere; resuming the session
keeps the switch.

### Try a model with one command

No file is needed. Name the server with `--provider` and the model with
`--model`:

```sh
gearfifth --provider ollama --model qwen3:8b
gearfifth --provider lmstudio --model MODEL
gearfifth --provider openai-compatible --endpoint http://127.0.0.1:9000/v1 --model MODEL
```

Every server name in the table below works with `--provider`; use
`openai-compatible` with `--endpoint` for any other server. `ollama list` shows
the model names Ollama has; `gearfifth models` shows them for every server it
finds.

### Ollama

On a computer with less than 24 GiB of video memory, Ollama loads a model with
a window of 4,096 tokens, and when a conversation grows past it, Ollama drops
its oldest messages without saying so. Ollama's OpenAI-compatible address
cannot change that window. So for Ollama at its usual address,
`http://localhost:11434`, Gear Fifth uses Ollama's own chat API, which can, and
sets the window with every request:

- It asks for the window the model was trained for, up to 32,768 tokens. That
  is the window Ollama itself chooses for 24 to 48 GiB of video memory, and
  twice what tool work needs. The models usually suggested for a 16 GB
  computer fit with it, while 65,536 can push part of a model onto the CPU
  there, which makes every reply slow.
- A model that Ollama already has loaded with a larger window keeps it.
- `context_window` for the model, if you set one, is what Gear Fifth asks for
  instead.

The window is the same on every request, so Ollama loads the model once.
`/status` shows the window, what Gear Fifth asked Ollama for and what Ollama
reports after the first reply, for example:

```text
context window: 32,768 tokens · Gear Fifth asked Ollama for 32,768, and Ollama reports 32,768
```

When Ollama keeps part of the model in the computer's main memory instead of
the GPU's, the line also says how much is in GPU memory: replies are then
slower, and a smaller `context_window` may help.

An effort (`--effort` or `effort`) becomes Ollama's `think` setting: `none`
turns thinking off, and a level the model lists (`ollama show MODEL`) is sent
as it is, else the nearest one, or simply on. Without an effort the model's own
default applies.

Ollama at any other address, or with `api = "chat"` in its table, uses
Ollama's OpenAI-compatible address as before; so does `openai-compatible` with
an Ollama address. There Gear Fifth reads the window Ollama loaded after the
first reply, and when it is small says to start Ollama with
`OLLAMA_CONTEXT_LENGTH=32768 ollama serve`, or to raise the context length in
the Ollama app's settings. To keep Ollama's usual address on that route:

```toml
[providers.ollama]
api = "chat"
```

### Keep your choice

Put the server and the model in `~/.gearfifth/config.toml`. For most servers
this is two lines: the model, as `SERVER/MODEL`, and the server's table.

```toml
model = "ollama/qwen3:8b"

[providers.ollama]
```

Use the server name from this table. Each one already knows its usual address,
its key variable and the settings it needs.

| Server | Table | Usual address | Key variable |
| --- | --- | --- | --- |
| Ollama | `[providers.ollama]` | `http://localhost:11434/v1` | none |
| LM Studio | `[providers.lmstudio]` | `http://127.0.0.1:1234/v1` | none |
| llama.cpp `llama-server` | `[providers.llamacpp]` | `http://127.0.0.1:9931/v1` | none |
| vLLM | `[providers.vllm]` | `http://127.0.0.1:8000/v1` | none |
| mlx-lm server | `[providers.mlx]` | `http://127.0.0.1:8080/v1` | none |
| SGLang | `[providers.sglang]` | `http://127.0.0.1:30000/v1` | none |
| OpenRouter | `[providers.openrouter]` | `https://openrouter.ai/api/v1` | `OPENROUTER_API_KEY` |
| DeepSeek | `[providers.deepseek]` | `https://api.deepseek.com` | `DEEPSEEK_API_KEY` |
| Groq | `[providers.groq]` | `https://api.groq.com/openai/v1` | `GROQ_API_KEY` |
| Together AI | `[providers.together]` | `https://api.together.ai/v1` | `TOGETHER_API_KEY` |
| Fireworks AI | `[providers.fireworks]` | `https://api.fireworks.ai/inference/v1` | `FIREWORKS_API_KEY` |
| Hugging Face | `[providers.huggingface]` | `https://router.huggingface.co/v1` | `HF_TOKEN` |
| OpenAI | `[providers.openai]` | `https://api.openai.com/v1` | `OPENAI_API_KEY` |
| Anthropic | `[providers.anthropic]` | `https://api.anthropic.com` | `ANTHROPIC_API_KEY` |

Builds of `llama-server` from before its default port became 9931, and
llama.cpp's Docker images, listen on port 8080; `gearfifth connect` and the first start find
them there too and save that address with your choice. A table you write by
hand for such a server needs its address:

```toml
[providers.llamacpp]
endpoint = "http://127.0.0.1:8080/v1"
```

For a hosted service, set its key variable in your shell before you start, for
example `export GROQ_API_KEY=...`, or save the key once with
`gearfifth connect groq` (see [Saving a key](#saving-a-key)). Neither the
variable nor a saved key reaches the commands, hooks, language servers or MCP
servers that Gear Fifth starts. This covers the key variable of every server in
the table above, such as `ANTHROPIC_API_KEY`, `OPENAI_API_KEY` or `GROQ_API_KEY`,
whichever model is in use, the key variable of the model in use, and the key and
header variables of every server you declare. A configuration that
names one of them in `[shell] pass_env`, in a language server's `env`, or in an
MCP server's `env` or `bearer_token_env` is refused, and a plugin whose MCP
server asks for one is skipped.

If your server runs at another address, add it:

```toml
[providers.vllm]
endpoint = "http://127.0.0.1:8001/v1"
```

Plain `http://` is allowed only for this computer (`localhost`, `127.0.0.1`,
`::1`); every other address must use `https://`.

### Connecting a service

`gearfifth connect` connects a hosted service with its API key, pasted once
and kept on this computer. Here OpenRouter is connected already and OpenAI is
added:

```text
$ gearfifth connect

Connect a provider
Hosted services (a key from your account)
   1. Anthropic
   2. OpenAI
   3. OpenRouter                        connected · saved key
   4. Groq
   5. DeepSeek
   6. Together AI
   7. Fireworks AI
   8. Hugging Face Inference Providers
On this computer or at another address
   9. A model on this computer          no key needed
  10. Another address
Provider (a number or a name; Enter stops): 2

Paste your OpenAI API key. It is not shown as you paste it.
Key (Enter stops):
Checking the key with OpenAI…

Choose a model on OpenAI
   1. ...
Model [1]:

Connected to OpenAI. Model in use: openai/...
The key is kept in ~/.gearfifth/credentials.json; gearfifth connect --forget
  openai removes it.
```

- A service whose key is saved, or whose key variable is set, is marked
  `connected`. With its key variable set, it uses that key: its model list
  opens at once and no key is saved; to save a key instead, unset the variable
  and connect again. With a saved key, it offers `Use the saved key` and
  `Paste a new key`.
- The key is never shown: the terminal does not echo it, and it is not kept
  in the input history or in a session. Spaces around it are dropped.
  Enter without a key stops, and nothing is saved.
- Gear Fifth checks the key with one request for the service's model list.
  When the service does not accept it, Gear Fifth says so in one line and
  asks again. When the service cannot be reached, it says why and asks
  whether to save the key without the check.
- The model list can be long: type part of a name to narrow it, then its
  number. Enter takes the suggested model.
- Keys typed before a question is shown answer nothing, and only the first line
  of a pasted answer counts. The question then says `Keys typed before this
  question were ignored.`. Enter alone, Esc then Enter, or Ctrl-D stops at any
  of these questions.
- Text pasted at a question other than the key question is shown by the terminal
  as it arrives, as in any shell. Paste a key only at `Key (Enter stops):`.
- The key is saved only once a model is chosen, in
  `~/.gearfifth/credentials.json`, which only you can read; the model is saved
  in `~/.gearfifth/config.toml`, where other settings stay as they are.
  Stopping at any step saves nothing.
- "A model on this computer" lists the model servers running here, such as
  Ollama or LM Studio, and "Another address" takes the address of an
  OpenAI-compatible server, or a runtime's name for its usual address; neither
  asks for a key.

`gearfifth connect openrouter` skips the list. `gearfifth connect --list` shows
which services are connected and how, by saved key or by the name of the key
variable, never a key. `gearfifth connect --forget openrouter` removes the saved
key and names what in your configuration still uses that service.
`gearfifth connect` reads the key only from the keyboard, never from a pipe or
the command line, where it would stay in your shell history; without a terminal
it stops with one line that says to run it in a terminal or to set the
service's key variable instead. In a session in the full-screen terminal,
`/connect` does the same; see
[connecting a service](FRONTENDS.md#connecting-a-service).

### Saving a key

Instead of setting a key variable in every shell, you can save a service's
key once: run `gearfifth connect SERVICE`, for example
`gearfifth connect openrouter`, and paste the key when it asks. SERVICE is the
name of a hosted service from the table above, or the name of a server you
declared under `[providers.NAME]`. The key is never taken from the command
line. When your configuration would not send a saved key to that server (the
rules are below), `gearfifth connect` says what is in the way and saves no
key.

Words after the service's name are refused before anything runs:
`gearfifth connect openrouter KEY` answers that a key is never given on the
command line, sends nothing to a model and starts no session. The same holds
for words after `connect` that look like a key (twenty characters or more
with letters and digits); other words after `connect` are still a task, as in
`gearfifth connect the database to the api`. In a session, `/connect` takes
at most the service's name; a line such as `/connect NAME KEY` is not run and
not kept in the input history.

At the key prompt, only the first line of a paste is the key; the rest is
dropped without being shown. Paste the key once `Key (Enter stops):` is
shown: what is typed before the prompt appears is echoed by the terminal
itself. Ctrl-Z gives the shell the terminal as it was, and after `fg` the
prompt is shown again with echo off, for the key to be pasted again whole.

Gear Fifth keeps saved keys in `~/.gearfifth/credentials.json`. The file holds
one JSON object that maps each service name to its key, and nothing else. Only
you can read or change it (mode 600), in a folder only you can open (mode
700). After each save and each read, Gear Fifth reads the access back; if it
finds the file or the folder open to other users, including through an
access-control list on macOS, it makes it private and says so once. It does
not read or change the file when the file is a symbolic link, belongs to
another user, has a second hard link or is not a regular file. Only
`gearfifth connect` and `/connect` create the file, and Gear Fifth never
reads one from a project folder.

On a disk that does not keep file permissions (FAT, exFAT, some network
shares, a WSL drive mounted without metadata), the file stays readable by
other users of the computer. Gear Fifth says so once, with the reason, and
does not repeat it at every start. Keep the home folder on a disk that keeps
permissions, or set the key variables instead of saving keys.

Gear Fifth keeps saved keys only in a real folder that you own. When
`~/.gearfifth` is a symbolic link, for example into a dotfiles folder, Gear
Fifth still reads its settings there, but it neither reads nor saves keys
through the link: `gearfifth connect` says to replace the link with a real
folder or to set the service's key variable. A session that needs no saved
key starts as before. When the file is damaged, or sits behind a linked
state folder, a session says so in one line that starts with "Gear Fifth did
not use saved API keys:". A session that needs a key whose variable is not
set stops and names both ways: the variable, and why the saved keys could
not be read.

A saved key is used for one thing: connecting to the server it was saved for.
It is sent in that server's key header and is never put in the environment,
so the commands, hooks, language servers, MCP servers and background jobs that
Gear Fifth starts never receive it. Gear Fifth does not write it to sessions,
exports, crash records, command logs, `/status` or error messages; an error
reply that quotes it shows `<redacted>` instead. When a model's reply or a
command's output quotes a key Gear Fifth sends, saved or from its variable, any
other saved key, or a header value it reads from `headers_env`, that value is
replaced by `<redacted>` in the session journal, in `gearfifth export` and in
crash records ([EXPORT.md](EXPORT.md) lists every such value). Values shorter
than 16 characters are not replaced there, so that ordinary words never change.
The screen and `--json` output show a reply as the server sent it. The agent's
file tools refuse the file, and sandboxed commands cannot open it.

Which key a connection uses: the server's key variable when it is set and not
empty, otherwise the saved key. A variable you name yourself, with
`--api-key-env NAME` or `api_key_env`, is the only source, and so is a
credential header in `headers_env`; naming the service's own variable, such as
`OPENROUTER_API_KEY`, is the same as naming none. A built-in hosted service's saved key goes
only to that service's own address, as its variable does; with another
`endpoint` it is not sent. A server you declared under `[providers.NAME]`
without `api_key_env` uses the key saved for NAME, at the address declared for
it. `provider = "openai-responses"` uses the key saved for `openai`.

To replace a key, run `gearfifth connect SERVICE` again and choose `Paste a new
key`. To remove one, run
`gearfifth connect --forget SERVICE`; removing the last key removes the file.
Deleting `~/.gearfifth/credentials.json` removes every saved key.
`gearfifth connect --list` shows which services are connected and how, never a
key.

A save writes a temporary file next to `credentials.json` and renames it into
place. One left behind by an interrupted save (`.credentials.json.*.tmp`) is
removed by the next save or `--forget`. Two small files beside it hold notes
and never a key: `.credentials.json.notices` (notices not shown yet) and
`.credentials.json.warned` (the warning already given).

The file is not encrypted. Anyone who can read your files can read the keys
in it, for example an administrator, a program you run, or a command you
approve that runs on this machine without the sandbox, which runs as you. A
backup or copy of your home folder contains it. Where that matters, use a key
variable instead.

### Several servers

Declare each server once. `--model SERVER/MODEL` picks any of them for a
session, and [model roles](MODEL_ROLES.md) can use a different server for
subagents or review:

```toml
model = "ollama/qwen3:8b"

[providers.ollama]
[providers.openrouter]

[model_roles.reviewer]
model = "openrouter/qwen/qwen3-coder"
```

Only a name you declared makes a reference. A model ID that merely contains a
slash, such as `meta-llama/Llama-3.1-8B-Instruct`, stays a model ID on the
current server.

## When something goes wrong

- **"model connection to ... failed ...; is the model server running?"** Start
  the server, or check the address in `endpoint`. The text in the parentheses
  says in words what failed, for example `(could not connect: Connection
  refused)` or `(the connection broke while the reply was read: Connection
  reset by peer)`. A llama-server from before build b11521 listens on port
  8080, not 9931; add its address as shown under
  [Keep your choice](#keep-your-choice).
- **"... reads its API key from the environment variable X, which is not set,
  and no key is saved for SERVICE"** Set that variable in the shell that
  starts Gear Fifth, or save the key with `gearfifth connect SERVICE`. When
  the message does not mention a saved key, the variable is one you named,
  with `--api-key-env` or `api_key_env`, and only that variable is read.
- **"the provider at ... rejected the key in X"** The key in that variable is
  wrong or lacks access to the model. With a credential header from
  `headers_env`, the message names that header's variable instead: a header
  such as `Authorization` or `Cookie`, or one whose name holds `key`, `token`,
  `auth` or `secret`. Other headers, such as `X-Title`, are not credentials;
  without a key, the message says that the connection sends none.
- **"the provider at ... did not accept the saved key for SERVICE; run
  gearfifth connect SERVICE to replace it"** The saved key is wrong, expired
  or lacks access to the model. Save the right one with
  `gearfifth connect SERVICE`. A model list that fails the same way says
  "it did not accept the saved key for SERVICE".
- **"... which holds characters an HTTP header cannot carry"** The key or
  header variable named in the message holds something other than printable
  ASCII, such as a character copied from a web page. Spaces and line endings
  around the value are removed before it is sent.
- **"The model wrote its tool call as text; Gear Fifth read it as a tool
  call, with the usual checks and approvals."** The server passed the model's
  call on as text, in the model's own format, and Gear Fifth read it; the task
  goes on. This is said once per session. See
  [Tool calls written as text](#tool-calls-written-as-text).
- **"The model wrote a tool call as text, so nothing was run."** The server did
  not turn the model's tool calls into real ones, and Gear Fifth could not read
  the text as a call: its format is not one of those below, the call is
  incomplete or followed by more text, it names a tool that was not offered,
  or reading calls written as text is turned off. The notice names the server
  setting to check, for example vLLM's `--enable-auto-tool-choice` and
  `--tool-call-parser`, or llama.cpp's `--jinja` with a chat template that
  supports tools. Some models have no tool calls at all; choose another model,
  or use this one as chat-only (see `tools` below). When the server reports
  tool calls for the model, as Ollama (`capabilities` in `/api/show`), llama.cpp
  (`chat_template_caps` in `/props`) and LM Studio (`trained_for_tool_use` in
  `/api/v1/models`) can, the line says instead that Gear
  Fifth could not read the call, also after two corrections, and that another
  model or a larger variant of this one usually makes tool calls reliably.
- **"This server may lack tool calls for this model"** The server refused the
  tool definitions. The message names the setting to check.
- **"the server answered with an error instead of a reply: ..."** The server, or
  a gateway in front of it, answered 200 with an error body instead of a
  stream; the text after the colon is its own. Gear Fifth does not send the
  request again.
- **"the server does not support this request; check --endpoint and the server's
  API (HTTP 501): ..."** The address answers, but not as a model server of that
  API: often another program on that port, or a wrong `api`. The request is not
  sent again. When an error reply is a web page, here and for every other status,
  the line shows the page's title or its text, never its markup.
- **"the server answered with a web page instead of a stream of events (...)"**
  A proxy, login page or gateway answered for the server; the text is the
  page's title. Check the `endpoint`.
- **"the server answered with something that is not a stream of events (...)"** and
  **"the server answered with JSON that is not a model reply (...)"** The server answered
  200 with something Gear Fifth cannot read as a reply. The parentheses name its content
  type, and the server's text follows. Check the `endpoint` and the server's own log.
  Gear Fifth does not send the request again.
- **"the server closed the stream before it sent any event"** (sometimes followed by
  "(it sent only keep-alive comments)"), or **"the server closed the connection without
  a reply"** Nothing of the reply arrived; some services close a request that never
  started (DeepSeek after ten minutes of keep-alive comments). Gear Fifth sends the
  request again, like after a dropped connection, up to three attempts.
- **"the reply from ... was cut off after part of it arrived (...)"** The server stopped
  in the middle of its reply. The part shown is kept; no tool call from that reply was
  run. Send the message again to continue.
- **"the server sent a reply Gear Fifth could not read: FIELD in a ... is ...,
  not ..."** The server sent a field of an unexpected kind; the message names
  it. Report it to the server's makers, or try another model or server version.
- **"the reply ended before the server finished content block N"** or **"... the
  tool call at output N"** The stream stopped in the middle of a block; the
  text shown so far is kept, and no tool call from that reply runs.
- **"the server sent tool-call input after the choice had finished"** A Chat
  Completions server appended tool arguments after marking the answer complete.
  Gear Fifth rejects the batch and keeps the usage the server reported.
- **"the server sent other choices but omitted the requested first choice"**
  Gear Fifth requested one answer. The server returned only higher-numbered
  alternatives. Check the endpoint's Chat Completions response.
- **"Gear Fifth could not read the reply because of an error of its own (...)"** A fault
  in Gear Fifth. Report it with the crash record that the message names.
- **"... runs with a 4,096-token context window; Gear Fifth works best with at
  least 16,000 for tool work"** The server loaded the model with a small
  window, so Gear Fifth summarizes the conversation often, and a small model
  may lose track of the task. The line ends with the one change that gives
  that server a larger window, such as llama.cpp's `-c 32768`. Nothing is
  refused; the task goes on.
- **Replies stop early** with "Incomplete reply". The server's own output limit
  was reached. The `mlx` server table already asks for 8192 tokens; for another
  server, see `max_output_tokens` in the reference below.
- **A chat-only model** works in Plan mode: it answers from the conversation
  only and cannot read your files, and Gear Fifth says so once. In Build mode it
  answers too, and Gear Fifth says once that Build needs a model with tool calls.
  TDD mode needs tool calls: it refuses a chat-only model and points to Plan.

## Edits that allow small differences

Smaller models often copy the text they want to replace with a space too many
at a line end, with LF line ends for a file that has CRLF, or with straight
quotes for typographic ones. The edit tool first looks for the old text
exactly. Only when it occurs nowhere does it compare once more, with these
differences set aside in the file and in the old text:

- whitespace at the end of a line; whitespace at the very end of the old text
  counts only where the place found ends at a line end of the file;
- the carriage return of a CRLF line end;
- the typographic quotes ‘ ’ ‚ ‛ and “ ” „ ‟, read as `'` and `"`.

Indentation, spaces inside a line and every other character must still agree,
and so must the line breaks. The edit is made only when exactly one place
matches. With two or more, or with none, it is refused and the file stays as it
is, as when an exact match fails. A file with a NUL character is matched
exactly only.

The place found is the file's own text. Lines that the model's new text keeps
as its old text had them stay byte for byte as they are in the file; lines it
adds or changes get the file's line ends where the file uses one kind. The
approval shows the change as a diff against the file, so what you approve is
what is written.

When the old text occurs more than once exactly, the edit reports the first
four matching positions (or fewer) and says if more exist. Lines and columns
start at one, and columns count Unicode characters. The model can read around
those positions and retry with enough surrounding text to identify one match.
An edit can also set `at_line` to the one-based line number shown by `read`.
The exact old text must start once on that line and may span later lines. If the
file changes after the read, the model must read it again before editing.

When no place matches, the model is told which lines of the file are most like
its old text, with their numbers, so that it can correct its next edit.

To match exactly only, as before, with the short "old did not match" reply:

```toml
[tolerant_edits]
enabled = false
```

## Reference

The quick start covers the usual cases. The settings below exist for servers
with unusual needs. A preset sets them for its server already, so only change
one when a server needs it.

### Context window

Before the first task with a model, Gear Fifth asks a local server for the
window it runs that model with, where the server reports it:

| Server | Where the window comes from |
| --- | --- |
| Ollama, its own API | Gear Fifth sets it; Ollama's `/api/ps` reports it after the first reply |
| Ollama, OpenAI-compatible API | `context_length` at `/api/ps`, once the model is loaded |
| llama.cpp | `n_ctx` at `/props`; in router mode at `/props?model=MODEL`, once the model is loaded |
| LM Studio | the loaded model's context length at `/api/v1/models`, once it is loaded |
| vLLM, SGLang | `max_model_len` at `/v1/models` |

A window that is known only once the model is loaded is read again after the
first reply. mlx-lm and other servers do not report one, so it stays unknown.
When the window is smaller than 16,000 tokens, Gear Fifth says so once, in one
line that names the fix for that server: `-c 32768` for llama.cpp,
`--max-model-len 32768` for vLLM, `--context-length 32768` for SGLang, loading
the model again with a context length of 32768 in LM Studio, or
`OLLAMA_CONTEXT_LENGTH=32768` for Ollama. Nothing is refused. `/status` shows
the window and where it comes from.

With a known window, Gear Fifth summarizes the conversation when the next
request would not fit with room for the reply: at the start of a task, and
also between the tool rounds of one task, before a server could drop or refuse
part of it. The room for the reply is the model's `max_output_tokens`, or else
a quarter of the window up to 8,192 tokens. The summary is the one
[compaction](USAGE_ACCOUNTING.md) always writes, and the model is told nothing
new: your requests are kept word for word and the model's summary of the work
replaces the rest. Within a task, the first summary keeps the task's tool
rounds as they are and covers earlier tasks; when that is not enough, a second
one covers the task's rounds too. At most two run before the model replies
again, and after one fails the task goes on without more. Each summary within a
task shows one quiet line where it happened, in the terminal, the desktop app,
the VS Code panel and ACP editors: `Summarized the
conversation so far to fit the model's context window; the task goes on.` To
summarize only at the start of a task, as before:

```toml
[limits]
compact_within_task = false
```

Gear Fifth sizes the next request from the token counts the server sends with
each reply (`stream_usage`, on by default), plus about one token for every 3
bytes added since. Without counts, the whole request is sized that way. Without
a known window, Gear Fifth summarizes only after the server says the
conversation is too long.

To use a window Gear Fifth cannot read, declare it once per model; a declared
window is used as it is, and the server is not asked:

```toml
[providers.llamacpp.models."model.gguf"]
context_window = 32768
```

Use the window the server actually runs with, not the largest one the model
was trained for. On Ollama's own API, `context_window` is the window Gear Fifth
asks Ollama for.

### Choosing a model

- `model = "NAME/MODEL"` selects the model `MODEL` on the server declared as
  `[providers.NAME]`. `--model NAME/MODEL` does the same for one session.
- `model = "MODEL"` keeps the current server and changes only the model.
- The older single-server keys still work unchanged: `provider` (`anthropic`,
  `openai`, `openai-responses`, `ollama`, `openai-compatible`, or any server
  name from the table above), `model`, `endpoint` and `api_key_env`. They take no other settings; to declare limits
  or switches, use a `[providers.NAME]` table. When `model` is a reference,
  these older keys are not used. `--endpoint` and `--api-key-env` cannot be
  combined with a reference, because a declared server's key goes only to its
  declared address.
- Without `--provider`, the default server is `anthropic`.

### `[providers.NAME]`

`NAME` uses letters, digits, `.`, `-` and `_`. A name from the table above
selects that preset; `preset` selects one under another name.

| Key | Values | Default |
| --- | --- | --- |
| `preset` | a server name from the table above | the table name, when it is one; a hosted service found from `endpoint` |
| `api` | `chat`, `responses`, `anthropic` or `ollama` (Ollama's own chat API, see [Ollama](#ollama)) | `ollama` for the `ollama` server at its usual address without `stream_usage` or `max_tokens_field`; otherwise the preset's, else `chat` |
| `endpoint` | the base URL, up to `/v1` where the server uses it | the preset's address |
| `api_key_env` | the name of the variable that holds the key; then only that variable is read | the preset's variable, sent only to the preset's own address, and the key saved for NAME when the variable is not set; otherwise the key saved for NAME, if any |
| `headers` | `{ Name = "value" }`, up to 16, plain values only | none |
| `headers_env` | `{ Name = "VARIABLE" }`: the header's value comes from that variable | none |
| `auth` | `"x-api-key"` or `"bearer"`, for `api = "anthropic"` only | `"x-api-key"` |
| `stream_usage` | `false` stops asking for token counts in the stream, for servers that refuse `stream_options`; for `api = "chat"` only | `true` |
| `max_tokens_field` | `"max_tokens"` or `"max_completion_tokens"`, for `api = "chat"` only | `max_completion_tokens` for OpenAI, `max_tokens` otherwise |
| `keep_alive` | how long Ollama keeps the model loaded after a request: a duration such as `"30m"` or `"2h"`, whole seconds, `0` to unload at once or `-1` to keep it; for `api = "ollama"` only | not sent: Ollama's own default, 5 minutes |

Credential headers (`Authorization`, `X-API-Key`, `Cookie` and similar) are
refused in `headers`: put them in `headers_env`, so the value stays in the
environment. A header value must be printable ASCII, with tabs allowed inside
it as HTTP allows; a value in `headers` with other characters, or with spaces or
tabs at either end, is refused when the configuration loads. Without
`api_key_env`, a preset sends its own variable to its own address, or the key
saved for the server when that variable is not set. Any other server sends the
key saved for its name with `gearfifth connect NAME`, and none when no key is
saved, also with `api = "anthropic"`, which suits a local Anthropic-compatible
server.

A server that ignores the request to stream and answers with one whole JSON
reply works as well; its answer is used as it is.

### `[providers.NAME.models.KEY]`

`KEY` is what you write after `NAME/`. Quote it when it has characters other
than letters, digits, `-` and `_`, for example `[providers.ollama.models."qwen3:8b"]`.

| Key | Values | Default |
| --- | --- | --- |
| `id` | the model ID the server expects, when it differs from `KEY` | `KEY` |
| `context_window` | tokens, 1 to 4294967295; on Ollama's own API, the window Gear Fifth asks for | read from a local server where it reports one (see [Context window](#context-window)); otherwise unknown |
| `max_output_tokens` | tokens per reply, at most `context_window` | the server's own default (the `mlx` preset sets 8192); with `api = "anthropic"`, 8192, or 32000 for a model with a 1,000,000-token window |
| `temperature` | 0 to 2 | the server's own default |
| `effort` | `none`, `minimal`, `low`, `medium`, `high`, `xhigh` or `max`; `--effort` overrides it | none |
| `tools` | `false` makes the model chat-only: it receives no tool definitions | `true` |
| `replay_reasoning` | `true` sends reasoning the server returned back with later requests, `false` never; see [Reasoning](#reasoning) | for a local server, the reasoning of the current turn only; otherwise none |
| `send_effort` | `false` never sends an effort, for templates that refuse one | `true` |
| `parallel_tool_calls` | `true` or `false` is sent as the server's `parallel_tool_calls` setting; not with `api = "anthropic"`, which has no such setting; `api = "ollama"` has none either and does not send it | not sent |

A model you do not declare can still be used as `NAME/MODEL`; its limits are
then unknown.

### Reasoning

Some servers return the model's reasoning in a separate field
(`reasoning_content`, `reasoning`, or `thinking` on Ollama's own API). Gear
Fifth keeps it with the reply in the session. Reasoning written inside the
reply text is shown as text.

For a local server (Ollama, llama.cpp, LM Studio, vLLM, SGLang, mlx-lm), Gear
Fifth sends back the reasoning of the replies since your last message, in the
field the server used, and no earlier reasoning. Within a task, each request
then only adds to the end of the one before, which lets the server reuse its
cache instead of reading the whole conversation again; it is also what the
gpt-oss and Qwen models' guidance asks for during tool use. Set
`replay_reasoning = false` for a model to send no reasoning back.

With `replay_reasoning = true`, Gear Fifth sends all of that reasoning back in
the same field with later requests. DeepSeek in thinking mode with tools, and
OpenRouter while tools are in use, ask for it in their documentation. No
hosted service's preset turns it on, because this setting is not yet verified
against those live services.
When a server refuses a request and its message mentions reasoning, the error
ends with `set replay_reasoning = true for this model`; set it for that model:

```toml
[providers.deepseek.models.deepseek-reasoner]
replay_reasoning = true
```

With `api = "chat"` or `api = "responses"`, a reply that holds only reasoning,
for example one cut off at the output limit, is followed by the text
`(no answer)` in later requests, so that the turns keep alternating. With
`responses`, the reply's encrypted reasoning item comes first and that text
after it. The `responses` case is checked against a local imitation of the
Responses API only, not against OpenAI's service.

### Tool calls written as text

Some servers pass a model's tool call on as reply text, in the format the model
was trained on, instead of as a tool call; Ollama, llama.cpp, LM Studio and
vLLM can each do this when their parser for the model is missing or fails.
Gear Fifth then reads the call from the text itself, for these formats:

| Format | Models | Written as |
| --- | --- | --- |
| Hermes | Hermes, Qwen 2.5 and Qwen 3 | `<tool_call>{"name": ..., "arguments": {...}}</tool_call>` |
| Qwen XML | Qwen3-Coder, Qwen 3.5 and later | `<tool_call><function=NAME><parameter=KEY>value</parameter></function></tool_call>` |
| Mistral | Mistral, Devstral | `[TOOL_CALLS]NAME[ARGS]{...}`, or `[TOOL_CALLS][{"name": ..., "arguments": {...}}]` |
| Harmony | gpt-oss | `<\|channel\|>commentary to=functions.NAME <\|constrain\|>json<\|message\|>{...}<\|call\|>` |
| JSON | small models, such as Qwen 2.5 on Ollama | the whole reply is `{"name": ..., "arguments": {...}}`, or a list of them, or one code block holding only that |

The JSON form also takes `"parameters"` for the arguments, the arguments as a
JSON string, and the `{"type": "function", "function": {...}}` wrapper. It is
read only when the reply holds nothing else, every name is an offered tool and
the arguments fit that tool's parameters; a JSON example in an answer stays
text. Such a reply says nothing but which offered tool to call with what, as a
tool call does, and it gets the same checks and approvals.

A reply read as a call is shown as its tool line and question, as a call the
server sent is, not as the text the model wrote. While a reply streams, text
that may still become a call (a reply that opens with the start of a call
object, or a call marker outside a code block) waits until the reply ends or it
can no longer be one; other text, also text that starts with a brace, is shown
as it comes.

A call read this way is the same as one the server sent: its arguments are
checked, Plan mode, denied tools and the sandbox apply, Gear Fifth asks
before a change or a command as usual, and the session keeps it as a tool call
(with the format, as `recovered_from`). Nothing is added to what the model is
told, so reading costs no tokens. Gear Fifth reads only what is clearly a call:

- the calls end the reply, with nothing after them and no other call markup
  before them: text after a call is talk about it, so it stays text;
- each call is complete, names a tool that was offered for this request, and
  has arguments that read as written, without repairs;
- a call inside a code block, or after a backtick, is an example, and a call
  copied from a file, a command's output or your message is a quote; both stay
  text;
- a reply that already holds a tool call, or that was cut off at the output
  limit, is not read for more.

In a reply without text, the call may also stand at the end of the model's
reasoning, where some servers leave it.

When a reply is shaped as a call that cannot be read (it names a tool that was
not offered, its arguments do not fit, or text comes before or after it), Gear
Fifth tells the model what was wrong and how to call a tool, and the model tries
again, at most twice per task. You see
`Gear Fifth could not read the model's tool call; it told the model what was
wrong and asked again.` for each try. If it still cannot be read, the task ends
with "nothing was run", as described under
[When something goes wrong](#when-something-goes-wrong).

A model on a local server (the `ollama`, `llamacpp`, `lmstudio`, `vllm`,
`sglang` and `mlx` presets) is also told, in one sentence of the system prompt,
to answer a message that needs no tool, such as a greeting, in plain text.

To turn this off, so that a call written as text is never run, add to your
user file `~/.gearfifth/config.toml`:

```toml
[text_tool_calls]
enabled = false
```

A project's configuration cannot change this setting.

### What Gear Fifth reads, and when

- The configuration names variables, never key values. A key is read from its
  variable, or else from the saved keys, only when Gear Fifth connects to that
  server or lists its models, and is hidden from error messages.
- `[providers]`, `model_roles` and `model` are read from your user file and the
  command line only. A project file cannot choose the model, declare a server,
  an address, a key variable or a header, even with `--trust-project`.
- Only a declared server's name, written exactly, makes `NAME/MODEL` a model on
  that server. Any other text is a model ID on the session's server, as many IDs
  are (`Qwen/Qwen2.5-Coder-32B-Instruct`, `meta-llama/Llama-3.1-8B`). When the
  part before the slash is close to a declared server's name, in `model`,
  `model_roles` or `--model`, a warning when the session opens says that the
  model ID goes to the session's own server and names the declared servers;
  `/model` says the same when it switches.
- Gear Fifth does not fetch a model catalogue and does not contact a server
  when it starts with a model set. `gearfifth connect` asks the usual local ports
  whether a known server answers, and looks up the runtimes' program names on
  your `PATH` without running them (see
  [Finding model servers](#finding-model-servers-on-this-computer));
  `gearfifth connect`, `gearfifth models` and `/model` ask only the servers they list for their
  models, and `gearfifth models` and `/model` ask the usual local ports too. A
  hosted service is asked for its list only when its key is saved or set, and
  only at its own address. Limits come from your
  configuration. When you declared no window, the first task with a local
  server reads it from that server, as [Context window](#context-window)
  lists, with the same headers as the server's requests; on Ollama's own API
  it also reads the model's trained window and thinking levels from
  `/api/show`. `gearfifth connect` saves no window for Ollama at its usual
  address, because Gear Fifth sets that one itself.
- Unknown limits stay unknown. Without a context window, or without token
  counts from the server, Gear Fifth summarizes only after the server reports
  that the conversation is too long. Without token counts, usage stays unknown
  and is never counted as zero.
