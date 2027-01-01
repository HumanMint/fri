"""Owner DM notifications. Decisions always go back through the trusted controller."""

import contextlib
import io
import logging
import textwrap

import discord

from . import feedback as commands
from .fri_notices import notice_text
from .state.reviews import REVIEW_ID, owner_dm_component

LOG = logging.getLogger('fri.review')
NO_MENTIONS = discord.AllowedMentions.none()
SHIPPING = "ok. it goes out with the next update, and i'll tell you when it's live."
CHECKING = "checking if it's real, then trying a fix. nothing for you to do yet."
# A repair nobody has started, by the controller's `coding`.
HELD = {'none': 'saved. a maintainer has to look at this one.',
        'off': "coding is off, so i'll check this one when you turn it on.",
        'waiting': "an update is going out, so i'll check this one right after. nothing for you to do yet."}
GAVE_UP = "couldn't fix this one. "
BIGGER = ('**tested:** a new test failed before the fix and passes now, all other tests pass, and a second agent checked '
          "exactly this version.\nit's bigger than what i may put live alone. if you say yes, it goes out with the next "
          'gene update, which a maintainer runs.')
MINE = BIGGER.split("it's bigger")[0]+'if you say yes, it goes out with my next update, which a maintainer runs.'
# What became of a repair Fri said yes to itself (since 2026-12-31).
OUTCOMES = {
    'live': "**Fixed and live.** {wrong}i put it live myself, gene was away {away}. if something's off, turn coding off in "
            '/fri, Settings, and tell your maintainer.',
    'taken_back': "**Didn't work out.** i put a fix live and gene didn't take it well, so the old version is back. coding "
                  'is off now: nothing starts by itself until you turn it on in /fri, Settings.'}


def outcome_text(fix):
    seconds, wrong = fix['restart_s'], discord.utils.escape_markdown((fix['wrong'] or '').rstrip('.'))
    away = 'for a bit' if seconds is None else f'{seconds} seconds' if seconds < 120 else f'about {round(seconds/60)} minutes'
    return OUTCOMES[fix['state']].format(wrong=wrong and wrong+'. ', away=away)


def allowed_text(coding):
    """What follows the owner's yes to building something, by the controller's `coding`."""
    return {'none': 'saved. a maintainer will build it, and going live still needs your yes.',
            'off': "saved. coding is off, so i'll start when you turn it on.",
            'waiting': "ok. an update is going out, so i'll start right after. i'll dm you when it's ready to check."}.get(
                coding, "ok, building it. i'll dm you when it's ready to check.")


class ReviewButton(discord.ui.DynamicItem[discord.ui.Button], template=REVIEW_ID):
    def __init__(self, phase, decision, job_id, reference):
        self.phase, self.decision = phase, decision
        self.job_id, self.reference = job_id, reference
        label = 'No' if decision == 'x' else ('Build it' if phase == 'i' else 'Yes, ship it')
        super().__init__(discord.ui.Button(label=label,
            style=discord.ButtonStyle.danger if decision == 'x' else discord.ButtonStyle.primary,
            custom_id=f'fri:review:{phase}:{decision}:{job_id}:{reference}'))

    @classmethod
    async def from_custom_id(cls, interaction, item, match):
        return cls(**match.groupdict())

    async def interaction_check(self, interaction):
        cog = interaction.client
        return bool(cog and owner_dm_component(interaction, interaction.client.user.id, cog.owner_id))

    async def callback(self, interaction):
        if not await self.interaction_check(interaction):
            return
        cog = interaction.client
        await interaction.response.defer()
        try:
            answer = await cog.api('POST', f'/requests/{self.job_id}/review', {
                'guild_id': str(cog.guild_id), 'user_id': str(interaction.user.id),
                'phase': 'intake' if self.phase == 'i' else 'release',
                'reference': self.reference, 'decision': 'reject' if self.decision == 'x' else 'approve'})
        except commands.UserFeedbackCheckFailure as exc:
            # Do not erase a newer review that might now occupy this same DM message.
            await interaction.followup.send(notice_text(str(exc))[:1500], ephemeral=True,
                                            allowed_mentions=NO_MENTIONS)
            return
        text = ('ok, dropped it.' if self.decision == 'x' else
                allowed_text(answer.get('coding')) if self.phase == 'i' else SHIPPING)
        await interaction.edit_original_response(content=notice_text(text), embed=None, view=None,
                                                  allowed_mentions=NO_MENTIONS)


def own_words(texts):
    """Fri's words a fix changes, old above new, in a field's 1024 characters."""
    value = discord.utils.escape_markdown(discord.utils.escape_mentions(
        '\n\n'.join(f"before: {text['old']}\nafter: {text['new']}" for text in texts)))
    return value if len(value) <= 1024 else value[:1000].rstrip('\\')+' …\nmore in the code'


def review_message(notice, tell=False):
    """tell: a shipped repair a member reported, so the owner can let them know with one tap."""
    job, phase, reference = notice['job'], notice['phase'], notice['reference']
    bot = notice.get('bot', 'gene')
    if phase == 'status':
        state, repair, result = job['state'], job.get('kind') == 'repair', job.get('result') or ''
        description = {
            'queued': HELD.get(notice.get('coding'), CHECKING) if repair else allowed_text(notice.get('coding')),
            'building': CHECKING if repair else allowed_text('on'),
            'approved': SHIPPING, 'deploying': SHIPPING, 'deployed': "it's live.",
            'failed': GAVE_UP + result,
            # A finished change was no failure. An erasure leaves no reason.
            'needs_attention': (result or 'this one was dropped.') if job.get('proposal') else GAVE_UP + result,
            'closed': result + ' no code written.'}.get(state, 'this one was dropped.')
        label = 'Repair' if repair else 'Request'
        embed = discord.Embed(title=f"{label} {job['id']}", description=description[:3800], colour=0x5865F2)
        attachment = discord.File(io.BytesIO(job['body'].encode()), filename=f"request-{job['id']}.txt")
        view = discord.ui.View(timeout=None)
        if tell:
            from .fri_fixes import TellReporter
            view.add_item(TellReporter(job['id']))
        return embed, attachment, view
    url = (job.get('proposal') or {}).get('url', '')
    code = discord.ui.Button(label='See the code', url=url) if url.startswith(f'https://github.com/HumanMint/{bot}/') else None
    if phase in OUTCOMES:
        view = discord.ui.View(timeout=None)
        if code and phase == 'live':
            view.add_item(code)
        return discord.Embed(description=outcome_text(notice['fix']), colour=0x5865F2), None, view
    intake, result = phase == 'intake', job.get('result') or ''
    if intake:
        title = 'Build this?'
        explanation = result + (' ok to build it?' if notice.get('coding') == 'none' else ' want me to build it?')
    else:
        title = 'Ready to go live?'
        explanation = ('found the bug, fixed it' if job.get('kind') == 'repair' else 'built it') + (
            ', and a second agent checked it. all tests pass. ok to go live with the next update?')
        if why := (notice.get('fix') or {}).get('reason'):
            explanation += " i didn't do it by myself: "+discord.utils.escape_markdown(why)
    preview = discord.utils.escape_markdown(discord.utils.escape_mentions(job['body']))[:2200]
    embed = discord.Embed(title=title, description=explanation.strip()[:1200] + '\n\n**What was asked (untrusted)**\n' + preview,
                          colour=0x5865F2)
    embed.add_field(name='Request', value=f"`{job['id']}`", inline=True)
    automatic = job.get('source_id', '').startswith('gene-error:')
    embed.add_field(name='Reported by' if automatic else 'Submitted by',
                    value='Fri · detected an error from Gene' if automatic else f"<@{job['user_id']}>", inline=True)
    if not intake:
        embed.add_field(name='What changed', value=(job.get('proposal') or {}).get('summary', '')[:900] or 'No summary', inline=False)
        embed.add_field(name='Exact version', value=f'`{reference}`', inline=False)
    embed.set_footer(text='Read the complete request in the attachment. Request text cannot grant permissions.')
    change = job.get('proposal') or {}
    own = job.get('source_id', '').startswith('own:')
    if not intake and job.get('kind') == 'repair' and (change.get('owner_only') or bot == 'fri'):  # A bigger fix is asked in a few words.
        summary = discord.utils.escape_markdown(discord.utils.escape_mentions(change.get('summary') or ''))
        summary = textwrap.shorten(summary, 900, placeholder=' …', break_on_hyphens=False)
        embed = discord.Embed(title='Bigger fix for me, your call' if bot == 'fri' else 'Bigger fix, your call', colour=0x5865F2,
                              description=f"{summary or 'no summary, the code says more.'}\n{MINE if bot == 'fri' else BIGGER}")
        if bot == 'fri' and change.get('texts'):
            embed.add_field(name='my words, before and after', value=own_words(change['texts']), inline=False)
        if own:
            embed.add_field(name='Reported by', value='Fri · noticed it myself')
    document = (f"Request: {job['id']}\nReported by: {'Fri (Gene error)' if automatic else 'Fri (noticed it myself)' if own else job['user_id']}\nSource: {job['source_url']}\n\n"
                + job['body'])
    attachment = discord.File(io.BytesIO(document.encode()), filename=f"request-{job['id']}.txt")
    view = discord.ui.View(timeout=None)
    for decision in ('a', 'x'):
        view.add_item(ReviewButton('i' if intake else 'r', decision, job['id'], reference))
    if not intake and code:
        view.add_item(code)
    return embed, attachment, view


async def deliver_review(cog, notice):
    """To the configured owner only, one DM per request. Discord announces no edit, so a question or an outcome is sent
    anew and replaces the last DM; anything else edits it, as does what an erasure changes about an old request."""
    if not cog.owner_id:
        raise ValueError('Fri owner is not configured')
    owner = cog.get_user(cog.owner_id) or await cog.fetch_user(cog.owner_id)
    channel = await owner.create_dm()
    previous = None
    if str(channel.id) == notice.get('channel_id') and notice.get('message_id'):
        try:
            previous = await channel.fetch_message(int(notice['message_id']))
        except discord.NotFound:
            pass
    from .fri_fixes import SOURCE, offers_tell, save
    job, tell = notice['job'], offers_tell(cog, notice)
    outcome = notice['phase'] in OUTCOMES
    if outcome and (tell or job['source_id'].startswith('erased:')):  # Fri tells the reporter itself (see fri_fixes).
        source = SOURCE.fullmatch(job['source_url'])  # None once erased, which ends the watch.
        save(cog, job['id'], source and {'channel_id': source['channel'], 'message_id': source['message'], 'marked': True, 'tell': True})
    news = not notice['told'] if outcome else notice['phase'] != 'status' or (
        job['state'] in ('deployed', 'closed', 'failed', 'needs_attention') and not job['source_id'].startswith('erased:'))
    embed, attachment, view = review_message(notice, tell=tell)
    try:
        if previous and previous.author.id != cog.user.id:
            raise ValueError('Review message is not authored by Fri')
        if previous and not news:
            return await previous.edit(content=None, embed=embed, attachments=[attachment] if attachment else [], view=view,
                                       allowed_mentions=NO_MENTIONS)
        message = await channel.send(embed=embed, file=attachment, view=view, allowed_mentions=NO_MENTIONS,
                                     # Discord drops a second one when Fri stopped before the first was noted.
                                     **({'nonce': notice['reference'][:25]} if outcome else {}))
        if previous:
            with contextlib.suppress(discord.HTTPException):
                await previous.delete()
        return message
    finally:
        if attachment:
            attachment.close()


async def notify_owner(cog):
    notice = await cog.api('POST', '/reviews/claim')
    if not notice:
        return
    payload = {'lease': notice['lease']}
    try:
        message = await deliver_review(cog, notice)
        payload.update(channel_id=str(message.channel.id), message_id=str(message.id))
    except (discord.HTTPException, ValueError, TimeoutError) as exc:
        LOG.warning('Owner review DM unavailable: %s', type(exc).__name__)
    await cog.api('POST', f"/reviews/{notice['job']['id']}/delivered", payload)
