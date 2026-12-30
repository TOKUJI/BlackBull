"""bench/cloud/session.sh: one cloud session, provision to verified teardown.

The instance is a local directory: fake ssh runs the command locally, fake scp
and rsync copy files, and up/install/down are stubs that record their calls.
The session and its helpers are the real scripts.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]

CONFIG = r'''
CLOUD_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$CLOUD_DIR/../.." && pwd)"
STATE_DIR="$REPO_ROOT/bench/.state"
: "${STATE_FILE:=$STATE_DIR/aws}"
export STATE_FILE
SSH_USER=tester
SSH_OPTS=()
: "${REMOTE_REPO:?}"
INSTANCE_TYPE=test.large
AWS_BASE=(aws)
_bench_aws_check_env() { return 0; }
_bench_aws_load_state() { source "$STATE_FILE"; }
timeout() {
    if [[ "${@: -1}" == '> /dev/tcp/fake/22' ]]; then
        [[ "$FAKE_TCP22" == open ]]
    else
        command timeout "$@"
    fi
}
'''

UP = '''#!/usr/bin/env bash
echo up >> "$CALLS"; mkdir -p "$(dirname "$STATE_FILE")"
printf 'SERVER_PUBLIC_IP=fake\\nSERVER_INSTANCE_ID=i-fake\\nTOPO=single\\n' > "$STATE_FILE"
'''
INSTALL = ('#!/usr/bin/env bash\necho "install DEPLOY_GIT=${DEPLOY_GIT:-0}" >> "$CALLS"\n'
           '[ "${FAKE_INSTALL_FAILS:-0}" = 0 ]\n')
DOWN = '''#!/usr/bin/env bash
echo down >> "$CALLS"
[ "${FAKE_DOWN_FAILS:-0}" = 1 ] && exit 1
printf 'verified\\n' > "$STATE_FILE.clean"; rm -f "$STATE_FILE"
'''

JOB = r'''
job_preflight() {
    JOB_SETTINGS=(sleep="$FAKE_SLEEP" rc="$FAKE_RC")
    JOB_WAIT_SECONDS="${FAKE_WAIT:-20}"
    JOB_DEPLOY_GIT=0
}
job_setup() {
    [[ "${FAKE_HEARTBEAT_FAILS:-0}" == 1 ]] || return 0
    timeout 10 bash -c 'until [[ -s "$DIAG_DIR/probe-server.log" ]]; do sleep 0.05; done'
}
job_runner() {
    printf 'echo partial > %q\n' "$REMOTE_RUN/partial.txt"
    printf 'sleep %q\n' "$FAKE_SLEEP"
    printf 'echo done > %q\n' "$REMOTE_RUN/result.txt"
    printf 'exit %q\n' "$FAKE_RC"
}
job_collect() { [ -f "$LOCAL_RUN/result.txt" ]; }
'''

SSH = r'''#!/usr/bin/env bash
cmd="${@: -1}"
echo "$cmd" >> "$FAKE_SSH_LOG"
# The instance's fail-safe shutdown must never reach the test host.
[[ "$cmd" == *shutdown* ]] && exit 0
[[ "$cmd" == *diag-heartbeat* && "${FAKE_HEARTBEAT_FAILS:-0}" = 1 ]] && { echo 'debug1: fake verbose' >&2; exit 255; }
[[ "$cmd" == *journalctl* && "${FAKE_JOURNAL_FAILS:-0}" = 1 ]] && exit 255
[[ "$cmd" == *journalctl* ]] && { echo journal-line; exec -a "fake-journal-$FAKE_TAG" sleep 30; }
if [[ "$cmd" == *": remote-ready"* ]]; then
    if [ -f "$FAKE_READY_FAILURES" ]; then
        n=$(cat "$FAKE_READY_FAILURES")
        if [ "$n" -gt 0 ]; then echo $((n - 1)) > "$FAKE_READY_FAILURES"; exit 255; fi
    fi
    # Never the test host's own cloud-init.
    echo "${FAKE_CLOUD_INIT_STATUS:-0}"; exit 0
fi
if [[ "$cmd" == *": remote-state"* && -f "$FAKE_SSH_FAILURES" ]]; then
    n=$(cat "$FAKE_SSH_FAILURES")
    if [ "$n" -gt 0 ]; then echo $((n - 1)) > "$FAKE_SSH_FAILURES"; exit 255; fi
fi
exec bash -c "$cmd"
'''
AWS = r'''#!/usr/bin/env bash
for a; do case "$a" in get-console-output|describe-instance-status) echo "aws $a" >> "$CALLS" ;; esac; done
case "$*" in
    *get-console-output*) echo '{"Output": "console-boot-log"}' ;;
    *) echo '{"InstanceStatuses": []}' ;;
esac
'''
SCP = r'''#!/usr/bin/env bash
src="${@: -2:1}"; dest="${@: -1}"
cp "${src#*@fake:}" "${dest#*@fake:}"
'''
RSYNC = r'''#!/usr/bin/env bash
args=()
while (( $# )); do
    case "$1" in -e) shift 2; continue ;; esac
    args+=("${1#*@fake:}"); shift
done
exec /usr/bin/rsync "${args[@]}"
'''


def _exe(path: Path, text: str) -> None:
    path.write_text(text)
    path.chmod(0o755)


@pytest.fixture()
def cloud(tmp_path: Path):
    repo, remote, bindir = tmp_path / 'repo', tmp_path / 'remote', tmp_path / 'bin'
    for part in ('bench/lib', 'bench/cloud'):
        shutil.copytree(ROOT / part, repo / part, ignore=shutil.ignore_patterns('__pycache__'))
    cloud_dir = repo / 'bench/cloud'
    (cloud_dir / 'config.sh').write_text(CONFIG)
    _exe(cloud_dir / 'up.sh', UP)
    _exe(cloud_dir / 'install.sh', INSTALL)
    _exe(cloud_dir / 'down.sh', DOWN)
    (cloud_dir / 'jobs/fake.sh').write_text(JOB)
    shutil.copytree(ROOT / 'bench/lib', remote / 'bench/lib')
    bindir.mkdir()
    _exe(bindir / 'ssh', SSH)
    _exe(bindir / 'scp', SCP)
    _exe(bindir / 'rsync', RSYNC)
    _exe(bindir / 'aws', AWS)
    subprocess.run(['git', 'init', '-q', str(repo)], check=True)
    env = {k: v for k, v in os.environ.items() if not k.startswith('BENCH_')}
    env.update({
        'PATH': f'{bindir}:{env["PATH"]}', 'REMOTE_REPO': str(remote),
        'CALLS': str(tmp_path / 'calls'), 'FAKE_SSH_LOG': str(tmp_path / 'ssh.log'),
        'FAKE_SSH_FAILURES': str(tmp_path / 'ssh-failures'),
        'FAKE_READY_FAILURES': str(tmp_path / 'ready-failures'), 'FAKE_TAG': str(tmp_path),
        'CLOUD_POLL_INTERVAL': '0.2', 'CLOUD_DIAG_INTERVAL': '0.1', 'CLOUD_READY_RETRY': '0.1',
        'FAKE_SLEEP': '0', 'FAKE_RC': '0',
    })
    return repo, env, tmp_path


def _session(cloud, *args: str, **env: str) -> subprocess.CompletedProcess[str]:
    repo, base, _ = cloud
    return subprocess.run(['bash', 'bench/cloud/session.sh', 'fake', *args], cwd=repo,
                          env={**base, **env}, capture_output=True, text=True, timeout=60)


def _calls(cloud) -> list[str]:
    path = cloud[2] / 'calls'
    return path.read_text().split('\n')[:-1] if path.exists() else []


def _run_dir(cloud) -> Path:
    run, = (cloud[0] / 'bench/results/cloud_fake').iterdir()
    return run


def _leftovers(cloud) -> list[str]:
    tag = str(cloud[2])
    args = subprocess.run(['ps', '-eww', '-o', 'args'], capture_output=True, text=True).stdout
    return [line for line in args.splitlines()
            if tag in line and ('diag.sh' in line or 'fake-journal' in line)]


def test_a_completed_session_pulls_its_results_and_proves_teardown(cloud):
    done = _session(cloud)
    assert done.returncode == 0, done.stdout + done.stderr

    run = _run_dir(cloud)
    assert (run / 'result.txt').read_text() == 'done\n'
    assert json.loads((run / 'complete.json').read_text())['teardown_verified'] is True
    assert _calls(cloud) == ['up', 'install DEPLOY_GIT=0', 'down']
    assert not (cloud[0] / 'bench/.state/aws').exists()


def test_transient_ssh_failures_while_polling_do_not_end_the_session(cloud):
    (cloud[2] / 'ssh-failures').write_text('4')
    done = _session(cloud, FAKE_SLEEP='1')

    assert done.returncode == 0, done.stdout + done.stderr
    assert (_run_dir(cloud) / 'result.txt').exists()


def test_a_failed_runner_still_pulls_partial_results_then_tears_down(cloud):
    done = _session(cloud, FAKE_RC='7')

    assert done.returncode == 1
    run = _run_dir(cloud)
    assert (run / 'partial.txt').exists()
    assert not (run / 'complete.json').exists()
    assert _calls(cloud)[-1] == 'down'


def test_a_run_still_measuring_at_the_limit_keeps_the_instance_and_can_be_finished(cloud):
    done = _session(cloud, FAKE_SLEEP='4', FAKE_WAIT='1')

    assert done.returncode == 2, done.stdout + done.stderr
    assert 'down' not in _calls(cloud)
    assert (_run_dir(cloud) / 'partial.txt').exists()
    assert 'session.sh fake finish' in done.stdout
    assert (cloud[0] / 'bench/.state/aws').exists()

    time.sleep(4)
    finished = _session(cloud, 'finish')
    assert finished.returncode == 0, finished.stdout + finished.stderr
    assert (_run_dir(cloud) / 'result.txt').exists()
    assert _calls(cloud)[-1] == 'down'


def test_an_unverified_teardown_is_not_reported_complete(cloud):
    done = _session(cloud, FAKE_DOWN_FAILS='1')

    assert done.returncode != 0
    assert not (_run_dir(cloud) / 'complete.json').exists()


def test_an_existing_harness_state_is_never_overwritten(cloud):
    state = cloud[0] / 'bench/.state/aws'
    state.parent.mkdir(parents=True)
    state.write_text('SERVER_PUBLIC_IP=other\n')
    done = _session(cloud)

    assert done.returncode != 0
    assert _calls(cloud) == []
    assert state.read_text() == 'SERVER_PUBLIC_IP=other\n'


def test_the_instance_shuts_itself_down_after_the_session_could_have_ended(cloud):
    _session(cloud, FAKE_WAIT='3600')
    arm = next(line for line in (cloud[2] / 'ssh.log').read_text().splitlines()
               if 'shutdown -h' in line)

    minutes = int(arm.split('shutdown -h +')[1].split()[0])
    assert minutes > 60


def test_git_history_deploys_from_a_worktree(tmp_path):
    main, wt, remote, bindir = (tmp_path / n for n in ('main', 'wt', 'remote', 'bin'))
    bindir.mkdir()
    _exe(bindir / 'ssh', SSH)
    _exe(bindir / 'scp', SCP)
    git = ['git', '-c', 'user.email=f@example.invalid', '-c', 'user.name=f']
    subprocess.run(['git', 'init', '-q', str(main)], check=True)
    for i in (1, 2):
        (main / 'f.txt').write_text(f'{i}\n')
        subprocess.run([*git, '-C', str(main), 'add', '-A'], check=True)
        subprocess.run([*git, '-C', str(main), 'commit', '-qm', str(i)], check=True)
    subprocess.run(['git', '-C', str(main), 'worktree', 'add', '-q', '-b', 'w', str(wt)], check=True)
    shutil.copytree(wt, remote, ignore=shutil.ignore_patterns('.git'))
    env = {**os.environ, 'PATH': f'{bindir}:{os.environ["PATH"]}',
           'FAKE_SSH_LOG': str(tmp_path / 'ssh.log'), 'FAKE_SSH_FAILURES': str(tmp_path / 'none')}
    script = (f'SSH_OPTS=(); REMOTE_REPO={remote}; REPO_ROOT={wt}; '
              f'source {ROOT}/bench/cloud/remote.sh && remote_deploy_git tester@fake')

    done = subprocess.run(['bash', '-c', script], cwd=wt, env=env, capture_output=True,
                          text=True, timeout=60)
    assert done.returncode == 0, done.stdout + done.stderr

    head = subprocess.run(['git', '-C', str(wt), 'rev-parse', 'HEAD'], capture_output=True,
                          text=True, check=True).stdout.strip()
    rgit = ['git', '-C', str(remote)]
    assert subprocess.run([*rgit, 'rev-parse', 'HEAD'], capture_output=True,
                          text=True).stdout.strip() == head
    assert subprocess.run([*rgit, 'cat-file', '-e', 'HEAD~1^{commit}']).returncode == 0
    assert subprocess.run([*rgit, 'status', '--porcelain'], capture_output=True,
                          text=True).stdout == ''


def test_a_session_failing_before_launch_tears_down_and_leaves_no_session(cloud):
    done = _session(cloud, FAKE_INSTALL_FAILS='1')

    assert done.returncode != 0
    assert _calls(cloud)[-1] == 'down'
    assert not (cloud[0] / 'bench/.state/aws').exists()
    assert not (cloud[0] / 'bench/.state/session').exists()


def test_a_session_failing_after_launch_keeps_the_console_and_status_before_teardown(cloud):
    done = _session(cloud, FAKE_INSTALL_FAILS='1')

    assert done.returncode != 0
    assert _calls(cloud)[-3:] == ['aws get-console-output', 'aws describe-instance-status', 'down']
    diag = _run_dir(cloud) / 'diag'
    assert (diag / 'console-server.txt').read_text() == 'console-boot-log\n'
    assert json.loads((diag / 'instance-status.json').read_text()) == {'InstanceStatuses': []}


def test_a_session_records_reachability_and_the_journal_and_leaves_no_watcher(cloud):
    done = _session(cloud, FAKE_SLEEP='1')
    assert done.returncode == 0, done.stdout + done.stderr

    diag = _run_dir(cloud) / 'diag'
    probes = (diag / 'probe-server.log').read_text().splitlines()
    assert any(' ssh=ok uptime=' in line and 'cloud-init=' in line for line in probes), probes
    assert 'journal-line' in (diag / 'journal-server.log').read_text()
    first = next(c for c in (cloud[2] / 'ssh.log').read_text().splitlines() if 'journalctl' in c)
    assert '-b' in first.split() and '--no-tail' in first.split(), first


def test_the_journal_asks_for_boot_history_until_it_has_received_some(cloud):
    done = _session(cloud, FAKE_SLEEP='1', FAKE_JOURNAL_FAILS='1', CLOUD_DIAG_RETRY='0.1')
    assert done.returncode == 0, done.stdout + done.stderr

    asked = [c for c in (cloud[2] / 'ssh.log').read_text().splitlines() if 'journalctl' in c]
    assert len(asked) > 1 and all('--no-tail' in c for c in asked), asked
    assert _leftovers(cloud) == []


def test_a_failed_session_leaves_no_watcher(cloud):
    done = _session(cloud, FAKE_INSTALL_FAILS='1')

    assert done.returncode != 0
    assert _leftovers(cloud) == []


def test_setup_waits_for_first_boot_and_survives_transient_ssh_failures(cloud):
    (cloud[2] / 'ready-failures').write_text('2')
    done = _session(cloud)

    assert done.returncode == 0, done.stdout + done.stderr
    ready = [c for c in (cloud[2] / 'ssh.log').read_text().splitlines() if ': remote-ready' in c]
    assert len(ready) == 3
    assert 'cloud-init status --wait' in ready[0]


def test_an_instance_that_never_becomes_ready_ends_the_session_with_teardown(cloud):
    (cloud[2] / 'ready-failures').write_text('1000')
    done = _session(cloud, CLOUD_READY_SECONDS='1')

    assert done.returncode != 0
    assert 'install DEPLOY_GIT=0' not in _calls(cloud)
    assert _calls(cloud)[-1] == 'down'


def test_a_refused_connect_is_attempted_more_than_once(tmp_path):
    import socket
    with socket.socket() as s:
        s.bind(('127.0.0.1', 0))
        port = s.getsockname()[1]
    script = (f'source {ROOT}/bench/cloud/config.sh; '
              f'ssh "${{SSH_OPTS[@]}}" -v -p {port} tester@127.0.0.1 true')
    done = subprocess.run(['bash', '-c', script], capture_output=True, text=True, timeout=60,
                          env={**os.environ, 'KNOWN_HOSTS_FILE': str(tmp_path / 'kh')})

    assert done.returncode == 255
    assert done.stderr.count('Connecting to 127.0.0.1') > 1, done.stderr


@pytest.mark.parametrize('tcp22', ['open', 'closed'])
def test_a_failed_heartbeat_records_port_22_and_the_verbose_client_log(cloud, tcp22):
    done = _session(cloud, FAKE_HEARTBEAT_FAILS='1', FAKE_TCP22=tcp22)
    assert done.returncode == 0, done.stdout + done.stderr

    diag = _run_dir(cloud) / 'diag'
    probes = (diag / 'probe-server.log').read_text().splitlines()
    assert probes and all(line.endswith(f' ssh=failed tcp22={tcp22}') for line in probes), probes
    assert 'debug1: fake verbose' in (diag / 'ssh-verbose-server.log').read_text()


def test_watchers_end_when_the_session_is_killed_without_its_trap(cloud):
    repo, base, _ = cloud
    out = cloud[2] / 'session.out'
    with out.open('w') as sink:
        session = subprocess.Popen(['bash', 'bench/cloud/session.sh', 'fake'], cwd=repo,
                                   env={**base, 'FAKE_SLEEP': '8'}, stdout=sink, stderr=sink)
    try:
        deadline = time.monotonic() + 20
        while not _leftovers(cloud) and time.monotonic() < deadline:
            time.sleep(0.1)
        assert _leftovers(cloud), out.read_text()
        session.kill()
        session.wait(10)
        deadline = time.monotonic() + 10
        while _leftovers(cloud) and time.monotonic() < deadline:
            time.sleep(0.2)
        assert _leftovers(cloud) == []
    finally:
        session.kill()


def test_cloud_init_still_running_at_the_limit_ends_the_session_before_setup(cloud):
    done = _session(cloud, FAKE_CLOUD_INIT_STATUS='124')

    assert done.returncode != 0
    assert 'install DEPLOY_GIT=0' not in _calls(cloud)
    assert _calls(cloud)[-1] == 'down'


def test_the_cloud_init_wait_gets_only_what_is_left_of_the_readiness_budget(cloud):
    (cloud[2] / 'ready-failures').write_text('2')
    done = _session(cloud, CLOUD_READY_SECONDS='100', CLOUD_READY_RETRY='2')
    assert done.returncode == 0, done.stdout + done.stderr

    ready = [c for c in (cloud[2] / 'ssh.log').read_text().splitlines() if ': remote-ready' in c]
    budget = int(ready[-1].split('timeout ')[1].split()[0])
    # Four seconds passed; the slack absorbs a wall-clock step back.
    assert budget <= 98, ready


_CLOCK_SSH = r'''#!/usr/bin/env bash
cmd="${@: -1}"
echo "$cmd" >> "$SSH_LOG"
n=$(cat "$SSH_FAILURES"); echo $((n - 1)) > "$SSH_FAILURES"
[[ "$cmd" == *": remote-ready"* ]] && { [ "$n" -le 0 ] || exit 255; echo 0; exit 0; }
[ "$n" -le 0 ] && echo 'done 0' || echo running
'''


def _with_clock_step(tmp_path, step: int, call: str, failures: int) -> tuple[int, list[str]]:
    """Run CALL with every pause moving bash's wall-clock SECONDS by STEP."""
    bin_dir = tmp_path / 'bin'
    bin_dir.mkdir()
    (bin_dir / 'ssh').write_text(_CLOCK_SSH)
    (bin_dir / 'ssh').chmod(0o755)
    (tmp_path / 'failures').write_text(str(failures))
    script = (f'SSH_OPTS=(); source {ROOT}/bench/cloud/remote.sh\n'
              f'sleep() {{ SECONDS=$((SECONDS + {step})); }}\n{call}')
    done = subprocess.run(['bash', '-c', script], capture_output=True, text=True, timeout=30, env={
        **os.environ, 'PATH': f'{bin_dir}:{os.environ["PATH"]}', 'REMOTE_REPO': '/r',
        'SSH_LOG': str(tmp_path / 'ssh.log'), 'SSH_FAILURES': str(tmp_path / 'failures'),
        'CLOUD_READY_SECONDS': '100', 'CLOUD_READY_RETRY': '0', 'CLOUD_POLL_INTERVAL': '0'})
    return done.returncode, (tmp_path / 'ssh.log').read_text().splitlines()


def test_a_wall_clock_step_back_does_not_extend_the_readiness_budget(tmp_path):
    rc, calls = _with_clock_step(tmp_path, -30, 'remote_ready host', failures=2)
    assert rc == 0
    budgets = [int(c.split('timeout ')[1].split()[0]) for c in calls if ': remote-ready' in c]
    assert len(budgets) == 3 and max(budgets) <= 100, budgets


def test_a_wall_clock_step_forward_does_not_end_the_wait_early(tmp_path):
    rc, calls = _with_clock_step(tmp_path, 1000, 'remote_wait host run 100', failures=2)
    assert rc == 0, calls
