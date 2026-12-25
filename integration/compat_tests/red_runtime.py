import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import discord
from discord.ext import commands as discord_commands
from gene.runtime_controls import ControlRunner
from redbot.cogs.audio.audio_dataclasses import Query
from redbot.core import commands
from redbot.core.bot import Red

from compat_tests.shared_helpers import control_body

EMPTY_LOCAL_FOLDER = tempfile.TemporaryDirectory()  # Red's local-tracks folder, holding no tracks.


class OfflineRed(discord_commands.Bot):
    """Use installed Red's additive hook dispatcher, not discord.py's single hook."""
    _before_invoke = Red._before_invoke
    _red_before_invoke_method = Red._red_before_invoke_method
    before_invoke = Red.before_invoke
    remove_before_invoke_hook = Red.remove_before_invoke_hook

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self._red_before_invoke_objs = set()
        self.wait_until_red_ready = AsyncMock()


async def runtime():
    """Real Red commands/checks/parser with an offline Discord transport and fictional members."""
    bot = OfflineRed(command_prefix='!', intents=discord.Intents.none(), help_command=None, owner_ids={10})
    bot._connection.user = discord.ClientUser(state=bot._connection,
        data={'id': '99', 'username': 'Gene', 'discriminator': '0', 'avatar': None})
    bot.dispatch = Mock()
    bot.verify_permissions_hooks = AsyncMock(return_value=None)
    bot.cog_disabled_in_guild = AsyncMock(return_value=False)
    member = SimpleNamespace(id=20, name='user', display_name='current nick', discriminator='0',
                             bot=False, voice=None, roles=[], is_timed_out=lambda: False)
    guild = SimpleNamespace(id=123, unavailable=False, owner_id=10, me=bot.user,
        fetch_member=AsyncMock(return_value=member), get_member=lambda _: member)
    channel = SimpleNamespace(id=1, guild=guild, category=None, type=discord.ChannelType.text,
        permissions_for=lambda _: discord.Permissions.all(), send=AsyncMock(), history=Mock(return_value=AsyncMock()))
    bot.get_guild = lambda _: guild
    bot.get_channel = lambda _: channel
    calls = []

    class Audio(commands.Cog):
        @commands.command(name='play')
        @commands.guild_only()
        @commands.check(lambda ctx: ctx.author.voice is not None)
        @commands.cooldown(1, 60, commands.BucketType.user)
        async def play(self, ctx, *, query: str):
            self.received.append(query)
            query = Query.process_input(query, self.local_folder_current_path)  # Red's play does this first.
            query = query.to_string_user()
            calls.append((ctx.author, query, ctx.message.id))
            embed = discord.Embed(title='Track Enqueued', description=query)
            embed.set_footer(text='04:10 until track playback: #2 in queue')
            await ctx.send(embed=embed)

        @commands.command(name='pause')
        async def pause(self, ctx):
            calls.append('toggle')
            await ctx.send('Paused')

        @commands.command(name='queue')
        async def queue(self, ctx):
            raise AssertionError('Interactive reaction menu must not be opened')

    audio = Audio()
    audio.received = []
    audio.local_folder_current_path = Path(EMPTY_LOCAL_FOLDER.name)
    audio.requires.ready_event.set()
    for cmd in audio.get_commands():
        cmd.requires.ready_event.set()
    await bot.add_cog(audio)
    cog = SimpleNamespace(guild_id=123, api=AsyncMock())
    claim = {**control_body(), 'id': 'request', 'lease': 'a'*32}
    message = discord.Message(state=bot._connection, channel=channel, data={
        'id': claim['source']['id'], 'type': 0, 'content': claim['request_text'],
        'author': {'id': '20', 'username': 'user', 'discriminator': '0', 'avatar': None},
        'attachments': [], 'embeds': [], 'mentions': [], 'mention_roles': [], 'pinned': False,
        'mention_everyone': False, 'tts': False, 'edited_timestamp': None})
    # An old cached member must not supply the execution identity/roles.
    message.author = SimpleNamespace(id=20, bot=False, name='old nick')
    channel.fetch_message = AsyncMock(return_value=message)
    return bot, ControlRunner(bot), cog, claim, member, channel, calls, message
