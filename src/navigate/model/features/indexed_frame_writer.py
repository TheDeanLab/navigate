# Copyright (c) 2021-2026 The University of Texas Southwestern Medical Center.
# All rights reserved. See LICENSE.md for license terms.

"""Opt-in raw Zarr storage for validated frames with explicit destinations.

This local directory format preserves holes and individual acquisition attempts.
It is not OME-Zarr or BDV and does not use the legacy sequential writer cursor.
The acquisition coordinator must validate camera receipts before supplying owned
frames and must reconcile its event ledger before requesting a checkpoint.
"""

from __future__ import annotations

import json
import os
import threading
import zlib
from dataclasses import asdict, replace
from numbers import Integral
from pathlib import Path
from typing import Any

import numpy as np
import numpy.typing as npt
import zarr
from numcodecs import VLenUTF8
from zarr.storage import DirectoryStore

from navigate.model.slab_compression import MAX_PLANE_BYTES, FrameIntegrity, pixel_codec
from navigate.model.frame_pipeline import (
    FrameCheckpoint,
    FrameDestination,
    FrameReconciliation,
    FrameRecord,
    FrameStream,
    OwnedFrame,
)


class IndexedFrameWriter:
    """Store one stream's owned frames at their declared array coordinates.

    Parameters
    ----------
    path : str or pathlib.Path
        New local attempt directory. Existing paths are always rejected.
    stream : FrameStream
        One acquisition, sweep, attempt, and camera identity.
    bounds : tuple of int
        Positive destination bounds in position, channel, timepoint, z order.
    image_shape : tuple of int
        Confirmed camera image shape in row, column order.
    dtype : str or numpy.dtype
        Confirmed native pixel dtype. Frames are never implicitly converted.
    compress_pixels : bool, optional
        Use lossless full-plane Blosc LZ4 with bitshuffle and per-frame CRCs.

    Notes
    -----
    Pixel axes are position, timepoint, channel, z, y, x. The ``valid`` mask and
    JSON ``records`` use the first four axes. One frame occupies one chunk in
    each array. A true mask entry is published only after pixels and their
    record have both been accepted by the store. A storage error seals the
    attempt; retry acquisition with a new stream and a new output directory.
    """

    SCHEMA = "navigate.raw-indexed-frames"
    SCHEMA_VERSION = 1

    def __init__(
        self,
        path: str | Path,
        stream: FrameStream,
        bounds: tuple[int, int, int, int],
        image_shape: tuple[int, int],
        dtype: str | np.dtype,
        *,
        compress_pixels: bool = False,
    ) -> None:
        if not isinstance(stream, FrameStream):
            raise TypeError("stream must be a FrameStream")
        self.bounds = self._dimensions(bounds, 4, "Destination bounds")
        self.image_shape = self._dimensions(image_shape, 2, "Image shape")
        self.dtype = np.dtype(dtype)
        if self.dtype.kind not in "uif":
            raise ValueError("Pixel dtype must be an integer or floating-point type")
        if type(compress_pixels) is not bool:
            raise TypeError("Pixel compression must be boolean")
        if (
            compress_pixels
            and self.image_shape[0] * self.image_shape[1] * self.dtype.itemsize
            > MAX_PLANE_BYTES
        ):
            raise ValueError("Frame exceeds the compressed decode limit")
        self.compress_pixels = compress_pixels
        #: Compressed pixel payload accepted by Zarr, excluding metadata.
        self.encoded_bytes = 0
        if "://" in os.fspath(path):
            raise ValueError("Indexed frame storage requires a local directory")
        self.path = Path(path)
        self.stream = stream
        self._lock = threading.Lock()
        self._closed = False
        self._sealed = False
        self._storage_error: str | None = None
        self._integrity_errors: list[str] = []
        self._written: dict[FrameDestination, int] = {}
        self._ordinals: set[int] = set()
        self._sequences: set[int] = set()
        self._checkpoint: dict[str, Any] | None = None

        # Reserve the directory before opening Zarr. No existing output,
        # including an empty directory or a partial previous attempt, is reused.
        self.path.mkdir(parents=True, exist_ok=False)
        self.store = DirectoryStore(str(self.path))
        self.group = zarr.group(store=self.store, overwrite=False)
        positions, channels, timepoints, z_planes = self.bounds
        destination_shape = (positions, timepoints, channels, z_planes)
        self.pixels = self.group.create_dataset(
            "pixels",
            shape=destination_shape + self.image_shape,
            chunks=(1, 1, 1, 1) + self.image_shape,
            dtype=self.dtype,
            compressor=pixel_codec() if compress_pixels else None,
            fill_value=0,
        )
        self.valid = self.group.create_dataset(
            "valid",
            shape=destination_shape,
            chunks=(1, 1, 1, 1),
            dtype="bool",
            compressor=None,
            fill_value=False,
        )
        self.records = self.group.create_dataset(
            "records",
            shape=destination_shape,
            chunks=(1, 1, 1, 1),
            dtype=object,
            object_codec=VLenUTF8(),
            compressor=None,
            fill_value="",
        )
        self.group.attrs.update(
            {
                "schema": self.SCHEMA,
                "schema_version": self.SCHEMA_VERSION,
                "stream": asdict(stream),
                "pixel_axes": ["position", "timepoint", "channel", "z", "y", "x"],
                "bounds_p_c_t_z": self.bounds,
                "image_shape_y_x": self.image_shape,
                "dtype": self.dtype.str,
                "checkpoint_file": "checkpoint.json",
            }
        )

    @staticmethod
    def _dimensions(values: tuple[int, ...], length: int, name: str) -> tuple[int, ...]:
        if isinstance(values, (str, bytes)):
            raise ValueError(  # noqa: TRY004
                f"{name} must contain {length} positive integers"
            )
        dimensions = tuple(values)
        if len(dimensions) != length or any(
            isinstance(value, bool) or not isinstance(value, Integral) or value < 1
            for value in dimensions
        ):
            raise ValueError(f"{name} must contain {length} positive integers")
        return tuple(int(value) for value in dimensions)

    @property
    def written_frames(self) -> int:
        """Return writes acknowledged for both data and identity metadata."""
        return len(self._written)

    def _require_writable(self) -> None:
        if self._closed or self._sealed:
            raise RuntimeError("Indexed frame attempt is closed or sealed")

    def write_frame(self, frame: OwnedFrame) -> FrameRecord:
        """Consume an active owned frame and release its lease on every exit.

        Parameters
        ----------
        frame : OwnedFrame
            Validated identity and a checked lease on copied, read-only pixels.

        Returns
        -------
        FrameRecord
            Identity acknowledged by the store. Only then may a ledger mark the
            frame written. Any exception leaves it unacknowledged.
        """
        try:
            if not isinstance(frame, OwnedFrame):
                raise TypeError("frame must be an OwnedFrame")
            with frame.consume() as pixels, self._lock:
                self._require_writable()
                record = frame.record
                self._write_record(record, pixels)
                return record
        except Exception as error:
            with self._lock:
                if (
                    not self._closed
                    and self._checkpoint is None
                    and len(self._integrity_errors) < 64
                ):
                    self._integrity_errors.append(str(error))
            raise

    def _write_record(
        self, record: FrameRecord, pixels: npt.NDArray[np.generic]
    ) -> None:
        """Validate all addresses before publishing pixels, record, and validity."""
        if record.receipt.stream != self.stream:
            raise ValueError("Frame belongs to a different acquisition stream")
        destination = record.destination
        coordinates = (
            destination.position,
            destination.channel,
            destination.timepoint,
            destination.z,
        )
        if any(index >= bound for index, bound in zip(coordinates, self.bounds)):
            raise ValueError("Frame destination exceeds declared output bounds")
        if destination in self._written:
            raise ValueError("Frame destination has already been written")
        if record.frame_ordinal in self._ordinals:
            raise ValueError("Frame ordinal has already been written")
        if record.receipt.camera_sequence in self._sequences:
            raise ValueError("Camera sequence has already been written")
        if pixels.shape != self.image_shape or pixels.dtype != self.dtype:
            raise ValueError("Frame pixels do not match the confirmed image format")
        document = asdict(record)
        index = (
            destination.position,
            destination.timepoint,
            destination.channel,
            destination.z,
        )
        encoded_bytes = 0
        try:
            self.pixels[index] = pixels
            if self.compress_pixels:
                chunk = self.path / "pixels" / (".".join(map(str, index)) + ".0.0")
                encoded_bytes = chunk.stat().st_size
                integrity = FrameIntegrity(
                    encoded_bytes, zlib.crc32(np.ascontiguousarray(pixels))
                )
                document["pixel_integrity"] = asdict(integrity)
            self.records[index] = json.dumps(
                document, allow_nan=False, separators=(",", ":")
            )
            self.valid[index] = True
        except Exception as error:
            self._storage_error = str(error)
            self._sealed = True
            raise
        self.encoded_bytes += encoded_bytes
        self._written[destination] = record.frame_ordinal
        self._ordinals.add(record.frame_ordinal)
        self._sequences.add(record.receipt.camera_sequence)

    def checkpoint(
        self, report: FrameReconciliation, *, outstanding_leases: int
    ) -> FrameCheckpoint:
        """Seal this attempt and atomically publish its reconciled write status.

        Parameters
        ----------
        report : FrameReconciliation
            The caller's event and frame reconciliation before checkpointing.
        outstanding_leases : int
            Explicit current staging-pool lease count. All writes and copies
            must have drained before checkpointing.

        Returns
        -------
        FrameCheckpoint
            Storage acknowledgment for the ledger. The manifest is also saved
            as ``checkpoint.json``; the ledger must validate this token and
            outstanding leases before marking the attempt complete.

        Notes
        -----
        A checkpoint synchronizes local store files before replacing its manifest.
        It is not a guarantee against storage-device or filesystem failure. An
        incomplete attempt retains its original dimensions and explicit holes.
        Checkpointing is terminal; it never enables appending or retry overwrite.
        """
        with self._lock:
            if self._closed or self._checkpoint is not None:
                raise RuntimeError("Indexed frame attempt already closed/checkpointed")
            if not isinstance(report, FrameReconciliation):
                raise TypeError("report must be a FrameReconciliation")
            if (
                isinstance(outstanding_leases, bool)
                or not isinstance(outstanding_leases, Integral)
                or outstanding_leases != 0
            ):
                raise ValueError("Checkpoint requires zero outstanding leases")
            if report.stream != self.stream:
                raise ValueError("Reconciliation belongs to a different stream")
            if report.written_frames != self.written_frames:
                raise ValueError("Reconciled write count does not match stored frames")
            written_ordinals = tuple(sorted(self._ordinals))
            if report.written_ordinals != written_ordinals:
                raise ValueError("Reconciled ordinals do not match stored frames")
            if any(ordinal >= report.expected_frames for ordinal in self._ordinals):
                raise ValueError("Stored ordinal exceeds the expected frame count")
            writer_ok = self._storage_error is None and not self._integrity_errors
            reconciled = replace(report, checkpointed=writer_ok)
            complete = (
                report.ready_for_checkpoint
                and writer_ok
                and len(self._ordinals) == report.expected_frames
            )
            manifest = {
                "schema": self.SCHEMA,
                "schema_version": self.SCHEMA_VERSION,
                "stream": asdict(self.stream),
                "complete": complete,
                "checkpointed": True,
                "reconciliation": asdict(reconciled),
                "writer_error": self._storage_error,
                "writer_integrity_errors": self._integrity_errors.copy(),
                "written_frames": self.written_frames,
                "written_ordinal_ranges": self._ordinal_ranges(),
            }
            if self.compress_pixels:
                manifest["encoded_pixel_bytes"] = self.encoded_bytes
            self._sealed = True
            temporary = self.path / "checkpoint.json.partial"
            try:
                self._sync_store()
                with temporary.open("x", encoding="utf-8") as output:
                    json.dump(manifest, output, allow_nan=False, indent=2)
                    output.write("\n")
                    output.flush()
                    os.fsync(output.fileno())
                os.replace(temporary, self.path / "checkpoint.json")
            except Exception as error:
                self._storage_error = str(error)
                temporary.unlink(missing_ok=True)
                raise
            self._checkpoint = manifest
            return FrameCheckpoint(
                self.stream,
                written_ordinals,
                str(self.path.resolve()),
                successful=writer_ok,
            )

    def _ordinal_ranges(self) -> list[list[int]]:
        """Return compact inclusive ranges without allocating expected-frame sets."""
        ranges: list[list[int]] = []
        for ordinal in sorted(self._ordinals):
            if ranges and ordinal == ranges[-1][1] + 1:
                ranges[-1][1] = ordinal
            else:
                ranges.append([ordinal, ordinal])
        return ranges

    def _sync_store(self) -> None:
        """Synchronize files written by Zarr's synchronous local directory store."""
        for key in self.store:
            path = self.path / key
            # Windows requires a writable file handle for FlushFileBuffers.
            with path.open("r+b") as source:
                os.fsync(source.fileno())

    def close(self) -> None:
        """Close without certifying completion or changing any declared shape."""
        with self._lock:
            if not self._closed:
                self.store.close()
                self._closed = True

    def __enter__(self) -> IndexedFrameWriter:  # noqa: PYI034 - Python 3.9
        if self._closed:
            raise RuntimeError("Indexed frame writer is closed")
        return self

    def __exit__(self, exc_type: object, exc_value: object, traceback: object) -> None:
        self.close()
