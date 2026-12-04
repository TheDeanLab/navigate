"""CameraBase behavior with a deterministic producer, without vendor SDK imports."""

from copy import deepcopy
from threading import RLock
from typing import Any

import numpy as np
import pytest

from navigate.model.device_startup_functions import start_device
from navigate.model.devices.camera.base import CameraBase
from navigate.model.devices.camera.prodrive import ProdriveYooka21FCamera
from navigate.model.devices.camera.shared_connection import (
    SharedCameraConnectionFactory,
)
from navigate.model.frame_pipeline import FrameStream


class ProducerFrame:
    def __init__(self, connection, frame_id, value=19):
        self.connection = connection
        self.frame_id = frame_id
        self.timestamp_ns = frame_id * 1000
        self.array = np.full(
            (connection.values["Height"], connection.values["Width"]),
            value,
            dtype="uint8" if connection.values["PixelFormat"] == "Mono8" else "uint16",
        )
        self.released = False
        self.fail_release = False
        self.copies = 0

    def copy(self, target):
        if self.released:
            raise RuntimeError("producer lease is already returned")
        if target.shape != self.array.shape or target.dtype != self.array.dtype:
            raise ValueError("shape or dtype mismatch")
        np.copyto(target, self.array, casting="no")
        self.copies += 1

    def release(self):
        if self.fail_release:
            raise RuntimeError("queue failed")
        if not self.released:
            self.connection.held.remove(self)
            self.released = True


class Producer:
    stable_copy = True

    @property
    def cleanup_failed(self):
        return self.blocked

    @property
    def transport_info(self):
        return {
            "payload_size": self.read_node("PayloadSize"),
            "payload_source": "fake GenTL stream",
        }

    def __init__(self):
        self.lock = RLock()
        self.identity = {
            "vendor": "Prodrive",
            "model": "Yooka-21F",
            "serial_number": "test-yooka",
        }
        self.owner = None
        self.active = False
        self.closed = 0
        self.blocked = False
        self.values: dict[str, Any] = {
            "Width": 64,
            "Height": 64,
            "WidthMax": 64,
            "HeightMax": 64,
            "OffsetX": 0,
            "OffsetY": 0,
            "BinningHorizontal": 1,
            "BinningVertical": 1,
            "PixelFormat": "Mono12",
            "ExposureTime": 1000.0,
            "ExposureMode": "Timed",
            "AcquisitionMode": "Continuous",
            "AcquisitionFrameRate": 500.0,
            "AcquisitionFrameRateEnable": False,
            "TriggerSelector": "FrameStart",
            "ptDeviceState": "Idle",
        }
        self.banks = {
            bank: {
                "TriggerMode": "Off",
                "TriggerSource": "Software",
                "TriggerActivation": "RisingEdge",
            }
            for bank in ("AcquisitionStart", "FrameStart")
        }
        self.writes = []
        self.frames = []
        self.held = []
        self.started = 0
        self.num_buffers = 0
        self.fail_write = None
        self.fail_stop = False
        self.stall_start = False
        self.stall_stop = False
        self.fail_close = False

    def claim(self, owner):
        if self.blocked or self.owner not in (None, owner):
            raise RuntimeError("owner busy or blocked")
        self.owner = owner

    def release(self, owner):
        assert self.owner is owner
        if self.active or self.held or self.blocked:
            raise RuntimeError("cleanup unresolved")
        self.owner = None

    def mark_cleanup_failed(self, owner, reason):
        assert self.owner is owner
        self.blocked = True

    def read_node(self, name):
        if name == "PayloadSize":
            return (
                self.values["Width"]
                * self.values["Height"]
                * (1 if self.values["PixelFormat"] == "Mono8" else 2)
            )
        if name in self.banks["FrameStart"]:
            return self.banks[self.values["TriggerSelector"]][name]
        return self.values[name]

    def describe_node(self, name):
        return {
            "value": self.values.get(name),
            "minimum": 32 if name in ("Width", "Height") else 1.0,
            "maximum": 500.0 if name == "AcquisitionFrameRate" else 64,
            "increment": 32 if name in ("Width", "Height") else 1,
            "choices": ("Mono8", "Mono10", "Mono10p", "Mono12", "Mono12p"),
            "writable": True,
            "readable": True,
        }

    def write_nodes(self, owner, values):
        assert self.owner is owner and not self.active
        if self.blocked:
            raise RuntimeError("blocked")
        if self.fail_write and self.fail_write(values):
            raise RuntimeError("write failed")
        self.writes.append(dict(values))
        for name, value in values.items():
            if name in self.banks["FrameStart"]:
                self.banks[self.values["TriggerSelector"]][name] = value
            else:
                self.values[name] = value
            if name == "Height":
                self.values["OffsetY"] = (self.values["HeightMax"] - value) // 2
        return dict(values)

    def start(self, owner, num_buffers):
        assert self.owner is owner
        self.started += 1
        self.active = True
        self.values["ptDeviceState"] = "Starting" if self.stall_start else "Active"
        self.num_buffers = num_buffers

    def fetch(self, owner, timeout_s):
        assert self.owner is owner and self.active
        assert timeout_s > 0
        if not self.frames:
            return None
        frame = self.frames.pop(0)
        self.held.append(frame)
        return frame

    def stop(self, owner):
        assert self.owner is owner
        if self.fail_stop or self.held:
            raise RuntimeError("stop failed")
        self.active = False
        self.values["ptDeviceState"] = "Stopping" if self.stall_stop else "Idle"

    def close(self):
        if self.fail_close or self.owner or self.active or self.held:
            raise RuntimeError("close failed")
        self.closed += 1


def configuration():
    return {
        "configuration": {
            "microscopes": {
                "scope": {
                    "camera": {
                        "hardware": {
                            "type": "ProdriveYooka21F",
                            "serial_number": "test-yooka",
                            "cti_path": "/producer.cti",
                            "trigger_source": "LinkTrigger0",
                            "ready_timeout_s": 0.001,
                        }
                    }
                }
            }
        }
    }


@pytest.fixture
def camera(monkeypatch):
    monkeypatch.setattr(
        CameraBase, "get_offset_variance_maps", lambda self: (None, None)
    )
    monkeypatch.setattr(SharedCameraConnectionFactory, "_connections", {})
    producer = Producer()
    config = configuration()
    spec = ProdriveYooka21FCamera.connection_spec(
        config["configuration"]["microscopes"]["scope"]["camera"]["hardware"]
    )
    lease = SharedCameraConnectionFactory.acquire_connection(
        spec, lambda *args: producer
    )
    camera = ProdriveYooka21FCamera("scope", lease, config)
    yield camera, producer
    # Emulated blocked cases intentionally retain ownership; do not claim real cleanup.
    producer.blocked = producer.fail_stop = producer.fail_close = (
        producer.stall_stop
    ) = False
    for frame in list(producer.held):
        frame.fail_release = False
        frame.release()
    camera._pending.clear()
    camera._unissued.clear()
    if producer.owner is not None and not camera._claimed:
        producer.owner = None
    camera.close_camera()


def ring(camera, capacity=2):
    return [
        np.zeros(
            (camera.y_pixels, camera.x_pixels), dtype=camera.get_image_format().dtype
        )
        for _ in range(capacity)
    ]


def test_implements_existing_camera_contract(camera):
    camera, _ = camera
    assert not ProdriveYooka21FCamera.__abstractmethods__
    assert isinstance(camera, CameraBase)
    assert camera.camera_parameters["supported_sensor_modes"] == ["Normal"]
    assert camera.camera_parameters["supported_trigger_sources"] == [
        "External",
        "Internal",
    ]
    assert camera.get_camera_geometry() == {
        "x_pixels_min": 32,
        "x_pixels_max": 64,
        "x_pixels_step": 32,
        "y_pixels_min": 32,
        "y_pixels_max": 64,
        "y_pixels_step": 32,
    }


@pytest.mark.parametrize("bits,dtype", [(8, "uint8"), (10, "uint16"), (12, "uint16")])
def test_live_precision_and_legacy_owned_ring(camera, bits, dtype):
    camera, producer = camera
    assert camera.set_bit_depth(bits) == bits
    assert camera.get_image_format().dtype == dtype
    assert camera.get_advanced_setting_capabilities()["bit_depth"].choices == (
        8,
        10,
        12,
    )
    buffers = ring(camera)
    camera.initialize_image_series(buffers)
    for frame_id in (56, 57, 58):
        producer.frames.append(ProducerFrame(producer, frame_id, value=frame_id))
        slot = camera.get_new_frame()[0]
        assert slot == (frame_id - 56) % 2
        assert np.all(buffers[slot] == frame_id)
        assert not producer.held
    camera.close_image_series()
    assert not camera.is_acquiring and producer.owner is None


@pytest.mark.parametrize("pixel_format", ["Mono10p", "Mono12p", "Mono16", "RGB8"])
def test_unsupported_formats_fail_before_acquisition(camera, pixel_format):
    camera, producer = camera
    producer.values["PixelFormat"] = pixel_format
    with pytest.raises(ValueError, match="pixel format"):
        camera.initialize_image_series([np.zeros((64, 64), dtype="uint16")])
    assert producer.started == 0 and producer.owner is None


@pytest.mark.parametrize(
    "call",
    [
        lambda c: c.set_sensor_mode("Light-Sheet"),
        lambda c: c.set_readout_direction("Top-to-Bottom"),
        lambda c: c.set_line_interval(0.001),
        lambda c: c.calculate_light_sheet_exposure_time(0.01, 32),
        lambda c: c.set_binning("2x2"),
        lambda c: c.set_bit_depth(16),
    ],
)
def test_unsupported_modes_are_explicit(camera, call):
    camera, producer = camera
    with pytest.raises(ValueError):
        call(camera)
    assert producer.writes == []


def test_trigger_configures_two_banks_and_requires_explicit_wiring(camera):
    camera, producer = camera
    producer.banks["AcquisitionStart"]["TriggerMode"] = "On"
    camera.set_trigger_mode("External")
    assert producer.banks["AcquisitionStart"]["TriggerMode"] == "Off"
    assert producer.banks["FrameStart"] == {
        "TriggerMode": "On",
        "TriggerSource": "LinkTrigger0",
        "TriggerActivation": "RisingEdge",
    }
    camera.set_trigger_mode("Internal")
    assert producer.banks["FrameStart"]["TriggerMode"] == "Off"
    camera.camera_parameters["hardware"].pop("trigger_source")
    writes = len(producer.writes)
    with pytest.raises(ValueError, match="actual Yooka"):
        camera.set_trigger_mode("External")
    assert len(producer.writes) == writes


def test_trigger_failure_restores_both_banks(camera):
    camera, producer = camera
    producer.banks["AcquisitionStart"]["TriggerMode"] = "On"
    before = deepcopy(producer.banks)
    producer.fail_write = lambda values: values.get("TriggerSource") == "LinkTrigger0"
    with pytest.raises(RuntimeError, match="write failed"):
        camera.set_trigger_mode("External")
    assert producer.banks == before
    assert producer.values["TriggerSelector"] == "FrameStart"
    assert producer.owner is None


def test_exposure_probe_restores_and_readout_is_conservative_live_period(camera):
    camera, producer = camera
    previous = producer.values["ExposureTime"]
    timing = camera.confirm_exposure_timing(0.0008)
    assert timing.exposure_time == timing.sweep_time == 0.0008
    assert timing.line_interval is None
    assert producer.values["ExposureTime"] == previous
    assert camera.calculate_readout_time() == 0.002
    camera.set_exposure_time(0.002)
    assert camera.get_exposure_time() == 0.002


def test_failed_probe_rollback_blocks_all_shared_owners(camera):
    camera, producer = camera
    producer.fail_write = lambda values: values.get("ExposureTime") == 1000
    with pytest.raises(RuntimeError):
        camera.confirm_exposure_timing(0.0008)
    assert producer.blocked and producer.owner is camera._owner
    with pytest.raises(RuntimeError, match="blocked"):
        producer.claim(object())


def test_roi_is_centered_vertically_and_rejects_invalid_requests(camera):
    camera, producer = camera
    camera.set_ROI_and_binning(32, 32, 16, 32, "1x1")
    assert (camera.x_pixels, camera.y_pixels) == (32, 32)
    assert producer.values["OffsetY"] == 16
    assert producer.values["OffsetX"] == 0
    with pytest.raises(ValueError, match="centered"):
        camera.set_ROI(32, 32, 16, 16)
    with pytest.raises(ValueError, match="increments"):
        camera.set_ROI(33, 32, 32, 32)


def test_receipt_holds_exact_producer_until_copy_and_release(camera):
    camera, producer = camera
    stream = FrameStream("acq", "sweep", 0, "camera")
    camera.arm_frame_receipts(stream)
    camera.initialize_image_series(ring(camera))
    producer.frames.append(ProducerFrame(producer, 500))
    batch = camera.get_frame_receipts()
    receipt = batch.receipts[0]
    assert (
        receipt.camera_sequence,
        receipt.buffer_slot,
        receipt.buffer_generation,
    ) == (0, 0, 0)
    assert batch.camera_count == 1 and len(producer.held) == 1
    with pytest.raises(RuntimeError, match="outstanding"):
        camera.close_image_series()
    with pytest.raises(RuntimeError, match="receipt interface"):
        camera.get_new_frame()
    target = np.empty((64, 64), dtype="uint16")
    camera.copy_frame(receipt, target)
    assert np.all(target == 19) and not producer.held
    with pytest.raises(ValueError, match="stale"):
        camera.copy_frame(receipt, target)
    camera.close_image_series()
    with pytest.raises(ValueError, match="reused"):
        camera.arm_frame_receipts(stream)
    with pytest.raises(RuntimeError, match="new frame stream"):
        camera.initialize_image_series(ring(camera))


def test_receipt_copy_return_failure_retains_lease_for_retry(camera):
    camera, producer = camera
    camera.arm_frame_receipts(FrameStream("a", "s", 0, "c"))
    camera.initialize_image_series(ring(camera))
    frame = ProducerFrame(producer, 10)
    producer.frames.append(frame)
    receipt = camera.get_frame_receipts().receipts[0]
    frame.fail_release = True
    target = np.empty((64, 64), dtype="uint16")
    with pytest.raises(RuntimeError, match="queue failed"):
        camera.copy_frame(receipt, target)
    assert len(producer.held) == len(camera._pending) == 1
    frame.fail_release = False
    camera.copy_frame(receipt, target)
    assert not camera._pending


@pytest.mark.parametrize(
    "second,issue",
    [
        (12, "camera_sequence_gap"),
        (10, "counter_regression"),
        (9, "counter_regression"),
    ],
)
def test_sequence_loss_and_regression_are_latched(camera, second, issue):
    camera, producer = camera
    camera.arm_frame_receipts(FrameStream("a", "s", 0, "c"))
    camera.initialize_image_series(ring(camera))
    producer.frames = [ProducerFrame(producer, 10), ProducerFrame(producer, second)]
    receipt = camera.get_frame_receipts().receipts[0]
    camera.copy_frame(receipt, np.empty((64, 64), dtype="uint16"))
    batch = camera.get_frame_receipts()
    assert batch.status == "error" and batch.issues[0].code == issue
    assert camera.get_frame_receipts() == batch
    assert not producer.held


def test_pending_receipts_are_bounded_and_consumable_after_failure(camera):
    camera, producer = camera
    camera.arm_frame_receipts(FrameStream("a", "s", 0, "c"))
    camera.initialize_image_series(ring(camera, 1))
    producer.frames = [ProducerFrame(producer, 10), ProducerFrame(producer, 11)]
    receipt = camera.get_frame_receipts().receipts[0]
    assert camera.get_frame_receipts().issues[0].code == "buffer_backpressure"
    assert len(producer.frames) == len(producer.held) == 1
    camera.copy_frame(receipt, np.empty((64, 64), dtype="uint16"))
    camera.close_image_series()


def test_stop_failure_keeps_owner_and_can_be_retried(camera):
    camera, producer = camera
    camera.initialize_image_series(ring(camera))
    producer.fail_stop = True
    with pytest.raises(RuntimeError, match="stop failed"):
        camera.close_image_series()
    assert camera.is_acquiring and camera._claimed
    with pytest.raises(RuntimeError):
        producer.claim(object())
    producer.fail_stop = False
    camera.close_image_series()
    assert producer.owner is None


def test_unconfirmed_remote_stop_does_not_release_owner(camera):
    camera, producer = camera
    camera.initialize_image_series(ring(camera))
    producer.stall_stop = True
    with pytest.raises(RuntimeError, match="Idle"):
        camera.close_image_series()
    assert producer.blocked and camera._claimed


def test_start_waits_for_confirmed_active_state(camera):
    camera, producer = camera
    producer.stall_start = True
    with pytest.raises(RuntimeError, match="Active"):
        camera.initialize_image_series(ring(camera))
    assert not camera.is_acquiring and producer.owner is None


def test_shared_microscope_startup_and_conflicting_producer(camera, monkeypatch):
    camera, producer = camera
    monkeypatch.setattr(
        ProdriveYooka21FCamera,
        "connect",
        lambda *args: pytest.fail("duplicate physical open"),
    )
    config = configuration()
    other = start_device("scope", config, "camera")
    assert other.camera_controller is camera.camera_controller
    camera.initialize_image_series(ring(camera))
    with pytest.raises(RuntimeError):
        other.set_exposure_time(0.001)
    other.close_camera()
    assert producer.closed == 0 and camera.is_acquiring
    config["configuration"]["microscopes"]["scope"]["camera"]["hardware"][
        "cti_path"
    ] = "/different.cti"
    with pytest.raises(ValueError, match="incompatible"):
        start_device("scope", config, "camera")


def test_virtual_device_does_not_open_prodrive(camera, monkeypatch):
    _, producer = camera
    monkeypatch.setattr(
        ProdriveYooka21FCamera, "connect", lambda *args: pytest.fail("physical open")
    )
    config = configuration()
    config["experiment"] = {"CameraParameters": {"scope": {}}}
    virtual = start_device("scope", config, "camera", is_synthetic=True)
    assert type(virtual).__name__ == "SyntheticCamera"
    assert producer.started == 0


def test_same_exposure_is_safe_during_capture_but_change_rejected(camera):
    camera, producer = camera
    camera.set_exposure_time(0.0008)
    camera.initialize_image_series(ring(camera))
    before = len(producer.writes)
    assert camera.set_exposure_time(0.0008)
    assert len(producer.writes) == before
    with pytest.raises(RuntimeError, match="same confirmed exposure"):
        camera.set_exposure_time(0.0009)
    assert len(producer.writes) == before and camera.is_acquiring


def test_aggregate_buffer_budget_checked_before_producer_start(camera):
    camera, producer = camera
    camera.camera_parameters["hardware"]["max_buffer_bytes"] = 64 * 64 * 2 * 3
    with pytest.raises(ValueError, match="host ring plus producer"):
        camera.initialize_image_series(ring(camera, 2))
    assert producer.started == 0 and producer.owner is None
    camera.camera_parameters["hardware"]["producer_buffers"] = 1
    camera.initialize_image_series(ring(camera, 2))
    assert producer.num_buffers == 1


def test_readiness_reads_acquisition_trigger_bank_and_restores_selector(
    camera, monkeypatch
):
    from navigate.model.devices.camera import yooka_slab

    camera, producer = camera
    producer.banks["AcquisitionStart"]["TriggerMode"] = "On"
    observed = {}

    def read(connection, **kwargs):
        observed.update(kwargs)
        assert connection.owner is camera._owner
        assert connection.values["TriggerSelector"] == "FrameStart"
        return "readbacks"

    monkeypatch.setattr(yooka_slab, "read_yooka_readbacks", read)
    monkeypatch.setattr(yooka_slab, "evaluate_yooka_slab", lambda data, **kwargs: data)
    assert camera.get_slab_readiness(frame_period_ns=1000) == "readbacks"
    assert observed["acquisition_start_trigger_mode"] == "On"
    assert producer.owner is None
    assert producer.banks["AcquisitionStart"]["TriggerMode"] == "On"


def test_readiness_selector_restore_failure_retains_ownership(camera):
    from navigate.model.devices.camera.yooka_slab import YookaReadinessError

    camera, producer = camera
    producer.fail_write = lambda values: values.get("TriggerSelector") == "FrameStart"
    with pytest.raises(YookaReadinessError) as error:
        camera.get_slab_readiness(frame_period_ns=1000)
    assert error.value.recovery_required and producer.blocked
    assert producer.owner is camera._owner


def test_real_transport_contract_copies_before_queue_and_closes(camera):
    from test.model.devices.APIs.prodrive.test_gentl import (
        Harvester,
        Node,
        RawBuffer,
        connect,
    )

    _, _ = camera
    harvester = Harvester()
    acquirer = harvester.acquirer
    for key, value in {
        "WidthMax": 4,
        "HeightMax": 3,
        "BinningHorizontal": 1,
        "BinningVertical": 1,
        "ExposureMode": "Timed",
        "ptDeviceState": "Idle",
    }.items():
        setattr(acquirer.nodes, key, Node(value))
    for name in ("Width", "Height", "ExposureTime"):
        getattr(acquirer.nodes, name).min = 1
    start, stop = acquirer.start, acquirer.stop

    def start_active(**kwargs):
        start(**kwargs)
        acquirer.nodes.ptDeviceState.value = "Active"

    def stop_idle():
        stop()
        acquirer.nodes.ptDeviceState.value = "Idle"

    acquirer.start, acquirer.stop = start_active, stop_idle
    transport, _ = connect(harvester)
    config = configuration()
    hardware = config["configuration"]["microscopes"]["scope"]["camera"]["hardware"]
    hardware["serial_number"] = "S42"
    lease = SharedCameraConnectionFactory.acquire_connection(
        ProdriveYooka21FCamera.connection_spec(hardware), lambda *args: transport
    )
    real_camera = ProdriveYooka21FCamera("scope", lease, config)
    real_camera.arm_frame_receipts(FrameStream("a", "s", 0, "c"))
    real_camera.initialize_image_series(ring(real_camera, 2))
    raw = RawBuffer(frame_id=42)
    original = raw.component.data.copy().reshape(3, 4)
    acquirer.delivery.append(raw)
    receipt = real_camera.get_frame_receipts().receipts[0]
    assert raw.queues == 0 and transport.held_frames == 1
    target = np.empty((3, 4), dtype="uint8")
    real_camera.copy_frame(receipt, target)
    assert np.array_equal(target, original)
    assert raw.queues == 1 and np.all(raw.component.data == 99)
    real_camera.close_camera()
    assert harvester.resets == acquirer.destroys == 1


def test_setting_restore_recovers_dependent_frame_rate_and_enable(camera):
    camera, producer = camera
    previous = camera.snapshot_advanced_settings()
    producer.values.update(
        AcquisitionFrameRate=100.0, AcquisitionFrameRateEnable=True, ExposureTime=5000.0
    )
    camera.restore_advanced_settings(previous)
    assert camera.snapshot_advanced_settings() == previous
    writes = producer.writes
    short_exposure = next(
        i for i, value in enumerate(writes) if value.get("ExposureTime") == 1.0
    )
    rate_restore = next(
        i
        for i, value in enumerate(writes)
        if value.get("AcquisitionFrameRate") == 500.0
    )
    assert short_exposure < rate_restore


@pytest.mark.parametrize("exposure_us", [123.0, 123.5, 800.0])
def test_confirmed_exposure_roundtrip_is_accepted_without_writes(camera, exposure_us):
    camera, producer = camera
    camera.set_exposure_time(exposure_us / 1e6)
    producer.values["ExposureTime"] = exposure_us
    camera.initialize_image_series(ring(camera))
    before = list(producer.writes)
    assert camera.set_exposure_time(camera.get_exposure_time())
    assert producer.writes == before
    with pytest.raises(RuntimeError, match="cannot change"):
        camera.set_exposure_time((exposure_us + 0.5) / 1e6)


def test_copy_failure_releases_all_failed_capture_leases_and_allows_stop(camera):
    camera, producer = camera
    camera.arm_frame_receipts(FrameStream("copy-failure", "s", 0, "c"))
    camera.initialize_image_series(ring(camera))
    producer.frames = [ProducerFrame(producer, 1), ProducerFrame(producer, 2)]
    batch = camera.get_frame_receipts()
    assert len(batch.receipts) == 2
    with pytest.raises(ValueError):
        camera.copy_frame(batch.receipts[0], np.empty((1, 1), dtype="uint16"))
    assert camera.get_frame_receipts().issues[0].code == "camera_copy_error"
    camera.close_image_series()
    assert not producer.held and not camera._pending and not camera.is_acquiring


def test_batched_receipts_respect_limit_and_producer_capacity(camera):
    camera, producer = camera
    camera.arm_frame_receipts(FrameStream("batched", "s", 0, "c"))
    camera.initialize_image_series(ring(camera, 4))
    producer.frames = [ProducerFrame(producer, n) for n in range(6)]
    first = camera.get_frame_receipts(max_frames=2)
    second = camera.get_frame_receipts(max_frames=10)
    assert [r.camera_sequence for r in first.receipts] == [0, 1]
    assert [r.camera_sequence for r in second.receipts] == [2, 3]
    assert len(producer.frames) == 2
    for receipt in first.receipts + second.receipts:
        camera.copy_frame(receipt, np.empty((64, 64), dtype="uint16"))
    tail = camera.get_frame_receipts(max_frames=3)
    assert [r.camera_sequence for r in tail.receipts] == [4, 5]
    for receipt in tail.receipts:
        camera.copy_frame(receipt, np.empty((64, 64), dtype="uint16"))


def test_readiness_failure_exposes_retry_for_same_camera_owner(camera, monkeypatch):
    from navigate.model.devices.camera.yooka_slab import YookaReadinessError

    camera, producer = camera
    producer.fail_write = lambda values: values.get("TriggerSelector") == "FrameStart"
    with pytest.raises(YookaReadinessError) as error:
        camera.get_slab_readiness(frame_period_ns=1000)
    attempts = []

    def restore(owner, values):
        assert owner is producer.owner
        attempts.append(dict(values))
        if producer.fail_write:
            raise RuntimeError("selector still unavailable")
        producer.values.update(values)
        producer.blocked = False

    monkeypatch.setattr(producer, "restore_failed_settings", restore, raising=False)
    with pytest.raises(RuntimeError, match="still unavailable"):
        error.value.recover()
    assert producer.owner is camera._owner
    producer.fail_write = None
    assert error.value.recover()
    assert producer.owner is None and not producer.blocked
    assert attempts == [{"TriggerSelector": "FrameStart"}] * 2
