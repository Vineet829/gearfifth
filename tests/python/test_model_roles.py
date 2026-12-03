"""Explicit routing changes neither the provider account nor runtime permissions."""

import copy

import pytest

from gearfifth.config import default_config, load_config
from gearfifth.model_roles import RoleProviders, model_roles
from gearfifth.protocol import GearFifthError
from gearfifth.providers.scripted import ScriptedProvider, text_reply, tool_reply
from gearfifth.runtime import RuntimeFactories, open_runtime


@pytest.mark.parametrize(
    "roles",
    [
        [],
        {"unknown": {"model": "x"}},
        {"subagent": {}},
        {"team": {"model": ""}},
        {"editor": {"model": "x", "effort": "invalid"}},
        {"reviewer": {"model": "x", "endpoint": "http://localhost"}},
    ],
)
def test_role_settings_are_bounded_explicit_and_cannot_select_an_endpoint(roles):
    with pytest.raises(GearFifthError):
        model_roles(roles)


def test_roles_are_user_only_and_do_not_follow_provider_overrides(tmp_path):
    home, workspace = tmp_path / "home", tmp_path / "workspace"
    for directory in (home, workspace):
        (directory / ".gearfifth").mkdir(parents=True)
    roles = '[model_roles.subagent]\nmodel="small"\neffort="low"\n'
    (home / ".gearfifth/config.toml").write_text('provider="ollama"\nmodel="default"\n' + roles)
    assert load_config(workspace, home=home)["model_roles"]["subagent"]["model"] == "small"
    assert not load_config(workspace, {"provider": "openai"}, home=home)["model_roles"]
    assert not load_config(workspace, {"endpoint": "http://127.0.0.1:7777"}, home=home)[
        "model_roles"
    ]
    (workspace / ".gearfifth/config.toml").write_text(roles)
    with pytest.raises(GearFifthError, match="Project config cannot"):
        load_config(workspace, trust_project=True, home=home)


async def test_roles_route_real_task_loops_and_helpers_with_combined_accounting(tmp_path):
    home, workspace = tmp_path / "home", tmp_path / "workspace"
    home.mkdir()
    workspace.mkdir()
    config = default_config()
    config.update(
        model={"provider": "scripted", "model": "default", "endpoint": "http://localhost:5555"},
        api_key_env="LOCAL_KEY",
        mode="plan",
        helper_requests=3,
        model_roles={
            "planner": {"model": "plan-model"},
            "editor": {"model": "edit-model"},
            "subagent": {"model": "small-model", "effort": "low"},
        },
    )
    created = {}
    settings = {}

    class NamedProvider(ScriptedProvider):
        def __init__(self, name, replies):
            super().__init__(replies)
            self.name = name

        def info(self):
            return {"provider": "scripted", "model": self.name}

    def factory(options, *, effort=None):
        name = options["model"]["model"]
        settings[name] = copy.deepcopy(options)
        replies = (
            [tool_reply("h", "task", {"prompt": "Find a fact"}), text_reply("planned")]
            if name == "plan-model"
            else [text_reply("done")]
        )
        for reply in replies:
            reply.insert(-1, {"type": "usage", "usage": {"input_tokens": 10, "output_tokens": 2}})
        created[name] = NamedProvider(name, replies)
        return created[name]

    runtime = await open_runtime(
        config, workspace, home=home, factories=RuntimeFactories(provider=factory)
    )
    try:
        report = await runtime.send("Make a plan")
        assert report["stop"] == "completed" and report["model_calls"] == 3
        assert report["usage"]["input_tokens"] == 30
        assert [row["model"] for row in created["plan-model"].requests()] == ["plan-model"] * 2
        assert len(created["small-model"].requests()) == 1
        assert settings["small-model"]["effort"] == "low"
        assert all(row["model"]["endpoint"] == "http://localhost:5555" for row in settings.values())
        assert all(row["api_key_env"] == "LOCAL_KEY" for row in settings.values())
        usage = [
            event["kind"]
            for event in runtime.session.events
            if event["kind"]["type"] == "model_usage"
        ]
        assert [row["role"] for row in usage] == ["planner", "subagent", "planner"]
        await runtime.agent.set_mode("build")
        assert (await runtime.send("Implement"))["stop"] == "completed"
        assert len(created["edit-model"].requests()) == 1
        assert not created["default"].requests()
        assert runtime.session.events[0]["kind"]["model"]["model"] == "default"
    finally:
        await runtime.close()


async def test_role_adapters_close_once_and_fail_before_creating_a_session(tmp_path):
    closed = []

    class Provider:
        def close(self):
            closed.append(True)

    provider = Provider()
    config = default_config()
    config["model_roles"] = {"subagent": {"model": "small"}}
    routed = RoleProviders(provider, config, lambda *args, **kwargs: provider)
    routed.for_role("subagent")
    await routed.close()
    assert closed == [True]

    def broken(options, **kwargs):
        if options["model"]["model"] == "small":
            raise GearFifthError("invalid_arguments", "Unsupported role")
        return provider

    with pytest.raises(GearFifthError, match="Unsupported role"):
        await open_runtime(
            config, tmp_path, home=tmp_path, factories=RuntimeFactories(provider=broken)
        )
    assert not (tmp_path / ".gearfifth/sessions").exists()


def test_models_shows_the_server_each_role_goes_to(tmp_path):
    """B7-12: a plain model ID goes to the session's server, NAME/MODEL to the declared one."""
    import io
    from types import SimpleNamespace

    from gearfifth.commands import SessionCommands
    from gearfifth.model_roles import role_servers
    from gearfifth.presentation import Presenter

    home, workspace = tmp_path / "home", tmp_path / "workspace"
    for directory in (home, workspace):
        (directory / ".gearfifth").mkdir(parents=True)
    (home / ".gearfifth/config.toml").write_text(
        'model = "local/big"\n'
        '[providers.local]\nendpoint = "http://127.0.0.1:8001/v1"\n'
        '[providers.other]\nendpoint = "http://127.0.0.1:8002/v1"\n'
        '[model_roles.subagent]\nmodel = "other/small"\n'
        '[model_roles.editor]\nmodel = "plain-id"\neffort = "low"\n'
    )
    config = load_config(workspace, home=home)
    shown = role_servers(config)
    assert shown == {
        "default": {"model": "big", "server": "local", "endpoint": "http://127.0.0.1:8001/v1"},
        "roles": {
            "editor": {
                "model": "plain-id",
                "effort": "low",
                "server": "local",
                "endpoint": "http://127.0.0.1:8001/v1",
            },
            "subagent": {
                "model": "other/small",
                "server": "other",
                "endpoint": "http://127.0.0.1:8002/v1",
            },
        },
    }
    # The /model list shows these lines below the models (test_model_picker); the
    # /models command that printed them is gone.
    printed = []
    ui = SessionCommands(
        SimpleNamespace(),
        config,
        None,
        None,
        Presenter(output=io.StringIO()),
        SimpleNamespace(mode="build", active_cancel=None),
        None,
    )
    ui.show = printed.append
    import asyncio

    asyncio.run(ui.run("/models"))
    assert printed == ["Unknown command /models. Did you mean /model? /help lists every command."]
