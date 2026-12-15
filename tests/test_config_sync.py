"""Tests for syncing local config files with the package resources.

Every test works in tmp_path, never in the real ~/.config/pyseq.
"""

import importlib.resources
import logging
from pathlib import Path

import pytest
import tomlkit
import yaml

from pyseq_core import config_sync as cs
from pyseq_core.utils import _machine_config, deep_merge

CORE = importlib.resources.files("pyseq_core") / "resources"
PYSEQ2500 = Path(__file__).resolve().parents[2] / "PySeq2500/src/pyseq2500/resources"
needs_pyseq2500 = pytest.mark.skipif(
    not PYSEQ2500.exists(), reason="PySeq2500 resources not found"
)

RESOURCES = [
    pytest.param(CORE / "machine_settings.yaml", "yaml", id="core-yaml"),
    pytest.param(CORE / "default.toml", "toml", id="core-toml"),
    pytest.param(
        PYSEQ2500 / "machine_settings.yaml",
        "yaml",
        id="pyseq2500-yaml",
        marks=needs_pyseq2500,
    ),
    pytest.param(
        PYSEQ2500 / "default.toml", "toml", id="pyseq2500-toml", marks=needs_pyseq2500
    ),
]


def merged(text, fmt, package_data):
    """Package data with the overrides in a local file merged over it."""
    overrides = cs.load_overrides(text, fmt, package_data)
    return deep_merge(cs.plain_copy(overrides), cs.plain_copy(package_data))


def expected(overrides, package_data):
    return deep_merge(cs.plain_copy(overrides), cs.plain_copy(package_data))


def uncomment_all(text):
    """Uncomment every package line of a rendered file."""
    out = []
    for line in text.splitlines():
        if cs.HEADER_RE.match(line) or line == cs.HELP_LINE:
            continue
        out.append(line[1:] if cs._is_package_line(line) else line)
    return "\n".join(out)


def nest(path, value):
    out = value
    for k in reversed(path):
        out = {k: out}
    return out


def changed(value):
    """A different value of a similar type."""
    if isinstance(value, bool):
        return not value
    if isinstance(value, (int, float)):
        return value + 1
    if isinstance(value, str):
        return value + "x"
    if isinstance(value, list):
        return value[:1] + ["new"]
    if value is None:
        return 1
    return {"new": 1}


def copy_resource(resource, tmp_path):
    package = tmp_path / "package" / Path(str(resource)).name
    package.parent.mkdir(exist_ok=True)
    package.write_bytes(resource.read_bytes())
    return package


# --- rendering ---------------------------------------------------------------


@pytest.mark.parametrize("resource, fmt", RESOURCES)
def test_render_without_overrides(resource, fmt):
    text = resource.read_text()
    package_data = cs.parse_text(text, fmt)
    rendered = cs.render(text, fmt, "pkg")

    header = cs.parse_header(rendered)
    assert header.package == "pkg"
    assert header.sha256 == cs.package_hash(resource.read_bytes())
    # Every line is a comment, so nothing overrides the package
    assert all(line == "" or line.startswith("#") for line in rendered.splitlines())
    assert cs.parse_text(rendered, fmt) == {}
    # Uncommenting every line gives back the package
    assert cs.parse_text(uncomment_all(rendered), fmt) == package_data
    assert uncomment_all(rendered).splitlines() == [
        line.rstrip() for line in text.splitlines()
    ]


@pytest.mark.parametrize("resource, fmt", RESOURCES)
def test_render_each_leaf(resource, fmt):
    """Override every package value, one at a time and all together."""
    text = resource.read_text()
    package_data = cs.parse_text(text, fmt)
    everything: dict = {}
    for path, value in cs._flatten(package_data).items():
        overrides = nest(path, changed(value))
        rendered = cs.render(text, fmt, "pkg", overrides)
        assert merged(rendered, fmt, package_data) == expected(
            overrides, package_data
        ), cs._dotted(path)
        if path != ("name",):
            deep_merge(overrides, everything)
    rendered = cs.render(text, fmt, "pkg", everything)
    assert merged(rendered, fmt, package_data) == expected(everything, package_data)


def test_render_yaml_overrides():
    text = (CORE / "machine_settings.yaml").read_text()
    package_data = yaml.safe_load(text)
    overrides = {
        "Test": {
            "PumpA": {"com": {"baudrate": 4800}},  # nested leaf
            "PumpB": {"volume": {"units": "mL"}},  # under <<: *pump
            "B": {"inlet_port": {2: 5}},  # under B: *flowcell
        }
    }
    rendered = cs.render(text, "yaml", "pkg", overrides)
    assert cs.load_overrides(rendered, "yaml", package_data) == overrides
    assert merged(rendered, "yaml", package_data) == expected(overrides, package_data)

    lines = rendered.splitlines()
    # Override right below its commented default
    i = lines.index("      baudrate: 4800")
    assert lines[i - 1] == "#      baudrate: 9600"
    # Parents uncommented without anchors or aliases
    assert "  PumpA:" in lines
    assert "    com:" in lines
    assert "  B:" in lines
    assert lines[lines.index("  B:") - 1] == "#  B: *flowcell"
    # Merge lines stay commented
    assert "    <<: *pump" not in lines
    # A is not changed through the alias
    hw = _machine_config(
        package_data, cs.load_overrides(rendered, "yaml", package_data)
    )
    assert hw["B"]["inlet_port"][2] == 5
    assert hw["A"]["inlet_port"][2] == 2
    assert hw["PumpA"]["volume"]["units"] == "uL"


def test_render_toml_overrides():
    text = (CORE / "default.toml").read_text()
    package_data = tomlkit.parse(text).unwrap()
    overrides = {
        "pump": {"flow_rate": 5},
        "image": {"optics": {"power": {"red": 10}}},
        "logging": {"handlers": {"consoleHandler": {"level": "DEBUG"}}},
    }
    rendered = cs.render(text, "toml", "pkg", overrides)
    assert cs.load_overrides(rendered, "toml", package_data) == overrides
    lines = rendered.splitlines()
    assert "[pump]" in lines
    assert "flow_rate = 5" in lines
    assert "power.red = 10" in lines
    assert "[logging.handlers.consoleHandler]" in lines
    assert "[logging]" not in lines  # super tables stay commented


def test_render_toml_inline_table():
    text = "[reagents]\nr1 = 1\nr2 = {port = 2, flow_rate = 100}  # pump options\n"
    package_data = tomlkit.parse(text).unwrap()
    overrides = {"reagents": {"r2": {"port": 5}}}
    rendered = cs.render(text, "toml", "pkg", overrides)
    assert "r2 = {port = 5}" in rendered.splitlines()
    assert merged(rendered, "toml", package_data)["reagents"]["r2"] == {
        "port": 5,
        "flow_rate": 100,
    }


def test_render_machine_name():
    text = (CORE / "machine_settings.yaml").read_text()
    package_data = yaml.safe_load(text)
    overrides = {"name": "HiSeqX", "HiSeqX": {"PumpA": {"com": {"baudrate": 1}}}}
    rendered = cs.render(text, "yaml", "pkg", overrides)
    lines = rendered.splitlines()
    assert "name: HiSeqX" in lines
    assert "HiSeqX:" in lines
    assert "Test:" not in lines
    loaded = cs.load_overrides(rendered, "yaml", package_data)
    assert loaded == overrides
    hw = _machine_config(package_data, loaded)
    assert hw["name"] == "HiSeqX"
    assert hw["PumpA"]["com"]["baudrate"] == 1
    assert hw["PumpA"]["com"]["address"] == "KLOEHNAA"

    # Only the name changed, the section is still uncommented
    rendered = cs.render(text, "yaml", "pkg", {"name": "HiSeqX"})
    assert "HiSeqX:" in rendered.splitlines()
    assert cs.load_overrides(rendered, "yaml", package_data) == {"name": "HiSeqX"}


@needs_pyseq2500
def test_render_pyseq2500_overrides():
    text = (PYSEQ2500 / "machine_settings.yaml").read_text()
    package_data = yaml.safe_load(text)
    overrides = {
        "Test": {
            "Cameras": {0: {"name": "Cam0"}},  # int key
            "PumpB": {"steps": 24000},  # under <<: *pump
            "TiltMotor1": {"spum": 1.0},  # under TiltMotor1: *tiltstage
            "image": {"dark group": {558: [1, 2]}},  # key with a space, list
            "ChillerTemperatureController": {"com": {"address": "ARM9"}},
        }
    }
    rendered = cs.render(text, "yaml", "pyseq2500", overrides)
    assert cs.load_overrides(rendered, "yaml", package_data) == overrides
    lines = rendered.splitlines()
    i = lines.index("      address: ARM9")
    assert lines[i - 1].startswith("#      address: ARM9CHEMA")
    i = lines.index("  TiltMotor1:")
    assert lines[i - 1] == "#  TiltMotor1: *tiltstage"
    assert lines[i + 1] == "    spum: 1.0"


# --- reading local files -----------------------------------------------------


def test_none_parent_is_not_an_override():
    package_data = yaml.safe_load((CORE / "machine_settings.yaml").read_text())
    assert cs.load_overrides("Test:\n  PumpA:\n    com:\n", "yaml", package_data) == {}
    assert cs.load_overrides("# only comments\n", "yaml", package_data) == {}


def test_reordered_file_loads_the_same():
    text = (CORE / "default.toml").read_text()
    package_data = tomlkit.parse(text).unwrap()
    in_order = '[experiment]\nname = "x"\n\n[pump]\nflow_rate = 5\n'
    reordered = '[pump]\nflow_rate = 5\n\n[experiment]\nname = "x"\n'
    assert cs.load_overrides(in_order, "toml", package_data) == cs.load_overrides(
        reordered, "toml", package_data
    )


def test_find_overrides():
    package_data = {"a": 1, "b": {"c": 2, "d": [1, 2]}, "e": 3}
    local = {"a": 1, "b": {"c": 5, "d": [1, 2]}, "f": 6}
    assert cs.find_overrides(local, package_data) == {"b": {"c": 5}, "f": 6}
    assert cs.unknown_paths({"b": {"c": 5}, "f": 6}, package_data) == [("f",)]


# --- sync --------------------------------------------------------------------


@pytest.mark.parametrize("resource, fmt", RESOURCES)
def test_sync_new_install(resource, fmt, tmp_path):
    local = tmp_path / "config" / Path(str(resource)).name
    result = cs.sync(local, resource, fmt, "pkg")
    assert result.written and result.overrides == {}
    text = local.read_text()
    assert text.startswith("# pyseq-managed package=pkg sha256=")
    assert cs.parse_text(text, fmt) == {}
    assert not (local.parent / "backups").exists()

    # Same package: not rewritten
    mtime = local.stat().st_mtime_ns
    result = cs.sync(local, resource, fmt, "pkg")
    assert not result.written
    assert local.stat().st_mtime_ns == mtime
    assert local.read_text() == text
    assert not (local.parent / "backups").exists()


def test_sync_migrates_full_copy(tmp_path):
    resource = CORE / "default.toml"
    text = resource.read_text()
    old = text.replace(
        "waste_flow_rate = 12000", "# keep waste slow\nwaste_flow_rate = 9000"
    )
    assert old != text
    local = tmp_path / "default.toml"
    local.write_text(old)

    result = cs.sync(local, resource, "toml", "pyseq_core")
    assert result.written
    assert result.overrides == {"pump": {"waste_flow_rate": 9000}}
    assert result.backup.read_text() == old
    assert result.backup.parent == tmp_path / "backups"
    assert any("waste_flow_rate = 9000" in m for _, m in result.messages)

    new = local.read_text()
    assert cs.parse_header(new).package == "pyseq_core"
    assert cs.parse_text(new, "toml") == {"pump": {"waste_flow_rate": 9000}}
    lines = new.splitlines()
    i = lines.index("# keep waste slow")
    assert lines[i + 1].startswith("#waste_flow_rate = 12000")
    assert lines[i + 2].startswith("waste_flow_rate = 9000")
    # Inline comment kept
    assert lines[i + 2].endswith("# uL/min")


def test_sync_migrates_full_yaml_copy(tmp_path):
    resource = CORE / "machine_settings.yaml"
    text = resource.read_text()
    old = text.replace("address: KLOEHNBA", "address: NEWPUMP")
    local = tmp_path / "machine_settings.yaml"
    local.write_text(old)
    package_data = yaml.safe_load(text)

    result = cs.sync(local, resource, "yaml", "pyseq_core")
    assert result.written
    assert result.overrides == {"Test": {"PumpB": {"com": {"address": "NEWPUMP"}}}}
    assert merged(local.read_text(), "yaml", package_data) == yaml.safe_load(old)


@pytest.mark.parametrize("fmt", ["yaml", "toml"])
def test_sync_package_update(fmt, tmp_path):
    name = "machine_settings.yaml" if fmt == "yaml" else "default.toml"
    package = copy_resource(CORE / name, tmp_path)
    local = tmp_path / name
    cs.sync(local, package, fmt, "pyseq_core")

    # User uncomments lines by hand
    text = local.read_text()
    if fmt == "yaml":
        edits = [
            ("#Test:\n", "#Test:\nTest:\n"),
            ("#  PumpA: &pump\n", "  PumpA: &pump\n"),
            ("#    com: &com\n", "    com: &com\n"),
            ("#      baudrate: 9600\n", "      baudrate: 4800  # slow board\n"),
        ]
        old, new = "max_val: 10000 #uL/min", "max_val: 12000 #uL/min"
        changed_path = "Test.PumpA.flow_rate.max_val: 10000 -> 12000"
    else:
        edits = [
            ("#[pump]\n", "[pump]\n"),
            ("\n#flow_rate = 0 ", "\nflow_rate = 5 "),
        ]
        old, new = "pause_time = 1 ", "pause_time = 2 "
        changed_path = "pump.pause_time: 1 -> 2"
    for a, b in edits:
        assert a in text
        text = text.replace(a, b, 1)
    local.write_text(text)
    overrides = cs.load_overrides(text, fmt, cs.parse_text(package.read_text(), fmt))
    assert overrides

    # Package changes a value the user did not override
    package.write_text(package.read_text().replace(old, new))
    package_data = cs.parse_text(package.read_text(), fmt)
    result = cs.sync(local, package, fmt, "pyseq_core")
    assert result.written
    assert result.backup.read_text() == text
    assert result.overrides == overrides
    new_text = local.read_text()
    assert cs.parse_header(new_text).sha256 == cs.package_hash(package.read_bytes())
    assert merged(new_text, fmt, package_data) == expected(overrides, package_data)
    assert any(changed_path in m for _, m in result.messages)
    if fmt == "yaml":
        hw = _machine_config(package_data, result.overrides)
        assert hw["PumpA"]["flow_rate"]["max_val"] == 12000
        assert hw["PumpA"]["com"]["baudrate"] == 4800
        assert "      baudrate: 4800  # slow board" in new_text.splitlines()
    else:
        assert "pause_time = 2" in new_text
        assert "flow_rate = 5" in new_text

    # Regenerating again changes nothing
    package.write_text(package.read_text() + "\n")
    cs.sync(local, package, fmt, "pyseq_core")
    assert cs.load_overrides(local.read_text(), fmt, package_data) == overrides


def test_sync_order_and_notes(tmp_path):
    package = copy_resource(CORE / "default.toml", tmp_path)
    local = tmp_path / "default.toml"
    local.write_text(
        "# pyseq-managed package=pyseq_core sha256=00  (old)\n"
        "# note about pump\n"
        "[pump]\n"
        "flow_rate = 5\n"
        "\n"
        "[experiment]\n"
        "# note about name\n"
        'name = "x"  # my experiment\n'
        "# note about removed key\n"
        "removed_key = 1\n"
        "# note about removed default\n"
        "#gone = 1\n"
        "#output_path = '.'\n"
    )
    result = cs.sync(local, package, "toml", "pyseq_core")
    assert result.written
    assert result.overrides == {
        "pump": {"flow_rate": 5},
        "experiment": {"name": "x", "removed_key": 1},
    }
    warnings = [m for level, m in result.messages if level == logging.WARNING]
    assert any("experiment.removed_key" in m for m in warnings)

    lines = local.read_text().splitlines()
    # Overrides in package order, under their defaults
    name = lines.index('name = "x"  # my experiment')
    flow = lines.index("flow_rate = 5")
    assert name < flow
    assert lines[name - 1].startswith('#name = ""')
    # Notes above the same key
    assert lines[name - 2] == "# note about name"
    assert lines[lines.index("#[pump]") - 1] == "# note about pump"
    # Unknown key and notes of removed keys in the not in package block
    removed = lines.index("removed_key = 1")
    assert lines[removed - 1] == "# note about removed key"
    assert cs.MARKER in lines[removed - 3 : removed]
    gone = lines.index("# note about removed default")
    assert cs.MARKER in lines[:gone]
    assert lines.count("# note about pump") == 1
    # Notes stay put when regenerated again
    package.write_text(package.read_text() + "\n")
    cs.sync(local, package, "toml", "pyseq_core")
    again = local.read_text().splitlines()
    assert again.count("# note about name") == 1
    assert again.count("# note about removed default") == 1
    assert again[again.index('name = "x"  # my experiment') - 2] == "# note about name"


def test_sync_yaml_notes(tmp_path):
    package = copy_resource(CORE / "machine_settings.yaml", tmp_path)
    local = tmp_path / "machine_settings.yaml"
    overrides = {"Test": {"XStage": {"spum": 2}}}
    text = cs.render(package.read_text(), "yaml", "pyseq_core", overrides)
    text = text.replace(
        "#    spum: 1\n    spum: 2", "    # new stage\n#    spum: 1\n    spum: 2"
    )
    assert "# new stage" in text
    text = text.replace("sha256=", "sha256=00", 1)
    local.write_text(text)
    cs.sync(local, package, "yaml", "pyseq_core")
    lines = local.read_text().splitlines()
    i = lines.index("    spum: 2")
    assert lines[i - 2 : i] == ["    # new stage", "#    spum: 1"]


def test_sync_unknown_key(tmp_path):
    package = CORE / "machine_settings.yaml"
    package_data = yaml.safe_load(package.read_text())
    local = tmp_path / "machine_settings.yaml"
    overrides = {"Test": {"PumpA": {"typo": 3, "com": {"baudrate": 1}}, "Other": 1}}
    text = cs.render(package.read_text(), "yaml", "pyseq_core", overrides)
    local.write_text(text)
    result = cs.sync(local, package, "yaml", "pyseq_core")
    assert not result.written  # hash is current
    assert result.overrides == overrides
    warnings = [m for level, m in result.messages if level == logging.WARNING]
    assert any("Test.PumpA.typo" in m for m in warnings)
    assert any("Test.Other" in m for m in warnings)
    assert text.count(cs.MARKER) == 2
    # Typo did not replace the rest of PumpA
    hw = _machine_config(package_data, result.overrides)
    assert hw["PumpA"]["typo"] == 3
    assert hw["PumpA"]["com"] == {"baudrate": 1, "timeout": 1, "address": "KLOEHNAA"}


def test_sync_other_package(tmp_path):
    local = tmp_path / "default.toml"
    text = cs.render((CORE / "default.toml").read_text(), "toml", "pyseq2500")
    text = text.replace("sha256=", "sha256=00", 1)
    local.write_text(text)
    result = cs.sync(local, CORE / "default.toml", "toml", "pyseq_core")
    assert not result.written
    assert local.read_text() == text
    assert any(
        level == logging.WARNING and "pyseq2500" in m for level, m in result.messages
    )


def test_sync_keeps_file_if_render_fails(tmp_path, monkeypatch):
    local = tmp_path / "default.toml"
    old = (CORE / "default.toml").read_text().replace("nz = 1", "nz = 3")
    local.write_text(old)
    monkeypatch.setattr(cs, "render", lambda *args, **kwargs: "")
    result = cs.sync(local, CORE / "default.toml", "toml", "pyseq_core")
    assert not result.written
    assert local.read_text() == old
    assert result.overrides == {"image": {"nz": 3}}
    assert any(level == logging.WARNING for level, _ in result.messages)


def test_read_overrides_does_not_write(tmp_path):
    local = tmp_path / "default.toml"
    assert cs.read_overrides(local, CORE / "default.toml", "toml") == {}
    assert not local.exists()


def test_emit(caplog):
    with caplog.at_level(logging.DEBUG, logger="PySeq"):
        cs.emit([(logging.WARNING, "sync warning")])
    assert "sync warning" in caplog.text
