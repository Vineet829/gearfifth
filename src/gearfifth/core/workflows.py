"""Bounded, declarative tool pipelines; every call uses the ordinary agent path.

Only authored templates interpret references. Values returned by tools are data,
including objects containing $ref or $literal. No Python or shell is evaluated by
this interpreter, and a failed pipeline never retries or rolls back earlier work.
"""

from __future__ import annotations

import asyncio
import copy
import json
import math
import re

from gearfifth.feature_settings import workflow_settings
from gearfifth.protocol import GearFifthError, tool_result
from gearfifth.tools import bound

MAX_STEPS = 16
MAX_INPUT_BYTES = 64 * 1024
MAX_RETAINED_BYTES = 1024 * 1024
MAX_DEPTH = 24
MIN_OUTPUT_BYTES = 2048
_ID = re.compile(r"[A-Za-z][A-Za-z0-9_]{0,31}\Z")

SPEC = {
    "name": "workflow",
    "effects": ["read"],
    "description": (
        "Run up to 16 sequential tool/JSON steps without intermediate model replies. "
        "Each tool keeps its permissions, exact approval and undo rules. No retries; "
        "stop on errors, truncation or newly discovered instructions. "
        "Tool step: {id,tool,arguments,decode?:'text'|'json'}. Use currently offered "
        "ordinary tools only, not workflow/task/team/other core tools. "
        "Transform: {id,op,source}, where source is an earlier step ID. "
        "Ops: pick (requires path), filter (requires path and scalar equals), "
        "sum (optional path per array item; integer cents avoid rounding), count (array), "
        "json (parse a text value). "
        "Paths are JSON pointers, e.g. /items/0/name; empty path selects the root. "
        "In arguments/output, {$ref:'ID',path?:'/field'} copies an earlier value; "
        "{$literal:VALUE} escapes reserved keys. Output is a template containing only "
        "the results needed to answer. Only final output and call IDs enter context; "
        "all nested calls/results remain in the session. No arbitrary code or loops."
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "steps": {
                "type": "array",
                "minItems": 1,
                "maxItems": MAX_STEPS,
                "items": {"type": "object"},
            },
            "output": {"type": "object"},
        },
        "required": ["steps", "output"],
        "additionalProperties": False,
    },
}


def invalid(message: str) -> GearFifthError:
    return GearFifthError("invalid_arguments", message)


def encoded(value) -> str:
    try:
        return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
    except (ValueError, TypeError, RecursionError):
        raise invalid("Workflow values must be finite JSON") from None


def size(value) -> int:
    try:
        return len(encoded(value).encode())
    except UnicodeError:
        raise invalid("Workflow values must be valid UTF-8") from None


def check_value(value, depth=0):
    if depth > MAX_DEPTH:
        raise invalid("Workflow JSON exceeds 24 levels")
    if isinstance(value, dict):
        if not all(isinstance(key, str) for key in value):
            raise invalid("Workflow object keys must be text")
        for item in value.values():
            check_value(item, depth + 1)
    elif isinstance(value, list):
        for item in value:
            check_value(item, depth + 1)
    elif type(value) not in (str, int, float, bool, type(None)):
        raise invalid("Workflow values must be JSON")
    elif isinstance(value, str) and "\0" in value:
        raise invalid("Workflow values cannot contain NUL")
    elif type(value) is float and not math.isfinite(value):
        raise invalid("Workflow numbers must be finite")


def pointer(path):
    if not isinstance(path, str) or len(path) > 512 or path and not path.startswith("/"):
        raise invalid("Expected a JSON pointer of at most 512 characters")
    if re.search(r"~(?![01])", path):
        raise invalid("JSON pointer escapes must be ~0 or ~1")
    return (
        [part.replace("~1", "/").replace("~0", "~") for part in path[1:].split("/")] if path else []
    )


def pick(value, path):
    for key in pointer(path):
        if isinstance(value, dict) and key in value:
            value = value[key]
        elif (
            isinstance(value, list)
            and re.fullmatch(r"0|[1-9][0-9]*", key)
            and len(key) < 10
            and int(key) < len(value)
        ):
            value = value[int(key)]
        else:
            raise invalid(f"Workflow JSON pointer does not exist: {path}")
    return value


def template(value, available, *, resolve=False, max_bytes=MAX_INPUT_BYTES):
    """Validate before any action; resolve only model-authored references later."""
    remaining = max_bytes

    def reserve(count):
        nonlocal remaining
        remaining -= count
        if resolve and remaining < 0:
            raise GearFifthError(
                "output_limit", "Expanded workflow template exceeds its byte budget"
            )

    def copy_value(item):
        # Reserve before copying so repeated references cannot amplify a small
        # authored template into an unbounded allocation.
        reserve(size(item))
        return copy.deepcopy(item)

    def visit(item):
        if isinstance(item, dict):
            if "$literal" in item:
                if set(item) != {"$literal"}:
                    raise invalid("$literal must be the only field")
                return copy_value(item["$literal"])
            if "$ref" in item:
                if (
                    set(item) - {"$ref", "path"}
                    or not isinstance(item["$ref"], str)
                    or item["$ref"] not in available
                ):
                    raise invalid("$ref must name an earlier workflow step")
                pointer(item.get("path", ""))
                return (
                    copy_value(pick(available[item["$ref"]], item.get("path", "")))
                    if resolve
                    else None
                )
            reserve(2 + max(0, len(item) - 1) + sum(size(key) + 1 for key in item))
            return {key: visit(child) for key, child in item.items()}
        if isinstance(item, list):
            reserve(2 + max(0, len(item) - 1))
            return [visit(child) for child in item]
        reserve(size(item))
        return item

    return visit(value)


def parse(arguments, allowed_tools, remaining):
    if not isinstance(arguments, dict) or set(arguments) != {"steps", "output"}:
        raise invalid("Workflow needs steps and an output object")
    if size(arguments) > MAX_INPUT_BYTES:
        raise invalid("Workflow input exceeds 64 KiB")
    check_value(arguments)
    steps, output = arguments["steps"], arguments["output"]
    if (
        not isinstance(steps, list)
        or not 1 <= len(steps) <= MAX_STEPS
        or not isinstance(output, dict)
    ):
        raise invalid("Workflow needs 1–16 steps and an output object")
    seen, calls = set(), 0
    for step in steps:
        if not isinstance(step, dict):
            raise invalid("Each workflow step must be an object")
        key = step.get("id")
        if not isinstance(key, str) or not _ID.fullmatch(key) or key in seen:
            raise invalid(
                "Workflow IDs need 1–32 letters/digits/underscores, start with a letter, and must be unique"
            )
        if "tool" in step:
            if set(step) - {"id", "tool", "arguments", "decode"} or not isinstance(
                step.get("arguments"), dict
            ):
                raise invalid("Tool step needs id, tool, arguments and optional decode")
            if not isinstance(step["tool"], str) or step["tool"] not in allowed_tools:
                raise invalid("Workflow can only call currently offered ordinary tools")
            if step.get("decode", "text") not in ("text", "json"):
                raise invalid("Tool decode must be text or json")
            template(step["arguments"], seen)
            calls += 1
        else:
            op = step.get("op")
            fields = {
                "pick": {"path"},
                "filter": {"path", "equals"},
                "sum": {"path"},
                "count": set(),
                "json": set(),
            }
            if (
                not isinstance(op, str)
                or op not in fields
                or set(step) - ({"id", "op", "source"} | fields[op])
            ):
                raise invalid("Unknown workflow transform or fields")
            if not isinstance(step.get("source"), str) or step["source"] not in seen:
                raise invalid("Transform source must name an earlier workflow step")
            if op in {"pick", "filter"} and "path" not in step:
                raise invalid("pick/filter require a JSON pointer path")
            pointer(step.get("path", ""))
            if op == "filter" and (
                "equals" not in step or isinstance(step["equals"], (list, dict))
            ):
                raise invalid("filter needs a scalar equals value")
        seen.add(key)
    template(output, seen)
    if calls > remaining:
        raise GearFifthError(
            "workflow_limit", "Workflow exceeds this task's remaining nested tool calls"
        )
    return copy.deepcopy(arguments)


def transform(step, values):
    value, op = values[step["source"]], step["op"]
    if op == "pick":
        return copy.deepcopy(pick(value, step["path"]))
    if op == "json":
        if not isinstance(value, str):
            raise invalid("Workflow json requires text")
        return decode_json(value)
    if not isinstance(value, list):
        raise invalid(f"Workflow {op} requires an array")
    if op == "count":
        return len(value)
    if op == "filter":
        # Keep JSON booleans distinct from 0/1, including when Python compares them.
        expected = step["equals"]
        selected = []
        for item in value:
            found = pick(item, step["path"])
            same_kind = (type(found) is bool) == (type(expected) is bool)
            if same_kind and found == expected:
                selected.append(copy.deepcopy(item))
        return selected
    total = 0
    for item in value:
        number = pick(item, step.get("path", ""))
        if type(number) not in (int, float):
            raise invalid("Workflow sum requires finite numbers; booleans are not numbers")
        try:
            total += number
        except OverflowError:
            raise invalid("Workflow sum overflowed") from None
        if type(total) is float and not math.isfinite(total):
            raise invalid("Workflow sum overflowed")
    return total


def decode_json(text):
    def unique(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise invalid("Tool returned duplicate JSON fields")
            result[key] = value
        return result

    try:
        value = json.loads(text, object_pairs_hook=unique)
    except (ValueError, RecursionError):
        raise invalid("Tool did not return a complete JSON value") from None
    check_value(value)
    return value


class Workflow:
    def __init__(self, config):
        self.options = workflow_settings(config.get("workflows", {}))
        self.calls = 0

    def begin_task(self):
        self.calls = 0

    def prepare(self, arguments, allowed_tools, output_limit):
        if not self.options["enabled"]:
            raise GearFifthError("mode_forbidden", "Workflows are disabled")
        if output_limit < MIN_OUTPUT_BYTES:
            raise GearFifthError(
                "output_limit", "Workflows require tool_output_max_bytes of at least 2048"
            )
        return parse(arguments, allowed_tools, self.options["max_calls"] - self.calls)

    async def run(self, call, *, execute, check, cancel, output_limit):
        values, calls = {}, {}
        retained, completed, current = 0, 0, None
        try:
            for step in call["arguments"]["steps"]:
                current = step["id"]
                await asyncio.sleep(0)
                check()
                if cancel.is_set():
                    raise GearFifthError(
                        "cancelled", "Workflow stopped; earlier actions were not rolled back"
                    )
                if "tool" in step:
                    arguments = template(step["arguments"], values, resolve=True)
                    if size(arguments) > MAX_INPUT_BYTES:
                        raise invalid("Resolved tool arguments exceed 64 KiB")
                    self.calls += 1
                    result = await execute(step, arguments)
                    calls[current] = result["call_id"]
                    if (
                        result["is_error"]
                        or result.get("truncated")
                        or result.get("instructions")
                        or result.get("hook_error")
                    ):
                        reason = (
                            "New instructions require a model reply"
                            if result.get("instructions")
                            else "Tool failed or returned incomplete output"
                        )
                        details = (
                            result.get("instructions")
                            or result.get("hook_error")
                            or result["output"]
                        )
                        error = GearFifthError("workflow_stopped", reason, side_effect="possible")
                        packet = encoded(
                            {
                                "state": "stopped",
                                "completed": completed,
                                "step": current,
                                "calls": calls,
                            }
                        )
                        outcome = tool_result(
                            call["id"],
                            packet + "\n" + reason + ":\n" + details,
                            status="failed",
                            error=error,
                        )
                        # Newly discovered guidance must reach the model in full,
                        # just as it does for an ordinary tool call.
                        return (
                            outcome if result.get("instructions") else bound(outcome, output_limit)
                        )
                    if len(result["output"].encode()) > MAX_RETAINED_BYTES:
                        raise GearFifthError("output_limit", "Workflow tool output exceeds 1 MiB")
                    value = (
                        decode_json(result["output"])
                        if step.get("decode") == "json"
                        else result["output"]
                    )
                else:
                    value = transform(step, values)
                retained += size(value)
                if retained > MAX_RETAINED_BYTES:
                    raise GearFifthError("output_limit", "Workflow retained values exceed 1 MiB")
                values[current] = value
                completed += 1
            check()
            if cancel.is_set():
                raise GearFifthError(
                    "cancelled", "Workflow stopped after its last step; see completed calls"
                )
            value = template(
                call["arguments"]["output"], values, resolve=True, max_bytes=output_limit
            )
            text = encoded(
                {"state": "completed", "completed": completed, "calls": calls, "value": value}
            )
            if len(text.encode()) > output_limit:
                raise GearFifthError(
                    "output_limit",
                    "Workflow final output exceeds the tool budget; select fewer fields",
                )
            return tool_result(call["id"], text)
        except GearFifthError as error:
            if calls:
                error.side_effect = "possible"
            text = encoded(
                {
                    "state": "stopped",
                    "completed": completed,
                    "step": current,
                    "calls": calls,
                    "error": error.to_dict(),
                }
            )
            return bound(tool_result(call["id"], text, status="failed", error=error), output_limit)
