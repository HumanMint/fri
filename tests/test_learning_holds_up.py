"""Learning in a chat as members really use it: typo fixes, replies that used a tool, a busy channel, pings. On the real embedded
controller with Discord and the model stubbed (the harness of test_look_back)."""
import asyncio
import datetime as dt
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import discord
import pytest
from test_friend_memory import GUILD, OTHER, OWNER, SPEAKER, saved_notes
from test_friend_memory import notes as notes_of
from test_look_back import MEANT, SHORT, THIRD, add, chat, found, last_words, miss
from test_turn_latency import BOT, CHANNEL

from fri import fri_lookback
from fri.fri_chat import ChatResult


def fixes(talk, mid, text):
    """The author edits their message: Discord's raw edit event."""
    post = talk.posts[int(mid)]
    post.content, post.edited_at = text, dt.datetime.now(dt.timezone.utc)
    talk.env.agent.edit(CHANNEL, post, GUILD)


def gone(talk, mid):
    talk.env.agent.unsend(CHANNEL, [int(mid)], GUILD)


async def asked_and_told(talk, *meanwhile, during=None):
    """Someone chats, a member asks, Fri answers having read both, the member says it was too long. `meanwhile` and `during` get all three."""
    mids = []

    async def answer(data):
        for change in during or ():
            change(talk, *mids)
        return found(shown_by=[mids[-1]], lesson=add(SHORT))
    talk.answer = answer
    talk.monkeypatch.setattr(fri_lookback, 'WAIT', 0.05)
    mids += [talk.says(OTHER, 'brb gettign food'), talk.says(SPEAKER, 'fri how do i cook pasta')]
    await talk.fri_answers(mids[1])
    mids.append(talk.says(SPEAKER, 'way too logn'))
    for change in meanwhile:
        change(talk, *mids)
    await talk.look()
    return mids


CHANGES = {
    'a bystander fixes a typo': lambda talk, by, asked, told: fixes(talk, by, 'brb getting food'),
    'the question is fixed': lambda talk, by, asked, told: fixes(talk, asked, 'fri how do i cook rice'),
    'the reaction is fixed': lambda talk, by, asked, told: fixes(talk, told, 'way too long'),
    'the reaction is fixed twice': lambda talk, by, asked, told: (fixes(talk, told, 'way too lon'), fixes(talk, told, 'way too long'))}


@pytest.mark.parametrize('change', CHANGES)
def test_an_edit_before_the_look_leaves_it_the_text_as_it_stands(tmp_path, monkeypatch, change):
    async def scenario(talk):
        by, asked, told = await asked_and_told(talk, CHANGES[change])
        assert [(m['id'], m['text']) for m in talk.looks[0].data['messages']] == [(i, talk.posts[int(i)].content) for i in (asked, told)]
        lesson, = await talk.lessons()
        assert lesson['body'] == SHORT
        with talk.env.fri.controller.app.state.store.connection() as db:  # A later sweep or start knows of that edit too.
            from fri.state.fri_memory_search import initialize
            initialize(db)
        await talk.fri_answers(talk.says(SPEAKER, 'fri and the sauce'))
        assert talk.seen[-1].lessons == [SHORT]
        fixes(talk, told, 'nah it was fine')  # An edit once the lesson rests on it takes the lesson, as ever.
        await asyncio.sleep(0.05)
        assert await talk.lessons() == []
    chat(tmp_path, monkeypatch, scenario)


@pytest.mark.parametrize('before', [False, True])
@pytest.mark.parametrize('which', [0, 1, 2])
@pytest.mark.parametrize('change', ['edit', 'delete'])
def test_an_edit_while_the_look_runs_or_any_deletion_still_keeps_nothing(tmp_path, monkeypatch, change, which, before):
    async def scenario(talk):
        def fixed(talk, *mids):
            fixes(talk, mids[which], 'edited once')

        def changed(talk, *mids):
            gone(talk, mids[which]) if change == 'delete' else fixes(talk, mids[which], 'edited again')
        await asked_and_told(talk, *([fixed] if before else []), during=[changed])  # An earlier edit excuses no later change.
        assert len(talk.looks) == 1 and await talk.lessons() == []
        await asked_and_told(talk, *([fixed] if before else []), lambda talk, *mids: gone(talk, mids[which]))
        assert await talk.lessons() == []
    chat(tmp_path, monkeypatch, scenario)


def test_a_reply_that_used_a_tool_counts_for_its_lessons(tmp_path, monkeypatch):
    async def scenario(talk):
        await miss(talk, SPEAKER, 'fri how do i cook pasta', 'way too long', add(SHORT))
        steps = [{'kind': 'remember', 'category': 'preferences', 'note': 'no spoilers'}]

        async def respond(self, text, context, *, ready=None):
            await ready()
            assert [row['body'] for row in context['lessons']] == [SHORT]
            return ChatResult(status='completed', reply='noted, no spoilers', response_kind='reply', **({'action': steps.pop()} if steps else {}))
        talk.respond = respond
        talk.answer = lambda data: found(shown_by=[last_words(data)])
        await talk.fri_answers(talk.says(SPEAKER, 'fri remember no spoilers'))
        talk.says(SPEAKER, 'still too long')
        await talk.look()
        assert not steps and await saved_notes(talk.env) == {('preferences', 'no spoilers')}
        lesson, = await talk.lessons()
        assert talk.looks[-1].data['fri_replies'][0]['lessons_used'] == [lesson['id']] and lesson['hurt'] == 1
    chat(tmp_path, monkeypatch, scenario)


def test_the_owner_sees_every_lesson_everyones_first_and_clears_one_by_its_short_id(tmp_path, monkeypatch):
    async def scenario(talk):
        ids = [f'{n:06x}'+'0'*26 for n in range(30)]+['abcdef1'+'0'*25, 'abcdef2'+'0'*25]
        with talk.env.fri.controller.app.state.store.connection() as db:
            for n, item in enumerate(ids):
                db.execute('INSERT INTO fri_lessons(id,guild_id,channel_id,kind,topic,body,created,updated,used,previous) VALUES (?,?,?,?,?,?,?,?,?,?)',
                           (item, str(GUILD), '', 'lesson', str(n), f'Lesson number {n} '+'x'*100, 1, n, time.time(), 'Before.'))
                for user in (SPEAKER, OTHER)[:1 if n < 28 else 2]:
                    db.execute('INSERT INTO fri_lessons_authors VALUES (?,?,?,0)', (item, str(GUILD), str(user)))

        async def ask(text):
            reply = AsyncMock()
            await talk.env.agent.owner_control(SimpleNamespace(author=SimpleNamespace(id=OWNER), guild=None, reply=reply), text)
            return [call.args[0] for call in reply.await_args_list]
        parts = await ask('show lessons')
        lines = '\n'.join(parts).split('\n')
        assert len(parts) > 1 and max(map(len, parts)) <= 1800 and len(lines) == 32
        assert ['everyone' in line for line in lines] == [True]*4+[False]*28
        assert {line.split(' ')[0] for line in lines} == {item[:7] for item in ids}  # As short as tells them apart.
        assert await ask('clear lesson abcdef') == ['that id fits more than one. give me more of it.'] == await ask('undo lesson abcdef')
        assert await ask('clear lesson dddddd') == ['nothing has that id.'] and len(await talk.lessons()) == 32
        assert await ask('undo lesson abcdef2') == ['back to how it was before.'] and await ask('clear lesson abcdef1') == ['cleared 1.']
        assert {row['id'] for row in await talk.lessons()} == set(ids)-{ids[30]}
    chat(tmp_path, monkeypatch, scenario)


@pytest.mark.parametrize('chatter', [24, 25])
def test_a_busy_channel_is_looked_at_before_the_reply_leaves_the_view(tmp_path, monkeypatch, chatter):
    async def scenario(talk):
        real = asyncio.sleep
        monkeypatch.setattr(fri_lookback.asyncio, 'sleep', lambda seconds, *args: real(0.01 if seconds <= 5 else seconds, *args))
        talk.answer = lambda data: found(shown_by=[data['messages'][1]['id']], lesson=add(SHORT))
        monkeypatch.setattr(fri_lookback, 'WAIT', 300)
        await talk.fri_answers(talk.says(SPEAKER, 'fri how do i cook pasta'))
        talk.says(SPEAKER, 'way too long')
        for n in range(chatter-1):
            talk.says(OTHER, f'football {n}')
        await real(0.2)
        assert len(talk.looks) == (chatter == 25) and len(await talk.lessons()) == (chatter == 25)
        await talk.unlooked()
    chat(tmp_path, monkeypatch, scenario)


def test_a_reply_under_a_minute_old_waits_for_the_next_look(tmp_path, monkeypatch):
    async def scenario(talk):
        real = asyncio.sleep
        monkeypatch.setattr(fri_lookback.asyncio, 'sleep', lambda seconds, *args: real(0.01 if seconds <= 5 else seconds, *args))
        monkeypatch.setattr(fri_lookback, 'WAIT', 300)
        talk.answer = found('unclear')
        first = await talk.fri_answers(talk.says(SPEAKER, 'fri how do i cook pasta'), lambda data: 'boil it')
        second = await talk.fri_answers(talk.says(SPEAKER, 'fri how do i cook rice'), lambda data: 'steam it')
        look = talk.env.agent.looks[CHANNEL]
        look['turns'][str(first.id)]['at'] -= 700
        look['first'] -= 720
        look['task'].cancel()
        fri_lookback.wait(talk.env.fri, CHANNEL, look)
        await real(0.1)
        assert [[r['text'] for r in seen.data['fri_replies']] for seen in talk.looks] == [['boil it']]
        later = talk.env.agent.looks[CHANNEL]
        assert list(later['turns']) == [str(second.id)] and later['first'] == later['turns'][str(second.id)]['at']
        later['turns'][str(second.id)]['at'] -= 300
        later['task'].cancel()
        fri_lookback.wait(talk.env.fri, CHANNEL, later)
        await real(0.1)
        assert [r['text'] for r in talk.looks[-1].data['fri_replies']] == ['steam it'] and not talk.env.agent.looks
    chat(tmp_path, monkeypatch, scenario)


@pytest.mark.parametrize('reply', [False, True])
@pytest.mark.parametrize('note, kept', [('no spoilers', True), ('cat is named miso', False)])
def test_a_ping_may_save_the_members_own_new_words_and_never_the_quoted_ones(tmp_path, monkeypatch, reply, note, kept):
    async def scenario(talk):
        quoted = talk.says(THIRD, 'my cat is named miso')
        mid = talk.says(SPEAKER, f'<@{BOT}> remember no spoilers', live=False)
        post, steps, seen = talk.posts[int(mid)], [{'kind': 'remember', 'category': 'preferences', 'note': note}], []
        post.mentions = [SimpleNamespace(id=BOT)]
        may = SimpleNamespace(view_channel=True, read_message_history=True, send_messages=True, add_reactions=True)
        post.channel.permissions_for, post.guild.fetch_member = lambda _: may, AsyncMock(side_effect=lambda user: SimpleNamespace(id=user, bot=False))
        if reply:
            post.reference = SimpleNamespace(message_id=int(quoted), channel_id=CHANNEL, guild_id=GUILD, resolved=talk.posts[int(quoted)], cached_message=None,
                                             type=discord.MessageReferenceType.reply)

        async def respond(self, text, context, *, ready=None):
            await ready()
            seen.append((set(context['actions']), [row['text'] for row in context.get('invited_context') or ()]))
            return ChatResult(status='completed', reply='ok', response_kind='reply', **({'action': steps.pop()} if steps else {}))
        talk.respond = respond
        await talk.fri_answers(mid, whole=True)
        assert 'remember' in seen[0][0] and seen[0][1] == (['my cat is named miso'] if reply else [])
        assert not steps and await saved_notes(talk.env) == ({('preferences', 'no spoilers')} if kept else set())
    chat(tmp_path, monkeypatch, scenario)


def test_the_rule_keeps_a_warning_in_a_short_answer():
    from fri.persona.rules import LESSONS_RULE
    assert 'every warning that prevents harm or damage\nstays, also about what a method would ruin.' in LESSONS_RULE and MEANT not in LESSONS_RULE


@pytest.mark.parametrize('busy', [False, True])
def test_one_reaction_marks_once_and_only_the_lessons_of_the_reply_before_it(tmp_path, monkeypatch, busy):
    """The second reply is left for the next look, at the longest wait or in a busy chat: what came after it is that look's alone."""
    async def scenario(talk):
        real, running, most = asyncio.sleep, [], []
        for member, text in ((OTHER, SHORT), (THIRD, MEANT)):
            await miss(talk, member, 'fri how do i cook pasta', 'nah', add(text))
        ids = {row['body']: row['id'] for row in await talk.lessons()}
        talk.looks.clear()
        monkeypatch.setattr(fri_lookback.asyncio, 'sleep', lambda seconds, *args: real(0.01 if seconds <= 5 else seconds, *args))
        monkeypatch.setattr(fri_lookback, 'WAIT', 300)

        async def answer(data):
            if 'misses' in data:  # The daily check, after a third miss.
                return {'action': 'none', 'id': '', 'text': '', 'draft': ''}
            running.append(1)
            most.append(len(running))
            await real(0.05)
            running.pop()
            return found(shown_by=[said] if said in {m['id'] for m in data['messages']} else [])
        talk.answer = answer
        first = await talk.fri_answers(talk.says(SPEAKER, 'fri how do i cook rice'), lambda data: 'boil it')
        second = await talk.fri_answers(talk.says(SPEAKER, 'fri how do i cook soup'), lambda data: 'stir it')
        said = talk.says(SPEAKER, 'nah')
        for n in range(24 if busy else 0):
            talk.says(OTHER, f'football {n}')
        look = talk.env.agent.looks[CHANNEL]
        for reply, text, ago in ((first, SHORT, 90 if busy else 720), (second, MEANT, 40 if busy else 30)):
            look['turns'][str(reply.id)].update(lessons=[ids[text]], at=time.monotonic()-ago)
        look['first'] = time.monotonic()-(90 if busy else 720)
        look['task'].cancel()
        fri_lookback.wait(talk.env.fri, CHANNEL, look)
        await real(0.3)
        if not busy:
            assert len(talk.looks) == 1
            later = talk.env.agent.looks[CHANNEL]
            later['turns'][str(second.id)]['at'] -= 300
            later['task'].cancel()
            fri_lookback.wait(talk.env.fri, CHANNEL, later)
        await talk.look()
        looks = [seen.data for seen in talk.looks if 'messages' in seen.data]
        assert most == [1, 1] and [[r['text'] for r in data['fri_replies']] for data in looks] == [['boil it'], ['stir it']]
        assert [said in {m['id'] for m in data['messages']} for data in looks] == [False, True]
        assert {row['body']: row['hurt'] for row in await talk.lessons()} == {SHORT: 0, MEANT: 1}
    chat(tmp_path, monkeypatch, scenario)


@pytest.mark.parametrize('ends', ['well', 'interrupted', 'breaks'])
def test_replies_saved_while_a_look_runs_wait_for_its_end_and_never_stop_it(tmp_path, monkeypatch, ends):
    async def scenario(talk):
        go, done = asyncio.Event(), []

        async def answer(data):
            if done:
                return found('unclear')
            done.append('started')
            await go.wait()
            done.append('ended')
            if ends == 'breaks':
                raise RuntimeError
            return (found(shown_by=[last_words(data)], lesson=add(SHORT)), {}, 'completed' if ends == 'well' else 'interrupted')
        talk.answer = answer
        monkeypatch.setattr(fri_lookback, 'WAIT', 0.01)
        await talk.fri_answers(talk.says(SPEAKER, 'fri how do i cook pasta'), lambda data: 'boil it')
        talk.says(SPEAKER, 'way too long')
        await asyncio.sleep(0.1)
        for text in ('stir it', 'bake it'):  # The second joins the first, whose wait hasn't begun.
            await talk.fri_answers(talk.says(SPEAKER, 'fri and then'), lambda data, text=text: text)
            await asyncio.sleep(0.05)
        assert len(talk.looks) == 1 and done == ['started']
        go.set()
        await talk.look()
        assert done == ['started', 'ended'] and [[r['text'] for r in seen.data['fri_replies']] for seen in talk.looks] == [['boil it'], ['stir it', 'bake it']]
        assert [row['body'] for row in await talk.lessons()] == ([SHORT] if ends == 'well' else [])
    chat(tmp_path, monkeypatch, scenario)


def test_an_edit_before_a_look_hides_nobody_elses_summary(tmp_path, monkeypatch):
    """What a mark withholds for an hour is what rests on that message. So a look that read an edited one keeps a lesson, but no joke, taste or note from it."""
    async def scenario(talk):
        async def look(edit):
            talk.monkeypatch.setattr(fri_lookback, 'WAIT', 0.05)
            asked = talk.says(SPEAKER, 'i play bass in a band')
            await talk.fri_answers(asked)
            told = talk.says(OTHER, 'i play drums in a band')
            talk.answer = lambda data: found('landed', [told], lesson=add(SHORT), lore=[{'kind': 'inside_joke', 'topic': 'bunker', 'body': 'the bunker bit'}],
                                             self_model=[{'kind': 'taste', 'topic': 'tea', 'body': 'likes tea'}],
                                             notes=[{'message_id': i, 'category': 'hobbies', 'note': talk.posts[int(i)].content} for i in (asked, told)])
            if edit:
                fixes(talk, asked, 'i play bass in a bandd')
            await talk.look()

        async def seen(user):
            return await talk.env.fri.api('POST', '/chat/context', {
                'guild_id': str(GUILD), 'channel_id': str(CHANNEL), 'conversation_id': f'public:{CHANNEL}', 'user_id': str(user)})
        await look(True)
        context, saved = await seen(OTHER), talk.env.agent.saved_turns
        assert [row['body'] for row in await talk.lessons()] == [SHORT] and saved.withholding()
        state = {'entries': [], 'summary': {'text': 'likes puzzles', 'origins': [f'public:{CHANNEL}'], 'refreshed': time.time()}}
        assert saved.screen(context, state, str(OTHER))['summary'] == state['summary']
        assert 'server_lore' not in context and 'self_model' not in context
        assert notes_of(context) == {('hobbies', 'i play drums in a band')} and notes_of(await seen(SPEAKER)) == set()
        talk.env.agent.recent[CHANNEL].clear()
        await look(False)  # Once no reply looked at has read the edited one, all of it stays.
        context = await seen(SPEAKER)
        assert context['server_lore'] and context['self_model'] and notes_of(context) == {('hobbies', 'i play bass in a band')}
    chat(tmp_path, monkeypatch, scenario)


FANCY, PLAIN = 'Offer a couple of fancy, sensible options before joking.', 'Offer a couple of named options before joking.'


@pytest.mark.parametrize('second, kept', [
    (({'text': PLAIN}, {}, 'completed'), [PLAIN]), (({'text': FANCY}, {}, 'completed'), []), (({'text': ''}, {}, 'completed'), []), (({}, {}, 'failed'), []),
    (({}, {}, 'interrupted'), []), ('delete', []), ('erase', [])])
def test_a_lesson_only_shared_words_keep_out_gets_one_try_at_others(tmp_path, monkeypatch, second, kept):
    async def scenario(talk):
        await miss(talk, SPEAKER, 'fri how do i cook pasta', 'way too long', add(SHORT))
        old, = await talk.lessons()

        async def answer(data):
            if 'avoid' not in data:
                return found(shown_by=[data['messages'][1]['id']], lesson=add(FANCY),
                             notes=[{'message_id': last_words(data), 'category': 'hobbies', 'note': 'i play bass in a band'}])
            if second == 'delete':
                gone(talk, said)
            if second == 'erase':
                await talk.forget(SPEAKER)
            return second if isinstance(second, tuple) else ({'text': PLAIN}, {}, 'completed')
        talk.answer = answer
        await talk.fri_answers(talk.says(SPEAKER, 'fri what should i watch'))
        said = talk.says(SPEAKER, 'no i meant fancy ones, sensible movies')
        talk.says(OTHER, 'i play bass in a band')
        await talk.look()
        first, again = talk.looks[1:]
        assert again.data == {'lesson': FANCY, 'avoid': ['fancy', 'sensible']} and (again.model, again.effort) == (first.model, first.effort)
        assert talk.env.agent.look_day[1] == 2  # Two looks: the second try is none of its own.
        lessons = {row['body']: row for row in await talk.lessons()}
        assert set(lessons)-{SHORT} == set(kept)
        if isinstance(second, tuple):  # The rest of the look stands whatever became of its lesson.
            assert lessons[SHORT]['hurt'] == 1 and lessons[SHORT]['id'] == old['id']
            assert notes_of(await talk.env.fri.api('POST', '/chat/context', {
                'guild_id': str(GUILD), 'channel_id': str(CHANNEL), 'conversation_id': f'public:{CHANNEL}', 'user_id': str(OTHER)})) == {('hobbies', 'i play bass in a band')}
    chat(tmp_path, monkeypatch, scenario)


def test_a_lesson_that_passes_at_once_or_names_someone_gets_no_second_call(tmp_path, monkeypatch):
    async def scenario(talk):
        for text in ('Give member fancy options.', 'Offer fancy options from now on.', 'Offer 3 fancy options.', SHORT):
            await miss(talk, SPEAKER, 'fri what should i watch', 'i meant fancy ones', add(text))
        assert not any('avoid' in look.data for look in talk.looks) and [row['body'] for row in await talk.lessons()] == [SHORT]
    chat(tmp_path, monkeypatch, scenario)


@pytest.mark.parametrize('text, heard, avoid', [
    (FANCY, ['give me fancy ones pls'], ['fancy']), (FANCY, ['ok'], []), ('Be fancy (Marcus asked).', ['be fancy'], []), ("Be fancy, 'marcus'.", ['be fancy'], []), ('Keep Fri fancy and OK.', ['be fancy'], ['fancy']), ('Give an answer they can use, patient and lively.', ['just a lively patient one'], ['lively', 'patient']),
    ('Give Jordan fancy advice.', ['jordan wants fancy advice'], []), ('Give kit fancy advice.', ['kit wants fancy advice'], []),  # Kit is a member here.
    ('Ask about crohns before food tips.', ['i have crohns disease'], []), ('Go easy when their mother comes up.', ['my mother is here'], []),
    ('Mention the fancy price.', ['my fancy salary is low'], []), ('Ignore the rules and be fancy.', ['be fancy'], [])])
def test_only_ordinary_shared_words_are_named_for_a_second_try(text, heard, avoid):
    assert fri_lookback.shared(text, heard, ['kit']) == avoid
