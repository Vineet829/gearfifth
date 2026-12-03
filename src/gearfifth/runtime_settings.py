"""Shared session selection and saved credential/policy restoration for all frontends."""

from __future__ import annotations

import copy
import fcntl
import os
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlsplit

from .config import HELPERS_FIELD, check_server_name, load_config, validate
from .execution import default_backend
from .modes import FORMER_MODES, MODES, say_once
from .network import is_loopback
from .policy import protected_folder
from .protocol import GearFifthError
from .providers import EFFORT_LEVELS, default_endpoint, effective_endpoint
from .providers.common import check_base_url
from .providers.registry import choose_model, split_reference
from .session import load, nothing_saved, read_start, validate_session_id


def invalid(message: str) -> GearFifthError:
    return GearFifthError("invalid_arguments", message)


def existing_workspace(value: Path | str) -> Path:
    path = Path(value).expanduser()
    try:
        workspace = path.resolve(strict=True)
    except FileNotFoundError:
        raise invalid(f"Workspace does not exist: {path}") from None
    except NotADirectoryError:
        raise invalid(f"Workspace must be a directory: {path}") from None
    except PermissionError:
        raise invalid(f"Cannot open workspace {path}: permission denied") from None
    if not workspace.is_dir():
        raise invalid(f"Workspace must be a directory: {path}")
    return workspace


def broad_workspace(workspace: Path, home: Path) -> str | None:
    """Name a workspace whose reads would reach the user's private files, if it is one."""
    if workspace == home:
        return "your home folder"
    if workspace == Path(workspace.anchor):
        return "the filesystem root"
    if home.is_relative_to(workspace):
        return "a folder that contains your home folder"
    return None


def refused_scope(workspace: Path, home: Path) -> tuple[str | None, Path | None]:
    """Name a broad or protected workspace, with the protected folder it is in, if any."""
    broad = broad_workspace(workspace, home)
    # A workspace that is, or lies in, a credential folder such as ~/.aws.
    protected = None if broad else protected_folder(workspace)
    if protected is not None:
        broad = (
            f"the protected folder {protected}"
            if protected == workspace
            else f"a folder inside the protected folder {protected}"
        )
    return broad, protected


def check_workspace_scope(workspace: Path, home: Path, *, explicit: bool) -> str | None:
    """Refuse a broad or protected workspace that came from the current folder; warn
    about a chosen one."""
    broad, protected = refused_scope(workspace, home)
    if broad is None:
        return None
    if not explicit:
        raise invalid(
            f"Not starting in {broad} by default: run Gear Fifth inside a project folder, "
            "or pass --workspace PATH to choose this folder on purpose"
        )
    if protected is not None:
        return (
            f"Workspace is {broad}: Gear Fifth's file tools and commands refuse every path "
            "in it, as they refuse protected paths elsewhere"
        )
    return (
        f"Workspace is {broad}: reads inside it run without approval, "
        "except protected paths such as keys and shell histories"
    )


def new_session_config(args, workspace: Path, *, loader=None, home: Path | None = None) -> dict:
    """Translate validated frontend choices into the shared configuration loader.

    CLI callers may pass in their existing loader without supporting a home keyword;
    local protocol callers pass an explicit home for isolated runtime construction.
    """
    overrides = {
        name: getattr(args, name)
        for name in ("mode", "approval", "provider", "model", "endpoint", "api_key_env")
    }
    if getattr(args, "strict", False):
        overrides["strict"] = True
    if args.sandbox is not None:
        # Sandbox mode has the network on, unless the user's [isolation] turns it off
        # (config.sandbox_network fills it in).
        overrides["isolation"] = (
            {"kind": "host"}
            if args.sandbox == "off"
            else {
                "kind": "os",
                "backend": default_backend(),
                "fs": "read_only" if args.sandbox == "read-only" else "workspace_write",
            }
        )
    config = (loader or load_config)(
        workspace,
        overrides,
        args.trust_project,
        **({"home": home} if home is not None else {}),
    )
    note_old_options(args, config)
    return config


# Said once when a session opens with --sandbox-network, which no longer changes anything;
# the lines of the other replaced options are cli_arguments.OLD_OPTION_LINES.
SANDBOX_NETWORK_NOTE = "Sandbox has the network on; --sandbox-network is no longer needed."


def note_old_options(args, config: dict) -> None:
    """Say once what to use now for each option that the three modes replaced."""
    lines = list(getattr(args, "old_option_lines", None) or ())
    if getattr(args, "sandbox_network", False):
        lines.append(SANDBOX_NETWORK_NOTE)
    notices = config.setdefault("notices", []) if lines else []
    for line in lines:
        if line not in notices:
            notices.append(line)


def resolve_open(
    params: dict, *, home: Path | None = None, timeline_transport: TimelineTransport | None = None
) -> dict:
    """Resolve frontend settings and open a saved timeline's working folder on demand."""
    allowed = {
        "workspace",
        "mode",
        "approval",
        "provider",
        "model",
        "endpoint",
        "api_key_env",
        "effort",
        "subagents",
        # subagents' name in Gear Fifth 0.3.0: still read, and the session says so.
        "helpers",
        "trust_project",
        "sandbox",
        "sandbox_network",
        "session_id",
        "fork",
        "after",
    }
    if not isinstance(params, dict) or set(params) - allowed:
        raise invalid("Unknown open parameter")
    values = {name: params.get(name) for name in allowed}
    switches = {"subagents", "helpers", "trust_project", "sandbox_network", "fork"}
    for name in switches:
        values[name] = params.get(name, False)
        if type(values[name]) is not bool:
            raise invalid(f"{name} must be a boolean")
    for name in allowed - switches - {"after"}:
        value = values[name]
        if value is not None and (
            not isinstance(value, str)
            or not value.strip()
            or "\0" in value
            or len(value.encode()) > 8192
        ):
            raise invalid(f"{name} must be a bounded nonempty string")
    if values["workspace"] is None:
        raise invalid("open requires a workspace")
    for name, choices in {
        # Ask mode is part of Plan now: ask selects Plan (open_runtime).
        "mode": {*MODES, *FORMER_MODES},
        "approval": {"always", "remember", "auto"},
        "effort": set(EFFORT_LEVELS),
    }.items():
        if values[name] is not None and values[name] not in choices:
            raise invalid(f"Unknown {name}")
    if values["after"] is not None and (
        type(values["after"]) is not int or values["after"] < 1 or not values["fork"]
    ):
        raise invalid("after must name a positive task number for a fork")
    if values["fork"] and not values["session_id"]:
        raise invalid("fork requires a session_id")
    if values["sandbox"] not in {None, "off", "read-only", "workspace"}:
        raise invalid("sandbox must be off, read-only or workspace")
    home = Path(home or Path.home())
    session_id, after = values["session_id"], None
    action = "fork" if values["fork"] else "resume" if session_id else "new"
    if session_id:
        session_id = validate_session_id(session_id)
        events = load(home / ".gearfifth/sessions" / f"{session_id}.jsonl")["events"]
        if not events:
            raise nothing_saved(session_id)
        if events[0]["kind"].get("type") != "session_started":
            raise invalid("Session does not start with saved settings")
        from .timelines import saved_timeline_workspace

        saved = Path(events[0]["kind"]["workspace"])
        if Path(values["workspace"]).resolve() != saved:
            existing_workspace(values["workspace"])
        workspace = saved_timeline_workspace(
            home / ".gearfifth/sessions", session_id, saved
        ) or existing_workspace(saved)
        if not workspace.is_dir():
            raise invalid("Saved workspace must be an existing directory")
        if action == "fork":
            events, after = fork_prefix(events, values["after"])
        config = resumed_config(
            SimpleNamespace(**values),
            workspace,
            events,
            home=home,
            timeline_transport=timeline_transport,
        )
    else:
        workspace = existing_workspace(values["workspace"])
        config = new_session_config(SimpleNamespace(**values), workspace, home=home)
    subagents = values["subagents"] or values["helpers"]
    config.update(
        helpers=subagents, helper_requests=12 if subagents else 0, effort=values["effort"]
    )
    if "helpers" in params:
        say_once(config.setdefault("notices", []), HELPERS_FIELD)
    return {
        "config": config,
        "workspace": workspace,
        "home": home,
        "session_id": session_id,
        "action": action,
        "after": after,
        "startup_mode": values["mode"] or config["mode"],
    }


def sessions(
    directory: Path, workspace: Path | None = None, *, include_damaged: bool = False
) -> list[dict]:
    """Saved sessions, newest first; damaged logs follow as rows with an ``error``.

    The newest session is the one active last: its log was written last.
    """
    entries, damaged = [], []
    for path in directory.glob("*.jsonl"):
        try:
            events = load(path)["events"]
            if not events or events[0]["kind"]["type"] != "session_started":
                # A log cut during its first write holds nothing, but it is listed, so
                # that it can be removed; one that is starting in another process is not.
                if include_damaged and workspace is None and not session_open_elsewhere(path):
                    damaged.append(
                        {
                            "id": path.stem,
                            "modified_ms": path.stat().st_mtime_ns // 1_000_000,
                            "error": "no saved events: Gear Fifth stopped while writing the "
                            "first line"
                            if not events
                            else "the first event is not the session's start",
                            **({"empty": True} if not events else {}),
                        }
                    )
                continue
            start = events[0]
            if workspace is not None and start["kind"].get("workspace") != str(workspace):
                continue
            entries.append(
                {
                    "id": path.stem,
                    "started_ms": start["ts_ms"],
                    "modified_ms": path.stat().st_mtime_ns // 1_000_000,
                    "workspace": start["kind"].get("workspace"),
                    "events": len(events),
                }
            )
        except GearFifthError as error:
            # Listed so a damaged session does not vanish. For one workspace, only a
            # log whose first line names that workspace is listed.
            if include_damaged and error.code == "session_corrupt":
                start = read_start(path) if workspace is not None else None
                if workspace is not None and (
                    start is None or start["kind"]["workspace"] != str(workspace)
                ):
                    continue
                reason = error.message.removeprefix(f"{path}:")
                try:
                    modified = path.stat().st_mtime_ns // 1_000_000
                except OSError:
                    continue
                damaged.append(
                    {
                        "id": path.stem,
                        "modified_ms": modified,
                        "error": f"line {reason}" if reason[:1].isdigit() else reason,
                        **({"started_ms": start["ts_ms"]} if start else {}),
                    }
                )
        except OSError:
            continue
    entries.sort(key=lambda row: (row["modified_ms"], row["id"]), reverse=True)
    return entries + sorted(damaged, key=lambda row: row["id"], reverse=True)


def session_open_elsewhere(path: Path) -> bool:
    """Whether another Gear Fifth process has this session open: it holds the lock.

    The lock is taken shared and released at once, so a writer that opens the
    session in the same instant is refused as when two writers meet.
    """
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    except OSError:
        return False
    try:
        fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
    except BlockingIOError:
        return True
    except OSError:
        return False
    finally:
        os.close(fd)
    return False


def selected_session(
    directory: Path, workspace: Path, explicit: str | None, notice=None, *, closed=False
) -> str:
    """Return the named session, or the newest one for workspace that loads.

    ``notice`` receives one line for each damaged session of this workspace that
    is newer than the one chosen, so that it is not skipped silently. With
    ``closed``, as for --continue, a session open in another Gear Fifth process is
    skipped the same way: it cannot be continued here. Reading one, as --fork-session
    and export do, is safe.
    """
    if explicit:
        return validate_session_id(explicit)
    listed = sessions(directory, workspace, include_damaged=True)
    candidates = [row for row in listed if "error" not in row]
    open_rows = []
    if closed:
        open_rows = [
            row for row in candidates if session_open_elsewhere(directory / f"{row['id']}.jsonl")
        ]
        candidates = [row for row in candidates if row not in open_rows]
    newest = (candidates[0]["modified_ms"], candidates[0]["id"]) if candidates else None
    for row in listed:
        newer = newest is None or (row["modified_ms"], row["id"]) > newest
        if "error" in row and notice and newer:
            notice(f"Skipped damaged session {row['id']} (gearfifth sessions shows why)")
        elif row in open_rows and notice and newer and candidates:
            notice(f"Skipped session {row['id']}: it is open in another Gear Fifth process")
    if not candidates and open_rows:
        raise invalid(
            "Every saved session of this folder is open in another Gear Fifth process; "
            "close one there first, or continue a copy of the newest with: "
            f"gearfifth --resume {open_rows[0]['id']} --fork-session"
        )
    if not candidates:
        raise invalid("No saved session for this workspace")
    return candidates[0]["id"]


def fork_prefix(events: list[dict], task_number: int | None) -> tuple[list[dict], int]:
    """Resolve a human task number before reading settings or publishing a fork."""
    task, count, completed = None, 0, []
    for event in events:
        kind = event["kind"]
        if kind["type"] == "user_message":
            task, count = event["seq"], count + 1
        elif kind["type"] == "turn_ended" and task is not None:
            if task_number is None or count == task_number:
                completed.append((task, event["seq"]))
            task = None
    if not completed and task_number is None:
        raise invalid(f"Session {events[0]['session']} has no finished task to fork")
    if not completed:
        raise invalid("--after must name an existing completed task number")
    task, end = completed[-1]
    return events[:end], task


def _check_declared_endpoint(model: dict, declared: dict) -> None:
    """A declared provider's key goes only to the endpoint the session used.

    Without a key or header variable, another spelling of this computer's address
    (``127.0.0.1`` for ``localhost``) at the same port and path is the same server.
    """
    from .providers.registry import same_address

    saved = model.get("endpoint")
    keyless = not declared.get("api_key_env") and not declared.get("headers_env")
    if (
        saved is not None
        and check_base_url(saved) != declared["endpoint"]
        and not (keyless and same_address(check_base_url(saved), declared["endpoint"]))
    ):
        raise invalid(
            f'This session used provider "{model["provider"]}" at {saved}, but your '
            f"configuration now declares it at {declared['endpoint']}; resume with "
            "--model PROVIDER/MODEL to continue with a declared provider"
        )
    model["endpoint"] = declared["endpoint"]


def stricter_isolation(saved: dict, configured: dict) -> dict:
    """Isolation at least as strict as both: a sandbox over none, read-only over
    workspace writes, network off over on."""
    sandboxed = [copy.deepcopy(value) for value in (saved, configured) if value.get("kind") == "os"]
    if not sandboxed:
        return copy.deepcopy(saved)
    used = sandboxed[0]
    for value in sandboxed[1:]:
        if value.get("fs") == "read_only":
            used["fs"] = "read_only"
        if value.get("network") is False:
            used["network"] = False
    return used


def isolation_words(enforcement: dict) -> str:
    if enforcement.get("kind") != "os":
        return "commands on this machine (no sandbox)"
    access = "read-only" if enforcement.get("fs") == "read_only" else "workspace writes"
    network = "on" if enforcement.get("network") else "off"
    return f"the {access} sandbox with network {network}"


def _flat(value) -> bool:
    """A saved setting as Gear Fifth writes it: a table of plain values.

    A journal edited by hand can hold any JSON; such a setting is refused before
    anything copies or compares it, so nesting of any depth is one plain error.
    """
    return isinstance(value, dict) and all(
        isinstance(key, str) and (item is None or isinstance(item, (str, int, float, bool)))
        for key, item in value.items()
    )


def _saved_model(value) -> bool:
    """A saved model: names as text and, as an SDK provider's info may add, values nested
    a few levels at most, so that copying it can never recurse without bound."""
    if not isinstance(value, dict) or not all(
        isinstance(value.get(key), str) for key in ("provider", "model")
    ):
        return False
    stack = [(value, 1)]
    while stack:
        item, depth = stack.pop()
        if isinstance(item, (dict, list)):
            if depth > 8:
                return False
            stack.extend(
                (child, depth + 1) for child in (item.values() if isinstance(item, dict) else item)
            )
    return True


# Fewer questions rank higher; a resumed session takes the lowest of its settings. In
# the OS sandbox (Sandbox mode) nothing is asked: the approval there only says how
# /ask asks.
APPROVAL_RANKS = {"always": 0, "remember": 1, "auto": 2}
APPROVAL_WORDS = {"always": "Ask every time", "remember": "Ask", "auto": "Auto"}


def _sandboxed(enforcement: dict) -> bool:
    return enforcement.get("kind") == "os"


def ask_approval(approval: str, configured: str | None) -> str:
    """How Ask asks for a setting: its own Ask, else as the configuration says."""
    if approval in {"always", "remember"}:
        return approval
    return "always" if configured == "always" else "remember"


def recorded_policy(events: list[dict]) -> tuple[dict, dict | None]:
    """The approval and isolation a session last recorded, and what it had before the sandbox.

    The last policy_changed event that names both wins, else session_started; one
    written without them, as the event schema allows, is skipped. The first result
    also has ``from_start``, True when no switch was recorded. The second is the
    setting recorded just before the session last switched into the OS sandbox
    (Sandbox mode, or Auto in sessions saved before Sandbox mode existed), or None
    when it is not in the sandbox or opened in it: such a session has no setting
    outside the sandbox.
    """
    start = events[0]["kind"]
    recorded = {
        "approval": start.get("approval"),
        "enforcement": start.get("enforcement"),
        "from_start": True,
    }
    if recorded["approval"] not in APPROVAL_RANKS or not _flat(recorded["enforcement"]):
        raise invalid("Session does not start with saved settings")
    before_sandbox = None
    for event in events[1:]:
        kind = event["kind"]
        if kind["type"] != "policy_changed" or not {"approval", "enforcement"} <= kind.keys():
            continue
        if kind["approval"] not in APPROVAL_RANKS or not _flat(kind["enforcement"]):
            raise invalid("Session has a damaged approval or isolation setting")
        if not _sandboxed(kind["enforcement"]):
            before_sandbox = None
        elif not _sandboxed(recorded["enforcement"]):
            before_sandbox = recorded
        if "checkpoint_fallback" in kind:
            # A fork can narrow the fallback inherited from an old checkpoint. A saved
            # journal can never introduce a fallback or loosen the original one.
            fork = kind["checkpoint_fallback"]
            if fork is None:
                before_sandbox = None
            elif (
                before_sandbox is None
                or not _sandboxed(kind["enforcement"])
                or not isinstance(fork, dict)
                or set(fork) != {"approval", "enforcement"}
                or not isinstance(fork["approval"], str)
                or fork["approval"] not in APPROVAL_RANKS
                or not _flat(fork["enforcement"])
                or _sandboxed(fork["enforcement"])
            ):
                raise invalid("Session has a damaged checkpoint sandbox fallback")
            else:
                before_sandbox = {
                    "approval": min(
                        before_sandbox["approval"], fork["approval"], key=APPROVAL_RANKS.get
                    ),
                    "enforcement": stricter_isolation(
                        before_sandbox["enforcement"], fork["enforcement"]
                    ),
                    "from_start": False,
                }
        recorded = {
            "approval": kind["approval"],
            "enforcement": kind["enforcement"],
            "from_start": False,
        }
    return recorded, before_sandbox


def hold_fork_to_source(config: dict, source: list[dict]) -> None:
    """Never let a fork ask less or isolate less than its source session does now.

    ``config`` comes from resumed_config for the fork's prefix, so it holds the
    setting the session had when that task ended. ``source`` is the whole journal
    of the session being forked: the user may have switched since, for example
    back to Ask after the last finished task. The fork takes the stricter of the
    two, and one line says so when the session's current setting decided it.
    """
    now, now_before = recorded_policy(source)
    ranks = APPROVAL_RANKS
    approval = min(config["approval"], now["approval"], key=ranks.get)
    enforcement = stricter_isolation(config["enforcement"], now["enforcement"])
    if approval != config["approval"] and not _sandboxed(enforcement):
        config.setdefault("warnings", []).append(
            f"The session was on {APPROVAL_WORDS[config['approval']]} after this task and is "
            f"on {APPROVAL_WORDS[now['approval']]} now; using {APPROVAL_WORDS[approval]}"
        )
    if enforcement != config["enforcement"]:
        config.setdefault("warnings", []).append(
            f"The session used {isolation_words(config['enforcement'])} after this task and "
            f"uses {isolation_words(now['enforcement'])} now; using {isolation_words(enforcement)}"
        )
    config["approval"], config["enforcement"] = approval, enforcement
    if "ask_approval" in config:
        config["ask_approval"] = min(
            config["ask_approval"],
            ask_approval(now["approval"], config.get("approval_written")),
            key=ranks.get,
        )
    if not _sandboxed(enforcement):
        # Not in the sandbox: nothing to fall back from.
        config.pop("sandbox_fallback", None)
    elif now_before is not None:
        # Still in the sandbox: what a failed self-check leads to is held the same way.
        fallback = config.get("sandbox_fallback")
        if fallback is not None:
            fallback["approval"] = min(
                fallback["approval"],
                ask_approval(now_before["approval"], config.get("approval_written")),
                key=ranks.get,
            )
            fallback["enforcement"] = stricter_isolation(
                fallback["enforcement"], now_before["enforcement"]
            )
            if fallback["enforcement"] == enforcement:
                config.pop("sandbox_fallback")
    validate(config)


@dataclass(frozen=True)
class TimelineTransport:
    """An explicitly selected live connection. Only the environment variable's name is kept."""

    provider: str
    endpoint: str
    recorded_endpoint: str
    api_key_env: str

    @classmethod
    def from_session(cls, args, runtime):
        if not args.endpoint or not args.api_key_env or runtime is None:
            return None
        active = runtime.config["model"]
        provider = active["provider"]
        endpoint = check_base_url(args.endpoint)
        if (
            (args.provider and args.provider != provider)
            or effective_endpoint(active) != endpoint
            or runtime.config.get("api_key_env") != args.api_key_env
        ):
            return None
        for event in reversed(runtime.session.events):
            kind = event["kind"]
            if kind["type"] == "model_changed":
                recorded = kind["to"]
                break
            if kind["type"] == "session_started":
                recorded = kind["model"]
                break
        else:
            return None
        if recorded.get("provider") != provider:
            return None
        before = effective_endpoint(recorded)
        if not before:
            return None
        if before != endpoint:
            # A restarted local bridge can choose a new port. Match the exact
            # recorded origin of the fork before routing it to the explicit live URL.
            old, new = urlsplit(before), urlsplit(endpoint)
            if not (
                old.hostname == new.hostname
                and is_loopback(new.hostname)
                and old.scheme == new.scheme
                and old.path == new.path
                and old.port
                and new.port
            ):
                return None
        return cls(provider, endpoint, before, args.api_key_env)

    def applies_to(self, model):
        return model["provider"] == self.provider and effective_endpoint(model) in {
            self.endpoint,
            self.recorded_endpoint,
        }


def resumed_config(
    args,
    workspace: Path,
    events: list[dict],
    *,
    loader=load_config,
    home: Path | None = None,
    timeline_transport: TimelineTransport | None = None,
) -> dict:
    if args.sandbox is not None:
        raise invalid(
            "A resumed session keeps its saved isolation; start a new session to change it"
        )
    saved = events[0]["kind"]
    if saved.get("type") != "session_started" or saved.get("workspace") != str(workspace):
        raise invalid("Session does not belong to this workspace")
    config = loader(
        workspace, trust_project=args.trust_project, **({"home": home} if home is not None else {})
    )
    configured = copy.deepcopy(config["model"])
    # A model chosen during the session with /model replaces the one it started with.
    switched = [event["kind"]["to"] for event in events if event["kind"]["type"] == "model_changed"]
    prices = saved.get("limits", {}).get("prices") if isinstance(saved.get("limits"), dict) else {}
    if (
        not all(_saved_model(model) for model in (saved.get("model"), *switched))
        or not isinstance(saved.get("limits", {}), dict)
        or prices is not None
        and not _flat(prices)
    ):
        raise invalid("Session has a damaged model or limits setting; it cannot be resumed")
    config["model"] = copy.deepcopy(switched[-1] if switched else saved["model"])
    if timeline_transport is not None and timeline_transport.applies_to(config["model"]):
        args = copy.copy(args)
        args.endpoint = timeline_transport.endpoint
        args.api_key_env = timeline_transport.api_key_env
    providers = config.get("providers", {})
    reference = split_reference(args.model, providers) if args.model is not None else None
    if reference and (args.provider or args.endpoint or args.api_key_env):
        raise invalid(
            f'--model {args.model} selects provider "{reference[0]}" with the endpoint and key '
            "variable declared for it; do not combine it with --provider, --endpoint or "
            "--api-key-env"
        )
    if args.provider and args.provider != config["model"]["provider"]:
        config["model"]["provider"] = args.provider
        config["model"].pop("endpoint", None)
    if args.endpoint is not None:
        config["model"]["endpoint"] = args.endpoint
    if args.model is not None:
        if reference is None:
            check_server_name(args.model, providers, "--model", None, config)
        choose_model(config, args.model)
    declared = providers.get(config["model"]["provider"])
    if declared is not None:
        _check_declared_endpoint(config["model"], declared)
    if (
        switched
        or config["model"]["provider"] != configured["provider"]
        or effective_endpoint(config["model"]) != effective_endpoint(configured)
    ):
        # A switch during the session ended the configured roles, as it does live.
        config["model_roles"] = {}
    if args.api_key_env is not None:
        config["api_key_env"] = args.api_key_env
    elif config["model"]["provider"] != configured["provider"] or effective_endpoint(
        config["model"]
    ) != effective_endpoint(configured):
        config.pop("api_key_env", None)
        provider = config["model"]["provider"]
        if (
            declared is None
            and provider in {"anthropic", "openai"}
            and effective_endpoint(config["model"]) != default_endpoint(provider)
        ):
            raise invalid(
                "The session provider and endpoint differ from your configuration; set provider, endpoint and api_key_env for this host before resuming"
            )
    # The approval and isolation of the last switch between Ask and Auto, else the
    # session's start. Never ask less often or isolate less than that, nor than the
    # user's configuration asks: the session file alone cannot widen either.
    recorded, before = recorded_policy(events)
    said = "started with" if recorded["from_start"] else "was last set to"
    ranks = APPROVAL_RANKS
    # Only an approval written in a configuration file holds the session to it; the
    # built-in default does not, so a session that was on Auto resumes on Auto.
    configured = config.get("approval_written")
    floor = [recorded["approval"], *([configured] if configured else [])]
    required_approval = min(floor, key=ranks.get)
    if args.approval and ranks[args.approval] > ranks[required_approval]:
        raise invalid(
            f"--approval {args.approval} would ask less than this session's {required_approval} setting; start a new session to change it"
        )
    config["approval"] = min((*floor, args.approval or "auto"), key=ranks.get)
    # Never isolate less than the session last did, nor than the configuration: a
    # session that ran in the sandbox resumes in Sandbox mode, whatever its approval.
    configured_isolation = config["enforcement"]
    used = stricter_isolation(recorded["enforcement"], configured_isolation)
    if config["approval"] not in {recorded["approval"], args.approval} and not _sandboxed(used):
        config.setdefault("warnings", []).append(
            f"This session {said} {APPROVAL_WORDS[recorded['approval']]}; your configuration "
            f"asks for {APPROVAL_WORDS[configured]}; using {APPROVAL_WORDS[config['approval']]}"
        )
    mode = saved["mode"]
    for event in events:
        if event["kind"]["type"] == "mode_changed":
            mode = event["kind"]["to"]
    config["mode"] = mode
    # Strict mode follows the session's last switch (/strict); without one, it is
    # on when the session started strict or the configuration or --strict says so.
    switches = [
        event["kind"]["strict"]
        for event in events
        if event["kind"]["type"] == "policy_changed"
        and isinstance(event["kind"].get("strict"), bool)
    ]
    if switches:
        config["strict"] = switches[-1]
    else:
        config["strict"] = bool(config.get("strict") or saved.get("strict") is True)
    if getattr(args, "strict", False):
        config["strict"] = True
    if used != recorded["enforcement"]:
        config.setdefault("warnings", []).append(
            f"This session {said} {isolation_words(recorded['enforcement'])}; your "
            f"configuration asks for {isolation_words(configured_isolation)}; using "
            f"{isolation_words(used)}"
        )
    config["enforcement"] = used
    if config["approval"] == "auto":
        # How /ask asks in a session resumed on Auto or in the sandbox: as the session
        # last asked on Ask, held to the configuration.
        asked = [
            event["kind"]["approval"]
            for event in events
            if event["kind"]["type"] in {"session_started", "policy_changed"}
            and event["kind"].get("approval") in {"always", "remember"}
        ]
        if asked:
            config["ask_approval"] = min((asked[-1], *floor[1:]), key=ranks.get)
    if before is not None:
        # The setting from before the session switched into the sandbox, on Ask and held
        # to the same rules. When the sandbox fails its self-check now, open_runtime
        # continues with it; a JSON run cannot answer questions, so it stops instead.
        fallback = {
            "approval": min(
                (ask_approval(before["approval"], configured), *floor[1:], args.approval or "auto"),
                key=ranks.get,
            ),
            "enforcement": stricter_isolation(before["enforcement"], configured_isolation),
        }
        if fallback["enforcement"] != used and not getattr(args, "json", False):
            validate({**copy.deepcopy(config), **copy.deepcopy(fallback)})
            config["sandbox_fallback"] = fallback
    for key, value in saved.get("limits", {}).items():
        current = config["limits"].get(key)
        if type(value) in (int, float) and type(current) in (int, float):
            config["limits"][key] = min(value, current)
        elif key == "max_spend_usd" and value is not None:
            config["limits"][key] = value
    config["limits"]["compact_for"] = saved.get("limits", {}).get("compact_for", "window")
    if saved.get("limits", {}).get("prices") is not None:
        config["limits"]["prices"] = copy.deepcopy(saved["limits"]["prices"])
    else:
        config["limits"].pop("prices", None)
    validate(config)
    note_old_options(args, config)
    return config
