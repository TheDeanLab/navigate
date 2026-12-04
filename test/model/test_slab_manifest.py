"""Saved geometry, metadata integrity and conservative restart boundaries."""

import hashlib
import json
import os
from dataclasses import replace
from types import SimpleNamespace

import pytest
import zarr

from navigate.model import slab_manifest
from navigate.model.frame_pipeline import FrameStream
from navigate.model.slab_manifest import (
    SlabManifestStore,
    load_slab_manifest,
    plan_fingerprint,
    plan_from_dict,
    plan_to_dict,
)
from navigate.model.sweep_contract import CoordinatorOptions, SweepSpec
from navigate.model.sweep_coordinator import SweepCoordinator, _simulation_writer
from navigate.model.synthetic_sweep import SyntheticSweepBackend, SyntheticSweepConfig
from navigate.tools.slab_geometry import plan_slab
from test.model.test_synthetic_slab_acquisition import make_slab


def contexts():
    return {
        "requested_context": {"camera": {"exposure_ms": 1}, "timing": "encoder"},
        "confirmed_context": {"camera": {"mode": "synthetic"}},
    }


def acquire(tmp_path, *, plan=None, config=None):
    plan = make_slab() if plan is None else plan
    backend = SyntheticSweepBackend(config or SyntheticSweepConfig())
    root = tmp_path / "slab"
    result = SweepCoordinator(backend).run_slab(
        plan, root, "manifest-run", **contexts()
    )
    return plan, root, result


def rewrite_manifest(root, edit, *, journal=False):
    path = root / ("slab_journal.json" if journal else "slab_manifest.json")
    envelope = json.loads(path.read_text())
    edit(envelope["payload"])
    canonical = json.dumps(
        envelope["payload"], allow_nan=False, sort_keys=True, separators=(",", ":")
    )
    envelope["sha256"] = hashlib.sha256(canonical.encode()).hexdigest()
    path.write_text(json.dumps(envelope))


def test_full_plan_roundtrip_preserves_oblique_views_heights_and_native_pixel_mapping():
    original = make_slab(multi=True, direction=-1, channels=("green", "red"))
    left = original.calibration.views[0]
    right = replace(left, view_id="right", column_vector_um=(0, -1, 0))
    calibration = replace(original.calibration, views=(left, right))
    original = plan_slab(calibration, replace(original.request, spacing_view="left"))
    encoded = json.loads(json.dumps(plan_to_dict(original)))
    restored = plan_from_dict(encoded)
    assert restored == original
    assert plan_fingerprint(restored) == plan_fingerprint(original)
    assert len(restored.height_positions_um) == 2
    assert len(restored.slow_positions_um) == 2
    for before, after in zip(original.sweeps, restored.sweeps):
        assert after.view == before.view
        assert after.focus_um == before.focus_um
        assert after.image_point(1, 0, 0) == before.image_point(1, 0, 0)
        assert after.footprint.corners == before.footprint.corners


def test_full_plan_rejects_changed_derived_geometry_and_missing_version():
    plan = make_slab()
    changed = plan_to_dict(plan)
    changed["geometry"]["sweeps"][0]["height_um"] += 1
    with pytest.raises(ValueError, match="geometry"):
        plan_from_dict(changed)
    changed = plan_to_dict(plan)
    del changed["schema_version"]
    with pytest.raises(ValueError):
        plan_from_dict(changed)


def test_manifest_reopen_recovers_frozen_context_and_distinct_raw_execution_state(
    tmp_path,
):
    plan, root, result = acquire(tmp_path)
    manifest = load_slab_manifest(root)
    assert manifest.plan == plan and result.complete
    assert manifest.attempts[0].result == result.attempts[0]
    assert manifest.attempts[0].execution_complete
    assert manifest.attempts[0].raw_checkpointed and manifest.attempts[0].raw_complete
    detached = manifest.requested_context
    detached["camera"]["exposure_ms"] = 999
    assert manifest.requested_context["camera"]["exposure_ms"] == 1
    payload = manifest.to_dict()["payload"]
    assert payload["pixel_integrity"] == "not_hashed"
    names = dict(manifest.attempts[0].metadata_hashes)
    assert "checkpoint.json" in names and "attempt_result.json" in names
    assert any(name.startswith("records/") for name in names)
    assert not any(name.startswith("pixels/0.") for name in names)


def test_manifest_hash_detects_corruption_before_plan_reconstruction(tmp_path):
    _, root, _ = acquire(tmp_path)
    path = root / "slab_manifest.json"
    value = json.loads(path.read_text())
    value["payload"]["acquisition_id"] = "changed"
    path.write_text(json.dumps(value))
    with pytest.raises(ValueError, match="integrity"):
        load_slab_manifest(root)


@pytest.mark.parametrize("version", [True, None, 2])
def test_manifest_rejects_unsupported_version_even_with_matching_digest(
    tmp_path, version
):
    _, root, _ = acquire(tmp_path)
    rewrite_manifest(root, lambda value: value.__setitem__("schema_version", version))
    with pytest.raises(ValueError, match="version"):
        load_slab_manifest(root)


def test_saved_plan_context_and_capabilities_are_bound_by_identity_hash(tmp_path):
    _, root, _ = acquire(tmp_path)
    rewrite_manifest(
        root,
        lambda value: value["confirmed_context"].__setitem__("invented_readback", True),
    )
    with pytest.raises(ValueError, match="identity hash"):
        load_slab_manifest(root)


def test_manifest_rejects_reused_stream_and_traversing_attempt_paths(tmp_path):
    _, root, _ = acquire(tmp_path)
    rewrite_manifest(
        root, lambda value: value["attempts"].append(value["attempts"][0]), journal=True
    )
    with pytest.raises(ValueError, match="reused"):
        load_slab_manifest(root)
    rewrite_manifest(root, lambda value: value["attempts"].pop(), journal=True)
    rewrite_manifest(
        root,
        lambda value: value["attempts"][0].__setitem__("relative_path", "../outside"),
        journal=True,
    )
    with pytest.raises(ValueError, match="path"):
        load_slab_manifest(root)


def test_atomic_journal_replace_failure_preserves_last_valid_manifest(
    tmp_path, monkeypatch
):
    plan = make_slab()
    coordinator = SweepCoordinator(SyntheticSweepBackend())
    store = SlabManifestStore.create_or_resume(
        tmp_path / "slab",
        plan,
        coordinator.options,
        "atomic",
        coordinator.preflight(plan),
    )
    before = (store.root / "slab_journal.json").read_bytes()

    def interrupted_replace(*args):
        raise OSError("Interrupted before atomic replace")

    monkeypatch.setattr(slab_manifest.os, "replace", interrupted_replace)
    with pytest.raises(OSError):
        store.finish_run(cancelled=True)
    assert (store.root / "slab_journal.json").read_bytes() == before
    assert not store.manifest.cancelled
    assert not list(store.root.glob(".manifest-*"))


def test_interrupted_attempt_remains_visible_and_refuses_automatic_resume(tmp_path):
    plan = make_slab()
    coordinator = SweepCoordinator(SyntheticSweepBackend())
    caps = coordinator.preflight(plan)
    root = tmp_path / "slab"
    store = SlabManifestStore.create_or_resume(
        root, plan, coordinator.options, "crash", caps
    )
    sweep = plan.sweeps[0]
    spec = SweepSpec(
        sweep,
        FrameStream("crash", str(sweep.sweep_id), 0, caps[0].camera_id),
        "encoder",
        50_000_000,
        0,
        0,
        (1, 1, 1, sweep.frame_count),
    )
    store.begin(0, spec)
    store.close()
    reopened = load_slab_manifest(root)
    assert reopened.attempts[0].result is None
    backend = SyntheticSweepBackend()
    with pytest.raises(ValueError, match="unresolved cleanup"):
        SweepCoordinator(backend).run_slab(plan, root, "crash", resume=True)
    assert backend.sessions == []


@pytest.mark.parametrize(
    "artifact", ["checkpoint", "mask", "record", "pixel_missing", "pixel_short"]
)
def test_resume_rejects_corrupted_saved_metadata_or_missing_pixels_before_motion(
    tmp_path, artifact
):
    plan, root, result = acquire(tmp_path)
    path = root / "sweep-000000" / "attempt-000"
    if artifact == "checkpoint":
        (path / "checkpoint.json").write_text("{}")
    elif artifact in ("mask", "record"):
        group = zarr.open_group(str(path), mode="a")
        if artifact == "mask":
            group["valid"][0, 0, 0, 0] = False
        else:
            group["records"][0, 0, 0, 0] = "{}"
    else:
        chunk = path / "pixels" / "0.0.0.0.0.0"
        if artifact == "pixel_missing":
            chunk.unlink()
        else:
            chunk.write_bytes(b"short")
    backend = SyntheticSweepBackend()
    with pytest.raises(ValueError, match="integrity|pixel chunk"):
        SweepCoordinator(backend).run_slab(
            plan, root, "manifest-run", resume=True, **contexts()
        )
    assert result.complete and backend.sessions == []


def test_raw_complete_checkpoint_does_not_override_failed_execution_cleanup(tmp_path):
    plan, root, result = acquire(
        tmp_path, config=SyntheticSweepConfig(fail_methods=("restore_polling",))
    )
    manifest = load_slab_manifest(root)
    assert not result.complete and not manifest.attempts[0].execution_complete
    assert manifest.attempts[0].result.cleanup_errors
    backend = SyntheticSweepBackend()
    with pytest.raises(ValueError, match="cleanup"):
        SweepCoordinator(backend).run_slab(
            plan, root, "manifest-run", resume=True, **contexts()
        )
    assert backend.sessions == []


def test_exact_resume_skips_verified_complete_sweeps_without_new_sessions(tmp_path):
    plan, root, first = acquire(tmp_path, plan=make_slab(multi=True))
    backend = SyntheticSweepBackend()
    result = SweepCoordinator(backend).run_slab(
        plan, root, "manifest-run", resume=True, **contexts()
    )
    assert result.complete and result.attempts == first.attempts
    assert backend.sessions == []


def test_stale_legacy_result_temporary_file_does_not_prevent_resuming(tmp_path):
    plan, root, _ = acquire(tmp_path)
    (root / "run_result.json.partial").write_text("interrupted old summary")
    result = SweepCoordinator(SyntheticSweepBackend()).run_slab(
        plan, root, "manifest-run", resume=True, **contexts()
    )
    assert result.complete


def test_cancel_between_rows_then_resume_preserves_completed_row_and_acquires_rest(
    tmp_path,
):
    plan, root = make_slab(multi=True), tmp_path / "slab"
    cancelled = [False]

    def completed_first_row(value):
        if value.status == "complete":
            cancelled[0] = True

    first = SweepCoordinator(SyntheticSweepBackend()).run_slab(
        plan, root, "rows", cancelled=lambda: cancelled[0], progress=completed_first_row
    )
    assert first.cancelled and len(first.attempts) == 1
    original = (root / "sweep-000000" / "attempt-000" / "checkpoint.json").read_bytes()
    backend = SyntheticSweepBackend()
    resumed = SweepCoordinator(backend).run_slab(plan, root, "rows", resume=True)
    assert resumed.complete and not resumed.cancelled
    assert resumed.attempts[0] == first.attempts[0]
    assert len(backend.sessions) == len(plan.sweeps) - 1
    assert (
        root / "sweep-000000" / "attempt-000" / "checkpoint.json"
    ).read_bytes() == original


@pytest.mark.parametrize(
    "change", ["plan", "options", "identity", "context", "capabilities"]
)
def test_resume_requires_exact_acquisition_binding_before_motion(tmp_path, change):
    plan, root, _ = acquire(tmp_path)
    options = CoordinatorOptions()
    acquisition = "manifest-run"
    context = contexts()
    backend = SyntheticSweepBackend()
    if change == "plan":
        plan = plan_slab(plan.calibration, replace(plan.request, direction=-1))
    elif change == "options":
        options = replace(options, poll_interval_ns=2_000_000)
    elif change == "identity":
        acquisition = "another-run"
    elif change == "context":
        context["requested_context"]["camera"]["exposure_ms"] = 2
    else:
        describe = backend.describe
        backend.describe = lambda sweep: replace(describe(sweep), camera_id="another")
    with pytest.raises(ValueError, match="identity changed"):
        SweepCoordinator(backend, options).run_slab(
            plan, root, acquisition, resume=True, **context
        )
    assert backend.sessions == []


def test_failed_clean_attempt_is_retained_and_resume_uses_a_fresh_attempt_id(tmp_path):
    config = SyntheticSweepConfig(drop_launches=(1,), fault_attempt_ids=(0,))
    plan, root, first = acquire(tmp_path, config=config)
    assert not first.complete and not first.attempts[0].cleanup_errors
    backend = SyntheticSweepBackend(config)
    resumed = SweepCoordinator(backend).run_slab(
        plan, root, "manifest-run", resume=True, **contexts()
    )
    assert resumed.complete
    assert [attempt.stream.attempt_id for attempt in resumed.attempts] == [0, 1]
    assert resumed.attempts[0] == first.attempts[0]
    assert len(backend.sessions) == 1
    manifest = load_slab_manifest(root)
    assert len(manifest.attempts) == 2
    assert not manifest.attempts[0].execution_complete
    assert manifest.attempts[1].execution_complete


def test_complete_raw_checkpoint_remains_distinct_after_writer_close_failure(tmp_path):
    def writer_factory(*args):
        writer = _simulation_writer(*args)
        close = writer.close

        def unconfirmed_close(timeout):
            close(timeout)
            return False

        writer.close = unconfirmed_close
        return writer

    plan, root = make_slab(), tmp_path / "slab"
    result = SweepCoordinator(
        SyntheticSweepBackend(), writer_factory=writer_factory
    ).run_slab(plan, root, "close-failed")
    attempt = load_slab_manifest(root).attempts[0]
    assert not result.complete and not attempt.execution_complete
    assert attempt.raw_checkpointed and attempt.raw_complete
    assert attempt.result.cleanup_errors
    with pytest.raises(ValueError, match="cleanup"):
        SweepCoordinator(SyntheticSweepBackend()).run_slab(
            plan, root, "close-failed", resume=True
        )


def test_resume_ownership_refuses_concurrent_or_stale_worker_without_reclaim(tmp_path):
    plan, root, _ = acquire(tmp_path)
    coordinator = SweepCoordinator(SyntheticSweepBackend())
    owner = SlabManifestStore.create_or_resume(
        root,
        plan,
        coordinator.options,
        "manifest-run",
        coordinator.preflight(plan),
        resume=True,
        **contexts(),
    )
    token = (root / ".slab-owner").read_bytes()
    backend = SyntheticSweepBackend()
    with pytest.raises(FileExistsError):
        SweepCoordinator(backend).run_slab(
            plan, root, "manifest-run", resume=True, **contexts()
        )
    assert backend.sessions == [] and (root / ".slab-owner").read_bytes() == token
    owner.close()
    assert not (root / ".slab-owner").exists()


def test_geometry_file_is_written_once_while_attempt_journal_changes(
    tmp_path, monkeypatch
):
    writes = []
    original = slab_manifest._atomic_json

    def record_write(path, value):
        writes.append(path.name)
        return original(path, value)

    monkeypatch.setattr(slab_manifest, "_atomic_json", record_write)
    _, _, result = acquire(tmp_path, plan=make_slab(multi=True))
    assert result.complete
    assert writes.count("slab_manifest.json") == 1
    assert writes.count("slab_journal.json") == 2 * len(result.attempts) + 2


def test_metadata_resume_does_not_read_full_pixel_chunks(tmp_path, monkeypatch):
    plan, root, _ = acquire(tmp_path)
    original = slab_manifest.Path.open

    def reject_pixel_read(path, *args, **kwargs):
        if path.parent.name == "pixels" and not path.name.startswith("."):
            pytest.fail("Resume must not reread full image data")
        return original(path, *args, **kwargs)

    monkeypatch.setattr(slab_manifest.Path, "open", reject_pixel_read)
    result = SweepCoordinator(SyntheticSweepBackend()).run_slab(
        plan, root, "manifest-run", resume=True, **contexts()
    )
    assert result.complete


def test_manifest_journal_hash_and_identity_are_both_required(tmp_path):
    plan, root, _ = acquire(tmp_path)
    path = root / "slab_journal.json"
    original = path.read_bytes()
    value = json.loads(original)
    value["payload"]["cancelled"] = True
    path.write_text(json.dumps(value))
    with pytest.raises(ValueError, match="journal integrity"):
        load_slab_manifest(root)
    path.write_bytes(original)
    rewrite_manifest(
        root, lambda value: value.__setitem__("identity_hash", "0" * 64), journal=True
    )
    backend = SyntheticSweepBackend()
    with pytest.raises(ValueError, match="another acquisition"):
        SweepCoordinator(backend).run_slab(
            plan, root, "manifest-run", resume=True, **contexts()
        )
    assert backend.sessions == []


def test_windows_manifest_keeps_file_sync_and_atomic_replace_without_directory_open(
    tmp_path, monkeypatch
):
    synchronized, replaced = [], []

    def forbidden_directory_open(*args):
        pytest.fail("Windows CRT cannot open a directory for fsync")

    def sync(descriptor):
        synchronized.append(descriptor)
        return os.fsync(descriptor)

    def replace_file(source, destination):
        replaced.append(destination.name)
        return os.replace(source, destination)

    windows = SimpleNamespace(
        name="nt",
        fsync=sync,
        replace=replace_file,
        open=forbidden_directory_open,
        close=os.close,
    )
    monkeypatch.setattr(slab_manifest, "os", windows)
    _, root, result = acquire(tmp_path)
    assert result.complete and synchronized
    assert "slab_manifest.json" in replaced and "slab_journal.json" in replaced
    assert load_slab_manifest(root).attempts[0].execution_complete


@pytest.mark.parametrize("failed", [False, True])
def test_resume_rejects_symbolic_sweep_parent_without_reading_or_writing_outside_root(
    tmp_path, failed
):
    config = SyntheticSweepConfig(drop_launches=(1,)) if failed else None
    plan, root, _ = acquire(tmp_path, config=config)
    sweep = root / "sweep-000000"
    outside = tmp_path / "outside"
    sweep.rename(outside)
    try:
        sweep.symlink_to(outside, target_is_directory=True)
    except OSError:
        pytest.skip("This platform does not permit directory symlinks")
    before = sorted(item.relative_to(outside).as_posix() for item in outside.rglob("*"))
    backend = SyntheticSweepBackend()
    with pytest.raises(ValueError, match="symbolic"):
        SweepCoordinator(backend).run_slab(
            plan, root, "manifest-run", resume=True, **contexts()
        )
    assert backend.sessions == []
    assert (
        sorted(item.relative_to(outside).as_posix() for item in outside.rglob("*"))
        == before
    )


@pytest.mark.parametrize("label", ["demo", "μm"])
def test_atomic_metadata_write_obeys_reopen_byte_limit_and_preserves_previous_file(
    tmp_path, monkeypatch, label
):
    path = tmp_path / "metadata.json"
    value = {"label": label}
    payload = (slab_manifest._canonical(value) + "\n").encode("utf-8")
    monkeypatch.setattr(slab_manifest, "_MAX_JSON_BYTES", len(payload))
    slab_manifest._atomic_json(path, value)
    assert path.read_bytes() == payload
    assert slab_manifest._read_json(path) == value
    with pytest.raises(ValueError, match="bounded file size"):
        slab_manifest._atomic_json(path, {"label": label + "x"})
    assert path.read_bytes() == payload
    assert list(tmp_path.iterdir()) == [path]
