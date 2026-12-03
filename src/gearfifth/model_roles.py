"""Explicit model choices per role.

A role's model is a model ID on the session's provider, or a ``provider/model``
reference to another provider the user declared under ``[providers]``. A role
never names an endpoint or a key variable itself.
"""

from __future__ import annotations

import copy
import inspect

from .modes import MODES
from .protocol import GearFifthError
from .providers.common import EFFORT_LEVELS
from .providers.registry import (
    choose_model,
    describe_selection,
    finish_selection,
    resolve_connection,
)

ROLES = frozenset({"planner", "editor", "subagent", "team", "reviewer"})
# The roles of read-only subagents and of subagents in a team, as Gear Fifth 0.3.0 named
# them: still read, in a setting and in a saved session's model_usage records.
FORMER_ROLES = {"helper": "subagent", "worker": "team"}


def role_for_mode(mode: str) -> str:
    return MODES[mode].role if mode in MODES else "editor"


def _role_choice(config: dict, model: str) -> dict:
    """A copy of the configuration with ``model`` selected as a role would select it."""
    chosen = copy.deepcopy(config)
    choose_model(chosen, model)
    finish_selection(chosen)
    chosen["model_roles"] = {}
    return chosen


def selected_model(config: dict, role: str | None = None) -> dict:
    """Provider, model and effort a role uses, for status lines; reads no variable."""
    role = role or role_for_mode(config["mode"])
    options = config.get("model_roles", {}).get(role, {})
    chosen = config
    if "model" in options:
        chosen = {
            "model": copy.deepcopy(config["model"]),
            "providers": config.get("providers", {}),
        }
        choose_model(chosen, options["model"])
    effort = (
        options.get("effort") or config.get("effort") or describe_selection(chosen).get("effort")
    )
    return {
        "provider": chosen["model"]["provider"],
        "model": chosen["model"]["model"],
        **({"effort": effort} if effort is not None else {}),
    }


def role_servers(config: dict) -> dict:
    """What /models shows: the default model and each role's, with the server and the
    address its requests go to, resolved as the session resolves them; no I/O."""

    def where(chosen: dict) -> dict:
        try:
            connection = resolve_connection(chosen)
        except GearFifthError as error:
            return {"server": None, "problem": error.message}
        return {"server": connection.provider, "endpoint": connection.endpoint}

    roles = {}
    for role, options in sorted(config.get("model_roles", {}).items()):
        try:
            chosen = _role_choice(config, options["model"])
        except GearFifthError as error:
            roles[role] = {**options, "server": None, "problem": error.message}
            continue
        roles[role] = {**options, **where(chosen)}
    return {"default": {"model": config["model"]["model"], **where(config)}, "roles": roles}


def model_roles(value: dict) -> dict:
    """Checked as written; a former role name is kept under its new name."""
    former = {
        old for old, new in FORMER_ROLES.items() if not isinstance(value, dict) or new not in value
    }
    if not isinstance(value, dict) or set(value) - ROLES - former:
        raise GearFifthError(
            "invalid_arguments",
            "Unknown model role; use planner, editor, subagent, team or reviewer",
        )
    for role, options in value.items():
        if (
            not isinstance(options, dict)
            or set(options) - {"model", "effort"}
            or "model" not in options
        ):
            raise GearFifthError(
                "invalid_arguments", f"model_roles.{role} requires model and optional effort"
            )
        model = options["model"]
        if (
            not isinstance(model, str)
            or not model.strip()
            or len(model.encode()) > 256
            or any(ord(char) < 32 for char in model)
        ):
            raise GearFifthError(
                "invalid_arguments",
                f"model_roles.{role}.model must be a nonempty model ID (up to 256 bytes)",
            )
        if "effort" in options and options["effort"] not in EFFORT_LEVELS:
            raise GearFifthError("invalid_arguments", f"Invalid effort for model role {role}")
    return {FORMER_ROLES.get(role, role): copy.deepcopy(options) for role, options in value.items()}


class RoleProviders:
    """Cache adapters, not answers. A role never changes tools or permissions."""

    def __init__(self, primary, config: dict, factory):
        self.primary, self.config, self.factory = primary, copy.deepcopy(config), factory
        self.roles = model_roles(config.get("model_roles", {}))
        self.providers = {}

    def info(self):
        return self.primary.info()

    def capabilities(self):
        return self.primary.capabilities()

    def settings(self, role: str) -> dict:
        if role not in self.roles:
            result = copy.deepcopy(self.config)
            result["model_roles"] = {}
            return result
        result = _role_choice(self.config, self.roles[role]["model"])
        if "effort" in self.roles[role]:
            result["effort"] = self.roles[role]["effort"]
        return result

    def fresh(self, role: str):
        settings = self.settings(role)
        return self.factory(settings, effort=settings.get("effort"))

    def for_role(self, role: str):
        if role not in self.roles:
            return self.primary
        if role not in self.providers:
            self.providers[role] = self.fresh(role)
        return self.providers[role]

    async def close(self):
        seen, errors = set(), []
        for provider in [*self.providers.values(), self.primary]:
            if id(provider) in seen:
                continue
            seen.add(id(provider))
            close = getattr(provider, "aclose", None) or getattr(provider, "close", None)
            if close:
                try:
                    result = close()
                    if inspect.isawaitable(result):
                        await result
                except Exception as error:
                    errors.append(error)
        if errors:
            raise errors[0]
