"""Invalid local commands fail before opening a model or changing saved state."""

import json
import os
import re
import subprocess
import sys

import pytest

from gearfifth.modes import NAMES


def invoke(tmp_path, *arguments):
    return subprocess.run(
        [sys.executable, "-m", "gearfifth", *arguments],
        cwd=tmp_path,
        env={**os.environ, "HOME": str(tmp_path), "TERM": "dumb"},
        input="",
        capture_output=True,
        text=True,
        timeout=10,
    )


@pytest.mark.parametrize(
    ("arguments", "message"),
    [
        (("sessions", "typo"), "Unexpected arguments"),
        (("sessions", "--format", "jsonl"), "only valid with gearfifth export"),
        (("sessions", "--mode", "plan"), "does not apply to sessions"),
        (("sessions", "--deny-unapproved"), "does not apply to sessions"),
        (("sessions", "--yes"), "--yes requires"),
        (("sessions", "--prune", "-1", "--yes"), "nonnegative"),
        (("sessions", "--delete", "keep", "--prune", "0", "--yes"), "not allowed"),
        (("jobs", "--stop"), "job ID is required"),
        (("jobs", "--forget"), "job ID is required"),
        (("jobs", "--offset", "0"), "job ID is required"),
        (("jobs", "--stream", "stdout"), "job ID is required"),
        (("jobs", "job", "--offset", "-1"), "nonnegative"),
        (("jobs", "job", "extra"), "Unexpected arguments"),
        (("jobs", "job", "--stop", "--forget"), "not allowed"),
        (("jobs", "job", "--forget", "--offset", "0"), "omit --stream and --offset"),
        (("export", "one", "two"), "Unexpected arguments"),
        (("export", "--json"), "Use export --format jsonl"),
        (("export", "--", "ignored task"), "Unexpected arguments"),
        (("--continue", "--after", "1"), "--after is only valid with --fork-session"),
        (("-c", "--fork-session", "--after", "0"), "starting at 1"),
        (("sessions", "--continue"), "--continue opens a saved session; it does not apply to"),
        (("export", "-r", "x"), "--resume opens a saved session; it does not apply to"),
        (("--delete", "keep", "do a task"), "only valid with gearfifth sessions"),
        (("--work", "resume", "explain"), "unrecognized arguments"),
        (("models", "--workspace", "."), "--workspace does not apply to models"),
        (("setup", "--workspace", "."), "--workspace does not apply to connect"),
        (("--auto", "--approval", "remember", "task"), "--auto already chooses Auto"),
        (("--auto", "--sandbox", "workspace", "task"), "choose one"),
        (("--auto", "--sandbox", "task"), "choose one"),
        (("sessions", "--auto"), "--auto sets up a model session"),
        (("connect",), "reads the key from the keyboard, so run it in a terminal"),
        (("connect", "groq"), "run it in a terminal, or set GROQ_API_KEY instead"),
        (("connect", "--forget"), "Name the provider: gearfifth connect --forget PROVIDER"),
        (("connect", "--list", "groq"), "Use gearfifth connect --list with nothing after it"),
        (("connect", "--list", "--forget", "groq"), "not both"),
        (("connect", "--json"), "gearfifth connect asks questions"),
        (("connect", "--workspace", "."), "--workspace does not apply to connect"),
        (("connect", "--model", "x"), "it does not apply to connect"),
        (("connect", "--", "a task"), "Unexpected arguments; use gearfifth connect [PROVIDER]"),
        (("jobs", "--list"), "--list is only valid with gearfifth connect"),
        (("sessions", "--forget"), "only valid with gearfifth jobs or gearfifth connect"),
    ],
)
def test_invalid_arguments_do_not_create_session_state(tmp_path, arguments, message):
    result = invoke(tmp_path, *arguments)
    assert result.returncode == 2
    assert message in result.stderr, result.stderr
    assert not result.stdout
    assert not (tmp_path / ".gearfifth").exists()


def test_extra_argument_cannot_be_ignored_during_session_deletion(tmp_path):
    directory = tmp_path / ".gearfifth/sessions"
    directory.mkdir(parents=True)
    record = directory / "keep.jsonl"
    record.write_text("preserve this saved data\n")
    result = invoke(tmp_path, "sessions", "--delete", "keep", "unexpected")
    assert result.returncode == 2
    assert "Unexpected arguments" in result.stderr
    assert record.read_text() == "preserve this saved data\n"


@pytest.mark.parametrize("command", ["sessions", "jobs"])
def test_local_inventory_needs_no_model_configuration(tmp_path, command):
    result = invoke(tmp_path, command, "--json")
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == {command: []}


def test_json_argument_failure_stays_machine_readable(tmp_path):
    result = invoke(tmp_path, "jobs", "--stop", "--json")
    assert result.returncode == 2
    assert json.loads(result.stderr)["error"]["code"] == "invalid_arguments"


def test_version_matches_the_installed_package_metadata(tmp_path):
    from importlib.metadata import version

    import gearfifth

    assert gearfifth.__version__ == version("gearfifth")
    shown = invoke(tmp_path, "--version")
    assert shown.returncode == 0 and gearfifth.__version__ in shown.stdout


@pytest.mark.parametrize(
    ("word", "command"),
    [
        ("sesions", "sessions"),
        ("exprot", "export"),
        ("resum", "--continue"),  # resume of 0.3.0 is --resume and --continue now
        ("Session", "sessions"),
        ("plugin", "plugins"),
        ("conect", "connect"),
        ("connetc", "connect"),
        ("hlep", "--help"),
    ],
)
def test_a_misspelt_command_word_is_not_sent_as_a_task(tmp_path, word, command):
    result = invoke(tmp_path, word)
    assert result.returncode == 2
    assert result.stderr == (
        f'Gear Fifth: Did you mean "gearfifth {command}"? '
        f"To send a one-word task, use: gearfifth -- {word}\n"
    )
    assert not result.stdout
    assert not (tmp_path / ".gearfifth").exists()


SLASH = "Use slash commands inside an interactive session; do not pass a slash command as a task"
TASK = None
HINT = "To send these words as a task, use: gearfifth -- "
KEY_LINE = "A key is never given on the command line: run gearfifth connect "


# Words typed without -- are a mistyped command, and nothing starts, when the first
# word misspells a command (the first letter kept and one letter wrong, two in
# sessions and plugins; case and a leading / ignored) and the rest is what that
# command takes: nothing; one ID, a word with a digit in it, for resume, fork,
# export and jobs; one command name for help; list, help or an action and a name
# for mcp. Everything else is a task, and so is everything after --. A task cannot
# start with a slash command (/ and letters) unless that is an existing path, such
# as /tmp. Words after the command word mcp that are not an mcp action stop with a
# line that says how to send them as a task; so do words after another command
# word that the command does not take, unless they are one ID (a word with a
# digit). A task before resume or fork is one quoted argument of several words;
# plain words such as update resume are a task of their own.
@pytest.mark.parametrize(
    ("arguments", "stopped"),
    [
        (("sesions",), 'Did you mean "gearfifth sessions"?'),
        (("sesion",), 'Did you mean "gearfifth sessions"?'),
        (("model",), 'Did you mean "gearfifth models"?'),
        (
            ("resum", "20261120T2004"),
            'Did you mean "gearfifth --resume 20261120T2004"? '
            "To send these words as a task, use: gearfifth -- resum 20261120T2004",
        ),
        (
            ("resum 2026",),
            'Did you mean "gearfifth --resume 2026"? '
            "To send these words as a task, use: gearfifth -- 'resum 2026'",
        ),
        (("frok", "2026"), 'Did you mean "gearfifth --resume 2026 --fork-session"?'),
        (("exprot", "20261120T2004-3f"), 'Did you mean "gearfifth export 20261120T2004-3f"?'),
        (("jbos", "job-1a2b3c"), 'Did you mean "gearfifth jobs job-1a2b3c"?'),
        (("hlep", "export"), 'Did you mean "gearfifth help export"?'),
        (("/export",), SLASH + '. Did you mean "gearfifth export"?'),
        (("--", "/export"), SLASH + '. Did you mean "gearfifth export"?'),
        (("/help",), SLASH + '. Did you mean "gearfifth --help"?'),
        (("--", "/review", "the last change"), SLASH),
        (("mpc",), 'Did you mean "gearfifth mcp"?'),
        (
            ("mpc", "list"),
            'Did you mean "gearfifth mcp list"? '
            "To send these words as a task, use: gearfifth -- mpc list",
        ),
        (("mcp list",), 'Did you mean "gearfifth mcp list"?'),
        (("mpc", "test", "files"), 'Did you mean "gearfifth mcp test files"?'),
        (("mpc", "login", "docs"), 'Did you mean "gearfifth mcp login docs"?'),
        (("mpc", "logout", "docs"), 'Did you mean "gearfifth mcp logout docs"?'),
        (
            ("mcp", "servers", "are", "slow"),
            "Use gearfifth mcp add, list, test NAME, remove NAME, login NAME or logout NAME; "
            "gearfifth help mcp explains them. To send these words as a task, use: "
            "gearfifth -- mcp servers are slow",
        ),
        (
            ("--mode", "plan", "mcp", "servers", "are", "slow"),
            "To send a task that starts with mcp, put it after --, as in: "
            "gearfifth -- mcp servers are slow",
        ),
        (("--mode", "plan", "mcp", "list"), "Put mcp first, with nothing before it"),
        (("conect",), 'Did you mean "gearfifth connect"?'),
        (
            ("connect", "wifi"),
            'Unknown provider "wifi"; gearfifth connect --list names the providers. '
            f"{HINT}connect wifi",
        ),
        (
            ("connect", "openroutr"),
            'Unknown provider "openroutr" (did you mean "openrouter"?); gearfifth connect '
            f"--list names the providers. {HINT}connect openroutr",
        ),
        (("connect", "the", "database", "to", "the", "api"), TASK),
        (("connect the database",), TASK),
        # A key after the service, or anywhere after connect, is never a task.
        (("connect", "openrouter", "sk-made-up-0123456789abcdef"), KEY_LINE + "openrouter,"),
        (("connect", "groq", "a", "b"), KEY_LINE + "groq,"),
        (("conect", "groq", "gsk_madeup0123456789abcdef"), KEY_LINE + "groq,"),
        (("connect openrouter sk-made-up-0123456789abcdef",), KEY_LINE + "openrouter,"),
        (("connect", "it", "with", "sk-made-up-0123456789abcdef"), KEY_LINE[:-1] + ","),
        (("connect", "sk-made-up-0123456789abcdef"), "No provider has that name, and a key"),
        # gearfifth setup is gearfifth connect now, with the same refusals.
        (("setup", "openrouter", "sk-made-up-0123456789abcdef"), KEY_LINE + "openrouter,"),
        (("connect", "ollama", "to", "the", "app"), TASK),
        (("--", "connect"), TASK),
        (("--mode", "plan", "connect", "these", "two"), TASK),
        (("contact",), TASK),
        (("content",), TASK),
        (("context",), TASK),
        (("convert",), TASK),
        (("correct",), TASK),
        (("collect",), TASK),
        (("concept",), TASK),
        (
            ("setup", "now"),
            f'Unknown provider "now"; gearfifth connect --list names the providers. {HINT}setup now',
        ),
        (("modles",), 'Did you mean "gearfifth models"?'),
        (("models", "now"), "Unexpected arguments; use gearfifth models"),
        (("setup", "the", "database"), TASK),
        (("--mode", "plan", "setup", "the", "database"), TASK),
        (
            ("models", "are", "slow"),
            f"Unexpected arguments; use gearfifth models. {HINT}models are slow",
        ),
        (
            ("sessions", "lost"),
            f"Unexpected arguments; use gearfifth sessions. {HINT}sessions lost",
        ),
        (
            ("export", "the", "csv"),
            f"Unexpected arguments; use gearfifth export [SESSION]. {HINT}export the csv",
        ),
        (
            ("jobs", "failing", "in", "ci"),
            f"Unexpected arguments; use gearfifth jobs [JOB]. {HINT}jobs failing in ci",
        ),
        (("jobs", "cleanup"), f"Invalid job id. {HINT}jobs cleanup"),
        (
            ("plugins", "are", "broken"),
            "Use plugins list, inspect PATH, install PATH SHA256, show NAME, read NAME FILE "
            "[BYTE_OFFSET], enable NAME SHA256, disable NAME, upgrade PATH SHA256, or remove "
            f"NAME. {HINT}plugins are broken",
        ),
        (
            ("resume", "writing", "it"),
            "gearfifth resume is now gearfifth --resume ID (or --continue for the newest). "
            f"{HINT}resume writing it",
        ),
        (
            ("fork", "the", "repo"),
            "gearfifth fork is now gearfifth --resume ID --fork-session (or --continue "
            f"--fork-session for the newest). {HINT}fork the repo",
        ),
        (
            ("export", "csv"),
            f'No saved session "csv"; gearfifth sessions lists them. {HINT}export csv',
        ),
        (
            ("resume", "notes,", "then"),
            "gearfifth resume is now gearfifth --resume ID (or --continue for the newest). "
            f"{HINT}resume notes, then",
        ),
        (("update", "resume"), TASK),
        (("tailor", "resume"), TASK),
        (("undo", "fork"), TASK),
        (("help", "mcp", "servers"), TASK),
        (("hepl",), 'Did you mean "gearfifth --help"?'),
        (("hepl", "mcp"), 'Did you mean "gearfifth help mcp"?'),
        (("help", "mpc"), 'Unknown command "mpc". Did you mean "gearfifth help mcp"?'),
        (("mcp servers are slow, why?",), TASK),
        (("mpc", "lsit"), TASK),
        (("--", "mcp", "list"), TASK),
        (("setup now",), TASK),
        (("models list",), TASK),
        (("work",), TASK),
        (("report",), TASK),
        (("sort",), TASK),
        (("set",), TASK),
        (("mode",), TASK),
        (("hello",), TASK),
        (("form", "validation"), TASK),
        (("for", "loops"), TASK),
        (("helm", "chart"), TASK),
        (("heap", "sort"), TASK),
        (("model", "training"), TASK),
        (("exprot", "abc"), TASK),
        (("resum", "the", "last", "session"), TASK),
        (("help", "config"), TASK),  # help with another word is a sentence
        (("help", "me", "fix", "the", "tests"), TASK),
        (("/tmp is full, what can I delete?",), TASK),
        (("--", "sesions"), TASK),
        (("--", "resum", "2026"), TASK),
        # docs is not a command (/docs in a session turns docs mode on): a word of a task.
        (("docs",), TASK),
        (("docs", "."), TASK),
        (("docs", "need", "updating"), TASK),
        (("help", "docs"), TASK),
        (("dcos",), TASK),
        (("dcos", "notes", "please"), TASK),
        (("docs need updating",), TASK),
        (("--", "docs", "need", "updating"), TASK),
        (("--mode", "docs", "what", "is", "in", "here"), TASK),
        (("dose",), TASK),
    ],
)
def test_typed_words_are_a_task_unless_they_are_a_mistyped_command(tmp_path, arguments, stopped):
    result = invoke(tmp_path, *arguments)
    assert result.returncode == 2
    stderr = result.stderr
    if arguments[0] == "setup" and stopped is not TASK:
        # gearfifth setup is gearfifth connect now, and says so first.
        renamed, stderr = stderr.split("\n", 1)
        assert renamed == "gearfifth setup is now gearfifth connect."
    if stopped is TASK:
        # A task needs a model; none is set in this temporary home.
        assert stderr.startswith("Gear Fifth: No model is set."), stderr
    else:
        assert stderr.startswith(f"Gear Fifth: {stopped}"), stderr
        assert len(stderr.splitlines()) == 1
    assert not result.stdout
    assert not (tmp_path / ".gearfifth").exists()


@pytest.mark.parametrize(
    ("arguments", "stopped"),
    [
        (("export", "2026x"), 'No saved session "2026x"; gearfifth sessions lists them\n'),
        (
            ("resume", "2026x"),
            "gearfifth resume is now gearfifth --resume 2026x: run that instead.\n",
        ),
        (("sessions", "--delete", "keep", "x"), "Unexpected arguments; use gearfifth sessions\n"),
        (("export", "--", "a task"), "Unexpected arguments; use gearfifth export [SESSION]\n"),
        (
            ("Retain this task", "resume", "none"),
            "gearfifth resume is now gearfifth --resume none 'Retain this task': run that "
            "instead.\n",
        ),
    ],
)
def test_a_command_with_an_id_an_option_or_a_task_is_not_offered_as_a_task(
    tmp_path, arguments, stopped
):
    result = invoke(tmp_path, *arguments)
    assert result.returncode == 2
    assert result.stderr == f"Gear Fifth: {stopped}"
    assert not (tmp_path / ".gearfifth").exists()


def test_help_about_help_shows_the_help(tmp_path):
    result = invoke(tmp_path, "help", "help")
    assert result.returncode == 0, result.stderr
    assert result.stdout.startswith("usage: gearfifth [options] [TASK]\n")


def test_sandbox_is_a_switch_and_old_option_forms_keep_what_they_meant(tmp_path):
    from gearfifth.cli_arguments import OLD_OPTION_LINES, parser, validate_command
    from gearfifth.policy import approval_mode
    from gearfifth.runtime_settings import SANDBOX_NETWORK_NOTE, new_session_config

    for words, sandbox, task in (
        (["--sandbox", "fix the build"], "workspace", ["fix the build"]),
        (["fix the build", "--sandbox"], "workspace", ["fix the build"]),
        (["--sandbox"], "workspace", []),
    ):
        args = parser().parse_intermixed_args(words)
        assert (args.sandbox, args.words, args.old_option_lines) == (sandbox, task, [])
    home, workspace = tmp_path / "home", tmp_path / "project"
    (home / ".gearfifth").mkdir(parents=True)
    workspace.mkdir()
    (home / ".gearfifth/config.toml").write_text(
        'provider = "openai-compatible"\nmodel = "fixture"\nendpoint = "http://127.0.0.1:9/v1"\n'
    )
    # Each old form gives what it gave before, never more, and says once what to use now.
    for words, mode, approval in (
        (["--sandbox", "workspace"], "sandbox", "remember"),
        (["--sandbox=workspace"], "sandbox", "remember"),
        (["--sandbox", "off"], "ask", "remember"),
        (["--approval", "remember"], "ask", "remember"),
        (["--approval", "always"], "ask", "always"),
        (["--approval", "auto"], "sandbox", "auto"),
    ):
        args = parser().parse_intermixed_args([*words, "a task"])
        validate_command(args, None, args.words)
        config = new_session_config(args, workspace, home=home)
        assert approval_mode(config["approval"], config["enforcement"]) == mode, words
        assert config["approval"] == approval, words
        name = words[0].removeprefix("--").split("=")[0]
        value = words[0].split("=")[1] if "=" in words[0] else words[1]
        assert config["notices"] == [OLD_OPTION_LINES[name, value]], words
    assert OLD_OPTION_LINES["approval", "always"] == (
        "--approval always is no longer needed: this session is on Ask without the answer "
        'that allows an action for the whole session; approval = "always" in your settings '
        "does the same."
    )
    args = parser().parse_intermixed_args(["--auto", "--sandbox-network", "--sandbox", "off", "x"])
    validate_command(args, None, args.words)
    config = new_session_config(args, workspace, home=home)
    assert config["notices"] == [OLD_OPTION_LINES["sandbox", "off"], SANDBOX_NETWORK_NOTE]


def test_mode_ask_changes_nothing_and_says_that_ask_is_a_permission(tmp_path):
    """Ask is a permission, not a mode: --mode ask, in gearfifth and gearfifth-app,
    keeps the mode the session would have and says so in one line."""
    from gearfifth.app.main import app_parser
    from gearfifth.cli_arguments import parser, validate_command
    from gearfifth.modes import ASK_IS_PERMISSION
    from gearfifth.runtime_settings import new_session_config

    line = "Ask is a permission setting: /ask (or Shift-Tab) turns it on; Plan only reads."
    assert ASK_IS_PERMISSION == line
    args = parser().parse_intermixed_args(["--mode", "ask", "a task"])
    assert (args.mode, args.words, args.old_option_lines) == (None, ["a task"], [line])
    options = app_parser().parse_args(["--mode", "ask"])
    assert (options.mode, options.old_option_lines) == (None, [line])
    home, workspace = tmp_path / "home", tmp_path / "project"
    (home / ".gearfifth").mkdir(parents=True)
    workspace.mkdir()
    (home / ".gearfifth/config.toml").write_text(
        'provider = "openai-compatible"\nmodel = "fixture"\nendpoint = "http://127.0.0.1:9/v1"\n'
    )
    validate_command(args, None, args.words)
    config = new_session_config(args, workspace, home=home)
    assert (config["mode"], config["notices"]) == ("build", [line])


def test_sandbox_read_only_is_refused_with_one_line(tmp_path):
    result = invoke(tmp_path, "--sandbox", "read-only", "a task")
    assert result.returncode == 2
    assert result.stderr == (
        "Gear Fifth: --sandbox read-only is no longer available; use --mode plan for a session "
        "that changes nothing.\n"
    )
    assert not (tmp_path / ".gearfifth").exists()


def test_the_desktop_app_takes_auto_and_sandbox_and_the_old_forms():
    from gearfifth.app.main import app_parser
    from gearfifth.cli_arguments import OLD_OPTION_LINES

    parser = app_parser()
    shown = parser.format_help()
    assert "--auto" in shown and "--sandbox" in shown
    # The options both commands take say the same in both helps.
    from gearfifth.cli_arguments import parser as gearfifth_parser

    terminal = {action.dest: action.help for action in gearfifth_parser()._actions}
    app = {action.dest: action.help for action in parser._actions}
    shared = ["help", "workspace", "mode", "provider", "model", "effort", "endpoint"]
    shared += ["api_key_env", "auto", "sandbox", "subagents", "trust_project"]
    assert {name: app[name] for name in shared} == {name: terminal[name] for name in shared}
    assert "--approval" not in shown and "--sandbox-network" not in shown
    assert "{off,read-only,workspace}" not in shown
    # What open sends: Auto as its approval; Sandbox as the sandbox; old forms as before.
    for words, approval, sandbox, lines in (
        (["--auto"], "auto", None, []),
        (["--sandbox"], None, "workspace", []),
        (["--sandbox", "workspace"], None, "workspace", [OLD_OPTION_LINES["sandbox", "workspace"]]),
        (["--approval", "auto"], "auto", "workspace", [OLD_OPTION_LINES["approval", "auto"]]),
        (["--approval", "always"], "always", None, [OLD_OPTION_LINES["approval", "always"]]),
    ):
        options = parser.parse_args(words)
        assert (options.approval, options.sandbox, options.old_option_lines) == (
            approval,
            sandbox,
            lines,
        ), words
    for words in (
        ["--sandbox", "read-only"],
        ["--auto", "--sandbox"],
        ["--auto", "--approval", "remember"],
    ):
        with pytest.raises(SystemExit) as stopped:
            parser.parse_args(words)
        assert stopped.value.code == 2, words


def listed(option, text):
    """Whether help lists option as one of its own options."""
    return re.search(rf"^  {re.escape(option)}\b", text, re.MULTILINE) is not None


@pytest.mark.parametrize("arguments", [("help",), ("--help",), ("-h",)])
def test_help_lists_the_commands_first_and_only_task_options(tmp_path, arguments):
    result = invoke(tmp_path, *arguments)
    assert result.returncode == 0, result.stderr
    assert result.stdout.startswith("usage: gearfifth [options] [TASK]\n")
    assert result.stdout.index("commands:") < result.stdout.index("options:")
    assert listed("--mode", result.stdout) and listed("--sandbox", result.stdout)
    assert not listed("--format", result.stdout) and not listed("--stop", result.stdout)
    # Sandbox mode has the network on: the old option is accepted but not listed.
    assert "--sandbox-network" not in result.stdout
    text = " ".join(result.stdout.split())
    assert (
        "the provider to use: a model server on this computer, such as ollama, lmstudio, "
        "llamacpp or vllm, or a hosted service, such as openrouter, groq or anthropic (used "
        "when --model comes alone)" in text
    )
    assert "--endpoint URL the provider's address" in text
    assert "--api-key-env NAME the variable that holds the provider's key" in text
    assert "connect [PROVIDER] choose a provider and its model, kept for every start" in text
    assert text.endswith(
        "Tab changes the mode (Plan, Build or TDD) and Shift-Tab switches between Ask and Auto."
    )
    assert "models list the models" in text and "setup" not in text
    assert "none, minimal, low, medium, high, xhigh, max" in text
    assert not (tmp_path / ".gearfifth").exists()


@pytest.mark.parametrize(
    ("arguments", "usage", "present", "absent"),
    [
        (
            ("export", "--help"),
            "gearfifth export [SESSION]",
            [
                "--format",
                "--output",
                "\nAn export keeps secrets that a command printed or a file held; review it "
                "first.\n",
            ],
            ["--mode"],
        ),
        (("help", "export"), "gearfifth export [SESSION]", ["--format"], ["--json", "--stop"]),
        (("-h", "sessions"), "gearfifth sessions", ["--delete", "--prune"], ["--mode"]),
        (("jobs", "--help"), "gearfifth jobs [JOB]", ["--stop", "--offset"], ["--mode"]),
        (
            ("plugins", "--help"),
            "gearfifth plugins",
            ["inspect PATH", "SHA256 is the digest that inspect PATH prints."],
            ["--mode", "--format"],
        ),
        (("--mode", "plan", "export", "--help"), "gearfifth export", ["--output"], ["--after"]),
        (("help", "setup"), "gearfifth connect [PROVIDER", ["--list"], ["--workspace", "--json"]),
        (
            ("help", "connect"),
            "gearfifth connect [PROVIDER",
            ["--forget", "--list", "PROVIDER"],
            ["--workspace", "--json", "--mode", "--stop"],
        ),
        (("connect", "--help"), "gearfifth connect", ["--list"], ["--model"]),
        (("models", "--help"), "gearfifth models", ["--json"], ["--workspace"]),
        (("help", "sessions"), "gearfifth sessions", ["--workspace"], ["--mode"]),
        (("help", "mcp"), "gearfifth mcp add|list|test|remove", ["test NAME"], ["--workspace"]),
        (("mcp", "--help"), "gearfifth mcp add|list|test|remove", ["remove NAME"], ["--mode"]),
        (("mcp", "help"), "gearfifth mcp add|list|test|remove", ["add NAME"], ["--json"]),
        (("help", "mcp", "add"), "gearfifth mcp add|list|test|remove", ["--url URL"], []),
        (("help", "mcp", "test", "files"), "gearfifth mcp add|list|test|remove", ["test NAME"], []),
        (
            ("help", "mcp", "list"),
            "gearfifth mcp add|list|test|remove",
            [".mcp.json", "session's /mcp", "also\non Auto", "this project's, and their states"],
            [],
        ),
        (
            ("help",),
            "gearfifth [options] [TASK]",
            ["--auto", "--sandbox", "-c, --continue", "-r, --resume [SESSION]", "--fork-session"],
            ["--format"],
        ),
    ],
)
def test_command_help_shows_only_what_applies(tmp_path, arguments, usage, present, absent):
    result = invoke(tmp_path, *arguments)
    assert result.returncode == 0, result.stderr
    assert result.stdout.startswith("usage: " + usage)
    for option in present:
        assert option in result.stdout
    for option in absent:
        assert not listed(option, result.stdout), option


@pytest.mark.parametrize(
    ("arguments", "first", "usage"),
    [
        (
            ("--mdoe", "plan", "explain"),
            "Gear Fifth: unrecognized arguments: --mdoe; did you mean --mode?",
            "Usage: gearfifth [options] [TASK] (gearfifth --help lists the options)",
        ),
        (
            ("export", "--fromat", "md"),
            "Gear Fifth: unrecognized arguments: --fromat; did you mean --format?",
            "Usage: gearfifth export [SESSION] [--format md|jsonl|trace] [--tool-step N] [--output FILE] "
            "(gearfifth export --help lists the options)",
        ),
        (
            ("export", "--fromat", "words with --inside", "--outpt", "-1"),
            "Gear Fifth: unrecognized arguments: --fromat --outpt; did you mean --format?",
            "Usage: gearfifth export [SESSION] [--format md|jsonl|trace] [--tool-step N] [--output FILE] "
            "(gearfifth export --help lists the options)",
        ),
        (
            ("--mode", "plann", "x"),
            "Gear Fifth: argument --mode: invalid choice: 'plann' (choose from "
            + ", ".join(NAMES)
            + ")",
            "Usage: gearfifth [options] [TASK] (gearfifth --help lists the options)",
        ),
    ],
)
def test_syntax_errors_print_one_short_usage_line(tmp_path, arguments, first, usage):
    result = invoke(tmp_path, *arguments)
    assert result.returncode == 2
    # The invalid-choice text is argparse's own: Python 3.14.7 quotes the choices
    # ('plan', 'build', ...), Python 3.12, 3.13 and early 3.14 releases do not.
    lines = [line.replace("'", "") for line in result.stderr.splitlines()]
    assert lines == [first.replace("'", ""), usage]
    assert not result.stdout


@pytest.mark.parametrize("arguments", [("--workspace",), ("--continue", "--workspace")])
def test_workspace_without_a_folder_says_so_in_one_line_with_an_example(tmp_path, arguments):
    result = invoke(tmp_path, *arguments)
    assert result.returncode == 2 and not result.stdout
    assert result.stderr == (
        "Gear Fifth: --workspace needs a folder after it, as in: "
        'gearfifth --workspace ~/projects/site "your task"\n'
    )


def test_help_lists_every_command_and_only_commands_that_exist(tmp_path):
    from gearfifth.cli_arguments import COMMANDS

    text = invoke(tmp_path, "help").stdout
    commands = text[text.index("commands:") : text.index("positional")]
    names = re.findall(r"^  ([a-z]+) ", commands, re.M)
    assert names == [*COMMANDS, "help"]
    assert names[:2] == ["connect", "models"] and "mcp" in names and "setup" not in names
    for command in COMMANDS:
        assert invoke(tmp_path, "help", command).stdout.startswith(f"usage: gearfifth {command}")


@pytest.mark.parametrize("arguments", [("mcp",), ("mcp", "list")])
def test_mcp_alone_or_with_list_lists_the_servers(tmp_path, arguments):
    result = invoke(tmp_path, *arguments)
    assert result.returncode == 0, result.stderr
    assert result.stdout.startswith("No MCP servers are set up. Add one with:\n")
    assert not (tmp_path / ".gearfifth").exists()


def test_help_with_an_unknown_word_suggests_the_command(tmp_path):
    result = invoke(tmp_path, "help", "exprot")
    assert result.returncode == 2
    assert 'Did you mean "gearfifth help export"?' in result.stderr


SUBAGENTS_WORDS = (
    "let read-only subagents search the files for Gear Fifth and report back; they cannot "
    "change files or run commands"
)


def test_subagents_says_in_plain_words_what_turning_it_on_does():
    """--subagents is described the same way by gearfifth and gearfifth-app."""
    from gearfifth.app.main import app_parser
    from gearfifth.cli_arguments import parser

    for made in (parser(), app_parser()):
        action = next(a for a in made._actions if "--subagents" in a.option_strings)
        assert action.help == SUBAGENTS_WORDS, made.prog


def test_resume_continue_and_fork_session_are_options_of_the_main_command():
    from gearfifth.cli_arguments import parser

    made = parser()
    shown = made.parse_intermixed_args(["--resume"])
    assert shown.resume == "" and not shown.continue_session and not shown.fork_session
    shown = made.parse_intermixed_args(["-r", "20261101T1000", "next", "step"])
    assert shown.resume == "20261101T1000" and shown.words == ["next", "step"]
    shown = made.parse_intermixed_args(["-c", "next step"])
    assert shown.continue_session and shown.words == ["next step"]
    shown = made.parse_intermixed_args(["--continue", "--fork-session", "--after", "2"])
    assert shown.fork_session and shown.after == 2


@pytest.mark.parametrize(
    ("arguments", "suggested"),
    [
        (("--prun", "x"), None),  # --prune is an option of gearfifth sessions
        (("export", "--stram"), None),  # --stream is an option of gearfifth jobs
        (("jobs", "x1", "--stram", "stdout"), "--stream"),
        (("sessions", "--prun", "3"), "--prune"),
        (("--resum",), "--resume"),
        (("--fork-sesion",), "--fork-session"),
    ],
)
def test_a_suggestion_names_only_an_option_of_the_command_being_run(tmp_path, arguments, suggested):
    result = invoke(tmp_path, *arguments)
    assert result.returncode == 2
    first = result.stderr.splitlines()[0]
    if suggested is None:
        assert "did you mean" not in first, first
    else:
        assert first.endswith(f"; did you mean {suggested}?"), first


def test_an_option_with_a_short_form_and_a_value_names_its_value_once_on_every_python():
    """Python 3.12's argparse writes "-r [SESSION], --resume [SESSION]"; 3.13 and later
    write the value once. Gear Fifth's help writes it once on every Python."""
    import argparse

    from gearfifth.cli_arguments import HelpFormatter

    made = argparse.ArgumentParser(prog="gearfifth", formatter_class=HelpFormatter)
    action = made.add_argument("-r", "--resume", nargs="?", const="", metavar="SESSION")
    switch = made.add_argument("-c", "--continue", action="store_true")
    formatter = made._get_formatter()
    assert formatter._format_action_invocation(action) == "-r, --resume [SESSION]"
    assert formatter._format_action_invocation(switch) == "-c, --continue"


async def test_deny_unapproved_is_an_opt_in_session_setting(tmp_path):
    from gearfifth.cli import finish_config
    from gearfifth.cli_arguments import parser
    from gearfifth.config import default_config

    for flags in ([], ["--deny-unapproved"], ["--continue", "--deny-unapproved"]):
        args = parser().parse_args(flags)
        config = default_config()
        await finish_config(args, config, tmp_path, tmp_path)
        assert config.get("deny_unapproved", False) == ("--deny-unapproved" in flags)
        assert config["approval"] == "remember"
