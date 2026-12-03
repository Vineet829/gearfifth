# External tools through MCP

Gear Fifth can use the tools and read the resources of Model Context Protocol
(MCP) servers that you set up, and run their prompts when you choose one: a
program Gear Fifth starts (stdio), or a server at an address, over Streamable
HTTP or the older HTTP+SSE transport. No servers are set up by default.

## Set up a server

Add a server Gear Fifth starts: put its command after `--`, exactly as the
server's own documentation gives it.

```sh
gearfifth mcp add files -- npx -y @modelcontextprotocol/server-filesystem ~/notes
```

Add a server that runs at an address. When it needs a token, set the token in
an environment variable and name that variable:

```sh
export DOCS_TOKEN=...    # in your shell profile, not in Gear Fifth's settings
gearfifth mcp add docs --url https://docs.example.com/mcp --token-env DOCS_TOKEN
```

Gear Fifth finds whether a server at an address uses Streamable HTTP or the
older HTTP+SSE transport. A server that asks you to sign in needs no token
variable; see [Servers that ask you to sign in](#servers-that-ask-you-to-sign-in).

A server Gear Fifth starts receives only `PATH` and the variables you name with
`--env`, repeated for each one. A Gear Fifth that a command runs also passes that
command's markers on (`GEARFIFTH_RUN`, with the descriptors `GEARFIFTH_RUN_FDS`
names), so that the server ends with the outer command:

```sh
gearfifth mcp add tracker --env TRACKER_TOKEN -- /path/to/tracker-server --stdio
```

Check that a server starts and see its tools. This starts it (or connects to
it), lists its tools, stops it, and changes nothing:

```sh
gearfifth mcp test files
```

```text
Testing files: /usr/local/bin/npx -y @modelcontextprotocol/server-filesystem /home/you/notes
It answered in 1.0 s and offers 16 tools:
  read_file, read_text_file, read_media_file, read_multiple_files, write_file,
  ...
Sessions you start now can use it in Build mode; each call asks you first, also on Auto.
```

The last line says how sessions use the server. It is the same on Ask and on
Auto, because each call asks you first; Sandbox asks nothing, so there only
the tools in `trusted_tools` run, and the others are refused with a line that
says so. When `denied_tools` includes `mcp`, it says that sessions do not offer
the server and what to change. When `trusted_tools` lists some of its tools
(see [Settings reference](#settings-reference)), the line names them. Ctrl-C,
or a closed terminal, stops the test and the server it started.

`gearfifth mcp list` shows your servers, each program as the absolute path that
starts (see `command` in the [Settings reference](#settings-reference)), whether
their variables are set, their sign-in, the tools that run without asking, and the
servers the current folder's project declares, each with the file that declares it
and its state:

```text
files    stdio  /usr/local/bin/npx -y @modelcontextprotocol/server-filesystem /home/you/notes
         runs without asking: read_text_file
notes    http   https://notes.example.com/mcp
         signed in
tracker  stdio  python3 tools/tracker.py
         in .mcp.json · waiting for your yes (/mcp in a session asks)
2 servers in ~/.gearfifth/config.toml and 1 in this project. Check one with: gearfifth mcp test NAME
```

`gearfifth mcp remove NAME` removes one of your servers, its `trusted_tools` with
it (a line says which). When you are signed in to it, it also signs out, as
`gearfifth mcp logout NAME` does; a sign-in that another of your servers at the
same address uses is kept. `gearfifth mcp test`
tests only your own servers: a project's server starts only after your yes,
which `/mcp` asks for. `gearfifth help mcp` lists all of this.

The commands write `~/.gearfifth/config.toml` (readable only by you, in a folder
only you can open). Other settings and comments in that file stay as they are,
and each change is checked as a session start checks it before the file is
replaced. Only the names of variables are saved, never their values. A name
that is already set up is not replaced: remove it first. `remove` takes out
only a server written as its own `[mcp_servers.NAME]` table, as `add` writes
it. When a change would not read back exactly as intended, for example in a
file that declares `mcp_servers` as one inline table, nothing is written and
the message says to edit the file by hand, as shown below. A file or folder
you made read-only is left as it is, and an argument that is not valid UTF-8
text, which the file cannot hold, is refused; in both cases nothing is written
and the message says why. A variable name for `--env` or `--token-env` must be the name
of a variable: a text that looks like a token instead (such as `ghp_...`,
`github_pat_...` or `AKIA...`, or a long name of mixed case with digits) is
refused without being repeated, and nothing is saved. When `~/.gearfifth/config.toml` is a symbolic link,
for example to a dotfiles folder, `list` and `test` read the file it points to,
as sessions do; `add` and `remove` do not rewrite it, and name the table to
change there by hand. A link to a file that does not exist, or a file that
cannot be read, stops every `gearfifth mcp` command with one line naming it.

### In a session: `/mcp`

Sessions read the servers and the variables when they start, so start a new
session after you change the file by hand. Then ask for the integration in
ordinary conversation.

In a session, `/mcp` is the one place for your servers. It shows each server
under where it is declared, with its state: connected (with its tool count, and
the resources and prompts it offers), not started yet, failed (with the
reason), failed 3 times in a row, its sign-in (signed in, sign-in needed,
sign-in expired), waiting for your yes, off for this session, off in this
project, refused (with the reason), or needing a variable. What a server offers
is known only once it runs: `/mcp` never starts a server to find out. In the
full-screen terminal it is a list: type part of a name or move with the arrow
keys, and Enter shows what you can do with that server, each with one key:

- `c` connect now, or `r` reconnect, which also clears a count of failures in a
  row;
- `s` sign in or sign out, for a server at an address that you sign in to;
- `p` its prompts (see [Resources and prompts](#resources-and-prompts));
- `o` turn it off or on for this session;
- `x` remove it from your configuration, after a `y`, with its `trusted_tools`,
  signing out as `gearfifth mcp remove` does; this session forgets what you
  allowed for it;
- for a project's server, the question that allows it in this project.

The last row, Add a server…, asks what `gearfifth mcp add` asks (a name, then
`p` for a program Gear Fifth starts with its command and variables, or `a` for
an address and its token variable), saves the server in
`~/.gearfifth/config.toml` and makes it usable in this session at once, also
in a session that had no MCP server before. It starts from nothing that was kept
for an earlier server of that name; when this session still holds `trusted_tools`
under that name, it asks whether they apply to the new server, and they do only
after `y`.

```text
  ── MCP servers ────────────────────────────────────────────────────── 5 rows
  Filter: type part of a name
  Available in Build mode; each call asks you first, also on Auto.
  Enter on a server shows what you can do with it.
  Your configuration · ~/.gearfifth/config.toml
  › broken      failed 3 times in a row; reconnect t…  /nonexistent/mcp-server
    everything  connected · 18 tools · 8 resources, 4 prompts  /usr/local/bin/npx -y @…
    notes       connected · 1 tool · signed in   https://notes.example.com/mcp
    Add a server…
  This project
    tracker     waiting for your yes  npx -y @modelcontextprotocol/server-eve…
  ↑↓ move · PgUp PgDn page · Home End first, last · Enter choose · Esc close
```

`/mcp login NAME` signs in and `/mcp prompts [SERVER]` opens the prompts, the
same flows as the list's keys. Outside the full-screen terminal, `/mcp` prints
the same states, one line each, with where each server is declared. `/status`
counts the servers the session may use and the project's servers that wait for
your yes.

## Servers that ask you to sign in

Many hosted MCP servers ask you to sign in through the browser instead of
taking a token. Add such a server with its address only, then sign in:

```sh
gearfifth mcp add notes --url https://notes.example.com/mcp
gearfifth mcp login notes
```

When you add a server in a terminal and it asks for sign-in, `add` offers it
at once (`Sign in now? [Y/n]`). Signing in looks like this:

```text
Signing in to notes (https://notes.example.com/mcp) with https://auth.example.com.
Your browser opens the sign-in page. If it does not, open this address:
  https://auth.example.com/authorize?response_type=code&client_id=...
Waiting for the sign-in, up to 5 minutes (Ctrl-C stops).
If the browser is on another computer, paste here the address it ends on (it starts with http://127.0.0.1:53121/callback).
Signed in to notes. Sessions can use it now; gearfifth mcp logout notes signs out.
```

Sign in in the browser; the page then says to return to the terminal. On a
computer without a browser (over SSH, for example), open the address in a
browser anywhere; after you sign in, that browser goes to an address starting
with `http://127.0.0.1:...` that does not load. Copy that whole address from
its address bar and paste it at the prompt.

`gearfifth mcp list` and `gearfifth mcp test NAME` show `signed in`,
`sign-in needed` or `sign-in expired`, with the command that signs in.
`gearfifth mcp logout NAME` signs out: it asks the server to revoke the tokens
when the server offers that, and removes them.

Inside a session, a call to a server that needs sign-in fails with one line
that says how to sign in, and `/mcp` shows `sign-in needed`. In the full-screen
terminal, `/mcp login NAME`, or `s` on the server in `/mcp`, runs the same
sign-in in the browser without leaving the session (Esc stops it); the next
call uses it. Other frontends name the terminal command instead. A server
that asks for sign-in does not count as failing.

The token is asked for the server's own address, the narrowest resource (MCP
2025-11-25, Authorization, Resource Parameter Implementation), also when the
server's sign-in information names a parent address on the same server. When
the sign-in service issues tokens only for that broader address, Gear Fifth says
so, and asks once (`Sign in for https://...? [y/N]`, or a `y`/`n` list in a
session) before it signs in for it; without a yes nothing is saved.

The addresses a server names for its sign-in (its sign-in information, its
sign-in service and the service's endpoints) must be public internet addresses:
each name is looked up before each request, as page reading looks it up, and a
private, loopback or link-local address is refused with a line that names it.
A server on this computer may name any address, and a server at a private
address you set up may name private addresses too.

Gear Fifth renews a sign-in by itself before it expires, and once more when the
server refuses a token. One renewal runs at a time, also across Gear Fifth
processes: another one waits for it (up to 30 seconds) and then uses the token
it saved. When renewal fails, the message names the command that
signs in again. A server that asks for more access than you signed in for says
so; the next `gearfifth mcp login NAME` asks for it together with what you had.

Nothing about a sign-in is typed on a command line: `login` and `logout` take
only the server's name.

### When a server cannot register Gear Fifth by itself

Most sign-in services register Gear Fifth when you sign in. When one does not,
the message says so. Register an app with that service yourself, as a desktop
or native app, with the redirect address `http://127.0.0.1/callback` (the
service must accept any port on 127.0.0.1, as the OAuth rules for apps on your
computer require), and put its client ID in the server's settings:

```toml
[mcp_servers.notes]
url = "https://notes.example.com/mcp"
oauth_client_id = "the-client-id"
```

Then run `gearfifth mcp login notes` again. Gear Fifth uses only a client ID; a
service that also requires a client secret for such an app cannot be used this
way.

## When MCP tools can be used

MCP tools are offered in Build mode only. Plan mode only reads, and TDD
mode keeps every change inside its test cycle, while Gear Fifth cannot see what
an external tool changes; `/mode build` switches to Build.

An MCP server is a program or service that the rules cannot check and the
sandbox cannot hold. So every use of a server, its listing and each call, asks
you first, on Ask and on Auto. Sandbox asks nothing, so it refuses such a
use instead, with the line `Sandbox asks nothing, so this was not done.
Switch to Ask or Auto (Shift-Tab, /ask or /auto) to be asked first.`; a tool in
`trusted_tools` runs there without a question. The
question shows the server, the tool and its arguments, and offers the usual
answers. In the full-screen terminal it is a box titled `Use a tool of docs`
that asks `Use search?`; in plain output (a pipe or `TERM=dumb`) it reads:

```text
  ◆ Approval required

  Tool: mcp · Effects: external
  MCP docs · call search (external service)
  {"q":"x"}
  s allows search of docs until exit.

  ! Auto asks before each MCP use, because the rules cannot check what a server does.
  allow? [y yes / s yes, for this session / n no] · d details · Esc stop
```

- `y` runs this call once.
- `s` lets this tool of this server run without asking until you exit, with any
  arguments; it also lets the model list that server's tools. It belongs to the
  server as it is declared now, what it starts or where it connects: a server
  that you remove, change or replace with another of the same name is asked
  about again. A change of permissions (Ask, Auto, Sandbox), or a mode change, ends it, as it
  ends every `s`. With `approval = "always"` there is no `s`.
- `n` declines. The same call is not asked again in that task.

A tool runs without asking only when you allowed that exact tool of that exact
server: with `s` in this session, or in your own configuration with
`trusted_tools` (see [Settings reference](#settings-reference)), which goes with
the server's table when you remove it. A server that describes a tool as
read-only or harmless does not change this: the question says so ("The server
marks this tool read-only; Gear Fifth asks all the same.") and asks. Gear Fifth
clears those marks when the server announces a change to its tools, a fresh
listing starts, or the connection closes. Each current page can supply new marks.
A project file can never let a tool run without asking. A resumed session asks again:
an `s` ends with the session's process, while `trusted_tools` is read from your
configuration again. The session's journal records each question and answer.

Gear Fifth starts or connects to a server on its first use in a session, not
before, unless you choose Connect now in `/mcp`.

The server that `[browser] server` names is the browser's: in the OS sandbox it is
refused on the `mcp` tool too, as the browser is (see
[ISOLATION.md](ISOLATION.md)).

## Servers that come with a project

A project folder can declare its own servers, in `.mcp.json` at its root (the
file many MCP clients read) and in `mcp_servers` tables of its
`.gearfifth/config.toml`, with or without `--trust-project`. The project folder
is the folder the session works in (the current folder, or `--workspace`): the
same files in folders above it, such as the root of a repository the session
starts in a sub-folder of, are not read, and answers are kept per folder. A cloned
repository could declare any command there, so a project's server is never
started and its tools are never offered until you have seen exactly what it is
and said yes for this project. The session says when servers wait:

```text
! This project declares MCP servers that stay off until you allow them: tracker in .mcp.json. /mcp shows each one and asks.
```

Choose the server in `/mcp`; the question shows the program that starts, as the
absolute path that the start runs (found on your `PATH` the way the start finds
it, and where a link leads), its arguments, the command as the file writes it,
the variables of yours it passes on, every value and header the project sets for
it, in full and as the file writes them, and the file that declares it. Nothing
is cut: long lines wrap, control characters are shown as escapes, and a
declaration longer than the screen scrolls with PgDn and PgUp, with a line that
says which part is on the screen. `y` counts only once the end of the
declaration has been on the screen; before that it says to read on. A screen too
small to show any of it says so, and only `n` or Esc answer it there.

```text
  ── Allow tracker from .mcp.json? ───────────────────────────────── 2 choices
  Filter: y or n
  Starts: /usr/local/bin/npx -y @modelcontextprotocol/server-everything@2.3.1
  As .mcp.json writes it: npx -y @modelcontextprotocol/server-everything@2.3.1
  Passes these of your variables to it: USER.
  Sets for it: TRACKER_MODE=fast
  Sets for it: TRACKER_USER=${USER:-someone}
  Declared in .mcp.json in this project. Your answer is kept in your Gear
    Fifth folder, not in the project; a changed declaration, or another program
    found for it, asks again. Each call still asks you first.
  The whole declaration is shown.
    y  Yes, allow it in this project
  › n  No, keep it off
```

`y` allows it in this project; `n` keeps it off and quiet (`/mcp` can allow it
later); Esc leaves it waiting. The answer is kept for this project folder, this
exact declaration, values and headers included, and the program the question
showed (its path, and the file a link there led to), in
`~/.gearfifth/mcp-projects/`, never in the project. A changed declaration, or
another program found for it, waits for your yes again; and when the server
starts, its program is found again and refused, with a line that says so, if it
is not the one you allowed. Each call of an allowed server is still asked, as above. A
project's server that asks you to sign in signs in only after that yes:
`/mcp login NAME` says to allow it first, and after the yes `s` in its row of
`/mcp` signs in.

`.mcp.json` has an `mcpServers` object with one entry per server:

```json
{
  "mcpServers": {
    "tracker": {"command": "python3", "args": ["tools/tracker.py"],
                "env": {"TRACKER_TOKEN": "${TRACKER_TOKEN}", "TRACKER_MODE": "fast"}},
    "docs": {"type": "http", "url": "https://${DOCS_HOST:-docs.example.com}/mcp",
             "headers": {"Authorization": "Bearer ${DOCS_TOKEN}", "X-Team": "tools"}}
  }
}
```

- An entry without `type` (or with `"type": "stdio"`) is a server Gear Fifth
  starts, with `command`, `args` and `env`; `"type": "http"` (or
  `"streamable-http"`) is a server at `url`, with `headers`; `"type": "sse"` is
  one at `url` over the older HTTP+SSE transport. `timeout` is in milliseconds.
- `env` and `headers` may hold the project's own values, such as
  `"TRACKER_MODE": "fast"`; they are shown in the question in full, also when a
  value looks like a credential, since it is the project's own. A header that
  Gear Fifth sets itself, such as `Accept` or `Mcp-Session-Id`, cannot be set.
- `${VAR}` and `${VAR:-default}` are filled in from your environment, in
  `command`, `args`, `url`, `env` and `headers`, only after your yes; before
  it, the question names each variable that would be passed. (Only the command
  word is filled in before, to find the program the question shows.) A variable
  set to nothing counts as set. A server that needs a variable that is not set
  waits until it is set, and says which one.
- A project cannot change how its program, or what it loads, is found: a
  declaration that sets `PATH`, `HOME`, `XDG_CONFIG_HOME`, `XDG_DATA_HOME`,
  `PYTHONPATH`, `PYTHONHOME`, `PYTHONSTARTUP`, `PYTHONUSERBASE`, `NODE_OPTIONS`,
  `NODE_PATH`, `PERL5LIB`, `RUBYLIB`, `RUBYOPT`, `GEM_HOME`, `GEM_PATH`,
  `BASH_ENV`, `ENV`, `JAVA_TOOL_OPTIONS`, `CLASSPATH`, `GOFLAGS`, `GOPROXY` and
  the like, or any variable starting with `LD_`, `DYLD_`, `npm_config_`, `UV_`,
  `PIP_`, `PIPX_`, `YARN_` or `COREPACK_`, is refused with the reason.
- A project can never use a variable that holds a model provider credential,
  and never let tools run without asking (`trusted_tools`, `alwaysAllow`,
  `autoApprove`). Such a declaration is refused with the reason, in the
  session's first lines, `/mcp` and `gearfifth mcp list`; so is one with a
  setting Gear Fifth does not support, such as `headersHelper`.
- A `.gearfifth/config.toml` server uses the settings below, without
  `trusted_tools`. As in `.mcp.json`, `${VAR}` in its `command`, `args` and `url`
  is filled in only after your yes, and the question names each variable of
  yours it would pass, also the ones its `env` names.
- A file larger than 1 MiB, one that is not valid JSON or TOML, one that gives a
  name twice, or one that leads outside the project is not read, and the
  session says why; the rest of the session is unchanged. At most 64 of a
  project's declarations are read, and the session names at most three refused
  ones in its first lines; `/mcp` shows the rest.
- A name your configuration or an enabled plugin declares is theirs: the
  project's declaration of that name is not used, and the session says so
  ("MCP server docs in .mcp.json is not used: your configuration declares a
  server named docs, which is used"). In the project, `.gearfifth/config.toml`
  wins over `.mcp.json` the same way.

## Resources and prompts

Besides tools, a server can offer resources, such as documents and records it
can hand over, and prompts, ready-made requests that you fill in and send.

**Resources** are read by the model through the `mcp` tool, under the same
rules as tool calls: in Build mode, and each listing and each read asks you
first, on Ask and on Auto, showing the server and the address:

```text
MCP docs · read docs://guide/setup.md (external service)
s allows listing and reading the resources of docs until exit.
  allow? [y yes / s yes, for this session / n no] · d details
```

`s` on a resource question lets the model list and read that server's
resources until you exit, any address the server gave; it does not cover the
server's tools, nor another server. `resources/read` in `trusted_tools` of your
own configuration does the same in every session (see
[Settings reference](#settings-reference)).

An address is sent only to the server that gave it: an address from its list
of resources, one that one of its resource templates describes, or a link in
one of its tool results. A read of any other address is refused before you
are asked. The model gets the text as it is, marked as data from that server
and never as instructions, and cut at the session output limit with a line
that says how much was shown. Content that is not text, such as an image or a
file, is named with its type and size and left out.

**Prompts** are yours to run; the model is never offered them. In the
full-screen terminal, `/mcp prompts` lists a server's prompts with their
descriptions; `/mcp prompts NAME`, or `p` on a server in `/mcp`, lists those of
one server. With several servers you choose one first, and only that one
starts. Choose a prompt with the arrow keys, then fill in its arguments, one at
a time: a required one needs a value, Enter skips an optional one, and Esc
stops without sending anything. Gear Fifth then shows the prompt's text and
asks before it sends it as your message; PgUp and PgDn scroll a long text.

```text
  Prompt summary from docs (topic = tests), not sent yet:
  │ Summarise tests.

  ── Send this prompt? ───────────────────────────────────────────── 2 choices
  Filter: type to narrow the list
  It is sent as your own message, as shown above; PgUp and PgDn scroll it.
  › Send it as your message
    Do not send it
  ↑↓ move · PgUp PgDn scroll · Home End first, last · Enter choose · Esc close
```

A prompt whose result has several messages becomes one message. When the
server wrote some of them as the assistant's, each one starts with `User:` or
`Assistant:`. Content that is not text is named and left out; the text of a
resource embedded in a prompt is included under its address. The text is only
your message: it cannot change the mode, the approvals or the tools, and a
line in it such as `/auto` is sent as text, not run. Prompts are available in
Build mode, as MCP tools are. Typed while a task runs, `/mcp prompts` is not
sent to the model; it says to use it when the task ends, as `/connect` does.

Gear Fifth reads what each server declared when it started, and never asks a
server for resources or prompts it did not declare. Lists are not kept: each
listing asks the server again, so a change that the server announces is seen
at the next listing.

## A server's question to you

During a use you allowed, such as a tool call, a server can ask you for a few
answers (elicitation, in the MCP specification's form mode). In the
full-screen terminal, Gear Fifth shows the server's message as the server's,
line by line, and asks first whether to answer it:

```text
  MCP server everything asks you (its words, not Gear Fifth's):
  │ Please provide inputs for the following fields:
  ── Answer MCP server everything? ───────────────────────────────── 2 choices
  Filter: a or d
  It asks for 13 answers; required: String; the other 12 are optional.
  Never give a password or a key here; Esc closes the question.
  › a  Answer it
    d  Decline
```

You then answer field by field, with the same fields and lists as elsewhere: a
required field needs a value, Enter skips an optional one, a yes-or-no field
and a field with choices are lists, and a field with several choices marks
each one you choose. Answers are checked as the server describes them (length,
an email address, an address, a date, a number's range). Before anything is
sent, the answers are shown, and `s` sends them, `c` changes them and `d`
declines; Esc at any point closes the question, which the server learns as
dismissed. The server's text is only shown: nothing in it runs as a command.

- Only the full-screen terminal asks, and only it tells servers that they may
  ask. Elsewhere (plain output, editors, `--json`, or a
  task given on the command line) a server that asks anyway is declined.
- A server asks only while one of Gear Fifth's own requests to it runs, such as
  a call you allowed; a question at any other time is declined without showing
  anything. At most 3 questions are asked during one use; later ones are
  declined, and a line says so.
- The time you take to answer does not count toward the server's `timeout_ms`.

The specification also has a mode that sends you to a web page the server
names. Gear Fifth does not offer it: a request in that mode is refused with the
error the specification gives for a mode the client did not declare.

## Settings reference

`gearfifth mcp add` writes these tables; you can also write them by hand in
`~/.gearfifth/config.toml`:

```toml
[mcp_servers.documents]
command = "/absolute/path/to/your-mcp-server"
args = ["--stdio"]
env = ["DOCUMENTS_API_KEY"]
timeout_ms = 30000
# Optional restriction, enforced before execution:
allowed_tools = ["search", "read_document"]
# Optional: tools that run without asking, also on Auto (your own file only):
trusted_tools = ["search"]

[mcp_servers.remote]
url = "https://your-server.example/mcp"
bearer_token_env = "REMOTE_MCP_TOKEN"
timeout_ms = 30000
# Optional; without it Gear Fifth finds the transport itself:
transport = "sse"
# Or, instead of bearer_token_env, for a server you sign in to whose service
# does not register apps by itself:
# oauth_client_id = "the-client-id"
```

- A name has up to 64 letters, digits, `-` and `_`; up to 32 servers.
- Each server has either `command` (with optional `args` and `env`) or `url`
  (with optional `bearer_token_env`).
- `command` and `args` are passed directly, without a shell. A command without
  a `/` is looked up on the `PATH` Gear Fifth passes to the server, in its
  absolute folders only: an empty or relative entry is never searched, so a
  program in the folder the server starts in is not found by its name. The
  program found is the one started, by its path; `gearfifth mcp list`,
  `gearfifth mcp test` and `/mcp` show it. Every server starts in the session's
  project folder. A program that takes code or settings from the folder it runs
  in therefore runs what that folder holds: `npx` runs a package of that name
  from the folder's `node_modules` before the registry's, `python -m` imports
  from the folder, and `uvx` and `pip` read its settings files. In a project you
  do not trust, do not use such a server, or start the session in another folder. Gear
  Fifth's own environment (its checkout's `.venv`, or the environment that
  `uv tool install` or `uvx` made for it) is left out of this `PATH`, as it is
  for commands; give the full path of a program that only exists there. In
  your own `config.toml`, and in a plugin, `command` is a full path or a program
  name: a relative path such as `./server.sh`, or one that starts with `~`, is
  refused, because it would run that file of whatever project you are in. A
  project's own server may name a file of the project by a relative path, which
  is resolved from the project folder, and its question shows that file.
- `env` names the variables passed to the server, besides `PATH`. Store tokens
  in variables, never in `args` or URLs.
- `url` must use HTTPS, except on loopback (`localhost`, `127.0.0.1`, `::1`),
  and cannot contain a user name, password, query or fragment.
- `bearer_token_env` names the variable whose value is sent as
  `Authorization: Bearer ...`.
- `oauth_client_id` is the client ID of an app you registered with a server's
  sign-in service, for a server at an address without `bearer_token_env`. It
  is not a secret. Without it, Gear Fifth registers itself when the service
  offers that.
- `transport` (only with `url`) forces one transport: `"streamable-http"` or
  `"sse"`, the older HTTP+SSE transport of MCP protocol 2024-11-05. Without
  it, Gear Fifth tries Streamable HTTP first. When the server answers that
  first request with HTTP 400, 404 or 405, Gear Fifth asks the same address for
  an event stream (GET); a server that answers with an event stream whose first
  event is `endpoint` is used over the older transport. Most servers need no
  setting: give the address the server's documentation names, such as
  `https://example.com/mcp` or `https://example.com/sse`.
- `roots = true` offers the server the session's workspace folder as its root
  (the MCP roots capability). Without it, which is the default, the server is
  not told the folder (a `roots/list` it sends anyway is answered "Method not
  found") and works where its own settings say: the filesystem server of the example above keeps
  `~/notes`. Some servers, that one included, use the folders a client offers
  in place of the ones on their command line, so set it only for a server that
  should work in the session's project folder instead.
- A variable that holds a model provider credential cannot be used for MCP,
  in `env` or as `bearer_token_env`: the configured model's key variables, and
  the key variable of every model server in [the server table](MODELS.md), such
  as `ANTHROPIC_API_KEY`, `OPENAI_API_KEY` or `GROQ_API_KEY`, whichever model is
  configured. The
  configuration is refused with the server and variable named. Give the server
  its own variable.
- A variable that is not set is reported when that server is used, with its
  name; it does not stop unrelated work.
- `timeout_ms` (100 to 300000, default 30000) bounds each use of the server,
  including its start on first use. `limits.max_command_timeout_ms` caps it.
  A server that `npx` or `uvx` downloads on its first start can need longer.
  The time you take to answer a server's question does not count.
- `allowed_tools` lists the tools that are offered; the server's other tools are
  hidden from the model and refused.
- `trusted_tools` lists the tools that run without asking, in every session and
  on Auto, and `"resources/read"` in it lets the model list and read that
  server's resources without asking (MCP tool names have no `/`, so it names no
  tool). Only your own `~/.gearfifth/config.toml` can have it; a project file
  that sets it is refused. Listing the server's tools is allowed with it too.
  A listed tool whose name says it deletes or removes things is still asked,
  because what cannot be undone is always asked; its question says so.

Remote servers use the [proxy and certificate variables](FRONTENDS.md#proxies-and-certificates);
loopback servers always connect directly. Redirects are not followed. A server
on the older transport names the address for its messages in its first event;
Gear Fifth sends them only when that address is on the same server (scheme,
host and port) as its `url`, and otherwise stops with a message that names it.

### What the model sees

The `mcp` tool has these operations:

- `list`: one page of a server's tools, with an optional `query` filter and
  `cursor`. At most 20 tool schemas fit in a page; the names of the others
  follow, as many as fit in 4 KiB, so that the model can load one with `query`.
  Tool icons are left out.
- `call`: one named tool with an argument object. The server validates its own
  tool schema; Gear Fifth validates the envelope, configured destination,
  effects and approval.
- `resources` and `templates`: one page of a server's resources or resource
  templates, with the same `query` and `cursor`. Entries that do not fit in the
  output limit are counted; icons are left out.
- `read`: one resource by its `uri`, which the server must have given.

Input arguments are capped at 64 KiB; incoming JSON-RPC messages and HTTP
bodies or SSE events at 2 MiB; final results at the session output limit, with
the cut marked. Image and audio content is replaced by a note. Structured
content, `isError` results and pagination are kept. Server text remains
untrusted data.

No text from a server shows a token: in tool results, listings, resources,
prompts, the server's error messages and its error output, the token of your
sign-in, its refresh token, a `bearer_token_env` token and a token a project's
headers set are replaced by `<redacted>` before the model or the screen gets
them, as is any key Gear Fifth keeps out of its records. A token shorter than 8
characters is not looked for, as it could match parts of ordinary words.

### Where sign-ins are kept

Tokens from `gearfifth mcp login` are kept in `~/.gearfifth/mcp-tokens.json`,
with the protections of saved model keys: the folder and the file are readable
only by you (other access found on either is removed and said), the file is
never read or written through a symbolic link or a second hard link, and each
save replaces it in one step under a lock. The tokens are not encrypted:
anyone who can read your files can read them.

A token is sent only in the `Authorization` header of requests to the server it
was issued for: to its address, and, for the older transport, to the address
for messages that the server names on the same origin (scheme, host and port).
That covers every request: the messages, the event streams, and the request
that ends a session when Gear Fifth closes it. Redirects are never followed,
so it never goes to another address. It is never put in an environment, so
commands, hooks, language servers and other MCP servers never receive it.
Session journals, exports and crash records hold `<redacted>` where a token
would be, also the token of a sign-in the session does not use. So do they for
the values of the variables `env` and `bearer_token_env` name and of your
variables a project's server passes on ([EXPORT.md](EXPORT.md)).

### What a server can ask and announce

- Gear Fifth answers a server's `ping`; for a server with `roots = true`, which
  declares the `roots` capability, `roots/list` with the session's workspace
  folder, the one folder it works in; and, in the full-screen terminal,
  elicitation (see [A server's question to you](#a-servers-question-to-you)).
  Any other request from a server, such as sampling, or `roots/list` from a
  server without `roots = true`, is answered "Method not found".
- A server's announcement that its tools, resources or prompts changed is
  recorded, so the next listing is fetched again; Gear Fifth does not keep a
  list between listings. Progress and log messages that a server sends during a
  call are read and dropped; however many arrive, the call goes on.
- Over Streamable HTTP, Gear Fifth also opens the server's optional event
  stream (GET) for messages the server starts on its own. A server without one
  (HTTP 405) is not asked again. When Gear Fifth closes a connection, at the end
  of a session, on Reconnect, or after a stop or a failure, it ends the server's
  session (HTTP DELETE), unless the server already ended it or refused the
  sign-in; a server that does not allow that is left to end it itself.
- A server Gear Fifth started is stopped as the specification's lifecycle asks:
  at the end of a session, or on Reconnect, its input is closed, it has a second
  to exit, then it gets SIGTERM and another second, and only then SIGKILL, for
  its whole process group; several servers stop side by side. After Esc, a
  timeout or a failure the waits are shorter (0.2 and 0.5 seconds).

### Failures

Each failure names the server and what to check: a command that is not found,
a server that stops while starting or during a call (with its exit code and
the last lines it wrote to standard error), a server that does not start or
answer within `timeout_ms`, an address where nothing answers, an HTTP 401, 403
or 404, and an error the server answers with, also one without a request ID
(a request it could not read). When a call may have run, Gear Fifth says its
effects may remain.

A call that is stopped (Esc), times out or loses its connection closes that
connection. A stopped or timed-out request is first cancelled at the server
(`notifications/cancelled`, within a second), so that a server at an address
can stop the tool; for a server Gear Fifth started, its whole process group is
then stopped, and it starts again on the next use. A server that answers with an
error stays connected, with whatever it holds. A server that writes log lines
to its standard output, however many, or a banner without a newline before its
first reply, or much to its standard error, keeps working.

A connection that broke while it was not in use is repaired for the next use,
with one line: a server Gear Fifth started that has exited is started again
("MCP server docs had stopped (exit code 1); starting it again."), a session
the server ended (HTTP 404) is started again ("MCP server docs ended the
session; starting a new one."), and a closed event stream of the older
transport is opened again ("The event stream of MCP server docs closed;
connecting again."). A listing whose connection breaks while it waits is sent
once more the same way, since a listing changes nothing. A tool call is never
sent twice: when it may have reached the server, it fails with the message
that its effects may remain, and the next use starts the server or session
again ("MCP server docs failed last time; starting it again (attempt 2 of 3).").

A server whose uses fail 3 times in a row, with no answer from it in between,
is not started again in that session, so it does not slow every later request:
each later use fails at once with "MCP server docs failed 3 times in a row, so
Gear Fifth does not start it again in this session. The last failure: ...
Check it with gearfifth mcp test docs, then start a new session." `/mcp` shows
it as failed 3 times in a row, and Reconnect there clears the count and tries
again. Esc, refused actions and a server that asks you to sign in do not count;
any answer, also an error answer, resets the count.

A server at an address that asks for sign-in answers HTTP 401; Gear Fifth then
says to sign in (`gearfifth mcp login NAME`, or `/mcp login NAME` in a
session). When you are signed in and the server refuses the token, Gear Fifth
renews it once and sends the request again: a request the server refused did
not run. A second refusal, a renewal the sign-in service refuses, or a server
that now names another sign-in service than the one you signed in with ends
with the command that signs in again; Gear Fifth then sends your sign-in to
neither service. When a server refuses the token and has also forgotten the
session, for example after it restarted, the token is renewed first and the new
session starts with the new token.

## Tried against real servers

Before this release, Gear Fifth's own binary was driven by a scripted offline
model against these servers on macOS, each in a temporary home and pointed
only at temporary folders:

- A server written with the official MCP Python SDK 2.3.0, over stdio and over
  Streamable HTTP on loopback: plain text, structured content, an `isError`
  result, a 300 KB result (cut at the output limit), a 14-second tool, a
  timeout, 130 tools over three pages, a tool with a nested input schema, 2000
  lines of standard error, an environment variable, an image, and an unknown
  tool. Also: declining, Esc during a 60-second call, the server exiting in the
  middle of a call, a server that needs 5 seconds to start, a wrong command, an
  address where nothing listens, a wrong path (404), a missing variable, a
  missing, wrong and right bearer token, one server used by two tasks of a
  session (one process), and resuming a session.
- The MCP project's reference servers: `@modelcontextprotocol/server-filesystem`
  2.4.0 with `npx`, `mcp-server-git` 2026.11.18 with `uvx`, and
  `@modelcontextprotocol/server-everything` 2.3.1 with `npx` over stdio, over
  Streamable HTTP and over the older transport only: listings, calls, roots,
  announced list changes, log messages and long operations; servers restarted
  between uses; resources and resource templates, text and binary resources,
  and its prompts with required and optional arguments. Servers started as
  `npx`, `uvx`, `python3` and `node` were found and ran, also with Gear Fifth's
  own `.venv` first on `PATH`.
- After this release's MCP parts were put together (macOS 26.1, Node.js
  26.7.0, npm 11.19.0, uv 0.12.19): `@modelcontextprotocol/server-filesystem`
  2.4.0 added exactly as the example above, with a notes folder, listed and
  read only that folder; with `roots = true` it worked in the project folder
  instead. `@modelcontextprotocol/server-everything` 2.3.1 over stdio, over
  Streamable HTTP and over the older transport: a tool call, resource listings
  and reads (text and binary), a refused address it had not given, `/mcp`
  connecting it and counting its 18 tools, 8 resources and 4 prompts,
  `/mcp prompts` with `args-prompt`, and its `trigger-elicitation-request`
  form, 13 fields of every kind, answered in the full-screen terminal (without
  a terminal, Gear Fifth declares no elicitation and the server does not offer
  that tool). `mcp-server-git` 2026.11.18 (MCP Python SDK 2.3.0) with `uvx`: a
  listing and `git_status`. A project folder whose `.mcp.json` declares
  server-everything with a value of its own: `/mcp` asked, and the value
  reached the server after the yes. Sign-in with `gearfifth mcp login` against
  the offline imitation of a sign-in service that the checks use, with a
  stand-in browser: `gearfifth mcp list` said signed in, a session's call
  carried the token, no token was found outside the token file, and
  `gearfifth mcp remove` signed out and had the tokens revoked.

All of these work as described on this page. Linux and other servers were not
part of these trials; the offline checks below run on both systems.

## Not included in this release

- MCP protocol revision `2026-07-28`, which has no `initialize` handshake:
  servers that speak only that revision are refused with a message.
- Registering Gear Fifth with a sign-in service through a client ID metadata
  document (an HTTPS address as the client ID): Gear Fifth has no such
  document published. A sign-in service that only takes those, and offers no
  registration, needs an `oauth_client_id` you registered.
- Client secrets for an app you registered yourself, and other ways of
  authenticating a client (`private_key_jwt`, DPoP, mutual TLS).
- Signing in for a server Gear Fifth starts (stdio): such a server gets its
  credentials from the variables you name with `--env`, as the MCP
  specification says.
- Attaching a resource to your own message: ask the model to read it instead.
- Subscribing to changes of one resource, and suggestions for prompt arguments
  (completion).
- Showing a long call's progress: Gear Fifth does not ask servers for progress
  messages.
- Resuming an event stream that broke during a call (`Last-Event-ID`): the call
  fails as one that may have run.
- Sampling (a server asking Gear Fifth's model for a reply), and the
  elicitation mode that sends you to a web page: servers that ask for them get
  "Method not found" and the error for a mode Gear Fifth did not declare.
- A server's questions, `/mcp` as a list, `/mcp login` and `/mcp prompts`
  outside the full-screen terminal: in plain output,
  editors and JSON mode, `/mcp` prints the states, sign-in is
  `gearfifth mcp login NAME` in a terminal, prompts are not chosen, and a
  server's question is declined. A project server's question is answered by
  opening a full-screen session once.
- Checking a text field against the server's `pattern`: the server checks what
  it receives.
- MCP tools in Plan and TDD mode.

## Implementation and checks

The connection layer is in `src/gearfifth/mcp.py`; sign-in in
`src/gearfifth/mcp_auth.py`; resources and prompts in
`src/gearfifth/mcp_content.py`; a server's questions in
`src/gearfifth/mcp_elicitation.py`; where a session's servers come from in
`src/gearfifth/mcp_sources.py`; `/mcp` in the full-screen terminal in
`src/gearfifth/terminal_mcp.py`; and the `gearfifth mcp` commands in
`src/gearfifth/mcp_commands.py`. It uses asyncio subprocesses for stdio and
HTTPX for HTTP, with no MCP library. It requests MCP protocol version
`2025-11-25` and reports the installed Gear Fifth version in `clientInfo`. It
also speaks `2025-06-18`, `2025-03-26` and `2024-11-05`: a server that answers
with one of these is used with it, and later HTTP requests carry it in
`MCP-Protocol-Version`. A server whose error names the versions it supports is
asked again, once, with the newest one Gear Fifth also speaks. A server that
speaks none of these is disconnected with a message that names its versions
and Gear Fifth's. Sign-in follows the authorization part of the MCP
specification, revision 2025-11-25, with the issuer check of revision
2026-07-28 (RFC 9207). A server's questions follow the elicitation part of
revision 2025-11-25, form mode
(<https://modelcontextprotocol.io/specification/2025-11-25/client/elicitation>).

`.venv/bin/python -m pytest tests/python -k mcp` covers configuration, lazy
startup, exact-once execution on every transport, explicit credentials, stale
prepared actions, mismatched HTTP replies, the choice of transport, repairs,
the failure count, the server's requests and announcements, protocol versions,
sign-in (against offline imitations of a sign-in service and a protected MCP
server that check the PKCE verifier, the redirect address, the resource, the
state, code reuse, token expiry and refresh-token rotation), the token on every
request and in no text, resources and prompts, the questions of a server, the
MCP rule under Ask and Auto, a project's servers, `/mcp`, each failure above
and the setup commands. `.venv/bin/python scripts/integrations_cli.py --binary .venv/bin/gearfifth`
runs the binary against offline HTTP, older-transport and stdio servers,
including repairs, resources, prompts in a terminal with real keys, and the
setup commands; it needs permission to bind local HTTP servers.
