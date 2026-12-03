"""Answers typed as whole words, pasted or typed ahead never reach what comes next.

A question answered by one key (an approval) may be typed as its word, as ``yes``
and Enter; the home-folder question reads a whole line. Either way the rest of the
word and its Enter answer nothing more: they reach neither the draft, nor the model
as a correction, nor the next question. Line questions (the first start and connect)
drop the rest of a pasted answer and what was typed before they were shown.
"""

import json
import os
import select
import time

import pytest
from test_terminal_interactive import (
    QUESTION,
    SGR,
    HomeClient,
    PtyClient,
    opened,
    start_driver,
)

# Two commands, each asked about. The second is proposed DELAY seconds after the
# first question is answered: soon, so the rest of a word typed at the first question
# meets the second; or later, so that it arrives while the task runs.
TWO_QUESTIONS = r"""
import asyncio
import json
import sys
from pathlib import Path
import gearfifth.cli as cli

class Provider:
    def __init__(self):
        self.calls = 0
    def info(self):
        return {"provider": "offline", "model": "words-test"}
    def capabilities(self):
        return {"tool_calls": True, "context_window": 100000}
    async def stream(self, request, cancel=None):
        self.calls += 1
        with Path("requests.jsonl").open("a") as log:
            log.write(json.dumps(request["messages"], default=str) + "\n")
        if self.calls <= 2:
            if self.calls == 2:
                await asyncio.sleep(DELAY)
            Path(f"proposed{self.calls}").touch()
            command = f"touch made{self.calls}.txt"
            call = {"id": f"c{self.calls}", "name": "shell", "arguments": {"command": command}}
            yield {"type": "tool_call", "call": call}
            yield {"type": "done", "stop": {"kind": "tool_use"}}
        else:
            await asyncio.sleep(1.5)
            yield {"type": "text_delta", "text": "TASK_DONE\n"}
            yield {"type": "done", "stop": {"kind": "end_turn"}}

cli.create_provider = lambda *args, **kwargs: Provider()
sys.argv = ["gearfifth", "--mode", "build", "--model", "words-test"]
cli.main()
"""


def type_slowly(client, text, gap=0.1):
    """One key every ``gap`` seconds, as a person types, reading the terminal meanwhile."""
    for character in text:
        client.send(character)
        end = time.monotonic() + gap
        while (left := end - time.monotonic()) > 0:
            if select.select([client.master], [], [], left)[0]:
                try:
                    data = os.read(client.master, 65536)
                except OSError:
                    data = b""
                if not data:  # Gear Fifth has exited
                    time.sleep(max(0, end - time.monotonic()))
                    break
                client.output.extend(data)


def asked(client, plain, after=0):
    """Wait for the approval question: the box of the full-screen terminal (its question
    for a command), or the one-line question with TERM=dumb."""
    client.until("allow? [" if plain else "Run this command?", after)


def decline(client, plain):
    """Answer No: n at the one-line question; at the box, n and then an empty Enter
    where it asks what to do instead."""
    client.send("n")
    if not plain:
        client.until_condition(lambda: "Say what to do instead" in "\n".join(client.screen()))
        client.send("\r")


def second_question_open(client):
    """Wait until the model has proposed the second command and its question shows."""
    client.until_condition((client.project / "proposed2").exists)
    end = time.monotonic() + 1.0
    client.until_condition(lambda: time.monotonic() >= end)


def corrections(client):
    log = client.project / "requests.jsonl"
    rows = [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []
    return [
        message
        for messages in rows
        for message in messages
        if message.get("role") == "user" and "correction" in json.dumps(message).lower()
    ]


def test_the_rest_of_an_answer_word_is_dropped_key_by_key_and_as_a_line():
    from gearfifth.terminal import ANSWER_REST_SECONDS, AnswerRest

    rest = AnswerRest()
    rest.start("y")
    assert [rest.drop(key) for key in "es\r"] == [True, True, True]
    assert not rest.drop("e")  # the word has ended
    rest.start("n")
    assert rest.drop("o") and not rest.drop("x") and not rest.drop("\r")
    rest.start("s")
    assert rest.drop_line("ame")
    rest.start("y")
    assert not rest.drop_line("fix the test")
    rest.start("y")
    rest.until -= ANSWER_REST_SECONDS + 1
    assert not rest.drop("e")


@pytest.mark.parametrize("word", ["yes", "no"])
def test_a_word_typed_at_the_home_folder_question_never_becomes_a_task(tmp_path, word):
    client = HomeClient(tmp_path, driver=start_driver())
    try:
        client.until(QUESTION)
        type_slowly(client, word + "\r")
        if word == "no":
            client.until("Not started.")
            assert client.wait() == 1
            return
        assert opened(client).endswith("~")
        time.sleep(1)
        # Nothing was sent, and nothing of the word waits in the composer.
        assert not (client.home / "requests.jsonl").exists()
        # The composer shows its placeholder only while the draft is empty.
        assert "Ask a question" in "\n".join(client.screen())
        client.send("/quit\r")
        client.until("Saved.")
        assert client.wait() == 0
    finally:
        client.close()


def test_another_word_at_the_home_folder_question_asks_again(tmp_path):
    client = HomeClient(tmp_path, driver=start_driver())
    try:
        client.until(QUESTION)
        type_slowly(client, "maybe\r")
        client.until("Type y or n, then press Enter.")
        assert client.shown().count(QUESTION) == 2
        assert not (client.home / ".gearfifth/sessions").exists()
        type_slowly(client, "n\r")
        client.until("Not started.")
        assert client.wait() == 1
    finally:
        client.close()


@pytest.mark.parametrize("plain, delay", [("", 0.3), ("", 1.2), ("dumb", 1.2)])
@pytest.mark.parametrize("word", ["yes", "same"])
def test_an_approval_typed_as_its_word_sends_nothing_and_answers_no_other_question(
    tmp_path, plain, delay, word
):
    client = PtyClient(tmp_path, plain, driver=TWO_QUESTIONS.replace("DELAY", str(delay)))
    try:
        client.until("build › ")
        client.send("make the files\r")
        asked(client, plain)
        time.sleep(0.2)
        before = len(client.output)
        # y (or s) answers the first question. Its e and s (or a, m and e) and Enter
        # follow while the second question opens: the s of yes must not answer it,
        # nor the Enter choose the box's highlighted answer.
        type_slowly(client, word + "\r")
        second_question_open(client)
        assert not (client.project / "made2.txt").exists(), "the word answered the next question"
        decline(client, plain)
        client.until("TASK_DONE", before)
        client.until("build › ", before)
        time.sleep(0.5)
        assert (client.project / "made1.txt").exists()
        assert not (client.project / "made2.txt").exists()
        assert corrections(client) == [], "the rest of the word reached the model"
        client.send("/quit\r")
        client.until("Saved.")
        assert client.wait() == 0
    finally:
        client.close()


@pytest.mark.parametrize("plain", ["", "dumb"])
def test_no_typed_at_an_approval_sends_no_correction(tmp_path, plain):
    client = PtyClient(tmp_path, plain, driver=TWO_QUESTIONS.replace("DELAY", "1.2"))
    try:
        client.until("build › ")
        client.send("make the files\r")
        asked(client, plain)
        time.sleep(0.2)
        before = len(client.output)
        # At the box, n asks what to do instead: the o of no is not that, and the
        # Enter of no is an empty Enter there, which declines.
        type_slowly(client, "no\r")
        second_question_open(client)
        decline(client, plain)
        client.until("TASK_DONE", before)
        time.sleep(0.5)
        assert corrections(client) == [], "the o of no reached the model"
        client.send("/quit\r")
        client.until("Saved.")
        assert client.wait() == 0
    finally:
        client.close()


def test_the_rest_of_a_pasted_answer_does_not_answer_the_next_first_start_question(tmp_path):
    from loopback_models import served_in_thread
    from test_first_start import FirstStart, vllm

    with served_in_thread(vllm("first-model", "second-model"), vllm("other")) as (one, two):
        local = [("vllm", one.url + "/v1"), ("sglang", two.url + "/v1")]
        start = FirstStart(tmp_path, local=local)
        start.until("Provider [1]: ")
        # A paste of two lines: the first answers; the second must not answer the next.
        start.send("1\n2\n")
        start.until("Model [1]: ")
        time.sleep(1)
        assert b"(saved)" not in start.seen, "the pasted second line chose the model"
        start.send("\r")
        start.until("Hello from the fixture.")
        status, screen = start.finish()
    assert status == 0, screen
    assert "Using vllm/first-model (saved)." in screen


def test_a_line_typed_before_a_first_start_question_is_shown_answers_nothing(tmp_path):
    from loopback_models import served_in_thread
    from test_first_start import FirstStart, vllm

    with served_in_thread(vllm("first-model", "second-model"), vllm("other")) as (one, two):
        local = [("vllm", one.url + "/v1"), ("sglang", two.url + "/v1")]
        start = FirstStart(tmp_path, local=local)
        # Typed before the first question shows; it must not answer it or the next one.
        start.send("1\n2\n")
        start.until("Provider [1]: ")
        start.until("Keys typed before this question were ignored.")
        start.send("\r")
        start.until("Model [1]: ")
        time.sleep(1)
        assert b"(saved)" not in start.seen
        start.send("\r")
        start.until("Hello from the fixture.")
        status, screen = start.finish()
    assert status == 0, screen
    assert "Using vllm/first-model (saved)." in screen


async def test_a_read_ended_by_a_deadline_as_a_key_arrives_keeps_the_key():
    """read_keys waits 0.15 s for the rest of a key; a key that arrives as that wait
    ends was read from the terminal but not returned, and must come with the next read."""
    import asyncio

    from gearfifth.terminal import InputReader

    read_end, write_end = os.pipe()
    try:
        reader = InputReader(read_end)
        waiting = asyncio.create_task(reader.read())
        await asyncio.sleep(0)
        os.write(write_end, b"\r")
        # Once the input has been read for the waiting read, end that wait as a
        # deadline does, before the read hands the input back.
        while select.select([read_end], [], [], 0)[0]:
            await asyncio.sleep(0)
        waiting.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiting
        assert await asyncio.wait_for(reader.read(), 1) == b"\r"
    finally:
        os.close(read_end)
        os.close(write_end)


def test_keys_typed_in_the_same_moment_as_an_approval_answer_reach_the_composer(tmp_path):
    """A No and /status typed at once: the answer closes the question at once, so / does
    not start the read-only composer's search, and /status is a command, not lost. The
    box's No that asks nothing more is Ctrl-D (n asks what to do instead)."""
    client = PtyClient(tmp_path, driver=TWO_QUESTIONS.replace("DELAY", "1.2"))
    try:
        client.until("build › ")
        client.send("make the files\r")
        asked(client, "")
        time.sleep(0.2)
        client.send("\x04/status\r")
        client.until("/status runs when the task ends")
        assert "I-search" not in "\n".join(client.screen())
        second_question_open(client)
        decline(client, "")
        client.until("model calls/task")  # /status ran after the task
        assert corrections(client) == []
        client.send("/quit\r")
        client.until("Saved.")
        assert client.wait() == 0
    finally:
        client.close()


def raw_keys(client, keys, gap):
    """Write keys straight to the terminal, ``gap`` seconds apart, as a held or doubled
    key does: not waiting for the question, as the test client otherwise does."""
    for key in keys:
        os.write(client.master, key.encode())
        pump(client, gap)


def pump(client, seconds):
    """Read the terminal for ``seconds``."""
    end = time.monotonic() + seconds
    while (left := end - time.monotonic()) > 0:
        if select.select([client.master], [], [], left)[0]:
            client.output.extend(os.read(client.master, 65536))


@pytest.mark.parametrize("plain", ["", "dumb"])
@pytest.mark.parametrize("how", ["held", "double"])
def test_a_held_or_doubled_key_answers_only_the_question_it_was_meant_for(tmp_path, plain, how):
    """y answers the first question. The same key held down (repeating every 30 ms), or
    pressed again just as the second question appears, reaches that question:
    a key that comes before a question has been on screen for a moment is ignored."""
    client = PtyClient(tmp_path, plain, driver=TWO_QUESTIONS.replace("DELAY", "0.05"))
    try:
        client.until("build › ")
        client.send("make the files\r")
        asked(client, plain)
        pump(client, 0.5)
        if how == "held":
            raw_keys(client, "y" * 60, 0.03)
        else:
            # The second press lands just as the second question appears: its line, or
            # its box, which shows the second command.
            raw_keys(client, "y", 0)
            end = time.monotonic() + 20
            while SGR.sub(b"", bytes(client.output)).count(
                b"allow? ["
            ) < 2 and "touch made2.txt" not in "\n".join(client.screen()):
                assert time.monotonic() < end, "the second question did not appear"
                pump(client, 0.005)
            raw_keys(client, "y", 0)
        pump(client, 1.0)
        assert (client.project / "made1.txt").exists()
        assert not (client.project / "made2.txt").exists(), "the repeated key answered"
        assert "A key pressed as the question appeared was ignored" in (
            client.output.decode(errors="replace") + "\n".join(client.screen())
        )
        decline(client, plain)  # a deliberate answer, once the question has been read
        client.until("TASK_DONE")
        assert not (client.project / "made2.txt").exists()
        # Keys that came while the task ran are in the draft, as typed; clear them.
        client.send("\x15/quit\r")
        client.until("Saved.")
        assert client.wait() == 0
    finally:
        client.close()
