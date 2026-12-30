"""How a supervisor treats workers that do not start, do not stop, or have nothing to serve."""
from __future__ import annotations

import os
import signal
import sys
from pathlib import Path

import pytest

from tests.harness import Program, free_port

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


def _program(tmp_path: Path, env, run: str, port: int = 0,
             fail: str = "raise RuntimeError('no database')") -> Program:
    (tmp_path / 'program.py').write_text(_APP.format(run=run, fail=fail))
    return Program([sys.executable, 'program.py'], port, tmp_path, env({}))


def _starts(tmp_path: Path) -> list[float]:
    log = tmp_path / 'starts'
    return [float(line) for line in log.read_text().split()] if log.exists() else []


def _workers(program: Program, count: int) -> set[int]:
    """The *count* workers that answer, or an empty set."""
    answers = {answer for _ in range(20) if (answer := program.get('/pid'))}
    assert all(status == 200 for status, _ in answers)
    return {int(pid) for _, pid in answers} if len(answers) == count else set()


@pytest.mark.parametrize('fail', ["raise RuntimeError('no database')", 'os._exit(7)'])
@pytest.mark.parametrize('options', ['workers=2', 'workers=1, reload=True'])
def test_a_first_start_that_fails_ends_the_program(tmp_path, child_env, fail, options):
    port = free_port()
    (tmp_path / 'no-database').touch()
    with _program(tmp_path, child_env, f'app.run(port={port}, {options})', port, fail) as program:
        assert program.process.wait(30) not in (0, None)
        assert 'before it served' in program.log
        assert program.get('/pid') is None


def test_a_replacement_that_cannot_start_is_tried_less_and_less_often(tmp_path, child_env):
    port = free_port()
    with _program(tmp_path, child_env, f'app.run(port={port}, workers=2)', port) as program:
        victim, other = program.until(lambda: _workers(program, 2))
        (tmp_path / 'no-database').touch()
        os.kill(victim, signal.SIGKILL)
        first, second, third = program.until(lambda: len(_starts(tmp_path)) >= 5
                                             and _starts(tmp_path)[2:5])
        assert third - second > second - first + 0.5
        assert _workers(program, 1) == {other}
        (tmp_path / 'no-database').unlink()
        assert other in program.until(lambda: _workers(program, 2))
        program.process.send_signal(signal.SIGTERM)
        assert program.process.wait(30) == 0


def test_a_failing_fork_does_not_stop_the_other_workers(tmp_path, child_env):
    port = free_port()
    with _program(tmp_path, child_env, f'app.run(port={port}, workers=2)', port) as program:
        victim, other = program.until(lambda: _workers(program, 2))
        (tmp_path / 'no-fork').touch()
        os.kill(victim, signal.SIGKILL)
        assert other in program.until(lambda: victim not in (now := _workers(program, 2)) and now)
        assert not (tmp_path / 'no-fork').exists()
        program.process.send_signal(signal.SIGTERM)
        assert program.process.wait(30) == 0


@pytest.mark.parametrize('listener', ["speaks='raw'", "workers='one'"])
@pytest.mark.parametrize('options', ['workers=2', 'workers=2, reload=True'])
def test_several_workers_need_a_listener_they_share(tmp_path, child_env, listener, options):
    run = f"""
    @app.raw_handler('raw', port=0)
    async def raw(reader, writer, ctx): pass
    app.run(listeners=[Listener(Tcp({free_port()}, '127.0.0.1'), {listener})], {options})"""
    with _program(tmp_path, child_env, run) as program:
        assert program.process.wait(30) not in (0, None)
        assert 'workers=1' in program.log.splitlines()[-1]
        assert not _starts(tmp_path)


def test_a_killed_worker_has_ended_when_the_stop_does(tmp_path, child_env):
    run = f"""
    from blackbull.server.multiworker import MultiWorkerServer
    from blackbull.protocol.rsock import create_configured_sockets
    from blackbull.env import get_settings
    listener = Listener(Tcp({free_port()}, '127.0.0.1'))
    MultiWorkerServer(app, [(listener, create_configured_sockets(
        listener.where.port, get_settings(), reuseport=False, host='127.0.0.1'))], None,
        workers=2, shutdown_timeout=0.3).run()"""
    (tmp_path / 'no-database').touch()
    with _program(tmp_path, child_env, run, fail='time.sleep(60)') as program:
        program.until(lambda: len(_starts(tmp_path)) == 2)
        program.process.send_signal(signal.SIGTERM)
        program.process.wait(30)
        assert 'exit -9' in program.log
        assert 'did not stop before the deadline' not in program.log
