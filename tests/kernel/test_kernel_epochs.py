import asyncio

import pytest

from fri.kernel import epochs
from fri.kernel.evidence import ReadSet, SourceRef

M1, M2, M3 = (SourceRef("message", str(i)) for i in (1, 2, 3))


def test_validate_names_every_moved_ref(source):
    rs = ReadSet({(M1, 0), (M2, 0), (M3, 0)})
    epochs.validate(rs)
    source.bump([M1, M3])
    with pytest.raises(epochs.Stale) as e:
        epochs.validate(rs)
    assert e.value.refs == {M1, M3}
    assert epochs.current(M1) == 1 and epochs.current(M2) == 0
    epochs.validate(ReadSet({(M1, 1)}))  # reading at the new epoch is fine


def test_thread_ownership_must_exist_before_any_read(monkeypatch):
    monkeypatch.setattr(epochs, "_thread", None)
    with pytest.raises(RuntimeError, match="no event-loop thread"):
        epochs.current(M1)
    with pytest.raises(RuntimeError, match="no event-loop thread"):
        epochs.validate(ReadSet())  # an empty read set doesn't skip the check
    with pytest.raises(RuntimeError, match="no event-loop thread"):
        epochs.MemoryEpochs().bump([M1])


def test_every_reader_asserts_the_thread_at_entry(source):
    async def go():
        for call in (
            lambda: epochs.validate(ReadSet()),
            lambda: source.current(M1),
            lambda: epochs.current(M1),
            lambda: source.bump([M1]),
        ):
            with pytest.raises(RuntimeError, match="off the event-loop thread"):
                await asyncio.to_thread(call)

    asyncio.run(go())


def test_channel_scope_changed_moves_the_channel_epoch_synchronously(source):
    from fri.kernel.ids import ChannelId

    chan = SourceRef("channel", "11")
    other = SourceRef("channel", "12")
    assert epochs.channel_scope_changed.__doc__.count("Rules for every withdrawal entry point") == 1

    async def go():
        coro = epochs.channel_scope_changed(ChannelId("11"))
        assert epochs.current(chan) == 0  # nothing runs until it is awaited...
        await coro
        assert (epochs.current(chan), epochs.current(other)) == (1, 0)  # ...and no await inside
        epochs.validate(ReadSet({(other, 0)}))
        with pytest.raises(epochs.Stale):
            epochs.validate(ReadSet({(chan, 0)}))

    asyncio.run(go())
