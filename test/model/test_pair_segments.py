"""Segmented strips use a single signed encoder lattice across independently armed batches."""

import json
from pathlib import Path
from xml.etree import ElementTree

import numpy as np
import pytest

from navigate.model.devices.APIs.asi.native_raster import native_execution_groups
from navigate.model.slab_acquisition import SlabAcquisitionService, _normalize
from navigate.model.slab_manifest import plan_from_dict, plan_to_dict
from navigate.model.slab_reader import open_saved_slab
from navigate.tools.simulate_dual_slab import example_settings
from navigate.tools.slab_reconstruction import SweepTransform, ReconstructionCalibration


@pytest.mark.parametrize("direction", [-1, 1])
def test_segmented_pair_lattice(tmp_path: Path, direction: int) -> None:
    settings = example_settings(tmp_path / "long", direction=direction)
    settings["calibration"]["axes"][0]["limits_um"] = [-160000, 160000]
    settings["request"]["bounds"].update(
        lower=[-150000, -10, -5], upper=[150000, 10, 5]
    )
    settings["instrument"]["motion"]["max_frames"] = 524272
    _, whole = _normalize(settings)
    _, automatic = _normalize(dict(settings, backend="physical", settling_time_ms=2000))
    assert automatic.request.segment_frames == 65534
    assert automatic.total_frames == whole.total_frames
    settings["request"]["segment_frames"] = 65534
    _, plan = _normalize(settings)
    assert plan == plan_from_dict(plan_to_dict(plan))
    assert plan.total_frames == whole.total_frames
    groups = native_execution_groups(plan, paired=True, max_rows=8, max_frames=524272)
    assert len(groups) == 8 and all(len(g) == 4 for g in groups)
    assert all(len({plan.sweeps[i].segment_index for i in g}) == 1 for g in groups)
    for original in whole.sweeps:
        parts = [
            s
            for s in plan.sweeps
            if (s.height_index, s.row_index, s.view)
            == (original.height_index, original.row_index, original.view)
        ]
        assert len(parts) == 4
        offset = 0
        timing = ReconstructionCalibration(
            dict(plan.view_timings)[original.view.view_id]
        )
        ref = SweepTransform(original, timing)
        for index, s in enumerate(parts):
            assert (s.segment_index, s.segment_count, s.segment_start) == (
                index,
                4,
                offset,
            )
            assert s.frame_count <= 65534 and s.signed_step_um * direction > 0
            mat = SweepTransform(s, timing)
            for j in (0, s.frame_count - 1):
                assert s.frame_position(j) == pytest.approx(
                    original.frame_position(j + offset)
                )
                np.testing.assert_allclose(
                    mat.map_points([j, 2, 7]),
                    ref.map_points([j + offset, 2, 7]),
                    atol=1e-8,
                )
            offset += s.frame_count
        assert offset == original.frame_count
    settings["request"]["max_sweeps"] = 8
    with pytest.raises(ValueError, match="max_sweeps"):
        _normalize(settings)


@pytest.mark.parametrize("direction", [-1, 1])
def test_segmented_volume_reload_and_projects(tmp_path: Path, direction: int) -> None:
    root = tmp_path / "run"
    settings = example_settings(root, direction=direction)
    settings["request"]["segment_frames"] = 10
    service = SlabAcquisitionService()
    preview = service.preview(settings)["preview"]
    service.start(preview["normalized_settings"])
    assert service.join(60)
    status = service.status()
    for key in ("status", "bigstitcher_status", "visualization_status"):
        assert status[key] == "complete", status
    with open_saved_slab(root) as saved:
        assert len(saved.sweeps) == 16 and saved.source_complete
        assert len({s.sweep.position_key for s in saved.sweeps}) == 8
    xml = ElementTree.parse(Path(status["bigstitcher_directory"]) / "dataset.xml")
    assert len(xml.findall("./SequenceDescription/ViewSetups/ViewSetup")) == 16
    assert len(xml.findall("./SequenceDescription/ViewSetups/Attributes/Tile")) == 8
    folder = Path(status["neuroglancer_directory"])
    state = json.loads((folder / "state.template.json").read_bytes())
    assert len({s["name"] for s in state["layers"]}) == 16
    # Neuroglancer indexes frame/row/column from a voxel corner, BDV
    # indexes column/row/frame from a voxel center. Compare all segments.
    registrations = xml.findall("./ViewRegistrations/ViewRegistration")
    assert len(registrations) == 16
    for node in registrations:
        layer = state["layers"][int(node.attrib["setup"])]
        matrix = np.asarray(layer["source"]["transform"]["matrix"])
        affine = np.fromstring(node.findtext("ViewTransform/affine"), sep=" ").reshape(
            3, 4
        )
        np.testing.assert_allclose(matrix[:, :3], affine[:, 2::-1], atol=1e-10, rtol=0)
        np.testing.assert_allclose(
            matrix @ [0.5, 0.5, 0.5, 1.0], affine[:, 3], atol=1e-10, rtol=0
        )


def test_pair_disk_budget_uses_selected_filesystem(tmp_path: Path, monkeypatch) -> None:
    from types import SimpleNamespace
    from navigate.model.slab_acquisition import _pair_storage

    settings = example_settings(tmp_path / "parent" / "child")
    _, plan = _normalize(settings)
    settings["backend"] = "physical"

    def space(path: Path) -> SimpleNamespace:
        assert path == tmp_path
        return SimpleNamespace(free=plan.total_bytes - 1)

    monkeypatch.setattr("navigate.model.slab_acquisition.shutil.disk_usage", space)
    free, error = _pair_storage(plan, settings)
    assert free == plan.total_bytes - 1 and "Raw paired images" in error
    assert _pair_storage(plan, dict(settings, resume=True)) == (free, None)
