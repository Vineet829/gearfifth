#!/usr/bin/env python3
"""Strict and normal checks and undo in the terminal, with real keys and an offline model.

With --screens, the rendered screens are saved there as plain text (80 columns).
"""

import argparse
import time
from pathlib import Path

from features_cli import ISOLATION_BACKEND, current, fixture, isolation_unavailable
from ui_cli import Terminal

FIRST = "✖ Cannot be undone: deletes files"
SECOND = "Are you sure? rm -rf build deletes files, and Gear Fifth cannot undo it."
UNDOABLE = "↺ Can be put back with /undo: deletes files"
STRICT_LINE = "Strict checks on: what cannot be undone is asked twice. /strict asks once."
NORMAL_LINE = "Strict checks off: what cannot be undone is asked once. /strict asks twice."
# What a failed command's result says when the Linux sandbox refused to delete a file.
LINUX_CREATE = (
    "[Sandbox: on Linux, commands here cannot create, rename or delete files in this folder"
)


def respond(body):
    task, results = current(body)
    if results:
        return f"Done: {task}"
    if "clean" in task:
        return [("shell", {"command": "rm -rf build"})]
    if "notes" in task:
        return [("shell", {"command": "rm notes.txt"})]
    return f"Done: {task}"


def build_folder(project):
    (project / "build").mkdir(exist_ok=True)
    (project / "build/app.bin").write_text("binary\n")


def footer(t):
    """The status line under the message box: Ask, Auto or Sandbox, then the strict sign."""
    return t.rows()[-1]


def question(t, screens, name, anchor, *texts):
    """Wait until the question asked after ``anchor`` is open, then save the screen."""

    def words():
        # The box's rows as one line of words, so wrapped text is found too.
        return " ".join(" ".join(row.strip(" │") for row in t.rows()).split())

    def open_question():
        text = words()
        after = text.split(anchor)[-1] if anchor in text else ""
        return after and "Enter choose" in text and all(item in after for item in texts)

    t.wait_until(open_question, 8, (anchor, texts))
    time.sleep(0.45)  # A key pressed sooner is ignored (terminal_approval.AnswerGuard).
    return t.save(screens, name) if name else t.rows()


def run(binary, screens):
    with fixture(binary) as f:
        # build/ is listed in .gitignore, so undo does not save it: deleting it
        # cannot be undone. notes.txt is saved, so deleting it can.
        (f.project / ".gitignore").write_text("build/\n")
        build_folder(f.project)
        (f.project / "notes.txt").write_text("notes\n")
        f.server.respond = respond
        t = Terminal(f, "--mode", "build", "--strict", height=24)
        try:
            t.save(screens, "01-footer-strict", "  ask · strict · ", "⚙ Gear Fifth")
            t.send(b"feature-clean the build\r")
            task = "› feature-clean the build"
            question(
                t,
                screens,
                "02-strict-first-question",
                task,
                FIRST,
                "second question",
                "Run this command?",
            )
            t.send(b"y")
            question(t, screens, "03-strict-second-question", task, SECOND, "Yes, run it")
            assert (f.project / "build").exists(), "ran before the second answer"
            t.send(b"y")
            t.expect("build › ", after="Done: feature-clean the build")
            assert not (f.project / "build").exists()
            print("PASS: strict asks twice; the second question states the consequence")

            build_folder(f.project)
            t.send(b"feature-clean the build again\r")
            task = "› feature-clean the build again"
            question(t, None, None, task, FIRST, "Run this command?")
            # A quick double y answers the first question only.
            t.send(b"yy")
            question(t, None, None, task, SECOND, "Yes, run it")
            assert (f.project / "build").exists(), "a quick yy confirmed both questions"
            t.send(b"x")  # Another key answers nothing; Enter takes the highlighted No.
            time.sleep(0.3)
            t.send(b"\r")
            t.expect("build › ", after="Done: feature-clean the build again")
            assert (f.project / "build").exists(), "the second box did not start on No"
            t.send(b"\x15")  # the typed-ahead y stayed in the draft, as typed
            print("PASS: the second box starts on No, and other keys answer nothing")

            t.send(b"/strict\r")  # /strict again turns strict checks off
            t.save(screens, "04-switch-normal", NORMAL_LINE)
            assert "strict" not in footer(t), footer(t)
            t.send(b"feature-clean the build once\r")
            task = "› feature-clean the build once"
            rows = question(t, screens, "05-normal-question", task, FIRST, "1. Yes ❯ 2. No")
            assert "second question" not in "\n".join(rows)
            t.send(b"y")
            t.expect("build › ", after="Done: feature-clean the build once")
            assert not (f.project / "build").exists()
            print("PASS: normal asks once, without s")

            t.send(b"feature-remove the notes\r")
            task = "› feature-remove the notes"
            question(t, screens, "06-undoable-question", task, UNDOABLE, "2. Yes, for this session")
            t.send(b"y")
            t.expect("build › ", after="Done: feature-remove the notes")
            assert not (f.project / "notes.txt").exists()
            t.send(b"/undo\r")
            t.save(screens, "07-undo", "Restored files: notes.txt")
            assert (f.project / "notes.txt").read_text() == "notes\n"
            print("PASS: a deletion undo saved is a change; /undo puts the file back")

            t.send(b"/strict\r")
            t.save(screens, "08-switch-strict", STRICT_LINE, "  ask · strict · ")
            t.quit()
        finally:
            t.close()
        switches = [
            e["kind"]["strict"]
            for e in f.events()
            if e["kind"]["type"] == "policy_changed" and "strict" in e["kind"]
        ]
        assert switches == [False, True], switches

        t = Terminal(f, "--continue", height=24)
        try:
            t.save(screens, "09-resume-strict", "  ask · strict · ")
            t.quit()
        finally:
            t.close()
        print("PASS: resume follows the last switch")

        # Auto runs commands on this computer, so it needs no sandbox.
        build_folder(f.project)
        (f.project / "notes.txt").write_text("notes\n")
        t = Terminal(f, "--mode", "build", "--auto", height=24)
        try:
            t.expect_screen("  auto · ")
            t.send(b"feature-clean the build under auto\r")
            task = "› feature-clean the build under auto"
            question(t, screens, "10-auto-question", task, FIRST, "1. Yes ❯ 2. No")
            t.send(b"\r")  # The highlight starts on No; then an empty Enter declines.
            t.expect_screen("Say what to do instead")
            t.send(b"\r")
            t.expect("build › ", after="Done: feature-clean the build under auto")
            assert (f.project / "build").exists()
            t.send(b"feature-remove the notes under auto\r")
            shown = t.expect("build › ", after="Done: feature-remove the notes under auto")
            after = shown.split("› feature-remove the notes under auto")[-1]
            assert "allow?" not in after and not (f.project / "notes.txt").exists(), after
            t.send(b"/undo\r")
            t.save(screens, "11-auto-undo", "Restored files: notes.txt")
            assert (f.project / "notes.txt").read_text() == "notes\n"
            t.quit()
        finally:
            t.close()
        print("PASS: Auto asks before what cannot be undone, runs what /undo can put back")

        reason = isolation_unavailable(binary)
        if reason is None:
            # Sandbox mode asks nothing. On macOS its sandbox lets the command delete in
            # the folder; on Linux the sandbox cannot delete files, and says so. The case
            # deletes notes.txt: build/ is in .gitignore, and the Linux sandbox's view of
            # the folder leaves out what Git ignores, so rm -rf build would find nothing.
            t = Terminal(f, "--mode", "build", "--sandbox", height=24)
            try:
                t.expect_screen("  sandbox · ")
                told = []

                def remember(body):
                    told.extend(str(result.get("content")) for result in current(body)[1])
                    return respond(body)

                f.server.respond = remember
                assert (f.project / "notes.txt").read_text() == "notes\n"
                t.send(b"feature-remove the notes in the sandbox\r")
                shown = t.expect("build › ", after="Done: feature-remove the notes in the sandbox")
                after = shown.split("› feature-remove the notes in the sandbox")[-1]
                assert "allow?" not in after, after
                if ISOLATION_BACKEND == "bubblewrap":
                    # The Linux sandbox lets commands change files in the folder but not
                    # delete them (docs/KNOWN_LIMITS.md): the deletion runs without a
                    # question, fails, and its result and its step say why in one line.
                    assert (f.project / "notes.txt").read_text() == "notes\n", after
                    assert any(LINUX_CREATE in result for result in told), told
                    words = " ".join(" ".join(t.rows()).split())
                    assert LINUX_CREATE.removeprefix("[") in words, t.rows()
                    done = "; the Linux sandbox refuses a deletion, and the result says why"
                else:
                    assert not (f.project / "notes.txt").exists(), after
                    done = "; its sandbox lets a command delete in the folder"
                t.quit()
            finally:
                t.close()
            print(f"PASS: Sandbox asks nothing{done}")
        else:
            print(f"SKIP: Sandbox mode: OS command isolation is unavailable here ({reason})")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", default=".venv/bin/gearfifth")
    parser.add_argument("--screens", type=Path)
    args = parser.parse_args()
    run(str(Path(args.binary).resolve(strict=True)), args.screens)


if __name__ == "__main__":
    main()
