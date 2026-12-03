"""Code split into coloured pieces with Pygments, which Gear Fifth already uses.

No Qt here. Each line is a list of (text, role) pairs; the window gives each role
a colour. Pygments only reads the text and never runs it. Code with an unknown
language, or a very long block, is plain text.
"""

from __future__ import annotations

from pygments.lexers import get_lexer_by_name
from pygments.token import Comment, Error, Generic, Keyword, Literal, Name, Number, Operator
from pygments.token import String as StringToken
from pygments.util import ClassNotFound

# Longer code is shown without colours, so a huge block stays quick to draw.
HIGHLIGHT_CHARACTERS = 120_000
ROLES = (
    (Comment, "comment"),
    (StringToken, "string"),
    (Number, "number"),
    (Literal, "string"),
    (Keyword, "keyword"),
    (Name.Builtin, "builtin"),
    (Name.Function, "function"),
    (Name.Class, "type"),
    (Name.Decorator, "decorator"),
    (Name.Tag, "keyword"),
    (Name.Attribute, "function"),
    (Name.Variable, "variable"),
    (Operator, "operator"),
    (Generic.Inserted, "added"),
    (Generic.Deleted, "removed"),
    (Generic.Heading, "keyword"),
    (Error, None),
)
ALIASES = {"py": "python", "sh": "bash", "shell": "bash", "zsh": "bash", "js": "javascript"}


def role(kind) -> str | None:
    for parent, name in ROLES:
        if kind in parent:
            return name
    return None


def lexer_for(language: str):
    name = ALIASES.get(language.lower(), language.lower()) if language else ""
    if not name:
        return None
    try:
        return get_lexer_by_name(name, stripnl=False, ensurenl=False, tabsize=4)
    except ClassNotFound:
        return None


def highlight(code: str, language: str) -> list[list[tuple[str, str | None]]]:
    """Lines of (text, role); one plain piece per line without a known language."""
    lexer = lexer_for(language) if len(code) <= HIGHLIGHT_CHARACTERS else None
    if lexer is None:
        return [[(line, None)] if line else [] for line in code.split("\n")]
    lines: list[list[tuple[str, str | None]]] = [[]]
    for kind, value in lexer.get_tokens(code):
        name = role(kind)
        parts = value.split("\n")
        for number, part in enumerate(parts):
            if number:
                lines.append([])
            if part:
                lines[-1].append((part, name))
    return lines


def known(language: str) -> bool:
    return lexer_for(language) is not None


def language_for(path: str) -> str:
    """The language of a file by its name, as Pygments names it, or "" when unknown."""
    from pygments.lexers import get_lexer_for_filename

    name = str(path).rsplit("/", 1)[-1]
    if not name or len(name) > 255:
        return ""
    try:
        lexer = get_lexer_for_filename(name)
    except (ClassNotFound, ValueError):
        return ""
    return lexer.aliases[0] if lexer.aliases else ""
