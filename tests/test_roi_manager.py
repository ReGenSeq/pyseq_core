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

    assert isinstance(focus.focus_path, Path)
    assert focus.focus_path == tmp_path / "custom_focus"
    assert image.image_path == tmp_path / "PathTest" / "images"


class _UnsupportedPath(type(__import__("pathlib").Path())):  # type: ignore[misc]
    """Concrete Path subclass pydantic cannot build a schema for.

    Stands in for pathlib.WindowsPath so the regression test runs on any OS.
    """


def test_factory_normalizes_concrete_path_types():
    from pathlib import Path
    from pyseq_core.base_protocol import ConfigModelFactory, custom_params
    from pydantic import create_model

    value = _UnsupportedPath("some/dir")

    Model = ConfigModelFactory._nested_model(
        "PathModel", {"image_path": value, "nested": {"focus_path": value}}
    )
    assert Model.model_fields["image_path"].annotation is Path
    instance = Model()
    assert isinstance(instance.image_path, Path)
    assert isinstance(instance.nested.focus_path, Path)

    fields = custom_params({"image_path": value})
    assert fields["image_path"][0] is Path
    assert isinstance(create_model("CustomModel", **fields)().image_path, Path)


def test_roi_models_with_platform_path_type(tmp_path, monkeypatch):
    from pathlib import Path
    import pyseq_core.roi_manager as roi_manager

    # Simulate Windows, where Path(...) returns an unsupported concrete subclass
    monkeypatch.setattr(roi_manager, "Path", _UnsupportedPath)

    ROI = roi_manager.get_ROI_models(_experiment_config(tmp_path))
    image = ROI.model_fields["image"].default_factory()
    focus = ROI.model_fields["focus"].default_factory()

    assert (
        ROI.model_fields["image"].annotation.model_fields["image_path"].annotation
        is Path
    )
    assert isinstance(image.image_path, Path)
    assert isinstance(focus.focus_path, Path)
    assert Path(image.image_path) == tmp_path / "PathTest" / "images"
    assert Path(focus.focus_path) == tmp_path / "PathTest" / "focus"


def test_roi_string_path_from_toml_is_path(tmp_path):
    from pathlib import Path
    import tomlkit
    from pyseq_core.roi_manager import get_ROI_models

    exp_config = _experiment_config(tmp_path)
    toml_section = tomlkit.parse(
        f'focus_path = "{(tmp_path / "toml_focus").as_posix()}"\n'
        f'image_path = "{(tmp_path / "toml_images").as_posix()}"\n'
    )
    exp_config["focus"]["focus_path"] = toml_section["focus_path"]
    exp_config["image"]["image_path"] = toml_section["image_path"]

    ROI = get_ROI_models(exp_config)
    focus = ROI.model_fields["focus"].default_factory()
    image = ROI.model_fields["image"].default_factory()

    assert isinstance(focus.focus_path, Path)
    assert isinstance(image.image_path, Path)
    assert focus.focus_path == tmp_path / "toml_focus"
    assert image.image_path == tmp_path / "toml_images"


def test_config_default_keeps_base_constraints():
    import pytest
    from pydantic import ValidationError
    from pyseq_core.base_protocol import (
        BaseImageParams,
        ConfigModelFactory,
        DEFAULT_CONFIG,
    )

    ImageParams = ConfigModelFactory(DEFAULT_CONFIG).get_model("image", BaseImageParams)
    # TOML default for nz is a plain int, but the base declares PositiveInt
    assert DEFAULT_CONFIG["image"]["nz"] == 1
    with pytest.raises(ValidationError):
        ImageParams(nz=0)
    with pytest.raises(ValidationError):
        ImageParams(nz=-1)
    with pytest.raises(ValidationError):
        ImageParams(overlap=-1)
    assert ImageParams(nz=2).nz == 2


def test_image_params_overlap_zero_ok_nz_zero_rejected():
    import pytest
    from pydantic import ValidationError
    from pyseq_core.base_protocol import (
        BaseImageParams,
        ConfigModelFactory,
        DEFAULT_CONFIG,
    )

    ImageParams = ConfigModelFactory(DEFAULT_CONFIG).get_model("image", BaseImageParams)
    params = ImageParams(nz=1, overlap=0)
    assert params.nz == 1
    assert params.overlap == 0
    with pytest.raises(ValidationError):
        ImageParams(nz=0, overlap=0)
    with pytest.raises(ValidationError):
        ImageParams(nz=1, overlap=-1)


def test_int_default_on_float_field_accepts_float():
    from pydantic import BaseModel
    from pyseq_core.base_protocol import ConfigModelFactory

    class _Base(BaseModel):
        gain: float

    Model = ConfigModelFactory._nested_model("FloatModel", {"gain": 1}, _Base)
    assert Model.model_fields["gain"].annotation is float
    assert Model().gain == 1
    assert Model(gain=2.5).gain == 2.5
