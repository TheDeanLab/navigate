# Copyright (c) 2021-2026 The University of Texas Southwestern Medical Center.
# All rights reserved. See LICENSE.md for license terms.

"""One-pass, bounded reconstruction from saved sweep coordinates to specimen XYZ.

Each yielded block owns its output pixels and validity mask. Raw sweeps remain
independent; this module neither blends views nor treats missing observations as
zero-valued measurements. It has no acquisition or GUI dependencies.
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from dataclasses import asdict, dataclass, replace
from itertools import product
from math import isfinite, prod
from numbers import Integral, Real
from typing import Any, Callable, Protocol, cast

import numpy as np
import numpy.typing as npt


class ReconstructionCancelled(RuntimeError):
    """Cancellation interrupted reconstruction before another block was yielded."""


def _integer(value: Any, name: str, minimum: int = 1) -> int:
    if isinstance(value, bool) or not isinstance(value, Integral) or value < minimum:
        raise ValueError(f"{name} must be an integer >= {minimum}")
    return int(value)


def _shape(value: Any, name: str) -> tuple[int, int, int]:
    try:
        items = tuple(value)
    except TypeError as exc:
        raise ValueError(f"{name} must contain three integers") from exc
    if len(items) != 3:
        raise ValueError(f"{name} must contain three integers")
    shape = tuple(_integer(item, name) for item in items)
    if any(item > 2**53 - 1 for item in shape) or prod(shape) > 2**63 - 1:
        raise ValueError(f"{name} exceeds safe index precision")
    return shape[0], shape[1], shape[2]


def _vector(
    value: Any, name: str, *, positive: bool = False
) -> tuple[float, float, float]:
    try:
        items = tuple(value)
    except TypeError as exc:
        raise ValueError(f"{name} must contain three real numbers") from exc
    if len(items) != 3 or any(
        isinstance(item, bool)
        or not isinstance(item, Real)
        or not isfinite(item)
        or (positive and item <= 0)
        for item in items
    ):
        raise ValueError(
            f"{name} must contain three finite {'positive ' if positive else ''}numbers"
        )
    return float(items[0]), float(items[1]), float(items[2])


@dataclass(frozen=True)
class CartesianGrid:
    """Output pixel centers in specimen micrometers, stored in Z/Y/X order.

    Parameters
    ----------
    origin_xyz_um : tuple of float
        Specimen XYZ coordinate of output array element ``[0, 0, 0]``.
    spacing_xyz_um : tuple of float
        Positive specimen XYZ spacing between pixel centers.
    shape_zyx : tuple of int
        Array dimensions in Z/Y/X order, independently of physical stage roles.
    """

    origin_xyz_um: tuple[float, float, float]
    spacing_xyz_um: tuple[float, float, float]
    shape_zyx: tuple[int, int, int]

    def __post_init__(self) -> None:
        origin = _vector(self.origin_xyz_um, "Grid origin")
        spacing = _vector(self.spacing_xyz_um, "Grid spacing", positive=True)
        shape = _shape(self.shape_zyx, "Grid shape")
        for start, step, count in zip(origin, spacing, reversed(shape)):
            end = start + step * (count - 1)
            if not isfinite(end) or (
                count > 1 and (start + step <= start or end - step >= end)
            ):
                raise ValueError("Grid coordinates exceed floating-point precision")
        object.__setattr__(self, "origin_xyz_um", origin)
        object.__setattr__(self, "spacing_xyz_um", spacing)
        object.__setattr__(self, "shape_zyx", shape)

    @property
    def voxel_count(self) -> int:
        """Return output size without allocating the volume."""
        return prod(self.shape_zyx)

    @property
    def affine_xyz_from_zyx(self) -> tuple[tuple[float, ...], ...]:
        """Map array Z/Y/X pixel centers to specimen XYZ micrometers."""
        x, y, z = self.origin_xyz_um
        sx, sy, sz = self.spacing_xyz_um
        return (
            (0.0, 0.0, sx, x),
            (0.0, sy, 0.0, y),
            (sz, 0.0, 0.0, z),
            (0.0, 0.0, 0.0, 1.0),
        )

    def to_dict(self) -> dict[str, Any]:
        """Return explicit coordinate/storage conventions and center locations."""
        return {
            "schema_version": 1,
            "storage_axes": "zyx",
            "coordinate_axes": "xyz",
            "units": "micrometer",
            "pixel_reference": "center",
            **asdict(self),
        }

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> CartesianGrid:
        """Read a versioned grid without guessing axis order or units."""
        fields = dict(value)
        for name, expected in (
            ("schema_version", 1),
            ("storage_axes", "zyx"),
            ("coordinate_axes", "xyz"),
            ("units", "micrometer"),
            ("pixel_reference", "center"),
        ):
            actual = fields.pop(name, None)
            if actual != expected or (
                name == "schema_version" and type(actual) is not int
            ):
                raise ValueError(f"Invalid reconstructed grid {name}")
        return cls(**fields)


@dataclass(frozen=True)
class ResamplingOptions:
    """Interpolation, bounded output blocks and owned-array workspace limits.

    The memory bound covers arrays created by this sampler and returned source
    regions. Source-library decompression caches are controlled by the reader.
    Subdivision limits each read and output block without loading a whole sweep.
    """

    interpolation: str = "linear"
    chunk_shape_zyx: tuple[int, int, int] = (16, 128, 128)
    max_working_bytes: int = 128 * 1024 * 1024
    max_output_voxels: int = 1_000_000_000

    def __post_init__(self) -> None:
        if self.interpolation not in ("linear", "nearest"):
            raise ValueError("Interpolation must be linear or nearest")
        object.__setattr__(
            self, "chunk_shape_zyx", _shape(self.chunk_shape_zyx, "Chunk shape")
        )
        for name in ("max_working_bytes", "max_output_voxels"):
            object.__setattr__(self, name, _integer(getattr(self, name), name))

    def to_dict(self) -> dict[str, Any]:
        """Return the explicit processing settings for export provenance."""
        return asdict(self)


class SweepRegionSource(Protocol):
    """A read-only raw volume exposing pixels and independent validity."""

    @property
    def shape_zyx(self) -> tuple[int, int, int]:
        """Return the raw array shape."""
        ...

    @property
    def dtype(self) -> Any:
        """Return a real-valued NumPy dtype or equivalent dtype identifier."""
        ...

    def read_region(
        self, slices_zyx: tuple[slice, slice, slice]
    ) -> tuple[npt.NDArray[Any], npt.NDArray[np.bool_]]:
        """Read exactly the requested positive-stride raw region and its mask."""
        ...


class ReconstructionTransform(Protocol):
    """Inverse mapping and retained-domain bounds supplied by calibration."""

    @property
    def shape_zyx(self) -> tuple[int, int, int]:
        ...

    @property
    def valid_bounds_zyx(self) -> tuple[tuple[float, float], ...]:
        ...

    @property
    def bounds_xyz_um(self) -> tuple[tuple[float, ...], tuple[float, ...]]:
        ...

    def inverse_points(self, points_xyz: npt.ArrayLike) -> npt.NDArray[np.float64]:
        ...


@dataclass(frozen=True)
class ReconstructedBlock:
    """Fresh output arrays for one block; the iterator never reuses their memory."""

    start_zyx: tuple[int, int, int]
    stop_zyx: tuple[int, int, int]
    pixels: npt.NDArray[Any]
    valid: npt.NDArray[np.bool_]

    @property
    def slices_zyx(self) -> tuple[slice, slice, slice]:
        """Return the block's explicit location in the output array."""
        return _slices(self.start_zyx, self.stop_zyx)


def grid_for_transform(
    transform: ReconstructionTransform,
    spacing_xyz_um: tuple[float, float, float],
    *,
    anchor_xyz_um: tuple[float, float, float] = (0.0, 0.0, 0.0),
) -> CartesianGrid:
    """Cover retained pixel centers on a shared specimen grid without resampling.

    The common anchor aligns overlapping rows and heights. Conservative border
    voxels outside a sweep's actual support receive false validity during sampling.
    """
    spacing = np.asarray(_vector(spacing_xyz_um, "Grid spacing", positive=True))
    anchor = np.asarray(_vector(anchor_xyz_um, "Grid anchor"))
    bounds = np.asarray(transform.bounds_xyz_um, dtype=np.float64)
    if (
        bounds.shape != (2, 3)
        or not np.isfinite(bounds).all()
        or np.any(bounds[1] < bounds[0])
    ):
        raise ValueError("Transform must provide ordered finite XYZ bounds")
    with np.errstate(over="ignore", invalid="ignore", divide="ignore"):
        offsets = (bounds - anchor) / spacing
    if not np.isfinite(offsets).all() or np.any(np.abs(offsets) > 2**52):
        raise ValueError("Grid bounds exceed safe coordinate precision")
    offsets = _snap_roundoff(offsets)
    low, high = np.floor(offsets[0]), np.ceil(offsets[1])
    counts = high - low + 1
    origin = anchor + low * spacing
    return CartesianGrid(
        _vector(origin, "Grid origin"),
        _vector(spacing, "Grid spacing"),
        _shape(tuple(int(value) for value in reversed(counts)), "Grid shape"),
    )


def _snap_roundoff(points: npt.NDArray[np.float64]) -> npt.NDArray[np.float64]:
    rounded = np.rint(points)
    tolerance = 64 * np.finfo(np.float64).eps * np.maximum(1.0, np.abs(points))
    return np.where(np.abs(points - rounded) <= tolerance, rounded, points)


def _cancelled(cancelled: Callable[[], bool] | None) -> None:
    if cancelled is not None and cancelled():
        raise ReconstructionCancelled("Reconstruction was cancelled")


def _slices(
    start: tuple[int, ...], stop: tuple[int, ...]
) -> tuple[slice, slice, slice]:
    return slice(start[0], stop[0]), slice(start[1], stop[1]), slice(start[2], stop[2])


def _split(start: tuple[int, ...], stop: tuple[int, ...]) -> tuple[Any, Any]:
    lengths = tuple(end - begin for begin, end in zip(start, stop))
    axis = int(np.argmax(lengths))
    if lengths[axis] == 1:
        raise ValueError("Working memory budget cannot hold one reconstructed voxel")
    middle = start[axis] + lengths[axis] // 2
    first_stop, second_start = list(stop), list(start)
    first_stop[axis] = second_start[axis] = middle
    return (start, tuple(first_stop)), (tuple(second_start), stop)


def _world_points(
    grid: CartesianGrid, start: tuple[int, ...], stop: tuple[int, ...]
) -> npt.NDArray[np.float64]:
    shape = tuple(end - begin for begin, end in zip(start, stop))
    points = np.empty((*shape, 3), dtype=np.float64)
    for index, axis in enumerate((2, 1, 0)):
        broadcast = [1, 1, 1]
        broadcast[axis] = shape[axis]
        coordinates = np.arange(start[axis], stop[axis], dtype=np.float64)
        coordinates = (
            grid.origin_xyz_um[index] + coordinates * grid.spacing_xyz_um[index]
        )
        points[..., index] = coordinates.reshape(broadcast)
    return points.reshape(-1, 3)


def _sample_region(
    pixels: npt.NDArray[Any],
    valid: npt.NDArray[np.bool_],
    coordinates: npt.NDArray[np.float64],
    interpolation: str,
) -> tuple[npt.NDArray[Any], npt.NDArray[np.bool_]]:
    if interpolation == "nearest":
        indices = np.floor(coordinates + 0.5).astype(np.int64)
        address = tuple(indices[:, axis] for axis in range(3))
        values = pixels[address]
        return values, valid[address] & np.isfinite(values)
    low = np.floor(coordinates).astype(np.int64)
    high = np.ceil(coordinates).astype(np.int64)
    fraction = coordinates - low
    result = np.zeros(len(coordinates), dtype=np.float64)
    supported = np.ones(len(coordinates), dtype=bool)
    for corner in product((0, 1), repeat=3):
        weight = np.ones(len(coordinates), dtype=np.float64)
        address = []
        for axis, upper in enumerate(corner):
            address.append(high[:, axis] if upper else low[:, axis])
            weight *= fraction[:, axis] if upper else 1 - fraction[:, axis]
        contributes = weight > 0
        values = pixels[tuple(address)]
        supported &= ~contributes | (valid[tuple(address)] & np.isfinite(values))
        # Invalid zero-weight neighbours must not contaminate an observed sample.
        finite_contributions = contributes & np.isfinite(values)
        result[finite_contributions] += (
            weight[finite_contributions] * values[finite_contributions]
        )
    with np.errstate(over="ignore", invalid="ignore"):
        output = result.astype(np.float32)
    return output, supported & np.isfinite(output)


def iter_reconstructed_blocks(
    source: SweepRegionSource,
    transform: ReconstructionTransform,
    grid: CartesianGrid,
    *,
    options: ResamplingOptions | None = None,
    cancelled: Callable[[], bool] | None = None,
    region_zyx: tuple[slice, slice, slice] | None = None,
) -> Iterator[ReconstructedBlock]:
    """Sample each output block once through the complete inverse transform.

    Parameters
    ----------
    source : SweepRegionSource
        Region reader returning raw pixels and independent validity masks. An
        optional ``max_read_bytes`` attribute limits the combined pixel and mask
        bytes returned by each raw-region read.
    transform : ReconstructionTransform
        Composed optical, motion, timing, flip and registration mapping.
    grid : CartesianGrid
        Specimen-coordinate output pixel centers and shape.
    options : ResamplingOptions, optional
        Linear interpolation emits float32 and NaN for invalid data; nearest
        preserves source dtype and uses zero for invalid data. The boolean mask
        is authoritative in both cases. No implicit saturation or view blending.
    cancelled : callable, optional
        Checked at block boundaries, before/after reads and before publication.
    region_zyx : tuple of slice, optional
        Restrict processing to a positive, unit-stride output region. Yielded
        block locations remain absolute within ``grid``.

    Raises
    ------
    ReconstructionCancelled
        Cancellation was requested. Previously yielded blocks remain valid.
    ValueError
        Geometry, reader results or bounded allocation requirements disagree.
    """
    if not isinstance(grid, CartesianGrid):
        raise TypeError("grid must be CartesianGrid")
    options = ResamplingOptions() if options is None else options
    if not isinstance(options, ResamplingOptions):
        raise TypeError("options must be ResamplingOptions")
    source_shape = _shape(source.shape_zyx, "Source shape")
    if source_shape != tuple(transform.shape_zyx):
        raise ValueError("Source shape differs from the calibrated sweep")
    dtype = np.dtype(source.dtype)
    if dtype.kind not in "uif" or dtype.itemsize > 8:
        raise ValueError("Reconstruction requires a real numeric source dtype")
    if grid.voxel_count > options.max_output_voxels:
        raise ValueError("Output grid exceeds the voxel budget")
    bounds = np.asarray(transform.valid_bounds_zyx, dtype=np.float64)
    if (
        bounds.shape != (3, 2)
        or not np.isfinite(bounds).all()
        or np.any(bounds[:, 0] < 0)
        or np.any(bounds[:, 1] >= source_shape)
        or np.any(bounds[:, 1] < bounds[:, 0])
        or not np.array_equal(bounds, np.rint(bounds))
    ):
        raise ValueError("Transform must provide retained integer pixel-center bounds")
    read_limit = getattr(source, "max_read_bytes", None)
    if read_limit is not None:
        read_limit = _integer(read_limit, "Source read budget")
    output_dtype = np.dtype("float32") if options.interpolation == "linear" else dtype
    # Conservative peak allowance for geometry, masks, interpolation neighbours,
    # temporary transform arrays and output arrays. Raw ROI bytes are added below.
    bytes_per_output = 384
    steps = options.chunk_shape_zyx
    region_start, region_stop = _region_bounds(grid, region_zyx)
    for start in product(
        *(
            range(begin, end, step)
            for begin, end, step in zip(region_start, region_stop, steps)
        )
    ):
        stop = tuple(
            min(begin + step, end)
            for begin, step, end in zip(start, steps, region_stop)
        )
        pending = [(start, stop)]
        while pending:
            _cancelled(cancelled)
            begin, end = pending.pop()
            shape = tuple(last - first for first, last in zip(begin, end))
            count = prod(shape)
            if count * bytes_per_output > options.max_working_bytes:
                first, second = _split(begin, end)
                pending.extend((second, first))
                continue
            world = _world_points(grid, begin, end)
            coordinates = np.asarray(transform.inverse_points(world), dtype=np.float64)
            if coordinates.shape != world.shape or not np.isfinite(coordinates).all():
                raise ValueError("Inverse transform returned invalid coordinates")
            coordinates = _snap_roundoff(coordinates)
            del world
            inside = np.all(
                (coordinates >= bounds[:, 0]) & (coordinates <= bounds[:, 1]), axis=1
            )
            active = coordinates[inside]
            del coordinates
            sampled = None
            if len(active):
                if options.interpolation == "nearest":
                    low = np.floor(active.min(axis=0) + 0.5).astype(np.int64)
                    high = np.floor(active.max(axis=0) + 0.5).astype(np.int64) + 1
                else:
                    low = np.floor(active.min(axis=0)).astype(np.int64)
                    high = np.ceil(active.max(axis=0)).astype(np.int64) + 1
                region_shape = tuple(int(value) for value in high - low)
                region_bytes = prod(region_shape) * (dtype.itemsize + 1)
                peak_bytes = count * bytes_per_output + region_bytes
                if peak_bytes > options.max_working_bytes or (
                    read_limit is not None and region_bytes > read_limit
                ):
                    del active, inside
                    first, second = _split(begin, end)
                    pending.extend((second, first))
                    continue
                slices = _slices(
                    tuple(int(value) for value in low),
                    tuple(int(value) for value in high),
                )
                _cancelled(cancelled)
                pixels, validity = source.read_region(slices)
                _cancelled(cancelled)
                if (
                    not isinstance(pixels, np.ndarray)
                    or pixels.shape != region_shape
                    or pixels.dtype != dtype
                    or not isinstance(validity, np.ndarray)
                    or validity.shape != region_shape
                    or validity.dtype != np.dtype(bool)
                ):
                    raise ValueError(
                        "Source reader returned the wrong shape, dtype or validity"
                    )
                sampled = _sample_region(
                    pixels, validity, active - low, options.interpolation
                )
                del pixels, validity, active
            fill = np.nan if options.interpolation == "linear" else 0
            output = np.full(count, fill, dtype=output_dtype)
            output_valid = np.zeros(count, dtype=bool)
            if sampled is not None:
                values, supported = sampled
                indices = np.flatnonzero(inside)
                accepted = indices[supported]
                output[accepted] = values[supported]
                output_valid[accepted] = True
                del values, supported
            del inside, sampled
            _cancelled(cancelled)
            yield ReconstructedBlock(
                cast(tuple[int, int, int], begin),
                cast(tuple[int, int, int], end),
                output.reshape(shape),
                output_valid.reshape(shape),
            )
            del output, output_valid


def _region_bounds(
    grid: CartesianGrid, region: tuple[slice, slice, slice] | None
) -> tuple[tuple[int, ...], tuple[int, ...]]:
    if region is None:
        return (0, 0, 0), grid.shape_zyx
    if len(region) != 3 or any(not isinstance(item, slice) for item in region):
        raise ValueError("Output region must contain three slices")
    starts, stops = [], []
    for item, count in zip(region, grid.shape_zyx):
        if item.step not in (None, 1) or isinstance(item.step, bool):
            raise ValueError("Output region must use unit strides")
        first = 0 if item.start is None else _integer(item.start, "Region start", 0)
        last = count if item.stop is None else _integer(item.stop, "Region stop")
        if first >= last or last > count:
            raise ValueError("Output region is empty or outside the grid")
        starts.append(first)
        stops.append(last)
    return tuple(starts), tuple(stops)


def reconstruct_region(
    source: SweepRegionSource,
    transform: ReconstructionTransform,
    grid: CartesianGrid,
    slices_zyx: tuple[slice, slice, slice],
    *,
    options: ResamplingOptions | None = None,
    cancelled: Callable[[], bool] | None = None,
) -> tuple[npt.NDArray[Any], npt.NDArray[np.bool_]]:
    """Return one requested output region using the same one-pass block sampler.

    The returned pixel/mask allocation is charged against ``max_working_bytes``
    before internal adaptive blocks are processed. Exporters can request bounded
    HDF5 or Zarr chunks without creating an intermediate reconstructed volume.
    """
    if not isinstance(grid, CartesianGrid):
        raise TypeError("grid must be CartesianGrid")
    options = ResamplingOptions() if options is None else options
    if not isinstance(options, ResamplingOptions):
        raise TypeError("options must be ResamplingOptions")
    begin, end = _region_bounds(grid, slices_zyx)
    shape = tuple(last - first for first, last in zip(begin, end))
    dtype = (
        np.dtype("float32")
        if options.interpolation == "linear"
        else np.dtype(source.dtype)
    )
    output_bytes = prod(shape) * (dtype.itemsize + 1)
    if output_bytes >= options.max_working_bytes:
        raise ValueError("Requested region exceeds the working memory budget")
    inner = replace(options, max_working_bytes=options.max_working_bytes - output_bytes)
    _cancelled(cancelled)
    output = np.full(
        shape, np.nan if options.interpolation == "linear" else 0, dtype=dtype
    )
    validity = np.zeros(shape, dtype=bool)
    for block in iter_reconstructed_blocks(
        source,
        transform,
        grid,
        options=inner,
        cancelled=cancelled,
        region_zyx=slices_zyx,
    ):
        relative = tuple(
            slice(first - offset, last - offset)
            for first, last, offset in zip(block.start_zyx, block.stop_zyx, begin)
        )
        output[relative] = block.pixels
        validity[relative] = block.valid
        del block
    return output, validity
