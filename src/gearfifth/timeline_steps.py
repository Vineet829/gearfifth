"""Match completed Activity steps to the immutable checkpoints on their own branch."""

from __future__ import annotations


def step_range(step):
    """A job-store timestamp or an unfinished tool has no durable completion yet."""
    if step.running or step.job_id:
        return None
    end = step.result_seq or step.seq
    if type(end) is not int or end <= 0:
        return None
    saved = [p.seq for p in step.phases if type(p.seq) is int and p.seq > 0]
    return min([end, *saved]), max([end, *saved])


def step_checkpoints(graph, first, last):
    """Return the last point before the step started and the first point covering its result."""
    if type(first) is not int or type(last) is not int or not 0 < first <= last:
        raise ValueError("Choose a completed step from this session")
    after = before = None
    for node in _lineage(graph):
        if node["seq"] >= last:
            after = node["id"]
        if node["seq"] < first:
            before = node["id"]
            break
    return {"before": before, "after": after}


def _lineage(graph):
    # Sibling branches can reuse the same journal sequence for different work.
    nodes = {node["id"]: node for node in graph["nodes"]}
    head = next((h["node"] for h in graph["heads"] if h["session"] == graph["current"]), None)
    while head in nodes:
        node = nodes[head]
        yield node
        head = node["parent"]


def prompt_checkpoints(graph, events):
    """Pair each user prompt with its exact saved turn end, including inherited history."""
    from .presentation import sanitize
    from .providers.common import redact_records

    points = {node["seq"]: node["id"] for node in _lineage(graph)}
    prompts = []
    pending = None
    for event in events:
        kind = event["kind"]
        name = kind["type"]
        if name == "user_message":
            label = " ".join(sanitize(redact_records(kind.get("text") or "")).split())
            prompts.append((label, None))
            pending = len(prompts) - 1
        elif name == "turn_ended" and pending is not None:
            prompts[pending] = (prompts[pending][0], points.get(event["seq"]))
            pending = None
        elif name in {"session_resumed", "session_forked", "conversation_rewound"}:
            pending = None
    return prompts


def completed_steps(events, lower, upper):
    from .activity import ActivityModel

    # Rebuild the task containing the lower bound so its tool requests and phases
    # use the same labels and identities as the live Activity panel.
    model = ActivityModel()
    start = next(
        (i for i in range(lower - 1, -1, -1) if events[i]["kind"]["type"] == "user_message"), 0
    )
    if start:
        model.feed(events[0])
    for i in range(start, upper):
        model.feed(events[i])
    activity = model.snapshot_for_terminal(events[upper - 1]["ts_ms"])
    groups = [row.timeline for row in activity.earlier]
    groups.append(activity.timeline)
    return tuple(
        step
        for group in groups
        for step in group
        if (span := step_range(step)) and lower < span[1] <= upper
    )
