"""Metadata-only BigStitcher publication follows durable, safe acquisition."""

from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock
import xml.etree.ElementTree as ET

import pytest

from navigate.model.slab_acquisition import SlabAcquisitionService
from navigate.model.slab_manifest import load_slab_manifest
from navigate.model.synthetic_sweep import SyntheticSweepBackend
from navigate.tools.slab_calibration import SlabCalibration
from navigate.tools.slab_optical_geometry import default_optical_geometry
from test.model.test_slab_acquisition import frozen, settings_for
from test.model.test_synthetic_slab_acquisition import read_attempt


@pytest.mark.parametrize("direction", [1, -1])
@pytest.mark.parametrize("save_neuroglancer", [True, False])
def test_automatic_project_after_four_strip_scan(
    tmp_path, direction, save_neuroglancer
):
    """An independent choice creates a project over the frozen tilted scan."""
    settings = settings_for(tmp_path, multi=True)
    settings.update(
        create_bigstitcher_project=True, save_neuroglancer=save_neuroglancer
    )
    settings["request"].update(direction=direction, spacing_mode="mechanical")
    settings["request"]["bounds"] = {
        "lower": [0, -5, -2],
        "upper": [3, 5, 2],
    }
    settings["optical_geometry"] = default_optical_geometry(
        SlabCalibration.from_dict(settings["calibration"])
    )
    view = settings["optical_geometry"]["views"][0]
    view.update(mode="angle_xz", angle_xz_deg=135)
    view["qualification"]["status"] = "nominal"
    service = SlabAcquisitionService()
    normalized = frozen(service, settings)
    assert normalized["create_bigstitcher_project"] is True
    service.start(normalized)
    assert service.join(15), service.status()
    status = service.status()
    assert status["status"] == "complete"
    assert status["cleanup_safe"] and not status["recovery_required"]
    assert status["bigstitcher_status"] == "complete"
    assert status["bigstitcher_error"] is None
    project = Path(status["bigstitcher_directory"])
    xml = ET.parse(project / "dataset.xml").getroot()
    assert len(xml.findall("SequenceDescription/ViewSetups/ViewSetup")) == 4
    assert len(xml.findall("ViewRegistrations/ViewRegistration")) == 4
    manifest = load_slab_manifest(tmp_path / "slab")
    assert "create_bigstitcher_project" not in manifest.requested_context
    assert "geometry_diagnostics" not in manifest.requested_context
    assert len(manifest.plan.height_positions_um) == 2
    assert len(manifest.plan.slow_positions_um) == 2
    for attempt in manifest.attempts:
        records, checkpoint = read_attempt(attempt.result)
        assert checkpoint["complete"]
        assert len(records) == manifest.plan.sweeps[attempt.sweep_index].frame_count


@pytest.mark.parametrize("preference", [None, False])
def test_legacy_and_explicit_optout_never_publish(tmp_path, monkeypatch, preference):
    exporter = Mock(side_effect=AssertionError("Project disabled"))
    monkeypatch.setattr(
        "navigate.model.slab_bdv_project.export_bigstitcher_project", exporter
    )
    settings = settings_for(tmp_path)
    if preference is not None:
        settings["create_bigstitcher_project"] = preference
    service = SlabAcquisitionService()
    normalized = frozen(service, settings)
    assert normalized["create_bigstitcher_project"] is False
    service.start(normalized)
    assert service.join(10)
    assert service.status()["bigstitcher_status"] == "disabled"
    assert service.status()["bigstitcher_directory"] is None
    exporter.assert_not_called()


@pytest.mark.parametrize("value", ["false", "yes", 1, None, {}, []])
def test_preference_requires_explicit_boolean(tmp_path, value):
    settings = settings_for(tmp_path)
    settings["create_bigstitcher_project"] = value
    with pytest.raises(ValueError, match="BigStitcher"):
        frozen(SlabAcquisitionService(), settings)
    assert not (tmp_path / "slab").exists()


def test_job_choice_cannot_change_after_preview(tmp_path):
    service = SlabAcquisitionService()
    normalized = frozen(service, settings_for(tmp_path))
    normalized["create_bigstitcher_project"] = True
    with pytest.raises(ValueError, match="preview again"):
        service.start(normalized)
    assert not (tmp_path / "slab").exists()


@pytest.mark.parametrize("initial_preference", [None, True])
def test_legacy_context_cancelled_run_resumes_when_project_choice_changes(
    tmp_path, initial_preference
):
    """Postprocessing options do not change the established source identity."""

    def emit(value):
        if value["status"] == "progress" and value["saved_frames"] >= 1:
            service.cancel()

    service = SlabAcquisitionService(emit=emit)
    supplied = settings_for(tmp_path, multi=True)
    supplied["save_neuroglancer"] = False
    if initial_preference is not None:
        supplied["create_bigstitcher_project"] = initial_preference
    settings = frozen(service, supplied)
    service.start(settings)
    assert service.join(10)
    assert service.status()["status"] == "cancelled"
    before = load_slab_manifest(tmp_path / "slab")
    assert before.cancelled and before.attempts
    # This is the exact pre-project/pre-diagnostics requested-context schema.
    # Keeping it unchanged allows older persisted sources to resume as well.
    assert before.requested_context == {
        "backend": "synthetic",
        "exposure_time_ms": 0.8,
        "uniform_exposure_across_channels": True,
    }
    assert not (tmp_path / "slab/visualization/bigstitcher").exists()

    enabled = not bool(initial_preference)
    settings.update(
        resume=True,
        request_id="resume-with-project-choice",
        create_bigstitcher_project=enabled,
    )
    resumed = SlabAcquisitionService()
    resumed.start(frozen(resumed, settings))
    assert resumed.join(10), resumed.status()
    status = resumed.status()
    assert status["status"] == "complete", status
    assert status["bigstitcher_status"] == ("complete" if enabled else "disabled")
    after = load_slab_manifest(tmp_path / "slab")
    assert after.identity_hash == before.identity_hash
    assert after.requested_context == before.requested_context
    assert after.attempts[: len(before.attempts)] == before.attempts
    assert len(after.attempts) > len(before.attempts)
    assert (tmp_path / "slab/visualization/bigstitcher/dataset.xml").exists() == enabled


def test_project_failure_preserves_scan_and_next_acquisition(tmp_path, monkeypatch):
    from navigate.model.slab_bdv_project import export_bigstitcher_project

    failed = Mock(side_effect=OSError("Project destination unavailable"))
    monkeypatch.setattr(
        "navigate.model.slab_bdv_project.export_bigstitcher_project", failed
    )
    service = SlabAcquisitionService()
    settings = settings_for(tmp_path)
    settings["create_bigstitcher_project"] = True
    service.start(frozen(service, settings))
    assert service.join(10)
    status = service.status()
    assert status["status"] == "complete" and status["error"] is None
    assert status["cleanup_safe"] and not status["recovery_required"]
    assert status["bigstitcher_status"] == "failed"
    assert status["bigstitcher_error"] == "Project destination unavailable"
    failed.assert_called_once()
    manifest = load_slab_manifest(tmp_path / "slab")
    assert all(attempt.execution_complete for attempt in manifest.attempts)
    monkeypatch.setattr(
        "navigate.model.slab_bdv_project.export_bigstitcher_project",
        export_bigstitcher_project,
    )
    settings["output_directory"] = str(tmp_path / "next")
    service.start(frozen(service, settings))
    assert service.join(10)
    assert service.status()["status"] == "complete"
    assert service.status()["bigstitcher_status"] == "complete"


@pytest.mark.parametrize("outcome", ["cancelled", "failed", "cleanup"])
def test_incomplete_or_unsafe_scans_never_publish(tmp_path, monkeypatch, outcome):
    exporter = Mock(side_effect=AssertionError("Incomplete scan"))
    monkeypatch.setattr(
        "navigate.model.slab_bdv_project.export_bigstitcher_project", exporter
    )

    def backend(config):
        return SyntheticSweepBackend(
            replace(
                config,
                fail_methods=("restore_stage",) if outcome == "cleanup" else (),
                drop_launches=(1,) if outcome == "failed" else (),
            )
        )

    def emit(value):
        if outcome == "cancelled" and value["status"] == "progress":
            service.cancel()

    service = SlabAcquisitionService(backend_factory=backend, emit=emit)
    settings = settings_for(tmp_path, multi=True)
    settings["create_bigstitcher_project"] = True
    service.start(frozen(service, settings))
    assert service.join(10) is (outcome != "cleanup")
    status = service.status()
    assert status["bigstitcher_status"] == "skipped"
    assert status["bigstitcher_directory"] is None
    exporter.assert_not_called()
