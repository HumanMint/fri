"""Fri's look back after a conversation: what members' reactions teach, on the real embedded controller, with Discord and the model
stubbed (the harness of test_friend_memory). The model's answers here are made up: these tests are about the rules in code."""
import asyncio
import json
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import anthropic
import pytest
from test_claude_fallback import FakeClaude, claude, completed, status_error, step
from test_claude_fallback import chat as model_chat
from test_claude_fallback import message as claude_message
from test_friend_memory import GUILD, OTHER, OWNER, SPEAKER, NoTyping, run, saved_notes
from test_turn_latency import CHANNEL, message

from fri import fri_agent, fri_chat, fri_lookback
from fri.fri_chat import Chat, ChatResult
from fri.persona.assemble import assemble
from fri.persona.rules import LESSONS_RULE
from fri.state import fri_memory_store

__all__ = ['claude']  # The fixture.
REAL_RESPOND = Chat.respond
THIRD = SPEAKER + 9
LABELS = {'category': 'misunderstood', 'severity': 'medium', 'topic': 'tech_help', 'fix': 'answer_the_actual_question'}


def found(outcome='missed', shown_by=(), lesson=None, notes=(), lore=(), self_model=(), **labels):
    return {'outcome': outcome, 'shown_by': list(shown_by), 'labels': {**LABELS, **labels}, 'notes': list(notes), 'lore': list(lore),
            'self_model': list(self_model), 'lesson': lesson or {'action': 'none', 'id': '', 'text': ''}}


def add(text):
    return {'action': 'add', 'id': '', 'text': text}


class Chatting:
    """A channel where members talk and Fri answers through Agent.reply_once; `looks` holds what each look read."""

    def __init__(self, env, monkeypatch):
        self.env, self.posts, self.age, self.looks, self.answer = env, {}, 200, [], None
        self.respond = None  # Stands in for the model instead of fri_answers' own.
        self.meanwhile = None  # Called once the turn's context is read, right before the last checks.
        self.monkeypatch, self.seen, self.revisions = monkeypatch, [], {}
        env.agent.config.update(enabled=True, learning_enabled=True)
        monkeypatch.setattr(fri_lookback, 'WAIT', 0)

        async def fetch(identifier):
            return self.posts[int(identifier)]
        env.post.channel.fetch_message = fetch
        env.post.channel.typing = lambda: NoTyping()
        env.agent.member = AsyncMock(side_effect=lambda user, **_: SimpleNamespace(id=int(user)))
        env.agent.run = AsyncMock(side_effect=self.model)

    async def settings(self, **changes):
        agent = self.env.agent
        await self.env.fri.api('POST', '/agent/settings', {'changes': changes, 'version': agent.state['version'], 'user_id': str(OWNER), 'guild_id': str(GUILD)})
        agent.state = await self.env.fri.api('GET', '/agent/state')

    async def forget(self, user):
        await self.env.fri.api('POST', '/chat/memory/control', {'guild_id': str(GUILD), 'channel_id': str(CHANNEL), 'conversation_id': f'public:{CHANNEL}', 'user_id': str(user), 'action': 'disable'})
        self.env.agent.forget(user)

    def says(self, author, text, live=True):
        """`live=False`: only posted, for Fri's own message handler to take in (see arrives)."""
        self.age -= 1
        post = message(author, text, self.age)
        post.channel, post.guild = self.env.post.channel, self.env.post.guild
        self.posts[post.id] = post
        if live:
            self.env.agent.recent[CHANNEL].append({'id': str(post.id), 'user_id': str(author), 'name': post.author.display_name, 'text': text,
                                                   'at': time.time(), 'revision': self.revisions.get(author, 0), 'gene_error': False})
        return str(post.id)

    async def arrives(self, author, text):
        await self.env.agent.receive(self.posts[int(mid := self.says(author, text, live=False))])
        return mid

    async def fri_answers(self, mid, write=lambda data: 'ok', whole=False, since=None):
        """One whole turn. `write` stands in for the model: what it answers from the request's own data.
        `whole`: from the message's arrival on."""
        post = self.posts[int(mid)]
        self.age -= 1
        sent = message(999, '', self.age)
        self.posts[sent.id] = sent

        async def respond(chat, text, context, *, ready=None):
            if self.meanwhile:
                self.meanwhile()
            await ready()
            turn = fri_chat.legacy_turn(text, context)
            said = {role: ''.join(p.content for p in assemble(turn, provider='claude') if p.role.value == role) for role in ('system', 'developer')}
            assert said['developer'] == (LESSONS_RULE if context.get('lessons') else '')
            self.seen.append(SimpleNamespace(data=turn.data, system=said['system'], lessons=turn.data.get('lessons_from_reactions', [])))
            return ChatResult(status='completed', reply=write(turn.data), response_kind='reply')
        self.monkeypatch.setattr(Chat, 'respond', self.respond or respond)

        async def reply(content=None, **kwargs):
            sent.content, sent.channel, sent.guild, sent.edit = content, post.channel, post.guild, AsyncMock()
            return sent
        post.reply = reply
        self.env.agent.arrived[post.id] = time.time()
        if whole:
            await self.env.agent.receive(post)
            return sent
        await self.env.agent.reply_once(post, post.content, since=since or (self.env.agent.forgotten.get(post.author.id, 0), 0), addressed=True, dm=False)
        return sent

    async def model(self, role, instruction, data, schema, **options):
        self.looks.append(SimpleNamespace(instruction=instruction, data=data, **options))
        if options.get('erased') and await options['erased']():
            return {}, {}, 'erased'
        answer = self.answer(data) if callable(self.answer) else self.answer
        if asyncio.iscoroutine(answer):
            answer = await answer
        return answer if isinstance(answer, tuple) else (answer, {}, 'completed')

    async def unlooked(self):
        """The waiting looks end without looking, as at a restart."""
        for look in self.env.agent.looks.values():
            look['task'].cancel()
        self.env.agent.looks.clear()
        await self.look()

    async def look(self):
        await asyncio.gather(*self.env.agent.looking, return_exceptions=True)
        await asyncio.sleep(0)

    async def lessons(self):
        return (await self.env.fri.api('POST', '/agent/memory/lesson/list', {'guild_id': str(GUILD), 'user_id': str(OWNER)}))['items']


def chat(tmp_path, monkeypatch, scenario, on=True):
    async def go(env):
        talk = Chatting(env, monkeypatch)
        if on:
            await talk.settings(learning_enabled=True)
        await scenario(talk)
    run(tmp_path, monkeypatch, go)


async def through_gene(env, user):
    """`gene forgetme true`, or Red's own data deletion: Gene asks the controller, with its own token."""
    controller = env.fri.controller
    answer = await controller.client.post('/privacy/erase', json={'guild_id': str(GUILD), 'user_id': str(user)},
                                          headers={'Authorization': 'Bearer '+controller.settings.runtime_token})
    assert answer.status_code == 200


def last_words(data):
    return data['messages'][-1]['id']


async def miss(talk, author, asked, reaction, lesson):
    """A member asks, Fri answers, they react, the look keeps `lesson` or doesn't."""
    talk.answer = lambda data: found(shown_by=[last_words(data)], lesson=lesson)
    mid = talk.says(author, asked)
    talk.monkeypatch.setattr(fri_lookback, 'WAIT', 0.05)
    await talk.fri_answers(mid)
    said = talk.says(author, reaction)
    await talk.look()
    return said


SHORT, MEANT = 'Keep replies to a line or two.', 'Answer the actual question before joking.'


@pytest.mark.parametrize('reaction, lesson, before, after', [
    ('bro thats way too long', SHORT, 'a very long story about pasta', 'boil it. salt it.'),
    ('that’s not what i meant', MEANT, 'nice try chef', 'eight minutes')])
def test_a_reaction_changes_fris_next_reply_to_that_member(tmp_path, monkeypatch, reaction, lesson, before, after):
    async def scenario(talk):
        def write(data):
            return after if lesson in talk.seen[-1].lessons else before
        talk.answer = lambda data: found(shown_by=[last_words(data)], lesson=add(lesson))
        monkeypatch.setattr(fri_lookback, 'WAIT', 0.05)
        first = await talk.fri_answers(talk.says(SPEAKER, 'fri how do i cook pasta'), write)
        talk.says(SPEAKER, reaction)
        await talk.look()
        assert first.content == before
        assert (await talk.fri_answers(talk.says(OTHER, 'fri how do i cook rice'), write)).content == before  # One backer: nobody else yet.
        assert (await talk.fri_answers(talk.says(SPEAKER, 'fri and the sauce'), write)).content == after
        assert talk.seen[-1].lessons == [lesson] and talk.seen[-1].system == talk.seen[0].system
        look = talk.looks[0]
        assert look.model == 'gpt-6.1-terra' and look.effort == 'low'
        assert [m['text'] for m in look.data['messages']] == ['fri how do i cook pasta', reaction] and look.data['fri_replies'][0]['text'] == before
    chat(tmp_path, monkeypatch, scenario)


def test_a_second_member_who_reacts_the_same_way_makes_the_lesson_everyones(tmp_path, monkeypatch):
    async def scenario(talk):
        await miss(talk, SPEAKER, 'fri how do i cook pasta', 'way too long', add(SHORT))
        lesson, = await talk.lessons()
        assert lesson['backers'] == 1
        await miss(talk, OTHER, 'fri how do i cook rice', 'shorter man', {'action': 'support', 'id': lesson['id'], 'text': ''})
        assert talk.looks[-1].data['lessons'] == [{'id': lesson['id'], 'text': SHORT}]
        assert (await talk.lessons())[0]['backers'] == 2
        await talk.fri_answers(talk.says(THIRD, 'fri whats up'))
        assert talk.seen[-1].lessons == [SHORT]
    chat(tmp_path, monkeypatch, scenario)


@pytest.mark.parametrize('leaves', ['forget me', 'memory off in the panel', 'erased through Gene'])
@pytest.mark.parametrize('when', ['before the first', 'before a retry', 'before the second provider', 'after a tool call'])
def test_a_lesson_whose_backer_leaves_before_a_request_goes_out_is_not_in_it(tmp_path, monkeypatch, claude, when, leaves):
    """No message is withheld then, and the member Fri answers is somebody else. Real requests, on both providers."""
    async def scenario(talk):
        env, calls = talk.env, []
        await miss(talk, OTHER, 'fri how do i cook pasta', 'way too long', add(SHORT))
        lesson, = await talk.lessons()
        await miss(talk, THIRD, 'fri how do i cook rice', 'shorter man', {'action': 'support', 'id': lesson['id'], 'text': ''})
        monkeypatch.setattr(fri_lookback, 'WAIT', 3600)
        await talk.unlooked()
        env.agent.recent[CHANNEL].clear()  # Their words in view would stop the whole reply (see turn_provenance).
        FakeClaude.requests, FakeClaude.outcome = [], (
            status_error(anthropic.InternalServerError, 529) if when == 'before the second provider' else claude_message())
        subject, checks = model_chat((200, completed()), calls=calls), []

        async def leave():
            assert (await talk.lessons())[0]['backers'] == 2
            if leaves == 'erased through Gene':
                await through_gene(env, OTHER)
            else:
                await env.fri.api('POST', '/chat/memory/control', {'guild_id': str(GUILD), 'channel_id': str(CHANNEL), 'conversation_id': f'public:{CHANNEL}',
                                                                  'user_id': str(OTHER), 'action': 'disable'})
                env.agent.forget(OTHER, erased=leaves == 'forget me')
            assert await talk.lessons() == []

        async def respond(chat, text, context, *, ready=None):
            async def checked():
                checks.append(True)
                if len(checks) == (1 if when == 'before the first' else 2):
                    await leave()
                await ready()
            result = await REAL_RESPOND(subject, text, context, ready=checked)
            if when == 'before a retry' and len(checks) == 1:
                result = await REAL_RESPOND(subject, text, context, ready=checked)
            if when == 'after a tool call' and len(checks) == 1:  # As the runner goes on (see fri_runner.run).
                return await env.fri.chat_once(text, {**context, 'actions': {}, **{k: v for k, v in step().items() if k in ('initial_tools', 'initial_actions', 'tool_trace')}})
            return result
        talk.respond = respond
        await talk.fri_answers(talk.says(SPEAKER, 'fri and the sauce'))
        sent = [*FakeClaude.requests, *calls]  # Claude is asked first.
        assert len(sent) == (1 if when == 'before the first' else 2) and len(checks) == len(sent)
        assert [SHORT in json.dumps(request) for request in sent] == [True, False][-len(sent):]
        assert not any(name in json.dumps(sent) for name in ('backed_by', str(OTHER), str(THIRD)))
        await talk.unlooked()
    chat(tmp_path, monkeypatch, scenario)


def test_an_erasure_through_gene_counts_once_and_the_member_is_answered_after_it(tmp_path, monkeypatch):
    async def scenario(talk):
        env = talk.env
        await through_gene(env, SPEAKER)
        assert env.agent.forgotten == {SPEAKER: 1}
        await env.fri.api('POST', '/chat/memory/control', {'guild_id': str(GUILD), 'channel_id': str(CHANNEL), 'conversation_id': f'public:{CHANNEL}',
                                                          'user_id': str(SPEAKER), 'action': 'enable'})
        since = (1, (await env.agent.profile(CHANNEL, SPEAKER))['revision'])
        post = talk.posts[int(talk.says(SPEAKER, 'fri whats up'))]
        talk.revisions[SPEAKER] = since[1]
        env.agent.recent[CHANNEL][-1]['revision'] = since[1]
        sent = await talk.fri_answers(str(post.id), since=since)
        assert len(talk.seen) == 1 and sent.content == 'ok'
        await talk.unlooked()
    chat(tmp_path, monkeypatch, scenario)


def test_a_lesson_stays_when_someone_else_leaves(tmp_path, monkeypatch):
    async def scenario(talk):
        await miss(talk, SPEAKER, 'fri how do i cook pasta', 'way too long', add(SHORT))
        monkeypatch.setattr(fri_lookback, 'WAIT', 3600)
        talk.env.agent.forget(SPEAKER)  # Before the read: a lesson standing after it isn't touched by it.
        talk.meanwhile = lambda: talk.env.agent.forget(OTHER)
        await talk.fri_answers(talk.says(SPEAKER, 'fri and the sauce'))
        assert talk.seen[-1].lessons == [SHORT]
        await talk.unlooked()
    chat(tmp_path, monkeypatch, scenario)


def test_one_troll_in_five_messages_moves_only_what_fri_says_to_them(tmp_path, monkeypatch):
    async def scenario(talk):
        kept = set()
        for n, word in enumerate(('Reply in rhymes.', 'Reply angrily.', 'Reply backwards.', 'Reply twice.', 'Reply never.')):
            await miss(talk, SPEAKER, f'fri question {n}', 'no', add(word))
            kept |= {(row['body'], row['backers']) for row in await talk.lessons()}
        assert kept == {('Reply in rhymes.', 1), ('Reply angrily.', 1)}  # Two a day, whatever they say, and for them alone.
        await talk.fri_answers(talk.says(OTHER, 'fri whats up'))
        assert talk.seen[-1].lessons == []
    chat(tmp_path, monkeypatch, scenario)


@pytest.mark.parametrize('outcome, cite', [('ignored', True), ('unclear', True), ('missed', False)])
def test_silence_or_an_uncited_claim_teaches_nothing(tmp_path, monkeypatch, outcome, cite):
    async def scenario(talk):
        monkeypatch.setattr(fri_lookback, 'WAIT', 0.05)
        # The question itself, Fri's reply and an unknown ID are no reaction.
        talk.answer = lambda data: found(outcome, [last_words(data)] if cite else [data['messages'][0]['id'], data['fri_replies'][0]['id'], '5'], add(SHORT))
        await talk.fri_answers(talk.says(SPEAKER, 'fri how do i cook pasta'))
        talk.says(OTHER, 'anyway, football')
        await talk.look()
        assert len(talk.looks) == 1 and await talk.lessons() == []
    chat(tmp_path, monkeypatch, scenario)


@pytest.mark.parametrize('when', ['waiting', 'asking'])
@pytest.mark.parametrize('what', ['forget me', 'edit', 'delete', 'learning off', 'channel off the list'])
def test_what_changes_during_the_wait_or_the_call_is_never_learned_from(tmp_path, monkeypatch, when, what):
    async def scenario(talk):
        agent, posts = talk.env.agent, []

        async def change():
            mid = posts[0]
            if what == 'forget me':
                await talk.forget(SPEAKER)
            elif what == 'edit':
                agent.revised[int(mid)] = time.time()
            elif what == 'delete':
                agent.unsent[int(mid)] = time.monotonic()
            elif what == 'learning off':
                agent.state['config']['learning_enabled'] = False
            else:
                monkeypatch.setattr(agent, 'allowed', lambda channel: False)

        async def answer(data):
            if when == 'asking':
                await change()
            return found(shown_by=[posts[0]], lesson=add(SHORT))
        talk.answer = answer
        monkeypatch.setattr(fri_lookback, 'WAIT', 0.05)
        await talk.fri_answers(talk.says(SPEAKER, 'fri how do i cook pasta'))
        posts.append(talk.says(SPEAKER, 'way too long'))
        if when == 'waiting':
            await change()
        await talk.look()
        assert await talk.lessons() == []
        if when == 'waiting':  # Nor did the model read it.
            assert all('way too long' not in str(look.data) for look in talk.looks)
    chat(tmp_path, monkeypatch, scenario)


def test_a_lesson_whose_source_is_withheld_right_before_the_request_stays_out(tmp_path, monkeypatch):
    async def scenario(talk):
        said = await miss(talk, SPEAKER, 'fri how do i cook pasta', 'way too long', add(SHORT))
        monkeypatch.setattr(fri_lookback, 'WAIT', 3600)
        await talk.fri_answers(talk.says(SPEAKER, 'fri and the sauce'))
        assert talk.seen[-1].lessons == [SHORT]
        talk.meanwhile = lambda: talk.env.agent.saved_turns.marked.update({said: time.time()})
        await talk.fri_answers(talk.says(SPEAKER, 'fri and the salt'))
        assert len(talk.seen) == 3 and talk.seen[-1].lessons == []
        await talk.unlooked()
    chat(tmp_path, monkeypatch, scenario)


def test_forget_me_later_takes_the_lesson_and_their_marks(tmp_path, monkeypatch):
    async def scenario(talk):
        await miss(talk, SPEAKER, 'fri how do i cook pasta', 'way too long', add(SHORT))
        await talk.forget(SPEAKER)
        assert await talk.lessons() == []
    chat(tmp_path, monkeypatch, scenario)


def test_the_wait_restarts_with_each_reply_up_to_a_limit_and_a_restart_only_loses_the_look(tmp_path, monkeypatch):
    async def scenario(talk):
        waits, real = [], asyncio.sleep

        async def sleep(seconds, *args):
            if seconds > 1:
                look, = talk.env.agent.looks.values()
                waits.append(round(min(max(t['at'] for t in look['turns'].values())+300, look['first']+720)-time.monotonic()))
                await real(3600)
            await real(seconds, *args)
        monkeypatch.setattr(fri_lookback, 'WAIT', 300)
        monkeypatch.setattr(fri_lookback.asyncio, 'sleep', sleep)
        for n in range(2):
            await talk.fri_answers(talk.says(SPEAKER, f'fri question {n}'))
            await real(0.01)
        look, = talk.env.agent.looks.values()
        assert waits == [300, 300] and len(look['turns']) == 2 and len(talk.env.agent.looking) == 1
        look['first'] -= 600
        await talk.fri_answers(talk.says(SPEAKER, 'fri question 3'))
        await real(0.01)
        assert 100 < waits[-1] <= 120
        talk.env.agent.close()
        await talk.look()
        assert talk.looks == [] and await talk.lessons() == []
    chat(tmp_path, monkeypatch, scenario)


@pytest.mark.parametrize('where', ['configured', 'pinged elsewhere', 'taken off the list', 'private thread'])
def test_the_configured_channels_decide_where_fri_looks_even_as_an_administrator(tmp_path, monkeypatch, where):
    """Fri may read and write everywhere, and answers a ping anywhere. Only the lists say where it learns."""
    async def scenario(talk):
        import discord
        agent, channel = talk.env.agent, talk.env.post.channel
        everything = discord.Permissions.all()
        hidden = SimpleNamespace(view_channel=False, read_message_history=False)
        channel.permissions_for = lambda who: hidden if who is channel.guild.default_role else everything
        fetched, fetch = [], channel.fetch_message

        async def counted(identifier):
            fetched.append(int(identifier))
            return await fetch(identifier)
        channel.fetch_message = counted
        talk.answer = lambda data: found(shown_by=[last_words(data)], lesson=add(SHORT), lore=[{'kind': 'inside_joke', 'topic': 'pasta', 'body': 'the pasta bit'}])
        monkeypatch.setattr(fri_lookback, 'WAIT', 3600)
        if where == 'pinged elsewhere':
            monkeypatch.setattr(agent, 'allowed', lambda _: False)
        sent = await talk.fri_answers(talk.says(SPEAKER, 'fri how do i cook pasta'))
        assert sent.content == 'ok'  # A ping is answered wherever it's made.
        if where == 'pinged elsewhere':
            assert not agent.looks and not agent.looking
            turns = {str(sent.id): {'own': [], 'ids': [], 'user': str(SPEAKER), 'authors': {str(SPEAKER): 0}, 'server': False, 'lessons': []}}
        else:
            turns = agent.looks[CHANNEL]['turns']
            await talk.unlooked()
        talk.says(SPEAKER, 'way too long')
        if where == 'taken off the list':
            monkeypatch.setattr(agent, 'allowed', lambda _: False)
        elif where == 'private thread':
            thread = SimpleNamespace(id=CHANNEL, parent_id=CHANNEL, guild=channel.guild, is_private=lambda: True, fetch_message=counted)
            monkeypatch.setattr(fri_lookback.discord, 'Thread', SimpleNamespace)
            talk.env.fri.get_channel = lambda identifier: thread
        fetched.clear()
        await fri_lookback.look_back(talk.env.fri, CHANNEL, turns)
        looked = where == 'configured'
        assert len(talk.looks) == len(await talk.lessons()) == looked and bool(fetched) == looked  # Nor are its reactions counted.
        kept = await talk.env.fri.api('POST', '/agent/memory/lore/list', {'guild_id': str(GUILD), 'user_id': str(OWNER)})
        assert len(kept['items']) == looked
    chat(tmp_path, monkeypatch, scenario)


@pytest.mark.parametrize('change', [
    {'conversation_id': 'private:999'}, {'mention_grant': 'g'*64}, {'verbatim': False}, {'response_kind': 'reaction'}, {'kept': False},
    {'guild_id': '999'}, {'summary_generation': 1}, {'summary_dependencies': [{'user_id': '1', 'generation': 1}]}, {'off': True}])
def test_replies_a_look_never_starts_from(tmp_path, monkeypatch, change):
    async def scenario(talk):
        if change.get('off'):
            talk.env.agent.state['config']['learning_enabled'] = False
        payload = {'guild_id': str(GUILD), 'conversation_id': f'public:{CHANNEL}', 'user_id': str(SPEAKER), 'revision': 0, 'audience': 'server',
                   'verbatim': True, 'source': {'id': '1'}, 'reply_message_id': '2', 'provenance': [], **change}
        fri_lookback.schedule(talk.env.fri, payload, {'kept': change.get('kept', True)})
        assert not talk.env.agent.looks and not talk.env.agent.looking
    chat(tmp_path, monkeypatch, scenario)


def test_a_days_looks_are_capped(tmp_path, monkeypatch):
    async def scenario(talk):
        talk.env.agent.look_day = (int(time.time()//86400), 60)
        await miss(talk, SPEAKER, 'fri how do i cook pasta', 'way too long', add(SHORT))
        assert talk.looks == []
    chat(tmp_path, monkeypatch, scenario)


def test_a_note_goes_to_the_note_store_with_the_whole_message_and_its_author(tmp_path, monkeypatch):
    async def scenario(talk):
        kept = []
        monkeypatch.setattr(fri_memory_store, 'keep_noticed', lambda db, *args, **kwargs: kept.append((args, kwargs)) or 'saved', raising=False)
        monkeypatch.setattr(fri_lookback, 'WAIT', 0.05)
        mid = talk.says(SPEAKER, 'fri my cat is named miso')
        talk.answer = lambda data: found('unclear', notes=[{'message_id': mid, 'category': 'conversation', 'note': 'fri my cat is named miso'},
                                                           {'message_id': '5', 'category': 'games', 'note': 'likes chess'}])
        await talk.fri_answers(mid)
        await talk.look()
        (args, kwargs), = kept
        assert args[:6] == (str(GUILD), f'public:{CHANNEL}', str(SPEAKER), 'conversation', 'fri my cat is named miso', 'fri my cat is named miso')
        assert args[6]['id'] == mid and args[6]['user_id'] == str(SPEAKER) and kwargs == {'audience': 'server'}
    chat(tmp_path, monkeypatch, scenario)


def test_the_daily_check_reads_lessons_and_labels_only_and_may_reword_and_write_the_owner(tmp_path, monkeypatch):
    async def scenario(talk):
        owner = SimpleNamespace(send=AsyncMock())
        talk.env.fri.get_user = lambda user: owner if user == OWNER else None
        await miss(talk, SPEAKER, 'fri how do i cook pasta', 'way too long', add('Keep replies short, never lecture anyone.'))
        await miss(talk, OTHER, 'fri how do i cook rice', 'too long', None)
        lesson, = await talk.lessons()

        def answer(data):
            if 'misses' in data:
                return {'action': 'reword', 'id': lesson['id'], 'text': 'Keep replies short.', 'draft': 'song results are often wrong'}
            return found(shown_by=[last_words(data)])
        monkeypatch.setattr(fri_lookback, 'WAIT', 0.05)
        talk.answer = answer
        await talk.fri_answers(talk.says(SPEAKER, 'fri how do i cook soup'))
        talk.says(SPEAKER, 'nah')
        await talk.look()
        check = talk.looks[-1]
        assert check.model == 'gpt-6.2-sol' and set(check.data) == {'lessons', 'misses'}
        assert not any(word in str(check.data) for word in ('pasta', 'soup', 'nah', str(SPEAKER)))
        assert (await talk.lessons())[0]['body'] == 'Keep replies short.' and (await talk.lessons())[0]['backers'] == 1
        assert 'song results' in owner.send.await_args.args[0]
        looks = len(talk.looks)
        await miss(talk, OTHER, 'fri how do i cook eggs', 'nah', None)
        assert len(talk.looks) == looks+1  # One check a day.
    chat(tmp_path, monkeypatch, scenario)


def test_the_owner_shows_clears_and_undoes_lessons_in_a_dm(tmp_path, monkeypatch):
    async def scenario(talk):
        await miss(talk, SPEAKER, 'fri how do i cook pasta', 'way too long', add(SHORT))
        lesson, = await talk.lessons()
        await talk.env.fri.api('POST', '/agent/memory/lesson/revise', {'guild_id': str(GUILD), 'user_id': str(OWNER), 'id': lesson['id'],
                                                                       'action': 'reword', 'text': 'Keep replies short.'})

        async def ask(text, guild=None):
            reply = AsyncMock()
            assert await talk.env.agent.owner_control(SimpleNamespace(author=SimpleNamespace(id=OWNER), guild=guild, reply=reply), text) is True
            return reply.await_args.args[0]
        assert 'one member' in await ask('show lessons') and 'Keep replies short.' in await ask('show lessons')
        assert await ask('show lessons', SimpleNamespace(id=GUILD)) == 'dm me for that one.'
        assert 'back to' in await ask(f"undo lesson {lesson['id']}") and SHORT in await ask('show lessons')
        assert 'needs a lesson' in await ask('clear lesson') and 'needs a lesson' in await ask('undo server lore') and 'needs a lesson' in await ask('undo lessons')
        assert await ask(f"clear lesson {lesson['id']}") == 'cleared 1.' and await ask('show lessons') == 'nothing kept.'
        await miss(talk, OTHER, 'fri how do i cook rice', 'way too long', add(SHORT))
        await talk.settings(learning_enabled=False)  # The commands work either way.
        assert SHORT in await ask('show lessons') and await ask('clear lessons') == 'cleared 1.'
    chat(tmp_path, monkeypatch, scenario)


def test_lessons_rest_while_learning_is_off_and_apply_again_after(tmp_path, monkeypatch):
    async def scenario(talk):
        async def lessons_in_reply():
            monkeypatch.setattr(fri_lookback, 'WAIT', 3600)
            await talk.fri_answers(talk.says(SPEAKER, 'fri whats up'))
            await asyncio.sleep(0.05)  # The lessons it used are marked as used beside it.
            await talk.unlooked()
            return talk.seen[-1]
        plain = (await lessons_in_reply()).system
        await miss(talk, SPEAKER, 'fri how do i cook pasta', 'way too long', add(SHORT))
        assert (await lessons_in_reply()).lessons == [SHORT]
        await talk.settings(learning_enabled=False)
        off = await lessons_in_reply()
        assert off.system == plain and off.lessons == []
        store = talk.env.fri.controller.app.state.store
        with store.connection() as db:  # Two months go by.
            db.execute('UPDATE fri_lessons SET used=used-60*86400')
        store.prune_expired()
        await talk.settings(learning_enabled=True)
        store.prune_expired()
        assert (await lessons_in_reply()).lessons == [SHORT]
        with store.connection() as db:  # While it's on, a month unused drops one.
            db.execute('UPDATE fri_lessons SET used=used-31*86400')
        assert (await lessons_in_reply()).lessons == []
        store.prune_expired()
        assert await talk.lessons() == []
    chat(tmp_path, monkeypatch, scenario)


def test_a_joke_from_a_channel_not_everyone_can_read_is_used_there_and_keeps_the_reply_there(tmp_path, monkeypatch):
    async def scenario(talk):
        channel = talk.env.post.channel
        member = SimpleNamespace(view_channel=True, read_message_history=True, add_reactions=True)
        closed = SimpleNamespace(view_channel=False, read_message_history=False, add_reactions=False)
        open_to_all = channel.permissions_for
        channel.permissions_for = lambda who: closed if who is channel.guild.default_role else member
        talk.answer = lambda data: found('landed', [last_words(data)], lore=[{'kind': 'inside_joke', 'topic': 'bunker', 'body': 'the bunker bit'}])
        monkeypatch.setattr(fri_lookback, 'WAIT', 0.05)
        await talk.fri_answers(talk.says(SPEAKER, 'fri who dug this bunker'))
        talk.says(SPEAKER, 'lmao the bunker')
        await talk.look()
        channel.permissions_for = open_to_all  # Everyone can read the channel from now on.
        monkeypatch.setattr(fri_lookback, 'WAIT', 3600)
        await talk.fri_answers(talk.says(OTHER, 'fri is the bunker done'))
        assert talk.seen[-1].data['server_lore_untrusted'] == [{'kind': 'inside_joke', 'topic': 'bunker', 'body': 'the bunker bit'}]
        store = talk.env.fri.controller.app.state.store
        with store.connection() as db:  # What a reply said with it stays there too, for later replies and searches.
            assert db.execute('SELECT audience FROM chat_turns ORDER BY id DESC').fetchone()[0] == 'conversation'
        fri = talk.env.fri
        row = {'channel_id': str(CHANNEL), 'local': 1}
        assert fri.shows(row, GUILD, str(CHANNEL)) and not fri.shows(row, GUILD, '777') and not fri.shows(row, GUILD)
    chat(tmp_path, monkeypatch, scenario)


def test_a_note_from_a_look_lands_in_the_real_store_and_only_as_their_whole_message(tmp_path, monkeypatch):
    async def scenario(talk):
        monkeypatch.setattr(fri_lookback, 'WAIT', 0.05)
        mid = talk.says(SPEAKER, 'fri I play valorant every night')
        talk.answer = lambda data: found('unclear', notes=[{'message_id': mid, 'category': 'games', 'note': 'fri I play valorant every night'},
                                                           {'message_id': mid, 'category': 'games', 'note': 'I play valorant every night'}])
        await talk.fri_answers(mid)
        await talk.look()
        assert await saved_notes(talk.env) == {('games', 'fri I play valorant every night')}
        await talk.forget(SPEAKER)
        assert await saved_notes(talk.env) == set()
    chat(tmp_path, monkeypatch, scenario)


@pytest.mark.parametrize('text, keeps', [
    ('fri i hate mondays', True), ('my cat is named miso', True), ('  I’m into chess lol.  ', True), ('i work nights ❤️', True),
    ('i like chess. not on sundays', False), ('i like <@5> a lot', False), ('i like chess token=abcdefgh', False), ('i like '+'very '*120+'long games', False)])
def test_a_message_goes_from_discord_to_a_note_when_the_look_copies_what_it_was_shown(tmp_path, monkeypatch, text, keeps):
    async def scenario(talk):
        async def whole(message, *args):
            return message.content if message.content.startswith('fri') else None
        monkeypatch.setattr(fri_agent, 'addressed_text', whole)
        monkeypatch.setattr(fri_lookback, 'WAIT', 0.3)
        talk.answer = lambda data: found('unclear', notes=[{'message_id': m['id'], 'category': 'conversation', 'note': m['text']} for m in data['messages'][-1:]])
        if text.startswith('fri'):
            await talk.fri_answers(talk.says(SPEAKER, text, live=False), whole=True)
        else:
            await talk.fri_answers(talk.says(OTHER, 'fri hi'))
            await talk.arrives(SPEAKER, text)
        await talk.look()
        assert [m['text'] for m in talk.looks[0].data['messages']][-1] == ('i like chess [REDACTED]' if 'token' in text else text.strip()[:500])
        assert await saved_notes(talk.env) == ({('conversation', text.strip())} if keeps else set())
    chat(tmp_path, monkeypatch, scenario)
