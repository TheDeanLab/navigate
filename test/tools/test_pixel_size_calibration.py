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


@pytest.mark.parametrize(
    "zoom",
    [
        {"position": {"1x": 0, "2x": 100}},
        {"position": {"1x": 0, "2x": 100}, "pixel_size": {"2x": 0.5}},
        {"position": {"1x": 0}, "pixel_size": None},
    ],
)
def test_startup_defaulted_pixel_size_can_be_calibrated(calibration_file, zoom):
    path, config, measurement = calibration_file
    config["microscopes"]["scope"]["zoom"] = zoom
    config["microscopes"]["unrelated"] = {"camera": {"hardware": {"type": "Synthetic"}}}
    path.write_text(yaml.safe_dump(config))
    save_pixel_size_calibration(path, measurement)
    saved = yaml.safe_load(path.read_text())
    assert saved["microscopes"]["scope"]["zoom"]["pixel_size"]["1x"] == 0.42
    assert saved["microscopes"]["unrelated"] == config["microscopes"]["unrelated"]


@pytest.mark.parametrize("zoom", ["absent", None, {}, []])
def test_missing_zoom_can_save_startup_synthetic_position(calibration_file, zoom):
    from navigate.config.preload_rules.configuration import _synthetic_device_templates

    path, config, measurement = calibration_file
    config["microscopes"]["scope"] = {"camera": {"hardware": {"type": "Synthetic"}}}
    if zoom != "absent":
        config["microscopes"]["scope"]["zoom"] = zoom
    path.write_text(yaml.safe_dump(config))
    save_pixel_size_calibration(path, measurement)
    saved = yaml.safe_load(path.read_text())
    saved_zoom = saved["microscopes"]["scope"]["zoom"]
    expected = _synthetic_device_templates()["zoom"]
    expected["pixel_size"]["1x"] = 0.42
    saved_zoom.pop("pixel_size_calibration")
    assert saved_zoom == expected


def test_nonempty_zoom_without_positions_can_save_default_na(calibration_file):
    path, config, measurement = calibration_file
    config["microscopes"]["scope"]["zoom"] = {"hardware": {"type": "Synthetic"}}
    measurement["settings"]["zoom"] = "N/A"
    path.write_text(yaml.safe_dump(config))
    save_pixel_size_calibration(path, measurement)
    saved = yaml.safe_load(path.read_text())
    assert saved["microscopes"]["scope"]["zoom"]["pixel_size"]["N/A"] == 0.42


def test_preserves_bundled_configuration_comments_and_unmodified_text(calibration_file):
    from pathlib import Path

    path, _, measurement = calibration_file
    original = (
        Path(__file__).parents[2] / "src/navigate/config/configuration.yaml"
    ).read_text()
    path.write_text(original)
    measurement["settings"].update(microscope="Mesoscale", zoom="1x")
    save_pixel_size_calibration(path, measurement)
    saved = path.read_text()
    before, after = original.split("        1x: 6.38", 1)
    assert saved.startswith(before + "        1x: 0.42")
    # Exactly one scalar is replaced and one new provenance mapping is inserted.
    old_lines = original.replace("        1x: 6.38", "        1x: 0.42", 1).splitlines()
    saved_lines = iter(saved.splitlines())
    for line in old_lines:
        assert any(candidate == line for candidate in saved_lines), line
    original_comments = [line for line in original.splitlines() if "#" in line]
    assert len(original_comments) >= 33
    assert [line for line in saved.splitlines() if "#" in line] == original_comments
    assert after.split("    shutter:", 1)[1] in saved


@pytest.mark.parametrize("newline", ["\n", "\r\n"])
def test_preserves_full_loader_tags_comments_encoding_and_spacing(
    calibration_file, newline
):
    path, _, measurement = calibration_file
    original = "\ufeff" + newline.join(
        [
            "# hardware notes",
            "microscopes:",
            "  scope:",
            "    zoom:",
            "      position: { '1x':  0 } # quoted key",
            "      pixel_size: { '1x':  1.0, '2x': .5 } # preserve spacing",
            "      custom_tuple: !!python/tuple [1, 'two'] # startup-compatible tag",
            "other: 'untouched' # important note",
            "",
        ]
    )
    path.write_bytes(original.encode("utf-8"))
    save_pixel_size_calibration(path, measurement)
    saved = path.read_bytes().decode("utf-8")
    assert saved.startswith("\ufeff# hardware notes" + newline)
    assert "pixel_size: { '1x':  0.42, '2x': .5 } # preserve spacing" in saved
    assert "custom_tuple: !!python/tuple [1, 'two'] # startup-compatible tag" in saved
    assert saved.endswith("other: 'untouched' # important note" + newline)
    if newline == "\r\n":
        assert "\n" not in saved.replace("\r\n", "")
    config = yaml.load(saved, Loader=yaml.FullLoader)
    assert config["microscopes"]["scope"]["zoom"]["custom_tuple"] == (1, "two")


@pytest.mark.parametrize("alias_level", ["microscope", "zoom", "pixel_size"])
def test_changing_anchor_preserves_alias_values(calibration_file, alias_level):
    path, _, measurement = calibration_file
    if alias_level == "microscope":
        source = """microscopes:
  scope: &shared # preserve anchor comment
    zoom:
      pixel_size: {1x: 1.0}
      extra: !!python/tuple [1, 2]
  other: *shared # preserve alias comment
"""
    elif alias_level == "zoom":
        source = """microscopes:
  scope:
    zoom: &shared # preserve anchor comment
      pixel_size: {1x: 1.0}
      extra: !!python/tuple [1, 2]
  other:
    zoom: *shared # preserve alias comment
"""
    else:
        source = """microscopes:
  scope:
    zoom:
      pixel_size: &shared {1x: 1.0} # preserve anchor comment
  other:
    zoom:
      pixel_size: *shared # preserve alias comment
"""
    path.write_text(source)
    previous = yaml.load(source, Loader=yaml.FullLoader)
    save_pixel_size_calibration(path, measurement)
    saved_text = path.read_text()
    saved = yaml.load(saved_text, Loader=yaml.FullLoader)
    assert saved["microscopes"]["scope"]["zoom"]["pixel_size"]["1x"] == 0.42
    assert saved["microscopes"]["other"] == previous["microscopes"]["other"]
    assert "# preserve anchor comment" in saved_text
    assert "# preserve alias comment" in saved_text


def test_flow_mapping_insertion_preserves_other_text(calibration_file):
    path, _, measurement = calibration_file
    source = "microscopes: {scope: {zoom: {position: {1x: 0}}}} # notes\nother: 42\n"
    path.write_text(source)
    save_pixel_size_calibration(path, measurement)
    saved = path.read_text()
    assert saved.endswith("}}} # notes\nother: 42\n")
    assert (
        yaml.safe_load(saved)["microscopes"]["scope"]["zoom"]["pixel_size"]["1x"]
        == 0.42
    )


def test_yaml_merge_key_gets_independent_calibration(calibration_file):
    path, _, measurement = calibration_file
    source = """default_zoom: &shared
  pixel_size: {1x: 1.0} # original scale
microscopes:
  scope:
    zoom:
      <<: *shared # retain merge
  other:
    zoom: *shared
"""
    path.write_text(source)
    save_pixel_size_calibration(path, measurement)
    saved_text = path.read_text()
    saved = yaml.safe_load(saved_text)
    assert saved_text.startswith(source.split("microscopes:")[0])
    assert "      <<: *shared # retain merge\n" in saved_text
    assert saved["microscopes"]["scope"]["zoom"]["pixel_size"]["1x"] == 0.42
    assert saved["microscopes"]["other"]["zoom"]["pixel_size"]["1x"] == 1.0


def test_concurrent_edit_is_not_overwritten(calibration_file, monkeypatch):
    path, _, measurement = calibration_file
    original_read = type(path).read_bytes
    reads = 0

    def read_bytes(candidate):
        nonlocal reads
        if candidate == path:
            reads += 1
            if reads == 2:
                candidate.write_text("# independently edited\nother: 12\n")
        return original_read(candidate)

    monkeypatch.setattr(type(path), "read_bytes", read_bytes)
    with pytest.raises(RuntimeError, match="Configuration changed"):
        save_pixel_size_calibration(path, measurement)
    assert path.read_text() == "# independently edited\nother: 12\n"
    assert list(path.parent.iterdir()) == [path]


@pytest.mark.parametrize("trailer", [",", ", # keep trailing comment\n        "])
def test_flow_mapping_with_trailing_comma(calibration_file, trailer):
    path, _, measurement = calibration_file
    source = "microscopes: {scope: {zoom: {pixel_size: {1x: 1.0}" + trailer + "},},}\n"
    path.write_text(source)
    save_pixel_size_calibration(path, measurement)
    saved = path.read_text()
    assert (
        yaml.safe_load(saved)["microscopes"]["scope"]["zoom"]["pixel_size"]["1x"]
        == 0.42
    )
    if "#" in trailer:
        assert "# keep trailing comment" in saved


def test_typed_zoom_key_updates_existing_entry_without_duplicate(calibration_file):
    path, _, measurement = calibration_file
    source = "microscopes: {scope: {zoom: {position: {1: 0}, pixel_size: {1: 1.0}}}}\n"
    path.write_text(source)
    measurement["settings"]["zoom"] = 1
    save_pixel_size_calibration(path, measurement)
    saved = path.read_text()
    assert "pixel_size: {1: 0.42}" in saved
    assert yaml.safe_load(saved)["microscopes"]["scope"]["zoom"]["pixel_size"] == {
        1: 0.42
    }
