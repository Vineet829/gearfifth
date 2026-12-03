"""Bounded LSP stdio transport and trusted server declarations.

LSP uses byte-counted frames and asynchronous server notifications, unlike the
newline MCP transport. Policy, subprocess isolation and file authority remain in
Gear Fifth's existing execution and tool layers.
"""

from __future__ import annotations

import asyncio
import copy
import json
import os
import re
from collections.abc import Mapping
from contextlib import AbstractAsyncContextManager, nullcontext
from pathlib import Path
from typing import Any

from . import __version__
from .execution import PROVIDER_KEY_VARIABLES, kill_group, leftovers
from .execution.sandbox import remove_command_folder
from .protocol import GearFifthError

MAX_FRAME = 2 * 1024 * 1024
MAX_HEADER = 8192
MAX_TRAFFIC = 16 * 1024 * 1024
MAX_MESSAGES = 1024
MAX_INITIALIZATION = 64 * 1024


def json_text(value: Any) -> str:
    return json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
    )


def validate_servers(servers: Mapping[str, dict]) -> dict[str, dict]:
    """Return copied, normalized trusted settings without starting a server."""
    if not isinstance(servers, dict) or len(servers) > 16:
        raise GearFifthError(
            "invalid_arguments", "lsp_servers must contain at most 16 server tables"
        )
    allowed = {"command", "args", "env", "languages", "timeout_ms", "initialization_options"}
    result = {}
    for name, original in servers.items():
        if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", name):
            raise GearFifthError("invalid_arguments", "Invalid LSP server name")
        if not isinstance(original, dict) or set(original) - allowed:
            raise GearFifthError("invalid_arguments", "Unknown LSP server configuration field")
        value = copy.deepcopy(original)
        command = value.get("command")
        args, env = value.setdefault("args", []), value.setdefault("env", [])
        languages = value.get("languages")
        timeout = value.setdefault("timeout_ms", 30_000)
        initialization = value.setdefault("initialization_options", {})
        if (
            not isinstance(command, str)
            or not command.strip()
            or "\0" in command
            or len(command.encode()) > 4096
        ):
            raise GearFifthError(
                "invalid_arguments", "LSP command must be a nonempty executable name or path"
            )
        if (
            not isinstance(args, list)
            or len(args) > 64
            or any(
                not isinstance(arg, str) or "\0" in arg or len(arg.encode()) > 8192 for arg in args
            )
        ):
            raise GearFifthError(
                "invalid_arguments", "LSP args must contain at most 64 bounded strings"
            )
        if (
            not isinstance(env, list)
            or len(env) > 32
            or any(
                not isinstance(key, str) or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,127}", key)
                for key in env
            )
            or len(set(env)) != len(env)
        ):
            raise GearFifthError(
                "invalid_arguments", "LSP env must name at most 32 distinct environment variables"
            )
        # The built-in model key variables never reach a language server, whichever
        # model is configured; configuration also refuses the configured key variables.
        listed = sorted(PROVIDER_KEY_VARIABLES.intersection(env)) if isinstance(env, list) else []
        if listed:
            raise GearFifthError(
                "invalid_arguments",
                f"lsp_servers.{name} cannot use {', '.join(listed)}: that variable holds a "
                "model provider credential; give the server its own variable",
            )
        if (
            not isinstance(languages, dict)
            or not 1 <= len(languages) <= 32
            or any(
                not isinstance(extension, str)
                or not re.fullmatch(r"\.[A-Za-z0-9][A-Za-z0-9_.+-]{0,31}", extension)
                or not isinstance(language, str)
                or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_+.-]{0,63}", language)
                for extension, language in languages.items()
            )
        ):
            raise GearFifthError(
                "invalid_arguments", "LSP languages must map file extensions to language IDs"
            )
        if type(timeout) is not int or not 100 <= timeout <= 300_000:
            raise GearFifthError(
                "invalid_arguments", "LSP timeout_ms must be between 100 and 300000"
            )
        try:
            valid = (
                isinstance(initialization, dict)
                and len(json_text(initialization).encode()) <= MAX_INITIALIZATION
            )
        except (ValueError, TypeError, UnicodeError, RecursionError):
            valid = False
        if not valid:
            raise GearFifthError(
                "invalid_arguments",
                "LSP initialization_options must be a JSON object of at most 64 KiB",
            )
        result[name] = value
    return result


def protocol_error(message: str) -> GearFifthError:
    return GearFifthError("lsp_protocol", message, side_effect="possible")


def _invalid_json_constant(value: str) -> None:
    raise ValueError(f"Invalid JSON constant: {value}")


class LspClient:
    """One approved operation owns one process, reader and bounded request set."""

    def __init__(
        self,
        command: dict,
        workspace: Path,
        initialization: dict,
        *,
        launch: AbstractAsyncContextManager | None = None,
    ):
        self.command, self.workspace, self.initialization = command, workspace, initialization
        self.launch = launch if launch is not None else nullcontext(command)
        self.process: asyncio.subprocess.Process | None = None
        self.reader: asyncio.Task | None = None
        self.pending: dict[int, asyncio.Future] = {}
        self.sequence = 0
        self.write_lock = asyncio.Lock()
        self.close_lock = asyncio.Lock()
        self.capabilities: dict = {}
        self.initialized = False
        self.document_uri: str | None = None
        self.open_document = False
        self.diagnostics: dict | None = None
        self.diagnostics_ready = asyncio.Event()
        self.error: GearFifthError | None = None
        self.closing = False
        # What the server starts inherits this marker, so helpers it leaves running
        # are found and stopped with it, as for commands (execution/leftovers.py).
        self.marker: leftovers.Marker | None = None
        # The temporary folder the sandbox made for the server's command: it lasts as
        # long as the server, and is removed once the server has ended.
        self.temporary: str | None = None

    async def start(self) -> None:
        if os.name != "posix":
            raise GearFifthError(
                "isolation_unavailable", "LSP subprocesses require POSIX process groups"
            )
        async with self.close_lock:
            if self.closing:
                raise GearFifthError("cancelled", "Language server was closed before startup")
            try:
                self.marker = leftovers.Marker()
                async with self.launch as command:
                    self.temporary = command.get("_temporary")
                    # As for commands (execution.run): the markers of the runs this
                    # Gear Fifth is inside too, so the server ends with them.
                    descriptor = (
                        ()
                        if command.get("_own_pid_namespace")
                        else (self.marker.descriptor, *leftovers.inherited()[1])
                    )
                    self.process = await asyncio.create_subprocess_exec(
                        command["program"],
                        *command["args"],
                        cwd=command["cwd"],
                        env=self.marker.environment(command["env"], descriptor),
                        stdin=asyncio.subprocess.PIPE,
                        stdout=asyncio.subprocess.PIPE,
                        stderr=asyncio.subprocess.DEVNULL,
                        start_new_session=True,
                        pass_fds=(*command.get("_pass_fds", ()), *descriptor),
                        limit=MAX_HEADER,
                    )
                self.marker.launched()
            except OSError as error:
                raise GearFifthError(
                    "lsp_unavailable",
                    "Cannot start the configured language server; check its executable and environment",
                ) from error
            self.reader = asyncio.create_task(self._read_loop())
        response = await self.request(
            "initialize",
            {
                "processId": os.getpid(),
                "rootUri": self.workspace.as_uri(),
                "clientInfo": {"name": "gearfifth", "version": __version__},
                "workspaceFolders": [{"uri": self.workspace.as_uri(), "name": self.workspace.name}],
                "initializationOptions": self.initialization,
                "capabilities": {
                    "general": {"positionEncodings": ["utf-16"]},
                    "workspace": {
                        "applyEdit": False,
                        "workspaceFolders": True,
                        "configuration": False,
                    },
                    "textDocument": {
                        "synchronization": {"dynamicRegistration": False},
                        "documentSymbol": {
                            "dynamicRegistration": False,
                            "hierarchicalDocumentSymbolSupport": True,
                        },
                        "references": {"dynamicRegistration": False},
                        "diagnostic": {
                            "dynamicRegistration": False,
                            "relatedDocumentSupport": False,
                        },
                        "publishDiagnostics": {"versionSupport": True},
                    },
                },
            },
        )
        if not isinstance(response, dict) or not isinstance(response.get("capabilities"), dict):
            raise protocol_error("LSP initialize did not return capabilities")
        self.capabilities = response["capabilities"]
        if self.capabilities.get("positionEncoding", "utf-16") != "utf-16":
            raise protocol_error("Language server selected an unsupported position encoding")
        await self.notify("initialized", {})
        self.initialized = True

    async def sync_document(self, path: Path, language: str, text: str) -> None:
        self.document_uri = path.as_uri()
        sync = self.capabilities.get("textDocumentSync", 0)
        opens = sync.get("openClose", False) if isinstance(sync, dict) else sync in (1, 2)
        if opens:
            await self.notify(
                "textDocument/didOpen",
                {
                    "textDocument": {
                        "uri": self.document_uri,
                        "languageId": language,
                        "version": 1,
                        "text": text,
                    }
                },
            )
            self.open_document = True

    async def _send(self, value: dict) -> None:
        if self.process is None or self.process.stdin is None:
            raise protocol_error("Language server is not connected")
        raw = json_text(value).encode("utf-8")
        if len(raw) > MAX_FRAME:
            raise GearFifthError("output_limit", "LSP request exceeds 2 MiB")
        async with self.write_lock:
            self.process.stdin.write(f"Content-Length: {len(raw)}\r\n\r\n".encode("ascii") + raw)
            await self.process.stdin.drain()

    async def notify(self, method: str, params: Any = None) -> None:
        value = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            value["params"] = params
        await self._send(value)

    async def request(self, method: str, params: Any = None) -> Any:
        if self.error:
            raise self.error
        if len(self.pending) >= 8:
            raise protocol_error("Too many pending LSP requests")
        self.sequence += 1
        identifier = self.sequence
        future = asyncio.get_running_loop().create_future()
        self.pending[identifier] = future
        value = {"jsonrpc": "2.0", "id": identifier, "method": method}
        if params is not None:
            value["params"] = params
        try:
            await self._send(value)
            return await future
        except asyncio.CancelledError:
            try:
                await asyncio.wait_for(self.notify("$/cancelRequest", {"id": identifier}), 0.1)
            except (OSError, GearFifthError, TimeoutError):
                pass
            raise
        finally:
            self.pending.pop(identifier, None)
            if not future.done():
                future.cancel()
            elif not future.cancelled():
                future.exception()

    async def published_diagnostics(self) -> dict:
        await self.diagnostics_ready.wait()
        if self.error:
            raise self.error
        if self.diagnostics is None:
            raise protocol_error("Language server closed before publishing diagnostics")
        return self.diagnostics

    async def _read_frame(self) -> tuple[dict, int]:
        assert self.process and self.process.stdout
        header = await self.process.stdout.readuntil(b"\r\n\r\n")
        if len(header) > MAX_HEADER:
            raise protocol_error("LSP header exceeds 8 KiB")
        fields = {}
        for line in header[:-4].decode("ascii").split("\r\n"):
            name, separator, value = line.partition(":")
            key = name.lower().strip()
            if not separator or key in fields:
                raise protocol_error("Invalid or duplicate LSP header")
            fields[key] = value.strip()
        length = fields.get("content-length", "")
        if not re.fullmatch(r"[0-9]{1,10}", length) or not 0 < int(length) <= MAX_FRAME:
            raise protocol_error("Missing or oversized LSP Content-Length")
        content_type = fields.get("content-type", "").lower()
        charset = re.search(r"charset\s*=\s*([^; ]+)", content_type)
        if charset and charset[1] not in {"utf-8", "utf8"}:
            raise protocol_error("Unsupported LSP content encoding")
        raw = await self.process.stdout.readexactly(int(length))
        value = json.loads(raw.decode("utf-8"), parse_constant=_invalid_json_constant)
        if not isinstance(value, dict) or value.get("jsonrpc") != "2.0":
            raise protocol_error("Invalid LSP JSON-RPC envelope")
        return value, len(header) + len(raw)

    async def _read_loop(self) -> None:
        received = 0
        try:
            for _ in range(MAX_MESSAGES):
                value, size = await self._read_frame()
                received += size
                if received > MAX_TRAFFIC:
                    raise protocol_error("Language server exceeded the per-operation traffic limit")
                if "method" in value:
                    if not isinstance(value["method"], str) or len(value["method"]) > 256:
                        raise protocol_error("Invalid LSP method")
                    if "id" in value:
                        await self._server_request(value)
                    elif value["method"] == "textDocument/publishDiagnostics":
                        params = value.get("params")
                        if (
                            isinstance(params, dict)
                            and params.get("uri") == self.document_uri
                            and params.get("version", 1) == 1
                        ):
                            if not isinstance(params.get("diagnostics"), list):
                                raise protocol_error("Invalid published diagnostics")
                            self.diagnostics = params
                            self.diagnostics_ready.set()
                    continue
                identifier = value.get("id")
                if type(identifier) is not int or identifier not in self.pending:
                    raise protocol_error("Unexpected LSP response ID")
                future = self.pending[identifier]
                if future.done():
                    continue
                if "result" in value and "error" in value:
                    raise protocol_error("LSP response has both result and error")
                if "error" in value:
                    error = value["error"]
                    code = error.get("code") if isinstance(error, dict) else None
                    future.set_exception(
                        GearFifthError(
                            "lsp_unsupported" if code == -32601 else "lsp_request_failed",
                            "Language server does not support this request"
                            if code == -32601
                            else "Language server rejected the request",
                            side_effect="possible",
                        )
                    )
                elif "result" in value:
                    future.set_result(value["result"])
                else:
                    raise protocol_error("LSP response has neither result nor error")
            raise protocol_error("Language server exceeded the per-operation message limit")
        except asyncio.CancelledError:
            raise
        except (
            OSError,
            ValueError,
            UnicodeError,
            RecursionError,
            asyncio.IncompleteReadError,
            asyncio.LimitOverrunError,
            GearFifthError,
        ) as error:
            self.error = (
                error
                if isinstance(error, GearFifthError)
                else protocol_error("Language server closed or sent an invalid frame")
            )
            for future in self.pending.values():
                if not future.done():
                    future.set_exception(self.error)
            self.diagnostics_ready.set()

    async def _server_request(self, value: dict) -> None:
        identifier = value["id"]
        if type(identifier) not in (str, int):
            raise protocol_error("Invalid server request ID")
        response = {"jsonrpc": "2.0", "id": identifier}
        if value["method"] == "workspace/applyEdit":
            response["result"] = {
                "applied": False,
                "failureReason": "Gear Fifth LSP does not apply server edits",
            }
        elif value["method"] == "workspace/workspaceFolders":
            response["result"] = [{"uri": self.workspace.as_uri(), "name": self.workspace.name}]
        else:
            response["error"] = {"code": -32601, "message": "Client method unavailable"}
        await self._send(response)

    async def close(self, *, graceful: bool = True) -> None:
        async with self.close_lock:
            if self.closing:
                return
            self.closing = True
            await self._close_process(graceful)

    async def _close_process(self, graceful: bool) -> None:
        process = self.process
        try:
            if process and self.initialized and graceful and self.error is None:
                try:
                    async with asyncio.timeout(0.75):
                        if self.open_document:
                            await self.notify(
                                "textDocument/didClose",
                                {"textDocument": {"uri": self.document_uri}},
                            )
                        await self.request("shutdown")
                        await self.notify("exit")
                        if process.stdin:
                            process.stdin.close()
                        await process.wait()
                except (OSError, GearFifthError, TimeoutError):
                    pass
        finally:
            if process:
                if process.stdin:
                    process.stdin.close()
                kill_group(process.pid)
                try:
                    await asyncio.wait_for(process.wait(), 0.75)
                except TimeoutError:
                    pass
                if process.returncode is not None:
                    # Only once the server is gone: a server still running may use it.
                    remove_command_folder(self.temporary)
            if self.marker is not None:
                if process:
                    await asyncio.to_thread(leftovers.stop, self.marker, process.pid, timeout=0.5)
                self.marker.close()
                self.marker = None
            if self.reader:
                self.reader.cancel()
                await asyncio.gather(self.reader, return_exceptions=True)
            for future in self.pending.values():
                if not future.done():
                    future.cancel()
            self.pending.clear()
            self.process = None
