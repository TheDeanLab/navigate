"""Export wrapper memory accounting, cancellation, and publication failures."""

import json
import math
import weakref
from dataclasses import asdict

import h5py
import pytest
import zarr

from navigate.model import slab_export
from navigate.model.slab_reader import SavedSweep
from navigate.model.slab_resampling import ResamplingOptions
from navigate.model.sweep_coordinator import SweepCoordinator
from navigate.model.synthetic_sweep import SyntheticSweepBackend
from test.model.test_synthetic_slab_acquisition import make_slab


def acquire(tmp_path, *, multi=False):
    """Persist actual simulator output before exercising the offline wrapper."""
    root = tmp_path / "raw"
    backend = SyntheticSweepBackend()
    result = SweepCoordinator(backend).run_slab(
        make_slab(multi=multi),
        root,
        "export-limits",
        confirmed_context={
            "simulation": True,
            "synthetic_config": asdict(backend.config),
        },
    )
    assert result.complete
    return root


def export(root, destination, *, format="zarr", **kwargs):
    return slab_export.export_slab(
        root,
        destination,
        format=format,
        spacing_xyz_um=(1, 1, 1),
        **kwargs,
    )


def read_state(destination, format):
    name = "reconstruction_result.json" if format == "zarr" else "export_manifest.json"
    return json.loads((destination / name).read_text())


def assert_unpublished(destination, format):
    if format == "bdv":
        assert not (destination / "dataset.xml").exists()
    else:
        for path in destination.glob("sweep-*.zarr"):
            assert not zarr.open_group(str(path), mode="r").attrs["navigate"][
                "complete"
            ]


@pytest.mark.parametrize("format", ["zarr", "bdv"])
def test_storage_chunks_and_sampler_share_a_bounded_budget_without_retained_arrays(
    tmp_path, monkeypatch, format
):
    root = acquire(tmp_path, multi=True)
    destination = tmp_path / "export"
    budget = 4096
    original = slab_export.reconstruct_region
    returned = []
    requests = []

    def observed(source, transform, grid, region, *, options, cancelled):
        # A prior returned chunk must be released before the next is requested.
        assert all(reference() is None for reference in returned)
        assert options.max_working_bytes == budget - budget // 4
        count = math.prod(part.stop - part.start for part in region)
        assert count * (4 * 4 + 4) <= budget // 4
        result = original(
            source, transform, grid, region, options=options, cancelled=cancelled
        )
        returned.extend(weakref.ref(array) for array in result)
        requests.append((source.attempt.sweep_index, region))
        return result

    monkeypatch.setattr(slab_export, "reconstruct_region", observed)
    result = export(
        root,
        destination,
        format=format,
        options=ResamplingOptions(
            chunk_shape_zyx=(512, 512, 512), max_working_bytes=budget
        ),
    )
    assert result.complete and result.completed_volumes == 4
    assert all(reference() is None for reference in returned)
    assert len(requests) > result.completed_volumes
    assert not (root / ".slab-owner").exists()
    state = read_state(destination, format)
    plan = (
        json.loads((destination / "reconstruction_plan.json").read_text())
        if format == "zarr"
        else state["source_context"]
    )
    assert plan["storage_buffer_bytes"] == budget // 4
    assert plan["reconstruction_buffer_bytes"] + plan["storage_buffer_bytes"] == budget
    assert state["written_chunks"] == len(requests)
    for volume in plan["volumes"]:
        chunks = tuple(volume["output_chunks_zyx"])
        assert math.prod(chunks) * 20 <= budget // 4
        sweep = volume["sweep_index"]
        selections = [region for index, region in requests if index == sweep]
        assert len(selections) == math.prod(
            math.ceil(size / chunk)
            for size, chunk in zip(volume["grid"]["shape_zyx"], chunks)
        )
        assert len({tuple(part.start for part in item) for item in selections}) == len(
            selections
        )
        if format == "zarr":
            group = zarr.open_group(str(destination / f"sweep-{sweep:06d}.zarr"), "r")
            assert group["0"].chunks == group["valid"].chunks == chunks
        else:
            with h5py.File(destination / "data.h5", "r") as group:
                dataset = group[f"t00000/s{sweep:02d}/0/cells"]
                assert isinstance(dataset, h5py.Dataset)
                assert dataset.chunks == chunks


def test_raw_bdv_bounds_owned_reads_without_resampling(tmp_path, monkeypatch):
    root = acquire(tmp_path, multi=True)
    destination = tmp_path / "export"
    original = SavedSweep.read_region
    returned = []
    requests = []
    budget = 1024

    def bounded_read(self, region):
        assert all(reference() is None for reference in returned)
        count = math.prod(part.stop - part.start for part in region)
        assert count * (4 * self.dtype.itemsize + 4) <= budget // 4
        result = original(self, region)
        returned.extend(weakref.ref(array) for array in result)
        requests.append(region)
        return result

    def forbidden(*args, **kwargs):
        pytest.fail("Affine raw BDV must preserve native samples without resampling")

    monkeypatch.setattr(SavedSweep, "read_region", bounded_read)
    monkeypatch.setattr(slab_export, "reconstruct_region", forbidden)
    result = slab_export.export_slab(
        root,
        destination,
        format="bdv",
        mode="raw",
        options=ResamplingOptions(
            chunk_shape_zyx=(512, 512, 512), max_working_bytes=budget
        ),
    )
    assert result.complete and requests
    assert all(reference() is None for reference in returned)
    state = read_state(destination, "bdv")
    assert state["written_chunks"] == len(requests)
    assert state["source_context"]["resampling_passes"] == 0
    with h5py.File(destination / "data.h5", "r") as group:
        dataset = group["t00000/s00/0/cells"]
        assert isinstance(dataset, h5py.Dataset)
        assert dataset.dtype.name == "uint16"
    assert not (root / ".slab-owner").exists()


@pytest.mark.parametrize("format", ["zarr", "bdv"])
def test_initial_cancellation_returns_cancelled_artifact_without_reading_pixels(
    tmp_path, monkeypatch, format
):
    root = acquire(tmp_path)
    destination = tmp_path / "export"

    def forbidden(*args, **kwargs):
        pytest.fail("An initially cancelled export must not reconstruct pixels")

    monkeypatch.setattr(slab_export, "reconstruct_region", forbidden)
    result = export(root, destination, format=format, cancelled=lambda: True)
    assert result.status == "cancelled" and not result.complete
    assert result.completed_volumes == 0
    state = read_state(destination, format)
    assert state["status" if format == "zarr" else "state"] == "cancelled"
    assert state["written_chunks"] == 0
    assert_unpublished(destination, format)
    assert not (root / ".slab-owner").exists()


@pytest.mark.parametrize("format", ["zarr", "bdv"])
def test_cancellation_during_source_read_remains_cancelled_across_export_boundary(
    tmp_path, monkeypatch, format
):
    root = acquire(tmp_path)
    destination = tmp_path / "export"
    original = SavedSweep.read_region
    stop = False

    def read_then_cancel(self, region):
        nonlocal stop
        result = original(self, region)
        stop = True
        return result

    monkeypatch.setattr(SavedSweep, "read_region", read_then_cancel)
    result = export(root, destination, format=format, cancelled=lambda: stop)
    assert stop and result.status == "cancelled" and not result.complete
    state = read_state(destination, format)
    assert state["status" if format == "zarr" else "state"] == "cancelled"
    assert state["written_chunks"] == 0
    assert_unpublished(destination, format)
    assert not (root / ".slab-owner").exists()


@pytest.mark.parametrize("format", ["zarr", "bdv"])
def test_cancellation_between_storage_chunks_preserves_partial_progress(
    tmp_path, format
):
    root = acquire(tmp_path)
    destination = tmp_path / "export"
    stop = False

    def progress(value):
        nonlocal stop
        if value.get("written_chunks") == 1:
            stop = True

    result = export(
        root,
        destination,
        format=format,
        options=ResamplingOptions(chunk_shape_zyx=(1, 1, 1)),
        cancelled=lambda: stop,
        progress=progress,
    )
    assert result.status == "cancelled" and result.completed_volumes == 0
    assert read_state(destination, format)["written_chunks"] == 1
    assert_unpublished(destination, format)
    assert not (root / ".slab-owner").exists()


@pytest.mark.parametrize("point", ["data_sync", "volume_checkpoint"])
def test_late_zarr_cancellation_does_not_publish_success(tmp_path, monkeypatch, point):
    root = acquire(tmp_path)
    destination = tmp_path / "export"
    stop = False
    original_sync = slab_export._sync_tree
    original_json = slab_export._atomic_json

    def sync_then_cancel(path):
        nonlocal stop
        original_sync(path)
        if point == "data_sync":
            stop = True

    def checkpoint_then_cancel(path, value):
        nonlocal stop
        original_json(path, value)
        if (
            point == "volume_checkpoint"
            and path.name == "reconstruction_result.json"
            and value["status"] == "running"
            and value["completed_volumes"] == 1
        ):
            stop = True

    monkeypatch.setattr(slab_export, "_sync_tree", sync_then_cancel)
    monkeypatch.setattr(slab_export, "_atomic_json", checkpoint_then_cancel)
    result = export(root, destination, cancelled=lambda: stop)
    assert stop and result.status == "cancelled" and not result.complete
    assert read_state(destination, "zarr")["status"] == "cancelled"
    if point == "data_sync":
        assert_unpublished(destination, "zarr")
    assert not (root / ".slab-owner").exists()


@pytest.mark.parametrize("point", ["volume_checkpoint", "final_publication"])
def test_checkpoint_failure_cannot_leave_a_success_result(tmp_path, monkeypatch, point):
    root = acquire(tmp_path)
    destination = tmp_path / "export"
    original = slab_export._atomic_json

    def failing_checkpoint(path, value):
        original(path, value)
        if path.name != "reconstruction_result.json":
            return
        if (
            point == "final_publication"
            and value["status"] == "complete"
            or point == "volume_checkpoint"
            and value["status"] == "running"
            and value["completed_volumes"] == 1
        ):
            raise OSError("injected checkpoint fsync failure")

    monkeypatch.setattr(slab_export, "_atomic_json", failing_checkpoint)
    result = export(root, destination)
    assert result.status == "failed" and not result.complete
    assert result.error is not None
    assert "injected checkpoint fsync failure" in result.error
    if point == "final_publication":
        assert not (destination / "reconstruction_result.json").exists()
    else:
        assert read_state(destination, "zarr")["status"] == "failed"
    assert not (root / ".slab-owner").exists()


@pytest.mark.parametrize("format", ["zarr", "bdv"])
@pytest.mark.parametrize("limit", ["bytes", "voxels", "storage_memory"])
def test_resource_limits_reject_before_output_creation(tmp_path, format, limit):
    root = acquire(tmp_path)
    destination = tmp_path / "export"
    settings = {
        "bytes": {"max_output_bytes": 1},
        "voxels": {"options": ResamplingOptions(max_output_voxels=1)},
        "storage_memory": {"options": ResamplingOptions(max_working_bytes=1)},
    }
    messages = {
        "bytes": "total byte limit",
        "voxels": "voxel limit",
        "storage_memory": "storage voxel",
    }
    with pytest.raises(ValueError, match=messages[limit]):
        export(root, destination, format=format, **settings[limit])
    assert not destination.exists()
    assert not (root / ".slab-owner").exists()


def test_cli_forwards_per_volume_voxel_limit(tmp_path, capsys):
    root = acquire(tmp_path)
    destination = tmp_path / "export"
    status = slab_export.main(
        [
            str(root),
            str(destination),
            "--spacing-xyz",
            "1",
            "1",
            "1",
            "--max-volume-voxels",
            "1",
        ]
    )
    assert status == 1
    message = json.loads(capsys.readouterr().out)
    assert message["status"] == "failed" and "voxel limit" in message["error"]
    assert not destination.exists()
