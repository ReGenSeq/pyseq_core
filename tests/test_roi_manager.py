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


def _experiment_config(tmp_path):
    import copy
    from pyseq_core.utils import DEFAULT_CONFIG, setup_experiment_path

    exp_config = copy.deepcopy(DEFAULT_CONFIG)
    exp_config["experiment"]["output_path"] = str(tmp_path)
    exp_config["experiment"]["images_path"] = ""
    exp_config["experiment"]["focus_path"] = ""
    return setup_experiment_path(exp_config, "PathTest")


def test_roi_paths_default_to_experiment_paths(tmp_path):
    from pathlib import Path
    from pyseq_core.roi_manager import get_ROI_models

    ROI = get_ROI_models(_experiment_config(tmp_path))
    image = ROI.model_fields["image"].default_factory()
    focus = ROI.model_fields["focus"].default_factory()

    assert Path(image.image_path) == tmp_path / "PathTest" / "images"
    assert Path(focus.focus_path) == tmp_path / "PathTest" / "focus"


def test_roi_paths_explicit_override_kept(tmp_path):
    from pathlib import Path
    from pyseq_core.roi_manager import get_ROI_models

    exp_config = _experiment_config(tmp_path)
    exp_config["focus"]["focus_path"] = str(tmp_path / "custom_focus")

    ROI = get_ROI_models(exp_config)
    focus = ROI.model_fields["focus"].default_factory()
    image = ROI.model_fields["image"].default_factory()

    assert Path(focus.focus_path) == tmp_path / "custom_focus"
    assert Path(image.image_path) == tmp_path / "PathTest" / "images"
