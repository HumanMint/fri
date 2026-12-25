"""Synthetic contexts for pinning the exact prompt Fri sends (golden files in tests/golden/persona).

`CONTEXTS[name] = {"text", "context", "variants"}`. A variant is "chatgpt" (Chat.payload), "claude" (claude_request on
that payload) or "claude_haiku" (the Haiku model). Names, ids and text are
invented; each field has the shape the runtime builds (sources through ChatSource).
"""

import datetime as dt

from fri.fri_context import ChatSource

# A 1x1 PNG, so the image path has a real inline data URL.
IMAGE = ('data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAIAAACQd1PeAAAADElEQVR4nGP438AAAAQBAYDFKhhdAAAAAElFTkSuQmCC')
MODEL, EFFORT = 'gpt-6.1-sol', 'high'
CLAUDE_MODEL, CLAUDE_EFFORT = 'claude-opus-5-6', 'high'
BOTH = ('chatgpt', 'claude')


def message_id(seconds=0):
    """A fake snowflake whose own time is 2026-10-19 14:02:00 UTC plus `seconds`, as ChatSource reads it."""
    start = dt.datetime(2026, 10, 19, 14, 2, tzinfo=dt.timezone.utc).timestamp()
    return str((int((start+seconds)*1000) - 1420070400000) << 22)


def chat_source(user='101', name='Jo', channel='555', guild='444', seconds=0):
    return ChatSource(kind='discord_message', id=message_id(seconds), user_id=user, display_name=name,
                      channel_id=channel, guild_id=guild)


def source(seconds=0, **kwargs):
    """What a live turn's source and a saved turn's source look like: the evidence, with its time and link."""
    return chat_source(seconds=seconds, **kwargs).evidence()


def base(**extra):
    return {'model': MODEL, 'effort': EFFORT, 'facts': [], 'turns': [], 'recent': [], 'actions': {},
            'requests_enabled': True, 'personal_memory': {'enabled': False, 'notes': []},
            'display_name': 'Jo', 'speaker': {'user_id': '101', 'display_name': 'Jo'}, 'source': source(60), **extra}


CARD = {'site': 'example.test', 'by': 'Kev', 'title': 'a small cat video', 'text': 'cat falls off a shelf'}
SUMMARY = {'text': 'talked about synths and a half-built modular rack'}

CONTEXTS = {
    'saved_turns': {'text': 'lol same', 'variants': (), 'context': base(turns=[
        {'input': 'just finished work, absolutely cooked', 'reply': 'you gonna chill?', 'source': source(-600),
         'burst': [{'user_id': '101', 'name': 'Jo', 'text': 'ugh'}]},
        {'input': 'thumbs', 'response_kind': 'react', 'reaction': '👍', 'source': source(-300)},
        {'input': 'old turn without a source', 'reply': 'fair'}])},
    'link_cards': {'text': 'what do you think of this', 'variants': (),
                   'context': base(message_link_cards=[CARD])},
    'voice_notes': {'text': 'yo', 'variants': (), 'context': base(
        voice_notes='keep it extra dry. no emoji.', member_summary=SUMMARY, message_link_cards=[CARD])},
    'personal_memory': {'text': 'what do you remember about me', 'variants': BOTH, 'context': base(
        personal_memory={'enabled': True, 'notes': [
            {'category': 'music', 'evidence': 'I like lo-fi while working', 'scope': 'server', 'provenance': []},
            {'category': 'projects', 'evidence': "I'm building a discord music panel", 'scope': 'here'}]})},
    'attached_image': {'text': 'what is this', 'variants': (), 'context': base(images=[IMAGE])},
}
