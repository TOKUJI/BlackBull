"""What a program under reload starts with: its environment, its standard input, its watcher."""
from __future__ import annotations

import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from tests.harness import free_port
from tests.integration.test_multiworker_exit_code import _get

pytestmark = pytest.mark.integration

_APP = '''
import os
for line in open('.env'):                       # as load_dotenv() does
    os.environ.setdefault(*line.strip().split('='))
os.environ['MY_LIST'] = os.environ.get('MY_LIST', '') + 'x'

from blackbull import BlackBull
from blackbull.env import get_settings

VERSION = 1
app = BlackBull()


@app.route(path='/')
async def state():
    return f"{VERSION} {os.environ['MY_NAME']} {get_settings().keep_alive_timeout:g} {os.environ['MY_LIST']}"


@app.route(path='/version')
async def version():
    return str(VERSION)


@app.route(path='/input')
async def read():
    return input()


@app.route(path='/breakpoint')
async def stop():
    breakpoint()
    return 'went on'


if __name__ == '__main__':
    import sys
    app.run(port=int(sys.argv[1]), reload=True)
'''


class Program:
    def __init__(self, cwd: Path, env, how: str, *options: str):
        self.port, self.cwd = free_port(), cwd
        (cwd / 'program.py').write_text(_APP)
        self.write('.env', 'MY_NAME=old')
        self.write('c.toml', '[server]\nkeep_alive_timeout = 7\n')
        command = ([sys.executable, 'program.py', str(self.port)] if how == 'python program.py' else
                   ['blackbull', 'program:app', '--bind', f'127.0.0.1:{self.port}', '--reload',
                    '--config', 'c.toml', *options])
        with open(cwd / 'log', 'w') as log:
            self.process = subprocess.Popen(
                command, cwd=cwd, stdin=subprocess.PIPE, stdout=log, stderr=subprocess.STDOUT,
                env=env({'WATCHFILES_FORCE_POLLING': '1', 'WATCHFILES_POLL_DELAY_MS': '100'}))

    def __enter__(self):
        return self

    def __exit__(self, *_):
        if self.process.poll() is None:
            self.process.send_signal(signal.SIGTERM)
        try:
            self.process.wait(10)
        except subprocess.TimeoutExpired:
            self.process.kill()
            self.process.wait(5)
            raise
        finally:
            self.process.stdin.close()

    def write(self, name: str, text: str) -> None:
        (self.cwd / name).write_text(text)

    @property
    def log(self) -> str:
        return (self.cwd / 'log').read_text()

    def get(self, path: str) -> str:
        return (_get(self.port, path) or b'').decode()

    def until(self, path: str, answer: str) -> None:
        """For a moment after a reload the previous worker still answers too."""
        deadline = time.monotonic() + 20
        while (got := self.get(path)) != answer:
            assert time.monotonic() < deadline, f'{got!r} for {path}\n{self.log[-3000:]}'
            time.sleep(0.05)

    def reload(self, version: int) -> None:
        script = self.cwd / 'program.py'
        stamp = script.stat().st_mtime_ns + 2_000_000_000      # a clock step hides no save
        script.write_text(script.read_text().replace(f'VERSION = {version - 1}', f'VERSION = {version}'))
        os.utime(script, ns=(stamp, stamp))
        self.until('/version', str(version))


@pytest.mark.parametrize('how,timeouts', [('python program.py', (5, 5)), ('blackbull', (7, 9))])
def test_the_new_code_starts_with_the_environment_the_program_had(tmp_path, child_env, how, timeouts):
    with Program(tmp_path, child_env, how) as program:
        program.until('/', f'1 old {timeouts[0]} x')
        program.write('.env', 'MY_NAME=new')
        program.write('c.toml', '[server]\nkeep_alive_timeout = 9\n')
        program.reload(2)
        program.reload(3)
        program.until('/', f'3 new {timeouts[1]} x')


@pytest.mark.parametrize('path,typed,answer', [
    ('/input', b'typed\n', 'typed'), ('/breakpoint', b'c\n', 'went on')])
def test_a_handler_reads_the_terminal_under_reload(tmp_path, child_env, path, typed, answer):
    with Program(tmp_path, child_env, 'python program.py') as program:
        for version in (1, 2):
            program.until('/version', '1') if version == 1 else program.reload(version)
            time.sleep(0.5)                         # the previous worker has let go of it
            program.process.stdin.write(typed)
            program.process.stdin.flush()
            program.until(path, answer)


def test_a_reload_path_that_does_not_exist_is_refused(tmp_path, child_env):
    with Program(tmp_path, child_env, 'blackbull', '--reload-path', '.',
                 '--reload-path', 'nosuch') as program:
        assert program.process.wait(10) == 1
        assert 'nosuch' in program.log.splitlines()[-1]
        assert 'Traceback' not in program.log


def test_a_folder_that_cannot_be_watched_is_refused(tmp_path, child_env):
    (tmp_path / 'n' / 'm').mkdir(parents=True)
    (tmp_path / 'n' / 'm' / 'up').symlink_to('..')
    with Program(tmp_path, child_env, 'blackbull') as program:
        assert program.process.wait(10) == 1
        assert 'cannot watch' in program.log.splitlines()[-1]
        assert 'Traceback' not in program.log
