"""Compact owner learning DMs with persistent, read-only detail navigation."""

import re
from contextlib import nullcontext

import discord

from . import feedback as commands
from .previews import pages
from .privacy import clean
from .state.reviews import owner_dm_component

NO_MENTIONS = discord.AllowedMentions.none()
REPORT_ID = re.compile(r'^fri:learning:(?P<report_id>[a-f0-9]{32}):(?P<page>summary|[0-9]{1,2})$')


def privacy_change(agent):
    """A privacy change's trip to the controller, held as one (see Agent.privacy_change): owner reports wait for it.
    With no agent, there's nothing to hold."""
    change = getattr(agent, 'privacy_change', None)
    return change() if callable(change) else nullcontext()


def safe(text, limit=200):
    return discord.utils.escape_markdown(discord.utils.escape_mentions(
        clean(' '.join(str(text).split()), limit)))


def summary(report):
    data = report.get('card') or {}
    if not data:
        return '**Learning check · interrupted**\n\nNo new findings confirmed. Open Details for the recorded issue.'
    preferences, scanned, eligible = data['saved_preferences'], data['scanned'], data['eligible']
    heading = 'couldn’t finish' if data['error'] else (
        f'{preferences} new note'+('s' if preferences != 1 else '') if preferences else 'no new notes')
    channel = str(data['channel_id'])
    lines = [f'**Learning check · {heading}**', f'<#{channel}>' if channel.isdigit() else safe(channel, 40), '']
    if data['error']:
        lines.append('The check didn’t finish. No new notes were saved; details have the issue.')
    elif not scanned:
        lines.append('No matching messages in this slice.')
    elif not eligible:
        lines.append(f'{scanned} messages checked; none eligible for learning.')
    else:
        lines.append(f'{scanned} messages checked · {eligible} eligible')
        if data['summary']:
            lines += ['', safe(data['summary'], 240)]
        if preferences:
            lines.append(f'Saved {preferences} stated preference'+('s' if preferences != 1 else '')+'.')
    if data.get('oldest') is not None and data.get('newest') is not None:
        lines.append(f"History: <t:{int(data['oldest'])}:d> to <t:{int(data['newest'])}:d>")
    lines.append(f"Next check <t:{int(data['next_check'])}:R>")
    return '\n'.join(lines)


class ReportButton(discord.ui.DynamicItem[discord.ui.Button], template=REPORT_ID):
    def __init__(self, report_id, page, label='Details'):
        self.report_id, self.page = report_id, str(page)
        super().__init__(discord.ui.Button(label=label, style=discord.ButtonStyle.secondary,
                         custom_id=f'fri:learning:{report_id}:{page}'))

    @classmethod
    async def from_custom_id(cls, interaction, item, match):
        return cls(**match.groupdict())

    async def callback(self, interaction):
        fri = interaction.client
        if not owner_dm_component(interaction, getattr(fri.user, 'id', None), fri.owner_id, REPORT_ID):
            return
        await interaction.response.defer()
        if not await fri.agent.member(fri.owner_id, fresh=True):
            await interaction.followup.send('server access is needed to open this report.', ephemeral=True,
                                             allowed_mentions=NO_MENTIONS)
            return
        report = None
        try:
            # Something taken back while it answered (a withdrawal, a privacy control) may have changed it since:
            # it's read again once, and not shown if that moves too (fri #385; see Agent.taken_back_mark). Nor while
            # reports are held: a privacy change on its way, or every saved context held back (fri #390).
            for _ in range(2):
                before = fri.agent.taken_back_mark()
                fetched = await fri.api('POST', f'/agent/reports/{self.report_id}/view',
                                       {'guild_id': str(fri.guild_id), 'user_id': str(fri.owner_id)})
                if fri.agent.taken_back_mark() == before and not fri.agent.reports_held():
                    report = fetched
                    break
        except commands.UserFeedbackCheckFailure:
            await interaction.followup.send('i couldn’t load that report. it may have expired or been cleared; '
                                             'if it’s recent, try again in a moment.',
                                             ephemeral=True, allowed_mentions=NO_MENTIONS)
            return
        if report is None:
            await interaction.followup.send('that report shifted while it loaded, since something was just taken '
                                             'back. try again in a moment.', ephemeral=True, allowed_mentions=NO_MENTIONS)
            return
        content, view = report_message(report, self.page)
        await interaction.edit_original_response(content=content, embed=None, attachments=[], view=view,
                                                   allowed_mentions=NO_MENTIONS)


def report_message(report, page='summary'):
    view = discord.ui.View(timeout=None)
    if page == 'summary':
        content = summary(report)
        view.add_item(ReportButton(report['id'], 0))
    else:
        detail = pages(report['body'])
        index = min(max(int(page), 0), len(detail)-1)
        content = f"**Learning details · {report['id'][:8]}**\n\n{detail[index]}\n\nPage {index+1}/{len(detail)}"
        view.add_item(ReportButton(report['id'], 'summary', 'Summary'))
        if index:
            view.add_item(ReportButton(report['id'], index-1, 'Back'))
        if index+1 < len(detail):
            view.add_item(ReportButton(report['id'], index+1, 'Next'))
    return content, view
