"""Find a project's test commands in code, so TDD does not spend model turns guessing them.

A detection names a built-in runner, or command templates for runner command. Templates
use {file} (the test file), {folder} (its folder) and {name} (its file name without the
extension). Gear Fifth only reports commands it can run as found; anything uncertain is left
to the model.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import stat
from pathlib import Path

# Scripts most likely to run only the unit tests, in order of preference.
SCRIPTS = ("test:unit", "test-unit", "unit", "test")


def fill(template: str, test_file: str) -> str:
    path = Path(test_file)
    folder = path.parent.as_posix()
    return (
        template.replace("{file}", path.as_posix())
        .replace("{folder}", folder)
        .replace("{name}", path.stem)
    )


def detect(cwd: Path) -> dict | None:
    cwd = Path(cwd)
    if (cwd / "Cargo.toml").is_file():
        return {"runner": "cargo"}
    if (cwd / "go.mod").is_file():
        return command("go test ./{folder}", "go test ./...")
    if (cwd / "pom.xml").is_file():
        return command("mvn -q test -Dtest={name}", "mvn -q test")
    if (cwd / "gradlew").is_file() and any(
        (cwd / name).is_file() for name in ("build.gradle", "build.gradle.kts")
    ):
        return command("./gradlew test --tests {name}", "./gradlew test")
    if _uses_pytest(cwd):
        return {"runner": "pytest"}
    if (cwd / "package.json").is_file():
        return _javascript(cwd)[0]
    return None


def why_not_detected(cwd: Path) -> str | None:
    """Why Gear Fifth derived no test command from this folder's package.json, if it
    has one: said with the request to give the commands."""
    cwd = Path(cwd)
    if detect(cwd) is not None or not (cwd / "package.json").exists():
        return None
    return _javascript(cwd)[1]


# A project file larger than this is not read for test commands.
MAX_PROJECT_FILE = 1 << 20


def _project_text(path: Path) -> str | None:
    """A small regular file's text, never following a link nor blocking on a pipe."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    except OSError:
        return None
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return None
        with os.fdopen(fd, "rb", closefd=False) as stream:
            raw = stream.read(MAX_PROJECT_FILE + 1)
    except OSError:
        return None
    finally:
        os.close(fd)
    return None if len(raw) > MAX_PROJECT_FILE else raw.decode(errors="replace")


def command(test: str, suite: str) -> dict:
    return {"runner": "command", "test_command": test, "suite_command": suite}


def _uses_pytest(cwd: Path) -> bool:
    if (cwd / "pytest.ini").is_file() or (cwd / "conftest.py").is_file():
        return True
    sections = {
        "pyproject.toml": "[tool.pytest",
        "setup.cfg": "[tool:pytest]",
        "tox.ini": "[pytest]",
    }
    for name, marker in sections.items():
        text = _project_text(cwd / name)
        if text is not None and marker in text:
            return True
    return False


def _shell_words(text: str) -> list[tuple[str, str]] | None:
    """Each word of a one-line shell command as written, quotes kept, with its value.

    Gear Fifth's command reuses the script's words exactly as the project wrote them,
    so quoted text stays quoted text and an unquoted pattern stays a pattern: splitting
    and joining again would turn quoted text into words the shell runs. None when the
    text cannot be read as words.
    """
    words, current, quote, index = [], "", None, 0
    while index < len(text):
        char = text[index]
        if quote:
            current += char
            if char == quote:
                quote = None
            elif char == "\\" and quote == '"' and index + 1 < len(text):
                index += 1
                current += text[index]
        elif char in "'\"":
            quote, current = char, current + char
        elif char == "\\" and index + 1 < len(text):
            current += char + text[index + 1]
            index += 1
        elif char.isspace():
            if current:
                words.append(current)
            current = ""
        else:
            current += char
        index += 1
    if quote:
        return None
    if current:
        words.append(current)
    result = []
    for word in words:
        try:
            values = shlex.split(word)
        except ValueError:
            return None
        if len(values) > 1:
            return None
        result.append((word, values[0] if values else ""))
    return result


def _javascript(cwd: Path) -> tuple[dict | None, str | None]:
    """The commands derived from the test script, or None with the reason.

    What runs is the script's own words exactly as written, followed by the test file
    (and ``--run`` for vitest when the script does not say ``run``): nothing is
    dropped or reinterpreted. A script for which that would change its meaning is
    not reused, and the reason is given.
    """
    text = _project_text(cwd / "package.json")
    if text is None:
        return None, "package.json is not a small regular file (a link, a pipe or over 1 MiB)"
    try:
        scripts = json.loads(text).get("scripts") or {}
        names = [name for name in SCRIPTS if isinstance(scripts.get(name), str)]
    except (ValueError, AttributeError, RecursionError):
        # Not JSON, or nested too deeply: no command is guessed from it.
        return None, "package.json cannot be read as JSON"
    if not names:
        return None, None
    name = names[0]
    script = scripts[name]
    hooks = [f"{step}{name}" for step in ("pre", "post") if f"{step}{name}" in scripts]
    if hooks:
        return None, (
            f"the {name} script has {' and '.join(hooks)} steps, which running the test "
            "runner directly would skip"
        )
    # Only one plain command is reused: no lists, pipes, redirections or background jobs.
    if re.search(r"[;&|<>`\n\r]", script):
        return None, f"the {name} script is more than one plain command"
    words = _shell_words(script)
    if not words:
        return None, f"the {name} script cannot be read as words"
    if any(raw.startswith("#") for raw, _ in words):
        return None, f"the {name} script has a comment, after which a test file would be ignored"
    environment = []
    while words and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*=.*", words[0][0], re.S):
        environment.append(words.pop(0)[0])
    if not words or words[0][0] not in {"vitest", "jest", "mocha"}:
        return None, None
    runner, options = words[0][0], words[1:]
    binary = f"./node_modules/.bin/{runner}"
    if not (cwd / binary).is_file():
        return None, f"{binary} is not installed"
    values = {value for _, value in options}
    if values & {"watch", "--watch", "--watchAll", "-w"}:
        return None, f"the {name} script runs {runner} in watch mode"
    if runner == "mocha":
        return None, (
            "a mocha script's words do not tell option values from test paths, so Gear Fifth "
            "cannot run one test file with it without changing the script"
        )
    suite = " ".join([*environment, binary, *(raw for raw, _ in options)])
    if runner == "vitest" and "run" not in values:
        suite += " --run"
    return command(suite + " {file}", suite), None
