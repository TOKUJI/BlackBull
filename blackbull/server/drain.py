"""Tell the protocols a server is serving that it is retiring their connections."""

from collections.abc import Callable


class Drain:
    __slots__ = ('requested', '_listeners')

    def __init__(self) -> None:
        self.requested = False
        self._listeners: dict[Callable[[], None], None] = {}

    def register(self, notify: Callable[[], None]) -> None:
        self._listeners[notify] = None
        if self.requested:
            notify()

    def unregister(self, notify: Callable[[], None]) -> None:
        del self._listeners[notify]

    def begin(self) -> None:
        self.requested = True
        for notify in tuple(self._listeners):
            notify()
