"""Independent optical reinterpretation checks without moving recorded stage origins."""

from copy import deepcopy
from dataclasses import FrozenInstanceError, fields, replace
from itertools import product
import math

import numpy as np
import pytest

from navigate.tools.slab_calibration import SlabCalibration
from navigate.tools.slab_derived_optics import DerivedOpticalGeometry
from navigate.tools.slab_optical_geometry import (
    OpticalGeometryDocument,
    default_optical_geometry,
)
from navigate.tools.slab_reconstruction import (
    ReconstructionCalibration,
    SweepTiming,
    SweepTransform,
)
from test.model.test_synthetic_slab_acquisition import make_slab

IDENTITY = "9" * 64


def derived(calibration: SlabCalibration, **changes) -> DerivedOpticalGeometry:
    """Explicitly request the existing nominal left/right 45-degree convention."""
    value = default_optical_geometry(calibration)
    for view in value["views"]:
        view.update(
            mode="angle_xz",
            angle_xz_deg=-45.0,
            illumination_arm="left",
            detection_arm="right",
        )
        view.update(changes)
        view["qualification"].update(status="nominal", method="User-selected nominal")
    return DerivedOpticalGeometry(IDENTITY, OpticalGeometryDocument.from_dict(value))


@pytest.mark.parametrize("direction", [1, -1])
def test_every_trajectory_field_and_image_center_survives_optical_reinterpretation(
    direction: int,
) -> None:
    plan = make_slab(multi=True, direction=direction)
    processing = derived(plan.calibration)
    old_calibration = plan.calibration.to_dict()
    centers = []
    for original in plan.sweeps:
        changed = processing.apply(original, plan.calibration)
        for field in fields(original):
            if field.name != "view":
                assert getattr(changed, field.name) == getattr(original, field.name)
        for field in fields(original.view):
            if field.name not in ("row_vector_um", "column_vector_um"):
                assert getattr(changed.view, field.name) == getattr(
                    original.view, field.name
                )
        np.testing.assert_allclose(
            changed.view.row_vector_um, (1 / math.sqrt(2), 0, -1 / math.sqrt(2))
        )
        assert changed.view.column_vector_um == (0, 1, 0)
        timing = ReconstructionCalibration(SweepTiming(1_000_000))
        before = SweepTransform(original, timing)
        after = SweepTransform(changed, timing)
        center = (0, 1.5, 2.5)
        np.testing.assert_allclose(after.map_points(center), before.map_points(center))
        np.testing.assert_allclose(
            after.map_points((1, 1.5, 2.5)) - after.map_points(center),
            (direction, 0, 0),
        )
        centers.append(after.map_points(center))
    # Spatial rows/heights keep their recorded translations, independently of sign.
    for index, other in enumerate(plan.sweeps):
        np.testing.assert_allclose(
            centers[index] - centers[0],
            np.asarray(other.origin_um) - plan.sweeps[0].origin_um,
        )
    assert plan.calibration.to_dict() == old_calibration
    assert plan.calibration.views[0].row_vector_um == (0, 0, 1)


@pytest.mark.parametrize("direction", [1, -1])
@pytest.mark.parametrize("flips", list(product((False, True), repeat=2)))
@pytest.mark.parametrize("row_model", ["global", "linear"])
def test_crops_saved_flips_and_timing_compose_after_basis_replacement(
    direction: int, flips: tuple[bool, bool], row_model: str
) -> None:
    plan = make_slab(direction=direction)
    view = replace(plan.calibration.views[0], crop_pixels=(1, 1))
    source_calibration = replace(plan.calibration, views=(view,))
    original = replace(
        plan.sweeps[0],
        view=view,
        speed_um_s=100,
        valid_frame_start=1,
        valid_frame_stop=plan.sweeps[0].frame_count - 1,
    )
    changed = derived(source_calibration).apply(original, source_calibration)
    timing = SweepTiming(
        1_000_000,
        trigger_latency_ns=200_000,
        row_interval_ns=100_000 if row_model == "linear" else 0,
        row_model=row_model,
        row_direction=-1,
    )
    transform = SweepTransform(
        changed,
        ReconstructionCalibration(timing, flip_rows=flips[0], flip_columns=flips[1]),
    )
    assert transform.valid_start_zyx == (1, 1, 1)
    assert transform.valid_stop_zyx == (original.frame_count - 1, 3, 5)
    for k, saved_row, saved_column in product((1, 1.5), (1, 2), (1, 4)):
        row = 3 - saved_row if flips[0] else saved_row
        column = 5 - saved_column if flips[1] else saved_column
        seconds = 0.0007 + ((3 - row) * 0.0001 if row_model == "linear" else 0)
        expected = np.asarray(original.origin_um) + (
            direction * (k + 100 * seconds) + (row - 1.5) / math.sqrt(2),
            column - 2.5,
            -(row - 1.5) / math.sqrt(2),
        )
        actual = transform.map_points((k, saved_row, saved_column))
        np.testing.assert_allclose(actual, expected, atol=1e-12)
        np.testing.assert_allclose(
            transform.inverse_points(actual), (k, saved_row, saved_column), atol=1e-12
        )


def test_multiple_views_keep_separate_centers_and_independent_optical_bases() -> None:
    plan = make_slab()
    first = plan.calibration.views[0]
    second = replace(first, view_id="right", center_um=(5, -2, 1))
    calibration = replace(plan.calibration, views=(first, second))
    document = derived(calibration).geometry.to_dict()
    document["views"][1]["angle_xz_deg"] = 30
    processing = DerivedOpticalGeometry(
        IDENTITY, OpticalGeometryDocument.from_dict(document)
    )
    sweep = replace(
        plan.sweeps[0],
        view=second,
        origin_um=tuple(np.asarray(plan.sweeps[0].origin_um) + second.center_um),
    )
    changed = processing.apply(sweep, calibration)
    np.testing.assert_allclose(changed.view.row_vector_um, (math.sqrt(3) / 2, 0, 0.5))
    assert changed.origin_um == sweep.origin_um
    assert changed.view.center_um == second.center_um
    assert processing.apply(plan.sweeps[0], calibration).view.row_vector_um[2] < 0


@pytest.mark.parametrize("change", ["center", "shape", "view_ids", "sweep_view"])
def test_derived_optics_cannot_change_raw_dimensions_or_source_view_identity(
    change: str,
) -> None:
    plan = make_slab()
    document = derived(plan.calibration).geometry.to_dict()
    sweep = plan.sweeps[0]
    if change == "center":
        document["views"][0]["center_um"] = [1, 0, 0]
    elif change == "shape":
        document["views"][0]["shape"] = [8, 6]
    elif change == "view_ids":
        document["views"][0]["view_id"] = "different"
    else:
        sweep = replace(sweep, view=replace(sweep.view, crop_pixels=(1, 1)))
    processing = DerivedOpticalGeometry(
        IDENTITY, OpticalGeometryDocument.from_dict(document)
    )
    with pytest.raises(ValueError):
        processing.apply(sweep, plan.calibration)


def test_singular_volume_basis_is_rejected_by_existing_reconstruction_transform() -> (
    None
):
    plan = make_slab()
    changed = derived(plan.calibration, angle_xz_deg=0).apply(
        plan.sweeps[0], plan.calibration
    )
    with pytest.raises(ValueError, match="well-conditioned volume"):
        SweepTransform(changed, ReconstructionCalibration(SweepTiming(1)))


@pytest.mark.parametrize("identity", [None, True, "", "a" * 63, "A" * 64, "g" * 64])
def test_source_identity_requires_exact_lowercase_sha256(identity) -> None:
    geometry = derived(make_slab().calibration).geometry
    with pytest.raises(ValueError, match="source identity"):
        DerivedOpticalGeometry(identity, geometry)


def test_serialization_is_strict_detached_and_fingerprinted() -> None:
    processing = derived(make_slab().calibration)
    serialized = processing.to_dict()
    assert DerivedOpticalGeometry.from_dict(serialized) == processing
    assert len(processing.fingerprint) == 64
    changed = deepcopy(serialized)
    changed["optical_geometry"]["views"][0]["angle_xz_deg"] = -30
    assert (
        DerivedOpticalGeometry.from_dict(changed).fingerprint != processing.fingerprint
    )
    serialized["optical_geometry"]["views"][0]["qualification"]["status"] = "imported"
    assert (
        processing.to_dict()["optical_geometry"]["views"][0]["qualification"]["status"]
        == "nominal"
    )
    with pytest.raises(FrozenInstanceError):
        processing.source_manifest_identity = "a" * 64


@pytest.mark.parametrize(
    "change",
    [
        {"schema": "other"},
        {"schema_version": True},
        {"schema_version": 2},
        {"method": "global_affine"},
        {"extra": "ignored"},
        {"optical_geometry": {"schema_version": 1}},
    ],
)
def test_unknown_processing_conventions_or_malformed_optics_are_rejected(
    change,
) -> None:
    value = derived(make_slab().calibration).to_dict()
    value.update(change)
    with pytest.raises(ValueError):
        DerivedOpticalGeometry.from_dict(value)
