"""Docs mode in the app's controller: /docs typed in the message box turns it on
and off; the runtime's preview and its one question, the index made with progress,
and the numbered sources under an answer, from the line protocol's ``docs`` method
and the ``send`` report. No Qt here."""

from test_app_controller import App

from gearfifth.app.view_model import AssistantMessage, DocsOffer
from gearfifth.app.webstate import item_data

PREVIEW = {
    "indexed": False,
    "folder": "~/Documents/Manuals",
    "intro": [
        "Docs mode answers from the documents in ~/Documents/Manuals, with sources.",
        "It cannot change files, run commands or use the network.",
    ],
    "experimental": "Experimental: docs mode has not yet been measured on a set of real questions.",
    "found_line": "Found 5 documents (4 KB): 3 Markdown, 1 CSV, 1 text.",
    "left_out_line": "Left out 1: older Word format (.doc); save it as .docx to include it.",
    "search_line": "Search: keywords. For search by meaning, run an embedding model.",
    "question": "Make a private index in ~/.gearfifth/docs (about 77 KB)?",
    "choices": [
        {"answer": "yes", "key": "Enter", "label": "yes"},
        {"answer": "no", "key": "n", "label": "no"},
    ],
}


def step(method, params, *packets):
    return {
        "request": {"method": method, "params": params},
        "packets": list(packets),
        "used": False,
    }


def started(*steps):
    app = App("edit_approved")
    app.start()
    app.client.steps.extend(steps)
    return app


def test_the_preview_asks_the_runtime_s_question_and_makes_nothing_by_itself():
    app = started(step("docs", {"action": "preview"}, {"id": "$self", "result": PREVIEW}))
    assert app.type("/docs")
    assert app.client.sent("docs") == [{"action": "preview"}]
    assert {"text": "/docs"} not in app.client.sent("command")
    offer = app.items("docs")[0]
    assert isinstance(offer, DocsOffer) and offer.state == "asking"
    assert offer.facts[0].startswith("Found 5 documents") and offer.facts[1].startswith(
        "Left out 1"
    )
    assert (
        offer.question.startswith("Make a private index in")
        and offer.folder == "~/Documents/Manuals"
    )
    assert [choice["answer"] for choice in offer.choices] == ["yes", "no"]
    shown = item_data(offer)
    assert shown["kind"] == "docs" and shown["intro"][1].startswith("It cannot change files")
    app.controller.answer_docs("no")
    assert offer.state == "declined" and offer.result == "No index made; nothing was saved."
    assert app.client.sent("docs") == [{"action": "preview"}]


def test_yes_makes_the_index_with_progress_and_switches_to_docs_mode():
    progress = {"event": {"type": "docs_progress", "done": 3, "total": 5, "current": "manual.md"}}
    built = {
        "id": "$self",
        "result": {
            "mode": "docs",
            "line": "Read 5 documents · 96 passages in 0.2 s · you can ask now",
            "left_out_line": "",
        },
    }
    app = started(
        step("docs", {"action": "preview"}, {"id": "$self", "result": PREVIEW}),
        step("docs", {"action": "build"}),
    )
    assert app.type("/docs")
    app.controller.answer_docs("yes")
    offer = app.items("docs")[0]
    assert offer.state == "building" and app.controller.busy
    app.client.receive(progress)
    app.loop.run()
    assert offer.progress == "Reading 5 documents… 3/5 · manual.md"
    app.client.receive({**built, "id": app.client._ids["docs"]})
    app.loop.run()
    assert offer.state == "done" and offer.result.endswith("you can ask now")
    assert app.view.status.mode == "docs" and not app.controller.busy


def test_a_folder_with_an_index_switches_at_once_and_a_stopped_build_says_so():
    indexed = {
        "id": "$self",
        "result": {"indexed": True, "documents": 5, "passages": 96, "line": "x"},
    }
    on = {"id": "$self", "result": {"mode": "docs", "busy": False}}
    app = started(step("docs", {"action": "preview"}, indexed), step("docs", {"action": "on"}, on))
    assert app.type("/docs")
    assert app.client.sent("docs") == [{"action": "preview"}, {"action": "on"}]
    assert app.view.status.mode == "docs" and not app.client.sent("mode")
    stopped = started(
        step("docs", {"action": "preview"}, {"id": "$self", "result": PREVIEW}),
        step(
            "docs",
            {"action": "build"},
            {
                "id": "$self",
                "error": {"code": "cancelled", "message": "Stopped; no index was made."},
            },
        ),
    )
    assert stopped.type("/docs")
    stopped.controller.answer_docs("yes")
    stopped.loop.run()
    offer = stopped.items("docs")[0]
    assert offer.state == "stopped" and offer.result == "Stopped; no index was made."


def test_slash_docs_in_docs_mode_turns_it_off_and_no_mode_request_turns_it_on():
    off = {"id": "$self", "result": {"mode": "plan", "busy": False}}
    app = started(step("docs", {"action": "off"}, off))
    app.view.set_status(mode="docs")
    assert app.type("/docs")
    assert app.client.sent("docs") == [{"action": "off"}]
    assert {"text": "/docs"} not in app.client.sent("command")
    assert app.view.status.mode == "plan"
    # The mode menu's way into docs mode is gone: a mode request for it sends nothing.
    app.controller.set_mode("docs")
    app.loop.run()
    assert not app.client.sent("mode") and app.client.sent("docs") == [{"action": "off"}]


def test_the_leave_button_does_what_docs_off_does():
    off = {"id": "$self", "result": {"mode": "tdd", "busy": False}}
    app = started(step("docs", {"action": "off"}, off))
    app.view.set_status(mode="docs")
    app.controller.leave_docs()
    app.loop.run()
    assert app.client.sent("docs") == [{"action": "off"}] and not app.client.sent("mode")
    assert app.view.status.mode == "tdd"
    # Outside docs mode it asks for nothing.
    app.controller.leave_docs()
    app.loop.run()
    assert app.client.sent("docs") == [{"action": "off"}]


def test_an_answer_in_docs_mode_carries_its_numbered_sources():
    sources = {
        "cited": [
            {"n": 2, "file": "manual.md", "location": "Warranty"},
            {"n": 3, "file": "manual.md", "location": "Exclusions\nnext"},
        ],
        "unknown": [8],
        "passages": 3,
        "size": "216 bytes",
        "searched": ["warranty"],
        "lines": [],
    }
    report = {
        "stop": "completed",
        "final_text": "Two years [2], not limescale [3] [8?].",
        "docs_sources": sources,
        "changed_files": [],
    }
    app = started(
        step(
            "send",
            {"text": "How long is the warranty?"},
            {
                "event": {
                    "kind": {
                        "type": "assistant_delta",
                        "text": "Two years [2], not limescale [3] [8?].",
                    }
                }
            },
            {"id": "$self", "result": report},
        )
    )
    assert app.type("How long is the warranty?")
    answer = next(item for item in app.view.items if isinstance(item, AssistantMessage))
    assert answer.sources["cited"][1] == {
        "n": 3,
        "file": "manual.md",
        "location": "Exclusions\\nnext",
    }
    assert answer.sources["unknown"] == [8]
    assert answer.sources["note"] == "3 passages sent with the question (216 bytes)."
    assert item_data(answer)["sources"] == answer.sources
