"""The edit tool's matching: exact first, then one place once line ends, trailing
whitespace and quote styles are set aside, and never more. Every case compares the
file's bytes before and after, and the approval's diff with the real change."""

import asyncio
import difflib
import time

import pytest
import regex

from gearfifth.config import default_config
from gearfifth.providers.scripted import ScriptedProvider, text_reply, tool_reply
from gearfifth.runtime import RuntimeFactories, open_runtime
from gearfifth.tools import ToolRegistry
from gearfifth.tools.filesystem import replace_once

LEFT, RIGHT = "\u2018", "\u2019"  # typographic single quotes
OPEN, CLOSE = "\u201c", "\u201d"  # typographic double quotes


def registry(tmp_path, tolerant=None):
    workspace = tmp_path / "work"
    workspace.mkdir(exist_ok=True)
    config = {"home": str(tmp_path), "mode": "build"}
    if tolerant is not None:
        config["tolerant_edits"] = {"enabled": tolerant}
    return ToolRegistry(workspace, config)


def run(tools, name, arguments, context=None):
    return asyncio.run(
        tools.execute(
            {"id": "c", "name": name, "arguments": arguments},
            context or {"mode": "build", "approved": True},
        )
    )


def diff(path, before: bytes, after: bytes) -> str:
    """The diff the edit tool shows, built here from the file's real bytes."""
    lines = [
        line if line.endswith("\n") else line + "\n\\ No newline at end of file\n"
        for line in difflib.unified_diff(
            regex.findall(r"[^\n]*\n|[^\n]+", before.decode()),
            regex.findall(r"[^\n]*\n|[^\n]+", after.decode()),
            fromfile=path,
            tofile=path,
        )
    ]
    return "".join(lines)


# (case, file bytes, old, new, bytes after, or the error code with the file unchanged)
CASES = [
    ("exact", b"a = 1\nb = 2\n", "b = 2", "b = 3", b"a = 1\nb = 3\n"),
    (
        "file has trailing spaces",
        b"a = 1  \nb = 2\t\n",
        "a = 1\nb = 2\n",
        "a = 1\nb = 3\n",
        b"a = 1  \nb = 3\n",
    ),
    (
        "old has trailing spaces",
        b"a = 1\nb = 2\n",
        "a = 1 \nb = 2  ",
        "a = 1\nb = 3",
        b"a = 1\nb = 3\n",
    ),
    (
        "CRLF file, LF old",
        b"x = 1\r\ny = 2\r\nz = 3\r\n",
        "x = 1\ny = 2\n",
        "x = 1\ny = 20\nw = 0\n",
        b"x = 1\r\ny = 20\r\nw = 0\r\nz = 3\r\n",
    ),
    (
        "LF file, CRLF old",
        b"x = 1\ny = 2\n",
        "x = 1\r\ny = 2\r\n",
        "x = 1\r\ny = 3\r\n",
        b"x = 1\ny = 3\n",
    ),
    (
        "typographic quotes in the file",
        f"say({LEFT}hi{RIGHT})\nn = 1\n".encode(),
        "say('hi')\nn = 1",
        "say('hi')\nn = 2",
        f"say({LEFT}hi{RIGHT})\nn = 2\n".encode(),
    ),
    (
        "typographic quotes in old",
        b'title = "Notes"\n',
        f"title = {OPEN}Notes{CLOSE}",
        'title = "Plans"',
        b'title = "Plans"\n',
    ),
    (
        "all three at once",
        f"# {LEFT}one{RIGHT}  \r\nv = 1\r\n".encode(),
        "# 'one'\nv = 1\n",
        "# 'one'\nv = 2\n",
        f"# {LEFT}one{RIGHT}  \r\nv = 2\r\n".encode(),
    ),
    ("two places after setting aside", b"x  \ny\nx\ny\n", "x \ny", "z", "ambiguous_match"),
    ("two exact places", b"abc abc\n", "abc", "z", "ambiguous_match"),
    ("indentation differs", b"    a = 1\n    b = 2\n", "  a = 1\n  b = 2", "c", "no_match"),
    ("spaces inside a line differ", b"a  = 1\n", "a = 1", "a = 2", "no_match"),
    ("a space where the file has a tab", b"foo\tbar\n", "foo bar", "x", "no_match"),
    ("trailing space of old inside a line", b"foo\tbar\n", "foo ", "baz", "no_match"),
    ("a line break the file lacks", b"a\nb", "a\nb\n", "a\nc\n", "no_match"),
    ("only whitespace in old", b"a\nb\n", "  \n", "x", "no_match"),
    (
        "no final newline",
        b"a = 1  \nb = 2",
        "a = 1\nb = 2",
        "a = 1\nb = 3",
        b"a = 1  \nb = 3",
    ),
    (
        "tabs",
        b"if x:\n\treturn 1\t\n",
        "if x:\n\treturn 1\n",
        "if x:\n\treturn 2\n",
        b"if x:\n\treturn 2\n",
    ),
    ("tabs are not spaces", b"if x:\n\treturn 1\n", "if x:\n    return 1", "y", "no_match"),
    (
        "non-ASCII text",
        "λ = «ζ»  \n名前 = 'x'\u3000\n🙂\n".encode(),
        "λ = «ζ»\n名前 = 'x'\n",
        "λ = «ζ»\n名前 = 'y'\n",
        "λ = «ζ»  \n名前 = 'y'\n🙂\n".encode(),
    ),
    ("a file with a NUL character", b"a = 1  \n\x00\n", "a = 1\n", "a = 2\n", "no_match"),
]


@pytest.mark.parametrize("case, before, old, new, expected", CASES, ids=[c[0] for c in CASES])
def test_each_case_changes_the_file_only_as_the_rule_says(
    tmp_path, case, before, old, new, expected
):
    tools = registry(tmp_path)
    path = tools.workspace / "f.txt"
    path.write_bytes(before)
    run(tools, "read", {"path": "f.txt"})
    call = {"id": "e", "name": "edit", "arguments": {"path": "f.txt", "old": old, "new": new}}
    if isinstance(expected, str):
        result = run(tools, "edit", call["arguments"])
        assert result["status"] == "failed" and result["error"]["code"] == expected, result
        assert path.read_bytes() == before
        return
    action = asyncio.run(tools.prepare(call))
    # The approval shows the file's real change, never the model's old text.
    shown = action["summary"].split("\n", 1)[1]
    assert shown == diff("f.txt", before, expected)
    result = asyncio.run(
        tools.execute(
            action,
            {"mode": "build", "approved": True, "approval_fingerprint": action["fingerprint"]},
        )
    )
    assert result["status"] == "success", result
    assert path.read_bytes() == expected


def test_the_approval_diff_quotes_the_file_not_the_model(tmp_path):
    tools = registry(tmp_path)
    path = tools.workspace / "notes.md"
    before = f"Say {LEFT}yes{RIGHT}.  \r\nThen stop.\r\n".encode()
    path.write_bytes(before)
    run(tools, "read", {"path": "notes.md"})
    call = {
        "id": "e",
        "name": "edit",
        "arguments": {"path": "notes.md", "old": "Say 'yes'.\nThen stop.", "new": "Say 'no'."},
    }
    action = asyncio.run(tools.prepare(call))
    assert f"-Say {LEFT}yes{RIGHT}.  \r\n" in action["summary"]
    # The model's straight quotes appear only in its new line, which takes the CRLF.
    assert "-Say 'yes'" not in action["summary"] and "+Say 'no'.\r\n" in action["summary"]
    # Approved as shown, it writes exactly that change.
    asyncio.run(
        tools.execute(
            action,
            {"mode": "build", "approved": True, "approval_fingerprint": action["fingerprint"]},
        )
    )
    assert path.read_bytes() == b"Say 'no'.\r\n"


def test_a_file_changed_after_the_approval_is_still_refused(tmp_path):
    tools = registry(tmp_path)
    path = tools.workspace / "f.py"
    path.write_bytes(b"x = 1  \n")
    run(tools, "read", {"path": "f.py"})
    call = {
        "id": "e",
        "name": "edit",
        "arguments": {"path": "f.py", "old": "x = 1\n", "new": "x = 2\n"},
    }
    action = asyncio.run(tools.prepare(call))
    path.write_bytes(b"x = 1   \n")
    result = asyncio.run(
        tools.execute(
            action,
            {"mode": "build", "approved": True, "approval_fingerprint": action["fingerprint"]},
        )
    )
    assert result["error"]["code"] == "stale_read" and path.read_bytes() == b"x = 1   \n"


def test_a_refusal_shows_the_closest_lines_with_their_numbers(tmp_path):
    tools = registry(tmp_path)
    path = tools.workspace / "f.py"
    path.write_text("".join(f"def f{i}(x):\n    return x + {i}\n\n" for i in range(30)))
    run(tools, "read", {"path": "f.py"})
    result = run(tools, "edit", {"path": "f.py", "old": "def f7(x):\n  return x + 7", "new": "z"})
    assert result["error"]["code"] == "no_match"
    assert result["output"] == (
        "old did not match. The most similar text in the file, lines 22-23:\n"
        "22: def f7(x):\n"
        "23:     return x + 7"
    )
    nothing = run(tools, "edit", {"path": "f.py", "old": "an unrelated sentence", "new": "z"})
    assert nothing["output"] == "old did not match"


def test_the_message_for_two_places_names_their_lines():
    with pytest.raises(Exception) as caught:
        replace_once("x  \ny\nmid\nx\ny\n", "x \ny", "z")
    assert caught.value.code == "ambiguous_match"
    assert "from lines 1 and 4" in caught.value.message


@pytest.mark.parametrize(
    "text, old, places",
    [
        ("🙂e\u0301aaa\r\n\t🙂aa\r\n", "aa", "1:4, 1:5, 2:3"),
        ("a\r\na\r\na\r\na\r\n", "a\r\n", "1:1, 2:1, 3:1, 4:1"),
        ("aaaaaa", "aa", "1:1, 1:2, 1:3, 1:4 (more matches exist)"),
        ("a\r\nb\n", "\n", "1:3, 2:2"),
    ],
)
def test_exact_duplicates_report_character_positions_and_leave_bytes_untouched(
    tmp_path, text, old, places
):
    tools = registry(tmp_path, tolerant=False)
    path = tools.workspace / "f.txt"
    before = text.encode()
    path.write_bytes(before)
    run(tools, "read", {"path": "f.txt"})
    result = run(tools, "edit", {"path": "f.txt", "old": old, "new": "replacement"})
    assert result["error"]["code"] == "ambiguous_match"
    assert result["output"] == (
        "old must match exactly once, including overlapping matches. "
        f"Exact matches start at line:column {places}. "
        "Read surrounding lines and include distinguishing text in old."
    )
    assert path.read_bytes() == before


def test_the_setting_turns_the_tolerance_and_the_hint_off(tmp_path):
    tools = registry(tmp_path, tolerant=False)
    path = tools.workspace / "f.txt"
    path.write_bytes(b"a = 1  \r\nb = 2\r\n")
    run(tools, "read", {"path": "f.txt"})
    result = run(tools, "edit", {"path": "f.txt", "old": "a = 1\nb = 2", "new": "c"})
    assert result["error"]["code"] == "no_match" and result["output"] == "old did not match"
    assert path.read_bytes() == b"a = 1  \r\nb = 2\r\n"
    assert run(tools, "edit", {"path": "f.txt", "old": "b = 2", "new": "b = 3"})["status"] == (
        "success"
    )
    assert path.read_bytes() == b"a = 1  \r\nb = 3\r\n"


def test_the_setting_is_read_from_the_configuration(tmp_path):
    from gearfifth.config import check_user_config
    from gearfifth.protocol import GearFifthError

    path = tmp_path / "config.toml"
    assert default_config()["tolerant_edits"] == {"enabled": True}
    assert check_user_config("[tolerant_edits]\nenabled = false\n", path)["tolerant_edits"] == {
        "enabled": False
    }
    with pytest.raises(GearFifthError, match="tolerant_edits.enabled"):
        check_user_config('[tolerant_edits]\nenabled = "no"\n', path)


def test_a_large_file_is_matched_within_a_bounded_time(tmp_path):
    tools = registry(tmp_path)
    path = tools.workspace / "big.txt"
    # Just under the default 256 KiB edit limit, with trailing spaces on every line.
    lines = [f"value_{i} = '{i}'  \n" for i in range(11_000)]
    before = "".join(lines).encode()
    assert len(before) < 256 * 1024
    path.write_bytes(before)
    run(tools, "read", {"path": "big.txt"})
    started = time.monotonic()
    result = run(
        tools,
        "edit",
        {"path": "big.txt", "old": "value_10998 = '10998'\nvalue_10999 = '10999'", "new": "end"},
    )
    elapsed = time.monotonic() - started
    assert result["status"] == "success", result
    assert path.read_bytes() == "".join(lines[:-2]).encode() + b"end  \n"
    started = time.monotonic()
    missing = run(tools, "edit", {"path": "big.txt", "old": "nowhere = 'x'\nat all", "new": "z"})
    assert missing["error"]["code"] == "no_match"
    assert elapsed < 2 and time.monotonic() - started < 2


async def test_a_session_edit_from_the_model_is_approved_as_the_real_diff(tmp_path):
    home, workspace = tmp_path / "home", tmp_path / "work"
    home.mkdir()
    workspace.mkdir()
    before = f"greeting = {LEFT}hello{RIGHT}  \r\ncount = 1\r\n".encode()
    (workspace / "app.py").write_bytes(before)
    asked = []

    async def approver(request):
        asked.append(request["action"]["summary"])
        return {"decision": "approve", "scope": "once"}

    replies = [
        tool_reply("r", "read", {"path": "app.py"}),
        # The model copies the file with straight quotes, LF and no trailing spaces.
        tool_reply(
            "e",
            "edit",
            {
                "path": "app.py",
                "old": "greeting = 'hello'\ncount = 1\n",
                "new": "greeting = 'hello'\ncount = 2\n",
            },
        ),
        text_reply("Done"),
    ]
    config = default_config()
    config["mode"] = "build"
    provider = ScriptedProvider(replies)
    runtime = await open_runtime(
        config,
        workspace,
        home=home,
        factories=RuntimeFactories(provider=lambda *_args, **_kwargs: provider),
        approver=approver,
    )
    try:
        report = await runtime.send("Raise the count")
    finally:
        await runtime.close()
    after = f"greeting = {LEFT}hello{RIGHT}  \r\ncount = 2\r\n".encode()
    assert report["stop"] == "completed"
    assert (workspace / "app.py").read_bytes() == after
    assert asked == [f"Edit app.py\n{diff('app.py', before, after)}"]


@pytest.mark.parametrize(
    ("before", "old", "new", "line", "expected"),
    [
        (b"rate=1\nrate=1\n", "rate=1", "rate=2", 2, b"rate=1\nrate=2\n"),
        (
            "\ufeffλ\r\n🙂e\u0301:\u2028z\r\n🙂e\u0301:\u2028z".encode(),
            "e\u0301:\u2028z",
            "z",
            3,
            "\ufeffλ\r\n🙂e\u0301:\u2028z\r\n🙂z".encode(),
        ),
        (b"z\r\nx\r\nz\r\nx", "z\r\nx", "new", 3, b"z\r\nx\r\nnew"),
        (b"a=1\nb=1\n", "a=1", "x", 2, "no_match"),
        (b"a=1\n", "a=1", "x", 42, "no_match"),
        (b"aa\naaaa\n", "aa", "x", 2, "ambiguous_match"),
        (b"a = 1  \nx\n", "a = 1\nx", "z", 1, "no_match"),
        (b"z\nx\n", "z", "x", 0, "invalid_arguments"),
    ],
)
def test_edit_at_a_read_line_checks_exact_bytes_and_shows_the_approved_diff(
    tmp_path, before, old, new, line, expected
):
    tools = registry(tmp_path)
    path = tools.workspace / "target"
    path.write_bytes(before)
    run(tools, "read", {"path": "target", "start_line": max(line, 1), "max_lines": 1})
    args = {"path": "target", "old": old, "new": new, "at_line": line}
    if isinstance(expected, str):
        assert run(tools, "edit", args)["error"]["code"] == expected
        assert path.read_bytes() == before
        return
    action = asyncio.run(tools.prepare({"id": "e", "name": "edit", "arguments": args}))
    assert action["summary"].split("\n", 1)[1] == diff("target", before, expected)
    result = asyncio.run(
        tools.execute(
            action,
            {"mode": "build", "approved": True, "approval_fingerprint": action["fingerprint"]},
        )
    )
    assert result["status"] == "success" and path.read_bytes() == expected


def test_located_edits_require_the_read_and_approval_bytes_to_stay_current(tmp_path):
    tools = registry(tmp_path)
    path = tools.workspace / "target"
    before = b"a=1\na=1\n"
    path.write_bytes(before)
    args = {"path": "target", "at_line": 2, "old": "1", "new": "2"}
    assert run(tools, "edit", args)["error"]["code"] == "stale_read"
    run(tools, "read", {"path": "target"})
    changed = b"prefix\n" + before
    path.write_bytes(changed)
    assert run(tools, "edit", args)["error"]["code"] == "stale_read"
    run(tools, "read", {"path": "target"})
    action = asyncio.run(tools.prepare({"id": "e", "name": "edit", "arguments": args}))
    path.write_bytes(before)
    result = asyncio.run(
        tools.execute(
            action,
            {"mode": "build", "approved": True, "approval_fingerprint": action["fingerprint"]},
        )
    )
    assert result["error"]["code"] == "stale_read" and path.read_bytes() == before


def test_located_edit_refuses_non_utf8_bytes(tmp_path):
    tools = registry(tmp_path)
    path = tools.workspace / "target"
    before = b"a\n\xff\na\n"
    path.write_bytes(before)
    assert run(tools, "read", {"path": "target"})["status"] == "failed"
    result = run(tools, "edit", {"path": "target", "at_line": 3, "old": "a", "new": "x"})
    assert result["status"] == "failed" and path.read_bytes() == before


@pytest.mark.parametrize("locator", [None, False, True, "2", 0, -2])
def test_explicit_invalid_edit_line_never_falls_back_to_a_global_edit(tmp_path, locator):
    tools = registry(tmp_path)
    path = tools.workspace / "target"
    before = b"mode = normal  \nend\n"
    path.write_bytes(before)
    run(tools, "read", {"path": "target"})
    # One globally exact match, and one globally tolerant match if the locator is lost.
    for old in ("normal", "mode = normal\nend"):
        result = run(tools, "edit", {"path": "target", "at_line": locator, "old": old, "new": "x"})
        assert result["status"] == "failed" and result["error"]["code"] == "invalid_arguments"
        assert path.read_bytes() == before


def test_located_edit_uses_the_same_lf_lines_as_the_visible_read(tmp_path):
    tools = registry(tmp_path)
    path = tools.workspace / "target"
    block = "head\ra\u0085b\u2028c\u2029value"
    before = (block + "\r\n" + block).encode()
    path.write_bytes(before)
    observed = run(tools, "read", {"path": "target", "start_line": 2, "max_lines": 1})
    assert "target (2 lines)\n2: " + block + "\n" == observed["output"]
    call = {"path": "target", "at_line": 2, "old": "value", "new": "next"}
    assert run(tools, "edit", call)["status"] == "success"
    assert path.read_bytes() == (block + "\r\n" + block[:-5] + "next").encode()
