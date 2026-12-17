"""A timeline head names an immutable workspace and an exact point in a session journal."""

from __future__ import annotations

import asyncio
import fcntl
import hashlib
import json
import os
import stat
import subprocess
from contextlib import closing, contextmanager
from pathlib import Path

from .execution.storage import create_private_directories
from .protocol import GearFifthError
from .providers.common import redact_records
from .session import (
    MAX_LOG_BYTES,
    CheckpointBoundary,
    _open_regular,
    new_session_id,
    read_start,
    valid_checkpoint_label,
    validate_session_id,
)

TIMELINE_ERRORS = (GearFifthError, OSError, ValueError, subprocess.SubprocessError)


# Only group these events when the saved trees match. Manual saves and turn
# boundaries remain available even if their files and titles are identical.
_GROUPABLE = {
    "tool_finished",
    "tool_call_rejected",
    "plan_updated",
    "hook_finished",
    "session_resumed",
    "session_forked",
    "task_held",
}


def _private(path: Path):
    create_private_directories(path)
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise GearFifthError("session_io", f"Timelines need a private folder at {path}")


def _short(value, limit=90):
    return " ".join(redact_records(str(value or "")).split())[:limit]


def _error(message):
    return GearFifthError("invalid_arguments", message)


@contextmanager
def _database(path):
    import sqlite3

    try:
        with closing(sqlite3.connect(path, timeout=15)) as db, db:
            db.row_factory = sqlite3.Row
            yield db
    except sqlite3.Error as error:
        raise GearFifthError(
            "session_io", f"Could not access the timeline index. {error}"
        ) from error


class TimelineIndex:
    def __init__(self, sessions: Path):
        self.sessions = Path(sessions)
        self.root = self.sessions / "timelines"
        self.database = self.root / "index.sqlite3"
        self._initialized = False
        self._graph_nodes = (None, [])
        self._legacy_kinds = {}

    @contextmanager
    def connect(self):
        if not self._initialized:
            _private(self.root)
            fd = os.open(
                self.database, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600
            )
            try:
                info = os.fstat(fd)
                if (
                    not stat.S_ISREG(info.st_mode)
                    or info.st_uid != os.getuid()
                    or info.st_mode & 0o077
                ):
                    raise _error("The timeline index must be a private regular file")
            finally:
                os.close(fd)
        with _database(self.database) as db:
            if not self._initialized:
                db.executescript("""
                    CREATE TABLE IF NOT EXISTS branches (
                        session TEXT PRIMARY KEY, family TEXT NOT NULL, project TEXT NOT NULL,
                        workspace TEXT NOT NULL, name TEXT NOT NULL, head TEXT, base TEXT
                    );
                    CREATE INDEX IF NOT EXISTS branches_family ON branches(family);
                    CREATE INDEX IF NOT EXISTS branches_project ON branches(project);
                    CREATE INDEX IF NOT EXISTS branches_head ON branches(head);
                    CREATE TABLE IF NOT EXISTS branch_titles (
                        session TEXT PRIMARY KEY, title TEXT NOT NULL,
                        file_key TEXT, stamp TEXT, offset INTEGER NOT NULL DEFAULT 0
                    );
                    CREATE TRIGGER IF NOT EXISTS delete_branch_title AFTER DELETE ON branches
                    BEGIN DELETE FROM branch_titles WHERE session=OLD.session; END;
                    CREATE TABLE IF NOT EXISTS projects (id TEXT PRIMARY KEY, workspace TEXT NOT NULL);
                    CREATE TABLE IF NOT EXISTS checkpoints (
                        id TEXT PRIMARY KEY, family TEXT NOT NULL, session TEXT NOT NULL,
                        seq INTEGER NOT NULL, parent TEXT, tree TEXT NOT NULL,
                        label TEXT NOT NULL, ts_ms INTEGER NOT NULL
                    );
                    CREATE INDEX IF NOT EXISTS checkpoints_family ON checkpoints(family);
                    CREATE INDEX IF NOT EXISTS checkpoints_parent ON checkpoints(parent);
                    CREATE TABLE IF NOT EXISTS checkpoint_events (
                        id TEXT PRIMARY KEY, kind TEXT NOT NULL
                    );
                    CREATE TRIGGER IF NOT EXISTS delete_checkpoint_event AFTER DELETE ON checkpoints
                    BEGIN DELETE FROM checkpoint_events WHERE id=OLD.id; END;
                """)
                self._initialized = True
            yield db

    def branch(self, session):
        if not self.database.exists():
            return None
        with self.connect() as db:
            row = db.execute(
                """SELECT b.*,t.title FROM branches b LEFT JOIN branch_titles t USING(session)
                WHERE b.session=?""",
                (session,),
            ).fetchone()
        return dict(row) if row else None

    def _store_titles(self, updates):
        if not updates:
            return
        with self.connect() as db:
            db.executemany(
                """INSERT INTO branch_titles(session,title,file_key,stamp,offset)
                SELECT b.session,?,?,?,? FROM branches b WHERE b.session=? AND b.base=?
                ON CONFLICT(session) DO UPDATE SET title=excluded.title,file_key=excluded.file_key,
                    stamp=excluded.stamp,offset=excluded.offset
                WHERE branch_titles.title='' AND (excluded.title<>'' OR
                    (branch_titles.file_key IS ? AND branch_titles.stamp IS ?))""",
                updates,
            )

    def record_first_task(self, session, base, events, seq):
        from .timeline_titles import first_assignment

        title = first_assignment(events, base, seq)
        if title:
            self._store_titles([(title, None, None, 0, session, base, None, None)])
            # An earlier accepted dispatch can already own this name.
            saved = self.branch(session)
            return saved["title"] if saved and saved["base"] == base else None
        return None

    def name_assignment(self, session, task):
        """Persist an accepted assignment, respecting any earlier task from an older writer."""
        from .timeline_titles import branch_title, file_version, scan_title

        with self.connect() as db:
            row = db.execute(
                """SELECT b.session,b.base,t.title,t.file_key,t.stamp,t.offset
                FROM branches b LEFT JOIN branch_titles t USING(session) WHERE b.session=?""",
                (session,),
            ).fetchone()
        if not row or not row["base"]:
            return
        if row["title"]:
            return self.branch_display_name(session)
        path = self.sessions / (session + ".jsonl")
        info = path.lstat()
        found = scan_title(path, row, info)
        if found is None:
            if (row["file_key"], row["stamp"]) != file_version(info):
                return  # An unreadable journal cannot establish that this is its first task.
            found = "", row["file_key"], row["stamp"], row["offset"]
        first, key, stamp, offset = found
        if not first and offset != info.st_size:
            return  # A partly written message may already contain the first assigned task.
        self._store_titles(
            [
                (
                    first or branch_title(task),
                    key,
                    stamp,
                    offset,
                    session,
                    row["base"],
                    row["file_key"],
                    row["stamp"],
                )
            ]
        )
        return self.branch_display_name(session)

    def branch_display_name(self, session):
        """The current display name, including collisions with other already named forks."""
        from .timeline_titles import display_names

        with self.connect() as db:
            rows = db.execute(
                """SELECT b.session,b.name,t.title FROM branches b
                LEFT JOIN branch_titles t USING(session)
                WHERE b.family=(SELECT family FROM branches WHERE session=?)""",
                (session,),
            ).fetchall()
        heads = [{**dict(row), "title": redact_records(row["title"])} for row in rows]
        display_names(heads)
        return next((row["display_name"] for row in heads if row["session"] == session), None)

    def register(self, session, workspace):
        project = hashlib.sha256(os.fsencode(workspace)).hexdigest()
        with self.connect() as db:
            db.execute("INSERT OR IGNORE INTO projects VALUES(?,?)", (project, str(workspace)))
            db.execute(
                "INSERT OR IGNORE INTO branches(session,family,project,workspace,name) VALUES(?,?,?,?,?)",
                (session, session, project, str(workspace), "Main"),
            )
        return self.branch(session)

    def project_enabled(self, workspace):
        if not self.database.exists():
            return False
        project = hashlib.sha256(os.fsencode(workspace)).hexdigest()
        with self.connect() as db:
            return (
                db.execute("SELECT 1 FROM projects WHERE id=?", (project,)).fetchone() is not None
            )

    @contextmanager
    def project_lock(self, project, *, exclusive=False):
        # A newly pinned Git tree must stay pinned until its checkpoint row commits.
        folder = self.root / "projects" / project
        _private(folder)
        fd = os.open(folder / "checkpoints.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH)
            yield
        finally:
            os.close(fd)

    def files(self, branch):
        from .timeline_files import TimelineFiles

        folder = self.root / "projects" / branch["project"]
        _private(folder)
        return TimelineFiles(folder, Path(branch["workspace"]))

    def head_tree(self, branch):
        with self.connect() as db:
            row = db.execute(
                "SELECT tree FROM checkpoints WHERE id=?", (branch["head"],)
            ).fetchone()
        return row["tree"] if row else None

    def save(self, branch, event, previous, paths, label):
        with self.project_lock(branch["project"]):
            return self._save(branch, event, previous, paths, label)

    def _save(self, branch, event, previous, paths, label):
        key = f"{branch['session']}:{event['seq']}"
        tree = (
            previous
            if previous is not None and paths == ()
            else self.files(branch).capture(previous, paths)
        )
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            existing = db.execute("SELECT tree FROM checkpoints WHERE id=?", (key,)).fetchone()
            if existing:
                if existing["tree"] != tree:
                    raise _error("The workspace changed after this checkpoint was recorded")
                return key, tree
            db.execute(
                "INSERT INTO checkpoints VALUES(?,?,?,?,?,?,?,?)",
                (
                    key,
                    branch["family"],
                    branch["session"],
                    event["seq"],
                    branch["head"],
                    tree,
                    label,
                    event["ts_ms"],
                ),
            )
            db.execute(
                "INSERT INTO checkpoint_events VALUES(?,?)",
                (key, event.get("kind", {}).get("type", "")),
            )
            updated = db.execute(
                "UPDATE branches SET head=? WHERE session=? AND head IS ?",
                (key, branch["session"], branch["head"]),
            )
            if updated.rowcount != 1:
                raise _error("The timeline moved before the checkpoint could be saved")
        return key, tree

    def _legacy_events(self, session, points):
        # Only local entries can create this branch's checkpoints. A compact fork
        # may inherit a large journal, so avoid materializing it for the graph.
        path = self.sessions / f"{validate_session_id(session)}.jsonl"
        pending = {n["seq"]: n["id"] for n in points}
        with os.fdopen(_open_regular(path, os.O_RDONLY), "rb") as stream:
            end = min(os.fstat(stream.fileno()).st_size, MAX_LOG_BYTES)
            while pending and stream.tell() < end:
                line = stream.readline(end - stream.tell())
                if not line.endswith(b"\n"):
                    break
                event = json.loads(line)
                if not isinstance(event, dict) or event.get("session") != session:
                    continue
                seq, kind = event.get("seq"), event.get("kind")
                if type(seq) is int and seq in pending and isinstance(kind, dict):
                    if isinstance(kind.get("type"), str):
                        self._legacy_kinds[pending.pop(seq)] = kind["type"]

    def _annotate_history(self, nodes, branches):
        """Keep original links for forks and step lookups. Only the display skips quiet steps."""
        anchors = {row[key] for row in branches for key in ("base", "head")}
        # Before event types were indexed, even a manual save could have the same
        # label as a read. Consult the journal once and keep unknown points visible.
        missing = {}
        for n in nodes:
            if n["unchanged"] and n["kind"] is None and n["id"] not in self._legacy_kinds:
                missing.setdefault(n["session"], []).append(n)
        for session, points in missing.items():
            try:
                self._legacy_events(session, points)
            except (*TIMELINE_ERRORS, RecursionError):
                continue

        # Insertion order is parent first, including across forks. Resolve chains
        # in one pass even when many consecutive commands leave the files alone.
        visible = {}
        for n in reversed(nodes):
            parent = visible.get(n["parent"], n["parent"])
            kind = n.pop("kind") or self._legacy_kinds.get(n["id"])
            if n.pop("unchanged") and n["id"] not in anchors and kind in _GROUPABLE:
                n["activity_only"] = True
                visible[n["id"]] = parent
            else:
                visible[n["id"]] = n["id"]
            if parent != n["parent"]:
                n["summary_parent"] = parent

    def graph(self, session):
        from .runtime_settings import session_open_elsewhere
        from .timeline_titles import display_names, scan_title

        branch = self.branch(session)
        if not branch:
            return {"current": session, "nodes": [], "heads": []}
        with self.connect() as db:
            db.execute("BEGIN")
            branches = db.execute(
                """SELECT b.session,b.name,b.head,b.base,t.title,t.file_key,t.stamp,t.offset
                FROM branches b LEFT JOIN branch_titles t USING(session)
                WHERE b.family=? ORDER BY b.rowid""",
                (branch["family"],),
            ).fetchall()
            # Panel refreshes also detect a second terminal opening or closing.
            # Unchanged heads can reuse the full history while checking those lock states.
            signature = (branch["family"], tuple((r["session"], r["head"]) for r in branches))
            previous, nodes = self._graph_nodes
            if signature != previous:
                rows = db.execute(
                    """SELECT c.id,c.parent,c.session,c.seq,c.label,c.ts_ms,
                           c.tree=p.tree AS unchanged,e.kind
                    FROM checkpoints c LEFT JOIN checkpoints p ON p.id=c.parent
                    LEFT JOIN checkpoint_events e ON e.id=c.id
                    WHERE c.family=? ORDER BY c.rowid DESC""",
                    (branch["family"],),
                )
                nodes = [dict(row) for row in rows]
                self._annotate_history(nodes, branches)
                self._graph_nodes = (signature, nodes)
        heads, updates = [], []
        for row in branches:
            path = self.sessions / (row["session"] + ".jsonl")
            try:
                info = path.lstat()
            except FileNotFoundError:
                continue
            if not stat.S_ISREG(info.st_mode):
                continue
            title = row["title"]
            if row["base"] and not title and (found := scan_title(path, row, info)):
                title = found[0]
                updates.append((*found, row["session"], row["base"], row["file_key"], row["stamp"]))
            status = (
                "current"
                if row["session"] == session
                else "open"
                if session_open_elsewhere(path)
                else "saved"
            )
            heads.append(
                {
                    "session": row["session"],
                    "name": row["name"],
                    "node": row["head"],
                    "base": row["base"],
                    "status": status,
                    "can_assign": bool(row["base"]),
                    **({"title": redact_records(title)} if title else {}),
                }
            )
        self._store_titles(updates)
        display_names(heads)
        return {"current": session, "nodes": nodes, "heads": heads}

    def fork(self, active_session, node):
        owner = self.branch(active_session)
        if not owner:
            raise _error("Open Timelines to start recording checkpoints")
        with self.project_lock(owner["project"]):
            return self._fork(owner, node)

    def _history_source(self, db, point):
        source = point["session"]
        if (self.sessions / f"{source}.jsonl").is_file():
            return source
        # A descendant retains the exact journal prefix if its original owner is deleted.
        holders = db.execute(
            """
            WITH RECURSIVE descendants(id) AS (
                SELECT ? UNION ALL SELECT c.id FROM checkpoints c JOIN descendants d ON c.parent=d.id
            ) SELECT b.session FROM descendants d JOIN branches b ON b.head=d.id
            WHERE b.family=?""",
            (point["id"], point["family"]),
        )
        for row in holders:
            if (self.sessions / f"{row[0]}.jsonl").is_file():
                return row[0]
        raise _error("This checkpoint's session history is unavailable")

    def checkpoint_steps(self, active_session, node, *, grouped=False):
        from .session import load
        from .timeline_steps import completed_steps

        branch = self.branch(active_session)
        if not branch:
            raise _error("Open Timelines to start recording checkpoints")
        with self.connect() as db:
            db.execute("BEGIN")
            point = db.execute(
                """SELECT c.*, COALESCE(p.seq,0) AS previous_seq FROM checkpoints c
                LEFT JOIN checkpoints p ON p.id=c.parent WHERE c.id=? AND c.family=?""",
                (node, branch["family"]),
            ).fetchone()
            if point is None:
                raise _error("Choose a checkpoint from this timeline graph")
            source = self._history_source(db, point)
        events = load(self.sessions / f"{source}.jsonl")["events"]
        lower = point["previous_seq"]
        if grouped:
            nodes = {n["id"]: n for n in self.graph(active_session)["nodes"]}
            parent = nodes.get(node, {}).get("summary_parent")
            if parent in nodes:
                lower = nodes[parent]["seq"]
        if not 0 <= lower < point["seq"] <= len(events):
            raise _error("The session history for this checkpoint is incomplete")
        return {"node": node, "steps": completed_steps(events, lower, point["seq"])}

    def timeline_changes(self, active_session, before, after, path=None):
        """Compare two saved file trees in the caller's timeline family."""
        branch = self.branch(active_session)
        if not branch or not all(isinstance(point, str) and point for point in (before, after)):
            raise _error("Choose two saved checkpoints from this timeline graph")
        project = branch["project"]
        if not (self.root / "projects" / project / "objects.git").is_dir():
            raise _error("The saved files for these checkpoints are unavailable")
        # Deletion takes the exclusive project lock before unpinning a tree.
        # Its contents stay available throughout this request even if a head advances.
        with self.project_lock(project):
            with self.connect() as db:
                rows = db.execute(
                    """SELECT c.id,c.tree,p.workspace FROM branches b
                    JOIN projects p ON p.id=b.project JOIN checkpoints c ON c.family=b.family
                    WHERE b.session=? AND b.project=? AND c.id IN (?,?)""",
                    (active_session, project, before, after),
                ).fetchall()
            trees = {row["id"]: row["tree"] for row in rows}
            if before not in trees or after not in trees:
                raise _error("One of these checkpoints is unavailable in this timeline graph")
            result = {"before": before, "after": after}
            if path is None and trees[before] == trees[after]:
                return {**result, "files": []}
            # Path protection is relative to the original project's location.
            files = self.files({"project": project, "workspace": rows[0]["workspace"]})
            if path is None:
                return {**result, "files": files.changed_paths(trees[before], trees[after])}
            return {**result, **files.file_diff(trees[before], trees[after], path)}

    def _fork(self, owner, node):
        from .session import fork_checkpoint

        child = new_session_id()
        destination = self.root / "workspaces" / child / "workspace"
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            point = db.execute(
                "SELECT * FROM checkpoints WHERE id=? AND family=?", (node, owner["family"])
            ).fetchone()
            if not point:
                raise _error("Choose a checkpoint from this timeline graph")
            source = self._history_source(db, point)
            serial = db.execute(
                """SELECT COALESCE(MAX(CAST(substr(name,10) AS INTEGER)),1)+1
                                FROM branches WHERE family=? AND name LIKE 'Timeline %'""",
                (owner["family"],),
            ).fetchone()[0]
            # Reserve metadata before the journal can become visible to other processes.
            db.execute(
                "INSERT INTO branches VALUES(?,?,?,?,?,?,?)",
                (
                    child,
                    owner["family"],
                    owner["project"],
                    str(destination),
                    f"Timeline {serial}",
                    node,
                    node,
                ),
            )
        try:
            fork_checkpoint(
                self.sessions,
                source,
                point["seq"],
                child,
                workspace=destination,
                requested_from=owner["session"],
            )
        except Exception:
            if not (self.sessions / f"{child}.jsonl").is_file():
                with self.connect() as db:
                    db.execute("DELETE FROM branches WHERE session=?", (child,))
            raise
        return child

    def ensure_workspace(self, session):
        branch = self.branch(session)
        if not branch or not branch["base"]:
            return None
        validate_session_id(session)
        if not (self.sessions / f"{session}.jsonl").is_file():
            raise _error("The timeline journal is unavailable")
        holder = self.root / "workspaces" / session
        workspace = holder / "workspace"
        if str(workspace) != branch["workspace"]:
            raise _error("Invalid timeline workspace location")
        _private(holder)
        lockfd = os.open(holder / ".open.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        try:
            fcntl.flock(lockfd, fcntl.LOCK_EX)
            if workspace.is_symlink():
                raise _error("A timeline workspace cannot be a link")
            opened, preparing = holder / ".opened", holder / ".opening"
            if opened.exists():
                if workspace.is_dir():
                    return workspace
                raise _error(f"The folder of this timeline no longer exists: {workspace}")
            if not preparing.exists():
                if os.path.lexists(workspace):
                    raise _error(f"The new timeline destination is already occupied: {workspace}")
                fd = os.open(preparing, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
                os.close(fd)
            if not workspace.is_dir():
                with self.connect() as db:
                    point = db.execute(
                        """SELECT n.tree,COALESCE(b.workspace,p.workspace) AS workspace
                        FROM checkpoints n JOIN projects p ON p.id=?
                        LEFT JOIN branches b ON n.session=b.session WHERE n.id=?""",
                        (branch["project"], branch["head"]),
                    ).fetchone()
                if not point:
                    raise _error("The saved workspace for this timeline is unavailable")
                self.files({**branch, "workspace": point["workspace"]}).materialize(
                    point["tree"], workspace
                )
            preparing.rename(opened)
            return workspace
        finally:
            os.close(lockfd)


def saved_timeline_workspace(directory, session, saved=None):
    # The runtime records its resolved home. A launcher may still spell the
    # same directory through an alias (such as /var on macOS).
    index = TimelineIndex(Path(directory).resolve())
    if saved is None:
        start = read_start(index.sessions / f"{validate_session_id(session)}.jsonl")
        if start is None:
            return None
        saved = start["kind"]["workspace"]
    expected = index.root / "workspaces" / session / "workspace"
    if Path(saved) != expected:
        return None
    workspace = index.ensure_workspace(session)
    if workspace is None:
        raise _error("The timeline index for this saved workspace is unavailable")
    return workspace


def prune_deleted_session(directory, session_id):
    index = TimelineIndex(directory)
    branch = index.branch(session_id)
    if not branch:
        return
    with index.project_lock(branch["project"], exclusive=True):
        with index.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("DELETE FROM branches WHERE session=?", (session_id,))
            # With outstanding forks finished, a missing journal is an abandoned reservation.
            siblings = db.execute(
                "SELECT session FROM branches WHERE family=?", (branch["family"],)
            ).fetchall()
            db.executemany(
                "DELETE FROM branches WHERE session=?",
                [
                    (s["session"],)
                    for s in siblings
                    if not (index.sessions / f"{s['session']}.jsonl").is_file()
                ],
            )
            # Keep every ancestor of a surviving head, including a fork's shared base.
            db.execute(
                """
                WITH RECURSIVE keep(id) AS (
                    SELECT head FROM branches WHERE family=? AND head IS NOT NULL
                    UNION SELECT c.parent FROM checkpoints c JOIN keep k ON c.id=k.id WHERE c.parent IS NOT NULL
                ) DELETE FROM checkpoints WHERE family=? AND id NOT IN (SELECT id FROM keep)
                """,
                (branch["family"], branch["family"]),
            )
            retained = db.execute(
                """SELECT DISTINCT c.tree FROM checkpoints c JOIN
                (SELECT DISTINCT family FROM branches WHERE project=?) b ON c.family=b.family""",
                (branch["project"],),
            ).fetchall()
        if (index.root / "projects" / branch["project"] / "objects.git").is_dir():
            index.files(branch).prune_unused(r["tree"] for r in retained)


class TimelineRecorder:
    """Publish points only after the entire tool batch and any outstanding hooks finish."""

    def __init__(self, session, workspace, *, home=None):
        from .runtime_settings import broad_workspace

        self.session = session
        self.workspace = Path(workspace)
        home = Path(home or Path.home()).resolve()
        self.broad_scope = broad_workspace(self.workspace, home)
        # Desktop is a valid launch folder, but a previous visit to Timelines
        # must not make every new chat snapshot all the projects on it.
        desktop = home / "Desktop"
        try:
            on_desktop = self.workspace.samefile(desktop)
        except OSError:
            on_desktop = self.workspace == desktop
        if on_desktop:
            self.broad_scope = "your Desktop folder"
        self.whole_workspace = False
        self.index = TimelineIndex(session.directory)
        self.branch = self.index.branch(session.id)
        self.requested = not self.broad_scope and (
            self.branch is not None or self.index.project_enabled(workspace)
        )
        self.tree = self.index.head_tree(self.branch) if self.branch else None
        self.refresh_on_open = True
        self.lock = asyncio.Lock()
        self.boundary = CheckpointBoundary()
        self.cursor = 0
        self.safe = False
        self.paths = set()
        self.known_writes = set()
        self.tools = {}
        self.scan = False
        self.background_writer = False
        self.runtime = None
        self.control = None
        self.error = ""
        self.task_title = ""

    @property
    def scope_issue(self):
        if self.broad_scope and not self.whole_workspace:
            return (
                f"This session uses {self.broad_scope}. Open Gear Fifth in your project folder "
                "to start its checkpoint graph."
            )
        return ""

    def require_workspace(self, *, whole_workspace=False):
        if whole_workspace:
            self.whole_workspace = True
        if self.scope_issue:
            raise _error(
                self.scope_issue
                + " To capture this entire folder, use /checkpoint --whole-workspace."
            )

    async def _save(self, event, label, *, full=False):
        self.require_workspace()
        if not self.branch:
            self.branch = await asyncio.to_thread(
                self.index.register, self.session.id, self.workspace
            )
        paths = (
            None
            if full or self.scan or self.background_writer or self.tree is None
            else tuple(self.paths)
        )
        write = asyncio.create_task(
            asyncio.to_thread(self.index.save, self.branch, event, self.tree, paths, label)
        )
        # A worker can commit even after its waiter is cancelled. Keep the recorder's
        # lock through publication so the next checkpoint uses the actual parent.
        interrupted = False
        while not write.done():
            try:
                await asyncio.wait({write})
            except asyncio.CancelledError:
                interrupted = True
        key, self.tree = write.result()
        self.branch["head"] = key
        self.paths.clear()
        self.scan = False
        self.refresh_on_open = False
        self.error = ""
        await self.listen()
        if interrupted:
            raise asyncio.CancelledError

    @property
    def task_reserved(self):
        # Runtime.send reserves its task before resolving attachments and calling Agent.
        return self.runtime is not None and self.runtime._send_task is not None

    async def listen(self):
        if self.runtime is None or self.runtime._closed or self.scope_issue or self.branch is None:
            return
        if self.control is None:
            from .timeline_control import TimelineControl

            self.control = TimelineControl(self.runtime, self)
        await self.control.listen()

    async def close(self):
        # A manual capture and graph activation run outside Runtime.send. Keep the
        # journal writer owned until a capture already admitted by this lock finishes.
        async with self.lock:
            if self.control is not None:
                await self.control.close()

    async def live_heads(self, graph):
        if self.runtime is None or self.runtime._closed or self.scope_issue or not self.branch:
            return graph
        await self.listen()
        return await self.control.enrich(graph)

    async def control_timeline(self, target, action, task_seq, instance):
        self.require_workspace()
        if self.control is None:
            raise _error("Timeline controls need an open runtime.")
        return await self.control.control(target, action, task_seq, instance)

    def _through(self, seq):
        # First activation can be halfway through a batch. Replay outstanding calls
        # once then advance the same state machine used to validate future forks.
        for i in range(self.cursor, seq):
            event = self.session.events[i]
            self.safe = self.boundary.observe(event["kind"], event["seq"])
            if event["kind"]["type"] == "user_message":
                self.task_title = _short(event["kind"].get("text"))
        self.cursor = max(self.cursor, seq)
        # Only the explicit command may publish its request. If capture failed or
        # the process stopped, a later activation cannot attach different files to it.
        return (
            self.safe
            and self.cursor == seq
            and self.session.events[seq - 1]["kind"]["type"] != "timeline_checkpoint_requested"
        )

    async def manual(self, label, append):
        """Save files from disk against a distinct durable event in an idle session."""
        from .providers.common import redact_records

        name = label.strip() if isinstance(label, str) else label
        if name is None or name == "":
            name = "Manual checkpoint"
        if not valid_checkpoint_label(name):
            raise _error("Use a checkpoint name of up to 90 printable characters on one line.")
        name = redact_records(name)[:90].rstrip()
        async with self.lock:
            if (
                not self.session.events
                or self.session.events[0]["kind"]["type"] != "session_started"
            ):
                raise _error("Start a session before saving a checkpoint.")
            self._through(self.session.events[-1]["seq"])
            if not self.boundary.idle:
                raise _error(
                    "Finish or stop the active task and resolve outstanding actions before saving a checkpoint."
                )
            self.require_workspace()
            if self.runtime is not None and self.runtime._closed:
                raise GearFifthError("session_closed", "This timeline session has closed.")
            event = append({"type": "timeline_checkpoint_requested", "label": name})
            self._through(event["seq"])
            try:
                self.require_workspace()
                await self._save(event, name, full=True)
            except TIMELINE_ERRORS as error:
                self.failed(error)
                if isinstance(error, GearFifthError):
                    raise
                raise GearFifthError("session_io", f"Could not save checkpoint. {error}") from error
            self.requested = True
            return self.branch["head"]

    async def start(self, *, idle):
        self.require_workspace()
        self.requested = True
        if not idle or not self.session.events:
            return
        async with self.lock:
            if self.refresh_on_open and not self.error:
                last = self.session.events[-1]
                if self._through(last["seq"]):
                    await self._save(
                        last, "Session opened" if self.branch else "Starting workspace", full=True
                    )

    async def observe(self, event):
        if not self.requested:
            return False
        async with self.lock:
            kind = event["kind"]
            name = kind["type"]
            safe = self._through(event["seq"])
            if (
                name == "user_message"
                and self.branch
                and self.branch["base"]
                and not self.branch.get("title")
            ):
                self.branch["title"] = await asyncio.to_thread(
                    self.index.record_first_task,
                    self.session.id,
                    self.branch["base"],
                    self.session.events,
                    event["seq"],
                )
            if name == "checkpoint_saved":
                call = kind["call_id"]
                paths = [row["path"] for row in kind["files"]]
                self.paths.update(paths)
                if paths:
                    self.known_writes.add(call)
            elif name == "tool_started":
                call = kind["call_id"]
                self.tools[call] = _short(kind.get("summary") or kind.get("tool"))
                effects = set(kind["effects"])
                if "background" in effects:
                    self.background_writer = True
                if (
                    not kind.get("read_only")
                    and effects - {"read"}
                    and (
                        call not in self.known_writes
                        or kind.get("tool") not in {"write", "edit"}
                        or effects != {"write"}
                    )
                ):
                    self.scan = True
            elif name in {"files_restored", "hook_started", "action_outcome_unknown"}:
                self.scan = True

            label = ""
            if name in {"tool_finished", "tool_call_rejected", "plan_updated"}:
                call = kind["result"]["call_id"] if name == "tool_finished" else kind["call_id"]
                self.known_writes.discard(call)
                label = self.tools.pop(call, "Tool step")
            elif name == "hook_finished":
                label = _short(kind.get("name")) or "Hook finished"
            elif name == "task_held":
                label = "Paused"
            elif name == "turn_ended":
                label = self.task_title or "Task finished"
                self.tools.clear()
                self.known_writes.clear()
            elif name == "files_restored":
                label = "Files restored"
            elif name == "conversation_rewound":
                label = "Conversation rewound"
            elif self.refresh_on_open and safe:
                label = "Starting workspace"
            if label and safe:
                await self._save(event, label, full=self.refresh_on_open)
                return True
            return False

    def failed(self, error):
        """Leave the last complete point in place and retry a full capture on a later boundary."""
        self.scan = True
        message = str(error)
        if self.error == message:
            return False
        self.error = message
        return True
