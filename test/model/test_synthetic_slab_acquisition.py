"""Independent saved-data checks for complete virtual slab sweeps."""

import json
from dataclasses import replace
from pathlib import Path

import numpy as np
import pytest
import zarr

from navigate.model.sweep_contract import CoordinatorOptions
from navigate.model.sweep_coordinator import SweepCoordinator
from navigate.model.synthetic_sweep import SyntheticSweepBackend, SyntheticSweepConfig
from navigate.tools.slab_calibration import (
    AxisCalibration,
    AxisRoles,
    SlabCalibration,
    ViewCalibration,
)
from navigate.tools.slab_geometry import Bounds3D, SlabRequest, plan_slab


def make_slab(*, multi=False, timing_mode="encoder", direction=1, channels=("green",)):
    """Use independent role names and an aligned, readily checked specimen frame."""
    calibration = SlabCalibration(
        "slab-fixture",
        (
            AxisCalibration("travel", (1, 0, 0), (-100, 100)),
            AxisCalibration("across", (0, 1, 0), (-100, 100)),
            AxisCalibration("vertical", (0, 0, 1), (-100, 100)),
            AxisCalibration("objective", (0, 0, 1), (-100, 100), 7),
        ),
        AxisRoles("travel", "across", "vertical", "objective"),
        (ViewCalibration("left", (0, 1, 0), (0, 0, 1), (4, 6)),),
        encoder_step_um=0.1,
    )
    bounds = (
        Bounds3D((0, -5, -3), (3, 5, 3)) if multi else Bounds3D((0, -1, -1), (3, 1, 1))
    )
    request = SlabRequest(
        bounds,
        1,
        20,
        timing_mode=timing_mode,
        channels=channels,
        slow_overlap=0,
        height_overlap=0,
        direction=direction,
        overscan_um=0.25,
        focus_positions_um=(7, 8) if multi else (7,),
    )
    return plan_slab(calibration, request)


def read_attempt(attempt):
    root = zarr.open_group(attempt.output_path, mode="r")
    entries = []
    for index in np.argwhere(np.asarray(root["valid"])):
        address = tuple(int(value) for value in index)
        entries.append((json.loads(root["records"][address]), root["pixels"][address]))
    entries.sort(key=lambda entry: entry[0]["frame_ordinal"])
    checkpoint = json.loads((Path(attempt.output_path) / "checkpoint.json").read_text())
    return entries, checkpoint


@pytest.mark.parametrize("mode", ["encoder", "cyclic"])
@pytest.mark.parametrize("direction", [1, -1])
def test_saved_multiheight_rows_keep_pixels_geometry_and_explicit_destinations(
    tmp_path, mode, direction
):
    plan = make_slab(
        multi=True, timing_mode=mode, direction=direction, channels=("green", "red")
    )
    assert len(plan.height_positions_um) == 2
    assert len(plan.slow_positions_um) == 2
    backend = SyntheticSweepBackend()
    coordinator = SweepCoordinator(
        backend,
        CoordinatorOptions(ring_capacity=2, pool_capacity=2, writer_capacity=2),
    )
    result = coordinator.run_slab(plan, tmp_path / "slab", "brain-slab")
    assert result.complete and not result.cancelled
    assert len(result.attempts) == len(plan.sweeps) == 8
    total = 0
    for sweep, attempt in zip(plan.sweeps, result.attempts):
        assert attempt.complete
        entries, checkpoint = read_attempt(attempt)
        assert checkpoint["complete"]
        assert len(entries) == sweep.frame_count
        for ordinal, (record, pixels) in enumerate(entries):
            rows, columns = np.indices(sweep.view.shape)
            np.testing.assert_array_equal(pixels, ordinal * 17 + rows * 3 + columns)
            assert record["frame_ordinal"] == ordinal
            assert record["destination"]["z"] == ordinal
            assert record["height_index"] == sweep.height_index
            assert record["row_index"] == sweep.row_index
            assert record["channel_id"] == sweep.channel
            assert record["view_id"] == sweep.view.view_id
            assert record["planned_position_um"] == pytest.approx(
                (sweep.frame_position(ordinal), sweep.slow_um, sweep.height_um)
            )
            assert record["receipt"]["stream"]["attempt_id"] == 0
        total += len(entries)
    assert total == plan.total_frames


def test_fresh_virtual_runs_have_identical_pixels_records_and_event_times(tmp_path):
    plan = make_slab()
    runs = []
    traces = []
    for directory in ("first", "second"):
        backend = SyntheticSweepBackend()
        result = SweepCoordinator(backend).run_slab(
            plan, tmp_path / directory, "repeat"
        )
        assert result.complete
        runs.append(read_attempt(result.attempts[0])[0])
        traces.append(backend.trace)
    assert traces[0] == traces[1]
    for (first_record, first_pixels), (second_record, second_pixels) in zip(*runs):
        assert first_record == second_record
        np.testing.assert_array_equal(first_pixels, second_pixels)


@pytest.mark.parametrize("mode", ["encoder", "cyclic"])
def test_two_views_save_distinct_camera_identity_and_calibrated_geometry(
    tmp_path, mode
):
    original = make_slab(timing_mode=mode)
    right = ViewCalibration(
        "right",
        (0, -1, 0),
        (0.5, 0, 1),
        (4, 6),
        center_um=(0.25, 0.25, 0.25),
    )
    calibration = replace(
        original.calibration, views=(*original.calibration.views, right)
    )
    plan = plan_slab(calibration, replace(original.request, spacing_view="left"))
    result = SweepCoordinator(SyntheticSweepBackend()).run_slab(
        plan, tmp_path / "two-views", "two-views"
    )
    assert result.complete
    assert len(result.attempts) == len(plan.sweeps) == 2
    assert {attempt.stream.camera_id for attempt in result.attempts} == {
        "left",
        "right",
    }
    assert len({attempt.stream.sweep_id for attempt in result.attempts}) == 2
    for sweep, attempt in zip(plan.sweeps, result.attempts):
        entries, checkpoint = read_attempt(attempt)
        assert checkpoint["complete"]
        metadata = json.loads((Path(attempt.output_path) / "sweep.json").read_text())
        saved_view = metadata["spec"]["sweep"]["view"]
        assert saved_view["view_id"] == sweep.view.view_id
        assert saved_view["column_vector_um"] == list(sweep.view.column_vector_um)
        assert saved_view["row_vector_um"] == list(sweep.view.row_vector_um)
        assert saved_view["center_um"] == list(sweep.view.center_um)
        for ordinal, (record, pixels) in enumerate(entries):
            assert record["view_id"] == record["receipt"]["stream"]["camera_id"]
            assert record["view_id"] == sweep.view.view_id
            expected_center = np.asarray(sweep.view.center_um) + (
                sweep.fast_start_um + ordinal * sweep.signed_step_um,
                sweep.slow_um,
                sweep.height_um,
            )
            assert record["planned_position_um"] == pytest.approx(expected_center)
            rows, columns = np.indices(sweep.view.shape)
            np.testing.assert_array_equal(pixels, ordinal * 17 + rows * 3 + columns)


def test_failed_attempt_is_preserved_and_whole_sweep_retries_in_a_new_stream(tmp_path):
    plan = make_slab()
    backend = SyntheticSweepBackend(
        SyntheticSweepConfig(drop_launches=(1,), fault_attempt_ids=(0,))
    )
    result = SweepCoordinator(backend, CoordinatorOptions(max_attempts=2)).run_slab(
        plan, tmp_path / "retry", "retry-slab"
    )
    assert result.complete
    assert len(result.attempts) == 2
    failed, completed = result.attempts
    assert not failed.complete and completed.complete
    assert failed.stream.sweep_id == completed.stream.sweep_id
    assert (failed.stream.attempt_id, completed.stream.attempt_id) == (0, 1)
    assert failed.output_path != completed.output_path
    original_entries, original_checkpoint = read_attempt(failed)
    retried_entries, retried_checkpoint = read_attempt(completed)
    assert not original_checkpoint["complete"]
    assert retried_checkpoint["complete"]
    assert len(original_entries) < len(retried_entries) == plan.sweeps[0].frame_count
    assert retried_entries[0][0]["frame_ordinal"] == 0
    assert len(backend.sessions) == 2


def test_readout_busy_fault_cannot_finish_with_a_shortened_stack(tmp_path):
    plan = make_slab()
    backend = SyntheticSweepBackend(
        SyntheticSweepConfig(camera_busy_ns=100_000_000, allow_busy_rejection=True)
    )
    options = CoordinatorOptions(
        sweep_timeout_ns=500_000_000, drain_timeout_ns=100_000_000
    )
    result = SweepCoordinator(backend, options).run_slab(
        plan, tmp_path / "busy", "busy"
    )
    assert not result.complete
    assert len(result.attempts) == 1
    attempt = result.attempts[0]
    assert not attempt.complete
    assert any(event == "camera_rejected" for _, event, _ in backend.trace)
    _, checkpoint = read_attempt(attempt)
    assert not checkpoint["complete"]


def test_writer_latency_exhausts_bounded_ownership_without_waiting_for_the_stage(
    tmp_path,
):
    plan = make_slab()
    backend = SyntheticSweepBackend()
    options = CoordinatorOptions(
        ring_capacity=2,
        pool_capacity=1,
        writer_capacity=1,
        writer_latency_ns=1_000_000_000,
        sweep_timeout_ns=500_000_000,
        drain_timeout_ns=100_000_000,
    )
    result = SweepCoordinator(backend, options).run_slab(plan, tmp_path / "lag", "lag")
    assert not result.complete
    assert len(result.attempts) == 1
    attempt = result.attempts[0]
    assert attempt.error
    assert attempt.finished_ns - attempt.started_ns < options.writer_latency_ns
    assert any(event == "inhibit_outputs" for _, event, _ in backend.trace)


def test_speed_tracking_fault_cannot_publish_assumed_coordinates_as_complete(tmp_path):
    backend = SyntheticSweepBackend(SyntheticSweepConfig(speed_scale=0.8))
    result = SweepCoordinator(backend).run_slab(
        make_slab(timing_mode="cyclic"), tmp_path / "speed", "speed"
    )
    assert not result.complete
    attempt = result.attempts[0]
    assert attempt.reconciliation is not None
    assert any(
        issue.code == "stage_velocity_mismatch"
        for issue in attempt.reconciliation.issues
    )


def test_final_readout_backlog_is_drained_across_multiple_bounded_receipt_batches(
    tmp_path,
):
    plan = make_slab()
    backend = SyntheticSweepBackend()
    options = CoordinatorOptions(
        ring_capacity=8,
        pool_capacity=8,
        writer_capacity=8,
        poll_interval_ns=250_000_000,
        max_batch_frames=1,
    )
    result = SweepCoordinator(backend, options).run_slab(
        plan, tmp_path / "batched-drain", "batched-drain"
    )
    assert result.complete
    entries, checkpoint = read_attempt(result.attempts[0])
    assert len(entries) == plan.sweeps[0].frame_count
    assert checkpoint["complete"]
