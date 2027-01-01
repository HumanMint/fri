"""Private, member-bound controls for a member's exact personal preferences."""

import uuid

import discord

from . import feedback as commands
from .fri_context import discord_source
from .fri_member_summary import usable as summaries_usable
from .fri_memory import clip, note_place, profiled, units
from .fri_reports import privacy_change
from .previews import erasures

NO_MENTIONS = discord.AllowedMentions.none()
SHOWN = 25  # Discord's limit for one select menu.
# What asks once before it happens: the question, what follows from a yes, and the yes.
ASKS = {'share': ('Share it server-wide?', 'i could then bring it up in any channel of the server, where others can read it.',
                  'Yes, share server-wide'),
        'remove': ('Remove this note?', 'our recent saved chats where it showed go too.', 'Yes, remove it'),
        'clear': ('Clear my summary?', 'our saved chats across the server go too.', 'Yes, clear it'),
        'cancel': ('Cancel this?', '', 'Yes, cancel it')}
OPEN = r'fri:memory:open:(?P<member>[0-9]{1,20})'


def scope_for(cog, interaction):
    parent = getattr(interaction.channel, 'parent_id', None) or interaction.channel_id
    return {'guild_id': str(interaction.guild_id or cog.guild_id), 'user_id': str(interaction.user.id),
            'channel_id': str(parent if interaction.guild_id else cog.workshop_id),
            'conversation_id': 'private:'+str(interaction.channel_id)}


def ours(scope):
    """The scope as the tasks routes take it: only where and whose, none of the panel's own switches."""
    return {key: scope[key] for key in ('guild_id', 'user_id', 'channel_id', 'conversation_id')}


def launched(cog, interaction):
    """The scope of the conversation an Edit my memory button sits in, rebuilt from the click as Fri.talk built
    its reply's: a DM is the member's private chat, a server channel or thread its public one."""
    if interaction.guild_id is None:
        return scope_for(cog, interaction)
    parent = getattr(interaction.channel, 'parent_id', None) or interaction.channel_id
    return {'guild_id': str(interaction.guild_id), 'user_id': str(interaction.user.id), 'channel_id': str(parent),
            'conversation_id': 'public:'+str(interaction.channel_id)}


async def allowed(cog, interaction, scope, *, message=True, tell=False):
    """Whether this click or form is the member's own, here, still. `tell`: a failed member lookup says so (see
    fri_buttons.unchecked); every other refusal stays quiet."""
    if (str(interaction.user.id) != scope['user_id'] or
            str(interaction.channel_id) != scope['conversation_id'].split(':', 1)[1]):
        return False
    if message and getattr(getattr(interaction.message, 'author', None), 'id', None) != cog.user.id:
        return False
    if interaction.guild_id is not None and (str(interaction.guild_id) != scope['guild_id'] or
                                             not cog.agent.allowed(interaction.channel)):
        return False
    member = await cog.agent.member(interaction.user.id, fresh=True, guild_id=int(scope['guild_id']))
    if not member:
        if tell:
            from .fri_buttons import unchecked
            await unchecked(interaction)
        return False
    if interaction.guild_id:
        permissions = interaction.channel.permissions_for(member)
        return bool(permissions.view_channel and permissions.read_message_history)
    return True


def forgets(agent):
    """Every member's "forget me"s taken in here so far, by ID as text (see Agent.forget): what makes a listing read
    before them stale. A member's own memory control isn't one."""
    return erasures(agent, 'erased')


def channel_generation(cog):
    """Where channel withdrawals stand (see ChannelWithdrawals.generation): one accepted since moves it, and a listing
    read before it may hold the channel's words."""
    return cog.agent.channel_withdrawals.generation


def withdrawals(cog):
    """Where the withdrawals Fri holds stand (see SavedTurns): one queued or taken back since, or their record
    failing to read, moves it."""
    turns = cog.agent.saved_turns
    return turns.generation, next(reversed(turns.marked.values()), None), turns.closed()


async def show(cog, interaction, scope=None, *, state=None, selected=None, notice='', confirm=None, erased=None,
               channels=None, page=0):
    """My memory, as Gene lists it. `state`: the listing as an earlier answer read it, with `erased`, every member's
    "forget me"s here (see forgets), and `channels`, where channel withdrawals stood (see channel_generation), from
    before that read, so one taken in since still counts (fri #315, #372)."""
    scope = profiled(cog, scope or scope_for(cog, interaction))
    # Taken before anything here waits, the membership lookup included (fri #315), unless the listing came with its own.
    baselines = dict(erased) if state is not None and erased is not None else forgets(cog.agent)
    before = channels if state is not None and channels is not None else channel_generation(cog)
    if not await allowed(cog, interaction, scope, message=False, tell=True):
        return
    state = state or await cog.api('POST', '/chat/memory/notes', scope)
    state = await screened(cog, scope, state)
    if state.get('summary') and not summaries_usable(cog):  # As a request would use it (fri #354).
        state = {**state, 'summary': None}
    screening = withdrawals(cog)  # As the screen just left them, with nothing awaited between (fri #322).
    lines = [notice] if notice else []
    lines.append('memory is off, so i keep nothing. “fri remember me again” turns it on.' if not state['enabled'] else
                 'memory is on. a note lasts 90 days.' if state['entries'] else
                 'memory is on, but there are no notes yet. tell me something to remember, like “call me Sam”.')
    summary = state.get('summary')
    # Fri's own words, kept apart from the member's: it's the one thing here a model wrote.
    about = (f"**What we’ve talked about lately**\n{discord.utils.escape_markdown(summary['text'])}\n(my words, from channels "
             f"everyone here can read · until <t:{int(summary['expires_at'])}:d>)") if summary else ''
    turns = cog.agent.saved_turns

    async def listed_tasks():
        return (await cog.api('POST', '/social/tasks/list', {**ours(scope), 'include_recent': False})).get('items', [])
    # Like the notes: none while the withdrawals record can't be read, and none whose message is being taken back.
    tasks = [] if not state['enabled'] or turns.closed() else [
        task for task in await listed_tasks() if not (task.get('summary_derived') and (not summaries_usable(cog) or turns.withholding())) and
        not (turns.withholding() and task.get('source_id') in turns.marked)]
    view = MemoryView(cog, scope, state, selected, confirm=confirm, page=page, tasks=tasks,
                      panel=bool(interaction.guild_id) and scope['conversation_id'].startswith('private:'))
    page_entries = state['entries'][view.page*SHOWN:(view.page+1)*SHOWN]
    listed = ['**Your notes**' + (f" · page {view.page+1} of {(len(state['entries'])+SHOWN-1)//SHOWN}" if len(state['entries']) > SHOWN else '')]
    for entry in page_entries:
        line = f"• {discord.utils.escape_markdown(entry['evidence'])} · {place(cog, scope, entry)} · until <t:{int(entry['expires_at'])}:d>"
        # Room for the chosen note and what's coming up inside an embed's 4096.
        if units('\n\n'.join([*lines, about])+'\n'.join([*listed, line])) > 3000:
            break
        listed.append(line)
    shown = page_entries[:len(listed)-1]
    if len(shown) < len(page_entries):
        listed.append('choose a note below to see or change it.')
    if view.selected:
        if view.selected not in shown:
            listed.append('chosen: '+discord.utils.escape_markdown(view.selected['evidence']))
        listed.append('changing or removing it also clears our recent saved chats where it showed.')
    lines += ['\n'.join(listed)] * bool(state['entries']) + [about] * bool(summary)
    if tasks:  # Scheduled tasks and check-ins: Fri's, for this member, with a way to cancel each.
        coming = ['**Coming up**']
        for task in tasks:
            where = task.get('conversation_id', scope['conversation_id'])
            site = 'this DM' if where.startswith('private:') else 'a server channel' if scope['conversation_id'].startswith('private:') else 'this channel'
            line = (f"• {task['kind'].replace('_', ' ')} · {discord.utils.escape_markdown(discord.utils.escape_mentions(clip(task['body'], 100)))}"
                    f" · {site} · <t:{int(task['due'])}:f>")
            if units('\n\n'.join(lines)+'\n'.join([*coming, line])) > 3700:
                break
            coming.append(line)
        lines.append('\n'.join(coming))
    title = 'My memory'
    if view.asking:  # Only the question, and what it's about.
        title, lines = ASKS[view.asking][0], [discord.utils.escape_markdown(discord.utils.escape_mentions(view.about)), ASKS[view.asking][1]]
    from .fri_panel import HomeView, card, reply
    # Whose words the summary drew on, and which summary it is, as the chat context a request reads them (fri #315).
    drawn = (await cog.api('POST', '/chat/context', scope)).get('member_summary') or {} if summary else None
    authors = {str(interaction.user.id), *(str(row['user_id']) for row in (drawn or {}).get('provenance') or []),
               *(member for task in tasks for member in task.get('dep_users', ()))}
    moved = []

    def unmoved():
        now = forgets(cog.agent)
        if not all(now.get(member, 0) == baselines.get(member, 0) for member in authors):
            return False
        # And no withdrawal taken in here since the screen (fri #322): one still on its way to Gene, which accepts
        # the summary's generation until it arrives, or just taken, may be of a message under the summary or a note,
        # and only reading the listing again can tell. Held back until then; nothing listed rests on none. A summary
        # listed only while one may be shown at all (fri #354).
        if (summary or any(task.get('summary_derived') for task in tasks)) and not summaries_usable(cog):
            return False
        return (withdrawals(cog) == screening and channel_generation(cog) == before) or not (summary or state['entries'] or tasks)

    async def stands():
        """Gene's word that the listing still stands: their revision as it was read under. With a summary, Gene's
        check of it as a turn would carry it: their revision, the revisions of everyone it drew on, and its
        generation, so one it dropped since (an erasure of theirs, a message taken back) counts (fri #315)."""
        if tasks and {(task['id'], task['body']) for task in tasks} - {(task['id'], task['body']) for task in await listed_tasks()}:
            return False  # One went (another member's erasure wiped it) since it was listed.
        if drawn is None:
            return await cog.agent.revision(interaction.user.id) == state['revision']
        if drawn.get('text') != summary.get('text'):  # Not the one listed, so it can't be checked: as if moved.
            return False
        await cog.api('POST', '/chat/turn/check', {
            **scope, 'source': discord_source(interaction).model_dump(), 'revision': state['revision'],
            'input': 'My memory', 'reply': '', 'model': 'none', 'effort': 'none',
            'provenance': list(drawn.get('provenance') or []),
            **({'summary_generation': drawn['generation']} if drawn.get('generation') is not None else {})})
        return True

    async def still():
        """Once the panel's lock is taken, right before the listing shows (fri #302): the "forget me"s here, since it
        was read, of the member and of everyone their summary drew on, and the withdrawals taken in here since its
        screen, then Gene's word, then those here again, with nothing awaited after that. Anything that can't be
        checked counts as moved."""
        try:
            stood = unmoved() and await stands() and unmoved()
        except (commands.UserFeedbackCheckFailure, KeyError, TypeError):
            stood = False
        if not stood:
            moved.append(True)
        return stood
    await reply(cog, interaction, embed=card(title, '\n\n'.join(filter(None, lines))), view=view, still=still)
    if moved:  # Nothing of it shown: they ask again, and it's read as it is now.
        from .fri import PANEL_SKIPPED
        view.stop()
        await reply(cog, interaction, PANEL_SKIPPED, view=HomeView(cog, interaction.user.id))


async def screened(cog, scope, state):
    """What My memory may list now: not a note a withdrawal still on its way holds, nor the summary then, as a request
    couldn't read them (fri #215). Asked again with where each note came from, and with the member's chat context, only
    while something is held back."""
    turns = cog.agent.saved_turns
    if turns.closed():  # A withdrawals record couldn't be read: nothing saved shows.
        return turns.screen(None, state)
    if not turns.withholding():
        return state
    asked = {**scope, 'sources': True}
    if any('sources' not in entry for entry in state['entries']):
        state = await cog.api('POST', '/chat/memory/notes', asked)
    context = await cog.api('POST', '/chat/context', asked)
    from .fri_memory import place_notes
    return turns.screen(place_notes(cog.get_channel, context, scope['conversation_id']), state, scope.get('user_id'))


def place(cog, scope, entry):
    return 'everywhere here' if entry['scope'] == 'server' else note_place(cog.get_channel, entry['scope'], scope['conversation_id'],
                                                                          public=scope['conversation_id'].startswith('public:'))


class MemoryOpen(discord.ui.DynamicItem[discord.ui.Button], template=OPEN):
    """Edit my memory, under a reply that showed it. Found again by its custom ID, so a timeout or a restart doesn't
    kill it. It opens only the clicker's own memory, for the conversation it sits in, after every check the panel
    makes (see allowed)."""

    def __init__(self, member):
        self.member = int(member)
        super().__init__(discord.ui.Button(label='Edit my memory', custom_id=f'fri:memory:open:{self.member}'))

    @classmethod
    async def from_custom_id(cls, interaction, item, match):
        return cls(match['member'])

    async def callback(self, interaction):
        from .fri_buttons import not_yours, tell
        cog = interaction.client
        if interaction.user.id != self.member:
            return await not_yours(interaction)
        scope = launched(cog, interaction)
        if not await allowed(cog, interaction, scope):
            return await tell(interaction, 'can’t open that from here anymore.')
        await show(cog, interaction, scope)


class MemoryLauncher(discord.ui.View):
    """A reply's Edit my memory button (see MemoryOpen). No timeout: discord.py drops a dynamic item's
    registration when a view holding one stops."""

    def __init__(self, scope):
        super().__init__(timeout=None)
        self.add_item(MemoryOpen(scope['user_id']))


class MemoryView(discord.ui.View):
    def __init__(self, cog, scope, state, selected=None, *, confirm=None, page=0, tasks=(), panel=False):
        super().__init__(timeout=600)
        self.cog, self.scope = cog, scope
        self.state = state
        self.page = max(0, min(page, (len(state['entries'])-1)//SHOWN))
        self.selected = next((row for row in state['entries'] if row['id'] == selected), None)
        # confirm: (one of ASKS, the task's ID if it's one). Gone meanwhile, there's nothing to ask and the list shows.
        self.asking, self.task = confirm or (None, None)
        note = (self.selected or {}).get('evidence')
        self.about = {'share': note, 'remove': note, 'clear': (state.get('summary') or {}).get('text'), 'cancel': next(
            (clip(task['body'] or task['kind'], 100) for task in tasks if task['id'] == self.task), None)}.get(self.asking)
        if self.about is None:
            self.asking = None
        else:
            self.press(ASKS[self.asking][2], {'share': self.share, 'remove': self.remove, 'clear': self.clear_summary,
                                              'cancel': self.cancel_task}[self.asking], discord.ButtonStyle.danger)
            self.press('Keep it', self.keep_it)
            return
        if state['entries']:
            choose = discord.ui.Select(placeholder='Change a note',
                custom_id='fri:memory:choose:'+uuid.uuid4().hex, options=[discord.SelectOption(
                    label=clip(row['evidence'], 100), value=str(row['id']),
                    description=clip(row['category']+' · '+place(cog, scope, row), 100),
                    default=row['id'] == selected) for row in state['entries'][self.page*SHOWN:(self.page+1)*SHOWN]])
            async def choose_entry(interaction):
                if await self.interaction_check(interaction):
                    await show(cog, interaction, scope, selected=int(choose.values[0]), page=self.page)
            choose.callback = choose_entry
            self.add_item(choose)
        if tasks:
            cancel = discord.ui.Select(placeholder='Cancel something coming up', custom_id='fri:memory:cancel_task:'+uuid.uuid4().hex,
                options=[discord.SelectOption(label=clip(task['body'] or task['kind'], 100), value=task['id'],
                                              description=clip(task['kind'].replace('_', ' ')+' · '+task['state'], 100)) for task in tasks[:SHOWN]])

            async def pick_task(interaction):
                await self.ask(interaction, 'cancel', cancel.values[0])
            cancel.callback = pick_task
            self.add_item(cancel)
        private = scope['conversation_id'].startswith('private:')
        if state.get('summary') and private:
            self.press('Edit summary', self.rewrite_summary)
            self.press('Clear summary', lambda interaction: self.ask(interaction, 'clear'))
        if self.selected:
            self.press('Remove note', lambda interaction: self.ask(interaction, 'remove'))
            self.press('Edit note', self.replace)
            if private:
                # Only the member's press moves a note between their profile and this private chat.
                # Sharing widens who sees a note, so it takes a second press; keeping it here narrows, so it doesn't.
                if self.selected.get('scope') == 'server':
                    self.press('Keep here only', self.keep)
                else:
                    self.press('Share server-wide', lambda interaction: self.ask(interaction, 'share'))
        if panel:  # Opened from /fri, not from a DM or a reply's button.
            from .fri_panel import add_exits, ask, forget_chats, show_home

            async def forget(interaction):
                await ask(cog, interaction, 'Forget our chats?', 'this clears our saved chats and my summary, and cancels your '
                          'reminders and scheduled tasks.\n\nyour notes stay. discord posts and backups stay too.',
                          'Yes, forget them', lambda press: forget_chats(cog, press), lambda press: show(cog, press), no='Keep them')
            self.press('Forget my chats', forget, discord.ButtonStyle.danger, row=3)
            add_exits(self, cog, show_home)

        if len(state['entries']) > SHOWN:
            for label, offset in (('previous', -1), ('next', 1)):
                turn = discord.ui.Button(label=label, custom_id=f'fri:memory:{label}:'+uuid.uuid4().hex,
                                         disabled=self.page+offset < 0 or (self.page+offset)*SHOWN >= len(state['entries']))

                async def turn_page(interaction, offset=offset):
                    if await self.interaction_check(interaction):
                        await show(cog, interaction, scope, page=self.page+offset)
                turn.callback = turn_page
                self.add_item(turn)

    def press(self, label, callback, style=discord.ButtonStyle.secondary, row=None):
        button = discord.ui.Button(label=label, style=style, row=row)
        button.callback = callback
        self.add_item(button)

    async def interaction_check(self, interaction):
        return await allowed(self.cog, interaction, self.scope, tell=True)

    async def remove(self, interaction):
        if await self.interaction_check(interaction):
            await change(self, interaction, '/chat/memory/notes/'+str(self.selected['id']), {'action': 'remove'},
                         'removed that note.')

    async def ask(self, interaction, what, task=None):
        if await self.interaction_check(interaction):
            await show(self.cog, interaction, self.scope, selected=self.selected and self.selected['id'], confirm=(what, task), page=self.page)

    async def keep_it(self, interaction):
        if await self.interaction_check(interaction):
            await show(self.cog, interaction, self.scope, page=self.page)

    async def cancel_task(self, interaction):
        if not await self.interaction_check(interaction):
            return
        try:
            with privacy_change(self.cog.agent):  # Owner reports wait for it (fri #390).
                row = await self.cog.api('POST', '/social/tasks/'+self.task+'/cancel', {
                    **ours(self.scope), 'source': discord_source(interaction).model_dump(), 'revision': self.state['revision'], 'interaction': True})
            notice = ('cancelled it.' if row['state'] == 'cancelled' else
                      'that one is already going out, so it can’t be cancelled.' if row['state'] == 'sending' else
                      f"that one is already {row['state']}.")
        except commands.UserFeedbackCheckFailure as exc:
            notice = str(exc)
        await show(self.cog, interaction, self.scope, notice=notice, page=self.page)

    async def share(self, interaction):
        await self.move(interaction, 'share', 'shared that note across the server.')

    async def keep(self, interaction):
        await self.move(interaction, 'keep', 'that note stays here now, out of the server.')

    async def move(self, interaction, action, notice):
        if await self.interaction_check(interaction):
            await change(self, interaction, '/chat/memory/notes/'+str(self.selected['id']), {'action': action}, notice,
                         # It no longer shows in the server, so nothing Fri holds there may keep it.
                         forget=action == 'keep')

    async def replace(self, interaction):
        if await self.interaction_check(interaction):
            await interaction.response.send_modal(EditMemory(self))

    async def rewrite_summary(self, interaction):
        if await self.interaction_check(interaction):
            await interaction.response.send_modal(EditSummary(self))

    async def clear_summary(self, interaction):
        if await self.interaction_check(interaction):
            await change(self, interaction, '/chat/memory/summary', {'action': 'remove', 'text': ''}, 'cleared my summary.')


async def change(view, interaction, path, payload, notice, forget=True):
    """The member's press on a note or Fri's summary, and My memory as Gene answers it. `forget`: their saved chats go too."""
    try:
        erased, channels = forgets(view.cog.agent), channel_generation(view.cog)  # Before it's read (fri #315).
        with privacy_change(view.cog.agent):  # Owner reports wait for it (fri #390).
            state = await view.cog.api('POST', path, {
                **view.scope, 'source': discord_source(interaction).model_dump(), 'revision': view.state['revision'], **payload})
        if forget:
            view.cog.agent.forget(interaction.user.id)
        await show(view.cog, interaction, view.scope, state=state, notice=notice, erased=erased, channels=channels, page=view.page)
    except commands.UserFeedbackCheckFailure as exc:
        await show(view.cog, interaction, view.scope, notice=str(exc), page=view.page)


class EditSummary(discord.ui.Modal):
    def __init__(self, view):
        super().__init__(title='Edit my summary', custom_id='fri:memory:rewrite:'+uuid.uuid4().hex, timeout=600)
        self.view = view
        self.summary = discord.ui.TextInput(label='What we’ve talked about lately', style=discord.TextStyle.paragraph,
                                            default=view.state['summary']['text'], min_length=5, max_length=500)
        self.add_item(self.summary)

    async def interaction_check(self, interaction):
        return await allowed(self.view.cog, interaction, self.view.scope, message=False, tell=True)

    async def on_submit(self, interaction):
        if await self.interaction_check(interaction):
            await change(self.view, interaction, '/chat/memory/summary',
                         {'action': 'replace', 'text': self.summary.value}, 'updated my summary.')


class EditMemory(discord.ui.Modal):
    def __init__(self, view):
        super().__init__(title='Edit note', custom_id='fri:memory:edit:'+uuid.uuid4().hex, timeout=600)
        self.view = view
        self.preference = discord.ui.TextInput(label={
            'projects': 'What you’re doing, e.g. I’m working on a mod', 'avoid': 'What not to bring up, e.g. no spoilers',
            'preferences': 'A note, e.g. call me Dan or I’m EST'}.get(view.selected['category'],
                                                                             'A note in your own words, e.g. I like chess'),
            default=view.selected['evidence'], min_length=3 if view.selected['category'] in ('preferences', 'avoid') else 5, max_length=180)
        self.add_item(self.preference)

    async def interaction_check(self, interaction):
        return await allowed(self.view.cog, interaction, self.view.scope, message=False, tell=True)

    async def on_submit(self, interaction):
        if await self.interaction_check(interaction):
            await change(self.view, interaction, '/chat/memory/notes/'+str(self.view.selected['id']),
                         {'action': 'replace', 'evidence': self.preference.value}, 'updated that note.')
