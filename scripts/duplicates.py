#!/usr/bin/env python3
"""List duplicate and near-duplicate functions and classes so reviewers and CI catch new duplication.

Three kinds of group: exact (same normalized AST), near (similar function bodies) and same-name (one top-level
name defined in several modules). `--check` fails only on groups the baseline file does not already tolerate.

Limits: only module- and class-level definitions are scanned (not ones under `if`/`try`, nor nested functions);
CI scans `src` only; the near check compares groups, so a new similar pair between members of an already
tolerated near group passes.
"""

import argparse
import ast
import copy
import hashlib
import json
import re
import sys
from collections import Counter, defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BASELINE = Path(__file__).with_name('duplicates-baseline.json')
MIN_EXACT = 3  # statements; smaller bodies (pass, a single return) are too trivial to call duplicates
MIN_NEAR = 6
SIMILARITY = 0.85
SHINGLE = 4
DEFS = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)
NOT_MODULES = {'json', 'md', 'env', 'sh', 'yml', 'yaml', 'toml', 'txt', 'lock'}


def statements(node):
    """Statements under a def or class, not counting its docstring."""
    count = sum(isinstance(n, ast.stmt) for n in ast.walk(node)) - 1
    return count - (ast.get_docstring(node, clean=False) is not None)


def dump(node):
    """ast.dump without the fields that differ between Python versions, so the baseline holds on any of them."""
    if isinstance(node, ast.AST):
        fields = [f'{k}={dump(v)}' for k, v in ast.iter_fields(node)
                  if k not in ('ctx', 'kind', 'type_comment', 'type_params') and v not in (None, [])]
        return f"{type(node).__name__}({','.join(fields)})"
    return '['+','.join(map(dump, node))+']' if isinstance(node, list) else repr(node)


def normalize(node):
    """The node as a string that ignores docstrings and the names of arguments and local variables."""
    node = copy.deepcopy(node)
    for n in ast.walk(node):
        body = getattr(n, 'body', None)
        if isinstance(n, (*DEFS, ast.Module)) and ast.get_docstring(n, clean=False) is not None:
            n.body = body[1:] or [ast.Pass()]
    local = {n.id for n in ast.walk(node) if isinstance(n, ast.Name) and not isinstance(n.ctx, ast.Load)}
    local |= {n.arg for n in ast.walk(node) if isinstance(n, ast.arg)}
    local |= {n.name for n in ast.walk(node) if isinstance(n, ast.ExceptHandler) and n.name}
    local |= {n.name for n in ast.walk(node) if isinstance(n, DEFS) and n is not node}
    names = {}

    def placeholder(name):
        return names.setdefault(name, f'_{len(names)}')
    node.name = ''
    for n in ast.walk(node):
        if isinstance(n, ast.Name) and n.id in local:
            n.id = placeholder(n.id)
        elif isinstance(n, ast.arg):
            n.arg, n.annotation = placeholder(n.arg), None
        elif isinstance(n, ast.ExceptHandler) and n.name:
            n.name = placeholder(n.name)
        elif isinstance(n, DEFS):
            if n is not node:
                n.name = placeholder(n.name)
            if not isinstance(n, ast.ClassDef):
                n.returns = None
    return dump(node)


def module_name(path, root):
    base = root.parent if root.is_file() else root if root.name == 'src' else root.parent
    return '.'.join(path.relative_to(base).with_suffix('').parts)


def units(roots):
    """Every top-level function, class and method as (module, qualname, line, node, top_level)."""
    found = []

    def visit(module, body, prefix):
        for node in body:
            if isinstance(node, DEFS):
                found.append((module, prefix+node.name, node.lineno, node, not prefix))
                if isinstance(node, ast.ClassDef):
                    visit(module, node.body, prefix+node.name+'.')
    for root in roots:
        for path in sorted([root] if root.is_file() else root.rglob('*.py')):
            visit(module_name(path, root), ast.parse(path.read_text(encoding='utf-8')).body, '')
    return found


def group(kind, members):
    members = sorted(members)
    keys = [f'{m}:{q}' for m, q, _ in members]
    return {'kind': kind, 'id': f'{kind}:{hashlib.sha1(chr(10).join(keys).encode()).hexdigest()[:10]}',
            'members': [f'{m}:{q}:{line}' for m, q, line in members]}


def shingles(dump):
    tokens = re.findall(r'\w+|[^\w\s]', dump)
    return {hash(' '.join(tokens[i:i+SHINGLE])) for i in range(max(1, len(tokens)-SHINGLE+1))}


def find_groups(roots):
    found = units(roots)
    exact = defaultdict(list)
    for module, qualname, line, node, _ in found:
        if statements(node) >= MIN_EXACT:
            exact[normalize(node)].append((module, qualname, line))
    groups = [group('exact', members) for members in exact.values() if len(members) > 1]
    # A method of a duplicated class is not reported again when every copy sits in a duplicated class.
    class_keys = {(m, q) for m, q, _, node, _ in found if isinstance(node, ast.ClassDef)}
    class_groups = [{tuple(x.split(':')[:2]) for x in g['members']} & class_keys for g in groups]

    def inside_dup_class(g):
        """Every copy sits in a class of one and the same duplicated-class group."""
        owners = {(x.split(':')[0], x.split(':')[1].rsplit('.', 1)[0]) for x in g['members'] if '.' in x.split(':')[1]}
        return all('.' in x.split(':')[1] for x in g['members']) and any(owners <= classes for classes in class_groups)
    groups = [g for g in groups if not inside_dup_class(g)]
    # near: function bodies only, compared within a window of similar size, skipping pairs that are already exact.
    cands = []
    for module, qualname, line, node, _ in found:
        if not isinstance(node, ast.ClassDef) and statements(node) >= MIN_NEAR:
            dump = normalize(node)
            cands.append((shingles(dump), (module, qualname, line), dump))
    cands.sort(key=lambda c: len(c[0]))
    parent = list(range(len(cands)))

    def find(i):
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i
    for i, (a, _, dump_a) in enumerate(cands):
        for j in range(i+1, len(cands)):
            b, _, dump_b = cands[j]
            if len(a) < SIMILARITY*len(b):
                break
            if dump_a != dump_b and len(a & b) >= SIMILARITY*len(a | b):
                parent[find(i)] = find(j)
    near = defaultdict(list)
    for i, c in enumerate(cands):
        near[find(i)].append(c[1])
    groups += [group('near', members) for members in near.values() if len(members) > 1]
    names = defaultdict(list)
    for module, qualname, line, node, top in found:
        base = module.rsplit('.', 1)[-1]
        if (top and qualname != 'main' and not re.fullmatch(r'__\w+__', qualname)
                and not base.startswith('test_') and base != 'conftest'):
            names[qualname].append((module, qualname, line))
    groups += [group('same-name', members) for members in names.values() if len({m[0] for m in members}) > 1]
    return sorted(groups, key=lambda g: (g['kind'], g['members']))


def keys(g):
    """Member keys without line numbers; a key appears once per definition, so a second copy counts."""
    return sorted(m.rsplit(':', 1)[0] for m in g['members'])


def compare(groups, baseline):
    """(new or grown groups, baseline ids that are resolved)."""
    known = {i: Counter(m) for i, m in baseline.items()}
    new = [g for g in groups if not any(
        i.split(':')[0] == g['kind'] and not Counter(keys(g)) - m for i, m in known.items())]
    live = {g['id'] for g in groups}
    resolved = [i for i, m in known.items() if i not in live and not any(
        g['kind'] == i.split(':')[0] and set(keys(g)) & set(m) for g in groups)]
    return new, sorted(resolved)


def text(groups):
    lines = []
    for kind in ('exact', 'near', 'same-name'):
        part = [g for g in groups if g['kind'] == kind]
        lines.append(f'{kind}: {len(part)} groups')
        for g in part:
            lines.append(f"  {g['id']}")
            lines += [f'    {m}' for m in g['members']]
    return '\n'.join(lines)


def registry_report(registry, roots):
    """(Python modules under the roots the registry never mentions, Fri-looking registry paths that don't exist)."""
    mentioned = {}
    for row in registry.splitlines():
        if row.lstrip().startswith('|'):
            for token in re.findall(r'`([^`\s*]+)`', row):
                tail = token.rstrip('/').rsplit('/', 1)[-1]
                if tail.endswith('.py'):
                    mentioned[tail] = token
                elif re.fullmatch(r'[A-Za-z_]\w*(\.[A-Za-z_]\w*)+', token) and tail.rsplit('.', 1)[-1] not in NOT_MODULES:
                    mentioned[tail.rsplit('.', 1)[-1]+'.py'] = token
                elif re.fullmatch(r'[a-z_][a-z0-9_]*', token):  # a bare module name, e.g. `fri_provider`
                    mentioned.setdefault(token+'.py', token)
    files = {p.name: p for r in roots for p in ([r] if r.is_file() else r.rglob('*.py'))}
    files.pop('__init__.py', None)
    missing = sorted(str(p.relative_to(ROOT) if p.is_relative_to(ROOT) else p) for n, p in files.items()
                     if n not in mentioned)
    fri_like = [t for n, t in mentioned.items()
                if 'gene/' not in t and (n.startswith('fri_') or n == 'fri.py' or 'src/fri/' in t)]
    return missing, sorted({t for t in fri_like if mentioned_name(t) not in files})


def mentioned_name(token):
    tail = token.rstrip('/').rsplit('/', 1)[-1]
    return tail if tail.endswith('.py') else tail.rsplit('.', 1)[-1]+'.py'


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('--root', action='append', type=Path, help='path to scan (repeatable; default: src)')
    ap.add_argument('--baseline', type=Path, default=BASELINE)
    ap.add_argument('--json', action='store_true')
    ap.add_argument('--check', action='store_true', help='exit 1 on groups the baseline does not tolerate')
    ap.add_argument('--update', action='store_true', help='rewrite the baseline from the current tree')
    ap.add_argument('--registry', type=Path, help='local Markdown registry to compare module files against')
    args = ap.parse_args(argv)
    roots = args.root or [ROOT/'src']
    if missing := [str(r) for r in roots if not r.exists()]:
        ap.error('no such root: ' + ', '.join(missing))
    groups = find_groups(roots)
    if args.update:
        data = {g['id']: sorted(keys(g)) for g in groups}
        args.baseline.write_text(json.dumps(data, indent=1, sort_keys=True)+'\n', encoding='utf-8')
        print(f'wrote {len(data)} groups to {args.baseline.name}')
        return 0
    if args.registry:
        missing, absent = registry_report(args.registry.read_text(encoding='utf-8'), roots)
        print('not in the registry:', *missing, sep='\n  ')
        print('in the registry but not on disk:', *absent, sep='\n  ')
        return 0
    if args.check:
        new, resolved = compare(groups, json.loads(args.baseline.read_text(encoding='utf-8')))
        for i in resolved:
            print(f'resolved: {i} (run --update to drop it from the baseline)')
        if new:
            print(f'{len(new)} new or grown duplicate groups:')
            print(text(new))
            return 1
        print(f'no new duplicate groups ({len(groups)} tolerated)')
        return 0
    print(json.dumps({'groups': groups}, indent=1) if args.json else text(groups))
    return 0


if __name__ == '__main__':
    sys.exit(main())
