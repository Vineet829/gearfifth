"""Resume recaps and fork notes come from saved events alone."""

import json

import pytest

from gearfifth.core.history import rebuild_conversation
from gearfifth.session_recap import fork_origin, recap, saved_tasks, task_title


def log(*kinds):
    return [{"seq": seq, "kind": kind} for seq, kind in enumerate(kinds, 1)]


def task(text):
    return {"type": "user_message", "text": text}


def ended(stop="completed"):
    return {"type": "turn_ended", "stop": stop}


def changed(*paths):
    return {"type": "tool_finished", "result": {"call_id": "c", "changed_paths": list(paths)}}


START = {"type": "session_started", "workspace": "/work"}


def test_recap_names_the_last_tasks_with_their_outcomes():
    events = log(
        START,
        task("Write the summary\nwith details on the second line"),
        changed("a.txt", "b.txt", "a.txt"),
        ended(),
        task("Rename the files"),
        ended("cancelled"),
        task("Check the totals"),
        changed("totals.csv"),
        ended("turn_limit"),
        task("Archive the old reports"),
        {"type": "session_resumed", "last_seq": 10, "partial_tail": False, "uncertain": []},
    )
    assert recap(events, width=80) == [
        "Earlier in this session (4 tasks; the last 3):",
        "  2. Rename the files · cancelled",
        "  3. Check the totals · stopped: turn limit · 1 file edited",
        "  4. Archive the old reports · not finished",
    ]
    assert recap(events, width=80, limit=5)[1] == ("  1. Write the summary · done · 2 files edited")


def test_recap_marks_undone_tasks_and_fits_long_titles():
    events = log(START, task("x" * 200), changed("a.txt"), ended())
    events.append({"seq": 5, "kind": {"type": "files_restored", "task": 2, "files": ["a.txt"]}})
    (heading, line) = recap(events, width=60)
    assert heading == "Earlier in this session (1 task):"
    assert line.endswith("… · done · 1 file edited · undone")
    assert len(line) <= 60


@pytest.mark.parametrize("rewound", [3, 2])
def test_recap_marks_rewound_tasks_as_the_conversation_leaves_them_out(rewound):
    """A task removed from the conversation is marked, like one whose files /undo restored."""
    events = log(
        START,
        task("Edit the file"),
        {
            "type": "tool_finished",
            "result": {
                "call_id": "c",
                "status": "success",
                "output": "Wrote a.txt",
                "changed_paths": ["a.txt"],
            },
        },
        ended(),
        {"type": "files_restored", "task": 2, "files": ["a.txt"]},
        task("Second task"),
        ended("model_error"),
        task("Last task"),
        ended(),
    )
    tasks = saved_tasks(events)
    seq = tasks[rewound - 1]["seq"]
    events.append({"seq": len(events) + 1, "kind": {"type": "conversation_rewound", "task": seq}})
    lines = recap(events, width=80)
    assert lines[1] == "  1. Edit the file · done · 1 file edited · undone"
    assert lines[3] == "  3. Last task · done · rewound"
    assert lines[2].endswith(" · rewound") is (rewound == 2)
    conversation = json.dumps(rebuild_conversation(events))
    for saved in saved_tasks(events):
        assert (saved["text"] in conversation) is not saved["rewound"], saved


def test_recap_is_empty_without_tasks_and_escapes_controls():
    assert recap(log(START)) == []
    assert task_title("\n  \x1b[2Jclear   screen\n", 40) == "\\x1b[2Jclear screen"
    assert task_title("   \n", 40) == "(empty task)"


@pytest.mark.parametrize(
    "boundary",
    [
        {"type": "conversation_compacted", "by": "user", "summary": "short"},
        {"type": "conversation_rewound", "task": 2},
        {"type": "session_forked", "from": "previous", "after_task": 2},
        {"type": "compaction_failed", "error": {"code": "cancelled"}},
    ],
)
def test_recap_shows_the_last_applicable_summary_failure_only(boundary):
    error = {"type": "compaction_failed", "error": {"code": "provider_auth", "message": "private"}}
    generic = {"type": "compaction_failed", "error": {"code": ["private"]}}
    history = (START, task("Save the notes"), ended(), error, generic)
    assert recap(log(*history))[-1] == "Conversation summary failed. Original messages were kept."
    assert not any("summary failed" in line for line in recap(log(*history, boundary)))


def test_task_numbers_count_every_task_as_fork_after_does():
    events = log(START, task("one"), ended(), task("two"), ended())
    assert [(t["number"], t["seq"], t["stop"]) for t in saved_tasks(events)] == [
        (1, 2, "completed"),
        (2, 4, "completed"),
    ]


def test_fork_origin_names_the_task_number_and_title():
    events = log(START, task("First task"), ended(), task("Second task: summarise notes"), ended())
    origin = {"type": "session_forked", "from": "20261120T160854Z-055df045", "after_task": 4}
    assert fork_origin(events, origin, width=120) == (
        'Forked from session 20261120T160854Z-055df045 after task 2 ("Second task: summarise notes").'
    )
    missing = {**origin, "after_task": 99}
    assert fork_origin(events, missing) == "Forked from session 20261120T160854Z-055df045."
