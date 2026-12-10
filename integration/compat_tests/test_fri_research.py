import asyncio
from unittest.mock import AsyncMock, patch

from compat_tests.fri_actions_helpers import harness
from compat_tests.shared_helpers import RECEIPT as RECEIPT
from compat_tests.shared_helpers import control_body
from fri.fri_actions import Actions


def save(store, receipt=RECEIPT, revision=0):
    return store.save_chat('123', 'public:1', '20', revision, 'fri lookup '+receipt['query'],
        'Earlier check: web_search', 'model', 'high', source=control_body()['source'], web_receipt=receipt)


def test_source_followup_uses_saved_receipt_and_never_runs_another_search(monkeypatch, tmp_path):
    async def scenario():
        fri, agent, _, _ = harness(monkeypatch, tmp_path)
        actions = Actions(agent, 20, 1, True)
        actions.web_research = [RECEIPT]
        with patch('fri.fri_actions.lookup', new=AsyncMock()) as search:
            assert 'web_sources' in await actions.available()
            result = await actions.execute({'kind': 'web_sources', 'query': ''})
            assert result['checked_at'] == RECEIPT['checked_at'] and result['sources'] == RECEIPT['sources']
            assert 'blocked' in await actions.execute({'kind': 'web_sources', 'query': 'other conversation'})
            search.assert_not_awaited()
        await fri.close()
    asyncio.run(scenario())


def test_database_research_validation_has_no_model_or_auth_dependencies(tmp_path):
    import os
    import subprocess
    import sys
    from pathlib import Path

    import fri
    root = Path(fri.__file__).resolve().parents[2]
    code = '''
import sys
from pathlib import Path
for module in ('jwt', 'fri.subscription', 'fri.fri_chat', 'fri.fri_web'):
    sys.modules[module] = None
from fri.state.store import Store
store = Store(Path(sys.argv[1]))
receipt = {'query':'Python release', 'answer':'Public facts', 'sources':['https://www.python.org/'],
           'checked_at':'2026-10-19T20:00:00+00:00'}
store.save_chat('123','public:1','20',0,'Python release','checked','model','high',web_receipt=receipt)
assert store.chat_context('123','public:1','20')['web_research'] == [receipt]
'''
    result = subprocess.run([sys.executable, '-c', code, str(tmp_path/'offline.sqlite3')], cwd=root,
        env={**os.environ, 'PYTHONPATH': str(root/'src')}, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
