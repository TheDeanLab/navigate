"""Independent line capture, late-camera draining and exact buffer ownership."""

from dataclasses import replace

import pytest

from navigate.model.raster_monitor import NativeRasterLineLedger, RasterIntegrityError
from test.model.test_synthetic_raster import program


def ledger(**kwargs):
    return NativeRasterLineLedger(
        program(cameras=1), ("camera",), buffer_capacity=8, **kwargs
    )


def emit_line(monitor, line=0, stamp=0):
    monitor.begin_line(line, stamp)
    for ordinal in range(4):
        monitor.position_event(line, ordinal, stamp + ordinal)
        monitor.launch(line, ordinal, stamp + ordinal)
    monitor.end_line(line, stamp + 4)


def test_camera_readout_can_drain_after_gate_closes_without_becoming_next_line():
    monitor = ledger()
    for line in range(3):
        emit_line(monitor, line, line * 10)
        addresses = [
            monitor.receive(line, "camera", ordinal, line * 10 + 5)
            for ordinal in range(4)
        ]
        for ordinal, address in enumerate(addresses):
            assert address.line_index == line and address.frame_ordinal == ordinal
            monitor.acknowledge(address, line * 10 + 6)
    result = monitor.finish(observed_line_edges=3, motion_done=True, drained=True)
    assert result.complete and result.pending_frames == 0


@pytest.mark.parametrize(
    "change",
    [
        {"sweep_id": "wrong"},
        {"fast_mm": 99},
        {"slow_mm": 99},
        {"line_index": 999},
        {"frame_ordinal": 99},
        {"camera_id": "other"},
    ],
)
def test_forged_ack_cannot_release_another_owned_frame(change):
    monitor = ledger()
    emit_line(monitor)
    address = monitor.receive(0, "camera", 0, 5)
    with pytest.raises(RasterIntegrityError, match="acknowledgement"):
        monitor.acknowledge(replace(address, **change), 6)
    # Already owned writes can still drain after launches were inhibited.
    monitor.acknowledge(address, 7)
    result = monitor.finish(observed_line_edges=1, motion_done=False, drained=True)
    assert not result.complete and result.pending_frames == 0


def test_duplicate_ack_and_camera_gap_are_sticky():
    monitor = ledger()
    emit_line(monitor)
    address = monitor.receive(0, "camera", 0, 5)
    monitor.acknowledge(address, 6)
    with pytest.raises(RasterIntegrityError, match="acknowledgement"):
        monitor.acknowledge(address, 6)
    with pytest.raises(RasterIntegrityError):
        monitor.begin_line(1, 10)
    assert not monitor.finish(
        observed_line_edges=1, motion_done=True, drained=True
    ).complete


@pytest.mark.parametrize("kind", ["position", "launch"])
def test_no_event_can_enter_a_closed_line_gate(kind):
    monitor = ledger()
    emit_line(monitor)
    method = monitor.position_event if kind == "position" else monitor.launch
    with pytest.raises(RasterIntegrityError, match="outside"):
        method(0, 4, 5)


def test_line_boundary_requires_both_independent_encoder_and_launch_counts():
    monitor = ledger()
    monitor.begin_line(0, 0)
    for ordinal in range(4):
        monitor.launch(0, ordinal, ordinal)
    with pytest.raises(RasterIntegrityError, match="counts disagree"):
        monitor.end_line(0, 4)


@pytest.mark.parametrize(
    "kwargs",
    [
        {"max_line_camera_entries": 2},
        {"minimum_turnaround_ns": -1},
        {"max_line_camera_entries": True},
    ],
)
def test_monitor_validates_storage_and_turnaround_bounds(kwargs):
    with pytest.raises(ValueError):
        ledger(**kwargs)


@pytest.mark.parametrize(
    "motion,drain,edges",
    [(False, True, 3), (True, False, 3), (True, True, 2), (True, True, 4)],
)
def test_final_independent_observations_are_required_even_when_all_pixels_arrived(
    motion, drain, edges
):
    monitor = ledger()
    for line in range(3):
        emit_line(monitor, line, line * 10)
        for ordinal in range(4):
            address = monitor.receive(line, "camera", ordinal, line * 10 + 5)
            monitor.acknowledge(address, line * 10 + 5)
    result = monitor.finish(
        observed_line_edges=edges, motion_done=motion, drained=drain
    )
    assert not result.complete
