"""Watch source changes for the reload supervisor."""
from __future__ import annotations

import logging
import sys
import threading
from collections.abc import Callable, Iterable
from pathlib import Path

logger = logging.getLogger(__name__)


#: Default extensions watched when the user does not specify ``include``.
#: Templates and config files are intentionally NOT watched by default —
#: most edits to those do not require a process restart.
_DEFAULT_WATCH_SUFFIXES = ('.py',)


#: How many changed paths a single log line names before it summarises.
#: One editor save is one path; a branch checkout is hundreds, and the
#: line has to stay readable in both cases.
_MAX_LOGGED_PATHS = 3


def _describe_changes(changes: Iterable[tuple[object, str]]) -> str:
    """Render one ``watchfiles`` batch as a bounded, stable path list."""
    paths = sorted({path for _, path in changes})
    head = ', '.join(paths[:_MAX_LOGGED_PATHS])
    hidden = len(paths) - _MAX_LOGGED_PATHS
    return f'{head} (+{hidden} more)' if hidden > 0 else head


def _default_filter(change, path: str) -> bool:  # noqa: ARG001
    """Accept only Python files for automatic reload.
    """
    return path.endswith(_DEFAULT_WATCH_SUFFIXES)


class FileChangeWatcher:
    """Daemon-thread wrapper around ``watchfiles.watch``.

    Parameters
    ----------
    paths:
        Iterable of filesystem paths to watch.  Each path can be a file
        or a directory; directories are watched recursively.
    on_change:
        Zero-argument callable invoked exactly once per debounced batch
        of file events.  Runs on the watcher thread, so must be cheap
        and threadsafe — typical use is to set a ``threading.Event``
        the master's main loop polls.
    watch_filter:
        Optional ``watchfiles`` ``watch_filter`` callable.  Defaults to
        ``*.py``-only.
    """

    def __init__(self, paths: Iterable[str | Path],
                 on_change: Callable[[], None],
                 watch_filter: Callable[..., bool] | None = None):
        self._paths = [str(Path(p).resolve()) for p in paths]
        self._on_change = on_change
        self._watch_filter = watch_filter or _default_filter
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        """Start the watcher thread; ``RuntimeError`` if the paths cannot be
        watched.  No-op if already running."""
        if self._thread is not None and self._thread.is_alive():
            return

        try:
            import watchfiles  # noqa: PLC0415
        except ImportError as exc:
            raise RuntimeError(
                "auto-reload requires 'watchfiles'. "
                "Install with: pip install -e '.[reload]'"
            ) from exc

        ready = threading.Event()
        failure: Exception | None = None

        def _loop() -> None:
            nonlocal failure
            try:
                # ``stop_event`` is the cooperative shutdown signal.
                # ``watch_filter`` selects which files we care about
                # (drops .pyc churn, dotfiles, editor swap files).
                for changes in watchfiles.watch(
                    *self._paths,
                    watch_filter=self._watch_filter,
                    stop_event=self._stop_event,
                    yield_on_timeout=True, rust_timeout=200,
                ):
                    if self._stop_event.is_set():
                        return
                    # Even an empty first batch confirms the baseline is installed.
                    ready.set()
                    if not changes:
                        continue
                    # Log detection before invoking reload so an ignored callback is diagnosable.
                    logger.info('auto-reload: change detected in %s',
                                _describe_changes(changes))
                    try:
                        self._on_change()
                    except Exception:
                        logger.exception('reload on_change callback failed')
            except Exception as exc:
                if ready.is_set():
                    # The workers go on.  Printed: no handler shows the
                    # master's records unless the application installs one.
                    logger.exception('file watcher crashed; auto-reload disabled')
                    print(f'blackbull: auto-reload has stopped until the next start: {exc}',
                          file=sys.stderr, flush=True)
                else:
                    failure = exc
            finally:
                ready.set()

        self._thread = threading.Thread(
            target=_loop, name='bb-reload-watcher', daemon=True,
        )
        self._thread.start()
        if not ready.wait(timeout=30):
            raise TimeoutError('file watcher did not start before the deadline')
        if failure is not None:
            raise RuntimeError(f'auto-reload cannot watch {", ".join(self._paths)}: {failure}'
                               ) from failure
        if not self._thread.is_alive():
            return
        logger.info('auto-reload: watching %s for *.py changes',
                    ', '.join(self._paths))

    def stop(self, timeout: float = 2.0) -> None:
        self._stop_event.set()
        if self._thread is not None:
            self._thread.join(timeout=max(0.0, timeout))
            if self._thread.is_alive():
                raise TimeoutError('file watcher did not stop before the deadline')
            self._thread = None
