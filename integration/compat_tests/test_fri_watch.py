import asyncio
import datetime
import itertools
import json
import sys
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import discord
import pytest

from compat_tests.fri_actions_helpers import harness
from compat_tests.mention_helpers import TextChannel
from compat_tests.shared_helpers import (
    control_body,  # noqa: F401
    event,
    headers,
)
from compat_tests.test_fri_runtime import configured
from compat_tests.test_gene_controls import controls_api  # noqa: F401
from fri.fri import patiently
from fri.fri_agent import Agent
from fri.fri_errors import UNREACHABLE, ControllerRejected, ControllerUnavailable
from fri.fri_watch import CHECKS, NOT_OFFERED, NOT_TAKING, Watch, health_requested


def beat(controls, age=0, **changes):
    """Gene's runtime heartbeat as the controller last stored it, `age` seconds ago."""
    body = {'guild_id': '123', 'sha': 'c0ffee1'+'0'*33, 'started': time.time()-3600,
            'guild_connected': True, 'controls_running': True, **changes}
    with controls.store.connection() as db:
        db.execute('INSERT OR REPLACE INTO gene_runtime_health VALUES (1,?,?)', (time.time()-age, json.dumps(body)))


def stale_catalog(controls):
    with controls.store.connection() as db:
        db.execute('UPDATE gene_control_catalog SET at=? WHERE id=1', (time.time()-60,))


def routed(fri, client, paths=None):
    async def api(method, path, value=None):
        if paths is not None:
            paths.append(path)
        response = client.request(method, path, headers=headers('fri'), json=value)
        if response.status_code >= 400:
            raise ControllerRejected(response.json()['detail'])
        return response.json()
    fri.api = api


def owner_dm(fri):
    """The owner's DM channel. Like Discord's enforce_nonce, a repeated nonce returns the first message."""
    dm = SimpleNamespace(id=777, messages={}, nonces={}, sends=[], edits=[], hang=None, fail_send=None,
                         landed=False, fail_edit=None, tries=0)
    async def send(content, *, nonce=None, **options):
        dm.tries += 1
        if dm.hang:
            await dm.hang.wait()
        if nonce is not None and nonce in dm.nonces:
            return dm.nonces[nonce]
        if dm.fail_send and not dm.landed:
            raise dm.fail_send
        made = sys.modules['fri.fri_watch'].time.time()  # Discord's clock, which agrees with Fri's, faked or not.
        sent = SimpleNamespace(id=556+len(dm.messages), channel=dm, content=content, author=SimpleNamespace(id=99),
                               created_at=datetime.datetime.fromtimestamp(made, datetime.timezone.utc))
        dm.messages[sent.id] = sent
        dm.sends.append(content)
        if nonce is not None:
            dm.nonces[nonce] = sent
        if dm.fail_send:  # Discord took it; Fri never heard back.
            raise dm.fail_send
        return sent
    async def history(limit=100, after=None, oldest_first=None):
        found = sorted(dm.messages.values(), key=lambda sent: sent.created_at,
                       reverse=not (after is not None if oldest_first is None else oldest_first))
        for sent in [sent for sent in found if after is None or sent.created_at > after][:limit]:
            yield sent
    def message(mid):
        async def edit(*, content, **options):
            if dm.fail_edit:
                raise dm.fail_edit
            dm.messages[mid].content = content
            dm.edits.append((mid, content))
        return SimpleNamespace(edit=edit)
    dm.send, dm.history, dm.get_partial_message = send, history, message
    owner = SimpleNamespace(id=10, send=send, dm_channel=None, create_dm=AsyncMock(return_value=dm))
    fri.get_user = lambda uid: owner if uid == 10 else None
    fri.get_channel = lambda cid: dm if cid == 777 else None
    fri._connection.user = SimpleNamespace(id=99)
    return dm


def http(status, code=0):
    import discord
    kind = {404: discord.NotFound, 403: discord.Forbidden}.get(status, discord.HTTPException)
    return kind(SimpleNamespace(status=status, reason='x'), {'code': code, 'message': 'x'})


def test_gene_outage_gets_one_owner_dm_edited_on_recovery_and_survives_restart(monkeypatch, tmp_path, controls_api):  # noqa: F811
    async def scenario():
        client, controls = controls_api
        fri = configured(monkeypatch)
        fri.data = tmp_path
        routed(fri, client)
        dm = owner_dm(fri)
        sends, edits = dm.sends, dm.edits
        try:
            beat(controls)
            await fri.watcher.check()
            assert not sends and fri.watcher.state['bad'] == 0
            beat(controls, age=420)  # Seven minutes without a heartbeat.
            for _ in range(CHECKS-1):
                await fri.watcher.check()
            assert not sends
            await fri.watcher.check()
            assert len(sends) == 1
            assert 'gene’s been dead since <t:' in sends[0] and 'last heartbeat 7 min ago' in sends[0]
            assert 'release c0ffee1' in sends[0] and 'i can’t restart it' in sends[0]
            await fri.watcher.check()
            assert len(sends) == 1 and not edits  # One DM per outage.
            # A restart mid-outage reads the private state file, so it neither repeats nor forgets the DM.
            fri.watcher = Watch(fri)
            await fri.watcher.check()
            assert len(sends) == 1
            beat(controls)
            await fri.watcher.check()
            assert len(sends) == 1 and len(edits) == 1
            assert edits[0][0] == 556 and edits[0][1].startswith(sends[0]) and '-# back at <t:' in edits[0][1]
            assert 'down about 7 min' in edits[0][1] or 'down about 8 min' in edits[0][1]
            await fri.watcher.check()
            assert len(edits) == 1 and not fri.watcher.state['alert']['open']
            assert json.loads((tmp_path/'fri-watch.json').read_text())['alert']['message_id'] == '556'
        finally:
            await fri.close()
    asyncio.run(scenario())


@pytest.mark.parametrize('changes,expected', [
    ({'guild_connected': False}, 'cut off from discord'),
    ({'controls_running': False}, 'command runner has been dead'),
])
def test_a_live_but_broken_gene_is_an_outage_too(monkeypatch, tmp_path, controls_api, changes, expected):  # noqa: F811
    async def scenario():
        client, controls = controls_api
        fri = configured(monkeypatch)
        fri.data = tmp_path
        routed(fri, client)
        sends = owner_dm(fri).sends
        try:
            beat(controls, **changes)
            for _ in range(CHECKS):
                await fri.watcher.check()
            assert len(sends) == 1 and expected in sends[0]
        finally:
            await fri.close()
    asyncio.run(scenario())


def stuck_tick(monkeypatch, fri, stage):
    """Fri's heartbeat tick, started now and running `stage`, on a fake clock the watch reads too."""
    clock = [time.time()]
    monkeypatch.setattr('fri.fri_watch.time', SimpleNamespace(time=lambda: clock[0], monotonic=lambda: clock[0]))
    agent = fri.agent = Agent(fri)
    agent.heartbeat_ticking, agent.heartbeat_current = clock[0], {'stage': stage, 'since': clock[0]}
    agent.heartbeat_progress = clock[0]
    return agent, clock


@pytest.mark.parametrize('failure,expected', [
    (ControllerUnavailable(UNREACHABLE), 'haven’t reached gene’s controller'),
    (TimeoutError(), 'haven’t reached gene’s controller'),
    (ControllerRejected('Unsupported Fri contract'), 'rejecting my health checks'),
])
def test_controller_trouble_is_its_own_outage(monkeypatch, tmp_path, failure, expected):
    async def scenario():
        fri = configured(monkeypatch)
        fri.data = tmp_path
        fri.api = AsyncMock(side_effect=failure)
        sends = owner_dm(fri).sends
        try:
            for _ in range(CHECKS):
                await fri.watcher.check()
            assert len(sends) == 1 and expected in sends[0]
            assert fri.api.await_args.args[:2] == ('POST', '/controls/health')
        finally:
            await fri.close()
    asyncio.run(scenario())


class Crash(BaseException):
    """Fri's process dying mid-call: no handler of Fri's runs."""


GOOD = {'heartbeat_age_seconds': 1, 'runtime': {'guild_connected': True, 'controls_running': True}}


def test_quick_control_with_gene_down_answers_at_once_without_charging_or_queueing(monkeypatch, tmp_path, controls_api):  # noqa: F811
    async def scenario():
        client, controls = controls_api
        fri, _, _, _ = harness(monkeypatch, tmp_path)
        paths = []
        routed(fri, client, paths)
        fri.chat.respond = AsyncMock(side_effect=AssertionError('quick controls never use a model'))
        stale_catalog(controls)
        actual = event(user=20, channel=1, content='fri stop the music')
        actual.id = int(control_body()['source']['id'])
        actual.webhook_id = None
        actual.channel.fetch_message = AsyncMock(return_value=actual)
        try:
            result = await fri.talk(123, 1, 20, actual.content, 'public', event=actual)
            assert result.reply == NOT_TAKING
            assert '/controls/catalog' in paths
            assert '/chat/operations/admit' not in paths and '/controls' not in paths
            fri.watcher.state = {'alert': {'open': True, 'kind': 'stale', 'text': 'x', 'message_id': '556',
                                           'shown': 'x'}}
            result = await fri.talk(123, 1, 20, actual.content, 'public', event=actual)
            assert result.reply == NOT_TAKING+' owner already knows.'
            client.post('/runtime/controls/poll', headers=headers('runtime'), json={'actions': ['queue']})
            result = await fri.talk(123, 1, 20, actual.content, 'public', event=actual)
            assert result.reply == NOT_OFFERED  # Gene is up; Red just isn't offering this one.
            with controls.store.connection() as db:
                assert db.execute('SELECT count(*) FROM gene_controls').fetchone()[0] == 0
            assert '/chat/operations/admit' not in paths and '/controls' not in paths
            fri.chat.respond.assert_not_awaited()
        finally:
            await fri.close()
    asyncio.run(scenario())


IDS = itertools.count(1)


def message(content='fri you there?', channel=456, guild=123, user=11, **changes):
    """A fresh Discord message each time: the agent ignores a second delivery of the same ID."""
    where = SimpleNamespace(id=guild) if guild else None
    place = (TextChannel(id=channel, guild=where) if where else
             Mock(spec=discord.DMChannel, guild=None, id=channel, recipient=SimpleNamespace(id=user)))  # Shapes the kernel can resolve.
    value = SimpleNamespace(id=next(IDS), guild=where,
        channel=place, author=SimpleNamespace(id=user, bot=False, display_name='friend'),
        content=content, mentions=[], reference=None, webhook_id=None, reply=AsyncMock())
    for key, item in changes.items():
        setattr(value, key, item)
    value.channel.fetch_message = AsyncMock(return_value=value)  # Unchanged since Fri read it.
    return value


def down_agent():
    fri = SimpleNamespace(owner_id=10, guild_id=123, workshop_id=456, user=SimpleNamespace(id=99),
                          hear=lambda message: False, api=AsyncMock(side_effect=ControllerUnavailable(UNREACHABLE)))
    agent = Agent(fri)
    agent.state['config']['enabled'] = True
    agent.profile = AsyncMock(side_effect=ControllerUnavailable(UNREACHABLE))
    agent.respond = AsyncMock()
    return agent


def test_controller_outage_gets_one_fixed_notice_per_channel_instead_of_silence():
    async def scenario():
        agent = down_agent()
        first = message()
        with pytest.raises(ControllerUnavailable):  # on_message still logs the failure.
            await agent.handle(first)
        first.reply.assert_awaited_once()
        assert first.reply.await_args.args == (UNREACHABLE,)
        assert first.reply.await_args.kwargs['mention_author'] is False
        again = message()
        with pytest.raises(ControllerUnavailable):
            await agent.handle(again)
        again.reply.assert_not_awaited()  # Once per channel per five minutes.
        agent.unreachable_notices[456] -= 301
        later = message()
        with pytest.raises(ControllerUnavailable):
            await agent.handle(later)
        later.reply.assert_awaited_once()
        agent.respond.assert_not_awaited()
    asyncio.run(scenario())


def test_reply_path_controller_failures_share_the_one_notice_and_never_show_its_detail():
    from contextlib import asynccontextmanager
    @asynccontextmanager
    async def typing():
        yield
    async def scenario():
        agent = down_agent()
        agent.fri.talk = AsyncMock(side_effect=ControllerUnavailable('sqlite3.OperationalError: database is locked'))
        agent.fri.waiting_notices = SimpleNamespace(clear=AsyncMock(), send=AsyncMock())
        agent.ambient_ready = lambda *args: True
        first, second, ambient = message(), message(), message(channel=457)
        for each in (first, second, ambient):
            each.channel.typing = typing
        await agent.reply_once(first, 'you there?')
        await agent.reply_once(second, 'hello??')
        await agent.reply_once(ambient, 'lol', ambient=True)  # Nobody asked; no notice either.
        assert first.reply.await_args.args == (UNREACHABLE,)
        second.reply.assert_not_awaited()
        ambient.reply.assert_not_awaited()
    asyncio.run(scenario())


def test_controller_5xx_detail_stays_in_the_log(monkeypatch):
    class Response:
        status = 500
        async def json(self):
            return {'detail': 'sqlite3.OperationalError: database is locked'}
        async def __aenter__(self):
            return self
        async def __aexit__(self, *exc):
            return False
    async def scenario():
        fri = configured(monkeypatch)
        fri.session = SimpleNamespace(request=lambda *a, **k: Response())
        with pytest.raises(ControllerUnavailable) as caught:
            await fri.api('GET', '/fri/contract')
        assert str(caught.value) == UNREACHABLE
        fri.session = None
        await fri.close()
    asyncio.run(scenario())


@pytest.mark.parametrize('text,ok', [
    ('health', True), ('fri health', True), ('fri, health check', True), ('show me your health', True),
    ('healthcheck', True), ('health report pls', True), ('Fri health?', True),
    ('how is your health going', False), ('health potions are op', False), ('fri status', False),
    ('mental health day', False),
])
def test_health_request_is_an_exact_phrase(text, ok):
    assert health_requested(text) is ok


def test_owner_health_report_works_in_dm_with_the_controller_down_and_records_nothing(monkeypatch, tmp_path):
    async def scenario():
        fri, agent, _, _ = harness(monkeypatch, tmp_path)
        fri.api = AsyncMock(side_effect=ControllerUnavailable(UNREACHABLE))
        fri.get_guild = lambda _: None
        (tmp_path/'usage').mkdir()
        (tmp_path/'usage'/'a.json').write_text('{}')
        agent.heartbeat_status, agent.heartbeat_finished = 'deferred', time.time()-95
        fri.watcher.state = {'bad': 2, 'kind': 'unreachable', 'checked': time.time()-30}
        agent.member = AsyncMock(return_value=SimpleNamespace(id=10))
        fri._connection.user = SimpleNamespace(id=99)
        dm = message('fri health', guild=None, user=10)
        try:
            await agent.handle(dm)
            report = dm.reply.await_args.args[0]
            assert report.startswith('vitals as of <t:')
            assert 'discord not connected' in report and 'heartbeat deferred (95s ago)' in report
            assert 'heartbeat stopped' in report and 'watch stopped' in report
            assert 'usage receipts waiting: 1' in report
            assert '- controller: unreachable' in report and '- gene: unreachable' in report
            assert '2 bad reads in a row (unreachable)' in report
            assert dm.reply.await_args.kwargs['suppress_embeds'] is True
            called = [call.args[1] for call in fri.api.await_args_list]
            assert sorted(called) == ['/controls/health', '/status']  # No turn, context or usage write.
        finally:
            await fri.close()
    asyncio.run(scenario())


def test_health_report_stays_out_of_channels_and_other_members(monkeypatch, tmp_path):
    async def scenario():
        fri, agent, _, _ = harness(monkeypatch, tmp_path)
        fri._connection.user = SimpleNamespace(id=99)
        fri.api = AsyncMock(side_effect=AssertionError('no controller reads'))
        public = message('fri health', channel=1, user=10)
        assert await agent.owner_control(public, 'fri health')
        assert public.reply.await_args.args == ('dm me for that one.',)
        member = message('fri health', guild=None, user=11)
        assert not await agent.owner_control(member, 'fri health')
        lab = message('fri health', guild=777, user=10)
        assert not await agent.owner_control(lab, 'fri health')
        fri.api.assert_not_awaited()
        await fri.close()
    asyncio.run(scenario())


@pytest.mark.parametrize('status,body', [(401, 'text'), (403, 'html'), (404, 'garbled'), (401, 'cut off'),
                                         (403, 'stalled'), (502, 'html'), (200, 'html')])
def test_a_refusal_that_isnt_json_is_still_a_refusal(monkeypatch, tmp_path, status, body):
    """A proxy's or a wrong URL's own error page: the status decides, never the body."""
    import aiohttp
    class Response:
        def __init__(self):
            self.status = status
        async def json(self):
            if body == 'garbled':
                raise json.JSONDecodeError('Expecting value', '<', 0)
            if body == 'cut off':
                raise aiohttp.ClientPayloadError('Response payload is not completed')
            if body == 'stalled':
                raise TimeoutError
            raise aiohttp.ContentTypeError(SimpleNamespace(real_url='http://controller/fri/contract'), (),
                                           message=f'unexpected mimetype: text/{body}')
        async def __aenter__(self):
            return self
        async def __aexit__(self, *exc):
            return False
    async def scenario():
        fri = configured(monkeypatch)
        fri.data = tmp_path
        fri.session = request = SimpleNamespace(calls=0)
        def start(*args, **kwargs):
            request.calls += 1
            return Response()
        request.request = start
        try:
            if 400 <= status < 500:
                with pytest.raises(ControllerRejected) as caught:  # Startup stops at once, as on any rejection.
                    await asyncio.wait_for(patiently(fri, lambda: fri.api('GET', '/fri/contract')), 5)
                # A page that isn't the controller's has no status to act on, such as setting a usage receipt aside.
                assert caught.value.status == (status if body == 'garbled' else None) and request.calls == 1
                assert await fri.watcher.read() == ('rejected', {})
            elif status == 200:  # Not the controller at all, so startup stops instead of waiting it out.
                with pytest.raises(ControllerUnavailable) as caught:
                    await asyncio.wait_for(patiently(fri, lambda: fri.api('GET', '/fri/contract')), 5)
                assert caught.value.answered and request.calls == 1
                assert await fri.watcher.read() == ('unreachable', {})
            else:
                assert await fri.watcher.read() == ('unreachable', {})
        finally:
            fri.session = None
            await fri.close()
    asyncio.run(scenario())
