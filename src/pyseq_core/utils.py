from pathlib import Path
import tomlkit
import yaml
import copy
import os
from importlib import resources
import logging
import logging.config  # Need to import, or I get an AttributeError?
import datetime
import re
import inspect
from typing import Union, TypeVar, Type, List, Optional, TYPE_CHECKING

from pyseq_core import config_sync

if TYPE_CHECKING:
    from pyseq_core.base_com import BaseCOM


LOGGER = logging.getLogger("PySeq")
"""Logger instance for the PySeq application."""

# --- MACHINE_SETTINGS Configuration ---
# This section handles the loading of machine-specific hardware configurations.


# Use resource file from a different "pyseq" package
def get_sequencer_package(caller_frame: List[inspect.FrameInfo]) -> Optional[str]:
    """Get the name of the sequencer specific pyseq package being used.

    Returns:
        Name of the sequencer specific pyseq package, None if not found.
    """

    pattern = re.compile(r"(pyseq[\w|-|_]+)", re.IGNORECASE)
    for frame in caller_frame:
        match = re.findall(pattern, frame.filename)
        if match:
            for m in match:
                package = m.lower()
                if package != "pyseq_core":
                    try:
                        resources.files(package)
                        return package
                    except ModuleNotFoundError:
                        # pyseq is in filepath, ignore
                        pass
    return None


def get_sequencer_package_path(caller_frame: List[inspect.FrameInfo]):
    """Get the path to the sequencer specific pyseq package being used.

    Returns:
        Path to the sequencer specific pyseq package.
    """
    package = get_sequencer_package(caller_frame)
    if package is not None:
        return resources.files(package)


def deep_merge(src_dict: dict, dst_dict: dict) -> dict:
    """Recursively merges a source dictionary into a destination dictionary.

    If a key exists in both dictionaries and both values are dictionaries,
    the merge operation is performed recursively on those nested dictionaries.
    Otherwise, the value from the source dictionary overwrites the value
    in the destination dictionary.

    Args:
        src_dict (dict): The source dictionary whose contents will be merged.
        dst_dict (dict): The destination dictionary into which `src_dict` will be merged.

    Returns:
        dict: The modified destination dictionary after the merge operation.
    """

    for k, v in src_dict.items():
        if k in dst_dict and isinstance(dst_dict[k], dict) and isinstance(v, dict):
            deep_merge(src_dict[k], dst_dict[k])
        else:
            dst_dict[k] = v

    return dst_dict


RESOURCE_PACKAGE = get_sequencer_package(inspect.stack())
if RESOURCE_PACKAGE is None:
    # Fallback to pyseq_core resources in remote tests
    RESOURCE_PACKAGE = "pyseq_core"
RESOURCE_PATH = resources.files(RESOURCE_PACKAGE)

_PYTEST = os.environ.get("PYTEST_VERSION") is not None

MACHINE_SETTINGS_PATH = Path.home() / ".config/pyseq/machine_settings.yaml"
MACHINE_SETTINGS_RESOURCE = RESOURCE_PATH.joinpath("resources/machine_settings.yaml")
"""Path to the machine-specific hardware configuration YAML file.

This YAML file stores hardware configurations and settings for all the
instrumentation in the sequencer. Multiple sequencers or versions can be
stored in one file. The top-level key `name` specifies which sequencer or
version to use, and its corresponding settings are loaded into `HW_CONFIG`.

The local file at `~/.config/pyseq/machine_settings.yaml` is a commented copy
of the sequencer specific (or core) package resource. Only uncommented lines
are used, they override the package defaults. The file is regenerated, with
the overrides kept, when the package resource changes (see `config_sync`).
"""

DEFAULT_CONFIG_PATH = Path.home() / ".config/pyseq/default.toml"
DEFAULT_CONFIG_RESOURCE = RESOURCE_PATH.joinpath("resources/default.toml")
"""Path to the default experiment configuration TOML file.

If `PYTEST_VERSION` environment variable is set and the machine name
contains "test", the default configuration from the package resources is used.
Otherwise, uncommented values in `~/.config/pyseq/default.toml` override the
package defaults.
"""

_SYNC_MESSAGES: List[config_sync.Message] = []
"""Messages from syncing the local config files, logged once logging is set up."""

if _PYTEST:
    # Read local settings without changing them
    machine_overrides = config_sync.read_overrides(
        MACHINE_SETTINGS_PATH, MACHINE_SETTINGS_RESOURCE, "yaml"
    )
else:
    os.makedirs(MACHINE_SETTINGS_PATH.parent / "logs", exist_ok=True)
    _machine_sync = config_sync.sync(
        MACHINE_SETTINGS_PATH, MACHINE_SETTINGS_RESOURCE, "yaml", RESOURCE_PACKAGE
    )
    machine_overrides = _machine_sync.overrides
    _SYNC_MESSAGES.extend(_machine_sync.messages)
    _SYNC_MESSAGES.extend(
        config_sync.sync(
            DEFAULT_CONFIG_PATH, DEFAULT_CONFIG_RESOURCE, "toml", RESOURCE_PACKAGE
        ).messages
    )


def _machine_config(package_settings: dict, overrides: dict) -> dict:
    """Local machine section merged over the package machine section."""
    machine_name = overrides.get("name", package_settings["name"])
    package_section = package_settings.get(
        machine_name, package_settings[package_settings["name"]]
    )
    hw_config = deep_merge(
        config_sync.plain_copy(overrides.get(machine_name) or {}),
        config_sync.plain_copy(package_section),
    )
    hw_config["name"] = machine_name
    return hw_config


# Machine config
package_settings = yaml.safe_load(MACHINE_SETTINGS_RESOURCE.read_text(encoding="utf-8"))
HW_CONFIG = _machine_config(package_settings, machine_overrides)
"""Dictionary containing the hardware configuration for the currently selected machine.

The section of the package `machine_settings.yaml` with the overrides in the
local `MACHINE_SETTINGS_PATH` merged over it. The section is identified by the
`name` key.
"""
machine_name = HW_CONFIG["name"]

# Default settings for experiment/software
if _PYTEST and ("test" in machine_name.lower()):
    # use default experiment config and machine settings from package resources
    LOGGER.info("Using package default.toml")
    DEFAULT_CONFIG_PATH = DEFAULT_CONFIG_RESOURCE
    # override HW_CONFIG with package resource
    LOGGER.info("Using package machine_settings.yaml")
    HW_CONFIG = _machine_config(package_settings, {})
    machine_name = HW_CONFIG["name"]


# Read default config and machine settings
# Load package defaults first, then merge user config on top
with open(DEFAULT_CONFIG_RESOURCE, "r") as f:
    DEFAULT_CONFIG = tomlkit.parse(f.read())

# Merge user config if it exists and is different from resource
if DEFAULT_CONFIG_PATH != DEFAULT_CONFIG_RESOURCE and DEFAULT_CONFIG_PATH.exists():
    with open(DEFAULT_CONFIG_PATH, "r") as f:
        user_config = tomlkit.parse(f.read())
        DEFAULT_CONFIG = deep_merge(user_config, DEFAULT_CONFIG)
"""Dictionary containing the default experiment and software configuration.

This is loaded from the `DEFAULT_CONFIG_PATH` TOML file, merged with package
defaults from `DEFAULT_CONFIG_RESOURCE`. User config overrides package defaults.
"""


def setup_experiment_path(exp_config: dict, exp_name: str) -> dict:
    """Sets up and creates output paths for experiment data.

    This function configures paths for images, focus data, and logs based on
    the provided experiment configuration and name. It ensures that the
    necessary directories are created and updates the `exp_config` dictionary
    with the absolute paths. It also updates the logger's file handler filename.

    Args:
        exp_config (dict): The experiment configuration dictionary.
            Expected to contain an "experiment" key with "name", "output_path",
            "images_path", "focus_path", and "log_path" subkeys.
            Also expects a "logging" key with "handlers" and "fileHandler" subkeys.
        exp_name (str): The desired name for the experiment. If empty, the name
            from `exp_config["experiment"]["name"]` is used. If that is also empty,
            a default name based on the current date is generated.

    Returns:
        dict: The updated experiment configuration dictionary with resolved paths.
    """

    # Get experiment name
    if len(exp_name) == 0:
        exp_name = exp_config["experiment"]["name"]
    if len(exp_name) == 0:
        exp_name = "PySeq_" + datetime.datetime.now().strftime("%Y%m%d")
    exp_config["experiment"]["name"] = exp_name
    # Setup paths output paths for images, logs, and focus data
    output_path = Path(exp_config["experiment"]["output_path"]) / exp_name
    paths = ["images", "focus", "log"]
    for p in paths:
        config_path = exp_config["experiment"][f"{p}_path"]
        if len(config_path) == 0:
            p_ = output_path / p
        else:
            p_ = Path(config_path) / exp_name / p
        p_.mkdir(parents=True, exist_ok=True)
        # Store resolved path, ROI image/focus params default to it
        exp_config["experiment"][f"{p}_path"] = str(p_)

    # Update logger configuration
    exp_config["logging"]["handlers"]["fileHandler"]["filename"] = (
        f"{p_}/{exp_name}.log"
    )
    return exp_config


def _level_number(level: Union[str, int]) -> int:
    """Convert name of logging level to its number."""
    if isinstance(level, int):
        return level
    return logging.getLevelNamesMapping()[level.upper()]


def update_logger(logger_conf: dict, rotating: bool = False):
    """Applies the logging configuration.

    The rotating system log always records everything at the DEBUG level. If
    `rotating` is False, messages are also written to the experiment log.

    The level of the PySeq logger is applied to the console and experiment log
    instead of the logger, otherwise it would also filter the system log.

    Args:
        logger_conf (dict): The logging configuration dictionary, typically
            loaded from a configuration file. It is not modified.
        rotating (bool, optional): If True, only log to the rotating system log.
            If False, also log to the experiment log. Defaults to False.
    """
    if hasattr(logger_conf, "unwrap"):
        conf = logger_conf.unwrap()  # plain copy of tomlkit table
    else:
        conf = copy.deepcopy(logger_conf)

    handlers = conf["handlers"]
    if rotating:
        # No experiment log if running tests or idleing
        del handlers["fileHandler"]

    logger = conf["loggers"]["PySeq"]
    min_level = _level_number(logger.get("level", "DEBUG"))
    for name, handler in handlers.items():
        if name == "rotatingHandler":
            handler["level"] = "DEBUG"
            filename = Path(handler["filename"]).expanduser()
            filename.parent.mkdir(parents=True, exist_ok=True)
            handler["filename"] = str(filename)
        else:
            level = _level_number(handler.get("level", "DEBUG"))
            handler["level"] = max(level, min_level)
    logger["level"] = "DEBUG"
    logger["handlers"] = list(handlers.keys())

    if not os.environ.get("PYTEST_VERSION"):
        # Need to import logging.config or get an AttributeError, not sure why.
        logging.config.dictConfig(conf)
    elif not rotating:
        # Add file handler to logger to use caplog in pytest
        # Tried passing disable_existing_loggers = False to dictConfig,
        # But caplog still gets over written
        fmt_ = conf["formatters"]["long"]
        fmt = logging.Formatter(fmt=fmt_["format"], datefmt=fmt_["datefmt"])
        handler = logging.FileHandler(filename=handlers["fileHandler"]["filename"])
        handler.setLevel(handlers["fileHandler"]["level"])
        handler.setFormatter(fmt)
        LOGGER.addHandler(handler)


def setup_logging(console_level: Union[str, int, None] = None) -> Path:
    """Log to the console and the system log, `~/.config/pyseq/logs/pyseq.log`.

    Called automatically when this module is imported. Only call it to change how
    much is shown on the console, for example "DEBUG" to show every command and
    response. The system log always records everything.

    Loading a new experiment resets the console to the level in its config.

    Args:
        console_level (str, int, optional): Minimum level to show on the console.
            Defaults to the level in default.toml.

    Returns:
        Path: Path to the system log.
    """
    conf = DEFAULT_CONFIG["logging"].unwrap()
    log_path = Path(conf["handlers"]["rotatingHandler"]["filename"]).expanduser()

    attached = {handler.name: handler for handler in LOGGER.handlers}
    if "rotatingHandler" in attached:
        # Already set up, only change console so an experiment log is not dropped
        if console_level is not None and "consoleHandler" in attached:
            attached["consoleHandler"].setLevel(_level_number(console_level))
        return log_path

    if console_level is not None:
        conf["handlers"]["consoleHandler"]["level"] = console_level
        conf["loggers"]["PySeq"]["level"] = "DEBUG"
    # Leave loggers from other libraries alone
    conf.pop("root", None)
    conf["disable_existing_loggers"] = False
    update_logger(conf, rotating=True)

    return log_path


if not os.environ.get("PYTEST_VERSION"):
    # pytest needs its own handlers
    setup_logging()
# Log config sync messages now that they reach the system log
config_sync.emit(_SYNC_MESSAGES, LOGGER)


def map_coms(
    com_class: "BaseCOM", address_dict: dict = {}, hw_config: dict = HW_CONFIG
):
    """Maps instrument names to their communication instances.

    This function iterates through the `HW_CONFIG` to identify instruments
    that have a COM identifiers. It then creates or reuses instances of `com_class`
    for these identifiers, ensuring that multiple instruments sharing the same
    physical communication address (e.g., a serial port) share the same
    communication object.

    Args:
        com_class (BaseCOM): The class to instantiate for communication objects.
            This class is expected to be a concrete implementation of `BaseCOM`
            and take an address as its constructor argument.
        address_dict: Dictionary with identifiers as key and communications addresses as values

    Returns:
        dict: A dictionary where keys are instrument names (or communication addresses
            if an instrument shares an address) and values are instances of `com_class`.
    """
    _coms = {}
    for instrument, values in hw_config.items():
        if "com" in values:
            com_val = values["com"]
            _coms[instrument] = (
                com_val if isinstance(com_val, str) else com_val["address"]
            )

    coms = {}
    for instrument, com_id in _coms.items():
        if not address_dict:
            # Identifier is the actual address
            address = com_id
        else:
            # Get actual address from identifier
            address = address_dict.get(com_id, None)

        if com_id in coms:
            # If the address already has a COM object, assign it to this instrument
            coms[instrument] = coms[com_id]
            LOGGER.debug(
                f"{instrument} using shared coms at {coms[instrument].address}"
            )
        elif com_id in _coms:
            # If the address is also an instrument name (e.g., 'Instrument1': {'address': 'Instrument1'}),
            # create a new COM object for the address and assign it to both.
            coms[com_id] = com_class(name=instrument, address=address)
            LOGGER.debug(f"{com_id} using shared coms at {coms[com_id].address}")
            if instrument not in coms:
                coms[instrument] = coms[com_id]
                LOGGER.debug(
                    f"{instrument} using shared coms at {coms[instrument].address}"
                )
        elif instrument in coms:
            LOGGER.debug(f"{instrument} already assigned to {coms[instrument].address}")
            # If the instrument already has a COM object (e.g., from a previous alias), do nothing
        elif com_id not in address_dict:
            LOGGER.error(f"Could not find coms with id {com_id} for {instrument}")
            coms[instrument] = com_class(name=instrument, address=address)
        else:
            # If neither the address nor the instrument is already mapped, create a new COM object
            coms[instrument] = com_class(name=instrument, address=address)
            LOGGER.debug(f"{instrument} using coms at {coms[instrument].address}")

    return coms


T = TypeVar("T", bound=object)


def parse(
    pattern: re.Pattern, string: str, attributes: Type[T] = None
) -> Union[T, tuple]:
    match = re.search(pattern, string)
    if match and attributes is not None:
        return attributes(*match.groups())
    elif match:
        return match.groups()
    elif not match:
        raise ValueError(f"Could not parse {pattern} with {string}")
