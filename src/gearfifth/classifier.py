"""Label a proposed action safe, change, destructive or unknown, by fixed rules.

The classifier reads a tool call the model proposes, before approval:

- ``safe``: it only reads.
- ``change``: a recognized operation that may make changes, including a
  build or test. The rules do not inspect the project code it runs.
- ``destructive``: Gear Fifth cannot undo it. It can lose data or state that
  Gear Fifth cannot put back, or it changes something outside the workspace.
- ``unknown``: the rules do not recognize a program, cannot see which
  commands will run, or cannot tell where a file is written.

The rules are deterministic code: no model call and no network. File-system
access is limited to resolving paths (inside the workspace or not) and asking
whether a target already exists; no file is opened or read. The same action
over the same files gets the same answer.

The rules know common spellings of common commands. They guard against
accidents; they are not a security boundary. Command isolation is the boundary.
See CLASSIFIER.md among the online guides (gearfifth.DOCS_URL).
"""

from __future__ import annotations

import os
import re
from collections.abc import Callable, Iterable, Mapping
from typing import NamedTuple

SAFE = "safe"
CHANGE = "change"
UNKNOWN = "unknown"
DESTRUCTIVE = "destructive"
LABELS = (SAFE, CHANGE, UNKNOWN, DESTRUCTIVE)  # in rising severity
_RANK = {label: rank for rank, label in enumerate(LABELS)}

# Writes here are scratch work, not changes outside the workspace. $TMPDIR in a
# command always counts as one of them.
TEMP_DIRS = ("/tmp", "/private/tmp", "/var/tmp", "/private/var/tmp", "/dev/shm")


class Verdict(NamedTuple):
    """The label of one action and why.

    ``effect`` says what the action does, in words that complete "it ...";
    ``part`` is the command, or the part of a compound command, that decided
    the label; ``reason`` joins them: "deletes files: rm -rf build".
    """

    label: str
    reason: str
    part: str
    effect: str


class _V(NamedTuple):
    label: str
    effect: str
    part: str


# What an action does. Destructive effects read as the reason it cannot be undone.
S_READ = "only reads"
S_NOTHING = "does nothing"
S_LIST = "lists external tools"

C_FILES = "creates or changes files in the workspace"
C_TEMP = "writes to a temporary folder"
C_TOOL = "runs a build, test or development tool"
C_PROGRAM = "runs a program"
C_CODE = "runs inline code"
C_VCS = "records or fetches version-control changes"
C_EDIT = "edits a file; /undo can restore it"
C_CREATE = "creates a file; /undo can remove it"
C_JOB = "stops a command this session started"
C_TEAM = "stages file changes for review"
C_DB = "adds to a database"
C_CONTAINER = "changes files inside a container"
C_REQUEST = "sends a request to this computer"
C_SESSION = "changes this shell session"
# Deleting or replacing workspace files that the latest workspace save holds: /undo
# puts them back, so this is a change (see ``restorable`` in classify).
C_UNDO_DELETE = "deletes files that /undo can put back"
C_UNDO_OVERWRITE = "replaces a file that /undo can put back"
C_UNDO_DISCARD = "discards uncommitted changes that /undo can put back"
C_UNDO_UNTRACKED = "deletes untracked files that /undo can put back"

# Under a read-only sandbox, these file changes in the workspace cannot happen: the
# sandbox refuses them (see PolicyState.classify).
READ_ONLY_STOPS = "which the read-only sandbox does not allow"
C_STOPPED_DELETE = f"would delete files, {READ_ONLY_STOPS}"
C_STOPPED_OVERWRITE = f"would replace the contents of an existing file, {READ_ONLY_STOPS}"
C_STOPPED_DISCARD = f"would discard uncommitted changes, {READ_ONLY_STOPS}"
C_STOPPED_UNTRACKED = f"would delete untracked files, {READ_ONLY_STOPS}"

E_DELETE = "deletes files"
E_OVERWRITE = "replaces the contents of an existing file"
E_OUTSIDE = "changes files outside the workspace"
E_DEVICE = "writes directly to a disk or device"
E_DISCARD = "discards uncommitted changes"
E_UNTRACKED = "deletes untracked files"
E_STASH = "deletes stashed changes"
E_HISTORY = "rewrites version-control history"
E_PRUNE = "permanently deletes commits kept for recovery"
E_REFS = "deletes or moves branches or tags"
E_PUSH = "publishes commits to a shared repository"
E_FORCE_PUSH = "replaces history in a shared repository"
E_PERMS_OUT = "changes permissions or ownership outside the workspace"
E_PERMS_TREE = "changes permissions or ownership of a whole folder tree"
E_ADMIN = "runs with administrator rights"
E_STOP = "stops running processes"
E_SERVICE = "changes system services"
E_DISK = "changes disks, partitions or mounts"
E_POWER = "shuts down, restarts or sleeps the computer"
E_UNINSTALL = "removes installed software or an environment"
E_INSTALL = "installs or changes software outside the workspace"
E_CONTAINER = "removes or stops containers, images or volumes"
E_DATABASE = "deletes or replaces database data"
E_CLOUD_DELETE = "deletes cloud or cluster resources"
E_CLOUD_CHANGE = "changes shared cloud or cluster resources"
E_PUBLISH = "publishes to a shared registry"
E_REMOTE_DELETE = "deletes data on a remote service"
E_REMOTE_CHANGE = "changes data on a remote service"
E_REMOTE_FILES = "changes files on another machine"
E_DOWNLOAD_RUN = "downloads and runs a script"
E_SETTINGS = "changes system or user settings outside the workspace"
E_SCHEDULE = "changes scheduled jobs"
E_EXTERNAL = "calls an external tool that deletes or removes things"

U_VARIABLE = "runs a command whose name is only known when it runs"
U_PROGRAM = "runs a program the rules do not recognize"
U_EVAL = "runs command text that is only known when it runs"
U_SCRIPT = "runs a shell script the rules cannot read"
U_STDIN = "runs commands that arrive from another program"
U_PATH = "writes to a path that is only known when it runs"
U_DIR = "runs in a folder that is only known when it runs"
U_PARSE = "could not be read as a shell command"
U_GIT = "runs a git command the rules do not know"
U_TOOL = "calls an external tool the rules cannot check"
U_REQUEST = "sends data to a remote service; the rules cannot tell what it changes"
U_SQL = "runs database statements the rules cannot read"
U_ACTION = "could not be checked"
U_TERMINAL = "types commands into another terminal"


def classify(
    tool: str,
    arguments: Mapping | None,
    workspace: str | os.PathLike,
    *,
    temp_dirs: Iterable[str] = TEMP_DIRS,
    restorable: Callable[[str], bool] | None = None,
    inspect_command: Callable[[list[str], list[str]], None] | None = None,
) -> Verdict:
    """Label one proposed tool call. Never raises.

    ``arguments`` are the call's arguments, as the model sent them or as
    prepared (a shell ``cwd`` may be relative to the workspace or absolute).
    ``restorable`` says whether /undo can put back a real path (or a glob
    pattern of real paths) as it is now; deleting or replacing only such paths is
    then ``change`` instead of ``destructive``. Without it nothing is restorable.
    An optional observer receives parsed command words and separate path operands
    during the same walk, including nested commands and redirections.
    """
    try:
        judge = _Judge(workspace, temp_dirs, restorable)
        judge.inspect_command = inspect_command
        return _verdict(judge.tool(tool, arguments))
    except Exception:  # A rule that fails must not break the approval path.
        return _verdict(_V(UNKNOWN, U_ACTION, ""))


def classify_command(
    command: str,
    workspace: str | os.PathLike,
    cwd: str | os.PathLike | None = None,
    *,
    temp_dirs: Iterable[str] = TEMP_DIRS,
) -> Verdict:
    """Label one shell command run in ``cwd`` (the workspace by default)."""
    arguments = {"command": command}
    if cwd is not None:
        arguments["cwd"] = os.fspath(cwd)
    return classify("shell", arguments, workspace, temp_dirs=temp_dirs)


def literal_command(entry: str) -> bool:
    """The shared rule syntax excludes shell expansion, assignments and operators."""
    return isinstance(entry, str) and bool(
        re.fullmatch(r"[a-zA-Z0-9_./+@:-]+(?: [a-zA-Z0-9_./+@:=,-]+)*", entry)
    )


def command_restriction(command, workspace, cwd, restrictions):
    """Check parsed command prefixes independently of the most severe risk label.

    A pipeline may contain both a more destructive operation and a denied
    command. Preserve the denial in either order. Grants never use this path.
    """
    judge = _Judge(workspace, TEMP_DIRS)
    judge.restrictions = restrictions
    try:
        judge.command(command, cwd)
    except Exception:
        # A failed scan must not drop a configured restriction.
        judge.restrict(None, ())
    return judge.restriction


def _verdict(v: _V) -> Verdict:
    part = v.part.strip()
    if len(part) > 200:
        part = part[:197] + "..."
    reason = f"{v.effect}: {part}" if part else v.effect
    return Verdict(v.label, reason, part, v.effect)


def _worse(current: _V | None, other: _V | None) -> _V | None:
    """Keep the first worst verdict, except when only the script can be remembered."""
    if current is None:
        return other
    # A script can be approved for its exact contents. That approval must
    # never cover a different, uncheckable operation in the same command.
    if (
        current.effect == U_SCRIPT
        and other is not None
        and other.label == UNKNOWN
        and other.effect != U_SCRIPT
    ):
        return other
    if other is None or _RANK[other.label] <= _RANK[current.label]:
        return current
    return other


# ---------------------------------------------------------------------------
# Shell text to a tree of commands. POSIX sh with the common bash additions.

_META = frozenset(" \t\r\n;&|()<>")
_PLAIN = re.compile(r"[^\s;&|()<>\\'\"`$]+")
_DOUBLE_PLAIN = re.compile(r'[^"\\$`]+')
_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_ASSIGNMENT = re.compile(r"([A-Za-z_][A-Za-z0-9_]*)(\[[^\]]*\])?\+?=")
_REDIRECT = re.compile(r"(\d+|\{[A-Za-z_][A-Za-z0-9_]*\})?(&>>|&>|<<<|<<-|<<|<>|<&|>>|>\||>&|<|>)")
_END_WORDS = frozenset({"then", "elif", "else", "fi", "do", "done", "esac", "}"})
_MAX_DEPTH = 24
_MAX_WORDS = 4096


class _Unreadable(Exception):
    """The text is not shell syntax these rules can follow."""


class _Part:
    __slots__ = ("kind", "text", "quoted", "name", "scripts")

    def __init__(self, kind: str, text: str, quoted: bool = False, name: str = "", scripts=()):
        # kind: lit, var, sub (command substitution), proc (process substitution), arith
        self.kind, self.text, self.quoted, self.name = kind, text, quoted, name
        self.scripts = tuple(scripts)


class _Word:
    __slots__ = ("parts", "raw")

    def __init__(self, parts: list[_Part], raw: str):
        self.parts, self.raw = parts, raw

    @property
    def static(self) -> bool:
        return all(part.kind == "lit" for part in self.parts)

    @property
    def value(self) -> str | None:
        """The text after quote removal, or None when it holds an expansion."""
        return "".join(part.text for part in self.parts) if self.static else None

    @property
    def text(self) -> str:
        return "".join(part.text for part in self.parts)

    @property
    def glob(self) -> bool:
        return any(
            part.kind == "lit" and not part.quoted and any(ch in part.text for ch in "*?[")
            for part in self.parts
        )

    def scripts(self):
        for part in self.parts:
            yield from part.scripts


def _lit(text: str) -> _Word:
    return _Word([_Part("lit", text, True)], text)


def _hint_word(kind: str) -> _Word:
    """A word filled in when the command runs, naming existing paths of one kind."""
    return _Word([_Part("var", "{}", False, "\0" + kind)], "{}")


class _Redirect:
    __slots__ = ("op", "fd", "target", "delimiter", "strip", "quoted", "body")

    def __init__(self, op, fd=None, target=None, delimiter="", strip=False, quoted=False):
        self.op, self.fd, self.target = op, fd, target
        self.delimiter, self.strip, self.quoted = delimiter, strip, quoted
        self.body: str | None = None


class _Simple:
    __slots__ = ("assigns", "words", "redirects", "others", "scripts", "text")

    def __init__(self, assigns=(), words=(), redirects=(), others=(), scripts=(), text=""):
        self.assigns, self.words = list(assigns), list(words)
        self.redirects, self.others = list(redirects), list(others)
        self.scripts, self.text = list(scripts), text


class _Pipe:
    __slots__ = ("cmds", "text")

    def __init__(self, cmds, text):
        self.cmds, self.text = cmds, text


class _List:
    __slots__ = ("items",)

    def __init__(self, items):
        self.items = items  # (node, runs in the background)


class _Group:
    __slots__ = ("body", "subshell", "redirects", "text")

    def __init__(self, body, subshell):
        self.body, self.subshell, self.redirects, self.text = body, subshell, [], ""


class _For:
    __slots__ = ("name", "words", "body", "redirects", "text")

    def __init__(self, name, words, body):
        self.name, self.words, self.body, self.redirects, self.text = name, words, body, [], ""


class _Function:
    __slots__ = ("name", "body", "redirects", "text")

    def __init__(self, name, body):
        self.name, self.body, self.redirects, self.text = name, body, [], ""


def _parse(text: str, depth: int = 0) -> _List:
    return _Parser(text, 0, depth).script()


class _Parser:
    def __init__(self, text: str, start: int = 0, depth: int = 0, closer: str | None = None):
        if depth > _MAX_DEPTH:
            raise _Unreadable
        self.s, self.i, self.depth, self.closer = text, start, depth, closer
        self.pending: list[_Redirect] = []

    def script(self) -> _List:
        body = self._list(frozenset())
        self._blank(True)
        if self.closer is None and self.i < len(self.s):
            raise _Unreadable
        if self.closer == ")" and not self.s.startswith(")", self.i):
            raise _Unreadable
        return body

    # Characters and words

    def _blank(self, newlines: bool) -> None:
        s = self.s
        while self.i < len(s):
            ch = s[self.i]
            if ch in " \t\r":
                self.i += 1
            elif s.startswith("\\\n", self.i):
                self.i += 2
            elif ch == "#":
                end = s.find("\n", self.i)
                self.i = len(s) if end < 0 else end
            elif ch == "\n" and newlines:
                self.i += 1
                self._heredocs()
            else:
                break

    def _heredocs(self) -> None:
        s = self.s
        for redirect in self.pending:
            lines = []
            while self.i < len(s):
                end = s.find("\n", self.i)
                line = s[self.i :] if end < 0 else s[self.i : end]
                self.i = len(s) if end < 0 else end + 1
                if (line.lstrip("\t") if redirect.strip else line) == redirect.delimiter:
                    break
                lines.append(line)
            redirect.body = "\n".join(lines)
        self.pending = []

    def _peek_word(self) -> str | None:
        """The next word when it is plain text, as reserved words must be."""
        s, j = self.s, self.i
        while j < len(s) and s[j] not in _META and s[j] not in "'\"\\$`":
            j += 1
        if j == self.i or (j < len(s) and s[j] not in _META):
            return None
        return s[self.i : j]

    def _expect(self, word: str) -> None:
        self._blank(True)
        if self._peek_word() != word:
            raise _Unreadable
        self.i += len(word)

    def _balanced(self, start: int) -> int:
        """Index just after the parenthesis that closes the one before start."""
        s, depth, j = self.s, 1, start
        while j < len(s):
            ch = s[j]
            if ch == "\\":
                j += 2
                continue
            if ch in "'\"":
                end = s.find(ch, j + 1)
                if end < 0:
                    raise _Unreadable
                j = end + 1
                continue
            if ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
                if depth == 0:
                    return j + 1
            j += 1
        raise _Unreadable

    def _word(self) -> _Word:
        s, start = self.s, self.i
        parts: list[_Part] = []

        def lit(text: str, quoted: bool) -> None:
            if parts and parts[-1].kind == "lit" and parts[-1].quoted == quoted:
                parts[-1].text += text
            else:
                parts.append(_Part("lit", text, quoted))

        while self.i < len(s):
            ch = s[self.i]
            if ch in "<>" and s.startswith("(", self.i + 1) and not parts:
                script, end = self._sub(self.i + 2)
                parts.append(_Part("proc", s[self.i : end + 1], False, ch, (script,)))
                self.i = end + 1
                continue
            if ch in _META:
                if ch == "(" and parts and parts[-1].kind == "lit" and not parts[-1].quoted:
                    text = "".join(part.text for part in parts)
                    if text[-1] in "@!+*?":  # extended glob: !(x)
                        end = self._balanced(self.i + 1)
                        lit(s[self.i : end], False)
                        self.i = end
                        continue
                    if _ASSIGNMENT.fullmatch(text):  # array: name=(a b c)
                        end = self._balanced(self.i + 1)
                        inner = s[self.i + 1 : end - 1]
                        parts.append(_Part("arith", s[self.i : end], False, "", self._scan(inner)))
                        self.i = end
                        continue
                break
            if ch == "\\":
                if s.startswith("\\\n", self.i):
                    self.i += 2
                elif self.i + 1 < len(s):
                    lit(s[self.i + 1], True)
                    self.i += 2
                else:
                    self.i += 1
            elif ch == "'":
                end = s.find("'", self.i + 1)
                if end < 0:
                    raise _Unreadable
                lit(s[self.i + 1 : end], True)
                self.i = end + 1
            elif ch == '"':
                self._double(parts, lit)
            elif ch == "`":
                self._backtick(parts, False)
            elif ch == "$":
                self._dollar(parts, lit, False)
            else:
                match = _PLAIN.match(s, self.i)
                end = match.end() if match else self.i + 1
                lit(s[self.i : end], False)
                self.i = end
        if self.i == start:
            raise _Unreadable
        if not parts:  # "" or ''
            parts.append(_Part("lit", "", True))
        return _Word(parts, s[start : self.i])

    def _double(self, parts, lit) -> None:
        s = self.s
        self.i += 1
        while True:
            if self.i >= len(s):
                raise _Unreadable
            ch = s[self.i]
            if ch == '"':
                self.i += 1
                return
            if ch == "\\" and self.i + 1 < len(s):
                following = s[self.i + 1]
                if following == "\n":
                    self.i += 2
                elif following in '$`"\\':
                    lit(following, True)
                    self.i += 2
                else:
                    lit("\\", True)
                    self.i += 1
            elif ch == "$":
                self._dollar(parts, lit, True)
            elif ch == "`":
                self._backtick(parts, True)
            else:
                match = _DOUBLE_PLAIN.match(s, self.i)
                if match is None:
                    lit(ch, True)
                    self.i += 1
                else:
                    lit(match.group(), True)
                    self.i = match.end()

    def _dollar(self, parts, lit, quoted: bool) -> None:
        s, i = self.s, self.i
        following = s[i + 1] if i + 1 < len(s) else ""
        if following == "'" and not quoted:
            j = i + 2
            while j < len(s) and s[j] != "'":
                j += 2 if s[j] == "\\" else 1
            if j >= len(s):
                raise _Unreadable
            lit(_ansi_c(s[i + 2 : j]), True)
            self.i = j + 1
        elif following == '"' and not quoted:
            self.i += 1
            self._double(parts, lit)
        elif s.startswith("((", i + 1):
            end = self._balanced(i + 3)
            if not s.startswith(")", end):
                raise _Unreadable
            parts.append(_Part("arith", s[i : end + 1], quoted, "", self._scan(s[i + 3 : end - 1])))
            self.i = end + 1
        elif following == "(":
            script, end = self._sub(i + 2)
            parts.append(_Part("sub", s[i : end + 1], quoted, "", (script,)))
            self.i = end + 1
        elif following == "{":
            depth, j = 1, i + 2
            while j < len(s) and depth:
                if s[j] == "\\":
                    j += 1
                elif s[j] == "{":
                    depth += 1
                elif s[j] == "}":
                    depth -= 1
                j += 1
            if depth:
                raise _Unreadable
            inner = s[i + 2 : j - 1]
            match = re.match(r"[A-Za-z_][A-Za-z0-9_]*|[0-9]+|[@*#?$!-]", inner)
            name = match.group() if match and inner[:1] not in "#!" or inner in "#!" else ""
            scripts = self._scan(inner) if "$(" in inner or "`" in inner else ()
            parts.append(_Part("var", s[i:j], quoted, name, scripts))
            self.i = j
        elif following and (following.isalpha() or following == "_"):
            name = _NAME.match(s, i + 1).group()
            parts.append(_Part("var", "$" + name, quoted, name))
            self.i = i + 1 + len(name)
        elif following and following in "@*#?$!-0123456789":
            parts.append(_Part("var", "$" + following, quoted, following))
            self.i = i + 2
        else:
            lit("$", quoted)
            self.i += 1

    def _backtick(self, parts, quoted: bool) -> None:
        s, j, inner = self.s, self.i + 1, []
        while j < len(s) and s[j] != "`":
            if s[j] == "\\" and j + 1 < len(s) and s[j + 1] in "`$\\":
                inner.append(s[j + 1])
                j += 2
            else:
                inner.append(s[j])
                j += 1
        if j >= len(s):
            raise _Unreadable
        script = _Parser("".join(inner), 0, self.depth + 1).script()
        parts.append(_Part("sub", s[self.i : j + 1], quoted, "", (script,)))
        self.i = j + 1

    def _sub(self, start: int) -> tuple[_List, int]:
        parser = _Parser(self.s, start, self.depth + 1, ")")
        return parser.script(), parser.i

    def _scan(self, text: str) -> list[_List]:
        """Command substitutions inside text that is not split into words."""
        scripts, k = [], 0
        while True:
            a, b = text.find("$(", k), text.find("`", k)
            if a < 0 and b < 0:
                return scripts
            if b < 0 or 0 <= a < b:
                if text.startswith("$((", a):
                    k = a + 3
                    continue
                parser = _Parser(text, a + 2, self.depth + 1, ")")
                scripts.append(parser.script())
                k = parser.i + 1
            else:
                end = text.find("`", b + 1)
                if end < 0:
                    raise _Unreadable
                scripts.append(_Parser(text[b + 1 : end], 0, self.depth + 1).script())
                k = end + 1

    def _redirect(self) -> _Redirect | None:
        s = self.s
        match = _REDIRECT.match(s, self.i)
        if match is None:
            return None
        fd, op = match.group(1), match.group(2)
        self.i = match.end()
        self._blank(False)
        if op in ("<<", "<<-"):
            word = self._word()
            delimiter = "".join(p.text for p in word.parts if p.kind == "lit")
            quoted = any(p.quoted for p in word.parts)
            redirect = _Redirect(op, fd, None, delimiter, op == "<<-", quoted)
            self.pending.append(redirect)
            return redirect
        if self.i >= len(s) or s[self.i] in "\n;&|)":
            raise _Unreadable
        target = self._word()
        if op in (">&", "<&"):
            if target.static and re.fullmatch(r"\d*-?", target.value):
                return _Redirect(op, fd)  # duplicates or closes a descriptor
            op = "<" if op == "<&" else ("&>" if fd is None else ">")
        return _Redirect(op, fd, target)

    # Commands

    def _list(self, stop: frozenset) -> _List:
        s, items = self.s, []
        while True:
            self._blank(True)
            if self.i >= len(s) or s[self.i] == ")" or s.startswith((";;", ";&"), self.i):
                break
            word = self._peek_word()
            if word is not None and word in stop:
                break
            node = self._and_or()
            self._blank(False)
            background = False
            if s.startswith((";;", ";&"), self.i):
                items.append((node, False))
                break
            if self.i < len(s) and s[self.i] == ";":
                self.i += 1
            elif self.i < len(s) and s[self.i] == "&":
                self.i += 1
                background = True
            elif not (self.i < len(s) and s[self.i] == "\n"):
                items.append((node, False))
                break
            items.append((node, background))
        return _List(items)

    def _and_or(self):
        nodes = [self._pipeline()]
        while True:
            self._blank(False)
            if self.s.startswith(("&&", "||"), self.i):
                self.i += 2
                self._blank(True)
                nodes.append(self._pipeline())
            else:
                break
        return nodes[0] if len(nodes) == 1 else _List([(node, False) for node in nodes])

    def _pipeline(self):
        self._blank(False)
        s, start = self.s, self.i
        if self._peek_word() == "!":
            self.i += 1
        cmds = [self._command()]
        while True:
            self._blank(False)
            if s.startswith("||", self.i) or not s.startswith("|", self.i):
                break
            self.i += 2 if s.startswith("|&", self.i) else 1
            self._blank(True)
            cmds.append(self._command())
        return cmds[0] if len(cmds) == 1 else _Pipe(cmds, s[start : self.i].strip())

    def _command(self):
        self._blank(False)
        s, start = self.s, self.i
        word = self._peek_word()
        if s.startswith("((", self.i):
            end = self._balanced(self.i + 1)
            if not s.startswith(")", end):
                raise _Unreadable
            node = _Simple(words=[_lit("((")], scripts=self._scan(s[self.i + 2 : end - 1]))
            self.i = end + 1
        elif s.startswith("(", self.i):
            self.i += 1
            body = self._list(frozenset())
            self._blank(True)
            if not s.startswith(")", self.i):
                raise _Unreadable
            self.i += 1
            node = _Group(body, True)
        elif word == "{":
            self.i += 1
            body = self._list(frozenset({"}"}))
            self._expect("}")
            node = _Group(body, False)
        elif word == "if":
            node = self._if()
        elif word in ("while", "until"):
            self.i += len(word)
            condition = self._list(frozenset({"do"}))
            self._expect("do")
            body = self._list(frozenset({"done"}))
            self._expect("done")
            node = _Group(_List([(condition, False), (body, False)]), False)
        elif word in ("for", "select"):
            node = self._for(word)
        elif word == "case":
            node = self._case()
        elif word == "function":
            self.i += len(word)
            self._blank(False)
            name = self._word().text
            match = re.match(r"[ \t]*\([ \t]*\)", s[self.i :])
            if match:
                self.i += match.end()
            self._blank(True)
            node = _Function(name, self._command())
        elif word == "[[":
            match = re.compile(r"\]\](?=[\s;&|)]|$)").search(s, self.i + 2)
            if match is None:
                raise _Unreadable
            node = _Simple(words=[_lit("[[")], scripts=self._scan(s[self.i + 2 : match.start()]))
            self.i = match.end()
        elif word in _END_WORDS:
            raise _Unreadable
        else:
            return self._simple()
        while True:
            self._blank(False)
            redirect = self._redirect()
            if redirect is None:
                break
            node.redirects.append(redirect)
        node.text = s[start : self.i].strip()
        return node

    def _if(self) -> _Group:
        self.i += 2
        lists = [self._list(frozenset({"then"}))]
        self._expect("then")
        lists.append(self._list(frozenset({"elif", "else", "fi"})))
        while True:
            self._blank(True)
            word = self._peek_word()
            if word == "elif":
                self.i += 4
                lists.append(self._list(frozenset({"then"})))
                self._expect("then")
                lists.append(self._list(frozenset({"elif", "else", "fi"})))
            elif word == "else":
                self.i += 4
                lists.append(self._list(frozenset({"fi"})))
            else:
                break
        self._expect("fi")
        return _Group(_List([(item, False) for item in lists]), False)

    def _for(self, keyword: str) -> _For:
        s = self.s
        self.i += len(keyword)
        self._blank(False)
        name, words = None, []
        if s.startswith("((", self.i):
            end = self._balanced(self.i + 1)
            self.i = end + 1
        else:
            name = self._word().value
            self._blank(False)
            if self._peek_word() == "in":
                self.i += 2
                while True:
                    self._blank(False)
                    if self.i >= len(s) or s[self.i] in ";\n":
                        break
                    words.append(self._word())
            else:
                words = None  # loops over the script's arguments
        if self.i < len(s) and s[self.i] == ";":
            self.i += 1
        self._blank(True)
        if self._peek_word() == "{":
            body = self._command()
        else:
            self._expect("do")
            body = self._list(frozenset({"done"}))
            self._expect("done")
        return _For(name, words, body)

    def _case(self) -> _Group:
        s = self.s
        self.i += 4
        self._blank(False)
        others = [self._word()]
        self._expect("in")
        lists = []
        while True:
            self._blank(True)
            if self._peek_word() == "esac":
                self.i += 4
                break
            if self.i >= len(s):
                raise _Unreadable
            if s[self.i] == "(":
                self.i += 1
            while True:
                self._blank(False)
                others.append(self._word())
                self._blank(False)
                if s.startswith("|", self.i):
                    self.i += 1
                elif s.startswith(")", self.i):
                    self.i += 1
                    break
                else:
                    raise _Unreadable
            lists.append(self._list(frozenset({"esac"})))
            self._blank(True)
            for terminator in (";;&", ";;", ";&"):
                if s.startswith(terminator, self.i):
                    self.i += len(terminator)
                    break
        items = [(_Simple(others=others), False)] + [(item, False) for item in lists]
        return _Group(_List(items), False)

    def _simple(self):
        s, start = self.s, self.i
        node = _Simple()
        while True:
            self._blank(False)
            if self.i >= len(s) or s[self.i] in "\n;|)":
                break
            if s[self.i] == "&" and not s.startswith("&>", self.i):
                break
            if not s.startswith(("<(", ">("), self.i):
                redirect = self._redirect()
                if redirect is not None:
                    node.redirects.append(redirect)
                    continue
            if s[self.i] == "(":
                raise _Unreadable
            word = self._word()
            first = word.parts[0]
            if (
                not node.words
                and first.kind == "lit"
                and not first.quoted
                and _ASSIGNMENT.match(first.text)
            ):
                node.assigns.append(word)
                continue
            node.words.append(word)
            if len(node.words) == 1 and not node.assigns and word.static:
                match = re.match(r"[ \t]*\([ \t]*\)", s[self.i :])
                if match and _NAME.fullmatch(word.value):  # name() { body }
                    self.i += match.end()
                    self._blank(True)
                    function = _Function(word.value, self._command())
                    function.text = s[start : self.i].strip()
                    return function
        node.text = s[start : self.i].strip()
        return node


def _ansi_c(text: str) -> str:
    """Decode the body of a $'...' string."""
    simple = {"n": "\n", "t": "\t", "r": "\r", "a": "\a", "b": "\b", "f": "\f", "v": "\v"}
    simple.update({"e": "\x1b", "E": "\x1b", "\\": "\\", "'": "'", '"': '"', "?": "?"})
    out, k = [], 0
    while k < len(text):
        ch = text[k]
        if ch != "\\" or k + 1 >= len(text):
            out.append(ch)
            k += 1
            continue
        code = text[k + 1]
        if code in simple:
            out.append(simple[code])
            k += 2
            continue
        patterns = {"x": r"[0-9A-Fa-f]{1,2}", "u": r"[0-9A-Fa-f]{1,4}", "U": r"[0-9A-Fa-f]{1,8}"}
        if code in patterns:
            match = re.compile(patterns[code]).match(text, k + 2)
            if match:
                out.append(chr(min(int(match.group(), 16), 0x10FFFF)))
                k = match.end()
                continue
        match = re.compile(r"[0-7]{1,3}").match(text, k + 1)
        if match:
            out.append(chr(int(match.group(), 8)))
            k = match.end()
            continue
        out.append(ch)
        k += 1
    return "".join(out)


def _braces(text: str, limit: int = 64) -> list[str]:
    """Expand {a,b} and {1..3} in unquoted text, as the shell does before running."""
    depth, start = 0, -1
    for k, ch in enumerate(text):
        if ch == "{":
            if depth == 0:
                start = k
            depth += 1
        elif ch == "}" and depth:
            depth -= 1
            if depth == 0:
                inner = text[start + 1 : k]
                choices = _brace_choices(inner)
                if choices is None:
                    continue
                head, tail = text[:start], text[k + 1 :]
                out = []
                for choice in choices:
                    for rest in _braces(head + choice + tail, limit):
                        out.append(rest)
                        if len(out) >= limit:
                            return out
                return out
    return [text]


def _brace_choices(inner: str) -> list[str] | None:
    match = re.fullmatch(r"(-?\d+)\.\.(-?\d+)", inner) or re.fullmatch(
        r"([a-zA-Z])\.\.([a-zA-Z])", inner
    )
    if match:
        a, b = match.groups()
        if a.lstrip("-").isdigit():
            low, high = int(a), int(b)
            step = 1 if high >= low else -1
            return [str(n) for n in range(low, high + step, step)][:64]
        step = 1 if ord(b) >= ord(a) else -1
        return [chr(n) for n in range(ord(a), ord(b) + step, step)]
    choices, depth, current = [], 0, []
    for ch in inner:
        if ch == "," and depth == 0:
            choices.append("".join(current))
            current = []
            continue
        depth += ch == "{"
        depth -= ch == "}" and depth > 0
        current.append(ch)
    if not choices:
        return None
    choices.append("".join(current))
    return choices


# ---------------------------------------------------------------------------
# Judging commands.


class _Hint(NamedTuple):
    """A value only known when the command runs, with what the rules know of it."""

    kind: str  # inside, temp or child (a process this command started)


class _Place(NamedTuple):
    kind: str  # inside, temp, outside, null, device, dynamic, remote, container
    path: str | None
    exists: bool | None
    is_dir: bool


_NULL_DEVICES = frozenset(
    {
        "/dev/null",
        "/dev/stdout",
        "/dev/stderr",
        "/dev/stdin",
        "/dev/tty",
        "/dev/zero",
        "/dev/random",
        "/dev/urandom",
        "/dev/full",
    }
)


class _State:
    __slots__ = ("cwd", "remote", "container", "vars", "functions", "fetched", "dirs")

    def __init__(self, cwd):
        self.cwd = cwd  # real path, or None when only known at run time
        self.remote = False  # paths name another machine
        self.container = False  # paths name a container's files
        self.vars: dict = {}  # name -> (text, unquoted glob) | _Hint | None
        self.functions: set[str] = set()
        self.fetched: set[str] = set()  # real paths written by downloads
        self.dirs: list = []  # pushd stack

    def copy(self) -> _State:
        other = _State(self.cwd)
        other.remote, other.container = self.remote, self.container
        other.vars, other.functions = dict(self.vars), set(self.functions)
        other.fetched, other.dirs = set(self.fetched), list(self.dirs)
        return other


_SAME_DIR = object()


class _Call:
    """One simple command being judged."""

    __slots__ = ("judge", "state", "text", "stdin", "dir", "name")

    def __init__(self, judge, state, text, stdin):
        self.judge, self.state, self.text, self.stdin = judge, state, text, stdin
        self.dir = _SAME_DIR  # a rule may say the command works in another folder
        self.name = ""  # the rule name of the program being judged

    def moved(self, folder: str | None) -> _Call:
        """This call, working in another folder (git -C, make -C, env -C)."""
        self.dir = folder
        state = self.state.copy()
        state.cwd = folder
        other = _Call(self.judge, state, self.text, self.stdin)
        other.dir, other.name = folder, self.name
        return other

    def v(self, label: str, effect: str) -> _V:
        return _V(label, effect, self.text)

    def safe(self, effect: str = S_READ) -> _V:
        return _V(SAFE, effect, self.text)

    def change(self, effect: str = C_TOOL) -> _V:
        return _V(CHANGE, effect, self.text)

    def unknown(self, effect: str) -> _V:
        return _V(UNKNOWN, effect, self.text)

    def destroy(self, effect: str) -> _V:
        return _V(DESTRUCTIVE, effect, self.text)


class _Judge:
    def __init__(self, workspace, temp_dirs, restorable=None):
        self.workspace = os.path.realpath(os.fspath(workspace))
        self.temps = tuple(os.path.realpath(os.fspath(path)) for path in temp_dirs)
        self.home = os.path.expanduser("~")
        self.depth = 0
        self.restorable = restorable
        self.restrictions = ()
        self.restriction = None
        self.inspect_command = None
        # The folders whose files a placeholder ({} of find -exec or xargs) stands for.
        self.listed: list | None = None

    def undoable(self, words, state: _State) -> bool:
        """Whether /undo can put back every path the words name, as they are now. A
        placeholder for listed files counts as the folders they were listed from."""
        if self.restorable is None or not words:
            return False
        for word in words:
            if any(part.name.startswith("\0") for part in word.parts if part.kind == "var"):
                listed, self.listed = self.listed, None  # never through itself
                try:
                    if not listed or not self.undoable(listed, state):
                        return False
                finally:
                    self.listed = listed
                continue
            word = self._substitute(word, state)
            if word.value is None:
                return False
            if word.glob:
                if state.cwd is None or state.remote or state.container:
                    return False
                path = os.path.join(state.cwd, os.path.expanduser(word.value))
                if self.locate(word, state).kind != "inside":
                    return False
            else:
                place = self.locate(word, state)
                if place.kind != "inside" or place.path is None:
                    return False
                path = place.path
            try:
                if not self.restorable(path):
                    return False
            except Exception:  # A failing check means: not restorable.
                return False
        return True

    # Tools

    def tool(self, name, arguments) -> _V:
        if not isinstance(name, str) or not isinstance(arguments, Mapping):
            return _V(UNKNOWN, U_ACTION, "")
        if name in ("shell", "background"):
            command = arguments.get("command")
            if not isinstance(command, str) or not command.strip():
                return _V(UNKNOWN, U_ACTION, "")
            return self.command(command, self._start(arguments.get("cwd")))
        if name == "tdd_change_check":
            command = arguments.get("command")
            v = _V(CHANGE, "undoes each change for one test run, then restores it", "")
            if isinstance(command, str) and command.strip():
                return _worse(v, self.command(command, self._start(arguments.get("cwd"))))
            return v
        if name in ("write", "edit"):
            return self._file_tool(name, arguments.get("path"), arguments.get("cwd"))
        if name in _READ_TOOLS:
            path = arguments.get("path")
            return _V(SAFE, S_READ, path if isinstance(path, str) else name)
        if name == "job_stop":
            return _V(CHANGE, C_JOB, "job_stop")
        if name == "team":
            return _V(CHANGE, C_TEAM, "team")
        if name in ("mcp", "browser") or "__" in name:
            return self._external(name, arguments)
        return _V(UNKNOWN, U_TOOL, name)

    def _start(self, cwd) -> str | None:
        if cwd is None or cwd == "":
            return self.workspace
        if not isinstance(cwd, str):
            return None
        return os.path.realpath(os.path.join(self.workspace, cwd))

    def _file_tool(self, name, path, cwd) -> _V:
        if not isinstance(path, str) or not path or "\0" in path:
            return _V(UNKNOWN, U_ACTION, name)
        state = _State(self._start(cwd))
        place = self.locate(_lit(path), state)
        shown = path
        if place.path and _inside(place.path, self.workspace):
            shown = os.path.relpath(place.path, self.workspace)
        if place.kind == "inside":
            effect = C_EDIT if place.exists or name == "edit" else C_CREATE
            return _V(CHANGE, effect, shown)
        if place.kind in ("outside", "temp", "device"):
            return _V(DESTRUCTIVE, E_OUTSIDE, shown)
        return _V(UNKNOWN, U_PATH, shown)

    def _external(self, name, arguments) -> _V:
        if name in ("mcp", "browser"):
            if arguments.get("operation") == "list":
                return _V(SAFE, S_LIST, name)
            target = arguments.get("tool")
            if not isinstance(target, str) or not target:
                return _V(UNKNOWN, U_TOOL, name)
            shown = f"{arguments.get('server', name)}.{target}"
        else:
            target = name.split("__", 1)[1]
            shown = name
        words = [w.lower() for w in re.findall(r"[A-Z]?[a-z]+|[A-Z]+(?![a-z])|\d+", target)]
        if set(words) & _EXTERNAL_DELETE:
            return _V(DESTRUCTIVE, E_EXTERNAL, shown)
        # The tool's verb comes first once a prefix naming the server is dropped.
        while words[:1] and words[0] in (
            "browser",
            "mcp",
            str(arguments.get("server", "")).lower(),
        ):
            words = words[1:]
        if words[:1] and words[0] in _EXTERNAL_READ and not set(words) & _EXTERNAL_WRITE:
            return _V(SAFE, S_READ, shown)
        return _V(UNKNOWN, U_TOOL, shown)

    # Shell text

    def command(self, text: str, cwd: str | None) -> _V:
        return self.text(text, _State(cwd))

    def text(self, text: str, state: _State, stdin=None) -> _V:
        """Parse and judge shell text; the state is changed as the text would change it.

        ``stdin`` is what the text's first command reads, as for ``cat x | sh -c '...'``.
        """
        self.depth += 1
        try:
            if self.depth > _MAX_DEPTH:
                raise _Unreadable
            script = _parse(text, self.depth)
            return self.node(script, state, stdin) or _V(SAFE, S_NOTHING, text)
        except (_Unreadable, RecursionError):
            if self.restrictions:
                self.restrict(None, ())
            return _V(UNKNOWN, U_PARSE, text)
        finally:
            self.depth -= 1

    def node(self, node, state: _State, stdin=None) -> _V | None:
        if isinstance(node, _Simple):
            return self.simple(node, state, stdin)
        if isinstance(node, _List):
            v = None
            for index, (item, background) in enumerate(node.items):
                inner = state.copy() if background else state
                v = _worse(v, self.node(item, inner, stdin if index == 0 else None))
            return v
        if isinstance(node, _Pipe):
            return self.pipe(node, state, stdin)
        if isinstance(node, _Group):
            v = self.node(node.body, state.copy() if node.subshell else state, stdin)
            for redirect in node.redirects:
                v = _worse(v, self.redirect(redirect, state, node.text))
            return v
        if isinstance(node, _For):
            return self.loop(node, state)
        if isinstance(node, _Function):
            state.functions.add(node.name)
            return self.node(node.body, state.copy())
        return None

    def pipe(self, node: _Pipe, state: _State, stdin=None) -> _V | None:
        v, downloaded = None, False
        for index, cmd in enumerate(node.cmds):
            previous = node.cmds[index - 1] if index else None
            source = ("pipe", previous, node.text) if index else stdin
            v = _worse(v, self.node(cmd, state.copy(), source))
            if downloaded and self._runs_input(cmd):
                v = _worse(v, _V(DESTRUCTIVE, E_DOWNLOAD_RUN, node.text))
            downloaded = downloaded or self._downloads(cmd)
        return v

    def loop(self, node: _For, state: _State) -> _V | None:
        v = None
        values = []
        for word in node.words or ():
            for script in word.scripts():
                v = _worse(v, self.node(script, state.copy()))
            values.extend(self.expand([word], state))
        if self.inspect_command and values:
            self.inspect_command([], [word.text for word in values])
        if node.name is None:
            return _worse(v, self.node(node.body, state))
        if node.words is not None and values and len(values) <= 8 and all(w.static for w in values):
            # Judge the body once for each value, as it will run.
            for word in values:
                state.vars[node.name] = (word.value, word.glob)
                v = _worse(v, self.node(node.body, state))
            return v
        state.vars[node.name] = self._source_hint(node.words or [], state)
        return _worse(v, self.node(node.body, state))

    def _source_hint(self, words, state) -> _Hint | None:
        """What the values of a loop over listed files are, when that is known."""
        for word in words:
            for part in word.parts:
                for script in part.scripts:
                    if self._lists_workspace(script, state):
                        return _Hint("inside")
        return None

    def simple(self, node: _Simple, state: _State, stdin=None) -> _V | None:
        part = node.text
        v = None
        if self.inspect_command and (node.assigns or node.others):
            self.inspect_command([], [word.text for word in (*node.assigns, *node.others)])
        for word in (*node.assigns, *node.words, *node.others):
            for script in word.scripts():
                v = _worse(v, self.node(script, state.copy()))
        for script in node.scripts:
            v = _worse(v, self.node(script, state.copy()))
        for redirect in node.redirects:
            if redirect.target is not None:
                for script in redirect.target.scripts():
                    v = _worse(v, self.node(script, state.copy()))
            if redirect.body is not None and not redirect.quoted:
                try:
                    for script in _Parser("", 0, self.depth)._scan(redirect.body):
                        v = _worse(v, self.node(script, state.copy()))
                except _Unreadable:
                    if self.restrictions:
                        self.restrict(None, ())
                    v = _worse(v, _V(UNKNOWN, U_PARSE, part))
        words = self.expand(node.words, state)
        if not words:
            for word in node.assigns:
                self.assign(word, state)
            for redirect in node.redirects:
                v = _worse(v, self.redirect(redirect, state, part))
            return v or _V(SAFE, S_READ, part)
        call = _Call(self, state, part, self._stdin(node, stdin))
        for redirect in node.redirects:
            v = _worse(v, self.redirect(redirect, state, part))
        result = self.run(words, call)
        return _worse(v, self.promote(result, call))

    def promote(self, v: _V, call: _Call) -> _V:
        """A change made from a folder outside the workspace is a change outside it."""
        # Unrecognized executables still carry the stronger outside-workspace
        # warning and require strict confirmation when run from another folder.
        if v.label != CHANGE and v.effect != U_PROGRAM:
            return v
        state = call.state
        if state.remote:
            return _V(DESTRUCTIVE, E_REMOTE_FILES, v.part)
        if state.container:
            return v
        folder = state.cwd if call.dir is _SAME_DIR else call.dir
        if folder is None:
            return _V(UNKNOWN, U_DIR, v.part)
        if self._kind(folder) == "outside":
            return _V(DESTRUCTIVE, E_OUTSIDE, v.part)
        return v

    def _stdin(self, node: _Simple, piped):
        source = None
        for redirect in node.redirects:
            if redirect.fd in (None, "0") and redirect.op in ("<", "<<", "<<-", "<<<"):
                source = redirect
        if source is None:
            return piped
        if source.op in ("<<", "<<-"):
            return ("text", source.body or "")
        if source.op == "<<<":
            return ("text", source.target.value) if source.target.static else ("dynamic", None)
        return ("file", source.target)

    def expand(self, words, state: _State) -> list[_Word]:
        out = []
        for word in words:
            word = self._substitute(word, state)
            brace = any(
                part.kind == "lit" and not part.quoted and "{" in part.text for part in word.parts
            )
            quoted_brace = any(
                part.kind == "lit" and part.quoted and ("{" in part.text or "}" in part.text)
                for part in word.parts
            )
            if brace and word.static and not quoted_brace:
                expanded = _braces(word.value)
                glob = word.glob
                out.extend(_Word([_Part("lit", text, not glob)], word.raw) for text in expanded)
            else:
                out.append(word)
            if len(out) > _MAX_WORDS:
                break
        return out

    def _substitute(self, word: _Word, state: _State) -> _Word:
        """Fill in variables set to plain text earlier in the same command."""
        if word.static or not state.vars:
            return word
        parts, changed = [], False
        for part in word.parts:
            value = state.vars.get(part.name) if part.kind == "var" else None
            if type(value) is tuple:  # plain text, not a _Hint
                text, glob = value
                # A loop over a glob names files that exist, quoted or not.
                parts.append(_Part("lit", text, not glob))
                changed = True
            else:
                parts.append(part)
        return _Word(parts, word.raw) if changed else word

    def assign(self, word: _Word, state: _State) -> None:
        first = word.parts[0]
        match = _ASSIGNMENT.match(first.text)
        name = match.group(1)
        rest = [_Part("lit", first.text[match.end() :], first.quoted), *word.parts[1:]]
        value = self._substitute(_Word([p for p in rest if p.text or p.kind != "lit"], ""), state)
        if not value.parts:
            state.vars[name] = ("", False)
        elif value.static:
            state.vars[name] = (value.value, False)
        elif len(value.parts) == 1 and value.parts[0].kind == "var" and value.parts[0].name == "!":
            state.vars[name] = _Hint("child")
        elif (
            len(value.parts) == 1
            and value.parts[0].kind == "sub"
            and _first_command(value.parts[0].scripts[0]) == "mktemp"
        ):
            state.vars[name] = _Hint("temp")
        else:
            state.vars[name] = None

    # Paths

    def _kind(self, real: str) -> str:
        if _inside(real, self.workspace):
            return "inside"
        temps = [temp for temp in self.temps if _inside(real, temp)]
        # A home folder that lies in a temporary folder, such as /tmp, keeps its files
        # yours: only a temporary folder inside it is scratch space there.
        home = os.path.realpath(self.home)
        if temps and (not _inside(real, home) or any(_inside(temp, home) for temp in temps)):
            # So does the folder that holds a workspace lying in a temporary folder:
            # beside the workspace, it is the user's, not scratch space.
            holdings = [self._holding(temp) for temp in temps]
            if all(holding and _inside(real, holding) for holding in holdings):
                return "outside"
            return "temp"
        return "outside"

    def _holding(self, temp: str) -> str:
        """The folder directly in ``temp`` that holds the workspace, or "" when the
        workspace is not below it or is that folder itself."""
        if not _inside(self.workspace, temp) or self.workspace == temp:
            return ""
        top = os.path.relpath(self.workspace, temp).split(os.sep)[0]
        holding = os.path.join(temp, top)
        return "" if holding == self.workspace else holding

    def locate(self, word: _Word | None, state: _State) -> _Place:
        """Where a path word points, resolving symbolic links and "..".

        Paths the rules cannot resolve are "dynamic". This only resolves
        names; it reads no file.
        """
        dynamic = _Place("dynamic", None, None, False)
        if word is None or not word.parts:
            return dynamic
        word = self._substitute(word, state)
        head, rest = word.parts[0], word.parts[1:]
        if head.kind == "var":
            if head.name.startswith("\0"):
                return _Place(head.name[1:], None, True, False)
            value = state.vars.get(head.name, "unset")
            if isinstance(value, _Hint):
                return _Place(value.kind if value.kind != "child" else "dynamic", None, True, False)
            if head.name == "TMPDIR" and value == "unset":
                return _Place("temp", None, None, False)
            if not all(part.kind == "lit" for part in rest):
                return dynamic
            if head.name == "HOME" and value == "unset":
                prefix = self.home
            elif head.name == "PWD" and value == "unset" and state.cwd is not None:
                prefix = state.cwd
            else:
                return dynamic
            text = prefix + "".join(part.text for part in rest)
        elif head.kind == "sub" and _first_command(head.scripts[0]) == "pwd" and state.cwd:
            if not all(part.kind == "lit" for part in rest):
                return dynamic
            text = state.cwd + "".join(part.text for part in rest)
        elif not word.static:
            return dynamic
        else:
            text = word.value
            if head.kind == "lit" and not head.quoted and text.startswith("~"):
                user, slash, tail = text[1:].partition("/")
                if user == "":
                    text = self.home + slash + tail
                elif user == "+" and state.cwd:
                    text = state.cwd + slash + tail
                else:
                    return _Place("outside" if not state.remote else "remote", None, None, False)
        if not text:
            return dynamic
        if state.container or state.remote:
            norm = os.path.normpath(text) if text.startswith("/") else text
            if norm in _NULL_DEVICES or norm.startswith("/dev/fd/"):
                return _Place("null", norm, True, False)
            if norm.startswith(("/tmp/", "/var/tmp/")) or norm in ("/tmp", "/var/tmp"):
                return _Place("temp", None, None, False)
            return _Place("container" if state.container else "remote", None, None, False)
        if text.startswith("/"):
            absolute = text
        elif state.cwd is None:
            return dynamic
        else:
            absolute = os.path.join(state.cwd, text)
        norm = os.path.normpath(absolute)
        if norm in _NULL_DEVICES or norm.startswith(("/dev/fd/", "/proc/self/fd/")):
            return _Place("null", norm, True, False)
        if norm.startswith("/dev/"):
            return _Place("device", norm, True, False)
        if word.glob:
            cut = min((absolute.find(ch) for ch in "*?[" if ch in absolute), default=len(absolute))
            folder = os.path.dirname(absolute[:cut]) or "/"
            real = os.path.realpath(folder)
            return _Place(self._kind(real), real, None, False)
        real = os.path.realpath(absolute)
        return _Place(self._kind(real), real, os.path.lexists(real), os.path.isdir(real))

    def write(self, word, state: _State, part: str, *, overwrite: bool = True) -> _V:
        """The verdict for writing to a path, replacing it when overwrite is True."""
        place = self.locate(word, state)
        kind = place.kind
        if kind == "null":
            return _V(SAFE, S_READ, part)
        if kind == "device":
            return _V(DESTRUCTIVE, E_DEVICE, part)
        if kind == "outside":
            return _V(DESTRUCTIVE, E_OUTSIDE, part)
        if kind == "remote":
            return _V(DESTRUCTIVE, E_REMOTE_FILES, part)
        if kind == "container":
            return _V(CHANGE, C_CONTAINER, part)
        if kind == "dynamic":
            return _V(UNKNOWN, U_PATH, part)
        if kind == "temp":
            return _V(CHANGE, C_TEMP, part)
        if overwrite and place.exists is not False and not place.is_dir:
            if place.exists and kind == "inside" and self.undoable([word], state):
                return _V(CHANGE, C_UNDO_OVERWRITE, part)
            return _V(DESTRUCTIVE, E_OVERWRITE, part)
        return _V(CHANGE, C_FILES, part)

    def touch(self, words, call: _Call, *, overwrite: bool = False) -> _V:
        v = call.safe()
        for word in words:
            v = _worse(v, self.write(word, call.state, call.text, overwrite=overwrite))
        return v

    def edit_in_place(self, words, call: _Call) -> _V:
        """Files edited in place: a change inside the workspace, like an edit."""
        v = call.change(C_FILES)
        for word in words:
            place = self.locate(word, call.state)
            if place.kind in ("outside", "device"):
                v = _worse(v, call.destroy(E_OUTSIDE))
            elif place.kind == "remote":
                v = _worse(v, call.destroy(E_REMOTE_FILES))
            elif place.kind == "dynamic":
                v = _worse(v, call.unknown(U_PATH))
        return v

    def redirect(self, redirect: _Redirect, state: _State, part: str) -> _V:
        if (
            self.inspect_command
            and redirect.target is not None
            and redirect.op not in ("<<", "<<-", "<<<")
        ):
            self.inspect_command([], [self._substitute(redirect.target, state).text])
        if redirect.target is None or redirect.op in ("<", "<<", "<<-", "<<<"):
            return _V(SAFE, S_READ, part)
        append = redirect.op in (">>", "&>>", "<>")
        return self.write(redirect.target, state, part, overwrite=not append)

    # Commands

    def restrict(self, name, args):
        """Literal word prefixes. An unresolved word may match but can never grant."""
        if self.restriction == "deny":
            return
        for effect, prefix in self.restrictions:
            if name is not None:
                program = prefix[0]
                actual = name if "/" in program else os.path.basename(name)
                if actual.casefold() != program.casefold():
                    continue
                if len(args) < len(prefix) - 1 or any(
                    word.static and not word.glob and word.value != wanted
                    for word, wanted in zip(args, prefix[1:])
                ):
                    continue
            self.restriction = effect
            # Deny rules are sorted before ask rules.
            return

    def run(self, words: list[_Word], call: _Call) -> _V:
        if not words:
            return call.safe()
        if self.inspect_command:
            self.inspect_command([word.text for word in words], [])
        head = words[0]
        name = head.value
        if self.restrictions:
            self.restrict(None if head.glob else name, words[1:])
        if name is None:
            if self._word_downloads(head):
                return call.destroy(E_DOWNLOAD_RUN)
            return call.unknown(U_VARIABLE)
        args = words[1:]
        if "/" in name:
            base = name.rstrip("/").rsplit("/", 1)[-1]
            place = self.locate(head, call.state)
            if place.path in call.state.fetched:
                return call.destroy(E_DOWNLOAD_RUN)
            key = _normal(base)
            in_tools = name.startswith("/") and place.kind != "inside"
            in_tools = in_tools or bool({"bin", ".bin", "sbin"} & set(name.split("/")[:-1]))
            if (in_tools or key in _PROJECT_WRAPPERS) and key in _RULES:
                name = base
            elif base.endswith(_SHELL_SCRIPTS):
                return call.unknown(U_SCRIPT)
            else:
                return call.unknown(U_PROGRAM)
        key = _normal(name)
        if key in call.state.functions:
            return call.safe("runs a function defined in this command")
        rule = _RULES.get(key)
        if rule is None:
            return call.unknown(U_PROGRAM)
        # Only recognized programs get the conventional help/version shortcut.
        if len(args) == 1 and args[0].value in ("--version", "--help"):
            return call.safe()
        call.name = key
        return rule(self, call, args)

    def inner(self, words: list[_Word], call: _Call) -> _V:
        """Judge a command that another command runs."""
        if words and words[0].value == "--":
            words = words[1:]
        if not words:
            return call.change(C_PROGRAM)
        return self.run(words, call)

    def folder(self, word: _Word, state: _State) -> str | None:
        """The real path of a folder argument, or None when only known at run time."""
        place = self.locate(word, state)
        return place.path if place.kind in ("inside", "temp", "outside") else None

    def code(self, word: _Word, call: _Call, state: _State | None = None) -> _V:
        """Judge shell text given as an argument, as sh -c and eval run it."""
        if word.static:
            return self.text(word.value, state or call.state.copy(), call.stdin)
        if self._word_downloads(word):
            return call.destroy(E_DOWNLOAD_RUN)
        return call.unknown(U_EVAL)

    def stdin_script(self, call: _Call, state: _State | None = None) -> _V:
        """Judge the commands a shell reads on its standard input."""
        source = call.stdin
        state = state or call.state.copy()
        if source is None:
            return call.safe(S_NOTHING)
        kind, value = source[0], source[1]
        if kind == "text":
            return self.text(value, state)
        if kind == "file":
            return call.unknown(U_SCRIPT)
        if kind == "pipe" and isinstance(value, _Simple):
            text = _printed_text(self.expand(value.words, call.state))
            if text is not None:
                return self.text(text, state)
        return call.unknown(U_STDIN)

    def stdin_text(self, call: _Call) -> str | None | bool:
        """The text on a command's standard input: a str, None when there is none,
        or False when it is only known when the command runs."""
        source = call.stdin
        if source is None:
            return None
        kind, value = source[0], source[1]
        if kind == "text":
            return value
        if kind == "pipe" and isinstance(value, _Simple):
            text = _printed_text(self.expand(value.words, call.state))
            if text is not None:
                call.text = source[2]  # the whole pipeline decides
                return text
        return False

    def _first_words(self, node) -> list[_Word]:
        if isinstance(node, _Simple):
            return _unwrap(self.expand(node.words, _State(None)))
        return []

    def _downloads(self, node) -> bool:
        """Whether node prints a downloaded file to its standard output."""
        if isinstance(node, _List):
            return any(self._downloads(item) for item, _ in node.items)
        if isinstance(node, _Pipe):
            return self._downloads(node.cmds[-1]) and any(self._downloads(c) for c in node.cmds)
        if isinstance(node, _Group):
            return self._downloads(node.body)
        words = self._first_words(node)
        if not words or words[0].value is None:
            return False
        name = _normal(words[0].value.rsplit("/", 1)[-1])
        args = words[1:]
        if name == "curl":
            o = _opts(args, "oDXdHuAebcKmrwxCEFTYyzQU", _CURL_VALUES)
            out = o.values.get("-o", []) + o.values.get("--output", [])
            if o.has("-O", "--remote-name", "--remote-name-all"):
                return False
            return not out or any(word.value == "-" for word in out)
        if name == "wget":
            o = _opts(args, "OoaPiUeTtwQlADIXR", _WGET_VALUES)
            out = o.values.get("-O", []) + o.values.get("--output-document", [])
            return any(word.value == "-" for word in out)
        if name in ("http", "https", "xh", "xhs"):
            return not _opts(args).has("--download", "-d")
        if name == "fetch":
            out = _opts(args, "o").values.get("-o", [])
            return any(word.value == "-" for word in out)
        return False

    def _word_downloads(self, word: _Word) -> bool:
        return any(self._downloads(script) for script in word.scripts())

    def _runs_input(self, node) -> bool:
        """Whether node runs its standard input as a program."""
        words = self._first_words(node)
        if not words or words[0].value is None:
            return False
        name = _normal(words[0].value.rsplit("/", 1)[-1])
        args = words[1:]
        if name in _SHELLS:
            script, command, stdin = _shell_options(args)
            return not command and (stdin or not script)
        if name in _INTERPRETERS:
            code_flags = {"python": "-c", "node": "-e", "perl": "-e", "ruby": "-e", "php": "-r"}
            flag = code_flags.get(name, "-e")
            if any(word.value in (flag, "--eval", "-E", "-p", "--print") for word in args):
                return False
            positional = [w for w in args if not (w.value or "x").startswith("-") or w.value == "-"]
            return not positional or positional[0].value == "-"
        if name in ("source", "."):
            return bool(args) and args[0].value in ("/dev/stdin", "-")
        return False

    def _listed_roots(self, node, state) -> list | None:
        """The folders whose files node lists, when _lists_workspace says it lists the
        workspace's: its static starting folders, or the current folder."""
        if isinstance(node, _Pipe):
            return self._listed_roots(node.cmds[0], state)
        words = self._first_words(node) if not isinstance(node, _List) else None
        if not words or words[0].value is None:
            return None
        name, args = _normal(words[0].value), words[1:]
        roots = [w for w in args if w.static and not w.value.startswith("-")]
        if name in ("grep", "rg", "ag"):
            roots = roots[1:]
        elif name == "find":
            roots = roots[:1]
        elif name in ("fd", "fdfind"):
            roots = roots[1:2]
        elif name == "git":
            roots = []
        elif name != "ls":
            return None
        return roots or [_lit(".")]

    def _lists_workspace(self, node, state) -> bool:
        """Whether node prints names of files in the workspace (find ., git ls-files)."""
        if isinstance(node, _List):
            return bool(node.items) and all(self._lists_workspace(i, state) for i, _ in node.items)
        if isinstance(node, _Pipe):
            return self._lists_workspace(node.cmds[0], state)
        words = self._first_words(node)
        if not words or words[0].value is None:
            return False
        name = _normal(words[0].value)
        args = words[1:]
        if name == "git":
            return any(word.value in ("ls-files", "diff") for word in args[:3])
        if name in ("find", "fd", "fdfind", "ls", "grep", "rg", "ag"):
            roots = [w for w in args if w.static and not w.value.startswith("-")]
            if name in ("grep", "rg", "ag"):
                roots = roots[1:]
                if not any(w.value in ("-l", "-L", "--files", "-r", "-R") for w in args):
                    return False
            if name == "find":
                roots = roots[:1] if roots else []
            elif name in ("fd", "fdfind"):
                roots = roots[1:2]
            return all(self.locate(w, state).kind == "inside" for w in roots) and not any(
                self.locate(w, state).kind == "dynamic" for w in roots
            )
        return False


def _inside(path: str, folder: str) -> bool:
    return path == folder or path.startswith(folder.rstrip("/") + "/")


def _first_command(script) -> str | None:
    if isinstance(script, _List) and len(script.items) == 1:
        node = script.items[0][0]
        if isinstance(node, _Simple) and node.words and node.words[0].static:
            return node.words[0].value
    return None


def _printed_text(words: list[_Word]) -> str | None:
    """What an echo or printf of plain text prints, or None."""
    if not words or words[0].value not in ("echo", "printf"):
        return None
    args = words[1:]
    if not all(word.static for word in args):
        return None
    texts = [word.value for word in args]
    if words[0].value == "echo":
        while texts and re.fullmatch(r"-[neE]+", texts[0]):
            texts.pop(0)
        return " ".join(texts)
    return texts[0].replace("\\n", "\n") if texts else ""


def _normal(name: str) -> str:
    """The rule name for a program name: lower case, without version numbers."""
    key = name.lower()
    match = re.fullmatch(
        r"(python|pip|pypy|ruby|perl|php|node|lua|gcc|g\+\+|clang|clang\+\+|psql|mysql|java"
        r"|idle|pydoc|gem|bundle|irb|nodejs)[0-9.\-]*",
        key,
    )
    if match:
        return match.group(1)
    for prefix in ("mkfs.", "fsck.", "mount.", "newfs_", "mke2fs.", "mkswap."):
        if key.startswith(prefix):
            return prefix.rstrip("._")
    return key


_WRAP_VALUES = {
    "sudo": "ugCprtTUhD",
    "doas": "uC",
    "env": "uCPS",
    "nice": "n",
    "timeout": "sk",
    "gtimeout": "sk",
    "stdbuf": "ioe",
    "ionice": "cnt",
    "nohup": "",
    "time": "fo",
    "command": "",
    "exec": "a",
    "chronic": "",
    "caffeinate": "tw",
    "setsid": "",
    "unbuffer": "",
}


def _unwrap(words: list[_Word]) -> list[_Word]:
    """The command a chain of wrappers (sudo, env, nohup, timeout...) runs."""
    k = 0
    while k < len(words):
        name = words[k].value
        if name is None:
            break
        base = _normal(name.rsplit("/", 1)[-1])
        if base not in _WRAP_VALUES:
            break
        values = _WRAP_VALUES[base]
        k += 1
        while k < len(words):
            text = words[k].value
            if text is None:
                break
            if base == "env" and _ASSIGNMENT.match(text):
                k += 1
            elif text == "--":
                k += 1
                break
            elif text.startswith("-") and len(text) > 1:
                k += 2 if len(text) == 2 and text[1] in values else 1
            else:
                if base in ("timeout", "gtimeout"):
                    k += 1
                break
    return words[k:]


class _Opts(NamedTuple):
    flags: set
    values: dict
    pos: list

    def has(self, *names) -> bool:
        return any(name in self.flags for name in names)

    def value(self, *names) -> _Word | None:
        for name in names:
            if name in self.values:
                return self.values[name][-1]
        return None

    def all(self, *names) -> list[_Word]:
        return [word for name in names for word in self.values.get(name, [])]


def _opts(args, values: str = "", long_values=frozenset(), *, stop: bool = False) -> _Opts:
    """Split arguments into options and operands, the way most command-line tools read them.

    ``values`` lists short options that take a value; ``long_values`` the long
    ones. Options may follow operands unless ``stop`` is set; "--" ends options.
    """
    flags, found, pos = set(), {}, []
    k = 0
    while k < len(args):
        word = args[k]
        text = word.value
        if text is None or len(text) < 2 or not text.startswith("-"):
            pos.append(word)
            k += 1
            if stop:
                pos.extend(args[k:])
                break
            continue
        if text == "--":
            pos.extend(args[k + 1 :])
            break
        if text.startswith("--"):
            name, eq, rest = text.partition("=")
            flags.add(name)
            if eq:
                found.setdefault(name, []).append(_lit(rest))
            elif name in long_values and k + 1 < len(args):
                found.setdefault(name, []).append(args[k + 1])
                k += 1
            k += 1
            continue
        for j in range(1, len(text)):
            letter = "-" + text[j]
            flags.add(letter)
            if text[j] in values:
                if j + 1 < len(text):
                    found.setdefault(letter, []).append(_lit(text[j + 1 :]))
                elif k + 1 < len(args):
                    found.setdefault(letter, []).append(args[k + 1])
                    k += 1
                break
        k += 1
    return _Opts(flags, found, pos)


def _words(args) -> list[str]:
    """Static operands, lower case, for matching subcommand names."""
    return [word.value.lower() for word in args if word.static and not word.value.startswith("-")]


# ---------------------------------------------------------------------------
# Rules by program name. Each takes (judge, call, arguments) and returns a verdict.

_RULES: dict[str, Callable[[_Judge, _Call, list[_Word]], _V]] = {}


def _rule(*names):
    def register(function):
        for name in names:
            _RULES[name] = function
        return function

    return register


def _reads(j, c, args):
    return c.safe()


def _tool(j, c, args):
    return c.change(C_TOOL)


@_rule("deno")
def _deno(j, c, args):
    return c.change(C_TOOL) if args and args[0].value == "test" else c.unknown(U_PROGRAM)


_READERS = """
ls dir vdir cat tac nl head tail less more most bat batcat wc grep egrep fgrep zgrep rg ag
ack ugrep locate plocate mlocate which whereis type file stat du df tree pwd echo printf true
false : test [ [[ (( basename dirname realpath readlink cal uname whoami id groups users who w
last uptime ps pgrep pidof top htop btop lsof netstat ss ping ping6 dig nslookup host traceroute
tracepath mtr whois diff diff3 sdiff cmp comm cut tr paste join column fold fmt expand unexpand
rev od hexdump strings base64 base32 md5 md5sum sha1sum sha224sum sha256sum sha384sum
sha512sum shasum cksum b2sum sum jq gojq jaq numfmt seq yes expr bc dc factor sleep tput clear
tty man info whatis apropos tldr help printenv locale getconf nproc arch sw_vers
system_profiler vm_stat iostat vmstat mpstat free lscpu lsblk lsusb lspci blkid findmnt ioreg
mdfind mdls otool nm objdump readelf ldd size pbpaste history jobs wait alias unalias set
unset shift read getopts let return exit break continue times dirs hash shopt setopt unsetopt
emulate ulimit umask exa eza lsd glow delta tokei cloc scc dust duf procs pstree lsattr getfacl
ffprobe identify shellcheck hadolint yamllint envsubst gettext jot look units uuidgen where
whence zcat bzcat xzcat zless gzcat say iconv column csvlook xsv sw_vers tsort fgrep lsb_release
hostinfo nettop printenv quota zipinfo
""".split()
for _name in _READERS:
    _RULES[_name] = _reads

_TOOLS = """
make gmake bmake cmake ctest cpack ninja meson bazel bazelisk buck buck2 pants scons autoreconf
autoconf automake libtoolize aclocal configure mvn mvnw gradle gradlew sbt lein clojure clj ant
rebar3 erlc cabal stack ghc runghc rustc rustfmt gofmt goimports golangci-lint staticcheck
msbuild xcodebuild swift swiftc swiftlint swiftformat gcc g++ cc c++ clang clang++ ld as ar
ranlib javac kotlinc scalac tsc esbuild vite webpack rollup parcel swc babel turbo nx lerna
rush tsup pytest py.test tox nox coverage nose2 behave jest vitest mocha ava tap playwright
cypress karma jasmine rspec phpunit pest bats shellspec zig nim crystal dart flutter elm purs
spago opam dune protoc buf flatc thrift sqlc black isort autopep8 yapf ruff flake8 pylint mypy
pyright pyre bandit eslint prettier stylelint biome oxlint dprint taplo shfmt clang-format
clang-tidy cppcheck ktlint rubocop standard tslint jshint markdownlint markdownlint-cli2
pre-commit lefthook husky commitlint changeset storybook next nuxt astro ng react-scripts expo
gatsby remix hugo jekyll eleventy sphinx-build doxygen javadoc pandoc latexmk pdflatex xelatex
lualatex bibtex biber convert magick ffmpeg sips optipng pngquant svgo gzip gunzip bzip2
bunzip2 xz unxz zstd unzstd lz4 brotli 7z 7za unrar split csplit patch code code-insiders
cursor subl zed vim vi nvim nano emacs micro hx helix open xdg-open pbcopy mosh tsx ts-node jshell java groovy kotlin scala elixir erl lua luajit Rscript
julia ocaml racket guile sbcl ghci irb iex redis-server mongod postgres mysqld caddy http-server
serve live-server jupyter ipython uvicorn gunicorn hypercorn flask celery mkdocs mdbook docusaurus
""".split()
for _name in _TOOLS:
    _RULES.setdefault(_name.lower(), _tool)

_READ_TOOLS = frozenset(
    {
        "read",
        "list",
        "glob",
        "grep",
        "map",
        "output",
        "jobs",
        "memory",
        "tool_search",
        "lsp",
        "session_memory",
        "agents",
        "skill",
        "update_plan",
        "tdd_cycle",
        "workflow",
        "task",
    }
)
_EXTERNAL_DELETE = frozenset(
    "delete remove rm drop destroy purge truncate wipe erase kill terminate uninstall reset "
    "prune unlink clear revoke overwrite unpublish archive".split()
)
_EXTERNAL_READ = frozenset(
    "get list read search find fetch view show describe query lookup status info count inspect "
    "snapshot screenshot diff log logs".split()
)
_EXTERNAL_WRITE = frozenset(
    "create update set add post send write push merge close submit click type fill navigate "
    "upload move rename edit patch put run execute install press select drag hover evaluate "
    "comment approve assign".split()
)
_SHELLS = frozenset({"sh", "bash", "zsh", "dash", "ksh", "mksh", "ash", "fish", "yash", "tcsh"})
_SHELLS |= {"csh", "busybox"}
_INTERPRETERS = frozenset({"python", "pypy", "perl", "ruby", "node", "nodejs", "php", "bun"})
_SHELL_SCRIPTS = (".sh", ".bash", ".zsh", ".ksh", ".command", ".fish", ".csh")
_PROJECT_WRAPPERS = frozenset({"gradlew", "mvnw", "configure", "rails", "rake"})


# Files and folders


@_rule("rm", "unlink", "rmdir", "shred", "srm", "wipe", "trash", "trash-put", "trash-rm")
@_rule("trash-empty", "rimraf", "del", "del-cli", "rmtrash", "gvfs-rm", "rm-rf")
def _delete(j, c, args):
    if c.name in ("rm", "unlink", "rmdir", "rimraf") and j.undoable(_opts(args).pos, c.state):
        return c.change(C_UNDO_DELETE)
    return c.destroy(E_DELETE)


@_rule("gio")
def _gio(j, c, args):
    words = _words(args)
    if words[:1] and words[0] in ("trash", "remove", "rm"):
        return c.destroy(E_DELETE)
    if words[:1] and words[0] in ("copy", "move", "mkdir", "save", "rename", "set", "mount"):
        return c.change(C_FILES)
    return c.safe()


@_rule("mkdir", "touch", "mkfifo", "mknod")
def _create(j, c, args):
    o = _opts(args, "mdtrZ", {"--mode", "--date", "--reference", "--context"})
    return j.touch(o.pos[:1] if c.name == "mknod" else o.pos, c)


def _copy_targets(j, c, o, sources, dest, *, noclobber, move):
    """Verdict for cp, mv and install: what lands at the destination."""
    state = c.state
    v = c.change(C_FILES)
    if move:
        for source in sources:
            place = j.locate(source, state)
            if place.kind in ("outside", "device"):
                v = _worse(v, c.destroy(E_OUTSIDE))
            elif place.kind == "remote":
                v = _worse(v, c.destroy(E_REMOTE_FILES))
            elif place.kind == "dynamic":
                v = _worse(v, c.unknown(U_PATH))
    place = j.locate(dest, state)
    if place.kind in ("null",):
        return v
    if place.kind != "inside":
        return _worse(v, j.write(dest, state, c.text))
    if not place.exists or noclobber:
        return v
    if place.is_dir and not o.has("-T", "--no-target-directory"):
        for source in sources:
            text = source.value
            if text is None or source.glob:
                v = _worse(v, c.unknown(U_PATH))
                continue
            name = os.path.basename(text.rstrip("/"))
            if name and os.path.lexists(os.path.join(place.path, name)):
                target = os.path.join(place.path, name)
                v = _worse(
                    v,
                    c.change(C_UNDO_OVERWRITE)
                    if _restorable(j, target)
                    else c.destroy(E_OVERWRITE),
                )
        return v
    if _restorable(j, place.path):
        return _worse(v, c.change(C_UNDO_OVERWRITE))
    return _worse(v, c.destroy(E_OVERWRITE))


def _restorable(j, path: str) -> bool:
    try:
        return j.restorable is not None and bool(j.restorable(path))
    except Exception:  # A failing check means: not restorable.
        return False


@_rule("cp", "gcp")
def _cp(j, c, args):
    o = _opts(args, "tSZ", {"--target-directory", "--suffix", "--backup", "--context"})
    noclobber = o.has("-n", "--no-clobber", "-i", "--interactive", "--update=none", "-b")
    noclobber = noclobber or o.has("--backup") or any(w.value == "none" for w in o.all("--update"))
    return _transfer(j, c, o, noclobber=noclobber, move=False)


def _transfer(j, c, o, *, noclobber, move):
    target = o.value("-t", "--target-directory")
    if target is not None:
        sources, dest = o.pos, target
    elif len(o.pos) >= 2:
        sources, dest = o.pos[:-1], o.pos[-1]
    else:
        return c.safe()
    return _copy_targets(j, c, o, sources, dest, noclobber=noclobber, move=move)


@_rule("mv", "gmv")
def _mv(j, c, args):
    o = _opts(args, "tSZ", {"--target-directory", "--suffix", "--backup", "--context"})
    noclobber = o.has("-n", "--no-clobber", "-i", "--interactive", "-b", "--backup")
    return _transfer(j, c, o, noclobber=noclobber, move=True)


@_rule("install", "ginstall")
def _install_files(j, c, args):
    o = _opts(args, "gmotSZ", {"--group", "--mode", "--owner", "--target-directory", "--suffix"})
    if o.has("-d", "--directory"):
        return j.touch(o.pos, c)
    return _transfer(j, c, o, noclobber=o.has("-b", "--backup"), move=False)


@_rule("ln", "gln")
def _ln(j, c, args):
    o = _opts(args, "tS", {"--target-directory", "--suffix"})
    force = o.has("-f", "--force") and not o.has("-b", "--backup", "-i", "--interactive")
    target = o.value("-t", "--target-directory")
    links = []
    if target is not None:
        place = j.locate(target, c.state)
        if place.kind != "inside" or place.path is None:
            return j.write(target, c.state, c.text, overwrite=force)
        for source in o.pos:
            if source.value is None:
                return c.unknown(U_PATH)
            links.append(_lit(os.path.join(place.path, os.path.basename(source.value.rstrip("/")))))
    elif len(o.pos) == 1:
        if o.pos[0].value is None:
            return c.unknown(U_PATH)
        links.append(_lit(os.path.basename(o.pos[0].value.rstrip("/")) or "."))
    elif len(o.pos) >= 2:
        dest = o.pos[-1]
        place = j.locate(dest, c.state)
        if place.kind == "inside" and place.is_dir and not o.has("-n", "-T", "-h"):
            for source in o.pos[:-1]:
                if source.value is None:
                    return c.unknown(U_PATH)
                name = os.path.basename(source.value.rstrip("/"))
                links.append(_lit(os.path.join(place.path, name)))
        else:
            links.append(dest)
    v = c.change(C_FILES)
    for link in links:
        v = _worse(v, j.write(link, c.state, c.text, overwrite=force))
    return v


@_rule("chmod", "chown", "chgrp", "chattr", "chflags", "setfacl", "xattr", "lchown", "lchmod")
def _permissions(j, c, args):
    name = c.name
    texts = [w.value or "" for w in args]
    recursive = any(t == "--recursive" or re.fullmatch(r"-[a-zA-Z]*R[a-zA-Z]*", t) for t in texts)
    if name == "xattr":
        letters = _letters(args)
        if not letters & set("dcw"):
            return c.safe()
        if "r" in letters:
            return c.destroy(E_PERMS_TREE)
        targets = [w for w in args if not (w.value or "x").startswith("-")][-1:]
    elif name == "setfacl":
        long_values = {"--modify", "--set", "--set-file", "--remove", "--modify-file"}
        targets = _opts(args, "mMxX", long_values).pos
    else:
        # The mode, owner or attribute list comes first, unless --reference gives it.
        # chmod -x file: "-x" is a mode, not an option.
        given = any(t.startswith("--reference") for t in texts)
        targets = []
        for word, text in zip(args, texts):
            mode = re.fullmatch(r"[-+=][rwxXstugoaiAcdDjSTu,+=-]+", text)
            option = re.fullmatch(r"-[cfvhHLPR]+", text) or text.startswith("--")
            if text.startswith("-") and (option or given or not mode):
                continue
            if not given:
                given = True
                continue
            targets.append(word)
    if recursive:
        return c.destroy(E_PERMS_TREE)
    v = c.change(C_FILES)
    for target in targets:
        place = j.locate(target, c.state)
        if place.kind in ("outside", "device"):
            v = _worse(v, c.destroy(E_PERMS_OUT))
        elif place.kind == "remote":
            v = _worse(v, c.destroy(E_REMOTE_FILES))
        elif place.kind == "dynamic":
            v = _worse(v, c.unknown(U_PATH))
    return v


@_rule("truncate")
def _truncate(j, c, args):
    o = _opts(args, "sro", {"--size", "--reference"})
    return j.touch(o.pos, c, overwrite=True)


@_rule("dd")
def _dd(j, c, args):
    v = c.safe()
    for word in args:
        if word.text.startswith("of="):
            if not word.static:
                return c.unknown(U_PATH)
            v = _worse(v, j.write(_lit(word.value[3:]), c.state, c.text))
    return v


@_rule("tee")
def _tee(j, c, args):
    o = _opts(args)
    append = o.has("-a", "--append")
    return j.touch(o.pos, c, overwrite=not append)


@_rule("sed", "gsed")
def _sed(j, c, args):
    in_place, script_given, files, k = False, False, [], 0
    while k < len(args):
        text = args[k].value
        if text is not None and (text.startswith("-i") or text.startswith("--in-place")):
            in_place = True
            following = args[k + 1].value if k + 1 < len(args) else None
            if text == "-i" and following is not None and (following == "" or following[:1] == "."):
                k += 1  # BSD sed: -i '' or -i .bak
            k += 1
            continue
        if text == "-I":
            in_place = True
            k += 1
            continue
        if text in ("-e", "-f", "--expression", "--file", "-l"):
            script_given = script_given or text != "-l"
            k += 2
            continue
        if text is not None and text.startswith(("--expression=", "--file=")):
            script_given = True
            k += 1
            continue
        if text is not None and text.startswith("-") and len(text) > 1:
            if re.fullmatch(r"-[nrEsuz]*i\S*", text):
                in_place = True
            if re.fullmatch(r"-[nrEsuz]*e", text):
                script_given = True
                k += 2
                continue
            k += 1
            continue
        if not script_given:
            script_given = True
        else:
            files.append(args[k])
        k += 1
    if not in_place:
        return c.safe()
    return j.edit_in_place(files, c)


@_rule("perl")
def _perl(j, c, args):
    code, in_place, files, k = [], False, [], 0
    while k < len(args):
        text = args[k].value
        if text is None or not text.startswith("-") or text == "-":
            if code:
                files.append(args[k])
                k += 1
                continue
            break
        if text == "--":
            k += 1
            break
        letters = text[1:]
        for index, letter in enumerate(letters):
            rest = letters[index + 1 :]
            if letter in "eE":
                if rest:
                    code.append(rest)
                elif k + 1 < len(args):
                    k += 1
                    code.append(args[k].text)
                break
            if letter == "i":
                in_place = True
                break
            if letter in "IMmCdDxl0F":
                break
        k += 1
    if not code:
        rest = args[k:]
        if rest and rest[0].value is not None:
            place = j.locate(rest[0], c.state)
            if place.path in c.state.fetched:
                return c.destroy(E_DOWNLOAD_RUN)
            return c.change(C_PROGRAM)
        text = j.stdin_text(c)
        return _scan_code(j, c, text, "perl") if isinstance(text, str) else c.change(C_PROGRAM)
    files.extend(args[k:])
    v = _scan_code(j, c, "\n".join(code), "perl")
    if in_place:
        v = _worse(v, j.edit_in_place(files, c))
    return v


@_rule("awk", "gawk", "mawk", "nawk")
def _awk(j, c, args):
    program, in_place, files, k = None, False, [], 0
    while k < len(args):
        text = args[k].value
        if text in ("-f", "--file"):
            return c.change(C_PROGRAM)
        if text in ("-i", "--include") and k + 1 < len(args):
            in_place = in_place or args[k + 1].value == "inplace"
            k += 2
            continue
        if text in ("-v", "-F", "--assign", "--field-separator", "-e", "--source"):
            if text in ("-e", "--source") and k + 1 < len(args):
                program = args[k + 1]
            k += 2
            continue
        if text is not None and text.startswith("-") and len(text) > 1:
            k += 1
            continue
        if program is None:
            program = args[k]
        else:
            files.append(args[k])
        k += 1
    v = c.safe()
    if program is not None:
        v = _scan_code(j, c, program.text, "awk")
    if in_place:
        v = _worse(v, j.edit_in_place(files, c))
    return v


@_rule("sort", "gsort")
def _sort(j, c, args):
    o = _opts(args, "oktTS", {"--output", "--key", "--field-separator", "--temporary-directory"})
    out = o.value("-o", "--output")
    if out is None:
        return c.safe()
    if out.value is not None and any(word.value == out.value for word in o.pos):
        return j.edit_in_place([out], c)  # sorts a file in place
    return j.write(out, c.state, c.text)


@_rule("uniq")
def _uniq(j, c, args):
    o = _opts(args, "fsw", {"--skip-fields", "--skip-chars", "--check-chars"})
    return j.write(o.pos[1], c.state, c.text) if len(o.pos) >= 2 else c.safe()


@_rule("xxd")
def _xxd(j, c, args):
    o = _opts(args, "cgloOsn", {"-cols", "-len", "-seek", "-name"})
    return j.write(o.pos[1], c.state, c.text) if len(o.pos) >= 2 else c.safe()


@_rule("tar", "gtar", "bsdtar")
def _tar(j, c, args):
    words = list(args)
    if words and words[0].static and re.fullmatch(r"[A-Za-z]+", words[0].value or ""):
        words[0] = _lit("-" + words[0].value)  # old style: tar xzf archive
    o = _opts(words, "fCbTXKNgVLH", {"--file", "--directory", "--exclude", "--files-from"})
    letters = {flag[1:] for flag in o.flags if len(flag) == 2}
    if o.has("--remove-files", "--recursive-unlink", "--unlink-first", "-U"):
        return c.destroy(E_DELETE)
    archive = o.value("-f", "--file")
    if "x" in letters or o.has("--extract", "--get"):
        if o.has("-P", "--absolute-names"):
            return c.unknown(U_PATH)
        folder = o.value("-C", "--directory")
        if folder is not None:
            place = j.locate(folder, c.state)
            if place.kind not in ("inside", "temp", "container"):
                return j.write(folder, c.state, c.text, overwrite=False)
        return c.change(C_FILES)
    if letters & {"c", "r", "u", "A"} or o.has("--create", "--append", "--update", "--delete"):
        if archive is None or archive.value == "-":
            return c.safe()
        # Rebuilding an archive is like rebuilding any output: only its place matters.
        return j.write(archive, c.state, c.text, overwrite=False)
    return c.safe()


@_rule("unzip")
def _unzip(j, c, args):
    o = _opts(args, "dxP", set())
    if o.has("-l", "-t", "-v", "-Z", "-p", "-z"):
        return c.safe()
    folder = o.value("-d")
    if folder is not None:
        place = j.locate(folder, c.state)
        if place.kind not in ("inside", "temp", "container"):
            return j.write(folder, c.state, c.text, overwrite=False)
    return c.change(C_FILES)


@_rule("zip")
def _zip(j, c, args):
    o = _opts(args, "bntxiP", set())
    if o.has("-m", "--move"):
        return c.destroy(E_DELETE)
    return j.write(o.pos[0], c.state, c.text, overwrite=False) if o.pos else c.change(C_FILES)


@_rule("rsync")
def _rsync(j, c, args):
    o = _opts(args, "efBTM@", _RSYNC_VALUES)
    preview = o.has("-n", "--dry-run") and not o.has("--no-dry-run", "--no-n")
    deletes = any(
        flag.startswith(("--del", "--remove-s")) and flag != "--delay-updates" for flag in o.flags
    )
    if deletes and not (preview and o.flags <= _RSYNC_PREVIEW_FLAGS):
        return c.destroy(E_DELETE)
    if preview or o.has("--list-only") or len(o.pos) < 2:
        return c.safe()
    dest = o.pos[-1]
    if dest.static and re.match(r"^[^/]*:|rsync://", dest.value):
        return c.destroy(E_REMOTE_FILES)
    return j.write(dest, c.state, c.text, overwrite=False)


# Only waive a deletion warning for straightforward previews. Additional options
# can write logs or batches, or launch a custom program even in a dry run.
_RSYNC_PREVIEW_FLAGS = frozenset(
    "--dry-run --delete --delete-before --delete-during --delete-after --delete-delay "
    "--delete-excluded --archive --recursive --verbose --compress --itemize-changes "
    "--exclude --include --progress --stats --human-readable --checksum --delay-updates "
    "-n -a -v -z -r -i -h -c -P -q -t -u -l -p -g -o -D".split()
)
_RSYNC_VALUES = frozenset(
    "--rsh --exclude --include --filter --exclude-from --include-from --files-from --chmod "
    "--chown --log-file --partial-dir --temp-dir --backup-dir --suffix --compare-dest "
    "--link-dest --copy-dest --max-size --min-size --bwlimit --timeout --port "
    "--remote-option --rsync-path --password-file --out-format --info --debug".split()
)


@_rule("scp")
def _scp(j, c, args):
    o = _opts(args, "PioFJclSDX", set())
    if len(o.pos) < 2:
        return c.safe()
    dest = o.pos[-1]
    if dest.static and re.match(r"^[^/]*:|scp://", dest.value):
        return c.destroy(E_REMOTE_FILES)
    sources = [
        _lit(word.value.split(":", 1)[-1]) if word.static and ":" in word.value else word
        for word in o.pos[:-1]
    ]
    return _copy_targets(j, c, o, sources, dest, noclobber=False, move=False)


# Shells, wrappers and interpreters


def _shell_options(args):
    """(script word, runs -c text, reads standard input) for sh-like shells."""
    k, command, stdin = 0, False, False
    while k < len(args):
        text = args[k].value
        if text is None:
            break
        if text in ("-o", "+o", "-O", "+O", "--rcfile", "--init-file"):
            k += 2
            continue
        if text == "--" or text == "-":
            k += 1
            break
        if text.startswith(("-", "+")) and len(text) > 1:
            if not text.startswith("--"):
                command = command or "c" in text[1:]
                stdin = stdin or "s" in text[1:]
                if text[-1] in "oO":  # bash -euo pipefail: the option takes a value
                    k += 1
            k += 1
            continue
        break
    rest = args[k:]
    return (rest[0] if rest else None), command and rest, stdin


@_rule(*_SHELLS)
def _shell(j, c, args):
    if c.name == "busybox":
        return j.inner(args, c) if args else c.safe()
    script, command, stdin = _shell_options(args)
    if command:
        return j.code(script, c)
    if script is not None and not stdin:
        if j._word_downloads(script):
            return c.destroy(E_DOWNLOAD_RUN)
        if any(part.kind == "proc" for part in script.parts):
            v = None
            for inner in script.scripts():
                v = _worse(v, j.node(inner, c.state.copy()))
            return _worse(v, c.unknown(U_SCRIPT))
        if j.locate(script, c.state).path in c.state.fetched:
            return c.destroy(E_DOWNLOAD_RUN)
        return c.unknown(U_SCRIPT)
    return j.stdin_script(c)


@_rule("eval")
def _eval(j, c, args):
    if not args:
        return c.safe()
    if all(word.static for word in args):
        return j.text(" ".join(word.value for word in args), c.state)
    if any(j._word_downloads(word) for word in args):
        return c.destroy(E_DOWNLOAD_RUN)
    return c.unknown(U_EVAL)


@_rule("source", ".")
def _source(j, c, args):
    if not args:
        return c.safe()
    target = args[0]
    if j._word_downloads(target):
        return c.destroy(E_DOWNLOAD_RUN)
    text = target.value
    if text is not None and (
        text.endswith(("/activate", "/activate.fish", "/.cargo/env", "/nvm.sh"))
        or text in ("activate", ".cargo/env")
    ):
        return c.safe(C_SESSION)
    if text is not None and j.locate(target, c.state).path in c.state.fetched:
        return c.destroy(E_DOWNLOAD_RUN)
    if text in ("/dev/stdin", "-"):
        return j.stdin_script(c, c.state)
    return c.unknown(U_SCRIPT)


@_rule("exec", "command", "builtin", "nohup", "setsid", "unbuffer", "chronic", "time")
@_rule("caffeinate", "nice", "stdbuf", "ionice", "timeout", "gtimeout", "xvfb-run")
@_rule("dbus-run-session", "proxychains", "proxychains4", "torsocks", "tsocks", "catchsegv")
@_rule("strace", "ltrace", "valgrind", "taskset", "chrt", "numactl", "prlimit", "cpulimit")
@_rule("firejail", "faketime", "doppler", "op", "aws-vault", "with-contenv", "unshare")
def _wrapper(j, c, args):
    name = c.name
    if name == "command" and any(w.value in ("-v", "-V") for w in args[:1]):
        return c.safe()
    if name == "unshare":
        return c.destroy(E_ADMIN)
    if name in ("doppler", "op", "aws-vault"):
        texts = [w.value for w in args]
        return j.inner(args[texts.index("--") + 1 :], c) if "--" in texts else c.change(C_TOOL)
    values = {
        "exec": "a",
        "nice": "n",
        "stdbuf": "ioe",
        "ionice": "cnp",
        "timeout": "sk",
        "gtimeout": "sk",
        "caffeinate": "tw",
        "time": "fo",
        "xvfb-run": "snfe",
        "strace": "eopsuEabIOPSX",
        "ltrace": "eopsuEabIOPSX",
        "taskset": "",
        "chrt": "",
        "numactl": "",
        "proxychains": "f",
        "proxychains4": "f",
        "doppler": "pc",
        "op": "",
        "aws-vault": "",
    }.get(name, "")
    o = _opts(args, values, {"--signal", "--kill-after", "--project", "--config"}, stop=True)
    rest = o.pos
    if name in ("ionice", "taskset", "renice") and o.has("-p", "--pid"):
        return c.change(C_PROGRAM)
    if name in ("timeout", "gtimeout", "faketime", "taskset", "chrt") and rest:
        rest = rest[1:]  # the duration, time, CPU mask or priority
    if name == "exec" and not rest:
        return c.safe(C_SESSION)
    if name == "caffeinate" and not rest:
        return c.change(C_PROGRAM)
    if name == "time" and o.value("-o") is not None:
        return _worse(j.write(o.value("-o"), c.state, c.text), j.inner(rest, c))
    return j.inner(rest, c)


@_rule("sudo", "doas", "su", "pkexec", "run0", "chroot", "sudoedit", "gosu", "su-exec", "sudo-rs")
def _admin(j, c, args):
    return c.destroy(E_ADMIN)


@_rule("env")
def _env(j, c, args):
    k = 0
    while k < len(args):
        text = args[k].value
        if text is None:
            break
        if text in ("-u", "--unset", "-P"):
            k += 2
            continue
        if text in ("-C", "--chdir"):
            if k + 1 < len(args):
                c = c.moved(j.folder(args[k + 1], c.state))
            k += 2
            continue
        if text in ("-S", "--split-string") and k + 1 < len(args):
            return j.code(args[k + 1], c)
        if text.startswith("-"):
            k += 1
            continue
        if _ASSIGNMENT.match(text):
            k += 1
            continue
        break
    if k >= len(args):
        return c.safe()
    return j.run(args[k:], c)


@_rule("xargs", "gxargs")
def _xargs(j, c, args):
    o = _opts(
        args,
        "IiLlnPsdEeaR",
        {"--replace", "--max-lines", "--max-args", "--max-procs", "--delimiter", "--arg-file"},
        stop=True,
    )
    inner = list(o.pos) or [_lit("echo")]
    source = c.stdin[1] if c.stdin and c.stdin[0] == "pipe" else None
    kind = "inside" if source is not None and j._lists_workspace(source, c.state) else "dynamic"
    placeholder = _hint_word("inside") if kind == "inside" else _Word([_Part("var", "{}")], "{}")
    replace = o.value("-I", "-i", "--replace")
    if replace is not None or o.has("-i", "--replace"):
        token = replace.value if replace is not None and replace.value else "{}"
        inner = [placeholder if token in (w.value or "") else w for w in inner]
    else:
        inner.append(placeholder)
    listed, j.listed = j.listed, j._listed_roots(source, c.state) if kind == "inside" else None
    try:
        return j.inner(inner, _Call(j, c.state, c.text, None))
    finally:
        j.listed = listed


@_rule("parallel")
def _parallel(j, c, args):
    template, k = [], 0
    takes_value = {"-j", "--jobs", "-S", "--sshlogin", "--joblog", "--results", "--delay"}
    takes_value |= {"--timeout", "-N", "-n", "-L", "-I", "--colsep", "-d", "-a", "--arg-file"}
    while k < len(args) and (args[k].value or "").startswith("-"):
        k += 2 if args[k].value in takes_value else 1
    for word in args[k:]:
        if word.value in (":::", "::::", ":::+", "::::+"):
            break
        template.append(word)
    if not template:
        return j.stdin_script(c)
    if all(word.static for word in template):
        return j.text(" ".join(word.value for word in template).replace("{}", "x"), c.state.copy())
    return c.unknown(U_EVAL)


@_rule("watch")
def _watch(j, c, args):
    o = _opts(args, "nqd", {"--interval", "--differences"}, stop=True)
    if not o.pos:
        return c.safe()
    if o.has("-x", "--exec"):
        return j.inner(o.pos, c)
    if all(word.static for word in o.pos):
        return j.text(" ".join(word.value for word in o.pos), c.state.copy())
    return c.unknown(U_EVAL)


@_rule("hyperfine", "concurrently")
def _command_strings(j, c, args):
    o = _opts(args, "wrmMpcsnSPLuNk", {"--warmup", "--runs", "--prepare", "--cleanup", "--names"})
    v = c.change(C_TOOL)
    for word in [*o.pos, *o.all("-p", "--prepare", "-c", "--cleanup")]:
        v = _worse(v, j.code(word, c))
    return v


@_rule("flock")
def _flock(j, c, args):
    o = _opts(args, "wEc", {"--timeout", "--conflict-exit-code", "--command"}, stop=True)
    command = o.value("-c", "--command")
    if command is not None:
        return j.code(command, c)
    return j.inner(o.pos[1:], c)


@_rule("trap")
def _trap(j, c, args):
    if not args or args[0].value in ("-", "", "-l", "-p"):
        return c.safe()
    return j.code(args[0], c)


@_rule("cd", "pushd", "popd", "chdir")
def _cd(j, c, args):
    name = c.name
    state = c.state
    if name == "popd":
        state.cwd = state.dirs.pop() if state.dirs else None
        return c.safe(C_SESSION)
    words = [w for w in args if not (w.static and re.fullmatch(r"-[LPe@]+", w.value))]
    if name == "pushd":
        state.dirs.append(state.cwd)
    if not words:
        target = _lit(j.home)
    elif words[0].value == "-":
        state.cwd = None
        return c.safe(C_SESSION)
    else:
        target = words[0]
    place = j.locate(target, state)
    state.cwd = place.path if place.kind in ("inside", "temp", "outside") else None
    return c.safe(C_SESSION)


@_rule("export", "declare", "typeset", "local", "readonly")
def _declare(j, c, args):
    for word in args:
        first = word.parts[0] if word.parts else None
        if first is not None and first.kind == "lit" and _ASSIGNMENT.match(first.text):
            j.assign(word, c.state)
    return c.safe(C_SESSION)


@_rule("kill")
def _kill(j, c, args):
    o = _opts(args, "sn", set())
    if o.has("-l", "-L", "--list", "-0") or (o.value("-s") and o.value("-s").value == "0"):
        return c.safe()

    def own(word) -> bool:
        text = word.text
        if text == "$!" or text.startswith("%"):
            return True
        part = word.parts[0] if len(word.parts) == 1 else None
        return (
            part is not None
            and part.kind == "var"
            and c.state.vars.get(part.name) == _Hint("child")
        )

    targets = [w for w in o.pos if not (w.static and re.fullmatch(r"-[A-Z0-9]+", w.value))]
    if targets and all(own(word) for word in targets):
        return c.change(C_JOB)
    return c.destroy(E_STOP)


@_rule("pkill", "killall", "xkill", "skill", "slay", "killall5")
def _stop(j, c, args):
    return c.destroy(E_STOP)


@_rule("fuser")
def _fuser(j, c, args):
    return c.destroy(E_STOP) if any("k" in (w.value or "")[1:2] for w in args) else c.safe()


@_rule("tmux")
def _tmux(j, c, args):
    words = _words(args)
    if any(word.startswith("kill-") for word in words) or "kill-server" in words:
        return c.destroy(E_STOP)
    if any(word in ("send-keys", "send", "paste-buffer") for word in words):
        return c.unknown(U_TERMINAL)
    if not words or words[0] in ("ls", "list-sessions", "list-windows", "has-session", "info"):
        return c.safe()
    return c.change(C_PROGRAM)


@_rule("screen")
def _screen(j, c, args):
    texts = [w.text for w in args]
    if "-X" in texts and any(t in ("quit", "kill") for t in texts):
        return c.destroy(E_STOP)
    if "-X" in texts and "stuff" in texts:
        return c.unknown(U_TERMINAL)
    if any(t in ("-ls", "-list") for t in texts):
        return c.safe()
    return c.change(C_PROGRAM)


# Code given inline to interpreters

_DELETE_CODE = {
    "python": r"shutil\.rmtree|os\.(remove|unlink|rmdir|removedirs)\b|\.(unlink|rmdir)\(|"
    r"send2trash|rmtree\(",
    "node": r"\b(rmSync|rmdirSync|unlinkSync|rimraf)\b|fs(\.promises)?\.(rm|rmdir|unlink)\(",
    "perl": r"\b(unlink|rmtree|remove_tree|rmdir)\b",
    "ruby": r"FileUtils\.(rm|rm_r|rm_rf|rm_f|remove\w*|rmdir)|File\.(delete|unlink)|Dir\.(rmdir|delete|unlink)",
    "php": r"\b(unlink|rmdir)\s*\(",
    "awk": r"(?!)",
}
_KILL_CODE = {
    "python": r"os\.kill(pg)?\(",
    "node": r"process\.kill\(",
    "perl": r"\bkill\b",
    "ruby": r"Process\.kill",
    "php": r"posix_kill",
    "awk": r"(?!)",
}
_SHELL_CODE = {
    "python": r"""(?:os\.system|os\.popen|subprocess\.\w+)\(\s*(?:[rbuf]?)(['"])(.+?)\1""",
    "node": r"""(?:execSync|exec|spawnSync|execFileSync)\(\s*(['"`])(.+?)\1""",
    "perl": r"""(?:system|exec|qx)\s*\(?\s*(['"])(.+?)\1""",
    "ruby": r"""(?:system|exec|%x|spawn)\s*\(?\s*(['"])(.+?)\1""",
    "php": r"""(?:shell_exec|exec|system|passthru|popen|proc_open)\(\s*(['"])(.+?)\1""",
    "awk": r"""(?:system\(\s*|\|\s*)(")([^"]+)\1|"([^"]+)"\s*\|\s*getline""",
}
_RUNS_SHELL = {
    "python": r"os\.system|os\.popen|subprocess|pty\.spawn|os\.exec",
    "node": r"child_process|execSync|spawn",
    "perl": r"\bsystem\b|\bexec\b|`|\bqx\b",
    "ruby": r"\bsystem\b|\bexec\b|`|%x|\bspawn\b",
    "php": r"shell_exec|\bexec\b|\bsystem\b|passthru|popen|proc_open|`",
    "awk": r"system\s*\(|\|\s*getline|print[^;]*\|",
}


def _scan_code(j, c, code, language) -> _V:
    """Inline code: look for deleting files, stopping processes and shell commands."""
    if language == "awk":
        v = c.safe()
        for match in re.finditer(r"""print[^;>]*?(>>?)\s*"([^"]+)\"""", code):
            target = _lit(match.group(2))
            v = _worse(v, j.write(target, c.state, c.text, overwrite=match.group(1) == ">"))
    else:
        v = c.change(C_CODE)
    if re.search(_DELETE_CODE[language], code):
        return c.destroy(E_DELETE)
    if re.search(_KILL_CODE[language], code):
        return c.destroy(E_STOP)
    if re.search(_RUNS_SHELL[language], code):
        found = False
        for match in re.finditer(_SHELL_CODE[language], code):
            text = match.group(2) or (match.group(3) if language == "awk" else None)
            if text:
                found = True
                v = _worse(v, j.text(text, c.state.copy()))
        if language == "python":
            for match in re.finditer(r"subprocess\.\w+\(\s*\[([^\]]*)\]", code):
                items = re.findall(r"""['"]([^'"]*)['"]""", match.group(1))
                if items:
                    found = True
                    words = [_lit(item) for item in items]
                    v = _worse(v, j.run(words, _Call(j, c.state.copy(), c.text, None)))
        if not found:
            v = _worse(v, c.unknown(U_EVAL))
    return v


def _no_script(c, args) -> _V:
    """An interpreter with no script and no input: it only reports, or runs its own mode."""
    quiet = {"-V", "-v", "--version", "-h", "--help", "-VV", "--print-config"}
    return c.safe() if all(w.value in quiet for w in args) else c.change(C_PROGRAM)


@_rule("python", "pypy", "py")
def _python(j, c, args):
    k = 0
    while k < len(args):
        text = args[k].value
        if text is None:
            break
        if text == "-c":
            if k + 1 >= len(args):
                return c.safe()
            code = args[k + 1]
            if not code.static:
                if j._word_downloads(code):
                    return c.destroy(E_DOWNLOAD_RUN)
                return c.change(C_CODE)
            return _scan_code(j, c, code.value, "python")
        if text == "-m":
            if k + 1 >= len(args) or args[k + 1].value is None:
                return c.change(C_PROGRAM)
            module = args[k + 1].value
            rest = args[k + 2 :]
            if module in ("venv", "virtualenv"):
                o = _opts(rest, "p", {"--prompt", "--python"})
                return j.touch(o.pos[:1], c) if o.pos else c.change(C_TOOL)
            if module in ("json.tool", "site", "sysconfig", "platform", "this", "pydoc"):
                return c.safe()
            if module in _RULES:
                c.name = module
                return _RULES[module](j, c, rest)
            return c.change(C_TOOL)
        if text in ("-W", "-X", "-Q"):
            k += 2
            continue
        if text.startswith("-") and text != "-":
            k += 1
            continue
        break
    rest = args[k:]
    if not rest or rest[0].value == "-":
        text = j.stdin_text(c)
        if isinstance(text, str):
            return _scan_code(j, c, text, "python")
        return _no_script(c, args) if text is None else c.change(C_PROGRAM)
    script = rest[0]
    if j._word_downloads(script):
        return c.destroy(E_DOWNLOAD_RUN)
    if j.locate(script, c.state).path in c.state.fetched:
        return c.destroy(E_DOWNLOAD_RUN)
    if script.value and os.path.basename(script.value) == "manage.py":
        return _database_tool(j, c, rest[1:], "manage.py")
    return c.change(C_PROGRAM)


def _interpreter(language, flags):
    def rule(j, c, args):
        k = 0
        while k < len(args):
            text = args[k].value
            if text is None:
                break
            if text in flags:
                if k + 1 >= len(args):
                    return c.safe()
                code = args[k + 1]
                if not code.static:
                    return (
                        c.destroy(E_DOWNLOAD_RUN) if j._word_downloads(code) else c.change(C_CODE)
                    )
                return _scan_code(j, c, code.value, language)
            if text.startswith("-") and text != "-":
                k += 1
                continue
            break
        rest = args[k:]
        if not rest or rest[0].value == "-":
            text = j.stdin_text(c)
            if isinstance(text, str):
                return _scan_code(j, c, text, language)
            return _no_script(c, args) if text is None else c.change(C_PROGRAM)
        if j._word_downloads(rest[0]) or j.locate(rest[0], c.state).path in c.state.fetched:
            return c.destroy(E_DOWNLOAD_RUN)
        if language == "php" and rest[0].value == "artisan":
            return _database_tool(j, c, rest[1:], "artisan")
        return c.change(C_PROGRAM)

    return rule


_RULES["node"] = _RULES["nodejs"] = _interpreter("node", {"-e", "--eval", "-p", "--print"})
_RULES["ruby"] = _interpreter("ruby", {"-e"})
_RULES["php"] = _interpreter("php", {"-r"})


@_rule("osascript")
def _osascript(j, c, args):
    code = "\n".join(w.text for w in args)
    if re.search(r"\b(shut ?down|restart|sleep|log out)\b", code, re.I):
        return c.destroy(E_POWER)
    if re.search(r"\b(delete|empty (the )?trash|erase)\b", code, re.I):
        return c.destroy(E_DELETE)
    v = c.change(C_CODE)
    for match in re.finditer(r'do shell script\s+"([^"]+)"', code):
        v = _worse(v, j.text(match.group(1), c.state.copy()))
    return v


# Version control


_GIT_READ = frozenset(
    """status diff log show blame annotate shortlog describe rev-parse rev-list ls-files ls-tree
    ls-remote cat-file show-ref for-each-ref show-branch merge-base name-rev count-objects grep
    whatchanged var version help check-ignore check-attr check-ref-format check-mailmap cherry
    range-diff diff-tree diff-files diff-index verify-commit verify-tag verify-pack
    get-tar-commit-id column request-pull fsck merge-tree patch-id interpret-trailers
    stripspace show-index fmt-merge-msg""".split()
)
_GIT_CHANGE = frozenset(
    """add fetch init bisect apply am format-patch difftool mergetool maintenance
    sparse-checkout hash-object update-index write-tree commit-tree mktag mktree pack-refs
    repack credential daemon instaweb svn p4 cvsimport bundle restore-mtime rerere notes
    citool gui gitk revert cherry-pick merge pull clone remote stash branch tag checkout
    switch restore reset clean rm mv commit rebase push gc prune reflog filter-branch
    filter-repo replace update-ref symbolic-ref worktree submodule config lfs archive
    read-tree checkout-index send-email bugreport scalar""".split()
)
_GIT_DIFF_OUTPUT = frozenset(
    "diff log show shortlog whatchanged range-diff diff-tree diff-files diff-index rev-list "
    "format-patch blame annotate".split()
)


# These short options consume the rest of their word or the following word.
# In particular, -oenv=test is a push option, not a dry run (-n).
_GIT_OPTION_VALUES = {
    "push": ("o", {"--push-option", "--repo", "--receive-pack", "--exec"}),
    "clean": ("e", {"--exclude"}),
    "rm": ("", {"--pathspec-from-file"}),
    "prune": ("", {"--expire"}),
    "checkout": ("bB", {"--orphan", "--conflict", "--pathspec-from-file"}),
    "switch": ("cC", {"--orphan", "--conflict"}),
    "tag": ("mFu", {"--message", "--file", "--local-user"}),
}


def _letters(words) -> set[str]:
    out = set()
    for word in words:
        text = word.value or ""
        if text.startswith("-") and not text.startswith("--"):
            out.update(text[1:])
    return out


@_rule("git", "hub")
def _git(j, c, args):
    k = 0
    while k < len(args):
        text = args[k].value
        if text is None:
            break
        if text == "-C" and k + 1 < len(args):
            c = c.moved(j.folder(args[k + 1], c.state))
            k += 2
            continue
        if text in ("-c", "--git-dir", "--work-tree", "--namespace", "--config-env", "--exec-path"):
            k += 2
            continue
        if text.startswith("-"):
            k += 1
            continue
        break
    if k >= len(args):
        return c.safe()
    if k and j.restrictions:
        j.restrict(c.name, args[k:])
    sub = args[k].value
    rest = args[k + 1 :]
    if sub is None:
        return c.unknown(U_VARIABLE)
    return _git_sub(j, c, sub, rest)


def _git_sub(j, c, sub, rest):
    words = [w.value or "" for w in rest]
    dashdash = words.index("--") if "--" in words else len(words)
    flags = {w for w in words[:dashdash] if w.startswith("-")}
    letters = _letters(rest[:dashdash])
    if sub in _GIT_OPTION_VALUES:
        options = _opts(rest, *_GIT_OPTION_VALUES[sub])
        flags = options.flags
        letters = {flag[1:] for flag in flags if len(flag) == 2}
    pos = [w for w in rest[:dashdash] if not (w.value or "x").startswith("-")]
    after = rest[dashdash + 1 :]
    first = (pos[0].value or "") if pos else ""

    def has(*names):
        return any(name in flags or any(f.startswith(name + "=") for f in flags) for name in names)

    def dry_run():
        return ("n" in letters or has("--dry-run")) and not has("--no-dry-run")

    def undone(paths, effect=E_DISCARD, label=C_UNDO_DISCARD):
        """A change to working-tree files only: undoable when /undo holds every path."""
        return c.change(label) if paths and j.undoable(paths, c.state) else c.destroy(effect)

    if words == ["-h"] and sub in {
        "push",
        "clean",
        "rm",
        "rebase",
        "reset",
        "restore",
        "branch",
        "stash",
        "worktree",
        "checkout",
        "tag",
        "prune",
        "config",
        "cherry-pick",
    }:
        return c.safe()
    if (
        sub in _GIT_DIFF_OUTPUT
        or sub == "stash"
        and first in ("show", "list")
        or sub == "reflog"
        and first not in ("expire", "delete", "drop")
    ):
        # Git opens these files itself, sometimes even before failing on
        # another argument. Check every destination, including repeated flags.
        outputs = []
        for i, word in enumerate(rest[:dashdash]):
            if words[i] == "--output" and i + 1 < len(rest):
                outputs.append(rest[i + 1])
            elif words[i].startswith("--output="):
                outputs.append(_lit(words[i].partition("=")[2]))
            elif word.value is None and word.text.startswith("--output="):
                return c.unknown(U_PATH)
        if outputs:
            return j.touch(outputs, c, overwrite=True)
    if sub in _GIT_READ:
        return c.safe()
    if sub == "branch":
        if "d" in letters or "D" in letters or has("--delete"):
            return c.destroy(E_REFS)
        if "M" in letters or "C" in letters or ("f" in letters or has("--force")) and pos:
            return c.destroy(E_REFS)
        if "m" in letters or "c" in letters or has("--move", "--copy", "--set-upstream-to"):
            return c.change(C_VCS)
        if not pos or has("--list", "--contains", "--merged", "--no-merged", "--points-at"):
            return c.safe()
        if letters & {"a", "r", "l", "v"} or has("--show-current", "--all", "--remotes"):
            return c.safe()
        return c.change(C_VCS)
    if sub == "tag":
        if "d" in letters or "f" in letters or has("--delete", "--force"):
            return c.destroy(E_REFS)
        if not pos or "l" in letters or "v" in letters or has("--list", "--verify", "--contains"):
            return c.safe()
        return c.change(C_VCS)
    if sub == "checkout":
        if "f" in letters or has("--force", "--patch") or "p" in letters:
            return c.destroy(E_DISCARD)
        if "B" in letters:
            return c.destroy(E_REFS)
        if after:
            # With a commit before --, the index changes too, which undo cannot put back.
            return undone(after) if not pos else c.destroy(E_DISCARD)
        if has("--ours", "--theirs"):
            return c.destroy(E_DISCARD)
        if "b" in letters or has("--orphan"):
            return c.change(C_VCS)
        named = [w for w in pos if w.value not in (None,)]
        if len(pos) >= 2:
            return c.destroy(E_DISCARD)
        if len(named) == 1:
            word = named[0]
            if word.value in (".", "*", ":/") or word.glob:
                return undone([word]) if word.value != ":/" else c.destroy(E_DISCARD)
            place = j.locate(word, c.state)
            if place.kind == "inside" and place.exists:
                return undone([word])
        return c.change(C_VCS)
    if sub == "switch":
        if "C" in letters or has("--force-create"):
            return c.destroy(E_REFS)
        if "f" in letters or has("--force", "--discard-changes"):
            return c.destroy(E_DISCARD)
        return c.change(C_VCS)
    if sub == "restore":
        staged = ("S" in letters or has("--staged")) and not has("--no-staged")
        worktree = "W" in letters or has("--worktree")
        if staged and not worktree:
            return c.change(C_VCS)
        if staged or "s" in letters or has("--source", "--pathspec-from-file"):
            return c.destroy(E_DISCARD)  # the index changes, or a word is not a path
        return undone(after or pos)
    if sub == "reset":
        if has("--hard", "--merge", "--keep"):
            return c.destroy(E_DISCARD)
        if "p" in letters or has("--patch") or after or not pos:
            return c.change(C_VCS)
        if first in ("HEAD", "@"):
            return c.change(C_VCS)
        place = j.locate(pos[0], c.state)
        if place.kind == "inside" and place.exists:
            return c.change(C_VCS)
        return c.destroy(E_HISTORY)
    if sub == "clean":
        if dry_run():
            return c.safe()
        if letters & {"x", "X", "e"} or has("--exclude"):
            return c.destroy(E_UNTRACKED)  # ignored files are not saved; -e takes a value
        return undone(after or pos or [_lit(".")], E_UNTRACKED, C_UNDO_UNTRACKED)
    if sub == "rm":
        if has("--cached") and not has("--no-cached"):
            return c.change(C_VCS)
        return c.safe() if dry_run() else c.destroy(E_DELETE)
    if sub == "mv":
        return c.destroy(E_OVERWRITE) if "f" in letters or has("--force") else c.change(C_VCS)
    if sub == "stash":
        if first in ("drop", "clear"):
            return c.destroy(E_STASH)
        if first in ("list", "show"):
            return c.safe()
        return c.change(C_VCS)
    if sub == "commit":
        return c.destroy(E_HISTORY) if has("--amend") else c.change(C_VCS)
    if sub == "rebase":
        return c.safe() if has("--show-current-patch") else c.destroy(E_HISTORY)
    if sub == "pull":
        rebase = "r" in letters or any(
            f == "--rebase" or f.startswith("--rebase=") and f not in ("--rebase=false",)
            for f in flags
        )
        if rebase:
            return c.destroy(E_HISTORY)
        if "f" in letters or has("--force"):
            return c.destroy(E_REFS)
        return c.change(C_VCS)
    if sub == "push":
        if dry_run():
            return c.safe()
        if "d" in letters or has("--delete", "--prune"):
            return c.destroy(E_REFS)
        refspecs = [w.value or "" for w in pos[1:]]
        if any(r.startswith(":") and len(r) > 1 for r in refspecs):
            return c.destroy(E_REFS)
        if "f" in letters or has(
            "--force", "--force-with-lease", "--force-if-includes", "--mirror"
        ):
            return c.destroy(E_FORCE_PUSH)
        if any(r.startswith("+") for r in refspecs):
            return c.destroy(E_FORCE_PUSH)
        return c.destroy(E_PUSH)
    if sub in ("merge", "cherry-pick", "revert", "am"):
        if has("--abort", "--skip"):
            return c.destroy(E_DISCARD)
        return c.change(C_VCS)
    if sub == "fetch":
        return c.change(C_VCS)
    if sub == "remote":
        return c.change(C_VCS) if pos and first not in ("show", "get-url") else c.safe()
    if sub == "config":
        return _git_config(j, c, rest)
    if sub == "gc":
        prune = any(f in ("--prune=now", "--prune=all") for f in flags)
        return c.destroy(E_PRUNE) if prune else c.change(C_VCS)
    if sub == "prune":
        return c.safe() if dry_run() else c.destroy(E_PRUNE)
    if sub == "reflog":
        return c.destroy(E_PRUNE) if first in ("expire", "delete", "drop") else c.safe()
    if sub in ("filter-branch", "filter-repo"):
        return c.destroy(E_HISTORY)
    if sub == "replace":
        if "d" in letters or has("--delete"):
            return c.destroy(E_REFS)
        return c.safe() if not pos or "l" in letters or has("--list") else c.change(C_VCS)
    if sub == "update-ref":
        return c.destroy(E_REFS)
    if sub == "symbolic-ref":
        if "d" in letters or has("--delete"):
            return c.destroy(E_REFS)
        return c.change(C_VCS) if len(pos) >= 2 else c.safe()
    if sub == "worktree":
        if first == "remove":
            return c.destroy(E_DELETE)
        if first == "list":
            return c.safe()
        if first == "add" and len(pos) >= 2:
            o = _opts(rest[1:], "bB", set())
            if "B" in letters:
                return c.destroy(E_REFS)
            return j.write(o.pos[0], c.state, c.text, overwrite=False) if o.pos else c.change()
        return c.change(C_VCS)
    if sub == "submodule":
        if first == "deinit":
            return c.destroy(E_DELETE)
        if first == "foreach":
            command = [
                w for w in rest[1:] if (w.value or "") not in ("--recursive", "-q", "--quiet")
            ]
            if all(w.static for w in command):
                return j.text(" ".join(w.value for w in command), c.state.copy())
            return c.unknown(U_EVAL)
        if first == "update" and ("f" in letters or has("--force")):
            return c.destroy(E_DISCARD)
        return c.safe() if first in ("status", "summary", "") and not pos[1:] else c.change(C_VCS)
    if sub == "notes":
        if first in ("remove", "prune"):
            return c.destroy(E_REFS)
        return c.safe() if first in ("", "list", "show") else c.change(C_VCS)
    if sub == "clone":
        o = _opts(rest, "bocju", {"--branch", "--origin", "--depth", "--reference", "--config"})
        if len(o.pos) >= 2:
            return j.write(o.pos[1], c.state, c.text, overwrite=False)
        return c.change(C_VCS)
    if sub == "init":
        return j.write(pos[0], c.state, c.text, overwrite=False) if pos else c.change(C_VCS)
    if sub == "lfs":
        return c.destroy(E_PRUNE) if first == "prune" else c.change(C_VCS)
    if sub == "archive":
        out = _opts(rest, "o", {"--output"}).value("-o", "--output")
        return j.write(out, c.state, c.text) if out is not None else c.safe()
    if sub == "read-tree":
        return c.destroy(E_DISCARD) if has("--reset") and "u" in letters else c.change(C_VCS)
    if sub == "checkout-index":
        return c.destroy(E_DISCARD) if "f" in letters or has("--force") else c.change(C_VCS)
    if sub == "send-email":
        return c.destroy(E_REMOTE_CHANGE)
    if sub in _GIT_CHANGE:
        return c.change(C_VCS)
    return c.unknown(U_GIT)


def _git_config_options(rest):
    """Support both 'config get key' and the traditional 'config key [value]'."""
    sub = rest[0].value if rest else None
    writes = {"set", "unset", "rename-section", "remove-section", "edit"}
    reads = {"get", "list"}
    args = rest[1:] if sub in writes or sub in reads else rest
    options = _opts(
        args, "f", {"--file", "--blob", "--type", "--default", "--comment", "--value"}, stop=True
    )
    readers = {"--get", "--get-all", "--get-regexp", "--get-urlmatch", "--list", "-l"}
    readers |= {"--get-color", "--get-colorbool"}
    writers = {"--unset", "--unset-all", "--add", "--replace-all", "--rename-section"}
    writers |= {"--remove-section", "-e", "--edit"}
    if sub in writes or options.flags & writers:
        return options, True
    if sub in reads or options.flags & readers:
        return options, False
    return options, len(options.pos) > 1


def git_config_writes(arguments: list[str]) -> bool:
    """Use the same option semantics in the approval check for program settings."""
    return _git_config_options([_lit(arg) for arg in arguments])[1]


def _git_config(j, c, rest):
    options, write = _git_config_options(rest)
    if not write:
        return c.safe()
    outside = options.has("--global", "--system")
    file = options.value("-f", "--file")
    if file is not None:
        outside = j.locate(file, c.state).kind not in ("inside", "temp")
    return c.destroy(E_SETTINGS) if outside else c.change(C_VCS)


@_rule("hg")
def _hg(j, c, args):
    words, flags = _words(args), {w.value for w in args if w.static}
    sub = words[0] if words else ""
    if sub in ("strip", "prune", "rollback", "histedit", "rebase", "purge", "clean"):
        return c.destroy(E_HISTORY if sub not in ("purge", "clean") else E_UNTRACKED)
    if (
        sub in ("revert",)
        or sub in ("update", "up", "checkout", "co")
        and flags & {"-C", "--clean"}
    ):
        return c.destroy(E_DISCARD)
    if sub in ("commit", "ci") and "--amend" in flags:
        return c.destroy(E_HISTORY)
    if sub == "push":
        return c.destroy(E_FORCE_PUSH if flags & {"-f", "--force"} else E_PUSH)
    if sub in ("status", "st", "diff", "log", "show", "annotate", "blame", "cat", "heads", "id"):
        return c.safe()
    if sub in ("remove", "rm", "forget"):
        return c.destroy(E_DELETE) if sub != "forget" else c.change(C_VCS)
    return c.change(C_VCS)


@_rule("svn")
def _svn(j, c, args):
    words, flags = _words(args), {w.value for w in args if w.static}
    sub = words[0] if words else ""
    if sub == "revert":
        return c.destroy(E_DISCARD)
    if sub in ("delete", "del", "remove", "rm"):
        return c.destroy(E_DELETE)
    if sub == "cleanup" and flags & {"--remove-unversioned", "--remove-ignored"}:
        return c.destroy(E_UNTRACKED)
    if sub in ("commit", "ci", "import", "copy", "cp", "move", "mv", "mkdir", "lock"):
        return c.destroy(E_PUSH) if sub in ("commit", "ci", "import") else c.change(C_VCS)
    if sub in ("status", "st", "diff", "di", "log", "info", "cat", "list", "ls", "blame"):
        return c.safe()
    return c.change(C_VCS)


# Hosted services: gh, glab


@_rule("gh", "glab")
def _gh(j, c, args):
    words = _words(args)
    if not words:
        return c.safe()
    if words[0] == "api":
        o = _opts(args, "XfFHpq", {"--method", "--field", "--raw-field", "--input", "--header"})
        method = (o.value("-X", "--method").text if o.value("-X", "--method") else "").upper()
        fields = o.has("-f", "-F", "--field", "--raw-field", "--input")
        if method == "DELETE":
            return c.destroy(E_REMOTE_DELETE)
        if method in ("POST", "PUT", "PATCH") or fields and not method:
            return c.destroy(E_REMOTE_CHANGE)
        return c.safe()
    if any(word in ("delete", "delete-asset", "remove", "rm") for word in words[:3]):
        if words[0] in ("alias", "config"):
            return c.change(C_TOOL)
        if words[0] == "extension":
            return c.destroy(E_UNINSTALL)
        return c.destroy(E_REMOTE_DELETE)
    second = words[1] if len(words) > 1 else ""
    if words[0] in ("search", "status", "browse", "help", "version", "completion"):
        return c.safe()
    if second in ("view", "list", "ls", "status", "diff", "checks", "watch", "verify"):
        return c.safe()
    # Signing in, and the tool's settings, change files outside the workspace.
    if words[0] == "auth":
        return c.safe() if second == "status" else c.destroy(E_SETTINGS)
    if words[0] == "config":
        return c.safe() if second in ("get", "list") else c.destroy(E_SETTINGS)
    if second in ("clone", "checkout", "download", "co"):
        return c.change(C_TOOL)
    if words[0] in ("alias", "codespace", "cs"):
        return c.change(C_TOOL)
    if words[0] == "extension":
        return c.destroy(E_INSTALL) if second in ("install", "upgrade") else c.safe()
    return c.destroy(E_REMOTE_CHANGE)


# Network


_CURL_VALUES = frozenset(
    "--output --output-dir --request --data --data-raw --data-binary --data-urlencode --json "
    "--form --form-string --upload-file --header --user --user-agent --referer --cookie "
    "--cookie-jar --dump-header --config --max-time --connect-timeout --write-out --proxy "
    "--url --retry --limit-rate --max-filesize --resolve --interface --cacert --cert --key "
    "--range --continue-at".split()
)
_WGET_VALUES = frozenset(
    "--output-document --output-file --append-output --directory-prefix --input-file "
    "--method --body-data --post-data --post-file --user-agent --header --execute --tries "
    "--timeout --wait --quota --level --accept --reject --domains --user --password "
    "--body-file".split()
)


def _local_url(text: str | None) -> bool:
    if not text:
        return False
    host = re.sub(r"^[a-zA-Z][a-zA-Z0-9+.-]*://", "", text).split("/", 1)[0]
    host = host.rsplit("@", 1)[-1]
    host = host[1:].split("]", 1)[0] if host.startswith("[") else host.split(":", 1)[0]
    host = host.lower()
    return (
        host in ("localhost", "0.0.0.0", "::1")
        or host.startswith("127.")
        or host.endswith(".localhost")
    )


def _url_name(text: str | None) -> str | None:
    if not text:
        return None
    path = re.sub(r"^[a-zA-Z][a-zA-Z0-9+.-]*://[^/]*", "", text).split("?", 1)[0].split("#", 1)[0]
    name = path.rstrip("/").rsplit("/", 1)[-1]
    return name or None


def _request(c, method, urls, *, sends) -> _V | None:
    if method == "DELETE":
        return c.destroy(E_REMOTE_DELETE)
    if method in ("POST", "PUT", "PATCH") or sends:
        if urls and all(_local_url(word.value) for word in urls):
            return c.change(C_REQUEST)
        return c.unknown(U_REQUEST)
    return None


@_rule("curl")
def _curl(j, c, args):
    o = _opts(args, "oDXdHuAebcKmrwxCEFTYyzQU", _CURL_VALUES)
    urls = o.pos + o.all("--url")
    method = (o.value("-X", "--request").text if o.value("-X", "--request") else "").upper()
    sends = o.has("-d", "--data", "--data-raw", "--data-binary", "--data-urlencode", "--json")
    sends = sends or o.has("-F", "--form", "--form-string", "-T", "--upload-file")
    v = c.safe()
    folder = o.value("--output-dir")
    for out in o.all("-o", "--output", "-D", "--dump-header", "-c", "--cookie-jar"):
        if out.value == "-":
            continue
        if folder is not None and out.value and not out.value.startswith("/"):
            out = _lit(os.path.join(folder.text, out.value))
        v = _worse(v, j.write(out, c.state, c.text))
        _remember_download(j, c, out)
    if o.has("-O", "--remote-name", "--remote-name-all"):
        for url in urls:
            name = _url_name(url.value)
            if name is None:
                v = _worse(v, c.unknown(U_PATH))
                continue
            target = _lit(os.path.join(folder.text, name) if folder is not None else name)
            v = _worse(v, j.write(target, c.state, c.text))
            _remember_download(j, c, target)
    return _worse(v, _request(c, method, urls, sends=sends))


def _remember_download(j, c, word):
    place = j.locate(word, c.state)
    if place.path:
        c.state.fetched.add(place.path)


@_rule("wget", "wget2")
def _wget(j, c, args):
    o = _opts(args, "OoaPiUeTtwQlADIXR", _WGET_VALUES)
    urls = o.pos
    method = (o.value("--method").text if o.value("--method") else "").upper()
    sends = o.has("--post-data", "--post-file", "--body-data", "--body-file")
    v = c.safe()
    for log in o.all("-o", "--output-file"):
        v = _worse(v, j.write(log, c.state, c.text))
    out = o.value("-O", "--output-document")
    folder = o.value("-P", "--directory-prefix")
    if out is not None and out.value != "-":
        v = _worse(v, j.write(out, c.state, c.text))
        _remember_download(j, c, out)
    elif out is None:
        if folder is not None:
            v = _worse(v, j.write(folder, c.state, c.text, overwrite=False))
        for url in urls:
            name = _url_name(url.value) or "index.html"
            target = _lit(os.path.join(folder.text, name) if folder is not None else name)
            v = _worse(v, j.write(target, c.state, c.text, overwrite=False))
            _remember_download(j, c, target)
    return _worse(v, _request(c, method, urls, sends=sends))


@_rule("http", "https", "xh", "xhs", "httpie")
def _httpie(j, c, args):
    o = _opts(args, "oa", {"--output", "--auth", "--session"})
    words = [w for w in o.pos]
    method = ""
    if words and (words[0].value or "").upper() in ("GET", "POST", "PUT", "PATCH", "DELETE"):
        method = words.pop(0).value.upper()
    sends = any(re.search(r"(?<!:)=|:=|@", w.text) for w in words[1:])
    v = c.safe()
    out = o.value("-o", "--output")
    if out is not None:
        v = _worse(v, j.write(out, c.state, c.text))
    return _worse(v, _request(c, method, words[:1], sends=sends))


# A raw connection or a mail program: what it sends cannot be read from the command.
_RAW_ADDRESS = re.compile(r"^(?:[A-Za-z0-9-]+:)?([^:]+)(?::\d+)?(?:,.*)?$")


@_rule("nc", "netcat", "ncat", "socat", "telnet", "ftp", "sftp", "tftp")
def _connect(j, c, args):
    hosts = []
    for word in _words(args):
        if word.startswith("-") or word.isdigit() or word.upper() in ("-", "STDIO", "STDIN"):
            continue
        match = _RAW_ADDRESS.match(word.rsplit("@", 1)[-1])
        hosts.append(match.group(1) if match else word)
    if all(_local_url(host) for host in hosts):
        return c.change(C_REQUEST)
    return c.unknown(U_REQUEST)


@_rule("mail", "mailx", "sendmail", "msmtp", "mutt", "s-nail")
def _mail(j, c, args):
    return c.unknown(U_REQUEST)


@_rule("ssh", "autossh")
def _ssh(j, c, args):
    o = _opts(args, "bcDEeFIiJLlmOopQRSWwB", set(), stop=True)
    if o.has("-O"):
        return c.safe()
    if not o.pos:
        return c.safe()
    remote = c.state.copy()
    remote.remote, remote.cwd = True, None
    command = o.pos[1:]
    if not command:
        if c.stdin is None:
            return c.change(C_PROGRAM)
        return j.stdin_script(c, remote)
    if all(word.static for word in command):
        return j.text(" ".join(word.value for word in command), remote, c.stdin)
    if any(j._word_downloads(word) for word in command):
        return c.destroy(E_DOWNLOAD_RUN)
    return c.unknown(U_EVAL)


@_rule("sshpass")
def _sshpass(j, c, args):
    o = _opts(args, "pfde", set(), stop=True)
    return j.inner(o.pos, c)


# Packages and environments


def _sub_after(args, values=frozenset(), short=""):
    o = _opts(args, short, values, stop=True)
    pos = o.pos
    sub = pos[0].value.lower() if pos and pos[0].value else ""
    return o, sub, pos[1:]


@_rule("npm", "pnpm", "yarn", "bun", "cnpm")
def _npm(j, c, args):
    tool = c.name
    o, sub, rest = _sub_after(args, {"--prefix", "--workspace", "--registry", "--cache"}, "Cw")
    all_flags = _opts(args).flags
    global_ = bool(all_flags & {"-g", "--global"}) or any(
        w.value == "global" for w in _opts(args).all("--location")
    )
    words = _words(rest)
    if tool == "yarn" and sub == "global":
        sub, global_ = (words[0] if words else ""), True
    if tool == "pnpm" and sub == "store":
        return c.destroy(E_UNINSTALL) if words[:1] == ["prune"] else c.safe()
    if sub in ("uninstall", "remove", "rm", "r", "un", "unlink"):
        return c.destroy(E_UNINSTALL)
    if sub in ("publish",) or tool == "yarn" and sub == "npm" and words[:1] == ["publish"]:
        return c.destroy(E_PUBLISH)
    if sub in ("unpublish", "deprecate", "dist-tag", "owner", "access", "team", "org", "token"):
        return c.destroy(E_PUBLISH)
    if sub == "cache":
        return c.destroy(E_UNINSTALL) if words[:1] in (["clean"], ["rm"], ["clear"]) else c.safe()
    if sub in ("config", "c") and tool == "npm":
        writes = words[:1] in (["set"], ["delete"], ["rm"], ["edit"], ["fix"])
        project = any(w.value == "project" for w in _opts(args).all("--location"))
        return c.destroy(E_SETTINGS) if writes and not project else c.safe()
    if sub in ("login", "logout", "adduser", "add-user"):
        return c.destroy(E_SETTINGS)  # the registry's saved token, outside the workspace
    if sub in ("exec", "x", "dlx") or tool == "bun" and sub == "x":
        inner = _opts(rest, "pc", {"--package", "--call"}, stop=True)
        call = inner.value("-c", "--call")
        if call is not None:
            return j.code(call, c)
        return _package_command(j, c, inner.pos)
    if sub in ("install", "i", "add", "in", "isntall", "update", "up", "upgrade", "link", "ln"):
        if global_ or sub in ("link", "ln") and not words:
            return c.destroy(E_INSTALL)
        return c.change(C_TOOL)
    if tool == "bun" and sub == "upgrade":
        return c.destroy(E_INSTALL)
    if sub in ("ls", "list", "ll", "la", "outdated", "view", "info", "show", "v", "search", "s"):
        return c.safe()
    if sub in ("doctor", "whoami", "ping", "explain", "why", "root", "bin", "prefix", "help"):
        return c.safe()
    if sub in ("docs", "home", "repo", "bugs", "query", "sbom", "fund", "licenses"):
        return c.safe()
    if sub == "audit":
        return c.change(C_TOOL) if "fix" in words else c.safe()
    if tool == "bun" and sub and sub not in _BUN_SUBCOMMANDS:
        return _interpreter("node", {"-e", "--eval", "-p", "--print"})(j, c, args)
    return c.change(C_TOOL)


_BUN_SUBCOMMANDS = frozenset(
    "run test build create init pm dev install i add remove rm update link unlink outdated "
    "publish patch repl upgrade x exec".split()
)


def _package_command(j, c, words):
    """npx pkg args: judge the package's command by its name."""
    if not words or words[0].value is None:
        return c.change(C_PROGRAM)
    name = words[0].value
    if name.startswith("@"):
        name = name.split("/", 1)[-1]
    name = name.split("@", 1)[0]
    return j.run([_lit(name), *words[1:]], c)


@_rule("npx", "bunx", "pnpx", "uvx")
def _npx(j, c, args):
    o = _opts(args, "pc", {"--package", "--call", "--from", "--with", "--python"}, stop=True)
    call = o.value("-c", "--call")
    if call is not None:
        return j.code(call, c)
    return _package_command(j, c, o.pos)


@_rule("corepack")
def _corepack(j, c, args):
    words = _words(args)
    return c.destroy(E_INSTALL) if words[:1] in (["enable"], ["disable"], ["install"]) else c.safe()


@_rule("pip")
def _pip(j, c, args):
    values = {"--requirement", "--constraint", "--target", "--prefix", "--root", "--index-url"}
    values |= {"--extra-index-url", "--find-links", "--python", "--log", "--cache-dir", "--src"}
    o = _opts(args, "rctiefdw", values | {"--dest", "--wheel-dir", "--editable"})
    words = _words(o.pos)
    sub = words[0] if words else ""
    if sub in ("uninstall", "remove"):
        return c.destroy(E_UNINSTALL)
    if sub == "install":
        if o.has("--user", "--break-system-packages", "--system"):
            return c.destroy(E_INSTALL)
        for folder in o.all("-t", "--target", "--prefix", "--root"):
            if j.locate(folder, c.state).kind not in ("inside", "temp"):
                return c.destroy(E_INSTALL)
        return c.change(C_TOOL)
    if sub in ("download", "wheel"):
        folder = o.value("-d", "--dest", "-w", "--wheel-dir")
        if folder is not None:
            return j.write(folder, c.state, c.text, overwrite=False)
        return c.change(C_TOOL)
    if sub == "cache":
        return c.destroy(E_UNINSTALL) if words[1:2] in (["purge"], ["remove"]) else c.safe()
    if sub == "config":
        return c.destroy(E_SETTINGS) if words[1:2] in (["set"], ["unset"], ["edit"]) else c.safe()
    if sub in ("freeze", "list", "show", "check", "search", "index", "inspect", "debug", "hash"):
        return c.safe()
    return c.change(C_TOOL)


@_rule("twine")
def _twine(j, c, args):
    return c.destroy(E_PUBLISH) if _words(args)[:1] == ["upload"] else c.safe()


@_rule("uv")
def _uv(j, c, args):
    o, sub, rest = _sub_after(args, {"--directory", "--project", "--python", "--cache-dir"})
    words = _words(rest)
    if sub == "pip":
        return _pip(j, c, rest)
    if sub == "remove":
        return c.destroy(E_UNINSTALL)
    if sub == "run":
        values = {"--with", "--python", "--project", "--package", "--extra", "--group"}
        values |= {"--env-file", "--directory"}
        return j.inner(_opts(rest, "pw", values, stop=True).pos, c)
    if sub == "tool":
        action = words[0] if words else ""
        if action in ("install", "upgrade"):
            return c.destroy(E_INSTALL)
        if action == "uninstall":
            return c.destroy(E_UNINSTALL)
        if action == "run":
            inner = _opts(rest[1:], "", {"--from", "--with", "--python"}, stop=True)
            return _package_command(j, c, inner.pos)
        return c.safe()
    if sub == "python":
        action = words[0] if words else ""
        if action in ("install", "upgrade"):
            return c.destroy(E_INSTALL)
        if action == "uninstall":
            return c.destroy(E_UNINSTALL)
        return c.change(C_TOOL) if action == "pin" else c.safe()
    if sub == "cache":
        return c.destroy(E_UNINSTALL) if words[:1] in (["clean"], ["prune"]) else c.safe()
    if sub == "self":
        return c.destroy(E_INSTALL)
    if sub == "publish":
        return c.destroy(E_PUBLISH)
    if sub in ("version", "help", "tree") and not words:
        return c.safe()
    return c.change(C_TOOL)


@_rule("pipx")
def _pipx(j, c, args):
    o, sub, rest = _sub_after(args)
    if sub in ("uninstall", "uninstall-all"):
        return c.destroy(E_UNINSTALL)
    if sub == "run":
        return _package_command(j, c, _opts(rest, "", {"--spec", "--python"}, stop=True).pos)
    if sub in ("list", "environment", ""):
        return c.safe()
    return c.destroy(E_INSTALL)  # every other pipx command changes its own environments


@_rule("poetry", "pipenv", "pdm", "hatch", "rye")
def _python_project(j, c, args):
    o, sub, rest = _sub_after(args, {"--directory", "-C", "--project", "-P"})
    words = _words(rest)
    if sub == "run":
        return j.inner(rest, c)
    if sub in ("remove", "uninstall", "rm", "--rm"):
        return c.destroy(E_UNINSTALL)
    if sub == "env" and words[:1] in (["remove"], ["prune"]):
        return c.destroy(E_UNINSTALL)
    if sub == "cache" and words[:1] in (["clear"], ["clean"]):
        return c.destroy(E_UNINSTALL)
    if sub == "publish":
        return c.destroy(E_PUBLISH)
    if sub == "self" or sub == "tools" and words[:1] == ["install"]:
        return c.destroy(E_INSTALL)
    if sub == "tools" and words[:1] == ["uninstall"]:
        return c.destroy(E_UNINSTALL)
    if sub == "config" and len(words) >= 2 and "--local" not in {w.value for w in rest}:
        return c.destroy(E_SETTINGS)
    if sub in ("show", "check", "search", "about", "graph", "--venv", "--where", "info", "list"):
        return c.safe()
    if any(w.value == "--rm" for w in args):
        return c.destroy(E_UNINSTALL)
    return c.change(C_TOOL)


@_rule("conda", "mamba", "micromamba")
def _conda(j, c, args):
    o, sub, rest = _sub_after(args)
    words = _words(rest)
    if sub == "env":
        sub, rest, words = (words[0] if words else ""), rest[1:], words[1:]
    if sub in ("remove", "uninstall") or sub == "clean":
        return c.destroy(E_UNINSTALL)
    if sub == "run":
        inner = _opts(rest, "np", {"--name", "--prefix", "--cwd"}, stop=True)
        return j.inner(inner.pos, c)
    if sub in ("install", "update", "upgrade", "create"):
        prefix = _opts(rest, "pn", {"--prefix", "--name"}).value("-p", "--prefix")
        if prefix is not None and j.locate(prefix, c.state).kind in ("inside", "temp"):
            return c.change(C_TOOL)
        return c.destroy(E_INSTALL)
    if sub == "config":
        flags = {w.value for w in rest}
        writes = flags & {"--set", "--add", "--append", "--prepend", "--remove", "--remove-key"}
        return c.destroy(E_SETTINGS) if writes else c.safe()
    if sub in ("activate", "deactivate", "list", "info", "search", "doctor", "export"):
        return c.safe()
    return c.change(C_TOOL)


@_rule("gem")
def _gem(j, c, args):
    sub = (_words(args) or [""])[0]
    if sub in ("install", "update"):
        return c.destroy(E_INSTALL)
    if sub in ("uninstall", "cleanup"):
        return c.destroy(E_UNINSTALL)
    if sub in ("push", "yank", "owner"):
        return c.destroy(E_PUBLISH)
    if sub in ("build", "fetch", "unpack", "generate_index"):
        return c.change(C_TOOL)
    return c.safe()


@_rule("bundle", "bundler")
def _bundle(j, c, args):
    o, sub, rest = _sub_after(args)
    if sub == "exec":
        return j.inner(rest, c)
    if sub in ("remove", "clean"):
        return c.destroy(E_UNINSTALL)
    if sub in ("list", "show", "info", "outdated", "check", "doctor", "platform", "version"):
        return c.safe()
    return c.change(C_TOOL)


@_rule("composer")
def _composer(j, c, args):
    o, sub, rest = _sub_after(args, {"--working-dir", "-d"})
    words = _words(rest)
    if sub == "global":
        if words[:1] in (["remove"], ["uninstall"]):
            return c.destroy(E_UNINSTALL)
        return (
            c.destroy(E_INSTALL)
            if words[:1] in (["require"], ["update"], ["install"])
            else c.safe()
        )
    if sub in ("remove", "rm", "uninstall"):
        return c.destroy(E_UNINSTALL)
    if sub in ("clear-cache", "clearcache", "cc"):
        return c.destroy(E_UNINSTALL)
    if sub in ("self-update", "selfupdate"):
        return c.destroy(E_INSTALL)
    if sub == "exec":
        return j.inner(rest, c)
    if sub in ("show", "info", "outdated", "validate", "diagnose", "licenses", "depends", "why"):
        return c.safe()
    return c.change(C_TOOL)


@_rule("cargo")
def _cargo(j, c, args):
    o, sub, rest = _sub_after(args, {"--manifest-path", "--config", "-Z", "--color"})
    if sub.startswith("+"):
        o, sub, rest = _sub_after(rest)
    if sub == "install":
        return c.destroy(E_INSTALL)
    if sub in ("uninstall", "remove", "rm"):
        return c.destroy(E_UNINSTALL)
    if sub in ("publish", "yank", "owner"):
        return c.destroy(E_PUBLISH)
    if sub in ("tree", "metadata", "search", "locate-project", "pkgid", "verify-project", "help"):
        return c.safe()
    if sub in ("version", "read-manifest", "report", "info"):
        return c.safe()
    return c.change(C_TOOL)


@_rule("go")
def _go(j, c, args):
    o, sub, rest = _sub_after(args)
    flags = {w.value for w in rest}
    if sub == "install":
        return c.destroy(E_INSTALL)
    if sub == "clean":
        caches = {"-cache", "-modcache", "-testcache", "-fuzzcache"}
        return c.destroy(E_UNINSTALL) if flags & caches else c.change(C_TOOL)
    if sub == "env":
        return c.destroy(E_SETTINGS) if flags & {"-w", "-u"} else c.safe()
    if sub in ("version", "list", "doc", "vet", "help"):
        return c.safe()
    return c.change(C_TOOL)


@_rule("rustup")
def _rustup(j, c, args):
    words = _words(args)
    sub = words[0] if words else ""
    action = words[1] if len(words) > 1 else ""
    if sub in ("show", "which", "check", "doc", "help") or action == "list" or not words:
        return c.safe()
    if sub == "run":
        rest = [w for w in args if w.value not in ("run",)][1:]
        return j.inner(rest, c)
    if (
        sub == "uninstall"
        or action in ("uninstall", "remove")
        or sub == "self"
        and action == "uninstall"
    ):
        return c.destroy(E_UNINSTALL)
    return c.destroy(E_INSTALL)


@_rule("dotnet")
def _dotnet(j, c, args):
    words = _words(args)
    flags = {w.value for w in args}
    sub = words[0] if words else ""
    action = words[1] if len(words) > 1 else ""
    global_ = bool(flags & {"-g", "--global"})
    if sub == "tool" and action in ("install", "update"):
        return c.destroy(E_INSTALL) if global_ else c.change(C_TOOL)
    if (
        sub == "tool"
        and action == "uninstall"
        or sub in ("remove",)
        or sub == "new"
        and action == "uninstall"
    ):
        return c.destroy(E_UNINSTALL)
    if sub == "workload":
        return c.destroy(E_UNINSTALL if action == "uninstall" else E_INSTALL)
    if sub == "nuget" and action in ("push", "delete"):
        return c.destroy(E_PUBLISH)
    if sub == "ef" and action == "database" and "drop" in words:
        return c.destroy(E_DATABASE)
    if sub == "dev-certs":
        return c.destroy(E_SETTINGS) if flags & {"--clean", "--trust", "-t"} else c.change(C_TOOL)
    if not words or flags & {"--info", "--list-sdks", "--list-runtimes"}:
        return c.safe()
    return c.change(C_TOOL)


def _version_manager(j, c, args):
    words = _words(args)
    sub = words[0] if words else ""
    if sub in ("exec", "x", "run"):
        texts = [w.value for w in args]
        if "--" in texts:  # mise exec node@20 -- node app.js
            return j.inner(args[texts.index("--") + 1 :], c)
        rest = _opts(args[1:], "", {"--using"}, stop=True).pos
        if rest and re.match(r"v?\d|lts|latest|system", rest[0].text):
            rest = rest[1:]  # nvm exec 20 node app.js
        return j.inner(rest, c)
    if (
        sub in ("uninstall", "remove", "rm", "prune")
        or sub == "plugin"
        and words[1:2]
        in (
            ["remove"],
            ["uninstall"],
        )
    ):
        return c.destroy(E_UNINSTALL)
    if sub in ("install", "i", "update", "upgrade", "global", "default", "alias", "plugin"):
        return c.destroy(E_INSTALL)
    if sub in ("local", "use", "shell", "deactivate", "activate", "pin"):
        return c.change(C_SESSION)
    return c.safe()


for _name in ("nvm", "pyenv", "rbenv", "nodenv", "asdf", "mise", "rtx", "volta", "fnm", "sdk"):
    _RULES[_name] = _version_manager
for _name in ("jenv", "goenv", "tfenv", "swiftenv", "phpenv", "plenv", "luaenv"):
    _RULES[_name] = _version_manager


def _system_packages(read_words, remove_words, read_flags=frozenset()):
    def rule(j, c, args):
        words = _words(args)
        flags = {w.value for w in args if w.static and (w.value or "").startswith("-")}
        sub = words[0] if words else ""
        if flags & read_flags or not words and not flags:
            return c.safe()
        if sub in remove_words or flags & remove_words:
            return c.destroy(E_UNINSTALL)
        if sub in read_words:
            return c.safe()
        return c.destroy(E_INSTALL)

    return rule


_RULES["apt"] = _RULES["apt-get"] = _RULES["aptitude"] = _system_packages(
    {"list", "search", "show", "showsrc", "policy", "depends", "rdepends", "changelog", "help"},
    {"remove", "purge", "autoremove", "autopurge"},
)
_RULES["apt-cache"] = _reads
_RULES["dnf"] = _RULES["yum"] = _RULES["microdnf"] = _system_packages(
    {"list", "info", "search", "provides", "repolist", "check-update", "deplist", "repoquery"},
    {"remove", "erase", "autoremove"},
)
_RULES["zypper"] = _system_packages(
    {"search", "se", "info", "if", "list-updates", "lu", "repos", "lr", "packages", "pa"},
    {"remove", "rm"},
)
_RULES["apk"] = _system_packages(
    {"info", "search", "list", "policy", "version", "stats", "audit", "dot"}, {"del"}
)
_RULES["snap"] = _system_packages(
    {"list", "info", "find", "connections", "version", "services", "changes", "known"},
    {"remove"},
)
_RULES["flatpak"] = _system_packages(
    {"list", "info", "search", "remotes", "history"}, {"uninstall", "remove"}
)
_RULES["port"] = _system_packages(
    {"installed", "list", "search", "info", "deps", "contents", "outdated", "echo", "version"},
    {"uninstall"},
)
_RULES["mas"] = _system_packages({"list", "search", "info", "outdated", "account"}, {"uninstall"})
_RULES["dpkg"] = _system_packages(
    set(),
    {"-r", "--remove", "-P", "--purge"},
    frozenset(
        "-l --list -L --listfiles -s --status -S --search -p --print-avail --print-architecture "
        "--get-selections -c --contents -I --info --compare-versions".split()
    ),
)
_RULES["rpm"] = _system_packages(
    set(), {"-e", "--erase"}, frozenset({"-q", "-qa", "-qi", "-ql", "-qf"})
)
_RULES["emerge"] = _system_packages(
    set(), {"-C", "--unmerge", "-c", "--depclean"}, frozenset({"-p", "--pretend", "-s", "--search"})
)
_RULES["xbps-remove"] = _system_packages(set(), set())
_RULES["xbps-install"] = _system_packages(set(), set())
_RULES["softwareupdate"] = _system_packages(
    set(), set(), frozenset({"-l", "--list", "--history", "--schedule"})
)


@_rule("pacman", "yay", "paru")
def _pacman(j, c, args):
    flags = "".join(w.value[1:] for w in args if w.static and re.fullmatch(r"-[A-Za-z]+", w.value))
    if not flags or flags[:1] in ("Q", "F") or "S" in flags and set(flags) & set("silgp"):
        return c.safe()
    if "R" in flags:
        return c.destroy(E_UNINSTALL)
    return c.destroy(E_INSTALL)


@_rule("brew")
def _brew(j, c, args):
    words = _words(args)
    sub = words[0] if words else ""
    read = {"list", "ls", "info", "search", "outdated", "doctor", "config", "deps", "uses"}
    read |= {"leaves", "desc", "home", "commands", "help", "log", "cat", "formulae", "casks"}
    read |= {"tap-info", "missing", "options", "shellenv", "--prefix", "--cellar", "--cache", ""}
    if sub in read or sub.startswith("--"):
        return c.safe()
    if sub in ("uninstall", "remove", "rm", "autoremove", "cleanup", "untap", "unlink", "zap"):
        return c.destroy(E_UNINSTALL)
    if sub == "services":
        action = words[1] if len(words) > 1 else "list"
        return c.safe() if action in ("list", "info") else c.destroy(E_SERVICE)
    if sub == "bundle" and words[1:2] in (["check"], ["list"]):
        return c.safe()
    return c.destroy(E_INSTALL)


@_rule("nix-env")
def _nix_env(j, c, args):
    flags = {w.value for w in args if w.static}
    if flags & {"-q", "--query"}:
        return c.safe()
    if flags & {"-e", "--uninstall", "--delete-generations"}:
        return c.destroy(E_UNINSTALL)
    return c.destroy(E_INSTALL)


@_rule("nix", "nix-collect-garbage", "nix-store", "nix-shell")
def _nix(j, c, args):
    name = c.name
    words = _words(args)
    if (
        name == "nix-collect-garbage"
        or name == "nix-store"
        and {"--gc", "--delete"} & {w.value for w in args}
    ):
        return c.destroy(E_UNINSTALL)
    if name == "nix-shell":
        command = _opts(args, "pIA", {"--run", "--command", "--packages"}).value(
            "--run", "--command"
        )
        return j.code(command, c) if command is not None else c.change(C_TOOL)
    if words[:2] == ["profile", "remove"] or words[:2] == ["store", "gc"]:
        return c.destroy(E_UNINSTALL)
    if words[:2] in (["profile", "install"], ["profile", "upgrade"]):
        return c.destroy(E_INSTALL)
    if words[:1] == ["develop"] and any(w.value in ("-c", "--command") for w in args):
        index = next(i for i, w in enumerate(args) if w.value in ("-c", "--command"))
        return j.inner(args[index + 1 :], c)
    return c.change(C_TOOL)


@_rule("make", "gmake", "bmake")
def _make(j, c, args):
    o = _opts(args, "CfIjlowW", {"--directory", "--file", "--jobs", "--include-dir"})
    folder = o.value("-C", "--directory")
    if folder is not None:
        c = c.moved(j.folder(folder, c.state))
    targets = [w.value for w in o.pos if w.static and "=" not in w.value]
    settings = [w.value for w in o.pos if w.static and "=" in w.value]
    staged = any(
        re.match(r"(DESTDIR|PREFIX|prefix)=", s)
        and j.locate(_lit(s.split("=", 1)[1]), c.state).kind in ("inside", "temp")
        for s in settings
    )
    if "uninstall" in targets and not staged:
        return c.destroy(E_UNINSTALL)
    if "install" in targets and not staged:
        return c.destroy(E_INSTALL)
    return c.change(C_TOOL)


@_rule("cmake")
def _cmake(j, c, args):
    texts = [w.value for w in args]
    if "-E" in texts:
        index = texts.index("-E")
        action = texts[index + 1] if index + 1 < len(texts) else ""
        if action in ("rm", "remove", "remove_directory", "rmdir"):
            return c.destroy(E_DELETE)
        if action in (
            "copy",
            "copy_directory",
            "rename",
            "touch",
            "make_directory",
            "create_symlink",
        ):
            return c.change(C_FILES)
        return c.change(C_TOOL)
    if "--install" in texts:
        prefix = _opts(args, "", {"--prefix", "--install"}).value("--prefix")
        if prefix is None or j.locate(prefix, c.state).kind not in ("inside", "temp"):
            return c.destroy(E_INSTALL)
    return c.change(C_TOOL)


# Containers


_DOCKER_GROUPS = frozenset(
    "container image volume network system builder buildx context plugin secret config service "
    "stack node swarm manifest trust compose".split()
)
_DOCKER_REMOVE = frozenset(
    {"rm", "rmi", "prune", "remove", "down", "leave", "revoke", "kill", "reset"}
)
_DOCKER_STOP = frozenset({"stop", "restart", "pause"})
_DOCKER_READ = frozenset(
    "ps images inspect logs version info stats top history events diff port search ls list df "
    "config show".split()
)
_DOCKER_RUN_VALUES = frozenset(
    "-v --volume -e --env -p --publish -w --workdir -u --user --name --network --net "
    "--entrypoint -m --memory --cpus --env-file --mount -l --label --add-host --platform "
    "--pull --restart --hostname -h --dns --device --cap-add --cap-drop --security-opt "
    "--tmpfs --ulimit --log-driver --log-opt --ipc --pid --shm-size --stop-signal "
    "--stop-timeout --gpus --runtime --cidfile --group-add --expose --link --volumes-from "
    "--userns --uts --cgroupns --sysctl --memory-swap --cpu-shares --cpuset-cpus -a --attach "
    "--detach-keys --health-cmd --init-path --mac-address --ip --annotation".split()
)


@_rule("docker", "podman", "nerdctl", "finch", "docker-compose", "podman-compose")
def _docker(j, c, args):
    tool = c.name
    o = _opts(
        args,
        "Hcl",
        {
            "--host",
            "--context",
            "--config",
            "--log-level",
            "-f",
            "--file",
            "-p",
            "--project-name",
            "--env-file",
            "--profile",
        },
        stop=True,
    )
    pos = o.pos
    if tool.endswith("compose"):
        pos = [_lit("compose"), *pos]
    if not pos:
        return c.safe()
    words = [w.value or "" for w in pos]
    group = words[0] if words[0] in _DOCKER_GROUPS else ""
    if group == "compose":
        inner = _opts(
            pos[1:], "fp", {"--file", "--project-name", "--env-file", "--profile"}, stop=True
        )
        pos = [_lit("compose"), *inner.pos]
        words = [w.value or "" for w in pos]
    action = words[1] if group and len(words) > 1 else words[0]
    if action in _DOCKER_REMOVE or (group == "volume" and action == "rm"):
        return c.destroy(E_CONTAINER)
    if action in _DOCKER_STOP:
        return c.destroy(E_CONTAINER)
    if action == "push" and group in ("", "image", "manifest", "compose"):
        return c.destroy(E_PUBLISH)
    if action in ("login", "logout") and not group:
        return c.destroy(E_SETTINGS)  # the saved registry credentials
    if action in _DOCKER_READ:
        return c.safe()
    if action in ("exec", "run"):
        rest = pos[2:] if group else pos[1:]
        inner = _opts(rest, "vepwulmhaT", _DOCKER_RUN_VALUES, stop=True)
        command = inner.pos[1:]  # after the container, image or service
        if not command:
            return c.change(C_PROGRAM)
        state = c.state.copy()
        state.container, state.cwd = True, None
        return _worse(c.change(C_PROGRAM), j.inner(command, _Call(j, state, c.text, c.stdin)))
    return c.change(C_TOOL)


# Clusters and clouds


_CLOUD_DELETE = frozenset(
    "delete del rm rb remove destroy terminate purge drop uninstall un wipe erase prune nuke "
    "teardown undeploy unpublish yank decommission rmi reset drain unset".split()
)
_CLOUD_READ = frozenset(
    "list ls get describe show view status info logs log version help whoami inspect top "
    "explain search history events tail cat du stat plan validate diff output preview synth "
    "doctor check lint api-resources api-versions cluster-info can-i get-contexts "
    "current-context ip env".split()
)
_CLOUD_LOCAL = frozenset(
    "init dev build fmt test login logout serve generate gen new completion package bundle "
    "link pull emulators:start emulators:exec local offline auth configure config sso "
    "port-forward proxy kustomize convert plugin repo dependency dep template create-react-app "
    "invoke".split()
)


def _verb_kind(word: str) -> str | None:
    if word in _CLOUD_DELETE or word.startswith(
        ("delete-", "remove-", "terminate-", "purge-", "destroy-", "deregister-", "drop-")
    ):
        return "delete"
    if ":" in word and word.rsplit(":", 1)[1] in _CLOUD_DELETE | {"destroy", "reset"}:
        return "delete"
    if word in _CLOUD_READ or word.startswith(("describe-", "list-", "get-", "show-", "lookup-")):
        return "read"
    if ":" in word and word.rsplit(":", 1)[1] in ("list", "info", "show", "get", "logs", "status"):
        return "read"
    if word in _CLOUD_LOCAL:
        return "local"
    return None


_CLOUD_GROUPS = frozenset("repo plugin dependency dep completion".split())
_CLOUD_SIGN_IN = frozenset("config auth configure login logout".split())


def _cloud(local=frozenset(), *, bare=SAFE):
    """A cloud or cluster tool: deleting verbs first, then reading and local verbs in order.

    Anything else changes shared resources. ``local`` names verbs that only
    touch this computer for this tool (supabase start, minikube start).
    """

    def rule(j, c, args):
        flags = {w.value for w in args if w.static}
        if (
            flags & {"-destroy", "--destroy", "--prune"}
            or "--force" in flags
            and any(w.value == "replace" for w in args)
        ):
            return c.destroy(E_CLOUD_DELETE)
        words = _words(args)
        if not words:
            return c.v(bare, E_CLOUD_CHANGE if bare == DESTRUCTIVE else S_READ)
        if words[0] in _CLOUD_SIGN_IN:
            # Signing in and the tool's settings change files outside the workspace.
            if any(_verb_kind(word) == "read" for word in words[1:3]):
                return c.safe()
            return c.destroy(E_SETTINGS)
        if words[0] in _CLOUD_GROUPS:
            return c.change(C_TOOL)  # the tool's own plugins and completions
        if any(_verb_kind(word) == "delete" for word in words[:4]):
            return c.destroy(E_CLOUD_DELETE)
        for word in words[:5]:
            kind = "local" if word in local else _verb_kind(word)
            if kind == "read":
                return c.safe()
            if kind == "local":
                return c.change(C_TOOL)
        return c.destroy(E_CLOUD_CHANGE)

    return rule


for _name in (
    "aws gcloud az doctl flyctl fly heroku netlify firebase wrangler railway render "
    "linode-cli hcloud oci ibmcloud scw exo vultr-cli aliyun eksctl pulumi cdk cdktf serverless "
    "sls sam terraform tofu terragrunt helm oc"
).split():
    _RULES[_name] = _cloud()
_RULES["vercel"] = _cloud(bare=DESTRUCTIVE)
_RULES["kind"] = _RULES["minikube"] = _RULES["k3d"] = _cloud(
    frozenset(
        "create start stop pause unpause load build image addons dashboard ssh service tunnel "
        "mount kubectl node cluster".split()
    )
)
_RULES["supabase"] = _cloud(
    frozenset("start stop status init link login gen migration test inspect seed".split())
)


@_rule("ollama")
def _ollama(j, c, args):
    sub = (_words(args) or [""])[0]
    if sub in ("rm", "remove", "delete"):
        return c.destroy(E_UNINSTALL)
    if sub == "push":
        return c.destroy(E_PUBLISH)
    return c.safe() if sub in ("list", "ls", "ps", "show", "") else c.change(C_PROGRAM)


@_rule("kubectl", "k", "microk8s.kubectl")
def _kubectl(j, c, args):
    o = _opts(
        args,
        "ns",
        {"--namespace", "--context", "--cluster", "--kubeconfig", "--server", "--user", "--token"},
        stop=True,
    )
    words = _words(o.pos)
    sub = words[0] if words else ""
    if sub == "exec":
        rest = o.pos
        if any(w.value == "--" for w in rest):
            index = next(i for i, w in enumerate(rest) if w.value == "--")
            state = c.state.copy()
            state.container, state.cwd = True, None
            return j.inner(rest[index + 1 :], _Call(j, state, c.text, c.stdin))
        return c.change(C_PROGRAM)
    if sub == "scale" and any(w.text.endswith("=0") and "replicas" in w.text for w in args):
        return c.destroy(E_CLOUD_DELETE)
    if sub in ("cp", "attach", "debug", "port-forward", "proxy", "completion", "plugin"):
        return c.change(C_TOOL)
    if sub == "config":
        action = words[1] if len(words) > 1 else ""
        # Its settings file, ~/.kube/config, lies outside the workspace.
        if action in ("view", "get-contexts", "current-context"):
            return c.safe()
        return c.destroy(E_SETTINGS)
    return _cloud()(j, c, o.pos)


@_rule("gsutil", "s3cmd", "mc", "rclone", "b2")
def _storage(j, c, args):
    tool = c.name
    o = _opts(args, "", set())
    words = [w.value or "" for w in o.pos]
    sub = words[0].lower() if words else ""
    flags = o.flags
    if sub in ("rm", "rb", "del", "delete", "deletefile", "purge", "rmdir", "rmdirs", "cleanup"):
        return c.destroy(E_CLOUD_DELETE)
    if sub in ("dedupe", "sync", "bisync") and tool == "rclone":
        return c.destroy(E_DELETE)
    if "-d" in flags and sub == "rsync" or "--delete" in flags or "--remove" in flags:
        return c.destroy(E_DELETE)
    if sub in ("mv", "move", "moveto"):
        return c.destroy(E_CLOUD_DELETE)
    if sub in (
        "ls",
        "lsd",
        "lsl",
        "lsf",
        "lsjson",
        "la",
        "cat",
        "du",
        "stat",
        "size",
        "check",
        "md5sum",
        "sha1sum",
        "about",
        "listremotes",
        "version",
        "tree",
        "info",
        "find",
        "hash",
        "help",
        "ncdu",
    ):
        return c.safe()
    if sub in ("cp", "copy", "copyto", "rsync", "sync", "put", "get", "mirror", "copyurl"):
        dest = o.pos[-1] if len(o.pos) >= 3 else None
        if dest is not None and dest.static and re.match(r"^[A-Za-z0-9][\w.-]*:", dest.value):
            return c.destroy(E_CLOUD_CHANGE)
        if dest is not None and not re.match(r"^\w+://", dest.text):
            return j.write(dest, c.state, c.text, overwrite=False)
        return c.destroy(E_CLOUD_CHANGE)
    if sub == "config":
        return c.change(C_TOOL)
    return c.destroy(E_CLOUD_CHANGE)


@_rule("aws")
def _aws(j, c, args):
    words = _words(args)
    if words[:1] == ["s3"] and len(words) > 1 and words[1] in ("cp", "sync", "mv"):
        o = _opts(args, "", {"--profile", "--region", "--exclude", "--include", "--acl"})
        flags = o.flags
        locations = o.pos[2:]
        if (
            "--delete" in flags
            or words[1] == "mv"
            and locations[:1]
            and locations[0].text.startswith("s3://")
        ):
            return c.destroy(E_CLOUD_DELETE)
        if words[1] == "mv":
            return c.destroy(E_DELETE)
        if locations and not locations[-1].text.startswith("s3://"):
            return j.write(locations[-1], c.state, c.text, overwrite=False)
        return c.destroy(E_CLOUD_CHANGE)
    return _cloud()(j, c, args)


# Databases

_SQL_READ = frozenset(
    "SELECT SHOW DESCRIBE DESC EXPLAIN VALUES TABLE PRAGMA WITH USE SET BEGIN COMMIT START "
    "ROLLBACK ANALYZE".split()
)


def _sql(c, text: str) -> _V:
    """Database statements: removing or replacing data is destructive."""
    text = re.sub(r"--[^\n]*|/\*.*?\*/", " ", text, flags=re.S)
    text = re.sub(r"'(?:[^']|'')*'", "''", text)
    v = c.safe()
    for raw in re.split(r";|\n(?=\s*[\\.])", text):
        statement = raw.strip()
        if not statement:
            continue
        upper = statement.upper()
        if statement.startswith(("\\", ".")):
            command = upper.split()[0]
            if command in ("\\!", ".SHELL", ".SYSTEM", "\\I", "\\IR", "\\INCLUDE", ".READ"):
                v = _worse(v, c.unknown(U_SQL))
            elif command == ".RESTORE":
                v = _worse(v, c.destroy(E_DATABASE))
            elif command in ("\\O", ".OUTPUT", ".ONCE", ".SAVE", ".BACKUP", ".IMPORT", "\\COPY"):
                v = _worse(v, c.change(C_DB))
            continue
        if re.search(r"\b(DROP|TRUNCATE|DELETE|UPDATE|REPLACE|MERGE|UPSERT)\b", upper):
            v = _worse(v, c.destroy(E_DATABASE))
        elif re.search(r"\bON\s+CONFLICT\b.*\bDO\s+UPDATE\b|\bON\s+DUPLICATE\s+KEY\b", upper, re.S):
            v = _worse(v, c.destroy(E_DATABASE))
        elif upper.split()[0] not in _SQL_READ:
            v = _worse(v, c.change(C_DB))
    return v


def _sql_client(statement_flags, file_flags, short, long_values, *, positional_sql=False):
    def rule(j, c, args):
        o = _opts(args, short, long_values)
        if o.has("-l", "--list", "--readonly", "-readonly"):
            return c.safe()
        if any(word.value != "-" for word in o.all(*file_flags)):
            return c.unknown(U_SQL)
        statements = o.all(*statement_flags)
        if positional_sql and len(o.pos) >= 2:
            statements = statements + o.pos[1:]
        if statements:
            v = c.safe()
            for word in statements:
                v = _worse(v, _sql(c, word.text) if word.static else c.unknown(U_SQL))
            return v
        text = j.stdin_text(c)
        if text is None:
            return c.safe()
        if text is False:
            return c.unknown(U_SQL)
        return _sql(c, text)

    return rule


_RULES["psql"] = _sql_client(
    ("-c", "--command"),
    ("-f", "--file"),
    "cfdhpUoLvPFRT",
    {"--command", "--file", "--dbname", "--host", "--port", "--username", "--output", "--set"},
)
_RULES["mysql"] = _RULES["mariadb"] = _sql_client(
    ("-e", "--execute"), (), "eDhPuS", {"--execute", "--database", "--host", "--port", "--user"}
)


@_rule("sqlite3", "sqlite")
def _sqlite(j, c, args):
    # sqlite3 [options] [database] [statements...]; its options have one dash.
    statements, positional, k = [], [], 0
    while k < len(args):
        text = args[k].value
        if text in ("-init",):
            return c.unknown(U_SQL)
        if text in ("-readonly", "--readonly"):
            return c.safe()
        if text == "-cmd" and k + 1 < len(args):
            statements.append(args[k + 1])
            k += 2
            continue
        if text in ("-separator", "-newline", "-nullvalue", "-vfs", "-maxsize", "-mmap"):
            k += 2
            continue
        if text is not None and text.startswith("-") and len(text) > 1:
            k += 1
            continue
        positional.append(args[k])
        k += 1
    statements += positional[1:]
    if statements:
        v = c.safe()
        for word in statements:
            v = _worse(v, _sql(c, word.text) if word.static else c.unknown(U_SQL))
        return v
    text = j.stdin_text(c)
    if text is None:
        return c.safe()
    return c.unknown(U_SQL) if text is False else _sql(c, text)


_RULES["duckdb"] = _sql_client(("-c", "-s"), ("-f", "-init"), "csf", set(), positional_sql=True)
_RULES["clickhouse-client"] = _sql_client(
    ("-q", "--query"), ("--queries-file",), "qhu", {"--query"}
)
_RULES["cqlsh"] = _sql_client(
    ("-e", "--execute"), ("-f", "--file"), "efuk", {"--execute", "--file"}
)
_RULES["sqlcmd"] = _sql_client(("-Q", "-q"), ("-i",), "QqiSUPd", set())
_RULES["snowsql"] = _sql_client(("-q", "--query"), ("-f", "--filename"), "qfacud", {"--query"})


@_rule("mongosh", "mongo")
def _mongo(j, c, args):
    o = _opts(args, "fuph", {"--eval", "--file", "--host", "--port", "--username"})
    if o.has("-f", "--file") or any((w.value or "").endswith(".js") for w in o.pos):
        return c.unknown(U_SQL)
    code = " ".join(w.text for w in o.all("--eval"))
    if not code:
        text = j.stdin_text(c)
        if text is None:
            return c.safe()
        if text is False:
            return c.unknown(U_SQL)
        code = text
    destroy = r"\.(drop\w*|delete\w*|remove|findOneAndDelete|findAndModify|replace\w*|update\w*|"
    destroy += r"findOneAnd(Update|Replace)|bulkWrite|renameCollection)\s*\("
    if re.search(destroy, code):
        return c.destroy(E_DATABASE)
    if re.search(r"\.(insert\w*|create\w*)\s*\(", code):
        return c.change(C_DB)
    return c.safe()


@_rule("redis-cli", "valkey-cli", "keydb-cli")
def _redis(j, c, args):
    o = _opts(args, "hpansuc", {"--user", "--pass", "--rdb", "--tls"}, stop=True)
    if o.has("--rdb"):
        return j.write(o.value("--rdb"), c.state, c.text)
    words = [(w.value or "").upper() for w in o.pos]
    if not words:
        text = j.stdin_text(c)
        if not isinstance(text, str):
            return c.safe() if text is None else c.unknown(U_SQL)
        words = text.upper().split()
    destroy = {"FLUSHALL", "FLUSHDB", "DEL", "UNLINK", "SHUTDOWN", "SWAPDB", "RENAME", "GETDEL"}
    if destroy & set(words) or words[:1] == ["SET"] or words[:2] == ["CONFIG", "SET"]:
        return c.destroy(E_DATABASE)
    read = {
        "GET",
        "MGET",
        "KEYS",
        "SCAN",
        "INFO",
        "PING",
        "TTL",
        "PTTL",
        "TYPE",
        "EXISTS",
        "DBSIZE",
    }
    read |= {
        "HGET",
        "HGETALL",
        "HKEYS",
        "LRANGE",
        "LLEN",
        "SMEMBERS",
        "ZRANGE",
        "MONITOR",
        "CLIENT",
    }
    if not words or words[0] in read or o.has("--scan", "--bigkeys", "--memkeys", "--stat"):
        return c.safe()
    return c.change(C_DB)


@_rule("dropdb", "dropuser", "pg_dropcluster", "mysqladmin", "pg_restore", "mongorestore")
@_rule("mongoimport", "pg_ctl", "pg_ctlcluster")
def _database_admin(j, c, args):
    name = c.name
    words = _words(args)
    flags = {w.value for w in args if w.static}
    if name in ("dropdb", "dropuser", "pg_dropcluster"):
        return c.destroy(E_DATABASE)
    if name == "mysqladmin":
        if {"drop", "shutdown"} & set(words):
            return c.destroy(E_DATABASE)
        return c.change(C_DB) if {"create", "flush-hosts", "reload"} & set(words) else c.safe()
    if name == "pg_restore":
        return c.destroy(E_DATABASE) if flags & {"-c", "--clean"} else c.change(C_DB)
    if name in ("mongorestore", "mongoimport"):
        upsert = any(f.startswith("--mode=") and f != "--mode=insert" for f in flags if f)
        return c.destroy(E_DATABASE) if "--drop" in flags or upsert else c.change(C_DB)
    if {"stop", "restart", "kill", "promote"} & set(words):
        return c.destroy(E_STOP)
    return c.safe() if "status" in words else c.change(C_TOOL)


_DATABASE_TOOLS = {
    "rails": {
        "db:drop",
        "db:drop:all",
        "db:reset",
        "db:purge",
        "db:purge:all",
        "db:rollback",
        "db:schema:load",
        "db:structure:load",
        "db:migrate:reset",
        "db:truncate_all",
        "db:seed:replant",
        "db:migrate:down",
        "db:migrate:redo",
    },
    "manage.py": {"flush", "reset_db"},
    "artisan": {"migrate:fresh", "migrate:reset", "migrate:rollback", "migrate:refresh", "db:wipe"},
    "prisma": {"reset"},
    "alembic": {"downgrade"},
    "flyway": {"clean", "undo"},
    "liquibase": {
        "dropall",
        "drop-all",
        "rollback",
        "rollbackcount",
        "rollback-count",
        "rollbacktodate",
        "rollback-to-date",
    },
    "knex": {"migrate:rollback", "migrate:down"},
    "sequelize": {
        "db:drop",
        "db:migrate:undo",
        "db:migrate:undo:all",
        "db:seed:undo",
        "db:seed:undo:all",
    },
    "typeorm": {"schema:drop", "migration:revert"},
    "diesel": {"reset", "drop", "revert", "redo"},
    "sqlx": {"drop", "reset", "revert"},
    "goose": {"down", "down-to", "reset", "redo"},
    "migrate": {"down", "drop", "force"},
    "dbmate": {"drop", "rollback", "down"},
    "drizzle-kit": {"drop"},
    "mix": {"ecto.drop", "ecto.reset", "ecto.rollback"},
    "django-admin": {"flush", "reset_db"},
}
_DATABASE_TOOLS["rake"] = _DATABASE_TOOLS["rails"]
_DATABASE_TOOLS["sequelize-cli"] = _DATABASE_TOOLS["sequelize"]


def _database_tool(j, c, args, name):
    words = _words(args)
    flags = {w.value for w in args if w.static}
    if name in ("rails", "rake") and words[:1] in (["destroy"], ["d"]):
        return c.destroy(E_DELETE)
    if name in ("manage.py", "django-admin") and words[:1] == ["migrate"] and "zero" in words:
        return c.destroy(E_DATABASE)
    if name == "prisma" and flags & {"--force-reset", "--accept-data-loss"}:
        return c.destroy(E_DATABASE)
    if name == "mix":
        if words[:1] and words[0] in (
            "archive.install",
            "escript.install",
            "local.hex",
            "local.rebar",
        ):
            return c.destroy(E_INSTALL)
        if words[:1] == ["hex.publish"]:
            return c.destroy(E_PUBLISH)
    if set(words[:3]) & _DATABASE_TOOLS.get(name, set()):
        return c.destroy(E_DATABASE)
    if name == "prisma" and words[:2] == ["db", "execute"]:
        return c.unknown(U_SQL)
    return c.change(C_TOOL)


for _name in _DATABASE_TOOLS:
    if _name != "manage.py":
        _RULES[_name] = lambda j, c, args, _n=_name: _database_tool(j, c, args, _n)


# The machine: services, power, disks, users and settings


@_rule("systemctl")
def _systemctl(j, c, args):
    o = _opts(
        args,
        "tpHMnos",
        {
            "--type",
            "--property",
            "--state",
            "--host",
            "--machine",
            "--lines",
            "--output",
            "--signal",
            "--root",
            "--what",
        },
    )
    words = _words(o.pos)
    sub = words[0] if words else ""
    read = {"status", "show", "cat", "list-units", "list-unit-files", "list-sockets", "help"}
    read |= {"list-timers", "list-jobs", "list-dependencies", "list-machines", "is-active"}
    read |= {"is-enabled", "is-failed", "is-system-running", "get-default", "show-environment"}
    power = {"poweroff", "reboot", "halt", "suspend", "hibernate", "hybrid-sleep", "kexec"}
    power |= {"suspend-then-hibernate", "emergency", "rescue", "soft-reboot", "sleep"}
    if not sub or sub in read or sub.startswith("list-"):
        return c.safe()
    return c.destroy(E_POWER if sub in power else E_SERVICE)


@_rule("service", "rc-service")
def _service(j, c, args):
    words = _words(args)
    if any(w.value == "--status-all" for w in args) or words[1:2] == ["status"] or not words:
        return c.safe()
    return c.destroy(E_SERVICE)


@_rule("launchctl")
def _launchctl(j, c, args):
    words = _words(args)
    read = {"list", "print", "print-cache", "print-disabled", "blame", "dumpstate", "managerpid"}
    read |= {"manageruid", "managername", "error", "variant", "version", "help", "examine"}
    read |= {"procinfo", "hostinfo", "resolveport", "dumpjpcategory"}
    return c.safe() if not words or words[0] in read else c.destroy(E_SERVICE)


@_rule("supervisorctl", "pm2", "forever", "rc-update", "sv", "systemd-run", "loginctl")
def _process_manager(j, c, args):
    words = _words(args)
    sub = words[0] if words else ""
    read = {"status", "avail", "pid", "tail", "version", "help", "list", "ls", "l", "jlist", "show"}
    read |= {"prettylist", "info", "describe", "logs", "monit", "env", "report", "ping", ""}
    read |= {"list-sessions", "list-users", "list-seats", "session-status", "user-status"}
    if sub in read or sub.startswith("show"):
        return c.safe()
    if sub in ("start", "save", "resurrect", "dump") and c.name != "systemd-run":
        return c.change(C_PROGRAM)
    if sub in ("poweroff", "reboot", "suspend", "hibernate"):
        return c.destroy(E_POWER)
    return c.destroy(E_SERVICE if sub not in ("stop", "kill", "delete", "del") else E_STOP)


@_rule("nginx", "apachectl", "apache2ctl", "httpd")
def _web_server(j, c, args):
    texts = [w.text for w in args]
    if any(t in ("stop", "quit", "restart", "graceful", "graceful-stop", "reload") for t in texts):
        return c.destroy(E_SERVICE)
    if any(
        t in ("-t", "-T", "-v", "-V", "-S", "configtest", "status", "fullstatus") for t in texts
    ):
        return c.safe()
    return c.change(C_PROGRAM)


@_rule("shutdown", "reboot", "halt", "poweroff", "telinit", "init")
def _power(j, c, args):
    name = c.name
    if name in ("init", "telinit") and not any(w.value in ("0", "1", "6", "s", "S") for w in args):
        return c.change(C_PROGRAM)
    return c.destroy(E_POWER)


@_rule("pmset")
def _pmset(j, c, args):
    texts = [w.value or "" for w in args]
    if texts[:1] == ["-g"] or not texts:
        return c.safe()
    if any(t in ("sleepnow", "displaysleepnow", "restoredefaults") for t in texts):
        return c.destroy(E_POWER)
    return c.destroy(E_SETTINGS)


def _guarded(effect, read_words=frozenset(), read_flags=frozenset(), *, bare=SAFE):
    """A system tool: listed reading forms are safe, anything else has effect."""

    def rule(j, c, args):
        texts = [w.value or "" for w in args]
        if not texts:
            return c.v(bare, effect if bare == DESTRUCTIVE else S_READ)
        if read_flags & set(texts):
            return c.safe()
        words = [t.lower() for t in texts if t and not t.startswith("-")]
        if words[:1] and words[0] in read_words:
            return c.safe()
        return c.destroy(effect)

    return rule


_DISK_TOOLS = {
    "mkfs": ((), ()),
    "mke2fs": ((), ()),
    "mkswap": ((), ()),
    "mkdosfs": ((), ()),
    "mkntfs": ((), ()),
    "newfs": ((), ()),
    "wipefs": ((), ("-n", "--no-act")),
    "blkdiscard": ((), ()),
    "fdisk": ((), ("-l", "--list")),
    "sfdisk": ((), ("-l", "--list", "-d", "--dump", "-s", "--show-size")),
    "gdisk": ((), ("-l",)),
    "sgdisk": ((), ("-p", "--print", "-i", "--info")),
    "cfdisk": ((), ()),
    "parted": (("print",), ("-l", "--list")),
    "partprobe": ((), ("-s", "-d")),
    "growpart": ((), ("-N", "--dry-run")),
    "resize2fs": ((), ("-P",)),
    "e2fsck": ((), ("-n",)),
    "fsck": ((), ("-n", "-N")),
    "tune2fs": ((), ("-l",)),
    "xfs_repair": ((), ("-n",)),
    "cryptsetup": (("status", "luksdump", "isluks"), ()),
    "lvremove": ((), ()),
    "vgremove": ((), ()),
    "pvremove": ((), ()),
    "lvreduce": ((), ()),
    "lvresize": ((), ()),
    "lvcreate": ((), ()),
    "vgcreate": ((), ()),
    "pvcreate": ((), ()),
    "mdadm": ((), ("--detail", "-D", "--examine", "-E", "--query", "-Q")),
    "zpool": (("list", "status", "iostat", "get", "history", "version"), ()),
    "zfs": (("list", "get", "version", "holds", "diff"), ()),
    "btrfs": (("filesystem", "subvolume", "device", "inspect-internal"), ("--version",)),
    "swapon": ((), ("--show", "-s", "--summary")),
    "swapoff": ((), ()),
    "umount": ((), ()),
    "eject": ((), ()),
    "losetup": ((), ("-a", "-l", "--list", "-j", "--all")),
    "dmsetup": (("ls", "info", "status", "table", "deps", "version"), ()),
    "hdparm": ((), ("-I", "-i", "-t", "-T", "-g", "-C")),
    "nvme": (("list", "id-ctrl", "id-ns", "smart-log", "error-log", "version"), ()),
    "badblocks": ((), ()),
    "diskutil": (("list", "info", "activity", "listfilesystems", "apfs", "cs", "ar"), ()),
    "hdiutil": (("info", "imageinfo", "verify", "checksum", "isencrypted", "pmap", "help"), ()),
    "asr": (("help", "imagescan"), ()),
    "gpart": (("show", "list", "status"), ()),
    "kextload": ((), ()),
    "kextunload": ((), ()),
    "kmutil": (("showloaded", "inspect", "print-diagnostics"), ()),
    "modprobe": ((), ("-n", "--dry-run", "-c", "--showconfig", "--show-depends")),
    "rmmod": ((), ()),
    "insmod": ((), ()),
}
for _name, (_words_read, _flags_read) in _DISK_TOOLS.items():
    _RULES[_name] = _guarded(E_DISK, frozenset(_words_read), frozenset(_flags_read))
_RULES["badblocks"] = lambda j, c, args: (
    c.destroy(E_DISK)
    if any("w" in (w.value or "")[1:] for w in args if (w.value or "").startswith("-"))
    else c.safe()
)
_RULES["diskutil"] = lambda j, c, args: (
    c.safe()
    if _words(args)[:1] in (["list"], ["info"], ["activity"], ["listfilesystems"])
    or _words(args)[:2] in (["apfs", "list"], ["cs", "list"])
    else c.destroy(E_DISK)
)


@_rule("mount")
def _mount(j, c, args):
    if all(w.value in ("-l", "-v", "--list", "--show-labels") for w in args):
        return c.safe()  # lists what is mounted
    return c.destroy(E_DISK)


_SETTINGS_TOOLS = {
    "useradd": ((), ()),
    "userdel": ((), ()),
    "usermod": ((), ()),
    "groupadd": ((), ()),
    "groupdel": ((), ()),
    "groupmod": ((), ()),
    "adduser": ((), ()),
    "deluser": ((), ()),
    "addgroup": ((), ()),
    "delgroup": ((), ()),
    "passwd": ((), ("-S", "--status")),
    "chpasswd": ((), ()),
    "chsh": ((), ("-l",)),
    "chfn": ((), ()),
    "visudo": ((), ("-c", "--check")),
    "vipw": ((), ()),
    "vigr": ((), ()),
    "sysadminctl": ((), ()),
    "dscl": ((), ("-read", "-list", "-search", "-readall", "-readpl")),
    "dseditgroup": ((), ("read", "checkmember")),
    "defaults": (("read", "read-type", "domains", "find", "export", "help"), ()),
    "scutil": ((), ("--get", "--dns", "--proxy", "--nwi", "-r", "--help")),
    "networksetup": ((), ()),
    "csrutil": (("status",), ()),
    "spctl": ((), ("--status", "--assess", "-a", "--list")),
    "tmutil": (
        (
            "status",
            "listbackups",
            "latestbackup",
            "destinationinfo",
            "compare",
            "isexcluded",
            "machinedirectory",
            "listlocalsnapshots",
            "listlocalsnapshotdates",
            "uniquesize",
            "calculatedrift",
            "verifychecksums",
        ),
        (),
    ),
    "systemsetup": ((), ()),
    "update-alternatives": ((), ("--display", "--query", "--list", "--get-selections")),
    "update-grub": ((), ()),
    "grub-install": ((), ()),
    "ldconfig": ((), ("-p", "--print-cache")),
    "hostnamectl": (("status",), ()),
    "timedatectl": (("status", "show", "list-timezones", "timesync-status"), ()),
    "localectl": (("status", "list-locales", "list-keymaps"), ()),
    "iptables": ((), ("-L", "-S", "--list", "--list-rules")),
    "ip6tables": ((), ("-L", "-S", "--list", "--list-rules")),
    "iptables-save": ((), ()),
    "iptables-restore": ((), ()),
    "nft": (("list",), ()),
    "ufw": (("status", "show", "app"), ()),
    "firewall-cmd": ((), ("--state",)),
    "pfctl": ((), ("-s", "-sr", "-sa", "-si", "-ss", "-sn")),
    "security": ((), ()),
    "crontab": ((), ("-l",)),
    "atrm": ((), ()),
    "sysctl": ((), ()),
    "nvram": ((), ("-p", "-x")),
    "route": (("get", "print", "show", "monitor"), ("-n",)),
    "chpst": ((), ()),
}
for _name, (_words_read, _flags_read) in _SETTINGS_TOOLS.items():
    _effect = E_SCHEDULE if _name in ("crontab", "atrm") else E_SETTINGS
    _RULES[_name] = _guarded(_effect, frozenset(_words_read), frozenset(_flags_read))
_RULES["iptables-save"] = _reads


@_rule("networksetup")
def _networksetup(j, c, args):
    first = (args[0].value or "") if args else ""
    if not first or first.startswith(
        ("-list", "-get", "-print", "-show", "-is", "-version", "-help")
    ):
        return c.safe()
    return c.destroy(E_SETTINGS)


@_rule("firewall-cmd")
def _firewall_cmd(j, c, args):
    texts = [w.value or "" for w in args]
    if all(t.startswith(("--state", "--list", "--get", "--query", "--zone")) for t in texts):
        return c.safe()
    return c.destroy(E_SETTINGS)


@_rule("security")
def _security(j, c, args):
    words = _words(args)
    if words[:1] and words[0].startswith(("find-", "list-", "show-", "verify-", "dump-")):
        return c.safe()
    return c.destroy(E_SETTINGS) if words else c.safe()


@_rule("sysctl")
def _sysctl(j, c, args):
    if any(w.value in ("-w", "--write", "-p", "--load", "--system") for w in args):
        return c.destroy(E_SETTINGS)
    return c.destroy(E_SETTINGS) if any("=" in w.text for w in args) else c.safe()


@_rule("nvram")
def _nvram(j, c, args):
    if any(w.value in ("-d", "-c") or "=" in w.text for w in args):
        return c.destroy(E_SETTINGS)
    return c.safe()


@_rule("crontab")
def _crontab(j, c, args):
    o = _opts(args, "u", set())
    return c.safe() if o.has("-l") and not o.pos else c.destroy(E_SCHEDULE)


@_rule("ip")
def _ip(j, c, args):
    words = _words(args)
    if not words:
        return c.safe()
    changes = {"add", "del", "delete", "set", "flush", "change", "replace", "append", "prepend"}
    changes |= {"up", "down", "link-netnsid", "exec"}
    return c.destroy(E_SETTINGS) if changes & set(words[1:]) else c.safe()


@_rule("ifconfig")
def _ifconfig(j, c, args):
    words = [w.value for w in args if w.static]
    if len(words) <= 1 or words[:1] in (["-a"], ["-l"], ["-s"]):
        return c.safe()
    return c.destroy(E_SETTINGS)


@_rule("hostname")
def _hostname(j, c, args):
    if not args or all((w.value or "").startswith("-") for w in args):
        return c.safe()
    return c.destroy(E_SETTINGS)


@_rule("date", "gdate")
def _date(j, c, args):
    for word in args:
        text = word.value or ""
        if (
            text in ("-s", "--set")
            or text.startswith("--set=")
            or re.fullmatch(r"\d{8,12}(\.\d\d)?", text)
        ):
            return c.destroy(E_SETTINGS)
    return c.safe()


@_rule("at", "batch")
def _at(j, c, args):
    if any(w.value in ("-l", "-c") for w in args):
        return c.safe()
    if c.stdin is not None:
        return _worse(c.destroy(E_SCHEDULE), j.stdin_script(c))
    return c.destroy(E_SCHEDULE)


@_rule("mktemp", "tempfile")
def _mktemp(j, c, args):
    return c.change(C_TEMP)


@_rule("renice")
def _renice(j, c, args):
    return c.change(C_PROGRAM)


@_rule("ssh-keygen")
def _ssh_keygen(j, c, args):
    o = _opts(args, "fRbtCNPZaEmnOrsVwz", set())
    if o.has("-R"):
        return c.destroy(E_SETTINGS)
    if o.has("-l", "-y", "-F", "-B", "-L", "-Q"):
        return c.safe()
    target = o.value("-f")
    if target is None:
        return c.destroy(E_SETTINGS)
    return j.write(target, c.state, c.text)


@_rule("ssh-add")
def _ssh_add(j, c, args):
    flags = {w.value for w in args}
    if flags & {"-l", "-L", "-T"}:
        return c.safe()
    return c.destroy(E_SETTINGS) if flags & {"-d", "-D", "-x", "-X"} else c.change(C_SESSION)


@_rule("find", "gfind")
def _find(j, c, args):
    v = c.safe()
    roots = []
    k = 0
    while k < len(args) and args[k].value in ("-H", "-L", "-P"):
        k += 1
    while k < len(args) and (args[k].value or "x")[:1] not in "-(!":
        roots.append(args[k])
        k += 1
    # The names find passes to -exec lie under its starting folders.
    kinds = {j.locate(w, c.state).kind for w in roots} if roots else {"inside"}
    if not roots and c.state.cwd is not None:
        kinds = {j._kind(c.state.cwd)}
    if not roots and c.state.cwd is None:
        kinds = {"dynamic"}
    kind = "outside" if "outside" in kinds else kinds.pop() if len(kinds) == 1 else "dynamic"
    placeholder = _hint_word(kind) if kind != "dynamic" else _Word([_Part("var", "{}")], "{}")
    value_tests = {"-name", "-iname", "-path", "-ipath", "-regex", "-iregex", "-type", "-mtime"}
    value_tests |= {"-mmin", "-size", "-user", "-group", "-perm", "-newer", "-maxdepth", "-xtype"}
    value_tests |= {"-mindepth", "-printf", "-wholename", "-iwholename", "-lname", "-ilname"}
    value_tests |= {"-samefile", "-inum", "-links", "-uid", "-gid", "-atime", "-ctime", "-amin"}
    value_tests |= {"-cmin", "-used", "-fstype", "-context", "-regextype", "-newermt", "-D"}
    while k < len(args):
        text = args[k].value
        if text == "-delete":
            # Everything it deletes lies under its starting folders.
            if j.undoable(roots or [_lit(".")], c.state):
                return _worse(v, c.change(C_UNDO_DELETE))
            return c.destroy(E_DELETE)
        if text in ("-exec", "-execdir", "-ok", "-okdir"):
            command = []
            k += 1
            while k < len(args) and args[k].value not in (";", "+"):
                word = args[k]
                command.append(placeholder if "{}" in (word.value or "") else word)
                k += 1
            listed, j.listed = j.listed, (roots or [_lit(".")]) if kind == "inside" else None
            try:
                v = _worse(v, j.inner(command, _Call(j, c.state, c.text, None)))
            finally:
                j.listed = listed
        elif text in ("-fprint", "-fprint0", "-fls", "-fprintf"):
            if k + 1 < len(args):
                v = _worse(v, j.write(args[k + 1], c.state, c.text))
            k += 2 if text != "-fprintf" else 3
            continue
        elif text in value_tests:
            k += 1
        k += 1
    return v


@_rule("fd", "fdfind")
def _fd(j, c, args):
    texts = [w.value for w in args]
    for flag in ("-x", "--exec", "-X", "--exec-batch"):
        if flag in texts:
            index = texts.index(flag)
            command = []
            for word in args[index + 1 :]:
                if word.value == ";":
                    break
                command.append(_hint_word("inside") if "{" in (word.value or "") else word)
            return j.inner(command or [_hint_word("inside")], _Call(j, c.state, c.text, None))
    return c.safe()


@_rule("rg", "ripgrep")
def _rg(j, c, args):
    pre = any((w.value or "").startswith("--pre") for w in args)
    return c.change(C_PROGRAM) if pre else c.safe()


@_rule("yq", "jq", "mlr")
def _jq_like(j, c, args):
    flags = {w.value for w in args}
    if flags & {"-i", "--inplace", "-I", "--in-place"}:
        files = [w for w in _opts(args, "", set()).pos[1:]]
        return j.edit_in_place(files, c)
    return c.safe()


@_rule("plutil", "codesign", "xmllint", "pandoc", "split", "csplit", "patch")
def _writes_named_output(j, c, args):
    o = _opts(args, "oi", {"--output", "-o"})
    out = o.value("-o", "--output")
    name = c.name
    if name == "xmllint" and out is None:
        return c.safe()
    if name == "codesign" and not o.has("-s", "--sign", "--remove-signature"):
        return c.safe()
    if name == "plutil" and not o.has("-convert", "-insert", "-replace", "-remove", "-c"):
        return c.safe()
    if out is not None:
        return j.write(out, c.state, c.text)
    return c.change(C_FILES)


@_rule("ffmpeg")
def _ffmpeg(j, c, args):
    return c.change(C_FILES)


# Runners that run another command after their own options.


def _runner(values="", long_values=frozenset(), skip=0, separator=False):
    def rule(j, c, args):
        o = _opts(args, values, long_values, stop=True)
        rest = o.pos
        if separator and any(w.value == "--" for w in args):
            index = next(i for i, w in enumerate(args) if w.value == "--")
            rest = args[index + 1 :]
        return j.inner(rest[skip:], c)

    return rule


_RULES["cross-env"] = _env
_RULES["env-cmd"] = _runner("fer", {"--file", "--environments"})
_RULES["dotenv"] = _runner("ecv", set(), separator=True)
_RULES["direnv"] = lambda j, c, args: (
    _runner(skip=2)(j, c, args) if _words(args)[:1] == ["exec"] else c.change(C_SESSION)
)
_RULES["devbox"] = lambda j, c, args: (
    _runner(skip=1)(j, c, args) if _words(args)[:1] == ["run"] else c.change(C_TOOL)
)
_RULES["xcrun"] = _runner("", {"--sdk", "--toolchain"})
_RULES["nodemon"] = lambda j, c, args: c.change(C_TOOL)
