"""Serialize through the real controller; never share in-process schema instances."""

import asyncio
import json
from types import SimpleNamespace

import pytest

from fri.fri import Fri
from fri.fri_errors import ControllerRejected
from fri.fri_protocol import PROTOCOL, compatible, contract
from fri.state import fri_agent_store, reviews
from fri.state.fri_agent_store import DEFAULTS, RANGES
from fri.state.reviews import REVIEW_ID, request_reference


class Session:
    def __init__(self, client, override=None):
        self.client, self.override = client, override
        self.calls=[]

    def request(self, method, url, *, json=None, headers=None):
        self.calls.append((method,url,headers))
        response=self.client.request(method,url.replace('http://controller',''),json=json,headers=headers)
        value=self.override if self.override is not None else response.json()
        class Result:
            status=response.status_code
            async def json(self):
                return value
            async def __aenter__(self):
                return self
            async def __aexit__(self,*_):
                pass
        return Result()


def test_runtime_client_handshake_and_wrong_service_actions(client):
    async def scenario():
        runtime=SimpleNamespace(url='http://controller',token='fri-'+'x'*32,session=Session(client))
        # Fri's own acceptance check, not equality: a newer Gene may offer optional capabilities Fri doesn't use
        # (gene #97's summary-generations, say), and Fri still requires every one it does.
        offered=await Fri.api(runtime,'GET','/fri/contract')
        assert compatible(offered) and offered['protocol']==contract()['protocol']
        assert runtime.session.calls[0][2]['X-Fri-Contract']==PROTOCOL
        for path in ('/worker/claim','/deploy/claim'):
            with pytest.raises(ControllerRejected):
                await Fri.api(runtime,'POST',path)
    asyncio.run(scenario())




def test_settings_hashes_and_persistent_review_components_remain_identical():
    assert DEFAULTS==fri_agent_store.DEFAULTS and RANGES==fri_agent_store.RANGES
    assert REVIEW_ID.pattern==reviews.REVIEW_ID.pattern
    job={'id':'abcdef123456','guild_id':'123','user_id':'10','source_id':'event','source_url':'https://discord.com/channels/1/2/3',
         'body':'fix existing music', 'state':'awaiting_owner','created':123,'kind':'feature'}
    # Wire serialization is the only shared representation.
    assert request_reference(json.loads(json.dumps(job)))==reviews.request_reference(job)
