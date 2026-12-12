"""Frozen optical settings and post-acquisition viewer export, without hardware."""

import copy
import json
from pathlib import Path

import pytest

from navigate.model.slab_acquisition import SlabAcquisitionService
from navigate.model.slab_manifest import load_slab_manifest
from navigate.tools.slab_calibration import SlabCalibration
from navigate.tools.slab_optical_geometry import default_optical_geometry
from test.model.test_slab_acquisition import settings_for


@pytest.mark.parametrize("direction", [1, -1])
def test_completed_synthetic_rows_heights_publish_viewer_and_frozen_geometry(
    tmp_path, direction
):
    settings = settings_for(tmp_path, multi=True)
    settings["request"]["direction"] = direction
    settings["save_neuroglancer"] = True
    settings["optical_geometry"] = default_optical_geometry(
        SlabCalibration.from_dict(settings["calibration"])
    )
    original = copy.deepcopy(settings["optical_geometry"])
    service = SlabAcquisitionService()
    normalized = service.preview(settings)["preview"]["normalized_settings"]
    assert normalized["optical_geometry"] == original
    # Caller changes cannot rewrite the frozen geometry used for acquisition.
    settings["optical_geometry"].clear()
    service.start(normalized)
    assert service.join(20)
    final = service.status()
    assert final["status"] == "complete"
    assert final["cleanup_safe"]
    assert final["visualization_error"] is None
    package = Path(final["neuroglancer_directory"])
    assert package == tmp_path / "slab" / "visualization" / "neuroglancer"
    assert json.loads((package / "sources.json").read_text())
    assert json.loads((package / "state.template.json").read_text())
    manifest = load_slab_manifest(tmp_path / "slab")
    assert manifest.requested_context["optical_geometry"] == original
    assert len(manifest.plan.height_positions_um) == 2
    assert len(manifest.plan.slow_positions_um) == 2
    assert len(manifest.attempts) == 4
    assert all(item.result.complete for item in manifest.attempts)
    assert sum(
        item.result.reconciliation.written_frames for item in manifest.attempts
    ) == (manifest.plan.total_frames)


def test_viewer_export_failure_does_not_reclassify_completed_image_data(
    tmp_path, monkeypatch
):
    def cannot_export(*args, **kwargs):
        raise OSError("viewer volume unavailable")

    monkeypatch.setattr(
        "navigate.model.slab_neuroglancer.export_neuroglancer", cannot_export
    )
    settings = settings_for(tmp_path)
    settings["save_neuroglancer"] = True
    service = SlabAcquisitionService()
    service.start(service.preview(settings)["preview"]["normalized_settings"])
    assert service.join(20)
    final = service.status()
    assert final["status"] == "complete" and final["cleanup_safe"]
    assert final["visualization_error"] == "viewer volume unavailable"
    assert final["neuroglancer_directory"] is None
    assert load_slab_manifest(tmp_path / "slab").attempts[0].result.complete


def test_viewer_export_respects_explicit_opt_out_and_requires_boolean(
    tmp_path, monkeypatch
):
    def unexpected_export(*args, **kwargs):
        pytest.fail("Viewer export was explicitly disabled")

    monkeypatch.setattr(
        "navigate.model.slab_neuroglancer.export_neuroglancer", unexpected_export
    )
    settings = settings_for(tmp_path)
    settings["save_neuroglancer"] = False
    service = SlabAcquisitionService()
    service.start(service.preview(settings)["preview"]["normalized_settings"])
    assert service.join(20)
    assert service.status()["status"] == "complete"
    settings["save_neuroglancer"] = "yes"
    with pytest.raises(ValueError, match="must be boolean"):
        service.preview(settings)
