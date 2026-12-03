# Repository maps

Gear Fifth's read-only `map` tool returns ranked definitions with repository-relative
paths and line numbers. Use it to find code before reading a file. It is
available in Plan, Build and TDD, and runs only when requested through the tool
gateway. A map does not satisfy the read-before-edit requirement.

Example model tool arguments:

```json
{"path":"src","focus":["compaction keeps the newest task"],"max_tokens":384}
```

`path` defaults to the current directory. `focus` accepts a single string or a
list of up to 16 strings. Each item can be a file path,
a folder ending in `/`, a symbol name or a short question. The output budget
defaults to 1,024 approximate tokens and accepts 128–4,096. The estimate uses
four bytes per token and includes the tool's header; it is not a provider token
count. Gear Fifth's ordinary output byte cap applies as well.

The map engine in `src/gearfifth/repomap.py` and `repomap_scan.py` scans
definitions and identifier references, ranks the file graph with personalized
PageRank, and selects signatures within the budget. Explicit names, focused files, question words and source code ahead of
tests help order the results. These are lightweight language scanners, not
parsers or semantic indexes: they can miss or mislabel definitions, including
multiline declarations and code-like strings. Read the actual source to verify
what a result means.

The tool reuses search's workspace boundaries, protected-path exclusions,
ignore precedence, no-follow file handling and bounded ignore-file reads.
Each map attempts at most 512 supported source files and budgets 4 MiB of
content-read work. Failed bounded reads conservatively consume their allowed
bytes. Per-file read limits, a 10,000-entry traversal limit and a depth limit
also apply. The result labels skipped files and partial indexing; narrow `path`
if the index limit is reached. A path with a newline or another control character
is shown quoted and escaped, as JSON text, so it cannot read as more map lines;
`list`, `glob` and `grep` show such a path the same way. Partial signatures never create file-read
observations that could authorize an edit.

## Tests

`tests/python/test_repomap.py` and `tests/python/test_repomap_parity.py` cover
definitions and line numbers in several languages, deterministic focus and
budget handling, unsupported files, cancellation and ranking against a fixed
reference in `tests/python/fixtures/repomap_reference.json`. Tool tests cover
cancellation of a running map. The `repository-map` case of
`scripts/features_cli.py` checks through the CLI that ignored files stay out of
the map and that an edit after seeing only a map is rejected until the file is
read.

Tool availability and passing integration tests do not establish better model
task success or lower token usage than ordinary search.
