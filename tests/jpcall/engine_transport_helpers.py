import asyncio
import json
from types import SimpleNamespace

import aiohttp
from engine_config_helpers import environment

from fri.jpcall.config import CALL_LANGUAGES, JpcallConfig
from fri.jpcall.contract import CallBrief
from fri.jpcall.realtime import EVENTS, RealtimeClient
from fri.jpcall.usage import UsageMeter

OPENING_NOTICES = CALL_LANGUAGES['ja'].opener


ULAW = b'\xff' * 160  # 20 ms PCMU silence


class Audio:
    def __init__(self):
        self.frames = []
        self.cleared = []
        self.loop = None

    def push(self, speaker, pcm):
        self.loop = asyncio.get_running_loop()
        self.frames.append((speaker, pcm))

    def clear(self, speaker):
        self.cleared.append(speaker)

    def close(self):
        raise AssertionError('Session lifecycle owns close, not the media transport')


class Events:
    def __init__(self):
        self.items = []

    async def emit(self, event):
        self.items.append(event)


class RealtimePeer:
    def __init__(self):
        self.incoming = asyncio.Queue()
        self.sent = []
        self.closed = False
        self.feed({'type': EVENTS['session_created']})

    def feed(self, event):
        self.incoming.put_nowait(SimpleNamespace(type=aiohttp.WSMsgType.TEXT,
                                                 data=json.dumps(event)))

    async def send_json(self, event):
        self.sent.append(event)
        if event['type'] == EVENTS['input_clear']:
            self.feed({'type': EVENTS['input_cleared']})
        elif event['type'] == EVENTS['item_delete']:
            self.feed({'type': EVENTS['item_deleted'], 'item_id': event['item_id']})
        elif event['type'] == EVENTS['item_create']:
            self.feed({'type': 'conversation.item.added', 'item': {
                **event['item'], 'id': 'tool-output-' + event['item']['call_id']}})
        elif event['type'] == EVENTS['session_update']:
            self.feed({'type': EVENTS['session_updated']})
        if event['type'] == EVENTS['response_create']:
            response = {'id': 'command-' + event['response']['metadata']['jpcall_command'],
                        'metadata': event['response']['metadata'], 'output': [],
                        'usage': {'input_tokens': 0, 'output_tokens': 0}, 'status': 'completed'}
            self.feed({'type': EVENTS['response_created'], 'response': response})
            self.feed({'type': EVENTS['response_done'], 'response': response})
        if event['type'] == EVENTS['response_cancel']:
            self.feed({'type': EVENTS['response_done'], 'response': {
                'id': event['response_id'], 'status': 'cancelled', 'output': [], 'usage': None}})

    async def receive(self):
        return await self.incoming.get()

    async def close(self):
        self.closed = True


class RealtimeHTTP:
    def __init__(self, peer):
        self.peer = peer
        self.connects = []

    async def ws_connect(self, url, **kwargs):
        self.connects.append((url, kwargs))
        return self.peer

    async def close(self):
        raise AssertionError('An injected client must not be closed')


class Media:
    def __init__(self):
        self.sent = []
        self.closed = False

    async def send_audio(self, data):
        self.sent.append(('media', data))

    async def mark(self, name):
        self.sent.append(('mark', name))

    async def clear(self):
        self.sent.append(('clear',))

    async def close(self):
        self.closed = True


async def attach_and_open(client, media):
    await client.start(media)
    await client.open_conversation()
    client.set_permission(True)


def bridge(**kwargs):
    config = JpcallConfig.from_env(environment())
    audio, events, meter, peer = Audio(), Events(), UsageMeter(), RealtimePeer()
    brief = CallBrief('request1', 'Ask about lunch.', OPENING_NOTICES + 'こんにちは。', (), ())
    client = RealtimeClient(config, brief,
                            audio, events, meter, session=RealtimeHTTP(peer), **kwargs)
    return client, audio, events, meter, peer
