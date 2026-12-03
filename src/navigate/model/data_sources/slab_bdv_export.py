# Copyright (c) 2021-2026 The University of Texas Southwestern Medical Center.
# All rights reserved. See LICENSE.md for license terms.

"""Bounded, opt-in export of calibrated slab sources to BDV XML/HDF5 or XML/N5.

This exporter runs after acquisition on a worker. It never assembles a full
volume or changes the existing sequential BDV acquisition writer. One explicit
setup represents each accepted sweep, with original identities in a sidecar.
Only a completed export publishes ``dataset.xml``. Partial image data and its
state are retained on cancellation or failure and are never silently resumed.
The auxiliary validity arrays remain explicit metadata; the standard BDV image
loader does not apply them automatically when displaying voxel intensities.

The current BDV HDF5 format uses native image dtypes and a setup ``dataType``
attribute. In particular, uint16 values are not converted to signed intensity
values. Older BDV readers lacking typed HDF5 support are outside this profile.
"""

from __future__ import annotations

import json
import math
import os
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable

import h5py
import numpy as np
import numpy.typing as npt
import zarr
from numcodecs import GZip

from navigate.model.metadata_sources.slab_bdv_metadata import BdvSetup, slab_bdv_xml

Region = tuple[slice, slice, slice]
BlockReader = Callable[[Region], tuple[npt.NDArray[Any], npt.NDArray[np.bool_]]]
_DTYPES = frozenset(("uint8", "uint16", "float32"))
_MAX_METADATA_BYTES = 128 * 1024 * 1024


@dataclass(frozen=True)
class BdvVolume:
    """A calibrated volume and a bounded source reader.

    Parameters
    ----------
    setup : BdvSetup
        Exported shape and complete calibration, including any crop offset.
    dtype : str
        Exact source dtype: uint8, uint16 or float32. Conversion or quantization
        is not performed by this writer.
    read_block : callable
        Given three half-open unit-step slices in local exported ZYX indices,
        return ``(pixels, valid)`` with matching shapes. ``valid`` is boolean.
        Callers must ensure source acquisition is quiescent and identities and
        checkpoints have been validated before constructing the reader.
    """

    setup: BdvSetup
    dtype: str
    read_block: BlockReader

    def __post_init__(self) -> None:
        if not isinstance(self.setup, BdvSetup):
            raise TypeError("BDV volume requires calibrated setup metadata")
        dtype = np.dtype(self.dtype)
        if dtype.name not in _DTYPES:
            raise ValueError("BDV slab export supports uint8, uint16 and float32 only")
        if not callable(self.read_block):
            raise TypeError("BDV source must provide a bounded block reader")
        object.__setattr__(self, "dtype", dtype.name)


@dataclass(frozen=True)
class BdvExportResult:
    """Terminal export state; an incomplete result has no published XML entry point."""

    status: str
    output_directory: str
    xml_path: str | None
    completed_setup_ids: tuple[int, ...]
    written_chunks: int
    error: str | None = None

    @property
    def complete(self) -> bool:
        """Whether all pixels, validity, metadata and the XML entry point were saved."""
        return self.status == "complete"


class BdvExportCancelled(RuntimeError):
    """A source reader can stop export while retaining an explicit cancelled state."""


class _Cancelled(BdvExportCancelled):
    """Private control flow for bounded cancellation between chunk operations."""


def _atomic_bytes(path: Path, content: bytes) -> None:
    temporary = path.with_name(path.name + ".partial")
    try:
        with temporary.open("xb") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        if os.name != "nt":
            directory = os.open(path.parent, os.O_RDONLY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
    finally:
        temporary.unlink(missing_ok=True)


def _json_bytes(value: Any) -> bytes:
    payload = (
        json.dumps(value, allow_nan=False, sort_keys=True, separators=(",", ":")) + "\n"
    ).encode("utf-8")
    if len(payload) > _MAX_METADATA_BYTES:
        raise ValueError("BDV export metadata exceeds its bounded file size")
    return payload


def _blocks(
    shape: tuple[int, int, int], chunk: tuple[int, int, int]
) -> Iterator[Region]:
    for z in range(0, shape[0], chunk[0]):
        for y in range(0, shape[1], chunk[1]):
            for x in range(0, shape[2], chunk[2]):
                start = (z, y, x)
                parts = tuple(
                    slice(first, min(first + size, end))
                    for first, size, end in zip(start, chunk, shape)
                )
                yield parts[0], parts[1], parts[2]


@contextmanager
def _storage_target(path: Path, storage_format: str, cache_bytes: int) -> Iterator[Any]:
    """Own one new on-disk container, closing it before publication."""
    if storage_format == "hdf5":
        with h5py.File(path, "x", rdcc_nbytes=cache_bytes) as target:
            yield target
    else:
        store = zarr.N5Store(str(path))
        try:
            yield zarr.group(store=store, overwrite=False)
        finally:
            store.close()


def _create_arrays(
    target: Any,
    volume: BdvVolume,
    chunk: tuple[int, int, int],
    storage_format: str,
) -> tuple[Any, Any]:
    """Create BDV storage in ZYX; N5Store serializes N5 dimensions as XYZ."""
    setup = volume.setup
    if storage_format == "hdf5":
        group = target.create_group(f"s{setup.setup_id:02d}")
        group.attrs["dataType"] = volume.dtype
        group.create_dataset("resolutions", data=np.ones((1, 3), dtype=np.float64))
        group.create_dataset(
            "subdivisions", data=np.array([chunk[::-1]], dtype=np.int32)
        )
        path = f"t00000/s{setup.setup_id:02d}/0/cells"
        options = {"compression": "gzip", "compression_opts": 1}
    else:
        group = target.create_group(f"setup{setup.setup_id}")
        group.attrs.update(
            {"dataType": volume.dtype, "downsamplingFactors": [[1, 1, 1]]}
        )
        path = f"setup{setup.setup_id}/timepoint0/s0"
        options = {"compressor": GZip(level=1)}
    cells = target.create_dataset(
        path, shape=setup.shape_zyx, chunks=chunk, dtype=volume.dtype, **options
    )
    if storage_format == "n5":
        cells.attrs["downsamplingFactors"] = [1, 1, 1]
    validity = target.create_dataset(
        f"navigate/validity/s{setup.setup_id:02d}",
        shape=setup.shape_zyx,
        chunks=chunk,
        dtype=np.uint8,
        **options,
    )
    return cells, validity


def _sync_storage(path: Path) -> None:
    """Make data and N5 directory entries durable before publishing XML."""
    if path.is_file():
        with path.open("r+b") as stream:
            os.fsync(stream.fileno())
        return
    for directory, _, names in os.walk(path, topdown=False):
        for name in names:
            with (Path(directory) / name).open("r+b") as stream:
                os.fsync(stream.fileno())
        if os.name != "nt":
            descriptor = os.open(directory, os.O_RDONLY)
            try:
                os.fsync(descriptor)
            finally:
                os.close(descriptor)


def export_slab_bdv(
    volumes: Sequence[BdvVolume],
    output_directory: str | Path,
    *,
    source_manifest_identity: str,
    storage_format: str = "hdf5",
    source_context: Mapping[str, Any] | None = None,
    chunk_shape_zyx: tuple[int, int, int] = (16, 64, 64),
    max_buffer_bytes: int = 64 * 1024 * 1024,
    cancelled: Callable[[], bool] | None = None,
    progress: Callable[[dict[str, Any]], None] | None = None,
) -> BdvExportResult:
    """Stream accepted sources into a new, calibrated BDV dataset directory.

    Parameters
    ----------
    volumes : sequence of BdvVolume
        Sources chosen by the validated slab reader. Each may have a different
        shape and calibration. Repeated setup or acquisition stream identities
        are rejected before any output is created.
    output_directory : str or Path
        New directory; an existing directory is never reused or overwritten.
    source_manifest_identity : str
        Original immutable manifest identity, retained exactly in the sidecar.
    storage_format : {'hdf5', 'n5'}
        Typed HDF5 or gzip-compressed N5, with the corresponding BDV XML loader.
    source_context : mapping, optional
        Detached original acquisition and selection metadata, including omitted
        failed/incomplete attempts when exporting an explicitly allowed subset.
    chunk_shape_zyx : tuple of int, optional
        Maximum source-read and HDF5 chunk dimensions. Edge chunks are clipped.
    max_buffer_bytes : int, optional
        Bound for two pixel chunks, two boolean chunks and two HDF5 chunk caches.
        HDF5 metadata and source-reader caches are additional overhead.
    cancelled : callable, optional
        Checked before each read and before publication. Native file I/O cannot
        be interrupted mid-call.
    progress : callable, optional
        Advisory detached worker status; observer failures do not corrupt data.

    Returns
    -------
    BdvExportResult
        Completed, cancelled or failed result. Validation errors raise before
        output creation; I/O/source failures retain partial data and state.
    """
    if storage_format not in ("hdf5", "n5"):
        raise ValueError("Unknown BDV storage format")
    data_name = "data.h5" if storage_format == "hdf5" else "data.n5"
    volumes = tuple(volumes)
    if not volumes or any(not isinstance(volume, BdvVolume) for volume in volumes):
        raise ValueError("BDV export requires at least one volume")
    volumes = tuple(sorted(volumes, key=lambda volume: volume.setup.setup_id))
    setups = tuple(volume.setup for volume in volumes)
    xml = slab_bdv_xml(setups, data_name, storage_format=storage_format)
    identities = [
        (setup.sweep_id, setup.attempt_id, setup.view_id, setup.channel_id)
        for setup in setups
    ]
    if len(set(identities)) != len(identities):
        raise ValueError("BDV export cannot duplicate a selected acquisition stream")
    if (
        not isinstance(source_manifest_identity, str)
        or not source_manifest_identity.strip()
    ):
        raise ValueError("BDV export requires the source manifest identity")
    if source_context is not None and not isinstance(source_context, Mapping):
        raise TypeError("Source context must be a mapping")
    context = json.loads(_json_bytes(dict(source_context or {})))
    chunk_values = tuple(chunk_shape_zyx)
    if len(chunk_values) != 3 or any(
        type(value) is not int or value < 1 for value in chunk_values
    ):
        raise ValueError("Chunk shape must contain three positive integers")
    chunk_shape_zyx = chunk_values[0], chunk_values[1], chunk_values[2]
    if type(max_buffer_bytes) is not int or max_buffer_bytes < 1:
        raise ValueError("Buffer budget must be a positive integer")
    for callback in (cancelled, progress):
        if callback is not None and not callable(callback):
            raise TypeError("Cancellation and progress callbacks must be callable")
    chunks = tuple(
        (
            min(chunk_shape_zyx[0], setup.shape_zyx[0]),
            min(chunk_shape_zyx[1], setup.shape_zyx[1]),
            min(chunk_shape_zyx[2], setup.shape_zyx[2]),
        )
        for setup in setups
    )
    if any(
        any(size > 2**31 - 1 for size in chunk)
        or math.prod(chunk) * np.dtype(volume.dtype).itemsize >= 2**32
        for chunk, volume in zip(chunks, volumes)
    ):
        raise ValueError("Requested BDV chunk exceeds the HDF5 format limits")
    chunk_bytes = tuple(
        math.prod(chunk) * (4 * np.dtype(volume.dtype).itemsize + 2)
        for chunk, volume in zip(chunks, volumes)
    )
    if any(size > max_buffer_bytes for size in chunk_bytes):
        raise ValueError("Requested BDV chunk exceeds the memory budget")
    metadata = {
        "schema": "navigate.slab_bdv_export",
        "schema_version": 1,
        "state": "writing",
        "source_manifest_identity": source_manifest_identity,
        "source_context": context,
        "array_axes": ["plane", "row", "column"],
        "array_order": "ZYX",
        "world_axes": ["x", "y", "z"],
        "world_unit": "um",
        "format_profile": f"bdv.{storage_format} typed single-resolution",
        "compression": {"type": "gzip", "level": 1},
        f"{storage_format}_file": data_name,
        "xml_file": "dataset.xml",
        "chunk_shape_zyx": list(chunk_shape_zyx),
        "max_buffer_bytes": max_buffer_bytes,
        "completed_setup_ids": [],
        "written_chunks": 0,
        "setups": [
            {
                **volume.setup.to_dict(),
                "dtype": volume.dtype,
                f"{storage_format}_cells": (
                    f"t00000/s{volume.setup.setup_id:02d}/0/cells"
                    if storage_format == "hdf5"
                    else f"setup{volume.setup.setup_id}/timepoint0/s0"
                ),
                f"{storage_format}_validity": f"navigate/validity/s{volume.setup.setup_id:02d}",
            }
            for volume in volumes
        ],
    }
    _json_bytes(metadata)  # Validate the complete sidecar before filesystem mutation.
    root = Path(output_directory).expanduser().resolve()
    root.mkdir(parents=True, exist_ok=False)
    state_path = root / "export_manifest.json"
    data_partial = root / (data_name + ".partial")
    completed: list[int] = []
    written = 0

    def check_cancelled() -> None:
        if cancelled is not None and cancelled():
            raise _Cancelled()

    def report() -> None:
        if progress is not None:
            try:
                progress(
                    {
                        "completed_setups": len(completed),
                        "total_setups": len(setups),
                        "written_chunks": written,
                    }
                )
            except Exception:  # noqa: BLE001 - an observer cannot own export success
                return

    error = None
    status = "failed"
    try:
        _atomic_bytes(state_path, _json_bytes(metadata))
        check_cancelled()
        # Each of the two open chunked datasets has its own raw-data cache.
        # The smallest pixel chunk bounds both caches for every source dtype.
        cache_bytes = max(
            1,
            min(
                math.prod(chunk) * np.dtype(volume.dtype).itemsize
                for chunk, volume in zip(chunks, volumes)
            ),
        )
        with _storage_target(data_partial, storage_format, cache_bytes) as target:
            target.attrs["navigate_slab_source_identity"] = source_manifest_identity
            target.attrs["navigate_slab_export_complete"] = False
            for volume, chunk in zip(volumes, chunks):
                setup = volume.setup
                check_cancelled()
                cells, validity = _create_arrays(target, volume, chunk, storage_format)
                for region in _blocks(setup.shape_zyx, chunk):
                    check_cancelled()
                    pixels, valid = volume.read_block(region)
                    expected = tuple(part.stop - part.start for part in region)
                    if (
                        not isinstance(pixels, np.ndarray)
                        or pixels.shape != expected
                        or pixels.dtype.name != volume.dtype
                    ):
                        raise ValueError(
                            "BDV block pixels differ from declared shape or dtype"
                        )
                    if (
                        not isinstance(valid, np.ndarray)
                        or valid.shape != expected
                        or valid.dtype != np.dtype(bool)
                    ):
                        raise ValueError(
                            "BDV block validity must be boolean and match pixels"
                        )
                    check_cancelled()
                    cells[region] = pixels
                    validity[region] = valid
                    del pixels, valid
                    written += 1
                    report()
                if storage_format == "hdf5":
                    target.flush()
                completed.append(setup.setup_id)
                metadata.update(
                    completed_setup_ids=list(completed), written_chunks=written
                )
                _atomic_bytes(state_path, _json_bytes(metadata))
            check_cancelled()
            target.attrs["navigate_slab_export_complete"] = True
            if storage_format == "hdf5":
                target.flush()
        _sync_storage(data_partial)
        check_cancelled()
        os.replace(data_partial, root / data_name)
        # XML is the publication point, after all image data has closed/flushed.
        metadata.update(
            state="complete",
            completed_setup_ids=list(completed),
            written_chunks=written,
        )
        _atomic_bytes(state_path, _json_bytes(metadata))
        check_cancelled()
        _atomic_bytes(root / "dataset.xml", xml)
        status = "complete"
    except BdvExportCancelled as exc:
        status = "cancelled"
        error = str(exc) or None
    except KeyboardInterrupt:
        status = "cancelled"
        error = "Export interrupted"
    except Exception as exc:  # noqa: BLE001 - preserve partial data and failure state
        error = str(exc) or type(exc).__name__
    if status != "complete":
        # A directory-sync failure can occur after XML replacement. Remove this
        # run's entry point before reporting an uncommitted export.
        try:
            (root / "dataset.xml").unlink(missing_ok=True)
        except OSError as exc:
            error = f"{error or status}; could not withdraw XML entry point: {exc}"
        metadata.update(
            state=status,
            completed_setup_ids=list(completed),
            written_chunks=written,
            error=error,
        )
        try:
            _atomic_bytes(state_path, _json_bytes(metadata))
        except Exception as exc:  # noqa: BLE001 - retain checkpoint failures
            error = f"{error or status}; failed to persist export state: {exc}"
    return BdvExportResult(
        status,
        str(root),
        str(root / "dataset.xml") if status == "complete" else None,
        tuple(completed),
        written,
        error,
    )
