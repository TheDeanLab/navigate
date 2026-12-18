# Copyright (c) 2021-2026 The University of Texas Southwestern Medical Center.
# All rights reserved. See LICENSE.md for license terms.

"""Shared source-bound timing assumptions for metadata-only slab viewers."""

from __future__ import annotations

import math

from navigate.model.slab_export import (
    ReconstructionBinding,
    ReconstructionProfile,
    synthetic_reconstruction_profile,
)
from navigate.model.slab_reader import SavedSlab
from navigate.tools.slab_reconstruction import ReconstructionCalibration, SweepTiming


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
        return synthetic_reconstruction_profile(source), []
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
