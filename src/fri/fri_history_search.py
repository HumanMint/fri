"""Explicit, bounded archive retrieval. Search results never become personal memory."""

import asyncio
import datetime as dt
import os
import re
import time
import uuid

from .fri_errors import message_gone
from .privacy import clean

PAGE_SIZE = 10
MAX_PAGES = 2
MAX_RESULTS = 5
MAX_DAYS = 365
FIELDS = ('channel_id', 'query', 'author', 'after', 'before', 'has', 'cursor')
HAS = ('', 'image', 'video', 'file', 'link', 'sticker')  # Discord search's has: filter, or none.
HISTORY_ACTIONS = {'history_search': dict.fromkeys(FIELDS, str)}
READ_ONLY_AFTER_HISTORY = {'history_search', 'read_recent', 'learning_overview', 'web_sources',
                           'channel_capabilities', 'work_list', 'work_read'}


# Where it was said, after the verb: a channel (#name or its whole mention), here, this chat, server or thread,
# or a named one ("the cooking thread", but not "the minecraft server"). A place ends there or runs into a time
# ("in server documentation" names a document, not where it was said).
HERE = (r'(?:(?:in|on)\s+(?:#[\w-]+|<#\d+>)|in\s+here\b|(?:in|on)\s+(?:(?:this|the|that|our)\s+)?'
        r'(?:channel|chat|server|thread|gc|vc)|(?:in|on)\s+(?:this|the|that|our)\s+\w+\s+(?:channel|chat|thread|gc|vc))')
SOMEWHERE = r'(?:in|on)\s+a\s+(?:channel|chat|server|thread|gc|vc)'  # Some place, which a general fact names too.
DAY = r'(?:mon|tues|wednes|thurs|fri|satur|sun)day'
# When: a day or a part of one, a date, or a while ago. Each is a few words at most.
THEN = (r'(?:yesterday|earlier|last\s+(?:night|week|weekend|month|year|time)|this\s+(?:morning|afternoon|evening|week|weekend)'
        r'|the\s+other\s+(?:day|night)|(?:on\s+)?'+DAY+r'(?:\s+(?:morning|afternoon|evening|night))?|(?:on|over)\s+the\s+weekend'
        r'|(?:on\s+)?(?:\d{1,2}/\d{1,2}(?:/\d{2,4})?|\d{4}-\d{2}-\d{2}|the\s+\d{1,2}(?:st|nd|rd|th)'
        r'|(?:jan|feb|mar|apr|may|jun|jul|aug|sep|sept|oct|nov|dec)[a-z]{0,6}\.?\s+\d{1,2}(?:st|nd|rd|th)?)'
        r'|(?:(?:like|about|around)\s+)?(?:an?|\d{1,3}|(?:a\s+)?(?:few|couple(?:\s+of)?))\s+'
        r'(?:mins?|minutes?|hrs?|hours?|days?|weeks?|months?|years?|while|bit)\s+ago)\b')
END = r'\s*(?:$|[?.!,)]|(?:earlier|yesterday|today|tonight|before|last|again|pls|plz|please|lol|lmao|rn)\b)'
# What may follow the verb: nothing, a word like "earlier", or a place and a time in either order.
AFTER = (r'(?=\s*(?:$|[?.!,)]|(?:earlier|yesterday|today|tonight|before|last|here|there|again|pls|plz|please|lol|'
         r'lmao|rn)\b'
         r'|(?:'+HERE+'|'+SOMEWHERE+'|'+THEN+r')(?:\s+(?:'+HERE+'|'+SOMEWHERE+'|'+THEN+r'))?(?='+END+')))')
# Only this server's places and past times show a question is about the chat with no speaker named.
SAID_HERE = (r'(?=\s*(?:(?:earlier|yesterday|last)\b|(?:'+HERE+'|'+THEN+r')(?:\s+(?:'+HERE+'|'+THEN+r'))?(?='+END+')'
             r'|'+SOMEWHERE+r'\s+'+THEN+'(?='+END+')))')


def cues(*patterns):
    return tuple(re.compile(pattern, re.I | re.S) for pattern in patterns)


ARCHIVE = r'\b(?:history|archive|chat|messages?|logs?)\b'
SOUGHT = r'\b(?:what|which|who|when|where|find|search|look up)\b'
SAID = r'\b(?:said|recommended|mentioned|posted|talked|discussed|linked)\b'
# Archive vocabulary, a recall construction, or an explicit past cue: each run of cues in this order, anywhere.
RECALL = (
    cues(r'\b(?:search|find|look\s+(?:up|through|back)|check)\b', ARCHIVE),
    cues(r'\b(?:what|which|who|when|where)\b', r'\bdid\b', r'\b(?:say|recommend|mention|post|discuss|talk|link)\b'),
    cues(SOUGHT, SAID, r'\b(?:earlier|before|yesterday|last week|last month|last year|ago|history|chat|messages?|logs?)\b'),
    cues(SOUGHT, r'\b(?:earlier|yesterday|last week|last month|last year|history|chat|messages?|logs?)\b', SAID),
    cues(r'\b(?:search|find)\b', r'\b(?:before|last month|last week|last year|ago)\b'),
    # "find the meme kev posted": a post someone made, asked for by what it carries.
    cues(r'\b(?:find|search|look\s+up|dig\s+up|pull\s+up)\b',
         r'\b(?:memes?|pics?|pictures?|images?|photos?|screenshots?|gifs?|videos?|clips?|links?|files?)\b',
         # The verb ends the clause, as in recall; "a shared drive" uses it as an adjective.
         r'\b(?:posted|sent|shared|dropped|uploaded|linked)\b'+AFTER),
)
# Who said it, in "what was that song kev mentioned": a mention or a pronoun, or a name after the thing. A name
# doesn't follow a word that needs its noun ("the best laptop recommended", "the max bitrate sent"), and isn't an
# adverb or a word for a property ("the most commonly recommended laptop", "the file size shared"). The words are
# listed, not guessed from an ending: Felicity, Clement and Charity are names.
PERSON = r'(?:i|you|u|ya|yall|he|she|they|we|someone|somebody|anyone|anybody|everyone|everybody)\b'
NEEDS_NOUN = (r'(?:best|worst|top|max|maximum|min|minimum|average|avg|typical|standard|default|ideal|optimal|usual|'
              r'normal|daily|weekly|monthly|yearly|annual|total|overall|general|official|current|recommended|suggested|'
              r'right|correct|proper|exact|actual|main|common|popular|safe|good|great|better|new|old|first|next|'
              r'same|whole|full|free|minimal|basic|latest|newest|oldest|biggest|largest|smallest|fastest|slowest|'
              r'cheapest|easiest|hardest|highest|lowest|longest|shortest|safest|simplest|strongest|quickest|quietest|'
              r'lightest|cleanest|coolest|nicest|healthiest|warmest|loudest|smartest|greatest|finest)\s')
GRAMMAR = r'(?:\w+ly|most|more|least|between|and|or|of|for|with|in|on|to|by|than|as|being|been)\b'
PROPERTY = (r'(?:size|limit|rate|bitrate|speed|price|cost|fee|amount|number|count|value|setting|config|option|'
            r'mode|version|format|type|kind|style|model|brand|codec|driver|quality|length|width|height|depth|weight|'
            r'range|ratio|level|score|rating|grade|dose|dosage|intake|temp|temperature|time|date|age|distance|duration|'
            r'frequency|bandwidth|capacity|storage|memory|power|budget|wage|rule|policy|law|spec|method|way|'
            r'approach|step|process|technique|strategy|answer|source|reason|name|word|term|title|data|info|text|'
            r'content|file|software|app|tool|site|website|server|bot|system|program|device|package|library|plugin|'
            r'extension|command|key|port|password|account|gpu|cpu|laptop|phone|browser|monitor|keyboard|mouse|headset|'
            r'effect|point|tag|schedule|plan|requirement|feature|symptom|benefit|risk|ingredient|tip|idea|example|'
            r'resolution|configuration|information|documentation|attachment|quantity|density|position|dimension|'
            r'location|section|description|instruction|solution|suggestion|equipment|payment|treatment|permission|'
            r'security|compatibility|detail|pattern)(?:e?s)?\b')
WHO = r'(?:<@!?\d{1,25}>|'+PERSON+')'
NAME = r'(?!'+GRAMMAR+'|'+PROPERTY+r')\w+'
# Two-word properties whose first word isn't one itself: "the screen Resolution recommended" names no one.
COMPOUND = (r'(?:screen\s+(?:resolution|size)|(?:frame|sample|refresh|bit|heart|error|exchange|interest|tax)\s+rate|'
            r'font\s+size|word\s+count|(?:upload|download)\s+(?:limit|speed)|age\s+rating|response\s+time|'
            r'battery\s+life|shutter\s+speed|aspect\s+ratio|(?:video|audio)\s+(?:codec|bitrate|format|quality))\b')
# A name spelled as one, capitalized after a lowercase word, is a name even when it's also a listed property word,
# as a mention or a pronoun is ("the song Price mentioned"). Not after a property word, nor in a known compound
# ("the file Size shared", "the screen Resolution recommended"), nor in a title-cased question ("the Max File Size")
# (fri #239, item 2; Sol round 1 of #294).
SPELLED = r'(?!'+PROPERTY+r'\s|'+COMPOUND+r')(?-i:[a-z]\w*)\s+(?!'+GRAMMAR+r')(?-i:[A-Z][a-z]+)\b'
# A plural thing before a name, after "are", isn't an adjective or modifier that only ends in "s", which an
# adjective-and-noun phrase starts with ("the wireless routers recommended", "the chess openings recommended") (fri
# #239, item 1). Real plurals ending in "us" or "ss" stay: menus, emus, haikus, bass (Sol round 1 of #294).
ADJECTIVE = (r'(?:\w+(?:less|ous|ness)|glass|cross|gross|swiss|plus|chess|class|brass|boss|bus|status|bonus|campus|'
             r'virus|focus|gas)\b')
PLURAL = r'(?!'+ADJECTIVE+r')\w+s'
WHAT = r"\b(?:what(?:'s|’s|s)?|which)\s+"
THING = r'(?:that|the|those)\s+(?:\w+\s+){0,3}?'  # A few words, then the speaker, then the verb.
NAMED_VERB = r'\s+(?:said|mentioned|recommended|posted|linked|shared|sent|dropped)\b'
NAMED = re.compile('(?is)'+'|'.join((
    r'\bwho\s+(?:said|recommended|mentioned|posted|talked|discussed|linked)\b',
    # "what was that song kev mentioned": a thing someone said, named before the verb. The verb ends the clause,
    # as in recall: "doctor recommended dose" uses it as an adjective.
    WHAT+r'(?:(?:was|were|is)\s+)?'+THING+r'(?:\w+\s+'+WHO+r'|(?!'+NEEDS_NOUN+r')(?:\w+\s+'+NAME+'|'+SPELLED+'))'
    +NAMED_VERB+AFTER,
    # After "are" the thing is plural before a name ("the tracks mo recommended"), so "the design patterns
    # recommended" names no one.
    WHAT+r'are\s+'+THING+r'(?:\w+\s+'+WHO+r'|(?='+PLURAL+r'\s)(?:'+PLURAL+r'\s+'+NAME+'|'+SPELLED+'))'+NAMED_VERB+AFTER,
    # With no one named ("what was the new song posted in #music"), only a place here or a past time makes it
    # recall, and not after "is": "what is the max file size shared in this server?" asks about the server.
    WHAT+r'(?:(?:was|were)\s+)?'+THING+r'(?!'+GRAMMAR+r')\w+'+NAMED_VERB+SAID_HERE,
    # "what was the song posted here?": a bare "here" counts after a past "was", not after "what's".
    WHAT+r'(?:was|were)\s+'+THING+r'(?!'+GRAMMAR+r')\w+'+NAMED_VERB+r'(?=\s+here\b(?:\s+'+THEN+')?(?='+END+'))')))


def in_order(text, run):
    """Whether the cues occur in this order, each after the one before it ends. It's the same as joining them with
    `.*`, but in one pass: those joins backtracked for seconds on a long repetitive message (fri #134)."""
    at = 0
    for cue in run:
        found = cue.search(text, at)
        if not found:
            return False
        at = found.end()
    return True


# Retrieve a particular past post, not advice that merely mentions a channel or a day.
# "find kev's meme from yesterday", "pull up that screenshot from yesterday",
# "show me that clip someone shared in chat".
ASK = r"^\s*(?:fri[,!]?\s+)?(?:(?:can|could|would)\s+you\s+)?(?:please\s+)?"
RETRIEVE = r"(?:find|search|pull\s+up|show\s+me|dig\s+up|look\s+(?:for|up|through|back))\s+"
POST_KIND = (r'(?:memes?|pics?|pictures?|images?|photos?|screenshots?|gifs?|videos?|clips?|links?|files?|'
             r'posts?|messages?|songs?|recipes?)\b')
POST = r"(?:that|the|those|these|\w+['’]s)\s+"+POST_KIND
PAST_POST = (POST+r'(?:\s+from\s+'+THEN+r'(?='+END+r')|\s+'+WHO+
             r'\s+(?:posted|sent|shared|dropped|uploaded|linked)\b'+AFTER+')')
RETRIEVAL = re.compile(ASK+r'(?:'+RETRIEVE+PAST_POST+r'|that\s+'+POST_KIND+r'\s+from\s+'
                       +THEN+r'(?='+END+r'))', re.I)


def visible_request(text):
    return re.sub(r'```[\s\S]*?```|`[^`]*`|(?m:^>.*$)', '', text)


def search_veto(visible):
    return bool(re.search(r"(?i)\b(?:don't|do not|stop)\s+(?:search|look|read|find|pull|show|dig)\w*\b", visible))


def requested(text):
    visible = visible_request(text)
    if search_veto(visible):
        return False
    # A participle alone ("recommended settings") is not past attribution.
    return any(in_order(visible, run) for run in RECALL) or bool(RETRIEVAL.search(visible)) or bool(NAMED.search(visible))


def valid_action(action):
    return (isinstance(action, dict) and set(action) == {'kind', *FIELDS}
            and action['kind'] == 'history_search'
            and all(isinstance(action[k], str) for k in FIELDS)
            and bool(re.fullmatch(r'[0-9]{0,25}', action['channel_id']))
            and len(action['query']) <= 80 and len(action['author']) <= 80
            and all(not action[k] or re.fullmatch(r'\d{4}-\d{2}-\d{2}', action[k])
                    for k in ('after', 'before'))
            and action['has'] in HAS
            and bool(re.fullmatch(r'(?:[a-f0-9]{32})?', action['cursor']))
            and all(clean(action[k], 80) == action[k] for k in ('query', 'author')))


def attachment_ids(message):
    attachments = getattr(message, 'attachments', None)
    return tuple(getattr(a, 'id', None) or str(a.url).split('?')[0] for a in attachments) \
        if isinstance(attachments, (list, tuple)) else ()


def bounds(after, before, now):
    floor, ceiling = now-MAX_DAYS*86400, now
    if after:
        floor = max(floor, dt.datetime.fromisoformat(after).replace(tzinfo=dt.timezone.utc).timestamp())
    if before:
        ceiling = min(ceiling, dt.datetime.fromisoformat(before).replace(tzinfo=dt.timezone.utc).timestamp())
    if floor >= ceiling:
        raise ValueError('Choose a date range within the past year. Before is an exclusive UTC date.')
    return floor, ceiling


def snowflake(at):
    return str(max(0, int(at*1000)-1420070400000) << 22)


class HistorySearch:
    def __init__(self, actions):
        self.actions = actions
        self.pages, self.cursors, self.evidence = 0, {}, {}
        self.seen = set()
        self.dm_request = None
        self.dm_evidence = {}
        self.dm_started = 0
        self.dm_revision = None

    def dm_candidate(self):
        import discord
        a = self.actions
        event = a.event
        if (os.environ.get('FRI_DM_HISTORY_SEARCH') != '1' or a.public or a.invitation
                or not isinstance(event, discord.Message) or not isinstance(event.channel, discord.DMChannel)
                or event.guild is not None or event.channel.id != a.channel or event.author.id != a.user
                or getattr(event.author, 'bot', True) or event.webhook_id or event.content != a.message):
            return False
        visible = visible_request(a.message)
        return bool(not search_veto(visible) and re.search(
            r"(?i)\b(?:search|look (?:back|through)|find|show me|read back)\b.{0,80}\b(?:our|my|this)\s+(?:dm|dms|direct messages?|private messages?|conversation)\b", visible))

    async def dm_bound(self):
        import discord
        a = self.actions
        if not self.dm_candidate() or not a.agent.config.get('enabled') or not a.agent.config.get('support_dms'):
            return False
        channel = a.event.channel
        recipient = channel.recipient
        if recipient is None:
            channel = await a.fri.fetch_channel(channel.id)
            if not isinstance(channel, discord.DMChannel) or channel.id != a.channel:
                return False
            recipient = channel.recipient
        me = getattr(a.fri, 'user', None)
        if (not recipient or recipient.id != a.user or getattr(recipient, 'bot', True) or not me
                or getattr(channel.me, 'id', None) != me.id):
            return False
        member = await a.agent.member(a.user, fresh=True, guild_id=a.guild)
        return bool(member and member.id == a.user and not getattr(member, 'bot', False) and a.agent.config.get('enabled')
                    and a.agent.config.get('support_dms'))

    async def dm_offer(self):
        import discord

        from . import feedback as commands
        try:
            async with asyncio.timeout(30):
                return await self.dm_bound()
        except (discord.HTTPException, commands.UserFeedbackCheckFailure, TimeoutError, AttributeError):
            return False

    def dm_snapshot(self, message):
        return (message.id, message.channel.id, message.author.id, message.content,
                getattr(message, 'edited_at', None), attachment_ids(message))

    def dm_local(self):
        a = self.actions
        return (a.agent.forgotten.get(a.user, 0) == self.dm_forgotten and not any(
            mid in a.agent.unsent or a.agent.taken_back(mid, self.dm_started)
            or a.agent.revised.get(mid, 0) >= self.dm_started for mid in (self.dm_request[0], *self.dm_evidence)))

    async def dm_valid(self):
        """Recheck a held own-DM request and its ephemeral sources; no-op for other turns."""
        try:
            async with asyncio.timeout(30):
                return await self._dm_valid()
        except TimeoutError:
            return False

    async def _dm_valid(self):
        from .fri_memory import before_removal, valid_time
        if self.dm_request is None:
            return True
        a = self.actions
        import discord

        from . import feedback as commands
        try:
            if (not await self.dm_bound() or not -30 <= time.time()-a.event.created_at.timestamp() <= 900
                    or getattr(a.event, 'edited_at', None) != a.agent.edits.get(a.event.id)):
                return False
            profile = await a.agent.profile(a.fri.workshop_id, a.user)
            if (not profile.get('enabled') or type(profile.get('revision')) is not int
                    or valid_time(profile.get('removed_at_discord', profile.get('removed_at'))) is None
                    or profile.get('revision') != self.dm_revision
                    or not self.dm_local()):
                return False
            channel = a.event.channel
            for snapshot in (self.dm_request, *self.dm_evidence.values()):
                mid = snapshot[0]
                if mid != self.dm_request[0] and before_removal(mid, profile):
                    return False
                current = await channel.fetch_message(mid)
                if (not isinstance(current, discord.Message) or current.guild is not None
                        or current.webhook_id or getattr(current.author, 'bot', True)
                        or self.dm_snapshot(current) != snapshot):
                    return False
            if not await self.dm_bound():
                return False
            current = await a.agent.profile(a.fri.workshop_id, a.user)
            return (current == profile and self.dm_candidate() and a.agent.config.get('enabled')
                    and a.agent.config.get('support_dms') and self.dm_local())
        except (AttributeError, KeyError, TypeError, ValueError, TimeoutError, discord.HTTPException, commands.UserFeedbackCheckFailure):
            return False

    def dm_reserve(self):
        self.pages, self.dm_started = 1, time.time()
        self.dm_request = self.dm_snapshot(self.actions.event)
        self.dm_forgotten = self.actions.agent.forgotten.get(self.actions.user, 0)
        self.actions.agent.saw([self.actions.event.id])

    async def dm_execute(self, action):
        import discord

        from .fri_memory import before_removal
        a = self.actions
        if not valid_action(action) or any(action[k] for k in ('channel_id', 'cursor', 'author', 'has')):
            return {'blocked': 'This private history search is unavailable.'}
        profile = await a.agent.profile(a.fri.workshop_id, a.user)
        self.dm_revision = a.revision
        if (not profile.get('enabled') or type(self.dm_revision) is not int or profile.get('revision') != self.dm_revision
                or not -30 <= time.time()-a.event.created_at.timestamp() <= 900 or not await self.dm_valid()):
            return {'blocked': 'This private history request changed or is unavailable.'}
        floor, ceiling = bounds(action['after'], action['before'], time.time())
        floor = max(floor, time.time()-30*86400)
        if floor >= ceiling:
            return {'blocked': 'Choose a date range within the past 30 days.'}
        messages, scanned = [], 0
        history = a.event.channel.history(limit=100, after=dt.datetime.fromtimestamp(
            floor, dt.timezone.utc), oldest_first=False)
        for _ in range(100):
            message = await anext(history, None)
            if message is None:
                break
            scanned += 1
            if (not isinstance(message, discord.Message) or message.channel.id != a.channel
                    or message.id == a.event.id or message.guild is not None or message.author.id != a.user or getattr(message.author, 'bot', True)
                    or message.webhook_id or not floor < message.created_at.timestamp() < ceiling
                    or before_removal(message.id, profile)
                    or not message.content.strip() or action['query'].casefold() not in message.content.casefold()):
                continue
            a.agent.saw([message.id])
            self.dm_evidence[message.id] = self.dm_snapshot(message)
            messages.append({'text': clean(message.content, 600), 'at': message.created_at.isoformat()})
            if len(messages) == MAX_RESULTS:
                break
        if not await self.dm_valid():
            return {'blocked': 'This private history changed or is unavailable.'}
        a.private_evidence = True
        return {'kind': 'history_search', 'channel_id': '', 'messages': messages, 'shown': len(messages),
                'next_cursor': '', 'remaining_searches': 0, 'complete_archive': False, 'personal_notes_saved': 0}

    @property
    def remaining(self):
        return MAX_PAGES-self.pages

    def descriptor(self, channels):
        from .agent.tools.text import HISTORY_SEARCH
        return {'channels': [{'channel_id': key, 'name': clean(value.name, 60)}
                             for key, value in channels.items()],
                'default_channel_id': str(self.actions.channel) if self.actions.public else '',
                'remaining_searches': self.remaining, 'max_age_days': MAX_DAYS,
                'utc_date': dt.datetime.now(dt.timezone.utc).date().isoformat(),
                'description': HISTORY_SEARCH}

    async def author(self, name, channel):
        from discord.http import Route

        a = self.actions
        if not name:
            return ''
        if name.casefold() in ('me', 'myself'):
            return str(a.user)
        mention = re.fullmatch(r'<@!?(\d{1,25})>', name)
        identifier = mention[1] if mention else name if name.isdigit() else ''
        # Names only select evidence. They never identify the requesting actor or grant authority.
        candidates = {}
        recent = a.agent.messages(a.channel) if hasattr(a.agent, 'messages') else []
        known = [*recent, *({'user_id': str(m.id), 'name': m.display_name}
                          for m in getattr(a.event, 'mentions', []))]
        if identifier:
            if identifier not in a.message and not any(str(r.get('user_id')) == identifier and
                    r.get('name', '').casefold() in a.message.casefold() for r in known):
                raise ValueError('Mention the member to search so their identity is unambiguous.')
            candidates[identifier] = None
        else:
            if name.casefold() not in a.message.casefold():
                raise ValueError('Use the member name from the current question, or mention them.')
            for row in known:
                if name.casefold() in row.get('name', '').casefold():
                    candidates[str(row['user_id'])] = None
            route = Route('GET', '/guilds/{guild_id}/members/search', guild_id=a.guild)
            members = await a.fri.http.request(route, params={'query': name, 'limit': 5})
            if not isinstance(members, list) or len(members) >= 5:
                raise ValueError('Several members may match. Mention the intended member to narrow it down.')
            for member in members:
                user = member['user']
                labels = (member.get('nick') or '', user.get('global_name') or '', user.get('username') or '')
                if not user.get('bot') and any(name.casefold() in label.casefold() for label in labels):
                    candidates[str(user['id'])] = None
        if len(candidates) != 1:
            raise ValueError('I could not identify one member from that name. Mention them to narrow the search.')
        identifier = next(iter(candidates))
        member = await a.agent.member(int(identifier), fresh=True, guild_id=a.guild)
        if not member or getattr(member, 'bot', False):
            raise ValueError('That member is unavailable for this search.')
        profile = await a.agent.profile(getattr(channel, 'parent_id', None) or channel.id, int(identifier))
        if not profile['enabled']:
            raise ValueError('That member is unavailable for this search.')
        return identifier

    async def execute(self, action, channels, *, dm=False):
        import discord

        from . import feedback as commands

        a = self.actions
        if dm:
            try:
                async with asyncio.timeout(45):
                    return await self.dm_execute(action)
            except (discord.HTTPException, commands.UserFeedbackCheckFailure, TimeoutError,
                    ValueError, KeyError, TypeError, AttributeError, OverflowError):
                return {'blocked': 'This private history search is unavailable.'}
        if (not valid_action(action) or not isinstance(a.event, discord.Message)
                or (search_veto(visible_request(a.message)) if a.public else not requested(a.message))):
            return {'blocked': 'Ask a current question about server history to search it.'}
        if self.remaining <= 0:
            return {'blocked': 'The two-search allowance for this question is used up.'}
        channel_id = action['channel_id'] or (str(a.channel) if a.public else '')
        if channel_id not in channels:
            return {'blocked': 'Choose an approved readable channel; public lookups stay in this channel.'}
        self.pages += 1  # Reserve attempts, including failed and malformed provider responses.
        a.private_evidence = True
        channel = channels[channel_id]
        try:
            async with asyncio.timeout(45):
                current = await a.event.channel.fetch_message(a.event.id)
                if (current.author.id != a.user or current.webhook_id or current.content != a.event.content
                        or not -30 <= time.time()-current.created_at.timestamp() <= 900):
                    return {'blocked': 'The history question changed or expired. Send a fresh question.'}
                fingerprint = tuple(action[key] for key in FIELDS if key != 'cursor')
                if action['cursor']:
                    prior = self.cursors.pop(action['cursor'], None)
                    if prior is None or prior['fingerprint'] != fingerprint:
                        return {'blocked': 'That search page expired or belongs to different filters.'}
                    plan = dict(prior['plan'])
                else:
                    floor, ceiling = bounds(action['after'], action['before'], time.time())
                    author = await self.author(action['author'], channel)
                    plan = {'min_id': snowflake(floor), 'max_id': snowflake(ceiling), 'author': author,
                            'floor': floor, 'ceiling': ceiling, 'query': action['query'], 'has': action['has']}
                return await self.page(channel, channel_id, plan, fingerprint)
        except (ValueError, KeyError, TypeError, OverflowError):
            return {'error': 'The history search could not validate its filters or results. Try a member mention and a date range.'}
        except (discord.HTTPException, commands.UserFeedbackCheckFailure, TimeoutError):
            return {'error': 'The archive could not be checked right now. No complete search result was obtained.'}

    async def page(self, channel, channel_id, plan, fingerprint):
        import discord
        from discord.http import Route

        from .fri_images import image_context, look, media, started_a_thread
        from .fri_memory import before_removal

        a = self.actions
        permissions = channel.permissions_for(channel.guild.me)
        if not permissions.view_channel or not permissions.read_message_history:
            return {'blocked': 'Fri cannot currently read that channel’s history.'}
        params = {'channel_id': channel_id, 'author_type': 'user', 'limit': PAGE_SIZE,
                  'min_id': plan['min_id'], 'max_id': plan['max_id'], 'sort_by': 'timestamp',
                  'sort_order': 'desc', 'include_nsfw': 'false'}
        if plan['author']:
            params['author_id'] = plan['author']
        if plan['query']:
            params['content'] = plan['query']
        if plan.get('has'):
            params['has'] = plan['has']
        route = Route('GET', '/guilds/{guild_id}/messages/search', guild_id=a.guild)
        result = await a.fri.http.request(route, params=params)
        if result.get('code') or result.get('doing_deep_historical_index'):
            return {'error': 'Discord’s history index is not ready. No complete search result was obtained.'}
        groups = result['messages']
        if not isinstance(groups, list):
            raise ValueError('Invalid search result')
        rows = sorted((row for group in groups for row in group if row.get('hit', True)),
                      key=lambda row: int(row['id']), reverse=True)
        if len(rows) > PAGE_SIZE or len({row['id'] for row in rows}) != len(rows):
            raise ValueError('Invalid search page')
        messages = []
        scope = getattr(channel, 'parent_id', None) or channel.id
        for row in rows:
            if (str(row['channel_id']) != channel_id or not int(plan['min_id']) <= int(row['id']) < int(plan['max_id'])
                    or plan['author'] and str(row['author']['id']) != plan['author']):
                raise ValueError('Out-of-scope search result')
        a.sources.add(channel_id)
        examined, posts = [], []
        for row in rows:
            if len(messages) >= MAX_RESULTS:
                break
            examined.append(row['id'])
            if row['id'] in self.seen or row['author'].get('bot') or row.get('webhook_id'):
                continue
            self.seen.add(row['id'])
            profile = await a.agent.profile(scope, int(row['author']['id']))
            if not profile['enabled'] or before_removal(row['id'], profile):
                continue
            try:
                message = await channel.fetch_message(int(row['id']))
            except discord.NotFound as exc:  # Left out either way.
                if message_gone(exc):  # Deleted, though the index still lists it: taken back as its event would (fri #358).
                    a.agent.unsend(channel.id, [int(row['id'])], a.guild)
                continue
            carries = media(message)  # A meme with no caption is still a find.
            if (message.author.bot or message.webhook_id or started_a_thread(message) or
                    str(message.author.id) != str(row['author']['id'])
                    or message.content != row['content'] or not (message.content.strip() or carries)):
                continue
            a.observe(scope, message.author.id, profile['revision'])
            # What it carries counts too: an image removed since is an edit, and the attachments change.
            self.evidence[(channel_id, message.id)] = (message.author.id, message.content,
                                                       getattr(message, 'edited_at', None), attachment_ids(message))
            messages.append({'id': str(message.id), 'user_id': str(message.author.id),
                'author': clean(message.author.display_name, 80), 'at': message.created_at.isoformat(),
                'text': clean(message.content, 600), 'source': message.jump_url,
                **({'attachments': carries} if carries else {})})
            if carries:
                posts.append(message)
        cursor = ''
        # Discord warns a short page does not establish archive exhaustion.
        if examined and self.remaining:
            cursor = uuid.uuid4().hex
            self.cursors[cursor] = {'fingerprint': fingerprint,
                'plan': {**plan, 'max_id': str(min(map(int, examined)))}}
        looked = {}
        if posts and a.media_allowed and a.turn_context is not None:  # The memes it found, looked at.
            looked = await look(a.turn_context, posts)
            a.image_context = image_context(a.turn_context)
        return {'kind': 'history_search', 'channel_id': channel_id, 'channel_name': clean(channel.name, 60),
                'messages': messages, 'matched': len(rows), 'shown': len(messages), 'next_cursor': cursor, **looked,
                'remaining_searches': self.remaining, 'after_utc': dt.datetime.fromtimestamp(plan['floor'], dt.timezone.utc).isoformat(),
                'before_utc': dt.datetime.fromtimestamp(plan['ceiling'], dt.timezone.utc).isoformat(),
                'query': plan['query'], 'author_id': plan['author'], 'has': plan.get('has', ''), 'complete_archive': False,
                'personal_notes_saved': 0}

    async def valid(self, channels):
        async with asyncio.timeout(30):
            return await self._valid(channels)

    async def _valid(self, channels):
        import discord
        for (channel_id, message_id), (user, content, edited, attachments) in self.evidence.items():
            if channel_id not in channels:
                return False
            channel = channels[channel_id]
            permissions = channel.permissions_for(channel.guild.me)
            if not permissions.view_channel or not permissions.read_message_history:
                return False
            try:
                message = await channel.fetch_message(message_id)
            except discord.NotFound as exc:  # Refused either way, as before.
                if message_gone(exc):  # Deleted since it was shown: taken back first, as its event would (fri #358).
                    self.actions.agent.unsend(channel.id, [message_id], self.actions.guild)
                raise
            if (message.author.id != user or message.content != content or message.author.bot or message.webhook_id or
                    getattr(message, 'edited_at', None) != edited or attachment_ids(message) != attachments):
                return False
        return True
