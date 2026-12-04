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


def make_controller(settings=None):
    view = SimpleNamespace(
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
                "browse_output",
            )
        },
        popup=MagicMock(),
        status=Variable(),
        calibration_summary=Variable(),
        preview_summary=Variable(),
        set_busy=MagicMock(),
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
            "experiment": {
                "ContinuousSlab": settings or {},
                "MicroscopeState": {"channels": {"channel_2": {"is_selected": True}}},
            }
        },
        execute=MagicMock(),
        _run_on_main_thread=dispatch,
    )
    controller = ContinuousSlabController(view, parent)
    parent.continuous_slab_controller = controller
    return controller, parent, view, queued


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


def test_default_synthetic_setup_uses_selected_channels_and_requires_preview(ui):
    controller, parent, view, _ = ui
    assert view.variables["backend"].get() == "synthetic"
    assert view.variables["channels"].get() == "channel_2"
    assert view.buttons["acquire"].options["state"] == "disabled"
    assert not controller.acquire() and not controller.preview()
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
    response = ready(ui)
    frozen = copy.deepcopy(response["preview"]["normalized_settings"])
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
