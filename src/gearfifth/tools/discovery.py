"""Local discovery of opt-in extension schemas, independent of provider features."""

from __future__ import annotations

import json
import math
import re
from collections import Counter

from ..policy import fingerprint, prepared
from ..protocol import GearFifthError
from . import bound, failure, success, validate_arguments

MAX_LOADED_TOOLS = 8
MAX_SCHEMA_BYTES = 32 * 1024


def encoded(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def terms(text):
    return set(re.findall(r"[^\W_]+", text.casefold()))


class ToolDiscovery:
    modes = {"build"}

    def __init__(self, registry):
        self.registry = registry
        # Insertion order is recency; values count complete published schemas.
        self.loaded: dict[str, int] = {}

    def reset(self):
        self.loaded.clear()

    def spec(self):
        return {
            "name": "tool_search",
            "effects": ["read"],
            "description": (
                "Find optional extension tools by name or description. Loads matched schemas "
                "for the next request; then call those tools normally. Empty query browses; "
                "next_cursor continues the same query. Search runs no extension callbacks. "
                "Only 8 tools and 32 KiB of discovered schemas stay loaded; search again if "
                "needed. Execution still requires ordinary permissions and approval."
            ),
            "input_schema": {
                "type": "object",
                "properties": {
                    "query": {"type": "string"},
                    "limit": {"type": "integer", "minimum": 1, "maximum": 5},
                    "cursor": {"type": "integer", "minimum": 0, "maximum": 256},
                },
                "required": ["query"],
                "additionalProperties": False,
            },
        }

    def _eligible(self, context):
        policy = context["policy"]
        if context["mode"] != "build" or policy.enforcement != {"kind": "host"}:
            return []
        specs = []
        for name, tool in self.registry.integrations.items():
            if context["cancel"].is_set():
                raise GearFifthError("cancelled", "Tool discovery stopped")
            if (
                getattr(tool, "defer_loading", False)
                and name not in policy.denied_tools
                and self.registry._supports_mode(tool, context["mode"])
                and getattr(tool, "available", lambda: True)()
            ):
                specs.append(tool.spec())
        return specs

    @staticmethod
    def _rank(specs, query):
        exact = [spec for spec in specs if spec["name"].casefold() == query.strip().casefold()]
        if exact:
            return exact
        requested = terms(query)
        if not requested:
            return sorted(specs, key=lambda spec: spec["name"])
        records = [
            (
                spec,
                terms(spec["name"]),
                terms(spec["description"]),
                terms(" ".join(spec["input_schema"]["properties"])),
            )
            for spec in specs
        ]
        frequency = Counter(
            word
            for _, name, description, fields in records
            for word in requested & (name | description | fields)
        )
        rarity = {word: math.log1p(len(specs) / (1 + frequency[word])) for word in requested}
        scored = []
        for spec, name, description, fields in records:
            score = sum(
                rarity[word] * (3 * (word in name) + (word in description) + (word in fields))
                for word in requested
            )
            if score:
                scored.append((score, spec))
        return [spec for _, spec in sorted(scored, key=lambda item: (-item[0], item[1]["name"]))]

    async def prepare(self, call, context):
        args = validate_arguments(call, self.spec())
        if len(args["query"].encode()) > 512:
            raise GearFifthError("invalid_arguments", "Tool query must fit 512 UTF-8 bytes")
        limit, cursor = args.get("limit"), args.get("cursor")
        args["limit"] = 3 if limit is None else limit
        args["cursor"] = 0 if cursor is None else cursor
        if not 1 <= args["limit"] <= 5 or not 0 <= args["cursor"] <= 256:
            raise GearFifthError(
                "invalid_arguments", "Tool search accepts limit 1–5 and cursor 0–256"
            )
        return prepared(
            {**call, "arguments": args},
            ["read"],
            context["workspace"],
            summary="Find extension tools",
        )

    async def execute(self, action, context):
        call = action["call"]
        limit = context["limits"]["tool_output_max_bytes"]
        try:
            verified = await self.prepare(call, context)
            if fingerprint(action) != action.get("fingerprint") or verified != action:
                raise GearFifthError(
                    "stale_read", "Tool discovery action changed after preparation"
                )
            specs = self._eligible(context)
            ranked = self._rank(specs, call["arguments"]["query"])
            cursor = call["arguments"]["cursor"]
            if cursor > len(ranked):
                raise GearFifthError(
                    "invalid_arguments", "Tool catalogue changed; restart at cursor 0"
                )
            chosen, sizes = [], {}

            def packet(names):
                end = cursor + len(names)
                return {
                    "loaded": names,
                    "matches": len(ranked),
                    "next_cursor": end if end < len(ranked) else None,
                }

            for spec in ranked[cursor : cursor + call["arguments"]["limit"]]:
                size = len(encoded(spec).encode())
                candidate = [*chosen, spec["name"]]
                if (
                    sum(sizes.values()) + size > MAX_SCHEMA_BYTES
                    or len(encoded(packet(candidate)).encode()) > limit
                ):
                    break
                chosen = candidate
                sizes[spec["name"]] = size
            output = encoded(packet(chosen))
            if len(output.encode()) > limit or not chosen and cursor < len(ranked):
                raise GearFifthError("output_limit", "Tool discovery needs a larger output budget")
            # Publish atomically after fitting the complete response. Expired or
            # denied schemas leave the cache; discovery never grants authority.
            eligible = {spec["name"] for spec in specs}
            loaded = {
                name: size
                for name, size in self.loaded.items()
                if name in eligible and name not in chosen
            }
            while loaded and (
                len(loaded) + len(chosen) > MAX_LOADED_TOOLS
                or sum(loaded.values()) + sum(sizes.values()) > MAX_SCHEMA_BYTES
            ):
                del loaded[next(iter(loaded))]
            self.loaded = {**loaded, **sizes}
            return success(call["id"], output)
        except GearFifthError as error:
            return bound(failure(call["id"], error), limit)
