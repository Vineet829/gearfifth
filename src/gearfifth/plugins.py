"""Workspace-scoped plugin installation and immutable runtime selections."""

from __future__ import annotations

import copy
import hashlib
from collections.abc import Iterable
from pathlib import Path

from .execution import PROVIDER_KEY_VARIABLES, credential_names
from .execution.storage import load_json, lock_file, private_directory, save_json
from .plugin_package import (
    DIGEST,
    MAX_SNAPSHOT_BYTES,
    NAME,
    VERSION,
    Package,
    invalid,
    parse_package,
    read_package,
)
from .protocol import GearFifthError

MAX_PLUGINS = 16


class PluginStore:
    """Only explicit local user commands can modify the private registry."""

    def __init__(self, home: Path, workspace: Path):
        self.workspace = Path(workspace).resolve(strict=True)
        self.scope = hashlib.sha256(str(self.workspace).encode()).hexdigest()
        self.root = Path(home).resolve(strict=True) / ".gearfifth/plugins" / self.scope

    def _state(self) -> dict:
        empty = {"schema": 1, "workspace": self.scope, "plugins": {}}
        if not private_directory(self.root, create=False):
            return empty
        path = self.root / "state.json"
        if not path.exists() and not path.is_symlink():
            return empty
        try:
            value = load_json(path, 64 * 1024)
            rows = value["plugins"]
            valid = (
                set(value) == set(empty)
                and type(value["schema"]) is int
                and value["schema"] == 1
                and value["workspace"] == self.scope
            )
            valid = valid and isinstance(rows, dict) and len(rows) <= MAX_PLUGINS
            valid = valid and all(
                NAME.fullmatch(name)
                and isinstance(row, dict)
                and set(row) == {"sha256", "version", "enabled"}
                and isinstance(row["sha256"], str)
                and DIGEST.fullmatch(row["sha256"])
                and isinstance(row["version"], str)
                and VERSION.fullmatch(row["version"])
                and type(row["enabled"]) is bool
                for name, row in rows.items()
            )
        except (KeyError, TypeError, UnicodeError, RecursionError):
            valid = False
        if not valid:
            raise invalid("Plugin registry scope or integrity check failed")
        return value

    @staticmethod
    def _expected(actual: str, expected: str) -> None:
        if not isinstance(expected, str) or not DIGEST.fullmatch(expected) or expected != actual:
            raise invalid(
                "Plugin digest changed or does not match the reviewed SHA256; inspect it again"
            )

    def _entry(self, state: dict, name: str) -> dict:
        if not isinstance(name, str) or name not in state["plugins"]:
            raise invalid("Plugin is not installed in this workspace")
        return state["plugins"][name]

    def package(self, name: str, row: dict | None = None) -> Package:
        row = row or self._entry(self._state(), name)
        directory = self.root / "packages"
        if not private_directory(directory, create=False):
            raise invalid("Installed plugin snapshot is missing")
        try:
            data = load_json(directory / (row["sha256"] + ".json"), MAX_SNAPSHOT_BYTES)
            if (
                set(data) != {"schema", "files"}
                or type(data["schema"]) is not int
                or data["schema"] != 1
            ):
                raise invalid("Plugin snapshot integrity check failed")
            package = parse_package(data["files"])
        except (OSError, UnicodeError, RecursionError) as error:
            raise GearFifthError("io", "Plugin snapshot is missing or damaged") from error
        if (
            package.sha256 != row["sha256"]
            or package.name != name
            or package.version != row["version"]
        ):
            raise invalid("Plugin snapshot integrity check failed")
        return package

    def status(self) -> dict:
        return {
            "workspace": str(self.workspace),
            "plugins": [
                {"name": name, **row} for name, row in sorted(self._state()["plugins"].items())
            ],
        }

    @staticmethod
    def review(source: Path) -> dict:
        try:
            return read_package(source).review()
        except (UnicodeError, RecursionError) as error:
            raise invalid("Plugin contains invalid or excessively nested text") from error

    def show(self, name: str) -> dict:
        row = self._entry(self._state(), name)
        return {**self.package(name, row).review(), "enabled": row["enabled"]}

    def read(self, name: str, path: str, offset: int = 0) -> dict:
        package = self.package(name)
        if path not in package.files:
            raise invalid("File is not declared by this plugin")
        raw = package.files[path].encode()
        if type(offset) is not int or not 0 <= offset <= len(raw):
            raise invalid("Invalid plugin file byte offset")
        try:
            raw[offset:].decode()
        except UnicodeError:
            raise invalid("Plugin offset must be a UTF-8 boundary") from None
        text = raw[offset : offset + 4096].decode(errors="ignore")
        end = offset + len(text.encode())
        return {
            "path": path,
            "sha256": hashlib.sha256(raw).hexdigest(),
            "text": text,
            "offset": offset,
            "next_offset": end if end < len(raw) else None,
        }

    def _cleanup(self, digest: str | None) -> str | None:
        if digest is None:
            return None
        try:
            directory = self.root / "packages"
            if private_directory(directory, create=False):
                (directory / (digest + ".json")).unlink(missing_ok=True)
        except (OSError, GearFifthError):
            return "Registry updated; an inactive snapshot remains on disk because cleanup failed"
        return None

    def install(self, source: Path, expected: str, *, upgrade: bool = False) -> dict:
        try:
            package = read_package(source)
        except (UnicodeError, RecursionError) as error:
            raise invalid("Plugin contains invalid or excessively nested text") from error
        self._expected(package.sha256, expected)
        private_directory(self.root)
        with lock_file(self.root / "lock"):
            state = self._state()
            old = state["plugins"].get(package.name)
            if upgrade:
                if old is None:
                    raise invalid("Plugin is not installed; use install first")
                if tuple(map(int, package.version.split("."))) <= tuple(
                    map(int, old["version"].split("."))
                ):
                    raise invalid("An upgrade requires a strictly newer major.minor.patch version")
            elif old is not None:
                raise invalid("Plugin is already installed; review a newer release and use upgrade")
            elif len(state["plugins"]) >= MAX_PLUGINS:
                raise invalid("At most 16 plugins may be installed per workspace")
            save_json(
                self.root / "packages" / (package.sha256 + ".json"),
                {"schema": 1, "files": package.files},
            )
            state["plugins"][package.name] = {
                "version": package.version,
                "sha256": package.sha256,
                "enabled": False,
            }
            save_json(self.root / "state.json", state)
            warning = self._cleanup(old["sha256"] if old else None)
        return {
            "name": package.name,
            "version": package.version,
            "sha256": package.sha256,
            "enabled": False,
            "notice": "Installed disabled. Use enable NAME SHA256 after reviewing the snapshot.",
            **({"warning": warning} if warning else {}),
        }

    def enable(self, name: str, expected: str) -> dict:
        private_directory(self.root)
        with lock_file(self.root / "lock"):
            state = self._state()
            row = self._entry(state, name)
            self._expected(row["sha256"], expected)
            self.package(name, row)
            row["enabled"] = True
            save_json(self.root / "state.json", state)
        return {
            "name": name,
            **row,
            "notice": "Enabled for new sessions. Reopen Gear Fifth to load newly enabled components.",
        }

    def _deactivate(self, name: str, *, remove: bool) -> dict:
        private_directory(self.root)
        with lock_file(self.root / "lock"):
            state = self._state()
            row = self._entry(state, name)
            if remove:
                del state["plugins"][name]
            else:
                row["enabled"] = False
            save_json(self.root / "state.json", state)
            warning = self._cleanup(row["sha256"]) if remove else None
        return {
            "name": name,
            "state": "removed" if remove else "disabled",
            "notice": "New component uses are blocked. Existing conversation text and user-managed custom subagent notes remain.",
            **({"warning": warning} if warning else {}),
        }

    def disable(self, name: str) -> dict:
        return self._deactivate(name, remove=False)

    def remove(self, name: str) -> dict:
        return self._deactivate(name, remove=True)

    def check(self, name: str, sha256: str) -> None:
        row = self._state()["plugins"].get(name)
        if row is None or not row["enabled"] or row["sha256"] != sha256:
            raise GearFifthError(
                "policy_denied",
                "Plugin was disabled, removed or changed; reopen the session to load the current selection",
            )
        self.package(name, row)


class PluginSnapshot:
    """Pinned enabled releases; every new component use rechecks user selection."""

    def __init__(
        self,
        store: PluginStore,
        *,
        skill_slots: int = 50,
        profile_slots: int = 32,
        reserved_servers=(),
        provider_key_env: str | Iterable[str] | None = None,
    ):
        self.store = store
        self.skills, self.profiles, self.servers = [], [], {}
        self.digests, self.server_owners, self.warnings = {}, {}, []
        try:
            rows = store._state()["plugins"]
        except (GearFifthError, OSError) as error:
            self.warnings.append("Plugins unavailable: " + str(error))
            return
        for name, row in sorted(rows.items()):
            if not row["enabled"]:
                continue
            try:
                package = store.package(name, row)
                if (
                    len(self.skills) + len(package.skills) > skill_slots
                    or len(self.profiles) + len(package.profiles) > profile_slots
                ):
                    raise invalid(
                        "Enabled components exceed the skill or custom subagent catalogue limit"
                    )
                if (
                    set(package.servers).intersection(reserved_servers)
                    or len(reserved_servers) + len(self.servers) + len(package.servers) > 32
                ):
                    raise invalid("Plugin MCP server names collide or exceed the server limit")
                if any(
                    (credential_names(provider_key_env) | PROVIDER_KEY_VARIABLES).intersection(
                        [*server.get("env", []), server.get("bearer_token_env")]
                    )
                    for server in package.servers.values()
                ):
                    raise invalid(
                        "Plugin MCP must use a credential variable separate from the model provider"
                    )
            except (GearFifthError, OSError) as error:
                self.warnings.append(f"Skipped plugin {name}: {error}")
                continue
            self.digests[name] = package.sha256
            self.skills.extend(copy.deepcopy(package.skills))
            self.profiles.extend(package.profiles)
            self.servers.update(copy.deepcopy(package.servers))
            self.server_owners.update({server: name for server in package.servers})

    def active_names(self) -> set[str]:
        if not self.digests:
            return set()
        rows = self.store._state()["plugins"]
        return {
            name
            for name, row in rows.items()
            if row["enabled"] and row["sha256"] == self.digests.get(name)
        }

    def is_active(self, name: str) -> bool:
        return name in self.active_names()

    def filter_servers(self, names) -> set[str]:
        active = self.active_names()
        return {
            name
            for name in names
            if name not in self.server_owners or self.server_owners[name] in active
        }

    def check_skill(self, skill: dict) -> None:
        source = skill["plugin"]
        self.store.check(source["name"], source["sha256"])

    def check_profile(self, profile) -> None:
        name = profile.scope.removeprefix("plugin:")
        self.store.check(name, self.digests[name])

    def check_server(self, server: str) -> None:
        if server in self.server_owners:
            name = self.server_owners[server]
            self.store.check(name, self.digests[name])
