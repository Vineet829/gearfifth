"""Custom subagents: bounded, non-executable profiles and private project-scoped notes."""

from __future__ import annotations

import hashlib
import itertools
import json
import os
import re
import tomllib
from dataclasses import asdict, dataclass
from pathlib import Path

from .instructions import open_regular_file
from .memory import MemoryStore
from .protocol import GearFifthError

READ_TOOLS = frozenset({"read", "list", "glob", "grep", "map"})
FILE_TOOLS = READ_TOOLS | {"edit", "write"}
MAX_PROFILES = 32
MAX_CANDIDATES = 128
MAX_FILE_BYTES = 16 * 1024
# The kinds of custom subagent as Gear Fifth 0.3.0 named them: still read, and the
# catalogue says once which file names one so.
FORMER_KINDS = {"helper": "subagent", "worker": "team"}

CATALOGUE_SPEC = {
    "name": "agents",
    "description": "List custom read-only subagents. Instructions and saved notes stay outside your context. Delegate with task(profile=name, prompt=...). Follow next_cursor to browse more.",
    "input_schema": {
        "type": "object",
        "properties": {
            "cursor": {"type": "integer", "minimum": 0},
            "limit": {"type": "integer", "minimum": 1, "maximum": 8},
        },
        "required": [],
        "additionalProperties": False,
    },
    "effects": ["read"],
}


@dataclass(frozen=True)
class Profile:
    name: str
    scope: str
    path: str
    sha256: str
    description: str
    instructions: str
    tools: tuple[str, ...]
    max_requests: int
    memory: bool
    kind: str = "subagent"

    @property
    def memory_namespace(self) -> str:
        # A repository shadowing a personal profile must not inherit its notes.
        return f"agent:{self.scope}:{self.name}"

    def metadata(self) -> dict:
        return {
            key: value
            for key, value in asdict(self).items()
            if key not in {"instructions", "path", "sha256"}
            and not (key == "kind" and value == "subagent")
        }

    def provenance(self) -> dict:
        return {key: getattr(self, key) for key in ("name", "scope", "path", "sha256")}


def _read_profile(path: Path, scope: str, notes: list[str] | None = None) -> Profile:
    with open_regular_file(path) as source:
        raw = source.read(MAX_FILE_BYTES + 1)
    return parse_profile(raw, path, scope, notes)


def parse_profile(raw: bytes, path: Path, scope: str, notes: list[str] | None = None) -> Profile:
    """Validate bounded profile bytes from a file or reviewed plugin snapshot. A former
    kind's name is read as the kind it became, and ``notes`` gets the line that says so."""
    if not re.fullmatch(r"[a-z][a-z0-9-]{0,47}", path.stem):
        raise GearFifthError(
            "invalid_arguments",
            "Profile filenames need 1–48 lowercase letters, digits or hyphens, starting with a letter",
        )
    if len(raw) > MAX_FILE_BYTES:
        raise GearFifthError("invalid_arguments", "Profile exceeds 16 KiB")
    try:
        data = tomllib.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeError, RecursionError):
        raise GearFifthError("invalid_arguments", "Profile must contain valid UTF-8 TOML") from None
    if set(data) - {"description", "instructions", "tools", "max_requests", "memory", "kind"}:
        raise GearFifthError(
            "invalid_arguments",
            "Unsupported profile fields; profiles cannot choose credentials, hooks, models or permissions",
        )
    for key, limit in (("description", 240), ("instructions", 12 * 1024)):
        value = data.get(key)
        if (
            not isinstance(value, str)
            or not value.strip()
            or "\0" in value
            or len(value.encode()) > limit
        ):
            raise GearFifthError(
                "invalid_arguments",
                f"Profile {key} requires nonempty text of at most {limit} UTF-8 bytes",
            )
    kind = data.get("kind", "subagent")
    if isinstance(kind, str) and kind in FORMER_KINDS:
        if notes is not None:
            notes.append(f'In {path}, kind = "{kind}" is now kind = "{FORMER_KINDS[kind]}".')
        kind = FORMER_KINDS[kind]
    if kind not in ("subagent", "team"):
        raise GearFifthError("invalid_arguments", "Profile kind must be subagent or team")
    permitted = FILE_TOOLS if kind == "team" else READ_TOOLS
    tools = data.get("tools", sorted(READ_TOOLS))
    maximum, memory = data.get("max_requests", 4), data.get("memory", False)
    if (
        not isinstance(tools, list)
        or any(not isinstance(tool, str) or tool not in permitted for tool in tools)
        or len(set(tools)) != len(tools)
    ):
        raise GearFifthError(
            "invalid_arguments",
            "Profile tools must be a unique list drawn from " + ", ".join(sorted(permitted)),
        )
    if type(maximum) is not int or not 1 <= maximum <= 12 or type(memory) is not bool:
        raise GearFifthError(
            "invalid_arguments",
            "Profile max_requests must be 1–12 and memory must be true or false",
        )
    if kind == "team" and memory:
        raise GearFifthError("invalid_arguments", "Team subagents do not have saved notes")
    return Profile(
        path.stem,
        scope,
        str(path),
        hashlib.sha256(raw).hexdigest(),
        " ".join(data["description"].split()),
        data["instructions"].strip(),
        tuple(tools),
        maximum,
        memory,
        kind,
    )


class ProfileCatalogue:
    """Snapshot definitions; changed files require an explicit local reload."""

    def __init__(self, workspace: Path, home: Path):
        self.workspace, self.home = workspace.resolve(strict=True), home.resolve(strict=True)
        self.profiles: dict[str, Profile] = {}
        self.warnings: list[str] = []
        self.plugins = None
        self.reload()

    def reload(self) -> dict:
        found, warnings = {}, []
        for root, scope in ((self.home, "user"), (self.workspace, "project")):
            directory = root / ".gearfifth/agents"
            try:
                with os.scandir(directory) as entries:
                    files = [
                        Path(entry.path) for entry in itertools.islice(entries, MAX_CANDIDATES + 1)
                    ]
            except FileNotFoundError:
                continue
            except OSError:
                warnings.append(f"Cannot read profiles in {directory}")
                continue
            if len(files) > MAX_CANDIDATES:
                warnings.append(f"Skipped {directory}: more than {MAX_CANDIDATES} entries")
                continue
            for file in sorted(files):
                if file.suffix != ".toml":
                    continue
                # A broken project override is an error, not a silent switch to
                # a different personal profile with potentially sensitive notes.
                mine = found.pop(file.stem, None)
                try:
                    found[file.stem] = _read_profile(file, scope, warnings)
                except GearFifthError as error:
                    warnings.append(f"Skipped profile {file}: {error.message}")
                    continue
                # A project profile replaces yours of the same name, and says so
                # (not when the project is your home folder: then it is the same file).
                if mine is not None and mine.path != str(file):
                    warnings.append(
                        f"Project profile {file.stem} used instead of your own profile "
                        "with that name"
                    )
        names = sorted(found)
        if self.plugins is not None:
            active_plugins = self.plugins.active_names()
            for profile in self.plugins.profiles:
                if profile.scope.removeprefix("plugin:") in active_plugins:
                    found[profile.name] = profile
            # Standalone profiles keep priority at the existing catalogue limit.
            names += sorted(set(found) - set(names))
        if len(names) > MAX_PROFILES:
            warnings.append(f"Only the first {MAX_PROFILES} profiles by name are available")
        self.profiles = {name: found[name] for name in names[:MAX_PROFILES]}
        self.warnings = warnings
        return self.status()

    def status(self) -> dict:
        return {
            "profiles": [item.metadata() for item in self.available()],
            "warnings": list(self.warnings),
        }

    def available(self, kinds: set[str] | None = None) -> list[Profile]:
        active = self.plugins.active_names() if self.plugins is not None else set()
        return [
            profile
            for profile in self.profiles.values()
            if (kinds is None or profile.kind in kinds)
            and (
                not profile.scope.startswith("plugin:")
                or profile.scope.removeprefix("plugin:") in active
            )
        ]

    def check_active(self, profile: Profile) -> None:
        """Running profiles keep their snapshot, but plugin revocation remains live."""
        if profile.scope.startswith("plugin:"):
            if self.plugins is None:
                raise GearFifthError("policy_denied", "Plugin profile is no longer available")
            self.plugins.check_profile(profile)

    def select(self, name: str, *, kind: str | None = None) -> Profile:
        if not isinstance(name, str) or name not in self.profiles:
            raise GearFifthError(
                "invalid_arguments",
                "Unknown custom subagent; use /agents or the agents tool to list them",
            )
        profile = self.profiles[name]
        if kind is not None and profile.kind != kind:
            raise GearFifthError(
                "mode_forbidden",
                "This custom subagent requires "
                + ("a team task" if profile.kind == "team" else "the task tool"),
            )
        if profile.scope.startswith("plugin:"):
            self.check_active(profile)
            return profile
        try:
            current = _read_profile(Path(profile.path), profile.scope)
        except GearFifthError:
            raise GearFifthError(
                "invalid_arguments", "Custom subagent definition is unavailable; use /agents reload"
            ) from None
        if current.sha256 != profile.sha256:
            raise GearFifthError(
                "invalid_arguments",
                "Custom subagent definition changed; inspect it and use /agents reload",
            )
        return profile

    def memory(self, name: str) -> MemoryStore:
        profile = self.select(name)
        if not profile.memory:
            raise GearFifthError("invalid_arguments", "This profile has memory disabled")
        # One store per namespace for the session: it remembers which revision it showed,
        # so a change never replaces a newer correction unseen (see MemoryStore).
        stores = self.__dict__.setdefault("_memory_stores", {})
        if profile.memory_namespace not in stores:
            stores[profile.memory_namespace] = MemoryStore(
                self.home, self.workspace, namespace=profile.memory_namespace
            )
        return stores[profile.memory_namespace]

    def page(
        self,
        cursor: int = 0,
        limit: int = 5,
        *,
        budget: int = 4096,
        kinds: set[str] | None = None,
    ) -> str:
        if (
            type(cursor) is not int
            or not 0 <= cursor <= MAX_PROFILES
            or type(limit) is not int
            or not 1 <= limit <= 8
        ):
            raise GearFifthError("invalid_arguments", "Profile cursor must be 0–32 and limit 1–8")
        entries = self.available(kinds)
        page = {"profiles": [], "total": len(entries), "next_cursor": None}

        def encode():
            return json.dumps(page, ensure_ascii=False, separators=(",", ":"))

        following = min(cursor, len(entries))
        for entry in entries[cursor : cursor + limit]:
            page["profiles"].append(entry.metadata())
            page["next_cursor"] = following + 1 if following + 1 < len(entries) else None
            if len(encode().encode()) > budget:
                page["profiles"].pop()
                break
            following += 1
        page["next_cursor"] = following if following < len(entries) else None
        output = encode()
        if len(output.encode()) > budget or not page["profiles"] and cursor < len(entries):
            raise GearFifthError(
                "invalid_arguments", "Tool output budget is too small for a profile entry"
            )
        return output
