"""The transcript keeps each real helper action and one copy of its description."""

import io
import time

from test_core import answer, call, setup
from test_terminal_screen import drawn, screen_presenter

from gearfifth.activity import ActivityModel
from gearfifth.presentation import Presenter


async def test_real_helper_requests_keep_one_caption_and_each_child_action(tmp_path, monkeypatch):
    caption = "Review local notes"
    batch = [
        call("read", {"path": "guide.md"}, "first-read")[0],
        call("grep", {"pattern": "evidence", "path": "guide.md"}, "search")[0],
        *call("read", {"path": "guide.md"}, "second-read"),
    ]
    agent, _, session, work, _ = setup(
        tmp_path,
        [
            call("task", {"prompt": "Check the nested notes", "description": caption}, "parent"),
            batch,
            answer("The two notes agree."),
            answer("Helper inspection complete."),
        ],
        helper_requests=4,
        model_roles={"subagent": {"model": "test"}},
    )
    (work / "guide.md").write_text("evidence from the notes\n")
    presenter, conversation = screen_presenter(monkeypatch)
    output = io.StringIO()
    plain = Presenter(output=output)
    model = ActivityModel()

    def observe(event):
        if "kind" not in event:
            event = {"kind": event, "ts_ms": time.time_ns() // 1_000_000}
        model.feed(event)

    conversation.observe = observe

    # Exercise the same Presenter.event entry point on a full screen and a
    # redirected transcript, where the step heading only says "task".
    def sink(event):
        presenter.event(event)
        plain.event(event)

    agent.event_sink = sink
    try:
        report = await agent.run_task("Use a helper")
        assert report["stop"] == "completed"
        rows = drawn(conversation, 120)
        heading = "  ● Ran a subagent: " + caption
        assert [row for row in rows if caption in row] == [heading]
        assert sum(row.strip() == "Read guide.md" for row in rows) == 2
        assert sum(row.strip() == "Grep guide.md" for row in rows) == 1
        assert "Helper inspection complete." in "\n".join(rows)
        conversation.toggle_steps()
        assert "The two notes agree." in "\n".join(drawn(conversation, 120))
        assert output.getvalue().count(caption) == 1
        assert output.getvalue().count("Read guide.md") == 2
        timeline = model.snapshot_for_terminal(time.time_ns() // 1_000_000).timeline
        parent = next(row for row in timeline if row.step_ids == ("parent",))
        assert [p.label for p in parent.phases if p.label.startswith("Preparing")] == [
            "Preparing model request 1",
            "Preparing model request 2",
        ]
        assert {row.step_ids[0] for row in timeline if row.parent_call_id == "parent"} == {
            "first-read",
            "second-read",
            "search",
        }
    finally:
        agent.close()
        await agent.tools.close()
        session.close()


def test_only_numbered_preparation_captions_are_collapsed_and_only_within_their_parent():
    output = io.StringIO()
    presenter = Presenter(output=output)

    def prepare(parent, number, text):
        presenter.event(
            {
                "type": "helper_activity",
                "parent_call_id": parent,
                "request_number": number,
                "prepared_ms": number,
                "text": text,
            }
        )

    for parent in ("one", "two"):
        presenter.event(
            {"type": "tool_call_requested", "call": {"id": parent, "name": "task", "arguments": {}}}
        )
        prepare(parent, 1, "Profile context")
        prepare(parent, 2, "Profile  context")
    prepare("one", 3, "A changed caption")
    presenter.event(
        {
            "type": "helper_activity",
            "parent_call_id": "one",
            "child_call_id": "r",
            "text": "Profile context",
        }
    )
    presenter.event({"type": "helper_activity", "text": "Profile context"})
    assert [row.strip() for row in output.getvalue().splitlines()] == [
        "Profile context",
        "Profile context",
        "A changed caption",
        "Profile context",
        "Profile context",
    ]
