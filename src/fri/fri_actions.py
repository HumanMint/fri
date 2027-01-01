"""Bounded conversational tools. Discord text never selects authority or scope."""

import asyncio
import contextlib
import datetime as dt
import json
import re
import time
from uuid import uuid4

import discord

from . import feedback as commands
from .agent.tools import TOOLS
from .fri_agent_model import ATTENTION, DIAGNOSIS, routing_enabled
from .fri_context import discord_source
from .fri_errors import (
    UNREACHABLE,
    AuthorErased,
    ControllerRejected,
    ControllerUnavailable,
    GateClosed,
    TurnUnreachable,
)
from .fri_fixes_own import counted
from .fri_history_search import HistorySearch, valid_action
from .fri_images import details, image_context, look, lookable, media, started_a_thread
from .fri_memes import carried, reacted
from .fri_scope import with_roles
from .fri_turn_withdrawal import exchange
from .fri_web import lookup
from .fri_workspace import taken_back
from .gene_controls import arguments, own_words
from .privacy import clean
from .state.fri_pending import Clarification, completion, research_query
from .state.web_policy import public_query

LOOKUPS = 3  # Web lookups one message can use, refinements included.
TOO_MANY = {'blocked': 'Three lookups per message is the limit. Use what they found, or ask for the rest in a new message.'}
CATCH_UP_MESSAGES, CATCH_UP_SECONDS = 100, 12 * 3600
CATCH_UP_CHARS = 20000  # Serialized rows, so emoji-heavy chat can't blow up the prompt.
RETURN_SECONDS = 5 * 60  # The speaker's own recent messages ("yo", "back") are part of coming back.
MAX_THREADS = 6  # Active public threads a read can pick from, most recently active first.
PINS = 20  # Pinned posts a pins read shows, newest pinned first, any age.
PINS_AGAIN = 50  # One page when a pins read is checked again, so a new pin can't push one out.
PINNED = ('The channel\'s pinned posts, newest pinned first, up to twenty of any age: when they ask '
          'what\'s pinned or say something is in the pins.')
CATCH_UP = ('Only when the speaker asks what they missed: other members\' text in that channel since '
            'the speaker\'s last message there, up to 100 messages or 12 hours. No images.')


def posts_in(channel):
    """A channel with posts of its own to read: a forum or a category only holds threads or channels."""
    return callable(getattr(channel, 'history', None))

NOT_STARTED = {'accepted': False, 'reason': 'Nothing started. A maintainer has to look at this.'}  # A fault in Fri itself.


class Actions:
    def __init__(self, agent, user, channel, public):
        self.agent, self.fri = agent, agent.fri
        self.user, self.channel, self.public = user, channel, public
        self.guild = self.fri.guild_id
        self.owner = user == self.fri.owner_id and not public
        self.sources, self.revisions, self.overview = set(), {}, None
        self.message, self.model, self.effort = '', '', ''
        self.turn = uuid4().hex  # Tells this turn's Gene commands from a replay of its message.
        self.event, self.scope, self.revision = None, {}, 0
        self.web_research = []
        self.settings_version = None
        self.private_evidence = False
        self.pending = None
        self.conversation = {}
        self.research = None
        self.earlier = None  # The speaker's earlier exchange a lookup searches (see said_earlier), rechecked at its fence.
        self.search_count = 0
        self.executed = 0  # Steps this turn has run, to keep an own-DM search a fresh turn's only one.
        self.heard, self.other_tool = [], False  # The volume lines of this turn's last look at Gene; whether a tool but Gene's ran.
        self.image_context = {}
        self.media_allowed = False
        self.invitation, self.ambient = None, False
        self.turn_context = None
        # The author's erasures since their message came in, for a turn whose fence isn't in turn_context (an outside
        # ping, see Fri.invited_talk): called like the fence's own (see Fri.talk).
        self.erasure_check = None
        self.reads = []  # What each read showed, and the history window that finds it again.
        from .fri_image_share import ImageShare
        self.image_share = ImageShare(self)
        self.history = HistorySearch(self)
        self.live, self.dm = {}, False  # This call's fresh channels and DM mode, for the tool being run (see execute).

    def observe(self, scope, user, revision):
        # Keep the first revision read this turn: a later read must not relabel earlier evidence,
        # so valid() still notices the change before anything is delivered.
        self.revisions.setdefault((scope, user), revision)

    def summarized(self):
        """The generation of Fri's summary of the member that the turn's model request had, or None (see
        Fri.summary_generation): only once it reached the model."""
        fence = (self.turn_context or {}).get('fence') or {}
        generation = fence.get('summary_generation')
        return generation if type(generation) is int and 'turn' in fence else None

    def depends(self):
        """The summaries the turn's requests carried through Fri's earlier replies (see Fri.depend), for its steps and
        writes: only once they reached the model (fri #216)."""
        fence = (self.turn_context or {}).get('fence') or {}
        if 'turn' not in fence:
            return []
        return [{'user_id': user, 'generation': number}
                for user, number in sorted(fence.get('summary_dependencies', ()))]

    async def summary_unchanged(self):
        """Before every step: the summary the model chose it with is still the controller's (fri #171), and so is each
        one it depends on, which a turn may do without a summary of its own (fri #216). Typing usually started before
        the model ran, so the check before a tool (see Fri.talk) can't be relied on for this."""
        carried = self.summary_generation()
        if not carried:
            return
        from .fri import turn_provenance
        fence = self.turn_context['fence']
        await self.fri.api('POST', '/chat/turn/check', {**fence['turn'], 'provenance': turn_provenance(
            self.turn_context, self.user, self), **carried})

    def summary_generation(self):
        """For a write of the model's words: that generation, which the controller refuses inside the write once it has
        moved (fri #171), and the summaries the turn depends on, refused the same way and kept with what's written, so
        it goes when one does (fri #216)."""
        generation, depends = self.summarized(), self.depends()
        written = {} if generation is None else {
            'summary_generation': generation}
        return {**written, **({'summary_dependencies': depends} if depends else {})}

    def derived(self):
        """Other members' words are in this turn's context, so they could reach a write."""
        from .fri import turn_provenance
        if self.turn_context is None:
            return False
        try:
            return bool(turn_provenance(self.turn_context, self.user, self))
        except commands.UserFeedbackCheckFailure:
            return True  # Someone's privacy changed mid-turn; the reply itself will be refused.

    def burst_permission(self, action):
        rows = self.conversation.get('message_burst', [])
        if not self.event or len(rows) < 2:
            return None
        from .state.fri_conversation import burst_continuation
        return burst_continuation(rows[-2], discord_source(self.event), clean(self.event.content, 4000),
            action.get('action'), action.get('argument'), self.revision,
            str(getattr(getattr(self.fri, 'user', None), 'id', '')))

    def said_earlier(self, query):
        """The speaker's own earlier exchange here (the controller's saved turns hold only theirs) that query is an exact
        public excerpt of, unless Fri knows it taken back: never Fri's reply or a mention's invitation. See still_said,
        and the controller checks it again before the search."""
        if not self.looks_again():
            return None
        return next((turn for turn in (self.turn_context or {}).get('turns', []) if public_query(query, turn.get(
            'input', '')) and str((turn.get('source') or {}).get('id', '')).isdigit() and not self.taken_back(
            exchange(turn))), None)

    def looks_again(self):
        return not self.invitation

    def taken_back(self, ids):
        """Whether Fri knows one of these messages edited or deleted, its withdrawal not yet taken by the controller
        included, or can't tell (saved context held back)."""
        ids = {str(i) for i in ids if str(i).isdigit()}
        return bool(self.agent.saved_turns.closed() or ids & self.agent.withdrawn.keys()
                    or any(int(i) in self.agent.unsent for i in ids) or self.agent.saved_turns.withheld(ids))

    async def still_said(self, turn, query):
        """Whether the earlier message is still there as the speaker wrote it, holding query (as pending_unchanged)."""
        source = turn['source']
        if source.get('kind') != 'discord_message':
            return True  # A /fri panel interaction can't be edited or deleted.
        channel = getattr(self.event, 'channel', None)
        if channel is None or source.get('channel_id') != str(channel.id):
            return False
        try:
            original = await channel.fetch_message(int(source['id']))
        except discord.HTTPException:
            return False
        return (original.author.id == self.user and not original.webhook_id
                and public_query(query, clean(original.content, 4000)))

    def no_topic(self):
        mine = ' or in their own recent messages here' if self.looks_again() else ''
        return {'blocked': f'No public topic in this message{mine}. Ask briefly which topic they mean.'}

    async def pending_unchanged(self):
        if not self.pending or not self.event:
            return False
        source = self.pending['source']
        if (source['user_id'] != str(self.user) or source['channel_id'] != str(self.event.channel.id)
                or self.pending['revision'] != self.revision):
            return False
        context = await self.fri.api('POST', '/chat/context', self.scope)
        if context.get('revision') != self.revision or context.get('pending') != self.pending:
            return False
        original = await self.event.channel.fetch_message(int(source['id']))
        return (original.author.id == self.user and not original.webhook_id and
                clean(original.content, 4000) == self.pending['request_text'])

    async def channels(self, fresh=False, around=False, memes=True):
        """What this member can read through Fri: in public, this channel.

        around, for read_recent, adds active public threads, and in public the other channels Fri
        reads that everyone in the server could read anyway (server_wide). This channel's own
        threads and, in a thread, its parent and siblings have this channel's audience.
        around also adds the meme channels unless memes=False."""
        from .fri_scope import PUBLIC_THREADS, server_wide

        member = await self.agent.member(self.user, fresh=fresh, guild_id=self.guild)
        if not member or not self.agent.config['enabled']:
            return {}
        memes_listed = self.agent.state.get('meme_channels', []) if around and memes else []
        listed = self.agent.state['history_channels'] + self.agent.state['channels']
        ids = [str(self.channel)] if self.public else list(dict.fromkeys(listed + [str(self.fri.workshop_id)]))
        home = self.fri.get_channel(int(self.channel)) if self.public and str(self.channel).isdigit() else None
        home = str(getattr(home, 'parent_id', None) or self.channel)
        if around and self.public:
            ids = list(dict.fromkeys(ids + [home] + listed))
        ids = list(dict.fromkeys(ids + memes_listed))  # Last, so the cap below cuts them first.
        result = {}
        def elsewhere(channel):  # Outside this channel's own audience, so it needs everyone's.
            return (around and self.public and str(channel.id) != str(self.channel) and
                    str(getattr(channel, 'parent_id', None) or channel.id) != home)

        def readable(channel):
            if (not channel or getattr(getattr(channel, 'guild', None), 'id', None) != self.guild or
                    (not self.agent.allowed(channel) and not {str(channel.id), str(getattr(channel, 'parent_id', None))}
                     & set(self.agent.state['history_channels'] + memes_listed)) or getattr(channel, 'nsfw', False) or
                    (isinstance(channel, discord.Thread) and (channel.is_private() or getattr(channel.parent, 'nsfw', True)))):
                return False
            if elsewhere(channel) and not server_wide(channel):
                return False
            permissions = channel.permissions_for(member)
            return permissions.view_channel and permissions.read_message_history
        for channel_id in ids[:10]:
            if channel_id.isdigit() and readable(channel := self.fri.get_channel(int(channel_id))):
                result[str(channel.id)] = channel
        if around:
            threads = []
            for channel in list(result.values()):
                found = getattr(channel, 'threads', None)  # Discord's cache of active threads.
                if not isinstance(channel, discord.Thread) and isinstance(found, list):
                    threads += [thread for thread in found if isinstance(thread, discord.Thread) and
                                thread.type in PUBLIC_THREADS and not thread.archived and str(thread.id) not in result]
            threads.sort(key=lambda thread: thread.last_message_id or thread.id, reverse=True)
            # A thread this turn already read stays listed when busier ones push it past the cap.
            kept = threads[:MAX_THREADS] + [thread for thread in threads[MAX_THREADS:] if str(thread.id) in self.sources]
            result.update((str(thread.id), thread) for thread in kept if readable(thread))
        if fresh and self.sources & result.keys():
            result = await self.recheck(result, member, elsewhere)
        return result

    async def recheck(self, channels, member, elsewhere=lambda channel: False):
        """Drop each channel this turn read from that `member` can't read now, judged from fetched
        overwrites and roles: the cached channel can lag a revoke (see Invitation.access). One read
        outside this channel's audience must also still keep nobody out."""
        from .fri_conversation import age_restricted
        from .fri_scope import server_wide

        read = sorted(self.sources & channels.keys())
        guild = channels[read[0]].guild  # channels() keeps only this server's channels
        try:
            roles = await guild.fetch_roles()
            for channel_id in read:
                channel = await guild.fetch_channel(int(channel_id))
                if isinstance(channel, discord.Thread) and channel.archived is True:  # Reads take active threads.
                    del channels[channel_id]
                    continue
                parent = await guild.fetch_channel(channel.parent_id) if isinstance(channel, discord.Thread) else channel
                parent = with_roles(parent, roles)
                permissions = parent.permissions_for(member)
                if (not (permissions.view_channel and permissions.read_message_history) or age_restricted(parent) or
                        (elsewhere(channels[channel_id]) and not server_wide(parent))):
                    del channels[channel_id]
        except discord.HTTPException:
            return {key: value for key, value in channels.items() if key not in self.sources}
        return channels

    async def available(self):
        """What this turn offers, each tool's offer in registration order (fri.agent.tools)."""
        from .agent.tools import Offering
        outside = bool(self.invitation and self.invitation.outside)
        if outside:
            if not await self.invitation.current():
                return {}
            order, channels = [name for name, spec in TOOLS.items() if spec.outside_allowed], {}
        else:
            channels = await self.channels()
            if not channels:
                if not self.history.dm_candidate() or self.history.pages or not await self.history.dm_offer():
                    return {}
                offer = await TOOLS['history_search'].offer(self, Offering({}, {}, {}))
                return {'history_search': offer} if offer else {}
            order = list(TOOLS)
        offering = Offering({}, channels, {})
        for name in order:
            if (offer := await TOOLS[name].offer(self, offering)) is not None:
                offering.offered[name] = offer
        actions = offering.offered
        if outside:
            return actions
        if self.private_evidence:
            for name, spec in TOOLS.items():
                if spec.persistent_write:
                    actions.pop(name, None)
            if 'clarify' in actions:
                goals = [goal for goal in actions['clarify']['goals'] if goal in ('play', 'volume')]
                if goals:
                    from .agent.tools.text import CLARIFY_PRIVATE
                    actions['clarify'] = {**actions['clarify'], 'goals': goals, 'description': CLARIFY_PRIVATE}
                else:
                    actions.pop('clarify')
        return actions

    def scoped_overview(self, overview, channels):
        # The owner still needs current channel access. Reports without a channel only describe failures.
        return {**overview,
            'reports': [r for r in overview['reports'] if not r.get('channel_id') or r['channel_id'] in channels],
            'summaries': [r for r in overview['summaries'] if r['channel_id'] in channels],
            'historical_notes': [r for r in overview.get('historical_notes', []) if r['channel_id'] in channels],
            'history_channels': [c for c in overview['history_channels'] if c in channels]}

    async def execute(self, action):
        kind = action.get('kind')
        # A DM search is the model's own pick (a blank channel), and only a fresh turn's first step; every other DM tool
        # stays as on any turn. The turn is reserved last (see below), so a refusal never leaves a request held.
        if self.history.dm_request is not None:
            return {'blocked': 'This private history request permits one search only.'}
        dm = kind == 'history_search' and not action.get('channel_id') and self.history.dm_candidate()
        if dm:
            if (self.executed or self.private_evidence or self.sources or self.revisions or self.overview
                    or self.reads or self.history.pages or self.search_count):
                return {'blocked': 'Ask for private DM history search in a fresh message.'}
            if not valid_action(action) or any(action[k] for k in ('channel_id', 'cursor', 'author', 'has')):
                return {'blocked': 'This private history search is unavailable.'}
            if not await self.history.dm_bound():
                return {'blocked': 'This private history request changed or is unavailable.'}
        if self.invitation:
            await self.invitation.require_current()
            if self.invitation.outside:
                return await self.invited_web(action)
        if self.private_evidence and getattr(TOOLS.get(action.get('kind')), 'persistent_write', False):
            return {'blocked': 'Read member evidence cannot be copied into a persistent draft, post or setting. '
                    'Provide the request in a fresh message.'}
        if self.conversation and (self.conversation.get('message_burst') or self.conversation.get('reply_target')):
            from .fri_conversation import unchanged
            if not await unchanged(self.agent, self.event, self.conversation):
                return {'blocked': 'The conversation evidence changed. Send a fresh request.'}
        from .fri_images import require_current
        await require_current(self.image_context, self.event)  # Fresh: the conversation check above awaited.
        channels = {} if dm else await self.channels(fresh=True, around=kind == 'read_recent')
        if not channels and not dm:
            return {'blocked': 'No approved channels are currently readable.'}
        await self.summary_unchanged()  # After those waits; a write sends the generation too, for its own wait.
        fence = (self.turn_context or {}).get('fence') or {}
        if fence.get('erased') and await fence['erased']():  # And their own erasures here, after them (fri #265).
            raise AuthorErased()
        if fence.get('dms') and not fence['dms']():  # And a DM's switch, as before the model request.
            raise GateClosed('dms off')
        spec = TOOLS.get(kind)
        if self.history.pages and not getattr(spec, 'read_only_after_history', False):
            return {'blocked': 'Archive evidence cannot authorize another action. Ask for that action in a fresh message.'}
        if spec is None or spec.execute is None:
            return {'blocked': 'That action is not available.'}
        self.live, self.dm = channels, dm
        self.executed += 1
        self.other_tool |= kind != 'gene_command'
        if dm:
            self.history.dm_reserve()
        return await spec.execute(self, action)

    async def preview_voice(self, action):
        if not self.owner or self.settings_version is None:
            return {'blocked': 'Voice settings are available only to the verified owner in private.'}
        notes = action.get('voice_notes')
        if not isinstance(notes, str) or not notes.strip() or len(notes) > 1500 or clean(notes, 1500) != notes:
            return {'blocked': 'Keep voice preferences within 1500 characters without secrets.'}
        state = await self.fri.api('GET', '/agent/state')
        if state['version'] != self.settings_version:
            self.agent.state = state
            return {'blocked': 'Settings changed while preparing this preview. Ask again for a fresh preview.'}
        return {'kind': 'preview_voice', 'settings_preview': {'changes': {'voice_notes': notes},
                'version': state['version']}}

    async def web_sources(self, action):
        matches = [r for r in self.web_research if not action.get('query') or r['query'] == action['query']]
        return {'kind': 'web_sources', **matches[0]} if matches else {'blocked': 'That search is no longer retained here. Ask for a fresh lookup.'}

    async def clarify(self, action):
        value = Clarification.model_validate({k: v for k, v in action.items() if k != 'kind'}).model_dump()
        if self.private_evidence:
            if value['goal'] not in ('play', 'volume') or value['topic']:
                return {'blocked': 'Read member evidence cannot be persisted in a clarification.'}
            original = await self.event.channel.fetch_message(self.event.id)
            if (original.author.id != self.user or original.webhook_id or original.content != self.event.content):
                return {'blocked': 'Your current request changed. Send a fresh complete request.'}
            value['question'] = ('what song do you want?' if value['goal'] == 'play'
                                 else 'what volume from 1 to 100?')
        if (value['goal'] == 'web' and public_query(value['topic'], self.message) or
                value['goal'] in ('play', 'volume') and not value['topic']):
            return {'clarification': value}
        return {'blocked': 'That question cannot extend an earlier command. Ask for a fresh complete request.'}

    async def web_refine(self, action):
        if self.search_count >= LOOKUPS:
            return TOO_MANY
        if (not self.agent.state.get('web_search_enabled') or not self.research or
                action.get('query') not in ('', self.research['query'])):
            return {'blocked': 'There is no current public lookup to refine.'}
        self.search_count += 1
        result, status = await self.lookup_public(self.research['query'], self.research)
        if status == 'completed' and result.get('answer') and result.get('sources'):
            result['query'] = self.research['query']
        return result

    async def web_search(self, action):
        if self.search_count >= LOOKUPS:
            return TOO_MANY
        query = research_query(action.get('query'), self.message, self.pending)
        earlier = None if query else self.said_earlier(action.get('query'))
        query = action.get('query') if earlier else query
        if not self.agent.state.get('web_search_enabled') or not query:
            return self.no_topic()
        if not public_query(query, self.message) and not earlier and not await self.pending_unchanged():
            return {'blocked': 'The earlier question changed. Ask briefly which topic they mean.'}
        if earlier:
            self.earlier = earlier  # Before any wait: fenced rechecks it right before the search.
            if not await self.still_said(earlier, query) or self.taken_back(exchange(earlier)):
                return self.no_topic()
        if not public_query(query, self.message):
            # Validate provenance before searching; a later command or timeout can
            # consume the pending question without losing the completed research.
            try:
                await self.fri.api('POST', '/chat/research/start', {**self.scope,
                    'revision': self.revision, 'source': discord_source(self.event).model_dump(),
                    'input': self.message, 'query': query})
            except ControllerRejected:
                if not earlier:
                    raise
                return self.no_topic()  # Taken back, or memory changed, since the context was read.
        self.search_count += 1
        result, status = await self.lookup_public(query)
        if status == 'completed' and result.get('answer') and result.get('sources'):
            result['query'] = query
            self.research = {k: result[k] for k in ('query', 'answer', 'sources', 'checked_at')}
        return result

    async def learning(self, action):
        kind, channels = action['kind'], self.live
        self.private_evidence = True
        if not self.owner:
            return {'blocked': 'Learning administration is available only to the verified owner in private.'}
        receipt = None
        if kind == 'run_learning':
            if not set(self.agent.state['history_channels']) <= set(channels):
                return {'blocked': 'Some configured learning channels are not currently readable.'}
            if self.agent.saved_turns.closed():  # Its batch couldn't be sent anyway (see Agent.learn, fri #335).
                # Why, as fri health says it, as far as it's known: not always an unreadable record (fri #361).
                from .fri_watch import held_for
                why = held_for(self.agent.saved_turns.status()['closed_for'])
                return {'blocked': 'Learning is paused while saved context is held back'
                                   + (': ' + ' and '.join(why) if why else '') + '. fri health says until when.'}
            claim = await self.fri.api('POST', '/agent/learning/request', self.agent.identity(self.user))
            if 'blocked' in claim:
                return claim
            receipt = await self.agent.learn(claim)
        overview = await self.fri.api('POST', '/agent/learning/overview', self.agent.identity(self.user))
        self.overview = self.scoped_overview(overview, channels)
        self.sources.update(self.overview['history_channels'])
        # A retained report can come from a channel that is no longer a learning channel.
        self.sources.update(row['channel_id'] for key in ('reports', 'summaries', 'historical_notes')
                            for row in self.overview[key] if row.get('channel_id'))
        return {'kind': kind, 'completion': receipt, 'evidence': self.overview}

    async def read_recent(self, action):
        from .fri_memory import before_removal
        channels, kind = self.live, 'read_recent'
        self.private_evidence = True
        channel_id = action.get('channel_id') or next(iter(channels))
        if channel_id not in channels:
            return {'blocked': 'That channel is outside this conversation’s readable scope.'}
        if not posts_in(channels[channel_id]):
            return {'blocked': 'That forum holds threads, not posts. Read one of its listed threads.'}
        catch_up = action.get('window') == 'since_my_last_message'
        pins = action.get('window') == 'pins'
        self.sources.add(channel_id)
        if self.invitation and not catch_up and not pins and channel_id == str(self.channel):
            return await self.invited_context(channel_id)
        channel = channels[channel_id]
        scope = getattr(channel, 'parent_id', None) or channel.id
        after = time.time()-min(7, self.agent.config['history_days'])*86400
        # A catch-up's window hangs off the request, so a slow model call can't move where they left.
        asked = time.time()
        if catch_up and isinstance(getattr(self.event, 'id', None), int):  # A message or a panel interaction.
            asked = discord.utils.snowflake_time(self.event.id).timestamp()
        if catch_up:
            after = max(after, asked-CATCH_UP_SECONDS)
        # Fri's own channel reads only what was said since Fri started there, pins included.
        floor = self.agent.state.get('started', time.time()) if channel.id == self.agent.dedicated else 0
        after = max(after, floor)
        options = {'limit': 20, 'after': dt.datetime.fromtimestamp(after, dt.timezone.utc), 'oldest_first': False}
        if catch_up:
            options['limit'] = CATCH_UP_MESSAGES
            if isinstance(getattr(self.event, 'id', None), int):
                options['before'] = discord.Object(id=self.event.id)
        # A catch-up stops at the speaker's last message before anyone else spoke. Messages
        # they sent just before asking, or that only bots answered, are them coming back, not leaving.
        returned, others, left, full = asked-RETURN_SECONDS, False, None, False
        records, scanned, shown, size, posts, newest = [], 0, {}, 0, [], 0
        notes = {} if catch_up else self.agent.ensure_memes().notes()  # Memes Fri reacted to lately.
        stale = []  # Notes on posts edited, or by members whose privacy changed, since Fri reacted.
        messages = [message async for message in (channel.pins(limit=PINS) if pins else channel.history(**options))]
        profiles = await self.agent.profiles(scope, [message.author.id for message in messages if not (
            message.author.bot or message.webhook_id)])
        for message in messages:
            scanned, newest = scanned+1, max(newest, message.id)
            if (message.author.bot or message.webhook_id or started_a_thread(message) or
                    (floor and message.created_at.timestamp() < floor)):
                continue
            user = message.author.id
            if catch_up and user == self.user:
                if others and message.created_at.timestamp() < returned:
                    left = message
                    break
                continue
            others = True
            carries = media(message)
            if not message.content.strip() and not carries:
                continue
            profile = profiles[str(user)]
            if not profile['enabled'] or before_removal(message.id, profile):
                continue
            if catch_up:  # Up to 100 rows, so drop the links and keep each line short.
                row = {'user_id': user, 'name': clean(message.author.display_name, 60),
                       'at': message.created_at.isoformat(timespec='minutes'), 'text': clean(message.content, 300)}
                if carries:
                    row['attachments'] = carries
                if getattr(message, 'pinned', None) is True:
                    row['pinned'] = True
                size += len(json.dumps(row))
                if size > CATCH_UP_CHARS:
                    full = True
                    break
                self.observe(scope, user, profile['revision'])
                shown[message.id] = (user, message.content, message.edited_at, carried(message))
                records.append(row)
                continue
            self.observe(scope, user, profile['revision'])
            shown[message.id] = (user, message.content, message.edited_at, carried(message))
            records.append({'source': message.jump_url, 'user_id': user, 'name': clean(message.author.display_name, 60),
                            'at': message.created_at.isoformat(), 'text': clean(message.content, 500), **details(message),
                            **reacted(notes, message, profile, stale)})
            if carries or lookable(message):  # A link card's picture can come without a kind (an article's).
                posts.append(message)
        if stale:
            self.agent.ensure_memes().drop(stale)
        result = {'kind': kind, 'channel_id': channel_id, 'channel_name': clean(channel.name, 60),
                  'scanned': scanned, 'messages': records if pins else list(reversed(records)),  # Pins: newest pinned first.
                  'lookback_floor': floor if pins else after,
                  'images_inspected': 0, 'personal_notes_saved': 0, **({'window': 'pins'} if pins else {})}
        # Asked to look around, Fri looks at the pictures too, as a member scrolling up would.
        if posts and self.media_allowed and self.turn_context is not None:
            result.update(await look(self.turn_context, posts))
            self.image_context = image_context(self.turn_context)
        if shown and pins:
            self.reads.append({'channel': channel, 'pins': PINS_AGAIN, 'shown': shown})
        elif shown:
            # The same window, ending at the newest post it scanned, so a later post can't push one out.
            self.reads.append({'channel': channel, 'options': {'before': discord.Object(id=newest+1), **options},
                               'shown': shown})
        if catch_up:
            result.update(window='since_my_last_message',
                your_last_message_at=left.created_at.isoformat(timespec='minutes') if left else None,
                stopped_at='your_last_message' if left else 'size_limit' if full else
                    'message_limit' if scanned >= CATCH_UP_MESSAGES else 'time_limit')
        return result

    async def reads_unchanged(self):
        """Every post a read showed still exists unedited, like an invitation's sources: one history
        refetch per read, before each model request and before delivery. A pin read's posts must
        also still be pinned."""
        try:
            for read in self.reads:
                shown, channel = read['shown'], read['channel']
                found = channel.pins(limit=read['pins']) if 'pins' in read else channel.history(**read['options'])
                latest = {message.id: (message.author.id, message.content, message.edited_at, carried(message))
                          async for message in found if message.id in shown}
                if latest != shown:
                    # One no longer listed may only be unpinned: taken back only if Discord says by its ID that it's
                    # deleted (fri #358).
                    await self.agent.deleted(channel, sorted(shown.keys()-latest.keys()), self.guild)
                    return False
        except discord.HTTPException:
            return False
        return True

    async def invited_context(self, channel_id):
        """An explicit configured-channel read introduces ephemeral evidence only now."""
        from .fri_images import attach
        invitation = self.invitation
        if self.turn_context is None or str(channel_id) != str(self.event.channel.id):
            return {'blocked': 'Nearby mention context stays in this exact message channel.'}
        await invitation.collect()
        context = self.turn_context
        context.update(invitation.context())
        await attach(context, self.event, self.message, source=invitation.image, invitation=invitation)
        looked = await invitation.look(context) if self.media_allowed else {}
        self.image_context = image_context(context)
        return {'kind': 'read_recent', 'channel_id': str(channel_id), 'messages': invitation.rows,
                'images_inspected': len(context.get('images', [])), 'personal_notes_saved': 0,
                'images_not_inspected': looked.get('images_not_inspected', 0)}

    def a_step(self, number):
        """Whether a volume is plain arithmetic on this turn's own look, so a reply to Fri can't bring in anyone's words."""
        return (len(self.heard) == 1 and not self.other_tool and not (self.turn_context or {}).get('invited_context')
                and all(row['source']['user_id'] == str(self.fri.user.id) for row in self.conversation.get('reply_target', []))
                and int(number) in (100, *(int(self.heard[0])+n for n in (-20, -10, 10, 20))))

    async def control(self, action, channels):
        verb, argument = action.get('action'), action.get('argument')
        try:
            arguments(verb, argument)
        except ValueError as exc:
            return {'blocked': str(exc)}
        burst = self.burst_permission(action)
        answered = not burst and bool(completion(self.pending, self.message, verb, argument,
            discord_source(self.event).model_dump(), str(self.guild), self.scope.get('conversation_id', ''), str(self.user),
            self.revision, str(getattr(getattr(self.fri, 'user', None), 'id', ''))))
        continued = bool(burst or answered)
        continuation_only = getattr(self, 'continuation_only', None)
        if continuation_only and (verb != continuation_only or not (continued or (argument and own_words(argument, self.message)))):
            return {'blocked': 'That music request expired or needs a fresh instruction. Ask me to play it with the song included.'}
        if continued and not burst and not await self.pending_unchanged():
            return {'blocked': 'The earlier music request changed. Ask again with the song included.'}
        # A command receipt outlives erasure and returns as context, so it may hold only the
        # member's own words. A 1-100 volume carries none of anyone's, except from read evidence.
        if argument and not continued and not own_words(argument, self.message) and not (verb == 'volume' and self.a_step(argument)) and (
                self.private_evidence or (verb == 'play' and self.derived())):
            return {'blocked': 'Name the song or volume in your own message; words from other people or earlier '
                    'context cannot be saved in a Gene command.'+(' For volume, 100 works, or 10 or 20 up or down from the volume just read.' if verb == 'volume' else '')}
        original = await self.event.channel.fetch_message(self.event.id)
        if original.author.id != self.user or original.webhook_id or original.content != self.event.content:
            return {'blocked': 'The original request changed. Send a fresh request.'}
        current = await self.fri.api('POST', '/chat/context', self.scope)
        if current['revision'] != self.revision:
            return {'blocked': 'The conversation was cleared before Gene could start.'}
        # A DM has no text destination of its own. Use the explicit utility channel,
        # never the development workshop or an arbitrary readable channel.
        target = str(self.channel)
        if not self.public:
            target = (await self.fri.controls_catalog()).get('dm_channel_id', '')
            if target not in channels:
                return {'blocked': 'The configured bot commands channel is not accessible. Ask there instead.'}
        self.sources.add(target)
        if taken_back(self):  # Last, after every wait: an edit during one may take it back.
            return {'blocked': 'The original request changed. Send a fresh request.'}
        submitted = await self.fri.api('POST', '/controls', {**self.scope, 'source': discord_source(self.event).model_dump(),
            'target_channel_id': target, 'request_text': clean(self.event.content, 4000),
            'action': verb, 'argument': argument, 'revision': self.revision, 'turn': self.turn,
            'continuation_id': (burst or self.pending)['source']['id'] if continued else '',
            'burst_origin': self.conversation['message_burst'][-2] if burst else None,
            'addressed_bot_id': str(getattr(getattr(self.fri, 'user', None), 'id', ''))})
        result, delays = None, iter((0.25, 0.5, 1.0))
        signals = getattr(getattr(self.fri, 'controller', None), 'signals', None)  # Embedded: woken as Red finishes.
        try:
            async with asyncio.timeout(120):
                with signals.watch(submitted['id']) if signals else contextlib.nullcontext() as woke:
                    while True:
                        if woke is None:
                            await asyncio.sleep(next(delays, 1.5))
                        else:
                            woke.clear()  # Before the look: a finish after it sets this again.
                        result = await self.fri.api('POST', '/controls/'+submitted['id']+'/result', self.scope)
                        if result.get('done'):
                            break
                        if woke is not None:
                            if signals.closing:
                                break  # Shutting down: don't park again on a command nothing will finish.
                            with contextlib.suppress(TimeoutError):
                                await asyncio.wait_for(woke.wait(), 5)
        except TimeoutError:
            pass  # Stop waiting, not the underlying Red operation; never resubmit automatically.
        if not result or not result.get('done'):
            result = {'uncertain': 'Gene has not confirmed completion. Check the player before retrying.'}
        if result.get('uncertain') and not getattr(self, 'operational', False):
            # The command-wait deadline must not cancel diagnosis and cause a second model run.
            result['diagnostic'] = await self.diagnose()
        if verb in ('now_playing', 'queue'):  # Gene's own line. A second one, forged in a title, leaves neither usable.
            self.heard = re.findall(r'^Volume: (\d{1,3}) \(', result.get('output', ''), re.M)
        return {'kind': 'gene_command', 'action': verb, **result}

    async def diagnose(self, bot='gene'):
        mine = bot == 'fri'
        channels = await self.channels(fresh=True)
        if not channels:
            return {'blocked': 'No approved channels are currently readable.'}
        original = await self.event.channel.fetch_message(self.event.id)
        if original.author.id != self.user or original.webhook_id or original.content != self.event.content:
            return {'blocked': 'The source message changed; ask again for a fresh check.'}
        current = await self.fri.api('POST', '/chat/context', self.scope)
        if current['revision'] != self.revision:
            return {'blocked': 'The conversation was cleared before diagnosis.'}
        try:
            health = {'stages': self.agent.stages, 'own_errors_today': counted()} if mine else await self.fri.api('POST', '/controls/health', self.scope)
            recent = {} if mine else await self.fri.api('POST', '/controls/recent', self.scope)
        except commands.UserFeedbackCheckFailure:
            return {'uncertain': 'The independent health check is unavailable; no repair has started.'}
        receipts = [r for r in recent.get('receipts', []) if r['channel_id'] in channels]
        self.sources.update(r['channel_id'] for r in receipts)
        repairs, about = [], {'bot': 'fri'} if mine else {}
        auto_available = self.agent.state.get('auto_repairs_enabled', False)
        if auto_available:
            try:
                repairs = (await self.fri.api('POST', '/repairs/recent', {**self.scope, **about}))['repairs']
            except commands.UserFeedbackCheckFailure:
                auto_available = False  # Preserve read-only diagnosis and its normal review preview.
        evidence = {'source_id': str(self.event.id), 'report': self.message, 'health': health, 'receipts': receipts,
                    'previous_repairs': repairs}
        # Both requests carry the member's report: each is fenced like a tool's own (fri #283), web lookups aside.
        async def moved():
            await self.fenced(web=False)
            return False
        gate, _, state = await self.agent.run('attention',
            f"Triage a current member report about {'Fri, this bot itself' if mine else 'Gene'}. "
            'Choose investigate for a reported failure, no reply, '
            'unconfirmed command, or unhealthy runtime that warrants diagnosis. Choose quiet for unrelated chat '
            'or a normal status question with healthy evidence. Do not diagnose or approve repairs. '
            'Use the supplied source_id.', evidence, ATTENTION, erased=moved)
        result = {'kind': 'gene_diagnose', **about, 'health': health, 'receipts': receipts, 'triage_status': state,
                  'previous_repairs': repairs, **({'repair': NOT_STARTED} if mine else {})}
        if state != 'completed' or gate.get('action') != 'investigate' or gate.get('source_id') != str(self.event.id):
            return result
        answered = []
        evidence_rules, scope_rules = (
            'Read-only diagnosis of a reported failure in Fri, this bot itself. Its stages and own errors name types and places '
            'only, and a restart clears them: none proves nothing. Never invent a root cause. ',
            "The fix is in Fri's own code. ") if mine else (
            'Read-only diagnosis of a reported Gene failure. Separate current heartbeat/poll evidence from dated '
            'receipts and the member report. A fresh heartbeat is not proof of audible playback or command success. '
            'A restart does not identify its cause; no process logs or shell are available. Never invent a root cause. ',
            'Feature jobs can edit only cogs/, '
            "tests/features/, docs/features/ and existing code for Gene's music controls and playback. ")
        diagnosis, _, state = await self.agent.run('investigation', evidence_rules +
            'Give a brief evidence-based assessment and, when useful, a self-contained proposed repair request; '
            'otherwise proposed_request="". No coding or repair has started. ' + scope_rules +
            'Flag infrastructure, dependencies and controller issues as maintainer '
            'work. An eligible existing-feature fault can be sent to independent verification; do not promise '
            'a fix or grant approval yourself. New features and protected changes need the owner. '
            'Write both parts so they stand alone: describe the behavior only, with no names, quotes, IDs or links. '
            'At most 2500 characters total.',
            evidence, DIAGNOSIS, model='gpt-6.2-sol', effort='high', erased=moved, answered=answered)
        model, effort = answered or ('gpt-6.2-sol', 'high')
        result.update(diagnosis_status=state, diagnosis_model=model, diagnosis_effort=effort)
        if state == 'completed':
            result.update(assessment=clean(diagnosis.get('summary', ''), 1500),
                          proposed_request=clean(diagnosis.get('proposed_request', ''), 4000))
            if result['proposed_request'] and auto_available:
                latest = await self.event.channel.fetch_message(self.event.id)
                if (not await self.valid() or latest.author.id != self.user or latest.webhook_id or
                        latest.content != self.event.content):
                    return {'blocked': 'Access or the report changed before repair verification.'}
                try:
                    result['repair'] = await self.fri.api('POST', '/repairs', {**self.scope, **about,
                        'source': discord_source(latest).model_dump(), 'revision': self.revision,
                        # Never the report itself: the coding worker reads this, and its work is public.
                        'body': clean(f"Assessment: {result['assessment']}\n\nProposed repair: {result['proposed_request']}", 5500)})
                except ControllerRejected as exc:
                    result['repair'] = {'accepted': False, 'reason': clean(str(exc), 500)}
                except commands.UserFeedbackCheckFailure:
                    result['repair'] = {'accepted': False, 'uncertain': 'The controller did not confirm whether verification was queued. Check current requests before resubmitting.'}
                if result['repair'].get('accepted') or result['repair'].get('uncertain'):
                    result['proposed_request'] = ''
        if mine:  # Never a request or its preview: those are built on Gene.
            result['proposed_request'] = ''
            if not (result['repair'].get('accepted') or result['repair'].get('uncertain')):
                result['repair'] = NOT_STARTED
        return result

    async def valid(self, *, outage=False, sending=False):
        """Fail closed if access or source privacy changed while the model was answering.

        With outage, a controller that can't be reached raises instead, so a caller with no receipt to
        keep gives the fixed outage notice rather than an access error. `sending`: only checks before
        delivery follow, and a ping's last one covers it and its image (see Fri.talk), so those two parts
        aren't repeated for a ping."""
        try:
            if self.invitation and not sending:
                if not await self.invitation.current():
                    return False
            if self.invitation and self.invitation.outside:
                return True
            if self.conversation and (self.conversation.get('message_burst') or self.conversation.get('reply_target')):
                from .fri_conversation import unchanged
                if not await unchanged(self.agent, self.event, self.conversation):
                    return False
            from .fri_images import unchanged
            if not (sending and self.invitation) and not await unchanged(self.image_context, self.event):
                return False
            if not await self.reads_unchanged():
                return False
            if self.history.dm_request is not None:
                if not await self.history.dm_valid():
                    return False
                if not (self.sources or self.revisions or self.overview or self.reads or self.history.evidence):
                    return True
            if self.history.evidence and not await self.history.valid(await self.channels(around=True)):
                return False
            # Access after those Discord waits, so a channel restricted during the refetches still counts.
            channels = await self.channels(fresh=True)
            if not channels or not (self.sources <= set(channels) or
                                    self.sources <= set(await self.channels(fresh=True, around=True))):
                return False
            for scope in dict.fromkeys(scope for scope, _ in self.revisions):
                read = [(str(user), revision) for (at, user), revision in self.revisions.items() if at == scope]
                profiles = await self.agent.profiles(scope, [user for user, _ in read])
                if any(not profiles[user]['enabled'] or profiles[user]['revision'] != revision for user, revision in read):
                    return False
            if self.overview is not None:
                latest = self.scoped_overview(await self.fri.api('POST', '/agent/learning/overview',
                    self.agent.identity(self.user)), channels)
                # A new report may arrive during inference; all evidence used must still exist unchanged.
                for key in ('reports', 'summaries', 'historical_notes'):
                    if any(row not in latest[key] for row in self.overview[key]):
                        return False
            return True
        except ControllerUnavailable:
            if outage:
                raise
            return False
        except (commands.UserFeedbackCheckFailure, discord.HTTPException, TimeoutError):
            return False

    async def fenced(self, *, web=True):
        """The turn's last checks before a model request a tool makes of its own (web research, an image search's
        looks, Gene diagnosis's), once signed in, so nothing waits between them and the request (fri #273, #283): a
        ping's own, then the author's erasures, Gene's revision read first and their erasures here after it (the turn's
        fence, or an outside ping's, fri #284). Then, with nothing to wait on, its switches and where it answers (fri
        #285, see closed). Moved, nothing is asked and the turn stops as at any of its checks. The controller
        unreachable is the turn's outage, not an uncertain tool result."""
        fence = (self.turn_context or {}).get('fence') or {}
        erased = fence.get('erased') or self.erasure_check
        try:
            if self.invitation:
                await self.invitation.require_current()
            reason = await erased(read=True) if erased else None
        except ControllerUnavailable:
            raise TurnUnreachable(UNREACHABLE) from None
        if reason == 'check failed: ControllerUnavailable':
            raise TurnUnreachable(UNREACHABLE)
        if reason:
            raise AuthorErased()
        if self.earlier and self.taken_back(exchange(self.earlier)):  # Its words would go out to the web.
            raise GateClosed('message deleted')
        if closed := self.closed(fence, web):
            raise GateClosed(closed)

    def closed(self, fence, web):
        """Which of a secondary request's gates is shut now, if any, read without waiting: Fri's switch, web lookups'
        for research and image looks (`web`), a DM's switch, and whether a channel turn's channel is still one Fri
        answers in. An outside ping answers where it is, in the main server, which no setting moves (see Invitation)."""
        if not self.agent.config['enabled']:
            return 'fri disabled'
        if web and not self.agent.state.get('web_search_enabled'):
            return 'web lookups off'
        if fence.get('dms') and not fence['dms']():
            return 'dms off'
        channel = getattr(self.event, 'channel', None)
        if (self.public and channel is not None and not (self.invitation and self.invitation.outside) and
                not self.agent.allowed(channel)):
            return 'channel not configured'
        return None

    async def lookup_public(self, query, previous=None):
        self.web_attribution = None
        if not routing_enabled(self.agent):
            options = {'previous': previous} if previous else {}
            result, counters, status = await lookup(self.fri.chat, query, self.model, self.effort,
                                                   ready=self.fenced, **options)
            await self.agent.record('web_search', self.model, self.effort, counters, status)
            self.web_attribution = getattr(result, 'attribution', None) if status == 'completed' else None
            return result, status

        async def ready():
            await self.fenced()
            return True

        options = await self.agent.analysis_options('web_search', ready=ready)
        try:
            result, _, status = await lookup(self.fri.chat, query, self.model, self.effort, previous=previous,
                                             **options)
        finally:
            self.fri.deliver_usage()
        self.web_attribution = getattr(result, 'attribution', None) if status == 'completed' else None
        return result, status

    async def invited_web(self, action):
        """Only public excerpts of this event can leave an outside invitation."""
        kind = action.get('kind')
        if kind == 'web_sources':
            return await self.web_sources(action)
        if not self.agent.state.get('web_search_enabled'):
            return {'blocked': 'Public lookup is currently disabled.'}
        if kind == 'web_search':
            query = research_query(action.get('query'), self.message)
            if self.search_count or not query:
                return {'blocked': 'Provide a short public question in this message; nearby chat cannot be sent to search.'}
            await self.fri.api('POST', '/chat/research/start', {**self.scope, 'revision': self.revision,
                'input': self.message, 'query': query})
            self.search_count = 1
            result, status = await self.lookup_public(query)
        elif kind == 'web_refine':
            if not self.research or self.search_count != 1 or action.get('query') not in ('', self.research['query']):
                return {'blocked': 'There is no current public lookup to refine.'}
            self.search_count = 2
            query = self.research['query']
            result, status = await self.lookup_public(query, self.research)
        else:
            return {'blocked': 'That action is unavailable in a one-message invitation.'}
        await self.invitation.require_current()
        if status == 'completed' and result.get('answer') and result.get('sources'):
            result['query'] = query
            self.research = {k: result[k] for k in ('query', 'answer', 'sources', 'checked_at')}
        return result
