"""Shared request accounting and capability boundaries for isolated workers."""

from __future__ import annotations

import asyncio
from pathlib import Path

from gearfifth.agent_profiles import FILE_TOOLS
from gearfifth.policy import prepared
from gearfifth.protocol import GearFifthError, add_usage

from .dispatch import GuardedStream as GuardedStream
from .dispatch import RequestNotStarted as RequestNotStarted
from .dispatch import SerializedProvider as SerializedProvider


class RequestBudget:
    """Reserve logical provider calls before starting, charge all native attempts."""

    def __init__(self, limit: int, parent_report: dict | None = None, on_progress=None):
        self.limit, self.used, self.completed, self.usage = limit, 0, 0, {}
        self.on_progress = on_progress
        self.parent_report = parent_report
        self.lock = asyncio.Lock()

    async def reserve(self) -> bool:
        async with self.lock:
            if self.used >= self.limit:
                return False
            self.used += 1
            if self.parent_report is not None:
                self.parent_report["model_calls"] += 1
            if self.on_progress is not None:
                await self.on_progress(self)
            return True

    def finish(self, usage: dict):
        self.completed += 1
        self.usage = add_usage(self.usage, usage)
        if self.parent_report is not None:
            self.parent_report["usage"] = add_usage(self.parent_report["usage"], usage)
        return self.on_progress(self) if self.on_progress is not None else None

    async def release(self) -> None:
        """Return a reservation only when dispatch is known not to have begun."""
        async with self.lock:
            assert self.used > self.completed, "Only outstanding reservations can be released"
            self.used -= 1
            if self.parent_report is not None:
                self.parent_report["model_calls"] -= 1
            if self.on_progress is not None:
                await self.on_progress(self)


class WorkerBudget:
    """A specialist's ceiling narrows the shared budget, including compaction calls."""

    def __init__(self, shared: RequestBudget, limit: int, check):
        self.shared, self.limit, self.check = shared, limit, check
        self.used = 0

    async def reserve(self) -> bool:
        self.check()
        if self.used >= self.limit or not await self.shared.reserve():
            return False
        self.used += 1
        return True

    def finish(self, usage: dict):
        return self.shared.finish(usage)

    async def release(self) -> None:
        assert self.used > 0, "Worker reservation must exist before release"
        self.used -= 1
        await self.shared.release()


class ScopedTools:
    """Restrict mutations to declared paths, including revalidation at execution."""

    def __init__(
        self,
        registry,
        files: list[str],
        parent_policy=None,
        *,
        allowed_tools=None,
        source_check=None,
    ):
        self.registry = registry
        self.parent_policy = parent_policy
        self.files = set(files)
        self.allowed_tools = (
            FILE_TOOLS if allowed_tools is None else FILE_TOOLS & set(allowed_tools)
        )
        self.source_check = source_check
        registry.allowed_tools = self.allowed_tools
        registry.integrations = {}

    def __getattr__(self, name):
        return getattr(self.registry, name)

    def _check(self, action):
        if self.source_check is not None:
            self.source_check()
        if action["call"]["name"] not in self.allowed_tools:
            raise GearFifthError("mode_forbidden", "This subagent cannot use that file tool")
        if any(effect not in {"read", "write"} for effect in action["effects"]):
            raise GearFifthError("mode_forbidden", "Team subagents cannot execute external effects")
        for target in action.get("targets", []):
            relative = Path(target["path"]).relative_to(self.registry.workspace).as_posix()
            if target["access"] != "read" and relative not in self.files:
                raise GearFifthError(
                    "policy_denied", "This file is outside the subagent's declared scope"
                )
        if self.parent_policy is not None:
            root = self.parent_policy.workspace
            targets = [
                {
                    **target,
                    "path": str(root / Path(target["path"]).relative_to(self.registry.workspace)),
                }
                for target in action.get("targets", [])
            ]
            mapped = prepared(action["call"], action["effects"], root, targets)
            self.parent_policy.check(mapped, self.registry.spec(action["call"]["name"]))

    async def prepare(self, call, context):
        action = await self.registry.prepare(call, context)
        self._check(action)
        return action

    async def execute(self, action, context):
        self._check(action)
        return await self.registry.execute(action, context)
