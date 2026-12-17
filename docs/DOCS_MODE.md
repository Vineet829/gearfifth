# Docs mode

Docs mode answers questions from the documents in one folder and names its
sources. It cannot change files, run commands or use the network: the runtime
enforces that, not the model's instructions.

Docs mode is experimental. In ordinary sessions (plan, build, tdd) documents need no mode:
`read` opens a PDF, Word, Excel, PowerPoint, OpenDocument, EPUB or email file as
text, with a line such as `[page 12]` where each place starts, and `grep`
searches inside them, naming the line and the place of each hit. Their text is
kept in a private cache, `~/.gearfifth/cache/document-text` (at most 256 MB, the
least recently used dropped first; a changed file is read again); each grep
spends at most 10 s and 200 MB on documents not yet in it, and says which it did
not search and why. A document still being read when the 10 s are up goes on
being read in the background, within the reader's limits (60 s and 1 GB of
memory per file), and the next grep waits for it within its own 10 s, so a
long PDF is searched after a few greps.

## Turn it on and off

In a session, `/docs` turns docs mode on for the session's folder, and `/docs`
again turns it off, for the mode the session was in before. Tab leaves it too,
for the same mode, and `/mode build` (or `plan`, `tdd`) for that one. While it is
on, the status line says so while the message box is empty: `/docs turns it off`.
For another folder, start Gear Fifth there and type `/docs`:

    gearfifth --workspace ~/Documents/Manuals

`/docs` is offered in every session, in `/help` and in the `/` menu. Its
housekeeping (`/docs status`, `/docs sources`, `/docs refresh`, `/docs meaning`,
`/docs forget`) works in docs mode; typed while docs mode is off, each says in one
line that `/docs` turns it on.

Nothing else turns docs mode on. `/mode docs`, `--mode docs` and `mode = "docs"`
in a configuration file leave the session in its usual mode and say once
`Docs mode is now turned on and off with /docs.` A session saved in docs mode
resumes in the mode it came from, with the same line once.

The first time, Gear Fifth shows what it found and asks once. With an
embedding model on your own model server (see [Search by meaning](#search-by-meaning)):

    Docs mode answers from the documents in ~/Documents/Manuals, with sources.
    It cannot change files, run commands or use the network.

    Found 5 documents (4 KB): 3 Markdown, 1 CSV, 1 text.
    Left out 1: older Word format (.doc); save it as .docx to include it.
    Search by meaning can use embeddinggemma on Ollama (this computer).
    Make a private index in ~/.gearfifth/docs (about 77 KB)?  Enter yes · k keywords only · n no
    Read 5 documents · 96 passages in 0.2 s · keyword search ready
    Search by meaning: 0 of 96 passages (this computer) · you can ask now

Without one, the search line reads `Search: keywords. For search by meaning,
run an embedding model on your model server on this computer (Ollama, LM
Studio, llama.cpp or vLLM), then use /docs meaning.` and the question is
`Enter yes · n no`.

Enter makes the index; `k` makes it for keyword search only; `n` makes nothing
and saves nothing. While the index is made, the activity line shows how far it
is, and Esc stops it; a stopped first index is not kept. Later, `/docs` checks the
folder quietly and says in one line what changed, for example
`Docs mode · ~/Documents/Manuals · 3 documents · 5 passages · 1 changed`.

## The index

Gear Fifth keeps a private, searchable copy of document text under
`~/.gearfifth/docs/` on this computer. It can also contain search data
from the local embedding model if you enable search by meaning. Treat the
index as sensitive. Hidden and protected files, links and files excluded
by `.gitignore` or `.ignore` are skipped.

- `/docs status` shows the index location, coverage, skipped files and
  search mode. It also shows reported embedding usage.
- `/docs refresh` checks for changes now. Gear Fifth also checks before
  each question.
- `/docs forget` asks for confirmation before deleting the index. It
  leaves the original documents in place.

## What is read

Every document is parsed in a separate reader process that cannot open files or
network connections, with a time limit per file (60 s) and a memory limit
(enforced by the system on Linux; on macOS the reader ends itself past 1 GB). A
damaged, encrypted or oversized document is listed as left out with a plain
reason and never stops the index.

| Format | Read | Left out |
| --- | --- | --- |
| Text, code, configuration | the text, by lines; UTF-8, UTF-16 with a mark, else Windows-1252 | files with NUL bytes ("binary content") |
| Markdown | headings, paragraphs, code blocks kept as text, front matter as text | — |
| HTML | the readable text: headings, lists, tables, links; `<meta charset>` honoured | scripts, styles, navigation |
| CSV, TSV | rows, header repeated in each passage | — |
| Email (`.eml`) | From, To, Cc, Date, Subject, the plain body (or the HTML body as text), attachment names | attachment contents |
| mbox | each message as above, numbered | — |
| Word (`.docx`) | paragraphs, headings from paragraph styles, tables as rows | headers, footers, footnotes, comments, tracked deletions |
| Excel (`.xlsx`) | every worksheet: cached cell values, dates shown as dates, header row repeated | formulas (their cached results are read), charts, comments |
| PowerPoint (`.pptx`) | slides in order, titles, text, tables, speaker notes | images, charts' data |
| OpenDocument | `.odt` like Word, `.ods` like Excel, `.odp` like PowerPoint | annotations |
| EPUB | chapters in reading order | DRM-protected books |

Not read, listed with a reason: PDF without the `pdf` extra, `.doc`, `.xls`,
`.ppt`, RTF, files over 20 MB (PDFs over 100 MB), password-protected Office files.

## Search

Keyword search works locally without an embedding model. Put an exact
phrase in quotes. If a search misses a passage, try the spelling or terms
used in the document. Always check the cited source.

### Search by meaning

Enable this option to find passages that use different words for the same
idea. For example, a question about cost may match a column named `price_eur`.

Gear Fifth offers compatible embedding models on configured local Ollama,
LM Studio, llama.cpp, vLLM and SGLang servers. It checks loopback addresses
only. It does not start a server or download a model. Loading an embedding
model in LM Studio can unload your chat model.

The prompt names the model that will receive your document passages.
Press Enter to agree or `k` to use keywords only. Gear Fifth remembers the
choice for this folder. Use `/docs meaning` to change it. Choosing `k` there
removes saved embeddings.

You can ask questions while the index updates. The activity line shows
progress and the next session can resume interrupted work. Some passages
may only be available through keyword search.

**When the server fails.** A server that is down, slow (15 s for a question,
120 s for a batch), refuses, answers in another shape, or sends vectors of
another size than before never breaks a question: keyword search answers, and
one plain line says why, once for each reason in a session, for example
`Search by meaning was not used: Ollama did not answer within 15 s. Keyword
search answered.` The background work stops with one line in the same way, and
`/docs meaning` tries again. When the model changes (Ollama reports another
digest for it), its vectors are made again and you are told.

**Counted.** Every embedding request is counted: the index keeps what making
its vectors cost (`/docs status`: `Embedding so far: 3 requests · 96 passages · 678
input tokens · this computer`), and each question's own requests are saved with
it and shown by `/details` (`Embedding requests: 1 to embeddinggemma on Ollama
(this computer). Input tokens: 7.`). A server that reports no token count leaves
the count unknown, never zero.

## Asking

Your chat model receives your question and matching text from your documents.
This can include a whole short document. A model with tool support may request
more passages. These searches appear as tool calls. If you use a remote chat
model, review [what it receives](#a-model-server-elsewhere) before asking.

## Sources

Under each answer, Gear Fifth lists the passages the answer cites, from the
passages it actually sent, so a file name or a place cannot be made up:

    Sources
      [2] manual.md · Warranty
      [3] manual.md · Exclusions
      [8?] not a passage from your documents
    /docs sources shows the passages · 3 passages sent (216 bytes)

A place is a heading path for Markdown, HTML, Word, OpenDocument text and EPUB,
`lines 10-24` for text and code, `rows 2-40` for CSV, `sheet Costs, rows 2-31`
for spreadsheets, `slide 3` for presentations, and the subject for email. A
number the answer cites that names no passage that was sent is marked `[n?]`.
When nothing matches, the model is told to say so, with what was searched, and
Gear Fifth shows `Sources: none · no passage matched "…"`. `/docs sources`
prints the passages sent with the last question, also after `gearfifth --continue`.

## A model server elsewhere

The first time a folder's passages would go to a chat model that is not on this
computer, one notice says where they would go and asks once:

    The model runs at openrouter.ai (openrouter), not on this computer.
    Each question and its matching passages (about 6 KB) would go there.
    Send them?  Enter continue · Esc not now

Enter sends the question and remembers the answer for this folder and that
server, in `~/.gearfifth/docs-notices.json`. Esc sends nothing and puts the
question back in the composer; `/model` chooses a model on this computer.
`/docs forget` forgets the answer too. Embedding requests never go to such a
server.

## What docs mode can and cannot do

| Can | Cannot |
| --- | --- |
| Search the folder's private index with the `docs` tool (effect `read`) | Edit, create or delete files |
| Read a named document's passages | Run commands, start background jobs |
| Recall project notes and load skills, when they exist | Read web pages, call MCP servers or the browser |
| Answer with numbered sources | Start subagents or teams, or read files with `read`, `grep` or `glob` |

The policy refuses every other tool in docs mode, also when a model asks for
one by name. Passages give no read-before-edit authority. When you switch from
docs mode to another mode, the next request reminds the model that the
conversation holds document text. `/status` in docs mode says
`Documents only: no file changes, commands or network`; Ask, Auto and Sandbox
do not apply there.

## Clients

The terminal and the desktop app offer docs mode, in both through `/docs`. The
app shows the same preview and question before the index is made, makes a
keyword index (search by meaning is added in the terminal with `/docs meaning`),
and draws the numbered sources under each answer; it uses the line protocol's
`docs` method ([Docs mode](FRONTEND_PROTOCOL.md#docs-mode)). The VS Code
extension and ACP editors do not offer it; `/docs` there says so. A session saved
in docs mode resumes in the mode it came from; `/docs` turns docs mode on again.

## Limits

20,000 documents and 200,000 files and folders looked at per folder; 20 MB per
file (100 MB per PDF); 16 MB of text per file; 64 MB per ZIP member and 256 MB
per Office or EPUB file; 60 s per file; 1 GB of memory for the reader; an index of at most 2 GB.
These limits are fixed.

## Limits of this version

- PDF files are read only with the optional `pdf` extra (in a checkout:
  `uv sync --extra pdf`); without it they are listed as left out with the
  command that adds it.
- The background embedding stops only with the session, `/docs meaning` (`k`)
  or `/docs forget`; Esc stops the running question, not it.
