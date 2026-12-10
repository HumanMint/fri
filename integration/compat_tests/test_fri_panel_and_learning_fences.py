"""A /fri panel turn held to its author's erasures like a DM's (fri #288), and a learning pass's summary request held to
every record author's (fri #289)."""

import asyncio
from types import SimpleNamespace

import pytest

from compat_tests.mention_helpers import environment
from compat_tests.panel_helpers import (
    LEARNING_WITHDRAWALS as LEARNING_WITHDRAWALS,
)
from compat_tests.panel_helpers import batch as batch
from compat_tests.panel_helpers import model
from compat_tests.panel_helpers import panel as panel
from compat_tests.panel_helpers import shown as shown
from compat_tests.panel_helpers import skipped as skipped
from compat_tests.test_fri_learning import HistoryChannel, dm_owner, learning  # noqa: F401 (the fixture)
from fri.fri_chat import ChatResult
from fri.fri_errors import UNREACHABLE, ControllerUnavailable

QUESTION = 'what is the current Python release?'


def erase(agent, store, moved):
    if moved == 'local':
        agent.forget(20, erased=True)  # As receive() takes in their "forget me", before Gene has it.
    elif moved == 'gene':
        store.personal_control('20', 'disable')
    elif moved == 'someone else':
        agent.forget(30, erased=True)
        store.personal_control('30', 'disable')
    elif moved == 'web lookups off':
        agent.state['web_search_enabled'] = False


@pytest.mark.parametrize('when', ['during the sign-in', 'while the model answers'])
@pytest.mark.parametrize('moved', ['local', 'gene', 'someone else'])
def test_a_panel_reply_is_held_to_its_authors_erasures_like_a_dms(monkeypatch, tmp_path, moved, when):
    """fri #288: the panel's own reply. Erased during its sign-in, the model is asked nothing; erased while it answers,
    the reply isn't shown or recorded, as a DM's isn't sent: Gene's revision and the local count are read last before
    the panel shows it. An erasure through Gene was caught on main already, by Gene's turn check, which still says
    so; a "forget me" here wasn't. Someone else's erasure changes nothing."""
    async def scenario():
        fri, agent, store, *_ = environment(monkeypatch, tmp_path, channel_id=1)
        interaction = panel(fri)
        asked = []

        async def respond(text, context, ready):
            if when == 'during the sign-in':
                erase(agent, store, moved)
            await ready()
            asked.append(text)
            if when == 'while the model answers':
                erase(agent, store, moved)
            return ChatResult(status='completed', reply='lol same')

        model(fri, tmp_path, respond)
        api, saved = fri.api, []

        async def recording(method, path, payload=None):
            if path == '/chat/turn':
                saved.append(payload)
            return await api(method, path, payload)

        fri.api = recording
        try:
            await fri.chat_interaction(interaction, 'how was your day')
            if moved == 'someone else':
                assert asked and saved and 'lol same' in shown(interaction)
                return
            assert asked == ([] if when == 'during the sign-in' else ['how was your day'])
            assert not saved and 'lol same' not in shown(interaction)
            if moved == 'local':  # Gene doesn't know of it yet: the panel's own checks stop it.
                assert shown(interaction) == skipped()
            # Through Gene, Gene's turn check stops it first and says so, as on main.
        finally:
            await fri.close()
    asyncio.run(scenario())


SAID = 'member thirty swears by the synthetic-quartz-banjo'


def drawn_turn(monkeypatch, tmp_path, erase_at=None):
    """Member 20's panel turn, its reply drawing on a saved reply attributed to member 30 (fri #290's round 1). Returns
    the controller calls in order, how many came before the reply was shown (None if it wasn't), and what the panel
    showed. erase_at: the call during which member 30 erases, through Gene."""
    async def scenario():
        fri, agent, store, *_ = environment(monkeypatch, tmp_path, channel_id=1)
        interaction = panel(fri)
        store.save_chat('123', 'private:456', '20', 0, 'what did they say', SAID, 'model', 'high',
                        provenance=[{'user_id': '30', 'revision': 0}])

        async def respond(text, context, ready):
            await ready()
            return ChatResult(status='completed', reply='they said '+SAID)

        model(fri, tmp_path, respond)
        api, calls, display = fri.api, [], []

        async def watching(method, path, payload=None):
            calls.append(path)
            if len(calls)-1 == erase_at:
                store.personal_control('30', 'disable')
            return await api(method, path, payload)

        fri.api = watching
        edit = interaction.edit_original_response.side_effect

        async def showing(**kwargs):
            if any('synthetic-quartz-banjo' in (embed.description or '') for embed in kwargs.get('embeds') or []):
                display.append(len(calls))
            return SimpleNamespace(id=1234) if edit is None else await edit(**kwargs)

        interaction.edit_original_response.side_effect = showing
        try:
            await fri.chat_interaction(interaction, 'remind me what they said')
            return calls, display[0] if display else None, shown(interaction)
        finally:
            await fri.close()
    return asyncio.run(scenario())


def test_a_memory_control_from_the_panel_still_hears_how_it_went(monkeypatch, tmp_path):
    """Guard: "forget me" from the panel is the member's own erasure, not one that stops their turn: it says it's done."""
    async def scenario():
        fri, agent, store, *_ = environment(monkeypatch, tmp_path, channel_id=1)
        interaction = panel(fri)
        try:
            await fri.chat_interaction(interaction, 'forget me')
            assert 'erased our saved chats' in shown(interaction)
        finally:
            await fri.close()
    asyncio.run(scenario())


@pytest.mark.parametrize('moved', ['local', 'gene', 'local, during the read', 'both', 'controller down', 'someone else',
                                   'nothing'])
def test_a_learning_passs_summary_request_carries_no_record_whose_author_erased(learning, monkeypatch, moved):  # noqa: F811
    """fri #289: a learning pass sent the batch of members' recent public messages to the summary model with no
    erasure check, so a member who erased during its sign-in, here or through Gene, still had their text sent (Gene's
    finish refused it only afterwards). Signed in, every record's author is read again: Gene's revision, then their
    erasures here since the record was read (a "forget me" during that read counts). A record whose author moved is
    dropped before anything is sent, and the rest go; with none left, nothing is. The controller unreachable there is
    the pass's existing failure. With nothing moved, the request is main's."""
    async def scenario():
        agent, store, (first, second), finishes, asked, signing = batch(learning, monkeypatch)
        profile = agent.profile.side_effect
        api = agent.fri.api
        async def unavailable(method, path, payload=None):
            if path == '/agent/authors/check':
                raise ControllerUnavailable(UNREACHABLE)
            return await api(method, path, payload)

        def move():
            if moved in ('local', 'both'):
                agent.forget(11, erased=True)
            if moved in ('gene', 'both'):
                store.personal_control('11', 'disable')
            if moved == 'both':
                agent.forget(14, erased=True)
            if moved == 'someone else':
                agent.forget(30, erased=True)
                store.personal_control('30', 'disable')
            if moved == 'controller down':
                agent.fri.api = unavailable

        if moved == 'local, during the read':
            def reading(channel, user):
                if user == 11 and not agent.forgotten.get(11):
                    agent.forget(11, erased=True)  # Taken in while its record's privacy is read, once.
                return profile(channel, user)
            agent.profile.side_effect = reading
        else:
            signing.append(move)
        await agent.learn()
        ids = [[record['id'] for record in data['messages']] for data in asked]
        if moved in ('someone else', 'nothing'):
            assert ids == [[first, second]] and set(asked[0]) == {'messages'}
            assert set(asked[0]['messages'][0]) == {'id', 'user_id', 'role_id', 'revision', 'text', 'at'}
            assert not finishes[-1]['error']
        elif moved == 'controller down':
            assert asked == [] and finishes[-1]['error']
        elif moved == 'both':
            # Nothing left to send is an empty batch, not a failed summary: no usage, and its scans count as read
            # (fri #290's round 1).
            assert asked == [] and not finishes[-1]['error'] and finishes[-1]['records'] == []
            assert finishes[-1]['counters'] == {'input_tokens': 0, 'output_tokens': 0, 'reasoning_output_tokens': 0}
            assert finishes[-1]['scanned'] == 2
        else:
            assert ids == [[second]]  # Their text never reached the model; the other member's did.
            assert [record['id'] for record in finishes[-1]['records']] == [second]

    asyncio.run(scenario())


