# Copyright (c) 2021-2026 The University of Texas Southwestern Medical Center.
# All rights reserved. See LICENSE.md for license terms.
"""Create a +135-degree texture phantom with known tile translations.

Run with ``PYTHONPATH=src python test/tools/fixtures/make_bigstitcher_phantom.py
NEW_DIRECTORY``. Add ``--reverse-last`` to reverse the second tile row's frame
order and exercise BigStitcher's unequal-affine route. The separate N5 export
never reads microscope hardware or specimen data.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

import numpy as np
from scipy.ndimage import gaussian_filter

from navigate.model.data_sources.slab_bdv_export import BdvVolume, export_slab_bdv
from navigate.model.metadata_sources.slab_bdv_metadata import BdvSetup


def make_phantom(destination: Path, *, reverse_last: bool = False) -> None:
    """Write four overlapping strips and independently known true transforms."""
    rng = np.random.default_rng(29)
    phantom = (
        (gaussian_filter(rng.normal(size=(80, 120, 120)), 1.2) * 8000 + 8000)
        .clip(0, 65535)
        .astype("uint16")
    )
    # Camera columns point +Y; rows lie at +135 degrees in XZ. Mechanical
    # frames advance +X with anisotropic 1.4 um frame spacing.
    basis = np.array([[0, -(2**-0.5), 1.4], [1, 0, 0], [0, 2**-0.5, 0]])
    volumes = []
    truth = {}
    for index, (row, column) in enumerate(((0, 0), (0, 40), (40, 0), (40, 40))):
        pixels = phantom[:64, row : row + 80, column : column + 80].copy()
        correct = np.eye(4)
        correct[:3, :3] = basis
        correct[:3, 3] = basis @ [column, row, 0]
        if reverse_last and index >= 2:
            pixels = pixels[::-1].copy()
            correct[:3, 3] += correct[:3, 2] * (pixels.shape[0] - 1)
            correct[:3, 2] *= -1
        initial = correct.copy()
        initial[:3, 3] += np.array([1.0, -0.8, 0.6]) * index
        truth[str(index)] = correct.tolist()
        metadata = BdvSetup(
            setup_id=index,
            name=f"known texture tile {index}",
            shape_zyx=pixels.shape,
            affine_xyz_from_zyx=tuple(tuple(v) for v in initial[:, [2, 1, 0, 3]]),
            view_id="quest",
            channel_id="channel_1",
            height_index=index // 2,
            row_index=index % 2,
            sweep_id=f"sweep-{index}",
            attempt_id=0,
        )

        def read(region: tuple[slice, ...], source=pixels):
            block = source[region].copy()
            return block, np.ones(block.shape, dtype=bool)

        volumes.append(BdvVolume(metadata, "uint16", read))
    result = export_slab_bdv(
        volumes,
        destination,
        source_manifest_identity="synthetic-known-shifts-plus135",
        storage_format="n5",
        resolution_factors_xyz=((1, 1, 1), (2, 2, 2), (4, 4, 4)),
    )
    if not result.complete:
        raise RuntimeError(result.error)
    (destination / "true-transforms.json").write_text(
        json.dumps(
            {
                "affine_xyz_from_xyz_um": truth,
                "reversed_setups": [2, 3] if reverse_last else [],
                "expected_world_correction_um": {
                    str(i): (np.array([-1.0, 0.8, -0.6]) * i).tolist() for i in range(4)
                },
                "registration_anchor_setup_id": 0,
            },
            indent=2,
        )
        + "\n"
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("destination", type=Path)
    parser.add_argument("--reverse-last", action="store_true")
    arguments = parser.parse_args()
    make_phantom(arguments.destination, reverse_last=arguments.reverse_last)
