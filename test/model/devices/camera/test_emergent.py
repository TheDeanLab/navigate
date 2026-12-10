"""Camera factory, settings, triggering and buffer lifecycle without hardware."""

from copy import deepcopy
from threading import Thread
import time
from unittest.mock import Mock

import numpy as np
import pytest
import tifffile

from navigate.config.device_schema import get_class_configuration_schema
from navigate.model.device_startup_functions import start_device
from navigate.model.devices.APIs.emergent.transport import EmergentConnection
from navigate.model.devices.APIs.emergent.sdk import SDKError
from navigate.model.devices.camera.emergent import EmergentHZ21000GCamera as Camera
from navigate.model.devices.camera.shared_connection import (
    SharedCameraConnectionFactory as Factory,
)
from navigate.model.devices.daq.synthetic import SyntheticDAQ
from test.model.devices.APIs.emergent.fakes import FakeSDK, Frame


def config():
    return {
        "experiment": {"CameraParameters": {"scope": {}}},
        "configuration": {
            "microscopes": {
                "scope": {
                    "camera": {
                        "hardware": {
                            "type": "EmergentHZ21000G",
                            "serial_number": "02017643",
                            "binding_path": "/tmp/not-a-real-binding.so",
                        }
                    }
                }
            }
        },
    }


@pytest.fixture
def camera(monkeypatch):
    sdk = FakeSDK()
    connection = EmergentConnection(sdk)
    connection.identity = dict(
        model="HZ-21000-G", serial_number="02017643", sdk_version="4.06.01"
    )
    monkeypatch.setattr(Camera, "connect", staticmethod(lambda *args: connection))
    configuration = config()
    cam = start_device("scope", configuration, "camera")
    yield cam, sdk, connection, configuration
    sdk.fail.clear()
    sdk.frames.clear()
    cam.close_camera()
    assert not Factory._connections


def arm(cam, count=3):
    fmt = cam.get_image_format()
    buffers = [np.empty((cam.y_pixels, cam.x_pixels), fmt.dtype) for _ in range(count)]
    cam.initialize_image_series(buffers, count)
    return buffers


def test_schema_is_available_without_loading_sdk():
    schema = get_class_configuration_schema(
        "camera", "emergent", "EmergentHZ21000GCamera"
    )
    assert schema["hardware/binding_path"].required
    assert schema["sdk_buffer_count"].default == 4
    assert schema["pixel_size_in_microns"].default == 4.5


@pytest.mark.parametrize("depth", [8, 10])
def test_factory_daq_copy_ring_and_tiff_roundtrip(camera, tmp_path, depth):
    cam, sdk, connection, configuration = camera
    cam.set_bit_depth(depth)
    buffers = arm(cam)
    daq = object.__new__(SyntheticDAQ)
    daq.camera = {"scope": cam}
    daq.trigger_mode = "self-trigger"
    daq.sweep_times = {}
    daq.current_channel_key = None
    sdk.overwrite_on_queue = True
    assert cam.get_new_frame() == []
    for i in range(7):
        expected = (
            (np.arange(512).reshape(16, 32) * (1 if depth == 8 else 2) + i + 1)
            % (256 if depth == 8 else 1024)
        ).astype(buffers[0].dtype)
        daq.wait_acquisition_done()
        assert cam.get_new_frame() == [i % 3]
        np.testing.assert_array_equal(buffers[i % 3], expected)
    path = tmp_path / "frame.tiff"
    from navigate.model.data_sources.tiff_data_source import TiffDataSource

    writer = TiffDataSource(str(path))
    writer.set_image_format(cam.get_image_format())
    writer.metadata.shape_x, writer.metadata.shape_y = 32, 16
    writer.metadata.shape_c = writer.metadata.shape_z = writer.metadata.shape_t = 1
    writer.get_shape_from_metadata()
    writer.write(buffers[0])
    written_path = writer.file_name[0]
    writer.close()
    np.testing.assert_array_equal(tifffile.imread(written_path), expected)
    assert cam.requested == cam.delivered == 7
    assert cam.failed == 0
    cam.close_image_series()
    assert all(f.freed for f in sdk.allocations)
    assert (
        sdk.events.index("AcquisitionStop")
        < sdk.events.index("free")
        < sdk.events.index("close_stream")
    )
    assert cam.camera_parameters["supported_trigger_sources"] == [
        "Software",
        "External",
    ]
    assert cam.get_frame_receipt_capabilities().supported


def test_exposure_rounding_probe_restore_and_live_rejection(camera):
    cam, sdk, *_ = camera
    timing = cam.confirm_exposure_timing(0.001016)
    assert timing.exposure_time == timing.sweep_time == 0.00102
    assert sdk.get("Exposure") == 1000
    cam.set_exposure_time(timing.exposure_time)
    arm(cam)
    assert cam.set_exposure_time(timing.exposure_time)
    with pytest.raises(RuntimeError, match="idle"):
        cam.set_exposure_time(0.002)


@pytest.mark.parametrize("value", [True, 0, -1, float("nan"), float("inf"), 2])
def test_bad_exposure_rejected(camera, value):
    with pytest.raises(ValueError):
        camera[0].set_exposure_time(value)


def test_roi_limits_offsets_and_rollback(camera):
    cam, sdk, *_ = camera
    assert cam.set_ROI(16, 8, 12, 8)
    assert (sdk.get("OffsetX"), sdk.get("OffsetY")) == (4, 4)
    before = cam.snapshot_advanced_settings()
    sdk.fail["set:Height"] = RuntimeError("write failed")
    with pytest.raises(RuntimeError, match="write failed"):
        cam.set_ROI(8, 4, 8, 6)
    assert cam.snapshot_advanced_settings() == before
    for roi in ((15, 8, 12, 8), (16, 8, 1, 8), (16, 8, 11, 8)):
        with pytest.raises(ValueError):
            cam.set_ROI(*roi)
    assert cam.snapshot_advanced_settings() == before


@pytest.mark.parametrize(
    "method,arg",
    [
        ("set_trigger_mode", "Internal"),
        ("set_sensor_mode", "Light-Sheet"),
        ("set_binning", "2x2"),
        ("set_bit_depth", 12),
    ],
)
def test_unsupported_modes(camera, method, arg):
    with pytest.raises(ValueError):
        getattr(camera[0], method)(arg)


def test_partial_setting_restore_failure_blocks_other_owners(camera):
    cam, sdk, connection, *_ = camera
    sdk.fail["set:PixelFormat"] = RuntimeError("first write")
    sdk.fail["set:OffsetX"] = RuntimeError("rollback write")
    with pytest.raises(RuntimeError, match="first write"):
        cam.set_bit_depth(10)
    assert connection.fault
    with pytest.raises(RuntimeError, match="unavailable"):
        connection.claim(object())


def test_shared_startup_active_owner_and_last_close(camera):
    cam, sdk, connection, configuration = camera
    other = start_device("scope", configuration, "camera")
    assert other._connection is connection
    arm(cam)
    with pytest.raises(RuntimeError, match="another microscope"):
        other.set_exposure_time(0.002)
    with pytest.raises(RuntimeError):
        arm(other)
    other.close_camera()
    assert not sdk.closed
    cam.close_camera()
    assert sdk.closed


def test_conflicting_binding_identity(camera):
    cam, sdk, connection, configuration = camera
    other = deepcopy(configuration)
    other["configuration"]["microscopes"]["scope"]["camera"]["hardware"][
        "binding_path"
    ] = "/tmp/other.so"
    with pytest.raises(ValueError, match="incompatible"):
        start_device("scope", other, "camera")


def test_virtual_mode_never_connects(camera, monkeypatch):
    cam, sdk, connection, configuration = camera
    monkeypatch.setattr(Camera, "connect", Mock(side_effect=AssertionError("hardware")))
    synthetic = start_device("scope", configuration, "camera", is_synthetic=True)
    assert type(synthetic).__name__ == "SyntheticCamera"


@pytest.mark.parametrize(
    "operation", ["open_stream", "allocate", "queue", "AcquisitionStart"]
)
def test_partial_start_cleanup(camera, operation):
    cam, sdk, connection, *_ = camera
    sdk.fail[operation] = RuntimeError("injected start failure")
    with pytest.raises(RuntimeError, match="injected"):
        arm(cam)
    assert not cam.is_acquiring and not connection.stream
    assert all(f.freed for f in sdk.allocations)
    assert "fetch" not in sdk.events
    assert not connection.receiving
    arm(cam)


def test_partial_open_keeps_close_obligation_without_receiving(camera):
    cam, sdk, connection, *_ = camera
    sdk.fail["open_stream"] = SDKError("open_stream", 13)
    close_stream = sdk.close_stream
    sdk.close_stream = Mock(side_effect=RuntimeError("close uncertain"))
    with pytest.raises(SDKError) as failure:
        arm(cam)
    assert failure.value.code == 13
    assert connection.stream and connection.owner is cam._owner
    assert "fetch" not in sdk.events
    sdk.close_stream = close_stream
    cam.close_image_series()
    assert not connection.stream and connection.owner is None
    assert "fetch" not in sdk.events


def test_stop_failure_retains_resources_for_retry(camera):
    cam, sdk, connection, *_ = camera
    arm(cam)
    sdk.fail["free"] = RuntimeError("free uncertain")
    with pytest.raises(RuntimeError, match="uncertain"):
        cam.close_image_series()
    assert connection.owner is cam._owner and connection.buffers
    cam.close_image_series()
    assert not connection.buffers and connection.owner is None
    cam.close_image_series()


@pytest.mark.parametrize("operation", ["fetch", "convert", "queue", "TriggerSoftware"])
def test_capture_errors_are_latched_without_retry(camera, operation):
    cam, sdk, connection, *_ = camera
    arm(cam)
    sdk.fail[operation] = SDKError(operation, 77)
    with pytest.raises(SDKError):
        cam.generate_new_frame()
        cam.get_new_frame()
    assert cam.delivered == 0 and cam.failed == 1
    with pytest.raises(SDKError):
        cam.generate_new_frame()
    assert cam.requested == 1


def test_pending_stop_without_receiver_is_bounded(camera):
    cam, sdk, *_ = camera
    arm(cam)
    sdk.deliver = False
    cam.generate_new_frame()
    errors = []

    def second():
        try:
            cam.generate_new_frame()
        except Exception as error:
            errors.append(error)

    thread = Thread(target=second)
    thread.start()
    cam.request_acquisition_stop()
    thread.join(2)
    assert not thread.is_alive() and not errors
    assert cam.requested == 1
    cam.close_image_series()


def test_missing_frame_timeout_is_fatal(camera):
    cam, sdk, *_ = camera
    arm(cam)
    sdk.deliver = False
    cam.generate_new_frame()
    cam._pending = time.monotonic() - 1
    with pytest.raises(TimeoutError):
        cam.get_new_frame()
    assert cam.failed == 1


def test_frame_counter_wrap_and_gap(camera):
    cam, sdk, *_ = camera
    cam._counter_bits = 16
    arm(cam)
    sdk.sequence = 65535
    cam.generate_new_frame()
    assert cam.get_new_frame() == [0]
    sdk.sequence = 0
    cam.generate_new_frame()
    assert cam.get_new_frame() == [1]
    sdk.sequence = 2
    cam.generate_new_frame()
    with pytest.raises(RuntimeError, match="counter"):
        cam.get_new_frame()


def test_unsolicited_and_short_payloads_fail(camera):
    cam, sdk, *_ = camera
    arm(cam)
    sdk.frames.append(Frame(np.zeros((16, 32), dtype="uint8"), 1))
    with pytest.raises(RuntimeError, match="unsolicited"):
        cam.get_new_frame()
    cam.close_image_series()
    arm(cam)
    cam.generate_new_frame()
    sdk.frames[0].array = np.zeros((1, 1), dtype="uint8")
    with pytest.raises(RuntimeError, match="payload"):
        cam.get_new_frame()


def test_output_ring_validation_precedes_stream_start(camera):
    cam, sdk, *_ = camera
    bad = [np.zeros((16, 32), dtype="uint16")]
    with pytest.raises(ValueError, match="ring"):
        cam.initialize_image_series(bad, 1)
    assert "open_stream" not in sdk.events


def test_mono10_alignment_failure(camera):
    cam, sdk, *_ = camera
    cam.set_bit_depth(10)
    arm(cam)
    cam.generate_new_frame()
    sdk.frames[0].array.fill(65535)
    with pytest.raises(RuntimeError, match="right-aligned"):
        cam.get_new_frame()


def test_repeat_stop_and_restart_resets_state(camera):
    cam, sdk, *_ = camera
    for _ in range(5):
        arm(cam)
        cam.generate_new_frame()
        assert cam.get_new_frame() == [0]
        assert cam.delivered == 1
        cam.close_image_series()
        cam.close_image_series()


def test_threaded_production_and_consumption(camera):
    cam, sdk, *_ = camera
    arm(cam)
    errors = []

    def produce():
        try:
            for _ in range(20):
                cam.generate_new_frame()
        except Exception as error:
            errors.append(error)

    thread = Thread(target=produce)
    thread.start()
    received = []
    for _ in range(20):
        received.extend(cam.get_new_frame())
    thread.join(2)
    assert not thread.is_alive() and not errors
    assert received == [i % 3 for i in range(20)]
    assert cam.requested == cam.delivered == 20


def test_synchronous_model_path_triggers_and_drains_previous_frame(camera):
    from types import SimpleNamespace
    from navigate.model.model import Model

    cam, sdk, *_ = camera
    arm(cam)
    daq = object.__new__(SyntheticDAQ)
    daq.camera = {"scope": cam}
    daq.trigger_mode = "self-trigger"
    daq.sweep_times = {}
    daq.current_channel_key = None
    daq.is_updating_analog_task = False
    frames = []
    model = SimpleNamespace(
        active_microscope=SimpleNamespace(
            camera=cam,
            daq=daq,
            turn_on_laser=lambda: None,
            turn_off_lasers=lambda: None,
        ),
        is_data_thread_on=False,
        available_image_count=0,
        frame_id=0,
        number_of_frames=3,
        data_buffer_positions=[[0] * 5 for _ in range(3)],
        get_stage_position=lambda: {},
        logger=Mock(),
        event_queue=Mock(),
        image_writer=None,
        stop_acquisition=False,
        camera_wait_iterations=3,
        show_img_pipe=SimpleNamespace(send=frames.append),
    )
    model.grab_image = lambda data_func: Model.grab_image(model, data_func)
    Model.snap_image(model)
    assert cam.requested == 1 and cam.delivered == 0
    Model.snap_image(model)
    assert cam.requested == 2 and cam.delivered == 1
    Model.grab_image(model)
    assert cam.delivered == 2 and frames == [0, 1]


def test_wrong_roi_metadata_never_publishes(camera):
    cam, sdk, *_ = camera
    cam.set_ROI(16, 8, 12, 8)
    arm(cam)
    cam.generate_new_frame()
    sdk.frames[0].offsets = (0, 0)
    with pytest.raises(RuntimeError, match="offset"):
        cam.get_new_frame()
    assert cam.delivered == 0


def test_overlapping_output_slots_rejected(camera):
    cam, *_ = camera
    block = np.zeros(768, dtype="uint8")
    with pytest.raises(ValueError, match="overlap"):
        cam.initialize_image_series(
            [block[:512].reshape(16, 32), block[256:].reshape(16, 32)], 2
        )


def test_initial_pacing_respects_a_slower_saved_frame_rate(camera):
    cam, sdk, *_ = camera
    sdk.values["FrameRate"] = 20
    arm(cam)
    assert cam.minimum_frame_interval == pytest.approx(0.05)
    assert cam.calculate_readout_time() == pytest.approx(0.01)


def test_observed_model_name_opens_through_factory(monkeypatch):
    from navigate.model.devices.APIs.emergent import transport

    sdk = FakeSDK()
    original_get = sdk.get
    sdk.get = lambda name: (
        "HZ-21000GM" if name == "DeviceModelName" else original_get(name)
    )
    sdk.open = lambda: None
    monkeypatch.setattr(transport, "SDK", lambda *args: sdk)
    cam = start_device("scope", config(), "camera")
    try:
        assert cam._connection.identity["model"] == "HZ-21000GM"
    finally:
        cam.close_camera()
    assert not Factory._connections


def test_mono10_converted_alignment_failure(camera):
    cam, sdk, *_ = camera
    cam.set_bit_depth(10)
    arm(cam)
    cam.generate_new_frame()
    sdk.convert = lambda source, target: target.array.fill(1)
    with pytest.raises(RuntimeError, match="left-aligned"):
        cam.get_new_frame()
    assert cam.delivered == 0


@pytest.mark.parametrize("depth", [8, 10])
def test_native_copy_preserves_pixels_before_requeue(camera, depth):
    cam, sdk, *_ = camera
    sdk.reorder = False
    sdk.requires_line_reorder = lambda: False
    sdk.fail["convert"] = AssertionError("Native frames must not be converted")
    sdk.overwrite_on_queue = True
    cam.set_bit_depth(depth)
    buffers = arm(cam)
    cam.generate_new_frame()
    expected = sdk.frames[0].array.copy()
    assert cam.get_new_frame() == [0]
    np.testing.assert_array_equal(buffers[0], expected)
    assert "convert" not in sdk.events


def test_frame_period_probe_and_adaptive_rate_restore_settings(camera):
    cam, sdk, *_ = camera
    describe = sdk.describe

    def dynamic_limits(name):
        result = describe(name)
        if name == "FrameRate":
            result["maximum"] = min(100, 1000000 // sdk.values["Exposure"])
        return result

    sdk.describe = dynamic_limits
    sdk.values.update(Exposure=50000, FrameRate=20)
    with cam._idle():
        cam._probe_frame_period()
    assert cam.calculate_readout_time() == pytest.approx(0.01)
    assert sdk.get("Exposure") == 50000 and sdk.get("FrameRate") == 20
    cam._frame_rate_limit = 0
    cam.set_exposure_time(0.001)
    assert sdk.get("FrameRate") == 100
    cam.set_exposure_time(0.05)
    assert sdk.get("FrameRate") == 20
    previous = cam.snapshot_advanced_settings()
    cam.confirm_exposure_timing(0.001)
    assert cam.snapshot_advanced_settings() == previous
    with pytest.raises(ValueError):
        cam.set_exposure_time(2)
    assert cam.snapshot_advanced_settings() == previous
    cam._frame_rate_limit = 12
    cam.set_exposure_time(0.001)
    assert sdk.get("FrameRate") == 12


def test_idle_receive_does_not_block_software_command(camera):
    cam, sdk, *_ = camera
    arm(cam)
    calls = []
    fetch = sdk.fetch

    def record_timeout(timeout):
        calls.append(timeout)
        return fetch(timeout)

    sdk.fetch = record_timeout
    assert cam._poll_frame() == []
    cam.generate_new_frame()
    assert cam._poll_frame() == [0]
    assert calls == [0, 20]


def test_armed_exposure_confirmation_uses_readback_not_writable_limits(camera):
    cam, sdk, *_ = camera
    cam.set_exposure_time(0.001)
    arm(cam)
    describe = sdk.describe

    def armed_limits(name):
        result = describe(name)
        if name == "Exposure":
            result = dict(result, maximum=0, writable=False)
        return result

    sdk.describe = armed_limits
    assert cam.set_exposure_time(0.001)
    with pytest.raises(RuntimeError, match="idle"):
        cam.set_exposure_time(0.002)
    cam.generate_new_frame()
    assert cam.get_new_frame() == [0]


def test_adaptive_rate_respects_reciprocal_exposure_limit(camera):
    cam, sdk, *_ = camera
    cam._frame_rate_limit = 0
    describe = sdk.describe

    def reciprocal_limits(name):
        result = dict(describe(name))
        if name == "FrameRate":
            result.update(minimum=1, maximum=1000, increment=1)
        elif name == "Exposure":
            result.update(
                minimum=1, maximum=1000000 // sdk.get("FrameRate") - 2, increment=1
            )
        return result

    sdk.describe = reciprocal_limits
    cam.set_exposure_time(0.001)
    assert sdk.get("FrameRate") == 998
    assert sdk.get("Exposure") == 1000
    assert sdk.describe("Exposure")["maximum"] >= 1000
    arm(cam)
    assert cam.set_exposure_time(0.001)
    cam.generate_new_frame()
    assert cam.get_new_frame() == [0]


def test_geometry_publishes_offset_steps_and_binning(camera):
    cam, sdk, _, _ = camera
    geometry = cam.get_camera_geometry()
    assert geometry["x_offset_step"] == sdk.describe("OffsetX")["increment"]
    assert geometry["y_offset_step"] == sdk.describe("OffsetY")["increment"]
    assert cam.camera_parameters["supported_binning"] == ["1x1"]


def test_repeated_configuration_does_not_rewrite_format_or_height(camera):
    cam, sdk, *_ = camera
    before = cam.snapshot_advanced_settings()
    sdk.events.clear()
    cam.set_bit_depth(8)
    cam.set_ROI(32, 16, 16, 8)
    cam.confirm_exposure_timing(0.002)
    cam.restore_advanced_settings(before)
    assert "set:PixelFormat" not in sdk.events
    assert "set:Height" not in sdk.events
    assert cam.snapshot_advanced_settings() == before


def test_changed_format_and_height_are_written_and_repeated_values_are_skipped(camera):
    cam, sdk, *_ = camera
    sdk.events.clear()
    cam.set_bit_depth(10)
    cam.set_bit_depth(10)
    cam.set_ROI(16, 8, 8, 4)
    cam.set_ROI(16, 8, 8, 4)
    assert sdk.events.count("set:PixelFormat") == 1
    assert sdk.events.count("set:Height") == 1
    # A fresh read observes changes made outside this camera wrapper.
    sdk.values["PixelFormat"] = "Mono8"
    sdk.values["Height"] = 4
    cam.set_bit_depth(10)
    cam.set_ROI(16, 8, 8, 4)
    assert sdk.events.count("set:PixelFormat") == 2
    assert sdk.events.count("set:Height") == 2


def test_rollback_restores_height_changed_as_format_side_effect(camera, monkeypatch):
    cam, sdk, *_ = camera
    before = cam.snapshot_advanced_settings()
    original_set = sdk.set

    def write(name, value):
        original_set(name, value)
        if name == "PixelFormat" and value == "Mono10":
            sdk.values["Height"] = 8

    monkeypatch.setattr(sdk, "set", write)
    with pytest.raises(RuntimeError, match="geometry or exposure"):
        cam.set_bit_depth(10)
    assert cam.snapshot_advanced_settings() == before
    assert "set:Height" in sdk.events


def test_failed_height_write_restores_actual_partial_change(camera, monkeypatch):
    cam, sdk, *_ = camera
    before = cam.snapshot_advanced_settings()
    original_set = sdk.set

    def write(name, value):
        original_set(name, value)
        if name == "Height" and value == 8:
            raise RuntimeError("partial height write")

    monkeypatch.setattr(sdk, "set", write)
    with pytest.raises(RuntimeError, match="partial height write"):
        cam.set_ROI(16, 8, 8, 4)
    assert cam.snapshot_advanced_settings() == before


def external_frame(sdk, identifier, value=17):
    """Inject a received image independently of the software-trigger command."""
    dtype = "uint8" if sdk.get("PixelFormat") == "Mono8" else "uint16"
    frame = Frame(
        np.full((sdk.get("Height"), sdk.get("Width")), value, dtype=dtype), identifier
    )
    frame.offsets = sdk.get("OffsetX"), sdk.get("OffsetY")
    sdk.frames.append(frame)


@pytest.mark.parametrize("depth", [8, 10])
def test_external_capture_and_switch_back_to_software(camera, depth):
    cam, sdk, *_ = camera
    cam.set_bit_depth(depth)
    cam.set_trigger_mode("External")
    buffers = arm(cam)
    assert sdk.get("TriggerSource") == "Hardware"
    assert sdk.get("GPI_End_Exp_Mode") == "Internal"
    assert sdk.get("GPI_Start_Exp_Event") == "Rising_Edge"
    assert sdk.get("Trigger_Delay") == 0
    assert cam.get_new_frame() == []
    with pytest.raises(RuntimeError, match="disabled"):
        cam.generate_new_frame()
    for i in range(5):
        external_frame(sdk, 101 + i)
        assert cam.get_new_frame() == [i % 3]
        assert np.all(buffers[i % 3] == 17)
    assert cam.requested == 0 and cam.delivered == 5
    assert "TriggerSoftware" not in sdk.events
    cam.request_acquisition_stop()
    assert cam.get_new_frame() == []
    cam.close_image_series()
    cam.set_trigger_mode("Software")
    arm(cam)
    cam.generate_new_frame()
    assert cam.get_new_frame() == [0]


def test_external_receipts_stable_copy_and_generation(camera):
    from navigate.model.frame_pipeline import FrameStream

    cam, sdk, *_ = camera
    cam.set_trigger_mode("External")
    stream = FrameStream("acq", "sweep", 0, "emergent")
    cam.arm_frame_receipts(stream)
    cam.initialize_image_series(None, 2)
    assert cam.get_frame_receipts().camera_count == 0
    with pytest.raises(RuntimeError, match="Legacy"):
        cam.get_new_frame()
    for i in range(3):
        external_frame(sdk, 41 + i, i + 5)
    batch = cam.get_frame_receipts(max_frames=1)
    first = batch.receipts[0]
    assert first.camera_sequence == 0
    assert first.timestamp.source == "receipt_poll"
    target = np.empty((16, 32), "uint8")
    cam.copy_frame(first, target)
    assert np.all(target == 5)
    with pytest.raises(ValueError, match="independent"):
        cam.copy_frame(first, cam._buffers[0])
    assert len(cam.get_frame_receipts(max_frames=2).receipts) == 2
    assert np.all(target == 5)
    with pytest.raises(RuntimeError, match="overwritten"):
        cam.copy_frame(first, target)
    cam.close_image_series()
    cam.disarm_frame_receipts()
    with pytest.raises(ValueError, match="reused"):
        cam.arm_frame_receipts(stream)


@pytest.mark.parametrize("ids", [(2, 4), (2, 2), (2, 1)])
def test_external_receipt_counter_failure_latches(camera, ids):
    from navigate.model.frame_pipeline import FrameStream

    cam, sdk, *_ = camera
    cam.set_trigger_mode("External")
    cam.arm_frame_receipts(FrameStream("a", "s", 0, "c"))
    cam.initialize_image_series(None, 3)
    for identifier in ids:
        external_frame(sdk, identifier)
    batch = cam.get_frame_receipts()
    assert batch.status == "error"
    assert "counter" in batch.issues[0].detail
    assert cam.get_frame_receipts().issues == batch.issues
    assert cam.failed == 1


def test_external_config_failure_blocks_acquisition(camera):
    cam, sdk, connection, *_ = camera
    sdk.fail["set:GPI_End_Exp_Mode"] = RuntimeError("GPIO failed")
    with pytest.raises(RuntimeError, match="GPIO failed"):
        cam.set_trigger_mode("External")
    assert connection.fault
    with pytest.raises(RuntimeError, match="unavailable"):
        arm(cam)
    assert "AcquisitionStart" not in sdk.events


def test_external_stop_unblocks_empty_poll(camera):
    cam, sdk, *_ = camera
    cam.set_trigger_mode("External")
    arm(cam)
    thread = Thread(target=cam.get_new_frame)
    thread.start()
    cam.request_acquisition_stop()
    thread.join(1)
    assert not thread.is_alive()


def test_emergent_slab_lifecycle_restores_software(camera):
    from types import SimpleNamespace
    from navigate.model.frame_pipeline import FrameStream
    from navigate.model.devices.camera.slab_emergent import EmergentSlabAdapter

    cam, sdk, *_ = camera
    cam.set_bit_depth(10)
    cam.set_trigger_mode("Software")
    before = cam.snapshot_advanced_settings()
    triggers = cam.snapshot_trigger_settings()
    profile = SimpleNamespace(
        to_dict=lambda: {
            "camera": {
                "transport": "emergent-esdk",
                "serial_number": "02017643",
                "shape": [16, 32],
                "dtype": "uint16",
                "trigger_polarity": "positive",
                "adapter_settings": {
                    "PixelFormat": "Mono10",
                    "OffsetX": 0,
                    "OffsetY": 0,
                },
                "exposure_output": {"source": "GPO_0", "polarity": "positive"},
            }
        }
    )
    adapter = EmergentSlabAdapter(camera=cam, profile=profile)
    adapter.preflight(exposure_ms=1, interval_ms=100)
    evidence = {}
    capture = adapter.create_capture(
        SimpleNamespace(stream=FrameStream("a", "s", 0, "c")), 3, evidence
    )
    capture.arm()
    assert sdk.get("GPO_0_Polarity") is True
    external_frame(sdk, 5)
    batch = cam.get_frame_receipts(max_frames=1)
    assert len(batch.receipts) == 1
    with pytest.raises(RuntimeError, match="Stop"):
        capture.restore()
    assert capture.stop_capture()
    capture.restore()
    capture.restore()
    assert cam.snapshot_advanced_settings() == before
    assert cam.snapshot_trigger_settings() == triggers
    arm(cam)
    cam.generate_new_frame()
    assert cam.get_new_frame() == [0]


def test_frame_identifier_is_owned_before_sdk_requeue(camera, monkeypatch):
    cam, sdk, *_ = camera
    cam.set_trigger_mode("External")
    arm(cam)
    original = sdk.queue

    def queue_and_overwrite(frame):
        original(frame)
        frame.frame_id = 999

    monkeypatch.setattr(sdk, "queue", queue_and_overwrite)
    for identifier in (4, 5):
        external_frame(sdk, identifier)
        assert cam.get_new_frame()
    assert cam._last_id == 5


def test_receipt_stop_reports_late_frame_and_preserves_stop_obligation(camera):
    from navigate.model.frame_pipeline import FrameStream

    cam, sdk, *_ = camera
    cam.set_trigger_mode("External")
    cam.arm_frame_receipts(FrameStream("a", "s", 0, "c"))
    cam.initialize_image_series(None, 2)
    external_frame(sdk, 1)
    sdk.fail["AcquisitionStop"] = RuntimeError("stop failed")
    with pytest.raises(RuntimeError, match="stop failed"):
        cam.close_image_series()
    with pytest.raises(RuntimeError, match="Stop"):
        cam.disarm_frame_receipts()
    cam.close_image_series()
    batch = cam.get_frame_receipts()
    assert batch.issues[0].code == "late_frames_on_stop"
    cam.disarm_frame_receipts()
