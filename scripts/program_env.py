"""The environment of the programs that the CLI suites start.

A small fixed environment with the suite's own home folder. The programs also refuse
the default addresses of model servers that may run on this computer
(tests/python/local_servers.py): Gear Fifth looks for local servers there, as in a
first start, /model or gearfifth models, and no suite may reach one that runs here.
"""

from pathlib import Path

# On PYTHONPATH, its sitecustomize makes a program refuse those addresses.
NO_LOCAL_SERVERS = Path(__file__).resolve().parents[1] / "tests" / "python" / "no_local_servers"


def program_env(home, **more: str) -> dict[str, str]:
    """HOME, a plain PATH and TERM=dumb, the refusal of local model servers, then ``more``."""
    return {
        "HOME": str(home),
        "PATH": "/usr/bin:/bin",
        "TERM": "dumb",
        "PYTHONPATH": str(NO_LOCAL_SERVERS),
        **more,
    }
