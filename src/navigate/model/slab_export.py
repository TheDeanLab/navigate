# Copyright (c) 2021-2026 The University of Texas Southwestern Medical Center.
# All rights reserved. See LICENSE.md for license terms.

"""Offline, calibrated slab reconstruction and portable export entry point.

Run ``python -m navigate.model.slab_export --help`` from the project environment.
All source validation, interpolation and output IO belong outside the acquisition
timing path. Raw source attempts are preserved and remain independently usable.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass, replace
from itertools import product
from math import prod
from pathlib import Path
from typing import Any, Callable, cast

import numpy as np
import zarr

from navigate import __commit__, __version__
from navigate.model.slab_manifest import (
    _atomic_json,
    _read_json,
    _sync_directory,
    load_slab_manifest,
)
from navigate.model.slab_reader import SavedSlab, SavedSweep, open_saved_slab
from navigate.model.slab_resampling import (
    CartesianGrid,
    ReconstructionCancelled,
    ResamplingOptions,
    grid_for_transform,
    reconstruct_region,
)
from navigate.tools.slab_derived_optics import DerivedOpticalGeometry
from navigate.tools.slab_geometry import SweepPlan
from navigate.tools.slab_optical_geometry import OpticalGeometryDocument
from navigate.tools.slab_reconstruction import (
    ReconstructionCalibration,
    SweepTiming,
    SweepTransform,
)


@dataclass(frozen=True)
class ReconstructionBinding:
    """Explicit timing, saved-image flips and registration for one view/channel."""

    view_id: str
    channel_id: str
    calibration: ReconstructionCalibration

    def __post_init__(self) -> None:
        for name in ("view_id", "channel_id"):
            value = getattr(self, name)
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"{name} must be a nonempty identifier")
        if not isinstance(self.calibration, ReconstructionCalibration):
            raise TypeError("Binding requires a reconstruction calibration")

    def to_dict(self) -> dict[str, Any]:
        """Return an independent, versioned calibration description."""
        return {
            "view_id": self.view_id,
            "channel_id": self.channel_id,
            "calibration": self.calibration.to_dict(),
        }


@dataclass(frozen=True)
class ReconstructionProfile:
    """Frozen processing settings bound to one immutable acquisition identity."""

    profile_id: str
    source_manifest_identity: str
    bindings: tuple[ReconstructionBinding, ...]
    schema_version: int = 1

    def __post_init__(self) -> None:
        if type(self.schema_version) is not int or self.schema_version != 1:
            raise ValueError("Unsupported reconstruction profile version")
        if not isinstance(self.profile_id, str) or not self.profile_id.strip():
            raise ValueError("Profile ID must be nonempty")
        identity = self.source_manifest_identity
        if (
            not isinstance(identity, str)
            or len(identity) != 64
            or any(character not in "0123456789abcdef" for character in identity)
        ):
            raise ValueError(
                "Profile requires the acquisition's immutable identity hash"
            )
        values = tuple(self.bindings)
        if not values or any(
            not isinstance(item, ReconstructionBinding) for item in values
        ):
            raise ValueError("Profile requires explicit view/channel calibrations")
        if len({(item.view_id, item.channel_id) for item in values}) != len(values):
            raise ValueError("Profile contains duplicate view/channel bindings")
        object.__setattr__(self, "bindings", values)

    def calibration_for(self, sweep: SweepPlan) -> ReconstructionCalibration:
        """Return an exact binding; missing channels/views never inherit silently."""
        for binding in self.bindings:
            if (binding.view_id, binding.channel_id) == (
                sweep.view.view_id,
                sweep.channel,
            ):
                return binding.calibration
        raise ValueError(
            f"No reconstruction calibration for {sweep.view.view_id}/{sweep.channel}"
        )

    def to_dict(self) -> dict[str, Any]:
        """Serialize the processing profile without mutable record references."""
        return {
            "schema_version": self.schema_version,
            "profile_id": self.profile_id,
            "source_manifest_identity": self.source_manifest_identity,
            "bindings": [binding.to_dict() for binding in self.bindings],
        }

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> ReconstructionProfile:
        """Load a strict profile without assuming missing timing or axis conventions."""
        fields = dict(value)
        if set(fields) != {
            "schema_version",
            "profile_id",
            "source_manifest_identity",
            "bindings",
        }:
            raise ValueError("Invalid reconstruction profile fields")
        bindings = []
        for item in fields["bindings"]:
            if not isinstance(item, Mapping) or set(item) != {
                "view_id",
                "channel_id",
                "calibration",
            }:
                raise ValueError("Invalid reconstruction binding fields")
            item = cast(Mapping[str, Any], item)
            bindings.append(
                ReconstructionBinding(
                    item["view_id"],
                    item["channel_id"],
                    ReconstructionCalibration.from_dict(item["calibration"]),
                )
            )
        fields["bindings"] = tuple(bindings)
        return cls(**fields)


def synthetic_reconstruction_profile(source: SavedSlab) -> ReconstructionProfile:
    """Use only confirmed simulator timing; physical camera timing is never guessed."""
    confirmed = source.manifest.confirmed_context
    config = confirmed.get("synthetic_config")
    if confirmed.get("simulation") is not True or not all(
        item.simulation for item in source.manifest.capabilities
    ):
        raise ValueError(
            "An explicit reconstruction profile is required for this source"
        )
    keys = tuple(
        dict.fromkeys(
            (sweep.view.view_id, sweep.channel) for sweep in source.manifest.plan.sweeps
        )
    )
    view_configs = confirmed.get("synthetic_view_configs")
    if view_configs is not None:
        if not isinstance(view_configs, dict) or set(view_configs) != {
            view for view, _ in keys
        }:
            raise ValueError(
                "Confirmed synthetic timing must cover every selected view"
            )
    elif source.manifest.plan.request.view_groups or source.manifest.plan.view_timings:
        raise ValueError(
            "Grouped acquisition requires confirmed per-view timing "
            "or an explicit profile"
        )
    timings = {}
    planned = dict(source.manifest.plan.view_timings)
    if planned:
        for sweep, capability in zip(
            source.manifest.plan.sweeps, source.manifest.capabilities
        ):
            settings = view_configs[sweep.view.view_id]
            if (
                not isinstance(settings, dict)
                or settings.get("camera_id") != capability.camera_id
            ):
                raise ValueError(
                    "Confirmed camera identity differs from the saved stream"
                )
    for view, _ in keys:
        settings = config if view_configs is None else view_configs[view]
        if not isinstance(settings, dict) or not {
            "exposure_ns",
            "row_interval_ns",
        } <= set(settings):
            raise ValueError(
                "An explicit reconstruction profile is required for this source"
            )
        if planned:
            timing = SweepTiming.from_dict(settings.get("timing"))
            if (
                timing != planned[view]
                or timing.provenance != "synthetic"
                or timing.exposure_ns != settings["exposure_ns"]
                or timing.row_interval_ns != settings["row_interval_ns"]
            ):
                raise ValueError("Confirmed camera timing differs from the saved plan")
            timings[view] = timing
            continue
        timings[view] = SweepTiming(
            exposure_ns=settings["exposure_ns"],
            row_interval_ns=settings["row_interval_ns"],
            row_model="linear" if settings["row_interval_ns"] else "global",
            provenance="synthetic",
            evidence_reference=(
                "source_manifest.confirmed_context.synthetic_config"
                if view_configs is None
                else f"source_manifest.confirmed_context.synthetic_view_configs.{view}"
            ),
        )
    return ReconstructionProfile(
        "confirmed-synthetic-timing",
        source.manifest.identity_hash,
        tuple(
            ReconstructionBinding(
                view, channel, ReconstructionCalibration(timings[view])
            )
            for view, channel in keys
        ),
    )


@dataclass(frozen=True)
class SlabExportResult:
    """Output completion and source coverage remain distinct."""

    status: str
    output_directory: str
    completed_volumes: int
    planned_volumes: int
    source_complete: bool
    error: str | None = None

    @property
    def complete(self) -> bool:
        """Whether all source coverage and requested output volumes are complete."""
        return self.status == "complete" and self.source_complete

    def to_dict(self) -> dict[str, Any]:
        """Return a detached CLI or worker status record."""
        return asdict(self)


def _notify(callback: Callable[[dict[str, Any]], None] | None, **value: Any) -> None:
    if callback is not None:
        try:
            callback(value)
        except Exception:
            logging.getLogger(__name__).debug("Export observer failed", exc_info=True)


def _cancel(cancelled: Callable[[], bool] | None) -> None:
    if cancelled is not None and cancelled():
        raise ReconstructionCancelled("Slab export cancelled")


def _sync_tree(root: Path) -> None:
    """Flush completed Zarr output before publishing its completion checkpoint."""
    for directory, _, files in os.walk(root, topdown=False):
        folder = Path(directory)
        if folder.is_symlink():
            raise ValueError("Output directory became symbolic")
        for name in files:
            path = folder / name
            if path.is_symlink():
                raise ValueError("Output file became symbolic")
            with path.open("r+b") as stream:
                os.fsync(stream.fileno())
        _sync_directory(folder)


def _ngff(grid: CartesianGrid, name: str) -> list[dict[str, Any]]:
    """Describe one Cartesian image using OME-NGFF 0.4 Z/Y/X conventions."""
    return [
        {
            "version": "0.4",
            "name": name,
            "axes": [
                {"name": axis, "type": "space", "unit": "micrometer"} for axis in "zyx"
            ],
            "datasets": [
                {
                    "path": "0",
                    "coordinateTransformations": [
                        {
                            "type": "scale",
                            "scale": list(reversed(grid.spacing_xyz_um)),
                        },
                        {
                            "type": "translation",
                            "translation": list(reversed(grid.origin_xyz_um)),
                        },
                    ],
                }
            ],
        }
    ]


def _volume_description(
    source: SavedSweep, transform: SweepTransform, grid: CartesianGrid | None
) -> dict[str, Any]:
    return {
        "sweep_index": source.attempt.sweep_index,
        "stream": asdict(source.attempt.stream),
        "height_index": source.sweep.height_index,
        "row_index": source.sweep.row_index,
        "view_id": source.sweep.view.view_id,
        "channel_id": source.sweep.channel,
        "raw_shape_zyx": list(source.shape_zyx),
        **(
            {
                "segment_sweep_indices": [
                    part.attempt.sweep_index for part in source.segments
                ]
            }
            if source.segments
            else {}
        ),
        "raw_dtype": source.dtype.str,
        "transform": transform.to_dict(),
        "grid": None if grid is None else grid.to_dict(),
    }


def _bounded_chunks(
    shape: tuple[int, int, int],
    requested: tuple[int, int, int],
    itemsize: int,
    budget: int,
) -> tuple[int, int, int]:
    """Reserve storage copies and caches separately from interpolation buffers."""
    cost = 4 * itemsize + 4
    if budget < cost:
        raise ValueError("Working memory cannot hold one storage voxel")
    chunks = [min(size, chunk) for size, chunk in zip(shape, requested)]
    while prod(chunks) * cost > budget:
        axis = max(range(3), key=lambda index: chunks[index])
        chunks[axis] = max(1, chunks[axis] // 2)
    return chunks[0], chunks[1], chunks[2]


def export_slab(
    source_path: str | Path,
    output_directory: str | Path,
    *,
    profile: ReconstructionProfile | None = None,
    derived_optics: DerivedOpticalGeometry | None = None,
    sweep_indices: Sequence[int] | None = None,
    format: str = "zarr",
    mode: str = "reconstructed",
    spacing_xyz_um: tuple[float, float, float] | None = None,
    options: ResamplingOptions | None = None,
    incomplete_policy: str = "reject",
    max_output_bytes: int = 1 << 40,
    raw_downsample_zyx: tuple[int, int, int] = (1, 1, 1),
    resolution_factors_xyz: Sequence[tuple[int, int, int]] = ((1, 1, 1),),
    cancelled: Callable[[], bool] | None = None,
    progress: Callable[[dict[str, Any]], None] | None = None,
) -> SlabExportResult:
    """Reconstruct once into Cartesian Zarr/BDV, or export calibrated raw BDV.

    Parameters
    ----------
    source_path, output_directory : str or pathlib.Path
        Existing raw acquisition and a new, disjoint local output directory.
    profile : ReconstructionProfile, optional
        Exact source-bound settings. Omission is allowed only when a confirmed
        synthetic configuration supplies exposure and row timing.
    derived_optics : DerivedOpticalGeometry, optional
        Explicit source-bound camera-basis replacement. Acquired stage positions,
        image centers, scan directions and frame identities remain unchanged.
    sweep_indices : sequence of int, optional
        Nonempty selection of verified completed sweep indices. Output retains
        acquisition ordering and records intentionally excluded strips separately
        from missing or incomplete source coverage.
    format : {'zarr', 'bdv', 'n5'}
        Single-resolution OME-Zarr image groups or optional multiscale BDV XML
        with HDF5/N5.
    mode : {'reconstructed', 'raw'}
        Reconstructed output samples a calibrated Cartesian grid once. Raw BDV
        preserves native pixel values, crops to the valid region and writes one
        composed affine registration. Exact grouped timing requires resampling.
    spacing_xyz_um : tuple of float, optional
        Required positive XYZ voxel spacing for reconstructed output.
    options : ResamplingOptions, optional
        Chunk sizes, interpolation and memory/voxel limits.
    incomplete_policy : {'reject', 'skip'}
        An explicit subset export retains its missing-source coverage status.
    max_output_bytes : int
        Preflight limit on total uncompressed pixels and validity masks.
    raw_downsample_zyx : tuple of int, optional
        Raw BDV/N5 registration-proxy block factors in frame/row/column order.
        Factors other than one explicitly average pixels; integer data are rounded
        to nearest even. Incomplete edge blocks are excluded and recorded, so
        every proxy sample has the exact declared affine center.
    resolution_factors_xyz : sequence of tuple of int, optional
        BDV/N5 pyramid factors relative to the exported base volume, in BDV XYZ
        order. The first level must be (1, 1, 1).
    cancelled, progress : callable, optional
        Cancellation probe and advisory worker progress, never Tk operations.
    """
    if format not in ("zarr", "bdv", "n5") or mode not in ("raw", "reconstructed"):
        raise ValueError("Unknown slab export format or mode")
    if format == "zarr" and mode != "reconstructed":
        raise ValueError("Zarr export requires Cartesian reconstruction")
    if derived_optics is not None and not isinstance(
        derived_optics, DerivedOpticalGeometry
    ):
        raise TypeError("derived_optics must be DerivedOpticalGeometry")
    if (
        not isinstance(raw_downsample_zyx, (list, tuple))
        or len(raw_downsample_zyx) != 3
        or any(type(n) is not int or n < 1 for n in raw_downsample_zyx)
    ):
        raise ValueError("Raw downsampling requires three positive integer factors")
    raw_downsample_zyx = tuple(raw_downsample_zyx)
    if raw_downsample_zyx != (1, 1, 1) and (
        mode != "raw" or format not in ("bdv", "n5")
    ):
        raise ValueError("Raw downsampling is only available for raw BDV/N5 proxies")
    if (
        not isinstance(resolution_factors_xyz, Sequence)
        or not resolution_factors_xyz
        or any(
            not isinstance(level, Sequence)
            or len(level) != 3
            or any(type(n) is not int or n < 1 for n in level)
            for level in resolution_factors_xyz
        )
    ):
        raise ValueError("Resolution levels require three positive integer factors")
    levels = tuple(tuple(level) for level in resolution_factors_xyz)
    if levels[0] != (1, 1, 1) or len(set(levels)) != len(levels):
        raise ValueError("Resolution levels must start at (1, 1, 1) and be unique")
    if any(
        any(current[i] < previous[i] or current[i] % previous[i] for i in range(3))
        for previous, current in zip(levels, levels[1:])
    ):
        raise ValueError("Resolution levels must increase by integer multiples")
    if format == "zarr" and levels != ((1, 1, 1),):
        raise ValueError("Resolution pyramids are currently available for BDV/N5")
    if type(max_output_bytes) is not int or max_output_bytes < 1:
        raise ValueError("Output byte limit must be a positive integer")
    if any(item is not None and not callable(item) for item in (cancelled, progress)):
        raise TypeError("Cancellation and progress callbacks must be callable")
    options = ResamplingOptions() if options is None else options
    if not isinstance(options, ResamplingOptions):
        raise TypeError("options must be ResamplingOptions")
    output = Path(output_directory).expanduser().resolve()
    if output.exists():
        raise FileExistsError("Export directory already exists; choose a new path")
    with open_saved_slab(
        source_path,
        incomplete_policy=incomplete_policy,
        max_read_bytes=options.max_working_bytes,
    ) as source:
        if (
            output == source.root
            or source.root in output.parents
            or output in source.root.parents
        ):
            raise ValueError(
                "Export directory must be disjoint from the raw acquisition"
            )
        available_indices = tuple(item.attempt.sweep_index for item in source.sweeps)
        if sweep_indices is not None:
            if (
                not isinstance(sweep_indices, Sequence)
                or not sweep_indices
                or any(type(index) is not int or index < 0 for index in sweep_indices)
                or len(set(sweep_indices)) != len(sweep_indices)
            ):
                raise ValueError("Sweep selection requires unique nonnegative indices")
            if not set(sweep_indices).issubset(available_indices):
                raise ValueError(
                    "Selected sweeps must have verified completed attempts"
                )
            source = replace(
                source,
                sweeps=tuple(
                    saved
                    for saved in source.sweeps
                    if saved.attempt.sweep_index in sweep_indices
                ),
            )
        profile = (
            synthetic_reconstruction_profile(source) if profile is None else profile
        )
        if not isinstance(profile, ReconstructionProfile):
            raise TypeError("profile must be ReconstructionProfile")
        if profile.source_manifest_identity != source.manifest.identity_hash:
            raise ValueError("Reconstruction profile belongs to another acquisition")
        expected_keys = {
            (s.view.view_id, s.channel) for s in source.manifest.plan.sweeps
        }
        if {
            (item.view_id, item.channel_id) for item in profile.bindings
        } != expected_keys:
            raise ValueError(
                "Profile bindings must exactly cover the planned views/channels"
            )
        if derived_optics is not None:
            if derived_optics.source_manifest_identity != source.manifest.identity_hash:
                raise ValueError("Derived optics belong to another acquisition")
            if any(
                not np.array_equal(binding.calibration.registration_xyz, np.eye(4))
                for binding in profile.bindings
            ):
                raise ValueError(
                    "Derived optics require identity registration to preserve stage placement"
                )
            views = derived_optics.geometry.to_dict()["views"]
            serial = source.manifest.confirmed_context.get("camera_serial")
            if len(views) == 1 and serial is not None and views[0]["camera_identity"]:
                if views[0]["camera_identity"] != str(serial):
                    raise ValueError(
                        "Derived optical camera identity differs from acquired camera"
                    )
        selected = source
        if mode == "reconstructed":
            source = replace(source, sweeps=source.reconstruction_sweeps())
        transforms, grids, descriptions = [], [], []
        total_bytes = 0
        for saved in source.sweeps:
            sweep = (
                saved.sweep
                if derived_optics is None
                else derived_optics.apply(saved.sweep, source.manifest.plan.calibration)
            )
            transform = SweepTransform(sweep, profile.calibration_for(saved.sweep))
            grid = None
            if mode == "reconstructed":
                if spacing_xyz_um is None:
                    raise ValueError(
                        "Reconstruction requires explicit XYZ voxel spacing"
                    )
                grid = grid_for_transform(transform, spacing_xyz_um)
                if grid.voxel_count > options.max_output_voxels:
                    raise ValueError("Reconstructed volume exceeds the voxel limit")
                itemsize = (
                    4 if options.interpolation == "linear" else saved.dtype.itemsize
                )
            else:
                if transform.affine_xyz_from_zyx is None:
                    raise ValueError(
                        "Nonaffine row timing requires reconstructed export"
                    )
                shape = tuple(
                    (b - a) // factor
                    for a, b, factor in zip(
                        transform.valid_start_zyx,
                        transform.valid_stop_zyx,
                        raw_downsample_zyx,
                    )
                )
                if any(n < 1 for n in shape):
                    raise ValueError(
                        "Raw downsampling exceeds the retained source shape"
                    )
                itemsize = saved.dtype.itemsize
            shape = grid.shape_zyx if grid is not None else shape
            total_bytes += sum(
                prod(
                    (n + factor - 1) // factor for n, factor in zip(shape, level[::-1])
                )
                * (itemsize + 1)
                for level in levels
            )
            if total_bytes > max_output_bytes:
                raise ValueError("Planned output exceeds the total byte limit")
            chunks = _bounded_chunks(
                cast(tuple[int, int, int], shape),
                options.chunk_shape_zyx,
                itemsize,
                options.max_working_bytes // 4,
            )
            transforms.append(transform)
            grids.append(grid)
            descriptions.append(
                {
                    **_volume_description(saved, transform, grid),
                    "output_shape_zyx": list(shape),
                    "output_chunks_zyx": list(chunks),
                    "raw_downsample_zyx": list(raw_downsample_zyx),
                    "retained_source_start_zyx": list(transform.valid_start_zyx),
                    "retained_source_stop_zyx": (
                        list(transform.valid_stop_zyx)
                        if grid is not None
                        else [
                            start + size * factor
                            for start, size, factor in zip(
                                transform.valid_start_zyx, shape, raw_downsample_zyx
                            )
                        ]
                    ),
                }
            )
        if format in ("bdv", "n5"):
            common_chunks = [
                min(item["output_chunks_zyx"][axis] for item in descriptions)
                for axis in range(3)
            ]
            for description in descriptions:
                description["output_chunks_zyx"] = common_chunks.copy()
        plan = {
            "schema": "navigate.slab_reconstruction",
            "schema_version": 1,
            "format": format,
            "mode": mode,
            "source": selected.provenance(),
            "profile": profile.to_dict(),
            "derived_optics": (
                None if derived_optics is None else derived_optics.to_dict()
            ),
            "derivation_fingerprint": (
                None if derived_optics is None else derived_optics.fingerprint
            ),
            "selected_sweep_indices": [
                item.attempt.sweep_index for item in selected.sweeps
            ],
            "excluded_sweep_indices": [
                index
                for index in available_indices
                if index not in {item.attempt.sweep_index for item in selected.sweeps}
            ],
            "volumes": descriptions,
            "raw_downsample_zyx": list(raw_downsample_zyx),
            "resolution_factors_xyz": [list(level) for level in levels],
            "pixel_processing": (
                "block_mean_registration_proxy"
                if raw_downsample_zyx != (1, 1, 1)
                else (
                    "cartesian_resampling" if mode == "reconstructed" else "unchanged"
                )
            ),
            "options": options.to_dict(),
            "storage_buffer_bytes": options.max_working_bytes // 4,
            "reconstruction_buffer_bytes": options.max_working_bytes
            - options.max_working_bytes // 4,
            "estimated_pixel_mask_bytes": total_bytes,
            "software": {
                "navigate_version": __version__,
                "package_commit": __commit__,
            },
            "fusion": "none",
            "resampling_passes": int(
                mode == "reconstructed" or raw_downsample_zyx != (1, 1, 1)
            ),
        }
        if format in ("bdv", "n5"):
            return _export_bdv(
                source, output, transforms, grids, plan, options, cancelled, progress
            )
        return _export_zarr(
            source, output, transforms, grids, plan, options, cancelled, progress
        )


def _export_zarr(
    source: SavedSlab,
    output: Path,
    transforms: list[SweepTransform],
    grids: list[CartesianGrid | None],
    plan: dict[str, Any],
    options: ResamplingOptions,
    cancelled: Callable[[], bool] | None,
    progress: Callable[[dict[str, Any]], None] | None,
) -> SlabExportResult:
    read_options = replace(
        options, max_working_bytes=plan["reconstruction_buffer_bytes"]
    )
    output.mkdir(parents=True, exist_ok=False)
    completed, chunks = 0, 0
    status, error = "running", None

    def checkpoint() -> None:
        _atomic_json(
            output / "reconstruction_result.json",
            {
                "schema_version": 1,
                "status": status,
                "completed_volumes": completed,
                "planned_volumes": len(source.sweeps),
                "written_chunks": chunks,
                "source_complete": source.source_complete,
                "error": error,
            },
        )

    try:
        _atomic_json(output / "reconstruction_plan.json", plan)
        checkpoint()
        for index, (saved, transform, grid) in enumerate(
            zip(source.sweeps, transforms, grids)
        ):
            assert grid is not None
            _cancel(cancelled)
            name = f"sweep-{saved.attempt.sweep_index:06d}.zarr"
            location = output / name
            group = zarr.open_group(str(location), mode="w-")
            dtype = (
                np.dtype("float32")
                if options.interpolation == "linear"
                else saved.dtype
            )
            chunk_shape = tuple(plan["volumes"][index]["output_chunks_zyx"])
            pixels = group.create_dataset(
                "0",
                shape=grid.shape_zyx,
                chunks=chunk_shape,
                dtype=dtype,
                compressor=None,
                fill_value=np.nan if dtype.kind == "f" else 0,
                dimension_separator="/",
            )
            valid = group.create_dataset(
                "valid",
                shape=grid.shape_zyx,
                chunks=chunk_shape,
                dtype=bool,
                compressor=None,
                fill_value=False,
                dimension_separator="/",
            )
            group.attrs.update(
                {
                    "multiscales": _ngff(grid, name),
                    "navigate": {
                        **plan["volumes"][index],
                        "validity_path": "valid",
                        "complete": False,
                    },
                }
            )
            for starts in product(
                *(
                    range(0, size, chunk)
                    for size, chunk in zip(grid.shape_zyx, chunk_shape)
                )
            ):
                region = tuple(
                    slice(start, min(start + chunk, size))
                    for start, chunk, size in zip(starts, chunk_shape, grid.shape_zyx)
                )
                block_pixels, block_valid = reconstruct_region(
                    saved,
                    transform,
                    grid,
                    cast(tuple[slice, slice, slice], region),
                    options=read_options,
                    cancelled=cancelled,
                )
                _cancel(cancelled)
                pixels[region] = block_pixels
                valid[region] = block_valid
                del block_pixels, block_valid
                chunks += 1
                _notify(
                    progress,
                    status="running",
                    volume_index=index,
                    total_volumes=len(source.sweeps),
                    written_chunks=chunks,
                )
            _cancel(cancelled)
            _sync_tree(location)
            _cancel(cancelled)
            group.attrs["navigate"] = {**group.attrs["navigate"], "complete": True}
            with (location / ".zattrs").open("r+b") as stream:
                os.fsync(stream.fileno())
            _sync_directory(location)
            completed += 1
            checkpoint()
        _cancel(cancelled)
        status = "complete" if source.source_complete else "partial"
    except (KeyboardInterrupt, ReconstructionCancelled) as exc:
        status, error = "cancelled", str(exc) or "Slab export interrupted"
    except Exception as exc:  # noqa: BLE001 - retain failed-output provenance
        status, error = "failed", str(exc)
    finally:
        try:
            checkpoint()
        except Exception as exc:  # noqa: BLE001 - preserve the original failure
            status = "failed"
            error = (
                f"{error or 'Export checkpoint failed'}; "
                f"failed to persist export state: {exc}"
            )
            try:
                (output / "reconstruction_result.json").unlink(missing_ok=True)
                _sync_directory(output)
            except OSError as cleanup_error:
                error += f"; could not withdraw result: {cleanup_error}"
    result = SlabExportResult(
        status,
        str(output),
        completed,
        len(source.sweeps),
        source.source_complete,
        error,
    )
    _notify(progress, **result.to_dict())
    return result


def _export_bdv(
    source: SavedSlab,
    output: Path,
    transforms: list[SweepTransform],
    grids: list[CartesianGrid | None],
    plan: dict[str, Any],
    options: ResamplingOptions,
    cancelled: Callable[[], bool] | None,
    progress: Callable[[dict[str, Any]], None] | None,
) -> SlabExportResult:
    from navigate.model.data_sources.slab_bdv_export import (
        BdvExportCancelled,
        BdvVolume,
        export_slab_bdv,
        downsample_bdv_volume,
    )
    from navigate.model.metadata_sources.slab_bdv_metadata import BdvSetup

    volumes = []
    read_options = replace(
        options, max_working_bytes=plan["reconstruction_buffer_bytes"]
    )
    for saved, transform, grid, description in zip(
        source.sweeps, transforms, grids, plan["volumes"]
    ):
        if grid is None:
            start = transform.valid_start_zyx
            stop = tuple(description["retained_source_stop_zyx"])
            shape = tuple(b - a for a, b in zip(start, stop))
            matrix = np.asarray(transform.affine_xyz_from_zyx, dtype=float)
            crop = np.eye(4)
            crop[:3, 3] = start
            affine = matrix @ crop
            dtype = saved.dtype.name

            def read(
                region: tuple[slice, slice, slice],
                saved: SavedSweep = saved,
                start: tuple[int, int, int] = start,
            ) -> tuple[np.ndarray, np.ndarray]:
                return saved.read_region(
                    cast(
                        tuple[slice, slice, slice],
                        tuple(
                            slice(item.start + offset, item.stop + offset)
                            for item, offset in zip(region, start)
                        ),
                    )
                )

        else:
            shape, affine = grid.shape_zyx, grid.affine_xyz_from_zyx
            dtype = "float32" if options.interpolation == "linear" else saved.dtype.name

            def read(
                region: tuple[slice, slice, slice],
                saved: SavedSweep = saved,
                transform: SweepTransform = transform,
                grid: CartesianGrid = grid,
            ) -> tuple[np.ndarray, np.ndarray]:
                try:
                    return reconstruct_region(
                        saved,
                        transform,
                        grid,
                        region,
                        options=read_options,
                        cancelled=cancelled,
                    )
                except ReconstructionCancelled as exc:
                    raise BdvExportCancelled(str(exc)) from exc

        setup = BdvSetup(
            saved.attempt.sweep_index,
            f"sweep-{saved.attempt.sweep_index:06d}",
            cast(tuple[int, int, int], shape),
            tuple(
                (float(row[0]), float(row[1]), float(row[2]), float(row[3]))
                for row in affine
            ),
            saved.sweep.view.view_id,
            saved.sweep.channel,
            saved.sweep.height_index,
            saved.sweep.row_index,
            str(saved.sweep.sweep_id),
            saved.attempt.stream.attempt_id,
            provenance_json=json.dumps(description, allow_nan=False),
            segment_index=saved.sweep.segment_index,
        )
        volume = BdvVolume(setup, dtype, read)
        factors = tuple(plan["raw_downsample_zyx"])
        if factors != (1, 1, 1):
            volume = downsample_bdv_volume(
                volume,
                factors[::-1],
                max_buffer_bytes=plan["reconstruction_buffer_bytes"],
                cancelled=cancelled,
            )
        volumes.append(volume)
    outcome = export_slab_bdv(
        volumes,
        output,
        source_manifest_identity=source.manifest.identity_hash,
        source_context=plan,
        storage_format="n5" if plan["format"] == "n5" else "hdf5",
        chunk_shape_zyx=tuple(
            min(item["output_chunks_zyx"][axis] for item in plan["volumes"])
            for axis in range(3)
        ),
        max_buffer_bytes=plan["storage_buffer_bytes"],
        resolution_factors_xyz=tuple(
            tuple(level) for level in plan["resolution_factors_xyz"]
        ),
        cancelled=cancelled,
        progress=progress,
    )
    status = outcome.status
    if status == "complete" and not source.source_complete:
        status = "partial"
    result = SlabExportResult(
        status,
        str(output),
        len(outcome.completed_setup_ids),
        len(source.sweeps),
        source.source_complete,
        outcome.error,
    )
    return result


def main(argv: list[str] | None = None) -> int:
    """Run explicit offline export, retaining incomplete output on interruption."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", help="Raw slab directory")
    parser.add_argument("output", help="New, disjoint export directory")
    parser.add_argument("--format", choices=("zarr", "bdv", "n5"), default="zarr")
    parser.add_argument(
        "--mode", choices=("reconstructed", "raw"), default="reconstructed"
    )
    parser.add_argument("--spacing-xyz", type=float, nargs=3, metavar=("X", "Y", "Z"))
    parser.add_argument(
        "--profile", type=Path, help="Source-bound reconstruction profile JSON"
    )
    parser.add_argument("--incomplete", choices=("reject", "skip"), default="reject")
    parser.add_argument(
        "--derive-optics",
        type=Path,
        help="Optical or source-bound derived-optics JSON",
    )
    parser.add_argument(
        "--sweeps", type=int, nargs="+", help="Verified sweep indices to export"
    )
    parser.add_argument("--raw-downsample-zyx", type=int, nargs=3, default=(1, 1, 1))
    parser.add_argument(
        "--resolutions-xyz",
        nargs="+",
        default=("1,1,1",),
        help="Pyramid factors as X,Y,Z triples",
    )
    parser.add_argument(
        "--interpolation", choices=("linear", "nearest"), default="linear"
    )
    parser.add_argument("--memory-mib", type=int, default=128)
    parser.add_argument("--max-output-gib", type=int, default=1024)
    parser.add_argument("--max-volume-voxels", type=int, default=1_000_000_000)
    args = parser.parse_args(argv)
    try:
        profile = (
            None
            if args.profile is None
            else ReconstructionProfile.from_dict(_read_json(args.profile))
        )
        derived = None
        if args.derive_optics is not None:
            document = _read_json(args.derive_optics)
            if not isinstance(document, Mapping):
                raise ValueError("Derived optical metadata must be a JSON object")
            derived = (
                DerivedOpticalGeometry.from_dict(document)
                if document.get("schema") == "navigate.slab.derived-optics"
                else DerivedOpticalGeometry(
                    load_slab_manifest(args.source).identity_hash,
                    OpticalGeometryDocument.from_dict(document),
                )
            )
        result = export_slab(
            args.source,
            args.output,
            profile=profile,
            derived_optics=derived,
            sweep_indices=args.sweeps,
            format=args.format,
            mode=args.mode,
            spacing_xyz_um=(
                None if args.spacing_xyz is None else tuple(args.spacing_xyz)
            ),
            incomplete_policy=args.incomplete,
            options=ResamplingOptions(
                interpolation=args.interpolation,
                max_working_bytes=args.memory_mib * 1024**2,
                max_output_voxels=args.max_volume_voxels,
            ),
            max_output_bytes=args.max_output_gib * 1024**3,
            raw_downsample_zyx=tuple(args.raw_downsample_zyx),
            resolution_factors_xyz=tuple(
                tuple(int(value) for value in level.split(","))
                for level in args.resolutions_xyz
            ),
        )
    except KeyboardInterrupt:
        print(
            json.dumps(
                {
                    "status": "cancelled",
                    "error": "Interrupted before export completed",
                }
            )
        )
        return 130
    except (ValueError, TypeError, OSError, RuntimeError) as exc:
        print(json.dumps({"status": "failed", "error": str(exc)}))
        return 1
    print(json.dumps(result.to_dict(), allow_nan=False))
    return (
        0
        if result.status in ("complete", "partial")
        else 130 if result.status == "cancelled" else 1
    )


if __name__ == "__main__":
    raise SystemExit(main())
