#!/usr/bin/env python3
"""The approval box on a real terminal: each kind of action, its keys, stray keys, sizes.

Real keys go through a pseudo-terminal to Gear Fifth with an offline model fixture
(features_cli) and the screen recorder of ui_cli. With --screens, the rendered
screens are saved there as plain text.
"""

import argparse
import json
import time
from pathlib import Path

from features_cli import current, fixture
from ui_cli import Terminal

# The command of the question that started this work: it overwrites index.html.
PAGE = (
    "echo '<!DOCTYPE html><html><body><div style=\"background:red; width:10px; height:10px; "
    "border-radius:50%\"></div></body></html>' > index.html"
)
LONG = "cat > notes.txt <<'END'\n" + "".join(f"note line {n:02d}\n" for n in range(60)) + "END"
READ = "A person reads the box before answering; terminal_approval.AnswerGuard"


def respond(body):
    task, results = current(body)
    if results:
        return f"Done: {task}"
    for word, call in (
        ("page", ("shell", {"command": PAGE})),
        ("list", ("shell", {"command": "ls"})),
        ("echo", ("shell", {"command": "echo hello"})),
        ("long", ("shell", {"command": LONG})),
        ("ball", ("write", {"path": "red-ball.html", "content": BALL})),
    ):
        if word in task:
            return [call]
    if "change" in task:
        return [("read", {"path": "index.html"})]
    return f"Done: {task}"


BALL = "".join(f"<p>line {n}</p>\n" for n in range(1, 31))


def respond_change(body):
    task, results = current(body)
    if "change" in task and len(results) == 1:
        return [("edit", {"path": "index.html", "old": "<body>", "new": '<body class="page">'})]
    if "diff" in task and len(results) == 1:
        new = "".join(f"<p>new {n}</p>\n" for n in range(40))
        old = "".join(f"<p>old {n}</p>\n" for n in range(40))
        return [("edit", {"path": "long.html", "old": old, "new": new})]
    if "diff" in task and not results:
        return [("read", {"path": "long.html"})]
    return respond(body)


def project(f):
    # index.html is listed in .gitignore, so undo does not save it: overwriting it
    # cannot be undone, as in the folder this question first came from.
    (f.project / ".gitignore").write_text("index.html\n")
    (f.project / "index.html").write_text("<html>\n<head></head>\n<body>\n</body>\n</html>\n")
    (f.project / "long.html").write_text("".join(f"<p>old {n}</p>\n" for n in range(40)))
    f.server.respond = respond_change


def box(t, *texts, timeout=10):
    """Wait for the box to show every text, then as long as a person takes to read it."""
    rows = t.expect_screen(*texts, timeout=timeout)
    pause(t, 0.45)  # READ
    return rows


def pause(t, seconds):
    """Wait, reading the terminal meanwhile: Gear Fifth waits while its output is unread,
    and keys sent then would reach it together, as one burst."""
    end = time.monotonic() + seconds
    t.wait_until(lambda: time.monotonic() >= end, seconds + 5, "pause")


def resolved(f):
    return [e["kind"]["response"] for e in f.events() if e["kind"]["type"] == "approval_resolved"]


def task_done(t, task):
    t.expect("› ", after=f"Done: {task}")


def kinds_and_sizes(binary, screens):
    for columns, rows in ((80, 24), (200, 50), (50, 14)):
        size = f"{columns}x{rows}"
        with fixture(binary) as f:
            project(f)
            t = Terminal(f, "--mode", "build", width=columns, height=rows)
            try:
                t.expect_screen("Tab mode")
                t.send(b"feature-page\r")
                shown = box(t, "Run this command?", "Cannot be undone")
                t.save(screens, f"command-{size}", "Run this command?")
                text = "\n".join(shown)
                assert "❯ 2. No" in text, text
                framed = columns >= 60 and rows >= 14
                # Framed: between the message box's quiet lines, the title under the upper.
                lines = [i for i, row in enumerate(shown) if set(row.strip()) == {"─"}]
                titled = any(shown[i + 1].startswith("  ● Run a command") for i in lines)
                assert titled == framed, text
                assert "Esc stops the task" in shown[-1] or "Esc" in shown[-1], shown[-1]
                t.send(b"1")
                task_done(t, "feature-page")
                assert "red; width" in (f.project / "index.html").read_text()
                t.send(b"feature-change\r")
                shown = box(t, "Make this change to index.html?")
                t.save(screens, f"change-{size}", "Make this change to index.html?")
                text = "\n".join(shown)
                # The change as the steps draw it: two number columns, − and +.
                assert "1    − <!DOCTYPE" in text, text
                assert "1 + <!DOCTYPE" in text or rows < 24, text  # 50x14 scrolls to it
                assert "❯ 1. Yes" in text
                t.send(b"\r")
                task_done(t, "feature-change")
                t.send(b"feature-ball\r")
                shown = box(t, "Create red-ball.html?")
                t.save(screens, f"create-{size}", "Create red-ball.html?")
                t.send(b"y")
                task_done(t, "feature-ball")
                assert (f.project / "red-ball.html").exists()
                t.quit()
            finally:
                t.close()
        print(f"PASS: a command, a change and a new file, each in its box, at {size}")


def keys(binary, screens):
    with fixture(binary) as f:
        project(f)
        t = Terminal(f, "--mode", "build", height=24)
        try:
            t.expect_screen("Tab mode")
            t.send(b"feature-list one\r")
            box(t, "Run this command?", "❯ 1. Yes")
            t.send(b"\x1b[A")  # Up at the top stays on 1
            t.send(b"\x1b[B\x1b[B\x1b[B\x1b[B")  # Down past the end stays on 3
            t.expect_screen("❯ 3. No")
            t.send(b"\x1b[A")
            t.save(screens, "keys-moved", "❯ 2. Yes, for this session")
            t.send(b"\r")
            task_done(t, "feature-list one")
            for key, scope in ((b"1", "once"), (b"y", "once"), (b"s", "session")):
                t.send(b"feature-echo " + key + b"\r")
                box(t, "Run this command?")
                t.send(key)
                task_done(t, "feature-echo " + key.decode())
                assert resolved(f)[-1] == {"decision": "approve", "scope": scope}, resolved(f)
            assert resolved(f)[0]["scope"] == "session"
            t.quit()
        finally:
            t.close()
    print("PASS: Up and Down stop at the ends; Enter, numbers, y and s choose")


def instead(binary, screens):
    with fixture(binary) as f:
        project(f)
        t = Terminal(f, "--mode", "build", height=24)
        try:
            t.expect_screen("Tab mode")
            t.send(b"feature-page\r")
            box(t, "Run this command?")
            t.send(b"\r")  # The highlight starts on the last answer here.
            # The message box asks for it; its status line names the empty Enter.
            t.save(screens, "instead-1-hint", "Say what to do instead", "Enter declines")
            t.send(b"draw the ball in blue, in ball.html")
            t.expect_screen("draw the ball in blue")
            t.send(b"\r")
            task_done(t, "feature-page")
            t.save(screens, "instead-2-sent", "Done: feature-page")
            asked = json.dumps(f.server.requests[-1])
            assert "draw the ball in blue, in ball.html" in asked, asked[-2000:]
            assert "red; width" not in (f.project / "index.html").read_text()
            t.send(b"feature-page again\r")
            box(t, "Run this command?")
            t.send(b"n")
            t.expect_screen("Say what to do instead")
            t.send(b"\r")
            task_done(t, "feature-page again")
            assert resolved(f)[-1]["decision"] == "reject"
            assert "red; width" not in (f.project / "index.html").read_text()
            t.quit()
        finally:
            t.close()
    print("PASS: the last answer sends what to do instead to the model; empty Enter declines")


def strict(binary, screens):
    with fixture(binary) as f:
        project(f)
        t = Terminal(f, "--mode", "build", "--strict", height=24)
        try:
            t.expect_screen("Tab mode")
            t.send(b"feature-page\r")
            box(t, "Run this command?", "second question follows")
            t.save(screens, "strict-1-first", "❯ 2. No")
            t.send(b"1")
            shown = box(t, "Are you sure?", "Yes, run it")
            t.save(screens, "strict-2-second", "Are you sure?")
            assert "❯ 1. No" in "\n".join(shown)
            t.send(b"\r")  # The second box starts on No.
            task_done(t, "feature-page")
            assert "red; width" not in (f.project / "index.html").read_text()
            t.send(b"feature-page again\r")
            box(t, "Run this command?")
            t.send(b"y")
            box(t, "Are you sure?")
            t.send(b"2")
            task_done(t, "feature-page again")
            assert "red; width" in (f.project / "index.html").read_text()
            t.quit()
        finally:
            t.close()
    print("PASS: strict asks again in a second box that starts on No")


def stray(binary, screens):
    with fixture(binary) as f:
        project(f)
        t = Terminal(f, "--mode", "build", height=24)
        try:
            t.expect_screen("Tab mode")
            # Typed while the task starts, before and as the box appears; press sends
            # keys at once, where send waits until a box on screen has been read.
            t.send(b"feature-echo typed\r")
            t.press(b"y1")
            box(t, "Run this command?")
            pause(t, 0.5)
            assert len(resolved(f)) == 0, "keys typed before the box answered it"
            t.send(b"\x1b")  # Esc stops the task at once, and the box closes.
            t.expect("cancelled", after="feature-echo typed")
            t.send(b"\x03")  # Ctrl-C clears the draft that held the typed keys.
            t.expect_draft("Describe what")
            before = len(resolved(f))  # the stop above declined that question
            # An Enter pressed as the box appears, and a key held down right after it.
            # The repeats do not wait for the Enter's notice: on a slow machine it can
            # show later than the quiet time, and a key pressed after that answers.
            t.send(b"feature-echo early\r")
            t.expect_screen("Run this command?")
            t.press(b"\r")
            for _ in range(30):
                t.press(b"1")
                pause(t, 0.03)
            # Then a paste, then a click on an answer.
            t.press(b"\x1b[200~1\r\x1b[201~")
            rows = t.save(screens, "stray-notice", "was ignored; press it again")
            assert len(resolved(f)) == before, resolved(f)
            row = next(i for i, line in enumerate(rows) if "1. Yes" in line)
            column = rows[row].index("1. Yes") + 1
            t.press(f"\x1b[<0;{column};{row + 1}M\x1b[<0;{column};{row + 1}m".encode())
            pause(t, 0.6)
            assert len(resolved(f)) == before, "a held key, a paste or a click answered"
            t.expect_screen("Run this command?")
            t.send(b"1")
            task_done(t, "feature-echo early")
            assert resolved(f)[-1] == {"decision": "approve", "scope": "once"}
            t.quit()
        finally:
            t.close()
    print("PASS: typed-ahead keys, an early Enter, a held key, a paste and a click never answer")


def long_actions(binary, screens):
    with fixture(binary) as f:
        project(f)
        t = Terminal(f, "--mode", "build", height=24)
        try:
            t.expect_screen("Tab mode")
            t.send(b"feature-long\r")
            box(t, "Run this command?", "more lines · PgDn")
            t.save(screens, "long-command-1", "note line 00")
            for _ in range(8):
                t.send(b"\x1b[6~")
            t.save(screens, "long-command-2", "note line 59", "↑ ")
            t.send(b"d")
            t.save(screens, "long-details", '"call": {', "d action")
            t.send(b"d")
            t.expect_screen("d details")
            t.send(b"1")
            task_done(t, "feature-long")
            t.send(b"feature-diff\r")
            box(t, "Make this change to long.html?", "more lines · PgDn")
            t.save(screens, "long-diff-1", "− <p>old 0</p>")
            for _ in range(10):
                t.send(b"\x1b[6~")
            t.save(screens, "long-diff-2", "↑ ")
            t.send(b"n")
            t.expect_screen("Say what to do instead")
            t.send(b"\r")
            task_done(t, "feature-diff")
            t.quit()
        finally:
            t.close()
    print("PASS: a long command and a long diff scroll inside the box; d shows the action")


def plain_terminals(binary, screens):
    with fixture(binary) as f:
        project(f)
        t = Terminal(f, "--mode", "build", height=24, no_color=True)
        try:
            t.expect_screen("Tab mode")
            t.send(b"feature-page\r")
            box(t, "Run this command?")
            t.save(screens, "no-color-command", "❯ 2. No")
            t.send(b"1")
            task_done(t, "feature-page")
            t.quit()
        finally:
            t.close()
        t = Terminal(f, "--mode", "build", dumb=True)
        try:
            t.expect("› ")
            t.send(b"feature-echo dumb\r")
            t.expect("allow? [y yes / s yes, for this session / n no]")
            time.sleep(0.4)
            t.send(b"y")
            t.expect("build › ", after=("Done: feature-echo dumb", "done ·"))
            t.send(b"/quit\r")
            t.expect("Saved. Continue with:")
        finally:
            t.close()
    print("PASS: with NO_COLOR the box is usable; with TERM=dumb the one-line question stays")


CASES = {
    "sizes": kinds_and_sizes,
    "keys": keys,
    "instead": instead,
    "strict": strict,
    "stray": stray,
    "long": long_actions,
    "plain": plain_terminals,
}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", default=".venv/bin/gearfifth")
    parser.add_argument("--screens", type=Path)
    parser.add_argument("--case", choices=["all", *CASES], default="all")
    args = parser.parse_args()
    binary = str(Path(args.binary).resolve(strict=True))
    for name, case in CASES.items():
        if args.case in ("all", name):
            case(binary, args.screens)


if __name__ == "__main__":
    main()
