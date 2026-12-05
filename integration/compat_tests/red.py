"""`runtime()` builds a real Red bot; Fri's venv has none, so tests that call it carry `@red` and run in the red leg."""
import pytest

red = pytest.mark.red

try:
    from compat_tests.test_runtime_controls import runtime
except ImportError:
    async def runtime():
        pytest.skip('needs Red and gene.runtime_controls')
