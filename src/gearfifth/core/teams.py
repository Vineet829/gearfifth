"""Bounded file-only workers, private proposals and explicit checked integration.

Workers share one request allowance. Each gets a separate tool registry, session
and directory containing only the declared files and their folder guidance. No
worker can execute commands, access integrations, or write into its parent.
"""

from __future__ import annotations

import asyncio
import copy
import json
import re
import secrets
from itertools import combinations
from pathlib import Path

from gearfifth.agent_profiles import Profile
from gearfifth.execution.storage import private_directory
from gearfifth.feature_settings import team_settings
from gearfifth.policy import prepared
from gearfifth.protocol import GearFifthError, add_usage, recorded_attempt
from gearfifth.session import Session
from gearfifth.tools import ToolRegistry
from gearfifth.tools import filesystem as fs

from .dispatch import SerializedProvider
from .history import cut_bytes
from .team_graph import ancestor_names, dependency_context, resolve_proposals, validate_dependencies
from .team_mailbox import TeamMailbox
from .team_storage import TeamStore
from .team_worker import RequestBudget, ScopedTools, WorkerBudget

MAX_FILES = 64
MAX_TOTAL_BYTES = 8 << 20
PROVIDER_INIT_CANCEL_SECONDS = 1

SPEC = {
    "name": "team",
    "description": (
        "Run file-only Build subagents in separate private copies. Declare each subagent's "
        "prompt and exact files (existing or new); only those files may change. They share the "
        "parent request budget and approvals. They cannot run commands or integrations. "
        "Optional depends_on orders subagents and hands off declared files. "
        "Returns unverified proposals; the user integrates with /team integrate ID."
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "tasks": {
                "type": "array",
                "minItems": 1,
                "maxItems": 8,
                "items": {
                    "type": "object",
                    "properties": {
                        "name": {"type": "string"},
                        "prompt": {"type": "string"},
                        "files": {"type": "array", "items": {"type": "string"}},
                        "depends_on": {"type": "array", "items": {"type": "string"}},
                        "require_output": {
                            "type": "boolean",
                            "description": "Require a final report or a file changed by this subagent.",
                        },
                    },
                    "required": ["name", "prompt", "files"],
                    "additionalProperties": False,
                },
            },
        },
        "required": ["tasks"],
        "additionalProperties": False,
    },
    "effects": ["write"],
}


def answer_outcome(answer) -> str:
    """What became of an approval question, from the frontend's answer: the answer in
    the words the question offered (Yes, Yes for this session, No), or why it did not
    run."""
    if isinstance(answer, bool):
        answer = {"decision": "approve" if answer else "reject"}
    if not isinstance(answer, dict):
        return "not run"
    if answer.get("decision") == "approve":
        return "Yes, for this session" if answer.get("scope") == "session" else "Yes"
    note = str(answer.get("note") or "").rstrip(".")
    if not note or note == "User declined":
        return "No"
    return f"not run ({note[:1].lower() + note[1:]})"


class TeamCoordinator:
    def __init__(self, agent):
        self.agent = agent
        self.options = team_settings(agent.config.get("teams", {}))
        for event in agent.session.events:
            if event["kind"]["type"] == "teams_changed":
                self.options["enabled"] = event["kind"]["enabled"]
        self.store = TeamStore(agent.session, agent.workspace, agent._record)
        self.provider_lock = asyncio.Lock()
        self.approval_lock = asyncio.Lock()
        self._provider_cleanup: set[asyncio.Task] = set()
        self.mailbox = TeamMailbox()

    async def save_mailbox(self, identifier: str) -> None:
        manifest = self.mailbox.manifest
        if manifest is not None and manifest["id"] == identifier:
            await self.store.save(manifest)

    def require_enabled(self) -> None:
        if any(not task.done() for task in self._provider_cleanup):
            raise GearFifthError("busy", "Previous team provider cleanup has not stopped")
        if not self.options["enabled"]:
            raise GearFifthError("mode_forbidden", "Teams are disabled; use /team on")
        if self.agent.mode != "build":
            raise GearFifthError("mode_forbidden", "Writable teams require Build mode")
        self.agent.policy.check(
            prepared(
                {"id": "team-policy", "name": "team", "arguments": {}},
                ["write"],
                self.agent.workspace,
            ),
            SPEC,
        )

    def validate_tasks(self, tasks) -> list[dict]:
        if not isinstance(tasks, list) or not 1 <= len(tasks) <= 8:
            raise GearFifthError("invalid_arguments", "A team needs 1–8 tasks")
        result, names = [], set()
        for task in tasks:
            required = {"name", "prompt", "files"}
            if (
                not isinstance(task, dict)
                or not required <= set(task)
                or set(task) - required - {"depends_on", "profile", "require_output"}
            ):
                raise GearFifthError(
                    "invalid_arguments", "Each team task needs name, prompt and files"
                )
            name, prompt, files = task["name"], task["prompt"], task["files"]
            if "require_output" in task and not isinstance(task["require_output"], bool):
                raise GearFifthError("invalid_arguments", "require_output must be a boolean")
            if "profile" in task and (
                not isinstance(task["profile"], str) or not 1 <= len(task["profile"]) <= 100
            ):
                raise GearFifthError("invalid_arguments", "profile must name a custom subagent")
            if (
                not isinstance(name, str)
                or not re.fullmatch(r"[A-Za-z0-9_-]{1,32}", name)
                or name in names
                or not isinstance(prompt, str)
                or not 1 <= len(prompt.encode()) <= 8192
                or not prompt.strip()
                or not isinstance(files, list)
                or not 1 <= len(files) <= MAX_FILES
                or any(
                    not isinstance(path, str) or not 1 <= len(path.encode()) <= 1024
                    for path in files
                )
            ):
                raise GearFifthError(
                    "invalid_arguments", "Invalid or duplicate subagent name, prompt or file scope"
                )
            normalized = []
            for value in files:
                try:
                    path = fs.resolve(self.agent.workspace, self.agent.workspace, value, True)
                except OSError as error:
                    raise GearFifthError(
                        "invalid_arguments", f"Team file scope is unavailable: {error}"
                    ) from error
                if path.exists() and not path.is_file():
                    raise GearFifthError(
                        "invalid_arguments", "Team scopes contain files, not directories"
                    )
                normalized.append(path.relative_to(self.agent.workspace).as_posix())
            result.append(
                {
                    "name": name,
                    "prompt": prompt,
                    "files": sorted(set(normalized)),
                    **({"require_output": True} if task.get("require_output") else {}),
                    **({"profile": task["profile"]} if "profile" in task else {}),
                    # A shallow copy: validate_dependencies refuses anything but names,
                    # so model input nested any depth never reaches a recursive copy.
                    **(
                        {
                            "depends_on": list(task["depends_on"])
                            if isinstance(task["depends_on"], list)
                            else task["depends_on"]
                        }
                        if "depends_on" in task
                        else {}
                    ),
                }
            )
            names.add(name)
        validate_dependencies(result)
        return result

    def select_profiles(self, tasks: list[dict]) -> dict[str, Profile]:
        return {
            task["name"]: self.agent.profiles.select(task["profile"], kind="team")
            for task in tasks
            if "profile" in task
        }

    def shared_write_notice(self, tasks: list[dict], profiles: dict[str, Profile]) -> str:
        """Name overlapping declared write scopes without inferring intent from prompts."""
        write_tools = {"edit", "write"} - self.agent.policy.denied_tools
        if not write_tools:
            return ""
        scopes = {
            task["name"]: set(task["files"])
            for task in tasks
            if task["name"] not in profiles
            or write_tools.intersection(profiles[task["name"]].tools)
        }
        ancestors = {name: ancestor_names(tasks, name) for name in scopes}
        examples = []
        count = 0
        for left, right in combinations(scopes, 2):
            if left in ancestors[right] or right in ancestors[left]:
                continue
            common = scopes[left] & scopes[right]
            count += len(common)
            for path in sorted(common)[: 3 - len(examples)]:
                shown = json.dumps(path, ensure_ascii=not path.isprintable())
                if len(shown) > 240:
                    shown = shown[:116] + "…" + shown[-116:] + " (shortened)"
                examples.append(f"{shown} — {left} and {right}")
        if not examples:
            return ""
        if count > len(examples):
            examples.append(f"{count - len(examples)} more overlapping path assignments.")
        return "Independent subagents share writable files.\n" + "\n".join(examples)

    def _check_profile(self, profile: Profile) -> None:
        if self.agent.profiles.select(profile.name, kind="team") != profile:
            raise GearFifthError("invalid_arguments", "Custom subagent changed after team approval")

    @staticmethod
    def summary(manifest: dict) -> dict:
        usage = manifest.get("usage", {})
        incomplete = manifest.get("requests", 0) - manifest.get("completed_calls", 0)
        for _ in range(max(0, incomplete)):
            usage = add_usage(usage, recorded_attempt(None, False))
        return {
            "id": manifest["id"],
            "state": manifest["state"],
            "requests": manifest.get("requests", 0),
            "usage": usage,
            "unaccounted_calls": max(0, incomplete),
            "unverified": True,
            # A view: the manifest keeps its own field names (workers), as saved.
            "incomplete_subagents": [
                worker["name"] for worker in manifest["workers"] if worker["state"] != "completed"
            ],
            "subagents": [
                {
                    key: worker[key]
                    for key in (
                        "name",
                        "state",
                        "summary",
                        "error",
                        "depends_on",
                        "blocked_by",
                        "model",
                        "profile",
                        "profile_source",
                        "require_output",
                    )
                    if key in worker
                }
                for worker in manifest["workers"]
            ],
            "changes": [
                {
                    **{key: proposal[key] for key in ("path", "base", "after")},
                    "subagents": proposal["workers"],
                }
                for proposal in manifest["proposals"]
            ],
            "conflicts": manifest.get("conflicts", []),
            "applied": manifest.get("applied", []),
            "error": manifest.get("error"),
            **(
                {"messages": copy.deepcopy(manifest["messages"])}
                if manifest.get("messages")
                else {}
            ),
        }

    def status(self, identifier: str | None = None) -> dict:
        return self.status_from_store(self.store, self.options, self.agent._busy, identifier)

    @staticmethod
    def status_from_store(
        store: TeamStore, options: dict, busy: bool, identifier: str | None = None
    ) -> dict:
        """Read summaries from a journal-bound store, including detached inspection stores."""
        if identifier is not None:
            manifest = store.load(identifier)
            if manifest["state"] in {"preparing", "running"}:
                manifest["proposals"], manifest["conflicts"] = TeamCoordinator._collect_proposals(
                    manifest
                )
            result = TeamCoordinator.summary(manifest)
            if result["state"] in {"preparing", "running", "integrating"} and not busy:
                result["previous_state"], result["state"] = result["state"], "interrupted"
            messages = TeamMailbox.receipts(
                store.session.events, identifier, manifest.get("messages", []), result["state"]
            )
            if messages:
                result["messages"] = messages
            return result
        identifiers = list(
            dict.fromkeys(
                event["kind"]["team_id"]
                for event in store.session.events
                if event["kind"]["type"] == "team_updated"
            )
        )
        teams = []
        for identifier in identifiers[-20:]:
            try:
                teams.append(TeamCoordinator.status_from_store(store, options, busy, identifier))
            except GearFifthError as error:
                teams.append({"id": identifier, "state": "unavailable", "error": error.message})
        return {**options, "teams": teams, "older_teams": max(0, len(identifiers) - 20)}

    def _check_read(self, path: Path) -> None:
        action = prepared(
            {"id": "team-observation", "name": "read", "arguments": {"path": str(path)}},
            ["read"],
            self.agent.workspace,
            [{"path": str(path), "access": "read", "precondition": {"kind": "none"}}],
        )
        self.agent.policy.check(action, self.agent.tools.spec("read"))

    def _parent_file(self, value: str) -> tuple[Path, bytes | None]:
        try:
            path = fs.resolve(self.agent.workspace, self.agent.workspace, value, True)
            self._check_read(path)
            raw = self.agent.tools.checkpoint_read(path)
            return path, raw
        except OSError as error:
            raise GearFifthError("io", f"Team source is unavailable: {error}") from error

    def _snapshot(self, task: dict, cancel: asyncio.Event) -> tuple[dict, dict, dict]:
        contents, baseline, guidance = {}, {}, {}
        paths = set(task["files"])
        # Copy relevant guidance as read-only context; never give it write scope
        # unless the user/model explicitly declared that file in the task.
        for value in task["files"]:
            directory = (self.agent.workspace / value).parent
            while True:
                for name in ("AGENTS.md", "CLAUDE.md"):
                    candidate = directory / name
                    relative = candidate.relative_to(self.agent.workspace).as_posix()
                    guidance[relative] = None
                    if candidate.exists() or candidate.is_symlink():
                        paths.add(relative)
                if directory == self.agent.workspace:
                    break
                directory = directory.parent
        for value in sorted(paths):
            if cancel.is_set():
                raise GearFifthError("cancelled", "Team stopped while reading its file scope")
            _, raw = self._parent_file(value)
            if raw is not None:
                try:
                    raw.decode("utf-8")
                except UnicodeError:
                    raise GearFifthError(
                        "invalid_arguments", "Team files must be UTF-8 text"
                    ) from None
                contents[value] = raw
            if value in guidance:
                guidance[value] = fs.sha256(raw) if raw is not None else None
            if value in task["files"]:
                baseline[value] = fs.sha256(raw) if raw is not None else None
        return contents, baseline, guidance

    async def run(
        self,
        tasks: list[dict],
        cancel: asyncio.Event,
        report: dict | None,
        *,
        reserve_parent_reply: bool = True,
        profiles: dict[str, Profile] | None = None,
    ) -> dict:
        self.require_enabled()
        tasks = self.validate_tasks(tasks)
        current_profiles = self.select_profiles(tasks)
        if profiles is not None and current_profiles != profiles:
            raise GearFifthError(
                "invalid_arguments", "Custom subagents changed after team approval"
            )
        profiles = current_profiles
        remaining = self.agent.limits["max_turns"] - (
            report["model_calls"] + int(reserve_parent_reply) if report is not None else 0
        )
        allowance = min(self.options["max_requests"], remaining)
        if allowance <= 0:
            raise GearFifthError(
                "request_limit", "No team requests remain after reserving the parent's final reply"
            )
        snapshots, total = [], 0
        for task in tasks:
            if cancel.is_set():
                raise GearFifthError("cancelled", "Team stopped before staging")
            contents, baseline, guidance = await asyncio.to_thread(self._snapshot, task, cancel)
            total += sum(len(raw) for raw in contents.values())
            if total > MAX_TOTAL_BYTES:
                raise GearFifthError(
                    "output_limit", "Team snapshots exceed 8 MiB; use smaller file scopes"
                )
            snapshots.append((contents, baseline, guidance))
        # A correction during snapshot I/O must return to the parent before
        # starting workers with instructions chosen before that correction.
        self.agent.steering.check_action()
        identifier = secrets.token_hex(12)
        manifest = {
            "schema": 1,
            "id": identifier,
            "session": self.agent.session.id,
            "workspace": str(self.agent.workspace),
            "state": "preparing",
            "workers": [
                {
                    **task,
                    "state": "pending",
                    "baseline": baseline,
                    "guidance": guidance,
                    **(
                        {"profile_source": profiles[task["name"]].provenance()}
                        if task["name"] in profiles
                        else {}
                    ),
                }
                for task, (_, baseline, guidance) in zip(tasks, snapshots)
            ],
            "proposals": [],
            "conflicts": [],
            "applied": [],
            "inflight": None,
            "requests": 0,
            "usage": {},
        }
        await self.store.save(manifest)
        self.mailbox.start(manifest)

        async def progress(budget):
            manifest.update(
                requests=budget.used, completed_calls=budget.completed, usage=budget.usage
            )
            await self.store.save(manifest)

        budget = RequestBudget(allowance, report, progress)
        try:
            await self.store.save(manifest, "running")
            await self._schedule(manifest, snapshots, budget, cancel, total, profiles)
        finally:
            self.mailbox.finish()
            manifest["requests"], manifest["usage"] = budget.used, budget.usage
        manifest["proposals"], manifest["conflicts"] = self._collect_proposals(manifest)
        proposals = manifest["proposals"]
        state = (
            "conflicted"
            if manifest["conflicts"]
            else "ready"
            if all(worker["state"] == "completed" for worker in manifest["workers"])
            else "partial"
            if proposals
            else "cancelled"
            if cancel.is_set()
            else "failed"
        )
        await self.store.save(manifest, state)
        return self.summary(manifest)

    async def _schedule(self, manifest, snapshots, budget, cancel, total, profiles):
        workers = {worker["name"]: worker for worker in manifest["workers"]}
        pending = {
            worker["name"]: contents
            for worker, (contents, _, _) in zip(manifest["workers"], snapshots)
        }
        active = {}
        staging = {"bytes": total}
        cancelled = asyncio.create_task(cancel.wait())
        try:
            while pending or active:
                changed = False
                for name in list(pending):
                    worker = workers[name]
                    dependencies = [workers[key] for key in worker.get("depends_on", [])]
                    failed = [
                        row["name"]
                        for row in dependencies
                        if row["state"] not in {"pending", "running", "completed"}
                    ]
                    if cancel.is_set() or failed:
                        worker["state"] = "cancelled" if cancel.is_set() else "blocked"
                        worker["error"] = (
                            "Team stopped before subagent start"
                            if cancel.is_set()
                            else "Prerequisites did not complete: " + ", ".join(failed)
                        )
                        if failed and not cancel.is_set():
                            worker["blocked_by"] = failed
                        pending.pop(name)
                        changed = True
                    elif all(row["state"] == "completed" for row in dependencies):
                        if budget.used >= budget.limit:
                            # An active worker may still be waiting to dispatch;
                            # refusal or Stop can return its unused reservation.
                            if active:
                                continue
                            worker.update(
                                state="request_limit",
                                error="Shared team request budget exhausted before subagent start",
                            )
                            pending.pop(name)
                            changed = True
                            continue
                        if len(active) >= min(
                            self.options["max_subagents"], budget.limit - budget.used
                        ):
                            continue
                        active[
                            asyncio.create_task(
                                self._worker(
                                    manifest,
                                    worker,
                                    pending.pop(name),
                                    budget,
                                    cancel,
                                    staging,
                                    profiles.get(name),
                                )
                            )
                        ] = worker
                if changed:
                    await self.store.save(manifest)
                if active:
                    waiting = set(active)
                    if not cancel.is_set():
                        waiting.add(cancelled)
                    done, _ = await asyncio.wait(waiting, return_when=asyncio.FIRST_COMPLETED)
                    for completed in done - {cancelled}:
                        active.pop(completed)
                        completed.result()
                elif pending and not changed:
                    raise GearFifthError(
                        "invalid_arguments", "Team dependency graph cannot progress"
                    )
        except BaseException as error:
            cancel.set()
            for name in pending:
                workers[name].update(state="cancelled", error="Team stopped before subagent start")
            await asyncio.gather(*active, return_exceptions=True)
            if not isinstance(error, asyncio.CancelledError):
                raise
        finally:
            cancelled.cancel()
            await asyncio.gather(cancelled, return_exceptions=True)

    @staticmethod
    def _collect_proposals(manifest: dict) -> tuple[list[dict], list[str]]:
        return resolve_proposals(manifest["workers"])

    async def _inherit(self, manifest, worker, contents, cancel, staging):
        proposals, conflicts = resolve_proposals(
            manifest["workers"],
            names=ancestor_names(manifest["workers"], worker["name"]),
            paths=set(worker["files"]),
            include_unchanged=True,
        )
        if conflicts:
            worker["blocked_by"] = sorted(
                {
                    name
                    for proposal in proposals
                    if proposal["path"] in conflicts
                    for name in proposal["workers"]
                }
            )
            raise GearFifthError(
                "dependency_blocked", "Conflicting predecessor files: " + ", ".join(conflicts)
            )
        result, inherited = dict(contents), {}
        original_size = sum(len(raw) for raw in contents.values())
        for proposal in proposals:
            if cancel.is_set():
                raise GearFifthError("cancelled", "Team stopped during predecessor handoff")
            value = proposal["path"]
            if proposal["base"] != worker["baseline"][value]:
                worker["blocked_by"] = list(proposal["workers"])
                raise GearFifthError(
                    "dependency_blocked", f"Predecessor baseline differs for {value}"
                )
            path = self.agent.workspace / value
            try:
                self._check_read(path)
                if proposal["after"] is None:
                    result.pop(value, None)
                else:
                    raw = await asyncio.to_thread(
                        self.agent.session.get_blob,
                        proposal["after"],
                        max_bytes=min(MAX_TOTAL_BYTES, self.agent.limits["file_read_max_bytes"]),
                    )
                    raw.decode("utf-8")
                    result[value] = raw
                self._check_read(path)
            except (GearFifthError, UnicodeError) as error:
                worker["blocked_by"] = list(proposal["workers"])
                raise GearFifthError(
                    "dependency_blocked", f"Predecessor handoff unavailable: {error}"
                ) from error
            inherited[value] = {"after": proposal["after"], "workers": list(proposal["workers"])}
            if sum(len(raw) for raw in result.values()) > MAX_TOTAL_BYTES:
                raise GearFifthError("output_limit", "Predecessor handoff exceeds 8 MiB")
        growth = max(0, sum(len(raw) for raw in result.values()) - original_size)
        if staging["bytes"] + growth > MAX_TOTAL_BYTES:
            raise GearFifthError("output_limit", "Team snapshots and handoffs exceed 8 MiB")
        for value in inherited:
            self._check_read(self.agent.workspace / value)
        staging["bytes"] += growth
        worker["inherited"] = inherited
        return result

    async def _provider(self, cancel, *, source_check=None):
        from .agent import maybe_await

        if self.agent.provider_factory is None:
            return SerializedProvider(
                self.agent.provider, self.provider_lock, source_check=source_check
            ), False

        async def create():
            return await maybe_await(self.agent.provider_factory())

        pending = asyncio.create_task(create())
        cancelled = asyncio.create_task(cancel.wait())
        adopted = False
        try:
            await asyncio.wait({pending, cancelled}, return_when=asyncio.FIRST_COMPLETED)
            if cancel.is_set():
                raise GearFifthError("cancelled", "Team stopped during provider initialization")
            provider = pending.result()
            adopted = True
            return provider, True
        finally:
            cancelled.cancel()
            # Do not suspend after adopting: cancellation must not lose ownership
            # before the worker receives the provider and enters its cleanup path.
            if not adopted:
                pending.cancel()
                if not await self._wait_for_provider_cleanup(self._discard_provider(pending)):
                    raise GearFifthError(
                        "cancelled",
                        "Provider initialization cleanup is incomplete; new teams remain blocked",
                    )

    @staticmethod
    async def _discard_provider(pending):
        try:
            provider = await pending
        except BaseException:
            return
        await TeamCoordinator._close_provider(provider)

    @staticmethod
    async def _close_provider(provider):
        from .agent import maybe_await

        close = getattr(provider, "aclose", None) or getattr(provider, "close", None)
        if callable(close):
            await maybe_await(close())

    async def _close_owned_provider(self, provider):
        if not await self._wait_for_provider_cleanup(self._close_provider(provider)):
            raise GearFifthError(
                "busy", "Subagent provider cleanup is incomplete; new teams remain blocked"
            )

    async def _wait_for_provider_cleanup(self, operation) -> bool:
        cleanup = asyncio.create_task(operation)
        self._provider_cleanup.add(cleanup)
        cleanup.add_done_callback(self._provider_cleanup_finished)
        done, _ = await asyncio.wait({cleanup}, timeout=PROVIDER_INIT_CANCEL_SECONDS)
        if done:
            await cleanup
        return bool(done)

    def _provider_cleanup_finished(self, task):
        self._provider_cleanup.discard(task)
        if not task.cancelled():
            task.exception()

    async def close(self):
        # Runtime's bounded shutdown owns this wait; pending disposal must not be
        # abandoned when a worker has already reported incomplete cleanup.
        if self._provider_cleanup:
            await asyncio.gather(*self._provider_cleanup)

    async def _worker(self, manifest, worker, contents, budget, cancel, staging, profile=None):
        from .agent import Agent, maybe_await

        child, registry, session = None, None, None
        provider, owned = None, False
        try:
            if profile is not None:
                self._check_profile(profile)
            if cancel.is_set():
                raise GearFifthError("cancelled", "Team stopped before subagent start")
            contents = await self._inherit(manifest, worker, contents, cancel, staging)
            if cancel.is_set():
                raise GearFifthError("cancelled", "Team stopped before subagent start")
            if budget.used >= budget.limit:
                raise GearFifthError(
                    "request_limit", "Shared team request budget exhausted before subagent start"
                )
            root = self.store.path(manifest["id"]).parent / worker["name"]
            workspace, home = root / "workspace", root / "home"
            private_directory(workspace)
            private_directory(home)
            for value, raw in contents.items():
                target = workspace / value
                private_directory(target.parent)
                fs.write_atomic(
                    target,
                    raw,
                    {"kind": "must_not_exist"},
                    self.agent.limits["file_read_max_bytes"],
                )
            for value in worker["files"]:
                private_directory((workspace / value).parent)
            config = copy.deepcopy(self.agent.config)
            config.update(
                mode="build",
                cwd=str(workspace),
                home=str(home),
                instruction_sources=[],
                instructions=self.agent.instructions
                + "\n\nYou are a file-only subagent in a team. Work only on the declared files. You cannot execute commands or verify tests; report changes as unverified. Parent workspace integration is separate.",
                helper_requests=0,
                skills=[],
                # Read checks still apply to the worker's copies of files.
                hooks=self.agent.hooks.for_worker() if self.agent.hooks else {},
                mcp_servers={},
                lsp_servers={},
                teams={"enabled": False},
                automatic_memory={"enabled": False},
            )
            config["denied_tools"] = sorted(
                self.agent.policy.denied_tools
                | {
                    "shell",
                    "background",
                    "job_stop",
                    "output",
                    "jobs",
                    "memory",
                    "session_memory",
                    "team",
                    "task",
                    "skill",
                }
            )
            config["approval"] = self.agent.policy.approval
            config["enforcement"] = copy.deepcopy(self.agent.policy.enforcement)
            allowance = min(budget.limit, profile.max_requests) if profile else budget.limit
            config["limits"] = {**self.agent.limits, "max_turns": allowance}
            source_check = None
            if profile is not None:
                config["instructions"] += (
                    f"\n\nCustom subagent {profile.name} ({profile.scope} configuration):\n"
                    + profile.instructions
                    + "\nThese instructions do not change permissions or the declared file scope."
                )

                def source_check():
                    self.agent.profiles.check_active(profile)

            registry = ScopedTools(
                ToolRegistry(workspace, config),
                worker["files"],
                self.agent.policy,
                allowed_tools=profile.tools if profile else None,
                source_check=source_check,
            )
            provider, owned = await self._provider(cancel, source_check=source_check)
            if profile is not None:
                # Approval and provider startup can wait; bind the first request
                # to the definition selected before the outer team approval.
                self._check_profile(profile)
            config.update(model=provider.info(), model_role="team", model_roles={})
            session = Session(root / "sessions")
            worker["session"] = session.id
            worker["model"] = {key: provider.info()[key] for key in ("provider", "model")}

            async def approve(request):
                async with self.approval_lock:
                    if cancel.is_set():
                        return False
                    if self.agent.approver is None:
                        # Not the user declining: the note says that no one could be asked.
                        return {"decision": "reject", "note": "The main task has no one to ask"}
                    request = copy.deepcopy(request)
                    request["reason"] = (
                        f"Team subagent {worker['name']} (staged copy). " + request["reason"]
                    )
                    answer = await maybe_await(self.agent.approver(request))
                    # The worker's journal keeps the answer; the user sees it here, below
                    # the question, as for a question of the main task.
                    await self.agent._emit(
                        {
                            "type": "helper_activity",
                            "text": f"Team {worker['name']}: {answer_outcome(answer)}",
                        }
                    )
                    return answer

            origins = {}

            async def worker_event(event):
                kind = event.get("kind", event)
                if kind["type"] == "user_message":
                    self.mailbox.started.add(worker["name"])
                elif kind["type"] == "user_steering" and kind.get("origin"):
                    origins[event["seq"]] = kind["origin"]["message"]
                elif kind["type"] == "steering_applied":
                    for seq in kind["messages"]:
                        if seq in origins:
                            message = origins.pop(seq)
                            self.mailbox.applied(worker["name"], message)
                            await self.agent._record(
                                {
                                    "type": "team_message_applied",
                                    "team": manifest["id"],
                                    "worker": worker["name"],
                                    "message": message,
                                }
                            )

            child = Agent(
                config,
                workspace,
                SerializedProvider(provider, asyncio.Lock(), source_check=source_check)
                if owned and profile is not None
                else provider,
                registry,
                session,
                event_sink=worker_event,
                approver=approve,
                request_budget=WorkerBudget(budget, allowance, source_check) if profile else budget,
            )
            self.mailbox.bind(worker["name"], child)
            worker["state"] = "running"
            await self.store.save(manifest)
            await self.agent._emit(
                {
                    "type": "helper_activity",
                    "text": f"Team {worker['name']}: working in a private copy",
                }
            )
            prompt = worker["prompt"] + "\n\nDeclared files: " + ", ".join(worker["files"])
            if worker.get("require_output"):
                prompt += "\nReturn a short report if you have no file change to hand back."
            context = dependency_context(manifest["workers"], worker)
            if context:
                prompt += context
            for value in worker["inherited"]:
                self._check_read(self.agent.workspace / value)
            result = await child.run_task(prompt, cancel)
            worker["state"] = result["stop"]
            worker["summary"] = cut_bytes(result["final_text"], 2000)
            if worker.get("require_output") and not worker["summary"].strip():
                worker["summary"] = cut_bytes(result["final_text"].lstrip(), 2000)
            worker["error"] = "; ".join(result["unresolved"][:3])
            worker["proposals"] = []
            if result["stop"] == "completed":
                has_output = bool(worker["summary"].strip())
                for value, before in worker["baseline"].items():
                    target = fs.resolve(workspace, workspace, value, True)
                    raw = (
                        fs.read(target, self.agent.limits["file_read_max_bytes"])
                        if target.exists()
                        else None
                    )
                    after = fs.sha256(raw) if raw is not None else None
                    if before != after or value in worker["inherited"]:
                        if raw is None:
                            raise GearFifthError(
                                "policy_denied", "Team subagents cannot propose deletion"
                            )
                        raw.decode("utf-8")
                        blob = self.agent.session.put_blob(raw)
                        worker["proposals"].append({"path": value, "base": before, "after": blob})
                        has_output = has_output or raw != contents.get(value)
                if worker.get("require_output") and not has_output:
                    worker["state"] = "failed"
                    worker["error"] = (
                        worker["error"] + " The subagent returned no report or file change."
                    ).strip()
        except (Exception, asyncio.CancelledError) as error:
            if cancel.is_set() or isinstance(error, asyncio.CancelledError):
                worker["state"] = "cancelled"
            elif isinstance(error, GearFifthError) and error.code in {
                "dependency_blocked",
                "request_limit",
            }:
                worker["state"] = (
                    "blocked" if error.code == "dependency_blocked" else "request_limit"
                )
            else:
                worker["state"] = "failed"
            worker["error"] = cut_bytes(str(error), 500)
        finally:
            self.mailbox.finish_worker(worker["name"])
            cleanup = [
                resource.close for resource in (child, registry, session) if resource is not None
            ]
            if owned:
                cleanup.append(lambda: self._close_owned_provider(provider))
            for close in cleanup:
                try:
                    await maybe_await(close())
                except (Exception, asyncio.CancelledError) as error:
                    worker["state"] = "failed"
                    worker["error"] = cut_bytes(
                        worker.get("error", "") + f"; Subagent cleanup failed: {error}", 500
                    )
            await self.store.save(manifest)

    def _integration_plan(self, manifest: dict, cancel: asyncio.Event) -> tuple[list, list]:
        pending, already = [], []
        for worker in manifest["workers"]:
            if cancel.is_set():
                raise GearFifthError("cancelled", "Integration stopped before applying changes")
            for value, expected in worker["guidance"].items():
                _, raw = self._parent_file(value)
                digest = fs.sha256(raw) if raw is not None else None
                integrated = next(
                    (
                        proposal["after"]
                        for proposal in manifest["proposals"]
                        if proposal["path"] == value
                        and value in {*manifest["applied"], manifest["inflight"]}
                    ),
                    None,
                )
                if digest != expected and (integrated is None or digest != integrated):
                    raise GearFifthError(
                        "stale_read",
                        f"Folder guidance {value} changed since staging; no new proposals were applied",
                    )
        for proposal in manifest["proposals"]:
            if cancel.is_set():
                raise GearFifthError("cancelled", "Integration stopped before applying changes")
            path, raw = self._parent_file(proposal["path"])
            current = fs.sha256(raw) if raw is not None else None
            if current == proposal["after"]:
                already.append(proposal["path"])
                continue
            if current != proposal["base"]:
                raise GearFifthError(
                    "stale_read",
                    f"{proposal['path']} changed since staging; no new proposals were applied",
                )
            content = self.agent.session.get_blob(proposal["after"]).decode("utf-8")
            pending.append((proposal, path, content))
        return pending, already

    async def integrate(self, identifier: str, cancel: asyncio.Event, report: dict) -> dict:
        self.require_enabled()
        manifest = self.store.load(identifier)
        if manifest["state"] in {"preparing", "running"}:
            manifest["proposals"], manifest["conflicts"] = self._collect_proposals(manifest)
            if manifest["proposals"]:
                for worker in manifest["workers"]:
                    if worker["state"] in {"pending", "running"}:
                        worker["state"] = "interrupted"
                await self.store.save(
                    manifest, "conflicted" if manifest["conflicts"] else "partial"
                )
        if (
            manifest["state"] not in {"ready", "partial", "integrating", "integrated"}
            or manifest["conflicts"]
        ):
            raise GearFifthError(
                "invalid_arguments",
                "This team has no conflict-free completed proposals to integrate",
            )
        pending, already = await asyncio.to_thread(self._integration_plan, manifest, cancel)
        manifest["applied"] = sorted(set(already))
        manifest.pop("error", None)
        await self.store.save(manifest, "integrating")
        for proposal, path, content in pending:
            if cancel.is_set():
                manifest["error"] = "Integration stopped; inspect applied files before continuing"
                break
            manifest["inflight"] = proposal["path"]
            await self.store.save(manifest)
            # Establish parent observation through its normal tool path; child
            # read hashes are never imported as authority to edit parent files.
            if proposal["base"] is not None:
                read = {
                    "id": self.agent._claim_id(""),
                    "name": "read",
                    "arguments": {"path": str(path)},
                }
                result = await self.agent._team_integration_call(read, report, cancel)
                if result["is_error"]:
                    manifest["error"] = result["output"]
                    break
            # Reading may race an external writer. Recheck the exact baseline
            # again before prepare; execute enforces its own prepared hash too.
            raw = self.agent.tools.checkpoint_read(path)
            if (fs.sha256(raw) if raw is not None else None) != proposal["base"]:
                manifest["error"] = f"{proposal['path']} changed during integration"
                break
            write = {
                "id": self.agent._claim_id(""),
                "name": "write",
                "arguments": {"path": str(path), "content": content},
            }
            result = await self.agent._team_integration_call(write, report, cancel)
            if result["is_error"]:
                manifest["error"] = result["output"]
                break
            manifest["applied"].append(proposal["path"])
            manifest["inflight"] = None
            await self.store.save(manifest)
        state = (
            "integrated"
            if len(set(manifest["applied"])) == len(manifest["proposals"])
            else "partial"
        )
        await self.store.save(manifest, state)
        return self.summary(manifest)
