"""Calibration contracts for signed, oblique continuous slab geometry."""

import copy
import json
from dataclasses import FrozenInstanceError, replace
from math import cos, radians, sin

import numpy as np
import pytest

from navigate.tools.slab_calibration import (
    AxisCalibration,
    AxisRoles,
    SlabCalibration,
    ViewCalibration,
)


@pytest.fixture
def calibration():
    return SlabCalibration(
        calibration_id="oblique-2026-11",
        axes=(
            AxisCalibration("travel", (0, 0, -1), (-5000, 5000), 123, "card1", "Z"),
            AxisCalibration("across", (-1, 0, 0), (-5000, 5000), 10, "card1", "Y"),
            AxisCalibration("depth", (0, 1, 0), (-5000, 5000), -20, "card2", "X"),
            AxisCalibration("objective", (0, 1, 0), (-100, 100)),
        ),
        roles=AxisRoles("travel", "across", "depth", "objective"),
        views=(
            ViewCalibration(
                "left",
                (0.3, 0, 0),
                (0, 0.4 * cos(radians(27)), 0.4 * sin(radians(27))),
                (80, 100),
                (12, -13, 14),
                (2, 5),
            ),
        ),
        encoder_step_um=0.01,
    )


def test_roles_use_configured_axes_and_signed_specimen_directions(calibration):
    assert calibration.axis("travel").hardware_axis == "Z"
    assert calibration.axis(calibration.roles.height).name == "depth"
    assert calibration.roles.focus == "objective"
    assert calibration.stage_basis == ((0, -1, 0), (0, 0, 1), (-1, 0, 0))
    displacement = np.array(calibration.stage_basis) @ [2, 3, 4]
    assert tuple(displacement) == (-3, 4, -2)
    # The focus direction can be collinear with a physical axis: it is not a
    # fourth translation basis vector or a substitute for physical sample height.
    assert calibration.axis("objective").direction == (0, 1, 0)
    with pytest.raises(KeyError):
        calibration.axis("missing")
    with pytest.raises(KeyError):
        calibration.view("missing")


def test_view_geometry_retains_non_45_degree_orientation_and_crop(calibration):
    view = calibration.view("left")
    assert view.column_direction == (1, 0, 0)
    assert view.row_direction == pytest.approx((0, cos(radians(27)), sin(radians(27))))
    assert view.normal == pytest.approx((0, -sin(radians(27)), cos(radians(27))))
    assert view.usable_half_width_um == pytest.approx(13.5)
    assert view.usable_half_height_um == pytest.approx(15.2)
    assert view.shape == (80, 100)  # Crop changes coverage, not stored image size.
    assert view.center_um == (12, -13, 14)


def test_skewed_pixel_basis_is_valid_and_normal_is_normalized():
    view = ViewCalibration("skewed", (1, 0, 0), (1, 2, 0), (5, 7))
    assert view.normal == (0, 0, 1)
    assert np.dot(view.normal, view.row_vector_um) == 0
    assert np.dot(view.normal, view.column_vector_um) == 0
    assert view.usable_half_width_um == 3.5


def test_one_retained_pixel_has_half_pixel_support():
    view = ViewCalibration(
        "one-pixel", (-2, 0, 0), (0, 3, 0), (5, 7), crop_pixels=(2, 3)
    )
    assert view.usable_half_width_um == 1
    assert view.usable_half_height_um == 1.5
    assert view.normal == (0, 0, -1)


def test_nested_inputs_are_defensively_copied_and_records_are_hashable(calibration):
    direction = [1, 0, 0]
    limits = [-10, 10]
    axis = AxisCalibration("new", direction, limits)
    direction[0] = 0
    limits[0] = 1
    assert axis.direction == (1, 0, 0)
    assert axis.limits_um == (-10, 10)
    view_data = {
        "view_id": "mutable",
        "column_vector_um": [1, 0, 0],
        "row_vector_um": [0, 1, 0],
        "shape": [100, 200],
        "center_um": [3, 4, 5],
        "crop_pixels": [1, 2],
    }
    view = ViewCalibration(**view_data)
    for value in view_data.values():
        if isinstance(value, list):
            value[0] = 999
    assert view.column_vector_um == (1, 0, 0)
    assert view.row_vector_um == (0, 1, 0)
    assert view.shape == (100, 200)
    assert view.center_um == (3, 4, 5)
    assert view.crop_pixels == (1, 2)
    axes, views, dividers = list(calibration.axes), [view], [1, 100]
    result = replace(
        calibration, axes=axes, views=views, encoder_divider_limits=dividers
    )
    axes.clear()
    views.clear()
    dividers[1] = 1
    assert len(result.axes) == 4
    assert result.views == (view,)
    assert result.encoder_divider_limits == (1, 100)
    assert isinstance(hash(result), int)
    with pytest.raises(FrozenInstanceError):
        result.roles = AxisRoles("a", "b", "c")
    with pytest.raises(FrozenInstanceError):
        result.axes[0].reference_um = 1


def test_versioned_json_roundtrip_is_independent(calibration):
    payload = calibration.to_dict()
    snapshot = copy.deepcopy(payload)
    restored = SlabCalibration.from_dict(json.loads(json.dumps(payload)))
    assert restored == calibration
    assert payload == snapshot
    payload["axes"][0]["direction"][2] = 1
    payload["views"][0]["shape"][0] = 1
    payload["roles"]["height"] = "wrong"
    assert restored == calibration


@pytest.mark.parametrize("version", [0, 2, "1", 1.0, True, None])
def test_unknown_or_ambiguous_schema_version_is_rejected(calibration, version):
    payload = calibration.to_dict()
    payload["schema_version"] = version
    with pytest.raises(ValueError, match="schema_version"):
        SlabCalibration.from_dict(payload)


def test_loading_requires_explicit_version(calibration):
    payload = calibration.to_dict()
    del payload["schema_version"]
    with pytest.raises(ValueError, match="explicit schema_version"):
        SlabCalibration.from_dict(payload)


@pytest.mark.parametrize("section", [None, "axes", "views", "roles"])
def test_unknown_schema_fields_are_rejected(calibration, section):
    payload = calibration.to_dict()
    target = payload if section is None else payload[section]
    if isinstance(target, list):
        target = target[0]
    target["typo"] = "must not be ignored"
    with pytest.raises(ValueError, match="Invalid calibration schema"):
        SlabCalibration.from_dict(payload)


@pytest.mark.parametrize("field", ["calibration_id", "axes", "roles", "views"])
def test_missing_required_schema_fields_are_rejected(calibration, field):
    payload = calibration.to_dict()
    del payload[field]
    with pytest.raises(ValueError, match="Invalid calibration schema"):
        SlabCalibration.from_dict(payload)


@pytest.mark.parametrize("field", ["axes", "roles", "views"])
def test_malformed_nested_schema_fields_are_rejected(calibration, field):
    payload = calibration.to_dict()
    payload[field] = None
    with pytest.raises(ValueError, match="Invalid calibration schema"):
        SlabCalibration.from_dict(payload)


def test_serialized_calibration_must_be_a_mapping():
    with pytest.raises(ValueError, match="mapping"):
        SlabCalibration.from_dict([])


@pytest.mark.parametrize(
    "values",
    [
        {"name": " "},
        {"direction": (0, 0, 0)},
        {"direction": (2, 0, 0)},
        {"direction": (1, 0)},
        {"direction": (float("nan"), 0, 0)},
        {"direction": (float("inf"), 0, 0)},
        {"direction": (True, 0, 0)},
        {"limits_um": (10, -10)},
        {"limits_um": (0, float("inf"))},
        {"limits_um": (0,)},
        {"reference_um": float("nan")},
        {"controller": None},
        {"hardware_axis": 1},
    ],
)
def test_invalid_axis_calibration_is_rejected(values):
    arguments = {"name": "travel", "direction": (1, 0, 0), "limits_um": (-10, 10)}
    arguments.update(values)
    with pytest.raises(ValueError):
        AxisCalibration(**arguments)


@pytest.mark.parametrize(
    "roles",
    [
        ("fast", "fast", "height", None),
        ("fast", "slow", "height", "height"),
        ("fast", "", "height", None),
        ("fast", "slow", "height", ""),
    ],
)
def test_roles_must_be_distinct_and_nonempty(roles):
    with pytest.raises(ValueError):
        AxisRoles(*roles)


@pytest.mark.parametrize(
    "values",
    [
        {"view_id": ""},
        {"row_vector_um": (2, 0, 0)},
        {"row_vector_um": (1, 1e-12, 0)},
        {"column_vector_um": (0, 0, 0)},
        {"column_vector_um": (1, float("inf"), 0)},
        {"shape": (0, 100)},
        {"shape": (10.5, 100)},
        {"shape": (True, 100)},
        {"shape": (100,)},
        {"crop_pixels": (-1, 0)},
        {"crop_pixels": (50, 0)},
        {"crop_pixels": (0, 50)},
        {"center_um": (0, 0, float("nan"))},
        {"bytes_per_pixel": 0},
        {"bytes_per_pixel": 1.5},
        {"bytes_per_pixel": True},
    ],
)
def test_invalid_view_calibration_is_rejected(values):
    arguments = {
        "view_id": "camera",
        "column_vector_um": (1, 0, 0),
        "row_vector_um": (0, 1, 0),
        "shape": (100, 100),
    }
    arguments.update(values)
    with pytest.raises(ValueError):
        ViewCalibration(**arguments)


def test_axis_basis_must_be_independent_and_well_conditioned(calibration):
    axes = list(calibration.axes)
    for direction in ((0, 0, 1), (0, 1e-12, 1)):
        axes[2] = replace(axes[2], direction=direction)
        with pytest.raises(ValueError, match="independent"):
            replace(calibration, axes=axes)


@pytest.mark.parametrize(
    "values",
    [
        {"calibration_id": ""},
        {"axes": ()},
        {"views": ()},
        {"roles": AxisRoles("wrong", "across", "depth")},
        {"roles": AxisRoles("travel", "across", "depth", "missing")},
        {"encoder_step_um": 0},
        {"encoder_step_um": -1},
        {"encoder_step_um": float("inf")},
        {"encoder_divider_limits": (0, 1)},
        {"encoder_divider_limits": (10, 1)},
        {"encoder_divider_limits": (1, 1.5)},
    ],
)
def test_invalid_aggregate_calibration_is_rejected(calibration, values):
    with pytest.raises(ValueError):
        replace(calibration, **values)


def test_duplicate_axes_and_views_are_rejected(calibration):
    with pytest.raises(ValueError, match="axis names must be unique"):
        replace(calibration, axes=calibration.axes + (calibration.axes[0],))
    with pytest.raises(ValueError, match="view identifiers must be unique"):
        replace(calibration, views=calibration.views * 2)


@pytest.mark.parametrize("alias_index", [1, 2, 3])
def test_configured_roles_cannot_alias_one_physical_axis(calibration, alias_index):
    axes = list(calibration.axes)
    axes[alias_index] = replace(
        axes[alias_index],
        controller=axes[0].controller,
        hardware_axis=axes[0].hardware_axis,
    )
    with pytest.raises(ValueError, match="distinct physical axes"):
        replace(calibration, axes=axes)


@pytest.mark.parametrize(
    "controller,hardware_axis",
    [("other-card", "Z"), ("card1", "other-axis"), ("", "Z"), ("card1", "")],
)
def test_axis_identity_requires_both_controller_and_hardware_axis(
    calibration, controller, hardware_axis
):
    axes = list(calibration.axes)
    axes[1] = replace(axes[1], controller=controller, hardware_axis=hardware_axis)
    result = replace(calibration, axes=axes)
    assert result.axis("across").controller == controller


def test_unused_alias_does_not_conflict_with_selected_roles(calibration):
    alias = replace(calibration.axes[0], name="unused-alias")
    result = replace(calibration, axes=calibration.axes + (alias,))
    assert result.axis("unused-alias").hardware_axis == "Z"


def test_calibration_origin_can_be_outside_current_travel_window() -> None:
    """Relocating a travel window does not redefine the specimen coordinate frame."""
    axis = AxisCalibration("z", (0, 0, 1), (100, 200), reference_um=0)
    assert axis.reference_um == 0
    assert axis.limits_um == (100, 200)
