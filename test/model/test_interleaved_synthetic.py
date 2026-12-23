"""Per-camera timing and independent evidence on a single virtual trajectory."""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path

import numpy as np
import pytest

from navigate.model.sweep_coordinator import SweepCoordinator
from navigate.model.synthetic_multiview import SyntheticMultiViewBackend
from navigate.model.synthetic_sweep import SyntheticSweepConfig, SyntheticSweepSession
from navigate.tools.slab_geometry import SlabPlan, plan_slab
from navigate.tools.slab_reconstruction import SweepTiming
from test.model.test_multiview_sweep import run
from test.model.test_synthetic_slab_acquisition import make_slab, read_attempt


def timed_plan(
    *,
    direction: int = 1,
    multi: bool = False,
    single: str | None = None,
    rolling: bool = False,
) -> SlabPlan:
    """Make opposing shears and a half-pitch B offset at 20 encoder edges/s."""
    base = make_slab(direction=direction, multi=multi)
    left = replace(base.calibration.views[0], row_vector_um=(0.5, 0, 1))
    right = replace(left, view_id="right", row_vector_um=(-0.5, 0, 1))
    views = (single,) if single else ("left", "right")
    timing = SweepTiming(
        exposure_ns=1_000_000, trigger_latency_ns=120_000, provenance="synthetic"
    )
    timings = {name: timing for name in views}
    if not single:
        timings["right"] = replace(timing, trigger_delay_ns=25_000_000)
    if rolling:
        timings["right"] = replace(
            timings["right"],
            trigger_latency_ns=800_000,
            row_model="grouped",
            row_group_size=2,
            row_direction=-1,
            row_interval_ns=40_000,
            illumination_start_ns=100_000,
            illumination_duration_ns=200_000,
        )
    return plan_slab(
        replace(base.calibration, views=(left, right)),
        replace(
            base.request,
            view_ids=views,
            spacing_mode="mechanical",
            view_groups=() if single else (views,),
            overscan_um=0,
        ),
        view_timings=timings,
    )


def timed_backend(plan: SlabPlan) -> SyntheticMultiViewBackend:
    return SyntheticMultiViewBackend(
        view_configs={
            name: SyntheticSweepConfig(
                camera_id=f"serial-{name}",
                exposure_ns=timing.exposure_ns,
                timing=timing,
            )
            for name, timing in plan.view_timings
        }
    )


@pytest.mark.parametrize("direction", [1, -1])
def test_interleaved_multirow_multiheight_saves_one_specimen_in_two_views(
    tmp_path: Path, direction: int
) -> None:
    plan = timed_plan(multi=True, direction=direction)
    backend = timed_backend(plan)
    result = SweepCoordinator(backend).run_slab(plan, tmp_path / "slab", "interleaved")
    assert result.complete
    assert len(result.attempts) == len(plan.sweeps) == 8
    assert len(backend.group_sessions) == 4
    for i, group in enumerate(backend.group_sessions):
        assert group.restored
        a, b = group.members
        encoders = [time for time, event, _ in a.trace if event == "encoder"]
        assert [e.trigger_ns for e in a.exposures] == encoders
        assert [e.trigger_ns for e in b.exposures] == [t + 25_000_000 for t in encoders]
        saved = []
        for offset, camera in enumerate(group.members):
            sweep = camera.spec.sweep
            attempt = result.attempts[2 * i + offset]
            assert attempt.stream.camera_id == f"serial-{sweep.view.view_id}"
            counts = attempt.reconciliation
            assert counts is not None
            assert (
                counts.position_events
                == counts.frame_launches
                == counts.exposure_events
                == counts.camera_frames
                == counts.received_frames
                == counts.written_frames
                == sweep.frame_count
            )
            meta = json.loads((Path(attempt.output_path) / "group.json").read_bytes())
            assert meta["mode"] == "interleaved"
            assert meta["trigger_offsets_ns"] == [0, 25_000_000]
            frames, checkpoint = read_attempt(attempt)
            assert checkpoint["complete"] and len(frames) == sweep.frame_count
            for (record, _), exposure in zip(frames, camera.exposures):
                receipt = record["receipt"]
                assert receipt["stream"]["camera_id"] == attempt.stream.camera_id
                assert receipt["timestamp"]["value_ns"] == exposure.trigger_ns + 120_000
            saved.append(np.stack([pixels for _, pixels in frames]))
        # In the four-row sensor the middle two rows are +/-0.5 px from
        # center. Opposing X shears of +/-0.5 um/row cancel B's 0.5 um
        # displacement on just one row, switching rows on reverse scans.
        aligned = 2 if direction == 1 else 1
        np.testing.assert_array_equal(saved[0][:, aligned], saved[1][:, aligned])
        assert not np.array_equal(saved[0][:, 3 - aligned], saved[1][:, 3 - aligned])


@pytest.mark.parametrize("direction", [1, -1])
def test_delayed_camera_samples_reverse_row_pairs_during_terminal_motion(
    tmp_path: Path, direction: int
) -> None:
    plan = timed_plan(direction=direction, rolling=True)
    result, backend, _, _ = run(tmp_path, plan=plan, backend=timed_backend(plan))
    assert all(item.complete for item in result)
    a, b = backend.sessions
    for k, exposure in enumerate(b.exposures):
        first = exposure.trigger_ns + 800_000
        assert exposure.row_start_ns == (first + 40_000, first + 40_000, first, first)
        expected = b.spec.sweep.frame_position(k) + direction * 20 * (
            np.array([26_040_000, 26_040_000, 26_000_000, 26_000_000]) / 1e9
        )
        np.testing.assert_allclose(exposure.row_positions_um, expected, atol=3e-8)
    end = next(t for t, name, _ in a.trace if name == "motion_done")
    assert b.exposures[-1].completion_ns <= end + 1


@pytest.mark.parametrize("single", ["left", "right"])
def test_solo_camera_retains_its_own_identity_without_a_phantom_follower(
    tmp_path: Path, single: str
) -> None:
    plan = timed_plan(single=single)
    backend = timed_backend(plan)
    result = SweepCoordinator(backend).run_slab(plan, tmp_path / "solo", "solo")
    assert result.complete and len(result.attempts) == 1
    assert not backend.group_sessions and len(backend.sessions) == 1
    attempt = result.attempts[0]
    assert attempt.stream.camera_id == f"serial-{single}"
    assert attempt.reconciliation.exposure_events == plan.total_frames
    session = backend.sessions[0]
    assert [item.trigger_ns for item in session.exposures] == [
        t for t, event, _ in session.trace if event == "encoder"
    ]


def test_cancel_between_pulses_suppresses_pending_b_but_drains_a(
    tmp_path: Path,
) -> None:
    plan = timed_plan()
    backend = timed_backend(plan)
    result, _, _, _ = run(
        tmp_path,
        plan=plan,
        backend=backend,
        cancelled=lambda: bool(backend.sessions and backend.sessions[0].frame_launches),
    )
    assert all(item.status == "cancelled" for item in result)
    assert backend.group_sessions[0].restored
    assert backend.clock.now_ns < 25_000_000
    backend.clock.advance_to(backend.clock.now_ns + 100_000_000)
    a, b = backend.sessions
    assert a.frame_launches == a.accepted_exposures == a.camera_frames == 1
    assert b.frame_launches == b.accepted_exposures == b.camera_frames == 0
    assert result[0].reconciliation.written_frames == 1
    assert result[1].reconciliation.frame_launches == 0


def test_missing_b_trigger_cannot_borrow_a_pulse_counts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    plan = timed_plan()
    deliver = SyntheticSweepSession._deliver_trigger

    def lose_one(
        owner: SyntheticSweepSession, member: SyntheticSweepSession, launch: int
    ) -> None:
        if member.config.camera_id != "serial-right" or launch != 1:
            deliver(owner, member, launch)

    monkeypatch.setattr(SyntheticSweepSession, "_deliver_trigger", lose_one)
    result, _, _, _ = run(tmp_path, plan=plan, backend=timed_backend(plan))
    assert all(item.status == "failed" for item in result)
    a, b = (attempt.reconciliation for attempt in result)
    assert a is not None and b is not None
    assert a.frame_launches == a.position_events == b.position_events
    assert b.frame_launches == b.exposure_events == a.frame_launches - 1


@pytest.mark.parametrize("busy", [True, False])
def test_rejected_b_exposure_or_transfer_loss_invalidates_the_pair(
    tmp_path: Path, busy: bool
) -> None:
    plan = timed_plan()
    configs = dict(timed_backend(plan).view_configs)
    configs["right"] = (
        replace(configs["right"], camera_busy_ns=51_000_000, allow_busy_rejection=True)
        if busy
        else replace(configs["right"], drop_launches=(1,))
    )
    backend = SyntheticMultiViewBackend(view_configs=configs)
    result, _, _, _ = run(tmp_path, plan=plan, backend=backend)
    assert all(item.status == "failed" for item in result)
    assert backend.group_sessions[0].restored
    counts = result[1].reconciliation
    assert counts is not None
    assert counts.frame_launches == 2
    assert counts.exposure_events == (1 if busy else 2)
    assert counts.received_frames == counts.written_frames == 1
    error = "camera_busy" if busy else "frame_dropped"
    assert any(issue.code == error for issue in counts.issues)


def test_preflight_rejects_stale_phase_and_duplicate_camera_identity() -> None:
    plan = timed_plan()
    configs = dict(timed_backend(plan).view_configs)
    b = configs["right"]
    for invalid, reason in (
        (replace(b, timing=replace(b.timing, trigger_delay_ns=0)), "timing"),
        (replace(b, camera_id=configs["left"].camera_id), "identities"),
    ):
        backend = SyntheticMultiViewBackend(view_configs={**configs, "right": invalid})
        with pytest.raises(ValueError, match=reason):
            backend.preflight(plan)
        assert not backend.sessions and not backend.trace
