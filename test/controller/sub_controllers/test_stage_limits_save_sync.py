"""Exercise the Advanced Stage save path without a display or real devices."""

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from navigate.controller.controller import Controller
from navigate.controller.sub_controllers.stages_advanced import (
    AdvancedStageParametersController,
)
from navigate.model.devices.stage.synthetic import SyntheticStage
from navigate.model.microscope import Microscope
from navigate.model.model import Model


@pytest.mark.parametrize("enabled", [False, True])
def test_checkbox_driver_and_saved_bounds_agree_after_save(
    tmp_path: Path, enabled: bool
) -> None:
    """Run real popup/router/save methods with queued RPCs and a synthetic stage."""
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
        "experiment": {"StageParameters": {"limits": True}},
    }
    stage = SyntheticStage("test", None, configuration)
    microscope = Microscope.__new__(Microscope)
    microscope.configuration = configuration
    microscope.microscope_name = "test"
    microscope.stages_list = [(stage, ["z"])]
    model = SimpleNamespace(
        configuration=configuration, microscopes={"test": microscope}
    )
    queue = []

    def submit(*, target, args=(), **kwargs):
        queue.append(lambda: target(*args))

    def flush():
        while queue:
            queue.pop(0)()

    parent = SimpleNamespace(
        configuration=configuration,
        configuration_path=str(tmp_path / "configuration.yaml"),
        manager=SimpleNamespace(dict=dict, list=list),
        configuration_controller=SimpleNamespace(
            microscope_name="test", update_configuration=Mock()
        ),
        stage_controller=SimpleNamespace(
            stage_limits=True, initialize=Mock(), refresh_position_limits=Mock()
        ),
        channels_tab_controller=SimpleNamespace(update_stack_position_limits=Mock()),
        _refresh_autofocus_bounds=Mock(),
        threads_pool=SimpleNamespace(createThread=submit),
        model=SimpleNamespace(
            run_command=lambda command, flag: microscope.update_stage_limits(flag)
        ),
        menu_controller=SimpleNamespace(disable_stage_limits=Mock()),
        update_stage_limits=lambda name: Model.update_stage_limits(model, name),
    )
    parent.execute = lambda command, *args: Controller.execute(parent, command, *args)
    popup = AdvancedStageParametersController.__new__(AdvancedStageParametersController)
    popup.parent_controller = parent
    popup.current_microscope = "test"
    popup.stage_dict = {
        **stage.stage_configuration,
        "z_min": -5,
        "z_max": 5,
        "z_home": -10,
    }
    popup.view = SimpleNamespace(
        spinboxes={
            "z_min": Mock(get=Mock(return_value="-5")),
            "z_max": Mock(get=Mock(return_value="5.9")),
            "z_home": Mock(get=Mock(return_value="5.9" if enabled else "")),
        },
        enable_stage_limits_var=SimpleNamespace(get=lambda: enabled),
    )

    popup.toggle_limits()
    flush()
    parent._refresh_autofocus_bounds.assert_called_once_with()
    parent._refresh_autofocus_bounds.reset_mock()
    popup.save_stage_parameters()
    flush()

    parent.stage_controller.refresh_position_limits.assert_called_once_with()
    parent._refresh_autofocus_bounds.assert_called_once_with()
    parent.menu_controller.disable_stage_limits.set.assert_called_once_with(
        0 if enabled else 1
    )
    assert parent.stage_controller.stage_limits is enabled
    assert stage.stage_limits is enabled
    assert configuration["experiment"]["StageParameters"]["limits"] is enabled
    assert (stage.z_min, stage.z_max) == (-5, 5.9)
    if enabled:
        assert stage.stage_configuration["z_home"] == 5.9
    else:
        assert "z_home" not in stage.stage_configuration
    assert stage.get_abs_position("z", 6) == (-1e50 if enabled else 6)
    assert Path(parent.configuration_path).exists()


def test_out_of_range_home_requires_explicit_correction(monkeypatch):
    popup = AdvancedStageParametersController.__new__(AdvancedStageParametersController)
    popup.stage_dict = {"z_min": -24807.8, "z_max": -6707.7, "z_home": -6707.7}
    popup.view = SimpleNamespace(
        spinboxes={
            "z_min": Mock(get=Mock(return_value="-24807.8")),
            "z_max": Mock(get=Mock(return_value="-15806.7")),
            "z_home": Mock(get=Mock(return_value="-6707.7")),
        }
    )
    warning = Mock()
    monkeypatch.setattr(
        "navigate.controller.sub_controllers.stages_advanced.messagebox.showerror",
        warning,
    )
    assert not popup.save_stage_parameters()
    assert "-6707.7" in warning.call_args.args[1]
    assert "[-24807.8, -15806.7]" in warning.call_args.args[1]
    assert popup.stage_dict["z_max"] == -6707.7


@pytest.mark.parametrize("bad_min", ["nan", "-", "8.5"])
def test_invalid_pending_limit_blocks_save(bad_min, monkeypatch):
    popup = AdvancedStageParametersController.__new__(AdvancedStageParametersController)
    popup.stage_dict = {"x_min": -5, "x_max": 5}
    popup.view = SimpleNamespace(
        spinboxes={
            "x_min": Mock(get=Mock(return_value=bad_min)),
            "x_max": Mock(get=Mock(return_value="5.0")),
        }
    )
    warning = Mock()
    monkeypatch.setattr(
        "navigate.controller.sub_controllers.stages_advanced.messagebox.showerror",
        warning,
    )
    assert not popup.save_stage_parameters()
    warning.assert_called_once()
    assert popup.stage_dict == {"x_min": -5, "x_max": 5}


@pytest.mark.parametrize("reading", [-400000.5, 400000.5, 200000.5])
def test_long_stage_readback_and_revert(
    tk_root, tmp_path: Path, reading: float
) -> None:
    """Update adjusts the editor, and only Save publishes the new travel limit."""
    from navigate.view.popups.stages_advanced_popup import AdvancedStageParametersPopup

    popup = AdvancedStageParametersController.__new__(AdvancedStageParametersController)
    popup.view = AdvancedStageParametersPopup(tk_root)
    popup.view.popup.withdraw()
    popup.view.populate_view(
        ["x"], {"x": -100.0}, {"x": 100.0}, {"x": False}, {"x": 0}, {"x": 0}
    )
    popup.current_microscope = "test"
    popup.stage_dict = {"x_min": -100.0, "x_max": 100.0, "x_home": 0.0}

    def dispatch(command: str, name: str) -> None:
        if command == "query_select_microscope":
            popup.positions = {"x_pos": reading}

    config = {"configuration": {"microscopes": {"test": {"stage": popup.stage_dict}}}}
    popup.parent_controller = SimpleNamespace(
        execute=dispatch,
        configuration=config,
        manager=SimpleNamespace(dict=dict, list=list),
        configuration_path=str(tmp_path / "limits.yaml"),
        configuration_controller=Mock(),
    )
    try:
        popup._remember_limits()
        key = "x_min" if reading < 0 else "x_max"
        box = popup.view.spinboxes[key]
        original = popup.stage_dict.copy()
        popup.update_axis(key)
        assert float(box.get()) == reading and box.refresh_validation()
        popup.update_spinboxes(key)
        assert popup.stage_dict == original
        popup.revert_limits()
        assert float(box.get()) == original[key]
        popup.update_axis(key)
        popup.update_axis("x_home")
        popup.close_popup()
        assert not popup.view.popup.winfo_exists()
        assert popup.stage_dict[key] == popup.stage_dict["x_home"] == reading
    finally:
        if popup.view.popup.winfo_exists():
            popup.view.popup.destroy()
