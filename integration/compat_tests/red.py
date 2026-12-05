"""`runtime()` builds a real Red bot, which Fri's venv doesn't have; those tests run in a Red venv."""
import pytest

try:
    from compat_tests.test_runtime_controls import runtime
except ImportError:
    async def runtime():
        pytest.skip('needs Red and gene.runtime_controls')
