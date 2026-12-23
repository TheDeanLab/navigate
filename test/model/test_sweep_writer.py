"""Bounded storage ports retain ownership across delays, faults, and shutdown."""

import json
import threading
import time
from dataclasses import dataclass

import numpy as np
import pytest
import zarr

from navigate.model.features.indexed_frame_writer import IndexedFrameWriter
from navigate.model.frame_pipeline import (
    BufferExhausted,
    FrameDestination,
    FrameIntegrityError,
    FrameReceipt,
    FrameReconciliation,
    FrameRecord,
    FrameStream,
    OwnedFramePool,
)
from navigate.model.sweep_writer import ScheduledSweepWriter, ThreadedSweepWriter


@dataclass
class Clock:
    now_ns: int = 0


@pytest.fixture
def stream():
    return FrameStream("acquisition", "sweep", 0, "camera")


@pytest.fixture
def pool():
    return OwnedFramePool(4, (2, 3), "uint16")


@pytest.fixture
def sink(tmp_path, stream):
    value = IndexedFrameWriter(
        tmp_path / "attempt.zarr", stream, (1, 1, 1, 4), (2, 3), "uint16"
    )
    yield value
    value.close()


def frame(pool, stream, ordinal):
    record = FrameRecord(
        FrameReceipt(stream, ordinal, ordinal % 2, ordinal // 2),
        ordinal,
        0,
        0,
        0,
        "left",
        "green",
        FrameDestination(0, 0, 0, ordinal),
    )
    return pool.copy(record, np.full((2, 3), ordinal + 1, dtype="uint16"))


def report(stream, ordinals, expected=4):
    return FrameReconciliation(
        stream,
        expected,
        len(ordinals),
        len(ordinals),
        len(ordinals),
        len(ordinals),
        len(ordinals),
        False,
        (),
        expected_frame_launches=expected,
        written_ordinals=tuple(ordinals),
    )


def wait_until(predicate):
    deadline = time.monotonic() + 3
    while not predicate():
        assert time.monotonic() < deadline, "writer did not reach the expected state"
        threading.Event().wait(0.001)


def test_scheduled_serial_latency_keeps_leases_until_each_write(sink, stream, pool):
    clock = Clock()
    port = ScheduledSweepWriter(sink, 3, clock, latency_ns=10)
    for ordinal in range(3):
        port.submit(frame(pool, stream, ordinal))
    assert port.pending == pool.outstanding == 3
    assert not port.poll().records
    clock.now_ns = 9
    assert not port.poll().records
    assert pool.outstanding == 3
    clock.now_ns = 10
    assert [record.frame_ordinal for record in port.poll().records] == [0]
    assert port.pending == pool.outstanding == 2
    clock.now_ns = 30
    assert [record.frame_ordinal for record in port.poll().records] == [1, 2]
    assert port.pending == pool.outstanding == 0
    assert not port.poll().records
    assert port.close(0)


@pytest.mark.parametrize("latency", [0, 10])
def test_scheduled_queue_rejects_promptly_without_stealing_rejected_lease(
    sink, stream, pool, latency
):
    port = ScheduledSweepWriter(sink, 1, Clock(), latency_ns=latency)
    accepted = frame(pool, stream, 0)
    rejected = frame(pool, stream, 1)
    port.submit(accepted)
    with pytest.raises(BufferExhausted):
        port.submit(rejected)
    assert rejected.active and accepted.active
    rejected.release()
    assert port.close(0)
    assert pool.outstanding == 0
    assert port.pending == 1
    assert not port.poll().records and port.pending == 0


def test_threaded_acknowledgments_are_bounded_even_after_write_finishes(
    sink, stream, pool
):
    port = ThreadedSweepWriter(sink, 1)
    try:
        accepted = frame(pool, stream, 0)
        port.submit(accepted)
        wait_until(lambda: not accepted.active and port._active is None)
        assert port.pending == 1
        rejected = frame(pool, stream, 1)
        with pytest.raises(BufferExhausted):
            port.submit(rejected)
        assert rejected.active
        rejected.release()
        progress = port.poll()
        assert [record.frame_ordinal for record in progress.records] == [0]
        assert not progress.issues and port.pending == 0
        port.submit(frame(pool, stream, 1))
        wait_until(lambda: pool.outstanding == 0 and port._active is None)
        assert [record.frame_ordinal for record in port.poll().records] == [1]
    finally:
        assert port.close(3)


def test_threaded_bounded_close_retains_active_write_and_cancels_waiting_frames(
    sink, stream, pool, monkeypatch
):
    entered, release_write = threading.Event(), threading.Event()
    original = sink._write_record

    def blocked(record, pixels):
        entered.set()
        assert release_write.wait(3), "test failed to release active storage operation"
        original(record, pixels)

    monkeypatch.setattr(sink, "_write_record", blocked)
    port = ThreadedSweepWriter(sink, 3)
    active = frame(pool, stream, 0)
    waiting = frame(pool, stream, 1)
    try:
        port.submit(active)
        assert entered.wait(3)
        port.submit(waiting)
        assert not port.close(0)
        assert active.active and not waiting.active
        assert pool.outstanding == 1
        assert not sink._closed
        with pytest.raises(FrameIntegrityError):
            active.release()
        progress = port.poll()
        assert not progress.records and port.pending == 1
    finally:
        release_write.set()
        assert port.close(3)
    assert sink._closed and pool.outstanding == 0
    assert [record.frame_ordinal for record in port.poll().records] == [0]
    reopened = zarr.open_group(str(sink.path), mode="r")
    assert reopened["valid"][0, 0, 0, :].tolist() == [True, False, False, False]


@pytest.mark.parametrize("kind", ["scheduled", "threaded"])
def test_writer_failure_releases_waiting_frames_and_reports_sticky_fault(
    sink, stream, pool, monkeypatch, kind
):
    entered, release_write = threading.Event(), threading.Event()

    def failed(record, pixels):
        entered.set()
        if kind == "threaded":
            assert release_write.wait(3)
        raise OSError("injected disk failure")

    monkeypatch.setattr(sink, "_write_record", failed)
    port = (
        ScheduledSweepWriter(sink, 3, Clock())
        if kind == "scheduled"
        else ThreadedSweepWriter(sink, 3)
    )
    try:
        port.submit(frame(pool, stream, 0))
        if kind == "threaded":
            assert entered.wait(3)
        port.submit(frame(pool, stream, 1))
        release_write.set()
        if kind == "threaded":
            wait_until(lambda: pool.outstanding == 0 and port._active is None)
        progress = port.poll()
        assert not progress.records
        assert progress.issues[0].code == "writer_failure"
        assert "injected disk failure" in progress.issues[0].detail
        assert port.pending == pool.outstanding == 0
        assert port.poll().issues == progress.issues
        rejected = frame(pool, stream, 2)
        with pytest.raises(FrameIntegrityError):
            port.submit(rejected)
        assert rejected.active
        rejected.release()
        token = port.checkpoint(report(stream, ()), outstanding_leases=0)
        assert not token.successful
        manifest = json.loads((sink.path / "checkpoint.json").read_text())
        assert not manifest["complete"]
        assert manifest["reconciliation"]["issues"][0]["code"] == "writer_failure"
    finally:
        release_write.set()
        assert port.close(3)


def test_scheduled_close_cancels_future_writes_without_advancing_time(
    sink, stream, pool
):
    clock = Clock()
    port = ScheduledSweepWriter(sink, 3, clock, latency_ns=100)
    for ordinal in range(3):
        port.submit(frame(pool, stream, ordinal))
    assert port.close(0)
    assert clock.now_ns == 0
    assert pool.outstanding == 0
    assert not port.poll().records and port.pending == 0
    assert not zarr.open_group(str(sink.path), mode="r")["valid"][:].any()


def test_threaded_close_failure_retry_stays_off_the_coordinator_thread(
    sink, monkeypatch
):
    entered, allow_close = threading.Event(), threading.Event()
    original = sink.close
    calls = []

    def closing():
        calls.append(threading.get_ident())
        if len(calls) == 1:
            raise OSError("close failed once")
        entered.set()
        assert allow_close.wait(3)
        original()

    monkeypatch.setattr(sink, "close", closing)
    port = ThreadedSweepWriter(sink, 1)
    try:
        assert not port.close(3)
        assert not port.close(0)
        assert entered.wait(3)
        assert not sink._closed
        assert all(worker != threading.get_ident() for worker in calls)
    finally:
        allow_close.set()
        assert port.close(3)
        monkeypatch.setattr(sink, "close", original)


@pytest.mark.parametrize("kind", ["scheduled", "threaded"])
def test_checkpoint_waits_for_drained_acknowledgments_and_returns_exact_token(
    sink, stream, pool, kind
):
    port = (
        ScheduledSweepWriter(sink, 2, Clock())
        if kind == "scheduled"
        else ThreadedSweepWriter(sink, 2)
    )
    try:
        port.submit(frame(pool, stream, 0))
        with pytest.raises(FrameIntegrityError, match="Drain"):
            port.checkpoint(report(stream, ()), outstanding_leases=pool.outstanding)
        if kind == "threaded":
            wait_until(lambda: pool.outstanding == 0 and port._active is None)
        progress = port.poll()
        assert [record.frame_ordinal for record in progress.records] == [0]
        token = port.checkpoint(
            report(stream, (0,)), outstanding_leases=pool.outstanding
        )
        assert token.successful and token.written_ordinals == (0,)
        rejected = frame(pool, stream, 1)
        with pytest.raises(FrameIntegrityError, match="sealed"):
            port.submit(rejected)
        rejected.release()
    finally:
        assert port.close(3)


@pytest.mark.parametrize("kind", ["scheduled", "threaded"])
def test_same_lease_cannot_be_submitted_twice(sink, stream, pool, kind):
    port = (
        ScheduledSweepWriter(sink, 2, Clock(), latency_ns=100)
        if kind == "scheduled"
        else ThreadedSweepWriter(sink, 2)
    )
    try:
        owned = frame(pool, stream, 0)
        port.submit(owned)
        with pytest.raises(FrameIntegrityError):
            port.submit(owned)
        assert port.pending == 1
    finally:
        assert port.close(3)


@pytest.mark.parametrize("capacity", [0, -1, True, 1.5])
@pytest.mark.parametrize("kind", ["scheduled", "threaded"])
def test_invalid_capacity_rejected_before_worker_start(sink, capacity, kind):
    with pytest.raises(ValueError, match="capacity"):
        if kind == "scheduled":
            ScheduledSweepWriter(sink, capacity, Clock())
        else:
            ThreadedSweepWriter(sink, capacity)


@pytest.mark.parametrize("latency", [-1, True, 0.5])
def test_invalid_virtual_latency_rejected(sink, latency):
    with pytest.raises(ValueError, match="latency"):
        ScheduledSweepWriter(sink, 1, Clock(), latency_ns=latency)


@pytest.mark.parametrize("timeout", [-1, float("inf"), float("nan"), True])
@pytest.mark.parametrize("kind", ["scheduled", "threaded"])
def test_invalid_close_timeout_does_not_mutate_port(sink, stream, pool, timeout, kind):
    port = (
        ScheduledSweepWriter(sink, 1, Clock())
        if kind == "scheduled"
        else ThreadedSweepWriter(sink, 1)
    )
    try:
        with pytest.raises(ValueError, match="timeout"):
            port.close(timeout)
        port.submit(frame(pool, stream, 0))
    finally:
        assert port.close(3)


@pytest.mark.parametrize("threaded", [False, True])
def test_compressed_byte_totals_follow_acks(
    tmp_path, stream, pool, threaded: bool
) -> None:
    """Account for compressed bytes only after a successful storage write."""
    writer = IndexedFrameWriter(
        tmp_path / "compressed",
        stream,
        (1, 1, 1, 4),
        (2, 3),
        "uint16",
        compress_pixels=True,
    )
    port = (
        ThreadedSweepWriter(writer, 2)
        if threaded
        else ScheduledSweepWriter(writer, 2, Clock(), latency_ns=0)
    )
    try:
        assert port.poll().encoded_bytes == 0
        for i in range(4):
            image = frame(pool, stream, i)
            port.submit(image)
            if threaded:
                wait_until(lambda: not image.active and port._active is None)
            progress = port.poll()
            assert len(progress.records) == 1
            actual = sum(
                chunk.stat().st_size for chunk in (writer.path / "pixels").glob("0.*")
            )
            assert progress.encoded_bytes == actual == port.poll().encoded_bytes
        port.checkpoint(report(stream, range(4)), outstanding_leases=0)
        assert (
            json.loads((writer.path / "checkpoint.json").read_bytes())[
                "encoded_pixel_bytes"
            ]
            == actual
        )
    finally:
        assert port.close(2)
