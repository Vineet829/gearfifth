"""Version 1 extension contracts for explicit, trusted Python embedders.

Extensions are supplied as objects by the application owner. This module does
not discover, import or install project code. Capability declarations validate
API compatibility; they are not an in-process Python sandbox.
"""

from __future__ import annotations

import asyncio
import copy
import inspect
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from pathlib import Path

from .protocol import GearFifthError
from .providers.common import Provider, cancellable

API_VERSION = 1
CAPABILITIES = frozenset({"tools", "providers", "events", "commands"})
_NAME = re.compile(r"[a-z][a-z0-9_]{0,23}\Z")

__all__ = ["API_VERSION", "Extension", "Tool", "Command", "Context", "Provider"]


@dataclass(frozen=True)
class Context:
    """What a tool or command callback learns about the session it runs in.

    ``workspace`` is the resolved project directory. ``mode`` is the session mode
    when the callback starts; tools only run in ``"build"``. ``session_id`` names
    the durable session. ``cancel`` is set when the user stops the operation; a
    callback must then return promptly. A deadline cancels the callback's
    coroutine instead of setting this event. The context holds no agent, policy
    or session object, so a callback cannot change them through it.
    """

    workspace: Path
    mode: str
    session_id: str
    cancel: asyncio.Event


@dataclass(frozen=True)
class Tool:
    """A model-visible tool supplied by an extension.

    The model sees it as ``<extension name>__<name>``. ``name`` matches
    ``[a-z][a-z0-9_]{0,23}`` and is unique within its extension. ``description``
    is 1 to 2,048 UTF-8 bytes. ``input_schema`` is a closed JSON object schema:
    ``"type": "object"``, a ``properties`` object, an optional ``required`` list
    and ``"additionalProperties": False``. The property name ``_binding`` is
    reserved. Name, description and schema together must encode to at most
    16 KiB of JSON.

    Gear Fifth checks top-level argument names, primitive types, enums, numeric
    minimum and maximum, string lengths and array sizes. It is not a full JSON
    Schema validator: ``execute`` must check nested values and domain rules.
    Arguments are limited to 64 KiB of JSON.

    ``execute(arguments, context)`` must be an async function that returns text
    of at most 1 MiB; the model sees it cut to the session's tool output limit.
    Every call is an external action: it runs only in Build mode with host
    execution, after the user approves that exact call. The approval is bound
    to the extension version and this schema. ``timeout_ms`` is 1 to 300,000
    milliseconds and is also capped by the session's command time limit.
    Timeouts and cancellation are never retried, and a started call that fails
    is recorded as possibly having had effects. ``defer_loading=True`` keeps the
    schema out of model requests until the model finds the tool with
    ``tool_search``. Set ``retain_output=True`` to let this session recover
    clipped successful results through ``output``. The default only keeps the preview.
    """

    name: str
    description: str
    input_schema: dict
    execute: Callable[[dict, Context], Awaitable[str]]
    timeout_ms: int = 30_000
    defer_loading: bool = False
    retain_output: bool = False


@dataclass(frozen=True)
class Command:
    """A local slash command supplied by an extension and listed in ``/help``.

    Users run it as ``/<extension name>:<name>``. ``name`` follows the same rules
    as a :class:`Tool` name, and ``description`` is 1 to 2,048 UTF-8 bytes.
    ``execute(argument, context)`` receives the text after the command and must
    be an async function that returns text. Output over 64 KiB fails with an
    ``extension_error``. A command never creates a user turn or a model request.
    ``timeout_ms`` is 1 to 300,000 milliseconds.
    """

    name: str
    description: str
    execute: Callable[[str, Context], Awaitable[str]]
    timeout_ms: int = 5_000


@dataclass(frozen=True)
class Extension:
    """One trusted extension, passed to ``open_runtime(..., extensions=(...,))``.

    Gear Fifth checks every manifest before it starts a provider or opens a session.
    ``name`` follows the :class:`Tool` name rules and is unique among the
    runtime's extensions. ``version`` is 1 to 64 characters and is bound into
    each tool's approval. ``api_version`` must equal :data:`API_VERSION`; any
    other value fails with ``extension_version``. ``capabilities`` must equal the
    set of exports that are present: ``"tools"``, ``"commands"``, ``"providers"``
    for ``provider`` and ``"events"`` for ``on_event``.

    ``provider`` is a synchronous factory, called as
    ``provider(config, effort=...)`` with a copy of the configuration. Each call
    must return a new, independently usable :class:`Provider`. It replaces the
    provider for the whole runtime, including model roles and workers, and only
    one extension may supply it. ``on_event`` is awaited with a separate copy of
    each durable event and transient update, after the frontend receives it. It
    must finish within 1 second; a timeout or failure stops the operation with
    an error. ``close`` releases extension-owned resources. It runs
    once on normal exit, failed startup or cancellation, even when another
    callback fails.

    A runtime accepts at most 16 extensions, each with at most 16 tools and
    16 commands. Extensions run with the application's full process authority;
    capability declarations check compatibility and routing, not isolation.
    """

    name: str
    version: str
    api_version: int
    capabilities: frozenset[str]
    tools: tuple[Tool, ...] = ()
    commands: tuple[Command, ...] = ()
    provider: Callable[..., Provider] | None = None
    on_event: Callable[[dict], Awaitable[None]] | None = None
    close: Callable[[], Awaitable[None]] | None = None


async def invoke(callback, *args, cancel=None, timeout_ms=5_000):
    """Callbacks must be cooperative async functions; cancellation is never retried."""
    if cancel is not None and cancel.is_set():
        raise GearFifthError("cancelled", "Extension cancelled before execution")
    try:
        async with asyncio.timeout(timeout_ms / 1000):
            value = callback(*args)
            if not inspect.isawaitable(value):
                raise GearFifthError("extension_error", "Extension callbacks must be asynchronous")
            return await cancellable(value, cancel)
    except TimeoutError:
        raise GearFifthError("timeout", "Extension timed out; it was not retried") from None
    except GearFifthError as error:
        if error.code == "cancelled":
            raise GearFifthError("cancelled", "Extension cancelled; it was not retried") from None
        raise
    except asyncio.CancelledError:
        raise
    except Exception:
        # Exception reprs from plugins may contain credentials or private paths.
        raise GearFifthError(
            "extension_error", "Extension callback failed; it was not retried"
        ) from None


def text_result(value) -> str:
    try:
        valid = isinstance(value, str) and len(value.encode()) <= 1024 * 1024
    except UnicodeError:
        valid = False
    if not valid:
        raise GearFifthError("extension_error", "Extension result must be text of at most 1 MiB")
    return value


class ExtensionSet:
    def __init__(self, extensions):
        from .sdk_tools import ExtensionTool

        if not isinstance(extensions, (tuple, list)) or len(extensions) > 16:
            raise GearFifthError(
                "invalid_arguments", "Supply at most 16 explicit Python extensions"
            )
        self.extensions = tuple(extensions)
        self.tools, self.commands, self.manifests, self.providers = [], {}, [], []
        names = set()
        self.provider_factory = None
        for extension in self.extensions:
            if not isinstance(extension, Extension):
                raise GearFifthError("invalid_arguments", "Expected a Gear Fifth SDK Extension")
            if type(extension.api_version) is not int or extension.api_version != API_VERSION:
                raise GearFifthError(
                    "extension_version",
                    f"Extension requires API {extension.api_version}; Gear Fifth supports API {API_VERSION}",
                )
            if (
                not isinstance(extension.name, str)
                or not _NAME.fullmatch(extension.name)
                or extension.name in names
                or not isinstance(extension.version, str)
                or not 0 < len(extension.version) <= 64
                or not isinstance(extension.capabilities, (set, frozenset))
                or not extension.capabilities <= CAPABILITIES
            ):
                raise GearFifthError("invalid_arguments", "Invalid or duplicate extension manifest")
            names.add(extension.name)
            present = {
                key
                for key, value in {
                    "tools": extension.tools,
                    "commands": extension.commands,
                    "providers": extension.provider,
                    "events": extension.on_event,
                }.items()
                if value
            }
            if present != extension.capabilities:
                raise GearFifthError(
                    "invalid_arguments", "Extension capabilities must match its exports"
                )
            if any(
                item is not None and not callable(item)
                for item in (extension.provider, extension.on_event, extension.close)
            ):
                raise GearFifthError("invalid_arguments", "Extension exports must be callable")
            if extension.provider:
                if self.provider_factory is not None:
                    raise GearFifthError(
                        "invalid_arguments", "Only one extension may supply providers"
                    )
                self.provider_factory = extension.provider
            for kind, entries, expected in (
                ("tool", extension.tools, Tool),
                ("command", extension.commands, Command),
            ):
                if not isinstance(entries, (list, tuple)) or len(entries) > 16:
                    raise GearFifthError(
                        "invalid_arguments", "An extension allows at most 16 tools/commands"
                    )
                registered = set()
                for entry in entries:
                    if (
                        not isinstance(entry, expected)
                        or not isinstance(entry.name, str)
                        or not _NAME.fullmatch(entry.name)
                        or entry.name in registered
                        or not isinstance(entry.description, str)
                        or not 0 < len(entry.description.encode()) <= 2048
                        or not callable(entry.execute)
                        or type(entry.timeout_ms) is not int
                        or not 1 <= entry.timeout_ms <= 300_000
                    ):
                        raise GearFifthError(
                            "invalid_arguments", f"Invalid or duplicate extension {kind}"
                        )
                    registered.add(entry.name)
                    if kind == "tool":
                        self.tools.append(ExtensionTool(extension, entry))
                    else:
                        self.commands[f"/{extension.name}:{entry.name}"] = entry
            self.manifests.append(
                {
                    "name": extension.name,
                    "version": extension.version,
                    "api_version": extension.api_version,
                    "capabilities": sorted(present),
                }
            )

    def factories(self, factories):
        if self.provider_factory is None:
            return factories

        def provider(config, **options):
            value = self.provider_factory(copy.deepcopy(config), **options)
            self.providers.append(value)
            if not all(
                callable(getattr(value, name, None)) for name in ("info", "capabilities", "stream")
            ):
                raise GearFifthError(
                    "extension_error", "Extension provider must implement the Provider API"
                )
            return value

        return replace(factories, provider=provider)

    def event_sink(self, sink):
        async def emit(event):
            if sink is not None:
                value = sink(event)
                if inspect.isawaitable(value):
                    await value
            for extension in self.extensions:
                if extension.on_event is not None:
                    await invoke(extension.on_event, copy.deepcopy(event), timeout_ms=1000)

        return emit

    def transfer_provider(self, provider):
        """Hand a fresh worker adapter to its bounded owner, releasing retained state."""
        if sum(value is provider for value in self.providers) != 1:
            raise GearFifthError(
                "extension_error", "Subagent provider factory must return a fresh adapter"
            )
        self.providers = [value for value in self.providers if value is not provider]

    async def close(self):
        errors, seen = [], set()
        callbacks = [extension.close for extension in reversed(self.extensions) if extension.close]
        for provider in reversed(self.providers):
            callback = getattr(provider, "aclose", None) or getattr(provider, "close", None)
            if callback and id(provider) not in seen:
                seen.add(id(provider))
                callbacks.append(callback)
        for callback in callbacks:
            try:
                value = callback()
                if inspect.isawaitable(value):
                    await value
            except BaseException as error:
                errors.append(error)
        self.providers.clear()
        if errors:
            raise GearFifthError("extension_error", "Extension cleanup failed") from None
