"""Undo of what commands change, reaching back to earlier tasks, with the guard.

Every test runs real commands in a temporary workspace that holds a real git
repository, and checks exact bytes, permissions, links and removed new files.
"""

import asyncio
import copy
import os
import stat
import subprocess
import threading

import pytest

from gearfifth import export
from gearfifth.config import default_config
from gearfifth.core import Agent
from gearfifth.core.history import Conversation
from gearfifth.core.undo import undo_coverage
from gearfifth.core.workspace_saves import SaveStopped
from gearfifth.protocol import GearFifthError
from gearfifth.session import Session, delete_session
from gearfifth.tools import ToolRegistry


def answer(text="Done"):
    return [
        {"type": "text_delta", "text": text},
        {"type": "usage", "usage": {"input_tokens": 10, "output_tokens": 5}},
        {"type": "done", "stop": {"kind": "end_turn"}},
    ]


def call(name, arguments, identifier):
    return [
        {"type": "tool_call", "call": {"id": identifier, "name": name, "arguments": arguments}},
        {"type": "usage", "usage": {"input_tokens": 10, "output_tokens": 5}},
        {"type": "done", "stop": {"kind": "tool_use"}},
    ]


def shell(command, identifier):
    return call("shell", {"command": command}, identifier)


class Provider:
    def __init__(self, replies):
        self.replies = iter(replies)

    def info(self):
        return {"provider": "scripted", "model": "test"}

    def capabilities(self):
        return {"tool_calls": True, "streaming": True, "context_window": 100000}

    async def stream(self, request, cancel=None):
        for event in next(self.replies, answer()):
            yield event


class Guard:
    """Approves every action and answers the undo question as told, counting questions."""

    def __init__(self, restore=True):
        self.restore, self.questions = restore, []

    def __call__(self, request):
        if request["action"]["call"]["name"] == "undo":
            self.questions.append(request["action"]["summary"])
            return self.restore
        return True


@pytest.fixture
def lab(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    # Commands find git settings under HOME; keep them inside the test's folder.
    monkeypatch.setenv("HOME", str(home))
    work = tmp_path / "project"
    work.mkdir()

    def git(*arguments):
        subprocess.run(
            ["git", *arguments],
            cwd=work,
            check=True,
            capture_output=True,
            env={**os.environ, "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull},
        )

    def agent(replies, guard=None, session=None):
        config = default_config()
        config.update(mode="build", home=str(home))
        session = session or Session(home / "sessions")
        return Agent(
            config,
            work,
            Provider(replies),
            ToolRegistry(work, config),
            session,
            None,
            guard or Guard(),
        )

    class Lab:
        pass

    lab = Lab()
    lab.home, lab.work, lab.git, lab.agent = home, work, git, agent
    return lab


def tree(folder):
    """Every entry under folder except .git: kind, permissions and bytes or link target."""
    result = {}
    for root, folders, files in os.walk(folder):
        folders[:] = [name for name in folders if name != ".git"]
        for name in folders + files:
            path = os.path.join(root, name)
            info = os.lstat(path)
            relative = os.path.relpath(path, folder)
            if stat.S_ISLNK(info.st_mode):
                result[relative] = ("link", os.readlink(path))
            elif stat.S_ISDIR(info.st_mode):
                result[relative] = ("folder", stat.S_IMODE(info.st_mode))
            else:
                with open(path, "rb") as stream:
                    result[relative] = ("file", stat.S_IMODE(info.st_mode), stream.read())
    return result


def git_data(folder):
    result = {}
    for root, _, files in os.walk(folder / ".git"):
        for name in files:
            path = os.path.join(root, name)
            with open(path, "rb") as stream:
                result[path] = (stream.read(), os.lstat(path).st_mtime_ns)
    return result


def events(session, kind):
    return [event["kind"] for event in session.events if event["kind"]["type"] == kind]


async def test_undo_puts_back_what_a_command_deleted_overwrote_and_created(lab):
    work = lab.work
    (work / "tracked.txt").write_text("v1\n")
    (work / "tracked.txt").chmod(0o640)
    (work / "run.sh").write_text("echo hi\n")
    (work / "run.sh").chmod(0o755)
    (work / "data").mkdir()
    (work / "data" / "one.bin").write_bytes(bytes(range(256)))
    (work / "data" / "two.txt").write_text("two\n")
    os.symlink("tracked.txt", work / "link")
    lab.git("init", "-q")
    lab.git("add", ".")
    before, git_before = tree(work), git_data(work)
    command = (
        "rm tracked.txt && printf 'rewritten\\n' > run.sh && chmod 600 run.sh"
        " && rm -r data && mkdir -p made/inner && printf new > made/inner/file.txt"
        " && printf extra > extra.txt && ln -sfn run.sh link"
    )
    agent = lab.agent([shell(command, "c1"), answer()])
    await agent.run_task("Tidy the project")
    assert not (work / "tracked.txt").exists() and (work / "made" / "inner" / "file.txt").exists()
    saved = [kind for kind in events(agent.session, "checkpoint_saved") if "workspace" in kind]
    assert [kind["call_id"] for kind in saved] == ["c1"]
    agent.session.close()

    # The saved state outlives the process: a resumed session undoes the command.
    resumed = Session(lab.home / "sessions", agent.session.id, resume=True)
    again = lab.agent([], session=resumed)
    report = await again.undo()
    assert tree(work) == before
    assert git_data(work) == git_before
    assert sorted(report["restored"]) == sorted(
        str(work / path)
        for path in (
            "tracked.txt",
            "run.sh",
            "data",
            "data/one.bin",
            "data/two.txt",
            "made",
            "made/inner",
            "made/inner/file.txt",
            "extra.txt",
            "link",
        )
    )
    restored = events(resumed, "files_restored")[-1]
    assert restored["complete"] and restored["count"] == 10
    assert Conversation.from_events(resumed.events).notes == again.conversation.notes
    resumed.close()


async def test_undo_brings_back_work_a_version_control_command_discarded(lab):
    work = lab.work
    (work / ".gitignore").write_text("build/\n")
    (work / "tracked.txt").write_text("staged\n")
    lab.git("init", "-q")
    lab.git("add", ".")
    (work / "tracked.txt").write_text("uncommitted edit\n")
    (work / "untracked.txt").write_text("not yet added\n")
    (work / "build").mkdir()
    (work / "build" / "out.o").write_bytes(b"\x7fbuild")
    agent = lab.agent([shell("git checkout -- tracked.txt && git clean -fdxq", "c1"), answer()])
    await agent.run_task("Reset the work tree")
    assert (work / "tracked.txt").read_text() == "staged\n"
    assert not (work / "untracked.txt").exists() and not (work / "build").exists()
    after_command = git_data(work)
    await agent.undo()
    assert (work / "tracked.txt").read_text() == "uncommitted edit\n"
    assert (work / "untracked.txt").read_text() == "not yet added\n"
    # Ignored files are not saved, so undo cannot bring them back.
    assert not (work / "build").exists()
    assert git_data(work) == after_command
    agent.session.close()


async def test_undo_combines_edit_tool_and_command_changes_in_one_task(lab):
    work = lab.work
    (work / "app.py").write_text("value = 1\n")
    (work / "old.txt").write_text("old\n")
    before = tree(work)
    agent = lab.agent(
        [
            call("read", {"path": "app.py"}, "r1"),
            call("edit", {"path": "app.py", "old": "1", "new": "2"}, "e1"),
            shell("printf '# formatted\\n' >> app.py && rm old.txt", "c1"),
            answer(),
        ]
    )
    await agent.run_task("Change and format")
    assert (work / "app.py").read_text() == "value = 2\n# formatted\n"
    await agent.undo()
    assert tree(work) == before
    agent.session.close()


async def test_going_back_to_an_earlier_task_asks_once_and_can_be_undone(lab):
    work = lab.work
    for name in ("a.txt", "b.txt"):
        (work / name).write_text("zero")
    start = tree(work)
    guard = Guard(restore=False)
    agent = lab.agent(
        [
            shell("printf one > a.txt && printf one > b.txt", "c1"),
            answer(),
            shell("printf two > a.txt && printf two > c.txt", "c2"),
            answer(),
        ],
        guard,
    )
    await agent.run_task("First change")
    await agent.run_task("Second change")
    latest = tree(work)
    choices = await agent.undo_choices()
    assert [(item["number"], item["title"], item["files"]) for item in choices] == [
        (1, "Second change", 2),
        (2, "First change", 2),
    ]
    with pytest.raises(GearFifthError, match="nothing was restored"):
        await agent.undo(choice=2)
    assert tree(work) == latest
    assert guard.questions == [
        'Going back to before "First change" would discard these later changes:\n'
        "  a.txt · a later task changed it\n"
        "  c.txt · a later task changed it\n"
        "Restore anyway?"
    ]
    guard.restore = True
    await agent.undo(choice=2)
    assert tree(work) == start
    assert len(guard.questions) == 2

    # The restore is itself on the list, and undoing it brings the later work back.
    choices = await agent.undo_choices()
    assert choices[0]["title"] == 'Undo back to before "First change"'
    assert choices[0]["kind"] == "restore" and choices[0]["files"] == 3
    await agent.undo(choice=1)
    assert tree(work) == latest
    agent.session.close()


async def test_a_change_made_after_the_task_is_listed_and_kept_unless_confirmed(lab):
    work = lab.work
    (work / "a.txt").write_text("zero")
    (work / "b.txt").write_text("zero")
    guard = Guard(restore=False)
    agent = lab.agent([shell("printf one > a.txt && printf one > b.txt", "c1"), answer()], guard)
    await agent.run_task("Change two files")
    (work / "a.txt").write_text("my own edit")
    with pytest.raises(GearFifthError, match="nothing was restored"):
        await agent.undo()
    assert (work / "a.txt").read_text() == "my own edit"
    assert (work / "b.txt").read_text() == "one"
    assert guard.questions == [
        'Going back to before "Change two files" would discard these later changes:\n'
        "  a.txt · changed outside Gear Fifth\n"
        "Restore anyway?"
    ]
    assert not events(agent.session, "files_restored")
    guard.restore = True
    await agent.undo()
    assert (work / "a.txt").read_text() == (work / "b.txt").read_text() == "zero"
    agent.session.close()


async def test_conversation_and_both_go_back_to_before_the_chosen_task(lab):
    work = lab.work
    (work / "a.txt").write_text("zero")
    agent = lab.agent(
        [answer("Hello"), shell("printf one > a.txt", "c1"), answer(), answer("Later")]
    )
    await agent.run_task("Say hello")
    await agent.run_task("Change a file")
    await agent.run_task("Say more")
    choices = await agent.undo_choices()
    assert [item["conversation"] for item in choices] == [True, True, True]
    report = await agent.undo(choice=3, restore="conversation")
    assert report["conversation"] and report["restored"] == []
    assert agent.conversation.marks == [] and (work / "a.txt").read_text() == "one"
    assert Conversation.from_events(agent.session.events).messages == agent.conversation.messages
    with pytest.raises(GearFifthError, match="no place in the conversation"):
        await agent.undo(choice=2, restore="both")
    await agent.undo(choice=2)
    assert (work / "a.txt").read_text() == "zero"
    agent.session.close()

    other = lab.agent([shell("printf two > a.txt", "c2"), answer()])
    await other.run_task("Change it again")
    await other.undo(choice=1, restore="both")
    assert (work / "a.txt").read_text() == "zero" and other.conversation.marks == []
    other.session.close()


async def test_undo_1_conversation_does_what_rewind_did_for_the_last_task(lab):
    """/rewind is now part of /undo: number 1 on the list is the last task, and
    'conversation' takes it out of the conversation, as /rewind did, files unchanged."""
    work = lab.work
    (work / "a.txt").write_text("zero")
    replies = [answer("Hello"), shell("printf one > a.txt", "c1"), answer()]
    rewound = lab.agent(list(replies), session=Session(lab.home / "rewound"))
    undone = lab.agent(list(replies), session=Session(lab.home / "undone"))
    for agent in (rewound, undone):
        await agent.run_task("Say hello")
        await agent.run_task("Change a file")
        (work / "a.txt").write_text("one")
    await rewound.rewind()
    choices = await undone.undo_choices()
    assert choices[0]["number"] == 1 and choices[0]["title"] == "Change a file"
    report = await undone.undo(choice=1, restore="conversation")
    assert report["conversation"] and report["restored"] == []
    assert undone.conversation.messages == rewound.conversation.messages
    assert undone.conversation.marks == rewound.conversation.marks
    assert events(undone.session, "conversation_rewound") == events(
        rewound.session, "conversation_rewound"
    )
    assert (work / "a.txt").read_text() == "one"
    rewound.session.close()
    undone.session.close()


async def test_a_save_that_fails_once_says_this_command_cannot_be_put_back(lab):
    work = lab.work
    (work / "a.txt").write_text("zero")
    locked = work / "locked.txt"
    locked.write_text("private")
    locked.chmod(0)
    agent = lab.agent([shell("printf one > a.txt", "c1"), answer()])
    try:
        await agent.run_task("Change a file")
    finally:
        locked.chmod(0o600)
    assert [kind["message"] for kind in events(agent.session, "warning")][:1] == [
        "/undo cannot put back what this command changes, because the file locked.txt "
        "could not be read (Permission denied). Gear Fifth's own file edits can still be "
        "undone."
    ]
    agent.session.close()


async def test_a_skipped_save_says_so_once_and_counts_as_not_undoable(lab):
    work = lab.work
    (work / "a.txt").write_text("zero")
    agent = lab.agent(
        [shell("printf one > a.txt", "c1"), shell("printf two > a.txt", "c2"), answer()]
    )
    agent.checkpoints.attach(agent).store.max_bytes = 1024
    (work / "big.bin").write_bytes(os.urandom(4096))
    await agent.run_task("Change a file twice")
    assert [kind["message"] for kind in events(agent.session, "warning")] == [
        "From now on, /undo cannot put back what commands change in this session, because "
        "this folder is too big to keep a copy of (more than 1 KiB). Gear Fifth's own file "
        "edits can still be undone. Start Gear Fifth in your project's folder instead."
    ]
    saves = [kind for kind in events(agent.session, "checkpoint_saved") if "workspace" in kind]
    assert [(kind["call_id"], kind["workspace"]) for kind in saves] == [("c1", None), ("c2", None)]
    choices = await agent.undo_choices()
    assert choices[0]["unsaved"] == 2 and choices[0]["files"] == 0
    shell_action = await agent.tools.prepare(
        {"id": "c3", "name": "shell", "arguments": {"command": "true"}}
    )
    coverage = await undo_coverage(agent, shell_action)
    assert not coverage.covered
    assert coverage.reason == "this folder is too big to keep a copy of (more than 1 KiB)"
    agent.session.close()


async def test_coverage_says_whether_undo_will_cover_a_prepared_action(lab):
    work = lab.work
    (work / "a.txt").write_text("zero")
    agent = lab.agent([])

    async def prepare(name, arguments):
        return await agent.tools.prepare({"id": name, "name": name, "arguments": arguments})

    read = await prepare("read", {"path": "a.txt"})
    command = await prepare("shell", {"command": "rm a.txt"})
    background = await prepare("background", {"command": "sleep 1"})
    assert (await undo_coverage(agent, read)).covered
    host = await undo_coverage(agent, command)
    assert not host.covered and host.saved
    assert host.reason == (
        "it runs without isolation, so what it changes outside the workspace "
        "or over the network cannot be undone"
    )
    assert not (await undo_coverage(agent, background)).covered
    agent.policy.enforcement = {"kind": "os", "fs": "workspace_write", "network": False}
    assert (await undo_coverage(agent, command)).covered
    agent.policy.enforcement = {"kind": "os", "fs": "workspace_write", "network": True}
    assert not (await undo_coverage(agent, command)).covered
    networked = copy.deepcopy(command)
    networked["effects"] = ["execute", "network"]
    assert (await undo_coverage(agent, networked)).reason == (
        "it uses the network, and what it changes there stays"
    )
    agent.session.close()


async def test_stop_during_the_save_keeps_the_command_from_running(lab):
    work = lab.work
    agent = lab.agent([shell("printf ran > marker.txt", "c1"), answer()])
    store = agent.checkpoints.attach(agent).store
    original = store.save
    loop = asyncio.get_running_loop()

    def stopped_save(kind, call=None, stop=None):
        if kind != "before":
            return original(kind, call, stop)
        loop.call_soon_threadsafe(agent._task_cancel.set)
        assert stop.wait(5)
        raise SaveStopped("making the copy for undo was stopped")

    store.save = stopped_save
    report = await agent.run_task("Run something")
    assert report["stop"] == "cancelled"
    assert not (work / "marker.txt").exists()
    rejected = events(agent.session, "tool_call_rejected")
    assert rejected and rejected[0]["error"]["code"] == "cancelled"
    assert not events(agent.session, "tool_started")
    agent.session.close()


async def test_saved_state_stays_private_out_of_exports_and_goes_with_its_session(lab):
    work = lab.work
    marker = "PRIVATE-SAVED-CONTENT-58c1"
    (work / "notes.txt").write_text(marker + "\n")
    agent = lab.agent([shell("rm notes.txt", "c1"), answer()])
    await agent.run_task("Remove the notes")
    session = agent.session
    folder = session.path.with_suffix(".checkpoints") / "workspace"
    packs = [path for path in folder.iterdir() if path.suffix == ".pack"]
    assert any(marker.encode() in path.read_bytes() for path in packs)
    assert marker not in export.jsonl(session.events)
    assert marker not in export.markdown(session.events)
    session.close()
    delete_session(lab.home / "sessions", session.id)
    assert not session.path.with_suffix(".checkpoints").exists()
    assert not session.path.exists()


async def test_the_save_after_a_command_finishes_before_the_task_ends(lab):
    work = lab.work
    (work / "a.txt").write_text("zero")
    agent = lab.agent([shell("printf one > a.txt", "c1"), answer()])
    undo = agent.checkpoints.attach(agent)
    finished = threading.Event()
    original = undo.store.save

    def watched(kind, call=None, stop=None):
        number = original(kind, call, stop)
        if kind == "after":
            finished.set()
        return number

    undo.store.save = watched
    await agent.run_task("Change a file")
    assert finished.is_set() and undo.thread is None
    agent.session.close()


async def test_a_link_put_where_a_folder_was_is_removed_never_followed(lab, tmp_path):
    work = lab.work
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "keep.txt").write_text("outside the workspace\n")
    (work / "data").mkdir()
    (work / "data" / "one.txt").write_text("one\n")
    before, beside = tree(work), tree(outside)
    agent = lab.agent([shell(f"rm -r data && ln -s '{outside}' data", "c1"), answer()])
    await agent.run_task("Point data elsewhere")
    assert (work / "data").is_symlink()
    await agent.undo()
    assert tree(work) == before and not (work / "data").is_symlink()
    assert tree(outside) == beside
    agent.session.close()


async def test_a_new_folder_that_holds_files_undo_does_not_save_is_kept(lab):
    work = lab.work
    (work / ".gitignore").write_text("*.log\n")
    agent = lab.agent(
        [shell("mkdir made && printf new > made/file.txt && printf log > made/run.log", "c1")]
    )
    await agent.run_task("Make a folder")
    report = await agent.undo()
    assert report["kept"] == ["made"]
    assert sorted(os.listdir(work / "made")) == ["run.log"]
    assert report["restored"] == [str(work / "made" / "file.txt")]
    agent.session.close()


async def test_a_file_changed_while_undo_puts_it_back_is_named_in_undos_words(lab, monkeypatch):
    from gearfifth.tools import filesystem as fs

    work = lab.work
    (work / "app.py").write_text("value = 1\n")
    agent = lab.agent(
        [
            call("read", {"path": "app.py"}, "r1"),
            call("edit", {"path": "app.py", "old": "1", "new": "2"}, "e1"),
            answer(),
        ]
    )
    await agent.run_task("Change")
    real = fs._check_at

    def meanwhile(fd, name, condition, limit):
        (work / "app.py").write_text("value = 3\n")  # another program, in that moment
        return real(fd, name, condition, limit)

    monkeypatch.setattr(fs, "_check_at", meanwhile)
    with pytest.raises(GearFifthError) as raised:
        await agent.undo()
    assert raised.value.message == "app.py changed while undo was running; it was left as it is"
    assert (work / "app.py").read_text() == "value = 3\n"
    agent.session.close()
