"""Raw BDV geometry overrides and bounded registration proxies preserve sources."""

import json
import math
import xml.etree.ElementTree as ET
from dataclasses import replace
from pathlib import Path

import numpy as np
import pytest

from navigate.model.slab_export import export_slab, main
from navigate.model.slab_manifest import load_slab_manifest
from navigate.tools.slab_derived_optics import DerivedOpticalGeometry
from navigate.tools.slab_geometry import Bounds3D, plan_slab
from navigate.tools.slab_optical_geometry import (
    OpticalGeometryDocument,
    default_optical_geometry,
)
from navigate.tools.slab_reconstruction import SweepTiming
from test.model.test_slab_export import (
    acquire,
    output_plan,
    profile_for,
    read_output,
)
from test.model.test_slab_reader import snapshot
from test.model.test_synthetic_slab_acquisition import make_slab


def derived_135(root: Path) -> DerivedOpticalGeometry:
    """Build explicit nominal +135-degree optics for the source fixture."""
    manifest = load_slab_manifest(root)
    geometry = default_optical_geometry(manifest.plan.calibration)
    for view in geometry["views"]:
        view.update(mode="angle_xz", angle_xz_deg=135.0)
        view["qualification"].update(status="nominal", method="Visual hypothesis")
    return DerivedOpticalGeometry(
        manifest.identity_hash, OpticalGeometryDocument.from_dict(geometry)
    )


def xml_matrices(output: Path) -> dict[int, np.ndarray]:
    """Read BDV matrices in file XYZ input order, independently of the writer."""
    document = ET.parse(output / "dataset.xml")
    return {
        int(node.attrib["setup"]): np.fromstring(
            node.findtext("ViewTransform/affine"), sep=" "
        ).reshape(3, 4)
        for node in document.findall("ViewRegistrations/ViewRegistration")
    }


@pytest.mark.parametrize("direction", [-1, 1])
@pytest.mark.parametrize("format", ["n5", "bdv"])
def test_derived_raw_subset_keeps_trajectory_pixels_and_135_placement(
    tmp_path: Path, direction: int, format: str
) -> None:
    root, plan = acquire(
        tmp_path,
        plan=make_slab(multi=True, direction=direction, channels=("green", "red")),
    )
    before = snapshot(root)
    derived = derived_135(root)
    profile = profile_for(root, timing=SweepTiming(1_000_000))
    indices = [
        index for index, sweep in enumerate(plan.sweeps) if sweep.channel == "green"
    ]
    output = tmp_path / "derived"
    result = export_slab(
        root,
        output,
        profile=profile,
        derived_optics=derived,
        sweep_indices=list(reversed(indices)),
        format=format,
        mode="raw",
    )
    assert result.complete and result.completed_volumes == 4
    metadata = output_plan(output, format)
    assert metadata["selected_sweep_indices"] == indices
    assert metadata["excluded_sweep_indices"] == [
        i for i in range(8) if i not in indices
    ]
    assert metadata["derived_optics"] == derived.to_dict()
    assert metadata["derivation_fingerprint"] == derived.fingerprint
    assert metadata["pixel_processing"] == "unchanged"
    assert metadata["resampling_passes"] == 0
    matrices = xml_matrices(output)
    assert set(matrices) == set(indices)
    assert len({plan.sweeps[i].height_index for i in indices}) == 2
    assert len({plan.sweeps[i].row_index for i in indices}) == 2
    for index in indices:
        pixels, valid = read_output(output, format, index)
        k, r, c = np.indices(pixels.shape)
        np.testing.assert_array_equal(pixels, 17 * k + 3 * r + c)
        assert pixels.dtype == np.uint16 and valid.all()
        sweep = plan.sweeps[index]
        for point in ((0, 0, 0), tuple(size - 1 for size in pixels.shape)):
            frame, row, column = point
            expected = np.asarray(sweep.origin_um, dtype=float)
            expected += np.asarray(sweep.fast_direction) * (
                frame * abs(sweep.signed_step_um) + sweep.speed_um_s * 0.0005
            )
            expected += (row - (sweep.view.shape[0] - 1) / 2) * np.asarray(
                (-1 / math.sqrt(2), 0, 1 / math.sqrt(2))
            )
            expected += (column - (sweep.view.shape[1] - 1) / 2) * np.asarray((0, 1, 0))
            np.testing.assert_allclose(
                matrices[index] @ [column, row, frame, 1], expected
            )
    assert snapshot(root) == before


@pytest.mark.parametrize("direction", [-1, 1])
@pytest.mark.parametrize("format", ["bdv", "n5"])
def test_registration_proxy_means_trim_partial_blocks_and_place_exact_centers(
    tmp_path: Path, direction: int, format: str
) -> None:
    original = make_slab(direction=direction)
    plan = plan_slab(
        original.calibration,
        replace(original.request, bounds=Bounds3D((0, -1, -1), (4, 1, 1))),
    )
    root, _ = acquire(tmp_path, plan=plan)
    before = snapshot(root)
    profile = profile_for(root, timing=SweepTiming(1_000_000))
    derived = derived_135(root)
    output = tmp_path / "proxy"
    result = export_slab(
        root,
        output,
        profile=profile,
        derived_optics=derived,
        format=format,
        mode="raw",
        raw_downsample_zyx=(2, 2, 3),
        resolution_factors_xyz=((1, 1, 1), (2, 2, 2)),
    )
    assert result.complete
    pixels, valid = read_output(output, format, 0)
    assert pixels.shape == (2, 2, 2) and valid.all()
    frame, row, column = np.indices((4, 4, 6))
    source = 17 * frame + 3 * row + column
    expected = np.rint(source.reshape(2, 2, 2, 2, 2, 3).mean(axis=(1, 3, 5))).astype(
        np.uint16
    )
    np.testing.assert_array_equal(pixels, expected)
    metadata = output_plan(output, format)
    assert metadata["pixel_processing"] == "block_mean_registration_proxy"
    assert metadata["resampling_passes"] == 1
    assert metadata["raw_downsample_zyx"] == [2, 2, 3]
    assert metadata["estimated_pixel_mask_bytes"] == (8 + 1) * 3
    volume = metadata["volumes"][0]
    assert volume["raw_shape_zyx"] == [5, 4, 6]
    assert volume["retained_source_stop_zyx"] == [4, 4, 6]
    assert volume["output_shape_zyx"] == [2, 2, 2]
    affine = xml_matrices(output)[0]
    # The first averaged sample is centered halfway between raw planes/rows,
    # at raw column one. Its physical position includes the original scan sign.
    sweep = plan.sweeps[0]
    expected_center = np.asarray(sweep.origin_um) + np.asarray(sweep.fast_direction) * (
        0.5 + sweep.speed_um_s * 0.0005
    )
    expected_center += -1 * np.asarray((-1 / math.sqrt(2), 0, 1 / math.sqrt(2)))
    expected_center += -1.5 * np.asarray((0, 1, 0))
    np.testing.assert_allclose(affine @ [0, 0, 0, 1], expected_center)
    assert snapshot(root) == before


@pytest.mark.parametrize("selection", [[], [0, 0], [True], [-1], [100]])
def test_invalid_selection_does_not_create_output(tmp_path: Path, selection) -> None:
    root, _ = acquire(tmp_path)
    output = tmp_path / "export"
    with pytest.raises(ValueError, match="[Ss]elect|[Ss]weep"):
        export_slab(root, output, format="bdv", mode="raw", sweep_indices=selection)
    assert not output.exists()


def test_selected_complete_strip_retains_incomplete_source_status(
    tmp_path: Path,
) -> None:
    root, _ = acquire(tmp_path, plan=make_slab(multi=True), stop_after_sweep=True)
    output = tmp_path / "subset"
    result = export_slab(
        root,
        output,
        format="n5",
        mode="raw",
        incomplete_policy="skip",
        sweep_indices=[0],
    )
    assert result.status == "partial" and not result.source_complete
    metadata = output_plan(output, "n5")
    assert metadata["source"]["skipped_sweep_indices"] == [1, 2, 3]
    assert metadata["excluded_sweep_indices"] == []


@pytest.mark.parametrize("fault", ["identity", "registration", "center"])
def test_derived_geometry_validation_is_before_output_creation(
    tmp_path: Path, fault: str
) -> None:
    root, _ = acquire(tmp_path)
    derived = derived_135(root)
    profile = profile_for(root)
    if fault == "identity":
        derived = replace(derived, source_manifest_identity="0" * 64)
    elif fault == "registration":
        profile = profile_for(root, translation=(1, 0, 0))
    else:
        document = derived.geometry.to_dict()
        document["views"][0]["center_um"] = [1, 0, 0]
        derived = replace(derived, geometry=OpticalGeometryDocument.from_dict(document))
    output = tmp_path / "rejected"
    with pytest.raises(ValueError):
        export_slab(
            root,
            output,
            profile=profile,
            derived_optics=derived,
            format="n5",
            mode="raw",
        )
    assert not output.exists()


def test_pyramid_bytes_are_included_in_preflight(tmp_path: Path) -> None:
    root, _ = acquire(tmp_path)
    output = tmp_path / "rejected"
    with pytest.raises(ValueError, match="byte limit"):
        export_slab(
            root,
            output,
            format="n5",
            mode="raw",
            max_output_bytes=4 * 4 * 6 * 3,
            resolution_factors_xyz=((1, 1, 1), (2, 2, 2)),
        )
    assert not output.exists()


@pytest.mark.parametrize("bound_document", [False, True])
def test_cli_optics_subset_and_proxy_options(
    tmp_path: Path, capsys, bound_document: bool
) -> None:
    root, _ = acquire(tmp_path)
    derived = derived_135(root)
    document = tmp_path / "optics.json"
    document.write_text(
        json.dumps(derived.to_dict() if bound_document else derived.geometry.to_dict())
    )
    output = tmp_path / "proxy"
    assert (
        main(
            [
                str(root),
                str(output),
                "--format",
                "n5",
                "--mode",
                "raw",
                "--derive-optics",
                str(document),
                "--sweeps",
                "0",
                "--raw-downsample-zyx",
                "2",
                "2",
                "3",
                "--resolutions-xyz",
                "1,1,1",
                "2,2,2",
            ]
        )
        == 0
    )
    assert json.loads(capsys.readouterr().out)["status"] == "complete"
    assert output_plan(output, "n5")["derived_optics"] == derived.to_dict()


def test_cli_rejects_nonobject_optical_document(tmp_path: Path, capsys) -> None:
    document = tmp_path / "invalid.json"
    document.write_text("[]")
    assert (
        main(
            [
                str(tmp_path / "source"),
                str(tmp_path / "output"),
                "--derive-optics",
                str(document),
            ]
        )
        == 1
    )
    response = json.loads(capsys.readouterr().out)
    assert response["status"] == "failed" and "JSON object" in response["error"]


@pytest.mark.parametrize(
    "kwargs",
    [
        {"raw_downsample_zyx": (0, 1, 1)},
        {"raw_downsample_zyx": (True, 1, 1)},
        {"raw_downsample_zyx": (2, 2)},
        {"raw_downsample_zyx": (2, 2, 2), "mode": "reconstructed"},
        {"resolution_factors_xyz": ((2, 2, 2),)},
        {"resolution_factors_xyz": ((1, 1, 1), (2, 2, 2), (3, 4, 4))},
        {"resolution_factors_xyz": ((1, 1, 1), (1, 1, 1))},
        {
            "resolution_factors_xyz": ((1, 1, 1), (2, 2, 2)),
            "format": "zarr",
            "mode": "reconstructed",
        },
    ],
)
def test_invalid_proxy_and_pyramid_settings_are_rejected_before_source_read(
    tmp_path: Path, kwargs: dict
) -> None:
    with pytest.raises(ValueError):
        export_slab(
            tmp_path / "source",
            tmp_path / "output",
            **{"format": "n5", "mode": "raw", **kwargs},
        )
    assert not (tmp_path / "output").exists()
