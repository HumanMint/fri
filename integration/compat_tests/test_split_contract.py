"""Serialize through the real controller; never share in-process schema instances."""

import asyncio
from types import SimpleNamespace

import pytest

from fri.fri import Fri
from fri.fri_errors import ControllerRejected


def controller(client):
    """The controller Fri holds, answered by this test client."""
    async def request(method, path, *, json=None, headers=None):
        return client.request(method,path,json=json,headers=headers)
    return SimpleNamespace(client=SimpleNamespace(request=request))


def test_wrong_service_actions_are_refused(client):
    async def scenario():
        runtime=SimpleNamespace(token='fri-'+'x'*32,controller=controller(client))
        for path in ('/worker/claim','/deploy/claim'):
            with pytest.raises(ControllerRejected):
                await Fri.api(runtime,'POST',path)
    asyncio.run(scenario())
