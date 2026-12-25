import asyncio
from unittest.mock import AsyncMock, patch

from compat_tests.fri_actions_helpers import harness
from compat_tests.shared_helpers import RECEIPT as RECEIPT
from fri.fri_actions import Actions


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
