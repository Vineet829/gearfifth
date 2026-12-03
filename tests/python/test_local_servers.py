"""The programs that the gate starts reach no model server that runs on this computer.

Gear Fifth looks for local model servers at their default addresses (local_servers.py).
The CLI suites start it with scripts/program_env.py, whose PYTHONPATH makes it refuse
those addresses; ui_cli's screen hook passes that on. Each check here listens itself on
a default port that nothing uses, as a model server would, and finds that nothing came:
no check tries a port that a real server may use.
"""

import socket
import subprocess
import sys
from pathlib import Path

import local_servers
import pytest

REPO = Path(__file__).resolve().parents[2]
BINARY = str(Path(sys.executable).with_name("gearfifth"))
REFUSED = "no model server runs here during the tests"


@pytest.fixture
def scripts(monkeypatch):
    monkeypatch.syspath_prepend(str(REPO / "scripts"))
    import features_cli
    import program_env
    import ui_cli

    return features_cli, program_env, ui_cli


@pytest.fixture
def listening():
    """A default local model server port that nothing uses here, listened on by the test."""
    for port in sorted(local_servers.default_ports()):
        server = socket.socket()
        try:
            server.bind(("127.0.0.1", port))
        except OSError:
            server.close()
            continue
        server.listen()
        server.setblocking(False)
        try:
            yield port, server
        finally:
            server.close()
        return
    pytest.skip("every default port of a local model server is in use here")


def came(server) -> bool:
    try:
        server.accept()[0].close()
    except BlockingIOError:
        return False
    return True


def connect(port, env):
    code = f"import socket; socket.create_connection(('127.0.0.1', {port}), timeout=2)"
    return subprocess.run(
        [sys.executable, "-c", code], env=env, capture_output=True, text=True, timeout=60
    )


def test_a_program_a_suite_starts_refuses_the_local_model_server_ports(
    scripts, listening, tmp_path
):
    features_cli, program_env, ui_cli = scripts
    port, server = listening
    result = connect(port, program_env.program_env(tmp_path))
    assert result.returncode != 0 and REFUSED in result.stderr, result.stderr
    # ui_cli puts its screen hook first on PYTHONPATH; the hook runs the refusal too.
    hook = tmp_path / "screen-hook"
    hook.mkdir()
    (hook / "sitecustomize.py").write_text(ui_cli.SCREEN_HOOK)
    paths = f"{hook}:{program_env.NO_LOCAL_SERVERS}"
    result = connect(port, program_env.program_env(tmp_path, PYTHONPATH=paths))
    assert result.returncode != 0 and REFUSED in result.stderr, result.stderr
    assert not came(server)


def test_gearfifth_models_in_a_suite_reaches_no_local_model_server(scripts, listening):
    features_cli, program_env, _ = scripts
    port, server = listening
    with features_cli.fixture(BINARY) as f:
        assert f.env["PYTHONPATH"] == str(program_env.NO_LOCAL_SERVERS)
        listed = subprocess.run(
            [BINARY, "models", "--json"],
            cwd=f.project,
            env=f.env,
            capture_output=True,
            text=True,
            timeout=60,
        )
    assert listed.returncode == 0, listed.stdout + listed.stderr
    assert not came(server), listed.stdout
    assert f":{port}" not in listed.stdout


def test_every_suite_starts_its_programs_with_program_env():
    for suite in sorted((REPO / "scripts").glob("*_cli.py")):
        assert '"HOME":' not in suite.read_text(), f"{suite.name} builds an environment"
