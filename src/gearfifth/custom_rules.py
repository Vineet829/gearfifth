"""Custom rule choices and validation shared by both Activity panels."""

from dataclasses import asdict, dataclass


@dataclass(frozen=True)
class Condition:
    key: str
    label: str
    target: str = ""
    unit: str = ""
    default: int = 0
    maximum: int = 9999
    pause: bool = True
    notify: str = ""  # model watch event, or "limit" for a saved usage notification
    hint: str = ""

    @property
    def effect(self):
        return "hold" if self.pause else "tell"


CONDITIONS = (
    Condition("change_file", "File changes", "File", notify="changed"),
    Condition("change_folder", "Folder contents change", "Folder"),
    Condition("command_again", "Command runs", "Command"),
    Condition(
        "consecutive_fails",
        "Consecutive command failures",
        "Command",
        "Failures",
        2,
        hint="Three identical failures stop the task before another pause.",
    ),
    Condition("fails", "Test failures in a task", unit="Failures", default=2),
    Condition("budget_steps", "Tool steps", unit="Steps", default=20, notify="limit"),
    Condition("budget_time", "Agent time", unit="Minutes", default=10, notify="limit"),
    Condition("budget_calls", "Model calls", unit="Calls", default=10, notify="limit"),
    Condition(
        "budget_context", "Context usage", unit="Percent", default=80, maximum=100, notify="limit"
    ),
    Condition("read", "File is read", "File", pause=False, notify="read"),
    Condition("passes", "Command passes", "Command", pause=False, notify="passes"),
    Condition("failed", "Command fails", "Command", pause=False, notify="fails"),
    Condition(
        "ends", "Command or agent finishes", "Command or agent name", pause=False, notify="ends"
    ),
)
BY_KEY = {item.key: item for item in CONDITIONS}


def menu():
    return [asdict(item) for item in CONDITIONS]


@dataclass
class Draft:
    condition: str = "change_file"
    effect: str = "hold"
    target: str = ""
    amount: str = ""
    choosing: bool = False
    editing: str = ""
    error: str = ""

    @property
    def spec(self):
        return BY_KEY[self.condition]

    def choose(self, spec):
        if spec.key == self.condition:
            self.choosing = False
            return
        if spec.target != self.spec.target:
            self.target = ""
        self.condition, self.effect = spec.key, spec.effect
        self.amount = str(spec.default) if spec.unit else ""
        self.choosing, self.error = False, ""

    def validate(self):
        """Return a normalized rule or raise a user-facing error before any mutation."""
        if self.condition not in BY_KEY:
            raise ValueError("Choose a condition.")
        item = self.spec
        if not ((self.effect == "hold" and item.pause) or (self.effect == "tell" and item.notify)):
            raise ValueError("Choose a supported action.")
        target = self.target.strip()
        if item.target:
            if not target:
                raise ValueError(f"Enter a {item.target.lower()}.")
            if len(self.target) > 256 or not self.target.isprintable():
                raise ValueError("Use one line of up to 256 characters.")
            if item.target in ("File", "Folder"):
                parts = target.split("/")
                if (
                    target.startswith(("/", "~"))
                    or ".." in parts
                    or any(c in target for c in "*?[]")
                ):
                    raise ValueError("Use an exact workspace path.")
                if item.target == "File" and target.endswith("/"):
                    raise ValueError("Enter a file, not a folder.")
                target = "/".join(p for p in parts if p and p != ".")
                if not target:
                    raise ValueError("Enter a workspace path.")
        elif self.target:
            raise ValueError("This condition has no target.")
        value = None
        if item.unit:
            raw = self.amount.strip()
            if not (
                raw.isascii()
                and raw.isdecimal()
                and len(raw) <= 4
                and 1 <= int(raw) <= item.maximum
            ):
                raise ValueError(f"{item.unit} must be 1 to {item.maximum}.")
            value = int(raw) * (60000 if item.key == "budget_time" else 1)
        elif self.amount:
            raise ValueError("This condition has no threshold.")
        if self.effect == "tell" and item.notify != "limit":
            return "watch", target, item.notify
        return item.key, target, value
