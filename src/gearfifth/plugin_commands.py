"""One local plugin command parser for the shell and every session frontend."""

from pathlib import Path

from .plugins import PluginStore
from .protocol import GearFifthError

HELP = (
    "Use plugins list, inspect PATH, install PATH SHA256, show NAME, "
    "read NAME FILE [BYTE_OFFSET], enable NAME SHA256, disable NAME, "
    "upgrade PATH SHA256, or remove NAME"
)


def run_plugin_command(store: PluginStore, words: list[str]) -> dict:
    action = words[0] if words else "list"
    args = words[1:]
    if action == "list" and not args:
        return store.status()
    if action == "inspect" and len(args) == 1:
        return store.review(store.workspace / Path(args[0]).expanduser())
    if action == "show" and len(args) == 1:
        return store.show(args[0])
    if action == "read" and 2 <= len(args) <= 3:
        try:
            offset = int(args[2]) if len(args) == 3 else 0
        except ValueError:
            raise GearFifthError("invalid_arguments", "Plugin offset must be an integer") from None
        return store.read(args[0], args[1], offset)
    if action in {"install", "upgrade"} and len(args) == 2:
        return store.install(
            store.workspace / Path(args[0]).expanduser(), args[1], upgrade=action == "upgrade"
        )
    if action == "enable" and len(args) == 2:
        return store.enable(args[0], args[1])
    if action in {"disable", "remove"} and len(args) == 1:
        return store.disable(args[0]) if action == "disable" else store.remove(args[0])
    raise GearFifthError("invalid_arguments", HELP)
