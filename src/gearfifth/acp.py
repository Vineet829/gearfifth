"""Local ACP v1 editor adapter over the same backend as Gear Fifth's own clients."""

from __future__ import annotations

import argparse
import asyncio
import copy
import sys
from pathlib import Path

from gearfifth import platform_check  # noqa: F401 - stops on native Windows first

from . import __version__
from .acp_content import (
    MODES,
    EventAdapter,
    literal,
    markdown_text,
    prompt_text,
    stop_reason,
    text_content,
    text_update,
    tool_kind,
    tool_title,
)
from .crash import record_crash
from .modes import requested_mode
from .policy import approval_mode
from .protocol import GearFifthError
from .runtime import open_runtime
from .runtime_settings import resolve_open
from .server import JsonServer, approval_display, fields, stdio, string
from .tasks import wait_for_task

# What an editor offers as the approval modes: one command and one line each.
APPROVAL_COMMANDS = (
    ("ask", "Ask before every change or command"),
    ("auto", "Run on this computer, asking only before destructive actions"),
    ("sandbox", "Never ask; run commands in the OS sandbox, which can change only this folder"),
)

MAX_SESSIONS = 4


def check_mcp(requested, configured: dict) -> None:
    """A client can select trusted stdio destinations, not replace their authority."""
    if not isinstance(requested, list) or len(requested) > 32:
        raise GearFifthError("invalid_arguments", "mcpServers must be a list of at most 32 servers")
    names = set()
    for item in requested:
        if not isinstance(item, dict):
            raise GearFifthError("invalid_arguments", "Invalid MCP server")
        name = string(item, "name", maximum=128)
        allowed = configured.get(name)
        if (
            name in names
            or not allowed
            or item.get("type", "stdio") != "stdio"
            or set(item) - {"name", "command", "args", "env", "type", "_meta"}
            or not isinstance(item.get("command"), str)
            or not item["command"]
            or item.get("command") != allowed.get("command")
            or item.get("args", []) != allowed.get("args", [])
            or item.get("env", []) != []
        ):
            raise GearFifthError(
                "policy_denied",
                "ACP MCP servers must match Gear Fifth's user configuration; configure credentials in the backend environment",
            )
        names.add(name)


class AcpSession:
    def __init__(self, connection, resolved: dict, *, loading=False):
        self.connection = connection
        self.id = resolved.get("session_id")
        self.loading, self.ready, self.changing_mode = loading, False, False
        self.events = EventAdapter()
        # Open-time warnings and notices (prefix, text), sent after the open response.
        self.notices: list[tuple[str, str]] = []
        self.unknown: list[str] = []  # call IDs of unknown outcomes among those notices
        self.permissions: set[str] = set()
        self.backend = JsonServer(
            self.emit,
            home=connection.home,
            factory=connection.factory,
            resolver=lambda *args, **kwargs: resolved,
        )

    async def update(self, update: dict) -> None:
        if self.id is not None:
            await self.connection.emit(
                {
                    "jsonrpc": "2.0",
                    "method": "session/update",
                    "params": {"sessionId": self.id, "update": update},
                }
            )

    async def emit(self, packet: dict) -> None:
        if "approval" in packet:
            await self.permission(packet["approval"])
        elif "event" in packet:
            event = packet["event"]
            self.id = event.get("session", self.id)
            if not self.loading:
                for update in self.events.updates(event):
                    await self.update(update)

    async def permission(self, request: dict) -> None:
        """Ask the editor (ACP Tool Calls, "Requesting Permission") about one action.

        The title is one plain line (tool_title); the exact action, as the terminal
        shows it (server.approval_display), is literal text in the content, after
        the reason. A staged team worker's action has no call in this session, so a
        call is created for it first and ended with the answer.
        """
        action = request["action"]
        identifier = self.connection.next_permission()
        future = asyncio.get_running_loop().create_future()
        self.connection.permissions[identifier] = future
        self.permissions.add(identifier)
        call = action["call"]
        call_id = call["id"]
        runtime = self.backend.runtime
        own = runtime is not None and action.get("cwd") == str(runtime.workspace)
        if not own:
            call_id = f"permission-{identifier}"
        display = request.get("display") or approval_display(
            request, runtime.workspace if runtime else None
        )
        exact = "\n".join(
            [
                *([display["notice"]] if display.get("notice") else []),
                *display.get("overview", []),
                display.get("summary", ""),
            ]
        )
        reason = display.get("reason") or "Review this action"
        title = tool_title(
            call.get("name"), call.get("arguments"), runtime.workspace if runtime else None
        )
        answer = None
        try:
            if not own:
                await self.update(
                    {
                        "sessionUpdate": "tool_call",
                        "toolCallId": call_id,
                        "title": title,
                        "kind": tool_kind(call.get("name")),
                        "status": "pending",
                        "rawInput": action,
                    }
                )
            await self.connection.emit(
                {
                    "jsonrpc": "2.0",
                    "id": identifier,
                    "method": "session/request_permission",
                    "params": {
                        "sessionId": self.id,
                        "toolCall": {
                            "toolCallId": call_id,
                            "title": title,
                            "kind": tool_kind(call.get("name")),
                            "status": "pending",
                            "rawInput": action,
                            "content": [
                                # Gear Fifth's reason, one line each, escaped for Markdown.
                                *text_content("  \n".join(map(markdown_text, reason.split("\n")))),
                                *text_content(literal(exact, exact=True)),
                            ],
                        },
                        "options": [
                            {
                                # The answers' words in the terminal and the app;
                                # strict checks' second Yes says what it does.
                                "optionId": "allow-once",
                                "name": display.get("yes", "Yes"),
                                "kind": "allow_once",
                            },
                            {"optionId": "deny", "name": "No", "kind": "reject_once"},
                        ],
                    },
                }
            )
            response = await future
            outcome = response.get("outcome", {}) if isinstance(response, dict) else {}
            approved = (
                isinstance(outcome, dict)
                and outcome.get("outcome") == "selected"
                and outcome.get("optionId") == "allow-once"
            )
            answer = "approved" if approved else "declined"
            await self.backend.dispatch(
                "approve",
                {
                    "request_id": request["id"],
                    "response": {"decision": "approve" if approved else "deny", "scope": "once"},
                },
            )
        finally:
            self.permissions.discard(identifier)
            self.connection.permissions.pop(identifier, None)
            if not own:
                # The worker's own log holds the action's result; this call ends here.
                text = {
                    "approved": "Approved; the subagent runs it in its staged copy.",
                    "declined": "Not run: not approved.",
                }.get(answer, "Not run: the question was withdrawn.")
                try:
                    await self.update(
                        {
                            "sessionUpdate": "tool_call_update",
                            "toolCallId": call_id,
                            "status": "completed" if answer == "approved" else "failed",
                            "content": text_content(text),
                        }
                    )
                except Exception:
                    pass  # the editor went away

    async def replay(self) -> None:
        # Replay presentation only. No tools, approval requests or prompts are executed.
        for event in self.backend.runtime.session.events:
            for update in self.events.updates(event, replay=True):
                await self.update(update)

    async def cancel(self) -> None:
        await self.backend.dispatch("cancel", {})
        for identifier in tuple(self.permissions):
            future = self.connection.permissions.get(identifier)
            if future is not None and not future.done():
                future.set_result({"outcome": {"outcome": "cancelled"}})

    async def close(self) -> None:
        for identifier in tuple(self.permissions):
            future = self.connection.permissions.get(identifier)
            if future is not None and not future.done():
                future.set_result({"outcome": {"outcome": "cancelled"}})
        await self.backend.close()
        self.ready = False

    async def set_mode(self, mode: str) -> None:
        # ask selects Plan, which Ask mode is part of now; docs selects nothing, as /docs
        # alone turns docs mode on. One line says so.
        said: list[str] = []
        mode = requested_mode(mode, said)
        if mode is None:
            for line in said:
                await self.update(text_update(f"Gear Fifth: {markdown_text(line)}\n"))
            return
        if mode not in {item["id"] for item in MODES}:
            raise GearFifthError("invalid_arguments", "Unknown Gear Fifth mode")
        if self.changing_mode:
            raise GearFifthError("busy", "A mode change is already in progress")
        self.changing_mode = True
        try:
            operation = self.backend.operation
            if operation is not None:
                await self.cancel()
                try:
                    await wait_for_task(operation, 5)
                except TimeoutError:
                    raise GearFifthError(
                        "busy", "The active task has not stopped; retry the mode change"
                    ) from None
            await self.backend.dispatch("mode", {"mode": mode})
        finally:
            self.changing_mode = False
        for line in said:
            await self.update(text_update(f"Gear Fifth: {markdown_text(line)}\n"))

    async def prompt(self, blocks) -> dict:
        if not self.ready or self.changing_mode:
            raise GearFifthError("busy", "Session is opening or changing mode")
        text = prompt_text(blocks)
        local = (
            len(blocks) == 1
            and blocks[0].get("type") == "text"
            and text.startswith("/")
            and "\n" not in text
            and "\r" not in text
        )
        if local:
            result = await self.backend.dispatch("command", {"text": text})
            # The terminal's plain text, kept literal so the editor renders no markup.
            await self.update(text_update(literal(result["text"])))
            if not result["continue"]:
                await self.close()
                self.connection.sessions.pop(self.id, None)
            return {"stopReason": "end_turn"}
        report = await self.backend.dispatch("send", {"text": text})
        return {
            "stopReason": stop_reason(report),
            "_meta": {
                "gearfifth": {
                    "stop": report.get("stop"),
                    "modelCalls": report.get("model_calls"),
                    "usage": report.get("usage", {}),
                }
            },
        }


class AcpConnection:
    """One ACP v1 client connection, independent of how its packets are framed.

    ``emit(packet)`` is an async callable that writes one JSON-RPC packet to the
    client; it receives ``session/update`` notifications and
    ``session/request_permission`` requests. Feed requests to ``dispatch(method,
    params)``, which returns the ``result`` object or raises ``GearFifthError``.
    Pass client replies to permission requests to ``respond(packet)``. After a
    successful response has been written, await ``responded(method, params,
    result)`` so that updates which must follow it, such as open-time warnings,
    reach the client. ``acp_transport.serve`` does all of this for stdio.

    ``factory`` is called like ``open_runtime`` for each session; embedders pass
    one that adds extensions. ``resolver`` turns ``{"workspace", "session_id"}``
    into saved settings and defaults to the user's configuration under
    ``home``. A connection holds at most four sessions. Await ``close()`` when
    the client goes away; it closes every session and releases pending approvals.
    """

    def __init__(self, emit, *, home=None, factory=open_runtime, resolver=resolve_open):
        self.emit, self.home, self.factory, self.resolver = emit, home, factory, resolver
        self.initialized = self.closed = False
        self.sessions: dict[str, AcpSession] = {}
        self.opening: set[AcpSession] = set()
        self.resolving = 0
        self.permissions: dict[str, asyncio.Future] = {}
        self.permission_sequence = 0

    def next_permission(self) -> str:
        self.permission_sequence += 1
        return f"gearfifth-permission-{self.permission_sequence}"

    def respond(self, packet: dict) -> None:
        future = self.permissions.get(packet.get("id"))
        if future is not None and not future.done():
            future.set_result(packet.get("result", {}))

    async def create(self, params: dict, *, loading=False) -> dict:
        fields(
            params,
            {"cwd", "mcpServers", "sessionId", "_meta"},
            {"cwd", "mcpServers"} | ({"sessionId"} if loading else set()),
        )
        if not loading and "sessionId" in params:
            raise GearFifthError(
                "invalid_arguments", "New sessions cannot select a saved session ID"
            )
        if len(self.sessions) + len(self.opening) + self.resolving >= MAX_SESSIONS:
            raise GearFifthError(
                "busy", "Close a session before opening another; this connection allows four"
            )
        cwd = string(params, "cwd", maximum=8192)
        if not Path(cwd).is_absolute():
            raise GearFifthError("invalid_arguments", "ACP cwd must be an absolute workspace path")
        settings = {"workspace": cwd}
        if loading:
            settings["session_id"] = string(params, "sessionId", maximum=128)
        self.resolving += 1
        try:
            resolved = (
                await asyncio.to_thread(resolve_open, settings, home=self.home)
                if self.resolver is resolve_open
                else self.resolver(settings, home=self.home)
            )
        finally:
            self.resolving -= 1
        if self.closed:
            raise GearFifthError(
                "session_closed", "The connection closed while opening the session"
            )
        if Path(resolved["workspace"]).resolve() != Path(cwd).resolve():
            raise GearFifthError(
                "invalid_arguments", "Saved session belongs to a different workspace"
            )
        check_mcp(params["mcpServers"], resolved["config"].get("mcp_servers", {}))
        session = AcpSession(self, resolved, loading=loading)
        self.opening.add(session)
        try:
            status = await session.backend.dispatch("open", settings)
            session.id = status["session_id"]
            session.events.workspace = status.get("workspace")
            # (prefix, text): warnings, then lines that inform, which are not warnings.
            session.notices = [
                ("Gear Fifth warning: ", text)
                for text in status.get("warnings", [])
                if isinstance(text, str)
            ] + [
                ("Gear Fifth: ", text)
                for text in status.get("notices", [])
                if isinstance(text, str)
            ]
            # What the resume found, in the terminal's words (server.resume_notices);
            # reported as shown once sent.
            for notice in status.get("resume_notices", []):
                session.notices.append(("Gear Fifth warning: ", notice["text"]))
                if isinstance(notice.get("call_id"), str):
                    session.unknown.append(notice["call_id"])
            if loading:
                await session.replay()
            session.loading = False
            session.ready = True
            self.sessions[session.id] = session
            result = {
                "modes": {"currentModeId": status["mode"], "availableModes": copy.deepcopy(MODES)},
                # Ask, Auto or Sandbox next to the mode; on Auto and in Sandbox mode, the
                # notices say what that allows.
                "_meta": {
                    "gearfifth": {
                        "approval": approval_mode(
                            status.get("approval"), status.get("enforcement") or {}
                        )
                    }
                },
            }
            return result if loading else {"sessionId": session.id, **result}
        except BaseException:
            await session.close()
            raise
        finally:
            self.opening.discard(session)

    async def responded(self, method: str, params: dict, result: dict) -> None:
        """Show a new or loaded session's open-time warnings, such as a home-folder workspace.

        A client learns a new session's ID from the session/new response, so these
        updates are sent only after that response.
        """
        if method not in {"session/new", "session/load"}:
            return
        session = self.sessions.get(result.get("sessionId") or params.get("sessionId"))
        if session is None:
            return
        notices, session.notices = session.notices, []
        for prefix, text in notices:
            await session.update(text_update(f"{prefix}{markdown_text(text)}\n"))
        # The approval modes as commands the editor can offer, each with one line; a
        # prompt of /ask, /auto or /sandbox switches.
        await session.update(
            {
                "sessionUpdate": "available_commands_update",
                "availableCommands": [
                    {"name": name, "description": description}
                    for name, description in APPROVAL_COMMANDS
                ],
            }
        )
        unknown, session.unknown = session.unknown, []
        if unknown:
            # Shown to the editor now, so later resumes need not list them again.
            # If the session closed meanwhile they stay listed for the next resume.
            try:
                await session.backend.dispatch("acknowledge", {"uncertain": unknown})
            except GearFifthError:
                pass

    async def dispatch(self, method: str, params: dict) -> dict:
        if self.closed:
            raise GearFifthError("session_closed", "ACP connection is closed")
        if method == "initialize":
            fields(
                params,
                {"protocolVersion", "clientCapabilities", "clientInfo", "_meta"},
                {"protocolVersion"},
            )
            if (
                self.initialized
                or type(params["protocolVersion"]) is not int
                or not 0 <= params["protocolVersion"] <= 65535
            ):
                raise GearFifthError("invalid_arguments", "Invalid or repeated ACP initialization")
            self.initialized = True
            return {
                "protocolVersion": 1,
                "agentInfo": {"name": "gearfifth", "title": "Gear Fifth", "version": __version__},
                "agentCapabilities": {
                    "loadSession": True,
                    "promptCapabilities": {},
                    "mcpCapabilities": {},
                    "sessionCapabilities": {"close": {}},
                },
                "authMethods": [],
                "_meta": {"gearfifth": {"steer": True, "mcp": "preconfigured-stdio"}},
            }
        if not self.initialized:
            raise GearFifthError("invalid_arguments", "Initialize ACP before creating a session")
        if method in {"session/new", "session/load"}:
            return await self.create(params, loading=method == "session/load")
        supported = {
            "session/prompt",
            "session/cancel",
            "session/close",
            "session/set_mode",
            "_gearfifth/steer",
        }
        if method not in supported:
            raise GearFifthError("method_not_found", "Unsupported ACP method or capability")
        identifier = string(params, "sessionId", maximum=128)
        session = self.sessions.get(identifier)
        if session is None:
            raise GearFifthError("session_closed", "No open session with this ID")
        allowed = {"sessionId", "_meta"}
        if method == "session/prompt":
            fields(params, allowed | {"prompt"}, {"sessionId", "prompt"})
            return await session.prompt(params["prompt"])
        if method == "session/set_mode":
            fields(params, allowed | {"modeId"}, {"sessionId", "modeId"})
            await session.set_mode(string(params, "modeId", maximum=16))
            return {}
        if method == "_gearfifth/steer":
            # worker is subagent's name in Gear Fifth 0.3.0, still read.
            names = ("text", "subagent", "worker")
            fields(params, allowed | set(names), {"sessionId", "text"})
            return await session.backend.dispatch(
                "steer", {key: params[key] for key in names if key in params}
            )
        fields(params, allowed, {"sessionId"})
        if method == "session/cancel":
            await session.cancel()
        else:
            await session.close()
            self.sessions.pop(identifier, None)
        return {}

    async def close(self) -> None:
        self.closed = True
        await asyncio.gather(
            *(session.close() for session in set(self.sessions.values()) | self.opening),
            return_exceptions=True,
        )
        self.sessions.clear()
        self.opening.clear()


def main() -> None:
    from .acp_transport import serve

    parser = argparse.ArgumentParser(
        description="Gear Fifth local ACP v1 editor backend", allow_abbrev=False
    )
    parser.parse_args()
    try:
        asyncio.run(stdio(serve))
    except (GearFifthError, OSError) as error:
        print(f"gearfifth-acp: {error}", file=sys.stderr)
        raise SystemExit(1) from None
    except (KeyboardInterrupt, asyncio.CancelledError):
        pass
    except Exception as error:
        print(f"gearfifth-acp: {record_crash(error, 'gearfifth-acp')}", file=sys.stderr)
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
