# Copyright (c) 2021-2026 The University of Texas Southwestern Medical Center.
# All rights reserved. See LICENSE.md for license terms.
"""Bound offline BigStitcher work and retain disconnected tile evidence."""

import json

import numpy as np
import pytest

from navigate.tools.slab_bigstitcher import (
    connected_components,
    fusion_grid,
    fusion_sample_indices,
    overlap_sample_points,
    parallelepiped_overlap,
    write_fusion_viewer,
)


def test_registration_components_do_not_invent_height_links():
    assert connected_components([3, 0, 2, 1, 9], [(0, 1), (2, 3)]) == [
        [0, 1],
        [2, 3],
        [9],
    ]


def test_sheared_fusion_grid_contains_all_voxel_centers():
    affine = np.array([[0, -0.7, 1.4, -40], [0.23, 0, 0, 10], [0, 0.7, 0, -5]])
    lower, upper = fusion_grid([affine], [[31, 21, 11]], 2, 10000)
    np.testing.assert_array_equal(lower, [-27, 5, -3])
    np.testing.assert_array_equal(upper, [-13, 9, 5])


def test_fusion_voxel_allowance_checks_before_allocation():
    affine = np.eye(4)[:3]
    with pytest.raises(ValueError, match="allowance"):
        fusion_grid([affine], [[1000, 1000, 1000]], 1, 1000)


@pytest.mark.parametrize("spacing", [0, -1, float("nan"), float("inf")])
def test_fusion_grid_rejects_invalid_spacing(spacing):
    with pytest.raises(ValueError, match="positive"):
        fusion_grid([np.eye(4)[:3]], [[3, 3, 3]], spacing, 1000)


def test_overlap_score_samples_stay_inside_all_before_after_images():
    initial = np.array([[1, 0.4, 0, 0], [0, 1, 0, 0], [0, 0, 1, 0.0]])
    after = initial.copy()
    after[:, 3] = [8, 0, 0]
    points = overlap_sample_points([initial, after], [[20, 20, 20]] * 2, 256)
    assert len(points) == 256
    for matrix in (initial, after):
        local = (points - matrix[:, 3]) @ np.linalg.inv(matrix[:, :3]).T
        assert np.all(local >= 1) and np.all(local <= 18)
    after[0, 3] = 100
    assert overlap_sample_points([initial, after], [[20, 20, 20]] * 2).shape == (0, 3)


def test_overlap_reports_perpendicular_height_width_with_oblique_pixels():
    first = np.array([[0, -0.7, 1.4, 0], [0.23, 0, 0, 0], [0, 0.7, 0, 0.0]])
    second = first.copy()
    # 95 camera-row voxel steps leave only five voxel cells of overlap.
    second[:, 3] = first[:, :3] @ [0, 95, 0]
    result = parallelepiped_overlap(first, second, [100] * 3, [100] * 3)
    np.testing.assert_allclose(result["local_axis_lengths_voxels"], [100, 5, 100])
    assert result["face_normal_widths_um"][1] == pytest.approx(3.5)
    assert result["fractions_of_first_axis_lengths"][1] == pytest.approx(0.05)
    second[:, 2] *= -1
    assert not parallelepiped_overlap(first, second, [100] * 3, [100] * 3)["available"]


def test_fusion_viewer_maps_voxel_centers_without_half_pixel_shift(tmp_path):
    write_fusion_viewer(
        tmp_path,
        {
            "voxel_size_um": [2, 3, 4],
            "origin_um": [-40, 20, 8],
            "shape_xyz": [11, 21, 31],
        },
    )
    state = json.loads((tmp_path / "fusion-viewer-state.json").read_text())
    transform = np.asarray(state["layers"][0]["source"][0]["transform"]["matrix"])
    np.testing.assert_allclose(transform @ [0.5, 0.5, 0.5, 1], [-40, 20, 8])
    np.testing.assert_allclose(transform @ [10.5, 20.5, 30.5, 1], [-20, 80, 128])
    launcher = (tmp_path / "launch_fusion.py").read_text()
    compile(launcher, str(tmp_path / "launch_fusion.py"), "exec")
    assert 'mode="r"' in launcher


@pytest.mark.parametrize("geometry", [fusion_grid, overlap_sample_points])
def test_geometry_rejects_mismatched_transform_and_shape_lists(geometry):
    args = ([np.eye(4)[:3]], [])
    if geometry is fusion_grid:
        args += (1, 1000)
    with pytest.raises(ValueError, match="One shape"):
        geometry(*args)


def test_fusion_audit_includes_narrow_height_overlap_between_grid_planes():
    first = np.eye(4)[:3]
    second = first.copy()
    second[2, 3] = 96
    indices = fusion_sample_indices(
        np.array([0, 0, 0]),
        np.array([19, 19, 195]),
        1,
        [first, second],
        [[20, 20, 100]] * 2,
    )
    assert np.any((indices[:, 2] >= 97) & (indices[:, 2] <= 98))
    assert len(indices) > 16**3
