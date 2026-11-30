"""Which earlier words a "look again" may search, before the controller checks them again (no controller here)."""

from types import SimpleNamespace

import pytest

from fri.fri_actions import OWN_TURNS, Actions

ASKED = 'can you explain the lantern heist quest in skyforge 3'
TOPIC = 'the lantern heist quest in skyforge 3'


def actions(capabilities=(OWN_TURNS,), invitation=None, turns=None):
    fri = SimpleNamespace(capabilities=frozenset(capabilities), guild_id=123, owner_id=1)
    found = Actions(SimpleNamespace(fri=fri, channel_guild=lambda _: 123, state={}), 20, 1, True)
    found.invitation = invitation
    found.turn_context = {'turns': [{'input': ASKED, 'reply': 'nothing verified yet'}] if turns is None else turns}
    return found


def test_the_speakers_own_saved_question_can_be_searched_again():
    assert actions().said_earlier(TOPIC)
    assert 'own recent messages' in actions().no_topic()['blocked']


@pytest.mark.parametrize('case', ['older_controller', 'invitation', 'fri_reply', 'absent', 'private_detail'])
def test_nothing_else_can(case):
    query = {'absent': 'a topic nobody asked about', 'private_detail': 'friend@example.com'}.get(case, TOPIC)
    found = actions(capabilities=() if case == 'older_controller' else (OWN_TURNS,),
                    invitation=SimpleNamespace(outside=False) if case == 'invitation' else None,
                    turns=[{'input': 'what about that quest', 'reply': 'you mean '+TOPIC+'?'}] if case == 'fri_reply'
                    else [{'input': ASKED+' friend@example.com'}] if case == 'private_detail' else None)
    assert not found.said_earlier(query)
    if case == 'older_controller':
        assert found.no_topic() == {'blocked': 'No public topic in this message. Ask briefly which topic they mean.'}
