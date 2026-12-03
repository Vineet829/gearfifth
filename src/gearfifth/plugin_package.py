"""Validate declarative plugin bundles without importing code or opening services."""

from __future__ import annotations

import hashlib
import json
import os
import re
from dataclasses import dataclass, replace
from pathlib import Path

from .agent_profiles import Profile, parse_profile
from .instructions import open_regular_file
from .mcp import check_own_command, validate_servers
from .protocol import GearFifthError
from .skills import parse_skill

MANIFEST = "gearfifth-plugin.json"
# Snapshots installed by builds made before the app was renamed hold their manifest
# under this name. Their digest covers it, so it is read as stored; new installs
# use MANIFEST.
LEGACY_MANIFEST = "gear5-plugin.json"
MAX_BYTES = 1024 * 1024
MAX_SNAPSHOT_BYTES = 2 * MAX_BYTES
NAME = re.compile(r"[a-z][a-z0-9-]{0,23}\Z")
VERSION = re.compile(r"(0|[1-9][0-9]{0,5})\.(0|[1-9][0-9]{0,5})\.(0|[1-9][0-9]{0,5})\Z")
DIGEST = re.compile(r"[0-9a-f]{64}\Z")


def invalid(message: str) -> GearFifthError:
    return GearFifthError("invalid_arguments", message)


def encode(value) -> bytes:
    return json.dumps(
        value, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False
    ).encode()


def digest(files: dict[str, str]) -> str:
    return hashlib.sha256(encode(files)).hexdigest()


def _object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise invalid("Duplicate plugin manifest key")
        result[key] = value
    return result


def manifest(text: str) -> dict:
    try:
        data = json.loads(text, object_pairs_hook=_object)
    except (ValueError, RecursionError):
        raise invalid("Plugin manifest must be valid JSON") from None
    allowed = {
        "schema",
        "name",
        "version",
        "description",
        "capabilities",
        "skills",
        "agents",
        "mcp_servers",
    }
    if (
        not isinstance(data, dict)
        or set(data) - allowed
        or type(data.get("schema")) is not int
        or data["schema"] != 1
    ):
        raise invalid(
            "Plugin requires schema 1 and supported declarative fields; executable Python, hooks and installers are not supported"
        )
    if not isinstance(data.get("name"), str) or not NAME.fullmatch(data["name"]):
        raise invalid(
            "Plugin name must use 1–24 lowercase letters, digits or hyphens, starting with a letter"
        )
    if not isinstance(data.get("version"), str) or not VERSION.fullmatch(data["version"]):
        raise invalid("Plugin version must be a numeric major.minor.patch release")
    description = data.get("description")
    if (
        not isinstance(description, str)
        or not description.strip()
        or len(description.encode()) > 500
        or any(ord(c) < 32 for c in description)
    ):
        raise invalid("Plugin description must be 1–500 UTF-8 bytes without control characters")
    for key, pattern in (
        ("skills", r"skills/[a-z][a-z0-9-]{0,47}/SKILL\.md"),
        ("agents", r"agents/[a-z][a-z0-9-]{0,47}\.toml"),
    ):
        paths = data.setdefault(key, [])
        if (
            not isinstance(paths, list)
            or len(paths) > 8
            or any(not isinstance(path, str) or not re.fullmatch(pattern, path) for path in paths)
            or len(set(paths)) != len(paths)
        ):
            raise invalid(
                f"Plugin {key} needs up to eight unique relative paths in its {key}/ directory"
            )
    servers = data.setdefault("mcp_servers", {})
    if (
        not isinstance(servers, dict)
        or len(servers) > 8
        or any(not NAME.fullmatch(name) for name in servers)
    ):
        raise invalid("Plugin MCP servers need up to eight valid component names")
    validate_servers(servers)
    for name, server in servers.items():
        check_own_command(name, server, "Plugin MCP server")
    capabilities = data.get("capabilities")
    expected = {key for key in ("skills", "agents") if data[key]}
    if servers:
        expected.add("mcp")
    if (
        not isinstance(capabilities, list)
        or any(not isinstance(value, str) for value in capabilities)
        or len(set(capabilities)) != len(capabilities)
        or set(capabilities) != expected
        or not expected
    ):
        raise invalid(
            "Plugin capabilities must exactly declare its nonempty skills, agents and/or mcp components"
        )
    data["capabilities"] = sorted(expected)
    return data


@dataclass(frozen=True)
class Package:
    manifest: dict
    files: dict[str, str]
    sha256: str
    skills: tuple[dict, ...]
    profiles: tuple[Profile, ...]
    servers: dict[str, dict]

    @property
    def name(self) -> str:
        return self.manifest["name"]

    @property
    def version(self) -> str:
        return self.manifest["version"]

    def review(self) -> dict:
        return {
            "name": self.name,
            "version": self.version,
            "sha256": self.sha256,
            "description": self.manifest["description"],
            "capabilities": self.manifest["capabilities"],
            "skills": [
                {"name": skill["name"], "description": skill["description"]}
                for skill in self.skills
            ],
            "agents": [profile.metadata() for profile in self.profiles],
            "mcp_servers": self.servers,
            "files": [
                {
                    "path": path,
                    "bytes": len(text.encode()),
                    "sha256": hashlib.sha256(text.encode()).hexdigest(),
                }
                for path, text in sorted(self.files.items())
            ],
            "notice": "Local declarative bundle. Skills provide instructions; agents are custom subagents, read-only or in a team with scoped, staged changes. MCP commands or services require ordinary external-action approval. No installer or Python import runs during review, installation or activation.",
        }


def parse_package(files: dict[str, str]) -> Package:
    if (
        not isinstance(files, dict)
        or not 1 <= len(files) <= 17
        or any(
            not isinstance(path, str) or not isinstance(text, str) or "\0" in text
            for path, text in files.items()
        )
    ):
        raise invalid("Invalid plugin snapshot files")
    if (
        sum(len(text.encode()) for text in files.values()) > MAX_BYTES
        or len(encode({"schema": 1, "files": files})) > MAX_SNAPSHOT_BYTES
    ):
        raise invalid("Plugin bundle exceeds its size limit")
    manifest_path = MANIFEST if MANIFEST in files else LEGACY_MANIFEST
    if manifest_path not in files or len(files[manifest_path].encode()) > 64 * 1024:
        raise invalid("Plugin requires gearfifth-plugin.json of at most 64 KiB")
    data = manifest(files[manifest_path])
    if set(files) != {manifest_path, *data["skills"], *data["agents"]}:
        raise invalid("Plugin snapshot must contain exactly its declared instruction files")
    sha, name = digest(files), data["name"]
    source = f"plugin:{name}@{data['version']}:{sha}"
    skills, profiles = [], []
    for path in data["skills"]:
        if len(files[path].encode()) > 64 * 1024:
            raise invalid("Plugin skill exceeds 64 KiB")
        skill = parse_skill(files[path], Path(path))
        if skill["name"] != Path(path).parent.name:
            raise invalid("Plugin skill name must match its directory name")
        skill.update(
            name=f"{name}:{skill['name']}",
            path=f"{source}/{path}",
            plugin={"name": name, "sha256": sha},
        )
        skills.append(skill)
    for path in data["agents"]:
        profile = parse_profile(files[path].encode(), Path(path), f"plugin:{name}")
        profiles.append(replace(profile, name=f"{name}:{profile.name}", path=f"{source}/{path}"))
    servers = {f"plugin_{name}__{key}": value for key, value in data["mcp_servers"].items()}
    return Package(data, files, sha, tuple(skills), tuple(profiles), servers)


def read_package(source: Path) -> Package:
    try:
        source = Path(source).expanduser().resolve(strict=True)
    except OSError as error:
        raise GearFifthError("io", "Plugin source directory is unavailable") from error
    if not source.is_dir():
        raise invalid("Plugin source must be a local directory")

    def read(path: str, maximum: int) -> str:
        with open_regular_file(source / path) as stream:
            if os.fstat(stream.fileno()).st_nlink != 1:
                raise invalid(f"{source / path} is hard-linked; plugin files cannot be hard-linked")
            raw = stream.read(maximum + 1)
        if len(raw) > maximum:
            raise invalid(f"{source / path} is over the {maximum // 1024} KiB limit for it")
        try:
            return raw.decode("utf-8")
        except UnicodeError:
            raise invalid(
                f"{source / path} is not UTF-8 text, which plugin files must be"
            ) from None

    if not (source / MANIFEST).exists() and not (source / MANIFEST).is_symlink():
        raise invalid(f"{source} has no {MANIFEST}, so it is not a plugin folder")
    files = {MANIFEST: read(MANIFEST, 64 * 1024)}
    data = manifest(files[MANIFEST])
    for path in data["skills"]:
        files[path] = read(path, 64 * 1024)
    for path in data["agents"]:
        files[path] = read(path, 16 * 1024)
    return parse_package(files)
