import asyncio

import pytest

from fri.kernel import sinks
from fri.kernel.audience import Audience
from fri.kernel.evidence import Fixed, Readable, ReadSet, SourceRef
from fri.kernel.ids import ConversationId, UserId
from fri.kernel.policy import Refused
from fri.kernel.requests import Options, Part, ProviderRequest, Role, assemble

U1 = UserId("1")
OWN = Audience.own(U1)
DM = Audience.dm(U1, ConversationId("private:1"))
PUB = Audience.channel(ConversationId("public:7"), everyone_can_read=True)
REF = SourceRef("message", "9")


def evidence(audience=DM):
    return Readable("hi", {REF}, audience, ReadSet({(REF, 0)}))


def test_no_plain_string_enters_a_request_except_through_a_part():
    for bad in ("raw", b"raw", 1, None, Role.SYSTEM):
        with pytest.raises(TypeError):
            ProviderRequest(OWN, (bad,))
        with pytest.raises(TypeError):
            Part(bad)
    with pytest.raises(TypeError):
        ProviderRequest(OWN, (Part("raw"),))


def test_assemble_checks_reach_and_dispatch_recomputes_the_read_set(source):
    with pytest.raises(Refused):
        assemble(PUB, [Fixed("x"), evidence()], Options(Fixed("m")))
    request = assemble(DM, [Part(Fixed("sys"), Role.SYSTEM), evidence()], Options(Fixed("m")))
    seen = []

    async def transport(req, recheck):
        recheck()
        seen.append(req.options)
        return "out"

    sinks.install(dispatch_transport=transport)
    out = asyncio.run(sinks.dispatch(request))
    assert (
        out.value == "out"
        and out.read_set.pairs == evidence().read_set.pairs
        and seen[0].model == Fixed("m")
    )
    object.__setattr__(request, "parts", (Fixed("x"),))  # a bare part after construction
    with pytest.raises(TypeError):
        asyncio.run(sinks.dispatch(request))


def test_a_requests_audience_must_be_an_audience(source):
    for bad in ("own", None, 1):
        with pytest.raises(TypeError):
            ProviderRequest(bad, (Fixed("x"),))
        with pytest.raises(TypeError):
            assemble(bad, [Fixed("x")])
    sinks.install(dispatch_transport=lambda r, recheck: (recheck(), "out")[1])
    request = ProviderRequest(OWN, (Fixed("x"),))
    object.__setattr__(request, "audience", "own")  # set after construction
    with pytest.raises(TypeError):
        asyncio.run(sinks.dispatch(request))
