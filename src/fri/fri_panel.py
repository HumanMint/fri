"""Trusted Fri conversation, request and owner controls."""

from __future__ import annotations

import logging
import re

import discord

from . import feedback as commands
from .fri_memory import clip
from .fri_notices import notice_text
from .fri_provider import keyed, route
from .fri_reviews import allowed_text
from .panels import PrivatePanels, defer_panel, is_private
from .subscription import SubscriptionError

LOG = logging.getLogger('fri.panel')
HELLO = 'hey. only you can see this menu.\n\nout in the channels, say “fri”, mention me or reply to me.'
# The owner's coding switch, by what the controller says it is now.
CODING = {
    'none': '**Coding can’t start yet.** nothing here can build code, so the switch only saves your choice.',
    'off': '**Coding is off.** i won’t start anything new. bugs and requests still reach you, and a try that’s already '
           'running will finish.',
    'waiting': '**Coding is on**, as soon as the update that’s running is done.',
    'on': '**Coding is on.** i fix bugs by myself and build the features you tap.'}
# How a request is going, by the controller's state.
STATES = {'awaiting_owner': 'waiting for a yes', 'queued': 'up next', 'building': 'being built',
          'review': 'ready for the owner to check', 'approved': 'approved, not live yet', 'deploying': 'going live',
          'deployed': 'live', 'failed': 'didn’t work', 'needs_attention': 'needs a look', 'rejected': 'not happening',
          'closed': 'closed'}
NO_MENTIONS = discord.AllowedMentions.none()


def actor(interaction):
    return {'guild_id': str(interaction.guild_id), 'user_id': str(interaction.user.id)}


def source_url(interaction, message):
    if message is None or getattr(getattr(message, 'flags', None), 'ephemeral', False):
        return ''
    return f'https://discord.com/channels/{interaction.guild_id}/{interaction.channel_id}/{message.id}'


def card(title, description):
    return discord.Embed(title=title, description=description[:4000], color=0x5865F2)


def stands(state, owner):
    words = STATES.get(state, state.replace('_', ' '))
    return words.replace('the owner', 'you') if owner else words


def model_name(model):
    """A model's ID as people say it: claude-opus-5-6 is Claude Opus 5.6."""
    return re.sub('^Gpt ', 'GPT-', re.sub(r'(\d)-(?=\d)', r'\1.', model).replace('-', ' ').title())


def side(provider):
    return 'Claude' if provider == 'claude' else 'OpenAI' if keyed() else 'ChatGPT'


def answers(cog, state, model, effort):
    """What answers now and, second, its backup, as route() picks them: the card's lines, without Claude while it's skipped."""
    order = [choice for choice in route(state, model, effort) if choice[0] != 'claude' or not cog.chat.latched()]
    lines = [f'**{model_name(order[0][1])}** answers, thinking: {order[0][2]}.']
    if state.get('claude_spend_guard') is True:
        lines.append('Claude reached this month’s spending limit. it’s back next month.')
    elif len(order) < 2:
        lines.append('Claude isn’t working right now, so i skip it and try again in a while.')
    else:
        lines.append(f'if {side(order[0][0])} can’t, the backup does: **{model_name(order[1][1])}**, thinking: {order[1][2]}.')
    return lines


def sessions(cog):
    if not hasattr(cog, 'private_panels'):
        cog.private_panels = PrivatePanels()
    return cog.private_panels


async def reply(cog, interaction, text=None, *, verbatim=False, **kwargs):
    panels = sessions(cog)
    view = kwargs.pop('view', None) or panels.current_view(interaction) or ScopedView(cog, interaction.user.id)
    return await panels.show(interaction, content=text if verbatim or text is None else notice_text(text), view=view, **kwargs)


async def notice(interaction, text):
    text = notice_text(text)
    if interaction.response.is_done():
        message = await interaction.followup.send(content=text, ephemeral=True, allowed_mentions=NO_MENTIONS, wait=True)
        await message.delete(delay=10)
    else:
        await interaction.response.send_message(content=text, ephemeral=True, allowed_mentions=NO_MENTIONS, delete_after=10)


async def authorized(cog, interaction, user_id=None, owner=False):
    # Component and modal callbacks don't pass the command tree's interaction_check.
    channel = getattr(interaction.channel, 'parent_id', None) or interaction.channel_id
    in_scope = channel == cog.workshop_id or (getattr(cog, 'agent', None) and cog.agent.allowed(interaction.channel))
    if interaction.guild_id != cog.guild_id:
        return False  # Another server hears nothing about this one.
    if not in_scope:  # Discord lists /fri in every channel here: say where it opens instead of failing silently.
        await notice(interaction, f'Open /fri in <#{cog.workshop_id}> or a channel where Fri chats.')
        return False
    if user_id is not None and interaction.user.id != user_id:
        await notice(interaction, 'This menu belongs to another person. Open your own Fri panel.')
        return False
    if owner and not await cog.is_owner(interaction.user):
        await notice(interaction, 'Only Fri’s owner can use these settings.')
        return False
    return True


def add_exits(view, cog, back):
    """Home or Back, and Close, as the last row of any of the panel's screens."""
    if back:
        leave = discord.ui.Button(label='Home' if back is show_home else 'Back', row=4)
        leave.callback = lambda interaction: back(cog, interaction)
        view.add_item(leave)
    close = discord.ui.Button(label='Close', row=4)

    async def dismiss(interaction):
        await defer_panel(interaction)
        panels = sessions(cog)
        entry = panels.entries.get(panels.key(interaction))
        if entry and entry.view is view:
            entry.interaction = interaction
        await panels.close(panels.key(interaction), view)
    close.callback = dismiss
    view.add_item(close)


async def show_home(cog, interaction, notice=None):
    await reply(cog, interaction, notice, embed=card('Fri', HELLO), view=HomeView(cog, interaction.user.id))


class ScopedView(discord.ui.View):
    def __init__(self, cog, user_id=None, *, owner=False, timeout=600, back=show_home):
        super().__init__(timeout=timeout)
        self.cog, self.user_id, self.owner = cog, user_id, owner
        if user_id is not None:
            add_exits(self, cog, back)

    async def interaction_check(self, interaction):
        return await authorized(self.cog, interaction, self.user_id, self.owner)

    async def on_timeout(self):
        if self.user_id is not None:
            await sessions(self.cog).close((self.cog.guild_id, self.user_id), self)

    async def on_error(self, interaction, error, item):
        LOG.warning('Panel action failed: %s', type(error).__name__)
        detail = str(error) if isinstance(error, (commands.UserFeedbackCheckFailure, SubscriptionError)) else 'That action did not complete. Try again shortly.'
        # The card stays under the answer, so what's set is still there to read.
        shown = interaction.message.embeds if is_private(interaction) else None
        await reply(self.cog, interaction, detail[:1500], embed=shown[0] if shown else None)


async def ask(cog, interaction, title, text, yes, act, keep, *, no='Keep it', style=discord.ButtonStyle.danger, owner=False):
    """One question before something is deleted or approved: `act` only on the yes, else `keep`, the screen before."""
    view = ScopedView(cog, interaction.user.id, owner=owner).clear_items()
    for label, look, then in ((yes, style, act), (no, discord.ButtonStyle.secondary, keep)):
        button = discord.ui.Button(label=label, style=look)
        button.callback = then
        view.add_item(button)
    await reply(cog, interaction, embed=card(title, text), view=view)


class InputModal(discord.ui.Modal):
    def __init__(self, cog, interaction, kind):
        titles = {'chat': 'Chat with Fri', 'request': 'New request', 'memory': 'Add a server fact'}
        super().__init__(title=titles[kind], timeout=600)
        self.cog, self.kind, self.user_id = cog, kind, interaction.user.id
        self.original = interaction.message
        labels = {'chat': 'What’s on your mind?', 'request': 'What feature or fix would you like?',
                  'memory': 'A small fact i may tell anyone here'}
        self.value = discord.ui.TextInput(label=labels[kind], max_length=1000 if kind == 'memory' else 4000,
                                         style=discord.TextStyle.paragraph)
        self.add_item(self.value)

    async def interaction_check(self, interaction):
        return await authorized(self.cog, interaction, self.user_id, self.kind == 'memory')

    async def on_submit(self, interaction):
        if self.kind == 'chat':
            await self.cog.chat_interaction(interaction, self.value.value)
            return
        await defer_panel(interaction)
        payload = {**actor(interaction), 'body': self.value.value,
                   'source_url': source_url(interaction, self.original)}
        if self.kind == 'memory':
            await self.cog.api('POST', '/memory', payload)
            await show_facts(self.cog, interaction, 'saved.')
        else:
            channel = getattr(interaction.channel, 'parent_id', None) or interaction.channel_id
            # Typed by the member alone: no one else's words, so the controller may show its title to them.
            payload.update(source_id=str(interaction.id), channel_id=str(channel), provenance=[])
            await self.cog.api('POST', '/requests', payload)
            await show_requests(self.cog, interaction, 'sent to the owner. it only gets built if they say yes.')

    async def on_error(self, interaction, error):
        await ScopedView.on_error(self, interaction, error, None)


async def show_requests(cog, interaction, notice=None):
    view = ScopedView(cog, interaction.user.id)
    new = discord.ui.Button(label='New request', style=discord.ButtonStyle.primary, row=0)
    new.callback = lambda event: event.response.send_modal(InputModal(cog, event, 'request'))
    view.add_item(new)
    await defer_panel(interaction)
    # A member's own 20 newest, asked for as such: the server's 20 newest may hold none of theirs.
    jobs = await cog.api('GET', '/requests' if await cog.is_owner(interaction.user) else f'/requests?user_id={interaction.user.id}')
    if not jobs:
        await reply(cog, interaction, notice, view=view, embed=card(
            'Requests', 'nothing here yet. ask for a feature or a fix and it goes to the owner first.'))
        return
    owner = await cog.is_owner(interaction.user)
    select = discord.ui.Select(placeholder='See a request', row=1, options=[discord.SelectOption(
        label=clip(' '.join(j['body'].split()), 100) or 'a request', value=j['id'],
        description=stands(j['state'], owner)) for j in jobs])

    async def selected(event, page=0):
        await defer_panel(event)
        job = await cog.api('GET', '/requests/' + select.values[0])
        owner = await cog.is_owner(event.user)
        if job['user_id'] != str(event.user.id) and not owner:
            return
        body = discord.utils.escape_markdown(discord.utils.escape_mentions(job['body']))
        pages = [body[start:start + 1500] for start in range(0, len(body), 1500)] or ['']
        page = min(max(page, 0), len(pages) - 1)
        lines = [pages[page]]
        if len(pages) > 1:
            lines.append(f'page {page + 1} of {len(pages)}')
        lines.append(job.get('progress') or '')
        controls = ScopedView(cog, event.user.id, back=show_requests)

        def add(label, callback, style=discord.ButtonStyle.secondary, row=0):
            button = discord.ui.Button(label=label, style=style, row=row)
            button.callback = callback
            controls.add_item(button)

        def turn(target):
            return lambda press: selected(press, target)

        def decide(path, payload, answer):
            """The owner's press on this request, checked again here and by the controller."""
            async def decided(press):
                if not await authorized(cog, press, event.user.id, owner=True):
                    return
                await defer_panel(press)
                result = await cog.api('POST', f"/requests/{job['id']}/{path}", {**actor(press), **payload})
                await show_requests(cog, press, answer(result))
            return decided
        if job['state'] == 'awaiting_owner' and owner:
            from .state.reviews import request_reference
            if page == len(pages) - 1:
                add('Build it', decide('review', {'phase': 'intake', 'reference': request_reference(job), 'decision': 'approve'},
                                       lambda result: allowed_text(result.get('coding'))), discord.ButtonStyle.primary)
            lines.append('nothing gets built until you say yes.' if page == len(pages) - 1 else 'read to the end to say yes.')
        proposal = job.get('proposal')
        if proposal:
            lines.append(f"**What changed:** {proposal.get('summary', '')[:800]}")
            url = proposal.get('url', '')
            if url.startswith('https://github.com/HumanMint/gene/'):
                controls.add_item(discord.ui.Button(label='See the change', url=url, row=0))
            if job['state'] == 'review' and owner:
                async def review(press):
                    if not await authorized(cog, press, event.user.id, owner=True):
                        return
                    built = f"built by {model_name(job['model'])}, thinking: {job.get('effort', '')}\n" if job.get('model') else ''
                    await ask(cog, press, 'Approve exactly this change?', 'only say yes once you’ve looked at the change. a '
                              f"maintainer will release it.\n\n{built}request `{job['id']}`\nchange `{proposal['sha']}`", 'Yes, approve it',
                              decide('approve', {'sha': proposal['sha']}, lambda _: 'approved. a maintainer will release it.'),
                              turn(page), no='Not yet', style=discord.ButtonStyle.success, owner=True)
                add('Approve', review, discord.ButtonStyle.primary)
        if job.get('result'):
            lines.append(job['result'][:700])
        if job['state'] in ('awaiting_owner', 'queued', 'review') and owner:
            add('Say no', decide('reject', {}, lambda _: 'ok, that one’s not happening.'), discord.ButtonStyle.danger)
        add('Refresh', turn(page), row=1)
        for label, target in [('Previous page', page - 1), ('Next page', page + 1)]:
            if 0 <= target < len(pages):
                add(label, turn(target), row=1)
        title = stands(job['state'], owner)
        await reply(cog, event, embed=card(title[0].upper() + title[1:], '\n\n'.join(filter(None, lines))), view=controls)
    select.callback = selected
    view.add_item(select)
    await reply(cog, interaction, notice, embed=card('Requests', 'ask for something new, or see how one is going.'), view=view)


async def show_settings(cog, interaction):
    await defer_panel(interaction)
    state = await cog.api('GET', '/status')
    jobs = ' · '.join(f'{n} {stands(name, True)}' for name, n in state['jobs'].items()) or 'none yet'
    text = (f"{CODING[state['coding']]}\n\n{answers(cog, state, state['chat_model'], state['chat_effort'])[0]}\n\n"
            f"**Requests:** {jobs}\n**Gene’s version:** {state['active_sha'][:7] or 'unknown'}")
    await reply(cog, interaction, embed=card('Owner settings', text), view=SettingsView(cog, interaction.user.id, state['paused']))


class SettingsView(ScopedView):
    def __init__(self, cog, user_id, paused):
        super().__init__(cog, user_id, owner=True)
        self.paused = paused
        self.switch.label = 'Turn coding on' if paused else 'Turn coding off'

    @discord.ui.button(label='Model settings', row=0)
    async def chat_models(self, interaction, button):
        await show_chat_models(self.cog, interaction)

    @discord.ui.button(label='Server facts', row=0)
    async def facts(self, interaction, button):
        await show_facts(self.cog, interaction)

    @discord.ui.button(label='Usage', row=0)
    async def usage(self, interaction, button):
        await defer_panel(interaction)
        coding = await self.cog.api('POST', '/usage', actor(interaction))
        chatting = await self.cog.api('POST', '/chat/usage', actor(interaction))

        def count(value):
            return 'unknown' if value is None else f'{value / 1000:,.0f}k' if value >= 1000 else str(value)
        text = ''
        for label, rows in [('Chat', chatting), ('Coding', coding)]:
            text += f'**{label}**\n' + ('\n'.join(
                f"{model_name(r['model'])} · {r['attempts']} call{'s' * (r['attempts'] != 1)} · {count(r['input_tokens'])} tokens in "
                f"({count(r['cached_input_tokens'])} reused), {count(r['output_tokens'])} out"
                + (f" · {r['unknown_attempts']} not counted" if r['unknown_attempts'] else '') for r in rows) or 'nothing yet.') + '\n\n'
        text += ('this is what i counted, not your bill. [OpenAI’s own page](https://platform.openai.com/usage)' if keyed() else
                 'this is what i counted, not what’s left of your plan. [your plan’s limits](https://chatgpt.com/settings/usage)')
        await reply(self.cog, interaction, embed=card('Usage', text),
                    view=ScopedView(self.cog, interaction.user.id, owner=True, back=show_settings))

    @discord.ui.button(label='Turn coding off', row=1)
    async def switch(self, interaction, button):
        await defer_panel(interaction)
        await self.cog.api('POST', '/pause', {**actor(interaction), 'paused': not self.paused})
        await show_settings(self.cog, interaction)


async def show_facts(cog, interaction, notice=None):
    await defer_panel(interaction)
    rows = await cog.api('POST', '/memory/list', actor(interaction))
    text = '\n'.join('• ' + row['body'] for row in rows) or 'none yet.'
    await reply(cog, interaction, notice, view=FactsView(cog, interaction.user.id, rows), embed=card(
        'Server facts', 'things i may bring up with anyone here. only you can add or remove them.\n\n' + text))


class FactsView(ScopedView):
    def __init__(self, cog, user_id, rows):
        super().__init__(cog, user_id, owner=True, back=show_settings)
        if rows:
            select = discord.ui.Select(placeholder='Forget a fact', row=1, options=[
                discord.SelectOption(label=row['body'][:100], value=row['id']) for row in rows[:25]])

            async def forget(event):
                chosen = select.values[0]  # Kept with its question: another pick on the list changes the menu's own.

                async def forgotten(press):
                    await defer_panel(press)
                    await cog.api('POST', '/memory/' + chosen + '/forget', actor(press))
                    await show_facts(cog, press, 'forgot it.')
                fact = next(row['body'] for row in rows if row['id'] == chosen)
                await ask(cog, event, 'Forget this fact?', fact, 'Yes, forget it', forgotten,
                          lambda press: show_facts(cog, press), owner=True)
            select.callback = forget
            self.add_item(select)

    @discord.ui.button(label='Add a fact', style=discord.ButtonStyle.primary, row=0)
    async def remember(self, interaction, button):
        await interaction.response.send_modal(InputModal(self.cog, interaction, 'memory'))


async def forget_chats(cog, interaction):
    await defer_panel(interaction)
    from .fri_reports import privacy_change
    with privacy_change(getattr(cog, 'agent', None)):  # It deletes any pending report too (fri #385, #390).
        await cog.api('POST', '/chat/clear', actor(interaction))
    await show_home(cog, interaction, 'i cleared our saved chats and my summary, and cancelled your reminders and scheduled '
                    'tasks. your notes stay. “fri forget me” turns memory off and also erases your notes, saved work, plans '
                    'and plan votes. discord posts and backups stay.')


class HomeView(ScopedView):
    def __init__(self, cog, user_id=None):
        super().__init__(cog, user_id, timeout=None if user_id is None else 600, back=None)
        if user_id is None:  # Menus from before a restart: a button that has moved since opens this one.
            for moved in ('request', 'status', 'forget'):
                button = discord.ui.Button(label=moved, custom_id='fri:home:' + moved, row=3)
                button.callback = lambda event: show_home(cog, event, 'that button moved. here’s the menu as it is now.')
                self.add_item(button)
        elif user_id != cog.owner_id:
            self.remove_item(self.settings)

    @discord.ui.button(label='Chat with Fri', style=discord.ButtonStyle.primary, custom_id='fri:home:chat', row=0)
    async def chat(self, interaction, button):
        await interaction.response.send_modal(InputModal(self.cog, interaction, 'chat'))

    @discord.ui.button(label='My memory', custom_id='fri:home:memory', row=1)
    async def my_memory(self, interaction, button):
        await self.cog.chat_interaction(interaction, 'what do you remember about me?')

    @discord.ui.button(label='Requests', custom_id='fri:home:requests', row=1)
    async def requests(self, interaction, button):
        await show_requests(self.cog, interaction)

    @discord.ui.button(label='Owner settings', custom_id='fri:home:settings', row=2)
    async def settings(self, interaction, button):
        if await authorized(self.cog, interaction, owner=True):
            await show_settings(self.cog, interaction)


async def show_chat_models(cog, interaction, refresh=False, page=0, backup=False):
    await defer_panel(interaction)
    if refresh:
        models = await cog.chat.models()
        await cog.api('POST', '/chat/models/update', {**actor(interaction), 'models': models})
    state = {**await cog.api('GET', '/agent/state'), **await cog.api('POST', '/chat/models', actor(interaction))}
    lines = answers(cog, state, state['selected'], state['effort'])
    if backup:  # As it is while both can answer, so the spend guard or a skipped Claude doesn't hide it.
        first = state['model_provider']
        (_, model, _) = route({**state, 'provider': first, 'claude_spend_guard': False}, state['selected'], state['effort'])[1]
        picked = first == 'claude' and keyed()
        lines = [f'**{model_name(model)}** steps in when {side(first)} can’t answer.'
                 + ' i pick it to match the Claude model.' * picked]
        if first == 'claude':
            lines.append('below is the model OpenAI uses if you let it answer first. ' * picked + '“Automatic” for Claude follows it too.')
    await reply(cog, interaction, embed=card('Backup' if backup else 'Model settings', '\n\n'.join(lines)),
                view=ChatModelsView(cog, interaction.user.id, state, page, backup))


class ChatModelsView(ScopedView):
    """Who answers, its model and how hard it thinks; with `backup`, only the other side's model."""

    def __init__(self, cog, user_id, state, page=0, backup=False):
        super().__init__(cog, user_id, owner=True, back=show_chat_models if backup else show_settings)
        first, page_of = state['model_provider'], state['models'][page * 25:(page + 1) * 25]

        def menu(label, now, options, row, save):
            """A menu that says what it sets and what's set now, closed too. options: (value, name, note)."""
            current = next((name for value, name, _ in options if value == now), model_name(now))
            select = discord.ui.Select(placeholder=f'{label}: {current}', row=row, options=[discord.SelectOption(
                label=name, value=value, description=' · '.join(filter(None, (note, 'set now' if value == now else ''))) or None)
                for value, name, note in options])

            async def picked(event):
                await defer_panel(event)
                await save(event, select.values[0])
                await show_chat_models(cog, event, page=page, backup=backup)
            select.callback = picked
            self.add_item(select)

        async def route_to(event, **changes):  # On the version as it is now: the last press wins.
            latest = await cog.api('GET', '/agent/state')
            await cog.api('POST', '/agent/settings', {**actor(event), 'version': latest['version'], 'changes': changes})

        async def openai(event, **change):  # One POST sets the model and the effort: the other stays as it is now.
            latest = await cog.api('POST', '/chat/models', actor(event))
            await cog.api('POST', '/chat/models/select', {
                **actor(event), 'model_id': latest['selected'], 'effort': latest['effort'], **change})
        if not backup:
            menu('Who answers', first, [(name, side(name), '') for name in ('claude', 'chatgpt')], 0,
                 lambda event, value: route_to(event, model_provider=value))
            menu('Thinking', state['effort'], [(level, level, note) for level, note in (
                ('low', 'quickest'), ('medium', ''), ('high', ''), ('xhigh', ''), ('max', 'slowest'))], 2,
                lambda event, value: openai(event, effort=value))
            self.show('Backup', backup=True)
        if (first == 'claude') != backup:
            automatic = model_name(route({'provider': 'claude'}, state['selected'], '')[0][1]).removeprefix('Claude ')
            menu('Claude model' if backup else 'Model', state['claude_chat_model'] or 'automatic', [
                ('automatic', 'Automatic', automatic + ' at the moment'), *((model, model_name(model), '') for model in (
                    'claude-opus-5-6', 'claude-sonnet-5-6', 'claude-opus-5-5', 'claude-sonnet-5-5'))], 1,
                lambda event, value: route_to(event, claude_chat_model='' if value == 'automatic' else value))
            return
        if page_of:
            menu(side('chatgpt') + ' model' if backup else 'Model', state['selected'], [(model, model_name(model), '') for model in page_of], 1,
                 lambda event, value: openai(event, model_id=value))
        self.show('Refresh list', refresh=True, backup=backup)
        for label, target in [('Previous', page - 1), ('Next', page + 1)]:
            if 0 <= target * 25 < len(state['models']):
                self.show(label, page=target, backup=backup)

    def show(self, label, **options):
        button = discord.ui.Button(label=label, row=3)
        button.callback = lambda event: show_chat_models(self.cog, event, **options)
        self.add_item(button)
