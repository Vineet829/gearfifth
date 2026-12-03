"""SDK tools always use the shared external-action policy and exact approvals."""

from __future__ import annotations

import asyncio
import copy
import hashlib
import json

from . import sdk_output
from .policy import fingerprint, prepared
from .protocol import GearFifthError, tool_result
from .providers.common import redact_records
from .sdk import Context, invoke, text_result
from .tools import bound, validate_arguments


class ExtensionTool:
    modes = {"build"}

    def __init__(self, extension, definition):
        if type(definition.defer_loading) is not bool:
            raise GearFifthError("invalid_arguments", "Tool defer_loading must be a boolean")
        if type(definition.retain_output) is not bool:
            raise GearFifthError("invalid_arguments", "Tool retain_output must be a boolean")
        self.retain_output = definition.retain_output
        self.definition = definition
        self.defer_loading = definition.defer_loading
        self._spec = {
            "name": f"{extension.name}__{definition.name}",
            "description": definition.description,
            "effects": ["external"],
            "input_schema": copy.deepcopy(definition.input_schema),
        }
        schema = self._spec["input_schema"]
        try:
            encoded = json.dumps(self._spec, allow_nan=False).encode()
            valid = (
                len(encoded) <= 16 * 1024
                and isinstance(schema, dict)
                and schema.get("type") == "object"
                and isinstance(schema.get("properties"), dict)
                and all(isinstance(value, dict) for value in schema["properties"].values())
                and isinstance(schema.get("required", []), list)
                and set(schema.get("required", [])) <= set(schema["properties"])
                and "_binding" not in schema["properties"]
                and schema.get("additionalProperties") is False
            )
        except (ValueError, TypeError, RecursionError):
            valid = False
        if not valid:
            raise GearFifthError(
                "invalid_arguments", "Extension tools need a bounded closed object schema"
            )
        required = set(schema.get("required", []))
        checked_types = (None, "string", "integer", "number", "boolean", "array", "object", "null")
        for name, rule in schema["properties"].items():
            # Forward opaque type declarations such as unions just as before.
            if "default" not in rule or rule.get("type") not in checked_types:
                continue
            field = {"properties": {name: rule}, "required": [name] if name in required else []}
            try:
                validate_arguments({"arguments": {name: rule["default"]}}, {"input_schema": field})
            except (GearFifthError, TypeError, KeyError):
                raise GearFifthError(
                    "invalid_arguments",
                    f"Extension tool {self._spec['name']} has an invalid default for {json.dumps(name)}",
                ) from None
        contract = encoded + extension.version.encode()
        self.binding = hashlib.sha256(
            (b"retain-output\x00" if self.retain_output else b"") + contract
        ).hexdigest()

    def spec(self):
        return copy.deepcopy(self._spec)

    async def prepare(self, call, context):
        args = call.get("arguments")
        if not isinstance(args, dict) or call.get("name") != self._spec["name"]:
            raise GearFifthError("invalid_arguments", "Invalid extension tool call")
        args = copy.deepcopy(args)
        if args.pop("_binding", self.binding) != self.binding:
            raise GearFifthError("stale_read", "Extension version/schema changed; prepare again")
        try:
            size = len(json.dumps(args, allow_nan=False).encode())
        except (ValueError, TypeError, RecursionError):
            raise GearFifthError(
                "invalid_arguments", "Extension arguments must be finite JSON"
            ) from None
        if size > 64 * 1024:
            raise GearFifthError("invalid_arguments", "Extension arguments exceed 64 KiB")
        args = validate_arguments({**call, "arguments": args}, self._spec)
        args["_binding"] = self.binding
        return prepared(
            {**call, "arguments": args},
            ["external"],
            context["workspace"],
            summary=f"Extension {call['name']}\n"
            + json.dumps(call["arguments"], ensure_ascii=False)
            + (
                "\nLarge results may be saved privately for this session."
                if self.retain_output
                else ""
            ),
        )

    async def execute(self, action, context):
        call = action["call"]
        started = False
        try:
            verified = await self.prepare(call, context)
            if (
                fingerprint(action) != action.get("fingerprint")
                or verified["fingerprint"] != action["fingerprint"]
            ):
                raise GearFifthError("stale_read", "Extension action changed after preparation")
            if not context.get("approved"):
                raise GearFifthError("approval_rejected", "Extension tools require exact approval")
            cancel = context["cancel"]
            if cancel.is_set():
                raise GearFifthError("cancelled", "Extension cancelled before execution")
            ctx = Context(context["workspace"], context["mode"], context["session"].id, cancel)
            # An optional property the model sent as null is left out, so a callback
            # only sees values of the declared types.
            required = set(self._spec["input_schema"].get("required", []))
            args = {
                key: value
                for key, value in call["arguments"].items()
                if key != "_binding" and (value is not None or key in required)
            }
            started = True
            output = text_result(
                await invoke(
                    self.definition.execute,
                    copy.deepcopy(args),
                    ctx,
                    cancel=cancel,
                    timeout_ms=min(
                        self.definition.timeout_ms, context["limits"]["max_command_timeout_ms"]
                    ),
                )
            )
            limit = context["limits"]["tool_output_max_bytes"]
            result = bound(tool_result(call["id"], output), limit)
            if (
                self.retain_output
                and result["truncated"]
                and "output" not in context["policy"].denied_tools
            ):
                safe = redact_records(output)
                result = bound(tool_result(call["id"], safe), limit)
                if result["truncated"]:
                    try:
                        identifier = sdk_output.save(context, call["name"], self.binding, safe)
                    except (OSError, GearFifthError):
                        return result  # The approved callback already finished.
                    hint = f"\n[use output id={identifier}]"
                    result = bound(tool_result(call["id"], safe), limit - len(hint))
                    result["output"] += hint
            return result
        except GearFifthError as error:
            if started:
                error.side_effect = "possible"
            return tool_result(call["id"], error.message, status="failed", error=error)
        except asyncio.CancelledError:
            raise
