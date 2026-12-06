"""The Lab harness against fakes: the server-list check, REST-only puppets, Lab-only events and writes, no secrets."""

import asyncio
import inspect
import json
import logging
import re
import socket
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


def test_a_refused_token_gets_no_gateway_session(tmp_path):
    opened = []

    async def gateway(token):
        opened.append(token)
        yield {'t': 'READY', 'd': {}}
    fake = FakeDiscord({'dev': [LAB, OTHER]})
    harness = lab(tmp_path, fake)
    refusal(connect_dev(harness.bots['dev'], gateway, None))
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
    asyncio.run(connect_dev(harness.bots['dev'], gateway, handler))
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
    error = refusal(connect_dev(lab(tmp_path).bots['dev'], gateway, None))
    assert 'Message Content' in str(error) and 'Server Members' in str(error) and opened == [1]
    other = refusal(connect_dev(lab(tmp_path).bots['dev'], lambda token: _closed(4000), None))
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
    asyncio.run(harness.start('puppet1'))
    error = refusal(getattr(bot, kind)('666', *args))
    assert fake.calls == [('GET', '/users/@me/guilds'), ('GET', '/channels/666')] and harness.transcript == []
    assert OTHER not in repr(error)
    asyncio.run(getattr(bot, kind)('555', *args))
    assert [m for m, _ in fake.calls][2:] == ['GET', {'send': 'POST', 'react': 'PUT', 'edit': 'PATCH',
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


def ready_after_free():
    """A probe whose first answer (the check before the launch) is 'nothing there', then 'ready'."""
    answers = iter([False])
    return lambda url: next(answers, True)


class FakeProcess:
    """Only poll(), terminate() and wait() exist: anything else (kill, send_signal, pid) fails the test."""

    def __init__(self, hang=False, exited=False):
        self.calls, self.hang, self.exited = [], hang, exited

    def poll(self):
        return 1 if self.exited else None

    def terminate(self):
        self.calls.append('terminate')

    def wait(self, timeout=None):
        self.calls.append('wait')
        if self.hang:
            raise subprocess.TimeoutExpired('controller', timeout)


def test_the_controller_is_stopped_only_through_its_own_handle():
    process = FakeProcess()
    with Controller(['serve'], URL, popen=lambda argv, **kw: process, probe=ready_after_free()):
        assert process.calls == []
    assert process.calls == ['terminate', 'wait']
    hung = FakeProcess(hang=True)
    with pytest.raises(LabRefused, match='by hand'):
        with Controller(['serve'], URL, popen=lambda argv, **kw: hung, probe=ready_after_free()):
            pass
    assert hung.calls == ['terminate', 'wait']  # no escalation to anything stronger
    with pytest.raises(LabRefused, match='local controller'):
        Controller(['serve'], 'http://controller.example:8765')


def test_r1_a_write_needs_a_passed_check_and_a_refusal_clears_it(tmp_path):
    fake = FakeDiscord({'puppet1': [LAB, OTHER, THIRD]})
    harness = lab(tmp_path, fake)
    bot = harness.bots['puppet1']
    for kind, args in (('send', ('hi',)), ('react', ('9', '🔥')), ('pin', ('9',))):
        refusal(getattr(bot, kind)('555', *args))  # no check yet: not even the channel lookup goes out
    assert fake.calls == [] and harness.transcript == []
    refusal(harness.start('puppet1'))  # the check refuses (three servers)...
    refusal(bot.send('555', 'hi'))  # ...so a send after it is refused too
    assert fake.calls == [('GET', '/users/@me/guilds')] and harness.transcript == []
    fake.servers[TOKENS['puppet1']] = [LAB, OTHER]
    asyncio.run(harness.start('puppet1'))
    asyncio.run(bot.send('555', 'hi'))
    fake.servers[TOKENS['puppet1']] = [LAB, OTHER, THIRD]
    refusal(harness.start('puppet1'))  # a later refusal invalidates the earlier pass
    count = len(fake.calls)
    refusal(bot.send('555', 'again'))
    assert len(fake.calls) == count and len(harness.transcript) == 1


def test_r1_the_gateway_is_for_the_dev_bot_and_takes_its_guild_from_the_checked_bot(tmp_path):
    opened = []

    async def gateway(token):
        opened.append(token)
        yield {'t': 'READY', 'd': {}}
    assert list(inspect.signature(connect_dev).parameters) == ['bot', 'open_gateway', 'handler']
    fake = FakeDiscord()
    harness = lab(tmp_path, fake)
    for role in ('puppet1', 'puppet2'):
        refusal(connect_dev(harness.bots[role], gateway, None))
    assert opened == [] and fake.calls == []


def test_r1_no_token_server_id_or_path_in_any_error_log_or_transcript(tmp_path, caplog):
    caplog.set_level(logging.DEBUG)
    env = environment(tmp_path)
    errors, fake = [], FakeDiscord(fail_methods=('POST', 'PUT'))
    harness = Lab(env, fake)

    async def go():
        await harness.start('dev', 'puppet1')
        bot = harness.bots['puppet1']
        for call in (bot.send('555', 'invented line'), bot.react('555', '1', '🔥'),
                     bot.send('555', f'look https://discord.com/channels/{LAB}/555/1'),
                     bot.edit('555', '1', 'token '+TOKENS['puppet1'])):
            errors.append(await caught(call))

        async def broken(token):
            raise RuntimeError(f'socket {token} guild {LAB} {tmp_path}')
            yield

        async def handler(event):
            raise RuntimeError(f'handler {LAB} {TOKENS["dev"]}')

        async def one(token):
            yield {'t': 'MESSAGE_CREATE', 'd': {'guild_id': LAB}}
        errors.append(await caught(connect_dev(harness.bots['dev'], broken, handler)))
        errors.append(await caught(connect_dev(harness.bots['dev'], one, handler)))
    asyncio.run(go())
    (tmp_path/'dir').mkdir()
    for variable, path in ((TOKEN_FILES['dev'], tmp_path/'missing'), (GUILD_FILE, tmp_path/'missing'),
                           (TOKEN_FILES['dev'], tmp_path/'dir')):
        with pytest.raises(LabRefused) as unreadable:
            Lab({**env, variable: str(path)}, fake)
        assert variable in str(unreadable.value)
        errors.append(unreadable.value)
    assert len(errors) == 9
    assert [str(e) for e in errors[:4]] == ['puppet1: send failed', 'puppet1: react failed',
                                            'puppet1: send refused, its text holds a secret',
                                            'puppet1: edit refused, its text holds a secret']
    assert all(e.__cause__ is None and e.__context__ is None for e in errors)
    assert len(harness.transcript) == 0
    blob = '\n'.join([caplog.text, json.dumps(harness.transcript), *map(str, errors), *map(repr, errors)])
    assert not re.search(TOKEN_SHAPE, blob)
    assert not any(value in blob for value in [*TOKENS.values(), LAB, OTHER, str(tmp_path), *env.values()])
    assert [c for c in fake.calls if c[1].startswith('/channels/') and c[0] != 'GET'] == [
        ('POST', '/channels/555/messages'), ('PUT', '/channels/555/messages/1/reactions/%F0%9F%94%A5/@me')]


async def caught(coro):
    with pytest.raises(LabRefused) as error:
        await coro
    return error.value


def probe_after(process, results):
    answers = iter(results)

    def probe(url):
        assert url == URL
        answer = next(answers)
        if answer == 'exits':
            process.exited, answer = True, True  # something else answered while the child died
        return answer
    return probe


def test_r1_a_controller_that_already_exited_is_refused_before_any_probe():
    process, asked = FakeProcess(exited=True), []
    with pytest.raises(LabRefused, match='exited'):
        with Controller(['serve'], URL, popen=lambda argv, **kw: process, probe=lambda url: asked.append(url)):
            raise AssertionError('entered')
    assert asked == [URL] and process.calls == ['terminate', 'wait']  # stopped only through its own handle


def test_r1_the_endpoint_is_handed_over_only_after_a_probe_succeeds_with_the_child_alive():
    process = FakeProcess()
    with Controller(['serve'], URL, popen=lambda argv, **kw: process, probe=probe_after(process, [False, False, False, True]),
                    pause=0) as controller:
        assert controller.url == URL and process.calls == []
    assert process.calls == ['terminate', 'wait']
    dying = FakeProcess()
    with pytest.raises(LabRefused, match='exited'):
        with Controller(['serve'], URL, popen=lambda argv, **kw: dying, probe=probe_after(dying, [False, 'exits']), pause=0):
            raise AssertionError('entered')
    assert dying.calls == ['terminate', 'wait']
    silent = FakeProcess()
    with pytest.raises(LabRefused, match='not ready'):
        with Controller(['serve'], URL, popen=lambda argv, **kw: silent, probe=lambda url: False, tries=3, pause=0):
            raise AssertionError('entered')
    assert silent.calls == ['terminate', 'wait']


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


def test_r2_text_holding_any_configured_token_or_path_is_refused_before_a_call_or_a_record(tmp_path):
    fake = FakeDiscord()
    env = environment(tmp_path)
    harness = Lab(env, fake)
    asyncio.run(harness.start('puppet1'))
    sent = len(fake.calls)
    others = [TOKENS['dev'], TOKENS['puppet2'], env[TOKEN_FILES['dev']], env[TOKEN_FILES['puppet1']], env[GUILD_FILE]]
    bot = harness.bots['puppet1']
    for secret in others:
        for call in (lambda: bot.send('555', f'look {secret} here'), lambda: bot.edit('555', '1', secret),
                     lambda: bot.react('555', '1', secret)):
            assert 'holds a secret' in str(refusal(call()))
    assert len(fake.calls) == sent and harness.transcript == []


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


@pytest.mark.parametrize('failure', [FileNotFoundError(2, 'No such file or directory', '/opt/synthetic/bin/serve'),
                                     PermissionError(13, 'Permission denied', '/opt/synthetic/bin/serve'),
                                     OSError('cannot start /opt/synthetic/bin/serve'), ValueError('bad /opt/synthetic')])
def test_r2_a_controller_that_cannot_start_is_a_fixed_text_refusal_with_no_path(failure):
    def popen(argv, **kw):
        raise failure
    with pytest.raises(LabRefused) as caught_error:
        with Controller(['/opt/synthetic/bin/serve'], URL, popen=popen, probe=lambda url: False):
            raise AssertionError('entered')
    error = caught_error.value
    assert str(error) == 'the Lab controller could not be started'
    assert error.__cause__ is None and error.__context__ is None and '/opt/synthetic' not in repr(error)


def test_r2_a_listener_that_was_there_first_does_not_make_a_new_child_ready(monkeypatch):
    from contextlib import nullcontext

    launched, connections = [], []
    monkeypatch.setattr(socket, 'create_connection',
                        lambda address, timeout: connections.append((address, timeout)) or nullcontext())
    with pytest.raises(LabRefused, match='already answers'):
        with Controller(['serve'], URL, popen=lambda argv, **kw: launched.append(argv) or FakeProcess(), pause=0):
            raise AssertionError('entered')
    assert connections == [(('127.0.0.1', 8765), 1)]
    assert launched == []  # nothing was started beside it


# ---- round 3

def chain(error):
    """Every exception reachable through __cause__ and __context__."""
    seen, todo = [], [error]
    while todo:
        item = todo.pop()
        if item is not None and item not in seen:
            seen.append(item)
            todo += [item.__cause__, item.__context__]
    return seen


def no_path_in(error, marker='/opt/synthetic'):
    return all(marker not in f'{item!s} {item!r} {item.args}' for item in chain(error))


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


class ProbeBroke:
    def __init__(self, on_call):
        self.on_call, self.calls = on_call, 0

    def __call__(self, url):
        self.calls += 1
        if self.calls == self.on_call:
            raise PermissionError(13, 'Permission denied', '/opt/synthetic/bin/probe')
        return False


@pytest.mark.parametrize('on_call', [1, 2])
@pytest.mark.parametrize('default_probe', [False, True])
def test_r3_a_controller_probe_error_before_or_after_the_launch_is_a_fixed_text_refusal_with_no_path(
        on_call, default_probe, monkeypatch):
    process = FakeProcess()
    probe = ProbeBroke(on_call)
    if default_probe:
        def connect(address, timeout):
            probe(address)
            raise ConnectionRefusedError
        monkeypatch.setattr(socket, 'create_connection', connect)
    with pytest.raises(LabRefused) as caught_error:
        with Controller(['serve'], URL, popen=lambda argv, **kw: process, probe=None if default_probe else probe,
                        tries=2, pause=0):
            raise AssertionError('entered')
    error = caught_error.value
    assert str(error) == 'the Lab controller readiness probe failed'
    assert no_path_in(error) and error.__cause__ is None and error.__context__ is None
    assert process.calls == ([] if on_call == 1 else ['terminate', 'wait'])  # nothing launched before; stopped after


class SlowStop(FakeProcess):
    def wait(self, timeout=None):
        self.calls.append('wait')
        raise subprocess.TimeoutExpired('/opt/synthetic/bin/serve --token-file /opt/synthetic/token', timeout)


@pytest.mark.parametrize('when', ['shutdown', 'failed startup', 'failed body'])
def test_r3_a_controller_timeout_keeps_no_path_in_the_exception_chain(when):
    process = SlowStop()
    probe = (lambda url: False) if when == 'failed startup' else ready_after_free()
    with pytest.raises(LabRefused, match='by hand') as caught_error:
        with Controller(['serve'], URL, popen=lambda argv, **kw: process, probe=probe, tries=2, pause=0):
            assert when != 'failed startup'
            if when == 'failed body':
                raise RuntimeError('/opt/synthetic/body')
    assert caught_error.value.__context__ is None and caught_error.value.__cause__ is None
    assert no_path_in(caught_error.value)
