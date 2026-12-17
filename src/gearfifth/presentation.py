"""Safe terminal text and human task reports, independent of agent execution."""

from __future__ import annotations

import asyncio
import json
import os
import re
import sys
import time
import unicodedata
from contextlib import asynccontextmanager
from pathlib import Path
from typing import TextIO
from urllib.parse import urlsplit

from prompt_toolkit.utils import get_cwidth

from .approval_review import ReviewPage, action_overview, display_path
from .execution import environment, passed_variables, withheld_count
from .model_roles import selected_model
from .modes import MODES
from .policy import MODE_NAMES, approval_mode
from .terminal_style import (
    Edge,
    EdgeRow,
    Shape,
    align_right,
    color_enabled,
    conversation_columns,
    fit_text,
    loading_frames,
    shortcut_hints,
    styled,
    terminal_columns,
    took,
    user_band,
    wrap_fragments,
)

# A reply's text without Markdown layout (NO_COLOR): its rows line up after the
# bullet that starts the reply block.
REPLY_PROSE = Shape(lead=(("", "    "),))
REPLY_BULLET = "● "

_SGR = re.compile(r"\x1b\[[0-9;:]{0,32}m")
# Gear Fifth's approval question ends in "allow? [". Where nothing else marks the
# real question (see Presenter.escapes_copies), text from the model or a command
# shows that as "allow? \[", so it never reads as the question, even where a long
# line wraps. Text counts by what it reads as (_reads_as), so look-alike letters,
# spaces and marks count too, and so does a copy that arrives in pieces (see
# Presenter._send).
_LOOKALIKES = {
    "a": "\u0430\u0410\u0251\u03b1\u0391\u237a\u1d00\u13aa\ua4ee\u15c5",
    "l": (
        "I1|\u01c0\u04c0\u04cf\u0399\u0406\u2223\uffe8\u2502\u2758\u16c1\u2d4f"
        "\ua4f2\u13de\u14aa\ua4e1\u029f"
    ),
    "o": (
        "0\u043e\u041e\u03bf\u039f\u0585\u0555\u1d0f\u2c9f\u2c9e\u0966\u09e6"
        "\u0a66\u0ae6\u0b66\u0be6\u0c66\u0ce6\u0d66\u0e50\u0ed0\u1040\u101d\u12d0"
        "\u2d54\ua4f3"
    ),
    "w": "\u051d\u051c\u0461\u0460\u03c9\u026f\u0561\u1d21\u13b3\u13d4\ua4ea\uab83",
    "?": "\u0294\u0241\u0242\u02c0\u097d\u13ae\ua6eb",
    "[": "\u2045\u23a1\u298b\u298d\u298f\u27e6\u301a\u2772\u3014",
}
_READS_AS = {char: ascii for ascii, chars in _LOOKALIKES.items() for char in chars}
# Characters that show nothing and that sanitize leaves as they are: combining and
# variation selectors, and the Hangul fillers. (sanitize escapes format characters
# such as zero-width spaces, so those show.)
_INVISIBLE = re.compile(
    "[\u034f\u115f\u1160\u17b4\u17b5\u180b-\u180d\u180f\u3164\ufe00-\ufe0f\uffa0"
    "\U000e0100-\U000e01ef]"
)
# "?" and the characters NFKC folds to it, and its look-alikes.
_QUESTION_MARKS = re.compile("[?\ufe16\ufe56\uff1f" + _LOOKALIKES["?"] + "]")
WAITING = "Waiting for the model"
PREPARING = "Preparing workspace"
# After this long without a reply, the activity line says the wait continues.
SLOW_REPLY_SECONDS = 30


_REVIEW_EXPLAINED = "  Escaped JSON, wrapped for display; every field is included across pages."
_REVIEW_ENDED = "  End of exact action. r starts again."
_REVIEW_CONTINUES = "  More details remain. d shows the next page; r starts again."

# Shown when a task's conversation is summarized between tool rounds to fit the window.
MID_TASK_SUMMARY = (
    "Summarized the conversation so far to fit the model's context window; the task goes on."
)
# Shown when the model's tool call could not be read; the message itself is for the model.
UNREAD_CALL = (
    "Gear Fifth could not read the model's tool call; it told the model what was wrong "
    "and asked again."
)


def _question_parts(request: dict, interactive: bool, reviewing: bool) -> list[tuple[str, str]]:
    """The approval question, as (role, text) parts."""
    if request.get("confirm"):
        # Strict checks' second question: only y does it, in the words of its Yes.
        other = "any other key" if interactive else "anything else"
        does = confirm_answer(request).removeprefix("Yes, ")
        return [
            ("warning", f"  {does}? [y yes / {other} no]"),
            ("muted", " · Esc stop" if interactive else ""),
        ]
    # The answers in the words of the full-screen box and the app: yes, yes for this
    # session, no. A grant's scope (such as web_fetch's whole site) is stated above.
    options = (
        "y yes / s yes, for this session / n no"
        if "session" in request.get("scopes", ["once"])
        else "y yes / n no"
    )
    return [
        ("warning", f"  allow? [{options}]"),
        ("muted", " · d next · r first" if reviewing else " · d details"),
        ("muted", " · Esc stop" if interactive else ""),
    ]


# The three answers of an approval question, in the same words in the full-screen
# terminal and the app, chosen there with y, s and n.
SESSION_ANSWER = "Yes, for this session"
# The line of an action's summary that states what s allows for a grant.
SESSION_SCOPE = "s allows "


def session_answer(summary: str) -> str:
    """The words of the answer that allows an action for the rest of the session: a
    grant, whose summary has a line "s allows WHAT until exit.", names WHAT."""
    scope = next((line for line in summary.split("\n") if line.startswith(SESSION_SCOPE)), None)
    if scope is None:
        return SESSION_ANSWER
    what = scope[len(SESSION_SCOPE) :].rstrip(".").removesuffix(" until exit")
    return f"Yes, allow {what} for this session"


def confirm_answer(request: dict) -> str:
    """The Yes of strict checks' second question, fitted to what it asks, in the
    terminal, the app and the editors alike: a command is run, a file is changed or
    created; anything else goes ahead."""
    action = request.get("action") if isinstance(request.get("action"), dict) else {}
    call = action.get("call") if isinstance(action.get("call"), dict) else {}
    name = str(call.get("name") or "")
    targets = action.get("targets") if isinstance(action.get("targets"), list) else []
    if name in {"shell", "background", "tdd_change_check"} or name.startswith("hook:"):
        return "Yes, run it"
    if name in {"write", "edit"} and targets and isinstance(targets[0], dict):
        return "Yes, create it" if targets[0].get("access") == "create" else "Yes, change it"
    return "Yes, go ahead"


def sanitize(text: str, *, exact: bool = False) -> str:
    if not exact:
        text = _SGR.sub("", str(text)).replace("\r", "\n")
    result = []
    for char in str(text):
        value = ord(char)
        if char in "\n\t":
            result.append(char)
        elif value < 32 or 127 <= value < 160:
            result.append(f"\\x{value:02x}")
        elif unicodedata.category(char) == "Cf":
            result.append(f"\\u{{{value:x}}}")
        else:
            result.append(char)
    return "".join(result)


def _reads_as(char: str) -> str:
    """What one character reads as, next to "allow? [": lowercase ASCII.

    Compatibility forms fold by NFKC (fullwidth and mathematical letters, "？",
    "［"), look-alikes from other alphabets map to the letter they look like, every
    blank reads as a space, and a character that shows nothing reads as "". Any
    other character reads as itself, lowercased, so letters of other alphabets
    that do not look like Latin ones never match.
    """
    read = _READS_AS.get(char)
    if read is not None:
        return read
    if char.isascii():
        return " " if char == "\t" else char.lower()
    if _INVISIBLE.match(char):
        return ""
    if char.isspace() or char == "\u2800":
        return " "
    return "".join(
        _READS_AS.get(part) or part.lower() for part in unicodedata.normalize("NFKC", char)
    )


def _question_copies(text: str) -> list[int]:
    """The index of each "[" in text that, with what comes before it, reads as "allow? [".

    That is "allow" ("vv" for "w"), "?", up to 16 spaces and "[", in any case and
    with invisible characters anywhere between them. Each character is read once
    backwards and once forwards at most, so the time stays linear in the text.
    """
    found = []
    for mark in _QUESTION_MARKS.finditer(text):
        reading, index = "", mark.start()
        while index > 0 and reading not in ("allow", "allovv"):
            index -= 1
            reading = _reads_as(text[index]) + reading
            if not ("allow".endswith(reading) or "allovv".endswith(reading)):
                break
        if reading not in ("allow", "allovv"):
            continue
        spaces = 0
        for index in range(mark.end(), len(text)):
            read = _reads_as(text[index])
            if read == " " and spaces < 16:
                spaces += 1
            elif read:
                if read == "[":
                    found.append(index)
                break
    return found


def _escape_question_copies(text: str, before: str = "") -> str:
    """Text with a backslash before each "[" that reads as part of "allow? [".

    ``before`` is what was shown just before the text, so a copy that starts there
    counts too.
    """
    parts, last = [], 0
    for index in _question_copies(before + text):
        index -= len(before)
        if index >= 0:
            parts += [text[last:index], "\\"]
            last = index
    return "".join(parts) + text[last:] if parts else text


def _shown_tail(text: str) -> str:
    """The last characters of text that show: as many as a copy has before its "["."""
    kept, index = [], len(text)
    while index > 0 and len(kept) < 23:
        index -= 1
        if _reads_as(text[index]):
            kept.append(text[index])
    return "".join(reversed(kept))


def compact_number(value: int | None) -> str:
    if value is None:
        return "unknown"
    if value >= 1_000_000:
        return f"{value / 1_000_000:.1f}".rstrip("0").rstrip(".") + "M"
    if value >= 1000:
        return f"{value / 1000:.1f}".rstrip("0").rstrip(".") + "k"
    return str(value)


def token_words(tokens: int, window: int | None = None) -> str:
    """The context in plain words, the same in the terminal and the app: "3.4k of 1M
    tokens", or "3.4k tokens" when the model's window is not known."""
    if window:
        return f"{compact_number(tokens)} of {compact_number(window)} tokens"
    return f"{compact_number(tokens)} tokens"


def context_label(
    report: dict, *, meter: bool = False, new_session: bool = False
) -> tuple[str, str]:
    """Show the last reported context, never an invented count for a new draft.

    A new session has sent nothing yet. Otherwise a missing count means the size is
    unknown, not zero: a resumed session and a stopped task have context that no
    report measured.
    """
    tokens, window = report.get("context_tokens"), report.get("context_window")
    if tokens is None:
        return ("context: none yet" if new_session else "context: unknown"), "muted"
    label = token_words(tokens, window)
    role = "muted"
    if window:
        ratio = max(0, min(1, tokens / window))
        role = "warning" if ratio >= 0.8 else "muted"
        if meter:
            used = round(ratio * 8)
            label = "▰" * used + "▱" * (8 - used) + " " + label
    return label, role


def home_location(path: Path) -> str:
    """The folder as `~` or `~/…` when it is the home folder or inside it."""
    home = Path.home()
    for folder, base in ((path, home), (path.resolve(), home.resolve())):
        try:
            relative = folder.relative_to(base)
        except ValueError:
            continue
        return "~" if relative == Path(".") else "~/" + str(relative)
    return str(path)


# The header shows at most this many cells of the folder, its end kept, so the
# model stays in view; /status shows the whole path.
HEADER_FOLDER = 40
# The fewest cells of the folder the first line keeps beside the /help hint.
WELCOME_FOLDER = 20


def header_parts(columns: int, location: str, model: str, connection: str):
    """The session's one header line for ``columns``: the mark, the folder and the
    model, then where the model runs while there is room. The folder keeps its end
    and the model its start when they must be shortened."""
    width = max(1, columns - 4)
    parts = [("", "  "), ("accent", "⚙  "), ("muted", "Gear Fifth")]
    location = fit_text(location, HEADER_FOLDER, keep_end=True)
    rest = [text for text in (location, model, connection) if text]
    # The connection goes first, then the folder and the model are shortened.
    if 13 + sum(3 + get_cwidth(text) for text in rest) > width and connection in rest:
        rest.remove(connection)
    room = width - 13 - 3 * len(rest)
    if room <= 0 or not rest:
        return parts
    sizes = [get_cwidth(text) for text in rest]
    while sum(sizes) > room and max(sizes) > 8:
        sizes[sizes.index(max(sizes))] -= 1
    for text, size in zip(rest, sizes, strict=True):
        text = fit_text(text, size, keep_end=text == location)
        if sum(get_cwidth(part[1]) for part in parts) + 3 + get_cwidth(text) > columns - 2:
            break
        parts += [("rule", " · "), ("muted", text)]
    return parts


def permission_row(config: dict, hints: bool, columns: int | None = None):
    """The first screen's second line: what may run without a question and where, and
    the commands that say more while they fit on the line (``columns``)."""
    approval, boundary = permission_labels(config)
    parts = [("muted", "  " + approval), ("rule", " · "), ("muted", boundary)]
    keys = [("/help", "commands"), ("/status", "details")] if hints else []
    while keys:
        more = [("rule", " · "), *shortcut_hints(keys)]
        if columns is None or sum(get_cwidth(t) for _, t in parts + more) <= columns - 2:
            return parts + more
        keys = keys[:-1]
    return parts


def welcome_parts(columns: int, location: str, hints: bool):
    """The session's one dim first line for ``columns``: the mark and the name, the
    folder and, for a session with commands (``hints``), how to list them. A long
    folder is shortened, keeping its end; a window too narrow to show the hint beside
    WELCOME_FOLDER cells of the folder leaves the hint out."""
    width = max(1, columns - 4)
    parts = [("", "  "), ("accent", "⚙ "), ("muted", "Gear Fifth")]
    hint = [("rule", " · "), ("muted", "/help for commands")] if hints else []
    room = width - 12 - 3 - sum(get_cwidth(text) for _, text in hint)
    if hint and room < min(WELCOME_FOLDER, get_cwidth(location)):
        hint, room = [], width - 12 - 3
    if room >= 8 and location:
        parts += [("rule", " · "), ("muted", fit_text(location, room, keep_end=True))]
    return parts + hint


def show_welcome(
    output: Presenter,
    config: dict,
    session_id: str,
    effort: str | None,
    *,
    hints: bool = True,
    intro: bool = True,
):
    """The session header. ``hints`` names the session commands; a one-shot run has none.

    The screen opens with one dim line, and nothing around it: the mark and the name,
    the folder and how to list the commands. The model and Ask or Auto are in the
    status line under the message box; /status says the rest. ``intro`` (a new
    session rather than a resumed one) changes nothing on the screen.
    """
    # The header names the workspace once; later notices show paths relative to it.
    output.workspace = Path(config["workspace"])
    if not output.decorated:
        show_status(output, config, session_id, effort)
        return
    location = home_location(Path(config["workspace"]))
    # Metadata stays on one line; path/model controls cannot imitate UI labels.
    location = sanitize(location, exact=True).replace("\n", "\\n").replace("\t", "\\t")
    output.write()
    output.fitted_row(lambda columns: welcome_parts(columns, location, hints))
    output.write()


STOP_LABELS = {
    "completed": "done",
    "cancelled": "cancelled",
    "turn_limit": "stopped: turn limit",
    "time_limit": "stopped: time limit",
    "spend_limit": "stopped: spending limit",
    "output_limit": "stopped: answer cut off",
    "refused": "stopped: model refused",
    "declined": "stopped: you declined 3 actions",
    "repeated_failure": "stopped: same failure repeated",
    "provider_error": "stopped: model error",
    "error": "stopped: error",
}


def summary(report: dict, *, context: bool = True) -> str:
    """The task's outcome in one line; ``context`` adds its token count."""
    parts = [STOP_LABELS.get(report.get("stop"), str(report.get("stop", "done")))]
    # The files Gear Fifth's own edits changed; what a command changed is not in it.
    changed = report.get("changed_files", [])
    if changed:
        parts.append(f"{len(changed)} file{'s' if len(changed) != 1 else ''} edited")
    commands = report.get("commands", [])
    if commands:
        last = commands[-1]
        if last.get("exit_code") is not None:
            parts.append(f"last command exit {last['exit_code']}")
        elif last.get("status") != "success":
            parts.append("last command did not finish")
        # A background start has no exit status yet; /jobs follows it.
    tokens = report.get("context_tokens")
    if context and tokens is not None:
        parts.append(token_words(tokens, report.get("context_window")))
    return "  " + " · ".join(parts)


def task_report(report: dict, workspace: Path | None = None) -> str:
    """The last task's results; paths inside `workspace` are shown relative to it."""
    lines = ["Task completed." if report.get("stop") == "completed" else summary(report).strip()]
    if report.get("review"):
        lines[0] = "Review finished." if report.get("stop") == "completed" else lines[0]
        lines.append(
            "Findings are model-reported; the review did not run checks or verify correctness."
        )
        reads = [display_path(file, workspace) for file in report.get("reviewed_files", [])]
        lines.append("Recorded source reads: " + (", ".join(reads) or "none"))
        if report.get("reviewed_files_truncated"):
            lines.append("Additional source reads are in the session log.")
    files = [display_path(file, workspace) for file in report.get("changed_files", [])]
    lines.append("Changed files: " + (", ".join(files) if files else "none"))
    commands = report.get("commands", [])
    if commands:
        lines.append("Commands run:")
        for command in commands:
            code = command.get("exit_code")
            # A background start's summary begins with its notice; the command follows.
            shown = next(
                (
                    line
                    for line in str(command.get("summary", "")).split("\n")
                    if line.startswith("Run: ")
                ),
                str(command.get("summary", "")).split("\n")[0],
            )
            outcome = (
                f"exit {code}"
                if code is not None
                else "started in the background"
                if command.get("status") == "success"
                else "did not finish"
            )
            lines.append(f"  {shown} — {outcome}")
    else:
        lines.append("Commands run: none. No checks were run.")
    usage = report.get("usage") or {}
    lines.append(f"Model calls: {report.get('model_calls', 'unknown')}")
    lines.append(
        f"Usage: input {compact_number(usage.get('input_tokens'))}; output {compact_number(usage.get('output_tokens'))}"
    )
    if usage.get("coverage", {}).get("incomplete_attempts", 0):
        missing = usage["coverage"]["incomplete_attempts"]
        lines.append(
            f"Usage incomplete: {missing} attempt(s); displayed counts are partial, missing usage is unknown."
        )
    if report.get("embedding"):
        from .core.docs import embedding_line

        # Docs mode's requests to the embedding model on this computer, counted apart.
        lines.append(embedding_line(report["embedding"]))
    for item in report.get("unresolved", []):
        lines.append(f"Unresolved: {item}")
    return sanitize("\n".join(lines))


# What a docs session cannot do, in the header and in /status.
DOCS_ACCESS = "Documents only: no file changes, commands or network"


def permission_labels(config: dict) -> tuple[str, str]:
    """The session header's approval and isolation, as short labels."""
    mode = approval_mode(config["approval"], config["enforcement"])
    approval = {
        "ask": "Ask before every change or command",
        "auto": "Auto: asks about destructive or unknown actions",
        "sandbox": "Sandbox: runs without asking",
    }[mode]
    if config.get("strict") and mode != "sandbox":
        approval += " · strict"
    isolation = config["enforcement"]
    boundary = (
        "Commands on this machine (no sandbox)"
        if isolation["kind"] == "host"
        else f"OS sandbox: {sandbox_place(isolation)} · network "
        + ("on" if isolation["network"] else "off")
    )
    return approval, boundary


def sandbox_place(isolation: dict) -> str:
    """Where commands in the OS sandbox may write, in words."""
    return "read-only" if isolation.get("fs") == "read_only" else "writes only in this folder"


# What Auto runs without a question, and its one real risk.
AUTO_LINE = (
    "Auto: runs on this computer without asking, except before what cannot be undone, "
    "changes outside this folder or to protected files, and what reaches other computers. "
    "It also asks about unrecognized commands. Builds and tests can run project code "
    "with your permissions."
)


def sandbox_line(isolation: dict) -> str:
    """What Sandbox runs without a question, in the sandbox it uses. What the sandbox
    keeps off (MCP tools not in trusted_tools, the browser) is in /status."""
    if isolation["fs"] == "read_only":
        place, effect = "a read-only", "Files in this folder cannot be changed"
    elif isolation.get("backend") == "bubblewrap":
        # bubblewrap lets commands change existing files in place, not create or remove them.
        place, effect = (
            "the folder's",
            "Commands can change existing files in this folder, but not create, rename or "
            "delete them",
        )
    else:
        place, effect = "the folder's", "This includes deleting files in this folder"
    network = "on" if isolation.get("network") else "off, so no web pages"
    return (
        f"Sandbox: runs without asking inside {place} sandbox, with the network "
        f"{network}. {effect}; protected files and .git stay closed."
    )


def approval_line(switch: dict) -> str:
    """The one line that explains a switch of permissions: Ask, Auto or Sandbox.

    ``switch`` is what Agent.set_approval returns. The Auto and Sandbox lines name
    exactly what runs without a question, including what that can do to the folder.
    """
    isolation = switch["enforcement"]
    mode = approval_mode(switch["approval"], isolation)
    if mode == "auto":
        return AUTO_LINE
    if mode == "sandbox":
        return sandbox_line(isolation)
    line = "Ask: asks before every change or command."
    if switch["previous"]["enforcement"].get("kind") == "os":
        line += " Commands run on this computer again, without the sandbox."
    return line


def sandbox_refusal(reason: str, mode: str = "ask") -> str:
    """The line that says why Sandbox was refused; the session stays as it was."""
    reason = " ".join(sanitize(reason, exact=True).split("\n")[0].split())[:200].rstrip(". ")
    # Executor.probe names the backend and quotes what the sandbox printed.
    failed = re.fullmatch(r"(?:seatbelt|bubblewrap) self-check failed:? ?(.*)", reason)
    if failed:
        reason = "the sandbox failed its self-check" + (
            f" ({failed.group(1)})" if failed.group(1) else ""
        )
    return f"Sandbox is not available: {reason}. Still on {MODE_NAMES.get(mode, 'Ask')}."


def connection_label(config: dict) -> str:
    """The provider, with the configured endpoint's host and port; never a credential."""
    provider = config["model"]["provider"]
    try:
        endpoint = urlsplit(config["model"].get("endpoint") or "")
        host, port = endpoint.hostname, endpoint.port
    except ValueError:
        return provider
    if not host:
        return provider
    host = f"[{host}]" if ":" in host else host
    return f"{provider} at {host}" + (f":{port}" if port else "")


def window_line(status: dict) -> str:
    """The /status line for the context window: its size and where it comes from.

    ``status`` is an adapter's ``window_status()``: the window in use, the value
    declared in the configuration, what Gear Fifth asked the server for, and what
    the server reports. Unknown stays unknown.
    """
    window, runtime = status.get("window"), status.get("runtime")
    server = {
        "ollama": "Ollama",
        "llamacpp": "llama.cpp server",
        "lmstudio": "LM Studio",
        "vllm": "vLLM",
        "sglang": "SGLang",
    }.get(runtime, "the server")
    if not window:
        if runtime and not status.get("read"):
            return f"context window: not read yet; Gear Fifth asks {server} before the first task"
        if status.get("router_unloaded"):
            return (
                f"context window: not known yet; {server} in router mode reports a model's "
                "window once it has loaded it, and Gear Fifth reads it when the first reply "
                "starts"
            )
        return (
            "context window: unknown; Gear Fifth summarizes only after the server says the "
            "conversation is too long (set context_window to summarize in time)"
        )
    line = f"context window: {window:,} tokens"
    requested, reported = status.get("requested"), status.get("reported")
    if status.get("declared") == window:
        line += " (context_window in your configuration)"
    if requested is not None:
        line += f" · Gear Fifth asked {server} for {requested:,}"
        line += (
            f", and {server} reports {reported:,}"
            if reported
            else f"; {server} reports the window it loaded after the first reply"
        )
        memory = status.get("memory")
        if memory and memory[0] < memory[1]:
            line += f" · {memory[0] * 100 // memory[1]}% in GPU memory, so replies are slower"
    elif reported and status.get("declared") != window:
        line += f", as {server} reports"
    if window < 16_000:
        line += " · below 16,000, so the conversation is summarized often"
    return line


def show_status(
    output: Presenter,
    config: dict,
    session_id: str,
    effort: str | None,
    *,
    window: dict | None = None,
):
    selected = selected_model(config)
    effort = selected.get("effort") or effort
    output.note(f"Gear Fifth · session {session_id}", role="accent")
    output.note(f"folder {config['workspace']}")
    output.note(
        f"{selected['provider']}/{selected['model']} · {config['mode']} mode"
        + (f" · effort {effort}" if effort else "")
    )
    if window is not None:
        output.note(window_line(window))
    if config.get("api_key_env") or config["model"].get("endpoint"):
        key = config.get("api_key_env")
        # The runtime names the service whose saved key it sends instead of a variable.
        saved = config.get("saved_key_for")
        source = f" · saved key for {saved}" if saved else f" · key from {key}" if key else ""
        output.note(f"provider: {connection_label(config)}{source}")
    if config.get("model_roles"):
        output.note("Model roles configured; /model lists each role and its model.")
    access = MODES[config["mode"]].access
    if config["mode"] == "docs":
        # Approvals, Auto, the sandbox and the commands' environment do not apply here.
        output.note(access)
        output.note(DOCS_ACCESS)
        output.note(limits_line(config["limits"]))
        return
    mode = approval_mode(config["approval"], config["enforcement"])
    # The answers as the question shows them (terminal_approval and the app).
    approval = {
        "always": "Ask, asks before every change or command, every time",
        "remember": "Ask, asks before every change or command; “Yes, for this session” (s) "
        "allows the same action until exit",
        "auto": "Auto, asks about destructive or unknown actions",
    }[config["approval"]]
    if mode == "sandbox":
        approval = "Sandbox, runs without asking"
    # Strict checks ask twice before what cannot be undone: one word while they are on.
    strict = config.get("strict") and mode != "sandbox"
    output.note(f"{access} · permissions: {approval}" + (" · strict" if strict else ""))
    output.note(
        "Shift-Tab switches between Ask and Auto; /ask, /auto or /sandbox chooses one",
        role="muted",
    )
    isolation = config["enforcement"]
    output.note(
        "commands run on this machine, not sandboxed"
        if isolation["kind"] == "host"
        else f"OS sandbox: {sandbox_place(isolation)} · network "
        + ("on" if isolation["network"] else "off, so no web pages")
    )
    if isolation["kind"] != "host":
        output.note("the browser is off in the sandbox; MCP calls run only for trusted_tools")
    passed = passed_variables(config)
    output.note(
        f"commands receive {len(environment(passed))} environment variables; "
        f"{withheld_count(passed)} withheld ([shell] pass_env adds names)"
    )
    output.note(limits_line(config["limits"]))


def limits_line(limits: dict) -> str:
    return (
        f"{limits['max_turns']} model calls/task · {limits['max_task_duration_ms'] / 1000:g}s/task"
    )


def one_line(text: str) -> str:
    """Escape tabs so a tool's own text cannot imitate a separate label."""
    return text.replace("\t", "\\t")


_HUNK = re.compile(r"@@ -\d+(?:,(\d+))? \+\d+(?:,(\d+))? @@")


def hunk_counts(diff: str) -> tuple[int, int] | None:
    """Lines added and removed by complete unified-diff hunks, or None.

    Each hunk header states how many old and new lines follow, so the count walks
    exactly those lines: a changed line that itself begins with "---" or "+++" is
    counted like any other.
    """
    lines = diff.split("\n")
    if lines.pop() != "":
        return None
    added = removed = index = 0
    while index < len(lines):
        match = _HUNK.fullmatch(lines[index])
        if match is None:
            return None
        old, new = (1 if value is None else int(value) for value in match.groups())
        index += 1
        while old or new:
            line = lines[index] if index < len(lines) else ""
            if line.startswith(" ") and old and new:
                old, new = old - 1, new - 1
            elif line.startswith("-") and old:
                old, removed = old - 1, removed + 1
            elif line.startswith("+") and new:
                new, added = new - 1, added + 1
            else:
                return None
            index += 1
            if index < len(lines) and lines[index] == "\\ No newline at end of file":
                index += 1
    return added, removed


def change_preview(prefix: str, action: str) -> tuple[str, str] | None:
    """The file name and "(+N −M)" of a write or edit summary, or None when unclear.

    The summary is the prefix and the file name, then a unified diff whose two header
    lines repeat the name, so a name that contains a newline is still found whole.
    Only one reading may fit; a name built to fit two gets no counts.
    """
    rest = action[len(prefix) :]
    shortened = rest.rpartition("\n")[2].startswith("[preview shortened")
    if "\n--- " not in rest and not shortened and rest.endswith("\n"):
        return rest[:-1], " (+0 −0)"
    readings = []
    start = rest.find("\n--- ")
    while start >= 0:
        name = rest[:start]
        header = f"\n--- {name}\n+++ {name}\n"
        if rest.startswith(header, start):
            counts = None if shortened else hunk_counts(rest[start + len(header) :])
            if shortened or counts is not None:
                readings.append((name, counts))
        start = rest.find("\n--- ", start + 1)
    if shortened and not readings:
        # The preview was cut inside its header, after a very long name.
        end = rest.find("\n--- ")
        return rest[: end if end >= 0 else rest.rfind("\n")], " (large change)"
    if len(readings) != 1:
        return None
    name, counts = readings[0]
    return name, " (large change)" if counts is None else f" (+{counts[0]} −{counts[1]})"


# A tool line keeps at most this many characters of its action, for later widths.
PREVIEW_CHARACTERS = 4096


def action_preview(tool: str, action: str, width: int) -> str:
    """One line for a tool step, at most `width` cells.

    An edit shows its file and how many lines it adds and removes; a long path keeps
    its file name, and a newline in a name is shown as \\n. Every other action shows
    its first line, with … when more follows. The full action stays in the session,
    where /details shows it.
    """
    return fit_preview(preview_parts(tool, action), width)


def preview_parts(tool: str, action: str) -> tuple[str, str | None, str]:
    """What a tool step's line shows at every width: its text; the suffix that stays,
    or None when the text is cut plainly; and the prefix after which a cut keeps the
    end, or "". The text holds at most PREVIEW_CHARACTERS of the side a cut keeps."""
    lines = action.split("\n")
    head, suffix = one_line(lines[0]), ""
    prefix = tool.title() + " "
    change = (
        change_preview(prefix, action)
        if tool in {"write", "edit"} and len(lines) > 1 and action.startswith(prefix)
        else None
    )
    if change is not None:
        head, suffix = prefix + one_line(change[0].replace("\n", "\\n")), change[1]
    elif tool == "read":
        # A read's summary is only its file name.
        head = one_line(action.replace("\n", "\\n"))
    elif tool in {"write", "edit"} and len(lines) > 1:
        # Not a summary this line can read: show all of it, escaped, as far as it fits.
        return one_line(action.replace("\n", "\\n"))[:PREVIEW_CHARACTERS], None, ""
    elif tool == "background":
        command = next((index for index, line in enumerate(lines) if line.startswith("Run: ")), 0)
        head = "Run in background: " + one_line(lines[command].removeprefix("Run: "))
        suffix = (" …" if command + 1 < len(lines) else "") + " · stop with /jobs"
    elif any(line.strip() for line in lines[1:]):
        suffix = " …"
    if tool in {"read", "write", "edit"} and head.startswith(prefix):
        return prefix + head[len(prefix) :][-PREVIEW_CHARACTERS:], suffix, prefix
    return head[:PREVIEW_CHARACTERS], suffix, ""


def fit_preview(parts: tuple[str, str | None, str], width: int) -> str:
    """A tool step's line from its preview_parts, at most `width` cells."""
    head, suffix, prefix = parts
    if suffix is None:
        return fit_text(head, width)
    room = max(1, width - get_cwidth(suffix))
    if prefix and room > len(prefix):
        return prefix + fit_text(head[len(prefix) :], room - len(prefix), keep_end=True) + suffix
    return fit_text(head, room) + suffix


def call_label(call: dict, workspace: Path | None) -> str:
    """Name a requested tool call by its action, before Gear Fifth has prepared it."""
    name = str(call.get("name") or "tool")
    arguments = call.get("arguments") if isinstance(call.get("arguments"), dict) else {}
    command, path = arguments.get("command"), arguments.get("path")
    if name in {"shell", "background"} and isinstance(command, str) and command:
        return "Run: " + command.split("\n")[0]
    if isinstance(path, str) and path:
        return f"{name.title()} {display_path(path, workspace)}"
    return name


def _quoted(text: str, width: int = 40) -> str:
    return "“" + fit_text(one_line(text.replace("\n", " ")), width) + "”"


def _names(steps: list[dict]) -> list[str]:
    """The files or folders the steps name, in order, each once."""
    names = []
    for step in steps:
        name = step["target"]
        if name and name not in names:
            names.append(name)
    return names


def _phrase(tool: str, steps: list[dict], alone: bool = False) -> str:
    """What the steps of one kind did, in a few words; ``alone`` when no other kind
    shares the line, so a command or an address may use all of it."""
    count = len(steps)
    room = 10_000 if alone else 48
    names = _names(steps)
    first = steps[0]
    if tool == "read":
        return "read " + ", ".join(names) if len(names) <= 2 else f"read {len(names)} files"
    if tool == "grep":
        if count == 1 and first["pattern"]:
            return "searched for " + _quoted(first["pattern"])
        return "searched 1 time" if count == 1 else f"searched {count} times"
    if tool == "glob":
        if count == 1 and first["pattern"]:
            return "looked for " + _quoted(first["pattern"])
        return f"looked for files {count} times"
    if tool in {"list", "map"}:
        verb = "listed" if tool == "list" else "mapped"
        return f"{verb} " + ", ".join(names) if len(names) <= 2 else f"{verb} {len(names)} folders"
    if tool in {"edit", "write"}:
        verb = "edited" if tool == "edit" else "wrote"
        if count == 1:
            return f"{verb} {names[0] if names else 'a file'}{first['counts']}"
        return f"{verb} " + ", ".join(names) if len(names) <= 2 else f"{verb} {len(names)} files"
    if tool == "shell":
        return "ran " + fit_text(first["head"], room) if count == 1 else f"ran {count} commands"
    if tool == "background":
        shown = fit_text(first["head"], room - 8) if count == 1 else f"{count} commands"
        return f"started in background: {shown}"
    if tool == "web_fetch":
        if count == 1:
            return "fetched " + fit_text(first["target"], room + 12)
        return f"fetched {count} pages"
    if tool == "docs":
        if count == 1 and first["head"].startswith("Search documents: "):
            return "searched the documents for " + _quoted(first["head"][18:])
        return first["head"] if count == 1 else f"searched the documents {count} times"
    if count == 1:
        return first["head"]
    return f"{first['head']} and {count - 1} more"


# Steps that only look: consecutive ones show as one "Explored" step.
EXPLORE_TOOLS = {"read", "grep", "glob", "list", "map"}
# A step's words (its verb and what follows its subject) are step_words.WORDS, one
# table for the conversation, the Activity panel and the app.
BULLET = "●"
RESULT = "⎿  "
# A step's result row of what the sandbox refused, in the warning colour.
NOTE_ROLE = "sandbox-note"
# A step's result row that stands for its change, drawn at the step's width.
CHANGE_ROLE = "change"
# The line a shortened preview of a change ends with (tools: the edit's summary).
SHORTENED = "[preview shortened"


def _opened_end(file, lines: int) -> int:
    """Where a change's first ``lines`` lines of code end in its rows."""
    count = 0
    for index, row in enumerate(file.rows):
        if row.kind in {"context", "added", "removed"}:
            count += 1
            if count == lines:
                return index + 1
    return len(file.rows)


def change_view(file, width: int | None, color: bool, *, typing: bool):
    """A bounded change for a transcript with no interactive fold control."""
    from .terminal_diff import code_rows, draw

    end = _opened_end(file, StepGroup.OUTPUT_LINES)
    hidden = file.total - code_rows(file, 0, end)
    tail = " (/details changes shows all)" if typing else ""
    hint = f"… +{_count(hidden, 'line')}{tail}" if hidden > 0 else ""
    if not hint and file.shortened:
        hint = "… the rest of the change" + (": /details changes shows it" if typing else "")
    return draw(file, width, color, end=end, more=hint)


def edit_counts(tool: str, action: str) -> tuple[int, int, bool]:
    """The lines an edit's summary adds and removes, and whether it counted them whole
    (its preview was not shortened)."""
    from .app.diffs import parse_diff

    files = parse_diff(action) if tool in {"edit", "write"} else []
    if len(files) != 1:
        return 0, 0, False
    shortened = any(row.text.startswith(SHORTENED) for row in files[0].rows)
    return files[0].added, files[0].removed, not shortened


def asked_change(action: dict, summary: str):
    """The change an approval asks about, a write or an edit, read for drawing as the
    full-screen box draws it, every row; None for any other action, shown as it is."""
    from .terminal_diff import read_change

    call = action.get("call") or {}
    if call.get("name") not in {"edit", "write"} or not action.get("targets"):
        return None
    files = read_change(summary, limit=1_000_000)
    return files[0] if len(files) == 1 and files[0].rows else None


def edited_counts(text: str, added: int, removed: int, whole: bool) -> str:
    """A task's outcome line with the lines its edits added and removed after "N files
    edited", as the terminal's end line and the app's facts both say it; unchanged when
    an edit's preview was shortened (``whole`` is False) or nothing was counted."""
    edited = re.search(r"\b\d+ files? edited\b", text)
    if edited is None or not whole or not (added or removed):
        return text
    return text[: edited.end()] + f" +{added} −{removed}" + text[edited.end() :]


def commands_note(commands: int, *, git: bool = False) -> str:
    """What a list of the files Gear Fifth edited leaves out: what its commands changed.
    "" when no command ran. With Git, the app's Working tree shows every change Git sees."""
    if not commands:
        return ""
    they = "it" if commands == 1 else "they"
    text = f"{_count(commands, 'command')} ran too; what {they} changed is not listed here"
    return text + (", but Working tree below shows every change Git sees." if git else ".")


def change_rows(data: dict, width: int | None = None, color: bool = False) -> list[str]:
    """/details changes as lines of text: the files Gear Fifth edited and their counts,
    as the app's Changes panel says them ("3 files edited +15 −5"), then each file's
    diff with its header row, drawn as the steps and the approval box draw it, or one
    line on why it is not shown; then what the list leaves out. No recorded hashes."""
    from .terminal_diff import ansi, colors, counts, draw, read_change

    files = [row for row in data.get("files") or [] if isinstance(row, dict)]
    if not files:
        return ["No file changed in this session yet."]
    theme = colors()
    read, added, removed = [], 0, 0
    for row in files:
        diff = sanitize(str(row.get("diff") or ""), exact=True)
        parsed = read_change(diff, limit=1_000_000)
        item = parsed[0] if parsed else None
        if item is not None:
            item.path = sanitize(one_line(str(row.get("path") or item.path)), exact=True)
            item.new_file = item.new_file or row.get("before", "") is None
            item.deleted = item.deleted or row.get("current", "") is None
            added, removed = added + item.added, removed + item.removed
        read.append((row, item))

    def line(*parts) -> str:
        if not color:
            return "".join(text for _, text in parts)
        return ansi(
            [
                ((theme[role] if role else None, None, bold, False), text)
                for (role, bold), text in parts
            ]
        )

    total = data.get("total_files") if type(data.get("total_files")) is int else len(files)
    title = [((None, None, color, False), f"{_count(total, 'file')} edited ")]
    title += counts(added, removed, color)
    lines = [ansi(title) if color else "".join(text for _, text in title)]
    if total > len(files):
        lines.append(line((("dim", False), f"The {len(files)} changed last are listed.")))
    for row, item in read:
        lines.append("")  # each file apart, as the app's cards are
        path = sanitize(one_line(str(row.get("path") or "?")), exact=True)
        state = row.get("state")
        message = sanitize(one_line(str(row.get("message") or "")), exact=True)
        name = (("ink", True), path)
        if state == "unavailable":
            lines.append(line(name, (("dim", False), f"  could not be read: {message}")))
            continue
        if state == "restored":
            lines.append(line(name, (("dim", False), "  put back as it was, by /undo")))
            continue
        if item is None:
            large = row.get("truncated") or "too many lines" in message
            why = f"too large to show here: {message}" if large else message or "nothing to show"
            lines.append(line(name, (("dim", False), "  " + why)))
            continue
        lines += draw(item, width, color, header=True)[:1]
        if message:
            lines.append(line((("removed", False), message)))
        lines += draw(item, width, color)
        if row.get("truncated"):
            lines.append(
                line((("dim", False), "… the rest of this change is too large to show here"))
            )
    commands = data.get("commands") if type(data.get("commands")) is int else 0
    if commands:
        lines += ["", line((("dim", False), commands_note(commands)))]
    return lines


def sandbox_lines(result: dict) -> list[str]:
    """What the sandbox refused a failed command and what to do, a line each, as the
    command's result keeps it apart from its output (tools: sandbox_note)."""
    note = result.get("sandbox_note")
    if not isinstance(note, str):
        return []
    return [sanitize(line, exact=True) for line in note.split("\n") if line.strip()]


def _count(value: int, word: str) -> str:
    return f"{value} {word}{'' if value == 1 else 's'}"


class StepGroup:
    """One step of a task on the full-screen view, on its own line as it happens: a
    bullet, the action's name and its main argument, and one dim result line under
    it; a run of steps that only look (EXPLORE_TOOLS) shows as one "Explored" step
    with a line each. Ctrl-O shows each step's output, as far as it is kept.

    A step is a dict made by ``step``; its failure, its refusal and its output are
    kept with it, so the view can be laid out again for each width and state.
    """

    # The first lines of a command's output shown while folded, and after Ctrl-O.
    FOLDED_LINES = 3
    OUTPUT_LINES = 20
    OUTPUT_CHARACTERS = 8192

    def __init__(self, opened: bool = False):
        self.steps: list[dict] = []
        self.line = None
        self.opened = opened
        # The last row is clickable only when this layout draws a fold control.
        self.disclosure = False

    @staticmethod
    def step(tool: str, action: str, arguments: dict | None, workspace: Path | None) -> dict:
        arguments = arguments if isinstance(arguments, dict) else {}
        from .step_words import SUBAGENT_TOOL, subagent_name

        lines = action.split("\n")
        head = one_line(lines[0])
        target = ""
        prefix = tool.title() + " "
        if tool in {"read", "edit", "write", "list", "glob", "grep", "map"} and head.startswith(
            prefix
        ):
            target = head[len(prefix) :]
        if tool in {"shell", "background"}:
            command = next((line for line in lines if line.startswith("Run: ")), lines[0])
            head = one_line(command.removeprefix("Run: "))
        if tool == "web_fetch" and head.startswith("Fetch "):
            target = head[6:]
        counts = ""
        if tool in {"edit", "write"} and len(lines) > 1:
            change = change_preview(prefix, action)
            if change is not None:
                target, counts = one_line(change[0].replace("\n", "\\n")), change[1]
        pattern = arguments.get("pattern") if isinstance(arguments.get("pattern"), str) else ""
        files = []
        if counts:
            from .terminal_diff import read_change

            # Read once, with its code coloured, for every width and state it is drawn at.
            files = read_change(action, limit=None)
        return {
            "tool": tool,
            "head": head,
            "target": target,
            "counts": counts,
            # An edit's change (terminal_diff.ChangeFile), drawn under its step.
            "file": files[0] if len(files) == 1 and files[0].rows else None,
            # Whether the approval question just above showed this change already.
            "change_shown": False,
            "pattern": sanitize(pattern, exact=True),
            # A subagent step names what it was asked to do.
            "subagent": (
                sanitize(subagent_name(arguments), exact=True) if tool == SUBAGENT_TOOL else ""
            ),
            "parts": preview_parts(tool, action),
            "done": False,
            "failed": None,
            "rejected": None,
            "output": "",
            "newlines": 0,
            "open_end": False,
            "exit_code": None,
            # What the sandbox refused, when a command failed in it (sandbox_lines).
            "note": [],
        }

    @property
    def explores(self) -> bool:
        """Whether every step only looks, so a next one that only looks joins them."""
        return all(
            step["tool"] in EXPLORE_TOOLS and step["rejected"] is None for step in self.steps
        )

    def add(self, step: dict) -> dict:
        self.steps.append(step)
        return step

    def output(self, step: dict, chunk: str) -> None:
        """Keep the first characters of a step's output, and count all of its lines."""
        if not chunk:
            return
        room = self.OUTPUT_CHARACTERS - len(step["output"])
        if room > 0:
            step["output"] += chunk[:room]
        step["newlines"] += chunk.count("\n")
        step["open_end"] = not chunk.endswith("\n")

    @staticmethod
    def lines(step: dict) -> int:
        """How many lines the step's output has."""
        return step["newlines"] + step["open_end"]

    @staticmethod
    def running(step: dict) -> bool:
        return not step["done"] and step["rejected"] is None

    @staticmethod
    def words(step: dict) -> tuple[str, str, str]:
        """The step's sentence in the words of the Activity panel and the app
        (step_words): (verb, subject, the words after it), such as ("Read",
        "notes.md", ""), "Running" while it runs, "Did not run" when it did not."""
        from .step_words import WORDS, quoted, step_words

        tool, head, target = step["tool"], step["head"], step["target"]
        if tool == "grep" and step["pattern"]:
            subject = quoted(step["pattern"]) + (
                f" in {target}" if target and target not in {".", "./"} else ""
            )
        elif tool == "glob" and step["pattern"]:
            subject = quoted(step["pattern"])
        elif tool == "list" and (target or head).strip() in {"", ".", "./"}:
            subject = "the folder"
        elif tool == "docs" and head.startswith("Search documents: "):
            subject = quoted(head[18:])
        elif tool == "task":
            subject = step["subagent"]
        elif tool in {"map", "output", "jobs"}:
            subject = ""
        else:
            subject = target or head
        if step["rejected"] is not None:
            return "Did not run", subject or tool.replace("_", " "), ""
        if tool not in WORDS:
            # A tool without words of its own names its action as it prepared it.
            title = tool.title() + " "
            return (head[len(title) :] if head.startswith(title) else head) or tool, "", ""
        return step_words(tool, subject, running=StepGroup.running(step))

    @staticmethod
    def sentence(step: dict) -> str:
        verb, subject, rest = StepGroup.words(step)
        return " ".join(part for part in (verb, subject) if part) + rest

    def summary(self) -> tuple[str, str]:
        """What the steps did, in a few words, and how many failed or did not run."""
        if len(self.steps) == 1 or not self.explores:
            text = self.sentence(self.steps[0])
        else:
            text = "Explored " + _count(len(self.steps), "step")
        failed = sum(step["failed"] is not None for step in self.steps)
        skipped = sum(step["rejected"] is not None for step in self.steps)
        tail = f" · {failed} failed" if failed else ""
        tail += f" · {skipped} not run" if skipped else ""
        return text, tail

    def _bullet(self, color: bool) -> str:
        """Dim while a step runs, green when all are done, red when one failed."""
        if any(step["failed"] is not None for step in self.steps):
            role = "error"
        elif any(step["rejected"] is not None for step in self.steps):
            role = "muted"
        elif all(step["done"] for step in self.steps):
            role = "success"
        else:
            role = "muted"
        return styled(BULLET, role, color)

    def _header(self, step: dict | None, width: int, color: bool) -> str:
        running = step is not None and not step["done"] and step["rejected"] is None
        if step is None:
            return styled("Explored", "label", color)
        file = step["file"] if step["tool"] in {"edit", "write"} else None
        if file is not None and step["rejected"] is None and step["failed"] is None:
            # The app's step row: "Edited src/parser.py +1 −1", "Editing …" while it runs.
            from .terminal_diff import step_title

            if running:
                verb = "Editing" if step["tool"] == "edit" else "Writing"
                return styled(fit_text(f"{verb} {file.path}", width, keep_end=True), "muted", color)
            return step_title("Edited" if step["tool"] == "edit" else "Wrote", file, width, color)
        # "Read src/parser.py", "Ran pytest -q", "Running pytest -q": the panel's words.
        verb, subject, rest = self.words(step)
        if not subject:
            return styled(fit_text(verb, width), "muted" if running else "label", color)
        room = max(1, width - get_cwidth(verb) - 1 - get_cwidth(rest))
        keep_end = step["tool"] in {"read", "edit", "write", "list", "map"}
        shown = fit_text(subject, room, keep_end=keep_end) + rest
        if running or step["rejected"] is not None:
            return styled(f"{verb} {shown}", "muted", color)
        return styled(verb, "label", color) + f" {shown}"

    def _result(self, step: dict, opened: bool) -> list[tuple[str, str]]:
        """The step's result rows, as (role, text): its outcome, then its output."""
        if step["rejected"] is not None:
            return [("muted", step["rejected"])]
        rows: list[tuple[str, str]] = []
        tool, count = step["tool"], self.lines(step)
        output = step["output"].expandtabs(4).rstrip("\n")
        shown = output.split("\n") if output else []
        if tool == "background":
            # What the tool returns is the job's record, for the model: the step says it
            # in one line.
            if step["done"] and step["failed"] is None:
                rows.append(("muted", "Running in the background · stop with /jobs"))
        elif tool == "shell":
            limit = self.OUTPUT_LINES if opened else self.FOLDED_LINES
            rows += [("", line) for line in shown[:limit]]
            hidden = count - min(len(shown), limit)
            if hidden > 0:
                rows.append(
                    (
                        "muted",
                        f"… +{_count(hidden, 'line')}"
                        + (" (/details shows all)" if opened else " (Ctrl + letter O to expand)"),
                    )
                )
            if step["done"] and step["failed"] is None and not shown:
                code = step["exit_code"]
                rows.append(("muted", "No output" if code is None else f"exit {code} · no output"))
        elif step["done"] and tool in {"edit", "write"} and step["file"] is not None:
            # An approval already showed its preview. Opening the step can revisit it.
            if step["failed"] is None and (opened or not step["change_shown"]):
                rows.append((CHANGE_ROLE, ""))
        elif step["done"] and tool in {"edit", "write"} and step["counts"]:
            rows.append(("muted", step["counts"].strip(" ()")))
        elif step["done"] and step["failed"] is None:
            rows.append(("muted", _count(count, "line") if count else "No output"))
            if opened and shown:
                rows += [("", line) for line in shown[: self.OUTPUT_LINES]]
                if count > self.OUTPUT_LINES:
                    rows.append(
                        (
                            "muted",
                            f"… +{_count(count - self.OUTPUT_LINES, 'line')} (/details shows all)",
                        )
                    )
        if step["failed"] is not None:
            text, role = step["failed"]
            rows.append(("error" if role == "muted" else role, text))
        # Wrapped, not shortened, by layout: every word of what to do stays in view.
        rows += [(NOTE_ROLE, line) for line in step["note"]]
        return rows

    def layout(self, columns: int, opened: bool, color: bool) -> str:
        """The step's rows for ``columns``: its header line, then its result lines;
        ``opened`` (Ctrl-O) shows each step's output as far as it is kept."""
        width = max(1, columns - 6)
        explored = len(self.steps) > 1 and self.explores
        rows = [
            "  "
            + self._bullet(color)
            + " "
            + self._header(None if explored else self.steps[0], width, color)
        ]
        lead = "    " + styled(RESULT, "muted", color)
        rest = "       "
        room = max(1, columns - 9)
        if explored:
            results = []
            for step in self.steps:
                line = fit_text(self.sentence(step), room)
                results.append(("muted", line))
                if step["failed"] is not None:
                    results.append(("error", step["failed"][0]))
                elif opened:
                    results += self._result(step, True)[1:]
        else:
            results = self._result(self.steps[0], opened)
        shown = []
        disclosure = ""
        for role, text in results:
            if role == NOTE_ROLE:
                wrapped = wrap_fragments([("", text)], room, hang=0)
                shown += [("warning", "".join(part[1] for part in row)) for row in wrapped]
            elif role == CHANGE_ROLE:
                from .terminal_diff import draw, preview

                file = self.steps[0]["file"]
                start, end, more = preview(file)
                if opened:
                    start, end = 0, len(file.rows)
                hint = ""
                if file.shortened and (opened or not more):
                    hint = "… /details changes shows the rest"
                rows += [
                    "    " + line
                    for line in draw(
                        file, max(20, columns - 6), color, start=start, end=end, more=hint
                    )
                ]
                if more:
                    disclosure = "Fold diff" if opened else f"Show {_count(more, 'more line')}"
            else:
                shown.append((role, fit_text(text, room)))
        for number, (role, text) in enumerate(shown):
            rows.append(
                (lead if number == 0 else rest) + (styled(text, role, color) if role else text)
            )
        self.disclosure = bool(disclosure)
        if disclosure:
            # The action comes first so even a narrow split shows what a click does.
            hint = " · click or Ctrl + letter O"
            if len(disclosure + hint) > width:
                hint = " · click" if len(disclosure) + 8 <= width else ""
            rows.append(
                "    "
                + styled(fit_text(disclosure, width), "accent", color)
                + styled(hint, "muted", color)
            )
        return "\n".join(rows)


def approval_answer(response: dict, action: str, *, grant: bool = False) -> str:
    """Record the answer to an approval question below it, in the words the question
    offered: Yes, Yes for this session (also for a grant, whose scope the question
    stated) or No. A question no one answered says why the action did not run."""
    decision = response.get("decision")
    if decision == "approve":
        return f"→ {SESSION_ANSWER}" if response.get("scope") == "session" else "→ Yes"
    if response.get("note") == "User declined":
        return "→ No"
    note = str(response.get("note") or "").rstrip(".")
    return "→ not run" + (f" ({note[:1].lower() + note[1:]})" if note else "")


def asked_action(request: dict) -> tuple[str | None, str, bool]:
    """An approval request's call ID, its action on one line and whether it is a grant,
    for the answer line (approval_answer) shown when it is answered."""
    action = request.get("action") or {}
    call_id = (action.get("call") or {}).get("id")
    summary = sanitize(str(action.get("summary", "")), exact=True).split("\n")[0]
    return call_id, one_line(summary), bool(action.get("grant"))


def failure_line(result: dict, error) -> tuple[str, str]:
    """A step that ran and failed, in one line, and its role: muted, warning or error.

    Commands show their exit status; possible side effects, a stop or a time limit
    warn; anything else was the model's to fix, and it was told.
    """
    code = error.get("code") if isinstance(error, dict) else None
    message = (error.get("message") if isinstance(error, dict) else None) or str(error)
    first, _, rest = message.partition("\n")
    from .tools.web import FROM_SERVER

    if first == FROM_SERVER and rest:
        # web_fetch's mark above a reason that may quote a web server: show both.
        first = "[web server reply] " + rest.split("\n")[0]
    message = first.rstrip(".")
    if code == "io" and result.get("exit_code") is not None:
        return f"Command exited with status {result['exit_code']}", "muted"
    if code == "internal":
        return message, "error"
    if code in {"cancelled", "timeout"} or error.get("side_effect") == "possible":
        return message, "warning"
    return f"{message} (the model was told)", "muted"


def note_text(kind: dict) -> str:
    """The line shown for a warning, an error, TDD progress or a helper's activity."""
    if kind.get("type") == "tdd_progress" and kind.get("reason") == "text_call":
        return UNREAD_CALL
    value = kind.get("message", kind.get("text", kind.get("error", "")))
    return value.get("message", str(value)) if isinstance(value, dict) else str(value)


def compaction_failure_notice(kind: dict) -> str:
    """A safe, self-contained outcome for the chat. Provider errors can quote private input."""
    error = kind.get("error")
    code = error.get("code") if isinstance(error, dict) else None
    if code == "cancelled":
        return ""
    reasons = {
        "provider_network": "connection problem",
        "provider_timeout": "the request timed out",
        "provider_auth": "provider access denied",
        "provider_rate_limited": "provider rate limit",
        "provider_overloaded": "provider busy",
        "provider_protocol": "unusable model response",
        "provider_context_too_long": "input exceeded the model's context window",
        "compaction_no_savings": "the summary would not shorten the conversation",
    }
    reason = reasons.get(code) if isinstance(code, str) else None
    suffix = f" ({reason})" if reason else ""
    return f"Conversation summary failed{suffix}. Original messages were kept."


def retry_notice(kind: dict) -> str:
    """One line for a model request that is tried again, before any reply arrived."""
    text = f"Retrying ({kind.get('attempt', '?')} of {kind.get('of', '?')})"
    reason = sanitize(str(kind.get("reason") or ""), exact=True).replace("\n", " ")[:80]
    return text + (f" after {reason}" if reason else "")


def attachment_note(message: dict, workspace: Path | None) -> str:
    """Say which @file attachments were sent with a message and which were not found.

    A word is an attachment when it starts with @ and names a file in the workspace,
    with trailing punctuation allowed, as Runtime.send reads it. Only words that look
    like a path (with "." or "/") are reported as not found, so @mentions stay quiet.
    """
    attached = [display_path(item["path"], workspace) for item in message.get("attachments", [])]
    missing = []
    if workspace is not None:
        for word in str(message.get("text", "")).split():
            if not word.startswith("@"):
                continue
            names = [name for name in (word[1:], word[1:].rstrip(".,;:!?)\"'`")) if name]
            if not names or any((workspace / name).is_file() for name in names):
                continue
            if ("." in names[-1] or "/" in names[-1]) and names[-1] not in missing:
                missing.append(names[-1])
    parts = []
    if attached:
        parts.append("Attached " + ", ".join(attached[:10]))
    if missing:
        listed = ", ".join("@" + name for name in missing[:5])
        parts.append(f"{listed} not found, not attached")
    return " · ".join(parts)


class Presenter:
    """Live text is transient; durable events remain the canonical transcript."""

    def __init__(
        self, json_mode: bool = False, output: TextIO | None = None, *, asks_questions: bool = True
    ):
        self.json_mode = json_mode
        # False for an output where no approval question ever appears.
        self.asks_questions = asks_questions
        self.output = output or sys.stdout
        self.screen = None
        self.streamed = False
        self.pending_escape = ""
        self.details: list[str] = []
        self.closed = False
        self.on_closed = None
        self.color = not json_mode and color_enabled(self.output)
        self.decorated = not json_mode and self.output.isatty() and os.environ.get("TERM") != "dumb"
        # Whether the person can still type a command such as /details: not after a task
        # given on the command line, which runs once and exits (set by the CLI).
        self.typing = True
        self._line_start = True
        # The last characters sent, to keep blank lines single on a decorated screen.
        self._tail = ""
        # The empty lines at the end of what was sent, up to two (see gap).
        self._blanks = 0
        # Whether a message the person sent is on the screen yet: later ones are two
        # empty lines below the turn before.
        self._spoken = False
        # On the full-screen view: the reply's Markdown laid out line by line
        # (terminal_markdown), the line it shows while that line is still written, and
        # the steps of the task since the last other line (StepGroup), by call too.
        self._reply = None
        self._partial = False
        self._group = None
        self._group_writing = False
        self._replying = False
        # Elsewhere, whether the last line written was a step's.
        self._stepped = False
        self._steps: dict[str, tuple[StepGroup, dict]] = {}
        self._body_start = True
        self._body_column = 0
        # The next line of the reply starts a reply block, with the bullet.
        self._bullet = True
        self._assistant_open = False
        self._reply_gap = False
        self._shown_activity: str | None = None
        self._activity_label = None
        self._asking = self._held = False
        self._working = False
        self._mode = None
        self._live_draft = None
        self._corrections = {}
        self._activity_since = time.monotonic()
        # Shown paths inside the workspace are relative to it; set when a session opens.
        self.workspace: Path | None = None
        # Requested calls and open approvals, to name actions in later notices.
        self._calls: dict[str, dict] = {}
        self._helper_captions: dict[str, str] = {}
        self._approvals: dict[str, tuple[str, str, bool]] = {}
        self._answered: set[str] = set()
        # Edits whose change an approval question showed (request ID to call ID), and
        # those it showed and that were allowed: their steps keep only their counts.
        self._changes_asked: dict[str, str] = {}
        self._changes_shown: set[str] = set()
        # The lines each started edit adds and removes, and the task's sum of those
        # that finished (and whether every one was counted whole), for its last line.
        self._edit_counts: dict[str, tuple[int, int, bool]] = {}
        # Edits started outside the full-screen view, whose change shows when they finish.
        self._plain_changes: dict[str, dict] = {}
        self._changed_lines = (0, 0, True)
        # The last characters shown that can start a copy of the question; see _send.
        self._shown = ""
        # The text of the task's replies as the model wrote them, for "copy" on its last line.
        self._answer: list[str] = []
        self.markdown = None
        # The screen rows of the header's approval and isolation, redrawn after a switch.
        self._permission_rows: list = []
        if self.color:
            from .terminal_style import TranscriptMarkdown

            self.markdown = TranscriptMarkdown(self.conversation_columns)

    def conversation_columns(self) -> int:
        """The columns the conversation's text may use: the terminal's width, or less
        while the activity panel stands beside it (terminal_style.conversation_columns).
        The activity line, the approval box and plain output keep the terminal's width."""
        return conversation_columns(self.output, terminal_columns)

    def _raw_send(self, text: str, layout=None, shape=None) -> None:
        if self.closed:
            return
        try:
            if self.screen:
                shaped = () if shape is None else (shape,)
                if layout is not None and self._line_start:
                    self.screen.write_row(text, layout, *shaped)
                else:
                    self.screen.write(text, *shaped)
                return
            self.output.write(text)
            self.output.flush()
        except BrokenPipeError:
            self.closed = True
            if self.on_closed:
                self.on_closed()

    def _clear_activity(self) -> None:
        if self._shown_activity is not None:
            if self.screen:
                self.screen.set_activity("")
            else:
                self._raw_send("\r\x1b[2K")
            self._shown_activity = None

    def _show_activity(
        self,
        parts: list[tuple[str, str]],
        mark: str = "",
    ) -> None:
        caption = "".join(styled(word, role, self.color) if role else word for role, word in parts)
        dot_styles = {"·": "rule", ".": "rule", "∙": "muted"}
        pulse = "".join(styled(dot, dot_styles.get(dot, "accent"), self.color) for dot in mark)
        text = "  " + (pulse + "  " if mark else "") + caption
        if text == self._shown_activity:
            return
        if self.screen:
            self.screen.set_activity(text)
        else:
            self._clear_activity()
            self._raw_send(text)
        self._shown_activity = text

    @property
    def escapes_copies(self) -> bool:
        """Whether text that reads as the approval question is escaped in this output.

        Only where a real question can appear and nothing else marks it: no full
        screen, which asks in a box of its own, and no colour, which the question
        has. That is a pipe, a TERM=dumb terminal or a terminal with NO_COLOR. An
        output that never shows a question, such as a one-shot answer on standard
        output or the JSON server's command output, keeps text as it is.
        """
        return self.asks_questions and not self.json_mode and self.screen is None and not self.color

    def _send(self, text: str, *, question: bool = False, layout=None, shape=None) -> None:
        """Send text; ``layout(columns)``, when given, redraws this one row for a new
        width on the full-screen view, and ``shape`` (terminal_style.Shape) says how
        the lines it starts are laid out there."""
        if self._partial and not getattr(self, "_replying", False):
            # A reply's line is still being written: it ends here, and this text
            # goes on a line of its own.
            self._replying = True
            try:
                self._reply_items(self._reply.break_line())
            finally:
                self._replying = False
        if not self._group_writing:
            # Other text ends the run of steps above it.
            self._group, self._stepped = None, False
        # Here only Gear Fifth's own approval question shows "allow? [". A copy that
        # arrives in pieces, such as streamed chunks, is found by reading the end of
        # what was shown before this text with it.
        if self.escapes_copies:
            if not question:
                text = _escape_question_copies(text, self._shown)
            self._shown = _shown_tail(self._shown + text)
        if not self.screen:
            self._clear_activity()
        self._raw_send(text, layout, shape)
        plain = _SGR.sub("", text)
        if plain:
            self._count_blanks(plain)
            self._line_start = plain.endswith("\n")
            self._tail = (self._tail + plain)[-3:]

    def _count_blanks(self, plain: str) -> None:
        if not plain.endswith("\n"):
            self._blanks = 0
            return
        body = plain.rstrip("\n")
        newlines = len(plain) - len(body)
        if body:
            self._blanks = newlines - 1
        elif self._line_start:
            self._blanks += newlines
        else:
            self._blanks = newlines - 1
        self._blanks = min(self._blanks, 2)

    def gap(self, lines: int = 1) -> None:
        """Leave ``lines`` empty lines (one or two) before what comes next, counting
        those already there: one between the parts of a turn, two between turns."""
        if not self.decorated or self.closed or not self._tail:
            return  # Nothing above yet to keep apart from.
        if not self._line_start:
            self._send("\n")
        while self._blanks < lines:
            self._send("\n")

    def write(self, text: str = "", *, end: str = "\n", role: str | None = None) -> None:
        if self.decorated and not text and end == "\n" and self._tail.endswith("\n\n"):
            return  # One blank line already separates the parts of the conversation.
        clean = sanitize(text)
        self._send((styled(clean, role, self.color) if role else clean) + end)

    def note(self, text: str = "", *, role: str | None = None) -> None:
        """Gear Fifth's own text, indented to the conversation's margin when decorated."""
        if self.decorated:
            text = "\n".join("  " + line if line else line for line in str(text).split("\n"))
        self.write(text, role=role)

    def warning(self, text: str) -> None:
        """A notice the user should read, such as one found when a session opens."""
        self.write("  ! " + text if self.decorated else "Warning: " + text, role="warning")

    def _activity(self, label: str | None) -> None:
        if label == WAITING and self._asking:
            label = "Awaiting approval"  # An event of the turn arrived after the question.
        self._activity_label = label
        self._activity_since = time.monotonic()

    def row(self, parts: list[tuple[str, str]], *, question: bool = False) -> None:
        self._send(self._row_text(parts) + "\n", question=question)

    def fitted_row(self, layout) -> None:
        """A row whose parts ``layout(columns)`` gives for the conversation's width.

        The full-screen view lays it out again after a resize, so a rule keeps
        spanning the width and a label at the right edge stays there.
        """
        self._send(
            self._row_text(layout(self.conversation_columns())) + "\n",
            layout=lambda columns: self._row_text(layout(columns)),
        )

    def _row_text(self, parts: list[tuple[str, str]]) -> str:
        return "".join(
            styled(sanitize(text), role, self.color) if role else sanitize(text)
            for role, text in parts
        )

    def mark_permissions(self, rows: int, hints: bool = True) -> None:
        """Remember the header rows just written, which hold approval and isolation."""
        self._permission_rows = self.screen.recent_lines(rows) if self.screen else []
        self._permission_hints = hints

    def permissions_changed(self, config: dict) -> None:
        """Redraw the first screen's approval and isolation in place, so it stays true.

        Only the full-screen terminal can redraw earlier rows; plain output keeps
        its earlier lines, and the switch line below them says what changed.
        """
        if not self.screen or not self._permission_rows:
            return
        line = self._permission_rows[0]
        if hasattr(line, "layout"):
            # Its layout reads these settings, laid out again for the screen's width.
            self.permission_config = config
            self.screen.rewrite(line, line.layout(self.conversation_columns()))
            self.screen.refresh(line)
            return
        parts = permission_row(config, getattr(self, "_permission_hints", True))
        self.screen.rewrite(line, self._row_text(parts))

    @asynccontextmanager
    async def working(self, mode: str | None = None, *, preparing: bool = False):
        """Animate a disposable status line, separate from conversation and input."""
        animation = None
        self._working = True
        self._asking = self._held = False
        self._answer = []
        self._group, self._steps = None, {}
        self._edit_counts, self._changed_lines = {}, (0, 0, True)
        self._mode = mode
        self._assistant_open = False
        self._reply_gap = False
        if self.decorated:
            self._activity(PREPARING if preparing else WAITING)
            animation = asyncio.create_task(self._animate())
        elif not self.json_mode and self.output.isatty():
            self.write("\n  Working · Esc or Ctrl-C to stop", role="muted")
        try:
            yield
        finally:
            if animation is not None:
                animation.cancel()
                await asyncio.gather(animation, return_exceptions=True)
            self._clear_activity()
            self._activity_label = None
            self._working = False
            self._asking = self._held = False
            self._mode = None

    async def _animate(self):
        started, frame = time.monotonic(), 0
        frames = loading_frames(getattr(self.output, "encoding", None))
        ascii_only = frames[0].isascii()
        screen_asking = getattr(self.screen, "asking", lambda: False)
        while not self.closed:
            if self._asking or self._held or screen_asking():
                if self.screen:
                    label = "Awaiting approval" if self._asking else "Waiting for your answer"
                    self._show_activity([("muted", "Task held" if self._held else label)])
                else:
                    self._clear_activity()
            elif (self._activity_label or self._live_draft or self.screen) and (
                self._line_start or self.screen
            ):
                width = max(1, terminal_columns(self.output) - 4)
                now = time.monotonic()
                elapsed = took(int((now - started) * 1000))
                label = self._activity_label or "Working"
                if label == WAITING and now - self._activity_since >= SLOW_REPLY_SECONDS:
                    label = "Still waiting for the model"
                mark = frames[frame % len(frames)] if width >= len(frames[0]) + 3 else ""
                caption_width = width - (len(mark) + 2 if mark else 0)
                separator = "  " if ascii_only else " · "
                tail = separator + elapsed if caption_width >= len(elapsed) + 9 else ""
                if self.screen is None and width >= 24:
                    tail += separator + ("Esc to stop" if width >= 40 else "Esc stop")
                label = fit_text(label, caption_width - len(tail))
                if ascii_only:
                    label = label.replace("…", ".")
                parts = [("", label), ("muted", tail)]
                if self._live_draft:
                    draft = (
                        sanitize(self._live_draft, exact=True)
                        .replace("\n", " ↵ ")
                        .replace("\t", " ")
                    )
                    parts = [
                        ("label", "Update › "),
                        ("", fit_text(draft, max(1, width - 9), keep_end=True)),
                    ]
                    mark = ""
                elif self._live_draft is not None and width >= 80:
                    parts = align_right(parts, [("muted", "Type + Enter to update")], caption_width)
                self._show_activity(parts, mark)
                frame += 1
            await asyncio.sleep(0.20)

    def progress(self, label: str) -> None:
        """Show ``label`` on the activity line while working, such as how far a step is."""
        self._activity(label)

    def idle_status(self, text: str | None) -> None:
        """Background work on the activity line while no task runs, such as how far docs
        mode's vectors are; None clears it. Only the full-screen terminal has the line,
        and a running task's own line wins."""
        if self.screen is None or self._working or self.closed:
            return
        self.screen.set_activity("" if not text else "  " + styled(text, "muted", self.color))

    def live_input(self, text: str | None) -> None:
        self._live_draft = text
        if text is None:
            self._clear_activity()

    def _plain_change(self, tool: str, action: str, call_id) -> bool:
        """Keep an edit's change, started outside the full-screen view, to show when it
        is made; whether it has one."""
        if tool not in {"edit", "write"} or not isinstance(call_id, str):
            return False
        step = StepGroup.step(tool, action, None, self.workspace)
        if step["file"] is None:
            return False
        step["change_shown"] = call_id in self._changes_shown
        self._changes_shown.discard(call_id)
        self._plain_changes[call_id] = step
        return True

    def finish_task(self, report: dict, elapsed: float) -> None:
        self.flush_stream()
        # Calls and approvals belong to one task; a stopped task may leave some open.
        self._calls.clear()
        self._helper_captions.clear()
        self._approvals.clear()
        self._answered.clear()
        self._changes_asked.clear()
        self._changes_shown.clear()
        self._plain_changes.clear()
        added, removed, whole = self._changed_lines
        self._edit_counts, self._changed_lines = {}, (0, 0, True)
        answer, self._answer = "\n\n".join(self._answer).rstrip().lstrip("\n"), []
        if self.json_mode:
            return
        self._group, self._steps = None, {}
        # The status line under the message box shows the context; this line keeps
        # what the task did: the files it changed, with the lines its edits added and
        # removed, as the app's line does, and where to see them.
        text = summary(report, context=self.screen is None or not self.decorated)
        text = edited_counts(text, added, removed, whole)
        edited = re.search(r"\b\d+ files? edited\b(?: \+\d+ −\d+)?", text)
        if edited and self.typing:
            text = text[: edited.end()] + " · /details changes shows them" + text[edited.end() :]
        label, _, details = text.strip().partition(" · ")
        role = "success" if report.get("stop") == "completed" else "warning"
        if self.decorated:
            marker = "✓" if report.get("stop") == "completed" else "■"
            self.gap(1)
            if self.screen is not None and role == "success":
                role = "muted"  # Done is the usual end: the line stays quiet.
            self.row(
                [
                    (role, f"  {marker} " if self.screen is not None else f"  {marker} {label}"),
                    # Dim when done; a stop keeps its colour.
                    *([("muted" if role == "success" else role, label)] if self.screen else []),
                    (
                        "muted",
                        f" · {details} · {elapsed:.0f}s" if details else f" · {elapsed:.0f}s",
                    ),
                ]
            )
            if self.screen is not None and answer:
                # A click on "copy" at the end of this line copies the answer as written.
                self.screen.offer_copy(answer)
            self.write()
        else:
            self.write(text + f" · {elapsed:.0f}s", role=role)

    def _assistant_start(self):
        """A part of the reply begins: one empty line above it. No heading: the line
        under the conversation says that Gear Fifth works, and how to stop it."""
        self._activity("Responding" if self.screen else None)
        if self.decorated and (not self._assistant_open or self._reply_gap):
            self.gap(1)
            self._assistant_open = True
        self._reply_gap = False

    def _markdown(self, text: str) -> None:
        clean = sanitize(text)
        if self.screen is not None and self.color:
            self._screen_markdown(clean)
            return
        parts = self.markdown.render_parts(clean) if self.markdown else [clean]
        if self.decorated and any(parts):
            self._assistant_start()
        for part in parts:
            self._body(part)

    def _screen_markdown(self, clean: str) -> None:
        """The reply on the full-screen view: each complete line laid out once
        (terminal_markdown), and the line still being written shown as it grows."""
        if self._reply is None:
            from .terminal_markdown import ReplyMarkdown
            from .terminal_screen import prose_columns

            self._reply = ReplyMarkdown(lambda: prose_columns(self.conversation_columns()))
        items = self._reply.feed(clean)
        partial = self._reply.partial()
        if (items or partial is not None) and not self._partial:
            self._assistant_start()
        self._reply_items(items)
        if partial is not None:
            self._show_partial(partial)

    def _show_partial(self, item) -> None:
        if not self._line_start and not self._partial:
            self._send("\n")
        if not self._partial and self._group is not None:
            self._group = None
        self._partial = True
        self.screen.set_partial(item.text, item.shape)
        self._line_start, self._blanks = False, 0
        self._tail = ("\n" + _SGR.sub("", item.text))[-3:]

    def _reply_items(self, items) -> None:
        """Send laid-out lines of the reply (terminal_markdown.Item) to the screen."""
        self._replying = True
        try:
            for item in items:
                if self._partial:
                    self._partial = False
                    if item.blank or item.layout is not None:
                        # The line shown so far is empty again, for what takes its place.
                        self.screen.set_partial("")
                        self._line_start, self._blanks, self._tail = True, 0, "\n"
                    else:
                        # The line shown so far becomes the line as laid out.
                        self.screen.set_partial(item.text, item.shape)
                        self._send("\n")
                        continue
                if item.blank:
                    if self._blanks < 1:
                        self.gap(1)
                    continue
                if not self._line_start:
                    self._send("\n")
                self._send(item.text + "\n", layout=item.layout, shape=item.shape)
        finally:
            self._replying = False

    def _body(self, rendered: str) -> None:
        if self.decorated and isinstance(rendered, Edge) and self._body_start:
            # A code block's edge spans the width, also after a resize.
            self._send("  " + rendered, layout=EdgeRow(rendered))
            return
        if self.decorated:
            # Indentation spans arbitrary network chunk boundaries. It is only
            # presentation; raw replies and exported code retain their exact bytes.
            # On the full-screen view the reply block's first line has the bullet and
            # the rest hang under its text.
            parts = []
            for line in rendered.splitlines(keepends=True):
                margin = "  "
                if self.screen is not None:
                    from .terminal_markdown import expand_line

                    margin = "  " + (REPLY_BULLET if self._bullet and line.strip() else "  ")
                    self._bullet = self._bullet and not line.strip()
                    # Tabs line up from the reply's own margin, across chunks too.
                    column = 0 if self._body_start else self._body_column
                    line = expand_line(line, column)
                    self._body_column = column + get_cwidth(line.rstrip("\n"))
                parts.append((margin if self._body_start else "") + line)
                self._body_start = line.endswith("\n")
            rendered = "".join(parts)
        # On the full-screen view a paragraph's rows line up under its first.
        self._send(rendered, shape=REPLY_PROSE if self.screen is not None else None)

    def user_message(self, text: str) -> None:
        """The message the person sent, set apart: a dim band behind it, after the mark
        of the message box, with an empty line above and below it, and two above it
        when a turn came before."""
        self.gap(1)
        self._spoken = True
        shape = Shape(lead=(("", "    "),), band=user_band())
        for number, line in enumerate(sanitize(text).split("\n")):
            mark = "› " if number == 0 else "  "
            self._send("  " + styled(mark + line, "muted", self.color) + "\n", shape=shape)
        self.gap(1)

    def stopping(self) -> None:
        self._activity("Stopping" if self.screen else None)
        streamed = self.streamed
        self.flush_stream()
        self.streamed = streamed
        self.gap(1)
        self.write(
            "  ■ Stopping… waiting for active work to finish. Ctrl-C again quits now.",
            role="warning",
        )

    def approval_opened(self) -> None:
        """The full-screen terminal opened its approval box: say so in the activity line."""
        self._asking = True
        self._activity("Awaiting approval")
        streamed = self.streamed
        self.flush_stream()
        self.streamed = streamed

    def block(self, lines: list[str]) -> None:
        """Lines drawn already, such as a change's rows (terminal_diff), each made safe
        and fitted before: sent as they are, at the conversation's margin."""
        margin = "  " if self.decorated else ""
        for line in lines:
            self._send(margin + line + "\n")

    def approval_record(self, line: str) -> None:
        """One line in the conversation for a question answered in the approval box."""
        self.write()
        self.write("  " + line, role="muted")

    def approval(self, request: dict, *, interactive: bool, ignored_keys: bool = False) -> None:
        self._asking = True
        self._activity("Awaiting approval" if self.screen else None)
        streamed = self.streamed
        self.flush_stream()
        self.streamed = streamed
        self.write()
        if request.get("timeline_context"):
            self.write("Timeline " + sanitize(request["timeline_context"]), role="warning")
        label = (request.get("classification") or {}).get("label")
        if request.get("confirm"):
            self._confirmation(request, interactive=interactive, ignored_keys=ignored_keys)
            return
        if self.decorated:
            heading = "  ◆ Approval required"
            if label == "destructive":
                heading += " · cannot be undone"
            self.write(heading, role="error" if label == "destructive" else "warning")
            self.write()
        original = request["action"].get("summary", "")
        exact = sanitize(original, exact=True)
        if exact != original:
            self.write(
                "Control characters are shown as escapes in this exact action.", role="warning"
            )
        if self.escapes_copies and _question_copies(original):
            self.write(
                'Text that imitates this question shows a backslash before "[" in this '
                "exact action.",
                role="warning",
            )
        if ignored_keys:
            self.write(
                ("  " if self.decorated else "") + "Keys typed before this question were ignored.",
                role="muted",
            )
        for line in action_overview(request["action"], self.workspace):
            visible = sanitize(line, exact=True)
            if len(visible) > 240:
                visible = visible[:200] + "… [full value in details]"
            self.write("  " + visible if self.decorated else visible, role="muted")
        # A final newline, such as a diff's, adds nothing visible to the exact action.
        shown = exact[:-1] if exact.endswith("\n") else exact
        change = asked_change(request["action"], exact)
        if change is None:
            self.write("  " + shown.replace("\n", "\n  ") if self.decorated else shown)
        else:
            # A change to a file: its line, then every row of it, numbered as the
            # full-screen box and the steps draw it; nothing folded, it is the question.
            from .terminal_diff import draw

            margin = "  " if self.decorated else ""
            width = max(20, terminal_columns(self.output) - 4) if self.decorated else None
            more = "… the rest of the change: d shows the whole action" if change.shortened else ""
            self.write(margin + exact.split("\n")[0])
            for line in draw(change, width, self.color, more=more):
                self._send(margin + line + "\n")
        self.write()
        # What Gear Fifth points out about the action, one line each: a file that
        # other tools run later, or paths outside the workspace that a command names.
        for index, note in enumerate(request.get("notes", [])[:4]):
            text = sanitize(str(note), exact=True).replace("\n", "\\n")
            if index == 0 and label == "destructive":
                # The label's line, first among the notes: what cannot be undone.
                self.write("  ✖ " + text if self.decorated else text, role="error")
            else:
                self.warning(text)
        self._approval_prompt(request, interactive=interactive)

    def _confirmation(self, request: dict, *, interactive: bool, ignored_keys: bool) -> None:
        """Strict checks' second question: the consequence in one line, then y or no."""
        if self.decorated:
            self.write("  ◆ Second question · strict checks", role="error")
            self.write()
        if ignored_keys:
            self.write(
                ("  " if self.decorated else "") + "Keys typed before this question were ignored.",
                role="muted",
            )
        line = sanitize(str(request.get("reason", "")), exact=True).replace("\n", " ")
        self.write("  " + line if self.decorated else line, role="error")
        self._approval_prompt(request, interactive=interactive)

    def approval_page(self, request: dict, page: ReviewPage, *, interactive: bool) -> None:
        self.write()
        self.write(f"  Exact action · page {page.number}", role="label")
        self.write(_REVIEW_EXPLAINED, role="muted")
        for line in page.rows:
            self.write("  " + line)
        self.write(_REVIEW_ENDED if page.complete else _REVIEW_CONTINUES, role="muted")
        self._approval_prompt(request, interactive=interactive, reviewing=True)

    def approval_page_chrome(self, request: dict, *, interactive: bool, columns: int) -> int:
        """Rows a details page takes besides its JSON rows, wrapped at ``columns``.

        That is the blank line, the label, the explanation, the end line and the
        question; the terminal gives the JSON rows the rest, so the question stays
        in view.
        """
        question = "".join(text for _, text in _question_parts(request, interactive, True))
        texts = ["", "  Exact action · page 9999", _REVIEW_EXPLAINED, _REVIEW_CONTINUES, question]
        return sum(len(wrap_fragments([("", text)], max(1, columns))) for text in texts)

    def _approval_prompt(
        self, request: dict, *, interactive: bool, reviewing: bool = False
    ) -> None:
        self.row(_question_parts(request, interactive, reviewing), question=True)

    def _delta(self, text: str) -> None:
        text = self.pending_escape + text
        self.pending_escape = ""
        index = text.rfind("\x1b")
        if index >= 0 and re.fullmatch(r"\x1b(?:\[[0-9;:]{0,32})?", text[index:]):
            text, self.pending_escape = text[:index], text[index:]
        self._markdown(text)
        self.streamed = True

    def flush_stream(self) -> None:
        if self.pending_escape:
            self._markdown(self.pending_escape)
            self.pending_escape = ""
        if self._reply is not None and self.screen is not None:
            items = self._reply.flush()
            if items and not self._partial:
                self._assistant_start()
            self._reply_items(items)
            if self._partial:  # Nothing came to end the line shown: it stays as it is.
                self._partial = False
                self._send("\n")
        if self.markdown:
            tail = self.markdown.flush()
            if tail:
                self._assistant_start()
                self._body(tail)
        if self.streamed:
            if not self.decorated or not self._line_start:
                self.write()
            self.streamed = False
        if self.markdown:
            self.markdown.reset()
        self._body_start = True
        self._bullet = True
        # Tool calls divide model messages, but remain part of the same visible reply.
        if not self._working:
            self._assistant_open = False
        self._reply_gap = self._assistant_open

    def _step(self, step: dict, call_id: str | None) -> None:
        """Show a step on its own line, one empty line below what came before; a step
        that only looks, right after others that only look, joins their "Explored"
        step instead."""
        group = self._group
        joins = (
            group is not None
            and group.explores
            and step["tool"] in EXPLORE_TOOLS
            and step["rejected"] is None
        )
        if not joins:
            group = StepGroup(opened=bool(getattr(self.screen, "steps_open", False)))
            group.add(step)
            self.gap(1)

            def layout(columns):
                return group.layout(columns, group.opened, self.color)

            self._group_writing = True
            try:
                self._send(layout(self.conversation_columns()) + "\n", layout=layout)
            finally:
                self._group_writing = False
            recent = self.screen.recent_lines(1)
            group.line = recent[0] if recent else None
            if group.line is not None:
                self.screen.mark_steps(group.line, group)
            self._group = group
        else:
            group.add(step)
            if group.line is not None:
                self.screen.refresh(group.line)
        if call_id is not None:
            self._steps[call_id] = (group, step)
        self._reply_gap = self._assistant_open

    def plan(self, steps: list[dict]) -> None:
        """The task's plan as a checklist under one step line: ☒ done, ☐ still open,
        the step in progress bold."""
        if not steps:
            return
        self.gap(1)
        self._send(
            "  " + styled("● ", "success", self.color) + styled("Plan", "label", self.color) + "\n"
        )
        shape = Shape(lead=(("", " " * 9),))
        for number, step in enumerate(steps):
            text = sanitize(str(step.get("text", "")), exact=True).replace("\n", " ")
            status = step.get("status")
            box = "☒ " if status == "done" else "☐ "
            shown = (
                styled(box + text, "label", self.color)
                if status == "in_progress"
                else (styled(box + text, "muted", self.color) if status == "done" else box + text)
            )
            lead = "    " + styled("⎿  ", "muted", self.color) if number == 0 else "       "
            self._send(lead + shown + "\n", shape=shape)
        self._reply_gap = self._assistant_open

    def _tool_failed(self, result: dict, error: dict) -> None:
        """A tool ran and failed: commands show their exit status; possible side effects warn."""
        text, role = failure_line(result, error)
        exited = error.get("code") == "io" and result.get("exit_code") is not None
        if self.screen is not None and exited:
            text = f"exit {result['exit_code']}"
        found = self._steps.get(result.get("call_id")) if self.screen is not None else None
        if found is not None:
            group, step = found
            step["failed"] = (sanitize(text, exact=True).replace("\n", " "), role)
            step["done"] = True
            if group.line is not None:
                self.screen.refresh(group.line)
            return  # The step shows it, under its own line.
        self.write("  " + text, role=role)

    def _tool_rejected(self, kind: dict) -> None:
        """A call that did not run, in one muted line that names its action.

        These are usually the model's own mistakes, which it was told about; they are
        not errors for the user to fix. A declined approval was already answered above.
        """
        call_id = kind.get("call_id")
        error = kind.get("error") or {}
        call = self._calls.pop(call_id, {})
        self._helper_captions.pop(call_id, None)
        if call_id in self._answered and error.get("code") == "approval_rejected":
            self._answered.discard(call_id)
            return
        self._answered.discard(call_id)
        self.flush_stream()
        if self._working and not self._assistant_open:
            self._assistant_start()
        message = str(error.get("message") or "rejected").split("\n")[0].rstrip(".")
        hint = ""
        mode = MODES.get(self._mode or "")
        # A read-only mode that may call every reading tool: Build would allow this.
        if error.get("code") == "mode_forbidden" and mode and mode.read_only and mode.tools is None:
            hint = "; Build mode allows this (/mode build)"
        # A stopped or cut-off task has ended: the model reads the refusal only with
        # a later message.
        told = "" if error.get("code") in {"cancelled", "output_limit"} else " (the model was told)"
        label = sanitize(call_label(call, self.workspace), exact=True)
        label = one_line(label.replace("\n", "\\n"))
        text = f"{label} · not run: {message}{hint}{told}"
        if self.decorated and self.screen is not None:
            tool = str(call.get("name") or "tool")
            step = StepGroup.step(tool, label, call.get("arguments"), self.workspace)
            shown = f"Not run: {message}{hint}{told}"
            step["rejected"] = sanitize(shown, exact=True).replace("\n", " ")
            self._step(step, None)
        elif self.decorated:
            rest, label = text[len(label) :], label[:PREVIEW_CHARACTERS]
            # The action takes at most half the width, also after a resize.
            self.fitted_row(
                lambda columns: [
                    ("muted", "  ↳ " + fit_text(label, max(8, max(1, columns - 6) // 2)) + rest)
                ]
            )
        else:
            self.write("  › " + text, role="muted")
        self._reply_gap = self._assistant_open

    def _helper_note(self, kind: dict) -> None:
        text = note_text(kind)
        parent, number = kind.get("parent_call_id"), kind.get("request_number")
        if (
            isinstance(parent, str)
            and self._calls.get(parent, {}).get("name") == "task"
            and type(number) is int
            and number > 0
            and type(kind.get("prepared_ms")) is int
            and "child_call_id" not in kind
        ):
            # A preparation repeats the task description. Keep a first caption
            # if it adds context to the displayed heading (or a plain transcript).
            found = self._steps.get(parent)
            caption = sanitize(" ".join(text.split()), exact=True)
            if caption == self._helper_captions.get(parent) or (
                found and caption == found[1]["subagent"]
            ):
                return
            self._helper_captions[parent] = caption
        self.write("       " + text, role="muted")

    def event(self, event: dict) -> None:
        if self.json_mode:
            envelope = event if "kind" in event else {"transient": event}
            self._send(json.dumps(envelope, ensure_ascii=True, allow_nan=False) + "\n")
            return
        kind = event.get("kind", event)
        name = kind.get("type")
        if name == "assistant_delta":
            self._delta(kind.get("text", ""))
        elif name == "tool_call_requested":
            call = kind.get("call") or {}
            if isinstance(call.get("id"), str):
                self._calls[call["id"]] = call
        elif name == "user_message":
            # The initial timeline snapshot completes before this event.
            if self._activity_label == PREPARING:
                self._activity(WAITING)
            note = attachment_note(kind, self.workspace)
            if note:
                self.write("  " + note, role="muted")
        elif name == "approval_requested":
            request = kind.get("request") or {}
            self._approvals[request.get("id")] = asked_action(request)
            action = request.get("action") or {}
            call = action.get("call") or {}
            if call.get("name") in {"edit", "write"} and action.get("targets"):
                # The question shows this change (terminal_approval.describe).
                self._changes_asked[request.get("id")] = call.get("id")
        elif name in {"task_held", "task_resumed"}:
            self._held = name == "task_held"
        elif name == "approval_closed":
            self._asking = False
            if self._activity_label == "Awaiting approval":
                self._activity(WAITING)
        elif name == "approval_resolved":
            self._asking = False
            if self.screen:
                self._activity("Working")
            call_id, action, grant = self._approvals.pop(
                kind.get("request_id"), (None, "the action", False)
            )
            response = kind.get("response") or {}
            asked = self._changes_asked.pop(kind.get("request_id"), None)
            if asked is not None and response.get("decision") == "approve":
                self._changes_shown.add(asked)
            if response.get("decision") != "approve" and call_id is not None:
                # The rejection that follows repeats this answer; it is not shown again.
                self._answered.add(call_id)
            # The screen wraps the answer; only a very long action is shortened, to
            # 120 cells or the width of a wider terminal.
            if self.decorated:
                action = action[:PREVIEW_CHARACTERS]
                self.fitted_row(
                    lambda columns: [
                        (
                            "muted",
                            "  "
                            + approval_answer(
                                response, fit_text(action, max(120, columns - 4)), grant=grant
                            ),
                        )
                    ]
                )
            else:
                answer = approval_answer(response, fit_text(action, 120), grant=grant)
                self.write("  " + answer, role="muted")
            self.write()
        elif name == "plan_updated" and self.decorated:
            self.flush_stream()
            self.plan(kind.get("steps") or [])
        elif name == "user_steering":
            self._corrections[event["seq"]] = kind["text"]
        elif name == "team_message":
            self.flush_stream()
            self.write("\n  You · to " + ", ".join(kind["workers"]), role="label")
            self.write("  " + kind["text"].replace("\n", "\n  "))
        elif name == "steering_applied":
            self.flush_stream()
            for seq in kind["messages"]:
                text = self._corrections.pop(seq, None)
                if text is not None:
                    self.write("\n  You · update", role="label")
                    self.write("  " + text.replace("\n", "\n  "))
            self._assistant_open = False
            self._activity(WAITING)
        elif name == "assistant_message":
            for block in kind.get("content", []):
                # A call refused before it is requested, as when the task stops, is
                # still named by its action.
                if block.get("type") == "tool_use" and isinstance(block.get("id"), str):
                    self._calls.setdefault(block["id"], block)
            self._answer += [
                block["text"].strip("\n")
                for block in kind.get("content", [])
                if block.get("type") == "text" and block.get("text", "").strip()
            ]
            if not self.streamed:
                for block in kind.get("content", []):
                    if block.get("type") == "text":
                        self._markdown(block["text"] + "\n")
            self.flush_stream()
        elif name in {"tool_started", "hook_started"}:
            self.flush_stream()
            if self._working and not self._assistant_open:
                self._assistant_start()
            tool = (
                sanitize(kind.get("tool", "check"), exact=True)
                .replace("\n", " ")
                .replace("\t", " ")
            )
            self._activity("Running " + tool[:40])
            action = sanitize(kind.get("summary", kind.get("tool", "tool")), exact=True)
            if tool in {"edit", "write"} and name == "tool_started":
                self._edit_counts[kind.get("call_id")] = edit_counts(tool, action)
            if self.decorated and self.screen is not None:
                width = max(1, self.conversation_columns() - 6)
                if action_preview(tool, action, width) != action:
                    self.details.append("Action: " + action)
                call_id = kind.get("call_id") if name == "tool_started" else kind.get("hook_id")
                arguments = (self._calls.get(call_id) or {}).get("arguments")
                step = StepGroup.step(tool, action, arguments, self.workspace)
                # The question just above showed this change: the step keeps its counts.
                step["change_shown"] = call_id in self._changes_shown
                self._changes_shown.discard(call_id)
                self._step(step, call_id)
            elif self.decorated:
                width = max(1, terminal_columns(self.output) - 6)
                if action_preview(tool, action, width) != action:
                    self.details.append("Action: " + action)
                self._plain_change(tool, action, kind.get("call_id"))
                # The preview is cut again to fit after a resize.
                parts = preview_parts(tool, action)
                if not self._stepped:
                    self.gap(1)  # Steps sit one empty line below the text before them.
                self._group_writing = True
                try:
                    self.fitted_row(
                        lambda columns: [("tool", "  ↳ " + fit_preview(parts, max(1, columns - 6)))]
                    )
                finally:
                    self._group_writing = False
                self._stepped = True
            elif self._plain_change(tool, action, kind.get("call_id")):
                # Its line and counts; its change follows as numbered rows when it is made.
                head, suffix, _ = preview_parts(tool, action)
                self.write("  › " + head + (suffix or ""), role="tool")
            else:
                self.write("  › " + action, role="tool")
            self._reply_gap = self._assistant_open
        elif name == "tool_finished":
            self._activity(WAITING)
            if not self._line_start and not self._partial:
                self.write()  # Output without a final newline ends its line here.
            result = kind["result"]
            self.details.append(result.get("output", ""))
            change = self._plain_changes.pop(result.get("call_id"), None)
            if change is not None and not result.get("error") and not change["change_shown"]:
                if not self._line_start:
                    self.write()
                width = max(20, terminal_columns(self.output) - 6) if self.decorated else None
                for line in change_view(change["file"], width, self.color, typing=self.typing):
                    self._send("    " + line + "\n")
            counted = self._edit_counts.pop(result.get("call_id"), None)
            if counted is not None and not result.get("error"):
                added, removed, whole = self._changed_lines
                self._changed_lines = (
                    added + counted[0],
                    removed + counted[1],
                    whole and counted[2],
                )
            self._calls.pop(result.get("call_id"), None)
            self._helper_captions.pop(result.get("call_id"), None)
            found = self._steps.get(result.get("call_id")) if self.screen is not None else None
            refused = sandbox_lines(result)
            if found is not None:
                group, step = found
                step["done"] = True
                step["exit_code"] = result.get("exit_code")
                step["note"] = refused
                raw = str(result.get("output") or "")
                if raw and not step["output"] and not step["newlines"]:
                    # Not streamed: the result's first characters, and all its lines.
                    group.output(step, sanitize(raw[: StepGroup.OUTPUT_CHARACTERS]))
                    step["newlines"] = raw.count("\n")
                    step["open_end"] = not raw.endswith("\n")
            error = result.get("error")
            if error:
                self._tool_failed(result, error)
            elif found is not None and found[0].line is not None:
                self.screen.refresh(found[0].line)
            if found is None:
                for line in refused:
                    self.write("  " + line, role="warning")
        elif name == "tool_call_rejected":
            self._tool_rejected(kind)
        elif name == "model_retry":
            text = retry_notice(kind)
            self._activity(text)
            self.flush_stream()
            self.write("  " + text, role="muted")
        elif name == "conversation_compacted" and kind.get("mid_task"):
            self.flush_stream()
            self.write(f"  {MID_TASK_SUMMARY}", role="muted")
        elif name == "compaction_failed" and kind.get("by") == "system":
            if notice := compaction_failure_notice(kind):
                self.flush_stream()
                self.write("  " + notice, role="warning")
        elif name == "tool_output_delta":
            found = self._steps.get(kind.get("call_id")) if self.screen is not None else None
            if found is not None:
                # Kept with its step: the open view (Ctrl-O) shows its last lines.
                group, step = found
                chunk = sanitize(kind.get("chunk", ""))
                group.output(step, chunk)
                if group.line is not None:
                    self.screen.refresh(group.line)
                last = next((line for line in reversed(chunk.split("\n")) if line.strip()), "")
                if last:
                    # While the steps are folded, the activity line shows the latest output.
                    self._activity(f"Running {step['tool']}: " + " ".join(last.split())[:200])
            else:
                self._send(sanitize(kind.get("chunk", "")))
        elif name == "tdd_progress" and kind.get("reason") == "text_call":
            # The message itself is for the model.
            self.flush_stream()
            self.write("  " + UNREAD_CALL, role="muted")
        elif name == "helper_activity":
            self._helper_note(kind)
        elif name in {"warning", "error", "tdd_progress"}:
            self.write(
                "  " + note_text(kind),
                role="error" if name == "error" else "warning" if name == "warning" else "muted",
            )
        # The full-screen terminal's Activity panel learns every event after it is shown.
        observe = getattr(self.screen, "observe", None)
        if observe is not None:
            observe(event)
