"""Real adapter/transport contracts through owned copies and reopened indexed data."""

import json
from functools import partial
from typing import Any

import numpy as np
import pytest
import zarr

from navigate.model.device_startup_functions import start_device
from navigate.model.devices.APIs.prodrive.gentl import GenTLConnection
from navigate.model.devices.camera.base import CameraBase
from navigate.model.devices.camera.prodrive import ProdriveYooka21FCamera
from navigate.model.devices.camera.shared_connection import (
    SharedCameraConnectionFactory,
)
from navigate.model.features.indexed_frame_writer import IndexedFrameWriter
from navigate.model.frame_pipeline import (
    FrameDestination,
    FrameLedger,
    FrameStream,
    OwnedFramePool,
)
from test.model.devices.APIs.prodrive.test_gentl import Harvester, Node, RawBuffer


def make_camera(monkeypatch, pixel_format):
    """Inject only vendor boundary objects; use the production wrapper and transport."""
    harvester = Harvester()
    acquisition = harvester.acquirer
    values = {
        "Width": 64,
        "Height": 64,
        "WidthMax": 64,
        "HeightMax": 64,
        "BinningHorizontal": 1,
        "BinningVertical": 1,
        "PixelFormat": pixel_format,
        "ptDeviceState": "Idle",
        "ExposureMode": "Timed",
        "ExposureTime": 800.0,
        "TriggerSelector": "FrameStart",
        "TriggerMode": "On",
        "TriggerSource": "Line0",
        "TriggerActivation": "RisingEdge",
        "AcquisitionFrameRate": 100.0,
    }
    for name, value in values.items():
        setattr(acquisition.nodes, name, Node(value))
    for name in ("Width", "Height"):
        getattr(acquisition.nodes, name).min = 32
        getattr(acquisition.nodes, name).inc = 32
    acquisition.nodes.ExposureTime.min = 1.0
    acquisition.nodes.AcquisitionFrameRate.max = 1000.0
    acquisition.stream.payload_size = 4096 * (1 if pixel_format == "Mono8" else 2)
    start, stop = acquisition.start, acquisition.stop

    def begin(**kwargs):
        start(**kwargs)
        acquisition.nodes.ptDeviceState.value = "Active"

    def end():
        stop()
        acquisition.nodes.ptDeviceState.value = "Idle"

    acquisition.start, acquisition.stop = begin, end
    monkeypatch.setattr(
        CameraBase, "get_offset_variance_maps", lambda self: (None, None)
    )
    monkeypatch.setattr(SharedCameraConnectionFactory, "_connections", {})
    monkeypatch.setattr(
        ProdriveYooka21FCamera,
        "connect",
        staticmethod(
            lambda path, serial: GenTLConnection.open(
                path,
                serial,
                harvester_factory=lambda: harvester,
                callback_base=object,
                access_checks=(lambda node: node.readable, lambda node: node.writable),
            )
        ),
    )
    configuration = {
        "configuration": {
            "microscopes": {
                "scope": {
                    "camera": {
                        "hardware": {
                            "type": "ProdriveYooka21F",
                            "serial_number": "S42",
                            "cti_path": "/installed/prodrive.cti",
                            "trigger_source": "Line0",
                        }
                    }
                }
            }
        }
    }
    camera = start_device("scope", configuration, "camera")
    dtype = camera.get_image_format().dtype
    ring = [np.zeros((64, 64), dtype=dtype) for _ in range(3)]
    return camera, harvester, ring


def frame(pixel_format, frame_id, value):
    raw = RawBuffer(frame_id, pixel_format)
    raw.component.width = raw.component.height = (
        raw.component.delivered_image_height
    ) = 64
    raw.component.data = np.full(
        4096, value, dtype="uint8" if pixel_format == "Mono8" else "uint16"
    )
    return raw


@pytest.mark.parametrize(
    "pixel_format,bits", [("Mono8", 8), ("Mono10", 10), ("Mono12", 12)]
)
@pytest.mark.parametrize("direction", [-1, 1])
@pytest.mark.parametrize(
    "fetch_options,batch_sizes",
    [({"max_frames": 1}, (1, 1, 1, 1)), ({"max_frames": 2}, (2, 2)), ({}, (3, 1))],
    ids=["single", "pairs", "default-with-tail"],
)
def test_camera_transport_owned_copy_and_indexed_writer_preserve_pixels_and_identity(
    tmp_path, monkeypatch, pixel_format, bits, direction, fetch_options, batch_sizes
):
    camera, harvester, ring = make_camera(monkeypatch, pixel_format)
    stream = FrameStream(
        "yooka-acquisition", "reverse" if direction == -1 else "forward", 0, "S42"
    )
    camera.arm_frame_receipts(stream)
    camera.initialize_image_series(ring, 4)
    raw = [
        frame(pixel_format, 100 + ordinal, (1 << bits) - ordinal - 1)
        for ordinal in range(4)
    ]
    harvester.acquirer.delivery.extend(raw)
    pool = OwnedFramePool(2, (64, 64), camera.get_image_format().dtype)
    ledger = FrameLedger(stream, 4, expected_position_events=4)
    sink = IndexedFrameWriter(
        tmp_path / "attempt.zarr",
        stream,
        (1, 1, 1, 4),
        (64, 64),
        camera.get_image_format().dtype,
    )
    try:
        received = []
        for size in batch_sizes:
            batch = camera.get_frame_receipts(**fetch_options)
            receipts = ledger.receive(batch)
            assert not batch.issues and len(receipts) == size
            for receipt in receipts:
                ordinal = receipt.camera_sequence
                received.append(ordinal)
                record = ledger.record(
                    receipt,
                    FrameDestination(
                        0, 0, 0, ordinal if direction == 1 else 3 - ordinal
                    ),
                    view_id="left",
                    channel_id="green",
                )
                owned = pool.capture(record, partial(camera.copy_frame, receipt))
                assert raw[ordinal].queues == 1
                assert (raw[ordinal].component.data == 99).all()
                ledger.mark_written(sink.write_frame(owned))
        assert received == [0, 1, 2, 3]
        assert not camera.get_frame_receipts().receipts
        camera.close_image_series()
        summary = ledger.reconcile(position_events=4, frame_launches=4, camera_frames=4)
        token = sink.checkpoint(summary, outstanding_leases=pool.outstanding)
        assert ledger.checkpoint(token, outstanding_leases=pool.outstanding).complete
    finally:
        sink.close()
        camera.close_camera()
    reopened: Any = zarr.open_group(str(sink.path), mode="r")
    assert reopened["pixels"].dtype.name == ("uint8" if bits == 8 else "uint16")
    assert reopened["valid"][:].all()
    for ordinal in range(4):
        destination = ordinal if direction == 1 else 3 - ordinal
        assert (
            reopened["pixels"][0, 0, 0, destination] == (1 << bits) - ordinal - 1
        ).all()
        saved = json.loads(reopened["records"][0, 0, 0, destination])
        assert saved["receipt"]["camera_sequence"] == ordinal
        assert saved["receipt"]["sequence_source"] == "gentl_frame_id_relative_to_first"
        assert saved["timing_quality"] == "camera_order_unverified"
    assert harvester.acquirer.starts == harvester.acquirer.stops == 1
    assert harvester.acquirer.destroys == harvester.resets == 1
    assert not SharedCameraConnectionFactory._connections


def test_missing_producer_frame_cannot_become_a_complete_saved_volume(
    tmp_path, monkeypatch
):
    camera, harvester, ring = make_camera(monkeypatch, "Mono8")
    stream = FrameStream("yooka-loss", "sweep", 0, "S42")
    camera.arm_frame_receipts(stream)
    camera.initialize_image_series(ring, 3)
    harvester.acquirer.delivery.extend([frame("Mono8", 50, 8), frame("Mono8", 52, 9)])
    ledger = FrameLedger(stream, 3, expected_position_events=3)
    pool = OwnedFramePool(1, (64, 64), "uint8")
    sink = IndexedFrameWriter(
        tmp_path / "failed.zarr", stream, (1, 1, 1, 3), (64, 64), "uint8"
    )
    (receipt,) = ledger.receive(camera.get_frame_receipts())
    record = ledger.record(
        receipt, FrameDestination(0, 0, 0, 2), view_id="left", channel_id="green"
    )
    ledger.mark_written(
        sink.write_frame(
            pool.capture(record, lambda target: camera.copy_frame(receipt, target))
        )
    )
    batch = camera.get_frame_receipts()
    assert batch.status == "error"
    for issue in batch.issues:
        ledger.report_issue(issue)
    summary = ledger.reconcile(
        position_events=3, frame_launches=3, camera_frames=batch.camera_count
    )
    assert not summary.ready_for_checkpoint
    token = sink.checkpoint(summary, outstanding_leases=0)
    assert not ledger.checkpoint(token, outstanding_leases=0).complete
    sink.close()
    camera.close_camera()
    reopened: Any = zarr.open_group(str(sink.path), mode="r")
    assert reopened["valid"][0, 0, 0].tolist() == [False, False, True]
    assert not json.loads((sink.path / "checkpoint.json").read_text())["complete"]
