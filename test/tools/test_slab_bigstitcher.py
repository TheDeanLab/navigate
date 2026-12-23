# Copyright (c) 2021-2026 The University of Texas Southwestern Medical Center.
# All rights reserved. See LICENSE.md for license terms.
"""Bound offline BigStitcher work and retain disconnected tile evidence."""

import json
from pathlib import Path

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


def test_fiji_runtime_ignores_pending_updates_jdk_jars_and_deletion_markers(
    tmp_path, monkeypatch
):
    from navigate.tools.slab_bigstitcher import fiji_runtime

    monkeypatch.setattr("navigate.tools.slab_bigstitcher.sys.platform", "linux")
    installed = ["jars/a.jar", "jars/linux64/native.jar", "plugins/BigStitcher.jar"]
    ignored = ["update/jars/a.jar", "java/jdk/lib/rt.jar", "arbitrary/extra.jar"]
    for name in installed + ignored + ["java/jdk/lib/server/libjvm.so"]:
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"installed")
    (tmp_path / "jars/deleted.jar").touch()
    # A pending updater runtime must not influence runtime selection either.
    pending = tmp_path / "update/java/other/libjvm.so"
    pending.parent.mkdir(parents=True)
    pending.write_bytes(b"pending")
    jvm, jars = fiji_runtime(tmp_path)
    assert jvm == tmp_path / "java/jdk/lib/server/libjvm.so"
    assert jars == tuple(sorted(tmp_path / name for name in installed))


@pytest.mark.parametrize(
    "platform,library",
    [("win32", "jvm.dll"), ("darwin", "libjvm.dylib"), ("linux", "libjvm.so")],
)
def test_multiple_fiji_runtimes_require_explicit_java_home(
    tmp_path, monkeypatch, platform, library
):
    from navigate.tools.slab_bigstitcher import fiji_runtime

    monkeypatch.setattr("navigate.tools.slab_bigstitcher.sys.platform", platform)
    (tmp_path / "jars").mkdir()
    (tmp_path / "jars/a.jar").write_bytes(b"installed")
    for name in ("jdk-b", "jdk-a"):
        path = tmp_path / "java" / name / "lib" / library
        path.parent.mkdir(parents=True)
        path.write_bytes(b"jvm")
    with pytest.raises(ValueError, match="--java-home"):
        fiji_runtime(tmp_path)
    home = tmp_path / "java/jdk-b"
    assert fiji_runtime(tmp_path, home)[0] == home / "lib" / library


def test_reregistration_drops_links_not_accepted_by_current_run():
    from types import SimpleNamespace
    from navigate.tools.slab_bigstitcher import clear_pairwise_results

    class JavaMap(dict):
        def size(self) -> int:
            return len(self)

    results = JavaMap({(0, 1): "stale accepted", (1, 2): "now rejected"})
    data = SimpleNamespace(
        getStitchingResults=lambda: SimpleNamespace(getPairwiseResults=lambda: results)
    )
    assert clear_pairwise_results(data) == 2
    results[(0, 2)] = "accepted in this run"
    assert connected_components([0, 1, 2], list(results)) == [[0, 2], [1]]
    assert list(results.values()) == ["accepted in this run"]


@pytest.mark.parametrize("accepted", [False, True])
def test_saved_reregistration_keeps_only_current_links_and_other_metadata(
    tmp_path, accepted
):
    import xml.etree.ElementTree as ET
    from navigate.tools.slab_bigstitcher import replace_saved_pairwise_results

    path = tmp_path / "registered.xml"
    path.write_text("""<SpimData><BasePath type="relative">.</BasePath>
<ViewRegistrations><ViewRegistration setup="0"/></ViewRegistrations>
<StitchingResults><PairwiseResult id="old"/><PairwiseResult id="current"/>
<OtherMetadata evidence="keep"/></StitchingResults></SpimData>""")
    current = (
        '<StitchingResults><PairwiseResult id="current"/></StitchingResults>'
        if accepted
        else "<StitchingResults/>"
    )
    replace_saved_pairwise_results(path, current)
    root = ET.parse(path).getroot()
    links = root.findall("StitchingResults/PairwiseResult")
    assert [node.get("id") for node in links] == (["current"] if accepted else [])
    assert root.find("StitchingResults/OtherMetadata").get("evidence") == "keep"
    assert root.find("ViewRegistrations/ViewRegistration").get("setup") == "0"
    assert root.find("BasePath").text == "."


def test_bundled_blosc_directory_is_passed_to_jna(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from navigate.tools import slab_bigstitcher

    monkeypatch.setattr(slab_bigstitcher.sys, "platform", "linux")
    assert slab_bigstitcher.fiji_native_options(tmp_path) == ()
    folder = tmp_path / "lib" / "linux64"
    folder.mkdir(parents=True)
    assert slab_bigstitcher.fiji_native_options(tmp_path) == (
        f"-Djna.library.path={folder}",
    )
