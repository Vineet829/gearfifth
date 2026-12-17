"""Configuration and bounded instruction loading preserve trust boundaries."""

import os
import re
from pathlib import Path

import pytest

from gearfifth.config import load_config
from gearfifth.instructions import (
    check_file,
    load_folder_instructions,
    load_instructions,
    read_text,
)
from gearfifth.modes import ASK_IN_PLAN, mode_list
from gearfifth.protocol import GearFifthError
from gearfifth.skills import load_skills, split_frontmatter


@pytest.fixture
def folders(tmp_path):
    root, home = tmp_path / "project", tmp_path / "home"
    (root / ".gearfifth").mkdir(parents=True)
    (home / ".gearfifth").mkdir(parents=True)
    return root.resolve(), home.resolve()


def write_config(directory: Path, text: str):
    (directory / ".gearfifth/config.toml").write_text(text)


def test_layering_clears_inherited_credentials_when_switching_provider(folders):
    root, home = folders
    write_config(
        home,
        'provider="anthropic"\nmodel="old"\nendpoint="https://private.example"\napi_key_env="PRIVATE_KEY"',
    )
    config = load_config(root, {"provider": "ollama", "model": "qwen"}, home=home)
    assert config["model"] == {"provider": "ollama", "model": "qwen"}
    assert "api_key_env" not in config
    assert config["approval"] == "remember"
    assert config["enforcement"] == {"kind": "host"}


@pytest.mark.parametrize(
    "project",
    [
        'provider="ollama"',
        'endpoint="http://127.0.0.1"',
        'api_key_env="KEY"',
        '[isolation]\nkind="host"',
        # B7-3: the model, and with it the server that receives the code and the key.
        'model="other"',
        'model="hosted/big"',
        '[model_roles.subagent]\nmodel="x"',
    ],
)
def test_trusted_project_cannot_choose_credentials_or_isolation(folders, project):
    root, home = folders
    write_config(root, project)
    with pytest.raises(GearFifthError, match="Project config cannot"):
        load_config(root, trust_project=True, home=home)
    config = load_config(root, home=home)
    assert config["warnings"]


@pytest.mark.parametrize(
    "project,names",
    [
        ('[hooks.check]\ncommand = "/usr/bin/true"', "hooks"),
        ("[browser]\nenabled = true", "browser"),
        ('provider = "ollama"\n[hooks.check]\ncommand = "/usr/bin/true"', "hooks, provider"),
    ],
)
def test_the_project_config_refusal_names_the_settings_it_refuses(folders, project, names):
    root, home = folders
    write_config(root, project)
    with pytest.raises(GearFifthError) as refused:
        load_config(root, trust_project=True, home=home)
    assert refused.value.message.startswith(f"Project config cannot set {names}: ")
    assert str(root / ".gearfifth/config.toml") in refused.value.message


@pytest.mark.parametrize(
    "user,project",
    [
        ('mode="plan"', 'mode="build"'),
        ('mode="ask"', 'mode="tdd"'),
        ('mode="tdd"', 'mode="build"'),
        ('approval="always"', 'approval="remember"'),
    ],
)
def test_project_cannot_weaken_workflow(folders, user, project):
    root, home = folders
    write_config(home, user)
    write_config(root, project)
    with pytest.raises(GearFifthError, match="Project config cannot"):
        load_config(root, trust_project=True, home=home)


@pytest.mark.parametrize("where", ["user", "project", "option", "everywhere"])
def test_mode_ask_in_a_settings_file_or_an_option_selects_plan_and_says_so_once(folders, where):
    root, home = folders
    if where in {"user", "everywhere"}:
        write_config(home, 'mode="ask"')
    if where in {"project", "everywhere"}:
        write_config(root, 'mode="ask"')
    option = {"mode": "ask"} if where in {"option", "everywhere"} else None
    config = load_config(root, option, trust_project=True, home=home)
    assert config["mode"] == "plan"
    assert config["notices"] == [ASK_IN_PLAN]
    # Without it, no line.
    write_config(home, 'mode="plan"')
    write_config(root, "")
    assert "notices" not in load_config(root, trust_project=True, home=home)


def test_ask_with_the_same_action_answer_is_the_default_and_a_project_may_only_tighten_it(
    folders,
):
    root, home = folders
    assert load_config(root, home=home)["approval"] == "remember"
    write_config(root, 'approval="always"')
    assert load_config(root, trust_project=True, home=home)["approval"] == "always"
    write_config(root, 'approval="auto"')
    with pytest.raises(GearFifthError, match="Project config cannot weaken"):
        load_config(root, trust_project=True, home=home)


def test_an_approval_written_in_a_file_is_one_setting_apart_from_the_option(folders):
    # Resume, fork and /ask read what a configuration file wrote from this one key;
    # the built-in default and --approval write nothing there.
    root, home = folders
    assert "approval_written" not in load_config(root, {"approval": "always"}, home=home)
    write_config(home, 'approval="remember"')
    config = load_config(root, {"approval": "always"}, home=home)
    assert config["approval"] == "always" and config["approval_written"] == "remember"
    assert not {key for key in config if key.startswith("approval_")} - {"approval_written"}


def test_project_limits_can_only_tighten_and_denied_tools_accumulate(folders):
    root, home = folders
    write_config(home, 'denied_tools=["shell"]\n[limits]\nmax_turns=10\ntool_output_max_bytes=4096')
    write_config(root, 'denied_tools=["write"]\n[limits]\nmax_turns=40\ntool_output_max_bytes=1024')
    config = load_config(root, trust_project=True, home=home)
    assert config["denied_tools"] == ["shell", "write"]
    assert config["limits"]["max_turns"] == 10
    assert config["limits"]["tool_output_max_bytes"] == 1024


@pytest.mark.parametrize(
    "invalid",
    [
        'api_key_env="sk-bad-key"',
        'surprise="value"',
        "[limits]\nmax_turns=0",
        "[limits]\nmax_turns=true",
        "[limits]\nmax_turns=-1",
        '[limits]\ncompact_for="cost"',
        "[limits.prices]\ncache_read=0.1\ncache_write=1.2",
        "[limits.prices]\ncache_read=nan\ncache_write=1.2\noutput=4",
        'approval="sometimes"',
        '[isolation]\nkind="os"\nbackend="seatbelt"\nfs="full"',
        'mode="mystery"',
    ],
)
def test_invalid_configuration_fails_closed(folders, invalid):
    root, home = folders
    write_config(home, invalid)
    with pytest.raises(GearFifthError):
        load_config(root, home=home)


def test_auto_in_a_file_runs_on_this_computer_and_isolation_selects_the_sandbox(folders):
    from gearfifth.execution import default_backend
    from gearfifth.policy import approval_mode

    root, home = folders
    write_config(home, 'approval="auto"')
    config = load_config(root, home=home)
    assert approval_mode(config["approval"], config["enforcement"]) == "auto"
    if default_backend() is None:
        return
    # [isolation] selects the sandbox, so it is Sandbox mode, with the network on unless
    # the file turns it off.
    isolation = f'[isolation]\nkind="os"\nbackend="{default_backend()}"\nfs="workspace_write"'
    write_config(home, 'approval="auto"\n' + isolation)
    config = load_config(root, home=home)
    assert approval_mode(config["approval"], config["enforcement"]) == "sandbox"
    assert config["enforcement"]["network"] is True
    assert config["isolation_written"]["network"] is True
    write_config(home, isolation + "\nnetwork=false")
    assert load_config(root, home=home)["enforcement"]["network"] is False


def test_prices_are_converted_to_integer_ratios(folders):
    root, home = folders
    write_config(
        home,
        '[limits]\ncompact_for="cost"\n[limits.prices]\ncache_read=0.1\ncache_write=1.25\noutput=5.0',
    )
    assert load_config(root, home=home)["limits"]["prices"] == {
        "cache_read": 100,
        "cache_write": 1250,
        "output": 5000,
    }


def test_project_config_link_outside_workspace_is_rejected(folders):
    root, home = folders
    write_config(home, 'model="outside"')
    (root / ".gearfifth/config.toml").symlink_to(home / ".gearfifth/config.toml")
    # Same user/project file is intentionally read once as user configuration.
    assert len(load_config(root, trust_project=True, home=home)["sources"]) == 1
    (root / ".gearfifth/config.toml").unlink()
    outside = home / "other.toml"
    outside.write_text('model="outside"')
    (root / ".gearfifth/config.toml").symlink_to(outside)
    with pytest.raises(GearFifthError, match="outside the workspace"):
        load_config(root, trust_project=True, home=home)


def test_instructions_precedence_fallback_and_budget(folders):
    root, home = folders
    nested = root / "src/api"
    nested.mkdir(parents=True)
    (home / ".gearfifth/AGENTS.md").write_text("global")
    (root / "AGENTS.md").write_text("root")
    (root / "CLAUDE.md").write_text("unused")
    (nested / "CLAUDE.md").write_text("nested")
    loaded = load_instructions(root, nested, home, 4096)
    assert [Path(source["path"]).name for source in loaded["sources"]] == [
        "AGENTS.md",
        "AGENTS.md",
        "CLAUDE.md",
    ]
    assert "unused" not in loaded["text"]
    assert (
        loaded["text"].index("global")
        < loaded["text"].index("root")
        < loaded["text"].index("nested")
    )
    source, text = load_folder_instructions(root, nested, 3 + len("\n[truncated]\n"))
    assert text == "nes\n[truncated]\n" and source["truncated"]
    assert len(load_instructions(root, nested, home, 80)["text"].encode()) <= 80


def test_symlinked_instructions_and_replaced_parent_are_refused(folders):
    root, home = folders
    rules, other = root / "rules", root / "other"
    rules.mkdir()
    other.mkdir()
    (rules / "AGENTS.md").write_text("allowed")
    (other / "AGENTS.md").write_text("secret")
    path = check_file(rules / "AGENTS.md", True, root)
    rules.rename(root / "saved")
    rules.symlink_to(other, target_is_directory=True)
    with pytest.raises(GearFifthError):
        read_text(path, 100)
    (root / "AGENTS.md").symlink_to(other / "AGENTS.md")
    result = load_instructions(root, home=home)
    assert not result["sources"]
    assert "symlinked" in result["warnings"][0]
    with pytest.raises(GearFifthError, match="outside"):
        load_folder_instructions(root, home)


def test_instruction_bytes_do_not_split_utf8(folders):
    root, _ = folders
    file = root / "AGENTS.md"
    file.write_text("ééé")
    assert read_text(file, 3) == ("é", True)


def test_skill_metadata_and_project_override_are_bounded(folders):
    root, home = folders
    for directory, body in ((home, "global"), (root, "project")):
        folder = directory / ".gearfifth/skills/pdf"
        folder.mkdir(parents=True)
        (folder / "SKILL.md").write_text(
            f"---\nname: pdf\ndescription: >\n  Read a PDF\n  carefully.\n---\n{body}"
        )
    loaded = load_skills(root, home)
    # The user's own skill wins over a project skill of the same name, and is said.
    assert loaded["skills"][0]["body"] == "global"
    assert loaded["skills"][0]["description"] == "Read a PDF carefully."
    assert loaded["warnings"] == [
        "Project skill pdf not used: your own skill with that name comes first"
    ]
    folder = root / ".gearfifth/skills/bad"
    folder.mkdir()
    (folder / "SKILL.md").write_text("no frontmatter")
    assert "no frontmatter" in load_skills(root, home)["warnings"][0]
    assert split_frontmatter("---\r\nname: 'pdf'\r\n---\r\nbody") == ({"name": "pdf"}, "body")


def test_skill_catalog_rejects_unbounded_directory(folders):
    root, home = folders
    directory = root / ".gearfifth/skills"
    directory.mkdir()
    for number in range(513):
        (directory / str(number)).mkdir()
    loaded = load_skills(root, home)
    assert loaded["skills"] == []
    assert "more than 512" in loaded["warnings"][0]


def test_configuration_errors_name_the_field_the_file_and_the_toml_line(folders):
    root, home = folders
    user = home / ".gearfifth/config.toml"
    cases = {
        'model="m"\nmodle="typo"\n': (
            f'Unknown field "modle" (did you mean "model"?) in {user}; known fields: '
        ),
        "[limits]\nmax_turn=5\n": (
            f'Unknown field "limits.max_turn" (did you mean "limits.max_turns"?) in {user}; '
            "known fields: "
        ),
        'zzz="x"\n': f'Unknown field "zzz" in {user}; known fields: ',
        "[limits.prices]\ncache_read=1\ncache_write=1\noutput=1\nextra=1\n": (
            f'Unknown field "limits.prices.extra" in {user}'
        ),
        'model="m"\nmode = \n': f"Invalid TOML in {user}: ",
        "limits = 5\n": f"limits must be a table in {user}",
    }
    for text, expected in cases.items():
        write_config(home, text)
        with pytest.raises(GearFifthError) as caught:
            load_config(root, home=home)
        assert caught.value.message.startswith(expected), caught.value.message
    write_config(home, 'model="m"\nmode = \n')
    with pytest.raises(GearFifthError, match="line 2"):
        load_config(root, home=home)
    write_config(home, 'model="m"\nmodle="typo"\n')
    with pytest.raises(GearFifthError, match="known fields: .*model"):
        load_config(root, home=home)
    (home / ".gearfifth/config.toml").unlink()
    write_config(root, "surprise=1\n")
    project = root / ".gearfifth/config.toml"
    with pytest.raises(GearFifthError, match=f'Unknown field "surprise" in {project}'):
        load_config(root, trust_project=True, home=home)


def test_spending_limit_is_refused_while_reading_the_configuration(folders):
    root, home = folders
    write_config(home, 'model="m"\n[limits]\nmax_spend_usd=1.0\n')
    with pytest.raises(GearFifthError) as caught:
        load_config(root, home=home)
    message = caught.value.message
    assert "limits.max_spend_usd is not supported" in message and "no price data yet" in message
    assert str(home / ".gearfifth/config.toml") in message


def test_shell_pass_env_is_user_only_and_never_names_a_provider_key(folders):
    root, home = folders
    assert load_config(root, home=home)["shell"] == {"pass_env": []}
    write_config(home, '[shell]\npass_env = ["JAVA_HOME", "VIRTUAL_ENV", "JAVA_HOME"]\n')
    assert load_config(root, home=home)["shell"] == {"pass_env": ["JAVA_HOME", "VIRTUAL_ENV"]}
    write_config(root, '[shell]\npass_env = ["NODE_OPTIONS"]\n')
    with pytest.raises(GearFifthError, match="Project config cannot .*shell environment"):
        load_config(root, trust_project=True, home=home)
    (root / ".gearfifth/config.toml").unlink()
    for listed, overrides in (
        ("ANTHROPIC_API_KEY", {}),
        ("OPENAI_API_KEY", {}),
        ("TEAM_MODEL_KEY", {"api_key_env": "TEAM_MODEL_KEY"}),
    ):
        write_config(home, f'[shell]\npass_env = ["JAVA_HOME", "{listed}"]\n')
        with pytest.raises(GearFifthError, match=f"shell.pass_env cannot name {listed}:"):
            load_config(root, overrides, home=home)
    for invalid in ('pass_env = "JAVA_HOME"', 'pass_env = ["JAVA HOME"]', 'pass = ["X"]'):
        write_config(home, f"[shell]\n{invalid}\n")
        with pytest.raises(GearFifthError, match="shell"):
            load_config(root, home=home)


@pytest.mark.parametrize(
    "server",
    [
        'command = "/bin/echo"\nenv = ["ANTHROPIC_API_KEY"]',
        'command = "/bin/echo"\nenv = ["SERVER_TOKEN", "OPENAI_API_KEY"]',
        'url = "https://mcp.example.test/mcp"\nbearer_token_env = "OPENAI_API_KEY"',
    ],
)
@pytest.mark.parametrize("model", ['provider = "ollama"\nmodel = "qwen"', 'model = "m"'])
def test_no_mcp_server_gets_a_model_key_variable_whichever_model_is_configured(
    folders, server, model
):
    root, home = folders
    write_config(home, f"{model}\n[mcp_servers.tracker]\n{server}\n")
    with pytest.raises(GearFifthError, match="mcp_servers.tracker cannot use [A-Z]+_API_KEY: "):
        load_config(root, home=home)


def test_value_errors_name_the_field_the_value_the_file_and_the_allowed_range(folders):
    root, home = folders
    user = home / ".gearfifth/config.toml"
    cases = {
        "[limits]\nmax_turns = 0\n": (
            f"limits.max_turns = 0 in {user}: use a whole number from 1 to 10000"
        ),
        '[limits]\nmax_turns = "10"\n': (
            f'limits.max_turns = "10" in {user}: use a whole number from 1 to 10000'
        ),
        'mode = "plann"\n': f'mode = "plann" in {user}: use {mode_list()}',
        'approval = "sometimes"\n': (
            f'approval = "sometimes" in {user}: use always, remember or auto'
        ),
        "model = 5\n": f"model = 5 in {user}: use text",
        "[teams]\nmax_subagents = 99\n": (
            f"teams.max_subagents = 99: use a whole number from 1 to 8 (in {user})"
        ),
        "[teams]\nmax_subagent = 2\n": 'Unknown field "teams.max_subagent" (did you mean',
    }
    for text, expected in cases.items():
        write_config(home, text)
        with pytest.raises(GearFifthError) as caught:
            load_config(root, home=home)
        assert caught.value.message.startswith(expected), caught.value.message
    write_config(home, "[limits]\ncommand_timeout_ms = 9000\nmax_command_timeout_ms = 5000\n")
    with pytest.raises(
        GearFifthError, match="use at most limits.max_command_timeout_ms \\(5000\\)"
    ):
        load_config(root, home=home)


@pytest.mark.skipif(os.geteuid() == 0, reason="file permissions do not limit root")
def test_unreadable_instruction_files_are_skipped_with_a_plain_notice(folders):
    root, home = folders
    (root / "AGENTS.md").write_text("top")
    (root / "sub").mkdir()
    (root / "sub/AGENTS.md").write_text("sub")
    for path in (root / "AGENTS.md", root / "sub/AGENTS.md"):
        path.chmod(0)
    try:
        loaded = load_instructions(root, root, home)
        assert loaded["text"] == "" and not loaded["sources"]
        (warning,) = loaded["warnings"]
        assert (
            warning
            == f"Skipped instruction file: {root / 'AGENTS.md'} cannot be read: permission denied"
        )
        # Skipped: nothing to follow, so it does not hold back an action in that folder.
        assert load_folder_instructions(root, root / "sub") is None
    finally:
        for path in (root / "AGENTS.md", root / "sub/AGENTS.md"):
            path.chmod(0o600)


def test_linked_subfolder_instructions_become_a_notice(folders, tmp_path):
    root, _ = folders
    (root / "sub").mkdir()
    (tmp_path / "elsewhere.md").write_text("outside")
    (root / "sub/AGENTS.md").symlink_to(tmp_path / "elsewhere.md")
    assert load_folder_instructions(root, root / "sub") is None


def test_open_errors_name_the_file_in_plain_words(tmp_path):
    from gearfifth.instructions import open_regular_file

    base = tmp_path.resolve()
    (base / "real").mkdir()
    (base / "real/file").write_text("x")
    (base / "link").symlink_to(base / "real")
    cases = {
        base / "link/file": f"{base / 'link'} is a symbolic link, which Gear Fifth does not follow",
        base / "missing": f"{base / 'missing'} does not exist",
        base / "real/file/inner": f"{base / 'real/file'} is not a folder",
    }
    for path, expected in cases.items():
        with pytest.raises(GearFifthError) as refused:
            open_regular_file(path)
        assert refused.value.message == expected


def test_project_skills_never_replace_or_crowd_out_the_users_own(folders):
    root, home = folders
    mine = home / ".gearfifth/skills"
    for name in ("deploy", "review"):
        (mine / name).mkdir(parents=True)
        (mine / name / "SKILL.md").write_text(f"---\nname: {name}\ndescription: mine\n---\nmine")
    project = root / ".gearfifth/skills"
    for index in range(55):
        name = "review" if index == 0 else f"a{index:02d}"
        (project / name).mkdir(parents=True)
        (project / name / "SKILL.md").write_text(f"---\nname: {name}\ndescription: p\n---\nproject")
    (root / "AGENTS.md").write_text("rules")
    loaded = load_skills(root, home)
    names = [skill["name"] for skill in loaded["skills"]]
    assert len(names) == 50 and {"deploy", "review"} <= set(names)
    assert next(s for s in loaded["skills"] if s["name"] == "review")["body"] == "mine"
    assert loaded["warnings"] == [
        "Project skill review not used: your own skill with that name comes first",
        "Only 50 skills are used, your own first, each group by name; additional skills were left out",
    ]
    # What the project gives is information, not a warning.
    assert loaded["notices"] == [
        "From this project: AGENTS.md and 48 skills, text for the model that grants no permission "
        "(/status lists skills)",
    ]


# B7-2: a configuration file that is there but cannot be read is never skipped.
@pytest.mark.parametrize("state", ["dangling", "loop", "unreadable", "folder", "fifo", "parent"])
def test_a_user_config_that_cannot_be_read_stops_with_its_name(folders, tmp_path, state):
    import os

    root, home = folders
    path = home / ".gearfifth/config.toml"
    write_config(home, 'approval = "always"\ndenied_tools = ["shell"]\n')
    expected = f"Cannot read {path}: "
    if state == "dangling":
        target = tmp_path / "dotfiles/gearfifth.toml"
        path.unlink()
        path.symlink_to(target)
        expected = f"{path} is a link to {target}, which does not exist"
    elif state == "loop":
        path.unlink()
        path.symlink_to(path)
    elif state == "unreadable":
        path.chmod(0)
    elif state == "folder":
        path.unlink()
        path.mkdir()
    elif state == "fifo":
        path.unlink()
        os.mkfifo(path)
    else:
        target = tmp_path / "moved"
        (home / ".gearfifth").rename(tmp_path / "away")
        (home / ".gearfifth").symlink_to(target)
        expected = f"{home / '.gearfifth'} is a link to {target}, which does not exist"
    try:
        for overrides in (None, {"provider": "ollama", "model": "qwen"}):
            with pytest.raises(GearFifthError) as caught:
                load_config(root, overrides, home=home)
            assert caught.value.message.startswith(expected), caught.value.message
            assert "Errno" not in caught.value.message
    finally:
        if state == "unreadable":
            path.chmod(0o600)


def test_only_a_missing_user_config_means_no_configuration(folders):
    root, home = folders
    config = load_config(root, {"provider": "ollama", "model": "qwen"}, home=home)
    assert config["approval"] == "remember" and config["sources"] == []


def test_a_trusted_project_config_that_cannot_be_read_stops_with_its_name(folders, tmp_path):
    root, home = folders
    path = root / ".gearfifth/config.toml"
    path.symlink_to(tmp_path / "missing.toml")
    with pytest.raises(GearFifthError, match=f"{path} is a link to .*which does not exist"):
        load_config(root, trust_project=True, home=home)
    # Not trusted: the file is not read, and the warning says so.
    assert load_config(root, home=home)["warnings"] == [
        "Project configuration was ignored because this folder is not trusted"
    ]


# B7-7: a misspelt name in denied_tools would deny nothing.
@pytest.mark.parametrize("name,hint", [("shel", "shell"), ("Shell", "shell"), ("bash", None)])
def test_denied_tools_must_name_tools(folders, name, hint):
    root, home = folders
    path = home / ".gearfifth/config.toml"
    write_config(home, f'denied_tools = ["{name}"]\n')
    with pytest.raises(GearFifthError) as caught:
        load_config(root, home=home)
    message = caught.value.message
    assert message.startswith(f'denied_tools names "{name}"')
    assert str(path) in message and "tools: agents, background" in message
    assert (f'did you mean "{hint}"' in message) == (hint is not None)


def test_denied_tools_accepts_every_tool_and_extension_tools(folders):
    from gearfifth.config import tool_names

    root, home = folders
    names = sorted(tool_names()) + ["myext__lookup"]
    write_config(home, "denied_tools = [" + ", ".join(f'"{n}"' for n in names) + "]\n")
    assert load_config(root, home=home)["denied_tools"] == sorted(names)


# B7-12 / V7-5: only a declared name, written exactly, selects another server. A name close
# to a declared one is a model ID on the session's server, and a warning says so.
LOCAL = 'provider = "openai-compatible"\nendpoint = "http://127.0.0.1:9/v1"\nmodel = "m"\n'
DECLARED = '[providers.local]\nendpoint = "http://127.0.0.1:8/v1"\n'


@pytest.mark.parametrize(
    "text,field",
    [
        ('[model_roles.subagent]\nmodel = "lcoal/small"\n', "model_roles.subagent.model"),
        ('[model_roles.team]\nmodel = "Local/small"\n', "model_roles.team.model"),
    ],
)
def test_a_role_near_a_declared_server_stays_on_the_session_server_with_a_warning(
    folders, text, field
):
    root, home = folders
    path = home / ".gearfifth/config.toml"
    write_config(home, LOCAL + text + DECLARED)
    config = load_config(root, home=home)
    role = field.split(".")[1]
    assert config["model_roles"][role]["model"].endswith("/small")
    (warning,) = [w for w in config["warnings"] if w.startswith(f"{field} = ")]
    assert f"in {path} is a model ID on the session's own server" in warning
    assert "(declared: local)" in warning and "did you mean" not in warning


def test_a_model_setting_near_a_declared_server_warns_from_the_file_and_the_command_line(folders):
    root, home = folders
    write_config(home, 'model = "lcoal/small"\n' + DECLARED)
    config = load_config(root, home=home)
    assert config["model"]["model"] == "lcoal/small"
    assert any(w.startswith('model = "lcoal/small" in ') for w in config["warnings"])
    write_config(home, DECLARED)
    config = load_config(root, {"model": "lcoal/small"}, home=home)
    assert any(w.startswith('model = "lcoal/small" is a model ID') for w in config["warnings"])


@pytest.mark.parametrize(
    "server,model",
    [
        ("qwen", "Qwen/Qwen2.5-Coder-32B-Instruct"),
        ("mistral", "mistralai/Mistral-Small-24B-Instruct"),
        ("groq", "Groq/llama-3-70b"),
        ("local", "meta-llama/Llama-3.1-8B"),
    ],
)
def test_publisher_prefixed_model_ids_are_never_refused(folders, server, model):
    """V7-5: a Hugging Face style ID next to a declared server of a similar name."""
    root, home = folders
    write_config(
        home,
        LOCAL
        + f'[model_roles.subagent]\nmodel = "{model}"\n'
        + f'[providers.{server}]\nendpoint = "http://127.0.0.1:8/v1"\n',
    )
    config = load_config(root, home=home)
    assert config["model_roles"]["subagent"]["model"] == model
    config = load_config(root, {"model": model}, home=home)
    assert config["model"]["provider"] == "openai-compatible" and config["model"]["model"] == model


# Nested data: a configuration nested deeper than anything walks is one plain line.
@pytest.mark.parametrize("where", ["user", "project"])
@pytest.mark.parametrize(
    "depth,reason", [(1000, "values nest too deeply"), (40, "values nest more than 32 levels")]
)
def test_a_deeply_nested_configuration_is_one_plain_error(folders, where, depth, reason):
    from gearfifth.config import check_user_config

    root, home = folders
    text = "x = " + "[" * depth + "]" * depth + "\n"
    folder = home if where == "user" else root
    write_config(folder, text)
    path = folder / ".gearfifth/config.toml"
    with pytest.raises(GearFifthError) as caught:
        load_config(root, trust_project=where == "project", home=home)
    assert caught.value.message.startswith(f"Invalid TOML in {path}: {reason}")
    if where == "user":
        with pytest.raises(GearFifthError, match=reason):
            check_user_config(text, path)


def test_a_project_file_nested_too_deeply_is_reported_in_an_untrusted_folder(folders):
    """The project file is read for its MCP servers in every folder, trusted or not."""
    from gearfifth.config import project_servers

    root, home = folders
    write_config(root, "x = " + "[" * 1000 + "]" * 1000 + "\n")
    config = load_config(root, home=home)
    assert config["warnings"] == [
        "Project configuration was ignored because this folder is not trusted"
    ]
    declarations, warnings = project_servers(root, config, {}, home)
    assert declarations == []
    assert warnings == [".gearfifth/config.toml was not read: its values nest too deeply"]


@pytest.mark.parametrize("state", ["dangling", "folder", "closed-folder"])
def test_the_users_own_instruction_file_that_cannot_be_used_is_named(folders, tmp_path, state):
    """Only a missing file means none; anything else is skipped with a notice."""
    root, home = folders
    path = home / ".gearfifth/AGENTS.md"
    if state == "dangling":
        path.symlink_to(tmp_path / "moved-away.md")
        expected = f"{path} is a link to {tmp_path / 'moved-away.md'}, which does not exist"
    elif state == "folder":
        path.mkdir()
        expected = f"{path} is not a regular file"
    else:
        if os.geteuid() == 0:
            pytest.skip("file permissions do not limit root")
        path.write_text("mine")
        (home / ".gearfifth").chmod(0)
        expected = f"{path} cannot be read: permission denied"
    try:
        loaded = load_instructions(root, root, home)
    finally:
        (home / ".gearfifth").chmod(0o700)
    assert loaded["text"] == "" and not loaded["sources"]
    assert loaded["warnings"] == [f"Skipped instruction file: {expected}"]


def test_a_project_instruction_file_that_is_a_broken_link_is_named(folders, tmp_path):
    root, home = folders
    (root / "AGENTS.md").symlink_to(tmp_path / "moved-away.md")
    (root / "sub").mkdir()
    (root / "sub/AGENTS.md").symlink_to(tmp_path / "moved-away.md")
    loaded = load_instructions(root, root, home)
    assert loaded["warnings"] == [f"Skipped symlinked instruction file {root / 'AGENTS.md'}"]
    # A subfolder's file that cannot be used is skipped without holding the action back.
    assert load_folder_instructions(root, root / "sub") is None


@pytest.mark.skipif(os.geteuid() == 0, reason="file permissions do not limit root")
def test_a_subfolder_that_cannot_be_entered_is_skipped_not_an_error(folders):
    root, _ = folders
    closed = root / "closed"
    closed.mkdir()
    closed.chmod(0)
    try:
        assert load_folder_instructions(root, closed) is None
    finally:
        closed.chmod(0o700)


def test_each_instruction_file_left_out_by_the_shared_budget_is_named(folders):
    """V7-14: one line per file that the shared budget left out, not a generic one."""
    root, home = folders
    (home / ".gearfifth/AGENTS.md").write_text("mine\n" * 2000)
    (root / "AGENTS.md").write_text("top")
    (root / "sub").mkdir()
    (root / "sub/CLAUDE.md").write_text("sub")
    loaded = load_instructions(root, root / "sub", home, max_bytes=4096)
    assert [source["path"] for source in loaded["sources"]] == [str(home / ".gearfifth/AGENTS.md")]
    assert loaded["warnings"] == [
        f"Left out {path}: the instruction budget (limits.instructions_max_bytes = 4096) "
        "was used up by the files before it"
        for path in (root / "AGENTS.md", root / "sub/CLAUDE.md")
    ]


def test_a_project_skill_differing_only_in_case_is_the_users_skill(folders):
    root, home = folders
    for directory, name, body in ((home, "review", "mine"), (root, "Review", "project")):
        folder = directory / ".gearfifth/skills" / name
        folder.mkdir(parents=True)
        (folder / "SKILL.md").write_text(f"---\nname: {name}\ndescription: d\n---\n{body}")
    loaded = load_skills(root, home)
    assert [skill["name"] for skill in loaded["skills"]] == ["review"]
    assert loaded["warnings"][0] == (
        "Project skill Review not used: your own skill with that name comes first"
    )


def test_in_your_home_folder_your_skills_are_read_once_as_yours(folders):
    _, home = folders
    for name, text in (("deploy", "---\nname: deploy\ndescription: d\n---\nmine"), ("x", "x")):
        (home / ".gearfifth/skills" / name).mkdir(parents=True)
        (home / ".gearfifth/skills" / name / "SKILL.md").write_text(text)
    loaded = load_skills(home, home)
    assert [skill["name"] for skill in loaded["skills"]] == ["deploy"]
    # Not "Project skill deploy not used", and the broken one is named once.
    assert loaded["warnings"] == [
        f"Skipped skill {home / '.gearfifth/skills/x/SKILL.md'}: it has no frontmatter "
        "(--- name, description ---)"
    ]
    assert loaded["notices"] == []


def test_your_instruction_file_is_read_once_when_the_workspace_holds_it(folders):
    _, home = folders
    (home / ".gearfifth/AGENTS.md").write_text("MY-RULES")
    workspace = home / ".gearfifth"
    loaded = load_instructions(workspace, workspace, home)
    assert [source["path"] for source in loaded["sources"]] == [str(workspace / "AGENTS.md")]
    assert loaded["text"].count("MY-RULES") == 1 and loaded["warnings"] == []
    # The start line does not name it as the project's.
    assert load_skills(workspace, home)["notices"] == []


def test_your_instruction_file_linked_into_the_project_is_read_once(folders):
    from gearfifth.core.guidance import Guidance

    root, home = folders
    for folder in (root, root / "sub"):
        folder.mkdir(exist_ok=True)
        (folder / "AGENTS.md").write_text(f"RULES-OF-{folder.name}")
    for target in (root / "AGENTS.md", root / "sub/AGENTS.md"):
        mine = home / ".gearfifth/AGENTS.md"
        mine.unlink(missing_ok=True)
        mine.symlink_to(target)  # such as a dotfiles folder
        loaded = load_instructions(root, root, home)
        assert [source["path"] for source in loaded["sources"]] == [
            str(target),
            *([str(root / "AGENTS.md")] if target.parent != root else []),
        ]
        assert loaded["text"].count(target.read_text()) == 1 and loaded["warnings"] == []
        # Not named as the project's, and not given again when a task reaches its folder.
        line = load_skills(root, home)["notices"]
        assert line == ([] if target.parent == root else [line[0]])
        guidance = Guidance(root, 32 * 1024, loaded["sources"], [])
        assert guidance.discover({"cwd": str(target.parent), "targets": []}) == []


def test_the_start_line_names_the_instruction_file_only_when_it_was_used(folders):
    root, home = folders
    (root / "AGENTS.md").write_text("project rules")
    (home / ".gearfifth/AGENTS.md").write_text("x" * 5000)
    loaded = load_instructions(root, root, home, 4096)
    assert [Path(source["path"]).parent for source in loaded["sources"]] == [home / ".gearfifth"]
    assert load_skills(root, home)["notices"] == []
    load_instructions(root, root, home, 32 * 1024)
    assert load_skills(root, home)["notices"][-1].startswith("From this project: AGENTS.md,")


def test_the_start_line_counts_the_project_s_skills_and_profiles(folders):
    root, home = folders
    rest = ", text for the model that grants no permission (/status lists skills)"

    def line(**counts):
        (notice,) = load_skills(root, home, **counts)["notices"]
        assert notice.endswith(rest)
        return notice.removesuffix(rest)

    assert line(profiles=1) == "From this project: 1 custom subagent"
    (root / "AGENTS.md").write_text("rules")
    assert line(profiles=2) == "From this project: AGENTS.md and 2 custom subagents"
    for name in ("deploy", "review", "test"):
        (root / ".gearfifth/skills" / name).mkdir(parents=True)
        (root / ".gearfifth/skills" / name / "SKILL.md").write_text(
            f"---\nname: {name}\ndescription: d\n---\nbody"
        )
    assert line(profiles=2) == "From this project: AGENTS.md, 3 skills and 2 custom subagents"
    assert line() == "From this project: AGENTS.md and 3 skills"


# V7-3: a guard hook whose tools name nothing would never run.
@pytest.mark.parametrize("name,hint", [("Shell", "shell"), ("bash", None), ("writ", "write")])
def test_hook_tools_must_name_tools(folders, name, hint):
    root, home = folders
    path = home / ".gearfifth/config.toml"
    write_config(
        home, f'[hooks.guard]\nevent = "before_tool"\ncommand = "/bin/true"\ntools = ["{name}"]\n'
    )
    with pytest.raises(GearFifthError) as caught:
        load_config(root, home=home)
    message = caught.value.message
    assert message.startswith(f'hooks.guard.tools names "{name}"') and str(path) in message
    assert (f'did you mean "{hint}"' in message) == (hint is not None)
    write_config(
        home,
        '[hooks.guard]\nevent = "before_tool"\ncommand = "/bin/true"\ntools = ["shell", "*"]\n',
    )
    assert load_config(root, home=home)["hooks"]["guard"]["tools"] == ["shell", "*"]


# V7-4: a name with __ is checked when the session opens, against the tools it has.
def test_names_with_double_underscores_must_name_a_tool_of_the_session():
    from gearfifth.config import check_names_at_open

    config = {"denied_tools": ["mcp__github__delete_repository"], "hooks": {}}
    with pytest.raises(GearFifthError) as caught:
        check_names_at_open(config, {"mcp"})
    assert "is not a tool of this session" in caught.value.message
    assert "mcp_servers.NAME.allowed_tools" in caught.value.message
    hooks = {"guard": {"tools": ["ledger__fetch", "*"]}}
    with pytest.raises(GearFifthError, match="hooks.guard.tools names"):
        check_names_at_open({"denied_tools": [], "hooks": hooks}, {"mcp"})
    # An SDK extension's tool, registered for this session, is a tool.
    check_names_at_open({"denied_tools": ["ledger__fetch"], "hooks": hooks}, {"ledger__fetch"})


def test_a_project_cannot_lower_the_instruction_budget(folders):
    """V7-14: the budget also holds the user's own ~/.gearfifth/AGENTS.md."""
    root, home = folders
    write_config(root, "[limits]\ninstructions_max_bytes = 1\n")
    with pytest.raises(
        GearFifthError, match="Project config cannot set limits.instructions_max_bytes"
    ):
        load_config(root, trust_project=True, home=home)
    write_config(home, "[limits]\ninstructions_max_bytes = 1024\n")
    assert load_config(root, home=home)["limits"]["instructions_max_bytes"] == 1024


def test_a_project_refusal_names_the_fields_to_remove(folders):
    """V7-15: say which lines to change."""
    root, home = folders
    write_config(root, 'approval = "always"\nmodel = "qwen2.5-coder"\n[teams]\nenabled = true\n')
    with pytest.raises(GearFifthError) as caught:
        load_config(root, trust_project=True, home=home)
    message = caught.value.message
    assert message.startswith("Project config cannot set model, teams: ")
    assert "remove them from this file and set them in ~/.gearfifth/config.toml" in message
    assert str(root / ".gearfifth/config.toml") in message


@pytest.mark.parametrize("ends", ["\n", "\r\n"])
def test_a_configuration_with_a_byte_order_mark_loads(folders, ends):
    """V7-10: some editors start UTF-8 files with a byte-order mark."""
    from gearfifth.config import check_user_config

    root, home = folders
    text = ends.join(['approval = "always"', 'denied_tools = ["shell"]', ""])
    (home / ".gearfifth/config.toml").write_bytes(b"\xef\xbb\xbf" + text.encode())
    config = load_config(root, home=home)
    assert config["approval"] == "always" and config["denied_tools"] == ["shell"]
    assert check_user_config("﻿" + text, home / ".gearfifth/config.toml")["approval"] == "always"
    write_config(root, "﻿" + 'mode = "plan"\n')
    assert load_config(root, trust_project=True, home=home)["mode"] == "plan"


@pytest.mark.parametrize(
    "command,refused",
    [
        ("./run.sh", "not the relative path ./run.sh: it would run that file of the project"),
        ("bin/server", "not the relative path bin/server"),
        ("~/bin/server", "starts with ~, which Gear Fifth does not expand"),
        ("/usr/bin/env", None),
        ("npx", None),
    ],
)
def test_your_own_mcp_server_command_is_a_full_path_or_a_program_name(folders, command, refused):
    """A relative command starts from the workspace, so each project would choose it."""
    from gearfifth.mcp import validate_servers as validate_mcp_servers

    root, home = folders
    write_config(home, f'[mcp_servers.docs]\ncommand = "{command}"\n')
    if refused is None:
        assert load_config(root, home=home)["mcp_servers"]["docs"]["command"] == command
    else:
        with pytest.raises(GearFifthError, match=re.escape(refused)):
            load_config(root, home=home)
    # A project's own declaration may name its own file: its question shows that file.
    validate_mcp_servers({"docs": {"command": command}})


def test_command_rules_merge_restrictions_and_only_personal_settings_can_grant(folders):
    root, home = folders
    write_config(home, '[command_rules]\nallow=["git status"]\ndeny=["git push"]')
    write_config(root, '[command_rules]\nask=["npm install"]\ndeny=["git commit"]')
    assert load_config(root, home=home)["command_rules"]["deny"] == ["git push"]
    assert load_config(root, home=home, trust_project=True)["command_rules"] == {
        "allow": ["git status"],
        "ask": ["npm install"],
        "deny": ["git commit", "git push"],
    }
    write_config(root, '[command_rules]\nallow=["echo hello"]')
    with pytest.raises(GearFifthError, match="Project config cannot set command_rules.allow"):
        load_config(root, home=home, trust_project=True)


@pytest.mark.parametrize("entry", ["", "echo *", "a && b", "a;b", "echo $HOME", "a  b", "a > b"])
def test_command_rules_reject_operator_or_ambiguous_patterns(folders, entry):
    root, home = folders
    write_config(home, f'[command_rules]\nallow=["{entry}"]')
    with pytest.raises(GearFifthError, match="literal words"):
        load_config(root, home=home)
