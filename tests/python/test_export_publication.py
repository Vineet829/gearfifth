"""Session exports must not occupy their public filename with a partial transcript."""

import errno
import os
import resource
import signal
import stat

import pytest

from gearfifth.cli import write_export
from gearfifth.protocol import GearFifthError


def test_failed_export_can_be_retried_under_the_same_name(tmp_path):
    path = tmp_path / "transcript.md"
    text = "An observed step.\n" * 2048
    previous_limit = resource.getrlimit(resource.RLIMIT_FSIZE)
    previous_signal = signal.signal(signal.SIGXFSZ, signal.SIG_IGN)
    try:
        resource.setrlimit(resource.RLIMIT_FSIZE, (1024, previous_limit[1]))
        with pytest.raises((GearFifthError, OSError)):
            write_export(path, text)
    finally:
        resource.setrlimit(resource.RLIMIT_FSIZE, previous_limit)
        signal.signal(signal.SIGXFSZ, previous_signal)

    assert list(tmp_path.iterdir()) == []
    write_export(path, text)
    assert path.read_text() == text
    assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_export_on_a_filesystem_without_hard_links(tmp_path, monkeypatch):
    def no_links(*args, **kwargs):
        raise OSError(errno.EOPNOTSUPP, "Hard links unavailable")

    monkeypatch.setattr(os, "link", no_links)
    path = tmp_path / "transcript"
    write_export(path, "résumé\n")
    with pytest.raises(GearFifthError, match="already exists"):
        write_export(path, "later task")
    assert list(tmp_path.iterdir()) == [path]
    assert path.read_bytes() == "résumé\n".encode()
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
