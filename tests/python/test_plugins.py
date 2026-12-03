"""Local plugin review, lifecycle, isolation and existing execution boundaries."""

import json
import os
import subprocess
import sys

import pytest

from gearfifth.config import default_config
from gearfifth.execution.storage import lock_file, save_json
from gearfifth.plugin_commands import run_plugin_command
from gearfifth.plugin_package import LEGACY_MANIFEST, MANIFEST, digest
from gearfifth.plugins import PluginSnapshot, PluginStore
from gearfifth.protocol import GearFifthError
from gearfifth.providers.scripted import ScriptedProvider, text_reply, tool_reply
from gearfifth.runtime import RuntimeFactories, open_runtime


def bundle(root, *, version="1.0.0", **patch):
    root.mkdir(parents=True, exist_ok=True)
    manifest = {
        "schema": 1,
        "name": "audit-kit",
        "version": version,
        "description": "Reusable document auditing",
        "capabilities": ["skills", "agents", "mcp"],
        "skills": ["skills/check/SKILL.md"],
        "agents": ["agents/auditor.toml"],
        "mcp_servers": {
            "records": {"command": "fixture-mcp", "args": [], "allowed_tools": ["lookup"]}
        },
        **patch,
    }
    (root / "gearfifth-plugin.json").write_text(json.dumps(manifest))
    (root / "skills/check").mkdir(parents=True, exist_ok=True)
    (root / "skills/check/SKILL.md").write_text(
        "---\nname: check\ndescription: Check document evidence\n---\nPRIVATE_SKILL_BODY: read current evidence."
    )
    (root / "agents").mkdir(exist_ok=True)
    (root / "agents/auditor.toml").write_text(
        'description="Audit source evidence"\ninstructions="PRIVATE_AGENT_BODY: cite current evidence"\ntools=["read"]\nmax_requests=3\nmemory=true\n'
    )
    return root


@pytest.fixture
def paths(tmp_path):
    home, work = tmp_path / "home", tmp_path / "work"
    home.mkdir()
    work.mkdir()
    return home, work, bundle(tmp_path / "bundle")


def test_review_install_enable_upgrade_disable_remove_are_digest_bound(paths):
    home, work, source = paths
    store = PluginStore(home, work)
    review = store.review(source)
    assert review["capabilities"] == ["agents", "mcp", "skills"]
    assert review["mcp_servers"]["plugin_audit-kit__records"]["command"] == "fixture-mcp"
    assert not store.root.exists(), "Review must not create state or execute a plugin"
    with pytest.raises(GearFifthError, match="digest"):
        store.install(source, "0" * 64)
    store.install(source, review["sha256"])
    assert store.status()["plugins"][0]["enabled"] is False
    assert not PluginSnapshot(store).skills
    store.enable("audit-kit", review["sha256"])
    snapshot = PluginSnapshot(store)
    assert snapshot.skills[0]["name"] == "audit-kit:check"
    assert snapshot.profiles[0].name == "audit-kit:auditor"
    snapshot.check_server("plugin_audit-kit__records")
    bundle(source, version="1.1.0")
    newer = store.review(source)
    store.install(source, newer["sha256"], upgrade=True)
    assert store.status()["plugins"][0]["enabled"] is False
    with pytest.raises(GearFifthError, match="disabled|changed"):
        snapshot.check_server("plugin_audit-kit__records")
    with pytest.raises(GearFifthError, match="digest"):
        store.enable("audit-kit", review["sha256"])
    store.enable("audit-kit", newer["sha256"])
    current = PluginSnapshot(store)
    store.disable("audit-kit")
    with pytest.raises(GearFifthError, match="disabled|changed"):
        current.check_profile(current.profiles[0])
    store.remove("audit-kit")
    assert store.status()["plugins"] == []


def test_a_snapshot_installed_before_the_rename_stays_installed_and_enabled(paths):
    home, work, source = paths
    store = PluginStore(home, work)
    current = store.review(source)["sha256"]
    store.install(source, current)
    # Store the same files as builds before the rename did: the manifest under its
    # earlier name, which the reviewed digest covers.
    stored = json.loads((store.root / "packages" / f"{current}.json").read_text())["files"]
    files = {LEGACY_MANIFEST if path == MANIFEST else path: text for path, text in stored.items()}
    earlier = digest(files)
    save_json(store.root / "packages" / f"{earlier}.json", {"schema": 1, "files": files})
    (store.root / "packages" / f"{current}.json").unlink()
    save_json(
        store.root / "state.json",
        {
            "schema": 1,
            "workspace": store.scope,
            "plugins": {"audit-kit": {"version": "1.0.0", "sha256": earlier, "enabled": True}},
        },
    )
    shown = store.show("audit-kit")
    assert shown["enabled"] is True and shown["sha256"] == earlier
    assert LEGACY_MANIFEST in {item["path"] for item in shown["files"]}
    assert PluginSnapshot(store).skills[0]["name"] == "audit-kit:check"
    store.disable("audit-kit")
    store.enable("audit-kit", earlier)
    # A new installation writes the current manifest name.
    store.remove("audit-kit")
    store.install(source, current)
    assert (
        MANIFEST in json.loads((store.root / "packages" / f"{current}.json").read_text())["files"]
    )


def test_source_changes_cannot_replace_reviewed_or_installed_content(paths):
    home, work, source = paths
    store = PluginStore(home, work)
    review = store.review(source)
    skill = source / "skills/check/SKILL.md"
    skill.write_text(skill.read_text().replace("PRIVATE_SKILL_BODY", "CHANGED_BODY"))
    with pytest.raises(GearFifthError, match="digest"):
        store.install(source, review["sha256"])
    review = store.review(source)
    store.install(source, review["sha256"])
    skill.unlink()
    store.enable("audit-kit", review["sha256"])
    snapshot = PluginSnapshot(store)
    assert "CHANGED_BODY" in snapshot.skills[0]["body"]
    assert not snapshot.warnings


@pytest.mark.parametrize(
    "patch",
    [
        {"hooks": {"before_tool": "execute me"}},
        {"schema": True},
        {"schema": 2},
        {"name": "../outside"},
        {"version": "latest"},
        {"capabilities": ["skills"]},
        {"skills": ["../outside/SKILL.md"]},
        {"skills": ["/tmp/SKILL.md"]},
        {"agents": ["agents/auditor.toml", "agents/auditor.toml"]},
        {"mcp_servers": {"records": {"url": "https://user:secret@example.com"}}},
    ],
)
def test_invalid_manifest_has_no_install_side_effects(paths, patch):
    home, work, source = paths
    bundle(source, **patch)
    store = PluginStore(home, work)
    with pytest.raises(GearFifthError):
        store.review(source)
    assert not store.root.exists()


@pytest.mark.parametrize("command", ["./run.sh", "bin/records", "~/bin/records"])
def test_a_plugin_server_command_that_would_run_a_project_file_is_refused(paths, command):
    """A relative command starts from the workspace: the project would choose the file."""
    home, work, source = paths
    bundle(source, mcp_servers={"records": {"command": command}})
    store = PluginStore(home, work)
    with pytest.raises(GearFifthError, match="Plugin MCP server records command"):
        store.review(source)
    assert not store.root.exists()


@pytest.mark.parametrize("kind", ["file_symlink", "directory_symlink", "hardlink", "fifo"])
def test_linked_and_nonregular_package_resources_are_refused(paths, tmp_path, kind):
    home, work, source = paths
    resource = source / "agents/auditor.toml"
    outside = tmp_path / "outside"
    resource.rename(outside)
    if kind == "file_symlink":
        resource.symlink_to(outside)
    elif kind == "directory_symlink":
        resource.parent.rmdir()
        directory = tmp_path / "external-agents"
        directory.mkdir()
        outside.rename(directory / "auditor.toml")
        resource.parent.symlink_to(directory)
    elif kind == "hardlink":
        os.link(outside, resource)
    else:
        os.mkfifo(resource)
    with pytest.raises(GearFifthError):
        PluginStore(home, work).review(source)


def test_workspace_scope_corrupt_snapshot_and_rollback(paths, tmp_path):
    home, work, source = paths
    store = PluginStore(home, work)
    review = store.review(source)
    store.install(source, review["sha256"])
    store.enable("audit-kit", review["sha256"])
    other = tmp_path / "other"
    other.mkdir()
    assert not PluginSnapshot(PluginStore(home, other)).skills
    snapshot = PluginSnapshot(store)
    path = store.root / "packages" / (review["sha256"] + ".json")
    data = json.loads(path.read_text())
    data["files"]["skills/check/SKILL.md"] += "\nTAMPERED"
    path.write_text(json.dumps(data))
    with pytest.raises(GearFifthError, match="integrity"):
        snapshot.check_skill(snapshot.skills[0])
    assert not PluginSnapshot(store).skills
    assert PluginSnapshot(store).warnings
    # Removal remains available when the installed files are damaged.
    store.remove("audit-kit")
    assert store.status()["plugins"] == []
    newer = bundle(source, version="2.0.0")
    review = store.review(newer)
    store.install(newer, review["sha256"])
    older = bundle(source, version="1.0.0")
    with pytest.raises(GearFifthError, match="newer"):
        store.install(older, store.review(older)["sha256"], upgrade=True)


def test_shell_commands_work_with_invalid_model_config_without_creating_sessions(paths):
    home, work, source = paths
    (home / ".gearfifth").mkdir(mode=0o700)
    (home / ".gearfifth/config.json").write_text("invalid model configuration")
    moved = source.with_name("bundle with spaces")
    source.rename(moved)

    def invoke(*words, expected=0):
        result = subprocess.run(
            [sys.executable, "-m", "gearfifth", "plugins", *words, "--json"],
            cwd=work,
            env={**os.environ, "HOME": str(home), "TERM": "dumb"},
            input="",
            capture_output=True,
            text=True,
            timeout=10,
        )
        assert result.returncode == expected, result.stderr
        return json.loads(result.stdout if expected == 0 else result.stderr)

    review = invoke("inspect", str(moved))
    assert invoke("install", str(moved), review["sha256"])["enabled"] is False
    assert invoke("show", "audit-kit")["sha256"] == review["sha256"]
    assert "PRIVATE_SKILL_BODY" in invoke("read", "audit-kit", "skills/check/SKILL.md")["text"]
    invoke("enable", "audit-kit", review["sha256"])
    assert invoke()["plugins"][0]["enabled"] is True
    assert (
        invoke("remove", "audit-kit", "extra", expected=2)["error"]["code"] == "invalid_arguments"
    )
    assert invoke("disable", "audit-kit")["state"] == "disabled"
    assert invoke("remove", "audit-kit")["state"] == "removed"
    assert invoke()["plugins"] == []
    assert not (home / ".gearfifth/sessions").exists()


def test_read_pages_preserve_utf8_and_command_errors_do_not_mutate_selection(paths):
    home, work, source = paths
    skill = source / "skills/check/SKILL.md"
    skill.write_text(skill.read_text() + "🎨" * 2000)
    store = PluginStore(home, work)
    sha = store.review(source)["sha256"]
    store.install(source, sha)
    offset, parts = 0, []
    while offset is not None:
        row = run_plugin_command(store, ["read", "audit-kit", "skills/check/SKILL.md", str(offset)])
        parts.append(row["text"])
        offset = row["next_offset"]
    assert "".join(parts) == skill.read_text()
    before = store.status()
    for words in (
        ["enable", "audit-kit"],
        ["remove", "audit-kit", "extra"],
        ["read", "audit-kit", "../outside"],
        ["read", "audit-kit", "skills/check/SKILL.md", "-1"],
        ["read", "audit-kit", "skills/check/SKILL.md", "NaN"],
    ):
        with pytest.raises(GearFifthError):
            run_plugin_command(store, words)
        assert store.status() == before
    mid_character = len(skill.read_text().split("🎨")[0].encode()) + 1
    with pytest.raises(GearFifthError, match="UTF-8 boundary"):
        store.read("audit-kit", "skills/check/SKILL.md", mid_character)


def test_failed_upgrade_and_concurrent_mutation_keep_previous_selection(paths, monkeypatch):
    import gearfifth.plugins as implementation

    home, work, source = paths
    store = PluginStore(home, work)
    sha = store.review(source)["sha256"]
    store.install(source, sha)
    store.enable("audit-kit", sha)
    before = store.status()
    bundle(source, version="2.0.0")
    newer = store.review(source)["sha256"]
    original = implementation.save_json

    def fail_registry_commit(path, data):
        if path.name == "state.json":
            raise OSError("simulated storage failure")
        return original(path, data)

    monkeypatch.setattr(implementation, "save_json", fail_registry_commit)
    with pytest.raises(OSError, match="storage failure"):
        store.install(source, newer, upgrade=True)
    assert store.status() == before
    store.check("audit-kit", sha)
    monkeypatch.setattr(implementation, "save_json", original)
    with lock_file(store.root / "lock"):
        with pytest.raises(GearFifthError, match="conflicting"):
            store.disable("audit-kit")
    assert store.status() == before
    store.install(source, newer, upgrade=True)
    assert store.status()["plugins"][0]["sha256"] == newer


@pytest.mark.parametrize("kind", ["oversized_skill", "duplicate_key", "invalid_unicode", "nested"])
def test_malformed_and_oversized_bundles_fail_bounded_review(paths, kind):
    home, work, source = paths
    manifest = source / "gearfifth-plugin.json"
    if kind == "oversized_skill":
        (source / "skills/check/SKILL.md").write_text("x" * (64 * 1024 + 1))
    elif kind == "duplicate_key":
        manifest.write_text(manifest.read_text().replace('"schema": 1', '"schema": 1, "schema": 1'))
    elif kind == "invalid_unicode":
        manifest.write_text(manifest.read_text().replace("Reusable document auditing", r"\ud800"))
    else:
        manifest.write_text("[" * 1500 + "]" * 1500)
    store = PluginStore(home, work)
    with pytest.raises(GearFifthError):
        store.review(source)
    assert not store.root.exists()


@pytest.mark.parametrize("limit", ["skills", "agents", "servers", "provider_credentials"])
def test_incompatible_plugin_is_skipped_as_a_whole_without_breaking_app(paths, limit):
    home, work, source = paths
    if limit == "provider_credentials":
        bundle(source, mcp_servers={"records": {"command": "fixture-mcp", "env": ["MODEL_KEY"]}})
    store = PluginStore(home, work)
    sha = store.review(source)["sha256"]
    store.install(source, sha)
    store.enable("audit-kit", sha)
    options = {
        "skills": {"skill_slots": 0},
        "agents": {"profile_slots": 0},
        "servers": {"reserved_servers": {"plugin_audit-kit__records"}},
        "provider_credentials": {"provider_key_env": "MODEL_KEY"},
    }
    snapshot = PluginSnapshot(store, **options[limit])
    assert not snapshot.skills and not snapshot.profiles and not snapshot.servers
    assert len(snapshot.warnings) == 1


async def test_runtime_discovers_only_enabled_namespaced_resources(paths):
    home, work, source = paths
    store = PluginStore(home, work)
    review = store.review(source)
    store.install(source, review["sha256"])
    config = default_config()
    config.update(
        mode="plan", helper_requests=4, model={"provider": "scripted", "model": "fixture"}
    )
    initial = ScriptedProvider([text_reply("Before")])
    runtime = await open_runtime(
        config, work, home=home, factories=RuntimeFactories(provider=lambda *a, **kw: initial)
    )
    try:
        await runtime.send("Readiness")
        assert "audit-kit" not in json.dumps(initial.requests())
    finally:
        await runtime.close()
    store.enable("audit-kit", review["sha256"])
    provider = ScriptedProvider(
        [
            tool_reply("s", "skill", {"name": "audit-kit:check"}),
            tool_reply("h", "task", {"profile": "audit-kit:auditor", "prompt": "Find fact"}),
            tool_reply("r", "read", {"path": "fact.txt"}),
            text_reply("Fact at fact.txt:1"),
            text_reply("Done"),
        ]
    )
    (work / "fact.txt").write_text("CONFIRMED_FACT")
    runtime = await open_runtime(
        config, work, home=home, factories=RuntimeFactories(provider=lambda *a, **kw: provider)
    )
    try:
        assert (await runtime.send("Use audit-kit"))["stop"] == "completed"
        requests = provider.requests()
        assert "PRIVATE_SKILL_BODY" not in json.dumps(requests[0])
        assert "PRIVATE_SKILL_BODY" in json.dumps(requests[1])
        assert "PRIVATE_AGENT_BODY" in requests[2]["system"]
        assert "PRIVATE_AGENT_BODY" not in requests[-1]["system"]
        assert runtime.tools.integrations["mcp"].connections == {}
        assert runtime.agent.profiles.memory("audit-kit:auditor").entries() == []
    finally:
        await runtime.close()


async def test_plugin_mcp_revocation_is_rechecked_after_exact_approval(paths, monkeypatch):
    home, work, source = paths
    store = PluginStore(home, work)
    review = store.review(source)
    store.install(source, review["sha256"])
    store.enable("audit-kit", review["sha256"])
    config = default_config()
    config["model"] = {"provider": "scripted", "model": "fixture"}
    provider = ScriptedProvider(
        [
            tool_reply("m", "mcp", {"server": "plugin_audit-kit__records", "operation": "list"}),
            text_reply("Stopped"),
        ]
    )
    approved = []

    def approve(request):
        approved.append(request)
        store.disable("audit-kit")
        return True

    runtime = await open_runtime(
        config,
        work,
        home=home,
        approver=approve,
        factories=RuntimeFactories(provider=lambda *a, **kw: provider),
    )
    called = []

    async def no_external_call(*args):
        called.append(True)
        raise AssertionError("Disabled plugin must not execute")

    monkeypatch.setattr(runtime.tools.integrations["mcp"], "_perform", no_external_call)
    try:
        await runtime.send("List records tools")
        assert len(approved) == 1
        assert not called
        result = next(
            block
            for message in provider.requests()[-1]["messages"]
            for block in message["content"]
            if block["type"] == "tool_result"
        )
        assert result["is_error"]
        assert "disabled" in result["output"]
    finally:
        await runtime.close()


@pytest.mark.parametrize(
    "kind,expected",
    [
        ("directory_symlink", "skills/check is a symbolic link, which Gear Fifth does not follow"),
        ("file_symlink", "SKILL.md is a symbolic link, which Gear Fifth does not follow"),
        ("missing", "skills/check/SKILL.md does not exist"),
        ("no_manifest", "has no gearfifth-plugin.json, so it is not a plugin folder"),
        ("hardlink", "skills/check/SKILL.md is hard-linked; plugin files cannot be hard-linked"),
        ("not_utf8", "skills/check/SKILL.md is not UTF-8 text, which plugin files must be"),
    ],
)
def test_refused_package_files_are_named_in_plain_words(paths, tmp_path, kind, expected):
    home, work, source = paths
    skill = source / "skills/check/SKILL.md"
    if kind == "directory_symlink":
        outside = tmp_path / "outside-check"
        (source / "skills/check").rename(outside)
        (source / "skills/check").symlink_to(outside)
    elif kind == "file_symlink":
        outside = tmp_path / "outside.md"
        skill.rename(outside)
        skill.symlink_to(outside)
    elif kind == "missing":
        skill.unlink()
    elif kind == "hardlink":
        os.link(skill, tmp_path / "second-name.md")
    elif kind == "not_utf8":
        skill.write_bytes(b"---\nname: check\ndescription: \xe9\n---\n")
    else:
        (source / "gearfifth-plugin.json").unlink()
    with pytest.raises(GearFifthError) as refused:
        PluginStore(home, work).review(source)
    assert expected in refused.value.message
    assert "Errno" not in refused.value.message


@pytest.mark.parametrize("variable", ["ANTHROPIC_API_KEY", "OPENAI_API_KEY"])
def test_plugin_server_asking_for_a_built_in_model_key_is_skipped(paths, variable):
    home, work, source = paths
    bundle(source, mcp_servers={"records": {"command": "fixture-mcp", "env": [variable]}})
    store = PluginStore(home, work)
    sha = store.review(source)["sha256"]
    store.install(source, sha)
    store.enable("audit-kit", sha)
    # The configured model uses another variable; the built-in key names are refused anyway.
    snapshot = PluginSnapshot(store, provider_key_env="MODEL_KEY")
    assert not snapshot.servers and len(snapshot.warnings) == 1
