"""Receipt identities and copy ownership without camera SDKs or sweep timing."""

import ctypes
import threading
from dataclasses import replace

import numpy as np
import pytest

from navigate.model.devices.camera.base import CameraBase
from navigate.model.devices.camera.synthetic import SyntheticCamera
from navigate.model.frame_pipeline import FrameStream
from test.model.devices.APIs.hamamatsu.test_hamamatsu_platform import load_api

STREAM = FrameStream("acquisition", "sweep", 0, "camera")


@pytest.fixture
def synthetic():
    configuration = {
        "configuration": {
            "microscopes": {
                "scope": {
                    "camera": {
                        "hardware": {"serial_number": "synthetic"},
                        "x_pixels": 3,
                        "y_pixels": 2,
                    }
                }
            }
        },
        "experiment": {"CameraParameters": {"scope": {}}},
    }
    camera = SyntheticCamera("scope", None, configuration)
    camera.arm_frame_receipts(STREAM)
    camera.initialize_image_series([np.zeros((2, 3), np.uint16) for _ in range(3)], 3)
    camera.random_image = False
    camera.tif_images = [[np.full((2, 3), i, np.uint16) for i in range(20)]]
    return camera


def produce(camera, count):
    for _ in range(count):
        camera.generate_new_frame()


def test_base_explicitly_reports_unsupported_receipts(synthetic):
    caps = CameraBase.get_frame_receipt_capabilities(synthetic)
    assert not caps.supported and not caps.stable_copy
    with pytest.raises(NotImplementedError):
        CameraBase.arm_frame_receipts(synthetic, STREAM)


def test_legacy_synthetic_preparation_can_precede_buffer_allocation(synthetic):
    synthetic.close_image_series()
    synthetic.disarm_frame_receipts()
    synthetic.initialize_image_series(data_buffer=None, number_of_frames=None)
    assert synthetic.is_acquiring
    assert synthetic.data_buffer is None and synthetic.num_of_frame is None
    assert synthetic._frame_receipts.capacity == 0
    assert synthetic._frame_receipts.stream is None
    buffers = [np.zeros((2, 3), np.uint16) for _ in range(3)]
    synthetic.initialize_image_series(buffers, 3)
    produce(synthetic, 1)
    assert synthetic._frame_receipts.count == 1


def test_receipt_capture_rejects_missing_capacity_before_mutation(synthetic):
    synthetic.close_image_series()
    buffers = synthetic.data_buffer
    next_stream = replace(STREAM, attempt_id=1)
    synthetic.arm_frame_receipts(next_stream)
    with pytest.raises(ValueError, match="capacity"):
        synthetic.initialize_image_series(data_buffer=None, number_of_frames=None)
    assert synthetic.data_buffer is buffers
    assert not synthetic.is_acquiring and not synthetic._frame_receipts.running
    assert synthetic._frame_receipts.armed == next_stream


def test_synthetic_exact_ring_wrap_is_not_mistaken_for_no_frames(synthetic):
    assert synthetic.get_frame_receipts().status == "timeout"
    produce(synthetic, 3)
    batch = synthetic.get_frame_receipts()
    assert [r.camera_sequence for r in batch.receipts] == [0, 1, 2]
    assert [r.buffer_slot for r in batch.receipts] == [0, 1, 2]
    assert batch.camera_count == 3 and not batch.issues
    assert batch.receipts[0].sequence_source == "synthetic_capture_count"
    assert batch.receipts[0].timestamp.clock == "host_monotonic"
    assert batch.receipts[0].timestamp.source == "receipt_poll"
    assert synthetic.get_frame_receipts().status == "timeout"


def test_synthetic_overrun_reports_original_missing_sequences(synthetic):
    produce(synthetic, 5)
    batch = synthetic.get_frame_receipts()
    assert [r.camera_sequence for r in batch.receipts] == [2, 3, 4]
    assert [(r.buffer_slot, r.buffer_generation) for r in batch.receipts] == [
        (2, 0),
        (0, 1),
        (1, 1),
    ]
    assert batch.issues[0].code == "buffer_overrun"
    assert batch.issues[0].first_sequence == 0 and batch.issues[0].count == 2


def test_synthetic_copy_detaches_pixels_and_rejects_overwritten_generation(synthetic):
    produce(synthetic, 1)
    receipt = synthetic.get_frame_receipts().receipts[0]
    target = np.empty((2, 3), np.uint16)
    synthetic.copy_frame(receipt, target)
    produce(synthetic, 3)
    assert np.all(target == 0)
    with pytest.raises(RuntimeError, match="overwritten"):
        synthetic.copy_frame(receipt, target)


def test_synthetic_copy_rejects_wrong_stream_slot_generation_and_destination(synthetic):
    produce(synthetic, 1)
    receipt = synthetic.get_frame_receipts().receipts[0]
    target = np.empty((2, 3), np.uint16)
    for bad in (
        replace(receipt, stream=replace(STREAM, attempt_id=1)),
        replace(receipt, buffer_slot=1),
        replace(receipt, buffer_generation=1),
    ):
        with pytest.raises(ValueError):
            synthetic.copy_frame(bad, target)
    for bad in (
        synthetic.data_buffer[0],
        np.empty((2, 3), np.uint8),
        np.empty((3, 2), np.uint16),
    ):
        with pytest.raises(ValueError):
            synthetic.copy_frame(receipt, bad)


def test_synthetic_stop_drains_and_restart_requires_new_stream(synthetic):
    produce(synthetic, 2)
    synthetic.close_image_series()
    batch = synthetic.get_frame_receipts()
    assert batch.status == "stopped" and batch.camera_count == 2
    assert len(batch.receipts) == 2
    synthetic.copy_frame(batch.receipts[0], np.empty((2, 3), np.uint16))
    with pytest.raises(RuntimeError, match="new frame stream"):
        synthetic.initialize_image_series(synthetic.data_buffer, 3)
    with pytest.raises(ValueError, match="reused"):
        synthetic.arm_frame_receipts(STREAM)
    synthetic.arm_frame_receipts(replace(STREAM, attempt_id=1))
    synthetic.initialize_image_series(synthetic.data_buffer, 3)
    with pytest.raises(ValueError, match="different"):
        synthetic.copy_frame(batch.receipts[0], np.empty((2, 3), np.uint16))
    produce(synthetic, 1)
    assert synthetic.get_frame_receipts().receipts[0].camera_sequence == 0


def test_receipt_capture_forbids_legacy_consumer_and_busy_rearm(synthetic):
    with pytest.raises(RuntimeError, match="Legacy"):
        synthetic.get_new_frame()
    with pytest.raises(RuntimeError, match="Stop"):
        synthetic.arm_frame_receipts(replace(STREAM, attempt_id=1))
    with pytest.raises(RuntimeError, match="Stop"):
        synthetic.disarm_frame_receipts()
    synthetic.close_image_series()
    synthetic.disarm_frame_receipts()
    synthetic.initialize_image_series(synthetic.data_buffer, 3)
    produce(synthetic, 1)
    synthetic.camera_exposure_time = 0
    assert synthetic.get_new_frame() == [0]


def test_synthetic_producer_and_copy_share_one_lock(synthetic, monkeypatch):
    produce(synthetic, 1)
    receipt = synthetic.get_frame_receipts().receipts[0]
    entered, release, producer_entered = (
        threading.Event(),
        threading.Event(),
        threading.Event(),
    )
    copy = np.copyto
    target = np.empty((2, 3), np.uint16)

    def blocked_copy(destination, source, **kwargs):
        if destination is target:
            entered.set()
            assert release.wait(5)
        else:
            producer_entered.set()
        return copy(destination, source, **kwargs)

    monkeypatch.setattr(np, "copyto", blocked_copy)
    copier = threading.Thread(target=synthetic.copy_frame, args=(receipt, target))
    producer = threading.Thread(target=synthetic.generate_new_frame)
    copier.start()
    assert entered.wait(5)
    producer.start()
    assert not producer_entered.is_set()
    release.set()
    copier.join(5)
    producer.join(5)
    assert not copier.is_alive() and not producer.is_alive()
    assert producer_entered.is_set() and np.all(target == 0)


@pytest.fixture
def dcam(monkeypatch):
    api, _ = load_api(monkeypatch)
    monkeypatch.setattr(api.DCAM, "__del__", lambda self: None)
    camera = api.DCAM.__new__(api.DCAM)
    camera._DCAM__hdcam = ctypes.c_void_p(123)
    camera._DCAM__hdcamwait = ctypes.c_void_p(456)
    observation = {
        "count": 0,
        "newest": -1,
        "wait": 1,
        "event": 2,
        "transfer": 1,
        "stop": 1,
        "release": 1,
    }
    events = []

    def wait(handle, param):
        events.append("wait")
        param._obj.eventhappened = observation["event"]
        return observation["wait"]

    def transfer(handle, param):
        events.append("transfer")
        param._obj.nFrameCount = observation["count"]
        param._obj.nNewestFrameIndex = observation["newest"]
        return observation["transfer"]

    def stop(*args):
        events.append("stop")
        return observation["stop"]

    def release(*args):
        events.append("release")
        return observation["release"]

    monkeypatch.setattr(api, "dcambuf_attach", lambda *args: 1)
    monkeypatch.setattr(api, "dcamcap_start", lambda *args: 1)
    monkeypatch.setattr(api, "dcamwait_start", wait)
    monkeypatch.setattr(api, "dcamcap_transferinfo", transfer)
    monkeypatch.setattr(api, "dcamcap_stop", stop)
    monkeypatch.setattr(api, "dcambuf_release", release)
    camera.arm_frame_receipts(STREAM)
    assert camera.start_acquisition([np.zeros((2, 3), np.uint16) for _ in range(3)], 3)
    return camera, observation, events, api


def test_dcam_checked_receipts_wrap_and_mark_host_provenance(dcam):
    camera, values, _, _ = dcam
    values.update(count=2, newest=1)
    first = camera.get_frame_receipts()
    assert [r.camera_sequence for r in first.receipts] == [0, 1]
    values.update(count=4, newest=0)
    batch = camera.get_frame_receipts()
    assert [r.camera_sequence for r in batch.receipts] == [2, 3]
    assert [r.buffer_slot for r in batch.receipts] == [2, 0]
    assert batch.receipts[-1].buffer_generation == 1
    assert batch.receipts[-1].sequence_source == "dcam_transfer_count"
    assert batch.receipts[-1].timestamp.source == "receipt_poll"


def test_dcam_overrun_is_an_explicit_gap_not_renumbering(dcam):
    camera, values, _, _ = dcam
    values.update(count=7, newest=0)
    batch = camera.get_frame_receipts()
    assert batch.issues[0].count == 4 and batch.issues[0].first_sequence == 0
    assert [r.camera_sequence for r in batch.receipts] == [4, 5, 6]


def test_dcam_timeout_checks_for_final_frames_instead_of_hiding_them(dcam):
    camera, values, _, api = dcam
    values.update(wait=api.DCAMERR.TIMEOUT, event=0)
    assert camera.get_frame_receipts().status == "timeout"
    values.update(count=1, newest=0)
    batch = camera.get_frame_receipts()
    assert batch.status == "ready" and len(batch.receipts) == 1


@pytest.mark.parametrize(
    "changes,code",
    [
        ({"wait": -123}, "sdk_wait_error"),
        ({"transfer": -123}, "sdk_transfer_error"),
        ({"count": -2147483648}, "counter_regression"),
        ({"count": 1, "newest": 3}, "invalid_buffer_index"),
    ],
)
def test_dcam_errors_are_explicit_and_sticky(dcam, changes, code):
    camera, values, _, _ = dcam
    values.update(changes)
    batch = camera.get_frame_receipts()
    assert batch.status == "error" and batch.issues[0].code == code
    values.update(wait=1, transfer=1, count=1, newest=0)
    assert camera.get_frame_receipts().issues[0].code == code


@pytest.mark.parametrize(
    "count,newest,code", [(1, 0, "counter_regression"), (3, 0, "buffer_order_changed")]
)
def test_dcam_detects_counter_reset_and_inconsistent_ring_order(
    dcam, count, newest, code
):
    camera, values, _, _ = dcam
    values.update(count=2, newest=1)
    camera.get_frame_receipts()
    values.update(count=count, newest=newest)
    assert camera.get_frame_receipts().issues[0].code == code


def test_dcam_stopped_event_retains_final_receipts(dcam):
    camera, values, _, api = dcam
    values.update(count=2, newest=1, event=api.DCAMWAIT_CAPEVENT_STOPPED)
    batch = camera.get_frame_receipts()
    assert batch.status == "stopped" and len(batch.receipts) == 2


def test_dcam_stop_snapshots_final_count_before_buffer_release(dcam):
    camera, values, events, _ = dcam
    values.update(count=2, newest=1)
    assert camera.stop_acquisition()
    assert events == ["stop", "transfer", "release"]
    assert camera.stop_acquisition()
    assert events == ["stop", "transfer", "release"]
    batch = camera.get_frame_receipts()
    assert batch.status == "stopped" and len(batch.receipts) == 2
    assert events == ["stop", "transfer", "release"]
    with pytest.raises(RuntimeError, match="new frame stream"):
        camera.start_acquisition(camera.data_buffer, 3)
    with pytest.raises(ValueError, match="reused"):
        camera.arm_frame_receipts(STREAM)


@pytest.mark.parametrize("release_result", [1, -1])
def test_dcam_final_counter_exception_still_releases_and_preserves_stopped_state(
    dcam, monkeypatch, release_result
):
    camera, values, events, api = dcam

    def failed_transfer(*args):
        events.append("transfer")
        raise OSError("final counter unavailable")

    monkeypatch.setattr(api, "dcamcap_transferinfo", failed_transfer)
    values["release"] = release_result
    assert camera.stop_acquisition() is (release_result > 0)
    assert not camera._receipt_state().running
    assert events == ["stop", "transfer", "release"]
    batch = camera.get_frame_receipts()
    assert batch.status == "error"
    assert batch.issues[0].code == "sdk_transfer_error"
    assert "final counter unavailable" in batch.issues[0].detail
    if release_result < 0:
        with pytest.raises(RuntimeError):
            camera.arm_frame_receipts(replace(STREAM, attempt_id=1))
        # A second stop can report already-stopped while buffer release succeeds.
        values.update(stop=-1, release=1)
        assert camera.stop_acquisition()
        assert events == ["stop", "transfer", "release", "stop", "release"]
    else:
        values["stop"] = -1
        assert camera.stop_acquisition()
        assert events == ["stop", "transfer", "release"]
    camera.arm_frame_receipts(replace(STREAM, attempt_id=1))


def test_dcam_failed_stop_does_not_release_live_dma_buffers(dcam):
    camera, values, events, _ = dcam
    values["stop"] = -1
    assert not camera.stop_acquisition()
    assert events == ["stop"]
    assert camera.get_frame_receipts().issues[0].code == "sdk_stop_error"
    with pytest.raises(RuntimeError):
        camera.arm_frame_receipts(replace(STREAM, attempt_id=1))
    values["stop"] = 1
    assert camera.stop_acquisition()
    camera.arm_frame_receipts(replace(STREAM, attempt_id=1))


def test_dcam_failed_release_blocks_restart_until_cleanup_retry(dcam):
    camera, values, _, _ = dcam
    values["release"] = -1
    assert not camera.stop_acquisition()
    assert camera.get_frame_receipts().issues[0].code == "sdk_release_error"
    with pytest.raises(RuntimeError):
        camera.arm_frame_receipts(replace(STREAM, attempt_id=1))
    values["release"] = 1
    assert camera.stop_acquisition()
    camera.arm_frame_receipts(replace(STREAM, attempt_id=1))


@pytest.mark.parametrize("operation", ["stop", "release"])
@pytest.mark.parametrize("failure", [-1, 0])
def test_legacy_cleanup_failure_blocks_receipt_arming_until_success(
    dcam, operation, failure
):
    camera, values, events, _ = dcam
    assert camera.stop_acquisition()
    camera.disarm_frame_receipts()
    assert camera.start_acquisition(camera.data_buffer, 3)
    assert not camera._receipt_state().enabled
    events.clear()
    values[operation] = failure
    assert not camera.stop_acquisition()
    if operation == "stop":
        assert camera._receipt_state().running
        assert events == ["stop", "release"]
    else:
        assert not camera._receipt_state().running
        assert events == ["stop", "release"]
    with pytest.raises(RuntimeError):
        camera.arm_frame_receipts(replace(STREAM, attempt_id=1))
    # Ordinary acquisition preserves its retry contract. Receipt ownership
    # still requires a subsequent confirmed stop and release.
    assert camera.start_acquisition(camera.data_buffer, 3)
    with pytest.raises(RuntimeError):
        camera.arm_frame_receipts(replace(STREAM, attempt_id=1))
    values[operation] = 1
    assert camera.stop_acquisition()
    camera.arm_frame_receipts(replace(STREAM, attempt_id=1))
    assert camera.start_acquisition(camera.data_buffer, 3)


@pytest.mark.parametrize("operation", ["dcamcap_stop", "dcambuf_release"])
def test_legacy_cleanup_exception_blocks_receipt_arming(dcam, monkeypatch, operation):
    camera, _, _, api = dcam
    assert camera.stop_acquisition()
    camera.disarm_frame_receipts()
    assert camera.start_acquisition(camera.data_buffer, 3)
    original = getattr(api, operation)

    def failed(*args):
        raise OSError("capture connection lost")

    monkeypatch.setattr(api, operation, failed)
    with pytest.raises(OSError, match="connection lost"):
        camera.stop_acquisition()
    with pytest.raises(RuntimeError):
        camera.arm_frame_receipts(replace(STREAM, attempt_id=1))
    monkeypatch.setattr(api, operation, original)
    assert camera.stop_acquisition()
    camera.arm_frame_receipts(replace(STREAM, attempt_id=1))


def test_dcam_failed_start_does_not_consume_stream_identity(dcam, monkeypatch):
    camera, _, _, api = dcam
    assert camera.stop_acquisition()
    next_stream = replace(STREAM, attempt_id=1)
    camera.arm_frame_receipts(next_stream)
    monkeypatch.setattr(api, "dcamcap_start", lambda *args: -1)
    assert not camera.start_acquisition(camera.data_buffer, 3)
    monkeypatch.setattr(api, "dcamcap_start", lambda *args: 1)
    assert camera.start_acquisition(camera.data_buffer, 3)
    assert camera._receipt_state().stream == next_stream


@pytest.mark.parametrize("operation", ["dcambuf_attach", "dcamcap_start"])
def test_dcam_receipt_start_requires_positive_sdk_success(dcam, monkeypatch, operation):
    camera, _, _, api = dcam
    assert camera.stop_acquisition()
    camera.arm_frame_receipts(replace(STREAM, attempt_id=1))
    monkeypatch.setattr(api, operation, lambda *args: 0)
    assert not camera.start_acquisition(camera.data_buffer, 3)
    assert not camera._receipt_state().running


def test_synthetic_generation_failure_is_an_explicit_receipt_error(synthetic):
    synthetic.tif_images = [[np.zeros((1, 4), np.uint16)]]
    with pytest.raises(ValueError):
        synthetic.generate_new_frame()
    batch = synthetic.get_frame_receipts()
    assert batch.status == "error" and batch.issues[0].code == "capture_error"


def test_dcam_explicitly_rejects_unqualified_copy_and_legacy_polling(dcam):
    camera, values, _, _ = dcam
    values.update(count=1, newest=0)
    receipt = camera.get_frame_receipts().receipts[0]
    caps = camera.get_frame_receipt_capabilities()
    assert caps.supported and not caps.stable_copy
    with pytest.raises(NotImplementedError, match="DMA"):
        camera.copy_frame(receipt, np.empty((2, 3), np.uint16))
    with pytest.raises(RuntimeError, match="Legacy"):
        camera.get_frames()


@pytest.mark.parametrize("timeout", [-1, 5001, True, 0.5])
def test_receipt_timeout_is_bounded_and_validated(synthetic, dcam, timeout):
    for camera in (synthetic, dcam[0]):
        with pytest.raises(ValueError):
            camera.get_frame_receipts(timeout)
