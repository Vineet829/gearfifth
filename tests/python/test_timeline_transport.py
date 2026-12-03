"""A fork may use the explicitly launched provider without accepting endpoints from its journal."""

from types import SimpleNamespace

import pytest
from test_model_registry import resume_args, saved

from gearfifth.cli import saved_session
from gearfifth.cli_arguments import parser
from gearfifth.protocol import GearFifthError
from gearfifth.providers import create_provider
from gearfifth.runtime_settings import TimelineTransport, resumed_config
from gearfifth.session import Session
from gearfifth.timelines import TimelineRecorder

OLD = "http://127.0.0.1:19501/bridge"
LIVE = "http://127.0.0.1:19802/bridge"
KEY = "GEAR5_CLAUDE_BRIDGE_KEY"


def model(endpoint, identifier="main-model", provider="anthropic"):
    return {"provider": provider, "endpoint": endpoint, "model": identifier}


def controller(project, recorded=OLD, active=LIVE):
    return SimpleNamespace(
        config={"model": model(active), "api_key_env": KEY},
        session=SimpleNamespace(events=saved(project, model(recorded))),
    )


def transport(runtime, endpoint=LIVE, *, provider="anthropic", key=KEY):
    return TimelineTransport.from_session(
        resume_args(provider=provider, endpoint=endpoint, api_key_env=key), runtime
    )


@pytest.mark.parametrize("recorded", [OLD, LIVE])
def test_fork_sends_only_its_own_model_to_the_trusted_current_port(tmp_path, recorded):
    connection = transport(controller(tmp_path, recorded))
    events = saved(tmp_path, model(recorded))
    events.append({"kind": {"type": "model_changed", "to": model(recorded, "fork-model")}})
    config = resumed_config(
        resume_args(), tmp_path, events, home=tmp_path, timeline_transport=connection
    )
    assert config["model"] == model(LIVE, "fork-model")
    assert config["approval"] == "always" and config["enforcement"] == {"kind": "host"}
    assert config["api_key_env"] == KEY
    adapter = create_provider(config, env=lambda name: "local-test-value" if name == KEY else None)
    assert adapter.info() == model(LIVE, "fork-model")


@pytest.mark.parametrize(
    ("endpoint", "provider"),
    [
        ("http://127.0.0.1:19502/bridge", "anthropic"),
        ("http://localhost:19501/bridge", "anthropic"),
        ("http://127.0.0.1:19501/other", "anthropic"),
        ("https://another.example.test/bridge", "anthropic"),
        (OLD, "openai"),
    ],
)
def test_other_recorded_routes_never_get_the_launcher_key(tmp_path, endpoint, provider):
    connection = transport(controller(tmp_path))
    events = saved(tmp_path, model(OLD))
    events.append(
        {"kind": {"type": "model_changed", "to": model(endpoint, "independent", provider)}}
    )
    with pytest.raises(GearFifthError, match="endpoint differ from your configuration"):
        resumed_config(
            resume_args(), tmp_path, events, home=tmp_path, timeline_transport=connection
        )


def test_independently_configured_fork_gets_its_own_named_key(tmp_path):
    (tmp_path / ".gearfifth").mkdir()
    (tmp_path / ".gearfifth/config.toml").write_text("""
[providers.independent]
preset = "anthropic"
endpoint = "https://independent.example.test/v1"
api_key_env = "INDEPENDENT_BRANCH_KEY"
""")
    route = model("https://independent.example.test/v1", "branch-model", "independent")
    events = saved(tmp_path, route)
    config = resumed_config(
        resume_args(),
        tmp_path,
        events,
        home=tmp_path,
        timeline_transport=transport(controller(tmp_path)),
    )
    assert config["model"] == route
    used = []

    def lookup(name):
        used.append(name)
        return "local-test-value" if name == "INDEPENDENT_BRANCH_KEY" else None

    create_provider(config, env=lookup)
    assert "INDEPENDENT_BRANCH_KEY" in used and KEY not in used


def test_unrelated_source_or_changed_live_selection_never_delegates_credentials(tmp_path):
    runtime = controller(tmp_path)
    assert transport(runtime, key=None) is None
    assert transport(runtime, key="OTHER_KEY") is None
    assert transport(runtime, provider="openai") is None
    assert transport(runtime, endpoint=OLD) is None
    runtime.session.events.append(
        {"kind": {"type": "model_changed", "to": model("https://independent.example.test/v1")}}
    )
    assert transport(runtime) is None
    remote = controller(
        tmp_path, "https://api.example.test:3456/v1", "https://api.example.test:9876/v1"
    )
    assert transport(remote, endpoint=remote.config["model"]["endpoint"]) is None


async def test_opening_a_managed_fork_in_place_retains_its_model_and_permissions(
    tmp_path, monkeypatch
):
    home, project = tmp_path / "home", tmp_path / "project"
    home.mkdir()
    project.mkdir()
    monkeypatch.setenv("HOME", str(home))
    directory = home / ".gearfifth/sessions"
    launch = parser().parse_args(
        [
            "--provider",
            "anthropic",
            "--model",
            "launcher-model",
            "--endpoint",
            LIVE,
            "--api-key-env",
            KEY,
            "--auto",
        ]
    )
    with Session(directory, "main") as session:
        kind = saved(project, model(OLD, "fork-model"))[0]["kind"]
        session.append({**kind, "instructions": [], "gearfifth_version": "test"})
        recorder = TimelineRecorder(session, project)
        await recorder.start(idle=True)
        branch = recorder.index.fork("main", recorder.branch["head"])
        source = controller(project)
        target, workspace, _, config = saved_session(
            launch,
            directory,
            project,
            "resume",
            branch,
            saved_fork_settings=True,
            timeline_transport=TimelineTransport.from_session(launch, source),
        )
        assert (
            target == branch
            and workspace != project
            and workspace == directory / "timelines/workspaces" / branch / "workspace"
        )
        assert config["model"] == model(LIVE, "fork-model")
        assert config["approval"] == "always" and config["api_key_env"] == KEY
