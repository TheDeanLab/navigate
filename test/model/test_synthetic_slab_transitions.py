"""Bounded inter-pass travel telemetry with retained simulated stage positions."""

from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from navigate.model.frame_pipeline import FrameStream
from navigate.model.sweep_contract import SweepSpec
from navigate.model.sweep_coordinator import SweepCoordinator
from navigate.model.synthetic_sweep import (
    SyntheticSweepBackend,
    SyntheticSweepConfig,
    SyntheticSweepSession,
)
from navigate.tools.slab_geometry import SlabPlan, plan_slab
from test.tools.test_slab_geometry import make_calibration, make_request
from test.tools.test_slab_scheduling import request


def plan(*, traversal: str = "serpentine", direction: int = 1) -> SlabPlan:
    return plan_slab(
        make_calibration(),
        replace(
            request(traversal=traversal, direction=direction),
            channels=("green",),
            focus_positions_um=(7, 9),
        ),
    )


def session(
    backend: SyntheticSweepBackend, planned: SlabPlan, index: int = 0
) -> SyntheticSweepSession:
    sweep = planned.sweeps[index]
    spec = SweepSpec(
        sweep,
        FrameStream("transitions", str(sweep.sweep_id), 0, sweep.view.view_id),
        planned.request.timing_mode,
        round(1e9 / planned.sampling.frame_rate_hz),
        0,
        0,
        (1, 1, 1, sweep.frame_count),
    )
    return backend.create_session(spec, 64)


def arm(value: SyntheticSweepSession) -> None:
    value.prepare()
    value.arm_camera()
    value.arm_daq()
    value.arm_receiver()


def cleanup(value: SyntheticSweepSession) -> None:
    value.inhibit_outputs()
    value.stop_stage()
    value.stop_camera()
    value.restore_camera()
    value.restore_daq()
    value.restore_stage()
    value.restore_polling()


def finish(value: SyntheticSweepSession) -> None:
    for _ in range(1000):
        if not value.clock.run_next():
            return
    pytest.fail("Unbounded synthetic clock events")


@pytest.mark.parametrize("direction", [-1, 1])
@pytest.mark.parametrize("mode", ["encoder", "cyclic"])
def test_retained_positions_reduce_dark_fast_travel_without_changing_data(
    tmp_path: Path, direction: int, mode: str
) -> None:
    totals = {}
    for traversal in ("unidirectional", "serpentine"):
        planned = plan(traversal=traversal, direction=direction)
        planned = plan_slab(
            planned.calibration, replace(planned.request, timing_mode=mode)
        )
        backend = SyntheticSweepBackend(retain_stage_position=True)
        result = SweepCoordinator(backend).run_slab(
            planned, tmp_path / traversal, traversal
        )
        assert result.complete
        summary = backend.stage_transition_summary()
        assert summary["position_confirmed"]
        assert summary["prepared_passes"] == len(planned.sweeps)
        assert summary["unknown_focus_moves"] == 1
        assert summary["distance_um"]["focus"] == 2
        expected_fast, previous = 0.0, 0.0
        for sweep in planned.sweeps:
            expected_fast += abs(sweep.approach_um - previous)
            previous = sweep.departure_um
        assert summary["distance_um"]["fast"] == pytest.approx(expected_fast)
        assert backend.settings["fast_um"] == planned.sweeps[-1].departure_um
        assert backend.settings["slow_um"] == planned.sweeps[-1].slow_um
        assert backend.settings["height_um"] == planned.sweeps[-1].height_um
        assert backend.settings["focus_um"] == planned.sweeps[-1].focus_um
        assert backend.settings["channel"] is None
        assert backend.settings["view"] is None
        assert backend.settings["polling"]
        assert not backend.settings["camera_armed"]
        assert not backend.settings["daq_armed"]
        totals[traversal] = summary["distance_um"]["fast"]
    assert totals["serpentine"] < totals["unidirectional"]


def test_all_axis_moves_complete_before_arm_and_counters_are_detached() -> None:
    backend = SyntheticSweepBackend(retain_stage_position=True)
    current = session(backend, plan())
    arm(current)
    operations = [name for _, name, _ in current.trace]
    for name in ("move_height", "move_slow", "move_focus", "move_fast"):
        assert operations.index(name) < operations.index("arm_camera")
    assert operations.index("move_height") < operations.index("move_slow")
    assert operations.index("move_slow") < operations.index("move_focus")
    assert operations.index("move_focus") < operations.index("move_fast")
    summary = backend.stage_transition_summary()
    summary["distance_um"]["fast"] = -1
    summary["axis_moves"]["slow"] = -1
    assert backend.stage_transition_summary()["distance_um"]["fast"] > 0
    assert backend.stage_transition_summary()["axis_moves"]["slow"] == 1
    assert len(backend._stage_motion_state) == 5


def test_zero_distance_moves_are_not_executed_again() -> None:
    planned = plan()
    backend = SyntheticSweepBackend(retain_stage_position=True)
    first = session(backend, planned)
    arm(first)
    first.start_scan()
    finish(first)
    cleanup(first)
    fast_travel = backend.stage_transition_summary()["distance_um"]["fast"]
    second = session(backend, planned, 1)
    second.prepare()
    operations = [name for _, name, _ in second.trace]
    assert "move_slow" in operations
    assert "move_fast" not in operations
    assert "move_height" not in operations
    assert "move_focus" not in operations
    assert backend.stage_transition_summary()["distance_um"]["fast"] == fast_travel


@pytest.mark.parametrize(
    "failure", ["prepare", "move_height", "move_slow", "move_focus", "move_fast"]
)
def test_partial_preparation_keeps_only_confirmed_completed_moves(failure: str) -> None:
    planned = plan()
    backend = SyntheticSweepBackend(
        SyntheticSweepConfig(fail_methods=(failure,)), retain_stage_position=True
    )
    initial = backend.settings.copy()
    current = session(backend, planned)
    with pytest.raises(RuntimeError, match=failure):
        current.prepare()
    confirmed = backend.settings.copy()
    summary = backend.stage_transition_summary()
    assert summary["prepared_passes"] == 0
    cleanup(current)
    assert current.restored
    for axis in ("fast", "slow", "height", "focus"):
        assert backend.settings[f"{axis}_um"] == confirmed[f"{axis}_um"]
        if summary["axis_moves"][axis] == 0:
            assert backend.settings[f"{axis}_um"] == initial[f"{axis}_um"]
    assert backend.settings["fast_um"] == initial["fast_um"]
    assert backend.settings["polling"]


def test_failed_stop_does_not_invent_a_departure_or_release_stage_ownership() -> None:
    planned = plan()
    backend = SyntheticSweepBackend(
        SyntheticSweepConfig(fail_methods=("stop_stage",)), retain_stage_position=True
    )
    current = session(backend, planned)
    arm(current)
    current.start_scan()
    current.clock.advance_to(1_000_000)
    assert not backend.stage_transition_summary()["position_confirmed"]
    with pytest.raises(RuntimeError, match="stop_stage"):
        current.stop_stage()
    with pytest.raises(RuntimeError, match="unconfirmed"):
        current.restore_stage()
    assert not current.restored
    assert backend.settings["fast_um"] == planned.sweeps[0].approach_um
    assert backend.settings["fast_um"] != planned.sweeps[0].departure_um
    with pytest.raises(RuntimeError, match="Restore the previous"):
        session(backend, planned, 1)
    # A subsequently observed natural completion can confirm the final position.
    finish(current)
    assert backend.stage_transition_summary()["position_confirmed"]
    current.restore_stage()
    assert backend.settings["fast_um"] == planned.sweeps[0].departure_um


def test_cancelled_pass_retains_observed_stop_for_next_dark_move() -> None:
    planned = plan()
    backend = SyntheticSweepBackend(retain_stage_position=True)
    first = session(backend, planned)
    arm(first)
    first.start_scan()
    first.clock.advance_to(20_000_000)
    expected = first.position_at(first.clock.now_ns)
    cleanup(first)
    assert backend.settings["fast_um"] == expected
    initial_dark = backend.stage_transition_summary()["distance_um"]["fast"]
    second = session(backend, planned, 1)
    second.prepare()
    assert backend.stage_transition_summary()["distance_um"]["fast"] == pytest.approx(
        initial_dark + abs(second.spec.sweep.approach_um - expected)
    )


def test_no_focus_target_preserves_an_existing_known_focus_position() -> None:
    calibration = make_calibration()
    calibration = replace(calibration, roles=replace(calibration.roles, focus=None))
    planned = plan_slab(calibration, make_request())
    backend = SyntheticSweepBackend(retain_stage_position=True)
    backend.settings["focus_um"] = 42.0
    current = session(backend, planned)
    current.prepare()
    assert backend.settings["focus_um"] == 42
    assert backend.stage_transition_summary()["unknown_focus_moves"] == 0
    assert backend.stage_transition_summary()["axis_moves"]["focus"] == 0


def test_default_backend_retains_legacy_restoration_and_config_shape() -> None:
    backend = SyntheticSweepBackend()
    before = backend.settings.copy()
    current = session(backend, plan())
    arm(current)
    current.start_scan()
    finish(current)
    cleanup(current)
    assert backend.settings == before
    assert not backend.retain_stage_position
    assert backend.stage_transition_summary()["prepared_passes"] == 0
    assert "retain_stage_position" not in SyntheticSweepConfig.__dataclass_fields__


@pytest.mark.parametrize("value", [None, 0, 1, "true"])
def test_retained_position_option_is_explicitly_boolean(value: Any) -> None:
    with pytest.raises(TypeError, match="boolean"):
        SyntheticSweepBackend(retain_stage_position=value)
