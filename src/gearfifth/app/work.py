"""Turn runtime inspection replies into the same work rows for either UI."""

from dataclasses import replace

from .diffs import parse_diff
from .text import exact, one_line, shown
from .view_model import ChangedFile, WorkingTree


def _path_label(path: str) -> str:
    # Keep a literal backslash followed by "t" distinct from an escaped tab.
    return one_line(path.replace("\\", "\\\\"))


def unavailable_diff(tree: WorkingTree, path: str | None = None) -> WorkingTree:
    """Mark a failed diff, or all pending diffs after the connection closes."""
    return replace(
        tree,
        files=[
            replace(item, message="Could not read this diff. Refresh to retry.")
            if item.omitted and (path is None or item.source_path == path)
            else item
            for item in tree.files
        ],
    )


def working_tree(result: dict, previous: WorkingTree | None = None, path: str = "") -> WorkingTree:
    rows = []
    for entry in result.get("files", [])[:200] if isinstance(result.get("files"), list) else []:
        if not isinstance(entry, dict) or not isinstance(entry.get("path"), str):
            continue
        area = entry.get("area") if entry.get("area") in {"staged", "unstaged"} else "unstaged"
        letter = entry.get("letter") if entry.get("letter") in set("AMDTU") else "M"
        rows.append(
            ChangedFile(
                path=_path_label(entry["path"]),
                original_path=entry["path"],
                state=one_line(entry.get("status") or ""),
                diff=exact(entry.get("diff") or ""),
                truncated=bool(entry.get("truncated")),
                # A diff left out of the list is read when selected: no note for it.
                message="" if entry.get("omitted") else shown(entry.get("message") or ""),
                added=entry["added"] if type(entry.get("added")) is int else 0,
                removed=entry["removed"] if type(entry.get("removed")) is int else 0,
                area=area,
                letter=letter,
                kind=one_line(entry.get("kind") or "text"),
                omitted=bool(entry.get("omitted")),
            )
        )
    if previous is not None and result.get("repository") is not False:
        # A path can be staged, unstaged or removed while fetching its patch.
        # A single-path reply has its own totals, so apply only the change in counts.
        old = [item for item in previous.files if item.source_path == path]
        fresh = {item.key: item for item in rows if item.source_path == path}
        if not old:
            return previous
        files = []
        for item in previous.files:
            if item.source_path != path:
                files.append(item)
            elif item.key in fresh:
                files.append(fresh.pop(item.key))
        files.extend(fresh.values())
        delta = len(files) - len(previous.files)
        staged = sum(item.area == "staged" for item in files) - sum(
            item.area == "staged" for item in previous.files
        )
        return replace(
            previous,
            files=files,
            staged=max(0, previous.staged + staged),
            unstaged=max(0, previous.unstaged + delta - staged),
            total=max(0, previous.total + delta),
        )
    if result.get("repository") is not True:
        return WorkingTree()
    counts = {
        name: result[name] if type(result.get(name)) is int else 0
        for name in ("staged", "unstaged", "total_files")
    }
    return WorkingTree(
        repository=True,
        branch=one_line(result.get("branch") or ""),
        detached=bool(result.get("detached")),
        commit=one_line(result.get("commit") or ""),
        files=rows,
        staged=counts["staged"],
        unstaged=counts["unstaged"],
        total=counts["total_files"],
        truncated=bool(result.get("truncated")),
    )


def git_moves(before: WorkingTree, after: WorkingTree) -> dict[str, str]:
    """Follow a file across staging areas only when its original row disappeared."""
    keys = {item.key for item in after.files}
    paths = {item.path: item.key for item in after.files}
    return {
        item.key: paths[item.path]
        for item in before.files
        if item.key not in keys and item.path in paths
    }


def session_files(data: dict) -> list[ChangedFile]:
    files = []
    for entry in data.get("files", [])[:50]:
        if not isinstance(entry, dict) or not isinstance(entry.get("path"), str):
            continue
        diff = exact(entry.get("diff") or "")
        parsed = parse_diff(diff) if diff else []
        files.append(
            ChangedFile(
                path=_path_label(entry["path"]),
                original_path=entry["path"],
                state=one_line(entry.get("state") or ""),
                diff=diff,
                truncated=bool(entry.get("truncated")),
                message=shown(entry.get("message") or ""),
                added=sum(item.added for item in parsed),
                removed=sum(item.removed for item in parsed),
            )
        )
    return files


def plan_rows(steps) -> list[dict]:
    plan = []
    for step in steps if isinstance(steps, list) else []:
        if isinstance(step, dict) and isinstance(step.get("text"), str):
            plan.append(
                {
                    "text": one_line(step["text"]),
                    "status": step.get("status")
                    if step.get("status") in ("pending", "in_progress", "done")
                    else "unknown",
                    "owner": one_line(step.get("owner") or ""),
                    **({"id": step["id"]} if isinstance(step.get("id"), str) else {}),
                }
            )
    return plan
