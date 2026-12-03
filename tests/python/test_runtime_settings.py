"""CLI and JSON frontends share new-session settings without losing test seams."""

import copy
import io
import json
from types import SimpleNamespace

import pytest

from gearfifth.cli_arguments import parser
from gearfifth.config import default_config
from gearfifth.presentation import Presenter, show_status
from gearfifth.runtime_settings import new_session_config, resolve_open


@pytest.mark.parametrize(
    "sandbox,network", [(None, False), ("off", False), ("workspace", False), ("workspace", True)]
)
def test_cli_and_protocol_resolve_identical_new_session_settings(tmp_path, sandbox, network):
    home, workspace = tmp_path / "home", tmp_path / "workspace"
    (home / ".gearfifth").mkdir(parents=True)
    (workspace / ".gearfifth").mkdir(parents=True)
    (home / ".gearfifth/config.toml").write_text('model="configured-default"\nmode="plan"\n')
    (workspace / ".gearfifth/config.toml").write_text("[limits]\nmax_turns=7\n")
    values = {
        "workspace": str(workspace),
        "mode": "build",
        "approval": "always",
        "provider": "openai-compatible",
        "model": "local-fixture",
        "endpoint": "http://127.0.0.1:9876/v1",
        "api_key_env": "FIXTURE_KEY",
        "trust_project": True,
        "subagents": True,
        "effort": "low",
    }
    if sandbox is not None:
        values["sandbox"] = sandbox
    if network:
        values["sandbox_network"] = True
    words = []
    for name, value in values.items():
        if name == "sandbox":
            # The terminal's --sandbox is a switch; off is Ask, the default.
            words += ["--sandbox"] if value == "workspace" else []
            continue
        words.append("--" + name.replace("_", "-"))
        if value is not True:
            words.append(value)
    args = parser().parse_args(words)
    terminal = new_session_config(args, workspace, home=home)
    terminal.update(helpers=args.subagents, helper_requests=12, effort=args.effort)
    protocol = resolve_open(values, home=home)
    # --approval always is an old form: the terminal says once what to use now.
    said = terminal.pop("notices")
    assert said[0].startswith("--approval always is no longer needed")
    assert protocol["config"].pop("notices", []) == said[1:]
    assert protocol["config"] == terminal
    assert terminal["limits"]["max_turns"] == 7
    assert terminal["model"]["model"] == "local-fixture"
    assert protocol["action"] == "new"


def _folders(tmp_path, configured=""):
    home, workspace = tmp_path / "home", tmp_path / "workspace"
    (home / ".gearfifth").mkdir(parents=True)
    workspace.mkdir()
    (home / ".gearfifth/config.toml").write_text(
        'provider = "openai-compatible"\nmodel = "fixture"\n'
        f'endpoint = "http://127.0.0.1:9/v1"\n{configured}'
    )
    return home, workspace


def test_sandbox_mode_has_the_network_on_unless_the_users_isolation_turns_it_off(tmp_path):
    from gearfifth.execution import default_backend

    if default_backend() is None:
        pytest.skip("this platform has no OS isolation backend")
    home, workspace = _folders(tmp_path / "on")
    for words in (["--sandbox"], ["--sandbox", "workspace"]):
        config = new_session_config(parser().parse_args(words), workspace, home=home)
        assert config["enforcement"]["kind"] == "os" and config["enforcement"]["network"] is True
    # A frontend may still ask for the read-only sandbox (open's sandbox), as before.
    opened = resolve_open({"workspace": str(workspace), "sandbox": "read-only"}, home=home)
    assert opened["config"]["enforcement"]["fs"] == "read_only"
    assert opened["config"]["enforcement"]["network"] is True
    # A sandbox the user's configuration turns on, without a network setting: on.
    isolation = f'[isolation]\nkind = "os"\nbackend = "{default_backend()}"\n'
    home, workspace = _folders(tmp_path / "written", isolation + 'fs = "workspace_write"\n')
    config = new_session_config(parser().parse_args([]), workspace, home=home)
    assert config["enforcement"]["network"] is True
    # network = false keeps working, also when --sandbox chooses the sandbox.
    off = isolation + 'fs = "workspace_write"\nnetwork = false\n'
    home, workspace = _folders(tmp_path / "off", off)
    for words in ([], ["--sandbox"]):
        config = new_session_config(parser().parse_args(words), workspace, home=home)
        assert config["enforcement"]["network"] is False
    protocol = resolve_open({"workspace": str(workspace), "sandbox": "workspace"}, home=home)
    assert protocol["config"]["enforcement"]["network"] is False


def test_sandbox_network_is_accepted_and_said_to_be_no_longer_needed(tmp_path):
    from gearfifth.runtime_settings import SANDBOX_NETWORK_NOTE

    assert SANDBOX_NETWORK_NOTE == (
        "Sandbox has the network on; --sandbox-network is no longer needed."
    )
    home, workspace = _folders(tmp_path)
    config = new_session_config(parser().parse_args(["--sandbox-network"]), workspace, home=home)
    assert config["notices"] == [SANDBOX_NETWORK_NOTE]
    assert config["enforcement"] == {"kind": "host"}
    opened = resolve_open({"workspace": str(workspace), "sandbox_network": True}, home=home)
    assert opened["config"]["notices"] == [SANDBOX_NETWORK_NOTE]


def test_auto_in_the_users_configuration_runs_on_this_computer(tmp_path):
    home, workspace = _folders(tmp_path, 'approval = "auto"\n')
    config = new_session_config(parser().parse_args([]), workspace, home=home)
    assert config["approval"] == "auto" and config["enforcement"] == {"kind": "host"}


async def test_cli_keeps_legacy_three_argument_config_loader_seam(tmp_path, monkeypatch):
    from gearfifth import cli

    monkeypatch.setenv("HOME", str(tmp_path))
    config = default_config()
    # Without a model, a run stops before the runtime with how to choose one.
    config["model"]["model"] = "m"
    calls = []

    def loader(workspace, overrides, trust_project):
        calls.append((workspace, overrides, trust_project))
        return copy.deepcopy(config)

    class ReachedRuntime(Exception):
        pass

    async def runtime(*args, **kwargs):
        raise ReachedRuntime

    monkeypatch.setattr(cli, "load_config", loader)
    monkeypatch.setattr(cli, "open_runtime", runtime)
    args = parser().parse_args(
        ["--workspace", str(tmp_path), "--provider", "ollama", "--json", "Task"]
    )
    with pytest.raises(ReachedRuntime):
        await cli.run(args)
    assert len(calls) == 1
    assert calls[0][0] == tmp_path.resolve()
    assert calls[0][1]["provider"] == "ollama"
    assert calls[0][2] is False


async def test_shared_status_command_does_not_import_cli(monkeypatch):
    import builtins

    from gearfifth.commands import SessionCommands

    original = builtins.__import__

    def no_cli(name, *args, **kwargs):
        assert name not in {"cli", "gearfifth.cli"}, "Shared command imported its terminal frontend"
        return original(name, *args, **kwargs)

    config = default_config()
    config.update(workspace="/fixture", api_key_env="TEAM_MODEL_KEY", effort="low")
    config["model"]["endpoint"] = "http://127.0.0.1:8899"
    expected, actual = io.StringIO(), io.StringIO()
    show_status(Presenter(output=expected), config, "fixture-session", "low")
    command = SessionCommands(
        None,
        config,
        None,
        SimpleNamespace(id="fixture-session"),
        Presenter(output=actual),
        None,
        None,
    )
    monkeypatch.setattr(builtins, "__import__", no_cli)
    assert await command.run("/status")
    assert actual.getvalue() == expected.getvalue()
    assert "provider: anthropic at 127.0.0.1:8899 · key from TEAM_MODEL_KEY" in actual.getvalue()


def test_status_renderer_preserves_cli_import_compatibility():
    from gearfifth.cli import show_status as terminal_status

    assert terminal_status is show_status


def test_status_counts_environment_variables_withheld_from_commands(monkeypatch):
    import re

    monkeypatch.setenv("JAVA_HOME", "/opt/example-jdk")
    config = default_config()
    config.update(workspace="/fixture")

    def counts():
        output = io.StringIO()
        show_status(Presenter(output=output), config, "fixture-session", None)
        found = re.search(
            r"commands receive (\d+) environment variables; (\d+) withheld "
            r"\(\[shell\] pass_env adds names\)",
            output.getvalue(),
        )
        return int(found[1]), int(found[2])

    received, withheld = counts()
    config["shell"] = {"pass_env": ["JAVA_HOME"]}
    assert counts() == (received + 1, withheld - 1)


# Resume and fork take isolation at least as strict as the session and the user's
# configuration.


def _resume_args():
    names = ("provider", "model", "endpoint", "api_key_env", "approval", "sandbox")
    return SimpleNamespace(**dict.fromkeys(names), sandbox_network=False, trust_project=False)


def _resumed(tmp_path, saved, configured):
    from gearfifth.runtime_settings import resumed_config

    home, workspace = tmp_path / "home", tmp_path / "workspace"
    (home / ".gearfifth").mkdir(parents=True)
    workspace.mkdir()
    isolation = "".join(f"{key} = {json.dumps(value)}\n" for key, value in configured.items())
    (home / ".gearfifth/config.toml").write_text(
        'provider = "openai-compatible"\nmodel = "fixture"\nendpoint = "http://127.0.0.1:9/v1"\n'
        + f"[isolation]\n{isolation}"
    )
    started = {
        "type": "session_started",
        "workspace": str(workspace),
        "model": {
            "provider": "openai-compatible",
            "model": "fixture",
            "endpoint": "http://127.0.0.1:9/v1",
        },
        "mode": "build",
        "approval": "always",
        "enforcement": saved,
        "limits": {},
    }
    return resumed_config(_resume_args(), workspace, [{"seq": 1, "kind": started}], home=home)


def _sandbox(fs, network=False):
    from gearfifth.execution import default_backend

    return {"kind": "os", "backend": default_backend(), "fs": fs, "network": network}


def test_resume_never_runs_with_less_isolation_than_the_users_configuration(tmp_path):
    from gearfifth.execution import default_backend

    if default_backend() is None:
        pytest.skip("this platform has no OS isolation backend")
    config = _resumed(tmp_path, {"kind": "host"}, _sandbox("read_only"))
    assert config["enforcement"] == _sandbox("read_only")
    assert config["warnings"] == [
        "This session started with commands on this machine (no sandbox); your configuration "
        "asks for the read-only sandbox with network off; using the read-only sandbox with "
        "network off"
    ]


def test_resume_keeps_the_sessions_own_isolation_without_a_notice(tmp_path):
    from gearfifth.execution import default_backend

    if default_backend() is None:
        pytest.skip("this platform has no OS isolation backend")
    config = _resumed(tmp_path, _sandbox("read_only"), {"kind": "host"})
    assert config["enforcement"] == _sandbox("read_only") and config["warnings"] == []
    config = _resumed(tmp_path / "same", _sandbox("workspace_write"), _sandbox("workspace_write"))
    assert config["enforcement"] == _sandbox("workspace_write") and config["warnings"] == []


def test_resume_takes_the_stricter_setting_on_each_side_of_isolation(tmp_path):
    from gearfifth.execution import default_backend

    if default_backend() is None:
        pytest.skip("this platform has no OS isolation backend")
    config = _resumed(tmp_path, _sandbox("read_only", True), _sandbox("workspace_write"))
    assert config["enforcement"] == _sandbox("read_only")
    assert config["warnings"] == [
        "This session started with the read-only sandbox with network on; your configuration "
        "asks for the workspace writes sandbox with network off; using the read-only sandbox "
        "with network off"
    ]


def test_stricter_isolation_orders_each_setting():
    from gearfifth.runtime_settings import stricter_isolation

    host = {"kind": "host"}
    writes = {"kind": "os", "backend": "seatbelt", "fs": "workspace_write", "network": True}
    reads = {**writes, "fs": "read_only", "network": False}
    assert stricter_isolation(host, host) == host
    assert stricter_isolation(host, writes) == writes
    assert stricter_isolation(writes, host) == writes
    assert stricter_isolation(writes, reads) == reads
    assert stricter_isolation(reads, writes) == reads
    assert stricter_isolation(writes, {**writes, "network": False}) == {**writes, "network": False}


def test_resume_refuses_a_session_whose_saved_isolation_is_damaged(tmp_path):
    from gearfifth.protocol import GearFifthError

    with pytest.raises(GearFifthError, match="Session does not start with saved settings"):
        _resumed(tmp_path, "host", {"kind": "host"})


# Resume and fork take the last switch between Ask, Auto and Sandbox, held to the same rules.

HOST = {"kind": "host"}


@pytest.fixture
def switched(tmp_path):
    """Resume a journal of session_started and policy_changed events."""
    from gearfifth.execution import default_backend
    from gearfifth.runtime_settings import resumed_config

    if default_backend() is None:
        pytest.skip("this platform has no OS isolation backend")
    home, workspace = tmp_path / "home", tmp_path / "workspace"
    (home / ".gearfifth").mkdir(parents=True)
    workspace.mkdir()

    def resume(started_on, isolation, *switches, configured="", **options):
        (home / ".gearfifth/config.toml").write_text(
            'provider = "openai-compatible"\nmodel = "fixture"\n'
            f'endpoint = "http://127.0.0.1:9/v1"\n{configured}'
        )
        started = {
            "type": "session_started",
            "workspace": str(workspace),
            "model": {
                "provider": "openai-compatible",
                "model": "fixture",
                "endpoint": "http://127.0.0.1:9/v1",
            },
            "mode": "build",
            "approval": started_on,
            "enforcement": isolation,
            "limits": {},
            "instructions": [],
            "gearfifth_version": "0.3.0",
        }
        events = [{"seq": 1, "kind": started}]
        for seq, switch in enumerate(switches, 2):
            kind = {"type": "policy_changed", "revision": seq, "by": "user", "summary": "Switched"}
            events.append({"seq": seq, "kind": {**kind, **switch}})
        args = {**vars(_resume_args()), **options}
        return resumed_config(SimpleNamespace(**args), workspace, events, home=home)

    return resume


def _auto(fs="workspace_write"):
    """A switch to Auto as Gear Fifth 0.3.0 saved it: inside the OS sandbox."""
    return {"approval": "auto", "enforcement": _sandbox(fs)}


def _sandbox_mode(fs="workspace_write", network=True):
    return {"approval": "remember", "enforcement": _sandbox(fs, network)}


def test_a_session_saved_on_auto_in_the_sandbox_resumes_in_sandbox_mode(switched):
    from gearfifth.policy import approval_mode

    config = switched("remember", HOST, _auto())
    assert config["approval"] == "auto" and config["enforcement"] == _sandbox("workspace_write")
    assert approval_mode(config["approval"], config["enforcement"]) == "sandbox"
    assert config["warnings"] == []
    # When the sandbox fails its self-check, the session continues on Ask, as before.
    assert config["sandbox_fallback"] == {"approval": "remember", "enforcement": HOST}
    # A JSON run cannot answer questions: it gets no fallback and stops instead.
    assert "sandbox_fallback" not in switched("remember", HOST, _auto(), json=True)
    # /ask asks as the session last asked on Ask: every time, for one that did.
    assert config["ask_approval"] == "remember"
    assert switched("always", HOST, _auto())["ask_approval"] == "always"


def test_a_session_saved_on_ask_in_the_sandbox_resumes_in_sandbox_mode(switched):
    from gearfifth.policy import approval_mode

    for approval in ("remember", "always"):
        config = switched(approval, _sandbox("workspace_write"))
        assert approval_mode(config["approval"], config["enforcement"]) == "sandbox"
        assert config["warnings"] == [] and "sandbox_fallback" not in config


def test_a_session_on_auto_on_this_computer_resumes_on_auto(switched):
    config = switched("remember", HOST, {"approval": "auto", "enforcement": HOST})
    assert config["approval"] == "auto" and config["enforcement"] == HOST
    assert config["warnings"] == [] and "sandbox_fallback" not in config
    assert config["ask_approval"] == "remember"


def test_a_switch_into_sandbox_mode_and_back_to_ask_resumes_on_ask(switched):
    ask = {"approval": "remember", "enforcement": HOST}
    config = switched("remember", HOST, _sandbox_mode(), ask)
    assert config["approval"] == "remember" and config["enforcement"] == HOST
    assert config["warnings"] == [] and "sandbox_fallback" not in config


def test_a_session_that_opened_in_the_sandbox_never_falls_back_out_of_it(switched):
    config = switched("auto", _sandbox("workspace_write"))
    assert config["approval"] == "auto" and "sandbox_fallback" not in config
    # Even a record that says it came from this machine changes nothing.
    ask = {"approval": "remember", "enforcement": _sandbox("workspace_write")}
    config = switched("auto", _sandbox("workspace_write"), ask, {**_auto(), "previous": HOST})
    assert config["approval"] == "auto" and "sandbox_fallback" not in config


@pytest.mark.parametrize(
    ("configured", "words"), [("always", "Ask every time"), ("remember", "Ask")]
)
def test_an_approval_in_the_users_configuration_still_holds_a_resumed_session(
    switched, configured, words
):
    auto = {"approval": "auto", "enforcement": HOST}
    config = switched("remember", HOST, auto, configured=f'approval = "{configured}"\n')
    assert config["approval"] == configured and config["enforcement"] == HOST
    assert config["warnings"] == [
        f"This session was last set to Auto; your configuration asks for {words}; using {words}"
    ]
    # A session that ran in the sandbox stays there, in Sandbox mode: it never
    # isolates less than it did, and the approval only says how /ask asks.
    config = switched("remember", HOST, _auto(), configured=f'approval = "{configured}"\n')
    assert config["approval"] == configured
    assert config["enforcement"] == _sandbox("workspace_write")
    assert config["warnings"] == []
    assert config["sandbox_fallback"] == {"approval": configured, "enforcement": HOST}
    # A stricter --approval is the user's own choice and needs no notice.
    config = switched("remember", HOST, auto, approval="always")
    assert config["approval"] == "always" and config["warnings"] == []


def test_the_users_isolation_still_holds_a_resumed_session(switched):
    isolation = "".join(
        f"{key} = {json.dumps(value)}\n" for key, value in _sandbox("read_only").items()
    )
    config = switched("remember", HOST, _auto(), configured=f"[isolation]\n{isolation}")
    assert config["approval"] == "auto" and config["enforcement"] == _sandbox("read_only")
    assert config["warnings"] == [
        "This session was last set to the workspace writes sandbox with network off; your "
        "configuration asks for the read-only sandbox with network off; using the read-only "
        "sandbox with network off"
    ]
    # Before the sandbox, the user's own sandbox applied too: there is nothing outside it.
    assert "sandbox_fallback" not in config and config["ask_approval"] == "remember"
    # A session on Auto on this computer resumes in the sandbox your configuration selects.
    auto = {"approval": "auto", "enforcement": HOST}
    config = switched("remember", HOST, auto, configured=f"[isolation]\n{isolation}")
    assert config["enforcement"] == _sandbox("read_only")


def test_a_session_saved_by_the_first_release_resumes_as_it_was_saved(switched):
    from gearfifth.protocol import GearFifthError

    # Release 0.3.0 asked every time by default and wrote no approval in this event.
    older = {"revision": 1, "by": "user", "summary": "Policy changed"}
    config = switched("always", HOST, older)
    assert config["approval"] == "always" and config["enforcement"] == HOST
    assert config["warnings"] == [] and "sandbox_fallback" not in config
    with pytest.raises(GearFifthError, match="would ask less than this session's always"):
        switched("always", HOST, approval="remember")


def test_a_damaged_switch_record_is_refused(switched):
    from gearfifth.protocol import GearFifthError

    with pytest.raises(GearFifthError, match="damaged approval or isolation"):
        switched("remember", HOST, {"approval": "never", "enforcement": HOST})
    with pytest.raises(GearFifthError, match="damaged approval or isolation"):
        switched("remember", HOST, {"approval": "auto", "enforcement": "sandbox"})


def test_resume_warns_when_a_model_is_near_a_declared_server(tmp_path):
    """B7-12 / V7-5 on resume: --model lcoal/x stays on the session's server, with a warning."""
    from gearfifth.runtime_settings import resumed_config

    home, workspace = tmp_path / "home", tmp_path / "workspace"
    (home / ".gearfifth").mkdir(parents=True)
    workspace.mkdir()
    (home / ".gearfifth/config.toml").write_text(
        'provider = "openai-compatible"\nmodel = "fixture"\nendpoint = "http://127.0.0.1:9/v1"\n'
        '[providers.local]\nendpoint = "http://127.0.0.1:8/v1"\n'
    )
    started = {
        "type": "session_started",
        "workspace": str(workspace),
        "model": {
            "provider": "openai-compatible",
            "model": "fixture",
            "endpoint": "http://127.0.0.1:9/v1",
        },
        "mode": "build",
        "approval": "always",
        "enforcement": {"kind": "host"},
        "limits": {},
    }
    args = _resume_args()
    args.model = "lcoal/small"
    config = resumed_config(args, workspace, [{"seq": 1, "kind": started}], home=home)
    assert config["model"]["model"] == "lcoal/small"
    assert any(w.startswith('--model = "lcoal/small" is a model ID') for w in config["warnings"])


@pytest.mark.parametrize("field", ["enforcement", "model"])
def test_resume_refuses_deeply_nested_saved_settings_plainly(tmp_path, field):
    from gearfifth.protocol import GearFifthError
    from gearfifth.runtime_settings import resumed_config

    home, workspace = tmp_path / "home", tmp_path / "workspace"
    (home / ".gearfifth").mkdir(parents=True)
    workspace.mkdir()
    (home / ".gearfifth/config.toml").write_text(
        'provider = "openai-compatible"\nmodel = "fixture"\nendpoint = "http://127.0.0.1:9/v1"\n'
    )
    deep = "x"
    for _ in range(5000):
        deep = [deep]
    started = {
        "type": "session_started",
        "workspace": str(workspace),
        "model": {"provider": "openai-compatible", "model": "fixture"},
        "mode": "build",
        "approval": "always",
        "enforcement": {"kind": "host"},
        "limits": {},
    }
    started[field] = {**started[field], "kind" if field == "enforcement" else "model": deep}
    with pytest.raises(
        GearFifthError, match="Session (does not start with saved settings|has a damaged model)"
    ):
        resumed_config(_resume_args(), workspace, [{"seq": 1, "kind": started}], home=home)


def test_resume_keeps_a_saved_model_with_a_shallow_table(tmp_path):
    """V7-16: an SDK provider's info() may carry a table; only deep nesting is refused."""
    from gearfifth.runtime_settings import resumed_config

    home, workspace = tmp_path / "home", tmp_path / "workspace"
    (home / ".gearfifth").mkdir(parents=True)
    workspace.mkdir()
    (home / ".gearfifth/config.toml").write_text(
        'provider = "openai-compatible"\nmodel = "fixture"\nendpoint = "http://127.0.0.1:9/v1"\n'
    )
    started = {
        "type": "session_started",
        "workspace": str(workspace),
        "model": {
            "provider": "openai-compatible",
            "model": "fixture",
            "endpoint": "http://127.0.0.1:9/v1",
            "deployment": {"region": "eu-west", "tags": ["a", "b"]},
        },
        "mode": "build",
        "approval": "always",
        "enforcement": {"kind": "host"},
        "limits": {},
    }
    config = resumed_config(_resume_args(), workspace, [{"seq": 1, "kind": started}], home=home)
    assert config["model"]["deployment"] == {"region": "eu-west", "tags": ["a", "b"]}
