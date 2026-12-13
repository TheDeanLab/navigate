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
