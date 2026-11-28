"""Independent landmarks for composed optical, timing and saved-image geometry."""

import json
from dataclasses import FrozenInstanceError, replace
from itertools import product
from typing import Any, cast

import numpy as np
import pytest

from navigate.tools.slab_calibration import ViewCalibration
from navigate.tools.slab_geometry import plan_slab
from navigate.tools.slab_reconstruction import (
    ReconstructionCalibration,
    SweepTiming,
    SweepTransform,
)
from test.model.test_synthetic_slab_acquisition import make_slab


def oblique_slab(direction=1):
    original = make_slab(multi=True, direction=direction, channels=("green", "red"))
    scale = 2**-0.5
    left = ViewCalibration("left", (0, 1, 0), (scale, 0, scale), (6, 8))
    right = ViewCalibration(
        "right", (0, -0.8, 0), (-scale, 0, scale), (6, 8), (1, 2, -1)
    )
    return plan_slab(
        replace(original.calibration, views=(left, right)),
        replace(original.request, spacing_mode="mechanical", focus_positions_um=(7,)),
    )


REGISTRATION = (
    (1.0, -1.0, -2.0, 10.0),
    (0.0, 2.0, -3.0, -5.0),
    (0.0, 1.0, 1.0, 8.0),
    (0.0, 0.0, 0.0, 1.0),
)


@pytest.mark.parametrize("direction", [-1, 1])
@pytest.mark.parametrize("flips", list(product((False, True), repeat=2)))
@pytest.mark.parametrize("readout_direction", [-1, 1])
def test_affine_landmarks_compose_every_view_row_height_direction_and_saved_flip(
    direction, flips, readout_direction
):
    plan = oblique_slab(direction)
    assert len({sweep.height_index for sweep in plan.sweeps}) >= 2
    assert len({sweep.row_index for sweep in plan.sweeps}) >= 2
    calibration = ReconstructionCalibration(
        SweepTiming(
            exposure_ns=800,
            trigger_latency_ns=250,
            row_interval_ns=120,
            row_model="linear",
            row_direction=readout_direction,
            illumination_start_ns=100,
            illumination_duration_ns=200,
            provenance="measured",
            evidence_reference="timing-capture.json",
        ),
        flip_rows=flips[0],
        flip_columns=flips[1],
        registration_xyz=REGISTRATION,
        registration_id="bead-registration",
    )
    for original in plan.sweeps:
        sweep = replace(original, speed_um_s=1e6)
        transform = SweepTransform(sweep, calibration)
        rows, columns = sweep.view.shape
        points = np.array(
            [
                [0, 0, 0],
                [1.5, 2.25, 3.75],
                [sweep.frame_count - 1, rows - 1, columns - 1],
            ]
        )
        expected = []
        for k, saved_row, saved_column in points:
            row = rows - 1 - saved_row if flips[0] else saved_row
            column = columns - 1 - saved_column if flips[1] else saved_column
            readout_row = row if readout_direction == 1 else rows - 1 - row
            # 250 ns trigger delay + midpoint of row-relative [100, 300] ns light.
            seconds = (250 + 200 + readout_row * 120) * 1e-9
            position = (
                np.asarray(sweep.origin_um)
                + np.asarray(sweep.fast_direction)
                * (k * abs(sweep.signed_step_um) + sweep.speed_um_s * seconds)
                + np.asarray(sweep.view.row_vector_um) * (row - (rows - 1) / 2)
                + np.asarray(sweep.view.column_vector_um) * (column - (columns - 1) / 2)
            )
            expected.append((np.asarray(REGISTRATION) @ np.r_[position, 1])[:3])
        actual = transform.map_points(points)
        np.testing.assert_allclose(actual, expected, atol=1e-12)
        np.testing.assert_allclose(transform.inverse_points(actual), points, atol=1e-11)
        affine = np.asarray(transform.affine_xyz_from_zyx)
        np.testing.assert_allclose(
            points @ affine[:3, :3].T + affine[:3, 3], expected, atol=1e-12
        )


def test_trigger_exposure_midpoint_and_optical_center_use_explicit_xyz_order():
    sweep = replace(make_slab().sweeps[0], speed_um_s=100)
    transform = SweepTransform(
        sweep,
        ReconstructionCalibration(SweepTiming(800_000, trigger_latency_ns=200_000)),
    )
    for k, row, column in ((0, 0, 0), (2, 1, 3), (3, 3, 5)):
        expected = (
            np.asarray(sweep.image_point(k, row, column))
            + np.asarray(sweep.fast_direction) * 0.06
        )
        np.testing.assert_allclose(transform.map_points((k, row, column)), expected)
    assert transform.calibration.timing.midpoint_ns == 600_000
    assert transform.to_dict()["motion_source"] == "planned_constant_velocity"


@pytest.mark.parametrize("readout_direction", [-1, 1])
@pytest.mark.parametrize("flip_rows", [False, True])
def test_exact_paired_rows_are_continuous_piecewise_linear_not_one_affine(
    readout_direction, flip_rows
):
    sweep = replace(make_slab().sweeps[0], speed_um_s=1e6)
    timing = SweepTiming(
        1000,
        row_model="grouped",
        row_group_size=2,
        row_interval_ns=2000,
        row_direction=readout_direction,
    )
    transform = SweepTransform(
        sweep, ReconstructionCalibration(timing, flip_rows=flip_rows)
    )
    assert transform.affine_xyz_from_zyx is None
    q = np.array([0, 0.5, 1, 1.25, 1.5, 1.75, 2, 2.5, 3])
    expected_row_delay = np.array([0, 0, 0, 500, 1000, 1500, 2000, 2000, 2000])
    native_row = q if readout_direction == 1 else 3 - q
    saved_row = 3 - native_row if flip_rows else native_row
    points = np.column_stack((np.full_like(q, 1.25), saved_row, np.full_like(q, 2.0)))
    actual = transform.map_points(points)
    expected_fast = sweep.origin_um[0] + 1.25 + 0.5 + expected_row_delay * 1e-3
    np.testing.assert_allclose(actual[:, 0], expected_fast)
    np.testing.assert_allclose(transform.inverse_points(actual), points, atol=1e-12)
    assert (
        transform.to_dict()["grouped_row_interpolation"]
        == "linear_between_sensor_row_centers"
    )


@pytest.mark.parametrize("direction", [-1, 1])
@pytest.mark.parametrize("group_size", [2, 3, 4, 100])
@pytest.mark.parametrize("row_direction,flip", list(product((-1, 1), (False, True))))
def test_grouped_bounds_include_interior_row_extrema_with_crop_and_padding(
    direction, group_size, row_direction, flip
):
    original = make_slab(direction=direction)
    calibration = replace(
        original.calibration,
        views=(
            replace(
                original.calibration.views[0],
                shape=(17, 14),
                row_vector_um=(0.7, 0, 0.7),
                crop_pixels=(2, 3),
            ),
        ),
    )
    plan = plan_slab(calibration, replace(original.request, padding_frames=2))
    sweep = replace(plan.sweeps[0], speed_um_s=1e6)
    transform = SweepTransform(
        sweep,
        ReconstructionCalibration(
            SweepTiming(
                800,
                row_model="grouped",
                row_group_size=group_size,
                row_interval_ns=1500,
                row_direction=row_direction,
            ),
            flip_rows=flip,
            flip_columns=True,
            registration_xyz=REGISTRATION,
        ),
    )
    assert transform.valid_start_zyx == (2, 2, 3)
    assert transform.valid_stop_zyx == (sweep.frame_count - 2, 15, 11)
    (k0, k1), (r0, r1), (c0, c1) = transform.valid_bounds_zyx
    # Every piecewise-linear timing segment ends at an integer sensor-row center.
    points = np.asarray(list(product((k0, k1), range(r0, r1 + 1), (c0, c1))))
    mapped = transform.map_points(points)
    np.testing.assert_allclose(
        transform.bounds_xyz_um, (mapped.min(axis=0), mapped.max(axis=0)), atol=1e-12
    )


def test_shapes_and_frozen_serialized_records_do_not_leak_mutable_matrices():
    matrix = np.eye(4)
    calibration = ReconstructionCalibration(
        SweepTiming(cast(Any, np.int64(1000))), registration_xyz=cast(Any, matrix)
    )
    matrix[0, 0] = 2
    assert calibration.registration_xyz[0][0] == 1
    encoded = json.loads(json.dumps(calibration.to_dict()))
    assert ReconstructionCalibration.from_dict(encoded) == calibration
    encoded["registration_xyz"][0][3] = 100
    assert calibration.registration_xyz[0][3] == 0
    with pytest.raises(FrozenInstanceError):
        cast(Any, calibration).flip_rows = True
    transform = SweepTransform(make_slab().sweeps[0], calibration)
    points = np.zeros((2, 4, 3))
    assert transform.map_points(points).shape == points.shape
    assert transform.map_points(np.empty((0, 3))).shape == (0, 3)
    np.testing.assert_allclose(
        transform.inverse_points(transform.map_points(points)), points, atol=1e-12
    )


@pytest.mark.parametrize(
    "changes",
    [
        {"exposure_ns": 0},
        {"exposure_ns": True},
        {"exposure_ns": 2**70},
        {"row_interval_ns": -1},
        {"trigger_latency_ns": -1},
        {"row_interval_ns": 1},
        {"row_model": "unknown"},
        {"row_group_size": 2},
        {"row_model": "linear", "row_group_size": 2},
        {"row_model": "grouped"},
        {"row_direction": 0},
        {"row_direction": True},
        {"illumination_start_ns": 0},
        {"illumination_duration_ns": 1},
        {"illumination_start_ns": -1, "illumination_duration_ns": 1},
        {"illumination_start_ns": 900, "illumination_duration_ns": 200},
        {"illumination_reference": "global_frame_trigger"},
        {"provenance": "guess"},
        {"provenance": "measured"},
        {"evidence_reference": ""},
        {"schema_version": True},
        {"schema_version": 2},
    ],
)
def test_invalid_or_ambiguous_timing_is_rejected(changes):
    kwargs: dict[str, Any] = {"exposure_ns": 1000, **changes}
    with pytest.raises((TypeError, ValueError)):
        SweepTiming(**kwargs)


@pytest.mark.parametrize(
    "changes",
    [
        {"flip_rows": 1},
        {"flip_columns": "false"},
        {"registration_xyz": np.eye(3)},
        {"registration_xyz": np.eye(4, dtype=np.complex128) + 0.25j},
        {"registration_xyz": np.eye(4).astype(str)},
        {"registration_xyz": np.eye(4, dtype=bool)},
        {"registration_xyz": [[1, 0, 0, 0], [0, 1, 0, 0], [0, 0, 0, 0], [0, 0, 0, 1]]},
        {
            "registration_xyz": [
                [1, 0, 0, 0],
                [0, 1, 0, 0],
                [0, 0, 1, 0],
                [0, 0, 1e-8, 1],
            ]
        },
        {
            "registration_xyz": [
                [1, 0, 0, float("nan")],
                [0, 1, 0, 0],
                [0, 0, 1, 0],
                [0, 0, 0, 1],
            ]
        },
        {"motion_quality": "measured_constant_velocity"},
        {"registration_id": ""},
        {"schema_version": False},
        {"schema_version": True},
        {"schema_version": 2},
    ],
)
def test_invalid_registration_orientation_or_motion_claim_is_rejected(changes):
    with pytest.raises((TypeError, ValueError)):
        ReconstructionCalibration(SweepTiming(1000), **changes)


def test_non_affine_motion_flag_never_silently_uses_planned_affine():
    calibration = ReconstructionCalibration(
        SweepTiming(1000), motion_quality="non_affine"
    )
    assert ReconstructionCalibration.from_dict(calibration.to_dict()) == calibration
    with pytest.raises(ValueError, match="trajectory"):
        SweepTransform(make_slab().sweeps[0], calibration)


@pytest.mark.parametrize(
    "changes",
    [
        {"frame_count": True},
        {"signed_step_um": 0},
        {"speed_um_s": -1},
        {"valid_frame_start": 3, "valid_frame_stop": 3},
        {"valid_frame_stop": 100},
        {"origin_um": (0, 0, float("nan"))},
        {"fast_direction": (0, 1, 0)},
        {"fast_direction": (2, 0, 0)},
    ],
)
def test_invalid_or_degenerate_sweep_is_rejected_before_mapping(changes):
    with pytest.raises((TypeError, ValueError)):
        SweepTransform(
            replace(make_slab().sweeps[0], **changes),
            ReconstructionCalibration(SweepTiming(1000)),
        )


@pytest.mark.parametrize(
    "points",
    [
        0,
        [1, 2],
        [[1, 2, 3, 4]],
        [0, 0, float("inf")],
        [0, float("nan"), 0],
        [True, False, True],
        ["1", "2", "3"],
        [1j, 0j, 0j],
    ],
)
def test_mapping_requires_finite_numeric_xyz_or_zyx_points(points):
    transform = SweepTransform(
        make_slab().sweeps[0], ReconstructionCalibration(SweepTiming(1000))
    )
    for mapping in (transform.map_points, transform.inverse_points):
        with pytest.raises((TypeError, ValueError)):
            mapping(points)


@pytest.mark.parametrize("record_type", [SweepTiming, ReconstructionCalibration])
def test_serialized_schema_requires_version_and_rejects_unknown_fields(record_type):
    value = (
        SweepTiming(1000)
        if record_type is SweepTiming
        else ReconstructionCalibration(SweepTiming(1000))
    )
    encoded = value.to_dict()
    encoded.pop("schema_version")
    with pytest.raises(ValueError, match="version"):
        record_type.from_dict(encoded)
    encoded["schema_version"] = 1
    encoded["unknown"] = "cannot silently ignore"
    with pytest.raises(ValueError, match="schema"):
        record_type.from_dict(encoded)
