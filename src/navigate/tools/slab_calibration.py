# Copyright (c) 2021-2026 The University of Texas Southwestern Medical Center.
# All rights reserved. See LICENSE.md for license terms.

"""Immutable calibration records for continuous slab geometry.

All distances are micrometers in one common specimen coordinate system. Axis
directions describe the change of the sampled imaging origin for increasing
commanded stage coordinates. Include the inversion between specimen motion in
the laboratory and the coordinates being sampled, as well as controller sign
reversals. No device configuration, movement, or acquisition state is read here.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from math import hypot, isclose, isfinite
from numbers import Integral, Real
from typing import Any

import numpy as np

Vec3 = tuple[float, float, float]
Matrix3 = tuple[Vec3, Vec3, Vec3]
_MAX_CONDITION = 1e10


def _number(value: Any, name: str) -> float:
    """Validate a finite real number without accepting booleans or text."""
    if isinstance(value, bool) or not isinstance(value, Real):
        raise ValueError(f"{name} must be a finite real number")  # noqa: TRY004
    result = float(value)
    if not isfinite(result):
        raise ValueError(f"{name} must be finite")
    return result


def _vector(value: Any, name: str) -> Vec3:
    """Copy a three-component vector into immutable, finite coordinates."""
    try:
        items = tuple(value)
    except TypeError as exc:
        raise ValueError(f"{name} must have three components") from exc
    if len(items) != 3:
        raise ValueError(f"{name} must have three components")
    return (
        _number(items[0], name),
        _number(items[1], name),
        _number(items[2], name),
    )


def _pair(value: Any, name: str, *, minimum: int) -> tuple[int, int]:
    """Copy an integer pair, rejecting rounded or truncated dimensions."""
    try:
        items = tuple(value)
    except TypeError as exc:
        raise ValueError(f"{name} must have two integer components") from exc
    if len(items) != 2 or any(
        isinstance(item, bool) or not isinstance(item, Integral) or item < minimum
        for item in items
    ):
        raise ValueError(f"{name} must have two integers >= {minimum}")
    return int(items[0]), int(items[1])


def _identifier(value: Any, name: str) -> None:
    """Require a nonempty string while preserving the caller's identifiers."""
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} must be a nonempty string")


def _direction(value: Vec3) -> Vec3:
    """Return a unit vector after its magnitude has been validated."""
    length = hypot(*value)
    return value[0] / length, value[1] / length, value[2] / length


@dataclass(frozen=True)
class AxisCalibration:
    """Map one commanded stage axis into specimen coordinates.

    Parameters
    ----------
    name : str
        Logical axis identifier; not an assumed physical X, Y, or Z axis.
    direction : tuple of float
        Unit change of the imaging origin in specimen coordinates per positive
        commanded micrometer. This is a calibrated coordinate mapping, not
        necessarily the laboratory direction of physical specimen motion.
    limits_um : tuple of float
        Inclusive absolute commanded-coordinate limits, lower then upper.
    reference_um : float, optional
        Absolute coordinate at which the view calibration was established.
        This geometric origin may lie outside the current travel limits;
        it is not itself a commanded target.
    controller : str, optional
        Controller/card identity for later hardware resolution.
    hardware_axis : str, optional
        Controller-specific axis identity, independent of ``name``.
    """

    name: str
    direction: Vec3
    limits_um: tuple[float, float]
    reference_um: float = 0.0
    controller: str = ""
    hardware_axis: str = ""

    def __post_init__(self) -> None:
        _identifier(self.name, "Axis name")
        vector = _vector(self.direction, "Axis direction")
        if not isclose(hypot(*vector), 1.0, rel_tol=1e-9, abs_tol=1e-12):
            raise ValueError("Axis direction must be a unit vector")
        object.__setattr__(self, "direction", vector)
        try:
            limits = tuple(self.limits_um)
        except TypeError as exc:
            raise ValueError("Axis limits must have two coordinates") from exc
        if len(limits) != 2:
            raise ValueError("Axis limits must have two coordinates")
        low, high = (_number(value, "Axis limits") for value in limits)
        if low > high:
            raise ValueError("Axis limits must be ordered lower to upper")
        reference = _number(self.reference_um, "Axis reference")
        if not isinstance(self.controller, str) or not isinstance(
            self.hardware_axis, str
        ):
            raise ValueError(  # noqa: TRY004 -- calibration validation uses ValueError
                "Controller and hardware axis identities must be strings"
            )
        object.__setattr__(self, "limits_um", (low, high))
        object.__setattr__(self, "reference_um", reference)


@dataclass(frozen=True)
class AxisRoles:
    """Assign distinct logical stage axes to acquisition roles.

    Parameters
    ----------
    fast, slow, height : str
        Axis names for continuous travel, neighboring rows, and physical sample
        height. These names do not imply image-plane or specimen orientation.
    focus : str or None, optional
        Separate optical adjustment axis; never substitutes for sample height.
    """

    fast: str
    slow: str
    height: str
    focus: str | None = None

    def __post_init__(self) -> None:
        names = (self.fast, self.slow, self.height)
        if self.focus is not None:
            names += (self.focus,)
        for name in names:
            _identifier(name, "Axis role")
        if len(set(names)) != len(names):
            raise ValueError("Fast, slow, height, and focus roles must be distinct")


@dataclass(frozen=True)
class ViewCalibration:
    """Describe a camera image plane at the calibrated stage reference.

    Parameters
    ----------
    view_id : str
        Camera/view identifier.
    column_vector_um, row_vector_um : tuple of float
        Signed specimen displacement per increasing native camera column/row.
        Magnitudes are pixel scales; directions may be oblique and need not be
        perpendicular. They must be linearly independent.
    shape : tuple of int
        Full acquired image shape, in ``(rows, columns)`` order.
    center_um : tuple of float, optional
        Image center in common specimen coordinates at all axis references.
        Pixel center ``(row, column)`` is offset from this center by
        ``row - (rows - 1)/2`` and ``column - (columns - 1)/2`` pixel vectors.
        Coverage includes each retained pixel's half-pixel support at the edge.
    crop_pixels : tuple of int, optional
        Symmetric coverage crop per edge, in ``(rows, columns)`` order. Cropping
        changes usable geometry, not the acquired image shape or storage size.
    bytes_per_pixel : int, optional
        Uncompressed stored bytes per pixel for acquisition-size estimates.
    """

    view_id: str
    column_vector_um: Vec3
    row_vector_um: Vec3
    shape: tuple[int, int]
    center_um: Vec3 = (0.0, 0.0, 0.0)
    crop_pixels: tuple[int, int] = (0, 0)
    bytes_per_pixel: int = 2

    def __post_init__(self) -> None:
        _identifier(self.view_id, "View identifier")
        column = _vector(self.column_vector_um, "Column vector")
        row = _vector(self.row_vector_um, "Row vector")
        for vector in (column, row):
            length = hypot(*vector)
            if length == 0 or not isfinite(length):
                raise ValueError("Camera pixel vectors must have finite nonzero length")
        normalized = np.array((_direction(column), _direction(row))).T
        if np.linalg.cond(normalized) >= _MAX_CONDITION:
            raise ValueError("Camera pixel vectors must be linearly independent")
        shape = _pair(self.shape, "Image shape", minimum=1)
        crop = _pair(self.crop_pixels, "Coverage crop", minimum=0)
        if any(2 * margin >= length for margin, length in zip(crop, shape)):
            raise ValueError("Coverage crop must leave at least one row and column")
        if (
            isinstance(self.bytes_per_pixel, bool)
            or not isinstance(self.bytes_per_pixel, Integral)
            or self.bytes_per_pixel <= 0
        ):
            raise ValueError("Bytes per pixel must be a positive integer")
        object.__setattr__(self, "column_vector_um", column)
        object.__setattr__(self, "row_vector_um", row)
        object.__setattr__(self, "center_um", _vector(self.center_um, "View center"))
        object.__setattr__(self, "shape", shape)
        object.__setattr__(self, "crop_pixels", crop)
        object.__setattr__(self, "bytes_per_pixel", int(self.bytes_per_pixel))
        if not all(
            isfinite(value)
            for value in (self.usable_half_width_um, self.usable_half_height_um)
        ):
            raise ValueError("Usable camera extent must be finite")

    @property
    def usable_half_width_um(self) -> float:
        """Return cropped half-width along the camera column direction."""
        return (
            (self.shape[1] - 2 * self.crop_pixels[1])
            * hypot(*self.column_vector_um)
            / 2
        )

    @property
    def usable_half_height_um(self) -> float:
        """Return cropped half-height along the camera row direction."""
        return (
            (self.shape[0] - 2 * self.crop_pixels[0]) * hypot(*self.row_vector_um) / 2
        )

    @property
    def column_direction(self) -> Vec3:
        """Return the signed unit direction of increasing camera columns."""
        return _direction(self.column_vector_um)

    @property
    def row_direction(self) -> Vec3:
        """Return the signed unit direction of increasing camera rows."""
        return _direction(self.row_vector_um)

    @property
    def normal(self) -> Vec3:
        """Return the unit detection-plane normal, column cross row."""
        column, row = self.column_direction, self.row_direction
        return _direction(
            (
                column[1] * row[2] - column[2] * row[1],
                column[2] * row[0] - column[0] * row[2],
                column[0] * row[1] - column[1] * row[0],
            )
        )


@dataclass(frozen=True)
class SlabCalibration:
    """Versioned, immutable calibration snapshot consumed by the slab planner.

    Parameters
    ----------
    calibration_id : str
        Identifier retained with every derived plan and saved dataset.
    axes : tuple of AxisCalibration
        Available logical axes and calibrated specimen directions.
    roles : AxisRoles
        Assignment of available axes to acquisition roles.
    views : tuple of ViewCalibration
        Calibrated camera planes in the same specimen coordinate system.
    encoder_step_um : float or None, optional
        Fast-axis mechanical distance per encoder count. ``None`` means encoder
        quantization is unavailable; it does not claim an installed encoder.
    encoder_divider_limits : tuple of int, optional
        Inclusive configured divider limits; hardware discovery must validate
        these before acquisition.
    schema_version : int, optional
        Serialization schema version. Version 1 is the only supported version.
    """

    calibration_id: str
    axes: tuple[AxisCalibration, ...]
    roles: AxisRoles
    views: tuple[ViewCalibration, ...]
    encoder_step_um: float | None = None
    encoder_divider_limits: tuple[int, int] = (1, 65534)
    schema_version: int = 1

    def __post_init__(self) -> None:
        _identifier(self.calibration_id, "Calibration identifier")
        if (
            isinstance(self.schema_version, bool)
            or not isinstance(self.schema_version, Integral)
            or self.schema_version != 1
        ):
            raise ValueError("Unsupported calibration schema_version; expected 1")
        if not isinstance(self.roles, AxisRoles):
            raise ValueError(  # noqa: TRY004 -- calibration validation uses ValueError
                "Calibration roles must be an AxisRoles record"
            )
        try:
            axes, views = tuple(self.axes), tuple(self.views)
        except TypeError as exc:
            raise ValueError("Calibration axes and views must be sequences") from exc
        if not axes or not all(isinstance(axis, AxisCalibration) for axis in axes):
            raise ValueError("Calibration axes must contain AxisCalibration records")
        if not views or not all(isinstance(view, ViewCalibration) for view in views):
            raise ValueError("Calibration views must contain ViewCalibration records")
        names = tuple(axis.name for axis in axes)
        if len(set(names)) != len(names):
            raise ValueError("Calibration axis names must be unique")
        identifiers = tuple(view.view_id for view in views)
        if len(set(identifiers)) != len(identifiers):
            raise ValueError("Calibration view identifiers must be unique")
        role_names = (self.roles.fast, self.roles.slow, self.roles.height)
        if self.roles.focus is not None:
            role_names += (self.roles.focus,)
        if any(name not in names for name in role_names):
            raise ValueError("Every configured role must name a calibrated axis")
        physical_axes = [
            (axis.controller, axis.hardware_axis)
            for axis in axes
            if axis.name in role_names
            and axis.controller.strip()
            and axis.hardware_axis.strip()
        ]
        if len(set(physical_axes)) != len(physical_axes):
            raise ValueError("Configured roles must refer to distinct physical axes")
        object.__setattr__(self, "axes", axes)
        object.__setattr__(self, "views", views)
        if np.linalg.cond(np.array(self.stage_basis)) >= _MAX_CONDITION:
            raise ValueError("Fast, slow, and height directions must be independent")
        divider = _pair(self.encoder_divider_limits, "Encoder divider", minimum=1)
        if divider[0] > divider[1]:
            raise ValueError("Encoder divider limits must be ordered lower to upper")
        object.__setattr__(self, "encoder_divider_limits", divider)
        object.__setattr__(self, "schema_version", int(self.schema_version))
        if self.encoder_step_um is not None:
            encoder_step = _number(self.encoder_step_um, "Encoder step")
            if encoder_step <= 0:
                raise ValueError("Encoder step must be positive")
            object.__setattr__(self, "encoder_step_um", encoder_step)

    def axis(self, name: str) -> AxisCalibration:
        """Return a calibrated axis by identifier, raising KeyError if absent."""
        for axis in self.axes:
            if axis.name == name:
                return axis
        raise KeyError(name)

    def view(self, view_id: str) -> ViewCalibration:
        """Return a calibrated view by identifier, raising KeyError if absent."""
        for view in self.views:
            if view.view_id == view_id:
                return view
        raise KeyError(view_id)

    @property
    def stage_basis(self) -> Matrix3:
        """Return matrix rows; columns are fast, slow, and height directions."""
        fast = self.axis(self.roles.fast).direction
        slow = self.axis(self.roles.slow).direction
        height = self.axis(self.roles.height).direction
        return (
            (fast[0], slow[0], height[0]),
            (fast[1], slow[1], height[1]),
            (fast[2], slow[2], height[2]),
        )

    def to_dict(self) -> dict[str, Any]:
        """Return independent JSON-compatible data with an explicit version."""
        return {
            "schema_version": self.schema_version,
            "calibration_id": self.calibration_id,
            "axes": [
                {
                    "name": axis.name,
                    "direction": list(axis.direction),
                    "limits_um": list(axis.limits_um),
                    "reference_um": axis.reference_um,
                    "controller": axis.controller,
                    "hardware_axis": axis.hardware_axis,
                }
                for axis in self.axes
            ],
            "roles": {
                "fast": self.roles.fast,
                "slow": self.roles.slow,
                "height": self.roles.height,
                "focus": self.roles.focus,
            },
            "views": [
                {
                    "view_id": view.view_id,
                    "column_vector_um": list(view.column_vector_um),
                    "row_vector_um": list(view.row_vector_um),
                    "shape": list(view.shape),
                    "center_um": list(view.center_um),
                    "crop_pixels": list(view.crop_pixels),
                    "bytes_per_pixel": view.bytes_per_pixel,
                }
                for view in self.views
            ],
            "encoder_step_um": self.encoder_step_um,
            "encoder_divider_limits": list(self.encoder_divider_limits),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> SlabCalibration:
        """Load an explicitly versioned calibration without inferring a schema.

        Parameters
        ----------
        data : Mapping
            Serialized calibration. Unknown fields, including nested fields,
            are rejected by the record constructors rather than ignored.
        """
        if not isinstance(data, Mapping):
            raise ValueError("Calibration data must be a mapping")  # noqa: TRY004
        if "schema_version" not in data:
            raise ValueError("Calibration data requires an explicit schema_version")
        values = dict(data)
        try:
            values["axes"] = tuple(AxisCalibration(**item) for item in values["axes"])
            values["views"] = tuple(ViewCalibration(**item) for item in values["views"])
            values["roles"] = AxisRoles(**values["roles"])
            return cls(**values)
        except (KeyError, TypeError) as exc:
            raise ValueError(f"Invalid calibration schema: {exc}") from exc
