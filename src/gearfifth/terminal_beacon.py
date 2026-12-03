"""Signs outside the panel (SPEC-2, section 5): the tab title, the terminal's progress
report and the bell, so a person in another tab or window sees how the task goes.

Only the full-screen terminal makes a ``Beacon`` (terminal_screen.py) and updates it on the
panel's tick; plain and one-task runs never write these. NO_COLOR does not change them, as
they carry no colour. No setting turns them off: the progress report goes only to terminals
known to show it, and a terminal that knows no title or bell passes them over.

- Tab title (OSC 2), at most 30 characters, sent when its words change: ``⚙ <task>`` while
  working (``⚙ 3m · <task>`` from a minute), ``? Needs you · <task>``, ``‖ Held · <task>``,
  ``✓ Done 1:46 · <task>``, ``✗ Stopped · <task>``. The old title is saved first (CSI 22;2t)
  and put back after the next key once the task has ended, and at exit (CSI 23;2t, after an
  empty title for a terminal that keeps no saved titles).
- Progress report (OSC 9;4) in Windows Terminal, ConEmu, Ghostty, iTerm2 and WezTerm, never
  inside tmux or screen: working ``1;<plan done %>`` or ``3`` without a plan; needs you or
  held ``4;<%>``; done ``1;100``; stopped, or done with the last command failed, ``2;<%>``
  (no percent without a plan); each until the key that puts the title back, then ``0``.
  Sent again every 10 s.
- Bell, once, when with no key for 20 s a question opens, a hold not by the person begins,
  the task ends or a watch (a rule of kind "watch") fires; at most one in 30 s; never for
  working or Keep an eye, nor for what was there when the beacon began.
"""

from __future__ import annotations

import unicodedata

from .activity import clock

TITLE_CHARS = 30
AWAY_MS = 20_000  # no key for this long: the person is away, and the bell may ring
BELL_GAP_MS = 30_000
RESEND_MS = 10_000
SAVE_TITLE = "\x1b[22;2t"
PUT_BACK_TITLE = "\x1b]2;\x07\x1b[23;2t"
BELL = "\x07"
# TERM_PROGRAM of terminals that show the progress report.
REPORTING = {"ghostty", "iTerm.app", "WezTerm"}


def reports_progress(env) -> bool:
    """Whether the terminal is known to show OSC 9;4, outside tmux and screen, which
    would pass it to a terminal they do not know."""
    if env.get("TMUX") or env.get("STY") or env.get("TERM_PROGRAM") == "tmux":
        return False
    return (
        bool(env.get("WT_SESSION"))
        or env.get("ConEmuANSI") == "ON"
        or env.get("TERM_PROGRAM") in REPORTING
    )


def state_of(activity) -> str:
    """idle, working, needs_you, held, done or stopped."""
    if activity.task_started_ms is None:
        return "idle"
    level = activity.now.level
    if level in {"done", "stopped"}:
        return level
    if level == "needs_you" or activity.needs_you:
        return "needs_you"
    if activity.hold is not None and activity.hold.state == "held":
        return "held"
    return "working" if level in {"working", "keep_an_eye"} else "idle"


def title_of(activity, state: str, now_ms: int) -> str:
    started = activity.task_started_ms
    if state == "working":
        minutes = max(0, now_ms - started) // 60_000
        head = f"⚙ {minutes}m · " if minutes else "⚙ "
    elif state == "done":
        head = f"✓ Done {clock(activity.task_ended_ms - started)} · "
    else:
        head = {"needs_you": "? Needs you · ", "held": "‖ Held · ", "stopped": "✗ Stopped · "}[
            state
        ]
    # A control character could end the sequence early: each is a space; format
    # characters and lone surrogates are left out.
    words = "".join(
        " " if kind == "Cc" else "" if kind in {"Cf", "Cs"} else char
        for char, kind in ((char, unicodedata.category(char)) for char in str(activity.title))
    )
    words = " ".join(words.split())
    room = TITLE_CHARS - len(head)
    if len(words) > room:
        words = words[: room - 1].rstrip() + "…"
    return head + words if words else head.rstrip(" ·")


def report_of(activity, state: str) -> str:
    plan = activity.plan
    percent = round(activity.plan_done * 100 / len(plan)) if plan else None
    part = f";{percent}" if percent is not None else ""
    if state == "working":
        return "1" + part if part else "3"
    if state in {"needs_you", "held"}:
        return "4" + part
    if state == "done" and activity.now.mark != "failed":
        return "1;100"
    return "2" + part


def signs_of(activity, state: str) -> set[tuple]:
    """What may ring the bell, each by what makes it new."""
    signs = set()
    if state == "needs_you":
        signs.add(("question", activity.now.since_ms))
    hold = activity.hold
    if state == "held" and hold.by != "you":
        signs.add(("hold", hold.since_ms, hold.rule_id))
    if state in {"done", "stopped"}:
        signs.add(("end", activity.task_started_ms, activity.task_ended_ms))
    for rule in activity.rules:
        if rule.kind == "watch" and rule.fired_ms is not None:
            signs.add(("watch", rule.id, rule.fired_ms))
    return signs


class Beacon:
    """The full-screen terminal's signs outside the panel; ``write_raw`` sends text to
    the terminal as it is. Nothing it meets is raised into the screen."""

    def __init__(self, write_raw, env):
        self.write_raw = write_raw
        self.progress = reports_progress(env)
        self.title = ""  # the title shown; "" while the old one is up
        self.report = ""  # the progress report shown, as "1;67"; "" for none
        self.report_at = 0
        self.seen: set[tuple] | None = None  # None until the first update
        self.bell_at: int | None = None
        self.closed = False

    def update(self, activity, now_ms: int, key_ms: int | None) -> None:
        """The panel's tick: ``activity`` is its snapshot, ``key_ms`` the last key."""
        if self.closed:
            return
        try:
            text = self._update(activity, now_ms, key_ms)
        except (AttributeError, KeyError, TypeError, ValueError):
            return
        self._write(text)

    def restore(self) -> None:
        """At exit: the old title back and the progress report cleared; nothing after."""
        if self.closed:
            return
        self.closed = True
        self._write(self._put_back())

    def _update(self, activity, now_ms, key_ms) -> str:
        state = state_of(activity)
        text = ""
        signs = signs_of(activity, state)
        new = signs - self.seen if self.seen is not None else set()
        self.seen = signs if self.seen is None else self.seen | signs
        away = key_ms is None or now_ms - key_ms >= AWAY_MS
        if new and away and (self.bell_at is None or now_ms - self.bell_at >= BELL_GAP_MS):
            text, self.bell_at = BELL, now_ms
        ended = activity.task_ended_ms
        seen_end = ended is not None and key_ms is not None and key_ms > ended
        if state == "idle" or state in {"done", "stopped"} and seen_end:
            return text + self._put_back()
        words = title_of(activity, state, now_ms)
        if words != self.title:
            text += ("" if self.title else SAVE_TITLE) + f"\x1b]2;{words}\x07"
            self.title = words
        if self.progress:
            report = report_of(activity, state)
            if report != self.report or now_ms - self.report_at >= RESEND_MS:
                text += f"\x1b]9;4;{report}\x07"
                self.report, self.report_at = report, now_ms
        return text

    def _put_back(self) -> str:
        text = (PUT_BACK_TITLE if self.title else "") + ("\x1b]9;4;0\x07" if self.report else "")
        self.title = self.report = ""
        return text

    def _write(self, text: str) -> None:
        if text:
            try:
                self.write_raw(text)
            except (OSError, ValueError):
                pass
