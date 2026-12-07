"""Independent coverage, physical lattice and execution-order scheduling checks."""

from dataclasses import FrozenInstanceError, replace
from itertools import product
from math import pi
from typing import Any, cast

import numpy as np
import pytest

from navigate.tools.slab_calibration import SlabCalibration
from navigate.tools.slab_geometry import (
    Bounds3D,
    SlabPlan,
    SlabRequest,
    SweepPlan,
    plan_slab,
    plan_sweep_groups,
    reverse_sweep,
)
from navigate.tools.slab_reconstruction import (
    ReconstructionCalibration,
    SweepTiming,
    SweepTransform,
)
from test.tools.test_slab_geometry import (
    assert_requested_grid_covered,
    make_calibration,
    make_request,
)


def multiview_calibration(*, oblique: bool = False) -> SlabCalibration:
    calibration = make_calibration(tilt=pi / 6 if oblique else 0)
    left = calibration.views[0]
    right = replace(
        left,
        view_id="right",
        row_vector_um=(-left.row_vector_um[0], *left.row_vector_um[1:]),
        center_um=(0.35, 0.0, 0.0),
        shape=(10, 12),
    )
    return replace(calibration, views=(left, right))


def request(**changes: Any) -> SlabRequest:
    return make_request(
        bounds=Bounds3D((0, -12, -6), (4.3, 12, 6)),
        spacing_view="left",
        spacing_mode="mechanical",
        spacing_um=0.7,
        channels=("green", "red"),
        padding_frames=2,
        overscan_um=1.3,
        **changes,
    )


def identities(plan: SlabPlan) -> tuple[tuple[int, int, str, str], ...]:
    return tuple(
        (s.height_index, s.row_index, s.channel, s.view.view_id) for s in plan.sweeps
    )


def centers(sweep: SweepPlan, *, retained: bool = False) -> np.ndarray:
    first, last = (
        (sweep.valid_frame_start, sweep.valid_frame_stop)
        if retained
        else (0, sweep.frame_count)
    )
    return np.asarray([sweep.image_center(index) for index in range(first, last)])


@pytest.mark.parametrize("direction", [-1, 1])
@pytest.mark.parametrize("timing_mode", ["encoder", "cyclic"])
@pytest.mark.parametrize("oblique", [False, True])
def test_serpentine_reverses_same_rounded_planes_and_keeps_coverage(
    direction: int, timing_mode: str, oblique: bool
) -> None:
    calibration = multiview_calibration(oblique=oblique)
    first = plan_slab(calibration, request(direction=1, timing_mode=timing_mode))
    alternating = plan_slab(
        calibration,
        request(direction=direction, timing_mode=timing_mode, traversal="serpentine"),
    )
    assert len(alternating.slow_positions_um) >= 3
    assert len(alternating.height_positions_um) >= 2
    assert identities(alternating) == identities(first)
    assert alternating.total_frames == first.total_frames
    for original, sweep in zip(first.sweeps, alternating.sweeps):
        sign = direction * (-1 if sweep.row_index % 2 else 1)
        assert np.sign(sweep.signed_step_um) == sign
        expected = centers(original)
        if sign == -1:
            expected = expected[::-1]
            assert sweep.fast_start_um == original.fast_end_um
            assert sweep.fast_end_um == original.fast_start_um
            assert sweep.approach_um == original.departure_um
            assert sweep.departure_um == original.approach_um
        np.testing.assert_allclose(centers(sweep), expected, atol=1e-12)
        np.testing.assert_allclose(
            centers(sweep, retained=True),
            centers(original, retained=True)[::sign],
            atol=1e-12,
        )
        assert sweep.coverage_bounds == original.coverage_bounds
    assert_requested_grid_covered(alternating)


def test_legacy_negative_anchor_stays_unchanged_and_serpentine_is_shared() -> None:
    calibration = make_calibration()
    base = make_request(
        bounds=Bounds3D((0, -1, -1), (4.3, 1, 1)),
        spacing_um=0.7,
        timing_mode="cyclic",
    )
    legacy = plan_slab(calibration, replace(base, direction=-1)).sweeps[0]
    assert legacy.fast_start_um == 4.3
    assert legacy.fast_end_um == pytest.approx(-0.6)
    forwards = plan_slab(calibration, replace(base, traversal="serpentine"))
    backwards = plan_slab(
        calibration, replace(base, traversal="serpentine", direction=-1)
    )
    np.testing.assert_allclose(
        centers(forwards.sweeps[0])[::-1], centers(backwards.sweeps[0])
    )
    assert backwards.sweeps[0].fast_start_um == forwards.sweeps[0].fast_end_um


def test_reverse_keeps_asymmetric_validity_padding_and_native_pixels() -> None:
    sweep = plan_slab(multiview_calibration(oblique=True), request()).sweeps[0]
    sweep = replace(sweep, valid_frame_start=1, valid_frame_stop=sweep.frame_count - 3)
    reverse = reverse_sweep(sweep)
    assert reverse.valid_frame_start == 3
    assert reverse.valid_frame_stop == sweep.frame_count - 1
    np.testing.assert_allclose(
        centers(reverse, retained=True), centers(sweep, retained=True)[::-1]
    )
    for index, row, column in product((0, sweep.frame_count - 1), (0, 7), (0, 9)):
        np.testing.assert_allclose(
            reverse.image_point(index, row, column),
            sweep.image_point(sweep.frame_count - 1 - index, row, column),
        )
    restored = reverse_sweep(reverse)
    assert restored.fast_start_um == sweep.fast_start_um
    assert restored.fast_end_um == sweep.fast_end_um
    np.testing.assert_allclose(centers(restored), centers(sweep), atol=1e-12)
    with pytest.raises(FrozenInstanceError):
        cast(Any, reverse).sweep_id = 99


def test_serpentine_coverage_handles_swapped_signed_stage_axes_and_references() -> None:
    calibration = make_calibration()
    calibration = replace(
        calibration,
        axes=(
            replace(calibration.axes[0], direction=(-1, 0, 0), reference_um=100),
            replace(calibration.axes[1], direction=(0, 0, 1), reference_um=200),
            replace(calibration.axes[2], direction=(0, -1, 0), reference_um=300),
            calibration.axes[3],
        ),
        views=(
            replace(
                calibration.views[0],
                column_vector_um=(0, 0, 1),
                row_vector_um=(0, 1, 0),
            ),
        ),
    )
    planned = make_request(
        bounds=Bounds3D((2.3, -6, -12), (7.1, 6, 12)),
        spacing_mode="mechanical",
        traversal="serpentine",
        direction=-1,
        padding_frames=2,
        overscan_um=3,
    )
    plan = plan_slab(calibration, planned)
    assert len(plan.slow_positions_um) >= 3
    assert len(plan.height_positions_um) >= 2
    for sweep in plan.sweeps:
        assert np.sign(sweep.signed_step_um) == (-1 if sweep.row_index % 2 == 0 else 1)
        assert sweep.fast_direction[0] == -np.sign(sweep.signed_step_um)
        for index in (0, sweep.frame_count - 1):
            assert sweep.image_center(index)[0] == pytest.approx(
                -(sweep.frame_position(index) - 100)
            )
    assert_requested_grid_covered(plan)


@pytest.mark.parametrize("row_model", ["linear", "grouped"])
@pytest.mark.parametrize("row_direction", [-1, 1])
def test_reconstructed_row_displacements_reverse_on_common_multiview_lattice(
    row_model: str, row_direction: int
) -> None:
    calibration = multiview_calibration(oblique=True)
    planned = request(traversal="serpentine", view_groups=(("left", "right"),))
    forward = plan_slab(calibration, planned)
    backward = plan_slab(calibration, replace(planned, direction=-1))
    for first, second in zip(forward.sweeps, backward.sweeps):
        timing = SweepTiming(
            800_000,
            trigger_latency_ns=17_000,
            row_interval_ns=5000,
            row_model=row_model,
            row_group_size=2 if row_model == "grouped" else 1,
            row_direction=row_direction,
        )
        parameters = ReconstructionCalibration(timing)
        one, two = SweepTransform(first, parameters), SweepTransform(second, parameters)
        frame, row, column = first.valid_frame_start + 1, 2, 3
        source = np.asarray((frame, row, column), dtype=float)
        reverse = np.asarray((first.frame_count - 1 - frame, row, column), dtype=float)
        p, q = one.map_points(source), two.map_points(reverse)
        center = np.asarray(first.image_point(frame, row, column))
        readout_row = row if row_direction == 1 else first.view.shape[0] - 1 - row
        row_delay = (readout_row // 2 if row_model == "grouped" else readout_row) * 5000
        delay = (17_000 + row_delay + 400_000) * 1e-9
        velocity = np.asarray(first.fast_direction) * first.speed_um_s
        np.testing.assert_allclose((p + q) / 2, center, atol=1e-12)
        np.testing.assert_allclose(p - q, 2 * velocity * delay, atol=1e-12)


@pytest.mark.parametrize(
    "order", ["channel_view_row", "view_channel_row", "row_channel_view"]
)
@pytest.mark.parametrize("direction", [-1, 1])
def test_declared_sweep_order_is_deterministic_and_direction_tracks_spatial_row(
    order: str, direction: int
) -> None:
    calibration = multiview_calibration()
    planned = request(
        direction=direction,
        traversal="serpentine",
        sweep_order=order,
        view_ids=("right", "left"),
    )
    plan = plan_slab(calibration, planned)
    heights = range(len(plan.height_positions_um))
    rows = range(len(plan.slow_positions_um))
    channels, views = planned.channels, planned.view_ids
    if order == "channel_view_row":
        expected = tuple(
            (h, r, c, v) for h, c, v, r in product(heights, channels, views, rows)
        )
    elif order == "view_channel_row":
        expected = tuple(
            (h, r, c, v) for h, v, c, r in product(heights, views, channels, rows)
        )
    else:
        expected = tuple(product(heights, rows, channels, views))
    assert identities(plan) == expected
    assert tuple(s.sweep_id for s in plan.sweeps) == tuple(range(len(plan.sweeps)))
    assert plan_slab(calibration, planned) == plan
    for sweep in plan.sweeps:
        assert np.sign(sweep.signed_step_um) == direction * (
            -1 if sweep.row_index % 2 else 1
        )
    assert plan_sweep_groups(plan) == tuple(
        (index,) for index in range(len(plan.sweeps))
    )


@pytest.mark.parametrize("traversal", ["unidirectional", "serpentine"])
@pytest.mark.parametrize(
    "order", ["channel_view_row", "view_channel_row", "row_channel_view"]
)
@pytest.mark.parametrize("direction", [-1, 1])
def test_explicit_groups_share_covering_motion_and_preserve_own_optics(
    traversal: str, order: str, direction: int
) -> None:
    calibration = multiview_calibration(oblique=True)
    baseline = plan_slab(calibration, request(direction=1))
    plan = plan_slab(
        calibration,
        request(
            traversal=traversal,
            sweep_order=order,
            direction=direction,
            view_groups=(("right", "left"),),
        ),
    )
    independent = dict(zip(identities(baseline), baseline.sweeps))
    groups = plan_sweep_groups(plan)
    assert len(groups) * 2 == len(plan.sweeps)
    assert sorted(index for group in groups for index in group) == list(
        range(len(plan.sweeps))
    )
    assert all(
        tuple(plan.sweeps[index].view.view_id for index in group) == ("right", "left")
        for group in groups
    )
    for group in groups:
        members = tuple(plan.sweeps[index] for index in group)
        trajectories = {
            (
                member.fast_start_um,
                member.fast_end_um,
                member.signed_step_um,
                member.frame_count,
                member.approach_um,
                member.departure_um,
                member.speed_um_s,
                member.height_um,
                member.slow_um,
                member.focus_um,
            )
            for member in members
        }
        assert len(trajectories) == 1
        for member in members:
            original = independent[
                (
                    member.height_index,
                    member.row_index,
                    member.channel,
                    member.view.view_id,
                )
            ]
            assert member.view == original.view
            assert member.frame_count >= original.frame_count
            assert member.valid_frame_start == 2
            assert member.valid_frame_stop == member.frame_count - 2
            low, high = sorted((member.fast_start_um, member.fast_end_um))
            assert low <= original.fast_start_um + 1e-12
            assert high >= original.fast_end_um - 1e-12
            # World origin changes exactly by the extra mechanical fast travel;
            # each view's own center is retained, not copied from the first camera.
            expected = np.asarray(original.origin_um) + np.asarray(
                original.fast_direction
            ) * (member.fast_start_um - original.fast_start_um)
            np.testing.assert_allclose(member.origin_um, expected, atol=1e-12)
    assert_requested_grid_covered(plan)


def test_grouping_remains_explicit_with_an_ungrouped_third_view() -> None:
    calibration = multiview_calibration()
    calibration = replace(
        calibration,
        views=(*calibration.views, replace(calibration.views[0], view_id="solo")),
    )
    plan = plan_slab(
        calibration,
        request(view_groups=(("right", "left"),), sweep_order="row_channel_view"),
    )
    groups = plan_sweep_groups(plan)
    assert {len(group) for group in groups} == {1, 2}
    assert all(
        plan.sweeps[group[0]].view.view_id == "solo"
        for group in groups
        if len(group) == 1
    )
    assert len({index for group in groups for index in group}) == len(plan.sweeps)
    launches = sum(plan.sweeps[group[0]].frame_count for group in groups)
    assert plan.imaging_seconds == pytest.approx(launches / plan.sampling.frame_rate_hz)
    assert plan.total_frames == sum(sweep.frame_count for sweep in plan.sweeps)
    assert plan.total_frames > launches
    assert plan.total_bytes == sum(
        sweep.frame_count
        * sweep.view.shape[0]
        * sweep.view.shape[1]
        * sweep.view.bytes_per_pixel
        for sweep in plan.sweeps
    )


def test_expanding_common_lattice_rechecks_travel_limits() -> None:
    calibration = make_calibration()
    calibration = replace(
        calibration,
        axes=(replace(calibration.axes[0], limits_um=(-1, 5.2)), *calibration.axes[1:]),
        views=(
            calibration.views[0],
            replace(calibration.views[0], view_id="right", center_um=(0.4, 0, 0)),
        ),
    )
    planned = make_request(
        bounds=Bounds3D((0, -1, -1), (4.2, 1, 1)), spacing_view="left"
    )
    separate = plan_slab(calibration, planned)
    assert max(s.fast_end_um for s in separate.sweeps) <= 5.2
    with pytest.raises(ValueError, match="stage limits"):
        plan_slab(calibration, replace(planned, view_groups=(("left", "right"),)))


@pytest.mark.parametrize(
    "field,value",
    [
        ("traversal", "zigzag"),
        ("traversal", True),
        ("sweep_order", "row"),
        ("sweep_order", None),
        ("view_groups", (("left",),)),
        ("view_groups", (("left", "left"),)),
        ("view_groups", (("left", "right"), ("right", "solo"))),
        ("view_groups", (("left", ""),)),
        ("view_groups", (("left", True),)),
    ],
)
def test_invalid_schedule_requests_are_rejected(field: str, value: Any) -> None:
    with pytest.raises(ValueError):
        make_request(**{field: value})


@pytest.mark.parametrize("value", ["left,right", ("left", "right")])
def test_group_strings_are_not_interpreted_as_view_sequences(value: Any) -> None:
    with pytest.raises(TypeError):
        make_request(view_groups=value)


def test_groups_require_selected_calibrated_views() -> None:
    with pytest.raises(ValueError, match="selected"):
        make_request(view_ids=("left",), view_groups=(("left", "right"),))
    with pytest.raises(ValueError, match="calibrated"):
        plan_slab(make_calibration(), make_request(view_groups=(("left", "right"),)))


def test_mutable_group_inputs_are_copied_and_plan_groups_are_complete() -> None:
    supplied = [["left", "right"]]
    planned = request(view_groups=cast(Any, supplied))
    supplied[0][0] = "changed"
    assert planned.view_groups == (("left", "right"),)
    plan = plan_slab(multiview_calibration(), planned)
    with pytest.raises(ValueError, match="missing a view"):
        plan_sweep_groups(replace(plan, sweeps=plan.sweeps[1:]))
    with pytest.raises(ValueError, match="duplicate"):
        plan_sweep_groups(replace(plan, sweeps=(*plan.sweeps, plan.sweeps[0])))


@pytest.mark.parametrize("function", [reverse_sweep, plan_sweep_groups])
def test_schedule_helpers_require_their_declared_plan_type(function: Any) -> None:
    with pytest.raises(TypeError):
        function(None)
