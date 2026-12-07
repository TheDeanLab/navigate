"""Scheduling controls persist explicit grouped intent on the Tk thread."""

import pytest

from test.controller.sub_controllers.test_continuous_slab import make_controller


def test_scheduling_labels_roundtrip_as_frozen_request_values():
    controller, _, view, _ = make_controller()
    view.variables["traversal"].set("Alternate rows")
    view.variables["sweep_order"].set("Row, channel, view")
    view.variables["view_groups"].set("left, right; top, bottom")
    settings = controller._collect_settings()
    assert settings["request"]["traversal"] == "serpentine"
    assert settings["request"]["sweep_order"] == "row_channel_view"
    assert settings["request"]["view_groups"] == [["left", "right"], ["top", "bottom"]]
    restored, _, reopened, _ = make_controller(settings)
    assert reopened.variables["traversal"].get() == "Alternate rows"
    assert reopened.variables["sweep_order"].get() == "Row, channel, view"
    assert reopened.variables["view_groups"].get() == "left, right; top, bottom"
    assert restored._collect_settings() == settings


@pytest.mark.parametrize(
    "value",
    [
        "left,",
        ";left,right",
        "left,right;",
        "left,,right",
        "left",
        "left,left",
        "left,right;right,top",
    ],
)
def test_invalid_group_text_is_not_silently_reinterpreted(value):
    controller, _, view, _ = make_controller()
    view.variables["view_groups"].set(value)
    with pytest.raises(ValueError):
        controller._collect_settings()


@pytest.mark.parametrize(
    "field,value",
    [
        ("traversal", "Alternate rows"),
        ("sweep_order", "View, channel, row"),
        ("view_groups", "left, right"),
        ("scan_execution", "Native raster"),
        ("native_sync_confirmed", "yes"),
    ],
)
def test_changing_schedule_invalidates_a_previous_preview(field, value):
    controller, _, view, _ = make_controller()
    controller._preview_settings = {"output_directory": "old"}
    controller._execution_allowed = True
    view.variables[field].set(value)
    assert controller._preview_settings is None
    assert not controller._execution_allowed


def test_preview_distinguishes_motion_passes_camera_sweeps_and_native_staging():
    controller, _, view, _ = make_controller()
    controller._render_preview(
        {
            "pass_count": 4,
            "sweep_count": 8,
            "total_frames": 80,
            "native_raster_eligible_count": 2,
            "simulation": True,
        }
    )
    assert "4 passes" in view.preview_summary.get()
    assert "8 camera sweeps" in view.preview_summary.get()
    readiness = view.show_readiness.call_args.args[0]
    assert "Native raster geometry candidates: 2" in readiness
    assert "checked row-SYNC wiring" in readiness
    assert "geometry eligibility alone does not enable it" in readiness


def test_native_selection_and_sync_confirmation_survive_settings_roundtrip():
    controller, _, view, _ = make_controller()
    view.variables["scan_execution"].set("Native raster")
    view.variables["native_sync_confirmed"].set("yes")
    settings = controller._collect_settings()
    assert settings["scan_execution"] == "native"
    assert settings["native_sync_confirmed"] is True
    restored, _, reopened, _ = make_controller(settings)
    assert reopened.variables["scan_execution"].get() == "Native raster"
    assert reopened.variables["native_sync_confirmed"].get() == "yes"
    assert restored._collect_settings() == settings
