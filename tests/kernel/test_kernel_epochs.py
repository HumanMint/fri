import asyncio

import pytest

from fri.kernel import epochs
from fri.kernel.evidence import ReadSet, SourceRef

M1, M2, M3 = (SourceRef("message", str(i)) for i in (1, 2, 3))


@pytest.fixture(autouse=True)
def memory():
    original = epochs._source
    source = epochs.MemoryEpochs()
    epochs.install(source)
    yield source
    epochs.install(original)


def test_validate_names_every_moved_ref(memory):
    rs = ReadSet({(M1, 0), (M2, 0), (M3, 0)})
    epochs.validate(rs)
    memory.bump([M1, M3])
    with pytest.raises(epochs.Stale) as e:
        epochs.validate(rs)
    assert e.value.refs == {M1, M3}
    assert epochs.current(M1) == 1 and epochs.current(M2) == 0
    epochs.validate(ReadSet({(M1, 1)}))  # reading at the new epoch is fine


def test_entry_points_are_declared_for_m2():
    async def go():
        for name, args in [
            ("withdraw_turn", (M1,)),
            ("withdraw_saved", (M1,)),
            ("withdraw_channel", ("1",)),
            ("erase_member", ("1", 0)),
            ("memory_off", ("1", "all")),
            ("remove_note", (M1,)),
            ("clear_summary", ("1",)),
            ("narrow_consent", ("1", "here")),
            ("pause", ()),
            ("withdraw_message", ("1",)),
        ]:
            with pytest.raises(NotImplementedError):
                await getattr(epochs, name)(*args)

    asyncio.run(go())
    with pytest.raises(NotImplementedError):
        epochs.derived_ids(None)


def test_admission_is_one_lock():
    assert isinstance(epochs.admission, asyncio.Lock)
