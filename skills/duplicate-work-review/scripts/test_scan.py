import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


class ScanTests(unittest.TestCase):
    def test_renamed_functions_blocks_and_distinct_operations(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'a.py').write_text('''
def original(data):
    result = decode(data)
    check(result)
    return result.strip()
''')
            (root / 'b.py').write_text('''
def copied(value):
    item = decode(value)
    check(item)
    return item.strip()

def extended(value):
    audit()
    item = decode(value)
    check(item)
    return item.strip()

def distinct(value):
    item = encode(value)
    check(item)
    return item.strip()
''')
            report = scan(root, '--focus', 'original')
            self.assertIn('function', report)
            self.assertIn('copied', report)
            self.assertIn('block', report)
            self.assertIn('extended', report)
            self.assertNotIn('distinct', report)

    def test_calls_are_candidates_even_across_returns(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'a.py'
            path.write_text('''
def route(send):
    if missing():
        return wrap(send)
    return wrap(inject(send))
''')
            self.assertIn('call wrap', scan(path))


def scan(*args):
    return subprocess.check_output(
        [sys.executable, Path(__file__).with_name('scan.py'), *args], text=True, timeout=10
    )


if __name__ == '__main__':
    unittest.main()
