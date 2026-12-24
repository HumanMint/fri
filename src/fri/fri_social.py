"""Natural-language preparation, persistent Discord controls and bounded reminder delivery."""

import asyncio
import contextlib
import datetime as dt
import hashlib
import json
import os
import re
import weakref

import discord
import httpx

from . import feedback as commands
from .fri_agent_model import STRING, obj
from .fri_context import ChatSource, addressed_content, discord_source
from .fri_errors import HELD, ControllerRejected
from .fri_links import link_posts
from .fri_memory import before_removal
from .fri_memory_panel import channel_generation, forgets, withdrawals
from .fri_outcomes import fallback
from .fri_workspace import CHANGED, send_once, taken_back
from .privacy import clean
from .subscription import private_json

NO_MENTIONS = discord.AllowedMentions.none()
COMPONENT = re.compile(r'^fri:social:(reminder|plan):([a-f0-9]{32}):(confirm|cancel|publish|vote[0-3]|final[0-3]|going|maybe|cannot)$')
PLAN_REQUEST = re.compile(r'(?i)\b(plan|choose|organize|organise|availability|schedule|game night|set up)\b')
WAKE_STEP = obj({'tool': {'type': 'string', 'enum': ['web_search', 'read_recent', 'done']}, 'query': STRING, 'reply': STRING})
WAKE = {'agent_task': 'You are Fri waking for a task this member scheduled. `task` is their words; `found` is all you have read. '
                      'With reads_left above 0 you may request web_search (query: an exact excerpt of the task; only if web is true) or '
                      'read_recent (this channel only; not in a DM), else tool=done and reply: lowercase, dry, result first, under 1400 characters, '
                      'from what you read only. No promises, actions or mentions.',
        'checkin': 'You are Fri checking in on a friend about what they asked you to. Use only `task`. tool=done and reply: one short lowercase '
                   'casual line, no questions piled on, no pings.'}


def available(actions):
    """Tasks anywhere Fri talks with a verified member (DM or an allowed channel); game-night cards in channels only."""
    if (not isinstance(actions.event, discord.Message) or actions.guild != actions.fri.guild_id
            or getattr(getattr(actions, 'invitation', None), 'outside', False)):
        return {}
    dm = not actions.public and isinstance(actions.event.channel, discord.DMChannel) and actions.agent.config['support_dms']
    if not (dm or actions.public):
        return {}
    clock = {'utc_now': dt.datetime.now(dt.timezone.utc).isoformat(),
             'server_default_timezone': os.getenv('FRI_TIMEZONE', 'America/Los_Angeles')}
    tools = {'list_tasks': {}, 'cancel_task': {}}
    if not actions.private_evidence:
        tools['schedule_task'] = clock
        if actions.public:
            tools['plan_prepare'] = clock
    return tools


async def preparation_text(actions, context, pattern):
    """One verified five-minute clarification can prepare a preview, never grant it."""
    if pattern.search(actions.message):
        return actions.event.content
    turns = context.get('turns', [])
    if not turns or len(actions.message) > 240 or re.search(r"(?i)\b(cancel|forget|stop|never mind|unrelated|different|don't|dont)\b", actions.message):
        return ''
    previous = turns[-1]
    if not previous.get('reply', '').rstrip().endswith('?') or not pattern.search(previous.get('input', '')):
        return ''
    try:
        proof = ChatSource.model_validate({key: value for key, value in previous.get('source', {}).items() if key in ChatSource.model_fields})
        proof.check(str(actions.guild), actions.scope['conversation_id'], str(actions.user))
        if proof.kind != 'discord_message' or not -5 <= (dt.datetime.now(dt.timezone.utc)-proof.timestamp()).total_seconds() <= 300:
            return ''
        original = await actions.event.channel.fetch_message(int(proof.id))
        if original.author.id != actions.user or original.webhook_id or original.edited_at is not None:
            return ''
        visible = addressed_content(original.content, getattr(actions.fri.user, 'id', 0))
        if clean(previous['input'], 4000) not in (clean(original.content, 4000), clean(visible, 4000)):
            return ''
    except (ValueError, discord.HTTPException):
        return ''
    return original.content+'\nClarification: '+actions.event.content


async def execute(actions, action):
    kind = action['kind']
    if actions.private_evidence and kind in ('schedule_task', 'plan_prepare'):
        return {'blocked': 'Retrieved member history cannot become a scheduled task or game-night card. Supply the details in your own fresh message.'}
    if kind not in available(actions):
        return {'blocked': 'Tasks are available in your verified member DM and allowed server channels; game-night cards in allowed server channels.'}
    original = await actions.event.channel.fetch_message(actions.event.id)
    if original.author.id != actions.user or original.webhook_id or original.content != actions.event.content:
        return {'blocked': CHANGED}
    current = await actions.fri.api('POST', '/chat/context', actions.scope)
    if current['revision'] != actions.revision:
        return {'blocked': 'Privacy settings changed. Ask again.'}
    if kind == 'list_tasks':
        return {'kind': kind, **await actions.fri.api('POST', '/social/tasks/list', {
            **actions.scope, 'include_recent': bool(action.get('include_recent', False))})}
    payload = {**actions.scope, 'source': discord_source(actions.event).model_dump(), 'revision': actions.revision}
    if kind == 'cancel_task':
        if not re.fullmatch(r'[a-f0-9]{32}', action['task_id']) or taken_back(actions):
            return {'blocked': CHANGED}
        row = await actions.fri.api('POST', '/social/tasks/'+action['task_id']+'/cancel', payload)
        return {'kind': kind, 'id': row['id'], 'state': row['state'],
                'detail': 'Delivery has already started; cancellation cannot undo it.' if row['state'] == 'sending' else ''}
    if kind == 'schedule_task':
        if taken_back(actions):
            return {'blocked': CHANGED}
        row = await actions.fri.api('POST', '/social/tasks/schedule', {
            **payload, 'kind': action['task_kind'], 'body': action['body'], 'local_time': action['local_time'],
            'timezone': action['timezone'], 'source_digest': hashlib.sha256(original.content.encode()).hexdigest(), 'request_text': original.content,
            **actions.summary_generation()})  # The task's text is the model's: refused once the summary it drew on moved (fri #171).
        return {'kind': kind, 'id': row['id'], 'task_kind': row['kind'], 'body': row['body'], 'local_time': row['local_time'],
                'timezone': row['timezone'], 'due': row['due'], 'due_discord': f"<t:{int(row['due'])}:F>", 'state': row['state'],
                'scope': 'this DM' if row['conversation_id'].startswith('private:') else 'this channel'}
    request_text = await preparation_text(actions, current, PLAN_REQUEST)
    if not request_text:
        return {'blocked': 'Ask explicitly for a game-night preview with its details. Earlier requests need a fresh matching clarification.'}
    if taken_back(actions):
        return {'blocked': CHANGED}
    row = await actions.fri.api('POST', '/social/plans/prepare', {**payload, 'request_text': request_text,
        **{key: value for key, value in action.items() if key != 'kind'}})
    return {'social_preview': {'kind': 'plan', 'item': row}}


def component(interaction, bot_id):
    return (getattr(getattr(getattr(interaction, 'message', None), 'author', None), 'id', None) == bot_id and
            COMPONENT.fullmatch(str((getattr(interaction, 'data', None) or {}).get('custom_id', ''))) is not None)


async def identity(fri, interaction, kind):
    if not fri.agent.config['enabled'] or interaction.user.bot:
        raise commands.UserFeedbackCheckFailure('Fri is unavailable for this action.')
    if kind == 'reminder':
        if interaction.guild_id is not None or not isinstance(interaction.channel, discord.DMChannel) or not fri.agent.config['support_dms']:
            raise commands.UserFeedbackCheckFailure('Use your original personal reminder DM.')
        channel, conversation = fri.workshop_id, 'private:'+str(interaction.channel_id)
    else:
        if interaction.guild_id != fri.guild_id or not fri.agent.allowed(interaction.channel):
            raise commands.UserFeedbackCheckFailure('This game-night card is outside the allowed server channels.')
        channel = getattr(interaction.channel, 'parent_id', None) or interaction.channel_id
        conversation = 'public:'+str(interaction.channel_id)
    member = await fri.agent.member(interaction.user.id, fresh=True)
    if not member:
        raise commands.UserFeedbackCheckFailure('Current server membership could not be verified.')
    if kind == 'plan':
        for who in (member, interaction.guild.me):
            permissions = interaction.channel.permissions_for(who)
            send = permissions.send_messages_in_threads if isinstance(interaction.channel, discord.Thread) else permissions.send_messages
            if not (permissions.view_channel and permissions.read_message_history and send):
                raise commands.UserFeedbackCheckFailure('Current channel access could not be verified.')
    scope = {'guild_id': str(fri.guild_id), 'user_id': str(interaction.user.id),
             'channel_id': str(channel), 'conversation_id': conversation}
    context = await fri.api('POST', '/chat/context', scope)
    return scope, context['revision']


def render(kind, row):
    view = discord.ui.View(timeout=None)
    if kind == 'reminder':
        content = f"**Personal reminder · {row['state']}**\n<t:{int(row['due'])}:F>\n{row['local_time'].replace('T', ' ')} · {row['timezone']}\nDestination: this DM. One message; no future commands."
        if row['state'] == 'pending':
            content += '\nNothing scheduled until Confirm. Preview expires after 15 minutes.'
            view.add_item(SocialButton(kind, row['id'], 'confirm', 'Confirm'))
        if row['state'] in ('pending', 'scheduled', 'claimed'):
            view.add_item(SocialButton(kind, row['id'], 'cancel', 'Cancel reminder'))
        if row['state'] == 'uncertain':
            content += '\nDelivery is uncertain. It will not be retried automatically.'
        return content, view
    title = discord.utils.escape_markdown(discord.utils.escape_mentions(row['title']))
    content = f"**{title} · {row['state']}**\nTimes display in your Discord timezone. Planning timezone: {row['timezone']}.\n"
    for index, timestamp in enumerate(row['slots']):
        content += f"\n{index+1}. <t:{int(timestamp)}:F> · {row['available'][index]} available"
    if row['state'] == 'pending':
        content += '\n\nOrganizer: check these exact times, then Publish. Nothing is scheduled or sent by DM. Preview expires after 15 minutes.'
        view.add_item(SocialButton(kind, row['id'], 'publish', 'Publish card'))
    elif row['state'] == 'open':
        content += '\n\nMembers: toggle each time you can make. Organizer: finalize one time below. No pings or DMs.'
        for index in range(len(row['slots'])):
            view.add_item(SocialButton(kind, row['id'], 'vote'+str(index), 'Available '+str(index+1), row=0))
        for index in range(len(row['slots'])):
            view.add_item(SocialButton(kind, row['id'], 'final'+str(index), 'Finalize '+str(index+1), row=1))
    elif row['state'] == 'finalized':
        content += f"\n\n**Chosen: <t:{int(row['slots'][row['selected']])}:F>**\nGoing: {row['rsvps']['going']} · Maybe: {row['rsvps']['maybe']} · Cannot: {row['rsvps']['cannot']}\nAvailability is not an RSVP. Choose your response below."
        for decision, label in (('going', 'Going'), ('maybe', 'Maybe'), ('cannot', 'Cannot make it')):
            view.add_item(SocialButton(kind, row['id'], decision, label, row=0))
    if row['state'] in ('pending', 'open', 'finalized'):
        view.add_item(SocialButton(kind, row['id'], 'cancel', 'Cancel plan', row=2))
    return content, view


def reminder_embed(row):
    """Keep the full exact text separate from metadata; never clip a confirmation."""
    body = discord.utils.escape_markdown(discord.utils.escape_mentions(row['body']))
    if len(body.encode('utf-16-le'))//2 > 4096:
        raise commands.UserFeedbackCheckFailure('The reminder text exceeds Discord’s embed limit. Prepare a shorter reminder.')
    return discord.Embed(description=body) if body else None


def presentation(kind, row, steps=()):
    content, view = render(kind, row)
    if len(content.encode('utf-16-le'))//2 > 2000:
        raise commands.UserFeedbackCheckFailure('The preview exceeds Discord’s message limit. Prepare a shorter preview.')
    return {'content': fallback(steps, content), 'view': view, 'embed': reminder_embed(row) if kind == 'reminder' else None,
            'allowed_mentions': NO_MENTIONS}


class SocialButton(discord.ui.DynamicItem[discord.ui.Button], template=COMPONENT):
    def __init__(self, kind, item, decision, label=None, *, row=None):
        self.kind, self.item_id, self.decision = kind, item, decision
        super().__init__(discord.ui.Button(label=label or decision.capitalize(), row=row,
            style=discord.ButtonStyle.primary if decision in ('confirm', 'publish') else discord.ButtonStyle.secondary,
            custom_id=f'fri:social:{kind}:{item}:{decision}'))

    @classmethod
    async def from_custom_id(cls, interaction, item, match):
        return cls(*match.groups())

    async def callback(self, interaction):
        fri = interaction.client
        if not component(interaction, getattr(fri.user, 'id', None)):
            return
        await interaction.response.defer()
        locks = getattr(fri, 'social_locks', None)
        if locks is None:
            locks = fri.social_locks = weakref.WeakValueDictionary()
        lock = locks.setdefault((self.kind, self.item_id), asyncio.Lock())
        async with lock:
            await self.apply(interaction)

    async def apply(self, interaction):
        fri = interaction.client
        try:
            scope, revision = await identity(fri, interaction, self.kind)
            route = '/social/'+('reminders' if self.kind == 'reminder' else 'plans')+'/'+self.item_id
            row = await fri.api('POST', route+'/decide', {**scope, 'source': discord_source(interaction).model_dump(),
                'revision': revision, 'decision': self.decision, 'preview_id': str(interaction.message.id)})
            # Always render current controller state, including votes delivered while
            # the preceding request was in flight. Edits never post another card.
            row = await fri.api('POST', route+'/read', scope)
            await interaction.edit_original_response(**presentation(self.kind, row))
            if self.kind == 'plan' and self.decision.startswith('vote'):
                await interaction.followup.send('your availability was updated. click the same option again to remove it.', ephemeral=True, allowed_mentions=NO_MENTIONS)
        except (commands.UserFeedbackCheckFailure, discord.HTTPException, ValueError, KeyError):
            await interaction.followup.send('that action could not be confirmed. the card may have expired, access may have changed, or this action belongs to the organizer. check current status before trying again.', ephemeral=True, allowed_mentions=NO_MENTIONS)


async def show_preview(fri, message, preview, delivered=None, steps=()):
    kind, row = preview['kind'], preview['item']
    if row['user_id'] != str(message.author.id) or row['guild_id'] != str(fri.guild_id):
        raise commands.UserFeedbackCheckFailure('That preview belongs to another member.')
    private = kind == 'reminder'
    if (private and (message.guild is not None or not isinstance(message.channel, discord.DMChannel))) or (not private and (not message.guild or message.guild.id != fri.guild_id or not fri.agent.allowed(message.channel))):
        raise commands.UserFeedbackCheckFailure('Use the original reminder DM or game-night channel.')
    if row['preview_id']:
        await message.reply(fallback(steps, 'that preview already exists. use the original card, or ask for current reminder status.'), allowed_mentions=NO_MENTIONS)
        if delivered:
            await delivered()
        return
    posted = await message.reply(**presentation(kind, row, steps), mention_author=False, suppress_embeds=kind != 'reminder')
    if delivered:  # Discord accepted the card; record that even if binding fails next.
        await delivered()
    scope = {'guild_id': str(fri.guild_id), 'user_id': str(message.author.id),
             'channel_id': str(fri.workshop_id if private else (getattr(message.channel, 'parent_id', None) or message.channel.id)),
             'conversation_id': ('private:' if private else 'public:')+str(message.channel.id)}
    route = '/social/'+('reminders' if private else 'plans')+'/'+row['id']+'/bind'
    await fri.api('POST', route, {**scope, 'message_id': str(posted.id)})


async def replay(fri, directory, route):
    """Finish what a crash left unrecorded: each saved receipt goes to the controller, then goes."""
    for path in sorted(directory.glob('*.json')):
        try:
            receipt = json.loads(path.read_text())
        except FileNotFoundError:
            continue
        with contextlib.suppress(ControllerRejected):
            await fri.api('POST', f'/social/{route}/{path.stem}/finish', receipt)
        path.unlink(missing_ok=True)


async def deliver_one(fri):
    """A confirmed reminder can attempt exactly one bounded HTTP send, without a model."""
    directory = fri.data/'reminder-receipts'
    await replay(fri, directory, 'reminders')
    if not fri.agent.config['enabled'] or not fri.agent.config['support_dms']:
        return
    row = await fri.api('POST', '/social/reminders/claim')
    if not row:
        return
    state, message_id, sending = 'failed', '', False
    try:
        if str(fri.guild_id) != row['guild_id'] or not await fri.agent.member(int(row['user_id']), fresh=True):
            raise ValueError('Current server membership could not be verified')
        dm = await fri.fetch_channel(int(row['dm_id']))
        if not isinstance(dm, discord.DMChannel) or not dm.recipient or str(dm.recipient.id) != row['user_id']:
            raise ValueError('The reminder DM no longer matches its author')
        embed = reminder_embed(row)
        try:
            await fri.api('POST', '/social/reminders/'+row['id']+'/sending', {'lease': row['lease']})
        except ControllerRejected as exc:
            if getattr(exc, 'status', None) == HELD:  # Put back unsent until a summary it depends on checks out:
                return  # it's claimed and sent then, so nothing is recorded (fri #355).
            raise
        sending = True
        result = await send_once(fri, {'id': row['id'], 'target_id': row['dm_id'],
            'body': f"Reminder\nScheduled for <t:{int(row['due'])}:F>."}, embed=embed.to_dict() if embed else None)
        message_id, state = str(int(result['id'])), 'sent'
    except (commands.UserFeedbackCheckFailure, discord.HTTPException, httpx.HTTPError, ValueError, KeyError, OSError, TimeoutError):
        state = 'uncertain' if sending else 'failed'
    receipt = {'lease': row['lease'], 'state': state, 'message_id': message_id}
    path = directory/(row['id']+'.json')
    private_json(path, receipt)
    await fri.api('POST', '/social/reminders/'+row['id']+'/finish', receipt)
    path.unlink(missing_ok=True)
    try:
        dm = await fri.fetch_channel(int(row['dm_id']))
        preview = await dm.fetch_message(int(row['preview_id']))
        if preview.author.id == fri.user.id:
            await preview.edit(**presentation('reminder', {**row, **receipt}))
    except (discord.HTTPException, ValueError):
        pass


def marks(fri, row):
    """Where the member's erasures, withdrawals and channel withdrawals stand (read before any wait, compared after)."""
    return forgets(fri.agent).get(row['user_id']), channel_generation(fri), withdrawals(fri)


async def task_channel(fri, row, seen):
    """The conversation a due task came from, if all of it still holds (server, member, access, unedited source, nothing erased or withdrawn since `seen`), else None."""
    agent, user = fri.agent, int(row['user_id'])
    if (turns := getattr(agent, 'saved_turns', None)) is not None and turns.closed():  # Fail closed: nothing saved can be checked.
        return None
    member = await agent.member(user, fresh=True)
    if str(fri.guild_id) != row['guild_id'] or not member or seen != marks(fri, row):
        return None
    try:
        channel = await fri.fetch_channel(int(row['channel_id']))
    except discord.NotFound:  # Deleted: it never goes, and its words are wiped.
        return None
    if row['conversation_id'].startswith('private:'):
        if not (agent.config['support_dms'] and isinstance(channel, discord.DMChannel) and channel.recipient
                and channel.recipient.id == user):
            return None
    else:
        if getattr(getattr(channel, 'guild', None), 'id', None) != fri.guild_id or not agent.allowed(channel):
            return None
        for who in (member, channel.guild.me):
            permissions = channel.permissions_for(who)
            send = permissions.send_messages_in_threads if isinstance(channel, discord.Thread) else permissions.send_messages
            if not (permissions.view_channel and permissions.read_message_history and send):
                return None
    try:
        source = await channel.fetch_message(int(row['source_id']))
    except discord.NotFound:
        return None
    if (source.author.id != user or source.webhook_id or
            row['source_digest'] and hashlib.sha256(source.content.encode()).hexdigest() != row['source_digest']):
        return None
    return channel


async def reads_ok(fri, channel, reads):
    """Whether what a task read from other members' posts still stands: none of them erased or opted out since, and every post still there as read."""
    posts, members = reads
    for member, (erased, revision) in members.items():
        profile = await fri.agent.profile(getattr(channel, 'parent_id', None) or channel.id, int(member))
        if forgets(fri.agent).get(member, 0) != erased or not profile['enabled'] or profile['revision'] != revision:
            return False
    for post, digest in posts.items():
        try:
            if hashlib.sha256((await channel.fetch_message(post)).content.encode()).hexdigest() != digest:
                return False
        except discord.NotFound:
            return False
    return all(forgets(fri.agent).get(member, 0) == erased for member, (erased, _) in members.items())  # No await since: an erasure during a fetch counts.


async def compose(fri, row, channel, ready, reads):
    """What a wake says: a check-in's line, or an agent task's reply after at most two reads (a public web search, or this channel's last ten posts of members who allow it, once)."""
    from .fri_actions import Actions
    from .state.web_policy import public_query
    agent, found, sources, task, did_read = fri.agent, [], [], row['kind'] == 'agent_task', False

    async def gone():
        return not await ready()

    async def fenced():
        if not await ready():
            raise ValueError('The task changed')
    for left in range(2 if task else 0, -1, -1):
        plan, _, status = await agent.run('summary', WAKE[row['kind']], {
            'task': row['body'], 'now': dt.datetime.now(dt.timezone.utc).isoformat(), 'found': found, 'reads_left': left,
            'web': bool(agent.state.get('web_search_enabled')), 'public': not row['conversation_id'].startswith('private:')},
            WAKE_STEP, erased=gone)
        if status != 'completed':
            return ''
        if plan['tool'] == 'done' or not left:
            break
        if plan['tool'] == 'web_search' and agent.state.get('web_search_enabled') and public_query(plan['query'], row['body']):
            search = Actions(agent, int(row['user_id']), channel.id, True)
            search.model, search.effort, search.fenced = agent.config['summary_model'], agent.config['summary_effort'], fenced
            result, state = await search.lookup_public(plan['query'])
            sources += result.get('sources', []) if state == 'completed' else []
            found.append({'web_search': clean(str(result.get('answer', 'no result')), 700)})
        elif plan['tool'] == 'read_recent' and not did_read and row['conversation_id'].startswith('public:'):
            did_read, seen, profiles = True, [], {}  # Once: a second read could move what the first one's checks stand on.
            async for post in channel.history(limit=10):
                if post.author.bot or post.webhook_id or not post.content.strip():
                    continue
                user = post.author.id
                if user not in profiles:  # Erasures counted before the wait, compared again before anything goes (reads_ok).
                    profiles[user] = (forgets(agent).get(str(user), 0), await agent.profile(getattr(channel, 'parent_id', None) or channel.id, user))
                if profiles[user][1]['enabled'] and not before_removal(post.id, profiles[user][1]):
                    seen.append({'name': clean(post.author.display_name, 60), 'text': clean(post.content, 300)})
                    reads[0].setdefault(post.id, hashlib.sha256(post.content.encode()).hexdigest())
                    reads[1].setdefault(str(user), (profiles[user][0], profiles[user][1]['revision']))
            found.append({'read_recent': seen[::-1]})
        else:
            found.append({'refused': plan['tool']})
    reply = clean(plan['reply'], 1400 if task else 200) if plan['tool'] == 'done' else ''
    return link_posts(reply, {'action_results': [{'kind': 'web_search', 'sources': sources}]})


async def deliver_task(fri):
    """A due task goes back to the conversation it came from, once; a model is asked only after every check holds, and again right before sending."""
    directory = fri.data/'task-receipts'
    await replay(fri, directory, 'tasks')
    if not fri.agent.config['enabled'] or ((turns := getattr(fri.agent, 'saved_turns', None)) is not None and turns.closed()):
        return  # Fail closed: nothing is claimed, composed or sent while withdrawals can't be read.
    row = await fri.api('POST', '/social/tasks/claim')
    if not row:
        return
    seen, message_id, sending, held, stopped, reads = marks(fri, row), '', False, False, False, ({}, {})
    kind, user, private = row['kind'], row['user_id'], row['conversation_id'].startswith('private:')

    async def ready():
        """The conversation if the task may still go: the controller's word, then every check here."""
        nonlocal held, stopped
        try:
            await fri.api('POST', f"/social/tasks/{row['id']}/ready", {'lease': row['lease']})
        except ControllerRejected as exc:
            held, stopped = getattr(exc, 'status', None) == HELD, getattr(exc, 'status', None) != HELD
            return None
        channel = await task_channel(fri, row, seen)
        ok = channel is not None and await reads_ok(fri, channel, reads)  # No await after this: whatever landed during the fetches is caught.
        return channel if ok and not ((turns := getattr(fri.agent, 'saved_turns', None)) is not None and turns.closed()) and seen == marks(fri, row) else None

    async def attempt():
        nonlocal message_id, sending
        channel = await ready()
        if held or stopped:
            return None  # Put back, or settled by the controller: nothing to record.
        if channel is None:
            return 'cancelled'
        if (kind == 'checkin' and not private and (last := [post async for post in channel.history(limit=1)])
                and last[0].author.id == fri.user.id
                and str(getattr(getattr(last[0], 'reference', None), 'message_id', '')) != row['source_id']):
            return 'suppressed'  # Fri spoke last, and not as the answer to the very message that asked for this.
        escaped = discord.utils.escape_mentions(row['body'])
        if kind == 'remind':
            when = f"<t:{int(row['due'])}:F>"
            text = f'Reminder\nScheduled for {when}.' if private else f'<@{user}> reminder ({when}): '+discord.utils.escape_markdown(escaped)
        else:
            async with asyncio.timeout(60):
                text = discord.utils.escape_mentions(await compose(fri, row, channel, ready, reads))
            channel = await ready()  # Before `failed`: an edit, delete or withdrawal meanwhile wipes it as cancelled.
            if held or stopped:
                return None
            if channel is None:
                return 'cancelled'
            if not text:
                return 'failed'
            text = text if private or kind == 'checkin' else f'<@{user}> '+text
        try:
            await fri.api('POST', f"/social/tasks/{row['id']}/sending", {'lease': row['lease']})
        except ControllerRejected:
            return None  # Held, or cancelled, suppressed or erased by the controller: nothing recorded.
        sending = True
        embed = reminder_embed(row) if kind == 'remind' and private else None
        result = await send_once(fri, {'id': row['id'], 'target_id': row['channel_id'], 'body': text},
                                 embed=embed.to_dict() if embed else None,
                                 users=() if private or kind == 'checkin' else (user,))
        message_id = str(int(result['id']))
        return 'sent'
    failed = (commands.UserFeedbackCheckFailure, discord.HTTPException, httpx.HTTPError, ValueError, KeyError, OSError, TimeoutError)
    try:
        state = await attempt()
    except failed:
        state = 'uncertain' if sending else 'failed'
        if not sending:  # Whatever ended it meanwhile (an edit, delete, withdrawal, erasure) wipes it as cancelled, not failed.
            with contextlib.suppress(*failed):
                state = state if await ready() else 'cancelled'
    if state is None or held or stopped:
        return
    receipt = {'lease': row['lease'], 'state': state, 'message_id': message_id}
    path = directory/(row['id']+'.json')
    private_json(path, receipt)
    with contextlib.suppress(ControllerRejected):  # Erased meanwhile.
        await fri.api('POST', f"/social/tasks/{row['id']}/finish", receipt)
    path.unlink(missing_ok=True)
