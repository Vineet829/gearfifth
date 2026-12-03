"""Load folder guidance at first use and re-load it after context removal."""

from pathlib import Path

from gearfifth.instructions import load_folder_instructions


class Guidance:
    def __init__(
        self, workspace: Path, max_bytes: int, startup: list[dict], events: list[dict]
    ) -> None:
        self.workspace = workspace
        self.max_bytes = max_bytes
        self.startup_bytes = sum(source["bytes"] for source in startup)
        self.loaded: dict[str, tuple[int | None, dict]] = {}
        # Folders whose instructions were given at the start: the workspace's, and
        # the folder your own file is in when it links into the workspace.
        self.empty: set[Path] = {workspace} | {Path(source["path"]).parent for source in startup}
        # Lines naming instruction files that could not be used, for the person.
        self.skipped: list[str] = []
        self.task = None
        for event in events:
            self.observe(event)

    def observe(self, event: dict) -> None:
        kind = event["kind"]
        if kind["type"] == "user_message":
            self.task = event["seq"]
        elif kind["type"] == "instructions_loaded":
            for source in kind["sources"]:
                self.loaded[source["path"]] = (self.task, source)
        elif kind["type"] == "conversation_rewound":
            self.loaded = {
                path: item
                for path, item in self.loaded.items()
                if item[0] is not None and item[0] < kind["task"]
            }
        elif kind["type"] == "conversation_compacted":
            kept = kind.get("kept_from")
            self.loaded = {
                path: item
                for path, item in self.loaded.items()
                if item[0] is None or kept is not None and item[0] >= kept
            }

    def discover(self, action: dict) -> list[tuple[dict, str]]:
        folders = []
        paths = [
            Path(action["cwd"]),
            *(Path(target["path"]) for target in action.get("targets", [])),
        ]
        for path in paths:
            folder = path if path.is_dir() else path.parent
            if not folder.is_relative_to(self.workspace):
                continue
            chain = []
            while folder != self.workspace:
                chain.append(folder)
                folder = folder.parent
            for folder in reversed(chain):
                if folder not in folders:
                    folders.append(folder)
        used = self.startup_bytes + sum(source["bytes"] for _, source in self.loaded.values())
        found = []
        for folder in folders:
            if folder in self.empty or any(Path(path).parent == folder for path in self.loaded):
                continue
            if self.max_bytes <= used:
                break
            loaded = load_folder_instructions(
                self.workspace, folder, self.max_bytes - used, self.skipped
            )
            if loaded:
                source, text = loaded
                used += source["bytes"]
                found.append(
                    (
                        source,
                        f"\n\nInstructions for {folder.relative_to(self.workspace)}/ (from {source['path']}). They apply to files in that folder and override instructions from parent folders:\n{text}",
                    )
                )
            else:
                self.empty.add(folder)
        return found
