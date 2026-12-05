import json
import time
from unittest.mock import patch

import pytest

from fri.fri_web import cite_reply
from fri.state.fri_research import ResearchReceipt
from fri.state.store import Conflict, Store
from tests.state.test_gene_controls import control_body

RECEIPT = {'query': 'Python release', 'answer': 'Public facts only.',
           'sources': ['https://www.python.org/downloads/'], 'checked_at': '2026-10-19T20:00:00+00:00'}


def save(store, receipt=RECEIPT, revision=0):
    return store.save_chat('123', 'public:1', '20', revision, 'fri lookup '+receipt['query'],
        'Earlier check: web_search', 'model', 'high', source=control_body()['source'], web_receipt=receipt)


def test_research_is_scoped_limited_dated_and_survives_restart(store):
    for i in range(5):
        save(store, {**RECEIPT, 'query': f'Python release {i}'})
    restarted = Store(store.path)
    saved = restarted.chat_context('123', 'public:1', '20')['web_research']
    assert [r['query'] for r in saved] == ['Python release 4', 'Python release 3', 'Python release 2']
    for guild, channel, user in [('777', 'public:1', '20'), ('123', 'public:2', '20'),
                                  ('123', 'public:1', '30'), ('123', 'private:1', '20')]:
        assert restarted.chat_context(guild, channel, user)['web_research'] == []
    assert saved[0]['checked_at'] == RECEIPT['checked_at']
    with store.connection() as db:
        db.execute('UPDATE web_research SET created=?', (time.time()-86401,))
    store.status()  # Expiration also runs when nobody chats.
    assert restarted.chat_context('123', 'public:1', '20')['web_research'] == []


@pytest.mark.parametrize('privacy', ['clear', 'disable', 'erase'])
def test_privacy_removes_saved_research_and_cannot_be_revived_in_flight(store, privacy):
    save(store)
    if privacy == 'clear':
        store.clear_chats('20')
    elif privacy == 'disable':
        store.personal_control('20', 'disable')
    else:
        store.erase_user('20')
    assert not store.chat_context('123', 'public:1', '20')['web_research']
    with pytest.raises(Conflict):
        save(store)
    if privacy != 'clear':
        save(store, revision=store.chat_context('123', 'public:1', '20')['revision'])
        assert not store.chat_context('123', 'public:1', '20')['web_research']


def test_research_cannot_store_reasoning_private_urls_or_export_old_context(store):
    for receipt in ({**RECEIPT, 'reasoning': 'private thinking'},
                    {**RECEIPT, 'sources': ['http://localhost/secrets']},
                    {**RECEIPT, 'checked_at': '2026-10-19'},):
        with pytest.raises(ValueError):
            ResearchReceipt.model_validate(receipt)
    with pytest.raises(ValueError):
        store.save_chat('123', 'public:1', '20', 0, 'hey fri', '', 'model', 'high', web_receipt=RECEIPT)


def test_normal_answers_hide_sources_without_losing_readable_labels():
    receipt = {'sources': ['https://www.python.org/downloads/', 'https://docs.python.org/3/']}
    reply = ('check the [release](https://www.python.org/downloads/) and [docs](https://docs.python.org/3/). '
             'this [invented link](https://example.com/fake) is invalid.\n\n'
             'Sources:\n[source 1](https://www.python.org/downloads/) · [source 2](https://docs.python.org/3/)')
    result = cite_reply(reply, receipt)
    assert 'check the release and docs' in result and 'https://' not in result
    assert 'source 1' not in result and 'Sources:' not in result and 'example.com' not in result
    assert result.endswith('invalid.')
    assert 'http' not in cite_reply('https://unverified.example/fake', receipt)
    assert cite_reply('plain answer', receipt) == 'plain answer'


def test_explicit_sources_are_bounded_and_do_not_need_model_to_reproduce_urls():
    sources = ['https://example.com/'+str(i)+'x'*300 for i in range(8)]
    reply = cite_reply('x'*1800, {'sources': sources}, include_sources=True)
    assert len(reply) <= 1800 and sources[0] in reply and 'saved links' in reply
    assert 'source 1' not in reply


def test_requested_links_are_clear_and_only_from_verified_receipt():
    url = 'https://safebooru.donmai.us/posts/123'
    receipt = {'sources': [url]}
    reply = cite_reply('here it is', receipt, include_sources=True)
    assert f'[view original artwork](<{url}>)' in reply
    inline = cite_reply(f'[the artwork]({url}) and [invented](https://evil.example/)', receipt, include_sources=True)
    assert inline.count(url) == 1 and 'evil.example' not in inline
    assert 'view original artwork' not in inline  # No redundant sources footer.


def test_database_research_validation_has_no_model_or_auth_dependencies(tmp_path):
    import os
    import subprocess
    import sys
    from pathlib import Path
    root = Path(__file__).resolve().parents[1]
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


ASKED = 'can you explain the lantern heist quest in skyforge 3'
TOPIC = 'the lantern heist quest in skyforge 3'


def said(store, text=ASKED, user='20', reply='nothing verified yet'):
    """One saved exchange of `user`'s in public:1, and its source."""
    source = control_body(user_id=user)['source'] | {'user_id': user}
    store.save_chat('123', 'public:1', user, 0, text, reply, 'model', 'high', source=source, provenance=[])
    return source


def look_again(store, query=TOPIC, text='could you look that one up again', **options):
    from fri.state.fri_research import start
    current = control_body()['source']
    with store.connection() as db:  # Not chat_context: its pruning would hide the fences under test.
        revision = store._privacy_state(db, '20')[0]
    start(store, '123', 'public:1', '20', revision, current, text, query, **options)
    return current


def test_research_may_reuse_the_members_own_earlier_question_and_save_its_receipt(store):
    said(store)
    current = look_again(store)
    store.save_chat('123', 'public:1', '20', 0, 'could you look that one up again', 'checked', 'model', 'high',
                    source=current, web_receipt={**RECEIPT, 'query': TOPIC}, provenance=[])
    assert store.chat_context('123', 'public:1', '20')['web_research'][0]['query'] == TOPIC


@pytest.mark.parametrize('case', ['another_member', 'fri_reply', 'edited', 'deleted', 'memory_off', 'memory_still_off',
                                  'deleted_elsewhere', 'expired', 'older_revision', 'mention',
                                  'nowhere'])
def test_research_never_reuses_anything_but_the_members_own_current_saved_words(store, case):
    if case == 'another_member':
        said(store, user='30')
    elif case == 'fri_reply':
        said(store, text='what about that quest', reply='you mean '+TOPIC+'?')
    else:
        source = said(store)
    with store.connection() as db:
        row = dict(db.execute('SELECT * FROM chat_turns').fetchone())
    if case in ('edited', 'deleted', 'memory_off', 'memory_still_off'):
        if case.startswith('memory'):
            store.personal_control('20', 'disable')
            if case == 'memory_off':
                store.personal_control('20', 'enable')
            else:  # Said after the erasure, so only memory being off now fences it.
                row['source'] = json.dumps(control_body()['source'])
        else:
            store.withdraw_turn('123', 'public:1', '20', source['id'], deleted=case == 'deleted')
        with store.connection() as db:  # Still held, as a late save or an older controller could leave it: each fence holds.
            row['speaker_revision'] = store._privacy_state(db, '20')[0]
            db.execute('DELETE FROM chat_turns')
            db.execute(f'INSERT INTO chat_turns({",".join(row)}) VALUES ({",".join("?"*len(row))})', tuple(row.values()))
    elif case == 'deleted_elsewhere':  # A deletion fence alone, with no withdrawal of theirs recorded (yet).
        with store.connection() as db:
            db.execute('INSERT INTO chat_message_fences(guild_id,message_id,at,deleted) VALUES (?,?,?,1)',
                       ('123', source['id'], time.time()))
    elif case == 'expired':
        with store.connection() as db:
            db.execute('UPDATE chat_turns SET at=?', (time.time()-7*86400-1,))
    elif case == 'older_revision':  # Saved under privacy settings they've since changed.
        with store.connection() as db:
            db.execute('UPDATE chat_turns SET speaker_revision=-1')
    mention = {'mention': object()} if case == 'mention' else {}  # Its own check passes; only the source is at issue.
    with patch('fri.state.fri_mentions.check'), pytest.raises(ValueError, match='Research needs'):
        look_again(store, query='a topic nobody mentioned' if case == 'nowhere' else TOPIC, **mention)
    with store.connection() as db:
        assert not db.execute('SELECT 1 FROM web_requests').fetchone()


def test_current_message_and_older_fri_requests_are_unchanged(store):
    said(store)
    look_again(store, query='the harbor race in skyforge 3', text='look up the harbor race in skyforge 3')


def test_controller_advertises_research_from_own_turns():
    from fri.state.fri_protocol import compatible, contract
    assert 'research-own-turns' in contract()['capabilities'] and compatible(contract())
