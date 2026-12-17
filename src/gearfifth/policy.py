"""Exact-action approvals and workspace policy, independent of the terminal UI."""

from __future__ import annotations

import copy
import functools
import glob
import hashlib
import json
import os
import re
import shlex
import stat
import unicodedata
import uuid
from pathlib import Path

from . import classifier
from .approval_review import shown_path
from .modes import MODES
from .protocol import GearFifthError

EFFECT_ORDER = ("read", "write", "execute", "network", "external", "background")

REASON = "This action can change files, run a command, or access the network"

# A task ends after this many declined questions; see PolicyState.decline.
DECLINE_LIMIT = 3
# What the model is told when an action was not approved; each says what happened.
DECLINED = "The user declined to approve this action."
DECLINED_EARLIER = "The user declined to approve this exact action earlier in this task."
ASK_INSTEAD = (
    "Do not try to reach the same result another way; ask the user what they want instead."
)
STOPPED = "The task was stopped before this question was answered."
WITHDRAWN = "The user corrected the task while this question was open; reconsider this action."
NOT_ASKED = "No one could be asked to approve this action"
# The note on stopping a background job that runs outside Sandbox mode's sandbox.
JOB_OUTSIDE = "This job runs outside the sandbox."
# The last line of what Sandbox mode refuses: it asks nothing, so what would be a
# question elsewhere is not done there.
SANDBOX_ASKS_NOTHING = (
    "Sandbox asks nothing, so this was not done. Switch to Ask or Auto "
    "(Shift-Tab, /ask or /auto) to be asked first."
)

# Destructive-action checks (classifier; CLASSIFIER.md online). An action the fixed
# rules label destructive, or a command they cannot see through, is asked under
# every setting and never covered by "s"; strict mode asks a destructive one twice.
CANNOT_UNDO = "Cannot be undone"
NOT_CHECKED = "Could not be checked"
STRICT_NEXT = "Strict checks: a second question follows your yes."

# The MCP rule. An MCP server is a program or service that the rules cannot check
# and the sandbox cannot hold. So each use of one is a question on Ask and under
# Auto, unless the user allowed that exact tool of that server: for this session
# (the answer s), or in their own configuration (trusted_tools, which
# PolicyState.trusted_tools holds). Sandbox mode asks nothing, so it refuses such a
# use instead. A project file never allows one, and a server's own description of a
# tool, such as read-only, never skips the question. See PolicyState.evaluate.
MCP_TOOL = "mcp"
# The note on an MCP question under Auto, and on an MCP use that Sandbox mode refuses.
MCP_UNDER_AUTO = "Auto asks before each MCP use, because the rules cannot check what a server does."
MCP_IN_SANDBOX = "MCP servers run outside the sandbox."
# Under a read-only sandbox, a command's file changes in the workspace that the
# sandbox refuses, by their effect when it may write (PolicyState.classify).
STOPPED_BY_READ_ONLY = {
    classifier.E_DELETE: classifier.C_STOPPED_DELETE,
    classifier.E_OVERWRITE: classifier.C_STOPPED_OVERWRITE,
    classifier.E_DISCARD: classifier.C_STOPPED_DISCARD,
    classifier.E_UNTRACKED: classifier.C_STOPPED_UNTRACKED,
}


def _within(path: str, folder: str) -> bool:
    return path == folder or path.startswith(folder.rstrip(os.sep) + os.sep)


def _sandbox_writable(home: Path) -> list[str]:
    """The folders a read-only sandbox lets commands write: its scratch folders in the
    temporary folder, and the sandbox cache of every workspace."""
    import sys
    import tempfile

    from .execution import sandbox

    temporary = os.path.realpath(tempfile.gettempdir())
    folders = glob.glob(os.path.join(glob.escape(temporary), "gearfifth-sandbox-*"))
    folders.append(str(sandbox.cache_base(home, linux=sys.platform == "linux")))
    return [os.path.realpath(folder) for folder in folders]


# Why a tool in the user's trusted_tools is asked: what cannot be undone always is.
TRUSTED_BUT_ASKED = (
    "Asked although your trusted_tools lists {tool}: what cannot be undone is always asked."
)


# The entry of trusted_tools that lets the model list and read a server's resources
# without a question. MCP tool names do not hold "/", so it names no tool.
RESOURCES_ENTRY = "resources/read"
# The operations of the mcp tool on a server's resources; one allowance covers them all.
RESOURCE_OPERATIONS = frozenset({"resources", "templates", "read"})


def mcp_grant(
    server: str, operation: str, tool: str | None = None, revision: str | None = None
) -> str:
    """What an allowance of one MCP use covers: one tool of one server, listing its
    tools, or listing and reading its resources. Server names have no spaces.

    ``revision`` is the digest of the server's declaration (McpTool.servers): an
    answer given in the session belongs to that exact server, what it starts or
    where it connects, so a server changed or replaced under the same name is not
    covered. trusted_tools are the user's standing instruction and go by name
    (``revision`` None).
    """
    owner = f"mcp {server}" + (f"@{revision[:24]}" if revision else "")
    if operation == "call":
        return f"{owner} tool {tool}"
    if operation in RESOURCE_OPERATIONS:
        return f"{owner} resources"
    return f"{owner} {operation}"


def trusted_grants(trusted: dict[str, list[str]], servers) -> set[str]:
    """The allowances of trusted_tools in the user's own configuration, for ``servers``."""
    return {
        mcp_grant(name, "read") if entry == RESOURCES_ENTRY else mcp_grant(name, "call", entry)
        for name, entries in trusted.items()
        if name in servers
        for entry in entries
    }


def mcp_use(action: dict) -> tuple[str, str, str | None, str | None] | None:
    """The server, operation, tool and declaration revision of an MCP action, or None
    for another action."""
    call = action["call"]
    arguments = call.get("arguments")
    if call.get("name") != MCP_TOOL or not isinstance(arguments, dict):
        return None
    server, operation = arguments.get("server"), arguments.get("operation")
    if not isinstance(server, str) or not isinstance(operation, str):
        return None
    tool = arguments.get("tool") if operation == "call" else None
    revision = arguments.get("_connection")
    return (
        server,
        operation,
        tool if isinstance(tool, str) else None,
        revision if isinstance(revision, str) else None,
    )


def response_decision(response: dict) -> object:
    """The decision of an approval answer, under any of the names frontends use."""
    return response.get(
        "response", response.get("decision", response.get("type", response.get("kind")))
    )


# Files that the user's other tools run later, outside Gear Fifth's approvals and
# sandbox. A change to one is always a question, also under Auto and whatever was
# remembered; Sandbox mode, which asks nothing, refuses it. The list stays short: these files are rarely edited in everyday work.
# Names are folded (see fold), so a case-insensitive volume's other spellings match.
HOOK_FOLDERS = {
    ".husky": "Git runs the files in .husky as hooks",
    ".githooks": "Git runs the files in .githooks as hooks",
}
EDITOR_FILES = {
    "tasks.json": "your editor runs tasks from .vscode/tasks.json, some when the folder opens",
    "launch.json": "your editor runs commands from .vscode/launch.json when you debug",
}
PRE_COMMIT_FILES = {".pre-commit-config.yaml", ".pre-commit-config.yml"}
# lefthook's configuration and its local overrides, in each format it reads.
LEFTHOOK_FILE = re.compile(r"\.?lefthook(?:-local)?\.(?:yml|yaml|json|jsonc|toml)")
PACKAGE_TOOL_FILES = {
    ".pnpmfile.cjs": "pnpm runs the hooks in .pnpmfile.cjs on install",
    ".yarnrc.yml": "Yarn loads the plugins and the Yarn binary that .yarnrc.yml names on every command",
    ".yarnrc": "Yarn 1 runs the Yarn binary that .yarnrc names on every command",
    "binding.gyp": "npm builds binding.gyp with node-gyp on install",
    # pnpm reads these in place of package.json; their scripts are not judged here.
    "package.yaml": "pnpm runs the install scripts of package.yaml on install",
    "package.json5": "pnpm runs the install scripts of package.json5 on install",
}
DEV_CONTAINER = "container tools run commands from development container files"
# The package.json scripts that a plain install runs: npm's documented install order
# (with prepublish, and dependencies whenever node_modules changes), and pnpm's own.
INSTALL_SCRIPTS = (
    "preinstall",
    "install",
    "postinstall",
    "prepublish",
    "preprepare",
    "prepare",
    "postprepare",
    "dependencies",
    "pnpm:devPreinstall",
)
# A larger package.json is not read; a change to it is asked as if it changed a script.
PACKAGE_READ_LIMIT = 1 << 20

# Programs that run the file named as their first argument (see script_files), by the
# option syntax they share.
INTERPRETER_FAMILIES = (
    (re.compile(r"(?:sh|bash|zsh|dash|ksh|mksh)"), "shell"),
    (re.compile(r"fish"), "fish"),
    (re.compile(r"python[0-9.]*"), "python"),
    (re.compile(r"(?:node|nodejs|tsx|ts-node)"), "node"),
    (re.compile(r"(?:ruby|perl|php|lua)"), None),  # each its own family, by name
    (re.compile(r"(?:source|\.)"), "source"),
)
# For each family: options that take code instead of a script; options whose value
# is a file that runs too, bound like the script (`node -r ./setup.js`); other options
# that take a value; and options that make the scan unreadable, such as a change of
# folder (`ruby -C dir`). For shells, fish and Python, single letters combine
# (`-euo pipefail`, `-uc CODE`): "letters" lists their code, value and standard-input
# letters instead.
OPTION_SYNTAX = {
    "shell": {
        "letters": {"code": "c", "value": "oO", "stdin": "s"},
        "file": {"--rcfile", "--init-file"},
    },
    "fish": {
        "letters": {"code": "c", "value": "dof", "stdin": "s"},
        "code": {"--command"},
        "value": {"--debug", "--debug-output", "--features"},
        "unreadable": {"-C", "--init-command"},
    },
    "python": {
        "letters": {"code": "cm", "value": "WX", "stdin": ""},
        "value": {"--check-hash-based-pycs"},
    },
    "node": {
        "code": {"-e", "--eval", "-p", "--print"},
        "file": {"-r", "--require", "--import", "--loader", "--experimental-loader"},
        "value": {"-C", "--conditions", "--input-type", "--env-file", "--title", "--tsconfig"},
        "unreadable": {"--cwd", "--dir"},
        "subcommands": {"watch"},  # tsx watch tool.ts
    },
    "ruby": {
        "code": {"-e"},
        "file": {"-r"},
        "value": {"-I", "-E", "--encoding"},
        "unreadable": {"-C"},
    },
    "perl": {"code": {"-e", "-E"}, "value": {"-I", "-M", "-m"}},
    "php": {"code": {"-r", "-B", "-R", "-E"}, "file": {"-f", "-F"}, "value": {"-c", "-d", "-z"}},
    "lua": {"value": {"-e", "-l"}},
}
# Programs that run the command after them: the options that take a value, the options
# that take none, and how many other words come before that command (a duration).
TIMEOUT = ({"-s", "--signal", "-k", "--kill-after"}, {"-v", "--foreground", "--preserve-status"}, 1)
WRAPPERS = {
    "timeout": TIMEOUT,
    "gtimeout": TIMEOUT,
    "nice": ({"-n", "--adjustment"}, set(), 0),
    "nohup": (set(), set(), 0),
    "time": ({"-f", "--format", "-o", "--output"}, {"-p", "-a", "-l", "-v", "--verbose"}, 0),
    "command": (set(), {"-p"}, 0),
    "exec": ({"-a"}, {"-c", "-l"}, 0),
    "stdbuf": ({"-i", "-o", "-e", "--input", "--output", "--error"}, set(), 0),
    "env": ({"-u", "--unset"}, {"-i", "-0", "-v", "--ignore-environment", "--null"}, 0),
    "sudo": (
        {"-u", "-g", "-C", "-h", "-p", "-r", "-t", "-U", "-T"},
        {"-A", "-b", "-E", "-H", "-k", "-n", "-P", "-S"},
        0,
    ),
}
# Words that start or end a shell compound command; the next word is a program.
SHELL_KEYWORDS = {"if", "then", "else", "elif", "do", "while", "until", "!", "{", "}"}
SHELL_KEYWORDS |= {"fi", "done"}
# Characters that make the shell compute a word when it runs: such a word in program,
# script or `cd` position cannot be read here.
EXPANDED = re.compile(r"[$`*?\[]")

# Shell and REPL histories keep typed commands, which often include tokens. Dot
# files named *_history (.zsh_history, .psql_history, ...) are histories by convention.
HISTORY_NAMES = {".zhistory", ".histfile", ".zsh_sessions", "fish_history"}

# Protected wherever they appear: names that hold credentials by design, and the
# metadata names below.
PROTECTED_NAMES = {
    ".git",
    ".gearfifth",
    ".ssh",
    ".aws",
    ".azure",
    ".npmrc",
    ".netrc",
    ".git-credentials",
    ".pypirc",
    ".pgpass",
    ".my.cnf",
    ".s3cfg",
    ".boto",
    ".vault-token",
    ".docker",
    ".kube",
    ".gnupg",
    "credentials.json",
}

# Version-control and Gear Fifth metadata: protected inside a workspace, but a workspace
# may lie in one, as Gear Fifth's team workers do in staged copies under ~/.gearfifth.
METADATA_NAMES = {".git", ".gearfifth"}

# Credential stores inside folders that otherwise hold ordinary files, folded (see fold).
CREDENTIAL_STORES = (
    (".config", "gh"),
    (".config", "gcloud"),
    (".config", "hub"),
    (".config", "glab-cli"),
    (".config", "github-copilot"),
    (".config", "git", "credentials"),
    (".config", "rclone"),
    (".cargo", "credentials"),
    (".cargo", "credentials.toml"),
    (".terraform.d", "credentials.tfrc.json"),
    (".local", "share", "keyrings"),
)


def fold(name: str) -> str:
    """Return name as a case- and normalization-insensitive file system compares it.

    The default macOS volume opens ``.ssh`` spelled with U+017F (long s) for each
    s; ``lower()`` keeps the long s, ``casefold()`` does not. NFKC also merges
    compatibility forms that such a file system keeps apart, so this can match
    more names than the file system does, the safe direction for refusals.
    """
    return unicodedata.normalize("NFKC", unicodedata.normalize("NFKC", name).casefold())


def _protected_name(name: str) -> bool:
    """Whether a folded name is protected wherever it appears."""
    return (
        name in PROTECTED_NAMES
        or name in HISTORY_NAMES
        or (name.startswith(".") and name.endswith("_history"))
        or (name.startswith(".env") and name not in {".env.example", ".env.sample"})
        or name.endswith((".pem", ".key"))
        or (
            name.startswith(("id_rsa", "id_dsa", "id_ecdsa", "id_ed25519"))
            and not name.endswith(".pub")
        )
    )


def protected_component(name: str) -> bool:
    return _protected_name(fold(name))


@functools.lru_cache(maxsize=64)
def _folded_parts(folder: Path) -> tuple[str, ...]:
    return tuple(fold(part) for part in folder.parts)


@functools.lru_cache(maxsize=8)
def _keychains(home: str) -> tuple[str, ...]:
    try:
        path = Path(home).resolve()
    except (OSError, RuntimeError):
        path = Path(home)
    return _folded_parts(path / "Library" / "Keychains")


def _team_copy(folders: tuple[str, ...]) -> bool:
    """Whether folded folder names name a team worker's staged copy, a folder
    ``workspace`` below <state folder>/sessions/teams (see core.teams), which is a
    workspace of its own."""
    return folders[-1:] == ("workspace",) and any(
        folders[index : index + 3] == (".gearfifth", "sessions", "teams")
        for index in range(len(folders) - 3)
    )


def _timeline_metadata_index(folders: tuple[str, ...]) -> int | None:
    """The single metadata ancestor of a generated writable timeline checkout."""
    if (
        folders[-6:-2] == (".gearfifth", "sessions", "timelines", "workspaces")
        and folders[-1] == "workspace"
        and re.fullmatch(r"\d{8}t\d{6}z-[0-9a-f]{8}", folders[-2])
    ):
        return len(folders) - 6
    return None


def protected_path(workspace: Path, path: Path) -> bool:
    """Whether path names a protected file or folder, or lies inside one.

    The workspace's own folders count too: when the workspace is, or lies in,
    ~/.aws, ~/.gearfifth or a .git folder, every path in it is protected, not only
    those below a protected name. Team and timeline workspaces live in metadata.
    """
    folders = _folded_parts(workspace)
    return _protected_path(workspace, path, _team_copy(folders), _timeline_metadata_index(folders))


def _protected_path(
    workspace: Path, path: Path, staged: bool, timeline_metadata: int | None = None
) -> bool:
    """protected_path, with metadata names among the workspace's folders allowed when
    ``staged`` (the workspace is a team worker's staged copy)."""
    try:
        relative = path.relative_to(workspace).parts
    except ValueError:
        return False
    folders = _folded_parts(workspace)
    names = (*folders, *(fold(part) for part in relative))
    allowed = METADATA_NAMES if staged else ()
    if any(
        _protected_name(name)
        and name not in allowed
        and not (index == timeline_metadata and name == ".gearfifth")
        for index, name in enumerate(folders)
    ) or any(_protected_name(name) for name in names[len(folders) :]):
        return True
    # Only the user's own keychains: Library/Keychains in a project is source code.
    keychains = _keychains(os.path.expanduser("~"))
    if names[: len(keychains)] == keychains:
        return True
    return any(
        names[end - len(store) : end] == store
        for store in CREDENTIAL_STORES
        for end in range(len(store), len(names) + 1)
    )


def stored_names(directory: Path, name: str) -> tuple[str, ...]:
    """Return the names directory stores for the entry that name opens.

    That is (name,) when the entry is stored under exactly that name, the
    stored spellings when the file system matched an equivalent one (by case or
    Unicode normalization), and () when nothing is there. An entry that opens
    but is not listed keeps the given name.
    """
    try:
        info = os.lstat(directory / name)
        if name in os.listdir(directory):
            return (name,)
        with os.scandir(directory) as entries:
            found = list(entries)
    except FileNotFoundError:
        return ()
    except OSError:
        return (name,)

    def same(entry) -> bool:
        try:
            other = entry.stat(follow_symlinks=False)
        except OSError:
            return False
        return (other.st_dev, other.st_ino) == (info.st_dev, info.st_ino)

    # The listed inode is only a hint: it differs from lstat at a mount point.
    matches = [entry.name for entry in found if entry.inode() == info.st_ino and same(entry)]
    if not matches:
        matches = [entry.name for entry in found if same(entry)]
    return tuple(matches) or (name,)


def protected_folder(path: Path) -> Path | None:
    """Return the outermost protected folder that path is or lies in, else None.

    This is the workspace rule of protected_path. Each component is checked as
    given and as its directory stores it. A team worker's staged copy is judged
    as a whole, so the state folder above it does not count.
    """
    folders = _folded_parts(path)
    staged, timeline_metadata = _team_copy(folders), _timeline_metadata_index(folders)
    current = Path(path.anchor)
    for part in path.parts[1:]:
        given = current / part
        stored = [current / name for name in stored_names(current, part)]
        if any(
            _protected_path(candidate, candidate, staged, timeline_metadata)
            for candidate in (given, *stored)
        ):
            return given
        current = stored[0] if stored else given
    return None


@functools.lru_cache(maxsize=64)
def _protected_workspace(workspace: Path, home: str) -> bool:
    # The home folder is part of the key: it decides which Library/Keychains is protected.
    return protected_folder(workspace) is not None


def protected_on_disk(workspace: Path, path: Path) -> bool:
    """Whether path is protected once each existing component takes its stored name.

    A case-insensitive volume opens a stored name through spellings that
    protected_path cannot list, so file tools check the stored names as well.
    Components that do not exist yet keep the given name.
    """
    try:
        relative = path.relative_to(workspace).parts
    except ValueError:
        return False
    if _protected_workspace(workspace, os.path.expanduser("~")):
        return True
    current = workspace
    for part in relative:
        names = stored_names(current, part)
        if not names:
            return False
        if any(protected_path(workspace, current / name) for name in names):
            return True
        current = current / names[0]
    return False


def fingerprint(action: dict) -> str:
    value = {
        "tool": action["call"]["name"],
        "arguments": action["call"]["arguments"],
        "effects": action["effects"],
        "cwd": action["cwd"],
        "targets": action["targets"],
        "exec": action.get("exec"),
    }
    if "bindings" in action:
        value["bindings"] = action["bindings"]
    if "grant" in action:
        value["grant"] = action["grant"]
    if "hook" in action:
        value["hook"] = action["hook"]
    return hashlib.sha256(
        json.dumps(
            value, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False
        ).encode()
    ).hexdigest()


def prepared(
    call: dict,
    effects: list,
    cwd: Path | str,
    targets: list | None = None,
    execution: dict | None = None,
    summary: str = "",
    *,
    bindings: dict | None = None,
    grant: str | None = None,
    hook: bool = False,
) -> dict:
    """Prepare an action for approval.

    ``grant`` names what a "remember for this session" answer covers when it is
    wider than this exact action, such as one web host; it is part of the
    fingerprint. Without it, a remembered answer covers only the exact action.
    ``hook`` marks the run of a configured hook (a tool named ``hook:NAME``): it may
    run in Plan, which reaches a hook only for a read, and in TDD in a
    read-only sandbox of its own (see PolicyState.check); it is part of the
    fingerprint too.
    """
    action = {
        "call": copy.deepcopy(call),
        "effects": sorted(effects, key=EFFECT_ORDER.index),
        "cwd": str(cwd),
        "targets": targets or [],
        "summary": summary,
    }
    if execution is not None:
        action["exec"] = execution
    if bindings:
        action["bindings"] = copy.deepcopy(bindings)
    if grant:
        action["grant"] = grant
    if hook:
        action["hook"] = True
    action["fingerprint"] = fingerprint(action)
    return action


# The three approval modes, as the switch between them and the status line name them.
MODE_NAMES = {"ask": "Ask", "auto": "Auto", "sandbox": "Sandbox"}


def approval_mode(approval: str, enforcement: dict) -> str:
    """Which of the three modes a setting is: "ask", "auto" or "sandbox".

    Ask and Auto run commands on this computer. Sandbox mode is any approval inside
    the OS sandbox, as settings saved before it existed store it: Auto, or Ask, with
    OS isolation. Its approval only says how Ask asks after /ask.
    """
    if enforcement.get("kind") == "os":
        return "sandbox"
    return "auto" if approval == "auto" else "ask"


def validate_approval(approval: str, enforcement: dict) -> None:
    if enforcement.get("kind") == "os" and enforcement.get("fs") not in {
        "read_only",
        "workspace_write",
    }:
        raise GearFifthError(
            "isolation_unavailable",
            "Sandbox requires OS isolation with read-only or workspace-only writes",
        )


def runs_later(workspace: Path, action: dict) -> str | None:
    """One line saying why another tool runs a file this action changes, else None.

    Such a file runs later, outside Gear Fifth's approvals and sandbox: when the
    folder opens in an editor, on a commit, when a development container starts,
    or when packages are installed.

    A change is judged by the file that will run, whatever name the write uses: by
    the path as given and fully resolved, read from the root with the workspace's
    own folders included (a session started in .husky asks as one above it does);
    by every symbolic link, followed to its end, that sits in a place of a folder
    from the root down to the file or in a hooks folder of its repository and leads
    to the file or to a folder that holds it; and by the Git configuration in effect
    for its repository: every file of it, includes too, the hooks folders it names,
    and the programs that its command settings name by a path. Places are looked up
    by name in each folder above the file, never by listing those folders, and a
    place folder is scanned within PLACE_SCAN_LIMIT entries; a check that cannot
    finish within its bounds asks.
    """
    cache: dict = {}
    for target in action.get("targets", []):
        if target.get("access") == "read":
            continue
        path = Path(target["path"])
        try:
            path.relative_to(workspace)
        except ValueError:
            continue
        reason = _target_reason(path, target, action["call"], cache)
        if reason is not None:
            return f"Runs later outside Gear Fifth: {reason}."
    return None


def _target_reason(path: Path, target: dict, call: dict, cache: dict) -> str | None:
    names = [fold(part) for part in path.parts[1:]]
    reason = _place_reason(names, path, target, call) or _git_directory_place(path)
    if reason is None:
        budget = {"entries": PLACE_SCAN_LIMIT}
        reason = _linked_place(path, target, call, budget) or _git_reason(
            path, target, call, cache, budget
        )
        if reason is None and budget["entries"] < 0:
            reason = "the places that could run this file hold too many entries to check"
    return reason


def _place_reason(names: list[str], path: Path, target: dict, call: dict) -> str | None:
    """Why a file is run later when it is reached by these folded names, else None;
    package.json, .gitattributes and .gitmodules are judged by the change itself."""
    reason = _runs_later_name(names)
    if reason is None and names:
        if names[-1] == "package.json":
            reason = _install_scripts_change(path, target, call)
        elif names[-1] == ".gitattributes":
            reason = _attributes_change(path, target, call)
        elif names[-1] == ".gitmodules":
            reason = _submodules_change(path, target, call)
    return reason


def _git_directory(folder: Path) -> bool:
    """Whether folder is a Git directory: it holds HEAD, objects and refs."""
    try:
        return (
            (folder / "HEAD").is_file()
            and (folder / "objects").is_dir()
            and (folder / "refs").is_dir()
        )
    except (OSError, ValueError):
        return False


def _git_directory_place(path: Path) -> str | None:
    """Why Git runs path: it lies in the hooks folder of the nearest Git directory
    above it, or is that directory's config, else None. A worktree's own folders,
    such as a worktree kept inside a bare repository, are not the Git directory's."""
    for folder in path.parents:
        if not _git_directory(folder):
            continue
        rest = [fold(part) for part in path.relative_to(folder).parts]
        if rest[0] == "hooks":
            return GIT_HOOKS
        if rest in (["config"], ["config.worktree"]) or (
            len(rest) == 3 and rest[0] == "worktrees" and rest[2] == "config.worktree"
        ):
            return GIT_CONFIGURATION
        return None
    return None


GIT_HOOKS = "Git runs the files in a repository's hooks folder as hooks"
GIT_CONFIGURATION = (
    "Git runs the commands that its configuration names, such as core.fsmonitor, "
    "core.pager, a filter or an alias that starts with !"
)
# Folder places, where every file runs later, and file places, by their path below a
# folder: a symbolic link at one of them, or inside such a folder, makes the file it
# leads to that place. Only these exact entries are read, so a large folder such as
# ~/.vscode (which holds editor extensions) is never listed.
PLACE_FOLDERS = (
    (".husky",),
    (".githooks",),
    (".devcontainer",),
    (".yarn", "releases"),
    (".yarn", "plugins"),
)
PLACE_FILES = (
    (".vscode", "tasks.json"),
    (".vscode", "launch.json"),
    ".devcontainer.json",
    *sorted(PRE_COMMIT_FILES),
    *sorted(PACKAGE_TOOL_FILES),
    *(
        f"{dot}lefthook{local}.{extension}"
        for dot in ("", ".")
        for local in ("", "-local")
        for extension in ("yml", "yaml", "json", "jsonc", "toml")
    ),
    "package.json",
    ".gitattributes",
    ".gitmodules",
)
# Entries of place and hooks folders that one check reads; past it, the change asks.
PLACE_SCAN_LIMIT = 4096
PLACE_SCAN_DEPTH = 8


def _resolved(path: Path) -> Path | None:
    try:
        return Path(os.path.realpath(path))
    except (OSError, ValueError):
        return None


def _links_into(folder: Path, path: Path, budget: dict):
    """Each (link, rest) under folder, read without following links: a symbolic link
    whose end is path (rest ()) or a folder that holds path (rest: path's parts below
    it). The folder itself counts as a link when it is one."""
    real = _resolved(folder)
    if real is not None and real != folder and path != real and path.is_relative_to(real):
        yield folder, path.relative_to(real).parts
    if real is None or not real.is_dir():
        return
    pending = [(real, folder, 0)]
    while pending:
        current, shown, depth = pending.pop()
        try:
            with os.scandir(current) as entries:
                listed = list(entries)
        except OSError:
            continue
        budget["entries"] -= len(listed)
        if budget["entries"] < 0:
            return
        for entry in listed:
            seen = shown / entry.name
            try:
                link = entry.is_symlink()
                directory = not link and entry.is_dir(follow_symlinks=False)
            except OSError:
                continue
            if link:
                end = _resolved(Path(entry.path))
                if end is not None and (end == path or path.is_relative_to(end)):
                    yield seen, path.relative_to(end).parts
            elif directory and depth < PLACE_SCAN_DEPTH:
                pending.append((Path(entry.path), seen, depth + 1))


def _linked_place(path: Path, target: dict, call: dict, budget: dict) -> str | None:
    """Why another tool runs path when a symbolic link that sits in a place of a
    folder above it leads to it: a place folder that is a link (.husky -> hooks), a
    link inside a place folder (.husky/pre-commit -> ../check.sh, also through linked
    folders and chains), or a file place that is a link (.pre-commit-config.yaml ->
    tools/pre-commit.yaml). Places are looked up by name, never by listing the folder."""
    for folder in path.parents:
        for name in PLACE_FOLDERS:
            place = folder.joinpath(*name)
            if not os.path.lexists(place):
                continue
            for link, rest in _links_into(place, path, budget):
                seen = [fold(part) for part in (link.parts[1:] + rest)]
                reason = _place_reason(seen, path, target, call)
                if reason is not None:
                    return reason
            if budget["entries"] < 0:
                return None
        for name in PLACE_FILES:
            # A file place below a folder place (.vscode/tasks.json) can lead to a file
            # that this change creates: the folder decides.
            first = folder / (name[0] if isinstance(name, tuple) else name)
            place = folder.joinpath(*name) if isinstance(name, tuple) else first
            if place != path and os.path.lexists(first) and _resolved(place) == path:
                reason = _place_reason([fold(part) for part in place.parts[1:]], path, target, call)
                if reason is not None:
                    return reason
    return None


# Git's system configuration: GIT_CONFIG_SYSTEM, else the vendors' usual places
# (Debian and most Linux, Homebrew on Apple silicon and Intel, Apple's Command Line
# Tools and Xcode).
GIT_SYSTEM_CONFIGS = (
    "/etc/gitconfig",
    "/opt/homebrew/etc/gitconfig",
    "/usr/local/etc/gitconfig",
    "/Library/Developer/CommandLineTools/usr/share/git-core/gitconfig",
    "/Applications/Xcode.app/Contents/Developer/usr/share/git-core/gitconfig",
)
GIT_INCLUDE_DEPTH = 10  # as Git: "exceeded maximum include depth (10)"
GIT_CONFIG_FILES = 64  # configuration files one check reads
GIT_CONFIG_BYTES = 256 << 10  # bytes of configuration one check reads, all files together
# Settings whose value is a command that Git runs (section, key), "*" for any
# subsection; aliases count when they start with "!", submodule.*.update too.
GIT_COMMAND_SETTINGS = {
    ("core", "fsmonitor"),
    ("core", "pager"),
    ("core", "editor"),
    ("core", "sshcommand"),
    ("core", "askpass"),
    ("core", "gitproxy"),
    ("core", "alternaterefscommand"),
    ("sequence", "editor"),
    ("pager", "*"),
    ("alias", "*"),
    ("credential", "helper"),
    ("diff", "external"),
    ("diff", "command"),
    ("diff", "textconv"),
    ("difftool", "cmd"),
    ("difftool", "path"),
    ("mergetool", "cmd"),
    ("mergetool", "path"),
    ("merge", "driver"),
    ("filter", "clean"),
    ("filter", "smudge"),
    ("filter", "process"),
    ("gpg", "program"),
    ("gpg", "defaultkeycommand"),
    ("hook", "command"),
    ("interactive", "difffilter"),
    ("sendemail", "smtpserver"),
    ("sendemail", "sendmailcmd"),
    ("sendemail", "tocmd"),
    ("sendemail", "cccmd"),
    ("browser", "cmd"),
    ("browser", "path"),
    ("man", "cmd"),
    ("man", "path"),
    ("uploadpack", "packobjectshook"),
    ("remote", "uploadpack"),
    ("remote", "receivepack"),
    ("submodule", "update"),
}
GIT_ESCAPES = {"n": "\n", "t": "\t", "b": "\b", '"': '"', "\\": "\\"}


GIT_HEADER = re.compile(r"\[([^\]]*)\](.*)")
GIT_KEY = re.compile(r"([A-Za-z][A-Za-z0-9-]*)[ \t]*(=?)(.*)")
GIT_PLAIN = re.compile(r'[^"\\#;]*')  # a value without quotes, escapes or comments


def _git_value(raw: str) -> str:
    """A value as Git reads it: quotes keep spaces and comment characters, \\n \\t
    \\b \\" \\\\ are escapes, # or ; outside quotes starts a comment, and spaces
    outside quotes are kept between words but not at the ends."""
    if GIT_PLAIN.fullmatch(raw):
        return raw.strip(" \t\r").replace("\t", " ")
    value, spaces, quoted, index = [], 0, False, 0
    while index < len(raw):
        char = raw[index]
        index += 1
        if char == "\\" and index < len(raw):
            value.append(" " * spaces + GIT_ESCAPES.get(raw[index], raw[index]))
            spaces, index = 0, index + 1
        elif char == '"':
            quoted = not quoted
        elif char in "#;" and not quoted:
            break
        elif char in " \t\r" and not quoted:
            spaces += 1 if value else 0
        else:
            value.append(" " * spaces + char)
            spaces = 0
    return "".join(value)


def _parse_git_config(text: str):
    """Each (section, subsection, key, value) of Git configuration text, as Git reads
    it: lines end at a line feed, a backslash before it continues the line, a section
    header may be followed by a key on the same line, and a key without = has the
    value None. Section and key are lowercased; see _git_value for values. Lines are
    read with regular expressions, character by character only where a value has
    quotes, escapes or comments."""
    lines = text.split("\n")
    index, section, subsection = 0, "", None
    while index < len(lines):
        line = lines[index].rstrip("\r")
        index += 1
        while line.endswith("\\") and (len(line) - len(line.rstrip("\\"))) % 2:
            line = line[:-1] + (lines[index].rstrip("\r") if index < len(lines) else "")
            index += 1
        line = line.lstrip(" \t")
        if not line or line[0] in "#;":
            continue
        header = GIT_HEADER.match(line)
        if header:
            name, _, rest = header.group(1).strip().partition(" ")
            if rest.strip().startswith('"'):
                quoted = rest.strip()[1:]
                section = name.lower()
                subsection = re.sub(
                    r"\\(.)", r"\1", quoted[:-1] if quoted.endswith('"') else quoted
                )
            elif "." in name:
                section, subsection = (part.lower() for part in name.split(".", 1))
            else:
                section, subsection = name.lower(), None
            line = header.group(2).lstrip(" \t")
            if not line or line[0] in "#;":
                continue
        match = GIT_KEY.match(line)
        if match is None:
            continue
        key, equals, raw = match.groups()
        yield section, subsection, key.lower(), _git_value(raw) if equals else None


def _read_git_config(file: Path, state: dict, depth: int) -> None:
    """Read one configuration file and its includes into state, within its bounds.

    Every file is recorded, also a missing one, since creating it changes Git's
    configuration. A file is read once per check (all values are kept, so the order
    of includes does not matter); past GIT_INCLUDE_DEPTH, GIT_CONFIG_FILES or
    GIT_CONFIG_BYTES the check is incomplete, and the change asks.
    """
    real = _resolved(file)
    if real is None:
        return
    if depth > GIT_INCLUDE_DEPTH or len(state["files"]) >= GIT_CONFIG_FILES:
        state["complete"] = False
        return
    if real in state["files"]:
        return
    state["files"].add(real)
    try:
        data = b"".join(_blocks(real, state["bytes"]))
    except OSError:
        return
    if len(data) > state["bytes"]:
        state["complete"] = False
        return
    state["bytes"] -= len(data)
    for section, subsection, key, value in _parse_git_config(data.decode("utf-8", "replace")):
        state["values"].append((section, subsection, key, value, file.parent))
        if key == "path" and section in {"include", "includeif"} and value:
            # The same include again adds nothing: it was read (or is being read).
            if (file.parent, value) in state["includes"]:
                continue
            state["includes"].add((file.parent, value))
            # Conditional includes count whatever their condition: more files are asked.
            included = Path(os.path.expanduser(value))
            _read_git_config(
                included if included.is_absolute() else file.parent / included, state, depth + 1
            )


def _git_repository(path: Path, cache: dict) -> dict | None:
    """What Git reads for the repository that holds path, or None outside one."""
    for work_tree in path.parents:
        marker = work_tree / ".git"
        try:
            if _git_directory(work_tree):
                git_dir, work_tree = work_tree, None  # a bare repository
                break
            if marker.is_dir():
                git_dir = marker
                break
            if marker.is_file():
                text = b"".join(_blocks(marker, 4096)).decode("utf-8", "replace").strip()
                if not text.startswith("gitdir:"):
                    return None
                git_dir = Path(os.path.realpath(work_tree / text[len("gitdir:") :].strip()))
                break
        except (OSError, ValueError):
            return None
    else:
        return None
    cached = str(git_dir)
    if cached in cache:
        return cache[cached]
    common = git_dir
    try:
        shared = b"".join(_blocks(git_dir / "commondir", 4096)).decode("utf-8", "replace").strip()
        if shared:
            common = Path(os.path.realpath(git_dir / shared))
    except (OSError, ValueError):
        pass
    home = Path(os.path.expanduser("~"))
    xdg = Path(os.environ.get("XDG_CONFIG_HOME") or home / ".config")
    files: list = []
    if not os.environ.get("GIT_CONFIG_NOSYSTEM"):
        system = os.environ.get("GIT_CONFIG_SYSTEM")
        files += [Path(system)] if system else [Path(name) for name in GIT_SYSTEM_CONFIGS]
    if os.environ.get("GIT_CONFIG_GLOBAL"):
        files.append(Path(os.path.expanduser(os.environ["GIT_CONFIG_GLOBAL"])))
    else:
        files += [xdg / "git" / "config", home / ".gitconfig"]
    files += [common / "config", git_dir / "config.worktree"]
    state = {
        "files": set(),
        "includes": set(),
        "values": [],
        "bytes": GIT_CONFIG_BYTES,
        "complete": True,
    }
    for file in files:
        _read_git_config(file, state, 0)
    try:
        count = int(os.environ.get("GIT_CONFIG_COUNT") or 0)
    except ValueError:
        count = 0
    for number in range(min(count, 256)):
        name = os.environ.get(f"GIT_CONFIG_KEY_{number}", "")
        section, _, rest = name.partition(".")
        subsection, _, key = rest.rpartition(".")
        state["values"].append(
            (
                section.lower(),
                subsection or None,
                key.lower(),
                os.environ.get(f"GIT_CONFIG_VALUE_{number}"),
                Path.cwd(),
            )
        )
    base = work_tree or git_dir
    hooks, programs = {_resolved(common / "hooks")}, {}
    attributes = {_resolved(xdg / "git" / "attributes")}
    for section, _subsection, key, value, _folder in state["values"]:
        if not value:
            continue
        if (section, key) == ("core", "hookspath"):
            folder = Path(os.path.expanduser(value))
            hooks.add(_resolved(folder if folder.is_absolute() else base / folder))
        elif (section, key) == ("init", "templatedir"):
            folder = Path(os.path.expanduser(value))
            hooks.add(_resolved((folder if folder.is_absolute() else base / folder) / "hooks"))
        elif (section, key) == ("core", "attributesfile"):
            file = Path(os.path.expanduser(value))
            attributes.add(_resolved(file if file.is_absolute() else base / file))
        elif (section, key) in GIT_COMMAND_SETTINGS or (section, "*") in GIT_COMMAND_SETTINGS:
            # "!" starts a shell command: always for aliases and submodule updates, and
            # also accepted by credential helpers and others; a leading "!" is dropped.
            if section in {"alias", "submodule"} and not value.startswith("!"):
                continue
            command = value[1:] if value.startswith("!") else value
            found: list = []
            _scan_commands(command, Path("/"), [base], found, 0)
            for file in found:
                programs.setdefault(Path(file), f"{section}.{key}")
    info = {
        "files": state["files"],
        "complete": state["complete"],
        "hooks": {folder for folder in hooks if folder is not None},
        "programs": programs,
        "attributes": {file for file in attributes if file is not None},
    }
    cache[cached] = info
    return info


def _git_reason(path: Path, target: dict, call: dict, cache: dict, budget: dict) -> str | None:
    """Why Git runs path, by the configuration in effect for its repository."""
    repository = _git_repository(path, cache)
    if repository is None:
        return None
    if path in repository["files"]:
        return GIT_CONFIGURATION
    for folder in repository["hooks"]:
        if path != folder and path.is_relative_to(folder):
            return GIT_HOOKS
        if any(True for _ in _links_into(folder, path, budget)):
            return GIT_HOOKS
    if path in repository["programs"]:
        return f"Git runs this file as the command that {repository['programs'][path]} names"
    if path in repository["attributes"]:
        return _attributes_change(path, target, call)
    if not repository["complete"]:
        return (
            "Git's configuration for this repository is too large or includes too deeply to check"
        )
    return None


# Attributes that select a driver, whose command Git's configuration names.
DRIVER_ATTRIBUTE = re.compile(r"(?<![^\s])(filter|diff|merge)=(\S+)")


def _change_texts(path: Path, target: dict, call: dict) -> tuple[str, str] | None:
    """The text before and after a write or edit of path, or None when unknown."""
    arguments = call.get("arguments") or {}
    if call.get("name") not in {"write", "edit"}:
        return None
    before = ""
    if target.get("access") != "create":
        try:
            data = b"".join(_blocks(path, PACKAGE_READ_LIMIT))
        except OSError:
            return None
        expected = (target.get("precondition") or {}).get("sha256")
        if len(data) > PACKAGE_READ_LIMIT or hashlib.sha256(data).hexdigest() != expected:
            return None
        before = data.decode("utf-8", "replace")
    if call["name"] == "write":
        after = arguments.get("content")
    else:
        old, new = arguments.get("old"), arguments.get("new")
        if not isinstance(old, str) or not isinstance(new, str) or not old or old not in before:
            return None
        after = before.replace(old, new, 1)
    return (before, after) if isinstance(after, str) else None


def _attributes_change(path: Path, target: dict, call: dict) -> str | None:
    """Judge a Git attributes file by the drivers it selects: a change that selects a
    filter, diff or merge driver for more files asks, other changes stay quiet."""
    texts = _change_texts(path, target, call)
    if texts is None:
        return "Git may run the filter, diff and merge drivers that this attributes file selects"

    def drivers(text):
        return {
            (line.split(None, 1)[0], *match.groups())
            for line in text.split("\n")
            if line.strip() and not line.lstrip().startswith("#")
            for match in DRIVER_ATTRIBUTE.finditer(line)
        }

    if drivers(texts[1]) - drivers(texts[0]):
        return "Git runs the filter, diff and merge drivers that this attributes file selects"
    return None


SUBMODULE_COMMAND = re.compile(r"^\s*update\s*=\s*!|ext::", re.IGNORECASE | re.MULTILINE)


def _submodules_change(path: Path, target: dict, call: dict) -> str | None:
    """Judge .gitmodules by what it can make run: an update command (update = !...)
    or an ext:: URL, which older Git or protocol.ext.allow run."""
    texts = _change_texts(path, target, call)
    if texts is None:
        return "Git may run the update commands and ext:: URLs that .gitmodules names"
    if len(SUBMODULE_COMMAND.findall(texts[1])) > len(SUBMODULE_COMMAND.findall(texts[0])) or (
        SUBMODULE_COMMAND.search(texts[1]) and texts[0] != texts[1]
    ):
        return "Git runs the update commands and ext:: URLs that .gitmodules names"
    return None


def _runs_later_name(names: list[str]) -> str | None:
    for name in names:
        if name in HOOK_FOLDERS:
            return HOOK_FOLDERS[name]
        if name == ".devcontainer":
            return DEV_CONTAINER
    if any(
        names[i : i + 2] in ([".yarn", "releases"], [".yarn", "plugins"])
        for i in range(len(names) - 1)
    ):
        return "Yarn runs the files in .yarn/releases and .yarn/plugins on every command"
    last = names[-1] if names else ""
    if last == ".devcontainer.json":
        return DEV_CONTAINER
    if last in PRE_COMMIT_FILES:
        return "pre-commit runs the hooks this file lists when you commit"
    if LEFTHOOK_FILE.fullmatch(last):
        return "lefthook runs the commands this file lists from Git hooks, such as on commit"
    if last in PACKAGE_TOOL_FILES:
        return PACKAGE_TOOL_FILES[last]
    if len(names) >= 2 and names[-2] == ".vscode" and last in EDITOR_FILES:
        return EDITOR_FILES[last]
    return None


def _install_scripts(text: str) -> dict | None:
    """The install-time scripts of package.json text, or None when it is not JSON.

    Python's parser accepts all JSON that npm's accepts once a byte order mark is
    removed, so text that fails here gives npm no scripts to run.
    """
    try:
        value = json.loads(text.removeprefix("﻿"))
    except ValueError:
        return None
    scripts = value.get("scripts") if isinstance(value, dict) else None
    if not isinstance(scripts, dict):
        return {}
    return {name: scripts[name] for name in INSTALL_SCRIPTS if name in scripts}


# A JSON or JSON5 escape inside a name: a backslash and u with four hex digits, a
# backslash and x with two, or a backslash before a letter.
NAME_ESCAPE = re.compile(r"\\u([0-9a-fA-F]{4})|\\x([0-9a-fA-F]{2})|\\(?=[A-Za-z:])")


def _names_install_script(text: str) -> bool:
    """Whether text that is not JSON names an install-time script, as a whole word,
    quoted or not, also when a name is written with escapes (``"post\\u0069nstall"``)."""
    plain = NAME_ESCAPE.sub(
        lambda match: chr(int(match[1] or match[2], 16)) if match[1] or match[2] else "", text
    )
    return any(
        re.search(rf"(?<![\w-]){re.escape(name)}(?![\w-])", plain) for name in INSTALL_SCRIPTS
    )


def _install_scripts_change(path: Path, target: dict, call: dict) -> str | None:
    """Judge a package.json change by its install-time scripts, so other edits stay quiet.

    The action is bound to the file's current hash (its precondition), so the
    content judged here is the content the tool will change. Anything that cannot
    be judged counts as a change.
    """
    unknown = "package managers may run install scripts from this package.json"
    arguments = call.get("arguments") or {}
    if call.get("name") not in {"write", "edit"}:
        return unknown
    before = ""
    if target.get("access") != "create":
        expected = (target.get("precondition") or {}).get("sha256")
        try:
            data = b"".join(_blocks(path, PACKAGE_READ_LIMIT))
        except OSError:
            return unknown
        if len(data) > PACKAGE_READ_LIMIT or hashlib.sha256(data).hexdigest() != expected:
            return unknown
        before = data.decode("utf-8", "replace")
    if call["name"] == "write":
        after = arguments.get("content")
    else:
        old, new = arguments.get("old"), arguments.get("new")
        if not isinstance(old, str) or not isinstance(new, str) or not old or old not in before:
            return unknown
        after = before.replace(old, new, 1)
    if not isinstance(after, str):
        return unknown
    try:
        previous, scripts = _install_scripts(before) or {}, _install_scripts(after)
        if scripts is None:
            # Not JSON for npm; a lenient package manager might still read it.
            return unknown if _names_install_script(after) else None
        changed = [name for name in scripts if scripts[name] != previous.get(name)]
    except RecursionError:
        # Nested deeper than Python's parser or comparison goes: not judged.
        return unknown
    if not changed:
        return None
    plural = "s" if len(changed) > 1 else ""
    return (
        f"package managers run the {', '.join(changed)} script{plural} of package.json on install"
    )


# Shell words: no full parsing, only what a word scan needs. Operators split words;
# quotes are removed; a newline separates commands as ";" does.
OPERATOR_CHARS = set("();<>|&")
ASSIGNMENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*=.*", re.DOTALL)


def _shell_words(text: str) -> list[str] | None:
    lexer = shlex.shlex(text.replace("\n", " ; "), posix=True, punctuation_chars=True)
    lexer.whitespace_split = True
    lexer.commenters = ""
    try:
        return list(lexer)
    except ValueError:
        return None


def command_words(text: str) -> list[tuple[str, bool]] | None:
    """Each word of a shell command with whether it is in program position.

    The program of a simple command is its first word after variable assignments
    and after `env` with its options. A word after a redirection operator names a
    file, not a program. None when the text cannot be split into words.
    """
    words = _shell_words(text)
    if words is None:
        return None
    result, program, redirected = [], True, False
    for word in words:
        if word and set(word) <= OPERATOR_CHARS:
            if "<" in word or ">" in word:
                redirected = True
            else:
                program, redirected = True, False
            continue
        if redirected:
            result.append((word, False))
            redirected = False
        elif program and (ASSIGNMENT.fullmatch(word) or word == "env" or word.startswith("-")):
            # `env -i NAME=value program`: the program is still to come.
            result.append((word, False))
        else:
            result.append((word, program))
            program = False
    return result


def _command_text(action: dict) -> str | None:
    if "execute" not in action.get("effects", []):
        return None
    command = (action.get("call", {}).get("arguments") or {}).get("command")
    return command if isinstance(command, str) else None


def script_files(workspace: Path, action: dict) -> list[str] | None:
    """Workspace files a command runs, or None when the command cannot be read.

    Listed are each program named by a path, each interpreter's script and the files
    its options load, and a file an interpreter reads as standard input. For example
    `./build.sh`, `bash -euo pipefail build.sh`, `python3 -W ignore tool.py`,
    `timeout 5 sh build.sh`, `sh -c 'sh build.sh'` and `sh < build.sh` each list one
    file; `python3 -m pytest` and `npm test` list none. Paths resolve against the
    command's folder and against each folder a `cd` names before them. Files outside
    the workspace are not listed: a remembered answer covers only workspace content.

    None means a remembered answer cannot be tied to what the command runs: the text
    does not split into words, a program, script or `cd` folder is computed when it
    runs (`sh $SCRIPT`, `./*.sh`), an interpreter runs what a pipe gives it, an
    interpreter changes folder (`ruby -C dir`), or a wrapper has an option not listed
    in WRAPPERS.
    """
    text = _command_text(action)
    if text is None:
        return []
    found: list[str] = []
    readable = _scan_commands(text, workspace, [Path(action["cwd"])], found, 0)
    return None if readable is False else found


def _scan_commands(text: str, workspace: Path, folders: list | None, found: list, depth: int):
    """Add the files that text runs to found; return False when that cannot be read.

    ``folders`` are where a relative path may resolve, or None after a `cd` to a
    folder this scan cannot know. Otherwise the folders after the text are returned,
    for the commands that follow it.
    """
    words = _shell_words(text)
    if words is None or depth > 3:
        return False
    # Simple commands, each with its words, its standard input file and the operator
    # before it. `< file` is standard input; other redirection targets do not run.
    commands, words_of, stdin, before, redirected = [], [], None, None, None
    for word in words:
        if word and set(word) <= OPERATOR_CHARS:
            if "<" in word or ">" in word:
                redirected = word
                continue
            if word == "(" and not words_of and before in {"|", "|&"}:
                continue  # `... | (sh)`: the subshell reads the pipe
            commands.append((words_of, stdin, before))
            words_of, stdin, before = [], None, word
        elif redirected is not None:
            stdin = word if redirected == "<" else stdin
            redirected = None
        else:
            words_of.append(word)
    commands.append((words_of, stdin, before))
    for words_of, stdin, before in commands:
        folders = _scan_simple(words_of, stdin, before, workspace, folders, found, depth)
        if folders is False:
            return False
    return folders


def _bind(word: str, workspace: Path, folders: list | None, found: list) -> bool:
    """Add the workspace file a word names, from each folder; False when unreadable."""
    if EXPANDED.search(word):
        return False
    word = os.path.expanduser(word)
    if not os.path.isabs(word) and folders is None:
        return False
    for folder in [Path("/")] if os.path.isabs(word) else folders:
        try:
            path = Path(os.path.realpath(folder / word))
        except (OSError, ValueError):
            continue
        if path.is_relative_to(workspace) and str(path) not in found:
            found.append(str(path))
    return True


def _scan_simple(words, stdin, before, workspace, folders, found, depth):
    """Scan one simple command; return the folders after it, or False when unreadable."""
    index = 0
    while index < len(words) and (
        ASSIGNMENT.fullmatch(words[index]) or words[index] in SHELL_KEYWORDS
    ):
        index += 1
    while index < len(words) and os.path.basename(words[index]) in WRAPPERS:
        wrapper = os.path.basename(words[index])
        if "/" in words[index] and not _bind(words[index], workspace, folders, found):
            return False
        values, flags, positional = WRAPPERS[wrapper]
        index += 1
        while index < len(words) and words[index].startswith("-"):
            option = words[index]
            index += 1
            if option == "--":
                break
            if wrapper == "command" and option in {"-v", "-V"}:
                return folders  # only says which program a name runs
            if option in values:
                index += 1
            elif not (
                option in flags
                or option.startswith("--")
                and "=" in option
                or wrapper == "nice"
                and option[1:].isdigit()
                or wrapper == "stdbuf"
                and option[:2] in {"-i", "-o", "-e"}
            ):
                return False  # an option not listed may take a value
        while wrapper == "env" and index < len(words) and ASSIGNMENT.fullmatch(words[index]):
            index += 1
        index += positional
    if index >= len(words):
        return folders
    program, arguments = words[index], words[index + 1 :]

    def bind(word: str) -> bool:
        return _bind(word, workspace, folders, found)

    if program in {"cd", "pushd"}:
        named = [word for word in arguments if word == "-" or not word.startswith("-")]
        target = named[0] if named else "~"
        if folders is None or target == "-" or EXPANDED.search(target):
            return None  # a folder this scan cannot know
        target = os.path.expanduser(target)
        added = [Path(target)] if os.path.isabs(target) else [folder / target for folder in folders]
        # The command may still run in an earlier folder, if the cd fails or ran in ( ).
        return [*folders, *added]
    if program == "eval":
        return _scan_commands(" ".join(arguments), workspace, folders, found, depth + 1)
    if EXPANDED.search(program):
        return False
    name = os.path.basename(program)
    family = next(
        (kind or name for pattern, kind in INTERPRETER_FAMILIES if pattern.fullmatch(name)), None
    )
    if "/" in program and not bind(program):
        return False
    if family is None:
        return folders
    script = _interpreter_script(family, arguments, bind)
    if script is False:
        return False
    if isinstance(script, tuple):  # inline code; a shell's is read as commands
        return _scan_commands(script[0], workspace, folders, found, depth + 1)
    if script is not None:
        return folders if bind(script) else False
    if stdin is not None:
        return folders if bind(stdin) else False
    # Neither a script nor a file as input: what a pipe gives it cannot be read.
    return False if before in {"|", "|&"} else folders


def _interpreter_script(family: str, arguments: list[str], bind):
    """The script an interpreter runs: a word; (code,) for inline code, which is
    empty unless a shell runs it; None when it reads standard input; False when
    unreadable.

    Files that options load are bound as they are found. After an option not listed
    in OPTION_SYNTAX, the next word may be its value or the script: it is bound, and
    the word after it is read as the script.
    """
    if family == "source":
        return arguments[0] if arguments else None
    syntax = OPTION_SYNTAX[family]
    letters = syntax.get("letters")
    index, maybe_value = 0, False
    while index < len(arguments):
        word = arguments[index]
        index += 1
        if word == "--":
            return arguments[index] if index < len(arguments) else None
        if word == "-":
            return None  # the program comes from standard input
        if not (word.startswith("-") or letters and family != "python" and word[:1] == "+"):
            if maybe_value:
                maybe_value = False
                if not bind(word):
                    return False
                continue
            if word in syntax.get("subcommands", ()):
                continue
            return word
        maybe_value = False
        if word.startswith("--") and "=" in word:
            continue
        if word in syntax.get("unreadable", ()):
            return False
        if word in syntax.get("code", ()):
            return (arguments[index] if family == "fish" and index < len(arguments) else "",)
        if word in syntax.get("file", ()) or word in syntax.get("value", ()):
            if word in syntax.get("file", ()) and index < len(arguments):
                if not bind(arguments[index]):
                    return False
            index += 1
            continue
        if not letters or word.startswith("--"):
            maybe_value = True
            continue
        # Combined letters. Python takes a value from the rest of the word or the next
        # word; a shell's value letters each take the next word, its code comes last.
        code = False
        for position, letter in enumerate(word[1:], 1):
            if letter in letters["stdin"]:
                return None
            if letter not in letters["code"] and letter not in letters["value"]:
                continue
            if family == "python":
                if letter in letters["code"]:
                    return ("",)
                if position + 1 == len(word):
                    index += 1  # the value is the next word
                break
            if letter in letters["code"]:
                code = True
            else:
                index += 1
        if code:
            return (arguments[index] if index < len(arguments) else "",)
    return None


def _blocks(path: Path | str, limit: int | None = None):
    """Yield a regular file's content in blocks; nothing when it is not a regular file.

    The file opens without blocking, so a named pipe in its place cannot stall the
    caller, and its type is checked on the open descriptor.
    """
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_CLOEXEC)
    except (OSError, ValueError):
        return
    with os.fdopen(fd, "rb") as file:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return
        read = 0
        while limit is None or read <= limit:
            block = file.read(1 << 20 if limit is None else min(1 << 20, limit + 1 - read))
            if not block:
                return
            read += len(block)
            yield block


def file_digest(path: str) -> str | None:
    """The SHA-256 of a regular file's content; None when it is missing or not a file."""
    digest, found = hashlib.sha256(), False
    try:
        for block in _blocks(path):
            digest.update(block)
            found = True
        if not found and not stat.S_ISREG(os.stat(path).st_mode):
            return None
    except (OSError, ValueError):
        return None
    return digest.hexdigest()


# Paths that commands name all the time and that change nothing outside.
QUIET_PATHS = {"/dev/null", "/dev/stdin", "/dev/stdout", "/dev/stderr", "/dev/tty", "/dev/zero"}
QUIET_PATHS |= {"/dev/random", "/dev/urandom"}
# System program folders: a program run from one is not a reach outside the workspace.
SYSTEM_PROGRAMS = ("/bin/", "/sbin/", "/usr/bin/", "/usr/sbin/", "/usr/local/bin/")
SYSTEM_PROGRAMS += ("/opt/homebrew/bin/",)
REACH_LABELS = (
    ("data", "Gear Fifth or Git data"),
    ("credential", "credential files"),
    ("outside", "paths outside the workspace"),
)


def _reach(word: str, cwd: Path, workspace: Path, home: Path) -> str | None:
    """Classify one word: Gear Fifth or Git data, a credential file, outside, or None."""
    target = Path(word)
    names = [fold(part) for part in target.parts]
    if (
        target.is_relative_to(workspace)
        and ".." not in target.parts
        and _timeline_metadata_index(_folded_parts(workspace)) is not None
        and not protected_path(workspace, workspace)
    ):
        names = names[len(workspace.parts) :]
    if any(name in METADATA_NAMES for name in names):
        return "data"
    if any(_protected_name(name) for name in names) or any(
        names[end - len(store) : end] == list(store)
        for store in CREDENTIAL_STORES
        for end in range(len(store), len(names) + 1)
    ):
        return "credential"
    if word == "~" or word.startswith("~/"):
        path = home / word[2:]
    elif word.startswith("~"):
        return "outside"  # another user's home folder
    elif word.split("/")[0] in {"$HOME", "${HOME}"}:
        path = home / word.partition("/")[2]
    elif word.startswith("/"):
        top = word.split("/")[1] if word != "/" else ""
        # "/api/v1" in a pattern names nothing on this machine.
        if word in QUIET_PATHS or word.startswith("/dev/fd/") or not os.path.lexists("/" + top):
            return None
        path = Path(word)
    elif "/" in word or ".." in Path(word).parts:
        path = cwd / word
    else:
        return None
    try:
        resolved = Path(os.path.realpath(path))
    except (OSError, ValueError):
        return None
    return None if resolved.is_relative_to(workspace) else "outside"


def reach_note(workspace: Path, action: dict) -> str | None:
    """One line naming what a command's words reach outside the workspace, else None.

    This is a word scan, not a shell parser: it reads absolute paths, `~`, `$HOME`,
    `..` and protected names, as written. Variables other than HOME, globs and
    command substitutions are not expanded. Information only: it decides nothing.
    """
    text = _command_text(action)
    if text is None:
        return None
    words = command_words(text)
    if words is None:
        words = [(word, False) for word in text.split()]
    cwd, home = Path(action["cwd"]), Path(os.path.expanduser("~"))
    found: dict[str, list[str]] = {}
    for word, program in words:
        # A quoted word with spaces, such as `sh -c '...'`, is read word by word too;
        # a lone "/" inside one is text, as in "a / b".
        parts = [word, *(part for part in word.split() if part != "/" and part != word)]
        pieces = [piece for part in parts for piece in (part, part.partition("=")[2])]
        for piece in dict.fromkeys(piece for piece in pieces if piece):
            if program and piece.startswith(SYSTEM_PROGRAMS):
                continue
            kind = _reach(piece, cwd, workspace, home)
            if kind is not None and piece not in found.setdefault(kind, []):
                found[kind].append(piece)
    parts = []
    for kind, label in REACH_LABELS:
        if found.get(kind):
            shown = [shown_path(piece[:80], None) for piece in found[kind][:3]]
            more = " …" if len(found[kind]) > 3 else ""
            parts.append(f"{label}: {', '.join(shown)}{more}")
    return "Names " + "; ".join(parts) if parts else None


# Auto runs commands on this computer, so a command that reaches what the sandbox
# kept closed is asked too (_command_note): a protected file, by name in its words, and
# what makes Git or a package tool run a program later.
PRINTED_TEXT = {"echo", "printf"}  # their words are text, apart from redirections
LAUNCHERS = {"npx", "pnpx", "bunx"}
GIT_PROGRAM_SETTINGS = re.compile(
    r"core\.(?:hookspath|fsmonitor|pager|editor|sshcommand|askpass)|sequence\.editor|"
    r"credential\..*helper|gpg\..*program|alias\..+|filter\..+|diff\..+\.(?:textconv|command)|"
    r"merge\..+\.driver|include\.path|includeif\..+",
    re.IGNORECASE,
)


def _search_pattern(words: list[str]) -> int | None:
    """Skip only an unambiguous search pattern. A pattern file (-f), paths,
    or unfamiliar options still go through the protected-file checks.
    """
    if not words:
        return None
    program = os.path.basename(words[0])
    if program not in {"grep", "rg"}:
        return None
    # grep -r searches recursively, whereas rg -r consumes a replacement.
    switches = "nHiFwxvlc" + ("rREh" if program == "grep" else "")
    for index, word in enumerate(words[1:], 1):
        if word in ("-e", "--regexp", "--"):
            return index + 1
        if not word.startswith("-"):
            # A later -e or -f can turn the first operand into an input file.
            # Expansions can introduce more options at run time.
            if any(arg.startswith(("-", "$", "`")) for arg in words[index:]):
                return None
            return index
        if word in ("--line-number", "--ignore-case", "--fixed-strings", "--word-regexp"):
            continue
        if len(word) < 2 or any(letter not in switches for letter in word[1:]):
            return None
    return None


def _later_program(words: list[str]) -> str | None:
    """Why a program that a command runs makes Git or npm run something later, else None."""
    while words and (ASSIGNMENT.fullmatch(words[0]) or words[0] in WRAPPERS):
        words = words[1:]
    if not words:
        return None
    program, rest = os.path.basename(words[0]), words[1:]
    if program in LAUNCHERS or program in {"pnpm", "yarn"} and rest[:1] in (["exec"], ["dlx"]):
        rest = [word for word in rest if word not in {"exec", "dlx"} and not word.startswith("-")]
        program, rest = (os.path.basename(rest[0]), rest[1:]) if rest else ("", [])
    if program == "husky" or program == "simple-git-hooks":
        return GIT_HOOKS
    if (
        program == "pre-commit"
        and "install" in rest
        or program == "lefthook"
        and rest[:1]
        in (
            ["install"],
            ["add"],
        )
    ):
        return GIT_HOOKS
    if program == "git":
        while rest[:1] and rest[0].startswith("-"):
            rest = rest[2:] if rest[0] in {"-C", "-c"} else rest[1:]
        if rest[:1] == ["config"] and classifier.git_config_writes(rest[1:]):
            if any(GIT_PROGRAM_SETTINGS.fullmatch(word) for word in rest[1:]):
                return GIT_CONFIGURATION
    if program in {"npm", "pnpm"}:
        names = [
            word.removeprefix("scripts.").partition("=")[0]
            for word in rest[2:]
            if word.startswith("scripts.")
        ]
        if rest[:1] == ["set-script"]:
            names = rest[1:2]
        if (rest[:2] == ["pkg", "set"] or rest[:1] == ["set-script"]) and set(names) & set(
            INSTALL_SCRIPTS
        ):
            return "package managers run the install scripts of package.json on install"
    return None


def _named_file(piece: str, workspace: Path) -> str | None:
    """Why Auto asks about a word that names a file, else None. Only the part below the
    workspace counts for a path inside it, which may itself lie in such a folder (a team
    subagent's staged copy lies in ~/.gearfifth)."""
    if "://" in piece:
        return None
    path = Path(piece)
    if path.is_absolute() and path.is_relative_to(workspace):
        path = path.relative_to(workspace)
    names = [fold(part) for part in path.parts]
    if ".gearfifth" in names:
        return "protected"
    if ".git" in names:
        rest = names[names.index(".git") + 1 :]
        if rest[:1] == ["hooks"]:
            return f"Runs later outside Gear Fifth: {GIT_HOOKS}."
        if rest[:1] in (["config"], ["config.worktree"]):
            return f"Runs later outside Gear Fifth: {GIT_CONFIGURATION}."
        return None
    if (
        any(_protected_name(name) for name in names)
        or any(
            names[end - len(store) : end] == list(store)
            for store in CREDENTIAL_STORES
            for end in range(len(store), len(names) + 1)
        )
        or any(names[i : i + 2] == ["library", "keychains"] for i in range(len(names)))
    ):
        return "protected"
    reason = _runs_later_name(names)
    return f"Runs later outside Gear Fifth: {reason}." if reason else None


def _command_note(workspace: Path, words: list[str], paths: list[str]) -> str | None:
    """Check program arguments separately from redirections and assignments."""
    reason = _later_program(words)
    if reason is not None:
        return f"Runs later outside Gear Fifth: {reason}."
    if words and os.path.basename(words[0]) in PRINTED_TEXT:
        words = words[:1]
    pattern = _search_pattern(words)
    for index, word in enumerate((*words, *paths)):
        if index < len(words) and index == pattern:
            continue
        for piece in dict.fromkeys(piece for piece in (word, word.partition("=")[2]) if piece):
            found = _named_file(piece, workspace)
            if found == "protected":
                return f"Names a protected file: {shown_path(piece[:80], None)}"
            if found is not None:
                return found
    return None


# Arguments that choose which part of one request's result the model reads: the
# request sent is the same, so a declined request is declined for every value.
CONTINUATION_ARGUMENTS = {"web_fetch": {"start"}}


def always_asked(verdict) -> bool:
    """Whether a label is asked under every setting: destructive, or unknown for a
    command or path the rules cannot see through. An external tool the rules do not
    know follows its own rule (the MCP rule) instead."""
    if verdict is None:
        return False
    if verdict.label == classifier.DESTRUCTIVE:
        return True
    return verdict.label == classifier.UNKNOWN and verdict.effect != classifier.U_TOOL


def classification_note(verdict) -> str | None:
    """The line a question shows for a label, or None."""
    if verdict is None:
        return None
    if verdict.label == classifier.DESTRUCTIVE:
        return f"{CANNOT_UNDO}: {verdict.reason}"
    if always_asked(verdict):
        return f"{NOT_CHECKED}: {verdict.reason}"
    if verdict.effect in {
        classifier.C_UNDO_DELETE,
        classifier.C_UNDO_OVERWRITE,
        *STOPPED_BY_READ_ONLY.values(),
    }:
        return verdict.reason[:1].upper() + verdict.reason[1:]
    return None


def consequence(classification: dict) -> str:
    """The one line of strict mode's second question."""
    part = " ".join(str(classification.get("part") or "").split())
    if len(part) > 80:
        part = part[:79] + "…"
    effect = classification.get("effect") or "changes something"
    subject = part or "This action"
    return f"Are you sure? {subject} {effect}, and Gear Fifth cannot undo it."


def decline_key(action: dict) -> str:
    """What a decline covers in the current task: the exact action, apart from the
    arguments in CONTINUATION_ARGUMENTS."""
    ignored = CONTINUATION_ARGUMENTS.get(action["call"]["name"])
    if not ignored:
        return action["fingerprint"]
    arguments = action["call"].get("arguments") or {}
    call = {**action["call"], "arguments": {k: v for k, v in arguments.items() if k not in ignored}}
    return fingerprint({**action, "call": call})


def grant_key(action: dict) -> str:
    """What a remembered answer covers: the action's own grant, or the exact action."""
    return action.get("grant", action["fingerprint"])


class PolicyState:
    def __init__(
        self,
        workspace: Path | str,
        mode: str = "plan",
        approval: str = "always",
        enforcement: dict | None = None,
        *,
        command_rules: dict | None = None,
        deny_unapproved: bool = False,
    ):
        self.workspace = Path(workspace).resolve(strict=True)
        self.mode, self.approval = mode, approval
        self.enforcement = enforcement or {"kind": "host"}
        validate_approval(approval, self.enforcement)
        self.revision = 0
        self.denied_tools: set[str] = set()
        rules = command_rules or {}
        for effect in ("allow", "ask", "deny"):
            entries = rules.get(effect, [])
            if not isinstance(entries, list) or not all(map(classifier.literal_command, entries)):
                raise GearFifthError("invalid_arguments", f"Invalid command_rules.{effect}")
        self.command_allow = frozenset(rules.get("allow", ()))
        self.command_restrictions = tuple(
            (effect, tuple(pattern.split()))
            for effect in ("deny", "ask")
            for pattern in rules.get(effect, ())
        )
        self.deny_unapproved = deny_unapproved
        # MCP uses (mcp_grant keys) that run without a question: the trusted_tools of
        # the user's own configuration, never of a project file. A policy change keeps
        # them, as it keeps denied_tools; only answers given in the session are dropped.
        self.trusted_tools: set[str] = set()
        # Remembered fingerprints, each with the digests of the workspace files its
        # command runs: a remembered answer covers the script content it was given for.
        self.grants: dict[str, dict[str, str | None]] = {}
        self.pending: dict[str, dict] = {}
        # What the user declined in the current task (decline_key), and how many times.
        self.declined: set[str] = set()
        self.declines = 0
        # Strict mode: a destructive action is asked twice (set_strict).
        self.strict = False

    def _change(self, actor: str) -> None:
        if actor not in {"user", "config"}:
            raise GearFifthError(
                "policy_denied", "Only the user or trusted configuration can change policy"
            )
        self.revision += 1
        self.grants.clear()
        self.pending.clear()

    def begin_task(self) -> None:
        """Forget the declines of the previous task; remembered answers stay."""
        self.declined.clear()
        self.declines = 0

    def decline(self, action: dict) -> int:
        """Record that the user declined this exact action; return this task's count.

        The identical action is then refused without a question until the task ends,
        also when only an argument that pages its result differs (decline_key).
        """
        self.declined.add(decline_key(action))
        self.declines += 1
        return self.declines

    def _remembered(self, action: dict) -> bool:
        """Whether a remembered answer covers the action, the files it runs unchanged.

        A changed script drops the answer, so the next run is a question again.
        """
        key = grant_key(action)
        files = self.grants.get(key)
        if files is None:
            return False
        if all(file_digest(path) == digest for path, digest in files.items()):
            return True
        del self.grants[key]
        return False

    def _mcp_permission(
        self, action: dict, server: str, operation: str, tool: str | None, revision: str | None
    ) -> str | None:
        """Where the user allowed this MCP use, in configuration or for this session.

        An answer given in the session counts only for the exact declaration it was
        given for (the grant carries the declaration's revision, see mcp_grant).
        Listing a server's tools is allowed with any allowance for that server: the
        user already let it run, and a listing runs none of its tools.
        """
        if mcp_grant(server, operation, tool) in self.trusted_tools:
            return "trusted_tools"
        if revision and action.get("grant") == mcp_grant(server, operation, tool, revision):
            if self._remembered(action):
                return "session"
        if operation != "list":
            return None
        standing = f"mcp {server} "
        session = mcp_grant(server, "list", revision=revision).removesuffix("list")
        if any(key.startswith(standing) for key in self.trusted_tools):
            return "trusted_tools"
        if revision and any(key.startswith(session) for key in self.grants):
            return "session"
        return None

    def forget_mcp_server(self, server: str, *, trusted: bool = False) -> list[str]:
        """Drop the session's answers for every declaration of ``server``; with
        ``trusted``, its trusted_tools too. Returns the trusted entries dropped, as
        written (tool names, or resources/read)."""
        for key in [
            key for key in self.grants if key.startswith((f"mcp {server}@", f"mcp {server} "))
        ]:
            del self.grants[key]
        dropped = []
        if trusted:
            for key in sorted(k for k in self.trusted_tools if k.startswith(f"mcp {server} ")):
                self.trusted_tools.discard(key)
                rest = key[len(f"mcp {server} ") :]
                dropped.append(
                    rest.removeprefix("tool ") if rest != "resources" else RESOURCES_ENTRY
                )
        return dropped

    def trusted_for(self, server: str) -> list[str]:
        """The trusted_tools entries of ``server`` this session holds, as written."""
        entries = []
        for key in sorted(k for k in self.trusted_tools if k.startswith(f"mcp {server} ")):
            rest = key[len(f"mcp {server} ") :]
            entries.append(rest.removeprefix("tool ") if rest != "resources" else RESOURCES_ENTRY)
        return entries

    def _mcp_note(self, mcp) -> str | None:
        """Why an MCP use is asked under Auto, or refused in Sandbox mode; None on Ask."""
        if mcp is None:
            return None
        if self.enforcement.get("kind") == "os":
            return MCP_IN_SANDBOX
        return MCP_UNDER_AUTO if self.approval == "auto" else None

    def set_mode(self, mode: str, actor: str = "user") -> None:
        if mode not in MODES:
            raise GearFifthError("invalid_arguments", "Unknown mode")
        self._change(actor)
        self.mode = mode

    def set_approval(self, approval: str, actor: str = "user") -> None:
        validate_approval(approval, self.enforcement)
        self._change(actor)
        self.approval = approval

    def set_strict(self, strict: bool, actor: str = "user") -> None:
        """Turn strict mode on or off. Open questions expire; remembered answers stay,
        since they never cover a destructive action."""
        if actor not in {"user", "config"}:
            raise GearFifthError(
                "policy_denied", "Only the user or trusted configuration can change policy"
            )
        self.revision += 1
        self.pending.clear()
        self.strict = bool(strict)

    def classify(self, action: dict, restorable=None, *, inspect_command=None):
        """The fixed-rule label of a prepared action (classifier.Verdict), or None for
        a hook, which runs a program the user configured."""
        if "hook" in action:
            if inspect_command:
                classifier.classify(
                    "shell",
                    action["call"]["arguments"],
                    self.workspace,
                    inspect_command=inspect_command,
                )
            return None
        call = action["call"]
        arguments = call.get("arguments")
        if call["name"] in {"shell", "background"} and isinstance(arguments, dict):
            arguments = {**arguments, "cwd": action["cwd"]}
        temp = list(classifier.TEMP_DIRS)
        env = ((action.get("exec") or {}).get("command") or {}).get("env") or {}
        if isinstance(env, dict) and isinstance(env.get("TMPDIR"), str) and env["TMPDIR"]:
            temp.append(env["TMPDIR"])
        verdict = classifier.classify(
            call["name"],
            arguments,
            self.workspace,
            temp_dirs=temp,
            restorable=restorable,
            inspect_command=inspect_command,
        )
        enforcement = (action.get("exec") or {}).get("enforcement") or {}
        if (
            verdict.label != classifier.DESTRUCTIVE
            or verdict.effect not in STOPPED_BY_READ_ONLY
            or enforcement.get("kind") != "os"
            or enforcement.get("fs") != "read_only"
        ):
            return verdict
        # A read-only sandbox refuses every change to the workspace's files: deleting or
        # replacing them cannot happen, so it is not "cannot be undone". Read again as if
        # each such path could be put back; what else the command does keeps its label.
        again = classifier.classify(
            call["name"], arguments, self.workspace, temp_dirs=temp, restorable=self._held
        )
        if again.label == classifier.DESTRUCTIVE:
            return verdict
        if again.label == classifier.UNKNOWN:
            return again
        effect = STOPPED_BY_READ_ONLY[verdict.effect]
        return classifier.Verdict(
            classifier.CHANGE,
            f"{effect}: {verdict.part}" if verdict.part else effect,
            verdict.part,
            effect,
        )

    def _held(self, path: str) -> bool:
        """Whether a read-only sandbox refuses every change to ``path`` (a real path or
        a glob pattern): a place in the workspace, outside the folders such a sandbox
        lets commands write (its scratch folders and the sandbox cache)."""
        if any(character in path for character in "*?["):
            return all(self._held(match) for match in glob.glob(path))
        real = os.path.realpath(path)
        if not _within(real, str(self.workspace)):
            return False
        return not any(
            _within(real, writable) or _within(writable, real)
            for writable in _sandbox_writable(Path.home())
        )

    def confirmation(self, request: dict) -> dict | None:
        """Strict mode's second question, after a yes to ``request``; None otherwise."""
        if not request.get("strict") or request.get("confirm"):
            return None
        line = consequence(request["classification"])
        second = {
            "id": f"approval-{uuid.uuid4().hex}",
            "action": copy.deepcopy(request["action"]),
            "policy_revision": self.revision,
            "reason": line,
            "scopes": ["once"],
            "confirm": True,
            "classification": copy.deepcopy(request["classification"]),
            "notes": [line],
        }
        self.pending[second["id"]] = second
        return second

    def set_denied_tools(self, tools: set[str], actor: str = "user") -> None:
        self._change(actor)
        self.denied_tools = set(tools)

    def check(self, action: dict, spec: dict | None = None) -> str | None:
        if action.get("fingerprint") != fingerprint(action):
            raise GearFifthError("invalid_arguments", "Action fingerprint is invalid")
        effects = action["effects"]
        if spec and (
            action["call"]["name"] != spec["name"] or effects != spec["effects"] or not effects
        ):
            raise GearFifthError(
                "invalid_arguments", "Prepared action does not match registered tool capabilities"
            )
        if action["call"]["name"] in self.denied_tools:
            raise GearFifthError("policy_denied", "Tool is explicitly denied")
        # A hook runs a program the user configured, also in Plan and Docs, which
        # reach one only for a read; only an action Gear Fifth prepared for a hook says so.
        hook = "hook" in action
        if hook and (action["hook"] is not True or not action["call"]["name"].startswith("hook:")):
            raise GearFifthError("invalid_arguments", "Only a configured hook runs as a hook")
        # What the mode allows comes from its row in the mode table.
        rules = MODES.get(self.mode)
        if (
            rules is not None
            and rules.tools is not None
            and action["call"]["name"] not in rules.tools
            and not hook
        ):
            raise GearFifthError("mode_forbidden", rules.refusal)
        if rules is not None and rules.read_only and any(e != "read" for e in effects) and not hook:
            raise GearFifthError("mode_forbidden", rules.refusal)
        if "background" in effects and not (rules is not None and rules.background):
            raise GearFifthError("mode_forbidden", "Background commands require Build mode")
        # MCP is asked in the OS sandbox instead (see MCP_TOOL); other external tools
        # stay off there.
        if "external" in effects and (
            rules is not None
            and not rules.external
            or self.enforcement != {"kind": "host"}
            and action["call"]["name"] != MCP_TOOL
        ):
            raise GearFifthError(
                "policy_denied", "External tools require Build mode with host execution"
            )
        for value in [action["cwd"], *(t["path"] for t in action["targets"])]:
            path = Path(value)
            if (
                not path.is_absolute()
                or ".." in path.parts
                or not path.is_relative_to(self.workspace)
            ):
                raise GearFifthError(
                    "path_outside_workspace",
                    "Prepared paths must be normalized and inside the workspace",
                )
            if protected_path(self.workspace, path):
                raise GearFifthError("policy_denied", "Protected metadata or credential path")
        for target in action["targets"]:
            if target["access"] != "read" and "write" not in effects:
                raise GearFifthError(
                    "invalid_arguments", "Writable targets require the write effect"
                )
        execution = action.get("exec")
        if ("execute" in effects) != (execution is not None):
            raise GearFifthError(
                "invalid_arguments", "Command actions require an exact execution context"
            )
        # Gear Fifth may run a command read-only: the same backend with narrower file access.
        narrower = execution and (
            action.get("read_only")
            and execution["enforcement"] == {**self.enforcement, "fs": "read_only"}
        )
        # In TDD on this machine a hook runs in an OS sandbox with read-only files, which
        # only narrows what it may do; nothing else may bring an isolation of its own.
        narrower = narrower or bool(
            execution
            and hook
            and self.mode == "tdd"
            and self.enforcement == {"kind": "host"}
            and execution["enforcement"].get("kind") == "os"
            and execution["enforcement"].get("fs") == "read_only"
        )
        if execution and (
            (execution["enforcement"] != self.enforcement and not narrower)
            or execution["command"]["cwd"] != action["cwd"]
        ):
            raise GearFifthError(
                "policy_denied", "Execution context does not match active backend and directory"
            )
        if self.enforcement.get("kind") == "os":
            if self.enforcement.get("fs") == "read_only" and "write" in effects:
                raise GearFifthError("policy_denied", "Read-only isolation forbids file changes")
            if not self.enforcement.get("network") and "network" in effects:
                raise GearFifthError("policy_denied", "Network access is disabled")
        command = _command_text(action)
        if command and self.command_restrictions:
            rule = classifier.command_restriction(
                command, self.workspace, action["cwd"], self.command_restrictions
            )
            if rule == "deny":
                raise GearFifthError("policy_denied", "Blocked by command_rules.deny")
            if rule == "ask":
                if self.enforcement.get("kind") == "os":
                    raise GearFifthError(
                        "policy_denied",
                        "command_rules.ask requires approval. " + SANDBOX_ASKS_NOTHING,
                    )
                return rule
        # Only a literal foreground command at the workspace root can earn an
        # exception to Ask. No normalization, wrappers, extra arguments or redirects.
        if (
            command in self.command_allow
            and action["call"]["name"] == "shell"
            and action["cwd"] == str(self.workspace)
            and self.approval == "remember"
            and self.enforcement.get("kind") == "host"
            and execution["command"].get("program") == "/bin/sh"
            and execution["command"].get("args") == ["-c", command]
        ):
            return "allow"
        return None

    def evaluate(self, action: dict, spec: dict, *, restorable=None, include_source=False) -> dict:
        """Allow, refuse or ask. ``restorable`` (from undo) says which paths /undo can
        put back, so deleting only those is not marked as destructive."""
        try:
            rule = self.check(action, spec)
        except GearFifthError as error:
            return {"decision": "deny", "error": error.to_dict()}
        if action["effects"] == ["read"]:
            return {"decision": "allow"}
        # A remembered answer can cover more than this exact action, such as any page
        # of one site, so a decline in this task is checked first.
        if decline_key(action) in self.declined:
            error = GearFifthError("approval_rejected", DECLINED_EARLIER + "\n" + ASK_INSTEAD)
            return {"decision": "deny", "error": error.to_dict()}
        # A destructive action, or a command the rules cannot see through, is asked on
        # Ask and under Auto, remembered answers included. Sandbox mode asks nothing: its
        # sandbox holds what a command does, and what it cannot hold is refused.
        sandboxed = self.enforcement.get("kind") == "os"
        inspect = (self.approval == "auto" or rule == "allow") and not sandboxed
        noted = None

        def inspect_command(words, paths):
            # Each parsed command can name a protected file, even when nested
            # inside printed text. Keep the first reason for the approval.
            nonlocal noted
            if noted is None:
                noted = _command_note(self.workspace, words, paths)

        verdict = self.classify(
            action, restorable, inspect_command=inspect_command if inspect else None
        )
        # A temporary undo snapshot can soften a deletion for this task. It
        # must never turn a saved command into a standing grant to delete.
        if rule == "allow" and restorable is not None and always_asked(self.classify(action)):
            rule = None
        marked = always_asked(verdict)
        # A workspace script the rules cannot read is pinned by its content instead:
        # never run by Auto alone, but "s" covers it while the script is unchanged.
        pinned = (
            marked
            and verdict.label == classifier.UNKNOWN
            and verdict.effect == classifier.U_SCRIPT
            and bool(script_files(self.workspace, action))
        )
        # A file that other tools run later is asked about under every setting.
        later = runs_later(self.workspace, action)
        # Stopping a job that runs outside Sandbox mode's sandbox acts on this machine.
        outside = (
            JOB_OUTSIDE
            if sandboxed
            and action["call"]["name"] == "job_stop"
            and (action.get("bindings") or {}).get("job_enforcement") != self.enforcement
            else None
        )
        # An MCP use is asked unless the user allowed it; Auto also offers s for it.
        mcp = mcp_use(action)
        if mcp is not None:
            source = self._mcp_permission(action, *mcp)
            allowed = source is not None
        elif sandboxed:
            source = "sandbox"
            allowed = True
        elif pinned:
            source = "session"
            allowed = self.approval in {"remember", "auto"} and self._remembered(action)
        elif rule == "allow":
            source = "command_rules.allow"
            allowed = True
        elif self.approval == "auto":
            source = "auto"
            allowed = True
        else:
            source = "session"
            allowed = self.approval == "remember" and self._remembered(action)
        # A tool the user trusts by name is still asked when it cannot be undone, such
        # as one whose name says it deletes; the question says why.
        trusted = (
            marked
            and mcp is not None
            and mcp_grant(mcp[0], mcp[1], mcp[2]) in self.trusted_tools
            and TRUSTED_BUT_ASKED.format(tool=mcp[2])
        )
        if marked and not pinned and (mcp is not None or not sandboxed):
            allowed = False
        if rule != "ask" and later is None and outside is None and noted is None and allowed:
            if include_source:
                return {"decision": "allow", "permission_source": source}
            return {"decision": "allow"}
        if sandboxed:
            notes = [
                note
                for note in (
                    classification_note(verdict) if mcp is not None else None,
                    trusted,
                    later,
                    outside,
                    self._mcp_note(mcp),
                    SANDBOX_ASKS_NOTHING,
                )
                if note
            ]
            error = GearFifthError("policy_denied", "\n".join(notes))
            return {"decision": "deny", "error": error.to_dict()}
        if self.deny_unapproved:
            reason = "command_rules.ask requires approval" if rule == "ask" else "Approval required"
            error = GearFifthError("policy_denied", reason + " but --deny-unapproved is active")
            return {"decision": "deny", "error": error.to_dict()}
        notes = [
            note
            for note in (
                classification_note(verdict),
                "Approval required by command_rules.ask" if rule == "ask" else None,
                trusted,
                later,
                outside,
                noted,
                None if noted else reach_note(self.workspace, action),
                None if trusted else self._mcp_note(mcp),
            )
            if note
        ]
        strict = self.strict and verdict is not None and verdict.label == classifier.DESTRUCTIVE
        if strict:
            notes.insert(1, STRICT_NEXT)
        # A remembered answer never covers a file that runs later, nor a command whose
        # files cannot be read (script_files), so none is offered for them.
        remember = (
            (self.approval == "remember" or self.approval == "auto" and (mcp is not None or pinned))
            and rule != "ask"
            and noted is None
            and later is None
            and (pinned or not marked)
            and script_files(self.workspace, action) is not None
        )
        request = {
            "id": f"approval-{uuid.uuid4().hex}",
            "action": copy.deepcopy(action),
            "policy_revision": self.revision,
            "reason": "\n".join([REASON, *notes]),
            "scopes": ["once", "session"] if remember else ["once"],
        }
        if verdict is not None:
            request["classification"] = verdict._asdict()
        if strict:
            request["strict"] = True
        if notes:
            # One line each, shown with the question by every frontend that shows notes.
            request["notes"] = notes
        self.pending[request["id"]] = request
        if include_source and rule == "ask":
            return {"decision": "ask", "request": request, "permission_source": "command_rules.ask"}
        return {"decision": "ask", "request": request}

    def resolve(self, request_id: str, action: dict, response: dict, actor: str = "user") -> None:
        if actor != "user":
            raise GearFifthError("approval_rejected", "Approval must come from the user")
        request = self.pending.pop(request_id, None)
        if (
            request is None
            or request["policy_revision"] != self.revision
            or request["action"] != action
        ):
            raise GearFifthError("approval_rejected", "Approval expired or action changed")
        self.check(action)
        scope = response.get("scope")
        if response_decision(response) != "approve" or scope not in request["scopes"]:
            note = response.get("note")
            if response_decision(response) != "approve" and note and note != "User declined":
                # An answer given for the user, such as in JSON mode, says so.
                raise GearFifthError("approval_rejected", f"Not approved: {note}")
            raise GearFifthError("approval_rejected", "Not approved by the user")
        files = script_files(self.workspace, action)
        if scope == "session" and files is not None:
            self.grants[grant_key(action)] = {path: file_digest(path) for path in files}
