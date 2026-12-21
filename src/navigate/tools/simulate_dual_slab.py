# Copyright (c) 2021-2026 The University of Texas Southwestern Medical Center.
# All rights reserved. See LICENSE.md for license terms.
"""Run a small synthetic two-arm slab through the acquisition service and writers."""

from __future__ import annotations

import argparse
from importlib.resources import files
import json
from pathlib import Path
from typing import Any

import yaml

from navigate.model.slab_acquisition import SlabAcquisitionService
from navigate.tools.slab_calibration import (
    AxisCalibration,
    AxisRoles,
    SlabCalibration,
    ViewCalibration,
)
from navigate.tools.slab_optical_geometry import default_optical_geometry


def example_settings(
    output: Path, mode: str = "interleaved", rate_hz: float = 37.5, direction: int = 1
) -> dict[str, Any]:
    """Build a self-contained, two-row, two-height request with nominal optics.

    Parameters
    ----------
    output : Path
        New directory for the indexed images and viewer projects.
    mode : str
        Select path_a, path_b or interleaved.
    rate_hz : float
        Per-camera rate at an example operating point.
    direction : int
        Positive or negative initial fast-axis direction (1 or -1).
    """
    profile = files("navigate.config").joinpath("slab_instrument_dual_example.yml")
    instrument = yaml.safe_load(profile.read_text(encoding="utf-8"))
    paths = instrument["paths"]
    calibration = SlabCalibration(
        "synthetic-reference",
        (
            AxisCalibration("x", (1, 0, 0), (-100, 100)),
            AxisCalibration("y", (0, 1, 0), (-100, 100)),
            AxisCalibration("z", (0, 0, 1), (-100, 100)),
        ),
        AxisRoles("x", "y", "z"),
        tuple(
            ViewCalibration(
                paths[name]["view_id"],
                (0, -0.2337, 0),
                (0, 0, 0.2337),
                tuple(paths[name]["camera"]["shape"]),
            )
            for name in ("path_a", "path_b")
        ),
        encoder_step_um=0.01,
    )
    optics = default_optical_geometry(calibration)
    optics["geometry_id"] = "nominal-synthetic-pair"
    for view, name, angle in zip(optics["views"], ("path_a", "path_b"), (135, 45)):
        path = paths[name]
        view.update(
            mode="angle_xz",
            angle_xz_deg=angle,
            column_sign=-1,
            camera_identity=path["camera"]["serial_number"],
            illumination_arm=path["illumination_arm"],
            detection_arm=path["detection_arm"],
        )
        view["qualification"]["status"] = "nominal"
    return {
        "schema_version": 1,
        "backend": "synthetic",
        "path_mode": mode,
        "instrument": instrument,
        "calibration": calibration.to_dict(),
        "optical_geometry": optics,
        "request": {
            "bounds": {"lower": [-7, -10, -5], "upper": [7, 10, 5]},
            "spacing_mode": "mechanical",
            "spacing_um": 1.4,
            "frame_rate_hz": rate_hz,
            "direction": direction,
        },
        "exposure_time_ms": 1.0,
        "request_id": "synthetic-camera-pair",
        "output_directory": str(output),
        "save_neuroglancer": True,
        "create_bigstitcher_project": True,
    }


def main() -> None:
    """Simulate the example without reading a local microscope configuration."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    parser.add_argument(
        "--mode", choices=("path_a", "path_b", "interleaved"), default="interleaved"
    )
    parser.add_argument("--rate", type=float, default=37.5, help="Frames/s per camera")
    parser.add_argument("--reverse", action="store_true")
    args = parser.parse_args()
    settings = example_settings(
        args.output, args.mode, args.rate, -1 if args.reverse else 1
    )
    service = SlabAcquisitionService()
    preview = service.preview(settings)["preview"]
    print(json.dumps(preview["camera_schedule"], indent=2))
    service.start(preview["normalized_settings"])
    while not service.join(1):
        pass
    result = service.status()
    print(json.dumps(result, indent=2))
    if any(
        result[key] != "complete"
        for key in ("status", "visualization_status", "bigstitcher_status")
    ):
        raise SystemExit(1)


if __name__ == "__main__":
    main()
