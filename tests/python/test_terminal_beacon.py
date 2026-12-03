"""The signs outside the panel (terminal_beacon.py, SPEC-2 section 5): the tab title, the
terminal's progress report and the bell, as the exact bytes each state writes."""

import re
from dataclasses import replace

import pytest
from activity_fixtures import T0, TITLE, at, snapshots
from test_terminal_interactive import PtyClient

from gearfifth.activity import Hold, Now, Rule
from gearfifth.terminal_beacon import Beacon

SAVE, PUT_BACK = "\x1b[22;2t", "\x1b]2;\x07\x1b[23;2t"
BELL = "\x07"
# Terminals known to show the progress report, and others that do not get it.
REPORTING = [
    {"WT_SESSION": "4ad1a2b0"},
    {"ConEmuANSI": "ON"},
    {"TERM_PROGRAM": "ghostty"},
    {"TERM_PROGRAM": "iTerm.app"},
    {"TERM_PROGRAM": "WezTerm"},
]
SILENT = [
    {},
    {"TERM_PROGRAM": "Apple_Terminal"},
    {"TERM_PROGRAM": "vscode"},
    {"ConEmuANSI": "OFF"},
    {"TERM_PROGRAM": "ghostty", "TMUX": "/private/tmp/tmux-501/default,1234,0"},
    {"TERM_PROGRAM": "tmux"},
    {"TERM_PROGRAM": "iTerm.app", "STY": "1234.ttys001.host"},
]

S = snapshots()
HELD = replace(S["mid_work"], hold=Hold(state="held", by="rule", rule_id="r1", since_ms=at(44)))
HELD_BY_YOU = replace(S["mid_work"], hold=Hold(state="held", by="you", since_ms=at(44)))
NO_PLAN = replace(S["mid_work"], plan=(), plan_done=0)
FAILED = replace(S["done"], now=replace(S["done"].now, mark="failed"))


def title(text):
    return f"\x1b]2;{text}\x07"


def rang(text) -> bool:
    """Whether a bell was written: a BEL that does not end a title or a report."""
    return BELL in re.sub("\x1b\\][^\x07]*\x07", "", text)


def report(state):
    return f"\x1b]9;4;{state}\x07"


class Terminal:
    def __init__(self, env=None):
        self.written = []
        self.beacon = Beacon(self.written.append, env or {})

    def update(self, activity, seconds, key=0.0):
        self.beacon.update(activity, at(seconds), None if key is None else at(key))
        return self.take()

    def take(self):
        text = "".join(self.written)
        self.written.clear()
        return text


def test_the_tab_title_says_each_state_in_at_most_30_characters():
    terminal = Terminal()  # the person is here (a key a second before): no bell
    assert TITLE == "Lower the names in the parser and add notes"
    assert terminal.update(S["idle"], 0) == ""
    assert terminal.update(S["mid_work"], 43, key=42) == SAVE + title(
        "⚙ Lower the names in the pars…"
    )
    assert terminal.update(S["mid_work"], 44, key=43) == ""  # the words did not change
    assert terminal.update(S["keep_an_eye"], 50, key=49) == ""
    assert terminal.update(S["mid_work"], 61, key=60) == title("⚙ 1m · Lower the names in the…")
    assert terminal.update(S["needs_you"], 70, key=69) == title("? Needs you · Lower the names…")
    assert terminal.update(HELD, 75, key=74) == title("‖ Held · Lower the names in t…")
    assert terminal.update(S["done"], 95, key=89) == title("✓ Done 1:30 · Lower the names…")
    stopped = Terminal()  # stopped at 0:50
    assert stopped.update(S["stopped"], 52, key=49) == SAVE + title(
        "✗ Stopped · Lower the names i…"
    )
    for text in (title("⚙ Lower the names in the pars…"), title("✓ Done 1:30 · Lower the names…")):
        assert len(text) - 5 == 30


def test_the_title_is_put_back_after_a_key_once_the_task_ended_and_at_exit():
    terminal = Terminal()
    assert terminal.update(S["mid_work"], 43, key=43) == SAVE + title(
        "⚙ Lower the names in the pars…"
    )
    assert terminal.update(S["mid_work"], 44, key=44) == ""  # a key while it works keeps it
    assert terminal.update(S["done"], 95, key=89) == title("✓ Done 1:30 · Lower the names…")
    assert terminal.update(S["done"], 96, key=96) == PUT_BACK
    assert terminal.update(S["done"], 97, key=96) == ""
    terminal.beacon.restore()
    assert terminal.take() == ""
    # At exit while a task runs: put back once, then nothing more is written.
    terminal = Terminal()
    terminal.update(S["mid_work"], 43)
    terminal.beacon.restore()
    terminal.beacon.restore()
    assert terminal.take() == PUT_BACK
    assert terminal.update(S["needs_you"], 70) == ""


def test_a_title_is_cleaned_of_control_characters():
    terminal = Terminal()
    odd = replace(S["mid_work"], title="Fix\x1b]2;x\x07 the\nparser‮\x9c now")
    assert terminal.update(odd, 43) == SAVE + title("⚙ Fix ]2;x the parser now")
    terminal = Terminal()
    assert terminal.update(replace(S["mid_work"], title=""), 43) == SAVE + title("⚙")


@pytest.mark.parametrize("env", REPORTING)
def test_the_progress_report_per_state(env):
    terminal = Terminal(env)
    head = SAVE + title("⚙ Lower the names in the pars…")
    assert terminal.update(S["mid_work"], 43) == head + report("1;67")
    assert Terminal(env).update(NO_PLAN, 43) == head + report("3")
    assert terminal.update(S["needs_you"], 70).endswith(report("4;67"))
    assert Terminal(env).update(HELD, 75).endswith(report("4;67"))
    assert terminal.update(S["done"], 95).endswith(report("1;100"))
    assert terminal.update(S["done"], 96, key=96) == PUT_BACK + report("0")
    assert Terminal(env).update(S["stopped"], 52).endswith(report("2;67"))
    assert Terminal(env).update(FAILED, 95).endswith(report("2;100"))
    assert (
        Terminal(env).update(replace(S["stopped"], plan=(), plan_done=0), 52).endswith(report("2"))
    )
    stopped = Terminal(env)
    stopped.update(S["stopped"], 52)
    stopped.beacon.restore()
    assert stopped.take() == PUT_BACK + report("0")


@pytest.mark.parametrize("env", SILENT)
def test_no_progress_report_where_it_is_not_known_or_inside_tmux(env):
    terminal = Terminal(env)
    written = "".join(
        terminal.update(activity, seconds)
        for activity, seconds in ((S["mid_work"], 43), (S["needs_you"], 70), (S["done"], 95))
    )
    assert "\x1b]9;4" not in written and title("⚙ Lower the names in the pars…") in written


def test_the_progress_report_is_sent_again_every_10_seconds():
    terminal = Terminal({"TERM_PROGRAM": "ghostty"})
    terminal.update(S["mid_work"], 43)
    assert terminal.update(S["mid_work"], 48) == ""
    assert terminal.update(S["mid_work"], 52.9) == ""
    assert terminal.update(S["mid_work"], 53) == report("1;67")


def test_no_color_changes_nothing():
    plain, coloured = (
        Terminal({"TERM_PROGRAM": "WezTerm", "NO_COLOR": "1"}),
        Terminal({"TERM_PROGRAM": "WezTerm"}),
    )
    for activity, seconds in ((S["mid_work"], 43), (S["needs_you"], 70), (S["done"], 95)):
        assert plain.update(activity, seconds) == coloured.update(activity, seconds)


def test_the_bell_rings_once_when_a_question_opens_while_away():
    terminal = Terminal()
    terminal.update(S["mid_work"], 43)
    assert rang(terminal.update(S["needs_you"], 70))  # no key for 70 s
    assert terminal.update(S["needs_you"], 71) == ""
    # A key 10 s before: the person is here, and no bell comes later for it.
    terminal = Terminal()
    terminal.update(S["mid_work"], 43, key=60)
    assert not rang(terminal.update(S["needs_you"], 70, key=60))
    assert not rang(terminal.update(S["needs_you"], 90, key=60))


def test_the_bell_rings_when_the_task_ends_or_a_rule_holds_or_a_watch_fires():
    for activity in (
        S["done"],
        S["stopped"],
        HELD,
        replace(
            S["mid_work"], rules=(Rule(id="w1", kind="watch", action="tell", fired_ms=at(80)),)
        ),
    ):
        terminal = Terminal()
        terminal.update(S["mid_work"], 43)
        assert rang(terminal.update(activity, 95)), activity.now.level


def test_no_bell_for_working_keep_an_eye_or_your_own_hold():
    terminal = Terminal()
    terminal.update(S["idle"], 0)
    for activity, seconds in ((S["mid_work"], 43), (S["keep_an_eye"], 50), (HELD_BY_YOU, 75)):
        assert not rang(terminal.update(activity, seconds))


def test_at_most_one_bell_in_30_seconds():
    terminal = Terminal()
    terminal.update(S["mid_work"], 43)
    assert rang(terminal.update(S["needs_you"], 70))
    assert not rang(terminal.update(S["done"], 95))  # 25 s after the last bell
    later = replace(S["needs_you"], now=Now("needs_you", "Needs you", (), at(120)))
    terminal.update(S["mid_work"], 110)
    assert rang(terminal.update(later, 120))


def test_what_was_there_when_the_beacon_began_does_not_ring():
    terminal = Terminal()
    assert not rang(terminal.update(S["needs_you"], 70))
    assert not rang(terminal.update(S["needs_you"], 100))


def test_a_failing_terminal_is_not_raised_into_the_screen():
    def broken(_text):
        raise OSError(5, "Input/output error")

    beacon = Beacon(broken, {"TERM_PROGRAM": "ghostty"})
    beacon.update(S["mid_work"], at(43), T0)
    beacon.update(object(), at(44), T0)  # something it cannot read
    beacon.restore()


# ------------------------------------------------------------------ in a real terminal


def written_signs(output: bytes) -> list[str]:
    text = output.decode(errors="replace")
    signs = [sign for sign in ("\x1b]2;", "\x1b]9;4", "\x1b[22;2t", "\x1b[23;2t") if sign in text]
    return signs + (["bell"] if rang(text) else [])


@pytest.mark.parametrize("how", ["dumb", "one task"])
def test_nothing_is_written_in_plain_or_one_task_runs(tmp_path, how):
    client = PtyClient(
        tmp_path, "dumb" if how == "dumb" else "", args=["quick"] if how == "one task" else []
    )
    try:
        if how == "dumb":
            client.until("plan › ")
            client.send("quick\r")
            client.until("NEXT_TASK_COMPLETED")
            client.send("/quit\r")
            client.until("Saved.")
        else:
            client.until("NEXT_TASK_COMPLETED")
        assert client.wait(timeout=10) == 0
    finally:
        client.close()
    assert written_signs(bytes(client.output)) == []


@pytest.mark.parametrize("plain", ["", "no_color"])
def test_the_full_screen_shows_the_title_and_puts_it_back(tmp_path, plain):
    client = PtyClient(tmp_path, plain)
    done = title("✓ Done 0:00 · quick").encode()
    try:
        client.until("plan › ")
        client.send("quick\r")
        client.until("NEXT_TASK_COMPLETED")
        client.until_condition(lambda: done in client.output)
        client.send("/quit\r")
        client.until("Saved.")
        assert client.wait(timeout=10) == 0
    finally:
        client.close()
    output = bytes(client.output)
    assert output.count(SAVE.encode()) == output.count(PUT_BACK.encode()) == 1
    assert output.index(SAVE.encode()) < output.index(done) < output.index(PUT_BACK.encode())
    assert b"\x1b]9;4" not in output  # xterm-256color is not known to show it


CRASH_AFTER_TASK = r"""
import asyncio
import gearfifth.terminal as terminal_module
_prompt = terminal_module.Terminal.prompt
_asked = []
async def _crash(self, *args, **kwargs):
    _asked.append(1)
    if len(_asked) == 2:
        await asyncio.sleep(1.5)  # the done task's title is up by now
        raise RuntimeError("a fault after the task")
    return await _prompt(self, *args, **kwargs)
terminal_module.Terminal.prompt = _crash
"""


@pytest.mark.parametrize("how", ["ctrl-d", "quit", "sigterm", "sighup", "crash", "forced quit"])
def test_every_way_out_puts_the_tab_title_back(tmp_path, how):
    import signal

    from test_terminal_interactive import DRIVER

    client = PtyClient(tmp_path, driver=(CRASH_AFTER_TASK if how == "crash" else "") + DRIVER)
    try:
        client.until("plan › ")
        if how in ("sigterm", "sighup", "forced quit"):
            # A task runs: its title is up.
            client.send("slow\r")
            client.until("STREAM_READY")
            client.until_condition(lambda: SAVE.encode() in client.output, timeout=5)
            if how == "forced quit":
                client.send("\x03\x03")  # both presses in one read: it quits at once
            else:
                number = signal.SIGTERM if how == "sigterm" else signal.SIGHUP
                client.process.send_signal(number)
        else:
            # The task is done and nothing was pressed since: its title is still up.
            client.send("quick\r")
            client.until_condition(lambda: SAVE.encode() in client.output, timeout=10)
            if how == "ctrl-d":
                client.until("NEXT_TASK_COMPLETED")
                client.send("\x04")
            elif how == "quit":
                client.until("NEXT_TASK_COMPLETED")
                client.send("/quit\r")
        client.wait(timeout=15)
    finally:
        client.close()
    output = bytes(client.output)
    assert SAVE.encode() in output
    # Put back after the last title was set: nothing of the task's title stays up.
    assert output.rindex(PUT_BACK.encode()) > output.rindex(SAVE.encode()), how
