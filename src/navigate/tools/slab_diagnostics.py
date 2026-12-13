# Copyright (c) 2021-2026 The University of Texas Southwestern Medical Center.
# All rights reserved. See LICENSE.md for license terms.

"""Read-only sampling and conservative overlap feedback for slab planning.

These reports use the same projected usable-field construction as the planner.
They describe a native sheared sampling lattice, never an invented orthogonal
output voxel size. No devices, files, stage coordinates or settings are changed.
"""

from __future__ import annotations

from hashlib import sha256
import json
from math import hypot
from typing import Any, Sequence

import numpy as np

from navigate.tools.slab_calibration import SlabCalibration
from navigate.tools.slab_geometry import (
    SlabPlan,
    SlabRequest,
    _TOL,
    _sampling,
    _usable_rectangle,
)

_MAX_PAIRS = 200
_SUPPORT_CONVENTION = (
    "Common conservative usable rectangle in stage-role coordinates; camera "
    "support uses retained pixel-cell edges, not outer pixel centers. Swept "
    "support spans the first to last retained frame centers, excluding padding. "
    "Overlap percentages describe this guaranteed field, not a bounding-box "
    "intersection or an image-registration quality measurement."
)


def _axis_report(
    extent: float,
    fraction: float,
    positions: Sequence[float] | None,
    reference_um: float = 0.0,
) -> dict[str, Any]:
    """Describe spatially adjacent positions while retaining original indices."""
    report: dict[str, Any] = {
        "requested_percent": 100.0 * fraction,
        "usable_extent_um": extent,
        "max_step_um": extent * (1.0 - fraction),
        "position_count": None if positions is None else len(positions),
        "positions_um": (
            None if positions is None else list(positions[: _MAX_PAIRS + 1])
        ),
        "positions_truncated": positions is not None
        and len(positions) > _MAX_PAIRS + 1,
        "pairs": [],
        "pairs_truncated": positions is not None and len(positions) > _MAX_PAIRS + 1,
        "pair_count": None if positions is None else max(0, len(positions) - 1),
        "pair_order": "spatial_position",
        "minimum_percent": None,
        "minimum_um": None,
        "sufficient": None,
        "first_insufficient_pair": None,
    }
    if positions is None or len(positions) < 2:
        return report
    # Match the planner's subtraction order, including floating-point behavior
    # for distant stage references. Otherwise a boundary rejection can disagree
    # with its diagnostic report and lose the failing pair.
    ordered = sorted(
        ((i, value - reference_um) for i, value in enumerate(positions)),
        key=lambda item: item[1],
    )
    for (first_index, first), (second_index, second) in zip(ordered, ordered[1:]):
        step = float(second - first)
        overlap = extent - step
        percent = 100.0 * overlap / extent
        sufficient = step <= report["max_step_um"] + _TOL
        pair = {
            "first_index": first_index,
            "second_index": second_index,
            "first_um": float(positions[first_index]),
            "second_um": float(positions[second_index]),
            "step_um": step,
            "overlap_um": overlap,
            "overlap_percent": percent,
            "sufficient": sufficient,
        }
        if len(report["pairs"]) < _MAX_PAIRS:
            report["pairs"].append(pair)
        if report["minimum_um"] is None or overlap < report["minimum_um"]:
            report["minimum_um"] = overlap
            report["minimum_percent"] = percent
        if not sufficient and report["first_insufficient_pair"] is None:
            report["first_insufficient_pair"] = pair
    report["sufficient"] = report["first_insufficient_pair"] is None
    return report


def geometry_diagnostics(
    calibration: SlabCalibration, request: SlabRequest
) -> dict[str, Any]:
    """Describe sampling and allowed steps before a complete plan is possible.

    Parameters
    ----------
    calibration : SlabCalibration
        Calibration with the selected optical document already compiled into
        its camera vectors. Stage-role mappings and references are preserved.
    request : SlabRequest
        Valid sampling and overlap intent. Requested volume coverage and stage
        travel are not checked here. Explicit height coordinates are inspected
        without rejecting insufficient overlap; automatic positions await a
        completed plan.

    Returns
    -------
    dict
        JSON-compatible report. Each overlap pair retains its original list
        indices but pairs are spatial neighbors, not necessarily consecutive
        acquisitions. No-neighbor and not-yet-planned overlaps are ``None``.
        Long reports retain global minima and the first failing pair while
        truncating the displayed position and pair lists.

    Notes
    -----
    A positive fast-step vector describes the canonical stage direction.
    Reverse scans change the acquired frame direction, not the pixel scale or
    plane spacing. Output reconstruction voxel sizes are deliberately absent:
    they cannot change acquired physical overlap.
    """
    if not isinstance(calibration, SlabCalibration):
        raise TypeError("Geometry feedback requires a SlabCalibration")
    if not isinstance(request, SlabRequest):
        raise TypeError("Geometry feedback requires a SlabRequest")
    try:
        views = (
            tuple(calibration.view(name) for name in request.view_ids)
            if request.view_ids
            else calibration.views
        )
    except KeyError as error:
        raise ValueError(f"Selected view is not calibrated: {error.args[0]}") from error
    sampling = _sampling(calibration, request, views)
    width, height, origin = _usable_rectangle(calibration, views)
    normal_spacings = dict(sampling.normal_spacings_um)
    fast_step = (
        np.asarray(calibration.axis(calibration.roles.fast).direction)
        * sampling.mechanical_spacing_um
    )
    descriptors = []
    for view in views:
        view_width, view_height, _ = _usable_rectangle(calibration, (view,))
        descriptors.append(
            {
                "view_id": view.view_id,
                "shape": list(view.shape),
                "crop_pixels": list(view.crop_pixels),
                "row_pixel_size_um": hypot(*view.row_vector_um),
                "column_pixel_size_um": hypot(*view.column_vector_um),
                "row_vector_um": list(view.row_vector_um),
                "column_vector_um": list(view.column_vector_um),
                "positive_fast_step_vector_um": fast_step.tolist(),
                "normal_spacing_um": normal_spacings[view.view_id],
                "usable_slow_um": view_width,
                "usable_height_um": view_height,
            }
        )
    return {
        "schema_version": 1,
        "calibration_id": calibration.calibration_id,
        "calibration_fingerprint": sha256(
            json.dumps(
                calibration.to_dict(),
                allow_nan=False,
                sort_keys=True,
                separators=(",", ":"),
            ).encode("utf-8")
        ).hexdigest(),
        "support_convention": _SUPPORT_CONVENTION,
        "placement": "intent",
        "sampling": {
            "requested_spacing_um": request.spacing_um,
            "spacing_mode": request.spacing_mode,
            "mechanical_spacing_um": sampling.mechanical_spacing_um,
            "normal_spacings_um": normal_spacings,
            "frame_rate_hz": sampling.frame_rate_hz,
            "speed_um_s": sampling.speed_um_s,
            "encoder_divider": sampling.encoder_divider,
        },
        "views": descriptors,
        "usable_footprint": {
            "slow_um": width,
            "height_um": height,
            "role_origin_um": list(origin),
        },
        "overlap": {
            "slow": _axis_report(width, request.slow_overlap, None),
            "height": _axis_report(
                height,
                request.height_overlap,
                request.height_positions_um if request.height_positions_um else None,
                calibration.axis(calibration.roles.height).reference_um,
            ),
        },
    }


def plan_diagnostics(plan: SlabPlan) -> dict[str, Any]:
    """Describe achieved geometric overlap for an immutable completed plan.

    Parameters
    ----------
    plan : SlabPlan
        A validated plan, including actual automatic or explicit placements.

    Returns
    -------
    dict
        The same report schema as ``geometry_diagnostics``, populated with the
        frozen row and height positions. These are planned coordinates, not
        hardware-readback measurements or image-based registration results.
    """
    if not isinstance(plan, SlabPlan):
        raise TypeError("Plan feedback requires a SlabPlan")
    report = geometry_diagnostics(plan.calibration, plan.request)
    report["placement"] = "planned"
    report["overlap"] = {
        "slow": _axis_report(
            plan.usable_width_um,
            plan.request.slow_overlap,
            plan.slow_positions_um,
            plan.calibration.axis(plan.calibration.roles.slow).reference_um,
        ),
        "height": _axis_report(
            plan.usable_height_um,
            plan.request.height_overlap,
            plan.height_positions_um,
            plan.calibration.axis(plan.calibration.roles.height).reference_um,
        ),
    }
    return report
