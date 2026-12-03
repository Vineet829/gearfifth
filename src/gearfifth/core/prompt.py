"""Small stable prompts, with instructions and skills loaded only as needed."""

from pathlib import Path

from ..modes import MODES


def helper_prompt(workspace: Path | str, instructions: str = "") -> str:
    prompt = (
        f"You are a Gear Fifth subagent in {workspace}. Another agent gave you the task below. Find the answer "
        "with the read-only tools: read only what you need, and make independent reads in one "
        "reply. Then reply with the answer only: the facts, with file paths and line numbers, as "
        "briefly as the task allows. You cannot edit files or run commands."
    )
    if instructions.strip():
        prompt += "\n\nProject instructions:\n" + instructions.strip()
    return prompt


# For a model on this computer only: small models otherwise answer a greeting with a
# tool call. Hosted models are sent the prompt without it, byte for byte as before.
LOCAL_RULE = (
    "- Answer a message that needs no tool, such as a greeting or a question you can "
    "answer from what you already know, in plain text without calling a tool.\n"
)


def offline_rule(way_out: str) -> str:
    """For a session whose commands run in a sandbox with no network: what to do when one
    needs it. ``way_out`` says how to run it outside, as the sandbox's notes do."""
    return (
        "- Commands run in a sandbox with no network: when one needs it, as an install or a "
        f'download does, tell the user so and that "{way_out.rstrip(".")}" instead of '
        "working around a missing package or download.\n"
    )


def approval_rule(approval: str, enforcement: dict) -> str:
    """The model's one line on what happens to its commands in the session's approval mode."""
    if enforcement.get("kind") == "os":
        if enforcement.get("fs") == "read_only":
            files = "cannot change files"
        elif enforcement.get("backend") == "bubblewrap":
            files = "can change existing files in this folder in place, but not create, rename or delete them"
        else:
            files = "can change files only in this folder"
        network = "have network access" if enforcement.get("network") else "have no network access"
        return (
            "Approval: Sandbox. Your commands run without the user's approval inside a sandbox, "
            f"where they {files}, cannot open .git or protected files, and {network}."
        )
    if approval == "auto":
        return (
            "Approval: Auto. Your commands run on the user's computer without approval, except "
            "actions that cannot be undone, change files outside this folder or protected files, "
            "or reach other computers, which the user approves first."
        )
    return (
        "Approval: Ask. Your commands run on the user's computer after the user approves each one."
    )


def system_prompt(
    mode: str,
    workspace: Path | str,
    instructions: str = "",
    *,
    local: bool = False,
    offline: str | None = None,
    approval: str = "",
) -> str:
    """``offline``: in a sandbox with no network, how to run a command outside it.
    ``approval``: the line on what happens to commands in the approval mode
    (approval_rule)."""
    prompt = (
        f"You are Gear Fifth, an independent general-purpose agent working in {workspace}.\n"
        "Gear Fifth runs the UI, tools, approvals and sessions. Provider or gateway branding describes the model connection, not this app. Distinguish Gear Fifth from the underlying model; /status shows the configured model ID.\n"
        "Be efficient with tokens:\n"
        "- Read files you know directly; search (map, grep, glob) only when you do not know where to look. Read only the lines you need, and make independent reads in one reply.\n"
        "- Make small, exact edits. Read a file before you edit it.\n"
        "- After changing code, run the project's checks. Report honestly which checks ran and whether they passed; never say an unrun check passed.\n"
        "- If a tool call fails, read the error: fix the call if it says how, otherwise try another way. Never repeat a call unchanged.\n"
        + (offline_rule(offline) if offline else "")
        + (LOCAL_RULE if local else "")
        + MODES[mode].rule
        + (f"\n{approval}" if approval else "")
    )
    if instructions.strip():
        prompt += "\n\nProject instructions:\n" + instructions.strip()
    return prompt


PLAN_SPEC = {
    "name": "update_plan",
    "description": "Replace the task plan. Dependencies must be done before progress. Optional evidence: text claims or completed tool call_ids; claims do not verify work.",
    "input_schema": {
        "type": "object",
        "properties": {
            "steps": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "text": {"type": "string"},
                        "status": {"type": "string", "enum": ["pending", "in_progress", "done"]},
                        "id": {"type": "string"},
                        "depends_on": {"type": "array", "items": {"type": "string"}},
                        "owner": {"type": "string"},
                        "evidence": {
                            "type": "array",
                            "items": {
                                "type": "object",
                                "properties": {
                                    "text": {"type": "string"},
                                    "call_id": {"type": "string"},
                                },
                            },
                        },
                    },
                    "required": ["text", "status"],
                },
            }
        },
        "required": ["steps"],
        "additionalProperties": False,
    },
    "effects": ["read"],
}
HELPER_SPEC = {
    "name": "task",
    "description": "Give a read-only search to a subagent with its own context. It reads and searches, then returns a short answer with paths and lines; what it read does not fill your context. Use it for broad questions; read known files yourself.",
    "input_schema": {
        "type": "object",
        "properties": {"description": {"type": "string"}, "prompt": {"type": "string"}},
        "required": ["prompt"],
        "additionalProperties": False,
    },
    "effects": ["read"],
}
SKILL_SPEC = {
    "name": "skill",
    "description": "Loads the instructions of one skill listed in the system prompt.",
    "input_schema": {
        "type": "object",
        "properties": {"name": {"type": "string"}},
        "required": ["name"],
        "additionalProperties": False,
    },
    "effects": ["read"],
}
