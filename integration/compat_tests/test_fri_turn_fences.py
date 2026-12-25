"""Save-after-delivery fences: what is checked before Discord, and what is recorded after."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from compat_tests.mention_helpers import environment
from compat_tests.test_fri_runtime import configured
from fri.fri import UNATTRIBUTED, UNAVAILABLE
from fri.fri_chat import ChatResult
from fri.fri_errors import ControllerRejected
from fri.panels import PrivatePanels


def staged(fri, context, result=None):
    scope = {'guild_id': '123', 'channel_id': '1', 'user_id': '20', 'conversation_id': 'public:1'}
    source = SimpleNamespace(model_dump=lambda: {'kind': 'discord_message', 'id': '1', 'user_id': '20'})
    return fri.stage_turn(scope, source, 'yo', {'revision': 0, 'model': 'm', 'effort': 'high', **context},
                          result or ChatResult(reply='an answer', status='completed'))


def test_unattributed_fri_reference_answers_live_but_retains_nothing_derived(monkeypatch):
    async def scenario():
        fri = configured(monkeypatch)
        fri._connection.user = SimpleNamespace(id=99)
        fri.api = AsyncMock(return_value={'messages': {}})  # Unknown, e.g. sent before provenance existed.
        context = {'reply_target': [{'source': {'id': '777', 'user_id': '99'}, 'text': 'old fri answer',
                                     'privacy_revision': None}]}
        scope = {'guild_id': '123', 'user_id': '20'}
        await fri.resolve_references(scope, context)
        assert context['unattributed_reference'] and context['reference_provenance'] == []
        result = staged(fri, context)
        assert result.reply == 'an answer'  # The live reply is unchanged.
        assert result.turn['reply'] == UNATTRIBUTED and not result.turn['verbatim'] and result.echo is None
        fri.api = AsyncMock(return_value={'messages': {'777': {'verbatim': False, 'provenance': []}}})
        context.pop('unattributed_reference')
        await fri.resolve_references(scope, context)
        assert context['unattributed_reference']  # A breadcrumbed private read is never re-derived.
        fri.api = AsyncMock(return_value={'messages': {'777': {'verbatim': True, 'provenance': [
            {'user_id': '30', 'revision': 2}, {'user_id': '40', 'revision': 0}]}}})
        context.pop('unattributed_reference')
        await fri.resolve_references(scope, context)
        assert 'unattributed_reference' not in context
        assert staged(fri, context).turn['provenance'] == [{'user_id': '30', 'revision': 2},
                                                          {'user_id': '40', 'revision': 0}]
        await fri.close()
    asyncio.run(scenario())


def test_post_delivery_record_failure_keeps_the_delivered_reply(monkeypatch, tmp_path):
    async def scenario():
        fri, agent, store, _, channel, message, calls, _ = environment(monkeypatch, tmp_path, channel_id=1)
        controller = fri.api

        async def api(method, path, payload=None):
            if path == '/chat/turn':
                calls.append((path, payload))
                raise ControllerRejected('synthetic refusal after delivery')
            return await controller(method, path, payload)

        fri.api = api
        fri.chat_once.return_value = ChatResult(status='completed', reply='delivered anyway')
        event = message('fri yo')
        try:
            with patch('fri.fri_agent.asyncio.sleep', new=AsyncMock()):
                await agent.handle(event)
            event.reply.assert_awaited_once()
            assert event.reply.await_args.args[0] == 'delivered anyway'
            paths = [path for path, _ in calls]
            assert paths.index('/chat/turn/check') < paths.index('/chat/turn')  # Checked, delivered, then saved.
            assert not store.chat_context('123', 'public:1', '20')['turns']
        finally:
            await fri.close()
    asyncio.run(scenario())


def test_displayed_panel_answer_is_recorded(monkeypatch):
    async def scenario():
        fri = configured(monkeypatch)
        fri.private_panels = PrivatePanels()
        interaction = SimpleNamespace(id=100, user=SimpleNamespace(id=20, display_name='bo'), guild_id=123,
            channel_id=456, response=SimpleNamespace(is_done=lambda: True),
            message=SimpleNamespace(id=1234, flags=SimpleNamespace(ephemeral=True)),
            edit_original_response=AsyncMock(return_value=SimpleNamespace(id=1234)),
            delete_original_response=AsyncMock())
        fri.talk = AsyncMock(return_value=ChatResult(reply='shown', status='completed', turn={'reply': 'shown'}))
        fri.api = AsyncMock(return_value={'ok': True})
        await fri.chat_interaction(interaction, 'a question')
        assert [call.args[1] for call in fri.api.await_args_list] == ['/chat/turn']
        await fri.close()
    asyncio.run(scenario())



def test_unresolved_fri_reference_is_withheld_from_the_model(monkeypatch, tmp_path):
    from compat_tests.test_fri_endings import source
    async def scenario():
        fri, agent, store, _, channel, message, calls, _ = environment(monkeypatch, tmp_path, channel_id=1)
        old = message('ash is moving to denver next month', user=99, age=20)
        old.author.bot = True
        store.save_chat('123', 'public:1', '20', 0, 'where is ash moving', old.content, 'm', 'high',
                        source=source(age=30, channel='1'), provenance=[{'user_id': '30', 'revision': 0}],
                        reply_message_id=str(old.id), verbatim=True)
        store.personal_control('30', 'disable')  # The Fri reply's source erases.
        event = message('fri wait where?', user=40)
        event.reference = SimpleNamespace(message_id=old.id, channel_id=channel.id)
        fri.chat_once.return_value = ChatResult(status='completed', reply='which one? i dont have that anymore')
        try:
            with patch('fri.fri_agent.asyncio.sleep', new=AsyncMock()):
                await agent.handle(event)
            context = fri.chat_once.await_args.args[1]
            assert context['reply_target'][0]['text'] == UNAVAILABLE and context['unattributed_reference']
            assert 'denver' not in str(context['reply_target'])
            event.reply.assert_awaited_once()
            saved = store.chat_context('123', 'public:1', '40')['turns']
            assert saved and saved[-1]['reply'] == UNATTRIBUTED
        finally:
            await fri.close()
    asyncio.run(scenario())


def test_nested_diagnosis_is_kept_only_as_a_breadcrumb(monkeypatch, tmp_path):
    from fri.state.control_store import Controls
    async def scenario():
        fri, agent, store, _, _, message, _, _ = environment(monkeypatch, tmp_path, channel_id=1)
        event = message('fri play a song')
        Controls(store).poll(['play'])
        controller = fri.api

        async def api(method, path, payload=None):
            if path.startswith('/controls/') and path.endswith('/result'):
                return {'done': True, 'uncertain': 'Gene restarted before confirming the command'}
            return await controller(method, path, payload)

        fri.api = api
        fri.chat_once.side_effect = [ChatResult(status='completed', action={
            'kind': 'gene_command', 'action': 'play', 'argument': 'a song'}),
            ChatResult(status='completed', reply='diagnostic evidence marker')]
        agent.run = AsyncMock(side_effect=[
            ({'action': 'investigate', 'source_id': str(event.id)}, {}, 'completed'),
            ({'summary': 'diagnostic evidence marker', 'proposed_request': ''}, {}, 'completed')])
        try:
            with patch('fri.fri_actions.asyncio.sleep', new=AsyncMock()):
                result = await fri.talk(123, 1, 20, event.content, 'public', event=event)
            assert fri.chat_once.await_args.args[1]['action_result']['diagnostic']
            assert result.reply == 'diagnostic evidence marker'
            assert result.turn['verbatim'] is False and 'diagnostic evidence' not in result.turn['reply']
            assert result.echo is None
        finally:
            await fri.close()
    asyncio.run(scenario())


MARKER = 'ash is moving to denver next month'


def test_history_derived_draft_is_refused_after_its_source_erases(monkeypatch, tmp_path):
    from fri.fri_requests import DraftView
    async def scenario():
        fri, agent, store, _, channel, message, _, _ = environment(monkeypatch, tmp_path, channel_id=1)
        original = message(MARKER, user=30, age=40)
        first = message('fri explain that', age=20)
        first.reference = SimpleNamespace(message_id=original.id, channel_id=channel.id)
        first.reply.return_value = SimpleNamespace(id=first.id+1, content=MARKER)
        follow = message('fri draft a feature request using that earlier discussion')
        follow.reply.return_value = SimpleNamespace(id=follow.id+1, content='here is the draft')
        fri.chat_once.side_effect = [ChatResult(status='completed', reply=MARKER),
                                     ChatResult(status='completed', reply='here is the draft',
                                                draft='Add a moving checklist because '+MARKER)]
        try:
            with patch('fri.fri_agent.asyncio.sleep', new=AsyncMock()):
                await agent.handle(first)
                agent.recent.clear()  # The follow-up relies on saved history only.
                await agent.handle(follow)
            view = follow.reply.await_args.kwargs['view']
            assert view.fence['provenance'] == [{'user_id': '30', 'revision': 0}]
            await view.fenced()  # Still valid before the erasure.
            store.erase_user('30')
            with pytest.raises(ControllerRejected):
                await view.fenced()  # Preview refuses.
            reviewed = DraftView(fri, 20, view.draft, reviewed=True, source_id=view.source_id, fence=view.fence)
            click = SimpleNamespace(user=SimpleNamespace(id=20), guild_id=123, channel_id=1, channel=channel,
                message=SimpleNamespace(author=fri.user), response=SimpleNamespace(defer=AsyncMock()),
                edit_original_response=AsyncMock())
            with pytest.raises(ControllerRejected):
                await reviewed.submit(click)
            with store.connection() as db:
                assert not db.execute('SELECT 1 FROM jobs WHERE user_id=?', ('20',)).fetchone()
        finally:
            await fri.close()
    asyncio.run(scenario())


def history_source(age=25):
    from compat_tests.test_fri_endings import source
    return source(age=age, channel='1')


def queue_play(store, argument_seen):
    from fri.state.control_store import Controls
    controls = Controls(store)
    controls.poll(['play', 'volume'])  # Gene is online, so commands are offered.

    async def deliver(_):
        claim = controls.poll(['play', 'volume'])
        if claim:
            argument_seen.append(claim['argument'])
            controls.finish(claim['id'], claim['lease'], {'output': 'queued it'})
    return controls, deliver


def test_history_derived_command_argument_is_refused(monkeypatch, tmp_path):
    async def scenario():
        fri, _, store, _, _, message, _, _ = environment(monkeypatch, tmp_path, channel_id=1)
        seen = []
        controls, deliver = queue_play(store, seen)
        store.save_chat('123', 'public:1', '20', 0, 'fri what did ash say?', MARKER, 'm', 'high',
                        source=history_source(), provenance=[{'user_id': '30', 'revision': 0}])
        event = message('fri play their recommendation')
        fri.chat_once.side_effect = [
            ChatResult(status='completed', action={'kind': 'gene_command', 'action': 'play', 'argument': MARKER}),
            ChatResult(status='completed', reply='say the song name and ill queue it')]
        try:
            with patch('fri.fri_actions.asyncio.sleep', new=deliver):
                result = await fri.talk(123, 1, 20, event.content, 'public', event=event)
            receipt = fri.chat_once.await_args.args[1]['action_results'][-1]
            assert 'own message' in str(receipt)
            assert not seen and not controls.recent('20', '123', 'public:1')
            assert result.reply == 'say the song name and ill queue it'
        finally:
            await fri.close()
    asyncio.run(scenario())


@pytest.mark.parametrize(('text', 'action', 'argument'), [
    ('fri play never gonna give you up by rick astley', 'play', 'Never Gonna Give You Up - Rick Astley'),
    ('fri play Halo by Beyoncé', 'play', 'Halo Beyonce'),
    ('fri turn it up', 'volume', '70')])
def test_own_command_words_still_run_with_peers_in_context(monkeypatch, tmp_path, text, action, argument):
    async def scenario():
        fri, _, store, _, _, message, _, _ = environment(monkeypatch, tmp_path, channel_id=1)
        seen = []
        controls, deliver = queue_play(store, seen)
        store.save_chat('123', 'public:1', '20', 0, 'fri what did ash say?', MARKER, 'm', 'high',
                        source=history_source(), provenance=[{'user_id': '30', 'revision': 0}])
        event = message(text)
        fri.chat_once.side_effect = [
            ChatResult(status='completed', action={'kind': 'gene_command', 'action': action, 'argument': argument}),
            ChatResult(status='completed', reply='done')]
        try:
            with patch('fri.fri_actions.asyncio.sleep', new=deliver):
                result = await fri.talk(123, 1, 20, event.content, 'public', event=event)
            assert seen == [argument] and result.turn['provenance'] == [{'user_id': '30', 'revision': 0}]
            assert [row['grounded'] for row in controls.recent('20', '123', 'public:1')] == [True]
        finally:
            await fri.close()
    asyncio.run(scenario())


@pytest.mark.parametrize('erasure', ['after_submission', 'between_fence_and_write'])
def test_submitted_derived_draft_keeps_its_sources(monkeypatch, tmp_path, erasure):
    from fri.fri_requests import DraftView
    async def scenario():
        fri, _, store, _, channel, message, _, _ = environment(monkeypatch, tmp_path, channel_id=1)
        store.save_chat('123', 'public:1', '20', 0, 'fri what did ash say?', MARKER, 'm', 'high',
                        source=history_source(), provenance=[{'user_id': '30', 'revision': 0}])
        event = message('fri draft a feature request from that earlier discussion')
        fri.chat_once.return_value = ChatResult(status='completed', reply='here is the draft',
                                                draft='Add a moving checklist because '+MARKER)
        try:
            result = await fri.talk(123, 1, 20, event.content, 'public', event=event)
            view = DraftView(fri, 20, result.draft, reviewed=True, fence=result.turn)
            click = SimpleNamespace(user=SimpleNamespace(id=20), guild_id=123, channel_id=1, channel=channel,
                message=SimpleNamespace(author=fri.user), response=SimpleNamespace(defer=AsyncMock()),
                edit_original_response=AsyncMock())
            controller = fri.api
            async def api(method, path, payload=None):
                if path == '/requests' and erasure == 'between_fence_and_write':
                    store.erase_user('30')  # After the fence passed, before the job exists.
                return await controller(method, path, payload)
            fri.api = api
            if erasure == 'between_fence_and_write':
                with pytest.raises(ControllerRejected):
                    await view.submit(click)
            else:
                await view.submit(click)
                store.erase_user('30')
            with store.connection() as db:
                bodies = [row[0] for row in db.execute('SELECT body FROM jobs')]
            assert all(MARKER not in body for body in bodies)
            assert bodies == ([] if erasure == 'between_fence_and_write' else
                              ['[Request withdrawn: someone it drew on changed their privacy settings]'])
        finally:
            await fri.close()
    asyncio.run(scenario())


def test_gene_error_text_reaches_only_the_repair_investigation(monkeypatch, tmp_path):
    import discord

    from fri.fri_agent import GENE_ERROR
    async def scenario():
        fri, agent, _, _, _, message, _, _ = environment(monkeypatch, tmp_path, channel_id=1)
        agent.gene_id = 88
        error = message('', user=88, age=20)
        error.author.bot = True
        # Red Audio's no-match embed echoes the member's query, so it can't be attributed.
        error.embeds = [discord.Embed(title='Unable To Play Tracks', description='No tracks found for `failed '+MARKER+'`.')]
        try:
            await agent.handle(message('!play failed '+MARKER, user=30, age=30))
            await agent.handle(error)
            event = message('fri explain that gene error')
            fri.chat_once.return_value = ChatResult(status='completed', reply='gene hit an error')
            await fri.talk(123, 1, 20, event.content, 'public', event=event)
            shown = fri.chat_once.await_args.args[1]['recent']
            assert MARKER not in str([row for row in shown if row['gene_error']])
            assert [row['text'] for row in shown if row['gene_error']] == [GENE_ERROR]
            raw = await agent.context_messages(1, raw_errors=True)
            assert MARKER in [row for row in raw if row['gene_error']][0]['text']
        finally:
            await fri.close()
    asyncio.run(scenario())


def relabel_ash_mid_turn(fri, store):
    """Ash clears chats after Bo's history was read; a fresh summary then labels ash with the new revision."""
    import time
    controller, changed = fri.api, []

    async def api(method, path, payload=None):
        if path == '/agent/context' and not changed:
            changed.append(True)
            store.clear_chats('30')
            with store.connection() as db:
                db.execute('INSERT INTO agent_summaries(channel_id,body,authors,at,revisions) VALUES (?,?,?,?,?)',
                           ('1', 'ash now likes chess', '["30"]', time.time(), '{"30": 1}'))
        return await controller(method, path, payload)
    fri.api = api


def test_own_erasure_after_the_draft_fence_refuses_the_request(monkeypatch, tmp_path):
    from fri.fri_requests import DraftView
    async def scenario():
        fri, _, store, _, channel, message, _, _ = environment(monkeypatch, tmp_path, channel_id=1)
        event = message('fri draft a feature for me')
        fri.chat_once.return_value = ChatResult(status='completed', reply='draft ready', draft='Add a personal checklist')
        try:
            result = await fri.talk(123, 1, 20, event.content, 'public', event=event)
            view = DraftView(fri, 20, result.draft, reviewed=True, fence=result.turn)
            click = SimpleNamespace(user=SimpleNamespace(id=20), guild_id=123, channel_id=1, channel=channel,
                message=SimpleNamespace(author=fri.user), response=SimpleNamespace(defer=AsyncMock()),
                edit_original_response=AsyncMock())
            controller = fri.api
            async def api(method, path, payload=None):
                if path == '/requests':
                    store.erase_user('20')
                return await controller(method, path, payload)
            fri.api = api
            with pytest.raises(ControllerRejected):
                await view.submit(click)
            with store.connection() as db:
                assert not db.execute('SELECT 1 FROM jobs').fetchone()
        finally:
            await fri.close()
    asyncio.run(scenario())



def test_history_saved_without_provenance_is_withheld(monkeypatch, tmp_path):
    from fri.fri import LEGACY
    async def scenario():
        fri, _, store, _, _, message, _, _ = environment(monkeypatch, tmp_path, channel_id=1)
        # Saved before this release (or by a legacy companion): it may quote ash, with no record of it.
        store.save_chat('123', 'public:1', '20', 0, 'fri where is ash moving', MARKER, 'm', 'high', source=history_source())
        store.save_chat('123', 'public:1', '20', 0, 'fri thanks', 'anytime', 'm', 'high',
                        source=history_source(24), provenance=[])
        question = {'goal': 'web', 'question': 'before or after ash moves to denver?', 'topic': 'how are the lakers doing'}
        store.save_chat('123', 'public:1', '20', 0, 'fri how are the lakers doing', question['question'], 'm', 'high',
                        source=history_source(23), clarification=question)
        event = message('fri what did you tell me earlier')
        fri.chat_once.return_value = ChatResult(status='completed', reply='something from before i tracked sources')
        try:
            result = await fri.talk(123, 1, 20, event.content, 'public', event=event)
            shown = fri.chat_once.await_args.args[1]
            assert [turn['reply'] for turn in shown['turns']] == [LEGACY, 'anytime', LEGACY]
            assert shown.get('pending') is None and MARKER not in str(shown)
            assert result.turn['provenance'] == []
        finally:
            await fri.close()
    asyncio.run(scenario())


def test_an_answer_sent_while_the_question_is_being_saved_is_not_lost(monkeypatch, tmp_path, fast_waits):
    async def scenario():
        fri, agent, store, _, _, message, _, _ = environment(monkeypatch, tmp_path, channel_id=1)
        from fri.state.control_store import Controls
        Controls(store).poll(['play'])  # The executor only accepts a clarify goal the catalog offers.
        first, answer = message('fri play'), message('blind melon no rain')
        saving, release = asyncio.Event(), asyncio.Event()
        controller, talked = fri.api, []

        async def api(method, path, body=None):
            if path == '/chat/turn':
                saving.set()
                await release.wait()
            return await controller(method, path, body)
        fri.api = api
        talk = fri.talk
        async def spy(*args, **kwargs):
            talked.append(args[3])
            return await talk(*args, **kwargs)
        fri.talk = spy
        fri.chat_once.side_effect = [ChatResult(status='completed', action={
            'kind': 'clarify', 'goal': 'play', 'topic': '', 'question': 'what song?'}),  # Its receipt, then the text.
            ChatResult(status='completed', reply='what song?')]
        first.reply.return_value = SimpleNamespace(id=first.id+1, content='what song?')
        task = asyncio.create_task(agent.handle(first))
        try:
            await asyncio.wait_for(saving.wait(), 5)  # The member has the question; it isn't saved yet.
            pending = asyncio.create_task(agent.handle(answer))
            await asyncio.sleep(0.25)
            assert talked == ['fri play']  # The answer waits for the save instead of being dropped.
            release.set()
            await asyncio.wait_for(task, 5)
            with patch('fri.fri_agent.asyncio.sleep', new=AsyncMock()):
                await asyncio.wait_for(pending, 5)
            assert talked == ['fri play', 'blind melon no rain']
        finally:
            release.set()
            await task
            await fri.close()
    asyncio.run(scenario())


def hold_first_save(fri):
    saving, release = asyncio.Event(), asyncio.Event()
    controller = fri.api

    async def api(method, path, body=None):
        if path == '/chat/turn' and not saving.is_set():
            saving.set()
            await release.wait()
        return await controller(method, path, body)
    fri.api = api
    return saving, release


@pytest.mark.parametrize('text', ['fri forget me', '<@99> forget me'])
def test_privacy_requests_never_wait_for_an_earlier_delivery(monkeypatch, tmp_path, text):
    async def scenario():
        fri, agent, store, _, _, message, _, _ = environment(monkeypatch, tmp_path, channel_id=1)
        initial, privacy = message('fri hello'), message(text)
        sending, release = asyncio.Event(), asyncio.Event()

        async def send(content, **kwargs):
            sending.set()
            await release.wait()
            return SimpleNamespace(id=initial.id+100, content=content)
        initial.reply.side_effect = send
        real_sleep = asyncio.sleep
        async def no_debounce(*args, **kwargs):
            await real_sleep(0)
        monkeypatch.setattr('fri.fri_agent.asyncio.sleep', no_debounce)
        first = asyncio.create_task(agent.handle(initial))
        second = None
        try:
            await asyncio.wait_for(sending.wait(), 5)
            second = asyncio.create_task(agent.handle(privacy))
            await real_sleep(0.1)
            assert store.chat_context('123', 'public:1', '20')['revision'] == 1  # Erased at once.
        finally:
            release.set()
            await first
            if second:
                await second
            await fri.close()
    asyncio.run(scenario())

