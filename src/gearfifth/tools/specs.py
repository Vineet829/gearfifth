"""Stable model-facing schemas; optional retrieval tools appear only when useful."""

from __future__ import annotations

import copy

S = {"type": "string"}
N = {"type": "integer", "minimum": 1}


def spec(name, description, properties, required=(), effects=("read",)):
    return {
        "name": name,
        "description": description,
        "input_schema": {
            "type": "object",
            "properties": properties,
            "required": list(required),
            "additionalProperties": False,
        },
        "effects": list(effects),
    }


BUILTINS = {
    "read": spec(
        "read",
        "Read a UTF-8 file range; default 200 lines.",
        {"path": S, "start_line": N, "max_lines": N},
        ["path"],
    ),
    "list": spec(
        "list",
        "List a directory with ignore rules; default 100 entries.",
        {"path": S, "max_results": N},
    ),
    "glob": spec(
        "glob",
        "Find files by a glob relative to path; default 100 results.",
        {"pattern": S, "path": S, "literal": {"type": "boolean"}, "max_results": N},
        ["pattern"],
    ),
    "grep": spec(
        "grep",
        "Find text with path/line results. Literal by default; set literal=false for regex.",
        {"pattern": S, "path": S, "literal": {"type": "boolean"}, "max_results": N},
        ["pattern"],
    ),
    "map": spec(
        "map",
        "Find relevant definitions in a ranked repository map. Heuristic signatures; read files before editing. On demand, with ignore rules and bounded indexing.",
        {
            "path": {"type": "string", "default": "."},
            "focus": {
                "oneOf": [
                    {"type": "string", "maxLength": 256},
                    {
                        "type": "array",
                        "items": {"type": "string", "maxLength": 256},
                        "maxItems": 16,
                    },
                ],
                "description": "A question, path or symbol name, or a list of these to prioritize.",
            },
            "max_tokens": {
                "type": "integer",
                "minimum": 128,
                "maximum": 4096,
                "default": 1024,
                "description": "Approximate output budget at 4 bytes/token, not provider tokenization.",
            },
        },
    ),
    "write": spec(
        "write",
        "Create or overwrite a text file. Parent must exist; read an existing file first.",
        {"path": S, "content": S},
        ["path", "content"],
        ["write"],
    ),
    "edit": spec(
        "edit",
        "Replace one exact old string after reading the file. Ambiguous or stale edits fail.",
        {
            "path": S,
            "old": S,
            "new": S,
            "at_line": {
                **N,
                "description": "Optional line number from read: old must start exactly once on this line.",
            },
        },
        ["path", "old", "new"],
        ["write"],
    ),
    "shell": spec(
        "shell",
        "Run a POSIX shell command with approval, timeout and bounded output.",
        {
            "command": S,
            "cwd": {
                "type": "string",
                "default": ".",
                "description": "Omit for the current directory; prefer a relative path.",
            },
            "timeout_ms": N,
        },
        ["command"],
        ["execute"],
    ),
    "output": spec(
        "output",
        "Read a saved command log by id without rerunning it. Optional query finds a case-sensitive literal, with nearby text; offset/next_offset page through original bytes. stdout and stderr are separate. capture_complete=true covers the full stream. If capture_complete=false, observed_bytes greater than stored_bytes proves loss. Equal counts on an incomplete capture leave loss unknown. query_found=false covers retained bytes only. Text with utf8_lossy=true contains replacement characters. Old logs expire. With a query, optional max_matches returns bounded excerpts for multiple exact occurrences, each with match_offset and its original [offset,end_offset) interval. Continue at next_match_offset for the first omitted occurrence of the same query; null exhausts the retained snapshot.",
        {
            "id": S,
            "stream": {"type": "string", "enum": ["stdout", "stderr"]},
            "query": {"type": "string", "maxLength": 256},
            "offset": {"type": "integer", "minimum": 0},
            "max_matches": {"type": "integer", "minimum": 1, "maximum": 4},
        },
        ["id"],
    ),
    "jobs": spec(
        "jobs",
        "List background jobs, or inspect id with a bounded stdout/stderr page. query is a case-sensitive literal; offset is a raw byte cursor. Running output is a snapshot; read again for new bytes. A missing supervisor means unknown outcome, never permission to replay.",
        {
            "id": S,
            "stream": {"type": "string", "enum": ["stdout", "stderr"]},
            "query": {"type": "string", "maxLength": 256},
            "offset": {"type": "integer", "minimum": 0},
        },
    ),
    "job_stop": spec(
        "job_stop",
        "Request cancellation of a project job by id. Poll jobs until active=false to confirm cleanup. Never targets a stored PID.",
        {"id": S},
        ["id"],
        ["background"],
    ),
}
BUILTINS["background"] = copy.deepcopy(BUILTINS["shell"])
BUILTINS["background"].update(
    name="background",
    effects=["execute", "background"],
    description="Start a command that continues after this task or terminal closes. Use only when background work is requested or necessary. Same sandbox and timeout as shell; no stdin. Returns a job id, not a successful command result. Inspect with jobs; cancel with job_stop. Only Build; running jobs block TDD.",
)

# Every jobs argument is optional, so its schema has no "required" list.
BUILTINS["jobs"]["input_schema"].pop("required")
