# Copyright (c) 2021-2026 The University of Texas Southwestern Medical Center.
# All rights reserved. See LICENSE.md for license terms.
"""Finite Zaber slab motion with opt-in NI quadrature frame events.

Only finite ``move abs position velocity`` and ``stop`` commands are written.
Acceleration, servo tuning, global speeds and encoder outputs are never set.
An IDLE response alone is not evidence that this stacked linear motor has settled.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
import hashlib
import json
import math
import time
from typing import Any, Callable

from navigate.config.slab_instrument import SlabInstrument
from navigate.model.devices.stage.zaber import ZaberStage
from navigate.model.devices.daq.encoder_program import EncoderProgram
from navigate.model.slab_device_interfaces import SlabMotionSession, SlabStageAdapter
from navigate.model.sweep_contract import SweepSpec
from navigate.tools.slab_geometry import SlabPlan, SweepPlan


def _positive(value: Any, name: str) -> float:
    """Reject unsafe motion policies before touching hardware."""
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not math.isfinite(value)
        or value <= 0
    ):
        raise ValueError(f"Zaber {name} must be finite and positive")
    return float(value)


@dataclass(frozen=True)
class _Move:
    """Quantized finite command and its realized mechanical units."""

    position: int
    velocity: int
    position_um: float
    speed_um_s: float


class ZaberSlabStageAdapter(SlabStageAdapter):
    """Implement PR slab motion contracts using the existing serial lease.

    Parameters
    ----------
    stage : ZaberStage
        Existing stage wrapper; no second connection is opened.
    profile : SlabInstrument
        Explicit identities, travel and settling policies. ``run_in_s`` is a
        commissioning choice, not a claim of measured constant velocity.
    controller_exclusive : bool
        Caller guarantees no external software or manual controller owner.
    """

    supports_fixed_height = True
    supports_encoder_frame_events = False

    def __init__(
        self, *, stage: ZaberStage, profile: SlabInstrument, controller_exclusive: bool
    ) -> None:
        if not isinstance(stage, ZaberStage):
            raise TypeError("Zaber slab motion requires an existing ZaberStage")
        self.stage, self.controller, self.profile = stage, stage.controller, profile
        self.config = profile.to_dict()
        self.controller_exclusive = controller_exclusive
        config = self.config["stage"]
        self.logical = config["axes"]
        self.fixed_height = config.get("fixed_height_um")
        roles = (
            ("fast", "slow")
            if self.fixed_height is not None
            else ("fast", "slow", "height")
        )
        self.axes = {role: self.logical[role] for role in roles}
        if (
            set(self.axes.values()) != set(stage.axes_mapping)
            or "theta" in self.axes.values()
        ):
            raise ValueError(
                "Zaber slab roles must cover the connected linear motor axes"
            )
        self.binding = dict(stage.axes_mapping)
        self.settings = config.get("adapter_settings", {})
        policies = {
            "run_in_s",
            "settle_time_s",
            "settle_timeout_s",
            "position_tolerance_um",
            "stationary_tolerance_um",
            "following_error_limit_um",
            "speed_tolerance_ppm",
        }
        if set(self.settings) - {"frame_trigger"} != policies | {
            "controller_serial_number",
            "peripheral_serial_numbers",
        }:
            raise ValueError(
                "Zaber adapter_settings require identities and explicit run-in/settling/error policies"
            )
        for name in policies:
            _positive(self.settings[name], name)
        if self.settings["settle_time_s"] >= self.settings["settle_timeout_s"]:
            raise ValueError("Zaber settle timeout must exceed the observation time")
        if (
            self.settings["stationary_tolerance_um"]
            > self.settings["position_tolerance_um"]
        ):
            raise ValueError("Stationary tolerance cannot exceed endpoint tolerance")
        serials = self.settings["peripheral_serial_numbers"]
        if not isinstance(serials, dict) or set(serials) != set(self.binding):
            raise ValueError(
                "Identify every Zaber peripheral by logical axis and serial number"
            )
        for serial in (self.settings["controller_serial_number"], *serials.values()):
            if (
                isinstance(serial, bool)
                or not str(serial).isdigit()
                or int(serial) <= 0
            ):
                raise ValueError("Zaber serial numbers must be positive integers")
        self.motion = self.config["motion"]
        self.frame_trigger = self.settings.get("frame_trigger")
        self.frame_source = profile.program(2).quadrature_source
        if (self.frame_trigger is None) != (self.frame_source is None):
            raise ValueError(
                "Zaber frame_trigger and NI quadrature_source must be configured together"
            )
        if self.frame_trigger is not None:
            if config["encoder_output"] != "T8":
                raise ValueError(
                    "Zaber quadrature frame triggering requires an explicit T8 output"
                )
            if not isinstance(self.frame_trigger, dict) or set(self.frame_trigger) != {
                "encoder_port",
                "interpolation",
                "output_width_ns",
            }:
                raise ValueError(
                    "Zaber frame_trigger requires encoder_port, interpolation and output_width_ns"
                )
            if self.frame_trigger["encoder_port"] != 2:
                raise ValueError(
                    "Only the T8 port-2 analog encoder output is supported"
                )
            for name in ("interpolation", "output_width_ns"):
                if (
                    type(self.frame_trigger[name]) is not int
                    or self.frame_trigger[name] <= 0
                ):
                    raise ValueError(f"Invalid Zaber frame_trigger {name}")
            if self.frame_source.first_distance_um is not None:
                raise ValueError(
                    "Profiles must leave the frame-source position anchor unbound"
                )
            self.supports_encoder_frame_events = True
            self.supports_quadrature_frame_source = True
        self.device = self.controller.devices[stage.device_number]
        self.plan: SlabPlan | None = None
        self.limits: dict[str, tuple[float, float]] = {}
        self.windows: dict[str, tuple[float, float]] = {}
        self.parameters: dict[str, dict[str, float]] = {}
        self.programs: list[tuple[_Move, _Move]] = []
        self.snapshot: dict[str, Any] | None = None

    def _verify_frame_output(self) -> None:
        """Read the T8 scale/timing; never enable or reconfigure it implicitly."""
        if self.frame_trigger is None:
            return
        if self.stage._servo_profiles.last_verification is None:
            raise ValueError(
                "Zaber frame triggering requires an approved servo profile"
            )
        handle = self.stage._axes[self.axes["fast"]]
        s, config, source = handle.settings, self.frame_trigger, self.frame_source
        expected = {
            "encoder.port.default": 2,
            "encoder.2.mode": 3,
            "encoder.2.out.enable": 1,
            "encoder.2.out.interpolation": config["interpolation"],
            "encoder.2.out.width": config["output_width_ns"],
        }
        for key, value in expected.items():
            if s.get(key) != value:
                raise ValueError(
                    f"Zaber frame output requires {key}={value}; configure and qualify it before acquisition"
                )
        pitch = s.convert_from_native_units(
            "encoder.2.pos",
            s.get("encoder.2.interpolation"),
            self.controller.units.LENGTH_MICROMETRES,
        )
        cycle = 4 * pitch / config["interpolation"]
        if not math.isclose(cycle, source.cycle_um, rel_tol=1e-9, abs_tol=1e-9):
            raise ValueError("NI quadrature scale disagrees with the T8 readback")
        if not math.isclose(
            self.config["stage"]["encoder_counts_per_mm"], 4000 / cycle, rel_tol=1e-9
        ):
            raise ValueError(
                "Stage encoder_counts_per_mm must describe X4 output counts"
            )
        if not 0 < source.input_filter_ns < config["output_width_ns"]:
            raise ValueError(
                "NI quadrature filter must be shorter than the T8 minimum edge interval"
            )
        if (
            self.motion["return_speed_um_s"] * config["output_width_ns"] / 1e9
            >= cycle / 4
        ):
            raise ValueError(
                "Zaber approach/return speed exceeds the enabled T8 output throughput"
            )

    def _identity(self, *, require_homed: bool = True) -> None:
        """Verify the frozen motor binding and supported command dialect."""
        self.stage._check_open()
        if self.stage.axes_mapping != self.binding:
            raise RuntimeError(
                "Zaber axis mapping changed; resolve the instrument again"
            )
        # Refresh the SDK's identity cache so a replacement peripheral cannot
        # inherit the previous motor's calibration or native-unit conversion.
        self.device.identify()
        if len(self.controller.devices) != 1 or self.device.axis_count != len(
            self.binding
        ):
            raise ValueError(
                "Zaber slab commissioning requires one fully mapped controller"
            )
        version = self.device.firmware_version
        if (version.major, version.minor) < (7, 25):
            raise ValueError(
                "Zaber per-command velocity requires firmware 7.25 or later"
            )
        if str(self.device.serial_number) != str(
            self.settings["controller_serial_number"]
        ):
            raise ValueError("Zaber controller identity differs from the slab profile")
        for axis, serial in self.settings["peripheral_serial_numbers"].items():
            handle = self.stage._axes[axis]
            if str(handle.peripheral_serial_number) != str(serial):
                raise ValueError(
                    f"Zaber {axis} peripheral identity differs from the slab profile"
                )
            if handle.axis_type != self.controller.axis_type.LINEAR or (
                require_homed and not handle.is_homed()
            ):
                raise RuntimeError(f"Zaber {axis} must be a referenced linear motor")

    def _manual_inputs_disabled(self) -> None:
        """Refuse independent motion sources; never reconfigure them implicitly."""
        for axis, handle in self.stage._axes.items():
            if handle.settings.get("knob.enable") != 0:
                raise RuntimeError(
                    f"Disable the Zaber {axis} manual knob before slab commissioning"
                )
        if any(state.enabled for state in self.device.triggers.get_enabled_states()):
            raise RuntimeError(
                "Disable pre-existing Zaber triggers before slab commissioning"
            )

    def _configuration_snapshot(self) -> dict[str, Any]:
        """Read full settings and LIVE tuning without ever reapplying saved state."""
        from zaber_motion.ascii import ServoTuner, ServoTuningParamset

        tuning = {}
        for axis, handle in self.stage._axes.items():
            tuner = ServoTuner(handle)
            tuning[axis] = {
                "live": tuner.get_tuning(ServoTuningParamset.LIVE).to_dict(),
                "startup": str(tuner.get_startup_paramset()),
            }
        return {"device": json.loads(self.device.get_state()), "tuning": tuning}

    def _unchanged(self, *, require_homed: bool = True) -> None:
        """Retain ownership on settings drift; never attempt an automatic retune."""
        self._identity(require_homed=require_homed)
        self._manual_inputs_disabled()
        if self._configuration_snapshot() != self.snapshot:
            raise RuntimeError(
                "Zaber settings or tuning changed; recovery requires the saved configuration"
            )

    def _read(self, *, validate_motion: bool = True) -> dict[str, dict[str, Any]]:
        """Read finite positions; optionally enforce acquisition validity.

        Cleanup still requires live, finite readbacks, but records persistent
        scan faults rather than confusing them with unconfirmed physical stop.
        """
        readings = {}
        units = self.controller.units
        for axis, handle in self.stage._axes.items():
            warnings = sorted(handle.warnings.get_flags())
            faults = []
            if warnings:
                faults.append(f"Zaber {axis} warnings: {warnings}")
            command = float(handle.get_position(units.LENGTH_MICROMETRES))
            encoder = float(
                handle.settings.get("encoder.pos", units.LENGTH_MICROMETRES)
            )
            if not all(math.isfinite(v) for v in (command, encoder)):
                raise RuntimeError(f"Zaber {axis} returned non-finite positions")
            if abs(command - encoder) > self.settings["following_error_limit_um"]:
                faults.append(f"Zaber {axis} exceeded the following-error limit")
            if axis in self.windows:
                low, high = self.windows[axis]
                if not all(low <= v <= high for v in (command, encoder)):
                    faults.append(f"Zaber {axis} exceeded its frozen travel window")
            if validate_motion and faults:
                raise RuntimeError("; ".join(faults))
            readings[axis] = {
                "command_um": command,
                "encoder_um": encoder,
                "busy": bool(handle.is_busy()),
                "warnings": warnings,
                "motion_faults": faults,
            }
        return readings

    def _move(self, axis: str, target: float, speed: float) -> _Move:
        """Convert to hardware integers and reject resolution/speed violations."""
        settings = self.stage._axes[axis].settings
        units = self.controller.units
        _positive(speed, "speed")
        if not math.isfinite(target):
            raise ValueError("Zaber move target must be finite")
        position = round(
            settings.convert_to_native_units("pos", target, units.LENGTH_MICROMETRES)
        )
        velocity = round(
            settings.convert_to_native_units(
                "maxspeed", speed, units.VELOCITY_MICROMETRES_PER_SECOND
            )
        )
        actual_position = settings.convert_from_native_units(
            "pos", position, units.LENGTH_MICROMETRES
        )
        actual_speed = settings.convert_from_native_units(
            "maxspeed", velocity, units.VELOCITY_MICROMETRES_PER_SECOND
        )
        if (
            velocity <= 0
            or abs(actual_speed / speed - 1) * 1e6
            > self.settings["speed_tolerance_ppm"]
        ):
            raise ValueError(
                "Zaber speed is not representable within the configured tolerance"
            )
        if actual_speed > self.parameters[axis]["maxspeed"]:
            raise ValueError(
                "Zaber requested speed exceeds the unchanged saved maximum"
            )
        if abs(actual_position - target) > self.settings["position_tolerance_um"]:
            raise ValueError(
                "Zaber position is not representable within the configured tolerance"
            )
        low, high = self.limits[axis]
        tolerance = self.settings["position_tolerance_um"]
        if not low + tolerance <= actual_position <= high - tolerance:
            raise ValueError(
                f"Zaber {axis} padded motion exceeds calibrated/configured/hardware limits"
            )
        return _Move(position, velocity, actual_position, actual_speed)

    def preflight(self, plan: SlabPlan, *, native: bool) -> None:
        """Validate every finite motion without writing hardware settings or moving."""
        if native:
            raise ValueError("Zaber does not support native raster row timing")
        if not self.controller_exclusive:
            raise ValueError("Exclusive Zaber controller ownership is required")
        if not plan.sweeps or any(
            getattr(plan.calibration.roles, k) != v for k, v in self.logical.items()
        ):
            raise ValueError("Zaber slab plan and calibrated roles disagree")
        if self.plan is not None and plan != self.plan:
            raise ValueError("Resolve a new Zaber adapter for a different frozen plan")
        with self.controller.lock:
            self.controller.require_motion_owner(None)
            self.stage.verify_servo_profile()
            self._identity()
            self._manual_inputs_disabled()
            self._verify_frame_output()
            units = self.controller.units
            for axis, handle in self.stage._axes.items():
                params = {
                    "maxspeed": handle.settings.get(
                        "maxspeed", units.VELOCITY_MICROMETRES_PER_SECOND
                    ),
                    "accel": handle.settings.get(
                        "motion.accelonly",
                        units.ACCELERATION_MICROMETRES_PER_SECOND_SQUARED,
                    ),
                    "decel": handle.settings.get(
                        "motion.decelonly",
                        units.ACCELERATION_MICROMETRES_PER_SECOND_SQUARED,
                    ),
                    "ramp_s": handle.settings.get(
                        "motion.accel.ramptime", units.TIME_SECONDS
                    ),
                }
                for key in ("maxspeed", "accel", "decel"):
                    _positive(params[key], key)
                if not math.isfinite(params["ramp_s"]) or params["ramp_s"] < 0:
                    raise ValueError("Invalid Zaber acceleration ramp readback")
                self.parameters[axis] = params
                calibrated = plan.calibration.axis(axis).limits_um
                lower = (
                    calibrated[0],
                    getattr(self.stage, f"{axis}_min"),
                    handle.settings.get("limit.min", units.LENGTH_MICROMETRES),
                )
                upper = (
                    calibrated[1],
                    getattr(self.stage, f"{axis}_max"),
                    handle.settings.get("limit.max", units.LENGTH_MICROMETRES),
                )
                if not all(math.isfinite(v) for v in (*lower, *upper)):
                    raise ValueError(f"Zaber {axis} returned non-finite travel limits")
                low, high = max(lower), min(upper)
                if high <= low:
                    raise ValueError(f"Zaber {axis} has no valid travel interval")
                self.limits[axis] = (low, high)
            initial = self._read()
            if any(r["busy"] for r in initial.values()):
                raise RuntimeError("Zaber controller must be idle before preflight")
            values = {
                axis: [r["command_um"], r["encoder_um"]] for axis, r in initial.items()
            }
            programs = []
            fast = self.axes["fast"]
            for sweep in plan.sweeps:
                if (
                    sweep.focus_um is not None
                    or not 2 <= sweep.frame_count <= self.motion["max_frames"]
                ):
                    raise ValueError(
                        "Zaber requires bounded sweeps without physical focus commands"
                    )
                _positive(sweep.speed_um_s, "sweep speed")
                if self.frame_source is not None:
                    if not math.isclose(
                        abs(sweep.signed_step_um),
                        self.frame_source.spacing_um,
                        rel_tol=1e-9,
                    ):
                        raise ValueError(
                            "Zaber image spacing disagrees with the NI divider"
                        )
                    if sweep.speed_um_s / abs(sweep.signed_step_um) > 10.0 + 1e-6:
                        raise ValueError(
                            "Initial Zaber frame-trigger commissioning is limited to 10 Hz"
                        )
                    if not math.isclose(
                        plan.calibration.encoder_step_um or 0,
                        self.frame_source.cycle_um / 4,
                        rel_tol=1e-9,
                    ):
                        raise ValueError(
                            "Calibration must use the measured T8 X4 count size"
                        )
                    if (
                        sweep.speed_um_s * self.frame_trigger["output_width_ns"] / 1e9
                        >= self.frame_source.cycle_um / 4
                    ):
                        raise ValueError(
                            "Sweep speed exceeds the T8 encoder output throughput"
                        )
                if not math.isfinite(sweep.signed_step_um) or sweep.signed_step_um == 0:
                    raise ValueError("Zaber requires finite nonzero image spacing")
                expected_end = sweep.frame_position(sweep.frame_count - 1)
                if not math.isclose(sweep.fast_end_um, expected_end, abs_tol=1e-6):
                    raise ValueError(
                        "Zaber sweep endpoint disagrees with its frame lattice"
                    )
                if self.fixed_height is not None:
                    low, high = plan.calibration.axis(self.logical["height"]).limits_um
                    if not low <= self.fixed_height <= high or not math.isclose(
                        sweep.height_um, self.fixed_height, rel_tol=0, abs_tol=1e-9
                    ):
                        raise ValueError(
                            "Fixed-height Zaber scans cannot request height motion"
                        )
                for role in ("slow", "height"):
                    if role in self.axes:
                        axis = self.axes[role]
                        target = self._move(
                            axis,
                            getattr(sweep, f"{role}_um"),
                            self.motion[
                                f"{role if role == 'height' else 'row'}_speed_um_s"
                            ],
                        )
                        values[axis].append(target.position_um)
                params = self.parameters[fast]
                # A conservative bound includes the unchanged acceleration ramp.
                ramp = (
                    sweep.speed_um_s / min(params["accel"], params["decel"])
                    + params["ramp_s"]
                )
                if self.settings["run_in_s"] < ramp:
                    raise ValueError(
                        "Zaber run-in is too short for the unchanged acceleration"
                    )
                margin = (
                    sweep.speed_um_s * self.settings["run_in_s"]
                    + self.motion["extra_margin_um"]
                )
                direction = math.copysign(1, sweep.signed_step_um)
                start = self._move(
                    fast,
                    sweep.fast_start_um - direction * margin,
                    self.motion["return_speed_um_s"],
                )
                end = self._move(
                    fast, expected_end + direction * margin, sweep.speed_um_s
                )
                programs.append((start, end))
                values[fast].extend((start.position_um, end.position_um))
            windows = {}
            policies = self.motion["axis_max_span_um"]
            physical = {str(output): axis for axis, output in self.binding.items()}
            if set(policies) - set(physical):
                raise ValueError(
                    "Zaber physical span policy must name controller outputs, e.g. '1'"
                )
            for axis, targets in values.items():
                low, high = min(targets), max(targets)
                limit = policies.get(str(self.binding[axis]), math.inf)
                if axis == self.axes.get("height"):
                    limit = min(limit, self.motion["max_height_span_um"])
                tolerance = self.settings["following_error_limit_um"]
                if high - low + 2 * tolerance > limit:
                    raise ValueError(
                        f"Zaber {axis} exceeds its physical excursion policy"
                    )
                windows[axis] = (
                    max(self.limits[axis][0], low - tolerance),
                    min(self.limits[axis][1], high + tolerance),
                )
                if windows[axis][0] > low or windows[axis][1] < high:
                    raise ValueError(f"Zaber {axis} starts outside its travel limits")
                # Only the fast motor returns to its initial position. Slow and
                # height motors may start at a travel limit and move inward.
                if axis == fast:
                    self._move(
                        axis,
                        initial[axis]["command_um"],
                        self.motion["return_speed_um_s"],
                    )
            snapshot = self._configuration_snapshot()
            if self.snapshot is not None and snapshot != self.snapshot:
                raise RuntimeError("Zaber settings changed since preflight")
            # Repeated readiness checks must not enlarge the approved envelope
            # as the current position drifts or rows are repositioned.
            self.windows = self.windows or windows
            self.programs = programs
            self.snapshot, self.plan = snapshot, plan

    def create_session(
        self, specs: tuple[SweepSpec, ...], evidence: dict[str, Any]
    ) -> SlabMotionSession:
        """Create one finite row; native multirow execution is unsupported."""
        if (
            self.plan is None
            or len(specs) != 1
            or specs[0].sweep not in self.plan.sweeps
        ):
            raise ValueError(
                "Preflight the exact Zaber sweep before creating a session"
            )
        return ZaberSlabMotion(self, specs[0], evidence)

    def confirmed_context(self) -> dict[str, Any]:
        """Distinguish observed motion configuration from unqualified timing."""
        return {
            "stage_adapter": "zaber",
            "axis_bindings": {
                role: self.binding[axis] for role, axis in self.axes.items()
            },
            "fixed_height_um": self.fixed_height,
            "height_readback_available": self.fixed_height is None,
            "axis_travel_windows_um": dict(self.windows),
            "motion_parameters_readback": dict(self.parameters),
            "settings_sha256": (
                hashlib.sha256(
                    json.dumps(self.snapshot, sort_keys=True).encode()
                ).hexdigest()
                if self.snapshot is not None
                else None
            ),
            "servo_profile_verification": self.stage._servo_profiles.last_verification,
            "encoder_frame_events_supported": self.supports_encoder_frame_events,
            "encoder_output_qualified": False,
            "position_quality": (
                "NI_latched_quadrature"
                if self.frame_source
                else "motion_only_command_and_encoder_readback"
            ),
            "end_position_policy": "Fast returns only after successful durable close; other motors stay at the last row",
            "settings_policy": "No acceleration, tuning, speed, manual-input or encoder-output settings are written",
        }


class ZaberSlabMotion(SlabMotionSession):
    """Retain controller ownership through stop, verification and guarded return."""

    def __init__(
        self, adapter: ZaberSlabStageAdapter, spec: SweepSpec, evidence: dict[str, Any]
    ) -> None:
        self.adapter, self.spec, self.evidence = adapter, spec, evidence
        self.controller = adapter.controller
        self.check: Callable[[], None] = lambda: None
        self.claimed = self.prepared = self.started = self.stopped = self.restored = (
            False
        )
        self.natural = self.returned = self.released = False
        self._abort_cleanup = False
        self.origin: dict[str, float] = {}
        self.targets: dict[str, float] = {}
        self._stable_since: float | None = None
        self._anchor: dict[str, float] = {}
        self._deadline = 0.0
        self.frame_anchor_um: float | None = None
        self.evidence.setdefault("motion_commands", [])
        self.evidence.setdefault("transitions", [])

    def set_cancel_check(self, check: Callable[[], None]) -> None:
        """Install cooperative cancellation between bounded serial transactions."""
        self.check = check

    def _owned(self) -> None:
        if not self.claimed or self.released or self.controller.slab_owner is not self:
            raise RuntimeError("Zaber motion session does not own the controller")
        self.adapter.stage._check_open()

    def _reset_settling(self) -> None:
        self._stable_since, self._anchor = None, {}

    def _settled(self, readings: dict[str, dict[str, Any]], *, targets: bool) -> bool:
        """Require actual encoder stability and endpoint agreement over time."""
        settings = self.adapter.settings
        position_tolerance = settings["position_tolerance_um"]
        stationary_tolerance = settings["stationary_tolerance_um"]
        if self.adapter.frame_source is not None and not self.started:
            # Leave room for both endpoint observations and the initial A/B
            # phase. A motion-only endpoint tolerance can accept the long tail
            # of a loaded stage's approach transient far too early to anchor
            # a submicrometre image grid.
            source = self.adapter.frame_source
            anchor_margin = (source.anchor_tolerance_um - source.cycle_um) / 2
            position_tolerance = min(position_tolerance, anchor_margin)
            stationary_tolerance = min(stationary_tolerance, anchor_margin)
        if any(r["busy"] for r in readings.values()) or (
            targets
            and any(
                abs(r[key] - self.targets[axis]) > position_tolerance
                for axis, r in readings.items()
                for key in ("command_um", "encoder_um")
            )
        ):
            self._reset_settling()
            return False
        now = time.monotonic()
        if self._stable_since is None or any(
            abs(r["encoder_um"] - self._anchor[axis]) > stationary_tolerance
            for axis, r in readings.items()
        ):
            self._stable_since = now
            self._anchor = {axis: r["encoder_um"] for axis, r in readings.items()}
        return now - self._stable_since >= settings["settle_time_s"]

    def _wait(
        self, *, targets: bool, cancel: bool, validate_motion: bool = True
    ) -> None:
        while True:
            if cancel:
                self.check()
            with self.controller.lock:
                self._owned()
                readings = self.adapter._read(validate_motion=validate_motion)
                if self._settled(readings, targets=targets):
                    self.evidence["last_positions"] = readings
                    return
            if time.monotonic() >= self._deadline:
                raise TimeoutError("Zaber motion/encoder settling timed out")
            time.sleep(0.01)

    def _command(self, axis: str, move: _Move, phase: str) -> None:
        """Write exactly a finite position/velocity command, never acceleration."""
        with self.controller.lock:
            self._owned()
            self.adapter.stage.verify_servo_profile()
            start = self.adapter._read()[axis]["command_um"]
            command = f"move abs {move.position} {move.velocity}"
            self.adapter.stage._invalidate_move(axis)
            self.stopped = self.restored = False
            self._reset_settling()
            self.targets[axis] = move.position_um
            self.evidence["motion_commands"].append(
                {
                    "axis": axis,
                    "phase": phase,
                    "command": command,
                    "position_um": move.position_um,
                    "speed_um_s": move.speed_um_s,
                }
            )
            # The two numeric operands are position and velocity. Omitting the
            # third operand preserves the controller's tuned acceleration.
            self.adapter.stage._axes[axis].generic_command(command)
            params = self.adapter.parameters[axis]
            allowance = (
                move.speed_um_s / min(params["accel"], params["decel"]) * 2
                + params["ramp_s"] * 2
            )
            self._deadline = (
                time.monotonic()
                + abs(move.position_um - start) / move.speed_um_s
                + allowance
                + self.adapter.settings["settle_timeout_s"]
            )

    def prepare(self) -> None:
        """Claim, verify unchanged settings, then position a single finite row."""
        if self.claimed or self.released:
            raise RuntimeError("Zaber session has already been prepared")
        self.check()
        b = self.adapter
        with self.controller.lock:
            self.controller.require_motion_owner(None)
            b.stage.verify_servo_profile()
            b._unchanged()
            readings = b._read()
            if any(r["busy"] for r in readings.values()):
                raise RuntimeError("Zaber controller moved after preflight")
            self.controller.slab_owner = self
            self.claimed = True
            for axis in b.binding:
                b.stage._invalidate_move(axis)
            self.origin = {axis: r["command_um"] for axis, r in readings.items()}
            self.targets = dict(self.origin)
        self._deadline = time.monotonic() + b.settings["settle_timeout_s"]
        self._wait(targets=True, cancel=True)
        for role in ("height", "slow"):
            if role in b.axes:
                self.check()
                axis = b.axes[role]
                speed = b.motion[
                    "height_speed_um_s" if role == "height" else "row_speed_um_s"
                ]
                self._command(
                    axis,
                    b._move(axis, getattr(self.spec.sweep, f"{role}_um"), speed),
                    role,
                )
                self._wait(targets=True, cancel=True)
        start, _ = b.programs[b.plan.sweeps.index(self.spec.sweep)]
        self.check()
        self._command(b.axes["fast"], start, "run_in_position")
        self._wait(targets=True, cancel=True)
        self.prepared = True

    def verify_ready(self) -> None:
        """Confirm stationary encoders and unchanged settings before arming."""
        if not self.prepared or self.started or self.stopped:
            raise RuntimeError("Zaber finite sweep is not ready to arm")
        with self.controller.lock:
            self._owned()
            self.adapter.stage.verify_servo_profile()
            self.adapter._unchanged()
        self._reset_settling()
        self._deadline = time.monotonic() + self.adapter.settings["settle_timeout_s"]
        self._wait(targets=True, cancel=True)
        if self.frame_anchor_um is not None:
            with self.controller.lock:
                current = self.adapter._read()[self.adapter.axes["fast"]]["encoder_um"]
                tolerance = self.adapter.frame_source.anchor_tolerance_um
                if (
                    abs(current - self.frame_anchor_um)
                    + self.adapter.frame_source.cycle_um
                    > tolerance
                ):
                    raise RuntimeError(
                        "Zaber encoder moved outside the frame-source anchor tolerance before scan"
                    )

    def bind_frame_source(self, program: EncoderProgram) -> EncoderProgram:
        """Anchor the finite NI source to this positioned row and scan direction."""
        self.verify_ready()
        b, sweep = self.adapter, self.spec.sweep
        if program.quadrature_source != b.frame_source:
            raise ValueError(
                "NI frame source differs from the preflighted configuration"
            )
        with self.controller.lock:
            self._owned()
            b._verify_frame_output()
            self.frame_anchor_um = b._read()[b.axes["fast"]]["encoder_um"]
        direction = 1 if sweep.signed_step_um > 0 else -1
        source = replace(
            program.quadrature_source,
            direction=direction,
            first_distance_um=direction * (sweep.fast_start_um - self.frame_anchor_um),
        )
        self.evidence["frame_source_anchor"] = {
            "encoder_um": self.frame_anchor_um,
            "first_image_um": sweep.fast_start_um,
            "direction": direction,
            "phase_uncertainty_um": source.cycle_um,
            "anchor_tolerance_um": source.anchor_tolerance_um,
        }
        return replace(program, quadrature_source=source)

    def start(self) -> None:
        """Start the finite velocity move after the caller has armed receivers."""
        self.verify_ready()
        self.check()
        b = self.adapter
        _, end = b.programs[b.plan.sweeps.index(self.spec.sweep)]
        self.started = True
        self._command(b.axes["fast"], end, "sweep")

    def poll_idle(self) -> bool:
        """Check the entire envelope; IDLE must also agree with settled encoders."""
        if not self.started or self.stopped:
            raise RuntimeError("Zaber sweep is not running")
        self.check()
        with self.controller.lock:
            self._owned()
            readings = self.adapter._read()
            settled = self._settled(readings, targets=True)
            if settled:
                self.evidence["last_positions"] = readings
                return True
        if time.monotonic() >= self._deadline:
            raise TimeoutError("Zaber finite sweep timed out")
        return False

    def wait_until_stopped(self) -> None:
        """Confirm natural endpoint completion without sending a stop command."""
        if self.stopped:
            return
        if not self.started:
            raise RuntimeError("Zaber sweep was not started")
        self._wait(targets=True, cancel=True)

    def stop(self, *, natural: bool) -> None:
        """Stop only this owner's motion and retain the connection on any failure."""
        if not self.claimed or self.released:
            return
        with self.controller.lock:
            self._owned()
        if self.stopped:
            return
        if natural and not self._abort_cleanup:
            # Cleanup cannot depend on the acquisition cancellation latch or a
            # sweep deadline that may have expired while saving images.
            self._reset_settling()
            self._deadline = (
                time.monotonic() + self.adapter.settings["settle_timeout_s"]
            )
            try:
                self._wait(targets=True, cancel=False)
            except Exception:
                # Keep this failure visible to the acquisition coordinator, but
                # let explicit recovery confirm an abort without reasserting the
                # same endpoint, following-error, or warning fault forever.
                self._abort_cleanup = True
                raise
        else:
            self._abort_cleanup = True
            errors = []
            with self.controller.lock:
                self._owned()
                for axis, handle in self.adapter.stage._axes.items():
                    self.adapter.stage._invalidate_move(axis)
                    try:
                        handle.stop(wait_until_idle=False)
                    except Exception as error:
                        errors.append(error)
            if errors:
                raise RuntimeError(
                    "Zaber stop was not acknowledged on all axes"
                ) from errors[0]
            self._reset_settling()
            self._deadline = (
                time.monotonic() + self.adapter.settings["settle_timeout_s"]
            )
            self._wait(targets=False, cancel=False, validate_motion=False)
        self.stopped, self.natural = True, natural and not self._abort_cleanup

    def restore(self) -> None:
        """Verify preserved settings after stop; never set acceleration or tuning."""
        if self.released and self.restored:
            return
        if not self.claimed:
            self.restored = True
            return
        if not self.stopped:
            raise RuntimeError("Confirm Zaber stop before restoring the session")
        with self.controller.lock:
            self._owned()
            self.adapter._unchanged(require_homed=self.natural)
        self.restored = True
        self.evidence["settings_unchanged"] = True

    def finalize_position(self, *, success: bool) -> None:
        """Return fast axis only on success, after the coordinator's durable close."""
        if not success or not self.natural or self.returned:
            return
        if not self.restored:
            raise RuntimeError("Restore Zaber settings before the guarded return")
        b = self.adapter
        fast = b.axes["fast"]
        self._command(
            fast,
            b._move(fast, self.origin[fast], b.motion["return_speed_um_s"]),
            "success_return",
        )
        # Once started, complete this bounded return even if cancellation arrives.
        self._wait(targets=True, cancel=False)
        self.stopped = True
        self.restore()
        self.returned = True

    def release(self) -> None:
        """Release only after confirmed stop and unchanged settings verification."""
        if self.released:
            return
        if not self.restored:
            raise RuntimeError("Zaber motion owner requires recovery before release")
        with self.controller.lock:
            if self.claimed:
                self._owned()
                try:
                    self.adapter._unchanged(require_homed=self.natural)
                    readings = self.adapter._read(validate_motion=self.natural)
                    if any(r["busy"] for r in readings.values()):
                        raise RuntimeError("Zaber controller is moving during release")
                except Exception:
                    self._abort_cleanup = True
                    self.stopped = self.restored = False
                    raise
                self.evidence["final_positions"] = readings
                self.controller.slab_owner = None
            self.released = True
