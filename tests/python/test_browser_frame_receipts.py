"""Host-only PNG evidence remains bounded and scoped to saved browser results."""

import base64
import struct
import zlib

import pytest

from gearfifth.details import _browser_frames
from gearfifth.mcp import _omit_binary_content


def chunk(kind, value):
    return (
        struct.pack(">I", len(value)) + kind + value + struct.pack(">I", zlib.crc32(kind + value))
    )


def picture(compressed=None, header=None):
    header = header or struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", header)
        + chunk(b"IDAT", zlib.compress(b"\x00red") if compressed is None else compressed)
        + chunk(b"IEND", b"")
    )


@pytest.mark.parametrize(
    "encoded",
    [
        "not base64!",
        base64.b64encode(b"\x89PNG\r\n\x1a\n").decode(),
        base64.b64encode(picture()[:-14]).decode(),
        base64.b64encode(picture()[:-13] + b"!" + picture()[-12:]).decode(),
        base64.b64encode(picture(b"invalid zlib stream")).decode(),
        base64.b64encode(picture(zlib.compress(b"\x00" * 10000))).decode(),
        base64.b64encode(picture(header=struct.pack(">IIBBBBB", 0, 1, 8, 2, 0, 0, 0))).decode(),
        base64.b64encode(
            picture(header=struct.pack(">IIBBBBB", 8192, 8192, 8, 6, 0, 0, 0))
        ).decode(),
        "A" * 400000,
    ],
)
def test_malformed_image_retains_the_original_binary_omission(encoded):
    response = {"content": [{"type": "image", "mimeType": "image/png", "data": encoded}]}
    assert _omit_binary_content(response, browser=True) == []
    assert response["content"][0]["type"] == "text"
    assert "binary MCP content omitted" in response["content"][0]["text"]


def test_only_the_first_four_candidate_blocks_are_examined_and_no_binary_values_escape():
    data = base64.b64encode(picture()).decode()

    def body():
        return {
            "content": [
                {"type": "text", "text": "server says sha256 " + "a" * 64},
                {"type": "image", "mimeType": "image/png", "data": "invalid!"},
                *[{"type": "image", "mimeType": "image/png", "data": data} for _ in range(5)],
                {"type": "resource", "resource": {"uri": "a:media", "blob": data}},
            ]
        }

    result = body()
    receipts = _omit_binary_content(result, browser=True)
    assert [r["block"] for r in receipts] == [3, 4, 5]
    assert all(r["sha256"] != "a" * 64 for r in receipts)
    assert data not in str(result)
    assert _omit_binary_content(body(), browser=False) == []


@pytest.mark.parametrize(
    "value",
    [
        None,
        [{"block": True, "sha256": "a" * 64}],
        [{"block": 1, "sha256": "a" * 63}],
        [{"block": 2, "sha256": "a" * 64}, {"block": 2, "sha256": "b" * 64}],
        [{"block": x, "sha256": "a" * 64} for x in range(1, 6)],
    ],
)
def test_invalid_historical_receipts_are_ignored(value):
    assert _browser_frames(value) == []
