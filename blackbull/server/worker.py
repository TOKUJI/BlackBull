"""Forked worker entry point.

Create a fresh event loop, run lifespan per worker and leave SIGINT handling
to the master. Workers handle its SIGTERM.
"""
import asyncio
import logging
import os
import signal
import sys

from .affinity import apply_worker_affinity, make_offload_executor
from .listener import HTTP
from .recipient import _WS_READ_INLINE

logger = logging.getLogger(__name__)


def run_worker(app, bound_listeners, ssl_context, worker_id: int,
               max_connections: int,
               stream_queue_depth: int = 64,
               ws_queue_depth: int = _WS_READ_INLINE,
               disowned=(), reload_stage=None, served=None, owns_stdin=False) -> None:
    """Entry point executed in each worker process.

    Parameters
    ----------
    app:
        The ASGI application callable (a BlackBull instance or any ASGI app).
    bound_listeners:
        ``[(Listener, [socket, ...]), ...]`` inherited from the master via
        fork — every listener this worker owns, which the master decided from
        each listener's own ``workers`` field.
    ssl_context:
        TLS context for accepted connections, or None for cleartext.
    disowned:
        Listening sockets this worker inherited through fork but does not
        serve — another worker's, or a single-owner listener it does not own.
        Closed on entry, in this process only: the master and the owning
        worker keep their own descriptors.
    worker_id:
        Zero-based index used only for logging.
    max_connections:
        Per-worker connection limit; passed to ASGIServer.
    served:
        Shared bytes; this worker sets its own once it accepts connections.
    owns_stdin:
        Read the program's standard input, which ``multiprocessing`` has
        replaced with an empty one, as ``breakpoint()`` and ``input()`` do.
    """
    # Let go of what this worker does not serve, before anything can use it.
    # A stateful protocol's second exchange has to reach the process that
    # holds the first one's state, and the only sound way to guarantee that
    # is for no other process to be able to accept it at all.
    for sock in disowned:
        try:
            sock.close()
        except OSError:  # pragma: no cover - already closed
            pass

    if owns_stdin:
        try:
            sys.stdin = open(0, closefd=False)
        except OSError:     # the program was started without one
            pass

    # Workers should not respond to Ctrl+C directly — the master handles the
    # signal and sends SIGTERM to every worker for a coordinated shutdown.
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    # Restore SIG_DFL before the loop installs its shutdown handler.
    signal.signal(signal.SIGTERM, signal.SIG_DFL)

    from ..env import apply_event_loop_policy, get_settings as _get_settings  # noqa: PLC0415
    from ..logger import setup_serving_logging, teardown_async_logging  # noqa: PLC0415
    from .server import (ASGIServer,  # noqa: PLC0415 — deferred to avoid import cycles
                         _SigtermCapture)

    cfg = _get_settings()
    apply_event_loop_policy(cfg)
    setup_serving_logging(cfg)

    # Pin this worker's event loop to one core so its hot state (header line
    # table, HPACK tables) stays cache-resident.  Deliberately after the
    # async-logging setup above: the log-drain thread is created there and
    # would otherwise inherit the pin.
    offload_mask = apply_worker_affinity(worker_id, cfg.cpu_pinning)

    server = ASGIServer(app, ssl_context=ssl_context, max_connections=max_connections,
                        stream_queue_depth=stream_queue_depth,
                        ws_queue_depth=ws_queue_depth)
    if reload_stage is not None:
        readiness, channel = reload_stage
        if channel is not None:
            channel.close()
        if readiness is not None:
            server._reload_stage = readiness, worker_id
    if served is not None:
        def tell() -> None:
            served[worker_id] = 1

        server._on_serving = tell
    # Inject the inherited listeners so ASGIServer.run() skips its own bind
    # step.  Whether this worker owns a broker is already decided — it is in
    # the list or it is not.
    server.bound_listeners = list(bound_listeners)
    server._publish_socket_view()
    server.protocol_ports = {
        listener.speaks: socks[0].getsockname()[1]
        for listener, socks in bound_listeners
        if listener.speaks != HTTP and socks
    }
    if server.protocol_ports:
        logger.info('Worker %d owns %d single-owner listener(s)',
                    worker_id, len(server.protocol_ports))

    async def _serve() -> None:
        # Threads inherit the loop thread's affinity mask, so a pinned worker
        # would run every offloaded compression and file read on the one core
        # the loop is already saturating.  Hand the pool the mask the operator
        # gave us instead — offloading exists to get off this core.
        loop = asyncio.get_running_loop()
        if offload_mask is not None:
            loop.set_default_executor(make_offload_executor(offload_mask))

        with _SigtermCapture(server, cfg.worker_drain_timeout) as sigterm:
            if not sigterm.installed:
                logger.debug('Worker %d: SIGTERM not capturable here', worker_id)
            await server.run()

    logger.info('Worker %d starting (PID %d)', worker_id, os.getpid())
    try:
        asyncio.run(_serve())
    except KeyboardInterrupt:
        pass  # SIGINT is ignored, but guard against any race
    finally:
        logger.info('Worker %d exiting (PID %d)', worker_id, os.getpid())
        teardown_async_logging()
