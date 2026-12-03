"""Derive undo plans from recorded observations, never from model claims.

``tasks`` keeps, per task, the files Gear Fifth's edit tools changed (with their
content hashes before and after) and the saves of the workspace taken before its
commands. ``entries`` lists tasks and restores in the order they happened; the
numbered undo list is drawn from it. What a command changed is read from the
saved workspace states (``workspace_saves``); this class only records which save
belongs to which command.
"""

UNKNOWN = object()


class Checkpoints:
    def __init__(self, events: list[dict] = ()) -> None:
        self.tasks = []
        self.entries = []
        # The live undo object, attached on first use by an agent (see core.undo).
        self.live = None
        for event in events:
            self.observe(event)

    def observe(self, event: dict) -> None:
        kind = event["kind"]
        if kind["type"] == "user_message":
            task = {
                "kind": "task",
                "seq": event["seq"],
                "title": _title(kind.get("text", "")),
                "files": {},
                "running": {},
                "commands": 0,
                "restored": set(),
                "saves": {},
                "background": 0,
            }
            self.tasks.append(task)
            self.entries.append(task)
        elif kind["type"] == "files_restored":
            for task in self.tasks:
                if task["seq"] == kind["task"]:
                    task["restored"].update(kind["files"])
            if "complete" in kind:
                # A restore written by this version: it goes back to before entry
                # ``task``, and ``saved`` names the saved record of what it changed.
                self.entries.append(
                    {
                        "kind": "restore",
                        "seq": event["seq"],
                        "target": kind["task"],
                        "save": kind.get("saved"),
                        "complete": kind["complete"],
                        "selected_file": kind.get("selected_file"),
                        "files": list(kind["files"]),
                        "count": kind.get("count", len(kind["files"])),
                    }
                )
        elif self.tasks:
            task = self.tasks[-1]
            if kind["type"] == "checkpoint_saved":
                if "workspace" in kind:
                    # The workspace was saved before this command (None: the save was
                    # skipped, so what the command changes cannot be undone); see core.undo.
                    task["saves"][kind["call_id"]] = {
                        "save": kind["workspace"],
                        "seq": event["seq"],
                        "finished": None,
                    }
                states = []
                for file in kind["files"]:
                    change = task["files"].setdefault(
                        file["path"],
                        {
                            "path": file["path"],
                            "before": file["before"],
                            "after": file["before"],
                            "first": event["seq"],
                            "last": event["seq"],
                        },
                    )
                    if len(kind["files"]) > 1:
                        change["grouped"] = True
                    if change["after"] != file["before"]:
                        # A user or another tool changed this file between two edits.
                        # Keep this evidence on replay as well as in a live session.
                        change.setdefault("edit_gaps", []).append(
                            (change["last"], event["seq"], change["after"], file["before"])
                        )
                    states.append((file["path"], change["after"]))
                    change["after"] = UNKNOWN
                task["running"][kind["call_id"]] = states
            elif kind["type"] == "tool_started" and "execute" in kind["effects"]:
                task["commands"] += 1
                task["background"] += "background" in kind["effects"]
            elif kind["type"] == "tool_finished":
                result = kind["result"]
                if result["call_id"] in task["saves"]:
                    task["saves"][result["call_id"]]["finished"] = event["seq"]
                unchanged = (
                    result["status"] == "failed"
                    and (result.get("error") or {}).get("side_effect", "none") == "none"
                )
                observations = {item["path"]: item["sha256"] for item in result.get("observed", [])}
                for path, earlier in task["running"].pop(result["call_id"], []):
                    task["files"][path]["after"] = observations.get(
                        path, earlier if unchanged else UNKNOWN
                    )
                    task["files"][path]["last"] = event["seq"]
        if self.live is not None:
            self.live.observe(event)

    @staticmethod
    def remaining(task: dict) -> list[dict]:
        return [
            change
            for change in task["files"].values()
            if change["path"] not in task["restored"] and change["after"] != change["before"]
        ]

    def plan(self) -> dict | None:
        """The latest task with edit-tool changes not yet restored (edit records only)."""
        for index in range(len(self.tasks) - 1, -1, -1):
            task = self.tasks[index]
            files = self.remaining(task)
            if files:
                return {
                    "task": task["seq"],
                    "files": [dict(file) for file in files],
                    "commands": sum(item["commands"] for item in self.tasks[index:]),
                }
        return None

    def not_undone(self, task_id: int) -> int:
        return sum(len(self.remaining(task)) for task in self.tasks if task["seq"] == task_id)

    # The live undo object does the work; these keep the agent's calls short.

    def attach(self, agent):
        if self.live is None:
            from .undo import Undo

            self.live = Undo(agent, self)
        return self.live

    async def before_command(self, agent, action: dict) -> None:
        """Save the workspace before a command that can change files runs."""
        await self.attach(agent).before_command(action)

    async def coverage(self, agent, action: dict):
        """Whether undo will cover a prepared action; see core.undo.Undo.coverage."""
        return await self.attach(agent).coverage(action)

    async def restorable(self, agent, action: dict):
        """A check of which paths undo can put back for this action, or None."""
        return await self.attach(agent).restorable_for(action)


def _title(text: str) -> str:
    line = next((line.strip() for line in text.splitlines() if line.strip()), "")
    return line if len(line) <= 60 else line[:59].rstrip() + "…"
