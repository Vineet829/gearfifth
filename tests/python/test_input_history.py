"""Windows and sessions that save and read the input history at the same time.

Each entry is written in one write under an exclusive lock, and read under a shared
one, so entries never interleave, are never lost and are never read in part. A file
that is already damaged is read as far as it is good, and lines that may hold a key
are never kept.
"""

import multiprocessing
import os

from gearfifth.terminal import InputHistory, private_history

WRITERS, ENTRIES = 4, 40


def entry(worker, number):
    # Every other entry is longer than a write buffer (about 20 KB, 100 lines).
    if number % 2:
        return "\n".join(f"w{worker}-n{number}-line{k}-" + "x" * 200 for k in range(100))
    return f"w{worker}-n{number} short"


def write_entries(path, worker):
    history = InputHistory(path)
    for number in range(ENTRIES):
        history.append_string(entry(worker, number))


def read_while_writing(path, results):
    expected = {entry(w, n) for w in range(WRITERS) for n in range(ENTRIES)}
    seen_bad = 0
    for _ in range(30):
        loaded = list(InputHistory(path).load_history_strings())
        seen_bad += sum(text not in expected for text in loaded)
    results.put(seen_bad)


def test_windows_saving_at_once_never_damage_an_entry(tmp_path):
    path = str(private_history(tmp_path))
    context = multiprocessing.get_context("spawn")
    results = context.Queue()
    writers = [context.Process(target=write_entries, args=(path, w)) for w in range(WRITERS)]
    reader = context.Process(target=read_while_writing, args=(path, results))
    for process in [*writers, reader]:
        process.start()
    for process in [*writers, reader]:
        process.join(120)
        assert process.exitcode == 0
    loaded = list(InputHistory(path).load_history_strings())
    expected = [entry(w, n) for w in range(WRITERS) for n in range(ENTRIES)]
    assert sorted(loaded) == sorted(expected)  # each entry whole, exactly once
    assert results.get(timeout=10) == 0, "a reader saw an entry in part"
    assert os.stat(path).st_mode & 0o777 == 0o600


def test_a_damaged_history_is_read_as_far_as_it_is_good(tmp_path):
    path = private_history(tmp_path)
    history = InputHistory(str(path))
    history.append_string("first entry")
    history.append_string("second\nentry with a\rcarriage return")
    with open(path, "ab") as stream:
        # Lines that belong to no entry, bytes that are not UTF-8, and a last entry cut
        # off in its write.
        stream.write(b"\nnot an entry line\n\xff\xfe\n+third \xe2\x9c\x93 entry\n")
        stream.write(b"\n# 2026-11-21\n+half an entr")
    loaded = list(InputHistory(str(path)).load_history_strings())
    assert loaded == ["third ✓ entry", "second\nentry with a\rcarriage return", "first entry"]


def test_a_line_that_may_hold_a_key_is_never_kept(tmp_path):
    path = private_history(tmp_path)
    history = InputHistory(str(path))
    history.append_string("/connect openai sk-made-up-abcdefghijklmnopqrstuvwxyz")
    history.append_string("/connect openai")
    assert "sk-made-up" not in path.read_text()
    assert list(InputHistory(str(path)).load_history_strings()) == ["/connect openai"]
