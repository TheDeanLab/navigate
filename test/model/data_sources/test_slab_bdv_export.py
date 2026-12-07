"""Reopen streamed BDV exports independently and check failure publication rules."""

import json
import xml.etree.ElementTree as ET
from dataclasses import replace
from typing import Any, cast

import h5py
import numpy as np
import pytest

from navigate.model.data_sources import slab_bdv_export
from navigate.model.data_sources.slab_bdv_export import (
    BdvExportCancelled,
    BdvVolume,
    export_slab_bdv,
)
from test.model.metadata_sources.test_slab_bdv_metadata import setup


def dataset(saved: h5py.File, path: str) -> h5py.Dataset:
    result = saved[path]
    assert isinstance(result, h5py.Dataset)
    return result


def volume(*, setup_id=0, shape=(5, 7, 9), dtype="uint16"):
    z, row, column = np.indices(shape)
    pixels = (z * 1500 + row * 50 + column).astype(dtype)
    if dtype == "uint16":
        pixels.ravel()[:4] = [0, 32767, 32768, 65535]
    if dtype == "float32":
        pixels += 0.125
        pixels[-1, -1, -1] = np.nan
    valid = np.ones(shape, dtype=bool)
    valid[-1, -1, -1] = False
    calls = []

    def read(region):
        calls.append(region)
        return pixels[region].copy(), valid[region].copy()

    metadata = setup(setup_id=setup_id, shape_zyx=shape, sweep_id=f"sweep-{setup_id}")
    return BdvVolume(metadata, dtype, read), pixels, valid, calls


@pytest.mark.parametrize("dtype", ["uint8", "uint16", "float32"])
def test_reopened_hdf5_preserves_typed_pixels_validity_and_xyz_axis_order(
    tmp_path, dtype
):
    source, pixels, valid, calls = volume(dtype=dtype)
    root = tmp_path / "export"
    result = export_slab_bdv(
        [source],
        root,
        source_manifest_identity="source-identity",
        chunk_shape_zyx=(2, 3, 4),
        source_context={"acquisition_id": "brain", "omitted_attempts": ["failed-0"]},
    )
    assert result.complete and result.status == "complete"
    assert result.completed_setup_ids == (0,)
    assert result.xml_path == str(root / "dataset.xml")
    assert result.written_chunks == len(calls) == 27
    for call in calls:
        assert all(
            part.stop - part.start <= bound for part, bound in zip(call, (2, 3, 4))
        )
    with h5py.File(root / "data.h5", "r") as saved:
        cells = dataset(saved, "t00000/s00/0/cells")
        assert cells.shape == pixels.shape
        assert cells.dtype == np.dtype(dtype)
        assert cells.compression == "gzip" and cells.compression_opts == 1
        assert cells.chunks == (2, 3, 4)
        np.testing.assert_equal(cells[:], pixels)
        np.testing.assert_array_equal(dataset(saved, "navigate/validity/s00")[:], valid)
        np.testing.assert_array_equal(dataset(saved, "s00/resolutions")[:], [[1, 1, 1]])
        np.testing.assert_array_equal(
            dataset(saved, "s00/subdivisions")[:], [[4, 3, 2]]
        )
        assert saved["s00"].attrs["dataType"] == dtype
        assert saved.attrs["navigate_slab_export_complete"]
    xml = ET.parse(root / "dataset.xml").getroot()
    assert xml.findtext("SequenceDescription/ViewSetups/ViewSetup/size") == "9 7 5"
    affine_text = xml.findtext(
        "ViewRegistrations/ViewRegistration/ViewTransform/affine"
    )
    assert affine_text is not None
    matrix = np.fromstring(affine_text, sep=" ").reshape(3, 4)
    np.testing.assert_allclose(
        matrix @ [8, 6, 4, 1],
        np.asarray(source.setup.affine_xyz_from_zyx)[:3] @ [4, 6, 8, 1],
    )
    manifest = json.loads((root / "export_manifest.json").read_text())
    assert manifest["state"] == "complete"
    assert manifest["source_manifest_identity"] == "source-identity"
    assert manifest["source_context"]["omitted_attempts"] == ["failed-0"]
    assert manifest["setups"][0]["attempt_id"] == 1
    assert manifest["setups"][0]["height_index"] == 2
    assert (
        manifest["setups"][0]["provenance"]["motion_quality"]
        == "planned_constant_velocity"
    )
    assert not (root / "data.h5.partial").exists()


def test_independent_views_shapes_channels_heights_and_sparse_setup_ids(tmp_path):
    first, pixels0, _, _ = volume(setup_id=2, shape=(2, 3, 4))
    second, pixels1, _, _ = volume(setup_id=12, shape=(3, 4, 5), dtype="float32")
    second = replace(
        second,
        setup=replace(
            second.setup, view_id="right", channel_id="red", height_index=3, row_index=4
        ),
    )
    result = export_slab_bdv(
        [second, first], tmp_path / "views", source_manifest_identity="source"
    )
    assert result.complete and result.completed_setup_ids == (2, 12)
    with h5py.File(tmp_path / "views/data.h5", "r") as saved:
        np.testing.assert_equal(dataset(saved, "t00000/s02/0/cells")[:], pixels0)
        np.testing.assert_equal(dataset(saved, "t00000/s12/0/cells")[:], pixels1)
    assert result.xml_path is not None
    roots = (
        ET.parse(result.xml_path)
        .getroot()
        .findall("SequenceDescription/ViewSetups/ViewSetup")
    )
    assert [node.findtext("size") for node in roots] == ["4 3 2", "5 4 3"]


@pytest.mark.parametrize("dtype", ["int16", "uint32", "float64", "bool", "complex64"])
def test_rejects_unsupported_dtype_without_silent_quantization(dtype):
    with pytest.raises(ValueError, match="supports"):
        BdvVolume(setup(), dtype, cast(Any, lambda _: None))


@pytest.mark.parametrize(
    "options",
    [
        {"chunk_shape_zyx": (0, 2, 2)},
        {"chunk_shape_zyx": (True, 2, 2)},
        {"chunk_shape_zyx": (1, 2)},
        {"max_buffer_bytes": 2},
        {"max_buffer_bytes": True},
        {"cancelled": False},
        {"progress": "guess"},
        {"source_context": {"invalid": float("nan")}},
    ],
)
def test_invalid_export_request_does_not_create_output_or_read_source(
    tmp_path, options
):
    source, _, _, calls = volume()
    root = tmp_path / "invalid"
    with pytest.raises((TypeError, ValueError)):
        export_slab_bdv([source], root, source_manifest_identity="source", **options)
    assert not root.exists() and calls == []


@pytest.mark.parametrize("shape", [(1, 1, 2**31), (1024, 1024, 2048)])
def test_hdf5_chunk_limits_reject_before_creating_output(tmp_path, shape):
    source = BdvVolume(setup(shape_zyx=shape), "uint16", cast(Any, lambda _: None))
    root = tmp_path / "too-large"
    with pytest.raises(ValueError, match="HDF5 format limits"):
        export_slab_bdv(
            [source],
            root,
            source_manifest_identity="source",
            chunk_shape_zyx=shape,
            max_buffer_bytes=2**40,
        )
    assert not root.exists()


def test_duplicate_setups_and_streams_are_rejected_before_output(tmp_path):
    source, _, _, calls = volume()
    with pytest.raises(ValueError, match="unique"):
        export_slab_bdv(
            [source, source], tmp_path / "duplicate", source_manifest_identity="source"
        )
    duplicate = replace(source, setup=replace(source.setup, setup_id=1))
    with pytest.raises(ValueError, match="duplicate"):
        export_slab_bdv(
            [source, duplicate], tmp_path / "streams", source_manifest_identity="source"
        )
    assert calls == []
    assert list(tmp_path.iterdir()) == []


def test_existing_output_is_never_overwritten(tmp_path):
    source, _, _, calls = volume()
    root = tmp_path / "existing"
    root.mkdir()
    (root / "keep").write_text("original")
    with pytest.raises(FileExistsError):
        export_slab_bdv([source], root, source_manifest_identity="source")
    assert (root / "keep").read_text() == "original"
    assert calls == []


def test_cancel_before_first_read_keeps_explicit_incomplete_state(tmp_path):
    source, _, _, calls = volume()
    root = tmp_path / "cancelled"
    result = export_slab_bdv(
        [source], root, source_manifest_identity="source", cancelled=lambda: True
    )
    assert result.status == "cancelled" and not result.complete
    assert result.xml_path is None and result.written_chunks == 0
    assert calls == [] and not (root / "dataset.xml").exists()
    assert (
        json.loads((root / "export_manifest.json").read_text())["state"] == "cancelled"
    )


def test_cancel_between_chunks_retains_partial_pixels_without_false_view_completion(
    tmp_path,
):
    source, _, _, calls = volume()
    read = source.read_block
    cancelled = False

    def reader(region):
        nonlocal cancelled
        result = read(region)
        cancelled = len(calls) == 2
        return result

    root = tmp_path / "cancelled"
    result = export_slab_bdv(
        [replace(source, read_block=reader)],
        root,
        source_manifest_identity="source",
        chunk_shape_zyx=(1, 2, 3),
        cancelled=lambda: cancelled,
    )
    assert result.status == "cancelled" and result.written_chunks == 1
    assert result.completed_setup_ids == ()
    assert not (root / "dataset.xml").exists()
    assert (root / "data.h5.partial").exists()
    with h5py.File(root / "data.h5.partial", "r") as saved:
        assert not saved.attrs["navigate_slab_export_complete"]


def test_source_failure_retains_completed_previous_setup_and_marks_run_failed(tmp_path):
    first, _, _, _ = volume(setup_id=0, shape=(2, 3, 4))
    second, _, _, _ = volume(setup_id=1)

    def bad_reader(_region):
        raise OSError("Source disappeared")

    root = tmp_path / "failed"
    result = export_slab_bdv(
        [first, replace(second, read_block=bad_reader)],
        root,
        source_manifest_identity="source",
    )
    assert result.error is not None
    assert result.status == "failed" and "Source disappeared" in result.error
    assert result.completed_setup_ids == (0,)
    manifest = json.loads((root / "export_manifest.json").read_text())
    assert manifest["state"] == "failed" and manifest["completed_setup_ids"] == [0]
    assert not (root / "dataset.xml").exists()


def test_keyboard_interrupt_closes_data_and_marks_incomplete(tmp_path):
    source, _, _, _ = volume()

    def interrupted(_region):
        raise KeyboardInterrupt()

    root = tmp_path / "interrupted"
    result = export_slab_bdv(
        [replace(source, read_block=interrupted)],
        root,
        source_manifest_identity="source",
    )
    assert result.status == "cancelled" and result.error == "Export interrupted"
    assert result.xml_path is None
    assert (
        json.loads((root / "export_manifest.json").read_text())["state"] == "cancelled"
    )
    with h5py.File(root / "data.h5.partial", "r+") as saved:
        assert not saved.attrs["navigate_slab_export_complete"]


def test_source_reader_cancellation_retains_cancelled_state_and_no_xml(tmp_path):
    source, _, _, _ = volume()

    def interrupted(_region):
        raise BdvExportCancelled("Resampling cancelled")

    root = tmp_path / "reader-cancelled"
    result = export_slab_bdv(
        [replace(source, read_block=interrupted)],
        root,
        source_manifest_identity="source",
    )
    assert result.status == "cancelled" and result.error == "Resampling cancelled"
    assert result.xml_path is None and not (root / "dataset.xml").exists()
    assert (
        json.loads((root / "export_manifest.json").read_text())["state"] == "cancelled"
    )
    with h5py.File(root / "data.h5.partial", "r+") as saved:
        assert not saved.attrs["navigate_slab_export_complete"]


def test_late_cancellation_during_final_sidecar_write_prevents_xml_publication(
    tmp_path, monkeypatch
):
    source, _, _, _ = volume()
    original = slab_bdv_export._atomic_bytes
    cancelled = False

    def sidecar(path, content):
        nonlocal cancelled
        original(path, content)
        if (
            path.name == "export_manifest.json"
            and json.loads(content)["state"] == "complete"
        ):
            cancelled = True

    monkeypatch.setattr(slab_bdv_export, "_atomic_bytes", sidecar)
    root = tmp_path / "late-cancelled"
    result = export_slab_bdv(
        [source], root, source_manifest_identity="source", cancelled=lambda: cancelled
    )
    assert result.status == "cancelled" and result.xml_path is None
    assert not (root / "dataset.xml").exists()
    assert (
        json.loads((root / "export_manifest.json").read_text())["state"] == "cancelled"
    )


@pytest.mark.parametrize(
    "fault", ["pixel_shape", "pixel_dtype", "valid_shape", "valid_dtype"]
)
def test_bad_source_blocks_cannot_publish_success(tmp_path, fault):
    source, _, _, _ = volume()
    read = source.read_block

    def bad_reader(region):
        pixels, valid = read(region)
        if fault == "pixel_shape":
            pixels = pixels[:, :, :-1]
        elif fault == "pixel_dtype":
            pixels = pixels.astype("int16")
        elif fault == "valid_shape":
            valid = valid[:, :, :-1]
        else:
            valid = valid.astype("uint8")
        return pixels, valid

    result = export_slab_bdv(
        [replace(source, read_block=bad_reader)],
        tmp_path / "bad",
        source_manifest_identity="source",
    )
    assert not result.complete and result.error
    assert result.xml_path is None


def test_observer_failure_does_not_invalidate_saved_images(tmp_path):
    source, _, _, _ = volume()

    def disconnected(_event):
        raise BrokenPipeError("UI disconnected")

    result = export_slab_bdv(
        [source],
        tmp_path / "observed",
        source_manifest_identity="source",
        progress=disconnected,
    )
    assert result.complete


def test_failure_after_xml_replacement_withdraws_entry_point(tmp_path, monkeypatch):
    source, _, _, _ = volume()
    write = slab_bdv_export._atomic_bytes

    def failed_sync(path, content):
        write(path, content)
        if path.name == "dataset.xml":
            raise OSError("Directory sync failed")

    monkeypatch.setattr(slab_bdv_export, "_atomic_bytes", failed_sync)
    root = tmp_path / "failed-publication"
    result = export_slab_bdv([source], root, source_manifest_identity="source")
    assert result.status == "failed" and result.xml_path is None
    assert not (root / "dataset.xml").exists()
    assert json.loads((root / "export_manifest.json").read_text())["state"] == "failed"
    assert (root / "data.h5").exists()


def test_metadata_size_budget_rejects_before_output_creation(tmp_path, monkeypatch):
    source, _, _, calls = volume()
    monkeypatch.setattr(slab_bdv_export, "_MAX_METADATA_BYTES", 100)
    with pytest.raises(ValueError, match="bounded file size"):
        export_slab_bdv(
            [source], tmp_path / "oversized", source_manifest_identity="source"
        )
    assert list(tmp_path.iterdir()) == [] and calls == []
