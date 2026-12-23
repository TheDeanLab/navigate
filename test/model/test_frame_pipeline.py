"""Frame identity, attempt completion, and bounded owned-buffer contracts."""

import threading
from dataclasses import FrozenInstanceError, replace

import numpy as np
import pytest

from navigate.model.frame_pipeline import (
    BufferExhausted,
    FrameBatch,
    FrameCheckpoint,
    FrameDestination,
    FrameIntegrityError,
    FrameIssue,
    FrameLedger,
    FrameReceipt,
    FrameRecord,
    FrameStream,
    FrameTimestamp,
    OwnedFramePool,
)


@pytest.fixture
def stream():
    return FrameStream("acquisition-A", "sweep-3", 0, "camera-left")


def receipt(stream, sequence=0, *, slot=None, generation=None):
    """Use a two-slot camera ring; sequence zero is its first captured frame."""
    return FrameReceipt(
        stream,
        sequence,
        sequence % 2 if slot is None else slot,
        sequence // 2 if generation is None else generation,
        FrameTimestamp(sequence * 1000, "camera-clock", "exposure-start"),
    )


def record(item, *, ordinal=None, destination=None):
    """Construct a complete record for owned-buffer tests without a ledger."""
    index = item.camera_sequence if ordinal is None else ordinal
    return FrameRecord(
        item,
        index,
        2,
        3,
        0,
        "view-left",
        "channel-green",
        destination or FrameDestination(7, 0, 0, index),
        (1.0, 2.0, 3.0),
        "camera_order_unverified",
    )


def receive_and_write(ledger, stream, count):
    items = tuple(receipt(stream, index) for index in range(count))
    accepted = ledger.receive(FrameBatch(items, camera_count=count))
    records = []
    for item in accepted:
        value = ledger.record(
            item,
            FrameDestination(7, 0, 0, item.camera_sequence),
            view_id="view-left",
            channel_id="channel-green",
        )
        ledger.mark_written(value)
        records.append(value)
    return records


def test_records_are_immutable_and_retain_identity_and_coordinate_provenance(stream):
    value = record(receipt(stream, 2))
    assert value.receipt.stream == stream
    assert value.frame_ordinal == 2
    assert value.destination.z == 2
    assert value.receipt.buffer_slot == 0
    assert value.receipt.buffer_generation == 1
    assert value.receipt.timestamp.clock == "camera-clock"
    assert value.timing_quality == "camera_order_unverified"
    with pytest.raises(FrozenInstanceError):
        value.frame_ordinal = 0
    with pytest.raises(FrozenInstanceError):
        value.receipt.buffer_slot = 1


def test_success_requires_counts_and_an_attempt_specific_checkpoint(stream):
    ledger = FrameLedger(
        stream, 3, expected_position_events=5, expected_frame_launches=3
    )
    values = receive_and_write(ledger, stream, 3)
    pending = ledger.reconcile(position_events=5, frame_launches=3, camera_frames=3)
    assert pending.ready_for_checkpoint
    assert not pending.complete
    assert pending.written_ordinals == (0, 1, 2)
    ledger.checkpoint(FrameCheckpoint(stream, (0, 1, 2), "attempt-0-storage"))
    finished = ledger.reconcile(position_events=5, frame_launches=3, camera_frames=3)
    assert finished.complete
    assert [value.frame_ordinal for value in values] == [0, 1, 2]


def test_initial_loss_does_not_rebase_the_first_received_frame(stream):
    ledger = FrameLedger(stream, 3, first_camera_sequence=100)
    item = receipt(stream, 102)
    accepted = ledger.receive(FrameBatch((item,)))
    assert accepted == (item,)
    value = ledger.record(
        item, FrameDestination(7, 0, 0, 2), view_id="view-left", channel_id="green"
    )
    assert value.frame_ordinal == 2
    assert not ledger.reconcile(frame_launches=3, camera_frames=3).complete


@pytest.mark.parametrize("missing", [0, 1, 2])
def test_missing_frames_cannot_be_completed_by_matching_hardware_counts(
    stream, missing
):
    ledger = FrameLedger(stream, 3, expected_frame_launches=3)
    items = tuple(receipt(stream, i) for i in range(3) if i != missing)
    for item in ledger.receive(FrameBatch(items, camera_count=3)):
        value = ledger.record(
            item,
            FrameDestination(7, 0, 0, item.camera_sequence),
            view_id="view-left",
            channel_id="green",
        )
        assert value.frame_ordinal == item.camera_sequence
        ledger.mark_written(value)
    result = ledger.reconcile(frame_launches=3, camera_frames=3)
    assert not result.ready_for_checkpoint
    assert not result.complete


def test_duplicate_receipts_fault_without_creating_a_second_ordinal(stream):
    ledger = FrameLedger(stream, 1)
    item = receipt(stream)
    assert ledger.receive(FrameBatch((item,))) == (item,)
    with pytest.raises(FrameIntegrityError, match="received twice"):
        ledger.receive(FrameBatch((item,)))
    value = ledger.record(
        item, FrameDestination(7, 0, 0, 0), view_id="view-left", channel_id="green"
    )
    ledger.mark_written(value)
    result = ledger.reconcile(frame_launches=1, camera_frames=1)
    assert not result.ready_for_checkpoint


def test_cross_attempt_receipt_is_not_accepted(stream):
    ledger = FrameLedger(stream, 1)
    old_attempt = replace(stream, attempt_id=1)
    with pytest.raises(FrameIntegrityError, match="another capture epoch"):
        ledger.receive(FrameBatch((receipt(old_attempt),)))
    assert not ledger.reconcile(frame_launches=1, camera_frames=1).complete


def test_stale_camera_slot_generation_is_rejected(stream):
    ledger = FrameLedger(stream, 3)
    first = receipt(stream, 0)
    assert ledger.receive(FrameBatch((first,))) == (first,)
    stale = receipt(stream, 2, slot=0, generation=0)
    with pytest.raises(FrameIntegrityError, match="generation did not advance"):
        ledger.receive(FrameBatch((stale,)))
    assert not ledger.reconcile(frame_launches=3, camera_frames=3).ready_for_checkpoint


def test_explicit_camera_loss_issue_is_sticky_even_if_all_frames_arrive(stream):
    ledger = FrameLedger(stream, 2)
    ledger.receive(
        FrameBatch(issues=(FrameIssue("overrun", "DMA slot overwritten", 1),))
    )
    receive_and_write(ledger, stream, 2)
    result = ledger.reconcile(frame_launches=2, camera_frames=2)
    assert not result.ready_for_checkpoint


@pytest.mark.parametrize(
    "counts",
    [
        {},
        {"position_events": 2},
        {"frame_launches": 2},
        {"camera_frames": 2},
        {"position_events": 2, "frame_launches": 1, "camera_frames": 2},
        {"position_events": 2, "frame_launches": 2, "camera_frames": 1},
    ],
)
def test_unknown_or_mismatched_required_counts_do_not_complete(stream, counts):
    ledger = FrameLedger(
        stream, 2, expected_position_events=2, expected_frame_launches=2
    )
    receive_and_write(ledger, stream, 2)
    result = ledger.reconcile(**counts)
    assert not result.ready_for_checkpoint
    assert not result.complete


def test_writer_stall_keeps_sweep_incomplete(stream):
    ledger = FrameLedger(stream, 2)
    ledger.receive(FrameBatch((receipt(stream, 0), receipt(stream, 1)), camera_count=2))
    value = ledger.record(
        receipt(stream, 0),
        FrameDestination(7, 0, 0, 0),
        view_id="view-left",
        channel_id="green",
    )
    ledger.mark_written(value)
    assert not ledger.reconcile(frame_launches=2, camera_frames=2).ready_for_checkpoint


def test_owned_copy_survives_camera_array_reuse_and_is_read_only(stream):
    pool = OwnedFramePool(1, (2, 3), np.uint16)
    source = np.arange(6, dtype=np.uint16).reshape((2, 3))
    owned = pool.copy(record(receipt(stream)), source)
    source[:] = 999
    assert owned.active
    assert pool.outstanding == 1
    np.testing.assert_array_equal(owned.pixels, np.arange(6).reshape(2, 3))
    with pytest.raises(ValueError):
        owned.pixels[0, 0] = 5
    owned.validate()
    owned.release()
    assert not owned.active
    assert pool.outstanding == 0


def test_exhausted_pool_fails_without_invoking_copy_callback(stream):
    pool = OwnedFramePool(1, (2, 3), np.uint16)
    held = pool.copy(record(receipt(stream)), np.zeros((2, 3), dtype=np.uint16))
    called = []
    with pytest.raises(RuntimeError):
        pool.capture(
            record(receipt(stream, 1)), lambda destination: called.append(True)
        )
    assert called == []
    assert pool.outstanding == 1
    assert held.active
    held.release()


def test_stale_handle_cannot_read_or_release_reused_owned_slot(stream):
    pool = OwnedFramePool(1, (2, 3), np.uint16)
    first = pool.copy(record(receipt(stream)), np.zeros((2, 3), dtype=np.uint16))
    first.release()
    second = pool.copy(record(receipt(stream, 1)), np.ones((2, 3), dtype=np.uint16))
    for operation in (first.validate, first.release, lambda: first.pixels):
        with pytest.raises(RuntimeError):
            operation()
    assert second.active
    assert pool.outstanding == 1
    np.testing.assert_array_equal(second.pixels, np.ones((2, 3)))
    second.release()


def test_failed_copy_returns_capacity_and_never_publishes_partial_pixels(stream):
    pool = OwnedFramePool(1, (2, 3), np.uint16)

    def fail(destination):
        destination[:] = 999
        raise RuntimeError("Camera generation changed while copying")

    with pytest.raises(RuntimeError, match="generation changed"):
        pool.capture(record(receipt(stream)), fail)
    assert pool.outstanding == 0
    valid = pool.copy(record(receipt(stream, 1)), np.ones((2, 3), dtype=np.uint16))
    np.testing.assert_array_equal(valid.pixels, np.ones((2, 3)))
    valid.release()


def test_owned_pixels_cannot_be_relabelled_with_a_different_record(stream):
    pool = OwnedFramePool(1, (2, 3), np.uint16)
    original = record(receipt(stream))
    owned = pool.copy(original, np.zeros((2, 3), dtype=np.uint16))
    with pytest.raises(AttributeError):
        owned.record = record(receipt(stream, 1))
    assert owned.record == original
    owned.release()


def test_duplicate_destination_is_rejected_before_second_write(stream):
    ledger = FrameLedger(stream, 2)
    first, second = ledger.receive(
        FrameBatch((receipt(stream, 0), receipt(stream, 1)), camera_count=2)
    )
    destination = FrameDestination(7, 0, 0, 0)
    ledger.record(first, destination, view_id="view-left", channel_id="green")
    with pytest.raises(FrameIntegrityError, match="destination already assigned"):
        ledger.record(second, destination, view_id="view-left", channel_id="green")
    assert any(issue.code == "duplicate_destination" for issue in ledger.issues)


def test_copy_callback_never_runs_for_an_invalid_record(stream):
    pool = OwnedFramePool(1, (2, 3), np.uint16)
    called = []
    with pytest.raises(TypeError, match="FrameRecord"):
        pool.capture(receipt(stream), lambda destination: called.append(True))
    assert called == []
    assert pool.outstanding == 0


def test_pool_cannot_be_reused_for_another_capture_epoch(stream):
    pool = OwnedFramePool(1, (2, 3), np.uint16)
    first = pool.copy(record(receipt(stream)), np.zeros((2, 3), dtype=np.uint16))
    first.release()
    next_attempt = replace(stream, attempt_id=1)
    with pytest.raises(FrameIntegrityError, match="another capture stream"):
        pool.copy(record(receipt(next_attempt)), np.zeros((2, 3), dtype=np.uint16))
    assert pool.outstanding == 0


def test_native_row_pool_shares_capacity_without_allowing_another_epoch(stream):
    second = replace(stream, sweep_id="next-row")
    pool = OwnedFramePool(2, (2, 3), np.uint16, streams=(stream, second))
    first = pool.copy(record(receipt(stream)), np.zeros((2, 3), dtype=np.uint16))
    other = pool.copy(record(receipt(second)), np.ones((2, 3), dtype=np.uint16))
    assert pool.outstanding == 2
    np.testing.assert_array_equal(first.pixels, 0)
    np.testing.assert_array_equal(other.pixels, 1)
    first.release()
    with pytest.raises(FrameIntegrityError, match="another capture stream"):
        pool.copy(
            record(receipt(replace(second, attempt_id=1))),
            np.zeros((2, 3), dtype=np.uint16),
        )
    other.release()
    assert pool.outstanding == 0


@pytest.mark.parametrize(
    "changes",
    [{"attempt_id": 1}, {"camera_id": "another"}, {"acquisition_id": "another"}],
)
def test_shared_pool_rejects_mixed_camera_epochs(stream, changes):
    with pytest.raises(ValueError, match="one camera epoch"):
        OwnedFramePool(
            2, (2, 3), np.uint16, streams=(stream, replace(stream, **changes))
        )


def test_camera_counter_reset_invalidates_the_attempt(stream):
    ledger = FrameLedger(stream, 2)
    ledger.receive(FrameBatch((receipt(stream),), camera_count=1))
    with pytest.raises(FrameIntegrityError, match="count regressed"):
        ledger.receive(FrameBatch(camera_count=0))
    assert any(issue.code == "counter_reset" for issue in ledger.issues)


def test_known_absolute_baseline_survives_counter_modulus_boundary(stream):
    # Hardware adapters unwrap their native counter before making receipts.
    # The ledger retains that identity instead of applying ring-slot modulo.
    modulus = 2**32
    ledger = FrameLedger(stream, 2, first_camera_sequence=modulus - 1)
    receipts = (receipt(stream, modulus - 1), receipt(stream, modulus))
    accepted = ledger.receive(FrameBatch(receipts, camera_count=modulus + 1))
    for ordinal, item in enumerate(accepted):
        value = ledger.record(
            item,
            FrameDestination(7, 0, 0, ordinal),
            view_id="view-left",
            channel_id="green",
        )
        assert value.frame_ordinal == ordinal
        ledger.mark_written(value)
    assert ledger.reconcile(frame_launches=2, camera_frames=2).ready_for_checkpoint


@pytest.mark.parametrize("invalid", [-1, 1.5, True])
def test_negative_nonintegral_and_boolean_indexes_are_rejected(stream, invalid):
    with pytest.raises(ValueError):
        FrameDestination(0, 0, 0, invalid)
    with pytest.raises(ValueError):
        FrameReceipt(stream, invalid, 0, 0)
    with pytest.raises(ValueError):
        FrameLedger(stream, invalid)


@pytest.mark.parametrize("shape,dtype", [((2, 2), np.uint16), ((2, 3), np.uint8)])
def test_shape_and_dtype_mismatch_do_not_consume_owned_capacity(stream, shape, dtype):
    pool = OwnedFramePool(1, (2, 3), np.uint16)
    with pytest.raises(ValueError, match="shape or dtype"):
        pool.copy(record(receipt(stream)), np.zeros(shape, dtype=dtype))
    assert pool.outstanding == 0


def test_checkpoint_requires_all_owned_frames_released(stream):
    ledger = FrameLedger(stream, 1)
    receive_and_write(ledger, stream, 1)
    assert ledger.reconcile(frame_launches=1, camera_frames=1).ready_for_checkpoint
    with pytest.raises(FrameIntegrityError, match="ownership disagrees"):
        ledger.checkpoint(
            FrameCheckpoint(stream, (0,), "attempt-0"), outstanding_leases=1
        )
    assert not ledger.reconcile(frame_launches=1, camera_frames=1).complete


@pytest.mark.parametrize("fault", ["other_attempt", "wrong_ordinals", "unsuccessful"])
def test_wrong_writer_checkpoint_cannot_complete_attempt(stream, fault):
    ledger = FrameLedger(stream, 1)
    receive_and_write(ledger, stream, 1)
    ledger.reconcile(frame_launches=1, camera_frames=1)
    checkpoint = FrameCheckpoint(stream, (0,), "attempt-0")
    if fault == "other_attempt":
        checkpoint = replace(checkpoint, stream=replace(stream, attempt_id=1))
    elif fault == "wrong_ordinals":
        checkpoint = replace(checkpoint, written_ordinals=(1,))
    else:
        checkpoint = replace(checkpoint, successful=False)
    with pytest.raises(FrameIntegrityError, match="checkpoint"):
        ledger.checkpoint(checkpoint)
    assert not ledger.reconcile(frame_launches=1, camera_frames=1).complete


def test_receive_after_checkpoint_cannot_keep_completed_status(stream):
    ledger = FrameLedger(stream, 1)
    receive_and_write(ledger, stream, 1)
    ledger.reconcile(frame_launches=1, camera_frames=1)
    assert ledger.checkpoint(FrameCheckpoint(stream, (0,), "attempt-0")).complete
    with pytest.raises(FrameIntegrityError, match="already checkpointed"):
        ledger.receive(FrameBatch())
    assert not ledger.reconcile(frame_launches=1, camera_frames=1).complete


def test_consecutive_camera_counts_do_not_hide_a_rejected_trigger(stream):
    ledger = FrameLedger(stream, 3)
    values = receive_and_write(ledger, stream, 2)
    assert [value.receipt.camera_sequence for value in values] == [0, 1]
    assert all(value.timing_quality == "camera_order_unverified" for value in values)
    result = ledger.reconcile(frame_launches=3, camera_frames=2)
    assert not result.ready_for_checkpoint
    assert any(issue.code == "count_mismatch" for issue in result.issues)


def test_observed_extra_camera_frame_cannot_be_discarded_by_final_counts(stream):
    ledger = FrameLedger(stream, 2)
    with pytest.raises(FrameIntegrityError):
        ledger.receive(
            FrameBatch((receipt(stream, 0), receipt(stream, 1)), camera_count=3)
        )
    assert ledger.issues
    assert not ledger.reconcile(frame_launches=2, camera_frames=2).ready_for_checkpoint


def test_frame_record_requires_a_previously_validated_receipt(stream):
    ledger = FrameLedger(stream, 1)
    with pytest.raises(FrameIntegrityError, match="Validate receipt"):
        ledger.record(
            receipt(stream),
            FrameDestination(7, 0, 0, 0),
            view_id="view-left",
            channel_id="green",
        )


@pytest.mark.parametrize("fault", ["changed_record", "duplicate_ack"])
def test_write_acknowledgements_must_match_exactly_once(stream, fault):
    ledger = FrameLedger(stream, 1)
    item = ledger.receive(FrameBatch((receipt(stream),)))[0]
    value = ledger.record(
        item,
        FrameDestination(7, 0, 0, 0),
        view_id="view-left",
        channel_id="green",
    )
    if fault == "changed_record":
        value = replace(value, destination=FrameDestination(8, 0, 0, 0))
    else:
        ledger.mark_written(value)
    with pytest.raises(FrameIntegrityError, match="write acknowledgement"):
        ledger.mark_written(value)
    assert not ledger.reconcile(frame_launches=1, camera_frames=1).ready_for_checkpoint


def test_nested_frame_metadata_is_copied_before_producer_mutation(stream):
    item = receipt(stream)
    source_receipts = [item]
    source_issues = [FrameIssue("diagnostic", "Preserved observation")]
    batch = FrameBatch(source_receipts, source_issues)
    source_receipts.clear()
    source_issues.clear()
    assert batch.receipts == (item,)
    assert len(batch.issues) == 1
    point = [1, 2, 3]
    value = replace(record(item), planned_position_um=point)
    point[0] = 100
    assert value.planned_position_um == (1, 2, 3)
    ordinals = [0, 1]
    checkpoint = FrameCheckpoint(stream, ordinals, "attempt-0")
    ordinals.clear()
    assert checkpoint.written_ordinals == (0, 1)


def test_out_of_order_delivery_uses_explicit_ordinal_destinations(stream):
    ledger = FrameLedger(stream, 2)
    accepted = ledger.receive(
        FrameBatch((receipt(stream, 1), receipt(stream, 0)), camera_count=2)
    )
    assert tuple(item.camera_sequence for item in accepted) == (1, 0)
    for item in accepted:
        value = ledger.record(
            item,
            FrameDestination(7, 0, 0, item.camera_sequence),
            view_id="view-left",
            channel_id="green",
        )
        assert value.frame_ordinal == item.camera_sequence
        ledger.mark_written(value)
    assert ledger.reconcile(frame_launches=2, camera_frames=2).ready_for_checkpoint


def test_writer_consumption_protects_its_slot_without_blocking_other_slots(stream):
    pool = OwnedFramePool(2, (2, 3), np.uint16)
    first_pixels = np.full((2, 3), 7, dtype=np.uint16)
    held = pool.copy(record(receipt(stream)), first_pixels)
    writer_entered = threading.Event()
    finish_writer = threading.Event()
    producer_finished = threading.Event()
    failures = []

    def writer():
        try:
            with held.consume() as pixels:
                writer_entered.set()
                assert finish_writer.wait(10), "Writer test was not released"
                np.testing.assert_array_equal(pixels, first_pixels)
        except BaseException as error:  # noqa: BLE001 -- propagate worker test failures
            failures.append(error)

    def producer():
        try:
            with pytest.raises(FrameIntegrityError, match="during consumption"):
                held.release()
            second = pool.copy(
                record(receipt(stream, 1)), np.ones((2, 3), dtype=np.uint16)
            )
            with pytest.raises(BufferExhausted):
                pool.copy(record(receipt(stream, 2)), first_pixels)
            second.release()
            # The released second slot can be reused while the writer still
            # owns the first. No timing threshold or polling loop is involved.
            replacement = pool.copy(record(receipt(stream, 2)), first_pixels)
            assert held.active
            assert pool.outstanding == 2
            replacement.release()
        except BaseException as error:  # noqa: BLE001 -- propagate worker test failures
            failures.append(error)
        finally:
            producer_finished.set()

    writer_thread = threading.Thread(target=writer)
    producer_thread = threading.Thread(target=producer)
    writer_thread.start()
    try:
        assert writer_entered.wait(5), "Writer did not enter its lease"
        producer_thread.start()
        assert producer_finished.wait(5), "Producer blocked on the active writer"
    finally:
        finish_writer.set()
        writer_thread.join(5)
        if producer_thread.ident is not None:
            producer_thread.join(5)
    assert not writer_thread.is_alive()
    assert not producer_thread.is_alive()
    assert not failures, failures
    assert not held.active
    assert pool.outstanding == 0


def test_consumption_is_exclusive_and_failure_releases_ownership(stream):
    pool = OwnedFramePool(1, (2, 3), np.uint16)
    owned = pool.copy(record(receipt(stream)), np.ones((2, 3), dtype=np.uint16))
    with pytest.raises(OSError, match="disk write failed"), owned.consume():
        with pytest.raises(FrameIntegrityError, match="consumer"), owned.consume():
            pytest.fail("A second consumer acquired the same frame")
        raise OSError("disk write failed")
    assert not owned.active
    assert pool.outstanding == 0
    replacement = pool.copy(
        record(receipt(stream, 1)), np.zeros((2, 3), dtype=np.uint16)
    )
    replacement.release()


@pytest.mark.parametrize("observed", [None, 0, 1, 3])
def test_required_exposure_feedback_rejects_missing_or_mismatched_count(
    stream, observed
):
    ledger = FrameLedger(
        stream, 2, expected_position_events=2, expected_exposure_events=2
    )
    receive_and_write(ledger, stream, 2)
    report = ledger.reconcile(
        position_events=2, frame_launches=2, camera_frames=2, exposure_events=observed
    )
    assert not report.ready_for_checkpoint
    assert any("exposure_events" in issue.detail for issue in report.issues)


def test_required_exposure_feedback_is_preserved_in_checkpoint(stream):
    ledger = FrameLedger(
        stream, 2, expected_position_events=2, expected_exposure_events=2
    )
    receive_and_write(ledger, stream, 2)
    report = ledger.reconcile(
        position_events=2, frame_launches=2, camera_frames=2, exposure_events=2
    )
    assert report.ready_for_checkpoint
    assert report.exposure_events == report.expected_exposure_events == 2


@pytest.mark.parametrize("fault", ["receipt", "write", "destination", "none"])
def test_indexed_frame_retirement_protects_identity(
    stream: FrameStream, fault: str
) -> None:
    ledger = FrameLedger(stream, 3, indexed_planes=True)
    first = receive_and_write(ledger, stream, 2)
    assert not ledger._received and not ledger._records and not ledger._destinations
    if fault == "receipt":
        with pytest.raises(FrameIntegrityError, match="received twice"):
            ledger.receive(FrameBatch((first[0].receipt,), camera_count=2))
    elif fault == "write":
        with pytest.raises(FrameIntegrityError, match="acknowledgement"):
            ledger.mark_written(first[0])
    else:
        item = receipt(stream, 2)
        ledger.receive(FrameBatch((item,), camera_count=3))
        if fault == "destination":
            with pytest.raises(FrameIntegrityError, match="ordinal"):
                ledger.record(item, first[0].destination, view_id="v", channel_id="c")
        else:
            ledger.mark_written(
                ledger.record(
                    item, FrameDestination(7, 0, 0, 2), view_id="v", channel_id="c"
                )
            )
            result = ledger.reconcile(
                position_events=3, frame_launches=3, camera_frames=3
            )
            assert result.ready_for_checkpoint and result.written_ordinals == (0, 1, 2)
            assert result.received_frames == result.written_frames == 3
