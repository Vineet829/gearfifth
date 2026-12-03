"""Bounded JSON-RPC 2.0 stdio framing for the ACP v1 adapter."""

from __future__ import annotations

import asyncio
import json

from .acp import AcpConnection
from .acp_content import shown_text
from .protocol import GearFifthError
from .server import (
    MAX_PENDING,
    MAX_REQUEST,
    MAX_REQUEST_IDS,
    error_record,
    invalid_constant,
    packet_emitter,
)


def valid_id(value) -> bool:
    return (
        type(value) is int
        and abs(value) <= 2**53 - 1
        or isinstance(value, str)
        and len(value.encode()) <= 256
    )


def rpc_error(error: BaseException) -> dict:
    detail = error_record(error)
    code = {"invalid_arguments": -32602, "method_not_found": -32601, "internal": -32603}.get(
        detail["code"], -32000
    )
    # An editor shows the message; text from a model, a server or a path in it is
    # shown with its control and formatting characters as escapes.
    detail = {**detail, "message": shown_text(detail["message"])}
    return {"code": code, "message": detail["message"], "data": detail}


async def serve(reader: asyncio.StreamReader, writer, **options) -> None:
    """Serve one ACP v1 client over newline-delimited JSON-RPC 2.0 until it disconnects.

    ``reader`` and ``writer`` are asyncio streams, such as the stdio pipes that
    ``gearfifth.server.stdio`` opens. ``options`` go to :class:`AcpConnection`:
    ``home``, ``factory`` (called like ``open_runtime``; pass one that adds
    extensions) and ``resolver``. Each frame is at most 1 MiB. An oversized,
    malformed or duplicate-ID frame ends the connection, and every session is
    closed before this returns.
    """
    disconnected = asyncio.Event()
    emit = packet_emitter(writer, disconnected)
    connection = AcpConnection(emit, **options)
    pending: set[asyncio.Task] = set()
    identifiers = set()
    count = 0

    async def handle(packet):
        identifier = packet.get("id")
        try:
            try:
                result = await connection.dispatch(packet["method"], packet.get("params", {}))
                response = {"result": result}
            except (Exception, asyncio.CancelledError) as error:
                if (
                    isinstance(error, asyncio.CancelledError)
                    and packet["method"] == "session/prompt"
                ):
                    response = {"result": {"stopReason": "cancelled"}}
                else:
                    response = {"error": rpc_error(error)}
            if "id" in packet:
                try:
                    await emit({"jsonrpc": "2.0", "id": identifier, **response})
                    if "result" in response:
                        await connection.responded(
                            packet["method"], packet.get("params", {}), response["result"]
                        )
                except (Exception, asyncio.CancelledError):
                    disconnected.set()
        finally:
            identifiers.discard(identifier)

    reading = stopping = None
    try:
        while not disconnected.is_set():
            reading = asyncio.create_task(reader.readline())
            stopping = asyncio.create_task(disconnected.wait())
            done, _ = await asyncio.wait({reading, stopping}, return_when=asyncio.FIRST_COMPLETED)
            if stopping in done:
                break
            stopping.cancel()
            await asyncio.gather(stopping, return_exceptions=True)
            try:
                raw = reading.result()
                if not raw:
                    break
                if len(raw) > MAX_REQUEST or not raw.endswith(b"\n"):
                    raise ValueError("Oversized or incomplete frame")
                packet = json.loads(raw.decode("utf-8"), parse_constant=invalid_constant)
            except (ValueError, UnicodeError, RecursionError, GearFifthError):
                await emit(
                    {
                        "jsonrpc": "2.0",
                        "id": None,
                        "error": {"code": -32700, "message": "Invalid or oversized JSON frame"},
                    }
                )
                break
            try:
                if not isinstance(packet, dict) or packet.get("jsonrpc") != "2.0":
                    raise ValueError()
                if "id" in packet and not valid_id(packet["id"]):
                    raise ValueError()
                if "method" not in packet:
                    if "id" not in packet or set(packet) not in (
                        {"jsonrpc", "id", "result"},
                        {"jsonrpc", "id", "error"},
                    ):
                        raise ValueError()
                    connection.respond(packet)
                    continue
                if (
                    set(packet) - {"jsonrpc", "id", "method", "params"}
                    or not isinstance(packet["method"], str)
                    or not 0 < len(packet["method"]) <= 128
                    or not isinstance(packet.get("params", {}), dict)
                    or packet.get("id") in identifiers
                ):
                    raise ValueError()
            except (ValueError, TypeError, UnicodeError):
                await emit(
                    {
                        "jsonrpc": "2.0",
                        "id": None,
                        "error": {
                            "code": -32600,
                            "message": "Invalid ACP request or duplicate active ID",
                        },
                    }
                )
                break
            count += 1
            if count > MAX_REQUEST_IDS:
                if "id" in packet:
                    await emit(
                        {
                            "jsonrpc": "2.0",
                            "id": packet["id"],
                            "error": {
                                "code": -32000,
                                "message": "Connection request limit reached; reconnect",
                            },
                        }
                    )
                break
            if "id" not in packet:
                if packet["method"] == "session/cancel":
                    await handle(packet)
                continue
            if len(pending) >= MAX_PENDING:
                await emit(
                    {
                        "jsonrpc": "2.0",
                        "id": packet["id"],
                        "error": {"code": -32000, "message": "Too many pending requests"},
                    }
                )
                continue
            identifiers.add(packet["id"])
            task = asyncio.create_task(handle(packet))
            pending.add(task)
            task.add_done_callback(pending.discard)
    finally:
        for task in (reading, stopping):
            if task and not task.done():
                task.cancel()
        await asyncio.gather(
            *[task for task in (reading, stopping) if task], return_exceptions=True
        )
        await connection.close()
        await asyncio.gather(*pending, return_exceptions=True)
