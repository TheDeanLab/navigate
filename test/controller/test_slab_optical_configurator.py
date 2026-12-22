"""Microscope optical presets survive the hardware configuration editor."""

from copy import deepcopy
from unittest.mock import MagicMock

import pytest
import yaml

from navigate.controller.configurator import Configurator
from test.config.test_slab_optical_preload import nominal_optics


def editor() -> Configurator:
    """Construct offline editor state without a Tk window or hardware."""
    value = Configurator.__new__(Configurator)
    value.root = MagicMock()
    value.view = MagicMock()
    value.slab_profiles = {}
    value.slab_pair_profiles = {}
    value.slab_optics = {}
    value.microscope_buttons = {"Scope": MagicMock(), "Other": MagicMock()}
    value.microscope_devices = {"Scope": [], "Other": []}
    value.context_microscope_name = "Scope"
    value.displayed_microscope_name = "Scope"
    value.selected_microscope = MagicMock()
    value.selected_microscope.get.return_value = "Scope"
    value.store_visible_microscope_devices = MagicMock()
    value.load_device_from_configuration = MagicMock()
    value.show_selected_microscope_devices = MagicMock()
    value.clear_tree = MagicMock()
    value.render_device_info = MagicMock()
    value.add_microscope = MagicMock()
    value.stage_axis_setting_names = set()
    for name in (
        "device_data",
        "device_settings",
        "value_variables",
        "collection_rows",
    ):
        setattr(value, name, {})
    return value


def test_import_export_preserves_optics_without_treating_them_as_device():
    value = editor()
    optics = nominal_optics()
    value.load_microscope_devices("Scope", {"slab_optical_geometry": optics})
    value.load_device_from_configuration.assert_not_called()
    assert value.build_configuration()["microscopes"]["Scope"] == {
        "slab_optical_geometry": optics
    }
    optics["views"][0]["angle_xz_deg"] = -45
    assert value.slab_optics["Scope"]["views"][0]["angle_xz_deg"] == 135
    assert (
        "slab_optical_geometry"
        not in value.build_configuration()["microscopes"]["Other"]
    )


def test_rename_and_delete_move_only_the_target_microscopes_optics():
    value = editor()
    optics = nominal_optics()
    value.slab_optics = {"Scope": deepcopy(optics), "Other": deepcopy(optics)}
    value.rename_dialog = MagicMock()
    value.rename_dialog.name_var.get.return_value = "Renamed"
    value.confirm_microscope_rename()
    assert value.slab_optics == {"Renamed": optics, "Other": optics}
    value.context_microscope_name = "Renamed"
    value.selected_microscope.get.return_value = "Renamed"
    value.delete_microscope()
    assert value.slab_optics == {"Other": optics}
    assert set(value.build_configuration()["microscopes"]) == {"Other"}


@pytest.mark.parametrize("method", ["clear_loaded_configuration", "new_configuration"])
def test_reset_clears_optical_presets(method, monkeypatch):
    value = editor()
    value.slab_optics["Scope"] = nominal_optics()
    monkeypatch.setattr(
        "navigate.controller.configurator.messagebox.askyesno", lambda *a, **kw: True
    )
    getattr(value, method)()
    assert value.slab_optics == {}


def test_invalid_optics_load_preserves_unsaved_editor(tmp_path, monkeypatch):
    value = editor()
    value.slab_optics["Scope"] = nominal_optics()
    value.clear_loaded_configuration = MagicMock()
    path = tmp_path / "invalid.yaml"
    path.write_text(
        yaml.safe_dump({"microscopes": {"Bad": {"slab_optical_geometry": {}}}})
    )
    monkeypatch.setattr(
        "navigate.controller.configurator.filedialog.askopenfilename",
        lambda **kw: str(path),
    )
    error = MagicMock()
    monkeypatch.setattr("navigate.controller.configurator.messagebox.showerror", error)
    value.load_configuration()
    error.assert_called_once()
    value.clear_loaded_configuration.assert_not_called()
    assert value.slab_optics == {"Scope": nominal_optics()}


def test_export_rejects_invalid_optics_instead_of_dropping_them():
    value = editor()
    value.slab_optics["Scope"] = {}
    with pytest.raises(ValueError, match="Optical geometry"):
        value.build_configuration()


def test_pair_roundtrip_rename_and_removal_preserve_single_profile() -> None:
    from importlib.resources import files

    value = editor()
    config = {
        key: yaml.safe_load(
            files("navigate.config")
            .joinpath(f"slab_instrument_{name}.yml")
            .read_bytes()
        )
        for key, name in (
            ("continuous_slab", "example"),
            ("continuous_slab_pair", "quest_pair"),
        )
    }
    value.load_microscope_devices("Scope", deepcopy(config))
    value.load_device_from_configuration.assert_not_called()
    assert value.build_configuration()["microscopes"]["Scope"] == config
    value.rename_dialog = MagicMock()
    value.rename_dialog.name_var.get.return_value = "Renamed"
    value.confirm_microscope_rename()
    assert value.build_configuration()["microscopes"]["Renamed"] == config
    value.context_microscope_name = "Renamed"
    value.delete_microscope()
    assert value.slab_pair_profiles == {}
