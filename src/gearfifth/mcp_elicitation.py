"""A server's question to the user (MCP elicitation, form mode), in the terminal.

MCP specification, revision 2025-11-25, Client Features, Elicitation
(https://modelcontextprotocol.io/specification/2025-11-25/client/elicitation):
a server sends ``elicitation/create`` with a ``message`` and a ``requestedSchema``,
a flat object of string, number, integer, boolean and enum properties, and the
client answers ``accept`` with ``content``, ``decline`` or ``cancel``.

What Gear Fifth does:

- Only the full-screen terminal asks. It declares the capability as
  ``{"elicitation": {"form": {}}}``; elsewhere nothing is declared, and a server
  that asks anyway is declined (mcp._no_one_to_ask). A server asks only while
  one of Gear Fifth's requests to it is under way, such as a tool call the user
  allowed (mcp.USER_REQUESTS).
- The server's message is shown as the server's, line by line, never read as a
  command; the user answers field by field with the list and field widgets of
  terminal_picker: a required field needs a value, Enter skips an optional one,
  Esc closes the question (cancel). The user reviews the answers and can change
  them, send them or decline, as the specification requires of form mode.
- URL mode, which sends the user to a web address the server names, is not
  declared: a request in that mode is answered -32602 (Invalid params), as the
  specification says for a mode that was not declared. Opening a server's web
  page is left out of this release.
- Answers are checked against the schema (lengths, formats email, uri, date and
  date-time, number ranges, choices); a ``pattern`` is left to the server, which
  checks what it receives.
- At most MAX_QUESTIONS questions are asked during one use of a server; later
  ones are declined, and the user is told.
"""

from __future__ import annotations

import datetime
import math
import re
from dataclasses import dataclass, field
from typing import Any

from .mcp import ReplyError
from .presentation import sanitize

# Questions one use of a server may ask; later ones are declined (rate limiting).
MAX_QUESTIONS = 3
MAX_FIELDS = 20
MAX_OPTIONS = 100
MAX_MESSAGE = 4000
MAX_TEXT = 200
CAPABILITY = {"elicitation": {"form": {}}}
_EMAIL = re.compile(r"[^@\s]+@[^@\s]+\.[^@\s]+\Z")
_URI = re.compile(r"[A-Za-z][A-Za-z0-9+.-]*:\S+\Z")


def _text(value: Any, limit: int = MAX_TEXT) -> str:
    """A server's text on one line, safe to show, shortened."""
    shown = " ".join(sanitize(str(value), exact=True).split())
    return shown if len(shown) <= limit else shown[: limit - 1] + "…"


# A server's message is shown with at most this many lines.
MAX_LINES = 40


def _message_lines(value: str) -> str:
    """A server's message, safe to show, line by line as the server wrote it.

    Each line is escaped as the conversation escapes text (control and format
    characters become visible escapes) and keeps its spaces; a run of blank lines
    becomes one, and the message is shortened to MAX_MESSAGE characters and
    MAX_LINES lines, with "…" where it was cut.
    """
    lines: list[str] = []
    for line in str(value).replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        shown = sanitize(line, exact=True).replace("\t", "    ").rstrip()
        if not shown and (not lines or not lines[-1]):
            continue
        lines.append(shown)
    while lines and not lines[-1]:
        lines.pop()
    cut = len(lines) > MAX_LINES
    lines = lines[:MAX_LINES]
    text = "\n".join(lines)
    if len(text) > MAX_MESSAGE:
        text, cut = text[: MAX_MESSAGE - 1], True
    return text + ("…" if cut else "")


def _invalid(why: str) -> ReplyError:
    return ReplyError(-32602, f"Gear Fifth cannot show this form: {why}")


@dataclass
class Question:
    """One field of a form: what is asked, how it is answered and checked."""

    name: str
    title: str
    description: str
    kind: str  # string, number, integer, boolean, choice or choices
    required: bool
    default: Any = None
    options: list[tuple[Any, str]] = field(default_factory=list)
    rules: dict = field(default_factory=dict)

    def check(self, text: str) -> tuple[Any, str | None]:
        """The value typed for a string, number or integer, or why it is not one."""
        if self.kind == "string":
            low, high = self.rules.get("minLength"), self.rules.get("maxLength")
            if isinstance(low, int) and len(text) < low:
                return None, f"Type at least {low} characters."
            if isinstance(high, int) and len(text) > high:
                return None, f"Type at most {high} characters."
            shape = self.rules.get("format")
            if shape == "email" and not _EMAIL.match(text):
                return None, "Type an email address."
            if shape == "uri" and not _URI.match(text):
                return None, "Type an address such as https://example.com."
            if shape == "date":
                try:
                    datetime.date.fromisoformat(text)
                except ValueError:
                    return None, "Type a date as 2026-11-25."
            if shape == "date-time":
                try:
                    datetime.datetime.fromisoformat(text.replace("Z", "+00:00"))
                except ValueError:
                    return None, "Type a date and time as 2026-11-25T14:30:00Z."
            return text, None
        try:
            value = int(text) if self.kind == "integer" else float(text)
        except ValueError:
            return None, "Type a whole number." if self.kind == "integer" else "Type a number."
        if isinstance(value, float) and not math.isfinite(value):
            return None, "Type a number."
        low, high = self.rules.get("minimum"), self.rules.get("maximum")
        if isinstance(low, (int, float)) and value < low:
            return None, f"Type {low:g} or more."
        if isinstance(high, (int, float)) and value > high:
            return None, f"Type {high:g} or less."
        return value, None

    def shown(self, value: Any) -> str:
        """An answer as the review lists it."""
        if self.kind == "boolean":
            return "yes" if value else "no"
        labels = dict(self.options)
        if self.kind == "choice":
            return labels.get(value, str(value))
        if self.kind == "choices":
            return ", ".join(labels.get(item, str(item)) for item in value) or "(none)"
        return str(value)


def _options(schema: dict, where: str) -> list[tuple[Any, str]] | None:
    """The choices of an enum: ``enum`` (with legacy ``enumNames``) or ``oneOf``/``anyOf``."""
    if isinstance(schema.get("enum"), list):
        values = schema["enum"]
        names = schema.get("enumNames")
        labels = names if isinstance(names, list) and len(names) == len(values) else values
        options = list(zip(values, labels))
    else:
        listed = schema.get("oneOf", schema.get("anyOf"))
        if not isinstance(listed, list):
            return None
        options = []
        for item in listed:
            if not isinstance(item, dict) or "const" not in item:
                raise _invalid(f"{where} has a choice without a value")
            options.append((item["const"], item.get("title", item["const"])))
    if not options or len(options) > MAX_OPTIONS:
        raise _invalid(f"{where} has no choices or more than {MAX_OPTIONS}")
    if any(not isinstance(value, str) for value, _ in options):
        raise _invalid(f"{where} has a choice that is not text")
    return [(value, _text(label, 120)) for value, label in options]


def read_form(params: dict) -> tuple[str, list[Question]]:
    """The message and the questions of an elicitation/create request in form mode.

    Raises ReplyError -32602 for another mode or a schema outside what form mode
    allows: a flat object of primitive properties.
    """
    if params.get("mode", "form") != "form":
        raise ReplyError(-32602, "Gear Fifth does not support this elicitation mode")
    message = params.get("message")
    schema = params.get("requestedSchema")
    if not isinstance(message, str) or not isinstance(schema, dict):
        raise _invalid("it has no message or no requestedSchema")
    properties = schema.get("properties", {})
    if schema.get("type", "object") != "object" or not isinstance(properties, dict):
        raise _invalid("its schema is not an object of fields")
    if len(properties) > MAX_FIELDS:
        raise _invalid(f"it asks more than {MAX_FIELDS} questions")
    required = schema.get("required", [])
    if not isinstance(required, list):
        raise _invalid("its required list is not a list")
    questions = []
    for name, item in properties.items():
        where = f"the field {_text(name, 60)}"
        if not isinstance(item, dict):
            raise _invalid(f"{where} is not described")
        kind = item.get("type")
        if not isinstance(kind, str):
            raise _invalid(f"{where} has no type")
        question = Question(
            name=name,
            title=_text(item.get("title") or name, 120),
            description=_text(item.get("description") or "", 300),
            kind=kind,
            required=name in required,
            default=item.get("default"),
            rules={
                key: item[key]
                for key in ("minLength", "maxLength", "format", "minimum", "maximum")
                if key in item
            },
        )
        if kind == "string":
            options = _options(item, where)
            if options is not None:
                question.kind, question.options = "choice", options
        elif kind == "array":
            items = item.get("items")
            options = _options(items, where) if isinstance(items, dict) else None
            if options is None:
                raise _invalid(f"{where} is a list that is not a list of choices")
            question.kind, question.options = "choices", options
            question.rules = {key: item[key] for key in ("minItems", "maxItems") if key in item}
        elif kind not in {"number", "integer", "boolean"}:
            raise _invalid(f"{where} has the type {_text(kind, 40)}, which a form cannot hold")
        questions.append(question)
    return _message_lines(message), questions


# ------------------------------------------------------------------ asking


async def _ask_one(choose, server: str, question: Question, number: int, count: int, earlier):
    """One answer: the value, None when skipped, or Cancelled after Esc."""
    from .terminal_picker import Choice, Field, Picker

    title = f"{server} asks · {number} of {count}"
    notes = [("muted", question.description)] if question.description else []
    start = earlier if earlier is not None else question.default
    if question.kind in {"string", "number", "integer"}:
        if start is not None and not isinstance(start, (dict, list, bool)):
            notes.append(("muted", "Enter keeps the answer shown; Ctrl-U clears it."))
        box = Field(
            title,
            f"{question.title}: ",
            hint="required" if question.required else "optional; Enter skips it",
            allow_empty=True,
        )
        if start is not None and not isinstance(start, (dict, list, bool)):
            # A server's default as the screen shows it; Enter sends what was shown.
            box.text = _text(start, 4096) if earlier is None else str(start)
        box.set_status(notes)
        answers: list[Any] = [None]

        def submit(text: str) -> None:
            if not text:
                if question.required:
                    box.set_status([*notes, ("warning", f"{question.title} needs an answer.")])
                else:
                    box.close("\0skip")
                return
            value, problem = question.check(text)
            if problem:
                box.set_status([*notes, ("warning", problem)])
            else:
                answers[0] = value
                box.close(text)

        box.on_submit = submit
        typed = await choose(box)
        if typed is None:
            return Cancelled
        return None if typed == "\0skip" else answers[0]
    notes.append(("muted", "required" if question.required else "optional"))
    if question.kind in {"boolean", "choice"}:
        if question.kind == "boolean":
            options = [("yes", "Yes"), ("no", "No")]
            current = {True: "yes", False: "no"}.get(start)
        else:
            options = [(str(index), label) for index, (_, label) in enumerate(question.options)]
            values = [value for value, _ in question.options]
            current = str(values.index(start)) if start in values else None
        choices = [Choice(value, label) for value, label in options]
        if not question.required:
            choices.append(Choice("\0skip", "No answer"))
            # Without a default, Enter alone gives no answer, never the first choice.
            current = current if current is not None else "\0skip"
        picker = Picker(f"{title} · {question.title}", choices, current=current)
        picker.set_status(notes)
        chosen = await choose(picker)
        if chosen is None:
            return Cancelled
        if chosen == "\0skip":
            return None
        if question.kind == "boolean":
            return chosen == "yes"
        return question.options[int(chosen)][0]
    return await _ask_many(choose, title, question, notes, start)


async def _ask_many(choose, title: str, question: Question, notes, start):
    """A multi-select field: Enter on a choice marks or unmarks it, then Done."""
    from .terminal_picker import Choice, Picker

    values = [value for value, _ in question.options]
    marked = [value for value in (start if isinstance(start, list) else []) if value in values]
    low, high = question.rules.get("minItems"), question.rules.get("maxItems")
    problem = None
    cursor = "done"
    while True:
        choices = [
            Choice(str(index), ("[x] " if value in marked else "[ ] ") + label)
            for index, (value, label) in enumerate(question.options)
        ]
        choices.append(Choice("done", f"Done ({len(marked)} chosen)"))
        picker = Picker(f"{title} · {question.title}", choices, current=cursor)
        picker.set_status([*notes, *([("warning", problem)] if problem else [])])
        chosen = await choose(picker)
        if chosen is None:
            return Cancelled
        if chosen != "done":
            value = values[int(chosen)]
            marked = (
                [item for item in marked if item != value] if value in marked else marked + [value]
            )
            cursor, problem = chosen, None
            continue
        if not marked and not question.required:
            return None
        need = max(low if isinstance(low, int) else 0, 1 if question.required else 0)
        if len(marked) < need:
            problem = f"Choose at least {need}."
        elif isinstance(high, int) and len(marked) > high:
            problem = f"Choose at most {high}."
        else:
            return [value for value in values if value in marked]


class _Cancelled:
    """Esc in a field or a list: the question was closed without a choice."""


Cancelled = _Cancelled()


async def ask(choose, show, server: str, params: dict) -> dict:
    """Ask the user a server's form; the result of elicitation/create.

    ``choose`` opens a terminal_picker list or field (Terminal.choose) and ``show``
    writes a line to the conversation.
    """
    from .terminal_picker import Choice, Picker

    message, questions = read_form(params)
    show(f"MCP server {server} asks you (its words, not Gear Fifth's):")
    show("\n".join("│ " + line for line in message.split("\n")))
    needed = [q.title for q in questions if q.required]
    count = len(questions)
    if not questions:
        asked = "It asks for no answers, only whether you agree."
    elif len(needed) == count:
        asked = f"It asks for {count} answer{'s' if count != 1 else ''}, all required."
    elif not needed:
        asked = f"It asks for {count} answer{'s' if count != 1 else ''}, all optional."
    else:
        rest = count - len(needed)
        asked = f"It asks for {count} answers; required: {', '.join(needed)}; " + (
            "the other one is optional." if rest == 1 else f"the other {rest} are optional."
        )
    first = Picker(
        f"Answer MCP server {server}?",
        [Choice("answer", "a  Answer it"), Choice("decline", "d  Decline")],
        current="answer",
        hint="a or d",
        shortcuts={"a": "answer", "d": "decline"},
    )
    first.set_status(
        [
            ("muted", asked),
            ("muted", "Never give a password or a key here; Esc closes the question."),
        ]
    )
    chosen = await choose(first)
    if chosen is None:
        show(f"Closed the question of {server} without an answer.")
        return {"action": "cancel"}
    if chosen == "decline":
        show(f"Declined the question of {server}.")
        return {"action": "decline"}
    answers: dict[str, Any] = {}
    while True:
        for number, question in enumerate(questions, 1):
            value = await _ask_one(
                choose, server, question, number, len(questions), answers.get(question.name)
            )
            if value is Cancelled:
                show(f"Closed the question of {server}; nothing was sent.")
                return {"action": "cancel"}
            if value is None:
                answers.pop(question.name, None)
            else:
                answers[question.name] = value
        lines = [
            f"│ {q.title}: {q.shown(answers[q.name]) if q.name in answers else '(no answer)'}"
            for q in questions
        ]
        show(
            f"Your answers to {server}, not sent yet:" + ("\n" + "\n".join(lines) if lines else "")
        )
        review = Picker(
            f"Send these answers to {server}?",
            [
                Choice("send", "s  Send them"),
                Choice("change", "c  Change them"),
                Choice("decline", "d  Decline"),
            ],
            current="send",
            hint="s, c or d",
            shortcuts={"s": "send", "c": "change", "d": "decline"},
        )
        chosen = await choose(review)
        if chosen == "change":
            continue
        if chosen is None:
            show(f"Closed the question of {server}; nothing was sent.")
            return {"action": "cancel"}
        if chosen == "decline":
            show(f"Declined the question of {server}.")
            return {"action": "decline"}
        show(f"Sent your answers to {server}.")
        return {"action": "accept", "content": answers}


def handler(terminal, show):
    """The terminal's answer to elicitation/create, for McpTool.server_requests."""
    from .protocol import GearFifthError

    async def answer(connection, params: dict) -> dict:
        server = connection.name or "the server"
        if params.get("mode", "form") != "form":
            raise ReplyError(-32602, "Gear Fifth does not support this elicitation mode")
        connection.questions = getattr(connection, "questions", 0) + 1
        if connection.questions > MAX_QUESTIONS:
            if connection.questions == MAX_QUESTIONS + 1:
                show(
                    f"MCP server {server} asked more than {MAX_QUESTIONS} questions during one "
                    "use; Gear Fifth declined the others."
                )
            return {"action": "decline"}
        if getattr(getattr(terminal, "screen", None), "picker", None) is not None:
            # Another list is open, such as /mcp: the question cannot be shown on top
            # of it, so it is cancelled before any of it is shown.
            show(f"MCP server {server} asked a question that could not be shown now.")
            return {"action": "cancel"}
        try:
            return await ask(terminal.choose, show, server, params)
        except GearFifthError:
            # Another list is open: no one could see this question now.
            show(f"MCP server {server} asked a question that could not be shown now.")
            return {"action": "cancel"}

    return answer


def install(tools, terminal, show) -> None:
    """Let the full-screen terminal answer the servers' questions in this session.

    Called before any server starts; a server started later declares the capability.
    """
    entry = (handler(terminal, show), CAPABILITY)
    tools.mcp_requests = {"elicitation/create": entry}
    mcp = getattr(tools, "integrations", {}).get("mcp")
    if mcp is not None:
        mcp.server_requests["elicitation/create"] = entry
