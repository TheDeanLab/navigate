"""Saving stage bounds must preserve the GUI-selected enforcement state."""

from types import SimpleNamespace

import pytest

from navigate.model.devices.stage.synthetic import SyntheticStage
from navigate.model.microscope import Microscope
from navigate.model.model import Model


@pytest.mark.parametrize("enabled", [False, True])
def test_save_rebinds_limits_and_preserves_selected_state(enabled: bool) -> None:
    """Exercise the save RPC with a replaced mapping and a stale driver flag."""
    configuration = {
        "configuration": {
            "microscopes": {
                "test": {
                    "stage": {
                        "hardware": {"axes": ["z"], "axes_mapping": ["Z"]},
                        "z_min": -20,
                        "z_max": -10,
                    }
                }
            }
        },
        "experiment": {"StageParameters": {"limits": enabled}},
    }
    stage = SyntheticStage("test", None, configuration)
    stage.stage_limits = not enabled
    microscope = Microscope.__new__(Microscope)
    microscope.configuration = configuration
    microscope.microscope_name = "test"
    microscope.stages_list = [(stage, ["z"])]
    model = SimpleNamespace(
        configuration=configuration, microscopes={"test": microscope}
    )
    before = stage.stage_configuration
    replacement = {**before, "z_min": -5, "z_max": 5}
    configuration["configuration"]["microscopes"]["test"]["stage"] = replacement

    Model.update_stage_limits(model, "test")

    assert stage.stage_configuration is replacement
    assert (stage.z_min, stage.z_max) == (-5, 5)
    assert stage.stage_limits is enabled
    assert stage.get_abs_position("z", 0) == 0
    assert stage.get_abs_position("z", 6) == (-1e50 if enabled else 6)
    assert stage.report_position()["z_pos"] == 0  # No movement during reload.


@pytest.mark.parametrize("enabled", [False, True])
def test_bounds_only_refresh_does_not_toggle_enforcement(enabled: bool) -> None:
    """Callers that only reload limits must not silently enable them."""
    stage = SimpleNamespace(stage_limits=enabled, update_limits=lambda: None)
    microscope = Microscope.__new__(Microscope)
    microscope.configuration = {
        "configuration": {"microscopes": {"test": {"stage": {}}}}
    }
    microscope.microscope_name = "test"
    microscope.stages_list = [(stage, ["z"])]
    microscope.update_stage_limits()
    assert stage.stage_limits is enabled
