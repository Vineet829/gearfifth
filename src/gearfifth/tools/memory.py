"""Read-only memory catalogue and exact UTF-8 entry paging."""

from __future__ import annotations

import json
from pathlib import Path

from ..memory import MemoryStore
from ..policy import fingerprint, prepared
from ..protocol import GearFifthError
from .specs import spec


class MemoryTool:
    def __init__(self, home: Path, workspace: Path, *, namespace: str | None = None):
        self.workspace = workspace
        self.store = MemoryStore(home, workspace, namespace=namespace)
        self.scope_label = (
            "custom subagent memory in this project" if namespace else "project memory"
        )

    def available(self) -> bool:
        return self.store.exists()

    def spec(self) -> dict:
        result = spec(
            "memory",
            f"Recall user-saved {self.scope_label}. Omit arguments for a paginated catalogue; query searches exact words. Read entries by id, following next_offset for more text. Entries include source and revision; corrections supersede earlier recalls. Nothing is saved automatically.",
            {
                "query": {"type": "string"},
                "id": {"type": "integer", "minimum": 1},
                "offset": {"type": "integer", "minimum": 0},
                "limit": {"type": "integer", "minimum": 1, "maximum": 20},
            },
        )

        result["input_schema"].pop("required")
        return result

    def args(self, call: dict) -> dict:
        from . import validate_arguments

        args = validate_arguments(call, self.spec())
        args.setdefault("offset", 0)
        args.setdefault("limit", 5)
        if (
            args.get("query") is not None
            and len(args["query"].encode()) > 512
            or not 1 <= args["limit"] <= 20
            or args.get("id") is not None
            and args.get("query") is not None
        ):
            raise GearFifthError(
                "invalid_arguments", "Memory limit must be 1–20; use id or query, not both"
            )
        return args

    async def prepare(self, call: dict, context) -> dict:
        self.args(call)
        return prepared(call, ["read"], self.workspace, summary="Recall " + self.scope_label)

    async def execute(self, action: dict, context) -> dict:
        from . import failure, field, success

        try:
            if action["fingerprint"] != fingerprint(action):
                raise GearFifthError("invalid_arguments", "Memory action changed")
            args = self.args(action["call"])
            limits = field(context, "limits", field(field(context, "config", {}), "limits", {}))
            budget = min(4096, limits.get("tool_output_max_bytes", 30 * 1024))
            output, truncated = self.recall(args, budget)
            return success(action["call"]["id"], output, truncated=truncated)
        except GearFifthError as error:
            return failure(action["call"]["id"], error)

    def recall(self, args: dict, budget: int) -> tuple[str, bool]:
        def encode(value):
            return json.dumps(value, ensure_ascii=False, separators=(",", ":"))

        offset = args["offset"]
        if args.get("id") is not None:
            entry = self.store.get(args["id"])
            raw = entry["text"].encode()
            if offset > len(raw):
                raise GearFifthError(
                    "invalid_arguments",
                    "Invalid memory offset; use next_offset from the previous result",
                )
            try:
                text = raw[offset:].decode()
            except UnicodeError as error:
                raise GearFifthError(
                    "invalid_arguments", "Memory offset must be a UTF-8 boundary"
                ) from error
            page = {key: entry[key] for key in ("id", "revision", "source", "sha256")}
            page.update(offset=offset, next_offset=None, text="", kind="user_saved_memory")

            def candidate(count):
                value = text[:count]
                end = offset + len(value.encode())
                page.update(text=value, next_offset=end if end < len(raw) else None)
                return encode(page)

            # The complete page has a null continuation. Test it separately;
            # only partial prefixes have monotonically increasing encoded size.
            complete = candidate(len(text))
            if len(complete.encode()) <= budget:
                return complete, False
            low, high, best = 1, len(text) - 1, None
            while low <= high:
                count = (low + high) // 2
                output = candidate(count)
                if len(output.encode()) <= budget:
                    best = output
                    low = count + 1
                else:
                    high = count - 1
            if best is not None:
                return best, True
            raise GearFifthError(
                "invalid_arguments", "Tool output budget is too small for this memory entry"
            )
        entries = self.store.search(args.get("query") or "")
        page = {
            "entries": [],
            "total": len(entries),
            "next_offset": None,
            "hint": "Catalogue excerpts only. Read exact entries by id before relying on them. If lexical search misses, omit query to browse.",
        }
        next_offset = min(offset, len(entries))
        for entry in entries[offset : offset + args["limit"]]:
            row = {"id": entry["id"], "revision": entry["revision"], "preview": entry["text"][:120]}
            page["entries"].append(row)
            page["next_offset"] = next_offset + 1 if next_offset + 1 < len(entries) else None
            if len(encode(page).encode()) > budget:
                page["entries"].pop()
                break
            next_offset += 1
        page["next_offset"] = next_offset if next_offset < len(entries) else None
        output = encode(page)
        if len(output.encode()) > budget or not page["entries"] and offset < len(entries):
            raise GearFifthError(
                "invalid_arguments", "Tool output budget is too small for memory catalogue"
            )
        return output, next_offset < len(entries)
