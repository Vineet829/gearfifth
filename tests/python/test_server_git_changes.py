"""The line protocol's ``git_changes`` method: the working tree's changes as git
reports them, read-only and bounded, with the read rules applied to every path.

Each test makes its own small repository in a temporary folder; git runs with a
temporary HOME and no configuration of the machine's user.
"""

import asyncio
import json
import subprocess

import pytest
from test_runtime_server import factories
from test_runtime_server import setup as runtime_setup

from gearfifth import git_changes
from gearfifth.protocol import GearFifthError
from gearfifth.providers.scripted import text_reply
from gearfifth.runtime import open_runtime
from gearfifth.server import JsonServer

setup = runtime_setup


@pytest.fixture(autouse=True)
def _private_git(monkeypatch, tmp_path):
    folder = tmp_path / "git-home"
    folder.mkdir()
    monkeypatch.setenv("HOME", str(folder))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(folder))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")


def git(folder, *arguments):
    subprocess.run(
        ["git", "-c", "user.email=test@example.invalid", "-c", "user.name=Test", *arguments],
        cwd=folder,
        check=True,
        capture_output=True,
        env={
            "PATH": "/usr/bin:/bin:/usr/local/bin:/opt/homebrew/bin",
            "HOME": str(folder),
            "GIT_CONFIG_NOSYSTEM": "1",
        },
    )


def repository(workspace):
    git(workspace, "init", "-q", "-b", "main")
    (workspace / "kept.txt").write_text("one\ntwo\nthree\n")
    (workspace / "gone.txt").write_text("bye\n")
    (workspace / "staged.txt").write_text("old\n")
    (workspace / "image.bin").write_bytes(b"\0\1\2")
    (workspace / ".env").write_text("TOKEN=old\n")
    git(workspace, "add", "-A", "-f")
    git(workspace, "commit", "-q", "-m", "start")
    (workspace / "kept.txt").write_text("one\nTWO\nthree\nfour\n")  # not staged
    (workspace / "gone.txt").unlink()  # deleted, not staged
    (workspace / "staged.txt").write_text("new\n")
    git(workspace, "add", "staged.txt")  # staged
    (workspace / "staged.txt").write_text("newer\n")  # and changed again
    (workspace / "added.txt").write_text("fresh\n")
    git(workspace, "add", "added.txt")  # added
    (workspace / "untracked.txt").write_text("loose\n")  # new, not tracked
    (workspace / "image.bin").write_bytes(b"\0\1\2\3")  # binary
    (workspace / ".env").write_text("TOKEN=SECRET_VALUE\n")  # protected


async def opened(setup):
    home, workspace, config = setup
    return await open_runtime(
        config, workspace, home=home, factories=factories([text_reply("done")])
    )


def row(data, path, area):
    return next(item for item in data["files"] if item["path"] == path and item["area"] == area)


async def test_lists_staged_unstaged_new_deleted_binary_and_protected(setup):
    repository(setup[1])
    runtime = await opened(setup)
    try:
        data = await runtime.git_changes()
        assert data["repository"] is True and data["branch"] == "main"
        kept = row(data, "kept.txt", "unstaged")
        assert (kept["letter"], kept["status"], kept["added"], kept["removed"]) == (
            "M",
            "modified",
            2,
            1,
        )
        assert "-two\n" in kept["diff"] and "+TWO\n" in kept["diff"] and "+four\n" in kept["diff"]
        assert kept["diff"].startswith("--- a/kept.txt\n+++ b/kept.txt\n")
        gone = row(data, "gone.txt", "unstaged")
        assert gone["letter"] == "D" and gone["removed"] == 1 and "+++ /dev/null" in gone["diff"]
        staged = row(data, "staged.txt", "staged")
        assert "-old\n" in staged["diff"] and "+new\n" in staged["diff"]
        again = row(data, "staged.txt", "unstaged")
        assert "-new\n" in again["diff"] and "+newer\n" in again["diff"]
        added = row(data, "added.txt", "staged")
        assert added["letter"] == "A" and added["added"] == 1 and "--- /dev/null" in added["diff"]
        loose = row(data, "untracked.txt", "unstaged")
        assert loose["status"] == "untracked" and loose["letter"] == "A" and loose["added"] == 1
        binary = row(data, "image.bin", "unstaged")
        assert binary["kind"] == "binary" and binary["diff"] == "" and binary["added"] is None
        secret = row(data, ".env", "unstaged")
        assert secret["kind"] == "protected" and secret["diff"] == ""
        assert "SECRET_VALUE" not in json.dumps(data) and "TOKEN=old" not in json.dumps(data)
        assert (data["staged"], data["unstaged"]) == (2, 6)
        assert data["total_files"] == 8 and data["truncated"] is False
        # Staged rows come first, as git status lists them.
        assert [item["area"] for item in data["files"]][:2] == ["staged", "staged"]
    finally:
        await runtime.close()


async def test_reading_changes_nothing_and_runs_no_filter_or_monitor(setup, tmp_path):
    workspace = setup[1]
    repository(workspace)
    ran = tmp_path / "ran"
    program = tmp_path / "program.sh"
    program.write_text(f"#!/bin/sh\ntouch {ran}\ncat\n")
    program.chmod(0o755)
    git(workspace, "config", "core.fsmonitor", str(program))
    git(workspace, "config", "filter.mark.clean", str(program))
    git(workspace, "config", "filter.mark.required", "true")
    git(workspace, "config", "diff.external", str(program))
    (workspace / ".gitattributes").write_text("*.txt filter=mark diff=mark\n")
    git(workspace, "config", "diff.mark.textconv", str(program))
    index = (workspace / ".git" / "index").read_bytes()
    runtime = await opened(setup)
    try:
        data = await runtime.git_changes()
        assert row(data, "kept.txt", "unstaged")["added"] == 2
    finally:
        await runtime.close()
    assert not ran.exists()
    assert (workspace / ".git" / "index").read_bytes() == index
    assert not (workspace / ".git" / "index.lock").exists()


async def test_outside_a_repository_there_is_no_working_tree(setup):
    (setup[1] / "plain.txt").write_text("text\n")
    runtime = await opened(setup)
    try:
        assert (await runtime.git_changes())["repository"] is False
    finally:
        await runtime.close()


async def test_a_workspace_in_a_subfolder_sees_only_its_own_files(setup):
    workspace = setup[1]
    repository(workspace)
    inner = workspace / "inner"
    inner.mkdir()
    (inner / "note.md").write_text("note\n")
    home, _, config = setup
    runtime = await open_runtime(
        config, inner, home=home, factories=factories([text_reply("done")])
    )
    try:
        data = await runtime.git_changes()
        assert [(item["path"], item["status"]) for item in data["files"]] == [
            ("note.md", "untracked")
        ]
    finally:
        await runtime.close()


async def test_bounds_large_files_many_files_combined_diff_and_one_path(setup, monkeypatch):
    workspace = setup[1]
    git(workspace, "init", "-q", "-b", "main")
    (workspace / "big.txt").write_text("x" * 70_000 + "\n")
    for number in range(30):
        (workspace / f"file{number:02}.txt").write_text("line\n" * 900)
    runtime = await opened(setup)
    try:
        data = await runtime.git_changes()
        big = row(data, "big.txt", "unstaged")
        assert big["kind"] == "large" and big["diff"] == "" and "not shown" in big["message"]
        omitted = [item for item in data["files"] if item["omitted"]]
        assert omitted and all(item["diff"] == "" and item["added"] == 900 for item in omitted)
        assert sum(len(item["diff"].encode()) for item in data["files"]) <= 64 * 1024
        alone = await runtime.git_changes(omitted[-1]["path"])
        assert [item["path"] for item in alone["files"]] == [omitted[-1]["path"]]
        assert alone["files"][0]["diff"] and not alone["files"][0]["omitted"]
        monkeypatch.setattr(git_changes, "MAX_GIT_FILES", 5)
        data = await runtime.git_changes()
        assert len(data["files"]) == 5 and data["total_files"] == 31 and data["truncated"]
    finally:
        await runtime.close()


async def test_a_slow_git_is_stopped_at_the_time_bound(setup, monkeypatch, tmp_path):
    workspace = setup[1]
    repository(workspace)
    slow = tmp_path / "bin"
    slow.mkdir()
    (slow / "git").write_text("#!/bin/sh\nsleep 30\n")
    (slow / "git").chmod(0o755)
    monkeypatch.setenv("PATH", f"{slow}:/usr/bin:/bin")
    runtime = await opened(setup)
    try:
        started = asyncio.get_running_loop().time()
        with pytest.raises(GearFifthError) as raised:
            await asyncio.to_thread(
                git_changes.read_git_changes,
                workspace,
                runtime.agent.policy,
                runtime.agent.tools.spec("read"),
                seconds=0.5,
            )
        assert raised.value.code == "git_timeout"
        assert asyncio.get_running_loop().time() - started < 5
    finally:
        await runtime.close()


async def test_a_tightened_read_rule_removes_contents_and_the_method_is_routed(setup):
    workspace = setup[1]
    repository(workspace)
    home, _, config = setup
    packets = []

    async def emit(packet):
        packets.append(packet)

    async def factory(**kwargs):
        return await open_runtime(**kwargs, factories=factories([text_reply("done")]))

    def resolver(params, *, home):
        return {"config": config, "workspace": workspace, "home": home}

    server = JsonServer(emit, home=home, factory=factory, resolver=resolver)
    await server.dispatch("open", {"workspace": str(workspace)})
    try:
        data = await server.dispatch("git_changes", {})
        assert row(data, "kept.txt", "unstaged")["diff"]
        one = await server.dispatch("git_changes", {"path": "kept.txt"})
        assert {item["path"] for item in one["files"]} == {"kept.txt"}
        with pytest.raises(GearFifthError) as raised:
            await server.dispatch("git_changes", {"path": "kept.txt", "other": 1})
        assert raised.value.code == "invalid_arguments"
        server.runtime.agent.policy.set_denied_tools({"read"})
        data = await server.dispatch("git_changes", {})
        assert all(item["diff"] == "" for item in data["files"])
        assert "TWO" not in json.dumps(data)
    finally:
        await server.close()
