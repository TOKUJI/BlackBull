"""Small primitives shared by resource-owning cleanup paths."""
import asyncio
from typing import TypeVar

_T = TypeVar('_T')

_CLEANUP_TIMEOUT = 8.0


async def wait_for_cleanup(completion: asyncio.Future[_T]) -> _T:
    """Defer caller cancellation until an owned cleanup finishes."""
    cancelled = None
    while not completion.done():
        try:
            await asyncio.shield(completion)
        except asyncio.CancelledError as exc:
            cancelled = exc
    result = completion.result()
    if cancelled is not None:
        raise cancelled
    return result


async def cancel_and_wait(*tasks: asyncio.Task) -> None:
    """Cancel *tasks* and wait for them to end, dropping what they end with.

    A cancellation aimed at the caller during the wait still propagates, once
    the awaited task has ended: it is forwarded to that task, which may absorb
    it, but it raises the caller's cancel count, which the tasks' own does not.
    """
    caller = asyncio.current_task()
    cancelling = caller.cancelling()
    for task in tasks:
        task.cancel()
    for i, task in enumerate(tasks):
        try:
            await task
        except (asyncio.CancelledError, Exception):
            pass  # how the task ended; the caller's cancellation is told apart below
        if caller.cancelling() > cancelling:
            for rest in tasks[i + 1:]:
                rest.add_done_callback(_retrieved)
            raise asyncio.CancelledError


def _retrieved(task: asyncio.Task) -> None:
    if not task.cancelled():
        task.exception()


def combine_cleanup_errors(*errors):
    """Keep one error's identity; group distinct concurrent failures."""
    unique = []
    seen = set()
    for error in errors:
        if error is not None and id(error) not in seen:
            unique.append(error)
            seen.add(id(error))
    if len(unique) < 2:
        return unique[0] if unique else None
    return BaseExceptionGroup('cleanup failed', unique)


class _AsyncCleanupBudget:
    """One lazy absolute deadline shared by every async cleanup owner."""

    def __init__(self, timeout: float = _CLEANUP_TIMEOUT):
        self._timeout = timeout
        self._deadline: float | None = None

    def start(self, timeout: float | None = None) -> None:
        if self._deadline is None:
            self._deadline = (asyncio.get_running_loop().time()
                              + (self._timeout if timeout is None else timeout))

    def remaining(self) -> float:
        self.start()
        return max(0.0, self._deadline - asyncio.get_running_loop().time())


async def _cancel_tasks(tasks, budget: _AsyncCleanupBudget) -> Exception | None:
    tasks = [task for task in tasks if task is not None]
    pending = [task for task in tasks if not task.done()]
    for task in pending:
        task.cancel()
    if pending:
        await asyncio.sleep(0)
        pending = [task for task in pending if not task.done()]
    if pending and budget.remaining() > 0:
        _done, pending = await asyncio.wait(pending, timeout=budget.remaining())
    errors = []
    for task in tasks:
        if not task.done() or task.cancelled():
            continue
        try:
            task_error = task.exception()
        except asyncio.CancelledError:
            continue
        except Exception as exc:
            task_error = exc
        if isinstance(task_error, Exception):
            errors.append(task_error)
    if pending:
        errors.append(TimeoutError(
            'async cleanup did not finish before the deadline'))
    return combine_cleanup_errors(*errors)
