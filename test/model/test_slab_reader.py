"""Offline source integrity, frame identities and bounded raw-region ownership."""

import hashlib
from dataclasses import replace

import numpy as np
import pytest

from navigate.model import slab_reader
from navigate.model.slab_reader import open_saved_slab
from navigate.model.sweep_contract import CoordinatorOptions
from navigate.model.sweep_coordinator import SweepCoordinator
from navigate.model.synthetic_sweep import SyntheticSweepBackend, SyntheticSweepConfig
from test.model.test_synthetic_slab_acquisition import make_slab


def acquire(tmp_path, *, multi=False, config=None, options=None):
    plan = make_slab(multi=multi, channels=("green", "red") if multi else ("green",))
    root = tmp_path / "raw"
    result = SweepCoordinator(SyntheticSweepBackend(config), options).run_slab(
        plan, root, "reader"
    )
    assert result.complete
    return root, plan


def snapshot(root):
    return {
        item.relative_to(root).as_posix(): hashlib.sha256(item.read_bytes()).hexdigest()
        for item in root.rglob("*")
        if item.is_file()
    }


def test_reopen_multiheight_channels_preserves_raw_identities_and_regions(tmp_path):
    root, plan = acquire(tmp_path, multi=True)
    before = snapshot(root)
    with open_saved_slab(root / "slab_manifest.json") as slab:
        assert slab.manifest.plan == plan
        assert len(slab.sweeps) == len(plan.sweeps) == 8
        assert slab.source_complete and not slab.skipped_sweep_indices
        assert (root / ".slab-owner").exists()
        assert slab.provenance()["source_complete"]
        assert slab.provenance()["pixel_integrity"] == "not_hashed"
        for source in slab.sweeps:
            region = (slice(1, 3), slice(1, 3), slice(2, 5))
            pixels, valid = source.read_region(region)
            k, r, c = np.meshgrid([1, 2], [1, 2], [2, 3, 4], indexing="ij")
            np.testing.assert_array_equal(pixels, k * 17 + r * 3 + c)
            assert pixels.dtype == np.uint16 and valid.shape == pixels.shape
            assert valid.all() and pixels.flags.owndata
            assert source.attempt.stream.sweep_id == str(source.sweep.sweep_id)
            pixels[:] = 0
            again, _ = source.read_region(region)
            assert again.any()
    assert snapshot(root) == before


def test_export_reader_lease_blocks_acquisition_resume_and_closes_on_exception(
    tmp_path,
):
    root, plan = acquire(tmp_path)
    retained = None
    with (
        pytest.raises(RuntimeError, match="caller failed"),
        open_saved_slab(root) as source,
    ):
        backend = SyntheticSweepBackend()
        with pytest.raises(FileExistsError):
            SweepCoordinator(backend).run_slab(plan, root, "reader", resume=True)
        assert backend.sessions == []
        retained = source.sweeps[0]
        raise RuntimeError("caller failed")
    assert not (root / ".slab-owner").exists()
    assert retained is not None
    with pytest.raises(RuntimeError, match="closed"):
        retained.read_region((slice(0, 1), slice(0, 1), slice(0, 1)))


def test_existing_owner_is_never_removed_or_reclaimed(tmp_path):
    root, _ = acquire(tmp_path)
    (root / ".slab-owner").write_text("another worker")
    with pytest.raises(FileExistsError):
        open_saved_slab(root)
    assert (root / ".slab-owner").read_text() == "another worker"


@pytest.mark.parametrize("value", [0, -1, True, 1.5])
def test_read_budget_must_be_a_positive_integer(tmp_path, value):
    with pytest.raises(ValueError, match="byte limit"):
        open_saved_slab(tmp_path, max_read_bytes=value)


def test_tiny_region_does_not_require_a_full_frame_allocation(tmp_path):
    root, _ = acquire(tmp_path)
    with open_saved_slab(root, max_read_bytes=3) as slab:
        region = (slice(1, 2), slice(2, 3), slice(4, 5))
        pixels, valid = slab.sweeps[0].read_region(region)
        assert pixels.item() == 27 and valid.item()
        with pytest.raises(ValueError, match="byte limit"):
            slab.sweeps[0].read_region((slice(0, 2), slice(0, 1), slice(0, 1)))


@pytest.mark.parametrize(
    "region",
    [
        (slice(None), slice(0, 1), slice(0, 1)),
        (slice(-1, 1), slice(0, 1), slice(0, 1)),
        (slice(0, 0), slice(0, 1), slice(0, 1)),
        (slice(0, 99), slice(0, 1), slice(0, 1)),
        (slice(0, 1, 2), slice(0, 1), slice(0, 1)),
        (slice(0, 1, True), slice(0, 1), slice(0, 1)),
        (slice(0, 1, 1.0), slice(0, 1), slice(0, 1)),
        (0, slice(0, 1), slice(0, 1)),
        (slice(0, 1), slice(0, 1)),
    ],
)
def test_malformed_or_unbounded_regions_are_rejected(tmp_path, region):
    root, _ = acquire(tmp_path)
    with open_saved_slab(root) as slab, pytest.raises(ValueError):
        slab.sweeps[0].read_region(region)


@pytest.mark.parametrize("corruption", ["metadata", "missing_chunk", "short_chunk"])
def test_corrupt_complete_attempt_is_not_exported_and_lease_is_released(
    tmp_path, corruption
):
    root, _ = acquire(tmp_path)
    attempt = root / "sweep-000000" / "attempt-000"
    if corruption == "metadata":
        (attempt / "checkpoint.json").write_text("{}")
    else:
        chunk = attempt / "pixels" / "0.0.0.0.0.0"
        if corruption == "missing_chunk":
            chunk.unlink()
        else:
            chunk.write_bytes(b"short")
    with pytest.raises(ValueError):
        open_saved_slab(root, incomplete_policy="skip")
    assert not (root / ".slab-owner").exists()


def test_explicit_skip_preserves_missing_sweeps_and_complete_attempts_only(tmp_path):
    plan = make_slab(multi=True)
    root = tmp_path / "raw"
    stop = False

    def progress(value):
        nonlocal stop
        if value.status == "complete":
            stop = True

    result = SweepCoordinator(SyntheticSweepBackend()).run_slab(
        plan, root, "partial", cancelled=lambda: stop, progress=progress
    )
    assert result.cancelled
    with pytest.raises(ValueError, match="incomplete"):
        open_saved_slab(root)
    with open_saved_slab(root, incomplete_policy="skip") as slab:
        assert len(slab.sweeps) == 1
        assert not slab.source_complete
        assert slab.skipped_sweep_indices == (1, 2, 3)
        provenance = slab.provenance()
        assert provenance["source_manifest"]["payload"]["cancelled"]
        assert len(provenance["selected_attempts"]) == 1


def test_retry_selects_only_complete_attempt_and_preserves_failed_history(tmp_path):
    config = SyntheticSweepConfig(drop_launches=(1,), fault_attempt_ids=(0,))
    root, _ = acquire(
        tmp_path, config=config, options=CoordinatorOptions(max_attempts=2)
    )
    with open_saved_slab(root) as slab:
        assert slab.sweeps[0].attempt.stream.attempt_id == 1
        assert len(slab.manifest.attempts) == 2
        assert not slab.manifest.attempts[0].execution_complete


def test_unresolved_cleanup_remains_blocked_even_with_explicit_skip(tmp_path):
    plan = make_slab()
    backend = SyntheticSweepBackend(
        replace(SyntheticSweepConfig(), fail_methods=("restore_stage",))
    )
    root = tmp_path / "raw"
    result = SweepCoordinator(backend).run_slab(plan, root, "failed")
    assert not result.complete
    with pytest.raises(ValueError, match="unresolved cleanup"):
        open_saved_slab(root, incomplete_policy="skip")
    assert not (root / ".slab-owner").exists()


def test_source_chunk_truncated_after_open_is_not_published(tmp_path):
    root, _ = acquire(tmp_path)
    with open_saved_slab(root) as slab:
        source = slab.sweeps[0]
        (source.path / "pixels" / "0.0.0.0.0.0").write_bytes(b"short")
        with pytest.raises(ValueError, match="changed"):
            source.read_region((slice(0, 1), slice(0, 1), slice(0, 1)))


def test_source_lease_initialization_failure_releases_acquired_owner(
    tmp_path, monkeypatch
):
    root, _ = acquire(tmp_path)

    def fail(_store, _cache_bytes):
        raise RuntimeError("lease initialization failed")

    monkeypatch.setattr(slab_reader, "_SourceLease", fail)
    with pytest.raises(RuntimeError, match="lease initialization"):
        open_saved_slab(root)
    assert not (root / ".slab-owner").exists()


def test_failed_copy_releases_map_and_preserves_original_error(tmp_path, monkeypatch):
    root, _ = acquire(tmp_path)

    def fail(*args, **kwargs):
        raise RuntimeError("copy failed")

    with open_saved_slab(root) as slab:
        monkeypatch.setattr(np, "copyto", fail)
        with pytest.raises(RuntimeError, match="copy failed"):
            slab.sweeps[0].read_region((slice(0, 1), slice(0, 1), slice(0, 1)))
