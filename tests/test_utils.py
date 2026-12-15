import importlib.resources
import logging
import os
import subprocess
import sys

import tomlkit

from pyseq_core import config_sync
from pyseq_core.utils import DEFAULT_CONFIG, update_logger

# Load 2 experiments on a sequencer without hardware
EXPERIMENT_SCRIPT = """
import asyncio, logging, os, sys
from sequencers.test_sequencer import TestSequencer
from pyseq_core.utils import setup_logging

async def main():
    seq = TestSequencer(name="Test")
    seq.initialize()
    for name in ["first", "second"]:
        seq.new_experiment("A", f"{name}.toml", name)
        seq.start()
        await asyncio.wait_for(seq._queue.join(), 20)
        logging.getLogger("PySeq").debug(f"debug during {name}")
        logging.getLogger("PySeq").warning(f"warning during {name}")
        setup_logging("DEBUG")
        logging.getLogger("PySeq").debug(f"verbose during {name}")
        # Skip rest of protocol so next experiment can be loaded
        for s in seq._get_systems_list():
            await s.clear_queue()
            if s._current_task is not None:
                s._current_task.cancel()
            await asyncio.wait_for(s._queue.join(), 20)
    logging.shutdown()
    sys.stdout.flush()
    os._exit(0)

asyncio.run(main())
"""


def write_experiment(path, name, level):
    resources = importlib.resources.files("pyseq_core") / "resources"
    config = tomlkit.parse((resources / "test_experiment.toml").read_text())
    config["experiment"]["output_path"] = str(path)
    config["experiment"]["protocol_path"] = str(resources / "test_protocol.yaml")
    config["experiment"]["roi_path"] = str(resources / "test_roi.toml")
    config["logging"] = {
        "handlers": {
            "fileHandler": {"level": level},
            "consoleHandler": {"level": "ERROR"},
        }
    }
    (path / f"{name}.toml").write_text(tomlkit.dumps(config))


def test_logs(tmp_path):
    """Run in a new process because logging is set up differently in pytest."""
    write_experiment(tmp_path, "first", "WARNING")
    write_experiment(tmp_path, "second", "DEBUG")

    env = {k: v for k, v in os.environ.items() if k != "PYTEST_VERSION"}
    env["HOME"] = env["USERPROFILE"] = str(tmp_path)
    result = subprocess.run(
        [sys.executable, "-c", EXPERIMENT_SCRIPT],
        env=env,
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,  # show stderr if it fails
    )
    assert result.returncode == 0, result.stderr

    system = (tmp_path / ".config/pyseq/logs/pyseq.log").read_text()
    first = (tmp_path / "first/log/first.log").read_text()
    second = (tmp_path / "second/log/second.log").read_text()

    # System log always records everything
    assert "Could not find coms" in system  # logged during import
    assert "Initialize Test finished" in system  # debug message
    for name in ["first", "second"]:
        assert f"debug during {name}" in system
        assert f"warning during {name}" in system

    # Experiment logs use level from their own config
    assert "warning during first" in first
    assert "debug during first" not in first
    assert "debug during second" in second
    assert "during first" not in second
    assert "during second" not in first

    # Console defaults to INFO, then uses level from config until changed
    assert "Initialized Microscope" in result.stdout
    assert "Initialize Test finished" not in result.stdout
    for name in ["first", "second"]:
        assert f"warning during {name}" not in result.stdout
        assert f"verbose during {name}" in result.stdout
    # Changing console did not drop the experiment log
    assert "verbose during second" in second

    # Fresh install: local config files are commented copies of the package
    config = tmp_path / ".config/pyseq"
    for name, fmt in [("machine_settings.yaml", "yaml"), ("default.toml", "toml")]:
        text = (config / name).read_text()
        header = config_sync.parse_header(text)
        assert header.package == "pyseq_core"
        resource = importlib.resources.files("pyseq_core") / "resources" / name
        assert header.sha256 == config_sync.package_hash(resource.read_bytes())
        lines = text.splitlines()
        assert all(line == "" or line.startswith("#") for line in lines)
        assert config_sync.parse_text(text, fmt) == {}
        assert f"Created {config / name}" in system
    assert not (config / "backups").exists()


def test_logger_level_applies_to_experiment_log(tmp_path, monkeypatch):
    """Logger stays at DEBUG for the system log."""
    logger = logging.getLogger("PySeq")
    monkeypatch.setattr(logger, "handlers", [])
    conf = DEFAULT_CONFIG["logging"].unwrap()
    conf["handlers"]["fileHandler"]["filename"] = str(tmp_path / "test.log")
    conf["loggers"]["PySeq"]["level"] = "WARNING"
    update_logger(conf)
    assert logger.handlers[0].level == logging.WARNING
    # Config is not modified
    assert "rotatingHandler" in conf["handlers"]
    logger.handlers[0].close()
