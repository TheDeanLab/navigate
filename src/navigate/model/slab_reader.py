# Copyright (c) 2021-2026 The University of Texas Southwestern Medical Center.
# All rights reserved. See LICENSE.md for license terms.

"""Checked, bounded offline access to completed raw slab attempts.

An exclusive acquisition-directory lease prevents a cooperating acquisition or
resume worker from changing the source while it is exported. It does not protect
against arbitrary external file edits. Metadata, frame identity and pixel chunk
structure are verified. Compressed frames also carry a decoded-pixel CRC.
"""

from __future__ import annotations

import mmap
import threading
from collections import OrderedDict
from dataclasses import asdict, dataclass, replace
from math import prod
from pathlib import Path
from typing import Any

import numpy as np
import numpy.typing as npt
import zarr

from navigate.model.slab_compression import FrameIntegrity
from navigate.model.slab_manifest import (
    ManifestAttempt,
    SlabManifest,
    SlabManifestStore,
    _attempt_path,
    _metadata_hashes,
    _verify_complete,
    load_slab_manifest,
)
from navigate.tools.slab_geometry import StripSegment, SweepPlan


class _SourceLease:
    def __init__(self, store: SlabManifestStore, cache_bytes: int) -> None:
        self._lock = threading.Lock()
        self._cache: OrderedDict[Path, tuple[tuple[int, ...], np.ndarray]] = (
            OrderedDict()
        )
        self._limit = cache_bytes
        self._used = 0
        self.store = store
        self.closed = False
        self.token = (store.root / ".slab-owner").read_text(encoding="utf-8")

    def check(self) -> None:
        if self.closed:
            raise RuntimeError("Saved slab reader is closed")
        if (self.store.root / ".slab-owner").read_text(encoding="utf-8") != self.token:
            raise RuntimeError("Saved slab ownership changed unexpectedly")

    def read_compressed(
        self,
        path: Path,
        integrity: FrameIntegrity,
        shape: tuple[int, int],
        dtype: np.dtype[Any],
        region: tuple[slice, slice],
        target: np.ndarray,
    ) -> None:
        """Share one byte-limited LRU across all strips and viewer workers."""
        with self._lock:
            self.check()
            stat = path.lstat()
            key = (
                stat.st_dev,
                stat.st_ino,
                stat.st_size,
                stat.st_mtime_ns,
                stat.st_ctime_ns,
            )
            cached = self._cache.get(path)
            if cached is not None and cached[0] == key:
                self._cache.move_to_end(path)
                np.copyto(target, cached[1][region])
                return
            if cached is not None:
                self._used -= self._cache.pop(path)[1].nbytes
                del cached
            nbytes = prod(shape) * dtype.itemsize
            while self._cache and self._used + nbytes > self._limit:
                self._used -= self._cache.popitem(last=False)[1][1].nbytes
            plane = integrity.decode(path, shape, dtype)
            if nbytes <= self._limit:
                self._cache[path] = (key, plane)
                self._used += nbytes
            np.copyto(target, plane[region])

    def close(self) -> None:
        with self._lock:
            if not self.closed:
                self._cache.clear()
                self._used = 0
                self.store.close()
                self.closed = True


@dataclass(frozen=True)
class SavedSweep:
    """One verified completed attempt, exposed in raw ``(frame,row,column)`` order.

    Uncompressed reads map only the data needed for the requested region.
    A compressed cache miss decodes a full plane and checks its CRC before
    returning an independent copy of the region. The returned pixels and mask
    budget excludes the optional cache and one decoder's temporary buffers.
    """

    sweep: SweepPlan
    attempt: ManifestAttempt
    path: Path
    dtype: np.dtype[Any]
    position: int
    channel: int
    max_read_bytes: int
    _lease: _SourceLease
    _integrity: tuple[FrameIntegrity, ...]
    #: Ordered physical sources for a virtual reconstruction strip.
    segments: tuple[SavedSweep, ...] = ()

    @property
    def shape_zyx(self) -> tuple[int, int, int]:
        """Return the frozen full acquired shape, including crop and padding."""
        return (self.sweep.frame_count, *self.sweep.view.shape)

    def read_region(
        self, slices_zyx: tuple[slice, slice, slice]
    ) -> tuple[npt.NDArray[Any], npt.NDArray[np.bool_]]:
        """Copy a bounded contiguous region without collapsing any source axes.

        Parameters
        ----------
        slices_zyx : tuple of slice
            Explicit half-open integer bounds, with unit steps, in saved order.

        Returns
        -------
        pixels, valid : numpy.ndarray
            Independent, matching three-dimensional arrays. All returned raw
            frames are checkpointed; optical crop validity belongs to the
            reconstruction transform, not to the raw-storage mask.
        """
        self._lease.check()
        if not isinstance(slices_zyx, tuple) or len(slices_zyx) != 3:
            raise ValueError("Region must contain three slices")
        starts, stops = [], []
        for selection, size in zip(slices_zyx, self.shape_zyx):
            if (
                not isinstance(selection, slice)
                or type(selection.start) is not int
                or type(selection.stop) is not int
                or not (
                    selection.step is None
                    or type(selection.step) is int
                    and selection.step == 1
                )
                or not 0 <= selection.start < selection.stop <= size
            ):
                raise ValueError("Region needs bounded nonempty unit-step slices")
            starts.append(selection.start)
            stops.append(selection.stop)
        shape = tuple(end - start for start, end in zip(starts, stops))
        if prod(shape) * (self.dtype.itemsize + 1) > self.max_read_bytes:
            raise ValueError("Raw region exceeds the configured read byte limit")
        result = np.empty(shape, dtype=self.dtype)
        # Fill one bounded output allocation, even across a strip join.
        offset = 0
        for part in self.segments or (self,):
            end = offset + part.sweep.frame_count
            first, last = max(starts[0], offset), min(stops[0], end)
            if first < last:
                part._read_planes(
                    first - offset,
                    slices_zyx[1],
                    slices_zyx[2],
                    result[first - starts[0] : last - starts[0]],
                )
            if end >= stops[0]:
                break
            offset = end
        self._lease.check()
        return result, np.ones(shape, dtype=bool)

    def _read_planes(
        self, start: int, rows: slice, columns: slice, result: np.ndarray
    ) -> None:
        """Copy physical planes directly into an output slice."""
        frame_bytes = prod(self.sweep.view.shape) * self.dtype.itemsize
        for output_index, frame_index in enumerate(range(start, start + len(result))):
            chunk = (
                self.path
                / "pixels"
                / f"{self.position}.0.{self.channel}.{frame_index}.0.0"
            )
            if self._integrity:
                self._lease.read_compressed(
                    chunk,
                    self._integrity[frame_index],
                    self.sweep.view.shape,
                    self.dtype,
                    (rows, columns),
                    result[output_index],
                )
                continue
            if chunk.is_symlink() or chunk.stat().st_size != frame_bytes:
                raise ValueError("Raw frame chunk changed after source verification")
            with (
                chunk.open("rb") as source,
                mmap.mmap(source.fileno(), 0, access=mmap.ACCESS_READ) as mapped,
            ):
                plane = np.ndarray(
                    self.sweep.view.shape, dtype=self.dtype, buffer=mapped
                )
                try:
                    np.copyto(result[output_index], plane[rows, columns])
                finally:
                    del plane


@dataclass(frozen=True)
class SavedSlab:
    """Immutable source snapshot with an explicitly released acquisition lease."""

    root: Path
    manifest: SlabManifest
    sweeps: tuple[SavedSweep, ...]
    skipped_sweep_indices: tuple[int, ...]
    _lease: _SourceLease

    @property
    def source_complete(self) -> bool:
        """Whether every planned sweep has one verified, complete attempt."""
        return not self.skipped_sweep_indices

    def reconstruction_sweeps(self) -> tuple[SavedSweep, ...]:
        """Join only contiguous segments of each verified signed frame lattice.

        Plan deserialization already checks every coordinate against the original
        request. A skipped or deselected segment still breaks the interpolation
        domain. Keep the raw attempts intact for registration and provenance.
        """
        groups: dict[tuple[int, int, str, str], list[list[SavedSweep]]] = {}
        for item in self.sweeps:
            s = item.sweep
            key = (s.height_index, s.row_index, s.channel, s.view.view_id)
            runs = groups.setdefault(key, [])
            prev = runs[-1][-1] if runs else None
            if (
                prev is None
                or not isinstance(s, StripSegment)
                or not isinstance(prev.sweep, StripSegment)
                or s.segment_start != prev.sweep.segment_start + prev.sweep.frame_count
                or s.segment_index != prev.sweep.segment_index + 1
            ):
                runs.append([])
            elif item.dtype != prev.dtype:
                raise ValueError("Inconsistent frame type across strip segments")
            runs[-1].append(item)
        joined = []
        for runs in groups.values():
            for run in runs:
                first, last = run[0], run[-1]
                if len(run) == 1:
                    joined.append(first)
                    continue
                count = sum(item.sweep.frame_count for item in run)
                sweep = replace(
                    first.sweep,
                    frame_count=count,
                    valid_frame_stop=count,
                    fast_end_um=last.sweep.fast_end_um,
                    departure_um=last.sweep.departure_um,
                )
                joined.append(replace(first, sweep=sweep, segments=tuple(run)))
        return tuple(sorted(joined, key=lambda item: item.attempt.sweep_index))

    def provenance(self) -> dict[str, Any]:
        """Return identities and incomplete coverage without relabeling raw data."""
        return {
            "source_directory": str(self.root),
            "source_manifest_identity": self.manifest.identity_hash,
            "acquisition_id": self.manifest.acquisition_id,
            "source_complete": self.source_complete,
            "skipped_sweep_indices": list(self.skipped_sweep_indices),
            "selected_attempts": [asdict(item.attempt.stream) for item in self.sweeps],
            "pixel_integrity": self.manifest.pixel_integrity,
            "source_manifest": self.manifest.to_dict(),
        }

    def close(self) -> None:
        """Release the source only after all readers/writers have finished."""
        self._lease.close()

    # Python 3.9 has no typing.Self; avoid adding a dependency for this annotation.
    def __enter__(self) -> SavedSlab:  # noqa: PYI034
        self._lease.check()
        return self

    def __exit__(self, *_: object) -> None:
        self.close()


def _verify_attempts(
    root: Path, manifest: SlabManifest, incomplete_policy: str
) -> tuple[
    dict[int, ManifestAttempt], dict[int, tuple[FrameIntegrity, ...]], tuple[int, ...]
]:
    """Check a dataset under its reader lease or the mirror's staging lock."""
    checks: dict[int, tuple[FrameIntegrity, ...]] = {}
    accepted: dict[int, ManifestAttempt] = {}
    for attempt in manifest.attempts:
        if attempt.result is None or attempt.result.cleanup_errors:
            raise ValueError("Source has an interrupted attempt or unresolved cleanup")
        location = _attempt_path(root, attempt.relative_path)
        if attempt.execution_complete:
            if attempt.sweep_index in accepted:
                raise ValueError("Source has ambiguous complete attempts for a sweep")
            checks[attempt.sweep_index] = _verify_complete(
                location, manifest, attempt, verify_pixels=False
            )
            accepted[attempt.sweep_index] = attempt
        elif _metadata_hashes(location) != attempt.metadata_hashes:
            raise ValueError("Incomplete attempt metadata integrity hash differs")
    missing = tuple(i for i in range(len(manifest.plan.sweeps)) if i not in accepted)
    if missing and incomplete_policy == "reject":
        raise ValueError("Slab coverage is incomplete; explicit skip is required")
    if not accepted:
        raise ValueError("No complete sweeps are available for reconstruction")
    return accepted, checks, missing


def open_saved_slab(
    path: str | Path,
    *,
    incomplete_policy: str = "reject",
    max_read_bytes: int = 128 * 1024 * 1024,
    cache_bytes: int = 0,
) -> SavedSlab:
    """Verify and reserve a source before any reconstruction output is created.

    Parameters
    ----------
    path : str or pathlib.Path
        Acquisition directory or its ``slab_manifest.json`` file.
    incomplete_policy : {'reject', 'skip'}
        Default rejects incomplete slab coverage. Explicit ``skip`` exports
        complete sweeps only and retains all skipped identities in provenance.
        Unresolved cleanup, corrupt metadata or ambiguous attempts always fail.
    max_read_bytes : int
        Bound on returned pixel and validity arrays for each source region.
    cache_bytes : int
        Total decoded plane cache budget for this lease. Zero disables reuse.

    Returns
    -------
    SavedSlab
        Context manager owning a lease. Use ``with`` or call ``close``.
    """
    if incomplete_policy not in ("reject", "skip"):
        raise ValueError("Incomplete policy must be reject or skip")
    if type(max_read_bytes) is not int or max_read_bytes < 1:
        raise ValueError("Read byte limit must be a positive integer")
    if type(cache_bytes) is not int or cache_bytes < 0:
        raise ValueError("Cache byte limit must be a nonnegative integer")
    root = Path(path).expanduser().resolve()
    if root.name == "slab_manifest.json" and root.is_file():
        root = root.parent
    initial = load_slab_manifest(root)
    store = SlabManifestStore(root, initial)
    try:
        lease = _SourceLease(store, cache_bytes)
        # A cooperating writer may have finished between the first read and lock.
        manifest = load_slab_manifest(root)
        store.manifest = manifest
        accepted, checks, missing = _verify_attempts(root, manifest, incomplete_policy)
        positions = tuple(
            dict.fromkeys(sweep.position_key for sweep in manifest.plan.sweeps)
        )
        sweeps = []
        for index, attempt in sorted(accepted.items()):
            sweep = manifest.plan.sweeps[index]
            location = _attempt_path(root, attempt.relative_path)
            group = zarr.open_group(str(location), mode="r")
            pixels = group["pixels"]
            if not isinstance(pixels, zarr.Array):
                raise TypeError("Raw pixels must be a Zarr array")
            sweeps.append(
                SavedSweep(
                    sweep,
                    attempt,
                    location,
                    np.dtype(pixels.dtype),
                    positions.index(sweep.position_key),
                    manifest.plan.request.channels.index(sweep.channel),
                    max_read_bytes,
                    lease,
                    checks[index],
                )
            )
        return SavedSlab(root, manifest, tuple(sweeps), missing, lease)
    except BaseException:
        store.close()
        raise
