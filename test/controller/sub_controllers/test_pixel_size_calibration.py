"""Main-thread UI, cancellation ordering and explicit calibration acceptance."""

import copy
import threading
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import yaml

from navigate.controller.controller import Controller
from navigate.controller.sub_controllers.multiposition import MultiPositionController
from navigate.controller.sub_controllers.pixel_size_calibration import (
    PixelSizeCalibrationController,
)


class Variable:
    def __init__(self, value=""):
        self.value = value
        self.owner = threading.get_ident()
        self.callbacks = []

    def get(self):
        assert threading.get_ident() == self.owner
        return self.value

    def set(self, value):
        assert threading.get_ident() == self.owner
        self.value = value
        for callback in self.callbacks:
            callback()

    def trace_add(self, mode, callback):
        self.callbacks.append(callback)


@pytest.fixture
def popup(tmp_path):
    jobs, ui = [], []
    owner = threading.get_ident()

    def dispatch(callback, *args, **kwargs):
        if threading.get_ident() == owner:
            return callback(*args)
        ui.append((callback, args))

    view = SimpleNamespace(
        variables={
            name: Variable(value)
            for name, value in dict(
                axis="x",
                channel="channel_1",
                start=0,
                step=2,
                distance=20,
                average=2,
                settle=0,
                backlash=0,
                reverse=True,
                return_to_start=True,
            ).items()
        },
        inputs={name: Mock() for name in ("axis", "channel")},
        buttons={
            name: Mock()
            for name in ("current", "run", "cancel", "accept", "reject", "close")
        },
        context=Variable(),
        status=Variable(),
        popup=Mock(),
        plot=Mock(),
        set_busy=Mock(),
    )
    configuration = {
        "configuration": {
            "microscopes": {"scope": {"zoom": {"pixel_size": {"1x": 0.5}}}}
        },
        "experiment": {
            "MicroscopeState": {
                "microscope_name": "scope",
                "zoom": "1x",
                "channels": {"channel_1": {"is_selected": True}},
            },
            "CameraParameters": {"scope": {"x_pixels": 256, "y_pixels": 256}},
        },
    }
    path = tmp_path / "custom.yaml"
    path.write_text(yaml.safe_dump(configuration["configuration"]))
    bar = SimpleNamespace(
        is_acquiring=False, view=SimpleNamespace(acquire_btn=Mock(), pull_down=Mock())
    )

    def set_mode(mode):
        assert threading.get_ident() == owner
        if mode == "stop":
            bar.is_acquiring = False

    menu = Mock()
    menu.index.return_value = 0
    menu.type.return_value = "cascade"
    menu.entrycget.return_value = "normal"
    parent = SimpleNamespace(
        manager=SimpleNamespace(dict=dict, list=list),
        configuration=configuration,
        configuration_path=path,
        configuration_controller=SimpleNamespace(
            stage_axes=["x", "y", "z", "theta", "f"],
            get_stage_position_limits=lambda suffix: {
                axis: -1000 if suffix == "_min" else 1000 for axis in ("x", "y", "z")
            },
        ),
        acquire_bar_controller=bar,
        view=SimpleNamespace(menubar=menu),
        set_mode_of_sub=set_mode,
        register_event_listener=Mock(),
        _set_autofocus_acquisition_state=Mock(),
        _run_on_main_thread=dispatch,
        threads_pool=SimpleNamespace(
            createThread=lambda resource, worker, **kw: jobs.append(
                (resource, worker, kw.get("args", ()))
            )
        ),
        model=SimpleNamespace(
            get_stage_position=Mock(return_value={"x_pos": 12}), run_command=Mock()
        ),
        update_experiment_setting=Mock(return_value=""),
        execute=Mock(),
        capture_image=Mock(),
        camera_setting_controller=SimpleNamespace(calculate_physical_dimensions=Mock()),
    )
    controller = PixelSizeCalibrationController(view, parent)
    parent.pixel_size_calibration_controller = controller
    run_worker(jobs, ui)
    return controller, parent, view, jobs, ui


def run_worker(jobs, ui):
    resource, worker, args = jobs.pop(0)
    assert resource == "model"
    errors = []

    def run():
        try:
            worker(*args)
        except BaseException as error:
            errors.append(error)

    thread = threading.Thread(target=run)
    thread.start()
    thread.join(5)
    assert not thread.is_alive()
    assert not errors
    while ui:
        callback, args = ui.pop(0)
        callback(*args)


def complete(controller):
    controller.request_id = "request"
    payload = {
        "request_id": "request",
        "status": "complete",
        "binning": [2, 2],
        "settings": {"microscope": "scope", "zoom": "1x"},
        "result": {
            "acceptable": True,
            "pixel_size_um": 0.42,
            "fits": [],
            "samples": [],
        },
    }
    controller.handle_event(payload)
    return payload


def test_start_freezes_settings_without_calling_model_on_tk(popup):
    controller, parent, view, jobs, _ = popup
    assert view.variables["start"].get() == 12
    controller.start()
    assert controller.busy and parent.acquire_bar_controller.is_acquiring
    resource, worker, args = jobs.pop()
    assert resource == "camera" and worker == parent.capture_image
    assert args[:2] == ("pixel_size_calibration", "pixel_size_calibration")
    frozen = copy.deepcopy(args[2])
    view.variables["start"].set(200)
    assert args[2] == frozen
    assert args[2]["start"] == 12


@pytest.mark.parametrize("reverse, average, expected", [(False, 1, 6), (True, 3, 36)])
def test_progress_total_uses_scan_endpoint_passes_and_averaging(
    popup, reverse, average, expected
):
    controller, parent, view, _, _ = popup
    state = parent.configuration["experiment"]["MicroscopeState"]
    state.update(number_z_steps=100, timepoints=10, is_multiposition=True)
    state["channels"]["channel_2"] = {"is_selected": True}
    view.variables["step"].set(2)
    view.variables["distance"].set(9)  # The final step is shorter.
    view.variables["reverse"].set(reverse)
    view.variables["average"].set(average)
    controller.start()
    assert controller.expected_frames == expected
    view.variables["average"].set(10)
    assert controller.expected_frames == expected


def test_preview_uses_only_calibration_channel_without_relabeling_experiment(popup):
    controller, parent, view, _, _ = popup
    state = parent.configuration["experiment"]["MicroscopeState"]
    state["image_mode"] = "z-stack"
    state["number_z_steps"] = 100
    state["channels"]["channel_2"] = {"is_selected": True}
    view.variables["channel"].set("channel_2")
    controller.start()
    parent.camera_view_controller = Mock()
    parent.mip_setting_controller = Mock()
    parent._set_autofocus_acquisition_state = Mock()
    parent.camera_setting_controller.update_readout_time = Mock()
    Controller._on_capture_started(parent, "scope")
    parent._set_autofocus_acquisition_state.assert_called_with("calibrating")
    display = parent.camera_view_controller.initialize_non_live_display.call_args.args[
        0
    ]
    assert display["image_mode"] == "live"
    assert display["channels"]["channel_2"]["is_selected"]
    assert not display["channels"]["channel_1"]["is_selected"]
    assert state["image_mode"] == "z-stack"
    assert state["number_z_steps"] == 100
    assert state["channels"]["channel_1"]["is_selected"]


def test_reject_never_writes_or_updates_configuration(popup):
    controller, parent, _, jobs, _ = popup
    complete(controller)
    original = parent.configuration_path.read_bytes()
    controller.reject()
    assert controller.measurement is None and not jobs
    assert parent.configuration_path.read_bytes() == original
    assert (
        parent.configuration["configuration"]["microscopes"]["scope"]["zoom"][
            "pixel_size"
        ]["1x"]
        == 0.5
    )


def test_accept_persists_before_applying_live_value_and_fov(popup):
    controller, parent, _, jobs, ui = popup
    complete(controller)
    controller.accept()
    assert controller.busy and controller.saving
    zoom = parent.configuration["configuration"]["microscopes"]["scope"]["zoom"]
    assert zoom["pixel_size"]["1x"] == 0.5
    run_worker(jobs, ui)
    assert not controller.busy
    zoom = parent.configuration["configuration"]["microscopes"]["scope"]["zoom"]
    assert zoom["pixel_size"]["1x"] == 0.42
    assert "pixel_size_calibration" not in zoom
    assert (
        yaml.safe_load(parent.configuration_path.read_text())["microscopes"]["scope"][
            "zoom"
        ]["pixel_size"]["1x"]
        == 0.42
    )
    camera = parent.configuration["experiment"]["CameraParameters"]["scope"]
    assert camera["fov_x"] == pytest.approx(256 * 0.42)
    parent.camera_setting_controller.calculate_physical_dimensions.assert_called_once()


def test_failed_save_keeps_old_live_value_and_allows_retry(popup, monkeypatch):
    controller, parent, view, jobs, ui = popup
    complete(controller)
    monkeypatch.setattr(
        "navigate.controller.sub_controllers.pixel_size_calibration.save_pixel_size_calibration",
        Mock(side_effect=OSError("read only")),
    )
    controller.accept()
    run_worker(jobs, ui)
    assert "read only" in view.status.get()
    assert not controller.busy
    assert controller.measurement is not None
    assert (
        parent.configuration["configuration"]["microscopes"]["scope"]["zoom"][
            "pixel_size"
        ]["1x"]
        == 0.5
    )


def test_cancel_holds_controls_until_capture_and_stop_both_finish(popup):
    controller, parent, _, jobs, ui = popup
    controller.start()
    jobs.clear()  # Capture worker is already running in this scenario.
    controller.cancel()
    assert parent.pixel_size_calibration_cancelled
    controller.capture_finished()
    assert controller.busy
    run_worker(jobs, ui)
    parent.model.run_command.assert_called_once_with("pixel_size_calibration_cancel")
    assert not controller.busy
    complete(controller)  # A late complete event cannot revive a cancelled result.
    assert controller.measurement is None


@pytest.mark.parametrize("action", ["close", "exit"])
def test_stop_error_after_capture_releases_controls_and_finishes_request(popup, action):
    controller, parent, view, jobs, ui = popup
    controller.start()
    jobs.clear()
    parent.model.run_command.side_effect = RuntimeError("stop RPC failed")
    if action == "close":
        controller.close()
    else:
        controller.block_command("exit")
    controller.capture_finished()
    assert controller.busy

    run_worker(jobs, ui)

    assert not controller.busy and not controller._stop_pending
    assert not parent.acquire_bar_controller.is_acquiring
    assert "stop RPC failed" in view.status.get()
    assert "Retry" not in view.status.get()
    if action == "close":
        view.popup.withdraw.assert_called_once()
    else:
        parent.execute.assert_called_once_with("exit")


def test_cancel_before_camera_worker_never_prepares_or_starts_hardware(popup):
    controller, parent, _, jobs, ui = popup
    controller.start()
    jobs.clear()
    controller.cancel()
    run_worker(jobs, ui)
    assert controller.busy
    parent.model.prepare_camera_buffers = Mock()
    assert (
        Controller._start_model_capture(parent, "pixel_size_calibration", {}) is False
    )
    parent.model.prepare_camera_buffers.assert_not_called()
    controller.capture_finished()
    assert not controller.busy


@pytest.mark.parametrize(
    "command",
    ["resolution", "slab_acquire", "autofocus", "acquire", "update_setting", "stage"],
)
def test_busy_calibration_blocks_competing_commands(popup, command):
    controller, parent, _, jobs, _ = popup
    controller.start()
    jobs.clear()
    Controller.execute(parent, command)
    assert not jobs
    assert controller.busy


def test_add_position_during_calibration_skips_blocked_read(popup):
    controller, parent, _, jobs, _ = popup
    controller.start()
    jobs.clear()
    parent.execute = Controller.execute.__get__(parent)
    parent.stage_controller = Mock()
    panel = MultiPositionController.__new__(MultiPositionController)
    panel.parent_controller = parent
    panel.append_position = Mock()

    panel.add_stage_position()

    panel.append_position.assert_not_called()
    parent.stage_controller.get_position.assert_not_called()
    assert controller.busy and not jobs

    controller.capture_finished()
    parent.stage_controller.get_position.return_value = {"x": 12, "y": 34}
    panel.add_stage_position()
    panel.append_position.assert_called_once_with({"x": 12, "y": 34})


def test_close_cancels_then_hides_without_premature_release(popup):
    controller, _, view, jobs, ui = popup
    controller.start()
    jobs.clear()
    controller.close()
    view.popup.withdraw.assert_not_called()
    run_worker(jobs, ui)
    assert controller.busy
    controller.capture_finished()
    view.popup.withdraw.assert_called_once()


def test_foreign_event_and_changed_target_cannot_save(popup):
    controller, parent, _, jobs, _ = popup
    payload = complete(controller)
    controller.measurement = None
    controller.handle_event({**payload, "request_id": "old"})
    assert controller.measurement is None
    complete(controller)
    parent.configuration["experiment"]["MicroscopeState"]["zoom"] = "2x"
    controller.accept()
    assert not jobs


def test_bad_inputs_and_pending_settings_never_reserve_hardware(popup):
    controller, parent, view, jobs, _ = popup
    view.variables["distance"].set("nan")
    controller.start()
    assert not controller.busy and not jobs
    view.variables["distance"].set("20")
    parent._camera_settings_pending = 1
    controller.start()
    assert not controller.busy and not jobs


@pytest.mark.parametrize("pending", ["_stage_servo_pending", "_stage_home_active"])
def test_calibration_waits_for_servo_settings_and_homing(popup, pending):
    controller, parent, view, jobs, _ = popup
    setattr(parent, pending, 1)
    Controller.execute(parent, "pixel_size_calibration")
    assert not controller.busy and not jobs
    assert "pending stage or device settings" in view.status.get()
    parent.update_experiment_setting.assert_not_called()

    setattr(parent, pending, 0)
    Controller.execute(parent, "pixel_size_calibration")
    assert controller.busy and jobs


def test_autofocus_style_channel_labels_and_bounds_validation(popup):
    controller, parent, view, jobs, _ = popup
    assert view.variables["channel"].get() == "CH1"
    view.variables["backlash"].set(2000)
    controller.start()
    assert not controller.busy and not jobs
    assert "limits" in view.status.get()
    view.variables["backlash"].set(0)
    controller.start()
    assert jobs[-1][2][2]["channel"] == "channel_1"


def test_main_stop_button_cancels_calibration_even_with_slab_mode_selected(popup):
    from navigate.controller.sub_controllers.acquire_bar import AcquireBarController

    controller, parent, _, _, _ = popup
    controller.start()
    bar = SimpleNamespace(parent_controller=parent, mode="continuous-slab")
    AcquireBarController.launch_popup_window(bar)
    parent.execute.assert_called_once_with("stop_acquire")


def test_worker_queue_failure_allows_readback_and_cancellation_retry(popup):
    controller, parent, view, _, _ = popup
    parent.threads_pool.createThread = Mock(
        side_effect=RuntimeError("queue unavailable")
    )
    controller.use_current_position()
    assert not controller._reading_position
    assert "queue unavailable" in view.status.get()
    controller.busy = True
    controller.cancel()
    assert controller.busy and not controller._stop_pending
    assert "Retry Cancel" in view.status.get()


def test_opening_during_acquisition_does_not_default_to_zero_coordinate(popup):
    controller, parent, view, jobs, _ = popup
    parent.configuration["gui"] = {}  # No saved coordinate to restore.
    parent.acquire_bar_controller.is_acquiring = True
    controller.target = None
    controller.showup()
    assert view.variables["start"].get() == ""
    assert not jobs


def test_model_preflight_precedes_camera_preparation(popup):
    _, parent, _, _, _ = popup
    parent.model.run_command.side_effect = ValueError("Wait for zoom change")
    parent.model.prepare_camera_buffers = Mock()
    with pytest.raises(ValueError, match="zoom change"):
        Controller._start_model_capture(parent, "pixel_size_calibration", {})
    parent.model.run_command.assert_called_once_with(
        "pixel_size_calibration_validate", {}
    )
    parent.model.prepare_camera_buffers.assert_not_called()


def test_axis_change_clears_old_coordinate_before_fresh_readback(popup):
    controller, parent, view, jobs, ui = popup
    view.variables["axis"].set("y")
    parent.model.get_stage_position.return_value = {"x_pos": 12, "y_pos": -300}
    callback = view.inputs["axis"].bind.call_args.args[1]
    callback()
    assert view.variables["start"].get() == ""
    controller.start()
    assert not controller.busy
    run_worker(jobs, ui)
    assert view.variables["start"].get() == -300


def test_axis_change_ignores_previous_axis_readback(popup):
    controller, _, view, jobs, ui = popup
    controller.use_current_position()
    view.variables["axis"].set("y")
    controller.axis_changed()
    run_worker(jobs, ui)
    assert view.variables["start"].get() == ""
    controller.start()
    assert not controller.busy and not jobs


def test_accept_detaches_inherited_zoom_proxy(popup):
    from multiprocessing import Manager

    from navigate.config.config import update_config_dict

    controller, parent, _, jobs, ui = popup
    with Manager() as manager:
        shared = manager.dict()
        update_config_dict(manager, shared, "configuration", parent.configuration)
        parent.manager = manager
        parent.configuration = shared["configuration"]
        scopes = parent.configuration["configuration"]["microscopes"]
        shared_zoom = scopes["scope"]["zoom"]
        scopes["parent"] = manager.dict({"zoom": shared_zoom})
        complete(controller)
        controller.accept()
        run_worker(jobs, ui)
        assert scopes["scope"]["zoom"]["pixel_size"]["1x"] == 0.42
        assert scopes["parent"]["zoom"]["pixel_size"]["1x"] == 0.5
        assert "pixel_size_calibration" not in scopes["parent"]["zoom"]
        # The replacement remains a nested shared mapping for model reads and
        # future calibrations, rather than an untracked local dictionary copy.
        scopes["scope"]["zoom"]["pixel_size"]["1x"] = 0.43
        assert scopes["scope"]["zoom"]["pixel_size"]["1x"] == 0.43


def test_completion_displays_warnings_without_disabling_acceptance(popup):
    controller, parent, view, jobs, _ = popup
    payload = complete(controller)
    payload["result"]["warnings"] = ["Reversal offset; slopes agree."]
    controller.handle_event(payload)
    assert "Warnings: Reversal offset; slopes agree." in view.status.get()
    assert controller.measurement["result"]["acceptable"]


def test_showup_raises_popup_without_global_topmost(popup):
    controller, parent, view, jobs, _ = popup
    view.popup.reset_mock()
    controller.showup()
    view.popup.attributes.assert_called_once_with("-topmost", False)
    view.popup.deiconify.assert_called_once_with()
    view.popup.lift.assert_called_once_with()
    view.popup.showup.assert_not_called()


def test_preferences_restore_per_target_and_survive_yaml_roundtrip(popup):
    controller, parent, view, jobs, _ = popup
    expected = dict(
        axis="y",
        channel="CH2",
        start="123",
        step="3",
        distance="-30",
        settle="1",
        average="2",
        backlash="4",
        reverse=False,
        return_to_start=False,
    )
    channels = parent.configuration["experiment"]["MicroscopeState"]["channels"]
    channels["channel_2"] = {"is_selected": True}
    for key, value in expected.items():
        view.variables[key].set(value)
    parent.configuration["gui"] = yaml.safe_load(
        yaml.safe_dump(parent.configuration["gui"])
    )
    controller.target = None  # Simulate a newly created popup after restart.
    controller.showup()
    assert {k: v.get() for k, v in view.variables.items()} == expected
    assert not jobs  # Restoring a coordinate does not query or move hardware.
    parent.configuration["configuration"]["microscopes"]["scope"]["zoom"]["pixel_size"][
        "2x"
    ] = 0.25
    parent.configuration["experiment"]["MicroscopeState"]["zoom"] = "2x"
    controller.showup()
    assert view.variables["axis"].get() == "x"
    assert view.variables["reverse"].get() is True
    assert (
        parent.configuration["gui"]["pixel_size_calibration"]["scope"]["1x"] == expected
    )


def test_invalid_saved_preferences_fall_back(popup):
    controller, parent, view, jobs, _ = popup
    parent.configuration["gui"] = {
        "pixel_size_calibration": {
            "scope": {
                "1x": dict(
                    axis="theta",
                    channel="CH99",
                    start="123",
                    step="nan",
                    distance="0",
                    settle="-1",
                    average="1.5",
                    backlash="bad",
                    reverse="false",
                )
            }
        }
    }
    controller.target = None
    controller.showup()
    assert view.variables["axis"].get() == "x"
    assert view.variables["channel"].get() == "CH1"
    assert view.variables["start"].get() == ""
    assert view.variables["step"].get() == "2.56"
    assert view.variables["distance"].get() == "25.6"
    assert view.variables["reverse"].get() is True
    assert len(jobs) == 1  # Existing default coordinate-read behavior, mocked.


@pytest.mark.parametrize(
    "saved", [None, [], "invalid", {"scope": None}, {"scope": {"1x": []}}]
)
def test_malformed_preferences_use_defaults(popup, saved):
    controller, parent, view, jobs, _ = popup
    parent.configuration["gui"] = {"pixel_size_calibration": saved}
    controller.target = None
    controller.showup()
    assert view.variables["axis"].get() == "x"
    assert view.variables["step"].get() == "2.56"
    view.variables["settle"].set("1")
    assert (
        parent.configuration["gui"]["pixel_size_calibration"]["scope"]["1x"]["settle"]
        == "1"
    )
