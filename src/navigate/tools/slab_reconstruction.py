# Copyright (c) 2021-2026 The University of Texas Southwestern Medical Center.
# All rights reserved. See LICENSE.md for license terms.

"""Compose calibrated slab geometry and row timing without resampling pixels.

Input coordinates are saved-array ``(plane, row, column)`` pixel centers. Output
coordinates are specimen ``(X, Y, Z)`` micrometers. All motion here is the frozen
plan's constant velocity, never a claim of measured specimen position.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from itertools import product
from math import isfinite
from numbers import Integral, Real
from typing import Any

import numpy as np
import numpy.typing as npt

from navigate.tools.slab_geometry import SweepPlan

Matrix4 = tuple[tuple[float, ...], ...]
Vector3 = tuple[float, float, float]
IDENTITY_XYZ: Matrix4 = (
    (1.0, 0.0, 0.0, 0.0),
    (0.0, 1.0, 0.0, 0.0),
    (0.0, 0.0, 1.0, 0.0),
    (0.0, 0.0, 0.0, 1.0),
)


def _integer(value: Any, name: str, minimum: int = 0) -> int:
    if isinstance(value, bool) or not isinstance(value, Integral) or value < minimum:
        raise ValueError(f"{name} must be an integer >= {minimum}")
    if int(value) > 2**63 - 1:
        raise ValueError(f"{name} must fit a signed 64-bit integer")
    return int(value)


def _number(value: Any, name: str, *, positive: bool = False) -> float:
    if isinstance(value, bool) or not isinstance(value, Real) or not isfinite(value):
        raise ValueError(f"{name} must be a finite real number")
    result = float(value)
    if positive and result <= 0:
        raise ValueError(f"{name} must be positive")
    return result


def _optional_text(value: Any, name: str) -> None:
    if value is not None and (not isinstance(value, str) or not value.strip()):
        raise ValueError(f"{name} must be nonempty text or None")


def _version(value: Any) -> None:
    if type(value) is not int or value != 1:
        raise ValueError("Unsupported reconstruction schema version")


def _matrix_tuple(value: npt.NDArray[np.float64]) -> Matrix4:
    return tuple(tuple(float(item) for item in row) for row in value)


def _vector(value: npt.NDArray[np.float64]) -> Vector3:
    return float(value[0]), float(value[1]), float(value[2])


def _points(value: npt.ArrayLike) -> npt.NDArray[np.float64]:
    array = np.asarray(value)
    if array.ndim < 1 or array.shape[-1] != 3 or array.dtype.kind not in "iuf":
        raise ValueError("Coordinates must have finite numeric shape (..., 3)")
    result = np.asarray(array, dtype=np.float64)
    if not np.all(np.isfinite(result)):
        raise ValueError("Coordinates must be finite")
    return result


def _apply(
    matrix: Matrix4 | npt.NDArray[np.float64], points: npt.NDArray[np.float64]
) -> npt.NDArray[np.float64]:
    value = np.asarray(matrix, dtype=np.float64)
    with np.errstate(over="raise", invalid="raise"):
        try:
            return points @ value[:3, :3].T + value[:3, 3]
        except FloatingPointError as exc:
            raise ValueError("Coordinates exceed finite transform precision") from exc


@dataclass(frozen=True)
class SweepTiming:
    """Effective sampling time relative to a planned encoder position.

    Parameters
    ----------
    exposure_ns : int
        Confirmed or explicitly assumed exposure duration of each sensor row.
    trigger_latency_ns : int
        Delay from the camera's external trigger to the first row exposure.
    trigger_delay_ns : int
        Delay from the encoder event to the camera trigger, including any
        interleaving phase. Zero reproduces the legacy frame-trigger origin.
    row_interval_ns : int
        Start-time interval between successive rows (linear), or row groups
        (grouped). Global timing requires zero.
    row_model : {'global', 'linear', 'grouped', 'linearized_grouped'}
        Grouped timing is exact at integer row centers: rows in each group share
        their start time. Fractional row coordinates interpolate these times
        linearly between adjacent row centers; this is not one global affine.
        Linearized grouped timing is an explicit affine approximation retaining
        the actual group size and interval for provenance.
    row_group_size : int
        Number of rows sharing a start time in grouped mode; two models pairs.
    row_direction : {-1, 1}
        First read-out native sensor row is zero for +1, rows-1 for -1. Its row
        timing offset is zero, independently of flips applied before saving.
    illumination_start_ns, illumination_duration_ns : int, optional
        Uniform illumination window relative to EACH row's exposure start. Both
        must be supplied together and fit the exposure. Otherwise use the full
        exposure midpoint. A global laser pulse clipped differently by rolling
        rows requires a different timing model and is not represented here.
    illumination_reference : {'row_exposure_start'}
        Explicit reference for that optional uniform row-relative window. Global
        pulse clipping and integration over repeated pulses are unsupported.
    provenance : {'assumed', 'measured', 'synthetic'}
        Provenance of the supplied timing values, separate from motion quality.
    evidence_reference : str, optional
        Required for measured timing; identifies the external supporting record.
    schema_version : int
        Explicit version of this timing convention.
    """

    exposure_ns: int
    trigger_latency_ns: int = 0
    row_interval_ns: int = 0
    row_model: str = "global"
    row_group_size: int = 1
    row_direction: int = 1
    illumination_start_ns: int | None = None
    illumination_duration_ns: int | None = None
    illumination_reference: str = "row_exposure_start"
    provenance: str = "assumed"
    evidence_reference: str | None = None
    schema_version: int = 1
    trigger_delay_ns: int = 0

    def __post_init__(self) -> None:
        _version(self.schema_version)
        for name in (
            "exposure_ns",
            "trigger_latency_ns",
            "trigger_delay_ns",
            "row_interval_ns",
            "row_group_size",
        ):
            minimum = 1 if name in ("exposure_ns", "row_group_size") else 0
            object.__setattr__(self, name, _integer(getattr(self, name), name, minimum))
        if self.row_model not in ("global", "linear", "grouped", "linearized_grouped"):
            raise ValueError("Unknown sensor row timing model")
        if self.row_model == "global" and self.row_interval_ns:
            raise ValueError("Global timing requires zero row interval")
        if self.row_model in ("grouped", "linearized_grouped"):
            if self.row_group_size < 2:
                raise ValueError("Grouped timing requires at least two rows per group")
        elif self.row_group_size != 1:
            raise ValueError("Only grouped timing uses a row group size")
        if type(self.row_direction) is not int or self.row_direction not in (-1, 1):
            raise ValueError("Sensor row direction must be -1 or 1")
        start, duration = self.illumination_start_ns, self.illumination_duration_ns
        if self.illumination_reference != "row_exposure_start":
            raise ValueError(
                "Only uniform illumination relative to each row exposure is supported"
            )
        if (start is None) != (duration is None):
            raise ValueError("Supply both illumination start and duration")
        if start is not None and duration is not None:
            start = _integer(start, "illumination_start_ns")
            duration = _integer(duration, "illumination_duration_ns", 1)
            if start + duration > self.exposure_ns:
                raise ValueError("Illumination window must fit each row's exposure")
            object.__setattr__(self, "illumination_start_ns", start)
            object.__setattr__(self, "illumination_duration_ns", duration)
        if self.provenance not in ("assumed", "measured", "synthetic"):
            raise ValueError("Unknown timing provenance")
        _optional_text(self.evidence_reference, "Timing evidence reference")
        if self.provenance == "measured" and self.evidence_reference is None:
            raise ValueError("Measured timing requires an evidence reference")

    @property
    def midpoint_ns(self) -> float:
        """Return the first read group's sampling midpoint after the encoder."""
        if self.illumination_start_ns is None:
            midpoint = self.exposure_ns / 2
        else:
            assert self.illumination_duration_ns is not None
            midpoint = self.illumination_start_ns + self.illumination_duration_ns / 2
        return self.trigger_delay_ns + self.trigger_latency_ns + midpoint

    def exposure_end_ns(self, row_count: int) -> int:
        """Return the end of the last sensor integration after the encoder."""
        rows = _integer(row_count, "row_count", 1)
        last_group = (rows - 1) // self.row_group_size
        return (
            self.trigger_delay_ns
            + self.trigger_latency_ns
            + last_group * self.row_interval_ns
            + self.exposure_ns
        )

    @property
    def linearization_error_ns(self) -> float:
        """Bound the absolute timing error of the centered affine row model."""
        return (
            self.row_interval_ns * (self.row_group_size - 1) / (2 * self.row_group_size)
        )

    def linearized(self) -> SweepTiming:
        """Approximate grouped exposure times with a centered straight line.

        Each group of g rows has one exposure time. The line through each
        group's center has slope H/g and intercept -H(g-1)/(2g) relative to
        the first exposure midpoint, for group interval H. The same worst-case
        error bound holds between pixel centers by linear interpolation.
        Already affine timing is unchanged. The original timing is immutable.
        """
        if self.row_model == "grouped":
            return replace(self, row_model="linearized_grouped")
        return self

    def offsets_ns(
        self, native_rows: npt.ArrayLike, row_count: int
    ) -> npt.NDArray[np.float64]:
        """Evaluate effective sampling offsets, including fractional-row timing."""
        raw = np.asarray(native_rows)
        if raw.dtype.kind not in "iuf":
            raise ValueError("Sensor rows must be numeric")
        rows = np.asarray(raw, dtype=np.float64)
        if not np.all(np.isfinite(rows)):
            raise ValueError("Sensor rows must be finite")
        row_count = _integer(row_count, "row_count", 1)
        readout = rows if self.row_direction == 1 else row_count - 1 - rows
        if self.row_model == "global":
            delay = np.zeros_like(readout)
        elif self.row_model == "linear":
            delay = readout * self.row_interval_ns
        elif self.row_model == "linearized_grouped":
            delay = (
                readout * (self.row_interval_ns / self.row_group_size)
                - self.linearization_error_ns
            )
        else:
            lower = np.floor(readout)
            fraction = readout - lower
            before = np.floor(lower / self.row_group_size)
            after = np.floor((lower + 1) / self.row_group_size)
            delay = (before + fraction * (after - before)) * self.row_interval_ns
        return delay + self.midpoint_ns

    def to_dict(self) -> dict[str, Any]:
        """Return a detached, explicitly versioned JSON-compatible timing record."""
        fields = {name: getattr(self, name) for name in self.__dataclass_fields__}
        if not self.trigger_delay_ns:
            # Preserve source identities of pre-interleaving reconstructions.
            del fields["trigger_delay_ns"]
        return fields

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> SweepTiming:
        """Load without guessing a version or discarding unknown conventions."""
        if not isinstance(value, Mapping) or "schema_version" not in value:
            raise ValueError("Timing requires an explicitly versioned mapping")
        try:
            return cls(**dict(value))
        except TypeError as exc:
            raise ValueError(f"Invalid timing schema: {exc}") from exc


@dataclass(frozen=True)
class ReconstructionCalibration:
    """Per-view/channel timing, saved-image orientation, and registration.

    Registration maps unregistered specimen XYZ micrometers to registered XYZ
    micrometers and is composed LAST. It must be invertible and homogeneous.
    Timing provenance never relabels the plan's velocity as measured motion.
    A sweep flagged non-affine cannot be reconstructed by this constant-velocity
    implementation. Such data require a separate measured trajectory model.
    """

    timing: SweepTiming
    flip_rows: bool = False
    flip_columns: bool = False
    registration_xyz: Matrix4 = IDENTITY_XYZ
    registration_id: str | None = None
    motion_quality: str = "planned_constant_velocity"
    schema_version: int = 1

    def __post_init__(self) -> None:
        _version(self.schema_version)
        if not isinstance(self.timing, SweepTiming):
            raise TypeError("Reconstruction timing must be SweepTiming")
        if type(self.flip_rows) is not bool or type(self.flip_columns) is not bool:
            raise TypeError("Saved row and column flips must be boolean")
        raw = np.asarray(self.registration_xyz)
        if raw.dtype.kind not in "iuf":
            raise ValueError("Registration must contain real numeric coefficients")
        matrix = np.asarray(raw, dtype=np.float64)
        if (
            matrix.shape != (4, 4)
            or not np.all(np.isfinite(matrix))
            or not np.array_equal(matrix[3], (0, 0, 0, 1))
        ):
            raise ValueError("Registration must be a finite homogeneous 4 by 4 affine")
        condition = np.linalg.cond(matrix[:3, :3])
        if not isfinite(condition) or condition >= 1e10:
            raise ValueError("Registration must be invertible and well conditioned")
        object.__setattr__(self, "registration_xyz", _matrix_tuple(matrix))
        _optional_text(self.registration_id, "Registration identifier")
        if self.motion_quality not in ("planned_constant_velocity", "non_affine"):
            raise ValueError(
                "Unsupported motion quality; planned speed is not measured"
            )

    def to_dict(self) -> dict[str, Any]:
        """Return a detached JSON-compatible calibration record."""
        return {
            "schema_version": self.schema_version,
            "timing": self.timing.to_dict(),
            "flip_rows": self.flip_rows,
            "flip_columns": self.flip_columns,
            "registration_xyz": [list(row) for row in self.registration_xyz],
            "registration_id": self.registration_id,
            "motion_quality": self.motion_quality,
        }

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> ReconstructionCalibration:
        """Load timing and registration without dropping unknown fields."""
        if not isinstance(value, Mapping) or "schema_version" not in value:
            raise ValueError("Reconstruction requires an explicitly versioned mapping")
        fields = dict(value)
        try:
            fields["timing"] = SweepTiming.from_dict(fields["timing"])
            return cls(**fields)
        except (KeyError, TypeError) as exc:
            raise ValueError(f"Invalid reconstruction schema: {exc}") from exc


@dataclass(frozen=True)
class SweepTransform:
    """One composed mapping from saved ``(k, row, column)`` to specimen XYZ.

    Valid domains use pixel CENTERS. ``valid_start_zyx``/``valid_stop_zyx`` are
    half-open integer bounds; ``valid_bounds_zyx`` includes both terminal centers.
    ``bounds_xyz_um`` encloses this retained center domain, not half-pixel edges.
    Optical placement already includes the planned height, slow row, and view.
    """

    sweep: SweepPlan
    calibration: ReconstructionCalibration
    _base: Matrix4 = field(init=False, repr=False, compare=False)
    _base_inverse: Matrix4 = field(init=False, repr=False, compare=False)
    _registration_inverse: Matrix4 = field(init=False, repr=False, compare=False)
    _affine: Matrix4 | None = field(init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        if not isinstance(self.sweep, SweepPlan):
            raise TypeError("Transform requires a SweepPlan")
        if not isinstance(self.calibration, ReconstructionCalibration):
            raise TypeError("Transform requires ReconstructionCalibration")
        if self.calibration.motion_quality != "planned_constant_velocity":
            raise ValueError(
                "Non-affine motion requires measured trajectory reconstruction"
            )
        sweep = self.sweep
        count = _integer(sweep.frame_count, "frame_count", 1)
        start = _integer(sweep.valid_frame_start, "valid_frame_start")
        stop = _integer(sweep.valid_frame_stop, "valid_frame_stop", 1)
        if not start < stop <= count:
            raise ValueError(
                "Retained frame interval must be nonempty and inside the sweep"
            )
        step = abs(_number(sweep.signed_step_um, "signed_step_um"))
        if step == 0:
            raise ValueError("Sweep step must be nonzero")
        _number(sweep.speed_um_s, "speed_um_s", positive=True)
        direction = np.asarray(sweep.fast_direction, dtype=np.float64)
        if (
            direction.shape != (3,)
            or not np.all(np.isfinite(direction))
            or not np.isclose(np.linalg.norm(direction), 1.0, atol=1e-12, rtol=1e-9)
        ):
            raise ValueError("Fast direction must be a finite unit specimen vector")
        origin = np.asarray(sweep.origin_um, dtype=np.float64)
        if origin.shape != (3,) or not np.all(np.isfinite(origin)):
            raise ValueError("Sweep origin must be finite specimen XYZ")
        rows, columns = sweep.view.shape
        base = np.eye(4)
        base[:3, 0] = direction * step
        base[:3, 1] = sweep.view.row_vector_um
        base[:3, 2] = sweep.view.column_vector_um
        base[:3, 3] = (
            origin - base[:3, 1] * ((rows - 1) / 2) - base[:3, 2] * ((columns - 1) / 2)
        )
        condition = np.linalg.cond(base[:3, :3])
        if not isfinite(condition) or condition >= 1e10:
            raise ValueError("Sweep pixel geometry must span a well-conditioned volume")
        inverse = np.linalg.inv(base)
        registration = np.asarray(self.calibration.registration_xyz)
        object.__setattr__(self, "_base", _matrix_tuple(base))
        object.__setattr__(self, "_base_inverse", _matrix_tuple(inverse))
        object.__setattr__(
            self, "_registration_inverse", _matrix_tuple(np.linalg.inv(registration))
        )
        affine = None
        timing = self.calibration.timing
        if timing.row_model != "grouped":
            timed = base.copy()
            velocity = direction * sweep.speed_um_s * 1e-9
            timed[:3, 3] += velocity * float(timing.offsets_ns(0, rows))
            if timing.row_model in ("linear", "linearized_grouped"):
                timed[:3, 1] += (
                    velocity
                    * (timing.row_interval_ns / timing.row_group_size)
                    * timing.row_direction
                )
            flips = np.eye(4)
            for axis, flipped, length in (
                (1, self.calibration.flip_rows, rows),
                (2, self.calibration.flip_columns, columns),
            ):
                if flipped:
                    flips[axis, axis] = -1
                    flips[axis, 3] = length - 1
            affine = _matrix_tuple(registration @ timed @ flips)
        object.__setattr__(self, "_affine", affine)
        if not np.all(np.isfinite(np.asarray(self.bounds_xyz_um))):
            raise ValueError("Reconstruction extent must be finite")

    @property
    def shape_zyx(self) -> tuple[int, int, int]:
        """Return raw saved shape with plane first, then row and column."""
        return self.sweep.frame_count, *self.sweep.view.shape

    @property
    def valid_start_zyx(self) -> tuple[int, int, int]:
        """Return inclusive retained frame/row/column integer starts."""
        return self.sweep.valid_frame_start, *self.sweep.view.crop_pixels

    @property
    def valid_stop_zyx(self) -> tuple[int, int, int]:
        """Return exclusive retained frame/row/column integer stops."""
        rows, columns = self.sweep.view.shape
        crop_rows, crop_columns = self.sweep.view.crop_pixels
        return self.sweep.valid_frame_stop, rows - crop_rows, columns - crop_columns

    @property
    def valid_bounds_zyx(self) -> tuple[tuple[int, int], ...]:
        """Return per-axis inclusive bounds of the retained pixel-center domain."""
        return tuple(
            (start, stop - 1)
            for start, stop in zip(self.valid_start_zyx, self.valid_stop_zyx)
        )

    @property
    def affine_xyz_from_zyx(self) -> Matrix4 | None:
        """Return one homogeneous affine, or None for exact grouped timing."""
        return self._affine

    def _flip(self, points: npt.NDArray[np.float64]) -> npt.NDArray[np.float64]:
        result = points.copy()
        if self.calibration.flip_rows:
            result[..., 1] = self.shape_zyx[1] - 1 - result[..., 1]
        if self.calibration.flip_columns:
            result[..., 2] = self.shape_zyx[2] - 1 - result[..., 2]
        return result

    def map_points(self, points_zyx: npt.ArrayLike) -> npt.NDArray[np.float64]:
        """Map saved-array pixel centers (including fractional points) to XYZ µm."""
        points = _points(points_zyx)
        if self._affine is not None:
            return _apply(self._affine, points)
        native = self._flip(points)
        position = _apply(self._base, native)
        delay = self.calibration.timing.offsets_ns(native[..., 1], self.shape_zyx[1])
        velocity = np.asarray(self.sweep.fast_direction) * self.sweep.speed_um_s * 1e-9
        position += delay[..., np.newaxis] * velocity
        return _apply(self.calibration.registration_xyz, position)

    def inverse_points(self, points_xyz: npt.ArrayLike) -> npt.NDArray[np.float64]:
        """Return saved source coordinates for a single composed resampling pass."""
        points = _points(points_xyz)
        position = _apply(self._registration_inverse, points)
        native = _apply(self._base_inverse, position)
        # Motion is parallel to base column zero: optical inversion recovers
        # native row and column before the timing-dependent plane correction.
        delay = self.calibration.timing.offsets_ns(native[..., 1], self.shape_zyx[1])
        native[..., 0] -= (
            delay * 1e-9 * self.sweep.speed_um_s / abs(self.sweep.signed_step_um)
        )
        return self._flip(native)

    @property
    def bounds_xyz_um(self) -> tuple[Vector3, Vector3]:
        """Enclose valid centers, including grouped-row extrema, in specimen XYZ."""
        (k0, k1), (r0, r1), (c0, c1) = self.valid_bounds_zyx
        timing = self.calibration.timing
        row_candidates = {r0, r1}
        if timing.row_model == "grouped":
            # Within a group every coordinate is linear in row. Values at
            # corresponding group endpoints form an arithmetic sequence; only
            # the first and last transition endpoints can extend the bounds.
            size = timing.row_group_size
            first, last = (r0 // size + 1) * size, (r1 // size) * size
            readout_candidates = (first - 1, first, last - 1, last)
            for readout in readout_candidates:
                if r0 <= readout <= r1:
                    native = (
                        readout
                        if timing.row_direction == 1
                        else self.shape_zyx[1] - 1 - readout
                    )
                    saved = (
                        self.shape_zyx[1] - 1 - native
                        if self.calibration.flip_rows
                        else native
                    )
                    row_candidates.add(saved)
        corners = np.asarray(
            list(product((k0, k1), sorted(row_candidates), (c0, c1))), dtype=np.float64
        )
        mapped = self.map_points(corners)
        return _vector(mapped.min(axis=0)), _vector(mapped.max(axis=0))

    def to_dict(self) -> dict[str, Any]:
        """Describe conventions, provenance, and exact or affine reconstruction."""
        return {
            "schema_version": 1,
            "sweep_id": self.sweep.sweep_id,
            "view_id": self.sweep.view.view_id,
            "channel_id": self.sweep.channel,
            "input_axes": ["plane", "row", "column"],
            "output_axes": ["X", "Y", "Z"],
            "output_unit": "um",
            "index_convention": "pixel_centers",
            "shape_zyx": list(self.shape_zyx),
            "valid_start_zyx": list(self.valid_start_zyx),
            "valid_stop_zyx": list(self.valid_stop_zyx),
            "bounds_xyz_um": [list(value) for value in self.bounds_xyz_um],
            "affine_xyz_from_zyx": (
                None if self._affine is None else [list(row) for row in self._affine]
            ),
            "calibration": self.calibration.to_dict(),
            "grouped_row_interpolation": (
                "affine_through_group_centers"
                if self.calibration.timing.row_model == "linearized_grouped"
                else "linear_between_sensor_row_centers"
            ),
            "motion_source": "planned_constant_velocity",
        }
