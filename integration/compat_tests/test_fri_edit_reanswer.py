"""An edit while Fri answers gets the edited message answered once; Red's commands are Gene's, not Fri's."""
import asyncio
import time

import pytest

from compat_tests.mention_helpers import environment
from compat_tests.panel_helpers import MARKER as MARKER
from compat_tests.panel_helpers import edit as edit
from compat_tests.panel_helpers import model as model
from compat_tests.test_fri_unsend import no_debounce


@pytest.mark.parametrize('opened', ['follow-up window', 'fri channel'])
def test_gene_commands_are_never_fri_turns(monkeypatch, tmp_path, opened):
    async def scenario():
        fri, agent, store, _, _, message, calls, rows = environment(monkeypatch, tmp_path, channel_id=1)
        no_debounce(monkeypatch)
        if opened == 'fri channel':
            agent.dedicated = 1
        else:
            agent.active[(1, 20)] = time.time()+300
        try:
            for text in ('!play join us for a bite', '!stop', '  !skip'):
                command = message(text)
                await agent.handle(command)
                assert not command.reply.await_count
                assert any(r['id'] == str(command.id) for r in agent.recent[1])  # Still in Fri's view.
                assert str(command.id) in agent.direct  # Nor attention's pick.
            assert not fri.chat_once.await_count
            follow_up = message('play join us for a bite')
            await agent.handle(follow_up)
            assert fri.chat_once.await_count == 1
        finally:
            await fri.close()
    asyncio.run(scenario())
