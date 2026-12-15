import asyncio
import importlib.resources
import logging
from shutil import copyfile

import pytest
import tomlkit

RESOURCES = importlib.resources.files("pyseq_core") / "resources"
STAGE_OUT = {"TiltStage": 0, "XStage": 150, "YStage": -7000000}


@pytest.fixture
def experiment(tmp_path, monkeypatch):
    """Path to experiment config that saves to temp directory."""
    # Discard log handlers added by update_logger
    monkeypatch.setattr(logging.getLogger("PySeq"), "handlers", [])

    config = tomlkit.parse((RESOURCES / "test_experiment.toml").read_text())
    config["experiment"]["output_path"] = str(tmp_path)
    copyfile(RESOURCES / "test_protocol.yaml", tmp_path / "protocol.yaml")
    config["experiment"]["protocol_path"] = str(tmp_path / "protocol.yaml")
    config["experiment"]["roi_path"] = str(tmp_path / "roi.toml")
    path = tmp_path / "experiment.toml"
    path.write_text(tomlkit.dumps(config))
    return path


def move_stage_in(seq):
    for name in STAGE_OUT:
        seq.microscope.instruments[name]._position = 1


def stage_position(seq):
    return {name: seq.microscope.instruments[name]._position for name in STAGE_OUT}


async def load(seq, flowcell, experiment, name="test"):
    roi = f"[roi]\nflowcell = '{flowcell}'\nLLx = 14\nLLy = 14\nURx = 9\nURy = 9\n"
    (experiment.parent / "roi.toml").write_text(roi)
    seq.new_experiment(flowcell, experiment, name)
    await asyncio.wait_for(seq._queue.join(), 5)
    await asyncio.sleep(0.05)  # chance for flow cells to wrongly start


async def clear(seq):
    """Cancel everything so sequencer can shutdown."""
    seq.start()
    for s in seq._get_systems_list():
        await s.clear_queue()
        if s._current_task is not None:
            s._current_task.cancel()
        await asyncio.wait_for(s._queue.join(), 5)


@pytest.mark.asyncio
@pytest.mark.parametrize("started", [True, False])
async def test_nothing_runs_until_start(BaseTestSequencer, experiment, started):
    seq = BaseTestSequencer
    if not started:
        seq.pause(["A", "B", "microscope"])
    move_stage_in(seq)
    fc = seq.flowcells["A"]

    for name in ["first", "second"]:
        await load(seq, "A", experiment, name)
        assert stage_position(seq) == STAGE_OUT
        # Protocol is queued but first step did not run
        n_tasks = len(fc._queue_dict)
        assert n_tasks > 5
        assert fc._protocol_name == ""

        seq.start()
        await asyncio.sleep(0.05)
        assert len(fc._queue_dict) < n_tasks
        assert fc._protocol_name != ""

        await clear(seq)
        fc._protocol_name = ""
        move_stage_in(seq)


@pytest.mark.asyncio
async def test_stage_stays_if_other_flowcell_running(
    BaseTestSequencer, experiment, caplog
):
    seq = BaseTestSequencer
    move_stage_in(seq)
    seq.hold(flowcells="A", duration=10)
    await asyncio.sleep(0.05)

    # Does not wait for flow cell A
    await load(seq, "B", experiment)
    assert len(seq.flowcells["B"]._queue_dict) > 5
    assert stage_position(seq) == dict.fromkeys(STAGE_OUT, 1)
    assert "Stage not moved out, tasks queued or running on A" in caplog.text
    assert len(seq.flowcells["A"]._queue_dict) == 1
    await clear(seq)


@pytest.mark.asyncio
async def test_missing_load_position(BaseTestSequencer, monkeypatch, caplog):
    seq = BaseTestSequencer
    move_stage_in(seq)
    position = seq.microscope.XStage.config["position"]
    monkeypatch.delitem(position, "load")
    assert not await seq.microscope._move_stage_out()
    assert stage_position(seq) == dict.fromkeys(STAGE_OUT, 1)
    assert "XStage in machine settings" in caplog.text


@pytest.mark.asyncio
async def test_failed_move_does_not_queue_protocol(
    BaseTestSequencer, experiment, monkeypatch, caplog
):
    async def fail(position):
        raise RuntimeError("stage is stuck")

    seq = BaseTestSequencer
    monkeypatch.setattr(seq.microscope.XStage, "move", fail)
    await load(seq, "A", experiment)
    assert "stage is stuck" in caplog.text
    assert not seq.flowcells["A"]._queue_dict


NZ_WARNING = "Only 1 z plane will be imaged per ROI"


@pytest.mark.asyncio
@pytest.mark.parametrize("nz, warned", [(1, True), (2, False)])
async def test_nz_one_warning(BaseTestSequencer, experiment, caplog, nz, warned):
    seq = BaseTestSequencer
    config = tomlkit.parse(experiment.read_text())
    config["image"]["nz"] = nz
    experiment.write_text(tomlkit.dumps(config))

    with caplog.at_level(logging.WARNING, logger="PySeq"):
        await load(seq, "A", experiment)

    assert (NZ_WARNING in caplog.text) is warned
    await clear(seq)
