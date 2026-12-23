# Copyright (c) 2021-2026 The University of Texas Southwestern Medical Center.
# All rights reserved. See LICENSE.md for license terms.

"""Pure, conservative planning for continuous slab acquisition.

All distances are micrometers in the calibrated specimen coordinate system,
except stage targets, which are absolute device coordinates in micrometers.
No device or configuration is read or changed here. A plan is a deeply immutable
snapshot, containing one record per sweep rather than one record per frame.

Coverage is constructive: enclose the requested specimen box in the calibrated
stage basis, tile it with rectangles inscribed in every selected view's usable
projection, and extend each sweep to contain all eight corners of its assigned
cell. This can overscan an oblique target, but cannot mistake bounding-box
overlap for actual coverage. Selected views must have a common usable projected
field at the stage references. Simultaneous views and hardware timing are not
inferred.
"""

from __future__ import annotations

from collections.abc import Mapping
from copy import deepcopy
from dataclasses import dataclass, replace
from itertools import groupby, product
from math import ceil, floor, hypot, isclose, isfinite
from numbers import Real
from typing import TYPE_CHECKING, Any, ClassVar

import numpy as np

from navigate.tools.slab_calibration import SlabCalibration, ViewCalibration

if TYPE_CHECKING:
    from navigate.tools.slab_reconstruction import SweepTiming

Vector3 = tuple[float, float, float]
_TOL = 1e-8


class SlabGeometryError(ValueError):
    """A rejected geometry request with read-only diagnostic context.

    Parameters
    ----------
    message : str
        Actionable human-readable error, compatible with existing ValueError
        handlers and error-message prefixes.
    diagnostics : dict, optional
        JSON-compatible sampling and coverage details. The supplied object is
        copied so an exception does not retain mutable caller settings.
    """

    def __init__(self, message: str, diagnostics: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.diagnostics = deepcopy(diagnostics) if diagnostics is not None else {}

    def __reduce__(self) -> tuple[Any, tuple[str, dict[str, Any]]]:
        """Preserve details through the model's multiprocessing exception pipe."""
        return type(self), (str(self), self.diagnostics)


def _vector(values: tuple[float, ...], name: str) -> Vector3:
    if isinstance(values, (str, bytes)):
        raise ValueError(f"{name} must be a numeric sequence")  # noqa: TRY004
    values = tuple(float(v) for v in values)
    if len(values) != 3 or not all(isfinite(v) for v in values):
        raise ValueError(f"{name} must contain three finite numbers")
    return values[0], values[1], values[2]


def _integer(value: int, name: str, minimum: int = 0) -> None:
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        raise ValueError(f"{name} must be an integer >= {minimum}")


def _ceil_intervals(value: float) -> int:
    """Avoid an extra interval caused only by floating-point roundoff."""
    if not isfinite(value) or value < 0:
        raise ValueError("Interval count must be finite and nonnegative")
    if value == 0:
        return 0
    nearest = round(value)
    if isclose(value, nearest, rel_tol=0, abs_tol=1e-9):
        return max(1, nearest)
    return ceil(value)


@dataclass(frozen=True)
class Bounds3D:
    """Closed, positive-volume bounds in a specified coordinate system.

    Parameters
    ----------
    lower, upper : tuple of float
        Three finite coordinates. Request bounds use specimen coordinates;
        ``coverage_bounds`` and ``role_bounds`` use fast/slow/height coordinates
        relative to ``SlabPlan.role_origin_um`` in specimen space. Stage targets
        add the respective axis's calibrated reference position.
    """

    lower: Vector3
    upper: Vector3

    def __post_init__(self) -> None:
        object.__setattr__(self, "lower", _vector(self.lower, "lower bounds"))
        object.__setattr__(self, "upper", _vector(self.upper, "upper bounds"))
        if any(b <= a for a, b in zip(self.lower, self.upper)):
            raise ValueError("Bounds must have positive extent on every axis")

    @property
    def corners(self) -> tuple[Vector3, ...]:
        """Return all eight vertices, without mutable arrays."""
        return tuple((x, y, z) for x, y, z in product(*zip(self.lower, self.upper)))


@dataclass(frozen=True)
class SlabRequest:
    """User intent independent of devices and GUI state.

    Parameters
    ----------
    bounds : Bounds3D
        Requested specimen volume, not stage-coordinate bounds.
    spacing_um : float
        Maximum desired mechanical or detection-plane-normal pitch. Encoder
        spacing is rounded down to a whole divider, never deliberately coarser.
    frame_rate_hz : float
        Requested rate, assumed qualified by the caller. This phase does not
        establish camera readiness, motion fidelity, or DAQ feasibility.
    spacing_mode : {'normal', 'mechanical'}
        Coordinate in which ``spacing_um`` is specified.
    spacing_view : str, optional
        Reference view for normal pitch. Required for multiple selected views
        in normal mode; actual normal pitch is reported for every view.
    timing_mode : {'encoder', 'cyclic'}
        Encoder mode quantizes spacing; cyclic mode retains the requested pitch.
    view_ids, channels : tuple of str
        Ordered, unique selections. Empty views select all calibrated views.
        Each view/channel owns a sweep even when sharing motion.
    slow_overlap, height_overlap : float
        Minimum overlap fractions of the guaranteed usable rectangle, [0, 1).
    height_positions_um : tuple of float
        Explicit absolute physical heights, in acquisition order. Empty means
        automatic coverage. ``height_positions`` builds an inclusive range.
    focus_positions_um : tuple of float
        Empty uses the focus reference; one value applies to all heights;
        otherwise supply one absolute focus target per height. Focus is not
        interpreted as specimen translation.
    direction : {-1, 1}
        Initial fast direction. Unidirectional traversal retains this direction
        for every sweep; serpentine traversal alternates by spatial row index.
    traversal : {'unidirectional', 'serpentine'}
        Serpentine rows reverse the rounded positive sampling lattice as
        required. Encoder-relative timing can shift its endpoints with direction.
        Direction resets at every height/view/channel series.
        This describes requested geometry, not physical reverse-scan qualification.
    sweep_order : {'channel_view_row', 'view_channel_row', 'row_channel_view'}
        Acquisition order inside each height. View and channel selections keep
        their declared order. Every entry remains a separate sweep; simultaneous
        cameras require a separately validated execution group.
    view_groups : tuple of tuple of str
        Explicit shared trajectories, each containing at least two selected
        view IDs. Every grouped view receives a shared, covering fast trajectory;
        ungrouped views remain individual sweeps. Group membership never implies
        camera readiness, compatible illumination or qualified hardware timing.
    overscan_um : float
        Extra fast travel before and after acquired frames. The caller must
        determine adequate acceleration/settling distance for its hardware.
    padding_frames : int
        Extra acquired planes at each end, excluded from the coverage claim.
    segment_frames : int, optional
        Maximum encoder samples per continuous paired line. Longer lines
        are divided into separately armed groups on the original lattice.
    max_sweeps : int
        Allocation guard; reject larger plans before materializing their sweeps.
    """

    bounds: Bounds3D
    spacing_um: float
    frame_rate_hz: float
    spacing_mode: str = "normal"
    spacing_view: str | None = None
    timing_mode: str = "encoder"
    view_ids: tuple[str, ...] = ()
    channels: tuple[str, ...] = ("channel_1",)
    slow_overlap: float = 0.1
    height_overlap: float = 0.1
    height_positions_um: tuple[float, ...] = ()
    focus_positions_um: tuple[float, ...] = ()
    direction: int = 1
    overscan_um: float = 0.0
    padding_frames: int = 0
    max_sweeps: int = 100000
    traversal: str = "unidirectional"
    sweep_order: str = "channel_view_row"
    view_groups: tuple[tuple[str, ...], ...] = ()
    segment_frames: int | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.bounds, Bounds3D):
            raise ValueError("bounds must be Bounds3D")  # noqa: TRY004
        for name in ("spacing_um", "frame_rate_hz", "overscan_um"):
            raw = getattr(self, name)
            if isinstance(raw, bool) or not isinstance(raw, Real):
                raise ValueError(f"{name} must be a real number")  # noqa: TRY004
            value = float(raw)
            if (
                not isfinite(value)
                or value < 0
                or (name != "overscan_um" and not value)
            ):
                requirement = "nonnegative" if name == "overscan_um" else "positive"
                raise ValueError(f"{name} must be finite and {requirement}")
            object.__setattr__(self, name, value)
        for name in ("slow_overlap", "height_overlap"):
            value = float(getattr(self, name))
            if not isfinite(value) or not 0 <= value < 1:
                raise ValueError(f"{name} must be in [0, 1)")
            object.__setattr__(self, name, value)
        for name in ("view_ids", "channels"):
            if isinstance(getattr(self, name), (str, bytes)):
                raise ValueError(f"{name} must be a sequence of names")  # noqa: TRY004
            values = tuple(getattr(self, name))
            if any(not isinstance(v, str) or not v.strip() for v in values) or len(
                set(values)
            ) != len(values):
                raise ValueError(f"{name} must contain unique nonempty names")
            object.__setattr__(self, name, values)
        if not self.channels:
            raise ValueError("At least one channel must be selected")
        for name in ("height_positions_um", "focus_positions_um"):
            if isinstance(getattr(self, name), (str, bytes)):
                raise ValueError(f"{name} must be a numeric sequence")  # noqa: TRY004
            values = tuple(float(v) for v in getattr(self, name))
            if not all(isfinite(v) for v in values):
                raise ValueError(f"{name} must be finite")
            object.__setattr__(self, name, values)
        if len(set(self.height_positions_um)) != len(self.height_positions_um):
            raise ValueError("Explicit heights must be unique")
        if self.spacing_mode not in ("normal", "mechanical"):
            raise ValueError("Unknown spacing_mode")
        if self.spacing_view is not None and (
            not isinstance(self.spacing_view, str) or not self.spacing_view.strip()
        ):
            raise ValueError("spacing_view must be a nonempty view identifier")
        if self.timing_mode not in ("encoder", "cyclic"):
            raise ValueError("Unknown timing_mode")
        if isinstance(self.direction, bool) or self.direction not in (-1, 1):
            raise ValueError("direction must be -1 or 1")
        if self.traversal not in ("unidirectional", "serpentine"):
            raise ValueError("Unknown traversal")
        if self.sweep_order not in (
            "channel_view_row",
            "view_channel_row",
            "row_channel_view",
        ):
            raise ValueError("Unknown sweep_order")
        if isinstance(self.view_groups, (str, bytes)):
            raise TypeError("view_groups must contain groups of view identifiers")
        groups = []
        grouped_views: set[str] = set()
        for raw_group in self.view_groups:
            if isinstance(raw_group, (str, bytes)):
                raise TypeError("Each view group must be a sequence of identifiers")
            group = tuple(raw_group)
            if len(group) < 2 or any(
                not isinstance(value, str) or not value.strip() for value in group
            ):
                raise ValueError(
                    "Each view group requires at least two view identifiers"
                )
            if len(set(group)) != len(group) or grouped_views.intersection(group):
                raise ValueError("A view cannot appear in multiple groups or repeat")
            if self.view_ids and not set(group).issubset(self.view_ids):
                raise ValueError("View groups may contain only selected views")
            groups.append(group)
            grouped_views.update(group)
        object.__setattr__(self, "view_groups", tuple(groups))
        _integer(self.padding_frames, "padding_frames")
        _integer(self.max_sweeps, "max_sweeps", 1)
        if self.segment_frames is not None:
            _integer(self.segment_frames, "segment_frames", 2)


@dataclass(frozen=True)
class SamplingPlan:
    """Realized sampling shared by every sweep of a slab.

    Normal pitches are keyed by view ID. Speed is a positive mechanical speed;
    direction is recorded separately on each sweep. A missing encoder divider
    denotes cyclic sampling, whose positions are planned rather than measured.
    """

    mechanical_spacing_um: float
    normal_spacings_um: tuple[tuple[str, float], ...]
    frame_rate_hz: float
    speed_um_s: float
    encoder_divider: int | None


@dataclass(frozen=True)
class SweepFootprint:
    """Usable swept parallelepiped, expressed directly in specimen coordinates."""

    origin_um: Vector3
    fast_direction: Vector3
    distance_um: float
    column_direction: Vector3
    row_direction: Vector3
    half_width_um: float
    half_height_um: float

    @property
    def corners(self) -> tuple[Vector3, ...]:
        """Return vertices of the actual footprint, not its bounding box."""
        basis = np.column_stack(
            (self.fast_direction, self.column_direction, self.row_direction)
        )
        return tuple(
            tuple(np.asarray(self.origin_um) + basis @ np.asarray(point))
            for point in product(
                (0, self.distance_um),
                (-self.half_width_um, self.half_width_um),
                (-self.half_height_um, self.half_height_um),
            )
        )

    def contains(self, point: Vector3, *, tolerance_um: float = _TOL) -> bool:
        """Test all three oblique coordinates against usable sweep boundaries.

        Parameters
        ----------
        point : tuple of float
            Specimen coordinates to test.
        tolerance_um : float, optional
            Nonnegative numerical boundary tolerance, in micrometers.
        """
        if not isfinite(tolerance_um) or tolerance_um < 0:
            raise ValueError("tolerance_um must be finite and nonnegative")
        basis = np.column_stack(
            (self.fast_direction, self.column_direction, self.row_direction)
        )
        s, u, r = np.linalg.solve(
            basis, np.asarray(_vector(point, "point")) - self.origin_um
        )
        return bool(
            -tolerance_um <= s <= self.distance_um + tolerance_um
            and abs(u) <= self.half_width_um + tolerance_um
            and abs(r) <= self.half_height_um + tolerance_um
        )


@dataclass(frozen=True)
class SweepPlan:
    """One view/channel sweep with explicit destinations.

    ``fast_start_um`` and ``fast_end_um`` are the first and last acquired plane
    encoder positions, inclusive. ``valid_frame_stop`` is exclusive. The stage
    limit checks on ``approach_um`` and ``departure_um`` include overscan and any
    integration tail. ``coverage_bounds`` is the assigned cell in stage-role space.
    """

    sweep_id: int
    height_index: int
    row_index: int
    view: ViewCalibration
    channel: str
    height_um: float
    slow_um: float
    focus_um: float | None
    fast_start_um: float
    fast_end_um: float
    frame_count: int
    signed_step_um: float
    speed_um_s: float
    approach_um: float
    departure_um: float
    valid_frame_start: int
    valid_frame_stop: int
    coverage_bounds: Bounds3D
    origin_um: Vector3
    fast_direction: Vector3

    # Class variables keep unsegmented sweep files and hashes byte compatible.
    segment_index: ClassVar[int] = 0

    @property
    def position_key(self) -> tuple[int, int, int]:
        """Return the spatial destination shared by the two camera views."""
        return self.height_index, self.row_index, self.segment_index

    def frame_position(self, index: int) -> float:
        """Return an absolute fast-axis target for a valid acquisition index."""
        _integer(index, "frame index")
        if index >= self.frame_count:
            raise IndexError("Frame index outside sweep")
        return self.fast_start_um + index * self.signed_step_um

    def image_center(self, index: int) -> Vector3:
        """Return the planned image center; row-timing correction is deferred."""
        _ = self.frame_position(index)
        return tuple(
            np.asarray(self.origin_um)
            + np.asarray(self.fast_direction) * (index * abs(self.signed_step_um))
        )

    def image_point(self, index: int, row: float, column: float) -> Vector3:
        """Map a native sensor pixel center to planned specimen coordinates.

        Parameters
        ----------
        index : int
            Acquired frame ordinal.
        row, column : float
            Zero-based native image coordinates, including subpixel locations.
            Integer pixel centers run from 0 to shape - 1. Pixel-cell edges
            therefore lie at -0.5 and shape - 0.5.
        """
        if not all(isfinite(v) for v in (row, column)):
            raise ValueError("Pixel coordinates must be finite")
        rows, columns = self.view.shape
        return tuple(
            np.asarray(self.image_center(index))
            + np.asarray(self.view.column_vector_um) * (column - (columns - 1) / 2)
            + np.asarray(self.view.row_vector_um) * (row - (rows - 1) / 2)
        )

    @property
    def footprint(self) -> SweepFootprint:
        """Return the optical footprint at encoder times, before timing offsets."""
        return SweepFootprint(
            self.image_center(self.valid_frame_start),
            self.fast_direction,
            (self.valid_frame_stop - self.valid_frame_start - 1)
            * abs(self.signed_step_um),
            self.view.column_direction,
            self.view.row_direction,
            self.view.usable_half_width_um,
            self.view.usable_half_height_um,
        )


@dataclass(frozen=True)
class StripSegment(SweepPlan):
    """Part of a line. Only the union covers the parent's coverage_bounds."""

    segment_index: int = 0
    segment_start: int = 0
    segment_count: int = 1


def _partition_lines(sweeps: list[SweepPlan], request: SlabRequest) -> list[SweepPlan]:
    """Split aligned lines after timing expansion, preserving both signed lattices."""
    limit = request.segment_frames
    if limit is None or max(s.frame_count for s in sweeps) <= limit:
        return sweeps
    views = {s.view.view_id for s in sweeps}
    solo = not request.view_groups and len(views) == 1
    if (
        request.traversal != "unidirectional"
        or request.sweep_order != "channel_view_row"
        or (
            not solo
            and (
                len(request.view_groups) != 1
                or len(request.view_groups[0]) != 2
                or set(request.view_groups[0]) != views
            )
        )
        or request.padding_frames
    ):
        raise ValueError(
            "Segmented scans require one or two paired views, no padding and one direction in channel/view/row order"
        )
    # Preserve view-major storage within each segment. Rows with matching
    # geometry stay consecutive so the native compiler can batch them.
    count = max((s.frame_count + limit - 1) // limit for s in sweeps)
    if count * len(sweeps) > request.max_sweeps:
        raise ValueError("Segmented slab exceeds max_sweeps")
    if min(s.frame_count for s in sweeps) < 2 * count:
        raise ValueError("Each strip segment must contain at least two frames")
    result = []
    for _, lines in groupby(sweeps, key=lambda s: (s.height_index, s.channel)):
        series = tuple(lines)
        for segment in range(count):
            for s in series:
                start = s.frame_count * segment // count
                stop = s.frame_count * (segment + 1) // count
                first, last = s.frame_position(start), s.frame_position(stop - 1)
                result.append(
                    StripSegment(
                        **{
                            **vars(s),
                            "sweep_id": len(result),
                            "segment_index": segment,
                            "segment_count": count,
                            "segment_start": start,
                            "fast_start_um": first,
                            "fast_end_um": last,
                            "approach_um": first + (s.approach_um - s.fast_start_um),
                            "departure_um": last + (s.departure_um - s.fast_end_um),
                            "origin_um": s.image_center(start),
                            "frame_count": stop - start,
                            "valid_frame_stop": stop - start,
                        }
                    )
                )
    return result


@dataclass(frozen=True)
class SlabPlan:
    """Frozen geometry, schedule, and lower-bound acquisition estimates.

    ``imaging_seconds`` counts one frame period per trigger of each execution
    group, including padding. Interleaved cameras share that period.
    It excludes acceleration, dark returns, slow/height/focus moves,
    channel changes, draining and saving. ``total_bytes`` is uncompressed pixel
    payload only, not a storage-throughput qualification or file-size promise.

    ``view_timings`` binds exact encoder-relative sampling to the selected view
    IDs in selection order. An empty tuple retains legacy untimed planning.
    """

    calibration: SlabCalibration
    request: SlabRequest
    sampling: SamplingPlan
    sweeps: tuple[SweepPlan, ...]
    role_bounds: Bounds3D
    role_origin_um: Vector3
    usable_width_um: float
    usable_height_um: float
    slow_positions_um: tuple[float, ...]
    height_positions_um: tuple[float, ...]
    view_timings: tuple[tuple[str, SweepTiming], ...] = ()

    @property
    def total_frames(self) -> int:
        """Return all acquired images, including padding and every view/channel."""
        return sum(s.frame_count for s in self.sweeps)

    @property
    def total_bytes(self) -> int:
        """Return uncompressed full-image pixel payload."""
        return sum(
            s.frame_count * s.view.shape[0] * s.view.shape[1] * s.view.bytes_per_pixel
            for s in self.sweeps
        )

    @property
    def imaging_seconds(self) -> float:
        """Return frame-period time only; other acquisition overhead is excluded."""
        launches = (
            sum(self.sweeps[group[0]].frame_count for group in plan_sweep_groups(self))
            if self.request.view_groups
            else self.total_frames
        )
        return launches / self.sampling.frame_rate_hz


def reverse_sweep(sweep: SweepPlan) -> SweepPlan:
    """Reverse acquisition order without changing the encoder lattice.

    This acts on encoder positions only. To reverse a timed plan, use
    ``plan_slab`` with the opposite direction to recompute exposure coverage
    and the corresponding integration tail.

    Parameters
    ----------
    sweep : SweepPlan
        An already rounded, limit-checked sweep. The original sweep is unchanged.

    Returns
    -------
    SweepPlan
        The same image-center lattice, covered cell and identities in reverse
        order. Approach/departure and retained half-open frame bounds are reversed
        together, so padding is never silently promoted to valid image data.
    """
    if not isinstance(sweep, SweepPlan):
        raise TypeError("Expected SweepPlan")
    return replace(
        sweep,
        fast_start_um=sweep.fast_end_um,
        fast_end_um=sweep.fast_start_um,
        signed_step_um=-sweep.signed_step_um,
        approach_um=sweep.departure_um,
        departure_um=sweep.approach_um,
        valid_frame_start=sweep.frame_count - sweep.valid_frame_stop,
        valid_frame_stop=sweep.frame_count - sweep.valid_frame_start,
        origin_um=sweep.image_center(sweep.frame_count - 1),
        fast_direction=tuple(-value for value in sweep.fast_direction),
    )


def _grouped_sweep_indices(
    sweeps: tuple[SweepPlan, ...], view_groups: tuple[tuple[str, ...], ...]
) -> tuple[tuple[int, ...], ...]:
    lookup = {
        (s.position_key, s.channel, s.view.view_id): index
        for index, s in enumerate(sweeps)
    }
    if len(lookup) != len(sweeps):
        raise ValueError("A sweep schedule contains duplicate spatial/view identities")
    selected_groups = {view: group for group in view_groups for view in group}
    consumed: set[int] = set()
    result = []
    for index, sweep in enumerate(sweeps):
        if index in consumed:
            continue
        group = selected_groups.get(sweep.view.view_id, (sweep.view.view_id,))
        try:
            indices = tuple(
                lookup[(sweep.position_key, sweep.channel, view)] for view in group
            )
        except KeyError as error:
            raise ValueError(
                "A planned simultaneous group is missing a view"
            ) from error
        consumed.update(indices)
        result.append(indices)
    return tuple(result)


def plan_sweep_groups(plan: SlabPlan) -> tuple[tuple[int, ...], ...]:
    """Return deterministic execution groups referencing every planned sweep once.

    Parameters
    ----------
    plan : SlabPlan
        A slab with explicit requested view groups. A group contains one channel,
        spatial row and height; each view still owns its own image destination.

    Returns
    -------
    tuple of tuple of int
        Indices into ``plan.sweeps``. Groups follow the first encountered member
        in the requested sweep order, and members retain explicit ``view_groups``
        order. Unselected grouping is never inferred from similar geometries.
    """
    if not isinstance(plan, SlabPlan):
        raise TypeError("Expected SlabPlan")
    return _grouped_sweep_indices(plan.sweeps, plan.request.view_groups)


def height_positions(
    start: float, end: float, step: float, *, max_positions: int = 100000
) -> tuple[float, ...]:
    """Expand absolute height bounds in either direction, including both ends.

    Parameters
    ----------
    start, end : float
        First and last requested physical stage heights in micrometers.
    step : float
        Positive maximum step. The final interval may be shorter to include
        ``end`` exactly. Identical bounds request one height.
    max_positions : int, optional
        Allocation guard applied before building a tuple.
    """
    if not all(isfinite(v) for v in (start, end, step)) or step <= 0:
        raise ValueError("Height bounds must be finite and step positive")
    _integer(max_positions, "max_positions", 1)
    intervals = _ceil_intervals(abs(end - start) / step)
    if intervals + 1 > max_positions:
        raise ValueError("Height range exceeds max_positions")
    sign = 1 if end >= start else -1
    return tuple(start + sign * i * step for i in range(intervals)) + (float(end),)


def _tile_centers(
    lower: float, upper: float, width: float, overlap: float, maximum: int
) -> tuple[float, ...]:
    if upper - lower <= width:
        return ((lower + upper) / 2,)
    intervals = _ceil_intervals((upper - lower - width) / (width * (1 - overlap)))
    if intervals + 1 > maximum:
        raise ValueError("Coverage exceeds max_sweeps")
    first, last = lower + width / 2, upper - width / 2
    return tuple(first + i * (last - first) / intervals for i in range(intervals + 1))


def _clip_polygon(
    polygon: list[tuple[float, float]], normal: tuple[float, float], limit: float
) -> list[tuple[float, float]]:
    """Intersect a convex polygon with normal dot point <= limit."""
    if not polygon:
        return []
    result = []
    previous = polygon[-1]
    previous_distance = limit - normal[0] * previous[0] - normal[1] * previous[1]
    for current in polygon:
        distance = limit - normal[0] * current[0] - normal[1] * current[1]
        if (distance >= 0) != (previous_distance >= 0):
            fraction = previous_distance / (previous_distance - distance)
            result.append(
                tuple(a + fraction * (b - a) for a, b in zip(previous, current))
            )
        if distance >= 0:
            result.append(current)
        previous, previous_distance = current, distance
    return [(float(x), float(y)) for x, y in result]


def _usable_rectangle(
    calibration: SlabCalibration, views: tuple[ViewCalibration, ...]
) -> tuple[float, float, Vector3]:
    """Inscribe a rectangle in the intersection of projected usable fields.

    Clip the first projected camera parallelogram by every view's true edge
    half-planes. A convex average of its surviving vertices supplies an interior
    anchor, independent of the arbitrary specimen-coordinate origin. The final
    rectangle is conservative, not necessarily the maximum-area rectangle.
    """
    basis = np.asarray(calibration.stage_basis)
    first = next(iter(views))
    reference = np.asarray(first.center_um)
    edges = np.linalg.solve(
        basis, np.column_stack((first.column_direction, first.row_direction))
    )
    polygon = []
    for u, r in ((-1, -1), (1, -1), (1, 1), (-1, 1)):
        vertex = edges @ np.asarray(
            (u * first.usable_half_width_um, r * first.usable_half_height_um)
        )
        polygon.append((float(vertex[1]), float(vertex[2])))
    # Each row describes abs(a * slow + b * height + offset) <= extent.
    fields: list[tuple[float, float, float, float]] = []
    for view in views:
        inverse = np.linalg.inv(
            np.column_stack((basis[:, 0], view.column_direction, view.row_direction))
        )
        projected = inverse @ basis
        offset = inverse @ (reference - view.center_um)
        for i, extent in (
            (1, view.usable_half_width_um),
            (2, view.usable_half_height_um),
        ):
            a, b, c = float(projected[i, 1]), float(projected[i, 2]), float(offset[i])
            fields.append((a, b, c, extent))
            for sign in (-1, 1):
                polygon = _clip_polygon(
                    polygon, (sign * a, sign * b), extent - sign * c
                )
    if not polygon:
        raise ValueError("Selected views have no common usable projected field")
    slow_center = sum(point[0] for point in polygon) / len(polygon)
    height_center = sum(point[1] for point in polygon) / len(polygon)
    constraints: list[tuple[float, float]] = []
    for a, b, c, extent in fields:
        available = extent - abs(a * slow_center + b * height_center + c)
        if available <= _TOL:
            raise ValueError("Selected views have no common usable projected area")
        constraints.append((abs(a) / available, abs(b) / available))
    slow_half = 1 / max(c[0] for c in constraints)
    height_half = 1 / max(c[1] for c in constraints)
    scale = max(a * slow_half + b * height_half for a, b in constraints)
    origin = reference + basis @ np.asarray((0, slow_center, height_center))
    return 2 * slow_half / scale, 2 * height_half / scale, tuple(origin)


def _sampling(
    calibration: SlabCalibration,
    request: SlabRequest,
    views: tuple[ViewCalibration, ...],
) -> SamplingPlan:
    if not views:
        raise ValueError("At least one calibrated view must be selected")
    fast = calibration.axis(calibration.roles.fast).direction
    projections = tuple(
        (view.view_id, abs(float(np.dot(fast, view.normal)))) for view in views
    )
    if any(value <= _TOL for _, value in projections):
        raise ValueError(
            "Fast motion is tangent or too nearly tangent to a selected detection plane"
        )
    if request.spacing_view is not None and request.spacing_view not in dict(
        projections
    ):
        raise ValueError("spacing_view must be a selected view")
    spacing = request.spacing_um
    if request.spacing_mode == "normal":
        if len(views) > 1 and request.spacing_view is None:
            raise ValueError("Normal spacing with multiple views requires spacing_view")
        reference_view = request.spacing_view or next(iter(projections))[0]
        normal_by_view = dict(projections)
        spacing /= normal_by_view[reference_view]
    divider = None
    if request.timing_mode == "encoder":
        quantum = calibration.encoder_step_um
        if quantum is None:
            raise ValueError("Encoder timing requires calibrated encoder_step_um")
        ratio = spacing / quantum
        if not isfinite(ratio):
            raise ValueError("Requested spacing is outside encoder divider limits")
        divider = (
            round(ratio)
            if isclose(ratio, round(ratio), rel_tol=0, abs_tol=1e-9)
            else floor(ratio)
        )
        if (
            not calibration.encoder_divider_limits[0]
            <= divider
            <= calibration.encoder_divider_limits[1]
        ):
            raise ValueError("Requested spacing is outside encoder divider limits")
        spacing = divider * quantum
    speed = spacing * request.frame_rate_hz
    if not isfinite(speed) or speed <= 0 or not isfinite(spacing) or spacing <= 0:
        raise ValueError("Realized sampling must be finite and positive")
    return SamplingPlan(
        spacing,
        tuple((name, value * spacing) for name, value in projections),
        request.frame_rate_hz,
        speed,
        divider,
    )


def _selected_views(
    calibration: SlabCalibration, request: SlabRequest
) -> tuple[ViewCalibration, ...]:
    try:
        views = (
            tuple(calibration.view(name) for name in request.view_ids)
            if request.view_ids
            else calibration.views
        )
    except KeyError as error:
        raise ValueError(f"Selected view is not calibrated: {error.args[0]}") from error
    grouped_views = {view for group in request.view_groups for view in group}
    if not grouped_views.issubset(view.view_id for view in views):
        raise ValueError("View groups may contain only selected calibrated views")
    return views


def resolve_sampling(
    calibration: SlabCalibration, request: SlabRequest
) -> SamplingPlan:
    """Resolve encoder quantization, per-view normal pitches and scan speed.

    This lets the timing compiler bind the realized mechanical pitch before
    the planner calculates camera-specific trajectory extents.
    """
    return _sampling(calibration, request, _selected_views(calibration, request))


def _direction(request: SlabRequest, row: int) -> int:
    if request.traversal == "serpentine" and row % 2:
        return -request.direction
    return request.direction


def _exposure_tails(
    timings: Mapping[str, SweepTiming],
    views: tuple[ViewCalibration, ...],
    request: SlabRequest,
    sampling: SamplingPlan,
) -> dict[str, float]:
    """Reserve shared motion through the last sensor row's full integration."""
    from navigate.tools.slab_reconstruction import SweepTiming

    if not isinstance(timings, Mapping) or set(timings) != {v.view_id for v in views}:
        raise ValueError("Timing must identify every selected view exactly once")
    period_ns = 1e9 / sampling.frame_rate_hz
    if not isfinite(period_ns) or period_ns < 1:
        raise ValueError("Encoder period must be finite and at least 1 ns")
    tails = {}
    for view in views:
        timing = timings[view.view_id]
        if (
            not isinstance(timing, SweepTiming)
            or timing.row_model == "linearized_grouped"
        ):
            raise ValueError("Acquisition requires exact sensor timing for each view")
        end_ns = timing.exposure_end_ns(view.shape[0])
        if end_ns > round(period_ns):
            raise ValueError(
                f"{view.view_id} exposure extends beyond the encoder period"
            )
        tails[view.view_id] = end_ns * 1e-9 * sampling.speed_um_s
    for group in request.view_groups:
        tail = max(tails[name] for name in group)
        for name in group:
            tails[name] = tail
    return tails


def _timed_interval(
    local: np.ndarray,
    view: ViewCalibration,
    timing: SweepTiming,
    signed_speed: float,
) -> tuple[float, float]:
    """Invert motion at each corner to bound the required encoder interval.

    Motion parallel to the fast axis never changes the solved camera row or
    column. For affine timing the extrema occur at cell corners. For grouped
    readout, enclose the full piecewise-linear interior by the centered affine
    approximation plus its worst-case error on both sides.
    """
    rows = view.shape[0]
    native_rows = local[:, 2] / hypot(*view.row_vector_um) + (rows - 1) / 2
    offsets = timing.linearized().offsets_ns(native_rows, rows)
    required = local[:, 0] - signed_speed * 1e-9 * offsets
    margin = abs(signed_speed) * 1e-9 * timing.linearization_error_ns
    return float(required.min()) - margin, float(required.max()) + margin


def _covers_cell(
    sweep: SweepPlan, corners: np.ndarray, timing: SweepTiming | None
) -> bool:
    """Verify actual retained support after direction and lattice rounding."""
    if timing is None:
        return all(sweep.footprint.contains(tuple(point)) for point in corners)
    from navigate.tools.slab_reconstruction import (
        ReconstructionCalibration,
        SweepTransform,
    )

    transform = SweepTransform(sweep, ReconstructionCalibration(timing))
    indices = transform.inverse_points(corners)
    # Coverage includes the support of every retained sensor pixel. Along
    # the encoder axis it stops at the first and last retained plane centers.
    lower = np.asarray(transform.valid_start_zyx) - (0, 0.5, 0.5)
    upper = np.asarray(transform.valid_stop_zyx) - (1, 0.5, 0.5)
    return bool(np.all((indices >= lower - _TOL) & (indices <= upper + _TOL)))


def _check_axis(
    calibration: SlabCalibration, name: str, values: tuple[float, ...]
) -> None:
    lower, upper = calibration.axis(name).limits_um
    if any(not isfinite(v) or v < lower or v > upper for v in values):
        raise ValueError(f"Planned target exceeds {name} stage limits")


def _align_view_groups(
    sweeps: list[SweepPlan],
    calibration: SlabCalibration,
    request: SlabRequest,
    sampling: SamplingPlan,
    timed_ends: dict[int, float],
) -> list[SweepPlan]:
    """Expand explicit shared views to one covering positive fast lattice."""
    result = sweeps.copy()
    for indices in _grouped_sweep_indices(tuple(sweeps), request.view_groups):
        if len(indices) == 1:
            continue
        members = tuple(sweeps[index] for index in indices)
        start = min(sweep.fast_start_um for sweep in members)
        # Union timed intervals before rounding. A phase shift of a fraction
        # of a pixel must not incur an extra end frame for every member.
        upper = max(timed_ends.get(i, sweeps[i].fast_end_um) for i in indices)
        step = sampling.mechanical_spacing_um
        count = _ceil_intervals((upper - start) / step) + 1
        end = start + (count - 1) * step
        approach, departure = start - request.overscan_um, end + request.overscan_um
        _check_axis(
            calibration, calibration.roles.fast, (start, end, approach, departure)
        )
        for index, sweep in zip(indices, members):
            origin = tuple(
                value + direction * (start - sweep.fast_start_um)
                for value, direction in zip(sweep.origin_um, sweep.fast_direction)
            )
            result[index] = replace(
                sweep,
                fast_start_um=start,
                fast_end_um=end,
                frame_count=count,
                signed_step_um=step,
                approach_um=approach,
                departure_um=departure,
                valid_frame_stop=count - request.padding_frames,
                origin_um=origin,
            )
    return result


def plan_slab(
    calibration: SlabCalibration,
    request: SlabRequest,
    *,
    view_timings: Mapping[str, SweepTiming] | None = None,
) -> SlabPlan:
    """Freeze a complete conservative slab plan, or reject invalid coverage.

    Parameters
    ----------
    calibration : SlabCalibration
        Versioned spatial calibration, reference positions, and stage limits.
    request : SlabRequest
        Requested volume, sampling, physical heights and acquisition order.
    view_timings : mapping of str to SweepTiming, optional
        Exact exposure timing from each planned encoder edge, keyed by
        selected view ID. The planner preserves raw encoder coordinates and
        includes the signed sampling shift when calculating required travel.
        Omit for legacy plans whose timing is supplied after acquisition.

    Returns
    -------
    SlabPlan
        A deterministic snapshot in the requested height/channel/view/row order.
        All targets, including padding and overscan, have been limit-checked.

    Raises
    ------
    ValueError
        Invalid sampling, incomplete explicit-height coverage, insufficient
        overlap, unsupported common field, travel-limit or allocation violation.
    """
    views = _selected_views(calibration, request)
    grouped_views = {view for group in request.view_groups for view in group}
    sampling = _sampling(calibration, request, views)
    tails = (
        _exposure_tails(view_timings, views, request, sampling)
        if view_timings is not None
        else {}
    )
    timed_ends: dict[int, float] = {}
    width, height, role_origin = _usable_rectangle(calibration, views)
    basis = np.asarray(calibration.stage_basis)
    target = np.linalg.solve(
        basis, (np.asarray(request.bounds.corners) - role_origin).T
    ).T
    role_bounds = Bounds3D(tuple(target.min(axis=0)), tuple(target.max(axis=0)))
    lo, hi = role_bounds.lower, role_bounds.upper
    fast_axis = calibration.axis(calibration.roles.fast)
    slow_axis = calibration.axis(calibration.roles.slow)
    height_axis = calibration.axis(calibration.roles.height)
    slow_offsets = _tile_centers(
        lo[1], hi[1], width, request.slow_overlap, request.max_sweeps
    )
    if request.height_positions_um:
        if len(request.height_positions_um) > request.max_sweeps:
            raise ValueError("Explicit heights exceed max_sweeps")
        height_offsets = tuple(
            v - height_axis.reference_um for v in request.height_positions_um
        )
        ordered = sorted(height_offsets)
        if (
            ordered[0] - height / 2 > lo[2] + _TOL
            or ordered[-1] + height / 2 < hi[2] - _TOL
        ):
            raise ValueError(
                "Explicit heights do not cover requested volume boundaries"
            )
        if any(
            b - a > height * (1 - request.height_overlap) + _TOL
            for a, b in zip(ordered, ordered[1:])
        ):
            from navigate.tools.slab_diagnostics import geometry_diagnostics

            diagnostics = geometry_diagnostics(calibration, request)
            report = diagnostics["overlap"]["height"]
            pair = report["first_insufficient_pair"]
            raise SlabGeometryError(
                "Explicit heights leave gaps or insufficient overlap: "
                f"height list entries {pair['first_index'] + 1} and "
                f"{pair['second_index'] + 1} have a {pair['step_um']:.6g} µm step. "
                f"The projected usable height is {height:.6g} µm, giving "
                f"{pair['overlap_um']:.6g} µm ({pair['overlap_percent']:.6g}%) "
                f"overlap; at least {report['requested_percent']:.6g}% was "
                f"requested. Maximum permitted step: {report['max_step_um']:.6g} µm. "
                "Reduce the height step or use automatic placement; explicit "
                "height coordinates have not been changed.",
                diagnostics,
            )
        if any(h + height / 2 <= lo[2] or h - height / 2 >= hi[2] for h in ordered):
            raise ValueError(
                "An explicit height does not intersect the requested volume"
            )
    else:
        height_offsets = _tile_centers(
            lo[2], hi[2], height, request.height_overlap, request.max_sweeps
        )
    total_sweeps = (
        len(slow_offsets) * len(height_offsets) * len(views) * len(request.channels)
    )
    if total_sweeps > request.max_sweeps:
        raise ValueError("Slab exceeds max_sweeps")
    slow_positions = tuple(slow_axis.reference_um + s for s in slow_offsets)
    heights = tuple(height_axis.reference_um + h for h in height_offsets)
    _check_axis(calibration, slow_axis.name, slow_positions)
    _check_axis(calibration, height_axis.name, heights)
    focus_values: tuple[float | None, ...] = (None,) * len(heights)
    if calibration.roles.focus is None:
        if request.focus_positions_um:
            raise ValueError("Focus positions require a configured focus role")
    else:
        values = request.focus_positions_um or (
            calibration.axis(calibration.roles.focus).reference_um,
        )
        if len(values) not in (1, len(heights)):
            raise ValueError("Supply one focus position or one per height")
        focus_values = values * len(heights) if len(values) == 1 else values
        _check_axis(calibration, calibration.roles.focus, values)
    sweeps: list[SweepPlan] = []
    # New serpentine plans share one positive lattice even if the first row is
    # requested in reverse. Legacy unidirectional endpoint anchoring is retained
    # so existing saved plans remain reproducible.
    for height_index, h in enumerate(height_offsets):
        for channel in request.channels:
            for view in views:
                base_direction = (
                    request.direction
                    if request.traversal == "unidirectional"
                    and view.view_id not in grouped_views
                    else 1
                )
                step = base_direction * sampling.mechanical_spacing_um
                sweep_basis = np.column_stack(
                    (fast_axis.direction, view.column_direction, view.row_direction)
                )
                inverse = np.linalg.inv(sweep_basis)
                for row_index, s in enumerate(slow_offsets):
                    cell = Bounds3D(
                        (lo[0], max(lo[1], s - width / 2), max(lo[2], h - height / 2)),
                        (hi[0], min(hi[1], s + width / 2), min(hi[2], h + height / 2)),
                    )
                    stationary_origin = basis @ np.asarray((0, s, h)) + view.center_um
                    corners = np.asarray(cell.corners) @ basis.T + role_origin
                    local = (corners - stationary_origin) @ inverse.T
                    if view_timings is None:
                        fast_min, fast_max = float(local[:, 0].min()), float(
                            local[:, 0].max()
                        )
                    else:
                        fast_min, fast_max = _timed_interval(
                            local,
                            view,
                            view_timings[view.view_id],
                            _direction(request, row_index) * sampling.speed_um_s,
                        )
                        if view.view_id in grouped_views:
                            timed_ends[len(sweeps)] = (
                                fast_axis.reference_um
                                + fast_max
                                + request.padding_frames * step
                            )
                    intervals = _ceil_intervals(
                        (fast_max - fast_min) / sampling.mechanical_spacing_um
                    )
                    count = intervals + 1 + 2 * request.padding_frames
                    start = (
                        fast_axis.reference_um
                        + (fast_min if base_direction == 1 else fast_max)
                        - request.padding_frames * step
                    )
                    end = start + (count - 1) * step
                    approach = start - base_direction * request.overscan_um
                    departure = end + base_direction * request.overscan_um
                    if len(sweeps) not in timed_ends:
                        _check_axis(
                            calibration,
                            fast_axis.name,
                            (start, end, approach, departure),
                        )
                    origin = stationary_origin + np.asarray(fast_axis.direction) * (
                        start - fast_axis.reference_um
                    )
                    sweep = SweepPlan(
                        len(sweeps),
                        height_index,
                        row_index,
                        view,
                        channel,
                        heights[height_index],
                        slow_positions[row_index],
                        focus_values[height_index],
                        start,
                        end,
                        count,
                        step,
                        sampling.speed_um_s,
                        approach,
                        departure,
                        request.padding_frames,
                        count - request.padding_frames,
                        cell,
                        tuple(origin),
                        tuple(base_direction * np.asarray(fast_axis.direction)),
                    )
                    sweeps.append(sweep)
    if request.view_groups:
        sweeps = _align_view_groups(sweeps, calibration, request, sampling, timed_ends)
    for index, sweep in enumerate(sweeps):
        direction = _direction(request, sweep.row_index)
        if (sweep.signed_step_um > 0) != (direction > 0):
            sweep = reverse_sweep(sweep)
        timing = None
        if view_timings is not None:
            timing = view_timings[sweep.view.view_id]
            departure = sweep.departure_um + direction * tails[sweep.view.view_id]
            _check_axis(calibration, fast_axis.name, (departure,))
            sweep = replace(sweep, departure_um=departure)
        sweeps[index] = sweep
        # Check actual retained geometry after common-trajectory expansion and
        # direction changes, not just the separate-view preliminary ranges.
        corners = np.asarray(sweep.coverage_bounds.corners) @ basis.T + role_origin
        if not _covers_cell(sweep, corners, timing):
            raise ValueError(
                "Planned sweep does not contain its assigned coverage cell"
            )
    if request.sweep_order != "channel_view_row":
        channel_indices = {
            channel: index for index, channel in enumerate(request.channels)
        }
        view_indices = {view.view_id: index for index, view in enumerate(views)}

        def order(sweep: SweepPlan) -> tuple[int, int, int, int]:
            channel = channel_indices[sweep.channel]
            view = view_indices[sweep.view.view_id]
            if request.sweep_order == "view_channel_row":
                return sweep.height_index, view, channel, sweep.row_index
            return sweep.height_index, sweep.row_index, channel, view

        sweeps = [
            replace(sweep, sweep_id=index)
            for index, sweep in enumerate(sorted(sweeps, key=order))
        ]
    sweeps = _partition_lines(sweeps, request)
    return SlabPlan(
        calibration,
        request,
        sampling,
        tuple(sweeps),
        role_bounds,
        role_origin,
        width,
        height,
        slow_positions,
        heights,
        (
            tuple((v.view_id, view_timings[v.view_id]) for v in views)
            if view_timings is not None
            else ()
        ),
    )
