"""The words the app shows, made safe and short. No Qt here.

Every text that comes from the model, a command, a file or the runtime passes
through ``presentation.sanitize`` before it is shown, so control characters and
direction-override characters appear as escapes, exactly as the terminal shows
them. The widgets put the result in as plain text; nothing here is markup.
"""

from __future__ import annotations

import re
import time
from pathlib import Path

from ..presentation import home_location, preview_parts, sanitize, token_words

# A tool step's line keeps at most this many characters; the window shortens it
# further to fit.
LINE_CHARACTERS = 400
# What the app keeps of one tool step's output; the saved session keeps all of it.
OUTPUT_CHARACTERS = 64 * 1024
_HUNK = re.compile(r"@@ -\d+(?:,(\d+))? \+\d+(?:,(\d+))? @@.*")


def shown(text) -> str:
    """Text from the model or a command: colour codes dropped, controls escaped."""
    return sanitize(str(text))


def exact(text) -> str:
    """An exact action: nothing dropped, controls and carriage returns escaped."""
    return sanitize(str(text), exact=True)


def one_line(text) -> str:
    """Exact text on one line: a line break or tab shows as its escape."""
    return exact(text).replace("\n", "\\n").replace("\t", "\\t")


def bounded_tail(text: str, limit: int = OUTPUT_CHARACTERS) -> str:
    """The end of ``text`` when it is longer than ``limit``, with a note in front."""
    if len(text) <= limit:
        return text
    return "[Earlier output is in the saved session]\n" + text[-limit:]


def folder_label(path) -> str:
    """The folder as ~ or ~/… when it is the home folder or inside it."""
    return one_line(home_location(Path(path)))


def tool_line(tool: str, summary: str) -> str:
    """One line for a tool step, as the terminal shows it before shortening.

    An edit shows its file and how many lines it adds and removes; other steps
    show the first line of their action, with … when more follows.
    """
    head, suffix, _prefix = preview_parts(str(tool), exact(summary))
    return head[:LINE_CHARACTERS] + (suffix or "")


def diff_lines(summary: str) -> list[tuple[str, str]]:
    """An edit's summary as (role, line) pairs for colouring.

    Roles are ``title`` (the first line), ``header`` (the ---/+++ lines before the
    first hunk), ``hunk``, ``context``, ``added``, ``removed``, ``note`` and
    ``text``. Inside a hunk the lines are counted from its header, as the terminal
    counts them, so a changed line that begins with ``---`` is still a change.
    """
    lines = exact(summary).split("\n")
    if lines and lines[-1] == "":
        lines.pop()
    if not lines:
        return []
    result = [("title", lines[0])]
    old = new = 0
    in_hunks = False
    for line in lines[1:]:
        if old or new:
            if line.startswith(" ") and old and new:
                old, new = old - 1, new - 1
                result.append(("context", line))
                continue
            if line.startswith("-") and old:
                old -= 1
                result.append(("removed", line))
                continue
            if line.startswith("+") and new:
                new -= 1
                result.append(("added", line))
                continue
            old = new = 0
        if line == "\\ No newline at end of file" or line.startswith("[preview shortened"):
            result.append(("note", line))
            continue
        match = _HUNK.fullmatch(line)
        if match:
            in_hunks = True
            old, new = (1 if value is None else int(value) for value in match.groups())
            result.append(("hunk", line))
        elif not in_hunks and (line.startswith("--- ") or line.startswith("+++ ")):
            result.append(("header", line))
        else:
            result.append(("text", line))
    return result


def is_change(tool: str, summary: str) -> bool:
    """Whether a summary is a write or edit with a diff to colour."""
    return tool in {"write", "edit"} and "\n@@ " in exact(summary)


def task_title(text, limit: int = 80) -> str:
    """A session's title: the first sentence of its first task, or its first line when
    that is shorter; still longer than ``limit``, cut after a whole word with "…".
    The top bar, the session list and the window's title all use it."""
    if text is None:
        return "(no tasks yet)"
    line = next((line for line in str(text).splitlines() if line.strip()), "")
    line = re.sub(r"\s+", " ", exact(line)).strip()
    if not line:
        return "(empty task)"
    # A sentence ends at . ! or ? before a space; a dot inside a word (value.txt) does not.
    end = re.search(r"[.!?](?=\s)", line)
    if end:
        line = line[: end.end()]
    line = line.removesuffix(".") if not line.endswith("..") else line
    if len(line) <= limit:
        return line
    cut = line[: limit - 1]
    if " " in cut.strip():
        cut = cut[: cut.rstrip().rfind(" ")]
    return cut.rstrip(" ,;:-") + "…"


def relative_time(milliseconds: int, now: float | None = None) -> str:
    """When something happened, in local time, as a person says it."""
    now = time.time() if now is None else now
    then = milliseconds / 1000
    seconds = max(0, now - then)
    if seconds < 60:
        return "just now"
    if seconds < 3600:
        return f"{int(seconds // 60)} min ago"
    local, today = time.localtime(then), time.localtime(now)
    days = (
        time.mktime((today.tm_year, today.tm_mon, today.tm_mday, 0, 0, 0, 0, 0, -1))
        - time.mktime((local.tm_year, local.tm_mon, local.tm_mday, 0, 0, 0, 0, 0, -1))
    ) / 86400
    clock = time.strftime("%H:%M", local)
    if days < 0.5:
        return f"today {clock}"
    if days < 1.5:
        return f"yesterday {clock}"
    if days < 6.5:
        return time.strftime("%A", local)
    if local.tm_year == today.tm_year:
        return time.strftime("%b %d", local).replace(" 0", " ")
    return time.strftime("%Y-%m-%d", local)


def context_text(report: dict | None, *, new_session: bool) -> str:
    """The context used, from the last task report: never an invented count."""
    report = report or {}
    tokens, window = report.get("context_tokens"), report.get("context_window")
    if tokens is None:
        return "context: none yet" if new_session else "context: unknown"
    # The same words as the terminal's status line.
    return token_words(tokens, window)


def elapsed_text(seconds: float) -> str:
    seconds = int(max(0, seconds))
    if seconds < 60:
        return f"{seconds} s"
    return f"{seconds // 60} min {seconds % 60:02d} s"


_PREFIXES = ("Run in background: ", "Run: ", "Read ", "Write ", "Edit ", "Grep ", "Glob ", "List ")


def step_sentence(
    tool: str, line: str, arguments: dict | None, state: str
) -> tuple[str, str, bool, str]:
    """A tool step as a plain sentence in the words of the terminal's conversation and
    the Activity panel (step_words): (verb, object, object is code, the words after it).

    The object comes from the call's own arguments when they are known (the pattern
    a search looked for, the command a step ran), else from the step's line. A step
    that did not run says so; the words are shown as plain text.
    """
    from ..step_words import step_subject, step_words

    arguments = arguments if isinstance(arguments, dict) else {}
    code = tool in {"shell", "background"}
    if state == "not run":
        return "Did not run", (line or tool), code, ""
    subject = line
    for prefix in _PREFIXES:
        if subject.startswith(prefix):
            subject = subject[len(prefix) :]
            break
    verb, subject, rest = step_words(
        tool, one_line(step_subject(tool, arguments, subject)), running=state == "running"
    )
    return verb, subject[:LINE_CHARACTERS], code, rest


_EFFECTS = {
    "write": "Changes files",
    "execute": "Runs a program",
    "network": "Uses the network",
    "read": "Reads files",
}
_ACCESS = {"create": "New file", "modify": "File", "delete": "Deletes", "read": "Reads"}


def approval_facts(tool: str, action: dict, workspace: Path | None) -> list[tuple[str, str]]:
    """What a question is about as short labelled parts: the action, where it acts and
    what it may change. The exact action and its JSON stay in the card's details."""
    from ..approval_review import shown_path

    def place(path) -> str:
        try:
            return one_line(shown_path(str(path), workspace))
        except (TypeError, ValueError):
            return one_line(path)

    facts: list[tuple[str, str]] = []
    targets = [target for target in action.get("targets") or [] if isinstance(target, dict)]
    for target in targets[:3]:
        label = _ACCESS.get(str(target.get("access")), "Path")
        facts.append((label, place(target.get("path", ""))))
    if len(targets) > 3:
        facts.append(("More", f"{len(targets) - 3} more paths in the details"))
    call = action.get("call") if isinstance(action.get("call"), dict) else {}
    arguments = call.get("arguments") if isinstance(call.get("arguments"), dict) else {}
    if tool in {"shell", "background"} and isinstance(arguments.get("command"), str):
        where = place(action["cwd"]) if action.get("cwd") else "."
        facts.append(("In", "the project folder" if where == "." else where))
    elif tool.startswith("web") and isinstance(arguments.get("url"), str):
        facts.append(("Address", one_line(arguments["url"])))
    effects = [str(effect) for effect in action.get("effects") or []]
    if effects:
        facts.append(("Effect", ", ".join(_EFFECTS.get(effect, effect) for effect in effects[:3])))
    return facts


def review_label(request: dict) -> tuple[str, str]:
    """The line about what the action does to the files, from the runtime's checks:
    "Cannot be undone" with its reason (a warning), "Can be put back with undo" (the
    calm look) or "Could not be checked". Also an older ``label`` field."""
    classification = request.get("classification") if isinstance(request, dict) else None
    if isinstance(classification, dict) and isinstance(classification.get("reason"), str):
        reason = one_line(classification["reason"])[:300]
        label = classification.get("label")
        if label == "destructive":
            return f"Cannot be undone: {reason}", "warning"
        if "/undo can put back" in reason:
            return "Can be put back with undo: " + reason.replace(
                " that /undo can put back", ""
            ), "undo"
        if label == "unknown":
            return f"Could not be checked: {reason}", "ordinary"
    return _older_label(request)


def _older_label(request: dict) -> tuple[str, str]:
    """One line about the action from the runtime's checks, and its tone.

    The runtime may send ``label`` with a question, as a string or as
    ``{"text": ..., "tone": "ordinary" | "warning"}``; the app shows it as it comes.
    """
    label = request.get("label") if isinstance(request, dict) else None
    if isinstance(label, str):
        return one_line(label)[:200], "ordinary"
    if isinstance(label, dict) and isinstance(label.get("text"), str):
        tone = "warning" if label.get("tone") == "warning" else "ordinary"
        return one_line(label["text"])[:200], tone
    return "", ""
