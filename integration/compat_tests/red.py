"""`runtime()` builds a real Red bot. Tests that call it carry `@red` and run in the red leg.

Where Red is installed (the red leg's Gene venv) the import has no fallback: a broken one fails collection, so the
leg can't pass by skipping. Fri's venv has no Red; `-m 'not red'` deselects those tests, and the stub only keeps
a plain `pytest integration` from crashing.
"""
import importlib.util

import pytest

red = pytest.mark.red

if importlib.util.find_spec('redbot'):
    from compat_tests.test_runtime_controls import runtime
else:
    async def runtime():
        pytest.skip('needs Red and gene.runtime_controls')
