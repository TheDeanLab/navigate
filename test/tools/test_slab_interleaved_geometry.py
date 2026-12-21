# Copyright (c) 2021-2026 The University of Texas Southwestern Medical Center.
# All rights reserved. See LICENSE.md for license terms.

"""Encoder-relative coverage and signed, per-camera optical placement."""

from dataclasses import replace
from itertools import product

import numpy as np
import pytest

from navigate.tools.slab_calibration import ViewCalibration
from navigate.tools.slab_geometry import (
    Bounds3D,
    plan_slab,
    plan_sweep_groups,
    resolve_sampling,
)
from navigate.tools.slab_reconstruction import (
    ReconstructionCalibration,
    SweepTiming,
    SweepTransform,
)
from test.tools.test_slab_geometry import make_calibration, make_request


@pytest.mark.parametrize("direction", [-1, 1])
def test_encoder_lattice_reserves_delayed_integration_and_checks_travel(direction):
    calibration = make_calibration()
    request = make_request(direction=direction)
    timing = SweepTiming(
        1_000_000, trigger_delay_ns=1_800_000, trigger_latency_ns=200_000
    )
    plan = plan_slab(calibration, request, view_timings={"left": timing})
    sweep = plan.sweeps[0]
    # At 100 µm/s, shift the trigger 0.25 µm earlier in the direction of
    # travel to cover the requested edge, then travel through the final 0.05 µm.
    start, end = (0, 4) if direction == 1 else (4, 0)
    assert sweep.frame_count == 5
    assert sweep.fast_start_um == pytest.approx(start - direction * 0.25)
    assert sweep.fast_end_um == pytest.approx(end - direction * 0.25)
    assert sweep.departure_um == pytest.approx(end + direction * 0.05)
    transform = SweepTransform(sweep, ReconstructionCalibration(timing))
    assert transform.map_points((0, 3.5, 4.5)) == pytest.approx((start, 0, 0))
    assert transform.map_points((4, 3.5, 4.5)) == pytest.approx((end, 0, 0))
    # All encoder edges are legal. Only the end of integration crosses the limit.
    limits = (-1, 4) if direction == 1 else (0, 5)
    fast = replace(calibration.axes[0], limits_um=limits)
    limited = replace(calibration, axes=(fast, *calibration.axes[1:]))
    with pytest.raises(ValueError, match="translation stage limits"):
        plan_slab(limited, request, view_timings={"left": timing})


def test_fractional_phase_unions_coverage_before_rounding_to_encoder_edges():
    original = make_calibration()
    a = original.views[0]
    b = replace(a, view_id="right")
    fast = replace(original.axes[0], limits_um=(-1, 5.1))
    calibration = replace(original, views=(a, b), axes=(fast, *original.axes[1:]))
    request = make_request(
        bounds=Bounds3D((0, -4, -3), (4.2, 4, 3)),
        spacing_mode="mechanical",
        view_groups=(("left", "right"),),
    )
    timings = {
        "left": SweepTiming(1_000_000),
        "right": SweepTiming(1_000_000, trigger_delay_ns=5_000_000),
    }
    # The union [-0.55, 4.15] needs six encoder edges. Rounding each interval
    # first would require seven, pushing departure beyond the travel limit.
    plan = plan_slab(calibration, request, view_timings=timings)
    for sweep in plan.sweeps:
        assert sweep.frame_count == 6
        assert sweep.fast_start_um == pytest.approx(-0.55)
        assert sweep.fast_end_um == pytest.approx(4.45)
        assert sweep.departure_um == pytest.approx(5.05)


def test_grouped_rows_bound_interior_extrema_even_when_mean_shear_cancels():
    original = make_calibration()
    view = replace(original.views[0], row_vector_um=(-0.1, 0, 1))
    calibration = replace(original, views=(view,))
    timing = SweepTiming(
        1_000_000, row_interval_ns=2_000_000, row_group_size=2, row_model="grouped"
    )
    # On average motion cancels the optical shear. Both Z boundaries land
    # at group centers, hiding the ±0.05 µm extrema at the interior rows.
    sweep = plan_slab(
        calibration,
        make_request(spacing_mode="mechanical"),
        view_timings={"left": timing},
    ).sweeps[0]
    assert sweep.fast_start_um == pytest.approx(-0.4)
    assert sweep.frame_count == 6
    exact = SweepTransform(sweep, ReconstructionCalibration(timing))
    boundary = list(product((0, 4), (0,), np.linspace(-3, 3, 61)))
    k = exact.inverse_points(boundary)[:, 0]
    assert (k.min(), k.max()) == pytest.approx((0, 4.1))


@pytest.mark.parametrize("direction", [-1, 1])
def test_two_distinct_oblique_views_share_motion_and_retain_timed_coverage(direction):
    # Different pitches, opposite shear, mirrored column direction, independent
    # optical centers, opposite sensor readout, and one common positive encoder.
    a = ViewCalibration("left", (0, 1, 0), (-0.5, 0, 0.5), (10, 12), crop_pixels=(1, 1))
    b = ViewCalibration(
        "right", (0, -0.8, 0), (0.4, 0, 0.6), (10, 14), (0.2, 0.1, 0.1), (1, 1)
    )
    calibration = replace(make_calibration(), views=(a, b))
    request = make_request(
        bounds=Bounds3D((0, -7, -3), (4, 7, 3)),
        spacing_um=1.49,
        spacing_mode="mechanical",
        frame_rate_hz=37.5,
        direction=direction,
        traversal="serpentine",
        padding_frames=1,
        overscan_um=2,
        view_groups=(("left", "right"),),
    )
    first = SweepTiming(
        1_000_000,
        trigger_latency_ns=28_800,
        trigger_delay_ns=10_000,
        row_model="linear",
        row_interval_ns=3_600,
    )
    second = replace(first, trigger_delay_ns=13_343_333, row_direction=-1)
    schedule = {"right": second, "left": first}
    plan = plan_slab(calibration, request, view_timings=schedule)
    schedule.clear()
    assert plan.view_timings == (("left", first), ("right", second))
    assert plan.sampling == resolve_sampling(calibration, request)
    assert plan.sampling.speed_um_s == pytest.approx(52.5)
    assert (len(plan.slow_positions_um), len(plan.height_positions_um)) == (2, 2)
    assert len(plan_sweep_groups(plan)) == 4
    for i, j in plan_sweep_groups(plan):
        left, right = plan.sweeps[i], plan.sweeps[j]
        sign = direction if left.row_index == 0 else -direction
        velocity = sign * 52.5
        assert left.frame_count == right.frame_count
        assert left.fast_start_um == right.fast_start_um
        assert left.fast_end_um == right.fast_end_um
        assert left.departure_um == right.departure_um
        assert left.departure_um == pytest.approx(
            left.fast_end_um + sign * 2 + velocity * 14_404_533e-9
        )
        centers = []
        for sweep, timing in ((left, first), (right, second)):
            view = sweep.view
            transform = SweepTransform(sweep, ReconstructionCalibration(timing))
            center = (2, 4.5, (view.shape[1] - 1) / 2)
            centers.append(transform.map_points(center) - np.asarray(view.center_um))
            affine = np.asarray(transform.affine_xyz_from_zyx)
            np.testing.assert_allclose(affine[:3, 0], (sign * 1.4, 0, 0))
            np.testing.assert_allclose(
                affine[:3, 1],
                np.asarray(view.row_vector_um)
                + (velocity * 3_600e-9 * timing.row_direction, 0, 0),
            )
            np.testing.assert_allclose(affine[:3, 2], view.column_vector_um)
            # Sample the full assigned specimen cell, including edges of
            # retained pixels. No frame padding can be used to claim coverage.
            cell = sweep.coverage_bounds
            samples = list(
                product(*(np.linspace(x, y, 7) for x, y in zip(cell.lower, cell.upper)))
            )
            world = np.asarray(samples) + plan.role_origin_um
            indices = transform.inverse_points(world)
            assert np.all(
                indices >= np.asarray(transform.valid_start_zyx) - (0, 0.5, 0.5) - 1e-9
            )
            assert np.all(
                indices <= np.asarray(transform.valid_stop_zyx) - (1, 0.5, 0.5) + 1e-9
            )
            np.testing.assert_allclose(transform.map_points(indices), world, atol=1e-10)
        np.testing.assert_allclose(
            centers[1] - centers[0], (velocity * 13_333_333e-9, 0, 0), atol=1e-10
        )


@pytest.mark.parametrize("readout,flip", tuple(product((-1, 1), (False, True))))
@pytest.mark.parametrize("group,interval", ((2, 7200), (3, 7201)))
def test_centered_affine_preserves_phase_and_bounds_grouped_error(
    readout, flip, group, interval
):
    timing = SweepTiming(
        1_000_000,
        trigger_delay_ns=4_500_000,
        trigger_latency_ns=40_000,
        row_model="grouped",
        row_group_size=group,
        row_interval_ns=interval,
        row_direction=readout,
    )
    assert timing.exposure_end_ns(8) == 5_540_000 + (7 // group) * interval
    assert SweepTiming.from_dict(timing.to_dict()) == timing
    approx = timing.linearized()
    assert timing.row_model == "grouped"
    assert approx.linearized() is approx
    assert SweepTiming.from_dict(approx.to_dict()) == approx
    assert approx.linearization_error_ns == pytest.approx(
        interval * (group - 1) / (2 * group)
    )
    sweep = plan_slab(
        make_calibration(), make_request(direction=-1), view_timings={"left": timing}
    ).sweeps[0]
    exact = SweepTransform(sweep, ReconstructionCalibration(timing, flip_rows=flip))
    preview = SweepTransform(sweep, ReconstructionCalibration(approx, flip_rows=flip))
    assert exact.affine_xyz_from_zyx is None
    assert preview.affine_xyz_from_zyx is not None
    assert (
        preview.to_dict()["grouped_row_interpolation"] == "affine_through_group_centers"
    )
    grid = list(product((1, 4), np.linspace(0, 7, 71), (0, 9)))
    true_points = exact.map_points(grid)
    affine_points = preview.map_points(grid)
    error_um = np.max(np.abs(true_points - affine_points), axis=0)
    assert error_um == pytest.approx((timing.linearization_error_ns * 1e-7, 0, 0))
    np.testing.assert_allclose(exact.inverse_points(true_points), grid, atol=1e-10)
    np.testing.assert_allclose(preview.inverse_points(affine_points), grid, atol=1e-10)
    with pytest.raises(ValueError, match="exact sensor timing"):
        plan_slab(make_calibration(), make_request(), view_timings={"left": approx})


def test_timing_requires_complete_selected_views_and_a_full_integration_period():
    calibration = make_calibration()
    request = make_request()
    legacy = SweepTiming(1_000_000)
    assert legacy.linearized() is legacy
    assert "trigger_delay_ns" not in legacy.to_dict()
    assert SweepTiming.from_dict(legacy.to_dict()) == legacy
    assert plan_slab(calibration, request).view_timings == ()
    for invalid in ({}, {"right": legacy}, {"left": legacy, "right": legacy}):
        with pytest.raises(ValueError, match="every selected view"):
            plan_slab(calibration, request, view_timings=invalid)
    with pytest.raises(ValueError, match="trigger_delay_ns"):
        replace(legacy, trigger_delay_ns=-100)
    # The first exposure fits easily, the last row overruns by just one ns.
    late = replace(
        legacy,
        trigger_delay_ns=2_000_001,
        row_model="linear",
        row_interval_ns=1_000_000,
    )
    with pytest.raises(ValueError, match="encoder period"):
        plan_slab(calibration, request, view_timings={"left": late})
