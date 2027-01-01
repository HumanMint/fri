"""What members tell Fri outright, or hours later, teaches; only the lesson a reaction was about is marked; plain words don't cost a lesson.
On the real embedded controller with Discord and the model stubbed (the harness of test_look_back)."""
import asyncio
import datetime as dt
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import discord
import pytest
from test_friend_memory import GUILD, OTHER, OWNER, SPEAKER
from test_look_back import MEANT, SHORT, add, chat, found, last_words, miss
from test_turn_latency import BOT, CHANNEL

from fri import fri_lookback
from fri.fri_actions import Actions
from fri.fri_chat import ChatResult

OPTIONS = 'Offer a couple of real options to pick from.'


def heard(outcome='unclear', told=(), relevant=(), **rest):
    return {**found(outcome, **rest), 'told': list(told), 'relevant_lessons': list(relevant)}


def test_direct_feedback_fri_just_answered_teaches_and_marks_nothing(tmp_path, monkeypatch):
    async def scenario(talk):
        await miss(talk, SPEAKER, 'fri how do i cook pasta', 'way too long', add(SHORT))
        mid = talk.says(SPEAKER, 'fri next time give me a couple of real options')
        talk.answer = lambda data: heard(told=[mid], relevant=data['fri_replies'][0]['lessons_used'], lesson=add(OPTIONS))
        await talk.fri_answers(mid, lambda data: 'got it')
        await talk.look()
        assert talk.looks[-1].data['fri_replies'][0]['lessons_used']
        assert {row['body']: (row['backers'], row['helped'], row['hurt']) for row in await talk.lessons()} == {SHORT: (1, 0, 0), OPTIONS: (1, 0, 0)}
        await talk.fri_answers(talk.says(OTHER, 'fri what should i watch'))
        assert talk.seen[-1].lessons == []  # Theirs alone.
        await talk.look()
        await talk.fri_answers(talk.says(SPEAKER, 'fri what should i watch'))
        assert set(talk.seen[-1].lessons) == {SHORT, OPTIONS}
        await talk.unlooked()
        with talk.env.fri.controller.app.state.store.connection() as db:
            assert db.execute('SELECT message_id FROM fri_lessons_sources s JOIN fri_lessons l ON l.id=s.item_id WHERE l.body=?', (OPTIONS,)).fetchone()[0] == mid
        await talk.forget(SPEAKER)
        assert await talk.lessons() == []
    chat(tmp_path, monkeypatch, scenario)


@pytest.mark.parametrize('told', [(), ('question',), ('reply', '5')])
def test_only_a_members_message_the_look_calls_feedback_teaches(tmp_path, monkeypatch, told):
    async def scenario(talk):
        mid = talk.says(SPEAKER, 'fri how do i cook pasta')
        talk.answer = lambda data: heard('missed', shown_by=[mid], told=[{'question': mid, 'reply': data['fri_replies'][0]['id']}.get(i, i) for i in told], lesson=add(SHORT))
        await talk.fri_answers(mid)
        await talk.look()
        assert [row['body'] for row in await talk.lessons()] == ([SHORT] if told == ('question',) else [])
    chat(tmp_path, monkeypatch, scenario)


def replies_to(talk, mid, old):
    talk.posts[int(mid)].reference = SimpleNamespace(message_id=old.id, channel_id=CHANNEL, guild_id=GUILD, resolved=old, cached_message=None,
                                                     type=discord.MessageReferenceType.reply)
    return mid


async def late_reply(talk, text):
    """OTHER asked something hours ago; SPEAKER now replies to what Fri answered then."""
    env = talk.env
    may = SimpleNamespace(view_channel=True, read_message_history=True, send_messages=True, add_reactions=True)
    env.post.channel.permissions_for = lambda _: may
    talk.monkeypatch.setattr(fri_lookback, 'WAIT', 3600)
    asked = talk.says(OTHER, 'fri how do i cook pasta')  # Somebody else's question, long ago.
    old = await talk.fri_answers(asked, lambda data: 'a very long story about pasta')
    old.author.id = BOT
    await talk.unlooked()
    env.agent.recent[CHANNEL].clear(), env.agent.drawn.clear()  # Hours later: gone from the live view.
    mid = talk.says(SPEAKER, text)
    return asked, old, replies_to(talk, mid, old)


async def its_source_goes(talk, how, asked, old):
    env = talk.env
    if how == 'post deleted':
        env.agent.unsent[old.id] = time.monotonic()
    elif how == 'author erased':
        await talk.forget(OTHER)
    elif how == 'author leaving':  # Said, but the controller hasn't heard yet.
        env.agent.forget(OTHER, erased=True)
    elif how:
        post = talk.posts[int(asked)]
        post.content, post.edited_at = 'fri hi', dt.datetime.now(dt.timezone.utc)
        env.agent.edit(CHANNEL, post, GUILD) if how == 'question edited' else env.agent.unsend(CHANNEL, [post.id], GUILD)
        await asyncio.sleep(0.1)  # Its withdrawal reaches the controller.


@pytest.mark.parametrize('when', ['before', 'meanwhile'])
@pytest.mark.parametrize('how', ['', 'post deleted', 'question edited', 'question deleted', 'author erased', 'author leaving'])
def test_a_reply_to_an_old_post_teaches_with_that_post_in_view_while_it_stands(tmp_path, monkeypatch, how, when):
    async def scenario(talk):
        env, answered, asked, old, mid = talk.env, [], *await late_reply(talk, 'that was way too long')

        async def answer(data):
            answered.append(data['messages'][0])
            if when == 'meanwhile':
                await its_source_goes(talk, how, asked, old)
            return heard('landed', told=[mid], lesson=add(SHORT), lore=[{'kind': 'inside_joke', 'topic': 'pasta', 'body': 'the pasta bit'}])
        talk.answer = answer
        monkeypatch.setattr(fri_lookback, 'WAIT', 0.3)
        await talk.fri_answers(mid, lambda data: 'my bad')
        if when == 'before':
            await its_source_goes(talk, how, asked, old)
        await talk.look()
        plain = how.startswith('question') and when == 'before'  # What they said still teaches, by itself.
        seen = [{'id': mid, 'by': 'member 2', 'text': 'that was way too long', **({} if plain else {'replied_to': 'a very long story about pasta'})}]
        assert answered == (seen if plain or not how or when == 'meanwhile' else [])
        assert [row['body'] for row in await talk.lessons()] == ([SHORT] if plain or not how else [])
        lore = await env.fri.api('POST', '/agent/memory/lore/list', {'guild_id': str(GUILD), 'user_id': str(OWNER)})
        assert bool(lore['items']) == plain  # With the old post read, a joke would outlive what that drew on.
    chat(tmp_path, monkeypatch, scenario)


@pytest.mark.parametrize('how', ['', 'author erased', 'author leaving'])
def test_forget_me_reaches_an_old_post_fri_answered_with_a_fixed_question(tmp_path, monkeypatch, how):
    """Such an answer names nobody it drew on, so nothing would tell in time that the old post's author left: it's never read."""
    async def scenario(talk):
        env, answered, asked, old, mid = talk.env, [], *await late_reply(talk, 'fri play something')

        async def respond(self, text, context, *, ready=None):
            await ready()
            return ChatResult(status='completed', reply='what song?', response_kind='reply', action={'kind': 'clarify', 'goal': 'play', 'question': 'what song?', 'topic': ''})
        talk.respond, talk.answer = respond, lambda data: answered.append(data) or heard()
        monkeypatch.setattr(Actions, 'available', AsyncMock(return_value={'clarify': {'goals': ['play']}}))  # Gene, who plays songs, isn't in this harness.
        monkeypatch.setattr(fri_lookback, 'WAIT', 0.3)
        sent = await talk.fri_answers(mid)
        turn, = env.agent.looks[CHANNEL]['turns'].values()
        assert sent.content == 'what song do you want?' and str(old.id) in turn['ids'] and set(turn['authors']) == {str(SPEAKER)}
        await its_source_goes(talk, how, asked, old)
        await talk.look()
        data, = answered
        assert data['messages'] == [{'id': mid, 'by': 'member 1', 'text': 'fri play something'}] and 'pasta' not in str(data)
    chat(tmp_path, monkeypatch, scenario)


@pytest.mark.parametrize('how', ['', 'author erased', 'author leaving'])
def test_an_old_post_whose_author_a_turn_does_not_name_is_never_read(tmp_path, monkeypatch, how):
    """What Fri noted about itself after such a fixed question brings the old post's ID into a later turn, still without that post's author."""
    async def scenario(talk):
        env, answered, asked, old, mid = talk.env, [], *await late_reply(talk, 'fri play something')

        async def respond(self, text, context, *, ready=None):
            await ready()
            return ChatResult(status='completed', reply='what song?', response_kind='reply', action={'kind': 'clarify', 'goal': 'play', 'question': 'what song?', 'topic': ''})
        talk.respond, talk.answer = respond, lambda data: heard('landed', self_model=[{'kind': 'taste', 'topic': 'music', 'body': 'likes loud guitars'}])
        monkeypatch.setattr(Actions, 'available', AsyncMock(return_value={'clarify': {'goals': ['play']}}))
        monkeypatch.setattr(fri_lookback, 'WAIT', 0.3)
        await talk.fri_answers(mid)
        await talk.look()
        env.agent.recent[CHANNEL].clear(), env.agent.drawn.clear()
        talk.respond, talk.answer = None, lambda data: answered.append(data) or heard()
        mid = talk.says(OWNER, 'fri keep it short next time')
        await talk.fri_answers(mid)
        replies_to(talk, mid, old)  # As an earlier message of the same burst does, which the turn doesn't look up.
        turn, = env.agent.looks[CHANNEL]['turns'].values()
        assert str(old.id) in turn['ids'] and not turn['fixed'] and str(OTHER) not in turn['authors']
        await its_source_goes(talk, how, asked, old)
        await talk.look()
        assert all('pasta' not in str(data) for data in answered) and (how or len(answered) == 1)
    chat(tmp_path, monkeypatch, scenario)


def test_a_reply_to_a_post_of_the_same_talk_keeps_its_jokes(tmp_path, monkeypatch):
    async def scenario(talk):
        talk.env.post.channel.permissions_for = lambda _: SimpleNamespace(view_channel=True, read_message_history=True, send_messages=True, add_reactions=True)
        monkeypatch.setattr(fri_lookback, 'WAIT', 0.5)
        first = await talk.fri_answers(talk.says(SPEAKER, 'fri rate pineapple pizza'), lambda data: 'a culinary felony')
        first.author.id = BOT
        talk.answer = lambda data: heard('landed', lore=[{'kind': 'inside_joke', 'topic': 'pizza', 'body': 'a culinary felony'}])
        await talk.fri_answers(replies_to(talk, talk.says(SPEAKER, 'lmao felony'), first), lambda data: 'signed into law')
        await talk.look()
        look, = talk.looks
        assert len(look.data['fri_replies']) == 2 and not any('replied_to' in m for m in look.data['messages'])
        lore = await talk.env.fri.api('POST', '/agent/memory/lore/list', {'guild_id': str(GUILD), 'user_id': str(OWNER)})
        assert [row['topic'] for row in lore['items']] == ['pizza']
    chat(tmp_path, monkeypatch, scenario)


@pytest.mark.parametrize('action', ['add', 'drop', 'change'])
def test_who_only_reacted_never_backs_what_another_member_said(tmp_path, monkeypatch, action):
    async def scenario(talk):
        if action != 'add':
            await miss(talk, OTHER, 'fri how do i cook pasta', 'way too long', add(SHORT))
        kept = await talk.lessons()
        mid = talk.says(SPEAKER, 'fri next time give me a couple of real options')
        talk.answer = lambda data: heard('landed', shown_by=[last_words(data)], told=[mid],
                                         lesson={'action': action, 'id': kept[0]['id'] if kept else '', 'text': '' if action == 'drop' else OPTIONS})
        monkeypatch.setattr(fri_lookback, 'WAIT', 0.05)
        await talk.fri_answers(mid, lambda data: 'got it, chef')
        talk.says(OTHER, 'lmao')
        await talk.look()
        lesson, = await talk.lessons()
        assert (lesson['body'], lesson['backers']) == (OPTIONS if action == 'add' else SHORT, 1)
        await talk.fri_answers(talk.says(SPEAKER if action == 'add' else OTHER, 'fri what should i watch'))
        assert talk.seen[-1].lessons == [lesson['body']]
        await talk.unlooked()
    chat(tmp_path, monkeypatch, scenario)


@pytest.mark.parametrize('outcome', ['missed', 'landed'])
def test_only_the_lesson_the_reaction_was_about_is_marked(tmp_path, monkeypatch, outcome):
    async def scenario(talk):
        for text in (SHORT, MEANT):
            await miss(talk, SPEAKER, 'fri how do i cook pasta', 'nah', add(text))
        ids = {row['body']: row['id'] for row in await talk.lessons()}
        before = {row['body']: (row['helped'], row['hurt']) for row in await talk.lessons()}
        for relevant in ([], [ids[SHORT]]):  # First a miss over something else, such as a wrong fact.
            talk.answer = lambda data, relevant=relevant: ({'action': 'none', 'id': '', 'text': '', 'draft': ''} if 'misses' in data  # The daily check.
                                                           else heard(outcome, shown_by=[last_words(data)], relevant=relevant))
            await talk.fri_answers(talk.says(SPEAKER, 'fri when was rome founded'))
            talk.says(SPEAKER, 'thats the wrong year')
            await talk.look()
            assert set([look for look in talk.looks if 'fri_replies' in look.data][-1].data['fri_replies'][0]['lessons_used']) == set(ids.values())
            after = {row['body']: (row['helped'], row['hurt']) for row in await talk.lessons()}
            assert after[MEANT] == before[MEANT] and (after == before) == (not relevant)
    chat(tmp_path, monkeypatch, scenario)


@pytest.mark.parametrize('ping', [f'<@{BOT}>', f'<@!{BOT}>', '@Fri'])
def test_a_ping_of_fri_itself_leaves_the_second_try_open(tmp_path, monkeypatch, ping):
    async def scenario(talk):
        plain = 'Give a straight answer, less dry.'
        mid = talk.says(SPEAKER, ping+' stop being so sarcastic')
        monkeypatch.setattr(fri_lookback, 'WAIT', 0.05)
        talk.answer = lambda data: {'text': plain} if 'avoid' in data else heard(told=[mid], lesson=add('Be less sarcastic in replies.'))
        await talk.fri_answers(mid)
        await talk.look()
        assert talk.looks[-1].data['avoid'] == ['sarcastic'] and [row['body'] for row in await talk.lessons()] == [plain]
        looks = len(talk.looks)
        for other in (f'<@{OTHER}> says stop being so sarcastic', 'fri call 55512345 and stop being so sarcastic', '@fri.smith stop being so sarcastic',
                      '@fri-bot stop being so sarcastic', 'ask alice@fri.com and stop being so sarcastic'):  # Anyone else's still closes it.
            mid = talk.says(OTHER, other)
            talk.answer = lambda data, mid=mid: heard(told=[mid], lesson=add('Be less sarcastic in replies.'))
            await talk.fri_answers(mid)
            await talk.look()
        assert len(talk.looks) == looks+5 and len(await talk.lessons()) == 1
    chat(tmp_path, monkeypatch, scenario)
