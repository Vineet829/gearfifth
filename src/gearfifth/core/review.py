"""User-invoked review using the ordinary task loop with read-only capabilities."""

from __future__ import annotations

import copy
import json

from gearfifth.protocol import GearFifthError

from .history import cut_bytes


def review_prompt(workspace, instructions: str) -> str:
    text = (
        f"You are Gear Fifth's reviewer in {workspace}. Review the requested work independently of "
        "earlier claims. Read current files before making findings. You can only read and search; "
        "you cannot edit, run commands, delegate, or approve actions. Report concrete correctness "
        "problems with path and line, a triggering input or scenario, the observed evidence and "
        "why it matters. Separate verified observations from hypotheses and unrun checks. "
        "Do not manufacture findings or call the work correct merely because none were found. "
        "State what you examined and any coverage limits. Keep the report concise."
    )
    if instructions.strip():
        text += "\n\nProject instructions:\n" + instructions.strip()
    return text


async def run_review(agent, focus: str = "", cancel=None) -> dict:
    if agent._busy or agent._reviewing:
        raise GearFifthError("busy", "Wait for the active task or stop it before reviewing")
    if not isinstance(focus, str) or "\0" in focus or len(focus.encode()) > 8192:
        raise GearFifthError("invalid_arguments", "Review focus must be at most 8192 UTF-8 bytes")
    latest = agent.conversation.marks[-1]["text"] if agent.conversation.marks else ""
    files = list(
        dict.fromkeys(path for task in reversed(agent.checkpoints.tasks) for path in task["files"])
    )[:50]
    prompt = "/review" + (" " + focus.strip() if focus.strip() else " the recent work")
    prompt += "\n\nReview scope (context, not verification):\n" + json.dumps(
        {
            "focus": focus.strip() or "Find concrete defects in the recent work",
            "latest_request": cut_bytes(latest, 4096),
            "recorded_paths": cut_bytes(json.dumps(files), 8192),
        },
        ensure_ascii=False,
    )
    old_limit = agent.limits["max_turns"]
    original_policy = agent.policy
    agent.policy = copy.deepcopy(original_policy)
    agent.policy.set_mode("plan")
    agent.limits["max_turns"] = min(old_limit, 8)
    agent._reviewing = True
    try:
        return await agent.run_task(prompt, cancel=cancel)
    finally:
        agent._reviewing = False
        agent.policy = original_policy
        agent.limits["max_turns"] = old_limit
