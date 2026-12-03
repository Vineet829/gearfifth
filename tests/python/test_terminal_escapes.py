"""Escape sequences that no key sends never act as Escape or type text.

prompt_toolkit's key parser reads a sequence it does not know, such as an unknown
function key (ESC [ 99 ~), a focus report or a terminal's answer to a colour query,
as Escape followed by typed characters: Escape stops a running task, and the rest
lands in the draft. They are dropped before the parser, in the full screen and in the
plain terminal, as damaged mouse reports already are.
"""

import time

import pytest
from test_terminal_interactive import DRIVER, PtyClient

UNKNOWN = {
    "unknown function key": "\x1b[99~",
    "unknown modified key": "\x1b[1;5Z",
    "focus reports": "\x1b[I\x1b[O",
    "device attributes": "\x1b[?1;2c",
    "colour answer": "\x1b]11;rgb:0000/0000/0000\x07",
    "colour answer ended by ST": "\x1b]10;rgb:ffff/ffff/ffff\x1b\\",
    "DCS answer": "\x1bP1+r544e=787465726d\x1b\\",
}


@pytest.mark.parametrize("name", sorted(UNKNOWN))
def test_the_screen_filter_drops_a_sequence_no_key_sends(name):
    from gearfifth.terminal_screen import MouseReports

    fed = []

    class Parser:
        def feed(self, data):
            fed.append(data)

        def flush(self):
            pass

    reports = MouseReports(Parser())
    reports.feed("a" + UNKNOWN[name] + "b")
    assert "".join(fed) == "ab"
    # Keys and Alt combinations still pass whole.
    fed.clear()
    reports.feed("\x1b[1;5A\x1bx\x1b[Z")
    assert "".join(fed) == "\x1b[1;5A\x1bx\x1b[Z"


@pytest.mark.parametrize("plain", ["", "dumb"])
def test_unknown_sequences_during_a_task_neither_stop_it_nor_type(tmp_path, plain):
    client = PtyClient(tmp_path, plain, driver=DRIVER)
    try:
        client.until("plan › ")
        client.send("slow\r")
        client.until("STREAM_READY")
        for sequence in UNKNOWN.values():
            client.send(sequence)
            time.sleep(0.2)
        time.sleep(1)
        shown = client.output.decode(errors="replace")
        assert "Stopping" not in shown and "cancelled" not in shown, shown[-1500:]
        assert "rgb:" not in "\n".join(client.screen()), client.screen()
        assert "99~" not in "\n".join(client.screen())
        client.send("\x1b")  # a real Escape still stops it
        client.until("cancelled")
        client.send("/quit\r")
        client.until("Saved.")
        assert client.wait() == 0
    finally:
        client.close()
