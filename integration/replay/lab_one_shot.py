"""Run one approved exchange in the prepared Lab channel, from this checkout."""

import argparse
import asyncio
import json
import logging
import os
import re
import secrets
import tempfile
from pathlib import Path
from types import SimpleNamespace

import discord
from discord.gateway import DiscordWebSocket
from discord.http import Route

from fri.evals.dev import LEDGER_ENV
from fri.evals.lab_reply import bind_lab_reply
from fri.fri import Fri
from fri.fri_agent import Agent
from fri.fri_links import EMPTY as LINK_EMPTY
from fri.fri_times import ASK as TIME_ASK

from .lab import (
    GUILD_FILE,
    INTENTS_REFUSED,
    TOKEN_FILES,
    Lab,
    LabRefused,
    _refuse_without_context,
    discord_call,
    lab_only,
    read_setting,
)

CHANNEL_FILE = 'FRI_LAB_SELF_TEST_CHANNEL_ID_FILE'
KEY_FILE = 'FRI_ANTHROPIC_KEY_FILE'
PROMPT = 'fri, in one short sentence, what color is a ripe lemon?'
EARLY_LIMIT = 8
SNOWFLAKE = re.compile(r'[1-9][0-9]{16,19}')


def valid_id(value):
    return SNOWFLAKE.fullmatch(str(value)) is not None


def is_bot(data, identity):
    return str(data.get('id')) == identity and data.get('bot') is True


async def checked_identity(bot, guild, channel):
    user = await bot._rest('identity check', 'GET', '/users/@me')
    room = await bot._rest('prepared channel check', 'GET', f'/channels/{channel}')
    identity = str(user.get('id'))
    if not valid_id(identity) or not is_bot(user, identity):
        raise LabRefused('Lab identity check did not return a bot')
    if (str(room.get('id')) != channel or str(room.get('guild_id')) != guild or
            room.get('type') != discord.ChannelType.text.value):
        raise LabRefused('the prepared channel is not a Lab text channel')
    return identity


def only(data, *keys):
    return {key: data[key] for key in keys if key in data}


def user_fields(data):
    return only(data, 'id', 'username', 'discriminator', 'avatar', 'global_name', 'bot')


class LabGateway(DiscordWebSocket):
    async def identify(self):
        # Attach the socket before identify awaits so cleanup owns it on a failed identify too.
        self._connection._get_client().ws = self
        await super().identify()

    async def send_as_json(self, data):
        if data.get('op') not in (self.IDENTIFY, self.HEARTBEAT):
            raise LabRefused('Lab gateway write refused')
        if data['op'] == self.IDENTIFY:
            data['d']['compress'] = False  # Filter uncompressed frames before Discord.py sees their JSON.
        await super().send_as_json(data)

    async def received_message(self, msg, /):
        packet = json.loads(msg)
        if packet['op'] == self.DISPATCH:
            kept = self._connection._get_client().filter_dispatch(packet)
            # Keep the sequence and heartbeat tick even when the dispatch has no application data.
            packet = kept or {'op': self.DISPATCH, 's': packet.get('s'), 't': None}
        await super().received_message(json.dumps(packet))


class LabFri(Fri):
    def __init__(self, lab, channel, dev_id, puppet_id, env):
        super().__init__(env=env, jpcall=False)
        self.dev = lab.started['dev']
        self.lab_guild, self.channel = lab.lab_id, channel
        self.dev_id, self.puppet_id = dev_id, puppet_id
        self.env = env
        self._enable_debug_events = False
        self._connection._intents.dm_messages = False
        self.http.request = self.request
        self.posting = self.admitted = self.reply_attempted = self.replied = False
        self.message_id = self.model_text = self.message_task = None
        self.early = {}
        self.message_scheduled = asyncio.Event()
        self.saw_ready = self.saw_guild = False

    async def setup_hook(self):
        if str(self.user.id) != self.dev_id or not self.user.bot:
            raise LabRefused('dev login did not match the checked identity')
        await self._start_controller(self.env, retry_unreachable=False)
        self.agent = Agent(self, env=self.env)
        await self.agent.start(background=False)
        self.agent.state = await self.api('POST', '/agent/settings', {
            **self.agent.identity(self.owner_id), 'version': self.agent.state['version'],
            'changes': {'enabled': True, 'learning_enabled': False, 'proactive': False, 'support_dms': False},
        })

    async def connect_once(self):
        self.ws = await LabGateway.from_client(self, initial=True, compress=False)
        while True:
            await self.ws.poll_event()

    def filter_dispatch(self, packet):
        kind, data = packet.get('t'), packet.get('d') or {}
        if lab_only(packet, self.lab_guild) is None:
            return None
        if kind == 'READY' and not self.saw_ready:
            guilds = data.get('guilds', [])
            if (not is_bot(data['user'], self.dev_id) or len(guilds) != 1 or
                    str(guilds[0].get('id')) != self.lab_guild):
                raise LabRefused('dev gateway did not match the checked identity and Lab membership')
            self.saw_ready = True
            data = {**only(data, 'session_id', 'resume_gateway_url'),
                    'user': user_fields(data['user']), 'guilds': [only(guilds[0], 'id', 'unavailable')]}
        elif kind == 'GUILD_CREATE' and self.saw_ready and not self.saw_guild and not data.get('unavailable'):
            rooms = [room for room in data.get('channels', []) if str(room.get('id')) == self.channel]
            if len(rooms) != 1 or rooms[0].get('type') != discord.ChannelType.text.value:
                raise LabRefused('the prepared channel was absent from the Lab gateway')
            self.saw_guild = True
            data = {**only(data, 'id', 'unavailable'),
                    'channels': [only(rooms[0], 'id', 'type', 'name', 'position', 'nsfw', 'permission_overwrites')],
                    'roles': [only(role, 'id', 'name', 'permissions', 'position') for role in data.get('roles', [])],
                    'members': [{**only(member, 'roles', 'joined_at', 'flags'), 'user': user_fields(member['user'])}
                                for member in data.get('members', []) if is_bot(member['user'], self.dev_id)]}
        elif kind == 'MESSAGE_CREATE' and self.posting and not self.admitted:
            if str(data.get('guild_id')) != self.lab_guild or not self.is_prompt(data):
                return None
            mid = str(data['id'])
            data = self.prompt_data(data)
            if self.message_id is None:
                if mid not in self.early and len(self.early) == EARLY_LIMIT:
                    raise LabRefused('too many candidate Lab dispatches before the post receipt')
                self.early[mid] = data
                return None
            if mid != self.message_id:
                return None
            self.admitted = True
        else:
            return None
        return {**only(packet, 'op', 't', 's'), 'd': data}

    def is_prompt(self, data):
        return (valid_id(data.get('id')) and str(data.get('channel_id')) == self.channel and
                str(data.get('guild_id', self.lab_guild)) == self.lab_guild and
                is_bot(data.get('author') or {}, self.puppet_id) and data.get('content') == PROMPT and
                data.get('type') == 0 and not any(data.get(key) for key in (
                    'webhook_id', 'edited_timestamp', 'attachments', 'embeds', 'message_reference',
                    'message_snapshots', 'mentions', 'mention_roles', 'mention_everyone', 'sticker_items', 'components')))

    @staticmethod
    def prompt_data(data):
        return {**only(data, 'id', 'guild_id', 'channel_id', 'type', 'content', 'timestamp'),
                'author': user_fields(data['author']), 'mentions': [], 'mention_roles': [], 'components': []}

    async def exchange(self, puppet):
        await self.wait_until_ready()
        channel = self.get_channel(int(self.channel))
        if not self.saw_guild or not isinstance(channel, discord.TextChannel) or channel.guild.unavailable:
            raise LabRefused('the prepared Lab channel did not become ready')
        self.posting = True
        receipt = await puppet.send(self.channel, PROMPT)
        if not self.is_prompt(receipt):
            raise LabRefused('puppet post receipt did not match the prepared exchange')
        self.message_id = str(receipt['id'])
        data = self.early.pop(self.message_id, None)
        self.early.clear()
        if data is not None:
            self.admitted = True
            self._connection.parsers['MESSAGE_CREATE'](data)
        await self.message_scheduled.wait()
        await self.message_task
        if not self.replied:
            raise LabRefused('Fri did not deliver a checked model reply')

    def _schedule_event(self, coro, event_name, *args, **kwargs):
        task = super()._schedule_event(coro, event_name, *args, **kwargs)
        if event_name == 'on_message':
            self.message_task = task
            self.message_scheduled.set()
        return task

    async def on_message(self, message):
        if (not self.admitted or str(message.id) != self.message_id or message.guild is None or
                str(message.guild.id) != self.lab_guild or str(message.channel.id) != self.channel or
                str(message.author.id) != self.puppet_id or not message.author.bot or message.webhook_id or
                message.content != PROMPT):
            raise LabRefused('parsed message did not match the checked Lab receipt')
        self.agent.lab_message = message
        try:
            await super().on_message(message)
        finally:
            self.agent.lab_message = None

    async def on_error(self, event, *args, **kwargs):
        _refuse_without_context('Fri could not handle the checked Lab message')

    def deliver_usage(self):
        # The one-shot budget binding settles usage. No background flush is needed.
        pass

    async def chat_once(self, text, context):
        context['actions'] = {}
        result = await super().chat_once(text, context)
        if (result.provider == 'claude' and result.response_kind == 'reply' and not result.action and
                not result.draft and result.reply not in (LINK_EMPTY, TIME_ASK)):
            self.model_text = result.reply[:1950]
        return result

    def references_prompt(self, reference, *, outgoing=False):
        return (isinstance(reference, dict) and self.message_id is not None and
                str(reference.get('message_id')) == self.message_id and
                str(reference.get('channel_id')) == self.channel and
                str(reference.get('guild_id', None if outgoing else self.lab_guild)) == self.lab_guild and
                reference.get('type', 0) == 0 and reference.get('fail_if_not_exists', True) is True)

    async def request(self, route, **kwargs):
        """The discord.py client's entire REST boundary, including legacy Message.reply."""
        channel = f'/channels/{self.channel}'
        guild = f'/guilds/{self.lab_guild}'
        path = route.url.removeprefix(Route.BASE)
        if route.method == 'GET' and not kwargs:
            if path in ('/users/@me', '/oauth2/applications/@me'):
                return await self.dev._rest('login lookup', 'GET', path)
            if self.admitted and path in (channel, f'{guild}/roles', f'{guild}/members/{self.puppet_id}',
                                          f'{channel}/messages/{self.message_id}'):
                data = await self.dev._rest('scoped lookup', 'GET', path)
                if path == f'{channel}/messages/{self.message_id}':
                    if not self.is_prompt(data) or str(data['id']) != self.message_id:
                        raise LabRefused('refetched Lab message did not match the checked receipt')
                    return self.prompt_data(data)
                if path == channel and (str(data.get('id')) != self.channel or
                                        str(data.get('guild_id')) != self.lab_guild or data.get('type') != 0):
                    raise LabRefused('the prepared channel changed before the reply')
                return data
        if route.method == 'POST' and path == f'{channel}/messages' and kwargs.keys() == {'json'}:
            body = kwargs['json']
            if (self.posting and self.admitted and not self.reply_attempted and self.model_text and
                    body.get('content') == self.model_text and
                    self.references_prompt(body.get('message_reference'), outgoing=True) and
                    body.keys() <= {'content', 'message_reference', 'tts', 'nonce', 'enforce_nonce',
                                    'flags', 'allowed_mentions', 'components'} and not body.get('tts') and
                    body.get('flags', 0) in (0, discord.MessageFlags(suppress_embeds=True).value) and
                    body.get('components', []) == [] and
                    body.get('allowed_mentions') == {'parse': [], 'replied_user': False}):
                self.reply_attempted = True
                # HTTPClient.request retries ambiguous POST failures. Bot._write checks the channel and sends once.
                reply = await self.dev._write('reply', self.channel, 'POST', path, body, text=self.model_text)
                if (not valid_id(reply.get('id')) or str(reply['id']) == self.message_id or
                        str(reply.get('channel_id')) != self.channel or not is_bot(reply['author'], self.dev_id) or
                        str(reply.get('guild_id', self.lab_guild)) != self.lab_guild or reply.get('webhook_id') or
                        reply.get('type') != discord.MessageType.reply.value or reply.get('content') != self.model_text or
                        not self.references_prompt(reply.get('message_reference'))):
                    raise LabRefused('Discord did not confirm the checked Lab reply')
                self.replied = True
                return reply
        raise discord.Forbidden(SimpleNamespace(status=403, reason='Forbidden'), 'Lab REST route refused')


async def run(environ, *, max_usd=5, call=discord_call, seconds=120):
    """Return a settled model receipt only after the referenced Discord reply and shutdown."""
    old_level = logging.root.manager.disable
    logging.disable(logging.CRITICAL)  # An exception from Discord, the SDK or startup may contain private data.
    try:
        async with asyncio.timeout(seconds):
            names = (GUILD_FILE, CHANNEL_FILE, TOKEN_FILES['dev'], TOKEN_FILES['puppet2'], KEY_FILE, LEDGER_ENV)
            if any(not environ.get(name) for name in names):
                raise LabRefused('Lab requires explicit dev, puppet 2, guild, channel, key and ledger paths')
            channel = read_setting(environ, CHANNEL_FILE)
            if not valid_id(channel):
                raise LabRefused('the prepared Lab channel file does not hold a channel ID')
            lab = Lab({name: environ[name] for name in (GUILD_FILE, TOKEN_FILES['dev'], TOKEN_FILES['puppet2'])}, call=call)
            await lab.start('dev', 'puppet2')
            dev, puppet = (lab.started[role] for role in ('dev', 'puppet2'))
            dev_id = await checked_identity(dev, lab.lab_id, channel)
            puppet_id = await checked_identity(puppet, lab.lab_id, channel)
            if dev_id == puppet_id:
                raise LabRefused('dev Fri and puppet 2 must be distinct')
            lab._secrets.extend((channel, dev_id, puppet_id, environ[CHANNEL_FILE], environ[KEY_FILE], environ[LEDGER_ENV]))
        with tempfile.TemporaryDirectory(prefix='fri-lab-') as folder:
            root = Path(folder)
            env = {'GENE_DB': str(root / 'state' / 'lab.sqlite3'), 'FRI_DATA': str(root / 'data'),
                   'FRI_CHATGPT_AUTH': str(root / 'unused-auth'), 'FRI_CONTROLLER_LISTEN': '127.0.0.1:0',
                   'GENE_GUILD_ID': lab.lab_id, 'GENE_OWNER_ID': dev_id, 'GENE_WORKSHOP_CHANNEL_ID': channel,
                   'GENE_FRI_TOKEN': secrets.token_urlsafe(32), 'GENE_RUNTIME_TOKEN': secrets.token_urlsafe(32)}
            fri = LabFri(lab, channel, dev_id, puppet_id, env)
            gateway = exchange = None
            with bind_lab_reply(fri.chat, ledger=environ[LEDGER_ENV], key_file=environ[KEY_FILE],
                                max_usd=max_usd) as budget:
                try:
                    async with asyncio.timeout(seconds):
                        await fri.login(dev._token)
                        gateway = asyncio.create_task(fri.connect_once())
                        exchange = asyncio.create_task(fri.exchange(puppet))
                        done, _ = await asyncio.wait((gateway, exchange), return_when=asyncio.FIRST_COMPLETED)
                        if gateway in done:
                            gateway.result()
                            raise LabRefused('the Lab gateway closed')
                        exchange.result()
                finally:
                    fri.posting = False
                    tasks = [task for task in (gateway, exchange, fri.message_task, fri._connection._ready_task)
                             if task is not None]
                    for task in tasks:
                        task.cancel()
                    try:
                        async with asyncio.timeout(5):
                            await asyncio.gather(*tasks, return_exceptions=True)
                    finally:
                        async with asyncio.timeout(15):
                            await fri.close()
            if budget.receipt is None:
                raise LabRefused('the Lab model call did not settle durably')
            return budget.receipt
    except discord.ConnectionClosed as exc:
        if exc.code == INTENTS_REFUSED:
            _refuse_without_context('Discord refused the dev gateway intents')
    except TimeoutError:
        _refuse_without_context('the Lab exchange timed out')
    except LabRefused:
        raise
    except (Exception, SystemExit):
        pass
    finally:
        logging.disable(old_level)
    raise LabRefused('the Lab exchange could not complete')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--max-usd', type=float, required=True)
    args = parser.parse_args()
    try:
        receipt = asyncio.run(run(os.environ, max_usd=args.max_usd))
    except LabRefused as exc:
        parser.exit(1, f'{exc}\n')
    print(json.dumps({'provider': 'claude', 'model': receipt.model, 'cost_micros': receipt.cost_micros,
                      'reply_confirmed': True}))


if __name__ == '__main__':
    main()
