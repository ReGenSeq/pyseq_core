import asyncio

import pytest
import pytest_asyncio

from sequencers import test_sequencer


@pytest_asyncio.fixture
async def seq():
    """Sequencer that is not initialized or started."""
    seq = test_sequencer.TestSequencer(name="Test")

    async def get_temperature():
        return 4.0

    seq.register_monitor_channel("Chiller_temperature", get_temperature, 600)
    yield seq
    for s in [seq, *seq._get_systems_list()]:
        s._ready_event.set()
        s._pause_event.set()
    seq.shutdown()
    await asyncio.wait_for(seq._queue.join(), 5)


def fail_to_initialize(monkeypatch, instrument):
    async def fail():
        raise RuntimeError("broken")

    monkeypatch.setattr(instrument, "initialize", fail)


def monitored(seq):
    """Names of systems currently being monitored."""
    return [s.name for s in [seq, *seq._get_systems_list()] if s._monitor._running]


async def wait_for_queue(system):
    await asyncio.wait_for(system._queue.join(), 5)


@pytest.mark.asyncio
async def test_initialize_without_start(seq):
    seq.initialize()
    await wait_for_queue(seq)
    assert seq._initialized
    # Initializing does not start monitor or unpause flow cells or microscope
    assert monitored(seq) == []
    assert not any(s._pause_event.is_set() for s in seq._get_systems_list())

    seq.start()
    assert monitored(seq) == ["Test", "A", "B"]


@pytest.mark.asyncio
async def test_monitor_waits_for_initialize(seq):
    """Monitor starts after initializing if start is called first."""
    seq.initialize()
    seq.start()
    assert monitored(seq) == []
    await wait_for_queue(seq)
    assert monitored(seq) == ["Test", "A", "B"]


@pytest.mark.asyncio
async def test_stopped_monitor_stays_stopped(seq):
    """Initializing again does not restart monitor, but start does."""
    seq.initialize()
    seq.start()
    await wait_for_queue(seq)
    seq.stop_monitoring()
    seq.initialize()
    await wait_for_queue(seq)
    assert monitored(seq) == []
    seq.start()
    assert monitored(seq) == ["Test", "A", "B"]


@pytest.mark.asyncio
async def test_monitor_each_system(seq):
    """Flow cells have their own monitor, sequencer instruments need full start."""
    channels = {s.name: list(s._monitor._channels) for s in seq._get_systems_list()}
    assert channels == {
        "A": ["FlowCellA_temperature"],
        "B": ["FlowCellB_temperature"],
        "Microscope": [],
    }
    seq.initialize()
    seq.start("A")
    await wait_for_queue(seq)
    assert monitored(seq) == ["A"]
    seq.start("B")
    assert monitored(seq) == ["A", "B"]
    seq.start()
    assert monitored(seq) == ["Test", "A", "B"]
    seq.stop_monitoring("A")
    await asyncio.sleep(0.05)
    assert monitored(seq) == ["Test", "B"]


@pytest.mark.asyncio
async def test_initialize_while_busy(seq):
    seq.initialize()
    # Already initializing
    with pytest.raises(RuntimeError, match="Test"):
        seq.initialize()
    await wait_for_queue(seq)

    seq.start()
    seq.hold(flowcells="A", duration=0.2 / 60)
    await asyncio.sleep(0.05)
    assert seq.flowcells["A"]._queue.empty()  # running, not queued
    with pytest.raises(RuntimeError, match="running on A"):
        seq.initialize()
    # Still able to run tasks after refusing to initialize
    await wait_for_queue(seq.flowcells["A"])

    # Okay to initialize again when idle
    seq.initialize()
    await wait_for_queue(seq)
    assert seq._initialized


@pytest.mark.asyncio
async def test_tasks_held_while_initializing(seq, monkeypatch):
    events = []
    pump = seq.flowcells["A"].Pump

    async def slow_initialize():
        await asyncio.sleep(0.1)
        events.append("initialized")

    async def task():
        events.append("task")

    monkeypatch.setattr(pump, "initialize", slow_initialize)
    seq.initialize()
    seq.start()
    seq.flowcells["A"].add_task("Test task", task)
    await wait_for_queue(seq.flowcells["A"])
    assert events == ["initialized", "task"]


@pytest.mark.asyncio
async def test_failed_initialize_then_retry(seq, monkeypatch, caplog):
    events = []

    async def task():
        events.append("task")

    with monkeypatch.context() as m:
        fail_to_initialize(m, seq.flowcells["A"].Pump)
        seq.start()
        seq.initialize()
        seq.flowcells["B"].add_task("Test task", task)
        await wait_for_queue(seq)

    # Failure is logged and other systems still initialized
    assert "failed to initialize: RuntimeError('broken')" in caplog.text
    assert "Initialized B" in caplog.text
    assert "Initialized Microscope" in caplog.text
    assert not seq._initialized
    assert monitored(seq) == []

    # Task is held and experiment is not loaded
    await asyncio.sleep(0.05)
    assert events == []
    seq.new_experiment("A", "not_read.toml", "test")
    await wait_for_queue(seq)
    assert "Experiment not loaded because initialization failed" in caplog.text

    seq.initialize()
    await wait_for_queue(seq)
    assert seq._initialized
    await wait_for_queue(seq.flowcells["B"])
    assert events == ["task"]


@pytest.mark.asyncio
@pytest.mark.parametrize("start", [True, False])
async def test_shutdown_after_failed_initialize(monkeypatch, start):
    seq = test_sequencer.TestSequencer(name="Test")
    events = []

    async def task():
        events.append("task")

    fail_to_initialize(monkeypatch, seq.flowcells["A"].Pump)
    if start:
        seq.start()
    seq.initialize()
    seq.flowcells["A"].add_task("Test task", task)
    await wait_for_queue(seq)

    seq.shutdown()
    for s in [seq, *seq._get_systems_list()]:
        await wait_for_queue(s)
        assert s._loop_stop
    assert events == []
