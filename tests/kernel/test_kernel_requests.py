import asyncio

import pytest

from fri.kernel import sinks
from fri.kernel.audience import Audience
from fri.kernel.evidence import Fixed, Formatted, Readable, ReadSet, SourceRef
from fri.kernel.ids import ConversationId, UserId
from fri.kernel.policy import Refused
from fri.kernel.requests import Cache, Effort, Options, Part, ProviderRequest, Role, assemble

U1 = UserId("1")
OWN = Audience.own(U1)
DM = Audience.dm(U1, ConversationId("private:1"))
PUB = Audience.channel(ConversationId("public:7"), everyone_can_read=True)
REF = SourceRef("message", "9")


def evidence(audience=DM):
    return Readable("hi", {REF}, audience, ReadSet({(REF, 0)}))


def test_a_bare_part_is_normalized_and_the_read_set_comes_from_the_contents():
    fixed, formatted, readable = Fixed("p"), Formatted("<@1>", frozenset(), ReadSet()), evidence()
    request = ProviderRequest(OWN, (fixed, formatted, readable))
    assert request.parts == (Part(fixed), Part(formatted), Part(readable))
    assert request.parts[0].role is Role.USER and request.parts[0].cache is None
    assert request.read_set == readable.read_set
    options = Options(Fixed("m"), Effort.HIGH, (Fixed("b"),), Fixed("{}"))
    with_options = ProviderRequest(OWN, (fixed, readable), options)
    assert with_options.read_set == request.read_set  # options add nothing
    assert with_options.options is options


def test_no_plain_string_enters_a_request_except_through_a_part():
    for bad in ("raw", b"raw", 1, None, Role.SYSTEM):
        with pytest.raises(TypeError):
            ProviderRequest(OWN, (bad,))
        with pytest.raises(TypeError):
            Part(bad)
    with pytest.raises(TypeError):
        ProviderRequest(OWN, (Part("raw"),))


def test_part_and_options_check_exact_types():
    ok = Fixed("m")
    with pytest.raises(TypeError):
        Part(ok, role="user")
    with pytest.raises(TypeError):
        Part(ok, cache="ephemeral")
    Part(ok, Role.SYSTEM, Cache.HOUR)
    for bad in ("m", Fixed(b"m"), Fixed(1), None):
        with pytest.raises(TypeError):
            Options(bad)
    with pytest.raises(TypeError):
        Options(ok, effort="high")
    with pytest.raises(TypeError):
        Options(ok, betas=[Fixed("b")])
    with pytest.raises(TypeError):
        Options(ok, betas=("b",))
    with pytest.raises(TypeError):
        Options(ok, output_schema="{}")
    with pytest.raises(TypeError):
        ProviderRequest(OWN, (ok,), options="m")
    assert {e.name for e in Effort} == {"LOW", "MEDIUM", "HIGH", "XHIGH", "MAX"}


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
