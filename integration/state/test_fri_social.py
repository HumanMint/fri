"""Offline complete reminder and group-plan workflows, including failure fences."""

import datetime as dt
import time

import pytest

from fri.state.fri_context import ChatSource
from fri.state.fri_social_store import Social, local_timestamp
from fri.state.store import Store

DM = {'guild_id': '123', 'user_id': '10', 'channel_id': '456', 'conversation_id': 'private:999'}
PUBLIC = {**DM, 'conversation_id': 'public:456'}


def source(offset=0, *, interaction=False, public=False, user='10', channel=None):
    return ChatSource(id=str(((int(time.time()*1000)-1420070400000) << 22) | offset),
        kind='discord_interaction' if interaction else 'discord_message', user_id=user,
        display_name='Test member', channel_id=channel or ('456' if public else '999'),
        guild_id='123' if public else None)


def future(days=1):
    return dt.datetime.fromtimestamp(time.time()+days*86400, dt.timezone.utc).strftime('%Y-%m-%dT%H:%M')


def reminder(social, offset=0):
    return social.reminder_prepare(DM, source(offset), 0, 'update the mods', future(), 'UTC')


def confirmed(social, offset=0):
    row = reminder(social, offset)
    social.bind('reminder', row['id'], DM, '888')
    return social.reminder_decide(row['id'], DM, source(offset+1, interaction=True), 0, 'confirm', '888')


def plan(social, offset=0):
    return social.plan_prepare(PUBLIC, source(offset, public=True), 0, 'Helldivers', future()+'\n'+future(2), 'UTC', 'help us choose times for Helldivers')


def published(social):
    row = plan(social)
    social.bind('plan', row['id'], PUBLIC, '777')
    return social.plan_decide(row['id'], PUBLIC, source(1, interaction=True, public=True), 0, 'publish', '777')


def due(store, item):
    with store.connection() as db:
        db.execute('UPDATE fri_reminders SET due=? WHERE id=?', (time.time()-1, item))


def test_times_reject_dst_gaps_folds_missing_zone_and_implicit_offsets():
    now = dt.datetime(2026, 10, 20, tzinfo=dt.timezone.utc).timestamp()
    with pytest.raises(ValueError, match='ambiguous'):
        local_timestamp('2026-11-01T01:30', 'America/Los_Angeles', now=now)
    with pytest.raises(ValueError, match='does not exist'):
        local_timestamp('2026-03-08T02:30', 'America/Los_Angeles', now=dt.datetime(2026, 3, 1, tzinfo=dt.timezone.utc).timestamp())
    assert local_timestamp('2026-11-01T09:30', 'UTC', now=now) == dt.datetime(2026, 11, 1, 9, 30, tzinfo=dt.timezone.utc).timestamp()
    for value, zone in [('2026-10-25T07:00+01:00', 'UTC'), ('2026-10-25T07:00', 'PST'), ('2026-10-25T07:00:01', 'UTC')]:
        with pytest.raises(ValueError):
            local_timestamp(value, zone, now=now)


def test_reminder_requires_bound_exact_member_dm_confirmation_and_survives_restart(store):
    social = Social(store)
    row = reminder(social)
    assert social.reminder_claim() is None and row['state'] == 'pending'
    social.bind('reminder', row['id'], DM, '888')
    for scope, event, preview in [({**DM, 'user_id': '11'}, source(1, interaction=True, user='11'), '888'),
                                  ({**DM, 'conversation_id': 'private:111'}, source(2, interaction=True, channel='111'), '888'),
                                  (DM, source(3), '888'), (DM, source(4, interaction=True), '889')]:
        with pytest.raises((ValueError, KeyError)):
            social.reminder_decide(row['id'], scope, event, 0, 'confirm', preview)
    result = social.reminder_decide(row['id'], DM, source(5, interaction=True), 0, 'confirm', '888')
    assert result['state'] == 'scheduled'
    social = Social(Store(store.path))
    assert social.reminder_list(DM)['items'][0]['state'] == 'scheduled'
    assert social.reminder_list({**DM, 'user_id': '11'})['items'] == []
    due(store, row['id'])
    claim = social.reminder_claim()
    assert claim['id'] == row['id'] and social.reminder_claim() is None
    social.reminder_sending(row['id'], claim['lease'])
    with pytest.raises(ValueError):
        social.reminder_sending(row['id'], claim['lease'])
    with store.connection() as db:
        db.execute('UPDATE fri_reminders SET lease_until=0')
    assert Social(Store(store.path)).reminder_claim() is None
    assert social.reminder_list(DM)['items'][0]['state'] == 'uncertain'
    social.reminder_finish(row['id'], claim['lease'], 'sent', '1234')
    assert social.reminder_list(DM)['items'][0]['state'] == 'sent'


def test_reminder_cancellation_expiry_quota_and_erasure(store):
    social = Social(store)
    first = confirmed(social)
    due(store, first['id'])
    claim = social.reminder_claim()
    assert claim
    cancelled = social.reminder_decide(first['id'], DM, source(3), 0, 'cancel')
    assert cancelled['state'] == 'cancelled' and not cancelled['body']
    with pytest.raises(ValueError):
        social.reminder_sending(first['id'], claim['lease'])
    for offset in range(4, 9):
        reminder(social, offset)
    with pytest.raises(ValueError, match='five'):
        reminder(social, 9)
    with store.connection() as db:
        db.execute("UPDATE fri_reminders SET created=0 WHERE state='pending'")
    assert {r['state'] for r in social.reminder_list(DM)['items']} == {'expired', 'cancelled'}
    fresh = confirmed(social, 20)
    due(store, fresh['id'])
    social.reminder_claim()
    store.personal_control('10', 'disable')
    assert social.reminder_claim() is None and not social.reminder_list(DM)['items']
    with pytest.raises(ValueError, match='Memory'):
        reminder(social, 30)


def test_group_plan_each_member_votes_once_organizer_finalizes_then_explicit_rsvp(store):
    social = Social(store)
    row = published(social)
    member = {**PUBLIC, 'user_id': '11'}
    event = source(2, public=True, interaction=True, user='11')
    vote = social.plan_decide(row['id'], member, event, 0, 'vote0', '777')
    assert vote['available'] == [1, 0]
    assert social.plan_decide(row['id'], member, event, 0, 'vote0', '777')['available'] == [1, 0]
    with pytest.raises(ValueError, match='organizer'):
        social.plan_decide(row['id'], member, source(3, public=True, interaction=True, user='11'), 0, 'final0', '777')
    finalized = social.plan_decide(row['id'], PUBLIC, source(4, public=True, interaction=True), 0, 'final0', '777')
    assert finalized['state'] == 'finalized' and finalized['selected'] == 0
    assert finalized['rsvps'] == {'going': 0, 'maybe': 0, 'cannot': 0}
    result = social.plan_decide(row['id'], member, source(5, public=True, interaction=True, user='11'), 0, 'going', '777')
    assert result['rsvps']['going'] == 1
    result = social.plan_decide(row['id'], member, source(6, public=True, interaction=True, user='11'), 0, 'maybe', '777')
    assert result['rsvps'] == {'going': 0, 'maybe': 1, 'cannot': 0}
    social = Social(Store(store.path))
    with store.connection() as db:
        assert social.plan_row(db, row['id'], PUBLIC)['rsvps']['maybe'] == 1
    store.personal_control('11', 'disable')
    with store.connection() as db:
        assert social.plan_row(db, row['id'], PUBLIC)['available'] == [0, 0]
    store.personal_control('10', 'disable')
    with store.connection() as db, pytest.raises(KeyError):
        social.plan_row(db, row['id'], PUBLIC)


@pytest.mark.parametrize('failure', ['other_author', 'other_channel', 'other_guild', 'other_card', 'old', 'message'])
def test_plan_interactions_are_bound_to_event_channel_card_and_identity(store, failure):
    social = Social(store)
    row = published(social)
    scope, event, preview = PUBLIC.copy(), source(3, public=True, interaction=True), '777'
    if failure == 'other_author':
        scope['user_id'] = '11'
    elif failure == 'other_channel':
        scope['conversation_id'] = 'public:1234'
        event = event.model_copy(update={'channel_id': '1234'})
    elif failure == 'other_guild':
        scope['guild_id'] = '124'
        event = event.model_copy(update={'guild_id': '124'})
    elif failure == 'other_card':
        preview = '778'
    elif failure == 'old':
        event = event.model_copy(update={'id': '100000000000000001'})
    else:
        event = event.model_copy(update={'kind': 'discord_message'})
    with pytest.raises((ValueError, KeyError)):
        social.plan_decide(row['id'], scope, event, 0, 'vote0', preview)
