"""Unit tests for ``blackbull/cli.py``.

End-to-end (``blackbull module:app`` actually serves traffic) lives in
``tests/integration/test_cli.py``; this file covers the pure-function
bits — bind parsing, import resolution, and the argparse surface.
"""
from __future__ import annotations

import logging
import ssl
import sys
from pathlib import Path

import pytest

from blackbull.cli import _build_parser, _import_app, _split_bind, _load_config

_CERTS = Path(__file__).resolve().parents[1]


# ---------------------------------------------------------------------------
# --bind parser
# ---------------------------------------------------------------------------

@pytest.mark.parametrize('spec,expect', [
    ('0.0.0.0:8443',    ('tcp', '0.0.0.0',   8443)),
    ('127.0.0.1:8080',  ('tcp', '127.0.0.1', 8080)),
    (':8443',           ('tcp', '',          8443)),
    ('localhost:80',    ('tcp', 'localhost', 80)),
    ('[::]:8443',       ('tcp', '::',        8443)),
    ('[::1]:9000',      ('tcp', '::1',       9000)),
    ('unix:/run/blackbull.sock', ('unix', '/run/blackbull.sock')),
    ('unix:relative.sock',       ('unix', 'relative.sock')),
    ('fd://3',   ('fd', 3)),
    ('fd://0',   ('fd', 0)),
    ('fd://100', ('fd', 100)),
])
def test_split_bind_valid(spec, expect):
    assert _split_bind(spec) == expect


def test_split_bind_unix_empty_path_raises():
    with pytest.raises(ValueError, match='unix:'):
        _split_bind('unix:')


@pytest.mark.parametrize('spec', [
    'fd://',          # missing fd number
    'fd://abc',       # non-integer fd
    'fd://-1',        # negative fd
    '0.0.0.0',        # no port
    '8443',           # no colon
    '0.0.0.0:abc',    # non-numeric port
    '0.0.0.0:70000',  # port out of range
    '0.0.0.0:-1',     # negative port
    '[::1',           # unterminated bracket
    '[::1]8443',      # missing ':' after ']'
])
def test_split_bind_invalid(spec):
    with pytest.raises(ValueError):
        _split_bind(spec)


# ---------------------------------------------------------------------------
# module:attr resolver
# ---------------------------------------------------------------------------

def test_import_app_resolves_attribute(tmp_path, monkeypatch):
    """A fresh on-disk module is importable by name and the attribute returned."""
    pkg = tmp_path / 'sample_cli_app.py'
    pkg.write_text('app = "i-am-the-app"\n')
    monkeypatch.syspath_prepend(str(tmp_path))
    assert _import_app('sample_cli_app:app') == 'i-am-the-app'


@pytest.mark.parametrize('spec,exc,match', [
    pytest.param('not_a_path', ValueError, 'module:attribute',
                 id='missing-colon'),
    pytest.param('definitely_not_a_real_module_xyz:app', ImportError,
                 'could not import', id='unknown-module'),
])
def test_import_app_rejects_missing_colon(spec, exc, match):
    with pytest.raises(exc, match=match):
        _import_app(spec)


@pytest.mark.parametrize('spec', [':app', 'mod:', ':'])
def test_import_app_rejects_empty_sides(spec):
    with pytest.raises(ValueError, match='non-empty'):
        _import_app(spec)


def test_import_app_missing_attribute(tmp_path, monkeypatch):
    pkg = tmp_path / 'sample_cli_app2.py'
    pkg.write_text('not_app = 1\n')
    monkeypatch.syspath_prepend(str(tmp_path))
    with pytest.raises(AttributeError, match="has no attribute"):
        _import_app('sample_cli_app2:app')


# ---------------------------------------------------------------------------
# argparse surface
# ---------------------------------------------------------------------------

def test_parser_requires_app():
    parser = _build_parser()
    with pytest.raises(SystemExit):
        parser.parse_args([])  # missing positional


def test_parser_defaults():
    parser = _build_parser()
    args = parser.parse_args(['myapp:app'])
    assert args.app == 'myapp:app'
    assert args.bind == '127.0.0.1:8000'
    assert args.workers is None
    assert args.max_connections is None
    assert args.reload is False
    assert args.reload_paths is None


def test_parser_version_flag(capsys):
    """`blackbull --version` prints the package version and exits 0."""
    from blackbull import __version__
    parser = _build_parser()
    with pytest.raises(SystemExit) as exc:
        parser.parse_args(['--version'])
    assert exc.value.code == 0
    out = capsys.readouterr().out
    assert __version__ in out
    assert out.startswith('blackbull ')


def test_parser_full_flags():
    parser = _build_parser()
    args = parser.parse_args([
        'pkg.mod:app',
        '--bind', '0.0.0.0:8443',
        '--certfile', 'c.pem', '--keyfile', 'k.pem',
        '--workers', '4',
        '--max-connections', '500',
        '--stream-queue-depth', '128',
        '--ws-queue-depth', '512',
        '--reload',
        '--reload-path', '/etc/app',
        '--reload-path', '/srv/templates',
    ])
    assert args.app == 'pkg.mod:app'
    assert args.bind == '0.0.0.0:8443'
    assert args.certfile == 'c.pem'
    assert args.keyfile == 'k.pem'
    assert args.workers == 4
    assert args.max_connections == 500
    assert args.stream_queue_depth == 128
    assert args.ws_queue_depth == 512
    assert args.reload is True
    assert args.reload_paths == ['/etc/app', '/srv/templates']


# ---------------------------------------------------------------------------
# main() — exit-code paths (without actually starting a server)
# ---------------------------------------------------------------------------

def test_main_bad_bind_returns_1(capsys):
    from blackbull.cli import main
    rc = main(['myapp:app', '--bind', '0.0.0.0'])  # missing port
    assert rc == 1
    err = capsys.readouterr().err
    assert 'blackbull:' in err and 'expected host:port' in err


@pytest.mark.parametrize('argv,err_frag', [
    pytest.param(['not_a_real_module_zzz:app', '--bind', '127.0.0.1:1'],
                 'could not import', id='bad-app'),
    pytest.param(['myapp:app', '--config', '/no/such/file.toml'],
                 'blackbull:', id='bad-config-path'),
])
def test_main_bad_app_returns_1(capsys, argv, err_frag):
    from blackbull.cli import main
    rc = main(argv)
    assert rc == 1
    err = capsys.readouterr().err
    assert err_frag in err


def _run_cli(monkeypatch, argv, app=None):
    """Run ``cli.main`` with ``_serve`` replaced; return (rc, kwargs)."""
    from blackbull import cli
    import sys as _sys, types
    called = {}
    monkeypatch.setattr(cli, '_serve', lambda app, **kwargs: called.update(kwargs))
    mod = types.ModuleType('dummy_cli_bind_app')
    mod.app = object() if app is None else app
    monkeypatch.setitem(_sys.modules, 'dummy_cli_bind_app', mod)
    return cli.main(argv), called


@pytest.mark.parametrize('form', [['dummy_cli_bind_app:app'], ['serve', '.']])
@pytest.mark.parametrize('spec, host', [
    ('127.0.0.1:8443', '127.0.0.1'),
    ('localhost:8443', 'localhost'),
    ('[::1]:8443', '::1'),
    ('10.0.0.5:8443', '10.0.0.5'),
])
def test_a_named_bind_host_is_the_only_interface(capsys, monkeypatch, form, spec, host):
    rc, kwargs = _run_cli(monkeypatch, [*form, '--bind', spec])
    assert rc == 0
    [listener] = kwargs['listeners']
    assert (listener.where.host, listener.where.port) == (host, 8443)
    assert not kwargs.get('port')
    assert 'advisory' not in capsys.readouterr().err


@pytest.mark.parametrize('form', [['dummy_cli_bind_app:app'], ['serve', '.']])
@pytest.mark.parametrize('spec', [':8443', '0.0.0.0:8443', '[::]:8443'])
def test_a_wildcard_bind_host_keeps_every_interface(monkeypatch, form, spec):
    rc, kwargs = _run_cli(monkeypatch, [*form, '--bind', spec])
    assert rc == 0
    assert kwargs['port'] == 8443 and not kwargs.get('listeners')


def test_serve_prints_the_address_it_binds(capsys, monkeypatch):
    rc, _kwargs = _run_cli(monkeypatch, ['serve', '.', '--bind', 'localhost:8443'])
    assert rc == 0
    assert 'on http://localhost:8443' in capsys.readouterr().err


@pytest.mark.parametrize('form', [['dummy_cli_bind_app:app'], ['serve', '.']])
@pytest.mark.parametrize('half', [['--certfile', 'tests/cert.pem'],
                                  ['--keyfile', 'tests/key.pem']])
def test_half_a_tls_pair_is_refused(capsys, monkeypatch, form, half):
    rc, kwargs = _run_cli(monkeypatch, [*form, *half])
    assert rc == 1 and not kwargs
    assert 'give both or neither' in capsys.readouterr().err


def test_half_a_tls_pair_from_the_config_file_is_refused(tmp_path, capsys, monkeypatch):
    cfg_file = tmp_path / 'bb.toml'
    cfg_file.write_text('[tls]\ncert = "tests/cert.pem"\n')
    rc, kwargs = _run_cli(monkeypatch, ['dummy_cli_bind_app:app', '--config', str(cfg_file)])
    assert rc == 1 and not kwargs
    assert 'has no keyfile; give both or neither' in capsys.readouterr().err


@pytest.mark.parametrize('form', [['dummy_cli_bind_app:app'], ['serve', '.']])
@pytest.mark.parametrize('bind', ['127.0.0.1:8443', '0.0.0.0:8443', 'unix:bb.sock'])
@pytest.mark.parametrize('pair', [('tests/missing.pem', 'tests/key.pem'),
                                  ('tests/cert.pem', 'tests/cert.pem')])
def test_a_tls_pair_that_does_not_load_is_reported(capsys, monkeypatch, form, bind, pair):
    rc, kwargs = _run_cli(monkeypatch, [*form, '--bind', bind,
                                        '--certfile', pair[0], '--keyfile', pair[1]])
    assert rc == 1 and not kwargs
    assert f'blackbull: cannot load {pair[0]} and {pair[1]}' in capsys.readouterr().err


@pytest.fixture
def tls_pairs(tmp_path, monkeypatch):
    """Two loadable pairs, in a working directory with no .env and no BLACKBULL_CERT/KEY."""
    monkeypatch.chdir(tmp_path)
    for var in ('BLACKBULL_CERT', 'BLACKBULL_KEY'):
        monkeypatch.delenv(var, raising=False)
    pairs = []
    for name in ('a', 'b'):
        pair = (tmp_path / f'{name}-cert.pem', tmp_path / f'{name}-key.pem')
        pair[0].symlink_to(_CERTS / 'cert.pem')
        pair[1].symlink_to(_CERTS / 'key.pem')
        pairs.append(tuple(str(path) for path in pair))
    return pairs


@pytest.mark.parametrize('form', [['dummy_cli_bind_app:app'], ['serve', '.']])
@pytest.mark.parametrize('bind', ['127.0.0.1:8443', '0.0.0.0:8443'])
@pytest.mark.parametrize('where', ['environment', '.env'])
def test_blackbull_cert_and_key_reach_the_cli(tls_pairs, monkeypatch, caplog, form, bind, where):
    """BLACKBULL_CERT/KEY, from the environment or .env, serve the CLI's port over TLS."""
    (cert, key), _ = tls_pairs
    if where == 'environment':
        monkeypatch.setenv('BLACKBULL_CERT', cert)
        monkeypatch.setenv('BLACKBULL_KEY', key)
    else:
        pytest.importorskip('dotenv')
        Path('.env').write_text(f'BLACKBULL_CERT={cert}\nBLACKBULL_KEY={key}\n')
    caplog.set_level(logging.INFO, logger='blackbull.config')
    rc, kwargs = _run_cli(monkeypatch, [*form, '--bind', bind])
    assert rc == 0
    assert (kwargs['certfile'], kwargs['keyfile']) == (cert, key)
    if kwargs.get('listeners'):
        [listener] = kwargs['listeners']
        assert isinstance(listener.tls, ssl.SSLContext)
    assert f'certfile={cert!r}' in caplog.text


_TLS_SOURCES = ('flag', 'environment', '.env', 'config file', 'AppConfig')


@pytest.mark.parametrize('winner', _TLS_SOURCES)
def test_each_certificate_source_outranks_the_ones_after_it(tls_pairs, tmp_path, monkeypatch,
                                                            winner):
    from blackbull import AppConfig, BlackBull

    if winner == '.env':
        pytest.importorskip('dotenv')
    a, b = tls_pairs
    pair = {source: a if source == winner else b
            for source in _TLS_SOURCES[_TLS_SOURCES.index(winner):]}
    argv = ['dummy_cli_bind_app:app']
    if 'flag' in pair:
        argv += ['--certfile', pair['flag'][0], '--keyfile', pair['flag'][1]]
    if 'environment' in pair:
        monkeypatch.setenv('BLACKBULL_CERT', pair['environment'][0])
        monkeypatch.setenv('BLACKBULL_KEY', pair['environment'][1])
    if '.env' in pair:
        Path('.env').write_text(f'BLACKBULL_CERT={pair[".env"][0]}\n'
                                f'BLACKBULL_KEY={pair[".env"][1]}\n')
    if 'config file' in pair:
        cfg_file = tmp_path / 'bb.toml'
        cfg_file.write_text(f'[tls]\ncert = "{pair["config file"][0]}"\n'
                            f'key = "{pair["config file"][1]}"\n')
        argv += ['--config', str(cfg_file)]
    app = BlackBull(config=AppConfig(certfile=pair['AppConfig'][0],
                                     keyfile=pair['AppConfig'][1]))
    rc, kwargs = _run_cli(monkeypatch, argv, app=app)
    assert rc == 0
    assert (kwargs['certfile'], kwargs['keyfile']) == a


@pytest.mark.parametrize('empty, below', [('environment', '.env'), ('environment', 'config file'),
                                          ('.env', 'config file')])
def test_an_empty_variable_counts_as_unset(tls_pairs, tmp_path, monkeypatch, empty, below):
    """BLACKBULL_CERT= (as docker-compose ${CERT:-} writes it) must not shadow a pair."""
    pytest.importorskip('dotenv')
    (cert, key), _ = tls_pairs
    if empty == 'environment':
        monkeypatch.setenv('BLACKBULL_CERT', '')
        monkeypatch.setenv('BLACKBULL_KEY', '')
    argv = ['dummy_cli_bind_app:app']
    if below == '.env':
        Path('.env').write_text(f'BLACKBULL_CERT={cert}\nBLACKBULL_KEY={key}\n')
    else:
        if empty == '.env':
            Path('.env').write_text('BLACKBULL_CERT=\nBLACKBULL_KEY=\n')
        cfg_file = tmp_path / 'bb.toml'
        cfg_file.write_text(f'[tls]\ncert = "{cert}"\nkey = "{key}"\n')
        argv += ['--config', str(cfg_file)]
    rc, kwargs = _run_cli(monkeypatch, argv)
    assert rc == 0
    [listener] = kwargs['listeners']
    assert (kwargs['certfile'], kwargs['keyfile']) == (cert, key)
    assert isinstance(listener.tls, ssl.SSLContext)


def test_empty_flags_opt_out_of_a_configured_pair(tls_pairs, monkeypatch):
    from blackbull import AppConfig, BlackBull

    (cert, key), _ = tls_pairs
    app = BlackBull(config=AppConfig(certfile=cert, keyfile=key))
    rc, kwargs = _run_cli(monkeypatch, ['dummy_cli_bind_app:app', '--certfile', '',
                                        '--keyfile', ''], app=app)
    assert rc == 0
    [listener] = kwargs['listeners']
    assert not kwargs['certfile'] and listener.tls is None


def test_a_pair_may_come_from_two_sources(tls_pairs, monkeypatch):
    (cert, key), _ = tls_pairs
    monkeypatch.setenv('BLACKBULL_KEY', key)
    rc, kwargs = _run_cli(monkeypatch, ['dummy_cli_bind_app:app', '--certfile', cert])
    assert rc == 0
    assert (kwargs['certfile'], kwargs['keyfile']) == (cert, key)


@pytest.mark.parametrize('form', [['dummy_cli_bind_app:app'], ['serve', '.']])
def test_half_a_pair_from_the_environment_is_refused(tls_pairs, monkeypatch, capsys, form):
    (cert, _key), _ = tls_pairs
    monkeypatch.setenv('BLACKBULL_CERT', cert)
    rc, kwargs = _run_cli(monkeypatch, form)
    assert rc == 1 and not kwargs
    assert ('the certfile from $BLACKBULL_CERT has no keyfile; give both or neither'
            in capsys.readouterr().err)


# ---------------------------------------------------------------------------
# _load_config
# ---------------------------------------------------------------------------

@pytest.mark.parametrize('content,key,value', [
    pytest.param('[server]\nworkers = 4\n', 'BB_WORKERS', '4',
                 id='server-workers'),
    pytest.param('[limits]\nmax_connections = 100\n', 'BB_MAX_CONNECTIONS', '100',
                 id='limits-max-connections'),
    pytest.param('[limits]\ncompression_min_size = 3\n', 'BB_COMPRESSION_MIN_SIZE', '3'),
    pytest.param('[limits]\ncompression_executor_threshold = 7\n',
                 'BB_COMPRESSION_EXECUTOR_THRESHOLD', '7'),
])
def test_load_config_maps_server_workers(tmp_path, content, key, value):
    cfg_file = tmp_path / 'bb.toml'
    cfg_file.write_text(content)
    result = _load_config(str(cfg_file))
    assert result[key] == value


def test_load_config_maps_all_compression_controls(tmp_path):
    config = tmp_path / 'bb.toml'
    config.write_text('[limits]\ncompression_max_inflight = 0\nbrotli_quality = 1\n')
    assert _load_config(str(config)) == {
        'BB_COMPRESSION_MAX_INFLIGHT': '0', 'BB_BROTLI_QUALITY': '1'}


@pytest.mark.asyncio
@pytest.mark.parametrize('quality,expected', [
    ('0', 0), ('1', 1), ('11', 11), ('-1', 4), ('12', 4), ('"bad"', 4),
])
async def test_config_compression_threshold_reaches_middleware(monkeypatch, tmp_path,
                                                               quality, expected):
    brotli = pytest.importorskip('brotli')
    from blackbull.env import get_settings
    from blackbull.middleware import Compression
    from tests.unit.test_compression_settings import BODY, reply

    config = tmp_path / 'bb.toml'
    config.write_text('[limits]\ncompression_min_size = 1\n'
                      'compression_executor_threshold = 0\n'
                      f'compression_max_inflight = 0\nbrotli_quality = {quality}\n')
    for key, value in _load_config(str(config)).items():
        monkeypatch.setenv(key, value)
    cfg = get_settings()
    assert (cfg.compression_min_size, cfg.compression_executor_threshold,
            cfg.compression_max_inflight, cfg.brotli_quality) == (1, 0, 0, expected)
    response = await reply(Compression(), b'br')
    assert response.header.get(b'content-encoding') == b'br'
    assert response.body == brotli.compress(BODY, quality=expected)


@pytest.mark.parametrize('content,expected', [
    pytest.param('[logging]\naccess_log = false\nasync_logging = true\n',
                 {'BB_ACCESS_LOG': '0', 'BB_ASYNC_LOGGING': '1'},
                 id='logging-booleans'),
    pytest.param('[tls]\ncert = "cert.pem"\nkey = "key.pem"\n',
                 {'_certfile': 'cert.pem', '_keyfile': 'key.pem'},
                 id='tls-cert-and-key'),
])
def test_load_config_maps_logging_booleans(tmp_path, content, expected):
    cfg_file = tmp_path / 'bb.toml'
    cfg_file.write_text(content)
    result = _load_config(str(cfg_file))
    for key, value in expected.items():
        assert result[key] == value


def test_load_config_maps_logging_sink_knobs(tmp_path):
    cfg_file = tmp_path / 'bb.toml'
    cfg_file.write_text(
        '[logging]\nlog_format = "json"\nsyslog_addr = "127.0.0.1:514"\n'
        'batch_size = 128\nbatch_timeout_ms = 5\nfile = "/var/log/bb.log"\n')
    result = _load_config(str(cfg_file))
    assert result['BB_LOG_FORMAT'] == 'json'
    assert result['BB_SYSLOG_ADDR'] == '127.0.0.1:514'
    assert result['BB_LOG_BATCH_SIZE'] == '128'
    assert result['BB_LOG_BATCH_TIMEOUT_MS'] == '5'
    assert result['BB_LOG_FILE'] == '/var/log/bb.log'


@pytest.mark.parametrize('content,named', [
    ('[unknown_section]\nfoo = 42\n', '[unknown_section]'),
    ('[server]\nwokers = 9\n', '[server] wokers'),
    ('[tls]\ncertfile = "c.pem"\n', '[tls] certfile'),
    ('workers = 9\n', 'workers'),
])
def test_load_config_ignores_what_it_does_not_know_and_says_so(tmp_path, capsys, content, named):
    cfg_file = tmp_path / 'bb.toml'
    cfg_file.write_text(content + '[logging]\naccess_log = true\n')
    assert _load_config(str(cfg_file)) == {'BB_ACCESS_LOG': '1'}
    [line] = capsys.readouterr().err.splitlines()
    assert f'{named} is not a known setting' in line


@pytest.mark.parametrize('env,argv,warned', [
    ({'BLACKBULL_PORT': '9000'}, [], '--bind'),
    ({'BLACKBULL_UNIX_PATH': '/tmp/x.sock'}, [], '--bind'),
    ({'BLACKBULL_RELOAD': '1'}, [], '--reload'),
    ({'BLACKBULL_PORT': '9000'}, ['--bind', '127.0.0.1:9000'], None),
    ({'BLACKBULL_RELOAD': '1'}, ['--reload'], None),
    ({'BLACKBULL_RELOAD': '0', 'BLACKBULL_PORT': ''}, [], None),
])
def test_main_says_which_run_only_variables_it_ignores(monkeypatch, capsys, env, argv, warned):
    from blackbull.cli import main
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    assert main(['no_such_module:app', *argv]) == 1
    *lines, _import_failure = capsys.readouterr().err.splitlines()
    if warned is None:
        assert lines == []
    else:
        [line] = lines
        assert next(iter(env)) in line and warned in line


def test_load_config_missing_file_raises(tmp_path):
    with pytest.raises(FileNotFoundError):
        _load_config(str(tmp_path / 'nonexistent.toml'))


def test_load_config_invalid_toml_raises(tmp_path):
    cfg_file = tmp_path / 'bad.toml'
    cfg_file.write_text('this is not valid toml ===\n')
    with pytest.raises(ValueError, match='TOML parse error'):
        _load_config(str(cfg_file))


def test_main_config_file_sets_env_var(tmp_path, monkeypatch, capsys):
    """A config file with [server] workers=3 must be visible to _serve."""
    from blackbull import cli
    import types, sys as _sys

    cfg_file = tmp_path / 'bb.toml'
    cfg_file.write_text('[server]\nworkers = 3\n')

    called = {}
    def _fake_serve(app, **kwargs):
        import os
        called['BB_WORKERS'] = os.environ.get('BB_WORKERS')
    monkeypatch.setattr(cli, '_serve', _fake_serve)
    # Record an absent original too: cli.main writes this key directly.
    monkeypatch.setenv('BB_WORKERS', '')
    monkeypatch.delenv('BB_WORKERS', raising=False)

    mod = types.ModuleType('dummy_cfg_app')
    mod.app = object()
    _sys.modules['dummy_cfg_app'] = mod
    try:
        rc = cli.main(['dummy_cfg_app:app', '--config', str(cfg_file)])
    finally:
        del _sys.modules['dummy_cfg_app']

    assert rc == 0
    assert called['BB_WORKERS'] == '3'


@pytest.mark.parametrize('section,key,env,value', [
    ('server', 'workers', 'BB_WORKERS', '1'),
    ('limits', 'compression_min_size', 'BB_COMPRESSION_MIN_SIZE', '100'),
    ('limits', 'compression_executor_threshold', 'BB_COMPRESSION_EXECUTOR_THRESHOLD', '0'),
    ('limits', 'compression_max_inflight', 'BB_COMPRESSION_MAX_INFLIGHT', '0'),
    ('limits', 'brotli_quality', 'BB_BROTLI_QUALITY', '0'),
])
def test_main_env_var_takes_precedence_over_config(tmp_path, monkeypatch,
                                                   section, key, env, value):
    """An env var already set must not be overwritten by the config file."""
    from blackbull import cli
    import types, sys as _sys

    cfg_file = tmp_path / 'bb.toml'
    cfg_file.write_text(f'[{section}]\n{key} = 3\n')

    called = {}
    def _fake_serve(app, **kwargs):
        import os
        called[env] = os.environ.get(env)
    monkeypatch.setattr(cli, '_serve', _fake_serve)
    monkeypatch.setenv(env, value)

    mod = types.ModuleType('dummy_cfg_precedence_app')
    mod.app = object()
    _sys.modules['dummy_cfg_precedence_app'] = mod
    try:
        rc = cli.main(['dummy_cfg_precedence_app:app', '--config', str(cfg_file)])
    finally:
        del _sys.modules['dummy_cfg_precedence_app']

    assert rc == 0
    assert called[env] == value


def test_main_config_tls_fallback(tmp_path, monkeypatch):
    """[tls] cert/key in config are used when --certfile/--keyfile are absent."""
    from blackbull import cli
    import types, sys as _sys

    import pathlib
    cert, key = (str(pathlib.Path(__file__).parents[1] / name) for name in ('cert.pem', 'key.pem'))
    cfg_file = tmp_path / 'bb.toml'
    cfg_file.write_text(f'[tls]\ncert = "{cert}"\nkey = "{key}"\n')

    called = {}
    def _fake_serve(app, **kwargs):
        called.update(kwargs)
    monkeypatch.setattr(cli, '_serve', _fake_serve)

    mod = types.ModuleType('dummy_tls_fallback_app')
    mod.app = object()
    _sys.modules['dummy_tls_fallback_app'] = mod
    try:
        rc = cli.main(['dummy_tls_fallback_app:app', '--config', str(cfg_file)])
    finally:
        del _sys.modules['dummy_tls_fallback_app']

    assert rc == 0
    assert (called['certfile'], called['keyfile']) == (cert, key)


def test_main_invalid_toml_returns_1(tmp_path, capsys):
    from blackbull.cli import main
    bad = tmp_path / 'bad.toml'
    bad.write_text('not toml ===\n')
    rc = main(['myapp:app', '--config', str(bad)])
    assert rc == 1
    err = capsys.readouterr().err
    assert 'blackbull:' in err
