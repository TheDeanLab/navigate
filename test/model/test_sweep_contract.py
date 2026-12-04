"""Reject malformed lifecycle observations before they can end an acquisition."""

from dataclasses import FrozenInstanceError, replace

import pytest

from navigate.model.frame_pipeline import (
    FrameBatch,
    FrameReconciliation,
    FrameStream,
)
from navigate.model.sweep_contract import (
    CoordinatorOptions,
    SlabRunResult,
    SweepAttemptResult,
    SweepCapabilities,
    SweepObservation,
    SweepSpec,
    WriterProgress,
)
from navigate.tools.slab_calibration import (
    AxisCalibration,
    AxisRoles,
    SlabCalibration,
    ViewCalibration,
)
from navigate.tools.slab_geometry import Bounds3D, SlabRequest, plan_slab


@pytest.fixture
def stream():
    return FrameStream("acquisition", "sweep", 0, "camera")


@pytest.fixture
def spec(stream):
    calibration = SlabCalibration(
        "contract-calibration",
        (
            AxisCalibration("fast", (1, 0, 0), (-100, 100)),
            AxisCalibration("slow", (0, 1, 0), (-100, 100)),
            AxisCalibration("height", (0, 0, 1), (-100, 100)),
        ),
        AxisRoles("fast", "slow", "height"),
        (ViewCalibration("view", (0, 1, 0), (0, 0, 1), (2, 3)),),
        encoder_step_um=0.1,
    )
    plan = plan_slab(
        calibration,
        SlabRequest(Bounds3D((0, 0, 0), (2, 1, 1)), spacing_um=1, frame_rate_hz=100),
    )
    sweep = plan.sweeps[0]
    return SweepSpec(
        sweep, stream, "encoder", 10_000_000, 0, 0, (1, 1, 1, sweep.frame_count)
    )


@pytest.mark.parametrize("flag", ["motion_done", "daq_done", "camera_done"])
@pytest.mark.parametrize("value", [0, 1, "done", None, []])
def test_nonboolean_completion_flags_cannot_control_draining(flag, value):
    values = {
        "batch": FrameBatch(),
        "position_events": 0,
        "frame_launches": 0,
        "camera_frames": 0,
        "motion_done": False,
        "daq_done": False,
        "camera_done": False,
    }
    values[flag] = value
    with pytest.raises((ValueError, TypeError)):
        SweepObservation(**values)


@pytest.mark.parametrize(
    "counter", ["position_events", "frame_launches", "camera_frames"]
)
@pytest.mark.parametrize("value", [-1, True, 1.5, "1"])
def test_invalid_observed_counters_fail_before_ledger_use(counter, value):
    observation = SweepObservation(FrameBatch(), 0, 0, 0, False, False, False)
    with pytest.raises((ValueError, TypeError)):
        replace(observation, **{counter: value})


def test_unknown_counts_remain_unknown_and_batch_type_is_checked():
    observation = SweepObservation(FrameBatch(), None, None, None, True, True, False)
    assert observation.camera_frames is None
    assert observation.position_events is None
    with pytest.raises((ValueError, TypeError)):
        replace(observation, batch=[])
    with pytest.raises(FrozenInstanceError):
        observation.camera_done = True


@pytest.mark.parametrize(
    "changes",
    [
        {"sweep": None},
        {"stream": None},
        {"timing_mode": "unknown"},
        {"period_ns": 0},
        {"period_ns": True},
        {"period_ns": 1.5},
        {"position_index": -1},
        {"channel_index": True},
        {"position_index": 1},
        {"channel_index": 1},
        {"destination_bounds": (1, 1, 1, 0)},
        {"destination_bounds": (1, 1, 1, True)},
        {"destination_bounds": (1, 1, 1)},
        {"destination_bounds": (1, 1, 1, 1)},
    ],
)
def test_invalid_attempt_specs_fail_before_backend_allocation(spec, changes):
    with pytest.raises((ValueError, TypeError)):
        replace(spec, **changes)


def test_spec_detaches_mutable_destination_shape(spec):
    bounds = list(spec.destination_bounds)
    detached = replace(spec, destination_bounds=bounds)
    bounds[0] = 100
    assert detached.destination_bounds == spec.destination_bounds
    with pytest.raises(FrozenInstanceError):
        detached.period_ns = 1


@pytest.mark.parametrize(
    "changes",
    [
        {"writer_capacity": 9, "pool_capacity": 8},
        {"ring_capacity": 0},
        {"pool_capacity": True},
        {"poll_interval_ns": 0},
        {"sweep_timeout_ns": -1},
        {"drain_timeout_ns": 1.5},
        {"max_attempts": 0},
        {"max_batch_frames": 0},
        {"max_buffer_bytes": 0},
        {"writer_latency_ns": -1},
        {"writer_close_timeout_s": float("inf")},
        {"writer_close_timeout_s": float("nan")},
    ],
)
def test_resource_bounds_and_deadlines_are_validated_before_acquisition(changes):
    with pytest.raises((ValueError, TypeError)):
        CoordinatorOptions(**changes)


@pytest.mark.parametrize(
    "changes",
    [
        {"camera_id": ""},
        {"dtype": "object"},
        {"timing_modes": ()},
        {"timing_modes": ("unknown",)},
        {"stable_copy": 1},
        {"simulation": "yes"},
    ],
)
def test_capability_claims_cannot_use_truthy_nonboolean_flags(changes):
    with pytest.raises((ValueError, TypeError)):
        replace(SweepCapabilities("camera", "uint16"), **changes)


@pytest.mark.parametrize("field", ["records", "issues"])
def test_writer_progress_rejects_untyped_acknowledgments(field):
    with pytest.raises((ValueError, TypeError)):
        WriterProgress(**{field: ("unknown",)})


def test_successful_raw_data_does_not_hide_failed_execution_cleanup(stream):
    data = FrameReconciliation(
        stream, 1, 1, 1, 1, 1, 1, True, (), written_ordinals=(0,)
    )
    success = SweepAttemptResult(stream, "/attempt", "complete", data, None, (), 0, 1)
    assert success.complete
    cleanup_failed = replace(success, cleanup_errors=("restore_stage failed",))
    assert not cleanup_failed.complete
    assert not SlabRunResult((cleanup_failed,), 1).complete
    assert not replace(success, status="cancelled").complete
    assert not replace(success, error="write outcome uncertain").complete
    assert not replace(
        success, reconciliation=replace(data, checkpointed=False)
    ).complete


def test_successful_retry_requires_a_complete_attempt_for_each_sweep(stream):
    data = FrameReconciliation(
        stream, 1, 1, 1, 1, 1, 1, True, (), written_ordinals=(0,)
    )
    first = SweepAttemptResult(stream, "/attempt0", "failed", None, "drop", (), 0, 1)
    retried = replace(stream, attempt_id=1)
    second = SweepAttemptResult(
        retried, "/attempt1", "complete", replace(data, stream=retried), None, (), 2, 3
    )
    assert SlabRunResult((first, second), 1).complete
    assert not SlabRunResult((first, second), 2).complete
    assert not SlabRunResult((first, second), 1, cancelled=True).complete
    assert not SlabRunResult(
        (replace(first, cleanup_errors=("still moving",)), second), 1
    ).complete
