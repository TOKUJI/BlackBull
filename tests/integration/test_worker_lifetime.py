"""How a supervisor treats workers that do not start, do not stop, or have nothing to serve."""
from __future__ import annotations

import signal
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest

from tests.harness import free_port
from tests.integration.test_multiworker_exit_code import _get

pytestmark = pytest.mark.integration

_APP = '''
import errno, os, signal, time
from pathlib import Path
from blackbull import BlackBull
from blackbull.server.listener import Listener, Tcp

app = BlackBull()
real_fork = os.fork


def fork():
    if Path('no-fork').exists():
        Path('no-fork').unlink()
        raise BlockingIOError(errno.EAGAIN, 'no process to spare')
    return real_fork()


os.fork = fork


@app.on_startup
async def connect():
    with open('starts', 'a') as log:
        print(time.monotonic(), file=log)
    if Path('no-database').exists():
        {fail}


@app.route(path='/pid')
async def pid():
    return str(os.getpid()).encode()


if __name__ == '__main__':
    {run}
'''


class Program:
    def __init__(self, tmp_path: Path, env, run: str, fail: str = "raise RuntimeError('no database')",
                 *, without=()):
        self.cwd = tmp_path
        for name in without:
            self.lose(name)
        (tmp_path / 'program.py').write_text(_APP.format(run=run, fail=fail))
        with open(tmp_path / 'log', 'w') as log:
            self.process = subprocess.Popen(
                [sys.executable, 'program.py'], cwd=tmp_path, env=env({}),
                stdout=log, stderr=subprocess.STDOUT)

    def __enter__(self):
        return self

    def __exit__(self, *_):
        if self.process.poll() is None:
            self.process.kill()
        self.process.wait(5)

    def lose(self, what: str) -> None:
        (self.cwd / f'no-{what}').touch()

    def restore(self, what: str) -> None:
        (self.cwd / f'no-{what}').unlink()

    @property
    def log(self) -> str:
        return (self.cwd / 'log').read_text()

    @property
    def starts(self) -> list[float]:
        return [float(line) for line in (self.cwd / 'starts').read_text().split()]

    def until(self, reached, seconds: float = 15):
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            if got := reached():
                return got
            time.sleep(0.05)
        raise AssertionError(self.log[-3000:])


def _workers(port: int, count: int) -> set[int]:
    """The *count* workers that answer, or an empty set."""
    seen = {pid for _ in range(20) if (pid := _get(port, '/pid'))}
    return {int(pid) for pid in seen} if len(seen) == count else set()


@pytest.mark.parametrize('fail', ["raise RuntimeError('no database')", 'os._exit(7)'])
@pytest.mark.parametrize('options', ['workers=2', 'workers=1, reload=True'])
def test_a_first_start_that_fails_ends_the_program(tmp_path, child_env, fail, options):
    port = free_port()
    with Program(tmp_path, child_env, f'app.run(port={port}, {options})', fail,
                 without=['database']) as program:
        assert program.process.wait(10) not in (0, None)
        assert 'before it served' in program.log
        with pytest.raises(ConnectionRefusedError):
            socket.create_connection(('127.0.0.1', port), 1)


def test_a_replacement_that_cannot_start_is_tried_less_and_less_often(tmp_path, child_env):
    port = free_port()
    with Program(tmp_path, child_env, f'app.run(port={port}, workers=2)') as program:
        victim, other = program.until(lambda: _workers(port, 2))
        program.lose('database')
        subprocess.run(['kill', '-9', str(victim)], check=True)
        program.until(lambda: len(program.starts) >= 5)
        first, second, third = program.starts[2:5]
        assert third - second > second - first + 0.5
        assert _workers(port, 1) == {other}
        program.restore('database')
        assert other in program.until(lambda: _workers(port, 2))
        program.process.send_signal(signal.SIGTERM)
        assert program.process.wait(10) == 0


def test_a_failing_fork_does_not_stop_the_other_workers(tmp_path, child_env):
    port = free_port()
    with Program(tmp_path, child_env, f'app.run(port={port}, workers=2)') as program:
        victim, other = program.until(lambda: _workers(port, 2))
        program.lose('fork')
        subprocess.run(['kill', '-9', str(victim)], check=True)
        assert other in program.until(lambda: victim not in (now := _workers(port, 2)) and now)
        assert not (tmp_path / 'no-fork').exists()
        program.process.send_signal(signal.SIGTERM)
        assert program.process.wait(10) == 0


@pytest.mark.parametrize('listener', ["speaks='raw'", "workers='one'"])
@pytest.mark.parametrize('options', ['workers=2', 'workers=2, reload=True'])
def test_several_workers_need_a_listener_they_share(tmp_path, child_env, listener, options):
    run = f"""
    @app.raw_handler('raw', port=0)
    async def raw(reader, writer, ctx): pass
    app.run(listeners=[Listener(Tcp({free_port()}, '127.0.0.1'), {listener})], {options})"""
    with Program(tmp_path, child_env, run) as program:
        assert program.process.wait(10) not in (0, None)
        assert 'workers=1' in program.log.splitlines()[-1]
        assert not (tmp_path / 'starts').exists()


def test_a_killed_worker_has_ended_when_the_stop_does(tmp_path, child_env):
    run = f"""
    from blackbull.server.multiworker import MultiWorkerServer
    from blackbull.protocol.rsock import create_configured_sockets
    from blackbull.env import get_settings
    listener = Listener(Tcp({free_port()}, '127.0.0.1'))
    MultiWorkerServer(app, [(listener, create_configured_sockets(
        listener.where.port, get_settings(), reuseport=False, host='127.0.0.1'))], None,
        workers=2, shutdown_timeout=0.3).run()"""
    with Program(tmp_path, child_env, run, 'time.sleep(60)', without=['database']) as program:
        program.until(lambda: (tmp_path / 'starts').exists() and len(program.starts) == 2)
        program.process.send_signal(signal.SIGTERM)
        program.process.wait(10)
        assert 'exit -9' in program.log
        assert 'did not stop before the deadline' not in program.log
