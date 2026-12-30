import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys

import pytest


@pytest.mark.parametrize('operation,exists', [
    ('version', False), ('version', True),
    ('version-release', False), ('version-release', True),
])
def test_version_registration_preserves_existing_version(tmp_path, operation, exists):
    calls = tmp_path / 'calls.jsonl'
    curl = tmp_path / 'curl'
    curl.write_text(
        f'#!{sys.executable}\n'
        'import json, os, sys\n'
        'args = sys.argv[1:]\n'
        'with open(os.environ["CALLS"], "a") as f:\n'
        '    f.write(json.dumps(args) + "\\n")\n'
        'if any("/api/admin/projects" == a.split("https://example.test")[-1] for a in args):\n'
        '    print(json.dumps([{"id":"0-1", "shortName":"BLA"}]))\n'
        'elif any("/customFields" in a for a in args):\n'
        '    print(json.dumps([{"field":{"name":"Fix versions"}, "bundle":{"id":"71-1"}}]))\n'
        'elif "POST" in args:\n'
        '    value = json.load(sys.stdin)\n'
        '    if os.environ["OPERATION"] == "version-release":\n'
        '        assert any("/values/133-1?" in a for a in args)\n'
        '        assert value == {"released":True, "releaseDate":1791158400000}\n'
        '    else:\n'
        '        assert value == {"name":"0.81.0", "$type":"VersionBundleElement", "released":False}\n'
        '    print(json.dumps({"id":"133-1", "name":"0.81.0", "released":value["released"]}))\n'
        'else:\n'
        '    print(json.dumps([{"id":"133-1", "name":"0.81.0", "released":True}] if os.environ["EXISTS"] == "1" else []))\n'
    )
    curl.chmod(0o755)
    root = Path(__file__).resolve().parents[2]
    env = {**os.environ, 'PATH': f'{tmp_path}:{os.environ["PATH"]}',
           'YOUTRACK_URL': 'https://example.test', 'YOUTRACK_TOKEN': 'test-token',
           'CALLS': str(calls), 'EXISTS': str(int(exists)), 'OPERATION': operation}
    args = ['bash', str(root / 'scripts/youtrack.sh'), operation, '0.81.0']
    if operation == 'version-release':
        args.append('2026-10-05')
    result = subprocess.run(args,
                            env=env, capture_output=True, text=True, timeout=10)
    requests = [json.loads(line) for line in calls.read_text().splitlines()]
    if operation == 'version-release' and not exists:
        assert result.returncode != 0
        assert not any('POST' in request for request in requests)
        return
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)['released'] is exists
    expected_posts = 1 if operation == 'version-release' else int(not exists)
    assert sum('POST' in request for request in requests) == expected_posts


@pytest.mark.parametrize('date', ['2026-02-31', '2026-10-5', 'invalid'])
def test_invalid_release_date_never_contacts_tracker(tmp_path, date):
    curl = tmp_path / 'curl'
    called = tmp_path / 'called'
    curl.write_text(f'#!/bin/sh\ntouch "{called}"\nexit 1\n')
    curl.chmod(0o755)
    root = Path(__file__).resolve().parents[2]
    env = {**os.environ, 'PATH': f'{tmp_path}:{os.environ["PATH"]}',
           'YOUTRACK_URL': 'https://example.test', 'YOUTRACK_TOKEN': 'test-token'}
    result = subprocess.run(
        ['bash', str(root / 'scripts/youtrack.sh'), 'version-release', '0.81.0', date],
        env=env, capture_output=True, text=True, timeout=10,
    )
    assert result.returncode != 0
    assert not called.exists()


@pytest.mark.skipif(shutil.which('just') is None, reason='needs just')
def test_a_recipe_hands_its_text_over_unchanged(tmp_path):
    curl = tmp_path / 'curl'
    curl.write_text(f'#!{sys.executable}\nimport sys\nopen({str(tmp_path / "sent")!r}, "w").write(sys.stdin.read())\nprint("{{}}")\n')
    curl.chmod(0o755)
    text = f'`touch {tmp_path / "ran"}` $(touch {tmp_path / "ran"}) $HOME "a" \'b\' \\n\n```\ncode\n```'
    env = {**os.environ, 'PATH': f'{tmp_path}:{os.environ["PATH"]}',
           'YOUTRACK_URL': 'https://example.test', 'YOUTRACK_TOKEN': 'test-token'}
    result = subprocess.run(['just', 'yt-comment', 'BLA-1', text], cwd=Path(__file__).parents[2],
                            env=env, capture_output=True, text=True, timeout=10)
    assert result.returncode == 0, result.stderr
    assert json.loads((tmp_path / 'sent').read_text())['text'] == text
    assert not (tmp_path / 'ran').exists()


def test_every_recipe_quotes_its_arguments():
    justfile = (Path(__file__).parents[2] / 'justfile').read_text()
    assert [use for use in re.findall(r'\{\{.*?\}\}', justfile) if 'quote(' not in use] == []


@pytest.mark.skipif(shutil.which('just') is None, reason='needs just')
@pytest.mark.parametrize('recipe', ['fuzz-http1', 'fuzz-http2'])
def test_a_fuzz_time_that_is_no_number_is_refused(recipe, tmp_path):
    result = subprocess.run(['just', recipe, f'a[$(touch {tmp_path / "ran"})]'], cwd=Path(__file__).parents[2],
                            capture_output=True, text=True, timeout=60)
    assert result.returncode == 2, result.stderr
    assert not (tmp_path / 'ran').exists()
