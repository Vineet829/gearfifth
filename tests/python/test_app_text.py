"""The app's plain helpers: safe lines, diffs, the model and session lists, the answer gate."""

import json
import time
from pathlib import Path

from gearfifth.app.gate import AnswerGate, InputTracker
from gearfifth.app.picker import connect_services, menu_view
from gearfifth.app.sessions import session_rows
from gearfifth.app.text import (
    context_text,
    diff_lines,
    is_change,
    relative_time,
    task_title,
    tool_line,
)


def test_tool_lines_match_the_terminal_and_escape_controls():
    summary = "Edit value.txt\n--- value.txt\n+++ value.txt\n@@ -1 +1 @@\n-old\n+new\n"
    assert tool_line("edit", summary) == "Edit value.txt (+1 −1)"
    assert tool_line("shell", "Run: make test\nmore") == "Run: make test …"
    assert tool_line("read", "Read a‮b.txt") == "Read a\\u{202e}b.txt"
    assert is_change("edit", summary) and not is_change("shell", "Run: ls")


def test_diff_lines_count_hunks_so_a_change_that_starts_with_dashes_stays_a_change():
    summary = (
        "Edit notes.md\n--- notes.md\n+++ notes.md\n@@ -1,2 +1,2 @@\n"
        "---- old rule\n+++ new rule\n context\n\\ No newline at end of file\n"
    )
    assert diff_lines(summary) == [
        ("title", "Edit notes.md"),
        ("header", "--- notes.md"),
        ("header", "+++ notes.md"),
        ("hunk", "@@ -1,2 +1,2 @@"),
        ("removed", "---- old rule"),
        ("added", "+++ new rule"),
        ("context", " context"),
        ("note", "\\ No newline at end of file"),
    ]


def test_the_model_list_keeps_what_the_page_draws_and_makes_each_text_one_safe_line():
    menu = menu_view(
        {
            "current": "vllm/coder",
            "groups": [
                {
                    "name": "vllm",
                    "label": "vLLM",
                    "address": "http://127.0.0.1:8001/v1",
                    "kind": "configured",
                    "state": "listed",
                    "rows": [
                        {
                            "reference": "vllm/coder",
                            "model": "coder",
                            "context_window": 32768,
                            "in_use": True,
                            "memory": "loaded, 48% on the CPU",
                            "loaded": True,
                            "cpu_share": 48,
                        },
                        {"reference": "vllm/a\x1b[31mb", "chat_only": True},
                        {"reference": 3},
                    ],
                },
                {
                    "name": "office",
                    "state": "failed",
                    "tone": "warning",
                    "line": "office: could not list models\nat 127.0.0.1:9",
                    "rows": [],
                },
                {"name": "odd", "state": "exploded", "rows": "nope"},
                "not a group",
            ],
            "pinned": [
                {
                    "text": "Ollama is installed but not running. Start it with: ollama serve",
                    "command": "ollama serve",
                },
                {"text": ""},
            ],
            "roles": [
                {
                    "role": "helper",
                    "model": "vllm/coder",
                    "effort": "low",
                    "where": "vllm at http://127.0.0.1:8000/v1",
                },
                {"model": "x"},
            ],
            "status": [
                {"text": "Looking for model servers running on this computer…", "source": ""},
                {"text": "Asking vllm for its models…", "source": "vllm"},
            ],
            "filling": True,
        }
    )
    vllm, office, odd = menu["groups"]
    assert [row["reference"] for row in vllm["rows"]] == ["vllm/coder", "vllm/a\\x1b[31mb"]
    assert vllm["rows"][0]["context"] == 32768 and vllm["rows"][0]["cpu_share"] == 48
    assert vllm["rows"][1]["chat_only"] and not vllm["rows"][1]["in_use"]
    assert office["state"] == "failed" and "\n" not in office["line"]
    assert odd["state"] == "listed" and odd["rows"] == []
    assert menu["pinned"] == [
        {
            "text": "Ollama is installed but not running. Start it with: ollama serve",
            "command": "ollama serve",
        }
    ]
    # Each role with the server and address its requests go to, as the terminal shows it.
    assert menu["roles"] == [
        {
            "role": "helper",
            "model": "vllm/coder",
            "effort": "low",
            "where": "vllm at http://127.0.0.1:8000/v1",
        },
    ]
    assert menu["notes"] == ["Looking for model servers running on this computer…"]
    assert menu["filling"] is True and menu["current"] == "vllm/coder"
    assert menu_view(None)["groups"] == []


def test_connect_services_name_the_terminal_command_for_each():
    services = connect_services()
    assert services[0].command == "gearfifth connect anthropic"
    assert services[-1].command == "gearfifth connect"
    assert {"OpenRouter", "A model on this computer"} <= {row.label for row in services}


def test_session_rows_keep_this_folder_newest_first_with_safe_titles():
    data = json.loads(
        json.dumps(
            {
                "sessions": [
                    {
                        "id": "b",
                        "modified_ms": 2_000_000,
                        "workspace": "/work/project",
                        "tasks": 2,
                        "first_task": "\n  Fix the‮ failing   test\nmore",
                    },
                    {
                        "id": "a",
                        "modified_ms": 3_000_000,
                        "workspace": "/work/project",
                        "tasks": 0,
                        "first_task": None,
                    },
                    {"id": "c", "modified_ms": 9, "workspace": "/elsewhere", "tasks": 1},
                ]
            }
        )
    )
    rows = session_rows(data, Path("/work/project"), now=4_000)
    assert [row.id for row in rows] == ["a", "b"]
    assert rows[0].title == "(no tasks yet)"
    assert rows[1].title == "Fix the\\u{202e} failing test"
    assert rows[1].tasks == 2


def test_a_session_s_title_is_its_first_sentence_or_line_cut_at_a_word():
    long = (
        "Make the parser handle blank lines and add tests for empty input. Keep the old"
        " behaviour for None, do not touch the CLI."
    )
    assert task_title(long) == "Make the parser handle blank lines and add tests for empty input"
    # A dot inside a word does not end the sentence; a question keeps its mark.
    assert task_title("Change value.txt to new") == "Change value.txt to new"
    assert task_title("Why does it fail? It worked yesterday.") == "Why does it fail?"
    # The first line, when it ends before the first sentence does.
    assert task_title("Fix the parser\nand its tests. Then run them.") == "Fix the parser"
    # Still too long: cut at a word, with an ellipsis.
    words = "Rename the configuration loader and update every caller in the source and the tests"
    title = task_title(words + " and the documents too", limit=60)
    assert title.endswith("…") and len(title) <= 60
    assert words.startswith(title[:-1]) and words[len(title) - 1] == " "


def test_titles_times_and_context_labels():
    assert task_title("x" * 200).endswith("…") and len(task_title("x" * 200)) == 80
    now = time.time()
    assert relative_time(int(now * 1000), now) == "just now"
    assert relative_time(int((now - 300) * 1000), now) == "5 min ago"
    assert context_text(None, new_session=True) == "context: none yet"
    assert context_text({}, new_session=False) == "context: unknown"
    # The same words as the terminal's status line.
    assert context_text({"context_tokens": 1200, "context_window": 8000}, new_session=False) == (
        "1.2k of 8k tokens"
    )
    assert context_text({"context_tokens": 1200}, new_session=False) == "1.2k tokens"


class Clock:
    def __init__(self):
        self.now = 100.0

    def __call__(self):
        return self.now


def gate_and_keys(wait=0.6):
    clock = Clock()
    keys = InputTracker(clock)
    return clock, keys, AnswerGate(clock, wait=wait, tracker=keys)


def test_an_answer_needs_a_fresh_press_begun_after_the_wait():
    clock, keys, gate = gate_and_keys()
    keys.down("y")
    assert not gate.press("y")  # not shown yet
    keys.up("y")
    gate.shown()
    clock.now += 0.3
    keys.down("y")
    assert not gate.press("y") and gate.ignored
    keys.up("y")
    clock.now += 0.5  # 0.8 s after showing, but the early press started the wait again
    assert not gate.ready()
    clock.now += 0.2
    assert gate.ready()
    keys.down("y")
    assert gate.press("y")


def test_a_held_key_never_answers_even_when_its_repeats_are_not_marked():
    clock, keys, gate = gate_and_keys()
    keys.down("y")  # held from before the card
    gate.shown()
    clock.now += 2
    keys.down("y", repeat=True)
    assert not gate.press("y")
    keys.down("y")  # a second down with no up between, as some systems send repeats
    assert not gate.press("y")
    keys.up("y")
    keys.down("y")
    assert gate.press("y")


def test_time_while_hidden_or_minimised_does_not_count():
    clock, keys, gate = gate_and_keys()
    gate.shown()
    clock.now += 0.4
    gate.hidden()  # minimised
    clock.now += 5
    gate.shown()
    assert not gate.ready()
    clock.now += 0.61
    assert gate.ready()


def test_an_activation_without_a_press_counts_after_the_wait_unless_a_key_is_held():
    clock, keys, gate = gate_and_keys()
    gate.shown()
    assert not gate.activation()  # too early
    clock.now += 0.2
    keys.down("shift")
    clock.now += 0.7
    assert gate.ready()
    assert not gate.activation()  # held since before the wait ended
    keys.up("shift")
    assert gate.activation()
    keys.down("ctrl")  # pressed after the wait: not held since before it
    assert gate.activation()


def test_listing_the_folder_itself_is_said_in_words():
    from gearfifth.app.text import step_sentence

    assert step_sentence("list", ".", {"path": "."}, "done") == ("Listed", "the folder", False, "")
    assert step_sentence("list", "src", {"path": "src"}, "done")[1] == "src"
