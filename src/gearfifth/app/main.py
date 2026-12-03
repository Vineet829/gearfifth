"""``gearfifth-app``: start the desktop app for one folder."""

from __future__ import annotations

# Before any other import, as in the gearfifth command: no file opened as the app
# starts takes the number of a standard stream that a launcher left closed.
from gearfifth import standard_streams  # noqa: F401

# isort: split
import argparse
import sys
from pathlib import Path

from gearfifth import platform_check  # noqa: F401 - stops on native Windows first
from gearfifth.modes import ModeChoices

INSTALL_HINT = (
    "gearfifth-app needs the optional Qt packages, PySide6-Essentials and PySide6-WebEngine.\n"
    "Install Gear Fifth with the app extra:\n"
    '  uv tool install --reinstall "gearfifth[app] @ git+https://github.com/Vineet829/gearfifth"\n'
    "In a checkout of Gear Fifth: uv sync --extra app\n"
)


def app_parser() -> argparse.ArgumentParser:
    from gearfifth.cli_arguments import FrontendParser, add_mode_options
    from gearfifth.cli_arguments import parser as gearfifth_parser

    # The options both commands take are described in the words of gearfifth --help.
    terminal = {action.dest: action for action in gearfifth_parser()._actions}

    def same(name: str) -> dict:
        return {"help": terminal[name].help, "metavar": terminal[name].metavar}

    parser = FrontendParser(
        prog="gearfifth-app",
        description="Gear Fifth desktop app",
        epilog=(
            "Started from a terminal, the app opens in its own window and the prompt comes"
            " back at once; what the app prints goes to ~/.gearfifth/logs/app.log."
            " The app needs the app extra: uv tool install --reinstall"
            ' "gearfifth[app] @ git+https://github.com/Vineet829/gearfifth"'
        ),
        allow_abbrev=False,
        add_help=False,
    )
    parser.add_argument("-h", "--help", action="help", help=terminal["help"].help)
    parser.add_argument("--workspace", type=Path, **same("workspace"))
    parser.add_argument("--session-id", metavar="SESSION", help="resume this saved session")
    # docs is sent as it is: docs mode is turned on with /docs only, and the session
    # says so. ask changes nothing and says that Ask is a permission (cli_arguments).
    parser.add_argument("--mode", choices=ModeChoices(("plan", "build", "tdd")), **same("mode"))
    parser.add_argument("--provider", **same("provider"))
    parser.add_argument("--model", **same("model"))
    parser.add_argument("--effort", **same("effort"))
    parser.add_argument("--endpoint", **same("endpoint"))
    parser.add_argument("--api-key-env", **same("api_key_env"))
    parser.add_argument("--auto", action="store_true", default=None, help=terminal["auto"].help)
    add_mode_options(parser, terminal["sandbox"].help)
    parser.add_argument(
        "--subagents", action="store_true", default=None, help=terminal["subagents"].help
    )
    # Its name in Gear Fifth 0.3.0: still taken, not listed; the app says so once.
    parser.add_argument("--helpers", action="store_true", default=None, help=argparse.SUPPRESS)
    parser.add_argument(
        "--trust-project", action="store_true", default=None, help=terminal["trust_project"].help
    )
    return parser


def qt_available() -> bool:
    try:
        import PySide6.QtWebChannel  # noqa: F401
        import PySide6.QtWebEngineWidgets  # noqa: F401
        import PySide6.QtWidgets  # noqa: F401
    except ImportError:
        return False
    return True


def qt_installed() -> bool:
    """The Qt packages are there, found without loading them."""
    from importlib.util import find_spec

    try:
        return all(
            find_spec(name) is not None
            for name in ("PySide6.QtWebChannel", "PySide6.QtWebEngineWidgets", "PySide6.QtWidgets")
        )
    except (ImportError, ValueError):
        return False


def main(argv: list[str] | None = None) -> None:
    import time

    from . import launch

    started = time.perf_counter()
    launch.take_ready()
    parser = app_parser()
    options = parser.parse_args(argv)
    # Typed in a terminal: the app runs on its own and the prompt comes back. The
    # terminal's side only looks for Qt; the app loads it.
    terminal = launch.from_terminal()
    if not (qt_installed() if terminal else qt_available()):
        parser.exit(2, INSTALL_HINT)
    if terminal:
        sys.exit(launch.start_detached(sys.argv[1:] if argv is None else list(argv)))
    from ..crash import record_crash
    from .webapp import run

    try:
        status = run(options, started)
    except Exception as error:
        parser.exit(2, f"Gear Fifth app: {record_crash(error, 'gearfifth-app')}\n")
    sys.exit(status)


if __name__ == "__main__":
    main()
