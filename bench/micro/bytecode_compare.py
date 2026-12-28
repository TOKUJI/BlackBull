"""Compare executed BlackBull instructions for isolated, repeatable application calls."""
import argparse
import asyncio
from collections import Counter
import dis
import io
import json
import os
from pathlib import Path
import runpy
import shutil
import subprocess
import sys
import tarfile

from websocket_client import ROOT, load, proof

sys.path.insert(0, str(ROOT))
from bench.lib.results import run_dir


def snapshot(ref, dest):
    if Path(ref).is_dir():
        src = Path(ref).resolve()
        shutil.copytree(src / 'blackbull', dest / 'blackbull',
                        ignore=shutil.ignore_patterns('__pycache__', '*.pyc'))
        return str(src)
    sha = subprocess.check_output(
        ['git', 'rev-parse', '--verify', '--end-of-options', ref + '^{commit}'],
        cwd=ROOT, text=True, timeout=10).strip()
    archive = subprocess.check_output(['git', 'archive', sha, 'blackbull'], cwd=ROOT, timeout=30)
    with tarfile.open(fileobj=io.BytesIO(archive)) as tree:
        tree.extractall(dest, filter='data')
    return sha


async def probe(root, scenario):
    load(root)
    cases = runpy.run_path(str(scenario))['cases']()
    if not cases:
        raise ValueError('No cases')
    monitor = sys.monitoring
    tool = monitor.PROFILER_ID
    results = {}

    def instruction(code, offset):
        # Generated dataclass methods have a synthetic filename.
        name = sys._getframe(1).f_globals.get('__name__', '')
        if name.startswith('blackbull.') and not name.startswith('blackbull.testing'):
            hits[name, code, offset] += 1

    monitor.use_tool_id(tool, 'bytecode-compare')
    monitor.register_callback(tool, monitor.events.INSTRUCTION, instruction)
    try:
        for name, operation in cases.items():
            for _ in range(100):
                await operation()
            for index in range(10):
                hits = Counter()
                pending = operation()
                monitor.set_events(tool, monitor.events.INSTRUCTION)
                try:
                    result = await pending
                finally:
                    monitor.set_events(tool, 0)
                if callable(result):
                    result = result()
                outcome = json.dumps(result, sort_keys=True, allow_nan=False)
                if not hits or result is None:
                    raise ValueError(f'{name}: missing instructions or outcome')
                if index == 0:
                    first, expected = hits, outcome
                elif hits != first or outcome != expected:
                    raise ValueError(f'{name}: unstable instructions or outcome on sample {index + 1}')
            counts = Counter()
            details = {}
            for (module, code, offset), n in hits.items():
                key = f'{module}.{code.co_qualname}'
                counts[key] += n
                if code not in details:
                    details[code] = [key, code.co_firstlineno, [
                        [i.offset, i.opname, hits[module, code, i.offset]]
                        for i in dis.get_instructions(code) if (module, code, i.offset) in hits]]
            results[name] = dict(outcome=result, total=hits.total(), counts=counts,
                                 instructions=list(details.values()))
    finally:
        monitor.free_tool_id(tool)
    return dict(sources=proof(root), cases=results)


def compare(base, target):
    if base.keys() != target.keys():
        raise ValueError('Case sets differ')
    rows = {}
    for name, a in base.items():
        b = target[name]
        if a['outcome'] != b['outcome']:
            raise ValueError(f'{name}: outcome mismatch')
        before, after = a['counts'], b['counts']
        diff = Counter(after)
        diff.subtract(before)
        delta = b['total'] - a['total']
        if diff.total() != delta:
            raise ValueError(f'{name}: inconsistent function totals')
        rows[name] = dict(base=a['total'], target=b['total'],
                          delta=delta, functions={k: v for k, v in diff.items() if v})
    return rows


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--base', required=True)
    parser.add_argument('--target', required=True)
    parser.add_argument('--cases', type=Path, default=Path(__file__).with_name('dispatch_cases.py'))
    args = parser.parse_args()
    if sys.version_info < (3, 12):
        parser.error('bytecode_compare.py needs Python 3.12+')
    run = run_dir('bytecode_compare', dict(python=sys.version, warmup=100, samples=10))
    print(run, flush=True)
    scenario = run / 'cases.py'
    shutil.copyfile(args.cases, scenario)
    report = {}
    for arm, ref in [('base', args.base), ('target', args.target)]:
        root = run / 'tmp' / arm
        revision = snapshot(ref, root)
        subprocess.run([sys.executable, '-B', __file__, '--probe', str(root), str(scenario)],
                       env={**os.environ, 'PYTHONHASHSEED': '1'}, check=True, timeout=90)
        report[arm] = dict(revision=revision, **json.loads((root / 'result.json').read_text()))
    rows = compare(report['base']['cases'], report['target']['cases'])
    (run / 'comparison.json').write_text(json.dumps(dict(report, cases=rows), indent=2))
    print('case\tbase\ttarget\tdelta\tfunction deltas')
    for name, row in rows.items():
        changes = ', '.join(f'{k} {v:+}' for k, v in row['functions'].items())
        print(f"{name}\t{row['base']}\t{row['target']}\t{row['delta']:+}\t{changes}")


if __name__ == '__main__':
    if sys.argv[1:2] == ['--probe']:
        root = Path(sys.argv[2])
        result = asyncio.run(probe(root, sys.argv[3]))
        (root / 'result.json').write_text(json.dumps(result))
    else:
        main()
