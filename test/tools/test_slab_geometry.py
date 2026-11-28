"""Independent sampling and coverage contracts for continuous slab planning."""

from dataclasses import FrozenInstanceError, replace
from itertools import product
from math import cos, pi, sin, sqrt

import numpy as np
import pytest

from navigate.tools.slab_calibration import (
    AxisCalibration,
    AxisRoles,
    SlabCalibration,
    ViewCalibration,
)
from navigate.tools.slab_geometry import (
    Bounds3D,
    SlabRequest,
    height_positions,
    plan_slab,
)


def make_calibration(*, tilt=0.0, rotation=0.0, encoder_step=0.1, crop=(0, 0)):
    """Use distinct role names and an independently constructed camera basis."""
    columns = (0.0, cos(rotation), sin(rotation))
    rows = (
        sin(tilt),
        -cos(tilt) * sin(rotation),
        cos(tilt) * cos(rotation),
    )
    return SlabCalibration(
        calibration_id="bead-calibration-1",
        axes=(
            AxisCalibration("translation", (1, 0, 0), (-1000, 1000)),
            AxisCalibration("cross_strip", (0, 1, 0), (-1000, 1000)),
            AxisCalibration("depth", (0, 0, 1), (-1000, 1000)),
            AxisCalibration("objective", (0, 0, 1), (-1000, 1000), reference_um=7),
        ),
        roles=AxisRoles("translation", "cross_strip", "depth", "objective"),
        views=(ViewCalibration("left", columns, rows, (8, 10), crop_pixels=crop),),
        encoder_step_um=encoder_step,
    )


def make_request(**changes):
    request = SlabRequest(
        bounds=Bounds3D((0, -4, -3), (4, 4, 3)),
        spacing_um=1,
        frame_rate_hz=100,
    )
    return replace(request, **changes)


def assert_requested_grid_covered(plan, samples=7):
    """Check world points without reusing the planner's tiling calculation."""
    coordinates = [
        np.linspace(low, high, samples)
        for low, high in zip(plan.request.bounds.lower, plan.request.bounds.upper)
    ]
    for view_id in {sweep.view.view_id for sweep in plan.sweeps}:
        footprints = [
            sweep.footprint for sweep in plan.sweeps if sweep.view.view_id == view_id
        ]
        for point in product(*coordinates):
            assert any(footprint.contains(point) for footprint in footprints), (
                view_id,
                point,
            )


def test_aligned_volume_has_explicit_inclusive_endpoints_and_estimates():
    plan = plan_slab(make_calibration(), make_request())
    assert len(plan.sweeps) == 1
    sweep = plan.sweeps[0]
    assert (sweep.fast_start_um, sweep.fast_end_um, sweep.frame_count) == (0, 4, 5)
    assert [sweep.frame_position(i) for i in range(5)] == [0, 1, 2, 3, 4]
    assert (sweep.valid_frame_start, sweep.valid_frame_stop) == (0, 5)
    assert sweep.focus_um == 7
    assert plan.total_frames == 5
    assert plan.total_bytes == 5 * 8 * 10 * 2
    assert plan.imaging_seconds == pytest.approx(5 / 100)
    assert plan.sampling.speed_um_s == 100
    assert_requested_grid_covered(plan)


@pytest.mark.parametrize("tilt", [pi / 6, pi / 4, pi / 3])
def test_normal_spacing_projects_through_measured_view_angle(tilt):
    plan = plan_slab(make_calibration(tilt=tilt), make_request(timing_mode="cyclic"))
    expected_mechanical = 1 / cos(tilt)
    assert plan.sampling.mechanical_spacing_um == pytest.approx(expected_mechanical)
    assert dict(plan.sampling.normal_spacings_um).get("left") == pytest.approx(1)
    assert plan.sampling.speed_um_s == pytest.approx(100 * expected_mechanical)
    assert plan.sampling.encoder_divider is None
    assert_requested_grid_covered(plan)


def test_mechanical_spacing_is_not_optical_normal_spacing():
    plan = plan_slab(
        make_calibration(tilt=pi / 3),
        make_request(spacing_mode="mechanical"),
    )
    assert plan.sampling.mechanical_spacing_um == 1
    assert dict(plan.sampling.normal_spacings_um).get("left") == pytest.approx(0.5)


def test_encoder_quantization_never_coarsens_requested_sampling():
    plan = plan_slab(make_calibration(), make_request(spacing_um=0.26))
    assert plan.sampling.encoder_divider == 2
    assert plan.sampling.mechanical_spacing_um == pytest.approx(0.2)
    assert plan.sampling.speed_um_s == pytest.approx(20)
    assert plan.sweeps[0].frame_count == 21
    assert plan.sweeps[0].fast_end_um == pytest.approx(4)


def test_cyclic_sampling_does_not_round_to_encoder_resolution():
    plan = plan_slab(
        make_calibration(encoder_step=None),
        make_request(spacing_um=0.26, timing_mode="cyclic"),
    )
    assert plan.sampling.mechanical_spacing_um == 0.26
    assert plan.sampling.encoder_divider is None
    assert plan.sweeps[0].frame_count == 17
    assert plan.sweeps[0].fast_end_um == pytest.approx(4.16)


@pytest.mark.parametrize("spacing", [0.01, 0.09, 7000])
def test_encoder_divider_outside_supported_range_is_rejected(spacing):
    with pytest.raises(ValueError):
        plan_slab(make_calibration(), make_request(spacing_um=spacing))


def test_encoder_mode_requires_calibrated_encoder_scale():
    with pytest.raises(ValueError):
        plan_slab(make_calibration(encoder_step=None), make_request())


@pytest.mark.parametrize("direction", [1, -1])
def test_padding_and_overscan_are_distinct_from_valid_image_extent(direction):
    plan = plan_slab(
        make_calibration(),
        make_request(direction=direction, padding_frames=2, overscan_um=3),
    )
    sweep = plan.sweeps[0]
    assert sweep.frame_count == 9
    assert (sweep.valid_frame_start, sweep.valid_frame_stop) == (2, 7)
    expected = list(range(-2, 7))
    if direction < 0:
        expected.reverse()
    assert [sweep.frame_position(i) for i in range(9)] == expected
    assert sweep.approach_um == expected[0] - direction * 3
    assert sweep.departure_um == expected[-1] + direction * 3
    assert_requested_grid_covered(plan)


@pytest.mark.parametrize("direction", [1, -1])
def test_nonintegral_extent_is_covered_without_an_extra_floating_point_frame(direction):
    request = make_request(
        bounds=Bounds3D((0, -1, -1), (0.3, 1, 1)),
        spacing_um=0.1,
        direction=direction,
    )
    sweep = plan_slab(make_calibration(), request).sweeps[0]
    assert sweep.frame_count == 4
    assert sorted(sweep.frame_position(i) for i in range(4)) == pytest.approx(
        [0, 0.1, 0.2, 0.3]
    )


def test_oblique_scan_extends_fast_travel_for_both_height_corners():
    plan = plan_slab(
        make_calibration(tilt=pi / 4),
        make_request(
            bounds=Bounds3D((0, -1, -1), (4, 1, 1)),
            spacing_mode="mechanical",
        ),
    )
    sweep = plan.sweeps[0]
    assert sweep.fast_start_um == pytest.approx(-1)
    assert sweep.fast_end_um == pytest.approx(5)
    assert_requested_grid_covered(plan)


def test_rotated_camera_does_not_mistake_bounding_box_overlap_for_coverage():
    calibration = make_calibration(rotation=pi / 4)
    calibration = replace(
        calibration, views=(replace(calibration.views[0], shape=(10, 10)),)
    )
    # The 10x10 rotated image has a 14.14x14.14 bounding box, but does not
    # contain (+5,+5): its camera column coordinate would be 7.07 > 5.
    plan = plan_slab(
        calibration,
        make_request(bounds=Bounds3D((0, -5, -5), (4, 5, 5))),
    )
    assert plan.usable_width_um <= 10 / sqrt(2) + 1e-10
    assert plan.usable_height_um <= 10 / sqrt(2) + 1e-10
    assert len(plan.slow_positions_um) > 1
    assert len(plan.height_positions_um) > 1
    assert_requested_grid_covered(plan, samples=11)


def test_crop_reduces_usable_coverage_and_increases_required_tiles():
    request = make_request(bounds=Bounds3D((0, -4, -3), (4, 4, 3)))
    uncropped = plan_slab(make_calibration(), request)
    cropped = plan_slab(make_calibration(crop=(2, 2)), request)
    assert cropped.usable_width_um == pytest.approx(6)
    assert cropped.usable_height_um == pytest.approx(4)
    assert len(cropped.sweeps) > len(uncropped.sweeps)
    assert_requested_grid_covered(cropped)


def test_common_rotated_fields_reject_overlapping_boxes_with_disjoint_polygons():
    calibration = make_calibration(rotation=pi / 4)
    first = replace(calibration.views[0], shape=(10, 10))
    second = replace(first, view_id="right", center_um=(0, 8, 8))
    # Both projected bounding boxes intersect in [0.93, 7.07] on slow/height,
    # but the diamonds are separated: center L1 distance 16 > 2 * sqrt(50).
    with pytest.raises(ValueError, match="common"):
        plan_slab(
            replace(calibration, views=(first, second)),
            make_request(spacing_view="left"),
        )


def test_differently_rotated_view_intersection_covers_each_selected_view():
    calibration = make_calibration(rotation=pi / 4)
    second = ViewCalibration(
        "right", (0, 1, 0), (0, 0, 1), (8, 10), center_um=(0, 6, 0)
    )
    plan = plan_slab(
        replace(calibration, views=(*calibration.views, second)),
        make_request(spacing_view="left"),
    )
    assert 1 < plan.role_origin_um[1] < 7
    assert_requested_grid_covered(plan)


def test_axis_permutation_sign_and_nonzero_references_preserve_world_landmarks():
    calibration = make_calibration()
    calibration = replace(
        calibration,
        axes=(
            AxisCalibration("translation", (0, -1, 0), (-1000, 1000), 100),
            AxisCalibration("cross_strip", (0, 0, 1), (-1000, 1000), 200),
            AxisCalibration("depth", (1, 0, 0), (-1000, 1000), 300),
            calibration.axes[3],
        ),
        views=(ViewCalibration("left", (0, 0, 1), (1, 0, 0), (8, 10)),),
    )
    plan = plan_slab(
        calibration,
        make_request(bounds=Bounds3D((-1, -4, -1), (1, 0, 1))),
    )
    sweep = plan.sweeps[0]
    assert (sweep.fast_start_um, sweep.fast_end_um) == (100, 104)
    assert (sweep.slow_um, sweep.height_um) == (200, 300)
    assert sweep.image_center(2) == pytest.approx((0, -2, 0))
    assert sweep.image_point(2, 0, 0) == pytest.approx((-3.5, -2, -4.5))
    assert_requested_grid_covered(plan)


def test_each_view_has_its_own_origin_normal_spacing_and_full_coverage():
    calibration = make_calibration()
    right = ViewCalibration(
        "right",
        (0, 1, 0),
        (-sqrt(3) / 2, 0, 0.5),
        (8, 10),
        center_um=(0.5, 0, 0.25),
        bytes_per_pixel=1,
    )
    calibration = replace(calibration, views=(*calibration.views, right))
    plan = plan_slab(
        calibration,
        make_request(spacing_view="left", channels=("green", "red")),
    )
    assert {sweep.view.view_id for sweep in plan.sweeps} == {"left", "right"}
    assert dict(plan.sampling.normal_spacings_um) == pytest.approx(
        {"left": 1, "right": 0.5}
    )
    assert plan.total_bytes == sum(
        sweep.frame_count * 8 * 10 * sweep.view.bytes_per_pixel for sweep in plan.sweeps
    )
    assert_requested_grid_covered(plan)
    right_only = plan_slab(
        calibration, make_request(view_ids=("right",), spacing_view="right")
    )
    assert {sweep.view.view_id for sweep in right_only.sweeps} == {"right"}


def test_fast_motion_parallel_to_detection_plane_cannot_sample_a_volume():
    calibration = make_calibration()
    calibration = replace(
        calibration,
        views=(ViewCalibration("left", (0, 1, 0), (1, 0, 0), (8, 10)),),
    )
    with pytest.raises(ValueError):
        plan_slab(calibration, make_request(spacing_mode="mechanical"))


@pytest.mark.parametrize("column_sign,row_sign", tuple(product((-1, 1), repeat=2)))
def test_native_sensor_flips_preserve_coverage(column_sign, row_sign):
    calibration = make_calibration()
    calibration = replace(
        calibration,
        views=(
            ViewCalibration("left", (0, column_sign, 0), (0, 0, row_sign), (8, 10)),
        ),
    )
    plan = plan_slab(calibration, make_request())
    assert plan.sweeps[0].image_point(0, 0, 0) == pytest.approx(
        (0, -4.5 * column_sign, -3.5 * row_sign)
    )
    assert_requested_grid_covered(plan)


def test_nonorthogonal_stage_roles_still_cover_the_requested_specimen_box():
    calibration = make_calibration()
    calibration = replace(
        calibration,
        axes=(
            calibration.axes[0],
            replace(calibration.axes[1], direction=(1 / sqrt(2), 1 / sqrt(2), 0)),
            *calibration.axes[2:],
        ),
    )
    plan = plan_slab(calibration, make_request())
    assert plan.role_bounds.lower == pytest.approx((-4, -4 * sqrt(2), -3))
    assert plan.role_bounds.upper == pytest.approx((8, 4 * sqrt(2), 3))
    assert_requested_grid_covered(plan)


def test_multiple_normal_views_require_an_explicit_spacing_reference():
    calibration = make_calibration()
    calibration = replace(
        calibration,
        views=(*calibration.views, replace(calibration.views[0], view_id="right")),
    )
    with pytest.raises(ValueError, match="spacing_view"):
        plan_slab(calibration, make_request())


def test_common_coverage_rejects_disjoint_selected_view_fields():
    calibration = make_calibration()
    calibration = replace(
        calibration,
        views=(
            calibration.views[0],
            replace(calibration.views[0], view_id="right", center_um=(0, 11, 0)),
        ),
    )
    with pytest.raises(ValueError):
        plan_slab(calibration, make_request(spacing_view="left"))


def test_partial_view_overlap_does_not_require_either_image_center_to_overlap():
    calibration = make_calibration()
    calibration = replace(
        calibration,
        views=(
            calibration.views[0],
            replace(calibration.views[0], view_id="right", center_um=(0, 8, 0)),
        ),
    )
    # Native slow fields [-5,5] and [3,13] overlap only on [3,5]. Neither
    # camera's image center lies inside the other camera's field.
    plan = plan_slab(
        calibration,
        make_request(bounds=Bounds3D((0, 3, -3), (4, 5, 3)), spacing_view="left"),
    )
    assert plan.usable_width_um == pytest.approx(2)
    assert plan.usable_height_um == pytest.approx(8)
    assert plan.role_origin_um == pytest.approx((0, 4, 0))
    assert plan.slow_positions_um == pytest.approx((0,))
    assert len(plan.sweeps) == 2
    assert_requested_grid_covered(plan)


@pytest.mark.parametrize("multiple_views", [False, True])
@pytest.mark.parametrize("direction", [-1, 1])
def test_translating_world_coordinates_preserves_the_physical_acquisition(
    multiple_views, direction
):
    calibration = make_calibration(tilt=pi / 6, rotation=pi / 7)
    if multiple_views:
        calibration = replace(
            calibration,
            views=(
                calibration.views[0],
                replace(
                    calibration.views[0],
                    view_id="right",
                    center_um=(0.5, 0.25, -0.5),
                ),
            ),
        )
    request = make_request(
        bounds=Bounds3D((-3, -6, -5), (7, 6, 5)),
        spacing_view="left",
        direction=direction,
        padding_frames=2,
        overscan_um=3,
    )
    original = plan_slab(calibration, request)
    offset = np.asarray((17.0, -23.0, 31.0))
    translated_calibration = replace(
        calibration,
        views=tuple(
            replace(view, center_um=tuple(np.asarray(view.center_um) + offset))
            for view in calibration.views
        ),
    )
    translated_request = replace(
        request,
        bounds=Bounds3D(
            tuple(np.asarray(request.bounds.lower) + offset),
            tuple(np.asarray(request.bounds.upper) + offset),
        ),
    )
    translated = plan_slab(translated_calibration, translated_request)
    assert len(translated.sweeps) == len(original.sweeps)
    assert translated.role_origin_um == pytest.approx(
        np.asarray(original.role_origin_um) + offset
    )
    assert translated.role_bounds.lower == pytest.approx(original.role_bounds.lower)
    assert translated.role_bounds.upper == pytest.approx(original.role_bounds.upper)
    for old, new in zip(original.sweeps, translated.sweeps):
        assert new.frame_count == old.frame_count
        assert (
            new.fast_start_um,
            new.fast_end_um,
            new.slow_um,
            new.height_um,
            new.focus_um,
            new.approach_um,
            new.departure_um,
        ) == pytest.approx(
            (
                old.fast_start_um,
                old.fast_end_um,
                old.slow_um,
                old.height_um,
                old.focus_um,
                old.approach_um,
                old.departure_um,
            )
        )
        for frame in (0, old.frame_count - 1):
            assert new.image_center(frame) == pytest.approx(
                np.asarray(old.image_center(frame)) + offset
            )
    assert_requested_grid_covered(translated)


def test_rows_heights_and_channels_are_independently_indexed():
    plan = plan_slab(
        make_calibration(),
        make_request(
            bounds=Bounds3D((0, -12, -6), (4, 12, 6)),
            channels=("green", "red"),
            height_positions_um=(-2, 2),
            focus_positions_um=(12, 15),
        ),
    )
    expected = set(
        product(range(2), range(len(plan.slow_positions_um)), ("green", "red"))
    )
    assert {(s.height_index, s.row_index, s.channel) for s in plan.sweeps} == expected
    for sweep in plan.sweeps:
        assert sweep.height_um == (-2, 2)[sweep.height_index]
        assert sweep.focus_um == (12, 15)[sweep.height_index]
    assert_requested_grid_covered(plan)


@pytest.mark.parametrize(
    "heights,overlap",
    [((-5, 5), 0), ((-3, 3), 0.5), ((-2, 2, 100), 0.1)],
)
def test_explicit_heights_reject_gaps_insufficient_overlap_and_unused_bands(
    heights, overlap
):
    with pytest.raises(ValueError):
        plan_slab(
            make_calibration(),
            make_request(
                bounds=Bounds3D((0, -1, -6), (4, 1, 6)),
                height_positions_um=heights,
                height_overlap=overlap,
            ),
        )


@pytest.mark.parametrize("focus", [(), (9,), (11, 12)])
def test_focus_is_separate_from_height_and_can_be_fixed_or_per_height(focus):
    plan = plan_slab(
        make_calibration(),
        make_request(
            bounds=Bounds3D((0, -1, -6), (4, 1, 6)),
            height_positions_um=(-2, 2),
            focus_positions_um=focus,
        ),
    )
    expected = (7, 7) if not focus else (focus * 2 if len(focus) == 1 else focus)
    assert tuple(s.focus_um for s in plan.sweeps) == expected
    assert tuple(s.height_um for s in plan.sweeps) == (-2, 2)


def test_explicit_descending_heights_preserve_user_acquisition_order():
    plan = plan_slab(
        make_calibration(),
        make_request(
            bounds=Bounds3D((0, -1, -6), (4, 1, 6)),
            height_positions_um=(2, -2),
            focus_positions_um=(11, 12),
        ),
    )
    assert tuple(s.height_um for s in plan.sweeps) == (2, -2)
    assert tuple(s.focus_um for s in plan.sweeps) == (11, 12)
    assert_requested_grid_covered(plan)


@pytest.mark.parametrize("extra", [{"padding_frames": 1}, {"overscan_um": 0.1}])
def test_limits_include_padding_and_nonimaging_overscan(extra):
    calibration = make_calibration()
    calibration = replace(
        calibration,
        axes=(replace(calibration.axes[0], limits_um=(0, 4)), *calibration.axes[1:]),
    )
    plan_slab(calibration, make_request())
    with pytest.raises(ValueError):
        plan_slab(calibration, make_request(**extra))


@pytest.mark.parametrize("index", [-1, 5])
def test_frame_lookup_rejects_indices_outside_the_planned_acquisition(index):
    sweep = plan_slab(make_calibration(), make_request()).sweeps[0]
    with pytest.raises((IndexError, ValueError)):
        sweep.frame_position(index)


def test_plan_is_frozen_and_detached_from_mutable_request_inputs():
    heights = [-2, 2]
    channels = ["green"]
    request = make_request(
        bounds=Bounds3D((0, -1, -6), (4, 1, 6)),
        height_positions_um=heights,
        channels=channels,
    )
    plan = plan_slab(make_calibration(), request)
    heights.append(100)
    channels.append("red")
    assert plan.request.height_positions_um == (-2, 2)
    assert plan.request.channels == ("green",)
    assert len(plan.sweeps) == 2
    with pytest.raises(FrozenInstanceError):
        plan.sweeps[0].fast_start_um = 100
    with pytest.raises(FrozenInstanceError):
        plan.request.spacing_um = 2


@pytest.mark.parametrize(
    "changes",
    [
        {"spacing_um": 0},
        {"spacing_um": float("nan")},
        {"frame_rate_hz": 0},
        {"frame_rate_hz": float("inf")},
        {"spacing_mode": "z"},
        {"timing_mode": "software"},
        {"slow_overlap": 1},
        {"height_overlap": -0.1},
        {"direction": 0},
        {"padding_frames": -1},
        {"padding_frames": 0.5},
        {"overscan_um": -1},
        {"channels": ()},
        {"channels": "DAPI"},
        {"view_ids": "left"},
        {"height_positions_um": "123"},
        {"focus_positions_um": "123"},
        {"focus_positions_um": (1, 2, 3)},
    ],
)
def test_invalid_requests_fail_before_any_plan_is_returned(changes):
    with pytest.raises(ValueError):
        plan_slab(make_calibration(), make_request(**changes))


def test_unknown_selected_view_fails_before_planning():
    with pytest.raises(ValueError, match="missing"):
        plan_slab(make_calibration(), make_request(view_ids=("missing",)))


def test_plan_size_cap_rejects_an_unbounded_tile_expansion():
    with pytest.raises(ValueError):
        plan_slab(
            make_calibration(),
            make_request(bounds=Bounds3D((0, -20, -20), (4, 20, 20)), max_sweeps=2),
        )


@pytest.mark.parametrize(
    "start,end,step,expected",
    [
        (0, 3, 1, (0, 1, 2, 3)),
        (0, 3, 2, (0, 2, 3)),
        (3, 0, 2, (3, 1, 0)),
        (2, 2, 1, (2,)),
    ],
)
def test_height_range_includes_both_requested_endpoints(start, end, step, expected):
    assert height_positions(start, end, step) == expected


@pytest.mark.parametrize("step", [0, -1, float("nan"), float("inf")])
def test_height_range_rejects_invalid_step(step):
    with pytest.raises(ValueError):
        height_positions(0, 3, step)


def test_height_range_does_not_duplicate_a_floating_point_endpoint():
    assert height_positions(0, 0.3, 0.1) == pytest.approx((0, 0.1, 0.2, 0.3))


def test_tiny_positive_height_range_keeps_both_distinct_endpoints():
    assert height_positions(0, 1e-12, 1) == (0, 1e-12)


def test_tiny_positive_fast_extent_still_gets_two_bounding_planes():
    plan = plan_slab(
        make_calibration(),
        make_request(bounds=Bounds3D((0, -1, -1), (1e-12, 1, 1))),
    )
    assert plan.sweeps[0].frame_count == 2


@pytest.mark.parametrize(
    "spacing,rate,encoder_step,timing_mode",
    [
        (1e308, 1, 1e-308, "encoder"),
        (1e308, 10, None, "cyclic"),
        (10, 1e308, None, "cyclic"),
        (1e-200, 1e-200, None, "cyclic"),
    ],
)
def test_nonrepresentable_sampling_requests_raise_a_validation_error(
    spacing, rate, encoder_step, timing_mode
):
    with pytest.raises(ValueError):
        plan_slab(
            make_calibration(encoder_step=encoder_step),
            make_request(
                spacing_um=spacing, frame_rate_hz=rate, timing_mode=timing_mode
            ),
        )


def test_overflowing_height_range_raises_a_validation_error():
    with pytest.raises(ValueError):
        height_positions(0, 1e308, 1e-308)


def test_bounds_copy_lists_and_reject_nonfinite_or_reversed_coordinates():
    lower, upper = [0, -1, -2], [1, 2, 3]
    bounds = Bounds3D(lower, upper)
    lower[0] = 99
    upper.append(99)
    assert bounds.lower == (0, -1, -2)
    assert bounds.upper == (1, 2, 3)
    for lower, upper in [
        ((1, 0, 0), (0, 1, 1)),
        ((0, 0, 0), (1, float("nan"), 1)),
        ("012", "123"),
    ]:
        with pytest.raises(ValueError):
            Bounds3D(lower, upper)
