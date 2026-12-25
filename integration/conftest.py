import datetime as dt
import os
from tempfile import TemporaryDirectory
from zoneinfo import ZoneInfo

import app_memo
import pytest
from compat_tests.shared_helpers import headers
from fastapi.testclient import TestClient

from fri.gene_controls import COMMANDS
from fri.state.api import create_app
from fri.state.config import Settings
from fri.state.control_store import Controls
from fri.state.store import Store


def pytest_configure(config):
    config.addinivalue_line('markers', 'red: needs a real Red bot; runs in the red leg (Gene venv)')


app_memo.install()
# Red/Gene imports must never touch a real user config directory.
gene_test_config = TemporaryDirectory(prefix='gene-test-config-')
os.environ['XDG_CONFIG_HOME'] = gene_test_config.name

# Tomorrow's window, not a fixed date: gene #65 allows one deployment per local day, counted from rows the store
# dates with the real clock. Real rows always fall on an earlier day than the window, so a test's own deployments
# never use up that day (a fixed date broke every test with two deployments once it arrived).
def inside_window():
    """Tomorrow's 04:05, worked out on every call, so a run that crosses midnight still dates its rows the day before."""
    zone = ZoneInfo('America/Los_Angeles')
    return dt.datetime.combine(dt.datetime.now(zone).date()+dt.timedelta(days=1), dt.time(4, 5), zone).timestamp()


@pytest.fixture(autouse=True)
def inside_maintenance_window(monkeypatch):
    """Deployments start only in the production window; tests not about the window run inside it."""
    monkeypatch.setattr('fri.state.maintenance.clock', inside_window)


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
    settings = Settings(tmp_path / 'api.sqlite3', 'guild', 'owner',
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
