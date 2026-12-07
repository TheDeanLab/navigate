"""Reopen explicit raw destinations without compacting gaps or reusing attempts."""

import json
from dataclasses import replace

import numpy as np
import pytest
import zarr

from navigate.model.features.image_writer import ImageWriter
from navigate.model.features.indexed_frame_writer import IndexedFrameWriter
from navigate.model.frame_pipeline import (
    FrameBatch,
    FrameDestination,
    FrameIntegrityError,
    FrameLedger,
    FrameReceipt,
    FrameReconciliation,
    FrameRecord,
    FrameStream,
    FrameTimestamp,
    OwnedFramePool,
)


@pytest.fixture
def stream():
    return FrameStream("acquisition", "sweep", 0, "camera")


@pytest.fixture
def pool():
    return OwnedFramePool(2, (2, 3), "uint16")


def record(stream, ordinal, *, destination=None, sequence=None):
    return FrameRecord(
        receipt=FrameReceipt(
            stream,
            100 + ordinal if sequence is None else sequence,
            ordinal % 2,
            ordinal // 2,
            FrameTimestamp(1000 + ordinal, "camera", "hardware"),
        ),
        frame_ordinal=ordinal,
        height_index=2,
        row_index=3,
        segment_index=4,
        view_id="left",
        channel_id="green",
        destination=destination or FrameDestination(0, 0, 0, ordinal),
        planned_position_um=(10.0, 20.0, 30.0 + ordinal),
        timing_quality="camera_timestamp",
    )


def owned(pool, frame_record, value=1):
    return pool.copy(frame_record, np.full((2, 3), value, dtype="uint16"))


def report(stream, ordinals, expected=4):
    return FrameReconciliation(
        stream=stream,
        expected_frames=expected,
        received_frames=len(ordinals),
        written_frames=len(ordinals),
        position_events=len(ordinals),
        frame_launches=len(ordinals),
        camera_frames=len(ordinals),
        checkpointed=False,
        issues=(),
        expected_frame_launches=expected,
        written_ordinals=tuple(sorted(ordinals)),
    )


def writer(tmp_path, stream, **changes):
    values = {
        "path": tmp_path / "attempt.zarr",
        "stream": stream,
        "bounds": (1, 1, 1, 4),
        "image_shape": (2, 3),
        "dtype": "uint16",
    }
    values.update(changes)
    return IndexedFrameWriter(**values)


def test_explicit_reverse_destinations_and_identity_survive_reopen(
    tmp_path, stream, pool
):
    sink = writer(tmp_path, stream)
    for ordinal in (2, 0, 3, 1):
        frame_record = record(
            stream, ordinal, destination=FrameDestination(0, 0, 0, 3 - ordinal)
        )
        assert sink.write_frame(owned(pool, frame_record, ordinal + 10)) == frame_record
        assert pool.outstanding == 0
    token = sink.checkpoint(
        report(stream, range(4)), outstanding_leases=pool.outstanding
    )
    assert token.stream == stream and token.written_ordinals == (0, 1, 2, 3)
    assert token.successful
    sink.close()

    reopened = zarr.open_group(str(sink.path), mode="r")
    assert reopened.attrs["schema"] == "navigate.raw-indexed-frames"
    assert reopened["pixels"].shape == (1, 1, 1, 4, 2, 3)
    assert reopened["valid"][:].all()
    for z in range(4):
        ordinal = 3 - z
        np.testing.assert_array_equal(reopened["pixels"][0, 0, 0, z], ordinal + 10)
        saved = json.loads(reopened["records"][0, 0, 0, z])
        assert saved["frame_ordinal"] == ordinal
        assert saved["height_index"] == 2
        assert saved["destination"]["z"] == z
        assert saved["receipt"]["camera_sequence"] == 100 + ordinal
        assert saved["receipt"]["timestamp"]["clock"] == "camera"
    manifest = json.loads((sink.path / "checkpoint.json").read_text())
    assert manifest["complete"]
    assert manifest["written_ordinal_ranges"] == [[0, 3]]


def test_complete_ledger_requires_the_real_writer_checkpoint(tmp_path, stream, pool):
    sink = writer(tmp_path, stream)
    ledger = FrameLedger(
        stream, 4, first_camera_sequence=100, expected_position_events=4
    )
    receipts = tuple(record(stream, ordinal).receipt for ordinal in range(4))
    records = [
        ledger.record(
            receipt,
            FrameDestination(0, 0, 0, 3 - ordinal),
            view_id="left",
            channel_id="green",
        )
        for ordinal, receipt in enumerate(
            ledger.receive(FrameBatch(receipts, camera_count=104))
        )
    ]
    for frame_record in reversed(records):
        acknowledged = sink.write_frame(owned(pool, frame_record))
        ledger.mark_written(acknowledged)
    reconciled = ledger.reconcile(position_events=4, frame_launches=4, camera_frames=4)
    assert reconciled.ready_for_checkpoint and not reconciled.complete
    token = sink.checkpoint(reconciled, outstanding_leases=pool.outstanding)
    assert ledger.checkpoint(token, outstanding_leases=pool.outstanding).complete
    sink.close()


def test_numpy_integer_identities_are_json_serializable(tmp_path, stream, pool):
    stream = replace(stream, attempt_id=np.int64(0))
    frame_record = record(
        stream,
        np.int64(0),
        destination=FrameDestination(np.int64(0), 0, 0, np.int64(0)),
        sequence=np.int64(100),
    )
    sink = writer(tmp_path, stream)
    sink.write_frame(owned(pool, frame_record))
    sink.checkpoint(report(stream, (np.int64(0),)), outstanding_leases=pool.outstanding)
    sink.close()
    reopened = zarr.open_group(str(sink.path), mode="r")
    saved = json.loads(reopened["records"][0, 0, 0, 0])
    assert saved["receipt"]["camera_sequence"] == 100


def test_missing_frames_preserve_holes_and_declared_shapes(tmp_path, stream, pool):
    sink = writer(tmp_path, stream)
    for ordinal in (0, 2):
        sink.write_frame(owned(pool, record(stream, ordinal), ordinal + 1))
    token = sink.checkpoint(report(stream, (0, 2)), outstanding_leases=pool.outstanding)
    assert token.written_ordinals == (0, 2)
    sink.close()
    reopened = zarr.open_group(str(sink.path), mode="r")
    assert reopened["pixels"].shape == (1, 1, 1, 4, 2, 3)
    assert reopened["valid"][0, 0, 0, :].tolist() == [True, False, True, False]
    assert reopened["records"][0, 0, 0, 1] == ""
    np.testing.assert_array_equal(reopened["pixels"][0, 0, 0, 2], 3)
    manifest = json.loads((sink.path / "checkpoint.json").read_text())
    assert not manifest["complete"]
    assert manifest["written_ordinal_ranges"] == [[0, 0], [2, 2]]


def test_positions_channels_and_timepoints_are_explicit(tmp_path, stream, pool):
    sink = writer(tmp_path, stream, bounds=(2, 3, 4, 5))
    destination = FrameDestination(1, 2, 3, 4)
    sink.write_frame(owned(pool, record(stream, 0, destination=destination), 9))
    sink.close()
    reopened = zarr.open_group(str(sink.path), mode="r")
    assert reopened["pixels"].shape == (2, 4, 3, 5, 2, 3)
    assert np.count_nonzero(reopened["valid"][:]) == 1
    np.testing.assert_array_equal(reopened["pixels"][1, 3, 2, 4], 9)


@pytest.mark.parametrize("collision", ["destination", "ordinal", "sequence"])
def test_duplicates_cannot_overwrite_an_acknowledged_frame(
    tmp_path, stream, pool, collision
):
    sink = writer(tmp_path, stream)
    sink.write_frame(owned(pool, record(stream, 0), 7))
    candidate = record(stream, 1)
    if collision == "destination":
        candidate = replace(candidate, destination=FrameDestination(0, 0, 0, 0))
    elif collision == "ordinal":
        candidate = replace(candidate, frame_ordinal=0)
    else:
        candidate = replace(
            candidate, receipt=replace(candidate.receipt, camera_sequence=100)
        )
    with pytest.raises(ValueError, match="already been written"):
        sink.write_frame(owned(pool, candidate, 99))
    assert pool.outstanding == 0
    assert sink.written_frames == 1
    np.testing.assert_array_equal(sink.pixels[0, 0, 0, 0], 7)
    assert not sink.valid[0, 0, 0, 1]
    sink.close()


def test_attempts_are_isolated_and_existing_directories_are_rejected(
    tmp_path, stream, pool
):
    first = writer(tmp_path, stream)
    first.write_frame(owned(pool, record(stream, 0), 5))
    first.close()
    retry_stream = replace(stream, attempt_id=1)
    with pytest.raises(FileExistsError):
        writer(tmp_path, retry_stream)
    retry = writer(tmp_path, retry_stream, path=tmp_path / "retry.zarr")
    retry_pool = OwnedFramePool(2, (2, 3), "uint16")
    retry.write_frame(owned(retry_pool, record(retry_stream, 0), 8))
    retry.close()
    assert zarr.open_group(str(first.path), mode="r")["pixels"][0, 0, 0, 0, 0, 0] == 5
    assert zarr.open_group(str(retry.path), mode="r")["pixels"][0, 0, 0, 0, 0, 0] == 8


@pytest.mark.parametrize(
    "field", ["acquisition_id", "sweep_id", "attempt_id", "camera_id"]
)
def test_other_streams_fail_before_writes_and_release_leases(
    tmp_path, stream, pool, field
):
    sink = writer(tmp_path, stream)
    value = 1 if field == "attempt_id" else "another"
    foreign = replace(stream, **{field: value})
    with pytest.raises(ValueError, match="different acquisition stream"):
        sink.write_frame(owned(pool, record(foreign, 0)))
    assert not sink.valid[:].any()
    assert pool.outstanding == 0
    sink.close()


@pytest.mark.parametrize(
    "destination",
    [
        FrameDestination(1, 0, 0, 0),
        FrameDestination(0, 1, 0, 0),
        FrameDestination(0, 0, 1, 0),
        FrameDestination(0, 0, 0, 4),
    ],
)
def test_out_of_bounds_destinations_do_not_write(tmp_path, stream, pool, destination):
    sink = writer(tmp_path, stream)
    with pytest.raises(ValueError, match="bounds"):
        sink.write_frame(owned(pool, record(stream, 0, destination=destination)))
    assert pool.outstanding == 0
    assert not sink.valid[:].any()
    sink.close()


def test_confirmed_pixel_format_is_checked_without_casting(tmp_path, stream, pool):
    sink = writer(tmp_path, stream, dtype="uint8")
    with pytest.raises(ValueError, match="image format"):
        sink.write_frame(owned(pool, record(stream, 0)))
    assert pool.outstanding == 0
    assert not sink.valid[:].any()
    sink.close()


def test_released_or_reused_lease_never_dereferences_new_pixels(tmp_path, stream, pool):
    sink = writer(tmp_path, stream)
    stale = owned(pool, record(stream, 0), 7)
    stale.release()
    current = owned(pool, record(stream, 1), 11)
    with pytest.raises(FrameIntegrityError):
        sink.write_frame(stale)
    assert current.active
    assert pool.outstanding == 1
    assert not sink.valid[:].any()
    sink.write_frame(current)
    np.testing.assert_array_equal(sink.pixels[0, 0, 0, 1], 11)
    sink.close()


def test_pixels_remain_owned_during_storage_io(tmp_path, stream, pool, monkeypatch):
    sink = writer(tmp_path, stream)
    frame = owned(pool, record(stream, 0), 7)
    original = sink._write_record

    def during_write(frame_record, pixels):
        with pytest.raises(FrameIntegrityError):
            frame.release()
        assert frame.active
        assert pool.outstanding == 1
        assert not pixels.flags.writeable
        original(frame_record, pixels)

    monkeypatch.setattr(sink, "_write_record", during_write)
    sink.write_frame(frame)
    assert not frame.active and pool.outstanding == 0
    sink.close()


@pytest.mark.parametrize(
    "failure", ["duplicate", "foreign", "bounds", "dtype", "stale"]
)
def test_integrity_failure_is_sticky_even_if_all_expected_frames_are_written(
    tmp_path, stream, pool, failure
):
    sink = writer(tmp_path, stream, bounds=(1, 1, 1, 5 if failure == "dtype" else 4))
    for ordinal in range(4):
        sink.write_frame(owned(pool, record(stream, ordinal)))
    candidate = record(stream, 4)
    other_pool = OwnedFramePool(1, (2, 3), "uint16")
    if failure == "duplicate":
        candidate = record(stream, 0)
    elif failure == "foreign":
        candidate = record(replace(stream, camera_id="other-camera"), 0)
    elif failure == "dtype":
        other_pool = OwnedFramePool(1, (2, 3), "uint8")
    pixels = np.ones((2, 3), dtype=other_pool.dtype)
    invalid = other_pool.copy(candidate, pixels)
    if failure == "stale":
        invalid.release()
    with pytest.raises((ValueError, FrameIntegrityError)):
        sink.write_frame(invalid)
    token = sink.checkpoint(
        report(stream, range(4)), outstanding_leases=pool.outstanding
    )
    assert not token.successful
    manifest = json.loads((sink.path / "checkpoint.json").read_text())
    assert not manifest["complete"]
    assert manifest["writer_integrity_errors"]
    sink.close()


@pytest.mark.parametrize("array_name", ["pixels", "records", "valid"])
def test_storage_failure_seals_attempt_and_never_acknowledges_frame(
    tmp_path, stream, pool, monkeypatch, array_name
):
    sink = writer(tmp_path, stream)
    original = zarr.Array.__setitem__

    def failed_write(array, selection, value):
        if array.path == array_name:
            raise OSError("injected storage failure")
        return original(array, selection, value)

    monkeypatch.setattr(zarr.Array, "__setitem__", failed_write)
    with pytest.raises(OSError, match="injected"):
        sink.write_frame(owned(pool, record(stream, 0)))
    assert pool.outstanding == 0
    assert sink.written_frames == 0
    assert not sink.valid[:].any()
    monkeypatch.setattr(zarr.Array, "__setitem__", original)
    with pytest.raises(RuntimeError, match="sealed"):
        sink.write_frame(owned(pool, record(stream, 1)))
    assert pool.outstanding == 0
    token = sink.checkpoint(report(stream, ()), outstanding_leases=pool.outstanding)
    assert not token.successful
    manifest = json.loads((sink.path / "checkpoint.json").read_text())
    assert not manifest["complete"]
    assert "injected storage failure" in manifest["writer_error"]
    sink.close()


def test_checkpoint_rejects_foreign_counts_and_ordinals(tmp_path, stream, pool):
    sink = writer(tmp_path, stream)
    sink.write_frame(owned(pool, record(stream, 2)))
    invalid = (
        report(replace(stream, attempt_id=1), (2,)),
        report(stream, (0, 2)),
        report(stream, (0,)),
        report(stream, (2,), expected=2),
    )
    for reconciliation in invalid:
        with pytest.raises(ValueError):
            sink.checkpoint(reconciliation, outstanding_leases=pool.outstanding)
    assert not (sink.path / "checkpoint.json").exists()
    sink.checkpoint(report(stream, (2,)), outstanding_leases=pool.outstanding)
    sink.close()


@pytest.mark.parametrize("count", [1, -1, True, 0.0])
def test_checkpoint_requires_explicit_zero_outstanding_leases(tmp_path, stream, count):
    sink = writer(tmp_path, stream)
    with pytest.raises(ValueError, match="zero outstanding"):
        sink.checkpoint(report(stream, ()), outstanding_leases=count)
    assert not (sink.path / "checkpoint.json").exists()
    sink.close()


def test_checkpoint_is_terminal_and_releases_rejected_frame(tmp_path, stream, pool):
    sink = writer(tmp_path, stream)
    sink.checkpoint(report(stream, ()), outstanding_leases=pool.outstanding)
    with pytest.raises(RuntimeError, match="sealed"):
        sink.write_frame(owned(pool, record(stream, 0)))
    assert pool.outstanding == 0
    with pytest.raises(RuntimeError, match="checkpointed"):
        sink.checkpoint(report(stream, ()), outstanding_leases=pool.outstanding)
    sink.close()


def test_checkpoint_failure_cannot_later_certify_completion(
    tmp_path, stream, pool, monkeypatch
):
    sink = writer(tmp_path, stream)
    for ordinal in range(4):
        sink.write_frame(owned(pool, record(stream, ordinal)))
    original = sink._sync_store
    monkeypatch.setattr(
        sink, "_sync_store", lambda: (_ for _ in ()).throw(OSError("flush failed"))
    )
    with pytest.raises(OSError, match="flush failed"):
        sink.checkpoint(report(stream, range(4)), outstanding_leases=pool.outstanding)
    assert not (sink.path / "checkpoint.json").exists()
    monkeypatch.setattr(sink, "_sync_store", original)
    token = sink.checkpoint(
        report(stream, range(4)), outstanding_leases=pool.outstanding
    )
    assert not token.successful
    assert not json.loads((sink.path / "checkpoint.json").read_text())["complete"]
    sink.close()


def test_close_without_checkpoint_cannot_claim_completion(tmp_path, stream, pool):
    sink = writer(tmp_path, stream)
    sink.write_frame(owned(pool, record(stream, 0)))
    sink.close()
    sink.close()
    assert not (sink.path / "checkpoint.json").exists()
    with pytest.raises(RuntimeError, match="closed"):
        sink.write_frame(owned(pool, record(stream, 1)))
    assert pool.outstanding == 0


def test_image_writer_factory_is_opt_in_and_does_not_require_legacy_model(
    tmp_path, stream
):
    sink = ImageWriter.create_indexed_writer(
        str(tmp_path / "new.zarr"), stream, (1, 1, 1, 4), (2, 3), "uint16"
    )
    assert isinstance(sink, IndexedFrameWriter)
    sink.close()


@pytest.mark.parametrize(
    "changes",
    [
        {"bounds": (1, 1, 1, 0)},
        {"bounds": (1, 1, 1, True)},
        {"bounds": (1, 1, 1)},
        {"image_shape": (2, 0)},
        {"image_shape": (2, 3.0)},
        {"dtype": "object"},
        {"dtype": "complex64"},
        {"path": "s3://bucket/attempt.zarr"},
    ],
)
def test_invalid_layout_fails_before_creating_output(tmp_path, stream, changes):
    with pytest.raises((ValueError, TypeError)):
        writer(tmp_path, stream, **changes)
    assert list(tmp_path.iterdir()) == []
