# Copyright (c) 2021-2026 The University of Texas Southwestern Medical Center.
# All rights reserved. See LICENSE.md for license terms.
"""ASI implementation of the vendor-neutral slab motion interfaces."""

from __future__ import annotations
from dataclasses import asdict, replace
import math
import re
import threading
import time
from typing import Any, Callable, Mapping
from navigate.config.slab_instrument import SlabInstrument
from navigate.model.slab_device_interfaces import SlabStageAdapter, SlabMotionSession
from navigate.model.devices.APIs.asi.scan_protocol import (
    ENC_INT_2_MAX_FRAMES,
    ScanProgram,
    number_assignment,
    parse_version,
)
from navigate.model.devices.APIs.asi.native_raster import (
    compile_native_raster,
    stage_native_raster,
)
from navigate.model.sweep_contract import SweepSpec
from navigate.tools.slab_geometry import SlabPlan, SweepPlan


def _height_travel_window(
    targets: list[float], current: float, configured_span: float, label: str
) -> tuple[float, float]:
    """Validate planned travel and include the current readback within tolerance.

    The configured span reserves 0.5 µm at each end for positioning. Planned
    targets must fit the remaining allowance exactly. Only the current readback
    may extend that span by 0.5 µm. Retain padding around targets and readback
    when space permits; clip only surplus readback padding at the span limit
    so the frozen window never exceeds the configured span.

    Parameters
    ----------
    targets : list[float]
        Planned absolute height targets in micrometers.
    current : float
        Current absolute height readback in micrometers.
    configured_span : float
        Maximum frozen window width, including positioning margins.
    label : str
        Height role or physical-axis name for validation errors.

    Returns
    -------
    tuple[float, float]
        Inclusive lower and upper limits of the frozen travel window.
    """
    tolerance = 0.5
    allowance = configured_span - 2 * tolerance
    if not targets or not all(math.isfinite(v) for v in [current, *targets]):
        raise ValueError(
            f"{label} travel requires finite targets and current readback; "
            f"current readback {current:g} µm, configured travel allowance "
            f"{allowance:g} µm (window {configured_span:g} µm)"
        )
    lower, upper = min(targets), max(targets)
    planned_span = upper - lower
    actual_span = max(upper, current) - min(lower, current)
    if planned_span > allowance or actual_span > allowance + tolerance:
        raise ValueError(
            f"{label} travel exceeds the configured allowance: planned span "
            f"{planned_span:.9g} µm, span including current readback {actual_span:.9g} µm; "
            f"configured travel allowance {allowance:g} µm "
            f"(window {configured_span:g} µm, readback tolerance ±{tolerance:g} µm). "
            f"Targets {lower:.9g} to {upper:.9g} µm; current readback {current:.9g} µm."
        )
    window_lower = min(lower, current) - tolerance
    window_upper = max(upper, current) + tolerance
    if window_upper - window_lower > configured_span:
        if current < lower:
            window_lower = window_upper - configured_span
        else:
            window_upper = window_lower + configured_span
    return window_lower, window_upper


class ASISlabStageAdapter(SlabStageAdapter):
    """Use the existing ASI connection; preserve controller-wide ownership."""

    supports_native_raster = True
    supports_encoder_frame_events = True
    supports_velocity_settling = True
    _ownership_lock = threading.RLock()

    @classmethod
    def max_frames_per_line(cls, stage: Mapping[str, Any]) -> int | None:
        """Apply the Tiger ceiling only to the ENC_INT_2 signal."""
        return ENC_INT_2_MAX_FRAMES if stage["encoder_output"] == "ENC_INT_2" else None

    def __init__(
        self, *, stage: Any, profile: SlabInstrument, controller_exclusive: bool
    ) -> None:
        self.stage, self.profile = stage, profile
        self.config = profile.to_dict()
        self.controller_exclusive = controller_exclusive
        self.tiger = stage.asi_controller
        self.logical = self.config["stage"]["axes"]
        self.axes = tuple(
            str(stage.axes_mapping.get(self.logical[k], "")).upper()
            for k in ("fast", "slow", "height")
        )
        if (
            any(not a or len(a) != 1 or not a.isalpha() for a in self.axes)
            or len(set(self.axes)) != 3
        ):
            raise ValueError("ASI roles must map to three distinct physical motor axes")
        self.fast, self.slow, self.height = self.axes
        self.motion = self.config["motion"]
        self.encoder_output = self.config["stage"]["encoder_output"]
        self.plan = None
        self.height_window_um = None
        self.axis_windows_um = {}
        self.native = False
        self.card = None

    def preflight(self, plan: SlabPlan, *, native: bool) -> None:
        current_axes = tuple(
            str(self.stage.axes_mapping.get(self.logical[k], "")).upper()
            for k in ("fast", "slow", "height")
        )
        if current_axes != self.axes:
            raise ValueError(
                "Mapped physical axes changed; resolve the instrument again"
            )
        if not self.controller_exclusive:
            raise ValueError("Exclusive stage controller ownership required")
        if getattr(self.tiger, "_physical_sweep_owner", None) is not None or getattr(
            self.tiger, "_scan_sessions", {}
        ):
            raise RuntimeError("Previous stage owner requires recovery")
        if any(
            getattr(plan.calibration.roles, k) != self.logical[k] for k in self.logical
        ):
            raise ValueError(
                "Instrument axes disagree with the calibrated acquisition roles"
            )
        quantum = 1000 / self.config["stage"]["encoder_counts_per_mm"]
        if not math.isclose(
            plan.calibration.encoder_step_um or 0, quantum, rel_tol=1e-9
        ):
            raise ValueError("Instrument encoder scale disagrees with calibration")
        if native:
            for sweep in plan.sweeps:
                if sweep.frame_count > ENC_INT_2_MAX_FRAMES:
                    # The ENC_INT_2 staging guard enforces the same firmware
                    # bound. Check it before any preparation can move axes;
                    # geometry-only planning may still describe longer strips.
                    raise ValueError(
                        f"ASI native row {sweep.row_index} requires "
                        f"{sweep.frame_count} frames; the ENC_INT_2 firmware "
                        f"limit is {ENC_INT_2_MAX_FRAMES} frames per row"
                    )
        caps = self.tiger.discover_scan_capabilities(
            self.fast, encoder_output=self.encoder_output, encoder_axis=self.fast
        )
        if caps.encoder_counts_per_mm != self.config["stage"]["encoder_counts_per_mm"]:
            raise ValueError("Stage encoder readback disagrees with configured scale")
        self.card = caps.card_address
        self.native = native
        if native:
            slow = self.tiger.discover_scan_capabilities(
                self.slow, encoder_output=self.encoder_output, encoder_axis=self.fast
            )
            if slow.card_address != caps.card_address or any(
                c.axis_type != "x" for c in (caps, slow)
            ):
                raise ValueError(
                    "ASI native rows require compatible motor axes on one card"
                )
        self._all_axes_idle()
        # Preview is read-only. Preparation will snapshot and disable inputs
        # after claiming the controller, before positioning or camera arming.
        self._manual_input_assignments()
        self._corrections()
        for sweep in plan.sweeps:
            self._validate_targets(plan, sweep)
        height = self.tiger.get_axis_position_um(self.height)
        heights = [height, *(s.height_um for s in plan.sweeps)]
        window = _height_travel_window(
            heights[1:], height, self.motion["max_height_span_um"], "Height"
        )
        if self.height_window_um is not None and not all(
            self.height_window_um[0] <= h <= self.height_window_um[1] for h in heights
        ):
            raise ValueError("Height moved outside the preflight height window")
        self.height_window_um = self.height_window_um or window
        for sweep in plan.sweeps:
            self._validate_targets(plan, sweep)
        self._validate_axis_spans(plan)
        self.plan = plan

    def _run_in_um(self, sweep: SweepPlan) -> float:
        """Return the reserved acceleration and velocity-settling distance."""
        return (
            sweep.speed_um_s
            / 1000
            * (self.motion["acceleration_ms"] + self.settling_time_ms)
        )

    def _validate_axis_spans(self, plan: SlabPlan) -> None:
        """Bind excursion limits to physical motors, independently of role names."""
        for axis, span in self.motion["axis_max_span_um"].items():
            if axis not in self.tiger.default_axes_sequence:
                raise ValueError(f"Unknown physical axis in travel policy: {axis}")
            values = [self.tiger.get_axis_position_um(axis)]
            for sweep in plan.sweeps:
                if axis == self.fast:
                    end = sweep.fast_start_um + math.copysign(
                        (sweep.frame_count - 0.5) * abs(sweep.signed_step_um),
                        sweep.signed_step_um,
                    )
                    margin = self._run_in_um(sweep) + self.motion["extra_margin_um"]
                    values.extend(
                        (
                            min(sweep.fast_start_um, end) - margin,
                            max(sweep.fast_start_um, end) + margin,
                        )
                    )
                elif axis == self.slow:
                    margin = self.motion["extra_margin_um"] if self.native else 0
                    values.extend((sweep.slow_um - margin, sweep.slow_um + margin))
                elif axis == self.height:
                    values.append(sweep.height_um)
            if axis == self.height:
                window = _height_travel_window(
                    values[1:], values[0], span, f"Physical {axis}"
                )
            elif (
                not all(math.isfinite(v) for v in values)
                or max(values) - min(values) > span - 1
            ):
                raise ValueError(
                    f"Physical {axis} travel exceeds its configured maximum span"
                )
            else:
                window = (min(values) - 0.5, max(values) + 0.5)
            old = self.axis_windows_um.get(axis)
            if old is not None and not all(old[0] <= v <= old[1] for v in values):
                raise ValueError(
                    f"Physical {axis} moved outside the frozen travel window"
                )
            self.axis_windows_um[axis] = old or window

    def check_position(self, axis: str, position: float) -> None:
        """Enforce declared physical-axis windows during moves and readbacks."""
        window = self.axis_windows_um.get(axis)
        if not math.isfinite(position) or (
            window is not None and not window[0] <= position <= window[1]
        ):
            raise RuntimeError(f"Physical {axis} exceeded its frozen travel window")

    def create_session(
        self, specs: tuple[SweepSpec, ...], evidence: dict[str, Any]
    ) -> SlabMotionSession:
        if self.plan is None:
            raise RuntimeError("Preflight stage before creating a motion session")
        return ASISlabMotion(self, specs, evidence)

    def confirmed_context(self) -> dict[str, Any]:
        return {
            "axis_bindings": dict(zip(("fast", "slow", "height"), self.axes)),
            "height_window_um": self.height_window_um,
            "axis_travel_windows_um": dict(self.axis_windows_um),
            "encoder_card": self.card,
            "end_position_policy": "Fast returns after success; native row returns to first row; height stays at last height",
        }

    def _corrections(self) -> None:
        for command in (f"OS {self.fast}?", f"BACKLASH {self.fast}?"):
            if number_assignment(self.tiger._scan_exchange(command), self.fast) != 0:
                raise RuntimeError(
                    "Scope profile requires saved zero fast-axis corrections"
                )
        info = self.tiger._scan_exchange(f"INFO {self.fast}", multiline=True)
        for name in ("enc_backlash", "enc_overshoot"):
            match = re.search(rf"{name}\s*:\s*(-?\d+)", info)
            if match is None or int(match[1]) != 0:
                raise RuntimeError(f"Unconfirmed zero internal {name}")

    def _all_axes_idle(self) -> None:
        self._check_idle_except()

    def _check_idle_except(self, settling_axis: str | None = None) -> bool:
        """Require confirmed idle, allowing only an owned axis to finish settling."""
        idle = True
        axes = self.tiger.default_axes_sequence
        if not axes:
            raise RuntimeError("Tiger axis inventory unavailable")
        for axis in axes:
            reply = self.tiger._scan_exchange(f"RS {axis}?")
            if axis == settling_axis and reply == ":A B":
                idle = False
            elif reply != ":A N":
                raise RuntimeError(f"Tiger {axis} is busy or unreadable")
        return idle

    def _manual_input_assignments(self) -> dict[str, int]:
        """Read restorable manual-input assignments, not joystick presence."""
        assignments = {}
        with self.tiger.scan_transaction():
            for axis in self.axes:
                value = number_assignment(self.tiger._scan_exchange(f"J {axis}?"), axis)
                if not math.isfinite(value) or not value.is_integer():
                    raise RuntimeError(f"Invalid Tiger {axis} joystick assignment")
                assignments[axis] = int(value)
        return assignments

    def _manual_inputs_disabled(self) -> None:
        """Verify manual motion sources remain disabled for exclusive scans."""
        for axis, value in self._manual_input_assignments().items():
            if value != 0:
                raise RuntimeError(
                    f"Tiger {axis} joystick input is not disabled for physical slab acquisition"
                )

    def _limits(self, plan: SlabPlan, role: str) -> tuple[float, float]:
        """Intersect calibrated travel with configured stage limits."""
        lo, hi = plan.calibration.axis(role).limits_um
        return (
            max(lo, getattr(self.stage, f"{role}_min", lo)),
            min(hi, getattr(self.stage, f"{role}_max", hi)),
        )

    def _validate_targets(self, plan: SlabPlan, sweep: SweepPlan) -> None:
        """Reject any unsafe sweep before the first move in the slab."""
        roles = plan.calibration.roles
        for role, target in (
            (roles.slow, sweep.slow_um),
            (roles.height, sweep.height_um),
        ):
            lo, hi = self._limits(plan, role)
            if not math.isfinite(target) or not lo + 0.5 <= target <= hi - 0.5:
                raise ValueError(f"Physical {role} target exceeds configured limits")
        end = sweep.fast_start_um + math.copysign(
            (sweep.frame_count - 0.5) * abs(sweep.signed_step_um), sweep.signed_step_um
        )
        lo, hi = self._limits(plan, roles.fast)
        margin = self._run_in_um(sweep) + self.motion["extra_margin_um"]
        if not all(math.isfinite(v) for v in (sweep.fast_start_um, end)) or (
            min(sweep.fast_start_um, end) - margin < lo
            or max(sweep.fast_start_um, end) + margin > hi
        ):
            raise ValueError("Physical scan envelope exceeds configured limits")


class ASISlabMotion(SlabMotionSession):
    """Retain every changed setting and the stage lease through cleanup failures."""

    def __init__(
        self,
        backend: ASISlabStageAdapter,
        specs: tuple[SweepSpec, ...],
        evidence: dict[str, Any],
    ) -> None:
        self.backend, self.specs, self.spec = backend, specs, specs[0]
        self.tiger = backend.tiger
        self.fast, self.slow, self.height = backend.axes
        self.motion = backend.motion
        self.evidence = evidence
        self.scan = None
        self.saved_t = self.origin_um = None
        self._claimed = self._stage_stopped = self._stage_restored = False
        self._natural = self._returned = False
        self._position_speed_saved = None
        self._transition_saved = {}
        self.fixed_axes = False
        self.transition_axes: frozenset[str] = frozenset()
        self.approach_lead_um = 0.0
        self.retrace_percent: float | None = None
        self._saved_retrace: float | None = None
        self._manual_inputs_saved: dict[str, int] = {}
        self._check_cancel = lambda: None
        self.allow_return = False

    def set_cancel_check(self, check: Callable[[], None]) -> None:
        """Bind cancellation for blocking positioning.

        Parameters
        ----------
        check : callable
            Coordinator check that raises its cancellation exception on request.
        """
        self._check_cancel = check

    def _busy(self, axis: str | None = None) -> bool:
        axis = axis or self.fast
        reply = self.tiger._scan_exchange(f"RS {axis}?")
        if reply not in (":A N", ":A B"):
            raise RuntimeError(f"Unconfirmed {axis} busy response: {reply!r}")
        return reply == ":A B"

    def _wait_position(
        self,
        target: float,
        *,
        start: float,
        timeout: float = 5,
        axis: str | None = None,
    ) -> None:
        axis = axis or self.fast
        lo, hi = sorted((start, target))
        deadline, stable = time.monotonic() + timeout, None
        while True:
            self._check_cancel()
            position, busy = self.tiger.get_axis_position_um(axis), self._busy(axis)
            self.backend.check_position(axis, position)
            now = time.monotonic()
            sample = {"time": now, "position_um": position, "busy": busy}
            if axis == self.fast:
                self.evidence["return_samples"].append(sample)
            else:
                self.evidence["transitions"][-1]["samples"].append(sample)
                if (
                    axis == self.height
                    and not self.backend.height_window_um[0]
                    <= position
                    <= self.backend.height_window_um[1]
                ):
                    raise RuntimeError(
                        "Height axis exceeded the preflight height window"
                    )
            if (
                not math.isfinite(position)
                or not lo - 0.500001 <= position <= hi + 0.500001
            ):
                raise RuntimeError("Position correction exceeded its commanded segment")
            if not busy and abs(position - target) <= 0.300001:
                stable = now if stable is None else stable
                if now - stable >= 0.2:
                    return
            else:
                stable = None
            if now >= deadline:
                raise TimeoutError("Position correction did not settle")
            time.sleep(0.01)

    def prepare(self) -> None:
        b = self.backend
        with b._ownership_lock, self.tiger.scan_transaction():
            if getattr(self.tiger, "_physical_sweep_owner", None) is not None:
                raise RuntimeError("Tiger controller already has a sweep owner")
            # Reject foreign prepared owners before claiming cleanup authority.
            # Otherwise a failed prepare could HALT somebody else's moving scan.
            if getattr(self.tiger, "_scan_sessions", {}):
                raise RuntimeError("Tiger has another prepared scan owner")
            self.tiger._physical_sweep_owner = self
            self._claimed = True
        b._all_axes_idle()
        self._disable_manual_inputs()
        b._corrections()
        self._verify_stationary()
        self.origin_um = self.tiger.get_axis_position_um(self.fast)
        sweep = self.spec.sweep
        b._validate_targets(b.plan, sweep)
        # Reject an externally changed height before moving even the row axis.
        height = self.tiger.get_axis_position_um(self.height)
        if not b.height_window_um[0] <= height <= b.height_window_um[1]:
            raise ValueError("Height axis moved outside the preflight height window")
        for axis, target in (
            (self.slow, sweep.slow_um),
            (self.height, sweep.height_um),
        ):
            self._check_cancel()
            position = self.tiger.get_axis_position_um(axis)
            if axis == self.height and not all(
                b.height_window_um[0] <= value <= b.height_window_um[1]
                for value in (position, target)
            ):
                raise ValueError(
                    "Height axis moved outside the preflight height window"
                )
            if not math.isfinite(position):
                raise RuntimeError(f"Nonfinite Tiger {axis} transition position")
            if abs(position - target) > 0.3 + 1e-9:
                if self.fixed_axes and axis not in self.transition_axes:
                    raise ValueError(f"Fixed {axis} differs from the current position")
                self._move_transition(axis, target, start=position)
        self.evidence["armed_positions_um"] = {
            axis: self.tiger.get_axis_position_um(axis)
            for axis in (self.slow, self.height)
        }
        for axis, target in (
            (self.slow, sweep.slow_um),
            (self.height, sweep.height_um),
        ):
            actual = self.evidence["armed_positions_um"][axis]
            if not math.isfinite(actual) or abs(actual - target) > 0.300001:
                raise RuntimeError(f"Tiger {axis} target not confirmed before arming")
        self._prepare_scan()

    def _prepare_scan(self) -> None:
        b = self.backend
        caps = self.tiger.discover_scan_capabilities(
            self.fast, encoder_output=b.encoder_output, encoder_axis=self.fast
        )
        if getattr(self.tiger, "_scan_sessions", {}):
            raise RuntimeError("Tiger has another prepared scan owner")
        if self.fixed_axes:
            # Crossing the previous ENSYNC position on the way to the
            # approach can produce early SYNC and suppress the first pulse.
            # Reset before *any* fast move, while the NI tasks are unarmed.
            version = parse_version(caps.firmware_version)
            if version is None or version < (3, 46):
                raise RuntimeError(
                    "Paired SYNC reset requires Tiger firmware 3.46 or newer"
                )
            with self.tiger.scan_transaction():
                if self.tiger.scan_state(caps) != "I" or self._busy():
                    raise RuntimeError(
                        "Tiger must be idle before the paired SYNC reset"
                    )
                self.tiger._scan_ack(f"ES {self.fast}-")
                self.evidence["fast_sync_reset_before_approach"] = True
        if b.native:
            self._prepare_native_scan()
            return
        self.saved_t = number_assignment(
            self.tiger._scan_exchange(f"{self.backend.card}SCANV T?"), "T"
        )
        self.tiger._scan_ack(f"{self.backend.card}SCANV T=0")
        sweep = self.spec.sweep
        end = sweep.fast_start_um + math.copysign(
            (sweep.frame_count - 0.5) * abs(sweep.signed_step_um), sweep.signed_step_um
        )
        limits = b._limits(b.plan, b.logical["fast"])
        program = ScanProgram(
            sweep.fast_start_um / 1000,
            end / 1000,
            sweep.speed_um_s / 1000,
            tuple(value / 1000 for value in limits),
            encoder_divider=round(
                abs(sweep.signed_step_um) / b.plan.calibration.encoder_step_um
            ),
            acceleration_ms=self.motion["acceleration_ms"],
            settling_ms=b.settling_time_ms,
            extra_margin_mm=self.motion["extra_margin_um"] / 1000,
            expected_encoder_pulses=sweep.frame_count,
        )
        program = self._encoder_aligned_program(program)
        margin_um = b._run_in_um(sweep) + self.motion["extra_margin_um"]
        low, high = sorted((program.start_mm * 1000, program.stop_mm * 1000))
        if low - margin_um < limits[0] or high + margin_um > limits[1]:
            raise ValueError("Physical scan envelope exceeds configured limits")
        self._prepare_approach()
        try:
            self.scan = self.tiger.prepare_scan(caps, program)
            if self.fixed_axes:
                self.evidence["physical_fast_program"] = asdict(program)
        except BaseException:
            candidate = getattr(self.tiger, "_scan_sessions", {}).get(self.backend.card)
            if candidate is not None and candidate.program is program:
                self.scan = candidate
            raise

    def _encoder_aligned_program(self, program: ScanProgram) -> ScanProgram:
        """Place paired SCANR endpoints on the measured encoder lattice.

        Sub-count coordinates can round twice in the controller, especially
        far from zero. Apply one common displacement to the line so its
        pitch, direction, pulse count and terminal margin all stay unchanged.
        The ordinary endpoint and pulse readback checks still apply.
        """
        if not self.fixed_axes:
            return program
        resolution = self.backend.config["stage"]["encoder_counts_per_mm"]
        start = round(program.start_mm * resolution) / resolution
        shift = start - program.start_mm
        if abs(shift) > 5e-6 + 1e-12:
            raise RuntimeError("Fast endpoint would move more than 5 nm")
        self.evidence["fast_axis_command_quantization"] = {
            "encoder_counts_per_mm": resolution,
            "requested_start_mm": program.start_mm,
            "commanded_start_mm": start,
            "shift_um": 1000 * shift,
        }
        return replace(program, start_mm=start, stop_mm=program.stop_mm + shift)

    def _prepare_approach(self) -> None:
        """Set the same verified retrace policy before either scan mode."""
        if self.retrace_percent is not None:
            self._saved_retrace = self._read_retrace()
            self.evidence["retrace_percent"] = {
                "original": self._saved_retrace,
                "requested": self.retrace_percent,
            }
            self._set_retrace(self.retrace_percent)
        self._position_for_scan()

    def _read_retrace(self) -> float:
        """Read the addressed Tiger card's retrace percentage."""
        value = number_assignment(
            self.tiger._scan_exchange(f"{self.backend.card}SCANR R?"), "R"
        )
        if not 0 <= value <= 100:
            raise RuntimeError("Invalid Tiger retrace percentage")
        return value

    def _set_retrace(self, percent: float) -> None:
        """Require a confirmed write, including during recovery."""
        self.tiger._scan_ack(f"{self.backend.card}SCANR R={percent:.6f}")
        if self._read_retrace() != percent:
            raise RuntimeError("Tiger retrace readback mismatch")

    def _position_for_scan(self) -> None:
        """Approach from the settling side before enabling encoder receivers."""
        sweep = self.spec.sweep
        # Pre-position at the start of the full ramp and settling travel.
        # Omitting the ramp still leaves a reversal just after arming, which
        # can cause premature SYNC and a missing first ENC_INT_2 pulse.
        distance = 0.0
        if self.backend.encoder_output == "ENC_INT_2" and self.backend.settling_time_ms:
            if not 0 <= self.approach_lead_um <= self.motion["extra_margin_um"]:
                raise ValueError("Scan approach lead exceeds the reserved margin")
            distance = self.backend._run_in_um(sweep) + self.approach_lead_um
        target = sweep.fast_start_um - math.copysign(distance, sweep.signed_step_um)
        if self.fixed_axes:
            # Compare paired approach readbacks on the Tiger's 0.1 µm grid.
            # Round outward so the settling lead never gets shortened.
            target = (math.floor if sweep.signed_step_um > 0 else math.ceil)(
                target * 10
            ) / 10
            if (
                abs(target - sweep.fast_start_um)
                > self.backend._run_in_um(sweep) + self.motion["extra_margin_um"]
            ):
                raise ValueError("Rounded scan approach exceeds the reserved margin")
        self.backend.check_position(self.fast, target)
        lo, hi = self.backend._limits(self.backend.plan, self.backend.logical["fast"])
        if not lo <= target <= hi:
            raise ValueError("Tiger scan approach exceeds fast-axis limits")
        start = self.tiger.get_axis_position_um(self.fast)
        self.backend.check_position(self.fast, start)
        self.evidence["fast_approach"] = {
            "start_um": start,
            "target_um": target,
            "imaging_start_um": sweep.fast_start_um,
        }
        if abs(start - target) > 0.300001:
            self._move_position(target, start=start)
        if self.fixed_axes:
            self._settle_pair_approach(target)
            self.evidence["fast_approach"].update(
                run_in_um=self.backend._run_in_um(sweep),
                requested_lead_um=self.approach_lead_um,
            )
        self._verify_approach()

    def _settle_pair_approach(self, target: float) -> None:
        """Reserve 0.1 µm for drift while both cameras arm.

        Permit one slow correction before preparing the scan. Once the
        scan is prepared, every remaining approach check is read-only.
        """
        approach = self.evidence["fast_approach"]
        approach["corrections"] = 0
        moved_row = any(
            t["axis"] == self.slow for t in self.evidence.get("transitions", ())
        )
        for attempt in range(2):
            deadline = time.monotonic() + 0.75
            timeout = deadline + 5.0
            while True:
                self._check_cancel()
                if moved_row:
                    # The loaded servo can briefly re-enter busy after its first
                    # idle indication. Never launch until idle is continuous.
                    idle = self.backend._check_idle_except(self.slow)
                    for axis, expected in (
                        (self.slow, self.spec.sweep.slow_um),
                        (self.height, self.spec.sweep.height_um),
                    ):
                        value = self.tiger.get_axis_position_um(axis)
                        self.backend.check_position(axis, value)
                        if not math.isclose(
                            value, expected, abs_tol=0.300001, rel_tol=0
                        ):
                            raise RuntimeError(f"Tiger {axis} drift during approach")
                    if not idle:
                        approach["row_busy_polls"] = (
                            approach.get("row_busy_polls", 0) + 1
                        )
                        deadline = time.monotonic() + 0.75
                        if deadline > timeout:
                            raise RuntimeError(
                                "Tiger row did not settle during approach"
                            )
                else:
                    self.backend._all_axes_idle()
                actual = self.tiger.get_axis_position_um(self.fast)
                self.backend.check_position(self.fast, actual)
                approach["readback_um"] = actual
                if not math.isfinite(actual) or abs(actual - target) > 0.500001:
                    raise RuntimeError(
                        "Tiger drift outside the approach correction window"
                    )
                if moved_row and not idle:
                    time.sleep(0.025)
                    continue
                if abs(actual - target) > 0.200001:
                    break
                if time.monotonic() >= deadline:
                    return
                time.sleep(0.025)
            if not attempt:
                self._check_cancel()
                self.backend._manual_inputs_disabled()
                approach["corrections"] = 1
                self._move_position(target, start=actual)
        raise RuntimeError(
            f"Tiger approach did not settle at {target:g} µm (read {actual:g} µm)"
        )

    def _verify_approach(self) -> None:
        """Reject drift back toward the scan boundary before triggering."""
        approach = self.evidence["fast_approach"]
        position = self.tiger.get_axis_position_um(self.fast)
        self.backend.check_position(self.fast, position)
        approach["readback_um"] = position
        if (
            not math.isfinite(position)
            or abs(position - approach["target_um"]) > 0.300001
        ):
            raise RuntimeError(
                f"Tiger fast axis is outside its scan approach tolerance: "
                f"read {position:g} µm, expected {approach['target_um']:g} ± 0.3 µm"
            )
        if self.fixed_axes and self.approach_lead_um:
            direction = math.copysign(1, self.spec.sweep.signed_step_um)
            lead = (
                direction * (approach["imaging_start_um"] - position)
                - approach["run_in_um"]
            )
            approach["measured_lead_um"] = lead
            if not 0 < lead <= self.motion["extra_margin_um"]:
                raise RuntimeError("Tiger readback outside reserved approach margin")

    def _verify_stationary(self, timeout: float = 5) -> None:
        deadline, stable, previous = time.monotonic() + timeout, None, None
        while True:
            self.backend._all_axes_idle()
            position = tuple(
                self.tiger.get_axis_position_um(axis) for axis in self.backend.axes
            )
            for axis, value in zip(self.backend.axes, position):
                self.backend.check_position(axis, value)
            if not all(math.isfinite(value) for value in position):
                raise RuntimeError("Nonfinite Tiger position")
            now = time.monotonic()
            if previous is not None and all(
                abs(value - prior) <= 0.100001
                for value, prior in zip(position, previous)
            ):
                stable = now if stable is None else stable
                if now - stable >= 0.2:
                    self._stage_stopped = True
                    return
            else:
                stable, previous = None, position
            if now >= deadline:
                raise TimeoutError("Stationary motor position unconfirmed")
            time.sleep(0.01)

    def _disable_manual_inputs(self) -> None:
        """Snapshot all selected inputs before any temporary assignment write."""
        with self.tiger.scan_transaction():
            self._manual_inputs_saved = self.backend._manual_input_assignments()
            self.evidence["manual_inputs"] = {
                "saved_assignments": dict(self._manual_inputs_saved),
            }
            for axis, value in self._manual_inputs_saved.items():
                if value != 0:
                    self.tiger._scan_ack(f"J {axis}=0")
            self.backend._manual_inputs_disabled()
            self.evidence["manual_inputs"]["disabled_verified"] = True

    def _restore_manual_inputs(self) -> None:
        """Restore exact assignments at release; retain the snapshot on failure."""
        if not self._manual_inputs_saved:
            return
        if not self._stage_stopped:
            raise RuntimeError("Confirm motor stop before restoring joystick inputs")
        if getattr(self.tiger, "_physical_sweep_owner", None) is not self:
            raise RuntimeError("Joystick restoration requires the original stage owner")
        with self.tiger.scan_transaction():
            try:
                current = self.backend._manual_input_assignments()
                for axis, value in self._manual_inputs_saved.items():
                    if current[axis] != value:
                        self.tiger._scan_ack(f"J {axis}={value}")
                restored = self.backend._manual_input_assignments()
                if restored != self._manual_inputs_saved:
                    raise RuntimeError("Tiger joystick restoration readback mismatch")
            except Exception as error:
                # A partial restoration must not invite manual motion while
                # cleanup remains unresolved. Keep every original assignment
                # for recovery, including writes whose acknowledgements failed.
                failures = []
                for axis in self._manual_inputs_saved:
                    try:
                        self.tiger._scan_ack(f"J {axis}=0")
                    except Exception as disable_error:
                        failures.append(f"{axis}: {disable_error}")
                try:
                    self.backend._manual_inputs_disabled()
                except Exception as verify_error:
                    failures.append(str(verify_error))
                detail = (
                    "; disabling inputs also failed: " + "; ".join(failures)
                    if failures
                    else ""
                )
                raise RuntimeError(
                    f"Tiger joystick restoration failed: {error}{detail}"
                ) from error
            self.evidence["manual_inputs"]["restored_assignments"] = restored
            self._manual_inputs_saved.clear()

    def stop(self, *, natural: bool) -> None:
        self._natural = natural
        if not self._claimed:
            return
        self._stage_stopped = False
        if self.scan is not None and not self.scan.closed:
            if self._natural:
                self.scan.wait_until_stopped()
            else:
                self.allow_return = False
                self.evidence["host_stop_issued"] = True
                self.scan.stop(allow_controller_halt=self.backend.controller_exclusive)
        else:
            with self.tiger.scan_transaction():
                if any(
                    owner is not self.scan
                    for owner in getattr(self.tiger, "_scan_sessions", {}).values()
                ):
                    raise RuntimeError(
                        "Cannot stop controller with another prepared scan owner"
                    )
                self.tiger.resynchronize_scan_replies(timeout_s=0.5)
                if any(self._busy(axis) for axis in self.tiger.default_axes_sequence):
                    self.allow_return = False
                    self.evidence["host_stop_issued"] = True
                    self.tiger._scan_ack("HALT")
                    self.tiger.resynchronize_scan_replies(timeout_s=0.5)
        self._verify_stationary()

    def restore(self) -> None:
        if self._stage_restored:
            return
        if not self._claimed:
            self._stage_restored = True
            return
        if not self._stage_stopped:
            raise RuntimeError("Stage stop is unconfirmed; settings remain reserved")
        if self.scan is not None:
            self.scan.restore()
        if self._saved_retrace is not None:
            self._set_retrace(self._saved_retrace)
            self.evidence["retrace_percent"]["restored"] = self._saved_retrace
            self._saved_retrace = None
        self._restore_position_speed()
        self._restore_transition_settings()
        if self.saved_t is not None:
            self.tiger._scan_ack(f"{self.backend.card}SCANV T={self.saved_t:.6f}")
            actual = number_assignment(
                self.tiger._scan_exchange(f"{self.backend.card}SCANV T?"), "T"
            )
            if actual != self.saved_t and self.saved_t == 0.03631 and actual == 0.03630:
                self.tiger._scan_ack(f"{self.backend.card}SCANV T=0.036311")
            if (
                number_assignment(
                    self.tiger._scan_exchange(f"{self.backend.card}SCANV T?"), "T"
                )
                != self.saved_t
            ):
                raise RuntimeError("Tiger settling restoration failed")
        if self._claimed:
            self.backend._corrections()
        self._stage_restored = True

    def _restore_transition_settings(self) -> None:
        """Retain row/height settings until stopped and verified restored."""
        if self._transition_saved and not self._stage_stopped:
            raise RuntimeError(
                "Confirm motor stop before restoring transition settings"
            )
        for axis, values in list(self._transition_saved.items()):
            for command, saved in values.items():
                self.tiger._scan_ack(f"{command} {axis}={saved:.6f}")
                actual = number_assignment(
                    self.tiger._scan_exchange(f"{command} {axis}?"), axis
                )
                tolerance = 0.00015 if axis == self.height and command == "S" else 1e-8
                if not math.isclose(actual, saved, rel_tol=0.0, abs_tol=tolerance):
                    raise RuntimeError(f"Tiger {axis} {command} restoration mismatch")
            del self._transition_saved[axis]

    def _move_transition(self, axis: str, target: float, *, start: float) -> None:
        """Move a row/height with outputs dark and temporary zero corrections."""
        role = (
            self.backend.plan.calibration.roles.slow
            if axis == self.slow
            else self.backend.plan.calibration.roles.height
        )
        lo, hi = self.backend._limits(self.backend.plan, role)
        if not all(math.isfinite(v) and lo <= v <= hi for v in (start, target)):
            raise ValueError(f"Tiger {axis} transition exceeds configured limits")
        saved = {
            command: number_assignment(
                self.tiger._scan_exchange(f"{command} {axis}?"), axis
            )
            for command in ("S", "BACKLASH", "OS")
        }
        if not all(math.isfinite(v) for v in saved.values()) or saved["S"] <= 0:
            raise RuntimeError(f"Invalid Tiger {axis} settings snapshot")
        self._transition_saved[axis] = saved
        for command in ("BACKLASH", "OS"):
            self.tiger._scan_ack(f"{command} {axis}=0")
            if (
                number_assignment(self.tiger._scan_exchange(f"{command} {axis}?"), axis)
                != 0
            ):
                raise RuntimeError(f"Tiger {axis} zero {command} unconfirmed")
        info = self.tiger._scan_exchange(f"INFO {axis}", multiline=True)
        for name in ("enc_backlash", "enc_overshoot"):
            match = re.search(rf"{name}\s*:\s*(-?\d+)", info)
            if match is None or int(match[1]) != 0:
                raise RuntimeError(f"Tiger {axis} zero {name} unconfirmed")
        speed = min(
            saved["S"],
            self.motion[
                "height_speed_um_s" if axis == self.height else "row_speed_um_s"
            ]
            / 1000,
        )
        if self.fixed_axes and axis == self.slow and abs(start - target) <= 1:
            # A submicron correction at the ordinary 100 µm/s row speed
            # overshot the commanded segment on the loaded Tiger.
            speed = min(speed, 0.010)
        self.tiger._scan_ack(f"S {axis}={speed:.6f}")
        actual = number_assignment(self.tiger._scan_exchange(f"S {axis}?"), axis)
        if not 0 < actual <= speed + 0.00015 or abs(actual - speed) > 0.00015:
            raise RuntimeError(f"Tiger {axis} transition speed mismatch")
        self.evidence.setdefault("transitions", []).append(
            {
                "axis": axis,
                "start_um": start,
                "target_um": target,
                "speed_mm_s": actual,
                "saved_settings": saved,
                "samples": [],
            }
        )
        self._check_cancel()
        self._stage_stopped = False
        self.tiger.move_axis(axis, target * 10)
        self._wait_position(
            target,
            start=start,
            # A finely tuned slow axis can spend several seconds settling
            # after reaching its target. Keep checking Cancel, busy, position
            # and excursion bounds throughout this finite settling allowance.
            timeout=abs(target - start) / (actual * 1000) + 10,
            axis=axis,
        )
        self._stage_stopped = True
        self._restore_transition_settings()

    def _restore_position_speed(self) -> None:
        """Restore a temporary move speed only after confirmed motor stop."""
        if self._position_speed_saved is None:
            return
        if not self._stage_stopped:
            raise RuntimeError("Confirm motor stop before restoring position speed")
        saved = self._position_speed_saved
        self.tiger._scan_ack(f"S {self.fast}={saved:.6f}")
        actual = number_assignment(
            self.tiger._scan_exchange(f"S {self.fast}?"), self.fast
        )
        if not math.isclose(actual, saved, rel_tol=0.0, abs_tol=1e-8):
            raise RuntimeError("Position speed restoration readback mismatch")
        self._position_speed_saved = None

    def _move_position(self, target: float, *, start: float) -> None:
        """Use a checked slow approach/return without changing saved tuning."""
        saved = number_assignment(
            self.tiger._scan_exchange(f"S {self.fast}?"), self.fast
        )
        if not math.isfinite(saved) or saved <= 0:
            raise RuntimeError("Invalid position speed readback")
        self._position_speed_saved = saved
        speed = min(
            saved, self.motion["return_speed_um_s"] / 1000
        )  # mm/s; avoid the rapid-return servo excursion.
        self.tiger._scan_ack(f"S {self.fast}={speed:.6f}")
        actual = number_assignment(
            self.tiger._scan_exchange(f"S {self.fast}?"), self.fast
        )
        if not math.isclose(actual, speed, rel_tol=0.0, abs_tol=1e-8):
            raise RuntimeError("Position speed readback mismatch")
        self.evidence.setdefault("position_moves", []).append(
            {"start_um": start, "target_um": target, "speed_mm_s": actual}
        )
        self._check_cancel()
        self._stage_stopped = False
        self.tiger.move_axis(self.fast, target * 10)
        self._wait_position(
            target, start=start, timeout=abs(target - start) / (actual * 1000) + 5
        )
        self._stage_stopped = True
        self._restore_position_speed()

    def restore_pair_row(self) -> None:
        """Correct only submicron retrace drift after a successful paired scan."""
        if not (
            self.fixed_axes
            and self._natural
            and self._stage_stopped
            and self._stage_restored
            and self._claimed
        ):
            raise RuntimeError("Pair row correction requires a stopped, restored scan")
        sweep = self.spec.sweep
        self.backend._all_axes_idle()
        self.backend._manual_inputs_disabled()
        z = self.tiger.get_axis_position_um(self.height)
        self.backend.check_position(self.height, z)
        if not math.isclose(z, sweep.height_um, rel_tol=0, abs_tol=0.300001):
            raise ValueError("Height changed before pair return")
        y = self.tiger.get_axis_position_um(self.slow)
        self.backend.check_position(self.slow, y)
        delta = abs(y - sweep.slow_um)
        self.evidence["row_after_retrace_um"] = y
        if delta <= 0.300001:
            return
        samples = self.evidence.get("imaging_row_range_um")
        if (
            delta > 0.500001
            or not samples
            or any(
                not math.isclose(v, sweep.slow_um, rel_tol=0, abs_tol=0.300001)
                for v in samples
            )
        ):
            raise RuntimeError("Fixed row drift cannot be attributed to retrace")
        self._check_cancel()
        self._stage_restored = False
        self._move_transition(self.slow, sweep.slow_um, start=y)
        self._stage_restored = True

    def finalize_position(self, *, success: bool) -> None:
        """Return only after the coordinator durably closes a successful writer."""
        if not success or not self._natural or self._returned:
            return
        if not self._stage_restored:
            raise RuntimeError("Restore stage before return")
        self._verify_stationary()
        self.allow_return = True
        self._stage_restored = False
        position = self.tiger.get_axis_position_um(self.fast)
        self.evidence["return_start_um"] = position
        self.evidence["return_samples"] = []
        if abs(position - self.origin_um) > 0.3:
            # The saved sweep is complete. Finish this bounded, guarded return
            # and restore speed before honoring Cancel between sweeps.
            check = self._check_cancel
            self._check_cancel = lambda: None
            try:
                self._move_position(self.origin_um, start=position)
            finally:
                self._check_cancel = check
        self._returned = True
        samples = self.evidence["return_samples"]
        self.evidence["return_final_error_um"] = (
            self.tiger.get_axis_position_um(self.fast) - self.origin_um
        )
        if samples:
            positions = [sample["position_um"] for sample in samples]
            lo, hi = sorted((self.evidence["return_start_um"], self.origin_um))
            self.evidence["return_outside_segment_um"] = max(
                0.0, lo - min(positions), max(positions) - hi
            )
        else:
            self.evidence["return_outside_segment_um"] = 0.0
        self.backend._corrections()
        self._stage_restored = True

    def _prepare_native_scan(self) -> None:
        plan = self.backend.plan
        # A fixed-height pass can have one active arm or two. Use the
        # frozen camera schedule to group sweeps into physical lines.
        width = 2 if len(plan.view_timings) == 2 else 1
        indices = {s.sweep_id: i for i, s in enumerate(plan.sweeps)}
        groups = tuple(
            tuple(indices[s.sweep.sweep_id] for s in self.specs[i : i + width])
            for i in range(0, len(self.specs), width)
        )
        program = compile_native_raster(plan, groups)
        program = replace(
            program,
            fast=replace(
                program.fast,
                acceleration_ms=self.motion["acceleration_ms"],
                settling_ms=self.backend.settling_time_ms,
                extra_margin_mm=self.motion["extra_margin_um"] / 1000,
                travel_limits_mm=tuple(
                    v / 1000
                    for v in self.backend._limits(plan, plan.calibration.roles.fast)
                ),
            ),
            slow_travel_limits_mm=tuple(
                v / 1000
                for v in self.backend._limits(plan, plan.calibration.roles.slow)
            ),
        )
        program = replace(program, fast=self._encoder_aligned_program(program.fast))
        fast = self.tiger.discover_scan_capabilities(
            self.fast,
            encoder_output=self.backend.encoder_output,
            encoder_axis=self.fast,
        )
        slow = self.tiger.discover_scan_capabilities(
            self.slow,
            encoder_output=self.backend.encoder_output,
            encoder_axis=self.fast,
        )
        resolution = slow.encoder_counts_per_mm
        if resolution is None or not math.isfinite(resolution) or resolution <= 0:
            raise RuntimeError("Native slow-axis encoder resolution is unavailable")
        requested_slow = program.slow_positions_mm
        # Tiger stores an integer encoder increment between rows. Rounding
        # only the endpoints leaves fractional increments for >2 rows, and
        # SCANV then reports a different final endpoint. Quantize the origin
        # and increment explicitly; preserve the requested geometry separately.
        first_count = round(requested_slow[0] * resolution)
        step_count = round(
            (requested_slow[-1] - requested_slow[0])
            * resolution
            / (len(requested_slow) - 1)
        )
        commanded_slow = tuple(
            (first_count + step_count * i) / resolution
            for i in range(len(requested_slow))
        )
        program = replace(program, slow_positions_mm=commanded_slow)
        self.evidence["slow_axis_command_quantization"] = {
            "encoder_counts_per_mm": resolution,
            "step_encoder_counts": step_count,
            "requested_positions_um": [v * 1000 for v in requested_slow],
            "commanded_positions_um": [v * 1000 for v in commanded_slow],
            "max_error_um": max(
                abs(a - b) * 1000 for a, b in zip(requested_slow, commanded_slow)
            ),
        }
        self.saved_t = number_assignment(
            self.tiger._scan_exchange(f"{self.backend.card}SCANV T?"), "T"
        )
        # Snapshot zero in the prepared scan, as in the independent-row path.
        # The outer session restores the original value with the verified Tiger
        # decimal-rounding workaround after all motion settings are restored.
        self.tiger._scan_ack(f"{self.backend.card}SCANV T=0")
        self._prepare_approach()
        saved = {
            k: number_assignment(
                self.tiger._scan_exchange(f"{k} {self.slow}?"), self.slow
            )
            for k in ("S", "BACKLASH", "OS")
        }
        if not all(math.isfinite(v) for v in saved.values()) or saved["S"] <= 0:
            raise RuntimeError("Invalid native slow-axis settings snapshot")
        self._transition_saved[self.slow] = saved
        for key, value in (
            ("S", min(saved["S"], self.motion["row_speed_um_s"] / 1000)),
            ("BACKLASH", 0),
            ("OS", 0),
        ):
            self.tiger._scan_ack(f"{key} {self.slow}={value:.6f}")
            actual = number_assignment(
                self.tiger._scan_exchange(f"{key} {self.slow}?"), self.slow
            )
            tolerance = 0.00015 if key == "S" else 1e-8
            if (
                not math.isfinite(actual)
                or abs(actual - value) > tolerance
                or (key == "S" and actual <= 0)
            ):
                raise RuntimeError("Native slow-axis setting readback mismatch")
        try:
            self.scan = stage_native_raster(
                self.tiger,
                fast,
                slow,
                program,
                terminal_margin_mm=abs(self.spec.sweep.signed_step_um) / 2000,
            )
        except BaseException:
            candidate = getattr(self.tiger, "_scan_sessions", {}).get(self.backend.card)
            if candidate is not None:
                self.scan = candidate
            raise
        self.evidence["native_program"] = program.to_dict()
        self.evidence["physical_fast_program"] = asdict(self.scan.program)

    def verify_ready(self) -> None:
        self.backend._manual_inputs_disabled()
        self.backend._all_axes_idle()
        self._verify_approach()

    def start(self) -> None:
        if self.retrace_percent is not None:
            actual = self._read_retrace()
            self.evidence["retrace_percent"]["armed"] = actual
            if actual != self.retrace_percent:
                raise RuntimeError("Tiger retrace changed before scan start")
        self._verify_approach()
        self._stage_stopped = False
        if self.backend.native:
            self.scan.start(receivers_ready=True)
            self.evidence["native_start_sent"] = True
        else:
            self.scan.start()

    def poll_idle(
        self,
        *,
        imaging: bool = False,
        retracing: bool = False,
        sync_observed: bool = False,
    ) -> bool:
        position = self.tiger.get_axis_position_um(self.fast)
        self.backend.check_position(self.fast, position)
        lo, hi = self.scan.travel_envelope_mm
        if (
            not math.isfinite(position)
            or not lo * 1000 - 0.1 <= position <= hi * 1000 + 0.1
        ):
            raise RuntimeError("Stage exceeded the verified travel envelope")
        height = self.tiger.get_axis_position_um(self.height)
        self.backend.check_position(self.height, height)
        if (
            not math.isfinite(height)
            or not self.backend.height_window_um[0]
            <= height
            <= self.backend.height_window_um[1]
        ):
            raise RuntimeError("Height exceeded the preflight window")
        if self.fixed_axes:
            # This serial read follows the NI poll. It distinguishes a SYNC at
            # takeoff from one near the image boundary, not an encoder latch.
            if sync_observed:
                self.evidence.setdefault("first_sync_poll_fast_um", position)
            slow = self.tiger.get_axis_position_um(self.slow)
            self.backend.check_position(self.slow, slow)
            lower, upper = self.backend._limits(
                self.backend.plan, self.backend.logical["slow"]
            )
            if not lower <= slow <= upper:
                raise RuntimeError(
                    f"Fixed {self.slow} exceeded the calibrated stage limits"
                )
            if imaging and not self.backend.native:
                lo, hi = self.evidence.get("imaging_row_range_um", (slow, slow))
                self.evidence["imaging_row_range_um"] = [min(lo, slow), max(hi, slow)]
            # Short X returns produced transient Y readings up to 1.2 µm.
            # Allow this only after both falling exposure edges. Calibrated
            # travel limits above and the settled 0.3 µm checks still apply.
            row_tolerance = 1.5 if retracing and not imaging else 1.0
            observed = self.evidence.setdefault("fixed_axis_readback_um", {})
            for axis, pos, target, tolerance in (
                (self.slow, slow, self.spec.sweep.slow_um, row_tolerance),
                (self.height, height, self.spec.sweep.height_um, 0.3),
            ):
                lo, hi = observed.get(axis, (pos, pos))
                observed[axis] = [min(lo, pos), max(hi, pos)]
                if self.backend.native and axis == self.slow:
                    continue
                if not math.isclose(pos, target, rel_tol=0, abs_tol=tolerance + 1e-6):
                    raise RuntimeError(
                        f"Fixed {axis} read {pos:g} µm during scan, expected {target:g} ± {tolerance:g} µm"
                    )
        if self.backend.native:
            if not self.fixed_axes:
                slow = self.tiger.get_axis_position_um(self.slow)
            self.backend.check_position(self.slow, slow)
            targets = [s.sweep.slow_um for s in self.specs]
            margin = self.motion["extra_margin_um"]
            if (
                not math.isfinite(slow)
                or not min(targets) - margin <= slow <= max(targets) + margin
            ):
                raise RuntimeError("Native slow axis exceeded its travel envelope")
        return self.tiger.scan_state(self.scan.capabilities) == "I" and not self._busy()

    def wait_until_stopped(self) -> None:
        self.scan.wait_until_stopped()
        self._stage_stopped = self._natural = True

    def release(self) -> None:
        if not self._stage_restored:
            raise RuntimeError("Stage restoration remains incomplete")
        if self._claimed:
            self.evidence["final_positions_um"] = {
                axis: self.tiger.get_axis_position_um(axis)
                for axis in self.backend.axes
            }
        with self.backend._ownership_lock, self.tiger.scan_transaction():
            self._restore_manual_inputs()
            if getattr(self.tiger, "_physical_sweep_owner", None) is self:
                del self.tiger._physical_sweep_owner
