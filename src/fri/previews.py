"""Readable, paged approval text that does not depend on Discord embeds or files."""

import asyncio

import discord

from . import feedback as commands
from .fri_errors import ControllerUnavailable

NO_MENTIONS = discord.AllowedMentions.none()


def erasures(agent, name='forgotten'):
    """Every member's privacy controls taken in here so far, by ID as text (see Agent.forget)."""
    counts = getattr(agent, name, None)
    return {str(member): count for member, count in counts.items()} if isinstance(counts, dict) else {}


def turn_fence(agent, turn, user, baselines=None):
    """The privacy fence of a turn a draft or a preview shows (fri #316): the erasures here of its requester and of
    everyone its words came from (its provenance), against `baselines` (every member's, as the turn came in, or else
    as this is made), then Gene's check of the whole turn, then those erasures here again, with nothing awaited after.
    An async callable: True while all of it stands. `unmoved` is the part that reads nothing. `unavailable`, after a
    call that answered False: whether that was the controller not answering, which nothing confirms either way, rather
    than a change (fri #379's round 1, S2)."""
    turn = dict(turn) if turn else None
    baselines = dict(baselines) if baselines is not None else erasures(agent)
    authors = {str(user), *(str(row['user_id']) for row in (turn or {}).get('provenance') or [])}

    def unmoved():
        now = erasures(agent)
        return all(now.get(member, 0) == baselines.get(member, 0) for member in authors)

    async def still():
        still.unavailable = False
        if not unmoved():
            return False
        if turn:
            try:
                await agent.fri.api('POST', '/chat/turn/check', turn)
            except commands.UserFeedbackCheckFailure as exc:
                still.unavailable = isinstance(exc, ControllerUnavailable)
                return False
        return unmoved()
    still.unmoved, still.unavailable = unmoved, False
    return still


def pages(text):
    # At most 1400 UTF-16 units after Markdown escaping, leaving room for the frame.
    result = []
    while text:
        end = min(700, len(text))
        if end < len(text):
            boundary = max(text.rfind('\n', 350, end), text.rfind(' ', 350, end))
            if boundary > 0:
                end = boundary + 1
        result.append(discord.utils.escape_markdown(discord.utils.escape_mentions(text[:end])))
        text = text[end:]
    return result or ['(empty)']


async def strip(message):
    """Take an ended view's controls off Fri's message, so nothing is left there to fail."""
    if message is not None:
        try:
            await message.edit(view=None)
        except discord.HTTPException:
            pass  # Deleted, say: a click on what's left says it expired (see fri_buttons.Ended).


class PagedPreview(discord.ui.View):
    still = None  # The privacy fence of the turn that made it, when it has one (fri #303): see move().

    def __init__(self, title, body, note, label, prefix, confirm):
        super().__init__(timeout=600)
        self.message = None  # The message it went out on, when its sender knows it (see Agent.reply_once).
        self.title, self.pages, self.note = title, pages(body), note
        self.page, self.seen, self.finished = 0, {0}, False
        self.lock = asyncio.Lock()
        self.back_button = discord.ui.Button(label='Back', custom_id=prefix+'back', row=0)
        self.next_button = discord.ui.Button(label='Next', custom_id=prefix+'next', row=0)
        self.confirm_button = discord.ui.Button(label=label, style=discord.ButtonStyle.primary,
                                               custom_id=prefix+'submit', row=1)
        self.cancel_button = discord.ui.Button(label='Cancel', custom_id=prefix+'cancel', row=1)
        self.back_button.callback = self.back
        self.next_button.callback = self.next
        self.confirm_button.callback = confirm
        self.cancel_button.callback = self.cancel
        if len(self.pages) > 1:
            self.add_item(self.back_button)
            self.add_item(self.next_button)
        self.add_item(self.confirm_button)
        self.add_item(self.cancel_button)
        self.update_buttons()

    def update_buttons(self):
        self.back_button.disabled = self.page == 0
        self.next_button.disabled = self.page == len(self.pages)-1
        self.confirm_button.disabled = len(self.seen) != len(self.pages)

    @property
    def content(self):
        progress = f'Page {self.page+1} of {len(self.pages)}. ' if len(self.pages) > 1 else ''
        if self.confirm_button.disabled:
            progress += 'Read every page to enable approval. '
        return f'**{self.title}**\n\n{self.pages[self.page]}\n\n{progress}{self.note}'

    async def recheck(self):
        """Subclasses refuse to render another page here, e.g. once its sources changed."""

    async def on_timeout(self):
        await strip(self.message)

    async def move(self, interaction, offset):
        if not await self.interaction_check(interaction):
            return
        async with self.lock:
            if self.finished:
                return
            await self.recheck()
            # Last before another page shows, with nothing awaited after it: the whole privacy fence of the turn that
            # made it, its members' erasures here and Gene's check (fri #303). Moved, the preview ends, no more of it
            # shown.
            if self.still is not None and not await self.still():
                from .fri import PANEL_SKIPPED
                from .fri_notices import notice_text
                self.finished = True
                self.stop()
                await interaction.response.edit_message(content=notice_text(PANEL_SKIPPED), embed=None, attachments=[],
                                                         view=None, allowed_mentions=NO_MENTIONS)
                return
            old_page, old_seen = self.page, self.seen.copy()
            self.page = max(0, min(len(self.pages)-1, self.page+offset))
            self.seen.add(self.page)
            self.update_buttons()
            try:
                await interaction.response.edit_message(content=self.content, embed=None, attachments=[], view=self,
                                                         allowed_mentions=NO_MENTIONS)
            except Exception:
                self.page, self.seen = old_page, old_seen
                self.update_buttons()
                raise

    async def back(self, interaction):
        await self.move(interaction, -1)

    async def next(self, interaction):
        await self.move(interaction, 1)

    async def cancel(self, interaction):
        if not await self.interaction_check(interaction):
            return
        async with self.lock:
            if self.finished:
                return
            await interaction.response.edit_message(content='Cancelled. Nothing changed.', embed=None,
                                                     attachments=[], view=None, allowed_mentions=NO_MENTIONS)
            self.finished = True
            self.stop()
