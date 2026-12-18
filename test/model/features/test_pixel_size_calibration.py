"""Calibration motion, acquisition ordering and failure recovery without devices."""

from queue import Queue
import threading
import time
from types import SimpleNamespace
from unittest.mock import Mock

import numpy as np
import pytest
from scipy.ndimage import gaussian_filter, shift

from navigate.model.features.feature_container import load_features
from navigate.model.features.pixel_size_calibration import (
    PixelSizeCalibration,
    start_pixel_size_calibration,
)
from navigate.model.devices.camera.format import CameraImageFormat
from navigate.model.model import ASIModel, Model


@pytest.fixture
def scan():
    settings = dict(
        microscope="scope",
        zoom="1x",
        channel="channel_1",
        request_id="one",
        axis="x",
        start=10,
        step=2,
        distance=20,
        settle=0,
        average=2,
        backlash=3,
        reverse=True,
        return_to_start=True,
    )
    stage = SimpleNamespace(stage_limits=True, x_min=-100, x_max=100)
    scope = SimpleNamespace(
        stages={"x": stage},
        prepare_channel=Mock(),
        camera=SimpleNamespace(
            get_image_format=lambda: CameraImageFormat("uint16", 16)
        ),
    )
    model = SimpleNamespace(
        active_microscope_name="scope",
        active_microscope=scope,
        stop_acquisition=False,
        is_acquiring=False,
        frame_id=0,
        event_queue=Queue(),
        data_buffer=[np.zeros((256, 256))],
    )
    model.configuration = {
        "configuration": {
            "microscopes": {"scope": {"zoom": {"pixel_size": {"1x": 0.5}}}}
        },
        "experiment": {
            "MicroscopeState": {
                "zoom": "1x",
                "channels": {"channel_1": {"is_selected": True}},
            },
            "CameraParameters": {
                "scope": {"x_pixels": 256, "y_pixels": 256, "binning": "1x1"}
            },
        },
    }
    position = {"x_pos": 4.0}

    def move(target, wait_until_done=False):
        assert wait_until_done
        position["x_pos"] = target["x_abs"]
        return True

    model.move_stage = Mock(side_effect=move)
    model.get_stage_position = Mock(side_effect=lambda **kwargs: dict(position))
    return model, settings, position


def test_signal_data_containers_pair_each_frame_and_restore_position(scan):
    model, settings, position = scan
    signal, data = load_features(
        model, [{"name": PixelSizeCalibration, "args": (settings,)}]
    )
    rng = np.random.default_rng(91)
    reference = gaussian_filter(rng.normal(size=(256, 256)), 1.6) * 400 + 1000
    frames = 0
    while not signal.end_flag:
        signal.run()
        displacement = (position["x_pos"] - settings["start"]) / 0.4
        model.data_buffer[0][:] = shift(
            reference, (displacement * 0.6, displacement * 0.8), cval=1000
        )
        data.run([0])
        signal.run(wait_response=True)
        frames += 1
        assert frames < 50
    assert frames == 44
    assert data.end_flag
    signal.cleanup()
    signal.cleanup()
    events = []
    while not model.event_queue.empty():
        name, payload = model.event_queue.get()
        if name == "pixel_size_calibration":
            events.append(payload)
    complete = [e for e in events if e["status"] == "complete"]
    assert len(complete) == 1
    result = complete[0]["result"]
    assert result["acceptable"], result["problems"]
    assert result["pixel_size_um"] == pytest.approx(0.4, rel=0.003)
    assert position["x_pos"] == 4.0
    targets = [call.args[0]["x_abs"] for call in model.move_stage.call_args_list]
    assert targets[0] == 7 and targets[12] == 33
    assert targets[-1] == 4
    model.active_microscope.prepare_channel.assert_called_once_with("channel_1")


@pytest.mark.parametrize(
    "field,value",
    [
        ("distance", 80),
        ("backlash", 200),
        ("axis", "theta"),
        ("settle", float("nan")),
        ("average", 1.5),
        ("zoom", "2x"),
    ],
)
def test_invalid_plan_does_not_move_or_open_camera(scan, field, value):
    model, settings, _ = scan
    settings[field] = value
    model.prepare_acquisition = Mock()
    with pytest.raises(ValueError):
        start_pixel_size_calibration(model, settings)
    model.move_stage.assert_not_called()
    model.prepare_acquisition.assert_not_called()
    assert not model.is_acquiring


@pytest.mark.parametrize(
    "name,template",
    [
        ("Bidirectional", {"repeat": 1, "expand": 2}),
        ("Custom", {"repeat": "timepoints", "expand": 1}),
    ],
)
def test_multiframe_waveforms_fail_preflight_before_devices(scan, name, template):
    model, settings, _ = scan
    state = model.configuration["experiment"]["MicroscopeState"]
    state.update(waveform_template=name, timepoints=3)
    model.configuration["waveform_templates"] = {name: template}
    model.prepare_acquisition = Mock()
    with pytest.raises(ValueError, match="one camera trigger"):
        Model.run_command(model, "pixel_size_calibration_validate", settings)
    assert state["waveform_template"] == name
    model.prepare_acquisition.assert_not_called()
    model.get_stage_position.assert_not_called()
    model.move_stage.assert_not_called()
    model.active_microscope.prepare_channel.assert_not_called()


def test_single_trigger_template_allows_frame_averaging(scan):
    model, settings, _ = scan
    state = model.configuration["experiment"]["MicroscopeState"]
    state.update(waveform_template="Custom", timepoints=1)
    model.configuration["waveform_templates"] = {
        "Custom": {"repeat": "timepoints", "expand": 1}
    }
    assert settings["average"] == 2
    assert Model.run_command(model, "pixel_size_calibration_validate", settings)
    model.move_stage.assert_not_called()


def test_cancel_wakes_signal_wait_without_return_motion(scan):
    model, settings, _ = scan
    feature = PixelSizeCalibration(model, settings)
    feature.initialize()
    feature.signal()
    before = model.move_stage.call_count
    thread = threading.Thread(target=feature.response)
    thread.start()
    model.stop_acquisition = True
    thread.join(1)
    assert not thread.is_alive()
    feature.cleanup()
    assert model.move_stage.call_count == before
    assert model.event_queue.get()[1]["status"] == "failed"


@pytest.mark.parametrize("snap", [Model.snap_image, ASIModel.snap_zstack])
@pytest.mark.parametrize("phase", ["settling", "metadata"])
def test_cancellation_before_trigger_does_not_expose_camera_or_turn_on_laser(
    scan, monkeypatch, snap, phase
):
    model, settings, _ = scan
    settings["settle"] = 0.1 if phase == "settling" else 0
    frame_ready = threading.Event()
    model._pixel_size_calibration_frame_ready = frame_ready
    model.signal_container, model.data_container = load_features(
        model, [{"name": PixelSizeCalibration, "args": (settings, frame_ready)}]
    )
    model.data_buffer_positions = np.zeros((1, 5))
    model.logger = Mock()
    model.imaging_mode = "single"
    model.configuration["experiment"]["MicroscopeState"]["number_z_steps"] = 1
    model.is_data_thread_on = True
    model.available_image_count = 0
    model.number_of_frames = 1
    scope = model.active_microscope
    scope.turn_on_laser = Mock()
    scope.turn_off_lasers = Mock()
    scope.daq = SimpleNamespace(run_acquisition=Mock())

    def cancel_during_settling(_):
        model.stop_acquisition = True

    monkeypatch.setattr(
        "navigate.model.features.pixel_size_calibration.time.sleep",
        cancel_during_settling,
    )
    original_read = model.get_stage_position.side_effect

    def read_position(**kwargs):
        if phase == "metadata" and not kwargs.get("require_fresh", False):
            model.stop_acquisition = True
        return original_read(**kwargs)

    model.get_stage_position.side_effect = read_position
    snap(model)
    model.signal_container.cleanup()

    assert model.signal_container.is_closed
    assert not frame_ready.is_set()
    scope.daq.run_acquisition.assert_not_called()
    scope.turn_on_laser.assert_not_called()
    events = []
    while not model.event_queue.empty():
        events.append(model.event_queue.get())
    assert any(
        name == "pixel_size_calibration" and payload["status"] == "failed"
        for name, payload in events
    )


@pytest.mark.parametrize("cancel", [False, True])
def test_asi_calibration_daq_error_never_retries_exposure(scan, cancel):
    model, _, _ = scan
    model._pixel_size_calibration_frame_ready = threading.Event()
    model.data_buffer_positions = np.zeros((1, 5))
    model.logger = Mock()
    model.imaging_mode = "single"
    model.configuration["experiment"]["MicroscopeState"]["number_z_steps"] = 1
    scope = model.active_microscope
    scope.current_channel = 1
    scope.daq = SimpleNamespace(
        run_acquisition=Mock(), stop_acquisition=Mock(), prepare_acquisition=Mock()
    )

    def fail_daq():
        if cancel:
            model.stop_acquisition = True
            # Cleanup may clear the model hook before the DAQ error returns.
            model._pixel_size_calibration_frame_ready = None
        raise RuntimeError("DAQ failed")

    scope.daq.run_acquisition.side_effect = fail_daq
    ASIModel.snap_zstack(model)

    assert model.stop_acquisition
    scope.daq.run_acquisition.assert_called_once_with()
    scope.daq.stop_acquisition.assert_called_once_with()
    scope.daq.prepare_acquisition.assert_not_called()
    name, message = model.event_queue.get_nowait()
    assert name == "warning" and "error" in message


@pytest.mark.parametrize("cancel", [False, True])
def test_camera_timeout_starts_only_after_calibration_expects_a_frame(cancel):
    camera = SimpleNamespace(get_new_frame=Mock(return_value=[]))
    frame_ready = threading.Event()
    model = SimpleNamespace(
        camera_wait_iterations=2,
        stop_acquisition=False,
        ask_to_pause_data_thread=False,
        _pixel_size_calibration_frame_ready=frame_ready,
        _should_drain_signal_completed_frames=lambda: False,
        active_microscope=SimpleNamespace(camera=camera),
        logger=Mock(),
        event_queue=Queue(),
        pause_data_ready_lock=threading.Lock(),
        end_acquisition=Mock(),
        show_img_pipe=Mock(),
    )
    thread = threading.Thread(target=Model.run_data_process, args=(model,))
    thread.start()
    try:
        # Longer than the entire retry budget for an immediately empty poll.
        # A planned move/settle must not consume that budget.
        time.sleep(0.35)
        assert thread.is_alive()
        camera.get_new_frame.assert_not_called()
        if cancel:
            model.stop_acquisition = True
        else:
            frame_ready.set()
        thread.join(2)
        assert not thread.is_alive()
        if cancel:
            camera.get_new_frame.assert_not_called()
            assert model.event_queue.empty()
        else:
            assert camera.get_new_frame.call_count == 2
            name, message = model.event_queue.get_nowait()
            assert name == "warning" and "CAMERA TIMEOUT" in message
        model.end_acquisition.assert_called_once()
        model.show_img_pipe.send.assert_called_once_with("stop")
    finally:
        model.stop_acquisition = True
        frame_ready.set()
        thread.join(2)


@pytest.mark.parametrize("failure", ["move", "readback", "flat", "saturated", "frame"])
def test_failed_hardware_or_images_cannot_produce_an_acceptable_result(scan, failure):
    model, settings, _ = scan
    settings["average"] = 1
    feature = PixelSizeCalibration(model, settings)
    feature.initialize()
    if failure == "move":
        model.move_stage.return_value = False
        model.move_stage.side_effect = None
    elif failure == "readback":
        model.get_stage_position.side_effect = lambda **kwargs: {"x_pos": -10}
    if failure in ("move", "readback"):
        with pytest.raises(Exception):
            feature.signal()
    else:
        feature.signal()
        if failure == "saturated":
            model.data_buffer[0][:] = 65535
        feature.data([99] if failure == "frame" else [0])
    feature.cleanup()
    event = model.event_queue.get()[1]
    assert event["status"] == "failed"
    assert "result" not in event


def test_reverse_overshoot_checked_before_any_motion(scan):
    model, settings, _ = scan
    model.active_microscope.stages["x"].x_max = 31
    with pytest.raises(ValueError, match="limits"):
        PixelSizeCalibration(model, settings)
    model.move_stage.assert_not_called()


def test_cleanup_after_missing_frame_wakes_signal_without_return_motion(scan):
    model, settings, _ = scan
    settings["average"] = 1
    feature = PixelSizeCalibration(model, settings)
    feature.initialize()
    feature.frame_index = len(feature.trajectory) * feature.average - 1
    feature.signal()
    before = model.move_stage.call_count
    thread = threading.Thread(target=feature.response)
    thread.start()
    feature.cleanup()
    thread.join(1)
    assert not thread.is_alive()
    assert model.move_stage.call_count == before
    assert not feature.complete


def test_final_position_readback_failure_preserves_completed_measurement(scan):
    model, settings, _ = scan
    feature = PixelSizeCalibration(model, settings)
    feature.complete = True
    feature.result = {"acceptable": True, "pixel_size_um": 0.4}
    model.get_stage_position.side_effect = RuntimeError("Stage offline")

    feature.cleanup()
    feature.cleanup()

    name, warning = model.event_queue.get_nowait()
    assert name == "warning"
    assert "position display" in warning and "Stage offline" in warning
    name, payload = model.event_queue.get_nowait()
    assert name == "pixel_size_calibration" and payload["status"] == "complete"
    assert payload["result"] == feature.result
    assert model.event_queue.empty()
    model.move_stage.assert_not_called()


def test_resolution_change_excludes_calibration_before_hardware(scan):
    model, settings, _ = scan
    model._resolution_change_task = object()
    model.prepare_acquisition = Mock()
    with pytest.raises(RuntimeError, match="zoom change"):
        start_pixel_size_calibration(model, settings)
    model.prepare_acquisition.assert_not_called()


@pytest.mark.parametrize("failure", ["camera", "plugin", "feature"])
def test_cleanup_failure_releases_calibration_command_guard(scan, failure):
    model, _, _ = scan
    model._pixel_size_calibrating = True
    model._pixel_size_calibration_frame_ready = threading.Event()
    model.is_acquiring = True
    model.active_microscope.end_acquisition = Mock()
    model.active_microscope.update_stage_limits = Mock()
    model.microscopes = {"scope": model.active_microscope}
    model.virtual_microscopes = {}
    plugin = SimpleNamespace(end_acquisition_model=Mock())
    model.imaging_mode = "single"
    model.plugin_acquisition_modes = {"single": plugin}
    signal = SimpleNamespace(cleanup=Mock())
    model.signal_container = signal
    model.data_container = SimpleNamespace(cleanup=Mock())
    model.image_writer = None
    failing_cleanup = {
        "camera": model.active_microscope.end_acquisition,
        "plugin": plugin.end_acquisition_model,
        "feature": signal.cleanup,
    }[failure]
    failing_cleanup.side_effect = RuntimeError("cleanup failure")

    with pytest.raises(RuntimeError, match="cleanup failure"):
        Model.end_acquisition(model)

    assert not model._pixel_size_calibrating
    assert model._pixel_size_calibration_frame_ready is None
    assert not model.is_acquiring
    signal.cleanup.assert_called_once()
    name, warning = model.event_queue.get_nowait()
    assert name == "warning" and "cleanup failure" in warning
    Model.run_command(model, "stage_limits", True)
    model.active_microscope.update_stage_limits.assert_called_once_with(True)


def prepare_worker_model(model: SimpleNamespace) -> None:
    """Connect real acquisition cleanup/data-loop methods to the fake devices."""
    scope = model.active_microscope
    scope.end_acquisition = Mock()
    scope.set_stage_position_cache_policy = Mock()
    scope.camera.get_new_frame = Mock(return_value=[])
    model.virtual_microscopes = {}
    model.plugin_acquisition_modes = {}
    model.prepare_acquisition = Mock(return_value=True)
    model.end_acquisition = lambda: Model.end_acquisition(model)
    model.run_data_process = lambda: Model.run_data_process(model)
    model.camera_wait_iterations = 1
    model.ask_to_pause_data_thread = False
    model._should_drain_signal_completed_frames = lambda: False
    model.pause_data_ready_lock = threading.Lock()
    model.show_img_pipe = Mock()
    model.logger = Mock()


def test_signal_worker_crash_stops_waiting_data_thread_and_reports_error(scan):
    model, settings, _ = scan
    prepare_worker_model(model)
    signal_entered = threading.Event()
    release_failure = threading.Event()

    def acquire():
        model.signal_container.run()
        signal_entered.set()
        assert release_failure.wait(2)
        # A stage metadata or buffer error occurs outside the feature container,
        # before the trigger has opened the data loop's camera-polling gate.
        raise RuntimeError("stage metadata failed")

    model.run_acquisition = acquire
    start_pixel_size_calibration(model, settings)
    try:
        assert signal_entered.wait(2)
        assert model.data_thread.is_alive()
        model.active_microscope.camera.get_new_frame.assert_not_called()
        release_failure.set()
        model.signal_thread.join(2)
        model.data_thread.join(2)

        assert not model.signal_thread.is_alive()
        assert not model.data_thread.is_alive()
        assert not model._pixel_size_calibrating
        assert not model.is_acquiring
        assert model._pixel_size_calibration_frame_ready is None
        model.active_microscope.end_acquisition.assert_called_once()
        model.show_img_pipe.send.assert_called_once_with("stop")
        events = []
        while not model.event_queue.empty():
            events.append(model.event_queue.get())
        assert any(
            name == "warning" and "stage metadata failed" in payload
            for name, payload in events
        )
        outcomes = [
            payload for name, payload in events if name == "pixel_size_calibration"
        ]
        assert len(outcomes) == 1
        assert outcomes[0]["status"] == "failed"
        assert outcomes[0]["error"] == "stage metadata failed"
        assert "result" not in outcomes[0]
    finally:
        release_failure.set()
        model.stop_acquisition = True
        model.signal_thread.join(2)
        model.data_thread.join(2)


@pytest.mark.parametrize("cleanup_fails", [False, True])
def test_camera_preparation_failure_releases_calibration_state(scan, cleanup_fails):
    model, settings, _ = scan
    prepare_worker_model(model)
    model.prepare_acquisition.side_effect = RuntimeError("camera prepare failed")
    if cleanup_fails:
        model.active_microscope.end_acquisition.side_effect = RuntimeError(
            "camera cleanup failed"
        )
    with pytest.raises(RuntimeError, match="camera prepare failed"):
        start_pixel_size_calibration(model, settings)

    assert not model._pixel_size_calibrating
    assert not model.is_acquiring
    assert model._pixel_size_calibration_frame_ready is None
    model.active_microscope.end_acquisition.assert_called_once()
    model.move_stage.assert_not_called()


@pytest.mark.parametrize("cleanup_fails", [False, True])
def test_camera_worker_crash_releases_signal_wait_and_sends_stop_once(
    scan, cleanup_fails
):
    model, settings, _ = scan
    prepare_worker_model(model)
    model.active_microscope.camera.get_new_frame.side_effect = RuntimeError(
        "camera disconnected"
    )
    if cleanup_fails:
        model.active_microscope.end_acquisition.side_effect = RuntimeError(
            "camera cleanup failed"
        )

    def acquire():
        model.signal_container.run()
        model._pixel_size_calibration_frame_ready.set()
        model.signal_container.run(wait_response=True)

    model.run_acquisition = acquire
    start_pixel_size_calibration(model, settings)
    try:
        model.signal_thread.join(2)
        model.data_thread.join(2)

        assert not model.signal_thread.is_alive()
        assert not model.data_thread.is_alive()
        assert not model._pixel_size_calibrating
        assert not model.is_acquiring
        assert model._pixel_size_calibration_frame_ready is None
        model.show_img_pipe.send.assert_called_once_with("stop")
        model.active_microscope.end_acquisition.assert_called_once()
        events = []
        while not model.event_queue.empty():
            events.append(model.event_queue.get())
        assert any(
            name == "warning" and "camera disconnected" in payload
            for name, payload in events
        )
        if cleanup_fails:
            assert any(
                name == "warning" and "camera cleanup failed" in payload
                for name, payload in events
            )
        outcomes = [
            payload for name, payload in events if name == "pixel_size_calibration"
        ]
        assert len(outcomes) == 1
        assert outcomes[0]["status"] == "failed"
        assert "result" not in outcomes[0]
    finally:
        model.stop_acquisition = True
        model.signal_thread.join(2)
        model.data_thread.join(2)


def test_hardware_cleanup_failure_does_not_offer_completed_fit(scan):
    model, settings, _ = scan
    prepare_worker_model(model)
    model._pixel_size_calibrating = True
    model.imaging_mode = "single"
    model.image_writer = None
    model.active_microscope.end_acquisition.side_effect = RuntimeError(
        "camera cleanup failed"
    )
    feature = PixelSizeCalibration(model, settings)
    feature.complete = True
    feature.result = {"acceptable": True, "pixel_size_um": 0.4}
    model.signal_container = SimpleNamespace(cleanup=feature.cleanup)

    with pytest.raises(RuntimeError, match="camera cleanup failed"):
        Model.end_acquisition(model)

    name, payload = model.event_queue.get_nowait()
    assert name == "pixel_size_calibration" and payload["status"] == "failed"
    assert "camera cleanup failed" in payload["error"]
    assert "result" not in payload
    name, warning = model.event_queue.get_nowait()
    assert name == "warning" and "camera cleanup failed" in warning
    assert not model._pixel_size_calibrating


def test_second_worker_start_failure_does_not_race_hardware_cleanup(scan, monkeypatch):
    model, settings, _ = scan
    prepare_worker_model(model)
    model.run_acquisition = Mock()
    real_start = threading.Thread.start

    def fail_data_start(thread: threading.Thread) -> None:
        if thread.name == "Pixel calibration data":
            raise RuntimeError("worker start failed")
        real_start(thread)

    monkeypatch.setattr(threading.Thread, "start", fail_data_start)
    with pytest.raises(RuntimeError, match="worker start failed"):
        start_pixel_size_calibration(model, settings)

    assert not model.signal_thread.is_alive()
    assert model.data_thread.ident is None
    assert not model._pixel_size_calibrating
    assert not model.is_acquiring
    model.run_acquisition.assert_not_called()
    model.move_stage.assert_not_called()
    model.active_microscope.end_acquisition.assert_called_once()


def test_camera_failure_retains_device_ownership_until_signal_io_finishes(scan):
    model, settings, _ = scan
    prepare_worker_model(model)
    signal_in_io = threading.Event()
    release_signal_io = threading.Event()
    model.active_microscope.camera.get_new_frame.side_effect = RuntimeError(
        "camera disconnected"
    )

    def acquire():
        model.signal_container.run()
        signal_in_io.set()
        model._pixel_size_calibration_frame_ready.set()
        assert release_signal_io.wait(2)

    model.run_acquisition = acquire
    start_pixel_size_calibration(model, settings)
    try:
        assert signal_in_io.wait(2)
        name, warning = model.event_queue.get(timeout=2)
        assert name == "warning" and "camera disconnected" in warning
        assert model.signal_thread.is_alive()
        assert model._pixel_size_calibrating and model.is_acquiring
        model.active_microscope.end_acquisition.assert_not_called()
        model.show_img_pipe.send.assert_not_called()

        release_signal_io.set()
        model.signal_thread.join(2)
        model.data_thread.join(2)
        assert not model.signal_thread.is_alive()
        assert not model.data_thread.is_alive()
        assert not model._pixel_size_calibrating
        assert not model.is_acquiring
        model.active_microscope.end_acquisition.assert_called_once()
        model.show_img_pipe.send.assert_called_once_with("stop")
    finally:
        release_signal_io.set()
        model.stop_acquisition = True
        model.signal_thread.join(2)
        model.data_thread.join(2)
