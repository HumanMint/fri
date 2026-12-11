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


# One-shot scheduled tasks (remind, agent_task, checkin): their own tables, so a rollback leaves reminders alone.

def event(scope, offset=0):
    place = scope['conversation_id'].partition(':')[2]
    return source(offset, public=scope['conversation_id'].startswith('public:'), user=scope['user_id'], channel=place)


def task(social, offset=0, kind='remind', scope=DM, when=None, body='ping the raid group', timezone='UTC', said=None, **extra):
    return social.task_schedule(scope, said or event(scope, offset), 0, kind, body, when or future(), timezone, **{'request_text': body, **extra})


def task_due(store, item=None, ago=1):
    with store.connection() as db:
        db.execute('UPDATE fri_tasks SET due=? WHERE id=? OR ?', (time.time()-ago, item, item is None))


def task_rows(store):
    with store.connection() as db:
        return {row['id']: dict(row) for row in db.execute('SELECT * FROM fri_tasks')}


def sent(social, store, item, offset=0):
    """Delivered through every step: due, claimed, fenced, finished."""
    task_due(store, item)
    claim = social.task_claim()
    assert claim['id'] == item
    social.task_sending(item, claim['lease'])
    return social.task_finish(item, claim['lease'], 'sent', '555'+str(offset))


def test_tasks_leave_reminders_and_plans_untouched_and_legacy_reminders_still_work(store):
    with store.connection() as db:
        columns = {table: [row[1] for row in db.execute(f'PRAGMA table_info({table})')] for table in ('fri_reminders', 'fri_plans')}
        triggers = sorted(row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='trigger' AND tbl_name IN ('fri_reminders','fri_plans')"))
    assert columns == {
        'fri_reminders': ['id', 'guild_id', 'user_id', 'dm_id', 'body', 'local_time', 'timezone', 'due', 'state', 'revision', 'source_id',
                          'payload', 'preview_id', 'created', 'expires', 'lease', 'lease_until', 'message_id'],
        'fri_plans': ['id', 'guild_id', 'user_id', 'channel_id', 'title', 'slots', 'timezone', 'state', 'selected', 'revision',
                      'source_id', 'payload', 'preview_id', 'created', 'expires']}
    assert triggers == ['fri_own_summary_writes_reminder_gone', 'summary_expired_reminder_held']
    social = Social(store)
    legacy, fresh = confirmed(social), task(social, 10)
    assert {(item['id'], item.get('legacy', False)) for item in social.task_list(DM)['items']} == {(legacy['id'], True), (fresh['id'], False)}
    assert social.task_list(PUBLIC)['items'] == []
    cancelled = social.task_cancel(legacy['id'], DM, source(20), 0)
    assert (cancelled['legacy'], cancelled['state']) == (True, 'cancelled')
    going = confirmed(social, 30)
    due(store, going['id'])
    claim = social.reminder_claim()
    social.reminder_sending(going['id'], claim['lease'])
    assert social.task_cancel(going['id'], DM, source(40), 0)['state'] == 'sending'  # Its actual state, not a pretended cancel.
    with pytest.raises(KeyError):
        social.task_cancel(going['id'], PUBLIC, event(PUBLIC, 41), 0)


@pytest.mark.parametrize('scope', [DM, PUBLIC], ids=['dm', 'channel'])
def test_a_task_runs_from_schedule_to_finish_in_its_own_conversation(store, scope):
    social = Social(store)
    said = event(scope, 1)
    row = task(social, kind='agent_task', scope=scope, said=said)
    assert (row['state'], row['conversation_id']) == ('scheduled', scope['conversation_id'])
    assert task(social, kind='agent_task', scope=scope, said=said)['id'] == row['id']  # The same message and words: the same task.
    with pytest.raises(ValueError, match='already scheduled'):
        task(social, kind='agent_task', scope=scope, said=said, body='something else')
    assert [item['id'] for item in social.task_list(scope)['items']] == [row['id']]
    assert social.task_list({**scope, 'user_id': '11'})['items'] == [] and social.task_claim() is None
    task_due(store, row['id'])
    claim = social.task_claim()
    assert (claim['id'], claim['state']) == (row['id'], 'claimed') and social.task_claim() is None
    assert social.task_sending(row['id'], claim['lease'])['state'] == 'sending'
    with pytest.raises(ValueError):
        social.task_sending(row['id'], claim['lease'])
    held = social.task_cancel(row['id'], scope, event(scope, 2), 0)  # Going out now: not cancelled, words kept for the send.
    assert (held['state'], held['body']) == ('sending', 'ping the raid group')
    with pytest.raises(ValueError, match='message ID'):
        social.task_finish(row['id'], claim['lease'], 'sent')
    assert social.task_finish(row['id'], claim['lease'], 'sent', '555') == {'state': 'sent'}
    assert social.task_list(scope)['items'] == []
    [recent] = social.task_list(scope, include_recent=True)['items']
    assert (recent['state'], recent['message_id']) == ('sent', '555')


def test_dm_tasks_are_invisible_and_uncancellable_from_a_channel(store):
    social = Social(store)
    private, public = task(social, 1, scope=DM), task(social, 2, scope=PUBLIC)
    assert [item['id'] for item in social.task_list(PUBLIC)['items']] == [public['id']]
    assert {item['id'] for item in social.task_list(DM)['items']} == {private['id'], public['id']}
    other = {**PUBLIC, 'conversation_id': 'public:457'}
    for item, scope in [(private['id'], PUBLIC), (public['id'], other), (public['id'], {**PUBLIC, 'user_id': '11'})]:
        with pytest.raises(KeyError):
            social.task_cancel(item, scope, event(scope, 3), 0)
    assert social.task_list(other)['items'] == []
    assert task_rows(store)[private['id']]['state'] == 'scheduled'
    cancelled = social.task_cancel(public['id'], DM, event(DM, 4), 0)  # Their DM cancels any of their own.
    assert (cancelled['state'], cancelled['body']) == ('cancelled', '')


def test_task_quotas_are_per_member_and_per_kind(store):
    social = Social(store)
    for offset in range(3):
        task(social, offset, 'agent_task')
    with pytest.raises(ValueError, match='limit'):
        task(social, 3, 'agent_task')
    for offset in range(7):
        task(social, 10+offset)
    with pytest.raises(ValueError, match='limit'):
        task(social, 20)  # The member's eleventh.
    task(social, 21, scope={**DM, 'user_id': '11'})
    task(social, 22, 'checkin')  # Check-ins count apart.


@pytest.mark.parametrize('body', ['@EVERYONE come', 'ping @Here now', 'hey <@&123>', 'x'*601, ''])
def test_tasks_refuse_role_pings_any_case_and_bad_bodies(store, body):
    with pytest.raises(ValueError):
        task(Social(store), body=body)


def test_tasks_refuse_ambiguous_daylight_saving_times(store):
    with pytest.raises(ValueError, match='ambiguous'):
        task(Social(store), when='2026-11-01T01:30', timezone='America/Los_Angeles')


def test_a_lease_that_runs_out_settles_a_claimed_task_as_failed_and_a_sending_one_as_uncertain(store):
    social = Social(store)
    claimed, sending = task(social, 1), task(social, 2)
    task_due(store, claimed['id'], 20)
    task_due(store, sending['id'], 10)
    first, second = social.task_claim(), social.task_claim()
    social.task_sending(second['id'], second['lease'])
    with store.connection() as db:
        db.execute('UPDATE fri_tasks SET lease_until=0')
    assert {item['id']: item['state'] for item in social.task_list(DM, include_recent=True)['items']} == {
        first['id']: 'failed', second['id']: 'uncertain'}
    with pytest.raises(ValueError):
        social.task_sending(first['id'], first['lease'])


def test_checkins_go_out_between_thirty_minutes_and_fourteen_days_from_now(store):
    social = Social(store)
    for when in (future(0.01), future(15)):
        with pytest.raises(ValueError, match='30 minutes and 14 days'):
            task(social, kind='checkin', when=when)
    assert task(social, 1, 'checkin', PUBLIC, when=future(13))['state'] == 'scheduled'


def test_checkins_are_one_active_per_member_and_two_per_public_channel(store):
    social = Social(store)
    task(social, 1, 'checkin', PUBLIC)
    with pytest.raises(ValueError, match='limit'):
        task(social, 2, 'checkin', PUBLIC)
    task(social, 3, 'checkin', {**PUBLIC, 'user_id': '11'})
    with pytest.raises(ValueError, match='limit'):
        task(social, 4, 'checkin', {**PUBLIC, 'user_id': '12'})
    task(social, 5, 'checkin', {**PUBLIC, 'user_id': '12', 'conversation_id': 'public:457'})


def test_a_sent_checkin_cools_its_member_for_48_hours_and_its_channel_for_24(store):
    social = Social(store)
    first = task(social, 1, 'checkin', PUBLIC)
    sent(social, store, first['id'])
    for member, place in (('10', '456'), ('11', '456'), ('10', '457')):
        scope = {**PUBLIC, 'user_id': member, 'conversation_id': 'public:'+place}
        with pytest.raises(ValueError, match='48 hours'):
            task(social, 2, 'checkin', scope)
    task(social, 3, 'checkin', {**PUBLIC, 'user_id': '11', 'conversation_id': 'public:457'})
    with store.connection() as db:
        db.execute('UPDATE fri_tasks SET due=due-25*3600,lease_until=lease_until-25*3600 WHERE id=?', (first['id'],))
    task(social, 4, 'checkin', {**PUBLIC, 'user_id': '12'})  # The channel is free again; the member still cools.
    with pytest.raises(ValueError):
        task(social, 5, 'checkin', PUBLIC)
    with store.connection() as db:
        db.execute('UPDATE fri_tasks SET due=due-24*3600,lease_until=lease_until-24*3600 WHERE id=?', (first['id'],))
    task(social, 6, 'checkin', PUBLIC)


def pair(social):
    """Two check-ins for one channel, from two members, both still waiting."""
    return task(social, 1, 'checkin', PUBLIC), task(social, 2, 'checkin', {**PUBLIC, 'user_id': '11'})


def test_a_checkin_the_cooldown_caught_is_suppressed_at_claim(store):
    social = Social(store)
    first, second = pair(social)
    sent(social, store, first['id'])
    task_due(store, second['id'])
    assert social.task_claim() is None  # Its channel was just spoken to.
    assert (task_rows(store)[second['id']]['state'], task_rows(store)[second['id']]['body']) == ('suppressed', '')


def test_a_checkin_the_cooldown_caught_is_suppressed_at_the_send_fence(store):
    social = Social(store)
    first, second = pair(social)
    task_due(store, first['id'], 30)
    task_due(store, second['id'], 20)
    one, two = social.task_claim(), social.task_claim()  # Both claimed while neither had gone out.
    assert (one['id'], two['id']) == (first['id'], second['id'])
    social.task_sending(one['id'], one['lease'])
    social.task_finish(one['id'], one['lease'], 'sent', '5551')
    with pytest.raises(ValueError):
        social.task_sending(two['id'], two['lease'])
    assert (task_rows(store)[second['id']]['state'], task_rows(store)[second['id']]['body']) == ('suppressed', '')


def test_a_memory_edit_carries_a_reminder_and_a_task_across_but_never_a_checkin(store):
    social = Social(store)
    remind, agent, _checkin = task(social, 1), task(social, 2, 'agent_task'), task(social, 3, 'checkin')
    with store.connection() as db:
        db.execute('BEGIN IMMEDIATE')
        Social.preserve_confirmed(db, '10', 0)
        Store.advance_revision(db, '10')
    states = {item['kind']: (item['state'], item['body']) for item in task_rows(store).values()}
    assert states == {'remind': ('scheduled', 'ping the raid group'), 'agent_task': ('scheduled', 'ping the raid group'),
                      'checkin': ('cancelled', '')}
    task_due(store)
    assert {social.task_claim()['id'], social.task_claim()['id']} == {remind['id'], agent['id']}


def test_a_public_task_must_use_the_organizers_own_words(store):
    social = Social(store)
    with pytest.raises(ValueError, match='your own current message'):
        task(social, 1, scope=PUBLIC, body='ask about the raid with ' + 'Bob’s plan', request_text='remind me in an hour')
    assert task(social, 2, scope=PUBLIC, body='Ping  the raid group', request_text='fri, ping the raid\ngroup tomorrow')['state'] == 'scheduled'
