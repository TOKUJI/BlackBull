"""What a program under reload starts with: its environment, its standard input, its watcher."""
from __future__ import annotations

import os
import sys
import time
from pathlib import Path

import pytest

from tests.harness import Program, free_port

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


def _program(cwd: Path, env, how: str, *options: str) -> Program:
    port = free_port()
    (cwd / 'program.py').write_text(_APP)
    (cwd / '.env').write_text('MY_NAME=old')
    (cwd / 'c.toml').write_text('[server]\nkeep_alive_timeout = 7\n')
    return Program(
        [sys.executable, 'program.py', str(port)] if how == 'python program.py' else
        ['blackbull', 'program:app', '--bind', f'127.0.0.1:{port}', '--reload',
         '--config', 'c.toml', *options],
        port, cwd, env({'WATCHFILES_FORCE_POLLING': '1', 'WATCHFILES_POLL_DELAY_MS': '100'}))


def _reload(program: Program, script: Path, version: int) -> None:
    stamp = script.stat().st_mtime_ns + 2_000_000_000      # a clock step hides no save
    script.write_text(script.read_text().replace(f'VERSION = {version - 1}', f'VERSION = {version}'))
    os.utime(script, ns=(stamp, stamp))
    _answers(program, '/version', str(version))


def _answers(program: Program, path: str, text: str) -> None:
    """For a moment after a reload the previous worker still answers too."""
    program.until(lambda: program.get(path) == (200, text.encode()))


@pytest.mark.parametrize('how,timeouts', [('python program.py', (5, 5)), ('blackbull', (7, 9))])
def test_the_new_code_starts_with_the_environment_the_program_had(tmp_path, child_env, how, timeouts):
    with _program(tmp_path, child_env, how) as program:
        _answers(program, '/', f'1 old {timeouts[0]} x')
        (tmp_path / '.env').write_text('MY_NAME=new')
        (tmp_path / 'c.toml').write_text('[server]\nkeep_alive_timeout = 9\n')
        _reload(program, tmp_path / 'program.py', 2)
        _reload(program, tmp_path / 'program.py', 3)
        _answers(program, '/', f'3 new {timeouts[1]} x')


@pytest.mark.parametrize('path,typed,answer', [
    ('/input', b'typed\n', 'typed'),
    pytest.param('/breakpoint', b'c\n', 'went on', marks=pytest.mark.no_audit(
        reason='The audit and the debugger both need the monitoring tool of the child.'))])
def test_a_handler_reads_the_terminal_under_reload(tmp_path, child_env, path, typed, answer):
    with _program(tmp_path, child_env, 'python program.py') as program:
        for version in (1, 2):
            if version == 1:
                _answers(program, '/version', '1')
            else:
                _reload(program, tmp_path / 'program.py', version)
            time.sleep(0.5)                         # the previous worker has let go of it
            program.process.stdin.write(typed)
            program.process.stdin.flush()
            _answers(program, path, answer)


def test_a_reload_path_that_does_not_exist_is_refused(tmp_path, child_env):
    with _program(tmp_path, child_env, 'blackbull', '--reload-path', '.',
                  '--reload-path', 'nosuch') as program:
        assert program.process.wait(10) == 1
        assert 'nosuch' in program.log.splitlines()[-1]
        assert 'Traceback' not in program.log


def test_a_folder_that_cannot_be_watched_is_refused(tmp_path, child_env):
    (tmp_path / 'n' / 'm').mkdir(parents=True)
    (tmp_path / 'n' / 'm' / 'up').symlink_to('..')
    with _program(tmp_path, child_env, 'blackbull') as program:
        assert program.process.wait(10) == 1
        assert 'cannot watch' in program.log.splitlines()[-1]
        assert 'Traceback' not in program.log
