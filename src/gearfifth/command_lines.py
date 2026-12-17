"""What a shell command line says of itself, read from its text alone: whether it runs
tests, whether its exit status says how they went (``exit_tells``), and the public name a
timeline gives it (``public_name``). Nothing runs and no file is opened.

Nothing is guessed: a line with a here-document, a loop, a substitution or anything else
this small reader does not follow is no test run. Nor is ``python test_x.py``: without
a runner of its own a test file exits 0 having run nothing (``python -m pytest`` is one).
"""

from __future__ import annotations

import re
from functools import lru_cache
from typing import NamedTuple

MAX_COMMAND = 16 * 1024  # longer command lines are not read
# Programs that run tests; with this word first; and as a Python module.
TEST_RUNNERS = tuple(
    "pytest py.test tox nox nose2 jest vitest mocha ava rspec phpunit pest ctest gotestsum ginkgo"
    " bats busted".split()
)
_WITH = {"playwright": "test", "cypress": "run", "karma": "start", "artisan": "test"}
_MODULES = set("pytest unittest nose2 tox nox".split())
# Programs whose words name what they run: any of the words, or only the first.
_ANY = set("make task rake gradle mvn sbt ninja xcodebuild".split())
_FIRST = set(
    "npm pnpm yarn bun deno cargo go swift dotnet mix just lein zig dart flutter bazel nx turbo"
    " meson composer".split()
)
_BEFORE = dict.fromkeys("npm pnpm yarn bun turbo composer dart".split(), ("run", "run-script"))
_BEFORE |= {"deno": ("task",), "zig": ("build",)}
_OTHER_NAME = (
    r"(?!.*\b(?:data|fixture|env|db|dep|setup|clean|build|compile|lint|format|fmt|type|tsc|docs?\b"
    r"|report|server|image|install|up|down|st(?:art|op)|prepare|watch|cert|key|user|seed|gen|create"
    r"|config|init|list|publish|size|bench|open|dev|token|cluster|container|volume|file|tool|bin))"
)
_TEST_NAME = re.compile(rf"tests?|test[:-]{_OTHER_NAME}[\w:.-]+")
_TEST_ENV = re.compile(rf"{_OTHER_NAME}.*?(?<![a-z])(?:(?:py|unit)?tests?|py\d+|pypy\d*)(?![a-z])")
_ENV_OPTION = {"tox": r"-[rvq]*[emf]|--env=?"}  # the options that choose what they run
_ENV_OPTION["nox"] = r"-[rRNvx]*[estkp]|--(?:sessions?|tags|keywords|pythons?)=?"
_CHECKS = {**dict.fromkeys("make gmake just task gradle".split(), "check"), "mvn": "verify"}
_SCRIPT = re.compile(r"run[-_]?tests?(?:\.sh|\.py|\.js|\.ts)?|tests?(?:\.sh)?")
# With these a program prints, lists or builds, or ends with 0 whatever the tests did.
_NEVER = re.compile(
    r"-h|--?list\w*|--(?:version|help\w*|collectonly|co|norun|notest|init|dry(?:run)?|clearcache"
    r"|show(?:only|config)?|cacheshow|fixtures\w*|funcargs|markers|setup(?:plan|only)|graph|usage"
    r"|ignoreerrors|failnever|ifpresent|watch(?:all)?|summary|status|evaluate|tasks|describe"
    r"|printlabels|passwithnotests|onlychanged|changed(?:since)?|lastcommit|installonly)"
    r"|-(?:dskiptests|dmaven\.test\..*|pskiptests)"
)
_NEVER_OF = {
    "pytest": "-V", "go": r"-[cn]|--?bench\S*|(?:--?run=)?(?:\^\$|XXX|NONE)", "ctest": "-N",
    "tox": "-(?=[rvq]*[aln])[rvqaln]+|-b|--(?:pkg-only|sdistonly|devenv)|config|devenv|exec|depends"
    "|quickstart|schema|man|list|[cdelq]|de", "nox": "-[rv]*l", "jest": "-[vo]", "mocha": "-V|init",
    "vitest": "-v|list|bench|init|watch", "make": "-[a-zA-Z]*[inqtv].*|--(?:touch|question|just.*)",
    "just": "-[nlV]|--(?:dump|fmt|choose|variables)", "task": "-[nlw]", "gradle": "-[mv]",
    "mvn": "-fn|-v", "rake": "-[nTPDV]", "rspec": "-v", "ninja": "-[nt]", "bats": "-[cv]|--count",
    "swift": "-l|list|--(?:show|generate).*", "bazel": "--nobuild", "gotestsum": "tool",
    "node": "--(?:check|eval|print)|-[cvep]", "php": "-[liv]", "ava": "--reset-cache", "zig": "-l",
    "ginkgo": "build|bootstrap|generate|outline|labels|unfocus|version|help|watch", "dotnet": "-t",
    "npm": "-[ov]", "yarn": "-[ov]", "pnpm": "-[ov]", "bun": "-[ov]", "cargo": "-V",
    "phpunit": "--(?:generate|migrate|warm|check|atleast).*", "meson": "--benchmark",
    "xcodebuild": "-(?:n|dry-run|show.*|enumerate.*|version)", "composer": "-V", "playwright": "-V",
}  # fmt: skip
_VALUES = set(  # options whose value is the next word
    "-C -f -F -p -w -x -c -H -R -P -pl --prefix --cwd --filter --dir --directory --project"
    " --package --workspace --manifest-path --file --tests --exclude-task --git-dir --work-tree"
    " --context --namespace --kubeconfig --profile --env-file --repo --with --extra --group"
    " --python --target-dir --task -scheme -project -workspace -destination -configuration -sdk"
    " -testPlan -derivedDataPath -target -arch -resultBundlePath".split()
)
_LAUNCHERS = {
    **dict.fromkeys("uv poetry pipenv pdm hatch rye".split(), "run"),
    **dict.fromkeys("bundle pnpm yarn".split(), "exec"), "npx": "", "bunx": "",
}  # fmt: skip
_RESERVED = set("if then elif else fi for while until do done case esac select function".split())
_RESERVED |= set("{ } ! [[ coproc".split())
_ENDS = set("exit return exec trap eval alias".split())
_PYTHON = re.compile(r"python(?:\d(?:\.\d+)?)?")
_ASSIGNS = re.compile(r"[A-Za-z_]\w*(?:\[[^]]*\])?\+?=")
# The commands a line's own command may stand behind, and their options that take a value.
_WRAPS = {"env": "uPC", "time": "fo", "nice": "n", "timeout": "ks", "command": "", "exec": "a"}
_WRAP_OPTION = re.compile(r"-[a-zA-Z0]?|-\d+|-[nks]\S+|--(?:[a-z-]+=.*|preserve-status)?")


class Tells(NamedTuple):
    """What a command line's exit status says of the tests it runs."""

    passed: bool  # 0 says that they ran and passed
    failed: bool  # another one says that they failed


_TESTS = Tells(True, True)


class _Word(NamedTuple):
    text: str  # after quote removal
    plain: bool = True  # written without quotes and expansions


class _Unknown(Exception):
    """The text is not what this reader follows."""


_TOKEN = re.compile(
    r"(?P<gap>[ \t\r]+|\\\n|#[^\n]*)|(?P<to>\d*(?:>>|>\||[<>]&|<>|[<>])|&>>?)"
    r"|(?P<op>&&|\|\||\|&|;;|[\n;&|()])"
)
_PIECE = re.compile(
    r"(?P<span>[^\s;&|()<>\\'\"`$]+)|'(?P<raw>[^']*)'|\"(?P<text>(?:[^\"\\]|\\.)*)\"|\\(?P<one>.?)"
    r"|\$(?:\w+|\{\w+\}|[@*#?!$-])?(?![({'\"])",
    re.S,
)


def _word(text: str, at: int) -> tuple[_Word, int]:
    parts, plain = [], True
    while at < len(text) and text[at] not in " \t\r\n;&|()<>":
        piece = _PIECE.match(text, at)
        if piece is None or re.search(r"`|\$\(|\$\{\w*[^\w}]", piece["text"] or ""):
            raise _Unknown  # an unbalanced quote, or a substitution
        kind, at = piece.lastgroup, piece.end()
        part = piece[kind or 0]
        if kind == "text":
            part = re.sub(r'\\(["\\`$])', r"\1", part)
        parts.append(part.removeprefix("\n") if kind == "one" else part)
        plain = plain and kind == "span"
    return _Word("".join(parts), plain), at


def _tokens(text: str):
    """The line's words, and its operators as plain text, without redirections."""
    at, target = 0, False
    while at < len(text):
        match = _TOKEN.match(text, at)
        if match is None:
            word, at = _word(text, at)
            if not target:
                yield word
            target = False
            continue
        at, kind = match.end(), match.lastgroup
        if kind != "gap" and (target or match[0] == ";;"):
            raise _Unknown
        if kind == "to" and text[at : at + 1] in ("(", "<") or text.startswith("((", at - 1):
            raise _Unknown  # a process substitution, a here-document, or ((arithmetic))
        target = target or kind == "to"
        if kind == "op":
            yield match[0].replace("|&", "|")
    if target:
        raise _Unknown


def _line(text: str, depth: int = 0) -> Tells | None:
    """The whole line. Its status tells of a test run that only ``&&`` follows: 0 says that
    it passed; another status is the last command's to tell. Nothing is told when a test run
    stands before a ``;``, or the line has a ``||``, a ``|``, an ``&`` or an exit."""
    # before: the operator before the next command, or "done" after one.
    parts, words, opened, before, loose = [[]], [], 0, "", False
    for token in (*_tokens(text), ""):
        if isinstance(token, _Word):
            if before == "done":
                raise _Unknown
            words.append(token)
            continue
        if words:
            if token == "(" or words[0].text in _RESERVED:
                raise _Unknown  # a function, or a compound command
            command = _behind(words)
            loose = loose or any(w.text in _ENDS for w in words[: len(words) - len(command) + 1])
            parts[-1].append(_judge(command, depth))
            words, before = [], "done"
        if token == "(" and before != "done":
            opened, before = opened + 1, "("
        elif token == ")" and before in ("done", "") and opened:
            opened, before = opened - 1, "done"
        elif token in ("&&", "||", "|", "&") and before == "done":
            loose, before = loose or token != "&&", "" if token == "&" else token
        elif token in (";", "\n", "") and before in ("done", "") and (parts[-1] or token != ";"):
            before = ""
            parts += [[]] if parts[-1] else []
        elif token != "\n" or before == "done":
            raise _Unknown
    *earlier, last = [part for part in parts if part] or [[None]]
    if opened:
        raise _Unknown
    if any(told for part in earlier for told in part) or loose and any(last):
        return Tells(False, False)
    if not any(last):
        return None
    return Tells(all(told.passed for told in last if told), bool(last[-1] and last[-1].failed))


def _judge(words: list[_Word], depth: int) -> Tells | None:
    """One simple command's words, through the programs that run another one."""
    if not words:
        return None
    name, args = _program(words[0]), words[1:]
    if name in ("sh", "bash", "zsh"):
        while args and re.fullmatch(r"-[abd-mo-z]+", args[0].text):
            args = args[1:]
        if len(args) > 1 and re.fullmatch(r"-[a-mo-z]*c", args[0].text) and not depth:
            return _line(args[1].text, 1)
        script = args and _SCRIPT.fullmatch(_base(args[0])) and not _never("", args)
        return _TESTS if script else None
    own = _LAUNCHERS.get(name)
    if own is None or own and [word.text for word in args[:1]] != [own]:
        return _TESTS if _runs_tests(name, words[0].text, args) else None
    rest = _operand(args[1:] if own else args)
    if not rest or _never("npm", args[: len(args) - len(rest)]):
        return None
    if rest[0].text == "-m" and _interpreted(rest):
        return _TESTS
    if own == "run" and _TEST_NAME.fullmatch(rest[0].text) and not _never("", rest):
        return _TESTS  # a script of the project
    program = rest[0].text.split("@", 1)[0] or rest[0].text
    return _judge([rest[0]._replace(text=program), *rest[1:]], depth)


def _base(word: _Word) -> str:
    return word.text.rsplit("/", 1)[-1]


def _program(word: _Word) -> str:
    """The program's base name: pytest for .venv/bin/pytest, gradle for ./gradlew."""
    return re.sub(r"^g(?=make$)|(?<=^gradle)w$|(?<=^mvn)w$", "", _base(word))


def _behind(words: list[_Word]) -> list[_Word]:
    """The command behind assignments, env, time, nice, timeout N, command and exec."""
    while words:
        text = words[0].text
        if _ASSIGNS.match(text):
            words = words[1:]
        elif text in _WRAPS:
            own, words = words[0], words[1:]
            while words and words[0].text.startswith("-"):
                option = words[0].text
                if text == "command" or option == "-S" or not _WRAP_OPTION.fullmatch(option):
                    return [own]  # command -v only looks; env -S has words of its own
                words = words[2 if len(option) == 2 and option[1] in _WRAPS[text] else 1 :]
            words = words[1:] if text == "timeout" else words
        else:
            break
    return words


def _operand(args: list[_Word]) -> list[_Word]:
    """The arguments from the first operand (or ``-m``) on, past a program's options."""
    while args and args[0].text.startswith(("-", "+")) and args[0].text != "-m":
        if args[0].text == "--":
            return args[1:]
        args = args[2 if args[0].text in _VALUES else 1 :]
    return args


def _operands(args: list[_Word]) -> list[str]:
    texts, found = [word.text for word in args], []
    args = args[: texts.index("--") if "--" in texts else len(args)]
    while args := _operand(args):
        found.append(args[0].text)
        args = args[1:]
    return found


def _never(name: str, args: list[_Word]) -> bool:
    """Whether nothing is run, or the status would not say how the tests went."""
    own = re.compile(_NEVER_OF.get(name, "(?!)"))
    texts = [(w.text, re.sub(r"(?<=\w)-|=(?!false).*", "", w.text).lower()) for w in args]
    return any(own.fullmatch(text) or _NEVER.fullmatch(option) for text, option in texts)


def _interpreted(args: list[_Word]) -> bool:
    """The arguments of python, node or php: a module, or a script."""
    while args and re.match(r"-(?![mcepi-]?$|V)", args[0].text):
        args = args[2 if args[0].text in ("-X", "-W", "-r", "--require", "--import") else 1 :]
    if not args or re.match(r"-([cepi-]?$|V)", args[0].text) or _never("pytest", args):
        return False
    second, base = "".join(word.text for word in args[1:2]), _base(args[0])
    if args[0].text == "-m":
        return second in _MODULES and _runs_tests(second, "", args[2:])
    return second == "test" if base in ("manage.py", "artisan") else bool(_SCRIPT.fullmatch(base))


def _runs_tests(name: str, path: str, args: list[_Word]) -> bool:
    texts = [word.text for word in args]
    if _PYTHON.fullmatch(name) or name in ("node", "php") and "--test" not in texts:
        return not _never(name, args) and _interpreted(args)
    if _never(name, args):
        return False
    operands = _operands(args)
    if name in _ENV_OPTION:
        chosen = _chosen(texts, _ENV_OPTION[name])
        return chosen is None or any(_TEST_ENV.match(env) for env in chosen)
    if name == "gradle" and re.search(r"(?:-x|--exclude-task)[ =]?\S*[tT]est", " ".join(texts)):
        return False
    if name in TEST_RUNNERS or name in ("node", "unittest"):
        return True
    if name in _WITH:
        return operands[:1] == [_WITH[name]]
    if name in _ANY:
        return any(_test_word(word, name) for word in operands)
    if name not in _FIRST:
        system = path in ("/bin/test", "/usr/bin/test")
        return "/" in path and bool(_SCRIPT.fullmatch(name)) and not system
    if operands[:1] == ["workspace"]:
        operands = operands[2:]
    if operands[:1] and operands[0] in _BEFORE.get(name, ()):
        operands = operands[1:]
    first = operands[0] if operands else ""
    if name in ("yarn", "pnpm", "bun") and first in TEST_RUNNERS:
        return not _never(first, args)
    if name == "cargo" and first == "nextest":
        return operands[1:2] == ["run"]
    return _test_word(first, name) or (name, first) == ("npm", "t")


def _chosen(texts: list[str], option: str) -> list[str] | None:
    """The environments tox or nox is told to run; None when it is told of none."""
    chosen, taking = None, False
    for text in texts[: texts.index("--") if "--" in texts else len(texts)]:
        if text.startswith("-"):
            taking = re.match(option, text)
            text = text[taking.end() :] if taking else ""
        if taking:
            chosen = (chosen or []) + re.split(r"[,\s]+", text)
    return chosen


def _test_word(word: str, program: str) -> bool:
    if program == "gradle":
        word = re.sub(r"^.*:|(?<=test)[A-Z]\w*(?<!Classes)(?<!Resources)(?<!Jar)$", "", word)
    return bool(_TEST_NAME.fullmatch(word)) or word == _CHECKS.get(program)


def exit_tells(command: str) -> Tells | None:
    """What the line's exit status tells of the tests it runs; None: it runs none."""
    return _told(command) if len(command) <= MAX_COMMAND else None


@lru_cache(maxsize=2048)
def _told(command: str) -> Tells | None:
    try:
        return _line(command)
    except (_Unknown, RecursionError):
        return None


def is_test_run(command: str) -> bool:
    """Whether ``command`` runs tests, whatever its exit status says of them."""
    return exit_tells(command) is not None


def report_runner(command: str) -> str | None:
    """Identify a single test invocation whose output can describe the whole step."""
    if exit_tells(command) != _TESTS:
        return None
    tokens = list(_tokens(command))
    while tokens and tokens[-1] == "\n":
        tokens.pop()
    if any(not isinstance(token, _Word) for token in tokens):
        return None  # even two successful tests chained with && have separate reports
    words = _behind(tokens)
    if not words:
        return None
    name = _base(words[0])
    if name in ("npm", "pnpm", "yarn", "bun"):
        return "package"
    if name in _LAUNCHERS:
        launch = _LAUNCHERS[name]
        if launch and (len(words) < 2 or words[1].text != launch):
            return None
        words = _operand(words[2:] if launch else words[1:])
        if not words:
            return None
        name = _base(words[0])
    if _PYTHON.fullmatch(name):
        args = _operand(words[1:])
        if len(args) < 2 or args[0].text != "-m":
            return None
        name = args[1].text
    if name in ("pytest", "py.test"):
        return "pytest"
    if name == "node" and any(word.text == "--test" for word in words[1:]):
        return "node"
    if name in ("jest", "vitest"):
        return "jest"
    return None


_NAMED = set(
    "git cargo go npm pnpm yarn bun deno docker podman kubectl helm terraform gh uv poetry pip"
    " pip3 brew apt make just task gradle gradlew mvn mvnw dotnet swift mix rake bundle composer"
    " rustup systemctl launchctl".split()
)
_FLAG = re.compile(r"-[qvykBiU]{1,2}|-j\d*|--(?:silent|quiet|verbose|yes|recursive)|.+=.*")
_KNOWN = _NAMED | _FIRST | _ANY | {*TEST_RUNNERS, *_WITH, *_LAUNCHERS, "node", "sh", "bash"}
_PATH = re.compile(r"(?:[\w.~+@-]*/)*[\w.+@-]+")


def _public(words: list[_Word]) -> list[_Word]:
    """The words from the first operand on, when it has the shape of a sub-command."""
    while words and (words[0].text in _VALUES or _FLAG.fullmatch(words[0].text)):
        words = words[2 if words[0].text in _VALUES else 1 :]
    shaped = words and words[0].plain and re.fullmatch(r"[a-z][a-z0-9:-]{1,19}", words[0].text)
    return words if shaped else []


def public_name(command: str) -> str:
    """What a timeline may call the line: its program, with the module of ``python -m``, or
    the sub-command, target or script that is a plain word. Paths, URLs, options, quoted text
    and expansions stay out. "" when the line cannot be read that far."""
    return _named(command[:MAX_COMMAND])


@lru_cache(maxsize=2048)
def _named(command: str) -> str:
    words: list[_Word] = []
    try:
        for token in _tokens(command):
            if isinstance(token, _Word):
                words.append(token)
            elif token in "&&;\n" and "".join(w.text for w in _behind(words)[:1]) in ("", "cd"):
                words = []
            elif token != "(" or words:
                break
    except (_Unknown, RecursionError):
        pass  # what stands before it is a command's beginning all the same
    words = _behind(words) or words or [_Word("")]
    name, args, own = _base(words[0]), words[1:], []
    # A quoted word, or one with an expansion, is named when it is a well-known program.
    known = name in _KNOWN or _PYTHON.fullmatch(name)
    if not (_PATH.fullmatch(words[0].text) if words[0].plain else known):
        return ""
    if _PYTHON.fullmatch(name):
        while args and re.fullmatch(r"-[BbdEIiOPqRSsuvx]+|-[XW].*", args[0].text):
            args = args[2 if args[0].text in ("-X", "-W") else 1 :]
        module = args[1] if len(args) > 1 and args[0].text == "-m" else _Word("")
        if module.plain and re.fullmatch(r"(?=.{1,60}\Z)[A-Za-z_][\w.]*", module.text, re.A):
            own = ["-m", module.text]
    elif name in _NAMED and (args := _public(args)):
        own = [args[0].text]
        if own == ["run"] and (name in _BEFORE or name in _LAUNCHERS) or own == ["compose"]:
            own += [word.text for word in _public(args[1:])[:1]]
    return " ".join([name, *own])
