"""The tests start Gear Fifth as a terminal does, however the test run itself was started.

A run started under ``nohup`` inherits SIGHUP as ignored, and one started as a background
job of a script inherits SIGINT and SIGQUIT as ignored; a child keeps an ignored signal
across exec. The pseudo-terminal helpers put every such signal back to its default for
Gear Fifth, so the signal tests test Gear Fifth, not how the run was started.
"""

import signal
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SIGNALS = (signal.SIGHUP, signal.SIGINT, signal.SIGQUIT, signal.SIGTERM)


def ignore_signals():
    for number in SIGNALS:
        signal.signal(number, signal.SIG_IGN)


def test_the_signal_tests_pass_in_a_run_that_ignores_signals():
    tests = [
        "tests/python/test_connect_command.py::test_a_signal_at_the_key_prompt_puts_the_terminal_back",
        "tests/python/test_terminal_interactive.py::test_every_way_out_switches_off_what_the_screen_switched_on",
        "tests/python/test_terminal_interactive.py::test_real_composer_color_stop_and_next_turn",
        "tests/python/test_mcp_commands.py::test_a_stopped_test_stops_the_server_it_started",
        "tests/python/test_cli_recovery.py::test_idle_plain_sigint_clears_input_and_keeps_session_usable",
        "tests/python/test_first_minute.py::test_stopping_at_the_model_list_after_a_checked_key_says_true_lines",
    ]
    result = subprocess.run(
        [sys.executable, "-m", "pytest", "-p", "no:cacheprovider", "-q", *tests],
        cwd=ROOT,
        preexec_fn=ignore_signals,
        capture_output=True,
        text=True,
        timeout=600,
    )
    assert result.returncode == 0, result.stdout[-4000:] + result.stderr[-2000:]


def test_ctrl_c_stops_a_question_when_gearfifth_was_started_with_it_ignored(tmp_path):
    """Started from a script or as a background job, Gear Fifth inherits Ctrl-C's signal
    as ignored. At a question on the terminal, Ctrl-C still stops, and the terminal
    is left as it was."""
    import fcntl
    import os
    import pty
    import select
    import termios
    import time

    home = tmp_path / "home"
    home.mkdir()
    master, slave = pty.openpty()

    def started_ignoring():
        os.setsid()
        fcntl.ioctl(0, termios.TIOCSCTTY, 0)
        ignore_signals()

    process = subprocess.Popen(
        [sys.executable, "-m", "gearfifth", "connect"],
        cwd=tmp_path,
        env={"HOME": str(home), "PATH": "/usr/bin:/bin", "TERM": "xterm-256color"},
        stdin=slave,
        stdout=slave,
        stderr=slave,
        preexec_fn=started_ignoring,
    )
    output = bytearray()

    def until(predicate, seconds=20):
        end = time.monotonic() + seconds
        while not predicate():
            assert time.monotonic() < end, output.decode(errors="replace")[-1500:]
            if select.select([master], [], [], 0.05)[0]:
                try:
                    output.extend(os.read(master, 65536))
                except OSError:
                    return

    try:
        until(lambda: b"Enter stops): " in output)
        time.sleep(0.3)
        os.write(master, b"\x03")
        until(lambda: process.poll() is not None)
        assert process.returncode == 130, output.decode(errors="replace")[-800:]
        assert b"Stopped; nothing was saved." in output
    finally:
        if process.poll() is None:
            process.kill()
            until(lambda: process.poll() is not None, 5)
        os.close(master)
        os.close(slave)


def test_a_task_started_under_nohup_outlives_a_hang_up(tmp_path):
    """nohup starts Gear Fifth with SIGHUP ignored, so that a task goes on when the
    terminal closes: the hang-up must not cancel it."""
    import time

    from loopback_models import chat_chunks, served_in_thread

    def slow(_seen):
        time.sleep(2)
        return 200, chat_chunks(text="FINISHED_AFTER_THE_HANG_UP")

    with served_in_thread({("POST", "/v1/chat/completions"): slow}) as (server,):
        home = tmp_path / "home"
        (home / ".gearfifth").mkdir(parents=True)
        (home / ".gearfifth/config.toml").write_text(
            f'provider = "openai-compatible"\nmodel = "m"\nendpoint = "{server.url}/v1"\n'
        )
        work = tmp_path / "work"
        work.mkdir()
        process = subprocess.Popen(
            [sys.executable, "-m", "gearfifth", "a long task"],
            cwd=work,
            env={"HOME": str(home), "PATH": "/usr/bin:/bin", "TERM": "dumb"},
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            preexec_fn=lambda: signal.signal(signal.SIGHUP, signal.SIG_IGN),
        )
        time.sleep(1)  # the model is still answering
        process.send_signal(signal.SIGHUP)
        output, _ = process.communicate(timeout=60)
    assert process.returncode == 0, output.decode(errors="replace")
    assert b"FINISHED_AFTER_THE_HANG_UP" in output
