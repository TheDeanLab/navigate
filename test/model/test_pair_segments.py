"""Segmented strips use a single signed encoder lattice across independently armed batches."""

from dataclasses import replace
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


@pytest.mark.parametrize("direction", [-1, 1])
@pytest.mark.parametrize("mode", ["interleaved", "path_a", "path_b"])
@pytest.mark.parametrize("adapter", ["asi", "zaber"])
def test_400_mm_strip_respects_selected_controller(
    tmp_path: Path, direction: int, mode: str, adapter: str
) -> None:
    """Exercise planning only. No new physical profile is authorized."""
    settings = example_settings(tmp_path / "long", mode=mode, direction=direction)
    settings["instrument"]["stage"]["adapter"] = adapter
    settings["instrument"]["motion"]["max_frames"] = 524272
    settings["calibration"]["axes"][0]["limits_um"] = [-201000, 201000]
    settings["request"]["bounds"].update(lower=[-200000, -5, -1], upper=[200000, 5, 1])
    _, plan = _normalize(dict(settings, backend="physical", settling_time_ms=2000))
    assert plan.request.segment_frames == (65534 if adapter == "asi" else None)
    line = [s for s in plan.sweeps if s.view == plan.sweeps[0].view]
    assert len(line) == (5 if adapter == "asi" else 1)
    assert sum(s.frame_count for s in line) > 285710
    for left, right in zip(line, line[1:]):
        assert left.fast_end_um + direction * 1.4 == pytest.approx(right.fast_start_um)
    assert plan_from_dict(plan_to_dict(plan)) == plan


@pytest.mark.parametrize("mm", [28, 56, 98])
@pytest.mark.parametrize("native", [False, True])
def test_pair_frame_budget_applies_below_and_above_firmware_limit(
    tmp_path: Path, mm: int, native: bool
) -> None:
    settings = example_settings(tmp_path / "long")
    settings["calibration"]["axes"][0]["limits_um"] = [-200000, 200000]
    settings["request"]["bounds"].update(
        lower=[-mm * 500, -10, -5], upper=[mm * 500, 10, 5]
    )
    settings["instrument"]["motion"]["max_frames"] = 36000
    _, plan = _normalize(
        dict(
            settings,
            backend="physical",
            settling_time_ms=2000,
            scan_execution="native" if native else "independent",
        )
    )
    assert all(s.frame_count <= (18000 if native else 36000) for s in plan.sweeps)
    if native:
        groups = native_execution_groups(plan, paired=True, max_frames=36000)
        assert all(
            sum(plan.sweeps[i].frame_count for i in g[::2]) <= 36000 for g in groups
        )


def test_planning_uses_the_installed_controller_limit(
    tmp_path: Path, monkeypatch
) -> None:
    from typing import Any, Mapping
    from navigate.model import slab_device_interfaces as devices

    class ShortLineController(devices.SlabStageAdapter):
        @classmethod
        def max_frames_per_line(cls, stage: Mapping[str, Any]) -> int:
            return stage["adapter_settings"]["line_capacity"]

    monkeypatch.setitem(devices._STAGE_ADAPTERS, "short_line", ShortLineController)
    settings = example_settings(tmp_path / "controller")
    settings.update(backend="physical", settling_time_ms=2000)
    stage = settings["instrument"]["stage"]
    stage.update(adapter="short_line", adapter_settings={"line_capacity": 6})
    _, plan = _normalize(settings)
    assert plan.request.segment_frames == 6
    assert max(s.frame_count for s in plan.sweeps) <= 6
    stage["adapter_settings"]["line_capacity"] = 1
    with pytest.raises(ValueError, match="at least two frames"):
        _normalize(settings)
    stage["adapter"] = "missing"
    with pytest.raises(ValueError, match="No installed slab stage adapter"):
        _normalize(settings)


def test_native_odd_rows_respect_batch_and_explicit_caps(tmp_path: Path) -> None:
    settings = example_settings(tmp_path / "rows", mode="path_b")
    settings.update(backend="physical", settling_time_ms=2000, scan_execution="native")
    settings["request"]["bounds"].update(lower=[-40, -18, -1], upper=[40, 18, 1])
    settings["instrument"]["motion"]["max_frames"] = 60
    for requested, expected in [(None, 20), (15, 15)]:
        settings["request"]["segment_frames"] = requested
        _, plan = _normalize(settings)
        assert len(plan.slow_positions_um) == 3
        assert plan.request.segment_frames == expected
        for batch in native_execution_groups(plan, max_frames=60):
            assert len(batch) == 3
            assert sum(plan.sweeps[i].frame_count for i in batch) <= 60


def test_reconstruction_keeps_a_real_gap_when_segment_is_excluded(
    tmp_path: Path,
) -> None:
    root = tmp_path / "gap"
    settings = example_settings(root, mode="path_a")
    settings["request"]["bounds"].update(lower=[-10, -5, -1], upper=[10, 5, 1])
    settings["request"]["segment_frames"] = 5
    settings.update(save_neuroglancer=False, create_bigstitcher_project=False)
    service = SlabAcquisitionService()
    service.start(service.preview(settings)["preview"]["normalized_settings"])
    assert service.join(30) and service.status()["status"] == "complete"
    with open_saved_slab(root) as source:
        assert len(source.sweeps) >= 3
        incomplete = replace(source, sweeps=source.sweeps[:1] + source.sweeps[2:])
        left, right = incomplete.reconstruction_sweeps()
        assert left.sweep.segment_index == 0 and right.sweep.segment_index == 2
        assert left.shape_zyx[0] + right.shape_zyx[0] == sum(
            s.sweep.frame_count for s in incomplete.sweeps
        )


@pytest.mark.parametrize("direction", [-1, 1])
@pytest.mark.parametrize("fmt", ["zarr", "bdv", "n5"])
def test_segment_reconstruction_matches_continuous_line(
    tmp_path: Path, direction: int, fmt: str
) -> None:
    """The samples between centers four and five need both physical attempts."""
    from navigate.model.slab_export import export_slab
    from test.model.test_slab_export import read_output, output_plan

    results = []
    for segmented in (False, True):
        root = tmp_path / str(segmented)
        settings = example_settings(root, direction=direction)
        settings["request"]["bounds"].update(lower=[-4.5, -5, -1], upper=[4.5, 5, 1])
        settings.update(
            compress_pixels=segmented,
            save_neuroglancer=False,
            create_bigstitcher_project=False,
        )
        if segmented:
            settings["request"]["segment_frames"] = 5
        service = SlabAcquisitionService()
        service.start(service.preview(settings)["preview"]["normalized_settings"])
        assert service.join(30) and service.status()["status"] == "complete"
        if segmented:
            with open_saved_slab(root) as source:
                joined = source.reconstruction_sweeps()
                assert len(joined) == 2
                for line in joined:
                    before, after = line.segments

                    def planes(sweep, begin: int, end: int) -> np.ndarray:
                        return sweep.read_region(
                            (slice(begin, end), slice(0, 5), slice(2, 8))
                        )[0]

                    np.testing.assert_array_equal(
                        planes(line, 3, 7),
                        np.concatenate((planes(before, 3, 5), planes(after, 0, 2))),
                    )
                single = replace(source, sweeps=source.sweeps[:2])
                assert all(
                    not x.segments and x.shape_zyx[0] == 5
                    for x in single.reconstruction_sweeps()
                )
        folder = tmp_path / f"output-{segmented}"
        export_slab(root, folder, format=fmt, spacing_xyz_um=(0.7, 0.5, 0.5))
        meta = output_plan(folder, fmt)
        assert len(meta["volumes"]) == 2
        if segmented:
            assert meta["selected_sweep_indices"] == [0, 1, 2, 3]
            assert meta["volumes"][0]["segment_sweep_indices"] == [0, 2]
        results.append([read_output(folder, fmt, i) for i in range(2)])
    for (raw, valid), (split, covered) in zip(*results):
        assert valid.any()
        np.testing.assert_array_equal(covered, valid)
        # Each simulated stage restart independently rounds its nanosecond
        # exposure clock. A few input pixels differ by one ADC count.
        np.testing.assert_allclose(split[covered], raw[valid], rtol=0, atol=1)
