"""Shared bounded settings for optional core features.

Both file configuration and direct core clients use these validators so a UI
cannot accidentally give a feature different limits from the terminal client.
"""

from __future__ import annotations

from .providers.registry import unknown_fields, value_error


def _settings(value: dict, defaults: dict, ranges: dict, label: str) -> dict:
    """Errors name the field, the value and the allowed range; the caller adds the file."""
    unknown_fields(value, set(defaults), label + ".")
    result = {**defaults, **value}
    if type(result["enabled"]) is not bool:
        raise value_error(f"{label}.enabled", result["enabled"], None, "use true or false")
    for key, (minimum, maximum) in ranges.items():
        if type(result[key]) is not int or not minimum <= result[key] <= maximum:
            raise value_error(
                f"{label}.{key}",
                result[key],
                None,
                f"use a whole number from {minimum} to {maximum}",
            )
    return result


def automatic_memory_settings(value: dict) -> dict:
    return _settings(
        value,
        {"enabled": False, "max_bytes": 4096, "max_sources": 8},
        {"max_bytes": (1024, 65536), "max_sources": (1, 64)},
        "automatic_memory",
    )


def team_settings(value: dict) -> dict:
    # max_subagents was max_workers in Gear Fifth 0.3.0: that name is still read, and
    # checked as written; load_config says it is now max_subagents.
    size = (
        "max_workers"
        if isinstance(value, dict) and "max_workers" in value and "max_subagents" not in value
        else "max_subagents"
    )
    result = _settings(
        value,
        {"enabled": False, size: 3, "max_requests": 8},
        {size: (1, 8), "max_requests": (1, 100)},
        "teams",
    )
    return {
        "enabled": result["enabled"],
        "max_subagents": result[size],
        "max_requests": result["max_requests"],
    }


def text_tool_call_settings(value: dict) -> dict:
    """``enabled``: read a tool call that a model wrote as text in its own format
    as that call; see ``core.text_calls``. On by default."""
    return _settings(value, {"enabled": True}, {}, "text_tool_calls")


def tolerant_edit_settings(value: dict) -> dict:
    """``[tolerant_edits]``: with ``enabled = false`` an edit's old text must match
    exactly, as ``gearfifth.tools.filesystem.replace_once`` describes."""
    return _settings(value, {"enabled": True}, {}, "tolerant_edits")


def workflow_settings(value: dict) -> dict:
    return _settings(
        value,
        {"enabled": False, "max_calls": 32},
        {"max_calls": (1, 64)},
        "workflows",
    )
