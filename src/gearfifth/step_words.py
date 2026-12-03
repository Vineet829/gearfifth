"""The words of a step, one table for the terminal's conversation, the Activity panel
and the desktop app: "Read src/parser.py", "Searched "strip(" in src", "Ran pytest -q",
"Started in background: python3 dev_server.py", and their running forms.

A step's sentence is its verb, its subject (a path, a pattern, a command, an address)
and, for a few tools, words after the subject. The panel's sentences (activity.py) use
the same words.
"""

from __future__ import annotations

# A tool's verb while it runs, its verb once it has run, and the words after its subject.
WORDS: dict[str, tuple[str, str, str]] = {
    "read": ("Reading", "Read", ""),
    "grep": ("Searching", "Searched", ""),
    "glob": ("Looking for files matching", "Listed files matching", ""),
    "list": ("Listing", "Listed", ""),
    "map": ("Reading the code map", "Read the code map", ""),
    "edit": ("Editing", "Edited", ""),
    "write": ("Writing", "Wrote", ""),
    "shell": ("Running", "Ran", ""),
    # The command last, so that a cut at the panel's width keeps it in view.
    "background": ("Starting in background:", "Started in background:", ""),
    "web_fetch": ("Fetching", "Fetched", ""),
    "web_search": ("Searching the web for", "Searched the web for", ""),
    "docs": ("Searching the documents for", "Searched the documents for", ""),
    "output": ("Reading saved command output", "Read saved command output", ""),
    "jobs": ("Looking at the background commands", "Looked at the background commands", ""),
    "task": ("Running a subagent:", "Ran a subagent:", ""),
}
# The subagent tool, whose subject is what it was asked to do.
SUBAGENT_TOOL = "task"


def quoted(text) -> str:
    """A pattern or a query as a step names it: on one line, in double quotes."""
    return '"' + " ".join(str(text or "").split()) + '"'


def subagent_name(arguments: dict | None) -> str:
    """What a subagent step was asked to do, in a few words: its description, else the
    start of its prompt."""
    arguments = arguments if isinstance(arguments, dict) else {}
    name = arguments.get("description") or arguments.get("profile") or arguments.get("prompt")
    return " ".join(str(name or "subagent").split())[:60]


def step_subject(tool: str, arguments: dict | None, fallback: str = "") -> str:
    """The subject of a step's sentence from its call's arguments, else ``fallback`` (the
    path or command the step's line names)."""
    arguments = arguments if isinstance(arguments, dict) else {}
    if tool == "grep" and arguments.get("pattern"):
        where = arguments.get("path") or ""
        where = where if isinstance(where, str) else ""
        return quoted(arguments["pattern"]) + (
            f" in {where}" if where and where not in {".", "./"} else ""
        )
    if tool == "glob" and arguments.get("pattern"):
        return quoted(arguments["pattern"])
    if tool in {"web_search", "docs"} and arguments.get("query"):
        return quoted(arguments["query"])
    if tool == "web_fetch" and isinstance(arguments.get("url"), str) and arguments["url"]:
        return arguments["url"]
    command = arguments.get("command")
    if tool in {"shell", "background"} and isinstance(command, str) and command.strip():
        # Its first line, as the panel names a command.
        return command.strip().split("\n", 1)[0]
    if tool == "list" and fallback.strip() in {"", ".", "./"}:
        return "the folder"
    if tool == SUBAGENT_TOOL:
        return subagent_name(arguments)
    if tool in {"map", "output", "jobs"}:
        return ""
    return fallback


def step_words(tool: str, subject: str = "", *, running: bool = False) -> tuple[str, str, str]:
    """A step's sentence in its three parts: (verb, subject, the words after it). A tool
    without words of its own is "Used NAME" ("Using NAME" while it runs)."""
    words = WORDS.get(tool)
    if words is None:
        name = tool.replace("_", " ") if tool else "a tool"
        return ("Using" if running else "Used"), name + (f": {subject}" if subject else ""), ""
    verb = words[0] if running else words[1]
    return verb, subject, words[2] if subject else ""


def step_sentence(tool: str, subject: str = "", *, running: bool = False) -> str:
    """A step as one sentence, such as "Read src/parser.py" or "Running pytest -q"."""
    verb, subject, rest = step_words(tool, subject, running=running)
    return " ".join(part for part in (verb, subject) if part) + rest
