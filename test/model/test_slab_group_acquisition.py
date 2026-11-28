"""Durable shared-camera scheduling from saved plans through offline export."""

import json
from dataclasses import asdict, replace
from pathlib import Path
from typing import Any

import pytest

from navigate.model import slab_manifest
from navigate.model.slab_acquisition import SlabAcquisitionService
from navigate.model.slab_export import export_slab, synthetic_reconstruction_profile
from navigate.model.slab_manifest import (
    SlabManifestStore,
    load_slab_manifest,
    plan_to_dict,
)
from navigate.model.slab_reader import open_saved_slab
from navigate.model.sweep_contract import CoordinatorOptions
from navigate.model.sweep_coordinator import SweepCoordinator
from navigate.model.synthetic_multiview import SyntheticMultiViewBackend
from navigate.model.synthetic_sweep import SyntheticSweepBackend, SyntheticSweepConfig
from navigate.tools.slab_geometry import plan_slab, plan_sweep_groups
from test.model.test_multiview_sweep import grouped_plan, members
from test.model.test_slab_manifest import rewrite_manifest
from test.model.test_slab_reader import snapshot
from test.model.test_synthetic_slab_acquisition import read_attempt


def context(plan, backend):
    return {
        "simulation": True,
        "synthetic_config": asdict(backend.config),
        "synthetic_view_configs": {
            sweep.view.view_id: asdict(backend.configuration_for(sweep.view.view_id))
            for sweep in plan.sweeps
        },
    }


def test_phase8_manifest_fixture_keeps_exact_identity_and_can_resume(tmp_path):
    fixture = json.loads(
        (Path(__file__).parent / "fixtures/phase8_slab_manifest.json").read_text()
    )
    assert fixture["baseline_commit"] == "db90c079d"
    root = tmp_path / "legacy"
    root.mkdir()
    (root / "slab_manifest.json").write_text(json.dumps(fixture["manifest"]))
    (root / "slab_journal.json").write_text(json.dumps(fixture["journal"]))
    before = (root / "slab_manifest.json").read_bytes()
    manifest = load_slab_manifest(root)
    assert manifest.identity_hash == fixture["manifest"]["payload"]["identity_hash"]
    assert (
        json.loads(json.dumps(plan_to_dict(manifest.plan)))
        == fixture["manifest"]["payload"]["plan"]
    )
    assert manifest.plan.request.traversal == "unidirectional"
    assert manifest.plan.request.view_groups == ()
    result = SweepCoordinator(SyntheticSweepBackend(), manifest.options).run_slab(
        manifest.plan, root, manifest.acquisition_id, resume=True
    )
    assert result.complete and (root / "slab_manifest.json").read_bytes() == before


@pytest.mark.parametrize("mode", ["encoder", "cyclic"])
@pytest.mark.parametrize("traversal", ["unidirectional", "serpentine"])
@pytest.mark.parametrize(
    "order", ["channel_view_row", "view_channel_row", "row_channel_view"]
)
def test_grouped_slab_saves_every_view_height_channel_and_direction(
    tmp_path, mode, traversal, order
):
    initial = grouped_plan(mode=mode, direction=-1, multi=True)
    plan = plan_slab(
        initial.calibration,
        replace(
            initial.request,
            traversal=traversal,
            sweep_order=order,
            channels=("green", "red"),
            view_groups=(("right", "left"),),
        ),
    )
    groups = plan_sweep_groups(plan)
    backend = SyntheticMultiViewBackend()
    root = tmp_path / "slab"
    result = SweepCoordinator(backend).run_slab(
        plan, root, "grouped", confirmed_context=context(plan, backend)
    )
    assert result.complete and len(result.attempts) == len(plan.sweeps)
    assert len(backend.group_sessions) == len(groups)
    assert sum(item[1] == "start_scan" for item in backend.trace) == len(groups)
    manifest = load_slab_manifest(root)
    assert manifest.plan == plan
    assert tuple(item.sweep_index for item in manifest.attempts) == tuple(
        index for group in groups for index in group
    )
    assert not (root / ".slab-owner").exists()
    for group in groups:
        results = [
            next(item for item in manifest.attempts if item.sweep_index == index)
            for index in group
        ]
        assert len({item.stream.attempt_id for item in results}) == 1
        assert len({item.result.started_ns for item in results if item.result}) == 1
        for index, attempt in zip(group, results):
            records, checkpoint = read_attempt(attempt.result)
            assert checkpoint["complete"] and attempt.execution_complete
            for ordinal, (record, _) in enumerate(records):
                assert record["frame_ordinal"] == ordinal
                assert record["view_id"] == plan.sweeps[index].view.view_id
                assert tuple(record["planned_position_um"]) == plan.sweeps[
                    index
                ].image_center(ordinal)
    with open_saved_slab(root) as saved:
        assert saved.source_complete and len(saved.sweeps) == len(plan.sweeps)


def test_simultaneous_groups_require_backend_support_before_creating_output(tmp_path):
    backend = SyntheticSweepBackend()
    with pytest.raises(ValueError, match="simultaneous"):
        SweepCoordinator(backend).run_slab(
            grouped_plan(), tmp_path / "blocked", "blocked"
        )
    assert backend.sessions == [] and backend.trace == []
    assert not (tmp_path / "blocked").exists()


def test_aggregate_group_budget_rejects_even_when_each_camera_fits(tmp_path):
    backend = SyntheticMultiViewBackend()
    # 24 and 48 pixels, two uint16 buffers each: 96 and192 individually,288 total.
    options = CoordinatorOptions(
        ring_capacity=1, pool_capacity=1, writer_capacity=1, max_buffer_bytes=200
    )
    with pytest.raises(ValueError, match="Combined camera group"):
        SweepCoordinator(backend, options).run_slab(
            grouped_plan(), tmp_path / "blocked", "blocked"
        )
    assert not (tmp_path / "blocked").exists() and not backend.sessions


@pytest.mark.parametrize("resume", [False, True])
def test_one_camera_drop_retries_the_whole_group_with_new_attempt_ids(tmp_path, resume):
    plan = grouped_plan(multi=not resume)
    config = SyntheticSweepConfig(fault_attempt_ids=(0,))
    right = replace(config, drop_launches=(1,))
    backend = SyntheticMultiViewBackend(config, view_configs={"right": right})
    options = CoordinatorOptions(max_attempts=1 if resume else 2)
    root = tmp_path / "slab"
    confirmed = context(plan, backend)
    first = SweepCoordinator(backend, options).run_slab(
        plan, root, "retry", confirmed_context=confirmed
    )
    if resume:
        assert not first.complete and len(first.attempts) == 2
        assert all(item.status == "failed" for item in first.attempts)
        backend = SyntheticMultiViewBackend(config, view_configs={"right": right})
        second = SweepCoordinator(backend, options).run_slab(
            plan, root, "retry", confirmed_context=confirmed, resume=True
        )
        assert second.complete
    else:
        assert first.complete
    manifest = load_slab_manifest(root)
    for index in plan_sweep_groups(plan)[0]:
        history = [item for item in manifest.attempts if item.sweep_index == index]
        assert [item.stream.attempt_id for item in history] == [0, 1]
        assert not history[0].execution_complete and history[1].execution_complete
    assert not (root / ".slab-owner").exists()


def test_cancel_between_groups_resumes_without_reacquiring_completed_members(tmp_path):
    plan = grouped_plan(multi=True)
    root = tmp_path / "slab"
    stop = False

    def progress(value):
        nonlocal stop
        if value.status == "complete":
            stop = True

    backend = SyntheticMultiViewBackend()
    result = SweepCoordinator(backend).run_slab(
        plan, root, "resume", cancelled=lambda: stop, progress=progress
    )
    assert result.cancelled and len(result.attempts) == 2
    before = snapshot(root / "sweep-000000")
    backend = SyntheticMultiViewBackend()
    result = SweepCoordinator(backend).run_slab(plan, root, "resume", resume=True)
    assert (
        result.complete
        and len(backend.group_sessions) == len(plan_sweep_groups(plan)) - 1
    )
    assert snapshot(root / "sweep-000000") == before


def test_group_reservation_and_completion_are_single_atomic_journal_updates(
    tmp_path, monkeypatch
):
    original = slab_manifest._atomic_json
    states = []

    def observed(path, value):
        if path.name == "slab_journal.json":
            states.append(value["payload"]["attempts"])
        return original(path, value)

    monkeypatch.setattr(slab_manifest, "_atomic_json", observed)
    result = SweepCoordinator(SyntheticMultiViewBackend()).run_slab(
        grouped_plan(), tmp_path / "slab", "atomic"
    )
    assert result.complete
    assert [len(state) for state in states] == [0, 2, 2, 2]
    assert all(item["result"] is None for item in states[1])
    assert all(item["result"]["status"] == "complete" for item in states[2])


def test_partial_group_reservation_is_rejected_without_journal_changes(tmp_path):
    plan, backend = grouped_plan(), SyntheticMultiViewBackend()
    specs, caps, indices = members(plan, backend)
    root = tmp_path / "slab"
    store = SlabManifestStore.create_or_resume(
        root, plan, CoordinatorOptions(), "group-test", caps
    )
    try:
        before = (root / "slab_journal.json").read_bytes()
        with pytest.raises(ValueError, match="planned group"):
            store.begin(indices[0], specs[0])
        assert (root / "slab_journal.json").read_bytes() == before
        paths = store.begin_group(tuple(zip(indices, specs)))
        assert len(paths) == 2 and all(not path.exists() for path in paths)
    finally:
        store.close()


def test_metadata_failure_cannot_publish_one_successful_group_member(
    tmp_path, monkeypatch
):
    original = slab_manifest._metadata_hashes
    calls = 0

    def failed(path):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise OSError("metadata flush failed")
        return original(path)

    monkeypatch.setattr(slab_manifest, "_metadata_hashes", failed)
    plan = grouped_plan()
    root = tmp_path / "slab"
    result = SweepCoordinator(SyntheticMultiViewBackend()).run_slab(
        plan, root, "atomic-fail"
    )
    assert not result.complete and all(item.cleanup_errors for item in result.attempts)
    manifest = load_slab_manifest(root)
    assert len(manifest.attempts) == 2 and all(
        item.result is None for item in manifest.attempts
    )
    with pytest.raises(ValueError, match="interrupted"):
        SweepCoordinator(SyntheticMultiViewBackend()).run_slab(
            plan, root, "atomic-fail", resume=True
        )
    assert not (root / ".slab-owner").exists()


@pytest.mark.parametrize("fault", ["missing", "pending", "status"])
def test_reopen_rejects_partial_or_inconsistent_group_history(tmp_path, fault):
    root = tmp_path / "slab"
    SweepCoordinator(SyntheticMultiViewBackend()).run_slab(
        grouped_plan(), root, "invalid"
    )

    def edit(payload):
        if fault == "missing":
            payload["attempts"].pop()
        elif fault == "pending":
            payload["attempts"][0].update(
                result=None,
                raw_checkpointed=False,
                raw_complete=False,
                metadata_hashes=[],
            )
        else:
            payload["attempts"][0]["result"]["status"] = "failed"

    rewrite_manifest(root, edit, journal=True)
    with pytest.raises(ValueError, match="group"):
        load_slab_manifest(root)


@pytest.mark.parametrize("mode", ["encoder", "cyclic"])
def test_service_runs_grouped_serpentine_preview_and_exports_calibrated_data(
    tmp_path, mode
):
    initial = grouped_plan(mode=mode, multi=True)
    plan = plan_slab(
        initial.calibration, replace(initial.request, traversal="serpentine")
    )
    service = SlabAcquisitionService()
    settings = {
        "schema_version": 1,
        "calibration": plan.calibration.to_dict(),
        "request": asdict(plan.request),
        "height_mode": "auto",
        "backend": "synthetic",
        "exposure_time_ms": 0.8,
        "output_directory": str(tmp_path / "slab"),
        "request_id": "groups",
    }
    preview = service.preview(settings)["preview"]
    assert preview["pass_count"] * 2 == preview["sweep_count"]
    assert preview["max_simultaneous_cameras"] == 2 and preview["execution_allowed"]
    assert preview["imaging_seconds"] == plan.imaging_seconds
    service.start(preview["normalized_settings"])
    assert service.join(10) and service.status()["status"] == "complete"
    saved_run = json.loads((tmp_path / "slab/run_result.json").read_text())
    assert saved_run["stage_transitions"]["prepared_passes"] == preview["pass_count"]
    assert saved_run["stage_transitions"]["position_confirmed"]
    assert preview["native_raster_execution_enabled"] is False
    manifest = load_slab_manifest(tmp_path / "slab")
    assert set(manifest.confirmed_context["synthetic_view_configs"]) == {
        "left",
        "right",
    }
    outcome = export_slab(
        tmp_path / "slab", tmp_path / "corrected", spacing_xyz_um=(1, 1, 1)
    )
    assert outcome.complete and outcome.completed_volumes == len(plan.sweeps)


def test_reconstruction_uses_each_views_confirmed_row_and_exposure_timing(tmp_path):
    plan = grouped_plan()
    config = SyntheticSweepConfig()
    right = replace(config, exposure_ns=2_000_000, row_interval_ns=100_000)
    backend = SyntheticMultiViewBackend(config, view_configs={"right": right})
    root = tmp_path / "slab"
    result = SweepCoordinator(backend).run_slab(
        plan, root, "timing", confirmed_context=context(plan, backend)
    )
    assert result.complete
    with open_saved_slab(root) as source:
        profile = synthetic_reconstruction_profile(source)
        for sweep in plan.sweeps:
            timing = profile.calibration_for(sweep).timing
            expected = backend.configuration_for(sweep.view.view_id)
            assert timing.exposure_ns == expected.exposure_ns
            assert timing.row_interval_ns == expected.row_interval_ns


def test_sequential_custom_camera_timings_are_saved_and_used_for_reconstruction(
    tmp_path,
):
    grouped = grouped_plan()
    plan = plan_slab(grouped.calibration, replace(grouped.request, view_groups=()))

    def factory(config):
        return SyntheticMultiViewBackend(
            config,
            view_configs={
                "right": replace(config, exposure_ns=2_000_000, row_interval_ns=100_000)
            },
        )

    service = SlabAcquisitionService(backend_factory=factory)
    preview = service.preview(
        {
            "schema_version": 1,
            "calibration": plan.calibration.to_dict(),
            "request": asdict(plan.request),
            "backend": "synthetic",
            "exposure_time_ms": 0.8,
            "output_directory": str(tmp_path / "slab"),
            "request_id": "sequential-timing",
        }
    )["preview"]
    service.start(preview["normalized_settings"])
    assert service.join(10) and service.status()["status"] == "complete"
    with open_saved_slab(tmp_path / "slab") as source:
        assert not source.manifest.plan.request.view_groups
        profile = synthetic_reconstruction_profile(source)
        timings = {
            binding.view_id: binding.calibration.timing for binding in profile.bindings
        }
        assert timings["left"].exposure_ns == 800_000
        assert timings["right"].exposure_ns == 2_000_000
        assert timings["right"].row_interval_ns == 100_000


@pytest.mark.parametrize(
    "view_configs", [None, {}, {"left": {"exposure_ns": 1, "row_interval_ns": 0}}]
)
def test_grouped_export_never_assumes_one_cameras_timing_for_another(
    tmp_path, view_configs
):
    plan, backend = grouped_plan(), SyntheticMultiViewBackend()
    confirmed: dict[str, Any] = {
        "simulation": True,
        "synthetic_config": asdict(backend.config),
    }
    if view_configs is not None:
        confirmed["synthetic_view_configs"] = view_configs
    root = tmp_path / "slab"
    assert (
        SweepCoordinator(backend)
        .run_slab(plan, root, "timing", confirmed_context=confirmed)
        .complete
    )
    with open_saved_slab(root) as source, pytest.raises(ValueError, match="timing"):
        synthetic_reconstruction_profile(source)
