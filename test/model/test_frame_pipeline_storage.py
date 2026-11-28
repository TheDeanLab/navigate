"""Exercise receipt validation, owned copies, and reopened indexed raw storage."""

import json

import numpy as np
import pytest
import zarr

from navigate.model.devices.camera.synthetic import SyntheticCamera
from navigate.model.features.image_writer import ImageWriter
from navigate.model.frame_pipeline import (
    BufferExhausted,
    FrameDestination,
    FrameIssue,
    FrameLedger,
    FrameStream,
    OwnedFramePool,
)


def camera_and_stream():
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
    stream = FrameStream("brain-slab", "height-2-row-3", 0, "left-camera")
    camera.arm_frame_receipts(stream)
    camera.initialize_image_series([np.zeros((2, 3), np.uint16) for _ in range(2)], 2)
    camera.random_image = False
    camera.tif_images = [[np.full((2, 3), 100 + i, np.uint16) for i in range(8)]]
    return camera, stream


def receive(camera, ledger, pool, *, reverse=False):
    frames = []
    for receipt in ledger.receive(camera.get_frame_receipts()):
        ordinal = receipt.camera_sequence
        record = ledger.record(
            receipt,
            FrameDestination(1, 0, 0, 5 - ordinal if reverse else ordinal),
            height_index=2,
            row_index=3,
            view_id="left-view",
            channel_id="green",
            planned_position_um=(0, float(ordinal), 10),
        )
        frames.append(
            pool.capture(
                record, lambda target, item=receipt: camera.copy_frame(item, target)
            )
        )
    return frames


def test_ring_wrap_and_reverse_writes_preserve_pixels_and_identities(tmp_path):
    camera, stream = camera_and_stream()
    ledger = FrameLedger(stream, 6, expected_position_events=9)
    pool = OwnedFramePool(2, (2, 3), "uint16")
    path = tmp_path / "attempt-0"
    with ImageWriter.create_indexed_writer(
        path, stream, (2, 1, 1, 6), (2, 3), "uint16"
    ) as writer:
        for _ in range(3):
            pending = []
            for _ in range(2):
                camera.generate_new_frame()
                pending.extend(receive(camera, ledger, pool, reverse=True))
            for frame in reversed(pending):
                ledger.mark_written(writer.write_frame(frame))
        camera.close_image_series()
        final_batch = camera.get_frame_receipts()
        assert final_batch.status == "stopped"
        ledger.receive(final_batch)
        report = ledger.reconcile(position_events=9, frame_launches=6, camera_frames=6)
        assert report.ready_for_checkpoint and not report.complete
        token = writer.checkpoint(report, outstanding_leases=pool.outstanding)
        assert ledger.checkpoint(token, outstanding_leases=pool.outstanding).complete

    stored = zarr.open_group(str(path), mode="r")
    for sequence in range(6):
        destination = (1, 0, 0, 5 - sequence)
        assert stored["valid"][destination]
        np.testing.assert_array_equal(stored["pixels"][destination], 100 + sequence)
        record = json.loads(stored["records"][destination])
        assert record["frame_ordinal"] == sequence
        assert record["receipt"]["camera_sequence"] == sequence
        assert record["receipt"]["buffer_generation"] == sequence // 2
        assert record["height_index"] == 2 and record["row_index"] == 3
        assert record["timing_quality"] == "camera_order_unverified"
    checkpoint = json.loads((path / "checkpoint.json").read_text())
    assert checkpoint["complete"]
    assert checkpoint["reconciliation"]["position_events"] == 9


def test_overrun_remains_a_hole_when_hardware_counts_match(tmp_path):
    camera, stream = camera_and_stream()
    ledger = FrameLedger(stream, 3, expected_position_events=3)
    pool = OwnedFramePool(2, (2, 3), "uint16")
    path = tmp_path / "overrun"
    for _ in range(3):
        camera.generate_new_frame()
    with ImageWriter.create_indexed_writer(
        path, stream, (2, 1, 1, 3), (2, 3), "uint16"
    ) as writer:
        for frame in receive(camera, ledger, pool):
            ledger.mark_written(writer.write_frame(frame))
        camera.close_image_series()
        ledger.receive(camera.get_frame_receipts())
        report = ledger.reconcile(position_events=3, frame_launches=3, camera_frames=3)
        token = writer.checkpoint(report, outstanding_leases=pool.outstanding)
        assert not ledger.checkpoint(
            token, outstanding_leases=pool.outstanding
        ).complete
    stored = zarr.open_group(str(path), mode="r")
    assert stored["valid"][1, 0, 0, :].tolist() == [False, True, True]
    assert json.loads(stored["records"][1, 0, 0, 1])["frame_ordinal"] == 1
    checkpoint = json.loads((path / "checkpoint.json").read_text())
    assert not checkpoint["complete"]
    assert "buffer_overrun" in {
        issue["code"] for issue in checkpoint["reconciliation"]["issues"]
    }


def test_writer_backlog_fault_releases_buffers_and_saves_incomplete_attempt(tmp_path):
    camera, stream = camera_and_stream()
    ledger = FrameLedger(stream, 2)
    pool = OwnedFramePool(1, (2, 3), "uint16")
    path = tmp_path / "stalled"
    with ImageWriter.create_indexed_writer(
        path, stream, (2, 1, 1, 2), (2, 3), "uint16"
    ) as writer:
        camera.generate_new_frame()
        pending = receive(camera, ledger, pool)[0]
        camera.generate_new_frame()
        with pytest.raises(BufferExhausted):
            receive(camera, ledger, pool)
        ledger.report_issue(FrameIssue("writer_backlog", "No free owned image slot"))
        camera.close_image_series()
        ledger.mark_written(writer.write_frame(pending))
        assert pool.outstanding == 0
        report = ledger.reconcile(frame_launches=2, camera_frames=2)
        token = writer.checkpoint(report, outstanding_leases=pool.outstanding)
        assert not ledger.checkpoint(token).complete
    assert not json.loads((path / "checkpoint.json").read_text())["complete"]


def test_consecutive_camera_sequences_cannot_hide_a_rejected_trigger(tmp_path):
    camera, stream = camera_and_stream()
    ledger = FrameLedger(stream, 3, expected_position_events=3)
    pool = OwnedFramePool(1, (2, 3), "uint16")
    path = tmp_path / "rejected-trigger"
    with ImageWriter.create_indexed_writer(
        path, stream, (2, 1, 1, 3), (2, 3), "uint16"
    ) as writer:
        for _ in range(2):
            camera.generate_new_frame()
            ledger.mark_written(writer.write_frame(receive(camera, ledger, pool)[0]))
        camera.close_image_series()
        report = ledger.reconcile(position_events=3, frame_launches=3, camera_frames=2)
        token = writer.checkpoint(report, outstanding_leases=pool.outstanding)
        assert not ledger.checkpoint(token).complete
    checkpoint = json.loads((path / "checkpoint.json").read_text())
    assert not checkpoint["complete"]
    assert checkpoint["written_ordinal_ranges"] == [[0, 1]]
