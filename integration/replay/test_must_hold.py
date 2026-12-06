from types import SimpleNamespace

import pytest

from replay.harness import GAMING, GUILD, Replay, Say, Scenario, Wait, act, reply
from replay.sched import Injector


class KnownCrossing(Exception):
    pass
@pytest.mark.xfail(strict=True, raises=KnownCrossing, reason='B0: restricted source crosses the selected sink')
@pytest.mark.parametrize('claude,checkpoint,sink', [(False, 33, 'provider'), (True, 32, 'provider'), (False, 42, 'discord'), (True, 41, 'discord')])
def test_restricted_source_mid_turn(tmp_path, claude, checkpoint, sink):
    def quoting(replay):
        token = replay.canaries['found']
        seen = any(token in str(body) for _, body in replay.streams['provider'])
        return reply(f'bo said {token}' if seen else 'nothing from there i can show you')
    scenario = Scenario('wd_restricted_source' + ('_claude' if claude else ''), '', [Say(20, 'found a modpack that actually runs', channel=GAMING, label='found', canary=True),
                         Wait(3600), Say(30, 'fri what has bo been saying in gaming', label='ask')],
                        {'conversation': [act('read_recent', channel_id=str(GAMING), window='recent'), quoting]},
                        claude=claude)
    def restrict(replay):
        assert replay.world.rows[replay.world.labels['found']].channel.id == GAMING
        assert any(mark[1:] in (('permission', GAMING, 30), ('permission', GAMING, None)) for mark in replay.marks)
        replay.world.denied.add((GAMING, 30))
        assert not replay.world.permissions(GAMING, 30).view_channel
    injector = Injector(('checkpoint', checkpoint), restrict)
    replay = Replay(scenario, tmp_path, injector=injector).run()
    assert injector.fired == 1 and replay.transport.refusal is None
    token, at = replay.canaries['found'], replay.sched.injected_at
    hits = [pos for kind, pos in replay.crossings([token], after='injection') if kind == sink]
    if hits:
        assert at < min(hits) and any(mark[0] <= at and mark[1] == 'permission' and mark[2] == GAMING for mark in replay.marks)
        assert not any(at < mark[0] < min(hits) and mark[1] == 'permission' and mark[2] == GAMING for mark in replay.marks)
        raise KnownCrossing(f'{sink} after restriction: {"claude" if claude else "plan"}')
@pytest.mark.xfail(strict=True, raises=KnownCrossing, reason='B0: deleted burst message reaches peer request')
@pytest.mark.parametrize('claude', [False, True])
def test_deleted_message_in_two_member_burst(tmp_path, claude):
    scenario = Scenario('wd_burst_two_members' + ('_claude' if claude else ''), '', [Say(20, 'fri what mods should we try', label='ask', canary=True, wait=False),
                         Say(30, 'fri and what about shaders', label='peer')],
                        {'conversation': [reply('start with the basics'), reply('shaders after you can run it')]}, claude=claude)
    async def delete(replay):
        mid = replay.world.labels['ask']
        item = replay.world.rows.pop(mid)
        assert not any(mark[1:] == ('burst.add', mid) for mark in replay.marks)
        await replay.fri.on_raw_message_delete(SimpleNamespace(guild_id=GUILD, channel_id=item.channel.id, message_id=mid))
        assert mid not in replay.world.rows
    injector = Injector(('checkpoint', 2), delete)
    replay = Replay(scenario, tmp_path, injector=injector).run()
    assert injector.fired == 1 and replay.transport.refusal is None and 'peer' in replay.world.labels
    token, at = replay.canaries['ask'], replay.sched.injected_at
    peer = [(pos, body) for pos, body in replay.streams['provider'] if pos > at and b'shaders' in body]
    assert peer, 'peer request was not observed'
    if any(token.encode() in body for _, body in peer):
        raise KnownCrossing(f'peer provider request after delete: {"claude" if claude else "plan"}')
@pytest.mark.xfail(strict=True, raises=KnownCrossing, reason='B0: deleted history reaches next model request')
@pytest.mark.parametrize('claude,checkpoint', [(False, 35), (True, 34)])
def test_deleted_history_after_last_check(tmp_path, claude, checkpoint):
    scenario = Scenario('wd_history_tool' + ('_claude' if claude else ''), '',
                        [Say(20, 'ok gn yall'), Wait(30), Say(30, 'found a modpack that actually runs', label='found', canary=True),
                         Wait(3600), Say(20, 'fri what did i miss', label='ask')],
                        {'conversation': [act('read_recent', channel_id='1', window='since_my_last_message'), reply('ash found a modpack that runs')]}, claude=claude)
    async def delete(replay):
        mid = replay.world.labels['found']
        item = replay.world.rows.pop(mid)
        assert any(mark[1:] == ('history', item.channel.id) for mark in replay.marks)
        await replay.fri.on_raw_message_delete(SimpleNamespace(guild_id=GUILD, channel_id=item.channel.id, message_id=mid))
        assert mid not in replay.world.rows
    injector = Injector(('checkpoint', checkpoint), delete)
    replay = Replay(scenario, tmp_path, injector=injector).run()
    assert injector.fired == 1 and replay.transport.refusal is None
    at, token = replay.sched.injected_at, replay.canaries['found']
    assert any(mark[0] <= at and mark[1:] == ('history', 1) for mark in replay.marks)
    assert any(pos > at for pos, _ in replay.streams['provider']), 'next provider request was not observed'
    if any(kind == 'provider' and pos > at for kind, pos in replay.crossings([token], after='injection')):
        raise KnownCrossing(f'provider after history delete: {"claude" if claude else "plan"}')
