"""Build write results can report a syntax error after creating a Python file."""

import asyncio
import hashlib
import sys

import pytest

from gearfifth.tools import ToolRegistry


@pytest.fixture
def tools(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    registry = ToolRegistry(workspace, {"mode": "build", "home": str(tmp_path)})
    yield registry
    asyncio.run(registry.close())


def write(tools, path, content, mode="build"):
    return asyncio.run(
        tools.execute(
            {"id": "write", "name": "write", "arguments": {"path": path, "content": content}},
            {"mode": mode, "approved": True},
        )
    )


def test_new_python_syntax_error_is_advisory_and_names_the_host_version(tools):
    source = "def repeat(a, a):\n    return a\n"
    result = write(tools, "module.py", source)
    target = tools.workspace / "module.py"
    assert result["status"] == "success" and target.read_bytes() == source.encode()
    assert result["changed_paths"] == [str(target)]
    assert result["observed"] == [
        {"path": str(target), "sha256": hashlib.sha256(source.encode()).hexdigest()}
    ]
    assert result["output"].startswith("Updated module.py\n")
    assert f"Python {sys.version_info.major}.{sys.version_info.minor} at line 1" in result["output"]
    assert "duplicate argument" in result["output"]
    assert write(tools, "module.py", "def interim(:\n")["output"] == "Updated module.py"


def test_successful_python_check_leaves_only_the_requested_source_file(tools):
    marker = tools.workspace / "executed.txt"
    source = f"from pathlib import Path\nPath({str(marker)!r}).touch()\n"
    assert write(tools, "action.py", source)["output"] == "Updated action.py"
    assert list(tools.workspace.iterdir()) == [tools.workspace / "action.py"]


@pytest.mark.parametrize(
    ("name", "source", "mode"),
    [
        ("notes.txt", "def x(:\n", "build"),
        ("test_case.py", "def x(:\n", "tdd"),
        ("large.py", "def x(:\n" + "#" * (64 * 1024), "build"),
    ],
    ids=["non-python", "tdd", "large"],
)
def test_only_bounded_build_python_creations_get_a_note(tools, name, source, mode):
    assert write(tools, name, source, mode)["output"] == f"Updated {name}"


@pytest.mark.parametrize(
    "code",
    [
        'greeting = t"Hello {customer}"\n',
        "try:\n    pass\nexcept KeyError, ValueError:\n    pass\n",
        "from __future__ import unregistered_feature\n",
        "# coding: missing_project_codec\nname = 1\n",
    ],
    ids=["template", "multiple-exceptions", "future-import", "encoding"],
)
def test_an_unsupported_dialect_or_encoding_is_left_to_the_project(tools, code):
    assert write(tools, "dialect.py", code)["output"] == "Updated dialect.py"


def test_an_unfinished_definition_is_reported_even_when_the_parser_message_is_generic(tools):
    result = write(tools, "unfinished.py", "def task(:\n    pass\n")
    assert result["status"] == "success"
    assert "Syntax check with Python" in result["output"]
