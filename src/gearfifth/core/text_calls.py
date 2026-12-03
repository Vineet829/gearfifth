"""Tool calls that a model wrote as reply text in its own format, read back as calls.

Some servers pass a model's tool call through as text, in the format the model
was trained on, instead of returning it as a structured call. ``read_calls``
recognises four such formats and returns the calls with the text before them,
and a reply that is nothing but a call written as JSON. It adds nothing to any
request; the agent sends a recovered call down the same path as any other call
(argument checks, mode and policy, approval, journal). ``unread_call`` says why
a reply shaped as a call was not read, so that the model can be told, and
``StreamHold`` keeps a reply that may be a call off the screen while it streams.

Formats, each recognised strictly:

- ``hermes``: ``<tool_call>{"name": NAME, "arguments": {...}}</tool_call>``, the
  JSON object holding exactly those two keys (Hermes, and Qwen before 3.5).
- ``qwen_xml``: ``<tool_call><function=NAME><parameter=KEY>VALUE</parameter>...
  </function></tool_call>`` (Qwen3-Coder, Qwen 3.5 and later). A value loses one
  newline at each end, as the chat template writes them. It stays text when the
  schema allows only text or does not say; otherwise it is read as JSON, and
  ``True``/``False`` as booleans, as the template writes those; a value that does
  not read stays text, and the tool's argument check then names the problem.
- ``mistral``: ``[TOOL_CALLS]NAME[ARGS]{...}``, optionally with
  ``[CALL_ID]ID`` before ``[ARGS]``, one per call; or the older
  ``[TOOL_CALLS][{"name": NAME, "arguments": {...}}, ...]``.
- ``harmony`` (gpt-oss): ``<|start|>assistant<|channel|>commentary
  to=functions.NAME <|constrain|>json<|message|>{...}<|call|>``, with the
  recipient before or after the channel, ``analysis`` as the channel, and the
  constraint, the start header and ``<|call|>`` (a stop token that servers
  often leave out) optional. One call: the model waits for its result.
- ``json``: a reply that is, apart from white space, only a JSON call object, or
  a list of them, or one fenced code block holding only that. A call object is
  ``{"name": NAME, "arguments": {...}}``, with ``"parameters"`` instead of
  ``"arguments"`` too, the arguments as an object or as a JSON string of one,
  optionally inside ``{"type": "function", "function": {...}}``. No other key
  counts, and the arguments must fit the tool's schema: its required keys, no
  keys it does not list, and the types it gives. Small models write calls this
  way when their server's parser expects tags (Qwen 2.5 on Ollama does). This is
  safe because such a reply says nothing but "call this offered tool with these
  arguments", which is what a structured call says, and the call then passes the
  same checks, mode rules and approvals as one.

Rules shared by every format:

- Only complete calls count: a call cut off, or without its closing marker,
  stays text.
- The calls end the text; after the last one comes only white space. A model
  stops after a call to wait for the result, so text after a call is talk about
  the call, or a continuation as if a result had come.
- The text before the first call holds no tool-call markup of any kind, not
  even a closing marker or a marker of another format.
- A call inside a code block (after an unclosed ``` or ~~~ fence) or right
  after a backtick is an example, not a call.
- Every name is one of the offered tools; every call parses, or none is read.
- Arguments are a JSON object as written; nothing is repaired or guessed.
- Each call's argument text is at most ``MAX_TOOL_ARGUMENTS_BYTES``, as for a
  structured call, and nested at most ``MAX_ARGUMENT_DEPTH`` levels.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field

from gearfifth.providers.common import MAX_ARGUMENT_DEPTH, MAX_TOOL_ARGUMENTS_BYTES

FORMATS = ("hermes", "qwen_xml", "mistral", "harmony", "json")

# Every tool-call marker of the four formats, closing ones included, and those of
# other formats, which are never read. The first one in a text must open the calls.
_MARKUP = re.compile(
    r"</?tool_call>|</?function[=>]|</?parameter[=>]|\[TOOL_CALLS\]|\[ARGS\]|\[CALL_ID\]"
    r"|to=functions\.|<\|call\|>|<\|tool_call|<\|python_tag\|>|\[TOOL_REQUEST\]"
    r"|<\|tool_calls_section_begin\|>|<｜tool▁calls"
)
_HARMONY_HEAD = re.compile(
    r"(?:<\|start\|>assistant)?"
    r"(?:<\|channel\|>(?:commentary|analysis) to=functions\.(?P<after>[^\s<]{1,128})"
    r"|[ ]?to=functions\.(?P<before>[^\s<]{1,128})<\|channel\|>(?:commentary|analysis))"
    r"(?:[ ]?<\|constrain\|>json|[ ]json)?"
    r"<\|message\|>"
)
# The longest text a harmony header can have before its "to=functions.".
_HARMONY_LEAD = len("<|start|>assistant<|channel|>commentary ")
_FENCE = re.compile(r"^ {0,3}(?:```|~~~)", re.MULTILINE)
_NAME = re.compile(r"[^\s<>\[\]]{1,128}")
_CALL_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")
# A reply that is one fenced code block and nothing else.
_WHOLE_FENCE = re.compile(
    r"\A(?P<fence>```|~~~)[^\n`]*\n(?P<body>.*)\n {0,3}(?P=fence)\Z", re.DOTALL
)
# The markers that open a call in the four tagged formats.
_OPENING = re.compile(r"<tool_call>|\[TOOL_CALLS\]|to=functions\.|<\|start\|>|<\|channel\|>")
_OPENERS = ("<tool_call>", "[TOOL_CALLS]", "to=functions.", "<|start|>", "<|channel|>")
_FIRST_KEYS = ("name", "type", "function", "arguments", "parameters")
_KEY = re.compile(r'"((?:[^"\\]|\\.)*)("?)')
_VALUE = re.compile(r'\s*:\s*"((?:[^"\\]|\\.)*)("?)')
# Where a call written as JSON after some text may begin.
_JSON_START = re.compile(r"[\[{]")
# The line number before each line of a file read ("12: ") or a search ("path:12:").
_LINE_NUMBER = re.compile(r"^(?:[0-9]+: |[^\n:]{1,4096}:[0-9]+:)", re.MULTILINE)


def _no_constant(_name: str):
    raise ValueError("NaN and Infinity are not JSON")


_DECODER = json.JSONDecoder(parse_constant=_no_constant)


@dataclass(frozen=True)
class Unread:
    """A reply shaped as a tool call that was not read: ``reason`` in plain words,
    or the ``call`` (``name`` and ``arguments``) when its tool or arguments are what
    is wrong, for the agent's own message about a wrong call."""

    reason: str = ""
    call: dict | None = None


@dataclass(frozen=True)
class Recovered:
    """Calls read from a text: ``calls`` hold ``name`` and ``arguments``;
    ``text`` is the text before them, without trailing white space; ``markup``
    holds the exact text of each call."""

    format: str
    calls: list[dict] = field(default_factory=list)
    text: str = ""
    markup: list[str] = field(default_factory=list)


class _NotACall(Exception):
    """The text does not hold complete calls in this format."""


def has_markup(text: str) -> bool:
    """True when ``text`` holds any tool-call marker this module knows."""
    return _MARKUP.search(text) is not None


def read_calls(text: str, tools: Mapping[str, dict]) -> Recovered | None:
    """The calls that end ``text``, or None when it holds none by the rules above.

    ``tools`` maps each tool offered in the request to its input schema. Never
    raises for any text.
    """
    if not isinstance(text, str) or not tools:
        return None
    bare = _bare(text)
    if bare is not None:
        try:
            return Recovered("json", _json_calls(bare, tools), "", [bare])
        except (_NotACall, ValueError, RecursionError):
            pass  # Maybe a format that starts with "[", such as Mistral's.
    first = _MARKUP.search(text)
    if first is None:
        return None
    marker = first.group()
    try:
        if marker == "<tool_call>":
            start, found = first.start(), _tagged_calls(text, first.start(), tools)
        elif marker == "[TOOL_CALLS]":
            start, found = first.start(), _mistral_calls(text, first.start(), tools)
        elif marker == "to=functions.":
            start, found = _harmony_call(text, first.start(), tools)
        else:
            return None
    except (_NotACall, ValueError, RecursionError):
        return None
    format_name = found[0][0]
    if any(kind != format_name for kind, _, _ in found):
        return None
    before = text[:start]
    if before.endswith("`") or len(_FENCE.findall(before)) % 2:
        return None
    return Recovered(
        format_name,
        [{"name": name, "arguments": arguments} for _, (name, arguments), _ in found],
        before.rstrip(),
        [markup for _, _, markup in found],
    )


def unread_call(text: str, tools: Mapping[str, dict]) -> Unread | None:
    """Why ``text``, shaped as a tool call, was not read; None when it is not shaped as
    one, when it reads, or when its call is an example in a code block or after a
    backtick. Never raises for any text."""
    if not isinstance(text, str) or not tools or read_calls(text, tools) is not None:
        return None
    try:
        return _unread(text, tools)
    except (ValueError, RecursionError):
        return None


def quoted(markup: Iterable[str], sources: Iterable[str]) -> bool:
    """True when any call's text appears in one of ``sources``, white space aside.

    A model that repeats a call it found in a file, a command's output or the
    user's message is quoting it, not making it. Sources are also compared
    without the line numbers that file reads (``12: ``) and searches
    (``path:12:``) put before each line.
    """
    calls = [" ".join(text.split()) for text in markup]
    calls = [text for text in calls if text]
    if not calls:
        return False
    for source in sources:
        if isinstance(source, str) and source:
            for form in (source, _LINE_NUMBER.sub("", source)):
                flat = " ".join(form.split())
                if any(text in flat for text in calls):
                    return True
    return False


def _skip_space(text: str, index: int) -> int:
    while index < len(text) and text[index].isspace():
        index += 1
    return index


def _expect(text: str, index: int, token: str) -> int:
    if not text.startswith(token, index):
        raise _NotACall
    return index + len(token)


def _too_deep(value) -> bool:
    stack = [(value, 0)]
    while stack:
        item, depth = stack.pop()
        if isinstance(item, (dict, list)):
            if depth + 1 > MAX_ARGUMENT_DEPTH:
                return True
            children = item.values() if isinstance(item, dict) else item
            stack.extend((child, depth + 1) for child in children)
    return False


def _json_at(text: str, index: int):
    """The JSON value at ``index`` and the index after it; bounded like a structured call."""
    value, end = _DECODER.raw_decode(text, index)
    if len(text[index:end].encode()) > MAX_TOOL_ARGUMENTS_BYTES or _too_deep(value):
        raise _NotACall
    return value, end


def _offered(name, tools: Mapping[str, dict]) -> str:
    if not isinstance(name, str) or name not in tools:
        raise _NotACall
    return name


def _tagged_calls(text: str, index: int, tools: Mapping[str, dict]) -> list:
    """One or more ``<tool_call>`` blocks, JSON (hermes) or XML (qwen_xml), to the end."""
    found = []
    while True:
        start = index
        index = _skip_space(text, _expect(text, index, "<tool_call>"))
        if text.startswith("<function=", index):
            call, index = _qwen_xml_call(text, index, tools)
            kind = "qwen_xml"
        else:
            value, index = _json_at(text, index)
            if not isinstance(value, dict) or set(value) != {"name", "arguments"}:
                raise _NotACall
            if not isinstance(value["arguments"], dict):
                raise _NotACall
            call, kind = (_offered(value["name"], tools), value["arguments"]), "hermes"
        index = _expect(text, _skip_space(text, index), "</tool_call>")
        found.append((kind, call, text[start:index]))
        index = _skip_space(text, index)
        if index == len(text):
            return found
        if not text.startswith("<tool_call>", index):
            raise _NotACall


def _qwen_xml_call(text: str, index: int, tools: Mapping[str, dict]):
    index = _expect(text, index, "<function=")
    end = text.find(">", index)
    if end < 0 or not _NAME.fullmatch(text, index, end):
        raise _NotACall
    name = _offered(text[index:end], tools)
    body = index = end + 1
    raw: dict[str, str] = {}
    while True:
        index = _skip_space(text, index)
        if text.startswith("</function>", index):
            break
        index = _expect(text, index, "<parameter=")
        end = text.find(">", index)
        if end < 0 or not _NAME.fullmatch(text, index, end):
            raise _NotACall
        key = text[index:end]
        close = text.find("</parameter>", end + 1)
        if close < 0 or key in raw:
            raise _NotACall
        value = text[end + 1 : close]
        value = value[1:] if value.startswith("\n") else value
        raw[key] = value[:-1] if value.endswith("\n") else value
        index = close + len("</parameter>")
    if len(text[body:index].encode()) > MAX_TOOL_ARGUMENTS_BYTES:
        raise _NotACall
    schema = tools[name]
    properties = schema.get("properties") if isinstance(schema, dict) else None
    properties = properties if isinstance(properties, dict) else {}
    arguments = {key: _typed(value, properties.get(key)) for key, value in raw.items()}
    return (name, arguments), index + len("</function>")


def _types(rule, depth: int = 0) -> set[str] | None:
    """The JSON types a parameter schema allows, or None when it does not say."""
    if not isinstance(rule, dict) or depth > 8:
        return None
    kind = rule.get("type")
    if isinstance(kind, str):
        return {kind}
    if isinstance(kind, list) and kind and all(isinstance(item, str) for item in kind):
        return set(kind)
    for key in ("anyOf", "oneOf"):
        branches = rule.get(key)
        if isinstance(branches, list) and branches:
            union: set[str] = set()
            for branch in branches:
                types = _types(branch, depth + 1)
                if types is None:
                    return None
                union |= types
            return union
    return None


def _json_type(value) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, int):
        return "integer"
    if isinstance(value, float):
        return "number"
    if isinstance(value, list):
        return "array"
    return "object" if isinstance(value, dict) else "string"


def _typed(value: str, rule):
    """A qwen_xml parameter value, read by its schema type; see the module notes."""
    allowed = _types(rule)
    if allowed is None or allowed == {"string"}:
        return value
    if "boolean" in allowed and value.strip() in ("True", "False"):
        return value.strip() == "True"
    try:
        decoded = _DECODER.decode(value)
    except (ValueError, RecursionError):
        return value
    if _too_deep(decoded):
        return value
    kind = _json_type(decoded)
    if kind == "string":
        return value
    if "string" not in allowed or kind in allowed or kind == "integer" and "number" in allowed:
        return decoded
    return value


def _mistral_calls(text: str, index: int, tools: Mapping[str, dict]) -> list:
    """``[TOOL_CALLS]`` segments to the end of the text."""
    found = []
    while True:
        start = index
        index = _expect(text, index, "[TOOL_CALLS]")
        head = _skip_space(text, index)
        if head < len(text) and text[head] in "[{":
            # Older tokenizers: one JSON list of call objects, or a single object.
            value, index = _json_at(text, head)
            items = value if isinstance(value, list) else [value]
            if not items:
                raise _NotACall
            calls = []
            for item in items:
                if (
                    not isinstance(item, dict)
                    or not {"name", "arguments"} <= set(item) <= {"name", "arguments", "id"}
                    or not isinstance(item["arguments"], dict)
                    or not isinstance(item.get("id", ""), str)
                ):
                    raise _NotACall
                calls.append((_offered(item["name"], tools), item["arguments"]))
            markup = text[start:index]
            found.extend(("mistral", call, markup) for call in calls)
        else:
            end = text.find("[", index)
            if end < 0 or not _NAME.fullmatch(text, index, end):
                raise _NotACall
            name = _offered(text[index:end], tools)
            index = end
            if text.startswith("[CALL_ID]", index):
                index += len("[CALL_ID]")
                end = text.find("[", index)
                if end < 0 or not _CALL_ID.fullmatch(text, index, end):
                    raise _NotACall
                index = end
            index = _skip_space(text, _expect(text, index, "[ARGS]"))
            arguments, index = _json_at(text, index)
            if not isinstance(arguments, dict):
                raise _NotACall
            found.append(("mistral", (name, arguments), text[start:index]))
        index = _skip_space(text, index)
        if index == len(text):
            return found
        if not text.startswith("[TOOL_CALLS]", index):
            raise _NotACall


def _harmony_call(text: str, marker: int, tools: Mapping[str, dict]):
    """The one harmony call whose header holds the ``to=functions.`` at ``marker``."""
    for start in range(max(0, marker - _HARMONY_LEAD), marker + 1):
        head = _HARMONY_HEAD.match(text, start)
        if head is None:
            continue
        group = "after" if head.group("after") is not None else "before"
        if head.start(group) != marker + len("to=functions."):
            continue
        name = _offered(head.group(group), tools)
        arguments, index = _json_at(text, _skip_space(text, head.end()))
        if not isinstance(arguments, dict):
            raise _NotACall
        index = _skip_space(text, index)
        if text.startswith("<|call|>", index):
            index += len("<|call|>")
        markup = text[start:index]
        if _skip_space(text, index) != len(text):
            raise _NotACall
        return start, [("harmony", (name, arguments), markup)]
    raise _NotACall


def _bare(text: str) -> str | None:
    """The JSON text of a reply that is only a JSON value, or one fenced block of one."""
    stripped = text.strip()
    fenced = _WHOLE_FENCE.match(stripped)
    if fenced is not None:
        stripped = fenced.group("body").strip()
    return stripped if stripped[:1] in ("{", "[") else None


def _shape(item) -> tuple[object, object]:
    """The name and the arguments of a call object in an accepted shape."""
    if not isinstance(item, dict):
        raise _NotACall
    if set(item) == {"type", "function"} and item["type"] == "function":
        item = item["function"]
        if not isinstance(item, dict):
            raise _NotACall
    if set(item) == {"name", "arguments"}:
        arguments = item["arguments"]
    elif set(item) == {"name", "parameters"}:
        arguments = item["parameters"]
    else:
        raise _NotACall
    if isinstance(arguments, str):
        text = arguments.strip()
        arguments, end = _json_at(text, 0)
        if end != len(text):
            raise _NotACall
    if not isinstance(arguments, dict):
        raise _NotACall
    return item["name"], arguments


def _fits(arguments: dict, schema) -> bool:
    """Whether arguments have the schema's required keys, no others, and its types."""
    if not isinstance(schema, dict):
        return True
    properties = schema.get("properties")
    properties = properties if isinstance(properties, dict) else None
    required = schema.get("required")
    required = required if isinstance(required, list) else []
    if any(key not in arguments for key in required):
        return False
    if properties is None:
        return schema.get("additionalProperties") is not False or not arguments
    for key, value in arguments.items():
        if key not in properties:
            if schema.get("additionalProperties") is True:
                continue
            return False
        allowed = _types(properties[key])
        if allowed is None:
            continue
        kind = _json_type(value)
        if kind in allowed or kind == "integer" and "number" in allowed:
            continue
        # An optional argument may be null, as the argument check accepts.
        if not (value is None and key not in required):
            return False
    return True


def _json_calls(bare: str, tools: Mapping[str, dict]) -> list[dict]:
    """The calls of a bare JSON reply, every one offered and fitting, or raise."""
    value, end = _json_at(bare, 0)
    if end != len(bare):
        raise _NotACall
    items = value if isinstance(value, list) else [value]
    if not items:
        raise _NotACall
    calls = []
    for item in items:
        name, arguments = _shape(item)
        name = _offered(name, tools)
        if not _fits(arguments, tools[name]):
            raise _NotACall
        calls.append({"name": name, "arguments": arguments})
    return calls


def _call_shaped(value) -> bool:
    """A JSON value that a model meant as one or more calls, right or wrong."""
    items = value if isinstance(value, list) and value else [value]
    for item in items:
        if not isinstance(item, dict):
            return False
        inner = item.get("function") if isinstance(item.get("function"), dict) else item
        if "name" not in inner or not {"arguments", "parameters"} & set(inner):
            return False
    return True


def _first_call(value) -> dict | None:
    """The first call of a call-shaped value whose tool or arguments may be wrong."""
    item = value[0] if isinstance(value, list) and value else value
    try:
        name, arguments = _shape(item)
    except (_NotACall, ValueError, RecursionError):
        return None
    return {"name": name, "arguments": arguments}


def _extra_keys(value) -> str:
    """What is wrong with a call object that ``_shape`` refused."""
    item = value[0] if isinstance(value, list) and value else value
    inner = item.get("function") if isinstance(item.get("function"), dict) else item
    keys = set(inner) - {"name", "arguments", "parameters"}
    if inner is not item:
        keys |= set(item) - {"type", "function"}
        if item.get("type") not in (None, "function"):
            return 'its "type" must be "function"'
    if {"arguments", "parameters"} <= set(inner):
        return 'it has both "arguments" and "parameters"; use "arguments" only'
    if keys:
        names = ", ".join(json.dumps(key, ensure_ascii=False) for key in sorted(keys)[:8])
        return f'it has keys other than "name" and "arguments": {names}'
    return 'its "arguments" must be one JSON object'


def _unread(text: str, tools: Mapping[str, dict]) -> Unread | None:
    after_call = "the reply went on after the call; send the call alone as the whole reply"
    bare = _bare(text)
    if bare is not None:
        try:
            value, end = _DECODER.raw_decode(bare, 0)
        except json.JSONDecodeError as error:
            if not re.match(r'[\[\s]*\{\s*"(?:name|type|function)"\s*:', bare):
                return None
            return Unread(
                f"the call is not valid JSON: {error.msg} at line {error.lineno} "
                f"column {error.colno}"
            )
        if not _call_shaped(value):
            return None
        if end != len(bare):
            return Unread(after_call)
        call = _first_call(value)
        if call is None:
            return Unread(_extra_keys(value))
        return Unread("", call)
    # A call to an offered tool written as JSON after some text, outside any code
    # block, that ends the reply. The first such place counts.
    stripped = text.strip()
    if not stripped.endswith(("}", "]")):
        return _tagged_problem(text, tools)
    # A call is at most MAX_TOOL_ARGUMENTS_BYTES long, so it starts near the end.
    window = max(0, len(stripped) - MAX_TOOL_ARGUMENTS_BYTES - 4096)
    for match in list(_JSON_START.finditer(stripped, window))[:200]:
        start = match.start()
        try:
            value, end = _DECODER.raw_decode(stripped, start)
        except json.JSONDecodeError:
            continue
        if end != len(stripped):
            continue
        call = _first_call(value) if _call_shaped(value) else None
        before = stripped[:start]
        if (
            call is None
            or call["name"] not in tools
            or before.rstrip().endswith("`")
            or len(_FENCE.findall(before)) % 2
        ):
            return None
        return Unread(
            "there was text before the call; send the call alone as the whole reply", call
        )
    return _tagged_problem(text, tools)


def _tagged_problem(text: str, tools: Mapping[str, dict]) -> Unread | None:
    """Why a tagged call (``<tool_call>`` and the other formats' markers) did not read."""
    after_call = "the reply went on after the call; send the call alone as the whole reply"
    first = _MARKUP.search(text)
    if first is None:
        return None
    before = text[: first.start()]
    # A marker inside a sentence is talk about the format, not a call.
    if before.rsplit("\n", 1)[-1].strip() or len(_FENCE.findall(before)) % 2:
        return None
    if first.group() == "<tool_call>":
        try:
            value, end = _DECODER.raw_decode(text, _skip_space(text, first.end()))
        except json.JSONDecodeError:
            value = end = None
        if isinstance(value, dict) and "name" in value:
            call = _first_call(value)
            rest = text[end:].strip()
            if call is not None and call["name"] not in tools:
                return Unread("", call)
            if rest.startswith("</tool_call>") and rest[len("</tool_call>") :].strip():
                return Unread(after_call)
    return Unread(
        "write a tool call complete and at the end of the reply, naming an offered tool, "
        "with its arguments as one JSON object"
    )


def _may_be_value(rest: str, complete) -> bool:
    """Whether ``rest``, the text after a first key, can still give that key a value
    that ``complete(value)`` accepts, or a prefix of one while ``complete`` is None."""
    if not rest.strip() or rest.strip() == ":":
        return bool(re.fullmatch(r"\s*:?\s*", rest))
    value = _VALUE.match(rest)
    if value is None:
        return False
    return complete(value.group(1), bool(value.group(2)))


def may_be_bare_call(text: str, tools: Iterable[str]) -> bool:
    """Whether ``text``, a reply as streamed so far, may still become a call written
    as bare JSON (``json`` above). It looks only at the start: the opening brace, an
    optional list and code fence, the first key, and the tool it names."""
    names = set(tools)
    body = text.lstrip()
    if len(body) > MAX_TOOL_ARGUMENTS_BYTES + 4096:
        return False
    if body.startswith(("```", "~~~")) or body in ("`", "``", "~", "~~"):
        newline = body.find("\n")
        info = (body[3:] if newline < 0 else body[3:newline]).strip()
        if info and not "json".startswith(info) and info != "json":
            return False
        if newline < 0:
            return True
        body = body[newline + 1 :].lstrip()
    if body.startswith("["):
        body = body[1:].lstrip()
    if not body:
        return True
    if body[0] != "{":
        return False
    rest = body[1:].lstrip()
    if not rest:
        return True
    key = _KEY.match(rest)
    if key is None:
        return False
    name, closed = key.group(1), bool(key.group(2))
    if not closed:
        return any(first.startswith(name) for first in _FIRST_KEYS)
    rest = rest[key.end() :]
    if name == "name":
        return _may_be_value(
            rest,
            lambda value, done: (
                value in names if done else any(tool.startswith(value) for tool in names)
            ),
        )
    if name == "type":
        return _may_be_value(
            rest, lambda value, done: value == "function" if done else "function".startswith(value)
        )
    return name in _FIRST_KEYS


class StreamHold:
    """How much of a streaming reply can be shown: text that may still become a tool
    call written as text is held until the reply ends, or until it no longer can be
    one. A reply that may be a bare JSON call is held from its start; a tagged call
    from its opening marker outside a code block; a marker that is only beginning
    at the end of the text, such as ``<tool_``, until the next piece shows."""

    def __init__(self, tools: Iterable[str]):
        self.tools = set(tools)
        self.text = ""
        self.shown = 0
        self._bare = True  # the reply may still be a bare JSON call
        self._scan = 0  # where to look for an opening marker next
        self._held_at: int | None = None

    def add(self, piece: str) -> str:
        """Take the next streamed piece; return the text that can be shown now."""
        self.text += piece
        limit = self._limit()
        shown, self.shown = self.text[self.shown : limit], max(self.shown, limit)
        return shown

    def rest(self) -> str:
        """The text held back so far."""
        return self.text[self.shown :]

    def _limit(self) -> int:
        if self._held_at is not None:
            return self._held_at
        if self._bare:
            if self.shown == 0 and may_be_bare_call(self.text, self.tools):
                return 0
            self._bare = False
        text = self.text
        for opening in _OPENING.finditer(text, self._scan):
            before = text[: opening.start()]
            if not before.endswith("`") and not len(_FENCE.findall(before)) % 2:
                self._held_at = max(self.shown, opening.start())
                return self._held_at
        self._scan = max(self._scan, len(text) - 16)
        limit = len(text)
        for opener in _OPENERS:
            for size in range(min(len(opener) - 1, len(text)), 0, -1):
                if text.endswith(opener[:size]):
                    limit = min(limit, len(text) - size)
                    break
        return max(self.shown, limit)
