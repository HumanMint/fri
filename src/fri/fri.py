"""Fri's separate Discord identity; trusted UI, bounded chat, one controller authority."""

import asyncio
import datetime as dt
import json
import logging
import os
import re
import signal
import time
import uuid
from pathlib import Path

import aiohttp
import discord
import httpx
from discord import app_commands
from discord.ext import tasks

from . import feedback as commands
from .fri_actions import Actions
from .fri_chat import Chat, ChatResult, submittable
from .fri_context import discord_source
from .fri_errors import (
    UNREACHABLE,
    AuthorErased,
    ControllerRejected,
    ControllerUnavailable,
    GateClosed,
)
from .fri_images import CHANGED as IMAGES_CHANGED
from .fri_images import unchanged as images_unchanged
from .fri_links import link_posts
from .fri_member_summary import usable as summaries_usable
from .fri_memory import (
    before_erasure,
    before_removal,
    describe_memory,
    describe_profile,
    drop_unheard,
    memory_intent,
    note_place,
    place_notes,
    profiled,
    rank_memory,
    server_wide,
)
from .fri_memory_tools import schedule_reflect
from .fri_notices import Busy, ReplyInProgress, WaitingNotices
from .fri_outcomes import fallback
from .fri_panel import DraftView, HomeView, authorized, card, reply, sessions
from .fri_protocol import PROTOCOL, contract
from .fri_provider import SPOOL, metadata_stored, save_receipt
from .fri_reports import ReportButton
from .fri_responses import quick_closure
from .fri_reviews import ReviewButton, notify_owner
from .fri_turn_withdrawal import exchange, held, unreadable
from .fri_usage import (
    claude_month_to_date,
    describe_usage,
    usage_query,
    usage_requested,
    window_applied,
)
from .panels import defer_panel
from .privacy import clean
from .subscription import Subscription, private_json

LOG = logging.getLogger('fri')
NO_MENTIONS = discord.AllowedMentions.none()
SIGN_IN_NOTICE = ('heads up: my chatgpt sign-in stopped working, so every reply fails until you reconnect me. '
                       'steps are in fri’s docs/operations.md under “New installations”.')
# The latch holds only these two reasons (see Chat.claude_off).
CLAUDE_NOTICES = {
    'auth': ('heads up: claude’s api refused me (auth), so replies skip it for 15 minutes at a time and stay on '
                  'the chatgpt plan. check the api key and the console’s spending limit.'),
    'billing': ('heads up: claude’s api refused me (billing), so replies skip it for 15 minutes at a time and stay '
                     'on the chatgpt plan. check the api key and the console’s spending limit.')}
FIRST_MEMORY_ALONE = ('-# i kept a small note from this, something you like or are working on. ask “what do you '
                           'remember about me?” or say “forget me” any time.')
FIRST_MEMORY = '\n\n'+FIRST_MEMORY_ALONE
FIRST_PROFILE_ALONE = ('-# i kept a small note from this, and it follows you around the server. what you’re working '
                            'on stays where you said it. ask “what do you remember about me?” or say “forget me” any time.')
FIRST_PROFILE = '\n\n'+FIRST_PROFILE_ALONE
FIRST_HERE_ALONE = ('-# i kept a small note from this, something you like or are working on, just for this chat. '
                         'ask “what do you remember about me?” or say “forget me” any time.')
FIRST_HERE = '\n\n'+FIRST_HERE_ALONE
MAX_PROVENANCE = 200
MAX_DRAWN = 1000  # As many messages as the controller keeps for a turn (gene #141).
ERROR_BODY = 5  # Seconds for a refusal's small body, well inside the watch's 10 s read.
CONTRACT_RETRY = 10  # Seconds between contract reads while the controller is down at startup.
HEARD_SECONDS = 1800  # Longer than any message waits for its reply; ambient attention looks back 15 minutes.
UNATTRIBUTED = ('Earlier reply-context check. Fetch current Discord evidence for follow-up details; '
                'no quoted findings are retained here.')
UNAVAILABLE = '[an earlier fri reply whose sources are no longer available]'
LINKED = ('Earlier answer about a post linked from another channel. Open the link again for details; '
          'nothing from it is retained here.')
SUMMARIZED = 'Earlier answer drawing on what they talked about in other channels. Nothing from it is retained here.'
SUMMARIZED_QUESTION = 'an earlier question drawing on other channels; nothing from it is kept here. ask what they meant.'
LEGACY = '[an earlier fri reply from before fri tracked its sources]'
CHANGED = 'someone in that context changed their privacy settings while i was replying. ask again for a fresh answer.'
CONVERSATION_CHANGED = 'the conversation changed while i was typing. ask again and i’ll catch up.'
READ_CHANGED = 'that chat changed while i was reading it. ask again.'
CHANNELS_MOVED = 'something i was reading changed while i was on it. ask again.'  # See chat_once (fri #372).
REREADS = 2  # How often a request's saved context is read again past a channel's withdrawal (see chat_once).
# What a request reads again then: what ChannelWithdrawals.drop takes that the controller's chat context holds.
REREAD = ('turns', 'pending', 'elsewhere', 'personal_memory', 'note_sources', 'profile_origins', 'member_summary', 'server_lore', 'self_model', 'lore_pool')
WITHDRAWN_FIXED = ('the message i was answering got edited or deleted while i was on it. ask again if you still want it.')
WITHDRAWN = WITHDRAWN_FIXED
# A /fri panel turn that stopped, as a DM's goes quiet: the panel says so rather than keep thinking (fri #288).
PANEL_SKIPPED_FIXED = ('skipped that one, something changed while i was on it. ask again if you still want it.')
PANEL_SKIPPED = PANEL_SKIPPED_FIXED
CLOSED ='a channel i was pulling from just went private while i was replying, so that stays unsaid. ask again.'
# Reads of other channels, archives, learning reports or diagnostics stay neutral breadcrumbs.
PRIVATE_READS = frozenset({'read_recent', 'history_search', 'learning_overview', 'run_learning', 'gene_diagnose', 'search_memory'})


def linked_elsewhere(context, source):
    """The answer drew on a post linked from another channel. Its saved text couldn't carry that
    channel's access, so it stays a neutral breadcrumb, like a read of another channel."""
    return any(row.get('linked') and row['source'].get('channel_id') != source.channel_id
               for row in context.get('reply_target', []))


def summarized_elsewhere(context):
    """The public answer had Fri's summary of the member from another channel in view. Its saved text and
    its copy in the live view couldn't carry that channel's access, so it stays a neutral breadcrumb, like a
    read of another channel. In the member's private chat, as for their notes, only they ever see it."""
    fence = context.get('fence') or {}
    here = (fence.get('turn') or {}).get('conversation_id', '')
    return here.startswith('public:') and any(origin != here for origin in fence.get('summarized', ()))


def draws_on_summary(turn):
    """A staged turn drew on a member's summary: the speaker's own, or another's through Fri's earlier replies it
    carried (fri #193). Its echo is then rechecked before each reuse (see Agent.retired)."""
    return 'summary_generation' in turn or bool(turn.get('summary_dependencies'))


def audience(context):
    """Where the turn's words may follow the member (see Fri.talk): no further than their channel, once a check
    before a model request read it from Discord keeping anyone out, whatever the cache said (fri #97)."""
    return 'conversation' if (context.get('fence') or {}).get('restricted') else context.get('audience')


def carried(context):
    """Every message the turn's model requests carried, as strings: its own, the live view, what it answers or quotes,
    what it looked at or read, and the saved context left after withholding (see chat_once)."""
    turn = ((context.get('fence') or {}).get('turn') or {})
    own = [turn.get('source', {}).get('id'), *(row['source']['id'] for row in context.get('message_burst', []))]
    lore = [i for key in ('server_lore', 'self_model') for row in context.get(key) or () for i in row['source_ids']]
    return sorted({str(i) for i in [*own, *(context.get('fence') or {}).get('messages', ()), *lore] if str(i).isdigit()}, key=int)


async def noop(stage):
    pass


def private_read(receipts):
    """Includes a diagnosis nested in an uncertain Gene command receipt."""
    return any(r.get('kind') in PRIVATE_READS or r.get('diagnostic') or (r.get('gene_result') or {}).get('diagnostic')
               for r in receipts)


def attributed(context):
    """Withhold what was saved without provenance (before this release, or by a legacy companion).

    It may quote other members with no record of whom, so nothing may inherit it as complete.
    """
    context['turns'] = [turn if turn.get('attributed') or not turn.get('reply')
                        else {**turn, 'reply': LEGACY, 'answer_id': None, 'provenance': []} for turn in context.get('turns', [])]
    if context.get('pending') and 'provenance' not in context['pending']:
        context['pending'] = None
    return context


def turn_provenance(context, speaker, actions=None):
    """Other members whose messages shaped this turn, with the privacy revision observed.

    Every context source carrying another member's words contributes: the live channel view
    (including Fri's own replies), saved history, notes, a pending clarification, the channel summary,
    reply targets (Fri's resolved to their sources), nearby invited context and read evidence.
    """
    seen = {}
    def add(user, revision):
        # Two revisions for one member means their privacy changed while this turn was read.
        # Never keep either label: the older read would be relabelled as current.
        if str(user) != str(speaker) and seen.setdefault(str(user), int(revision)) != int(revision):
            raise commands.UserFeedbackCheckFailure(CHANGED)
    inherited = [item for turn in context.get('turns', []) for item in turn.get('provenance', [])]
    inherited += (context.get('pending') or {}).get('provenance', [])
    inherited += context.get('summary_provenance', []) + context.get('reference_provenance', [])
    # A member's words from another channel can repeat someone else's: inherit what they drew on.
    inherited += [item for row in context.get('elsewhere', []) for item in row.get('provenance', [])]
    # So can a note: it was learned while other members' words were in view.
    inherited += [item for note in (context.get('personal_memory') or {}).get('notes', [])
                  for item in note.get('provenance', [])]
    # And Fri's own summary of the member, built from their words, which can repeat someone else's.
    inherited += (context.get('member_summary') or {}).get('provenance', [])
    inherited += [{'user_id': u, 'revision': r} for key in ('server_lore', 'self_model') for row in context.get(key) or ()  # Lore and self-model, from members' words.
                  for u, r in row['author_revisions'].items()]
    inherited += (context.get('fence') or {}).get('lore_provenance', [])  # Every call of the turn's tool steps, not only this one's.
    for item in inherited:
        add(item['user_id'], item['revision'])
    for row in context.get('recent', []):
        if row.get('gene_error'):
            continue
        if row.get('fri'):  # Fri's own earlier reply carries the members it was built from.
            for item in row.get('provenance', []):
                add(item['user_id'], item['revision'])
        else:
            add(row['user_id'], row.get('revision', 0))
    for row in context.get('reply_target', []) + context.get('invited_context', []):
        if row.get('privacy_revision') is not None:
            add(row['source']['user_id'], row['privacy_revision'])
    for (_, user), revision in (getattr(actions, 'revisions', None) or {}).items():
        add(user, revision)
    return [{'user_id': user, 'revision': revision} for user, revision in sorted(seen.items())]


class FriTree(app_commands.CommandTree):
    async def interaction_check(self, interaction):
        calls = getattr(self.client, 'jpcall_calls', None)
        if calls is not None and calls.accepts(interaction):
            return True
        return await authorized(self.client, interaction)

    async def on_error(self, interaction, error):
        LOG.warning('Fri command failed: %s', type(error).__name__)
        calls = getattr(self.client, 'jpcall_calls', None)
        if calls is not None and calls.accepts(interaction):
            from .jpcall.discord_command import tell
            await tell(interaction, 'that call did not go through. try again.')
            return
        await reply(self.client, interaction, 'That action did not complete. Please try again.')


async def patiently(fri, read):
    """A controller read Fri needs before joining the gateway, waited out while the controller is down.

    Discord's HTTP API already works here, so the watch still tells the owner when the controller is
    what's down. A rejected or incompatible controller, or a page that isn't the controller's, still
    stops startup at once: a wrong URL or a proxy's page isn't an outage that waiting fixes."""
    while True:
        try:
            return await read()
        except ControllerUnavailable as exc:
            if exc.answered:
                raise
            if fri.watcher.due():
                LOG.warning('Controller unreachable at startup; waiting for it')
                await fri.watcher.check()
            await asyncio.sleep(CONTRACT_RETRY)


def persistent_buttons():
    """Buttons found again by their custom ID after a timeout or restart, plus the fallback that says a
    draft's, preview's or memory panel's view ended (fri_buttons.Ended)."""
    from .fri_buttons import Ended
    from .fri_fixes import TellReporter
    from .fri_memory_panel import MemoryOpen
    from .fri_social import SocialButton
    from .fri_workspace import PostButton
    return ReviewButton, ReportButton, PostButton, SocialButton, TellReporter, MemoryOpen, Ended


class Fri(discord.Client):
    controller = None  # Set by setup_hook: the embedded controller.

    def __init__(self, *, env=None, jpcall=True):
        env = os.environ if env is None else env
        self.jpcall_engine = self.jpcall_calls = None
        try:
            from .jpcall.discord_runtime import load_config
            self.jpcall_config = load_config() if jpcall else None
            jpcall_enabled = self.jpcall_config is not None and self.jpcall_config.enabled
        except Exception as exc:
            LOG.warning('jpcall disabled: %s', type(exc).__name__)
            self.jpcall_config = None
            jpcall_enabled = False
        intents = discord.Intents.none()
        intents.voice_states = jpcall_enabled
        intents.guilds = intents.guild_messages = intents.dm_messages = True
        intents.message_content = True
        visibility = discord.Status.online if env.get('FRI_PRESENCE') == 'online' else discord.Status.invisible
        super().__init__(intents=intents, status=visibility,
                         allowed_mentions=NO_MENTIONS, max_messages=None)
        self.bot = self
        self.guild_id = int(env['GENE_GUILD_ID'])
        self.owner_id = int(env['GENE_OWNER_ID'])
        self.workshop_id = int(env['GENE_WORKSHOP_CHANNEL_ID'])
        self.url = env.get('GENE_CONTROLLER_URL', 'http://controller:8787').rstrip('/')
        self.token = env['GENE_FRI_TOKEN']
        self.data = Path(env.get('FRI_DATA', '/data'))
        self.chat = Chat(Subscription(env.get('FRI_CHATGPT_AUTH', '/auth/session.json')))
        self.tree = FriTree(self)
        self.busy = Busy()
        self.waiting_notices = WaitingNotices(self.busy)
        self.usage_lock = asyncio.Lock()
        self.usage_deliveries = set()
        self.chat_slots = asyncio.Semaphore(2)
        self.noticed_refusal = None
        self.sign_in_notice = None
        self.session = None
        self.agent = None
        self._controls_catalog = None  # (when, Gene's command catalog): kept 60 s, dropped when Fri's state is read.
        self.capabilities = frozenset(contract()['capabilities'])
        from .fri_watch import Watch
        self.watcher = Watch(self)
        self.watching = None
        self.heard = {}  # Message id: (when Fri first saw it, whether everyone could read its channel then).

    @property
    def profiles(self):
        return True

    @property
    def summaries(self):
        return True

    def hear(self, message):
        """Whether everyone could read this message where it was sent, decided once, when Fri first sees it.

        A channel opened while Fri waits or writes its reply can't widen what was said while it was closed.
        Decisions outlast any wait for a reply; a message first seen later than that counts as restricted.
        """
        now = time.monotonic()
        while self.heard and now-next(iter(self.heard.values()))[0] > HEARD_SECONDS:
            del self.heard[next(iter(self.heard))]
        if message.id not in self.heard:
            age = time.time()-discord.utils.snowflake_time(message.id).timestamp()
            self.heard[message.id] = (now, age < HEARD_SECONDS and server_wide(message.channel))
        return self.heard[message.id][1]

    def first_alone(self, saved):
        """Where the first kept note will show, once the controller keeps member profiles."""
        if not self.profiles:
            return FIRST_MEMORY_ALONE
        return {'server': FIRST_PROFILE_ALONE, 'conversation': FIRST_HERE_ALONE}.get(saved.get('memory_scope'),
                                                                                    FIRST_MEMORY_ALONE)

    def first_memory(self, saved):
        return '\n\n'+self.first_alone(saved)

    async def _start_controller(self, env=None):
        from .state.embed import Controller
        # Any failure here ends the cold start: Controller.start stops what it began, then close() runs.
        self.session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=20))  # For an external controller URL.
        self.controller = await Controller.start() if env is None else await Controller.start(env)
        self.url = self.controller.url

    async def setup_hook(self):
        await Fri._start_controller(self)
        from .fri_agent import Agent
        self.agent = Agent(self)
        await patiently(self, self.agent.start)
        self.add_view(HomeView(self))
        self.add_dynamic_items(*persistent_buttons())

        @self.tree.command(name='fri', description='Chat, request a feature or fix, and follow development.',
                           guild=discord.Object(id=self.guild_id))
        async def menu(interaction: discord.Interaction):
            await reply(self, interaction, embed=card('Fri', 'Say “fri”, @mention me, or reply to one of my messages '
                'in this workshop. This panel is here for private chat and settings. '
                'I can keep small preferences you share; ask what I remember or tell me to forget you.'),
                view=HomeView(self, interaction.user.id))

        if self.jpcall_config is not None and self.jpcall_config.enabled:
            try:
                from .jpcall.discord_command import register
                from .jpcall.engine import JpcallEngine
                self.jpcall_engine = JpcallEngine(self.jpcall_config)
                await self.jpcall_engine.open()
                self.jpcall_calls = register(self.tree, self, self.jpcall_engine,
                                             [self.guild_id], limits=self.jpcall_config.limits)
            except BaseException as exc:
                engine, self.jpcall_engine = self.jpcall_engine, None
                self.jpcall_config = self.jpcall_calls = None
                self.tree.remove_command('jpcall', guild=discord.Object(id=self.guild_id))
                # setup_hook precedes gateway identification; Client.intents returns a copy.
                self._connection._intents.voice_states = False
                self._connection.member_cache_flags.voice = False
                try:
                    if engine is not None:
                        await engine.close()
                except Exception as cleanup_error:
                    LOG.warning('jpcall cleanup failed: %s', type(cleanup_error).__name__)
                if not isinstance(exc, Exception):
                    raise
                LOG.warning('jpcall disabled: %s', type(exc).__name__)
        await self.tree.sync(guild=discord.Object(id=self.guild_id))
        self.health.start()
        self.owner_reviews.start()
        self.watching = asyncio.create_task(self.keep_watch())

    async def is_owner(self, user):
        return user.id == self.owner_id

    def invalidate_controls_catalog(self):
        self._controls_catalog = None

    async def controls_catalog(self):
        if self._controls_catalog is None or time.monotonic()-self._controls_catalog[0] > 60:
            data = await self.api('GET', '/controls/catalog')
            if not data.get('actions'):  # Red may still be starting: an empty catalog isn't kept.
                return data
            self._controls_catalog = time.monotonic(), data
        return self._controls_catalog[1]

    async def api(self, method, path, payload=None):
        headers = {'Authorization': 'Bearer ' + self.token, 'X-Fri-Contract': PROTOCOL}
        try:
            controller = getattr(self, 'controller', None)
            if controller is None:  # An external controller URL.
                async with self.session.request(method, self.url + path, json=payload, headers=headers) as response:
                    return await Fri.answer(method, path, response.status, response.json)
            response = await controller.client.request(method, path, json=payload, headers=headers)

            async def read():
                if response.headers.get('content-type', '').split(';')[0] != 'application/json':
                    raise aiohttp.ContentTypeError(None, ())  # The same refusal aiohttp's json() makes.
                return response.json()
            return await Fri.answer(method, path, response.status_code, read)
        except (aiohttp.ClientError, httpx.HTTPError, TimeoutError):
            raise ControllerUnavailable(UNREACHABLE) from None

    @staticmethod
    async def answer(method, path, status, read):  # No self: a bare test fake calls Fri.api too.
        foreign = False  # A reply that isn't JSON or was cut off may not be the controller's: a proxy's page, say.
        try:
            async with asyncio.timeout(ERROR_BODY if status >= 400 else None):
                data = await read()
        except Exception as exc:  # Not JSON, or cut off or stalled partway: a refusal is still a refusal.
            if status < 400:
                if isinstance(exc, aiohttp.ContentTypeError):  # Someone else's page, sent as a success.
                    raise ControllerUnavailable(UNREACHABLE, answered=True) from None
                raise
            data, foreign = None, not isinstance(exc, (ValueError, RecursionError))  # A refusal keeps its status when its JSON can't be read.
        detail = str(data.get('detail', 'Controller rejected this request')) if isinstance(data, dict) else (
            'Controller rejected this request')
        if 400 <= status < 500:
            # Still a refusal, so startup stops; one that isn't the controller's has no status to act on.
            raise ControllerRejected(detail, None if foreign else status)
        if status >= 400:  # Its detail is a controller fault, for the log, not for members.
            LOG.warning('Controller %s %s failed: HTTP %s', method, path.split('?')[0], status)
            raise ControllerUnavailable(UNREACHABLE)
        return data

    def deliver_usage(self):
        """Send the receipts on disk in the background, held until it finishes so it isn't collected."""
        async def deliver():
            try:
                await self.flush_usage()
            except Exception as exc:  # The receipt is on disk; a delivery problem must not discard a finished reply.
                LOG.warning('Usage is saved locally; controller delivery will retry: %s', type(exc).__name__)
        task = asyncio.create_task(deliver())
        self.usage_deliveries.add(task)
        task.add_done_callback(self.usage_deliveries.discard)

    async def flush_usage(self):
        async def post(path, *, enriched=False):
            """Post one receipt and return True once the controller has acknowledged its contents."""
            try:
                report = json.loads(path.read_text())
            except FileNotFoundError:
                return False  # An isolated evaluation process may have delivered this receipt.
            except (ValueError, RecursionError):  # Deeply nested JSON raises RecursionError.
                self.set_aside(path, 'unreadable')
                return False
            try:
                response = await self.api('POST', '/chat/usage/report', report)
            except ControllerRejected as exc:
                if exc.status not in (400, 422):
                    raise  # Credentials or contract: every receipt would fail alike, so all stay queued.
                if not enriched:
                    self.set_aside(path, f'HTTP {exc.status}')
                return False
            if enriched and not metadata_stored(response):
                return False
            path.unlink(missing_ok=True)
            return True

        async with self.usage_lock:
            usage = self.data / 'usage'
            for path in sorted((usage / SPOOL).glob('*.json')):
                if await post(path, enriched=True):
                    (usage / path.name).unlink(missing_ok=True)
            for path in sorted(usage.glob('*.json')):
                await post(path)

    def set_aside(self, path, cause):
        """A receipt the controller refuses can never succeed; keep it for inspection without blocking later ones."""
        rejected = path.parent / 'rejected'
        try:
            rejected.mkdir(mode=0o700, exist_ok=True)
            path.replace(rejected / path.name)
        except FileNotFoundError:
            return
        except OSError as exc:  # It stays queued and is offered again, after the receipts behind it.
            LOG.warning('Usage receipt refused (%s) and could not be set aside: %s', cause, type(exc).__name__)
            return
        LOG.warning('Usage receipt set aside in usage/rejected: %s', cause)

    async def chat_once(self, text, context):
        attempt_messages = set()
        prepared = False
        asked, before = None, time.monotonic()  # asked: the first ready() to finish; later attempts are model time.

        async def ready(depth=0):
            nonlocal asked, prepared
            prepared = False
            attempt_messages.clear()
            fence = context.get('fence')

            async def refreshed():
                """A context read before a channel's withdrawal was accepted: what it held of the channel can't be told
                from the rest, so it's dropped whole, read again, and every check here repeated on that, at most REREADS
                times. Withdrawals still moving past each read, the member is told to ask again rather than answered
                with nothing saved (Sol rounds 3 and 4 of #372)."""
                self.agent.channel_withdrawals.drop(context)
                if fence.get('reread') is None or depth >= REREADS:
                    raise commands.UserFeedbackCheckFailure(CHANNELS_MOVED)
                if fence.get('settlements', self.agent.saved_turns.settlements) != self.agent.saved_turns.settlements:
                    if fence.get('settlement_reread'):
                        raise commands.UserFeedbackCheckFailure(CHANNELS_MOVED)
                    fence['settlement_reread'] = True
                await fence['reread'](context)
                return await ready(depth + 1)
            looked = [read['event'].id for read in context.get('image_reads', [])]
            if context.get('image_event') is not None:
                looked.append(context['image_event'].id)
            # Every message this request carries: the live view's rows, what it quotes or replies to, the turn's
            # own burst, the posts it looked at and the posts a read showed. One place, so a delete of any of
            # them is marked even once it leaves the live view (see unsend), and delivery refuses after it.
            quoted = [int(row['source']['id']) for row in context.get('reply_target', []) + context.get('invited_context', [])
                      if str(row.get('source', {}).get('id', '')).isdigit()]
            read = [mid for entry in getattr((fence or {}).get('actions'), 'reads', ()) for mid in entry['shown']]
            carried = [*looked, *quoted, *read, *(int(row['id']) for row in context.get('recent', [])
                                                  if not row.get('gene_error') and str(row.get('id', '')).isdigit())]
            # Fri's own among them, its cached replies and a reply target it wrote: an update with no author for one
            # is no member's edit, even once it's out of the live view (see Agent.edit).
            me = str(getattr(self.user, 'id', ''))
            ours = [int(row['id']) for row in context.get('recent', [])
                    if row.get('fri') and str(row.get('id', '')).isdigit()]
            ours += [int(row['source']['id']) for row in context.get('reply_target', []) + context.get('invited_context', [])
                     if me and row.get('source', {}).get('user_id') == me and str(row['source'].get('id', '')).isdigit()]
            if self.agent:  # Before the checks below refetch them: a delete after that is marked (see unsend).
                self.agent.saw(carried, ours)

            def screened():
                """The rows, saved turns and then lore (ranked from what's left) the request may carry now; the lore's authors."""
                if self.agent and context.get('recent'):
                    where = ((fence or {}).get('turn') or {}).get('conversation_id', '')
                    live = self.agent.versions(int(where[7:]) if where.startswith('public:') and where[7:].isdigit() else None)
                    context['recent'] = [row for row in context['recent'] if self.agent.current(row, live) and (
                        row.get('gene_error') or int(row['id']) not in self.agent.unsent)]
                if self.agent:
                    self.agent.saved_turns.withhold(context, member=((fence or {}).get('turn') or {}).get('user_id'))
                (fence or {}).get('lore', lambda ctx: ctx)(context)
                return {(u, r) for key in ('server_lore', 'self_model') for row in context.get(key) or () for u, r in row['author_revisions'].items()}

            # Fri's own replies in view that drew on a member's summary, while Gene still holds them as said: it
            # retires one once that summary goes (fri #187). First, so nothing waits between the checks below and
            # the request. Reading the context didn't ask (see Agent.extra_context): this does, with the turn's
            # budget (fri #193).
            retired, covered = set(), None  # covered: the lore authors the turn's check saw, if it ran.
            if self.agent and context.get('recent'):
                retired = await self.agent.retired(context['recent'], ((fence or {}).get('turn') or {}).get('guild_id'),
                                                   turn=self.agent.rechecks(fence))
                context['recent'] = [row for row in context['recent'] if row.get('id') not in retired]
            if fence is not None:  # The tool loop's interim read set (see fri_runner), until B-6's.
                # shortcut: drops only rows retired above; the later access and edit checks can still withhold more, B-6's set replaces this
                fence.setdefault('read_ids', set()).update(str(mid) for mid in carried if str(mid) not in retired)
            # The delivery check, run before the request too: the words of anyone in view who erased or
            # changed their privacy since they were read never reach the model. An outside @mention has
            # its invitation's own check instead, as before it replies.
            if fence and fence.get('invitation'):
                await fence['invitation'].require_current()
            elif fence:
                # What came from a channel they can't see now (a read, an invited look around, Gene's
                # receipts, a learning report) never reaches the request either. Delivery checks it again.
                # First, so nothing waits between the privacy check below and the request.
                actions = fence['actions']
                if actions and actions.sources and not actions.sources <= set(await actions.channels(fresh=True, around=True)):
                    raise commands.UserFeedbackCheckFailure('my access changed mid-check. ask again.')
                invitation = getattr(actions, 'invitation', None)
                checked = getattr(invitation, 'checked', 0)
                # Every post Fri looked at is still there as it was read: an edit or delete while Fri signed
                # in, or while the access check above waited on Discord, never reaches the model. A video card
                # that unfurled beside their own still since is said to be unwatched (fri #307).
                if actions and not await images_unchanged(actions.image_context, actions.event, turn=context):
                    raise commands.UserFeedbackCheckFailure(IMAGES_CHANGED)
                # A ping's own check before every request, the first too, now that Fri signed in, as an outside
                # ping's (above): its access, the ping, every nearby post its read showed and their authors' privacy.
                # Unless the image check just ran it (fri #75). It refreshes the channel the audience is judged from.
                if invitation and invitation.checked == checked:
                    await invitation.require_current()
                if actions and not await actions.reads_unchanged():  # And every post a read showed.
                    raise commands.UserFeedbackCheckFailure(READ_CHANGED)
                # So is the post they replied to or linked, and the rest of their burst.
                evidence = actions.conversation if actions else {}
                if evidence and (evidence.get('message_burst') or evidence.get('reply_target')):
                    from .fri_conversation import unchanged as conversation_unchanged
                    if not await conversation_unchanged(self.agent, actions.event, evidence):
                        raise commands.UserFeedbackCheckFailure(CONVERSATION_CHANGED)
                # The turn's own gates after those Discord waits, so a member who left or lost the channel
                # during them is caught (see talk).
                if fence.get('gate'):
                    await fence['gate']()
                # With the summaries Fri's replies in view (and one it answers) drew on, as they stand now: refused
                # if one went. They count for the save only once the request still carries them (see depend). Only
                # what the request could still carry: a row taken back by now goes before it (fri #217).
                # A context a channel's withdrawal moved past is read again before the turn's check, which it would
                # otherwise decide: a reply it holds may have drawn on a summary that went with the channel (Sol round
                # 4 of #372, S1). Its earlier requests' dependencies stay in the fence.
                if self.agent and (self.agent.channel_withdrawals.moved(fence.get('channels')) or
                                   fence.get('settlements', self.agent.saved_turns.settlements) != self.agent.saved_turns.settlements):
                    return await refreshed()
                covered = screened()  # So the check below covers the exact lore the model will read.
                prospective = self.dependencies(self.standing(context))
                try:
                    await self.api('POST', '/chat/turn/check', {**fence['turn'], 'provenance': turn_provenance(
                        context, fence['turn']['user_id'], fence['actions']), **self.summary_generation(
                            context, also=prospective)})
                except ControllerRejected:
                    # Taken back while the check waited, a row's summary may have gone with it, which the request
                    # won't carry now. Asked once more without those alone; what the turn already depends on stays,
                    # and any other refusal comes back the same.
                    again = self.dependencies(self.standing(context))
                    if not prospective-again:
                        raise
                    await self.api('POST', '/chat/turn/check', {**fence['turn'], 'provenance': turn_provenance(
                        context, fence['turn']['user_id'], fence['actions']), **self.summary_generation(
                            context, also=again)})
            if fence and fence.get('erased') and await fence['erased']():
                raise AuthorErased()
            actions = (fence or {}).get('actions')
            if actions and actions.sources:
                if not actions.sources <= set(await actions.channels(fresh=True, around=True)):
                    raise GateClosed('source access changed')
            # A message its author edited or deleted since the live view was copied: its old words stay out.
            # A row read again after that, as an edited message answered again is, holds what it says now.
            # So does one the live view no longer holds as copied: pushed out by newer lines while the turn
            # waited, an edit or delete of it marks nothing, and the copy keeps what it said before (fri #141).
            if (now := screened()) and covered is not None and now-covered:  # Lore chosen since the turn's check: read again.
                return await refreshed()
            # Saved context holding a message its author took back since it was read, or whose withdrawal the
            # controller hasn't taken yet (a timeout, a restart): its words stay out. What's left counts as carried, so
            # a take-back from here on withholds the answer, and keeps nothing at the save (fri #215).
            # And a context read before a channel's withdrawal was accepted, whole: what it held of the channel can't be
            # told from the rest, a note naming no message, say (fri #372 round 2, B3).
            if self.agent and fence and (self.agent.channel_withdrawals.moved(fence.get('channels')) or
                                         fence.get('settlements', self.agent.saved_turns.settlements) != self.agent.saved_turns.settlements):
                return await refreshed()  # Accepted during the checks above (see refreshed).
            if self.agent:  # And what saved replies, and the member's summary, drew on (fri #332).
                attempt_messages.update(int(i) for i in self.agent.saved_turns.withhold(
                    context, member=((fence or {}).get('turn') or {}).get('user_id')))
            # One this turn quotes or replies to refuses it instead: the answer would be about words taken back,
            # which saved turns may still hold. So does one the turn itself answers, its own message or one of
            # its burst, if taken back since it came in (see Agent.rerun).
            if self.agent:
                own = [row.get('source', {}).get('id') for row in context.get('message_burst', []) +
                       ([fence['turn']] if fence and 'turn' in fence else [])]
                since = self.agent.arrival(own)
                if (any(str(row.get('source', {}).get('id')) in self.agent.withdrawn for row in
                        context.get('reply_target', []) + context.get('invited_context', [])) or
                        any(self.agent.taken_back(i, since) for i in own)):
                    raise commands.UserFeedbackCheckFailure(WITHDRAWN)
            # A post it quotes, looked at or read, edited since the turn began (after its last fetch, say): this
            # turn's copy may hold what it said before. The live view's rows show an edit as it comes in. The
            # turn's own messages go by the check above.
            if self.agent and fence and 'began' in fence:
                mine = {int(i) for i in own if str(i).isdigit()}
                def revised(ids):
                    return any(self.agent.revised.get(mid, 0) >= fence['began'] for mid in ids if mid not in mine)
                if revised(quoted):
                    raise commands.UserFeedbackCheckFailure(WITHDRAWN)
                if revised(looked):
                    raise commands.UserFeedbackCheckFailure(IMAGES_CHANGED)
                if revised(read):
                    raise commands.UserFeedbackCheckFailure(READ_CHANGED)
            # A channel closed while Fri gathered context: what was said there stays there.
            context['elsewhere'] = [row for row in context.get('elsewhere', []) if server_wide(
                self.get_channel(int(row['conversation_id'].split(':', 1)[1])))]
            drop_unheard(self.get_channel, context)  # Nor a profile note said there (fri #98).
            # Fri's summary of the member, while it may still show here (their private chat, or a channel everyone
            # can still read, as the gate above read it too) and every channel it came from is still one everyone
            # can read.
            destination = (fence or {}).get('turn') or {}
            here, guild_id = destination.get('conversation_id', ''), destination.get('guild_id', 0)
            for key in ('server_lore', 'self_model'):  # Their channels may have gone private while Fri gathered context.
                context[key] = [r for r in context.get(key) or () if self.readable('public:'+r['channel_id'], guild_id)]
            if context.get('member_summary'):
                context['member_summary'] = self.member_summary(context['member_summary'], guild_id, here.startswith(
                    'private:') or (self.readable(here, guild_id) is not None and not (fence or {}).get('restricted')))
            if self.agent:  # Taken back by now: the turn's own message stops it, anyone else's leaves its view.
                source = context.get('source') or {}
                turn_ids = [*([source['id']] if source.get('kind') == 'discord_message' else []),
                         *(row['source']['id'] for row in context.get('message_burst', []))]
                if any(int(mid) in self.agent.unsent for mid in turn_ids):
                    raise GateClosed('message deleted')
                # A post Fri looked at, deleted during the last waits (the gate, Gene's check): its image stays out.
                if any(mid in self.agent.unsent for mid in looked):
                    raise commands.UserFeedbackCheckFailure(IMAGES_CHANGED)
                # So does one it quotes or replies to: the answer would be about words taken back.
                if any(mid in self.agent.unsent for mid in quoted):
                    raise commands.UserFeedbackCheckFailure(WITHDRAWN)
                # And a delete before delivery withholds what the model made of any of it: what it carries, that is,
                # so a live-view row dropped just below (deleted before this request) doesn't count.
                attempt_messages.update([*looked, *quoted, *read])
                if 'recent' in context:
                    attempt_messages.update(int(row['id']) for row in context['recent'] if not row.get('gene_error'))
            if actions and not await actions.history.dm_valid():
                raise GateClosed('read changed')
            # The DM switch again, with nothing to wait on between it and the request: the checks above
            # wait on Discord and Gene, and the owner can turn DMs off meanwhile.
            if fence and fence.get('dms') and not fence['dms']():
                raise GateClosed('dms off')
            if fence and fence.get('erased_now') and fence['erased_now']():
                raise AuthorErased()
            if actions and actions.sources and self.agent and any(mid in self.agent.unsent for mid in read):
                raise GateClosed('read changed')
            prepared = True
            asked = asked or time.monotonic()  # The checks above are pre-LLM time; the model call starts here.
        # Successful model calls in a turn share these sets across tool steps.
        seen = context['fence'].setdefault('messages', set()) if context.get('fence') else set()
        # And what the saved context it carried drew on, kept apart: never in a request, nor in the save's own drew_on
        # (fri #332). See SavedTurns.dependencies and taken_since. Each model call of a turn adds to it.
        depends = (context['fence'].setdefault('dependencies', {'messages': set(), 'unknown': False, 'summary': None})
                   if context.get('fence') else {'messages': set(), 'unknown': False, 'summary': None})
        recorded = []

        def record(provider, model, effort, attempt, failover):
            """One usage receipt per attempt, written as it ends; a stop before the next one still keeps it."""
            recorded.append(attempt)
            report = {'attempt_id': uuid.uuid4().hex, 'model': attempt.model or model, 'effort': attempt.effort or effort,
                      'status': attempt.status, 'counters': attempt.counters}
            save_receipt(self.data / 'usage', report, provider, attempt.cost_micros, failover or attempt.failover)

        try:
            if context.get('fence') is not None:  # Chat.respond's hooks for each attempt (see fri_provider.call).
                context['fence'].update(record=record)
            result = await self.chat.respond(text, context, ready=ready)
            done, asked = time.monotonic(), asked or before
            if not recorded:  # No attempt told of (none sent, or no fence): one receipt for the result, as before.
                record(result.provider or 'chatgpt', context['model'], context['effort'], result, None)
        finally:  # Off the reply's path: delivery waits for nothing, and the outbox retries what's left (owner_reviews).
            self.deliver_usage()
        if result.error or result.status != 'completed':
            raise commands.UserFeedbackCheckFailure(result.error or 'that one fizzled on my end. try again in a sec.')
        llm_total, llm_ttft = getattr(result, 'llm_total_ms', None), getattr(result, 'llm_ttft_ms', None)
        total = llm_total if llm_total is not None else (done-asked)*1000
        started = (context.get('fence') or {}).get('started', asked)  # Counts only numbers, never what was said.
        LOG.info('Turn timing: pre_llm=%.1fms llm_ttft=%.1fms llm_total=%.1fms total=%.1fms', (asked-started)*1000,
                 total if llm_ttft is None else llm_ttft, total, (time.monotonic()-started)*1000)
        if prepared:
            # The last cleared request produced this reply. Keep its sources along with earlier
            # successful tool steps, so a failed provider or schema retry cannot veto fresh output.
            seen.update(attempt_messages)
            if fence := context.get('fence'):
                fence['shown'].update(row['conversation_id'] for row in context['elsewhere'])
                fence['shown'].update('public:'+row['channel_id'] for key in ('server_lore', 'self_model') for row in context.get(key) or ())
                fence.setdefault('lore_provenance', []).extend({'user_id': u, 'revision': r} for key in ('server_lore', 'self_model')
                                                               for row in context.get(key) or () for u, r in row['author_revisions'].items())
                fence['shown'].update(origin for origin in (context.get('profile_origins') or {}).values()
                                      if str(origin).startswith('public:') and str(origin)[7:].isdigit())
                if summary := context.get('member_summary'):
                    here = (fence.get('turn') or {}).get('conversation_id', '')
                    origins = summary.get('origins', [])
                    fence['shown'].update([*origins, *([here] if here.startswith('public:') else [])])
                    fence.setdefault('summarized', set()).update(origins)
                    fence.setdefault('summary_generation', summary.get('generation'))
            self.depend(context)
        if getattr(self, 'agent', None):  # As the request carried it: `ready` withholds what it may not, right before it.
            found, unknown = self.agent.saved_turns.dependencies(context)
            depends['messages'] |= found
            depends['unknown'] = depends['unknown'] or unknown
            depends['summary'] = context.get('member_summary') or depends['summary']
            # A saved reply it carried that quoted the member's summary holds the reply to that summary's sources too,
            # its making undated where the request didn't carry the summary itself (fri #383 item 2).
            member = ((context.get('fence') or {}).get('turn') or {}).get('user_id')
            if not depends['summary'] and any(self.agent.saved_turns.quotes(turn, member)
                                              for turn in context.get('turns', [])):
                from .fri_turn_withdrawal import UNDATED
                depends['summary'] = UNDATED
        result.shown, result.dependencies = seen, depends
        result.channels = (context.get('fence') or {}).get('channels')  # As its last read was (see ready).
        return result

    async def talk(self, guild_id, channel_id, user_id, text, visibility, display_name='', *, event=None, burst=(), inspect_images=True, invitation=None, revision=None, forgotten=None, typing=None, last_look=None, addressed=False, unaddressed_followup=False):
        # `revision`: the author's privacy revision as their message came in, if known. Gene fences the
        # reply against the one read below, so an erasure before that read must stop it here. `forgotten`: their
        # local erasures then (see Agent.erasure), which the turn's fence carries beside it (fri #265).
        # `typing(stage)`: told once a model turn is 'admitted' (no closing, control or cooldown) and
        # before an 'action' runs, so the caller shows typing only when words are coming. `last_look(result)`:
        # the caller's own last Discord read, run before the turn's last privacy checks so they cover it.
        typing = typing or noop
        began = time.time()  # Every copy this turn reads of a post is taken after this (see chat_once).
        started = time.monotonic()
        if invitation and invitation.outside:
            return await self.invited_talk(invitation, text, typing, forgotten)
        source = discord_source(event, text, getattr(self.user, 'id', 0)).check(guild_id, f'{visibility}:{channel_id}', user_id)
        heard = [self.hear(item) for item in (event, *(row[1] for row in burst))
                 if getattr(item, 'guild', None) is not None]  # Before anything here waits.
        channel = self.get_channel(channel_id) if self.agent else None
        source_channel = (getattr(channel, 'parent_id', None) or channel_id) if visibility == 'public' and self.agent else self.workshop_id
        scope = {'guild_id': str(guild_id), 'user_id': str(user_id), 'channel_id': str(source_channel),
                 'conversation_id': f'{visibility}:{channel_id}'}
        # Privacy controls must work while inference is busy or the subscription is down.
        intent = memory_intent(text)
        if intent == 'show' and self.profiles:
            context = place_notes(self.get_channel, await self.api('POST', '/chat/context', profiled(self, scope, True)),
                                  scope['conversation_id'])
            return ChatResult(reply=await self.memory_overview(scope, context, visibility == 'private'),
                              status='completed', memory_scope=scope)
        if intent == 'show':
            context = await self.api('POST', '/chat/context', scope)
            profile = context['personal_memory']
            profile['notes'] = [{**note, 'evidence': discord.utils.escape_markdown(note['evidence'])}
                                for note in profile['notes']]
            return ChatResult(reply=describe_memory(profile), status='completed', memory_scope=scope)
        if intent in ('disable', 'enable'):
            # Deleted or edited after its last check: either may be taking it back, and an erasure can't be undone.
            if self.agent and (getattr(event, 'id', None) in self.agent.unsent or
                               str(getattr(event, 'id', '')) in self.agent.withdrawn):
                raise GateClosed('message deleted')
            # With the message or interaction that asked: its snowflake dates the erasure on Discord's clock, which
            # every message is compared with (fri #337 items 4 and 5). A controller that doesn't read it ignores it.
            from .fri_reports import privacy_change
            with privacy_change(self.agent):  # Owner reports wait for it (fri #390).
                await self.api('POST', '/chat/memory/control', {**scope, 'action': intent, 'source': source.model_dump()})
            if self.agent:
                self.agent.forget(user_id, erased=intent == 'disable')
                self.agent.carried_out(user_id, event, intent)
            text = ('done. i erased our saved chats and personal notes, and turned memory off. '
                    'say “remember me again” if you change your mind. discord messages and backups are separate.'
                    if intent == 'disable' else 'memory’s back on. i’ll pick up small preferences as we talk.')
            return ChatResult(reply=text, status='completed')
        from .fri_pending import cancelled
        answered = False
        if source.kind == 'discord_message' and cancelled(text):
            result = await self.api('POST', '/chat/pending/cancel',
                                    {**scope, 'source': source.model_dump(), 'input': text})
            # No await from here to busy.add: a ReplyInProgress after the cancel would re-run the "no" with clarify.
            answered = result['cancelled'] and user_id not in self.busy and not cancelled(text, bare_no=False)
            if result['cancelled'] and not answered:
                return ChatResult(reply='alright, dropped that pending request.', status='completed')
        if user_id in self.busy:
            raise ReplyInProgress()
        if not 1 <= len(text) <= 4000:
            raise commands.UserFeedbackCheckFailure('that’s either empty or a novel. keep it between 1 and 4000 characters.')
        self.busy.add(user_id)
        try:
            async with self.chat_slots:
                # Channel withdrawals accepted from here on drop this context whole (see ready, fri #372 round 2, B3).
                settlements = self.agent.saved_turns.settlements if self.agent else None
                channels = self.agent.channel_withdrawals.generation if self.agent else None
                context = place_notes(self.get_channel, attributed(await self.api(
                    'POST', '/chat/context', profiled(self, scope, True))), scope['conversation_id'])
                if revision is not None and context['revision'] != revision:
                    raise AuthorErased()
                if self.profiles:
                    # From Discord's permissions: only a channel everyone could read when each message
                    # arrived, and still can, reaches the member's profile and their other conversations.
                    # Private conversations never do.
                    context['audience'] = ('server' if visibility == 'public' and heard and all(heard) and
                                           server_wide(getattr(event, 'channel', None) or channel) else 'conversation')
                summarized = visibility == 'private' or context.get('audience') == 'server'

                def memory_query(ctx, recent):  # The recent lines are already scrubbed, and only a public turn has any.
                    a = self.agent  # Not what a summary-drawn echo, an unsent row or a withheld turn said.
                    out = lambda r: r.get('gene_error') or a and (r.get('id') in a.summarized or str(r.get('id')) in map(str, a.unsent))  # noqa: E731
                    return ' '.join([text, *(r.get('text', '') for r in context.get('reply_target', [])), *[t['input'] for t in ctx.get('turns', [])
                                     if not (a and a.saved_turns.withheld(exchange(t)))][-2:], *[r['text'] for r in recent if not out(r)][-3:]])

                async def reread(into):
                    """What drop takes, read again into the request's context, as above, after a channel's withdrawal
                    was accepted past the read it came from (Sol round 3 of #372). Its fences run again (see ready)."""
                    settled = self.agent.saved_turns.settlements
                    generation = self.agent.channel_withdrawals.generation  # Before the read, as above.
                    fresh = self.shaped(fresh := place_notes(self.get_channel, attributed(await self.api(
                        'POST', '/chat/context', profiled(self, scope, True))), scope['conversation_id']),
                        guild_id, summarized, memory_query(fresh, into.get('recent', [])), channel_id if visibility == 'public' else '')
                    if fresh.get('claude_spend_guard') is True:
                        context['claude_spend_guard'] = into['claude_spend_guard'] = True
                    fresh = {key: fresh.get(key) for key in REREAD}
                    # The turn's own context too, which a tool's follow-up request copies: a later one then reads what
                    # this did, under the generation it records (Sol round 4 of #372, S2).
                    context.update(fresh)
                    into.update(fresh)
                    into['fence']['channels'] = generation
                    into['fence']['settlements'] = settled
                conversation, targets = {}, []
                if self.agent and source.kind == 'discord_message':
                    from .fri_conversation import evidence
                    try:
                        conversation = await evidence(self.agent, event, burst, targets)
                    except ValueError as exc:
                        raise commands.UserFeedbackCheckFailure(str(exc)) from None
                    context.update(conversation)
                    await self.resolve_references(scope, context)
                context['source'] = source.evidence()
                if unaddressed_followup and not context.get('pending') and not answered:
                    context['unaddressed_followup'] = True
                from .fri_addressing import explicit_mention
                context['force_text_reply'] = bool(source.kind == 'discord_message' and
                    (explicit_mention(event, getattr(self.user, 'id', 0)) or
                     any(explicit_mention(row[1], getattr(self.user, 'id', 0)) for row in burst)))
                context['acknowledgments_enabled'] = bool(self.agent and source.kind == 'discord_message' and not context['force_text_reply'])
                from .fri_images import select_source
                # Opted-out members' uncaptioned posts never reach the live view, so theirs are looked up.
                seen_posts = self.agent.messages(channel_id) if self.agent and context.get('personal_memory', {}).get('enabled', True) else None
                # A burst's latest-sent wordless picture goes with its words; a mention keeps its own image logic.
                image_source = ((invitation.image if invitation else max(
                    (row[1] for row in burst if not clean(row[2], 4000)), key=lambda item: item.id, default=None))
                    or await select_source(event, seen_posts)) if inspect_images else None
                if image_source is not None and image_source is not event and self.agent and (
                        not invitation or image_source is not invitation.image):
                    # Their photo just before, paired with this message: from at or before their last erasure or
                    # removal, with memory on, it's left out, as a reply target of it is (fri #337's round 1).
                    profile = await self.agent.profile(source_channel, user_id)
                    if profile.get('enabled') and before_removal(image_source.id, profile):
                        image_source = None
                if invitation and image_source:
                    invitation.image = image_source
                if image_source is None and quick_closure(
                        text, {**context, 'recent': self.agent.messages(channel_id) if self.agent else []}):
                    result = ChatResult(status='completed', response_kind='react', reaction='👍')
                    result = self.stage_turn(scope, source, text, context, result, model='local-closing', derived=False)
                    await self.api('POST', '/chat/turn/check', result.turn)  # Fence even a reaction.
                    return result
                if user_id == self.owner_id and guild_id == self.guild_id and usage_requested(text):
                    window, label, windowless = usage_query(text, self.capabilities, time.time())
                    usage = await self.api('POST', '/agent/usage',
                                           {'guild_id': str(guild_id), 'user_id': str(user_id), **window})
                    if label and not window_applied(usage, window):
                        label, windowless = None, True  # The controller didn't apply it, so these are all-time.
                    report = describe_usage(usage, by_model='by model' in ' '.join(text.casefold().split()),
                                            window=label, windowless=windowless)
                    month = dt.datetime.now(dt.timezone.utc).replace(
                        day=1, hour=0, minute=0, second=0, microsecond=0)
                    monthly = {'since': month.timestamp()}
                    rows = await self.api('POST', '/agent/usage',
                                          {'guild_id': str(guild_id), 'user_id': str(user_id), **monthly})
                    if window_applied(rows, monthly):
                        report += '\n' + claude_month_to_date(rows)
                    result = self.stage_turn(scope, source, text, context, ChatResult(reply=report, status='completed'),
                                             model='local-usage-report', derived=False)
                    await self.api('POST', '/chat/turn/check', result.turn)  # An erasure mid-turn stops it.
                    return result
                from .fri_operational import admit as admit_operation
                operation = await admit_operation(self, event, source, scope, text, context)
                if operation.result:
                    if operation.result.status == 'completed':
                        saved_result = (ChatResult(reply='Earlier check: gene_command. Fetch current evidence for follow-up details; no findings are retained here.', status='completed')
                                        if operation.tool_receipt else operation.result)
                        operation.result.turn = self.stage_turn(scope, source, text, context, saved_result,
                                                                model='local-control', derived=False).turn
                        operation.result.turn['verbatim'] = saved_result is operation.result
                        try:
                            await self.api('POST', '/chat/turn/check', operation.result.turn)
                        except commands.UserFeedbackCheckFailure:
                            if not operation.tool_receipt:
                                raise
                            from .fri_outcomes import unrecorded
                            return ChatResult(reply=unrecorded([operation.tool_receipt]), status='completed')
                    return operation.result
                if self.agent and self.agent.config['enabled'] and not operation.continuation:
                    # Existing local/operational work keeps its own admission and
                    # allowance. A mention charges social budget only for new chat.
                    admission = (await invitation.admit() if invitation else
                        await self.api('POST', '/agent/admit', {**self.agent.identity(user_id, guild_id),
                            'channel_id': str(source_channel),
                            'space': 'dm' if visibility == 'private' else 'public'}))
                    if not admission['allowed']:
                        if answered:  # The question is already dropped: say so, as before the model could answer it.
                            return ChatResult(reply='alright, dropped that pending request.', status='completed')
                        minutes = max(1, int((admission['until']-time.time()+59)//60))
                        notice = (f'bro im cooked rn, gotta recharge my social battery and save daniel’s ai wallet lol. '
                                  f'back in about {minutes} mins') if admission.get('notice') else ''
                        return ChatResult(reply=notice, status='cooldown')
                async def sources_unchanged():  # The reply target and burst, as Discord has them now.
                    if conversation and (conversation.get('message_burst') or conversation.get('reply_target')):
                        from .fri_conversation import unchanged
                        if not await unchanged(self.agent, event, conversation):
                            raise commands.UserFeedbackCheckFailure('the conversation changed while i was typing. ask again and i’ll catch up.')

                async def looked(result):  # The caller's last look, then the sources again: it awaited.
                    if last_look:
                        await last_look(result)
                        await sources_unchanged()

                async def as_read(after_admit=False):
                    """Everything read from Discord before typing started, as it stands now: typing waited on
                    Discord, and nothing edited or deleted meanwhile may reach the model or a tool. after_admit: right
                    after admission the gateway's own record of the message stands in for its refetch while it is
                    untouched and under 2 s old; every later check, before a tool and before delivery, refetches."""
                    if invitation:
                        await invitation.require_current()  # The ping, its access and what it collected.
                    elif self.agent and source.kind == 'discord_message':
                        arrived = self.agent.arrived.get(event.id)
                        if after_admit and event.id in self.agent.unsent:
                            raise GateClosed('message deleted')
                        untouched = (after_admit and arrived is not None and
                                     not self.agent.taken_back(event.id, arrived) and 0 <= time.time()-arrived < 2.0)
                        if not untouched:
                            try:
                                current = await event.channel.fetch_message(event.id)
                            except discord.HTTPException:
                                raise GateClosed('message deleted') from None  # Quiet, as for any taken-back message.
                            if current.edited_at != self.agent.edits.get(event.id) or current.content != event.content:
                                self.agent.withdraw(event)  # Marked, so its edit is what gets answered (see Agent.reply_once).
                                raise commands.UserFeedbackCheckFailure('the conversation changed while i was typing. ask again and i’ll catch up.')
                    await sources_unchanged()
                    from .fri_images import CHANGED as IMAGES_CHANGED
                    from .fri_images import still_there
                    if image_source is not None and image_source is not event and not await still_there(image_source):
                        raise commands.UserFeedbackCheckFailure(IMAGES_CHANGED)

                if await typing('admitted'):
                    await as_read(after_admit=True)
                if invitation:
                    if invitation.grant and event.reference and event.reference.message_id:
                        await invitation.collect(include_recent=False)
                    context.update(invitation.context())
                    image_source = invitation.image or image_source
                if self.agent:
                    context.update(await self.agent.extra_context(channel_id, user_id, visibility == 'public'))
                self.shaped(context, guild_id, summarized, memory_query(context, context.get('recent', [])), channel_id if visibility == 'public' else '')
                actions = Actions(self.agent, user_id, channel_id, visibility == 'public') if self.agent else None
                if actions:
                    actions.invitation, actions.ambient = invitation, bool(last_look)  # Only an unprompted reply has that look.
                    actions.turn_context = context
                    actions.event, actions.scope, actions.revision = event, scope, context['revision']
                    actions.message, actions.model, actions.effort = clean(text, 4000), context['model'], context['effort']
                    actions.web_research = context.get('web_research', [])
                    actions.pending = context.get('pending')
                    actions.continuation_only = actions.pending['goal'] if operation.continuation else None
                    actions.conversation = conversation
                    actions.private_evidence = bool(conversation.get('reply_target') or context.get('invited_context'))
                    actions.media_allowed = inspect_images
                context['actions'] = await actions.available() if actions else {}
                if answered:  # An answer to Fri's question can't arm another.
                    context['actions'].pop('clarify', None)
                if operation.continuation:
                    goal = actions.pending['goal']
                    permitted = 'web_search' if goal == 'web' else 'gene_command'
                    context['actions'] = {k: v for k, v in context['actions'].items() if k == permitted}
                    if goal != 'web' and permitted in context['actions']:
                        control = context['actions'][permitted]
                        control['commands'] = {k: v for k, v in control['commands'].items() if k == goal}
                context['display_name'] = source.display_name
                context['speaker'] = {'user_id': source.user_id, 'display_name': source.display_name}
                context['requests_enabled'] = guild_id == self.guild_id
                context['requester_is_owner'] = user_id == self.owner_id
                from .fri_images import attach as attach_images
                if inspect_images:
                    await attach_images(context, event, text, source=image_source, invitation=invitation)
                    from .fri_images import look, lookable, own_links
                    await own_links(context, event, invitation=invitation)  # Their own link's card, unfurled after it came in.
                    if targets and not context.get('unattributed_reference'):
                        # The meme they replied to or linked: a still image, a GIF link's preview or a link card's picture.
                        before = len(context.get('image_reads', []))
                        await look(context, [post for post in targets if lookable(post)])
                        for read in context.get('image_reads', [])[before:] if invitation else ():
                            # Checked on their own refetch before each request; a ping's delivery check is its
                            # invitation's, so that finds them again too (see Actions.valid).
                            invitation.inspected(read['event'], read['sources'])
                if actions:
                    from .fri_images import image_context
                    actions.image_context = image_context(context)
                if actions and guild_id == self.guild_id:
                    from .gene_controls import current_music_context, grounded
                    recent = await self.api('POST', '/controls/recent', scope)
                    receipts = recent.get('receipts', [])
                    readable = await actions.channels(fresh=True) if receipts else {}
                    context['gene_receipts'] = grounded([r for r in receipts if r['channel_id'] in readable])
                    actions.sources.update(r['channel_id'] for r in context['gene_receipts'])
                    actions.music_context = current_music_context(context['gene_receipts'])
                    actions.music_receipts = context['gene_receipts']
                text = clean(text, 4000)
                context['fence'] = {'turn': {**scope, 'revision': context['revision'], 'source': source.model_dump(),
                                             'input': text, 'reply': '', 'model': context['model'],
                                             'effort': context['effort']},
                                    'actions': actions, 'shown': set(), 'began': began, 'started': started,
                                    'channels': channels,
                                    'settlements': settlements,
                                    'reread': reread if self.agent else None,
                                    'lore': lambda ctx: self.lore(ctx, guild_id, memory_query(ctx, ctx.get('recent', [])), channel_id if visibility == 'public' else '')}
                if self.agent and forgotten is not None:
                    # Why it can't go on, from their own erasures here: a "forget me" Fri took in counts at once,
                    # before Gene has it, so Gene's turn check can't see it. Asked after every wait (see chat_once).
                    # `read`: Gene's revision too, for a model request a tool makes of its own (see Actions.fenced).
                    context['fence']['erased'] = lambda read=False: self.agent.erasure(
                        user_id, forgotten, context['revision'] if read else None)
                    context['fence']['erased_now'] = lambda: self.agent.forgotten.get(user_id, 0) != forgotten
                if self.agent and visibility == 'private' and source.kind == 'discord_message':
                    async def gate():  # A DM's own gates: its author still a member, as Discord has it now, and DMs on.
                        if closed := await self.agent.dm_closed(user_id):
                            raise GateClosed(closed)
                    context['fence']['gate'] = gate  # Run with the other last checks (see chat_once).
                    context['fence']['dms'] = lambda: self.agent.config['support_dms']
                elif self.agent and source.kind == 'discord_message':
                    async def gate():
                        """A channel message's own gates: its author can still read the channel (fri #31), and
                        whether everyone can (fri #97), both from fetched overwrites and roles, not the cache.
                        A ping's own check read the channel already (see Invitation.access)."""
                        if invitation:
                            fetched = invitation.fetched
                        else:
                            member = await self.agent.member(user_id, fresh=True, guild_id=guild_id)
                            if not member or not (fetched := await self.agent.can_read(event, member)):
                                raise GateClosed('member changed')
                        if not server_wide(event.channel, fetched):
                            context['fence']['restricted'] = True  # For the rest of the turn (see audience).
                    context['fence']['gate'] = gate
                result = await self.chat_once(text, context)
                # A ping's last check before sending (Agent.reply_once) covers it and its image, and a tool
                # checks it again before acting, so nothing here repeats that.
                if conversation and (conversation.get('message_burst') or conversation.get('reply_target')):
                    from .fri_conversation import unchanged
                    if not await unchanged(self.agent, event, conversation):
                        raise commands.UserFeedbackCheckFailure(CONVERSATION_CHANGED)
                from .fri_images import require_current as require_current_images
                if not invitation:
                    await require_current_images(context, event)
                if guild_id != self.guild_id:
                    result.draft = None
                if actions and actions.private_evidence:
                    result.draft, result.notes = None, []
                if result.action:
                    if not actions or result.action['kind'] not in context['actions']:
                        raise commands.UserFeedbackCheckFailure('nah, that’s not available here.')
                    if await typing('action'):  # Checked before typing started: again, before the tool sees anything.
                        await as_read()
                        await self.api('POST', '/chat/turn/check', {**context['fence']['turn'], 'provenance': turn_provenance(
                            context, user_id, actions), **self.summary_generation(context)})
                    from .fri_runner import run
                    result, receipts, research = await run(self, actions, text, context, result)
                    result.shown = context['fence'].get('messages', set())  # A summary of the steps may still draw on them.
                    if actions.private_evidence:
                        result.draft, result.notes = None, []
                    if context.get('force_text_reply'):
                        from .fri_mentions import force_text
                        result = force_text(result)
                    if not invitation:  # A ping's is its last check before sending.
                        await require_current_images(context, event)
                    receipt = receipts[-1]
                    action_kind = receipt['kind']
                    from .fri_outcomes import unrecorded
                    try:
                        current = await self.api('POST', '/chat/context', scope)
                    except (commands.UserFeedbackCheckFailure, TimeoutError):
                        return ChatResult(reply=unrecorded(receipts, reason='I couldn’t recheck conversation access to show the details.'), status='completed')
                    if current['revision'] != context['revision'] or not await actions.valid(sending=True):
                        return ChatResult(reply=unrecorded(receipts, reason='Access or memory changed before I could safely show the details.'), status='completed')
                    fb = context['fence'].get('forgotten_baseline')  # Only past the revision check: a concurrent erasure still fails closed.
                    result.notes = []
                    diagnosis = next((found for r in reversed(receipts) if (found := r if r['kind'] == 'gene_diagnose'
                                      else r.get('gene_result', r).get('diagnostic'))), {})
                    from .fri_web import attributed_reply
                    # It replaces the whole reply, so only where the turn has nothing else to report.
                    alone = sum(r['kind'] != 'web_refine' for r in receipts) == 1
                    sourced_reply = alone and attributed_reply(result, receipt, actions, text, (actions.pending or {}).get('request_text', ''))
                    # An action's proposal used to be discarded here. Keep the checked diagnosis
                    # as a real preview unless the controller accepted it for automatic verification.
                    proposal, result.draft = diagnosis.get('proposed_request', ''), None
                    if len(proposal) >= 5 and not actions.private_evidence:
                        # Shown in the preview and submitted as Fri's words, so its post links follow the reply's
                        # rule, against what the diagnosis read (fri #207). It must still be a draft the controller
                        # takes, or the reply is unreadable.
                        proposal = link_posts(proposal, {'action_result': diagnosis}, empty='')
                        if not submittable(proposal):
                            return ChatResult(reply=unrecorded(receipts, reason='Fri received an unreadable reply.'),
                                              status='completed', forgotten_baseline=fb)
                        result.draft = proposal
                    if research or receipt.get('sources'):
                        from .fri_web import cite_reply
                        # Dropping a citation can join what's around it into a post link: the reply's filter runs
                        # again, against what the reply was written from (fri #222).
                        result.reply = link_posts(sourced_reply or cite_reply(result.reply, research or receipt,
                            include_sources=action_kind == 'web_sources', allow_inline_links=action_kind != 'image_search'),
                            {**context, 'action_result': receipt, 'action_results': receipts})
                    if action_kind == 'image_search' and receipt.get('image_status') == 'prepared':
                        result.media = actions.image_share.prepared
                    stored, private = result.reply, private_read([r for r in receipts if not (  # Its own channel's read shows no more.
                        visibility == 'public' and not (invitation and invitation.outside) and r.get('kind') == 'read_recent' and r.get('channel_id') == str(channel_id))])
                    crossed, recalled = linked_elsewhere(context, source), summarized_elsewhere(context)
                    if private and not (result.clarification or result.settings_preview or result.post_preview):
                        # Other channels' messages, archives and reports never become saved chat text.
                        checked_channel = receipt.get('channel_id', '')
                        stored = f'Earlier check: {action_kind}' + (f' in channel {checked_channel}' if checked_channel else '')
                        stored += '. Fetch current evidence for follow-up details; no findings are retained here.'
                    elif crossed and not (result.clarification or result.settings_preview or result.post_preview):
                        stored = LINKED
                    elif recalled and not (result.clarification and actions.private_evidence or
                                           result.settings_preview or result.post_preview):
                        # Only the harness's fixed question (private evidence) derives nothing; a model-written
                        # clarification can carry the summary, so its saved and pending copies go neutral too.
                        stored = SUMMARIZED
                        if result.clarification:
                            result.clarification = {**result.clarification, 'question': SUMMARIZED_QUESTION}
                    try:  # A fixed harness question over referenced evidence derives nothing from it.
                        provenance = ([] if result.clarification and actions.private_evidence
                                      else turn_provenance(context, user_id, actions))
                    except commands.UserFeedbackCheckFailure:
                        return ChatResult(reply=unrecorded(receipts), status='completed', forgotten_baseline=fb)
                    result.turn = {**scope, 'revision': context['revision'], 'source': source.model_dump(),
                        'input': (clean(event.content, 4000) or text) if result.clarification or context.get('message_burst') else text,
                        'reply': stored, 'model': result.model or context['model'],
                        'effort': result.effort or context['effort'], 'notes': [],
                        'web_receipt': research, 'clarification': result.clarification,
                        'burst': context.get('message_burst', []),
                        'allow_closing': result.allow_closing and not bool(result.draft or result.settings_preview or
                                                                         result.post_preview or result.clarification),
                        'provenance': provenance, 'verbatim': stored == result.reply, **self.summary_generation(context),
                        **({'audience': audience(context)} if context.get('audience') else {})}
                    if len(result.turn['provenance']) > MAX_PROVENANCE:
                        return ChatResult(reply=unrecorded(receipts, reason='too many people were in that context to '
                                                           'track safely.'), status='completed', forgotten_baseline=fb)
                    try:
                        result.turn.update(self.drawn_on(context))
                    except commands.UserFeedbackCheckFailure:
                        return ChatResult(reply=unrecorded(receipts, reason='that drew on too many messages to track '
                                                           'safely.'), status='completed', forgotten_baseline=fb)
                    if context.get('unattributed_reference'):
                        result.turn.update(reply=UNATTRIBUTED, verbatim=False)
                    elif not private and not crossed and not recalled:
                        result.echo = self.echo(scope, context, result.turn['provenance'], stored,
                                                draws_on_summary(result.turn), carried(context))
                    await looked(result)
                    try:  # The save's privacy fence, applied before anything is shown.
                        await self.echoes_standing(context)
                        await self.api('POST', '/chat/turn/check', result.turn)
                        self.still_open(context)
                    except commands.UserFeedbackCheckFailure:
                        return ChatResult(reply=unrecorded(receipts), status='completed', forgotten_baseline=fb)
                    result.read_actions = actions
                    result.forgotten_baseline = fb  # A forget tool's own erasure (see Agent.reply_once).
                    return result
                if context.get('gene_receipts') and not await actions.valid(outage=True, sending=True):
                    raise commands.UserFeedbackCheckFailure('my access changed mid-check. ask again.')
                result = self.stage_turn(scope, source, text, context, result, actions=actions)
                await looked(result)
                # The save's privacy fence runs before delivery; the save itself waits for delivery.
                await self.echoes_standing(context)
                await self.api('POST', '/chat/turn/check', result.turn)
                self.still_open(context)
                result.read_actions = actions
                return result
        finally:
            self.busy.discard(user_id)

    def stage_turn(self, scope, source, text, context, result, *, model=None, actions=None, derived=True):
        """Prepare the turn record; record_turn saves it only after Discord accepts the delivery."""
        if context.get('force_text_reply'):
            from .fri_mentions import force_text
            result = force_text(result)
        if context.get('message_burst'):
            text = context['message_burst'][-1]['text']
        # Referenced members' words may shape the reply. It is kept with provenance so their
        # erasure reaches it, but never becomes this member's personal notes or a request draft.
        if context.get('reply_target') or context.get('invited_context'):
            result.draft, result.notes = None, []
        provenance = turn_provenance(context, scope['user_id'], actions) if derived else []
        if len(provenance) > MAX_PROVENANCE:  # Never drop dependencies; refuse instead.
            raise commands.UserFeedbackCheckFailure('too many people were in that context for me to keep track '
                                                    'of safely. ask again in a bit.')
        reply, unattributed = result.reply, derived and context.get('unattributed_reference')
        crossed = derived and linked_elsewhere(context, source)
        recalled = derived and summarized_elsewhere(context)
        if unattributed:  # A referenced Fri message whose sources are unknown is never retained.
            reply, result.notes = UNATTRIBUTED, []
        elif crossed:
            reply = LINKED
        elif recalled:
            reply = SUMMARIZED
        result.turn = {**scope, 'revision': context['revision'], 'source': source.model_dump(), 'input': text,
            'reply': reply, 'response_kind': result.response_kind, 'reaction': result.reaction,
            'allow_closing': result.allow_closing, 'burst': context.get('message_burst', []),
            'model': model or result.model or context['model'], 'effort': '' if model else result.effort or context['effort'],
            'notes': result.notes, 'input_tokens': 0 if model else result.counters.get('input_tokens'),
            'output_tokens': 0 if model else result.counters.get('output_tokens'), 'provenance': provenance,
            'verbatim': result.response_kind == 'reply' and reply == result.reply,
            **(self.summary_generation(context) if derived else {}),
            **self.drawn_on(context, derived),
            **({'audience': audience(context)} if context.get('audience') else {})}
        if derived and result.response_kind == 'reply' and not unattributed and not crossed and not recalled:
            result.echo = self.echo(scope, context, provenance, reply, draws_on_summary(result.turn), carried(context))
        return result

    async def echoes_standing(self, context):
        """Before delivery: Fri's own earlier replies the request carried that drew on a member's summary are still
        held as said. One Gene retired since, as that summary went, may be what the answer repeats (fri #187)."""
        fence = context.get('fence')
        guild = ((fence or {}).get('turn') or {}).get('guild_id')
        if self.agent and context.get('recent') and await self.agent.retired(context['recent'], guild,
                                                                             turn=self.agent.rechecks(fence)):
            raise commands.UserFeedbackCheckFailure(CONVERSATION_CHANGED)

    def shaped(self, context, guild_id, summarized, text='', channel_id=''):
        """A chat context as read, as a request uses it: other channels' only while everyone can read them, and Fri's
        own summary of the member (`summarized`: their private chat, or a channel everyone can read) where it may show."""
        if self.profiles:
            context['elsewhere'] = self.elsewhere(context.get('elsewhere', []), guild_id)
            if self.summaries:  # Fri's own summary of the member: their private chats and readable channels only.
                context['member_summary'] = self.member_summary(context.get('member_summary'), guild_id, summarized)
        else:
            context['elsewhere'] = []
        return self.lore(context, guild_id, text, channel_id)

    def lore(self, context, guild_id, text, channel_id=''):
        """Server lore and Fri's self-model, from channels still open to all, ranked from the rows as read (kept in `lore_pool`)."""
        saved, pool = self.agent.saved_turns if self.agent else None, context.setdefault('lore_pool', {})
        for key in ('server_lore', 'self_model'):
            rows = [r for r in pool.setdefault(key, context.pop(key, None) or []) if saved and not saved.closed() and self.readable('public:'+r['channel_id'], guild_id)
                    and not saved.withheld(r['source_ids'])]
            context.pop(key, None)
            lore = key == 'server_lore'  # Lore must share a word; the self-model is ever-present, so it falls back to the newest.
            if ranked := rank_memory(rows, text, 3 if lore else 5, min_overlap=lore, channel_id=str(channel_id)):
                context[key] = ranked
        return context

    def still_open(self, context):
        """Before delivery: every other channel whose words reached the model is still one everyone can read."""
        for conversation in (context.get('fence') or {}).get('shown', ()):
            if not server_wide(self.get_channel(int(conversation.split(':', 1)[1]))):
                raise commands.UserFeedbackCheckFailure(CLOSED)

    def readable(self, conversation, guild_id):
        """The channel of a public conversation in this server, if everyone in it can still read it."""
        kind, _, channel_id = str(conversation).partition(':')
        channel = self.get_channel(int(channel_id)) if kind == 'public' and channel_id.isdigit() else None
        if (channel is None or getattr(getattr(channel, 'guild', None), 'id', None) != int(guild_id)
                or not server_wide(channel)):
            return None  # Gone, moved, or restricted since: what was said there stays there.
        return channel

    def elsewhere(self, rows, guild_id):
        """What the member said lately in other channels that everyone in this server can still read."""
        kept = []
        for row in rows:
            channel = self.readable(row.get('conversation_id', ''), guild_id)
            if channel is not None:
                kept.append({**row, 'channel': '#'+channel.name, 'minutes_ago': max(0, int((time.time()-row['at'])//60))})
        return kept

    def member_summary(self, summary, guild_id, shown):
        """Fri's own summary of the member where it may show, while every channel it came from is still readable.
        From a controller offering summary generations, only with one a turn can carry (see summary_generation). Only
        from one that rechecks kept summaries against what they drew on (fri #349): otherwise one may hold a message
        deleted where Fri never heard of it. Nor before this process's first recheck claim, which holds every summary
        back until it's read again (see fri_member_summary.recheck): one deleted while Fri was down may be among them."""
        if not summaries_usable(self):
            return None
        if not summary or not shown or not all(self.readable(origin, guild_id) for origin in summary.get('origins', [])):
            return None
        if not (type(summary.get('generation')) is int and summary['generation'] >= 0):
            return None
        return summary

    def summary_generation(self, context, also=()):
        """What a turn's checks and save carry for Fri's summary of the member its model request had (gene #91): that
        summary's generation, from the same /chat/context response. A withdrawal dropping the summary since moves it,
        so the controller refuses the turn and its reply is withheld. The first one a request carried (see chat_once),
        else the summary the next request is about to carry, for the check right before it. Nothing when no summary
        reached the model, or from a controller without summary generations."""
        fence = context.get('fence') or {}
        generation = fence.get('summary_generation', (context.get('member_summary') or {}).get('generation'))
        carried = {'summary_generation': generation} if type(generation) is int else {}
        depends = set(fence.get('summary_dependencies', ())) | set(also)  # `also`: a check's prospective ones.
        if depends:  # See depend.
            carried['summary_dependencies'] = [{'user_id': user, 'generation': number} for user, number in sorted(depends)]
        return carried

    def dependencies(self, context):
        """The summaries Fri's earlier replies in this context drew on: an echo in the channel's view (as Gene answered
        its recheck), a reply of Fri's the member answered (see resolve_references), or one of the member's own saved
        exchanges, as a controller offering saved-dependencies names them (fri #216), as (user, generation) pairs.
        Nothing from a controller without summary dependencies, or for an ordinary turn."""
        fence = context.get('fence')
        if fence is None:
            return set()
        known = getattr(fence.get('rechecks'), 'summaries', {})
        carried = [item for row in context.get('recent', []) for item in known.get(row.get('id'), ())]
        carried += context.get('reference_summaries', [])
        # A saved turn whose summaries no controller writes leaves the request (see SavedTurns.withhold): it names
        # nothing here, and never raises before then (fri #387 item 3).
        carried += [item for turn in context.get('turns', []) if not unreadable(turn)
                    for item in turn.get('summaries') or ()]
        return {(str(item['user_id']), int(item['generation'])) for item in carried}

    def standing(self, context):
        """A copy of the context holding only what the next request could still carry of the live view and the member's
        saved history, as chat_once leaves them before it: rows not taken back and as the view holds them now, and
        exchanges not withheld. What a check counts dependencies on before its request (fri #217)."""
        if not self.agent:
            return context
        where = (((context.get('fence') or {}).get('turn') or {}).get('conversation_id', ''))
        live = self.agent.versions(int(where[7:]) if where.startswith('public:') and where[7:].isdigit() else None)
        rows = [row for row in context.get('recent', []) if self.agent.current(row, live) and (row.get(
            'gene_error') or not str(row.get('id', '')).isdigit() or int(row['id']) not in self.agent.unsent)]
        gone = self.agent.saved_turns.withheld(held(context))
        return {**context, 'recent': rows, 'turns': [turn for turn in context.get('turns', []) if not exchange(turn) & gone]}

    def depend(self, context):
        """After a request succeeds: the turn depends on the summaries what it
        carries drew on, from here to its save, so Gene refuses it once one goes, and retires its saved reply then, and
        its echo is rechecked like theirs (fri #193). One that dropped out before the request (deleted meanwhile, say)
        doesn't count. Kept with the fence, which tool steps share: an earlier request's still count."""
        if context.get('fence'):
            # Tool follow-ups share the fence.
            answers = context['fence'].setdefault('carried_answers', set())
            for turn in context.get('turns', []):
                answer = turn.get('answer_id')
                if isinstance(answer, str) and re.fullmatch(r'(?:[0-9]{1,25}|turn:[0-9a-f]{32})', answer) and turn.get('reply'):
                    answers.add(answer)
        if found := self.dependencies(context):
            context['fence'].setdefault('summary_dependencies', set()).update(found)

    def drawn_on(self, context, derived=True):
        """For a controller offering withdrawal-sources: the messages the turn's model requests carried besides its own
        (see chat_once), so a withdrawal of one retires its saved reply, or refuses it before then (gene #141). An empty
        list where they carried nothing else, or for a reply Fri made itself (not derived), as the controller's default
        is: said, so this Fri knows the reply drew on nothing (see SavedTurns.kept; fri #382's round 1, S1). Never
        dropped to fit: too many refuse it, as too many people do. Nothing for an older controller."""
        answers = ({'carried_answers': sorted((context.get('fence') or {}).get('carried_answers', ()))
                    if derived else []})
        if not derived:
            return {**answers, 'drew_on': []}
        if not context.get('fence'):
            return {}
        own = {str((context['fence'].get('turn') or {}).get('source', {}).get('id', '')),
               *(str(row['source']['id']) for row in context.get('message_burst', []))}
        ids = sorted(set(carried(context))-own, key=int)
        if len(ids) > MAX_DRAWN:
            raise commands.UserFeedbackCheckFailure('that drew on too many messages for me to keep track of safely. '
                                                    'ask again in a bit.')
        return {**answers, 'drew_on': ids}

    async def memory_overview(self, scope, context, private):
        """Everything for the member's own eyes in private; in public, only what that channel can see. Neither shows
        what a request couldn't now: a note a withdrawal still on its way holds, or the summary then (fri #215)."""
        escape = discord.utils.escape_markdown
        turns = self.agent.saved_turns if self.agent else None
        screening = turns is not None and turns.withholding()
        if private:
            state = await self.api('POST', '/chat/memory/notes', profiled(self, scope, screening))
            # Again once read: a withdrawal may have started, or failed, meanwhile (fri #224 r2). Then nothing waits
            # between the screen and the reply it shapes.
            if turns is not None and turns.withholding():
                if not screening:
                    state = await self.api('POST', '/chat/memory/notes', profiled(self, scope, True))
                state = turns.screen(context, state, scope['user_id'])
            enabled, rows = state['enabled'], state['entries']
            # As a request would use it, with nothing awaited from here to the answer (Sol round 1 of #354).
            summary = escape(state['summary']['text']) if state.get('summary') and summaries_usable(self) else None
        else:
            if screening:
                turns.screen(context, member=scope['user_id'])
            profile, summary = context['personal_memory'], context.get('member_summary')
            enabled, rows = profile['enabled'], profile['notes']
            # Its words stay out of a public channel; that it exists may show where it would itself.
            summary = bool(self.member_summary(summary, scope['guild_id'], self.readable(
                scope['conversation_id'], scope['guild_id']) is not None))
        groups = {}
        for row in rows:
            where = note_place(self.get_channel, row['scope'], scope['conversation_id'], public=not private)
            groups.setdefault(where, []).append(escape(row['evidence']))
        return describe_profile(enabled, list(groups.items()), private, summary)

    async def resolve_references(self, scope, context):
        """Replace Fri-authored reply targets with the members those replies drew on."""
        own = [row['source']['id'] for row in context.get('reply_target', [])
               if row['source'].get('user_id') == str(getattr(self.user, 'id', ''))]
        if not own:
            return
        try:
            found = (await self.api('POST', '/chat/messages/sources',
                                    {'guild_id': scope['guild_id'], 'message_ids': own}))['messages']
        except commands.UserFeedbackCheckFailure:
            found = {}
        unresolved = {mid for mid in own if mid not in found or not found[mid]['verbatim']}
        if unresolved.difference(found):
            # Patch notes Fri posted are its own words, drawing on no member. Only an id Gene doesn't know,
            # in the channel the record names: a reply Gene dropped (an erasure, say) is never stood in for.
            notes, where = self.posted_notes(), {row['source']['id']: row['source'].get('channel_id')
                                                 for row in context['reply_target']}
            unresolved = {mid for mid in unresolved if mid in found or mid not in notes or notes[mid] != where[mid]}
        if unresolved:
            # Fail closed before inference: the model never sees text whose sources erased or were never
            # attributable, and nothing derived is retained. A copy keeps the integrity checks intact.
            context['unattributed_reference'] = True
            context['reply_target'] = [{**row, 'text': UNAVAILABLE} if row['source']['id'] in unresolved else row
                                       for row in context['reply_target']]
        context['reference_provenance'] = [item for mid in own for item in found.get(mid, {}).get('provenance', [])]
        # And the summaries a shown one drew on, which the turn then depends on (see depend). Never what the model reads.
        context['reference_summaries'] = [item for mid in own if mid not in unresolved
                                          for item in found.get(mid, {}).get('summaries', [])]

    def posted_notes(self):
        """Message id -> channel id of every patch-notes part Discord confirmed, in #fri-chat or the owner's DM.
        A damaged record names none, so those posts stay unavailable."""
        from .fri_patch_notes import NotesRefused, load
        posted = {}
        for name in ('patch-notes-server.json', 'patch-notes.json'):
            try:
                state = load(self.data/name)
            except NotesRefused:
                continue
            posted.update((part['message_id'], part['channel_id']) for entry in state['versions'].values()
                          for part in entry['parts'] if 'message_id' in part)
        return posted

    @staticmethod
    def echo(scope, context, provenance, reply, summarized=False, drew_on=()):
        """Fri's delivered public reply for the shared channel view, tagged with whose words shaped it. summarized:
        its turn carries a summary generation, so Gene retires it if that summary goes (see Agent.retired). drew_on:
        the messages its turn carried, so it leaves the view once one is taken back (see Agent.withdrawn_from)."""
        if not scope['conversation_id'].startswith('public:') or not context.get('personal_memory', {}).get('enabled', True):
            return None
        return {'text': reply, 'provenance': provenance + [{'user_id': str(scope['user_id']),
                                                            'revision': context['revision']}],
                **({'summarized': True} if summarized else {}), 'drew_on': sorted(drew_on)}

    async def record_turn(self, result, sent=None, still=None):
        """Save a staged turn once delivered. Delivery is the evidence Fri actually said it. `still()`, awaited: whether
        the turn still stands, for the first-memory notice's edit, which sends the reply's words again (fri #375's
        round 1, B2). Without one, Gene's check of the turn."""
        payload, result.turn = result.turn, None
        if not payload:
            return None
        staged = payload
        if isinstance(getattr(sent, 'id', None), int) and payload.get('response_kind', 'reply') == 'reply':
            payload = {**payload, 'reply_message_id': str(sent.id)}  # Later references resolve to its sources.
            delivered = getattr(sent, 'content', None)
            if payload.get('verbatim') and isinstance(delivered, str) and delivered != payload['reply']:
                payload['reply'] = clean(delivered, 3500)  # E.g. an attachment fallback replaced the answer.
        if payload.get('audience') == 'server' and not server_wide(
                self.get_channel(int(payload['conversation_id'].split(':', 1)[1]))):
            payload = {**payload, 'audience': 'conversation'}  # Closed while Fri replied: it stays where it was said.
        began = time.time(), time.monotonic()
        # A "forget me" before the answer comes erased it: nothing of it is recorded then (see SavedTurns.kept).
        erasure = self.agent.saved_turns.erasure(payload.get('user_id')) if self.agent else None
        # Its saved context drew on what can't be told: so can't what it drew on, wherever it's read (fri #383 item 1).
        unknown = bool((getattr(result, 'dependencies', None) or {}).get('unknown'))
        tracker = self.agent.saved_turns if self.agent and not payload.get('mention_grant') else None
        token = object()
        if tracker:
            sources = [payload.get('source') or {}, *(row.get('source') or {} for row in payload.get('burst') or ())]
            ids = {int(row['id']) for row in sources if row.get('kind') == 'discord_message'
                   and str(row.get('id', '')).isdigit()}
            scope = {key: str(payload.get(key) or '') for key in ('guild_id', 'channel_id', 'conversation_id', 'user_id')}
            tracker.inflight[token] = (ids, scope, payload.get('revision'))
        try:
            saved = await self.api('POST', '/chat/turn', payload)
        except (commands.UserFeedbackCheckFailure, ControllerRejected, TimeoutError) as exc:
            LOG.warning('Delivered turn was not recorded: %s', type(exc).__name__)  # Includes privacy changes mid-reply.
            if isinstance(exc, (TimeoutError, ControllerUnavailable)) and self.agent:  # A lost reply, not a refusal:
                self.agent.saved_turns.kept(payload, None, began, erasure, unknown)  # it may have landed all the same.
            return None
        finally:
            if tracker:
                tracker.inflight.pop(token, None)
        if self.agent:  # So its messages taken back later take it with them (fri #129).
            self.agent.saved_turns.kept(payload, saved, began, erasure, unknown)
            schedule_reflect(self, payload, saved)
        if saved.get('first_memory') and sent is not None and payload.get('response_kind', 'reply') == 'reply':
            notice = self.first_memory(saved)
            content = (sent.content or '')+notice
            # As the panel's redisplay (see chat_interaction): only while the turn stands, nothing awaited after.
            if not await (still or (lambda: self.stands(staged)))():
                LOG.info('First-memory notice left out: the turn moved')
                return saved
            try:
                if len(content.encode('utf-16-le'))//2 <= 2000:
                    await sent.edit(content=content)
                else:  # No room left in a long reply: say it on its own rather than lose it.
                    await sent.reply(self.first_alone(saved), allowed_mentions=NO_MENTIONS)
            except discord.HTTPException:
                LOG.info('First-memory notice was not added')
        return saved

    async def stands(self, turn):
        """Gene's check of a whole turn, for a caller with nothing of its own to hold it to: True while it stands."""
        try:
            await self.api('POST', '/chat/turn/check', turn)
        except commands.UserFeedbackCheckFailure:
            return False
        return True

    @staticmethod
    def mention_cooldown(admission):
        minutes = max(1, int((admission.get('until', time.time())-time.time()+59)//60))
        return ChatResult(reply=(f'bro im cooked rn, gotta recharge my social battery and save daniel’s ai wallet lol. '
                                f'back in about {minutes} mins') if admission.get('notice') else '', status='cooldown')

    async def invited_talk(self, invitation, text, typing=None, forgotten=None):
        """Outside the ambient scope, one ping has only conversation and public research. `forgotten`: the author's
        erasures here as it came in (see talk), else as the ping counted them."""
        from .fri_context import addressed_content
        from .fri_images import attach, image_context, own_links
        from .fri_mentions import force_text
        event, user = invitation.event, invitation.event.author.id
        started = time.monotonic()
        forgotten = invitation.forgotten if forgotten is None else forgotten
        expected = addressed_content(event.content, self.user.id) or 'hey'
        if text != expected or not 1 <= len(text) <= 4000:
            raise commands.UserFeedbackCheckFailure('that’s either empty or a novel. keep it between 1 and 4000 characters.')
        # Match the raw live event first; only minimized text may reach a model or tool.
        text = clean(text, 4000)
        if user in self.busy:
            raise ReplyInProgress()
        self.busy.add(user)
        try:
            async with self.chat_slots:
                admission = await invitation.admit()
                if not admission['allowed']:
                    return self.mention_cooldown(admission)
                await (typing or noop)('admitted')
                scope = invitation.granted_scope()
                context = attributed(await self.api('POST', '/chat/context', scope))
                context.pop('server_lore', None), context.pop('self_model', None)  # Outside, never shown (see ready); not even their sources count.
                await invitation.collect()
                context.update(invitation.context())
                context.update(source=discord_source(event).evidence(), requests_enabled=False,
                               requester_is_owner=user == self.owner_id,
                               speaker={'user_id': str(user), 'display_name': clean(event.author.display_name, 80)})
                actions = Actions(self.agent, user, event.channel.id, True)
                actions.invitation, actions.event, actions.scope = invitation, event, scope
                actions.revision = context['revision']
                actions.web_research = context.get('web_research', [])
                actions.message, actions.model, actions.effort = clean(text, 4000), context['model'], context['effort']
                actions.private_evidence = True

                def erased(read=False):
                    """Their erasures here since the ping came in, after its own check, which holds the rest of their
                    privacy to the grant (fri #284). `read`: Gene's revision too, as a tool's own request reads it."""
                    return self.agent.erasure(user, forgotten, invitation.revision if read else None)
                actions.erasure_check = erased
                context['actions'] = await actions.available()
                await attach(context, event, text, source=invitation.image, invitation=invitation)
                await own_links(context, event, invitation=invitation)  # The ping's own card, before the nearby posts' pictures.
                await invitation.look(context)  # Up front: an outside ping has no read to decide on.
                actions.image_context = image_context(context)
                # See chat_once. What a Fri answer it reads drew on counts as shown: a delete of it withholds the reply.
                context['fence'] = {'invitation': invitation, 'shown': set(), 'messages': set(invitation.carried),
                                    'erased': erased, 'started': started}
                result = await self.chat_once(text, context)
                research = None
                if result.action:
                    if result.action['kind'] not in context['actions']:
                        raise commands.UserFeedbackCheckFailure('nah, that’s not available here.')
                    await (typing or noop)('action')
                    from .fri_runner import run
                    result, receipts, research = await run(self, actions, text, context, result)
                    receipt = research or receipts[-1]
                    if receipt.get('sources'):
                        from .fri_web import attributed_reply, cite_reply
                        sourced_reply = attributed_reply(result, receipts[-1], actions, text)
                        result.reply = link_posts(sourced_reply or cite_reply(result.reply, receipt,  # Filtered again, as in talk (fri #222).
                            include_sources=receipts[-1]['kind'] == 'web_sources',
                            allow_inline_links=receipts[-1]['kind'] != 'image_search'),
                            {**context, 'action_result': receipts[-1], 'action_results': receipts})
                result = force_text(result)
                result.draft, result.notes = None, []
                # Its last check before sending (Agent.reply_once) covers it and its image.
                # The controller stores only a neutral placeholder for outside invitations.
                result.turn = {**scope, 'revision': context['revision'],
                    'input': text, 'reply': result.reply, 'source': invitation.source,
                    'model': result.model or context['model'], 'effort': result.effort or context['effort'], 'notes': [],
                    'burst': [], 'clarification': None,
                    'response_kind': 'reply', 'reaction': None, 'allow_closing': False,
                    'input_tokens': result.counters.get('input_tokens'), 'output_tokens': result.counters.get('output_tokens'),
                    'web_receipt': research}
                return result
        finally:
            self.busy.discard(user)

    async def chat_interaction(self, interaction, text):
        if memory_intent(text) == 'show':
            from .fri_memory_panel import show
            await show(self, interaction)
            return
        # The author's baseline as it comes in, as a DM's (see Agent.receive): their erasures here before anything
        # waits, then their privacy revision once the panel is answered. Their turn is held to both, its research and
        # image looks too (fri #288). A memory control isn't: it always hears how it went.
        user = interaction.user.id
        held = self.agent is not None and memory_intent(text) not in ('disable', 'enable')
        forgotten = self.agent.forgotten.get(user, 0) if held else None
        # Everyone's erasures here as it comes in too: the reply may carry other members' words (its provenance), and
        # Gene's check of the turn can't see a "forget me" of theirs Fri took in and hasn't sent on (fri #301).
        baselines = {str(member): count for member, count in self.agent.forgotten.items()} if held else {}
        began = time.time()  # A message the turn carries taken back after this is held back (fri #306).
        deleted_after = time.monotonic()  # Deletions are timed so (see Agent.unsend).
        await defer_panel(interaction)
        await reply(self, interaction, 'Thinking…', view=HomeView(self, user))
        try:
            revision = await self.agent.revision(user) if held else None
            # Submitted before they last turned memory off, and read only once it's on again (say, during the edit
            # above): what they said then is kept nowhere, so it isn't answered, as a DM isn't (fri #331, #337). An
            # erasure after this read moves their revision, which the turn is held to from here (see talk).
            if held and before_erasure(interaction.id, getattr(revision, 'erased_at', 0)):
                raise AuthorErased()
            result = await self.talk(interaction.guild_id, interaction.channel_id, user, text, 'private',
                                     interaction.user.display_name, event=interaction, revision=revision,
                                     forgotten=forgotten)
            # Last before it's shown, with nothing to wait on: their erasures here since it came in, and those of
            # everyone it drew on (fri #301). talk() ends on Gene's check of the whole turn, everyone it drew on and
            # their own revision (held to the one above), so a read here would reopen that fence for them alone (fri
            # #290's round 1).
            fence = result.turn  # The whole turn, kept apart: saving it clears result.turn (see record_turn).
            authors = {str(user), *(str(row['user_id']) for row in (fence or {}).get('provenance') or [])}
            carried = {int(i) for i in getattr(result, 'shown', ()) or () if str(i).isdigit()}  # See chat_once.

            def taken_back():
                """A message the model's requests carried (the live view, what it quoted or read, saved history) deleted
                or edited, or its saved exchange withdrawn, here since the turn began: its withdrawal may still be on
                its way to Gene, which accepts the turn until it lands (fri #306), as Agent.reply_once's changed()."""
                agent = self.agent
                since = {int(i) for i, at in agent.withdrawn.items() if at >= began and i.isdigit()}
                since |= {i for i, at in agent.revised.items() if at >= began}
                since |= {int(i) for i, at in agent.saved_turns.marked.items() if at >= began and i.isdigit()}
                # Or a channel's withdrawal accepted past the read the reply came from (Sol round 3 of #372).
                if (agent.unsent.keys() | since) & carried or agent.channel_withdrawals.moved(result.channels):
                    return True
                # Or one what its saved context drew on may be (fri #332): see SavedTurns.taken_since.
                since |= {i for i, at in agent.unsent.items() if at >= deleted_after}
                return agent.saved_turns.taken_since(getattr(result, 'dependencies', None), since, user)

            def unmoved():
                if not held:
                    return
                now = {str(member): count for member, count in self.agent.forgotten.items()}
                if any(now.get(member, 0) != baselines.get(member, 0) for member in authors) or taken_back():
                    raise AuthorErased()
            unmoved()

            async def standing(quiet=False):
                """Once the panel's lock is taken, right before an edit that carries this turn's words: their erasures
                here, then Gene's check of the whole turn again, everyone it drew on and their own revision, then their
                erasures here once more, with nothing awaited after that before the edit (fri #293). The first-memory
                edit after the save is held to the same turn. Moved, nothing is shown: the turn stops, or with `quiet`,
                that edit is just left out."""
                try:
                    unmoved()
                    if held and fence:
                        await self.api('POST', '/chat/turn/check', fence)
                        unmoved()  # A "forget me" taken in while Gene answered.
                except (AuthorErased, commands.UserFeedbackCheckFailure):
                    if quiet:
                        return False
                    raise
                return True
            view = (DraftView(self, interaction.user.id, result.draft, fence=result.turn,
                              baselines=baselines if held else None) if result.draft
                    else HomeView(self, interaction.user.id))
            if result.settings_preview:
                from .fri_agent import BehaviorPreview
                view = BehaviorPreview(self.agent, **result.settings_preview)
                view.still = lambda: standing(quiet=True)  # Every later page too, inside its lock (fri #303).
                await reply(self, interaction, fallback(result.steps, view.content), attachments=[], view=view, verbatim=True, still=standing)
            else:
                await reply(self, interaction, embed=card('Fri', result.reply), view=view, still=standing)
            # A newer panel interaction can supersede this one; record only what was displayed.
            saved = (await self.record_turn(result) if sessions(self).displayed(interaction) and not (
                held and self.agent.channel_withdrawals.moved(result.channels)) else None)
            if saved and saved.get('first_memory') and not result.settings_preview:
                await reply(self, interaction, embed=card('Fri', result.reply+self.first_memory(saved)), view=view,
                            still=lambda: standing(quiet=True))
        except (AuthorErased, GateClosed):  # Nothing of it shown or saved, and nothing said why.
            await reply(self, interaction, PANEL_SKIPPED, view=HomeView(self, user))
        except commands.UserFeedbackCheckFailure as exc:
            await reply(self, interaction, str(exc), view=HomeView(self, interaction.user.id))
        await self.waiting_notices.clear(interaction.user.id)

    async def on_ready(self):
        if self.agent:
            self.agent.channel_withdrawals.swept = 0
        if self.agent and self.profiles:
            channels = [self.get_channel(int(c)) for c in self.agent.state.get('channels', []) if str(c).isdigit()]
            LOG.info('Member profiles: %d of %d configured channels are readable by everyone',
                     sum(server_wide(c) for c in channels), len(channels))

    # With no message cache, Discord's deletes and edits arrive only as raw events.
    async def on_raw_message_delete(self, payload):
        if self.agent:
            self.agent.unsend(payload.channel_id, [payload.message_id], self.agent.saved_in(payload))

    async def on_raw_bulk_message_delete(self, payload):
        if self.agent:
            self.agent.unsend(payload.channel_id, payload.message_ids, self.agent.saved_in(payload))

    # A channel or thread deleted takes every message in it, with no event for each (fri #358): what was saved from it
    # goes by the channel. discord.py sends a thread event for each thread under it that the cache holds; the
    # controller knows the others from the turns saved in them. A permission change withdraws nothing.
    async def on_guild_channel_delete(self, channel):
        if self.agent and channel.guild:
            self.agent.channel_withdrawals.withdraw(channel.guild.id, channel.id)

    async def on_raw_thread_delete(self, payload):
        if self.agent:
            self.agent.channel_withdrawals.withdraw(payload.guild_id, payload.thread_id)

    async def on_raw_message_edit(self, payload):
        if self.agent:
            self.agent.edit(payload.channel_id, payload.message, self.agent.saved_in(payload))

    async def on_message(self, message):
        try:
            await self.agent.handle(message)
        except (commands.UserFeedbackCheckFailure, discord.HTTPException) as exc:
            LOG.warning('Fri interaction could not complete: %s', type(exc).__name__)

    async def subscription_notice(self):
        """One owner DM per refused sign-in, counting a usable token in between as the end of one."""
        try:
            refused = self.chat.subscription.refused
            if refused is not None and refused != self.noticed_refusal:
                owner = self.get_user(self.owner_id) or await self.fetch_user(self.owner_id)
                channel = await owner.create_dm()  # Opened here, so a failure to open it retries next tick.
                self.noticed_refusal = refused  # At most once: a send whose response was lost isn't repeated.
                await channel.send(SIGN_IN_NOTICE, allowed_mentions=NO_MENTIONS)
            day = time.strftime('%Y-%m-%d', time.gmtime())
            notice = self.data / 'claude-notice.json'  # The UTC day the owner last heard Claude is skipped.
            try:
                noticed = json.loads(notice.read_text()).get('day')
            except (OSError, ValueError, AttributeError):
                noticed = None
            if (latch := self.chat.latched()) and noticed != day:  # Once a day while Claude is skipped, restarts too.
                owner = self.get_user(self.owner_id) or await self.fetch_user(self.owner_id)
                channel = await owner.create_dm()
                private_json(notice, {'day': day})
                await channel.send(CLAUDE_NOTICES[latch['reason']], allowed_mentions=NO_MENTIONS)
        except Exception as exc:  # A failed lookup retries next tick; a failed send waits for the next refusal.
            LOG.warning('Owner sign-in notice not sent: %s', type(exc).__name__)

    @tasks.loop(seconds=15)
    async def owner_reviews(self):
        # Its own task: a rate-limited DM sleeps out Discord's retry_after, which must not hold up reviews or usage.
        if self.sign_in_notice is None or self.sign_in_notice.done():
            self.sign_in_notice = asyncio.create_task(self.subscription_notice())
        # Separate, so one undeliverable usage receipt can't hold back owner notifications.
        try:
            await self.flush_usage()
        except Exception as exc:  # Like the heartbeat, a bad tick never ends the loop.
            LOG.warning('Usage delivery pending: %s', type(exc).__name__)
        try:
            await notify_owner(self)
        except Exception as exc:
            LOG.warning('Owner notification pending: %s', type(exc).__name__)

    @owner_reviews.before_loop
    async def before_reviews(self):
        await self.wait_until_ready()

    async def keep_watch(self):
        # Its own task: a stuck heartbeat or owner DM can't hide an outage. Not a tasks.loop, which schedules
        # by the wall clock: a clock set back an hour mid-pass would stall it an hour. asyncio sleeps on the
        # event loop's monotonic clock.
        from .fri_watch import INTERVAL
        await self.before_watch()
        clock = asyncio.get_running_loop()
        while True:
            started = clock.time()
            try:
                await self.watch()
            except Exception as exc:  # A watchdog that stops on one odd error watches nothing.
                LOG.warning('Gene watch pass failed: %s', type(exc).__name__)
            await asyncio.sleep(max(0, started+INTERVAL-clock.time()))

    async def watch(self):
        # Reads stay an interval apart across startup's wait, the first pass and restarts; a pending DM
        # still goes out on every pass.
        await self.watcher.check(observe=self.watcher.due(slack=15))

    async def before_watch(self):
        # No wait for the gateway: the watch reads and DMs over HTTP, as it does during startup's wait.
        await asyncio.sleep(self.watcher.wait())  # Not a pass early, which would skip its read and wait a whole one more.

    @tasks.loop(seconds=10)
    async def health(self):
        guild = self.get_guild(self.guild_id)
        budget = {'admission': 'disabled'}
        if self.jpcall_engine is not None:
            try:
                budget = self.jpcall_engine.budget_status()
            except Exception:
                budget = {'admission': 'blocked', 'ledger_state': 'unreadable',
                          'remaining_usd': None, 'open_reservations': None}
        private_json(self.data / 'fri-health.json', {'at': time.time(),
            'rotating_status': self.agent.presence.receipt if self.agent and self.agent.presence else None,
            'meme_attention': self.agent.memes.status() if self.agent and self.agent.memes else None,
            'agent_heartbeat': {'running': self.agent.heartbeat.is_running(), 'failed': self.agent.heartbeat.failed(),
                'started': self.agent.heartbeat_started, 'finished': self.agent.heartbeat_finished,
                'status': self.agent.heartbeat_status, 'stages': self.agent.stages,
                'current': self.agent.heartbeat_current} if self.agent else None,
            'withdrawals': self.agent.saved_turns.status() if self.agent else None,
            'channel_withdrawals': self.agent.channel_withdrawals.status() if self.agent else None,
            'rejected_usage': len(list((self.data / 'usage' / 'rejected').glob('*.json'))),
            'claude_skipped': self.chat.latched(),  # After a billing or auth failover: why and until when.
            'guild_connected': bool(self.is_ready() and guild and not guild.unavailable),
            'jpcall_budget': budget,
            'sha': os.getenv('FRI_RELEASE_SHA', 'development'), 'guild_id': self.guild_id,
            'presence': str(self._connection._status)})

    @health.before_loop
    async def before_health(self):
        await self.wait_until_ready()

    async def close(self):
        try:
            try:
                if self.jpcall_calls is not None:
                    await self.jpcall_calls.close()
            finally:
                try:
                    if self.jpcall_engine is not None:
                        await self.jpcall_engine.close()
                finally:
                    if self.jpcall_calls is not None:
                        await self.jpcall_calls.flush_events()
        finally:
            if self.agent:
                self.agent.close()
            self.health.cancel()
            self.owner_reviews.cancel()
            if self.watching:
                self.watching.cancel()
            if self.sign_in_notice:
                self.sign_in_notice.cancel()
            await sessions(self).close_all()
            if self.session:
                await self.session.close()
            try:
                await super().close()  # The gateway first, so no event handler calls a stopped controller.
            finally:
                if self.controller:
                    await self.controller.stop()


def main():
    from .logging import configure, install_secret_filter
    install_secret_filter()
    configure()
    from .fri_instance import instance_lock
    with instance_lock(os.getenv('FRI_DATA', '/data')):
        # Use asyncio.run's Ctrl-C path so cleanup can still await in-flight call tasks.
        previous = signal.signal(signal.SIGTERM, lambda *_: signal.raise_signal(signal.SIGINT))
        try:
            Fri().run(os.environ['DISCORD_TOKEN'], log_handler=None)  # configure() already set up logging.
        finally:
            signal.signal(signal.SIGTERM, previous)


if __name__ == '__main__':
    main()
