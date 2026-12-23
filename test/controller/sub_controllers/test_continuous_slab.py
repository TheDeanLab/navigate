"""Slab setup freezes worker requests and updates Tk only through its dispatcher."""

import copy
import json
import threading
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from navigate.controller.sub_controllers.continuous_slab import (
    DEFAULT_VALUES,
    ContinuousSlabController,
)
from test.tools.test_slab_geometry import make_calibration


class Variable:
    def __init__(self):
        self.owner = threading.get_ident()
        self.value = ""
        self.traces = {}

    def get(self):
        assert threading.get_ident() == self.owner, "Worker read Tk"
        return self.value

    def set(self, value):
        assert threading.get_ident() == self.owner, "Worker wrote Tk"
        self.value = str(value)
        for callback in list(self.traces.values()):
            callback()

    def trace_add(self, mode, callback):
        token = str(len(self.traces))
        self.traces[token] = callback
        return token

    def trace_remove(self, mode, token):
        del self.traces[token]


class Widget:
    def __init__(self):
        self.options = {}

    def configure(self, **kwargs):
        self.options.update(kwargs)


def make_controller(settings=None, microscope_optics=None, microscope_name=""):
    optical_names = (
        "view_id",
        "mode",
        "angle_xz_deg",
        "camera_roll_deg",
        "row_sign",
        "column_sign",
        "row_pixel_size_um",
        "column_pixel_size_um",
        "illumination_arm",
        "detection_arm",
        "camera_identity",
        "row_vector_um",
        "column_vector_um",
        "center_um",
    )
    view = SimpleNamespace(
        show_telemetry=MagicMock(),
        variables={name: Variable() for name in DEFAULT_VALUES},
        inputs={name: Widget() for name in DEFAULT_VALUES},
        buttons={
            name: Widget()
            for name in (
                "preview",
                "acquire",
                "cancel",
                "status",
                "recover",
                "close",
                "browse_calibration",
                "load_calibration",
                "use_current_position",
                "browse_output",
                "optical_preset",
                "optical_apply",
                "optical_load",
                "optical_save",
                "open_neuroglancer",
                "stop_neuroglancer",
            )
        },
        popup=MagicMock(),
        status=Variable(),
        calibration_summary=Variable(),
        optical_summary=Variable(),
        sampling_summary=Variable(),
        sampling_details=Variable(),
        overlap_summary=Variable(),
        optical_variables={name: Variable() for name in optical_names},
        optical_inputs={name: Widget() for name in optical_names},
        preview_summary=Variable(),
        set_busy=MagicMock(),
        set_optical_available=MagicMock(),
        show_sweeps=MagicMock(),
        show_readiness=MagicMock(),
    )
    queued = []
    owner = threading.get_ident()

    def dispatch(callback, *args):
        if threading.get_ident() == owner:
            callback(*args)
        else:
            queued.append((callback, args))

    parent = SimpleNamespace(
        configuration={
            "configuration": {
                "microscopes": {
                    microscope_name: (
                        {"slab_optical_geometry": microscope_optics}
                        if microscope_optics is not None
                        else {}
                    )
                }
            },
            "experiment": {
                "ContinuousSlab": settings or {},
                "MicroscopeState": {
                    "microscope_name": microscope_name,
                    "channels": {"channel_2": {"is_selected": True}},
                },
            },
        },
        execute=MagicMock(),
        threads_pool=MagicMock(),
        _run_on_main_thread=dispatch,
    )
    controller = ContinuousSlabController(view, parent)
    parent.continuous_slab_controller = controller
    return controller, parent, view, queued


def test_physical_summary_uses_advanced_stage_before_preview_and_after_save():
    calibration = make_calibration().to_dict()
    ctrl, parent, view, _ = make_controller({"calibration": calibration})
    stage = {"depth_min": -24807.8, "depth_max": -15806.7}
    parent.configuration["configuration"]["microscopes"][""]["stage"] = stage
    assert "Simulation limits" in view.calibration_summary.get()
    view.variables["backend"].set("physical")
    summary = view.calibration_summary.get()
    assert "Advanced Stage" in summary
    assert "[-24807.8, -15806.7]" in summary
    assert "not configured" in summary
    assert "1000" not in summary
    ctrl._preview_settings = {"output_directory": "frozen"}
    ctrl._execution_allowed = True
    ctrl._request_id = "pending"
    stage["depth_max"] = -14000.5
    ctrl.refresh_stage_limits()
    assert "[-24807.8, -14000.5]" in view.calibration_summary.get()
    assert not ctrl._execution_allowed
    assert ctrl._request_id is None and ctrl._preview_settings is None
    assert view.buttons["acquire"].options["state"] == "disabled"
    view.variables["backend"].set("synthetic")
    assert "Simulation limits" in view.calibration_summary.get()
    assert ctrl._calibration == calibration


def test_scope_pair_needs_fresh_confirmation_on_open() -> None:
    _, parent, view, _ = make_controller({"scope_only": True})
    assert view.variables["scope_only"].get() == "yes"
    parent.configuration["configuration"]["microscopes"][""]["continuous_slab_pair"] = {
        "daq": {"scope_illumination": {}}
    }
    controller = ContinuousSlabController(view, parent)
    assert view.variables["scope_only"].get() == "no"
    controller._populate({"scope_only": True})
    assert view.variables["scope_only"].get() == "yes"


@pytest.fixture
def ui():
    return make_controller()


def preview_response(controller, parent, **changes):
    settings = copy.deepcopy(parent.execute.call_args.args[1])
    calibration = make_calibration().to_dict()
    settings.update(
        calibration=calibration,
        axis_roles=calibration["roles"],
        acquisition_id="slab-1",
        output_directory="/selected/new-run",
    )
    settings.update(changes)
    return {
        "request_id": settings["request_id"],
        "operation": "preview",
        "status": "preview",
        "preview": {
            "execution_allowed": True,
            "normalized_settings": settings,
            "sweep_count": 2,
            "total_frames": 30,
            "imaging_seconds": 0.25,
            "total_bytes": 4800,
            "role_bounds": {"lower": [0, 0, 0], "upper": [10, 20, 30]},
            "sweeps": [
                {
                    "height_index": 0,
                    "row_index": 0,
                    "view_id": "left",
                    "channel": "channel_2",
                    "frame_count": 15,
                    "fast_start_um": 0,
                    "fast_end_um": 14,
                    "approach_um": -2,
                    "departure_um": 16,
                }
            ],
        },
    }


def ready(ui, **changes):
    controller, parent, view, _ = ui
    view.variables["calibration_path"].set("/selected/calibration.json")
    assert controller.preview()
    response = preview_response(controller, parent, **changes)
    controller.handle_status(response)
    return response


@pytest.mark.parametrize("source", ["calibration", "explicit"])
def test_capture_reference_updates_on_tk_and_persists_without_reusing_targets(
    ui, source
):
    controller, parent, view, queued = ui
    ready(ui)
    controller._optical_source = source
    view.variables["height_mode"].set("list")
    view.variables["height_positions_um"].set("-35499, -35125")
    view.variables["focus_positions_um"].set("7, 8")
    optics = copy.deepcopy(controller._optical_document)
    bounds = {
        name: view.variables[name].get()
        for name in ("x_min", "x_max", "y_min", "y_max", "z_min", "z_max")
    }
    before = copy.deepcopy(controller._calibration)
    assert controller.use_current_stage_position()
    command, request = parent.execute.call_args.args
    assert command == "slab_reference" and request["calibration"] == before
    assert controller._preview_settings is None
    assert (
        not controller.preview()
        and not controller.acquire()
        and not controller.import_calibration()
    )
    assert not controller.use_current_stage_position()
    assert view.buttons["use_current_position"].options["state"] == "disabled"
    captured = copy.deepcopy(before)
    captured["calibration_id"] = "specimen-new"
    for i, axis in enumerate(captured["axes"]):
        axis["reference_um"] = 100 + i
    response = dict(
        request_id=request["request_id"],
        operation="reference",
        status="calibration",
        calibration=captured,
        microscope="",
    )
    worker = threading.Thread(target=controller.handle_status, args=(response,))
    worker.start()
    worker.join()
    assert controller._calibration == before
    assert queued
    callback, args = queued.pop(0)
    callback(*args)
    assert controller._calibration == captured
    assert controller._optical_document["views"] == optics["views"]
    assert controller._optical_source == source
    if source == "explicit":
        assert controller._optical_document == optics
    assert view.variables["height_mode"].get() == "auto"
    assert view.variables["height_positions_um"].get() == ""
    assert view.variables["focus_positions_um"].get() == ""
    assert bounds == {name: view.variables[name].get() for name in bounds}
    assert "reference 100 µm" in view.calibration_summary.get()
    assert view.buttons["acquire"].options["state"] == "disabled"
    assert view.buttons["use_current_position"].options["state"] == "normal"
    saved = parent.configuration["experiment"]["ContinuousSlab"]
    assert saved["calibration"] == captured
    reopened, _, reopened_view, _ = make_controller(saved)
    assert reopened._calibration == captured
    assert reopened_view.variables["height_mode"].get() == "auto"


def test_reference_capture_persists_even_with_incomplete_volume_entries(ui):
    controller, parent, view, _ = ui
    ready(ui)
    view.variables["x_min"].set("-")
    assert controller.use_current_stage_position()
    captured = copy.deepcopy(controller._calibration)
    captured["axes"][0]["reference_um"] = 25
    controller.handle_status(
        dict(
            request_id=controller._request_id,
            operation="reference",
            status="calibration",
            calibration=captured,
            microscope="",
        )
    )
    saved = parent.configuration["experiment"]["ContinuousSlab"]
    assert saved["calibration"] == captured
    assert saved["height_mode"] == "auto"
    assert saved["request"]["focus_positions_um"] == []
    assert view.variables["x_min"].get() == "-"


@pytest.mark.parametrize("failure", ["rpc", "readback", "microscope"])
def test_failed_reference_capture_retains_previous_reference_and_releases_controls(
    ui, failure
):
    controller, parent, view, _ = ui
    ready(ui)
    before = copy.deepcopy(controller._calibration)
    if failure == "rpc":
        parent.execute.side_effect = RuntimeError("disconnected")
        assert not controller.use_current_stage_position()
    else:
        assert controller.use_current_stage_position()
        if failure == "readback":
            controller.handle_status(
                dict(
                    request_id=controller._request_id,
                    operation="reference",
                    status="failed",
                    error="No fresh position",
                    cleanup_safe=True,
                )
            )
        else:
            parent.configuration["experiment"]["MicroscopeState"][
                "microscope_name"
            ] = "other"
            controller.handle_status(
                dict(
                    request_id=controller._request_id,
                    operation="reference",
                    status="calibration",
                    calibration=before,
                    microscope="",
                )
            )
    assert not controller._reference_pending
    assert controller._calibration == before
    assert controller._preview_settings is None
    assert view.buttons["use_current_position"].options["state"] == "normal"


def test_reference_button_requires_loaded_calibration_and_ignores_stale_responses(ui):
    controller, parent, view, _ = ui
    assert view.buttons["use_current_position"].options["state"] == "disabled"
    assert not controller.use_current_stage_position()
    parent.execute.assert_not_called()
    ready(ui)
    before = copy.deepcopy(controller._calibration)
    assert controller.use_current_stage_position()
    controller.handle_status(
        dict(
            request_id="stale",
            operation="reference",
            status="calibration",
            calibration={},
            microscope="",
        )
    )
    assert controller._calibration == before and controller._reference_pending
    controller.close_popup()
    controller.handle_status(
        dict(
            request_id=controller._request_id,
            operation="reference",
            status="calibration",
            calibration={},
            microscope="",
        )
    )
    assert controller._calibration == before


def test_default_synthetic_setup_uses_selected_channels_and_requires_preview(ui):
    controller, parent, view, _ = ui
    assert view.variables["backend"].get() == "synthetic"
    assert view.variables["channels"].get() == "channel_2"
    assert view.buttons["acquire"].options["state"] == "disabled"
    assert not controller.acquire() and not controller.preview()
    parent.execute.assert_not_called()


def test_settling_defaults_persist_and_invalidate_preview(ui) -> None:
    controller, parent, view, _ = ui
    assert view.variables["settling_time_ms"].get() == "100"
    ready(ui)
    view.variables["settling_time_ms"].set("250")
    assert not controller.acquire()
    assert controller.preview()
    assert parent.execute.call_args.args[1]["settling_time_ms"] == 250
    saved = parent.configuration["experiment"]["ContinuousSlab"]
    assert saved["settling_time_ms"] == 250
    reopened, _, reopened_view, _ = make_controller(saved)
    assert reopened_view.variables["settling_time_ms"].get() == "250.0"
    reopened.close_popup()


@pytest.mark.parametrize("value", ["-1", "nan", "inf", "bad"])
def test_invalid_settling_never_reaches_worker(ui, value: str) -> None:
    controller, parent, view, _ = ui
    ready(ui)
    parent.execute.reset_mock()
    view.variables["settling_time_ms"].set(value)
    assert not controller.preview()
    parent.execute.assert_not_called()


def test_preview_passes_plain_specimen_bounds_and_complete_sampling_intent(ui):
    controller, parent, view, _ = ui
    values = {
        "calibration_path": "/cal.json",
        "x_min": "-5",
        "x_max": "12",
        "spacing_mode": "mechanical",
        "timing_mode": "cyclic",
        "frame_rate_hz": "90",
        "height_mode": "range",
        "height_start_um": "1",
        "height_end_um": "9",
        "height_step_um": "2",
        "focus_positions_um": "7, 8",
        "direction": "-1",
        "padding_frames": "2",
        "overscan_um": "3.5",
        "slow_overlap_percent": "20",
        "height_overlap_percent": "30",
        "exposure_time_ms": "0.8",
    }
    for name, value in values.items():
        view.variables[name].set(value)
    assert controller.preview()
    command, payload = parent.execute.call_args.args
    assert command == "slab_preview"
    assert json.loads(json.dumps(payload)) == payload
    assert payload["request"]["bounds"]["lower"][0] == -5
    assert payload["request"]["bounds"]["upper"][0] == 12
    assert payload["request"]["timing_mode"] == "cyclic"
    assert payload["request"]["spacing_mode"] == "mechanical"
    assert payload["request"]["height_positions_um"] == []
    assert payload["height_range_um"] == [1, 9, 2]
    assert payload["request"]["focus_positions_um"] == [7, 8]
    assert payload["request"]["direction"] == -1
    assert payload["request"]["slow_overlap"] == 0.2
    assert payload["request"]["height_overlap"] == 0.3
    assert payload["exposure_time_ms"] == 0.8
    assert payload["calibration"] is None and payload["axis_roles"] is None


@pytest.mark.parametrize("timing", ["encoder", "cyclic"])
def test_mode_selection_persists_and_reopens_as_plain_data(ui, timing):
    _controller, parent, view, _ = ui
    view.variables["timing_mode"].set(timing)
    view.variables["height_mode"].set("list")
    view.variables["height_positions_um"].set("3, 5, 8")
    saved = parent.configuration["experiment"]["ContinuousSlab"]
    assert saved["request"]["timing_mode"] == timing
    assert saved["request"]["height_positions_um"] == [3, 5, 8]
    _, _, restored, _ = make_controller(json.loads(json.dumps(saved)))
    assert restored.variables["timing_mode"].get() == timing
    assert restored.variables["height_positions_um"].get() == "3.0, 5.0, 8.0"


def test_acquire_uses_exact_detached_normalized_preview_not_tk_state(ui):
    controller, parent, view, _ = ui
    response = ready(
        ui, backend="physical", instrument_bindings={"stage": {"depth_max": 5}}
    )
    assert (
        "instrument_bindings"
        not in parent.configuration["experiment"]["ContinuousSlab"]
    )
    frozen = copy.deepcopy(response["preview"]["normalized_settings"])
    assert frozen["instrument_bindings"]["stage"]["depth_max"] == 5
    assert controller.acquire()
    command, payload = parent.execute.call_args.args
    assert command == "slab_acquire" and payload == frozen
    response["preview"]["normalized_settings"]["request"]["spacing_um"] = 999
    view.variables["spacing_um"].set(
        "9"
    )  # Even a programmatic active edit cannot change the run.
    assert payload == frozen and controller._preview_settings == frozen
    assert controller._request_id == frozen["request_id"]


def test_axis_role_change_invalidates_preview_without_fabricating_vectors(ui):
    controller, parent, view, _ = ui
    ready(ui)
    before = copy.deepcopy(controller._calibration)
    view.variables["timing_mode"].set("cyclic")
    view.variables["slow_axis"].set("depth")
    view.variables["height_axis"].set("cross_strip")
    assert not controller.acquire()
    assert controller.preview()
    payload = parent.execute.call_args.args[1]
    assert payload["axis_roles"]["slow"] == "depth"
    assert payload["axis_roles"]["height"] == "cross_strip"
    assert payload["calibration"] == before
    assert view.inputs["fast_axis"].options["values"] == (
        "translation",
        "cross_strip",
        "depth",
        "objective",
    )


def test_new_calibration_path_clears_old_axes_and_snapshot(ui):
    controller, parent, view, _ = ui
    ready(ui)
    view.variables["calibration_path"].set("/new/calibration.json")
    assert controller._calibration is None
    assert view.variables["fast_axis"].get() == ""
    assert controller.preview()
    payload = parent.execute.call_args.args[1]
    assert payload["calibration"] is None and payload["axis_roles"] is None


def test_stale_preview_cannot_enable_acquire_after_edit_or_new_request(ui):
    controller, parent, view, _ = ui
    view.variables["calibration_path"].set("/cal.json")
    assert controller.preview()
    old = preview_response(controller, parent)
    view.variables["frame_rate_hz"].set("100")
    controller.handle_status(old)
    assert controller._preview_settings is None
    assert controller.preview()
    controller.handle_status(old)
    assert not controller.acquire()
    controller.handle_status(preview_response(controller, parent))
    assert controller.acquire()


def test_worker_progress_is_queued_before_any_tk_access(ui):
    controller, _parent, view, queued = ui
    ready(ui)
    assert controller.acquire()
    payload = {
        "request_id": controller._request_id,
        "status": "progress",
        "height_index": 1,
        "row_index": 2,
        "sweep_index": 3,
        "saved_frames": 4,
        "expected_frames": 12,
    }
    previous = view.status.get()
    errors = []

    def send():
        try:
            controller.handle_status(payload)
        except BaseException as error:  # noqa: BLE001 - surface every worker failure
            errors.append(error)

    worker = threading.Thread(target=send)
    worker.start()
    worker.join()
    assert not errors and view.status.get() == previous and len(queued) == 1
    payload["saved_frames"] = 999
    callback, args = queued.pop()
    callback(*args)
    assert "height 2" in view.status.get() and "saved 4/12" in view.status.get()


@pytest.mark.parametrize("terminal", ["complete", "failed", "cancelled"])
def test_cancel_waits_for_terminal_cleanup_and_ignores_late_progress(ui, terminal):
    controller, parent, view, _ = ui
    ready(ui)
    assert controller.acquire()
    token = controller._request_id
    controller.cancel()
    parent.execute.assert_called_with("slab_cancel")
    assert controller._busy and view.buttons["preview"].options["state"] == "disabled"
    controller.handle_status({"request_id": token, "status": terminal})
    assert not controller._busy and controller._preview_settings is None
    message = view.status.get()
    controller.handle_status({"request_id": token, "status": "progress"})
    assert not controller._busy and view.status.get() == message


def test_physical_preview_requires_model_execution_permission(ui):
    controller, parent, view, _ = ui
    ready(ui, backend="physical")
    assert view.buttons["acquire"].options["state"] == "normal"
    assert controller.acquire()
    assert parent.execute.call_args.args[0] == "slab_acquire"


def test_recovery_button_waits_for_verified_model_cleanup(ui):
    controller, parent, view, _ = ui
    ready(ui, backend="physical")
    controller.acquire()
    controller.handle_status(
        {
            "request_id": controller._request_id,
            "status": "failed",
            "cleanup_safe": False,
            "recovery_required": True,
        }
    )
    assert view.buttons["recover"].options["state"] == "normal"
    controller.recover()
    parent.execute.assert_called_with("slab_recover")
    assert controller._busy
    controller.handle_status(
        {
            "request_id": controller._request_id,
            "status": "recovered",
            "cleanup_safe": True,
            "recovery_required": False,
        }
    )
    assert not controller._busy
    assert view.buttons["recover"].options["state"] == "disabled"
    assert not controller.acquire()


def test_preview_distinguishes_imaging_travel_and_lower_bound_estimates(ui):
    _controller, _parent, view, _ = ui
    ready(ui)
    assert "2 camera sweeps" in view.preview_summary.get()
    assert "4800 uncompressed bytes" in view.preview_summary.get()
    assert "excludes returns" in view.preview_summary.get()
    row = view.show_sweeps.call_args.args[0][0]
    assert row[-2:] == ("0 → 14", "-2 → 16")


def test_close_hides_active_run_and_destroys_only_when_idle(ui):
    controller, parent, view, _ = ui
    ready(ui)
    controller.acquire()
    controller.close_popup()
    view.popup.withdraw.assert_called_once()
    assert parent.continuous_slab_controller is controller
    controller.handle_status(
        {"request_id": controller._request_id, "status": "complete"}
    )
    controller.close_popup()
    view.popup.dismiss.assert_called_once()
    assert not hasattr(parent, "continuous_slab_controller")
    assert all(not variable.traces for variable in view.variables.values())


@pytest.mark.parametrize(
    "name,value",
    [
        ("spacing_um", "nan"),
        ("padding_frames", "1.5"),
        ("exposure_time_ms", "0"),
        ("height_overlap_percent", "100"),
        ("channels", ""),
    ],
)
def test_invalid_setup_never_reaches_worker(ui, name, value):
    controller, parent, view, _ = ui
    view.variables["calibration_path"].set("/cal.json")
    view.variables[name].set(value)
    assert not controller.preview()
    parent.execute.assert_not_called()


def test_menu_reuses_existing_controller_without_another_popup():
    from navigate.controller.sub_controllers.menus import MenuController

    existing = SimpleNamespace(showup=MagicMock())
    menu = object.__new__(MenuController)
    menu.parent_controller = SimpleNamespace(continuous_slab_controller=existing)
    menu.popup_continuous_slab()
    existing.showup.assert_called_once()


def test_import_calibration_does_not_require_valid_volume(ui):
    controller, parent, view, _ = ui
    view.variables["calibration_path"].set("/measured.json")
    view.variables["x_min"].set("unfinished")
    assert controller.import_calibration()
    command, settings = parent.execute.call_args.args
    assert command == "slab_calibration" and "request" not in settings
    calibration = make_calibration().to_dict()
    controller.handle_status(
        {
            "request_id": settings["request_id"],
            "status": "calibration",
            "calibration": calibration,
        }
    )
    assert view.variables["fast_axis"].get() == calibration["roles"]["fast"]
    assert view.variables["spacing_view"].get() == calibration["views"][0]["view_id"]
    assert view.inputs["slow_axis"].options["values"]
    assert not controller.acquire()


def test_execution_blockers_and_camera_readbacks_are_visible(ui):
    controller, parent, view, _ = ui
    view.variables["calibration_path"].set("/measured.json")
    controller.preview()
    response = preview_response(controller, parent, backend="physical")
    response["preview"].update(
        execution_allowed=False,
        blockers=["Trigger source is not external", "Bench qualification required"],
        quest_readiness={
            "software_ready": False,
            "readbacks": {"camera_model": "C15550-22UP"},
        },
    )
    controller.handle_status(response)
    report = view.show_readiness.call_args.args[0]
    assert "Trigger source is not external" in report
    assert "C15550-22UP" in report
    assert "2 execution blockers" in view.preview_summary.get()
    assert not controller.acquire()


def test_physical_trigger_separation_comes_from_preview_schedule(ui) -> None:
    controller, parent, view, _ = ui
    view.variables["calibration_path"].set("/measured.json")
    controller.preview()
    response = preview_response(controller, parent, backend="physical")
    response["preview"].update(
        simulation=False,
        camera_schedule={
            "aggregate_hz": 75,
            "per_camera_hz": 37.5,
            "paths": [
                {
                    "view_id": name,
                    "camera_id": name,
                    "timing": {"trigger_delay_ns": delay},
                    "first_group_relative_motion_um": {"1": shift},
                }
                for name, delay, shift in (
                    ("A", 10_000, 0.0),
                    ("B", 10_430_000, 0.54705),
                )
            ],
        },
    )
    controller.handle_status(response)
    report = view.show_readiness.call_args.args[0]
    assert "10.42 ms between camera triggers" in report
    assert "+0.54705 µm" in report


def test_synthetic_preflight_or_missing_output_cannot_enable_acquire(ui):
    controller, _parent, _view, _ = ui
    response = ready(ui, output_directory="")
    assert not controller.acquire()
    response["preview"]["normalized_settings"]["output_directory"] = "/new/run"
    response["preview"]["execution_allowed"] = False
    controller.handle_status(response)
    assert not controller.acquire()


def test_unsafe_cleanup_keeps_setup_locked_and_status_available(ui):
    controller, parent, view, _ = ui
    ready(ui)
    controller.acquire()
    controller.handle_status(
        {
            "request_id": controller._request_id,
            "status": "failed",
            "cleanup_safe": False,
            "recovery_required": True,
            "error": "Recovery required",
        }
    )
    assert controller._busy
    assert view.buttons["preview"].options["state"] == "disabled"
    controller.refresh_status()
    parent.execute.assert_called_with("slab_status")


def test_output_browse_creates_no_directory_and_selects_resume_exactly(
    ui, monkeypatch, tmp_path
):
    controller, _, view, _ = ui
    monkeypatch.setattr(
        "navigate.controller.sub_controllers.continuous_slab.filedialog.askdirectory",
        lambda **kwargs: str(tmp_path),
    )
    controller.browse_output()
    assert view.variables["output_directory"].get().startswith(str(tmp_path / "slab_"))
    assert not list(tmp_path.iterdir())
    view.variables["resume"].set("resume")
    controller.browse_output()
    assert view.variables["output_directory"].get() == str(tmp_path)


def test_preview_rounds_imaging_duration_without_changing_plan(ui):
    controller, parent, view, _ = ui
    ready(ui)
    response = preview_response(controller, parent)
    response["preview"]["imaging_seconds"] = 10.181818181818182
    controller.handle_status(response)
    assert "10.18 s imaging time" in view.preview_summary.get()
    assert response["preview"]["imaging_seconds"] == 10.181818181818182


@pytest.mark.parametrize("identity", ["", "user-specified-run"])
def test_preview_freezes_identity_without_overwriting_automatic_choice(ui, identity):
    controller, parent, view, _ = ui
    view.variables["acquisition_id"].set(identity)
    response = ready(ui, acquisition_id=identity or "generated-run")
    assert controller._preview_settings["acquisition_id"] == (
        identity or "generated-run"
    )
    assert view.variables["acquisition_id"].get() == identity
    assert controller._collect_settings()["acquisition_id"] == identity
    assert controller.preview()
    assert parent.execute.call_args.args[1]["acquisition_id"] == identity


def test_optical_import_preserves_geometry_without_configured_preset():
    from navigate.tools.slab_calibration import SlabCalibration
    from navigate.tools.slab_optical_geometry import OpticalGeometryDocument

    calibration = make_calibration().to_dict()
    controller, parent, view, _ = make_controller({"calibration": calibration})
    settings = controller._collect_settings()
    assert settings["calibration"] == calibration
    document = OpticalGeometryDocument.from_dict(settings["optical_geometry"])
    assert (
        document.compile(SlabCalibration.from_dict(calibration)).to_dict()
        == calibration
    )
    assert document.to_dict()["views"][0]["qualification"]["status"] == "imported"
    controller.optical_preset()
    assert controller._collect_settings() == settings
    assert "No microscope optical preset" in view.status.get()
    parent.execute.assert_not_called()


@pytest.mark.parametrize("change", ["vectors", "shape", "view_id"])
@pytest.mark.parametrize("reopen", [False, True])
def test_unedited_imported_optics_follow_new_calibration(change, reopen):
    from navigate.tools.slab_calibration import SlabCalibration
    from navigate.tools.slab_optical_geometry import OpticalGeometryDocument

    controller, parent, view, _ = make_controller(
        {"calibration": make_calibration().to_dict()}
    )
    if reopen:
        settings = controller._collect_settings()
        controller, parent, view, _ = make_controller(settings)
    specimen = make_calibration().to_dict()
    specimen["calibration_id"] = "corrected-specimen"
    camera = specimen["views"][0]
    if change == "vectors":
        camera["row_vector_um"] = [-value for value in camera["row_vector_um"]]
        camera["center_um"] = [5.0, 0.0, 0.0]
    elif change == "shape":
        camera["shape"] = [10, 20]
    else:
        camera["view_id"] = "replacement-camera"
    view.variables["calibration_path"].set("/corrected-specimen.json")
    assert controller.import_calibration()
    controller.handle_status(
        {
            "request_id": controller._request_id,
            "status": "calibration",
            "calibration": specimen,
        }
    )
    settings = controller._collect_settings()
    assert settings["optical_geometry_source"] == "calibration"
    document = OpticalGeometryDocument.from_dict(settings["optical_geometry"])
    assert document.compile(SlabCalibration.from_dict(specimen)).to_dict() == specimen
    assert controller._optical_load_error is None
    assert "refreshed from its views" in view.status.get()


def test_legacy_unedited_optical_snapshot_remains_calibration_derived():
    from navigate.tools.slab_optical_geometry import default_optical_geometry

    calibration = make_calibration()
    controller, _, _, _ = make_controller(
        {
            "calibration": calibration.to_dict(),
            "optical_geometry": default_optical_geometry(calibration),
        }
    )
    assert controller._collect_settings()["optical_geometry_source"] == "calibration"


def test_explicit_optical_edit_survives_calibration_reload_and_popup_reopen():
    controller, _, view, _ = make_controller(
        {"calibration": make_calibration().to_dict()}
    )
    view.optical_variables["center_um"].set("5, 0, 0")
    assert controller.apply_optical_view()
    settings = controller._collect_settings()
    assert settings["optical_geometry_source"] == "explicit"
    optics = settings["optical_geometry"]
    controller, _, view, _ = make_controller(settings)
    view.variables["calibration_path"].set("/new-specimen.json")
    assert controller.import_calibration()
    controller.handle_status(
        {
            "request_id": controller._request_id,
            "status": "calibration",
            "calibration": make_calibration().to_dict(),
        }
    )
    assert controller._collect_settings()["optical_geometry"] == optics
    assert "optical geometry retained" in view.status.get()


def nominal_optics(calibration=None):
    from navigate.tools.slab_optical_geometry import default_optical_geometry

    document = default_optical_geometry(calibration or make_calibration())
    document["geometry_id"] = "test-nominal-plus135"
    for optical in document["views"]:
        optical.update(
            mode="angle_xz",
            angle_xz_deg=135.0,
            illumination_arm="left",
            detection_arm="right",
        )
        optical["qualification"].update(status="nominal", method="Visual comparison")
    return document


def test_configured_optics_are_independent_of_specimen_and_preset_restores_them():
    document = nominal_optics()
    calibration = make_calibration().to_dict()
    controller, parent, view, _ = make_controller(
        {"calibration": calibration}, document, "scope"
    )
    assert controller._collect_settings()["optical_geometry"] == document
    view.optical_variables["angle_xz_deg"].set("45")
    assert controller.apply_optical_view()
    assert controller._collect_settings()["optical_geometry"] != document
    controller.optical_preset()
    settings = controller._collect_settings()
    assert settings["optical_geometry"] == document
    assert settings["optical_microscope"] == "scope"
    assert settings["calibration"] == calibration
    parent.execute.assert_not_called()


def test_specimen_change_preserves_optics_and_new_stage_reference():
    document = nominal_optics()
    controller, parent, view, _ = make_controller(
        {"calibration": make_calibration().to_dict()}, document
    )
    view.variables["calibration_path"].set("/new-specimen.json")
    assert controller._optical_document == document
    assert controller._collect_settings()["optical_geometry"] == document
    assert controller.import_calibration()
    specimen = make_calibration().to_dict()
    specimen["calibration_id"] = "new-specimen"
    for axis in specimen["axes"]:
        axis["reference_um"] += 10
    controller.handle_status(
        {
            "request_id": controller._request_id,
            "status": "calibration",
            "calibration": specimen,
        }
    )
    settings = controller._collect_settings()
    assert settings["optical_geometry"] == document
    assert settings["calibration"] == specimen
    assert "optical geometry retained" in view.status.get()


def test_microscope_preset_preserves_measured_evidence():
    from navigate.tools.slab_optical_geometry import geometry_fingerprint

    document = nominal_optics()
    item = document["views"][0]
    item["camera_identity"] = "test-camera"
    item["qualification"].update(
        status="measured",
        method="bead calibration",
        date="2026-12-12",
        evidence="beads.json",
        rms_error_um=0.1,
        geometry_fingerprint=geometry_fingerprint(item),
    )
    controller, _, view, _ = make_controller(
        {"calibration": make_calibration().to_dict()}, document
    )
    assert controller._optical_document == document
    view.optical_variables["angle_xz_deg"].set("45")
    assert controller.apply_optical_view()
    assert (
        controller._optical_document["views"][0]["qualification"]["status"] == "nominal"
    )
    controller.optical_preset()
    assert controller._collect_settings()["optical_geometry"] == document


def test_pending_optical_file_load_cannot_overwrite_newer_preset(tmp_path, monkeypatch):
    import navigate.controller.sub_controllers.continuous_slab as module

    document = nominal_optics()
    controller, parent, _, queued = make_controller(
        {"calibration": make_calibration().to_dict()}, document
    )
    other = copy.deepcopy(document)
    other["views"][0]["angle_xz_deg"] = 45.0
    path = tmp_path / "another-optics.json"
    path.write_text(json.dumps(other))
    monkeypatch.setattr(
        module.filedialog, "askopenfilename", lambda **kwargs: str(path)
    )
    controller.load_optical_geometry()
    worker = parent.threads_pool.createThread.call_args.args[1]
    thread = threading.Thread(target=worker)
    thread.start()
    thread.join()
    controller.optical_preset()
    for callback, args in queued:
        callback(*args)
    assert controller._collect_settings()["optical_geometry"] == document


def test_incompatible_specimen_does_not_silently_replace_saved_optics():
    document = nominal_optics()
    controller, parent, view, _ = make_controller(
        {"calibration": make_calibration().to_dict()}, document
    )
    view.variables["calibration_path"].set("/new-specimen.json")
    assert controller.import_calibration()
    specimen = make_calibration().to_dict()
    specimen["views"][0]["shape"] = [10, 10]
    controller.handle_status(
        {
            "request_id": controller._request_id,
            "status": "calibration",
            "calibration": specimen,
        }
    )
    assert controller._optical_document == document
    assert "does not match" in view.status.get()
    assert not controller.preview()


def test_experiment_snapshot_overrides_default_but_not_another_microscope():
    default = nominal_optics()
    snapshot = copy.deepcopy(default)
    snapshot["views"][0]["angle_xz_deg"] = 45.0
    settings = {
        "calibration": make_calibration().to_dict(),
        "optical_geometry": snapshot,
        "optical_microscope": "scope",
    }
    controller, _, _, _ = make_controller(settings, default, "scope")
    assert controller._collect_settings()["optical_geometry"] == snapshot
    legacy = {
        key: value for key, value in settings.items() if key != "optical_microscope"
    }
    controller, _, _, _ = make_controller(legacy, default, "scope")
    assert controller._collect_settings()["optical_geometry"] == default
    controller, parent, view, _ = make_controller(settings, default, "another")
    assert controller._collect_settings()["optical_geometry"] == default
    parent.configuration["experiment"]["MicroscopeState"]["microscope_name"] = "changed"
    assert not controller.preview()
    assert "Microscope changed" in view.status.get()


@pytest.mark.parametrize(
    "saved, expected", [({}, True), ({"save_neuroglancer": False}, False)]
)
def test_neuroglancer_export_default_preserves_explicit_opt_out(saved, expected):
    controller, _, _, _ = make_controller(saved)
    assert controller._collect_settings()["save_neuroglancer"] is expected


@pytest.mark.parametrize("selected", [True, False])
def test_bigstitcher_preference_survives_invalid_entries_close_and_reload(selected):
    import yaml

    controller, parent, view, _ = make_controller(
        {"create_bigstitcher_project": not selected}
    )
    view.variables["spacing_um"].set("")
    view.variables["exposure_time_ms"].set("not finished")
    view.variables["create_bigstitcher_project"].set("yes" if selected else "no")
    view.variables["save_neuroglancer"].set("no")
    controller.close_popup()
    saved = yaml.safe_load(yaml.safe_dump(parent.configuration["experiment"]))
    assert saved["ContinuousSlab"]["create_bigstitcher_project"] is selected
    assert saved["ContinuousSlab"]["save_neuroglancer"] is False
    reopened, _, reopened_view, _ = make_controller(saved["ContinuousSlab"])
    assert reopened_view.variables["create_bigstitcher_project"].get() == (
        "yes" if selected else "no"
    )
    assert reopened._collect_settings()["create_bigstitcher_project"] is selected
    parent.execute.assert_not_called()
    view.popup.after_cancel.assert_called()


def test_bigstitcher_default_off_and_running_snapshot_immutable(ui):
    controller, parent, view, _ = ui
    assert controller._collect_settings()["create_bigstitcher_project"] is False
    view.variables["create_bigstitcher_project"].set("yes")
    ready(ui)
    assert controller.acquire()
    acquired = copy.deepcopy(parent.execute.call_args.args[1])
    view.variables["create_bigstitcher_project"].set("no")
    assert acquired["create_bigstitcher_project"] is True
    assert (
        parent.configuration["experiment"]["ContinuousSlab"][
            "create_bigstitcher_project"
        ]
        is True
    )


def sampling_ui():
    calibration = make_calibration()
    result = make_controller(
        {"calibration": calibration.to_dict()}, nominal_optics(calibration), "scope"
    )
    controller, _, view, _ = result
    view.variables["spacing_mode"].set("mechanical")
    view.variables["spacing_um"].set("1.4")
    view.variables["frame_rate_hz"].set("75")
    return result


def refresh_sampling(controller):
    if controller._sampling_after_id is not None:
        controller.view.popup.after_cancel(controller._sampling_after_id)
        controller._sampling_after_id = None
    controller._update_sampling_feedback()


def test_sampling_tracks_angle_and_encoder_pitch_without_complete_acquisition():
    controller, parent, view, _ = sampling_ui()
    view.variables["x_min"].set("unfinished bounds")
    view.variables["exposure_time_ms"].set("")
    refresh_sampling(controller)
    assert "Mechanical pitch: 1.4 µm" in view.sampling_summary.get()
    assert "105 µm/s at 75 Hz" in view.sampling_summary.get()
    assert "plane spacing 0.989949 µm" in view.sampling_summary.get()
    assert "encoder ÷14" in view.sampling_summary.get()
    assert "Native oblique sampling" in view.sampling_summary.get()
    assert "positive scan step (1.4, 0.0, 0.0)" in view.sampling_details.get()
    view.optical_variables["angle_xz_deg"].set("150")
    refresh_sampling(controller)
    assert "plane spacing 0.7 µm" in view.sampling_summary.get()
    view.variables["spacing_um"].set("1.49")
    refresh_sampling(controller)
    assert "Mechanical pitch: 1.4 µm" in view.sampling_summary.get()
    parent.execute.assert_not_called()


def test_live_overlap_feedback_retains_sampling_with_invalid_or_large_height_drafts():
    controller, parent, view, _ = sampling_ui()
    view.variables["height_mode"].set("list")
    view.variables["height_positions_um"].set("0, 5.5")
    refresh_sampling(controller)
    assert "below requested overlap" in view.overlap_summary.get()
    assert "10% requested" in view.overlap_summary.get()
    assert "plane spacing 0.989949" in view.sampling_summary.get()
    view.variables["height_positions_um"].set("0,")
    refresh_sampling(controller)
    assert "Overlap unavailable" in view.overlap_summary.get()
    assert "plane spacing 0.989949" in view.sampling_summary.get()
    view.variables["height_mode"].set("range")
    view.variables["height_start_um"].set("0")
    view.variables["height_end_um"].set("1000000000")
    view.variables["height_step_um"].set("0.001")
    refresh_sampling(controller)
    assert "Overlap unavailable" in view.overlap_summary.get()
    assert "plane spacing 0.989949" in view.sampling_summary.get()
    parent.execute.assert_not_called()


def test_invalid_geometry_clears_sampling_instead_of_retaining_stale_numbers():
    controller, _, view, _ = sampling_ui()
    refresh_sampling(controller)
    view.optical_variables["angle_xz_deg"].set("NaN")
    refresh_sampling(controller)
    assert "Sampling unavailable" in view.sampling_summary.get()
    assert "0.989949" not in view.sampling_summary.get()
    assert view.sampling_details.get() == ""
    assert "Correct the geometry" in view.overlap_summary.get()


def test_preview_diagnostics_replace_live_feedback_without_delayed_overwrite(ui):
    from navigate.tools.slab_diagnostics import plan_diagnostics
    from navigate.tools.slab_geometry import plan_slab
    from test.tools.test_slab_geometry import make_request

    controller, parent, view, _ = ui
    ready(ui)
    report = plan_diagnostics(plan_slab(make_calibration(), make_request()))
    response = preview_response(controller, parent)
    response["preview"]["geometry_diagnostics"] = report
    controller.handle_status(response)
    assert controller._sampling_after_id is None
    assert "One position; no adjacent overlap" in view.overlap_summary.get()
    assert "Row: 10% requested" in view.preview_summary.get()
    assert "Native oblique sampling" in view.show_readiness.call_args.args[0]


@pytest.mark.parametrize("error", [None, "Could not create project"])
def test_bigstitcher_terminal_status_does_not_claim_hardware_failure(ui, error):
    controller, _, view, _ = ui
    ready(ui)
    controller.acquire()
    controller.handle_status(
        {
            "request_id": controller._request_id,
            "status": "complete",
            "cleanup_safe": True,
            "recovery_required": False,
            "bigstitcher_status": "failed" if error else "complete",
            "bigstitcher_error": error,
            "bigstitcher_directory": (
                None if error else "/run/visualization/bigstitcher"
            ),
        }
    )
    assert not controller._recovery_required
    assert "Slab complete" in view.status.get()
    assert (error or "/run/visualization/bigstitcher") in view.status.get()


def test_live_sampling_callback_is_bounded_by_popup_lifetime_and_busy_state():
    controller, _, view, _ = sampling_ui()
    controller._busy = True
    controller._update_sampling_feedback()
    assert view.sampling_summary.get() == ""
    controller._busy = False
    controller._schedule_sampling_update()
    controller.close_popup()
    controller._update_sampling_feedback()
    assert view.sampling_summary.get() == ""


def test_optical_edits_are_per_view_and_invalidate_preview():
    calibration = make_calibration().to_dict()
    other = copy.deepcopy(calibration["views"][0])
    other["view_id"] = "right"
    calibration["views"].append(other)
    controller, parent, view, _ = make_controller({"calibration": calibration})
    controller._preview_settings = {"output_directory": "/run"}
    controller._execution_allowed = True
    view.optical_variables["center_um"].set("1, 2, 3")
    assert controller._preview_settings is None
    view.optical_variables["view_id"].set("right")
    assert view.optical_variables["center_um"].get() == "0.0, 0.0, 0.0"
    view.optical_variables["center_um"].set("4, 5, 6")
    view.optical_variables["view_id"].set("left")
    assert view.optical_variables["center_um"].get() == "1.0, 2.0, 3.0"
    document = controller._collect_settings()["optical_geometry"]
    assert [v["center_um"] for v in document["views"]] == [[1, 2, 3], [4, 5, 6]]
    view.optical_variables["center_um"].set("bad")
    assert not controller.preview()
    parent.execute.assert_not_called()
    view.optical_variables["view_id"].set("right")
    assert view.optical_variables["view_id"].get() == "left"
    assert "Correct this view" in view.status.get()


def test_neuroglancer_opt_in_round_trips_and_reports_export_failure():
    controller, _, view, _ = make_controller({"save_neuroglancer": True})
    assert view.variables["save_neuroglancer"].get() == "yes"
    assert controller._collect_settings()["save_neuroglancer"] is True
    controller._request_id = "run"
    controller._apply_status(
        {"request_id": "run", "status": "complete", "visualization_error": "disk full"}
    )
    assert "Visualization: disk full" in view.status.get()
    assert not controller._busy


@pytest.mark.parametrize("saved_optical", ["invalid", {}, {"views": []}])
def test_invalid_saved_optical_geometry_can_be_repaired_without_crashing(saved_optical):
    controller, parent, view, _ = make_controller(
        {
            "calibration": make_calibration().to_dict(),
            "optical_geometry": saved_optical,
        }
    )
    assert "Saved optical geometry is invalid" in view.status.get()
    assert not controller.preview()
    parent.execute.assert_not_called()
    assert controller.apply_optical_view()
    assert controller._optical_load_error is None
    assert controller._collect_settings()["optical_geometry"]["views"]


def test_optical_save_load_uses_worker_and_restores_document(tmp_path, monkeypatch):
    import navigate.controller.sub_controllers.continuous_slab as module

    controller, parent, view, queued = make_controller(
        {"calibration": make_calibration().to_dict()}
    )
    path = tmp_path / "optical.json"
    controller.optical_preset()
    monkeypatch.setattr(
        module.filedialog, "asksaveasfilename", lambda **kwargs: str(path)
    )
    controller.save_optical_geometry()
    assert not path.exists()
    worker = parent.threads_pool.createThread.call_args.args[1]
    thread = threading.Thread(target=worker)
    thread.start()
    thread.join()
    assert path.exists()
    for callback, args in queued:
        callback(*args)
    queued.clear()
    original = json.loads(path.read_text())
    view.optical_variables["angle_xz_deg"].set("-30")
    monkeypatch.setattr(
        module.filedialog, "askopenfilename", lambda **kwargs: str(path)
    )
    controller.load_optical_geometry()
    worker = parent.threads_pool.createThread.call_args.args[1]
    thread = threading.Thread(target=worker)
    thread.start()
    thread.join()
    for callback, args in queued:
        callback(*args)
    assert controller._collect_settings()["optical_geometry"] == original


def test_optical_load_decodes_utf8_independently_of_windows_locale(
    tmp_path, monkeypatch
):
    from pathlib import Path
    import navigate.controller.sub_controllers.continuous_slab as module

    controller, parent, _, queued = make_controller(
        {"calibration": make_calibration().to_dict()}
    )
    document = nominal_optics()
    document["views"][0]["camera_identity"] = "Camera µ ±"
    document["views"][0]["qualification"].update(
        method="Beads ±0.1 µm", evidence="測定"
    )
    path = tmp_path / "unicode-optics.json"
    path.write_text(json.dumps(document, ensure_ascii=False), encoding="utf-8")
    original_read_text = Path.read_text

    def windows_read_text(self, encoding=None, errors=None):
        return original_read_text(self, encoding=encoding or "cp1252", errors=errors)

    monkeypatch.setattr(Path, "read_text", windows_read_text)
    monkeypatch.setattr(
        module.filedialog, "askopenfilename", lambda **kwargs: str(path)
    )
    controller.load_optical_geometry()
    worker = parent.threads_pool.createThread.call_args.args[1]
    thread = threading.Thread(target=worker)
    thread.start()
    thread.join()
    for callback, args in queued:
        callback(*args)
    settings = controller._collect_settings()
    assert settings["optical_geometry"] == document
    assert settings["optical_geometry_source"] == "explicit"


def test_neuroglancer_launcher_does_not_read_tk_on_worker(tmp_path, monkeypatch):
    import subprocess
    import navigate.controller.sub_controllers.continuous_slab as module

    controller, parent, view, queued = make_controller(
        {"output_directory": str(tmp_path)}
    )
    package = tmp_path / "visualization" / "neuroglancer"
    package.mkdir(parents=True)
    (package / "sources.json").write_text("{}")
    process = MagicMock()
    process.poll.return_value = None
    process.wait.return_value = 0
    monkeypatch.setattr(module.importlib.util, "find_spec", lambda name: object())
    monkeypatch.setattr(
        module, "wait_for_viewer_ready", lambda *args: "http://127.0.0.1:1234/v/test/"
    )
    launch = MagicMock(return_value=process)
    monkeypatch.setattr(module.subprocess, "Popen", launch)
    controller.open_neuroglancer()
    launch.assert_not_called()
    worker = parent.threads_pool.createThread.call_args.args[1]
    thread = threading.Thread(target=worker)
    thread.start()
    thread.join()
    assert launch.call_args.args[0][-2:] == [str(tmp_path), "--exit-on-stdin-eof"]
    assert launch.call_args.kwargs["stdin"] is subprocess.PIPE
    for callback, args in queued:
        callback(*args)
    assert "Neuroglancer ready" in view.status.get()
    parent.execute.assert_not_called()


def test_neuroglancer_stop_closes_only_owned_process_stdin_off_tk():
    controller, parent, view, queued = make_controller()
    process = MagicMock()
    process.poll.return_value = None
    parent._slab_viewer_process = process
    process.wait.return_value = 0
    controller.stop_neuroglancer()
    process.terminate.assert_not_called()
    worker = parent.threads_pool.createThread.call_args.args[1]
    thread = threading.Thread(target=worker)
    thread.start()
    thread.join()
    process.stdin.close.assert_called_once()
    process.terminate.assert_not_called()
    process.wait.assert_called_once_with(timeout=10)
    assert parent._slab_viewer_process is None
    for callback, args in queued:
        callback(*args)
    assert "dataset released" in view.status.get()


def test_viewer_exit_monitor_survives_edits_and_refreshes_controls():
    controller, parent, view, _ = make_controller()
    process = MagicMock()
    process.poll.return_value = None
    parent._slab_viewer_process = process
    view.popup.after.return_value = "viewer-timer"
    controller._check_viewer_process()
    assert controller._viewer_after_id == "viewer-timer"
    view.variables["spacing_um"].set("2")
    assert controller._viewer_after_id == "viewer-timer"
    process.poll.return_value = 1
    process.returncode = 1
    controller._check_viewer_process()
    assert parent._slab_viewer_process is None
    assert view.buttons["stop_neuroglancer"].options["state"] == "disabled"
    assert "release is not confirmed" in view.status.get()


@pytest.mark.parametrize(
    "mode,label,rate",
    [
        ("interleaved", "Interleaved A + B", "75"),
        ("path_a", "Camera A", "37.5"),
        ("path_b", "Camera B", "37.5"),
    ],
)
def test_path_selection_round_trips_per_camera_rate(tmp_path, mode, label, rate):
    from navigate.tools.simulate_dual_slab import example_settings

    settings = example_settings(tmp_path)
    settings["path_mode"] = mode
    controller, _, view, _ = make_controller(settings)
    assert view.variables["path_mode"].get() == label
    assert float(view.variables["frame_rate_hz"].get()) == float(rate)
    view.variables["view_ids"].set("old")
    view.variables["view_groups"].set("old,")
    collected = controller._collect_settings()
    assert collected["path_mode"] == mode
    assert collected["request"]["frame_rate_hz"] == 37.5
    assert not collected["request"]["view_ids"]
    assert not collected["request"].get("view_groups")


def test_pair_dashboard_uses_help_area_and_restores_it(ui) -> None:
    from navigate.view.popups.continuous_slab_popup import ContinuousSlabPopup

    controller, _, view, _ = ui
    ready(ui)
    assert controller.acquire()
    view.live_summary = Variable()
    view.help_text = Variable()
    view.guidance = Widget()
    view.show_telemetry = ContinuousSlabPopup.show_telemetry.__get__(view)
    data = dict(
        edges=dict(enc=12, sync=1, At=12, Bt=12, Ax=12, Bx=11),
        cameras=[11, 10],
        min_gap_ms=1.11,
        verified_pairs=9,
        imaging_seconds_left=12.3,
        saved=19,
        batch_frames=120,
        backlog=2,
        staging=2,
        capacity=20,
        free_bytes=1e12,
        bytes_per_second=1.4e9,
        encoded_bytes_per_second=8.1e8,
        fps=[37.5, 37.5],
    )
    controller._apply_status(
        dict(request_id=controller._request_id, status="progress", telemetry=data)
    )
    for part in (
        "B 37.5 Hz",
        "ENC 12",
        "1.11 ms",
        "19/120",
        "queued 2",
        "2/20",
        "1400 MB/s raw",
        "810 MB/s compressed",
        "1000.0 GB",
        "12.3 s",
    ):
        assert part in view.live_summary.get()
    controller._apply_status(dict(request_id=controller._request_id, status="complete"))
    assert view.guidance.options["textvariable"] is view.help_text


def test_lossless_compression_preference_invalidates_preview_and_persists(ui) -> None:
    """Preserve the opt-in even when unrelated form edits prevent preview."""
    controller, parent, view, _ = ui
    assert not controller._collect_settings()["compress_pixels"]
    ready(ui)
    view.variables["compress_pixels"].set("yes")
    assert controller._preview_settings is None
    view.variables["exposure_time_ms"].set("")
    controller.close_popup()
    settings = parent.configuration["experiment"]["ContinuousSlab"]
    assert settings["compress_pixels"] is True
    reopened, _, _, _ = make_controller(settings)
    assert reopened._collect_settings()["compress_pixels"] is True
