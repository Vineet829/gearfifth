"""A standard input, output or error that was closed when Gear Fifth started reads or
writes /dev/null, as a redirection to it does, so that nothing fails on the missing one.

The ``gearfifth`` command imports this module before any other. Every file opened
from then on, by Gear Fifth or by a library as it loads, takes the lowest free
descriptor number; a closed stream's number would be handed to the first of them,
and Gear Fifth would then read that file as its input, or fail writing its output
to it. So each closed number is opened on /dev/null first, and the commands that
Gear Fifth runs inherit it as theirs.
"""

import os
import sys


def open_missing_streams() -> None:
    """Open /dev/null for each standard stream that is closed."""
    for fd, name, mode in ((0, "stdin", "r"), (1, "stdout", "w"), (2, "stderr", "w")):
        try:
            os.fstat(fd)
        except OSError:
            # The lowest free number, which is fd: those below it are open by now.
            null = os.open(os.devnull, os.O_RDWR)
            if null != fd:
                os.dup2(null, fd)
                os.close(null)
            os.set_inheritable(fd, True)
        if getattr(sys, name) is None:
            setattr(sys, name, open(fd, mode, closefd=False, errors="backslashreplace"))


open_missing_streams()
