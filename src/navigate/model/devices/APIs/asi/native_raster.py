# Copyright (c) 2021-2026 The University of Texas Southwestern Medical Center.
# All rights reserved. See LICENSE.md for license terms.

"""Explicit native-raster candidates and reversible ASI configuration staging.

ASI documents evenly spaced slow-axis lines, but no serial line identity
counter. ENC_INT_2 Z-stage scans additionally require SCANV X=0 Y=0 Z=1.
Starting physical multiline motion requires an explicitly armed line-edge
receiver and camera acquisition path. Geometry-only callers cannot start it.
See https://docs.asiimaging.com/scan_module
and https://docs.asiimaging.com/commands/scan for the command conventions.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, replace
from math import copysign, isclose, isfinite, ulp
from numbers import Integral, Real
from typing import Any

from navigate.model.devices.APIs.asi.asi_scan import ASIScanMixin, PreparedScan
from navigate.model.devices.APIs.asi.scan_protocol import (
    ENC_INT_2_MAX_FRAMES,
    ScanCapabilities,
    ScanError,
    ScanProgram,
    format_number,
    number_assignment,
    parse_assignment,
)
from navigate.tools.slab_geometry import SlabPlan, plan_slab, plan_sweep_groups


def _integer(value: Any, name: str, minimum: int = 0) -> int:
    if isinstance(value, bool) or not isinstance(value, Integral) or value < minimum:
        raise ValueError(f"{name} must be an integer >= {minimum}")
    if int(value) > 2**63 - 1:
        raise ValueError(f"{name} must fit a signed 64-bit integer")
    return int(value)


def _number(value: Any, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, Real) or not isfinite(value):
        raise ValueError(f"{name} must be a finite real number")
    return float(value)


def _close(left: float, right: float) -> bool:
    return isclose(left, right, rel_tol=1e-10, abs_tol=1e-9)


@dataclass(frozen=True)
class NativeRasterProgram:
    """One uniform sequence of complete lines, not a physical execution permit.

    Parameters
    ----------
    fast : ScanProgram
        First line's absolute millimeter endpoints and positive fast speed.
    slow_positions_mm : tuple of float
        At least two distinct, uniformly spaced absolute slow positions.
    slow_travel_limits_mm : tuple of float
        Explicit slow-axis limits; measured backlash/ramp margins are checked
        again during staging.
    line_sweep_ids : tuple of tuple of str
        Original sweep identities for each line and participating view.
    frames_per_line, period_ns : int
        Planned accepted frame count per camera and common frame period. Counts
        are not inferred from firmware pulse endpoint behavior.
    pattern : {'raster', 'serpentine'}
        Serpentine reverses the first line's endpoints on each odd line.
    """

    fast: ScanProgram
    slow_positions_mm: tuple[float, ...]
    slow_travel_limits_mm: tuple[float, float]
    line_sweep_ids: tuple[tuple[str, ...], ...]
    frames_per_line: int
    period_ns: int
    pattern: str = "raster"

    def __post_init__(self) -> None:
        if not isinstance(self.fast, ScanProgram):
            raise TypeError("Native raster requires a ScanProgram")
        if self.pattern not in ("raster", "serpentine"):
            raise ValueError("Unknown native raster pattern")
        positions = tuple(_number(v, "Slow position") for v in self.slow_positions_mm)
        if len(positions) < 2:
            raise ValueError("Native raster requires at least two slow lines")
        delta = positions[1] - positions[0]
        if delta == 0 or any(
            not _close(value, positions[0] + index * delta)
            for index, value in enumerate(positions)
        ):
            raise ValueError("Native slow lines must be distinct and uniformly spaced")
        rendered = tuple(float(format_number(value)) for value in positions)
        if len(set(rendered)) != len(rendered):
            raise ValueError("Slow lines coincide at ASI command precision")
        limits = tuple(
            _number(v, "Slow travel limit") for v in self.slow_travel_limits_mm
        )
        if len(limits) != 2 or limits[0] >= limits[1]:
            raise ValueError("Slow travel limits must be ordered")
        if min(positions) < limits[0] or max(positions) > limits[1]:
            raise ValueError("Slow lines exceed travel limits")
        if isinstance(self.line_sweep_ids, (str, bytes)) or any(
            isinstance(items, (str, bytes)) for items in self.line_sweep_ids
        ):
            raise ValueError("Line sweep identities require nested sequences")
        identities = tuple(tuple(items) for items in self.line_sweep_ids)
        flattened = tuple(item for group in identities for item in group)
        if (
            len(identities) != len(positions)
            or not identities[0]
            or any(len(group) != len(identities[0]) for group in identities)
            or any(not isinstance(item, str) or not item.strip() for item in flattened)
            or len(set(flattened)) != len(flattened)
        ):
            raise ValueError("Native lines need unique, equally sized sweep identities")
        object.__setattr__(self, "slow_positions_mm", positions)
        object.__setattr__(self, "slow_travel_limits_mm", (limits[0], limits[1]))
        object.__setattr__(self, "line_sweep_ids", identities)
        for name in ("frames_per_line", "period_ns"):
            object.__setattr__(
                self,
                name,
                _integer(
                    getattr(self, name), name, 2 if name == "frames_per_line" else 1
                ),
            )
        expected_ns = (
            abs(self.fast.stop_mm - self.fast.start_mm)
            * 1e9
            / ((self.frames_per_line - 1) * self.fast.speed_mm_s)
        )
        if not isfinite(expected_ns) or abs(expected_ns - self.period_ns) > max(
            0.500001, 8 * ulp(expected_ns)
        ):
            raise ValueError(
                "Native frame period disagrees with fast distance/count/speed"
            )

    def line_endpoints_mm(self, line_index: int) -> tuple[float, float]:
        """Return exact first/last planned plane positions for one hardware line."""
        index = _integer(line_index, "Line index")
        if index >= len(self.slow_positions_mm):
            raise IndexError("Native line index is outside the program")
        endpoints = self.fast.start_mm, self.fast.stop_mm
        return (
            (endpoints[1], endpoints[0])
            if self.pattern == "serpentine" and index % 2
            else endpoints
        )

    def to_dict(self) -> dict[str, Any]:
        """Return detached provenance that explicitly retains the execution gate."""
        return {"schema_version": 1, "execution": "staged_only", **asdict(self)}


def compile_native_raster(
    plan: SlabPlan, line_groups: tuple[tuple[int, ...], ...]
) -> NativeRasterProgram:
    """Compile compatible planned groups without reordering or changing geometry.

    A native run cannot change physical height, focus, channel, camera membership,
    fast endpoints, frame count or speed between lines. The caller must reserve
    the run's entire trigger/buffer schedule; this compiler grants no permission
    to perform physical motion.
    """
    planned_groups = _validated_groups(plan)
    return _compile_native_raster(
        plan, line_groups, {group: index for index, group in enumerate(planned_groups)}
    )


def _validated_groups(plan: SlabPlan) -> tuple[tuple[int, ...], ...]:
    if not isinstance(plan, SlabPlan):
        raise TypeError("Native compilation requires a SlabPlan")
    if (
        plan_slab(
            plan.calibration, plan.request, view_timings=dict(plan.view_timings) or None
        )
        != plan
    ):
        raise ValueError(
            "Native source plan differs from its frozen calibrated geometry"
        )
    return plan_sweep_groups(plan)


def _compile_native_raster(
    plan: SlabPlan,
    line_groups: tuple[tuple[int, ...], ...],
    order: dict[tuple[int, ...], int],
) -> NativeRasterProgram:
    groups = tuple(
        tuple(_integer(index, "Sweep index") for index in group)
        for group in line_groups
    )
    if len(groups) < 2 or any(group not in order for group in groups):
        raise ValueError("Native lines must be complete planned execution groups")
    indices = tuple(index for group in groups for index in group)
    if len(set(indices)) != len(indices):
        raise ValueError("Native lines contain duplicate sweeps")
    # Group ordering is part of the immutable acquisition schedule.
    if any(order[b] != order[a] + 1 for a, b in zip(groups, groups[1:])):
        raise ValueError("Native lines must retain consecutive planned execution order")
    first = plan.sweeps[groups[0][0]]
    members = tuple(plan.sweeps[index].view.view_id for index in groups[0])
    for line_index, group in enumerate(groups):
        sweeps = tuple(plan.sweeps[index] for index in group)
        if tuple(sweep.view.view_id for sweep in sweeps) != members:
            raise ValueError("Native camera/view membership changes between lines")
        endpoints = first.fast_start_um, first.fast_end_um
        if plan.request.traversal == "serpentine" and line_index % 2:
            endpoints = endpoints[::-1]
        for sweep in sweeps:
            if (
                sweep.height_index != first.height_index
                or sweep.height_um != first.height_um
                or sweep.focus_um != first.focus_um
                or sweep.channel != first.channel
                or sweep.frame_count != first.frame_count
                or not _close(sweep.fast_start_um, endpoints[0])
                or not _close(sweep.fast_end_um, endpoints[1])
                or not _close(sweep.speed_um_s, first.speed_um_s)
                or not _close(abs(sweep.signed_step_um), abs(first.signed_step_um))
                or not _close(sweep.slow_um, sweeps[0].slow_um)
                or sweep.row_index != sweeps[0].row_index
                or not _close(
                    sweep.frame_position(sweep.frame_count - 1), sweep.fast_end_um
                )
                or not _close(
                    abs(sweep.fast_start_um - sweep.approach_um),
                    abs(first.fast_start_um - first.approach_um),
                )
                or not _close(
                    abs(sweep.departure_um - sweep.fast_end_um),
                    abs(first.departure_um - first.fast_end_um),
                )
            ):
                raise ValueError(
                    "Native lines require common settings and fast geometry"
                )
    roles = plan.calibration.roles
    fast_axis, slow_axis = plan.calibration.axis(roles.fast), plan.calibration.axis(
        roles.slow
    )
    fast_limits = tuple(value / 1000 for value in fast_axis.limits_um)
    slow_limits = tuple(value / 1000 for value in slow_axis.limits_um)
    margin = (
        max(
            abs(first.fast_start_um - first.approach_um),
            abs(first.departure_um - first.fast_end_um),
        )
        / 1000
    )
    period_ns = round(1e9 / plan.sampling.frame_rate_hz)
    if period_ns < 1:
        raise ValueError("Native frame period is not representable in nanoseconds")
    return NativeRasterProgram(
        ScanProgram(
            first.fast_start_um / 1000,
            first.fast_end_um / 1000,
            first.speed_um_s / 1000,
            (fast_limits[0], fast_limits[1]),
            encoder_divider=plan.sampling.encoder_divider,
            extra_margin_mm=margin,
        ),
        tuple(plan.sweeps[group[0]].slow_um / 1000 for group in groups),
        (slow_limits[0], slow_limits[1]),
        tuple(
            tuple(str(plan.sweeps[index].sweep_id) for index in group)
            for group in groups
        ),
        first.frame_count,
        period_ns,
        "serpentine" if plan.request.traversal == "serpentine" else "raster",
    )


@dataclass(frozen=True)
class NativeRasterCandidate:
    """Geometric candidate; physical eligibility and execution remain separate."""

    line_groups: tuple[tuple[int, ...], ...]
    program: NativeRasterProgram | None
    reason: str | None

    @property
    def eligible(self) -> bool:
        """Whether these complete groups can share native geometric settings."""
        return self.program is not None

    def to_dict(self) -> dict[str, Any]:
        """Return preview information without suggesting physical readiness."""
        return {
            "line_groups": self.line_groups[:32],
            "line_count": len(self.line_groups),
            "omitted_lines": max(0, len(self.line_groups) - 32),
            "eligible": self.eligible,
            "geometry_eligible": self.eligible,
            "physical_execution_enabled": False,
            "reason": self.reason,
            "program": (
                None
                if self.program is None
                else {
                    "execution": "staged_only",
                    "fast": asdict(self.program.fast),
                    "slow_start_mm": self.program.slow_positions_mm[0],
                    "slow_stop_mm": self.program.slow_positions_mm[-1],
                    "frames_per_line": self.program.frames_per_line,
                    "period_ns": self.program.period_ns,
                    "pattern": self.program.pattern,
                }
            ),
        }


def native_raster_candidates(plan: SlabPlan) -> tuple[NativeRasterCandidate, ...]:
    """Inspect consecutive compatible series without silently reordering a plan."""
    series: list[list[tuple[int, ...]]] = []
    planned_groups = _validated_groups(plan)
    order = {group: index for index, group in enumerate(planned_groups)}
    previous: tuple[Any, ...] | None = None
    for group in planned_groups:
        sweep = plan.sweeps[group[0]]
        key = (
            sweep.height_index,
            sweep.segment_index,
            sweep.focus_um,
            sweep.channel,
            tuple(plan.sweeps[index].view.view_id for index in group),
        )
        if key != previous:
            series.append([])
        series[-1].append(group)
        previous = key
    candidates = []
    for entries in series:
        groups = tuple(entries)
        try:
            program = _compile_native_raster(plan, groups, order)
        except (ValueError, TypeError) as exc:
            candidates.append(NativeRasterCandidate(groups, None, str(exc)))
        else:
            candidates.append(NativeRasterCandidate(groups, program, None))
    return tuple(candidates)


def native_execution_groups(
    plan: SlabPlan,
    *,
    max_rows: int = 8,
    max_frames: int = 2**32 - 1,
    paired: bool = False,
) -> tuple[tuple[int, ...], ...]:
    """Partition compatible rows within configured budgets, preserving identity.

    Pixel buffers are streamed and independent of the total frame count. The
    eight-row receiver bound remains; the frame ceiling is the unsigned 32-bit
    event counter budget. Never split a row or leave a singleton native batch.

    Parameters
    ----------
    plan : SlabPlan
        Frozen geometry and acquisition order.
    max_rows : int, optional
        Configured row budget, capped at the receiver's eight-row bound.
    max_frames : int, optional
        Total frames permitted in each shared camera acquisition.
    paired : bool, optional
        Batch two timed views per row, counting frames per camera.

    Returns
    -------
    tuple of tuple of int
        Consecutive original sweep indices for each native batch.
    """
    max_rows = min(_integer(max_rows, "Native row budget", 2), 8)
    max_frames = min(_integer(max_frames, "Native frame budget", 4), 2**32 - 1)
    if paired and (len(plan.view_timings) != 2 or not plan.request.view_groups):
        raise ValueError("Paired native rows require two timed views")
    if plan.request.traversal != "unidirectional" or (
        plan.request.view_groups and not paired
    ):
        raise ValueError(
            "Native scope commissioning requires one-direction paired rows"
            if paired
            else "Native scope commissioning requires one-direction, single-camera rows"
        )
    groups = []
    for candidate in native_raster_candidates(plan):
        if not candidate.eligible or any(
            len(g) != (2 if paired else 1) for g in candidate.line_groups
        ):
            raise ValueError(
                "Every native batch requires uniformly spaced compatible rows"
            )
        indices = tuple(g[0] for g in candidate.line_groups)
        frames_per_row = plan.sweeps[indices[0]].frame_count
        capacity = min(max_rows, max_frames // frames_per_row)
        if len(indices) < 2 or capacity < 2:
            raise ValueError(
                "Native batch budget must accommodate at least two complete rows"
            )
        batch_count = (len(indices) + capacity - 1) // capacity
        size, larger = divmod(len(indices), batch_count)
        if size < 2:
            raise ValueError("Native batch budgets would leave a singleton row")
        offset = 0
        for batch in range(batch_count):
            count = size + (batch < larger)
            groups.append(
                tuple(
                    i
                    for row in candidate.line_groups[offset : offset + count]
                    for i in row
                )
            )
            offset += count
    # Storage can be view-major. Execute the frozen trajectory groups in
    # acquisition order while retaining each original disk index.
    expected = tuple(i for group in plan_sweep_groups(plan) for i in group)
    if tuple(i for g in groups for i in g) != expected or sorted(expected) != list(
        range(len(plan.sweeps))
    ):
        raise ValueError("Native batches must cover the original plan in order")
    return tuple(groups)


class StagedNativeRaster(PreparedScan):
    """Reversible multiline settings requiring explicit receiver readiness to start."""

    def __init__(
        self,
        prepared: PreparedScan,
        slow: ScanCapabilities,
        raster: NativeRasterProgram,
    ) -> None:
        super().__init__(
            prepared.controller,
            prepared.capabilities,
            prepared.program,
            prepared.snapshot,
            prepared.acceleration_ms,
            prepared.travel_envelope_mm,
        )
        self.slow_capabilities = slow
        self.raster_program = raster
        self._expected = prepared._expected

    def _write_values(
        self, command: str, values: dict[str, float], *, addressed: bool = True
    ) -> None:
        """Retry a small SCANV endpoint round-trip error without relaxing checks.

        Tiger 3.60 can report one encoder increment per line short immediately
        after changing the line count. An identical second write can restore
        the exact saved geometry. Only endpoint mismatches within that bound
        qualify; every final readback must still pass the strict original check.
        """
        try:
            super()._write_values(command, values, addressed=addressed)
        except ScanError as error:
            resolution = self.slow_capabilities.encoder_counts_per_mm
            lines = values.get("Z", 0)
            # During restore, firmware can round the saved single-line
            # endpoint on the *outgoing* raster's interval count. Only
            # retry our own snapshot, never an arbitrary one-line write.
            if lines == 1 and values == dict(self.snapshot.scanv):
                lines = len(self.raster_program.slow_positions_mm)
            if (
                not str(error).startswith("ASI readback mismatch")
                or command != "SCANV"
                or not addressed
                or not {"X", "Y", "Z"}.issubset(values)
                or resolution is None
                or not isfinite(resolution)
                or resolution <= 0
                or lines < 2
                or not float(lines).is_integer()
            ):
                raise
            actual = dict(
                self.controller._scan_values(
                    self.capabilities, command, "".join(values)
                )
            )
            self.controller._check_values(
                {k: v for k, v in actual.items() if k not in ("X", "Y")},
                {k: v for k, v in values.items() if k not in ("X", "Y")},
            )
            tolerance = (lines - 1) / resolution + 1e-9
            if any(
                key not in actual
                or not isfinite(actual[key])
                or abs(actual[key] - values[key]) > tolerance
                for key in ("X", "Y")
            ):
                raise
            super()._write_values(command, values, addressed=addressed)

    def start(self, *, receivers_ready: bool = False) -> None:
        """Start only after the physical adapter confirms every armed receiver."""
        self._require_owner()
        if receivers_ready is True:
            return super().start()
        raise ScanError(
            "Native raster is staged only: a qualified independent line-event "
            "receiver and per-camera DAQ/buffer integration are required"
        )


def stage_native_raster(
    controller: ASIScanMixin,
    fast: ScanCapabilities,
    slow: ScanCapabilities,
    program: NativeRasterProgram,
    *,
    terminal_margin_mm: float = 0.0,
) -> StagedNativeRaster:
    """Snapshot, stage and verify same-card multiline settings without motion.

    This uses the existing shared controller and card reservation. It snapshots
    both axes before mutation and refuses Z-stage multiline configurations.
    Failed restoration retains ownership and remains recoverable through the
    controller's existing ``restore_scan(fast_axis)`` interface.
    """
    if not isinstance(program, NativeRasterProgram):
        raise TypeError("Expected a NativeRasterProgram")
    if not isinstance(fast, ScanCapabilities) or not isinstance(slow, ScanCapabilities):
        raise TypeError("Both native axes require discovered capabilities")
    if (
        not fast.supports_managed_scan
        or not slow.supports_managed_scan
        or fast.card_address != slow.card_address
        or fast.fast_axis == slow.fast_axis
        or fast.card_axes != slow.card_axes
        or len(fast.card_axes) != 2
        or {fast.axis_id, slow.axis_id} != {0, 1}
        or fast.axis_type != "x"
        or slow.axis_type != "x"
    ):
        raise ScanError("Native raster requires two same-card Tiger XY motor axes")
    if fast.encoder_output != "ENC_INT_2" or fast.encoder_axis != fast.fast_axis:
        raise ScanError("Native raster staging requires explicit ENC_INT_2 fast wiring")
    if slow.encoder_output not in (
        None,
        fast.encoder_output,
    ) or slow.encoder_axis not in (None, fast.fast_axis):
        raise ScanError("Same-card encoder wiring declarations disagree")
    if program.frames_per_line > ENC_INT_2_MAX_FRAMES:
        raise ScanError("Native frames per line exceed the ENC_INT_2 firmware limit")
    with controller.scan_transaction():
        fresh = controller.discover_scan_capabilities(
            slow.fast_axis,
            encoder_output=slow.encoder_output,
            encoder_axis=slow.encoder_axis,
        )
        if fresh != slow:
            raise ScanError("Slow-axis capabilities changed since discovery")
        reply = controller._scan_exchange(f"RS {slow.fast_axis}?")
        try:
            motion = parse_assignment(reply, slow.fast_axis)
        except ScanError:
            motion = reply.removeprefix(":A").strip()
        if motion != "N":
            raise ScanError("Native slow axis must be stationary before staging")
        speed = number_assignment(
            controller._scan_exchange(f"SPEED {slow.fast_axis}?"), slow.fast_axis
        )
        acceleration = number_assignment(
            controller._scan_exchange(f"ACCEL {slow.fast_axis}?"), slow.fast_axis
        )
        backlash = number_assignment(
            controller._scan_exchange(f"BACKLASH {slow.fast_axis}?"), slow.fast_axis
        )
        if speed <= 0 or acceleration < 0:
            raise ScanError("Invalid slow-axis motion readback")
        margin = speed * acceleration / 1000 + abs(backlash)
        if (
            not isfinite(margin)
            or min(program.slow_positions_mm) - margin
            < program.slow_travel_limits_mm[0]
            or max(program.slow_positions_mm) + margin
            > program.slow_travel_limits_mm[1]
        ):
            raise ScanError("Slow-axis acceleration/backlash envelope exceeds limits")
        margin = _number(terminal_margin_mm, "Terminal encoder margin")
        step = abs(program.fast.stop_mm - program.fast.start_mm) / (
            program.frames_per_line - 1
        )
        if margin < 0 or margin > step / 2 + 1e-12:
            raise ScanError("Native terminal margin exceeds half an encoder interval")
        physical_fast = replace(
            program.fast,
            stop_mm=program.fast.stop_mm
            + copysign(margin, program.fast.stop_mm - program.fast.start_mm),
            expected_encoder_pulses=(
                program.frames_per_line
                if margin
                else program.fast.expected_encoder_pulses
            ),
        )
        prepared = controller.prepare_scan(fast, physical_fast)
        try:
            staged = StagedNativeRaster(prepared, slow, program)
        except BaseException as error:
            try:
                prepared.restore()
            except Exception as cleanup:  # noqa: BLE001 - retain cleanup evidence
                raise ScanError(
                    f"Native handle construction and restoration failed: {cleanup}"
                ) from error
            raise
        controller._scan_sessions[fast.card_address or "ms2000"] = staged
        prepared.closed = True
        try:
            updates = {
                "SCAN": {
                    "Y": fast.axis_id,
                    "Z": slow.axis_id,
                    "F": 1 if program.pattern == "serpentine" else 0,
                },
                "SCANV": {
                    "X": program.slow_positions_mm[0],
                    "Y": program.slow_positions_mm[-1],
                    "Z": len(program.slow_positions_mm),
                    "F": program.fast.settling_ms,
                    "T": 0,
                },
            }
            for command, values in updates.items():
                # Axis selectors were validated as integers before preparation.
                numeric = {
                    key: float(value)
                    for key, value in values.items()
                    if value is not None
                }
                staged._write_values(command, numeric)
                staged._expected[command] = numeric
        except BaseException as error:
            try:
                staged.restore()
            except Exception as cleanup:  # noqa: BLE001 - retain cleanup evidence
                raise ScanError(
                    f"Native staging failed: {error}; restoration failed: {cleanup}"
                ) from error
            raise
        return staged
