"""Synthetic contexts for pinning the exact prompt Fri sends (golden files in tests/golden/persona).

`CONTEXTS[name] = {"text", "context", "variants"}`. A variant is "chatgpt" (Chat.payload), "claude" (claude_request on
that payload), "claude_flat" (the same with flat=True) or "claude_haiku" (the Haiku model). Names, ids and text are
invented; each field has the shape the runtime builds (sources through ChatSource, receipts through fri_outcomes).
"""

import datetime as dt

from fri.fri_context import ChatSource
from fri.fri_outcomes import receipt

# A 1x1 PNG, so the image path has a real inline data URL.
IMAGE = ('data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAIAAACQd1PeAAAADElEQVR4nGP438AAAAQBAYDFKhhdAAAAAElFTkSuQmCC')
MODEL, EFFORT = 'gpt-6.1-sol', 'high'
CLAUDE_MODEL, CLAUDE_EFFORT = 'claude-opus-5-5', 'high'
BOTH = ('chatgpt', 'claude')
ALL = ('chatgpt', 'claude', 'claude_flat')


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


OFFERED = {
    'read_recent': {'channels': [{'channel_id': '555', 'name': 'general'}], 'default_channel_id': '555',
                    'limit': 20, 'max_age_days': 7, 'description': 'Read one small recent batch when asked.',
                    'windows': {'recent': 'the read described above', 'since_my_last_message': 'a catch-up',
                                'pins': 'the pinned posts'}},
    'gene_command': {'commands': {'play': 'Queue a song name or a YouTube URL.', 'pause': 'Pause playback.',
                                  'skip': 'Skip the current track.', 'queue': 'Read the queue.'}},
}
OWNER_OFFERED = {**OFFERED,
                 'web_search': {'description': 'Search a short exact public topic from the current message.'},
                 'image_search': {'description': 'Find one public image for a short exact topic.'},
                 'gene_diagnose': {'description': 'Check how Gene is doing.'},
                 'preview_voice': {'description': 'Preview new voice notes for the owner to apply.'}}
GENE_RECEIPT = receipt('gene_command', {'action': 'queue', 'output': 'Nothing is playing.'})
CARD = {'site': 'example.test', 'by': 'Kev', 'title': 'a small cat video', 'text': 'cat falls off a shelf'}
TARGET = chat_source('202', 'Kev', seconds=30)

SUMMARY = {'text': 'talked about synths and a half-built modular rack'}
HERE = source(60)  # The turn's own message, as inspected_images and image_provenance name it.

CONTEXTS = {
    'casual': {'text': 'yo fri what u up to', 'context': base(), 'variants': ALL + ('claude_haiku',)},
    'saved_turns': {'text': 'lol same', 'variants': BOTH, 'context': base(turns=[
        {'input': 'just finished work, absolutely cooked', 'reply': 'you gonna chill?', 'source': source(-600),
         'burst': [{'user_id': '101', 'name': 'Jo', 'text': 'ugh'}]},
        {'input': 'thumbs', 'response_kind': 'react', 'reaction': '👍', 'source': source(-300)},
        {'input': 'old turn without a source', 'reply': 'fair'}])},
    'member_summary': {'text': 'so about that synth thing', 'variants': BOTH,
                       'context': base(member_summary=SUMMARY)},
    'link_cards': {'text': 'what do you think of this', 'variants': BOTH,
                   'context': base(message_link_cards=[CARD])},
    'summary_and_cards': {'text': 'what do you think of this', 'variants': BOTH,
                          'context': base(member_summary=SUMMARY, message_link_cards=[CARD])},
    'reply_target_cards': {'text': 'is that real', 'variants': BOTH, 'context': base(
        reply_target=[{'source': TARGET.model_dump(), 'text': 'look at this', 'privacy_revision': 3}],
        target_cards={TARGET.id: [CARD]}, target_reactions={TARGET.id: [{'emoji': '😂', 'count': 2}]})},
    'own_media_unseen': {'text': 'rate my setup', 'variants': BOTH, 'context': base(
        own_media_not_inspected={'attachments': ['image'], 'reason': 'did not load'})},
    'own_media_beside': {'text': 'thoughts on these', 'variants': BOTH, 'context': base(
        images=[IMAGE], inspected_images=[{'images': [1], 'source': HERE}], image_sources=['https://cdn.example.test/a.png'],
        own_media_not_inspected={'attachments': ['linked video'], 'reason': 'video'})},
    'voice_notes': {'text': 'yo', 'variants': BOTH, 'context': base(voice_notes='keep it extra dry. no emoji.')},
    'voice_notes_empty': {'text': 'yo', 'variants': BOTH, 'context': base(voice_notes='')},
    'force_text_reply': {'text': 'ok go', 'variants': BOTH, 'context': base(
        force_text_reply=True, acknowledgments_enabled=False)},
    'acknowledgments': {'text': 'gotcha gotcha', 'variants': BOTH, 'context': base(
        force_text_reply=False, acknowledgments_enabled=True)},
    'personal_memory': {'text': 'what do you remember about me', 'variants': BOTH, 'context': base(
        personal_memory={'enabled': True, 'notes': [
            {'category': 'music', 'evidence': 'I like lo-fi while working', 'scope': 'server', 'provenance': []},
            {'category': 'projects', 'evidence': "I'm building a discord music panel", 'scope': 'here'}]})},
    'server_facts': {'text': 'what is this server for', 'variants': BOTH, 'context': base(
        facts=['gene plays music in the voice channel', 'game night is on fridays'])},
    'attached_image': {'text': 'what is this', 'variants': BOTH, 'context': base(
        images=[IMAGE], inspected_images=[{'images': [1], 'source': HERE}], image_provenance=HERE)},
    'offered_actions': {'text': 'catch me up on general', 'variants': ALL, 'context': base(actions=OFFERED)},
    'dm_conversation': {'text': 'remind me what i asked for', 'variants': BOTH, 'context': base(
        source=source(60, channel='777', guild=None), loops={'reminders': [
            {'id': 'r1', 'text': 'call Bo', 'due': 1792900000}], 'saved_work': [], 'game_nights': []})},
    'owner_requester': {'text': 'show me what you can do', 'variants': ALL, 'context': base(
        requester_is_owner=True, actions=OWNER_OFFERED, speaker={'user_id': '101', 'display_name': 'Jo',
                                                                  'is_owner': True})},
    # A tool follow-up as fri_runner sends it: gene_command is terminal, so no actions are offered again.
    'action_result': {'text': 'did it work', 'variants': BOTH, 'context': base(
        actions={}, action_result=GENE_RECEIPT, action_results=[GENE_RECEIPT],
        recent=[{'user_id': '202', 'name': 'Ash', 'text': 'play something', 'at': 1792900000}])},
}
