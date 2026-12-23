# Copyright (c) 2021-2026 The University of Texas Southwestern Medical Center.
# All rights reserved. See LICENSE.md for license terms.
"""Fit matched bead centers across camera views and fuse a bounded diagnostic ROI."""

from __future__ import annotations

import argparse
from dataclasses import replace
from itertools import product
import json
from pathlib import Path
import shutil
from typing import Any
from uuid import uuid4

import numpy as np

from navigate.model.slab_export import synthetic_reconstruction_profile
from navigate.model.slab_profiles import default_reconstruction_profile
from navigate.model.slab_reader import SavedSlab, open_saved_slab
from navigate.model.slab_registration import TileRegistration, _digest, _SCHEMA
from navigate.model.slab_resampling import CartesianGrid, reconstruct_region
from navigate.tools.slab_derived_optics import DerivedOpticalGeometry
from navigate.tools.slab_optical_geometry import OpticalGeometryDocument
from navigate.tools.slab_reconstruction import SweepTransform


def _rigid(moving: np.ndarray, reference: np.ndarray) -> np.ndarray:
    """Fit a proper rotation and translation in specimen micrometers."""
    a, b = moving.mean(axis=0), reference.mean(axis=0)
    x, y = moving - a, reference - b
    u, singular, vt = np.linalg.svd(x.T @ y)
    if singular[1] <= singular[0] * 1e-8:
        raise ValueError("Use at least three well-separated noncollinear landmarks")
    rotation = vt.T @ u.T
    if np.linalg.det(rotation) < 0:
        vt[-1] *= -1
        rotation = vt.T @ u.T
    matrix = np.eye(4)
    matrix[:3, :3] = rotation
    matrix[:3, 3] = b - rotation @ a
    return matrix


def _geometry(source: SavedSlab) -> DerivedOpticalGeometry:
    document = source.manifest.requested_context.get("optical_geometry")
    if not document:
        raise ValueError("The paired run must include its frozen optical document")
    return DerivedOpticalGeometry(
        source.manifest.identity_hash, OpticalGeometryDocument.from_dict(document)
    )


def _transforms(
    source: SavedSlab, derived: DerivedOpticalGeometry
) -> dict[int, SweepTransform]:
    # Use the exact native row clock even when the viewer requires an
    # affine approximation for grouped rolling readout.
    profile = (
        synthetic_reconstruction_profile(source)
        if all(c.simulation for c in source.manifest.capabilities)
        else default_reconstruction_profile(source)[0]
    )
    return {
        s.attempt.sweep_index: SweepTransform(
            derived.apply(s.sweep, source.manifest.plan.calibration),
            profile.calibration_for(s.sweep),
        )
        for s in source.sweeps
    }


def register_pair(
    source: SavedSlab, landmarks: dict[str, Any], *, max_error_um: float
) -> TileRegistration:
    """Fit one camera correction shared by all paired rows and heights.

    Parameters
    ----------
    source : SavedSlab
        Complete acquisition open under its reader lease.
    landmarks : dict
        Acquisition identity, reference and moving view names, and matching
        fit and optional check points. Each point contains the original sweep
        index and fractional zero-based frame, row and column center indices.
    max_error_um : float
        Reject the fit if any training or held-out residual exceeds this distance.
    """
    if (
        not source.source_complete
        or source.manifest.requested_context.get("path_mode") != "interleaved"
    ):
        raise ValueError("Use a complete interleaved acquisition")
    if not np.isfinite(max_error_um) or max_error_um <= 0:
        raise ValueError("Specify a positive finite error limit")
    if (
        not isinstance(landmarks, dict)
        or landmarks.get("identity_hash") != source.manifest.identity_hash
    ):
        raise ValueError("Landmarks must belong to the selected acquisition")
    views = (landmarks.get("reference"), landmarks.get("moving"))
    if len(set(views)) != 2 or set(views) != {
        s.sweep.view.view_id for s in source.sweeps
    }:
        raise ValueError("Select the two distinct acquired views")
    if len({s.sweep.channel for s in source.sweeps}) != 1:
        raise ValueError("Select a single-channel pair")
    fit = landmarks.get("fit")
    check = landmarks.get("check", [])
    if not isinstance(fit, list) or len(fit) < 3 or not isinstance(check, list):
        raise ValueError("Provide three or more fit pairs and an optional check list")
    derived = _geometry(source)
    transforms = _transforms(source, derived)
    points = []
    for pair in fit + check:
        if not isinstance(pair, list) or len(pair) != 2:
            raise ValueError("Expected a reference/moving landmark pair")
        mapped = []
        for view, point in zip(views, pair):
            if (
                not isinstance(point, list)
                or len(point) != 4
                or type(point[0]) is not int
                or point[0] not in transforms
            ):
                raise ValueError("Use [sweep_index, frame, row, column] landmarks")
            transform = transforms[point[0]]
            if transform.sweep.view.view_id != view:
                raise ValueError("Landmark belongs to the wrong camera")
            if not all(
                type(v) in (int, float) and lo <= v <= hi
                for v, (lo, hi) in zip(point[1:], transform.valid_bounds_zyx)
            ):
                raise ValueError("Landmark outside retained pixel centers")
            mapped.append(transform.map_points([point[1:]])[0])
        points.append(mapped)
    ref, mov = np.asarray(points).transpose(1, 0, 2)
    count = len(fit)
    correction = _rigid(mov[:count], ref[:count])
    residual = np.linalg.norm(
        mov @ correction[:3, :3].T + correction[:3, 3] - ref, axis=1
    )
    if not np.all(residual <= max_error_um):
        raise ValueError(
            f"Worst landmark error {residual.max():.6g} µm exceeds {max_error_um:g} µm"
        )
    profile, _ = default_reconstruction_profile(source)
    registration = TileRegistration.from_dict(
        dict(
            schema=_SCHEMA,
            schema_version=1,
            source_manifest_identity=source.manifest.identity_hash,
            profile_sha256=_digest(profile.to_dict()),
            derived_optics_fingerprint=derived.fingerprint,
            method="Paired rigid landmark fit in specimen XYZ",
            evidence=dict(
                landmarks=landmarks,
                max_error_um=max_error_um,
                fit_errors_um=residual[:count].tolist(),
                check_errors_um=residual[count:].tolist(),
                fit_rms_um=float(np.sqrt(np.mean(residual[:count] ** 2))),
            ),
            entries=[
                dict(
                    sweep_index=s.attempt.sweep_index,
                    sweep_id=str(s.sweep.sweep_id),
                    attempt_id=s.attempt.stream.attempt_id,
                    view_id=s.sweep.view.view_id,
                    channel_id=s.sweep.channel,
                    correction_xyz=(
                        correction if s.sweep.view.view_id == views[1] else np.eye(4)
                    ).tolist(),
                )
                for s in source.sweeps
            ],
        )
    )
    registration.validate_binding(source, profile, derived)
    return registration


def fuse_pair(
    source: SavedSlab, registration: TileRegistration, grid: CartesianGrid, output: Path
) -> None:
    """Write mean intensity and number of contributing views on a requested grid.

    Each camera receives one vote wherever valid, even if several adjacent
    rows from that camera overlap. Missing coverage is NaN, never a black pixel.
    Only a diagnostic region up to 100 million voxels can be requested.
    """
    import zarr

    if grid.voxel_count > 100_000_000:
        raise ValueError("Select a smaller diagnostic fusion region")
    derived = _geometry(source)
    profile, _ = default_reconstruction_profile(source)
    registration.validate_binding(source, profile, derived)
    matrices = registration.corrections()
    transforms = _transforms(source, derived)
    if (
        set(matrices) != set(transforms)
        or not source.source_complete
        or len({s.sweep.channel for s in source.sweeps}) != 1
    ):
        raise ValueError("Require both views and every strip of one complete channel")
    views = sorted({t.sweep.view.view_id for t in transforms.values()})
    if len(views) != 2:
        raise ValueError("Select exactly two views")
    fingerprint = registration.fingerprint
    prepared = {v: [] for v in views}
    for saved in source.reconstruction_sweeps():
        index = saved.attempt.sweep_index
        t = transforms[index]
        if saved.segments:
            if any(
                not np.array_equal(matrices[index], matrices[part.attempt.sweep_index])
                for part in saved.segments
            ):
                raise ValueError(
                    "Paired fusion requires one registration per continuous strip"
                )
            t = replace(
                t, sweep=derived.apply(saved.sweep, source.manifest.plan.calibration)
            )
        t = replace(
            t,
            calibration=replace(
                t.calibration,
                registration_xyz=matrices[index],
                registration_id=fingerprint,
            ),
        )
        prepared[saved.sweep.view.view_id].append((saved, t, *t.bounds_xyz_um))
    if output.exists() or output.is_symlink():
        raise FileExistsError(output)
    staging = output.with_name(f".fusion-{uuid4().hex}")
    staging.mkdir()
    try:
        arrays = zarr.open_group(str(staging), mode="w")
        arrays.attrs.update(
            dict(
                grid=grid.to_dict(),
                views=views,
                registration=registration.to_dict(),
                axes=["z", "y", "x"],
            )
        )
        chunks = tuple(min(n, c) for n, c in zip(grid.shape_zyx, (16, 128, 128)))
        pixels = arrays.create_dataset(
            "mean", shape=grid.shape_zyx, chunks=chunks, dtype="f4", fill_value=np.nan
        )
        coverage = arrays.create_dataset(
            "view_count", shape=grid.shape_zyx, chunks=chunks, dtype="u1"
        )
        for begin in product(*(range(0, n, c) for n, c in zip(grid.shape_zyx, chunks))):
            region = tuple(
                slice(i, min(i + c, n))
                for i, n, c in zip(begin, grid.shape_zyx, chunks)
            )
            shape = tuple(s.stop - s.start for s in region)
            low = (
                np.array(grid.origin_xyz_um)
                + np.array(begin[::-1]) * grid.spacing_xyz_um
            )
            high = low + (np.array(shape[::-1]) - 1) * grid.spacing_xyz_um
            total = np.zeros(shape)
            count = np.zeros(shape, dtype="uint8")
            for view in views:
                sums = np.zeros(shape)
                hits = np.zeros(shape, dtype="uint32")
                for saved, transform, start, stop in prepared[view]:
                    if np.any(high < start) or np.any(low > stop):
                        continue
                    block, valid = reconstruct_region(saved, transform, grid, region)
                    sums[valid] += block[valid]
                    hits[valid] += 1
                valid = hits > 0
                total[valid] += sums[valid] / hits[valid]
                count[valid] += 1
            total[count == 0] = np.nan
            np.divide(total, count, out=total, where=count > 0)
            pixels[region] = total
            coverage[region] = count
        if output.exists() or output.is_symlink():
            raise FileExistsError(output)
        staging.rename(output)
    except BaseException:
        shutil.rmtree(staging)
        raise


def main(argv: list[str] | None = None) -> None:
    """Create a separate registered Neuroglancer package and optional ROI fusion."""
    from navigate.model.slab_neuroglancer import export_optical_reconstruction

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run", type=Path)
    parser.add_argument("landmarks", type=Path)
    parser.add_argument("name")
    parser.add_argument("--max-error-um", type=float, required=True)
    parser.add_argument("--grid", type=Path)
    args = parser.parse_args(argv)
    grid = (
        CartesianGrid.from_dict(json.loads(args.grid.read_bytes()))
        if args.grid
        else None
    )
    with open_saved_slab(args.run) as source:
        registration = register_pair(
            source,
            json.loads(args.landmarks.read_bytes()),
            max_error_um=args.max_error_um,
        )
        optics = _geometry(source).geometry.to_dict()
    package = export_optical_reconstruction(
        args.run, args.name, optics, tile_registration=registration
    )
    print(package)
    if grid:
        with open_saved_slab(args.run) as source:
            fuse_pair(source, registration, grid, package / "fusion.zarr")


if __name__ == "__main__":
    main()
