"""Optical authoring preserves calibrated coordinates without physical devices."""

from copy import deepcopy
from dataclasses import replace
import math

import numpy as np
import pytest

from navigate.tools.slab_calibration import (
    AxisCalibration,
    AxisRoles,
    SlabCalibration,
    ViewCalibration,
)
from navigate.tools.slab_optical_geometry import (
    OpticalGeometryDocument,
    default_optical_geometry,
    geometry_fingerprint,
)


@pytest.fixture
def calibration():
    return SlabCalibration(
        calibration_id="specimen-reference",
        axes=(
            AxisCalibration("x", (1, 0, 0), (-25000, -20000), -23868, "tiger", "X"),
            AxisCalibration("y", (0, 1, 0), (-18000, -7000), -12763, "tiger", "Y"),
            AxisCalibration("z", (0, 0, -1), (-36000, -16000), -34808, "tiger", "Z"),
        ),
        roles=AxisRoles("x", "y", "z"),
        views=(ViewCalibration("right", (0, 0.2337, 0), (0, 0, 0.2337), (23, 41)),),
        encoder_step_um=0.01,
    )


def angle_document(calibration, **changes):
    data = default_optical_geometry(calibration)
    data["views"][0].update(
        mode="angle_xz",
        illumination_arm="left",
        detection_arm="right",
        camera_identity="PHX2",
        **changes,
    )
    data["views"][0]["qualification"]["status"] = "nominal"
    return data


def test_imported_vectors_remain_identical_and_do_not_claim_qualification(calibration):
    data = default_optical_geometry(calibration)
    assert data["views"][0]["mode"] == "vectors"
    assert data["views"][0]["qualification"]["status"] == "imported"
    assert OpticalGeometryDocument.from_dict(data).compile(calibration) is calibration
    # Inactive angle fields do not silently reorient a loaded calibration.
    data["views"][0]["angle_xz_deg"] = 35
    assert OpticalGeometryDocument.from_dict(data).compile(calibration) is calibration


@pytest.mark.parametrize(
    "value", ["20261211", "2026-W50-5", "2026-1-1", "2026-02-30", "２０２６-１２-１１"]
)
def test_qualification_dates_require_portable_calendar_format(calibration, value):
    document = default_optical_geometry(calibration)
    document["views"][0]["qualification"]["date"] = value
    with pytest.raises(ValueError, match="date must be YYYY-MM-DD"):
        OpticalGeometryDocument.from_dict(document)


@pytest.mark.parametrize("value", ["", "2026-12-11", "2024-02-29"])
def test_qualification_dates_accept_calendar_dates(calibration, value):
    document = default_optical_geometry(calibration)
    document["views"][0]["qualification"]["date"] = value
    assert OpticalGeometryDocument.from_dict(document).to_dict() == document


@pytest.mark.parametrize("angle", [-45, 45, -35, 61.5])
def test_arbitrary_angle_in_explicit_specimen_xz_plane(calibration, angle):
    document = OpticalGeometryDocument.from_dict(
        angle_document(calibration, angle_xz_deg=angle)
    )
    compiled = document.compile(calibration)
    view = compiled.views[0]
    theta = math.radians(angle)
    np.testing.assert_allclose(
        view.row_vector_um, np.array([math.cos(theta), 0, math.sin(theta)]) * 0.2337
    )
    np.testing.assert_allclose(view.column_vector_um, [0, 0.2337, 0])
    assert compiled.axes == calibration.axes
    assert compiled.roles == calibration.roles
    assert compiled.encoder_step_um == calibration.encoder_step_um
    assert document.compile(compiled) == compiled
    assert calibration.views[0].row_vector_um == (0, 0, 0.2337)


@pytest.mark.parametrize("row_sign,column_sign", [(1, 1), (-1, 1), (1, -1), (-1, -1)])
def test_raw_axis_signs_are_explicit_and_independent(
    calibration, row_sign, column_sign
):
    compiled = OpticalGeometryDocument.from_dict(
        angle_document(calibration, row_sign=row_sign, column_sign=column_sign)
    ).compile(calibration)
    view = compiled.views[0]
    np.testing.assert_allclose(view.column_vector_um, [0, column_sign * 0.2337, 0])
    np.testing.assert_allclose(
        view.row_vector_um, np.array([1, 0, -1]) * row_sign * 0.2337 / math.sqrt(2)
    )


def test_camera_roll_rotates_in_plane_and_preserves_pixel_lengths(calibration):
    view = (
        OpticalGeometryDocument.from_dict(
            angle_document(
                calibration,
                camera_roll_deg=90,
                row_pixel_size_um=0.3,
                column_pixel_size_um=0.2,
            )
        )
        .compile(calibration)
        .views[0]
    )
    np.testing.assert_allclose(
        view.column_vector_um, np.array([1, 0, -1]) * 0.2 / math.sqrt(2), atol=1e-12
    )
    np.testing.assert_allclose(view.row_vector_um, [0, -0.3, 0], atol=1e-12)


def test_multiple_arms_compile_independent_views_and_registration_centers(calibration):
    original = replace(
        calibration,
        views=(calibration.views[0], replace(calibration.views[0], view_id="left")),
    )
    data = default_optical_geometry(original)
    for view, detection, illumination, angle, center in zip(
        data["views"],
        ("right", "left"),
        ("left", "right"),
        (-45, 37),
        ((0, 0, 0), (12, -3, 7)),
    ):
        view.update(
            mode="angle_xz",
            detection_arm=detection,
            illumination_arm=illumination,
            angle_xz_deg=angle,
            center_um=list(center),
        )
        view["qualification"]["status"] = "nominal"
    compiled = OpticalGeometryDocument.from_dict(data).compile(original)
    assert [v.view_id for v in compiled.views] == ["right", "left"]
    assert compiled.views[0].row_vector_um != compiled.views[1].row_vector_um
    assert compiled.views[1].center_um == (12, -3, 7)


def test_explicit_vector_mode_preserves_nonorthogonal_calibration(calibration):
    data = default_optical_geometry(calibration)
    data["views"][0].update(
        row_vector_um=[0.1, 0.01, -0.2], column_vector_um=[0.01, 0.3, 0.02]
    )
    compiled = OpticalGeometryDocument.from_dict(data).compile(calibration)
    assert compiled.views[0].row_vector_um == (0.1, 0.01, -0.2)
    assert compiled.views[0].column_vector_um == (0.01, 0.3, 0.02)


def measured_document(calibration):
    data = angle_document(calibration)
    view = data["views"][0]
    view["qualification"].update(
        status="measured",
        method="bead registration",
        date="2026-12-11",
        evidence="beads/fit.json",
        rms_error_um=0.15,
    )
    view["qualification"]["geometry_fingerprint"] = geometry_fingerprint(view)
    return data


def test_measured_provenance_is_detached_and_bound_to_geometry(calibration):
    data = measured_document(calibration)
    document = OpticalGeometryDocument.from_dict(data)
    returned = document.to_dict()
    data["views"][0]["shape"][0] = 1
    returned["views"][0]["camera_identity"] = "other"
    assert document.to_dict()["views"][0]["shape"] == [23, 41]
    assert document.to_dict()["views"][0]["camera_identity"] == "PHX2"
    assert (
        OpticalGeometryDocument.from_dict(document.to_dict()).fingerprint
        == document.fingerprint
    )


@pytest.mark.parametrize(
    "key,value",
    [
        ("shape", [25, 41]),
        ("camera_identity", "different-camera"),
        ("angle_xz_deg", -44),
        ("row_sign", -1),
        ("center_um", [1, 0, 0]),
        ("illumination_arm", "other-arm"),
    ],
)
def test_geometry_and_camera_edits_invalidate_measured_qualification(
    calibration, key, value
):
    data = measured_document(calibration)
    data["views"][0][key] = value
    with pytest.raises(ValueError, match="qualification is invalid"):
        OpticalGeometryDocument.from_dict(data)


def test_declared_shape_and_confirmed_camera_identity_are_checked(calibration):
    document = OpticalGeometryDocument.from_dict(angle_document(calibration))
    document.compile(calibration, camera_identities={"right": "PHX2"})
    with pytest.raises(ValueError, match="Camera identity changed"):
        document.compile(calibration, camera_identities={"right": "another"})
    changed = replace(
        calibration, views=(replace(calibration.views[0], shape=(25, 41)),)
    )
    with pytest.raises(ValueError, match="Camera shape changed"):
        document.compile(changed)


@pytest.mark.parametrize(
    "change",
    [
        "version",
        "root_extra",
        "view_extra",
        "qualification_extra",
        "duplicate",
        "zero_pixel",
        "bad_sign",
        "singular",
        "measured_missing_evidence",
    ],
)
def test_invalid_optical_documents_fail_closed(calibration, change):
    data = default_optical_geometry(calibration)
    view = data["views"][0]
    if change == "version":
        data["schema_version"] = 2
    elif change == "root_extra":
        data["silent_default"] = True
    elif change == "view_extra":
        view["unknown"] = 1
    elif change == "qualification_extra":
        view["qualification"]["unknown"] = 1
    elif change == "duplicate":
        data["views"].append(deepcopy(view))
    elif change == "zero_pixel":
        view["row_pixel_size_um"] = 0
    elif change == "bad_sign":
        view["row_sign"] = True
    elif change == "singular":
        view["row_vector_um"] = view["column_vector_um"]
    else:
        view["qualification"]["status"] = "measured"
    with pytest.raises(ValueError):
        OpticalGeometryDocument.from_dict(data)


def test_compilation_rejects_view_identity_mismatch(calibration):
    data = default_optical_geometry(calibration)
    data["views"][0]["view_id"] = "unknown"
    with pytest.raises(ValueError, match="view identities disagree"):
        OpticalGeometryDocument.from_dict(data).compile(calibration)
