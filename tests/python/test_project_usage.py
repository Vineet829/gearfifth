import json
import os
import subprocess
import sys
from datetime import UTC, datetime
from unittest.mock import patch

import pytest

from gearfifth.project_usage import project_usage, usage_text
from gearfifth.protocol import GearFifthError
from gearfifth.session import Session, fork_checkpoint, fork_into


def workspace_session(folder, identifier, workspace):
    session = Session(folder, identifier)
    session.append(
        {
            "type": "session_started",
            "workspace": str(workspace),
            "model": {},
            "mode": "build",
            "approval": "always",
            "enforcement": {"kind": "host"},
            "limits": {},
            "instructions": [],
            "gearfifth_version": "test",
        }
    )
    return session


def at(session, stamp, kind):
    millis = int(datetime.fromisoformat(stamp).replace(tzinfo=UTC).timestamp() * 1000)
    with patch("gearfifth.session.time.time_ns", return_value=millis * 1_000_000):
        return session.append(kind)


def metered(read, written):
    return {
        "input_tokens": read,
        "output_tokens": written,
        "coverage": {"attempts": 1, "incomplete_attempts": 0},
    }


def task(session, stamp, usage):
    at(session, stamp, {"type": "user_message", "text": "private transcript marker"})
    return at(session, stamp, {"type": "turn_ended", "stop": "completed", "usage": usage})


def test_month_bounds_and_forks_charge_only_the_originating_workspace(tmp_path):
    alpha, beta = tmp_path / "alpha", tmp_path / "alpha-other"
    folder = tmp_path / "sessions"
    parent = workspace_session(folder, "parent", alpha)
    task(parent, "2024-02-29T23:59:59.999", metered(20, 7))
    parent.close()
    fork_checkpoint(folder, "parent", 3, "child", workspace=beta)
    child = Session(folder, "child", resume=True)
    task(child, "2024-02-29T10:00:00", metered(5, 2))
    child.close()
    fork_into(folder, "child", None, "flat-grandchild")
    grandchild = Session(folder, "flat-grandchild", resume=True)
    task(grandchild, "2024-03-01T00:00:00", metered(9, 3))
    grandchild.close()
    assert project_usage(folder, alpha, "2024-02-29")["input_tokens"] == 20
    for period, total, tasks in (("2024-02", 5, 1), ("2024-03-01", 9, 1), ("all", 14, 2)):
        report = project_usage(folder, beta, period)
        assert (report["input_tokens"], report["tasks"], report["partial_records"]) == (
            total,
            tasks,
            0,
        )


def test_final_usage_accounts_for_manual_compaction_and_preserves_unknowns(tmp_path):
    session = workspace_session(tmp_path / "sessions", "alpha", tmp_path)
    stamp = "2024-04-01T00:00:00"
    task(session, stamp, {"input_tokens": 2, "output_tokens": 0})  # Legacy coverage
    task(session, stamp, {"input_tokens": True, "output_tokens": -1})  # Invalid counters
    at(
        session,
        stamp,
        {
            "type": "conversation_compacted",
            "by": "system",
            "summary": "x",
            "usage": metered(800, 42),
        },
    )
    at(
        session,
        stamp,
        {"type": "conversation_compacted", "by": "user", "summary": "x", "usage": metered(10, 0)},
    )
    at(session, stamp, {"type": "compaction_failed", "by": "user", "error": {}, "usage": {}})
    session.close()
    result = project_usage(session.directory, tmp_path, "all")
    assert (result["input_tokens"], result["output_tokens"]) == (12, 0)
    assert (result["tasks"], result["manual_compactions"], result["partial_records"]) == (2, 2, 3)
    assert "partial or unknown usage: 3" in usage_text(result)
    empty = project_usage(session.directory, tmp_path, "2024-03")
    assert empty["input_tokens"] is None
    assert empty["output_tokens"] is None


def test_usage_cli_filters_unreadable_journals_and_avoids_transcript_text(tmp_path):
    folder = tmp_path / ".gearfifth" / "sessions"
    workspace = tmp_path / "project"
    workspace.mkdir()
    for name, project in (("valid", workspace), ("damaged", workspace), ("foreign", tmp_path)):
        session = workspace_session(folder, name, project)
        task(session, "2024-04-14T12:34:56", metered(5, 0))
        session.close()
        with session.path.open("ab") as stream:
            stream.write(b'{"torn"' if name == "valid" else b"corrupt\nsecond bad line\n")
    env = {**os.environ, "HOME": str(tmp_path)}
    cmd = [sys.executable, "-m", "gearfifth", "sessions", "--usage", "all"]
    raw = subprocess.check_output([*cmd, "--json"], cwd=workspace, env=env)
    report = json.loads(raw)
    assert report["input_tokens"] == 5 and report["output_tokens"] == 0
    assert report["unreadable_sessions"] == report["partial_tails"] == 1
    assert b"private transcript" not in raw
    shown = subprocess.check_output(cmd, cwd=workspace, env=env)
    assert b"Unreadable session logs: 1" in shown


@pytest.mark.parametrize(
    "period", ["", "2024-2", "2024-02-30", "2023-02-29", "20241126", "2026-W20-2", "all-time"]
)
def test_usage_rejects_invalid_period_before_loading_journals(tmp_path, period):
    with pytest.raises(GearFifthError, match="UTC month"):
        project_usage(tmp_path, tmp_path, period)
