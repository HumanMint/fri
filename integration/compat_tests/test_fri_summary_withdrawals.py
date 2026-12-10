"""Member summaries wait while Fri's withdrawal queue holds anything back and skip deleted messages."""
import asyncio

from compat_tests.test_fri_member_profiles import GENERAL, run, world
from compat_tests.test_fri_member_summaries import settled, summarizer
from fri.fri_member_summary import build
from fri.fri_turn_withdrawal import SavedTurns

WORDS = ('fri raid tonight?', 'fri which build for it', 'fri the lavender bicycle plan stays between us')


async def exchanges(w):
    events = []
    for text in WORDS:
        event = w.message(GENERAL, text)
        await w.say(GENERAL, text, event=event)
        events.append(event)
    settled(w)
    return events


def claimed(w):
    return [path for path, _ in w.calls if path == '/agent/member-summary/claim']


def test_a_summary_waits_while_a_deleted_messages_withdrawal_is_still_queued(monkeypatch, tmp_path):
    async def scenario():
        import fri.fri_turn_withdrawal as withdrawal
        w = world(monkeypatch, tmp_path)
        try:
            events = await exchanges(w)
            seen = summarizer(monkeypatch, w)
            agent, api = w.fri.agent, w.fri.api

            async def timing_out(method, path, payload=None):
                if path.startswith('/chat/turn/withdraw'):
                    raise TimeoutError()
                return await api(method, path, payload)

            w.fri.api = timing_out
            agent.saved_turns.withdraw([events[2].id], 123, deleted=True)
            await asyncio.gather(*agent.saved_turns.tasks)
            assert str(events[2].id) in agent.saved_turns.pending
            assert await build(agent) is None and seen == [] and claimed(w) == []
            w.fri.api = api
            agent.saved_turns.retry()
            await asyncio.gather(*agent.saved_turns.tasks)
            assert not agent.saved_turns.pending
            monkeypatch.setattr(withdrawal, 'MARKED_SECONDS', 0)
            assert await build(agent) == {'kept': True} and len(seen) == 1
            assert 'lavender' not in str(seen[0]['data']) and 'raid' in str(seen[0]['data'])
        finally:
            await w.fri.close()
    run(scenario)


def test_a_message_changed_where_fri_never_heard_of_it_is_never_summarized(monkeypatch, tmp_path):
    async def scenario():
        w = world(monkeypatch, tmp_path)
        try:
            events = await exchanges(w)
            agent = w.fri.agent
            del w.posted[events[2].id]
            agent.saved_turns = SavedTurns(agent)
            seen = summarizer(monkeypatch, w)
            assert await build(agent) == {'kept': True}
            assert len(seen) == 1 and 'lavender' not in str(seen[0]['data']) and 'raid' in str(seen[0]['data'])
            await asyncio.gather(*agent.saved_turns.tasks)
            assert 'lavender' not in str(w.store.chat_context('123', f'public:{GENERAL}', '20')['turns'])
        finally:
            await w.fri.close()
    run(scenario)


def test_an_earlier_summary_one_of_whose_messages_is_gone_isnt_carried_on(monkeypatch, tmp_path):
    async def scenario():
        w = world(monkeypatch, tmp_path)
        try:
            events = await exchanges(w)
            seen = summarizer(monkeypatch, w)
            agent = w.fri.agent
            assert await build(agent) == {'kept': True}
            for text in ('fri raid went fine', 'fri next one friday'):
                await w.say(GENERAL, text)
            settled(w)
            with w.store.connection() as db:
                db.execute('DELETE FROM fri_member_summary_calls')
            del w.posted[events[2].id]
            assert await build(agent) == {'kept': True} and len(seen) == 2
            assert seen[1]['data']['previous_summary'] == ''
        finally:
            await w.fri.close()
    run(scenario)
