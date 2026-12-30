"""List structural matches and repeated call sites for manual review."""

import argparse
import ast
from collections import defaultdict
from pathlib import Path

FUNCTIONS = (ast.FunctionDef, ast.AsyncFunctionDef)


def local_nodes(node):
    yield node
    if not isinstance(node, (*FUNCTIONS, ast.ClassDef, ast.Lambda)):
        for child in ast.iter_child_nodes(node):
            yield from local_nodes(child)


def fingerprint(body, bindings):
    # Assign slots on first use within each window, independent of earlier statements.
    names = {}
    saved = []
    for node in ast.walk(ast.Module(body=body, type_ignores=[])):
        if isinstance(node, ast.Name) and node.id in bindings:
            saved.append((node, node.id))
            node.id = names.setdefault(node.id, f'@{len(names)}')
    key = tuple(ast.dump(stmt) for stmt in body)
    for node, name in saved:
        node.id = name
    return key


def inspect_function(fn, location, groups, focused):
    body = fn.body if ast.get_docstring(fn) is None else fn.body[1:]
    if not body:
        return
    nodes = [node for stmt in body for node in local_nodes(stmt)]
    bindings = {n.arg for n in ast.walk(fn.args) if isinstance(n, ast.arg)}
    bindings.update(n.id for n in nodes if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store))
    for node in nodes:
        if isinstance(node, (ast.Global, ast.Nonlocal)):
            bindings.difference_update(node.names)

    groups['function', fingerprint(body, bindings)].add((location, fn.lineno))
    calls = defaultdict(list)
    for node in nodes:
        if isinstance(node, ast.Call) and isinstance(node.func, (ast.Name, ast.Attribute)):
            calls[ast.unparse(node.func)].append(node.lineno)
        if isinstance(node, (*FUNCTIONS, ast.ClassDef)):
            continue
        for _, field in ast.iter_fields(node):
            if isinstance(field, list) and field and isinstance(field[0], ast.stmt):
                index_blocks(field, location, bindings, groups)
    index_blocks(body, location, bindings, groups)
    if focused:
        for name, lines in sorted(calls.items()):
            if len(lines) > 1:
                print(f'call {name} {location} {sorted(lines)}')


def index_blocks(body, location, bindings, groups):
    for i in range(len(body) - 2):
        window = body[i:i + 3]
        groups['block', fingerprint(window, bindings)].add((location, window[0].lineno))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('paths', nargs='+', type=Path)
    parser.add_argument('--focus', action='append', help='Include groups touching this function name')
    args = parser.parse_args()
    files = set()
    for path in args.paths:
        files.update(path.rglob('*.py') if path.is_dir() else [path])
    groups = defaultdict(set)
    selected = set()
    found = set()
    for path in sorted(files):
        tree = ast.parse(path.read_bytes(), filename=str(path))
        for fn in ast.walk(tree):
            if isinstance(fn, FUNCTIONS):
                location = f'{path}:{fn.name}@{fn.lineno}'
                found.add(fn.name)
                if not args.focus or fn.name in args.focus:
                    selected.add(location)
                inspect_function(fn, location, groups, location in selected)
    missing = set(args.focus or ()) - found
    if missing or not files:
        parser.error(f'No input files or unmatched functions {sorted(missing)}')
    for (kind, _), sites in groups.items():
        if len(sites) > 1 and any(loc in selected for loc, _ in sites):
            print(kind, *(f'{loc}:{line}' for loc, line in sorted(sites)))


if __name__ == '__main__':
    main()
