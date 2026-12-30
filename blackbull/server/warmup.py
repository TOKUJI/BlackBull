"""Best-effort warm-up before binding and fork.

Never leave a live socket, task or temporary event loop for workers to inherit.
Failures log and fall back to cold startup; the wall-clock budget must bound boot.
"""
import asyncio
import gc
import logging
import ssl
import time
from ..env import get_settings

logger = logging.getLogger(__name__)

#: For the clean-up of what is cancelled at the end of the budget or the loop.
_GRACE_S = 0.5


def _name(fn) -> str:
    return getattr(fn, '__name__', repr(fn))


def run_warmup(app, ssl_contexts=()) -> None:
    """Warm up before the fork, in a temporary event loop of which nothing is
    left; a single worker warms up on its serving loop instead.
    """
    hooks, contexts = _work(app, ssl_contexts)
    if not (hooks or contexts):
        return
    loop = asyncio.new_event_loop()
    try:
        asyncio.set_event_loop(loop)
        try:
            loop.run_until_complete(warmup_inline(app, ssl_contexts))
        finally:
            tasks = asyncio.all_tasks(loop)
            if tasks:
                loop.run_until_complete(_end(tasks))
            dispatcher = getattr(app, '_dispatcher', None)
            if dispatcher is not None:
                dispatcher.forget_pending()     # a task that ignored its cancellation
    finally:
        try:
            loop.close()
        finally:
            asyncio.set_event_loop(None)


async def warmup_inline(app, ssl_contexts=()) -> None:
    """Run the hooks, then TLS handshakes with each of *ssl_contexts*, on the
    running loop within ``BB_WARMUP_BUDGET_S``; no failure prevents the start.
    """
    hooks, contexts = _work(app, ssl_contexts)
    budget = get_settings().warmup_budget_s
    if budget <= 0 or not (hooks or contexts):
        return
    t0 = time.monotonic()
    warming = asyncio.ensure_future(_warm(app, hooks, contexts))
    try:
        # Not wait_for, which would wait for a cancelled hook to end as well.
        done, _ = await asyncio.wait({warming}, timeout=budget)
    except asyncio.CancelledError:
        warming.cancel()
        raise
    if not done:
        logger.warning('warm-up hit the %.0fs budget; proceeding to bind', budget)
        await _end({warming})
    _freeze()
    logger.info('warm-up complete (%d hook(s), %.2fs)',
                len(hooks), time.monotonic() - t0)


def _work(app, ssl_contexts):
    """The hooks of *app*, and the contexts a client without a certificate can use."""
    return (getattr(app, '_warmup_hooks', None) or (),
            [context for context in dict.fromkeys(ssl_contexts)
             if context is not None and context.verify_mode != ssl.CERT_REQUIRED])


async def _end(tasks) -> None:
    """Cancel *tasks* and give them a moment to clean up."""
    for task in tasks:
        task.cancel()
    done, _ = await asyncio.wait(tasks, timeout=_GRACE_S)
    for task in done:
        if not task.cancelled():
            task.exception()        # retrieved, or asyncio reports it


async def _warm(app, hooks, contexts) -> None:
    for hook in hooks:
        try:
            await hook(app)
        except Exception:
            logger.warning('warm-up hook %s failed (skipping)', _name(hook),
                           exc_info=True)
    for context in contexts:
        try:
            await warm_tls(context, n=get_settings().warmup_tls_n)
        except Exception:  # pragma: no cover - defensive
            logger.warning('TLS warm-up failed (skipping)', exc_info=True)


def _freeze() -> None:
    gc.collect()
    try:
        gc.freeze()
    except Exception:  # pragma: no cover - platform without gc.freeze
        pass


async def warm_tls(ssl_context, *, n: int | None = None) -> int:
    """Return completed TLS handshakes from up to n in-memory BIO attempts.

    Return zero when disabled or no TLS context is supplied.
    """
    if n is None:
        n = get_settings().warmup_tls_n
    if ssl_context is None or n <= 0:
        return 0
    client_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    client_ctx.check_hostname = False
    client_ctx.verify_mode = ssl.CERT_NONE
    try:
        # Match the server's advertised ALPN so negotiation is exercised too.
        client_ctx.set_alpn_protocols(['h2', 'http/1.1'])
    except NotImplementedError:  # pragma: no cover - OpenSSL without ALPN
        pass
    completed = n
    for _ in range(n):
        if not _handshake_once(ssl_context, client_ctx):
            completed -= 1
        # Let the wall-clock budget end a long run of handshakes.
        await asyncio.sleep(0)
    return completed


def _handshake_once(server_ctx, client_ctx) -> bool:
    """Complete one client<->server TLS handshake entirely in memory."""
    c2s = ssl.MemoryBIO()  # client -> server bytes
    s2c = ssl.MemoryBIO()  # server -> client bytes
    # wrap_bio(incoming, outgoing): client reads from s2c, writes to c2s; the
    # server mirrors it.  Sharing the two BIOs needs no manual pumping.
    client = client_ctx.wrap_bio(s2c, c2s, server_side=False,
                                 server_hostname='localhost')
    server = server_ctx.wrap_bio(c2s, s2c, server_side=True)
    for _ in range(24):  # bounded rounds; a healthy handshake needs a handful
        c_done = s_done = False
        try:
            client.do_handshake()
            c_done = True
        except ssl.SSLWantReadError:
            # Client needs more bytes from the server; server.do_handshake()
            # below (and the next round) writes them into the shared MemoryBIO.
            pass
        try:
            server.do_handshake()
            s_done = True
        except ssl.SSLWantReadError:
            # Server needs more bytes from the client; produced above / next round.
            pass
        if c_done and s_done:
            return True
    return False
