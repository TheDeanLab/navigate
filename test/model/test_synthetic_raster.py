"""One virtual native motion sequence, independent line IDs and camera timing."""

from dataclasses import replace

import pytest

from navigate.model.devices.APIs.asi.native_raster import NativeRasterProgram
from navigate.model.devices.APIs.asi.scan_protocol import ScanProgram
from navigate.model.synthetic_raster import SyntheticRasterFault, simulate_native_raster


def program(*, pattern="serpentine", cameras=2):
    return NativeRasterProgram(
        # Accelerated virtual timing is internally consistent, not a stage profile.
        ScanProgram(0.01, 0.013, 10_000, (0, 1), encoder_divider=100),
        (0.01, 0.02, 0.03),
        (0, 1),
        tuple(
            tuple(f"line-{line}-camera-{camera}" for camera in range(cameras))
            for line in range(3)
        ),
        4,
        100,
        pattern,
    )


@pytest.mark.parametrize("pattern", ["raster", "serpentine"])
def test_native_emulator_runs_one_motion_and_preserves_multicamera_line_coordinates(
    pattern,
):
    requested = program(pattern=pattern)
    result = simulate_native_raster(
        requested,
        ("left", "right"),
        camera_busy_ns=100,
        readout_ns=150,
        writer_latency_ns=50,
        turnaround_ns=20,
    )
    assert result.motion_starts == 1 and result.reconciliation.complete
    assert (
        result.reconciliation.received_frames
        == result.reconciliation.written_frames
        == 24
    )
    assert result.reconciliation.pending_frames == 0
    for address in result.addresses:
        expected = 0.01 + address.frame_ordinal * 0.001
        if pattern == "serpentine" and address.line_index % 2:
            expected = 0.013 - address.frame_ordinal * 0.001
        assert address.fast_mm == pytest.approx(expected)
        assert address.slow_mm == pytest.approx(0.01 + 0.01 * address.line_index)
        camera = 0 if address.camera_id == "left" else 1
        assert address.sweep_id == f"line-{address.line_index}-camera-{camera}"
    assert result.to_dict()["simulation"]


@pytest.mark.parametrize(
    "kind",
    [
        "missing_line",
        "duplicate_line",
        "wrong_line",
        "missing_end",
        "drop_frame",
        "duplicate_frame",
        "wrong_camera_line",
        "cross_line_launch",
    ],
)
def test_line_and_camera_faults_cannot_complete_or_renumber_later_data(kind):
    camera = (
        "left"
        if kind in ("drop_frame", "duplicate_frame", "wrong_camera_line")
        else None
    )
    result = simulate_native_raster(
        program(),
        ("left", "right"),
        faults=(SyntheticRasterFault(kind, 1, camera_id=camera),),
    )
    assert not result.reconciliation.complete
    assert result.reconciliation.errors
    assert result.reconciliation.pending_frames == 0
    assert all(
        address.sweep_id.startswith(f"line-{address.line_index}-")
        for address in result.addresses
    )


@pytest.mark.parametrize(
    "kwargs,detail",
    [
        ({"camera_busy_ns": 101}, "busy"),
        ({"buffer_capacity": 1, "writer_latency_ns": 500}, "backlog"),
        ({"camera_ring_capacity": 1, "readout_ns": 250}, "camera ring"),
        ({"turnaround_ns": 10, "minimum_turnaround_ns": 11}, "turnaround"),
    ],
)
def test_native_continuous_producer_faults_instead_of_waiting_for_camera_or_writer(
    kwargs, detail
):
    result = simulate_native_raster(program(), ("left", "right"), **kwargs)
    assert not result.reconciliation.complete
    assert detail in " ".join(result.reconciliation.errors)
    assert result.reconciliation.max_pending_frames <= kwargs.get("buffer_capacity", 8)


def test_native_simulation_has_explicit_work_and_diagnostic_storage_bounds():
    with pytest.raises(ValueError, match="frame budget"):
        simulate_native_raster(program(), ("left", "right"), max_frames=23)
    result = simulate_native_raster(
        program(), ("left", "right"), max_recorded_addresses=2
    )
    assert result.reconciliation.complete and len(result.addresses) == 2
    assert result.addresses_truncated


def test_last_camera_drop_is_detected_even_when_no_later_receipt_reveals_a_gap():
    result = simulate_native_raster(
        program(),
        ("left", "right"),
        faults=(SyntheticRasterFault("drop_frame", 2, 3, "right"),),
    )
    assert not result.reconciliation.complete
    assert result.reconciliation.received_frames == 23
    assert result.reconciliation.written_frames == 23


def test_native_fault_addresses_are_checked_before_simulation():
    with pytest.raises(ValueError, match="outside"):
        simulate_native_raster(
            program(),
            ("left", "right"),
            faults=(SyntheticRasterFault("drop_frame", 3),),
        )
    with pytest.raises(ValueError, match="Unknown"):
        replace(SyntheticRasterFault("drop_frame", 0), kind="hidden")
