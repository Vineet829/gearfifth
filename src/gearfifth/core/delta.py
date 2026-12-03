"""Bounded lossless reuse of tool results; full outputs remain in the log."""

from __future__ import annotations


def line_diff(old: list[str], new: list[str], max_edits: int = 400) -> list[tuple] | None:
    """Myers shortest edit script, bounded by edit distance and 20,000 lines."""
    if max(len(old), len(new)) > 20000 or abs(len(old) - len(new)) > max_edits:
        return None
    frontier = {1: 0}
    trace = []
    for distance in range(max_edits + 1):
        trace.append(frontier.copy())
        for diagonal in range(-distance, distance + 1, 2):
            if diagonal == -distance or (
                diagonal != distance
                and frontier.get(diagonal - 1, -1) < frontier.get(diagonal + 1, -1)
            ):
                x = frontier.get(diagonal + 1, 0)
            else:
                x = frontier.get(diagonal - 1, 0) + 1
            y = x - diagonal
            while x < len(old) and y < len(new) and old[x] == new[y]:
                x, y = x + 1, y + 1
            frontier[diagonal] = x
            if x >= len(old) and y >= len(new):
                operations = []
                for depth in range(distance, -1, -1):
                    previous = trace[depth]
                    diagonal = x - y
                    if diagonal == -depth or (
                        diagonal != depth
                        and previous.get(diagonal - 1, -1) < previous.get(diagonal + 1, -1)
                    ):
                        previous_diagonal = diagonal + 1
                    else:
                        previous_diagonal = diagonal - 1
                    previous_x = previous.get(previous_diagonal, 0)
                    previous_y = previous_x - previous_diagonal
                    while x > previous_x and y > previous_y:
                        x, y = x - 1, y - 1
                        operations.append(("equal", x, y))
                    if depth:
                        if x == previous_x:
                            y -= 1
                            operations.append(("insert", x, y))
                        else:
                            x -= 1
                            operations.append(("delete", x, y))
                operations.reverse()
                start = 0
                while start < len(operations):
                    if operations[start][0] == "equal":
                        start += 1
                        continue
                    end = start + 1
                    while end < len(operations) and operations[end][0] != "equal":
                        end += 1
                    operations[start:end] = sorted(
                        operations[start:end], key=lambda op: op[0] == "insert"
                    )
                    start = end
                return operations
    return None


def condensed(base_id: str, base: str, new: str) -> str | None:
    if len(new.encode()) < 256:
        return None
    if base == new:
        count = new.count("\n") + int(bool(new) and not new.endswith("\n"))
        return f"[Same output as call {base_id} above ({count} lines); not repeated.]"
    if len(new.encode()) < 1024:
        return None

    def split_lines(text: str) -> list[str]:
        parts = text.split("\n")
        return [part + "\n" for part in parts[:-1]] + ([parts[-1]] if parts[-1] else [])

    old_lines, new_lines = split_lines(base), split_lines(new)
    most_changed = max(len(old_lines), len(new_lines)) // 4
    operations = line_diff(old_lines, new_lines, min(400, most_changed * 2))
    if operations is None:
        return None
    if (
        max(
            sum(kind == "delete" for kind, _, _ in operations),
            sum(kind == "insert" for kind, _, _ in operations),
        )
        > most_changed
    ):
        return None
    # Diffs are rendered from our bounded script; SequenceMatcher's quadratic search
    # is not used on model-controlled tool output.
    changed = [i for i, operation in enumerate(operations) if operation[0] != "equal"]
    if not changed:
        return None
    groups = []
    for index in changed:
        start, end = max(0, index - 2), min(len(operations), index + 3)
        if groups and start <= groups[-1][1]:
            groups[-1][1] = end
        else:
            groups.append([start, end])
    lines = [
        f'[Output of call {base_id} above with these changes ("-" line removed, "+" line added); all other lines are the same:]\n'
    ]
    for start, end in groups:
        group = operations[start:end]
        old_count = sum(kind != "insert" for kind, _, _ in group)
        new_count = sum(kind != "delete" for kind, _, _ in group)
        old_start, new_start = group[0][1], group[0][2]
        lines.append(
            f"@@ -{old_start + bool(old_count)},{old_count} +{new_start + bool(new_count)},{new_count} @@\n"
        )
        for kind, x, y in group:
            text = old_lines[x] if kind == "delete" else new_lines[y]
            lines.append({"equal": " ", "delete": "-", "insert": "+"}[kind] + text)
            if not text.endswith("\n"):
                lines.append("\n\\ No newline at end of file\n")
    result = "".join(lines)
    return result if len(result.encode()) * 2 <= len(new.encode()) else None
