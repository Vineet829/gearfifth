"""Signs about how a task goes, shared by the Activity panel and the runtime: which
commands run tests, how far a step reaches, and when the agent is slipping or going in
circles (SPEC-2, section 2). One set of rules, so the panel and the runtime never
disagree. No Qt, no prompt_toolkit, no clock: everything comes in as arguments.

Its input is a task's steps as StepFact records (oldest first), adapted from the
runtime's events by the caller; it returns the panel's dataclasses (activity.Sign,
activity.Reach) and plain words. command_lines.py reads which commands run tests; its
names are re-exported here and by activity.py.
"""

from __future__ import annotations

from dataclasses import dataclass

from .command_lines import TEST_RUNNERS as TEST_RUNNERS
from .command_lines import Tells, exit_tells
from .command_lines import is_test_run as is_test_run

# The reach classes, narrowest first: the reach row, the fence and the Rules ladder.
REACH_CLASSES = ("look", "files", "project", "protected", "outside", "network")
# A fence holds strictly *above* its stored class. Show the first action
# that will pause, so choosing "Network access" uses the "outside" boundary.
FENCE_TRIGGERS = {
    "look": "file edits",
    "files": "project files or running code",
    "project": "protected files or Git history",
    "protected": "outside or unknown actions",
    "outside": "network access",
}


def fence_words(subject: str) -> str:
    if subject in FENCE_TRIGGERS:
        suffix = "" if subject == "outside" else " or higher"
        return f"before {FENCE_TRIGGERS[subject]}{suffix}"
    return f"at your fence: {subject}"


# The signs: slipping (≈) and going in circles (↺).
SIGN_KINDS = ("slipping", "circles")
# The kinds of a step, as the line draws them.
STEP_KINDS = ("think", "read", "edit", "run", "you", "other")
# The states of a step.
STEP_STATES = ("running", "done", "failed", "refused")
# Flags a step may carry (StepFact.flags), set by whoever adapts the runtime's events.
STEP_FLAGS = (
    "network",  # it reaches other computers (also the network effect)
    "outside",  # it names a path outside the folder
    "protected",  # it names a protected path (policy.protected_path)
    "history",  # a command that changes version history (git commit, push, rebase …)
    "runs_code",  # a command that runs code (a build, a test, a script)
    "safe",  # a command the rules know only looks (ls, cat, git status …)
    "unknown",  # a command the rules cannot see through
    "background",  # a command that keeps running after its step
    "retry",  # a model turn tried again
    "reply",  # the model's reply that ends the task (a think step)
    "plan_done",  # a plan update that marks an item done
    "tdd",  # the step ran in TDD mode
    "test_file",  # an edit of a test file
    "helper",  # a subagent's step, or the step that started one
)


@dataclass(frozen=True)
class StepFact:
    """One step of a task as the signs, the reach and the chapters read it: plain
    facts, adapted from the runtime's events (or the panel's model) by the caller.

    Times are milliseconds since the task started. A model turn is a "think" step;
    a question waiting for you, a "you" step; a plan update or another bookkeeping
    call, "other".
    """

    id: str  # the call id, or an id of its own for a model turn or a question
    kind: str  # one of STEP_KINDS
    key: str = ""  # the action key "again" uses: tool and command, else path, else summary
    tool: str = ""  # read, grep, edit, shell, task …; "" for a model turn or a question
    subject: str = ""  # the path (relative to the folder), the command's first line, or the pattern
    start_ms: int = 0
    end_ms: int | None = None  # None while it runs
    state: str = "done"  # one of STEP_STATES
    exit_code: int | None = None  # a command's exit status
    is_test: bool = False  # a command that runs tests (is_test_run)
    pass_told: bool = True  # its exit status 0 says that the tests passed (told_by)
    fail_told: bool = True  # another exit status says that they failed
    added: int = 0  # an edit's lines added
    removed: int = 0  # an edit's lines removed
    new_file: bool = False  # the edit wrote a file that did not exist
    effects: tuple[str, ...] = ()  # the action's effects: read, write, execute, network
    flags: tuple[str, ...] = ()  # STEP_FLAGS
    asked: bool = False  # a question about it was asked before it ran
    answer: str = ""  # yes, session, no, or "" (not asked, or no answer)
    before: str = ""  # the file's content (a hash) before an edit, "" when not known
    after: str = ""  # the file's content (a hash) after the step, "" when not known
    can_undo: bool | None = None  # an edit with a checkpoint, a command with a save
    source_seq: int | None = None  # journal event that placed this step in its chapter


def told_by(tool: str, command: str) -> Tells | None:
    """What a step's exit status tells of the tests its whole command runs; None when it
    runs none. A background launch only tells that the command started."""
    told = exit_tells(command)
    return Tells(False, False) if told is not None and tool == "background" else told


# Files whose change reaches the whole project: its build, its dependencies, its CI and
# the instructions every agent reads.
PROJECT_FILES = {
    "pyproject.toml",
    "setup.py",
    "setup.cfg",
    "package.json",
    "makefile",
    "gnumakefile",
    "dockerfile",
    "containerfile",
    "docker-compose.yml",
    "docker-compose.yaml",
    "compose.yml",
    "compose.yaml",
    "cargo.toml",
    "go.mod",
    "go.sum",
    "gemfile",
    "requirements.txt",
    "agents.md",
    "claude.md",
    ".gitlab-ci.yml",
    "jenkinsfile",
    "azure-pipelines.yml",
    "tox.ini",
    "noxfile.py",
}
LOCK_SUFFIXES = (".lock", "-lock.json", "-lock.yaml", "-lock.yml")
CI_FOLDERS = (".github/workflows/", ".circleci/", ".buildkite/")
LOOK_TOOLS = {"read", "list", "glob", "grep", "map", "docs", "output", "jobs", "task"}
EDIT_TOOLS = {"edit", "write"}
COMMAND_TOOLS = {"shell", "background"}


# A question and a model turn are no tool step, whatever their other fields say: never
# a command, an edit, a read, a result, a repeat or a pass.
NOT_STEPS = {"you", "think"}


def _is_command(fact: StepFact) -> bool:
    if fact.kind in NOT_STEPS:
        return False
    return fact.tool in COMMAND_TOOLS or (
        fact.kind == "run" and fact.tool not in {"task"} and "helper" not in fact.flags
    )


def _is_edit(fact: StepFact) -> bool:
    return fact.kind not in NOT_STEPS and (fact.kind == "edit" or fact.tool in EDIT_TOOLS)


def _is_read(fact: StepFact) -> bool:
    return fact.kind not in NOT_STEPS and fact.tool == "read"


def _is_search(fact: StepFact) -> bool:
    return fact.kind not in NOT_STEPS and fact.tool in {"grep", "glob"}


def _is_step(fact: StepFact) -> bool:
    """A step of work the signs count: a read, an edit or a run."""
    return fact.kind in {"read", "edit", "run"}


def _failed(fact: StepFact) -> bool:
    return _is_command(fact) and (
        fact.state == "failed" or (fact.state == "done" and fact.exit_code not in (None, 0))
    )


def _passed(fact: StepFact) -> bool:
    return _is_command(fact) and fact.state == "done" and fact.exit_code in (None, 0)


def passed_tests(fact: StepFact) -> bool:
    """A test run whose exit status says that the tests passed."""
    return fact.is_test and fact.pass_told and _passed(fact)


def failed_tests(fact: StepFact) -> bool:
    """A test run whose exit status says that the tests failed."""
    return fact.is_test and fact.fail_told and _failed(fact)


def _project_file(path: str) -> bool:
    text = path.replace("\\", "/")
    name = text.rsplit("/", 1)[-1].lower()
    return (
        name in PROJECT_FILES
        or name.endswith(LOCK_SUFFIXES)
        or any(folder in "/" + text for folder in CI_FOLDERS)
    )


def _outside(path: str, workspace: str) -> bool:
    if not path or not workspace or not path.startswith("/"):
        return False
    folder = workspace.rstrip("/") + "/"
    return not (path == workspace.rstrip("/") or path.startswith(folder))


def _protected(path: str, workspace: str) -> bool:
    if not path or not workspace:
        return False
    from pathlib import Path

    from .policy import protected_path

    target = Path(path) if path.startswith("/") else Path(workspace) / path
    try:
        return protected_path(Path(workspace), target)
    except (OSError, ValueError):
        return False


def _reach(tool, kind, path, effects, flags, workspace) -> str:
    """The widest class in REACH_CLASSES of one step or action."""
    effects, flags = set(effects), set(flags)
    command = tool in COMMAND_TOOLS or (kind == "run" and tool != "task" and "helper" not in flags)
    edit = tool in EDIT_TOOLS or kind == "edit" or ("write" in effects and not command)
    if "network" in effects or "network" in flags:
        return "network"
    if "outside" in flags or (not command and _outside(path, workspace)):
        return "outside"
    if "protected" in flags or "history" in flags or (not command and _protected(path, workspace)):
        return "protected"
    if command:
        return "look" if "safe" in flags else "project"
    if edit:
        return "project" if _project_file(path) else "files"
    if "execute" in effects:
        return "project"
    return "look"


# Files that settle without a test run: documents, not code.
DOC_SUFFIXES = (".md", ".rst", ".txt")
# Git commands that change version history.
HISTORY_COMMANDS = {
    "commit", "push", "pull", "rebase", "reset", "merge", "cherry-pick", "tag", "am",
    "revert", "filter-branch", "filter-repo", "update-ref",
}  # fmt: skip
# Words of the fixed rules' verdict (classifier) for a command that reaches other
# computers, and for one that changes things outside the workspace.
NETWORK_WORDS = ("publishes", "remote", "another machine", "downloads", "cloud")
OUTSIDE_WORDS = ("outside the workspace", "system", "disk", "computer", "administrator")
OUTSIDE_WORDS += ("scheduled jobs", "containers", "installed software")
# Tools that only look.
READ_TOOLS = {
    "read", "list", "glob", "grep", "map", "docs", "web_fetch", "web_search", "output", "jobs",
}  # fmt: skip


def _changes_history(command: str) -> bool:
    words = command.split()
    if not words or words[0] != "git":
        return False
    index = 1
    while index < len(words) and words[index].startswith("-"):
        index += 2 if words[index] in {"-C", "-c"} else 1
    return index < len(words) and words[index] in HISTORY_COMMANDS


def _call(action: dict) -> tuple[str, dict]:
    call = action.get("call") if isinstance(action.get("call"), dict) else {}
    arguments = call.get("arguments") if isinstance(call.get("arguments"), dict) else {}
    return str(call.get("name") or ""), arguments


def _command_of(tool: str, arguments: dict) -> str:
    command = arguments.get("command")
    if tool in COMMAND_TOOLS and isinstance(command, str) and command.strip():
        return command.strip().split("\n", 1)[0]
    return ""


def _paths(action: dict, arguments: dict) -> list[tuple[str, str]]:
    """The paths an action names, each with its access (read or a change)."""
    targets = action.get("targets") if isinstance(action.get("targets"), list) else []
    found = [
        (str(target["path"]), str(target.get("access") or "write"))
        for target in targets
        if isinstance(target, dict) and target.get("path")
    ]
    if not found and isinstance(arguments.get("path"), str) and arguments["path"]:
        found.append((arguments["path"], "read"))
    return found


def relative(path: str, workspace: str) -> str:
    """A path as the conversation shows it: relative to the folder when inside it."""
    if workspace and path.startswith(workspace.rstrip("/") + "/"):
        return path[len(workspace.rstrip("/")) + 1 :]
    return path


def flags_of(action: dict, workspace: str = "") -> tuple[str, ...]:
    """The STEP_FLAGS a prepared action carries, from its own data: its effects, the
    paths it names and, for a command, the fixed rules' verdict (classifier)."""
    tool, arguments = _call(action)
    effects = set(action.get("effects") or ())
    flags = list(action.get("flags") or ())
    if "network" in effects:
        flags.append("network")
    for path, _access in _paths(action, arguments):
        if _outside(path, workspace):
            flags.append("outside")
        elif _protected(path, workspace):
            flags.append("protected")
    command = _command_of(tool, arguments)
    if command:
        from .classifier import SAFE, UNKNOWN, classify_command

        verdict = classify_command(command, workspace or ".", action.get("cwd") or None)
        flags.append(
            "safe"
            if verdict.label == SAFE
            else "unknown"
            if verdict.label == UNKNOWN
            else "runs_code"
        )
        if any(word in verdict.effect for word in NETWORK_WORDS):
            flags.append("network")
        if any(word in verdict.effect for word in OUTSIDE_WORDS):
            flags.append("outside")
        if _changes_history(command):
            flags.append("history")
        if tool == "background":
            flags.append("background")
    if tool == "task":
        flags.append("helper")
    return tuple(dict.fromkeys(flags))


def fact_of(
    call_id: str, action: dict, status: str, *, at_ms: int, workspace: str = ""
) -> StepFact:
    """One main-loop call that ran, as a StepFact: what the hold gate keeps (Counts.facts)
    so that the rules that need the signs can read the task so far. ``status`` is its
    result's status ("success" or not); ``at_ms`` its agent time when it ended."""
    tool, arguments = _call(action)
    effects = tuple(str(effect) for effect in action.get("effects") or ())
    command = _command_of(tool, arguments)
    paths = _paths(action, arguments)
    path = relative(paths[0][0], workspace) if paths else ""
    pattern = arguments.get("pattern") if isinstance(arguments.get("pattern"), str) else ""
    if tool in COMMAND_TOOLS:
        kind = "run"
    elif tool in EDIT_TOOLS:
        kind = "edit"
    elif tool == "task":
        kind = "run"
    elif tool in READ_TOOLS:
        kind = "read"
    else:
        kind = (
            "edit" if "write" in effects else "run" if "execute" in effects
            else "read" if effects else "other"
        )  # fmt: skip
    if tool == "task":
        from .step_words import subagent_name

        subject = subagent_name(arguments)
    elif tool in {"grep", "glob"} and pattern:
        subject = pattern
    elif tool == "web_fetch" and isinstance(arguments.get("url"), str):
        subject = arguments["url"]
    else:
        subject = command or path
    summary = str(action.get("summary") or "").split("\n", 1)[0]
    told = told_by(tool, arguments["command"]) if command else None
    return StepFact(
        call_id,
        kind,
        key=f"{tool} {command or path or pattern or summary}".strip(),
        tool=tool,
        subject=subject,
        start_ms=at_ms,
        end_ms=at_ms,
        state="done" if status == "success" else "failed",
        is_test=told is not None,
        pass_told=told is None or told.passed,
        fail_told=told is None or told.failed,
        effects=effects,
        flags=flags_of(action, workspace),
    )


def untested_files(facts: tuple[StepFact, ...]) -> dict[str, int]:
    """The code files changed since the task's last passing test run, each with its
    first change since then (documents are no code)."""
    files: dict[str, int] = {}
    for fact in facts:
        if _is_edit(fact) and fact.state != "refused" and fact.subject:
            if not fact.subject.lower().endswith(DOC_SUFFIXES):
                files.setdefault(fact.subject, fact.start_ms)
        elif passed_tests(fact):
            files.clear()
    return files


def reach_of(action, workspace: str = "") -> str:
    """The widest class in REACH_CLASSES a step reaches: a StepFact, or a prepared
    action (its call's tool and arguments, effects and flags).

    *network*: a ``network`` effect or flag. *outside*: an ``outside`` flag, a path
    outside ``workspace``. *protected*: a ``protected`` flag, ``protected_path()``, a
    command that changes version history (the ``history`` flag). *project*: a command
    that runs code (any command not flagged ``safe``, an ``unknown`` one too); an edit
    of a project file (PROJECT_FILES, lock files, CI files). *files*: an edit in the
    folder. *look*: read, list, glob, grep, map, docs, safe commands. It never guesses
    past the step's own data.
    """
    if isinstance(action, StepFact):
        return _reach(
            action.tool, action.kind, action.subject, action.effects, action.flags, workspace
        )
    tool, arguments = _call(action)
    paths = _paths(action, arguments)
    return _reach(
        tool,
        "",
        paths[0][0] if paths else "",
        tuple(action.get("effects") or ()),
        flags_of(action, workspace),
        workspace,
    )


# Where each permission's questions start: a step of this class or wider runs only
# after your yes (Sandbox asks nothing).
ASK_LINES = {"ask": "files", "auto": "protected"}
# A rung's marks, at most this many per class (the newest).
RUNG_MARKS = 12


def reach_summary(
    facts: tuple[StepFact, ...],
    *,
    fence: str = "",
    permission: str = "ask",
    workspace: str = "",
    session_yes: frozenset[str] = frozenset(),
):
    """The task's reach (activity.Reach): the furthest class its steps reached; how
    many went past your ``fence`` (a class in REACH_CLASSES, "" for none) or past the
    permission's ask line without your yes; how many cannot be undone; how many
    commands the rules could not see through; and the rungs, one per class narrowest
    first, each (class, steps, marks): ○ looked, ● on its own, ◉ you said yes, ◎ an
    earlier yes for the session (in this task, or ``session_yes``: the keys answered
    "yes for this session" before it), ⊘ you said no."""
    from .activity import Reach

    order = {name: index for index, name in enumerate(REACH_CLASSES)}
    fence_rank = order.get(fence)
    ask_rank = order.get(ASK_LINES.get(permission, ""))
    counts = {name: 0 for name in REACH_CLASSES}
    marks: dict[str, list[str]] = {name: [] for name in REACH_CLASSES}
    furthest = "look"
    past = cannot_undo = unknown = 0
    session_yes = set(session_yes)
    for fact in facts:
        if not _is_step(fact) and fact.kind != "other":
            continue
        reach = reach_of(fact, workspace)
        counts[reach] += 1
        earlier_yes = fact.key in session_yes
        if fact.answer == "session":
            session_yes.add(fact.key)
        if fact.state == "refused" or fact.answer == "no":
            marks[reach].append("⊘")
            continue
        if fact.asked and fact.answer in {"yes", "session"}:
            mark, allowed = "◉", True
        elif earlier_yes:
            mark, allowed = "◎", True
        else:
            mark, allowed = ("○" if reach == "look" else "●"), False
        marks[reach].append(mark)
        if order[reach] > order[furthest]:
            furthest = reach
        beyond_fence = fence_rank is not None and order[reach] > fence_rank
        beyond_ask = ask_rank is not None and order[reach] >= ask_rank and not allowed
        past += beyond_fence or beyond_ask
        cannot_undo += fact.can_undo is False
        unknown += "unknown" in fact.flags
    rungs = tuple(
        (name, counts[name], "".join(marks[name][-RUNG_MARKS:])) for name in REACH_CLASSES
    )
    return Reach(
        furthest=furthest,
        fence=fence,
        past_fence=past,
        cannot_undo=cannot_undo,
        unknown=unknown,
        rungs=rungs,
    )


# Results, repeats and the two signs -------------------------------------------------


def is_result(fact: StepFact, earlier: tuple[StepFact, ...]) -> bool:
    """Whether a step is a *result*: a plan item turns done, a test run exits 0, a
    command that failed before (in ``earlier``) exits 0, or the reply."""
    if "plan_done" in fact.flags or "reply" in fact.flags:
        return True
    if not _passed(fact):
        return False
    return passed_tests(fact) or any(_failed(step) and step.key == fact.key for step in earlier)


def last_result(facts: tuple[StepFact, ...]) -> int:
    """The index of the step after the task's last result (0 when there was none)."""
    failed: set[str] = set()
    after = 0
    for index, fact in enumerate(facts):
        if "plan_done" in fact.flags or "reply" in fact.flags:
            after = index + 1
        elif passed_tests(fact) or _passed(fact) and fact.key in failed:
            after = index + 1
        if _failed(fact):
            failed.add(fact.key)
    return after


@dataclass(frozen=True)
class Repeat:
    """A step that did what the task had already done: one of the repeats of SPEC-2."""

    at_ms: int
    what: str  # failed again, edited again, read again, searched again, tried again, went back
    subject: str  # the command, the file or the pattern; "" for a model retry
    index: int  # the step's place in the facts


def _repeats(facts: tuple[StepFact, ...]) -> list[Repeat]:
    """Every repeat in the task, oldest first, in one pass over the facts."""
    found: list[Repeat] = []
    failed_keys: set[str] = set()
    searched: set[str] = set()
    last_edit: dict[str, int] = {}  # file: the index of its last edit
    failed_since_edit: dict[str, bool] = {}  # file: a failed run since its last edit
    reads_since_edit: dict[str, int] = {}
    states: dict[str, list[str]] = {}  # file: the contents it had, in order
    test_edit_waiting = False  # TDD: a test edit not yet followed by a failing run

    def add(index: int, fact: StepFact, what: str, subject: str) -> None:
        found.append(Repeat(fact.start_ms, what, subject, index))

    for index, fact in enumerate(facts):
        if "retry" in fact.flags:
            add(index, fact, "tried again", "")
        if _is_command(fact):
            if _failed(fact):
                tdd_first = "tdd" in fact.flags and test_edit_waiting
                if fact.key in failed_keys and not tdd_first:
                    add(index, fact, "failed again", fact.subject)
                failed_keys.add(fact.key)
                test_edit_waiting = False
                for path in failed_since_edit:
                    failed_since_edit[path] = True
            continue
        path = fact.subject
        if _is_edit(fact) and fact.state != "refused":
            if path in last_edit and failed_since_edit.get(path):
                add(index, fact, "edited again", path)
            seen = states.setdefault(path, [])
            if fact.before and (not seen or seen[-1] != fact.before):
                seen.append(fact.before)
            if fact.after and fact.after != fact.before:
                if fact.after in seen[:-1]:
                    add(index, fact, "went back", path)
                seen.append(fact.after)
            last_edit[path] = index
            failed_since_edit[path] = False
            reads_since_edit[path] = 0
            if "test_file" in fact.flags:
                test_edit_waiting = True
        elif _is_read(fact):
            reads_since_edit[path] = reads_since_edit.get(path, 0) + 1
            if reads_since_edit[path] >= 3:
                add(index, fact, "read again", path)
        elif _is_search(fact):
            if fact.key in searched:
                add(index, fact, "searched again", path)
            searched.add(fact.key)
    return found


def repeats(facts: tuple[StepFact, ...]) -> list[Repeat]:
    """The repeats since the task's last result, oldest first: the same command
    failing again; a file edited again after a failed run; the same read a 3rd time
    with no edit between; the same search again; a model retry; a file's content back
    to a state it had earlier in this task. In TDD mode the first failing run after a
    test edit is no repeat."""
    start = last_result(facts)
    return [repeat for repeat in _repeats(facts) if repeat.index >= start]


def _times(count: int) -> str:
    return "once" if count == 1 else "twice" if count == 2 else f"{count} times"


def _clock(ms: int) -> str:
    from .activity import clock

    return clock(ms)


def _name(path: str) -> str:
    from .activity import name_of

    return name_of(path)


def _circles(facts: tuple[StepFact, ...], start: int, found: list[Repeat]):
    """The first figure that came 3 times since ``start``, as (since_ms, line), or None:
    a command failed 3 times with edits between; a file back to an earlier state twice;
    the same step with the same outcome 3 times in a row."""
    figures: list[tuple[int, str]] = []
    # A command failed 3 times with an edit between each failure and the next.
    failures: dict[str, list[int]] = {}
    repeated = {repeat.index for repeat in found}
    for index in range(start, len(facts)):
        fact = facts[index]
        if not _failed(fact):
            continue
        if "tdd" in fact.flags and index not in repeated and fact.key in failures:
            continue  # TDD's first failing run after a test edit counts for nothing
        chain = failures.setdefault(fact.key, [])
        if chain and not any(_is_edit(step) for step in facts[chain[-1] + 1 : index]):
            chain[:] = []
        chain.append(index)
        if len(chain) == 3:
            line = f"{fact.subject} failed 3 times, with changes between"
            figures.append((fact.start_ms, 0, line))
    # A file back to an earlier state twice.
    back: dict[str, int] = {}
    for repeat in found:
        if repeat.what == "went back" and repeat.index >= start:
            back[repeat.subject] = back.get(repeat.subject, 0) + 1
            if back[repeat.subject] == 2:
                line = f"{_name(repeat.subject)} went back to an earlier state twice"
                figures.append((repeat.at_ms, 1, line))

    # The same step with the same outcome 3 times in a row. An edit's outcome is the
    # content it left, so only edits whose contents are known and equal count.
    def outcome(step: StepFact):
        if _is_edit(step):
            return (step.key, step.state, step.after) if step.after else None
        return (step.key, step.state, step.exit_code) if step.key else None

    steps = [facts[index] for index in range(start, len(facts)) if _is_step(facts[index])]
    for first, second, third in zip(steps, steps[1:], steps[2:], strict=False):
        same = outcome(first)
        if same is not None and same == outcome(second) == outcome(third):
            line = f"{first.subject or first.tool} 3 times in a row, the same each time"
            figures.append((third.start_ms, 2, line))
            break
    if not figures:
        return None
    since, _order, line = min(figures)
    return since, line


def _lines(facts: tuple[StepFact, ...], start: int, found: list[Repeat]) -> list[str]:
    """The repeats since ``start`` in words, failed commands first, then files,
    searches and the model's retries."""
    lines: list[str] = []
    recent = [repeat for repeat in found if repeat.index >= start]
    segment = facts[start:]
    commands = [repeat.subject for repeat in recent if repeat.what == "failed again"]
    for command in dict.fromkeys(commands):
        failures = [fact for fact in segment if _failed(fact) and fact.subject == command]
        if failures:
            first = failures[0].start_ms
            lines.append(f"{command} failed {_times(len(failures))} since {_clock(first)}")
    files = [
        repeat.subject
        for repeat in recent
        if repeat.what in {"edited again", "read again", "went back"}
    ]
    for path in dict.fromkeys(files):
        edits = sum(_is_edit(fact) and fact.subject == path for fact in segment)
        reads = sum(_is_read(fact) and fact.subject == path for fact in segment)
        parts = [f"edited {_times(edits)}"] if edits else []
        parts += [f"read {reads}" if parts else f"read {_times(reads)}"] if reads else []
        lines.append(f"{_name(path)} " + ", ".join(parts))
    searches = [repeat.subject for repeat in recent if repeat.what == "searched again"]
    for pattern in dict.fromkeys(searches):
        count = sum(_is_search(fact) and fact.subject == pattern for fact in segment)
        lines.append(f'searched "{pattern}" {_times(count)}')
    retries = sum(repeat.what == "tried again" for repeat in recent)
    if retries:
        lines.append("the model tried again" + ("" if retries == 1 else f" {retries} times"))
    return lines


def sign_of(facts: tuple[StepFact, ...]):
    """The task's sign (activity.Sign), or None. *Slipping*: 2+ repeats and 6+ steps
    since the last result. *Going in circles*: one figure 3 times (see _circles). Both
    end at the next result; circles wins. Its two lines name the repeats."""
    from .activity import Sign

    start = last_result(facts)
    found = _repeats(facts)
    figure = _circles(facts, start, found)
    lines = _lines(facts, start, found)
    if figure is not None:
        since, line = figure
        rest = [other for other in lines if other != line]
        return Sign("circles", tuple([line, *rest][:2]), since)
    count = steps = 0
    recent = {repeat.index for repeat in found if repeat.index >= start}
    for index in range(start, len(facts)):
        steps += _is_step(facts[index])
        count += index in recent
        if count >= 2 and steps >= 6:
            return Sign("slipping", tuple(lines[:2]), facts[index].start_ms)
    return None
