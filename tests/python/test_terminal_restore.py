"""The full screen reaches the terminal whole, and leaving it always puts the terminal back.

Under ``PYTHONUNBUFFERED=1`` (as these tests and many containers run Python), standard
output writes through unbuffered, and a write that a signal cuts short loses its rest:
prompt_toolkit would then believe that the cursor is shown while the terminal never
received the bytes that show it. The screen writes through a stream that always writes
every byte, and leaving the screen switches its modes off and shows the cursor whatever
the last frame was.
"""

import json
import os
import re
import signal
import time

from test_terminal_interactive import DRIVER, NORMAL, SCREEN_MODES, PtyClient, terminal_state

# Every frame prompt_toolkit hands to the terminal, logged before it is written.
FRAMES = r"""
import json
from prompt_toolkit.output import vt100 as _vt100
_write_frame = _vt100.flush_stdout
def _logged(stdout, data):
    with open("frames.jsonl", "a") as log:
        log.write(json.dumps(data) + "\n")
    _write_frame(stdout, data)
_vt100.flush_stdout = _logged
"""


def missing_frames(client):
    """The frames that did not reach the terminal whole and in order.

    The terminal turns each newline into a carriage return and a newline, and macOS
    repeats that carriage return when its output queue fills at a newline, so runs
    of carriage returns count as one.
    """
    received = re.sub(rb"\r+", b"\r", bytes(client.output))
    position, missing = 0, []
    log = client.project / "frames.jsonl"
    for number, line in enumerate(log.read_text().splitlines()):
        frame = re.sub(rb"\r+", b"\r", json.loads(line).encode().replace(b"\n", b"\r\n"))
        found = received.find(frame, position)
        if found < 0:
            missing.append((number, len(frame)))
        else:
            position = found + len(frame)
    return missing


def test_a_frame_that_a_signal_cuts_short_still_reaches_the_terminal_whole(tmp_path):
    client = PtyClient(tmp_path, driver=FRAMES + DRIVER)
    try:
        client.until("plan › ")
        before = len(client.output)
        # While nothing reads the terminal, a large frame fills its queue and Gear Fifth
        # waits in the write; a signal then ends that write after part of the frame.
        client.resize(220, 60)
        client.process.send_signal(signal.SIGWINCH)
        time.sleep(1.0)
        client.process.send_signal(signal.SIGWINCH)
        time.sleep(0.5)
        client.resize(100)
        client.process.send_signal(signal.SIGWINCH)
        client.until("/ commands", before)
        time.sleep(0.5)
        client.send("/quit\r")
        client.until("Saved. Continue with:")
        assert client.wait(timeout=10) == 0
        assert missing_frames(client) == []
        ended = terminal_state(bytes(client.output))
        assert all(ended[mode] == b"l" for mode in SCREEN_MODES), ended
        assert all(ended.get(mode, b"h") == b"h" for mode in NORMAL), ended
    finally:
        client.close()


LOST_SHOW = """
from prompt_toolkit.output import vt100 as _vt100
_show = _vt100.Vt100_Output.show_cursor
def _show_lost(self):
    # As when the bytes that show the cursor were lost: the output believes it is shown.
    self._cursor_visible = True
_vt100.Vt100_Output.show_cursor = _show_lost
"""


def test_leaving_the_screen_shows_the_cursor_even_when_the_screen_believes_it_shown(tmp_path):
    client = PtyClient(tmp_path, driver=LOST_SHOW + DRIVER)
    try:
        client.until("plan › ")
        client.send("/quit\r")
        client.until("Saved. Continue with:")
        assert client.wait(timeout=10) == 0
        output = bytes(client.output)
        ended = terminal_state(output)
        assert ended.get(b"25") == b"h", ended
        assert all(ended[mode] == b"l" for mode in SCREEN_MODES), ended
        # All of it before the line that says how to continue.
        assert output.rindex(b"\x1b[?25h") < output.rindex(b"Saved. Continue with:")
    finally:
        client.close()


def test_unbuffered_standard_output_writes_every_byte_of_a_short_write(tmp_path):
    """WholeWrites writes the rest of a write that the system cut short."""
    import subprocess
    import sys

    script = r"""
import os, sys
import gearfifth.terminal as terminal
real = os.write
os.write = lambda fd, data: real(fd, bytes(data)[:700])  # every write cut short
terminal.whole_write_streams()
sys.stdout.write("x" * 5000 + "END")
sys.stdout.flush()
"""
    result = subprocess.run(
        [sys.executable, "-u", "-c", script],
        capture_output=True,
        env={**os.environ, "PYTHONUNBUFFERED": "1"},
        timeout=30,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout == b"x" * 5000 + b"END"
