# Copyright (c) 2021-2026 The University of Texas Southwestern Medical Center.
# All rights reserved. See LICENSE.md for license terms.

"""Shared source-bound timing assumptions for metadata-only slab viewers."""

from __future__ import annotations

import math
from dataclasses import fields, replace
from typing import Any

from navigate.model.slab_export import (
    ReconstructionBinding,
    ReconstructionProfile,
    synthetic_reconstruction_profile,
)
from navigate.model.slab_reader import SavedSlab
from navigate.tools.slab_reconstruction import ReconstructionCalibration, SweepTiming


def check_derived_cameras(source: SavedSlab, optics: dict[str, Any]) -> None:
    """Bind replacement optical vectors to the acquired light paths."""
    if source.manifest.plan.view_timings:
        from navigate.config.slab_instrument import SlabInstrument
        from navigate.model.slab_interleaving import check_optical_bindings

        context = source.manifest.requested_context
        instrument = SlabInstrument.from_dict(context["instrument"])
        check_optical_bindings(instrument.paths_for(context["path_mode"]), optics)
        return
    views = optics["views"]
    serial = source.manifest.confirmed_context.get("camera_serial")
    if len(views) == 1 and serial is not None and views[0]["camera_identity"]:
        if views[0]["camera_identity"] != str(serial):
            raise ValueError(
                "Derived optical camera identity differs from acquired camera"
            )


def viewer_timing_warnings(
    source: SavedSlab, profile: ReconstructionProfile
) -> list[str]:
    """Verify the source clock and quantify any per-view affine approximation."""
    if profile.source_manifest_identity != source.manifest.identity_hash:
        raise ValueError("Reconstruction profile belongs to another acquisition")
    warnings = []
    planned = dict(source.manifest.plan.view_timings)
    if any(
        b.calibration.timing.provenance == "assumed"
        and b.calibration.timing.row_model == "global"
        and b.view_id in planned
        for b in profile.bindings
    ):
        warnings.append(
            "Nominal global-reset geometry includes the per-camera delay. Row-dependent integration and actual trajectory remain uncalibrated."
        )
    for binding in profile.bindings:
        timing = binding.calibration.timing
        if planned:
            exact = planned.get(binding.view_id)
            if exact is None:
                raise ValueError("Viewer timing refers to an unplanned view")
            if timing not in (exact, exact.linearized()):
                if timing.provenance != "measured":
                    raise ValueError(
                        "Viewer timing differs from the frozen camera schedule"
                    )
                # SweepTiming requires an evidence reference for measured values.
                # Only the reconstruction changes. Keep the acquisition immutable.
                differences = [
                    f"{field.name} {getattr(exact, field.name)} → {getattr(timing, field.name)}"
                    for field in fields(SweepTiming)
                    if field.name not in ("provenance", "evidence_reference")
                    and getattr(exact, field.name) != getattr(timing, field.name)
                ]
                detail = ", ".join(differences) or "timing values unchanged"
                warnings.append(
                    f"{binding.view_id}/{binding.channel_id} uses measured timing "
                    f"from {timing.evidence_reference} in place of the frozen plan ({detail})."
                )
        if timing.row_model == "linearized_grouped":
            error = timing.linearization_error_ns
            distance = error * source.manifest.plan.sampling.speed_um_s * 1e-9
            warning = (
                f"{binding.view_id} uses an affine estimate of grouped row timing. "
                f"Maximum error is {error:.9g} ns ({distance:.9g} µm along the scan). "
                "Exact grouped timing is preserved in the acquisition."
            )
            if warning not in warnings:
                warnings.append(warning)
    return warnings


def default_reconstruction_profile(
    source: SavedSlab,
) -> tuple[ReconstructionProfile, list[str]]:
    """Build one source-bound timing policy for metadata-only image projects.

    Parameters
    ----------
    source : SavedSlab
        Verified, leased acquisition with frozen geometry and requested exposure.

    Returns
    -------
    profile : ReconstructionProfile
        Confirmed synthetic timing, or explicitly assumed physical global timing.
    warnings : list of str
        Assumptions to retain in every generated project and viewer description.

    Notes
    -----
    This function reads saved metadata only. It never queries a camera or treats
    planned stage positions as a measured trajectory. A measured or nonaffine
    timing profile must be supplied explicitly by the caller instead.
    """
    if all(item.simulation for item in source.manifest.capabilities):
        profile = synthetic_reconstruction_profile(source)
        if not source.manifest.plan.view_timings or not any(
            b.calibration.timing.row_model == "grouped" for b in profile.bindings
        ):
            return profile, []
        # Only the metadata-only preview needs a linear map. Resampling uses
        # the exact per-row timing returned by synthetic_reconstruction_profile.
        profile = replace(
            profile,
            profile_id="synthetic-affine-grouped-preview",
            bindings=tuple(
                replace(
                    b,
                    calibration=replace(
                        b.calibration, timing=b.calibration.timing.linearized()
                    ),
                )
                for b in profile.bindings
            ),
        )
        return profile, viewer_timing_warnings(source, profile)
    if source.manifest.plan.view_timings:
        timings = dict(source.manifest.plan.view_timings)
        if any(
            t.provenance != "assumed" or t.row_model != "global"
            for t in timings.values()
        ):
            raise ValueError(
                "A physical row-timing profile is required for this source"
            )
        keys = dict.fromkeys(
            (s.view.view_id, s.channel) for s in source.manifest.plan.sweeps
        )
        profile = ReconstructionProfile(
            "nominal-pair-global-reset",
            source.manifest.identity_hash,
            tuple(
                ReconstructionBinding(v, c, ReconstructionCalibration(timings[v]))
                for v, c in keys
            ),
        )
        return profile, viewer_timing_warnings(source, profile)
    exposure = source.manifest.requested_context.get("exposure_time_ms")
    if (
        isinstance(exposure, bool)
        or not isinstance(exposure, (int, float))
        or not math.isfinite(exposure)
        or exposure <= 0
    ):
        raise ValueError(
            "Physical viewing requires a profile or saved exposure_time_ms"
        )
    warning = (
        "Geometric preview only: global exposure timing and zero trigger latency "
        "are assumed from the saved requested exposure. Rolling/grouped row timing "
        "is not corrected; planned encoder positions are not measured trajectories."
    )
    timing = SweepTiming(
        exposure_ns=round(exposure * 1e6),
        provenance="assumed",
        evidence_reference="source_manifest.requested_context.exposure_time_ms",
    )
    keys = dict.fromkeys(
        (s.view.view_id, s.channel) for s in source.manifest.plan.sweeps
    )
    return (
        ReconstructionProfile(
            "geometric-preview-assumed-global-timing",
            source.manifest.identity_hash,
            tuple(
                ReconstructionBinding(view, channel, ReconstructionCalibration(timing))
                for view, channel in keys
            ),
        ),
        [warning],
    )
