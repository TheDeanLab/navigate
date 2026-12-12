"""Automatic viewer publication follows durable, safely completed acquisitions."""

import json
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock

import numpy as np
import pytest

from navigate.model.slab_acquisition import SlabAcquisitionService
from navigate.model.slab_manifest import load_slab_manifest
from navigate.model.slab_neuroglancer import export_neuroglancer
from navigate.model.synthetic_sweep import SyntheticSweepBackend
from navigate.tools.slab_calibration import SlabCalibration
from navigate.tools.slab_optical_geometry import default_optical_geometry
from test.model.test_slab_acquisition import frozen, settings_for
from test.model.test_synthetic_slab_acquisition import read_attempt


@pytest.mark.parametrize("direction", [1, -1])
def test_default_export_preserves_nominal_optics_and_signed_strip_placement(
    tmp_path, direction
):
    """A two-row/two-height run publishes its frozen +135-degree geometry."""
    settings = settings_for(tmp_path, multi=True)
    settings["optical_microscope"] = "tilted-microscope"
    settings["request"].update(direction=direction, spacing_mode="mechanical")
    settings["request"]["bounds"] = {
        "lower": [0, -5, -2],
        "upper": [3, 5, 2],
    }
    settings["optical_geometry"] = default_optical_geometry(
        SlabCalibration.from_dict(settings["calibration"])
    )
    optical_view = settings["optical_geometry"]["views"][0]
    optical_view.update(mode="angle_xz", angle_xz_deg=135)
    optical_view["qualification"]["status"] = "nominal"
    service = SlabAcquisitionService()
    normalized = frozen(service, settings)
    assert normalized["save_neuroglancer"] is True
    assert normalized["optical_microscope"] == "tilted-microscope"
    service.start(normalized)
    assert service.join(10), service.status()
    status = service.status()
    assert status["status"] == "complete"
    assert status["visualization_status"] == "complete"
    assert status["visualization_error"] is None
    package = Path(status["neuroglancer_directory"])
    assert package == tmp_path / "slab" / "visualization" / "neuroglancer"
    sources = json.loads((package / "sources.json").read_text())
    state = json.loads((package / "state.template.json").read_text())
    optics = json.loads((package / "optical-geometry.json").read_text())
    assert optics == settings["optical_geometry"]
    assert optics["views"][0]["qualification"]["status"] == "nominal"
    assert any("nominal" in warning for warning in sources["warnings"])
    assert sources["source_root"] == "../.."
    assert sources["source_complete"]
    assert len(sources["sources"]) == len(state["layers"]) == 4
    assert state["dimensions"] == {axis: [1e-6, "m"] for axis in "xyz"}
    manifest = load_slab_manifest(tmp_path / "slab")
    assert len(manifest.plan.height_positions_um) == 2
    assert len(manifest.plan.slow_positions_um) == 2
    assert manifest.requested_context["optical_geometry"] == optics
    for descriptor, sweep, attempt in zip(
        sources["sources"], manifest.plan.sweeps, manifest.attempts
    ):
        assert descriptor["height_index"] == sweep.height_index
        assert descriptor["row_index"] == sweep.row_index
        records, checkpoint = read_attempt(attempt.result)
        assert checkpoint["complete"] and len(records) == sweep.frame_count
        # Signed frame increments are mechanical motion; native camera rows
        # retain the same tilted basis in both acquisition directions.
        matrix = np.asarray(descriptor["matrix"])
        np.testing.assert_allclose(matrix[:, 0], [direction, 0, 0])
        np.testing.assert_allclose(
            matrix[:, 1], [-np.sqrt(0.5), 0, np.sqrt(0.5)], atol=1e-12
        )
        np.testing.assert_allclose(matrix[:, 2], [0, 1, 0])
        for index in ((0, 0, 0), tuple(n - 1 for n in descriptor["shape"])):
            # Synthetic timing is known. Exposure midpoint contributes a
            # direction-dependent displacement in the exported affine.
            ordinal, row, column = np.asarray(index) + descriptor["crop_start"]
            expected = np.asarray(sweep.image_point(int(ordinal), row, column))
            expected[0] += direction * 0.008
            actual = matrix[:, :3] @ (np.asarray(index) + 0.5) + matrix[:, 3]
            np.testing.assert_allclose(actual, expected, atol=1e-12)


def test_explicit_export_opt_out_is_preserved(tmp_path, monkeypatch):
    exporter = Mock(side_effect=AssertionError("Export explicitly disabled"))
    monkeypatch.setattr(
        "navigate.model.slab_neuroglancer.export_neuroglancer", exporter
    )
    settings = settings_for(tmp_path)
    settings["save_neuroglancer"] = False
    service = SlabAcquisitionService()
    normalized = frozen(service, settings)
    assert normalized["save_neuroglancer"] is False
    service.start(normalized)
    assert service.join(10)
    assert service.status()["status"] == "complete"
    assert service.status()["visualization_status"] == "disabled"
    assert service.status()["neuroglancer_directory"] is None
    assert not (tmp_path / "slab" / "visualization").exists()
    exporter.assert_not_called()


@pytest.mark.parametrize(
    "field,value",
    [("save_neuroglancer", "false"), ("optical_microscope", 7)],
)
def test_invalid_viewer_preferences_fail_before_acquisition(tmp_path, field, value):
    settings = settings_for(tmp_path)
    settings[field] = value
    with pytest.raises(ValueError):
        frozen(SlabAcquisitionService(), settings)
    assert not (tmp_path / "slab").exists()


def test_export_failure_preserves_acquisition_and_allows_next_run(
    tmp_path, monkeypatch
):
    exporter = Mock(side_effect=OSError("Visualization volume is read-only"))
    monkeypatch.setattr(
        "navigate.model.slab_neuroglancer.export_neuroglancer", exporter
    )
    service = SlabAcquisitionService()
    settings = settings_for(tmp_path)
    service.start(frozen(service, settings))
    assert service.join(10)
    status = service.status()
    assert status["status"] == "complete" and status["cleanup_safe"]
    assert status["error"] is None and not status["recovery_required"]
    assert status["visualization_status"] == "failed"
    assert status["visualization_error"] == "Visualization volume is read-only"
    assert status["neuroglancer_directory"] is None
    manifest = load_slab_manifest(tmp_path / "slab")
    assert all(attempt.execution_complete for attempt in manifest.attempts)
    assert all(
        read_attempt(attempt.result)[1]["complete"] for attempt in manifest.attempts
    )
    monkeypatch.setattr(
        "navigate.model.slab_neuroglancer.export_neuroglancer",
        export_neuroglancer,
    )
    settings["output_directory"] = str(tmp_path / "next-slab")
    service.start(frozen(service, settings))
    assert service.join(10)
    assert service.status()["status"] == "complete"
    assert service.status()["visualization_status"] == "complete"


@pytest.mark.parametrize("outcome", ["cancelled", "failed", "cleanup"])
def test_incomplete_or_unsafe_acquisitions_never_publish_viewer(
    tmp_path, monkeypatch, outcome
):
    exporter = Mock(side_effect=AssertionError("Unsafe export"))
    monkeypatch.setattr(
        "navigate.model.slab_neuroglancer.export_neuroglancer", exporter
    )

    def backend(config):
        methods = ("restore_stage",) if outcome == "cleanup" else ()
        drop = (1,) if outcome == "failed" else ()
        return SyntheticSweepBackend(
            replace(config, fail_methods=methods, drop_launches=drop)
        )

    def emit(value):
        if outcome == "cancelled" and value["status"] == "progress":
            service.cancel()

    service = SlabAcquisitionService(backend_factory=backend, emit=emit)
    service.start(frozen(service, settings_for(tmp_path, multi=True)))
    assert service.join(10) is (outcome != "cleanup")
    status = service.status()
    assert status["status"] != "complete" or status["recovery_required"]
    assert status["visualization_status"] == "skipped"
    assert status["neuroglancer_directory"] is None
    assert status["visualization_error"] is None
    assert not (tmp_path / "slab" / "visualization").exists()
    exporter.assert_not_called()
