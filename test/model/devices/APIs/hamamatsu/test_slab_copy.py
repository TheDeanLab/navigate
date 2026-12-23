"""Mock SDK tests for owned copying; these do not qualify a physical camera."""

import ctypes

import numpy as np
import pytest

from navigate.model.frame_pipeline import FrameStream
from test.model.devices.APIs.hamamatsu.test_hamamatsu_platform import load_api
from test.model.devices.camera.test_quest_slab import make_readbacks


@pytest.fixture
def sdk(monkeypatch):
    api, _ = load_api(monkeypatch)
    monkeypatch.setattr(api.DCAM, "__del__", lambda self: None)
    camera = api.DCAM.__new__(api.DCAM)
    camera._DCAM__hdcam = ctypes.c_void_p(123)
    camera._DCAM__hdcamwait = ctypes.c_void_p(456)
    observation = {
        "total": 0,
        "newest": -1,
        "stamp": 100,
        "transfer": 1,
        "copy": 1,
        "stop": 1,
        "release": 1,
        "start": 1,
        "alloc": 1,
        "wait": 1,
    }
    calls = []
    values = dict(make_readbacks().properties)
    properties = {api.property_dict[name]: value for name, value in values.items()}
    identity = {
        0x04000101: "CoaXPress",
        0x04000102: "S/N: 12345",
        0x04000104: "C15550-22UP",
        0x04000105: "camera-test",
        0x04000106: "driver-test",
        0x04000108: "4.0.7087",
    }

    def prop(handle, identifier, output):
        output._obj.value = properties[identifier]
        return 1

    def string(handle, output):
        descriptor = output._obj
        pointer = ctypes.c_void_p.from_address(
            ctypes.addressof(descriptor) + api.DCAMDEV_STRING.text.offset
        ).value
        ctypes.memmove(
            pointer,
            identity[descriptor.iString].encode() + b"\0",
            len(identity[descriptor.iString]) + 1,
        )
        return 1

    def record(name):
        def call(*args):
            calls.append(name)
            return observation[name]

        return call

    def transfer(handle, output):
        output._obj.nFrameCount = observation["total"]
        output._obj.nNewestFrameIndex = observation["newest"]
        return observation["transfer"]

    def copy(handle, output):
        calls.append("copy")
        frame = output._obj
        assert frame.type == frame.left == frame.top == frame.option == 0
        raw = (ctypes.c_uint16 * (frame.width * frame.height)).from_address(frame.buf)
        np.ctypeslib.as_array(raw)[:] = 321
        frame.framestamp = observation["stamp"]
        if "after_copy" in observation:
            observation.update(observation["after_copy"])
        return observation["copy"]

    for name, method in (
        ("dcamprop_getvalue", prop),
        ("dcamdev_getstring", string),
        ("dcambuf_alloc", record("alloc")),
        ("dcamcap_start", record("start")),
        ("dcamcap_stop", record("stop")),
        ("dcambuf_release", record("release")),
        ("dcamcap_transferinfo", transfer),
        ("dcambuf_copyframe", copy),
        ("dcamwait_start", record("wait")),
    ):
        monkeypatch.setattr(api, name, method)
    monkeypatch.setattr(
        api,
        "dcambuf_attach",
        lambda *args: pytest.fail("SDK mode must not attach buffers"),
    )
    return api, camera, observation, calls, properties, identity


def start(sdk, capacity=4):
    api, camera, _observation, _calls, properties, _identity = sdk
    properties[api.property_dict["image_width"]] = 3
    properties[api.property_dict["image_height"]] = 2
    camera.enable_slab_frame_copy()
    camera.arm_frame_receipts(FrameStream("a", "s", 0, "c"))
    assert camera.start_acquisition(None, capacity)
    return camera


def receipt(sdk, total=1, newest=0, **changes):
    sdk[2].update(total=total, newest=newest, **changes)
    return sdk[1].get_frame_receipts(max_frames=1).receipts[0]


def test_abi_copy_descriptor_matches_vendor_header(sdk):
    api = sdk[0]
    assert ctypes.sizeof(api.DCAM_TIMESTAMP) == 8
    assert ctypes.sizeof(api.DCAMBUF_FRAME) == 64
    assert api.DCAMBUF_FRAME.buf.offset == 16
    assert api.DCAMBUF_FRAME.timestamp.offset == 48
    assert api.DCAMBUF_FRAME.framestamp.offset == 56


def test_readback_is_checked_and_does_not_write_or_start(sdk):
    _, camera, _, calls, _, _ = sdk
    readbacks = camera.read_slab_readbacks()
    assert readbacks.camera_model == "C15550-22UP"
    properties = dict(readbacks.properties)
    assert properties["image_width"] == 4096
    assert not readbacks.stable_copy
    assert not readbacks.errors
    assert calls == []
    camera.enable_slab_frame_copy()
    assert camera.read_slab_readbacks().stable_copy
    assert calls == []


@pytest.mark.parametrize("status", [0, -1])
def test_failed_property_readbacks_remain_missing(sdk, monkeypatch, status):
    api, camera, *_ = sdk
    monkeypatch.setattr(api, "dcamprop_getvalue", lambda *args: status)
    readbacks = camera.read_slab_readbacks()
    assert all(value is None for _, value in readbacks.properties)
    assert readbacks.errors


def test_failed_identity_does_not_return_unchecked_strings(sdk, monkeypatch):
    api, camera, *_ = sdk
    monkeypatch.setattr(api, "dcamdev_getstring", lambda *args: -1)
    readbacks = camera.read_slab_readbacks()
    assert readbacks.transport is None
    assert readbacks.camera_model is None
    assert readbacks.errors


def test_settings_mutation_during_snapshot_is_reported(sdk, monkeypatch):
    api, camera, *_ = sdk
    original = api.dcamprop_getvalue
    seen = set()

    def changing(handle, identifier, output):
        result = original(handle, identifier, output)
        if identifier in seen:
            output._obj.value += 1
        seen.add(identifier)
        return result

    monkeypatch.setattr(api, "dcamprop_getvalue", changing)
    assert any("changed" in value for value in camera.read_slab_readbacks().errors)


def test_owned_copy_uses_measured_stamp_and_stopped_drain(sdk):
    camera = start(sdk)
    output = np.zeros((2, 3), np.uint16)
    camera.copy_frame(receipt(sdk), output)
    assert np.all(output == 321)
    sdk[2].update(total=2, newest=1, stamp=101)
    assert camera.stop_acquisition()
    assert "release" not in sdk[3]
    final = camera.get_frame_receipts(max_frames=1)
    assert final.status == "stopped"
    camera.copy_frame(final.receipts[0], output)
    camera.disarm_frame_receipts()
    assert sdk[3] == ["alloc", "start", "wait", "copy", "stop", "copy", "release"]
    assert not camera.get_frame_receipt_capabilities().stable_copy


def test_bounded_receipts_preserve_all_sequences(sdk):
    camera = start(sdk, 8)
    sdk[2].update(total=5, newest=4)
    batches = [camera.get_frame_receipts(max_frames=2) for _ in range(3)]
    assert [len(batch.receipts) for batch in batches] == [2, 2, 1]
    assert [r.camera_sequence for b in batches for r in b.receipts] == list(range(5))
    assert all(b.camera_count == 5 for b in batches)
    assert not any(b.issues for b in batches)


def test_bounded_receipts_still_detect_counter_regression(sdk):
    camera = start(sdk, 8)
    receipt(sdk, 5, 4)
    sdk[2].update(total=4, newest=3)
    assert (
        camera.get_frame_receipts(max_frames=1).issues[0].code == "counter_regression"
    )


def test_live_copy_keeps_one_inflight_guard_slot(sdk):
    camera = start(sdk, 4)
    frame = receipt(sdk, 4, 3)
    with pytest.raises(RuntimeError, match="inflight"):
        camera.copy_frame(frame, np.empty((2, 3), np.uint16))
    assert "copy" not in sdk[3]
    assert camera.get_frame_receipts().status == "error"


def test_stopped_copy_may_use_entire_completed_ring(sdk):
    camera = start(sdk, 4)
    frame = receipt(sdk, 4, 3)
    camera.stop_acquisition()
    camera.copy_frame(frame, np.empty((2, 3), np.uint16))


def test_copy_that_crosses_guard_fails_after_native_copy(sdk):
    camera = start(sdk, 4)
    frame = receipt(sdk, 3, 2)
    sdk[2]["after_copy"] = {"total": 4, "newest": 3}
    with pytest.raises(RuntimeError, match="inflight"):
        camera.copy_frame(frame, np.empty((2, 3), np.uint16))
    assert camera.get_frame_receipts().issues[0].code == "sdk_copy_error"


@pytest.mark.parametrize("stamp", [100, 102, -1])
def test_duplicate_skipped_or_invalid_frame_stamp_invalidates_capture(sdk, stamp):
    camera = start(sdk)
    output = np.empty((2, 3), np.uint16)
    camera.copy_frame(receipt(sdk), output)
    with pytest.raises(RuntimeError, match="stamp"):
        camera.copy_frame(receipt(sdk, 2, 1, stamp=stamp), output)
    assert camera.get_frame_receipts().status == "error"


@pytest.mark.parametrize("change", [{"copy": 0}, {"copy": -1}, {"transfer": -1}])
def test_native_failures_cannot_publish_copy(sdk, change):
    camera = start(sdk)
    frame = receipt(sdk)
    sdk[2].update(change)
    with pytest.raises(RuntimeError):
        camera.copy_frame(frame, np.empty((2, 3), np.uint16))
    assert camera.get_frame_receipts().status == "error"


def test_stopped_buffers_block_rearm_until_release(sdk):
    camera = start(sdk)
    camera.stop_acquisition()
    with pytest.raises(RuntimeError, match="Release"):
        camera.arm_frame_receipts(FrameStream("a", "s", 1, "c"))
    camera.disarm_frame_receipts()
    camera.enable_slab_frame_copy()
    camera.arm_frame_receipts(FrameStream("a", "s", 1, "c"))
    assert camera.start_acquisition(None, 4)


@pytest.mark.parametrize("operation", ["alloc", "start"])
def test_failed_prepare_retains_cleanup_responsibility(sdk, operation):
    sdk[2][operation] = -1
    with pytest.raises(RuntimeError):
        start(sdk)
    camera = sdk[1]
    with pytest.raises(RuntimeError):
        camera.arm_frame_receipts(FrameStream("a", "s", 1, "c"))
    camera.stop_acquisition()
    camera.disarm_frame_receipts()
    assert "release" in sdk[3]


def test_stop_and_release_failure_can_be_retried_without_false_idle(sdk):
    camera = start(sdk)
    sdk[2]["stop"] = -1
    with pytest.raises(RuntimeError):
        camera.stop_acquisition()
    with pytest.raises(RuntimeError):
        camera.disarm_frame_receipts()
    sdk[2]["stop"] = 1
    camera.stop_acquisition()
    sdk[2]["release"] = -1
    with pytest.raises(RuntimeError):
        camera.disarm_frame_receipts()
    with pytest.raises(RuntimeError):
        camera.enable_slab_frame_copy()
    sdk[2]["release"] = 1
    camera.disarm_frame_receipts()
    camera.enable_slab_frame_copy()


def test_missing_optional_sdk_symbol_preserves_legacy_and_refuses_optin(
    sdk, monkeypatch
):
    api, camera, *_ = sdk
    monkeypatch.setattr(api, "dcambuf_copyframe", None)
    with pytest.raises(NotImplementedError):
        camera.enable_slab_frame_copy()
    assert not camera.get_frame_receipt_capabilities().stable_copy


def test_small_ring_is_rejected_before_allocation(sdk):
    with pytest.raises(ValueError, match="at least two"):
        start(sdk, 1)
    assert not sdk[3]


def test_transfer_regression_since_receipt_is_rejected(sdk):
    camera = start(sdk, 8)
    frame = receipt(sdk, 5, 4)
    sdk[2].update(total=4, newest=3)
    with pytest.raises(RuntimeError, match="counter"):
        camera.copy_frame(frame, np.empty((2, 3), np.uint16))
    assert "copy" not in sdk[3]


@pytest.mark.parametrize("name", ["dcamwait_start", "dcamcap_transferinfo"])
def test_receipt_sdk_exception_becomes_sticky_issue(sdk, monkeypatch, name):
    camera = start(sdk)

    def fail(*args):
        raise RuntimeError()

    monkeypatch.setattr(sdk[0], name, fail)
    assert camera.get_frame_receipts().status == "error"
    assert camera.get_frame_receipts().status == "error"
    camera.stop_acquisition()
    camera.disarm_frame_receipts()
    assert "release" in sdk[3]


def test_final_transfer_failure_still_allows_confirmed_stop_and_release(sdk):
    camera = start(sdk)
    sdk[2]["transfer"] = -1
    assert camera.stop_acquisition()
    assert camera.get_frame_receipts().status == "error"
    camera.disarm_frame_receipts()
    assert sdk[3][-1] == "release"


def test_ring_origin_can_be_nonzero_without_guessing_frame_stamps(sdk):
    camera = start(sdk)
    frame = receipt(sdk, 1, 2, stamp=972)
    assert frame.buffer_slot == 2
    camera.copy_frame(frame, np.empty((2, 3), np.uint16))
    frame = receipt(sdk, 2, 3, stamp=973)
    camera.copy_frame(frame, np.empty((2, 3), np.uint16))


def test_malformed_receipt_and_target_do_not_enter_sdk(sdk):
    from dataclasses import replace

    camera = start(sdk)
    frame = receipt(sdk)
    with pytest.raises(RuntimeError, match="identity"):
        camera.copy_frame(
            replace(frame, buffer_generation=1), np.empty((2, 3), np.uint16)
        )
    assert "copy" not in sdk[3]


@pytest.mark.parametrize(
    "target",
    [
        np.zeros((2, 3), np.uint8),
        np.zeros((3, 2), np.uint16),
        np.zeros((2, 6), np.uint16)[:, ::2],
    ],
)
def test_invalid_target_is_rejected_before_sdk(sdk, target):
    camera = start(sdk)
    frame = receipt(sdk)
    with pytest.raises(ValueError, match="target"):
        camera.copy_frame(frame, target)
    assert "copy" not in sdk[3]


def test_readonly_target_is_rejected(sdk):
    camera = start(sdk)
    target = np.zeros((2, 3), np.uint16)
    target.setflags(write=False)
    with pytest.raises(ValueError, match="target"):
        camera.copy_frame(receipt(sdk), target)


def test_receipt_overrun_is_explicit_and_not_renumbered(sdk):
    camera = start(sdk)
    sdk[2].update(total=7, newest=2)
    batch = camera.get_frame_receipts(max_frames=2)
    assert batch.issues[0].code == "buffer_overrun"
    assert batch.issues[0].count == 3
    assert [item.camera_sequence for item in batch.receipts] == [3, 4]
    with pytest.raises(ValueError, match="consecutive"):
        camera.copy_frame(batch.receipts[0], np.empty((2, 3), np.uint16))


@pytest.mark.parametrize("limit", [0, -1, True, 2.5])
def test_invalid_batch_limit_is_rejected_before_wait(sdk, limit):
    camera = start(sdk)
    with pytest.raises(ValueError):
        camera.get_frame_receipts(max_frames=limit)
    assert "wait" not in sdk[3]


def test_failed_native_copy_releases_staging_and_cannot_yield_writer_frame(sdk):
    from navigate.model.frame_pipeline import OwnedFramePool
    from test.model.test_frame_pipeline import record

    camera = start(sdk)
    frame = receipt(sdk)
    sdk[2]["after_copy"] = {"total": 4, "newest": 3}
    pool = OwnedFramePool(1, (2, 3), "uint16")
    with pytest.raises(RuntimeError, match="inflight"):
        pool.capture(record(frame), lambda dst: camera.copy_frame(frame, dst))
    assert pool.outstanding == 0
    assert camera.get_frame_receipts().status == "error"


def test_copied_owned_image_survives_later_sdk_ring_changes(sdk):
    from navigate.model.frame_pipeline import OwnedFramePool
    from test.model.test_frame_pipeline import record

    camera = start(sdk)
    frame = receipt(sdk)
    pool = OwnedFramePool(1, (2, 3), "uint16")
    owned = pool.capture(record(frame), lambda dst: camera.copy_frame(frame, dst))
    sdk[2].update(total=50, newest=1, stamp=149)
    assert np.all(owned.pixels == 321)
    assert not owned.pixels.flags.writeable
    owned.release()


def test_stopped_retained_buffers_block_new_acquisition_readiness(sdk):
    camera = start(sdk)
    frame = receipt(sdk)
    camera.stop_acquisition()
    assert any(
        "buffers remain owned" in message
        for message in camera.read_slab_readbacks().errors
    )
    camera.copy_frame(frame, np.empty((2, 3), np.uint16))
    camera.disarm_frame_receipts()
    assert not camera.read_slab_readbacks().errors


def test_multiple_open_cameras_refuse_restart_before_sdk_calls(
    sdk, monkeypatch
) -> None:
    from navigate.model.devices.camera.quest_slab import DCAMRestartRefused

    api, camera, _, calls, *_ = sdk
    monkeypatch.setattr(api.camReg, "numCameras", 2)
    before = list(calls)
    with pytest.raises(DCAMRestartRefused):
        camera.reinitialize()
    assert calls == before
