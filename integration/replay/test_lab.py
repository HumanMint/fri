"""The Lab harness against fakes: the server-list check, REST-only puppets, Lab-only events and writes, no secrets."""

import asyncio
import json
import logging
import re

import pytest

from replay.lab import (
    GUILD_FILE,
    TOKEN_FILES,
    Lab,
    LabRefused,
)

URL = 'http://127.0.0.1:8765'
LAB, OTHER, THIRD = '1000000000000000001', '2000000000000000002', '3000000000000000003'
# Built at run time so no token-shaped literal sits in this file.
TOKENS = {role: (c*24)+'.'+(c*6)+'.'+(c*27) for role, c in (('dev', 'D'), ('puppet1', 'P'), ('puppet2', 'Q'))}
TOKEN_SHAPE = r'[A-Za-z0-9_-]{23,28}\.[A-Za-z0-9_-]{6}\.[A-Za-z0-9_-]{25,}'
SERVER = {'dev': [LAB], 'puppet1': [LAB, OTHER], 'puppet2': [LAB]}


class FakeDiscord:
    """The REST door: a server list per token, and channels that say which server they are in."""

    def __init__(self, servers=None, fail=(), fail_methods=()):
        self.servers = {TOKENS[role]: ids for role, ids in {**SERVER, **(servers or {})}.items()}
        self.fail, self.calls, self.fail_methods = {TOKENS[role] for role in fail}, [], fail_methods
        self.channels = {'555': LAB, '666': OTHER}

    async def __call__(self, token, method, path, body):
        self.calls.append((method, path))
        if token in self.fail:
            raise ConnectionError(f'transport broke for {token}')  # A real error may quote the request.
        if method in self.fail_methods:
            raise ConnectionError(f'transport broke for {token} at {path} in {LAB}')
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


async def caught(coro):
    with pytest.raises(LabRefused) as error:
        await coro
    return error.value


class Gated(FakeDiscord):
    """A REST door whose server-list answers can be held: each call to the list waits for its own gate."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.gates = []

    async def __call__(self, token, method, path, body):
        if path == '/users/@me/guilds' and self.gates:
            answer = await super().__call__(token, method, path, body)
            await self.gates.pop(0).wait()
            return answer
        return await super().__call__(token, method, path, body)


def test_r2_an_older_check_answering_after_a_newer_refusal_never_restores_authorization(tmp_path):
    async def body():
        fake = Gated()
        bot = lab(tmp_path, fake).bots['puppet1']
        fake.servers[TOKENS['puppet1']] = [LAB, OTHER]
        first = asyncio.Event()
        fake.gates.append(first)
        older = asyncio.ensure_future(bot.check())  # valid answer, held
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        assert fake.calls == [('GET', '/users/@me/guilds')]
        fake.servers[TOKENS['puppet1']] = [LAB, OTHER, THIRD]
        await caught(bot.check())  # the newer check refuses
        first.set()
        await asyncio.gather(older, return_exceptions=True)  # the older one answers last; whatever it raises
        await caught(bot.send('555', 'hi'))
        assert fake.calls == [('GET', '/users/@me/guilds')]*2
    asyncio.run(body())


def test_r2_a_refusal_raised_by_the_transport_is_replaced_by_the_fixed_text(tmp_path):
    leak = f'transport said {TOKENS["puppet1"]} {LAB} {tmp_path}'

    class Leaky(FakeDiscord):
        async def __call__(self, token, method, path, body):
            if method == 'POST' or self.leak_list:
                raise LabRefused(leak)
            return await super().__call__(token, method, path, body)
    fake = Leaky()
    fake.leak_list = False
    harness = Lab(environment(tmp_path), fake)
    asyncio.run(harness.start('puppet1'))
    error = refusal(harness.bots['puppet1'].send('555', 'hi'))
    assert str(error) == 'puppet1: send failed' and error.__cause__ is None and error.__context__ is None
    fake.leak_list = True
    error = refusal(harness.bots['puppet1'].check())
    assert str(error) == 'puppet1: could not read the server list' and error.__context__ is None
    assert harness.transcript == []


# ---- round 3


class HeldWrite(FakeDiscord):
    """A POST that stops inside the transport until released."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.entered, self.release, self.posts = asyncio.Event(), asyncio.Event(), 0

    async def __call__(self, token, method, path, body):
        if method == 'POST':
            self.posts += 1
            self.entered.set()
            await self.release.wait()
        return await super().__call__(token, method, path, body)


def test_r3_a_write_in_flight_finishes_before_a_newer_check_begins_and_no_write_starts_after_a_refusal(tmp_path):
    async def body():
        fake = HeldWrite()
        harness = Lab(environment(tmp_path), fake)
        await harness.start('puppet1')
        bot = harness.bots['puppet1']
        write = asyncio.ensure_future(bot.send('555', 'hi'))
        await fake.entered.wait()
        fake.servers[TOKENS['puppet1']] = [LAB, OTHER, THIRD]
        newer = asyncio.ensure_future(bot.check())
        for _ in range(5):
            await asyncio.sleep(0)
        assert fake.calls.count(('GET', '/users/@me/guilds')) == 1, 'the newer check began while a write was in flight'
        await caught(bot.send('555', 'late'))  # its check is pending: this write never starts
        fake.release.set()
        await write
        assert (await caught(newer)).args and fake.calls.count(('GET', '/users/@me/guilds')) == 2
        await caught(bot.send('555', 'after'))
        assert fake.posts == 1
    asyncio.run(body())
