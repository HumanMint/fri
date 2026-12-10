import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import parse_qs

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa

from fri.subscription import (
    ISSUER,
    PLAN_SCOPE,
    Subscription,
    SubscriptionError,
    SubscriptionUnavailable,
    private_json,
    token_record,
    validate_identity,
)


def test_identity_requires_signed_matching_audience_nonce_and_subject():
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    jwk = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(key.public_key()))
    jwk['kid'] = 'test'
    claims = {'sub': 'owner', 'aud': 'fri-client', 'iss': ISSUER, 'iat': time.time(),
              'exp': time.time() + 60, 'nonce': 'fresh'}
    token = jwt.encode(claims, key, algorithm='RS256', headers={'kid': 'test'})
    assert validate_identity(token, 'fri-client', 'fresh', {'keys': [jwk]})['sub'] == 'owner'
    for client, nonce, previous in [('other', 'fresh', None), ('fri-client', 'replay', None),
                                     ('fri-client', 'fresh', {'subject': 'another'})]:
        with pytest.raises((ValueError, jwt.PyJWTError)):
            validate_identity(token, client, nonce, {'keys': [jwk]}, previous)
    with pytest.raises((ValueError, jwt.PyJWTError)):
        validate_identity(jwt.encode(claims, 'untrusted' * 8, algorithm='HS256'), 'fri-client', 'fresh', {'keys': [jwk]})


def test_refresh_rotates_once_across_concurrent_callers_and_keeps_private_permissions(tmp_path):
    path = tmp_path / 'session.json'
    private_json(path, {'access_token': 'expired', 'refresh_token': 'old-refresh', 'client_id': 'client',
        'ext_agent_host_id': 'vm', 'scopes': [PLAN_SCOPE], 'expires_at': 0})
    requests = []
    def refresh(request):
        requests.append(request)
        assert b'refresh_token=old-refresh' in request.content
        assert 'auth.openai.com' == request.url.host
        return httpx.Response(200, json={'access_token': 'renewed', 'refresh_token': 'rotated',
                                        'token_type': 'Bearer', 'expires_in': 3600})
    session = Subscription(path, httpx.MockTransport(refresh))
    with ThreadPoolExecutor(4) as pool:
        assert list(pool.map(lambda _: session.access_token(), range(4))) == ['renewed'] * 4
    assert len(requests) == 1
    assert json.loads(path.read_text())['refresh_token'] == 'rotated'
    assert path.stat().st_mode & 0o777 == 0o600


def test_failed_refresh_does_not_destroy_existing_credential_or_expose_response(tmp_path):
    path = tmp_path / 'session.json'
    saved = {'access_token': 'old', 'refresh_token': 'private', 'client_id': 'client',
             'ext_agent_host_id': 'vm', 'scopes': [PLAN_SCOPE], 'expires_at': 0}
    private_json(path, saved)
    session = Subscription(path, httpx.MockTransport(lambda _: httpx.Response(400, text='private')))
    with pytest.raises(SubscriptionError, match='could not renew') as exc:
        session.access_token()
    assert 'private' not in str(exc.value)
    assert json.loads(path.read_text()) == saved
    with pytest.raises(SubscriptionError, match='not granted'):
        token_record({'access_token': 'a', 'scope': 'openid', 'token_type': 'Bearer', 'expires_in': 60},
                     {}, client_id='client', host_id='vm')


def expired(path, **changes):
    saved = {'access_token': 'old', 'refresh_token': 'private-refresh', 'client_id': 'client',
             'ext_agent_host_id': 'vm', 'scopes': [PLAN_SCOPE], 'expires_at': 0, **changes}
    private_json(path, saved)
    return saved


def test_refused_refresh_needs_the_owner_and_logs_only_its_cause(tmp_path, caplog):
    path = tmp_path / 'session.json'
    saved = expired(path)
    refused = httpx.Response(400, json={'error': 'invalid_grant', 'error_description': 'private detail'})
    session = Subscription(path, httpx.MockTransport(lambda _: refused))
    with pytest.raises(SubscriptionError, match='Reconnect') as exc:
        session.access_token()
    assert not isinstance(exc.value, SubscriptionUnavailable) and session.rejected
    assert 'renewal rejected: HTTP 400 invalid_grant' in caplog.text
    assert 'private' not in caplog.text and json.loads(path.read_text()) == saved


NESTED = '[' * 1100 + '0' + ']' * 1100  # Valid JSON that Python's parser gives up on with RecursionError.
MALFORMED = [{}, [], {'access_token': 'private-a', 'token_type': 'Bearer', 'expires_in': 0},
             {'access_token': 'private-a', 'token_type': 'Bearer', 'expires_in': None},
             {'access_token': 'private-a', 'token_type': None, 'expires_in': 60},
             {'access_token': 123, 'token_type': 'Bearer', 'expires_in': 60},
             {'access_token': 'private-a', 'token_type': 'Bearer', 'expires_in': 60, 'scope': 7}]


class Corrupt(httpx.SyncByteStream):
    """A gzip-labelled body that isn't gzip. httpx asks for gzip by default, so error replies often are."""

    def __iter__(self):
        yield b'private, not gzip'


def corrupt(status):
    return httpx.Response(status, headers={'Content-Encoding': 'gzip'}, stream=Corrupt())


def test_renewal_without_the_plan_scope_is_a_refusal(tmp_path, caplog):
    path = tmp_path / 'session.json'
    expired(path)
    withdrawn = httpx.Response(200, json={'access_token': 'private-a', 'refresh_token': 'private-r', 'scope': 'openid',
                                          'token_type': 'Bearer', 'expires_in': 60})
    session = Subscription(path, httpx.MockTransport(lambda _: withdrawn))
    with pytest.raises(SubscriptionError, match='Reconnect') as exc:
        session.access_token()
    assert not isinstance(exc.value, SubscriptionUnavailable) and session.rejected
    assert 'renewal rejected: plan scope missing' in caplog.text and 'private' not in caplog.text


def test_a_withdrawn_plan_stays_refused_and_a_reconnect_still_works(tmp_path):
    path = tmp_path / 'session.json'
    saved = expired(path)
    spent = []

    def refresh(request):
        token = parse_qs(request.content.decode())['refresh_token'][0]
        if token in spent:
            return httpx.Response(400, json={'error': 'invalid_grant'})
        spent.append(token)
        return httpx.Response(200, json={'access_token': 'private-a', 'refresh_token': 'rotated', 'scope': 'openid',
                                         'token_type': 'Bearer', 'expires_in': 60})
    session = Subscription(path, httpx.MockTransport(refresh))
    for _ in range(2):
        with pytest.raises(SubscriptionError, match='Reconnect') as exc:
            session.access_token()
        assert not isinstance(exc.value, SubscriptionUnavailable) and session.rejected
    assert session.refusals == 1
    # Neither the plan-less token nor its scopes are kept, so a renewal that leaves out scope can't revive the
    # plan, and scripts/connect_chatgpt.py builds the new record on the one it had.
    assert json.loads(path.read_text()) == saved
    tokens = {'access_token': 'new', 'refresh_token': 'new-refresh', 'token_type': 'Bearer', 'expires_in': 3600}
    private_json(path, token_record(tokens, json.loads(path.read_text()), client_id='client', host_id='vm'))
    assert session.access_token() == 'new' and not session.rejected


@pytest.mark.parametrize('expires_in', [None, 10**400], ids=['missing expiry', 'huge expiry'])
def test_rotated_refresh_token_is_kept_even_when_the_rest_of_the_renewal_is_unusable(tmp_path, expires_in):
    path = tmp_path / 'session.json'
    saved = expired(path)
    rotated = httpx.Response(200, json={'access_token': 'private-a', 'refresh_token': 'rotated',
                                        'token_type': 'Bearer', 'expires_in': expires_in})
    with pytest.raises(SubscriptionUnavailable):
        Subscription(path, httpx.MockTransport(lambda _: rotated)).access_token()
    assert json.loads(path.read_text()) == {**saved, 'refresh_token': 'rotated'}  # Still expired, so the next call renews.


class Unreadable:
    """The session path, except that reading it fails after the existence check passed."""

    def __init__(self, path, error):
        self.path, self.error = path, error

    def read_text(self):
        raise self.error

    def __getattr__(self, name):
        return getattr(self.path, name)


class Paused:
    """The session path, except that one thread's existence check stalls and then sees no file."""

    def __init__(self, path):
        self.path, self.checking, self.release = path, threading.Event(), threading.Event()

    def exists(self):
        if threading.current_thread().name == 'stale':
            self.checking.set()
            self.release.wait(5)
            return False
        return self.path.exists()

    def __getattr__(self, name):
        return getattr(self.path, name)


