# Copyright (c) 2021-2026 The University of Texas Southwestern Medical Center.
# All rights reserved. See LICENSE.md for license terms.

"""Explicit optical reinterpretation of acquired strips without replanning motion.

Derived geometry belongs to a separate reconstruction artifact. The immutable
acquisition calibration and trajectory remain the source of stage positions,
image centers, scan signs, frame identities, padding, and crops.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, replace
import hashlib
import json
from typing import Any

from navigate.tools.slab_calibration import SlabCalibration
from navigate.tools.slab_geometry import SweepPlan
from navigate.tools.slab_optical_geometry import OpticalGeometryDocument

_SCHEMA = "navigate.slab.derived-optics"
_METHOD = "replace_camera_basis_preserve_trajectory"


@dataclass(frozen=True)
class DerivedOpticalGeometry:
    """Acquisition-bound camera-basis override for a separate reconstruction.

    Parameters
    ----------
    source_manifest_identity : str
        SHA-256 identity of the immutable source acquisition. The caller must
        compare this value with the opened source before applying the override.
    geometry : OpticalGeometryDocument
        Explicit per-view optical vectors and their qualification provenance.
        Camera centers and shapes must match the source; only row and column
        vectors may change. Nominal values remain nominal, not measured.
    """

    source_manifest_identity: str
    geometry: OpticalGeometryDocument

    def __post_init__(self) -> None:
        identity = self.source_manifest_identity
        if (
            not isinstance(identity, str)
            or len(identity) != 64
            or any(character not in "0123456789abcdef" for character in identity)
        ):
            raise ValueError("Derived optics require a 64-character source identity")
        if not isinstance(self.geometry, OpticalGeometryDocument):
            raise TypeError("Derived optics require an OpticalGeometryDocument")

    def to_dict(self) -> dict[str, Any]:
        """Return detached, versioned processing metadata without raw mutations."""
        return {
            "schema": _SCHEMA,
            "schema_version": 1,
            "method": _METHOD,
            "source_manifest_identity": self.source_manifest_identity,
            "optical_geometry": self.geometry.to_dict(),
        }

    @property
    def fingerprint(self) -> str:
        """Return the SHA-256 binding for these explicit processing assumptions."""
        encoded = json.dumps(
            self.to_dict(), sort_keys=True, separators=(",", ":"), allow_nan=False
        )
        return hashlib.sha256(encoded.encode("utf-8")).hexdigest()

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> DerivedOpticalGeometry:
        """Load a strict schema without guessing geometry or processing method."""
        if not isinstance(value, Mapping) or set(value) != {
            "schema",
            "schema_version",
            "method",
            "source_manifest_identity",
            "optical_geometry",
        }:
            raise ValueError("Invalid derived optical geometry fields")
        if (
            value["schema"] != _SCHEMA
            or type(value["schema_version"]) is not int
            or value["schema_version"] != 1
            or value["method"] != _METHOD
        ):
            raise ValueError("Unsupported derived optical geometry convention")
        return cls(
            value["source_manifest_identity"],
            OpticalGeometryDocument.from_dict(value["optical_geometry"]),
        )

    def apply(self, sweep: SweepPlan, calibration: SlabCalibration) -> SweepPlan:
        """Replace camera sampling vectors while preserving every trajectory field.

        Parameters
        ----------
        sweep : SweepPlan
            Original acquired sweep with its frozen camera view and image center.
        calibration : SlabCalibration
            Original source calibration, not a recalculated slab plan.

        Returns
        -------
        SweepPlan
            Separate immutable sweep differing only in camera row/column vectors.
            Timing, saved-image flips, and complete volume invertibility remain
            checked by the existing reconstruction transform.
        """
        if not isinstance(sweep, SweepPlan) or not isinstance(
            calibration, SlabCalibration
        ):
            raise TypeError("Apply derived optics to a SweepPlan and SlabCalibration")
        try:
            original = calibration.view(sweep.view.view_id)
        except KeyError as error:
            raise ValueError("Sweep view is missing from source calibration") from error
        if sweep.view != original:
            raise ValueError("Sweep view differs from the frozen source calibration")
        compiled = self.geometry.compile(calibration)
        for source_view, derived_view in zip(calibration.views, compiled.views):
            if derived_view.center_um != source_view.center_um:
                raise ValueError("Derived optics must preserve camera centers")
        view = compiled.view(original.view_id)
        return replace(
            sweep,
            view=replace(
                original,
                row_vector_um=view.row_vector_um,
                column_vector_um=view.column_vector_um,
            ),
        )
