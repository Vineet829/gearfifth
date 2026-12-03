"""Specialists share the helper's limits without sharing instructions or notes."""

import asyncio
import io
import json
from types import SimpleNamespace

import pytest
from test_core import answer, call, setup

from gearfifth.agent_profiles import ProfileCatalogue
from gearfifth.commands import SessionCommands
from gearfifth.memory import MemoryStore
from gearfifth.presentation import Presenter
from gearfifth.protocol import GearFifthError
from gearfifth.runtime import RuntimeFactories, open_runtime
from gearfifth.session import Session


def profile(root, name="auditor", **values):
    directory = root / ".gearfifth/agents"
    directory.mkdir(parents=True, exist_ok=True)
    values = {
        "description": "Find evidence for an audit",
        "instructions": "PRIVATE_SPECIALIST_INSTRUCTIONS: cite exact evidence.",
        "tools": ["read", "grep"],
        "max_requests": 4,
        "memory": True,
        **values,
    }
    path = directory / f"{name}.toml"
    path.write_text("\n".join(f"{key} = {json.dumps(value)}" for key, value in values.items()))
    return path


def catalogue(tmp_path):
    home, work = tmp_path / "home", tmp_path / "work"
    home.mkdir()
    work.mkdir()
    return home, work, ProfileCatalogue(work, home)


def test_catalogue_precedence_refresh_and_stale_definition(tmp_path):
    home, work, profiles = catalogue(tmp_path)
    profile(home, instructions="Personal instructions")
    path = profile(work)
    profiles.reload()
    selected = profiles.select("auditor")
    assert selected.scope == "project"
    page = json.loads(profiles.page())
    assert page["profiles"][0]["name"] == "auditor"
    assert "PRIVATE_SPECIALIST_INSTRUCTIONS" not in json.dumps(page)
    path.write_text(path.read_text().replace("exact evidence", "current source lines"))
    with pytest.raises(GearFifthError, match="reload"):
        profiles.select("auditor")
    profiles.reload()
    assert "current source lines" in profiles.select("auditor").instructions
    path.unlink()
    profiles.reload()
    assert profiles.select("auditor").scope == "user"


def test_a_project_profile_with_the_name_of_yours_is_used_with_a_warning(tmp_path):
    home, work, profiles = catalogue(tmp_path)
    profile(home)
    profile(home, "reviewer")
    profile(work)
    profile(work, "tester")
    profiles.reload()
    assert profiles.select("auditor").scope == "project"
    assert profiles.warnings == [
        "Project profile auditor used instead of your own profile with that name"
    ]
    assert profiles.status()["warnings"] == profiles.warnings
    # Only a project profile that is used says so; a broken one says why it was skipped.
    profile(work, max_requests=13)
    profiles.reload()
    assert [warning.split(":")[0] for warning in profiles.warnings] == [
        f"Skipped profile {work / '.gearfifth/agents/auditor.toml'}"
    ]
    # In your home folder, the project's profiles are your own files.
    assert ProfileCatalogue(home, home).warnings == []


@pytest.mark.parametrize(
    "values",
    [
        {"tools": ["shell"]},
        {"tools": ["read", "read"]},
        {"tools": "read"},
        {"max_requests": True},
        {"max_requests": 13},
        {"memory": "yes"},
        {"instructions": "x" * (16 * 1024)},
        {"model": "another-provider"},
        {"hooks": "run me"},
    ],
)
def test_invalid_project_profile_cannot_fall_back_to_user_profile(tmp_path, values):
    home, work, profiles = catalogue(tmp_path)
    profile(home)
    profile(work, **values)
    profiles.reload()
    assert not profiles.profiles
    assert profiles.warnings


def test_profile_symlinks_and_directory_aliases_are_rejected(tmp_path):
    home, work, profiles = catalogue(tmp_path)
    outside = profile(home)
    directory = work / ".gearfifth/agents"
    directory.mkdir(parents=True)
    (directory / "auditor.toml").symlink_to(outside)
    profiles.reload()
    assert not profiles.profiles
    (directory / "auditor.toml").unlink()
    directory.rmdir()
    directory.symlink_to(outside.parent)
    profiles.reload()
    assert not profiles.profiles
    assert profiles.warnings


def test_catalogue_paging_bounds_and_invalid_arguments(tmp_path):
    home, work, profiles = catalogue(tmp_path)
    for index in range(12):
        profile(work, f"agent-{index:02}")
    profiles.reload()
    names, cursor = [], 0
    while cursor is not None:
        text = profiles.page(cursor=cursor, limit=3, budget=900)
        assert len(text.encode()) <= 900
        page = json.loads(text)
        names.extend(row["name"] for row in page["profiles"])
        cursor = page["next_cursor"]
    assert names == sorted(profiles.profiles)
    for kwargs in ({"limit": 0}, {"cursor": -1}, {"cursor": True}, {"budget": 5}):
        with pytest.raises(GearFifthError):
            profiles.page(**kwargs)


def test_memory_is_separate_by_profile_scope_and_workspace(tmp_path):
    home, work, profiles = catalogue(tmp_path)
    profile(home)
    profile(work, "other")
    profiles.reload()
    user_store = profiles.memory("auditor")
    note = user_store.remember("Release Tuesday")
    user_store.replace(note["id"], note["revision"], "Release Wednesday")
    assert not profiles.memory("other").entries()
    assert not MemoryStore(home, work).entries()
    profile(work)
    profiles.reload()
    assert not profiles.memory("auditor").entries()
    (work / ".gearfifth/agents/auditor.toml").unlink()
    profiles.reload()
    entry = profiles.memory("auditor").get(note["id"])
    assert entry["text"] == "Release Wednesday"
    other_work = tmp_path / "another"
    other_work.mkdir()
    assert not ProfileCatalogue(other_work, home).memory("auditor").entries()
    profiles.memory("auditor").forget(entry["id"], entry["revision"])
    assert not profiles.memory("auditor").entries()


async def test_named_helper_uses_only_selected_profile_and_current_notes(tmp_path):
    replies = [
        call("agents", {}),
        call("task", {"profile": "auditor", "prompt": "Find release day"}),
        call("memory", {"id": 1}),
        call("read", {"path": "release.txt"}),
        answer("Release Wednesday, documented in release.txt:1"),
        answer("Verified release day"),
    ]
    agent, provider, session, work, _ = setup(tmp_path, replies, helper_requests=6)
    profile(work)
    profile(work, "other", instructions="UNRELATED_SPECIALIST")
    agent.profiles.reload()
    note = agent.profiles.memory("auditor").remember("OLD_RELEASE_DAY")
    agent.profiles.memory("auditor").replace(note["id"], 1, "CURRENT_RELEASE_DAY Wednesday")
    agent.profiles.memory("other").remember("UNRELATED_NOTE")
    (work / "release.txt").write_text("Release Wednesday")
    try:
        report = await agent.run_task("Ask the auditor for release evidence")
        assert report["stop"] == "completed"
        assert report["model_calls"] == 6
        assert report["usage"]["input_tokens"] == 480
        helpers = provider.requests[2:5]
        assert all("PRIVATE_SPECIALIST_INSTRUCTIONS" in r["system"] for r in helpers)
        assert {t["name"] for t in helpers[0]["tools"]} == {"read", "grep", "memory"}
        assert "CURRENT_RELEASE_DAY" in json.dumps(helpers[-1])
        assert "OLD_RELEASE_DAY" not in json.dumps(provider.requests)
        assert "UNRELATED_SPECIALIST" not in json.dumps(provider.requests)
        assert "UNRELATED_NOTE" not in json.dumps(provider.requests)
        for request in (provider.requests[0], provider.requests[1], provider.requests[-1]):
            assert "PRIVATE_SPECIALIST_INSTRUCTIONS" not in json.dumps(request)
            assert "CURRENT_RELEASE_DAY" not in json.dumps(request)
        finished = [e["kind"] for e in session.events if e["kind"]["type"] == "helper_finished"]
        assert finished[0]["profile"]["sha256"] == agent.profiles.select("auditor").sha256
        assert finished[0]["requests"] == 3
        assert str(work / "release.txt") not in agent.tools.reads
    finally:
        agent.close()
        await agent.tools.close()
        session.close()


async def test_profile_restrictions_and_parent_denials_apply_to_unoffered_calls(tmp_path):
    replies = [
        call("task", {"profile": "auditor", "prompt": "Try blocked tools"}),
        call("write", {"path": "forbidden", "content": "x"}),
        call("read", {"path": "source"}),
        answer("No evidence"),
        answer("Done"),
    ]
    agent, provider, session, work, _ = setup(tmp_path, replies, helper_requests=5)
    profile(work, tools=["read"])
    agent.profiles.reload()
    agent.policy.set_denied_tools({"read", "memory"})
    try:
        assert (await agent.run_task("Audit"))["stop"] == "completed"
        assert provider.requests[1]["tools"] == []
        errors = [
            block
            for msg in provider.requests[3]["messages"]
            for block in msg["content"]
            if block["type"] == "tool_result"
        ]
        assert len(errors) == 2 and all(block["is_error"] for block in errors)
        assert not (work / "forbidden").exists()
    finally:
        agent.close()
        await agent.tools.close()
        session.close()


async def test_profile_request_limit_reserves_parent_reply(tmp_path):
    agent, provider, session, work, _ = setup(
        tmp_path,
        [
            call("task", {"profile": "auditor", "prompt": "Read"}),
            call("read", {"path": "source"}),
            answer("Cannot finish"),
        ],
        helper_requests=6,
    )
    profile(work, max_requests=1)
    agent.profiles.reload()
    try:
        report = await agent.run_task("Audit")
        assert report["model_calls"] == 3
        assert "all allowed requests" in json.dumps(provider.requests[-1])
        assert not agent.tools.reads
    finally:
        agent.close()
        await agent.tools.close()
        session.close()


async def test_local_profile_commands_manage_notes_without_model_requests(tmp_path):
    agent, provider, session, work, _ = setup(tmp_path, [])
    profile(work)
    ui = SessionCommands(
        agent,
        agent.config,
        agent.tools,
        session,
        Presenter(output=io.StringIO()),
        SimpleNamespace(mode="build", active_cancel=None),
        MemoryStore(tmp_path / "home", work),
    )
    shown = []
    ui.show = shown.append
    try:
        for text in (
            "/agents reload",
            "/agents",
            "/agents show auditor",
            "/agents memory auditor add Release Tuesday",
            "/agents memory auditor set 1 Release Wednesday",
            "/agents memory auditor show 1",
        ):
            assert await ui.run(text)
        assert shown[-1]["text"] == "Release Wednesday"
        assert await ui.run("/agents memory auditor forget 1")
        assert not agent.profiles.memory("auditor").entries()
        assert not provider.requests
        assert "agents" not in {spec["name"] for spec in agent.tool_specs()}
    finally:
        agent.close()
        await agent.tools.close()
        session.close()


@pytest.mark.parametrize("mode", ["plan", "build", "tdd"])
async def test_profiles_cannot_expand_mode_or_selected_tools(tmp_path, mode):
    agent, provider, session, work, _ = setup(
        tmp_path,
        [
            call("task", {"profile": "auditor", "prompt": "Try file tools"}),
            call("read", {"path": "evidence"}),
            call("write", {"path": "forbidden", "content": "x"}),
            answer("No permission"),
            answer("Done"),
        ],
        mode=mode,
        helper_requests=4,
    )
    profile(work, tools=[], memory=False)
    agent.profiles.reload()
    (work / "evidence").write_text("NOT_FOR_THIS_SPECIALIST")
    try:
        await agent.run_task("Use auditor")
        assert provider.requests[1]["tools"] == []
        assert "NOT_FOR_THIS_SPECIALIST" not in json.dumps(provider.requests)
        assert not (work / "forbidden").exists()
        assert agent.mode == mode
    finally:
        agent.close()
        await agent.tools.close()
        session.close()


async def test_changed_profile_is_rejected_before_spending_helper_request(tmp_path):
    agent, provider, session, work, _ = setup(
        tmp_path,
        [call("task", {"profile": "auditor", "prompt": "Audit"}), answer()],
        helper_requests=4,
    )
    path = profile(work)
    agent.profiles.reload()
    path.write_text(path.read_text().replace("cite exact evidence", "new instructions"))
    try:
        report = await agent.run_task("Audit")
        assert report["model_calls"] == 2
        assert "definition changed" in json.dumps(provider.requests[-1])
        assert "new instructions" not in json.dumps(provider.requests)
    finally:
        agent.close()
        await agent.tools.close()
        session.close()


async def test_cancelling_a_specialist_retains_partial_usage_and_notes(tmp_path):
    agent, _, session, work, _ = setup(tmp_path, [], helper_requests=4)
    profile(work)
    agent.profiles.reload()
    agent.profiles.memory("auditor").remember("Keep this note")
    entered, stopped = asyncio.Event(), asyncio.Event()

    class BlockingProvider:
        def __init__(self):
            self.calls = 0

        def info(self):
            return {"provider": "scripted", "model": "test"}

        def capabilities(self):
            return {"tool_calls": True}

        async def stream(self, request, cancel):
            self.calls += 1
            if self.calls == 1:
                for event in call("task", {"profile": "auditor", "prompt": "Audit"}):
                    yield event
            else:
                yield {"type": "usage", "usage": {"input_tokens": 7}}
                entered.set()
                await cancel.wait()
                raise GearFifthError("cancelled", "Stopped specialist")

    agent.provider = provider = BlockingProvider()
    running = asyncio.create_task(agent.run_task("Audit", cancel=stopped))
    try:
        await asyncio.wait_for(entered.wait(), 2)
        stopped.set()
        report = await asyncio.wait_for(running, 2)
        assert report["stop"] == "cancelled"
        assert report["model_calls"] == provider.calls == 2
        assert report["usage"]["input_tokens"] == 87
        assert report["usage"]["coverage"]["incomplete_attempts"] == 1
        assert agent.profiles.memory("auditor").get(1)["text"] == "Keep this note"
    finally:
        stopped.set()
        await asyncio.gather(running, return_exceptions=True)
        agent.close()
        await agent.tools.close()
        session.close()


async def test_runtime_resume_reloads_profiles_and_current_memory(tmp_path):
    from gearfifth.config import default_config
    from gearfifth.providers.scripted import ScriptedProvider, text_reply, tool_reply

    home, work, _ = catalogue(tmp_path)
    profile(work)
    config = default_config()
    config.update(helper_requests=4)
    config["model"] = {"provider": "scripted", "model": "fixture"}
    provider = ScriptedProvider(
        [
            tool_reply("h", "task", {"profile": "auditor", "prompt": "Check notes"}),
            tool_reply("m", "memory", {"id": 1}),
            text_reply("Read updated note"),
            text_reply("Done"),
        ]
    )
    factory = RuntimeFactories(provider=lambda *args, **kwargs: provider)
    runtime = await open_runtime(config, work, home=home, factories=factory)
    identifier = runtime.session.id
    runtime.agent.profiles.memory("auditor").remember("Initial note")
    await runtime.close()
    runtime = await open_runtime(
        config, work, home=home, factories=factory, action="resume", session_id=identifier
    )
    try:
        runtime.agent.profiles.memory("auditor").replace(1, 1, "Corrected after reopening")
        report = await runtime.send("Use auditor")
        assert report["stop"] == "completed"
        assert "Corrected after reopening" in json.dumps(provider.requests()[2])
    finally:
        await runtime.close()
    with Session(home / ".gearfifth/sessions", identifier, resume=True) as saved:
        finished = [row["kind"] for row in saved.events if row["kind"]["type"] == "helper_finished"]
        assert finished[0]["profile"]["name"] == "auditor"


async def test_a_session_start_says_what_profiles_the_project_gives(tmp_path):
    from gearfifth.config import default_config
    from gearfifth.providers.scripted import ScriptedProvider

    home, work, _ = catalogue(tmp_path)
    profile(home)
    profile(work)
    profile(work, "tester")
    (work / "AGENTS.md").write_text("Use tabs.\n")
    skill = work / ".gearfifth/skills/deploy"
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_text("---\nname: deploy\ndescription: d\n---\nbody")
    config = default_config()
    config["model"] = {"provider": "scripted", "model": "fixture"}
    factory = RuntimeFactories(provider=lambda *args, **kwargs: ScriptedProvider([]))
    runtime = await open_runtime(config, work, home=home, factories=factory)
    try:
        assert runtime.notices == [
            "From this project: AGENTS.md, 1 skill and 2 custom subagents, text for the model that "
            "grants no permission (/status lists skills)"
        ]
        shadowed = "Project profile auditor used instead of your own profile with that name"
        assert runtime.warnings.count(shadowed) == 1
    finally:
        await runtime.close()
    # In your home folder its .gearfifth is yours: nothing comes from a project.
    (home / ".gearfifth/skills").mkdir()
    skill.rename(home / ".gearfifth/skills/deploy")
    runtime = await open_runtime(config, home, home=home, factories=factory)
    try:
        assert runtime.notices == []
        assert not [line for line in runtime.warnings if line.startswith("Project ")]
    finally:
        await runtime.close()


def test_namespace_integrity_and_disabled_memory(tmp_path):
    home, work, profiles = catalogue(tmp_path)
    profile(work)
    profile(work, "other")
    profile(work, "disabled", memory=False)
    profiles.reload()
    first, second = profiles.memory("auditor"), profiles.memory("other")
    first.remember("First specialist's note")
    second.remember("Second specialist's note")
    (second.root / "memory.json").write_bytes((first.root / "memory.json").read_bytes())
    with pytest.raises(GearFifthError, match="integrity"):
        second.entries()
    with pytest.raises(GearFifthError, match="disabled"):
        profiles.memory("disabled")


def test_profile_notes_get_the_check_against_a_newer_correction(tmp_path):
    """/agents memory looks a note up just before changing it, as /memory does (B7-4)."""
    home, work, profiles = catalogue(tmp_path)
    profile(home)
    profiles.reload()
    assert profiles.memory("auditor") is profiles.memory("auditor")
    note = profiles.memory("auditor").remember("Release Tuesday")
    profiles.memory("auditor").get(note["id"])  # /agents memory auditor show 1
    elsewhere = ProfileCatalogue(work, home)  # another session in this folder
    elsewhere.memory("auditor").replace(note["id"], 1, "Release moved to Wednesday")
    entry = profiles.memory("auditor").get(note["id"])  # the command's own lookup
    with pytest.raises(GearFifthError, match="changed since it was last shown here"):
        profiles.memory("auditor").replace(entry["id"], entry["revision"], "Release Tuesday")
    assert elsewhere.memory("auditor").get(note["id"])["text"] == "Release moved to Wednesday"
    profiles.reload()  # the same profile after a reload keeps what was shown
    assert profiles.memory("auditor").get(note["id"])["revision"] == 2
