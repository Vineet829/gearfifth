# Repository maps

Use the read-only `map` tool in Plan, Build or TDD to find definitions in a
project. Results include file paths and line numbers. Open the source file
to check a result before editing.

For example, to find where the project filters orders, use these tool arguments.

```json
{"path":"src","focus":["filter_orders"],"max_tokens":384}
```

| Argument | Accepted values |
| --- | --- |
| `path` | A folder in the workspace. Defaults to the current directory. |
| `focus` | A path, folder ending in `/`, symbol or short question, or a list of up to 16 of these. |
| `max_tokens` | Approximate output budget from 128 to 4,096. Defaults to 1,024. |

## Coverage and limits

The map can miss or misidentify definitions. Workspace permissions and ignore
rules apply. A map covers at most 512 supported files and 4 MiB of source
content per request. Other file and folder limits can reduce coverage. If a
result reports skipped files or partial coverage, try a narrower `path`.

A map does not count as reading a file for an edit.
