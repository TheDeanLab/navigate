"""Instrument editor round trips with typed device identities and no hardware IO."""

from types import SimpleNamespace
import os
import stat
from unittest.mock import MagicMock
import tkinter as tk
import pytest
import yaml

from navigate.controller.configurator import Configurator
from navigate.controller.sub_controllers.slab_instrument import (
    SlabInstrumentEditor,
    edit_profile_field,
    profile_fields,
)
from navigate.config.preload import PreloadReport
from navigate.config.slab_instrument import SlabInstrument
from navigate.config.preload_rules.configuration import validate_slab_instruments
from test.model.slab_instrument_helpers import instrument


def test_identity_edit_preserves_leading_zeroes_and_types():
    data = instrument().to_dict()
    result = edit_profile_field(data, ("camera", "serial_number"), "000003")
    assert result["camera"]["serial_number"] == "000003"
    assert data["camera"]["serial_number"] == "000473"
    with pytest.raises(ValueError):
        edit_profile_field(data, ("motion", "max_frames"), "not a number")
    result = edit_profile_field(data, ("camera", "shape"), "[512, 1024]")
    assert result["camera"]["shape"] == [512, 1024]
    fields = dict(profile_fields(data))
    assert ("daq", "program", "pulses", 0, "line") in fields


def test_configurator_preserves_profile_on_device_save():
    c = Configurator.__new__(Configurator)
    c.store_visible_microscope_devices = lambda: None
    c.microscope_buttons = {"Scope": object()}
    c.microscope_devices = {"Scope": []}
    c.slab_profiles = {"Scope": instrument().to_dict()}
    c.slab_pair_profiles = {}
    c.slab_optics = {}
    assert (
        c.build_configuration()["microscopes"]["Scope"]["continuous_slab"]
        == instrument().to_dict()
    )
    c.slab_profiles["Scope"]["motion"]["max_height_span_um"] = 3000
    with pytest.raises(ValueError, match="2 mm"):
        c.build_configuration()


def test_editor_can_add_operating_points_axis_limits_and_toggle_native():
    data = instrument().to_dict()
    disabled = edit_profile_field(data, ("native",), "null")
    assert SlabInstrument.from_dict(disabled).to_dict()["native"] is None
    enabled = edit_profile_field(disabled, ("native",), yaml.safe_dump(data["native"]))
    assert enabled == data
    fields = dict(profile_fields(data))
    assert ("timing", "operating_points") in fields
    assert ("motion", "axis_max_span_um") in fields
    points = data["timing"]["operating_points"] + [
        dict(data["timing"]["operating_points"][0], spacing_um=2.8, speed_um_s=27.5)
    ]
    edited = edit_profile_field(
        data, ("timing", "operating_points"), yaml.safe_dump(points)
    )
    edited = edit_profile_field(
        edited, ("motion", "axis_max_span_um"), "{Z: 2000, W: 500}"
    )
    validated = SlabInstrument.from_dict(edited).to_dict()
    assert len(validated["timing"]["operating_points"]) == 2
    assert validated["motion"]["axis_max_span_um"]["W"] == 500
    assert data == instrument().to_dict()


@pytest.mark.skipif(os.name != "posix", reason="POSIX file permissions")
def test_atomic_configuration_save_preserves_shared_read_permissions(
    tmp_path, monkeypatch
):
    path = tmp_path / "configuration.yaml"
    path.write_text("previous: configuration\n")
    path.chmod(0o644)
    c = Configurator.__new__(Configurator)
    c.root = MagicMock()
    c.last_configuration_path = path
    for name in (
        "invalid_stage_position_calibrations",
        "required_settings_missing_values",
        "invalid_zoom_pixel_sizes",
        "duplicate_laser_wavelengths",
        "duplicate_filter_wheel_numbers",
    ):
        setattr(c, name, lambda: [])
    c.build_configuration = lambda: {
        "microscopes": {"Scope": {"continuous_slab": instrument().to_dict()}}
    }
    monkeypatch.setattr(
        "navigate.controller.configurator.filedialog.asksaveasfilename",
        lambda **_: str(path),
    )
    monkeypatch.setattr(
        "navigate.controller.configurator.messagebox.showinfo", lambda *a, **kw: None
    )
    c.save_configuration()
    assert stat.S_IMODE(path.stat().st_mode) == 0o644
    assert yaml.safe_load(path.read_text()) == c.build_configuration()
    assert not list(tmp_path.glob(".navigate-config-*"))


def test_invalid_loaded_profile_preserves_unsaved_configuration(tmp_path, monkeypatch):
    data = instrument().to_dict()
    del data["stage"]["axes"]["height"]
    path = tmp_path / "invalid.yaml"
    path.write_text(yaml.safe_dump({"microscopes": {"Bad": {"continuous_slab": data}}}))
    c = Configurator.__new__(Configurator)
    c.root = MagicMock()
    c.slab_profiles = {"Unsaved": instrument().to_dict()}
    c.clear_loaded_configuration = MagicMock()
    monkeypatch.setattr(
        "navigate.controller.configurator.filedialog.askopenfilename",
        lambda **_: str(path),
    )
    error = MagicMock()
    monkeypatch.setattr("navigate.controller.configurator.messagebox.showerror", error)
    c.load_configuration()
    error.assert_called_once()
    c.clear_loaded_configuration.assert_not_called()
    assert c.slab_profiles == {"Unsaved": instrument().to_dict()}


def test_preload_validates_only_explicit_profiles_without_repairing_them():
    invalid = instrument().to_dict()
    del invalid["stage"]["axes"]["height"]
    config = {
        "configuration": {
            "microscopes": {
                "Old": {},
                "Valid": {"continuous_slab": instrument().to_dict()},
                "Invalid": {"continuous_slab": invalid},
            }
        }
    }
    report = PreloadReport()
    validate_slab_instruments(SimpleNamespace(configuration=config, report=report))
    assert len(report.fatal_issues) == 1
    assert "Invalid.continuous_slab" in report.fatal_issues[0].path
    assert "continuous_slab" not in config["configuration"]["microscopes"]["Old"]
    assert "height" not in invalid["stage"]["axes"]


def test_real_editor_validates_and_commits_independent_draft(tk_root: tk.Tk):
    previous_grab = tk_root.grab_current()
    saved = []
    editor = None
    try:
        editor = SlabInstrumentEditor(tk_root, instrument().to_dict(), saved.append)
        tk_root.update()
        selected = next(
            i for i, (p, _) in editor.fields.items() if p == ("profile_id",)
        )
        editor.tree.selection_set(selected)
        editor.select()
        editor.value.set("edited-profile")
        editor.apply_field()
        assert editor.validate() is not None
        assert "Native row SYNC" in editor.report.get("1.0", "end")
        editor.commit()
        assert saved[0]["profile_id"] == "edited-profile"
        assert instrument().to_dict()["profile_id"] != "edited-profile"
    finally:
        if editor is not None and editor.window.winfo_exists():
            editor.window.destroy()
        if previous_grab is not None and previous_grab.winfo_exists():
            previous_grab.grab_set()
