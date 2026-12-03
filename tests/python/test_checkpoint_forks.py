import fcntl
import hashlib
import os
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest

from gearfifth.core.history import Conversation
from gearfifth.protocol import GearFifthError
from gearfifth.runtime_settings import recorded_policy
from gearfifth.session import (
    CheckpointBoundary,
    Session,
    delete_session,
    fork_checkpoint,
    fork_session,
    load,
    read_blob,
    read_start,
    safe_checkpoint,
    stopped_tasks,
    task_overview,
)


def start(session, workspace):
    return session.append(
        {
            "type": "session_started",
            "workspace": str(workspace),
            "mode": "build",
            "model": {},
            "limits": {},
            "instructions": [],
            "approval": "auto",
            "enforcement": {"kind": "host"},
            "gearfifth_version": "test",
        }
    )


def start_tool(session, call):
    return session.append(
        {
            "type": "tool_started",
            "call_id": call,
            "tool": "edit",
            "fingerprint": "test",
            "effects": ["write"],
            "summary": "one file",
        }
    )


def finish_tool(session, call, path, output):
    return session.append(
        {
            "type": "tool_finished",
            "result": {
                "call_id": call,
                "status": "success",
                "output": output,
                "observed": [{"path": str(path), "sha256": "a" * 64}],
            },
        }
    )


def test_completed_batch_forks_have_independent_history_and_shared_backups(tmp_path):
    folder, source = tmp_path / "sessions", tmp_path / "work"
    source.mkdir()
    branches = [tmp_path / f"branch-{i}" for i in range(3)]
    for workspace in branches:
        workspace.mkdir()
    text = "Remember " + ("worked here " * 32000)
    before = b"pre-edit contents" * 2000
    with Session(folder, "parent") as parent:
        start(parent, source)
        task = parent.append({"type": "user_message", "text": text})["seq"]
        calls = [
            {
                "type": "tool_use",
                "name": "edit",
                "id": call,
                "arguments": {"path": str(source / "tracked")},
            }
            for call in ("a", "b")
        ]
        parent.append({"type": "assistant_message", "content": calls, "stop": {"kind": "tool_use"}})
        digest = parent.put_blob(before)
        parent.append(
            {
                "type": "checkpoint_saved",
                "call_id": "a",
                "files": [{"path": str(source / "tracked"), "before": digest}],
            }
        )
        start_tool(parent, "a")
        partial = finish_tool(parent, "a", source / "tracked", "first result")["seq"]
        assert not safe_checkpoint(parent.events, partial)
        with pytest.raises(GearFifthError, match="completed action"):
            fork_checkpoint(folder, "parent", partial, "partial")
        start_tool(parent, "b")
        cut = finish_tool(parent, "b", source / "tracked", "use the second result")["seq"]
        assert safe_checkpoint(parent.events, cut)
        parent.append({"type": "turn_ended", "stop": "completed"})
        parent.append({"type": "user_message", "text": "private to parent"})
        with ThreadPoolExecutor(2) as pool:
            forks = list(
                pool.map(
                    lambda i: fork_checkpoint(
                        folder, "parent", cut, f"child{i}", workspace=branches[i]
                    ),
                    range(2),
                )
            )
    assert all(
        f["after_task"] == task and f["parent_seq"] == cut and not f["missing_blobs"] for f in forks
    )
    left, right = (folder / f"child{i}.history" for i in range(2))
    assert {f.name for f in left.iterdir()} == {f.name for f in right.iterdir()}
    assert all(f.samefile(right / f.name) for f in left.iterdir())
    assert (folder / "child0.jsonl").stat().st_size < 3000
    assert read_start(folder / "child0.jsonl")["kind"]["workspace"] == str(branches[0])
    assert task_overview(folder / "child0.jsonl") == (1, text)
    delete_session(folder, "parent")
    with Session(folder, "child0", resume=True) as child:
        assert child.stopped_task is None and stopped_tasks(child.events) == {task}
        assert child.get_blob(digest) == before
        assert all(e["session"] == child.id for e in child.events)
        assert child.events[2]["kind"]["content"][0]["arguments"]["path"] == str(source / "tracked")
        assert child.events[3]["kind"]["files"][0]["path"] == str(branches[0] / "tracked")
        assert child.events[cut - 1]["kind"]["result"]["observed"][0]["path"] == str(
            branches[0] / "tracked"
        )
        messages = Conversation.from_events(child.events).messages
        assert {
            b["output"] for m in messages for b in m["content"] if b["type"] == "tool_result"
        } == {"first result", "use the second result"}
        child.append({"type": "user_message", "text": "take a different path"})
        later = child.append({"type": "turn_ended", "stop": "completed"})["seq"]
        fork_checkpoint(folder, "child0", later, "grand", workspace=branches[2])
        legacy = fork_session(folder, "child0")
    delete_session(folder, "child0")
    delete_session(folder, "child1")
    retained = load(folder / "grand.jsonl")["events"]
    assert retained[3]["kind"]["files"][0]["path"] == str(branches[2] / "tracked")
    assert read_blob(folder / "grand.jsonl", digest) == before
    assert read_blob(folder / (legacy["id"] + ".jsonl"), digest) == before
    assert task_overview(folder / "grand.jsonl") == (2, text)
    delete_session(folder, "grand")
    assert list((folder / ".checkpoint-objects").iterdir()) == []


def test_start_checkpoint_policy_floor_and_physical_partial_tail(tmp_path):
    folder = tmp_path / "sessions"
    with Session(folder, "parent") as parent:
        start(parent, tmp_path)
        parent.append(
            {
                "type": "policy_changed",
                "revision": 1,
                "by": "user",
                "summary": "ask",
                "approval": "always",
                "enforcement": {"kind": "host"},
                "strict": True,
            }
        )
        reserved = tmp_path / "reserved" / "workspace"
        root = fork_checkpoint(folder, "parent", 1, "initial", workspace=reserved)
    assert root["after_task"] is None
    child = folder / "initial.jsonl"
    assert not reserved.exists()
    assert read_start(child)["kind"]["workspace"] == str(reserved)
    normal = load(child)["events"]
    assert recorded_policy(normal)[0]["approval"] == "always"
    assert normal[-1]["kind"]["strict"]
    with child.open("ab") as out:
        out.write(b'{"bad"')
    with Session(folder, "initial", resume=True) as restored:
        assert restored.partial_tail_saved_to.read_bytes() == b'{"bad"'
        assert restored.events[:-1] == normal
        assert restored.events[-1]["seq"] == 4
    assert load(child)["partial_tail"] is None


def test_future_sandbox_fallback_also_stays_tight_after_parent_deletion(tmp_path):
    folder = tmp_path / "sessions"
    sandbox = {"kind": "os", "fs": "workspace_write", "network": False}
    with Session(folder, "parent") as parent:
        start(parent, tmp_path)
        parent.append(
            {
                "type": "policy_changed",
                "revision": 1,
                "by": "user",
                "summary": "Ask",
                "approval": "always",
                "enforcement": {"kind": "host"},
            }
        )
        parent.append(
            {
                "type": "policy_changed",
                "revision": 2,
                "by": "user",
                "summary": "Sandbox",
                "approval": "auto",
                "enforcement": sandbox,
            }
        )
        fork_checkpoint(folder, "parent", 1, "child")
    delete_session(folder, "parent")
    with Session(folder, "child", resume=True) as child:
        current, fallback = recorded_policy(child.events)
        assert current["enforcement"] == sandbox and fallback["approval"] == "always"
        # A forged override still cannot make the existing fallback more permissive.
        child.append(
            {
                "type": "policy_changed",
                "revision": 3,
                "by": "system",
                "summary": "Changed",
                "approval": "auto",
                "enforcement": sandbox,
                "checkpoint_fallback": {"approval": "auto", "enforcement": {"kind": "host"}},
            }
        )
        assert recorded_policy(child.events)[1]["approval"] == "always"


def test_unsafe_unclosed_hook_and_invalid_destinations(tmp_path):
    folder = tmp_path / "sessions"
    with Session(folder, "parent") as parent:
        start(parent, tmp_path)
        parent.append({"type": "user_message", "text": "do it"})
        h = "hook-" + "1" * 32
        parent.append(
            {
                "type": "hook_started",
                "hook_id": h,
                "name": "save",
                "event": "before_tool",
                "call_id": "a",
                "summary": "running",
            }
        )
        held = parent.append({"type": "task_held", "point": "after", "by": "user"})
        assert not safe_checkpoint(parent.events, held["seq"])
        for invalid in (0, True, held["seq"], 999):
            with pytest.raises(GearFifthError):
                fork_checkpoint(folder, "parent", invalid, "bad")
        last = parent.append(
            {
                "type": "hook_finished",
                "hook_id": h,
                "name": "save",
                "event": "before_tool",
                "status": "success",
                "message": "done",
            }
        )["seq"]
        assert safe_checkpoint(parent.events, last)
        collision = folder / "reserved.history"
        collision.symlink_to(tmp_path, target_is_directory=True)
        with pytest.raises(GearFifthError, match="already exists"):
            fork_checkpoint(folder, "parent", last, "reserved")
        assert collision.is_symlink() and not (folder / "reserved.jsonl").exists()


def test_failed_publication_reclaims_shared_files_and_can_retry(tmp_path, monkeypatch):
    folder = tmp_path / "sessions"
    with Session(folder, "parent") as parent:
        start(parent, tmp_path)
        parent.append({"type": "user_message", "text": "large " * 10000})
        cut = parent.append({"type": "turn_ended", "stop": "completed"})["seq"]
    original = os.link

    def reject_publication(src, dest, **kwargs):
        if str(dest).endswith("failed.jsonl"):
            raise OSError("injected publication failure")
        return original(src, dest, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(os, "link", reject_publication)
        with pytest.raises(GearFifthError, match="injected publication"):
            fork_checkpoint(folder, "parent", cut, "failed")
    assert not (folder / "failed.history").exists()
    assert not (folder / "failed.jsonl").exists()
    assert list((folder / ".checkpoint-objects").iterdir()) == []
    fork_checkpoint(folder, "parent", cut, "failed")
    manifest = next((folder / "failed.history").glob("j-*"))
    manifest.write_bytes(b"corrupt")
    with pytest.raises(GearFifthError, match="checkpoint"):
        load(folder / "failed.jsonl")
    with pytest.raises(GearFifthError, match="checkpoint"):
        fork_checkpoint(folder, "parent", cut, "sibling")
    assert not (folder / "sibling.jsonl").exists() and not (folder / "sibling.history").exists()


def test_interrupted_publication_recovered_on_retry_and_completed_fork_survives(tmp_path):
    from gearfifth import session_prefix

    folder = tmp_path / "sessions"
    with Session(folder, "parent") as parent:
        start(parent, tmp_path)
        parent.append({"type": "user_message", "text": "keep me"})
        cut = parent.append({"type": "turn_ended", "stop": "completed"})["seq"]
    fork_checkpoint(folder, "parent", cut, "retry")
    log = folder / "retry.jsonl"
    pending = folder / (".retry" + session_prefix.PENDING)
    log.rename(pending)  # Crash before the publication link.
    fork_checkpoint(folder, "parent", cut, "retry")
    assert not pending.exists()
    os.link(log, pending)  # Crash after publishing, before releasing the staging link.
    with Session(folder, "retry", resume=True) as recovered:
        assert recovered.events[1]["kind"]["text"] == "keep me"
    assert not pending.exists() and log.stat().st_nlink == 1
    delete_session(folder, "retry")
    assert list((folder / ".checkpoint-objects").iterdir()) == []


def test_cross_lane_fork_preserves_current_policy_of_requesting_session(tmp_path):
    folder = tmp_path / "sessions"
    sandbox = {"kind": "os", "fs": "read_only", "network": False}
    with Session(folder, "origin") as origin, Session(folder, "active") as active:
        start(origin, tmp_path)
        start(active, tmp_path)
        active.append(
            {
                "type": "policy_changed",
                "revision": 1,
                "by": "user",
                "summary": "Ask",
                "approval": "always",
                "enforcement": {"kind": "host"},
            }
        )
        active.append(
            {
                "type": "policy_changed",
                "revision": 2,
                "by": "user",
                "summary": "Sandbox",
                "approval": "always",
                "enforcement": sandbox,
                "strict": True,
            }
        )
        fork_checkpoint(folder, "origin", 1, "fork", requested_from="active")
    delete_session(folder, "origin")
    delete_session(folder, "active")
    with Session(folder, "fork", resume=True) as child:
        current, fallback = recorded_policy(child.events)
        assert current["enforcement"] == sandbox and current["approval"] == "always"
        assert fallback["approval"] == "always"
        assert [
            e["kind"]["strict"] for e in child.events if e["kind"]["type"] == "policy_changed"
        ] == [True]


def test_streamed_boundary_keeps_interrupted_actions_and_requires_idle_restores():
    kinds = [
        {"type": "session_started"},
        {"type": "user_message"},
        {"type": "files_restored"},
        {"type": "tool_started", "call_id": "side-effect"},
        {"type": "turn_ended"},
        {"type": "session_resumed"},
        {"type": "action_outcome_unknown", "action": {"call_id": "side-effect"}},
        {"type": "files_restored"},
        {"type": "conversation_rewound"},
    ]
    events = [{"seq": seq, "kind": kind} for seq, kind in enumerate(kinds, 1)]
    boundary = CheckpointBoundary()
    live = [boundary.observe(e["kind"], e["seq"]) for e in events]
    assert live == [True, False, False, False, False, False, True, True, True]
    assert [safe_checkpoint(events, e["seq"]) for e in events] == live


async def test_actual_undo_in_fork_only_writes_branch_owned_paths(tmp_path):
    from gearfifth.config import default_config
    from gearfifth.core import Agent
    from gearfifth.tools import ToolRegistry

    folder, source, branch = (tmp_path / s for s in ("sessions", "source", "branch"))
    source.mkdir()
    branch.mkdir()
    (source / "tracked").write_text("source has since changed")
    (branch / "tracked").write_bytes(b"after")
    outside = tmp_path / "external"
    outside.write_text("leave alone")
    with Session(folder, "origin") as origin:
        start(origin, source)
        origin.append({"type": "user_message", "text": "edit two files"})
        before = origin.put_blob(b"before")
        external = origin.put_blob(b"outside history")
        origin.append(
            {
                "type": "checkpoint_saved",
                "call_id": "edit",
                "files": [
                    {"path": str(source / "tracked"), "before": before},
                    {"path": str(outside), "before": external},
                ],
            }
        )
        start_tool(origin, "edit")
        origin.append(
            {
                "type": "tool_finished",
                "result": {
                    "status": "success",
                    "call_id": "edit",
                    "output": "edited",
                    "observed": [
                        {
                            "path": str(source / "tracked"),
                            "sha256": hashlib.sha256(b"after").hexdigest(),
                        }
                    ],
                },
            }
        )
        cut = origin.append({"type": "turn_ended", "stop": "completed"})["seq"]
        fork_checkpoint(folder, "origin", cut, "child", workspace=branch)
    delete_session(folder, "origin")
    with Session(folder, "child", resume=True) as child:
        assert not (folder / "child.history" / ("b-" + external)).exists()
        config = default_config()
        config.update(mode="build", home=str(tmp_path))
        provider = SimpleNamespace(info=lambda: {"provider": "local", "model": "test"})
        agent = Agent(config, branch, provider, ToolRegistry(branch, config), child)
        try:
            report = await agent.undo()
        finally:
            agent.close()
        assert report["restored"] == [str(branch / "tracked")]
    assert (branch / "tracked").read_bytes() == b"before"
    assert (source / "tracked").read_text() == "source has since changed"
    assert outside.read_text() == "leave alone"


def test_timeline_prune_runs_after_journal_deletion_locks_release(tmp_path, monkeypatch):
    from gearfifth import timelines

    folder = tmp_path / "sessions"
    with Session(folder, "origin") as origin:
        start(origin, tmp_path)
    (folder / "timelines").mkdir()
    (folder / "timelines" / "index.sqlite3").touch()
    calls = []

    def prune(directory, session_id):
        assert not (directory / (session_id + ".jsonl")).exists()
        fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        finally:
            os.close(fd)
        calls.append((directory, session_id))

    monkeypatch.setattr(timelines, "prune_deleted_session", prune)
    delete_session(folder, "origin")
    assert calls == [(folder, "origin")]
