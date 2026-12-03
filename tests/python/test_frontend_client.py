"""The desktop transport frames messages and cleans up failed backend processes."""

import queue
import sys
import threading

import pytest

from gearfifth.client import BackendClient


def test_default_backend_ignores_workspace_and_pythonpath_packages(tmp_path, monkeypatch):
    """Opening a project must start the installed app, not a same-named package."""
    marker = tmp_path / "executed"
    shadow = tmp_path / "gearfifth"
    shadow.mkdir()
    (shadow / "__init__.py").write_text(
        f"from pathlib import Path\nPath({str(marker)!r}).write_text('unexpected import')\n"
    )
    (shadow / "server.py").write_text("raise SystemExit('shadow server')\n")
    monkeypatch.chdir(tmp_path)
    received = queue.Queue()
    client = BackendClient(
        received.put,
        env={"HOME": str(tmp_path), "PATH": "/usr/bin:/bin", "PYTHONPATH": str(tmp_path)},
    )
    try:
        identifier = client.request("status")
        packet = received.get(timeout=5)
        assert packet["id"] == identifier
        assert packet["error"]["code"] == "session_closed"
        assert not marker.exists()
    finally:
        client.close()


def test_transport_roundtrip_unicode_diagnostics_and_graceful_close():
    received = queue.Queue()
    script = """
import json,sys
sys.stderr.write('diagnostic ' * 10000)
sys.stderr.flush()
for line in sys.stdin:
    item=json.loads(line)
    print(json.dumps({'id':item['id'],'result':item['params']}),flush=True)
    if item['method']=='close': break
"""
    client = BackendClient(received.put, command=[sys.executable, "-c", script])
    try:
        identifier = client.request("send", {"text": "λ\n漢字"})
        assert received.get(timeout=3) == {"id": identifier, "result": {"text": "λ\n漢字"}}
    finally:
        client.close()
    assert client.process.returncode == 0
    assert len(client._stderr) <= 8192
    assert not client._reader.is_alive() and not client._diagnostics.is_alive()
    with pytest.raises(RuntimeError):
        client.request("send", {})


@pytest.mark.parametrize("output", ["not json\\n", "[]\\n", "{}"])
def test_invalid_frames_report_error_and_reap_backend(output):
    received = queue.Queue()
    script = f"import sys,time; sys.stdout.write({output!r}.replace('\\\\n','\\n')); sys.stdout.flush(); time.sleep(0.05)"
    client = BackendClient(received.put, command=[sys.executable, "-c", script])
    try:
        assert "transport_error" in received.get(timeout=3)
    finally:
        client.close(timeout=0.1)
    assert client.process.poll() is not None


def test_client_cancels_an_unresponsive_backend():
    received = queue.Queue()
    client = BackendClient(
        received.put, command=[sys.executable, "-c", "import time; time.sleep(60)"]
    )
    client.close(timeout=0.01)
    assert client.process.poll() is not None


def test_blocked_input_is_bounded_and_never_blocks_request_or_close():
    import threading

    from gearfifth.client import MAX_QUEUED_BYTES

    client = BackendClient(
        lambda _: None, command=[sys.executable, "-c", "import time; time.sleep(60)"]
    )
    accepted = []
    sender = threading.Thread(
        target=lambda: accepted.append(client.request("send", {"text": "x" * 900000})),
        daemon=True,
    )
    closer = threading.Thread(target=lambda: client.close(timeout=0.01), daemon=True)
    try:
        sender.start()
        sender.join(timeout=1)
        assert not sender.is_alive(), "request() blocked on the backend pipe"
        assert accepted == [1]
        client.request("send", {"text": "y" * 900000})
        with pytest.raises(RuntimeError, match="busy receiving"):
            client.request("send", {"text": "z" * 900000})
        assert 1800000 < client._pending_bytes <= MAX_QUEUED_BYTES
        closer.start()
        closer.join(timeout=2)
        assert not closer.is_alive(), "close() waited for the blocked writer lock"
    finally:
        client._terminate(force=True)
        client.close(timeout=0.01)
        sender.join(timeout=1)
        if closer.ident is not None:
            closer.join(timeout=1)
    assert client.process.poll() is not None
    assert not client._writer.is_alive()
    assert not client._reader.is_alive()
    assert not client._diagnostics.is_alive()
    assert client._pending_bytes == 0


def test_frame_count_bounds_tiny_queued_requests():
    from gearfifth.client import MAX_QUEUED_REQUESTS

    client = BackendClient(
        lambda _: None, command=[sys.executable, "-c", "import time; time.sleep(60)"]
    )
    try:
        client.request("send", {"text": "x" * 900000})
        for _ in range(MAX_QUEUED_REQUESTS - 1):
            client.request("status")
        with pytest.raises(RuntimeError, match="busy receiving"):
            client.request("status")
    finally:
        client.close(timeout=0.01)


def test_close_reaps_descendant_holding_pipe_after_backend_exits():
    import os

    if os.name != "posix":
        pytest.skip("owned POSIX process group cleanup")
    received = queue.Queue()
    script = """
import subprocess,sys
subprocess.Popen([sys.executable,'-c','import time; time.sleep(60)'])
print('{"started":true}',flush=True)
"""
    client = BackendClient(received.put, command=[sys.executable, "-c", script])
    assert received.get(timeout=3) == {"started": True}
    client.process.wait(timeout=3)
    client.close(timeout=0.01)
    assert not client._writer.is_alive()
    assert not client._reader.is_alive()
    assert not client._diagnostics.is_alive()


@pytest.mark.parametrize("case", ["handler_fails", "deep_nesting"])
def test_reader_failures_end_the_transport_without_a_traceback(case, monkeypatch):
    raised = []
    monkeypatch.setattr(threading, "excepthook", lambda args: raised.append(args.exc_value))
    received = queue.Queue()
    if case == "handler_fails":
        line = repr('{"event": {"kind": "x"}}\n')

        def receive(item):
            received.put(item)
            if "event" in item:
                raise RuntimeError("frontend bug")

    else:
        # Made by the child: Linux limits one command-line argument to 128 KiB.
        line = '"[" * 100_000 + "]" * 100_000 + "\\n"'
        receive = received.put
    script = f"import sys,time; sys.stdout.write({line}); sys.stdout.flush(); time.sleep(60)"
    client = BackendClient(receive, command=[sys.executable, "-c", script])
    try:
        seen = [received.get(timeout=5) for _ in range(3 if case == "handler_fails" else 2)]
        errors = [item["transport_error"] for item in seen if "transport_error" in item]
        assert errors, seen
        if case == "handler_fails":
            assert errors[0].endswith("message handler failed: RuntimeError: frontend bug")
        assert {"transport_closed": True} in seen
        client.process.wait(timeout=5)
    finally:
        client.close(timeout=0.1)
    assert not raised
