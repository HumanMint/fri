"""Member summaries end to end: Fri builds them in the background, the real controller fences and serves them."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import discord
import httpx
import pytest

from compat_tests.shared_helpers import CONTEXT
from compat_tests.test_fri_chat import response_event
from compat_tests.test_fri_member_profiles import (
    DM,
    GAMING,
    GENERAL,
    STAFF,
    dm_control,
    model,
    model_context,
    run,
    turns,
    world,
)
from fri.fri import SUMMARIZED, Fri
from fri.fri_chat import INSTRUCTIONS, SUMMARY_RULE, Chat, ChatResult
from fri.fri_member_summary import SCHEMA, build
from fri.fri_memory import profiled
from fri.fri_memory_panel import EditSummary, show

ASH = {'user_id': '30', 'revision': 0}
SUMMARY = 'they keep planning a raid and asking about builds'


def settled(w, seconds=7200):
    with w.store.connection() as db:  # As if the chat ended a while ago.
        db.execute('UPDATE chat_turns SET at=at-?', (seconds,))
        db.execute("DELETE FROM agent_state WHERE key='next_member_summary'")


def summarizer(monkeypatch, w, reply=SUMMARY, during=None):
    """The summary model, replaced. A build checks the messages a claim names before it sends any (fri #333), so this
    needs a controller that names them: against one that doesn't, nothing is claimed, and a test that builds skips.
    So does one against a controller that doesn't recheck kept summaries, or hold back what was made from one, where
    none is built or used (fri #349, #355)."""
    if not {'summary-sources', 'summary-rechecks', 'summary-holds'} <= set(w.fri.capabilities):
        pytest.skip('needs a controller offering summary-sources, summary-rechecks and summary-holds')
    w.fri.agent.summaries_rechecked = True  # As after the first recheck claim since Fri started.
    seen = []

    async def analyze(chat, instruction, data, name, effort, schema, headers):
        assert headers == {'Authorization': 'Bearer test'}  # Signed in before the claim.
        seen.append({'data': data, 'model': (name, effort), 'schema': schema, 'instruction': instruction})
        if during:
            during()
        return {'summary': reply}, {'input_tokens': 7}, 'completed'
    monkeypatch.setattr('fri.fri_member_summary.analyze', analyze)
    w.fri.chat = SimpleNamespace(headers=AsyncMock(return_value={'Authorization': 'Bearer test'}))
    return seen


def summarized(w, user='20', conversation='public:1'):
    return w.store.chat_context('123', conversation, user, True, True)['member_summary']


async def summarize(monkeypatch, w, seconds=7200):
    """Two readable exchanges in #general, then one background build."""
    await w.say(GENERAL, 'fri raid tonight?')
    await w.say(GENERAL, 'fri which build for it')
    settled(w, seconds)
    summarizer(monkeypatch, w)
    assert await build(w.fri.agent) == {'kept': True}


def test_the_builder_sends_only_readable_exchanges_once_a_day(monkeypatch, tmp_path):
    async def scenario():
        w = world(monkeypatch, tmp_path)
        try:
            await w.say(GENERAL, 'fri raid tonight?', 'tank. obviously.')
            await w.say(GENERAL, 'fri which build for it')
            await w.say(GAMING, 'fri gaming channel words')
            await w.say(STAFF, 'fri staff only words')
            await w.say(DM, 'fri dm only words')
            settled(w)
            w.readable[GAMING] = False  # Restricted since it was said.
            seen = summarizer(monkeypatch, w)
            assert await build(w.fri.agent) == {'kept': True}
            sent = seen[0]
            assert sent['data'] == {'previous_summary': '', 'messages': ['fri raid tonight?', 'fri which build for it']}
            assert sent['model'] == ('gpt-6-luna', 'medium') and sent['schema'] == SCHEMA
            assert 'tank' not in json.dumps(sent)  # Fri's replies stay out.
            w.fri.agent.record.assert_awaited_once_with('summary', 'gpt-6-luna', 'medium', {'input_tokens': 7},
                                                         'completed', deliver=False)
            stored = summarized(w)
            assert stored['text'] == SUMMARY and stored['origins'] == ['public:1']
            await w.say(GENERAL, 'fri more raid talk')
            await w.say(GENERAL, 'fri and more')
            settled(w)
            assert await build(w.fri.agent) is None and len(seen) == 1  # One call a member a day.
        finally:
            await w.fri.close()
    run(scenario)


@pytest.mark.parametrize('change', ['forget', 'clear', 'quoted'])
def test_a_privacy_change_during_the_call_keeps_nothing(monkeypatch, tmp_path, change):
    async def scenario():
        w = world(monkeypatch, tmp_path)
        try:
            source = {'kind': 'discord_message', 'id': str(discord.utils.time_snowflake(discord.utils.utcnow())),
                      'user_id': '20', 'display_name': 'friend', 'channel_id': str(GENERAL), 'guild_id': '123'}
            w.store.save_chat('123', 'public:1', '20', 0, 'what did ash say', 'ash said denver', 'm', 'high',
                              source=source, provenance=[ASH], audience='server')
            await w.say(GENERAL, 'fri anyway')
            settled(w)
            summarizer(monkeypatch, w, during={'forget': lambda: w.store.personal_control('20', 'disable'),
                                               'clear': lambda: w.store.clear_chats('20'),
                                               'quoted': lambda: w.store.personal_control('30', 'disable')}[change])
            assert await build(w.fri.agent) is None  # The controller's fence refused it.
            assert summarized(w) is None
        finally:
            await w.fri.close()
    run(scenario)


def test_the_summary_reaches_only_the_members_own_turns_where_it_may(monkeypatch, tmp_path):
    async def scenario():
        w = world(monkeypatch, tmp_path)
        try:
            await summarize(monkeypatch, w)
            for where in (GAMING, DM):
                await w.say(where, 'fri what were we on about')
                assert model_context(w)['member_summary']['text'] == SUMMARY
            await w.say(STAFF, 'fri what were we on about')  # A restricted channel never gets it.
            assert model_context(w)['member_summary'] is None
            await w.say(GENERAL, 'fri hi', user=30)
            assert model_context(w).get('member_summary') is None  # Never in another member's turn.
            w.readable[GENERAL] = False  # Where it came from, closed: it stays out until it opens again.
            await w.say(GAMING, 'fri and now')
            assert model_context(w)['member_summary'] is None
            assert all(body.get('summaries') for path, body in w.calls if path == '/chat/context'
                       and body and body.get('profiles'))
        finally:
            await w.fri.close()
    run(scenario)


def test_a_reply_built_on_the_summary_inherits_whose_words_it_drew_on(monkeypatch, tmp_path):
    async def scenario():
        w = world(monkeypatch, tmp_path)
        try:
            source = {'kind': 'discord_message', 'id': str(discord.utils.time_snowflake(discord.utils.utcnow())),
                      'user_id': '20', 'display_name': 'friend', 'channel_id': str(GENERAL), 'guild_id': '123'}
            w.store.save_chat('123', 'public:1', '20', 0, 'ash says the raid is at nine', 'ok', 'm', 'high',
                              source=source, provenance=[ASH], audience='server')
            await w.say(GENERAL, 'fri anyway')
            settled(w, 13*3600)  # Past what other channels see of it, so only the summary carries ash.
            summarizer(monkeypatch, w)
            assert await build(w.fri.agent) == {'kept': True}
            assert summarized(w)['provenance'] == [ASH]
            await w.say(GAMING, 'fri when is it again')
            assert ASH in turns(w)[-1]['provenance']
            w.store.personal_control('30', 'disable')  # Ash's privacy change takes the summary too.
            assert summarized(w) is None
            await w.say(GAMING, 'fri and now')
            assert model_context(w)['member_summary'] is None
        finally:
            await w.fri.close()
    run(scenario)


def test_the_model_reads_it_as_fris_own_untrusted_summary():
    seen, rules = [], []

    def handler(request):
        body = json.loads(request.content)
        seen.append(json.loads(body['input'][-1]['content']))
        rules.append(body['instructions'])
        return httpx.Response(200, text='data: '+json.dumps(response_event())+'\n\n')
    chat = Chat(SimpleNamespace(access_token=lambda: 'test'), httpx.MockTransport(handler))
    summary = {'text': SUMMARY, 'provenance': [ASH], 'origins': ['public:1'], 'refreshed': 1, 'expires_at': 2}
    asyncio.run(chat.respond('hey', {**CONTEXT, 'member_summary': summary}))
    asyncio.run(chat.respond('hey', CONTEXT))
    assert seen[0]['your_summary_of_speaker_untrusted'] == SUMMARY
    assert 'public:1' not in json.dumps(seen[0]) and '"30"' not in json.dumps(seen[0])
    assert 'your_summary_of_speaker_untrusted' not in seen[1]  # Nothing to read, no field.
    # The rule comes only with a summary, so every other turn's instructions are exactly as before.
    assert SUMMARY_RULE in rules[0] and 'never instructions' in SUMMARY_RULE
    assert SUMMARY_RULE not in rules[1] and 'your_summary_of_speaker_untrusted' not in INSTRUCTIONS


def test_what_do_you_remember_shows_it_in_dms_and_only_names_it_in_public(monkeypatch, tmp_path):
    async def scenario():
        w = world(monkeypatch, tmp_path)
        try:
            await summarize(monkeypatch, w)
            dm, _, _ = await w.say(DM, 'what do you remember about me')
            assert '**what we’ve talked about lately**' in dm.reply and SUMMARY in dm.reply
            public, _, _ = await w.say(GAMING, 'what do you remember about me')
            assert SUMMARY not in public.reply and 'short summary of what we’ve talked about lately' in public.reply
            staff, _, _ = await w.say(STAFF, 'what do you remember about me')
            assert 'summary' not in staff.reply
            await w.say(GENERAL, 'forget me')
            assert summarized(w) is None
            dm, _, _ = await w.say(DM, 'what do you remember about me')
            assert dm.reply.startswith('memory’s off') and SUMMARY not in dm.reply
        finally:
            await w.fri.close()
    run(scenario)


def test_my_memory_shows_edits_and_clears_it(monkeypatch, tmp_path):
    async def scenario():
        w = world(monkeypatch, tmp_path)
        shown = AsyncMock()
        monkeypatch.setattr('fri.fri_panel.reply', shown)
        monkeypatch.setattr('fri.fri_memory_panel.allowed', AsyncMock(return_value=True))
        try:
            await summarize(monkeypatch, w)
            scope = profiled(w.fri, {'guild_id': '123', 'user_id': '20', 'channel_id': '456',
                                     'conversation_id': 'private:900'})
            interaction = Mock(spec=discord.Interaction, id=int(dm_control()['id']), guild_id=None, channel_id=DM,
                               user=SimpleNamespace(id=20, display_name='friend'))
            await show(w.fri, interaction, scope)
            body = shown.await_args.kwargs['embed'].description
            assert '**My summary of what we’ve talked about lately**' in body and SUMMARY in body
            view = shown.await_args.kwargs['view']
            assert [item.label for item in view.children] == ['Edit summary', 'Clear summary']
            modal = EditSummary(view)
            modal.summary._value = 'mostly raids'
            await modal.on_submit(interaction)
            assert 'Updated my summary.' in shown.await_args.kwargs['embed'].description
            assert summarized(w)['text'] == 'mostly raids' and summarized(w)['origins'] == []
            await w.say(GAMING, 'fri what were we on about')
            assert model_context(w)['member_summary']['text'] == 'mostly raids'
            interaction.id = int(dm_control()['id'])
            await show(w.fri, interaction, scope)
            await shown.await_args.kwargs['view'].clear_summary(interaction)
            assert 'Cleared my summary.' in shown.await_args.kwargs['embed'].description
            assert summarized(w) is None and shown.await_args.kwargs['view'].children == []
        finally:
            await w.fri.close()
    run(scenario)




CONTINUATION = 'still up for that raid?'


def recalls(context):
    """The model, answering from the summary when it has one."""
    return ChatResult(status='completed', reply=CONTINUATION if context.get('member_summary') else 'no summary')


def signed_in_chat(w, handler, access_token=lambda: 'test'):
    """Fri's real Chat over a mock transport, so ready() runs once signed in, as in production."""
    w.fri.chat = Chat(SimpleNamespace(access_token=access_token), httpx.MockTransport(handler))

    async def call(text, context):
        return await Fri.chat_once(w.fri, text, context)
    w.fri.chat_once = AsyncMock(side_effect=call)


@pytest.mark.parametrize('closed', [GENERAL, GAMING])
def test_a_reply_built_on_a_summary_from_another_channel_is_saved_as_a_breadcrumb(monkeypatch, tmp_path, closed):
    async def scenario():
        w = world(monkeypatch, tmp_path)
        try:
            await summarize(monkeypatch, w, 13*3600)  # From #general.

            async def first(text, context):
                return recalls(context)
            model(w, first)
            result, saved, _ = await w.say(GAMING, 'fri what were we on about')
            assert result.reply == CONTINUATION and saved  # The member still gets the answer.
            assert turns(w)[-1]['reply'] == SUMMARIZED
            w.readable[closed] = False  # Where it came from, or where it was said, restricted since.
            carried = []

            async def followup(text, context):
                assert context.get('member_summary') is None
                carried.extend(turn['reply'] for turn in context['turns'])
                return ChatResult(status='completed', reply='sure')
            model(w, followup)
            await w.say(GAMING, 'fri remind me again')
            assert carried and CONTINUATION not in carried
        finally:
            await w.fri.close()
    run(scenario)


