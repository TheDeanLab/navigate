# Copyright (c) 2021-2026 The University of Texas Southwestern Medical Center.
# All rights reserved. See LICENSE.md for license terms.
"""Compile an encoder-referenced camera schedule without device access."""

from __future__ import annotations

from dataclasses import replace
from math import floor, isclose
from typing import Any, Mapping

from navigate.config.slab_instrument import SlabInstrument
from navigate.model.slab_device_interfaces import stage_line_limit
from navigate.tools.slab_calibration import SlabCalibration
from navigate.tools.slab_geometry import (
    SlabPlan,
    SlabRequest,
    plan_slab,
    resolve_sampling,
)
from navigate.tools.slab_reconstruction import SweepTiming


def check_optical_bindings(
    paths: tuple[dict[str, Any], ...], optics: Mapping[str, Any] | None
) -> None:
    """Reject an optical configuration belonging to another camera or light path."""
    if optics is None:
        return
    views = {view["view_id"]: view for view in optics["views"]}
    for path in paths:
        if path["view_id"] not in views:
            raise ValueError(f"Missing optical view for {path['view_id']}")
        view = views[path["view_id"]]
        for field, identity in (
            ("camera_identity", path["camera"]["serial_number"]),
            ("illumination_arm", path["illumination_arm"]),
            ("detection_arm", path["detection_arm"]),
        ):
            if view[field] and view[field] != identity:
                raise ValueError(f"Optical {field} differs for {path['view_id']}")


def _check_windows(
    timings: Mapping[str, SweepTiming],
    calibration: SlabCalibration,
    period_ns: int,
    guard_ns: int,
    active_ns: Mapping[str, int],
) -> dict[str, int]:
    """Check every rolling exposure, including the wrap to the next encoder edge."""
    gaps = {}
    order = tuple(timings)
    for index, view in enumerate(order):
        timing = timings[view]
        following = timings[order[(index + 1) % len(order)]]
        wrap = period_ns if index == len(order) - 1 else 0
        next_trigger = wrap + following.trigger_delay_ns
        if not timing.trigger_delay_ns < min(next_trigger, period_ns):
            raise ValueError(
                "Camera triggers must be ordered inside one encoder period"
            )
        # Global reset can keep late rows integrating through readout.
        # A measured occupancy extends the clearance check only. It must
        # never shift the nominal sampling midpoint in the reconstruction.
        end = max(
            timing.exposure_end_ns(calibration.view(view).shape[0]),
            timing.trigger_delay_ns
            + timing.trigger_latency_ns
            + active_ns.get(view, 0),
        )
        if end > period_ns:
            raise ValueError(
                f"Final row exposure for {view} exceeds the encoder period"
            )
        gaps[view] = next_trigger + following.trigger_latency_ns - end
        if gaps[view] < guard_ns:
            raise ValueError(
                f"Insufficient exposure guard after {view}'s final row ({gaps[view]} ns available, {guard_ns} ns required)"
            )
    return gaps


def _clearance(
    data: dict[str, Any],
    point: dict[str, float],
    timings: Mapping[str, SweepTiming],
    calibration: SlabCalibration,
    period_ns: int,
) -> tuple[int, dict[str, int]]:
    """Check the earliest permitted next encoder edge, not only nominal cadence."""
    shortest = int(point.get("minimum_period_ns", period_ns))
    active = {
        path["view_id"]: int(point.get(f"{key}_active_ns", 0))
        for key, path in data["paths"].items()
    }
    if (
        any(t.provenance == "assumed" for t in timings.values())
        and data["profile_id"] == "quest-cxp-pair-75-v2"
    ):
        # Commissioning envelope from the Quest global-reset traces.
        # Older installations have no explicit occupancy fields.
        shortest = min(shortest, 20_840_000)
        active = {view: max(span, 9_300_000) for view, span in active.items()}
    return shortest, _check_windows(
        timings, calibration, shortest, data["interleaving"]["guard_ns"], active
    )


def compile_path_plan(
    calibration: SlabCalibration,
    request: SlabRequest,
    instrument: SlabInstrument,
    mode: str,
    exposure_ms: float,
    optics: Mapping[str, Any] | None = None,
    *,
    physical: bool = False,
    native: bool = False,
) -> tuple[SlabPlan, dict[str, float]]:
    """Select one or both paths and freeze each trigger relative to the encoder.

    Parameters
    ----------
    calibration : SlabCalibration
        Specimen reference with optical vectors already compiled per view.
    request : SlabRequest
        Pitch and frame rate are per active camera, including in paired mode.
    instrument : SlabInstrument
        Version-2 path, timing and encoder bindings.
    mode : str
        One of path_a, path_b or interleaved.
    exposure_ms : float
        Integration duration for each sensor row.
    optics : mapping, optional
        Authoring document used to check arm and camera identities.
    physical : bool
        Use nominal hardware timing in the frozen geometry.
    native : bool
        Reserve enough batch capacity for entire uniform row groups.

    Returns
    -------
    plan : SlabPlan
        Immutable shared passes with independent sensor timing.
    point : dict
        Operating point selected after quantizing the mechanical pitch.
    """
    paths = instrument.paths_for(mode)
    data = instrument.to_dict()
    stage = data["stage"]
    if request.timing_mode != "encoder":
        raise ValueError("Named camera paths require encoder timing")
    if any(getattr(calibration.roles, k) != axis for k, axis in stage["axes"].items()):
        raise ValueError("Stage axes differ from the selected instrument profile")
    if not isclose(
        calibration.encoder_step_um or 0, 1000 / stage["encoder_counts_per_mm"]
    ):
        raise ValueError("Calibrated encoder step differs from the instrument profile")
    views = tuple(path["view_id"] for path in paths)
    groups = (views,) if len(paths) > 1 else ()
    if (request.view_ids and request.view_ids != views) or (
        request.view_groups and request.view_groups != groups
    ):
        raise ValueError("Selected views or groups conflict with the camera path order")
    request = replace(request, view_ids=views, view_groups=groups)
    spacing = resolve_sampling(calibration, request).mechanical_spacing_um
    for path in paths:
        view = calibration.view(path["view_id"])
        if view.shape != tuple(path["camera"]["shape"]) or view.bytes_per_pixel != 2:
            raise ValueError(f"Sensor shape or pixel format differs for {view.view_id}")
    check_optical_bindings(paths, optics)
    point = instrument.operating_point(
        request.frame_rate_hz, exposure_ms, spacing_um=spacing
    )
    rate = point["speed_um_s"] / point["spacing_um"]
    request = replace(request, frame_rate_hz=rate)
    interleaving = data["interleaving"]
    # Round once from the actual stage speed. Never accumulate a rounded half-cycle.
    period = 1e9 / rate
    phase_ns = round(
        period * point.get("phase_fraction", interleaving["phase_fraction"])
    )
    timings = {}
    for index, path in enumerate(paths):
        timing = dict(path["timing"])
        if index:
            timing["trigger_delay_ns"] += phase_ns
        timings[path["view_id"]] = SweepTiming(
            exposure_ns=round(exposure_ms * 1e6),
            provenance="assumed" if physical else "synthetic",
            **timing,
        )
    # Fractional periods alternate between the two nearest nanosecond ticks.
    _clearance(data, point, timings, calibration, floor(period))
    plan = plan_slab(calibration, request, view_timings=timings)
    budget = data["motion"]["max_frames"]
    if physical:
        # Never strand a single native row. An odd row count requires room
        # for one group of three. Each camera has its own batch budget.
        rows = 2 + len(plan.slow_positions_um) % 2 if native else 1
        limit = budget // rows
        device_limit = stage_line_limit(stage)
        if device_limit is not None:
            limit = min(limit, device_limit)
        if limit < 2:
            raise ValueError(
                "Camera batch budget must allow at least two frames per row"
            )
        if any(s.frame_count > limit for s in plan.sweeps):
            request = replace(request, segment_frames=limit)
            plan = plan_slab(calibration, request, view_timings=timings)
    if any(s.frame_count > budget for s in plan.sweeps):
        raise ValueError(
            f"Camera sweep exceeds the profile frame limit of {budget} per camera"
        )
    if (
        max(plan.height_positions_um) - min(plan.height_positions_um)
        > data["motion"]["max_height_span_um"]
    ):
        raise ValueError("Height travel exceeds the profile span")
    if "fixed_height_um" in stage and any(
        not isclose(height, stage["fixed_height_um"], abs_tol=1e-8)
        for height in plan.height_positions_um
    ):
        raise ValueError("Selected heights differ from the profile's fixed height")
    return plan, point


def timing_report(
    plan: SlabPlan, mode: str, instrument: SlabInstrument
) -> dict[str, Any]:
    """Report delays from the encoder and signed motion for each scan direction."""
    paths = instrument.paths_for(mode)
    timings = dict(plan.view_timings)
    rate = plan.sampling.frame_rate_hz
    directions = sorted({1 if s.signed_step_um > 0 else -1 for s in plan.sweeps})
    reference = timings[paths[0]["view_id"]].midpoint_ns
    point = instrument.operating_point(
        rate,
        timings[paths[0]["view_id"]].exposure_ns / 1e6,
        spacing_um=plan.sampling.mechanical_spacing_um,
    )
    # Rebuild trigger order explicitly. Manifest timing entries can be sorted by ID.
    ordered = {p["view_id"]: timings[p["view_id"]] for p in paths}
    shortest, gaps = _clearance(
        instrument.to_dict(), point, ordered, plan.calibration, floor(1e9 / rate)
    )
    report = []
    for path in paths:
        view = path["view_id"]
        timing = timings[view]
        rows = plan.calibration.view(view).shape[0]
        report.append(
            {
                "view_id": view,
                "camera_id": path["camera"]["serial_number"],
                "timing": timing.to_dict(),
                "planned_clearance_ns": gaps[view],
                "first_group_midpoint_ns": timing.midpoint_ns,
                "last_exposure_end_ns": timing.exposure_end_ns(rows),
                "row_midpoints_ns": timing.offsets_ns([0, rows - 1], rows).tolist(),
                "first_group_relative_motion_um": {
                    str(direction): direction
                    * plan.sampling.speed_um_s
                    * (timing.midpoint_ns - reference)
                    * 1e-9
                    for direction in directions
                },
            }
        )
    return {
        "path_mode": mode,
        "minimum_period_ns": shortest,
        "encoder_period_ns": round(1e9 / rate),
        "per_camera_hz": rate,
        "aggregate_hz": rate * len(paths),
        "guard_ns": instrument.to_dict()["interleaving"]["guard_ns"],
        "paths": report,
    }
