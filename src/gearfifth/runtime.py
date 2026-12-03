"""Shared application construction and lifetime for terminal, editor and desktop.

Frontends own presentation and user input. This factory owns exactly the same
provider, trusted extensions, policy, execution, durable session and Agent.
"""

from __future__ import annotations

import asyncio
import copy
import inspect
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from .agent_profiles import MAX_PROFILES, ProfileCatalogue
from .config import check_names_at_open
from .core import Agent, check_settings
from .credentials import hide_saved_keys, take_notices
from .execution import passed_variables
from .execution.storage import make_private
from .instructions import load_instructions
from .mcp import McpTool
from .mcp_auth import hide_sign_ins
from .mcp_sources import SessionServers
from .model_roles import RoleProviders, selected_model
from .modes import DOCS_BY_COMMAND, MODES, current_mode, mode_before_docs, requested_mode, say_once
from .plugins import PluginSnapshot, PluginStore
from .policy import trusted_grants
from .protocol import GearFifthError
from .providers import create_provider
from .providers.registry import credential_variables
from .runtime_settings import (
    check_workspace_scope,
    existing_workspace,
    hold_fork_to_source,
    isolation_words,
)
from .session import Session, delete_session, fork_session, load, validate_session_id
from .skills import MAX_SKILLS, load_skills
from .tasks import wait_for_task
from .timelines import TIMELINE_ERRORS, TimelineRecorder, saved_timeline_workspace
from .tools import ToolRegistry

SHUTDOWN_GRACE_SECONDS = 5
SHUTDOWN_TIMEOUT_SECONDS = 6


async def maybe_await(value):
    return await value if inspect.isawaitable(value) else value


@dataclass(frozen=True)
class RuntimeFactories:
    """Explicit test seams; production defaults are shared by every frontend."""

    provider: Callable = create_provider
    registry: Callable = ToolRegistry
    session: Callable = Session
    agent: Callable = Agent
    instructions: Callable = load_instructions
    skills: Callable = load_skills
    mcp: Callable = McpTool


class Runtime:
    def __init__(self, config: dict, workspace: Path, home: Path):
        self.config, self.workspace, self.home = config, workspace, home
        self.provider = self.tools = self.session = self.agent = None
        self.integrations: list[Any] = []
        self.warnings: list[str] = []
        # Lines that inform when the session opens and are not warnings.
        self.notices: list[str] = []
        self._lease = None
        self._created_fork: str | None = None
        self._closed = False
        self._send_task: asyncio.Task | None = None
        self._send_cancel: asyncio.Event | None = None
        self._close_task: asyncio.Task | None = None
        self._inspection_reader = None
        self.extensions = None
        self.plugins = None
        self._factories = RuntimeFactories()

    def status(self) -> dict:
        if self._closed or self.agent is None:
            raise GearFifthError("session_closed", "Session is not open")
        lsp = self.tools.integrations.get("lsp")
        browser = self.tools.integrations.get("browser")
        mcp = self.tools.integrations.get("mcp")
        return {
            "protocol_version": 1,
            "session_id": self.session.id,
            "workspace": str(self.workspace),
            "mode": self.agent.mode,
            "model": selected_model(self.config, self.agent._model_role()),
            "model_roles": copy.deepcopy(self.config.get("model_roles", {})),
            "approval": self.config["approval"],
            "enforcement": copy.deepcopy(self.config["enforcement"]),
            # Strict mode asks twice before what cannot be undone (/strict turns it on or off).
            "strict": bool(self.agent.policy.strict),
            "limits": copy.deepcopy(self.config["limits"]),
            "warnings": list(self.warnings),
            "notices": list(self.notices),
            "uncertain": copy.deepcopy(self.session.uncertain),
            "partial_tail_saved_to": str(self.session.partial_tail_saved_to)
            if self.session.partial_tail_saved_to
            else None,
            "integrations": {
                # The servers this session may use now; /mcp shows the others.
                "mcp": sorted(mcp.server_names()) if mcp is not None else [],
                "lsp": lsp.status() if lsp else [],
                "hooks": self.agent.hooks.status() if self.agent.hooks else [],
                **({"browser": browser.status()} if browser else {}),
            },
            **({"extensions": copy.deepcopy(self.extensions.manifests)} if self.extensions else {}),
        }

    async def send(self, text: str, *, cancel: asyncio.Event | None = None) -> dict:
        if self._closed or self.agent is None:
            raise GearFifthError("session_closed", "Session is not open")
        if self._send_task is not None:
            raise GearFifthError("busy", "A task is already running")
        # Reserve the session before collecting attachments, so a rejected
        # concurrent request cannot leave files queued for a later task.
        self._send_cancel = stopped = asyncio.Event()
        self._send_task = asyncio.create_task(self._send(text, stopped, cancel))
        try:
            return await self._send_task
        finally:
            self._send_task = self._send_cancel = None

    async def set_model(self, text: str) -> dict:
        """Switch the session to the model ``text`` names, between tasks.

        ``text`` is ``SERVER/MODEL`` for a configured server or a model name on the
        current one. The switch is recorded in the session, so resuming keeps it.
        Model roles from the configuration no longer apply to this session.
        Returns the new selection: ``provider``, ``model``, whether roles were on and,
        as for ``--model``, a ``warning`` when the part before the slash is close to a
        declared server's name.
        """
        from .config import check_server_name
        from .model_setup import choose_session_model
        from .providers.registry import describe_selection

        if self._closed or self.agent is None:
            raise GearFifthError("session_closed", "Session is not open")
        if self._send_task is not None or getattr(self.agent, "_busy", False):
            raise GearFifthError("busy", "Stop the active task before changing the model")
        chosen = choose_session_model(self.config, text)
        warning = check_server_name(text.strip(), self.config.get("providers", {}), "/model", None)
        provider = self._factories.provider(chosen, effort=self.config.get("effort"))
        await self.agent.set_model(provider, chosen)
        old, self.provider = self.provider, provider
        note_key_source(self.config, provider)
        roles = bool(self.config.get("model_roles"))
        # Update in place: the worker factory reads this same dictionary.
        self.config["model"] = chosen["model"]
        self.config["model_roles"] = {}
        if chosen.get("api_key_env"):
            self.config["api_key_env"] = chosen["api_key_env"]
        else:
            self.config.pop("api_key_env", None)
        if old in self.integrations:
            self.integrations.remove(old)
        # An extension's adapters stay with the extension, which closes them itself.
        owned = self.extensions is not None and self.extensions.provider_factory is not None
        close = None if owned else getattr(old, "aclose", None) or getattr(old, "close", None)
        if close is not None:
            try:
                await maybe_await(close())
            except Exception:
                # The old adapter holds no open request between tasks; a failed
                # close must not undo a switch that is already recorded.
                pass
        selected = {**describe_selection(self.config), "roles_cleared": roles}
        return {**selected, "warning": warning} if warning else selected

    async def steer(self, text: str, *, worker: str | None = None) -> dict:
        if self._closed or self.agent is None:
            raise GearFifthError("session_closed", "Session is not open")
        if worker is None and isinstance(text, str) and text.startswith("/to "):
            worker, _, text = text[4:].strip().partition(" ")
        return await self.agent.steer(text, worker=worker)

    def _open_agent(self):
        if self._closed or self.agent is None:
            raise GearFifthError("session_closed", "Session is not open")
        return self.agent

    def hold(self) -> None:
        """Hold the running task once its running step ends (core/holds.py)."""
        self._open_agent().hold()

    def resume(self) -> None:
        """End a hold, the person's or a rule's; nothing when nothing holds."""
        self._open_agent().go_on()

    def step(self) -> None:
        """While held: let one tool call run, with the model turn before it, then hold."""
        self._open_agent().step()

    async def set_rules(self, rules: list[dict]) -> int:
        """Replace the rules that hold the task; returns their revision."""
        return await self._open_agent().set_hold_rules(rules)

    def apply_rules(self, rules: list[dict]) -> int:
        """``set_rules`` for a caller that cannot wait, such as the Activity panel: the
        rules apply at once, and hold_rules_changed is recorded right after on this
        loop. Returns the new revision."""
        agent = self._open_agent()
        kept, revision = agent.holds.set_rules(rules)
        task = asyncio.get_running_loop().create_task(
            agent._record({"type": "hold_rules_changed", "rules": kept, "revision": revision})
        )
        pending = self.__dict__.setdefault("_rule_records", set())
        pending.add(task)
        task.add_done_callback(pending.discard)
        return revision

    def hold_rules(self) -> tuple[list[dict], int]:
        """The session's rules as the gate keeps them, and their revision."""
        holds = self._open_agent().holds
        return [dict(rule) for rule in holds.rules], holds.revision

    def task_running(self) -> bool:
        """Whether a task the model drives runs now (it can be held or sent a note)."""
        agent = self._open_agent()
        cancel = agent._task_cancel
        return bool(agent._busy and agent._task_model_driven and cancel and not cancel.is_set())

    def current_task_seq(self) -> int | None:
        """The running model-driven turn's durable user-message identity."""
        if self._closed or self.agent is None or not self.task_running():
            return None
        return self.agent.steering.task

    def stop_task(self, task_seq: int) -> None:
        """Request ordinary cooperative cancellation of this exact foreground turn."""
        if type(task_seq) is not int or task_seq <= 0 or self.current_task_seq() != task_seq:
            raise GearFifthError("busy", "This task is no longer running")
        if self.question_open():
            raise GearFifthError("busy", "A question is open: answer it first")
        self.agent._task_cancel.set()

    def question_open(self) -> bool:
        """Whether a question waits for the person's answer."""
        return self._open_agent().holds.asking_now

    def agent_facts(self) -> dict:
        """The Agent page's read-only facts, as short words and lists. Cheap enough to
        ask every few seconds: nothing is started, listed from disk or sent."""
        return agent_facts(self, self._open_agent())

    def export_task(self, task_seq: int) -> str:
        """Write the task that began at ``task_seq`` as Markdown in a new private file
        beside the session, without command output or diffs; returns its path."""
        agent = self._open_agent()
        return export_task(self.session, task_seq, agent._call_label)

    def inspect(self, view: str, **options) -> dict:
        """Read bounded work evidence without model calls or session mutations."""
        from .inspection import (
            bounded_view,
            capture_changes,
            capture_teams,
            read_artifacts,
            read_changes,
            read_teams,
            recheck_changes,
            recheck_teams,
        )

        self._check_inspection(view)
        if view == "details":
            from .details import inspect_details

            return {"view": view, "data": inspect_details(self.session, **options)}
        if options:
            raise GearFifthError("invalid_arguments", "Only Details accepts paging options")
        if view == "plan":
            data, collection = self.agent.plan_status(), "steps"
        elif view == "changes":
            data, collection = read_changes(capture_changes(self.agent)), "files"
        elif view == "artifacts":
            data, collection = (
                recheck_changes(self.agent, read_artifacts(capture_changes(self.agent))),
                "files",
            )
        else:
            data, collection = (
                recheck_teams(self.agent, read_teams(capture_teams(self.agent))),
                "teams",
            )
        return {"view": view, "data": bounded_view(data, collection)}

    def _check_inspection(self, view: str) -> None:
        from .inspection import VIEWS

        if self._closed or self.agent is None:
            raise GearFifthError("session_closed", "Session is not open")
        if not isinstance(view, str) or view not in VIEWS:
            raise GearFifthError(
                "invalid_arguments",
                "Inspection view must be plan, changes, teams, artifacts or details",
            )

    async def inspect_async(self, view: str, **options) -> dict:
        """Read work evidence without blocking control routes or shutdown."""
        from .inspection import InspectionReader

        self._check_inspection(view)
        if self._inspection_reader is None:
            self._inspection_reader = InspectionReader(self.agent, closed=lambda: self._closed)
        return await self._inspection_reader.inspect(view, **options)

    async def artifact(self, path: str, offset: int = 0, sha256: str | None = None) -> dict:
        from .inspection import InspectionReader

        self._check_inspection("artifacts")
        if self._inspection_reader is None:
            self._inspection_reader = InspectionReader(self.agent, closed=lambda: self._closed)
        return await self._inspection_reader.artifact(path, offset, sha256)

    async def git_changes(self, path: str | None = None) -> dict:
        """The working tree's changes as git reports them; read-only, no model request."""
        from .inspection import InspectionReader

        if self._closed or self.agent is None:
            raise GearFifthError("session_closed", "Session is not open")
        if self._inspection_reader is None:
            self._inspection_reader = InspectionReader(self.agent, closed=lambda: self._closed)
        return await self._inspection_reader.git_changes(path)

    async def _send(self, text: str, stopped: asyncio.Event, cancel: asyncio.Event | None) -> dict:
        if cancel is not None and cancel.is_set():
            stopped.set()

        async def watch_cancel() -> None:
            await cancel.wait()
            stopped.set()

        watcher = asyncio.create_task(watch_cancel()) if cancel is not None else None
        try:
            # Attachments follow the terminal's existing spelling/punctuation rules.
            for token in text.split():
                if token.startswith("@"):
                    name = token[1:]
                    for candidate in (name, name.rstrip(".,;:!?)\"'`")):
                        path = self.workspace / candidate
                        if candidate and path.is_file():
                            await maybe_await(self.agent.attach(str(path)))
                            break
            return await self.agent.run_task(text, cancel=stopped)
        finally:
            if watcher is not None:
                watcher.cancel()
                await asyncio.gather(watcher, return_exceptions=True)

    async def close(self) -> None:
        """Stop active work before releasing its tools and durable session.

        Concurrent callers share one cleanup. Cancelling a caller does not abort
        cleanup. A noncooperative extension causes a bounded shutdown error; its
        session lease remains held until active work stops and cleanup finishes.
        """
        if self._send_task is asyncio.current_task():
            raise GearFifthError("busy", "Close the runtime outside its active task callback")
        if self._close_task is None:
            self._closed = True
            if self._send_cancel is not None:
                self._send_cancel.set()
            self._close_task = asyncio.create_task(self._shutdown())
            # If every caller leaves after a timeout/cancellation, retrieving
            # the result still prevents an unobserved background exception.
            self._close_task.add_done_callback(
                lambda task: None if task.cancelled() else task.exception()
            )
        try:
            await wait_for_task(self._close_task, SHUTDOWN_TIMEOUT_SECONDS)
        except TimeoutError:
            raise GearFifthError(
                "timeout",
                "Runtime shutdown is incomplete; active work or cleanup has not stopped. "
                "Session resources remain owned until cleanup finishes.",
                side_effect="possible",
            ) from None

    async def _shutdown(self) -> None:
        active = self._send_task
        if active is not None:
            done, _ = await asyncio.wait({active}, timeout=SHUTDOWN_GRACE_SECONDS)
            if not done:
                active.cancel()
            # Never close storage beneath a live operation. close() bounds the
            # caller's wait while this cleanup retains ownership if necessary.
            await asyncio.gather(active, return_exceptions=True)
        errors = []
        callbacks = []
        if self.agent:
            recorder = getattr(self.agent, "timelines", None)
            if recorder is not None:
                callbacks.append(recorder.close)
            teams_close = getattr(getattr(self.agent, "teams", None), "close", None)
            if callable(teams_close):
                callbacks.append(teams_close)
            callbacks.append(self.agent.close)
        elif self._lease:
            callbacks.append(lambda: self._lease.__exit__(None, None, None))
        callbacks.extend(integration.close for integration in reversed(self.integrations))
        if self.tools:
            callbacks.append(self.tools.close)
        if self.session:
            callbacks.append(self.session.close)
        for callback in callbacks:
            try:
                await maybe_await(callback())
            except BaseException as error:
                errors.append(error)
        if self.agent is None and self._created_fork:
            try:
                delete_session(self.home / ".gearfifth/sessions", self._created_fork)
            except BaseException as error:
                errors.append(error)
        if errors:
            raise errors[0]


def note_key_source(config: dict, provider) -> None:
    """Record, for status lines, which service's saved key the session's adapter sends.

    Only the service's name is kept, never the key; without a saved key, status
    lines name the key variable as before.
    """
    service = getattr(getattr(provider, "options", None), "key_service", None)
    if isinstance(service, str):
        config["saved_key_for"] = service
    else:
        config.pop("saved_key_for", None)


async def _check_resumed_sandbox(config: dict, workspace: Path, fallback: dict) -> None:
    """Self-check the sandbox that the session switched into before it resumes with it.

    ``fallback`` is the approval and isolation from before the sandbox, which
    resumed_config already held to the resume rules. When the sandbox fails its
    self-check, the session continues on Ask with the fallback and one warning that
    says why; any other error stops the resume.
    """
    from .presentation import sandbox_refusal
    from .tools import checked_executor

    try:
        (await checked_executor(workspace, config["enforcement"])).close()
    except GearFifthError as error:
        if error.code != "isolation_unavailable":
            raise
        # The Agent records the change, so that the journal says what this session runs.
        config["sandbox_unavailable"] = {
            "approval": config["approval"],
            "enforcement": copy.deepcopy(config["enforcement"]),
        }
        config.update(copy.deepcopy(fallback))
        # sandbox_refusal words the reason as the switch does.
        why = sandbox_refusal(error.message).rsplit(". Still on", 1)[0].removesuffix(".")
        config.setdefault("warnings", []).append(
            f"{why}. This session continues on Ask, with {isolation_words(fallback['enforcement'])}."
        )


async def open_runtime(
    config: dict,
    workspace: Path,
    *,
    home: Path | None = None,
    session_id: str | None = None,
    action: str = "new",
    after: int | None = None,
    startup_mode: str | None = None,
    event_sink=None,
    approver=None,
    factories: RuntimeFactories | None = None,
    extensions: tuple = (),
    explicit_workspace: bool = True,
) -> Runtime:
    """Create an initialized session; reject settings/isolation before log mutation.

    ``config`` is normalized by load_config or resumed_config. ``after`` is a
    completed user-event sequence from fork_prefix, not a displayed task number.
    ``explicit_workspace`` is False when the workspace is the current folder by
    default; a home, root or wider workspace is then refused instead of warned about.
    Closing the returned runtime is mandatory, including frontend disconnects.
    """
    factories = factories or RuntimeFactories()
    if action not in {"new", "resume", "fork"} or (action != "new" and not session_id):
        raise GearFifthError("invalid_arguments", "Invalid session action or missing session ID")
    if action == "new" and session_id is not None or action != "fork" and after is not None:
        raise GearFifthError("invalid_arguments", "Session ID/after does not apply to this action")
    if startup_mode is not None and current_mode(startup_mode) not in MODES:
        raise GearFifthError("invalid_arguments", "Unknown startup mode")
    home = Path(home or Path.home()).resolve(strict=True)
    directory = home / ".gearfifth/sessions"
    if action in {"resume", "fork"}:
        managed = await asyncio.to_thread(
            saved_timeline_workspace, directory, validate_session_id(session_id)
        )
        if managed is not None:
            workspace = managed
    workspace = existing_workspace(workspace)
    scope_warning = check_workspace_scope(workspace, home, explicit=explicit_workspace)
    make_private(home / ".gearfifth")
    # Every saved key and MCP sign-in, also one this session does not use, stays out
    # of its records.
    hide_saved_keys(home)
    hide_sign_ins(home)
    config = copy.deepcopy(config)
    config.update(home=str(home), workspace=str(workspace))
    # Lines from the configuration that inform, such as that Ask mode is part of Plan.
    notices = config.pop("notices", [])
    if action == "fork":
        # Read here, where the fork is made, so that every frontend gets the rule and
        # a switch the user made after the last finished task counts.
        source = home / ".gearfifth/sessions" / f"{validate_session_id(session_id)}.jsonl"
        hold_fork_to_source(config, load(source)["events"])
    fallback = config.pop("sandbox_fallback", None)
    if fallback is not None:
        await _check_resumed_sandbox(config, workspace, fallback)
    from .browser import BrowserTool, browser_settings
    from .feature_settings import workflow_settings

    config["browser"] = browser_settings(config.get("browser", {}))
    config["workflows"] = workflow_settings(config.get("workflows", {}))
    if config["browser"]["server"] is not None and config["browser"]["server"] not in config.get(
        "mcp_servers", {}
    ):
        raise GearFifthError(
            "invalid_arguments", "browser.server must also be configured in mcp_servers"
        )
    check_settings(config)
    runtime = Runtime(config, workspace, home)
    try:
        if extensions:
            from .sdk import ExtensionSet

            runtime.extensions = ExtensionSet(extensions)
            runtime.integrations.append(runtime.extensions)
            factories = runtime.extensions.factories(factories)
            event_sink = runtime.extensions.event_sink(event_sink)
        runtime._factories = factories
        runtime.provider = factories.provider(config, effort=config.get("effort"))
        note_key_source(config, runtime.provider)
        if config.get("model_roles"):
            runtime.provider = RoleProviders(runtime.provider, config, factories.provider)
            if not runtime.extensions or runtime.extensions.provider_factory is None:
                runtime.integrations.append(runtime.provider)
            for role in runtime.provider.roles:
                runtime.provider.for_role(role)
        instructions = factories.instructions(
            workspace, home=home, max_bytes=config["limits"]["instructions_max_bytes"]
        )
        profiles = ProfileCatalogue(workspace, home)
        # The start line that says what the project gives counts its profiles too;
        # in the home folder, the profiles there are the user's own.
        project_profiles = (
            sum(item.scope == "project" for item in profiles.profiles.values())
            if profiles.workspace != profiles.home
            else 0
        )
        skills = factories.skills(workspace, home=home, profiles=project_profiles)
        # Every key and header variable of the configured model servers; none of
        # them may reach a process that Gear Fifth starts.
        credentials = credential_variables(config)
        runtime.plugins = PluginSnapshot(
            PluginStore(home, workspace),
            skill_slots=max(
                0, MAX_SKILLS - len(skills["skills"]) - len(skills.get("ambiguous", []))
            ),
            profile_slots=max(0, MAX_PROFILES - len(profiles.profiles)),
            reserved_servers=set(config.get("mcp_servers", {})),
            provider_key_env=credentials,
        )
        config.update(
            instructions=instructions["text"],
            instruction_sources=instructions["sources"],
            skills=[*skills["skills"], *runtime.plugins.skills],
            ambiguous_skills=skills.get("ambiguous", []),
            omitted_skills_notice=skills.get("omitted_notice"),
        )
        runtime.warnings = (
            ([scope_warning] if scope_warning else [])
            + config.get("warnings", [])
            # Such as access removed from the file of saved keys, said once, also when
            # a command outside a session made the change.
            + take_notices(home)
            + instructions["warnings"]
            # The model is told [truncated]; the user is told here.
            + [
                f"{source['path']} was cut to its first {source['bytes']} bytes: all "
                "instruction files share limits.instructions_max_bytes "
                f"({config['limits']['instructions_max_bytes']}); the rest of it does not "
                "reach the model"
                for source in instructions["sources"]
                if source.get("truncated")
            ]
            + skills["warnings"]
            + runtime.plugins.warnings
        )
        runtime.notices = [*notices, *skills.get("notices", [])]
        runtime.tools = factories.registry(workspace, config)
        # The user's servers, the enabled plugins' and the project's; a project server
        # stays off until the user allows it in /mcp (mcp_sources).
        sources = SessionServers(config, workspace, home, runtime.plugins)
        runtime.warnings.extend(sources.warnings)

        def open_mcp(servers: dict):
            """The session's McpTool: made here, or by /mcp when the user adds the first
            server of a session that had none, which the next request then offers."""
            mcp = factories.mcp(servers, provider_key_env=credentials)
            mcp.source_check = sources.check
            mcp.source_filter = sources.filter
            # /mcp reads and changes what this session may use through it.
            mcp.sources = sources
            # The answers a frontend gives to the servers' own requests (elicitation).
            mcp.server_requests.update(getattr(runtime.tools, "mcp_requests", {}))
            runtime.integrations.append(mcp)
            runtime.tools.register(mcp)
            sources.attach(mcp)
            return mcp

        runtime.tools.mcp_sources = sources
        runtime.tools.open_mcp = open_mcp
        if sources.servers() or sources.project:
            mcp = open_mcp(sources.servers())
            if config["browser"]["server"]:
                runtime.tools.register(BrowserTool(mcp, config["browser"]))
        if config.get("lsp_servers"):
            from .tools.lsp import LspTool

            lsp = LspTool(
                workspace,
                config["lsp_servers"],
                executor=runtime.tools.executor,
                limits=runtime.tools.limits,
                provider_key_env=credentials,
                pass_env=passed_variables(config),
            )
            runtime.integrations.append(lsp)
            runtime.tools.register(lsp)
        if runtime.extensions:
            for tool in runtime.extensions.tools:
                runtime.tools.register(tool)
        # Every tool exists now: a restriction naming none of them is an error.
        check_names_at_open(config, runtime.tools.integrations)
        await runtime.tools.probe()
        # A session saved in Ask mode, or a start that names it, opens in Plan and says so;
        # the Agent saves the switch from a saved Ask mode. Docs mode is turned on with
        # /docs only: a start that names it opens in the usual mode, and a session saved
        # in docs mode leaves it once open (below), each with one line.
        saved = config["mode"]
        startup_mode = requested_mode(startup_mode or saved, runtime.notices)
        if saved == "docs":
            say_once(runtime.notices, DOCS_BY_COMMAND)
            leave_docs, startup_mode = startup_mode, None
        elif startup_mode is None:
            startup_mode = current_mode(saved, runtime.notices)
        if startup_mode == "tdd":
            runtime._lease = runtime.tools.tdd_lease()
            runtime._lease.__enter__()
        if action == "fork":
            session_id = fork_session(directory, session_id, after)["id"]
            runtime._created_fork = session_id
        runtime.session = factories.session(directory, session_id, resume=action != "new")

        def worker_provider():
            provider = (
                runtime.provider.fresh("team")
                if isinstance(runtime.provider, RoleProviders)
                else factories.provider(config, effort=config.get("effort"))
            )
            if runtime.extensions and runtime.extensions.provider_factory is not None:
                runtime.extensions.transfer_provider(provider)
            return provider

        runtime.agent = factories.agent(
            config,
            workspace,
            runtime.provider,
            runtime.tools,
            runtime.session,
            event_sink=event_sink,
            approver=approver,
            startup_lease=runtime._lease,
            startup_mode=startup_mode,
            provider_factory=worker_provider,
        )
        if isinstance(runtime.session, Session) and isinstance(runtime.agent, Agent):
            try:
                runtime.agent.timelines = await asyncio.to_thread(
                    TimelineRecorder, runtime.session, workspace, home=home
                )
                recorder = runtime.agent.timelines
                recorder.runtime = runtime
                if recorder.requested and recorder.branch:
                    await recorder.listen()
            except TIMELINE_ERRORS as error:
                runtime.warnings.append(f"Could not open the timeline index. {error}")
        if runtime.extensions:
            runtime.agent.extension_commands = runtime.extensions.commands
        holds = getattr(runtime.agent, "holds", None)
        if holds is not None:
            from .hold_rules import register

            # The rules that need the signs: fence, untested, sign, new, budget_context.
            register(holds)
        policy = getattr(runtime.agent, "policy", None)
        if policy is not None:
            # Only the user's own configuration lets an MCP tool run without a question.
            policy.trusted_tools = trusted_grants(
                config.get("mcp_trusted_tools", {}), config.get("mcp_servers", {})
            )
        sources.journal_start = len(runtime.session.events)
        runtime.agent.plugins = runtime.plugins
        if hasattr(runtime.agent, "profiles"):
            runtime.agent.profiles.plugins = runtime.plugins
            runtime.agent.profiles.reload()
            runtime.warnings.extend(runtime.agent.profiles.warnings)
        runtime.warnings.extend(getattr(runtime.agent, "tdd_recovery", []))
        config["mode"] = runtime.agent.mode
        if hasattr(runtime.agent, "initialize"):
            await maybe_await(runtime.agent.initialize())
        if saved == "docs" and runtime.agent.mode == "docs":
            # As /docs leaves it: for the mode asked for, else the one it came from.
            await runtime.agent.set_mode(leave_docs or mode_before_docs(runtime.session.events))
            config["mode"] = runtime.agent.mode
        return runtime
    except BaseException:
        try:
            await runtime.close()
        except BaseException:
            # Preserve the startup failure while all close callbacks have run.
            pass
        raise


# ------------------------------------------------------------ the Activity panel


def _short(tokens: int) -> str:
    if tokens >= 1_000_000:
        return f"{tokens / 1_000_000:g}M"
    if tokens >= 1000:
        return f"{round(tokens / 1000)}k"
    return str(tokens)


def _clock(ms: int) -> str:
    minutes, seconds = divmod(max(0, ms) // 1000, 60)
    return f"{minutes}:{seconds:02d}"


def agent_facts(runtime: Runtime, agent) -> dict:
    """What the Agent page shows: model, mode and permissions, context, limits, tools,
    servers, skills, hooks, memory, instructions and subagent profiles."""
    from .policy import MODE_NAMES, approval_mode

    report = agent._report or agent._last_report
    info = agent._provider_for().info()
    window = agent._caps().get("context_window")
    used = agent.context_tokens
    if used is not None and window:
        context = f"{_short(used)} of {_short(window)} tokens ({100 * used // window}%)"
    elif used is not None:
        context = f"{_short(used)} tokens"
    else:
        context = "nothing yet" + (f" of {_short(window)} tokens" if window else "")
    limits = agent.limits
    integrations = getattr(runtime.tools, "integrations", None) or {}
    mcp, lsp = integrations.get("mcp"), integrations.get("lsp")
    names = [spec["name"] for spec in agent.tool_specs()]
    memory = agent.memory_status()
    home = Path(runtime.config.get("home") or Path.home())

    def shown(path: str) -> str:
        place = Path(path)
        for base, prefix in ((agent.workspace, ""), (home, "~/")):
            if place.is_relative_to(base):
                return prefix + str(place.relative_to(base))
        return path

    servers = []
    for server in lsp.status() if lsp is not None else []:
        state = (
            "running" if server["running"] else "ready" if server["available"] else "not available"
        )
        servers.append(f"{server['name']} · {state}")
    return {
        "model": f"{info['provider']}/{info['model']}",
        "model_calls": str(report["model_calls"]),
        "mode": MODES[agent.mode].title,
        "permissions": MODE_NAMES[approval_mode(agent.policy.approval, agent.policy.enforcement)],
        "strict": "on" if agent.policy.strict else "off",
        "sandbox": "in use" if agent.policy.enforcement.get("kind") == "os" else "not in use",
        "context": context,
        "limits": f"{limits['max_turns']} model calls · {_clock(limits['max_task_duration_ms'])}",
        "tools": f"{len(names)} tools",
        "tool_names": names,
        "mcp": [f"{name} · on" for name in sorted(mcp.server_names())] if mcp is not None else [],
        "language_servers": servers,
        "skills": [str(skill["name"]) for skill in agent.available_skills()],
        "hooks": [f"{hook['name']} · {hook['event']}" for hook in agent.hooks.status()]
        if agent.hooks
        else [],
        "memory": f"on · {memory['sources']} sources" if memory["enabled"] else "off",
        "instructions": [shown(source["path"]) for source in agent.instruction_sources],
        "subagents": [str(item["name"]) for item in agent.profiles.status()["profiles"]],
    }


def export_task(session, task_seq: int, name_of: Callable[[dict], str]) -> str:
    """One task's record as Markdown: its request, its steps with their times and how
    they ended, holds, rules and your notes. No command output, diffs or replies."""
    from .export import _hidden, create_file
    from .presentation import sanitize

    events = list(session.events)
    start = next(
        (
            index
            for index, event in enumerate(events)
            if event["seq"] == task_seq and event["kind"]["type"] == "user_message"
        ),
        None,
    )
    if start is None:
        raise GearFifthError("invalid_arguments", "No task begins at that point")
    end = next(
        (
            index
            for index in range(start + 1, len(events))
            if events[index]["kind"]["type"] in {"turn_ended", "user_message"}
        ),
        len(events) - 1,
    )
    task = _hidden(events[start : end + 1])
    began = task[0]["ts_ms"]

    def plain(text: object, limit: int = 300) -> str:
        words = " ".join(sanitize(str(text), exact=True).split())
        return words if len(words) <= limit else words[: limit - 1] + "…"

    def at(event: dict) -> str:
        return _clock(event["ts_ms"] - began)

    request = plain(
        task[0]["kind"]["text"].strip().splitlines()[0]
        if task[0]["kind"]["text"].strip()
        else "Task",
        120,
    )
    labels: dict[str, str] = {}
    asked: dict[str, str] = {}
    steps, notes, rules = [], [], []
    stop = "still running"
    for event in task:
        kind = event["kind"]
        name = kind["type"]
        if name == "tool_call_requested":
            call = kind["call"]
            labels[call.get("id", "")] = plain(name_of(call))
        elif name == "tool_finished":
            result = kind["result"]
            label = labels.get(result.get("call_id", ""), "A step")
            ended = "done" if result.get("status") == "success" else "failed"
            code = result.get("exit_code")
            ended += f" (exit {code})" if isinstance(code, int) else ""
            steps.append(f"- {at(event)} {label} · {ended}")
        elif name == "tool_call_rejected":
            label = labels.get(kind.get("call_id", ""), "A step")
            steps.append(
                f"- {at(event)} {label} · not run ({plain(kind['error'].get('code', ''))})"
            )
        elif name == "approval_requested":
            call = ((kind.get("request") or {}).get("action") or {}).get("call") or {}
            asked[kind["request"].get("id", "")] = labels.get(call.get("id", ""), "a step")
        elif name == "approval_resolved":
            decision = (kind.get("response") or {}).get("decision")
            about = asked.get(kind.get("request_id", ""), "a step")
            answer = "yes" if decision == "approve" else "no"
            steps.append(f"- {at(event)} You were asked about {about}: {answer}")
        elif name == "task_held":
            why = f" ({kind['rule']})" if kind.get("rule") else ""
            before = f" before {plain(kind['next'])}" if kind.get("next") else ""
            steps.append(f"- {at(event)} Held by {kind['by']}{why}{before}")
        elif name == "task_resumed":
            steps.append(
                f"- {at(event)} Went on" + (" one step" if kind["how"] == "one_step" else "")
            )
        elif name == "user_steering" and kind.get("by") == "user":
            notes.append(f"- {at(event)} {plain(kind['text'], 2000)}")
        elif name == "hold_rules_changed":
            rules = [
                f"- {rule['kind']}"
                + (f" {plain(rule['subject'], 200)}" if rule.get("subject") else "")
                + (f" · {rule['value']}" if rule.get("value") is not None else "")
                + ("" if rule.get("on", True) else " · off")
                for rule in kind["rules"]
            ]
        elif name == "turn_ended":
            stop = plain(kind["stop"])
    took = _clock(task[-1]["ts_ms"] - began)
    lines = [
        f"# {request}",
        "",
        f"Session {session.id} · task at {task_seq} · {took} · ended: {stop}",
        "",
        "## Steps",
        "",
        *(steps or ["- None"]),
    ]
    if notes:
        lines += ["", "## Your notes and corrections", "", *notes]
    if rules:
        lines += ["", "## Rules that hold", "", *rules]
    text = "\n".join(lines) + "\n"
    folder = Path(session.path).parent
    for number in range(1, 1000):
        suffix = "" if number == 1 else f"-{number}"
        path = folder / f"{session.id}-task-{task_seq}{suffix}.md"
        try:
            create_file(path, text)
        except FileExistsError:
            continue
        return str(path)
    raise GearFifthError("io", "Too many records of this task beside the session")
