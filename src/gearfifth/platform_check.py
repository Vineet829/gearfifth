"""Stop on native Windows with one message, before POSIX-only modules are imported.

Every command entry point imports this module first. Gear Fifth needs POSIX file
locks, process groups and terminal control, which WSL2 provides.
"""

import os
import sys

from gearfifth import DOCS_URL

MESSAGE = (
    "Gear Fifth runs on macOS and Linux. Native Windows is not supported, because Gear Fifth needs "
    "POSIX file locks, process groups and terminal control; install and run it inside "
    f"WSL2 instead (see {DOCS_URL}LINUX_WINDOWS.md)."
)

try:
    if os.name != "posix":
        raise ImportError(os.name)
    import fcntl  # noqa: F401
    import termios  # noqa: F401
except ImportError:
    sys.stderr.write("Gear Fifth: " + MESSAGE + "\n")
    raise SystemExit(2) from None
