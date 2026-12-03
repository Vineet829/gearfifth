"""No test reaches a model server that runs on this computer.

Gear Fifth looks for local model servers at their default addresses (Ollama at
localhost:11434, LM Studio, llama.cpp, vLLM, SGLang: model_setup.LOCAL_ORDER). A test
that does so, in the test process or in a child such as ``gearfifth models``, would
reach a server the user runs and depend on it. ``refuse_local_servers`` refuses every
connection to those loopback ports, as when none runs; a test's own imitation servers
listen on ports of their own and are not touched.
"""

import sys
from pathlib import Path
from urllib.parse import urlsplit

LOOPBACK = {"127.0.0.1", "::1", "localhost"}
# What a test adds to a child Python's environment, so that the child refuses them too.
CHILD = {"PYTHONPATH": str(Path(__file__).with_name("no_local_servers"))}


def default_ports() -> set[int]:
    from gearfifth.model_setup import default_local_candidates

    return {urlsplit(endpoint).port for _preset, endpoint in default_local_candidates()}


def refuse_local_servers() -> None:
    """Refuse connections to the default local model server ports from now on.

    The ports are read here, once: read later, they could come from a test that
    replaced the default addresses with its own imitation server's."""
    ports = default_ports()

    def hook(event, args):
        if event != "socket.connect":
            return
        address = args[1]
        if isinstance(address, tuple) and len(address) >= 2 and address[0] in LOOPBACK:
            if address[1] in ports:
                raise ConnectionRefusedError(111, "no model server runs here during the tests")

    sys.addaudithook(hook)
