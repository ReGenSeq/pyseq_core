import asyncio
import pytest


def test_add_rois(BaseTestSequencer, test_roi_file_path):
    BaseTestSequencer.add_rois(["A", "B"], test_roi_file_path)

    for fc in BaseTestSequencer._get_systems_list("flowcell"):
        assert len(fc.ROIs) == 3


@pytest.mark.asyncio
async def test_add_rois_wakes_waiter(BaseTestSequencer, test_roi_file_path):
    seq = BaseTestSequencer
    for fc in seq.flowcells.values():
        fc.ROIs = dict()

    waiter = asyncio.create_task(seq._roi_manager.wait_for_rois("A"))
    await asyncio.sleep(0.1)
    assert not waiter.done()

    assert seq.add_rois(["A", "B"], test_roi_file_path) == 6
    await asyncio.wait_for(waiter, timeout=1)


@pytest.mark.asyncio
async def test_run_now_bypasses_blocked_queue(BaseTestSequencer):
    seq = BaseTestSequencer
    release = asyncio.Event()
    ran = asyncio.Event()

    async def blocker():
        await release.wait()

    async def immediate():
        ran.set()

    seq.add_task("Block queue", blocker)
    await asyncio.sleep(0.1)
    seq.run_now("Immediate task", immediate)
    await asyncio.wait_for(ran.wait(), timeout=1)
    assert not release.is_set()

    # Exceptions in immediate tasks are logged, not raised
    async def boom():
        raise RuntimeError("boom")

    task = seq.run_now("Failing task", boom)
    await asyncio.wait([task])
    assert isinstance(task.exception(), RuntimeError)
    assert task not in seq._background_tasks

    release.set()
    await seq._queue.join()
