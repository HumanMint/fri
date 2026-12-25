"""What Fri says to a click on a button it won't act on."""

import discord

NOT_YOURS = 'not your button.'
UNCHECKED = 'couldn’t check you’re still here. try again.'


async def tell(interaction, text):
    """A short private line, gone after ten seconds (see fri_panel.notice). A failed send is just not said."""
    from .fri_panel import notice
    try:
        await notice(interaction, text)
    except discord.HTTPException:
        pass


async def not_yours(interaction):
    """A click on another member's Fri button: told so, instead of Discord's "This interaction failed"."""
    await tell(interaction, NOT_YOURS)


async def unchecked(interaction):
    """A member's own click on a live Fri view, or a memory form they sent, when the fresh check that they're still
    in the server comes back empty (a failed fetch, or they left): told so, instead of Discord's "This interaction
    failed" (fri #183)."""
    await tell(interaction, UNCHECKED)
