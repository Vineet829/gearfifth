"""Navigation shared by both renderers. Insertion order is also keyboard order."""

import re

from .activity import name_of
from .signs import FENCE_TRIGGERS

WORK_TABS = {
    "activity": "Activity",
    "changes": "Changes",
}
WORK_VIEWS = tuple(WORK_TABS)
# Detail views share Activity's tab and return to its steps.
ACTIVITY_DETAILS = ("plan", "timelines", "jobs")
WORK_DESTINATIONS = (*WORK_VIEWS, *ACTIVITY_DETAILS)
ACTIVITY_PAGES = ("steps", "timelines", "rules")
ACTIVITY_SECTIONS = ("chapters", "rules", "history", "prompt")


def work_tab(view):
    return "activity" if view in ACTIVITY_DETAILS else view


def remembered_view(view):
    """Transient detail views reopen at the Activity feed."""
    return view if view in (*WORK_VIEWS, "timelines") else "activity"


# Events folded into the step that produced them in the condensed view.
QUIET = (
    "Task started",
    "Task completed",
    "Saved checkpoint",
    "Loaded project instructions",
    "Recalled session memory",
    "Applied your guidance",
    "Applied a team message",
    "Shortened tool result",
    "Updated test-driven development progress",
    "Reset model history",
    "Changed hold rules",
    "Updated project memory",
    "Changed automatic memory",
    "Changed team settings",
)


def _role(step):
    return re.sub(r"^task:\d+:", "", step.key).split(":", 1)[0]


def in_steps(step):
    """Whether a single row belongs in Steps, before grouping related records."""
    # Progress is pinned in Activity. Keep every revision in Everything and search.
    if step.text == "Updated plan" and not step.running and step.mark in ("", "passed"):
        return False
    if step.text in ("Task started", "Task completed") or step.kind == "you":
        return True
    if step.text in QUIET:
        return False
    role = _role(step)
    if role == "model":
        # The chat already shows the wait. Keep live streaming activity and
        # finished outcomes in the step list.
        if step.running:
            return step.text == "Writing a response"
        return bool(step.mark) or not re.match(r"^Model requested |^\w+ request$", step.text)
    if role in ("call", "helper") and step.running and step.right in ("queued", "proposed"):
        return False
    return True


def activity_steps(steps):
    return grouped_steps(steps)[0]


def grouped_steps(steps):
    """Return visible steps and the related events shown in their details."""
    # A call ID can be reused. Only fold the exact launch receipt tied to the job.
    launches = {
        (row.job_launch_seq, row.step_ids)
        for row in steps
        if row.job_id and row.job_launch_seq is not None
    }
    selected = tuple(
        step
        for step in steps
        if in_steps(step)
        and not (
            step.operation
            and step.operation.name == "background"
            and not step.job_id
            and (step.result_seq, step.step_ids) in launches
        )
    )

    # Call IDs may be reused. If the link is ambiguous, leave both rows visible.
    approvals = [
        s for s in selected if s.kind == "you" and len(s.step_ids) == 1 and _role(s) == "approval"
    ]
    hooks = [
        step
        for step in selected
        if _role(step) == "hook" and not step.mark and not step.running and len(step.step_ids) == 1
    ]
    if not approvals and not hooks:
        return selected, {}
    calls = {}
    for step in steps:
        if len(step.step_ids) == 1 and _role(step) == "call":
            calls.setdefault(step.step_ids[0], []).append(step)
    shown = {s.key for s in selected}
    receipts = {}
    hidden = set()
    for receipt in approvals:
        if receipt.running or not receipt.phases:
            continue
        matches = calls.get(receipt.step_ids[0], ())
        if len(matches) != 1 or matches[0].key not in shown:
            continue
        call = matches[0]
        approved = receipt.right == "approved" and not receipt.mark
        declined = (
            receipt.right == "declined"
            and receipt.mark == "refused"
            and call.mark == "refused"
            and not call.running
        )
        if not (approved or declined):
            continue
        if call.key.partition("call:")[0] != receipt.key.partition("approval:")[0]:
            continue
        receipts.setdefault(call.key, []).append(receipt)
        hidden.add(receipt.key)
    for hook in hooks:
        matches = calls.get(hook.step_ids[0], ())
        if len(matches) == 1 and matches[0].key in shown:
            receipts.setdefault(matches[0].key, []).append(hook)
            hidden.add(hook.key)
    return tuple(step for step in selected if step.key not in hidden), receipts


def option_heading(kind: str) -> str:
    if kind == "fence":
        return "Fence · pause at this level or higher"
    if kind == "watch":
        return "Watches · notify only"
    return "Stop points · pause the task"


def rule_choices(command: str, path: str, watching: bool):
    """A fixed menu of stop points and watches, tailored to the selected step."""
    if watching:
        if command:
            values = (
                ("passes", "passes"),
                ("fails", "fails"),
                ("ends", "ends"),
                ("runs longer than usual", "past_usual"),
            )
            options = [(f"{command} {words}", "watch", command, value) for words, value in values]
        elif path:
            name = name_of(path)
            options = [
                (f"{name} is read or changed", "watch", path, None),
                (f"{name} is read", "watch", path, "read"),
                (f"{name} changes", "watch", path, "changed"),
            ]
        else:
            return []
    else:
        options = []
        if command:
            options += [
                (f"before {command} runs again", "command_again", command, None),
                (f"when {command} fails 2 times", "fails", command, 2),
            ]
        if path:
            folder = path.rpartition("/")[0]
            options.append((f"before any change to {name_of(path)}", "change_file", path, None))
            if folder:
                options.append((f"before any change in {folder}/", "change_folder", folder, None))
        options += [
            ("before the next command", "next_command", "", None),
            ("when a test run fails 2 times", "fails", "", 2),
            ("when it is slipping", "sign", "slipping", None),
            ("when it goes in circles", "sign", "circles", None),
            ("before something new", "new", "", None),
            ("before it finishes", "before_end", "", None),
        ]
        options.extend(
            (trigger[0].upper() + trigger[1:], "fence", boundary, None)
            for boundary, trigger in FENCE_TRIGGERS.items()
        )
    return options
