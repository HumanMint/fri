from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord

from fri.jpcall.contract import (
    CallBrief,
    Limits,
)
from fri.jpcall.discord_command import DiscordCalls


async def deliver(call, event):
    await call.emit(event)
    await call.flush_events()


class Message:
    def __init__(self, content=None, **kwargs):
        self.id = id(self)
        self.content, self.kwargs = content, kwargs
        self.edits = []

    async def edit(self, **kwargs):
        self.edits.append(kwargs)
        self.kwargs.update(kwargs)
        self.content = kwargs.get('content', self.content)
        return self


class Response:
    def __init__(self):
        self.done = False
        self.texts = []
        self.modal = None
        self.deferrals = []

    def is_done(self):
        return self.done

    async def defer(self, **kwargs):
        self.done = True
        self.deferrals.append(kwargs)

    async def send_message(self, text, **kwargs):
        self.done = True
        self.texts.append(text)

    async def edit_message(self, **kwargs):
        self.done = True

    async def send_modal(self, modal):
        self.done, self.modal = True, modal


class Interaction:
    def __init__(self, channel, guild, user_id=10):
        self.guild_id, self.guild = guild.id, guild
        self.channel = channel
        self.user = SimpleNamespace(id=user_id, bot=False,
                                    voice=SimpleNamespace(channel=channel))
        self.response = Response()
        self.followups = []
        self.original = Message()
        self.followup = SimpleNamespace(send=self.followup_send)

    async def edit_original_response(self, **kwargs):
        return await self.original.edit(**kwargs)

    async def followup_send(self, content=None, **kwargs):
        message = Message(content, **kwargs)
        self.followups.append(message)
        return message

    def texts(self):
        return self.response.texts + [m.content or '' for m in self.followups]


class Setup:
    def __init__(self):
        self.guild = SimpleNamespace(id=1, voice_client=None)
        self.channel = MagicMock(spec=discord.VoiceChannel)
        self.channel.id = 2
        self.http = SimpleNamespace(edit_message=AsyncMock(side_effect=self.edit_cost))
        self.channel._state = SimpleNamespace(http=self.http)
        self.messages = []
        self.voice = SimpleNamespace(play=MagicMock(), stop=MagicMock(), disconnect=AsyncMock(),
                                     track_speaking=MagicMock(), is_connected=lambda: True,
                                     _connection=SimpleNamespace(dave_protocol_version=0,
                                                                 dave_session=None))

        async def connect(**kwargs):
            self.guild.voice_client = self.voice
            return self.voice

        async def send(content, **kwargs):
            message = Message(content, **kwargs)
            self.messages.append(message)
            return message

        self.channel.connect = AsyncMock(side_effect=connect)
        self.channel.send = AsyncMock(side_effect=send)
        self.session = SimpleNamespace(answer=AsyncMock(return_value=True), hang_up=AsyncMock(),
                                       publication_allowed=True, consent_generation=1)
        self.engine = SimpleNamespace(plan=AsyncMock(side_effect=lambda request: CallBrief(
            request.request_id, 'book dinner.', 'AIです。', request.share, request.never)),
            start=AsyncMock(return_value=self.session))
        self.calls = DiscordCalls(None, self.engine, [1], Limits(allowed_user_ids=frozenset({10})))

    async def edit_cost(self, channel_id, message_id, *, params):
        message = next(message for message in self.messages if message.id == message_id)
        await message.edit(embed=discord.Embed.from_dict(params.payload['embeds'][0]))

    def interaction(self, user=10):
        return Interaction(self.channel, self.guild, user)

    async def plan(self):
        interaction = self.interaction()
        await self.calls.invoke(interaction, '+81300000000', 'dinner', 'party of two', 'no fees')
        return self.calls.active[1], interaction

    async def start(self):
        call, interaction = await self.plan()
        await call.brief_view.dial.callback(self.interaction())
        await call.flush_events()
        return call
