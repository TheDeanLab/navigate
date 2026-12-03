"""Restricted installed Quest/Tiger/NI encoder acquisition for scope commissioning.

This adapter reuses the model's device connections. It is deliberately limited
to the recorded 1.4 um, approximately 101.8 ms, encoder-sweep configuration;
scope-only wiring is an explicit operator assertion, not a measured interlock.
"""

from __future__ import annotations

from dataclasses import asdict

import hashlib
import math
import re
import threading
import time
from typing import Any, Callable

import numpy as np

from navigate.model.devices.APIs.asi.scan_protocol import ScanProgram, number_assignment
from navigate.model.devices.camera.hamamatsu_outputs import HamamatsuOutputTriggers
from navigate.model.devices.daq.encoder_program import EncoderProgram
from navigate.model.frame_pipeline import FrameBatch, FrameIssue
from navigate.model.sweep_contract import SweepCapabilities, SweepObservation, SweepSpec
from navigate.tools.slab_geometry import SlabPlan, SweepPlan


class MonotonicSweepClock:
    """Bound worker sleeps using the actual monotonic clock."""

    @property
    def now_ns(self) -> int:
        return time.monotonic_ns()

    def advance_to(self, target_ns: int) -> None:
        time.sleep(max(0.0, min(0.02, (target_ns - self.now_ns) / 1e9)))


class _CameraStopOperation:
    """Retain one SDK call and its buffers until its completion is acknowledged."""

    def __init__(self, session: PhysicalEncoderSession) -> None:
        self.done = threading.Event()
        self.capture_stopped = False
        self.final: FrameBatch | None = None
        self.error: BaseException | None = None
        self.applied = False
        self.thread = threading.Thread(
            target=self._run, args=(session,), name="slab-camera-stop", daemon=True
        )

    def _run(self, session: PhysicalEncoderSession) -> None:
        try:
            if session._capture_started and not session.backend.dcam.stop_acquisition():
                raise RuntimeError("Camera capture stop unconfirmed")
            self.capture_stopped = True
            if session._receipts_armed:
                self.final = session.backend.camera.get_frame_receipts(
                    timeout_ms=0, max_frames=1
                )
        except BaseException as exc:
            self.error = exc
        finally:
            self.done.set()


def scope_encoder_program(frames: int) -> EncoderProgram:
    """Return the installed scope-only waveform with independent feedback."""
    return EncoderProgram.from_dict(
        {
            "schema_version": 1,
            "input_filter_ns": 5120,
            "ao_channels": [
                {
                    "channel": "PXI1Slot4/ao0",
                    "samples": [0.0] * 100,
                    "safe_voltage": 0.0,
                    "min_voltage": -10.0,
                    "max_voltage": 10.0,
                }
            ],
            "pulses": [
                {
                    "line": "PXI1Slot4/port0/line0",
                    "role": "camera",
                    "start_sample": 1,
                    "stop_sample": 11,
                },
                {
                    "line": "PXI1Slot4/port0/line1",
                    "role": "illumination",
                    "start_sample": 20,
                    "stop_sample": 70,
                },
            ],
            "encoder_terminal": "/PXI1Slot4/PFI0",
            "inhibit_line": "PXI1Slot4/port1/line7",
            "inhibit_level": True,
            "counters": [
                {
                    "role": "position",
                    "counter": "PXI1Slot3/ctr0",
                    "terminal": "/PXI1Slot3/PFI39",
                },
                {
                    "role": "frame_launch",
                    "counter": "PXI1Slot3/ctr1",
                    "terminal": "/PXI1Slot3/PFI35",
                },
                {
                    "role": "camera_exposure",
                    "counter": "PXI1Slot3/ctr2",
                    "terminal": "/PXI1Slot3/PFI31",
                },
            ],
            "sample_rate_hz": 100000.0,
            "expected_frames": frames,
            "minimum_trigger_interval_ns": 100000000,
            "rearm_margin_ns": 1000000,
            "camera_min_interval_ns": 100000000,
        }
    )


class PhysicalEncoderBackend:
    """Use exclusively reserved model devices for scope-only encoder rows and heights.

    Parameters
    ----------
    camera, stage, daq : object
        Existing Quest camera, ASI stage and shared NI DAQ instances.
    scope_only : bool
        Explicit confirmation that illumination TTL terminates at the scope and
        AO0 is unwired; this does not qualify an independent illumination gate.
    controller_exclusive : bool
        Model guarantees that all Tiger motion is excluded during this session,
        including while recovery is pending. Required for global HALT escalation.
    suspend_polling, resume_polling : callable, optional
        Model-owned polling context entry and exit callbacks.
    """

    _ownership_lock = threading.RLock()

    def __init__(
        self,
        *,
        camera: Any,
        stage: Any,
        daq: Any,
        scope_only: bool = False,
        controller_exclusive: bool = False,
        suspend_polling: Callable[[], Any] | None = None,
        resume_polling: Callable[[], Any] | None = None,
    ) -> None:
        self.camera, self.stage, self.daq = camera, stage, daq
        self.scope_only, self.controller_exclusive = scope_only, controller_exclusive
        self.suspend_polling, self.resume_polling = suspend_polling, resume_polling
        self.clock = MonotonicSweepClock()
        self.sessions: list[PhysicalEncoderSession] = []
        self.plan: SlabPlan | None = None
        self.height_window_um: tuple[float, float] | None = None

    @property
    def tiger(self) -> Any:
        return self.stage.asi_controller

    @property
    def dcam(self) -> Any:
        return self.camera.camera_controller

    def _corrections(self) -> None:
        for command in ("OS X?", "BACKLASH X?"):
            if number_assignment(self.tiger._scan_exchange(command), "X") != 0:
                raise RuntimeError("Scope profile requires saved zero X corrections")
        info = self.tiger._scan_exchange("INFO X", multiline=True)
        for name in ("enc_backlash", "enc_overshoot"):
            match = re.search(rf"{name}\s*:\s*(-?\d+)", info)
            if match is None or int(match[1]) != 0:
                raise RuntimeError(f"Unconfirmed zero internal {name}")

    def _all_axes_idle(self) -> None:
        axes = self.tiger.default_axes_sequence
        if not axes:
            raise RuntimeError("Tiger axis inventory unavailable")
        for axis in axes:
            if self.tiger._scan_exchange(f"RS {axis}?") != ":A N":
                raise RuntimeError(f"Tiger {axis} is busy or unreadable")

    def _manual_inputs_disabled(self) -> None:
        """Require manual motion sources to be disabled for exclusive scans."""
        for axis in "XYZ":
            value = number_assignment(self.tiger._scan_exchange(f"J {axis}?"), axis)
            if value != 0:
                raise RuntimeError(
                    f"Disable Tiger {axis} joystick input before physical slab acquisition"
                )

    def _validate_sweep(self, sweep: SweepPlan) -> None:
        if not 2 <= sweep.frame_count <= 600:
            raise ValueError("Scope commissioning supports 2 to 600 frames")
        if sweep.view.shape != (2304, 4096) or sweep.view.bytes_per_pixel != 2:
            raise ValueError("Scope profile requires full-frame Quest MONO16")
        if not math.isclose(abs(sweep.signed_step_um), 1.4, abs_tol=1e-8):
            raise ValueError("Scope profile requires 1.400 um mechanical spacing")
        if not math.isclose(sweep.speed_um_s, 13.75, abs_tol=1e-8):
            raise ValueError("Scope profile requires 13.75 um/s (~101.8 ms)")
        if sweep.focus_um is not None:
            raise ValueError("Focus commands are disabled for scope commissioning")

    def preflight(self, plan: SlabPlan) -> None:
        """Read installed identities/settings without claiming or changing devices."""
        if self.scope_only is not True or self.controller_exclusive is not True:
            raise ValueError("Scope-only wiring and exclusive Tiger ownership required")
        if (
            any(not session.restored for session in self.sessions)
            or getattr(self.tiger, "_physical_sweep_owner", None) is not None
        ):
            raise RuntimeError("Previous physical sweep requires recovery")
        if not plan.sweeps or plan.request.timing_mode != "encoder":
            raise ValueError("Scope commissioning requires encoder sweeps")
        if (
            len({s.view.view_id for s in plan.sweeps}) != 1
            or len({s.channel for s in plan.sweeps}) != 1
            or plan.request.view_groups
        ):
            raise ValueError("Scope profile requires one sequential view and channel")
        roles = plan.calibration.roles
        if roles.fast != "z" or any(
            self.stage.axes_mapping.get(role) != axis
            for role, axis in (
                (roles.fast, "X"),
                (roles.slow, "Y"),
                (roles.height, "Z"),
            )
        ):
            raise ValueError(
                "Scope profile requires fast/row/height mapped to Tiger X/Y/Z"
            )
        for sweep in plan.sweeps:
            self._validate_sweep(sweep)
            self._validate_targets(plan, sweep)
        if not callable(getattr(self.daq, "create_encoder_sweep", None)):
            raise ValueError("A real shared NI DAQ is required")
        if getattr(self.camera, "is_acquiring", False):
            raise RuntimeError("Camera already owns an acquisition")
        if str(self.dcam._serial_number) != "000473":
            raise ValueError("This scope profile is bound to Quest serial 000473")
        for name, expected in {
            "sensor_mode": 1,
            "image_width": 4096,
            "image_height": 2304,
            "bits_per_channel": 16,
            "image_pixel_type": 2,
            "image_row_bytes": 8192,
        }.items():
            if self.dcam.get_property_value(name) != expected:
                raise ValueError(f"Unexpected Quest {name}")
        readout = self.dcam.get_property_value("readout_time")
        if (
            isinstance(readout, bool)
            or not isinstance(readout, (int, float))
            or not 0 < readout < 0.09
        ):
            raise ValueError("Quest readout plus 10 ms exposure exceeds interval")
        caps = self.tiger.discover_scan_capabilities(
            "X", encoder_output="ENC_INT_2", encoder_axis="X"
        )
        if caps.card_address != "1" or caps.encoder_counts_per_mm != 100000:
            raise ValueError("Unexpected Tiger card or encoder calibration")
        self._all_axes_idle()
        self._manual_inputs_disabled()
        self._corrections()
        height = self.tiger.get_axis_position_um("Z")
        heights = [height, *(s.height_um for s in plan.sweeps)]
        if not all(math.isfinite(value) for value in heights):
            raise ValueError("Nonfinite Tiger Z position")
        # Reserve the segment-check tolerance inside the operator's 2 mm cap.
        if max(heights) - min(heights) > 1999.0:
            raise ValueError("Tiger Z height travel must remain within 2 mm")
        if self.height_window_um is None:
            self.height_window_um = (min(heights) - 0.5, max(heights) + 0.5)
        elif not all(
            self.height_window_um[0] <= h <= self.height_window_um[1] for h in heights
        ):
            raise ValueError("Tiger Z moved outside the preflight height window")
        self.plan = plan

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
            (sweep.frame_count - 0.5) * 1.4, sweep.signed_step_um
        )
        lo, hi = self._limits(plan, roles.fast)
        margin = 0.01375 * 22 + 50
        if not all(math.isfinite(v) for v in (sweep.fast_start_um, end)) or (
            min(sweep.fast_start_um, end) - margin < lo
            or max(sweep.fast_start_um, end) + margin > hi
        ):
            raise ValueError("Physical scan envelope exceeds configured limits")

    def describe(self, sweep: SweepPlan) -> SweepCapabilities:
        self._validate_sweep(sweep)
        return SweepCapabilities(
            "000473",
            "uint16",
            timing_modes=("encoder",),
            simulation=False,
            exposure_feedback_required=True,
        )

    def create_session(
        self, spec: SweepSpec, ring_capacity: int
    ) -> PhysicalEncoderSession:
        if self.plan is None or spec.sweep not in self.plan.sweeps:
            raise ValueError("Preflight the frozen physical plan first")
        if any(not session.restored for session in self.sessions):
            raise RuntimeError("A physical attempt still owns the devices")
        if not 2 <= ring_capacity <= 32 or spec.stream.camera_id != "000473":
            raise ValueError("Invalid physical ring size or stream identity")
        session = PhysicalEncoderSession(self, spec, ring_capacity)
        self.sessions.append(session)
        return session

    def confirmed_context(self) -> dict[str, Any]:
        return {
            "profile": "quest-tiger-ni-scope-v1",
            "simulation": False,
            "scope_only": True,
            "independent_inhibit_qualified": False,
            "manual_inputs_required_disabled": ["X", "Y", "Z"],
            "encoder_spacing_um": 1.4,
            "speed_um_s": 13.75,
            "nominal_period_ns": 100000000,
            "actual_period_ns": round(1.4 / 13.75 * 1e9),
            "camera_serial": "000473",
            "position_quality": "planned_encoder_lattice_not_optically_qualified",
            "sessions": [session.evidence for session in self.sessions],
            "height_window_um": self.height_window_um,
            "end_position_policy": "X returns after each successful sweep; Y/Z stay at last row/height",
            "ni_program": scope_encoder_program(
                self.plan.sweeps[0].frame_count if self.plan else 1
            ).to_dict(),
        }

    def recover(self) -> bool:
        """Retry retained cleanup without returning the stage or starting capture."""
        errors = []
        for session in self.sessions:
            if session.restored:
                continue
            session.allow_return = False
            for method in (
                "inhibit_outputs",
                "stop_stage",
                "stop_camera",
                "restore_camera",
                "restore_daq",
                "restore_stage",
                "restore_polling",
            ):
                try:
                    if method == "stop_camera":
                        session.stop_camera(retry_failed=True)
                    else:
                        getattr(session, method)()
                except Exception as exc:
                    errors.append(f"{method}: {exc}")
        if errors:
            raise RuntimeError("; ".join(errors))
        return all(session.restored for session in self.sessions)


class PhysicalEncoderSession:
    """One attempt retaining device ownership until every cleanup is confirmed."""

    _CAMERA_STOP_TIMEOUT_S = 5.0

    def __init__(
        self, backend: PhysicalEncoderBackend, spec: SweepSpec, ring_capacity: int
    ) -> None:
        self.backend, self.spec, self.ring_capacity = backend, spec, ring_capacity
        self.clock = backend.clock
        self.scan = self.ni = self.outputs = None
        self.camera_saved: dict[str, float] = {}
        self.output_saved = self.saved_t = self.origin_um = None
        self._claimed = self._polling_suspended = self._capture_started = False
        self._receipts_armed = self._ni_closed = self._camera_stopped = False
        self._camera_restart_failed = False
        self._camera_stop_operation: _CameraStopOperation | None = None
        self._camera_stop_lock = threading.Lock()
        self._camera_restored = self._stage_restored = self._returned = False
        self._started = self._receiver_armed = self._natural = self._inhibited = False
        self._quiet_since = self._quiet_key = None
        self._abort_camera_quiet_since = self._abort_camera_count = None
        self._status = None
        self._camera_count = 0
        self._delivery_progress_count = 0
        self._delivery_stalled_since: float | None = None
        self.allow_return = False
        self._stage_stopped = False
        self._position_speed_saved: float | None = None
        self._transition_saved: dict[str, dict[str, float]] = {}
        self._check_cancel: Callable[[], None] = lambda: None
        self.restored = False
        self.evidence: dict[str, Any] = {
            "sweep_id": spec.sweep.sweep_id,
            "stream": asdict(spec.stream),
            "position_index": spec.position_index,
            "row_index": spec.sweep.row_index,
            "height_index": spec.sweep.height_index,
            "ni_program": scope_encoder_program(self.frame_count).to_dict(),
            "host_stop_issued": False,
            "return_samples": [],
        }

    @property
    def frame_count(self) -> int:
        """Return the complete camera epoch's bounded frame count."""
        return self.spec.sweep.frame_count

    def _create_ni(self) -> Any:
        return self.backend.daq.create_encoder_sweep(
            scope_encoder_program(self.frame_count)
        )

    @property
    def tiger(self) -> Any:
        return self.backend.tiger

    def set_cancel_check(self, check: Callable[[], None]) -> None:
        """Bind cancellation for blocking positioning.

        Parameters
        ----------
        check : callable
            Coordinator check that raises its cancellation exception on request.
        """
        self._check_cancel = check

    def _busy(self, axis: str = "X") -> bool:
        reply = self.tiger._scan_exchange(f"RS {axis}?")
        if reply not in (":A N", ":A B"):
            raise RuntimeError(f"Unconfirmed {axis} busy response: {reply!r}")
        return reply == ":A B"

    def _wait_position(
        self, target: float, *, start: float, timeout: float = 5, axis: str = "X"
    ) -> None:
        lo, hi = sorted((start, target))
        deadline, stable = time.monotonic() + timeout, None
        while True:
            self._check_cancel()
            position, busy = self.tiger.get_axis_position_um(axis), self._busy(axis)
            now = time.monotonic()
            sample = {"time": now, "position_um": position, "busy": busy}
            if axis == "X":
                self.evidence["return_samples"].append(sample)
            else:
                self.evidence["transitions"][-1]["samples"].append(sample)
                if (
                    axis == "Z"
                    and not self.backend.height_window_um[0]
                    <= position
                    <= self.backend.height_window_um[1]
                ):
                    raise RuntimeError("Tiger Z exceeded the preflight height window")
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
        if b.suspend_polling:
            b.suspend_polling()
            self._polling_suspended = True
        b._all_axes_idle()
        b._manual_inputs_disabled()
        b._corrections()
        self._verify_stationary()
        self.origin_um = self.tiger.get_axis_position_um("X")
        sweep = self.spec.sweep
        b._validate_targets(b.plan, sweep)
        # Reject an externally changed height before moving even the row axis.
        height = self.tiger.get_axis_position_um("Z")
        if not b.height_window_um[0] <= height <= b.height_window_um[1]:
            raise ValueError("Tiger Z moved outside the preflight height window")
        for axis, target in (("Y", sweep.slow_um), ("Z", sweep.height_um)):
            self._check_cancel()
            position = self.tiger.get_axis_position_um(axis)
            if axis == "Z" and not all(
                b.height_window_um[0] <= value <= b.height_window_um[1]
                for value in (position, target)
            ):
                raise ValueError("Tiger Z moved outside the preflight height window")
            if not math.isfinite(position):
                raise RuntimeError(f"Nonfinite Tiger {axis} transition position")
            if abs(position - target) > 0.3 + 1e-9:
                self._move_transition(axis, target, start=position)
        self.evidence["armed_positions_um"] = {
            axis: self.tiger.get_axis_position_um(axis) for axis in "YZ"
        }
        for axis, target in (("Y", sweep.slow_um), ("Z", sweep.height_um)):
            actual = self.evidence["armed_positions_um"][axis]
            if not math.isfinite(actual) or abs(actual - target) > 0.300001:
                raise RuntimeError(f"Tiger {axis} target not confirmed before arming")
        self.ni = self._create_ni()
        self._prepare_scan()
        self.ni.prepare()

    def _prepare_scan(self) -> None:
        b = self.backend
        caps = self.tiger.discover_scan_capabilities(
            "X", encoder_output="ENC_INT_2", encoder_axis="X"
        )
        if getattr(self.tiger, "_scan_sessions", {}):
            raise RuntimeError("Tiger has another prepared scan owner")
        self.saved_t = number_assignment(self.tiger._scan_exchange("1SCANV T?"), "T")
        self.tiger._scan_ack("1SCANV T=0")
        sweep = self.spec.sweep
        end = sweep.fast_start_um + math.copysign(
            (sweep.frame_count - 0.5) * 1.4, sweep.signed_step_um
        )
        calibrated_limits = b.plan.calibration.axis("z").limits_um
        limits = (
            max(calibrated_limits[0], self.backend.stage.z_min),
            min(calibrated_limits[1], self.backend.stage.z_max),
        )
        program = ScanProgram(
            sweep.fast_start_um / 1000,
            end / 1000,
            0.01375,
            tuple(value / 1000 for value in limits),
            encoder_divider=140,
            acceleration_ms=22,
            settling_ms=0,
            extra_margin_mm=0.05,
            expected_encoder_pulses=sweep.frame_count,
        )
        margin_um = 0.01375 * 22 + 50
        low, high = sorted((sweep.fast_start_um, end))
        if low - margin_um < limits[0] or high + margin_um > limits[1]:
            raise ValueError("Physical scan envelope exceeds configured limits")
        if abs(self.origin_um - sweep.fast_start_um) > 0.3:
            self._move_position(sweep.fast_start_um, start=self.origin_um)
        try:
            self.scan = self.tiger.prepare_scan(caps, program)
        except BaseException:
            candidate = getattr(self.tiger, "_scan_sessions", {}).get("1")
            if candidate is not None and candidate.program is program:
                self.scan = candidate
            raise

    def arm_camera(self) -> None:
        self.backend._manual_inputs_disabled()
        self._require_camera_stop_acknowledged()
        camera = self.backend.camera
        dcam = self.backend.dcam
        previous_capture = getattr(camera, "_capture_started_before", False) is True
        previous_capture = previous_capture or bool(dcam._receipt_state().used_streams)
        if (
            camera.camera_parameters.get("reinitialize_on_restart", False) is True
            and previous_capture
        ):
            # The existing Quest USB restart workaround must run BEFORE receipt
            # arming, while the shared controller has no active SDK buffers.
            # Starting directly on DCAM otherwise bypasses the wrapper's hook.
            self._camera_restart_failed = True
            if dcam.reinitialize() is not True:
                raise RuntimeError("Quest DCAM restart did not confirm restoration")
            self._camera_restart_failed = False
            self.evidence["camera_reinitialized_before_arming"] = True
        fields = (
            "trigger_source",
            "trigger_active",
            "trigger_mode",
            "trigger_polarity",
            "exposure_time",
        )
        saved = {name: dcam.get_property_value(name) for name in fields}
        if any(
            isinstance(value, bool)
            or not isinstance(value, (float, int))
            or not math.isfinite(value)
            for value in saved.values()
        ):
            raise RuntimeError("Camera property snapshot failed")
        self.camera_saved = saved
        for name, value in (
            ("trigger_active", 1),
            ("trigger_mode", 1),
            ("trigger_polarity", 2),
            ("trigger_source", 2),
            ("exposure_time", 0.010),
        ):
            if not dcam.set_property_value(name, value):
                raise RuntimeError(f"Could not configure camera {name}")
        self.outputs = HamamatsuOutputTriggers(dcam)
        self.output_saved = self.outputs.snapshot()
        self.evidence["camera_output_confirmed"] = self.outputs.apply(
            {
                "version": 1,
                "connectors": {
                    "1": {"kind": "any_row_exposure", "polarity": "positive"}
                },
            }
        )
        confirmed = {name: dcam.get_property_value(name) for name in fields}
        confirmed["readout_time"] = dcam.get_property_value("readout_time")
        if any(
            isinstance(value, bool)
            or not isinstance(value, (int, float))
            or not math.isfinite(value)
            for value in confirmed.values()
        ):
            raise RuntimeError("Invalid camera timing readbacks")
        if confirmed["readout_time"] + confirmed["exposure_time"] >= 0.100:
            raise RuntimeError("Camera timing no longer fits the tested cadence")
        if any(
            confirmed[name] != value
            for name, value in (
                ("trigger_source", 2),
                ("trigger_active", 1),
                ("trigger_mode", 1),
                ("trigger_polarity", 2),
            )
        ):
            raise RuntimeError("Camera trigger configuration did not stick")
        self.evidence["camera_confirmed"] = confirmed
        camera.enable_slab_frame_copy()
        camera.arm_frame_receipts(self.spec.stream)
        self._receipts_armed = True
        # Use the shared SDK connection directly: Quest's legacy USB restart
        # hook may replace it after receipts have been armed.
        self._capture_started = True
        # Retain restart history even if the SDK raises after capture side
        # effects. Successful cleanup is still required before another attempt.
        camera._capture_started_before = True
        if not dcam.start_acquisition([], self.ring_capacity):
            raise RuntimeError("Quest capture did not arm")
        camera.is_acquiring = True

    def arm_daq(self) -> None:
        self.ni.arm()

    def arm_receiver(self) -> None:
        self._require_camera_stop_acknowledged()
        batch = self.backend.camera.get_frame_receipts(timeout_ms=0, max_frames=1)
        if batch.camera_count != 0 or batch.receipts or batch.issues:
            raise RuntimeError("Unexpected camera activity before encoder start")
        self._receiver_armed = True

    def is_ready(self) -> bool:
        return (
            self._capture_started
            and self._receiver_armed
            and self.ni.poll().state == "armed"
        )

    def start_scan(self) -> None:
        if not self.is_ready():
            raise RuntimeError("Physical receivers are not armed")
        self.ni.enable_outputs()
        self._started = True
        self._stage_stopped = False
        self.scan.start()

    def collect_status(self, max_frames: int) -> SweepObservation:
        self._require_camera_stop_acknowledged()
        batch = (
            self.backend.camera.get_frame_receipts(timeout_ms=0, max_frames=max_frames)
            if self._receipts_armed and not self._camera_stopped
            else FrameBatch(camera_count=self._camera_count)
        )
        if batch.camera_count is not None:
            self._camera_count = batch.camera_count
        if self.ni is not None and not self._ni_closed:
            self._status = self.ni.poll()
        status = self._status
        issues = list(batch.issues)
        if status is not None:
            issues.extend(FrameIssue("ni_failed", error) for error in status.errors)
        if self._started and not self._inhibited and status is not None:
            now = time.monotonic()
            if (
                self._camera_count != self._delivery_progress_count
                or status.camera_exposures <= self._camera_count
            ):
                self._delivery_stalled_since = None
            elif self._delivery_stalled_since is None:
                self._delivery_stalled_since = now
            elif now - self._delivery_stalled_since >= 2.0:
                self.evidence["camera_delivery_stall"] = {
                    "camera_frames": self._camera_count,
                    "exposure_events": status.camera_exposures,
                    "no_progress_seconds": now - self._delivery_stalled_since,
                }
                raise RuntimeError(
                    "Camera image delivery stalled for two seconds despite "
                    "exposure feedback; acquisition requires verified cleanup"
                )
            self._delivery_progress_count = self._camera_count
        if self._started and not self._inhibited and not self._natural:
            position = self.tiger.get_axis_position_um("X")
            lo, hi = self.scan.travel_envelope_mm
            if (
                not math.isfinite(position)
                or not lo * 1000 - 0.1 <= position <= hi * 1000 + 0.1
            ):
                raise RuntimeError("Stage exceeded the verified travel envelope")
            idle = (
                self.tiger.scan_state(self.scan.capabilities) == "I"
                and not self._busy()
            )
            key = (
                status.position_events,
                status.frame_launches,
                status.camera_exposures,
                self._camera_count,
            )
            now = time.monotonic()
            if idle and key == self._quiet_key:
                self._quiet_since = (
                    now if self._quiet_since is None else self._quiet_since
                )
                if now - self._quiet_since >= 0.5:
                    self.evidence["before_stationary_verification"] = asdict(status)
                    self.scan.wait_until_stopped()
                    self.evidence["before_ni_finish"] = asdict(self.ni.poll())
                    self._status = status = self.ni.finish()
                    self.evidence["after_ni_finish"] = asdict(status)
                    self._ni_closed = status.state == "finished"
                    if status.errors or status.state != "finished":
                        raise RuntimeError(
                            f"Physical finite completion failed: {status.errors}"
                        )
                    self._natural = True
                    self._stage_stopped = True
            else:
                self._quiet_since = None
            self._quiet_key = key
        expected = self.frame_count
        abort_camera_done = False
        if self._inhibited and self._ni_closed:
            # The scope inhibit line is not wired. Only confirmed task closure
            # establishes that further triggers have been suppressed. Accepted
            # readouts may still arrive; drain them until the observed camera
            # count and empty receipt batches stay quiet for at least 500 ms.
            now = time.monotonic()
            if (
                batch.camera_count is not None
                and not batch.receipts
                and not batch.issues
            ):
                if (
                    self._abort_camera_quiet_since is None
                    or self._abort_camera_count != self._camera_count
                ):
                    self._abort_camera_quiet_since = now
                abort_camera_done = now - self._abort_camera_quiet_since >= 0.5
            else:
                self._abort_camera_quiet_since = None
            self._abort_camera_count = self._camera_count
        if self._camera_count > expected:
            issues.append(
                FrameIssue("camera_excess", "Camera exceeded expected frames")
            )
        self.evidence.update(
            camera_frames=self._camera_count,
            natural_completion=self._natural,
            ni_status=status.to_dict() if status else None,
            abort_camera_drained=abort_camera_done,
        )
        return SweepObservation(
            FrameBatch(batch.receipts, tuple(issues), self._camera_count, batch.status),
            status.position_events if status else None,
            status.frame_launches if status else None,
            self._camera_count,
            self._natural or self._stage_stopped,
            self._natural or self._ni_closed,
            (self._natural and self._camera_count == expected)
            or self._camera_stopped
            or abort_camera_done,
            exposure_events=status.camera_exposures if status else None,
        )

    def copy_frame(self, receipt: Any, target: np.ndarray) -> None:
        """Copy owned pixels and retain a bounded checksum before writer handoff."""
        self._require_camera_stop_acknowledged()
        records = self.evidence.setdefault("frame_sha256", [])
        if len(records) >= min(600, self.frame_count) or receipt.camera_sequence != len(
            records
        ):
            raise RuntimeError("Physical copy sequence exceeds its checksum budget")
        if not target.flags.c_contiguous:
            raise ValueError("Physical frame copies require contiguous owned storage")
        self.backend.camera.copy_frame(receipt, target)
        records.append(
            {
                "camera_sequence": receipt.camera_sequence,
                "sha256": hashlib.sha256(memoryview(target).cast("B")).hexdigest(),
            }
        )

    def set_acquisition_outcome(self, *, success: bool) -> None:
        """Permit a return correction only after successful coordinated draining."""
        self.allow_return = bool(success and self._natural)

    def inhibit_outputs(self) -> None:
        self._inhibited = True
        if self.ni is None:
            # Positioning can be cancelled before any NI executor is created.
            # There are no owned output tasks to close; permit the empty drain.
            self._ni_closed = True
        elif not self._ni_closed:
            # The request line is UNCONNECTED in this profile. Closing tasks
            # and writing verified safe values is necessary to suppress TTL.
            if not self.ni.close():
                raise RuntimeError("NI scope outputs could not be made safe")
            self._status = self.ni.poll()
            self._ni_closed = True

    def _verify_stationary(self, timeout: float = 5) -> None:
        deadline, stable, previous = time.monotonic() + timeout, None, None
        while True:
            self.backend._all_axes_idle()
            position = tuple(self.tiger.get_axis_position_um(axis) for axis in "XYZ")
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

    def stop_stage(self) -> None:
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

    def _require_camera_stop_acknowledged(self) -> None:
        operation = self._camera_stop_operation
        if operation is not None and not operation.applied:
            raise RuntimeError(
                "Camera stop remains pending; recovery must acknowledge its result"
            )

    def stop_camera(self, *, retry_failed: bool = False) -> None:
        """Bound a retained SDK stop without abandoning or racing its native call.

        Parameters
        ----------
        retry_failed : bool, optional
            Explicit recovery may retry a completed, unconfirmed stop. An
            operation still running is always reused and never cancelled.
        """
        with self._camera_stop_lock:
            if self._camera_stopped:
                return
            operation = self._camera_stop_operation
            if operation is None or (
                retry_failed and operation.applied and not operation.capture_stopped
            ):
                operation = self._camera_stop_operation = _CameraStopOperation(self)
                self.evidence["camera_stop_pending"] = True
                self.evidence["camera_stop_attempts"] = (
                    self.evidence.get("camera_stop_attempts", 0) + 1
                )
                try:
                    operation.thread.start()
                except Exception as exc:
                    # Thread.start failures occur before its worker starts.
                    # Keep this a completed failure that explicit recovery can
                    # retry; BaseException may interrupt an already-started
                    # worker, so it must not fabricate completion here.
                    operation.error = exc
                    operation.done.set()
                self.evidence["camera_stop_thread_id"] = operation.thread.native_id
        if not operation.done.wait(self._CAMERA_STOP_TIMEOUT_S):
            self.evidence["camera_stop_wait_timed_out"] = True
            raise TimeoutError(
                "Camera SDK stop is still pending; buffers and device ownership "
                "remain reserved. Recovery will wait for the same operation."
            )
        with self._camera_stop_lock:
            if self._camera_stopped:
                return
            operation.applied = True
            self.evidence["camera_stop_pending"] = False
            self.evidence["camera_stop_capture_confirmed"] = operation.capture_stopped
            self.evidence["camera_stop_error"] = (
                f"{type(operation.error).__name__}: {operation.error}"
                if operation.error is not None
                else None
            )
            # A native stop can succeed before its final transfer query fails.
            # Record confirmed ownership state before raising validation faults.
            self._camera_stopped = operation.capture_stopped
            if self._capture_started and self._camera_stopped:
                self.backend.camera.is_acquiring = False
            if operation.error is not None:
                raise RuntimeError(f"Camera stop operation failed: {operation.error}")
            final = operation.final
        if final is not None:
            # DCAM can confirm capture stop while latching a failed final
            # transfer query. Inspect that stopped-buffer observation before
            # releasing receipts; it must agree with the completed drain.
            previous_count = self._camera_count
            self.evidence["camera_final_stop_count"] = final.camera_count
            self.evidence["camera_final_stop_issues"] = [
                issue.code for issue in final.issues
            ]
            if final.camera_count is not None:
                self._camera_count = final.camera_count
                self.evidence["camera_frames"] = self._camera_count
            if final.issues or final.receipts or final.camera_count != previous_count:
                raise RuntimeError(
                    "Final camera stop observation disagrees with the completed drain"
                )

    def restore_camera(self) -> None:
        self._require_camera_stop_acknowledged()
        if self._camera_restored:
            return
        if self._camera_restart_failed:
            raise RuntimeError(
                "DCAM restart restoration failed; camera reconnection required"
            )
        if not self._camera_stopped:
            raise RuntimeError("Stop camera before restoring its settings")
        if self._receipts_armed:
            self.backend.camera.disarm_frame_receipts()
            self._receipts_armed = False
        if self.output_saved is not None:
            self.outputs.restore(self.output_saved)
        for name, value in self.camera_saved.items():
            if not self.backend.dcam.set_property_value(
                name, value, absolute_tolerance=1e-12
            ):
                raise RuntimeError(f"Camera restore failed: {name}")
        self._camera_restored = True

    def restore_daq(self) -> None:
        self.inhibit_outputs()
        if self.ni is None:
            self._ni_closed = True

    def restore_stage(self) -> None:
        if self._stage_restored:
            return
        if not self._claimed:
            self._stage_restored = True
            return
        if not self._stage_stopped:
            raise RuntimeError("Stage stop is unconfirmed; settings remain reserved")
        if not self._ni_closed or not self._camera_stopped:
            raise RuntimeError(
                "Restore stage only after outputs and camera are stopped"
            )
        if self.scan is not None:
            self.scan.restore()
        self._restore_position_speed()
        self._restore_transition_settings()
        if self.saved_t is not None:
            self.tiger._scan_ack(f"1SCANV T={self.saved_t:.6f}")
            actual = number_assignment(self.tiger._scan_exchange("1SCANV T?"), "T")
            if actual != self.saved_t and self.saved_t == 0.03631 and actual == 0.03630:
                self.tiger._scan_ack("1SCANV T=0.036311")
            if (
                number_assignment(self.tiger._scan_exchange("1SCANV T?"), "T")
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
                tolerance = 0.00015 if axis == "Z" and command == "S" else 1e-8
                if not math.isclose(actual, saved, rel_tol=0.0, abs_tol=tolerance):
                    raise RuntimeError(f"Tiger {axis} {command} restoration mismatch")
            del self._transition_saved[axis]

    def _move_transition(self, axis: str, target: float, *, start: float) -> None:
        """Move a row/height with outputs dark and temporary zero corrections."""
        role = (
            self.backend.plan.calibration.roles.slow
            if axis == "Y"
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
        speed = min(saved["S"], 0.099 if axis == "Z" else 0.1)
        self.tiger._scan_ack(f"S {axis}={speed:.6f}")
        actual = number_assignment(self.tiger._scan_exchange(f"S {axis}?"), axis)
        if not 0 < actual <= 0.100001 or abs(actual - speed) > 0.00015:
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
            timeout=abs(target - start) / (actual * 1000) + 5,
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
        self.tiger._scan_ack(f"S X={saved:.6f}")
        actual = number_assignment(self.tiger._scan_exchange("S X?"), "X")
        if not math.isclose(actual, saved, rel_tol=0.0, abs_tol=1e-8):
            raise RuntimeError("Position speed restoration readback mismatch")
        self._position_speed_saved = None

    def _move_position(self, target: float, *, start: float) -> None:
        """Use a checked slow approach/return without changing saved tuning."""
        saved = number_assignment(self.tiger._scan_exchange("S X?"), "X")
        if not math.isfinite(saved) or saved <= 0:
            raise RuntimeError("Invalid position speed readback")
        self._position_speed_saved = saved
        speed = min(saved, 0.1)  # mm/s; avoid the rapid-return servo excursion.
        self.tiger._scan_ack(f"S X={speed:.6f}")
        actual = number_assignment(self.tiger._scan_exchange("S X?"), "X")
        if not math.isclose(actual, speed, rel_tol=0.0, abs_tol=1e-8):
            raise RuntimeError("Position speed readback mismatch")
        self.evidence.setdefault("position_moves", []).append(
            {"start_um": start, "target_um": target, "speed_mm_s": actual}
        )
        self._check_cancel()
        self._stage_stopped = False
        self.tiger.move_axis("X", target * 10)
        self._wait_position(
            target, start=start, timeout=abs(target - start) / (actual * 1000) + 5
        )
        self._stage_stopped = True
        self._restore_position_speed()

    def finalize_position(self, *, success: bool) -> None:
        """Return only after the coordinator durably closes a successful writer."""
        if not success or not self._natural or self._returned:
            return
        if not (self._stage_restored and self._camera_restored and self._ni_closed):
            raise RuntimeError("Device cleanup must complete before position return")
        self._verify_stationary()
        self.allow_return = True
        self._stage_restored = False
        position = self.tiger.get_axis_position_um("X")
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
            self.tiger.get_axis_position_um("X") - self.origin_um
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

    def restore_polling(self) -> None:
        if not (self._stage_restored and self._camera_restored and self._ni_closed):
            raise RuntimeError("Physical cleanup remains incomplete")
        if self._polling_suspended and self.backend.resume_polling:
            self.backend.resume_polling()
            self._polling_suspended = False
        with self.backend._ownership_lock:
            if getattr(self.tiger, "_physical_sweep_owner", None) is self:
                del self.tiger._physical_sweep_owner
        self.restored = True
