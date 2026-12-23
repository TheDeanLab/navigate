# Copyright (c) 2021-2026 The University of Texas Southwestern Medical Center.
# All rights reserved. See LICENSE.md for license terms.
"""Known rigid camera displacement on two-row, two-height opposite shears."""

from __future__ import annotations

import copy
import json

import numpy as np
import pytest
import zarr

from navigate.model.slab_acquisition import SlabAcquisitionService
from navigate.model.slab_pair_registration import (
    main,
    register_pair,
    _geometry,
    _transforms,
)
from navigate.model.slab_neuroglancer import start_viewer
from navigate.model.slab_reader import open_saved_slab
from navigate.model.slab_resampling import CartesianGrid
from navigate.tools.simulate_dual_slab import example_settings


@pytest.mark.parametrize("direction", [-1, 1])
@pytest.mark.parametrize("segmented", [False, True])
def test_recover_known_displacement_and_check_fusion(
    tmp_path, direction, segmented: bool
) -> None:
    root = tmp_path / "pair"
    settings = example_settings(root, direction=direction)
    if segmented:
        settings["request"]["segment_frames"] = 10
    service = SlabAcquisitionService()
    service.start(service.preview(settings)["preview"]["normalized_settings"])
    assert service.join(30)
    assert service.status()["status"] == "complete"
    original = (root / "slab_manifest.json").read_bytes()
    with open_saved_slab(root) as saved:
        transforms = _transforms(saved, _geometry(saved))
        a, b = transforms[0], transforms[2]
        angle = 0.03
        c, s = np.cos(angle), np.sin(angle)
        rot = np.array([[c, -s, 0], [s, c, 0], [0, 0, 1]])
        shift = np.array([0.4, 0.13, -0.21])
        center = b.map_points(np.mean(b.valid_bounds_zyx, axis=1))
        world = center + np.array(
            [[1, 0, 0], [0, 1, 0], [0, 0, 1], [-1, 0, 0], [0, 0, -1]]
        )
        pairs = [
            [[0, *left], [2, *right]]
            for left, right in zip(
                a.inverse_points(world @ rot.T + shift).tolist(),
                b.inverse_points(world).tolist(),
            )
        ]
        marks = dict(
            identity_hash=saved.manifest.identity_hash,
            reference="quest",
            moving="quest_b",
            fit=pairs[:-1],
            check=pairs[-1:],
        )
        result = register_pair(saved, marks, max_error_um=0.001)
        for i, matrix in result.corrections().items():
            if transforms[i].sweep.view.view_id == "quest":
                np.testing.assert_array_equal(matrix, np.eye(4))
            else:
                np.testing.assert_allclose(matrix[:3, :3], rot, atol=1e-10)
                np.testing.assert_allclose(matrix[:3, 3], shift, atol=1e-10)
        bad = copy.deepcopy(marks)
        bad["check"][0][1][1] += 1
        with pytest.raises(ValueError, match="Worst landmark"):
            register_pair(saved, bad, max_error_um=0.01)
        for invalid, reason in [
            (dict(marks, identity_hash="old"), "belong"),
            (dict(marks, fit=pairs[:1] * 3), "noncollinear"),
            (dict(marks, fit=[pairs[0][::-1]] * 3), "wrong camera"),
        ]:
            with pytest.raises(ValueError, match=reason):
                register_pair(saved, invalid, max_error_um=0.01)
    grid = CartesianGrid((-15, -15, -15), (0.5, 0.5, 0.5), (61, 61, 61))
    points = tmp_path / "landmarks.json"
    spec = tmp_path / "region.json"
    points.write_text(json.dumps(marks))
    spec.write_text(json.dumps(grid.to_dict()))
    main(
        [
            str(root),
            str(points),
            "registered",
            "--max-error-um",
            "0.001",
            "--grid",
            str(spec),
        ]
    )
    folder = root / "reconstructions" / "registered"
    data = zarr.open_group(str(folder / "fusion.zarr"), mode="r")
    count = data["view_count"][:]
    mean = data["mean"][:]
    assert set(np.unique(count)) == {0, 1, 2}
    assert np.array_equal(count > 0, np.isfinite(mean))
    assert mean[count == 2].max() > 0
    if segmented:
        # A fractional frame just beyond A's first segment needs its next
        # segment for interpolation. B also sees this part of the specimen.
        xyz = (
            np.indices(count.shape).reshape(3, -1)[::-1].T * grid.spacing_xyz_um
            + grid.origin_xyz_um
        )
        k, row, col = a.inverse_points(xyz).T
        seam = (k > a.sweep.frame_count - 1) & (k < a.sweep.frame_count)
        for values, (lo, hi) in zip((row, col), a.valid_bounds_zyx[1:]):
            seam &= (values > lo) & (values < hi)
        uvw = b.inverse_points((xyz[seam] - shift) @ rot)
        lo, hi = np.asarray(b.valid_bounds_zyx).T
        both = ((uvw > lo) & (uvw < hi)).all(axis=1)
        assert both.any()
        assert (count.ravel()[seam][both] == 2).all()
    assert data.attrs["registration"] == result.to_dict()
    viewer = start_viewer(folder, open_browser=False)
    viewer.close()
    assert (root / "slab_manifest.json").read_bytes() == original
