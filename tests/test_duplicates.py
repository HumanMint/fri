"""scripts/duplicates.py: exact, near and same-name groups, the baseline check and the registry comparison."""

import importlib.util
import json
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1]/'scripts'/'duplicates.py'
spec = importlib.util.spec_from_file_location('duplicates', SCRIPT)
duplicates = importlib.util.module_from_spec(spec)
spec.loader.exec_module(duplicates)

# Invented modules: two ways to total a list, with different names for arguments and locals.
TOTAL_A = '''
def total_rows(rows, limit):
    """Add the values up."""
    total = 0
    for row in rows:
        total += row.value
    return min(total, limit)
'''
TOTAL_B = '''
def sum_cells(cells, cap):
    acc = 0
    for cell in cells:
        acc += cell.value
    return min(acc, cap)
'''
LONG = '''
def build_{n}(items):
    out = []
    for item in items:
        if item.kind == 'plain':
            out.append(item.label)
        elif item.kind == 'bold':
            out.append(item.label.upper())
        else:
            out.append(item.label.lower())
    out.sort()
    seen = set()
    for label in out:
        seen.add(label.strip())
    count = len(seen) + {k}
    return out, count
'''


def tree(tmp_path, **modules):
    root = tmp_path/'pkg'
    root.mkdir(exist_ok=True)
    for name, source in modules.items():
        (root/f'{name}.py').write_text(source)
    return root


def groups(root):
    return duplicates.find_groups([root])


def kinds(found):
    return sorted(g['kind'] for g in found)


def test_exact_duplicate_ignores_renamed_locals(tmp_path):
    found = groups(tree(tmp_path, a=TOTAL_A, b=TOTAL_B))
    assert kinds(found) == ['exact']
    assert found[0]['members'] == ['pkg.a:total_rows:2', 'pkg.b:sum_cells:2']


def test_changed_constant_is_not_exact(tmp_path):
    assert groups(tree(tmp_path, a=TOTAL_A, b=TOTAL_B.replace('= 0', '= 1'))) == []


def test_near_duplicate_found_and_exact_is_not_near(tmp_path):
    root = tree(tmp_path, a=LONG.format(n='one', k=1), b=LONG.format(n='two', k=2), c=LONG.format(n='three', k=1))
    found = groups(root)
    assert kinds(found) == ['exact', 'near']
    near = [g for g in found if g['kind'] == 'near'][0]
    assert [m.split(':')[0] for m in near['members']] == ['pkg.a', 'pkg.b', 'pkg.c']


def test_trivial_bodies_are_ignored(tmp_path):
    trivial = 'def {n}(x):\n    return x\n\n\nclass {c}(Exception):\n    pass\n'
    assert groups(tree(tmp_path, a=trivial.format(n='one', c='One'), b=trivial.format(n='two', c='Two'))) == []


def test_same_name_in_two_modules(tmp_path):
    root = tree(tmp_path, a='def load():\n    return 1\n\n\ndef main():\n    return 1\n',
                b='def load(x):\n    return x\n\n\ndef main():\n    return 2\n', test_c='def load():\n    return 3\n')
    found = groups(root)
    assert [(g['kind'], g['members']) for g in found] == [('same-name', ['pkg.a:load:1', 'pkg.b:load:1'])]


def test_check_against_the_baseline(tmp_path, capsys):
    root = tree(tmp_path, a=TOTAL_A, b=TOTAL_B)
    baseline = tmp_path/'baseline.json'
    args = ['--root', str(root), '--baseline', str(baseline)]
    assert duplicates.main([*args, '--update']) == 0
    first = baseline.read_text()
    assert duplicates.main([*args, '--update']) == 0 and baseline.read_text() == first
    assert duplicates.main([*args, '--check']) == 0
    tree(tmp_path, c=LONG.format(n='x', k=1), d=LONG.format(n='y', k=1))
    capsys.readouterr()
    assert duplicates.main([*args, '--check']) == 1
    assert 'pkg.c:build_x' in capsys.readouterr().out
    (root/'c.py').write_text('')
    (root/'d.py').write_text('')
    (root/'b.py').write_text('')
    assert duplicates.main([*args, '--check']) == 0
    assert 'resolved' in capsys.readouterr().out
    assert json.loads(first)


def test_a_group_that_gains_a_member_fails(tmp_path):
    root = tree(tmp_path, a=TOTAL_A, b=TOTAL_B)
    args = ['--root', str(root), '--baseline', str(tmp_path/'baseline.json')]
    duplicates.main([*args, '--update'])
    tree(tmp_path, c=TOTAL_B.replace('sum_cells', 'add_cells'))
    assert duplicates.main([*args, '--check']) == 1


def test_registry_lists_both_ways(tmp_path, capsys):
    root = tree(tmp_path, fri_known=TOTAL_A, fri_missing_from_doc='x = 1\n', fri_bare='x = 2\n')
    registry = tmp_path/'registry.md'
    registry.write_text('| Modules | Home |\n| --- | --- |\n| `fri_known.py`, `src/fri/fri_gone.py` | `pkg.other` |\n'
                        '| `gene/src/gene/store.py` | `fri_known.py`, `fri_bare` (bare name) |\nNot a table: `fri_stray.py`\n')
    assert duplicates.main(['--root', str(root), '--registry', str(registry)]) == 0
    out = capsys.readouterr().out
    before, after = out.split('in the registry but not on disk:')
    assert 'fri_missing_from_doc.py' in before and 'fri_known.py' not in before and 'fri_bare' not in before
    assert 'src/fri/fri_gone.py' in after and 'store.py' not in after and 'fri_stray' not in out


def test_a_second_copy_in_a_baselined_module_fails(tmp_path):
    root = tree(tmp_path, a=TOTAL_A, b=TOTAL_A)
    args = ['--root', str(root), '--baseline', str(tmp_path/'baseline.json')]
    duplicates.main([*args, '--update'])
    (root/'a.py').write_text(TOTAL_A + '\n\n' + TOTAL_A)
    assert duplicates.main([*args, '--check']) == 1


def test_a_method_shared_across_two_class_pairs_is_still_a_group(tmp_path):
    """A/B and C/D are each duplicated classes; one new method copied into all four spans both pairs, so it is its own group."""
    body = "        total = 0\n        for row in rows:\n            total += row.value\n        return total\n"
    def cls(name, attr, new=True):
        return f"class {name}:\n    def first(self, rows):\n        out = []\n        for r in rows:\n            out.append(r.{attr})\n        return out\n" + (
            f"    def total(self, rows):\n{body}" if new else '')
    root = tree(tmp_path, one=cls('A', 'left') + '\n\n' + cls('B', 'left') + '\n\n' + cls('C', 'right') + '\n\n' + cls('D', 'right'))
    methods = [g for g in groups(root) if g['kind'] == 'exact' and all(m.split(':')[1].endswith('.total') for m in g['members'])]
    assert len(methods) == 1 and len(methods[0]['members']) == 4


def test_a_method_copied_in_one_class_pair_alone_is_not_reported_again(tmp_path):
    body = "        total = 0\n        for row in rows:\n            total += row.value\n        return total\n"
    def cls(name):
        return f"class {name}:\n    def total(self, rows):\n{body}    def shown(self):\n        a = 1\n        b = 2\n        return a + b\n"
    root = tree(tmp_path, one=cls('A') + '\n\n' + cls('B'))
    assert [g for g in groups(root) if all('.' in m.split(':')[1] for m in g['members'])] == []


def test_a_single_file_root_and_a_missing_root(tmp_path):
    root = tree(tmp_path, a=TOTAL_A + '\n\n' + TOTAL_B)
    assert kinds(duplicates.find_groups([root/'a.py'])) == ['exact']
    with pytest.raises(SystemExit):
        duplicates.main(['--root', str(tmp_path/'nope'), '--baseline', str(tmp_path/'b.json'), '--check'])
