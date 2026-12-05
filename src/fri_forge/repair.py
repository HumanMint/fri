"""The repair evidence gate, ported from Gene's `src/gene/repair_policy.py` (commit dfaab9f, GPL-3.0; same author).

Changes from the original: the cog-only source rule is a parameter (`source_ok`), the frozen tests are a
mapping of path to digest, and `reproduction_failed` is the check `RepairWork.verify` made on the pytest
output (Gene `repair_worker.py`). Error handling is unchanged.
"""

from __future__ import annotations

import ast
import hashlib
import re
from pathlib import Path
from typing import Callable, Mapping

from .gitpolicy import git

PROTECTED = {"__init__", "cog_check", "interaction_check", "authorized", "eligible", "api",
             "actor", "health", "before_health", "red_delete_data_for_user", "forgetme",
             "music_command", "cog_load", "cog_unload", "is_private", "key"}
MAX_PATHS = 6
MAX_SOURCE = 100000


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def python_source(name: str) -> bool:
    return name.endswith(".py") and not name.endswith("/__init__.py") and Path(name).name != "__init__.py"


def surface(source: str):
    """Freeze imports, globals, signatures, decorators, classes and authorization helpers.

    This is an additional conservative scope check, not a Python security sandbox.
    An independent reviewer still assesses the changed function bodies.
    """
    tree = ast.parse(source)
    calls = {ast.dump(n.func) for n in ast.walk(tree) if isinstance(n, ast.Call)}
    imports = [ast.dump(n) for n in ast.walk(tree) if isinstance(n, (ast.Import, ast.ImportFrom))]
    definitions = [(n.name, ast.dump(n.args), [ast.dump(d) for d in n.decorator_list])
                   for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))]
    protected = [ast.dump(n) for n in ast.walk(tree)
                 if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name in PROTECTED]
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name not in PROTECTED:
            node.body = [ast.Pass()]
    return (ast.dump(tree), imports, definitions, protected), calls


def validate_sources(root: Path, base: str, paths: list[str], read: Callable[[str], bytes],
                     frozen: Mapping[str, str], source_ok: Callable[[str], bool] = python_source) -> list[str]:
    """`frozen` maps each regression test's path to its digest. Every frozen test must be in the change,
    unchanged; every other change is an existing Python function body whose surface and calls hold."""
    if not frozen or not set(frozen) <= set(paths) or len(paths) > MAX_PATHS:
        raise ValueError("A small repair and its frozen regression test are required")
    changed_code = False
    for name in paths:
        after_bytes = read(name)
        after = after_bytes.decode()
        if name in frozen:
            if digest(after_bytes) != frozen[name]:
                raise ValueError("The verified regression test changed")
            continue
        if not source_ok(name):
            raise ValueError("Repairs only modify existing Python functions and their frozen regression tests")
        before = git(root, "show", f"{base}:{name}")  # New/deleted source files fail closed.
        old_surface, old_calls = surface(before)
        new_surface, new_calls = surface(after)
        if old_surface != new_surface or not new_calls <= old_calls:
            raise ValueError("Repair changes protected structure, permissions or capabilities; owner review required")
        if len(before) > MAX_SOURCE or len(after) > MAX_SOURCE:
            raise ValueError("Repair file is too large for automatic review")
        changed_code = True
    if not changed_code:
        raise ValueError("No existing feature was repaired")
    return paths


def reproduction_failed(returncode: int, output: str) -> bool:
    """True only for a real failing test: pytest exit 1, at least one failure, no errors or empty run."""
    return (returncode == 1 and bool(re.search(r"\b[1-9][0-9]* failed\b", output))
            and not re.search(r"\b[0-9]+ errors?\b|no tests ran|ERROR collecting", output))


def passed_cleanly(returncode: int, output: str) -> bool:
    """A frozen test that passes because of the fix, not because it now skips or xfails."""
    return (returncode == 0 and bool(re.search(r"\b[1-9][0-9]* passed\b", output))
            and not re.search(r"\b[0-9]+ (skipped|xfailed|xpassed)\b", output))
