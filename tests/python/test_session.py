import json
import os

import pytest

from gearfifth.protocol import GearFifthError
from gearfifth.session import (
    LEGACY_VERSION_FIELD,
    Session,
    delete_session,
    fork_into,
    fork_session,
    load,
    parse_log,
    read_start,
    resolve_session_id,
    stopped_tasks,
    task_overview,
)


def start(session):
    return session.append(
        {
            "type": "session_started",
            "workspace": "/work",
            "model": {},
            "mode": "build",
            "approval": "always",
            "enforcement": {"kind": "host"},
            "limits": {},
            "instructions": [],
            "gearfifth_version": "test",
        }
    )


def test_lock_tail_recovery_and_unknown_action(tmp_path):
    folder = tmp_path / "sessions"
    session = Session(folder, "session-1")
    start(session)
    session.append(
        {
            "type": "tool_started",
            "call_id": "a",
            "tool": "shell",
            "fingerprint": "f",
            "effects": ["execute"],
            "summary": "run once",
        }
    )
    with pytest.raises(GearFifthError):
        Session(folder, "session-1", resume=True)
    session.close()
    with (folder / "session-1.jsonl").open("ab") as stream:
        stream.write(b'{"partial":')
    resumed = Session(folder, "session-1", resume=True)
    assert resumed.uncertain[0]["call_id"] == "a"
    assert resumed.partial_tail_saved_to.read_bytes() == b'{"partial":'
    resumed.close()
    again = Session(folder, "session-1", resume=True)
    # Not shown to anyone yet, so still listed; a client's report settles it.
    assert [action["call_id"] for action in again.uncertain] == ["a"]
    assert not load(again.path)["partial_tail"]
    again.append({"type": "action_outcome_unknown", "action": again.uncertain[0]})
    again.close()
    settled = Session(folder, "session-1", resume=True)
    assert settled.uncertain == []
    settled.close()


@pytest.mark.parametrize(
    "mutation", ["sequence", "session", "schema", "duplicate_start", "unknown_finish", "new_kind"]
)
def test_corrupt_logs_are_not_repaired_silently(tmp_path, mutation):
    session = Session(tmp_path / "sessions")
    start(session)
    event = session.append(
        {
            "type": "tool_started",
            "call_id": "a",
            "tool": "shell",
            "fingerprint": "f",
            "effects": [],
            "summary": "x",
        }
    )
    events = session.events.copy()
    if mutation == "sequence":
        event["seq"] = 9
    elif mutation == "session":
        event["session"] = "another"
    elif mutation == "schema":
        event["v"] = 2
    elif mutation == "new_kind":
        event["kind"] = {"type": "future_feature"}
    elif mutation == "unknown_finish":
        event["kind"] = {"type": "tool_finished", "result": {"call_id": "unknown"}}
    else:
        events.append({**event, "seq": 3})
    events[1] = event
    with pytest.raises(GearFifthError):
        parse_log(b"".join(json.dumps(item).encode() + b"\n" for item in events))
    session.close()


def test_blob_integrity_symlinks_and_bounds(tmp_path):
    session = Session(tmp_path / "sessions")
    digest = session.put_blob(b"original")
    assert session.get_blob(digest) == b"original"
    blob = session.path.with_suffix(".checkpoints") / digest
    blob.write_bytes(b"tampered")
    with pytest.raises(GearFifthError, match="damaged"):
        session.get_blob(digest)
    blob.unlink()
    target = tmp_path / "outside"
    target.write_bytes(b"original")
    blob.symlink_to(target)
    with pytest.raises(GearFifthError):
        session.get_blob(digest)
    with pytest.raises(GearFifthError):
        session.put_blob(b"x" * ((16 << 20) + 1))
    session.close()


def test_fork_retains_finished_tasks_checkpoints_and_parent(tmp_path):
    folder = tmp_path / "sessions"
    session = Session(folder)
    start(session)
    task = session.append({"type": "user_message", "text": "first"})["seq"]
    digest = session.put_blob(b"before")
    session.append(
        {
            "type": "checkpoint_saved",
            "call_id": "a",
            "files": [{"path": "/work/a", "before": digest}],
        }
    )
    session.append({"type": "turn_ended", "stop": "completed"})
    session.append({"type": "user_message", "text": "unfinished"})
    child = fork_session(folder, session.id)
    assert child["after_task"] == task
    resumed = Session(folder, child["id"], resume=True)
    assert resumed.get_blob(digest) == b"before"
    assert not any(event["kind"].get("text") == "unfinished" for event in resumed.events)
    resumed.close()
    deleted = delete_session(folder, child["id"])
    assert deleted["files"] == 2
    assert session.path.exists()
    session.close()


def test_session_permissions_and_traversal(tmp_path):
    for bad in ["../a", "/a", "", ".", "a.jsonl", "a/b"]:
        if bad == "":
            continue
        with pytest.raises(GearFifthError):
            Session(tmp_path / "sessions", bad)
    session = Session(tmp_path / "sessions")
    assert session.path.stat().st_mode & 0o777 == 0o600
    assert session.directory.stat().st_mode & 0o777 == 0o700
    session.close()


def test_fork_preserves_timestamps_and_never_publishes_failed_copy(tmp_path, monkeypatch):
    import os

    directory = tmp_path / "sessions"
    session = Session(directory, "parent")
    start(session)
    session.append({"type": "user_message", "text": "first"})
    digest = session.put_blob(b"original")
    session.append(
        {
            "type": "checkpoint_saved",
            "call_id": "a",
            "files": [{"path": "/work/a", "before": digest}],
        }
    )
    session.append({"type": "turn_ended", "stop": "completed"})
    child = fork_into(directory, "parent", None, "child")
    copied = load(directory / f"{child['id']}.jsonl")["events"]
    assert [{**event, "session": "parent"} for event in copied[:-1]] == session.events

    def fail_link(*args, **kwargs):
        raise OSError("simulated disk failure")

    monkeypatch.setattr(os, "link", fail_link)
    with pytest.raises(GearFifthError, match="simulated"):
        fork_into(directory, "parent", None, "failed")
    assert not (directory / "failed.jsonl").exists()
    assert not (directory / "failed.checkpoints").exists()
    assert not list(directory.glob(".failed*"))
    session.close()


def test_unreadable_event_is_refused_before_writing(tmp_path):
    session = Session(tmp_path / "sessions")
    start(session)
    before = session.path.read_bytes()
    with pytest.raises(GearFifthError):
        session.append({"type": "assistant_message", "content": []})
    assert session.path.read_bytes() == before
    session.append({"type": "warning", "message": "writer remains usable"})
    assert len(load(session.path)["events"]) == 2
    session.close()


def _private_team_fixture(session, *, sibling=False):
    from gearfifth.execution.storage import private_directory

    root = session.directory / "teams" / ("other-session" if sibling else session.id)
    team = root / ("a" * 24)
    paths = [
        team / "manifest.json",
        team / "worker" / "workspace" / "nested" / "private_source.py",
        team / "worker" / "home" / ".gearfifth" / "sessions" / "worker.jsonl",
        # An interrupted preparation may leave bytes without a committed manifest.
        root / ("b" * 24) / "worker" / "workspace" / "orphan_source.py",
    ]
    for path in paths:
        private_directory(path.parent)
        path.write_text("PRIVATE_TEAM_COPY\n")
        path.chmod(0o600)
    return root, paths


def test_delete_removes_private_team_copies_and_orphans_but_preserves_other_sessions(tmp_path):
    session = Session(tmp_path / "sessions")
    start(session)
    digest = session.put_blob(b"original")
    root, files = _private_team_fixture(session)
    sibling, other_files = _private_team_fixture(session, sibling=True)
    owned = [session.path, session.path.with_suffix(".checkpoints") / digest, *files]
    expected_bytes = sum(path.stat().st_size for path in owned)
    session.close()
    result = delete_session(session.directory, session.id)
    assert result == {"files": len(owned), "bytes": expected_bytes}
    assert not root.exists() and not session.path.exists()
    assert not session.path.with_suffix(".checkpoints").exists()
    assert sibling.exists() and all(
        path.read_text() == "PRIVATE_TEAM_COPY\n" for path in other_files
    )


def test_delete_refuses_active_session_before_removing_team_or_checkpoint_data(tmp_path):
    session = Session(tmp_path / "sessions")
    start(session)
    digest = session.put_blob(b"original")
    root, files = _private_team_fixture(session)
    before = session.path.read_bytes()
    try:
        with pytest.raises(GearFifthError, match="open in another Gear Fifth process"):
            delete_session(session.directory, session.id)
        assert session.path.read_bytes() == before
        assert session.get_blob(digest) == b"original"
        assert root.exists() and all(path.exists() for path in files)
    finally:
        session.close()


@pytest.mark.parametrize(
    "location", ["teams", "session", "nested_directory", "nested_file", "ancestor"]
)
def test_delete_refuses_linked_team_storage_without_touching_outside_or_saved_log(
    tmp_path, location
):
    session = Session(tmp_path / "sessions")
    start(session)
    digest = session.put_blob(b"original")
    root, files = _private_team_fixture(session)
    session.close()
    before = session.path.read_bytes()
    outside = tmp_path / "outside"
    outside.mkdir()
    secret = outside / "KEEP.txt"
    secret.write_text("Keep outside data")
    directory = session.directory
    if location == "teams":
        held = tmp_path / "held-teams"
        root.parent.rename(held)
        root.parent.symlink_to(outside, target_is_directory=True)
    elif location == "session":
        held = tmp_path / "held-session"
        root.rename(held)
        root.symlink_to(outside, target_is_directory=True)
    elif location == "nested_directory":
        (root / "outside-link").symlink_to(outside, target_is_directory=True)
    elif location == "nested_file":
        (root / "outside-link").symlink_to(secret)
    else:
        directory = tmp_path / "alias" / "sessions"
        directory.parent.symlink_to(tmp_path, target_is_directory=True)
    with pytest.raises(GearFifthError):
        delete_session(directory, session.id)
    assert secret.read_text() == "Keep outside data"
    assert session.path.read_bytes() == before
    assert (session.path.with_suffix(".checkpoints") / digest).read_bytes() == b"original"
    if location not in {"teams", "session"}:
        assert all(path.exists() for path in files)


@pytest.mark.parametrize("temporary_root", ["/var/tmp", "/tmp"])
def test_cli_prune_accepts_macos_system_alias_without_leaking_team_copies(temporary_root):
    import os
    import subprocess
    import sys
    import tempfile
    import time
    from pathlib import Path

    if sys.platform != "darwin":
        pytest.skip("macOS root-owned /var and /tmp aliases")
    with tempfile.TemporaryDirectory(prefix="gearfifth-prune-", dir=temporary_root) as temporary:
        alias_home = Path(temporary) / "home"
        alias_home.mkdir()
        canonical_home = alias_home.resolve(strict=True)
        session = Session(canonical_home / ".gearfifth/sessions")
        start(session)
        root, files = _private_team_fixture(session)
        session.close()
        before = time.time() - 40 * 86400
        os.utime(session.path, (before, before))
        result = subprocess.run(
            [sys.executable, "-m", "gearfifth", "sessions", "--prune", "30", "--yes", "--json"],
            cwd=canonical_home,
            env={**os.environ, "HOME": str(alias_home)},
            input="",
            capture_output=True,
            text=True,
            timeout=10,
        )
        assert result.returncode == 0, result.stdout + result.stderr
        assert json.loads(result.stdout) == {"deleted": [session.id]}
        assert not root.exists() and not session.path.exists()
        assert all(not path.exists() for path in files)


def test_first_session_creates_private_gearfifth_folders_and_keeps_existing_modes(tmp_path):
    home = tmp_path / "home"
    previous = os.umask(0o022)
    try:
        home.mkdir()
        with Session(home / ".gearfifth/sessions") as session:
            session.append({"type": "warning", "message": "first"})
        shared = tmp_path / "shared"
        (shared / ".gearfifth").mkdir(parents=True)
        with Session(shared / ".gearfifth/sessions"):
            pass
    finally:
        os.umask(previous)
    assert home.stat().st_mode & 0o777 == 0o755
    for path in (home / ".gearfifth", home / ".gearfifth/sessions"):
        assert path.stat().st_mode & 0o777 == 0o700, path
    assert session.path.stat().st_mode & 0o777 == 0o600
    # An existing folder is left as the user made it.
    assert (shared / ".gearfifth").stat().st_mode & 0o777 == 0o755


def test_damaged_final_line_is_set_aside_and_the_session_resumes(tmp_path):
    folder = tmp_path / "sessions"
    with Session(folder, "session-1") as session:
        start(session)
        session.append({"type": "warning", "message": "kept"})
    path = folder / "session-1.jsonl"
    complete = path.read_bytes()
    # A crash while appending can leave a whole but unreadable last line.
    damaged = b'{"v":1,"session":"session-1","seq":3,"ts_\x00\x00\x00\n'
    path.write_bytes(complete + damaged)
    loaded = load(path)
    assert [event["seq"] for event in loaded["events"]] == [1, 2]
    assert loaded["partial_tail"] == damaged and loaded["valid_len"] == len(complete)
    with Session(folder, "session-1", resume=True) as resumed:
        assert resumed.partial_tail_saved_to.read_bytes() == damaged
        assert resumed.events[-1]["kind"]["type"] == "session_resumed"
    assert load(path)["partial_tail"] is None
    # Damage before the last line, or a readable line that does not fit, is not set aside.
    for ending in (damaged + complete.splitlines(True)[1], complete.splitlines(True)[0]):
        with pytest.raises(GearFifthError) as caught:
            parse_log(complete + ending, path)
        assert caught.value.code == "session_corrupt"


def test_a_session_in_use_is_named_as_busy_instead_of_an_errno(tmp_path):
    folder = tmp_path / "sessions"
    with Session(folder, "session-1") as session:
        start(session)
        for attempt in (
            lambda: Session(folder, "session-1", resume=True),
            lambda: delete_session(folder, "session-1"),
        ):
            with pytest.raises(GearFifthError) as caught:
                attempt()
            assert caught.value.code == "busy"
            assert caught.value.message == (
                "Session session-1 is open in another Gear Fifth process; close it there first"
            )
    assert (folder / "session-1.jsonl").exists()


def test_a_log_written_before_the_rename_loads_and_its_fork_uses_the_current_field(tmp_path):
    folder = tmp_path / "sessions"
    with Session(folder, "session-1") as session:
        start(session)
        session.append({"type": "user_message", "text": "first"})
        session.append({"type": "turn_ended", "stop": "completed"})
    path = folder / "session-1.jsonl"
    lines = path.read_bytes().splitlines(True)
    first = json.loads(lines[0])
    first["kind"][LEGACY_VERSION_FIELD] = first["kind"].pop("gearfifth_version")
    path.write_bytes(json.dumps(first).encode() + b"\n" + b"".join(lines[1:]))
    started = load(path)["events"][0]["kind"]
    assert started["gearfifth_version"] == "test" and LEGACY_VERSION_FIELD not in started
    with Session(folder, "session-1", resume=True) as resumed:
        assert resumed.events[-1]["kind"]["type"] == "session_resumed"
    # The log itself stays as it was written; a fork writes the current field name.
    assert LEGACY_VERSION_FIELD in path.read_text()
    child = fork_session(folder, "session-1")
    copied = (folder / f"{child['id']}.jsonl").read_text()
    assert '"gearfifth_version":"test"' in copied and LEGACY_VERSION_FIELD not in copied


def test_a_unique_id_prefix_names_a_session_and_an_ambiguous_one_names_the_candidates(tmp_path):
    folder = tmp_path / "sessions"
    folder.mkdir()
    for name in ("20261120T160854Z-055df045", "20261120T160855Z-ec571ebe", "other"):
        (folder / f"{name}.jsonl").write_text("")
    (folder / "20261120T160856Z-unrelated.partial-1234").write_text("")
    assert resolve_session_id(folder, "20261120T160854") == "20261120T160854Z-055df045"
    assert resolve_session_id(folder, "other") == "other"
    with pytest.raises(GearFifthError) as ambiguous:
        resolve_session_id(folder, "2026")
    assert ambiguous.value.message == (
        '"2026" matches 2 saved sessions (20261120T160854Z-055df045, '
        "20261120T160855Z-ec571ebe); type more of the ID"
    )
    with pytest.raises(GearFifthError) as missing:
        resolve_session_id(folder, "20261120T160856")
    assert missing.value.message == (
        'No saved session "20261120T160856"; gearfifth sessions lists them'
    )
    with pytest.raises(GearFifthError) as nothing_saved:
        resolve_session_id(tmp_path / "absent", "2026")
    assert nothing_saved.value.message.startswith('No saved session "2026"')
    with pytest.raises(GearFifthError, match="Invalid session id"):
        resolve_session_id(folder, "../other")


def test_an_id_in_another_case_names_no_session_on_any_file_system(tmp_path):
    """On a file system that ignores case (macOS), a full ID still has to match exactly."""
    folder = tmp_path / "sessions"
    folder.mkdir()
    (folder / "20261120T160854Z-055df045.jsonl").write_text("")
    for text in ("20261120t160854z-055df045", "20261120T160854Z-055DF045", "20261120t1608"):
        with pytest.raises(GearFifthError) as missing:
            resolve_session_id(folder, text)
        assert missing.value.message == f'No saved session "{text}"; gearfifth sessions lists them'
    assert resolve_session_id(folder, "20261120T160854Z-055df045") == "20261120T160854Z-055df045"


def test_an_exact_name_wins_without_opening_the_file(tmp_path):
    folder = tmp_path / "sessions"
    folder.mkdir()
    os.mkfifo(folder / "pipe.jsonl")
    (folder / "pipe-later.jsonl").write_text("")
    assert resolve_session_id(folder, "pipe") == "pipe"
    assert task_overview(folder / "pipe.jsonl") == (0, None)


def test_task_overview_counts_tasks_without_a_full_load(tmp_path):
    with Session(tmp_path / "sessions") as session:
        start(session)
        session.append({"type": "user_message", "text": "First task"})
        session.append({"type": "assistant_message", "content": [], "stop": {"kind": "end_turn"}})
        session.append({"type": "user_message", "text": 'Second "user_message" task'})
        path = session.path
    with path.open("ab") as log:
        log.write(b'{"v":1,"broken user_message')
    assert task_overview(path) == (2, "First task")


def test_missing_session_errors_name_the_session_without_an_errno(tmp_path):
    folder = tmp_path / "sessions"
    folder.mkdir(mode=0o700)  # private, as Gear Fifth makes it, whatever the umask
    with pytest.raises(GearFifthError) as deleted:
        delete_session(folder, "nope")
    assert deleted.value.message == 'No saved session "nope"; gearfifth sessions lists them'
    with pytest.raises(GearFifthError) as read:
        load(folder / "nope.jsonl")
    assert read.value.message == f"Cannot read {folder / 'nope.jsonl'}: No such file or directory"


def test_a_model_change_names_both_models_and_a_damaged_one_is_refused(tmp_path):
    session = Session(tmp_path / "sessions")
    start(session)
    change = {
        "type": "model_changed",
        "from": {"provider": "local", "model": "a", "endpoint": "http://127.0.0.1:9/v1"},
        "to": {"provider": "hosted", "model": "b"},
        "by": "user",
    }
    session.append(change)
    for damaged in (
        {**change, "to": {"provider": "hosted"}},
        {**change, "from": "local/a"},
        {**change, "by": "model"},
    ):
        with pytest.raises(GearFifthError, match="invalid model change"):
            session.append(damaged)
    session.close()
    events = load(tmp_path / "sessions" / f"{session.id}.jsonl")["events"]
    assert events[-1]["kind"] == change


def test_a_line_nested_too_deeply_to_read_is_damage_not_a_crash(tmp_path):
    """json.loads raises RecursionError, not ValueError, past its depth (about 75,000 on 3.14)."""
    folder = tmp_path / "sessions"
    with Session(folder, "session-1") as session:
        start(session)
        session.append({"type": "user_message", "text": "first task"})
    path = folder / "session-1.jsonl"
    complete = path.read_bytes()
    deep = (
        b'{"v":1,"session":"session-1","seq":3,"kind":{"type":"user_message","text":"x","n":'
        + b"[" * 400_000
        + b"]" * 400_000
        + b"}}\n"
    )
    with pytest.raises(GearFifthError) as caught:
        parse_log(complete + deep + complete.splitlines(True)[1], path)
    assert caught.value.code == "session_corrupt"
    # As the last line, it is set aside like any whole but unreadable last line.
    path.write_bytes(complete + deep)
    loaded = load(path)
    assert [event["seq"] for event in loaded["events"]] == [1, 2]
    assert loaded["partial_tail"] == deep
    # Listing sessions reads only the task lines and the first line.
    assert task_overview(path) == (1, "first task")
    path.write_bytes(deep)
    assert read_start(path) is None


def test_an_event_nested_too_deeply_to_save_is_refused_in_words(tmp_path):
    nested = "x"
    for _ in range(5_000):
        nested = [nested]
    with Session(tmp_path / "sessions", "session-1") as session:
        start(session)
        with pytest.raises(GearFifthError) as caught:
            session.append(
                {
                    "type": "tool_call_requested",
                    "call": {"id": "c", "name": "map", "arguments": {"focus": nested}},
                }
            )
        assert caught.value.code == "session_io"
        assert "nested too deeply" in caught.value.message
        assert [event["seq"] for event in session.events] == [1]


def test_the_next_start_records_once_a_task_that_never_finished(tmp_path):
    # Gear Fifth stopped (its window closed, its process ended) in the middle of a
    # task: the log has the task and part of its answer but no turn_ended.
    folder = tmp_path / "sessions"
    with Session(folder, "session-1") as session:
        start(session)
        session.append({"type": "user_message", "text": "Done first"})
        session.append({"type": "turn_ended", "stop": "completed"})
        task = session.append({"type": "user_message", "text": "Write the report"})
        session.append(
            {
                "type": "assistant_message",
                "content": [{"type": "text", "text": "The report so fa"}],
                "stop": {"kind": "other"},
            }
        )
    with Session(folder, "session-1", resume=True) as resumed:
        assert resumed.stopped_task == task["seq"]
        assert resumed.events[-1]["kind"]["stopped_task"] == task["seq"]
        assert stopped_tasks(resumed.events) == {task["seq"]}
    # Recorded once, where the task ended; a later start finds it in the history.
    with Session(folder, "session-1", resume=True) as again:
        assert again.stopped_task is None
        assert "stopped_task" not in again.events[-1]["kind"]
        assert stopped_tasks(again.events) == {task["seq"]}
        finished = again.append({"type": "user_message", "text": "Next"})
        again.append({"type": "turn_ended", "stop": "completed"})
    with Session(folder, "session-1", resume=True) as third:
        assert third.stopped_task is None
        assert finished["seq"] not in stopped_tasks(third.events)
    # A task stopped by the person (or by closing the window) ended as cancelled.
    with Session(folder, "session-2") as session:
        start(session)
        cancelled = session.append({"type": "user_message", "text": "Stop me"})
        session.append({"type": "turn_ended", "stop": "cancelled"})
    assert stopped_tasks(load(folder / "session-2.jsonl")["events"]) == {cancelled["seq"]}
    with Session(folder, "session-2", resume=True) as resumed:
        assert resumed.stopped_task is None
    # A recorded task must be an earlier event.
    data = (folder / "session-1.jsonl").read_bytes().splitlines(True)
    record = json.loads(data[6])
    assert record["kind"]["type"] == "session_resumed"
    record["kind"]["stopped_task"] = record["seq"]
    data[6] = (json.dumps(record) + "\n").encode()
    with pytest.raises(GearFifthError, match="invalid record of a stopped task"):
        parse_log(b"".join(data), "session-1")
