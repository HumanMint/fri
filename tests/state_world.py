"""A synthetic controller for the state facade's tests: C's ids and helpers (tests/persona_contexts.py), no
fixture of their own. User 101 (Jo), channel 555, guild 444."""

import json
import time
from pathlib import Path

from fastapi.testclient import TestClient
from persona_contexts import chat_source, message_id

from fri.state.api import ContextRequest, create_app
from fri.state.config import Settings
from fri.state.embed import Controller

GUILD, USER, CHANNEL, OTHER_CHANNEL, FRIEND = '444', '101', '555', '556', '202'
CONVERSATION = 'public:' + CHANNEL
FRI = 'fri-' + 'x' * 32
# message_id(seconds) counts from a fixed day; this shifts it to now so recent-only reads (a day, 12 hours) see it.
NOW = (int(message_id(0)) >> 22) / 1000 + 1420070400
SHIFT = time.time() - NOW


def src(ago=0, **kwargs):
    """A saved exchange's source, `ago` seconds old, as the controller stores it."""
    return chat_source(seconds=SHIFT - ago, **kwargs).model_dump()


def make(tmp_path: Path):
    settings = Settings(Path(tmp_path / 'ctx.sqlite3'), GUILD, '9', 'runtime-' + 'x' * 32, 'worker-' + 'x' * 32,
                        'deploy-' + 'x' * 32, workshop_channel_id='50', fri_token=FRI,
                        agent_channels=f'{CHANNEL},{OTHER_CHANNEL},557', test_guild_id='777', test_channel_id='78')
    app = create_app(settings)
    return Controller(app, settings), TestClient(app), app.state.store


def body(**changes):
    return ContextRequest(**{'guild_id': GUILD, 'user_id': USER, 'channel_id': CHANNEL, 'conversation_id': CONVERSATION,
                             **changes})


def raw(client, **changes):
    """What the route itself answers, for the same scope."""
    return client.post('/chat/context', headers={'Authorization': 'Bearer ' + FRI}, json=body(**changes).model_dump(mode='json'))


def seed(store, client, conversation=CONVERSATION):
    """One of every part in `conversation` for the member: exchanges (one in a burst, one drawing on a friend's
    words), a profile note and a conversation note, an exchange elsewhere, a pending question, research, a fact,
    a request, an open loop and a member summary."""
    def save(text, ago, user=USER, conv=conversation, **kw):
        return store.save_chat(GUILD, conv, user, 0, text, kw.pop('reply', 'okay'), 'm', 'high', provenance=kw.pop('provenance', []),
                               source=kw.pop('source', None) or src(ago, user=user, channel=conv.split(':')[1]), **kw)
    server = conversation.startswith('public:')
    first, second = src(50, channel=conversation.split(':')[1]), src(49, channel=conversation.split(':')[1])
    save('i like jazz lol', 60, audience='server' if server else 'conversation', notes=[{'category': 'music', 'evidence': 'i like jazz'}])
    save('i love chess', 55, notes=[{'category': 'hobbies', 'evidence': 'i love chess'}])
    save('and yeah', 49, source=second, burst=[{'source': first, 'text': 'hey'}, {'source': second, 'text': 'and yeah'}])
    save('what did sam mean', 40, provenance=[{'user_id': FRIEND, 'revision': 0}], reply_message_id='1578000000000000001')
    if server:
        save('i like techno', 30, conv='public:' + OTHER_CHANNEL, audience='server')
    save('whats the weather in paris', 20, web_receipt={'query': 'weather in paris', 'answer': 'rain', 'checked_at': '2026-12-05T10:00:00+00:00',
                                                          'sources': ['https://example.com/weather']})
    save('look up the rules for chess castling', 10, provenance=[{'user_id': FRIEND, 'revision': 0}], clarification={'goal': 'web', 'question': 'which edition do you mean?', 'topic': 'chess'})
    store.remember(GUILD, '9', 'the server likes tuesdays', 'https://discord.com/channels/444/555/1578000000000000009')
    assert client.post('/requests', headers={'Authorization': 'Bearer ' + FRI}, json={
        'guild_id': GUILD, 'user_id': USER, 'source_id': '1578000000000000002', 'source_url': '', 'body': 'add a dice command',
        'channel_id': '50'}).status_code == 200
    now = time.time()
    with store.connection() as db:
        db.execute("INSERT INTO fri_work VALUES ('w1',?,?,?,'a draft','body',1,'open',0,?,?,?)",
                   (GUILD, USER, conversation, now, now, now + 86400))
        db.execute("INSERT INTO fri_member_summaries VALUES (?,?,'talks about synths',0,'[]',?,?,?)",
                   (GUILD, USER, json.dumps([CONVERSATION]), now, now))
