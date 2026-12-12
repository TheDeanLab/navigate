# Copyright (c) 2021-2026 The University of Texas Southwestern Medical Center.
# All rights reserved. See LICENSE.md for license terms.
"""Portable Neuroglancer metadata and bounded, read-only raw slab serving.

The package contains no copied pixels. A localhost HTTP service presents verified
completed sweeps as cropped three-dimensional Zarr arrays. Acquired arrays and
manifests are never rewritten. All transforms map voxel-cell centers to specimen
XYZ micrometers, using the existing reconstruction calibration machinery.
"""

from __future__ import annotations

import argparse
import _thread
from dataclasses import dataclass
import itertools
import importlib
import json
import math
import os
from pathlib import Path
import secrets
import signal
import shutil
import sys
import threading
from typing import Any
from math import isclose, isfinite
from uuid import uuid4
from urllib.parse import quote, unquote, urlsplit
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import numpy as np

from navigate.model.slab_export import (
    ReconstructionBinding,
    ReconstructionProfile,
    synthetic_reconstruction_profile,
)
from navigate.model.slab_reader import SavedSlab, SavedSweep, open_saved_slab
from navigate.model.slab_manifest import plan_to_dict
from navigate.model.slab_registration import TileRegistration
from navigate.tools.slab_derived_optics import DerivedOpticalGeometry
from navigate.tools.slab_geometry import SweepPlan
from navigate.tools.slab_optical_geometry import OpticalGeometryDocument
from navigate.tools.slab_viewer_process import READY_PREFIX
from navigate.tools.slab_reconstruction import (
    ReconstructionCalibration,
    SweepTiming,
    SweepTransform,
)

_VIEWER = "https://neuroglancer-demo.appspot.com"
_DATA_ROOT = "__NAVIGATE_DATA_ROOT__"
_DIMENSIONS = {axis: [1e-6, "m"] for axis in "xyz"}
_INPUT_DIMENSIONS = {axis: [1e-6, "m"] for axis in ("frame", "row", "column")}
_SCHEMA = "navigate.neuroglancer"
_DERIVED_SCHEMA = "navigate.neuroglancer.optical-reconstruction"
_REGISTRATION_WARNING = (
    "Image registration applied to an explicitly selected subset; "
    "inspect registration evidence before accepting alignment. "
    "Optical and timing qualification are unchanged."
)


def _json_bytes(value: Any) -> bytes:
    return (json.dumps(value, indent=2, allow_nan=False) + "\n").encode("utf-8")


def _same_metadata(expected: Any, actual: Any) -> bool:
    """Compare portable metadata with tight tolerance only for computed floats.

    IDs, indices, shapes, crops and strings remain exact. Float roundoff from
    libm, NumPy and BLAS may differ across machines; the served state is always
    rebuilt from the verified source rather than these saved coefficients.
    """
    if isinstance(expected, dict):
        return (
            isinstance(actual, dict)
            and expected.keys() == actual.keys()
            and all(
                _same_metadata(value, actual[key]) for key, value in expected.items()
            )
        )
    if isinstance(expected, (list, tuple)):
        return (
            isinstance(actual, (list, tuple))
            and len(expected) == len(actual)
            and all(_same_metadata(a, b) for a, b in zip(expected, actual))
        )
    if type(expected) is float:
        return (
            type(actual) in (int, float)
            and isfinite(expected)
            and isfinite(actual)
            and isclose(expected, actual, rel_tol=1e-12, abs_tol=1e-12)
        )
    return type(expected) is type(actual) and expected == actual


def _contrast(
    saved: SavedSweep, start: tuple[int, ...], stop: tuple[int, ...]
) -> list[float]:
    """Estimate display contrast using at most nine small raw image patches."""
    samples = []
    frames = sorted({start[0], (start[0] + stop[0] - 1) // 2, stop[0] - 1})
    for frame in frames:
        for fraction in (0.0, 0.5, 1.0):
            intervals = []
            for low, high in zip(start[1:], stop[1:]):
                size = min(64, high - low)
                offset = low + round((high - low - size) * fraction)
                intervals.append(slice(offset, offset + size))
            pixels, _ = saved.read_region((slice(frame, frame + 1), *intervals))
            samples.append(pixels.reshape(-1))
    values = np.concatenate(samples)
    finite = values[np.isfinite(values)]
    if not finite.size:
        return [0.0, 1.0]
    low, high = np.percentile(finite, [1, 99.9])
    if high <= low:
        high = low + 1
    return [float(low), float(high)]


def _default_profile(source: SavedSlab) -> tuple[ReconstructionProfile, list[str]]:
    """Prefer confirmed simulation timing; label physical geometric assumptions."""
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


def _describe(
    saved: SavedSweep,
    profile: ReconstructionProfile,
    *,
    sweep: SweepPlan | None = None,
) -> dict[str, Any]:
    """Describe a cropped Zarr source, including the voxel-center convention."""
    transform = SweepTransform(
        saved.sweep if sweep is None else sweep, profile.calibration_for(saved.sweep)
    )
    if transform.affine_xyz_from_zyx is None:
        raise ValueError(
            "Exact grouped row timing is nonaffine; provide an explicitly assumed "
            "affine preview profile or reconstruct the pixels before viewing"
        )
    start, stop = transform.valid_start_zyx, transform.valid_stop_zyx
    shape = [b - a for a, b in zip(start, stop)]
    matrix = np.asarray(transform.affine_xyz_from_zyx).copy()
    # NG voxel centers are (k + 0.5), while SweepTransform uses integer centers.
    matrix[:3, 3] += matrix[:3, :3] @ (np.asarray(start) - 0.5)
    return {
        "id": f"sweep-{saved.attempt.sweep_index:06d}",
        "sweep_index": saved.attempt.sweep_index,
        "attempt_id": saved.attempt.stream.attempt_id,
        "relative_attempt_path": saved.attempt.relative_path,
        "view_id": saved.sweep.view.view_id,
        "channel_id": saved.sweep.channel,
        "height_index": saved.sweep.height_index,
        "row_index": saved.sweep.row_index,
        "shape": shape,
        "chunks": [min(size, chunk) for size, chunk in zip(shape, (8, 128, 128))],
        "dtype": saved.dtype.str,
        "crop_start": list(start),
        "crop_stop": list(stop),
        "matrix": matrix[:3].tolist(),
        "input_dimensions": _INPUT_DIMENSIONS,
        "output_dimensions": _DIMENSIONS,
        "contrast_range": _contrast(saved, start, stop),
        "transform_provenance": transform.to_dict(),
    }


def _state(
    descriptions: list[dict[str, Any]],
    warnings: list[str],
    *,
    derived_geometry_id: str | None = None,
) -> dict[str, Any]:
    """Create standard viewer state with one separately inspectable layer per strip."""
    # All strips from the same camera/channel must display identical intensities
    # identically. Independent auto-contrast would introduce artificial seams.
    ranges: dict[tuple[str, str], list[float]] = {}
    for source in descriptions:
        key = source["view_id"], source["channel_id"]
        low, high = source["contrast_range"]
        if key not in ranges:
            ranges[key] = [low, high]
        else:
            ranges[key][0] = min(ranges[key][0], low)
            ranges[key][1] = max(ranges[key][1], high)
    layers, corners = [], []
    for source in descriptions:
        matrix = np.asarray(source["matrix"])
        for corner in itertools.product(*[(0, n) for n in source["shape"]]):
            corners.append(matrix[:, :3] @ corner + matrix[:, 3])
        layers.append(
            {
                "type": "image",
                "name": (
                    f"{source['view_id']}/{source['channel_id']} "
                    f"height {source['height_index']} row {source['row_index']}"
                ),
                "source": {
                    "url": f"zarr://{_DATA_ROOT}/sources/{source['id']}",
                    "transform": {
                        "inputDimensions": _INPUT_DIMENSIONS,
                        "outputDimensions": _DIMENSIONS,
                        "matrix": source["matrix"],
                    },
                },
                "shader": "#uicontrol invlerp intensity\nvoid main() { emitGrayscale(intensity()); }",
                "shaderControls": {
                    "intensity": {
                        "range": list(ranges[source["view_id"], source["channel_id"]])
                    }
                },
                "opacity": 1,
                "visible": True,
            }
        )
    bounds = np.asarray(corners)
    lower, upper = bounds.min(axis=0), bounds.max(axis=0)
    return {
        "dimensions": _DIMENSIONS,
        "position": ((lower + upper) / 2).tolist(),
        "crossSectionScale": max(float(max(upper - lower)) / 800, 0.01),
        "projectionScale": max(float(np.linalg.norm(upper - lower)), 1.0),
        "layout": "4panel",
        "layers": layers,
        "title": "Navigate slab"
        + (f" — derived optics: {derived_geometry_id}" if derived_geometry_id else "")
        + (" — approximate/incomplete preview" if warnings else ""),
    }


def _optical_snapshot(
    source: SavedSlab, optical_geometry: dict[str, Any] | None
) -> tuple[dict[str, Any] | None, list[str]]:
    """Validate geometry provenance and reconstruct its qualification warnings."""
    warnings = []
    frozen_geometry = source.manifest.requested_context.get("optical_geometry")
    if optical_geometry is None:
        optical_geometry = frozen_geometry
    if frozen_geometry is not None and optical_geometry != frozen_geometry:
        raise ValueError(
            "Optical geometry differs from the frozen acquisition snapshot"
        )
    if optical_geometry is None:
        warnings.append(
            "Optical geometry has no qualification snapshot; imported vectors are unverified."
        )
    else:
        from navigate.tools.slab_optical_geometry import OpticalGeometryDocument

        optical_document = OpticalGeometryDocument.from_dict(optical_geometry)
        compiled = optical_document.compile(source.manifest.plan.calibration)
        if not _same_metadata(
            compiled.to_dict()["views"],
            source.manifest.plan.calibration.to_dict()["views"],
        ):
            raise ValueError(
                "Optical geometry vectors differ from the frozen acquisition"
            )
        optical_geometry = optical_document.to_dict()
        if any(
            view["qualification"]["status"] != "measured"
            for view in optical_geometry["views"]
        ):
            warnings.append(
                "Optical geometry is imported or nominal, not measured/qualified."
            )
    return optical_geometry, warnings


def export_neuroglancer(
    source_dir: str | Path,
    profile: ReconstructionProfile | None = None,
    *,
    optical_geometry: dict[str, Any] | None = None,
    incomplete_policy: str = "error",
) -> Path:
    """Save a portable viewer package without copying or altering acquired pixels.

    Parameters
    ----------
    source_dir : str or pathlib.Path
        Completed acquisition directory, or its manifest.
    profile : ReconstructionProfile, optional
        Acquisition-bound timing, orientation and registration. Physical omission
        produces a visibly labelled geometric preview using assumed global timing.
    optical_geometry : dict, optional
        Additional optical geometry snapshot; transforms use the frozen plan and
        profile, never unvalidated extra geometry fields.
    incomplete_policy : {'error', 'skip'}
        Reject incomplete coverage, or explicitly view only verified complete sweeps.

    Returns
    -------
    pathlib.Path
        Package directory under the acquisition's visualization directory.
    """
    return _export_package(source_dir, profile, optical_geometry, incomplete_policy)


def export_optical_reconstruction(
    source_dir: str | Path,
    reconstruction_name: str,
    optical_geometry: dict[str, Any],
    profile: ReconstructionProfile | None = None,
    *,
    incomplete_policy: str = "error",
    tile_registration: TileRegistration | None = None,
) -> Path:
    """Save separate camera-basis reconstruction metadata over unchanged raw pixels.

    Parameters
    ----------
    source_dir : str or pathlib.Path
        Original acquisition directory or manifest.
    reconstruction_name : str
        New directory name under the acquisition's ``reconstructions`` folder.
    optical_geometry : dict
        Explicit optical authoring document, including qualification and signs.
        Only row and column sampling vectors may change; centers remain frozen.
    profile : ReconstructionProfile, optional
        Acquisition-bound timing and saved-image orientation. Registration must
        be identity so stage placement is not transformed a second time.
    incomplete_policy : {'error', 'skip'}
        Reject incomplete acquisition or explicitly retain its completed subset.
    tile_registration : TileRegistration, optional
        Acquisition-bound residual corrections imported from BigStitcher. Only
        the explicitly registered strips are included; raw data remain intact.

    Returns
    -------
    pathlib.Path
        Separate derived package. Pixels are neither copied nor resampled.
    """
    if (
        not isinstance(reconstruction_name, str)
        or not reconstruction_name.strip()
        or reconstruction_name.startswith(".")
        or Path(reconstruction_name).name != reconstruction_name
        or "\\" in reconstruction_name
    ):
        raise ValueError("Reconstruction name must be a single new directory name")
    geometry = OpticalGeometryDocument.from_dict(optical_geometry)
    return _export_package(
        source_dir,
        profile,
        None,
        incomplete_policy,
        derived_geometry=geometry,
        reconstruction_name=reconstruction_name,
        tile_registration=tile_registration,
    )


def _derived_warnings(
    source: SavedSlab,
    profile: ReconstructionProfile,
    derived: DerivedOpticalGeometry,
) -> list[str]:
    """Validate camera-only derivation and retain its independent provenance."""
    if derived.source_manifest_identity != source.manifest.identity_hash:
        raise ValueError("Derived optical geometry belongs to another acquisition")
    if any(
        not np.array_equal(b.calibration.registration_xyz, np.eye(4))
        for b in profile.bindings
    ):
        raise ValueError(
            "Derived optics requires identity registration to preserve stage positions"
        )
    views = derived.geometry.to_dict()["views"]
    serial = source.manifest.confirmed_context.get("camera_serial")
    if len(views) == 1 and serial is not None and views[0]["camera_identity"]:
        if views[0]["camera_identity"] != str(serial):
            raise ValueError(
                "Derived optical camera identity differs from acquired camera"
            )
    warnings = [
        "Separate derived optical reconstruction: camera sampling vectors changed; "
        "recorded strip origins and stage trajectory preserved. No replanning, "
        "pixel resampling, or overlap fusion.",
    ]
    for view in views:
        status = view["qualification"]["status"]
        if status != "measured":
            warnings.append(
                f"Derived optics for {view['view_id']} is {status}, not measured; "
                "angle, camera polarity and pixel scale require physical qualification."
            )
    return warnings


def _descriptions(
    source: SavedSlab,
    profile: ReconstructionProfile,
    derived: DerivedOpticalGeometry | None = None,
    tile_registration: TileRegistration | None = None,
) -> list[dict[str, Any]]:
    """Recompute strip transforms, applying derived optics only when explicit."""
    corrections = None
    if tile_registration is not None:
        tile_registration.validate_binding(source, profile, derived)
        corrections = tile_registration.corrections()
    descriptions = [
        _describe(
            saved,
            profile,
            sweep=(
                None
                if derived is None
                else derived.apply(saved.sweep, source.manifest.plan.calibration)
            ),
        )
        for saved in source.sweeps
        if corrections is None or saved.attempt.sweep_index in corrections
    ]
    if tile_registration is not None:
        for description in descriptions:
            matrix = np.eye(4)
            matrix[:3] = description["matrix"]
            correction = corrections[description["sweep_index"]]
            description["matrix"] = (correction @ matrix)[:3].tolist()
            description["tile_registration"] = {
                "fingerprint": tile_registration.fingerprint,
                "correction_xyz": correction.tolist(),
            }
    return descriptions


def _export_package(
    source_dir: str | Path,
    profile: ReconstructionProfile | None,
    optical_geometry: dict[str, Any] | None,
    incomplete_policy: str,
    *,
    derived_geometry: OpticalGeometryDocument | None = None,
    reconstruction_name: str | None = None,
    tile_registration: TileRegistration | None = None,
) -> Path:
    """Publish a frozen or explicitly derived package without touching acquisition files."""
    if incomplete_policy not in ("error", "skip"):
        raise ValueError("incomplete_policy must be error or skip")
    with open_saved_slab(
        source_dir,
        incomplete_policy="reject" if incomplete_policy == "error" else "skip",
    ) as source:
        warnings = []
        if profile is None:
            profile, warnings = _default_profile(source)
        elif (
            isinstance(profile, ReconstructionProfile)
            and profile.profile_id == "geometric-preview-assumed-global-timing"
        ):
            # Explicitly reusing the default profile must preserve the same
            # provenance warnings that the launcher revalidates later.
            _, warnings = _default_profile(source)
        optical_geometry, optical_warnings = _optical_snapshot(source, optical_geometry)
        warnings.extend(optical_warnings)
        if not isinstance(profile, ReconstructionProfile):
            raise TypeError("profile must be a ReconstructionProfile")
        if profile.source_manifest_identity != source.manifest.identity_hash:
            raise ValueError("Reconstruction profile belongs to another acquisition")
        expected = {(s.view.view_id, s.channel) for s in source.manifest.plan.sweeps}
        if {(b.view_id, b.channel_id) for b in profile.bindings} != expected:
            raise ValueError(
                "Profile bindings must exactly cover planned views/channels"
            )
        derived = (
            None
            if derived_geometry is None
            else DerivedOpticalGeometry(source.manifest.identity_hash, derived_geometry)
        )
        if derived is not None:
            warnings.extend(_derived_warnings(source, profile, derived))
        if any(b.calibration.timing.provenance == "assumed" for b in profile.bindings):
            warnings.append(
                "Timing includes assumptions; this is not measured optical reconstruction."
            )
        if not source.source_complete:
            warnings.append(
                f"Incomplete acquisition; omitted sweeps {list(source.skipped_sweep_indices)}"
            )
        if tile_registration is not None and derived is None:
            raise ValueError(
                "Per-strip registration requires an explicit reconstruction"
            )
        descriptions = _descriptions(source, profile, derived, tile_registration)
        if tile_registration is not None:
            warnings.append(_REGISTRATION_WARNING)
        document = {
            "schema": _SCHEMA if derived is None else _DERIVED_SCHEMA,
            "schema_version": 1,
            "source_root": "../..",
            "source_manifest_identity": source.manifest.identity_hash,
            "source_complete": source.source_complete,
            "incomplete_policy": incomplete_policy,
            "skipped_sweep_indices": list(source.skipped_sweep_indices),
            "coordinate_convention": "voxel-cell centers k+0.5 map to specimen XYZ micrometers",
            "pixel_integrity": "not_hashed",
            "warnings": warnings,
            "sources": descriptions,
        }
        if derived is not None:
            document["derivation_fingerprint"] = derived.fingerprint
        if tile_registration is not None:
            document["registration_fingerprint"] = tile_registration.fingerprint
        files = {
            "sources.json": _json_bytes(document),
            "state.template.json": _json_bytes(
                _state(
                    descriptions,
                    warnings,
                    derived_geometry_id=(
                        derived.geometry.to_dict()["geometry_id"] if derived else None
                    ),
                )
            ),
            "calibration.json": _json_bytes(source.manifest.plan.calibration.to_dict()),
            "reconstruction-profile.json": _json_bytes(profile.to_dict()),
            "optical-geometry.json": _json_bytes(optical_geometry),
            "README.txt": (
                "Navigate Neuroglancer viewer package\n\n"
                "Launch: python -m navigate.model.slab_neuroglancer /path/to/acquisition\n"
                "Keep this package inside the acquisition when moving the folder.\n"
                "No pixels have been copied, resampled, or rewritten.\n"
                "The launcher verifies completed sweeps and serves bounded 3D Zarr chunks\n"
                "on localhost, including the Neuroglancer client. Install the optional\n"
                "viewer first: python -m pip install 'navigate-micro[neuroglancer]'.\n"
                "After installation, viewing needs no internet connection. Close the\n"
                "launcher to stop serving. For another client, explicitly add\n"
                "--viewer-url https://CLIENT (or http://localhost:PORT).\n"
                "state.template.json contains placeholders, not a directly usable URL.\n"
                "Overlapping layers are displayed independently, not registered/fused.\n"
                "This first version is single-resolution; large overviews may be slow.\n"
                + "\n".join(warnings)
                + "\n"
            ).encode(),
        }
        if derived is not None:
            files["derivation.json"] = _json_bytes(derived.to_dict())
            files["source-plan.json"] = _json_bytes(plan_to_dict(source.manifest.plan))
            files["README.txt"] = files["README.txt"].replace(
                b"/path/to/acquisition\n",
                b"/path/to/acquisition/reconstructions/NAME\n",
                1,
            )
        if tile_registration is not None:
            files["tile-registration.json"] = _json_bytes(tile_registration.to_dict())
            files["README.txt"] = files["README.txt"].replace(
                b"Overlapping layers are displayed independently, not registered/fused.",
                b"Per-strip registration applied; layers remain separate and are not fused.",
            )
        parent = source.root / (
            "visualization" if derived is None else "reconstructions"
        )
        if derived is not None and parent.resolve() != parent:
            raise ValueError(
                "Reconstruction directory must remain inside the acquisition"
            )
        parent.mkdir(exist_ok=True)
        output = parent / ("neuroglancer" if derived is None else reconstruction_name)
        if output.exists() or output.is_symlink():
            raise FileExistsError(
                "Neuroglancer package already exists; preserve or remove it explicitly"
            )
        temporary = parent / f".neuroglancer-{uuid4().hex}"
        temporary.mkdir()
        try:
            for name, content in files.items():
                (temporary / name).write_bytes(content)
            temporary.rename(output)
        except BaseException:
            shutil.rmtree(temporary, ignore_errors=True)
            raise
        return output


@dataclass
class NeuroglancerService:
    """Own a local read-only viewer service and its acquisition read lease."""

    url: str
    data_url: str
    _server: ThreadingHTTPServer
    _thread: threading.Thread
    _source: SavedSlab
    _closed: bool = False

    def close(self) -> None:
        """Stop accepting requests and release the source after readers finish."""
        if not self._closed:
            self._server.shutdown()
            self._server.server_close()
            self._thread.join()
            self._source.close()
            self._closed = True


def start_viewer(
    package_dir: str | Path, open_browser: bool = True, *, viewer_url: str = _VIEWER
) -> NeuroglancerService:
    """Verify and serve a relocated viewer package on localhost.

    Parameters
    ----------
    package_dir : str or pathlib.Path
        Viewer package or acquisition directory containing the package.
    open_browser : bool
        Open the public Neuroglancer demo with the resolved state.
    viewer_url : str
        HTTP(S) Neuroglancer client URL, including a self-hosted offline client.

    Returns
    -------
    NeuroglancerService
        Owner exposing the viewer URL and explicit ``close`` method.
    """
    parsed_viewer = urlsplit(viewer_url)
    if (
        parsed_viewer.scheme not in ("http", "https")
        or not parsed_viewer.netloc
        or parsed_viewer.query
        or parsed_viewer.fragment
    ):
        raise ValueError(
            "viewer_url must be an HTTP(S) client URL without query or fragment"
        )
    viewer_origin = f"{parsed_viewer.scheme}://{parsed_viewer.netloc}"
    package = Path(package_dir).expanduser().resolve()
    if (package / "slab_manifest.json").is_file():
        package = package / "visualization" / "neuroglancer"
    document = json.loads((package / "sources.json").read_text(encoding="utf-8"))
    if (
        document.get("schema") not in (_SCHEMA, _DERIVED_SCHEMA)
        or type(document.get("schema_version")) is not int
        or document.get("schema_version") != 1
    ):
        raise ValueError("Unsupported Neuroglancer package")
    is_derived = document["schema"] == _DERIVED_SCHEMA
    if document.get("incomplete_policy") not in ("error", "skip"):
        raise ValueError("Unsupported viewer incomplete policy")
    if document.get("source_root") != "../..":
        raise ValueError("Package source root must be its enclosing acquisition")
    root = (package / document["source_root"]).resolve()
    if is_derived:
        valid_location = (
            package.parent == root / "reconstructions"
            and not package.name.startswith(".")
        )
    else:
        valid_location = package == root / "visualization" / "neuroglancer"
    if not valid_location:
        raise ValueError(
            "Package must remain in its acquisition visualization or reconstructions directory"
        )
    source = None
    server = None
    thread = None
    try:
        source = open_saved_slab(
            root,
            incomplete_policy=(
                "skip" if document["incomplete_policy"] == "skip" else "reject"
            ),
        )
        if source.manifest.identity_hash != document["source_manifest_identity"]:
            raise ValueError("Acquisition identity differs from viewer package")
        if (
            json.loads((package / "calibration.json").read_text(encoding="utf-8"))
            != source.manifest.plan.calibration.to_dict()
        ):
            raise ValueError("Viewer calibration differs from frozen acquisition")
        profile = ReconstructionProfile.from_dict(
            json.loads(
                (package / "reconstruction-profile.json").read_text(encoding="utf-8")
            )
        )
        if profile.source_manifest_identity != source.manifest.identity_hash:
            raise ValueError("Reconstruction profile belongs to another acquisition")
        keys = {(s.view.view_id, s.channel) for s in source.manifest.plan.sweeps}
        if {(b.view_id, b.channel_id) for b in profile.bindings} != keys:
            raise ValueError(
                "Profile bindings must exactly cover planned views/channels"
            )
        geometry = json.loads(
            (package / "optical-geometry.json").read_text(encoding="utf-8")
        )
        _, warnings = _optical_snapshot(source, geometry)
        if profile.profile_id == "geometric-preview-assumed-global-timing":
            _, physical_warnings = _default_profile(source)
            warnings = physical_warnings + warnings
        derived = None
        if is_derived:
            derived = DerivedOpticalGeometry.from_dict(
                json.loads((package / "derivation.json").read_text(encoding="utf-8"))
            )
            if document.get("derivation_fingerprint") != derived.fingerprint:
                raise ValueError(
                    "Derived optical geometry fingerprint differs from package"
                )
            if json.loads(
                (package / "source-plan.json").read_text(encoding="utf-8")
            ) != json.loads(_json_bytes(plan_to_dict(source.manifest.plan))):
                raise ValueError("Derived source plan differs from frozen acquisition")
            warnings.extend(_derived_warnings(source, profile, derived))
        if any(b.calibration.timing.provenance == "assumed" for b in profile.bindings):
            warnings.append(
                "Timing includes assumptions; this is not measured optical reconstruction."
            )
        if not source.source_complete:
            warnings.append(
                f"Incomplete acquisition; omitted sweeps {list(source.skipped_sweep_indices)}"
            )
        registration = None
        if "registration_fingerprint" in document:
            if not is_derived:
                raise ValueError("Tile registration requires a derived reconstruction")
            registration = TileRegistration.from_dict(
                json.loads((package / "tile-registration.json").read_text())
            )
            if registration.fingerprint != document["registration_fingerprint"]:
                raise ValueError("Tile registration fingerprint differs from package")
            registration.validate_binding(source, profile, derived)
            warnings.append(_REGISTRATION_WARNING)
        if (
            document["warnings"] != warnings
            or document["source_complete"] != source.source_complete
            or document["skipped_sweep_indices"] != list(source.skipped_sweep_indices)
        ):
            raise ValueError(
                "Viewer provenance or qualification warnings differ from verified source"
            )
        expected = _descriptions(source, profile, derived, registration)
        if not _same_metadata(expected, document["sources"]):
            raise ValueError(
                "Viewer sources or transforms differ from verified acquisition"
            )
        saved_by_index = {s.attempt.sweep_index: s for s in source.sweeps}
        sources = {d["id"]: (d, saved_by_index[d["sweep_index"]]) for d in expected}
        token = secrets.token_urlsafe(24)
        prefix = "/" + token
        semaphore = threading.BoundedSemaphore(2)
        state_bytes = b""

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_args: Any) -> None:
                pass

            def handle(self) -> None:
                try:
                    super().handle()
                except ConnectionError:
                    # Moving through a volume cancels obsolete browser requests.
                    # A disconnected reader is not a failed source chunk.
                    self.close_connection = True

            def end_headers(self) -> None:
                # Zarr discovery probes missing metadata (e.g. zarr.json) before
                # falling back to v2. Those 404 responses must carry CORS too;
                # otherwise the browser sees a network failure, not "not found".
                self.send_header("Access-Control-Allow-Origin", viewer_origin)
                super().end_headers()

            def _send(self, content: bytes, mime: str = "application/json") -> None:
                self.send_response(200)
                self.send_header("Content-Type", mime)
                self.send_header("Content-Length", str(len(content)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                if self.command != "HEAD":
                    self.wfile.write(content)

            def do_OPTIONS(self) -> None:
                self.send_response(204)
                self.send_header("Access-Control-Allow-Methods", "GET, HEAD, OPTIONS")
                self.send_header("Access-Control-Allow-Headers", "Range")
                self.send_header("Access-Control-Allow-Private-Network", "true")
                self.send_header("Content-Length", "0")
                self.end_headers()

            def do_HEAD(self) -> None:
                self.do_GET()

            def do_GET(self) -> None:
                path = unquote(urlsplit(self.path).path)
                parts = path.split("/")
                if ".." in parts or "\\" in path or not path.startswith(prefix + "/"):
                    self.send_error(404)
                    return
                rest = path[len(prefix) + 1 :]
                if rest == "state.json":
                    self._send(state_bytes)
                    return
                items = rest.split("/")
                if len(items) != 3 or items[0] != "sources" or items[1] not in sources:
                    self.send_error(404)
                    return
                descriptor, saved = sources[items[1]]
                key = items[2]
                if key == ".zarray":
                    self._send(
                        _json_bytes(
                            {
                                "zarr_format": 2,
                                "shape": descriptor["shape"],
                                "chunks": descriptor["chunks"],
                                "dtype": descriptor["dtype"],
                                "compressor": None,
                                "filters": None,
                                "order": "C",
                                "fill_value": 0,
                                "dimension_separator": ".",
                            }
                        )
                    )
                elif key == ".zattrs":
                    self._send(
                        _json_bytes(
                            {
                                "_ARRAY_DIMENSIONS": ["frame", "row", "column"],
                                # Neuroglancer accepts SI units and a numeric
                                # scale, but not the ASCII abbreviation "um".
                                "dimension_units": ["1e-6 m"] * 3,
                            }
                        )
                    )
                else:
                    try:
                        if len(key.split(".")) != 3 or any(
                            not p.isdecimal() for p in key.split(".")
                        ):
                            raise ValueError("Invalid chunk")
                        indices = tuple(int(p) for p in key.split("."))
                        chunks, shape = descriptor["chunks"], descriptor["shape"]
                        starts = tuple(i * c for i, c in zip(indices, chunks))
                        if any(a >= n for a, n in zip(starts, shape)):
                            raise ValueError("Chunk outside source")
                        stops = tuple(
                            min(a + c, n) for a, c, n in zip(starts, chunks, shape)
                        )
                        region = tuple(
                            slice(a + o, b + o)
                            for a, b, o in zip(starts, stops, descriptor["crop_start"])
                        )
                    except ValueError:
                        self.send_error(404)
                        return
                    try:
                        with semaphore:
                            pixels, _valid = saved.read_region(region)
                            payload = np.zeros(chunks, dtype=saved.dtype)
                            payload[
                                tuple(slice(0, b - a) for a, b in zip(starts, stops))
                            ] = pixels
                            data = payload.tobytes(order="C")
                    except (ValueError, OSError, RuntimeError):
                        # Missing Zarr chunks are normally interpreted as fill
                        # values. A verified source that changes must instead
                        # surface as a failed request, never a fabricated black tile.
                        self.send_error(500, "Verified source could not be read")
                        return
                    self._send(data, "application/octet-stream")

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        server.daemon_threads = False
        data_url = f"http://127.0.0.1:{server.server_port}{prefix}"
        # Rebuild from verified descriptors rather than trusting executable URLs
        # or shader code in a modified state template.
        state = _state(
            expected,
            document["warnings"],
            derived_geometry_id=(
                derived.geometry.to_dict()["geometry_id"] if derived else None
            ),
        )
        for layer in state["layers"]:
            layer["source"]["url"] = layer["source"]["url"].replace(
                _DATA_ROOT, data_url
            )
        state_bytes = _json_bytes(state)
        url = (
            viewer_url.rstrip("/")
            + "/#!"
            + quote(json.dumps(state, separators=(",", ":")), safe="")
        )
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        service = NeuroglancerService(url, data_url, server, thread, source)
        if open_browser:
            webbrowser.open(url)
        return service
    except BaseException:
        try:
            if server is not None:
                # Opening the browser can fail or be interrupted after serving
                # starts. Stop readers before releasing their source lease.
                # shutdown() blocks forever if thread.start() itself failed.
                running = thread is not None and thread.is_alive()
                try:
                    if running:
                        server.shutdown()
                finally:
                    server.server_close()
                    if running:
                        thread.join()
        finally:
            if source is not None:
                source.close()
        raise


@dataclass
class LocalNeuroglancerService:
    """Own a local Python Neuroglancer client and its verified slab data server.

    The Python client has process-global server state. This service must run in
    its own launcher process; it refuses to take over an already running server.
    """

    url: str
    data_url: str
    _data_service: NeuroglancerService
    _client: Any
    _viewer: Any
    _closed: bool = False

    def close(self) -> None:
        """Stop the owned client, finish pending reads, and release the slab lease."""
        if not self._closed:
            try:
                self._client.stop()
            finally:
                self._data_service.close()
                self._closed = True


def start_local_viewer(
    package_dir: str | Path, open_browser: bool = True, *, port: int = 0
) -> LocalNeuroglancerService:
    """Launch the bundled Neuroglancer client and verified pixels on localhost.

    Parameters
    ----------
    package_dir : str or pathlib.Path
        Acquisition directory or a frozen/derived viewer package inside it.
    open_browser : bool
        Open the local client URL in the default browser.
    port : int
        Client TCP port, or zero to choose a free port. The data server uses a
        separate free loopback port.

    Returns
    -------
    LocalNeuroglancerService
        Owner exposing a short local URL and an explicit ``close`` method.

    Raises
    ------
    RuntimeError
        The optional client is unavailable or its process-global server is
        already in use. No acquisition or hardware connection is opened.
    """
    if isinstance(port, bool) or not isinstance(port, int) or not 0 <= port <= 65535:
        raise ValueError("Local client port must be between 0 and 65535")
    try:
        client = importlib.import_module("neuroglancer")
    except ImportError as error:
        raise RuntimeError(
            "The local Neuroglancer client is not installed or could not be imported. "
            "Install it in this Navigate Python environment with: "
            "python -m pip install 'navigate-micro[neuroglancer]'. "
            "For a source checkout use: python -m pip install '.[neuroglancer]'. "
            "Alternatively select a client explicitly with --viewer-url."
        ) from error
    if client.server.is_server_running():
        raise RuntimeError(
            "A Neuroglancer client is already running in this process; "
            "launch this slab in a separate navigate-slab-view process"
        )
    data_service = None
    try:
        client.set_server_bind_address("127.0.0.1", port)
        viewer = client.Viewer()
        data_service = start_viewer(
            package_dir, open_browser=False, viewer_url=client.server.get_server_url()
        )
        # Use the state rebuilt from verified source metadata, never arbitrary
        # URLs/shaders in a saved state template. Keep the long state out of the
        # browser URL: the local Python client owns it for this session.
        viewer.set_state(json.loads(unquote(data_service.url.split("#!", 1)[1])))
        url = viewer.get_viewer_url()
        service = LocalNeuroglancerService(
            url, data_service.data_url, data_service, client, viewer
        )
        if open_browser:
            webbrowser.open(url)
        return service
    except BaseException:
        try:
            client.stop()
        finally:
            if data_service is not None:
                data_service.close()
        raise


def main(argv: list[str] | None = None) -> int:
    """Launch a saved viewer package until interrupted, without acquiring hardware."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument(
        "--export", action="store_true", help="Create the viewer package first"
    )
    parser.add_argument("--skip-incomplete", action="store_true")
    parser.add_argument("--no-browser", action="store_true")
    parser.add_argument(
        "--exit-on-stdin-eof",
        action="store_true",
        help="Exit cleanly when the owning GUI closes its stdin pipe",
    )
    parser.add_argument(
        "--profile",
        type=Path,
        help="Acquisition-bound reconstruction profile JSON for export",
    )
    parser.add_argument(
        "--derive-optics",
        type=Path,
        help="Explicit optical geometry JSON for a separate derived reconstruction",
    )
    parser.add_argument(
        "--reconstruction-name",
        help="New name under SOURCE/reconstructions; requires --derive-optics",
    )
    parser.add_argument(
        "--registration",
        type=Path,
        help="Imported per-strip BigStitcher corrections; requires --derive-optics",
    )
    parser.add_argument(
        "--viewer-url",
        default=None,
        help="Use this external client instead of the default local client",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=0,
        help="Local client port (zero selects a free port)",
    )
    args = parser.parse_args(argv)
    if not 0 <= args.port <= 65535:
        parser.error("--port must be between 0 and 65535")
    if args.viewer_url is not None and args.port != 0:
        parser.error("--port applies only to the default local client")
    if args.profile is not None and not args.export:
        parser.error("--profile requires --export")
    if args.derive_optics is not None and (
        not args.export or args.reconstruction_name is None
    ):
        parser.error("--derive-optics requires --export and --reconstruction-name")
    if args.reconstruction_name is not None and args.derive_optics is None:
        parser.error("--reconstruction-name requires --derive-optics")
    if args.registration is not None and args.derive_optics is None:
        parser.error("--registration requires --derive-optics")
    stopped = threading.Event()

    def request_stop(_signum: int, _frame: Any) -> None:
        # Export and source verification can hold a lease for a long time before
        # a server exists. Unwind their context managers, too, rather than using
        # SIGTERM's default immediate exit and stranding .slab-owner.
        if not stopped.is_set():
            stopped.set()
            raise KeyboardInterrupt

    previous_sigterm = signal.signal(signal.SIGTERM, request_stop)
    previous_sigint = signal.signal(signal.SIGINT, request_stop)
    service = None
    try:
        if args.exit_on_stdin_eof:

            def watch_owner() -> None:
                # interrupt_main unwinds verification/export context managers as
                # well as the serving loop, without Windows TerminateProcess.
                # Avoid buffered stdin's lock: the daemon can still be waiting
                # when startup fails and Python finalizes its buffered streams.
                while os.read(sys.stdin.fileno(), 1):
                    pass
                if not stopped.is_set():
                    _thread.interrupt_main()

            threading.Thread(target=watch_owner, daemon=True).start()
        package = args.source
        if args.export:
            profile = (
                None
                if args.profile is None
                else ReconstructionProfile.from_dict(
                    json.loads(args.profile.read_text(encoding="utf-8"))
                )
            )
            incomplete_policy = "skip" if args.skip_incomplete else "error"
            if args.derive_optics is None:
                package = export_neuroglancer(
                    package, profile, incomplete_policy=incomplete_policy
                )
            else:
                package = export_optical_reconstruction(
                    package,
                    args.reconstruction_name,
                    json.loads(args.derive_optics.read_text(encoding="utf-8")),
                    profile,
                    incomplete_policy=incomplete_policy,
                    tile_registration=(
                        None
                        if args.registration is None
                        else TileRegistration.from_dict(
                            json.loads(args.registration.read_text())
                        )
                    ),
                )
        if args.viewer_url is None:
            service = start_local_viewer(
                package, open_browser=not args.no_browser, port=args.port
            )
        else:
            service = start_viewer(
                package, open_browser=not args.no_browser, viewer_url=args.viewer_url
            )
        print(service.url, flush=True)
        if args.exit_on_stdin_eof:
            print(READY_PREFIX + json.dumps({"url": service.url}), flush=True)
        # Windows delivers interrupt_main's pending SIGINT when the main thread
        # next runs Python. A bounded wait also lets owner EOF interrupt idle
        # serving there. The signal handler sets stopped before unwinding, so a
        # second interrupt cannot interrupt lease cleanup.
        while not stopped.wait(0.1):
            pass
    except KeyboardInterrupt:
        return 0
    finally:
        stopped.set()
        try:
            if service is not None:
                service.close()
        finally:
            signal.signal(signal.SIGTERM, previous_sigterm)
            signal.signal(signal.SIGINT, previous_sigint)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
