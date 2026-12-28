"""Serialize through the real controller; never share in-process schema instances."""

import asyncio
from types import SimpleNamespace

import pytest

from fri.fri import Fri
from fri.fri_errors import ControllerRejected
from fri.fri_protocol import PROTOCOL, compatible, contract


def controller(client):
    """The controller Fri holds, answered by this test client."""
    calls=[]
    async def request(method, path, *, json=None, headers=None):
        calls.append((method,path,headers))
        return client.request(method,path,json=json,headers=headers)
    return SimpleNamespace(client=SimpleNamespace(request=request),calls=calls)


def test_runtime_client_handshake_and_wrong_service_actions(client):
    async def scenario():
        runtime=SimpleNamespace(token='fri-'+'x'*32,controller=controller(client))
        # Fri's own acceptance check, not equality: a newer Gene may offer optional capabilities Fri doesn't use
        # (gene #97's summary-generations, say), and Fri still requires every one it does.
        offered=await Fri.api(runtime,'GET','/fri/contract')
        assert compatible(offered) and offered['protocol']==contract()['protocol']
        assert runtime.controller.calls[0][2]['X-Fri-Contract']==PROTOCOL
        for path in ('/worker/claim','/deploy/claim'):
            with pytest.raises(ControllerRejected):
                await Fri.api(runtime,'POST',path)
    asyncio.run(scenario())
