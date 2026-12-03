"""Library callers get the same serialized work and safe shutdown as frontends."""

import asyncio
from pathlib import Path

import pytest

from gearfifth.config import default_config
from gearfifth.protocol import GearFifthError
from gearfifth.providers.scripted import ScriptedProvider, text_reply, tool_reply
from gearfifth.runtime import RuntimeFactories, open_runtime
from gearfifth.session import Session


class WaitingProvider(ScriptedProvider):
    def __init__(self):
        super().__init__([text_reply("Done")])
        self.ready = asyncio.Event()
        self.release = asyncio.Event()

    async def stream(self, request, cancel=None):
        self.ready.set()
        await self.release.wait()
        async for event in super().stream(request, cancel):
            yield event


async def open_test_runtime(tmp_path, provider, **options):
    home, workspace = tmp_path / "home", tmp_path / "workspace"
    home.mkdir()
    workspace.mkdir()
    config = default_config()
    config["mode"] = "build"
    factories = RuntimeFactories(provider=lambda *_args, **_kwargs: provider)
    return await open_runtime(config, workspace, home=home, factories=factories, **options)


async def test_close_cancels_active_send_before_session_release(tmp_path):
    provider = WaitingProvider()
    runtime = await open_test_runtime(tmp_path, provider)
    external_cancel = asyncio.Event()
    pending = asyncio.create_task(runtime.send("Wait", cancel=external_cancel))
    await provider.ready.wait()
    try:
        await runtime.close()
        assert pending.done()
        assert (await pending)["stop"] == "cancelled"
        assert not external_cancel.is_set()
        assert runtime.session.events[-1]["kind"]["type"] == "turn_ended"
        assert runtime.session.events[-1]["kind"]["stop"] == "cancelled"
        await runtime.close()
        with pytest.raises(GearFifthError, match="not open"):
            await runtime.send("After close")
    finally:
        provider.release.set()
        await asyncio.gather(pending, return_exceptions=True)
        await runtime.close()


async def test_close_rejects_pending_approval_without_writing(tmp_path):
    provider = ScriptedProvider(
        [tool_reply("write", "write", {"path": "result.txt", "content": "changed"})]
    )
    ready = asyncio.Event()

    async def approval(_request):
        ready.set()
        await asyncio.Event().wait()

    runtime = await open_test_runtime(tmp_path, provider, approver=approval)
    pending = asyncio.create_task(runtime.send("Write"))
    await ready.wait()
    try:
        await asyncio.gather(runtime.close(), runtime.close())
        assert (await pending)["stop"] == "cancelled"
        assert not (runtime.workspace / "result.txt").exists()
        assert not runtime.agent.policy.pending
        assert runtime.session.events[-1]["kind"]["type"] == "turn_ended"
    finally:
        pending.cancel()
        await asyncio.gather(pending, return_exceptions=True)
        await runtime.close()


async def test_concurrent_send_rejects_before_queuing_attachments(tmp_path):
    provider = WaitingProvider()
    runtime = await open_test_runtime(tmp_path, provider)
    (runtime.workspace / "secret-next.txt").write_text("UNREQUESTED_ATTACHMENT")
    pending = asyncio.create_task(runtime.send("First"))
    await provider.ready.wait()
    try:
        with pytest.raises(GearFifthError, match="already running"):
            await runtime.send("Second @secret-next.txt")
        assert runtime.agent.attachments == []
        provider.release.set()
        assert (await pending)["stop"] == "completed"
    finally:
        provider.release.set()
        await asyncio.gather(pending, return_exceptions=True)
        await runtime.close()


async def test_caller_cancel_remains_connected_and_runtime_can_continue(tmp_path):
    provider = WaitingProvider()
    runtime = await open_test_runtime(tmp_path, provider)
    cancelled = asyncio.Event()
    pending = asyncio.create_task(runtime.send("First", cancel=cancelled))
    await provider.ready.wait()
    try:
        cancelled.set()
        assert (await pending)["stop"] == "cancelled"
        provider.release.set()
        assert (await runtime.send("Next"))["stop"] == "completed"
    finally:
        provider.release.set()
        await asyncio.gather(pending, return_exceptions=True)
        await runtime.close()


async def test_cancelling_close_wait_does_not_abort_cleanup(tmp_path):
    provider = WaitingProvider()
    runtime = await open_test_runtime(tmp_path, provider)
    pending = asyncio.create_task(runtime.send("Wait"))
    await provider.ready.wait()
    closing = asyncio.create_task(runtime.close())
    try:
        async with asyncio.timeout(2):
            while not runtime._closed:
                await asyncio.sleep(0)
        closing.cancel()
        with pytest.raises(asyncio.CancelledError):
            await closing
        await runtime.close()
        assert (await pending)["stop"] == "cancelled"
    finally:
        provider.release.set()
        await asyncio.gather(pending, closing, return_exceptions=True)
        await runtime.close()


async def test_send_callers_finally_can_join_the_same_close(tmp_path):
    provider = WaitingProvider()
    runtime = await open_test_runtime(tmp_path, provider)

    async def caller():
        try:
            return await runtime.send("Wait")
        finally:
            await runtime.close()

    pending = asyncio.create_task(caller())
    await provider.ready.wait()
    try:
        await asyncio.wait_for(runtime.close(), 2)
        assert (await pending)["stop"] == "cancelled"
    finally:
        provider.release.set()
        await asyncio.gather(pending, return_exceptions=True)
        await runtime.close()


async def test_incomplete_shutdown_is_bounded_and_keeps_session_lease(tmp_path, monkeypatch):
    monkeypatch.setattr("gearfifth.runtime.SHUTDOWN_GRACE_SECONDS", 0.01)
    monkeypatch.setattr("gearfifth.runtime.SHUTDOWN_TIMEOUT_SECONDS", 0.05)

    class NoncooperativeProvider(WaitingProvider):
        async def stream(self, request, cancel=None):
            self.ready.set()
            while not self.release.is_set():
                try:
                    await self.release.wait()
                except asyncio.CancelledError:
                    continue
            yield {"type": "done", "stop": {"kind": "end_turn"}}

    provider = NoncooperativeProvider()
    runtime = await open_test_runtime(tmp_path, provider)
    pending = asyncio.create_task(runtime.send("Wait"))
    await provider.ready.wait()
    directory, identifier = runtime.session.path.parent, runtime.session.id
    try:
        with pytest.raises(GearFifthError, match="shutdown is incomplete") as caught:
            await asyncio.wait_for(runtime.close(), 1)
        assert caught.value.code == "timeout"
        assert not pending.done()
        with pytest.raises(GearFifthError, match="open in another Gear Fifth process"):
            Session(directory, identifier, resume=True)
        provider.release.set()
        await asyncio.gather(pending, return_exceptions=True)
        await runtime.close()
        with Session(directory, identifier, resume=True) as resumed:
            assert resumed.id == identifier
    finally:
        provider.release.set()
        await asyncio.gather(pending, return_exceptions=True)
        await runtime.close()


async def test_broad_default_workspace_is_refused_and_a_chosen_one_is_warned(tmp_path):
    home = tmp_path / "home"
    (home / "project").mkdir(parents=True)
    config = default_config()
    factories = RuntimeFactories(provider=lambda *_args, **_kwargs: ScriptedProvider([]))
    for workspace, label in (
        (home, "your home folder"),
        (tmp_path, "a folder that contains your home folder"),
        (Path("/"), "the filesystem root"),
    ):
        with pytest.raises(GearFifthError, match="pass --workspace PATH") as caught:
            await open_runtime(
                config, workspace, home=home, factories=factories, explicit_workspace=False
            )
        assert label in caught.value.message and caught.value.code == "invalid_arguments"
    assert not (home / ".gearfifth").exists()
    runtime = await open_runtime(
        config, home / "project", home=home, factories=factories, explicit_workspace=False
    )
    try:
        assert not any("Workspace is" in warning for warning in runtime.warnings)
    finally:
        await runtime.close()
    runtime = await open_runtime(config, home, home=home, factories=factories)
    try:
        (warning,) = [item for item in runtime.warnings if item.startswith("Workspace is")]
        assert "your home folder" in warning and "without approval" in warning
        assert runtime.status()["warnings"] == runtime.warnings
    finally:
        await runtime.close()


async def test_an_existing_gearfifth_folder_open_to_other_users_is_made_private(tmp_path):
    home, workspace = tmp_path / "home", tmp_path / "home/project"
    (home / ".gearfifth").mkdir(parents=True)
    workspace.mkdir()
    for folder in (home, home / ".gearfifth", workspace):
        folder.chmod(0o755)
    factories = RuntimeFactories(provider=lambda *_args, **_kwargs: ScriptedProvider([]))
    runtime = await open_runtime(default_config(), workspace, home=home, factories=factories)
    try:
        assert (home / ".gearfifth").stat().st_mode & 0o777 == 0o700
        # Only Gear Fifth's own folder: the home folder and the project keep their modes.
        assert home.stat().st_mode & 0o777 == workspace.stat().st_mode & 0o777 == 0o755
    finally:
        await runtime.close()


async def test_workspace_in_a_protected_folder_is_refused_and_its_files_stay_protected(
    tmp_path, monkeypatch
):
    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))
    for name in (".aws/credentials", ".aws/cli/cache.json", ".ssh/config", ".config/gh/hosts.yml"):
        (home / name).parent.mkdir(parents=True, exist_ok=True)
        (home / name).write_text("private value\n")
    (home / "Library/Keychains").mkdir(parents=True)
    config = default_config()
    factories = RuntimeFactories(provider=lambda *_args, **_kwargs: ScriptedProvider([]))
    for workspace, label in (
        (home / ".aws", f"the protected folder {home / '.aws'}"),
        (home / ".aws/cli", f"a folder inside the protected folder {home / '.aws'}"),
        (home / ".ssh", f"the protected folder {home / '.ssh'}"),
        (home / ".config/gh", f"the protected folder {home / '.config/gh'}"),
        (home / "Library/Keychains", f"the protected folder {home / 'Library/Keychains'}"),
    ):
        with pytest.raises(GearFifthError, match="pass --workspace PATH") as caught:
            await open_runtime(
                config, workspace, home=home, factories=factories, explicit_workspace=False
            )
        assert caught.value.message.startswith(f"Not starting in {label} by default")
    assert not (home / ".gearfifth").exists()
    for workspace, name in ((home / ".aws", "credentials"), (home / ".config/gh", "hosts.yml")):
        runtime = await open_runtime(config, workspace, home=home, factories=factories)
        try:
            (warning,) = [item for item in runtime.warnings if item.startswith("Workspace is")]
            assert "protected folder" in warning and "refuse" in warning
            for tool, arguments in (
                ("read", {"path": name}),
                ("list", {"path": "."}),
                ("shell", {"command": f"cat {name}"}),
            ):
                result = await runtime.tools.execute(
                    {"id": "probe", "name": tool, "arguments": arguments},
                    {"mode": "build", "approved": True},
                )
                assert result["error"]["code"] == "policy_denied", (workspace, tool)
        finally:
            await runtime.close()


class NamedProvider(ScriptedProvider):
    """A scripted adapter that reports the server and model it was made for."""

    def __init__(self, config, capabilities=None):
        super().__init__([text_reply("Done")], capabilities=capabilities)
        self.selection = dict(config["model"])
        self.closed = False

    def info(self):
        return {key: self.selection[key] for key in ("provider", "model", "endpoint")}

    async def aclose(self):
        self.closed = True


async def test_a_model_switch_is_used_recorded_and_kept_on_resume(tmp_path):
    from types import SimpleNamespace

    from gearfifth.config import load_config
    from gearfifth.runtime_settings import resumed_config
    from gearfifth.session import load

    home, workspace = tmp_path / "home", tmp_path / "workspace"
    (home / ".gearfifth").mkdir(parents=True)
    workspace.mkdir()
    (home / ".gearfifth/config.toml").write_text(
        'model = "local/a"\n[providers.local]\nendpoint = "http://127.0.0.1:9/v1"\n'
        '[providers.other]\nendpoint = "http://127.0.0.1:10/v1"\n'
        '[model_roles.helper]\nmodel = "small"\n'
    )
    made = []

    def factory(config, **_options):
        made.append(NamedProvider(config))
        return made[-1]

    config = load_config(workspace, home=home)
    runtime = await open_runtime(
        config, workspace, home=home, factories=RuntimeFactories(provider=factory)
    )
    try:
        before = list(made)
        selected = await runtime.set_model("other/b")
        assert selected == {"provider": "other", "model": "b", "roles_cleared": True}
        assert runtime.agent.provider is made[-1] is runtime.provider
        assert all(provider.closed for provider in before)
        assert runtime.config["model_roles"] == {} and runtime.config["model"]["model"] == "b"
        assert (await runtime.send("Hello"))["stop"] == "completed"
        assert len(made[-1].requests()) == 1 and not any(p.requests() for p in before)
        session_id = runtime.session.id
    finally:
        await runtime.close()
    events = load(home / ".gearfifth/sessions" / f"{session_id}.jsonl")["events"]
    (change,) = [event["kind"] for event in events if event["kind"]["type"] == "model_changed"]
    assert change["from"]["model"] == "a" and change["to"]["model"] == "b"
    options = dict.fromkeys(("sandbox", "model", "provider", "endpoint", "api_key_env", "approval"))
    args = SimpleNamespace(**options, sandbox_network=False, trust_project=False)
    resumed = resumed_config(args, workspace, events, home=home)
    assert resumed["model"] == {
        "provider": "other",
        "model": "b",
        "endpoint": "http://127.0.0.1:10/v1",
    }
    assert resumed["model_roles"] == {}


async def test_a_switch_is_refused_during_a_task_and_for_tdd_without_tool_calls(tmp_path):
    provider = WaitingProvider()
    runtime = await open_test_runtime(tmp_path, provider)
    pending = asyncio.create_task(runtime.send("Wait"))
    await provider.ready.wait()
    try:
        with pytest.raises(GearFifthError, match="Stop the active task"):
            await runtime.set_model("other-model")
    finally:
        provider.release.set()
        await pending
    chat_only = NamedProvider(
        {"model": {"provider": "x", "model": "y", "endpoint": ""}}, {"tool_calls": False}
    )
    runtime.agent.mode = "tdd"
    with pytest.raises(GearFifthError, match="TDD mode needs a model that makes tool calls"):
        await runtime.agent.set_model(chat_only, runtime.config)
    assert not [e for e in runtime.session.events if e["kind"]["type"] == "model_changed"]
    await runtime.close()
