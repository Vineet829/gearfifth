"""Put text on the clipboard from the terminal.

Two routes are used together, so that copying works on this computer and over
SSH: the terminal's own clipboard sequence (OSC 52), which reaches the clipboard
of the computer the terminal runs on, also inside tmux or screen; and the
system's clipboard program (pbcopy on macOS, wl-copy, xclip or xsel on Linux,
clip.exe under WSL), which needs nothing from the terminal. The clipboard is only
ever written, never read.
"""

from __future__ import annotations

import asyncio
import base64
import os
import platform
import re
import shutil
import subprocess
import sys

# At most this many characters are copied at once.
MAX_COPY = 1_000_000
# Terminals drop a clipboard sequence longer than this: 100,000 bytes, about
# 74,000 bytes of text, is the bound the common clipboard scripts keep to.
OSC52_LIMIT = 100_000
# GNU screen passes on at most 768 bytes of one sequence, so the text goes in parts.
SCREEN_PART = 76
# A clipboard program that takes longer than this is given up on.
PROGRAM_SECONDS = 3

# Terminal sequences: CSI (colors), OSC, and DCS-like strings, then any other ESC pair.
_SEQUENCES = re.compile(
    r"\x1b\[[0-?]*[ -/]*[@-~]"
    r"|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)?"
    r"|\x1b[PX^_][^\x1b]*(?:\x1b\\)?"
    r"|\x1b[ -~]?"
)
# Characters that change the order text is shown in.
_BIDI = set("؜‎‏‪‫‬‭‮⁦⁧⁨⁩")


def clean(text: str) -> str:
    """Text as it goes to the clipboard: no styling sequences and no control
    characters; newlines and tabs stay, and a carriage return is a newline."""
    text = _SEQUENCES.sub("", text).replace("\r\n", "\n").replace("\r", "\n")
    return "".join(
        char
        for char in text
        if char in "\n\t" or not (ord(char) < 32 or 127 <= ord(char) < 160 or char in _BIDI)
    )


def osc52(text: str, environ) -> str | None:
    """The sequence that asks the terminal to put ``text`` on its clipboard, or None
    when it would be longer than terminals take.

    Inside tmux the plain sequence is sent, which tmux takes when its set-clipboard
    option allows it, and again wrapped for tmux to pass on, which it does when
    allow-passthrough is on. Inside GNU screen it goes in parts screen passes on.
    """
    data = base64.b64encode(text.encode("utf-8")).decode("ascii")
    plain = f"\x1b]52;c;{data}\x07"
    if len(plain) > OSC52_LIMIT:
        return None
    if environ.get("TMUX") or environ.get("TERM", "").startswith("tmux"):
        return plain + "\x1bPtmux;" + plain.replace("\x1b", "\x1b\x1b") + "\x1b\\"
    if environ.get("STY"):
        parts = [data[start : start + SCREEN_PART] for start in range(0, len(data), SCREEN_PART)]
        return "\x1bP\x1b]52;c;" + "\x1b\\\x1bP".join(parts or [""]) + "\x07\x1b\\"
    return plain


def terminal_takes_it(environ) -> bool:
    """False for terminals known to ignore the clipboard sequence: Terminal on macOS
    and the terminals built on VTE, such as GNOME Terminal."""
    return environ.get("TERM_PROGRAM") != "Apple_Terminal" and not environ.get("VTE_VERSION")


def selection_key(environ) -> str:
    """The key that makes a drag the terminal's own selection while Gear Fifth has the mouse."""
    return {"iTerm.app": "Option", "Apple_Terminal": "Fn"}.get(environ.get("TERM_PROGRAM"), "Shift")


def programs(environ, system: str | None = None, release: str | None = None) -> list[list[str]]:
    """The clipboard programs to try here, in order.

    Over SSH a program would fill the clipboard of the remote computer, so none
    is used there unless a display is forwarded (DISPLAY is set).
    """
    system = sys.platform if system is None else system
    remote = any(environ.get(name) for name in ("SSH_CONNECTION", "SSH_CLIENT", "SSH_TTY"))
    if system == "darwin":
        return [] if remote else [["pbcopy"]]
    if system.startswith("win"):
        return [["clip.exe"]]
    release = platform.release() if release is None else release
    found = []
    if environ.get("WSL_DISTRO_NAME") or "microsoft" in release.lower():
        found.append(["clip.exe"])
    if environ.get("WAYLAND_DISPLAY"):
        found.append(["wl-copy"])
    if environ.get("DISPLAY"):
        found += [["xclip", "-selection", "clipboard"], ["xsel", "--clipboard", "--input"]]
    return found


def run_program(text: str, environ, run=subprocess.run) -> bool:
    """Give ``text`` to the first clipboard program here that takes it; False when none does."""
    for command in programs(environ):
        path = shutil.which(command[0], path=environ.get("PATH"))
        if path is None:
            continue
        # clip.exe reads UTF-16 when the text starts with a byte order mark.
        data = ("﻿" + text).encode("utf-16-le") if command[0] == "clip.exe" else text.encode()
        try:
            done = run(
                [path, *command[1:]],
                input=data,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=PROGRAM_SECONDS,
                check=False,
                start_new_session=True,
            )
        except (OSError, subprocess.SubprocessError):
            continue
        if done.returncode == 0:
            return True
    return False


async def copy_text(text: str, write, environ=None, *, require_exact=False) -> tuple[bool, str]:
    """Put ``text`` on the clipboard by every route that can work here.

    ``write`` sends a sequence to the terminal. Returns whether the text went, and
    one line that says so or what to do instead.
    """
    environ = os.environ if environ is None else environ
    cleaned = clean(text)
    if require_exact and cleaned != text:
        return (
            False,
            "Not copied: this patch contains control characters the clipboard would change",
        )
    text = cleaned
    if not text.strip():
        return False, "Nothing to copy"
    if len(text) > MAX_COPY:
        return False, f"Not copied: {len(text):,} characters is more than {MAX_COPY:,}"
    sequence = osc52(text, environ)
    if sequence is not None:
        write(sequence)
    # A terminal known to ignore the sequence does not count, over SSH too.
    sent = sequence is not None and terminal_takes_it(environ)
    if await asyncio.to_thread(run_program, text, environ) or sent:
        return True, f"Copied {len(text):,} character{'' if len(text) == 1 else 's'}"
    # Short enough for the footer of an 80-column terminal.
    reason = "too long for the terminal" if sequence is None else "no clipboard here"
    return False, f"Not copied: {reason}; hold {selection_key(environ)} and drag to select"
