import asyncio
import os

import pytest

from compat_tests.sass_helpers import grader  # noqa: F401


def pytest_configure(config):
    # Checked in the red leg's own session, not by a probe in another environment: without Red its tests would
    # skip and the leg would pass having run nothing.
    if os.environ.get('FRI_RED_LEG'):
        try:
            import redbot  # noqa: F401  (the import the red tests need, not only its spec)
        except Exception as error:
            raise pytest.UsageError(f'the red leg cannot import redbot ({type(error).__name__}), so it would run '
                                    'nothing') from None


@pytest.fixture(autouse=True)
def bare_greeting_debounce(monkeypatch):
    # A bare "fri" waits up to 8 s for the rest (test_fri_summons.py). Elsewhere it keeps the usual
    # 1.5 s debounce, so tests that send one don't each wait out the longer window.
    monkeypatch.setattr('fri.fri_agent.REST_SECONDS', 1.5)


@pytest.fixture(autouse=True)
def no_look_back(monkeypatch):
    # The look back after a reply sleeps in steps until its time has come. Many tests here replace asyncio.sleep with one
    # that returns at once, so it would spin without end. Look backs have their own tests (tests/test_look_back.py).
    monkeypatch.setattr('fri.fri_lookback.wait', lambda *args: None)


@pytest.fixture
def fast_waits(monkeypatch):
    """Every asyncio.sleep takes a fifth of its time, so Fri's 1.5 s pause after a message takes 0.3 s."""
    real_sleep = asyncio.sleep
    monkeypatch.setattr(asyncio, 'sleep', lambda delay, *args, **kwargs: real_sleep(delay/5, *args, **kwargs))
