"""Friend memory at runtime (Wave 2B, area 3): the search, remember and forget tools, the reflection after a public reply,
server lore and the self-model in the prompt, and the owner's inspect and clear. On the real embedded controller, with Discord
and the model stubbed (the harness of test_turn_latency)."""
import asyncio
import contextlib
import json
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from test_turn_latency import (
    CHANNEL,
    GUILD,
    SPEAKER,
    World,
    discord_side,
    message,
    prepared,
    snowflake,
)

from fri import fri_chat, fri_memory_tools
from fri.feedback import UserFeedbackCheckFailure
from fri.fri import PRIVATE_READS, carried, private_read, turn_provenance
from fri.fri_chat import Chat, ChatResult
from fri.fri_errors import ControllerRejected
from fri.fri_memory import CATEGORIES, rank_memory
from fri.persona import rules
from fri.persona.assemble import system_parts
from fri.persona.core import INSTRUCTIONS

OWNER = SPEAKER + 1
OTHER = SPEAKER + 5


@contextlib.asynccontextmanager
async def turn_env(tmp_path, monkeypatch, text='fri remember that I prefer short answers'):
    """A public turn on the real controller; `talk(work)` runs it with `work(actions, context)` standing in for the model."""
    world = World()
    monkeypatch.setattr(fri_memory_tools, 'SETTLE', 0)  # A reflection runs at once here, not after its few seconds.
    ready, fri, agent = await prepared(tmp_path, monkeypatch, world)
    post = message(SPEAKER, text, 0)
    post.channel, post.guild = discord_side(fri, world, post)
    post.channel.nsfw, post.channel.name, post.channel.overwrites = False, 'chat', {}
    agent.member = AsyncMock(return_value=SimpleNamespace(id=SPEAKER))
    agent.arrived[post.id] = time.time()

    async def talk(work, visibility='public', **kwargs):
        async def respond(self, text, context, *, ready=None):
            await ready()
            await work(context['fence']['actions'], context['fence']['actions'].turn_context)
            return ChatResult(status='completed', reply='ok', response_kind='reply')
        monkeypatch.setattr(Chat, 'respond', respond)

        async def typing(stage):
            return True
        return await fri.talk(GUILD, CHANNEL, SPEAKER, post.content, visibility, event=post, typing=typing, **kwargs)
    try:
        yield SimpleNamespace(fri=fri, agent=agent, post=post, talk=talk, world=world)
    finally:
        await ready.__aexit__(None, None, None)


def run(tmp_path, monkeypatch, scenario, **kwargs):
    async def go():
        async with turn_env(tmp_path, monkeypatch, **kwargs) as env:
            return await scenario(env)
    return asyncio.run(go())


def notes(context):
    return {(n['category'], n['evidence']) for n in context['personal_memory']['notes']}


async def saved_notes(env):
    return notes(await env.fri.api('POST', '/chat/context', {
        'guild_id': str(GUILD), 'user_id': str(SPEAKER), 'channel_id': str(CHANNEL), 'conversation_id': f'public:{CHANNEL}'}))


def test_the_tools_are_registered_with_their_policy_flags():
    from fri.agent.tools import TOOLS
    assert [(n, TOOLS[n].terminal, TOOLS[n].persistent_write, TOOLS[n].revoked_after_private_read,
             TOOLS[n].read_only_after_history) for n in ('search_memory', 'remember', 'forget')] == [
        ('search_memory', False, False, False, True), ('remember', False, False, True, False), ('forget', False, False, True, False)]
    assert TOOLS['search_memory'].required_fields == ('query',) and TOOLS['forget'].required_fields == ('note',)
    assert TOOLS['remember'].parameters['category']['enum'] == list(CATEGORIES) and 'avoid' in CATEGORIES
    assert 'search_memory' in PRIVATE_READS and private_read([{'kind': 'search_memory'}])


def test_remember_keeps_a_preference_and_an_avoid_note_with_a_receipt(tmp_path, monkeypatch):
    async def scenario(env):
        receipts = []

        async def work(actions, context):
            assert {'remember', 'forget', 'search_memory'} <= set(await actions.available())
            receipts.append(await actions.execute({'kind': 'remember', 'category': 'preferences',
                                                   'note': 'I prefer short answers'}))
            await env.fri.api('POST', '/chat/context', actions.scope)
        await env.talk(work)
        assert receipts[0]['saved'] is True and receipts[0]['kind'] == 'remember' and receipts[0]['category'] == 'preferences'
        assert ('preferences', 'I prefer short answers') in await saved_notes(env)
    run(tmp_path, monkeypatch, scenario)


def test_remember_refuses_words_the_member_did_not_say_and_unknown_categories(tmp_path, monkeypatch):
    async def scenario(env):
        async def work(actions, context):
            assert 'blocked' in await actions.execute({'kind': 'remember', 'category': 'avoid', 'note': 'I hate your rivals'})
            assert 'blocked' in await actions.execute({'kind': 'remember', 'category': 'avoid', 'note': 'I dislike http://x.example'})
        await env.talk(work)
        assert not {c for c, _ in await saved_notes(env) if c in ('avoid', 'preferences')}
    run(tmp_path, monkeypatch, scenario, text='fri please remember I want no spoilers')


def test_remember_and_forget_are_withheld_once_something_private_was_read_and_forget_on_a_reply(tmp_path, monkeypatch):
    async def scenario(env):
        async def work(actions, context):
            actions.private_evidence = True
            assert set(await actions.available()) & {'remember', 'forget'} == set()
            assert 'blocked' in await actions.execute({'kind': 'remember', 'category': 'avoid', 'note': 'I want no spoilers'})
            actions.private_evidence = False
            actions.conversation = {'reply_target': [{'text': 'a post'}]}
            assert set(await actions.available()) & {'remember', 'forget'} == {'remember'}
            actions.conversation = {}
            env.post.reference = SimpleNamespace(message_id=1)
            assert set(await actions.available()) & {'remember', 'forget'} == {'remember'}
            env.post.reference = None
            context['personal_memory']['enabled'] = False  # Memory off: no memory tool at all.
            assert not {'search_memory', 'remember', 'forget'} & set(await actions.available())
            assert 'blocked' in await actions.execute({'kind': 'forget', 'note': 'anything'})
        await env.talk(work)
        assert not {c for c, _ in await saved_notes(env) if c == 'avoid'}
    run(tmp_path, monkeypatch, scenario, text='fri remember I want no spoilers')


def replying(env, context, actions, quoted='my cat is named miso'):
    """The turn as Fri.talk sets one up for a Discord Reply: the quoted words count as someone else's from the start."""
    env.post.reference = SimpleNamespace(message_id=1)
    actions.conversation = {'reply_target': [{'text': quoted, 'source': {'user_id': str(OTHER)}}]}
    actions.private_evidence = True


NOTE = {'kind': 'remember', 'category': 'preferences', 'note': 'no spoilers'}


def direct(env, monkeypatch):
    """The conversation evidence stands: these turns have no real quoted message to fetch again."""
    monkeypatch.setattr('fri.fri_conversation.unchanged', AsyncMock(return_value=True))


def test_a_reply_may_save_the_members_own_new_words_and_never_the_quoted_ones(tmp_path, monkeypatch):
    async def scenario(env):
        direct(env, monkeypatch)
        got = {}

        async def work(actions, context):
            context.pop('note_counts', None)
            replying(env, context, actions)
            offered = set(await actions.available())
            assert 'remember' in offered
            from fri.agent.tools import TOOLS
            lasting = {name for name, spec in TOOLS.items() if spec.persistent_write} | {'forget'}
            assert {'schedule_task', 'work_save'} <= lasting and not offered & lasting  # No other lasting tool comes with it.
            for kind in sorted(lasting):
                assert 'blocked' in await actions.execute({'kind': kind, 'note': 'no spoilers', 'category': ''}), kind
            got['quoted'] = await actions.execute({**NOTE, 'note': 'cat is named miso'})
            got['own'] = await actions.execute({**NOTE, 'note': 'spoilers'})  # Cut short: their whole message is kept all the same.
            got['counts'] = context['note_counts']
        await env.talk(work)
        assert 'own words' in got['quoted']['blocked'] and got['own']['saved'] is True
        assert await saved_notes(env) == {('preferences', 'no spoilers. and that one too')}
        assert got['counts'] == ['offered', 'refused_words', 'saved']
    run(tmp_path, monkeypatch, scenario, text='fri remember no spoilers. and that one too')


@pytest.mark.parametrize('read', ['reads', 'sources', 'revisions', 'overview', 'evidence', 'invited', 'search_memory', 'search_notes', 'search_nothing'])
def test_a_reply_whose_turn_read_anything_since_cannot_save(tmp_path, monkeypatch, read):
    async def scenario(env):
        direct(env, monkeypatch)
        got = {}

        async def work(actions, context):
            replying(env, context, actions)
            context['gene_receipts'] = [{'channel_id': '7'}]  # What every turn is given at its start isn't a read.
            actions.sources.add('7')
            assert 'remember' in await actions.available()
            if read.startswith('search'):
                note = {'category': 'preferences', 'evidence': 'no puns', 'scope': f'public:{CHANNEL}', 'origin': None, 'provenance': [], 'sources': []}
                canned(env, {'search_memory': {'turns': [hit(provenance=[])]}, 'search_notes': {'notes': [note]}, 'search_nothing': {}}[read])
                await actions.execute({'kind': 'search_memory', 'query': 'alien'})
            elif read == 'invited':
                context['invited_context'] = {'text': 'x'}
            elif read == 'evidence':
                actions.history.evidence[(1, 2)] = (OTHER, 'x', None, ())
            else:
                setattr(actions, read, {'reads': [{'shown': {}}], 'sources': {'7', '8'}, 'revisions': {(1, OTHER): 0}, 'overview': {'reports': []}}[read])
            assert 'remember' not in await actions.available()
            got['late'] = await fri_memory_tools.execute(actions, NOTE)  # The tool itself, past the runner's own strip.
            actions.reads, actions.sources, actions.revisions, actions.overview, actions.history.evidence = [], set(), {}, None, {}
            context.pop('invited_context', None)
        await env.talk(work)
        assert got['late'] == {'blocked': 'That capability is unavailable in this conversation.'} and not await saved_notes(env)
    run(tmp_path, monkeypatch, scenario, text='fri remember no spoilers')


def test_a_saved_turn_counts_what_became_of_the_offer(tmp_path, monkeypatch):
    async def scenario(env):
        async def work(actions, context):
            await actions.execute(NOTE)
            await actions.execute({**NOTE, 'note': 'no pineapple'})
        result = await env.talk(work)
        assert result.turn['note_counts'] == ['offered', 'saved', 'refused_words']
        await env.fri.record_turn(result)
        assert (await env.fri.api('GET', '/status'))['notes'] == {'offered': 1, 'saved': 1, 'refused_words': 1}
    run(tmp_path, monkeypatch, scenario, text='fri remember no spoilers')


async def asked_for(env, actions):
    """An avoid note, saved while the member's message asks for it."""
    text, env.post.content = env.post.content, 'fri remember I want no spoilers'
    assert (await actions.execute({'kind': 'remember', 'category': 'avoid', 'note': 'I want no spoilers'}))['saved']
    env.post.content = text


def test_forget_removes_one_note_and_hands_the_turn_its_own_erasure_only(tmp_path, monkeypatch):
    async def scenario(env):
        seen = {}

        async def work(actions, context):
            await asked_for(env, actions)
            await env.fri.api('POST', '/chat/context', actions.scope)
            before, revision = env.agent.forgotten.get(SPEAKER, 0), actions.revision
            context['personal_memory']['notes'].append({'category': 'avoid', 'evidence': 'I want no spoilers'})
            seen['receipt'] = await actions.execute({'kind': 'forget', 'note': 'no spoilers', 'category': 'avoid'})
            fence = context['fence']
            assert actions.revision == context['revision'] == fence['turn']['revision'] == revision + 1
            assert env.agent.forgotten[SPEAKER] == before + 1
            assert not fence['erased_now']() and await fence['erased']() is None and context['turns'] == []
            assert ('avoid', 'I want no spoilers') not in notes(context)
            seen['external'] = (fence, actions)
        result = await env.talk(work)
        assert result.status == 'completed' and seen['receipt']['kind'] == 'forget'
        assert seen['receipt']['removed']['evidence'] == 'I want no spoilers'
        assert ('avoid', 'I want no spoilers') not in await saved_notes(env)
        fence, actions = seen['external']  # Another erasure, or another change of the revision, fails the same fences closed.
        assert await fence['erased'](True) is None
        env.agent.revision = AsyncMock(return_value=actions.revision + 1)
        assert await fence['erased'](True) == 'author privacy changed'
        env.agent.forget(SPEAKER)
        assert fence['erased_now']() and await fence['erased']() == 'author privacy changed'
    run(tmp_path, monkeypatch, scenario, text='fri forget that I want no spoilers')


def test_an_erasure_or_edit_during_forget_still_fails_the_turn(tmp_path, monkeypatch):
    async def scenario(env):
        async def stale(actions, context):
            await asked_for(env, actions)
            await env.fri.api('POST', '/chat/context', actions.scope)
            actions.revision += 1  # Not the revision the controller has: refused, nothing removed.
            assert 'blocked' in await actions.execute({'kind': 'forget', 'note': 'no spoilers'})
        await env.talk(stale)
        assert ('avoid', 'I want no spoilers') in await saved_notes(env)
        async def during(actions, context):
            await asked_for(env, actions)
            await env.fri.api('POST', '/chat/context', actions.scope)
            real = env.fri.api

            async def api(method, path, payload=None):
                answer = await real(method, path, payload)
                if path == '/chat/memory/forget':
                    env.agent.forget(SPEAKER)  # "forget me" lands at the same moment.
                return answer
            env.fri.api = api
            await actions.execute({'kind': 'forget', 'note': 'no spoilers'})
            env.fri.api = real
        with pytest.raises(UserFeedbackCheckFailure):
            await env.talk(during)

    run(tmp_path, monkeypatch, scenario, text='fri forget that I want no spoilers')


def test_loops_view_lists_tasks_with_their_due_times_when_there_are_any():
    task = {'id': 'a', 'text': 'x'*400, 'due': 1_800_000_000}
    seen = fri_chat.loops_view({'tasks': [task]})
    assert len(seen['tasks'][0]['text']) == 300 and seen['tasks'][0]['due'] == fri_chat.iso(1_800_000_000)
    assert 'tasks' not in fri_chat.loops_view({'reminders': []}) and 'tasks' not in fri_chat.loops_view({'tasks': None})


def hit(**fields):
    return {'channel_id': str(CHANNEL), 'conversation_id': f'public:{CHANNEL}', 'user_id': str(OTHER), 'at': time.time(),
            'author_revision': 0, 'provenance': [{'user_id': str(OTHER+1), 'revision': 0}], 'message_ids': [str(snowflake(60))],
            'input': 'we watched alien', 'reply': 'good pick', **fields}


def canned(env, found):
    """The controller's search, answered with these hits; every other call goes through."""
    real, asked = env.fri.api, []

    async def api(method, path, payload=None):
        if path != '/chat/memory/search':
            return await real(method, path, payload)
        asked.append(payload)
        return {'turns': [], 'notes': [], 'summary': [], **found}
    env.fri.api = api
    return asked


def test_search_memory_taints_the_turn_and_observes_every_author_it_rests_on(tmp_path, monkeypatch):
    async def scenario(env):
        env.agent.summaries_rechecked = True
        kept = hit(summaries=[{'user_id': str(OTHER), 'generation': 3}])
        asked = canned(env, {'turns': [kept]})
        seen = {}

        async def work(actions, context):
            seen['receipt'] = await actions.execute({'kind': 'search_memory', 'query': 'alien', 'scope': 'turns'})
            seen.update(actions=actions, fence=context['fence'], later=set(await actions.available()),
                        depends=set(context['fence']['summary_dependencies']))
        with pytest.raises(UserFeedbackCheckFailure, match='earlier changed'):  # The save names a summary the controller lacks.
            await env.talk(work)
        actions, fence = seen['actions'], seen['fence']
        assert asked[0]['query'] == 'alien' and asked[0]['scope'] == 'turns' and asked[0]['public_channel_ids'] == [str(CHANNEL)]
        assert seen['receipt'] == {'kind': 'search_memory', 'turns': [{k: kept[k] for k in ('channel_id', 'input', 'reply', 'at')}],
                                   'notes': [], 'summary': []}  # Nothing internal reaches the model.
        assert actions.private_evidence and not seen['later'] & {'remember', 'forget'} and 'search_memory' in seen['later']
        assert {(u, r) for (_, u), r in actions.revisions.items()} == {(OTHER, 0), (OTHER+1, 0)}
        assert str(CHANNEL) in actions.sources and {int(i) for i in kept['message_ids']} <= fence['messages']  # As ints, so changed(result.shown) sees an edit or delete.
        assert seen['depends'] == {(str(OTHER), 3)}
        # The tool itself: the runner's own check would stop first at the summary the controller lacks.
        assert 'blocked' in await fri_memory_tools.execute(actions, {'kind': 'remember', 'category': 'avoid', 'note': 'I want no spoilers'})
    run(tmp_path, monkeypatch, scenario)


def test_an_author_who_opts_out_after_a_search_stops_the_reply(tmp_path, monkeypatch):
    async def scenario(env):
        canned(env, {'turns': [hit()]})
        seen = {}

        async def work(actions, context):
            await actions.execute({'kind': 'search_memory', 'query': 'alien'})
            seen['before'] = await actions.valid()
            env.agent.profile = AsyncMock(return_value={'enabled': False, 'revision': 1})
            seen['after'] = await actions.valid()
        await env.talk(work)
        assert seen == {'before': True, 'after': False}
    run(tmp_path, monkeypatch, scenario)


def test_search_memory_leaves_out_what_was_taken_back_or_may_not_show(tmp_path, monkeypatch):
    async def scenario(env):
        gone, edited, deleted, held, fine = (str(snowflake(90+i)) for i in range(5))
        env.agent.revised[int(edited)] = time.time()
        env.agent.unsent[int(deleted)] = time.monotonic()
        env.agent.withdrawn[gone] = time.time()
        env.agent.saved_turns.marked[held] = time.time()
        env.fri.agent.summaries_rechecked = False  # Summaries not usable here.
        canned(env, {'turns': [hit(message_ids=[i]) for i in (gone, edited, deleted, held)] +
                     [hit(message_ids=[fine], summaries=[{'user_id': str(OTHER), 'generation': 1}])],
                     'summary': [{'text': 'chats about shows', 'origins': [f'public:{CHANNEL}'], 'refreshed': time.time(),
                                  'provenance': [], 'generation': 1}],
                     'notes': [{'category': 'games', 'evidence': 'I like chess', 'scope': 'server', 'origin': 'public:999',
                                'sources': [], 'provenance': [], 'id': 'n'}]})
        seen = {}

        async def work(actions, context):
            seen['receipt'] = await actions.execute({'kind': 'search_memory', 'query': 'alien'})
            seen['fence'] = context['fence']
        await env.talk(work)
        receipt = seen['receipt']
        assert [t['reply'] for t in receipt['turns']] == ['']  # The only one left has its reply blanked.
        assert receipt['summary'] == [] and receipt['notes'] == [] and 'summary_generation' not in seen['fence']
        assert seen['fence']['summary_dependencies'] == set()
    run(tmp_path, monkeypatch, scenario)


def test_search_memory_keeps_a_usable_summary_a_note_from_an_open_channel_and_their_fences(tmp_path, monkeypatch):
    async def scenario(env):
        env.agent.summaries_rechecked = True
        canned(env, {'summary': [{'text': 'chats about shows', 'origins': [f'public:{CHANNEL}'], 'refreshed': time.time(),
                                  'provenance': [{'user_id': str(OTHER), 'revision': 0}], 'generation': 4}],
                     'notes': [{'category': 'games', 'evidence': 'I like chess', 'scope': 'server', 'origin': f'public:{CHANNEL}',
                                'sources': [str(snowflake(70))], 'provenance': [{'user_id': str(OTHER), 'revision': 0}], 'id': 'n'}]})
        seen = {}

        async def work(actions, context):
            seen['receipt'] = await actions.execute({'kind': 'search_memory', 'query': 'chess'})
            seen.update(actions=actions, fence=context['fence'])
        with pytest.raises(UserFeedbackCheckFailure, match='remembered about you changed'):  # Likewise its generation.
            await env.talk(work)
        assert seen['receipt']['summary'] == [{'text': 'chats about shows'}]
        assert seen['receipt']['notes'] == [{'category': 'games', 'evidence': 'I like chess', 'scope': 'server'}]
        fence = seen['fence']
        assert fence['summary_generation'] == 4 and f'public:{CHANNEL}' in fence['summarized'] and f'public:{CHANNEL}' in fence['shown']
        assert ((env.fri.workshop_id, OTHER), 0) in seen['actions'].revisions.items()
    run(tmp_path, monkeypatch, scenario)


def test_search_memory_is_not_offered_while_every_saved_context_is_held_back(tmp_path, monkeypatch):
    async def scenario(env):
        seen = {}

        async def work(actions, context):
            seen['open'] = 'search_memory' in await actions.available()
            env.agent.saved_turns.closed_until = time.time() + 60
            seen['closed'] = set(await actions.available()) & {'search_memory'}
            seen['blocked'] = await actions.execute({'kind': 'search_memory', 'query': 'alien'})
        await env.talk(work)
        assert seen['open'] and not seen['closed'] and 'blocked' in seen['blocked']
    run(tmp_path, monkeypatch, scenario)


def seeded(extra=0):
    """What one reflection pass keeps: lore and a self-model entry resting on one source message and its author."""
    source = str(snowflake(40+extra))
    return {'guild_id': str(GUILD), 'user_id': str(SPEAKER), 'channel_id': str(CHANNEL), 'source_ids': [source],
            'author_revisions': {str(SPEAKER): 0},
            'lore': [{'kind': 'recurring_event', 'topic': 'movie night', 'body': 'fridays, horror usually wins'}],
            'self_model': [{'kind': 'taste', 'topic': 'slashers', 'body': 'fri rates slashers over remakes'}]}


def test_lore_and_self_model_reach_the_prompt_ranked_and_bound_to_what_they_rest_on(tmp_path, monkeypatch):
    async def scenario(env):
        await env.fri.api('POST', '/agent/memory/reflect', seeded())
        seen = {}

        async def work(actions, context):
            seen.update(context=context, lore=list(context['server_lore']), model=list(context['self_model']),
                        provenance=turn_provenance(context, OTHER), carried=carried(context))
        await env.talk(work)
        context = seen['context']
        assert [r['topic'] for r in seen['lore']] == ['movie night'] and [r['topic'] for r in seen['model']] == ['slashers']
        assert {'user_id': str(SPEAKER), 'revision': 0} in seen['provenance']  # Their privacy now guards the reply.
        assert set(seen['lore'][0]['source_ids']) <= set(seen['carried'])
        assert f'public:{CHANNEL}' in context['fence']['shown']
        env.fri.still_open(context)
        env.post.channel.permissions_for = lambda _: SimpleNamespace(view_channel=False, read_message_history=False)
        with pytest.raises(UserFeedbackCheckFailure):  # The channel it came from closed before delivery.
            env.fri.still_open(context)
    run(tmp_path, monkeypatch, scenario, text='fri when is movie night')


def test_lore_is_dropped_when_unreadable_withheld_or_every_saved_context_is_held_back(tmp_path, monkeypatch):
    async def scenario(env):
        def rows(channel=str(CHANNEL), source='1', topic='movie night'):
            return {'kind': 'inside_joke', 'topic': topic, 'body': 'b', 'channel_id': channel, 'source_ids': [source],
                    'author_revisions': {str(SPEAKER): 0}}
        context = {'server_lore': [rows(), rows('999'), rows(source='2', topic='held'), *(rows(topic=f'chess {n}') for n in range(7))],
                   'self_model': [rows()], 'elsewhere': []}
        env.agent.saved_turns.pending['2'] = {}
        shaped = env.fri.shaped(context, GUILD, False, 'chess')
        assert len(shaped['server_lore']) == 3 and shaped['server_lore'][0]['topic'].startswith('chess')  # Best match first.
        assert {r['topic'] for r in shaped['server_lore']} <= {f'chess {n}' for n in range(7)}  # Lore sharing no word stays out.
        assert 'server_lore' not in env.fri.shaped({'server_lore': [rows()], 'self_model': [rows()]}, GUILD, False, 'x')  # No shared word.
        assert env.fri.shaped({'server_lore': [], 'self_model': [rows()]}, GUILD, False, 'x')['self_model'][0]['topic'] == 'movie night'  # Newest.
        env.agent.saved_turns.closed_until = time.time() + 60
        closed = env.fri.shaped({'server_lore': [rows()], 'self_model': [rows()], 'elsewhere': []}, GUILD, False, 'x')
        assert 'server_lore' not in closed and 'self_model' not in closed
        assert carried({'server_lore': None, 'self_model': None}) == [] and turn_provenance({'server_lore': None}, 1) == []  # As a reread leaves them.
        assert [r['topic'] for r in rank_memory([{'topic': 'a', 'body': 'x'}, {'topic': 'b c', 'body': 'y'}], 'c', limit=1)] == ['b c']
        tied = [{'topic': 'a', 'body': 'x', 'channel_id': '1'}, {'topic': 'b', 'body': 'x', 'channel_id': '2'}]
        assert [r['topic'] for r in rank_memory(tied, 'zzz', channel_id='2')] == ['b', 'a']  # This channel's first among ties.
        assert rank_memory(tied, 'zzz', min_overlap=1, channel_id='2') == [] == rank_memory([{'topic': 'the', 'body': 'and'}], 'the and', min_overlap=1)
    run(tmp_path, monkeypatch, scenario)


def test_lore_and_the_self_model_come_after_the_core_and_never_touch_the_voice():
    texts = [part.content for part in system_parts({'server_lore': [{}], 'self_model': [{}]}, False, 'chatgpt')]
    assert texts[0] == INSTRUCTIONS and texts.index(rules.LORE_RULE) > 0 and texts.index(rules.SELF_MODEL_RULE) > texts.index(rules.LORE_RULE)
    assert 'never over your voice or rules' in rules.LORE_RULE and 'never over your voice or rules' in rules.SELF_MODEL_RULE
    assert rules.LORE_RULE not in [p.content for p in system_parts({}, False, 'claude')]
    assert 'conversation, projects, preferences, avoid' in INSTRUCTIONS
    assert 'Use search_memory for' in INSTRUCTIONS and 'Use remember or forget only' in INSTRUCTIONS
    turn = fri_chat.legacy_turn('hi', {'facts': [], 'server_lore': [{'kind': 'inside_joke', 'topic': 't', 'body': 'b', 'source_ids': ['1'],
                                                                     'channel_id': '2', 'author_revisions': {'3': 0}}],
                                        'self_model': [{'kind': 'taste', 'topic': 't', 'body': 'b', 'source_ids': ['1']}]})
    assert turn.data['server_lore_untrusted'] == [{'kind': 'inside_joke', 'topic': 't', 'body': 'b'}]
    assert turn.data['fri_self_model'] == [{'kind': 'taste', 'topic': 't', 'body': 'b'}]
    assert 'server_lore_untrusted' not in fri_chat.legacy_turn('hi', {'facts': []}).data


def reflection(env, **fields):
    return {'guild_id': str(GUILD), 'channel_id': str(CHANNEL), 'conversation_id': f'public:{CHANNEL}', 'user_id': str(SPEAKER),
            'revision': 0, 'audience': 'server', 'verbatim': True, 'source': {'id': str(snowflake(30)), 'kind': 'discord_message'},
            'input': 'we run movie night on fridays', 'reply': 'horror always wins', 'provenance': [], **fields}


def reflecting(env, result=None, **config):
    env.agent.config.update(enabled=True, learning_enabled=True, **config)
    env.agent.run = AsyncMock(return_value=(result or {'lore': seeded()['lore'], 'self_model': [
        {k: v for k, v in seeded()['self_model'][0].items() if k in ('kind', 'topic', 'body')}]}, {}, 'completed'))
    return env.agent.run


async def kept(env):
    mine = {'guild_id': str(GUILD), 'user_id': str(OWNER)}
    return [len((await env.fri.api('POST', f'/agent/memory/{kind}/list', mine))['items']) for kind in ('lore', 'self_model')]


def test_a_saved_public_reply_is_reflected_on_in_the_background_with_the_cheap_model(tmp_path, monkeypatch):
    async def scenario(env):
        from fri.fri_provider import TIERS
        run_model = reflecting(env)
        fri_memory_tools.schedule_reflect(env.fri, reflection(env), {'kept': True})
        assert len(env.agent.reflect_tasks) == 1  # Off the reply's path: the call returned before it ran.
        await asyncio.gather(*env.agent.reflect_tasks)
        await asyncio.sleep(0)
        assert not env.agent.reflect_tasks and await kept(env) == [1, 1]
        args, kwargs = run_model.await_args
        assert args[0] == 'summary' and kwargs['model'] == 'gpt-6-luna' and kwargs['effort'] == 'low'
        assert TIERS[kwargs['model']] == 'claude-haiku-5-5'  # What Claude, when it is the provider, runs it on.
        fri_memory_tools.schedule_reflect(env.fri, reflection(env), {'kept': True})  # A minute's cooldown per channel.
        assert not env.agent.reflect_tasks
    run(tmp_path, monkeypatch, scenario)


@pytest.mark.parametrize('change', [
    {'conversation_id': 'private:999'}, {'audience': 'conversation'}, {'mention_grant': 'g'*64}, {'verbatim': False},
    {'response_kind': 'reaction'}, {'saved': {'kept': False}}, {'config': {'learning_enabled': False}}, {'config': {'enabled': False}},
    {'held': True}, {'day': True}, {'guild_id': '999'}, {'summary_generation': 1}, {'summary_dependencies': [{'user_id': '1', 'generation': 1}]},
    {'drew_on': [str(snowflake(100+n)) for n in range(25)]}])
def test_reflection_skips_private_restricted_unkept_and_over_budget_turns(tmp_path, monkeypatch, change):
    async def scenario(env):
        run_model = reflecting(env)
        env.agent.config.update(change.get('config', {}))
        if change.get('held'):
            env.agent.saved_turns.pending['5'] = {}
        if change.get('day'):
            env.agent.reflect_day = (int(time.time()//86400), 60)
        fields = {k: v for k, v in change.items() if k not in ('saved', 'config', 'held', 'day')}
        fri_memory_tools.schedule_reflect(env.fri, reflection(env, **fields), change.get('saved', {'kept': True}))
        assert not env.agent.reflect_tasks
        run_model.assert_not_awaited()
        assert await kept(env) == [0, 0]
    run(tmp_path, monkeypatch, scenario)


@pytest.mark.parametrize('what', ['erased', 'closed channel', 'withdrawn', 'model failed', 'author moved'])
def test_a_reflection_in_flight_keeps_nothing_once_anything_it_rests_on_changes(tmp_path, monkeypatch, what):
    async def scenario(env):
        payload = reflection(env, provenance=[{'user_id': str(OTHER), 'revision': 0}])
        run_model = reflecting(env)
        result = run_model.return_value

        async def during(*args, **kwargs):
            if what == 'erased':
                env.agent.forget(OTHER)
            elif what == 'closed channel':
                env.post.channel.permissions_for = lambda _: SimpleNamespace(view_channel=False, read_message_history=False)
            elif what == 'withdrawn':
                env.agent.saved_turns.pending[payload['source']['id']] = {}
            elif what == 'author moved':
                await env.fri.api('POST', '/chat/memory/erase', {'guild_id': str(GUILD), 'user_id': str(OTHER)})
            return ({}, {}, 'failed') if what == 'model failed' else result
        run_model.side_effect = during
        fri_memory_tools.schedule_reflect(env.fri, payload, {'kept': True})
        await asyncio.gather(*env.agent.reflect_tasks)
        assert await kept(env) == [0, 0]
    run(tmp_path, monkeypatch, scenario)


def test_closing_the_agent_cancels_a_reflection_still_running(tmp_path, monkeypatch):
    async def scenario(env):
        gate = asyncio.Event()

        async def slow(*args, **kwargs):
            await gate.wait()
        reflecting(env).side_effect = slow
        fri_memory_tools.schedule_reflect(env.fri, reflection(env), {'kept': True})
        task, = env.agent.reflect_tasks
        await asyncio.sleep(0.05)
        env.agent.close()
        await asyncio.gather(task, return_exceptions=True)
        assert task.cancelled()
    run(tmp_path, monkeypatch, scenario)


def test_the_owner_inspects_and_clears_server_lore_and_the_self_model_in_a_dm_only(tmp_path, monkeypatch):
    async def scenario(env):
        await env.fri.api('POST', '/agent/memory/reflect', seeded())

        def said(text, guild=None, author=OWNER):
            reply = AsyncMock()
            return SimpleNamespace(author=SimpleNamespace(id=author), guild=guild, reply=reply), reply
        for text, shown in (('show server lore', 'movie night'), ('list self model', 'slashers')):
            message, reply = said(text)
            assert await env.agent.owner_control(message, text) is True and shown in reply.await_args.args[0]
        message, reply = said('show server lore', SimpleNamespace(id=GUILD))
        assert await env.agent.owner_control(message, 'show server lore') is True and reply.await_args.args[0] == 'dm me for that one.'
        assert await kept(env) == [1, 1]  # Neither the guild reply nor a stranger touched them.
        assert await env.agent.owner_control(*(said('clear server lore', author=SPEAKER)[0], 'clear server lore')) is False
        listed = (await env.fri.api('POST', '/agent/memory/lore/list', {'guild_id': str(GUILD), 'user_id': str(OWNER)}))['items']
        message, reply = said('x')
        await env.agent.owner_control(message, f"clear server lore {listed[0]['id']}")
        await env.agent.owner_control(message, 'clear self model')
        assert reply.await_args.args[0] == 'cleared 1.' and await kept(env) == [0, 0]
    run(tmp_path, monkeypatch, scenario)


def test_my_memory_lists_avoid_and_preference_notes_and_names_a_server_channels_task_in_the_dm(tmp_path, monkeypatch):
    from unittest.mock import patch

    from fri import fri_memory_panel as panel
    async def scenario(env):
        dm = {'guild_id': str(GUILD), 'user_id': str(SPEAKER), 'channel_id': '999', 'conversation_id': 'private:999'}
        now, real = time.time(), env.fri.api

        async def api(method, path, payload=None):
            if path == '/social/tasks/list':
                return {'items': [{'id': 'a'*32, 'kind': 'remind', 'body': 'in the dm', 'state': 'scheduled', 'due': now+60, 'conversation_id': 'private:999'},
                                  {'id': 'b'*32, 'kind': 'remind', 'body': 'in the server', 'state': 'scheduled', 'due': now+60,
                                   'conversation_id': f'public:{CHANNEL}'}]}
            if path == '/chat/memory/notes':
                return {'enabled': True, 'revision': 0, 'summary': None, 'entries': [
                    {'id': 1, 'category': 'avoid', 'evidence': 'no spoilers', 'scope': 'private:999', 'at': now, 'expires_at': now+99},
                    {'id': 2, 'category': 'preferences', 'evidence': 'call me Dan', 'scope': 'private:999', 'at': now, 'expires_at': now+99}]}
            return await real(method, path, payload)
        env.fri.api = api
        click = SimpleNamespace(user=SimpleNamespace(id=SPEAKER), channel_id=999, guild_id=None, message=SimpleNamespace(author=env.fri.user),
                                response=SimpleNamespace(is_done=lambda: False))
        with patch('fri.fri_panel.reply', new=AsyncMock()) as reply:
            await panel.show(env.fri, click, dm)
            text = reply.await_args.kwargs['embed'].description
        assert 'avoid' in text and 'no spoilers' in text and 'preferences' in text and 'call me Dan' in text
        assert 'remind · this DM: in the dm' in text and 'remind · a server channel: in the server' in text
        for category, label in (('avoid', 'What not to bring up'), ('preferences', 'A preference, e.g. call me Dan')):
            assert panel.EditMemory(SimpleNamespace(selected={'category': category, 'evidence': 'x'*6})).preference.label.startswith(label)
    run(tmp_path, monkeypatch, scenario)


def test_search_memory_finds_the_speakers_own_public_exchange_and_never_a_dm_one(tmp_path, monkeypatch):
    async def scenario(env):
        store = env.fri.controller.app.state.store

        def say(conversation, text, age):
            channel = conversation.split(':')[1]
            store.save_chat(str(GUILD), conversation, str(SPEAKER), 0, text, text+' reply', 'm', 'high', verbatim=True, provenance=[], source={
                'kind': 'discord_message', 'id': str(snowflake(age)), 'user_id': str(SPEAKER), 'channel_id': channel,
                'guild_id': str(GUILD) if conversation.startswith('public') else None, 'display_name': 'friend'})
        say(f'public:{CHANNEL}', 'pelican facts in public', 50)
        say('private:999', 'pelican secrets in a dm', 40)
        seen = {}

        async def work(actions, context):
            seen['receipt'] = await actions.execute({'kind': 'search_memory', 'query': 'pelican'})
        await env.talk(work)
        assert [t['input'] for t in seen['receipt']['turns']] == ['pelican facts in public']
    run(tmp_path, monkeypatch, scenario)


class NoTyping:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


def delivering(env, monkeypatch, *steps, seed=None):
    """Drives one turn through Agent.reply_once and fri_runner.run: the model asks for each of `steps`' tools in turn."""
    env.post.channel.typing = lambda: NoTyping()
    env.post.reply = AsyncMock(return_value=SimpleNamespace(id=snowflake(-5), content='x', edit=AsyncMock(), channel=env.post.channel, guild=env.post.guild))
    asked = list(steps)

    async def respond(self, text, context, *, ready=None):
        await ready()
        if seed:
            seed(context)
        step = asked.pop(0) if asked else None  # Then the follow-up request, which answers.
        if callable(step):
            step = await step(context['fence']['actions'], context)
        return ChatResult(status='completed', reply='ok', response_kind='reply', **({'action': step} if isinstance(step, dict) else {}))
    monkeypatch.setattr(Chat, 'respond', respond)
    return env.agent.reply_once(env.post, env.post.content, since=(env.agent.forgotten.get(SPEAKER, 0), 0), addressed=True, dm=env.post.guild is None)


async def kept_avoid(env):
    """One avoid note saved through the remember tool, on its own turn."""
    async def work(actions, context):
        text, env.post.content = env.post.content, f'<@{env.fri.user.id}> remember no spoilers'  # Its own mention is only its name.
        await actions.execute({'kind': 'remember', 'category': 'avoid', 'note': 'no spoilers'})
        env.post.content = text
    await env.talk(work)


def test_a_discord_forget_is_delivered_through_the_agent_and_the_runner(tmp_path, monkeypatch):
    async def scenario(env):
        await kept_avoid(env)
        assert ('avoid', 'no spoilers') in await saved_notes(env)
        env.post.content = 'fri forget that I want no spoilers'
        await delivering(env, monkeypatch, {'kind': 'forget', 'note': 'no spoilers'})
        assert env.post.reply.await_count == 1 and ('avoid', 'no spoilers') not in await saved_notes(env)
    run(tmp_path, monkeypatch, scenario, text='fri remember I want no spoilers')


def test_an_erasure_around_a_discord_forget_still_drops_the_reply(tmp_path, monkeypatch):
    async def scenario(env):
        env.post.content = 'fri forget that I want no spoilers'
        await kept_avoid(env)
        for when in ('during', 'after'):
            env.post.reply.reset_mock() if hasattr(env.post.reply, 'reset_mock') else None
            real = env.fri.api

            async def api(method, path, payload=None):
                answer = await real(method, path, payload)
                if when == 'during' and path == '/chat/memory/forget':
                    env.agent.forget(SPEAKER)  # "forget me" lands at the same moment.
                return answer
            env.fri.api = api

            async def late(actions, context):
                if when == 'after':
                    env.agent.forget(SPEAKER)
            await kept_avoid(env)
            env.agent.forgotten[SPEAKER] = env.agent.forgotten.get(SPEAKER, 0)
            await delivering(env, monkeypatch, {'kind': 'forget', 'note': 'no spoilers'}, late)
            assert env.post.reply.await_count == 0, when
            env.fri.api = real
    run(tmp_path, monkeypatch, scenario, text='fri remember I want no spoilers')


def just_before_the_tool(fill):
    """`fill(turn_context)` runs right before the model's tool does: what an earlier request of the turn carried, after the pre-tool check."""
    def seed(context):
        actions = context['fence']['actions']
        real = actions.execute

        async def execute(action):
            fill(actions.turn_context)
            return await real(action)
        actions.execute = execute
    return seed


def summary_backed(context):
    """A turn that read the speaker's summary (generation 1) in an earlier request: the save names it, so the controller would refuse."""
    fence = context['fence']
    fence['summary_dependencies'] = {(str(SPEAKER), 1)}
    fence['dependencies'] = {'messages': set(), 'unknown': False, 'summary': {'refreshed': time.time(), 'generation': 1}}
    fence['carried_answers'] = {str(snowflake(80))}


def test_a_forget_delivers_when_the_turn_drew_on_the_speakers_summary(tmp_path, monkeypatch):
    async def scenario(env):
        await kept_avoid(env)
        store = env.fri.controller.app.state.store  # Their summary has been through one withdrawal (generation 1), and a saved turn drew on it.
        with store.connection() as db:
            db.execute('INSERT INTO fri_member_summary_generations VALUES (?,?,1)', (str(GUILD), str(SPEAKER)))
        revision = (await env.fri.api('POST', '/chat/context', {'guild_id': str(GUILD), 'user_id': str(SPEAKER), 'channel_id': str(CHANNEL), 'conversation_id': f'public:{CHANNEL}'}))['revision']
        with store.connection() as db:
            db.execute("INSERT INTO fri_member_summaries VALUES (?,?,'likes puzzles',?,'[]','[]',?,?)", (str(GUILD), str(SPEAKER), revision, time.time(), time.time()))
        store.save_chat(str(GUILD), f'public:{CHANNEL}', str(SPEAKER), revision, 'earlier', 'earlier reply', 'm', 'high', verbatim=True, provenance=[], summary_generation=1, source={
            'kind': 'discord_message', 'id': str(snowflake(30)), 'user_id': str(SPEAKER), 'channel_id': str(CHANNEL), 'guild_id': str(GUILD), 'display_name': 'friend'})
        env.post.content = 'fri forget that I want no spoilers'
        await delivering(env, monkeypatch, {'kind': 'forget', 'note': 'no spoilers'}, seed=just_before_the_tool(summary_backed))
        assert said_out(env) == ['ok'] and ('avoid', 'no spoilers') not in await saved_notes(env)
    run(tmp_path, monkeypatch, scenario, text='fri remember I want no spoilers')


def test_a_forget_delivers_when_a_recent_summarized_echo_of_the_speaker_was_carried(tmp_path, monkeypatch):
    async def scenario(env):
        await kept_avoid(env)
        env.post.content = 'fri forget that I want no spoilers'
        echo = str(snowflake(81))
        env.agent.summarized[echo] = time.time()  # Gene doesn't hold it as said, so reusing it would stop the turn.

        def carried_echo(context):
            context['recent'] = [{'id': echo, 'fri': True, 'user_id': '1', 'provenance': [{'user_id': str(SPEAKER), 'revision': 0}], 'text': 'x'}]
        await delivering(env, monkeypatch, {'kind': 'forget', 'note': 'no spoilers'}, seed=just_before_the_tool(carried_echo))
        assert said_out(env) == ['ok'] and ('avoid', 'no spoilers') not in await saved_notes(env)
    run(tmp_path, monkeypatch, scenario, text='fri remember I want no spoilers')


def test_a_failed_save_check_after_a_forget_tells_the_member_and_an_outside_erasure_still_drops_it(tmp_path, monkeypatch):
    for outside in (False, True):
        async def scenario(env, outside=outside):
            await kept_avoid(env)
            env.post.content = 'fri forget that I want no spoilers'
            real, tripped = env.fri.api, False

            async def api(method, path, payload=None):
                nonlocal tripped
                if path == '/chat/turn/check' and env.agent.forgotten.get(SPEAKER, 0):  # After the forget tool ran.
                    tripped = True
                    if outside:
                        env.agent.forget(SPEAKER)  # "forget me" lands at the same moment.
                    raise UserFeedbackCheckFailure('the save changed')
                return await real(method, path, payload)
            env.fri.api = api
            await delivering(env, monkeypatch, {'kind': 'forget', 'note': 'no spoilers'})
            env.fri.api = real
            assert tripped and ('avoid', 'no spoilers') not in await saved_notes(env)
            assert (len(said_out(env)), bool(said_out(env) and 'that note was removed' in said_out(env)[0])) == ((0, False) if outside else (1, True)), outside
        case = tmp_path / str(outside)
        case.mkdir()
        run(case, monkeypatch, scenario, text='fri remember I want no spoilers')


WITHHELD = 'things changed while i was typing. ping me again and i’ll catch up.'


def said_out(env):
    return [call.args[0] for call in env.post.reply.await_args_list]


def test_a_search_or_lore_message_edited_or_deleted_mid_turn_withholds_the_reply(tmp_path, monkeypatch):
    async def scenario(env):
        body = seeded()
        await env.fri.api('POST', '/agent/memory/reflect', body)
        lore = int(body['source_ids'][0])
        found = str(snowflake(70))
        canned(env, {'turns': [hit(message_ids=[found])]})

        async def edit_found(actions, context):
            assert {int(found)} <= context['fence']['messages']
            env.agent.revised[int(found)] = time.time()
        await delivering(env, monkeypatch, {'kind': 'search_memory', 'query': 'alien'}, edit_found)
        assert said_out(env) == [WITHHELD]  # What it searched, edited while it wrote: only the notice goes.

        async def delete_lore(actions, context):
            env.agent.unsent[lore] = time.monotonic()
        env.agent.revised.clear()
        await delivering(env, monkeypatch, delete_lore)
        assert said_out(env) == [WITHHELD]  # The message a server-lore line rests on, deleted.
    run(tmp_path, monkeypatch, scenario)


def test_a_search_hit_keeps_what_its_reply_drew_on_so_a_mid_turn_edit_of_it_withholds_the_reply(tmp_path, monkeypatch):
    async def scenario(env):
        gone, ours = str(snowflake(90)), str(snowflake(91))
        env.agent.saved_turns.drawn[int(ours)] = (0, 0, {gone}, False)  # Fri's saved reply, which drew on an earlier message.
        canned(env, {'turns': [hit(message_ids=[ours])]})

        async def edit_ancestor(actions, context):
            assert int(gone) in context['fence']['messages'] and gone in context['fence']['dependencies']['messages']
            env.agent.revised[int(gone)] = time.time()
        await delivering(env, monkeypatch, {'kind': 'search_memory', 'query': 'alien'}, edit_ancestor)
        assert said_out(env) == [WITHHELD]
    run(tmp_path, monkeypatch, scenario)


def test_a_search_hit_whose_reply_quoted_a_summary_with_a_source_taken_back_is_left_out(tmp_path, monkeypatch):
    async def scenario(env):
        env.agent.summaries_rechecked = True
        env.agent.saved_turns.marked[str(snowflake(92))] = time.time()  # One of the speaker's own messages, taken back.
        canned(env, {'turns': [hit(message_ids=[str(snowflake(93))], summaries=[{'user_id': str(SPEAKER), 'generation': 1}])]})
        seen = {}

        async def work(actions, context):
            seen['receipt'] = await actions.execute({'kind': 'search_memory', 'query': 'alien'})
        await env.talk(work)
        assert seen['receipt']['turns'] == []
    run(tmp_path, monkeypatch, scenario)


def test_forget_clears_what_it_read_and_refuses_a_note_the_member_did_not_ask_to_forget(tmp_path, monkeypatch):
    async def scenario(env):
        await kept_avoid(env)
        env.post.content = 'fri whats up'
        seen = {}

        async def work(actions, context):
            seen['indirect'] = await actions.execute({'kind': 'forget', 'note': 'no spoilers'})
        await env.talk(work)
        assert 'blocked' in seen['indirect'] and ('avoid', 'no spoilers') in await saved_notes(env)
        env.post.content = 'fri forget that I want no spoilers'

        async def asked(actions, context):
            fence = context['fence']
            actions.summary_unchanged = AsyncMock()  # The summary below is only made up.
            context.update(member_summary={'text': 's'}, elsewhere=[{'x': 1}], note_sources={}, profile_origins={}, server_lore=[
                {'topic': 'mine', 'source_ids': ['1'], 'author_revisions': {str(SPEAKER): 0}, 'channel_id': str(CHANNEL)},
                {'topic': 'theirs', 'source_ids': ['2'], 'author_revisions': {str(OTHER): 0}, 'channel_id': str(CHANNEL)}],
                self_model=[])
            fence.update(summary_generation=2, summarized={'public:1'})
            seen['receipt'] = await actions.execute({'kind': 'forget', 'note': 'no spoilers'})
            seen.update(context=context, fence=fence)
        await env.talk(asked)
        context, fence = seen['context'], seen['fence']
        assert seen['receipt']['kind'] == 'forget' and context['member_summary'] is None and context['elsewhere'] == []
        assert [r['topic'] for r in context['server_lore']] == ['theirs'] and 'summary_generation' not in fence and 'summarized' not in fence
        assert fence['forgotten_baseline'] == (env.agent.forgotten[SPEAKER], context['revision'])
    run(tmp_path, monkeypatch, scenario, text='fri remember I want no spoilers')


def test_search_memory_notes_and_summaries_keep_to_what_is_open_and_unwithheld(tmp_path, monkeypatch):
    async def scenario(env):
        env.agent.summaries_rechecked = True
        place = f'public:{CHANNEL}'
        note = {'category': 'games', 'evidence': 'I like chess', 'scope': place, 'origin': None, 'sources': [str(snowflake(70))], 'provenance': [], 'id': 'n'}
        summary = {'text': 'chats about shows', 'origins': [place], 'refreshed': time.time(), 'provenance': [], 'generation': 4}
        seen = {}

        async def work(actions, context):
            actions.summary_unchanged = AsyncMock()
            context['fence']['restricted'] = True
            seen['restricted'] = await actions.execute({'kind': 'search_memory', 'query': 'chess'})
            context['fence']['restricted'] = False
            seen['open'] = await actions.execute({'kind': 'search_memory', 'query': 'chess'})
            seen.update(fence=context['fence'], actions=actions)
            env.agent.revised[int(note['sources'][0])] = time.time()
            seen['edited'] = await actions.execute({'kind': 'search_memory', 'query': 'chess'})
        canned(env, {'notes': [note], 'summary': [summary]})
        with pytest.raises(UserFeedbackCheckFailure):
            await env.talk(work)
        assert seen['restricted']['summary'] == [] and seen['open']['summary'] == [{'text': 'chats about shows'}]
        assert [n['scope'] for n in seen['open']['notes']] == [place] and seen['edited']['notes'] == []
        assert place in seen['fence']['shown'] and str(CHANNEL) in seen['actions'].sources and seen['fence']['dependencies']['summary'] == summary

        async def closed(actions, context):
            monkeypatch.setattr(fri_memory_tools, 'said_to_everyone', lambda *args: False)  # Closed since.
            seen['closed'] = await actions.execute({'kind': 'search_memory', 'query': 'chess'})
        env.agent.revised.clear()
        canned(env, {'notes': [note]})
        await env.talk(closed)
        assert seen['closed']['notes'] == []
    run(tmp_path, monkeypatch, scenario)


def test_search_memory_leaves_out_a_reply_that_drew_on_a_withheld_message(tmp_path, monkeypatch):
    async def scenario(env):
        gone, ours = str(snowflake(90)), str(snowflake(91))
        env.agent.saved_turns.drawn[int(ours)] = (0, 0, {gone}, False)
        env.agent.saved_turns.marked[gone] = time.time()
        canned(env, {'turns': [hit(message_ids=[ours])]})
        seen = {}

        async def work(actions, context):
            seen['receipt'] = await actions.execute({'kind': 'search_memory', 'query': 'alien'})
        await env.talk(work)
        assert seen['receipt']['turns'] == []  # Its reply may repeat the one taken back.
    run(tmp_path, monkeypatch, scenario)


def test_reflection_checks_every_author_before_the_model_hears_them_and_again_before_the_write(tmp_path, monkeypatch):
    async def scenario(env):
        run_model, order, real = reflecting(env), [], env.fri.api

        async def api(method, path, payload=None):
            order.append(path)
            return {'ok': len(order) < 2} if path == '/agent/authors/check' else await real(method, path, payload)
        env.fri.api = api
        fri_memory_tools.schedule_reflect(env.fri, reflection(env, provenance=[{'user_id': str(OTHER), 'revision': 0}]), {'kept': True})
        await asyncio.gather(*env.agent.reflect_tasks)
        assert order == ['/agent/authors/check', '/agent/authors/check'] and run_model.await_count == 1  # Checked again, and refused, after it.
        assert await kept(env) == [0, 0]
        env.agent.reflect_cooldowns.clear()
        run_model.reset_mock()
        env.fri.api = AsyncMock(return_value={'ok': False})
        fri_memory_tools.schedule_reflect(env.fri, reflection(env), {'kept': True})
        await asyncio.gather(*env.agent.reflect_tasks)
        run_model.assert_not_awaited()  # An erased or opted-out member's words never reach the model.
    run(tmp_path, monkeypatch, scenario)


def test_a_reflection_stops_when_learning_goes_off_and_sends_both_self_model_entries(tmp_path, monkeypatch):
    async def scenario(env):
        run_model = reflecting(env, {'lore': [], 'self_model': [{'kind': 'taste', 'topic': 'a', 'body': 'b'}, {'kind': 'opinion', 'topic': 'c', 'body': 'd'}]})
        fri_memory_tools.schedule_reflect(env.fri, reflection(env), {'kept': True})
        await asyncio.gather(*env.agent.reflect_tasks)
        assert await kept(env) == [0, 2]
        env.agent.reflect_cooldowns.clear()
        run_model.side_effect = lambda *a, **k: env.agent.config.update(learning_enabled=False) or run_model.return_value
        fri_memory_tools.schedule_reflect(env.fri, reflection(env), {'kept': True})
        await asyncio.gather(*env.agent.reflect_tasks)
        assert await kept(env) == [0, 2]  # Nothing more.
    run(tmp_path, monkeypatch, scenario)


def test_lore_and_self_model_leave_the_request_when_their_channel_closes_or_a_source_is_withheld(tmp_path, monkeypatch):
    async def scenario(env):
        body = seeded()
        await env.fri.api('POST', '/agent/memory/reflect', body)
        real, calls = env.fri.readable, []
        env.fri.readable = lambda *args: calls.append(args) or (real(*args) if len(calls) <= 2 else None)  # Open when read, closed by the last checks.
        seen = {}

        async def work(actions, context):
            seen.update(lore=context['server_lore'], model=context['self_model'])
        await env.talk(work)
        assert seen == {'lore': [], 'model': []}
        saved = env.agent.saved_turns
        row = {'source_ids': body['source_ids'], 'author_revisions': {}}
        context = {'server_lore': [row], 'self_model': [row]}
        saved.marked[body['source_ids'][0]] = time.time()
        saved.withhold(context)
        assert context['server_lore'] == [] and context['self_model'] == []
        saved.marked.clear()
        context = {'server_lore': [row], 'self_model': [row]}
        saved.closed_until = time.time()+60
        assert saved.withhold(context) == set() and context['server_lore'] == [] and context['self_model'] == []
        from fri.fri_channel_withdrawal import ChannelWithdrawals
        context = {'server_lore': [row], 'self_model': [row], 'personal_memory': None}
        ChannelWithdrawals.drop(context)
        assert context['server_lore'] == [] and context['self_model'] == []
    run(tmp_path, monkeypatch, scenario, text='fri when is movie night')


def test_lore_is_steered_only_by_this_turns_scrubbed_recent_lines_never_a_private_turns_or_an_erased_ones(tmp_path, monkeypatch):
    async def scenario(env):
        asked, shaped = [], env.fri.shaped
        env.fri.shaped = lambda context, guild, summarized, text='', channel_id='': (
            asked.append((text, channel_id)), shaped(context, guild, summarized, text, channel_id))[1]
        line = lambda n, text, **kw: {'id': str(snowflake(90-n)), 'user_id': str(SPEAKER), 'name': 'x', 'text': text,  # noqa: E731
                                      'at': time.time(), 'revision': 0, 'gene_error': False, **kw}
        env.agent.recent[CHANNEL].extend([line(1, 'zebra'), line(2, 'erased words', revision=9), line(3, 'bear', gene_error=True)])
        await env.talk(AsyncMock(), 'private')  # A /fri panel: the channel's buffer isn't theirs to steer anything, nor to fill.
        assert 'zebra' not in asked[-1][0] and asked[-1][1] == '' and len(env.agent.recent[CHANNEL]) == 3
        await env.talk(AsyncMock())
        assert 'zebra' in asked[-1][0] and str(asked[-1][1]) == str(CHANNEL)
        assert 'erased' not in asked[-1][0] and 'bear' not in asked[-1][0]  # Dropped by the privacy check, or an error row.
    run(tmp_path, monkeypatch, scenario)


def test_lore_is_not_steered_by_a_summary_echo_an_unsent_row_or_a_withheld_turn(tmp_path, monkeypatch):
    async def scenario(env):
        asked, shaped, api = [], env.fri.shaped, env.fri.api
        env.fri.shaped = lambda context, guild, summarized, text='', channel_id='': (
            asked.append(text), shaped(context, guild, summarized, text, channel_id))[1]

        async def with_turns(method, path, *args, **kwargs):
            result = await api(method, path, *args, **kwargs)
            turn = lambda word, i: {'input': word, 'source': {'id': i}, 'burst': []}  # noqa: E731
            return {**result, 'turns': [turn('wombat', '76'), turn('quokka', '77')]} if path == '/chat/context' else result
        monkeypatch.setattr(env.fri, 'api', with_turns)
        line = lambda n, text: {'id': str(snowflake(90-n)), 'user_id': str(SPEAKER), 'name': 'x', 'text': text,  # noqa: E731
                                'at': time.time(), 'revision': 0, 'gene_error': False}
        rows = [line(n, word) for n, word in enumerate(['zebra', 'lemur', 'okapi', 'tapir'], 1)]
        env.agent.recent[CHANNEL].extend(rows)
        env.agent.summarized[rows[1]['id']] = time.time()
        env.agent.unsent[int(rows[2]['id'])] = time.monotonic()
        env.agent.saved_turns.marked['77'] = time.time()
        await env.talk(AsyncMock())
        assert all(word in asked[-1] for word in ('zebra', 'tapir', 'wombat'))
        assert not any(word in asked[-1] for word in ('lemur', 'okapi', 'quokka'))
    run(tmp_path, monkeypatch, scenario)


@pytest.mark.parametrize('reread', [False, True])
def test_lore_is_not_steered_by_a_row_edited_after_the_context_was_read(tmp_path, monkeypatch, reread):
    async def scenario(env):
        await env.fri.api('POST', '/agent/memory/reflect', {**seeded(), 'lore': [{'kind': 'inside_joke', 'topic': 'quokka club', 'body': 'weekly'}], 'self_model': []})
        row = {'id': str(snowflake(90)), 'user_id': str(SPEAKER), 'name': 'x', 'text': 'quokka', 'at': time.time(), 'revision': 0, 'gene_error': False}
        env.agent.recent[CHANNEL].append(row)
        env.post.content, shaped, seen = 'fri hello', env.fri.shaped, {}

        async def work(actions, context):
            seen.update(lore=[r['topic'] for r in context.get('server_lore', [])], recent=context['recent'])
        await env.talk(work)
        assert seen['lore'] == ['quokka club'] and seen['recent']  # A clean replay: the row steers.

        def edited(*args):  # Read, then edited (a new version under the same ID) before the checks.
            out = shaped(*args)
            if not seen.get('edited'):
                seen['edited'] = True
                env.agent.recent[CHANNEL][-1] = {**row, 'at': row['at']+1}
                env.agent.channel_withdrawals.generation += reread
            return out
        env.fri.shaped = edited
        await env.talk(work)
        assert seen['lore'] == [] and not seen['recent']
    run(tmp_path, monkeypatch, scenario)


async def promotable(env, monkeypatch, erased=False, hooked=True):
    """Three of the speaker's lore rows outrank one of OTHER's by the word a live row brings. Once the context is read, that
    row is edited (and OTHER may erase themselves): dropping it promotes OTHER's row from the rows as read. Returns the race
    itself, for a test that runs it later (hooked=False)."""
    api, shaped = env.fri.api, env.fri.shaped
    for n, topic in enumerate(('a', 'b', 'c')):
        await api('POST', '/agent/memory/reflect', {**seeded(n), 'lore': [{'kind': 'inside_joke', 'topic': f'quokka zebra {topic}', 'body': 'club'}], 'self_model': []})
    await api('POST', '/agent/memory/reflect', {**seeded(9), 'user_id': str(OTHER), 'author_revisions': {str(OTHER): 0}, 'self_model': [],
                                                'lore': [{'kind': 'inside_joke', 'topic': 'quokka', 'body': 'SECRET FROM OTHER'}]})
    row = {'id': str(snowflake(90)), 'user_id': str(SPEAKER), 'name': 'x', 'text': 'zebra', 'at': time.time(), 'revision': 0, 'gene_error': False}
    env.agent.recent[CHANNEL].append(row)

    async def erase():
        if erased:
            await api('POST', '/privacy/erase', {'guild_id': str(GUILD), 'user_id': str(OTHER)})

    def edit():  # A new version under the same ID.
        env.agent.recent[CHANNEL][-1] = {**row, 'at': row['at']+1}

    async def race():
        edit()
        await erase()
    if hooked:
        async def racing(method, path, *args, **kwargs):
            result = await api(method, path, *args, **kwargs)
            if path == '/chat/context':
                await erase()
            return result

        def edited(*args):
            out = shaped(*args)
            edit()
            return out
        monkeypatch.setattr(env.fri, 'api', racing)
        env.fri.shaped = edited
    return race


@pytest.mark.parametrize('erased', [True, False])
def test_lore_a_dropped_row_promotes_is_checked_before_the_model_reads_it(tmp_path, monkeypatch, erased):
    async def scenario(env):
        await promotable(env, monkeypatch, erased)
        seen = []

        async def work(actions, context):
            seen.append((json.dumps(context.get('server_lore', [])), turn_provenance(context, SPEAKER)))
        if erased:
            with pytest.raises(ControllerRejected):  # Their erasure is in the turn's check, which covers the lore as shown.
                await env.talk(work)
            assert not seen
        else:
            await env.talk(work)
            assert 'SECRET FROM OTHER' in seen[0][0] and {'user_id': str(OTHER), 'revision': 0} in seen[0][1]
    run(tmp_path, monkeypatch, scenario, text='fri quokka')


@pytest.mark.parametrize('erased', [True, False])
def test_lore_a_tool_follow_up_promotes_is_checked_and_kept_in_the_turns_provenance(tmp_path, monkeypatch, erased):
    async def scenario(env):
        race = await promotable(env, monkeypatch, erased, hooked=False)
        seen = []

        async def respond(self, text, context, *, ready=None):
            await ready()
            if not seen:
                seen.append('first')
                await race()  # During the tool.
                return await env.fri.chat_once(text, {**context})  # As fri_runner's follow-up copies it.
            seen.append(json.dumps(context.get('server_lore', [])))
            return ChatResult(status='completed', reply='ok', response_kind='reply')
        monkeypatch.setattr(Chat, 'respond', respond)
        talk = env.fri.talk(GUILD, CHANNEL, SPEAKER, env.post.content, 'public', event=env.post,
                            typing=AsyncMock(return_value=True))
        if erased:
            with pytest.raises(ControllerRejected):
                await talk
            assert seen == ['first']  # The follow-up never reached the model.
        else:
            result = await talk
            assert 'SECRET FROM OTHER' in seen[1] and {'user_id': str(OTHER), 'revision': 0} in result.turn['provenance']
    run(tmp_path, monkeypatch, scenario, text='fri quokka')


@pytest.mark.parametrize('how', ['marked', 'unknown ancestry'])
def test_lore_is_not_steered_by_a_turn_withheld_after_the_context_was_read(tmp_path, monkeypatch, how):
    async def scenario(env):
        await env.fri.api('POST', '/agent/memory/reflect', {**seeded(), 'lore': [{'kind': 'inside_joke', 'topic': 'quokka club', 'body': 'weekly'}], 'self_model': []})
        api, shaped, seen, saved = env.fri.api, env.fri.shaped, {}, env.agent.saved_turns
        if how == 'unknown ancestry':  # A live row too, as most turns have one.
            env.agent.recent[CHANNEL].append({'id': str(snowflake(90)), 'user_id': str(SPEAKER), 'name': 'x', 'text': 'zebra', 'at': time.time(), 'revision': 0, 'gene_error': False})

        async def with_turns(method, path, *args, **kwargs):
            result = await api(method, path, *args, **kwargs)
            turn = {'input': 'quokka', 'reply': 'club night', 'source': {'id': '77'}, 'burst': []}
            return {**result, 'turns': [turn]} if path == '/chat/context' else result

        def withdrawn(*args):  # Read, then a withdrawal lands (for this turn's message, or any one a reply's ancestry can't clear).
            out = shaped(*args)
            if seen.get('late'):
                if how == 'marked':
                    saved.marked['77'] = time.time()
                else:
                    saved.pending['99'] = {}
            return out

        async def work(actions, context):
            seen['lore'] = [r['topic'] for r in context.get('server_lore', [])]
        monkeypatch.setattr(env.fri, 'api', with_turns)
        env.fri.shaped = withdrawn
        await env.talk(work)
        assert seen['lore'] == ['quokka club']  # A clean replay: the saved turn steers.
        seen['late'] = True
        await env.talk(work)
        assert seen['lore'] == []
    run(tmp_path, monkeypatch, scenario)


def test_a_pending_clarification_turn_gets_no_unaddressed_followup_flag(tmp_path, monkeypatch):
    async def scenario(env):
        work, api = AsyncMock(), env.fri.api

        async def pending(method, path, *args, **kwargs):
            result = await api(method, path, *args, **kwargs)
            return {**result, 'pending': {'goal': 'x', 'provenance': [], 'revision': 0, 'request_text': 'x', 'source': {'id': '1', 'user_id': '0', 'channel_id': '0'}}} if path == '/chat/context' else result
        await env.talk(work, unaddressed_followup=True)
        assert work.await_args.args[1].get('unaddressed_followup') is True
        env.fri.api = pending
        await env.talk(work, unaddressed_followup=True)
        context = work.await_args.args[1]
        assert context.get('pending') and 'unaddressed_followup' not in context  # Quiet or a react isn't allowed with it.
    run(tmp_path, monkeypatch, scenario)
