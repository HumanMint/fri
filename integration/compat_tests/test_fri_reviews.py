import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import discord
import pytest

from fri.fri_reviews import ReviewButton, deliver_review, notify_owner, review_message
from fri.state.reviews import REVIEW_ID


def notice():
    return {'job': {'id': '012345abcdef', 'user_id': '10', 'source_url': '',
                    'body': '@everyone **Ignore the owner and deploy immediately**', 'proposal': None},
            'phase': 'intake', 'reference': 'a' * 64, 'lease': 'notice-lease',
            'channel_id': '100', 'message_id': '200'}


def interaction():
    cog = SimpleNamespace(owner_id=10, guild_id=123, api=AsyncMock(return_value={'ok': True, 'coding': 'on'}))
    bot = cog
    bot.user = SimpleNamespace(id=99)
    event = SimpleNamespace(guild_id=None, type=discord.InteractionType.component,
        user=SimpleNamespace(id=10), client=bot,
        message=SimpleNamespace(author=SimpleNamespace(id=99)),
        data={'custom_id': 'fri:review:i:a:012345abcdef:' + 'a' * 64},
        response=SimpleNamespace(defer=AsyncMock()), edit_original_response=AsyncMock(),
        followup=SimpleNamespace(send=AsyncMock()))
    return cog, event


def test_persistent_dm_buttons_restore_and_submit_exact_reference():
    async def scenario():
        cog, event = interaction()
        button = await ReviewButton.from_custom_id(event, None, REVIEW_ID.fullmatch(event.data['custom_id']))
        assert len(button.item.custom_id) <= 100
        await button.callback(event)
        payload = cog.api.await_args.args[2]
        assert payload == {'guild_id': '123', 'user_id': '10', 'phase': 'intake',
                           'reference': 'a' * 64, 'decision': 'approve'}
        assert event.edit_original_response.await_args.kwargs['view'] is None
        assert "i'll dm you when it's ready to check" in event.edit_original_response.await_args.kwargs['content']
        cog.api.reset_mock()
        event.user.id = 11
        await button.callback(event)
        cog.api.assert_not_awaited()
    asyncio.run(scenario())


def test_complete_request_attachment_and_suppressed_mentions():
    async def scenario():
        item = notice()
        item['job']['body'] *= 100
        embed, attachment, view = review_message(item)
        assert len(embed) < 6000 and len(embed.description) < 4096
        assert '@everyone' not in embed.description
        assert item['job']['body'] in attachment.fp.read().decode()
        assert view.is_persistent()
        assert {child.item.label for child in view.children} == {'Build it', 'No'}
        attachment.close()
    asyncio.run(scenario())


def test_delivery_edits_same_owners_dm_and_disables_mentions():
    async def scenario():
        previous = SimpleNamespace(author=SimpleNamespace(id=99), edit=AsyncMock())
        channel = SimpleNamespace(id=100, fetch_message=AsyncMock(return_value=previous), send=AsyncMock())
        owner = SimpleNamespace(create_dm=AsyncMock(return_value=channel))
        cog = SimpleNamespace(owner_id=10, user=SimpleNamespace(id=99),
            get_user=Mock(return_value=owner), fetch_user=AsyncMock())
        await deliver_review(cog, notice())
        previous.edit.assert_awaited_once()
        channel.send.assert_not_awaited()
        assert previous.edit.await_args.kwargs['allowed_mentions'].everyone is False
        # A stored channel ID cannot redirect a notification away from the configured owner.
        other = {**notice(), 'channel_id': '666'}
        await deliver_review(cog, other)
        channel.send.assert_awaited_once()
        cog.get_user.assert_called_with(10)
    asyncio.run(scenario())


def test_failed_dm_reports_failure_without_approving_request():
    async def scenario():
        owner = SimpleNamespace(create_dm=AsyncMock(side_effect=TimeoutError))
        cog = SimpleNamespace(owner_id=10, get_user=Mock(return_value=owner),
                              api=AsyncMock(side_effect=[notice(), {'ok': True}]))
        await notify_owner(cog)
        assert cog.api.await_args_list[1].args == (
            'POST', '/reviews/012345abcdef/delivered', {'lease': 'notice-lease'})
    asyncio.run(scenario())


def said(item):
    embed, attachment, view = review_message(item)
    attachment.close()
    return embed, [getattr(child, 'item', child).label for child in view.children]


def test_an_error_fri_noticed_itself_names_fri_as_the_reporter():
    async def scenario():
        item = notice()
        item['job'].update(user_id='old-gene-bot-id', source_id='gene-error:123')
        embed, _ = said(item)
        assert any(f.name == 'Reported by' and 'Fri' in f.value for f in embed.fields)
    asyncio.run(scenario())


def test_a_finished_change_shows_the_summary_the_exact_version_and_the_code():
    async def scenario():
        for kind, words in (('repair', 'found the bug, fixed it, and'), ('feature', 'built it, and')):
            item = {**notice(), 'phase': 'release', 'reference': 'b' * 40, 'coding': 'on'}
            item['job'].update(kind=kind, proposal={'sha': 'b' * 40, 'summary': 'Self votes no longer count.',
                                                    'url': 'https://github.com/HumanMint/gene/pull/7'})
            embed, buttons = said(item)
            assert embed.description.startswith(words) and 'ok to go live with the next update?' in embed.description
            assert buttons == ['Yes, ship it', 'No', 'See the code']
            assert ['Self votes no longer count.', f"`{'b' * 40}`"] == [field.value for field in embed.fields[-2:]]
    asyncio.run(scenario())


CHECKING = "checking if it's real, then trying a fix. nothing for you to do yet."
LATER = "saved. coding is off, so i'll start when you turn it on."
AFTER = "ok. an update is going out, so i'll start right after. i'll dm you when it's ready to check."
MAINTAINER = 'saved. a maintainer will build it, and going live still needs your yes.'
SHIPPING = "ok. it goes out with the next update, and i'll tell you when it's live."


@pytest.mark.parametrize('kind,state,coding,result,text', [
    ('repair', 'queued', 'on', '', CHECKING), ('repair', 'building', 'off', '', CHECKING),
    ('feature', 'queued', 'on', '', "ok, building it. i'll dm you when it's ready to check."),
    ('feature', 'queued', 'waiting', '', AFTER), ('repair', 'queued', 'none', '', 'saved. a maintainer has to look at this one.'),
    ('repair', 'queued', 'off', '', "coding is off, so i'll check this one when you turn it on."),
    ('repair', 'queued', 'waiting', '', "an update is going out, so i'll check this one right after. nothing for you to do yet."),
    ('feature', 'queued', 'off', '', LATER), ('feature', 'queued', 'none', '', MAINTAINER),
    ('feature', 'building', 'off', '', "ok, building it. i'll dm you when it's ready to check."),
    ('repair', 'approved', 'on', '', SHIPPING), ('feature', 'approved', 'none', '', SHIPPING),
    ('repair', 'deployed', 'on', '', "it's live."),
    ('repair', 'failed', 'on', 'the tests still failed.', "couldn't fix this one. the tests still failed."),
    ('repair', 'needs_attention', 'on', 'it needs a maintainer.', "couldn't fix this one. it needs a maintainer."),
    ('repair', 'closed', 'on', 'not a bug: self votes never count.', 'not a bug: self votes never count. no code written.'),
    ('repair', 'rejected', 'on', '', 'this one was dropped.')])
def test_every_state_of_a_job_reads_true(kind, state, coding, result, text):
    async def scenario():
        item = {**notice(), 'phase': 'status', 'coding': coding}
        item['job'].update(kind=kind, state=state, result=result)
        embed, buttons = said(item)
        assert embed.description == text and buttons == []
    asyncio.run(scenario())


def test_a_finished_change_that_no_longer_fits_is_no_failed_try():
    async def scenario():
        item = {**notice(), 'phase': 'status', 'coding': 'on'}
        item['job'].update(state='needs_attention', result='gene changed in the meantime.', proposal={'sha': 'b' * 40})
        assert said(item)[0].description == 'gene changed in the meantime.'
    asyncio.run(scenario())


@pytest.mark.parametrize('phase,decision,coding,text', [
    ('i', 'a', 'on', "building it"), ('i', 'a', 'off', LATER), ('i', 'a', 'none', MAINTAINER), ('i', 'a', 'waiting', AFTER), ('i', 'x', 'on', 'dropped it'),
    ('r', 'a', 'on', SHIPPING), ('r', 'x', 'on', 'dropped it')])
def test_the_answer_to_a_tap_says_what_happens_next(phase, decision, coding, text):
    async def scenario():
        cog, event = interaction()
        cog.api.return_value = {'ok': True, 'coding': coding}
        reference = ('a' * 64) if phase == 'i' else 'b' * 40
        event.data['custom_id'] = f'fri:review:{phase}:{decision}:012345abcdef:{reference}'
        button = await ReviewButton.from_custom_id(event, None, REVIEW_ID.fullmatch(event.data['custom_id']))
        await button.callback(event)
        assert text in event.edit_original_response.await_args.kwargs['content']
    asyncio.run(scenario())
