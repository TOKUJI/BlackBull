"""MQTT-private FIFO bounded by message count and retained wire-size charge.

The queue owns waiting messages, not the consumer's active message or the
producer's single admission candidate. Closing wakes waiters without requiring
room for a sentinel. No task is created for a blocked admission.
"""
from __future__ import annotations

import asyncio
from collections import OrderedDict, deque
from collections.abc import Callable

from ..actor import Message
from ..server.cap_log import log_cap_hit


class MailboxClosed(RuntimeError):
    """The owner stopped accepting messages."""


class MailboxTooLarge(ValueError):
    """A single message cannot fit the byte budget, even in an empty queue."""


class Mailbox(asyncio.Queue[Message]):
    """Actor inbox bounded by positive message-count and wire-byte budgets.

    size_of charges queued wire bytes, not heap usage. MailboxTooLarge means a
    message cannot fit even when empty; QueueFull means put_nowait lacks current
    space, while put waits. close wakes all waiters without a sentinel. Puts
    then raise MailboxClosed; gets drain queued items before raising it unless
    close(discard=True) drops them. See docs/about/mqtt-actor-design.md for
    which actors may wait for space without deadlocking.
    """

    def __init__(self, maxsize: int, max_bytes: int,
                 size_of: Callable[[Message], int], *, broker: bool = False) -> None:
        if maxsize <= 0 or max_bytes <= 0:
            raise ValueError('MQTT mailbox limits must be positive')
        super().__init__(maxsize=maxsize)
        self.max_bytes = max_bytes
        self.queued_bytes = 0
        self.closed = False
        self._size_of = size_of
        self._broker = broker
        self._sizes: deque[int] = deque()
        self._writers: OrderedDict[asyncio.Event, int] | None = None
        self._available = asyncio.Event()

    def _enqueue(self, item: Message, size: int) -> None:
        super().put_nowait(item)
        self._sizes.append(size)
        self.queued_bytes += size
        self._available.set()

    def _get(self) -> Message:
        item = super()._get()
        self.queued_bytes -= self._sizes.popleft()
        if self._writers:
            self._wake_writer(self._writers)
        return item

    def _wake_writer(self, writers: OrderedDict[asyncio.Event, int]) -> None:
        ready = next(iter(writers))
        if self.queued_bytes + writers[ready] <= self.max_bytes:
            ready.set()

    def offer(self, item: Message, size: int | None = None) -> int | None:
        """Return the wire charge for a rejected offer so retries reuse it."""
        if self.closed:
            raise MailboxClosed('MQTT mailbox is closed')
        if size is None:
            size = self._size_of(item)
        if self._writers or self.queued_bytes + size > self.max_bytes:
            return size
        try:
            self._enqueue(item, size)
        except asyncio.QueueFull:
            return size
        return None

    def log_limit(self, size: int) -> None:
        requested = self.queued_bytes + size
        if requested > self.max_bytes:
            log_cap_hit('mqtt_broker_inbox_max_bytes' if self._broker else 'mqtt_connection_inbox_max_bytes',
                        requested=requested,
                        limit=self.max_bytes, protocol='mqtt')
        elif self.full():
            log_cap_hit('mqtt_broker_inbox_maxsize' if self._broker else 'mqtt_connection_inbox_maxsize',
                        requested=self.qsize() + 1,
                        limit=self.maxsize, protocol='mqtt')

    def _check_size(self, size: int) -> None:
        if size > self.max_bytes:
            raise MailboxTooLarge('MQTT message exceeds mailbox byte budget')

    def put_nowait(self, item: Message) -> None:
        size = self.offer(item)
        if size is not None:
            self._check_size(size)
            raise asyncio.QueueFull

    async def put(self, item: Message) -> None:
        size = self.offer(item)
        if size is None:
            return
        self.log_limit(size)
        self._check_size(size)
        writers = self._writers
        if writers is None:
            writers = self._writers = OrderedDict()
        ready = asyncio.Event()
        writers[ready] = size
        try:
            while True:
                await ready.wait()
                if self.closed:
                    raise MailboxClosed('MQTT mailbox is closed')
                if not self.full() and self.queued_bytes + size <= self.max_bytes:
                    self._enqueue(item, size)
                    return
                ready.clear()
        finally:
            del writers[ready]
            if not writers:
                self._writers = None
            elif not self.full():
                self._wake_writer(writers)

    def wake_if_empty(self, item: Message) -> None:
        """An internal notification must survive cancellation of all waiting writers."""
        if self.empty() and not self.closed:
            size = self._size_of(item)
            self._check_size(size)
            self._enqueue(item, size)

    async def get(self) -> Message:
        while True:
            try:
                return self.get_nowait()
            except asyncio.QueueEmpty:
                if self.closed:
                    raise MailboxClosed('MQTT mailbox is drained') from None
                self._available.clear()
                await self._available.wait()

    def close(self, *, discard: bool = False) -> None:
        self.closed = True
        if discard:
            while not self.empty():
                self.get_nowait()
                self.task_done()
        if self._writers:
            for writer in self._writers:
                writer.set()
        self._available.set()
