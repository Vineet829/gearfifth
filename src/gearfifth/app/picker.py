"""The model list and the service list behind the app's pickers. No Qt here.

The model list is the runtime's own: the line protocol's ``models`` method sends
the ``/model`` list as data (``model_setup.ModelMenu``, which the full-screen
terminal draws too), and a choice switches with ``/model NAME``, as the terminal
does. ``menu_view`` takes that data as it arrives and keeps only what the page
draws, every text made one safe line. Connecting a service needs a key and the
full-screen terminal's steps, which the protocol does not offer; the app names the
service and shows the terminal command to run.
"""

from __future__ import annotations

from dataclasses import dataclass

from ..connect_command import HOSTED_ORDER
from ..providers.presets import PRESETS
from .text import one_line

MAX_GROUPS = 64
MAX_ROWS = 2000  # rows in all groups together
GROUP_STATES = {"asking", "listed", "failed", "loading", "unlisted", "empty", "stopped"}


def _text(value, limit: int = 400) -> str:
    return one_line(value)[:limit] if isinstance(value, str) else ""


def _number(value) -> int | None:
    return value if type(value) is int and value >= 0 else None


def menu_view(data) -> dict:
    """The runtime's model list, as the page draws it: groups by server with their
    rows and state, the pinned lines with their commands, the roles and whether
    the list is still being filled. Anything unexpected is left out."""
    data = data if isinstance(data, dict) else {}
    groups, total = [], 0
    for entry in data.get("groups") if isinstance(data.get("groups"), list) else []:
        if not isinstance(entry, dict) or len(groups) >= MAX_GROUPS:
            continue
        rows = []
        for row in entry.get("rows") if isinstance(entry.get("rows"), list) else []:
            if not isinstance(row, dict) or not _text(row.get("reference")):
                continue
            if total >= MAX_ROWS:
                break
            total += 1
            rows.append(
                {
                    "reference": _text(row["reference"]),
                    "model": _text(row.get("model")) or _text(row["reference"]),
                    "context": _number(row.get("context_window")),
                    "memory": _text(row.get("memory"), 80),
                    "loaded": row.get("loaded") is True,
                    "loading": row.get("loading") is True,
                    "cpu_share": _number(row.get("cpu_share")),
                    "chat_only": row.get("chat_only") is True,
                    "not_running": row.get("not_running") is True,
                    "in_use": row.get("in_use") is True,
                }
            )
        state = entry.get("state") if entry.get("state") in GROUP_STATES else "listed"
        groups.append(
            {
                "name": _text(entry.get("name"), 120),
                "label": _text(entry.get("label"), 120),
                "address": _text(entry.get("address"), 300),
                "kind": _text(entry.get("kind"), 20),
                "state": state,
                "tone": "warning" if entry.get("tone") == "warning" else "",
                "line": _text(entry.get("line"), 600),
                "rows": rows,
            }
        )
    pinned = []
    for entry in data.get("pinned") if isinstance(data.get("pinned"), list) else []:
        if isinstance(entry, dict) and _text(entry.get("text")):
            pinned.append(
                {"text": _text(entry["text"], 600), "command": _text(entry.get("command"))}
            )
    roles = []
    for entry in data.get("roles") if isinstance(data.get("roles"), list) else []:
        if isinstance(entry, dict) and _text(entry.get("role")):
            roles.append(
                {
                    "role": _text(entry["role"], 40),
                    "model": _text(entry.get("model")),
                    "effort": _text(entry.get("effort"), 40),
                    "where": _text(entry.get("where"), 400),
                }
            )
    status = [
        _text(line.get("text"), 600)
        for line in (data.get("status") if isinstance(data.get("status"), list) else [])
        if isinstance(line, dict) and not line.get("source") and _text(line.get("text"))
    ]
    return {
        "current": _text(data.get("current")),
        "groups": groups,
        "pinned": pinned[:2],
        "roles": roles[:12],
        "roles_heading": _text(data.get("roles_heading"), 200),
        "notes": status[:2],
        "searching": data.get("searching") is True,
        "filling": data.get("filling") is True,
    }


@dataclass(frozen=True)
class ServiceRow:
    name: str  # what `gearfifth connect NAME` takes; "" for the general steps
    label: str
    note: str = ""

    @property
    def command(self) -> str:
        return "gearfifth connect" + (f" {self.name}" if self.name else "")


def connect_services() -> list[ServiceRow]:
    """The services the terminal's connect steps offer, in the order it lists them."""
    names = [name for name in HOSTED_ORDER if name in PRESETS and not PRESETS[name].local]
    names += [name for name, preset in PRESETS.items() if not preset.local and name not in names]
    rows = [ServiceRow(name, PRESETS[name].label) for name in names]
    rows.append(ServiceRow("", "A model on this computer", "no key needed"))
    rows.append(ServiceRow("", "Another server address", "its address, and a key if it needs one"))
    return rows
