import os
from multiprocessing import Manager
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
import yaml

from navigate.config.config import get_navigate_path
from navigate.controller.sub_controllers.stages_advanced import (
    AdvancedStageParametersController,
)
from navigate.view.popups.stages_advanced_popup import AdvancedStageParametersPopup


def test_long_travel_stage_limit_update_and_save(tk_root, tmp_path) -> None:
    """Typed and measured coordinates retain fractions through a YAML save."""
    stage = {"f_min": -100000, "f_max": 100000}
    config = {
        "configuration": {"microscopes": {"scope": {"stage": stage}}},
        "gui": {"stage_limits": {"min": -450000, "max": 550000}},
    }
    controller = AdvancedStageParametersController.__new__(
        AdvancedStageParametersController
    )
    view = controller.view = AdvancedStageParametersPopup(tk_root)
    path = tmp_path / "configuration.yaml"
    parent = controller.parent_controller = SimpleNamespace(
        manager=SimpleNamespace(dict=dict, list=list),
        configuration=config,
        configuration_path=str(path),
        configuration_controller=MagicMock(microscope_name="scope"),
        stage_controller=SimpleNamespace(stage_limits=True),
        execute=MagicMock(),
    )
    controller.local_config_controller = MagicMock(
        microscope_config={"stage": stage},
        stage_axes=["f"],
        stage_flip_flags={},
        stage_offsets={},
        stage_home_position={},
    )
    controller.local_config_controller.get_stage_position_limits.side_effect = [
        {"f": -100000},
        {"f": 100000},
    ]
    try:
        view.microscope.set("scope")
        controller.update_microscope(in_initialization=True)
        entry = view.spinboxes["f_min"]
        assert entry.cget("from") == -450000
        assert entry.cget("to") == 550000
        assert stage == {"f_min": -100000, "f_max": 100000}
        entry.delete(0, "end")
        entry.insert(0, "-250000.5")
        controller.update_spinboxes("f_min")
        assert stage["f_min"] == -100000
        view.save_button.invoke()
        assert stage["f_min"] == -250000.5
        parent.execute.side_effect = lambda *args: setattr(
            controller, "positions", {"f_pos": -320000.25}
        )
        view.buttons["f_min"].invoke()
        assert float(entry.get()) == -320000.25
        assert stage["f_min"] == -250000.5
        view.save_button.invoke()
        saved = yaml.safe_load(path.read_text())["microscopes"]["scope"]["stage"]
        assert saved == {"f_min": -320000.25, "f_max": 100000}
        parent.execute.side_effect = lambda *args: setattr(
            controller, "positions", {"f_pos": -500000}
        )
        view.buttons["f_min"].invoke()
        assert float(entry.get()) == -500000
        assert entry.refresh_validation()
        assert stage["f_min"] == -320000.25
        view.reset_limits_button.invoke()
        assert float(entry.get()) == stage["f_min"] == -320000.25
    finally:
        view.popup.destroy()


@pytest.mark.parametrize("qualification", ["nominal", "measured"])
def test_stage_save_reload_preserves_optical_metadata_and_preload(
    tmp_path, qualification
):
    from navigate.config.config import update_config_dict
    from navigate.config.preload import PreloadReport, _run_rules
    from navigate.tools.file_functions import load_yaml_file
    from navigate.tools.slab_optical_geometry import (
        OpticalGeometryDocument,
        geometry_fingerprint,
    )
    from test.config.test_slab_optical_preload import nominal_optics, optical_rule

    optics = nominal_optics()
    view = optics["views"][0]
    view["qualification"].update(status=qualification, date="2026-12-12")
    if qualification == "measured":
        view["qualification"].update(
            method="Bead calibration",
            evidence="beads.json",
            rms_error_um=0.25,
            geometry_fingerprint=geometry_fingerprint(view),
        )
    before = OpticalGeometryDocument.from_dict(optics)
    path = tmp_path / "configuration.yaml"
    with Manager() as manager:
        configuration = manager.dict()
        update_config_dict(
            manager,
            configuration,
            "configuration",
            {
                "microscopes": {
                    "scope": {
                        "stage": {"x_min": -100.5, "x_max": 100.5},
                        "slab_optical_geometry": optics,
                    }
                }
            },
        )
        controller = AdvancedStageParametersController.__new__(
            AdvancedStageParametersController
        )
        controller.parent_controller = SimpleNamespace(
            manager=manager,
            configuration=configuration,
            configuration_path=str(path),
            configuration_controller=SimpleNamespace(update_configuration=MagicMock()),
            execute=MagicMock(),
        )
        controller.view = SimpleNamespace(spinboxes={})
        controller.current_microscope = "scope"
        controller.stage_dict = {"x_min": -123.4, "x_max": 234.5}
        for _ in range(2):
            controller.save_stage_parameters()
            loaded = load_yaml_file(str(path))
            microscope = loaded["microscopes"]["scope"]
            assert microscope["stage"] == controller.stage_dict
            assert microscope["slab_optical_geometry"] == optics
            assert (
                OpticalGeometryDocument.from_dict(
                    microscope["slab_optical_geometry"]
                ).fingerprint
                == before.fingerprint
            )
            report = PreloadReport()
            _run_rules(
                SimpleNamespace(configuration={"configuration": loaded}, report=report),
                [optical_rule()],
            )
            assert not report.issues
            update_config_dict(manager, configuration, "configuration", loaded)
        controller.parent_controller.execute.assert_called_with(
            "update_stage_limits", "scope"
        )


def test_unsaved_limit_edit_does_not_change_autofocus_bounds(
    dummy_controller, monkeypatch
):
    controller = AdvancedStageParametersController.__new__(
        AdvancedStageParametersController
    )
    microscope_name = dummy_controller.configuration["experiment"]["MicroscopeState"][
        "microscope_name"
    ]
    refresh_bounds = MagicMock()
    monkeypatch.setattr(
        dummy_controller,
        "_refresh_autofocus_bounds",
        refresh_bounds,
        raising=False,
    )
    stage_configuration = dummy_controller.configuration["configuration"][
        "microscopes"
    ][microscope_name]["stage"]
    original = stage_configuration["f_max"]
    controller.parent_controller = dummy_controller
    controller.current_microscope = microscope_name
    controller.stage_dict = {}
    controller.view = SimpleNamespace(
        spinboxes={"f_max": MagicMock(get=MagicMock(return_value="1234.5"))}
    )

    controller.update_spinboxes("f_max")

    assert "f_max" not in controller.stage_dict
    assert stage_configuration["f_max"] == original
    refresh_bounds.assert_not_called()


def test_save_stage_parameters_writes_to_parent_configuration_path(
    dummy_controller, monkeypatch
):
    controller = AdvancedStageParametersController.__new__(
        AdvancedStageParametersController
    )
    microscope_name = dummy_controller.configuration["experiment"]["MicroscopeState"][
        "microscope_name"
    ]
    legacy_configuration_path = os.path.join(
        get_navigate_path(), "config", "configuration.yaml"
    )
    configuration_path = "/tmp/custom-configuration.yml"
    update_configuration = MagicMock()
    execute = MagicMock()
    monkeypatch.setattr(
        dummy_controller, "configuration_path", configuration_path, raising=False
    )
    monkeypatch.setattr(
        dummy_controller.configuration_controller,
        "update_configuration",
        update_configuration,
    )
    monkeypatch.setattr(dummy_controller, "execute", execute)
    assert dummy_controller.configuration_path != legacy_configuration_path

    controller.parent_controller = dummy_controller
    controller.current_microscope = microscope_name
    controller.view = SimpleNamespace(spinboxes={})
    controller.stage_dict = dummy_controller.configuration["configuration"][
        "microscopes"
    ][microscope_name]["stage"].copy()

    with (
        patch(
            "navigate.controller.sub_controllers.stages_advanced.update_config_dict"
        ) as mock_update_config_dict,
        patch(
            "navigate.controller.sub_controllers.stages_advanced.write_to_yaml"
        ) as mock_write_to_yaml,
    ):
        controller.save_stage_parameters()

    mock_update_config_dict.assert_called_once()
    mock_write_to_yaml.assert_called_once()
    assert (
        mock_write_to_yaml.call_args.kwargs["filename"]
        == dummy_controller.configuration_path
    )
    assert mock_write_to_yaml.call_args.kwargs["filename"] != legacy_configuration_path
    update_configuration.assert_called_once()
    execute.assert_called_once_with("update_stage_limits", microscope_name)


class _Value:
    def __init__(self, value=False):
        self.value = value

    def get(self):
        return self.value

    def set(self, value):
        self.value = value


def _polling_popup(kind, enabled=True):
    controller = AdvancedStageParametersController.__new__(
        AdvancedStageParametersController
    )
    stage = {"hardware": [{"type": kind}], "position_polling": enabled}
    controller.stage_dict = stage
    controller.current_microscope = "selected"
    controller.view = SimpleNamespace(
        enable_stage_polling_var=_Value(), stage_polling_enabled=MagicMock()
    )
    controller.parent_controller = SimpleNamespace(
        args=SimpleNamespace(synthetic_hardware=False),
        configuration={
            "configuration": {"microscopes": {"selected": {"stage": stage}}}
        },
        configuration_controller=SimpleNamespace(microscope_name="selected"),
        stage_controller=SimpleNamespace(
            refresh_position_telemetry_status=MagicMock(),
            refresh_position_telemetry_settings=MagicMock(),
        ),
    )
    return controller


@pytest.mark.parametrize("kind", ["Synthetic", "ASI", "MS2000", "MFC2000"])
@pytest.mark.parametrize("enabled", [True, False])
def test_polling_checkbox_loads_supported_microscope_preference(kind, enabled):
    controller = _polling_popup(kind, enabled)
    controller.configure_stage_polling()
    assert controller.view.enable_stage_polling_var.get() is enabled
    assert (
        controller.view.stage_polling_enabled.configure.call_args.kwargs["state"]
        == "normal"
    )


def test_unsupported_polling_is_unchecked_read_only_and_preserves_config():
    controller = _polling_popup("MP285", True)
    controller.configure_stage_polling()
    assert controller.view.enable_stage_polling_var.get() is False
    assert (
        controller.view.stage_polling_enabled.configure.call_args.kwargs["state"]
        == "disabled"
    )
    controller.view.enable_stage_polling_var.set(True)
    controller.toggle_stage_polling()
    assert controller.view.enable_stage_polling_var.get() is False
    assert controller.stage_dict["position_polling"] is True


def test_polling_toggle_updates_selected_microscope_immediately(monkeypatch):
    controller = _polling_popup("ASI")
    monkeypatch.setattr(
        "navigate.controller.sub_controllers.stages_advanced.time.monotonic", lambda: 42
    )
    controller.view.enable_stage_polling_var.set(False)
    controller.toggle_stage_polling()
    assert controller.stage_dict["position_polling"] is False
    parent = controller.parent_controller
    assert (
        parent.configuration["configuration"]["microscopes"]["selected"]["stage"][
            "position_polling"
        ]
        is False
    )
    assert parent._stage_position_valid_after == 42
    parent.stage_controller.refresh_position_telemetry_status.assert_called_once()


def test_selecting_other_microscope_recalculates_support_and_preference():
    controller = _polling_popup("ASI", False)
    controller.configure_stage_polling()
    controller.stage_dict = {"hardware": [{"type": "MP285"}]}
    controller.configure_stage_polling()
    assert (
        controller.view.stage_polling_enabled.configure.call_args.kwargs["state"]
        == "disabled"
    )
    controller.stage_dict = {"hardware": [{"type": "Synthetic"}]}
    controller.configure_stage_polling()
    assert (
        controller.view.stage_polling_enabled.configure.call_args.kwargs["state"]
        == "normal"
    )
    assert controller.view.enable_stage_polling_var.get() is True
