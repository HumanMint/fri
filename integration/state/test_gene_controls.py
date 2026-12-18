import asyncio
import copy
import datetime as dt
import itertools
import json
import time

import discord
import httpx
import pytest
from fastapi.testclient import TestClient

from fri.state.api import create_app
from fri.state.config import Settings
from fri.state.control_store import Controls
from fri.state.gene_controls import COMMANDS, arguments
from fri.state.store import Store
from state.test_api import headers

# Distinct synthetic events made in the same millisecond get distinct IDs, as Discord's own sequence bits do: two
# sources sharing an ID are one message to Gene (its owner check refuses another member's press with it, #232).
SEQUENCE = itertools.count(1)


def control_body(**changes):
    event_id = str(discord.utils.time_snowflake(dt.datetime.now(dt.timezone.utc))+next(SEQUENCE) % (1 << 22))
    body = {'guild_id': '123', 'user_id': '20', 'channel_id': '1', 'conversation_id': 'public:1',
            'source': {'kind': 'discord_message', 'id': event_id, 'user_id': '20', 'display_name': 'Nova',
                       'channel_id': '1', 'guild_id': '123'},
            'request_text': 'fri play Sad Machine', 'target_channel_id': '1',
            'action': 'play', 'argument': 'Porter Robinson Sad Machine', 'revision': 0}
    return {**body, **changes}


@pytest.fixture
def controls_api(tmp_path):
    settings = Settings(tmp_path/'api.sqlite3', '123', '10',
        'runtime-'+'x'*32, 'worker-'+'x'*32, 'deploy-'+'x'*32, fri_token='fri-'+'x'*32,
        workshop_channel_id='456', command_channel_id='2', agent_channels='1,2', test_guild_id='777', test_channel_id='7')
    client = TestClient(create_app(settings))
    client.post('/runtime/controls/poll', headers=headers('runtime'), json={'actions': list(COMMANDS)})
    return client, Controls(client.app.state.store)


@pytest.mark.parametrize('action,value', [('eval', 'anything'), ('audioset', ''), ('gene model', ''),
    ('play', 'file:///etc/passwd'), ('play', 'http://youtube.com/watch?v=x'),
    ('play', 'https://youtube.com@evil.example/'), ('play', '../secrets'), ('play', 'ytsearch:foo'),
    ('play', 'music\n!eval dangerous'), ('play', 'https://localhost/song'), ('play', '<@123>'),
    ('volume', '101'), ('volume', '-1'), ('volume', '0;eval'), ('stop', 'extra')])
def test_argument_boundary_rejects_admin_local_sources_and_injected_commands(action, value):
    with pytest.raises(ValueError):
        arguments(action, value)


ACCEPTED = ['Re:Zero opening', 'Mission: Impossible theme', 'Re: Stacks', 'Song 2: Electric Boogaloo',
            'AC/DC Back in Black', 'Fate/stay night OST', 'youtube.com/watch', 'Mr. Brightside', 'daft punk',
            'list of demands', 'https://www.youtube.com/watch?v=dQw4w9WgXcQ', 'wait ...what',
            'hold on loosely .38 special', 'Artist / Title']
REFUSED = ['/etc/passwd', '  /etc/passwd', '../secret', '..', '~/music/song.mp3', 'AC/../../etc/passwd',
           'music/./song.mp3', 'localtracks///etc/passwd', 'list /etc/passwd', 'sc ..', 'sc Back in Black',
           'spotify:track:4uLU6hMCjMI75M1A2tKUQC', 'ytsearch:..', 'ytsearch:/etc/passwd',
           'https:/ytsearch:/example.com/a.mp3', 'ytsearch:spotify:track:x', 'scsearch:Back in Black',
           'ytmsearch:Back in Black', 'local:song.mp3', 'file:song.mp3', 'folder:music', 'file:///etc/passwd',
           'http://youtube.com/watch?v=x', '.hidden', 'C:\\music', 'list ../secret', 'list ~/x', 'a//b', 'a/../b',
           'a/./b', 'https:/\t/soundcloud.com/artist/song', 'https:/\t/open.spotify.com/track/abc',
           'https:/\t/example.invalid/song', 'a/\t../b']


@pytest.mark.parametrize('value', ACCEPTED)
def test_song_titles_with_slash_or_colon_are_accepted(value):
    assert arguments('play', value) == value


@pytest.mark.parametrize('value', REFUSED)
def test_local_paths_and_source_prefixes_are_refused(value):
    with pytest.raises(ValueError):
        arguments('play', value)


@pytest.mark.parametrize('value', ACCEPTED)
def test_song_titles_with_slash_or_colon_are_queued_through_the_controller(controls_api, value):
    client, controls = controls_api
    assert client.post('/controls', headers=headers('fri'), json=control_body(argument=value)).status_code == 200
    claim = controls.poll(['play'])
    assert claim['action'] == 'play' and claim['argument'] == value


@pytest.mark.parametrize('value', REFUSED)
def test_local_paths_and_source_prefixes_are_refused_by_the_controller(controls_api, value):
    client, controls = controls_api
    assert client.post('/controls', headers=headers('fri'), json=control_body(argument=value)).status_code >= 400
    with controls.store.connection() as db:
        assert db.execute('SELECT COUNT(*) FROM gene_controls').fetchone()[0] == 0
    assert controls.poll(['play']) is None


def test_service_roles_cannot_cross_bridge_authority(controls_api):
    client, _ = controls_api
    for role in ('runtime', 'worker', 'deploy'):
        assert client.post('/controls', headers=headers(role), json=control_body()).status_code == 401
        assert client.get('/controls/catalog', headers=headers(role)).status_code == 401
    for role in ('fri', 'worker', 'deploy'):
        assert client.post('/runtime/controls/poll', headers=headers(role), json={'actions': ['play']}).status_code == 401
    result = client.post('/controls', headers=headers('fri'), json=control_body()).json()
    assert client.post('/runtime/controls/'+result['id']+'/start', headers=headers('fri'),
                       json={'lease': 'a'*32}).status_code == 401
    assert client.app.state.store.status()['paused']  # Everyday controls don't grant deployment authority.


def test_private_control_checks_source_and_lab_cannot_redirect_to_ff(controls_api):
    client, _ = controls_api
    body = control_body()
    for changes in ({'guild_id': '777', 'channel_id': '7'}, {'target_channel_id': '2'},
                    {'target_channel_id': '999'}, {'user_id': '30'}, {'conversation_id': 'public:2'},
                    {'source': {**body['source'], 'guild_id': None}}, {'action': 'eval'},
                    {'source': {**body['source'], 'id': '100000000000000001'}}):
        assert client.post('/controls', headers=headers('fri'), json={**body, **changes}).status_code >= 400
    private = {**body, 'channel_id': '456', 'target_channel_id': '2', 'conversation_id': 'private:999',
               'source': {**body['source'], 'guild_id': None, 'channel_id': '999'}}
    assert client.post('/controls', headers=headers('fri'), json=private).status_code == 200


def test_one_event_one_execution_even_after_restart_and_duplicate_delivery(controls_api):
    client, controls = controls_api
    body = control_body()
    identifier = controls.enqueue(body)['id']
    assert controls.enqueue(body)['id'] == identifier
    claim = controls.poll(['play'])
    assert claim['id'] == identifier and controls.poll(['play']) is None
    with pytest.raises(ValueError):
        controls.start(identifier, 'bad-lease')
    controls.start(identifier, claim['lease'])
    with pytest.raises(ValueError):
        controls.start(identifier, claim['lease'])
    restarted = Controls(Store(client.app.state.store.path))
    assert restarted.poll(['play']) is None
    assert not restarted.result(identifier, '20', '123', 'public:1')['done']
    restarted.finish(identifier, 'wrong-lease', {'output': 'wrong'})
    assert not restarted.result(identifier, '20', '123', 'public:1')['done']
    restarted.finish(identifier, claim['lease'], {'output': 'Track enqueued'})
    assert restarted.result(identifier, '20', '123', 'public:1') == {'done': True, 'output': 'Track enqueued'}
    assert restarted.enqueue(body)['id'] == identifier and restarted.poll(['play']) is None
    with pytest.raises(KeyError):
        restarted.result(identifier, '30', '123', 'public:1')
    with pytest.raises(ValueError):
        restarted.result(identifier, '20', '123', 'private:999')


def test_expiration_never_replays_uncertain_work_and_limits_catalog_age(controls_api):
    _, controls = controls_api
    body = control_body()
    identifier = controls.enqueue(body)['id']
    with controls.store.connection() as db:
        db.execute('UPDATE gene_controls SET created=?', (time.time()-35,))
        db.execute('UPDATE gene_control_catalog SET at=?', (time.time()-25,))
    assert controls.catalog() == []
    assert controls.poll(['play']) is None
    assert 'nothing was run' in controls.result(identifier, '20', '123', 'public:1')['blocked']
    second = copy.deepcopy(body)
    second['source']['id'] = str(int(body['source']['id'])+1)
    second_id = controls.enqueue(second)['id']
    claim = controls.poll(['play'])
    with controls.store.connection() as db:
        db.execute('UPDATE gene_controls SET created=? WHERE id=?', (time.time()-120, second_id))
    with pytest.raises(ValueError):
        controls.start(second_id, claim['lease'])
    assert 'uncertain' in controls.result(second_id, '20', '123', 'public:1')
    assert controls.poll(['play']) is None


@pytest.mark.parametrize('privacy', ['clear', 'disable', 'erase'])
def test_erasure_cancels_and_redacts_pending_commands(controls_api, privacy):
    _, controls = controls_api
    body = control_body()
    identifier = controls.enqueue(body)['id']
    claim = controls.poll(['play'])
    if privacy == 'clear':
        controls.store.clear_chats('20')
    elif privacy == 'erase':
        controls.store.erase_user('20')
    else:
        controls.store.personal_control('20', 'disable')
    with pytest.raises(ValueError):
        controls.start(identifier, claim['lease'])
    controls.finish(identifier, claim['lease'], {'output': 'must not revive'})
    with controls.store.connection() as db:
        row = db.execute('SELECT * FROM gene_controls').fetchone()
        assert row['state'] == 'cancelled' and row['payload'] == '{}' and row['result'] == '{}'
        assert row['user_id'] == 'deleted'
    assert controls.poll(['play']) is None


def test_recent_receipts_are_scoped_expiring_erased_and_read_only(controls_api):
    client, controls = controls_api
    body = control_body()
    identifier = controls.enqueue(body)['id']
    claim = controls.poll(['play'])
    controls.finish(identifier, claim['lease'], {'output': 'Track Enqueued: Sad Machine'})
    scope = {k: body[k] for k in ('guild_id','user_id','channel_id','conversation_id')}
    def read(**changes):
        return client.post('/controls/recent', headers=headers('fri'), json={**scope, **changes}).json()['receipts']
    rows = read()
    assert len(rows) == 1 and rows[0]['result']['output'].startswith('Track Enqueued')
    assert read(user_id='30') == [] and read(conversation_id='private:1') == []
    assert controls.poll(['play']) is None
    with controls.store.connection() as db:
        db.execute('UPDATE gene_controls SET created=?', (time.time()-86401,))
    assert read() == []
    controls.store.clear_chats('20')
    assert read() == []
    for role in ('runtime', 'worker', 'deploy'):
        assert client.post('/controls/recent', headers=headers(role), json=scope).status_code == 401


def test_dm_target_cannot_fall_back_to_workshop_or_an_arbitrary_channel(controls_api):
    client, _ = controls_api
    body = control_body(channel_id='456', conversation_id='private:999')
    body['source'].update(guild_id=None, channel_id='999')
    for channel in ('456', '1', '', '999'):
        assert client.post('/controls', headers=headers('fri'), json={**body, 'target_channel_id': channel}).status_code == 403


def test_a_parked_poll_wakes_on_enqueue_and_a_finish_wakes_its_waiter_and_nothing_leaks(tmp_path):
    settings = Settings(tmp_path/'api.sqlite3', '123', '10',
        'runtime-'+'x'*32, 'worker-'+'x'*32, 'deploy-'+'x'*32, fri_token='fri-'+'x'*32,
        workshop_channel_id='456', command_channel_id='2', agent_channels='1,2', test_guild_id='777', test_channel_id='7')

    async def scenario():
        app = create_app(settings, poll_wait=5.0)
        signals, poll = app.state.control_signals, {'actions': list(COMMANDS)}
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://controller') as client:
            parked = asyncio.create_task(client.post('/runtime/controls/poll', headers=headers('runtime'), json=poll))
            await asyncio.sleep(0.3)  # Parked: nothing queued, yet the answer isn't due for five seconds.
            assert not parked.done() and list(signals.waiters) == ['queued']
            began = time.perf_counter()
            assert (await client.post('/controls', headers=headers('fri'), json=control_body())).status_code == 200
            claim = (await asyncio.wait_for(parked, 2)).json()
            assert claim['action'] == 'play' and time.perf_counter()-began < 1  # Woken by the enqueue, not the timeout.
            assert not signals.waiters  # Nothing left registered.
            with signals.watch(claim['id']) as finished:
                await client.post(f"/runtime/controls/{claim['id']}/start", headers=headers('runtime'), json={'lease': claim['lease']})
                assert not finished.is_set()
                await client.post(f"/runtime/controls/{claim['id']}/finish", headers=headers('runtime'),
                                  json={'lease': claim['lease'], 'output': 'Track Enqueued'})
                await asyncio.wait_for(finished.wait(), 1)
            with signals.watch('never'):  # A waiter that times out leaves nothing either.
                pass
            assert not signals.waiters
            signals.close()
            assert (await client.post('/runtime/controls/poll', headers=headers('runtime'), json=poll)).json() is None  # Closed: no waiting.
    asyncio.run(scenario())


def test_a_poll_whose_client_hung_up_while_parked_claims_nothing(tmp_path):
    settings = Settings(tmp_path/'api.sqlite3', '123', '10',
        'runtime-'+'x'*32, 'worker-'+'x'*32, 'deploy-'+'x'*32, fri_token='fri-'+'x'*32,
        workshop_channel_id='456', command_channel_id='2', agent_channels='1,2', test_guild_id='777', test_channel_id='7')

    async def scenario():
        app = create_app(settings, poll_wait=5.0)
        poll, gone, sent, asked = {'actions': list(COMMANDS)}, asyncio.Event(), [], []

        async def receive():
            if not asked:
                asked.append(1)
                return {'type': 'http.request', 'body': json.dumps(poll).encode(), 'more_body': False}
            await gone.wait()
            return {'type': 'http.disconnect'}

        async def send(message):
            sent.append(message)
        scope = {'type': 'http', 'asgi': {'version': '3.0'}, 'http_version': '1.1', 'method': 'POST', 'scheme': 'http', 'path': '/runtime/controls/poll',
                 'raw_path': b'/runtime/controls/poll', 'query_string': b'', 'root_path': '', 'server': ('controller', 80), 'client': ('red', 1),
                 'headers': [(k.lower().encode(), v.encode()) for k, v in {**headers('runtime'), 'content-type': 'application/json'}.items()]}
        parked = asyncio.create_task(app(scope, receive, send))
        await asyncio.sleep(0.3)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://controller') as client:
            gone.set()  # Red hangs up during the park, then a control is queued.
            assert (await client.post('/controls', headers=headers('fri'), json=control_body())).status_code == 200
            await asyncio.wait_for(parked, 2)
            assert b'null' in b''.join(m.get('body', b'') for m in sent)
            claim = (await client.post('/runtime/controls/poll', headers=headers('runtime'), json=poll)).json()
            assert claim and claim['action'] == 'play'  # Still queued for a poller that is there.
    asyncio.run(scenario())


def test_a_poll_whose_client_was_already_gone_claims_nothing(tmp_path):
    settings = Settings(tmp_path/'api.sqlite3', '123', '10',
        'runtime-'+'x'*32, 'worker-'+'x'*32, 'deploy-'+'x'*32, fri_token='fri-'+'x'*32,
        workshop_channel_id='456', command_channel_id='2', agent_channels='1,2', test_guild_id='777', test_channel_id='7')

    async def scenario():
        app = create_app(settings)
        poll, sent, asked = {'actions': list(COMMANDS)}, [], []

        async def receive():  # The body, then straight away a hang-up.
            if not asked:
                asked.append(1)
                return {'type': 'http.request', 'body': json.dumps(poll).encode(), 'more_body': False}
            return {'type': 'http.disconnect'}

        async def send(message):
            sent.append(message)
        scope = {'type': 'http', 'asgi': {'version': '3.0'}, 'http_version': '1.1', 'method': 'POST', 'scheme': 'http', 'path': '/runtime/controls/poll',
                 'raw_path': b'/runtime/controls/poll', 'query_string': b'', 'root_path': '', 'server': ('controller', 80), 'client': ('red', 1),
                 'headers': [(k.lower().encode(), v.encode()) for k, v in {**headers('runtime'), 'content-type': 'application/json'}.items()]}
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://controller') as client:
            assert (await client.post('/runtime/controls/poll', headers=headers('runtime'), json=poll)).json() is None  # Offers the catalog.
            assert (await client.post('/controls', headers=headers('fri'), json=control_body())).status_code == 200  # Already queued.
            await app(scope, receive, send)
            assert b'null' in b''.join(m.get('body', b'') for m in sent)
            claim = (await client.post('/runtime/controls/poll', headers=headers('runtime'), json=poll)).json()
            assert claim and claim['action'] == 'play'  # Still queued for a poller that is there.
    asyncio.run(scenario())
