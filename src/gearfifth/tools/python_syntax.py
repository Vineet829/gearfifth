"""Compiler feedback for the bytes of a newly created Python file."""

import subprocess
import sys


def _specific_error(source: bytes, error: SyntaxError) -> bool:
    """An older interpreter can reject valid new grammar. Report structural errors."""
    import ast
    import io
    import tokenize

    if isinstance(error, IndentationError) or error.msg == "expected ':'":
        return True
    if error.msg.startswith("future feature "):
        return False
    try:
        compile(source, "<saved bytes>", "exec", flags=ast.PyCF_ONLY_AST, dont_inherit=True)
    except SyntaxError:
        # A tokenizer-confirmed unfinished statement covers an unclosed delimiter
        # even when the parser's only message was the ambiguous "invalid syntax".
        try:
            for _ in tokenize.tokenize(io.BytesIO(source).readline):
                pass
        except tokenize.TokenError as problem:
            return problem.args[0].endswith("EOF in multi-line statement")
        except SyntaxError:
            pass
        return False
    # The host understands the grammar. Compiling can still find a duplicate
    # keyword argument, an illegal nonlocal declaration, or another binding error.
    return True


def _check() -> None:
    data = sys.stdin.buffer.read()
    try:
        compile(data, "<saved bytes>", "exec", dont_inherit=True)
    except SyntaxError as error:
        if _specific_error(data, error):
            location = f" at line {error.lineno}" if error.lineno else ""
            version = f"{sys.version_info.major}.{sys.version_info.minor}"
            print(f"Syntax check with Python {version}{location}: {ascii(error.msg[:160])}")


def note(data: bytes) -> str:
    """Compile in an isolated interpreter without importing the saved module."""
    if len(data) > 64 * 1024:
        return ""
    try:
        checked = subprocess.run(
            [sys.executable, "-I", "-S", "-B", "-Wignore", __file__],
            cwd="/",
            env={},
            input=data,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=2,
        )
    except (OSError, subprocess.TimeoutExpired):
        return ""
    if checked.returncode == 0 and checked.stdout:
        return "\n" + checked.stdout.decode("ascii").rstrip()
    return ""


if __name__ == "__main__":
    _check()
