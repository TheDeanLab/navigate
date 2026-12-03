"""Producer contract tests; no SDK, physical device or camera I/O is required."""

from types import SimpleNamespace
from typing import Any

import numpy as np
import pytest

from navigate.model.devices.APIs.prodrive import gentl
from navigate.model.devices.APIs.prodrive.gentl import (
    GenTLConnection,
    GenTLError,
    GenTLIntegrityError,
    GenTLNodeError,
    GenTLOpenError,
)


class Node:
    def __init__(self, value: Any):
        self._value = value
        self.min, self.max, self.inc = 0, 10000, 1
        self.symbolics = ("Mono8", "Mono10", "Mono12")
        self.readable = self.writable = True
        self.reject = None
        self.after_write = None
        self.commands = 0

    @property
    def value(self):
        if not self.readable:
            raise RuntimeError("not readable")
        return self._value

    @value.setter
    def value(self, value):
        if not self.writable or value == self.reject:
            raise RuntimeError("not writable")
        self._value = value
        if self.after_write:
            self.after_write(value)

    def execute(self):
        self.commands += 1


class RawBuffer:
    def __init__(self, frame_id=4, pixel_format="Mono8"):
        self.module = SimpleNamespace(
            is_complete=lambda: True, frame_id=frame_id, timestamp_ns=100
        )
        data = np.arange(12, dtype="uint8" if pixel_format == "Mono8" else "uint16")
        self.component = SimpleNamespace(
            height=3,
            width=4,
            delivered_image_height=3,
            x_padding=0,
            y_padding=0,
            x_offset=0,
            y_offset=0,
            data_format=pixel_format,
            data=data,
        )
        self.payload = SimpleNamespace(components=[self.component])
        self.queues, self.fail_queue = 0, False

    def queue(self):
        if self.fail_queue:
            raise RuntimeError("queue failed")
        self.queues += 1
        self.component.data[:] = 99  # Producer can overwrite immediately.


class Acquirer:
    Events = SimpleNamespace(INCOMPLETE_BUFFER=4)

    def __init__(self):
        self.nodes = SimpleNamespace(
            **{
                key: Node(value)
                for key, value in {
                    "DeviceVendorName": "Prodrive Technologies",
                    "DeviceModelName": "Yooka-21F",
                    "DeviceSerialNumber": "S42",
                    "Width": 4,
                    "Height": 3,
                    "OffsetX": 0,
                    "OffsetY": 0,
                    "PixelFormat": "Mono8",
                    "AcquisitionMode": "Continuous",
                    "ExposureTime": 5.0,
                    "AcquisitionArm": None,
                    "PayloadSize": 12,
                }.items()
            }
        )
        self.remote_device = SimpleNamespace(node_map=self.nodes)
        self.system = SimpleNamespace(node_map=SimpleNamespace(TLVersion=Node("5.0.0")))
        self.stream = SimpleNamespace(
            defines_payload_size=lambda: True,
            payload_size=12,
            is_grabbing=lambda: self.grabbing,
            stop_acquisition=self.stop_stream,
            num_underrun=0,
            num_delivered=0,
            num_awaiting_delivery=0,
        )
        self.grabbing = self.fail_stream_stop = False
        self.data_streams = [SimpleNamespace(module=self.stream)]
        self.num_buffers, self.min_num_buffers = 3, 2
        self.starts = self.stops = self.destroys = 0
        self.fail_start = self.fail_stop = self.fail_destroy = False
        self.delivery = []
        self.callback: Any = None
        self.incomplete = False

    def add_callback(self, event, callback):
        assert event == 4
        self.callback = callback

    def start(self, *, run_as_thread):
        assert run_as_thread is False
        self.starts += 1
        if self.fail_start:
            raise RuntimeError("start failed")
        self.grabbing = True

    def stop_stream(self, flag):
        assert flag == 1
        if self.fail_stream_stop:
            raise RuntimeError("stream stop failed")
        self.grabbing = False

    def try_fetch(self, *, timeout):
        assert timeout > 0
        if self.incomplete:
            self.callback.emit()
            return None
        return self.delivery.pop(0) if self.delivery else None

    def stop(self):
        self.stops += 1
        if self.fail_stop:
            raise RuntimeError("stop failed")

    def destroy(self):
        self.destroys += 1
        if self.fail_destroy:
            raise RuntimeError("destroy failed")


class Harvester:
    def __init__(self):
        self.acquirer = Acquirer()
        self.device_info_list = [SimpleNamespace(serial_number="S42")]
        self.paths = []
        self.updates = self.resets = 0
        self.fail_reset = False

    def add_file(self, path):
        self.paths.append(path)

    def update(self):
        self.updates += 1

    def create(self, selector):
        assert selector == {"serial_number": "S42"}
        return self.acquirer

    def reset(self):
        self.resets += 1
        if self.fail_reset:
            raise RuntimeError("reset failed")


def connect(harvester=None):
    harvester = harvester or Harvester()
    return (
        GenTLConnection.open(
            "/vendor/original/prodrive.cti",
            "S42",
            harvester_factory=lambda: harvester,
            callback_base=object,
            access_checks=(lambda node: node.readable, lambda node: node.writable),
        ),
        harvester,
    )


def started():
    connection, harvester = connect()
    owner = object()
    connection.claim(owner)
    connection.start(owner, 2)
    return connection, harvester.acquirer, owner


def test_explicit_identity_and_transport_readbacks_close_idempotently():
    connection, harvester = connect()
    assert connection.identity == {
        "vendor": "Prodrive Technologies",
        "model": "Yooka-21F",
        "serial_number": "S42",
    }
    assert connection.transport_info["producer_version"] == "5.0.0"
    assert connection.transport_info["stream_count"] == 1
    assert connection.transport_info["minimum_buffers"] == 2
    assert connection.stable_copy and not connection.running
    assert harvester.paths == ["/vendor/original/prodrive.cti"]
    connection.close()
    connection.close()
    assert (harvester.acquirer.destroys, harvester.resets) == (1, 1)


@pytest.mark.parametrize(
    "fault", ["missing", "duplicate", "serial", "model", "vendor", "streams"]
)
def test_open_rejects_ambiguous_identity_or_stream_layout_and_cleans_up(fault):
    harvester = Harvester()
    if fault == "missing":
        harvester.device_info_list = []
    elif fault == "duplicate":
        harvester.device_info_list *= 2
    elif fault == "streams":
        harvester.acquirer.data_streams *= 2
    else:
        key = {
            "serial": "DeviceSerialNumber",
            "model": "DeviceModelName",
            "vendor": "DeviceVendorName",
        }[fault]
        getattr(harvester.acquirer.nodes, key)._value = (
            "wrong" if fault == "serial" else ""
        )
    with pytest.raises(GenTLError):
        connect(harvester)
    assert harvester.resets == 1
    assert harvester.acquirer.destroys == (
        0 if fault in ("missing", "duplicate") else 1
    )


def test_node_inspection_retains_unavailable_values_and_exact_metadata():
    connection, _ = connect()
    values, errors = connection.read_nodes(("ExposureTime", "ReadoutTime"))
    assert values == {"ExposureTime": 5.0} and "ReadoutTime" in errors
    metadata = connection.describe_node("PixelFormat")
    assert metadata["choices"] == metadata["symbols"] == ("Mono8", "Mono10", "Mono12")
    assert metadata["maximum"] == 10000 and metadata["writable"] is True


@pytest.mark.parametrize("failure", ["destroy", "reset"])
def test_failed_open_cleanup_retains_recoverable_sdk_owner(failure):
    harvester = Harvester()
    harvester.acquirer.nodes.DeviceModelName.value = ""
    if failure == "destroy":
        harvester.acquirer.fail_destroy = True
    else:
        harvester.fail_reset = True
    with pytest.raises(GenTLOpenError) as raised:
        connect(harvester)
    assert harvester.resets == (0 if failure == "destroy" else 1)
    harvester.acquirer.fail_destroy = harvester.fail_reset = False
    raised.value.cleanup_handle.close()
    raised.value.cleanup_handle.close()
    assert harvester.acquirer.destroys == (2 if failure == "destroy" else 1)
    assert harvester.resets == (1 if failure == "destroy" else 2)


def test_optional_runtime_is_loaded_only_when_a_physical_open_is_requested(monkeypatch):
    imports = []

    def absent(name):
        imports.append(name)
        raise ImportError("optional runtime absent")

    monkeypatch.setattr(gentl, "import_module", absent)
    connection, _ = connect()
    assert imports == []
    connection.close()
    with pytest.raises(GenTLError, match="optional"):
        GenTLConnection.open("/sdk/producer.cti", "S42")
    assert imports == ["genicam.genapi"]


def test_transport_records_installed_runtime_versions_without_assumed_defaults(
    monkeypatch,
):
    versions = {"harvesters": "1.4.3", "genicam": "1.4.0"}
    monkeypatch.setattr(gentl, "version", versions.__getitem__)
    connection, _ = connect()
    assert connection.transport_info["api_version"] == "harvesters 1.4.3"
    assert connection.transport_info["genicam_version"] == "1.4.0"


def test_wrapper_cleanup_failure_blocks_every_alias():
    connection, _ = connect()
    owner = object()
    connection.claim(owner)
    connection.mark_cleanup_failed(owner, "Trigger selector restoration failed")
    assert connection.cleanup_failed
    with pytest.raises(GenTLError):
        connection.release(owner)
    with pytest.raises(GenTLError):
        connection.claim(object())
    assert connection.errors == ("Trigger selector restoration failed",)


def test_owner_token_is_exact_and_all_mutation_is_reserved():
    connection, _ = connect()
    first, second = object(), object()
    connection.claim(first)
    with pytest.raises(GenTLError):
        connection.claim(second)
    with pytest.raises(GenTLError):
        connection.write_nodes(second, {"Width": 2})
    with pytest.raises(GenTLError):
        connection.close()
    connection.release(first)
    connection.claim(second)
    connection.execute_node(second, "AcquisitionArm")


def test_configuration_failure_restores_values_in_reverse_order():
    connection, harvester = connect()
    owner = object()
    connection.claim(owner)
    harvester.acquirer.nodes.Height.reject = 7
    with pytest.raises(GenTLNodeError, match="was restored"):
        connection.write_nodes(owner, {"Width": 6, "Height": 7})
    assert connection.read_node("Width") == 4
    assert connection.read_node("Height") == 3
    connection.release(owner)


def test_dependency_side_effect_is_detected_at_final_readback():
    connection, harvester = connect()
    owner = object()
    connection.claim(owner)
    harvester.acquirer.nodes.Height.after_write = lambda value: setattr(
        harvester.acquirer.nodes.Width, "_value", 4
    )
    with pytest.raises(GenTLNodeError, match="dependent configuration"):
        connection.write_nodes(owner, {"Width": 6, "Height": 7})


def test_failed_rollback_retains_connection_owner():
    connection, harvester = connect()
    owner = object()
    connection.claim(owner)
    harvester.acquirer.nodes.Width.reject = 4
    harvester.acquirer.nodes.Height.reject = 7
    with pytest.raises(GenTLNodeError, match="rollback failed"):
        connection.write_nodes(owner, {"Width": 6, "Height": 7})
    assert connection.cleanup_failed and connection.claimed
    with pytest.raises(GenTLError):
        connection.release(owner)


@pytest.mark.parametrize("fault", ["finite", "packed", "buffers", "payload", "streams"])
def test_start_rejects_unbounded_or_partial_configuration_before_allocation(fault):
    connection, harvester = connect()
    acquirer = harvester.acquirer
    owner = object()
    connection.claim(owner)
    if fault == "finite":
        acquirer.nodes.AcquisitionMode.value = "MultiFrame"
    elif fault == "packed":
        acquirer.nodes.PixelFormat.value = "Mono10p"
    elif fault == "payload":
        acquirer.stream.payload_size = 6
    elif fault == "streams":
        acquirer.data_streams *= 2
    with pytest.raises(GenTLError):
        connection.start(owner, 1 if fault == "buffers" else 2)
    assert acquirer.starts == 0 and not connection.active


@pytest.mark.parametrize("pixel_format", ["Mono8", "Mono10", "Mono12"])
def test_full_image_copy_survives_returning_producer_lease(pixel_format):
    connection, harvester = connect()
    acquirer = harvester.acquirer
    acquirer.nodes.PixelFormat.value = pixel_format
    acquirer.stream.payload_size = 12 if pixel_format == "Mono8" else 24
    owner = object()
    connection.claim(owner)
    connection.start(owner, 2)
    raw = RawBuffer(pixel_format=pixel_format)
    acquirer.delivery.append(raw)
    frame = connection.fetch(owner, 0.01)
    assert frame is not None and frame.frame_id == 4 and frame.timestamp_ns == 100
    target = np.empty(frame.shape, dtype=frame.dtype)
    frame.copy(target)
    with pytest.raises(GenTLError, match="Return all"):
        connection.stop(owner)
    frame.release()
    frame.release()
    np.testing.assert_array_equal(target.ravel(), np.arange(12))
    assert raw.queues == 1 and connection.held_frames == 0
    with pytest.raises(GenTLError):
        frame.copy(target)
    connection.stop(owner)
    connection.release(owner)


@pytest.mark.parametrize(
    "fault",
    [
        "partial",
        "padded",
        "offset",
        "components",
        "dtype",
        "size",
        "format",
        "id",
        "incomplete",
    ],
)
def test_bad_frame_is_reported_sticky_and_buffer_is_returned(fault):
    connection, acquirer, owner = started()
    raw = RawBuffer()
    if fault == "partial":
        raw.component.delivered_image_height = 2
    elif fault == "padded":
        raw.component.x_padding = 1
    elif fault == "offset":
        raw.component.x_offset = 1
    elif fault == "components":
        raw.payload.components *= 2
    elif fault == "dtype":
        raw.component.data = np.arange(12, dtype=np.uint16)
    elif fault == "size":
        raw.component.data = np.arange(11, dtype=np.uint8)
    elif fault == "format":
        raw.component.data_format = "Mono10p"
    elif fault == "id":
        raw.module.frame_id = None
    else:
        raw.module.is_complete = lambda: False
    acquirer.delivery.append(raw)
    with pytest.raises(GenTLIntegrityError):
        connection.fetch(owner, 0.01)
    assert raw.queues == 1 and connection.errors
    with pytest.raises(GenTLIntegrityError):
        connection.fetch(owner, 0.01)


def test_missing_timestamp_stays_unknown_instead_of_fabricated_zero():
    connection, acquirer, owner = started()
    raw = RawBuffer()
    del raw.module.timestamp_ns
    acquirer.delivery.append(raw)
    frame = connection.fetch(owner, 0.01)
    assert frame is not None and frame.timestamp_ns is None
    frame.release()


def test_payload_metadata_is_refreshed_from_actual_stream_or_remote_fallback():
    connection, harvester = connect()
    assert connection.transport_info["payload_size"] == 12
    assert connection.transport_info["payload_source"] == "GenTL stream payload_size"
    harvester.acquirer.stream.payload_size = 24
    assert connection.transport_info["payload_size"] == 24
    harvester.acquirer.stream.defines_payload_size = lambda: False
    assert connection.transport_info["payload_size"] == 12
    assert connection.transport_info["payload_source"] == "remote PayloadSize"
    del harvester.acquirer.nodes.PayloadSize
    assert connection.transport_info["payload_size"] is None
    assert "payload_error" in connection.transport_info


def test_centered_roi_offsets_must_match_actual_configuration():
    connection, harvester = connect()
    acquirer = harvester.acquirer
    acquirer.nodes.OffsetX.value, acquirer.nodes.OffsetY.value = 16, 128
    owner = object()
    connection.claim(owner)
    connection.start(owner, 2)
    raw = RawBuffer()
    raw.component.x_offset, raw.component.y_offset = 16, 128
    acquirer.delivery.append(raw)
    frame = connection.fetch(owner, 0.01)
    assert frame is not None
    frame.release()


@pytest.mark.parametrize("counter", [1, None])
def test_underrun_loss_or_unreadable_counter_is_not_hidden_as_timeout(counter):
    connection, acquirer, owner = started()
    acquirer.stream.num_underrun = counter
    with pytest.raises(GenTLIntegrityError, match="underrun"):
        connection.fetch(owner, 0.01)


def test_missing_optional_counters_are_unknown_and_never_fabricated():
    connection, harvester = connect()
    del harvester.acquirer.stream.num_underrun
    values, errors = connection.stream_statistics()
    assert "num_underrun" not in values and "num_underrun" in errors
    owner = object()
    connection.claim(owner)
    connection.start(owner, 2)
    assert connection.fetch(owner, 0.01) is None


def test_stream_stop_error_prevents_consumer_revoke_and_retains_owner():
    connection, acquirer, owner = started()
    acquirer.fail_stream_stop = True
    with pytest.raises(GenTLError, match="stop failed"):
        connection.stop(owner)
    assert acquirer.stops == 0 and connection.running and connection.cleanup_failed
    acquirer.fail_stream_stop = False
    connection.stop(owner)
    assert acquirer.stops == 1 and not connection.running


def test_silent_stream_stop_failure_is_detected_before_consumer_revoke():
    connection, acquirer, owner = started()
    acquirer.stream.stop_acquisition = lambda _flag: None
    with pytest.raises(GenTLError, match="stop failed"):
        connection.stop(owner)
    assert acquirer.stops == 0 and connection.running


def test_incomplete_callback_is_not_hidden_as_timeout():
    connection, acquirer, owner = started()
    assert connection.fetch(owner, 0.01) is None
    acquirer.incomplete = True
    with pytest.raises(GenTLIntegrityError, match="incomplete"):
        connection.fetch(owner, 0.01)


def test_failed_queue_retains_lease_until_retry_succeeds():
    connection, acquirer, owner = started()
    raw = RawBuffer()
    acquirer.delivery.append(raw)
    frame = connection.fetch(owner, 0.01)
    assert frame is not None
    raw.fail_queue = True
    with pytest.raises(GenTLError):
        frame.release()
    assert connection.cleanup_failed and connection.held_frames == 1
    with pytest.raises(GenTLError):
        connection.release(owner)
    raw.fail_queue = False
    frame.release()
    connection.stop(owner)
    connection.release(owner)


def test_rejected_multistream_buffer_failures_keep_every_lease_for_cleanup():
    connection, acquirer, owner = started()
    first, second = RawBuffer(), RawBuffer()
    first.fail_queue = True
    acquirer.delivery.append([first, second])
    with pytest.raises(GenTLError):
        connection.fetch(owner, 0.01)
    assert second.queues == 1 and connection.held_frames == 1
    first.fail_queue = False
    connection.stop(owner)
    assert first.queues == 1 and connection.held_frames == 0


@pytest.mark.parametrize("operation", ["start", "stop"])
def test_uncertain_lifecycle_retains_owner_and_requires_stop_retry(operation):
    connection, harvester = connect()
    acquirer = harvester.acquirer
    owner = object()
    connection.claim(owner)
    setattr(acquirer, f"fail_{operation}", True)
    with pytest.raises(GenTLError):
        if operation == "start":
            connection.start(owner, 2)
        else:
            connection.start(owner, 2)
            connection.stop(owner)
    assert connection.running and connection.claimed
    with pytest.raises(GenTLError):
        connection.release(owner)
    setattr(acquirer, f"fail_{operation}", False)
    connection.stop(owner)
    connection.release(owner)


def test_failed_close_prevents_reuse_and_retry_skips_destroyed_acquirer():
    connection, harvester = connect()
    harvester.fail_reset = True
    with pytest.raises(RuntimeError):
        connection.close()
    with pytest.raises(GenTLError):
        connection.claim(object())
    harvester.fail_reset = False
    connection.close()
    assert harvester.acquirer.destroys == 1 and harvester.resets == 2


@pytest.mark.parametrize("timeout", [0, -1, float("inf"), float("nan"), True])
def test_fetch_timeout_is_always_explicit_and_bounded(timeout):
    connection, _, owner = started()
    with pytest.raises(ValueError):
        connection.fetch(owner, timeout)


def test_failed_settings_recovery_requires_retained_owner_and_readback():
    connection, harvester = connect()
    owner = object()
    connection.claim(owner)
    node = harvester.acquirer.nodes.ExposureTime
    connection.mark_cleanup_failed(owner, "readiness restoration")
    node.writable = False
    with pytest.raises(RuntimeError):
        connection.restore_failed_settings(owner, {"ExposureTime": 5.0})
    assert connection.cleanup_failed
    node.writable = True
    connection.restore_failed_settings(owner, {"ExposureTime": 5.0})
    assert not connection.cleanup_failed
    connection.release(owner)
    connection.close()
