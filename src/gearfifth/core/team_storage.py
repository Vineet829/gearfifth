"""Private, journal-bound team state with recovery across interrupted commits."""

from __future__ import annotations

import asyncio
import json
import re
from pathlib import Path

from gearfifth.execution.storage import load_json, private_directory, save_json
from gearfifth.protocol import TEAM_STATES, GearFifthError
from gearfifth.tools import filesystem as fs

MAX_MANIFEST_BYTES = 2 << 20


class TeamStore:
    def __init__(self, session, workspace: Path, record):
        self.session, self.workspace, self.record = session, workspace, record
        self.root = session.directory / "teams" / session.id
        self.update_lock = asyncio.Lock()

    def path(self, identifier: str) -> Path:
        if not isinstance(identifier, str) or not re.fullmatch(r"[0-9a-f]{24}", identifier):
            raise GearFifthError("invalid_arguments", "Invalid team ID")
        return self.root / identifier / "manifest.json"

    @staticmethod
    def _digest(manifest: dict) -> str:
        return fs.sha256(
            json.dumps(manifest, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()
        )

    async def save(self, manifest: dict, state: str | None = None) -> None:
        async with self.update_lock:
            path = self.path(manifest["id"])
            if any(event["kind"].get("team_id") == manifest["id"] for event in self.session.events):
                # Keep the last journal-committed version until the replacement
                # has a durable event. A crash between rename and append can then
                # recover the old version and inspect any recorded write intent.
                save_json(path.with_name("previous.json"), self.load(manifest["id"]))
            if state:
                manifest["state"] = state
            if len(json.dumps(manifest, ensure_ascii=False).encode()) > MAX_MANIFEST_BYTES:
                raise GearFifthError("output_limit", "Team manifest exceeds its storage limit")
            save_json(path, manifest)
            await self.record(
                {
                    "type": "team_updated",
                    "team_id": manifest["id"],
                    "state": manifest["state"],
                    "manifest": manifest["id"],
                    "sha256": self._digest(manifest),
                }
            )

    def load(self, identifier: str) -> dict:
        # Forks deliberately cannot reach a parent's private team directory.
        if not any(event["kind"].get("team_id") == identifier for event in self.session.events):
            raise GearFifthError("invalid_arguments", "This session has no such team")
        path = self.path(identifier)
        if not private_directory(path.parent, create=False):
            raise GearFifthError(
                "invalid_arguments", "Team state is unavailable in this session; do not replay it"
            )
        committed = next(
            event["kind"]
            for event in reversed(self.session.events)
            if event["kind"].get("team_id") == identifier
        )
        data = None
        for candidate in (path, path.with_name("previous.json")):
            if candidate.exists() or candidate.is_symlink():
                try:
                    value = load_json(candidate, MAX_MANIFEST_BYTES)
                    # A damaged copy, nested too deeply among others, is one that does
                    # not match: the other copy or the plain error below follows.
                    matches = self._digest(value) == committed["sha256"]
                except (GearFifthError, OSError, RecursionError):
                    continue
                if matches:
                    data = value
                    break
        if data is None:
            raise GearFifthError("session_io", "Team manifest does not match its durable record")
        if (
            data.get("schema") != 1
            or data.get("id") != identifier
            or data.get("session") != self.session.id
            or data.get("workspace") != str(self.workspace)
            or data.get("state") not in TEAM_STATES
            or not isinstance(data.get("workers"), list)
            or not isinstance(data.get("proposals"), list)
        ):
            raise GearFifthError("session_io", "Team manifest scope or version is invalid")
        return data
