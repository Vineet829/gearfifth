"""The key variable of every model server preset is withheld from what the agent starts.

Each key variable in ``PRESET_KEY_VARIABLES`` follows the rule that
``ANTHROPIC_API_KEY`` and ``OPENAI_API_KEY`` follow: commands receive only an
allowlisted environment, a list that names a key variable for commands, hooks,
language servers or MCP servers is refused, and an embedder's own dictionary that
names one still does not pass it. A name that only looks like one is passed as
before. Offline: the server in use is a loopback imitation that checks the key
header, and every key value is made up.
"""

import json
import os
import sys

import pytest
from loopback_models import ModelServer, chat_chunks

from gearfifth.config import default_config, load_config, project_servers
from gearfifth.execution import PROVIDER_KEY_VARIABLES, Executor, passed_variables
from gearfifth.mcp import McpTool
from gearfifth.protocol import GearFifthError
from gearfifth.providers.presets import PRESET_KEY_VARIABLES
from gearfifth.runtime import open_runtime
from gearfifth.tools.lsp import LspTool

VARIABLES = sorted(PRESET_KEY_VARIABLES)
# The server in use: Groq's preset at a loopback address.
IN_USE = "GROQ_API_KEY"


def made_up(name: str) -> str:
    return f"made-up-{name.lower().replace('_', '-')}"


def lookalike(variable: str) -> str:
    """A name that contains the key variable's name but is not a key variable."""
    return f"PROJECT_{variable}"


@pytest.fixture
def places(tmp_path, monkeypatch):
    home, workspace = tmp_path / "home", tmp_path / "workspace"
    (home / ".gearfifth").mkdir(parents=True, mode=0o700)
    workspace.mkdir()
    monkeypatch.setenv("HOME", str(home))
    for name in VARIABLES:
        monkeypatch.setenv(name, made_up(name))
    return home, workspace


def write_user_config(home, text):
    (home / ".gearfifth/config.toml").write_text(text)


def test_every_preset_key_variable_is_withheld_like_the_built_in_ones():
    assert {"ANTHROPIC_API_KEY", "OPENAI_API_KEY", IN_USE} <= PRESET_KEY_VARIABLES
    assert PRESET_KEY_VARIABLES <= PROVIDER_KEY_VARIABLES


@pytest.mark.parametrize("variable", VARIABLES)
async def test_a_command_run_by_the_agent_never_sees_a_preset_key_variable(
    places, monkeypatch, variable
):
    home, workspace = places
    similar = lookalike(variable)
    monkeypatch.setenv(similar, "lookalike-value")
    script = f'printf "[%s|%s]" "${{{variable}-unset}}" "${{{similar}-unset}}"'
    # A hook before the command writes what it sees.
    seen_by_hook = home / "hook-saw.txt"
    hook = (
        f"import os, pathlib; pathlib.Path({str(seen_by_hook)!r}).write_text("
        f"os.environ.get({variable!r}, 'unset') + '|' + os.environ.get({similar!r}, 'unset'))"
    )
    keys = []

    def respond(seen):
        keys.append(seen.headers.get("authorization"))
        if seen.headers.get("authorization") != f"Bearer {made_up(IN_USE)}":
            return 401, {"error": {"message": "fixture refusal: wrong key"}}
        if any(message.get("role") == "tool" for message in seen.body["messages"]):
            return 200, chat_chunks(text="done")
        return 200, chat_chunks(calls=[("shell", json.dumps({"command": script}))])

    async def approve(_request):
        return {"decision": "approve", "scope": "once"}

    async with ModelServer({("POST", "/v1/chat/completions"): respond}) as server:
        # A preset's key goes only to its own address unless the declaration names it.
        write_user_config(
            home,
            f'model = "groq/m"\n[providers.groq]\nendpoint = "{server.url}/v1"\n'
            f'api_key_env = "{IN_USE}"\n'
            f"[hooks.seen]\ncommand = {json.dumps(sys.executable)}\n"
            f'args = ["-c", {json.dumps(hook)}]\ntools = ["shell"]\n',
        )
        settings = load_config(workspace, home=home)
        # An embedder's own dictionary skips the configuration's refusal.
        settings["shell"] = {"pass_env": [variable, similar]}
        runtime = await open_runtime(settings, workspace, home=home, approver=approve)
        try:
            report = await runtime.send("show the variables")
            events = [event["kind"] for event in runtime.session.events]
            finished = [kind["result"] for kind in events if kind["type"] == "tool_finished"]
        finally:
            await runtime.close()
    assert report["stop"] == "completed" and report["final_text"] == "done"
    # The key of the server in use still authenticated every request.
    assert keys == [f"Bearer {made_up(IN_USE)}"] * 2
    assert finished[0]["status"] == "success"
    assert "[unset|lookalike-value]" in finished[0]["output"]
    assert seen_by_hook.read_text() == "unset|lookalike-value"
    # Gear Fifth's own environment keeps the variable, so /model can still use it.
    assert os.environ[variable] == made_up(variable)


@pytest.mark.parametrize("variable", VARIABLES)
def test_a_list_that_names_a_preset_key_variable_is_refused(places, variable):
    home, workspace = places
    similar = lookalike(variable)
    assert passed_variables({"shell": {"pass_env": [variable, similar]}}) == (similar,)
    write_user_config(home, f'[shell]\npass_env = ["{similar}"]\n')
    assert load_config(workspace, home=home)["shell"] == {"pass_env": [similar]}
    for text, refusal in (
        (f'[shell]\npass_env = ["{similar}", "{variable}"]\n', "shell.pass_env cannot name"),
        (
            f'[mcp_servers.tracker]\ncommand = "/bin/echo"\nenv = ["{variable}"]\n',
            "mcp_servers.tracker cannot use",
        ),
        (
            '[mcp_servers.tracker]\nurl = "https://mcp.example.test/mcp"\n'
            f'bearer_token_env = "{variable}"\n',
            "mcp_servers.tracker cannot use",
        ),
        (
            '[lsp_servers.py]\ncommand = "/bin/echo"\nlanguages = { ".py" = "python" }\n'
            f'env = ["{variable}"]\n',
            "lsp_servers.py cannot use",
        ),
    ):
        write_user_config(home, text)
        with pytest.raises(GearFifthError, match=f"{refusal} {variable}"):
            load_config(workspace, home=home)
    # An MCP server built without a configuration is refused the same way.
    environ = {"PATH": "/usr/bin:/bin", variable: made_up(variable), similar: "lookalike-value"}
    with pytest.raises(GearFifthError, match=f"mcp_servers.tracker cannot use {variable}"):
        McpTool({"tracker": {"command": "/bin/echo", "env": [variable]}}, env=environ)
    McpTool({"tracker": {"command": "/bin/echo", "env": [similar]}}, env=environ)
    # And so is a language server.
    executor = Executor(workspace)
    server = {"command": "/bin/echo", "languages": {".py": "python"}}
    with pytest.raises(GearFifthError, match=f"lsp_servers.py cannot use {variable}"):
        LspTool(workspace, {"py": {**server, "env": [variable]}}, executor=executor, env=environ)
    tool = LspTool(workspace, {"py": {**server, "env": [similar]}}, executor=executor, env=environ)
    assert tool.servers["py"][1][similar] == "lookalike-value"
    executor.close()
    # A project's .mcp.json cannot pass one on through ${VAR} either.
    (workspace / ".mcp.json").write_text(
        json.dumps(
            {
                "mcpServers": {
                    "named": {"command": "server", "env": {"KEY": f"${{{variable}}}"}},
                    "similar": {"command": "server", "env": {"KEY": f"${{{similar}}}"}},
                }
            }
        )
    )
    found, _ = project_servers(workspace, default_config(), environ, home)
    refused = {item["name"]: item["refused"] for item in found}
    assert refused["named"].startswith(f"it uses {variable}, which holds")
    assert refused["similar"] is None
