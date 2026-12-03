"""Exercise proposal ancestry through real worker runs and explicit integration."""

import pytest
from test_core import answer
from test_team_dependencies import task, team_setup
from test_teams import edits, workers

from gearfifth.protocol import GearFifthError


@pytest.mark.parametrize("revert_branch", [False, True])
async def test_diamond_keeps_inherited_outputs_and_refuses_divergent_reversion(
    tmp_path, revert_branch
):
    agent, _, session, workspace, _ = team_setup(tmp_path, max_workers=1)
    source = workspace / "a"
    source.write_text("original")
    responses = [
        edits("a", "original", "first"),
        edits("a", "first", "original") if revert_branch else [answer("Keep ancestor change")],
        [answer("Keep ancestor change")],
    ]
    if not revert_branch:
        responses.append(edits("a", "first", "final"))
    providers = workers(agent, *responses)
    try:
        result = await agent.run_team(
            [
                task("root", "a"),
                task("left", "a", depends_on=["root"]),
                task("right", "a", depends_on=["root"]),
                task("join", "a", depends_on=["left", "right"]),
            ]
        )
        assert source.read_text() == "original"
        manifest = agent.teams.store.load(result["id"])
        assert manifest["workers"][2]["proposals"], "Inherited no-op must retain its lineage"
        if revert_branch:
            assert result["state"] == "conflicted" and result["conflicts"] == ["a"]
            assert result["subagents"][3]["state"] == "blocked"
            assert sum(len(provider.requests) for provider in providers) == 7
            with pytest.raises(GearFifthError, match="conflict-free"):
                await agent.integrate_team(result["id"])
            assert source.read_text() == "original"
        else:
            assert result["state"] == "ready" and not result["conflicts"]
            assert result["changes"][0]["subagents"] == ["join"]
            assert sum(len(provider.requests) for provider in providers) == 8
            integrated = await agent.integrate_team(result["id"])
            assert integrated["state"] == "integrated" and source.read_text() == "final"
            assert (await agent.undo())["restored"] == [str(source)]
            assert source.read_text() == "original"
    finally:
        agent.close()
        session.close()


async def test_transitive_handoff_retains_reversion_through_an_unchanged_descendant(tmp_path):
    agent, _, session, workspace, _ = team_setup(tmp_path)
    source = workspace / "a"
    source.write_text("original")
    workers(
        agent,
        edits("a", "original", "first"),
        edits("a", "first", "original"),
        [answer("Keep the reverted version")],
    )
    try:
        result = await agent.run_team(
            [
                task("root", "a"),
                task("middle", "a", depends_on=["root"]),
                task("leaf", "a", depends_on=["middle"]),
            ]
        )
        assert result["state"] == "ready" and result["changes"] == []
        manifest = agent.teams.store.load(result["id"])
        leaf = manifest["workers"][2]
        assert leaf["inherited"]["a"]["workers"] == ["middle"]
        assert leaf["proposals"][0]["base"] == leaf["proposals"][0]["after"]
        checkpoints = sum(event["kind"]["type"] == "checkpoint_saved" for event in session.events)
        assert (await agent.integrate_team(result["id"]))["state"] == "integrated"
        assert (
            sum(event["kind"]["type"] == "checkpoint_saved" for event in session.events)
            == checkpoints
        )
        assert source.read_text() == "original"
    finally:
        agent.close()
        session.close()
