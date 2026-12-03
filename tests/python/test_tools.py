import asyncio
import hashlib
import json
import os
import threading
import time

import pytest
import regex

from gearfifth import repomap
from gearfifth.policy import PolicyState
from gearfifth.protocol import GearFifthError
from gearfifth.tools import ToolRegistry, compact_repeated_lines


@pytest.fixture
def registry(tmp_path):
    workspace = tmp_path / "work"
    workspace.mkdir()
    return ToolRegistry(workspace, {"home": str(tmp_path), "mode": "build"})


def call(registry, name, arguments=None, context=None):
    return asyncio.run(
        registry.execute(
            {"id": "test", "name": name, "arguments": arguments or {}},
            context or {"mode": "build", "approved": True},
        )
    )


def test_what_the_sandbox_refused_is_kept_apart_for_the_person(registry):
    """The lines that say what the sandbox refused a failed command reach the model with
    its output, and, apart from that output, the person: a command cannot print them."""
    note = "[Sandbox: commands here cannot open ~/a.]\n[Sandbox: Git cannot run here. ]"

    class Explaining:
        def prepare(self, command):
            return command

        def wrap(self, command, cancel=None):
            return command

        def close(self):
            pass

        def explain(self, outcome, command, context=None):
            # As refusal_note does: on failure, or for a network error a pipe hid.
            return note if outcome["exit_code"] or "network" in outcome["stdout"] else ""

    registry.executor.sandbox = Explaining()
    printed = "echo '[Sandbox: printed by the command]'; exit 1"
    result = call(registry, "shell", {"command": printed})
    assert result["output"].endswith(note + "\nexit 1")
    assert (
        result["sandbox_note"]
        == "Sandbox: commands here cannot open ~/a.\nSandbox: Git cannot run here."
    )
    assert "sandbox_note" not in call(registry, "shell", {"command": "true"})
    piped = call(registry, "shell", {"command": "echo 'npm error network' | tail -1"})
    assert piped["status"] == "success" and piped["sandbox_note"].startswith("Sandbox: ")


def test_read_required_stale_after_approval_and_exact_edit(registry):
    path = registry.workspace / "x.py"
    path.write_text("abcabc")
    assert (
        call(registry, "edit", {"path": "x.py", "old": "a", "new": "b"})["error"]["code"]
        == "stale_read"
    )
    read = call(registry, "read", {"path": "x.py"})
    assert read["observed"][0]["sha256"] == hashlib.sha256(b"abcabc").hexdigest()
    assert (
        call(registry, "edit", {"path": "x.py", "old": "abc", "new": "b"})["error"]["code"]
        == "ambiguous_match"
    )
    action = asyncio.run(
        registry.prepare(
            {"id": "e", "name": "edit", "arguments": {"path": "x.py", "old": "abcabc", "new": "ok"}}
        )
    )
    path.write_text("changed")
    result = asyncio.run(
        registry.execute(
            action,
            {"mode": "build", "approved": True, "approval_fingerprint": action["fingerprint"]},
        )
    )
    assert result["error"]["code"] == "stale_read"
    assert path.read_text() == "changed"
    call(registry, "read", {"path": "x.py"})
    assert (
        call(registry, "edit", {"path": "x.py", "old": "changed", "new": "new"})["status"]
        == "success"
    )


def test_ambiguous_overlapping_unicode_and_permission_preservation(registry):
    path = registry.workspace / "x.py"
    path.write_text("λλλ")
    path.chmod(0o755)
    call(registry, "read", {"path": "x.py"})
    assert (
        call(registry, "edit", {"path": "x.py", "old": "λλ", "new": "z"})["error"]["code"]
        == "ambiguous_match"
    )
    assert call(registry, "write", {"path": "x.py", "content": "🙂"})["status"] == "success"
    assert path.stat().st_mode & 0o777 == 0o755


def test_protected_traversal_and_symlink_paths_are_denied(registry, tmp_path):
    external = tmp_path / "outside"
    external.write_text("outside")
    (registry.workspace / "alias").symlink_to(external)
    for target in (
        "alias",
        "../outside",
        ".env",
        ".git/config",
        ".ssh/id_rsa",
        ".config/gh/config.yml",
    ):
        result = call(registry, "write", {"path": target, "content": "bad"})
        assert result["status"] == "failed", target
    assert external.read_text() == "outside"
    assert (
        call(registry, "write", {"path": ".env.example", "content": "example"})["status"]
        == "success"
    )


def test_shell_histories_and_credential_stores_are_refused_like_ssh_keys(tmp_path, monkeypatch):
    protected = (
        ".zsh_history",
        ".bash_history",
        ".python_history",
        ".node_repl_history",
        ".psql_history",
        ".zsh_sessions/A1B2.history",
        ".local/share/fish/fish_history",
        ".config/gcloud/credentials.db",
        ".config/hub",
        ".config/git/credentials",
        ".config/github-copilot/hosts.json",
        "Library/Keychains/login.keychain-db",
        "service/credentials.json",
        "service/Credentials.JSON",
        ".pgpass",
        ".azure/msal_token_cache.json",
        ".vault-token",
        ".terraform.d/credentials.tfrc.json",
        ".config/rclone/rclone.conf",
        ".s3cfg",
        ".boto",
        ".my.cnf",
        ".local/share/keyrings/login.keyring",
    )
    ordinary = (
        "src/order_history.py",
        "history/notes.md",
        ".config/app/settings.toml",
        ".config/git/config",
        "Library/Notes.txt",
        "docs/credentials.md",
        ".terraform.d/plugins/notes.txt",
        "MyApp/Library/Keychains/KeychainStore.swift",
    )
    home = tmp_path / "home"
    # Library/Keychains is protected only as the user's own ~/Library/Keychains.
    monkeypatch.setenv("HOME", str(home))
    for name in protected + ordinary:
        (home / name).parent.mkdir(parents=True, exist_ok=True)
        (home / name).write_text("private value\n")
    registry = ToolRegistry(home, {"home": str(tmp_path), "mode": "plan"})
    for name in protected:
        result = call(registry, "read", {"path": name}, {"mode": "plan", "approved": True})
        assert result["error"]["code"] == "policy_denied", name
    for name in ordinary:
        result = call(registry, "read", {"path": name}, {"mode": "plan", "approved": True})
        assert result["status"] == "success", name
    found = call(registry, "grep", {"path": ".", "pattern": "private value"})["output"]
    assert all(name in found for name in ordinary)
    assert not any(name in found for name in protected)
    # A workspace inside a store does not turn its contents into ordinary files.
    inside = ToolRegistry(home / "Library", {"home": str(tmp_path), "mode": "plan"})
    result = call(inside, "read", {"path": "Keychains/login.keychain-db"})
    assert result["error"]["code"] == "policy_denied"


def case_insensitive(folder):
    probe = folder / "case-probe"
    probe.write_text("")
    try:
        return (folder / "CASE-PROBE").exists()
    finally:
        probe.unlink()


@pytest.mark.parametrize("layer", ["names", "stored names"])
def test_equivalent_spellings_of_protected_names_are_refused(tmp_path, monkeypatch, layer):
    # The default macOS volume opens ".ssh" spelled with U+017F (long s) for each "s";
    # str.lower() keeps the long s.
    home = tmp_path / "home"
    names = (".ssh/config", ".aws/credentials", "app/credentials.json", "Library/Keychains/x")
    for name in names:
        (home / name).parent.mkdir(parents=True, exist_ok=True)
        (home / name).write_text("private value\n")
    (home / ".ssh/large").write_text("private value\n" * 64)
    (home / "README.md").write_text("ordinary\n")
    (home / "MyApp/Library/Keychains").mkdir(parents=True)
    (home / "MyApp/Library/Keychains/KeychainStore.swift").write_text("ordinary\n")
    if not case_insensitive(home):
        pytest.skip("needs a case-insensitive volume")
    monkeypatch.setenv("HOME", str(home))
    if layer == "stored names":
        # Without folding, only the check of the names stored on disk can refuse them.
        monkeypatch.setattr("gearfifth.policy.fold", str.lower, raising=False)
    registry = ToolRegistry(
        home, {"home": str(tmp_path), "mode": "plan", "limits": {"file_read_max_bytes": 64}}
    )
    plan = {"mode": "plan", "approved": False}
    for name in (*names, ".ssh/large"):
        alias = name.replace("s", chr(0x17F))
        assert (home / alias).exists(), alias
        for tool, arguments in (
            ("read", {"path": alias}),
            ("grep", {"path": alias, "pattern": "private"}),
            ("glob", {"path": alias, "pattern": "*"}),
        ):
            result = call(registry, tool, arguments, plan)
            assert result["error"]["code"] == "policy_denied", (tool, alias)
    for folder in (".ssh", ".aws", "Library/Keychains"):
        alias = folder.replace("s", chr(0x17F))
        for tool, arguments in (
            ("list", {"path": alias}),
            ("grep", {"path": alias, "pattern": "private"}),
            ("map", {"path": alias}),
        ):
            result = call(registry, tool, arguments, plan)
            assert result["error"]["code"] == "policy_denied", (tool, alias)
    found = call(registry, "grep", {"path": ".", "pattern": "private"}, plan)["output"]
    assert "private" not in found
    # Ordinary files still open through another spelling the volume accepts.
    for name in ("readme.md", "MyApp/Library/Keychains/KeychainStore.swift"):
        assert call(registry, "read", {"path": name}, plan)["status"] == "success", name


def test_creation_rechecked_and_cancelled_actions_have_no_effect(registry):
    action = asyncio.run(
        registry.prepare(
            {"id": "e", "name": "write", "arguments": {"path": "new", "content": "ours"}}
        )
    )
    (registry.workspace / "new").write_text("theirs")
    result = asyncio.run(registry.execute(action, {"mode": "build", "approved": True}))
    assert result["status"] == "failed"
    assert (registry.workspace / "new").read_text() == "theirs"
    cancelled = asyncio.Event()
    cancelled.set()
    assert (
        call(
            registry,
            "write",
            {"path": "other", "content": "bad"},
            {"mode": "build", "approved": True, "cancel": cancelled},
        )["error"]["code"]
        == "cancelled"
    )
    assert not (registry.workspace / "other").exists()


@pytest.mark.parametrize("phase", ["documentation", "_word_matches", "pagerank", "_render"])
def test_map_cancels_after_cpu_phase_has_started(registry, monkeypatch, phase):
    for file in range(8):
        (registry.workspace / f"events{file}.rs").write_text(
            "".join(f"pub fn handle_event_{file}_{number}() {{}}\n" for number in range(160))
        )

    async def run():
        loop = asyncio.get_running_loop()
        entered, cancelled = asyncio.Event(), asyncio.Event()
        release = threading.Event()
        original = getattr(repomap, phase)
        finished = False

        def gated(*args, **kwargs):
            nonlocal finished
            check_cancel = kwargs["check_cancel"]
            checkpoints = 0

            def checkpoint():
                nonlocal checkpoints
                checkpoints += 1
                if checkpoints == 2:
                    loop.call_soon_threadsafe(entered.set)
                    if not release.wait(5):
                        raise AssertionError("Map cancellation test was not released")
                check_cancel()

            result = original(*args, **{**kwargs, "check_cancel": checkpoint})
            finished = True
            return result

        monkeypatch.setattr(repomap, phase, gated)
        task = asyncio.create_task(
            registry.execute(
                {
                    "id": "map-cancel",
                    "name": "map",
                    "arguments": {"focus": "where are events handled"},
                },
                {"mode": "plan", "cancel": cancelled},
            )
        )
        try:
            await asyncio.wait_for(entered.wait(), 5)
            cancelled.set()
        finally:
            release.set()
        result = await asyncio.wait_for(task, 5)
        assert result["status"] == "failed"
        assert result["error"]["code"] == "cancelled"
        assert not finished, "The interrupted CPU phase should not finish its remaining work"
        assert not result.get("observed")

    asyncio.run(run())


def test_mode_policy_defense_and_fingerprint(registry):
    assert (
        call(
            registry, "write", {"path": "new", "content": "bad"}, {"mode": "plan", "approved": True}
        )["error"]["code"]
        == "mode_forbidden"
    )
    assert (
        call(
            registry,
            "write",
            {"path": "new", "content": "bad"},
            {"mode": "build", "approved": False},
        )["error"]["code"]
        == "approval_rejected"
    )
    action = asyncio.run(
        registry.prepare({"id": "e", "name": "write", "arguments": {"path": "new", "content": "a"}})
    )
    action["call"]["arguments"]["content"] = "b"
    assert (
        asyncio.run(registry.execute(action, {"mode": "build", "approved": True}))["error"]["code"]
        == "invalid_arguments"
    )
    assert all(spec["effects"] == ["read"] for spec in registry.definitions("plan"))
    assert not any("background" in spec["effects"] for spec in registry.definitions("tdd"))


def test_exact_session_approvals_revoke_and_cannot_replay(registry):
    policy = PolicyState(registry.workspace, "build", "remember")
    action = asyncio.run(
        registry.prepare({"id": "e", "name": "write", "arguments": {"path": "new", "content": "a"}})
    )
    spec = registry.spec("write")
    request = policy.evaluate(action, spec)["request"]
    with pytest.raises(GearFifthError):
        policy.resolve(request["id"], action, {"response": "approve", "scope": "session"}, "model")
    policy.resolve(request["id"], action, {"response": "approve", "scope": "session"})
    assert policy.evaluate(action, spec)["decision"] == "allow"
    with pytest.raises(GearFifthError):
        policy.resolve(request["id"], action, {"response": "approve", "scope": "session"})
    policy.set_mode("plan")
    assert policy.evaluate(action, spec)["decision"] == "deny"


def test_auto_runs_on_this_computer_and_the_sandbox_needs_scoped_files(registry):
    from gearfifth.policy import approval_mode

    host = PolicyState(registry.workspace, "build", "auto", {"kind": "host"})
    assert approval_mode(host.approval, host.enforcement) == "auto"
    sandbox = {"kind": "os", "backend": "seatbelt", "fs": "workspace_write", "network": True}
    sandboxed = PolicyState(registry.workspace, "build", "auto", sandbox)
    assert approval_mode(sandboxed.approval, sandboxed.enforcement) == "sandbox"
    with pytest.raises(GearFifthError):
        PolicyState(registry.workspace, "build", "auto", {**sandbox, "fs": "full"})


def test_advertised_read_page_size_follows_the_workspace_limit(registry):
    def fields():
        read = next(tool for tool in registry.definitions("plan") if tool["name"] == "read")
        return read["input_schema"]["properties"]

    registry.limits["file_read_max_lines"] = 3
    first = fields()
    assert first["max_lines"] == {"type": "integer", "minimum": 1, "maximum": 3}
    assert first["start_line"] == {"type": "integer", "minimum": 1}
    first["max_lines"]["maximum"] = 99
    assert fields()["max_lines"]["maximum"] == 3

    registry.limits["file_read_max_lines"] = 2
    assert fields()["max_lines"]["maximum"] == 2
    (registry.workspace / "notes.txt").write_text("a\nb\nc\nd\ne\n")
    page = call(registry, "read", {"path": "notes.txt", "start_line": 3})
    assert "3: c\n4: d\n" in page["output"] and "5: e" not in page["output"]
    assert "continue at start_line=5" in page["output"]


def test_read_ranges_are_consecutive_and_bounded(registry):
    path = registry.workspace / "large"
    path.write_text("".join(f"line {index}\n" for index in range(1000)))
    result = call(registry, "read", {"path": "large", "start_line": 997, "max_lines": 2})
    assert "997: line 996" in result["output"]
    assert "continue at start_line=999" in result["output"]
    assert result["truncated"]
    result = call(registry, "read", {"path": "large", "start_line": 2000})
    assert "beyond end" in result["output"]


def test_search_ignore_precedence_and_no_fifo_block(registry):
    root = registry.workspace
    (root / ".gitignore").write_text("*.log\n")
    (root / ".ignore").write_text("!keep.log\n")
    (root / "keep.log").write_text("special\n")
    (root / "drop.log").write_text("special\n")
    (root / "x.py").write_text("special\n")
    os.mkfifo(root / "pipe")
    result = call(registry, "grep", {"pattern": "special"})
    assert "keep.log" in result["output"] and "x.py" in result["output"]
    assert "drop.log" not in result["output"] and "pipe:" not in result["output"]
    (root / ".ignore").unlink()
    os.mkfifo(root / ".ignore")
    start = time.monotonic()
    assert call(registry, "list")["status"] == "failed"
    assert time.monotonic() - start < 1


def test_regex_timeout_and_unknown_arguments(registry):
    (registry.workspace / "bad.txt").write_text("a" * 50_000 + "!")
    start = time.monotonic()
    assert call(registry, "grep", {"pattern": "(a+)+$", "literal": False})["status"] == "failed"
    assert time.monotonic() - start < 1
    assert (
        call(registry, "read", {"path": "bad.txt", "unknown": 1})["error"]["code"]
        == "invalid_arguments"
    )


@pytest.mark.parametrize("pattern", ["", ".*", "a+b", "λ🙂", "[x]", "\\word", "CASE", "missing"])
def test_literal_search_matches_escaped_regex_with_limits_and_ignores(registry, pattern):
    (registry.workspace / ".gitignore").write_text("ignored.txt\n")
    text = "a+b .* [x] \\word λ🙂 CASE\ncase\n\n" * 8
    (registry.workspace / "text.txt").write_text(text)
    (registry.workspace / "ignored.txt").write_text(text)
    literal = call(registry, "grep", {"pattern": pattern, "max_results": 5})
    escaped = call(
        registry,
        "grep",
        {"pattern": regex.escape(pattern), "literal": False, "max_results": 5},
    )
    assert literal == escaped
    assert "ignored.txt:" not in literal["output"]


def test_literal_search_cancels_after_reading_a_large_file(registry, monkeypatch):
    from gearfifth.tools import filesystem

    (registry.workspace / "large.txt").write_text("line without a match\n" * 10_000)
    cancel = asyncio.Event()
    original = filesystem.read

    def read_then_cancel(path, maximum):
        data = original(path, maximum)
        if path.name == "large.txt":
            cancel.set()
        return data

    monkeypatch.setattr(filesystem, "read", read_then_cancel)
    result = call(
        registry,
        "grep",
        {"path": "large.txt", "pattern": "missing"},
        {"mode": "plan", "cancel": cancel},
    )
    assert result["status"] == "failed"
    assert result["error"]["code"] == "cancelled"


def test_checkpoint_restore_and_restored_read_observations(registry):
    path = registry.workspace / "x"
    path.write_text("before")
    read = call(registry, "read", {"path": "x"})
    before = registry.checkpoint_read(path)
    written = call(registry, "edit", {"path": "x", "old": "before", "new": "after"})
    registry.checkpoint_restore(path, before, written["observed"][0]["sha256"])
    assert path.read_text() == "before"
    fresh = ToolRegistry(registry.workspace, registry.config)
    fresh.restore([{"type": "tool_completed", "result": read}])
    assert (
        call(fresh, "edit", {"path": "x", "old": "before", "new": "again"})["status"] == "success"
    )


def test_line_compression_is_reversible_and_reserved_markers_block_it():
    source = "λ🙂\u2028 value\r\n" * 80 + "error 9\nexit 7"
    encoded = compact_repeated_lines(source)
    assert encoded is not None
    lines = iter(encoded.split("\n"))
    assert next(lines) == "[gearfifth: identical consecutive lines are counted]"
    expanded = []
    for line in lines:
        if line == "[gearfifth: exact line run; count includes every occurrence]":
            value = json.loads(next(lines))
            expanded.append(value["line"] * value["count"])
        else:
            expanded.append(line + "\n")
    assert "".join(expanded).removesuffix("\n") == source
    assert compact_repeated_lines(source + "[gearfifth: marker]") is None


def test_the_tool_list_does_not_change_when_the_first_log_or_job_appears(registry):
    # A request's tools come first in its cached prefix: a tool that appeared with the
    # first command log would make the next request rewrite the whole conversation.
    before = [spec["name"] for spec in registry.definitions("build")]
    assert {"output", "jobs", "job_stop"} <= set(before)
    missing = call(registry, "output", {"id": "cmd-000000000000"})
    assert missing["status"] == "failed" and "unavailable" in missing["output"]
    listed = call(registry, "jobs")
    assert listed["status"] == "success" and json.loads(listed["output"])["total"] == 0
    assert call(registry, "shell", {"command": "echo hi"})["status"] == "success"
    assert [spec["name"] for spec in registry.definitions("build")] == before


def test_helper_reads_do_not_authorize_parent_edits(registry):
    (registry.workspace / "code.py").write_text("old")
    child = registry.fork_read_only()
    assert {spec["name"] for spec in child.definitions("plan")} == {
        "read",
        "list",
        "glob",
        "grep",
        "map",
    }
    assert call(child, "read", {"path": "code.py"}, {"mode": "plan"})["status"] == "success"
    assert (
        call(registry, "edit", {"path": "code.py", "old": "old", "new": "new"})["error"]["code"]
        == "stale_read"
    )


def test_new_file_respects_umask_and_partial_reads_include_declaration(registry):
    old = os.umask(0o077)
    try:
        result = call(
            registry,
            "write",
            {"path": "private.py", "content": "def calculate():\n    return 42\n"},
        )
    finally:
        os.umask(old)
    assert result["status"] == "success"
    assert (registry.workspace / "private.py").stat().st_mode & 0o777 == 0o600
    result = call(registry, "read", {"path": "private.py", "start_line": 2, "max_lines": 1})
    assert "earlier declaration; heuristic context" in result["output"]
    assert "1: def calculate():" in result["output"] and "2:     return 42" in result["output"]


def test_command_approval_captures_environment_and_backend(registry, monkeypatch):
    action = asyncio.run(
        registry.prepare(
            {"id": "command", "name": "shell", "arguments": {"command": "touch should-not-run"}}
        )
    )
    monkeypatch.setenv("PATH", "/different/path")
    result = asyncio.run(
        registry.execute(
            action,
            {"mode": "build", "approved": True, "approval_fingerprint": action["fingerprint"]},
        )
    )
    assert result["error"]["code"] == "stale_read"
    assert not (registry.workspace / "should-not-run").exists()


def large_log(registry, lines=40_000):
    """About 1 MiB of numbered text, four times the default whole-file limit."""
    path = registry.workspace / "big.log"
    path.write_text("".join(f"entry {number:06d} {'x' * 12}\r\n" for number in range(1, lines + 1)))
    assert path.stat().st_size > 4 * registry.limits["file_read_max_bytes"]
    return path


def test_read_returns_a_bounded_range_of_a_file_over_the_limit(registry):
    large_log(registry)
    result = call(registry, "read", {"path": "big.log", "start_line": 30_000, "max_lines": 3})
    assert result["status"] == "success" and result["truncated"]
    assert result["output"] == (
        "big.log (over the 262144-byte whole-file limit; reading a line range)\n"
        "30000: entry 030000 xxxxxxxxxxxx\n"
        "30001: entry 030001 xxxxxxxxxxxx\n"
        "30002: entry 030002 xxxxxxxxxxxx\n"
        "[continue at start_line=30003]"
    )
    # A partial read is not an observation of the file, and editing stays refused.
    assert not result.get("observed")
    end = call(registry, "read", {"path": "big.log", "start_line": 39_999})
    assert end["output"].endswith("40000: entry 040000 xxxxxxxxxxxx\n") and not end["truncated"]
    beyond = call(registry, "read", {"path": "big.log", "start_line": 50_000})
    assert beyond["output"].endswith("[start_line is beyond end of file; 40000 lines total]")
    edit = call(registry, "edit", {"path": "big.log", "old": "entry 000001", "new": "changed"})
    assert edit["status"] == "failed"
    assert edit["output"].startswith("big.log (1.0 MiB) is too large for Gear Fifth to edit\n")


# What a write or an edit of an existing file over the whole-file limit is told:
# the first line is the person's, the rest is what the model can do instead.
TOO_LARGE_TO_REPLACE = (
    "index.html already exists (567 KiB) and is too large for Gear Fifth to replace\n"
    "Nothing was changed. write and edit cannot change a file larger than 256 KiB, so "
    "this call would fail the same way again: do not repeat it. If the task is to create "
    "something new, write it under another file name. If replacing the existing "
    "index.html may really be what the user wants, ask them first."
)
TOO_LARGE_TO_EDIT = (
    "index.html (567 KiB) is too large for Gear Fifth to edit\n"
    "Nothing was changed. write and edit cannot change a file larger than 256 KiB, so "
    "this call would fail the same way again: do not repeat it. read can still show the "
    "file as a line range. If the change can go into a new file, write it under another "
    "file name; otherwise ask the user how they want index.html changed."
)


def old_page(registry, size=580_753):
    """An index.html over the whole-file limit, left in the folder from earlier work."""
    path = registry.workspace / "index.html"
    path.write_bytes(b"<p>old</p>\n" * (size // 11) + b"x" * (size % 11))
    assert path.stat().st_size == size > registry.limits["file_read_max_bytes"]
    return path


def test_a_write_over_a_large_existing_file_says_it_exists_and_what_to_do(registry):
    path = old_page(registry)
    before = path.read_bytes()
    page = {"path": "index.html", "content": "<p>red ball</p>\n"}
    with pytest.raises(GearFifthError) as refused:
        asyncio.run(registry.prepare({"id": "w", "name": "write", "arguments": page}))
    assert refused.value.code == "invalid_arguments"
    assert refused.value.message == TOO_LARGE_TO_REPLACE
    # An identical second call is told the same, and nothing changes either time.
    again = call(registry, "write", page)
    assert again["status"] == "failed" and again["output"] == TOO_LARGE_TO_REPLACE
    assert path.read_bytes() == before


def test_an_edit_of_a_large_existing_file_says_it_is_too_large_to_edit(registry):
    path = old_page(registry)
    before = path.read_bytes()
    edit = call(registry, "edit", {"path": "index.html", "old": "<p>old</p>", "new": "<p>new</p>"})
    assert edit["status"] == "failed" and edit["error"]["code"] == "invalid_arguments"
    assert edit["output"] == TOO_LARGE_TO_EDIT
    assert path.read_bytes() == before


def test_new_content_over_the_limit_names_its_size_and_the_way_out(registry):
    written = call(registry, "write", {"path": "big.txt", "content": "x" * (300 * 1024)})
    assert written["status"] == "failed" and written["output"] == (
        "The new content for big.txt (300 KiB) is more than the 256 KiB Gear Fifth "
        "writes to one file\n"
        "Nothing was changed, and this call would fail the same way again: do not repeat "
        "it. Split the content into files of at most 256 KiB each."
    )
    assert not (registry.workspace / "big.txt").exists()
    path = registry.workspace / "notes.txt"
    path.write_text("start\n" + "a" * (200 * 1024))
    call(registry, "read", {"path": "notes.txt", "max_lines": 1})
    edit = call(registry, "edit", {"path": "notes.txt", "old": "start", "new": "b" * (100 * 1024)})
    assert edit["status"] == "failed" and edit["output"] == (
        "After this edit notes.txt would be 300 KiB, more than the 256 KiB Gear Fifth "
        "writes to one file\n"
        "Nothing was changed, and this call would fail the same way again: do not repeat "
        "it. Keep the file within 256 KiB, for example by putting the new part in another "
        "file."
    )
    assert path.read_text() == "start\n" + "a" * (200 * 1024)


def test_a_file_exactly_at_the_limit_is_replaced_and_a_new_file_created_as_before(registry):
    limit = registry.limits["file_read_max_bytes"]
    path = registry.workspace / "index.html"
    path.write_bytes(b"x" * limit)
    assert call(registry, "read", {"path": "index.html", "max_lines": 1})["observed"]
    page = {"path": "index.html", "content": "<p>red ball</p>\n"}
    action = asyncio.run(registry.prepare({"id": "w", "name": "write", "arguments": page}))
    assert action["summary"].startswith("Write index.html\n--- index.html\n+++ index.html\n")
    assert action["targets"][0]["access"] == "modify"
    # The file's content is saved for undo before it is replaced.
    assert registry.checkpoint_read("index.html") == b"x" * limit
    replaced = call(registry, "write", page)
    assert replaced["status"] == "success" and replaced["output"] == "Updated index.html"
    assert path.read_text() == "<p>red ball</p>\n"
    created = call(registry, "write", {"path": "ball.html", "content": "y" * limit})
    assert created["status"] == "success" and created["output"] == "Updated ball.html"
    assert (registry.workspace / "ball.html").read_text() == "y" * limit


def test_small_file_reads_keep_their_whole_file_output(registry):
    (registry.workspace / "small.txt").write_text("one\ntwo\n")
    result = call(registry, "read", {"path": "small.txt"})
    assert result["output"] == "small.txt (2 lines)\n1: one\n2: two\n"
    assert result["observed"][0]["sha256"] == hashlib.sha256(b"one\ntwo\n").hexdigest()


def test_grep_searches_files_over_the_limit(registry):
    large_log(registry)
    (registry.workspace / "small.txt").write_text("entry 039999 small copy\n")
    result = call(registry, "grep", {"pattern": "entry 039999"})
    assert result["output"] == (
        "big.log:39999:entry 039999 xxxxxxxxxxxx\nsmall.txt:1:entry 039999 small copy"
    )
    found = call(registry, "grep", {"pattern": r"entry 0400\d\d", "literal": False})
    assert found["output"] == "big.log:40000:entry 040000 xxxxxxxxxxxx"
    binary = registry.workspace / "image.bin"
    binary.write_bytes(b"entry 039999\n" + b"\0" * (300 * 1024))
    skipped = call(registry, "grep", {"pattern": "no such text"})
    assert "[1 unreadable, oversized, binary, or excluded entries skipped]" in skipped["output"]


def test_streamed_reads_and_searches_stop_at_their_byte_budget(registry, monkeypatch):
    from gearfifth.tools import filesystem

    large_log(registry)
    monkeypatch.setattr(filesystem, "MAX_SCAN_BYTES", 1024 * 1024)
    monkeypatch.setattr(filesystem, "MAX_LINE_BYTES", 64)
    far = call(registry, "read", {"path": "big.log", "start_line": 39_000})
    assert far["truncated"] and far["output"].endswith(
        "[stopped after the first 1 MiB; lines past that cannot be read with this tool]"
    )
    search = call(registry, "grep", {"pattern": "entry 039999"})
    assert search["output"] == "No matches\n[search limit reached; narrow the path or pattern]"
    long_lines = registry.workspace / "long.txt"
    long_lines.write_text("a" + "é" * 200 + "\n" + "second line\n" + "z" * 300_000 + "\n")
    read = call(registry, "read", {"path": "long.txt"})
    expected = ["1: a" + "é" * 31, "2: second line", "3: " + "z" * 64]
    assert read["output"].splitlines()[1:] == expected


def test_a_write_removes_the_temporary_files_that_killed_writes_left_in_its_folder(tmp_path):
    """A write killed before its rename leaves .gearfifth-write-HEX; the next one there removes it."""
    import fcntl
    import time
    import uuid

    from gearfifth.tools import filesystem as fs

    folder = tmp_path / "project"
    folder.mkdir()
    old = time.time() - 3600

    def leftover(age=old):
        path = folder / f".gearfifth-write-{uuid.uuid4().hex}"
        path.write_bytes(b"half of a write")
        os.utime(path, (age, age))
        return path

    stale, fresh, held = leftover(), leftover(time.time()), leftover()
    holder = os.open(held, os.O_RDONLY)
    fcntl.flock(holder, fcntl.LOCK_EX)  # a write that is still under way elsewhere
    other = folder / ".gearfifth-write-notes"
    other.write_text("not one of ours")
    os.utime(other, (old, old))
    linked = folder / f".gearfifth-write-{uuid.uuid4().hex}"
    linked.symlink_to(other)
    try:
        fs.write_atomic(folder / "data.txt", b"new\n", {"kind": "must_not_exist"})
        assert (folder / "data.txt").read_bytes() == b"new\n"
        assert not stale.exists()
        assert fresh.exists() and held.exists() and other.exists() and linked.is_symlink()
    finally:
        os.close(holder)
    # Released by its writer and old: the next write removes it too.
    fs.write_atomic(
        folder / "data.txt",
        b"newer\n",
        {"kind": "unchanged", "sha256": fs.sha256(b"new\n")},
    )
    assert not held.exists() and fresh.exists()
    assert sorted(path.name for path in folder.iterdir()) == sorted(
        ["data.txt", fresh.name, other.name, linked.name]
    )


def test_a_file_name_with_a_line_break_cannot_read_as_more_lines(registry):
    """list, glob and grep quote such a name, as the repository map does (B7-17)."""
    root = registry.workspace
    forged = "a.py\n99: def delete_everything():\nq.py"
    (root / forged).write_text("def real():\n    pass\n")
    (root / "plain.py").write_text("def plain():\n    pass\n")
    quoted = json.dumps(forged)
    listed = call(registry, "list", {"path": "."})["output"].splitlines()
    assert quoted in listed and "plain.py" in listed
    globbed = call(registry, "glob", {"path": ".", "pattern": "*.py"})["output"].splitlines()
    assert quoted in globbed and "plain.py" in globbed
    found = call(registry, "grep", {"path": ".", "pattern": "def "})["output"].splitlines()
    assert f"{quoted}:1:def real():" in found and "plain.py:1:def plain():" in found
    for output in (listed, globbed, found):
        assert not any(line.startswith("99: def delete_everything") for line in output)


def test_a_file_in_a_folder_that_does_not_exist_is_refused_in_words(registry):
    root = registry.workspace
    (root / "notes.txt").write_text("x")
    missing = call(registry, "write", {"path": "newdir/sub/a.py", "content": "x"})
    assert missing["status"] == "failed" and "Errno" not in missing["output"]
    assert missing["output"] == (
        "The folder newdir/sub does not exist; the file tools create files, not folders: "
        "create it with a command first"
    )
    inside_a_file = call(registry, "write", {"path": "notes.txt/a.py", "content": "x"})
    assert inside_a_file["output"] == "notes.txt is a file, not a folder"
    assert not (root / "newdir").exists()


# Messages for a call the model got wrong: each names the problem and what is valid.


def refusal(name, arguments):
    from gearfifth.tools import validate_arguments
    from gearfifth.tools.specs import BUILTINS

    with pytest.raises(GearFifthError) as error:
        validate_arguments({"name": name, "arguments": arguments}, BUILTINS[name])
    assert error.value.code == "invalid_arguments"
    return error.value.message


@pytest.mark.parametrize(
    "name,arguments,expected",
    [
        (
            "read",
            {},
            'Missing required argument "path". '
            "Arguments for read: path (required), start_line, max_lines",
        ),
        (
            "read",
            {"file": "a.txt"},
            'Unknown argument "file" and missing required argument "path". '
            "Arguments for read: path (required), start_line, max_lines",
        ),
        (
            "read",
            {"path": "a.txt", "max_line": 5},
            'Unknown argument "max_line" (did you mean "max_lines"?). '
            "Arguments for read: path (required), start_line, max_lines",
        ),
        (
            "edit",
            {"path": "a", "old_text": "x", "new_text": "y"},
            'Unknown arguments "old_text", "new_text" and missing required arguments "old", '
            '"new". Arguments for edit: path (required), old (required), new (required), at_line',
        ),
        ("read", {"path": 3}, 'Argument "path" must be a string, not an integer'),
        (
            "read",
            {"path": "a", "max_lines": "20"},
            'Argument "max_lines" must be an integer, not a string',
        ),
        (
            "grep",
            {"pattern": "x", "literal": "yes"},
            'Argument "literal" must be true or false, not a string',
        ),
        (
            "output",
            {"id": "x", "stream": "both"},
            'Argument "stream" must be one of "stdout", "stderr"',
        ),
        ("read", [], "Arguments must be one JSON object, not an array"),
        ("read", None, "Arguments must be one JSON object, not null"),
        (
            "read",
            '{"path": "a.txt" "max_lines": 5}',
            "Arguments are not valid JSON: Expecting ',' delimiter at line 1 column 18, "
            'near "{\\"path\\": \\"a.txt\\" \\"max_lines\\": 5}". Send the arguments as one JSON object',
        ),
        (
            "read",
            '{"path": "a", "max_lines": NaN}',
            "Arguments are not valid JSON: NaN is not a JSON value. Send the arguments as one JSON object",
        ),
        ("read", '"a.txt"', "Arguments must be one JSON object, not a string"),
        (
            "read",
            "[" * 70 + "]" * 70,
            "Arguments are nested too deeply. Send the arguments as one JSON object",
        ),
    ],
)
def test_a_wrong_call_is_told_the_exact_problem_and_what_is_valid(name, arguments, expected):
    message = refusal(name, arguments)
    assert message == expected
    # Short enough to cost little: these appear only after a mistake.
    assert len(message) < 300


def test_argument_messages_stay_bounded_for_long_or_many_names():
    message = refusal("read", {"x" * 5000: 1, **{f"extra{i}": i for i in range(30)}, "path": "a"})
    assert len(message) < 600 and "…" in message
    from gearfifth.tools import unknown_tool_message

    message = unknown_tool_message("y" * 5000, [f"tool{i}" for i in range(100)])
    assert message.startswith('Unknown tool "' + "y" * 64 + '…". Available tools: tool0, tool1')
    assert message.endswith("and 60 more") and len(message) < 700
    assert unknown_tool_message("shel", ["read", "shell"]) == (
        'Unknown tool "shel" (did you mean "shell"?). Available tools: read, shell'
    )
    assert unknown_tool_message("bash", []) == 'Unknown tool "bash". No tools are available'


def test_a_json_error_names_its_line_and_column():
    message = refusal("read", '{"path": "a.txt",\n "max_lines" 5}')
    assert message == (
        "Arguments are not valid JSON: Expecting ':' delimiter at line 2 column 14, "
        'near ".txt\\",\\n \\"max_lines\\" 5}". Send the arguments as one JSON object'
    )
    # Python versions word a trailing comma differently and place it a column apart.
    message = refusal("read", '{"path": "a.txt",\n "max_lines": 5,}')
    assert message.startswith("Arguments are not valid JSON: ") and " at line 2 column " in message
    assert message.endswith(". Send the arguments as one JSON object")


def _prepared(registry, name, arguments):
    return asyncio.run(registry.prepare({"id": "p", "name": name, "arguments": arguments}))


def _run_prepared(registry, action):
    context = {"mode": "build", "approved": True, "approval_fingerprint": action["fingerprint"]}
    return asyncio.run(registry.execute(action, context))


def test_a_file_change_refused_says_what_happened_not_which_limit(registry):
    path = registry.workspace / "notes.md"
    path.write_text("kept\n")
    # Never read: the file exists, so a model that meant a new file can choose another name.
    written = call(registry, "write", {"path": "notes.md", "content": "new\n"})
    assert written["error"]["code"] == "stale_read"
    assert written["error"]["message"] == (
        "notes.md already exists, and it has not been read in this session. Read it first if "
        "you mean to change it; to create a new file, write it under another file name."
    )
    edited = call(registry, "edit", {"path": "notes.md", "old": "kept", "new": "x"})
    assert edited["error"]["message"] == (
        "notes.md has not been read in this session; read it before you edit it."
    )
    call(registry, "read", {"path": "notes.md"})
    path.write_text("changed elsewhere\n")
    changed = call(registry, "edit", {"path": "notes.md", "old": "changed", "new": "x"})
    assert changed["error"]["message"] == (
        "notes.md has changed since it was last read; read it again before you change it."
    )
    # Changed, or created, between the question and the answer: the call is checked
    # again before it runs.
    call(registry, "read", {"path": "notes.md"})
    action = _prepared(registry, "edit", {"path": "notes.md", "old": "changed", "new": "x"})
    path.write_text("changed again\n")
    assert _run_prepared(registry, action)["error"]["message"] == changed["error"]["message"]
    assert path.read_text() == "changed again\n"
    action = _prepared(registry, "write", {"path": "fresh.md", "content": "mine\n"})
    (registry.workspace / "fresh.md").write_text("theirs\n")
    assert _run_prepared(registry, action)["error"]["message"].startswith(
        "fresh.md already exists, and it has not been read in this session."
    )


@pytest.mark.parametrize("change", ["changed", "created"])
def test_a_file_changed_in_the_moment_before_the_write_is_said_in_words(
    registry, monkeypatch, change
):
    from gearfifth.tools import filesystem as fs

    path = registry.workspace / "notes.md"
    if change == "changed":
        path.write_text("kept\n")
        call(registry, "read", {"path": "notes.md"})
    action = _prepared(registry, "write", {"path": "notes.md", "content": "mine\n"})
    real = fs._check_at

    def meanwhile(fd, name, condition, limit):
        path.write_text("theirs\n")
        return real(fd, name, condition, limit)

    monkeypatch.setattr(fs, "_check_at", meanwhile)
    assert _run_prepared(registry, action)["error"]["message"] == (
        f"notes.md {'was created' if change == 'created' else 'changed'} after this change was proposed, so nothing was changed; read it "
        + ("again " if change == "changed" else "")
        + "before you change it."
    )
    assert path.read_text() == "theirs\n"


@pytest.mark.parametrize("step", ["undo copy", "last check"])
def test_a_file_that_grew_past_the_limit_after_the_question_is_said_in_words(
    registry, monkeypatch, step
):
    from gearfifth.tools import filesystem as fs

    path = registry.workspace / "data.txt"
    path.write_text("small\n")
    call(registry, "read", {"path": "data.txt"})
    action = _prepared(registry, "write", {"path": "data.txt", "content": "new\n"})
    grown = "x" * (300 * 1024)
    if step == "undo copy":
        # The file grew after the question: saving its content for undo meets it first.
        path.write_text(grown)
        with pytest.raises(GearFifthError) as raised:
            registry.checkpoint_read(path)
        error = raised.value
    else:
        # It grew in the moment between the undo copy and the write.
        real = fs._check_at

        def grows(fd, name, condition, limit):
            path.write_text(grown)
            return real(fd, name, condition, limit)

        monkeypatch.setattr(fs, "_check_at", grows)
        error = GearFifthError(
            **{
                key: value
                for key, value in _run_prepared(registry, action)["error"].items()
                if key in {"code", "message"}
            }
        )
    assert "read limit" not in error.message
    assert error.message.startswith(
        "data.txt grew to 300 KiB after this change was proposed, more than the 256 KiB "
        "Gear Fifth changes in one file\nNothing was changed."
    ), error.message
    assert path.read_text() == grown
