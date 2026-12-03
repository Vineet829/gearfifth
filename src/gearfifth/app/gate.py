"""When a question card may take an answer. No Qt here.

A new question must never be answered by a click or key made before the person
could have read it: a double click whose second press lands on the next card, a
key held down as the card appears, or keys typed into the message box just then.

``InputTracker`` sees every key and mouse button of the window go down and up.
``AnswerGate`` keeps how long its card has been visible, counting only time while
the window is shown, in front and not minimised. An answer is taken:

1. from a key or a mouse button only when that press is a key-down or button-down
   that follows its own release (a held key's auto-repeat never counts) and began
   after the card had been visible for ``WAIT_SECONDS``;
2. never for time while the window is hidden or minimised: the wait starts again
   when the card can be seen again;
3. from an activation that comes with no key or button event, as assistive
   technology sends, once the wait has passed and no key or button that went down
   before the wait ended is still held.

A press that arrives too early does not count, starts the wait again, and is
remembered so the card can say so.
"""

from __future__ import annotations

import time
from collections.abc import Callable

WAIT_SECONDS = 0.6


class InputTracker:
    """Which keys and buttons are down, and since when."""

    def __init__(self, clock: Callable[[], float] = time.monotonic):
        self.clock = clock
        self.held: dict[str, float] = {}
        self.fresh: dict[str, bool] = {}
        # When each key or button last went down freshly, kept after it goes up: a
        # click is reported after its release.
        self.last: dict[str, float] = {}

    def down(self, name: str, *, repeat: bool = False) -> None:
        """A key or button went down. A repeat, or a second down without an up in
        between, is not a fresh press."""
        fresh = not repeat and name not in self.held
        self.fresh[name] = fresh
        if fresh:
            self.held[name] = self.clock()
            self.last[name] = self.held[name]

    def up(self, name: str) -> None:
        self.held.pop(name, None)
        self.fresh.pop(name, None)

    def pressed_at(self, name: str) -> float | None:
        """When a fresh press of ``name`` began; None for a repeat or no press."""
        return self.held.get(name) if self.fresh.get(name) else None

    def held_before(self, moment: float) -> bool:
        return any(started < moment for started in self.held.values())


class AnswerGate:
    def __init__(
        self,
        clock: Callable[[], float] = time.monotonic,
        wait: float = WAIT_SECONDS,
        tracker: InputTracker | None = None,
    ):
        self.clock = clock
        self.wait = wait
        self.tracker = tracker or InputTracker(clock)
        self._since: float | None = None
        # Whether a press was refused, so the card can say so.
        self.ignored = False

    def shown(self) -> None:
        """The card can be seen: start the wait unless it already runs."""
        if self._since is None:
            self._since = self.clock()

    def hidden(self) -> None:
        """The card or its window cannot be seen: the next showing waits again."""
        self._since = None

    def ready(self) -> bool:
        return self._since is not None and self.clock() - self._since >= self.wait - 1e-9

    def ready_at(self) -> float | None:
        return None if self._since is None else self._since + self.wait

    def remaining(self) -> float:
        if self._since is None:
            return self.wait
        return max(0.0, self.wait - (self.clock() - self._since))

    def _refuse(self) -> bool:
        self.ignored = True
        if self._since is not None and not self.ready():
            self._since = self.clock()
        return False

    def press(self, name: str) -> bool:
        """A key or button of this name just went down on the card (the tracker has
        seen it). True when this press may answer."""
        started = self.tracker.pressed_at(name)
        if started is None:
            # A repeat, or a key held since before: never an answer, no new wait.
            self.ignored = self.ignored or not self.ready()
            return False
        moment = self.ready_at()
        if not self.ready() or moment is None or started < moment:
            return self._refuse()
        return True

    def released_press(self, name: str, *, within: float = 5.0) -> bool:
        """A press of ``name`` that has already ended, as a page reports a click or a
        key after the fact. It counts when its last fresh down began after the card
        took answers, no longer than ``within`` seconds ago, and is not still held
        from before."""
        started = self.tracker.last.get(name)
        moment = self.ready_at()
        if started is None or moment is None or not self.ready():
            return self._refuse()
        if started < moment or self.clock() - started > within:
            return self._refuse()
        held = self.tracker.held.get(name)
        if held is not None and held < moment:
            self.ignored = True
            return False
        return True

    def activation(self) -> bool:
        """An activation with no key or button event of its own."""
        moment = self.ready_at()
        if not self.ready() or moment is None:
            return self._refuse()
        if self.tracker.held_before(moment):
            self.ignored = True
            return False
        return True
