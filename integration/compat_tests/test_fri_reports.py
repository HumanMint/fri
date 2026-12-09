"""Learning receipt persistence, owner-only navigation and actual Discord call signatures."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, create_autospec, patch

import discord
import pytest
from fastapi.testclient import TestClient

from compat_tests.shared_helpers import headers
from compat_tests.test_fri_exploration import archive, assigned, finish, note, row
from compat_tests.test_fri_learning import dm_owner
from compat_tests.test_fri_learning import learning as learning
from compat_tests.test_fri_runtime import configured
from fri import feedback as commands
from fri.fri_agent import Agent
from fri.fri_reports import REPORT_ID, ReportButton, report_component, report_message, summary
from fri.state.api import create_app
from fri.state.fri_agent_store import AgentStore
from fri.state.store import Store


def complete(learning, outcome='note'):
    clock, store, settings, scheduler = archive(learning)
    claim = assigned(scheduler, scheduler.claim())
    scheduler.exploration.prepare(claim['id'], '11', '', 'Read an unread slice')
    item = row(clock[0]-86400)
    if outcome == 'duplicate':
        with store.connection() as db:
            db.execute('INSERT INTO fri_explore_seen VALUES (?,?,?,?)', (item['id'], '1', '11', clock[0]))
        scheduler.finish(claim['id'], [], {}, 1, item['id'], True, {}, scanned_ids=[item['id']])
    else:
        finish(scheduler, claim, [] if outcome == 'empty' else [item],
               observations=[note(item)], error='Model unavailable' if outcome == 'error' else '')
    return clock, store, settings, scheduler, scheduler.report(claim['id'])


@pytest.mark.parametrize('outcome,expected', [
    ('note', '1 new note'), ('duplicate', 'all already checked'),
    ('empty', 'No matching messages'), ('error', 'couldn’t finish')])
def test_reports_describe_real_results_without_inventing_learning(learning, outcome, expected):
    _, _, settings, _, report = complete(learning, outcome)
    text = summary(report)
    assert expected in text
    assert len(text) < 650
    assert 'Round 1 · member 1/1' in text
    assert 'Tokens:' not in text and 'Model:' not in text
    if outcome != 'note':
        assert not report['card']['historical_notes'] and 'Saved 1' not in text
    else:
        assert 'Minecraft' in text and 'historical note' in text
    restored = AgentStore(Store(settings.db), settings)
    assert restored.report(report['id']) == report
    assert restored.reports() == [report]


@pytest.mark.parametrize('removal', ['optout', 'expiry'])
def test_card_retention_tracks_report_and_privacy_erasure(learning, removal):
    clock, store, _, scheduler, report = complete(learning)
    scheduler.delivered(report['id'])
    assert not scheduler.reports() and scheduler.report(report['id'])
    if removal == 'optout':
        store.personal_control('11', 'disable')
    else:
        clock[0] += 7*86400+1
        assert scheduler.report(report['id']) is None
        scheduler.state()  # Scheduled retention also removes the companion row.
    assert scheduler.report(report['id']) is None
    with store.connection() as db:
        assert db.execute('SELECT count(*) FROM agent_report_cards').fetchone()[0] == 0
        # Additive migration preserves the old INSERT layout for release rollback.
        db.execute('INSERT INTO agent_reports VALUES (?,?,?,0)', ('b'*32, clock[0], 'Legacy report'))
    assert scheduler.report('b'*32)['card'] == {}


def test_report_endpoint_requires_fri_service_and_configured_owner(learning):
    clock, _, settings, scheduler, report = complete(learning)
    client = TestClient(create_app(settings))
    endpoint = f"/agent/reports/{report['id']}/view"
    identity = {'guild_id': '123', 'user_id': '10'}
    for role in ('runtime', 'worker', 'deployer'):
        assert client.post(endpoint, headers=headers(role), json=identity).status_code in (401, 403)
    for identity_bad in ({'guild_id': '999', 'user_id': '10'}, {'guild_id': '123', 'user_id': '11'}):
        assert client.post(endpoint, headers=headers('fri'), json=identity_bad).status_code == 403
    result = client.post(endpoint, headers=headers('fri'), json=identity)
    assert result.status_code == 200 and result.json() == report
    assert scheduler.reports() == [report]  # Reading never acknowledges or approves anything.
    clock[0] += 7*86400+1
    assert client.post(endpoint, headers=headers('fri'), json=identity).status_code == 404


def event(report):
    # Autospec checks real discord.py method parameters, not just mock call counts.
    interaction = create_autospec(discord.Interaction, instance=True)
    fri = SimpleNamespace(owner_id=10, guild_id=123, user=SimpleNamespace(id=99),
        api=AsyncMock(return_value=report), agent=SimpleNamespace(member=AsyncMock(return_value=object()),
                                                                taken_back_mark=lambda: 0, reports_held=lambda: False))
    interaction.client, interaction.guild_id = fri, None
    interaction.type = discord.InteractionType.component
    interaction.user = SimpleNamespace(id=10)
    interaction.message = SimpleNamespace(author=SimpleNamespace(id=99))
    interaction.data = {'custom_id': f"fri:learning:{report['id']}:0"}
    interaction.response = SimpleNamespace(defer=AsyncMock())
    interaction.followup = SimpleNamespace(send=AsyncMock())
    return fri, interaction


def test_persistent_navigation_edits_original_dm_and_returns_to_summary(learning):
    _, _, _, _, report = complete(learning)

    async def scenario():
        fri, interaction = event(report)
        content, view = report_message(report)
        assert view.is_persistent() and view.children[0].item.label == 'Details'
        assert len(content) < 650
        # Reconstruct the dynamic button from its ID as Discord does after restart.
        button = await ReportButton.from_custom_id(interaction, None, REPORT_ID.fullmatch(interaction.data['custom_id']))
        await button.callback(interaction)
        fri.agent.member.assert_awaited_once_with(10, fresh=True)
        fri.api.assert_awaited_once_with('POST', f"/agent/reports/{report['id']}/view",
                                       {'guild_id': '123', 'user_id': '10'})
        first = interaction.edit_original_response.await_args.kwargs
        assert 'Learning details' in first['content'] and first['attachments'] == []
        assert first['allowed_mentions'].everyone is False
        interaction.followup.send.assert_not_awaited()
        assert all(child.item.label not in ('Apply', 'Approve', 'Allow coding') for child in first['view'].children)
        for page in ('1', '99', 'summary'):
            interaction.data['custom_id'] = f"fri:learning:{report['id']}:{page}"
            button = await ReportButton.from_custom_id(
                interaction, None, REPORT_ID.fullmatch(interaction.data['custom_id']))
            await button.callback(interaction)
        assert interaction.edit_original_response.await_count == 4
        assert interaction.edit_original_response.await_args.kwargs['content'] == content
        interaction.followup.send.assert_not_awaited()
    asyncio.run(scenario())


def test_forged_components_and_departed_owner_cannot_read_reports(learning):
    _, _, _, _, report = complete(learning)

    async def scenario():
        for field, value in [('guild_id', 123), ('user', SimpleNamespace(id=11)),
            ('message', SimpleNamespace(author=SimpleNamespace(id=1))),
            ('type', discord.InteractionType.application_command),
            ('data', {'custom_id': f"fri:learning:{report['id']}:approve"})]:
            fri, interaction = event(report)
            setattr(interaction, field, value)
            assert not report_component(interaction, 99, 10)
            await ReportButton(report['id'], '0').callback(interaction)
            fri.api.assert_not_awaited()
            interaction.edit_original_response.assert_not_awaited()
        fri, interaction = event(report)
        fri.agent.member.return_value = None
        await ReportButton(report['id'], '0').callback(interaction)
        fri.api.assert_not_awaited()
        interaction.edit_original_response.assert_not_awaited()
        assert interaction.followup.send.await_args.kwargs['ephemeral']
    asyncio.run(scenario())


def test_expired_or_temporarily_unavailable_report_keeps_original_message_retryable(learning):
    _, _, _, _, report = complete(learning)

    async def scenario():
        fri, interaction = event(report)
        fri.api.side_effect = commands.UserFeedbackCheckFailure('Gone or unavailable')
        await ReportButton(report['id'], '0').callback(interaction)
        interaction.edit_original_response.assert_not_awaited()
        assert interaction.followup.send.await_args.kwargs['ephemeral']
    asyncio.run(scenario())


def test_real_gateway_routes_owner_report_dm_but_not_other_members(monkeypatch, learning):
    """Through discord.py's own parser, which runs dynamic items before any dispatch: the button's check is the gate."""
    from discord.webhook.async_ import AsyncWebhookAdapter
    _, _, _, _, report = complete(learning)
    sent = []
    posted = {'id': '1420000000000000001', 'channel_id': '70', 'type': 0, 'content': '', 'flags': 0,
              'author': {'id': '99', 'username': 'fri', 'discriminator': '0', 'avatar': None, 'bot': True},
              'attachments': [], 'embeds': [], 'mentions': [], 'mention_roles': [], 'pinned': False,
              'mention_everyone': False, 'tts': False, 'timestamp': '2026-11-09T00:00:00+00:00',
              'components': [{'type': 1, 'components': [  # The button the click is on, as Discord sends it.
                  {'type': 2, 'style': 2, 'label': 'Details', 'custom_id': f"fri:learning:{report['id']}:0"}]}],
              'edited_timestamp': None}

    async def request(adapter, route, session=None, *, payload=None, **kwargs):  # Discord's HTTP, recorded.
        sent.append((route.method, route.path))
        if route.path.endswith('/callback'):
            return {'interaction': {'id': str(route.webhook_id), 'type': 6}}
        return posted

    def click(user):
        person = {'id': str(user), 'username': 'someone', 'discriminator': '0', 'avatar': None}
        message = posted
        return {'id': '1420000000000000003', 'application_id': '99', 'type': 3, 'token': 'synthetic', 'version': 1,
                'channel': {'id': '70', 'type': 1, 'recipients': [person]}, 'user': person, 'message': message,
                'data': {'custom_id': f"fri:learning:{report['id']}:0", 'component_type': 2},
                'locale': 'en-US', 'attachment_size_limit': 8388608, 'app_permissions': '0', 'entitlements': []}

    async def scenario():
        fri = configured(monkeypatch)
        fri._connection.user = discord.ClientUser(state=fri._connection, data={
            'id': '99', 'username': 'fri', 'discriminator': '0', 'avatar': None, 'bot': True})
        fri.agent = SimpleNamespace(member=AsyncMock(return_value=object()), close=lambda: None,
                                    taken_back_mark=lambda: 0, reports_held=lambda: False)
        fri.api = AsyncMock(return_value=report)
        await fri._async_setup_hook()
        fri.add_dynamic_items(ReportButton)
        with patch.object(AsyncWebhookAdapter, 'request', request):
            for user, reads in ((11, 0), (10, 1)):
                fri._connection.parse_interaction_create(click(user))
                for _ in range(30):
                    await asyncio.sleep(0)
                assert fri.api.await_count == reads
        fri.api.assert_awaited_once_with('POST', f"/agent/reports/{report['id']}/view",
                                         {'guild_id': '123', 'user_id': '10'})
        assert ('PATCH', '/webhooks/{webhook_id}/{webhook_token}/messages/@original') in sent
        await fri.close()
    asyncio.run(scenario())


def test_mobile_content_bounds_and_legacy_reports(learning):
    _, _, _, _, report = complete(learning)
    report['card'].update(member='@everyone **nickname**'*10, term='@here _term_'*10,
                          summary='@everyone **summary** 🦆'*100)
    report['body'] = ('@everyone *details* 🦆\n'*200)

    async def scenario():
        for page in ('summary', '0', '1', '99'):
            content, view = report_message(report, page)
            assert len(content.encode('utf-16-le'))//2 < 2000
            assert '@everyone' not in content and '@here' not in content
            assert view.is_persistent()
        for body in ('Legacy report', 'Learning pass interrupted.'):
            legacy = {'id': 'a'*32, 'body': body}
            content, view = report_message(legacy)
            assert 'Details' in content and view.children
            details, _ = report_message(legacy, '0')
            assert body in details
    asyncio.run(scenario())


def test_sends_compact_dm_then_acknowledges_with_no_attachment_or_model_call(learning):
    _, _, settings, scheduler, report = complete(learning)
    client = TestClient(create_app(settings))

    async def scenario():
        owner = dm_owner()

        async def api(method, path, payload=None):
            if path.endswith('/delivered'):
                owner.send.assert_awaited_once()
            response = client.request(method, path, headers=headers('fri'), json=payload)
            assert response.status_code == 200, response.text
            return response.json()

        fri = SimpleNamespace(owner_id=10, guild_id=123, workshop_id=456,
                              api=api, get_user=lambda _: owner)
        agent = Agent(fri)
        agent.run = AsyncMock()
        await agent.send_reports()
        agent.run.assert_not_awaited()
        assert owner.send.await_args.args[0] == summary(report)
        kwargs = owner.send.await_args.kwargs
        assert 'file' not in kwargs and 'embed' not in kwargs
        assert kwargs['view'].is_persistent() and kwargs['suppress_embeds']
        assert kwargs['allowed_mentions'].everyone is False
        assert not scheduler.reports() and scheduler.report(report['id'])
    asyncio.run(scenario())
