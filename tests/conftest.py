import json
import multiprocessing
import os
import pathlib
import subprocess
import sys
import pytest
import pytest_asyncio
from hypothesis import HealthCheck, settings

# mutmut runs the selected tests twice in one process, so a @given method
# meets a second instance of its class; that is the runner, not the test.
if os.environ.get("BB_MUTATE_TESTS"):
    settings.register_profile(
        "mutmut", suppress_health_check=[HealthCheck.differing_executors])
    settings.load_profile("mutmut")


# The live-server fixtures bind the listening socket in the parent and then
# start a worker that serves on it, so the child needs the *inherited* socket
# — plus an app whose handlers are locally-defined closures.  Neither can be
# pickled, which is what any start method other than ``fork`` requires of a
# process target.  CPython 3.14 made ``forkserver`` the POSIX default, which
# turns every such fixture into a setup error; pin the method these fixtures
# were written against instead of restating it at each call site.
multiprocessing.set_start_method('fork', force=True)

# Unset means production, which disables StaticFiles and the fault servers;
# tests of that default unset it themselves.
os.environ.setdefault('BLACKBULL_ENV', 'test')


DEFAULT_SKIPPED_MARKERS = {
    "integration": "--run-integration",
    "system": "--run-system",
    "production": "--run-production",
    "slow": "--run-slow",
    "docker": "--run-docker",
    "network": "--run-network",
}


def pytest_addoption(parser):
    parser.addoption(
        "--run-all",
        action="store_true",
        default=False,
        help="run all tests including default-skipped marker tests",
    )

    for marker_name, option_name in DEFAULT_SKIPPED_MARKERS.items():
        parser.addoption(
            option_name,
            action="store_true",
            default=False,
            help=f"run {marker_name} tests",
        )


def pytest_collection_modifyitems(config, items):
    # `just mutate` scores a module against the tests named in BB_MUTATE_TESTS.
    if keep := tuple(os.environ.get("BB_MUTATE_TESTS", "").split()):
        config.hook.pytest_deselected(
            items=[i for i in items if not i.nodeid.startswith(keep)])
        items[:] = [i for i in items if i.nodeid.startswith(keep)]

    markexpr = (config.option.markexpr or "").strip()

    # -m 指定時は pytest 標準の marker selection を優先
    if markexpr:
        return

    # 全量実行オプション
    if config.getoption("--run-all"):
        return

    enabled_markers = {
        marker_name
        for marker_name, option_name in DEFAULT_SKIPPED_MARKERS.items()
        if config.getoption(option_name)
    }

    disabled_markers = set(DEFAULT_SKIPPED_MARKERS) - enabled_markers
    if not disabled_markers:
        return

    for item in items:
        item_markers = {mark.name for mark in item.iter_markers()}
        blocked_markers = sorted(item_markers & disabled_markers)

        if blocked_markers:
            required_options = ", ".join(
                DEFAULT_SKIPPED_MARKERS[name] for name in blocked_markers
            )
            item.add_marker(
                pytest.mark.skip(
                    reason=(
                        f"skipped by default for marker(s): {', '.join(blocked_markers)}; "
                        f"enable with {required_options} or run with --run-all"
                    )
                )
            )


@pytest.fixture(autouse=True)
def _reset_settings_cache():
    """Clear ``blackbull.env.get_settings`` cache around each test.

    ``get_settings()`` is ``@functools.cache``-decorated for performance;
    tests that mutate env via ``monkeypatch.setenv`` or ``os.environ[...]``
    need a fresh parse, so clear before and after each test.
    """
    from blackbull.env import reset_settings_cache
    reset_settings_cache()
    yield
    reset_settings_cache()


@pytest_asyncio.fixture(scope="session", autouse=True)
def manage_cert_and_key():
    cert_path = pathlib.Path(__file__).parent / "cert.pem"
    key_path = pathlib.Path(__file__).parent / "key.pem"

    if not cert_path.exists() or not key_path.exists():
        raise FileNotFoundError(
            "tests/cert.pem and tests/key.pem must exist. "
            "Generate them with: openssl req -x509 -newkey rsa:2048 "
            "-keyout tests/key.pem -out tests/cert.pem -days 365 -nodes"
        )

    yield


REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]


@pytest.fixture
def child_env(tmp_path_factory):
    """Environment for a test's child process (BLA-448).

    Every child of the test must import and run blackbull from the tree
    under test.  ``make`` applies ``extra``, then pins ``PYTHONPATH``
    ahead of the caller's entries, provides the ``blackbull`` executable
    itself (a harness shim over this tree, never an installed script —
    its directory leads the child's ``sys.path``, where an extensionless
    file cannot shadow the package), and probes the import the child will
    see from the child's own cwd — failing if the claim would not hold.
    ``BB_TEST_TREE_ROOT`` lets a child assert the same in its own process.
    """

    bin_dir = tmp_path_factory.mktemp('bla-448-bin')

    def make(extra: dict[str, str] | None = None, *, cwd=None) -> dict[str, str]:
        env = os.environ.copy()
        want = (extra or {}).get('PYTHONPATH', '').split(os.pathsep)
        have = env.get('PYTHONPATH', '').split(os.pathsep)
        env.update({k: v for k, v in (extra or {}).items()
                    if k != 'PYTHONPATH'})
        env['PYTHONPATH'] = os.pathsep.join(
            [str(REPO_ROOT)] + [p for p in want + have if p])
        env['BB_TEST_TREE_ROOT'] = str(REPO_ROOT)
        shim = bin_dir / 'blackbull'
        if not shim.exists():
            shim.write_text(
                f'#!{sys.executable}\n'
                'from blackbull.cli import main\n'
                'raise SystemExit(main())\n')
            shim.chmod(0o755)
        env['PATH'] = f'{bin_dir}{os.pathsep}' + env.get('PATH', '')
        probe = subprocess.run(
            [sys.executable, '-c',
             "import importlib.util as u; print(u.find_spec('blackbull').origin)"],
            env=env, cwd=cwd, capture_output=True, text=True, errors='replace',
            timeout=30)
        found = (probe.stdout or '').strip()
        assert probe.returncode == 0 and found, probe.stderr
        resolved = pathlib.Path(found)
        assert resolved.resolve().is_relative_to(REPO_ROOT), (
            f'child would import blackbull from {resolved}, not this checkout')
        return env

    return make


@pytest.fixture
def too_deep_json(monkeypatch):
    """A JSON text that ``json.loads`` refuses as too deeply nested.

    How deep a real text must be depends on the C stack, so a fixed depth
    decodes on some hosts.
    """
    text = '[[0]]'
    loads = json.loads

    def refusing(s, *args, **kwargs):
        if s in (text, text.encode()):
            raise RecursionError('maximum recursion depth exceeded while decoding a JSON array')
        return loads(s, *args, **kwargs)

    monkeypatch.setattr(json, 'loads', refusing)
    return text
