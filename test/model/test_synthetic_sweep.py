"""Deterministic whole-sweep timing without device drivers, sleeps, or randomness."""

from dataclasses import replace

import numpy as np
import pytest

from navigate.model.frame_pipeline import FrameStream
from navigate.model.sweep_contract import SweepSpec
from navigate.model.synthetic_sweep import (
    SyntheticSweepBackend,
    SyntheticSweepConfig,
    VirtualClock,
)
from navigate.tools.slab_geometry import plan_slab
from test.tools.test_slab_geometry import make_calibration, make_request


def make_session(
    config=None, *, mode="encoder", direction=1, overscan=0, ring=8, attempt=0
):
    plan = plan_slab(
        make_calibration(),
        make_request(timing_mode=mode, direction=direction, overscan_um=overscan),
    )
    backend = SyntheticSweepBackend(config)
    backend.preflight(plan)
    sweep = plan.sweeps[0]
    stream = FrameStream("acq", str(sweep.sweep_id), attempt, sweep.view.view_id)
    spec = SweepSpec(
        sweep, stream, mode, 10_000_000, 0, 0, (1, 1, 1, sweep.frame_count)
    )
    return backend, backend.create_session(spec, ring)


def arm(session):
    session.prepare()
    session.arm_camera()
    session.arm_daq()
    session.arm_receiver()
    assert session.is_ready()


def finish(clock):
    for _ in range(1000):
        if not clock.run_next():
            return
    pytest.fail("Simulation produced an unbounded event chain")


def restore(session):
    session.inhibit_outputs()
    session.stop_stage()
    session.stop_camera()
    session.restore_camera()
    session.restore_daq()
    session.restore_stage()
    session.restore_polling()


def test_virtual_clock_orders_equal_time_events_and_never_sleeps():
    clock = VirtualClock()
    seen = []
    clock.schedule_at(
        10, lambda: seen.append((clock.now_ns, "later priority")), priority=2
    )
    clock.schedule_at(10, lambda: seen.append((clock.now_ns, "first")))
    clock.schedule_at(10, lambda: seen.append((clock.now_ns, "second")))
    cancelled = clock.schedule_at(5, lambda: pytest.fail("cancelled event ran"))
    clock.cancel(cancelled)
    assert clock.now_ns == 0 and clock.next_event_ns == 10
    clock.advance_to(9)
    assert seen == []
    clock.advance_to(10)
    assert seen == [(10, "first"), (10, "second"), (10, "later priority")]
    assert not clock.run_next()
    with pytest.raises(ValueError):
        clock.advance_to(9)
    with pytest.raises(ValueError):
        clock.schedule_at(9, lambda: None)


def test_virtual_clock_bounds_same_instant_recursion():
    clock = VirtualClock(max_events_per_advance=3)

    def repeat():
        clock.schedule_at(clock.now_ns, repeat)

    clock.schedule_at(0, repeat)
    with pytest.raises(RuntimeError, match="budget"):
        clock.advance_to(0)
    assert clock.now_ns == 0


@pytest.mark.parametrize("mode", ["encoder", "cyclic"])
def test_whole_sweep_requires_all_readiness_and_has_inclusive_counts(mode):
    backend, session = make_session(mode=mode)
    with pytest.raises(RuntimeError, match="ready"):
        session.start_scan()
    arm(session)
    session.start_scan()
    before = session.clock.now_ns
    assert session.collect_status(10).camera_frames == 0
    assert session.clock.now_ns == before
    finish(session.clock)
    observed = session.collect_status(10)
    assert (
        observed.position_events
        == observed.frame_launches
        == observed.camera_frames
        == 5
    )
    assert observed.motion_done and observed.daq_done and observed.camera_done
    assert not observed.batch.issues
    assert [receipt.camera_sequence for receipt in observed.batch.receipts] == list(
        range(5)
    )
    assert [exposure.trigger_ns for exposure in session.exposures] == [
        0,
        10_000_000,
        20_000_000,
        30_000_000,
        40_000_000,
    ]
    assert len([item for item in backend.trace if item[1] == "arm_daq"]) == 1
    with pytest.raises(RuntimeError):
        session.start_scan()


def test_last_frame_readout_can_outlast_stage_and_daq_completion():
    _, session = make_session(
        SyntheticSweepConfig(exposure_ns=2_000_000, readout_ns=3_000_000)
    )
    arm(session)
    session.start_scan()
    session.clock.advance_to(40_001_000)
    observed = session.collect_status(8)
    assert observed.motion_done and observed.daq_done and not observed.camera_done
    assert observed.camera_frames == 4
    session.clock.advance_to(45_000_000)
    observed = session.collect_status(8)
    assert observed.camera_done and observed.camera_frames == 5
    assert observed.batch.receipts[0].camera_sequence == 4


@pytest.mark.parametrize("direction", [1, -1])
def test_stage_trajectory_and_rolling_rows_follow_actual_direction(direction):
    config = SyntheticSweepConfig(
        exposure_ns=800_000, row_interval_ns=100_000, readout_ns=500_000
    )
    _, session = make_session(config, direction=direction, overscan=2)
    arm(session)
    session.start_scan()
    start = session.spec.sweep.fast_start_um
    assert session.position_at(10_000_000) == pytest.approx(start - direction)
    assert session.position_at(30_000_000) == pytest.approx(start + direction)
    session.clock.advance_to(22_000_000)
    exposure = session.exposures[0]
    assert exposure.row_start_ns == tuple(
        20_000_000 + row * 100_000 for row in range(8)
    )
    assert exposure.row_positions_um[0] == pytest.approx(start + direction * 0.04)
    assert exposure.row_positions_um[-1] == pytest.approx(start + direction * 0.11)
    receipt = session.collect_status(1).batch.receipts[0]
    assert receipt.timestamp.value_ns == 20_000_000
    assert receipt.timestamp.clock == "synthetic_virtual"
    assert receipt.timestamp.source == "exposure_start"


def test_bounded_polls_preserve_unreturned_receipts():
    _, session = make_session()
    arm(session)
    session.start_scan()
    finish(session.clock)
    batches = [session.collect_status(2).batch for _ in range(4)]
    assert [[r.camera_sequence for r in batch.receipts] for batch in batches] == [
        [0, 1],
        [2, 3],
        [4],
        [],
    ]
    assert all(not batch.issues for batch in batches)


def test_ring_overrun_reports_loss_and_stale_copy_is_rejected():
    _, session = make_session(ring=2)
    arm(session)
    session.start_scan()
    session.clock.advance_to(1_000_000)
    first = session.collect_status(1).batch.receipts[0]
    target = np.empty(session.shape, session.dtype)
    session.copy_frame(first, target)
    expected = np.arange(8)[:, None] * 3 + np.arange(10)[None, :]
    np.testing.assert_array_equal(target, expected)
    finish(session.clock)
    with pytest.raises(RuntimeError, match="overwritten"):
        session.copy_frame(first, target)
    batch = session.collect_status(2).batch
    assert [r.camera_sequence for r in batch.receipts] == [3, 4]
    assert batch.issues[0].code == "buffer_overrun"
    assert (batch.issues[0].first_sequence, batch.issues[0].count) == (1, 2)
    session.copy_frame(batch.receipts[1], target)
    np.testing.assert_array_equal(target, 4 * 17 + expected)


def test_duplicate_injection_does_not_evade_batch_bound():
    _, session = make_session(SyntheticSweepConfig(duplicate_sequences=(0,)))
    arm(session)
    session.start_scan()
    session.clock.advance_to(1_000_000)
    first = session.collect_status(1).batch
    duplicate = session.collect_status(1).batch
    assert len(first.receipts) == len(duplicate.receipts) == 1
    assert first.receipts == duplicate.receipts
    assert first.camera_count == duplicate.camera_count == 1


def test_drop_keeps_independent_launch_exposure_and_transfer_counts():
    _, session = make_session(SyntheticSweepConfig(drop_launches=(1,)))
    arm(session)
    session.start_scan()
    finish(session.clock)
    observation = session.collect_status(8)
    assert (
        observation.position_events
        == observation.frame_launches
        == session.accepted_exposures
        == 5
    )
    assert observation.camera_frames == 4
    assert observation.batch.issues[0].code == "frame_dropped"
    target = np.empty(session.shape, session.dtype)
    session.copy_frame(observation.batch.receipts[1], target)
    assert target[0, 0] == 2 * 17


@pytest.mark.parametrize(
    "config,code,count",
    [
        (
            SyntheticSweepConfig(exposure_ns=15_000_000, allow_busy_rejection=True),
            "camera_busy",
            3,
        ),
        (
            SyntheticSweepConfig(
                waveform_ns=6_000_000, rearm_ns=5_000_000, allow_busy_rejection=True
            ),
            "daq_busy",
            3,
        ),
    ],
)
def test_explicit_busy_faults_report_rejections(config, code, count):
    _, session = make_session(config)
    arm(session)
    session.start_scan()
    finish(session.clock)
    observation = session.collect_status(8)
    assert observation.camera_frames == count
    assert code in {issue.code for issue in observation.batch.issues}
    assert session.rejected_exposures + session.rejected_launches == 2


def test_cyclic_execution_has_no_per_cycle_rearm_gap():
    _, session = make_session(SyntheticSweepConfig(rearm_ns=100_000_000), mode="cyclic")
    arm(session)
    session.start_scan()
    finish(session.clock)
    observation = session.collect_status(8)
    assert observation.frame_launches == observation.camera_frames == 5
    assert not observation.batch.issues


def test_missing_cyclic_start_and_hung_motion_are_observable_without_sleeps():
    _, session = make_session(
        SyntheticSweepConfig(missing_start=True, hang_motion=True), mode="cyclic"
    )
    arm(session)
    session.start_scan()
    finish(session.clock)
    observation = session.collect_status(8)
    assert observation.position_events == 5
    assert observation.frame_launches == observation.camera_frames == 0
    assert not observation.motion_done and not observation.daq_done
    session.clock.advance_to(1_000_000_000)
    assert not session.collect_status(8).motion_done


def test_speed_mismatch_has_explicit_motion_issue_and_changed_encoder_spacing():
    _, session = make_session(SyntheticSweepConfig(speed_scale=0.5))
    arm(session)
    session.start_scan()
    finish(session.clock)
    observation = session.collect_status(8)
    assert "stage_velocity_mismatch" in {
        issue.code for issue in observation.batch.issues
    }
    assert [exposure.trigger_ns for exposure in session.exposures] == [
        0,
        20_000_000,
        40_000_000,
        60_000_000,
        80_000_000,
    ]


def test_abort_inhibits_future_launches_but_accepted_readout_can_drain():
    _, session = make_session(SyntheticSweepConfig(exposure_ns=5_000_000))
    arm(session)
    session.start_scan()
    session.clock.advance_to(2_000_000)
    position = session.position_at(session.clock.now_ns)
    session.inhibit_outputs()
    session.stop_stage()
    session.clock.advance_to(100_000_000)
    observation = session.collect_status(8)
    assert observation.frame_launches == observation.camera_frames == 1
    assert session.position_at(100_000_000) == position
    assert session.position_at(1_000_000) == pytest.approx(0.1)
    assert session.exposures[0].row_positions_um[0] == position


def test_stop_camera_cancels_pending_readout_and_marks_it_incomplete():
    _, session = make_session()
    arm(session)
    session.start_scan()
    session.clock.advance_to(0)
    session.inhibit_outputs()
    session.stop_stage()
    session.stop_camera()
    finish(session.clock)
    observed = session.collect_status(8)
    assert observed.camera_frames == 0 and observed.camera_done
    assert "camera_aborted" in {issue.code for issue in observed.batch.issues}


def test_preflight_rejects_known_bad_timing_without_preparation_or_trace():
    plan = plan_slab(make_calibration(), make_request())
    backend = SyntheticSweepBackend(SyntheticSweepConfig(exposure_ns=10_000_001))
    original = dict(backend.settings)
    with pytest.raises(ValueError, match="Camera busy"):
        backend.preflight(plan)
    assert backend.sessions == [] and backend.trace == []
    assert backend.settings == original and backend.clock.now_ns == 0


def test_prepare_restores_every_axis_channel_view_and_polling():
    backend, session = make_session(overscan=2)
    original = dict(backend.settings)
    arm(session)
    sweep = session.spec.sweep
    assert backend.settings["height_um"] == sweep.height_um
    assert backend.settings["slow_um"] == sweep.slow_um
    assert backend.settings["focus_um"] == sweep.focus_um
    assert backend.settings["fast_um"] == sweep.approach_um
    assert backend.settings["channel"] == sweep.channel
    assert not backend.settings["polling"]
    session.start_scan()
    finish(session.clock)
    restore(session)
    assert session.restored and backend.settings == original


def test_faults_can_be_limited_to_first_attempt_for_successful_retry():
    backend, session = make_session(
        SyntheticSweepConfig(drop_launches=(1,), fault_attempt_ids=(0,))
    )
    arm(session)
    session.start_scan()
    finish(session.clock)
    assert session.collect_status(8).camera_frames == 4
    restore(session)
    retry_spec = replace(
        session.spec, stream=replace(session.spec.stream, attempt_id=1)
    )
    retry = backend.create_session(retry_spec, 8)
    arm(retry)
    retry.start_scan()
    finish(retry.clock)
    observation = retry.collect_status(8)
    assert observation.camera_frames == 5 and not observation.batch.issues


def test_partial_preparation_failure_still_allows_independent_restoration():
    backend, session = make_session(SyntheticSweepConfig(fail_methods=("arm_daq",)))
    original = dict(backend.settings)
    session.prepare()
    session.arm_camera()
    with pytest.raises(RuntimeError, match="arm_daq"):
        session.arm_daq()
    restore(session)
    assert session.restored and backend.settings == original


def test_restored_session_callbacks_cannot_change_later_session_state_or_trace():
    backend, session = make_session()
    original = dict(backend.settings)
    arm(session)
    session.start_scan()
    session.clock.advance_to(0)
    restore(session)
    restored_trace = tuple(session.trace)
    retry = backend.create_session(
        replace(session.spec, stream=replace(session.spec.stream, attempt_id=1)), 8
    )
    arm(retry)
    retry.start_scan()
    finish(retry.clock)
    assert session.trace == list(restored_trace)
    assert retry.collect_status(8).camera_frames == 5
    restore(retry)
    assert backend.settings == original


@pytest.mark.parametrize(
    "changes",
    [
        {"exposure_ns": 0},
        {"readout_ns": -1},
        {"row_interval_ns": 0.1},
        {"waveform_ns": True},
        {"speed_scale": 0},
        {"speed_scale": float("nan")},
        {"fault_attempt_ids": (0, 0)},
        {"drop_launches": (-1,)},
    ],
)
def test_simulation_configuration_rejects_invalid_values(changes):
    with pytest.raises((TypeError, ValueError)):
        SyntheticSweepConfig(**changes)
