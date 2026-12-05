"""The Lab harness against fakes: the server-list check, REST-only puppets, Lab-only events and writes, no secrets."""

import asyncio
import json
import logging
import re
import subprocess

import pytest

from replay.lab import (
    GUILD_FILE,
    TOKEN_FILES,
    Controller,
    GatewayClosed,
    Lab,
    LabRefused,
    LabScenario,
    connect_dev,
)

LAB, OTHER, THIRD = '1000000000000000001', '2000000000000000002', '3000000000000000003'
# Built at run time so no token-shaped literal sits in this file.
TOKENS = {role: (c*24)+'.'+(c*6)+'.'+(c*27) for role, c in (('dev', 'D'), ('puppet1', 'P'), ('puppet2', 'Q'))}
TOKEN_SHAPE = r'[A-Za-z0-9_-]{23,28}\.[A-Za-z0-9_-]{6}\.[A-Za-z0-9_-]{25,}'
SERVER = {'dev': [LAB], 'puppet1': [LAB, OTHER], 'puppet2': [LAB]}


class FakeDiscord:
    """The REST door: a server list per token, and channels that say which server they are in."""

    def __init__(self, servers=None, fail=()):
        self.servers = {TOKENS[role]: ids for role, ids in {**SERVER, **(servers or {})}.items()}
        self.fail, self.calls = {TOKENS[role] for role in fail}, []
        self.channels = {'555': LAB, '666': OTHER}

    async def __call__(self, token, method, path, body):
        self.calls.append((method, path))
        if token in self.fail:
            raise ConnectionError(f'transport broke for {token}')  # A real error may quote the request.
        if path == '/users/@me/guilds':
            return [{'id': i} for i in self.servers[token]]
        if path.startswith('/channels/') and method == 'GET':
            return {'guild_id': self.channels[path.split('/')[2]]}
        return {}


def environment(tmp_path, roles=('dev', 'puppet1', 'puppet2')):
    env = {GUILD_FILE: str(tmp_path/'guild')}
    (tmp_path/'guild').write_text(LAB+'\n')
    for role in roles:
        (tmp_path/role).write_text(TOKENS[role]+'\n')
        env[TOKEN_FILES[role]] = str(tmp_path/role)
    return env


def lab(tmp_path, fake=None, roles=('dev', 'puppet1', 'puppet2')):
    return Lab(environment(tmp_path, roles), fake or FakeDiscord())


def refusal(coro):
    with pytest.raises(LabRefused) as caught:
        asyncio.run(coro)
    return caught.value


def test_exactly_the_lab_server_proceeds_and_the_list_is_the_first_call(tmp_path):
    fake = FakeDiscord()
    asyncio.run(lab(tmp_path, fake).start('dev', 'puppet2'))
    assert fake.calls == [('GET', '/users/@me/guilds')]*2


@pytest.mark.parametrize('role', ['dev', 'puppet2'])
@pytest.mark.parametrize('servers,fail', [([LAB, OTHER], ()), ([OTHER], ()), ([], ()), ([LAB], (True,))])
def test_dev_and_puppet2_are_refused_before_any_other_call(role, servers, fail, tmp_path):
    fake = FakeDiscord({role: servers}, fail=(role,) if fail else ())
    error = refusal(lab(tmp_path, fake).start(role))
    assert fake.calls == [('GET', '/users/@me/guilds')]
    assert OTHER not in repr(error) and TOKENS[role] not in repr(error) and error.__context__ is None


@pytest.mark.parametrize('servers,ok', [([LAB, OTHER], True), ([OTHER, LAB], True), ([LAB, OTHER, THIRD], False),
                                        ([OTHER, THIRD], False), ([LAB], False), ([], False), ([OTHER], False)])
def test_puppet1_needs_exactly_two_servers_one_of_them_the_lab(servers, ok, tmp_path, caplog):
    caplog.set_level(logging.DEBUG)
    fake = FakeDiscord({'puppet1': servers})
    harness = lab(tmp_path, fake)
    if ok:
        asyncio.run(harness.start('puppet1'))
        assert 'puppet1' in harness.started
    else:
        error = refusal(harness.start('puppet1'))
        assert fake.calls == [('GET', '/users/@me/guilds')] and 'puppet1' not in harness.started
        assert str(len(servers)) in str(error)  # a count, never an ID
        assert not any(i in repr(error) for i in (OTHER, THIRD, LAB))
    assert not any(i in caplog.text for i in (OTHER, THIRD))


def test_a_refused_token_gets_no_gateway_session(tmp_path):
    opened = []

    async def gateway(token):
        opened.append(token)
        yield {'t': 'READY', 'd': {}}
    fake = FakeDiscord({'dev': [LAB, OTHER]})
    harness = lab(tmp_path, fake)
    refusal(connect_dev(harness.bots['dev'], LAB, gateway, None))
    assert opened == [] and fake.calls == [('GET', '/users/@me/guilds')]


def test_puppets_use_rest_only(tmp_path):
    fake = FakeDiscord()
    harness = lab(tmp_path, fake)

    async def go():
        await harness.start('puppet1', 'puppet2')
        for role in ('puppet1', 'puppet2'):
            bot = harness.bots[role]
            await bot.send('555', 'invented line')
            await bot.react('555', '1', '🔥')
    asyncio.run(go())
    assert all(path.startswith(('/users/@me/guilds', '/channels/')) for _, path in fake.calls)
    assert not any(hasattr(harness.bots[r], name) for r in ('puppet1', 'puppet2') for name in ('connect', 'gateway'))


def test_events_from_another_server_reach_no_handler_and_no_log_line(tmp_path, caplog):
    caplog.set_level(logging.DEBUG)
    seen = []
    events = [
        {'t': 'READY', 'd': {'guilds': [{'id': OTHER}, {'id': LAB}], 'user': {'id': '1'}}},
        {'t': 'GUILD_CREATE', 'd': {'id': OTHER, 'name': 'someone else'}},
        {'t': 'MESSAGE_CREATE', 'd': {'guild_id': OTHER, 'content': 'private words'}},
        {'t': 'MESSAGE_CREATE', 'd': {'content': 'a direct message'}},
        {'t': 'GUILD_CREATE', 'd': {'id': LAB}},
        {'t': 'MESSAGE_CREATE', 'd': {'guild_id': LAB, 'content': 'lab words'}},
        {'t': 'MESSAGE_REACTION_ADD', 'd': {'guild_id': OTHER, 'emoji': 'x'}}]

    async def gateway(token):
        for event in events:
            yield event

    async def handler(event):
        seen.append(event)
    harness = lab(tmp_path)
    asyncio.run(connect_dev(harness.bots['dev'], LAB, gateway, handler))
    assert [e['t'] for e in seen] == ['READY', 'GUILD_CREATE', 'MESSAGE_CREATE']
    assert seen[0]['d']['guilds'] == [{'id': LAB}]
    assert harness.bots['dev'].dropped == 4
    assert not any(word in json.dumps(seen)+caplog.text for word in (OTHER, 'private words', 'someone else', 'direct'))


def test_missing_privileged_intents_stop_the_run_once(tmp_path):
    opened = []

    async def gateway(token):
        opened.append(1)
        raise GatewayClosed(4014)
        yield
    error = refusal(connect_dev(lab(tmp_path).bots['dev'], LAB, gateway, None))
    assert 'Message Content' in str(error) and 'Server Members' in str(error) and opened == [1]
    other = refusal(connect_dev(lab(tmp_path).bots['dev'], LAB, lambda token: _closed(4000), None))
    assert 'not retried' in str(other)


async def _closed(code):
    raise GatewayClosed(code)
    yield


@pytest.mark.parametrize('kind,args', [('send', ('hi',)), ('react', ('9', '🔥')), ('edit', ('9', 'x')),
                                       ('pin', ('9',)), ('delete', ('9',))])
def test_every_write_is_refused_outside_the_lab_server(kind, args, tmp_path):
    fake = FakeDiscord()
    harness = lab(tmp_path, fake)
    bot = harness.bots['puppet1']
    error = refusal(getattr(bot, kind)('666', *args))
    assert fake.calls == [('GET', '/channels/666')] and harness.transcript == []
    assert OTHER not in repr(error)
    asyncio.run(getattr(bot, kind)('555', *args))
    assert [m for m, _ in fake.calls] == ['GET', 'GET', {'send': 'POST', 'react': 'PUT', 'edit': 'PATCH',
                                                         'pin': 'PUT', 'delete': 'DELETE'}[kind]]
    assert harness.transcript[0]['kind'] == kind and harness.transcript[0]['bot'] == 'puppet1'


def test_a_bot_left_out_by_configuration_is_not_started_and_its_scenarios_are_skipped(tmp_path):
    fake = FakeDiscord()
    harness = lab(tmp_path, fake, roles=('dev', 'puppet1'))
    asyncio.run(harness.start())
    assert sorted(harness.started) == ['dev', 'puppet1'] and len(fake.calls) == 2
    runnable, skipped = harness.plan([LabScenario('chat', ('dev', 'puppet1')), LabScenario('duet', ('puppet1', 'puppet2'))])
    assert [s.name for s in runnable] == ['chat'] and skipped == [('duet', 'needs puppet2, not started')]


def test_configuration_errors_say_what_is_missing_not_what_is_there(tmp_path):
    with pytest.raises(LabRefused, match=GUILD_FILE):
        Lab({}, FakeDiscord())
    (tmp_path/'bad').write_text('not an id')
    with pytest.raises(LabRefused, match='does not hold a server ID'):
        Lab({GUILD_FILE: str(tmp_path/'bad')}, FakeDiscord())


def test_no_token_or_env_value_reaches_a_log_a_transcript_or_an_error(tmp_path, caplog):
    caplog.set_level(logging.DEBUG)
    env = environment(tmp_path)
    fake = FakeDiscord({'puppet2': [LAB, OTHER]}, fail=('dev',))
    harness = Lab(env, fake)
    errors = []

    async def go():
        for role in ('dev', 'puppet2'):
            try:
                await harness.start(role)
            except LabRefused as error:
                errors.append(error)
        await harness.start('puppet1')
        await harness.bots['puppet1'].send('555', 'invented line')
        with pytest.raises(LabRefused) as outside:
            await harness.bots['puppet1'].send('666', 'invented line')
        errors.append(outside.value)
    asyncio.run(go())
    blob = '\n'.join([caplog.text, json.dumps(harness.transcript), *map(repr, errors), repr(harness), *map(repr, harness.bots.values())])
    assert len(errors) == 3 and blob.strip()
    assert not re.search(TOKEN_SHAPE, blob)
    assert not any(value in blob for value in [*TOKENS.values(), LAB, OTHER, *env.values()])


class FakeProcess:
    """Only terminate() and wait() exist: anything else (kill, send_signal, pid) fails the test."""

    def __init__(self, hang=False):
        self.calls, self.hang = [], hang

    def terminate(self):
        self.calls.append('terminate')

    def wait(self, timeout=None):
        self.calls.append('wait')
        if self.hang:
            raise subprocess.TimeoutExpired('controller', timeout)


def test_the_controller_is_stopped_only_through_its_own_handle():
    process = FakeProcess()
    with Controller(['serve'], 'http://127.0.0.1:8765', popen=lambda argv, **kw: process):
        assert process.calls == []
    assert process.calls == ['terminate', 'wait']
    hung = FakeProcess(hang=True)
    with pytest.raises(LabRefused, match='by hand'):
        with Controller(['serve'], 'http://127.0.0.1:8765', popen=lambda argv, **kw: hung):
            pass
    assert hung.calls == ['terminate', 'wait']  # no escalation to anything stronger
    with pytest.raises(LabRefused, match='local controller'):
        Controller(['serve'], 'http://controller.example:8765')
