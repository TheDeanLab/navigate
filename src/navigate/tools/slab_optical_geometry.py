# Copyright (c) 2021-2026 The University of Texas Southwestern Medical Center.
# All rights reserved. See LICENSE.md for license terms.

"""Versioned optical authoring inputs compiled into existing slab geometry.

Angles describe specimen coordinates, never inferred physical up/down. The
nominal XZ preset places the camera row at an explicit angle from +X toward +Z
and its column along +Y before roll and signs. Imported calibrations keep their
measured or provisional vectors exactly; opening an editor does not impose a
45-degree geometry on an existing acquisition.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import date
import hashlib
import json
import math
import re
from numbers import Integral, Real
from typing import Any

import numpy as np

from navigate.tools.slab_calibration import SlabCalibration, ViewCalibration

_VIEW_FIELDS = {
    "view_id",
    "mode",
    "shape",
    "camera_identity",
    "illumination_arm",
    "detection_arm",
    "center_um",
    "row_vector_um",
    "column_vector_um",
    "angle_xz_deg",
    "camera_roll_deg",
    "row_sign",
    "column_sign",
    "row_pixel_size_um",
    "column_pixel_size_um",
    "qualification",
}
_QUALIFICATION_FIELDS = {
    "status",
    "method",
    "date",
    "evidence",
    "rms_error_um",
    "geometry_fingerprint",
}


def _json(value: Any) -> str:
    """Encode detached optical metadata deterministically, rejecting NaN."""
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _fields(value: Any, fields: set[str], name: str) -> dict[str, Any]:
    if not isinstance(value, Mapping) or set(value) != fields:
        raise ValueError(f"{name} requires exactly these fields: {sorted(fields)}")
    return dict(value)


def _number(value: Any, name: str, *, positive: bool = False) -> float:
    if isinstance(value, bool) or not isinstance(value, Real):
        raise ValueError(f"{name} must be a finite number")
    value = float(value)
    if not math.isfinite(value) or (positive and value <= 0):
        raise ValueError(
            f"{name} must be finite" + (" and positive" if positive else "")
        )
    return value


def _vector(value: Any, name: str) -> list[float]:
    if not isinstance(value, (list, tuple)) or len(value) != 3:
        raise ValueError(f"{name} requires three finite coordinates")
    return [_number(item, name) for item in value]


def geometry_fingerprint(view: Mapping[str, Any]) -> str:
    """Return the identity binding for optical qualification.

    Parameters
    ----------
    view : Mapping
        One optical view document. Camera identity, shape, arm assignment and
        all authoring values are bound; qualification annotations are excluded.

    Returns
    -------
    str
        SHA-256 digest for the normalized authoring inputs.
    """
    value = _validate_view(view, check_qualification=False)
    value.pop("qualification")
    return hashlib.sha256(_json(value).encode("utf-8")).hexdigest()


def _compiled_vectors(view: Mapping[str, Any]) -> tuple[list[float], list[float]]:
    if view["mode"] == "vectors":
        return list(view["column_vector_um"]), list(view["row_vector_um"])
    angle, roll = (
        math.radians(view[key]) for key in ("angle_xz_deg", "camera_roll_deg")
    )
    base_row = np.array((math.cos(angle), 0.0, math.sin(angle)))
    base_column = np.array((0.0, 1.0, 0.0))
    # Positive roll is a right-handed rotation around column cross row.
    column = math.cos(roll) * base_column + math.sin(roll) * base_row
    row = -math.sin(roll) * base_column + math.cos(roll) * base_row
    column *= view["column_sign"] * view["column_pixel_size_um"]
    row *= view["row_sign"] * view["row_pixel_size_um"]
    return column.tolist(), row.tolist()


def _validate_view(
    raw: Mapping[str, Any], *, check_qualification: bool = True
) -> dict[str, Any]:
    value = _fields(raw, _VIEW_FIELDS, "Optical view")
    for key in ("view_id", "camera_identity", "illumination_arm", "detection_arm"):
        if not isinstance(value[key], str) or (
            key == "view_id" and not value[key].strip()
        ):
            raise ValueError(
                f"{key} must be text" + (" and nonempty" if key == "view_id" else "")
            )
    if value["mode"] not in ("vectors", "angle_xz"):
        raise ValueError("Optical mode must be vectors or angle_xz")
    for key in ("row_sign", "column_sign"):
        if type(value[key]) is not int or value[key] not in (-1, 1):
            raise ValueError(f"{key} must explicitly be -1 or +1")
    for key in (
        "angle_xz_deg",
        "camera_roll_deg",
        "row_pixel_size_um",
        "column_pixel_size_um",
    ):
        value[key] = _number(value[key], key, positive=key.endswith("pixel_size_um"))
    for key in ("row_vector_um", "column_vector_um", "center_um"):
        value[key] = _vector(value[key], key)
    shape = value["shape"]
    if (
        not isinstance(shape, (list, tuple))
        or len(shape) != 2
        or any(
            isinstance(n, bool) or not isinstance(n, Integral) or n < 1 for n in shape
        )
    ):
        raise ValueError("Optical shape must be positive integer [rows, columns]")
    value["shape"] = [int(n) for n in shape]
    column, row = _compiled_vectors(value)
    ViewCalibration(
        value["view_id"],
        tuple(column),
        tuple(row),
        tuple(value["shape"]),
        tuple(value["center_um"]),
    )

    qualification = _fields(
        value["qualification"], _QUALIFICATION_FIELDS, "Optical qualification"
    )
    if qualification["status"] not in ("imported", "nominal", "measured"):
        raise ValueError("Optical qualification must be imported, nominal or measured")
    for key in ("method", "date", "evidence", "geometry_fingerprint"):
        if not isinstance(qualification[key], str):
            raise ValueError(f"Qualification {key} must be text")
    if qualification["date"]:
        if not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", qualification["date"]):
            raise ValueError("Optical qualification date must be YYYY-MM-DD")
        try:
            date.fromisoformat(qualification["date"])
        except ValueError as error:
            raise ValueError("Optical qualification date must be YYYY-MM-DD") from error
    if qualification["rms_error_um"] is not None:
        qualification["rms_error_um"] = _number(
            qualification["rms_error_um"], "rms_error_um"
        )
        if qualification["rms_error_um"] < 0:
            raise ValueError("Optical RMS error must be nonnegative")
    value["qualification"] = qualification
    if check_qualification and qualification["status"] == "measured":
        if (
            any(
                not qualification[key].strip() for key in ("method", "date", "evidence")
            )
            or qualification["rms_error_um"] is None
            or not value["camera_identity"].strip()
        ):
            raise ValueError(
                "Measured optics require camera identity, method, date, evidence and RMS error"
            )
        if qualification["geometry_fingerprint"] != geometry_fingerprint(value):
            raise ValueError(
                "Optical geometry or camera identity changed; measured qualification is invalid"
            )
    return value


@dataclass(frozen=True)
class OpticalGeometryDocument:
    """Detached authoring snapshot, independent of acquisition hardware."""

    configuration_json: str

    def __post_init__(self) -> None:
        values = _fields(
            json.loads(self.configuration_json),
            {"schema_version", "geometry_id", "views"},
            "Optical geometry",
        )
        if type(values["schema_version"]) is not int or values["schema_version"] != 1:
            raise ValueError("Unsupported optical geometry schema_version")
        if (
            not isinstance(values["geometry_id"], str)
            or not values["geometry_id"].strip()
        ):
            raise ValueError("Optical geometry_id must be nonempty text")
        if not isinstance(values["views"], list) or not values["views"]:
            raise ValueError("Optical geometry requires at least one view")
        views = [_validate_view(view) for view in values["views"]]
        if len({view["view_id"] for view in views}) != len(views):
            raise ValueError("Optical view identities must be unique")
        values["views"] = views
        object.__setattr__(self, "configuration_json", _json(values))

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> OpticalGeometryDocument:
        """Load and validate an explicitly versioned optical document."""
        if not isinstance(value, Mapping):
            raise ValueError("Optical geometry must be a mapping")
        return cls(_json(dict(value)))

    def to_dict(self) -> dict[str, Any]:
        """Return detached JSON-compatible authoring and provenance fields."""
        return json.loads(self.configuration_json)

    @property
    def fingerprint(self) -> str:
        """Return a stable digest for the complete saved optical document."""
        return hashlib.sha256(self.configuration_json.encode("utf-8")).hexdigest()

    def compile(
        self,
        calibration: SlabCalibration,
        *,
        camera_identities: Mapping[str, str] | None = None,
    ) -> SlabCalibration:
        """Compile views while preserving stage references, limits and roles.

        Parameters
        ----------
        calibration : SlabCalibration
            Existing stage/specimen reference and image geometry.
        camera_identities : Mapping[str, str], optional
            Confirmed camera identity per view. If provided, every view must
            exist and any declared optical camera identity must match.

        Returns
        -------
        SlabCalibration
            Immutable calibration with compiled camera pixel vectors. The
            original object is never modified.
        """
        if not isinstance(calibration, SlabCalibration):
            raise TypeError("Compile optics against a SlabCalibration")
        values = self.to_dict()
        views = {view["view_id"]: view for view in values["views"]}
        if set(views) != {view.view_id for view in calibration.views}:
            raise ValueError(
                "Optical view identities disagree with the slab calibration"
            )
        compiled = []
        for existing in calibration.views:
            view = views[existing.view_id]
            if tuple(view["shape"]) != existing.shape:
                raise ValueError(
                    f"Camera shape changed for {existing.view_id}; update optical calibration"
                )
            if camera_identities is not None and (
                existing.view_id not in camera_identities
                or (
                    view["camera_identity"]
                    and view["camera_identity"] != camera_identities[existing.view_id]
                )
            ):
                raise ValueError(
                    f"Camera identity changed for {existing.view_id}; update optical calibration"
                )
            column, row = _compiled_vectors(view)
            compiled.append(
                replace(
                    existing,
                    column_vector_um=tuple(column),
                    row_vector_um=tuple(row),
                    center_um=tuple(view["center_um"]),
                )
            )
        if tuple(compiled) == calibration.views:
            return calibration
        return replace(
            calibration,
            calibration_id=f"{values['geometry_id']}:optical:{self.fingerprint[:12]}",
            views=tuple(compiled),
        )


def default_optical_geometry(calibration: SlabCalibration) -> dict[str, Any]:
    """Create editable optical provenance without changing imported vectors.

    Parameters
    ----------
    calibration : SlabCalibration
        Existing version-1 slab calibration, which may be provisional.

    Returns
    -------
    dict[str, Any]
        Versioned optical authoring document marked imported, not measured.
    """
    views = []
    for view in calibration.views:
        views.append(
            {
                "view_id": view.view_id,
                "mode": "vectors",
                "shape": list(view.shape),
                "camera_identity": "",
                "illumination_arm": "",
                "detection_arm": "",
                "center_um": list(view.center_um),
                "row_vector_um": list(view.row_vector_um),
                "column_vector_um": list(view.column_vector_um),
                "angle_xz_deg": -45.0,
                "camera_roll_deg": 0.0,
                "row_sign": 1,
                "column_sign": 1,
                "row_pixel_size_um": math.hypot(*view.row_vector_um),
                "column_pixel_size_um": math.hypot(*view.column_vector_um),
                "qualification": {
                    "status": "imported",
                    "method": "",
                    "date": "",
                    "evidence": "",
                    "rms_error_um": None,
                    "geometry_fingerprint": "",
                },
            }
        )
    return OpticalGeometryDocument.from_dict(
        {"schema_version": 1, "geometry_id": calibration.calibration_id, "views": views}
    ).to_dict()
