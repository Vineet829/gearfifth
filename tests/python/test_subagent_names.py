"""Subagents: the names of Gear Fifth 0.3.0 for them are still read, and said once."""

import asyncio
import copy
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from test_agent_profiles import catalogue, profile
from test_app_controller import App
from test_session import start

from gearfifth.acp import AcpConnection
from gearfifth.agent_profiles import parse_profile
from gearfifth.app import main as app_main
from gearfifth.cli_arguments import parser
from gearfifth.config import default_config, load_config
from gearfifth.feature_settings import team_settings
from gearfifth.model_roles import model_roles
from gearfifth.protocol import GearFifthError
from gearfifth.runtime_settings import resolve_open
from gearfifth.server import JsonServer
from gearfifth.session import Session, load

FLAG = "--helpers is now --subagents."


def folders(tmp_path, text=""):
    home, workspace = tmp_path / "home", tmp_path / "workspace"
    (home / ".gearfifth").mkdir(parents=True)
    workspace.mkdir()
    (home / ".gearfifth/config.toml").write_text('model = "m"\n' + text)
    return home, workspace


def test_the_option_is_subagents_and_helpers_is_still_taken_but_not_listed():
    assert parser().parse_args(["--subagents"]).subagents is True
    assert parser().parse_args(["--helpers"]).helpers is True
    shown = parser().format_help()
    assert "--subagents" in shown and "--helpers" not in shown
    assert app_main.app_parser().parse_args(["--subagents"]).subagents is True
    assert app_main.app_parser().parse_args(["--helpers"]).helpers is True
    assert "--helpers" not in app_main.app_parser().format_help()


@pytest.mark.parametrize(("flag", "said"), [("--subagents", False), ("--helpers", True)])
async def test_the_terminal_starts_subagents_and_says_once_that_helpers_is_now_subagents(
    tmp_path, monkeypatch, flag, said
):
    from gearfifth import cli

    monkeypatch.setenv("HOME", str(tmp_path))
    config = default_config()
    config["model"]["model"] = "m"
    opened = []

    class Reached(Exception):
        pass

    async def runtime(config, *args, **kwargs):
        opened.append(copy.deepcopy(config))
        raise Reached

    monkeypatch.setattr(cli, "load_config", lambda *args, **kwargs: copy.deepcopy(config))
    monkeypatch.setattr(cli, "open_runtime", runtime)
    args = parser().parse_args(["--workspace", str(tmp_path), flag, "--json", "Task"])
    with pytest.raises(Reached):
        await cli.run(args)
    assert opened[0]["helper_requests"] == 12
    assert opened[0].get("notices", []) == ([FLAG] if said else [])


def test_open_takes_subagents_and_still_reads_helpers_with_one_line(tmp_path):
    home, workspace = folders(tmp_path)
    new = resolve_open({"workspace": str(workspace), "subagents": True}, home=home)["config"]
    assert new["helper_requests"] == 12 and not new.get("notices")
    old = resolve_open({"workspace": str(workspace), "helpers": True}, home=home)["config"]
    assert old["helper_requests"] == 12 and old["notices"] == ["helpers is now subagents."]
    with pytest.raises(GearFifthError, match="subagents must be a boolean"):
        resolve_open({"workspace": str(workspace), "subagents": 1}, home=home)


@pytest.mark.parametrize(("option", "said"), [("subagents", False), ("helpers", True)])
def test_the_app_opens_with_subagents_and_says_once_that_helpers_is_now_subagents(option, said):
    app = App("edit_approved", **{option: True})
    app.start()
    assert app.client.sent("open")[0]["subagents"] is True
    assert "helpers" not in app.client.sent("open")[0]
    (welcome,) = app.view.items
    assert ({"text": FLAG, "tone": "quiet"} in welcome.notes) is said


def test_teams_max_subagents_and_the_former_max_workers(tmp_path):
    assert team_settings({"max_subagents": 5})["max_subagents"] == 5
    assert team_settings({"max_workers": 5}) == {
        "enabled": False,
        "max_subagents": 5,
        "max_requests": 8,
    }
    with pytest.raises(GearFifthError, match="teams.max_workers = 9"):
        team_settings({"max_workers": 9})
    home, workspace = folders(tmp_path, "[teams]\nmax_subagents = 2\n")
    config = load_config(workspace, home=home)
    assert config["teams"]["max_subagents"] == 2 and not config.get("notices")
    (home / ".gearfifth/config.toml").write_text('model = "m"\n[teams]\nmax_workers = 2\n')
    config = load_config(workspace, home=home)
    assert config["teams"] == {"enabled": False, "max_subagents": 2, "max_requests": 8}
    assert config["notices"] == ["teams.max_workers is now teams.max_subagents."]


def test_model_roles_subagent_and_team_and_the_former_helper_and_worker(tmp_path):
    roles = {"subagent": {"model": "s"}, "team": {"model": "t", "effort": "low"}}
    assert model_roles(roles) == roles
    assert model_roles({"helper": {"model": "s"}, "worker": {"model": "t"}}) == {
        "subagent": {"model": "s"},
        "team": {"model": "t"},
    }
    with pytest.raises(GearFifthError, match="use planner, editor, subagent, team or reviewer"):
        model_roles({"helper": {"model": "s"}, "subagent": {"model": "s"}})
    home, workspace = folders(
        tmp_path, '[model_roles.helper]\nmodel = "s"\n[model_roles.worker]\nmodel = "t"\n'
    )
    config = load_config(workspace, home=home)
    assert config["model_roles"] == {"subagent": {"model": "s"}, "team": {"model": "t"}}
    assert config["notices"] == [
        "model_roles.helper is now model_roles.subagent.",
        "model_roles.worker is now model_roles.team.",
    ]


def test_a_saved_session_with_the_former_role_names_reads_them_as_the_new_ones(tmp_path):
    folder = tmp_path / "sessions"
    usage = {"model": {"provider": "p", "model": "m"}, "effort": None, "usage": {}}
    with Session(folder, "session-1") as session:
        start(session)
        for role in ("subagent", "team"):
            session.append({"type": "model_usage", "role": role, **usage})
    path = folder / "session-1.jsonl"
    path.write_text(
        path.read_text()
        .replace('"role":"subagent"', '"role":"helper"')
        .replace('"role":"team"', '"role":"worker"')
    )
    roles = [event["kind"]["role"] for event in load(path)["events"][1:]]
    assert roles == ["subagent", "team"]


def test_custom_subagent_kinds_and_the_former_names(tmp_path):
    def kind(text):
        raw = ('description = "d"\ninstructions = "i"\n' + text).encode()
        return parse_profile(raw, Path("named.toml"), "user").kind

    assert kind("") == "subagent" and kind('kind = "subagent"\n') == "subagent"
    assert kind('kind = "team"\ntools = ["read", "edit"]\n') == "team"
    assert kind('kind = "helper"\n') == "subagent"
    assert kind('kind = "worker"\ntools = ["read", "edit"]\n') == "team"
    with pytest.raises(GearFifthError, match="kind must be subagent or team"):
        kind('kind = "primary"\n')
    _, work, profiles = catalogue(tmp_path)
    profile(work, "editor", kind="worker", tools=["read", "edit"], memory=False)
    profile(work, "finder", kind="team", tools=["read", "edit"], memory=False)
    profiles.reload()
    assert [item.kind for item in profiles.available()] == ["team", "team"]
    path = work / ".gearfifth/agents/editor.toml"
    assert profiles.warnings == [f'In {path}, kind = "worker" is now kind = "team".']
    assert json.loads(profiles.page())["profiles"][0]["kind"] == "team"


async def test_steer_names_a_subagent_and_still_reads_worker():
    sent = []

    async def steer(text, *, worker=None):
        sent.append((text, worker))
        return {"accepted": True}

    server = JsonServer(lambda _: asyncio.sleep(0))
    server.runtime, server.opened = SimpleNamespace(steer=steer), True
    await server.dispatch("steer", {"text": "a", "subagent": "s1"})
    await server.dispatch("steer", {"text": "b", "worker": "s2"})
    connection = AcpConnection(lambda _: None)
    connection.initialized = True
    forwarded = []

    async def dispatch(method, params):
        forwarded.append(params)
        return {}

    connection.sessions["s"] = SimpleNamespace(backend=SimpleNamespace(dispatch=dispatch))
    await connection.dispatch("_gearfifth/steer", {"sessionId": "s", "text": "c", "subagent": "s3"})
    assert sent == [("a", "s1"), ("b", "s2")]
    assert forwarded == [{"text": "c", "subagent": "s3"}]
