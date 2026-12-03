import json

import pytest
from test_core import answer, call, setup
from test_teams import edits, workers

from gearfifth.protocol import GearFifthError


def task(name, path, **options):
    return {"name": name, "prompt": "Report your finding.", "files": [path], **options}


@pytest.mark.parametrize("present", [True, False])
async def test_silent_dependency_respects_the_parents_output_requirement(tmp_path, present):
    tasks = [
        task("review", "a", require_output=present),
        task("apply", "b", depends_on=["review"]),
    ]
    agent, parent, session, project, _ = setup(
        tmp_path,
        [call("team", {"tasks": tasks}), answer("Finished.")],
        teams={"enabled": True, "max_requests": 4},
    )
    (project / "a").write_text("reviewed")
    children = workers(agent, [call("read", {"path": "a"}), answer("  ")], [answer("Applied.")])
    try:
        await agent.run_task("Delegate the review before applying its result.")
        reply = next(
            b for b in parent.requests[1]["messages"][-1]["content"] if b["type"] == "tool_result"
        )
        status = agent.team_status(json.loads(reply["output"])["id"])
        review, apply = status["subagents"]
        if present:
            assert status["state"] == "failed"
            assert review["state"] == "failed" and "no report or file change" in review["error"]
            assert apply["state"] == "blocked" and apply["blocked_by"] == ["review"]
            assert not children[1].requests
        else:
            assert status["state"] == "ready"
            assert apply["state"] == "completed" and len(children[1].requests) == 1
        assert len(children[0].requests) == 2
        assert not (project / "b").exists()
    finally:
        agent.close()
        await agent.tools.close()
        session.close()


@pytest.mark.parametrize("revert", [True, False])
async def test_silent_worker_must_contribute_its_own_file_change(tmp_path, revert):
    agent, _, session, project, _ = setup(tmp_path, [], teams={"enabled": True})
    source = project / "a"
    source.write_text("original")
    child = [call("read", {"path": "a"})]
    if revert:
        child.append(call("edit", {"path": "a", "old": "draft", "new": "original"}))
    workers(agent, edits("a", "original", "draft"), child + [answer("")])
    try:
        outcome = await agent.run_team(
            [task("draft", "a"), task("review", "a", depends_on=["draft"], require_output=True)]
        )
        assert source.read_text() == "original"
        if revert:
            assert outcome["state"] == "ready" and outcome["changes"] == []
        else:
            assert outcome["state"] == "partial" and outcome["incomplete_subagents"] == ["review"]
            assert outcome["changes"][0]["subagents"] == ["draft"]
            await agent.integrate_team(outcome["id"])
            assert source.read_text() == "draft"
    finally:
        agent.close()
        await agent.tools.close()
        session.close()


async def test_required_output_can_be_a_new_empty_file_or_a_visible_unicode_report(tmp_path):
    agent, _, session, project, _ = setup(tmp_path, [], teams={"enabled": True, "max_subagents": 1})
    workers(
        agent,
        [call("write", {"path": "empty", "content": ""}), answer("")],
        [answer(" " * 2000 + "確認")],
    )
    try:
        outcome = await agent.run_team(
            [
                task("create", "empty", require_output=True),
                task("report", "log", require_output=True),
            ]
        )
        assert outcome["state"] == "ready"
        assert outcome["subagents"][1]["summary"] == "確認"
        assert [change["path"] for change in outcome["changes"]] == ["empty"]
        assert outcome["requests"] == 3 and not (project / "empty").exists()
    finally:
        agent.close()
        await agent.tools.close()
        session.close()


@pytest.mark.parametrize("invalid", [1, "true", None])
async def test_invalid_output_requirement_is_rejected_before_dispatch(tmp_path, invalid):
    agent, provider, session, _, _ = setup(tmp_path, [], teams={"enabled": True})
    try:
        before = list(session.events)
        with pytest.raises(GearFifthError, match="require_output must be a boolean"):
            await agent.run_team([task("review", "file", require_output=invalid)])
        assert not provider.requests and session.events == before
    finally:
        agent.close()
        await agent.tools.close()
        session.close()
