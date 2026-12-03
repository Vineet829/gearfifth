"""Put on a test child's PYTHONPATH (local_servers.CHILD): the child, such as
``gearfifth models``, finds no model server that runs on this computer."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from local_servers import refuse_local_servers  # noqa: E402

refuse_local_servers()
