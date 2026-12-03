"""Language-specific bounded line scanners for the repository map.

Patterns identify signatures, not complete syntax trees; all output is heuristic.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import TypeVar

CheckCancel = Callable[[], None]
Item = TypeVar("Item")


def checked(items: Iterable[Item], check_cancel: CheckCancel | None) -> Iterable[Item]:
    """Checkpoint map work every 128 items and when an iteration finishes.

    The callback raises on cancellation. Without one, return the original iterable
    so standalone scanners do not pay for a wrapper around every source line.
    """
    return items if check_cancel is None else _checked(items, check_cancel)


def _checked(items: Iterable[Item], check_cancel: CheckCancel) -> Iterator[Item]:
    check_cancel()
    for index, item in enumerate(items):
        if index and index % 128 == 0:
            check_cancel()
        yield item
    check_cancel()


MAX_SIGNATURE_CHARS = 100
LANGUAGES = {
    "rs": "RUST",
    "py": "PYTHON",
    "pyi": "PYTHON",
    **{suffix: "SCRIPT" for suffix in ("js", "jsx", "mjs", "cjs", "ts", "tsx", "mts", "cts")},
    "go": "GO",
    **{suffix: "JVM" for suffix in ("java", "kt", "kts", "scala")},
    "cs": "CSHARP",
    "rb": "RUBY",
    "php": "PHP",
    "swift": "SWIFT",
    **{suffix: "C" for suffix in ("c", "h", "cc", "cpp", "cxx", "hh", "hpp", "hxx")},
}
NOT_NAMES = {
    "if",
    "for",
    "while",
    "switch",
    "catch",
    "return",
    "function",
    "else",
    "do",
    "try",
    "with",
    "new",
    "sizeof",
    "await",
}

PATTERNS = {
    "RUST": [
        re.compile(
            '^\\s*(?:pub(?:\\([^)]*\\))?\\s+)?(?:(?:const|async|unsafe|extern(?:\\s+"[^"]*")?)\\s+)*fn\\s+(?P<name>[A-Za-z_]\\w*)'
        ),
        re.compile(
            "^\\s*(?:pub(?:\\([^)]*\\))?\\s+)?(?:struct|enum|trait|union|type|mod)\\s+(?P<name>[A-Za-z_]\\w*)"
        ),
        re.compile(
            "^\\s*(?:pub(?:\\([^)]*\\))?\\s+)?(?:const|static)\\s+(?:mut\\s+)?(?P<name>[A-Za-z_]\\w*)\\s*:"
        ),
        re.compile("^\\s*macro_rules!\\s*(?P<name>[A-Za-z_]\\w*)"),
    ],
    "PYTHON": [
        re.compile("^\\s*(?:async\\s+)?def\\s+(?P<name>[A-Za-z_]\\w*)"),
        re.compile("^\\s*class\\s+(?P<name>[A-Za-z_]\\w*)"),
    ],
    "SCRIPT": [
        re.compile(
            "^\\s*(?:export\\s+)?(?:default\\s+)?(?:async\\s+)?function\\s*\\*?\\s*(?P<name>[A-Za-z_$][\\w$]*)"
        ),
        re.compile(
            "^\\s*(?:export\\s+)?(?:default\\s+)?(?:abstract\\s+)?class\\s+(?P<name>[A-Za-z_$][\\w$]*)"
        ),
        re.compile(
            "^\\s*(?:export\\s+)?(?:declare\\s+)?(?:interface|enum|namespace)\\s+(?P<name>[A-Za-z_$][\\w$]*)"
        ),
        # A type alias names its type before = or <; `type X,` in an import list does not.
        re.compile(
            "^\\s*(?:export\\s+)?(?:declare\\s+)?type\\s+(?P<name>[A-Za-z_$][\\w$]*)\\s*[=<]"
        ),
        re.compile(
            "^\\s*(?:export\\s+)?(?:const|let|var)\\s+(?P<name>[A-Za-z_$][\\w$]*)\\s*(?::[^=]*)?=\\s*(?:async\\s+)?(?:function\\b|\\([^)]*\\)\\s*(?::[^=]*)?=>|[A-Za-z_$][\\w$]*\\s*=>)"
        ),
        # A top-level binding whose value opens a body, such as a call, object or array.
        re.compile(
            "^(?:export\\s+)?(?:const|let|var)\\s+(?P<name>[A-Za-z_$][\\w$]*)\\s*(?::[^=]*)?=.*[({\\[]\\s*$"
        ),
        re.compile(
            "^\\s+(?:(?:public|private|protected|static|async|readonly|override|get|set)\\s+)*(?P<name>[A-Za-z_$][\\w$]*)\\s*\\([^)]*\\)\\s*(?::[^{]*)?\\{\\s*$"
        ),
    ],
    "GO": [
        re.compile("^func\\s+(?:\\([^)]*\\)\\s*)?(?P<name>[A-Za-z_]\\w*)"),
        re.compile("^type\\s+(?P<name>[A-Za-z_]\\w*)\\b"),
    ],
    "JVM": [
        re.compile(
            "^\\s*(?:@\\w+(?:\\([^)]*\\))?\\s+)*(?:(?:public|private|protected|internal|static|final|abstract|sealed|open|data|inner|enum|annotation|value|case)\\s+)*(?:class|interface|enum|record|object|trait)\\s+(?P<name>[A-Za-z_]\\w*)"
        ),
        re.compile(
            "^\\s*(?:(?:public|private|protected|internal|override|open|suspend|inline|operator|infix|tailrec|abstract|final)\\s+)*(?:fun|def)\\s+(?:<[^>]*>\\s*)?(?:[A-Za-z_][\\w<>, ]*\\.)?(?P<name>[A-Za-z_]\\w*)"
        ),
        re.compile(
            "^\\s+(?:(?:public|private|protected|static|final|abstract|synchronized|native|default)\\s+)+(?:<[^>]*>\\s+)?[\\w<>\\[\\],.? ]+?\\s+(?P<name>[A-Za-z_]\\w*)\\s*\\("
        ),
    ],
    "CSHARP": [
        re.compile(
            "^\\s*(?:(?:public|private|protected|internal|static|sealed|abstract|partial|readonly|ref|unsafe|new)\\s+)*(?:class|interface|enum|struct|record|namespace)\\s+(?P<name>[A-Za-z_][\\w.]*)"
        ),
        re.compile(
            "^\\s+(?:(?:public|private|protected|internal|static|virtual|override|abstract|async|sealed|extern|unsafe|new|partial)\\s+)+[\\w<>\\[\\],.? ]+?\\s+(?P<name>[A-Za-z_]\\w*)\\s*[(<]"
        ),
    ],
    "RUBY": [
        re.compile("^\\s*def\\s+(?:self\\.)?(?P<name>[A-Za-z_]\\w*[?!=]?)"),
        re.compile("^\\s*(?:class|module)\\s+(?P<name>[A-Z]\\w*(?:::[A-Z]\\w*)*)"),
    ],
    "PHP": [
        re.compile(
            "^\\s*(?:(?:public|private|protected|static|final|abstract)\\s+)*function\\s+&?(?P<name>[A-Za-z_]\\w*)"
        ),
        re.compile(
            "^\\s*(?:(?:abstract|final|readonly)\\s+)*(?:class|interface|trait|enum)\\s+(?P<name>[A-Za-z_]\\w*)"
        ),
    ],
    "SWIFT": [
        re.compile(
            "^\\s*(?:(?:@\\w+|public|private|internal|fileprivate|open|static|class|final|override|mutating|nonmutating|convenience|required)\\s+)*func\\s+(?P<name>[A-Za-z_]\\w*)"
        ),
        re.compile(
            "^\\s*(?:(?:public|private|internal|fileprivate|open|final|indirect)\\s+)*(?:class|struct|enum|protocol|extension|actor)\\s+(?P<name>[A-Za-z_]\\w*)"
        ),
    ],
    "C": [
        re.compile(
            "^\\s*(?:typedef\\s+)?(?:struct|class|enum(?:\\s+class)?|union|namespace)\\s+(?P<name>[A-Za-z_]\\w*)\\s*(?:[{:]|$)"
        ),
        re.compile(
            "^[A-Za-z_][\\w:<>,\\*&\\s]*?[\\s\\*&](?P<name>[A-Za-z_~][\\w:~]*)\\s*\\([^;]*$"
        ),
        re.compile("^#\\s*define\\s+(?P<name>[A-Za-z_]\\w*)"),
    ],
}


@dataclass(frozen=True)
class Definition:
    name: str
    line: int
    signature: str


def language(path: str) -> str | None:
    return LANGUAGES.get(Path(path).suffix.lstrip(".").lower())


def supported(path: str) -> bool:
    return language(path) is not None


def source_lines(text: str) -> list[str]:
    lines = text.split("\n")
    if lines[-1] == "":
        lines.pop()
    return [line.removesuffix("\r") for line in lines]


def definitions(
    path: str, text: str, *, check_cancel: CheckCancel | None = None
) -> list[Definition]:
    patterns = PATTERNS.get(language(path), ())
    found = []
    for index, line in enumerate(checked(source_lines(text), check_cancel), 1):
        match = next((match for pattern in patterns if (match := pattern.search(line))), None)
        if not match:
            continue
        name = match.group("name").rsplit("::", 1)[-1]
        if name in NOT_NAMES:
            continue
        signature = line.strip().removesuffix("{").rstrip()
        if len(signature) > MAX_SIGNATURE_CHARS:
            signature = signature[:MAX_SIGNATURE_CHARS] + "…"
        found.append(Definition(name, index, signature))
    return found


def _indent(value: str) -> int:
    return len(value.encode()) - len(value.lstrip().encode())


class Outline:
    """One file's definitions and line depths, for repeated enclosing lookups."""

    def __init__(self, path: str, text: str):
        self.lines = source_lines(text) if supported(path) else []
        self.definitions = definitions(path, text) if self.lines else []
        self.depths, depth = [], 0
        for value in self.lines:
            # A line's depth is the indentation of the nearest code line at or above it.
            depth = _indent(value) if value.strip() else depth
            self.depths.append(depth)

    def enclosing(self, line: int) -> Definition | None:
        if not 1 <= line <= len(self.lines):
            return None
        depth = self.depths[line - 1]
        return next(
            (
                definition
                for definition in reversed(self.definitions)
                if definition.line <= line
                and (definition.line == line or _indent(self.lines[definition.line - 1]) < depth)
            ),
            None,
        )


def enclosing(path: str, text: str, line: int) -> Definition | None:
    return Outline(path, text).enclosing(line)


def documentation(
    path: str, text: str, found: list[Definition], *, check_cancel: CheckCancel | None = None
) -> list[str]:
    lang = language(path)
    lines = source_lines(text)
    prefixes = (
        ["#"]
        if lang in {"PYTHON", "RUBY"}
        else ["//"]
        if lang == "GO"
        else ["///", "//!", "//", "/**", "/*", "*/", "*"]
    )
    attribute = (
        "#["
        if lang == "RUST"
        else "["
        if lang == "CSHARP"
        else "@"
        if lang in {"PYTHON", "SCRIPT", "JVM", "PHP", "SWIFT"}
        else None
    )
    result = []
    for definition in checked(found, check_cancel):
        comments = []
        # Walk by index: copying the preceding lines for every declaration makes
        # dense files quadratic even when the first preceding line is not a comment.
        for index in checked(range(definition.line - 2, -1, -1), check_cancel):
            if len(comments) >= 20:
                break
            trimmed = lines[index].strip()
            prefix = next((prefix for prefix in prefixes if trimmed.startswith(prefix)), None)
            if prefix is not None:
                comment = trimmed[len(prefix) :]
                while comment.endswith("*/"):
                    comment = comment[:-2]
                comments.append(comment.strip())
            elif attribute and trimmed.startswith(attribute):
                continue
            else:
                break
        comments.reverse()
        if lang == "PYTHON":
            remaining = checked(
                (lines[index] for index in range(definition.line, len(lines))), check_cancel
            )
            first = next((value.strip() for value in remaining if value.strip()), "")
            quote = next((quote for quote in ('"""', "'''") if first.startswith(quote)), None)
            if quote:
                first = first[len(quote) :]
                if quote in first:
                    comments.append(first.split(quote, 1)[0])
                else:
                    comments.append(first)
                    for _, line in zip(range(20), remaining):
                        line = line.strip()
                        comments.append(line.split(quote, 1)[0])
                        if quote in line:
                            break
        result.append(" ".join(comments))
    return result


IDENTIFIERS = re.compile(r"[A-Za-z0-9_$]+")


def identifiers(text: str):
    # Keep large source scans incremental: findall holds the GIL while building
    # its result list, whereas callers can checkpoint between yielded matches.
    names = (
        IDENTIFIERS.findall(text)
        if len(text) <= 64 * 1024
        else (match.group() for match in IDENTIFIERS.finditer(text))
    )
    return (name for name in names if not name[0].isdigit())
