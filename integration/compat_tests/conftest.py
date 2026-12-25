import asyncio
import importlib.util
import os
from pathlib import Path
from tempfile import TemporaryDirectory

import app_memo
import pytest
from fastapi.testclient import TestClient

from compat_tests.sass_helpers import grader  # noqa: F401
from compat_tests.shared_helpers import headers
from fri.gene_controls import COMMANDS
from fri.reviews import request_reference
from fri.state.api import create_app
from fri.state.config import Settings
from fri.state.control_store import Controls
from fri.state.store import Store

# Needs Red (and Gene's Red-side module), which Fri's venv lacks; it runs in a Red venv.
collect_ignore = [] if importlib.util.find_spec('redbot') else ['test_runtime_controls.py']


def pytest_configure(config):
    config.addinivalue_line('markers', 'red: needs a real Red bot; runs in the red leg (Gene venv)')
    # Checked in the red leg's own session, not by a probe in another environment: without Red its tests would
    # skip and the leg would pass having run nothing.
    if os.environ.get('FRI_RED_LEG'):
        try:
            import redbot  # noqa: F401  (the import the red tests need, not only its spec)
        except Exception as error:
            raise pytest.UsageError(f'the red leg cannot import redbot ({type(error).__name__}), so it would run '
                                    'nothing') from None


app_memo.install()
gene_test_config = TemporaryDirectory(prefix='gene-test-config-')
os.environ['XDG_CONFIG_HOME'] = gene_test_config.name


@pytest.fixture(autouse=True)
def bare_greeting_debounce(monkeypatch):
    # A bare "fri" waits up to 8 s for the rest (test_fri_summons.py). Elsewhere it keeps the usual
    # 1.5 s debounce, so tests that send one don't each wait out the longer window.
    monkeypatch.setattr('fri.fri_agent.REST_SECONDS', 1.5)


@pytest.fixture
def fast_waits(monkeypatch):
    """Every asyncio.sleep takes a fifth of its time, so Fri's 1.5 s pause after a message takes 0.3 s."""
    real_sleep = asyncio.sleep
    monkeypatch.setattr(asyncio, 'sleep', lambda delay, *args, **kwargs: real_sleep(delay/5, *args, **kwargs))


@pytest.fixture(autouse=True)
def inside_maintenance_window(monkeypatch):
    """A controller from gene #58 on starts deployments only in its production window ([04:00, 05:00)
    America/Los_Angeles). Tests not about the window run inside it; an older controller has none.

    Tomorrow's window, not a fixed date: gene #65 allows one deployment per local day, counted from rows the
    store dates with the real clock. Real rows always fall on an earlier day than the window, so a test's own
    deployments never use up that day (a fixed date broke every test with two deployments once it arrived)."""
    try:
        import fri.state.maintenance
    except ImportError:
        return
    import datetime as dt
    from zoneinfo import ZoneInfo

    def window():  # Worked out on every call, so a test running across midnight stays a day ahead.
        zone = ZoneInfo('America/Los_Angeles')
        return dt.datetime.combine(dt.datetime.now(zone).date()+dt.timedelta(days=1), dt.time(4, 5), zone).timestamp()
    monkeypatch.setattr(fri.state.maintenance, 'clock', window)


@pytest.fixture
def store(tmp_path):
    result = Store(tmp_path / 'gene.sqlite3')
    result.bootstrap('a' * 40)
    result.update_models([{'id': 'gpt-6-astra', 'name': 'GPT-6 Astra',
                           'efforts': ['medium', 'high'], 'default_effort': 'medium'}])
    result.select_model('gpt-6-astra', 'medium', 'owner')
    result.set_paused(False, 'owner')
    return result


@pytest.fixture
def client(tmp_path):
    settings = Settings(Path(tmp_path / 'api.sqlite3'), 'guild', 'owner',
                        'runtime-' + 'x' * 32, 'worker-' + 'x' * 32, 'deploy-' + 'x' * 32,
                        workshop_channel_id='workshop', fri_token='fri-' + 'x' * 32)
    return TestClient(create_app(settings))


@pytest.fixture
def controls_api(tmp_path):
    settings = Settings(tmp_path/'api.sqlite3', '123', '10',
        'runtime-'+'x'*32, 'worker-'+'x'*32, 'deploy-'+'x'*32, fri_token='fri-'+'x'*32,
        workshop_channel_id='456', command_channel_id='2', agent_channels='1,2', test_guild_id='777', test_channel_id='7')
    client = TestClient(create_app(settings))
    client.post('/runtime/controls/poll', headers=headers('runtime'), json={'actions': list(COMMANDS)})
    return client, Controls(client.app.state.store)


def request(store, user='member', source='message-1'):
    job = store.request('guild', user, source, 'https://discord.com/channels/1/2/3',
                        'Add a useful feature for our server')
    if job['state'] == 'awaiting_owner':
        store.review_decision(job['id'], 'intake', request_reference(job), 'approve', 'owner')
    return store.get(job['id'])


def proposed(store, sha='b' * 40, source='message-1'):
    request(store, source=source)
    job = store.claim()
    store.finish_build(job['id'], job['lease'], {
        'sha': sha, 'base_sha': job['base_sha'], 'branch': 'codex/test',
        'tests_passed': True, 'summary': 'A tested change'})
    return store.get(job['id'])
