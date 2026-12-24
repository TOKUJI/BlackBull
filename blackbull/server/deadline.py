"""Loop-scoped shared deadline scanner.

Enforcement can lag by one BB_DEADLINE_TICK_MS interval. The registry must
quiesce when empty and resume on the next arm; each loop owns its scanner.
"""
from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from weakref import WeakValueDictionary

from ..env import read_setting


logger = logging.getLogger(__name__)

TICK_S: float = max(0.01, read_setting('deadline_tick_ms') / 1000.0)
_INF = float('inf')


class _Scanner:
    def __init__(self, loop):
        self.loop = loop
        self.registry: set[_Armed] = set()
        self.handle = None

    def register(self, deadline, seconds):
        self.registry.add(deadline)
        if self.handle is None:
            self.handle = self.loop.call_later(TICK_S, self.tick)
        deadline._at = self.loop.time() + seconds

    def tick(self):
        now = self.loop.time()
        for deadline in list(self.registry):
            if deadline._at <= now:
                try:
                    deadline._expire()
                except Exception:
                    logger.exception('deadline callback failed')
        self.handle = self.loop.call_later(TICK_S, self.tick) if self.registry else None


# Only timers and their owners keep a scanner (and its loop) alive.
_scanners: WeakValueDictionary[int, _Scanner] = WeakValueDictionary()


def _scanner(loop):
    scanner = _scanners.get(id(loop))
    if scanner is None:
        scanner = _scanners[id(loop)] = _Scanner(loop)
    return scanner


class _Armed:
    __slots__ = ('_scanner', '_at')

    def __init__(self):
        self._scanner = None
        self._at = _INF

    def arm(self, seconds: float) -> None:
        if seconds <= 0:
            self.disarm()
            return
        scanner = self._scanner
        if scanner is None:
            scanner = self._scanner = _scanner(asyncio.get_running_loop())
        if self._at is _INF:
            scanner.register(self, seconds)
        else:
            self._at = scanner.loop.time() + seconds

    def when(self) -> float:
        """Loop time it expires at; ``inf`` while disarmed."""
        return self._at

    def disarm(self) -> None:
        if self._at is not _INF:
            self._scanner.registry.discard(self)
            self._at = _INF


class Deadline(_Armed):
    """A deadline the shared scanner enforces: *on_expiry* runs once it passes,
    on the loop, synchronously, at most one tick late.
    """

    __slots__ = ('_on_expiry',)

    def __init__(self, on_expiry: Callable[[], None]) -> None:
        super().__init__()
        self._on_expiry = on_expiry

    def _expire(self) -> None:
        self.disarm()
        self._on_expiry()


class ReadDeadline(_Armed):
    """Raises ``TimeoutError`` from the wait *fail_wait* ends, in whichever
    task waits.  Disarm it when the read is over."""

    __slots__ = ('_fail_wait',)

    def __init__(self, fail_wait: Callable[[BaseException], bool]) -> None:
        super().__init__()
        self._fail_wait = fail_wait

    def _expire(self) -> None:
        # Input has just arrived if it fails: the read may wait again, so the
        # next tick asks again.
        if self._fail_wait(TimeoutError()):
            self.disarm()


class Guard(_Armed):
    """Bound the body of ``with guard.within(seconds):`` and raise ``TimeoutError``.

    Expiry cancels the task that created the guard; a read that completes in
    the tick the deadline fires is still a timeout, as with ``asyncio.timeout``.
    """

    __slots__ = ('_task', '_seconds', '_fired')

    def __init__(self, seconds: float = 0.0, *, _bind_task: bool = True) -> None:
        super().__init__()
        self._task = asyncio.current_task() if _bind_task else None
        self._seconds = seconds
        self._fired = False

    def within(self, seconds: float) -> 'Guard':
        self._seconds = seconds
        return self

    def _expire(self) -> None:
        self.disarm()
        self._fired = True
        task = self._task
        if task is not None and not task.done():
            task.cancel()

    def __enter__(self) -> 'Guard':
        self._fired = False
        if self._seconds > 0:
            scanner = self._scanner
            if scanner is None:
                scanner = self._scanner = _scanner(self._task.get_loop())
            scanner.register(self, self._seconds)
        return self

    def __exit__(self, exc_type, exc, tb) -> bool:
        if self._at is not _INF:
            self._scanner.registry.discard(self)
            self._at = _INF
        if self._fired and (exc_type is None or exc_type is asyncio.CancelledError):
            # The cancel this guard requested must not outlive it.
            self._task.uncancel()
            raise TimeoutError
        return False


class SharedGuard(Guard):
    """A ``Guard`` several tasks may enter at once, as concurrent drains do.

    The first to enter owns the deadline and is the one cancelled; a task that
    enters while another owns it rides along without rearming it.
    """

    __slots__ = ()

    def __init__(self, seconds: float) -> None:
        # No task yet: a writer may be built outside the loop.
        super().__init__(seconds, _bind_task=False)

    def __enter__(self) -> 'SharedGuard':
        if self._task is None and self._seconds > 0:
            self._task = asyncio.current_task()
            self._fired = False
            loop = self._task.get_loop()
            scanner = self._scanner
            if scanner is None or scanner.loop is not loop:
                scanner = self._scanner = _scanner(loop)
            scanner.register(self, self._seconds)
        return self

    def __exit__(self, exc_type, exc, tb) -> bool:
        if self._task is not asyncio.current_task():
            return False
        try:
            return Guard.__exit__(self, exc_type, exc, tb)
        finally:
            self._task = None
