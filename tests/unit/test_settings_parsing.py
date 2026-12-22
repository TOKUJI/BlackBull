"""One parsing rule for every environment setting.

A value that parses and is within range is used; anything else falls back to
the setting's default, with one warning.  Booleans are false only for 0, false,
no and off, and warn unless the value is one of those or 1, true, yes or on.
"""
import os
import subprocess
import sys
import warnings

import pytest

from blackbull.config import resolve_run_config
from blackbull.env import (DerivedCap, Environment, Settings, get_settings,
                           read_setting, reset_settings_cache)

DEFAULTS = Settings()


@pytest.mark.parametrize('env,raw,field,expected', [
    # worker count: 0 is os.cpu_count(), below 0 is invalid
    ('BB_WORKERS', '4', 'workers', 4),
    ('BB_WORKERS', '-1', 'workers', DEFAULTS.workers),
    ('BB_WORKERS', 'many', 'workers', DEFAULTS.workers),
    # int with minimum 0
    ('BB_SOCKET_SNDBUF', '0', 'socket_sndbuf', 0),
    ('BB_SOCKET_SNDBUF', '-1', 'socket_sndbuf', DEFAULTS.socket_sndbuf),
    ('BB_SOCKET_SNDBUF', '1.5', 'socket_sndbuf', DEFAULTS.socket_sndbuf),
    ('BB_BROTLI_QUALITY', '0', 'brotli_quality', 0),
    ('BB_BROTLI_QUALITY', '11', 'brotli_quality', 11),
    ('BB_BROTLI_QUALITY', '-1', 'brotli_quality', DEFAULTS.brotli_quality),
    ('BB_BROTLI_QUALITY', '12', 'brotli_quality', DEFAULTS.brotli_quality),
    ('BB_BROTLI_QUALITY', 'bad', 'brotli_quality', DEFAULTS.brotli_quality),
    # float with minimum 0
    ('BB_HEADER_TIMEOUT', '2.5', 'header_timeout', 2.5),
    ('BB_HEADER_TIMEOUT', '0', 'header_timeout', 0.0),
    ('BB_HEADER_TIMEOUT', '-1', 'header_timeout', DEFAULTS.header_timeout),
    ('BB_HEADER_TIMEOUT', 'soon', 'header_timeout', DEFAULTS.header_timeout),
    # bool: false only for the four spellings, case and padding ignored
    ('BB_ACCESS_LOG', ' OFF ', 'access_log', False),
    ('BB_ACCESS_LOG', 'no', 'access_log', False),
    ('BB_ACCESS_LOG', '0', 'access_log', False),
    ('BB_ACCESS_LOG', 'false', 'access_log', False),
    ('BB_ACCESS_LOG', 'yes', 'access_log', True),
    ('BB_ACCESS_LOG', 'anything', 'access_log', True),
    # str: taken as given
    ('BB_LOG_FORMAT', ' json ', 'log_format', ' json '),
    # custom parsers
    ('BLACKBULL_ENV', 'PRODUCTION', 'env', Environment.PRODUCTION),
    ('BLACKBULL_ENV', 'staging', 'env', Environment.PRODUCTION),
    ('BB_MAX_CONNECTIONS', '7', 'max_connections', 7),
    ('BB_MAX_CONNECTIONS', '0', 'max_connections', 0),
])
def test_a_setting_is_its_value_or_its_default(monkeypatch, env, raw, field, expected):
    monkeypatch.setenv(env, raw)
    reset_settings_cache()
    value = getattr(get_settings(), field)
    assert (value, type(value)) == (expected, type(expected))
    assert read_setting(field) == expected


@pytest.mark.parametrize('cpus,expected', [(6, 6), (None, 1)])
def test_zero_workers_is_the_cpu_count(monkeypatch, cpus, expected):
    monkeypatch.setattr('os.cpu_count', lambda: cpus)
    monkeypatch.setenv('BB_WORKERS', '0')
    reset_settings_cache()
    assert get_settings().workers == read_setting('workers') == expected
    reset_settings_cache()


def test_an_unset_environment_is_production(monkeypatch):
    monkeypatch.delenv('BLACKBULL_ENV', raising=False)
    reset_settings_cache()
    assert get_settings().env == Environment.PRODUCTION


def test_an_unknown_environment_is_production_and_says_so(monkeypatch):
    monkeypatch.setenv('BLACKBULL_ENV', 'prodution')
    reset_settings_cache()
    with pytest.warns(UserWarning, match="'prodution'"):
        assert get_settings().env == Environment.PRODUCTION


@pytest.mark.parametrize('env,raw,used', [
    ('BB_WORKERS', 'many', '1'),
    ('BB_WORKERS', '-1', '1'),
    ('BB_HEADER_TIMEOUT', 'soon', str(DEFAULTS.header_timeout)),
    ('BB_KEEP_ALIVE_TIMEOUT', '-3', str(DEFAULTS.keep_alive_timeout)),
    ('BB_BROTLI_QUALITY', '12', str(DEFAULTS.brotli_quality)),
    ('BB_MAX_CONNECTIONS', 'lots', ''),
    ('BB_ACCESS_LOG', 'flase', 'True'),
    ('BB_ACCESS_LOG', '', 'True'),
    ('BB_SOCKET_REUSEPORT', 'maybe', 'True'),
    ('BLACKBULL_ENV', 'prod', 'production'),
])
def test_a_replaced_value_is_warned_about(monkeypatch, env, raw, used):
    monkeypatch.setenv(env, raw)
    reset_settings_cache()
    with pytest.warns(UserWarning, match=env) as caught:
        get_settings()
    [message] = [str(w.message) for w in caught]
    assert repr(raw) in message
    assert f'using {used}' in message


@pytest.mark.parametrize('env,raw', [
    ('BB_WORKERS', '0'), ('BB_WORKERS', ''), ('BB_HEADER_TIMEOUT', ''),
    ('BB_MAX_CONNECTIONS', 'auto'), ('BB_MAX_CONNECTIONS', ''),
    ('BB_SOCKET_REUSEPORT', 'auto'), ('BB_SOCKET_REUSEPORT', 'no'),
    ('BB_ACCESS_LOG', ' ON '), ('BB_ACCESS_LOG', 'off'),
    ('BLACKBULL_ENV', ''), ('BLACKBULL_ENV', 'TEST'),
])
def test_a_valid_or_empty_value_is_not_warned_about(monkeypatch, env, raw):
    monkeypatch.setenv(env, raw)
    reset_settings_cache()
    with warnings.catch_warnings():
        warnings.simplefilter('error')
        get_settings()


def test_the_warning_reaches_stderr_once_without_logging_configured():
    script = ('from blackbull.env import get_settings, read_setting\n'
              "get_settings(); read_setting('workers'); read_setting('workers')\n")
    done = subprocess.run([sys.executable, '-c', script], check=True, timeout=60, text=True,
                          capture_output=True, env={**os.environ, 'BB_WORKERS': 'many'})
    assert done.stderr.count("BB_WORKERS='many'") == 1


@pytest.mark.parametrize('raw,enabled,warned', [
    ('ture', False, True), ('yes', True, False), ('off', False, False)])
def test_a_mistyped_reload_is_off_and_says_so(monkeypatch, recwarn, raw, enabled, warned):
    monkeypatch.setenv('BLACKBULL_RELOAD', raw)
    resolved, _ = resolve_run_config({}, None)
    assert resolved['reload'] is enabled
    assert [str(w.message).startswith('BLACKBULL_RELOAD=') for w in recwarn] == [True] * warned


def test_an_unset_setting_is_its_default(monkeypatch):
    monkeypatch.delenv('BB_HEADER_TIMEOUT', raising=False)
    reset_settings_cache()
    assert get_settings().header_timeout == DEFAULTS.header_timeout


@pytest.mark.parametrize('raw', [None, 'auto', 'AUTO', '-1', 'lots'])
def test_max_connections_derives_its_cap_when_not_a_count(monkeypatch, raw):
    if raw is None:
        monkeypatch.delenv('BB_MAX_CONNECTIONS', raising=False)
    else:
        monkeypatch.setenv('BB_MAX_CONNECTIONS', raw)
    reset_settings_cache()
    cap = get_settings().max_connections
    assert isinstance(cap, DerivedCap) or cap == 0     # 0 only on an unlimited host


def test_the_snapshot_is_cached_until_reset(monkeypatch):
    monkeypatch.setenv('BB_HEADER_TIMEOUT', '3')
    reset_settings_cache()
    first = get_settings()
    monkeypatch.setenv('BB_HEADER_TIMEOUT', '4')
    assert get_settings() is first
    assert read_setting('header_timeout') == 4.0       # read_setting never caches
    reset_settings_cache()
    assert get_settings().header_timeout == 4.0
