import ast
import subprocess
import sys
from pathlib import Path

import pytest

import fri
from fri.fri_instance import instance_lock
from fri.fri_protocol import compatible, contract

BLOCKED = """
import importlib, pkgutil, sys

class Blocked:
    def find_spec(self, name, path=None, target=None):
        assert name.split('.')[0] not in {'gene', 'redbot'}, name

sys.meta_path.insert(0, Blocked())
root = importlib.import_module(sys.argv[1])
names = [m.name for m in pkgutil.walk_packages(root.__path__, root.__name__ + '.')]
for name in names:
    importlib.import_module(name)
print(len(names))
"""


@pytest.mark.parametrize('root,at_least', [('fri', 100), ('fri.state', 41)])  # 40 lifted modules plus ours
def test_every_runtime_module_imports_without_gene_or_red(root, at_least):
    # A fresh interpreter: modules other tests already imported would not be imported again here. `iter_modules`
    # lists a package without importing its submodules, so `walk_packages` visits every fri.state.* one.
    done = subprocess.run([sys.executable, '-I', '-c', BLOCKED, root], capture_output=True, text=True,
                          env={'PYTHONPATH': str(Path(fri.__file__).parents[1]), 'PATH': ''})
    assert done.returncode == 0, done.stderr[-2000:]
    assert int(done.stdout) >= at_least


def test_distinct_failure_categories_preserved():
    from fri.feedback import UserFeedbackCheckFailure
    from fri.fri_errors import ControllerRejected
    assert issubclass(ControllerRejected, UserFeedbackCheckFailure)
    assert not isinstance(UserFeedbackCheckFailure('uncertain'), ControllerRejected)


@pytest.mark.parametrize('value', [None, {}, {'protocol':'gene-fri/2'},
    {**contract(), 'capabilities': []}, {**contract(), 'deployment_authority':'fri'}])
def test_unknown_or_incomplete_contract_is_rejected(value):
    assert not compatible(value)
    assert compatible(contract())


def test_runtime_lock_rejects_duplicate_and_releases_after_failure(tmp_path):
    with pytest.raises(RuntimeError, match='simulated failure'):
        with instance_lock(tmp_path):
            with pytest.raises(RuntimeError, match='another fri'):
                with instance_lock(tmp_path):
                    pytest.fail('duplicate acquired lock')
            raise RuntimeError('simulated failure')
    with instance_lock(tmp_path):
        assert (tmp_path/'fri-runtime.lock').stat().st_mode & 0o777 == 0o600


def imported_names(tree, package):
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            yield from (alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            base = '.'.join(package.split('.')[:len(package.split('.')) - node.level + 1]) if node.level else ''
            module = '.'.join(part for part in (base, node.module) if part)
            yield module
            yield from (f'{module}.{alias.name}' for alias in node.names)


def test_only_fri_state_reaches_the_store_and_nothing_imports_gene_or_red():
    root = Path(fri.__file__).parent
    for path in root.rglob('*.py'):
        package = '.'.join(('fri', *path.relative_to(root).with_suffix('').parts[:-1]))
        inside = path.relative_to(root).parts[0] == 'state'
        for name in imported_names(ast.parse(path.read_text()), package):
            top = name.split('.')[0]
            assert top != 'gene', (path.name, name)
            if not inside:  # The lifted Red helpers import discord/redbot lazily; nothing else may.
                assert top != 'redbot', (path.name, name)
                assert name != 'fri.state.store' and not name.startswith('fri.state.store.'), (path.name, name)
