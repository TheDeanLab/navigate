"""Accepted optical calibration persists atomically to the chosen configuration."""

import copy

import pytest
import yaml

from navigate.tools.pixel_size_calibration import save_pixel_size_calibration


@pytest.fixture
def calibration_file(tmp_path):
    config = {
        "microscopes": {"scope": {"zoom": {"pixel_size": {"1x": 1.0, "2x": 0.5}}}},
        "other": {"value": 42},
    }
    path = tmp_path / "custom.yaml"
    path.write_text(yaml.safe_dump(config))
    measurement = {
        "settings": {"microscope": "scope", "zoom": "1x"},
        "binning": [2, 2],
        "result": {"pixel_size_um": 0.42, "acceptable": True},
    }
    return path, config, measurement


def test_updates_only_target_and_records_provenance(calibration_file):
    path, config, measurement = calibration_file
    provenance = save_pixel_size_calibration(path, measurement)
    saved = yaml.safe_load(path.read_text())
    expected = copy.deepcopy(config)
    expected["microscopes"]["scope"]["zoom"]["pixel_size"]["1x"] = 0.42
    expected["microscopes"]["scope"]["zoom"]["pixel_size_calibration"] = {
        "1x": provenance
    }
    assert saved == expected
    assert provenance["units"] == "um_per_unbinned_pixel"


def test_failed_atomic_replace_preserves_file(calibration_file, monkeypatch):
    path, _, measurement = calibration_file
    original = path.read_bytes()

    def fail(*args):
        raise PermissionError("read only")

    monkeypatch.setattr("navigate.tools.pixel_size_calibration.os.replace", fail)
    with pytest.raises(PermissionError):
        save_pixel_size_calibration(path, measurement)
    assert path.read_bytes() == original
    assert list(path.parent.iterdir()) == [path]


@pytest.mark.parametrize("value", [0, -1, float("nan"), float("inf")])
def test_invalid_size_never_overwrites_file(calibration_file, value):
    path, _, measurement = calibration_file
    original = path.read_bytes()
    measurement["result"]["pixel_size_um"] = value
    with pytest.raises(ValueError):
        save_pixel_size_calibration(path, measurement)
    assert path.read_bytes() == original


def test_failed_quality_gate_never_overwrites_file(calibration_file):
    path, _, measurement = calibration_file
    original = path.read_bytes()
    measurement["result"]["acceptable"] = False
    with pytest.raises(ValueError):
        save_pixel_size_calibration(path, measurement)
    assert path.read_bytes() == original


@pytest.mark.parametrize("chain", [False, True])
def test_inherited_target_gets_own_zoom_without_changing_parent(
    calibration_file, chain
):
    path, config, measurement = calibration_file
    parent = config["microscopes"].pop("scope")
    parent["zoom"]["position"] = {"1x": 0, "2x": 100}
    config["microscopes"] = {
        "Parent": parent,
        "Child (Parent)": {"camera": {"serial_number": "child-camera"}},
    }
    target_key, target_name = "Child (Parent)", "Child"
    if chain:
        config["microscopes"]["Grandchild (Child)"] = {"other": 12}
        target_key, target_name = "Grandchild (Child)", "Grandchild"
    measurement["settings"]["microscope"] = target_name
    path.write_text(yaml.safe_dump(config))
    provenance = save_pixel_size_calibration(path, measurement)
    saved = yaml.safe_load(path.read_text())
    target_zoom = copy.deepcopy(parent["zoom"])
    target_zoom["pixel_size"]["1x"] = 0.42
    target_zoom["pixel_size_calibration"] = {"1x": provenance}
    expected = copy.deepcopy(config)
    expected["microscopes"][target_key]["zoom"] = target_zoom
    assert saved == expected


@pytest.mark.parametrize("alias_whole_microscope", [False, True])
def test_yaml_aliases_do_not_change_another_microscope(
    calibration_file, alias_whole_microscope
):
    path, config, measurement = calibration_file
    target = config["microscopes"]["scope"]
    config["microscopes"]["other"] = (
        target if alias_whole_microscope else {"zoom": target["zoom"]}
    )
    original_other = copy.deepcopy(config["microscopes"]["other"])
    path.write_text(yaml.safe_dump(config))
    save_pixel_size_calibration(path, measurement)
    saved = yaml.safe_load(path.read_text())["microscopes"]
    assert saved["scope"]["zoom"]["pixel_size"]["1x"] == 0.42
    assert saved["other"] == original_other


@pytest.mark.parametrize("target_inherits", [False, True])
def test_parent_calibration_preserves_effective_descendant_zoom(
    calibration_file, target_inherits
):
    path, config, measurement = calibration_file
    original_zoom = copy.deepcopy(config["microscopes"]["scope"]["zoom"])
    target_key = "scope"
    if target_inherits:
        config["microscopes"]["ancestor"] = config["microscopes"].pop("scope")
        target_key = "scope (ancestor)"
        config["microscopes"][target_key] = {"other": 4}
    config["microscopes"].update(
        {
            "child (scope)": {"other": 1},
            "grandchild (child)": {"other": 2},
            "override (scope)": {"zoom": {"pixel_size": {"1x": 0.1}}},
            "override-child (override)": {"other": 3},
            "unrelated": {"zoom": {"pixel_size": {"1x": 0.7}}},
        }
    )
    path.write_text(yaml.safe_dump(config))
    provenance = save_pixel_size_calibration(path, measurement)
    expected = copy.deepcopy(config)
    calibrated_zoom = copy.deepcopy(original_zoom)
    calibrated_zoom["pixel_size"]["1x"] = 0.42
    calibrated_zoom["pixel_size_calibration"] = {"1x": provenance}
    expected["microscopes"][target_key]["zoom"] = calibrated_zoom
    for child in ("child (scope)", "grandchild (child)"):
        expected["microscopes"][child]["zoom"] = original_zoom
    assert yaml.safe_load(path.read_text()) == expected


@pytest.mark.parametrize("problem", ["target", "zoom", "parent", "cycle", "ambiguous"])
def test_unresolvable_target_never_changes_file(calibration_file, problem):
    path, config, measurement = calibration_file
    if problem == "target":
        measurement["settings"]["microscope"] = "missing"
    elif problem == "zoom":
        # Defining a local zoom device suppresses inheritance of every parent zoom.
        config["microscopes"]["child (scope)"] = {"zoom": {"pixel_size": {"2x": 1}}}
        measurement["settings"]["microscope"] = "child"
    elif problem == "parent":
        config["microscopes"] = {"scope (missing)": {}}
    elif problem == "cycle":
        config["microscopes"] = {"scope (parent)": {}, "parent (scope)": {}}
    else:
        config["microscopes"]["scope (parent)"] = {}
    path.write_text(yaml.safe_dump(config))
    original = path.read_bytes()
    with pytest.raises(ValueError):
        save_pixel_size_calibration(path, measurement)
    assert path.read_bytes() == original
