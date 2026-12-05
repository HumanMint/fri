"""Gene's controller tests that need a real Red bot: they run in the red leg, on the integration suite's `runtime()`."""
import pytest

red = pytest.mark.red

try:
    from compat_tests.test_runtime_controls import runtime
except ImportError:
    async def runtime():
        pytest.skip('needs Red and gene.runtime_controls')
