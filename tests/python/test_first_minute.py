"""The first minute with a hosted service, end to end, with real saved keys.

Each run is Gear Fifth's own command line on a pseudo-terminal, with a temporary
home and project and no key variable set; the session's model connection is the
real one. The hosted services are loopback imitations that answer only requests
carrying the key saved for them, so every answer proves which key its request
carried. The one change from an installed Gear Fifth is the address of those
built-in services, and the local ports the first start probes. After each run,
every file under the test's folder except the file of saved keys, and everything
the run printed or drew, is searched for the keys.
"""

import json
import os
import shutil
import tempfile
from pathlib import Path

import pytest
from loopback_models import chat_chunks, served_in_thread
from test_connect_command import CAPTURE, Pty, closed_port, shell_lines

from gearfifth import credentials
from gearfifth.config import load_config

OPENROUTER_KEY = "sk-or-made-up-1f2e3d4c5b6a"
GROQ_KEY = "gsk-made-up-9a8b7c6d5e4f"
KEYS = (OPENROUTER_KEY, GROQ_KEY)

DRIVER = r"""
import dataclasses
import json
import os
import sys

text = os.environ["TEST_CONFIG"]
if text:
    config = Path(os.environ["HOME"]) / ".gearfifth" / "config.toml"
    config.parent.mkdir(mode=0o700, exist_ok=True)
    config.write_text(text)

import gearfifth.model_setup as model_setup
from gearfifth.providers import presets

# The built-in services at loopback addresses; nothing else is replaced.
for name, url in SERVICES.items():
    presets.PRESETS[name] = dataclasses.replace(presets.PRESETS[name], endpoint=url)
model_setup.default_local_candidates = lambda: LOCAL
# Installed runtimes are looked for on an empty PATH, not this computer's.
model_setup.default_program_path = lambda: ""

import gearfifth.cli as cli

sys.argv = ["gearfifth"] + json.loads(os.environ["TEST_ARGS"])
cli.main()
"""


@pytest.fixture
def root():
    """A folder for the runs whose path names no account, as the session's header shows it."""
    folder = Path(tempfile.mkdtemp(prefix="gearfifth-first-", dir="/tmp")).resolve()
    try:
        yield folder
    finally:
        shutil.rmtree(folder, ignore_errors=True)


def service(key, models, answer):
    """A hosted service that lists ``models`` and answers ``answer``, only with ``key``."""

    def allowed(seen):
        return seen.headers.get("authorization") == f"Bearer {key}"

    def listing(seen):
        if not allowed(seen):
            return 401, {"error": {"message": "invalid key"}}
        return 200, {"object": "list", "data": [{"id": name} for name in models]}

    def chat(seen):
        if not allowed(seen):
            return 401, {"error": {"message": "invalid key"}}
        return 200, chat_chunks(text=answer)

    return {("GET", "/v1/models"): listing, ("POST", "/v1/chat/completions"): chat}


def driver(services, local=None):
    local = [("ollama", f"http://127.0.0.1:{closed_port()}/v1")] if local is None else local
    urls = {name: server.url + "/v1" for name, server in services.items()}
    return CAPTURE + f"SERVICES = {urls!r}\nLOCAL = {local!r}\n" + DRIVER


def leaks(folder, *outputs):
    """Every file under ``folder`` but the saved keys, and every output, that holds a key."""
    hits = []
    for path in sorted(folder.rglob("*")):
        if path.name == "credentials.json" or path.is_symlink() or not path.is_file():
            continue
        if any(key.encode() in path.read_bytes() for key in KEYS):
            hits.append(str(path))
    for number, output in enumerate(outputs):
        if any(key in output for key in KEYS):
            hits.append(f"output {number}")
    return hits


def drawn(client):
    log = client.project / "screens.log"
    return log.read_text() if log.exists() else ""


def start(root, args, code):
    """One run in ``root``; the screen an earlier run drew last is not taken for its own."""
    (root / "project" / "screen.json").unlink(missing_ok=True)
    return Pty(root, "", args, driver=code)


def run(client, steps):
    """Run ``steps`` (text to wait for, then keys to send) and the exit status."""
    try:
        for wanted, keys in steps:
            if wanted:
                client.until(wanted, timeout=20)
            if keys:
                client.send(keys)
        return client.wait(20)
    finally:
        client.close()


def authorizations(server, path):
    return [seen.headers.get("authorization") for seen in server.requests if seen.path == path]


def test_connect_then_start_switch_forget_and_start_again_with_saved_keys(root):
    with served_in_thread(
        service(OPENROUTER_KEY, ["vendor-a/coder"], "Answer from OpenRouter."),
        service(GROQ_KEY, ["fast-model"], "Answer from Groq."),
    ) as (openrouter, groq):
        code = driver({"openrouter": openrouter, "groq": groq})

        # 1. gearfifth connect openrouter: the key once, the model, saved.
        client = start(root, ["connect", "openrouter"], code)
        status = run(
            client, [("Key (Enter stops): ", OPENROUTER_KEY + "\r"), ("Model [1]: ", "\r")]
        )
        connected = client.text()
        assert status == 0, connected
        assert "Connected to OpenRouter. Model in use: openrouter/vendor-a/coder" in connected
        assert "gearfifth connect --forget openrouter removes it." in " ".join(connected.split())
        assert credentials.saved_key("openrouter", client.home) == OPENROUTER_KEY
        assert leaks(root, connected) == []

        # 2. A new start uses the saved key with no question; a task gets its answer.
        client = start(root, [], code)
        status = run(
            client,
            [
                ("Tab mode", "Say hello\r"),
                ("Answer from OpenRouter.", "/status\r"),
                ("saved key for openrouter", "/connect groq\r"),
                # 3. /connect to a second service in the session, then a task on it.
                ("Groq key", GROQ_KEY + "\r"),
                ("Choose a model on Groq", "\r"),
                ("Connected to Groq", "Say hello again\r"),
                ("Answer from Groq.", "/status\r"),
                ("saved key for groq", "/quit\r"),
                ("Saved.", None),
            ],
        )
        session = client.text()
        assert status == 0, session
        before_screen = session.split("\x1b[?1049h", 1)[0]
        assert "Service (" not in before_screen and "Model [" not in before_screen
        assert "Key (" not in before_screen and "Server [" not in before_screen
        assert credentials.saved_services(client.home) == ["groq", "openrouter"]
        assert load_config(client.project, home=client.home)["model"]["model"] == "fast-model"
        assert leaks(root, session, drawn(client)) == []

        # Each service received only its own key, in its key header, and answered.
        assert authorizations(openrouter, "/v1/models") == [f"Bearer {OPENROUTER_KEY}"]
        assert authorizations(openrouter, "/v1/chat/completions") == [f"Bearer {OPENROUTER_KEY}"]
        assert authorizations(groq, "/v1/models") == [f"Bearer {GROQ_KEY}"]
        assert authorizations(groq, "/v1/chat/completions") == [f"Bearer {GROQ_KEY}"]
        for server in (openrouter, groq):
            for seen in server.requests:
                others = {k: v for k, v in seen.headers.items() if k != "authorization"}
                assert not any(key in json.dumps([others, seen.body]) for key in KEYS)

        # 4. gearfifth connect --forget groq; access widened meanwhile is removed and said.
        saved = credentials.credentials_path(client.home)
        os.chmod(saved, 0o644)
        client = start(root, ["connect", "--forget", "groq"], code)
        status = run(client, [])
        forgot = client.text()
        assert status == 0, forgot
        assert forgot.splitlines()[0] == "Removed the key saved for groq."
        assert "Still in your configuration: the model groq/fast-model, [providers.groq]." in forgot
        assert "To use groq again: gearfifth connect groq" in forgot
        assert "made it private to you (chmod 600)" in forgot
        assert oct(saved.stat().st_mode & 0o777) == "0o600"
        assert credentials.saved_services(client.home) == ["openrouter"]
        assert leaks(root, forgot) == []

        # 5. The start after that names both ways to give the key, and sends nothing.
        requests = len(groq.requests)
        client = start(root, [], code)
        status = run(client, [])
        refused = " ".join(client.text().split())
        assert status == 2, refused
        assert "no key is saved for groq; set the variable, or save the key with:" in refused
        assert "gearfifth connect groq" in refused
        assert len(groq.requests) == requests
        assert leaks(root, refused) == []


def test_a_first_start_that_finds_nothing_connects_a_service_and_works(root):
    with served_in_thread(
        service(OPENROUTER_KEY, ["vendor-a/coder", "vendor-b/chat"], "Answer from OpenRouter.")
    ) as (openrouter,):
        code = driver({"openrouter": openrouter})
        client = start(root, [], code)
        status = run(
            client,
            [
                ("Provider (a number or a name; Enter stops): ", "openrouter\r"),
                ("Key (Enter stops): ", OPENROUTER_KEY + "\r"),
                ("Model [1]: ", "\r"),
                ("Tab mode", "Say hello\r"),
                ("Answer from OpenRouter.", "/quit\r"),
                ("Saved.", None),
            ],
        )
        first = client.text()
        assert status == 0, first
        lines = shell_lines(client.output, 80)
        assert lines[:2] == [
            "No model is set yet. Connect one, and Gear Fifth keeps it for every start:",
            "a hosted service with its key, a model on this computer, or another address.",
        ]
        assert "Connected to OpenRouter. Model in use: openrouter/vendor-a/coder" in first
        assert leaks(root, first, drawn(client)) == []

        # The second start asks nothing: the saved choice and the saved key are used.
        client = start(root, [], code)
        status = run(client, [("Tab mode", "Again\r"), ("Answer from OpenRouter.", "/quit\r")])
        second = client.text()
        assert status == 0, second
        assert "Connect a provider" not in second and "Key (" not in second
        assert (
            authorizations(openrouter, "/v1/chat/completions") == [f"Bearer {OPENROUTER_KEY}"] * 2
        )
        assert leaks(root, second, drawn(client)) == []


def test_a_saved_key_without_a_model_is_found_like_a_key_variable(root):
    """A key saved for a service counts as something found: no list, no question."""
    with served_in_thread(
        service(OPENROUTER_KEY, ["vendor-a/coder"], "Answer from OpenRouter.")
    ) as (openrouter,):
        code = driver({"openrouter": openrouter})
        home = root / "home"
        home.mkdir()
        credentials.save_key("openrouter", OPENROUTER_KEY, home)
        client = start(root, [], code)
        status = run(client, [("Tab mode", "Say hello\r"), ("Answer from OpenRouter.", "/quit\r")])
        text = client.text()
        assert status == 0, text
        lines = [line for line in shell_lines(client.output, 200) if line.strip()]
        assert lines[:3] == [
            "Found OpenRouter (saved key).",
            "Using openrouter/vendor-a/coder (saved).",
            "Change it with gearfifth connect, or /model for one session.",
        ]
        assert "Set OPENROUTER_API_KEY" not in text
        assert authorizations(openrouter, "/v1/chat/completions") == [f"Bearer {OPENROUTER_KEY}"]
        assert leaks(root, text, drawn(client)) == []


@pytest.mark.parametrize("answer, status", [("\x04", 1), ("\x03", 130)], ids=["ctrl-d", "ctrl-c"])
def test_stopping_at_the_model_list_after_a_checked_key_says_true_lines(root, answer, status):
    """The key was accepted, so the lines must not say that nothing was found; Ctrl-C
    and Ctrl-D end with the same lines."""
    with served_in_thread(service(OPENROUTER_KEY, ["vendor-a/coder"], "unused")) as (openrouter,):
        client = start(root, [], driver({"openrouter": openrouter}))
        ended = run(
            client,
            [
                ("Provider (a number or a name; Enter stops): ", "3\r"),
                ("Key (Enter stops): ", OPENROUTER_KEY + "\r"),
                ("Model [1]: ", answer),
            ],
        )
    lines = [line for line in shell_lines(client.output, 80) if line.strip()]
    assert ended == status, client.text()
    assert "found none" not in client.text()
    # One line: the lead above the list named the ways to connect a model.
    assert lines[-1] == "Stopped; nothing was saved. Run gearfifth connect when you are ready."
    assert "Gear Fifth needs a model" not in client.text()
    assert not (root / "home/.gearfifth/credentials.json").exists()


@pytest.mark.parametrize("answer", ["\r", "\x04", "\x1b\r"], ids=["enter", "ctrl-d", "esc"])
def test_stopping_the_first_start_list_saves_nothing_and_says_what_to_do(root, answer):
    client = start(root, [], driver({}))
    status = run(client, [("Provider (a number or a name; Enter stops): ", answer)])
    lines = [line for line in shell_lines(client.output, 80) if line.strip()]
    assert status == 1, client.text()
    # One line: the lead above the list named the ways to connect a model.
    assert lines[-1] == "Stopped; nothing was saved. Run gearfifth connect when you are ready."
    assert "Gear Fifth needs a model" not in client.text()
    assert not (root / "home/.gearfifth/config.toml").exists()
    assert not (root / "home/.gearfifth/credentials.json").exists()


# The system hands a signal sent to the process to any of its threads. Here the
# signal of Ctrl-C reaches a thread other than the one that waits for the answer,
# as it can after an address was looked up on a worker thread.
ON_ANOTHER_THREAD = r"""
import os, signal, threading, time
from pathlib import Path

def interrupt_from_another_thread():
    while not Path("interrupt").exists():
        time.sleep(0.02)
    signal.pthread_kill(threading.get_ident(), signal.SIGINT)

threading.Thread(target=interrupt_from_another_thread, daemon=True).start()
"""


def test_ctrl_c_at_a_question_stops_also_when_another_thread_receives_it(root):
    with served_in_thread(service(OPENROUTER_KEY, ["vendor-a/coder"], "unused")) as (openrouter,):
        code = driver({"openrouter": openrouter}).replace(
            "import gearfifth.cli as cli", ON_ANOTHER_THREAD + "import gearfifth.cli as cli"
        )
        client = start(root, [], code)
        try:
            client.until("Provider (a number or a name; Enter stops): ", timeout=20)
            client.send("3\r")
            client.until("Key (Enter stops): ", timeout=20)
            client.send(OPENROUTER_KEY + "\r")
            client.until("Model [1]: ", timeout=20)
            (root / "project" / "interrupt").touch()
            ended = client.wait(20)
        finally:
            client.close()
    assert ended == 130, client.text()
    assert "Stopped; nothing was saved." in client.text()
    assert not (root / "home/.gearfifth/credentials.json").exists()
