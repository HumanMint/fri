import asyncio
import threading

import pytest

from fri.kernel import epochs
from fri.kernel.evidence import ReadSet, SourceRef
from fri.kernel.ids import UserId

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
            ("clear_member_growth", ("1", M1)),
            ("forget_fact", ("1", "a fact")),
            ("clear_chats", ("1",)),
        ]:
            before = epochs.store_changes()
            with pytest.raises(NotImplementedError):
                await getattr(epochs, name)(*args)
            # every entry point but pause moves the store-change counter first (D-017)
            assert epochs.store_changes() == before + (name != "pause"), name

    asyncio.run(go())
    with pytest.raises(NotImplementedError):
        epochs.derived_ids(None)


def test_the_new_entry_points_are_typed_and_the_new_kind_is_a_source():
    assert SourceRef("server_memory", "444").kind == "server_memory"
    assert SourceRef("conversation_memory", "public:555").kind == "conversation_memory"
    assert "forget_fact" in epochs.__dict__ and "clear_chats" in epochs.__dict__
    for name in ("forget_fact", "clear_chats", "withdraw_turn"):
        assert "Rules for every withdrawal entry point" in getattr(epochs, name).__doc__


def test_channel_scope_changed_moves_the_counter_and_the_channel(source):
    from fri.kernel.ids import ChannelId

    before = epochs.store_changes()
    asyncio.run(epochs.channel_scope_changed(ChannelId("5")))
    assert epochs.store_changes() == before + 1
    assert source.current(SourceRef("channel", "5")) == 1


def test_the_counter_is_loop_side_only(monkeypatch):
    monkeypatch.setattr(epochs, "_thread", None)
    with pytest.raises(RuntimeError, match="no event-loop thread"):
        epochs.store_changes()
    with pytest.raises(RuntimeError, match="no event-loop thread"):
        epochs._store_changed()


def test_admission_is_one_lock():
    assert isinstance(epochs.admission, asyncio.Lock)


def test_thread_ownership_must_exist_before_any_read(monkeypatch):
    monkeypatch.setattr(epochs, "_thread", None)
    with pytest.raises(RuntimeError, match="no event-loop thread"):
        epochs.current(M1)
    with pytest.raises(RuntimeError, match="no event-loop thread"):
        epochs.validate(ReadSet())  # an empty read set doesn't skip the check
    with pytest.raises(RuntimeError, match="no event-loop thread"):
        epochs.MemoryEpochs().bump([M1])


def test_first_use_on_a_running_loop_records_the_thread(monkeypatch):
    monkeypatch.setattr(epochs, "_thread", None)

    async def go():
        epochs.current(M1)
        assert epochs._thread == threading.get_ident()

    asyncio.run(go())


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


def test_channel_scope_changed_refuses_a_non_channel_id(source):
    async def go():
        for bad in (11, "11", UserId("11")):
            with pytest.raises(TypeError):
                await epochs.channel_scope_changed(bad)
        assert epochs.current(SourceRef("channel", "11")) == 0

    asyncio.run(go())


def test_store_maintenance_moves_the_counter_first_and_runs_the_pass_off_the_loop(source):
    seen = []

    def run():
        seen.append((epochs._store_changes, threading.get_ident()))  # the loop-only reader would raise here

    async def go():
        before = epochs.store_changes()
        await epochs.store_maintenance(run)
        return before, epochs.store_changes()

    before, after = asyncio.run(go())
    assert after == before + 2 and seen[0][0] == before + 1  # moved before the pass began, and again after it
    assert seen[0][1] != threading.get_ident()


def test_store_maintenance_surfaces_the_passes_failure_after_moving_the_counter(source):
    def run():
        raise RuntimeError("pass failed")

    async def go():
        before = epochs.store_changes()
        with pytest.raises(RuntimeError, match="pass failed"):
            await epochs.store_maintenance(run)
        assert epochs.store_changes() == before + 2  # a failed pass moved it after, too

    asyncio.run(go())


def test_a_fenced_read_that_straddles_a_pass_retries_and_returns_the_fresh_result(source):
    """Sol round 1, finding 3: the read starts after the counter's first move and ends before the pass commits, so it saw
    the same count at both ends. The second move, after the pass, makes it retry."""
    from fri.kernel.fenced import fenced_store_read

    rows = ["old"]
    entered, release = threading.Event(), threading.Event()

    def run():
        entered.set()
        assert release.wait(5)
        rows[:] = []  # the pass commits

    async def go():
        maintenance = asyncio.create_task(epochs.store_maintenance(run))
        await asyncio.to_thread(entered.wait, 5)
        attempts = []

        async def read():
            attempts.append(1)
            got = list(rows)
            if len(attempts) == 1:
                release.set()
                await maintenance  # the pass finishes while this read is still in hand
            return got

        result, _ = await fenced_store_read(read, lambda value: [])
        return result, len(attempts)

    assert asyncio.run(go()) == ([], 2)


def test_a_cancelled_maintenance_holds_admission_until_its_worker_has_exited(source):
    """Sol round 1, finding 6: cancel while the worker is paused. `admission` stays held, the cancellation then
    propagates, and the counter moves once more after the worker."""
    entered, release = threading.Event(), threading.Event()

    def run():
        entered.set()
        assert release.wait(5)

    async def go():
        task = asyncio.create_task(epochs.store_maintenance(run))
        await asyncio.to_thread(entered.wait, 5)
        before = epochs.store_changes()  # after the first move
        task.cancel()
        await asyncio.sleep(0.05)  # the cancellation has been delivered
        assert epochs.admission.locked() and not task.done()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert not epochs.admission.locked()
        assert epochs.store_changes() == before + 1

    asyncio.run(go())
