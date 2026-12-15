"""The cloud jobs' local decisions: what they refuse, what they deploy, how long they wait."""
from __future__ import annotations

import json
import os
import re
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture()
def repo(tmp_path: Path) -> Path:
    """Three commits, each changing blackbull/ and bench/, so refs resolve
    without this repository's history (CI checks out one commit)."""
    git = ['git', '-c', 'user.email=f@example.invalid', '-c', 'user.name=f', '-C', str(tmp_path)]
    subprocess.run(['git', 'init', '-q', str(tmp_path)], check=True)
    for i in range(3):
        for part in ('blackbull', 'bench'):
            (tmp_path / part).mkdir(exist_ok=True)
            (tmp_path / part / 'x.py').write_text(f'X = {i}\n')
        subprocess.run([*git, 'add', '-A'], check=True)
        subprocess.run([*git, 'commit', '-qm', str(i)], check=True)
    return tmp_path


def _ab(repo: Path, script: str, **env: str) -> subprocess.CompletedProcess[str]:
    base = {k: v for k, v in os.environ.items()
            if not k.startswith(('REF_', 'ROUNDS', 'URL_PATH', 'H2_', 'WS_', 'PHASES', 'DURATION'))}
    job = ROOT / 'bench/cloud/jobs/ab.sh'
    return subprocess.run(
        ['bash', '-c', f'source {job} && job_preflight && {script}'],
        cwd=repo, env={**base, **env}, capture_output=True, text=True, timeout=30)


def test_the_documented_instance_type_is_the_default():
    doc = (ROOT / 'bench/ab/AB-HIGH-PRECISION.md').read_text()
    config = (ROOT / 'bench/cloud/config.sh').read_text()

    documented = set(re.findall(r'\bm7a\.\w+', doc))
    default = re.search(r': "\$\{INSTANCE_TYPE:=([\w.]+)\}"', config)[1]
    assert documented == {default}


def test_the_ab_job_deploys_git_and_resolves_refs_to_commits(repo):
    done = _ab(repo, 'echo "$JOB_DEPLOY_GIT $REF_BASE $REF_TREAT"', REF_BASE='HEAD~1', REF_TREAT='HEAD')
    assert done.returncode == 0, done.stderr

    deploy, base, treat = done.stdout.split()
    assert deploy == '1'
    assert re.fullmatch('[0-9a-f]{40}', base) and re.fullmatch('[0-9a-f]{40}', treat)


def test_the_ab_job_refuses_a_treatment_that_is_not_the_deployed_tree(repo):
    done = _ab(repo, 'true', REF_BASE='HEAD~2', REF_TREAT='HEAD~1', PATHSPEC='bench/')

    assert done.returncode != 0
    assert 'REF_TREAT' in done.stderr


def test_the_ab_wait_limit_grows_with_the_measurement(repo):
    def wait(**env: str) -> int:
        done = _ab(repo, 'echo "$JOB_WAIT_SECONDS"', REF_BASE='HEAD~1', REF_TREAT='HEAD', **env)
        assert done.returncode == 0, done.stderr
        return int(done.stdout)

    one_lane = wait(ROUNDS='8')
    assert wait(ROUNDS='24') > 2.5 * one_lane - 1200
    assert wait(ROUNDS='8', URL_PATHS='/conn,/plaintext', H2_PROFILES='/1kb') > 2 * one_lane - 1200
    # 8 rounds × 2 phases × 4 runs × (15 s + 5 s warm-up) is 21 minutes of wrk alone.
    assert one_lane > 21 * 60


def test_the_ab_runner_hands_the_h2_lanes_a_request_body(repo):
    done = _ab(repo, 'job_runner', REF_BASE='HEAD~1', REF_TREAT='HEAD', H2_PROFILES='/plaintext',
               H2_DATA='bench/ab/grpc/unary.bin', REMOTE_REPO='/r', REMOTE_RUN='/run')
    assert done.returncode == 0, done.stderr

    assert 'export H2_DATA=bench/ab/grpc/unary.bin' in done.stdout.splitlines()


def test_the_ab_runner_drives_one_gcannon_ws_lane_per_connection_count(repo):
    done = _ab(repo, 'job_runner', REF_BASE='HEAD~1', REF_TREAT='HEAD', URL_PATHS='',
               WS_CONNS='256,1024', WS_PATH='/ws-object', REMOTE_REPO='/r', REMOTE_RUN='/run')
    assert done.returncode == 0, done.stderr

    runs = [line for line in done.stdout.splitlines() if 'ab_commit_ws.sh' in line]
    assert len(runs) == 2
    for conns, run in zip(('256', '1024'), runs):
        assert f'BENCH_RUN_DIR=/run/ws-c{conns} ' in run
        assert f'WS_CONNS={conns} ' in run and 'WS_TOOL=gcannon ' in run
    assert 'export WS_PATH=/ws-object' in done.stdout.splitlines()
    assert 'ab_commit.sh' not in done.stdout


def test_the_ab_wait_limit_counts_the_ws_lanes(repo):
    def wait(**env: str) -> int:
        done = _ab(repo, 'echo "$JOB_WAIT_SECONDS"', REF_BASE='HEAD~1', REF_TREAT='HEAD', **env)
        assert done.returncode == 0, done.stderr
        return int(done.stdout)

    assert wait(URL_PATHS='', WS_CONNS='256,1024') > 2 * wait(URL_PATHS='', WS_CONNS='256') - 1200


def test_the_httparena_runner_pulls_back_only_the_results(tmp_path):
    """The HttpArena clone also carries the upstream site's logs (hundreds of MB)."""
    home, repo, run = tmp_path / 'home', tmp_path / 'repo', tmp_path / 'run'
    arena = home / 'HttpArena'
    for path, text in {'results/baseline/512/blackbull.json': '{"rps": 1}',
                       'site/static/logs/baseline/512/peer.log': 'x',
                       'frameworks/blackbull/meta.json': '{}'}.items():
        (arena / path).parent.mkdir(parents=True, exist_ok=True)
        (arena / path).write_text(text)
    (repo / 'bench/httparena').mkdir(parents=True)
    (repo / 'bench/httparena/run_httparena.sh').write_text('exit 0\n')
    run.mkdir()
    job = ROOT / 'bench/cloud/jobs/httparena.sh'
    env = {**os.environ, 'HOME': str(home), 'REMOTE_REPO': str(repo), 'REMOTE_RUN': str(run),
           'FRAMEWORKS': 'blackbull', 'PROFILES': 'baseline', 'SKIP_VALIDATE': '0'}
    runner = subprocess.run(['bash', '-c', f'source {job} && job_runner'], env=env,
                            capture_output=True, text=True, timeout=30, check=True).stdout
    done = subprocess.run(['bash', '-c', runner], env=env, capture_output=True, text=True, timeout=30)
    assert done.returncode == 0, done.stderr

    pulled = sorted(str(p.relative_to(run)) for p in run.rglob('*') if p.is_file())
    assert pulled == ['httparena-tree/frameworks/blackbull/meta.json',
                      'httparena-tree/results/baseline/512/blackbull.json']


def _httparena(script: str, **env: str) -> subprocess.CompletedProcess[str]:
    job = ROOT / 'bench/cloud/jobs/httparena.sh'
    return subprocess.run(['bash', '-c', f'source {job} && {script}'], cwd=ROOT,
                          env={**os.environ, 'PROFILES': 'baseline', **env},
                          capture_output=True, text=True, timeout=30)


def test_the_httparena_job_stages_a_build_with_its_own_app(tmp_path):
    """BB_APPS gives one build its own app.py; the others keep the tree's."""
    app = tmp_path / 'old_app.py'
    app.write_text('OLD = 1\n')
    stubs = ('_ssh() { :; }; ssh() { cat > /dev/null; }; '
             '_rsync() { echo "rsync $*"; }; HA_HOST=h; PYTHON_IMAGE=p; ')
    staged = {}
    for fw in ('blackbull-old', 'blackbull-new'):
        done = _httparena(f'{stubs} _stage_blackbull {fw} 0 "" w.whl',
                          BB_APPS=f'blackbull-old={app}')
        assert done.returncode == 0, done.stderr
        staged[fw] = done.stdout
    assert f'rsync {app} h:HttpArena/frameworks/blackbull-old/app.py' in staged['blackbull-old']
    assert 'old_app.py' not in staged['blackbull-new']


def test_the_httparena_job_refuses_a_missing_app(tmp_path):
    done = _httparena('job_preflight', BB_APPS=f'blackbull={tmp_path / "none.py"}')
    assert done.returncode != 0
    assert 'BB_APPS' in done.stderr


def _pinned() -> str:
    return (ROOT / 'bench/httparena/harness.ref').read_text().strip()


def test_the_httparena_clone_fetches_exactly_the_pinned_commit():
    stubs = '_ssh() { printf "%s\\n" "$1"; }; scp() { :; }; HA_HOST=h; '
    done = _httparena(f'{stubs} _clone_httparena')
    assert done.returncode == 0, done.stderr
    assert f'fetch -q --depth 1 https://github.com/MDA2AV/HttpArena.git {_pinned()}' in done.stdout
    assert 'git clone' not in done.stdout


def test_the_pinned_commit_is_recorded_and_a_run_may_override_it():
    show = 'job_preflight > /dev/null && printf "%s\\n" "${JOB_SETTINGS[@]}"'
    assert f'httparena_ref={_pinned()}' in _httparena(show).stdout.split()
    assert 'httparena_ref=abc123' in _httparena(show, HTTPARENA_REF='abc123').stdout.split()


def _collect(tmp_path, results: list[str], metas: dict[str, list[str]] | None = None,
             manifest: str | None = None) -> subprocess.CompletedProcess[str]:
    run = tmp_path / 'run'
    tree = run / 'httparena-tree'
    (run / 'logs').mkdir(parents=True)
    (run / 'manifest.json').write_text(manifest if manifest is not None else json.dumps(
        {'settings': {'frameworks': 'blackbull-a blackbull-b', 'profiles': 'baseline limited-conn'}}))
    for fw, tests in (metas or {}).items():
        (tree / 'frameworks' / fw).mkdir(parents=True)
        (tree / 'frameworks' / fw / 'meta.json').write_text(json.dumps({'tests': tests}))
    for rel in results:
        path = tree / 'results' / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({'rps': 1, 'framework': path.stem}))
    return _httparena('job_collect', LOCAL_RUN=str(run))


_EVERY = [f'{p}/{c}/{fw}.json' for p, c in (('baseline', 512), ('limited-conn', 4096))
          for fw in ('blackbull-a', 'blackbull-b')]


def test_a_run_with_every_result_is_complete(tmp_path):
    done = _collect(tmp_path, _EVERY)
    assert done.returncode == 0, done.stdout + done.stderr


def test_a_run_missing_any_framework_or_profile_result_is_not_complete(tmp_path):
    done = _collect(tmp_path, ['baseline/512/blackbull-a.json', 'baseline/512/blackbull-b.json',
                               'limited-conn/4096/blackbull-a.json'])
    assert done.returncode != 0
    assert 'blackbull-b / limited-conn' in done.stderr


def test_a_run_without_any_result_is_not_complete(tmp_path):
    done = _collect(tmp_path, [])
    assert done.returncode != 0


def test_a_profile_the_framework_does_not_subscribe_to_needs_no_result(tmp_path):
    """HttpArena skips it and writes nothing, as it does for a peer's missing profiles."""
    metas = {'blackbull-a': ['baseline', 'limited-conn'], 'blackbull-b': ['baseline']}
    done = _collect(tmp_path, _EVERY[:3], metas=metas)
    assert done.returncode == 0, done.stdout + done.stderr
    done = _collect(tmp_path / 'again', _EVERY[:2], metas=metas)
    assert done.returncode != 0
    assert 'blackbull-a / limited-conn' in done.stderr


def test_a_run_whose_manifest_cannot_name_the_requested_runs_is_not_complete(tmp_path):
    for i, manifest in enumerate(('not json', '{"settings": {}}')):
        done = _collect(tmp_path / str(i), _EVERY, manifest=manifest)
        assert done.returncode != 0, manifest


def _patch_cpuset(tmp_path, files: dict[str, str]) -> tuple[subprocess.CompletedProcess[str], Path]:
    arena = tmp_path / 'HttpArena'
    for rel, text in files.items():
        (arena / rel).parent.mkdir(parents=True, exist_ok=True)
        (arena / rel).write_text(text)
    done = subprocess.run(['bash', str(ROOT / 'bench/httparena/patch_cpuset.sh')],
                          env={**os.environ, 'HOME': str(tmp_path)},
                          capture_output=True, text=True, timeout=30)
    return done, arena


_REFERENCE_CPUSETS = {
    'scripts/lib/redis.sh': 'REDIS_CPUSET="${REDIS_CPUSET:-0,64}"\n',
    'scripts/lib/profiles.sh': 'DB_SERVER_CPUS="${DB_SERVER_CPUS:-0-15,64-79}"\n'
                               '    [baseline]="1|0|0-31,64-95|4096|"\n'
                               '    [json]="1|25|0-31,64-95|4096|json"\n',
    'scripts/lib/common.sh': 'if [ -z "${GCANNON_CPUS:-}" ]; then\n    GCANNON_CPUS="32-63,96-127"\nfi\n',
}


def test_patch_cpuset_maps_every_reference_cpuset_onto_this_box(tmp_path):
    done, arena = _patch_cpuset(tmp_path, _REFERENCE_CPUSETS)
    assert done.returncode == 0, done.stderr
    patched = {rel: (arena / rel).read_text() for rel in _REFERENCE_CPUSETS}
    assert '0,64' not in patched['scripts/lib/redis.sh']
    assert '0-31,64-95' not in patched['scripts/lib/profiles.sh']
    loadgen = done.stderr.split('load-gen=')[1].split()[0]
    gcannon = subprocess.run(['bash', '-c', f'source {arena}/scripts/lib/common.sh; echo "$GCANNON_CPUS"'],
                             capture_output=True, text=True, timeout=30, check=True).stdout.strip()
    assert gcannon == loadgen
    server = done.stderr.split('server=')[1].split()[0]
    db_server = subprocess.run(['bash', '-c', f'source {arena}/scripts/lib/profiles.sh; echo "$DB_SERVER_CPUS"'],
                               capture_output=True, text=True, timeout=30, check=True).stdout.strip()
    assert db_server == server

    again = subprocess.run(['bash', str(ROOT / 'bench/httparena/patch_cpuset.sh')],
                           env={**os.environ, 'HOME': str(tmp_path)},
                           capture_output=True, text=True, timeout=30)
    assert again.returncode == 0, again.stderr
    assert {rel: (arena / rel).read_text() for rel in _REFERENCE_CPUSETS} == patched


def test_patch_cpuset_fails_when_upstream_no_longer_has_a_cpuset_it_maps(tmp_path):
    done, _ = _patch_cpuset(tmp_path, {**_REFERENCE_CPUSETS,
                                       'scripts/lib/profiles.sh': '    [baseline]="1|0|8|4096|"\n'})
    assert done.returncode != 0
    assert 'profiles.sh' in done.stderr


def test_patch_cpuset_is_not_fooled_by_a_changed_table_that_mentions_this_box_cpus(tmp_path):
    first, _ = _patch_cpuset(tmp_path / 'a', _REFERENCE_CPUSETS)
    server = first.stderr.split('server=')[1].split()[0]
    changed = f'DB_SERVER_CPUS="${{DB_SERVER_CPUS:-0-15,64-79}}"\n# e.g. {server}\n    [baseline]="1|0|0-63|4096|"\n'
    done, _ = _patch_cpuset(tmp_path / 'b', {**_REFERENCE_CPUSETS, 'scripts/lib/profiles.sh': changed})
    assert done.returncode != 0
    assert 'profiles.sh' in done.stderr
