"""Console entry point for module:attribute ASGI applications.

CLI arguments use serve() configuration precedence; see docs/guide/configuration.md.
"""
from __future__ import annotations

import argparse
import dataclasses
import importlib
import os
import sys
import tomllib
from typing import Any

from .app import serve as _serve
# Help shows field defaults, not live environment values.
from .env import Environment, Settings


# ---------------------------------------------------------------------------
# TOML config loading
# ---------------------------------------------------------------------------

# Values in the TOML file set the corresponding env var only when the var
# is not already present in os.environ (env vars always win over config).
_TOML_TO_ENV: dict[tuple[str, str], str] = {
    f.metadata['config']: f.metadata['env']
    for f in dataclasses.fields(Settings) if f.metadata['config']}


def _load_config(path: str) -> dict[str, str]:
    """Parse a TOML config file and return a ``{BB_VAR: str_value}`` dict.

    Only recognised ``(section, key)`` pairs are returned.  Any other is
    ignored with a warning on stderr, so future TOML keys don't break old
    binaries.  Values are converted to their string representation because
    ``os.environ`` only accepts strings; [`blackbull.env`][blackbull.env]
    parses them back.

    *path* errors (missing file, permission denied, invalid TOML) raise
    [`SystemExit`][] via the caller.

    The special ``[tls] cert`` and ``[tls] key`` keys are returned under the
    synthetic names ``_certfile`` and ``_keyfile`` (leading underscore marks
    them as certificate fallbacks, not env-var overrides); ``_tls_pair`` ranks
    them below ``BLACKBULL_CERT`` / ``BLACKBULL_KEY``.
    """
    try:
        with open(path, 'rb') as fh:
            data = tomllib.load(fh)
    except FileNotFoundError:
        raise FileNotFoundError(f"config file not found: {path!r}")
    except tomllib.TOMLDecodeError as exc:
        raise ValueError(f"config file {path!r} — TOML parse error: {exc}") from exc

    result: dict[str, str] = {}

    def unknown(name: str) -> None:
        print(f'blackbull: {path}: {name} is not a known setting; ignored', file=sys.stderr)

    sections = {'tls', *(section for section, _key in _TOML_TO_ENV)}
    for section, table in data.items():
        if not isinstance(table, dict):
            unknown(section)
            continue
        if section not in sections:
            unknown(f'[{section}]')
            continue

        if section == 'tls':
            for key, value in table.items():
                if key in ('cert', 'key'):
                    result[f'_{key}file'] = str(value)
                else:
                    unknown(f'[tls] {key}')
            continue

        for key, value in table.items():
            env_var = _TOML_TO_ENV.get((section, key))
            if env_var is None:
                unknown(f'[{section}] {key}')
                continue
            if isinstance(value, bool):
                result[env_var] = '1' if value else '0'
            else:
                result[env_var] = str(value)

    return result


#: Parser result for ``--bind``: a tagged tuple where the first element
#: identifies the address kind and the rest is kind-specific.
#:
#:   ``('tcp', host, port)``    — ``--bind 0.0.0.0:8443``
#:   ``('unix', path)``         — ``--bind unix:/run/blackbull.sock``
#:   ``('fd', N)``              — ``--bind fd://3`` (systemd socket activation)
_DEFAULT_BIND = '127.0.0.1:8000'


_WILDCARD_HOSTS = ('', '0.0.0.0', '::')


def _tcp_listeners(host: str, port: int, tls):
    """The listeners that bind only *host*, or None for every interface.

    The server applies its certificate only to the listeners it builds, so a
    listener stated here carries *tls* itself.
    """
    if host in _WILDCARD_HOSTS:
        return None
    from .server.listener import Listener, Tcp  # noqa: PLC0415
    return [Listener(Tcp(port, host=host), tls=tls)]


def _tls_pair(args, file_pair: dict, config):
    """Resolve ``args.certfile``/``args.keyfile`` and return their HTTP context, or None.

    Each falls back to ``BLACKBULL_CERT``/``BLACKBULL_KEY``, then ``.env``, then
    *file_pair* (the ``--config`` ``[tls]`` table), then *config* (the app's
    AppConfig). Half a pair, or one that does not load, raises ValueError.
    """
    from .config import _from_environment, _load_dotenv_values, log_config_sources  # noqa: PLC0415
    from .server.server import _http_tls_context  # noqa: PLC0415
    dotenv = _load_dotenv_values()
    resolved, sources = {}, {}
    for name in ('certfile', 'keyfile'):
        flag = getattr(args, name)
        if flag is not None:  # even --certfile '', which opts out of the other sources
            resolved[name], sources[name] = flag, 'argument'
            continue
        candidates = (
            _from_environment(name, dotenv) or (None, None),
            (file_pair.get(name), '--config [tls]'),
            (getattr(config, name, None), 'AppConfig'),
        )
        # Below the flag, an empty value is unset.
        resolved[name], sources[name] = next(
            ((value, source) for value, source in candidates if value), (None, 'default'))
    log_config_sources(resolved, sources)
    args.certfile, args.keyfile = resolved['certfile'], resolved['keyfile']
    if bool(args.certfile) != bool(args.keyfile):
        have, missing = ('certfile', 'keyfile') if args.certfile else ('keyfile', 'certfile')
        where = f'--{have}' if sources[have] == 'argument' else sources[have]
        raise ValueError(f'the {have} from {where} has no {missing}; give both or neither')
    if not args.certfile:
        return None
    try:
        return _http_tls_context(args.certfile, args.keyfile)
    except OSError as exc:  # ssl.SSLError included
        raise ValueError(f'cannot load {args.certfile} and {args.keyfile}: {exc}') from None


def _warn_run_only(args) -> None:
    """Name on stderr each variable only ``run()`` reads that no flag here replaces."""
    from .config import _ENV_VARS, _load_dotenv_values  # noqa: PLC0415
    dotenv = _load_dotenv_values()
    replaced_by = {'reload': '--reload'} if not getattr(args, 'reload', True) else {}
    if args.bind == _DEFAULT_BIND:
        replaced_by |= {'port': '--bind', 'unix_path': '--bind'}
    for name, flag in replaced_by.items():
        setting = _ENV_VARS[name].metadata
        raw = os.environ.get(setting['env']) or dotenv.get(setting['env'])
        if raw and (name != 'reload' or setting['parse'](raw)):
            print(f"blackbull: {setting['env']} applies to app.run() only; ignored, use {flag}",
                  file=sys.stderr)


def _split_bind(spec: str):
    """Parse a ``--bind`` value into a tagged address tuple.

    Recognised schemes:

    * ``host:port`` (and the IPv6 bracketed form ``[::]:port``) →
      ``('tcp', host, port)``.
    * ``unix:/absolute/path`` (or ``unix:relative/path``) →
      ``('unix', path)``.  AF_UNIX path length is OS-bound
      (Linux ≤ 108 bytes); we don't enforce that here so a useful
      bind() error reaches the user.
    * ``fd://N`` → ``('fd', N)``.  Adopts the inherited listening
      socket on file descriptor *N* (systemd-style activation; see
      [`blackbull.protocol.rsock.adopt_listening_fd`][blackbull.protocol.rsock.adopt_listening_fd]).

    Raises ``ValueError`` with a focused message on syntactic
    problems.
    """
    if spec.startswith('fd://'):
        n = spec[len('fd://'):]
        if not n:
            raise ValueError(f"--bind {spec!r} — fd:// requires an fd number")
        try:
            fd = int(n)
        except ValueError:
            raise ValueError(
                f"--bind {spec!r} — fd {n!r} is not an integer"
            ) from None
        if fd < 0:
            raise ValueError(f"--bind {spec!r} — fd {fd} cannot be negative")
        return ('fd', fd)

    if spec.startswith('unix:'):
        path = spec[len('unix:'):]
        if not path:
            raise ValueError(f"--bind {spec!r} — unix: requires a path")
        return ('unix', path)

    if spec.startswith('['):
        # IPv6 literal: [::]:port
        end = spec.find(']')
        if end == -1 or not spec[end + 1:].startswith(':'):
            raise ValueError(f"--bind {spec!r} — bracketed IPv6 must be [host]:port")
        host = spec[1:end]
        port_s = spec[end + 2:]
    else:
        if ':' not in spec:
            raise ValueError(f"--bind {spec!r} — expected host:port")
        host, _, port_s = spec.rpartition(':')
    try:
        port = int(port_s)
    except ValueError:
        raise ValueError(f"--bind {spec!r} — port {port_s!r} is not an integer") from None
    if not 0 <= port <= 65535:
        raise ValueError(f"--bind {spec!r} — port {port} out of range")
    return ('tcp', host, port)


def _import_app(spec: str) -> Any:
    """Resolve module:attribute without wrapping; main reports import or attribute failures.
    """
    if ':' not in spec:
        raise ValueError(
            f"{spec!r} is not a valid app path — expected 'module:attribute' "
            "(e.g. 'myapp:app' or 'bench.apps.asgi_app:app')"
        )
    module_path, _, attr = spec.partition(':')
    if not module_path or not attr:
        raise ValueError(
            f"{spec!r} is not a valid app path — both module and attribute "
            "must be non-empty"
        )

    # Match uvicorn / hypercorn / granian: a CLI invocation expects to
    # import from the working directory.  Prepend '' (== cwd at lookup
    # time) so ``blackbull myapp:app`` works without PYTHONPATH gymnastics.
    if '' not in sys.path:
        sys.path.insert(0, '')

    try:
        module = importlib.import_module(module_path)
    except ImportError as exc:
        raise ImportError(
            f"could not import module {module_path!r}: {exc}"
        ) from exc
    if not hasattr(module, attr):
        raise AttributeError(
            f"module {module_path!r} has no attribute {attr!r}"
        )
    return getattr(module, attr)


def _build_parser() -> argparse.ArgumentParser:
    from . import __version__
    p = argparse.ArgumentParser(
        prog='blackbull',
        description='Run an ASGI 3.0 application with the BlackBull server.',
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    p.add_argument(
        '--version', action='version',
        version=f'blackbull {__version__}',
    )
    p.add_argument(
        'app',
        help="Application import path as 'module:attribute' (e.g. 'myapp:app').",
    )
    p.add_argument(
        '--config', default=None, metavar='PATH',
        help='TOML configuration file.  Keys mirror BB_* env vars; env vars '
             'take precedence over the file.  See docs for the full schema.',
    )
    p.add_argument(
        '--bind', default=_DEFAULT_BIND, metavar='SPEC',
        help='Address to bind.  Either host:port (TCP; an empty, 0.0.0.0 or '
             ':: host binds every interface) or unix:/abs/path (AF_UNIX). '
             'fd://N adopts an already-bound fd (systemd socket activation).',
    )
    p.add_argument(
        '--certfile', default=None, metavar='PATH',
        help='TLS certificate file.  Required for HTTPS / HTTP/2.  Defaults to '
             'BLACKBULL_CERT, .env, [tls] cert in --config, then the app\'s AppConfig.',
    )
    p.add_argument(
        '--keyfile', default=None, metavar='PATH',
        help='TLS private key file.  Required for HTTPS / HTTP/2.  Defaults to '
             'BLACKBULL_KEY, .env, [tls] key in --config, then the app\'s AppConfig.',
    )
    p.add_argument(
        '--workers', type=int, default=None, metavar='N',
        help='Number of worker processes.  0 = os.cpu_count().  '
             f'Defaults to BB_WORKERS (={Settings.workers}).',
    )
    p.add_argument(
        '--max-connections', type=int, default=None, metavar='N',
        help='Per-worker connection cap.  0 = unlimited.  Defaults to '
             'BB_MAX_CONNECTIONS (=auto: derived from RLIMIT_NOFILE).',
    )
    p.add_argument(
        '--stream-queue-depth', type=int, default=None, metavar='N',
        help='asyncio.Queue depth for HTTP/2 per-stream events.  '
             'Defaults to BB_STREAM_QUEUE_DEPTH '
             f'(={Settings.stream_queue_depth}).',
    )
    p.add_argument(
        '--ws-queue-depth', type=int, default=None, metavar='N',
        help='WebSocket inbound read-ahead depth.  0 (the default) reads '
             'inline in the handler task; >0 runs a background reader with a '
             'queue of that depth.  Defaults to BB_WS_QUEUE_DEPTH '
             f'(={Settings.ws_queue_depth}).',
    )
    p.add_argument(
        '--reload', action='store_true',
        help='Enable auto-reload (watchfiles).  Requires the [reload] extra. '
             "Master watches *.py files under --reload-path and re-execs "
             'itself with listening sockets preserved.',
    )
    p.add_argument(
        '--reload-path', dest='reload_paths', action='append', default=None,
        metavar='PATH',
        help='Directory or file to watch.  May be passed multiple times.  '
             'Default: the current working directory.',
    )
    return p


# ---------------------------------------------------------------------------
# ``blackbull serve`` — zero-code static file server
# ---------------------------------------------------------------------------

def _build_serve_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog='blackbull serve',
        description='Serve a directory of static files over HTTP/1.1 — and '
                    'HTTP/2 when TLS is supplied — with ETag / conditional '
                    'requests out of the box.  No application code required; '
                    'a drop-in upgrade over "python -m http.server".',
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    p.add_argument(
        'directory', nargs='?', default='.', metavar='DIR',
        help='Directory to serve.  Defaults to the current directory.',
    )
    p.add_argument(
        '--bind', default=_DEFAULT_BIND, metavar='SPEC',
        help='Address to bind: host:port (TCP) or unix:/abs/path (AF_UNIX).',
    )
    p.add_argument(
        '--certfile', default=None, metavar='PATH',
        help='TLS certificate file.  Supplying --certfile and --keyfile '
             'enables HTTPS and HTTP/2 (via ALPN).  Defaults to BLACKBULL_CERT, then .env.',
    )
    p.add_argument(
        '--keyfile', default=None, metavar='PATH',
        help='TLS private key file.  Required alongside --certfile.  Defaults to '
             'BLACKBULL_KEY, then .env.',
    )
    p.add_argument(
        '--index', default='index.html', metavar='NAME',
        help="Filename served for directory requests.  Pass '' to disable.",
    )
    p.add_argument(
        '--no-etag', dest='etag', action='store_false',
        help='Disable ETag / If-None-Match (304) conditional responses.',
    )
    p.add_argument(
        '--cache', action='store_true',
        help='Hold file bodies in an in-memory LRU (faster, but does not '
             'pick up on-disk edits until the per-entry stat TTL expires).',
    )
    p.add_argument(
        '--workers', type=int, default=None, metavar='N',
        help='Number of worker processes.  0 = os.cpu_count().',
    )
    return p


def _build_static_app(directory: str, *, etag: bool, cache: bool,
                      index: str | None):
    """Build a [`blackbull.BlackBull`][blackbull.BlackBull] app that serves *directory*.

    Raises [`FileNotFoundError`][] / [`NotADirectoryError`][] when
    *directory* is not a usable directory so the caller can report a
    focused error rather than starting a server that 404s everything.
    """
    if not os.path.isdir(directory):
        if os.path.exists(directory):
            raise NotADirectoryError(f'not a directory: {directory!r}')
        raise FileNotFoundError(f'directory not found: {directory!r}')

    from . import BlackBull  # noqa: PLC0415

    app = BlackBull()
    # StaticFiles emits ETag / Last-Modified and honours If-None-Match /
    # If-Modified-Since natively; ``--no-etag``
    # (``etag=False``) turns that off.
    app.static('/', directory, cache=cache, index=index or None,
               conditional=etag)
    return app


def _serve_static(argv: list[str]) -> int:
    parser = _build_serve_parser()
    args = parser.parse_args(argv)
    _warn_run_only(args)

    try:
        addr = _split_bind(args.bind)
        tls = _tls_pair(args, {}, None)
    except ValueError as exc:
        print(f'blackbull: {exc}', file=sys.stderr)
        return 1

    port = 0
    host = ''
    unix_path: str | None = None
    listeners = None
    if addr[0] == 'tcp':
        _, host, port = addr
        listeners = _tcp_listeners(host, port, tls)
    elif addr[0] == 'unix':
        _, unix_path = addr
    else:  # fd:// makes no sense for the zero-code static server
        print('blackbull: serve does not support fd:// binds; use host:port '
              'or unix:/path.', file=sys.stderr)
        return 1

    # A development server: an unset environment would make StaticFiles refuse.
    env = next(f for f in dataclasses.fields(Settings) if f.name == 'env')
    os.environ.setdefault(env.metadata['env'], Environment.DEVELOPMENT)
    try:
        app = _build_static_app(
            args.directory, etag=args.etag, cache=args.cache, index=args.index)
    except (FileNotFoundError, NotADirectoryError) as exc:
        print(f'blackbull: {exc}', file=sys.stderr)
        return 1

    scheme = 'https' if args.certfile else 'http'
    shown = host if host not in _WILDCARD_HOSTS else '0.0.0.0'
    shown = f'[{shown}]' if ':' in shown else shown
    where = unix_path if unix_path else f'{scheme}://{shown}:{port}'
    print(f'blackbull: serving {os.path.abspath(args.directory)} on {where}',
          file=sys.stderr)

    try:
        _serve(
            app,
            certfile=args.certfile,
            keyfile=args.keyfile,
            port=0 if listeners else port,
            unix_path=unix_path,
            listeners=listeners,
            workers=args.workers,
        )
    except RuntimeError as exc:
        print(f'blackbull: {exc}', file=sys.stderr)
        return 1
    return 0


def main(argv: list[str] | None = None) -> int:
    """Entry point invoked by the ``blackbull`` console script.

    Two forms are dispatched here:

    * ``blackbull serve [DIR] …`` — the zero-code static file server
      (see ``_serve_static``);
    * ``blackbull module:attr …`` — run a BlackBull app, or any other
      ASGI 3.0 application through [`ASGIApp`][blackbull.ASGIApp].

    Returns a process exit code.  argparse handles ``--help`` and
    invalid-flag exits itself (status 2); application-level errors
    (bad import path, bind syntax) print to stderr and exit 1.
    """
    if argv is None:
        argv = sys.argv[1:]
    if argv and argv[0] == 'serve':
        return _serve_static(argv[1:])

    parser = _build_parser()
    args = parser.parse_args(argv)
    _warn_run_only(args)

    file_pair: dict[str, str] = {}
    if args.config is not None:
        try:
            cfg = _load_config(args.config)
        except (FileNotFoundError, ValueError) as exc:
            print(f'blackbull: {exc}', file=sys.stderr)
            return 1
        # Set BB_* env vars as defaults (existing env vars take precedence).
        for var, val in cfg.items():
            if not var.startswith('_'):
                os.environ.setdefault(var, val)
        file_pair = {name: cfg[f'_{name}'] for name in ('certfile', 'keyfile')
                     if f'_{name}' in cfg}

    try:
        addr = _split_bind(args.bind)
    except ValueError as exc:
        print(f'blackbull: {exc}', file=sys.stderr)
        return 1

    port = 0
    unix_path: str | None = None
    inherited_fd: int | None = None
    if addr[0] == 'tcp':
        port = addr[2]
    elif addr[0] == 'unix':
        _, unix_path = addr
    elif addr[0] == 'fd':
        _, inherited_fd = addr

    try:
        app = _import_app(args.app)
    except (ImportError, AttributeError, ValueError) as exc:
        print(f'blackbull: {exc}', file=sys.stderr)
        return 1
    from . import ASGIApp, BlackBull  # noqa: PLC0415
    try:
        tls = _tls_pair(args, file_pair, app._config if isinstance(app, BlackBull) else None)
    except ValueError as exc:
        print(f'blackbull: {exc}', file=sys.stderr)
        return 1
    listeners = _tcp_listeners(addr[1], addr[2], tls) if addr[0] == 'tcp' else None
    if not isinstance(app, (BlackBull, ASGIApp)):
        app = ASGIApp(app)

    try:
        _serve(
            app,
            certfile=args.certfile,
            keyfile=args.keyfile,
            port=0 if listeners else port,
            unix_path=unix_path,
            inherited_fd=inherited_fd,
            listeners=listeners,
            workers=args.workers,
            max_connections=args.max_connections,
            stream_queue_depth=args.stream_queue_depth,
            ws_queue_depth=args.ws_queue_depth,
            reload=args.reload,
            reload_paths=args.reload_paths,
        )
    except RuntimeError as exc:
        # adopt_listening_fd / create_unix_socket raise RuntimeError on
        # well-defined failure modes (bad LISTEN_PID, fd out of window,
        # path collision), and so does a shutdown the application reported
        # as failed.  These belong in stderr, not a traceback.
        print(f'blackbull: {exc}', file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':  # pragma: no cover
    raise SystemExit(main())
