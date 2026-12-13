"""Sampling and overlap feedback uses frozen optical geometry without hardware."""

from dataclasses import asdict, replace
import json
from math import cos, hypot, radians, sin, sqrt
import pickle

import numpy as np
import pytest

from navigate.tools.slab_calibration import (
    AxisCalibration,
    AxisRoles,
    SlabCalibration,
    ViewCalibration,
)
from navigate.tools.slab_diagnostics import geometry_diagnostics, plan_diagnostics
from navigate.tools.slab_geometry import (
    Bounds3D,
    SlabGeometryError,
    SlabRequest,
    height_positions,
    plan_slab,
)


def calibration(angle=90.0, roll=0.0, crop=(0, 0)):
    """Construct pixel vectors independently of the optical-editor compiler."""
    angle, roll = radians(angle), radians(roll)
    base_row = np.array([cos(angle), 0, sin(angle)])
    base_column = np.array([0, 1, 0])
    column = 0.2337 * (cos(roll) * base_column + sin(roll) * base_row)
    row = 0.2337 * (-sin(roll) * base_column + cos(roll) * base_row)
    return SlabCalibration(
        "specimen-reference",
        axes=(
            AxisCalibration("x", (1, 0, 0), (-30000, -20000), -23868),
            AxisCalibration("y", (0, 1, 0), (-18000, -7000), -12763),
            AxisCalibration("z", (0, 0, 1), (-36008, -16408), -34808),
        ),
        roles=AxisRoles("x", "y", "z"),
        views=(
            ViewCalibration(
                "quest", tuple(column), tuple(row), (2304, 4096), crop_pixels=crop
            ),
        ),
        encoder_step_um=0.01,
    )


def request(**changes):
    """Use the frozen December 11 acquisition dimensions and requested pitch."""
    return replace(
        SlabRequest(
            Bounds3D((-840, -900, -700), (840, 900, 700)),
            spacing_um=1.4,
            frame_rate_hz=75,
            spacing_mode="mechanical",
        ),
        **changes,
    )


HISTORICAL_HEIGHTS = (-35499, -35125, -34750, -34375, -34000)


def test_historical_geometry_change_explains_small_height_overlap():
    intent = request(height_positions_um=HISTORICAL_HEIGHTS)
    old = plan_diagnostics(plan_slab(calibration(), intent))
    assert old["overlap"]["height"]["usable_extent_um"] == pytest.approx(538.4448)
    assert old["overlap"]["height"]["pairs"][0]["overlap_percent"] == pytest.approx(
        30.540697950839157
    )

    # The original positions remain unchanged when only optics are replaced.
    current = geometry_diagnostics(calibration(135), intent)
    height = current["overlap"]["height"]
    assert height["usable_extent_um"] == pytest.approx(380.7379693746343)
    assert height["max_step_um"] == pytest.approx(342.66417243717086)
    assert height["pairs"][0]["overlap_um"] == pytest.approx(6.7379693746343)
    assert height["pairs"][0]["overlap_percent"] == pytest.approx(1.7697130091074098)
    assert height["positions_um"] == list(HISTORICAL_HEIGHTS)
    assert height["sufficient"] is False
    with pytest.raises(SlabGeometryError) as error:
        plan_slab(calibration(135), intent)
    assert error.value.diagnostics == current
    for text in (
        "Explicit heights leave gaps or insufficient overlap",
        "374 µm step",
        "380.738 µm",
        "1.76971%",
        "at least 10%",
        "342.664 µm",
        "have not been changed",
    ):
        assert text in str(error.value)


def test_structured_error_survives_model_process_serialization():
    with pytest.raises(SlabGeometryError) as error:
        plan_slab(calibration(135), request(height_positions_um=HISTORICAL_HEIGHTS))
    restored = pickle.loads(pickle.dumps(error.value))
    assert isinstance(restored, ValueError)
    assert str(restored) == str(error.value)
    assert restored.diagnostics == error.value.diagnostics
    supplied = {"positions": [1, 2]}
    copied = SlabGeometryError("test", supplied)
    supplied["positions"].append(3)
    assert copied.diagnostics == {"positions": [1, 2]}


@pytest.mark.parametrize("angle", [-135, -45, 35, 45, 61.5, 90, 135])
@pytest.mark.parametrize("direction", [-1, 1])
def test_auto_overlap_and_spacing_use_the_selected_angle(angle, direction):
    cal = calibration(angle)
    intent = request(direction=direction)
    planned = plan_diagnostics(plan_slab(cal, intent))
    height = 2304 * 0.2337 * abs(sin(radians(angle)))
    assert planned["usable_footprint"]["height_um"] == pytest.approx(height)
    assert planned["sampling"]["normal_spacings_um"]["quest"] == pytest.approx(
        1.4 * abs(sin(radians(angle)))
    )
    for axis in ("slow", "height"):
        report = planned["overlap"][axis]
        assert report["sufficient"] is True
        assert report["minimum_percent"] >= 10 - 1e-9
        assert all(p["overlap_um"] > 0 for p in report["pairs"])


def test_plus135_auto_reports_achieved_minimum_not_exact_requested_percent():
    report = plan_diagnostics(plan_slab(calibration(135), request()))
    height = report["overlap"]["height"]
    assert height["position_count"] == 4
    assert height["pairs"][0]["step_um"] == pytest.approx(339.7540102084531)
    assert height["minimum_percent"] > height["requested_percent"]
    assert height["minimum_percent"] == pytest.approx(10.764350749396552)


def test_crop_uses_pixel_cell_support_not_outer_pixel_centers():
    cal = calibration(135, crop=(10, 20))
    report = geometry_diagnostics(cal, request())
    assert report["usable_footprint"]["height_um"] == pytest.approx(
        (2304 - 20) * 0.2337 / sqrt(2)
    )
    assert report["usable_footprint"]["slow_um"] == pytest.approx((4096 - 40) * 0.2337)
    assert "pixel-cell edges" in report["support_convention"]
    assert report["views"][0]["crop_pixels"] == [10, 20]


def test_rotated_square_does_not_claim_axis_aligned_bounding_box_coverage():
    cal = calibration(90, roll=45)
    view = replace(
        cal.views[0],
        shape=(10, 10),
        column_vector_um=tuple(np.asarray(cal.views[0].column_vector_um) / 0.2337),
        row_vector_um=tuple(np.asarray(cal.views[0].row_vector_um) / 0.2337),
    )
    report = geometry_diagnostics(replace(cal, views=(view,)), request())
    assert report["usable_footprint"]["slow_um"] == pytest.approx(10 / sqrt(2))
    assert report["usable_footprint"]["height_um"] == pytest.approx(10 / sqrt(2))


def test_multiple_views_report_individual_sampling_and_common_coverage():
    cal = calibration(135)
    second = replace(calibration(45).views[0], view_id="second", shape=(2000, 3000))
    cal = replace(cal, views=(*cal.views, second))
    report = geometry_diagnostics(cal, request())
    assert len(report["views"]) == 2
    assert set(report["sampling"]["normal_spacings_um"]) == {"quest", "second"}
    assert report["usable_footprint"]["slow_um"] == pytest.approx(3000 * 0.2337)
    assert report["usable_footprint"]["height_um"] == pytest.approx(
        2000 * 0.2337 / sqrt(2)
    )
    chosen = geometry_diagnostics(cal, request(view_ids=("second",)))
    assert [v["view_id"] for v in chosen["views"]] == ["second"]
    assert set(chosen["sampling"]["normal_spacings_um"]) == {"second"}


@pytest.mark.parametrize("roll", [-31, 0, 42])
def test_sampling_feedback_keeps_signed_vectors_and_pixel_norms(roll):
    cal = calibration(135, roll=roll)
    report = geometry_diagnostics(cal, request(spacing_um=1.405))
    view = report["views"][0]
    assert view["row_pixel_size_um"] == pytest.approx(0.2337)
    assert view["column_pixel_size_um"] == pytest.approx(0.2337)
    assert hypot(*view["positive_fast_step_vector_um"]) == pytest.approx(1.4)
    assert view["positive_fast_step_vector_um"] == pytest.approx([1.4, 0, 0])
    assert view["row_vector_um"] == list(cal.views[0].row_vector_um)
    assert report["sampling"]["requested_spacing_um"] == 1.405
    assert report["sampling"]["mechanical_spacing_um"] == pytest.approx(1.4)
    assert report["sampling"]["encoder_divider"] == 140
    assert view["normal_spacing_um"] == pytest.approx(1.4 / sqrt(2))


def test_feedback_does_not_require_a_valid_stage_travel_plan():
    cal = calibration(135)
    intent = request(bounds=Bounds3D((-100000, -900, -700), (100000, 900, 700)))
    report = geometry_diagnostics(cal, intent)
    assert report["sampling"]["normal_spacings_um"]["quest"] == pytest.approx(
        1.4 / sqrt(2)
    )
    assert report["overlap"]["height"]["positions_um"] is None
    assert report["overlap"]["height"]["minimum_percent"] is None
    with pytest.raises(ValueError, match="stage limits"):
        plan_slab(cal, intent)


def test_one_row_one_height_has_no_neighbor_overlap():
    intent = request(bounds=Bounds3D((-1, -1, -1), (1, 1, 1)))
    report = plan_diagnostics(plan_slab(calibration(135), intent))
    for axis in ("slow", "height"):
        overlap = report["overlap"][axis]
        assert overlap["position_count"] == 1
        assert overlap["pairs"] == []
        assert overlap["minimum_percent"] is None
        assert overlap["sufficient"] is None


def test_explicit_order_preserved_but_overlap_pairs_follow_spatial_neighbors():
    heights = (-34000, -35499, -34750)
    report = geometry_diagnostics(
        calibration(135), request(height_positions_um=heights)
    )
    height = report["overlap"]["height"]
    assert height["positions_um"] == list(heights)
    assert [(p["first_index"], p["second_index"]) for p in height["pairs"]] == [
        (1, 2),
        (2, 0),
    ]
    assert height["minimum_um"] < 0


@pytest.mark.parametrize("reverse", [False, True])
def test_range_reports_short_final_interval_without_rewriting_positions(reverse):
    start, end = (-35499, -34000) if not reverse else (-34000, -35499)
    heights = height_positions(start, end, 375)
    intent = request(height_positions_um=heights)
    report = geometry_diagnostics(calibration(135), intent)["overlap"]["height"]
    assert report["positions_um"] == list(heights)
    assert sorted(p["step_um"] for p in report["pairs"]) == [374, 375, 375, 375]
    assert report["sufficient"] is False
    assert intent.height_positions_um == heights


def test_forward_reverse_and_serpentine_keep_same_sampling_and_overlap():
    cal = calibration(135)
    forward = plan_diagnostics(plan_slab(cal, request()))
    reverse = plan_diagnostics(plan_slab(cal, request(direction=-1)))
    alternating = plan_diagnostics(plan_slab(cal, request(traversal="serpentine")))
    assert forward == reverse == alternating


def test_report_is_json_serializable_detached_and_preserves_sources():
    cal, intent = calibration(135), request(height_positions_um=HISTORICAL_HEIGHTS)
    original_cal, original_request = cal.to_dict(), asdict(intent)
    report = geometry_diagnostics(cal, intent)
    assert json.loads(json.dumps(report, allow_nan=False)) == report
    assert (
        report["calibration_fingerprint"]
        != geometry_diagnostics(calibration(), intent)["calibration_fingerprint"]
    )
    report["views"][0]["row_vector_um"][0] = 99
    report["overlap"]["height"]["positions_um"][0] = 99
    assert cal.to_dict() == original_cal
    assert asdict(intent) == original_request


def test_long_pair_report_keeps_global_failure_beyond_display_limit():
    heights = tuple(float(i) for i in range(205)) + (3000.0,)
    report = geometry_diagnostics(
        calibration(135), request(height_positions_um=heights)
    )
    height = report["overlap"]["height"]
    assert height["pair_count"] == 205
    assert height["pairs_truncated"] is True
    assert height["positions_truncated"] is True
    assert len(height["pairs"]) == 200
    assert all(p["sufficient"] for p in height["pairs"])
    assert height["first_insufficient_pair"]["first_index"] == 204
    assert height["minimum_um"] < 0
    assert height["sufficient"] is False


def test_selected_view_error_is_actionable():
    with pytest.raises(ValueError, match="Selected view is not calibrated: missing"):
        geometry_diagnostics(calibration(), request(view_ids=("missing",)))


def test_normal_pitch_reports_realized_encoder_quantization():
    report = geometry_diagnostics(
        calibration(135), request(spacing_um=1, spacing_mode="normal")
    )
    assert report["sampling"]["mechanical_spacing_um"] == pytest.approx(1.41)
    assert report["sampling"]["normal_spacings_um"]["quest"] == pytest.approx(
        1.41 / sqrt(2)
    )


def test_tangent_fast_axis_cannot_produce_false_sampling_feedback():
    with pytest.raises(ValueError, match="tangent"):
        geometry_diagnostics(calibration(0), request())


def test_distant_reference_roundoff_keeps_error_and_pair_report_consistent():
    cal = calibration(135)
    cal = replace(
        cal,
        axes=(
            *cal.axes[:2],
            replace(cal.axes[2], limits_um=(-1e12, 1000), reference_um=-1e12),
        ),
    )
    maximum = 2304 * 0.2337 / sqrt(2) * 0.9
    intent = request(
        bounds=Bounds3D((-1, -1, 1e12 - 100), (1, 1, 1e12 + 400)),
        height_positions_um=(0, maximum - 1e-6),
    )
    # Existing planner arithmetic subtracts the reference before comparing
    # gaps. Its roundoff at this extreme scale must not crash error formatting.
    with pytest.raises(SlabGeometryError) as error:
        plan_slab(cal, intent)
    assert error.value.diagnostics["overlap"]["height"]["sufficient"] is False


def test_role_names_and_negative_height_direction_do_not_change_pixel_sampling():
    cal = calibration(135)
    original = plan_diagnostics(plan_slab(cal, request()))
    remapped = replace(
        cal,
        axes=(
            replace(cal.axes[0], name="scan"),
            replace(cal.axes[1], name="tile"),
            replace(cal.axes[2], name="vertical", direction=(0, 0, -1)),
        ),
        roles=AxisRoles("scan", "tile", "vertical"),
    )
    mapped = plan_diagnostics(plan_slab(remapped, request()))
    assert mapped["sampling"] == original["sampling"]
    assert mapped["usable_footprint"] == original["usable_footprint"]
    assert mapped["overlap"] == original["overlap"]
