"""``gearfifth models``: the model in use, the models of your servers and of those found.

It asks each configured server, each hosted service whose key is set or saved,
and each model server running on this computer for its models; ``gearfifth
connect`` saves a choice.
"""

from __future__ import annotations

import asyncio
import os
from collections.abc import Mapping

import httpx

from .model_setup import (
    configured_servers,
    downloaded_ollama_models,
    empty_server_hint,
    find_installed,
    find_local_servers,
    found_sources,
    list_configured_models,
    memory_state,
    model_sources,
    ollama_startable,
    source_models,
)
from .presentation import sanitize
from .protocol import GearFifthError
from .providers.common import check_base_url
from .providers.presets import PRESETS
from .providers.registry import describe_selection

# Models listed per server; a longer list ends with how many more there are.
SHOWN_MODELS = 20
INSTALLED = "Installed here but not running; start one with its line:"


def _plain(text: str) -> str:
    return sanitize(text, exact=True).replace("\n", " ")


async def models_report(
    config: dict,
    *,
    environ: Mapping[str, str] | None = None,
    candidates: list[tuple[str, str]] | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
    search_path: str | None = None,
) -> dict:
    """The model in use, the configured servers' models, and servers found but not set up.

    Asks each configured server, each hosted service whose key is set or saved,
    and each local server that answers for its models, side by side; the
    ``/model`` list collects the same sources (``model_setup.model_sources``).
    Runtimes installed here (on ``search_path``, the PATH by default) that answer
    nowhere are listed under ``installed`` with their start lines.
    """
    environ = os.environ if environ is None else environ
    selected = describe_selection(config) if config["model"]["model"].strip() else {}
    servers = configured_servers(config)
    sources = model_sources(config, environ)
    connected = [source for source in sources if source.kind == "connected"]
    local = await find_local_servers(candidates, transport=transport)
    found = await found_sources(config, sources, running=local)
    rows, *listed = await asyncio.gather(
        list_configured_models(config, environ, transport=transport),
        *(
            source_models(config, source, environ, transport=transport)
            for source in [*connected, *found]
        ),
        return_exceptions=True,
    )
    for outcome in (rows, *listed):
        if isinstance(outcome, BaseException) and not isinstance(outcome, GearFifthError):
            raise outcome
    for row in rows:
        row["in_use"] = (
            "error" not in row
            and row["provider"] == selected.get("provider")
            and row["model"] == selected.get("model")
        )
    unreadable = {row["provider"] for row in rows if "error" in row}
    running = {server.preset for name, server in servers.items() if name not in unreadable}
    running.update(server.preset for server in local)
    installed = [
        {"server": item.preset, "label": item.label, "program": item.program, "start": item.start}
        for item in find_installed(running, search_path)
    ]
    for item in installed:
        # Ollama's downloaded models, read from its folder; choosing one starts it.
        if item["server"] == "ollama" and ollama_startable(environ):
            downloaded = downloaded_ollama_models(environ)
            if downloaded:
                item.update(models=downloaded, state="not running")

    def models(entry: dict, outcome) -> dict:
        if isinstance(outcome, GearFifthError):
            if outcome.code == "model_loading":
                entry.update(models=[], loading=True)
            else:
                entry["error"] = outcome.message
            return entry
        entry["models"] = [row["model"] for row in outcome]
        states = {
            row["model"]: memory_state(
                bool(row.get("loaded")), bool(row.get("loading")), row.get("cpu_share")
            )
            for row in outcome
            if row.get("loaded") or row.get("loading")
        }
        if states:
            entry["states"] = states
        return entry

    keys = [
        models(
            {
                "service": source.server.preset,
                "label": source.server.label,
                "variable": source.server.key_env,
                "saved": source.server.key_saved and not source.server.key_set,
            },
            outcome,
        )
        for source, outcome in zip(connected, listed, strict=False)
    ]
    found_entries = [
        models(
            {
                "server": source.server.preset,
                "label": source.server.label,
                "endpoint": source.server.endpoint,
            },
            outcome,
        )
        for source, outcome in zip(found, listed[len(connected) :], strict=True)
    ]
    return {
        "model": f"{selected['provider']}/{selected['model']}" if selected else None,
        "servers": {
            name: {"label": server.label, "endpoint": server.endpoint, "preset": server.preset}
            for name, server in servers.items()
        },
        "models": rows,
        "found": found_entries,
        "keys": keys,
        "installed": installed,
    }


def _limited(names: list[str]) -> list[str]:
    lines = [f"  {_plain(name)}" for name in names[:SHOWN_MODELS]]
    if len(names) > SHOWN_MODELS:
        lines.append(
            f"  … and {len(names) - SHOWN_MODELS} more (gearfifth models --json lists all)"
        )
    return lines


def _installed_text(report: dict) -> list[str]:
    installed = report.get("installed") or []
    if not installed:
        return []
    lines = ["", INSTALLED, *(f"  {_plain(item['label'])}: {item['start']}" for item in installed)]
    for item in installed:
        if item.get("models"):
            lines += [
                "",
                f"{_plain(item['label'])}: installed here, not running; "
                "choosing one of its models starts it",
                *(
                    line if line.lstrip().startswith("…") else f"{line}  (not running)"
                    for line in _limited(item["models"])
                ),
                f"  Use one with: gearfifth --provider {item['server']} --model MODEL",
            ]
    return lines


def models_text(report: dict) -> str:
    """The report of ``models_report`` as readable lines."""
    if not report["models"] and not report["found"] and not report["keys"]:
        lead = "No model is set" if report["model"] is None else f"In use: {report['model']}"
        return "\n".join(
            [
                f"{lead}, and no model server answered on this computer.",
                *_installed_text(report)[1:],
                "Run gearfifth connect to choose a provider: a hosted service, a model server "
                "here or another address.",
            ]
        )
    lines = [f"In use: {_plain(report['model'])}" if report["model"] else "No model is set yet."]
    for name, server in report["servers"].items():
        rows = [row for row in report["models"] if row["provider"] == name]
        lines += ["", f"{_plain(name)} · {_plain(server['label'])} at {server['endpoint']}"]
        names = []
        for row in rows:
            if "error" in row:
                lines.append(f"  could not list models: {_plain(row['error'])}")
                continue
            details = []
            if row.get("context_window"):
                details.append(f"{row['context_window']} tokens")
            if row.get("tools") is False:
                details.append("chat only")
            state = memory_state(
                bool(row.get("loaded")), bool(row.get("loading")), row.get("cpu_share")
            )
            if state:
                details.append(state)
            if row.get("in_use"):
                details.append("in use")
            names.append(row["reference"] + (f"  ({', '.join(details)})" if details else ""))
        if not rows and empty_server_hint(server.get("preset")):
            lines.append(f"  {_plain(empty_server_hint(server.get('preset')))}")
        lines += _limited(names)
    for entry in report["found"]:
        state = "running, still loading its model" if entry.get("loading") else "running"
        lines += ["", f"{_plain(entry['label'])} at {entry['endpoint']}: {state}, not set up yet"]
        if "error" in entry:
            lines.append(f"  could not list models: {_plain(entry['error'])}")
        elif (
            not entry["models"] and not entry.get("loading") and empty_server_hint(entry["server"])
        ):
            lines.append(f"  {_plain(empty_server_hint(entry['server']))}")
        else:
            states = entry.get("states", {})
            lines += _limited(
                [
                    name + (f"  ({states[name]})" if name in states else "")
                    for name in entry["models"]
                ]
            )
        # A server away from its built-in address, such as llama.cpp on its earlier
        # port 8080, is reached only when the command names that address.
        where = f"--provider {entry['server']}"
        if entry["endpoint"] != check_base_url(PRESETS[entry["server"]].endpoint):
            where += f" --endpoint {entry['endpoint']}"
        lines.append(f"  Use one with: gearfifth {where} --model MODEL")
    for key in report["keys"]:
        how = "a key is saved" if key.get("saved") else f"{key['variable']} is set"
        lines += [
            "",
            f"{_plain(key['label'])}: {how}; "
            f"use it with: gearfifth --provider {key['service']} --model MODEL",
        ]
        if "error" in key:
            lines.append(f"  could not list models: {_plain(key['error'])}")
        else:
            lines += _limited(key.get("models", []))
    lines += _installed_text(report)
    lines += [
        "",
        "Switch with gearfifth --model NAME for one run or /model NAME in a session;",
        "gearfifth connect saves a choice.",
    ]
    return "\n".join(lines)
