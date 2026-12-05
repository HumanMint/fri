"""Synthetic contexts for pinning the exact prompt Fri sends (golden files in tests/golden/persona).

`CONTEXTS[name] = {"text", "context", "variants"}`. A variant is "chatgpt" (Chat.payload), "claude" (claude_request on
that payload), "claude_flat" (the same with flat=True) or "claude_haiku" (the Haiku model). Names, ids and text are
invented; each field has the shape the runtime builds (sources through ChatSource; media through fri_images'
attach, own_links and look on real discord.py messages; a tool follow-up through fri_runner).
"""

import asyncio
import datetime as dt
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import discord
from discord.state import ConnectionState

from fri import fri_images
from fri.agent.tools.records import rendered
from fri.fri_chat import ChatResult
from fri.fri_context import ChatSource
from fri.fri_runner import run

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
CARD = {'site': 'example.test', 'by': 'Kev', 'title': 'a small cat video', 'text': 'cat falls off a shelf'}
TARGET = chat_source('202', 'Kev', seconds=30)

# Media goes through the runtime's own attach, own_links and look on real discord.py messages; only the image
# download and the Discord REST fetch are stubbed.
_STATE = ConnectionState(dispatch=lambda *a, **k: None, handlers={}, hooks={}, http=MagicMock(),
                         intents=discord.Intents(guilds=True, guild_messages=True, message_content=True))
_GUILD = discord.Guild(state=_STATE, data={'id': '444', 'name': 'g', 'roles': [], 'channels': [], 'members': []})
_CHANNEL = discord.TextChannel(state=_STATE, guild=_GUILD, data={'id': '555', 'type': 0, 'name': 'general',
                                                                 'position': 0, 'permission_overwrites': []})
_SERVED = {}  # Message ID -> the message, as the stubbed fetch_message returns it.


def post(user, name, seconds, content='', *, files=(), embeds=()):
    """A member's guild post as discord.py builds it: its uploads (url, mime) and Discord's embeds."""
    mid = message_id(seconds)
    found = discord.Message(state=_STATE, channel=_CHANNEL, data={
        'id': mid, 'channel_id': '555', 'guild_id': '444', 'type': 0, 'content': content, 'tts': False,
        'author': {'id': user, 'username': name.lower(), 'global_name': name, 'discriminator': '0', 'avatar': None},
        'timestamp': '2026-10-19T14:03:00+00:00', 'edited_timestamp': None, 'mention_everyone': False,
        'mentions': [], 'mention_roles': [], 'pinned': False, 'embeds': list(embeds),
        'attachments': [{'id': str(n), 'filename': f'p{n}.png', 'size': 90, 'url': url, 'proxy_url': url,
                         'content_type': 'image/png', 'width': 1, 'height': 1} for n, url in enumerate(files, 1)]})
    _SERVED[mid] = found
    return found


async def _fetch_message(self, mid):
    return _SERVED[str(mid)]


class Invitation(SimpleNamespace):
    """The narrowest stand-in for a ping's invitation: what attach and look ask of it."""

    async def require_current(self):
        pass

    def inspected(self, post, urls):
        pass

    def __bool__(self):
        return True


def through_runtime(steps):
    """Run `steps(context)` (async calls of attach, own_links and look) on a fresh context; the live Discord
    objects the turn keeps (the post, its reads, the invitation) are dropped, as the payload never reads them."""
    context = base()

    async def load(url, channel, **kwargs):  # Image download stubbed: the one network call.
        return IMAGE

    async def go():
        with (patch.object(discord.TextChannel, 'fetch_message', _fetch_message),
              patch.object(fri_images, 'load_image', load)):
            await steps(context)
    asyncio.run(go())
    for key in ('image_event', 'image_reads', 'image_invitation'):
        context.pop(key, None)
    return context


CDN = 'https://cdn.discordapp.com/attachments/555/'
VIDEO_CARD = {'type': 'video', 'url': 'https://clips.example.test/cat', 'title': CARD['title'],
              'description': CARD['text'], 'provider': {'name': CARD['site']}, 'author': {'name': CARD['by']},
              'video': {'url': 'https://clips.example.test/cat.mp4'},
              'thumbnail': {'url': 'https://img.example.test/cat.png', 'width': 64, 'height': 48,
                            'proxy_url': 'https://images-ext-1.discordapp.net/external/k/https/img.example.test/cat.png'}}
PREVIEW_CARD = {'type': 'link', 'url': 'https://pics.example.test/ash', 'title': 'ash on a bench',
                'image': {'url': 'https://img.example.test/ash.png', 'width': 80, 'height': 60,
                          'proxy_url': 'https://images-ext-1.discordapp.net/external/q/https/img.example.test/ash.png'}}


async def ordinary_upload(context):
    own = post('101', 'Jo', 60, 'what is this', files=[CDN+'1/a.png'])
    await fri_images.attach(context, own, own.content)


async def upload_beside_video(context):
    own = post('101', 'Jo', 60, 'thoughts on these https://clips.example.test/cat', files=[CDN+'1/a.png'],
               embeds=[VIDEO_CARD])
    await fri_images.attach(context, own, own.content)
    await fri_images.own_links(context, own)


async def invited_image(context):
    """Jo pings under Kev's photo (the invitation's image) and a nearby post of Ash's gets looked at too."""
    kev, ash = post('202', 'Kev', 30, files=[CDN+'2/k.png']), post('303', 'Ash', 45, files=[CDN+'3/s.png'])
    ping = post('101', 'Jo', 60, 'who took this')
    invitation = Invitation(image=kev, event=ping)
    await fri_images.attach(context, ping, ping.content, source=kev, invitation=invitation)
    await fri_images.look(context, [ash], invitation=invitation)


async def link_preview_only(context):
    """Ash's post is a link whose card has a picture and nothing else: look() inspects it as a 'link preview'."""
    await fri_images.look(context, [post('303', 'Ash', 45, 'https://pics.example.test/ash', embeds=[PREVIEW_CARD])])


def tool_follow_up():
    """The context a completed gene_command hands the model again, as fri_runner builds it from the tool's own
    result (Actions.control puts kind first and keeps the controller's done: true)."""
    heard, context = [], base(actions=OFFERED, force_text_reply=False, acknowledgments_enabled=True,
                              recent=[{'user_id': '202', 'name': 'Ash', 'text': 'play something', 'at': 1792900000}])

    class Fri:  # The model call is the only thing stubbed: it records what the runner sends it.
        async def chat_once(self, text, sent):
            heard.append(rendered(sent))  # Fri.chat_once renders the transcript into the request's keys.
            return ChatResult(reply='nothing is playing', status='completed')

    class Actions:  # Stands in for Actions.execute, which needs a live Discord and controller.
        event = None

        def command_requested(self, action):
            return True

        async def execute(self, action):
            return {'kind': 'gene_command', 'action': action['action'], 'done': True, 'output': 'Nothing is playing.'}

    asyncio.run(run(Fri(), Actions(), 'did it work', context,
                    ChatResult(action={'kind': 'gene_command', 'action': 'queue', 'argument': ''})))
    return heard[0]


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
    'own_media_beside': {'text': 'thoughts on these', 'variants': BOTH,
                         'context': through_runtime(upload_beside_video)},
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
    'attached_image': {'text': 'what is this', 'variants': BOTH, 'context': through_runtime(ordinary_upload)},
    'invited_image': {'text': 'who took this', 'variants': BOTH, 'context': through_runtime(invited_image)},
    'link_preview_only': {'text': 'what is on that card', 'variants': BOTH,
                          'context': through_runtime(link_preview_only)},
    'offered_actions': {'text': 'catch me up on general', 'variants': ALL, 'context': base(actions=OFFERED)},
    'dm_conversation': {'text': 'remind me what i asked for', 'variants': BOTH, 'context': base(
        source=source(60, channel='777', guild=None), loops={'reminders': [
            {'id': 'r1', 'text': 'call Bo', 'due': 1792900000}], 'saved_work': [], 'game_nights': []})},
    'owner_requester': {'text': 'show me what you can do', 'variants': ALL, 'context': base(
        requester_is_owner=True, actions=OWNER_OFFERED, speaker={'user_id': '101', 'display_name': 'Jo',
                                                                  'is_owner': True})},
    'action_result': {'text': 'did it work', 'variants': BOTH, 'context': tool_follow_up()},
}
