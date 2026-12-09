import datetime as dt
import time

import discord
import pytest
from fastapi.testclient import TestClient

from fri.state.api import create_app
from fri.state.config import Settings
from fri.state.fri_agent_store import AgentStore
from fri.state.store import Store


@pytest.fixture
def controller(tmp_path):
    settings = Settings(tmp_path/'reply-checks.db', '123', '10', 'runtime-'+'x'*32, 'worker-'+'x'*32,
                        'deploy-'+'x'*32, workshop_channel_id='456', fri_token='fri-'+'x'*32, agent_channels='1')
    store = Store(settings.db)
    store.update_chat_models(['gpt-6-luna', 'gpt-6.1-sol'])
    agent = AgentStore(store, settings)
    agent.update({'enabled': True, 'reply_check_enabled': True}, 0, '10')
    with store.connection() as db:  # As if checks were switched on yesterday.
        agent.put(db, 'reply_check_since', time.time()-86400)
        agent.put(db, 'reply_check_cursor', None)
    return store, TestClient(create_app(settings))


def save(store, text, reply, user='20', ago=0):
    source = {'kind': 'discord_message', 'id': str(discord.utils.time_snowflake(dt.datetime.now(dt.timezone.utc))),
              'user_id': user, 'channel_id': '1', 'guild_id': '123', 'display_name': 'friend'}
    store.save_chat('123', 'public:1', user, 0, text, reply, 'gpt-6.1-sol', 'high', source=source,
                    provenance=[], verbatim=True)
    with store.connection() as db:
        db.execute('UPDATE chat_turns SET at=at-? WHERE id=(SELECT max(id) FROM chat_turns)', (ago,))
