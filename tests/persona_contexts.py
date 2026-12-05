"""Synthetic contexts for pinning the exact prompt Fri sends (golden files in tests/golden/persona).

Plain data: `CONTEXTS[name] = {"text", "context", "variants"}`. A variant is "chatgpt" (Chat.payload),
"claude" (claude_request on that payload) or "claude_flat" (the same with flat=True). Names, ids and text are invented.
"""

# A 1x1 PNG, so the image path has a real inline data URL.
IMAGE = ('data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAIAAACQd1PeAAAADElEQVR4nGP438AAAAQBAYDFKhhdAAAAAElFTkSuQmCC')
MODEL, EFFORT = 'gpt-6.1-sol', 'high'
CLAUDE_MODEL, CLAUDE_EFFORT = 'claude-opus-5-5', 'high'
BOTH = ('chatgpt', 'claude')
ALL = ('chatgpt', 'claude', 'claude_flat')


def source(user='101', channel='555', guild='444', message='100000000000000001'):
    return {'kind': 'discord_message', 'user_id': user, 'display_name': 'Jo', 'id': message,
            'channel_id': channel, 'guild_id': guild, 'at': '2026-10-19T14:02:00+00:00',
            'url': f'https://discord.com/channels/{guild or "@me"}/{channel}/{message}'}


def base(**extra):
    return {'model': MODEL, 'effort': EFFORT, 'facts': [], 'turns': [], 'recent': [], 'actions': {},
            'requests_enabled': True, 'personal_memory': {'enabled': False, 'notes': []},
            'display_name': 'Jo', 'speaker': {'user_id': '101', 'display_name': 'Jo'}, 'source': source(), **extra}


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
CARD = {'site': 'example.test', 'by': 'Kev', 'title': 'a small cat video', 'text': 'cat falls off a shelf', 'still': None}

CONTEXTS = {
    'casual': {'text': 'yo fri what u up to', 'context': base(), 'variants': ALL},
    'saved_turns': {'text': 'lol same', 'variants': BOTH, 'context': base(turns=[
        {'input': 'just finished work, absolutely cooked', 'reply': 'you gonna chill?', 'source': source(),
         'burst': [{'user_id': '101', 'name': 'Jo', 'text': 'ugh'}]},
        {'input': 'thumbs', 'response_kind': 'reaction', 'reaction': '👍', 'source': source(message='100000000000000002')},
        {'input': 'old turn without a source', 'reply': 'fair'}])},
    'member_summary': {'text': 'so about that synth thing', 'variants': BOTH,
                       'context': base(member_summary={'text': 'talked about synths and a half-built modular rack'})},
    'link_cards': {'text': 'what do you think of this', 'variants': BOTH,
                   'context': base(message_link_cards=[CARD])},
    'reply_target_cards': {'text': 'is that real', 'variants': BOTH, 'context': base(
        reply_target=[{'source': {'kind': 'discord_message', 'id': '100000000000000009'}, 'text': 'look at this',
                       'name': 'Kev'}], target_cards={'100000000000000009': [CARD]},
        target_reactions={'100000000000000009': {'😂': 2}})},
    'own_media_unseen': {'text': 'rate my setup', 'variants': BOTH, 'context': base(
        own_media_not_inspected=[{'kind': 'image', 'reason': 'did not load'}])},
    'own_media_beside': {'text': 'thoughts on these', 'variants': BOTH, 'context': base(
        images=[IMAGE], inspected_images=[{'id': 1, 'by': 'Jo'}], image_sources=['attachment'],
        own_media_not_inspected=[{'kind': 'video', 'reason': 'a linked video you can\'t watch'}])},
    'voice_notes': {'text': 'yo', 'variants': BOTH, 'context': base(voice_notes='keep it extra dry. no emoji.')},
    'voice_notes_empty': {'text': 'yo', 'variants': BOTH, 'context': base(voice_notes='')},
    'force_text_reply': {'text': 'ok go', 'variants': BOTH, 'context': base(
        force_text_reply=True, acknowledgments_enabled=True)},
    'personal_memory': {'text': 'what do you remember about me', 'variants': BOTH, 'context': base(
        personal_memory={'enabled': True, 'notes': [
            {'id': 'n1', 'category': 'preferences', 'text': 'likes lo-fi while working', 'provenance': 'saved'},
            {'id': 'n2', 'category': 'projects', 'text': 'building a discord music panel'}]})},
    'server_facts': {'text': 'what is this server for', 'variants': BOTH, 'context': base(
        facts=[{'text': 'gene plays music in the voice channel'}, {'text': 'game night is on fridays'}])},
    'attached_image': {'text': 'what is this', 'variants': BOTH, 'context': base(
        images=[IMAGE], inspected_images=[{'id': 1, 'by': 'Jo', 'still': 'attachment'}],
        image_provenance={'kind': 'attachment', 'author': 'Jo'})},
    'offered_actions': {'text': 'catch me up on general', 'variants': ALL, 'context': base(actions=OFFERED)},
    'dm_conversation': {'text': 'remind me what i asked for', 'variants': BOTH, 'context': base(
        source=source(channel='777', guild=None), loops={'reminders': [
            {'id': 'r1', 'text': 'call Bo', 'due': 1792900000}], 'saved_work': [], 'game_nights': []})},
    'owner_requester': {'text': 'show me what you can do', 'variants': ALL, 'context': base(
        requester_is_owner=True, actions=OWNER_OFFERED, speaker={'user_id': '101', 'display_name': 'Jo',
                                                                  'is_owner': True})},
    'action_result': {'text': 'did it work', 'variants': BOTH, 'context': base(
        actions=OFFERED, action_result={'kind': 'gene_command', 'action': 'now_playing',
                                        'output': 'Nothing is playing.'},
        recent=[{'user_id': '202', 'name': 'Ash', 'text': 'play something', 'at': 1792900000}])},
}
